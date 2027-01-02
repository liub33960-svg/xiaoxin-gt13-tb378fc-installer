# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for the read-only device probe (super LP metadata + /dev node discovery)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
sys.path.insert(0, str(V2 / "src" / "installer"))

from foxshuo import device_probe  # noqa: E402
from foxshuo import lp  # noqa: E402

SUPER_OFF = 24576
VENDOR_SECTORS = 2048
VENDOR_START_SECTOR = 1024


def build_super(*, vendor_name="vendor_a", vendor_extents=None) -> bytes:
    """Synthetic super: LP geometry at 4096 + metadata header/tables at SUPER_OFF (+512 KiB data)."""
    vendor_extents = vendor_extents or [(VENDOR_SECTORS, 0, VENDOR_START_SECTOR, 0)]
    # tables: partitions (52 B each) | extents (24 B each) | groups (0) | block_devices (64 B)
    parts = [(vendor_name, 0, 0, len(vendor_extents), 0), ("system_a", 0, 0, 0, 0)]
    p_raw = b"".join(struct.pack("<36sIIII", name.encode().ljust(36, b"\0"), attr, first, num, grp)
                     for name, attr, first, num, grp in parts)
    e_raw = b"".join(struct.pack("<QIQI", num, ttype, data, src) for num, ttype, data, src in vendor_extents)
    b_raw = struct.pack("<QIIQ36sI", 0, 1 << 20, 0, 64 << 20, b"super".ljust(36, b"\0"), 0)
    p_off = 0
    e_off = len(p_raw)
    g_off = e_off + len(e_raw)
    b_off = g_off
    tables = p_raw + e_raw + b_raw
    header = bytearray(128)
    struct.pack_into("<IHHI", header, 0, lp.HEADER_MAGIC, 10, 0, 128)
    struct.pack_into("<I", header, 44, len(tables))
    header[48:80] = hashlib.sha256(tables).digest()
    struct.pack_into("<III", header, 80, p_off, len(parts), 52)
    struct.pack_into("<III", header, 92, e_off, len(vendor_extents), 24)
    struct.pack_into("<III", header, 104, g_off, 0, 48)
    struct.pack_into("<III", header, 116, b_off, 1, 64)
    header[12:44] = hashlib.sha256(bytes(header)).digest()
    geometry = bytearray(52)
    struct.pack_into("<II", geometry, 0, lp.GEOMETRY_MAGIC, lp.GEOMETRY_STRUCT_SIZE)
    struct.pack_into("<III", geometry, 40, 65536, 2, 4096)
    geometry[8:40] = hashlib.sha256(bytes(geometry)).digest()
    total = max(SUPER_OFF + 4096, (VENDOR_START_SECTOR + VENDOR_SECTORS) * 512)
    blob = bytearray(total)
    blob[4096:4096 + 52] = geometry
    blob[SUPER_OFF:SUPER_OFF + 128] = header
    blob[SUPER_OFF + 128:SUPER_OFF + 128 + len(tables)] = tables
    # payload marker at the vendor extent so offset math can be checked
    off = VENDOR_START_SECTOR * lp.SECTOR_BYTES
    blob[off:off + 16] = b"VENDOR_EXT4_MARK"
    return bytes(blob)


class LpTests(unittest.TestCase):
    def test_geometry_and_metadata(self):
        super_blob = build_super()
        geom = lp.parse_geometry(super_blob, 4096)
        self.assertEqual((geom["metadata_max_size"], geom["metadata_slot_count"]), (65536, 2))
        meta = lp.find_metadata(super_blob)
        self.assertIn("vendor_a", meta["partitions"])
        self.assertEqual(meta["partitions"]["vendor_a"]["num_extents"], 1)
        self.assertEqual(lp.partition_extents(super_blob, "vendor_a"),
                         [(VENDOR_START_SECTOR * 512, VENDOR_SECTORS * 512)])
        off, size = lp.partition_extents(super_blob, "vendor_a")[0]
        self.assertEqual(super_blob[off:off + 16], b"VENDOR_EXT4_MARK")

    def test_vendor_fallback_name_and_errors(self):
        blob = build_super(vendor_name="vendor")
        self.assertEqual(lp.partition_extents(blob, "vendor")[0][1], VENDOR_SECTORS * 512)
        with self.assertRaises(lp.LPError) as ctx:
            lp.partition_extents(blob, "vendor_a")
        self.assertIn("vendor_a", str(ctx.exception))
        self.assertIn("vendor", str(ctx.exception))   # lists known partitions
        with self.assertRaises(lp.LPError) as ctx:
            lp.find_metadata(b"\x00" * 65536)
        self.assertIn("no LP metadata", str(ctx.exception))

    def test_empty_partition_and_multiple_extents(self):
        blob = build_super(vendor_extents=[(100, 0, 50, 0), (200, 0, 1000, 0)])
        self.assertEqual(lp.partition_extents(blob, "vendor_a"), [(50 * 512, 100 * 512), (1000 * 512, 200 * 512)])
        empty = build_super(vendor_extents=[(100, 0, 50, 0)])
        # "system_a" has 0 extents -> explicit error
        with self.assertRaises(lp.LPError) as ctx:
            lp.partition_extents(empty, "system_a")
        self.assertIn("no extents", str(ctx.exception))

    def test_bad_checksum_and_non_linear(self):
        blob = bytearray(build_super())
        blob[SUPER_OFF + 128 + 40] ^= 0xFF     # corrupt vendor_a entry in the tables
        with self.assertRaises(lp.LPError) as ctx:
            lp.find_metadata(bytes(blob))
        self.assertIn("metadata", str(ctx.exception))
        blob = bytearray(build_super())
        # corrupt header checksum field itself (stored vs computed)
        blob[SUPER_OFF + 12] ^= 0xFF
        with self.assertRaises(lp.LPError) as ctx:
            lp.find_metadata(bytes(blob))
        self.assertIn("checksum", str(ctx.exception))
        zero = build_super(vendor_extents=[(100, 1, 50, 0)])   # TARGET_TYPE_ZERO
        with self.assertRaises(lp.LPError) as ctx:
            lp.partition_extents(zero, "vendor_a")
        self.assertIn("not linear", str(ctx.exception))
        other_dev = build_super(vendor_extents=[(100, 0, 50, 2)])
        with self.assertRaises(lp.LPError) as ctx:
            lp.partition_extents(other_dev, "vendor_a")
        self.assertIn("block device 2", str(ctx.exception))

    def test_bad_geometry(self):
        blob = bytearray(build_super())
        blob[4096:4100] = b"\x00\x00\x00\x00"
        with self.assertRaises(lp.LPError) as ctx:
            lp.parse_geometry(bytes(blob), 4096)
        self.assertIn("magic", str(ctx.exception))
        blob = bytearray(build_super())
        blob[4096 + 40] ^= 0x01
        with self.assertRaises(lp.LPError) as ctx:
            lp.parse_geometry(bytes(blob), 4096)
        self.assertIn("checksum", str(ctx.exception))


def make_dev(root: Path, *, entries: dict[str, str], nodes: tuple[str, ...]) -> tuple[Path, Path]:
    dev = root / "dev"
    by_name = dev / "block" / "by-name"
    by_name.mkdir(parents=True)
    (dev / "disk" / "by-partlabel").mkdir(parents=True)
    for name in nodes:
        (dev / "block" / name).write_bytes(b"")
    for name, target in entries.items():
        link = by_name / name
        link.symlink_to(Path("..") / target)
    sysroot = root / "sys"
    sysroot.mkdir()
    return dev, sysroot


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_probe_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.super_blob = build_super()

    def _standard(self):
        return make_dev(
            self.tmp,
            entries={"boot_a": "sda17", "boot_b": "sda16", "userdata": "sda18",
                     "modem_a": "sda1", "super": "sda5"},
            nodes=("sda", "sda1", "sda5", "sda16", "sda17", "sda18"),
        )

    def test_probe_resolves_everything_with_super_vendor(self):
        dev, sysroot = self._standard()
        res = device_probe.probe(dev, sysroot, super_reader=lambda path: self.super_blob)
        self.assertEqual(res["problems"], [])
        self.assertEqual(Path(res["boot_a"]).name, "sda17")
        self.assertEqual(Path(res["boot_b"]).name, "sda16")
        self.assertEqual(Path(res["userdata_node"]).name, "sda18")
        self.assertEqual(Path(res["disk"]).name, "sda")
        self.assertEqual(Path(res["modem_image"]).name, "sda1")
        self.assertEqual(res["vendor_source"], "super:vendor_a")
        self.assertEqual(res["vendor_offset"], VENDOR_START_SECTOR * 512)
        self.assertEqual(res["vendor_size"], VENDOR_SECTORS * 512)
        self.assertIsNone(res["vendor_image"])
        self.assertTrue(any("--attach-loop" in w for w in res["warnings"]))

    def test_probe_attaches_loop(self):
        dev, sysroot = self._standard()
        calls = []

        class Done:
            returncode = 0
            stdout = "/dev/loop0\n"
            stderr = ""

        def runner(cmd):
            calls.append(cmd)
            return Done()

        res = device_probe.probe(dev, sysroot, attach_loop=True, runner=runner,
                                 super_reader=lambda path: self.super_blob)
        self.assertEqual(res["problems"], [])
        self.assertEqual(res["vendor_image"], "/dev/loop0")
        self.assertEqual(calls[0][0], "losetup")
        for token in ("--find", "--show", "--read-only", "--offset", str(VENDOR_START_SECTOR * 512),
                      "--sizelimit", str(VENDOR_SECTORS * 512)):
            self.assertIn(token, calls[0])
        self.assertTrue(calls[0][-1].endswith("sda5"))

    def test_losetup_failure_is_reported_clearly(self):
        dev, sysroot = self._standard()

        class Fail:
            returncode = 1
            stdout = ""
            stderr = "losetup: cannot find an unused loop device\n"

        res = device_probe.probe(dev, sysroot, attach_loop=True, runner=lambda cmd: Fail(),
                                 super_reader=lambda path: self.super_blob)
        self.assertIsNone(res["vendor_image"])
        self.assertTrue(any("mapping it failed" in p and "losetup failed" in p for p in res["problems"]))

    def test_vendor_partition_takes_precedence_over_super(self):
        dev, sysroot = make_dev(
            self.tmp,
            entries={"boot_a": "sda17", "boot_b": "sda16", "userdata": "sda18",
                     "modem": "sda1", "vendor_a": "sda19", "super": "sda5"},
            nodes=("sda", "sda1", "sda5", "sda16", "sda17", "sda18", "sda19"),
        )
        res = device_probe.probe(dev, sysroot, super_reader=lambda p: (_ for _ in ()).throw(AssertionError("super read")))
        self.assertEqual(res["problems"], [])
        self.assertEqual(res["vendor_source"], "partition")
        self.assertEqual(Path(res["vendor_image"]).name, "sda19")

    def test_missing_nodes_report_problems_and_still_write_env(self):
        dev, sysroot = make_dev(self.tmp, entries={}, nodes=())
        env_file = self.tmp / "board.env"
        rc = device_probe.main(["--dev-root", str(dev), "--sys-root", str(sysroot),
                                "--env-file", str(env_file)])
        self.assertEqual(rc, 1)
        text = env_file.read_text()
        self.assertIn("DISK=\n", text)
        self.assertIn("BOOT_A=\n", text)
        joined = " ".join(line for line in (device_probe.probe(dev, sysroot)["problems"]))
        for needle in ("boot_a", "userdata", "modem", "vendor_a", "super"):
            self.assertIn(needle, joined)

    def test_boot_b_missing_is_only_a_warning(self):
        dev, sysroot = make_dev(
            self.tmp,
            entries={"boot_a": "sda17", "userdata": "sda18", "modem_a": "sda1", "vendor_a": "sda19"},
            nodes=("sda", "sda1", "sda17", "sda18", "sda19"),
        )
        res = device_probe.probe(dev, sysroot)
        self.assertEqual(res["problems"], [])
        self.assertIn("boot_b not found", res["warnings"][0])

    def test_unusable_super_metadata_is_reported(self):
        dev, sysroot = self._standard()
        res = device_probe.probe(dev, sysroot, super_reader=lambda path: b"\x00" * 65536)
        self.assertTrue(any("cannot locate vendor_a" in p and "no LP metadata" in p for p in res["problems"]))
        res = device_probe.probe(dev, sysroot, super_reader=lambda path: (_ for _ in ()).throw(
            device_probe.ProbeError("cannot read /dev/block/sda5: EIO")))
        self.assertTrue(any("EIO" in p for p in res["problems"]))

    def test_sysfs_parent_disk_and_suffix_strip(self):
        self.assertEqual(device_probe.strip_partition_suffix("sda18"), "sda")
        self.assertEqual(device_probe.strip_partition_suffix("mmcblk0p5"), "mmcblk0")
        self.assertEqual(device_probe.strip_partition_suffix("nvme0n1p3"), "nvme0n1")
        self.assertEqual(device_probe.strip_partition_suffix("loop0p1"), "loop0")
        self.assertEqual(device_probe.strip_partition_suffix("sda"), "sda")
        dev = self.tmp / "dev2"
        (dev / "block").mkdir(parents=True)
        (dev / "block" / "sde18").write_bytes(b"")
        (dev / "block" / "sde").write_bytes(b"")
        sysroot = self.tmp / "sys2"
        sysdir = sysroot / "devices" / "x" / "block" / "sde" / "sde18"
        sysdir.mkdir(parents=True)
        (sysroot / "class" / "block").mkdir(parents=True)
        (sysroot / "class" / "block" / "sde18").symlink_to(sysdir)
        self.assertEqual(Path(device_probe.whole_disk_for(str(dev / "block" / "sde18"), dev, sysroot)).name, "sde")
        # no sysfs and no disk node -> None
        self.assertIsNone(device_probe.whole_disk_for(str(dev / "block" / "sdq99"), dev, sysroot))

    def test_env_quoting_and_cli(self):
        env = device_probe.to_env({"disk": "/dev/block/sda", "boot_a": "/dev/block/sda17",
                                   "vendor_offset": 123, "userdata_node": "/dev/block/a b"})
        self.assertIn("DISK=/dev/block/sda\n", env + "\n")
        self.assertIn("VENDOR_OFFSET=123\n", env + "\n")
        self.assertIn("USERDATA_NODE='/dev/block/a b'", env)
        self.assertIn("BOOT_B=\n", env + "\n")

        dev, sysroot = self._standard()
        env_file = self.tmp / "run" / "board.env"
        env_file.parent.mkdir()
        # CLI subcommand over the real package (super is empty -> vendor problem, but nodes resolve)
        env = dict(os.environ, PYTHONPATH=str(V2 / "src" / "installer"))
        proc = subprocess.run([sys.executable, "-m", "foxshuo", "device-probe", "--dev-root", str(dev),
                               "--sys-root", str(sysroot), "--env-file", str(env_file), "--json"],
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 1)           # vendor_a not resolvable from the empty super
        data = json.loads(proc.stdout)
        self.assertEqual(Path(data["disk"]).name, "sda")
        self.assertIn("DISK=", env_file.read_text())
        self.assertIn("device-probe:", proc.stderr)

    def test_multi_extent_vendor_uses_warning_not_problem_and_populates_extents(self):
        dev, sysroot = self._standard()
        multi = build_super(vendor_extents=[(100, 0, 50, 0), (200, 0, 1000, 0)])
        res = device_probe.probe(dev, sysroot, attach_loop=True, super_reader=lambda _p: multi)
        self.assertEqual(res["problems"], [])
        self.assertIsNone(res["vendor_image"])
        self.assertEqual(res["vendor_extents"], [[50 * 512, 100 * 512], [1000 * 512, 200 * 512]])
        self.assertEqual(res["vendor_offset"], 50 * 512)
        self.assertEqual(res["vendor_size"], 300 * 512)
        self.assertTrue(any("split across 2 extents" in w for w in res["warnings"]))
        env_text = device_probe.to_env(res)
        self.assertIn("VENDOR_EXTENTS=25600:51200,512000:102400", env_text)

    def test_slot_b_prefers_modem_b_and_vendor_b(self):
        dev, sysroot = make_dev(
            self.tmp,
            entries={"boot_a": "sda17", "boot_b": "sda16", "userdata": "sda18",
                     "modem_a": "sda1", "modem_b": "sda2", "vendor_a": "sda19", "vendor_b": "sda20"},
            nodes=("sda", "sda1", "sda2", "sda16", "sda17", "sda18", "sda19", "sda20"),
        )
        from unittest import mock
        with mock.patch.object(device_probe, "_active_slot_suffix", return_value="_b"):
            res = device_probe.probe(dev, sysroot)
        self.assertEqual(res["problems"], [])
        self.assertEqual(Path(res["modem_image"]).name, "sda2")
        self.assertEqual(Path(res["vendor_image"]).name, "sda20")


if __name__ == "__main__":
    unittest.main()
