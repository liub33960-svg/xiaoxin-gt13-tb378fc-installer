# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Test helpers: build a synthetic TB378FC LUN-0 disk image (4 KiB sectors) with stock or dual-boot GPT."""
from __future__ import annotations

import sys
from pathlib import Path

V2 = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(V2 / "src" / "installer"))

from foxshuo.board import load_board  # noqa: E402
from foxshuo.device_check import ANDROID_USERDATA_GUID  # noqa: E402
from foxshuo.disk import FileDisk  # noqa: E402
from foxshuo.gpt import Entry, PartitionTable, geometry, protective_mbr, write_table  # noqa: E402

SECTOR = 4096


def stock_table(board, total_sectors=None, entries=()):
    total = board.disk_sectors if total_sectors is None else total_sectors
    first, last = geometry(total, SECTOR)
    assert first == 6 and last == total - 6 == board.last_usable_lba or total_sectors is not None
    parts = []
    for i, p in enumerate(board.protected):
        parts.append(Entry(type_guid=p.type_guid, unique_guid=f"00000000-0000-4000-8000-{p.number:012d}",
                           first=p.first, last=p.last, attributes=0, name=p.name))
    parts.append(Entry(type_guid=ANDROID_USERDATA_GUID, unique_guid="00000000-0000-4000-8000-000000000018",
                       first=board.userdata_first, last=last, attributes=0, name="userdata"))
    for e in entries:
        parts.append(e)
    table = PartitionTable(sector=SECTOR, total_sectors=total, disk_guid="C9719D7A-FB83-38C1-8675-2C3E077EE972",
                           first_usable=first, last_usable=last)
    for i, e in enumerate(parts):
        table.set_entry(i + 1, e)
    return table


def make_disk(path, board, table=None, *, total_sectors=None):
    """Create a sparse raw disk file with a protective MBR and the given (default: stock) GPT."""
    total = total_sectors or board.disk_sectors
    path = Path(path)
    with open(path, "wb") as f:
        f.truncate(total * SECTOR)
    disk = FileDisk(path, writable=True)
    try:
        disk.write(0, protective_mbr(total))
        write_table(disk, table or stock_table(board, total_sectors=total_sectors))
        disk.flush()
    finally:
        disk.close()
    return path
