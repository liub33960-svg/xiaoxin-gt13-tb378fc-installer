# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Minimal Android dynamic-partition (super) LP metadata reader — pure Python, read-only.

Lets the installer find where a logical partition (e.g. ``vendor_a``) lives inside ``super``
without liblp/lpdump on the device.  Only what a read-only probe needs is parsed:
geometry -> metadata header -> partition table -> extents (linear extents become byte ranges
of the super block device).

Format reference: AOSP ``system/core/fs_mgr/liblp/include/liblp/metadata_format.h``
(all fields little endian; extents are counted in 512-byte sectors).
"""
from __future__ import annotations

import hashlib
import struct

GEOMETRY_MAGIC = 0x616C4467      # "gDla" little endian
HEADER_MAGIC = 0x414C5030        # "0PLA" little endian
GEOMETRY_STRUCT_SIZE = 52
HEADER_MIN_SIZE = 128
SECTOR_BYTES = 512
SCAN_LIMIT = 1 << 20             # super metadata always lives in the first MiB
TARGET_TYPE_LINEAR = 0
TARGET_TYPE_ZERO = 1

_GEOMETRY = struct.Struct("<II32sIII")            # magic, struct_size, checksum, max_size, slots, block_size
_PARTITION = struct.Struct("<36sIIII")            # name[36], attributes, first_extent, num_extents, group
_EXTENT = struct.Struct("<QIQI")                  # num_sectors, target_type, target_data, target_source
_BLOCK_DEVICE = struct.Struct("<QIIQ36sI")        # first_sector, alignment, alignment_offset, size, name, flags
assert _GEOMETRY.size == GEOMETRY_STRUCT_SIZE and _PARTITION.size == 52
assert _EXTENT.size == 24 and _BLOCK_DEVICE.size == 64


class LPError(ValueError):
    """super metadata missing, malformed, or the requested partition is not mapped."""


def _sha_ok(raw: bytes, checksum_off: int) -> bool:
    """SHA-256 of RAW with its 32-byte checksum field zeroed equals the stored checksum."""
    stored = raw[checksum_off:checksum_off + 32]
    if stored == b"\x00" * 32:
        return True   # some writers leave it zero; the structural checks still apply
    blanked = raw[:checksum_off] + b"\x00" * 32 + raw[checksum_off + 32:]
    return hashlib.sha256(blanked).digest() == stored


def parse_geometry(data: bytes, offset: int = 0) -> dict:
    if len(data) < offset + GEOMETRY_STRUCT_SIZE:
        raise LPError("super is too small to hold LP geometry (needs 52 bytes)")
    magic, struct_size, _chk, max_size, slots, block = _GEOMETRY.unpack_from(data, offset)
    if magic != GEOMETRY_MAGIC:
        raise LPError(f"bad LP geometry magic 0x{magic:08x} at offset {offset}")
    if struct_size != GEOMETRY_STRUCT_SIZE:
        raise LPError(f"unexpected LP geometry struct size {struct_size}")
    if not _sha_ok(data[offset:offset + GEOMETRY_STRUCT_SIZE], 8):
        raise LPError("LP geometry checksum mismatch")
    if not (1 <= slots <= 4) or not (4096 <= max_size <= (16 << 20)):
        raise LPError(f"implausible LP geometry (metadata_max_size={max_size}, slots={slots})")
    return dict(struct_size=struct_size, metadata_max_size=max_size,
                metadata_slot_count=slots, logical_block_size=block)


def _descriptor(raw: bytes, off: int) -> tuple[int, int, int]:
    return struct.unpack_from("<III", raw, off)   # offset, num_entries, entry_size


def _parse_header(data: bytes, offset: int) -> dict:
    raw = data[offset:offset + HEADER_MIN_SIZE]
    if len(raw) < HEADER_MIN_SIZE:
        raise LPError("truncated LP metadata header")
    magic, major, minor, header_size = struct.unpack_from("<IHHI", raw, 0)
    if magic != HEADER_MAGIC:
        raise LPError(f"bad LP header magic 0x{magic:08x} at offset {offset}")
    if major != 10:
        raise LPError(f"unsupported LP metadata major version {major}")
    if not (HEADER_MIN_SIZE <= header_size <= 256):
        raise LPError(f"implausible LP header size {header_size}")
    header_raw = data[offset:offset + header_size]
    if len(header_raw) < header_size:
        raise LPError("truncated LP metadata header body")
    if not _sha_ok(header_raw, 12):
        raise LPError("LP metadata header checksum mismatch")
    tables_size = struct.unpack_from("<I", header_raw, 44)[0]
    if tables_size > (16 << 20):
        raise LPError(f"implausible LP tables size {tables_size}")
    tables_raw = data[offset + header_size:offset + header_size + tables_size]
    if len(tables_raw) < tables_size:
        raise LPError("truncated LP metadata tables")
    stored_tables = header_raw[48:80]
    if stored_tables != b"\x00" * 32 and hashlib.sha256(tables_raw).digest() != stored_tables:
        raise LPError("LP metadata tables checksum mismatch")
    return dict(major=major, minor=minor, header_size=header_size, tables_size=tables_size,
                tables=tables_raw,
                partitions=_descriptor(header_raw, 80), extents=_descriptor(header_raw, 92),
                groups=_descriptor(header_raw, 104), block_devices=_descriptor(header_raw, 116))


def _table(header: dict, which: str, entry_struct: struct.Struct) -> list[tuple]:
    off, num, size = header[which]
    tables = header["tables"]
    if size != entry_struct.size:
        raise LPError(f"LP {which} entry size {size} != {entry_struct.size}")
    if off + num * size > len(tables):
        raise LPError(f"LP {which} table exceeds the metadata tables block")
    return [entry_struct.unpack_from(tables, off + i * size) for i in range(num)]


def parse_metadata(data: bytes, offset: int = 0) -> dict:
    """Parse header + tables at OFFSET; returns partitions, extents and block devices."""
    header = _parse_header(data, offset)
    partitions = _table(header, "partitions", _PARTITION)
    extents = _table(header, "extents", _EXTENT)
    blocks = _table(header, "block_devices", _BLOCK_DEVICE)
    parts = {}
    for name_raw, attributes, first_extent, num_extents, group_index in partitions:
        name = name_raw.split(b"\x00", 1)[0].decode("utf-8", "replace")
        parts[name] = dict(name=name, attributes=attributes, first_extent_index=first_extent,
                           num_extents=num_extents, group_index=group_index)
    return dict(header=header, partitions=parts, extents=extents, block_devices=blocks)


def find_all_metadata(data: bytes, scan_limit: int = SCAN_LIMIT) -> list[dict]:
    """Locate every valid LP metadata header within the first SCAN_LIMIT bytes of super (in offset order)."""
    head = data[:scan_limit]
    magic_le = struct.pack("<I", HEADER_MAGIC)
    pos, out, errors = 0, [], []
    while True:
        idx = head.find(magic_le, pos)
        if idx < 0:
            break
        try:
            meta = parse_metadata(head, idx)
        except LPError as exc:
            errors.append(f"offset {idx}: {exc}")
            pos = idx + 4
            continue
        if meta["block_devices"]:
            out.append(meta)
            pos = idx + meta["header"]["header_size"] + meta["header"]["tables_size"]
            continue
        errors.append(f"offset {idx}: metadata has no block device entries")
        pos = idx + 4
    if not out:
        detail = "; ".join(errors[:2]) if errors else "no LP metadata header magic found"
        raise LPError(f"super has no usable Android dynamic-partition metadata ({detail})")
    return out


def find_metadata(data: bytes, scan_limit: int = SCAN_LIMIT) -> dict:
    """Locate the first valid LP metadata header within the first SCAN_LIMIT bytes of super."""
    return find_all_metadata(data, scan_limit=scan_limit)[0]


def _extents_from_meta(meta: dict, name: str) -> list[tuple[int, int]]:
    part = meta["partitions"].get(name)
    if part is None:
        known = ", ".join(sorted(meta["partitions"])[:12]) or "none"
        raise LPError(f"logical partition {name!r} is not defined in super metadata (found: {known})")
    out: list[tuple[int, int]] = []
    first, count = part["first_extent_index"], part["num_extents"]
    for i in range(first, first + count):
        if i >= len(meta["extents"]):
            raise LPError(f"partition {name!r} references extent {i} outside the extent table")
        num_sectors, target_type, target_data, target_source = meta["extents"][i]
        if target_type != TARGET_TYPE_LINEAR:
            raise LPError(f"partition {name!r} extent {i} is not linear (target_type={target_type})")
        if target_source != 0:
            raise LPError(f"partition {name!r} extent {i} is on block device {target_source}; only super is supported")
        out.append((target_data * SECTOR_BYTES, num_sectors * SECTOR_BYTES))
    if not out:
        raise LPError(f"partition {name!r} has no extents")
    return out


def partition_extents(data: bytes, name: str) -> list[tuple[int, int]]:
    """Return [(byte_offset, byte_length), ...] of logical partition NAME inside the super image."""
    last_err: LPError | None = None
    for meta in find_all_metadata(data):
        try:
            return _extents_from_meta(meta, name)
        except LPError as exc:
            last_err = exc
    assert last_err is not None
    raise last_err


def partition_extents_any(data: bytes, names: tuple[str, ...] | list[str]) -> tuple[str, list[tuple[int, int]]]:
    """Return (picked_name, extents) trying candidate partition names in priority order across all LP slots."""
    metas = find_all_metadata(data)
    last_err: LPError | None = None
    for name in names:
        for meta in metas:
            try:
                return name, _extents_from_meta(meta, name)
            except LPError as exc:
                last_err = exc
    raise last_err or LPError("none of the requested partitions exist in super metadata")
