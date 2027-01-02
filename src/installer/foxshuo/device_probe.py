# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Read-only block device probe for the TB378FC installer ramdisk (Linux inside installer.img).

Resolves the nodes the transaction agent and firmware extraction need, without writing anything:

    DISK          whole GPT disk (parent of the userdata partition)
    BOOT_A        boot_a partition node (required — the agent refuses to start without it)
    BOOT_B        boot_b partition node (optional, backup only)
    USERDATA_NODE userdata partition node
    MODEM_IMAGE   modem_a / modem partition node (FAT image for firmware_extract)
    VENDOR_IMAGE  vendor_a / vendor partition node, or a read-only loop mapping of vendor_a inside super
    SUPER_NODE    super partition node + VENDOR_OFFSET / VENDOR_SIZE when vendor_a is a logical partition

Names are looked up in /dev/block/by-name (Android style) and /dev/disk/by-partlabel (Linux style).
A missing required node is reported as a problem line; partial results are still returned so the
ramdisk init can print exactly what was missing.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from . import lp

LOOKUP_DIRS = (("block", "by-name"), ("disk", "by-partlabel"))
REQUIRED = ("boot_a",)
MODEM_NAMES = ("modem_a", "modem", "modem_b")
VENDOR_NAMES = ("vendor_a", "vendor", "vendor_b")
SERIAL_PATHS = ("firmware/devicetree/base/serial-number",)


def _active_slot_suffix(cmdline_path: Path = Path("/proc/cmdline"),
                        bootconfig_path: Path = Path("/proc/bootconfig"),
                        dt_slot_path: Path = Path("/sys/firmware/devicetree/base/firmware/android/slot_suffix")) -> str:
    for path in (cmdline_path, bootconfig_path):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = re.search(r"androidboot\.slot_suffix\s*[=:]\s*[\"']?(_[ab])\b", text)
        if m:
            return m.group(1)
    try:
        dt = dt_slot_path.read_text(encoding="utf-8", errors="replace").strip("\x00\r\n ")
        if dt in ("_a", "_b"):
            return dt
    except OSError:
        pass
    return "_a"


class ProbeError(RuntimeError):
    """A probe helper could not complete (bad arguments, unreadable super)."""


def _sysfs_partname_map(dev_root: Path, sys_root: Path) -> dict[str, str]:
    """Scan /sys/class/block/*/uevent for PARTNAME=<label> when by-name/by-partlabel symlinks are absent."""
    block_dir = sys_root / "class" / "block"
    if not block_dir.is_dir():
        return {}
    mapping: dict[str, str] = {}
    try:
        entries = sorted(block_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return {}
    for entry in entries:
        uevent = entry / "uevent"
        try:
            text = uevent.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        partname = ""
        devname = ""
        for line in text.splitlines():
            if line.startswith("PARTNAME="):
                partname = line[9:].strip()
            elif line.startswith("DEVNAME="):
                devname = line[8:].strip()
        if not partname or partname in mapping:
            continue
        devname = devname or entry.name
        for cand in (dev_root / devname, dev_root / "block" / devname):
            if cand.exists() or cand.is_symlink():
                resolved = os.path.realpath(cand) if cand.is_symlink() else str(cand)
                mapping[partname] = resolved or str(cand)
                break
    return mapping


def _lookup(dev_root: Path, names: tuple[str, ...], *,
            part_map: dict[str, str] | None = None) -> str | None:
    for name in names:
        for parts in LOOKUP_DIRS:
            node = dev_root.joinpath(*parts, name)
            if node.exists() or node.is_symlink():
                resolved = os.path.realpath(node) if node.is_symlink() else str(node)
                return resolved or str(node)
        if part_map and name in part_map:
            return part_map[name]
    return None


def strip_partition_suffix(name: str) -> str:
    """sda18 -> sda, mmcblk0p5 -> mmcblk0, nvme0n1p3 -> nvme0n1, loop0p1 -> loop0 (others unchanged)."""
    m = re.match(r"^(mmcblk\d+|nvme\d+n\d+|loop\d+|md\d+|ram\d+|sr\d+|dm-\d+)(?:p\d+)$", name)
    if m:
        return m.group(1)
    m = re.match(r"^(?:sd|vd|hd|ub)[a-z]+(\d+)$", name)
    if m:
        return name[:m.start(1)]
    return name


def whole_disk_for(node: str, dev_root: Path, sys_root: Path) -> str | None:
    """Best-effort parent disk node for a partition node (sysfs first, name heuristic second)."""
    partition = Path(node)
    candidates: list[Path] = []
    sys_link = sys_root / "class" / "block" / partition.name
    if sys_link.exists():
        real = Path(os.path.realpath(sys_link))
        parent = real.parent
        if parent.name not in ("block", "virtual") and real.name != parent.name:
            candidates.append(parent.name)
    stripped = strip_partition_suffix(partition.name)
    if stripped != partition.name:
        candidates.append(stripped)
    for name in candidates:
        for cand in (dev_root / name, dev_root / "block" / name, partition.parent / name):
            if cand.exists() or cand.is_symlink():
                return os.path.realpath(cand) if cand.is_symlink() else str(cand)
    return None


def _default_runner(cmd: list[str]):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def map_loop(super_node: str, offset: int, size: int, *, runner=None,
             losetup: str = "losetup") -> str:
    """Map [offset, offset+size) of SUPER_NODE read-only to a loop device via losetup."""
    run = runner or _default_runner
    cmd = [losetup, "--find", "--show", "--read-only",
           "--offset", str(offset), "--sizelimit", str(size), str(super_node)]
    proc = run(cmd)
    if getattr(proc, "returncode", 1) != 0:
        raise ProbeError(f"losetup failed (rc={getattr(proc, 'returncode', '?')}): "
                         f"{(proc.stderr or proc.stdout or '').strip()[:200]}")
    node = (proc.stdout or "").strip().splitlines()
    if not node or not node[-1].startswith("/dev/"):
        raise ProbeError(f"losetup returned no loop device: {(proc.stdout or '').strip()[:200]}")
    return node[-1]


def _read_super_head(path: str, reader=None) -> bytes:
    if reader is not None:
        return reader(path)
    try:
        with open(path, "rb") as fh:
            return fh.read(lp.SCAN_LIMIT)
    except OSError as exc:
        raise ProbeError(f"cannot read {path}: {exc}") from None


def serial_from_sysfs(sys_root: Path) -> str | None:
    for rel in SERIAL_PATHS:
        p = sys_root / rel
        try:
            value = p.read_text(encoding="utf-8", errors="replace").strip("\x00 \n")
        except OSError:
            continue
        if value:
            return value
    return None


def probe(dev_root: str | os.PathLike = "/dev", sys_root: str | os.PathLike = "/sys", *,
          attach_loop: bool = False, runner=None, super_reader=None) -> dict:
    """Return a dict with node paths, optional vendor extent and problem/warning lists."""
    dev = Path(dev_root)
    sysdir = Path(sys_root)
    result: dict = dict(disk=None, boot_a=None, boot_b=None, userdata_node=None,
                        metadata_node=None, persist_node=None, modem_image=None,
                        vendor_image=None, vendor_source=None, vendor_offset=None, vendor_size=None,
                        vendor_extents=None, super_node=None, serial=None, problems=[], warnings=[])
    problems: list[str] = result["problems"]
    warnings: list[str] = result["warnings"]

    part_map = _sysfs_partname_map(dev, sysdir)
    boot_a = _lookup(dev, ("boot_a",), part_map=part_map)
    result["boot_a"] = boot_a
    if not boot_a:
        problems.append("boot_a partition not found (looked for block/by-name/boot_a and disk/by-partlabel/boot_a)")
    boot_b = _lookup(dev, ("boot_b",), part_map=part_map)
    result["boot_b"] = boot_b
    if boot_a and not boot_b:
        warnings.append("boot_b not found; backups will cover GPT + boot_a only")
    userdata = _lookup(dev, ("userdata",), part_map=part_map)
    result["userdata_node"] = userdata
    if not userdata:
        problems.append("userdata partition not found (block/by-name/userdata or disk/by-partlabel/userdata)")
    result["metadata_node"] = _lookup(dev, ("metadata",), part_map=part_map)
    result["persist_node"] = _lookup(dev, ("persist",), part_map=part_map)

    anchor = userdata or boot_a
    if anchor:
        disk = whole_disk_for(anchor, dev, sysdir)
        if disk:
            result["disk"] = disk
        else:
            problems.append(f"cannot resolve the whole GPT disk that holds {anchor} "
                            f"(no parent disk node beside it and no sysfs entry)")

    slot_suffix = _active_slot_suffix()
    modem_names = ("modem_b", "modem", "modem_a") if slot_suffix == "_b" else MODEM_NAMES
    vendor_names = ("vendor_b", "vendor", "vendor_a") if slot_suffix == "_b" else VENDOR_NAMES

    modem = _lookup(dev, modem_names, part_map=part_map)
    if modem:
        result["modem_image"] = modem
    else:
        problems.append("modem image not found (looked for modem_a / modem / modem_b); firmware extraction needs it")

    vendor = _lookup(dev, vendor_names, part_map=part_map)
    if vendor:
        result["vendor_image"] = vendor
        result["vendor_source"] = "partition"
    else:
        super_node = _lookup(dev, ("super",), part_map=part_map)
        if not super_node:
            problems.append("vendor_a not found as a partition and no super partition exists "
                            "(looked for vendor_a / vendor / super)")
        else:
            result["super_node"] = super_node
            try:
                head = _read_super_head(super_node, super_reader)
            except ProbeError as exc:
                problems.append(str(exc))
                head = None
            if head is not None:
                extents, last_error = None, None
                try:
                    picked, extents = lp.partition_extents_any(head, vendor_names)
                    result["vendor_source"] = f"super:{picked}"
                except lp.LPError as exc:
                    last_error = exc
                if not extents:
                    problems.append(f"cannot locate vendor_a inside {super_node}: {last_error}")
                else:
                    result["vendor_extents"] = [[int(off), int(sz)] for off, sz in extents]
                    result["vendor_offset"] = extents[0][0]
                    result["vendor_size"] = sum(size for _off, size in extents)
                    if len(extents) != 1:
                        warnings.append(f"{result['vendor_source']} in {super_node} is split across {len(extents)} "
                                        "extents; direct extent extraction will be used")
                    else:
                        offset, size = extents[0]
                        if attach_loop:
                            try:
                                loop = map_loop(super_node, offset, size, runner=runner)
                                result["vendor_image"] = loop
                            except ProbeError as exc:
                                problems.append(f"vendor_a extent at {super_node}+{offset} ({size} B) found, "
                                                f"but mapping it failed: {exc}")
                        else:
                            warnings.append(f"vendor_a is a logical partition of {super_node} at offset {offset} "
                                            f"({size} B); pass --attach-loop (or use losetup) to expose it as a device")

    result["serial"] = serial_from_sysfs(sysdir)
    return result


def to_env(result: dict) -> str:
    """Shell-sourceable KEY=value lines for the ramdisk init."""
    extents = result.get("vendor_extents") or []
    extents_str = ",".join(f"{int(o)}:{int(s)}" for o, s in extents) if extents else ""
    mapping = (
        ("DISK", result.get("disk")),
        ("BOOT_A", result.get("boot_a")),
        ("BOOT_B", result.get("boot_b")),
        ("USERDATA_NODE", result.get("userdata_node")),
        ("METADATA_NODE", result.get("metadata_node")),
        ("PERSIST_NODE", result.get("persist_node")),
        ("MODEM_IMAGE", result.get("modem_image")),
        ("VENDOR_IMAGE", result.get("vendor_image")),
        ("VENDOR_SOURCE", result.get("vendor_source")),
        ("VENDOR_OFFSET", result.get("vendor_offset")),
        ("VENDOR_SIZE", result.get("vendor_size")),
        ("VENDOR_EXTENTS", extents_str),
        ("SUPER_NODE", result.get("super_node")),
        ("SERIAL", result.get("serial")),
    )
    lines = []
    for key, value in mapping:
        if value is None:
            lines.append(f"{key}=")
        elif isinstance(value, int):
            lines.append(f"{key}={value}")
        else:
            lines.append(f"{key}={shlex.quote(str(value))}")
    return "\n".join(lines)


def main(argv=None) -> int:
    """Small standalone entry point (python3 device_probe.py) mirroring the CLI subcommand."""
    import argparse
    p = argparse.ArgumentParser(description="read-only TB378FC device probe")
    p.add_argument("--dev-root", default="/dev")
    p.add_argument("--sys-root", default="/sys")
    p.add_argument("--env-file")
    p.add_argument("--attach-loop", action="store_true")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    res = probe(args.dev_root, args.sys_root, attach_loop=args.attach_loop)
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.env_file:
        Path(args.env_file).write_text(to_env(res) + "\n", encoding="utf-8")
    elif not args.json:
        print(to_env(res))
    for problem in res["problems"]:
        print(f"device-probe: {problem}", file=sys.stderr)
    for warning in res["warnings"]:
        print(f"device-probe: warning: {warning}", file=sys.stderr)
    return 0 if not res["problems"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
