# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Phase 2 core tests (pure Python, run on any host): GPT, inspection, plans, store, firmware."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src" / "installer"))

from disk_fixture import make_disk, stock_table  # noqa: E402
from foxshuo import cli  # noqa: E402
from foxshuo.board import load_board  # noqa: E402
from foxshuo.device_check import ANDROID_USERDATA_GUID, inspect_table  # noqa: E402
from foxshuo.disk import FileDisk  # noqa: E402
from foxshuo.firmware import load_manifest, verify_dir  # noqa: E402
from foxshuo.fsprobe import probe_bytes  # noqa: E402
from foxshuo.gpt import Entry, PartitionTable, geometry, read_table, write_table  # noqa: E402
from foxshuo.plan import PlanError, plan_install, plan_upgrade  # noqa: E402
from foxshuo.store import (StoreError, StoreGeometry, StoreWriter, parse_header, store_header,  # noqa: E402
                           store_pages, verify_store)

GIB = 1 << 30


class BoardTests(unittest.TestCase):
    def test_board_facts(self):
        b = load_board()
        self.assertEqual(len(b.protected), 17)
        self.assertEqual(b.userdata_first, 6365608)
        self.assertEqual(b.accepted_disk_sectors, frozenset({61390848, 123871232}))
        self.assertEqual(b.alignment_sectors, 2048)
        self.assertEqual(b.protected[5].name, "persist")
        self.assertEqual(b.protected[-1].name, "dataext_b")
        self.assertEqual(b.apfs_type_guid, "7C3457EF-0000-11AA-AA11-00306543ECAC")


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_v2_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class GptTests(TempDirCase):
    def test_stock_disk_roundtrip(self):
        b = load_board()
        path = make_disk(self.tmp / "stock.img", b)
        with FileDisk(path, writable=True) as disk:
            t = read_table(disk, sector=4096)
            self.assertEqual(t.source, "primary")
            self.assertEqual(t.problems, [])
            self.assertEqual(t.last_usable, 61390842)
            self.assertEqual(t.numbered_count(), 18)
            self.assertEqual(t.entries[17].name, "userdata")
            self.assertEqual(t.entries[17].unique_guid, "00000000-0000-4000-8000-000000000018")
            info = inspect_table(t, b)
            self.assertTrue(info.ok, info.problems)
            self.assertEqual(info.layout, "stock")
            self.assertEqual(info.userdata["size_bytes"], (61390842 - 6365608 + 1) * 4096)

    def test_primary_damaged_falls_back_to_backup(self):
        b = load_board()
        path = make_disk(self.tmp / "damaged.img", b)
        with FileDisk(path, writable=True) as disk:
            disk.write(4096 + 16, b"\xde\xad\xbe\xef")  # break header CRC
            disk.flush()
        with FileDisk(path) as disk:
            t = read_table(disk, sector=4096)
            self.assertEqual(t.source, "backup")
            self.assertTrue(any("recovered from backup" in p for p in t.problems))
            info = inspect_table(t, b)
            self.assertFalse(info.ok)
            self.assertTrue(any("primary GPT copy is damaged" in p for p in info.problems))

    def test_protected_tamper_detected(self):
        b = load_board()
        table = stock_table(b)
        persist = table.entries[5]
        table.set_entry(6, Entry(persist.type_guid, persist.unique_guid, persist.first, persist.last - 1,
                                 persist.attributes, persist.name))
        info = inspect_table(table, b)
        self.assertFalse(info.ok)
        self.assertTrue(any("partition 6" in p for p in info.problems))
        with self.assertRaises(PlanError):
            plan_install(table, b, macos_gib=64, userdata_used_bytes=10 * GIB)

    def test_slot_b_swapped_type_guids_accepted_and_half_swap_refused(self):
        b = load_board()
        swapped = stock_table(b)
        for a_idx, b_idx in ((11, 12), (16, 17)):
            ea, eb = swapped.entries[a_idx - 1], swapped.entries[b_idx - 1]
            swapped.set_entry(a_idx, Entry(eb.type_guid, ea.unique_guid, ea.first, ea.last, ea.attributes, ea.name))
            swapped.set_entry(b_idx, Entry(ea.type_guid, eb.unique_guid, eb.first, eb.last, eb.attributes, eb.name))
        info = inspect_table(swapped, b)
        self.assertTrue(info.ok, info.problems)
        self.assertEqual(info.layout, "stock")

        # Half-swapped / duplicated Type GUID must still be rejected
        half = stock_table(b)
        e11 = half.entries[10]
        e12 = half.entries[11]
        half.set_entry(11, Entry(e12.type_guid, e11.unique_guid, e11.first, e11.last, e11.attributes, e11.name))
        bad_info = inspect_table(half, b)
        self.assertFalse(bad_info.ok)
        self.assertTrue(any("partially swapped" in p for p in bad_info.problems))

    def test_wrong_disk_sector_count_refused(self):
        b = load_board()
        table = stock_table(b, total_sectors=50000000)
        info = inspect_table(table, b)
        self.assertFalse(info.ok)
        self.assertTrue(any("sectors" in p for p in info.problems))

    def test_corrupt_entries_crc_refused(self):
        b = load_board()
        path = make_disk(self.tmp / "badcrc.img", b)
        with FileDisk(path, writable=True) as disk:
            raw = bytearray(disk.read(8192, 16384))
            raw[0] ^= 0xFF
            disk.write(8192, bytes(raw))
            disk.flush()
        with FileDisk(path) as disk:
            t = read_table(disk, sector=4096)
            self.assertEqual(t.source, "backup")

    def test_qualcomm_32_entry_16kib_reserved_gpt(self):
        b = load_board()
        base = stock_table(b)
        table = PartitionTable(
            sector=4096,
            total_sectors=base.total_sectors,
            disk_guid=base.disk_guid,
            first_usable=6,
            last_usable=base.total_sectors - 6,
            entries=list(base.entries[:32]),
            entries_count=32,
            entry_size=128,
        )
        path = self.tmp / "qcom32.img"
        with open(path, "wb") as fh:
            fh.truncate(base.total_sectors * 4096)
        from foxshuo.gpt import GPTError, protective_mbr  # noqa: E402
        with FileDisk(path, writable=True) as disk:
            disk.write(0, protective_mbr(base.total_sectors))
            write_table(disk, table)
        with FileDisk(path) as disk:
            parsed = read_table(disk, sector=4096)
            self.assertEqual(parsed.entries_count, 32)
            self.assertEqual(parsed.first_usable, 6)
            self.assertEqual(parsed.last_usable, base.total_sectors - 6)
            self.assertEqual(parsed.problems, [])
            info = inspect_table(parsed, b)
            self.assertTrue(info.ok, info.problems)
        # Overlapping usable bounds inside header/entries must still be rejected
        bad = PartitionTable(
            sector=4096, total_sectors=base.total_sectors, disk_guid=base.disk_guid,
            first_usable=2, last_usable=base.total_sectors - 6,
            entries=list(base.entries[:32]), entries_count=32, entry_size=128,
        )
        with FileDisk(path, writable=True) as disk:
            write_table(disk, bad)
        with FileDisk(path) as disk:
            with self.assertRaises(GPTError):
                read_table(disk, sector=4096, allow_backup_fallback=False)


class PlanTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.b = load_board()
        self.stock_path = make_disk(self.tmp / "stock.img", self.b)
        with FileDisk(self.stock_path) as disk:
            self.stock = read_table(disk, sector=4096)

    def test_plan_install_default_128gib(self):
        b = self.b
        plan = plan_install(self.stock, b, userdata_used_bytes=20 * GIB)
        self.assertGreaterEqual(plan.macos.size_bytes(4096), 128 * GIB)
        self.assertLess(plan.macos.size_bytes(4096), 128 * GIB + b.alignment_bytes)
        self.assertEqual(plan.macos.first % 2048, 0, "macos start must be 8 MiB aligned")
        self.assertEqual(plan.macos.last, self.stock.last_usable)
        self.assertLessEqual(plan.macos.last, self.stock.last_usable)
        self.assertEqual(plan.userdata_new.last + 1, plan.macos.first)
        self.assertGreaterEqual(plan.userdata_new.size_bytes(4096), 20 * GIB + b.userdata_margin_bytes)
        self.assertEqual(plan.macos.type_guid, b.apfs_type_guid)
        # protected prefix and userdata identity untouched
        for i in range(17):
            self.assertEqual(plan.table_new.entries[i], self.stock.entries[i])
        self.assertEqual(plan.userdata_new.unique_guid, self.stock.entries[17].unique_guid)
        self.assertEqual(plan.userdata_new.type_guid, ANDROID_USERDATA_GUID)
        self.assertEqual(plan.table_new.numbered_count(), 19)
        self.assertGreaterEqual(plan.max_macos_gib, 128)
        self.assertTrue(plan.shrink)

    def test_apply_then_inspect_and_upgrade(self):
        b = self.b
        plan = plan_install(self.stock, b, userdata_used_bytes=20 * GIB)
        with FileDisk(self.stock_path, writable=True) as disk:
            write_table(disk, plan.table_new)
        with FileDisk(self.stock_path) as disk:
            fresh = read_table(disk, sector=4096)
        info = inspect_table(fresh, b)
        self.assertTrue(info.ok, info.problems)
        self.assertEqual(info.layout, "dual")
        self.assertEqual(info.macos["size_bytes"], plan.macos.size_bytes(4096))
        self.assertGreaterEqual(info.macos["size_bytes"], 128 * GIB)
        # idempotent: running mode A again on a dual disk is refused
        with self.assertRaises(PlanError):
            plan_install(fresh, b, userdata_used_bytes=20 * GIB, macos_gib=64)
        up = plan_upgrade(fresh, b)
        self.assertEqual(up.macos_entry.first, plan.macos.first)
        self.assertEqual(up.geometry.partition_bytes, plan.macos.size_bytes(4096))
        self.assertEqual(up.geometry.pages, StoreGeometry(plan.macos.size_bytes(4096)).pages)

    def test_explicit_64gib_and_explicit_too_big(self):
        b = self.b
        plan = plan_install(self.stock, b, macos_gib=64, userdata_used_bytes=20 * GIB)
        self.assertGreaterEqual(plan.macos.size_bytes(4096), 64 * GIB)
        self.assertLess(plan.macos.size_bytes(4096), 64 * GIB + b.alignment_bytes)
        self.assertGreater(plan.userdata_new.size_bytes(4096), 128 * GIB)
        with self.assertRaises(PlanError):
            plan_install(self.stock, b, macos_gib=200, userdata_used_bytes=20 * GIB)

    def test_used_reduces_default_size(self):
        b = self.b
        # 100 GiB used: 128 + 100+1 > 234 GiB tail -> default drops below 128 but stays >= 64
        plan = plan_install(self.stock, b, userdata_used_bytes=100 * GIB)
        self.assertTrue(64 <= plan.macos.size_bytes(4096) // GIB < 128)
        # 219 GiB used leaves no room for 64 GiB macos + 1 GiB margin
        with self.assertRaises(PlanError):
            plan_install(self.stock, b, userdata_used_bytes=219 * GIB)

    def test_unknown_usage_without_flag_refused_when_strict(self):
        b = self.b
        with self.assertRaises(PlanError):
            plan_install(self.stock, b, strict_usage=True)
        plan = plan_install(self.stock, b)
        self.assertGreaterEqual(plan.macos.size_bytes(4096), 128 * GIB)  # 128 fits while keeping 16 GiB
        self.assertLess(plan.macos.size_bytes(4096), 128 * GIB + b.alignment_bytes)

    def test_f2fs_plan_mentions_resize_tool(self):
        b = self.b
        plan = plan_install(self.stock, b, userdata_fs="f2fs", userdata_used_bytes=30 * GIB)
        self.assertTrue(any("resize.f2fs" in s for s in plan.shrink))
        self.assertTrue(any("f2fs" in w for w in plan.warnings))

    def test_v1_dual_layout_upgrade_dynamic_size(self):
        """The verified v1 layout: userdata 80 GiB + macos LBA 27337216..61390842 (0x2079DFB000 bytes)."""
        b = self.b
        table = stock_table(b)
        table.set_entry(18, Entry(ANDROID_USERDATA_GUID, "00000000-0000-4000-8000-000000000018",
                                  b.userdata_first, 27337215, 0, "userdata"))
        table.set_entry(19, Entry(b.apfs_type_guid, "00000000-0000-4000-8000-000000000019",
                                  27337216, 61390842, 0, "macos"))
        info = inspect_table(table, b)
        self.assertTrue(info.ok, info.problems)
        self.assertEqual(info.layout, "dual")
        up = plan_upgrade(table, b)
        self.assertEqual(up.geometry.partition_bytes, 0x2079DFB000)
        self.assertEqual(up.geometry.pages, 34052352)
        self.assertEqual(up.geometry.logical_bytes, 34052352 * 4096)
        self.assertEqual(up.geometry.bitmap_blocks, 1040)
        self.assertEqual(up.geometry.first_page_block, 1041)

    def test_upgrade_on_stock_refused(self):
        with self.assertRaises(PlanError):
            plan_upgrade(self.stock, self.b)

    def test_96gib_macos_dynamic(self):
        b = self.b
        table = stock_table(b)
        last_usable = table.last_usable
        m_first = last_usable + 1 - 96 * GIB // 4096
        table.set_entry(18, Entry(ANDROID_USERDATA_GUID, "00000000-0000-4000-8000-000000000018",
                                  b.userdata_first, m_first - 1, 0, "userdata"))
        table.set_entry(19, Entry(b.apfs_type_guid, "00000000-0000-4000-8000-000000000019",
                                  m_first, last_usable, 0, "macos"))
        up = plan_upgrade(table, b)
        self.assertEqual(up.geometry.partition_bytes, 96 * GIB)
        self.assertEqual(up.geometry.pages, 25164800)


class StoreTests(TempDirCase):
    def test_store_pages_matches_upstream_values(self):
        self.assertEqual(store_pages(0x2079DFB000), 34052352)
        self.assertEqual(store_pages(128 * GIB), 33553152)
        self.assertEqual(store_pages(96 * GIB), 25164800)
        self.assertEqual(store_pages(0x1400058000), 20970752)

    def test_header_roundtrip(self):
        header = store_header(34052352, 1234)
        parsed = parse_header(header)
        self.assertTrue(parsed["valid"], parsed["errors"])
        self.assertEqual(parsed["pages"], 34052352)
        self.assertEqual(parsed["present"], 1234)
        self.assertEqual(parsed["flags"], 5)
        self.assertEqual(parsed["generation"], 1)
        # any single-bit flip is rejected
        for pos in (0, 30, 60, 63, 64, 100, 124, 4095):
            bad = bytearray(header)
            bad[pos] ^= 1
            self.assertFalse(parse_header(bytes(bad))["valid"], f"flip at {pos} accepted")

    def test_writer_full_flow_and_rules(self):
        b = load_board()
        total = 60000  # tiny synthetic disk (sectors)
        path = make_disk(self.tmp / "small.img", b, total_sectors=total)
        part_first = 1000
        part_bytes = 8 * (1 << 20)
        geo = StoreGeometry(part_bytes)
        self.assertEqual(geo.pages, 1792)
        self.assertEqual(geo.bitmap_blocks, 1)
        self.assertEqual(geo.first_page_block, 2)
        bitmap = bytearray(geo.bitmap_bytes)
        for page in (0, 1, 2, 3, 100):
            bitmap[page >> 3] |= 1 << (page & 7)
        with FileDisk(path, writable=True) as disk:
            w = StoreWriter(disk, part_first, geo)
            with self.assertRaises(StoreError):
                w.write_pages(0, bytes(4096))
            sha_bitmap = w.begin(bytes(bitmap))
            self.assertEqual(sha_bitmap, hashlib.sha256(bytes(bitmap)).hexdigest())
            # header block is still zero before finish()
            self.assertEqual(disk.read(part_first * 4096, 16), bytes(16))
            chunk = bytes(range(256)) * 16  # 4096 B
            seg = w.write_pages(0, chunk * 4, expected_sha256=hashlib.sha256(chunk * 4).hexdigest())
            self.assertEqual(seg["pages"], 4)
            with self.assertRaises(StoreError):
                w.write_pages(0, chunk, expected_sha256="0" * 64)
            with self.assertRaises(StoreError):
                w.write_pages(geo.pages - 1, chunk * 2)
            expected_header = hashlib.sha256(store_header(geo.pages, 5)).hexdigest()
            with self.assertRaises(StoreError):
                w.finish(expected_present=4)
            result = w.finish(expected_header_sha256=expected_header, expected_present=5)
            self.assertEqual(result["present"], 5)
            with self.assertRaises(StoreError):
                w.finish()
            res = verify_store(disk, part_first, part_bytes)
            self.assertTrue(res["valid"], res)
            self.assertEqual(res["present"], 5)
            self.assertEqual(res["pages"], geo.pages)
        # tamper with header -> verify fails
        with FileDisk(path, writable=True) as disk:
            disk.write(part_first * 4096 + 64, b"XXXX")
            disk.flush()
        with FileDisk(path) as disk:
            self.assertFalse(verify_store(disk, part_first, part_bytes)["valid"])


class FsProbeTests(unittest.TestCase):
    def test_ext4_superblock(self):
        buf = bytearray(8192)
        sb = 1024
        struct.pack_into("<H", buf, sb + 0x38, 0xEF53)
        struct.pack_into("<I", buf, sb + 0x04, 1000)   # blocks
        struct.pack_into("<I", buf, sb + 0x0C, 250)    # free
        struct.pack_into("<I", buf, sb + 0x18, 0)      # 1024 B blocks
        info = probe_bytes(bytes(buf))
        self.assertEqual(info["fs"], "ext4")
        self.assertEqual(info["total_bytes"], 1000 * 1024)
        self.assertEqual(info["used_bytes"], 750 * 1024)

    def test_f2fs_magic(self):
        buf = bytearray(8192)
        struct.pack_into("<I", buf, 1024, 0xF2F52010)
        info = probe_bytes(bytes(buf))
        self.assertEqual(info["fs"], "f2fs")
        self.assertIsNone(info["used_bytes"])

    def test_unknown(self):
        self.assertEqual(probe_bytes(bytes(8192))["fs"], "unknown")


class FirmwareTests(unittest.TestCase):
    # project root (contains vendor-fw-zhiyu/ locally) is three levels above tests/ in the v2 tree; in the
    # assembled publish repo it resolves above the repo and the local-only assertions skip cleanly
    ROOT = Path(os.environ.get("FOXSHUO_STAGE_ROOT", str(Path(__file__).resolve().parents[3])))

    def test_manifest_lists_13(self):
        m = load_manifest()
        self.assertEqual(len(m["files"]), 13)
        self.assertFalse(any("sensors" in f["path"] for f in m["files"]))
        self.assertEqual(sum(f["size"] for f in m["files"]) > 10_000_000, True)

    def test_verify_local_extracted_firmware(self):
        src = self.ROOT / "vendor-fw-zhiyu"
        if not src.is_dir():
            self.skipTest("local firmware extraction not present")
        res = verify_dir(src)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["ok_count"], 13)
        self.assertEqual(res["unlisted"], 0)

    def test_manifest_uses_digest_whitelists(self):
        m = load_manifest()
        for item in m["files"]:
            self.assertIsInstance(item["sha256"], tuple, item["path"])
            self.assertGreaterEqual(len(item["sha256"]), 1)
            for digest in item["sha256"]:
                self.assertEqual(len(digest), 64)
                int(digest, 16)

    def test_multi_digest_whitelist_accepts_any_listed_version(self):
        """A file passes when its digest matches *any* entry of the whitelist (e.g. two ZUXOS builds)."""
        payload = b"ZUXOS firmware blob v1"
        good = hashlib.sha256(payload).hexdigest()
        other = hashlib.sha256(b"another official build").hexdigest()
        with tempfile.TemporaryDirectory() as td:
            Path(td, "x.bin").write_bytes(payload)
            # matching digest is the *second* entry -> still accepted
            manifest = dict(release="t", files=[dict(path="x.bin", size=len(payload), sha256=[other, good])])
            res = verify_dir(td, manifest=manifest)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["ok_count"], 1)
            self.assertEqual(res["files"][0]["accepted"], 2)
            # no entry matches -> strict fail, lenient structural pass
            bad = dict(release="t", files=[dict(path="x.bin", size=len(payload), sha256=[other, "0" * 64])])
            res = verify_dir(td, manifest=bad)
            self.assertFalse(res["ok"])
            self.assertEqual(res["files"][0]["status"], "mismatch")
            res2 = verify_dir(td, manifest=bad, allow_unlisted=True)
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["files"][0]["status"], "unlisted")
            # legacy single-string manifest entries still load
            data = {"release": "t", "file": [{"path": "x.bin", "size": len(payload), "sha256": good}]}
            legacy = Path(td, "legacy.toml")
            legacy.write_text("release = \"t\"\n[[file]]\npath = \"x.bin\"\nsize = %d\nsha256 = \"%s\"\n" % (len(payload), good))
            self.assertEqual(load_manifest(legacy)["files"][0]["sha256"], (good,))
            self.assertTrue(data)

    def test_dot278_extraction_matches_manifest_whitelist(self):
        root = self.ROOT
        if not (root / "vendor-fw-zhiyu-278").is_dir():
            self.skipTest("local .278 extraction not present")
        m = load_manifest()
        by_path = {f["path"]: f for f in m["files"]}
        for rel in ("Adreno830/gen80000_zap.mbn", "Sm8750Video/vpu35_4v.mbn"):
            data = (root / "vendor-fw-zhiyu-278" / rel).read_bytes()
            self.assertEqual(len(data), by_path[rel]["size"])
            self.assertIn(hashlib.sha256(data).hexdigest(), by_path[rel]["sha256"], rel)

    def test_missing_and_mismatch_and_unlisted(self):
        src = self.ROOT / "vendor-fw-zhiyu"
        if not src.is_dir():
            self.skipTest("local firmware extraction not present")
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "fw"
            shutil.copytree(src, dst)
            (dst / "WCN7860" / "regdb.bin").unlink()
            res = verify_dir(dst)
            self.assertFalse(res["ok"])
            self.assertEqual([f["status"] for f in res["files"] if f["path"].endswith("regdb.bin")], ["missing"])
            # a modified file is a mismatch strictly, unlisted leniently
            p = dst / "WCN7860" / "regdb.bin"
            p.write_bytes(b"\x00" * 24278)
            res = verify_dir(dst)
            self.assertFalse(res["ok"])
            res2 = verify_dir(dst, allow_unlisted=True)
            self.assertTrue(res2["ok"], res2)
            self.assertEqual(res2["unlisted"], 1)
            # size change in newer stock build also passes structurally when allow_unlisted=True
            p.write_bytes(b"\x00" * 24300)
            self.assertFalse(verify_dir(dst)["ok"])
            res3 = verify_dir(dst, allow_unlisted=True)
            self.assertTrue(res3["ok"], res3)
            reg_row = [f for f in res3["files"] if f["path"].endswith("regdb.bin")][0]
            self.assertIn("size 24300 !=", reg_row["detail"])


class CliTests(TempDirCase):
    def test_inspect_and_plan_apply_via_cli(self):
        b = load_board()
        path = make_disk(self.tmp / "cli.img", b)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["inspect", "--disk", str(path), "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["layout"], "stock")
        self.assertTrue(data["ok"])

        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["plan-install", "--disk", str(path), "--userdata-used-bytes", str(20 * GIB)])
        self.assertEqual(rc, 0)
        self.assertIn("mode A plan", out.getvalue())
        # still stock (dry-run)
        with FileDisk(path) as disk:
            self.assertEqual(inspect_table(read_table(disk, sector=4096), b).layout, "stock")

        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["plan-install", "--disk", str(path), "--userdata-used-bytes", str(20 * GIB),
                           "--apply", "--yes"])
        self.assertEqual(rc, 0)
        with FileDisk(path) as disk:
            self.assertEqual(inspect_table(read_table(disk, sector=4096), b).layout, "dual")

        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["plan-upgrade", "--disk", str(path), "--json"])
        self.assertEqual(rc, 0)
        up = json.loads(out.getvalue())
        self.assertGreaterEqual(up["macos"]["size_bytes"], 128 * GIB)
        self.assertEqual(up["geometry"]["pages"], StoreGeometry(up["macos"]["size_bytes"]).pages)

    def test_store_geometry_cli(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["store-geometry", "--partition-bytes", str(0x2079DFB000)])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["pages"], 34052352)

    def test_bad_disk_cli_exit_code(self):
        bad = self.tmp / "garbage.img"
        bad.write_bytes(bytes(1024 * 1024))
        rc = cli.main(["inspect", "--disk", str(bad)])
        self.assertEqual(rc, 1)

    def test_wire_streaming_progress_frames(self):
        import socket, threading
        from foxshuo.wire import Channel
        sa, sb = socket.socketpair()
        sa_r, sa_w = sa.makefile("rb", buffering=0), sa.makefile("wb", buffering=0)
        sb_r, sb_w = sb.makefile("rb", buffering=0), sb.makefile("wb", buffering=0)
        client = Channel(sa_r, sa_w, name="c")
        server = Channel(sb_r, sb_w, name="s")

        def handler(op, params, blob):
            server.send_progress("system_disk", 0.1, "writing APFS")
            server.send_progress("seal", 1.0, "done")
            return {"ok": True}

        t = threading.Thread(target=lambda: server.serve(handler, max_requests=1))
        t.start()
        events = []
        try:
            res = client.call("assemble_install", {}, on_progress=lambda p, f, d: events.append((p, f, d)))
            self.assertEqual(res, {"ok": True})
            self.assertEqual(events, [("system_disk", 0.1, "writing APFS"), ("seal", 1.0, "done")])
        finally:
            client.close()
            server.close()
            for s in (sa, sb):
                try:
                    s.close()
                except OSError:
                    pass
            t.join(timeout=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
