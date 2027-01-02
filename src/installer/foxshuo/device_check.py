# SPDX-License-Identifier: BSD-2-Clause-Patent
"""TB378FC disk inspection: geometry, protected 17-partition prefix, layout classification (stock / dual)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

from .board import Board
from .gpt import PartitionTable

ANDROID_USERDATA_GUID = "1B81E7E6-F50D-419B-A739-2AEEF8DA3335"
MISC_VAB_MAGIC = 0x56740AB0
MISC_VAB_OFFSET = 2048


def check_misc_snapshot(misc_bytes: bytes) -> str | None:
    """Detect active Virtual A/B snapshot merge state stored at offset 2048 of `misc`."""
    if len(misc_bytes) < MISC_VAB_OFFSET + 12:
        return None
    import struct
    magic, _version, state = struct.unpack_from("<III", misc_bytes, MISC_VAB_OFFSET)
    if magic != MISC_VAB_MAGIC:
        return None
    # SnapshotMergeStatus::MERGING = 3, SNAPSHOTTED = 2, WAIT_FOR_MERGE = 1
    if state in (1, 2, 3):
        return (f"Android OTA Virtual A/B snapshot is active (misc state={state}); "
                "boot Android to complete update merge before repartitioning")
    return None


@dataclass
class Inspection:
    ok: bool = False
    layout: str = "unknown"          # stock | dual | unknown
    problems: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    disk_sectors: int = 0
    sector: int = 0
    userdata: Optional[dict] = None   # dict(first,last,size_bytes,type_guid)
    macos: Optional[dict] = None      # dict(number,first,last,size_bytes,type_guid)


def verify_geometry(table: PartitionTable, board: Board, info: Inspection) -> None:
    if table.sector != board.sector_bytes:
        info.problems.append(f"logical sector size {table.sector} != {board.sector_bytes}")
    if table.total_sectors not in board.accepted_disk_sectors:
        info.problems.append(
            f"disk has {table.total_sectors} sectors; TB378FC models accepted: "
            + ", ".join(str(x) for x in sorted(board.accepted_disk_sectors)))
    if table.last_usable != table.total_sectors - 6:
        info.problems.append(f"last usable LBA {table.last_usable} is not total-6 ({table.total_sectors - 6})")
    if table.source != "primary":
        info.problems.append("primary GPT copy is damaged; recovered from backup copy")
    for problem in table.problems:
        if "recovered" not in problem:
            info.notes.append("gpt: " + problem)


def verify_protected(table: PartitionTable, board: Board) -> List[str]:
    """Compare GPT entries 1..17 with the board's stock facts. Returns a list of human-readable differences."""
    diffs: List[str] = []
    by_number = dict(table.numbered())
    for want in board.protected:
        got = by_number.get(want.number)
        if got is None:
            diffs.append(f"partition {want.number} ({want.name}) missing")
            continue
        if got.name != want.name:
            diffs.append(f"partition {want.number} name {got.name!r} != {want.name!r}")
        if (got.first, got.last) != (want.first, want.last):
            diffs.append(f"partition {want.number} ({want.name}) span {got.first}-{got.last} != {want.first}-{want.last}")
        if got.type_guid not in want.accepted_type_guids:
            diffs.append(f"partition {want.number} ({want.name}) type {got.type_guid} != {want.type_guid}")
    # Qualcomm ABL swaps Type GUIDs of paired slot partitions (vbmeta_system_a/b, dataext_a/b)
    # when active slot switches; verify each swap pair keeps distinct paired GUIDs without partial corruption.
    slot_states: set[bool] = set()
    seen_swap_guids: dict[str, set[str]] = {}
    for want in board.protected:
        if not want.alt_type_guid:
            continue
        got = by_number.get(want.number)
        if got is not None and got.type_guid in want.accepted_type_guids:
            slot_states.add(got.type_guid == want.alt_type_guid)
            pair_key = tuple(sorted(want.accepted_type_guids))
            seen_swap_guids.setdefault(str(pair_key), set()).add(got.type_guid)
    if len(slot_states) > 1 or any(len(g) != 2 for g in seen_swap_guids.values() if len(seen_swap_guids) > 0):
        # Only complain about missing distinct pair partner if both partitions in the pair were present without basic diffs.
        if not diffs:
            diffs.append("paired slot partition type GUIDs are partially swapped or duplicated (inconsistent A/B slot state)")
    # no extra partition may sit inside the protected window [LBA 6, protected[-1].last]
    window_end = board.protected[-1].last
    for number, entry in table.numbered():
        if number < 1 or entry.first <= window_end:
            if number > len(board.protected):
                diffs.append(f"partition {number} ({entry.name}) intrudes into the protected window (first={entry.first})")
    return diffs


def inspect_table(table: PartitionTable, board: Board) -> Inspection:
    info = Inspection(disk_sectors=table.total_sectors, sector=table.sector)
    verify_geometry(table, board, info)
    diffs = verify_protected(table, board)
    info.problems.extend(diffs)

    if diffs:
        return info

    user_number = board.userdata_number
    by_number = dict(table.numbered())
    user = by_number.get(user_number)
    if user is None:
        info.problems.append(f"userdata partition missing at slot {user_number}")
        return info
    if user.name != "userdata" or user.first != board.userdata_first or user.type_guid != ANDROID_USERDATA_GUID:
        info.problems.append(
            f"slot {user_number} is not Android userdata starting at LBA {board.userdata_first} "
            f"(name={user.name!r} first={user.first} type={user.type_guid})")
        return info
    if user.last > table.last_usable or user.last < user.first:
        info.problems.append(f"userdata span {user.first}-{user.last} is outside the usable range")
        return info
    info.userdata = dict(number=user_number, first=user.first, last=user.last,
                         size_bytes=user.size_bytes(table.sector), type_guid=user.type_guid)

    tail = [(n, e) for n, e in table.numbered() if n > user_number]
    if not tail and user.last == table.last_usable:
        info.layout = "stock"
    elif len(tail) == 1 and tail[0][1].name == board.macos_name:
        number, macos = tail[0]
        if macos.type_guid != board.apfs_type_guid:
            info.problems.append(f"partition {number} ({macos.name}) type {macos.type_guid} is not Apple APFS")
        elif macos.first != user.last + 1:
            info.problems.append(f"macos partition does not follow userdata contiguously ({macos.first} != {user.last + 1})")
        elif macos.last != table.last_usable:
            info.problems.append(f"macos partition does not end at the last usable LBA ({macos.last} != {table.last_usable})")
        else:
            info.layout = "dual"
            info.macos = dict(number=number, first=macos.first, last=macos.last,
                              size_bytes=macos.size_bytes(table.sector), type_guid=macos.type_guid)
            min_bytes = board.min_macos_gib * (1 << 30)
            if macos.size_bytes(table.sector) < min_bytes:
                info.notes.append(
                    f"macos partition is {macos.size_bytes(table.sector) / (1 << 30):.2f} GiB "
                    f"(< {board.min_macos_gib} GiB minimum)")
    else:
        info.notes.append("partitions after userdata: " + ", ".join(f"{n}:{e.name}" for n, e in tail))
        info.problems.append("unrecognised layout after userdata (expected stock userdata or userdata+macos)")

    info.ok = not info.problems
    return info


def summarize(info: Inspection) -> str:
    lines = [f"layout: {info.layout}   ok: {info.ok}   sectors: {info.disk_sectors} x {info.sector} B"]
    if info.userdata:
        u = info.userdata
        lines.append(f"userdata: #{u['number']} LBA {u['first']}..{u['last']}  {u['size_bytes'] / (1 << 30):.2f} GiB")
    if info.macos:
        m = info.macos
        lines.append(f"macos   : #{m['number']} LBA {m['first']}..{m['last']}  {m['size_bytes'] / (1 << 30):.2f} GiB "
                     f"({m['size_bytes']} B)")
    for p in info.problems:
        lines.append("PROBLEM: " + p)
    for n in info.notes:
        lines.append("note   : " + n)
    return "\n".join(lines)
