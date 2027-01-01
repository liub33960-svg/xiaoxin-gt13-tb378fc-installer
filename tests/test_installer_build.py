# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for installer-build/ (boot v4 + TB378FC initramfs + AVB seal)."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
BUILD_DIR = V2 / "installer-build"
sys.path.insert(0, str(BUILD_DIR))
sys.path.insert(0, str(V2 / "src" / "installer"))

import boot_v4  # noqa: E402
import build_installer as bi  # noqa: E402
from foxshuo import boot_pack  # noqa: E402

TARGET = V2 / "resources" / "keys" / "avb_testkey_rsa4096.pem"
STOCK_BOOT = V2.parent / "stage0_boot" / "boot_a_278.img"


def make_kernel(size: int = 8192, seed: int = 0x11) -> bytes:
    img = bytearray((seed + i * 7) & 0xFF for i in range(size))
    img[0x38:0x3C] = boot_v4.ARM64_MAGIC
    return bytes(img)


def make_dtb(size: int = 512) -> bytes:
    data = bytes((i * 3) & 0xFF for i in range(size))
    return b"\xd0\x0d\xfe\xed" + data[4:]


def make_sysroot(root: Path, *, missing: tuple[str, ...] = ()) -> Path:
    files = {
        "usr/bin/busybox": b"\x7fELF busybox",
        "usr/bin/python3.12": b"\x7fELF python",
        "usr/sbin/e2fsck": b"\x7fELF e2fsck",
        "usr/sbin/resize2fs": b"\x7fELF resize2fs",
        "usr/sbin/debugfs": b"\x7fELF debugfs",
        "usr/sbin/resize.f2fs": b"\x7fELF resize.f2fs",
        "usr/lib/python3.12/os.py": b"# os\n",
        "usr/lib/python3.12/json/__init__.py": b"# json\n",
        "usr/lib/python3.12/test/test_os.py": b"# dropped\n",
        "usr/lib/python3.12/unittest/__init__.py": b"# dropped\n",
        "usr/lib/python3/dist-packages/README": b"dist\n",
        "lib/aarch64-linux-gnu/libc.so.6": b"\x7fELF libc",
        "lib/aarch64-linux-gnu/ld-linux-aarch64.so.1": b"\x7fELF ld",
        "usr/lib/aarch64-linux-gnu/libssl.so.3": b"\x7fELF ssl",
    }
    for rel, data in files.items():
        if any(rel.endswith(m) for m in missing):
            continue
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        if rel.startswith(("usr/bin/", "usr/sbin/", "lib/aarch64-linux-gnu/ld-linux")):
            p.chmod(0o755)
    return root


def parse_newc(data: bytes) -> list[dict]:
    entries, pos = [], 0
    while True:
        magic = data[pos:pos + 6]
        assert magic == b"070701", magic
        fields = [int(data[pos + 6 + 8 * i:pos + 14 + 8 * i], 16) for i in range(13)]
        ino, mode, _uid, _gid, _nlink, _mtime, size, _maj, _min, _rmaj, _rmin, namesize, _chk = fields
        pos += 110
        name = data[pos:pos + namesize - 1].decode("utf-8")
        pos = (pos + namesize + 3) & ~3
        body = data[pos:pos + size]
        pos = (pos + size + 3) & ~3
        entries.append(dict(name=name, mode=mode, size=size, data=body, ino=ino))
        if name == "TRAILER!!!":
            return entries


class BootV4Tests(unittest.TestCase):
    def test_roundtrip(self):
        kernel, ramdisk = make_kernel(9000), b"\x1f\x8b" + b"R" * 100
        sig = b"AVB0" + b"\x00" * 200
        img = boot_v4.build_boot_v4(kernel, ramdisk, cmdline="rdinit=/init console=tty0", boot_signature=sig)
        self.assertEqual(img[:8], b"ANDROID!")
        self.assertEqual(len(img) % 4096, 0)
        parsed = boot_v4.parse_boot_v4(img)
        self.assertEqual(parsed["header_version"], 4)
        self.assertEqual(parsed["kernel_size"], 9000)
        self.assertEqual(parsed["ramdisk_size"], len(ramdisk))
        self.assertEqual(parsed["cmdline"], "rdinit=/init console=tty0")
        self.assertEqual(parsed["signature_size"], boot_v4.SIGNATURE_SIZE)
        self.assertEqual(parsed["kernel"], kernel)
        self.assertEqual(parsed["ramdisk"], ramdisk)
        self.assertEqual(parsed["boot_signature"][:204], sig)
        # kernel starts at page 1; ramdisk page-aligned after kernel; signature after ramdisk
        self.assertEqual(parsed["payload_end"], 4096 + 12288 + 4096 + boot_v4.SIGNATURE_SIZE)

    def test_limits(self):
        with self.assertRaises(boot_v4.BootV4Error):
            boot_v4.build_boot_v4(b"", b"")
        with self.assertRaises(boot_v4.BootV4Error):
            boot_v4.build_boot_v4(make_kernel(), b"", cmdline="x" * 1600)
        with self.assertRaises(boot_v4.BootV4Error):
            boot_v4.build_boot_v4(make_kernel(), b"", boot_signature=b"\x00" * 20000)
        with self.assertRaises(boot_v4.BootV4Error):
            boot_v4.parse_boot_v4(b"NOTABOOT" + b"\x00" * 5000)
        self.assertTrue(boot_v4.is_arm64_image(make_kernel()))
        self.assertFalse(boot_v4.is_arm64_image(b"ANDROID!" + b"\x00" * 100))

    @unittest.skipUnless(STOCK_BOOT.is_file(), "local stock boot_a_278.img not present")
    def test_parses_stock_boot_a_278(self):
        parsed = boot_v4.parse_boot_v4(STOCK_BOOT.read_bytes())
        self.assertEqual(parsed["kernel_size"], 36456960)
        self.assertEqual(parsed["ramdisk_size"], 0)
        self.assertEqual(parsed["signature_size"], 16384)
        self.assertEqual(parsed["header_size"], 1584)
        self.assertTrue(boot_v4.is_arm64_image(parsed["kernel"]))
        # the stock boot signature is a valid signed vbmeta over the header+kernel prefix
        # (signed by Lenovo's key, so verify it against its own embedded public key)
        r = boot_pack.avb_verify_vbmeta(parsed["boot_signature"])
        self.assertTrue(r["ok"], r["problems"])
        self.assertEqual(r["header"]["algorithm"], boot_pack.AVB_ALGORITHM_SHA256_RSA4096)
        with self.assertRaises(boot_pack.BootPackError):
            boot_pack.load_rsa_private_key(TARGET.read_text(encoding="utf-8").replace("MII", "XXX", 1))


class ResolveTests(unittest.TestCase):
    def test_missing_kernel_message(self):
        with self.assertRaises(bi.BuildError) as ctx:
            bi.resolve_kernel(None, None, environ={})
        msg = str(ctx.exception)
        for needle in ("--kernel", "TB378FC_KERNEL", "--stock-boot-a", "--dtb"):
            self.assertIn(needle, msg)

    def test_kernel_gzip_and_validation(self):
        raw = make_kernel(4096)
        with tempfile.TemporaryDirectory() as td:
            plain = Path(td) / "Image"
            plain.write_bytes(raw)
            self.assertEqual(bi.resolve_kernel(str(plain), environ={})[0], raw)
            gz = Path(td) / "Image.gz"
            gz.write_bytes(gzip.compress(raw))
            core, origin = bi.resolve_kernel(None, None, environ={"TB378FC_KERNEL": str(gz)})
            self.assertEqual(core, raw)
            self.assertIn("gunzipped", origin)
            bootimg = Path(td) / "boot.img"
            bootimg.write_bytes(boot_v4.build_boot_v4(raw))
            with self.assertRaises(bi.BuildError) as ctx:
                bi.resolve_kernel(str(bootimg), environ={})
            self.assertIn("--stock-boot-a", str(ctx.exception))
            bad = Path(td) / "bad.bin"
            bad.write_bytes(b"\x00" * 4096)
            with self.assertRaises(bi.BuildError):
                bi.resolve_kernel(str(bad), environ={})
            with self.assertRaises(bi.BuildError):
                bi.resolve_kernel(str(Path(td) / "nope"), environ={})

    def test_dtb_resolution(self):
        with self.assertRaises(bi.BuildError) as ctx:
            bi.resolve_dtb(None, environ={})
        self.assertIn("--dtb", str(ctx.exception))
        self.assertIn("TB378FC_DTB", str(ctx.exception))
        self.assertEqual(bi.resolve_dtb(None, allow_no_dtb=True, environ={}), (None, "none (--allow-no-dtb)"))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "zhiyu.dtb"
            p.write_bytes(make_dtb())
            blob, _ = bi.resolve_dtb(str(p), environ={})
            self.assertTrue(blob.startswith(b"\xd0\x0d\xfe\xed"))
            bad = Path(td) / "bad.dtb"
            bad.write_bytes(b"nope")
            with self.assertRaises(bi.BuildError):
                bi.resolve_dtb(str(bad), environ={})


class StageRootfsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_build_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_layout(self):
        sysroot = make_sysroot(self.tmp / "sysroot")
        root = self.tmp / "root"
        sums = self.tmp / "PREBUILT-SHA256SUMS"
        sums.write_text("aa  installer.img\n")
        manifest = bi.stage_rootfs(sysroot, root, foxshuo_src=V2 / "src" / "installer",
                                   init_file=BUILD_DIR / "init", prebuilt_sums=sums,
                                   release=dict(version="9.9.9-test", kernel_source="hybrid"))
        self.assertIn("resize.f2fs", " ".join(manifest["tools"]))
        self.assertEqual((root / "bin/sh").readlink().as_posix(), "busybox")
        self.assertEqual((root / "usr/bin/python3").readlink().as_posix(), "python3.12")
        self.assertTrue((root / "usr/bin/python3.12").is_file())
        self.assertEqual((root / "init").stat().st_mode & 0o777, 0o755)
        self.assertTrue((root / "opt/foxshuo/src/foxshuo/__init__.py").is_file())
        self.assertTrue((root / "opt/foxshuo/src/foxshuo/agent.py").is_file())
        self.assertEqual((root / "opt/foxshuo/prebuilt.sha256").read_bytes(), b"aa  installer.img\n")
        self.assertTrue((root / "usr/lib/python3.12/os.py").is_file())
        self.assertFalse((root / "usr/lib/python3.12/test").exists(), "stdlib test/ must be dropped")
        self.assertFalse((root / "usr/lib/python3.12/unittest").exists(), "unittest must be dropped")
        self.assertEqual((root / "lib/aarch64-linux-gnu/ld-linux-aarch64.so.1").stat().st_mode & 0o777, 0o755)
        self.assertEqual((root / "lib/ld-linux-aarch64.so.1").resolve(),
                         (root / "lib/aarch64-linux-gnu/ld-linux-aarch64.so.1").resolve())
        self.assertTrue((root / "lib/aarch64-linux-gnu/libssl.so.3").is_file())
        self.assertTrue((root / "bin/resize.f2fs").is_symlink())
        meta = json.loads((root / "opt/foxshuo/release.json").read_text())
        self.assertEqual(meta["version"], "9.9.9-test")
        self.assertEqual(meta["prebuilt_sums_sha256"], hashlib.sha256(b"aa  installer.img\n").hexdigest())
        for d in root.rglob("__pycache__"):
            self.fail(f"__pycache__ leaked into the rootfs: {d}")

    def test_missing_tools_are_named(self):
        sysroot = make_sysroot(self.tmp / "sysroot", missing=("resize.f2fs", "debugfs"))
        with self.assertRaises(bi.BuildError) as ctx:
            bi.stage_rootfs(sysroot, self.tmp / "root", foxshuo_src=V2 / "src" / "installer",
                            init_file=BUILD_DIR / "init")
        msg = str(ctx.exception)
        self.assertIn("resize.f2fs", msg)
        self.assertIn("debugfs", msg)
        self.assertIn("f2fs-tools", msg)
        self.assertIn("e2fsprogs", msg)

    def test_missing_stdlib(self):
        sysroot = make_sysroot(self.tmp / "sysroot")
        shutil.rmtree(sysroot / "usr/lib/python3.12")
        with self.assertRaises(bi.BuildError) as ctx:
            bi.stage_rootfs(sysroot, self.tmp / "root", foxshuo_src=V2 / "src" / "installer",
                            init_file=BUILD_DIR / "init")
        self.assertIn("python3.12", str(ctx.exception))

    def test_newc_archive_is_deterministic_and_ordered(self):
        sysroot = make_sysroot(self.tmp / "sysroot")
        root = self.tmp / "root"
        bi.stage_rootfs(sysroot, root, foxshuo_src=V2 / "src" / "installer", init_file=BUILD_DIR / "init")
        a, b = self.tmp / "a.cpio", self.tmp / "b.cpio"
        bi.newc(root, a)
        bi.newc(root, b)
        self.assertEqual(a.read_bytes(), b.read_bytes())
        entries = parse_newc(a.read_bytes())
        self.assertEqual(entries[-1]["name"], "TRAILER!!!")
        names = [e["name"] for e in entries[:-1]]
        self.assertEqual(names, sorted(names))
        by_name = {e["name"]: e for e in entries[:-1]}
        self.assertEqual(by_name["init"]["mode"] & 0o777, 0o755)
        self.assertEqual(by_name["bin/busybox"]["mode"] & 0o170000, 0o100000)
        self.assertEqual(by_name["bin/sh"]["mode"] & 0o170000, 0o120000)
        self.assertEqual(by_name["bin/sh"]["data"], b"busybox")


class EndToEndBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_build_e2e_"))
        cls.sysroot = make_sysroot(cls.tmp / "sysroot")
        cls.kernel = make_kernel(20000)
        cls.kernel_path = cls.tmp / "Image"
        cls.kernel_path.write_bytes(cls.kernel)
        cls.dtb = make_dtb(1024)
        cls.dtb_path = cls.tmp / "tb378fc.dtb"
        cls.dtb_path.write_bytes(cls.dtb)
        cls.sums = cls.tmp / "PREBUILT-SHA256SUMS"
        cls.sums.write_text("0123abcd  zhiyu-prebuilt-kernel.tar.zst\n4567ef01  installer.img\n")
        cls.out = cls.tmp / "out"
        cls.args = bi.make_parser().parse_args([
            "--sysroot", str(cls.sysroot), "--kernel", str(cls.kernel_path), "--dtb", str(cls.dtb_path),
            "--prebuilt-sums", str(cls.sums), "--out", str(cls.out), "--version", "9.9.9-e2e",
            "--boot-bytes", str(16 * 1024 * 1024), "--kernel-source", "mainline",
        ])
        cls.summary = bi.build_installer(cls.args)
        cls.image = (cls.out / "installer.img").read_bytes()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_image_is_signed_and_well_formed(self):
        self.assertEqual(len(self.image), 16 * 1024 * 1024)
        self.assertEqual(hashlib.sha256(self.image).hexdigest(), self.summary["image_sha256"])
        avb = boot_pack.avb_verify(self.image, TARGET.read_text())
        self.assertTrue(avb["ok"], avb["problems"])
        hd = [d for d in avb["info"]["descriptors"] if d["tag"] == "hash"][0]
        self.assertEqual(hd["partition_name"], "boot")
        parsed = boot_v4.parse_boot_v4(self.image)
        self.assertEqual(parsed["cmdline"], bi.DEFAULT_CMDLINE)
        self.assertIn("rdinit=/init", parsed["cmdline"])
        self.assertEqual(parsed["kernel_size"], len(self.kernel) + (-len(self.kernel) % 8) + len(self.dtb))
        self.assertEqual(parsed["dtb_offset"] if "dtb_offset" in parsed else self.summary["dtb_offset"],
                         len(self.kernel) + (-len(self.kernel) % 8))
        self.assertTrue(parsed["kernel"].startswith(self.kernel))
        self.assertTrue(parsed["kernel"].endswith(self.dtb))
        self.assertTrue(parsed["ramdisk"].startswith(b"\x1f\x8b"))
        sig = boot_pack.avb_verify_vbmeta(parsed["boot_signature"], TARGET.read_text())
        self.assertTrue(sig["ok"], sig["problems"])

    def test_initramfs_contents_and_embedded_sums(self):
        parsed = boot_v4.parse_boot_v4(self.image)
        raw = gzip.decompress(parsed["ramdisk"])
        self.assertIn(self.sums.read_text().encode(), raw)
        entries = parse_newc(raw)
        names = {e["name"] for e in entries}
        for needle in ("init", "bin/busybox", "usr/bin/python3.12", "usr/sbin/e2fsck", "usr/sbin/resize2fs",
                       "usr/sbin/debugfs", "usr/sbin/resize.f2fs", "opt/foxshuo/src/foxshuo/__init__.py",
                       "opt/foxshuo/src/foxshuo/agent.py", "opt/foxshuo/src/foxshuo/device_probe.py",
                       "opt/foxshuo/prebuilt.sha256", "opt/foxshuo/release.json"):
            self.assertIn(needle, names)
        self.assertEqual(self.summary["embedded_sums_sha256"], hashlib.sha256(self.sums.read_bytes()).hexdigest())

    def test_build_json(self):
        meta = json.loads((self.out / "build.json").read_text())
        self.assertEqual(meta["version"], "9.9.9-e2e")
        self.assertEqual(meta["kernel_source"], "mainline")
        self.assertEqual(meta["kernel_sha256"], hashlib.sha256(self.kernel).hexdigest())
        self.assertEqual(meta["dtb_sha256"], hashlib.sha256(self.dtb).hexdigest())
        self.assertEqual(meta["dtb_mode"], "embed")
        self.assertEqual(meta["image_bytes"], 16 * 1024 * 1024)
        self.assertEqual(meta["limit_bytes"], 96 * 1024 * 1024)

    def test_rebuild_is_byte_identical(self):
        out2 = self.tmp / "out2"
        args = bi.make_parser().parse_args([
            "--sysroot", str(self.sysroot), "--kernel", str(self.kernel_path), "--dtb", str(self.dtb_path),
            "--prebuilt-sums", str(self.sums), "--out", str(out2), "--version", "9.9.9-e2e",
            "--boot-bytes", str(16 * 1024 * 1024), "--kernel-source", "mainline",
        ])
        summary2 = bi.build_installer(args)
        self.assertEqual(summary2["image_sha256"], self.summary["image_sha256"])

    def test_cli_exit_codes(self):
        env = dict(__import__("os").environ, PYTHONDONTWRITEBYTECODE="1")
        # missing kernel -> exit 2 with clear message on stderr
        proc = subprocess.run([sys.executable, str(BUILD_DIR / "build_installer.py"), "--sysroot",
                               str(self.sysroot), "--out", str(self.tmp / "o3")],
                              capture_output=True, text=True, env={k: v for k, v in env.items()
                                                                  if k not in ("TB378FC_KERNEL", "TB378FC_DTB")})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("no kernel image given", proc.stderr)
        # full build via env vars
        env["TB378FC_KERNEL"] = str(self.kernel_path)
        env["TB378FC_DTB"] = str(self.dtb_path)
        proc = subprocess.run([sys.executable, str(BUILD_DIR / "build_installer.py"), "--sysroot",
                               str(self.sysroot), "--out", str(self.tmp / "o4"),
                               "--boot-bytes", str(12 * 1024 * 1024)],
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("wrote", proc.stdout)

    def test_dtb_none_and_allow_no_dtb(self):
        out = self.tmp / "o5"
        args = bi.make_parser().parse_args([
            "--sysroot", str(self.sysroot), "--kernel", str(self.kernel_path), "--dtb", str(self.dtb_path),
            "--dtb-mode", "none", "--out", str(out), "--boot-bytes", str(12 * 1024 * 1024)])
        s = bi.build_installer(args)
        parsed = boot_v4.parse_boot_v4((out / "installer.img").read_bytes())
        self.assertEqual(parsed["kernel_size"], len(self.kernel))
        self.assertEqual(s["dtb_mode"], "none")
        args = bi.make_parser().parse_args([
            "--sysroot", str(self.sysroot), "--kernel", str(self.kernel_path), "--allow-no-dtb",
            "--out", str(self.tmp / "o6"), "--boot-bytes", str(12 * 1024 * 1024)])
        s = bi.build_installer(args)
        self.assertEqual(s["dtb_bytes"], 0)

    def test_stock_boot_a_kernel_route(self):
        stock = self.tmp / "fake_stock_boot.img"
        stock.write_bytes(boot_v4.build_boot_v4(self.kernel, b""))
        out = self.tmp / "o7"
        args = bi.make_parser().parse_args([
            "--sysroot", str(self.sysroot), "--stock-boot-a", str(stock), "--dtb", str(self.dtb_path),
            "--out", str(out), "--boot-bytes", str(12 * 1024 * 1024), "--kernel-source", "hybrid"])
        s = bi.build_installer(args)
        self.assertEqual(s["kernel_sha256"], hashlib.sha256(self.kernel).hexdigest())
        self.assertIn("stock boot v4 kernel", s["kernel_origin"])

    def test_oversize_boot_partition_is_refused(self):
        args = bi.make_parser().parse_args([
            "--sysroot", str(self.sysroot), "--kernel", str(self.kernel_path), "--dtb", str(self.dtb_path),
            "--out", str(self.tmp / "o8"), "--boot-bytes", str(4096 * 8)])
        with self.assertRaises(bi.BuildError) as ctx:
            bi.build_installer(args)
        msg = str(ctx.exception)
        self.assertIn("does not fit", msg)
        self.assertIn("boot signature", msg)
        self.assertIn("ramdisk", msg)
        args = bi.make_parser().parse_args([
            "--sysroot", str(self.sysroot), "--kernel", str(self.kernel_path), "--dtb", str(self.dtb_path),
            "--out", str(self.tmp / "o9"), "--boot-bytes", str(bi.HARD_LIMIT + 4096)])
        with self.assertRaises(bi.BuildError) as ctx:
            bi.build_installer(args)
        self.assertIn("96 MiB", str(ctx.exception))

    def test_verify_detects_tampering(self):
        bad = bytearray(self.image)
        bad[4096 + 100] ^= 0x01
        with self.assertRaises(bi.BuildError) as ctx:
            bi.verify_installer(bytes(bad), key_pem=TARGET.read_text(), expect_sums=self.sums.read_bytes(),
                                limit=bi.HARD_LIMIT)
        self.assertIn("AVB footer", str(ctx.exception))
        with self.assertRaises(bi.BuildError) as ctx:
            bi.verify_installer(self.image, key_pem=TARGET.read_text(),
                                expect_sums=b"deadbeef  other.img\n", limit=bi.HARD_LIMIT)
        self.assertIn("PREBUILT-SHA256SUMS", str(ctx.exception))


class InitScriptTests(unittest.TestCase):
    def setUp(self):
        self.text = (BUILD_DIR / "init").read_text(encoding="utf-8")

    def test_contract(self):
        for needle in ("/dev/ttyGS0", "configfs", "usb_gadget", "acm.usb0", "idVendor", "idProduct",
                       "device-probe", "--env-file /run/board.env", "agent-serve", "--product TB378FC",
                       "PYTHONPATH=/opt/foxshuo/src", "PYTHONDONTWRITEBYTECODE=1", "insmod", "mount -t proc",
                       "stty raw -echo <&3"):
            self.assertIn(needle, self.text, needle)
        # raw mode fallback runs BEFORE the agent inherits the tty as stdin/stdout
        self.assertLess(self.text.index("stty raw -echo <&3"), self.text.index('exec "$@" <&3 >&3 2> "$KMSG"'))
        # agent-serve also enforces raw mode itself when its stdio is a tty
        cli_text = (V2 / "src" / "installer" / "foxshuo" / "cli.py").read_text(encoding="utf-8")
        self.assertIn("with raw_tty(0, 1):", cli_text)
        # stderr must never share the wire with stdout
        self.assertIn('exec "$@" <&3 >&3 2> "$KMSG"', self.text)
        self.assertNotIn("2>&1", self.text)
        # the init script never writes to a partition or flashes anything
        lowered = self.text.lower()
        self.assertNotIn("fastboot", lowered)
        self.assertNotIn("dd if=", lowered)
        self.assertNotIn("mkfs", lowered)
        self.assertTrue(self.text.startswith("#!/bin/sh"))

    def test_shell_syntax_and_mode(self):
        sh = shutil.which("sh")
        if sh:
            proc = subprocess.run([sh, "-n", str(BUILD_DIR / "init")], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((BUILD_DIR / "init").stat().st_mode & 0o111, "init must be executable")


if __name__ == "__main__":
    unittest.main()
