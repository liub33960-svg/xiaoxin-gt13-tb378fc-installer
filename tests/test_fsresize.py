# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for the on-tablet userdata filesystem resize wrapper (ext4/f2fs, mount gate, failure codes)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(V2 / "src" / "installer"))

import disk_fixture  # noqa: E402
from foxshuo import fsprobe, fsresize  # noqa: E402
from foxshuo.agent import TabletAgent  # noqa: E402
from foxshuo.disk import FileDisk  # noqa: E402
from foxshuo.gpt import read_table  # noqa: E402
from foxshuo.device_check import inspect_table  # noqa: E402
from test_session import BOARD, USED_20G, MemDisk  # noqa: E402


class FakeRunner:
    def __init__(self, codes=None):
        self.codes = dict(codes or {})
        self.calls = []

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        return self.codes.get(argv[0], 0), f"{argv[0]} output"


NODE = "/dev/disk/by-partlabel/userdata"
UNMOUNTED = "sysfs /sys sysfs rw 0 0\n/dev/sde18 / ext4 rw 0 0\ntmpfs /tmp tmpfs rw 0 0\n"


class ResizeTests(unittest.TestCase):
    def test_ext4_order_and_commands(self):
        runner = FakeRunner()
        res = fsresize.resize_userdata(85_000_000_000, "ext4", node=NODE, runner=runner,
                                       mounts_text=UNMOUNTED)
        self.assertEqual(runner.calls, [["e2fsck", "-f", "-y", NODE],
                                        ["resize2fs", NODE, "85000000000"]])
        self.assertEqual([s["rc"] for s in res["steps"]], [0, 0])
        self.assertEqual(res["fs"], "ext4")

    def test_f2fs_uses_resize_f2fs(self):
        runner = FakeRunner()
        fsresize.resize_userdata(123, "f2fs", node="/dev/sde19", runner=runner, mounts_text=UNMOUNTED)
        self.assertEqual(runner.calls, [["resize.f2fs", "-t", "123", "/dev/sde19"]])

    def test_mounted_device_is_refused_before_any_command(self):
        runner = FakeRunner()
        mounts = "/dev/sde18 /data f2fs rw 0 0\n"
        for node in ("/dev/sde18", "/dev/sde", NODE):
            extra = ("/dev/sde",)
            with self.assertRaises(fsresize.ResizeError) as ctx:
                fsresize.resize_userdata(1000, "ext4", node=node, runner=runner, mounts_text=mounts,
                                         extra_nodes=extra if node == NODE else ())
            self.assertIn("mounted", str(ctx.exception))
        self.assertEqual(runner.calls, [])

    def test_partition_of_mounted_whole_disk_is_refused(self):
        self.assertTrue(fsresize.mount_problems("/dev/sde18 /data ext4 rw 0 0\n", "/dev/sde"))
        self.assertTrue(fsresize.mount_problems("/dev/mmcblk0p5 /data ext4 rw 0 0\n", "/dev/mmcblk0"))
        self.assertFalse(fsresize.mount_problems(UNMOUNTED, NODE))

    def test_e2fsck_failure_aborts_before_resize2fs(self):
        runner = FakeRunner({"e2fsck": 4})
        with self.assertRaises(fsresize.ResizeError) as ctx:
            fsresize.resize_userdata(10, "ext4", node=NODE, runner=runner, mounts_text=UNMOUNTED)
        self.assertIn("e2fsck failed (rc=4)", str(ctx.exception))
        self.assertEqual(len(runner.calls), 1)

    def test_resize2fs_failure_is_reported(self):
        runner = FakeRunner({"resize2fs": 1})
        with self.assertRaises(fsresize.ResizeError) as ctx:
            fsresize.resize_userdata(10, "ext4", node=NODE, runner=runner, mounts_text=UNMOUNTED)
        self.assertIn("resize2fs failed (rc=1)", str(ctx.exception))

    def test_unknown_fs_and_bad_size(self):
        with self.assertRaises(fsresize.ResizeError):
            fsresize.resize_userdata(10, "btrfs", runner=FakeRunner(), mounts_text=UNMOUNTED)
        with self.assertRaises(fsresize.ResizeError):
            fsresize.resize_userdata(0, "ext4", runner=FakeRunner(), mounts_text=UNMOUNTED)

    def test_mounts_file_is_read_and_missing_file_reported(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "mounts"
            path.write_text(UNMOUNTED)
            runner = FakeRunner()
            fsresize.resize_userdata(5, "ext4", runner=runner, mounts_path=str(path))
            self.assertEqual(len(runner.calls), 2)
            with self.assertRaises(fsresize.ResizeError):
                fsresize.resize_userdata(5, "ext4", runner=runner, mounts_path=str(Path(td) / "nope"))

    def test_make_resizer_matches_agent_protocol(self):
        runner = FakeRunner()
        resizer = fsresize.make_resizer(NODE, runner=runner, mounts_path="/nonexistent-should-fail")
        # mounts path missing -> ResizeError; now give it a real table
        with self.assertRaises(fsresize.ResizeError):
            resizer(100, "ext4")
        with tempfile.TemporaryDirectory() as td:
            mounts = Path(td) / "mounts"
            mounts.write_text(UNMOUNTED)
            resizer = fsresize.make_resizer(NODE, runner=runner, mounts_path=str(mounts))
            res = resizer(100, "ext4")
            self.assertEqual(res["new_bytes"], 100)


class AgentIntegrationTests(unittest.TestCase):
    def test_apply_gpt_runs_real_resizer_before_writing_gpt(self):
        with tempfile.TemporaryDirectory() as td:
            disk_path = Path(td) / "stock.img"
            disk_fixture.make_disk(disk_path, BOARD)
            runner = FakeRunner()
            mounts = Path(td) / "mounts"
            mounts.write_text(UNMOUNTED)
            agent = TabletAgent(FileDisk(disk_path, writable=True), BOARD,
                                boot_a=MemDisk(96 << 20), boot_b=MemDisk(96 << 20),
                                fs_resizer=fsresize.make_resizer(NODE, runner=runner, mounts_path=str(mounts)))
            agent.op_inspect({}, b"")
            plan = agent.op_plan({"mode": "A", "userdata_used_bytes": USED_20G, "userdata_fs": "ext4"}, b"")
            items = agent.op_backup_info({}, b"")["items"]
            agent.op_backup_ack({"entries": {i["name"]: i["sha256"] for i in items}}, b"")
            res = agent.op_apply_gpt({}, b"")
            self.assertTrue(res["applied"])
            self.assertEqual(res["userdata_fs_shrunk_to"], plan["userdata"]["new_bytes"])
            self.assertEqual(runner.calls[1], ["resize2fs", NODE, str(plan["userdata"]["new_bytes"])])
            with FileDisk(disk_path) as disk:
                info = inspect_table(read_table(disk, sector=BOARD.sector_bytes), BOARD)
                self.assertEqual(info.layout, "dual")
            agent.disk.close()

    def test_apply_gpt_refused_when_userdata_mounted(self):
        with tempfile.TemporaryDirectory() as td:
            disk_path = Path(td) / "stock.img"
            disk_fixture.make_disk(disk_path, BOARD)
            mounts = Path(td) / "mounts"
            mounts.write_text("/dev/sde18 /data ext4 rw 0 0\n")
            runner = FakeRunner()
            resizer = fsresize.make_resizer("/dev/sde18", runner=runner, mounts_path=str(mounts))
            agent = TabletAgent(FileDisk(disk_path, writable=True), BOARD,
                                boot_a=MemDisk(96 << 20), boot_b=MemDisk(96 << 20), fs_resizer=resizer)
            agent.op_inspect({}, b"")
            agent.op_plan({"mode": "A", "userdata_used_bytes": USED_20G}, b"")
            items = agent.op_backup_info({}, b"")["items"]
            agent.op_backup_ack({"entries": {i["name"]: i["sha256"] for i in items}}, b"")
            with self.assertRaises(fsresize.ResizeError):
                agent.op_apply_gpt({}, b"")
            self.assertEqual(runner.calls, [])
            with FileDisk(disk_path) as disk:
                self.assertEqual(inspect_table(read_table(disk, sector=BOARD.sector_bytes), BOARD).layout,
                                 "stock")
            agent.disk.close()


class F2fsProbeTests(unittest.TestCase):
    def test_parse_dump_f2fs_and_probe_partition(self):
        sample = (
            "Info: Segments per section = 1\n"
            "Info: log_blocksize = 12\n"
            "valid_block_count                    \t: 5242880\n"
        )
        self.assertEqual(fsprobe.parse_dump_f2fs(sample), 5242880 * 4096)
        self.assertIsNone(fsprobe.parse_dump_f2fs("no counts here"))

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "f2fs.img"
            buf = bytearray(8192)
            import struct
            struct.pack_into("<I", buf, 1024, fsprobe.F2FS_MAGIC)
            img.write_bytes(bytes(buf))
            with FileDisk(img) as disk:
                class _Proc:
                    returncode = 0
                    stdout = sample
                    stderr = ""
                info = fsprobe.probe_partition(disk, 0, node_path="/dev/sde18", runner=lambda _c: _Proc())
                self.assertEqual(info["fs"], "f2fs")
                self.assertEqual(info["used_bytes"], 5242880 * 4096)

    def test_wipe_userdata_and_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ud = root / "userdata.img"
            md = root / "metadata.img"
            ud.write_bytes(b"\xA5" * (2 << 20))
            md.write_bytes(b"\x5A" * (1 << 20))
            mounts = root / "mounts"
            mounts.write_text(UNMOUNTED)
            res = fsresize.resize_userdata(1 << 30, "wipe", node=str(ud), metadata_node=str(md),
                                           mounts_path=str(mounts))
            self.assertEqual(res["fs"], "wipe")
            self.assertEqual(ud.read_bytes(), b"\x00" * (2 << 20))
            self.assertEqual(md.read_bytes(), b"\x00" * (1 << 20))


if __name__ == "__main__":
    unittest.main()
