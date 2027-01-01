# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Block-device abstraction: a raw disk image file (tests/offline) or a UFS block device (on the tablet)."""
from __future__ import annotations

import os
from pathlib import Path


class DiskError(ValueError):
    pass


class Disk:
    """Byte-addressed access to a whole disk, in absolute byte offsets."""

    path: str
    size_bytes: int

    def read(self, offset: int, length: int) -> bytes:
        raise NotImplementedError

    def write(self, offset: int, data: bytes) -> None:
        raise NotImplementedError

    def flush(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FileDisk(Disk):
    """A regular raw image file (sparse files supported). Never grows implicitly on write, to catch bad offsets."""

    def __init__(self, path, *, writable: bool = False):
        self.path = str(path)
        self._f = open(self.path, "r+b" if writable else "rb")
        self.writable = writable
        self.size_bytes = os.fstat(self._f.fileno()).st_size

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self.size_bytes:
            raise DiskError(f"read out of range: offset={offset} length={length} size={self.size_bytes}")
        self._f.seek(offset)
        data = self._f.read(length)
        if len(data) != length:
            raise DiskError(f"short read at {offset}: got {len(data)} of {length}")
        return data

    def write(self, offset: int, data: bytes) -> None:
        if not self.writable:
            raise DiskError("disk opened read-only")
        if offset < 0 or offset + len(data) > self.size_bytes:
            raise DiskError(f"write out of range: offset={offset} length={len(data)} size={self.size_bytes}")
        self._f.seek(offset)
        self._f.write(data)

    def flush(self) -> None:
        if self.writable:
            self._f.flush()
            os.fsync(self._f.fileno())

    def close(self) -> None:
        self._f.close()


class BlockDisk(Disk):
    """A Linux block device (e.g. /dev/disk/internal on the tablet). Buffered pread/pwrite + fsync.

    O_DIRECT is a performance option for the on-device transfer phase; correctness does not depend on it.
    """

    def __init__(self, path, *, writable: bool = False):
        self.path = str(path)
        flags = os.O_RDWR if writable else os.O_RDONLY
        self._fd = os.open(self.path, flags)
        self.writable = writable
        self.size_bytes = os.lseek(self._fd, 0, os.SEEK_END)

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self.size_bytes:
            raise DiskError(f"read out of range: offset={offset} length={length} size={self.size_bytes}")
        data = os.pread(self._fd, length, offset)
        if len(data) != length:
            raise DiskError(f"short read at {offset}: got {len(data)} of {length}")
        return data

    def write(self, offset: int, data: bytes) -> None:
        if not self.writable:
            raise DiskError("disk opened read-only")
        if offset < 0 or offset + len(data) > self.size_bytes:
            raise DiskError(f"write out of range: offset={offset} length={len(data)} size={self.size_bytes}")
        view = memoryview(data)
        done = 0
        while done < len(view):
            done += os.pwrite(self._fd, view[done:], offset + done)

    def flush(self) -> None:
        if self.writable:
            os.fsync(self._fd)

    def close(self) -> None:
        os.close(self._fd)


def open_disk(path, *, writable: bool = False) -> Disk:
    p = Path(path)
    if p.exists() and p.is_block_device():
        return BlockDisk(p, writable=writable)
    return FileDisk(p, writable=writable)
