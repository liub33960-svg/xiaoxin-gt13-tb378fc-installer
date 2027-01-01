# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Identify the filesystem inside a partition (ext4 / f2fs) and, for ext4, its used size.

Used by the lossless userdata shrink plan: before truncating the userdata partition the
filesystem must be shrunk offline (resize2fs / resize.f2fs) and its used bytes must fit.
"""
from __future__ import annotations

import struct

from .disk import Disk

EXT4_MAGIC = 0xEF53
EXT4_SUPER_OFFSET = 1024
EXT4_INCOMPAT_64BIT = 0x80
F2FS_MAGIC = 0xF2F52010


def probe_bytes(head: bytes) -> dict:
    """Parse the first 8 KiB of a partition. Returns dict(fs, used_bytes, total_bytes, detail)."""
    if len(head) < 4096:
        return dict(fs="unknown", used_bytes=None, total_bytes=None, detail="short read")
    super_ = head[EXT4_SUPER_OFFSET:EXT4_SUPER_OFFSET + 1024]
    if len(super_) >= 0x400:
        magic = struct.unpack_from("<H", super_, 0x38)[0]
        if magic == EXT4_MAGIC:
            log_block = struct.unpack_from("<I", super_, 0x18)[0]
            if log_block > 6:
                return dict(fs="ext4", used_bytes=None, total_bytes=None, detail="implausible block size")
            block_size = 1024 << log_block
            blocks = struct.unpack_from("<I", super_, 0x04)[0]
            free = struct.unpack_from("<I", super_, 0x0C)[0]
            incompat = struct.unpack_from("<I", super_, 0x60)[0]
            if incompat & EXT4_INCOMPAT_64BIT:
                blocks |= struct.unpack_from("<I", super_, 0x150)[0] << 32
                free |= struct.unpack_from("<I", super_, 0x158)[0] << 32
            total = blocks * block_size
            used = (blocks - free) * block_size
            return dict(fs="ext4", used_bytes=used, total_bytes=total,
                        detail=dict(block_size=block_size, blocks=blocks, free_blocks=free))
    magic_f2fs = struct.unpack_from("<I", head, 1024)[0]
    if magic_f2fs == F2FS_MAGIC:
        return dict(fs="f2fs", used_bytes=None, total_bytes=None,
                    detail="f2fs detected; used size must be obtained on the tablet (resize.f2fs) or passed explicitly")
    return dict(fs="unknown", used_bytes=None, total_bytes=None, detail="unrecognised filesystem magic")


def probe_partition(disk: Disk, first_sector: int, sector: int = 4096) -> dict:
    return probe_bytes(disk.read(first_sector * sector, 8192))
