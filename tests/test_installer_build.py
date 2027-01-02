# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for installer-build/ (Android boot v2 + TB378FC DTB extraction + initramfs + AVB seal)."""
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

import boot_v2  # noqa: E402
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


def make_fdt(props: dict, root_name: str = "") -> bytes:
    """Build a minimal valid flattened device tree with the given root properties."""
    import struct as _s
    sb = bytearray()
    sb += _s.pack(">I", 1)  # FDT_BEGIN_NODE
    sb += root_name.encode() + b"\x00"
    while len(sb) % 4:
        sb += b"\x00"
    strings = bytearray()
    for name, value in props.items():
        off = len(strings)
        strings += name.encode() + b"\x00"
        sb += _s.pack(">III", 3, len(value), off)
        sb += value
        while len(sb) % 4:
            sb += b"\x00"
    sb += _s.pack(">I", 2)  # FDT_END_NODE
    sb += _s.pack(">I", 9)  # FDT_END
    rsv = b"\x00" * 16
    off_struct = 40 + len(rsv)
    off_strings = off_struct + len(sb)
    total = off_strings + len(strings)
    hdr = _s.pack(">10I", 0xD00DFEED, total, off_struct, off_strings, 40, 17, 16, 0,
                  len(strings), len(sb))
    return hdr + rsv + bytes(sb) + bytes(strings)


def make_fdt_with_msm(soc_pairs, *, model: str = "Test SoC", compatible: str = "qcom,test") -> bytes:
    import struct as _s
    return make_fdt({
        "compatible": compatible.encode() + b"\x00",
        "model": model.encode() + b"\x00",
        "qcom,msm-id": b"".join(_s.pack(">II", a, b) for a, b in soc_pairs),
    })


def make_vendor_boot(dtbs, *, header_version: int = 4, page: int = 4096,
                     cmdline: bytes = b"test-vendor-cmdline", vendor_ramdisk: bytes = b"V" * 128,
                     dtb_addr: int = 0x1F00000) -> bytes:
    """Synthetic vendor_boot v3/v4 image whose dtb section carries the concatenated DTBs."""
    import struct as _s
    region = b"".join(dtbs)
    hsize = 2112 if header_version == 3 else 2128
    hdr = bytearray(page)
    _s.pack_into("<8s5I", hdr, 0, b"VNDRBOOT", header_version, page, 0x8000, 0x1000000, len(vendor_ramdisk))
    hdr[28:28 + len(cmdline)] = cmdline
    _s.pack_into("<I", hdr, 2076, 0x100)
    hdr[2080:2080 + 5] = b"zhiyu"
    _s.pack_into("<IIQ", hdr, 2096, hsize, len(region), dtb_addr)
    if header_version == 4:
        _s.pack_into("<IIII", hdr, 2112, 0, 0, 0, 0)

    def pad(b):
        return b + b"\x00" * (-len(b) % page)
    return bytes(hdr) + pad(vendor_ramdisk) + pad(region)


class BootV2Tests(unittest.TestCase):
    def test_roundtrip_and_independent_dtb_section(self):
        kernel, ramdisk, dtb = make_kernel(9000), b"\x1f\x8b" + b"R" * 100, make_dtb(1024)
        cmd = "rdinit=/init foxshuo.installer=1 console=ttynull"
        img = boot_v2.build_boot_v2(kernel, ramdisk, dtb, cmdline=cmd)
        self.assertEqual(img[:8], b"ANDROID!")
        self.assertEqual(len(img) % 4096, 0)
        parsed = boot_v2.parse_boot_v2(img, verify_id=True)
        self.assertEqual(parsed["header_version"], 2)
        self.assertEqual(parsed["header_size"], 1660)
        self.assertEqual(parsed["page_size"], 4096)
        self.assertEqual(parsed["cmdline"], cmd)
        self.assertEqual(parsed["kernel_size"], len(kernel))
        self.assertEqual(parsed["ramdisk_size"], len(ramdisk))
        self.assertEqual(parsed["dtb_size"], len(dtb))
        self.assertEqual(parsed["kernel"], kernel, "DTB must NOT be appended to the kernel (v4 style)")
        self.assertEqual(parsed["ramdisk"], ramdisk)
        self.assertEqual(parsed["dtb"], dtb)
        self.assertEqual(parsed["kernel_off"], 4096)
        self.assertEqual(parsed["ramdisk_off"], 4096 + 12288)
        self.assertEqual(parsed["dtb_off"], 4096 + 12288 + 4096)
        self.assertEqual(parsed["payload_end"], 4096 + 12288 + 4096 + len(dtb))
        self.assertEqual(len(img), 4096 + 12288 + 4096 + 4096, "sections are page padded")
        self.assertEqual(parsed["dtb_addr"], boot_v2.DEFAULT_ADDRESSES[3])
        self.assertTrue(parsed["id_ok"])
        # the header id is the SHA-1 over kernel + ramdisk + dtb (each length-prefixed)
        digest = hashlib.sha1()
        for part in (kernel, ramdisk, b"", b"", dtb):
            digest.update(part)
            digest.update(len(part).to_bytes(4, "little"))
        self.assertEqual(parsed["id"], digest.digest())
        # different DTB changes the layout and the id
        other = boot_v2.build_boot_v2(kernel, ramdisk, make_dtb(2048), cmdline=cmd)
        self.assertNotEqual(other[576:596], parsed["id"])

    def test_limits_and_rejections(self):
        with self.assertRaises(boot_v2.BootV2Error):
            boot_v2.build_boot_v2(b"", b"r", b"d")
        with self.assertRaises(boot_v2.BootV2Error):
            boot_v2.build_boot_v2(make_kernel(), b"", b"d")
        with self.assertRaises(boot_v2.BootV2Error):
            boot_v2.build_boot_v2(make_kernel(), b"r", b"d", cmdline="x" * 512)
        with self.assertRaises(boot_v2.BootV2Error):
            boot_v2.build_boot_v2(make_kernel(), b"r", b"d", cmdline=b"a\x00b")
        self.assertTrue(boot_v2.is_arm64_image(make_kernel()))
        self.assertFalse(boot_v2.is_arm64_image(b"ANDROID!" + b"\x00" * 100))
        with self.assertRaises(boot_v2.BootV2Error):
            boot_v2.parse_boot_v2(b"NOTABOOT" + b"\x00" * 5000)
        # a boot v4 image is explicitly rejected (the reason ABL ignored our ramdisk)
        with self.assertRaises(boot_v2.BootV2Error) as ctx:
            boot_v2.parse_boot_v2(boot_v4.build_boot_v4(make_kernel(), b"ramdisk"))
        self.assertIn("need 2", str(ctx.exception))
        # secret option: verify_id=True rejects a tampered dtb section
        img = bytearray(boot_v2.build_boot_v2(make_kernel(), b"r" * 64, make_dtb(512), cmdline="a"))
        where = boot_v2.parse_boot_v2(bytes(img))["dtb_off"]
        img[where + 8] ^= 0x01
        with self.assertRaises(boot_v2.BootV2Error) as ctx:
            boot_v2.parse_boot_v2(bytes(img), verify_id=True)
        self.assertIn("SHA-1", str(ctx.exception))

    def test_list_socs_rewrites_root_msm_id(self):
        base = make_fdt_with_msm([(639, 65536)], model="Qualcomm Technologies, Inc. SunP SoC",
                                 compatible="qcom,sunp")
        self.assertEqual(boot_v2.dtb_msm_id(base), [(639, 65536)])
        self.assertEqual(boot_v2.dtb_model(base), "Qualcomm Technologies, Inc. SunP SoC")
        out = boot_v2.list_socs(base)
        self.assertEqual(boot_v2.dtb_msm_id(out), list(boot_v2.TB378FC_SOCS))
        self.assertEqual(boot_v2.dtb_model(out), "Qualcomm Technologies, Inc. SunP SoC")
        self.assertEqual(boot_v2.dtb_compatible(out), ["qcom,sunp"])
        self.assertEqual(len(out), len(base) + (len(boot_v2.TB378FC_SOCS) - 1) * 8)
        with self.assertRaises(boot_v2.BootV2Error):
            boot_v2.list_socs(make_fdt({"model": b"no msm id\x00"}))

    def test_vendor_boot_dtb_extraction(self):
        sun = make_fdt_with_msm([(618, 65536)], model="Sun SoC", compatible="qcom,sun")
        sunp = make_fdt_with_msm([(639, 65536)], model="SunP SoC", compatible="qcom,sunp")
        sunp_alt = make_fdt_with_msm([(16777855, 65536)], model="SunP Alt", compatible="qcom,sunp")
        for version in (3, 4):
            vb = make_vendor_boot([sun, sunp, sunp_alt], header_version=version)
            parsed = boot_v2.parse_vendor_boot(vb)
            self.assertEqual(parsed["header_version"], version)
            self.assertEqual(parsed["name"], "zhiyu")
            self.assertEqual(parsed["cmdline"], "test-vendor-cmdline")
            dtb, info = boot_v2.extract_dtb_from_vendor_boot(vb)
            self.assertEqual(dtb[:4], b"\xd0\x0d\xfe\xed")
            self.assertEqual(info["selected_index"], 1)
            self.assertEqual(info["selected_model"], "SunP SoC")
            self.assertEqual(info["selected_msm_id"], [[639, 65536]])
            self.assertEqual(info["dtb_count"], 3)
            self.assertEqual(boot_v2.dtb_msm_id(dtb), list(boot_v2.TB378FC_SOCS))
            self.assertEqual(boot_v2.dtb_model(dtb), "SunP SoC")

    def test_vendor_boot_extraction_errors(self):
        vb = make_vendor_boot([make_fdt_with_msm([(618, 65536)], model="Sun SoC")])
        with self.assertRaises(boot_v2.BootV2Error) as ctx:
            boot_v2.extract_dtb_from_vendor_boot(vb)
        self.assertIn("no device tree", str(ctx.exception))
        with self.assertRaises(boot_v2.BootV2Error):
            boot_v2.extract_dtb_from_vendor_boot(b"NOTVENDOR" + b"\x00" * 5000)
        with self.assertRaises(boot_v2.BootV2Error):
            boot_v2.parse_vendor_boot(b"VNDRBOOT" + b"\x00" * 5000)

    @unittest.skipUnless((V2.parents[1] / "原厂备份" / "vendor_boot_b.img").is_file(),
                         "local stock vendor_boot_b.img not present")
    def test_real_vendor_boot_b_extracts_tb378fc_sunp_dtb(self):
        data = (V2.parents[1] / "原厂备份" / "vendor_boot_b.img").read_bytes()
        vb = boot_v2.parse_vendor_boot(data)
        self.assertEqual(vb["header_version"], 4)
        self.assertEqual(vb["page_size"], 4096)
        self.assertGreater(vb["dtb_size"], 1_000_000)
        dtb, info = boot_v2.extract_dtb_from_vendor_boot(data)
        self.assertEqual(info["selected_model"], "Qualcomm Technologies, Inc. SunP SoC")
        self.assertEqual(info["selected_compatible"], ["qcom,sunp"])
        self.assertEqual(info["selected_msm_id"], [[639, 65536]])
        self.assertGreaterEqual(info["dtb_count"], 10)
        self.assertEqual(boot_v2.dtb_msm_id(dtb), list(boot_v2.TB378FC_SOCS))
        self.assertEqual(boot_v2.dtb_model(dtb), "Qualcomm Technologies, Inc. SunP SoC")
        self.assertGreater(len(dtb), 400_000)

    def test_extract_dtb_cli(self):
        vb = make_vendor_boot([make_fdt_with_msm([(618, 65536)], model="Sun SoC"),
                               make_fdt_with_msm([(639, 65536)], model="SunP SoC")])
        with tempfile.TemporaryDirectory() as td:
            vb_path = Path(td) / "vendor_boot.img"
            vb_path.write_bytes(vb)
            out_dtb = Path(td) / "out" / "tb378fc.dtb"
            proc = subprocess.run([sys.executable, str(BUILD_DIR / "build_installer.py"),
                                   "--extract-dtb-from-vendor-boot", str(vb_path),
                                   "--dtb-out", str(out_dtb)],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(out_dtb.is_file())
            blob = out_dtb.read_bytes()
            self.assertEqual(boot_v2.dtb_msm_id(blob), list(boot_v2.TB378FC_SOCS))
            meta = json.loads((out_dtb.parent / "tb378fc.dtb.json").read_text())
            self.assertEqual(meta["action"], "extract-dtb")
            self.assertEqual(meta["dtb_sha256"], hashlib.sha256(blob).hexdigest())
            self.assertEqual(meta["selected_dtb_index"], 1)
            self.assertIn("wrote tb378fc.dtb", proc.stdout)
            # bad input -> exit 2 with an explicit message, no sysroot required
            bad = Path(td) / "bad.img"
            bad.write_bytes(b"junk")
            proc = subprocess.run([sys.executable, str(BUILD_DIR / "build_installer.py"),
                                   "--extract-dtb-from-vendor-boot", str(bad),
                                   "--dtb-out", str(Path(td) / "x.dtb")],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("cannot extract TB378FC DTB", proc.stderr)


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
        for needle in ("--kernel", "TB378FC_KERNEL", "--stock-boot-a", "--dtb", "TB378FC_DTB",
                       "--vendor-boot", "TB378FC_VENDOR_BOOT", "--extract-dtb-from-vendor-boot"):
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
        msg = str(ctx.exception)
        for needle in ("--dtb", "TB378FC_DTB", "--vendor-boot", "TB378FC_VENDOR_BOOT",
                       "--allow-no-dtb", "--extract-dtb-from-vendor-boot"):
            self.assertIn(needle, msg)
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
            # a vendor_boot image passed as --dtb gets a pointed error
            vb = Path(td) / "vendor_boot.img"
            vb.write_bytes(make_vendor_boot([make_fdt_with_msm([(639, 65536)], model="SunP SoC")]))
            with self.assertRaises(bi.BuildError) as ctx:
                bi.resolve_dtb(str(vb), environ={})
            self.assertIn("--vendor-boot", str(ctx.exception))
            self.assertIn("VNDRBOOT", str(ctx.exception))
            # --vendor-boot extracts + normalizes the SunP DTB
            extracted, origin = bi.resolve_dtb(None, vendor_boot_arg=str(vb), environ={})
            self.assertEqual(boot_v2.dtb_msm_id(extracted), list(boot_v2.TB378FC_SOCS))
            self.assertEqual(boot_v2.dtb_model(extracted), "SunP SoC")
            self.assertIn("--vendor-boot", origin)
            self.assertIn("normalized", origin)
            # env TB378FC_VENDOR_BOOT works too; --dtb/TB378FC_DTB wins over it
            env_extracted, env_origin = bi.resolve_dtb(None, environ={"TB378FC_VENDOR_BOOT": str(vb)})
            self.assertEqual(env_extracted, extracted)
            self.assertIn("TB378FC_VENDOR_BOOT", env_origin)
            direct, direct_origin = bi.resolve_dtb(str(p), vendor_boot_arg=str(vb), environ={})
            self.assertEqual(direct, p.read_bytes())
            self.assertTrue(direct_origin.startswith("--dtb"))
            with self.assertRaises(bi.BuildError) as ctx:
                bi.resolve_dtb(None, vendor_boot_arg=str(Path(td) / "missing.img"), environ={})
            self.assertIn("--vendor-boot file not found", str(ctx.exception))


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
        # standalone Android boot header v2 (NOT v4), independent DTB section
        parsed = boot_v2.parse_boot_v2(self.image, verify_id=True)
        self.assertEqual(parsed["header_version"], 2)
        self.assertEqual(parsed["header_size"], 1660)
        self.assertEqual(parsed["page_size"], 4096)
        self.assertEqual(parsed["cmdline"], bi.DEFAULT_CMDLINE)
        self.assertIn("rdinit=/init", parsed["cmdline"])
        self.assertEqual(parsed["kernel_size"], len(self.kernel))
        self.assertEqual(parsed["kernel"], self.kernel, "kernel must not carry an appended DTB")
        self.assertEqual(parsed["dtb_size"], len(self.dtb))
        self.assertEqual(parsed["dtb"], self.dtb)
        ramdisk_off = 4096 + (len(self.kernel) + 4095) // 4096 * 4096
        self.assertEqual(parsed["ramdisk_off"], ramdisk_off)
        expected_dtb_off = ramdisk_off + (len(parsed["ramdisk"]) + 4095) // 4096 * 4096
        self.assertEqual(parsed["dtb_off"], expected_dtb_off)
        self.assertEqual(self.summary["dtb_offset"], expected_dtb_off)
        self.assertTrue(parsed["ramdisk"].startswith(b"\x1f\x8b"))
        self.assertEqual(self.summary["boot_header"], "android-v2")
        self.assertEqual(self.summary["dtb_section_bytes"], len(self.dtb))
        self.assertEqual(self.summary["payload_bytes"],
                         (parsed["payload_end"] + 4095) // 4096 * 4096)
        # no v4 boot signature any more: AVB vbmeta starts right after the page-padded payload
        # and the AVB footer sits in the last 64 bytes of the boot partition
        self.assertEqual(self.image[self.summary["payload_bytes"]:self.summary["payload_bytes"] + 4], b"AVB0")
        self.assertEqual(self.image[-64:-60], b"AVBf")

    def test_initramfs_contents_and_embedded_sums(self):
        parsed = boot_v2.parse_boot_v2(self.image)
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
        self.assertEqual(meta["boot_header"], "android-v2")
        self.assertEqual(meta["boot_header_size"], 1660)
        self.assertEqual(meta["dtb_section_bytes"], len(self.dtb))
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
        parsed = boot_v2.parse_boot_v2((out / "installer.img").read_bytes())
        self.assertEqual(parsed["kernel_size"], len(self.kernel))
        self.assertEqual(parsed["dtb_size"], 0)
        self.assertEqual(s["dtb_mode"], "none")
        self.assertEqual(s["dtb_section_bytes"], 0)
        self.assertIsNone(s["dtb_offset"])
        args = bi.make_parser().parse_args([
            "--sysroot", str(self.sysroot), "--kernel", str(self.kernel_path), "--allow-no-dtb",
            "--out", str(self.tmp / "o6"), "--boot-bytes", str(12 * 1024 * 1024)])
        s = bi.build_installer(args)
        self.assertEqual(s["dtb_bytes"], 0)
        self.assertEqual(s["dtb_section_bytes"], 0)
        self.assertEqual(boot_v2.parse_boot_v2((self.tmp / "o6" / "installer.img").read_bytes())["dtb_size"], 0)

    def test_vendor_boot_extraction_build(self):
        vb = self.tmp / "vendor_boot_test.img"
        vb.write_bytes(make_vendor_boot([make_fdt_with_msm([(618, 65536)], model="Sun SoC"),
                                         make_fdt_with_msm([(639, 65536)], model="SunP SoC")]))
        out = self.tmp / "o_vb"
        args = bi.make_parser().parse_args([
            "--sysroot", str(self.sysroot), "--kernel", str(self.kernel_path),
            "--vendor-boot", str(vb), "--out", str(out),
            "--boot-bytes", str(12 * 1024 * 1024), "--kernel-source", "mainline"])
        s = bi.build_installer(args)
        parsed = boot_v2.parse_boot_v2((out / "installer.img").read_bytes())
        self.assertEqual(boot_v2.dtb_msm_id(parsed["dtb"]), list(boot_v2.TB378FC_SOCS))
        self.assertEqual(boot_v2.dtb_model(parsed["dtb"]), "SunP SoC")
        self.assertIn("--vendor-boot", s["dtb_origin"])
        self.assertIn("normalized", s["dtb_origin"])
        self.assertEqual(s["dtb_sha256"], hashlib.sha256(parsed["dtb"]).hexdigest())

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
        self.assertIn("ramdisk", msg)
        self.assertIn("dtb section", msg)
        self.assertIn("Android boot v2", msg)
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
        # a boot v4 image is refused by the verifier (boot v2 required)
        v4 = bytearray(self.image)
        v4[40:44] = (4).to_bytes(4, "little")
        v4[1636:1640] = (1584).to_bytes(4, "little")
        with self.assertRaises(bi.BuildError) as ctx:
            bi.verify_installer(bytes(v4), key_pem=TARGET.read_text(), limit=bi.HARD_LIMIT)
        self.assertIn("boot v2", str(ctx.exception))
        # a valid image with a dtb section passes require_dtb=True; a dtb-less image fails it
        parsed = boot_v2.parse_boot_v2(self.image)
        bi.verify_installer(self.image, key_pem=TARGET.read_text(), require_dtb=True,
                            expect_sums=self.sums.read_bytes(), limit=bi.HARD_LIMIT)
        none_out = self.tmp / "o_nodtb_verify"
        args = bi.make_parser().parse_args([
            "--sysroot", str(self.sysroot), "--kernel", str(self.kernel_path), "--allow-no-dtb",
            "--out", str(none_out), "--boot-bytes", str(12 * 1024 * 1024)])
        bi.build_installer(args)
        with self.assertRaises(bi.BuildError) as ctx:
            bi.verify_installer((none_out / "installer.img").read_bytes(), key_pem=TARGET.read_text(),
                                require_dtb=True, limit=bi.HARD_LIMIT)
        self.assertIn("dtb_size is 0", str(ctx.exception))
        # tampering the dtb section is caught by AVB
        bad_dtb = bytearray(self.image)
        bad_dtb[parsed["dtb_off"] + 8] ^= 0x01
        with self.assertRaises(bi.BuildError) as ctx:
            bi.verify_installer(bytes(bad_dtb), key_pem=TARGET.read_text(), limit=bi.HARD_LIMIT)
        self.assertIn("AVB footer", str(ctx.exception))


class InitScriptTests(unittest.TestCase):
    def setUp(self):
        self.text = (BUILD_DIR / "init").read_text(encoding="utf-8")

    def test_contract(self):
        for needle in ("/dev/ttyGS0", "configfs", "usb_gadget", "acm.usb0", "idVendor", "idProduct",
                       "device-probe", "--env-file /run/board.env", "agent-serve", "--product TB378FC",
                       "PYTHONPATH=/opt/foxshuo/src", "PYTHONDONTWRITEBYTECODE=1", "insmod", "mount -t proc",
                       "stty raw -echo <&3",
                       # GKI kernel has CONFIG_DEVTMPFS=n: tmpfs /dev fallback + mknod of nodes, and
                       # ttyGS0 is created from /sys/class/tty/ttyGS0/dev when devtmpfs is absent
                       "mount -t devtmpfs devtmpfs /dev", "mount -t tmpfs -o mode=0755 tmpfs /dev",
                       "mknod", "/sys/class/tty/ttyGS0/dev", "populate_basic_dev",
                       # UDC wait + preference for the RSUS/SoC controller named by vendor_boot bootconfig
                       "wait_udc", "find_udc", "a600000", "/sys/class/udc", "/proc/cmdline"):
            self.assertIn(needle, self.text, needle)
        # multi-pass insmod handles module dependencies without modules.dep ordering
        self.assertIn('while [ -n "$pending" ] && [ "$pass" -le 6 ]', self.text)
        # busybox applets needed by the init script are linked in the rootfs
        self.assertIn("mknod", bi.APPLETS)
        self.assertIn("modprobe", bi.APPLETS)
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
