# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Pure-Python GUID Partition Table engine for 4 KiB-sector UFS disks (TB378FC / LUN 0).

No external tools (no sgdisk, no parted): parsing, CRC validation, backup-copy check and
rewriting of both GPT copies. Implements UEFI 2.10 tables 5.5 / 5.6 with mixed-endian GUIDs.
"""
from __future__ import annotations

import struct
import uuid
import zlib
from dataclasses import dataclass, field, replace
from typing import List, Optional

from .disk import Disk

GPT_SIGNATURE = b"EFI PART"
GPT_REVISION = 0x00010000
HEADER_SIZE = 92
HEADER = struct.Struct("<8sIIIIQQQQ16sQIII")
ENTRY = struct.Struct("<16s16sQQQ72s")
NULL_GUID = "00000000-0000-0000-0000-000000000000"


class GPTError(ValueError):
    pass


def guid_to_bytes(text: str) -> bytes:
    return uuid.UUID(str(text)).bytes_le


def guid_from_bytes(raw: bytes) -> str:
    return str(uuid.UUID(bytes_le=bytes(raw))).upper()


def _crc(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


@dataclass(frozen=True)
class Entry:
    """One 128-byte GPT partition entry (canonical uppercase GUID strings)."""
    type_guid: str
    unique_guid: str
    first: int
    last: int
    attributes: int = 0
    name: str = ""

    @property
    def size_sectors(self) -> int:
        return self.last - self.first + 1

    def size_bytes(self, sector: int) -> int:
        return self.size_sectors * sector

    def same_span(self, other: "Entry") -> bool:
        return (self.first, self.last, self.name, self.type_guid) == (
            other.first, other.last, other.name, other.type_guid)

    def pack(self) -> bytes:
        name_bytes = self.name.encode("utf-16-le")[:72].ljust(72, b"\0")
        return ENTRY.pack(guid_to_bytes(self.type_guid), guid_to_bytes(self.unique_guid),
                          self.first, self.last, self.attributes, name_bytes)

    @classmethod
    def unpack(cls, raw: bytes) -> Optional["Entry"]:
        type_raw, unique_raw, first, last, attrs, name_raw = ENTRY.unpack(raw)
        type_guid = guid_from_bytes(type_raw)
        if type_guid == NULL_GUID:
            return None
        name = name_raw.decode("utf-16-le", errors="strict").split("\0", 1)[0]
        return cls(type_guid, guid_from_bytes(unique_raw), first, last, attrs, name)


@dataclass
class PartitionTable:
    sector: int
    total_sectors: int
    disk_guid: str
    first_usable: int
    last_usable: int
    entries: List[Optional[Entry]] = field(default_factory=list)
    entries_count: int = 128
    entry_size: int = 128
    source: str = "primary"
    problems: List[str] = field(default_factory=list)

    def __post_init__(self):
        if len(self.entries) < self.entries_count:
            self.entries = list(self.entries) + [None] * (self.entries_count - len(self.entries))

    @property
    def entry_sectors(self) -> int:
        return _ceil_div(self.entries_count * self.entry_size, self.sector)

    def numbered(self):
        """[(number, Entry)] for the used slots, number = index + 1."""
        return [(i + 1, e) for i, e in enumerate(self.entries) if e is not None]

    def numbered_count(self) -> int:
        return sum(1 for e in self.entries if e is not None)

    def find(self, name: str):
        found = [(n, e) for n, e in self.numbered() if e.name == name]
        if len(found) != 1:
            raise GPTError(f"expected exactly one partition named {name!r}, found {len(found)}")
        return found[0]

    def has(self, name: str) -> bool:
        return any(e is not None and e.name == name for e in self.entries)

    def clone(self) -> "PartitionTable":
        return replace(self, entries=list(self.entries), problems=list(self.problems))

    def free_slot(self, start: int = 1) -> int:
        for index in range(start - 1, self.entries_count):
            if self.entries[index] is None:
                return index + 1
        raise GPTError("no free GPT entry slot")

    def set_entry(self, number: int, entry: Optional[Entry]) -> None:
        if not 1 <= number <= self.entries_count:
            raise GPTError(f"entry number {number} out of range")
        self.entries[number - 1] = entry


def _ceil_div(a: int, b: int) -> int:
    return (a + b - 1) // b


def geometry(total_sectors: int, sector: int, entries_count: int = 128, entry_size: int = 128):
    """(first_usable, last_usable) for a disk of TOTAL_SECTORS."""
    entry_sectors = _ceil_div(entries_count * entry_size, sector)
    first_usable = 2 + entry_sectors
    last_usable = total_sectors - 2 - entry_sectors
    return first_usable, last_usable


def _pack_entries(entries, count: int) -> bytes:
    out = bytearray()
    for index in range(count):
        entry = entries[index] if index < len(entries) else None
        out += entry.pack() if entry is not None else bytes(128)
    return bytes(out)


def _pack_header(*, current: int, backup: int, first_usable: int, last_usable: int,
                 disk_guid: str, entries_lba: int, count: int, entry_size: int,
                 entries_crc: int) -> bytes:
    header = bytearray(HEADER.pack(GPT_SIGNATURE, GPT_REVISION, HEADER_SIZE, 0, 0, current, backup,
                                   first_usable, last_usable, guid_to_bytes(disk_guid), entries_lba,
                                   count, entry_size, entries_crc))
    struct.pack_into("<I", header, 16, _crc(bytes(header)))
    return bytes(header)


def _parse_header(raw: bytes, want_current: int, sector: int, total_sectors: int):
    if len(raw) < HEADER_SIZE:
        raise GPTError("short GPT header")
    (sig, rev, size, crc, reserved, current, backup, first_usable, last_usable, disk_guid,
     entries_lba, count, entry_size, entries_crc) = HEADER.unpack_from(raw)
    if sig != GPT_SIGNATURE:
        raise GPTError(f"bad GPT signature at LBA {want_current}")
    if size != HEADER_SIZE:
        raise GPTError(f"unexpected GPT header size {size}")
    if rev != GPT_REVISION:
        raise GPTError(f"unexpected GPT revision {rev:#x}")
    zeroed = bytearray(raw[:HEADER_SIZE])
    zeroed[16:20] = b"\0\0\0\0"
    if _crc(bytes(zeroed)) != crc:
        raise GPTError(f"GPT header CRC mismatch at LBA {want_current}")
    if current != want_current:
        raise GPTError(f"GPT header at LBA {want_current} claims current LBA {current}")
    if count == 0 or count > 1024 or entry_size < 128 or entry_size % 8:
        raise GPTError("unsupported GPT entry geometry")
    entry_sectors = _ceil_div(count * entry_size, sector)
    min_first = 2 + entry_sectors
    max_last = total_sectors - 2 - entry_sectors
    if first_usable < min_first or last_usable > max_last or first_usable > last_usable:
        raise GPTError(
            f"GPT usable range {first_usable}-{last_usable} invalid for geometry {min_first}-{max_last}")
    return dict(backup=backup, first_usable=first_usable, last_usable=last_usable,
                disk_guid=guid_from_bytes(disk_guid), entries_lba=entries_lba, count=count,
                entry_size=entry_size, entries_crc=entries_crc)


def _read_entries(disk: Disk, sector: int, lba: int, count: int, entry_size: int, want_crc: int) -> bytes:
    entries_sectors = _ceil_div(count * entry_size, sector)
    raw = disk.read(lba * sector, entries_sectors * sector)
    body = raw[: count * entry_size]
    if _crc(body) != want_crc:
        raise GPTError(f"GPT entries CRC mismatch (LBA {lba})")
    return body


def read_table(disk: Disk, *, sector: int = 4096, allow_backup_fallback: bool = True) -> PartitionTable:
    """Read and validate the GPT. Falls back to the backup copy only when the primary copy is damaged."""
    if disk.size_bytes % sector:
        raise GPTError(f"disk size {disk.size_bytes} is not a multiple of {sector}")
    total = disk.size_bytes // sector
    if total < 68:
        raise GPTError("disk too small to hold a GPT")
    problems: List[str] = []

    mbr = disk.read(0, min(512, sector))
    if mbr[510:512] != b"\x55\xaa":
        problems.append("protective MBR boot signature missing")
    elif len(mbr) >= 512 and mbr[450] != 0xEE:
        problems.append("protective MBR does not carry a 0xEE protective entry")

    primary_error = None
    try:
        meta = _parse_header(disk.read(sector, sector), 1, sector, total)
        body = _read_entries(disk, sector, meta["entries_lba"], meta["count"], meta["entry_size"],
                             meta["entries_crc"])
        source = "primary"
    except GPTError as error:
        primary_error = error
        if not allow_backup_fallback:
            raise
        meta = _parse_header(disk.read((total - 1) * sector, sector), total - 1, sector, total)
        if meta["backup"] != 1:
            raise GPTError("both GPT copies are invalid")
        body = _read_entries(disk, sector, meta["entries_lba"], meta["count"], meta["entry_size"],
                             meta["entries_crc"])
        source = "backup"
        problems.append(f"primary GPT invalid ({primary_error}); recovered from backup")

    entries: List[Optional[Entry]] = []
    for index in range(meta["count"]):
        entries.append(Entry.unpack(body[index * meta["entry_size"]:(index + 1) * meta["entry_size"]]))

    table = PartitionTable(sector=sector, total_sectors=total, disk_guid=meta["disk_guid"],
                           first_usable=meta["first_usable"], last_usable=meta["last_usable"],
                           entries=entries, entries_count=meta["count"], entry_size=meta["entry_size"],
                           source=source, problems=problems)

    # cross-check the other copy (non-fatal: reported in problems, repaired by write_table)
    if source == "primary":
        try:
            backup_meta = _parse_header(disk.read((total - 1) * sector, sector), total - 1, sector, total)
            if backup_meta["backup"] != 1:
                problems.append("backup GPT header does not point back to LBA 1")
            actual_sectors = _ceil_div(meta["count"] * meta["entry_size"], sector)
            uefi_min_sectors = _ceil_div(max(meta["count"] * meta["entry_size"], 16384), sector)
            if backup_meta["entries_lba"] not in (total - 1 - actual_sectors, total - 1 - uefi_min_sectors):
                problems.append("backup GPT entries location is unexpected")
            if backup_meta["entries_crc"] != meta["entries_crc"]:
                problems.append("backup GPT entries differ from primary")
        except GPTError as error:
            problems.append(f"backup GPT invalid ({error})")
    return table


def write_table(disk: Disk, table: PartitionTable) -> None:
    """Write both GPT copies (entries + header, primary then backup). The protective MBR is left untouched."""
    sector = table.sector
    total = table.total_sectors
    entry_sectors = table.entry_sectors
    body = _pack_entries(table.entries, table.entries_count)
    entries_crc = _crc(body)
    padded = body + bytes(entry_sectors * sector - len(body))

    primary_header = _pack_header(current=1, backup=total - 1, first_usable=table.first_usable,
                                  last_usable=table.last_usable, disk_guid=table.disk_guid,
                                  entries_lba=2, count=table.entries_count, entry_size=table.entry_size,
                                  entries_crc=entries_crc)
    reserved_sectors = max(entry_sectors, _ceil_div(16384, sector))
    backup_slots = reserved_sectors if table.last_usable <= total - 2 - reserved_sectors else entry_sectors
    backup_entries_lba = total - 1 - backup_slots
    backup_header = _pack_header(current=total - 1, backup=1, first_usable=table.first_usable,
                                 last_usable=table.last_usable, disk_guid=table.disk_guid,
                                 entries_lba=backup_entries_lba, count=table.entries_count,
                                 entry_size=table.entry_size, entries_crc=entries_crc)

    disk.write(2 * sector, padded)
    disk.write(sector, primary_header.ljust(sector, b"\0"))
    disk.write(backup_entries_lba * sector, padded)
    disk.write((total - 1) * sector, backup_header.ljust(sector, b"\0"))
    disk.flush()


def protective_mbr(total_sectors: int) -> bytes:
    """A 512-byte protective MBR for a disk of TOTAL_SECTORS sectors (used by tests and fresh-table builders)."""
    mbr = bytearray(512)
    struct.pack_into("<8BII", mbr, 446, 0, 0, 2, 0, 0xEE, 0xFF, 0xFF, 0xFF, 1, min(total_sectors - 1, 0xFFFFFFFF))
    mbr[510:512] = b"\x55\xaa"
    return bytes(mbr)
