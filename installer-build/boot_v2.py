# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Android boot image header v2 (standalone RAM installer) + vendor_boot DTB extraction.

Why v2: on Android 15 / TB378FC the Qualcomm ABL, when handed a boot header v4 image via
`fastboot boot`, insists on loading the on-disk `vendor_boot_a` + `init_boot_a` and ignores the
ramdisk inside the image (it just boots stock Android).  A standalone in-RAM installer must use the
self-contained **boot header v2** layout (kernel + ramdisk + a DTB section of its own, no reliance
on vendor_boot/init_boot), exactly like upstream `tools/boot-hook.py::write_v2_boot`.

Layout (page 4096, header_version 2, header_size 1660), matches `tools/boot-hook.py::write_v2_boot`:

    page 0                 boot_img_hdr_v2 (1660 bytes, padded to page_size)
      @0    magic "ANDROID!"
      @8    kernel_size / kernel_addr / ramdisk_size / ramdisk_addr / second_size / second_addr
      @32   tags_addr / page_size / header_version (=2) / os_version
      @48   name[16]; @64 cmdline[512]; @576 id[32] (SHA-1 of sections); @608 extra_cmdline[1024]
      @1644 header_size (=1660); @1648 dtb_size; @1652 dtb_addr (u64)
    page 1 ..              kernel  (kernel_size, zero padded to a page)
    ..                     ramdisk (ramdisk_size, zero padded to a page)
    ..                     dtb     (dtb_size, zero padded to a page)   <- independent DTB section

`foxshuo.boot_pack.avb_add_hash_footer` then seals the whole payload into a 96 MiB boot partition
with a signed AVB hash footer (no 4-page v4 boot signature exists in v2).

This module also parses an Android `vendor_boot` v3/v4 image (pure Python, no external tools) and
extracts TB378FC's stock Linux DTB from its `dtb` section: the vendor_boot dtb section carries one
concatenated FDT per SoC variant (Kera/Sun/SunP/Tuna ...).  TB378FC (SM8750P / zhiyu) uses the SunP
family listed in board.toml `[boot] socs`; the extracted DTB's root `qcom,msm-id` is rewritten to
list every TB378FC SoC pair (same trick as upstream `tools/boot-hook.py::list_socs`), so ABL accepts
the same tree on any TB378FC SoC revision.  Stock images/DTBs are NEVER stored in this repository.
"""
from __future__ import annotations

import gzip
import hashlib
import struct
import zlib

BOOT_MAGIC = b"ANDROID!"
VENDOR_BOOT_MAGIC = b"VNDRBOOT"
FDT_MAGIC = b"\xd0\x0d\xfe\xed"
PAGE_SIZE = 4096
HEADER_V2_SIZE = 1660
CMDLINE_SIZE = 512            # BOOT_ARGS_SIZE: 512-byte field (max 511 bytes + NUL)
MAX_CMDLINE_BYTES = CMDLINE_SIZE - 1
ARM64_MAGIC = b"ARM\x64"
ARM64_MAGIC_OFFSET = 0x38
ARM64_IMAGE_SIZE_OFFSET = 0x10     # arm64 Image header: text_offset[8] @0x8, image_size[8] @0x10
GZIP_MAGIC = b"\x1f\x8b"
MAX_KERNEL_FOOTPRINT = 512 * 1024 * 1024  # sanity cap for Image image_size (text + BSS)

# Android boot v2 load addresses (kernel_addr, ramdisk_addr, tags_addr, dtb_addr).
#
# NEVER reuse stock vendor_boot_b.img's legacy 0x8000 / 0x1000000 / 0x1F00000 again: our plain
# kernel is 36,456,960 B (header image_size 37,093,376 B = 35.4 MiB), so at 0x8000 it spans
# 0x00008000..0x02368000 and runs straight through both the ramdisk at 0x01000000 (16 MiB) and
# the DTB at 0x01F00000 (31 MiB); the bootloader copies all three to their header addresses and
# the sections overwrite each other before the kernel starts (Lenovo logo hang, zero pstore).
# Non-overlapping TB378FC layout (64 MiB ramdisk, 96 MiB DTB, tags unchanged far below kernel):
#   kernel   0x00008000 .. <= 0x04000000  (35.4 MiB footprint; gzip image is ~14.5 MB)
#   ramdisk  0x04000000 .. <= 0x06000000  (gzip initramfs ~17.1 MiB)
#   dtb      0x06000000 ..                 (SunP DTB 509,324 B -> 0x0607c58c)
#   tags     0x00000100 ..                 (ATAGs / boot params, far below 0x8000)
DEFAULT_ADDRESSES = (0x00008000, 0x04000000, 0x00000100, 0x06000000)  # kernel, ramdisk, tags, dtb

# TB378FC (zhiyu) SoC ids from upstream boards/zhiyu/board.toml [boot] socs (each pair is
# (qcom,msm-id, variant); list_socs writes all four so ABL matches any SoC revision).
TB378FC_SOCS = ((639, 65536), (639, 131072), (16777855, 65536), (16777855, 131072))


class BootV2Error(ValueError):
    """Malformed boot/vendor_boot image, FDT or invalid build inputs."""


def _align(value: int, boundary: int = PAGE_SIZE) -> int:
    return (value + boundary - 1) // boundary * boundary


def _pad(data: bytes, boundary: int = PAGE_SIZE) -> bytes:
    return data + b"\x00" * (-len(data) % boundary)


def is_arm64_image(blob: bytes) -> bool:
    """True when BLOB carries the arm64 Linux Image header magic at offset 0x38."""
    return len(blob) >= ARM64_MAGIC_OFFSET + 4 and blob[ARM64_MAGIC_OFFSET:ARM64_MAGIC_OFFSET + 4] == ARM64_MAGIC


def kernel_payload_info(kernel: bytes) -> tuple[int, str]:
    """Return (RAM footprint in bytes, representation note) for a kernel section at kernel_addr.

    Handles a plain arm64 Linux Image and a gzip-compressed arm64 Image (ABL inflates it).  The
    footprint is max(bytes present in the boot image, Image header image_size, decompressed
    bytes): stock .278 Image has image_size 37,093,376 > file length 36,456,960 because the
    header reserves the BSS tail, and a gzip stream is much smaller than the RAM image it
    inflates to.  Overlap checks must reserve the inflated size, not just the compressed size.
    """
    if not kernel:
        raise BootV2Error("kernel image is empty")
    raw = kernel
    present = len(kernel)
    note = "arm64 Image"
    if kernel[:2] == GZIP_MAGIC:
        note = "gzip arm64 Image"
        try:
            raw = gzip.decompress(kernel)
        except (OSError, EOFError, zlib.error) as exc:
            raise BootV2Error(f"kernel is gzip-compressed but cannot be decompressed: {exc}") from None
        present = max(present, len(raw))
    if not is_arm64_image(raw):
        return present, note
    if len(raw) < ARM64_IMAGE_SIZE_OFFSET + 8:
        raise BootV2Error("arm64 kernel Image header is truncated (missing image_size at 0x10)")
    image_size = struct.unpack_from("<Q", raw, ARM64_IMAGE_SIZE_OFFSET)[0]
    if image_size < 64 or image_size > MAX_KERNEL_FOOTPRINT:
        raise BootV2Error(f"arm64 kernel Image has implausible image_size {image_size} "
                          f"(0x{image_size:x}); expected 64 <= image_size <= {MAX_KERNEL_FOOTPRINT}")
    return max(present, image_size), note


def _regions_overlap(start_a: int, len_a: int, start_b: int, len_b: int) -> bool:
    return len_a > 0 and len_b > 0 and start_a < start_b + len_b and start_b < start_a + len_a


def check_load_layout(addresses: tuple[int, int, int, int], kernel_size: int, ramdisk_size: int,
                      dtb_size: int, *, kernel_note: str = "") -> None:
    """Reject boot v2 load regions that overlap in RAM (raises BootV2Error with the ranges).

    The bootloader copies kernel/ramdisk/dtb to kernel_addr/ramdisk_addr/dtb_addr.  A region that
    overlaps another is overwritten before the kernel starts, which on TB378FC shows up as a
    silent hang at the Lenovo logo with nothing in pstore.  KERNEL_SIZE must be the inflated
    footprint from kernel_payload_info(), never only the gzip byte length.
    """
    ka, ra, _tags, da = (int(a) for a in addresses)
    regions = [
        ("kernel", ka, int(kernel_size), kernel_note),
        ("ramdisk", ra, int(ramdisk_size), ""),
        ("dtb", da, int(dtb_size), ""),
    ]
    for i in range(len(regions)):
        name_a, start_a, len_a, _note_a = regions[i]
        if len_a <= 0:
            continue
        for j in range(i + 1, len(regions)):
            name_b, start_b, len_b, _note_b = regions[j]
            if not _regions_overlap(start_a, len_a, start_b, len_b):
                continue
            lines = []
            for name, start, length, note in regions:
                if length <= 0:
                    continue
                suffix = f" ({note})" if note else ""
                lines.append(f"  {name:<7} [0x{start:08x}, 0x{start + length:08x}) "
                             f"{length:,} B{suffix}")
            raise BootV2Error(
                f"boot v2 load regions overlap in RAM: {name_a} and {name_b}\n"
                + "\n".join(lines)
                + "\n  the bootloader copies kernel/ramdisk/dtb to kernel_addr/ramdisk_addr/dtb_addr, "
                  "so overlapping ranges corrupt each other before the kernel starts; use "
                  f"non-overlapping addresses (defaults kernel=0x{DEFAULT_ADDRESSES[0]:08x} "
                  f"ramdisk=0x{DEFAULT_ADDRESSES[1]:08x} tags=0x{DEFAULT_ADDRESSES[2]:08x} "
                  f"dtb=0x{DEFAULT_ADDRESSES[3]:08x})")


# ---------------------------------------------------------------------------------------------
# boot header v2: build / parse
# ---------------------------------------------------------------------------------------------

def build_boot_v2(kernel: bytes, ramdisk: bytes, dtb: bytes | None = None, *,
                  cmdline: str | bytes = "", os_version: int = 0,
                  addresses: tuple[int, int, int, int] = DEFAULT_ADDRESSES,
                  page_size: int = PAGE_SIZE) -> bytes:
    """Build an unsigned boot header v2 payload: header + kernel + ramdisk + independent DTB."""
    if page_size < HEADER_V2_SIZE or page_size % 64 or page_size > 65536:
        raise BootV2Error(f"invalid page size {page_size} (must be >= {HEADER_V2_SIZE} and a multiple of 64)")
    if not kernel:
        raise BootV2Error("kernel image is empty")
    if not ramdisk:
        raise BootV2Error("ramdisk is empty")
    cmd = cmdline.encode("utf-8") if isinstance(cmdline, str) else bytes(cmdline)
    if b"\x00" in cmd:
        raise BootV2Error("cmdline must not contain NUL bytes")
    if len(cmd) > MAX_CMDLINE_BYTES:
        raise BootV2Error(f"cmdline is {len(cmd)} bytes, Android boot v2 limit is {MAX_CMDLINE_BYTES}")
    dtb = dtb or b""
    if len(addresses) != 4:
        raise BootV2Error("addresses must be (kernel_addr, ramdisk_addr, tags_addr, dtb_addr)")
    ka, ra, tags, da = (int(a) for a in addresses)
    if any(a < 0 or a > 0xFFFFFFFF for a in (ka, ra, tags)) or da < 0 or da > 0xFFFFFFFFFFFFFFFF:
        raise BootV2Error("load addresses out of range")
    for label, value in (("kernel_addr", ka), ("ramdisk_addr", ra), ("tags_addr", tags)):
        if not 0 <= value <= 0xFFFFFFFF:
            raise BootV2Error(f"{label} out of range")
    # Refuse overlapping RAM regions before writing anything: the kernel footprint covers the
    # decompressed arm64 Image image_size (gzip inflated), ramdisk is the initramfs as-is, dtb
    # is the independent v2 section.
    kernel_footprint, kernel_note = kernel_payload_info(kernel)
    check_load_layout(addresses, kernel_footprint, len(ramdisk), len(dtb), kernel_note=kernel_note)
    header = bytearray(page_size)
    # magic, kernel_size, kernel_addr, ramdisk_size, ramdisk_addr, second_size, second_addr,
    # tags_addr, page_size, header_version, os_version
    struct.pack_into("<8s10I", header, 0, BOOT_MAGIC, len(kernel), ka, len(ramdisk), ra, 0, 0,
                     tags, page_size, 2, os_version)
    header[64:64 + len(cmd)] = cmd
    # id[32]: SHA-1 over each section followed by its u32 length (kernel, ramdisk, second,
    # recovery_dtbo, dtb); boot-hook writes the 20-byte digest into the first 20 bytes.
    digest = hashlib.sha1()
    for part in (kernel, ramdisk, b"", b"", dtb):
        digest.update(part)
        digest.update(struct.pack("<I", len(part)))
    header[576:596] = digest.digest()
    # header_size (u32 @1644), dtb_size (u32 @1648), dtb_addr (u64 @1652)
    struct.pack_into("<IIQ", header, 1644, HEADER_V2_SIZE, len(dtb), da)
    out = bytearray(header)
    for part in (kernel, ramdisk, dtb):
        if part:
            out += _pad(part, page_size)
    return bytes(out)


def parse_boot_v2(data: bytes, *, verify_id: bool = False) -> dict:
    """Parse a boot v2 image (payload or AVB-sealed partition) into header fields and sections."""
    if len(data) < PAGE_SIZE or data[:8] != BOOT_MAGIC:
        raise BootV2Error("not an Android boot image (missing ANDROID! magic)")
    (kernel_size, kernel_addr, ramdisk_size, ramdisk_addr, second_size, second_addr,
     tags_addr, page_size, header_version, os_version) = struct.unpack_from("<10I", data, 8)
    if header_version != 2:
        raise BootV2Error(f"unsupported boot header version {header_version} (need 2; v4 is the "
                          "old layout that makes ABL load stock vendor_boot/init_boot)")
    if page_size < HEADER_V2_SIZE or page_size > len(data) or page_size % 64:
        raise BootV2Error(f"invalid page size {page_size} in boot v2 header")
    header_size, dtb_size, dtb_addr = struct.unpack_from("<IIQ", data, 1644)
    if header_size != HEADER_V2_SIZE:
        raise BootV2Error(f"unexpected boot v2 header size {header_size} (need {HEADER_V2_SIZE})")
    if second_size:
        raise BootV2Error(f"unexpected second stage size {second_size} (not supported in installer.img)")
    if not kernel_size:
        raise BootV2Error("kernel_size is 0")
    cmdline = data[64:64 + CMDLINE_SIZE].split(b"\x00", 1)[0].decode("utf-8", "replace")
    kernel_off = page_size
    kernel_end = kernel_off + kernel_size
    ramdisk_off = kernel_off + _align(kernel_size, page_size)
    ramdisk_end = ramdisk_off + ramdisk_size
    dtb_off = ramdisk_off + _align(ramdisk_size, page_size)
    dtb_end = dtb_off + dtb_size
    if kernel_end > len(data):
        raise BootV2Error("kernel_size exceeds the image")
    if ramdisk_end > len(data):
        raise BootV2Error("ramdisk_size exceeds the image")
    if dtb_end > len(data):
        raise BootV2Error("dtb_size exceeds the image")
    kernel = data[kernel_off:kernel_end]
    ramdisk = data[ramdisk_off:ramdisk_end]
    dtb = data[dtb_off:dtb_end]
    stored_id = data[576:596]
    digest = hashlib.sha1()
    for part in (kernel, ramdisk, b"", b"", dtb):
        digest.update(part)
        digest.update(struct.pack("<I", len(part)))
    id_ok = digest.digest() == stored_id
    if verify_id and not id_ok:
        raise BootV2Error("boot v2 id (SHA-1 of sections) does not match the header")
    return dict(
        header_version=header_version, header_size=header_size, page_size=page_size,
        os_version=os_version, cmdline=cmdline,
        kernel_size=kernel_size, kernel_addr=kernel_addr,
        ramdisk_size=ramdisk_size, ramdisk_addr=ramdisk_addr,
        second_size=second_size, second_addr=second_addr,
        tags_addr=tags_addr, dtb_size=dtb_size, dtb_addr=dtb_addr,
        id=stored_id, id_ok=id_ok,
        kernel_off=kernel_off, ramdisk_off=ramdisk_off, dtb_off=dtb_off,
        kernel=kernel, ramdisk=ramdisk, dtb=dtb,
        payload_end=dtb_end,
    )


# ---------------------------------------------------------------------------------------------
# vendor_boot v3/v4 parsing + TB378FC DTB extraction
# ---------------------------------------------------------------------------------------------

def parse_vendor_boot(data: bytes) -> dict:
    """Parse an Android vendor_boot image (header v3/v4) and return header fields + sections."""
    if len(data) < 4096 or data[:8] != VENDOR_BOOT_MAGIC:
        raise BootV2Error("not an Android vendor_boot image (missing VNDRBOOT magic)")
    header_version, page_size, kernel_addr, ramdisk_addr, vendor_ramdisk_size = struct.unpack_from("<5I", data, 8)
    if header_version not in (3, 4):
        raise BootV2Error(f"unsupported vendor_boot header version {header_version} (need 3 or 4)")
    expected_header_size = 2112 if header_version == 3 else 2128
    if page_size < expected_header_size or page_size % 64 or page_size > len(data):
        raise BootV2Error(f"invalid vendor_boot page size {page_size}")
    cmdline = data[28:28 + 2048].split(b"\x00", 1)[0].decode("utf-8", "replace")
    tags_addr = struct.unpack_from("<I", data, 2076)[0]
    name = data[2080:2096].split(b"\x00", 1)[0].decode("utf-8", "replace")
    header_size, dtb_size, dtb_addr = struct.unpack_from("<IIQ", data, 2096)
    if header_size != expected_header_size:
        raise BootV2Error(f"unexpected vendor_boot header size {header_size} "
                          f"(header_version {header_version} expects {expected_header_size})")
    ramdisk_off = page_size
    dtb_off = ramdisk_off + _align(vendor_ramdisk_size, page_size)
    ramdisk_end = ramdisk_off + vendor_ramdisk_size
    dtb_end = dtb_off + dtb_size
    if ramdisk_end > len(data):
        raise BootV2Error("vendor_ramdisk_size exceeds the image")
    if dtb_end > len(data):
        raise BootV2Error("vendor_boot dtb_size exceeds the image")
    return dict(
        header_version=header_version, page_size=page_size,
        kernel_addr=kernel_addr, ramdisk_addr=ramdisk_addr, tags_addr=tags_addr, dtb_addr=dtb_addr,
        cmdline=cmdline, name=name,
        vendor_ramdisk_size=vendor_ramdisk_size, vendor_ramdisk_off=ramdisk_off,
        dtb_size=dtb_size, dtb_off=dtb_off,
        vendor_ramdisk=data[ramdisk_off:ramdisk_end],
        dtb_region=data[dtb_off:dtb_end],
    )


def iter_dtbs(region: bytes):
    """Yield each concatenated FDT blob in a vendor_boot dtb section (no inter-FDT padding)."""
    pos = 0
    total_region = len(region)
    while pos + 40 <= total_region:
        if region[pos:pos + 4] != FDT_MAGIC:
            raise BootV2Error(f"vendor_boot dtb section is not an FDT blob at offset 0x{pos:x} "
                              f"(got {region[pos:pos + 4].hex()})")
        size = struct.unpack_from(">I", region, pos + 4)[0]
        if size < 40 or pos + size > total_region:
            raise BootV2Error(f"vendor_boot FDT at offset 0x{pos:x} has invalid totalsize {size}")
        yield region[pos:pos + size]
        pos += size


def _fdt_blocks(dtb: bytes) -> tuple[int, int, int, int, int, int]:
    """Return (total, off_struct, off_strings, size_struct, size_strings, header fields) with bounds checks."""
    if len(dtb) < 40 or dtb[:4] != FDT_MAGIC:
        raise BootV2Error("not a flattened device tree (missing d00dfeed magic)")
    total = struct.unpack_from(">I", dtb, 4)[0]
    if total < 40 or total > len(dtb):
        raise BootV2Error(f"FDT totalsize {total} exceeds buffer {len(dtb)}")
    off_struct, off_strings, _off_rsv, _ver, _last, _cpuid, size_strings, size_struct = struct.unpack_from(">8I", dtb, 8)
    if off_struct + size_struct > total or off_strings + size_strings > total:
        raise BootV2Error("FDT structure/strings block outside totalsize")
    return total, off_struct, off_strings, size_struct, size_strings, dtb[:40]


def _string_at(strings: bytes, offset: int) -> str:
    if offset >= len(strings):
        raise BootV2Error("FDT property name offset outside strings block")
    end = strings.find(b"\x00", offset)
    if end < 0:
        raise BootV2Error("unterminated FDT property name")
    return strings[offset:end].decode("utf-8", "replace")


def fdt_root_node(dtb: bytes) -> tuple[dict[str, bytes], list[tuple[str, int, int, int]]]:
    """Parse the root node of an FDT.

    Returns (properties dict name -> raw value bytes, ordered list of
    (name, prop_token_offset, prop_end_offset, name_offset)) relative to the FDT start.
    """
    total, off_struct, off_strings, size_struct, size_strings, _ = _fdt_blocks(dtb)
    strings = dtb[off_strings:off_strings + size_strings]
    sb = dtb[off_struct:off_struct + size_struct]
    if len(sb) < 8 or struct.unpack_from(">I", sb, 0)[0] != 0x1:  # FDT_BEGIN_NODE
        raise BootV2Error("FDT does not start with a root node")
    end = sb.find(b"\x00", 4)
    if end < 0:
        raise BootV2Error("unterminated FDT root node name")
    pos = (end + 4) & ~3
    props: dict[str, bytes] = {}
    ordered: list[tuple[str, int, int, int]] = []
    while pos + 4 <= len(sb):
        token = struct.unpack_from(">I", sb, pos)[0]
        if token == 0x4:  # FDT_NOP
            pos += 4
            continue
        if token in (0x1, 0x2, 0x9):  # child node / end of root / end: root properties done
            break
        if token != 0x3:  # FDT_PROP
            raise BootV2Error(f"unexpected FDT token 0x{token:x} in root node")
        if pos + 12 > len(sb):
            raise BootV2Error("truncated FDT property header")
        length, nameoff = struct.unpack_from(">II", sb, pos + 4)
        prop_end = pos + 12 + ((length + 3) // 4) * 4
        if prop_end > len(sb):
            raise BootV2Error("FDT property value exceeds the structure block")
        name = _string_at(strings, nameoff)
        value = sb[pos + 12:pos + 12 + length]
        props.setdefault(name, value)
        ordered.append((name, off_struct + pos, off_struct + prop_end, nameoff))
        pos = prop_end
    return props, ordered


def dtb_msm_id(dtb: bytes) -> list[tuple[int, int]]:
    """Root qcom,msm-id as a list of (soc_id, variant) pairs (empty when absent)."""
    props, _ = fdt_root_node(dtb)
    raw = props.get("qcom,msm-id", b"")
    if len(raw) % 8:
        raise BootV2Error(f"qcom,msm-id length {len(raw)} is not a multiple of 8")
    return [(struct.unpack_from(">I", raw, i)[0], struct.unpack_from(">I", raw, i + 4)[0])
            for i in range(0, len(raw), 8)]


def dtb_model(dtb: bytes) -> str:
    props, _ = fdt_root_node(dtb)
    return props.get("model", b"").split(b"\x00", 1)[0].decode("utf-8", "replace")


def dtb_compatible(dtb: bytes) -> list[str]:
    props, _ = fdt_root_node(dtb)
    return [p.decode("utf-8", "replace") for p in props.get("compatible", b"").split(b"\x00") if p]


def list_socs(dtb: bytes, socs=TB378FC_SOCS) -> bytes:
    """Rewrite the root `qcom,msm-id` to list every SoC in SOCS (upstream boot-hook.py::list_socs).

    ABL boots a tree only on a SoC it lists (edk2-abl LocateDeviceTree.c GetSocDtb).  Adding all
    TB378FC SoC pairs lets one extracted DTB match any tablet revision.
    """
    pairs = [(int(a), int(b)) for a, b in socs]
    if not pairs:
        raise BootV2Error("socs list is empty")
    value = b"".join(struct.pack(">II", *pair) for pair in pairs)
    _total, off_struct, _off_strings, size_struct, _size_strings, _hdr = _fdt_blocks(dtb)
    props, ordered = fdt_root_node(dtb)
    hit = next((entry for entry in ordered if entry[0] == "qcom,msm-id"), None)
    if hit is None:
        raise BootV2Error("device tree root has no qcom,msm-id property")
    _name, prop_start, prop_end, nameoff = hit
    old_block = dtb[prop_start:prop_end]
    new_block = struct.pack(">III", 0x3, len(value), nameoff) + value
    new_block += b"\x00" * (-len(new_block) % 4)
    delta = len(new_block) - len(old_block)
    out = bytearray(dtb[:prop_start] + new_block + dtb[prop_end:])
    total = len(dtb)
    if len(out) != total + delta:
        raise BootV2Error("internal FDT resize error")
    struct.pack_into(">I", out, 4, total + delta)
    struct.pack_into(">I", out, 12, struct.unpack_from(">I", out, 12)[0] + delta)
    struct.pack_into(">I", out, 36, struct.unpack_from(">I", out, 36)[0] + delta)
    return bytes(out)


def extract_dtb_from_vendor_boot(data: bytes, *, socs=TB378FC_SOCS) -> tuple[bytes, dict]:
    """Extract TB378FC's stock Linux DTB from a vendor_boot image (v3/v4) and normalize its msm-id.

    Selection: the first concatenated FDT whose root qcom,msm-id contains the first pair of SOCS
    (TB378FC: [639, 65536] -> the SunP SoC tree); otherwise the first FDT matching any SOCS pair.
    Returns (normalized DTB bytes, metadata dict).  Never writes any stock file anywhere.
    """
    vb = parse_vendor_boot(data)
    if not vb["dtb_size"]:
        raise BootV2Error("vendor_boot image carries no dtb section (dtb_size = 0)")
    pairs = [(int(a), int(b)) for a, b in socs]
    candidates: list[dict] = []
    for index, blob in enumerate(iter_dtbs(vb["dtb_region"])):
        msm = dtb_msm_id(blob)
        candidates.append(dict(index=index, size=len(blob), msm=msm, model=dtb_model(blob),
                               compatible=dtb_compatible(blob), blob=blob))
    if not candidates:
        raise BootV2Error("vendor_boot dtb section contains no device tree")
    selected = next((c for c in candidates if pairs[0] in c["msm"]), None)
    if selected is None:
        selected = next((c for c in candidates if any(p in c["msm"] for p in pairs)), None)
    if selected is None:
        found = ", ".join(f"#{c['index']} {c['model'] or '?'} {c['msm']}" for c in candidates[:6])
        raise BootV2Error(f"no device tree in vendor_boot matches TB378FC socs {pairs}; found: {found}")
    normalized = list_socs(selected["blob"], pairs)
    check = dtb_msm_id(normalized)
    if check != pairs:
        raise BootV2Error(f"list_socs normalization failed: got {check}, expected {pairs}")
    info = dict(
        vendor_boot_header_version=vb["header_version"],
        vendor_boot_page_size=vb["page_size"],
        vendor_boot_cmdline=vb["cmdline"],
        dtb_count=len(candidates),
        selected_index=selected["index"],
        selected_model=selected["model"],
        selected_compatible=selected["compatible"],
        selected_msm_id=[list(p) for p in selected["msm"]],
        normalized_msm_id=[list(p) for p in check],
        original_bytes=len(selected["blob"]),
        bytes=len(normalized),
        source_dtb_offset=vb["dtb_off"],
        dtb_addr=vb["dtb_addr"],
        sha256=hashlib.sha256(normalized).hexdigest(),
    )
    return normalized, info
