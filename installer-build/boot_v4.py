# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Android boot image header v4 (boot.img / boot_a) — pure Python, no mkbootimg.

Layout (page size 4096), matching the stock TB378FC boot_a (.278, header_version 4):

    page 0                     boot_img_hdr_v4 (1584 bytes, padded to 4096)
    page 1 ..                  kernel   (kernel_size, zero padded to a page)
    ..                         ramdisk  (ramdisk_size, zero padded to a page)
    last 4 pages               boot signature: a vbmeta blob padded to 16384 bytes
                               (signature_size = 0x4000; hashed by the AVB footer descriptor)

After the signature the AVB footer meta + footer are appended by `foxshuo.boot_pack.avb_add_hash_footer`
(build_installer.py).  Kept standalone so it can be unit tested without any Android tooling.
"""
from __future__ import annotations

import struct

BOOT_MAGIC = b"ANDROID!"
PAGE_SIZE = 4096
HEADER_SIZE_V4 = 1584
CMDLINE_SIZE = 1536  # BOOT_ARGS_SIZE (512) + BOOT_EXTRA_ARGS_SIZE (1024)
SIGNATURE_PAGES = 4
SIGNATURE_SIZE = SIGNATURE_PAGES * PAGE_SIZE
ARM64_MAGIC = b"ARM\x64"  # at offset 0x38 of an arm64 Linux Image header
ARM64_MAGIC_OFFSET = 0x38


class BootV4Error(ValueError):
    """Malformed boot image or invalid build inputs."""


def _pad(data: bytes, page: int) -> bytes:
    return data + b"\x00" * (-len(data) % page)


def build_prefix(kernel: bytes, ramdisk: bytes | None = None, *, cmdline: str | bytes = "",
                 os_version: int = 0, page_size: int = PAGE_SIZE,
                 signature_size: int = 0) -> bytes:
    """Header page + padded kernel + padded ramdisk (the bytes the boot signature hashes).

    `signature_size` defaults to 0 exactly like the stock TB378FC boot_a (.278): the 4-page vbmeta
    follows the ramdisk and is covered by the AVB footer hash, while the header field stays 0.
    """
    if page_size < HEADER_SIZE_V4:
        raise BootV4Error(f"page size {page_size} smaller than header v4 ({HEADER_SIZE_V4})")
    if not kernel:
        raise BootV4Error("kernel image is empty")
    ramdisk = ramdisk or b""
    cmd = cmdline.encode("utf-8") if isinstance(cmdline, str) else bytes(cmdline)
    if b"\x00" in cmd:
        raise BootV4Error("cmdline must not contain NUL bytes")
    if len(cmd) > CMDLINE_SIZE:
        raise BootV4Error(f"cmdline is {len(cmd)} bytes, limit is {CMDLINE_SIZE}")
    if signature_size and signature_size % page_size:
        raise BootV4Error("signature_size must be a multiple of the page size")
    header = bytearray(page_size)
    struct.pack_into("<8s4I", header, 0, BOOT_MAGIC, len(kernel), len(ramdisk), os_version, HEADER_SIZE_V4)
    # 24..40: reserved[4] = 0
    struct.pack_into("<I", header, 40, 4)  # header_version
    header[44:44 + len(cmd)] = cmd
    struct.pack_into("<I", header, HEADER_SIZE_V4 - 4, signature_size)
    return bytes(header) + _pad(kernel, page_size) + _pad(ramdisk, page_size)


def attach_signature(prefix: bytes, boot_signature: bytes) -> bytes:
    """Append the 4-page boot signature (a rule-compliant vbmeta blob, zero padded)."""
    if len(boot_signature) > SIGNATURE_SIZE:
        raise BootV4Error(f"boot signature {len(boot_signature)} B exceeds {SIGNATURE_SIZE} B (4 pages)")
    return prefix + boot_signature + b"\x00" * (SIGNATURE_SIZE - len(boot_signature))


def build_boot_v4(kernel: bytes, ramdisk: bytes | None = None, *, cmdline: str | bytes = "",
                  os_version: int = 0, page_size: int = PAGE_SIZE,
                  boot_signature: bytes | None = None) -> bytes:
    """Full v4 image (header + kernel + ramdisk + 4-page signature), still without an AVB footer."""
    prefix = build_prefix(kernel, ramdisk, cmdline=cmdline, os_version=os_version, page_size=page_size)
    return attach_signature(prefix, boot_signature or b"")


def parse_boot_v4(data: bytes) -> dict:
    """Parse a v4 boot image into header fields and component slices (read-only)."""
    if len(data) < PAGE_SIZE or data[:8] != BOOT_MAGIC:
        raise BootV4Error("not an Android boot image (missing ANDROID! magic)")
    kernel_size, ramdisk_size, os_version, header_size = struct.unpack_from("<4I", data, 8)
    header_version = struct.unpack_from("<I", data, 40)[0]
    if header_version != 4:
        raise BootV4Error(f"unsupported boot header version {header_version} (need 4)")
    if header_size != HEADER_SIZE_V4:
        raise BootV4Error(f"unexpected header size {header_size} (need {HEADER_SIZE_V4})")
    cmdline = data[44:44 + CMDLINE_SIZE].split(b"\x00", 1)[0].decode("utf-8", "replace")
    signature_size = struct.unpack_from("<I", data, HEADER_SIZE_V4 - 4)[0]
    page = PAGE_SIZE
    kernel_off = page
    kernel_end = kernel_off + kernel_size
    if kernel_end > len(data):
        raise BootV4Error("kernel_size exceeds the image")
    ramdisk_off = kernel_off + _round_up(kernel_size, page)
    ramdisk_end = ramdisk_off + ramdisk_size
    if ramdisk_end > len(data):
        raise BootV4Error("ramdisk_size exceeds the image")
    sig_off = ramdisk_off + _round_up(ramdisk_size, page)
    implicit = False
    if not signature_size and data[sig_off:sig_off + 4] == b"AVB0" and sig_off + SIGNATURE_SIZE <= len(data):
        # stock TB378FC boot_a leaves header signature_size = 0 but still appends the 4-page vbmeta
        signature_size, implicit = SIGNATURE_SIZE, True
    sig_end = sig_off + signature_size
    if signature_size and sig_end > len(data):
        raise BootV4Error("boot signature exceeds the image")
    return dict(header_version=header_version, header_size=header_size, page_size=page,
                kernel_size=kernel_size, ramdisk_size=ramdisk_size, os_version=os_version,
                cmdline=cmdline, signature_size=signature_size, signature_implicit=implicit,
                kernel=data[kernel_off:kernel_end], ramdisk=data[ramdisk_off:ramdisk_end],
                boot_signature=data[sig_off:sig_end],
                payload_end=sig_end if signature_size else sig_off)


def _round_up(value: int, page: int) -> int:
    return (value + page - 1) // page * page


def is_arm64_image(blob: bytes) -> bool:
    """True when BLOB carries the arm64 Linux Image header magic at offset 0x38."""
    return len(blob) >= ARM64_MAGIC_OFFSET + 4 and blob[ARM64_MAGIC_OFFSET:ARM64_MAGIC_OFFSET + 4] == ARM64_MAGIC
