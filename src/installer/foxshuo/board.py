# SPDX-License-Identifier: BSD-2-Clause-Patent
"""TB378FC (zhiyu) board facts, loaded from resources/boards/tb378fc.toml.

The TOML is a self-contained subset of stage4/voiddel_26c91/boards/zhiyu/board.toml
(VoidDel/XiaoxinPad-Pro-GT13-macOS, BSD-2-Clause-Patent).
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

_HERE = Path(__file__).resolve()
# Repo layout keeps resources at <repo>/resources (parents[3]); inside the installer initramfs
# foxshuo lives at /opt/foxshuo/src/foxshuo with bundled files at /opt/foxshuo/resources (parents[2]).
_RESOURCE_CANDIDATES = (
    _HERE.parents[3] / "resources",
    _HERE.parents[2] / "resources",
    _HERE.parents[1] / "resources",
    # Inside the staged Pad updater (root/foxshuo/, root/upstream/{resources,pins}):
    _HERE.parents[1] / "upstream" / "resources",
)
_PIN_CANDIDATES = (
    _HERE.parents[3] / "pins",
    _HERE.parents[2] / "pins",
    _HERE.parents[1] / "pins",
    _HERE.parents[1] / "upstream" / "pins",
)
V2_ROOT = _HERE.parents[3]
RESOURCES = next((p for p in _RESOURCE_CANDIDATES if p.is_dir()), _RESOURCE_CANDIDATES[0])
PINS = next((p for p in _PIN_CANDIDATES if p.is_dir()), _PIN_CANDIDATES[0])


class BoardError(ValueError):
    pass


@dataclass(frozen=True)
class ProtectedPartition:
    number: int
    first: int
    last: int
    name: str
    type_guid: str  # canonical uppercase
    alt_type_guid: str | None = None

    @property
    def accepted_type_guids(self) -> tuple[str, ...]:
        return (self.type_guid, self.alt_type_guid) if self.alt_type_guid else (self.type_guid,)


@dataclass(frozen=True)
class Board:
    name: str
    model: str
    soc: str
    disk: str
    sector_bytes: int
    disk_sectors: int
    other_disk_sectors: tuple
    last_usable_lba: int
    alignment_bytes: int
    android_min_gib: int
    apfs_type_guid: str
    macos_name: str
    min_macos_gib: int
    default_macos_gib: int
    min_android_keep_gib: int
    userdata_margin_bytes: int
    store_page_bytes: int
    protected: tuple

    @property
    def userdata_first(self) -> int:
        return self.protected[-1].last + 1

    @property
    def userdata_number(self) -> int:
        return self.protected[-1].number + 1

    @property
    def accepted_disk_sectors(self) -> frozenset:
        return frozenset((self.disk_sectors, *self.other_disk_sectors))

    @property
    def alignment_sectors(self) -> int:
        if self.alignment_bytes % self.sector_bytes:
            raise BoardError("alignment_bytes is not a multiple of sector_bytes")
        return self.alignment_bytes // self.sector_bytes


def load_board(path: Path | None = None) -> Board:
    path = path or (RESOURCES / "boards" / "tb378fc.toml")
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    inst = data["installer"]
    fx = data["foxshuo"]
    protected = tuple(
        ProtectedPartition(
            number=int(p["number"]),
            first=int(p["first"]),
            last=int(p["last"]),
            name=str(p["name"]),
            type_guid=str(p["type"]).upper(),
            alt_type_guid=str(p["alt_type"]).upper() if p.get("alt_type") else None,
        )
        for p in inst["protected"]
    )
    if [p.number for p in protected] != list(range(1, len(protected) + 1)):
        raise BoardError("protected partitions must be numbered 1..N")
    board = Board(
        name=data["board"]["name"],
        model=data["board"]["model"],
        soc=data["board"]["soc"],
        disk=inst["disk"],
        sector_bytes=int(inst["sector_bytes"]),
        disk_sectors=int(inst["disk_sectors"]),
        other_disk_sectors=tuple(int(x) for x in inst.get("other_disk_sectors", ())),
        last_usable_lba=int(inst["last_usable_lba"]),
        alignment_bytes=int(inst["alignment_bytes"]),
        android_min_gib=int(inst["android_gib"]),
        apfs_type_guid=str(fx["apfs_type_guid"]).upper(),
        macos_name=str(fx["macos_name"]),
        min_macos_gib=int(fx["min_macos_gib"]),
        default_macos_gib=int(fx["default_macos_gib"]),
        min_android_keep_gib=int(fx["min_android_keep_gib"]),
        userdata_margin_bytes=int(fx["userdata_margin_bytes"]),
        store_page_bytes=int(fx["store_page_bytes"]),
        protected=protected,
    )
    # sanity: protected partitions are ordered and end exactly before userdata
    prev_last = -1
    for p in protected:
        if not (p.first > prev_last and p.last >= p.first):
            raise BoardError(f"protected partition {p.number} ({p.name}) is out of order")
        prev_last = p.last
    return board
