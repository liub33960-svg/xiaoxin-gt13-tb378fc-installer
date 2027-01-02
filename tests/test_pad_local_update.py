# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for the Pad-local boot_a update path:
  * pad_trust: pure-Python TrustCache sidecar / CDHash parsing
  * stage_pad_updater: runnable foxshuo-pad-updater package staging
  * pad_update: on-tablet `assemble` orchestration (mocked upstream tools)
  * foxshuo-boot-flash: C validation / stage0 guardrail logic (host harness)
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "src" / "installer"))
sys.path.insert(0, str(REPO / "boot" / "adt"))
sys.path.insert(0, str(REPO / "ci"))

import test_boot_pack as tbp  # noqa: E402
from foxshuo import boot_pack as bp  # noqa: E402
from foxshuo import boot_parts, pad_trust, pad_update, tablet_assemble  # noqa: E402
from foxshuo import tablet_identity as tid  # noqa: E402
from unixnu import devicetree as dt  # noqa: E402

KEY = (REPO / "resources" / "keys" / "avb_testkey_rsa4096.pem").read_text(encoding="utf-8")
ZSTD = shutil.which("zstd")
CLANG = shutil.which("clang") or shutil.which("cc")
SYSTEM_UUID = "11223344-5566-4777-8899-AABBCCDDEEFF"
ALT_UUID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"

# ---------------------------------------------------------------------------------------------
# TrustCache / Mach-O fixtures
# ---------------------------------------------------------------------------------------------


def _der(tag: int, body: bytes) -> bytes:
    if len(body) < 128:
        return bytes([tag, len(body)]) + body
    lb = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(lb)]) + lb + body


def _im4p(kind: bytes, payload: bytes) -> bytes:
    seq = _der(0x16, b"IM4P") + _der(0x16, kind) + _der(0x16, b"") + _der(0x04, payload)
    return _der(0x30, seq)


def _trust_module(entries, uuid_bytes: bytes = b"\x11" * 16) -> bytes:
    entries = sorted({(bytes(h), int(t)) for h, t in entries})
    head = struct.pack("<I16sI", 2, uuid_bytes, len(entries))
    return head + b"".join(h + bytes([t, 0, 0, 0]) for h, t in entries)


def _macho(alg: int = 2, cputype: int = 0x0100000C, filetype: int = 2) -> bytes:
    cd = bytearray(60)
    struct.pack_into(">I", cd, 0, 0xFADE0C02)
    struct.pack_into(">I", cd, 4, len(cd))
    struct.pack_into(">I", cd, 8, 0x20400)
    cd[36] = 32  # hashSize
    cd[37] = alg  # hashType
    sig = struct.pack(">III", 0xFADE0CC0, 12 + 8 + len(cd), 1)
    sig += struct.pack(">II", 0xFADE0C02, 20) + bytes(cd)
    header = bytearray(32)
    struct.pack_into("<I", header, 0, 0xFEEDFACF)
    struct.pack_into("<I", header, 4, cputype)
    struct.pack_into("<I", header, 12, filetype)
    struct.pack_into("<I", header, 16, 1)   # ncmds
    struct.pack_into("<I", header, 20, 16)  # sizeofcmds
    lc = struct.pack("<IIII", 0x1D, 16, 48, len(sig))
    return bytes(header) + lc + sig


def _macho_cdhash(alg: int = 2) -> bytes:
    return hashlib.sha256(_macho(alg)[48 + 20:48 + 20 + 60]).digest()[:20]


class PadTrustTests(unittest.TestCase):
    def test_apple_bundle_parses_pinned_im4p_members(self):
        mods = {
            "StaticTrustCache": ("trst", _trust_module({(b"\xaa" * 20, 2)})),
            "Cryptex1,SystemTrustCache": ("trcs", _trust_module({(b"\xbb" * 20, 3)})),
            "Cryptex1,AppTrustCache": ("trca", _trust_module({(b"\xcc" * 20, 2)})),
        }
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            members = []
            for comp, (kind, payload) in mods.items():
                raw = _im4p(kind.encode(), payload)
                (cache / f"{comp}.im4p").write_bytes(raw)
                members.append({"component": comp, "file": f"{comp}.im4p",
                                "sha256": hashlib.sha256(raw).hexdigest()})
            blob = pad_trust.apple_bundle(cache, members)
            self.assertEqual(blob, pad_trust.bundle_from_modules([m[1] for m in mods.values()]))
            self.assertEqual(len(pad_trust.split_modules(blob)), 3)
            self.assertEqual(pad_trust.trusted_entries(blob),
                             {(b"\xaa" * 20, 2), (b"\xbb" * 20, 3), (b"\xcc" * 20, 2)})
            # digest mismatch is rejected
            bad = [dict(members[0], sha256="0" * 64)] + members[1:]
            with self.assertRaises(pad_trust.TrustError):
                pad_trust.apple_bundle(cache, bad)
            # wrong IM4P kind is rejected
            raw = _im4p(b"xxxx", mods["StaticTrustCache"][1])
            (cache / "bad.im4p").write_bytes(raw)
            bad_kind = [{"component": "StaticTrustCache", "file": "bad.im4p",
                         "sha256": hashlib.sha256(raw).hexdigest()}] + members[1:]
            with self.assertRaises(pad_trust.TrustError):
                pad_trust.apple_bundle(cache, bad_kind)

    def test_make_trust_merges_without_duplicating_base_entries(self):
        base_mod = _trust_module({(b"\x01" * 20, 2)})
        base = pad_trust.bundle_from_modules([base_mod])
        entries = {(b"\x01" * 20, 2), (b"\x02" * 20, 3), (b"\x02" * 20, 3)}
        out = pad_trust.make_trust(entries, base)
        modules = pad_trust.split_modules(out)
        self.assertEqual(len(modules), 2)
        self.assertEqual(pad_trust.trusted_entries(pad_trust.bundle_from_modules([modules[0]])),
                         {(b"\x02" * 20, 3)})
        self.assertEqual(modules[1], base_mod)  # base modules preserved verbatim
        self.assertEqual(pad_trust.trusted_entries(out), entries | {(b"\x01" * 20, 2)})
        self.assertEqual(out, pad_trust.make_trust(entries, base))  # deterministic
        # nothing new -> base modules only
        same = pad_trust.make_trust({(b"\x01" * 20, 2)}, base)
        self.assertEqual(pad_trust.split_modules(same), [base_mod])

    def test_merge_bundles_dedupes_modules_and_ignores_garbage(self):
        m1 = _trust_module({(b"\x01" * 20, 2)})
        m2 = _trust_module({(b"\x02" * 20, 3)}, uuid_bytes=b"\x22" * 16)
        a = pad_trust.bundle_from_modules([m1])
        b = pad_trust.bundle_from_modules([m1, m2])
        merged = pad_trust.merge_bundles(a, b, b"", b"garbage-not-a-bundle")
        self.assertEqual(pad_trust.split_modules(merged), [m1, m2])

    def test_cdhash_slices_thin_and_fat(self):
        macho = _macho(alg=2)
        want = hashlib.sha256(macho[68:68 + 60]).digest()[:20]
        self.assertEqual(pad_trust.cdhash_slices(macho), [(want, 2, 0x0100000C, 2)])
        # unsiged / non-Mach-O files yield nothing
        self.assertEqual(pad_trust.cdhash_slices(b"plain text"), [])
        self.assertEqual(pad_trust.cdhash_slices(macho[:32]), [])
        # alg 3 (sha256 best) also works; sha1 is lower rank
        m3 = pad_trust.cdhash_slices(_macho(alg=1))
        self.assertEqual(len(m3), 1)
        self.assertEqual(m3[0][1], 1)
        # FAT wrapper
        fat = struct.pack(">II", 0xCAFEBABE, 1)
        fat += struct.pack(">IIIII", 0x0100000C, 0, 4096, len(macho), 12)
        fat += bytes(4096 - 28) + macho
        self.assertEqual(pad_trust.cdhash_slices(fat), [(want, 2, 0x0100000C, 2)])

    def test_entries_for_file_and_tree_and_system_scan(self):
        macho = _macho(alg=2)
        want = {(hashlib.sha256(macho[68:68 + 60]).digest()[:20], 2)}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "System").mkdir()
            (root / "System" / "libA.dylib").write_bytes(macho)
            (root / "System" / "notes.txt").write_text("hi", encoding="utf-8")
            (root / "System" / "Templates").mkdir()
            (root / "System" / "Templates" / "T.dylib").write_bytes(_macho(alg=1))
            (root / "System" / "Volumes").mkdir()
            (root / "System" / "Volumes" / "Data").mkdir()
            (root / "System" / "Volumes" / "Data" / "D.dylib").write_bytes(_macho(alg=1))
            (root / "System" / "Volumes" / "Preboot").mkdir()
            pdir = root / "System" / "Volumes" / "Preboot" / "P"
            pdir.mkdir()
            (pdir / "boot.dylib").write_bytes(_macho(alg=2))
            (root / "usr" / "bin").mkdir(parents=True)
            (root / "usr" / "bin" / "tool").write_bytes(_macho(alg=2))
            (root / "usr" / "local" / "bin").mkdir(parents=True)
            (root / "usr" / "local" / "bin" / "skipme").write_bytes(_macho(alg=2))

            self.assertEqual(pad_trust.entries_for_file(root / "System" / "libA.dylib"), want)
            self.assertEqual(pad_trust.entries_for_file(root / "System" / "notes.txt"), set())
            self.assertEqual(pad_trust.entries_for_tree(root / "System", skip_dir_names=frozenset({"Volumes"}),
                                                        skip_rel_prefixes=("Templates",)), want)
            self.assertEqual(pad_trust.system_entries(root), want)
            # symlinks are not followed
            (root / "System" / "link.dylib").symlink_to(root / "System" / "libA.dylib")
            self.assertEqual(pad_trust.system_entries(root), want)


# ---------------------------------------------------------------------------------------------
# stage_pad_updater
# ---------------------------------------------------------------------------------------------


class StagePadUpdaterTests(unittest.TestCase):
    def test_build_pad_updater_layout_and_wrapper(self):
        import stage_pad_updater

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lz4 = root / "fake-lz4"
            lz4.write_bytes(b"#!/bin/sh\nexit 0\n")
            os.chmod(lz4, 0o755)
            out = root / "pad-updater"
            stage_pad_updater.build_pad_updater(REPO, out, lz4=lz4)
            self.assertEqual((out / "foxshuo-pad-update").stat().st_mode & 0o777, 0o755)
            self.assertTrue((out / "foxshuo" / "pad_update.py").is_file())
            self.assertTrue((out / "foxshuo" / "pad_trust.py").is_file())
            self.assertTrue((out / "foxshuo" / "boot_pack.py").is_file())
            self.assertFalse(list((out / "foxshuo").rglob("__pycache__")))
            self.assertTrue((out / "upstream" / "tools" / "build-support" / "collection.py").is_file())
            self.assertTrue((out / "upstream" / "boot" / "adt" / "make-erhai-adt.py").is_file())
            self.assertTrue((out / "upstream" / "pins" / "kernel-build.lock.toml").is_file())
            self.assertTrue((out / "upstream" / "resources" / "keys" / "avb_testkey_rsa4096.pem").is_file())
            self.assertEqual((out / "tools" / "lz4").read_bytes(), lz4.read_bytes())
            self.assertEqual((out / "tools" / "lz4").stat().st_mode & 0o777, 0o755)
            self.assertIn("foxshuo-pad-update assemble", (out / "README.txt").read_text(encoding="utf-8"))

            # bundled wrapper actually dispatches to the pure-Python module
            proc = subprocess.run([str(out / "foxshuo-pad-update"), "assemble", "--help"],
                                  capture_output=True, text=True, cwd=str(out),
                                  env=dict(os.environ, PYTHONPATH=""))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("--prebuilt-dir", proc.stdout)
            self.assertIn("--apple-dir", proc.stdout)
            self.assertIn("--current-boot", proc.stdout)

    def test_missing_wrapper_rejected(self):
        import stage_pad_updater

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "src" / "installer" / "foxshuo").mkdir(parents=True)
            (root / "VERSION").write_text("1.0.0\n", encoding="utf-8")
            with self.assertRaises(FileNotFoundError):
                stage_pad_updater.build_pad_updater(root, root / "out")


# ---------------------------------------------------------------------------------------------
# pad_update helpers + assemble_on_pad
# ---------------------------------------------------------------------------------------------


def _make_adt(identity: tid.TabletIdentity, version: str, uuid: str) -> bytes:
    root_props = [
        ("model", b"Mac17,11\x00"),
        ("serial-number", identity.serial.encode("ascii") + b"\x00"),
        ("mlb-serial-number", identity.mlb.encode("ascii") + b"\x00"),
    ]
    chosen_props = [
        ("unique-chip-id", identity.ecid),
        ("mac-address-wifi0", identity.wifi_mac),
        ("system-firmware-version", version.encode("ascii") + b"\x00"),
        ("system-uuid", b"<key>UUID</key><string>" + uuid.encode("ascii") + b"</string>"),
    ]
    return dt.node("device-tree", root_props, [dt.node("chosen", chosen_props)])


FRAME_MAC = b"\x11" * bp.FRAME_BYTES
FRAME_AND = b"\x22" * bp.FRAME_BYTES


def _synth_parts(adt: bytes, *, seed: bytes, trust: bytes, stage0: bytes | None = None) -> dict:
    return {
        boot_parts.STAGE0: tbp.synth_stage0() if stage0 is None else stage0,
        boot_parts.FRAME_MACOS: FRAME_MAC,
        boot_parts.FRAME_ANDROID: FRAME_AND,
        boot_parts.SHIM: tbp.synth_shim(padded=0x4000),
        boot_parts.ADT: adt,
        boot_parts.KC_LZ4: b"\x04\x22\x4d\x18" + b"LZ4DATA" * 8,
        boot_parts.KC_RAW_SIZE: b"4096\n",
        boot_parts.SEED: seed,
        boot_parts.TRUST: trust,
    }


def _make_current_boot(identity: tid.TabletIdentity, *, uuid: str = SYSTEM_UUID,
                       version: str = "XiaoxinPad-Pro-GT13-macOS 3.0.0 (000000000000)",
                       seed: bytes = b"DBRDISK1" + b"\x00" * 40, trust: bytes = b"OLDTRUST" * 4,
                       stage0: bytes | None = None) -> bytes:
    adt = _make_adt(identity, version, uuid)
    parts = _synth_parts(adt, seed=seed, trust=trust, stage0=stage0)
    return boot_parts.assemble_boot_a(parts, tbp.synth_stock_boot(), key_pem=KEY)


def _write_tar_zst(archive: Path, files: dict[str, bytes]) -> str:
    if not ZSTD:
        raise unittest.SkipTest("zstd CLI required")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for rel, data in sorted(files.items()):
            ti = tarfile.TarInfo(rel)
            ti.size = len(data)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))
    proc = subprocess.run([ZSTD, "-q", "-c", "-"], input=buf.getvalue(), capture_output=True, check=True)
    archive.write_bytes(proc.stdout)
    return hashlib.sha256(proc.stdout).hexdigest()


def _make_prebuilt_dir(pdir: Path, *, stage0: bytes | None = None) -> Path:
    pdir.mkdir(parents=True, exist_ok=True)
    st0 = tbp.synth_stage0() if stage0 is None else stage0
    contents = {
        "boot": {
            "stage0_bento_zhiyu.bin": st0,
            "zhiyu.hw.dtb": b"dtb-stub",
            "menu_macos.rgb565": FRAME_MAC,
            "menu_android.rgb565": FRAME_AND,
            "zhiyu-xnu-shim.bin": tbp.synth_shim(padded=0x4000),
            "avb_testkey_rsa4096.pem": KEY.encode("utf-8"),
        },
        "kernel": {"kernel.macho": b"macho-stub"},
        "kexts": {"native-kexts/Foo.json": b"{}", "persistent-kexts/Bar.json": b"{}"},
        "userland": {"graphics/adreno-firmware": b"bin", "utilities/install/usr/bin/x": b"x"},
    }
    pkgs = {}
    for role, files in contents.items():
        fname = f"zhiyu-prebuilt-{role}.tar.zst"
        sha = _write_tar_zst(pdir / fname, files)
        pkgs[role] = {"file": fname, "bytes": (pdir / fname).stat().st_size, "sha256": sha}
    manifest = {"schema": 1, "version": "3.1.0", "commit": "abc123def456",
                "source_date_epoch": 1794009600, "packages": pkgs}
    mpath = pdir / "prebuilt-manifest.json"
    mpath.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    lines = [f"{pkgs[r]['sha256']}  {pkgs[r]['file']}" for r in contents]
    lines.append(f"{hashlib.sha256(mpath.read_bytes()).hexdigest()}  prebuilt-manifest.json")
    (pdir / "PREBUILT-SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return pdir


def _make_upstream(root: Path) -> Path:
    up = root / "upstream"
    (up / "tools" / "build-support").mkdir(parents=True)
    (up / "tools" / "build-support" / "collection.py").write_text("# stub\n", encoding="utf-8")
    (up / "boot" / "adt").mkdir(parents=True)
    (up / "boot" / "adt" / "make-erhai-adt.py").write_text("# stub\n", encoding="utf-8")
    (up / "pins").mkdir(parents=True)
    (up / "pins" / "kernel-build.lock.toml").write_text(
        '[desktop_collection]\nsha256 = "0000000000000000000000000000000000000000000000000000000000000000"\n',
        encoding="utf-8")
    return up


class PadUpdateUnitTests(unittest.TestCase):
    def test_stage0_guard_ignores_payload_size_but_detects_protected_changes(self):
        cur = bytearray(0x2D00000)
        cur[0:8] = b"ANDROID!"
        new = bytearray(cur)
        self.assertFalse(pad_update.stage0_guard_diff(bytes(new), bytes(cur)))
        # header kernel_size / ramdisk_size may change with the payload size
        struct.pack_into("<II", new, 8, 0x5000000, 0)
        self.assertFalse(pad_update.stage0_guard_diff(bytes(new), bytes(cur)))
        # payload area (>= 0x2c00000) is not part of the guard
        new[0x2C01000] ^= 0xFF
        self.assertFalse(pad_update.stage0_guard_diff(bytes(new), bytes(cur)))
        # other header fields are protected
        new2 = bytearray(cur)
        new2[24] ^= 0x01
        self.assertTrue(pad_update.stage0_guard_diff(bytes(new2), bytes(cur)))
        # Android kernel / stage0 / frames body is protected
        new3 = bytearray(cur)
        new3[0x1000 + 0x1234] ^= 0x01
        self.assertTrue(pad_update.stage0_guard_diff(bytes(new3), bytes(cur)))
        new4 = bytearray(cur)
        new4[0x2BFFFFF] ^= 0x01
        self.assertTrue(pad_update.stage0_guard_diff(bytes(new4), bytes(cur)))

    def test_adt_base_version(self):
        ident = tid.generate_random_identity()
        adt = _make_adt(ident, "XiaoxinPad-Pro-GT13-macOS 3.0.0 (abcdef123456)", SYSTEM_UUID)
        self.assertEqual(pad_update._adt_base_version(adt), "XiaoxinPad-Pro-GT13-macOS 3.0.0 (abcdef123456)")
        self.assertIsNone(pad_update._adt_base_version(b"not-an-adt"))

    def test_running_system_uuid_uses_diskutil(self):
        import plistlib

        class Proc:
            returncode = 0
            stdout = plistlib.dumps({"VolumeUUID": SYSTEM_UUID.lower()})

        with mock.patch.object(pad_update.subprocess, "run", return_value=Proc()) as run:
            self.assertEqual(pad_update.running_system_uuid("/"), SYSTEM_UUID)
            cmd = run.call_args[0][0]
            self.assertEqual(cmd[0], "/usr/sbin/diskutil")
            self.assertIn("info", cmd)

        class Bad:
            returncode = 1
            stdout = b""

        with mock.patch.object(pad_update.subprocess, "run", return_value=Bad()):
            self.assertIsNone(pad_update.running_system_uuid("/"))

    def test_extract_current_boot_and_rejects_bad_images(self):
        ident = tid.generate_random_identity()
        seed = b"DBRDISK1-SEED-" + bytes(range(64))
        trust = b"OLDTRUST-1234"
        image = _make_current_boot(ident, seed=seed, trust=trust)
        self.assertEqual(len(image), bp.PARTITION_BYTES)
        old = pad_update._extract_current_boot(image)
        self.assertEqual(old["identity"], ident)
        self.assertEqual(old["system_uuid"], SYSTEM_UUID)
        self.assertEqual(old["zhyb"].seed, seed)
        self.assertEqual(old["zhyb"].trust, trust)

        with self.assertRaises(pad_update.PadUpdateError):
            pad_update._extract_current_boot(image[:-1])
        with self.assertRaises(pad_update.PadUpdateError):
            pad_update._extract_current_boot(bytes(1024))
        tampered = bytearray(image)
        tampered[0x3000] ^= 0x01
        with self.assertRaises(pad_update.PadUpdateError) as ctx:
            pad_update._extract_current_boot(bytes(tampered))
        self.assertIn("AVB", str(ctx.exception))


@unittest.skipUnless(ZSTD, "zstd CLI required")
class PadUpdateAssembleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_pad_asm_"))
        self.ident = tid.generate_random_identity()
        self.seed = b"DBRDISK1" + bytes((i * 5) & 0xFF for i in range(200))
        self.old_trust = b"OLDTRUST" * 8
        self.current = _make_current_boot(self.ident, seed=self.seed, trust=self.old_trust)
        self.current_path = self.tmp / "current_boot_a.img"
        self.current_path.write_bytes(self.current)
        self.upstream = _make_upstream(self.tmp)
        self.fake_macos = self.tmp / "fake_macos"
        self.fake_macos.mkdir()
        self.lz4 = self.tmp / "lz4"
        self.lz4.write_bytes(b"#!/bin/sh\nexit 0\n")
        os.chmod(self.lz4, 0o755)
        self.apple_dir = self.tmp / "apple"
        self.apple_dir.mkdir()
        for name in ("StaticTrustCache", "Cryptex1,SystemTrustCache",
                     "Cryptex1,AppTrustCache", "KernelCache"):
            (self.apple_dir / f"{name}.im4p").write_bytes(b"stub")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _patches(self, *, identity_override=None):
        def fake_prepare_apple(apple_dir, *, build="26C91", lock_path=None, unlink_encrypted=True,
                               components=(), progress=None):
            return {name: Path(apple_dir) / f"{name}.im4p"
                    for name in ("StaticTrustCache", "Cryptex1,SystemTrustCache",
                                 "Cryptex1,AppTrustCache", "KernelCache")}

        def fake_decompress(im4p_path, out_path, *, expected_sha256=None):
            out_path = Path(out_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"KC-BIN")
            return out_path

        def fake_build_trust(prebuilt_dirs, apple_dir, macos_root, old_trust, *, scan_system=True,
                             build="26C91", progress=None):
            return b"NEWTRUST" * 16, {"new_entries": 7, "system_entries": 0, "bytes": 128}

        def fake_link(repo_dir, build_dir, out_lz4, out_raw_size, *, env_extra=None):
            Path(out_lz4).write_bytes(b"\x04\x22\x4d\x18" + b"NEWKC" * 64)
            Path(out_raw_size).write_text("8192\n", encoding="utf-8")
            return Path(out_lz4), Path(out_raw_size)

        def fake_build_adt(repo_dir, hw_dtb, system_uuid, out_adt, *, product="TB378FC", debug=False,
                           env_extra=None, identity=None):
            rev = (env_extra or {}).get("PROJECT_REVISION", "unknown")
            ident = identity if identity_override is None else identity_override
            adt = _make_adt(ident, f"XiaoxinPad-Pro-GT13-macOS 3.1.0 ({rev})", system_uuid)
            out_adt = Path(out_adt)
            out_adt.parent.mkdir(parents=True, exist_ok=True)
            out_adt.write_bytes(adt)
            return out_adt

        return [
            mock.patch.object(pad_update.tablet_assemble, "prepare_apple_inputs", side_effect=fake_prepare_apple),
            mock.patch.object(pad_update.tablet_assemble, "decompress_kernelcache", side_effect=fake_decompress),
            mock.patch.object(pad_update, "build_trust", side_effect=fake_build_trust),
            mock.patch.object(pad_update.tablet_assemble, "link_kernel_collection", side_effect=fake_link),
            mock.patch.object(pad_update.tablet_assemble, "build_board_adt", side_effect=fake_build_adt),
        ]

    def _run(self, prebuilt_dir, out, *, extra_patches=()):
        patches = self._patches() + list(extra_patches)
        for p in patches:
            p.start()
        try:
            return pad_update.assemble_on_pad(
                prebuilt_dir=prebuilt_dir, apple_dir=self.apple_dir,
                current_boot=self.current_path, out=out,
                work_dir=self.tmp / "work", keep_work=True,
                system_uuid=SYSTEM_UUID, upstream_src=self.upstream,
                lz4_bin=str(self.lz4), macos_root=self.fake_macos, scan_system=False,
            )
        finally:
            for p in reversed(patches):
                p.stop()

    def test_assemble_preserves_identity_seed_and_guards_stage0(self):
        prebuilt = _make_prebuilt_dir(self.tmp / "prebuilt")
        out = self.tmp / "out" / "new_boot_a.img"
        result = self._run(prebuilt, out)
        self.assertTrue(result["ok"], result)
        self.assertEqual(out.stat().st_size, bp.PARTITION_BYTES)
        data = out.read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), result["sha256"])
        self.assertEqual(result["bytes"], bp.PARTITION_BYTES)

        # identity / uuid / seed / trust
        parsed = bp.parse_boot_a(data)
        zhyb = bp.find_zhyb(data[bp.PAGE + bp.MACOS_KERNEL_OFFSET:
                                bp.PAGE + int(parsed["header"]["kernel_size"])])
        self.assertEqual(tid.extract_identity_from_adt(zhyb.adt), self.ident)
        self.assertEqual(bp.read_system_uuid(zhyb.adt), SYSTEM_UUID)
        self.assertEqual(zhyb.seed, self.seed)
        self.assertEqual(zhyb.trust, b"NEWTRUST" * 16)
        self.assertEqual(result["identity"], {
            "serial": self.ident.serial, "mlb": self.ident.mlb,
            "ecid": self.ident.ecid_hex, "wifi_mac": self.ident.wifi_mac_hex,
        })
        self.assertEqual(result["preserved"]["seed_bytes"], len(self.seed))
        self.assertEqual(result["preserved"]["trust_bytes"], 128)
        self.assertEqual(result["base_version"], "XiaoxinPad-Pro-GT13-macOS 3.1.0 (abc123def456)")
        self.assertEqual(result["upstream_version"], "abc123def456")
        # payload changed -> bytes at 0x2c00000.. differ, but the protected region still matches
        self.assertNotEqual(data[bp.PAGE + bp.MACOS_KERNEL_OFFSET:bp.PAGE + bp.MACOS_KERNEL_OFFSET + 16 * 4096],
                            self.current[bp.PAGE + bp.MACOS_KERNEL_OFFSET:bp.PAGE + bp.MACOS_KERNEL_OFFSET + 16 * 4096])
        self.assertTrue(result["stage0_guard"]["unchanged"])
        self.assertFalse(result["stage0_guard"]["allow_stage0_update_required"])
        self.assertFalse(pad_update.stage0_guard_diff(data, self.current))
        # AVB signature is valid and verifies against the bundled key
        verify = boot_parts.verify_boot_a(data, key_pem=KEY, system_uuid=SYSTEM_UUID)
        self.assertTrue(verify["ok"], verify["problems"])

    def test_assemble_flags_stage0_change(self):
        alt_stage0 = bytearray(tbp.synth_stage0())
        alt_stage0[-1] ^= 0x5A
        prebuilt = _make_prebuilt_dir(self.tmp / "prebuilt_alt", stage0=bytes(alt_stage0))
        out = self.tmp / "out" / "alt_boot_a.img"
        result = self._run(prebuilt, out)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["stage0_guard"]["unchanged"])
        self.assertTrue(result["stage0_guard"]["allow_stage0_update_required"])
        data = out.read_bytes()
        self.assertTrue(pad_update.stage0_guard_diff(data, self.current))
        # the stage0 magic stays valid, so --allow-stage0-update would be accepted
        self.assertEqual(data[0x2361090:0x2361090 + 16], b"ZHIYU-BENTO-V1\x00\x00")

    def test_assemble_rejects_identity_drift(self):
        prebuilt = _make_prebuilt_dir(self.tmp / "prebuilt_drift")
        out = self.tmp / "out" / "drift.img"
        other = tid.generate_random_identity()
        patches = [
            mock.patch.object(pad_update.tablet_assemble, "prepare_apple_inputs",
                              side_effect=lambda *a, **k: {
                                  name: self.apple_dir / f"{name}.im4p"
                                  for name in ("StaticTrustCache", "Cryptex1,SystemTrustCache",
                                               "Cryptex1,AppTrustCache", "KernelCache")}),
            mock.patch.object(pad_update.tablet_assemble, "decompress_kernelcache",
                              side_effect=lambda im4p, out_path, **k: (
                                  Path(out_path).parent.mkdir(parents=True, exist_ok=True),
                                  Path(out_path).write_bytes(b"KC"))[1]),
            mock.patch.object(pad_update, "build_trust",
                              return_value=(b"T" * 32, {"new_entries": 1, "system_entries": 0, "bytes": 32})),
            mock.patch.object(pad_update.tablet_assemble, "link_kernel_collection",
                              side_effect=lambda r, b, o, s, **k: (Path(o).write_bytes(b"\x04\x22\x4d\x18KC"),
                                                                   Path(s).write_text("8192\n"))),
            mock.patch.object(pad_update.tablet_assemble, "build_board_adt",
                              side_effect=lambda r, h, u, o, **k: (
                                  Path(o).parent.mkdir(parents=True, exist_ok=True),
                                  Path(o).write_bytes(_make_adt(other, "X 3.1.0 (abc123def456)", u)))),
        ]
        for p in patches:
            p.start()
        try:
            with self.assertRaises(pad_update.PadUpdateError) as ctx:
                pad_update.assemble_on_pad(
                    prebuilt_dir=prebuilt, apple_dir=self.apple_dir,
                    current_boot=self.current_path, out=out,
                    work_dir=self.tmp / "work_drift", system_uuid=SYSTEM_UUID,
                    upstream_src=self.upstream, lz4_bin=str(self.lz4),
                    macos_root=self.fake_macos, scan_system=False,
                )
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertIn("did not preserve the tablet identity", str(ctx.exception))
        self.assertFalse(out.exists())

    def test_assemble_rejects_bad_current_boot_and_missing_lz4(self):
        prebuilt = _make_prebuilt_dir(self.tmp / "prebuilt_bad")
        bad = self.tmp / "bad_boot.img"
        bad.write_bytes(b"ANDROID!" + b"\x00" * 4096)
        with self.assertRaises(pad_update.PadUpdateError):
            pad_update.assemble_on_pad(
                prebuilt_dir=prebuilt, apple_dir=self.apple_dir,
                current_boot=bad, out=self.tmp / "out" / "x.img",
                system_uuid=SYSTEM_UUID, upstream_src=self.upstream,
                lz4_bin=str(self.lz4), macos_root=self.fake_macos, scan_system=False,
            )
        with self.assertRaises(pad_update.PadUpdateError) as ctx:
            pad_update.assemble_on_pad(
                prebuilt_dir=prebuilt, apple_dir=self.apple_dir,
                current_boot=self.current_path, out=self.tmp / "out" / "x.img",
                system_uuid=SYSTEM_UUID, upstream_src=self.upstream,
                lz4_bin=str(self.tmp / "no-such-lz4"), macos_root=self.fake_macos, scan_system=False,
            )
        self.assertIn("lz4", str(ctx.exception))

    def test_assemble_allows_explicit_system_uuid_override(self):
        prebuilt = _make_prebuilt_dir(self.tmp / "prebuilt_uuid")
        out = self.tmp / "out" / "uuid.img"
        patches = self._patches()
        for p in patches:
            p.start()
        try:
            result = pad_update.assemble_on_pad(
                prebuilt_dir=prebuilt, apple_dir=self.apple_dir,
                current_boot=self.current_path, out=out,
                work_dir=self.tmp / "work_uuid", system_uuid=ALT_UUID,
                upstream_src=self.upstream, lz4_bin=str(self.lz4),
                macos_root=self.fake_macos, scan_system=False,
            )
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["system_uuid"], ALT_UUID)
        self.assertEqual(result["preserved"]["system_uuid_source"], "current-boot")
        data = out.read_bytes()
        parsed = bp.parse_boot_a(data)
        zhyb = bp.find_zhyb(data[bp.PAGE + bp.MACOS_KERNEL_OFFSET:
                                bp.PAGE + int(parsed["header"]["kernel_size"])])
        self.assertEqual(bp.read_system_uuid(zhyb.adt), ALT_UUID)
        self.assertEqual(tid.extract_identity_from_adt(zhyb.adt), self.ident)

    def test_assemble_reads_live_system_uuid_from_running_macos(self):
        prebuilt = _make_prebuilt_dir(self.tmp / "prebuilt_live")
        out = self.tmp / "out" / "live.img"
        fw_dir = self.tmp / "fw"
        fw_dir.mkdir()
        (fw_dir / "dummy.bin").write_bytes(b"fw")
        patches = self._patches() + [
            mock.patch.object(pad_update, "running_system_uuid", return_value=ALT_UUID),
        ]
        for p in patches:
            p.start()
        try:
            result = pad_update.assemble_on_pad(
                prebuilt_dir=prebuilt, apple_dir=self.apple_dir,
                current_boot=self.current_path, out=out,
                work_dir=self.tmp / "work_live", upstream_src=self.upstream,
                lz4_bin=str(self.lz4), firmware_dir=fw_dir,
                macos_root=None, scan_system=False,
            )
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["system_uuid"], ALT_UUID)
        self.assertEqual(result["preserved"]["system_uuid_source"], "live")
        data = out.read_bytes()
        parsed = bp.parse_boot_a(data)
        zhyb = bp.find_zhyb(data[bp.PAGE + bp.MACOS_KERNEL_OFFSET:
                                bp.PAGE + int(parsed["header"]["kernel_size"])])
        self.assertEqual(bp.read_system_uuid(zhyb.adt), ALT_UUID)

    def test_cli_parser_requires_arguments(self):
        parser = pad_update.build_parser()
        args = parser.parse_args(["assemble", "--prebuilt-dir", "p", "--apple-dir", "a",
                                  "--current-boot", "c", "--out", "o"])
        self.assertEqual(args.command, "assemble")
        self.assertFalse(args.json)
        with self.assertRaises(SystemExit):
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                parser.parse_args(["assemble"])


# ---------------------------------------------------------------------------------------------
# foxshuo-boot-flash C validation harness (macOS host)
# ---------------------------------------------------------------------------------------------

HARNESS_C = r"""
#define main foxshuo_boot_flash_main
#include "foxshuo-boot-flash.c"
#undef main

static uint8_t *read_all(const char *path, size_t *out_len)
{
  FILE *f = fopen(path, "rb");
  if (!f) return NULL;
  fseek(f, 0, SEEK_END);
  long n = ftell(f);
  fseek(f, 0, SEEK_SET);
  uint8_t *buf = malloc((size_t)n);
  if (!buf || fread(buf, 1, (size_t)n, f) != (size_t)n) { fclose(f); free(buf); return NULL; }
  fclose(f);
  *out_len = (size_t)n;
  return buf;
}

int main(int argc, char **argv)
{
  if (argc != 2) return 2;
  size_t len = 0;
  uint8_t *img = read_all(argv[1], &len);
  if (!img) return 3;
  char err[256] = "";
  uint8_t digest[32];
  char hex[65];

  sha256_buf("abc", 3, digest);
  hex_encode(digest, 32, hex);
  printf("sha256=%s\n", hex);

  int hdr_ok = verify_android_boot_header(img, len, err, sizeof err);
  printf("header_ok=%d\n", hdr_ok);
  int avb_ok = verify_avb_footer(img, len, err, sizeof err);
  printf("avb_ok=%d\n", avb_ok);
  printf("guard_self=%d\n", boot_a_guard_diff(img, img));

  uint8_t *copy = malloc(len);
  memcpy(copy, img, len);
  struct { uint32_t kernel_size, ramdisk_size; } sizes;
  memcpy(&sizes, copy + 8, 8);
  sizes.kernel_size += 4096;
  memcpy(copy + 8, &sizes, 8);
  printf("guard_after_kernel_size_change=%d\n", boot_a_guard_diff(copy, img));

  memcpy(copy, img, len);
  copy[24] ^= 0x01;
  printf("guard_header_field=%d\n", boot_a_guard_diff(copy, img));

  memcpy(copy, img, len);
  copy[0x100] ^= 0x01;
  printf("guard_body=%d\n", boot_a_guard_diff(copy, img));

  memcpy(copy, img, len);
  copy[0x2c01000] ^= 0x01;
  printf("guard_payload=%d\n", boot_a_guard_diff(copy, img));
  printf("avb_after_payload_flip=%d\n", verify_avb_footer(copy, len, err, sizeof err));

  memcpy(copy, img, len);
  copy[len - 64] ^= 0x01;
  printf("avb_after_footer_magic_flip=%d\n", verify_avb_footer(copy, len, err, sizeof err));

  memcpy(copy, img, len);
  copy[0] = 'X';
  printf("header_after_magic_flip=%d\n", verify_android_boot_header(copy, len, err, sizeof err));

  free(copy);
  free(img);
  return 0;
}
"""


@unittest.skipUnless(CLANG and sys.platform == "darwin", "clang + macOS host required")
class BootFlashHarnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_bootflash_"))
        ident = tid.generate_random_identity()
        adt = _make_adt(ident, "XiaoxinPad-Pro-GT13-macOS 3.0.0 (000000000000)", SYSTEM_UUID)
        parts = _synth_parts(adt, seed=b"DBRDISK1" + b"\x00" * 24, trust=b"TRUST")
        cls.image = boot_parts.assemble_boot_a(parts, tbp.synth_stock_boot(), key_pem=KEY)
        img_path = cls.tmp / "boot_a.img"
        img_path.write_bytes(cls.image)
        src = cls.tmp / "harness.c"
        src.write_text(HARNESS_C, encoding="utf-8")
        exe = cls.tmp / "harness"
        subprocess.run([CLANG, "-std=c11", "-O1", f"-I{REPO / 'drivers' / 'soc' / 'ufs'}",
                        str(src), "-o", str(exe)], check=True)
        proc = subprocess.run([str(exe), str(img_path)], capture_output=True, text=True, check=True)
        cls.out = dict(line.split("=", 1) for line in proc.stdout.strip().splitlines())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_sha256_implementation(self):
        self.assertEqual(self.out["sha256"],
                         "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")

    def test_header_and_avb_validation(self):
        self.assertEqual(self.out["header_ok"], "1")
        self.assertEqual(self.out["avb_ok"], "1")
        self.assertEqual(self.out["avb_after_payload_flip"], "0")
        self.assertEqual(self.out["avb_after_footer_magic_flip"], "0")
        self.assertEqual(self.out["header_after_magic_flip"], "0")

    def test_stage0_guard_semantics(self):
        self.assertEqual(self.out["guard_self"], "0")
        self.assertEqual(self.out["guard_after_kernel_size_change"], "0")
        self.assertEqual(self.out["guard_header_field"], "1")
        self.assertEqual(self.out["guard_body"], "1")
        self.assertEqual(self.out["guard_payload"], "0")


if __name__ == "__main__":
    unittest.main()
