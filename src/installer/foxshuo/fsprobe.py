# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Identify the filesystem inside a partition (ext4 / f2fs) and, for ext4, its used size.

Used by the lossless userdata shrink plan: before truncating the userdata partition the
filesystem must be shrunk offline (resize2fs / resize.f2fs) and its used bytes must fit.
"""
from __future__ import annotations

import re
import shutil
import struct
import subprocess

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
    head1024_hex = head[EXT4_SUPER_OFFSET:EXT4_SUPER_OFFSET + 16].hex() if len(head) >= EXT4_SUPER_OFFSET + 16 else ""
    nonzero = any(head[EXT4_SUPER_OFFSET:EXT4_SUPER_OFFSET + 256]) if len(head) >= EXT4_SUPER_OFFSET + 256 else False
    return dict(fs="unknown", used_bytes=None, total_bytes=None,
                encrypted_candidate=nonzero, head_hex=head1024_hex,
                detail="unrecognised filesystem magic (likely Android metadata_encryption / wrappedkey_v0)"
                if nonzero else "unrecognised filesystem magic (zeroed header)")


_F2FS_VALID_RE = re.compile(r"\bvalid_block_count\b[^\n]*?:\s*(\d+)", re.IGNORECASE)
_F2FS_LOGBLK_RE = re.compile(r"\blog_blocksize\b[^\n]*?:\s*(\d+)", re.IGNORECASE)


def parse_dump_f2fs(text: str) -> int | None:
    """Extract used bytes (valid_block_count * block_size) from `dump.f2fs -d 1` stdout."""
    m = _F2FS_VALID_RE.search(text or "")
    if not m:
        return None
    blocks = int(m.group(1))
    bm = _F2FS_LOGBLK_RE.search(text or "")
    log_blk = int(bm.group(1)) if bm else 12
    if not 9 <= log_blk <= 16:
        log_blk = 12
    return blocks * (1 << log_blk)


def probe_f2fs_usage(node_path: str, *, runner=None, dump_bin: str = "dump.f2fs") -> int | None:
    """Read-only `dump.f2fs -d 1` query returning used bytes of an f2fs userdata node, or None."""
    exe = dump_bin if runner is not None else shutil.which(dump_bin)
    if not exe:
        return None
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=60))
    try:
        proc = run([exe, "-d", "1", str(node_path)])
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    return parse_dump_f2fs((getattr(proc, "stdout", "") or "") + "\n" + (getattr(proc, "stderr", "") or ""))


def probe_partition(disk: Disk, first_sector: int, sector: int = 4096, *,
                    node_path: str | None = None, runner=None) -> dict:
    info = probe_bytes(disk.read(first_sector * sector, 8192))
    if info.get("fs") == "f2fs" and info.get("used_bytes") is None and node_path:
        used = probe_f2fs_usage(node_path, runner=runner)
        if used is not None:
            info["used_bytes"] = used
            info["detail"] = "f2fs detected via dump.f2fs (read-only)"
    return info
