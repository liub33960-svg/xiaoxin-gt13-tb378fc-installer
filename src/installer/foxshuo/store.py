# SPDX-License-Identifier: BSD-2-Clause-Patent
"""macOS system-disk store (SHNGDATA header + page bitmap + data pages) writer for the `macos` partition.

Format ported from stage4/voiddel_26c91/image/system_disk.py (BSD-2-Clause-Patent, yzddmr6/onepluspad-2pro-macos)
and image/packed_ramdisk.py logical_hash/seed_identity.  Layout on the partition (4 KiB blocks):
    block 0                    : store header (written LAST, after every page + bitmap is on disk)
    blocks 1 .. bitmap_blocks  : presence bitmap, one bit per 4 KiB page of the logical disk (set = in store)
    blocks 1+bitmap_blocks ..  : page i of the logical disk at block 1 + bitmap_blocks + i
A clear bit reads as a zero page.  An installation stopped before the header write leaves no valid store.
"""
from __future__ import annotations

import hashlib
import struct

from .disk import Disk

PAGE = 4096
SELF_CONTAINED, SYSTEM = 1, 4
STORE_MAGIC = b"SHNGDATA"
EXT_MAGIC = b"SHNGEXT1"
SEED_PREFIX = b"SHNGSEED2"
PLAIN_HASH_LIMIT = 2 * 1024 ** 3


class StoreError(ValueError):
    pass


def store_pages(partition_bytes: int, page: int = PAGE) -> int:
    """Logical pages of the largest system disk whose store fits PARTITION_BYTES (identical to upstream store_pages)."""
    if partition_bytes <= 0 or partition_bytes % page:
        raise StoreError("partition size must be a positive multiple of the page size")
    blocks = partition_bytes // page
    pages = blocks - 1 - -(-blocks // (8 * page + 1))
    while 1 + -(-pages // (8 * page)) + pages > blocks:
        pages -= 1
    per_mib = (1 << 20) // page
    return pages // per_mib * per_mib


def logical_hash_empty(logical: int) -> str:
    """logical_hash(logical, []) of an empty disk: plain SHA-256 up to 2 GiB, seedIdentity above (same as upstream)."""
    if logical > PLAIN_HASH_LIMIT:
        return hashlib.sha256(SEED_PREFIX + struct.pack("<Q", logical)).hexdigest()
    digest = hashlib.sha256()
    zero = bytes(1 << 20)
    end = 0
    while end < logical:
        count = min(len(zero), logical - end)
        digest.update(zero[:count])
        end += count
    return digest.hexdigest()


def store_header(pages: int, present_pages: int) -> bytes:
    """Block 0: SHNGDATA v1 + SHNGEXT1 extension (self-contained, system), generation 1."""
    block = bytearray(PAGE)
    struct.pack_into("<8sIIQ32sI", block, 0, STORE_MAGIC, 1, 64, pages,
                     bytes.fromhex(logical_hash_empty(pages * PAGE)), 1)
    struct.pack_into("<I", block, 60, _crc(block[0:60]))
    struct.pack_into("<8sIIQ", block, 64, EXT_MAGIC, SELF_CONTAINED | SYSTEM, 0, present_pages)
    struct.pack_into("<I", block, 124, _crc(bytes(block[0:60]) + bytes(block[64:124])))
    return bytes(block)


def _crc(data: bytes) -> int:
    import zlib
    return zlib.crc32(data) & 0xFFFFFFFF


def parse_header(block0: bytes) -> dict:
    """Parse and CRC-check a store header block. Returns dict(valid, pages, present, flags, generation, errors)."""
    errors = []
    if len(block0) != PAGE:
        return dict(valid=False, errors=["short header block"])
    magic, version, header_bytes, pages, seed_hash, generation = struct.unpack_from("<8sIIQ32sI", block0, 0)
    crc0 = struct.unpack_from("<I", block0, 60)[0]
    if magic != STORE_MAGIC:
        errors.append("bad SHNGDATA magic")
    if version != 1 or header_bytes != 64:
        errors.append("unsupported header version")
    if _crc(block0[0:60]) != crc0:
        errors.append("header CRC mismatch")
    ext_magic, flags, reserved, present = struct.unpack_from("<8sIIQ", block0, 64)
    crc1 = struct.unpack_from("<I", block0, 124)[0]
    if ext_magic != EXT_MAGIC:
        errors.append("bad SHNGEXT1 magic")
    if _crc(bytes(block0[0:60]) + bytes(block0[64:124])) != crc1:
        errors.append("extension CRC mismatch")
    if present > pages:
        errors.append("present pages exceed logical pages")
    if any(block0[128:]):
        errors.append("non-zero bytes after the store header")
    return dict(valid=not errors, errors=errors, pages=pages, present=present, flags=flags,
                generation=generation, seed_hash=seed_hash.hex())


class StoreGeometry:
    """Block layout of a store inside a partition of PARTITION_BYTES."""

    def __init__(self, partition_bytes: int, *, pages: int | None = None, page: int = PAGE):
        if partition_bytes % page:
            raise StoreError("partition size must be page-aligned")
        self.page = page
        self.partition_bytes = partition_bytes
        self.blocks = partition_bytes // page
        self.pages = store_pages(partition_bytes, page) if pages is None else pages
        self.bitmap_blocks = -(-self.pages // (8 * page))
        self.first_page_block = 1 + self.bitmap_blocks
        if self.first_page_block + self.pages > self.blocks:
            raise StoreError(f"store of {self.pages} pages does not fit {self.blocks} blocks")

    @property
    def bitmap_bytes(self) -> int:
        return self.bitmap_blocks * self.page

    @property
    def logical_bytes(self) -> int:
        return self.pages * self.page

    @property
    def store_bytes(self) -> int:
        """Bytes of the logical disk holding data (excludes the trailing clear bitmap pages beyond the disk)."""
        return self.logical_bytes

    def page_block(self, page_index: int) -> int:
        if not 0 <= page_index < self.pages:
            raise StoreError(f"page {page_index} out of range 0..{self.pages - 1}")
        return self.first_page_block + page_index

    def to_dict(self) -> dict:
        return dict(partition_bytes=self.partition_bytes, page=self.page, blocks=self.blocks,
                    pages=self.pages, logical_bytes=self.logical_bytes,
                    bitmap_blocks=self.bitmap_blocks, first_page_block=self.first_page_block)


class StoreWriter:
    """Writes a store into the `macos` partition through a Disk. Enforces the header-last rule and per-segment SHA-256."""

    def __init__(self, disk: Disk, partition_first_sector: int, geometry: StoreGeometry, *, sector: int = 4096):
        self.disk = disk
        self.base = partition_first_sector * sector
        self.sector = sector
        self.geo = geometry
        self.partition_bytes = geometry.partition_bytes
        if partition_first_sector < 0:
            raise StoreError("negative partition offset")
        if self.base + self.partition_bytes > disk.size_bytes:
            raise StoreError("partition extends past the end of the disk")
        self._header_written = False
        self._bitmap_written = False
        self._bitmap_sha: str | None = None
        self._present = 0
        self.segments: list = []

    def _offset(self, block: int) -> int:
        return self.base + block * self.geo.page

    def begin(self, bitmap: bytes) -> str:
        """Write a zero header block and the presence bitmap. Returns SHA-256 of the bitmap."""
        if len(bitmap) != self.geo.bitmap_bytes:
            raise StoreError(f"bitmap must be {self.geo.bitmap_bytes} bytes, got {len(bitmap)}")
        zero_header = bytes(self.geo.page)
        self.disk.write(self._offset(0), zero_header)
        digest = hashlib.sha256(zero_header).hexdigest()
        self.segments.append(dict(kind="zero-header", block=0, bytes=len(zero_header), sha256=digest))
        self.disk.write(self._offset(1), bitmap)
        self._bitmap_sha = hashlib.sha256(bitmap).hexdigest()
        self.segments.append(dict(kind="bitmap", block=1, bytes=len(bitmap), sha256=self._bitmap_sha))
        self._bitmap_written = True
        self._present = int.from_bytes(bitmap, "little").bit_count()
        return self._bitmap_sha

    def write_pages(self, start_page: int, data: bytes, *, expected_sha256: str | None = None) -> dict:
        """Write contiguous whole pages starting at page index START_PAGE, verifying the segment digest on arrival."""
        if not self._bitmap_written:
            raise StoreError("call begin(bitmap) before writing pages")
        if self._header_written:
            raise StoreError("store already sealed")
        if len(data) == 0 or len(data) % self.geo.page:
            raise StoreError("page payload must be a non-empty multiple of the page size")
        if start_page < 0 or start_page + len(data) // self.geo.page > self.geo.pages:
            raise StoreError("page run out of range")
        digest = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise StoreError(f"segment SHA-256 mismatch at page {start_page}: got {digest}, expected {expected_sha256}")
        block = self.geo.page_block(start_page)
        self.disk.write(self._offset(block), data)
        record = dict(kind="pages", block=block, pages=len(data) // self.geo.page, bytes=len(data), sha256=digest)
        self.segments.append(record)
        return record

    def finish(self, *, expected_header_sha256: str | None = None, expected_present: int | None = None) -> dict:
        """Write the store header (block 0) LAST, flush, read back and validate it."""
        if not self._bitmap_written:
            raise StoreError("nothing written yet")
        if self._header_written:
            raise StoreError("store already sealed")
        if expected_present is not None and expected_present != self._present:
            raise StoreError(f"present-page count {self._present} differs from expected {expected_present}")
        header = store_header(self.geo.pages, self._present)
        digest = hashlib.sha256(header).hexdigest()
        if expected_header_sha256 is not None and digest != expected_header_sha256:
            raise StoreError(f"header SHA-256 mismatch: got {digest}, expected {expected_header_sha256}")
        self.disk.write(self._offset(0), header)
        self._header_written = True
        self.disk.flush()
        readback = self.disk.read(self._offset(0), self.geo.page)
        parsed = parse_header(readback)
        if readback != header or not parsed["valid"]:
            raise StoreError(f"header readback mismatch: {parsed['errors']}")
        if parsed["pages"] != self.geo.pages or parsed["present"] != self._present:
            raise StoreError("header readback disagrees with written geometry")
        bitmap = self.disk.read(self._offset(1), self.geo.bitmap_bytes)
        if hashlib.sha256(bitmap).hexdigest() != self._bitmap_sha:
            raise StoreError("bitmap readback mismatch")
        record = dict(kind="header", block=0, bytes=len(header), sha256=digest)
        self.segments.append(record)
        return dict(header_sha256=digest, bitmap_sha256=self._bitmap_sha, present=self._present,
                    pages=self.geo.pages, segments=len(self.segments))


def _has_trailing_bitmap_bits(bitmap: bytes, pages: int) -> bool:
    whole_bytes, rem_bits = divmod(pages, 8)
    if rem_bits:
        if bitmap[whole_bytes] >> rem_bits:
            return True
        whole_bytes += 1
    return any(bitmap[whole_bytes:])


def verify_store(disk: Disk, partition_first_sector: int, partition_bytes: int, *,
                 sector: int = 4096, allow_runtime_writes: bool = False) -> dict:
    """Read-only verification of a sealed store: header CRCs, geometry, bitmap bounds and popcount."""
    geo = StoreGeometry(partition_bytes)
    base = partition_first_sector * sector
    header = disk.read(base, PAGE)
    parsed = parse_header(header)
    result = dict(valid=False, errors=list(parsed["errors"]), pages=parsed.get("pages"), present=parsed.get("present"))
    if parsed["valid"]:
        if parsed["pages"] != geo.pages:
            result["errors"].append(f"header pages {parsed['pages']} != geometry {geo.pages}")
        if (parsed["flags"] & (SELF_CONTAINED | SYSTEM)) != (SELF_CONTAINED | SYSTEM):
            result["errors"].append(f"unexpected store flags {parsed['flags']:#x}")
        bitmap = disk.read(base + PAGE, geo.bitmap_bytes)
        if _has_trailing_bitmap_bits(bitmap, geo.pages):
            result["errors"].append("non-zero bitmap bits past logical pages")
        popcount = int.from_bytes(bitmap, "little").bit_count()
        if allow_runtime_writes:
            if popcount < parsed["present"] or popcount > geo.pages:
                result["errors"].append(
                    f"bitmap popcount {popcount} outside expected range {parsed['present']}..{geo.pages}"
                )
        elif popcount != parsed["present"]:
            result["errors"].append(f"bitmap popcount {popcount} != present {parsed['present']}")
        result["bitmap_sha256"] = hashlib.sha256(bitmap).hexdigest()
        result["popcount"] = popcount
        result["valid"] = not result["errors"]
    return result
