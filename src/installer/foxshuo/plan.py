# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Partition planning for TB378FC modes A (fresh dual-boot), B (macOS upgrade) and C (boot-only update).

Mode A  : lossless shrink of Android `userdata` + creation of the `macos` (Apple APFS) partition.
          No `macos_esp` / `macos_nvram`: TB378FC's dual-boot boot chain lives in `boot_a` + Project volume.
Mode B/C: partition table is NOT touched; the existing `macos` partition size is read from the GPT
          (64 / 96 / 128 GiB users all work).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from typing import List, Optional

from .board import Board
from .device_check import ANDROID_USERDATA_GUID, inspect_table
from .gpt import Entry, PartitionTable
from .store import StoreGeometry

GIB = 1 << 30


class PlanError(ValueError):
    pass


@dataclass
class InstallPlan:
    table_old: PartitionTable
    table_new: PartitionTable
    userdata_old: Entry
    userdata_new: Entry
    userdata_number: int
    macos: Entry
    required_keep_bytes: int
    max_macos_gib: int
    shrink: List[str] = field(default_factory=list)
    commands: List[str] = field(default_factory=list)   # sgdisk-equivalent, for audit/logs only
    warnings: List[str] = field(default_factory=list)

    def summary(self, board: Board) -> str:
        s = board.sector_bytes
        lines = [
            f"mode A plan — userdata #{self.userdata_number} shrinks "
            f"{self.userdata_old.size_bytes(s) / GIB:.2f} GiB -> {self.userdata_new.size_bytes(s) / GIB:.2f} GiB",
            f"  new userdata LBA {self.userdata_old.first}..{self.userdata_new.last}",
            f"  new macos    #{self.macos_number} LBA {self.macos.first}..{self.macos.last} "
            f"= {self.macos.size_bytes(s) / GIB:.3f} GiB ({self.macos.size_bytes(s)} B; ends at last usable LBA)",
            f"  protected partitions 1..{len(board.protected)}: untouched",
        ]
        for step in self.shrink:
            lines.append("  shrink: " + step)
        for c in self.commands:
            lines.append("  sgdisk-equiv: " + c)
        for w in self.warnings:
            lines.append("  WARNING: " + w)
        return "\n".join(lines)

    @property
    def macos_number(self) -> int:
        for number, entry in self.table_new.numbered():
            if entry.name == "macos":
                return number
        raise PlanError("macos not in plan")


@dataclass
class UpgradePlan:
    """Mode B/C: existing partitions are reused; `macos` size comes from the current GPT."""
    macos_entry: Entry
    macos_number: int
    geometry: StoreGeometry
    warnings: List[str] = field(default_factory=list)

    def summary(self, board: Board) -> str:
        s = board.sector_bytes
        g = self.geometry
        lines = [
            f"partition table: UNCHANGED (mode B/C)",
            f"macos #{self.macos_number} LBA {self.macos_entry.first}..{self.macos_entry.last} "
            f"= {self.macos_entry.size_bytes(s) / GIB:.2f} GiB ({self.macos_entry.size_bytes(s)} B)",
            f"store capacity: {g.pages} pages = {g.logical_bytes / GIB:.2f} GiB logical disk, "
            f"bitmap {g.bitmap_blocks} block(s), first page block {g.first_page_block}",
        ]
        for w in self.warnings:
            lines.append("  WARNING: " + w)
        return "\n".join(lines)


def _align_down(value: int, alignment: int) -> int:
    return value // alignment * alignment


def _ceil_div(a: int, b: int) -> int:
    return (a + b - 1) // b


def plan_install(table: PartitionTable, board: Board, *, macos_gib: Optional[int] = None,
                 userdata_used_bytes: Optional[int] = None, userdata_fs: str = "ext4",
                 min_keep_gib: Optional[int] = None, margin_bytes: Optional[int] = None,
                 strict_usage: bool = False, device_path: Optional[str] = None) -> InstallPlan:
    """Compute mode-A plan on a stock-tablet GPT. Pure function: the disk is not written here."""
    info = inspect_table(table, board)
    if not info.ok:
        raise PlanError("tablet layout is not valid: " + "; ".join(info.problems))
    if info.layout != "stock":
        raise PlanError(f"mode A needs a stock tablet (Android only); this disk is already {info.layout!r}. "
                        "Use upgrade (mode B/C) instead.")

    sector = table.sector
    total = table.total_sectors
    align = board.alignment_sectors
    user_first = board.userdata_first
    last_usable = table.last_usable
    per_gib = GIB // sector
    if GIB % sector or per_gib % align:
        raise PlanError("alignment geometry is inconsistent with the sector size")
    if total % align:
        raise PlanError(f"disk of {total} sectors is not aligned to {align} sectors")

    keep_min = (min_keep_gib if min_keep_gib is not None else board.min_android_keep_gib) * GIB
    margin = board.userdata_margin_bytes if margin_bytes is None else margin_bytes
    warnings: List[str] = []
    if userdata_fs == "wipe":
        required_keep = keep_min
        warnings.append("userdata is encrypted (metadata_encryption): Android userdata & metadata will be wiped and reformatted to new size on next Android boot")
    elif userdata_used_bytes is not None:
        if not 0 < userdata_used_bytes <= (last_usable - user_first + 1) * sector:
            raise PlanError("userdata_used_bytes is out of range")
        required_keep = max(userdata_used_bytes + margin, keep_min)
    else:
        if strict_usage:
            raise PlanError("userdata filesystem usage is unknown; cannot guarantee a lossless shrink")
        required_keep = keep_min
        warnings.append("userdata usage unknown: keeping at least "
                        f"{keep_min / GIB:.0f} GiB; run with --probe-userdata (or --userdata-used-bytes) "
                        "before applying")

    user_first_sector = user_first
    tail_end_exclusive = last_usable + 1
    keep_sectors = _ceil_div(required_keep, sector)
    base_need = user_first_sector + keep_sectors
    max_macos_gib = max(0, (tail_end_exclusive - base_need) // per_gib)
    while max_macos_gib > 0 and _align_down(tail_end_exclusive - max_macos_gib * per_gib, align) < base_need:
        max_macos_gib -= 1
    if max_macos_gib < board.min_macos_gib:
        raise PlanError(
            f"not enough room: at most {max_macos_gib} GiB for macos while keeping "
            f"{required_keep / GIB:.2f} GiB of userdata (minimum macos {board.min_macos_gib} GiB)")

    if macos_gib is None:
        chosen = min(board.default_macos_gib, max_macos_gib)
        if chosen < board.min_macos_gib:
            chosen = max_macos_gib
    else:
        if not isinstance(macos_gib, int):
            raise PlanError("macos_gib must be an integer")
        chosen = macos_gib
    if chosen < board.min_macos_gib:
        raise PlanError(f"macos partition must be at least {board.min_macos_gib} GiB")
    if chosen > max_macos_gib:
        raise PlanError(
            f"cannot carve {chosen} GiB for macos on this disk: max {max_macos_gib} GiB with "
            f"{required_keep / GIB:.2f} GiB kept for userdata")

    macos_sectors = chosen * per_gib
    macos_first = _align_down(tail_end_exclusive - macos_sectors, align)
    if macos_first < user_first_sector + keep_sectors:
        raise PlanError("macos partition would overlap the protected partitions or the kept userdata")
    macos_last = last_usable                 # take all remaining space: start aligned, end at last usable LBA
    if macos_last - macos_first + 1 < macos_sectors:
        raise PlanError("internal error: macos partition smaller than requested")
    user_last = macos_first - 1
    new_user_bytes = (user_last - user_first_sector + 1) * sector
    if new_user_bytes < required_keep:
        raise PlanError(
            f"userdata would shrink to {new_user_bytes / GIB:.2f} GiB, below the required "
            f"{required_keep / GIB:.2f} GiB (used {0 if userdata_used_bytes is None else userdata_used_bytes / GIB:.2f} GiB "
            f"+ margin {margin / GIB:.2f} GiB)")

    old_table = table
    new_table = table.clone()
    user_number = board.userdata_number
    user_old = new_table.entries[user_number - 1]
    assert user_old is not None
    user_new = replace(user_old, last=user_last)
    new_table.set_entry(user_number, user_new)

    macos_number = new_table.free_slot(user_number + 1)
    macos = Entry(type_guid=board.apfs_type_guid,
                  unique_guid=str(uuid.uuid4()).upper(),
                  first=macos_first, last=macos_last, attributes=0, name=board.macos_name)
    new_table.set_entry(macos_number, macos)

    dev = device_path or board.disk
    node = "/dev/disk/by-partlabel/userdata"
    shrink: List[str] = []
    if userdata_fs == "ext4":
        shrink.append(f"e2fsck -fy {node}  (离线状态下执行；分区仍被挂载则拒绝继续)")
        shrink.append(f"resize2fs {node} {new_user_bytes}   # 离线无损缩容到 {new_user_bytes} 字节")
    elif userdata_fs == "f2fs":
        shrink.append(f"resize.f2fs -t {new_user_bytes} {node}   # 需要 installer.img 内置 resize.f2fs")
        warnings.append("userdata is f2fs: resize.f2fs must be available in installer.img and verified on device")
    elif userdata_fs == "wipe":
        shrink.append(f"wipe {node} + metadata header (encrypted userdata: Android reformats on next boot; DATA WIPED)")
    else:
        raise PlanError(f"unsupported userdata filesystem: {userdata_fs!r}")

    commands = [
        f"sgdisk --delete={user_number} {dev}  # only after the filesystem shrink above succeeded",
        f"sgdisk --new={user_number}:{user_first_sector}:{user_last} --typecode={user_number}:{ANDROID_USERDATA_GUID} "
        f"--change-name={user_number}:userdata --partition-guid={user_number}:{user_old.unique_guid} "
        f"--attributes={user_number}:=:0x{user_old.attributes:016X} {dev}",
        f"sgdisk --new={macos_number}:{macos_first}:{macos_last} --typecode={macos_number}:{board.apfs_type_guid} "
        f"--change-name={macos_number}:{board.macos_name} {dev}",
    ]
    return InstallPlan(table_old=old_table, table_new=new_table, userdata_old=user_old, userdata_new=user_new,
                       userdata_number=user_number,
                       macos=macos, required_keep_bytes=required_keep, max_macos_gib=max_macos_gib,
                       shrink=shrink, commands=commands, warnings=warnings)


def plan_upgrade(table: PartitionTable, board: Board) -> UpgradePlan:
    """Mode B/C: strictly no partition table change; read the actual macos size from the current GPT."""
    info = inspect_table(table, board)
    if not info.ok:
        raise PlanError("tablet layout is not valid: " + "; ".join(info.problems))
    if info.layout != "dual":
        raise PlanError(f"mode B/C needs an installed dual-boot tablet (userdata+macos); found layout {info.layout!r}")
    number, entry = table.find(board.macos_name)
    if entry.type_guid != board.apfs_type_guid:
        raise PlanError("existing macos partition is not Apple APFS")
    size = entry.size_bytes(table.sector)
    if size % board.store_page_bytes:
        raise PlanError(f"macos partition size {size} is not a multiple of {board.store_page_bytes}")
    if size < board.min_macos_gib * GIB:
        raise PlanError(f"macos partition is {size / GIB:.2f} GiB, below {board.min_macos_gib} GiB")
    geo = StoreGeometry(size)
    warnings: List[str] = []
    if size % GIB:
        warnings.append(f"note: macos partition is {size} bytes ({size / GIB:.4f} GiB), not a whole GiB; "
                        "store geometry uses the exact byte size")
    if info.notes:
        warnings.extend(info.notes)
    return UpgradePlan(macos_entry=entry, macos_number=number, geometry=geo, warnings=warnings)
