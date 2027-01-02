# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for on-tablet Option 2 orchestration (`tablet_assemble.py`) and end-to-end session wiring."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
import sys
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(V2 / "src" / "installer"))

import disk_fixture  # noqa: E402
import test_boot_pack as tbp  # noqa: E402
from foxshuo import apple_fetch, boot_pack as bp, boot_parts, store as store_mod, tablet_assemble  # noqa: E402
from test_session import BOARD, BOOT_BYTES, Rig, USED_20G, UUID_A, make_dual_disk, synth_parts  # noqa: E402


def _write_tar_zst(archive: Path, files: dict[str, bytes]) -> str:
    zstd = shutil.which("zstd")
    if not zstd:
        raise unittest.SkipTest("zstd CLI required")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for rel, data in sorted(files.items()):
            ti = tarfile.TarInfo(rel)
            ti.size = len(data)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))
    proc = subprocess.run([zstd, "-q", "-c", "-"], input=buf.getvalue(), capture_output=True, check=True)
    archive.write_bytes(proc.stdout)
    return hashlib.sha256(proc.stdout).hexdigest()


def _make_fake_prebuilt_dir(pdir: Path) -> Path:
    pdir.mkdir(parents=True, exist_ok=True)
    pkgs = {}
    role_contents = {
        "boot": {"stage0_bento_zhiyu.bin": b"stage0"},
        "kernel": {"kernel.macho": b"macho"},
        "kexts": {"native-kexts/Foo.json": b"{}"},
        "userland": {"graphics/adreno-firmware": b"bin"},
    }
    for role, content in role_contents.items():
        fname = f"zhiyu-prebuilt-{role}.tar.zst"
        fpath = pdir / fname
        sha = _write_tar_zst(fpath, content)
        pkgs[role] = {"file": fname, "bytes": fpath.stat().st_size, "sha256": sha}
    manifest = {"schema": 1, "version": "2.1.0-test", "commit": "abc123def456",
                "source_date_epoch": 1794009600, "packages": pkgs}
    mpath = pdir / "prebuilt-manifest.json"
    mpath.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    msha = hashlib.sha256(mpath.read_bytes()).hexdigest()
    lines = [f"{pkgs[r]['sha256']}  {pkgs[r]['file']}" for r in ("boot", "kernel", "kexts", "userland")]
    lines.append(f"{msha}  prebuilt-manifest.json")
    (pdir / "PREBUILT-SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return pdir


class TabletAssembleUnitTests(unittest.TestCase):
    def test_verify_and_unpack_prebuilts_and_reject_tampering(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = _make_fake_prebuilt_dir(root / "prebuilt")
            pin = root / "pinned.sums"
            pin.write_bytes((pdir / "PREBUILT-SHA256SUMS").read_bytes())

            manifest, dirs = tablet_assemble.verify_and_unpack_prebuilts(
                pdir, root / "unpacked", expected_sums_file=pin,
            )
            self.assertEqual(manifest["version"], "2.1.0-test")
            self.assertEqual((dirs["boot"] / "stage0_bento_zhiyu.bin").read_bytes(), b"stage0")
            self.assertEqual((dirs["kernel"] / "kernel.macho").read_bytes(), b"macho")
            self.assertTrue((dirs["kexts"] / "native-kexts/Foo.json").is_file())

            # Tampered pinned sums rejected before touching anything
            bad_pin = root / "bad.sums"
            bad_pin.write_text("0" * 64 + "  fake\n", encoding="utf-8")
            with self.assertRaises(tablet_assemble.AssembleError):
                tablet_assemble.verify_and_unpack_prebuilts(pdir, root / "unpacked2", expected_sums_file=bad_pin)

            # Archive corruption rejected
            (pdir / "zhiyu-prebuilt-boot.tar.zst").write_bytes(b"corrupt")
            with self.assertRaises(tablet_assemble.AssembleError):
                tablet_assemble.verify_and_unpack_prebuilts(pdir, root / "unpacked3", expected_sums_file=pin)

    def test_seal_store_inplace_ignores_unscanned_scratch_tail(self):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "disk.img"
            part_bytes = 64 * (1 << 20)
            geom = store_mod.StoreGeometry(part_bytes)
            disk_fixture.FileDisk  # smoke check import path
            from foxshuo.disk import FileDisk
            img.write_bytes(b"\x00" * part_bytes)
            first_byte = geom.first_page_block * store_mod.PAGE
            with FileDisk(img, writable=True) as disk:
                # Write simulated APFS metadata in pages 0..3 and a backup GPT page near end
                disk.write(first_byte + 0 * 4096, b"GPT0" + b"\x11" * 4092)
                disk.write(first_byte + 2 * 4096, b"APFS" + b"\x22" * 4092)
                finish_page = geom.pages - 1
                disk.write(first_byte + finish_page * 4096, b"BGPT" + b"\x33" * 4092)
                # Dirty ext4-like garbage in scratch tail (page 500) NOT in finish_pages and > scan_limit
                disk.write(first_byte + 500 * 4096, b"EXT4SCRATCH" + b"\xee" * 4085)

                seal = tablet_assemble.seal_store_inplace(
                    disk, 0, geom, scan_limit_byte=16 * 4096, extra_pages={finish_page}, sector=512,
                )
                self.assertEqual(seal["present_pages"], 3)
                v = store_mod.verify_store(disk, 0, part_bytes, sector=512)
                self.assertTrue(v["valid"], v["errors"])
                # Page 500 (scratch tail) must NOT be marked present in the store bitmap!
                bmp = disk.read(store_mod.PAGE, geom.bitmap_blocks * store_mod.PAGE)
                self.assertEqual((bmp[500 >> 3] >> (500 & 7)) & 1, 0)
                self.assertEqual((bmp[finish_page >> 3] >> (finish_page & 7)) & 1, 1)

    def test_host_session_mode_a_two_phase_on_tablet_assembly(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_opt2_e2e_") as td:
            tmp = Path(td)
            disk_path = tmp / "stock.img"
            disk_fixture.make_disk(disk_path, BOARD)
            stock_boot = tbp.synth_stock_boot()
            boot_a = tmp / "boot_a.bin"
            boot_a.write_bytes(stock_boot + bytes(BOOT_BYTES - len(stock_boot)))
            boot_b = tmp / "boot_b.bin"
            boot_b.write_bytes(stock_boot + bytes(BOOT_BYTES - len(stock_boot)))
            prebuilt_dir = _make_fake_prebuilt_dir(tmp / "dist")

            # Prepare fake Apple lock + mirror with 7 small valid members
            from test_apple_fetch import _make_fake_zip, _write_lock
            entries = [(comp, f"apple-{comp}".encode() * 8, 0) for comp in apple_fetch.COMPONENTS]
            blob, members = _make_fake_zip(entries)
            lock_path = tmp / "apple.lock.toml"
            _write_lock(lock_path, blob, members, "https://updates.cdn-apple.com/test/package.bin")
            mirror = tmp / "mirror"
            mirror.mkdir()
            for m, (_, plain, _) in zip(members, entries):
                (mirror / m["file"]).write_bytes(plain)

            parts = synth_parts()
            expected_boot = boot_parts.assemble_boot_a(parts, stock_boot, system_uuid=UUID_A)
            boot_sha = hashlib.sha256(expected_boot).hexdigest()

            calls = []

            def fake_assembler(*, disk, macos_first_sector, macos_partition_bytes, workspace_bytes,
                               scratch_dir, firmware_dir, stock_boot_a, build, system_uuid, debug,
                               account, detach_scratch, boot_out_dir, **_kw):
                calls.append(dict(
                    macos_first_sector=macos_first_sector,
                    macos_partition_bytes=macos_partition_bytes,
                    has_apple=len(list((scratch_dir / "apple").glob("*.bin"))) == 7,
                    has_prebuilt=(scratch_dir / "prebuilt/PREBUILT-SHA256SUMS").is_file(),
                    has_fw=(firmware_dir / "FIRMWARE.json").is_file(),
                ))
                geom = store_mod.StoreGeometry(macos_partition_bytes)
                first_byte = geom.first_page_block * store_mod.PAGE
                part_base = macos_first_sector * BOARD.sector_bytes
                disk.write(part_base + first_byte, b"OK" + b"\x00" * 4094)
                detach_scratch()
                tablet_assemble.seal_store_inplace(
                    disk, macos_first_sector, geom, scan_limit_byte=4096, extra_pages=set(), sector=BOARD.sector_bytes,
                )
                boot_out_dir.mkdir(parents=True, exist_ok=True)
                out_boot = boot_out_dir / "boot_a.img"
                out_boot.write_bytes(expected_boot)
                return dict(
                    ok=True,
                    system_uuid=UUID_A,
                    boot_a_path=str(out_boot),
                    boot_a_sha256=boot_sha,
                    boot_a_bytes=len(expected_boot),
                    store=dict(pages=geom.pages, present_pages=1),
                    store_verify=store_mod.verify_store(disk, macos_first_sector, macos_partition_bytes,
                                                        sector=BOARD.sector_bytes),
                    foxshuo_slim=True,
                )

            from test_session import MemDisk
            boot_a_disk = MemDisk(BOOT_BYTES)
            boot_a_disk.write(0, boot_a.read_bytes())
            boot_b_disk = MemDisk(BOOT_BYTES)
            boot_b_disk.write(0, boot_b.read_bytes())

            rig = Rig(disk_path, boot_a=boot_a_disk, boot_b=boot_b_disk, workdir=tmp / "work")
            rig.agent.scratch_dir_override = tmp / "scratch_mnt"
            rig.agent.work_root = str(tmp / "agent_work")
            rig.agent.assembler = fake_assembler
            # Seed FIRMWARE.json as op_extract_firmware would produce
            fw_dir = Path(rig.agent.work_root) / "firmware"
            fw_dir.mkdir(parents=True)
            (fw_dir / "FIRMWARE.json").write_text("{}\n", encoding="utf-8")

            from unittest import mock
            orig_load = apple_fetch.load_apple_members
            try:
                with mock.patch.object(apple_fetch, "load_apple_members",
                                       side_effect=lambda b="26C91", lp=None: orig_load(b, lock_path)):
                    # Phase 1: flash_boot=False -> seals store, pulls pending boot_a back, boot_a UNTOUCHED
                    before_boot = boot_a_disk.read(0, 128)
                    res1 = rig.session.run(
                        "A",
                        macos_gib=96,
                        userdata_used_bytes=USED_20G,
                        system_uuid=UUID_A,
                        apple_mirror=mirror,
                        prebuilt_dir=prebuilt_dir,
                        flash_boot=False,
                    )
                self.assertTrue(res1["pending_boot"])
                self.assertEqual(res1["boot_a_sha256"], boot_sha)
                self.assertTrue(Path(res1["boot_a_pending_path"]).is_file())
                self.assertEqual(boot_a_disk.read(0, 128), before_boot)
                self.assertEqual(len(calls), 1)
                self.assertTrue(calls[0]["has_apple"] and calls[0]["has_prebuilt"] and calls[0]["has_fw"])

                # Phase 2: user confirms -> flash_boot commits the pulled image & finalizes
                fin = rig.session.flash_boot(Path(res1["boot_a_pending_path"]).read_bytes())
                self.assertTrue(fin["boot"]["verified"])
                self.assertTrue(fin["final"]["done"])
                self.assertEqual(boot_a_disk.read(0, 8), bp.BOOT_MAGIC)
            finally:
                rig.close()

    def test_decompress_kernelcache_uses_decompress_lzfse_and_copies_upstream(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            macho = b"\xcf\xfa\xed\xfe" + b"K" * 124
            kc_sha = hashlib.sha256(macho).hexdigest()

            def der_item(tag: int, body: bytes) -> bytes:
                if len(body) < 0x80:
                    return bytes([tag, len(body)]) + body
                ln = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
                return bytes([tag, 0x80 | len(ln)]) + ln + body

            im4p_seq = der_item(
                0x30,
                der_item(0x16, b"IM4P") + der_item(0x16, b"krnl") + der_item(0x16, b"fake") + der_item(0x04, b"COMP"),
            )
            im4p_path = tmp / "kc.im4p"
            im4p_path.write_bytes(im4p_seq)

            up = tmp / "upstream"
            (up / "pins").mkdir(parents=True)
            (up / "pins/kernel-build.lock.toml").write_text(
                f'[desktop_collection]\nsha256 = "{kc_sha}"\n', encoding="utf-8"
            )
            (up / "tools/build-support").mkdir(parents=True)
            (up / "tools/build-support/wifi.py").write_text(
                "from pathlib import Path\n"
                "def place_firmware(dst):\n"
                "    repo = Path(__file__).resolve().parents[2]\n"
                "    src = repo / 'firmware/vendor/zhiyu/WCN7860/amss20.bin'\n"
                "    assert src.is_file(), f'missing in repo: {src}'\n",
                encoding="utf-8",
            )
            fw = tmp / "fw"
            (fw / "WCN7860").mkdir(parents=True)
            (fw / "WCN7860/amss20.bin").write_bytes(b"WIFI")
            prebuilt = {k: tmp / "pb" / k for k in ("boot", "kernel", "kexts", "userland")}
            prebuilt["kernel"].mkdir(parents=True)
            (prebuilt["kernel"] / "kernel.macho").write_bytes(b"KM")
            (prebuilt["kexts"] / "native-kexts").mkdir(parents=True)
            prebuilt["userland"].mkdir(parents=True)
            prebuilt["boot"].mkdir(parents=True)

            from unittest import mock
            with mock.patch.object(tablet_assemble.apple_aea, "decompress_lzfse", return_value=macho) as dec:
                ws = tablet_assemble.prepare_upstream_workspace(
                    up, fw, prebuilt, tmp / "work", kernelcache_im4p=im4p_path,
                )
            dec.assert_called_once_with(b"COMP")
            self.assertFalse((ws["repo_dir"] / "tools/build-support/wifi.py").is_symlink())
            self.assertEqual(
                hashlib.sha256((ws["build_dir"] / "driver-inputs/desktop_collection.bin").read_bytes()).hexdigest(),
                kc_sha,
            )

    def test_assemble_on_tablet_creates_vol_tmp_and_runs_sequence(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            scratch = tmp / "scratch"
            scratch.mkdir()
            (scratch / "apple").mkdir()
            (scratch / "prebuilt").mkdir()
            fw_dir = tmp / "firmware"
            fw_dir.mkdir()
            boot_out = tmp / "boot_out"
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            for tool in ("mkapfs", "apfsck", "macho-inventory"):
                (bin_dir / tool).write_bytes(b"ELF")
            apfs_ko = tmp / "apfs.ko"
            apfs_ko.write_bytes(b"KO")
            upstream = tmp / "upstream"
            (upstream / "image").mkdir(parents=True)
            (upstream / "tools/build-support").mkdir(parents=True)
            for mod_name, body in (
                ("image/apfs_vm.py",
                 "class Local:\n"
                 "    def __init__(self, w, m, p): self.work = w / 'tools'; self.work.mkdir(parents=True, exist_ok=True)\n"),
                ("image/apple_trust.py",
                 "def apple_bundle(cache, members): return b'BASETRUST'\n"),
                ("image/build_volumes.py",
                 "import tempfile\n"
                 "UUID = {'Project': '5E1D2B7C-93A4-4F06-8C2E-6B0F4D9A71C3'}\n"
                 "def system(tools, dev, logical, fn, recipe, in_system=False, tmp=None, grown=None):\n"
                 "    assert tmp is not None and tmp.is_dir(), f'vol-tmp must exist: {tmp}'\n"
                 "    with tempfile.TemporaryDirectory(dir=tmp) as d: pass\n"
                 "    return {'main': {'offset': 0, 'size': grown, 'volumes': [{'role': 0x1, 'index': 0, 'uuid': 'AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE'}]}}\n"
                 "def project_size_mib(recipe): return 64\n"
                 "def empty(p, sz): p.write_bytes(b'\\x00' * 4096)\n"
                 "def project(tools, img, tmp, recipe): assert tmp.is_dir()\n"),
                ("image/packed_ramdisk.py",
                 "def pack(src, dst): dst.write_bytes(b'DBRDISK1')\n"),
                ("image/system_disk.py",
                 "ISC_BYTES = 1024 * 1024 * 1024\n"
                 "def empty_seed(p, logical): p.write_bytes(b'SEED')\n"
                 "def finish(dev, mkapfs): return set()\n"),
                ("image/trust_gate.py",
                 "class _V: pass\n"
                 "apfs_vm = _V()\n"
                 "def make_trust(records, base): return b'FINALTRUST'\n"),
                ("tools/build-support/desktop.py",
                 "def desktop_recipe(b, r, w, development=False):\n"
                 "    p = w / 'desktop.toml'\n"
                 "    p.write_text('[settings]\\nuser = \"fox\"\\n', encoding='utf-8')\n"
                 "    return p\n"),
            ):
                (upstream / mod_name).write_text(body, encoding="utf-8")

            from foxshuo import disk as disk_mod
            disk_path = tmp / "disk.img"
            part_bytes = 64 * 1024 * 1024 * 1024
            first_sector = 1024
            total_bytes = first_sector * 4096 + part_bytes + 8 * 1024 * 1024
            with open(disk_path, "wb") as f:
                f.truncate(total_bytes)
            (scratch / "work/vol-tmp").mkdir(parents=True, exist_ok=True)
            (scratch / "work/vol-tmp/originals.tar").write_bytes(b"STALE")
            (scratch / "work/proj-work").mkdir(parents=True, exist_ok=True)
            (scratch / "work/proj-work/project.img").write_bytes(b"STALE")
            disk = disk_mod.FileDisk(disk_path, writable=True)
            try:
                prebuilt_boot = tmp / "pb_boot"
                prebuilt_boot.mkdir()
                (prebuilt_boot / "zhiyu.hw.dtb").write_bytes(b"DTB")
                for rel in (boot_parts.STAGE0, boot_parts.FRAME_MACOS, boot_parts.FRAME_ANDROID, boot_parts.SHIM):
                    (prebuilt_boot / Path(rel).name).write_bytes(b"X")
                prebuilt_dirs = {
                    "boot": prebuilt_boot,
                    "kernel": tmp / "pb_kern",
                    "kexts": tmp / "pb_kexts",
                    "userland": tmp / "pb_ul",
                }
                for p in prebuilt_dirs.values():
                    p.mkdir(exist_ok=True)

                calls = {"detached": False}

                def fake_detach():
                    calls["detached"] = True

                attach_offsets = []

                def fake_attach(path, *, offset=None, size=None, readonly=False):
                    if not readonly:
                        attach_offsets.append(offset)
                    return "/dev/loop99"

                fake_boot = b"ANDROID!" + b"\x00" * (bp.PARTITION_BYTES - 8)
                from unittest import mock
                with mock.patch.object(tablet_assemble, "verify_and_unpack_prebuilts", return_value=({"revision": "abc"}, prebuilt_dirs)), \
                     mock.patch.object(tablet_assemble, "prepare_apple_inputs", return_value={"KernelCache": tmp / "kc"}), \
                     mock.patch.object(tablet_assemble, "prepare_upstream_workspace", return_value={
                         "repo_dir": upstream, "build_dir": tmp / "bld", "boot_dir": prebuilt_boot, "foxshuo_slim": True,
                     }), \
                     mock.patch.object(tablet_assemble, "ensure_apfs_module"), \
                     mock.patch.object(tablet_assemble, "_attach_loop", side_effect=fake_attach), \
                     mock.patch.object(tablet_assemble, "_detach_loop"), \
                     mock.patch.object(tablet_assemble, "scan_inventory_native", return_value={"records": []}), \
                     mock.patch.object(tablet_assemble.apple_fetch, "load_apple_members", return_value=(None, [])), \
                     mock.patch.object(tablet_assemble, "link_kernel_collection", side_effect=lambda r, b, kz, ks, **k: (kz.write_bytes(b"KC"), ks.write_text("4"))), \
                     mock.patch.object(tablet_assemble, "build_board_adt", side_effect=lambda r, d, u, out, **k: out.write_bytes(b"ADT")), \
                     mock.patch.object(tablet_assemble.boot_parts, "load_parts", return_value={}), \
                     mock.patch.object(tablet_assemble.boot_parts, "build_payload", return_value=b"PAY"), \
                     mock.patch.object(tablet_assemble.boot_parts, "assemble_boot_a", return_value=fake_boot), \
                     mock.patch.object(tablet_assemble.boot_parts, "verify_boot_a", return_value={"ok": True, "problems": []}), \
                     mock.patch.object(tablet_assemble.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")), \
                     mock.patch.object(tablet_assemble, "seal_store_inplace", return_value={"present": 1}) as seal_mock, \
                     mock.patch.object(tablet_assemble.store_mod, "verify_store", return_value={"valid": True}) as vstore_mock:
                    res = tablet_assemble.assemble_on_tablet(
                        disk=disk,
                        macos_first_sector=first_sector,
                        macos_partition_bytes=part_bytes,
                        workspace_bytes=48 * 1024 * 1024 * 1024,
                        scratch_dir=scratch,
                        firmware_dir=fw_dir,
                        stock_boot_a=b"STOCK",
                        sector=4096,
                        detach_scratch=fake_detach,
                        boot_out_dir=boot_out,
                        upstream_src=upstream,
                        bin_dir=bin_dir,
                        apfs_ko=apfs_ko,
                    )
            finally:
                disk.close()
            self.assertEqual(attach_offsets[0], first_sector * 4096 + store_mod.StoreGeometry(part_bytes).first_page_block * 4096)
            self.assertEqual(seal_mock.call_args.kwargs["sector"], 4096)
            self.assertEqual(vstore_mock.call_args.kwargs["sector"], 4096)
            self.assertFalse((scratch / "work/vol-tmp/originals.tar").exists())
            self.assertNotEqual((scratch / "work/proj-work/project.img").read_bytes(), b"STALE")
            self.assertTrue(res["ok"])
            self.assertTrue(calls["detached"])
            self.assertTrue((scratch / "work/vol-tmp").is_dir())
            self.assertEqual(res["system_uuid"], "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE")

    def test_system_disk_volume_tools_cached_before_scratch_unmount(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo_img = tmp / "env/repo/image"
            scripts_dir = repo_img / "apfs-tools/scripts"
            scripts_dir.mkdir(parents=True)
            sys_disk_src = (V2 / "image/system_disk.py").read_text(encoding="utf-8")
            (repo_img / "system_disk.py").write_text(sys_disk_src, encoding="utf-8")
            (scripts_dir / "grow-data-store.py").write_text(
                "PAGE = 4096\n"
                "class Image:\n"
                "    def __init__(self, *a): pass\n"
                "class Checkpoint: pass\n"
                "def bit(*a): return 0\n",
                encoding="utf-8",
            )
            (scripts_dir / "apfs-add-volumes.py").write_text(
                "from pathlib import Path\n"
                "import importlib.util\n"
                "spec = importlib.util.spec_from_file_location('grow_data_store', Path(__file__).with_name('grow-data-store.py'))\n"
                "grow = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(grow)\n"
                "MKAPFS = Path('/bin/true')\n",
                encoding="utf-8",
            )
            import importlib.util, types
            from unittest import mock
            fake_pr = types.ModuleType("packed_ramdisk")
            fake_pr.data_ranges = lambda *a: []
            fake_pr.logical_hash = lambda *a: "0" * 64
            with mock.patch.dict(sys.modules, {"packed_ramdisk": fake_pr}):
                spec = importlib.util.spec_from_file_location("test_sys_disk_cached", repo_img / "system_disk.py")
                sd = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(sd)
            tools_pre = sd.volume_tools("/opt/foxshuo/bin/mkapfs")
            self.assertEqual(str(tools_pre.MKAPFS), "/opt/foxshuo/bin/mkapfs")
            shutil.rmtree(tmp / "env")
            tools_post = sd.volume_tools("/opt/foxshuo/bin/mkapfs")
            self.assertIs(tools_post, tools_pre)

    def test_op_scratch_open_reuses_already_decrypted_apple_dmg(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            from test_session import MemDisk, make_dual_disk
            disk_path = tmp / "dual.img"
            make_dual_disk(disk_path)
            from foxshuo.agent import TabletAgent
            from foxshuo.disk import FileDisk
            disk = FileDisk(disk_path, writable=True)
            boot_a = MemDisk(BOOT_BYTES)
            try:
                agent = TabletAgent(disk, BOARD, boot_a=boot_a)
                agent.op_plan({"mode": "B"}, b"")
                info = agent.op_backup_info({}, b"")
                agent.op_backup_ack({"entries": {e["name"]: e["sha256"] for e in info["items"]}}, b"")
                scratch = tmp / "scratch"
                agent.scratch_dir_override = scratch
                agent.op_scratch_prepare({"build": "26C91"}, b"")
                plain_bytes = b"DECRYPTED_OS"
                plain_sha = hashlib.sha256(plain_bytes).hexdigest()
                (scratch / "apple").mkdir(parents=True, exist_ok=True)
                (scratch / "apple/141-78788-090.dmg").write_bytes(plain_bytes)
                fake_members = [{
                    "component": "OS",
                    "file": "141-78788-090.dmg.aea",
                    "bytes": 11274289152,
                    "sha256": "a" * 64,
                    "plain": "141-78788-090.dmg",
                    "plain_bytes": len(plain_bytes),
                    "plain_sha256": plain_sha,
                }]
                from unittest import mock
                with mock.patch("foxshuo.apple_fetch.load_apple_members", return_value=("26C91", fake_members)):
                    res = agent.op_scratch_open({
                        "name": "apple/141-78788-090.dmg.aea",
                        "size": 11274289152,
                        "sha256": "a" * 64,
                    }, b"")
                self.assertTrue(res["already_present"])
            finally:
                disk.close()

    def test_agent_serve_isolates_wire_from_stdout_prints(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            from test_session import make_dual_disk
            from foxshuo.wire import Channel
            disk_path = tmp / "dual.img"
            make_dual_disk(disk_path)
            boot_a_path = tmp / "boot_a.img"
            boot_a_path.write_bytes(b"\x00" * BOOT_BYTES)
            # Run a real agent-serve subprocess and verify stdout noise doesn't corrupt FSW1
            script = "\n".join([
                "import subprocess, sys",
                "sys.path.insert(0, 'src/installer')",
                "from foxshuo import cli, agent",
                "orig = agent.TabletAgent.op_hello",
                "def noisy(self, p, b):",
                "    print('volume 0 OS role 0x1')",
                "    subprocess.run([sys.executable, '-c', 'print(\"subproc noise\")'], check=True)",
                "    return orig(self, p, b)",
                "agent.TabletAgent.op_hello = noisy",
                "sys.exit(cli.main(['agent-serve', '--disk', sys.argv[1], '--boot-a', sys.argv[2]]))",
            ])
            proc = subprocess.Popen(
                [sys.executable, "-c", script, str(disk_path), str(boot_a_path)],
                cwd=str(V2),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                ch = Channel(proc.stdout, proc.stdin, name="test")
                try:
                    hello = ch.call("hello")
                except Exception as exc:
                    proc.wait(timeout=5)
                    self.fail(f"{exc}\nSTDERR:\n{proc.stderr.read().decode('utf-8', 'replace')}")
                self.assertEqual(hello["board"], "zhiyu")
                proc.stdin.close()
                rc = proc.wait(timeout=10)
                stderr_out = proc.stderr.read().decode("utf-8", "replace")
                self.assertEqual(rc, 0, stderr_out)
                self.assertIn("volume 0 OS role 0x1", stderr_out)
                self.assertIn("subproc noise", stderr_out)
            finally:
                for st in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        st.close()
                    except OSError:
                        pass
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_op_scratch_open_cleans_corrupt_aea_and_reuses_decrypted_dmg(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            from test_session import MemDisk, make_dual_disk
            from foxshuo.agent import AgentError, TabletAgent
            from foxshuo.disk import FileDisk
            disk_path = tmp / "dual.img"
            make_dual_disk(disk_path)
            disk = FileDisk(disk_path, writable=True)
            try:
                agent = TabletAgent(disk, BOARD, boot_a=MemDisk(BOOT_BYTES))
                agent.op_plan({"mode": "B"}, b"")
                info = agent.op_backup_info({}, b"")
                agent.op_backup_ack({"entries": {e["name"]: e["sha256"] for e in info["items"]}}, b"")
                scratch = tmp / "scratch"
                agent.scratch_dir_override = scratch
                agent.op_scratch_prepare({"build": "26C91"}, b"")
                plain_bytes = b"VALID_DMG"
                (scratch / "apple").mkdir(parents=True, exist_ok=True)
                (scratch / "apple/141-78788-090.dmg.aea").write_bytes(b"CORRUPT_AEA")
                (scratch / "apple/141-78788-090.dmg.aea.part").write_bytes(b"OLD_PART")
                (scratch / "apple/141-78788-090.dmg").write_bytes(plain_bytes)
                fake_members = [{
                    "component": "OS", "file": "141-78788-090.dmg.aea",
                    "bytes": 11274289152, "sha256": "a" * 64,
                    "plain": "141-78788-090.dmg", "plain_bytes": len(plain_bytes),
                    "plain_sha256": hashlib.sha256(plain_bytes).hexdigest(),
                }]
                from unittest import mock
                with mock.patch("foxshuo.apple_fetch.load_apple_members", return_value=("26C91", fake_members)):
                    res = agent.op_scratch_open({
                        "name": "apple/141-78788-090.dmg.aea",
                        "size": 11274289152, "sha256": "a" * 64,
                    }, b"")
                self.assertTrue(res["already_present"])
                self.assertFalse((scratch / "apple/141-78788-090.dmg.aea").exists())
                self.assertFalse((scratch / "apple/141-78788-090.dmg.aea.part").exists())

                # Simulate SystemExit inside assembler -> AgentError (agent survives)
                agent.assembler = lambda **_k: (_ for _ in ()).throw(SystemExit(2))
                (tmp / "firmware").mkdir()
                (tmp / "firmware/FIRMWARE.json").write_text("{}\n", encoding="utf-8")
                agent.work_root = str(tmp)
                with self.assertRaises(AgentError) as ctx:
                    agent.op_assemble_install({}, b"")
                self.assertEqual(ctx.exception.code, "assemble_failed")
            finally:
                disk.close()

    def test_detach_scratch_fails_loudly_when_umount_busy(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            from test_session import MemDisk, make_dual_disk
            from foxshuo.agent import AgentError, TabletAgent
            from foxshuo.disk import FileDisk
            disk_path = tmp / "dual.img"
            make_dual_disk(disk_path)
            disk = FileDisk(disk_path, writable=True)
            try:
                agent = TabletAgent(disk, BOARD, boot_a=MemDisk(BOOT_BYTES))
                agent._scratch_root = Path("/run/foxshuo-scratch")
                from unittest import mock
                with mock.patch("foxshuo.agent.os.path.ismount", return_value=True), \
                     mock.patch("foxshuo.agent.os.sync"), \
                     mock.patch("foxshuo.agent.time.sleep"), \
                     mock.patch("foxshuo.agent.subprocess.run", return_value=mock.Mock(returncode=32, stderr="target is busy")):
                    with self.assertRaises(AgentError) as ctx:
                        agent._detach_scratch()
                self.assertEqual(ctx.exception.code, "scratch_busy")
            finally:
                disk.close()

    def test_merge_swift_apps_stages_zhiyu_dsp(self):
        from foxshuo.tablet_assemble import _merge_swift_apps
        with tempfile.TemporaryDirectory(prefix="foxshuo_dsp_merge_") as td:
            root = Path(td)
            u = root / "userland"
            (u / "foxshuoControl/foxshuoControl.app/Contents/MacOS").mkdir(parents=True)
            (u / "foxshuoControl/foxshuoControl.app/Contents/MacOS/foxshuoControl").write_bytes(b"ctrl")
            (u / "zhiyuDsp").mkdir(parents=True)
            (u / "zhiyuDsp/zhiyu-dsp").write_bytes(b"dsp-bin")
            (u / "zhiyuDsp/zhiyu-dsp.conf").write_text("hwVolume=0.99\n", encoding="utf-8")
            (u / "zhiyuDsp/org.foxshuo.zhiyu-dsp.plist").write_text("<plist/>\n", encoding="utf-8")
            env_root = root / "env"
            build_dir = root / "build"
            fw_dir = root / "fw"
            env_root.mkdir(); build_dir.mkdir(); fw_dir.mkdir()
            self.assertTrue(_merge_swift_apps(u, env_root, build_dir, fw_dir))
            self.assertEqual((env_root / "zhiyuDsp/zhiyu-dsp").read_bytes(), b"dsp-bin")
            self.assertTrue((env_root / "zhiyuDsp/zhiyu-dsp.conf").is_file())
            self.assertTrue((env_root / "zhiyuDsp/org.foxshuo.zhiyu-dsp.plist").is_file())

    def test_mode_c_scratch_uses_ram_tmpfs_and_leaves_disk_untouched(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_mode_c_scratch_") as td:
            tmp = Path(td)
            disk_path = tmp / "dual.img"
            make_dual_disk(disk_path)
            from foxshuo import gpt as gpt_mod
            from foxshuo.agent import TabletAgent
            from foxshuo.disk import FileDisk
            from test_session import MemDisk

            disk = FileDisk(disk_path, writable=True)
            try:
                table = gpt_mod.read_table(disk, sector=BOARD.sector_bytes)
                _, macos_entry = table.find("macos")
                part_base = macos_entry.first * BOARD.sector_bytes
                part_size = macos_entry.size_bytes(BOARD.sector_bytes)
                geom = store_mod.StoreGeometry(part_size)
                # Populate valid SHNGDATA header + one page so verify_store passes before Mode C scratch_prepare
                disk.write(part_base + geom.first_page_block * store_mod.PAGE, b"APFS_HDR" + b"\x00" * 4088)
                tablet_assemble.seal_store_inplace(
                    disk, macos_entry.first, geom, scan_limit_byte=4096, extra_pages=set(),
                    sector=BOARD.sector_bytes,
                )
                before_macos = disk.read(part_base, min(part_size, 16 * 1024 * 1024))

                agent = TabletAgent(disk, BOARD, boot_a=MemDisk(BOOT_BYTES), boot_b=MemDisk(BOOT_BYTES))
                agent.scratch_dir_override = tmp / "ram_scratch_c"
                agent.op_hello({}, b"")
                agent.op_plan({"mode": "C"}, b"")
                binfo = agent.op_backup_info({}, b"")
                agent.op_backup_ack({"entries": {e["name"]: e["sha256"] for e in binfo["items"]}}, b"")
                res = agent.op_scratch_prepare({"mode": "C"}, b"")
                self.assertTrue(res["preserve_data"])
                self.assertEqual(res["state"], "override")
                self.assertTrue(agent.scratch_dir_override.is_dir())
                # Verify scratch_open/chunk/finish writes into tmpfs dir and disk stays bit-for-bit untouched
                sha_hello = hashlib.sha256(b"hello").hexdigest()
                agent.op_scratch_open({"name": "prebuilt/test.bin", "size": 5, "sha256": sha_hello}, b"")
                agent.op_scratch_chunk({"name": "prebuilt/test.bin", "offset": 0}, b"hello")
                agent.op_scratch_finish({"name": "prebuilt/test.bin"}, b"")
                self.assertEqual((agent.scratch_dir_override / "prebuilt/test.bin").read_bytes(), b"hello")
                agent._detach_scratch()
                self.assertIsNone(agent._scratch_root)
                self.assertEqual(disk.read(part_base, min(part_size, 16 * 1024 * 1024)), before_macos)

                # Simulate PersistOverlay setting additional bitmap bits after macOS boots and writes files:
                # strict verify_store flags popcount mismatch, while Mode C (allow_runtime_writes=True) allows it,
                # unless trailing bits past logical pages are non-zero.
                bmp = bytearray(disk.read(part_base + store_mod.PAGE, geom.bitmap_bytes))
                bmp[geom.pages // 8 - 1] |= 0x80
                disk.write(part_base + store_mod.PAGE, bytes(bmp))
                disk.flush()
                self.assertFalse(store_mod.verify_store(disk, macos_entry.first, part_size,
                                                        sector=BOARD.sector_bytes)["valid"])
                res_after_mac = agent.op_scratch_prepare({"mode": "C"}, b"")
                self.assertTrue(res_after_mac["preserve_data"])
                agent._detach_scratch()

                # Setting bits beyond logical pages (geom.pages) must still fail PersistOverlay rules
                if len(bmp) > geom.pages // 8:
                    bmp[geom.pages // 8] |= 0x01
                    disk.write(part_base + store_mod.PAGE, bytes(bmp))
                    disk.flush()
                    self.assertFalse(store_mod.verify_store(disk, macos_entry.first, part_size,
                                                            sector=BOARD.sector_bytes,
                                                            allow_runtime_writes=True)["valid"])
            finally:
                disk.close()

    def test_assemble_boot_preserve_data_uses_readonly_and_skips_data(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_mode_c_assemble_") as td:
            tmp = Path(td)
            scratch = tmp / "scratch"
            scratch.mkdir()
            (scratch / "apple").mkdir()
            (scratch / "prebuilt").mkdir()
            fw_dir = tmp / "firmware"
            fw_dir.mkdir()
            boot_out = tmp / "boot_out"
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            for tool in ("mkapfs", "apfsck", "macho-inventory"):
                (bin_dir / tool).write_bytes(b"ELF")
            apfs_ko = tmp / "apfs.ko"
            apfs_ko.write_bytes(b"KO")
            upstream = tmp / "upstream"
            (upstream / "image").mkdir(parents=True)
            (upstream / "tools/build-support").mkdir(parents=True)
            for mod_name, body in (
                ("image/apfs_vm.py",
                 "class Local:\n"
                 "    def __init__(self, w, m, p): self.work = w / 'tools'; self.work.mkdir(parents=True, exist_ok=True)\n"),
                ("image/apple_trust.py",
                 "def apple_bundle(cache, members): return b'BASETRUST'\n"),
                ("image/build_volumes.py",
                 "UUID = {'Project': '5E1D2B7C-93A4-4F06-8C2E-6B0F4D9A71C3'}\n"
                 "def system(tools, dev, logical, fn, recipe, in_system=False, tmp=None, grown=None):\n"
                 "    return {'main': {'offset': 0, 'size': grown, 'volumes': []}}\n"
                 "def project_size_mib(recipe): return 64\n"
                 "def empty(p, sz): p.write_bytes(b'\\x00' * 4096)\n"
                 "def project(tools, img, tmp, recipe): assert tmp.is_dir()\n"),
                ("image/packed_ramdisk.py",
                 "def pack(src, dst): dst.write_bytes(b'DBRDISK1')\n"),
                ("image/system_disk.py",
                 "ISC_BYTES = 1024\n"
                 "def empty_seed(p, logical): p.write_bytes(b'SEED')\n"
                 "def finish(dev, mkapfs): return set()\n"),
                ("image/trust_gate.py",
                 "class _V: pass\n"
                 "apfs_vm = _V()\n"
                 "def make_trust(records, base): return b'FINALTRUST'\n"),
                ("tools/build-support/desktop.py",
                 "def desktop_recipe(b, r, w, development=False):\n"
                 "    p = w / 'desktop.toml'\n"
                 "    p.write_text('[settings]\\nuser = \"fox\"\\n', encoding='utf-8')\n"
                 "    return p\n"),
            ):
                (upstream / mod_name).write_text(body, encoding="utf-8")

            from foxshuo import disk as disk_mod
            disk_path = tmp / "disk.img"
            part_bytes = 64 * 1024 * 1024
            geom = store_mod.StoreGeometry(part_bytes)
            with open(disk_path, "wb") as f:
                f.truncate(part_bytes)
            saved_path = sys.path[:]
            for _m in ("apfs_vm", "apple_trust", "build_volumes", "packed_ramdisk", "system_disk", "trust_gate"):
                sys.modules.pop(_m, None)
            try:
                disk = disk_mod.FileDisk(disk_path, writable=True)
                try:
                    disk.write(geom.first_page_block * store_mod.PAGE, b"APFS_HDR" + b"\x00" * 4088)
                    tablet_assemble.seal_store_inplace(disk, 0, geom, scan_limit_byte=4096, extra_pages=set(), sector=4096)
                    before_bytes = disk_path.read_bytes()

                    prebuilt_boot = tmp / "pb_boot"
                    prebuilt_boot.mkdir()
                    (prebuilt_boot / "zhiyu.hw.dtb").write_bytes(b"DTB")
                    for rel in (boot_parts.STAGE0, boot_parts.FRAME_MACOS, boot_parts.FRAME_ANDROID, boot_parts.SHIM):
                        (prebuilt_boot / Path(rel).name).write_bytes(b"X")
                    prebuilt_dirs = {
                        "boot": prebuilt_boot, "kernel": tmp / "pb_kern",
                        "kexts": tmp / "pb_kexts", "userland": tmp / "pb_ul",
                    }
                    for p in prebuilt_dirs.values():
                        p.mkdir(exist_ok=True)

                    attach_readonly_flags = []
                    def fake_attach(path, *, offset=None, size=None, readonly=False):
                        attach_readonly_flags.append(readonly)
                        return "/dev/loop98"

                    fake_layout = {"main": {"volumes": [
                        {"role": 0x1, "index": 0, "uuid": "AAAAAAAA-BBBB-4CCC-8DDD-111111111111"},
                        {"role": 0x10, "index": 1, "uuid": "AAAAAAAA-BBBB-4CCC-8DDD-222222222222"},
                        {"role": 0x40, "index": 2, "uuid": "AAAAAAAA-BBBB-4CCC-8DDD-333333333333"},
                    ]}}
                    fake_boot = b"ANDROID!" + b"\x00" * (bp.PARTITION_BYTES - 8)
                    from unittest import mock
                    with mock.patch.object(tablet_assemble, "verify_and_unpack_prebuilts", return_value=({"revision": "abc"}, prebuilt_dirs)), \
                         mock.patch.object(tablet_assemble, "prepare_apple_inputs", return_value={"KernelCache": tmp / "kc"}) as prep_apple_mock, \
                         mock.patch.object(tablet_assemble, "prepare_upstream_workspace", return_value={
                             "repo_dir": upstream, "build_dir": tmp / "bld", "boot_dir": prebuilt_boot, "foxshuo_slim": True,
                         }), \
                         mock.patch.object(tablet_assemble, "ensure_apfs_module"), \
                         mock.patch.object(tablet_assemble, "_read_only_volumes", return_value=fake_layout), \
                         mock.patch.object(tablet_assemble, "_attach_loop", side_effect=fake_attach), \
                         mock.patch.object(tablet_assemble, "_detach_loop"), \
                         mock.patch.object(tablet_assemble, "scan_inventory_native", return_value={"records": []}) as scan_mock, \
                         mock.patch.object(tablet_assemble.apple_fetch, "load_apple_members", return_value=(None, [])), \
                         mock.patch.object(tablet_assemble, "link_kernel_collection", side_effect=lambda r, b, kz, ks, **k: (kz.write_bytes(b"KC"), ks.write_text("4"))), \
                         mock.patch.object(tablet_assemble, "build_board_adt", side_effect=lambda r, d, u, out, **k: out.write_bytes(b"ADT")), \
                         mock.patch.object(tablet_assemble.boot_parts, "load_parts", return_value={}), \
                         mock.patch.object(tablet_assemble.boot_parts, "build_payload", return_value=b"PAY"), \
                         mock.patch.object(tablet_assemble.boot_parts, "assemble_boot_a", return_value=fake_boot), \
                         mock.patch.object(tablet_assemble.boot_parts, "verify_boot_a", return_value={"ok": True, "problems": []}), \
                         mock.patch.object(tablet_assemble.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")), \
                         mock.patch.object(tablet_assemble, "seal_store_inplace") as seal_mock:
                        res = tablet_assemble.assemble_boot_preserve_data(
                            disk=disk,
                            macos_first_sector=0,
                            macos_partition_bytes=part_bytes,
                            scratch_dir=scratch,
                            firmware_dir=fw_dir,
                            stock_boot_a=b"STOCK",
                            sector=4096,
                            boot_out_dir=boot_out,
                            upstream_src=upstream,
                            bin_dir=bin_dir,
                            apfs_ko=apfs_ko,
                        )
                    self.assertEqual(disk_path.read_bytes(), before_bytes)
                finally:
                    disk.close()
            finally:
                sys.path[:] = saved_path
                for _m in ("apfs_vm", "apple_trust", "build_volumes", "packed_ramdisk", "system_disk", "trust_gate"):
                    sys.modules.pop(_m, None)
            self.assertTrue(res["ok"])
            self.assertTrue(res["preserve_data"])
            self.assertEqual(res["system_uuid"], "AAAAAAAA-BBBB-4CCC-8DDD-111111111111")
            self.assertEqual(attach_readonly_flags, [True])
            self.assertEqual(prep_apple_mock.call_args.kwargs["components"], apple_fetch.BOOT_COMPONENTS)
            self.assertFalse(scan_mock.call_args.kwargs["include_data"])
            seal_mock.assert_not_called()

    def test_host_session_mode_c_preserve_data_on_tablet_assembly(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_mode_c_e2e_") as td:
            tmp = Path(td)
            disk_path = tmp / "dual.img"
            make_dual_disk(disk_path)
            stock_boot = tbp.synth_stock_boot()
            boot_a = tmp / "boot_a.bin"
            boot_a.write_bytes(stock_boot + bytes(BOOT_BYTES - len(stock_boot)))
            boot_b = tmp / "boot_b.bin"
            boot_b.write_bytes(stock_boot + bytes(BOOT_BYTES - len(stock_boot)))
            prebuilt_dir = _make_fake_prebuilt_dir(tmp / "dist")

            from test_apple_fetch import _make_fake_zip, _write_lock
            entries = [(comp, f"apple-{comp}".encode() * 8, 0) for comp in apple_fetch.COMPONENTS]
            blob, members = _make_fake_zip(entries)
            lock_path = tmp / "apple.lock.toml"
            _write_lock(lock_path, blob, members, "https://updates.cdn-apple.com/test/package.bin")
            # Mode C mirror ONLY contains the 2 BOOT_COMPONENTS (not OS / Cryptex)!
            boot_mirror = tmp / "boot_mirror"
            boot_mirror.mkdir()
            for m, (_, plain, _) in zip(members, entries):
                if m["component"] in apple_fetch.BOOT_COMPONENTS:
                    (boot_mirror / m["file"]).write_bytes(plain)

            parts = synth_parts()
            expected_boot = boot_parts.assemble_boot_a(parts, stock_boot, system_uuid=UUID_A)
            boot_sha = hashlib.sha256(expected_boot).hexdigest()

            from foxshuo import gpt as gpt_mod
            from foxshuo.disk import FileDisk
            with FileDisk(disk_path, writable=True) as fd_init:
                _, macos_entry = gpt_mod.read_table(fd_init, sector=BOARD.sector_bytes).find("macos")
                part_base = macos_entry.first * BOARD.sector_bytes
                part_size = macos_entry.size_bytes(BOARD.sector_bytes)
                geom = store_mod.StoreGeometry(part_size)
                fd_init.write(part_base + geom.first_page_block * store_mod.PAGE, b"APFS_HDR" + b"\x00" * 4088)
                tablet_assemble.seal_store_inplace(
                    fd_init, macos_entry.first, geom, scan_limit_byte=4096, extra_pages=set(),
                    sector=BOARD.sector_bytes,
                )
                macos_before = fd_init.read(part_base, min(part_size, 16 * 1024 * 1024))

            calls = []
            def fake_preserve_assembler(*, disk, macos_first_sector, macos_partition_bytes,
                                        scratch_dir, firmware_dir, stock_boot_a, build, system_uuid,
                                        debug, account, detach_scratch, boot_out_dir, **_kw):
                calls.append(dict(
                    macos_first_sector=macos_first_sector,
                    macos_partition_bytes=macos_partition_bytes,
                    apple_files=sorted(p.name for p in (scratch_dir / "apple").glob("*.bin")),
                    has_prebuilt=(scratch_dir / "prebuilt/PREBUILT-SHA256SUMS").is_file(),
                    has_fw=(firmware_dir / "FIRMWARE.json").is_file(),
                ))
                detach_scratch()
                boot_out_dir.mkdir(parents=True, exist_ok=True)
                out_boot = boot_out_dir / "boot_a.img"
                out_boot.write_bytes(expected_boot)
                return dict(
                    ok=True,
                    preserve_data=True,
                    system_uuid=UUID_A,
                    boot_a_path=str(out_boot),
                    boot_a_sha256=boot_sha,
                    boot_a_bytes=len(expected_boot),
                    store_verify={"valid": True},
                    foxshuo_slim=True,
                )

            from test_session import MemDisk
            boot_a_disk = MemDisk(BOOT_BYTES)
            boot_a_disk.write(0, boot_a.read_bytes())
            boot_b_disk = MemDisk(BOOT_BYTES)
            boot_b_disk.write(0, boot_b.read_bytes())

            rig = Rig(disk_path, boot_a=boot_a_disk, boot_b=boot_b_disk, workdir=tmp / "work")
            rig.agent.scratch_dir_override = tmp / "ram_scratch_c"
            rig.agent.work_root = str(tmp / "agent_work")
            rig.agent.preserve_assembler = fake_preserve_assembler
            fw_dir = Path(rig.agent.work_root) / "firmware"
            fw_dir.mkdir(parents=True)
            (fw_dir / "FIRMWARE.json").write_text("{}\n", encoding="utf-8")

            from unittest import mock
            orig_load = apple_fetch.load_apple_members
            try:
                with mock.patch.object(apple_fetch, "load_apple_members",
                                       side_effect=lambda b="26C91", lp=None, components=apple_fetch.COMPONENTS: orig_load(b, lock_path, components=components)):
                    before_boot = boot_a_disk.read(0, 128)
                    res1 = rig.session.run(
                        "C",
                        system_uuid=UUID_A,
                        apple_mirror=boot_mirror,
                        prebuilt_dir=prebuilt_dir,
                        flash_boot=False,
                    )
                self.assertTrue(res1["pending_boot"])
                self.assertEqual(res1["boot_a_sha256"], boot_sha)
                self.assertTrue(Path(res1["boot_a_pending_path"]).is_file())
                self.assertEqual(boot_a_disk.read(0, 128), before_boot)
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(calls[0]["apple_files"]), len(apple_fetch.BOOT_COMPONENTS))
                self.assertTrue(calls[0]["has_prebuilt"] and calls[0]["has_fw"])

                with FileDisk(disk_path, writable=False) as fd_check:
                    self.assertEqual(fd_check.read(part_base, min(part_size, 16 * 1024 * 1024)), macos_before)

                fin = rig.session.flash_boot(Path(res1["boot_a_pending_path"]).read_bytes())
                self.assertTrue(fin["boot"]["verified"])
                self.assertEqual(boot_a_disk.read(0, 8), bp.BOOT_MAGIC)
            finally:
                rig.close()

    def test_copy_into_zero_holes_clears_stale_apfs_checkpoint(self):
        import importlib.util, types
        from unittest import mock
        with tempfile.TemporaryDirectory(prefix="foxshuo_zero_holes_") as td:
            tmp = Path(td)
            repo_img = tmp / "image"
            repo_img.mkdir()
            (repo_img / "system_disk.py").write_text((V2 / "image/system_disk.py").read_text(encoding="utf-8"), encoding="utf-8")
            fake_pr = types.ModuleType("packed_ramdisk")
            fake_pr.data_ranges = lambda _s, sz: [(0, 4096), (32768, 36864)]
            fake_pr.logical_hash = lambda *a: "0" * 64
            with mock.patch.dict(sys.modules, {"packed_ramdisk": fake_pr}):
                spec = importlib.util.spec_from_file_location("test_sys_disk_zero_holes", repo_img / "system_disk.py")
                sd = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(sd)

            src = tmp / "os.raw"
            with open(src, "wb") as f:
                f.write(b"NXSB_NEW" + b"\x11" * 4088)
                f.seek(32768)
                f.write(b"TAIL_DAT" + b"\x22" * 4088)
                f.truncate(65536)

            dst = tmp / "target_dev.img"
            dst.write_bytes((b"STALE_V15_NXSB_XID9999!!" * (65536 // 24 + 1))[:65536])

            sd.copy_into(src, dst, 0, zero_holes=True)
            out = dst.read_bytes()
            self.assertTrue(out[:4096].startswith(b"NXSB_NEW"))
            # Hole between 4096 and 32768 and trailing hole after 36864 must be wiped to zero
            self.assertEqual(out[4096:32768], b"\x00" * (32768 - 4096))
            self.assertTrue(out[32768:36864].startswith(b"TAIL_DAT"))
            self.assertEqual(out[36864:], b"\x00" * (65536 - 36864))

    def test_read_only_volumes_reads_real_apfs_container_without_write(self):
        import importlib.util, struct, uuid
        PAGE = 4096
        spec = importlib.util.spec_from_file_location("apfs_add_volumes_ro_test", V2 / "image/apfs-tools/scripts/apfs-add-volumes.py")
        tools = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tools)

        def seal_obj(buf: bytearray, oid: int, xid: int, otype: int) -> bytes:
            struct.pack_into("<QQII", buf, 8, oid, xid, otype, 0)
            return bytes(tools.seal(buf))

        def build_container_blocks(vol_specs: list[tuple[int, str, int, str]]) -> bytearray:
            # Blocks: 0=NXSB, 1=desc NXSB, 2=desc CPM, 3=spaceman, 4=reaper, 5=container omap,
            #         6=omap root leaf, 7+=volume superblocks
            n_blocks = 12
            buf = bytearray(n_blocks * PAGE)
            xid = 10

            # Block 3: spaceman (cb=1, cab=0, ip_bm_size=1, ip_bitmap_offset=block 10)
            sm = bytearray(PAGE)
            struct.pack_into("<I", sm, tools.SM_PER_CHUNK, 32768)
            struct.pack_into("<II", sm, 64, 1, 0)
            struct.pack_into("<I", sm, tools.SM_DEV_ADDR, 360)
            struct.pack_into("<Q", sm, 360, 11)  # 1 empty/unused chunk info addr placeholder (not read until bitmaps)
            struct.pack_into("<Q", sm, tools.SM_IP_COUNT, 1)
            struct.pack_into("<II", sm, tools.SM_IP_BM_SIZE, 1, 0)
            struct.pack_into("<QQ", sm, tools.SM_IP_BM_BASE, 9, 9)
            struct.pack_into("<I", sm, tools.SM_IP_BITMAP_OFFSET, 400)
            struct.pack_into("<H", sm, 400, 0)
            buf[3 * PAGE:4 * PAGE] = seal_obj(sm, 0x2, xid, 0x80000005)

            # Block 4: reaper
            rp = bytearray(PAGE)
            buf[4 * PAGE:5 * PAGE] = seal_obj(rp, 0x3, xid, 0x80000003)

            # Block 9: internal pool bitmap (1 block); Block 11: empty CIB object
            buf[9 * PAGE:10 * PAGE] = b"\x00" * PAGE
            buf[11 * PAGE:12 * PAGE] = seal_obj(bytearray(PAGE), 0x6, xid, tools.OBJECT_TYPE_CIB | tools.OBJ_PHYSICAL)

            # Volume superblocks starting at block 7, mapped by omap leaf at block 6
            entries = []
            for i, (vol_oid, vol_name, role, vol_uuid) in enumerate(vol_specs):
                blk = 7 + i
                apsb = bytearray(PAGE)
                apsb[32:36] = b"APSB"
                struct.pack_into("<I", apsb, tools.APSB_FS_INDEX, i)
                struct.pack_into("<Q", apsb, tools.APSB_FEATURES, 0x10)
                struct.pack_into("<H", apsb, tools.APSB_ROLE, role)
                apsb[tools.APSB_UUID:tools.APSB_UUID + 16] = uuid.UUID(vol_uuid).bytes
                apsb[tools.APSB_GROUP:tools.APSB_GROUP + 16] = uuid.UUID(vol_specs[-1][3]).bytes
                nb = vol_name.encode("utf-8")
                apsb[tools.APSB_NAME:tools.APSB_NAME + len(nb)] = nb
                buf[blk * PAGE:(blk + 1) * PAGE] = seal_obj(apsb, vol_oid, xid, 0x4000000d)
                entries.append((vol_oid, xid, 0, PAGE, blk))

            # Block 6: container omap B-tree root leaf
            leaf = bytearray(PAGE)
            struct.pack_into("<HHI", leaf, 32, tools.BTNODE_ROOT | tools.BTNODE_FIXED_KV_SIZE, 0, 0)
            struct.pack_into("<HH", leaf, 40, 0, 128)
            struct.pack_into("<IIII", leaf, PAGE - 40, 0, 4096, 16, 16)
            tools.write_leaf(leaf, entries)
            buf[6 * PAGE:7 * PAGE] = seal_obj(leaf, 0x5, xid, 0x4000000b)

            # Block 5: container omap
            omap = bytearray(PAGE)
            struct.pack_into("<Q", omap, 48, 6)
            buf[5 * PAGE:6 * PAGE] = seal_obj(omap, 0x4, xid, 0x4000000b)

            # Block 2: checkpoint map (maps spaceman oid 0x2 -> blk 3, reaper oid 0x3 -> blk 4)
            cpm = bytearray(PAGE)
            struct.pack_into("<II", cpm, 32, tools.CHECKPOINT_MAP_LAST, 2)
            struct.pack_into("<IIIIQQQ", cpm, 40, 0x80000005, 0, PAGE, 0, 0, 0x2, 3)
            struct.pack_into("<IIIIQQQ", cpm, 80, 0x80000003, 0, PAGE, 0, 0, 0x3, 4)
            buf[2 * PAGE:3 * PAGE] = seal_obj(cpm, 0x1, xid, 0x4000000c)

            # Block 0 & 1: NXSB superblock
            nxsb = bytearray(PAGE)
            nxsb[32:36] = b"NXSB"
            struct.pack_into("<IQ", nxsb, 36, PAGE, n_blocks)
            struct.pack_into("<QQII", nxsb, tools.NX_NEXT_OID, 0x100, xid + 1, 2, 1)
            struct.pack_into("<q", nxsb, tools.NX_DESC_BASE, 1)
            struct.pack_into("<IIIIII", nxsb, tools.NX_DESC_NEXT, 0, 0, 1, 2, 0, 0)
            struct.pack_into("<QQQ", nxsb, tools.NX_SPACEMAN, 0x2, 5, 0x3)
            struct.pack_into("<I", nxsb, tools.NX_MAX_FS, 4)
            for idx, (vol_oid, _n, _r, _u) in enumerate(vol_specs):
                struct.pack_into("<Q", nxsb, tools.NX_FS_OID + 8 * idx, vol_oid)
            sealed_sb = seal_obj(nxsb, 0x1, xid, 0x80000001)
            buf[0:PAGE] = sealed_sb
            buf[1 * PAGE:2 * PAGE] = sealed_sb
            return buf

        class FakeSysDisk:
            ISC_BYTES = 12 * PAGE
            @staticmethod
            def volume_tools(_mkapfs):
                return tools
            @staticmethod
            def geometry(logical):
                return ((0, 12 * PAGE), (12 * PAGE, logical - 12 * PAGE))

        with tempfile.TemporaryDirectory(prefix="foxshuo_ro_apfs_") as td:
            img_path = Path(td) / "disk.img"
            base_off = 8192
            isc_buf = build_container_blocks([(0x10, "Recovery", 0x4, "11111111-1111-4111-8111-111111111111")])
            main_buf = build_container_blocks([
                (0x20, "Macintosh HD", 0x1, "AAAAAAAA-BBBB-4CCC-8DDD-111111111111"),
                (0x21, "Preboot", 0x10, "AAAAAAAA-BBBB-4CCC-8DDD-222222222222"),
                (0x22, "Data", 0x40, "AAAAAAAA-BBBB-4CCC-8DDD-333333333333"),
            ])
            raw = bytearray(base_off + len(isc_buf) + len(main_buf))
            raw[base_off:base_off + len(isc_buf)] = isc_buf
            raw[base_off + len(isc_buf):] = main_buf
            img_path.write_bytes(bytes(raw))
            before = img_path.read_bytes()

            layout = tablet_assemble._read_only_volumes(
                img_path, base_off, len(isc_buf) + len(main_buf), Path("/bin/true"), FakeSysDisk, V2
            )
            self.assertEqual(img_path.read_bytes(), before)
            self.assertEqual(layout["isc"]["volumes"][0]["uuid"], "11111111-1111-4111-8111-111111111111")
            mains = {v["role"]: v for v in layout["main"]["volumes"]}
            self.assertEqual(mains[0x1]["uuid"], "AAAAAAAA-BBBB-4CCC-8DDD-111111111111")
            self.assertEqual(mains[0x10]["uuid"], "AAAAAAAA-BBBB-4CCC-8DDD-222222222222")
            self.assertEqual(mains[0x40]["uuid"], "AAAAAAAA-BBBB-4CCC-8DDD-333333333333")


if __name__ == "__main__":
    unittest.main()
