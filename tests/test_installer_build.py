# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for installer-build/ (Android boot v2 + TB378FC DTB extraction + initramfs + AVB seal)."""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import shutil
import struct
import subprocess
import sys
import tarfile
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


def make_kernel(size: int = 8192, seed: int = 0x11, *, image_size: int | None = None) -> bytes:
    img = bytearray((seed + i * 7) & 0xFF for i in range(size))
    struct.pack_into("<Q", img, 0x8, 0)                       # arm64 Image text_offset
    struct.pack_into("<Q", img, 0x10, size if image_size is None else image_size)  # image_size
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

    def test_load_addresses_do_not_overlap_and_defaults_are_safe(self):
        ka, ra, tags, da = boot_v2.DEFAULT_ADDRESSES
        self.assertEqual((ka, ra, tags, da), (0x8000, 0x04000000, 0x100, 0x06000000))
        # stock .278 Image: 36,456,960 B file with image_size 37,093,376 B (BSS tail reserved)
        stock = make_kernel(36_456_960, image_size=37_093_376)
        footprint, note = boot_v2.kernel_payload_info(stock)
        self.assertEqual(footprint, 37_093_376)
        self.assertIn("arm64 Image", note)
        # default layout: 35.4 MiB kernel / 17.14 MiB gzip ramdisk / 0.49 MiB DTB all disjoint
        boot_v2.check_load_layout(boot_v2.DEFAULT_ADDRESSES, footprint, 17_969_282, 509_324,
                                  kernel_note=note)
        self.assertLess(ka + footprint, ra, "kernel must end before ramdisk_addr")
        self.assertLess(ra + 17_969_282, da, "ramdisk must end before dtb_addr")
        # the old stock-vendor_boot addresses (0x8000 / 0x1000000 / 0x1F00000) collided with both
        with self.assertRaises(boot_v2.BootV2Error) as ctx:
            boot_v2.check_load_layout((0x8000, 0x01000000, 0x100, 0x01F00000),
                                      footprint, 17_969_282, 509_324, kernel_note=note)
        msg = str(ctx.exception)
        self.assertIn("overlap", msg)
        self.assertIn("kernel", msg)
        self.assertIn("ramdisk", msg)
        self.assertIn("dtb", msg)
        for hexspan in ("0x00008000", "0x02368000", "0x01000000", "0x01f00000"):
            self.assertIn(hexspan, msg)

    def test_overlapping_addresses_are_rejected_by_builder(self):
        # a 20 MB kernel at 0x8000 runs through a ramdisk at 0x1000000 (16 MiB)
        big = make_kernel(20_000_000)
        with self.assertRaises(boot_v2.BootV2Error) as ctx:
            boot_v2.build_boot_v2(big, b"R" * 4096, make_dtb(512),
                                  addresses=(0x8000, 0x01000000, 0x100, 0x06000000))
        msg = str(ctx.exception)
        self.assertIn("overlap", msg)
        self.assertIn("kernel", msg)
        self.assertIn("ramdisk", msg)
        # gzip does not hide the collision: the inflated Image (image_size) is what must fit
        gz = gzip.compress(big, 9, mtime=0)
        self.assertLess(len(gz), 0x1000000, "gzip blob alone would fit, inflated image must not")
        with self.assertRaises(boot_v2.BootV2Error) as ctx:
            boot_v2.build_boot_v2(gz, b"R" * 4096, make_dtb(512),
                                  addresses=(0x8000, 0x01000000, 0x100, 0x06000000))
        self.assertIn("overlap", str(ctx.exception))
        self.assertIn("gzip arm64 Image", str(ctx.exception))
        # a small kernel but ramdisk_addr == dtb_addr still collides
        with self.assertRaises(boot_v2.BootV2Error) as ctx:
            boot_v2.build_boot_v2(make_kernel(4096), b"R" * 4096, make_dtb(512),
                                  addresses=(0x8000, 0x02000000, 0x100, 0x02000000))
        msg = str(ctx.exception)
        self.assertIn("ramdisk", msg)
        self.assertIn("dtb", msg)
        # the builder also refuses a corrupt gzip kernel
        with self.assertRaises(boot_v2.BootV2Error) as ctx:
            boot_v2.build_boot_v2(b"\x1f\x8b" + b"not-gzip" * 8, b"R" * 64, make_dtb(512))
        self.assertIn("cannot be decompressed", str(ctx.exception))

    def test_gzip_kernel_roundtrip_and_layout(self):
        plain = make_kernel(20000)
        gz = gzip.compress(plain, 9, mtime=0)
        self.assertEqual(gzip.decompress(gz), plain)
        img = boot_v2.build_boot_v2(gz, b"R" * 4096, make_dtb(512), cmdline="rdinit=/init")
        parsed = boot_v2.parse_boot_v2(img, verify_id=True)
        self.assertEqual(parsed["kernel"], gz)
        self.assertEqual(gzip.decompress(parsed["kernel"]), plain)
        self.assertEqual(parsed["kernel_addr"], 0x8000)
        self.assertEqual(parsed["ramdisk_addr"], 0x04000000)
        self.assertEqual(parsed["dtb_addr"], 0x06000000)
        footprint, note = boot_v2.kernel_payload_info(gz)
        self.assertEqual(footprint, len(plain))
        self.assertEqual(note, "gzip arm64 Image")
        self.assertLess(parsed["kernel_addr"] + footprint, parsed["ramdisk_addr"])

    def test_build_boot_image_gzips_kernel_and_checks_overlap(self):
        key = TARGET.read_text()
        plain = make_kernel(20000)
        parts = bi.build_boot_image(plain, make_dtb(512), dtb_mode="embed",
                                    initramfs=b"\x1f\x8b" + b"R" * 100, cmdline="rdinit=/init",
                                    key_pem=key, boot_bytes=16 * 1024 * 1024)
        self.assertEqual(parts["kernel_image"], gzip.compress(plain, 9, mtime=0))
        self.assertTrue(parts["parsed"]["kernel"].startswith(b"\x1f\x8b"))
        self.assertEqual(gzip.decompress(parts["parsed"]["kernel"]), plain)
        self.assertLess(parts["parsed"]["kernel_size"], len(plain))
        # an explicit old overlapping address tuple is refused end-to-end
        big = make_kernel(20_000_000)
        with self.assertRaises(bi.BuildError) as ctx:
            bi.build_boot_image(big, make_dtb(512), dtb_mode="embed",
                                initramfs=b"\x1f\x8b" + b"R" * 100, cmdline="rdinit=/init",
                                key_pem=key, boot_bytes=16 * 1024 * 1024,
                                addresses=(0x8000, 0x01000000, 0x100, 0x01F00000))
        msg = str(ctx.exception)
        self.assertIn("overlap", msg)
        self.assertIn("ramdisk", msg)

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
        cls.kernel_gz = gzip.compress(cls.kernel, 9, mtime=0)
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
        self.assertEqual(parsed["cmdline"], bi.MAINLINE_CMDLINE)
        self.assertIn("rdinit=/init", parsed["cmdline"])
        # kernel is deterministic gzip (level 9, mtime 0) and still has no appended DTB
        self.assertEqual(parsed["kernel"], self.kernel_gz)
        self.assertEqual(parsed["kernel_size"], len(self.kernel_gz))
        self.assertTrue(parsed["kernel"].startswith(b"\x1f\x8b"))
        self.assertEqual(gzip.decompress(parsed["kernel"]), self.kernel)
        self.assertEqual(parsed["dtb_size"], len(self.dtb))
        self.assertEqual(parsed["dtb"], self.dtb)
        # non-overlapping v2 load addresses: kernel (inflated image_size) before ramdisk before dtb
        self.assertEqual((parsed["kernel_addr"], parsed["ramdisk_addr"], parsed["tags_addr"],
                          parsed["dtb_addr"]), boot_v2.DEFAULT_ADDRESSES)
        self.assertLess(parsed["kernel_addr"] + self.summary["kernel_footprint_bytes"],
                        parsed["ramdisk_addr"])
        self.assertLess(parsed["ramdisk_addr"] + parsed["ramdisk_size"], parsed["dtb_addr"])
        ramdisk_off = 4096 + (len(self.kernel_gz) + 4095) // 4096 * 4096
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
                       "opt/foxshuo/resources/boards/tb378fc.toml",
                       "opt/foxshuo/resources/firmware/tb378fc.toml",
                       "opt/foxshuo/resources/keys/avb_testkey_rsa4096.pem",
                       "opt/foxshuo/prebuilt.sha256", "opt/foxshuo/release.json"):
            self.assertIn(needle, names)
        self.assertEqual(self.summary["embedded_sums_sha256"], hashlib.sha256(self.sums.read_bytes()).hexdigest())

    def test_build_json(self):
        meta = json.loads((self.out / "build.json").read_text())
        self.assertEqual(meta["version"], "9.9.9-e2e")
        self.assertEqual(meta["kernel_source"], "mainline")
        self.assertEqual(meta["cmdline"], bi.MAINLINE_CMDLINE)
        self.assertEqual(meta["kernel_sha256"], hashlib.sha256(self.kernel).hexdigest())
        self.assertEqual(meta["kernel_bytes"], len(self.kernel))
        self.assertEqual(meta["kernel_packed"], "gzip")
        self.assertEqual(meta["kernel_gz_bytes"], len(self.kernel_gz))
        self.assertEqual(meta["kernel_footprint_bytes"], len(self.kernel))
        self.assertEqual(meta["kernel_addr"], 0x8000)
        self.assertEqual(meta["ramdisk_addr"], 0x04000000)
        self.assertEqual(meta["dtb_addr"], 0x06000000)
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
        self.assertEqual(parsed["kernel"], self.kernel_gz)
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

    def test_verify_rejects_overlapping_load_addresses(self):
        # Re-sign a payload whose header puts ramdisk_addr inside the kernel: AVB and the boot v2
        # id stay valid, but verify_installer must still refuse the RAM overlap.
        payload = bytearray(self.image[:self.summary["payload_bytes"]])
        struct.pack_into("<I", payload, 20, 0x00009000)      # ramdisk_addr inside kernel 0x8000..
        sealed = boot_pack.avb_add_hash_footer(bytes(payload), partition_size=16 * 1024 * 1024,
                                               partition_name="boot", key_pem=TARGET.read_text(),
                                               props=boot_pack.AVB_DEFAULT_PROPS, salt=b"\x00" * 32)
        with self.assertRaises(bi.BuildError) as ctx:
            bi.verify_installer(sealed, key_pem=TARGET.read_text(), limit=bi.HARD_LIMIT,
                                expect_sums=self.sums.read_bytes())
        msg = str(ctx.exception)
        self.assertIn("load layout", msg)
        self.assertIn("overlap", msg)
        parsed = boot_v2.parse_boot_v2(sealed)
        self.assertEqual(parsed["ramdisk_addr"], 0x00009000)
        # the real at-rest addresses pass the same layout check with the inflated kernel footprint
        footprint, note = boot_v2.kernel_payload_info(parsed["kernel"])
        boot_v2.check_load_layout(boot_v2.DEFAULT_ADDRESSES, footprint, parsed["ramdisk_size"],
                                  parsed["dtb_size"], kernel_note=note)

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
        # modules.load (deps-first order from ci/extract-vendor-modules.py) is preferred; every
        # result is logged individually to /dev/kmsg and a failure never aborts; without modules.load
        # the multi-pass fallback tries up to 24 passes
        for needle in ('/lib/modules/modules.load', 'while IFS= read -r line',
                       'insmod "$ko" 2>/tmp/last.err', 'say "insmod $m: ok"',
                       'say "insmod $m: failed rc=$rc:', 'err_text',
                       'say "modules.load: $mod_ok loaded, $mod_failed failed"',
                       'say "insmod ${ko##*/}: failed"', 'while [ -n "$pending" ] && [ "$pass" -le 24 ]',
                       'say "udc: ${udc_list:-<none>}"', "ls /sys/class/udc"):
            self.assertIn(needle, self.text, needle)
        # visible boot diagnostics: pstore/pmsg retention + probe/deferred/configfs error capture
        for needle in ("/dev/pmsg0", "/sys/fs/pstore", "qcom_dynamic_ramoops", "save_prev_pstore",
                       "make_pmsg_node", "enable_pmsg", "PMSG_READY", "prev-pstore-",
                       "/sys/kernel/debug/devices_deferred", "devices_deferred",
                       "/sys/class/extcon", "/sys/class/usb_role", "force_device_role",
                       "usb_role: set", 'printf \'%s\' device > "$_r"',
                       "state_after_bind", "dump_dmesg_summary", "cfs_write", "cfs_mkdir",
                       "bcdUSB", "bcdDevice", "MaxPower", "configfs: write", "configfs: bind UDC",
                       "configfs: symlink", "dump_udc_diag", "dump_supplier_diag"):
            self.assertIn(needle, self.text, needle)
        self.assertLess(self.text.index("/lib/modules/modules.load"), self.text.index("start_gadget ||"))
        # busybox applets needed by the init script are linked in the rootfs
        self.assertIn("mknod", bi.APPLETS)
        self.assertIn("modprobe", bi.APPLETS)
        # raw mode fallback runs BEFORE the agent inherits the tty as stdin/stdout
        self.assertLess(self.text.index("stty raw -echo <&3"), self.text.index('"$@" <&3 >&3 2> /run/agent.err'))
        # agent-serve also enforces raw mode itself when its stdio is a tty (isolated wire fds)
        cli_text = (V2 / "src" / "installer" / "foxshuo" / "cli.py").read_text(encoding="utf-8")
        self.assertIn("with raw_tty(wire_in_fd, wire_out_fd):", cli_text)
        # stderr must never share the wire with stdout
        self.assertIn('"$@" <&3 >&3 2> /run/agent.err', self.text)
        self.assertIn("populate_by_partlabel", self.text)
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


class ModulesInImageTests(unittest.TestCase):
    """--modules stages *.ko + modules.load into /lib/modules and build.json rootfs.modules."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_modules_img_"))
        cls.sysroot = make_sysroot(cls.tmp / "sysroot")
        cls.kernel_path = cls.tmp / "Image"
        cls.kernel_path.write_bytes(make_kernel(20000))
        cls.dtb_path = cls.tmp / "tb378fc.dtb"
        cls.dtb_path.write_bytes(make_dtb(1024))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _args(self, modules_dir: Path, out: Path):
        return bi.make_parser().parse_args([
            "--sysroot", str(self.sysroot), "--kernel", str(self.kernel_path),
            "--dtb", str(self.dtb_path), "--modules", str(modules_dir), "--out", str(out),
            "--boot-bytes", str(16 * 1024 * 1024), "--kernel-source", "mainline",
        ])

    def test_modules_and_modules_load_are_embedded(self):
        mdir = self.tmp / "mods_ok"
        mdir.mkdir()
        (mdir / "b.ko").write_bytes(b"\x7fELF module-b")
        (mdir / "a.ko").write_bytes(b"\x7fELF module-a")
        (mdir / "modules.load").write_text("# deps first\nb.ko\na.ko\n", encoding="utf-8")
        out = self.tmp / "o_mods"
        summary = bi.build_installer(self._args(mdir, out))
        self.assertEqual(summary["rootfs"]["modules"], 2)
        self.assertEqual(summary["rootfs"]["modules_load"], 2)
        meta = json.loads((out / "build.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["rootfs"]["modules"], 2)
        self.assertEqual(meta["rootfs"]["modules_load"], 2)
        parsed = boot_v2.parse_boot_v2((out / "installer.img").read_bytes())
        names = {e["name"]: e["data"] for e in parse_newc(gzip.decompress(parsed["ramdisk"]))}
        self.assertEqual(names["lib/modules/a.ko"], b"\x7fELF module-a")
        self.assertEqual(names["lib/modules/b.ko"], b"\x7fELF module-b")
        self.assertIn(b"b.ko\na.ko", names["lib/modules/modules.load"])

    def test_modules_dir_validation(self):
        empty = self.tmp / "mods_empty"
        empty.mkdir()
        with self.assertRaises(bi.BuildError) as ctx:
            bi.build_installer(self._args(empty, self.tmp / "o_empty"))
        self.assertIn("no *.ko", str(ctx.exception))
        with self.assertRaises(bi.BuildError) as ctx:
            bi.build_installer(self._args(self.tmp / "does-not-exist", self.tmp / "o_missing_dir"))
        self.assertIn("--modules directory not found", str(ctx.exception))
        missing = self.tmp / "mods_missing"
        missing.mkdir()
        (missing / "a.ko").write_bytes(b"\x7fELF")
        (missing / "modules.load").write_text("a.ko\ngone.ko\n", encoding="utf-8")
        with self.assertRaises(bi.BuildError) as ctx:
            bi.build_installer(self._args(missing, self.tmp / "o_missing_mod"))
        self.assertIn("modules.load lists missing module: gone.ko", str(ctx.exception))
        bad = self.tmp / "mods_badentry"
        bad.mkdir()
        (bad / "a.ko").write_bytes(b"\x7fELF")
        (bad / "modules.load").write_text("a.ko\nnot-a-module.txt\n", encoding="utf-8")
        with self.assertRaises(bi.BuildError) as ctx:
            bi.build_installer(self._args(bad, self.tmp / "o_bad_entry"))
        self.assertIn("modules.load entry is not a .ko file", str(ctx.exception))


def _load_extractor():
    path = V2 / "ci" / "extract-vendor-modules.py"
    spec = importlib.util.spec_from_file_location("extract_vendor_modules", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _newc(files: dict[str, bytes]) -> bytes:
    out = bytearray()

    def add(name: str, data: bytes, mode: int) -> None:
        nb = name.encode("utf-8") + b"\x00"
        fields = [0, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(nb), 0]
        out.extend(b"070701" + b"".join(f"{n:08x}".encode("ascii") for n in fields))
        out.extend(nb)
        out.extend(b"\x00" * ((-len(out)) % 4))
        out.extend(data)
        out.extend(b"\x00" * ((-len(out)) % 4))

    for name in sorted(files):
        add(name, files[name], 0o100644)
    add("TRAILER!!!", b"", 0)
    return bytes(out)


def _tree_fdt(nodes: list[dict]) -> bytes:
    """Build an FDT from a flat depth-first list of {name, props, children}.
    Each entry: {"name": str, "props": {name: bytes}, "children": [...]} (nested)."""
    sb = bytearray()
    strings = bytearray()

    def emit(node: dict) -> None:
        sb.extend(struct.pack(">I", 1))
        sb.extend(node["name"].encode() + b"\x00")
        while len(sb) % 4:
            sb.append(0)
        for key, value in node.get("props", {}).items():
            off = len(strings)
            strings.extend(key.encode() + b"\x00")
            sb.extend(struct.pack(">III", 3, len(value), off))
            sb.extend(value)
            while len(sb) % 4:
                sb.append(0)
        for child in node.get("children", []):
            emit(child)
        sb.extend(struct.pack(">I", 2))

    emit({"name": "", "props": nodes[0].get("props", {}), "children": nodes[0].get("children", [])})
    sb.extend(struct.pack(">I", 9))
    rsv = b"\x00" * 16
    off_struct = 40 + len(rsv)
    off_strings = off_struct + len(sb)
    total = off_strings + len(strings)
    hdr = struct.pack(">10I", 0xD00DFEED, total, off_struct, off_strings, 40, 17, 16, 0,
                      len(strings), len(sb))
    return hdr + rsv + bytes(sb) + bytes(strings)


class VendorModulesExtractorTests(unittest.TestCase):
    """ci/extract-vendor-modules.py: legacy LZ4 + cpio + DTB graph + modules.dep closure."""

    @classmethod
    def setUpClass(cls):
        cls.x = _load_extractor()
        cls.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_extract_mods_"))
        usb = cls.tmp / "usb"
        usb.mkdir()
        # fake .ko files carrying just the modinfo strings the extractor reads
        files = {
            "lib/modules/usbmod.ko": b"\x7fELFusb alias=of:N*T*Cqcom,dwc-usb3-msm\x00",
            "lib/modules/phy-msm-m31-eusb2.ko": b"\x7fELFphy alias=of:N*T*Cqcom,usb-m31-eusb2-phy\x00",
            "lib/modules/gdsc-regulator.ko": b"\x7fELFgdsc no-of-alias\x00",
            "lib/modules/dep1.ko": b"\x7fELFdep\x00",
            "lib/modules/extra.ko": b"\x7fELFextra\x00",
            "lib/modules/smem.ko": b"\x7fELFsmem alias=of:N*T*Cqcom,smem\x00",
            "lib/modules/qcom_hwspinlock.ko": b"\x7fELFhwlock alias=of:N*T*Cqcom,tcsr-mutex\x00",
            "lib/modules/qcom_dynamic_ramoops.ko": b"\x7fELFpstore alias=of:N*T*Cqcom,ramoops\x00",
            "lib/modules/phy-generic.ko": b"\x7fELFphy-nop no-of-alias\x00",
            "lib/modules/qti_pmic_glink.ko": b"\x7fELFpmic alias=of:N*T*Cqcom,qti-pmic-glink\x00",
            "lib/modules/qcom-ipcc.ko": b"\x7fELFipcc alias=of:N*T*Cqcom,ipcc\x00",
            "lib/modules/modules.dep": (
                "/lib/modules/usbmod.ko: /lib/modules/dep1.ko\n"
                "/lib/modules/phy-msm-m31-eusb2.ko:\n"
                "/lib/modules/gdsc-regulator.ko: /lib/modules/dep1.ko\n"
                "/lib/modules/dep1.ko:\n"
                "/lib/modules/extra.ko:\n"
                "/lib/modules/smem.ko:\n"
                "/lib/modules/qcom_hwspinlock.ko:\n"
                "/lib/modules/qcom_dynamic_ramoops.ko:\n"
                "/lib/modules/phy-generic.ko:\n"
                "/lib/modules/qti_pmic_glink.ko:\n"
                "/lib/modules/qcom-ipcc.ko:\n").encode(),
            "lib/modules/modules.softdep": (
                "softdep usbmod pre: phy-generic\n"
                "softdep smem pre: qcom_hwspinlock\n").encode(),
            "lib/modules/modules.load": b"usbmod.ko\n",
        }
        cls.files = files
        fdt = _tree_fdt([{
            "props": {
                "compatible": b"qcom,test\x00",
                "model": b"Synthetic SoC\x00",
                "qcom,msm-id": struct.pack(">II", 639, 65536),
            },
            "children": [{
                "name": "soc",
                "props": {},
                "children": [
                    {"name": "usb@a600000", "props": {
                        "compatible": b"qcom,dwc-usb3-msm\x00",
                        "phandle": struct.pack(">I", 1),
                        "usb-phy": struct.pack(">I", 5),
                        "USB3_GDSC-supply": struct.pack(">I", 7),
                    }},
                    {"name": "phy@88e3000", "props": {
                        "compatible": b"qcom,usb-m31-eusb2-phy\x00",
                        "phandle": struct.pack(">I", 5),
                    }},
                    {"name": "gdsc@139004", "props": {
                        "compatible": b"qcom,gdsc\x00",
                        "phandle": struct.pack(">I", 7),
                    }},
                    {"name": "smem@81d00000", "props": {
                        "compatible": b"qcom,smem\x00",
                        "hwlocks": struct.pack(">II", 9, 3),
                    }},
                    {"name": "hwlock", "props": {
                        "compatible": b"qcom,tcsr-mutex\x00",
                        "phandle": struct.pack(">I", 9),
                        "#hwlock-cells": struct.pack(">I", 1),
                    }},
                    {"name": "qcom,pmic_glink", "props": {
                        "compatible": b"qcom,qti-pmic-glink\x00",
                        "depends-on-supply": struct.pack(">I", 11),
                    }},
                    {"name": "qcom,ipcc@406000", "props": {
                        "compatible": b"qcom,ipcc\x00",
                        "phandle": struct.pack(">I", 11),
                    }},
                    {"name": "qcom_ramoops", "props": {
                        "compatible": b"qcom,ramoops\x00",
                    }},
                ],
            }],
        }])
        ramdisk = cls.x.lz4_compress_legacy_literals(_newc(files))
        cls.vb = usb / "vendor_boot.img"
        cls.vb.write_bytes(make_vendor_boot([fdt], vendor_ramdisk=ramdisk))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _run(self, *args):
        return subprocess.run([sys.executable, str(V2 / "ci" / "extract-vendor-modules.py"), *args],
                              capture_output=True, text=True)

    def test_lz4_legacy_decoder(self):
        payload = (b"070701" + bytes(range(256))) * 80
        frame = self.x.lz4_compress_legacy_literals(payload, block_size=4096)
        self.assertEqual(self.x.lz4_decompress_legacy(frame), payload)
        # block with a back-reference: "abc" + match(offset=3, len=6) -> "abcabcabc"
        block = bytes([0x32]) + b"abc" + bytes([3, 0])
        self.assertEqual(self.x.lz4_block_decompress(block), b"abcabcabc")
        with self.assertRaises(self.x.ExtractError):
            self.x.lz4_block_decompress(bytes([0x12]) + b"a" + bytes([9, 0]))
        with self.assertRaises(self.x.ExtractError):
            self.x.lz4_decompress_legacy(b"notlz4")

    def test_cpio_parser(self):
        raw = _newc({"lib/modules/a.ko": b"AAA", "lib/modules/b.ko": b"BBBB"})
        entries = self.x.parse_cpio_newc(raw)
        self.assertEqual(entries["lib/modules/a.ko"], b"AAA")
        self.assertEqual(entries["lib/modules/b.ko"], b"BBBB")
        self.assertNotIn("TRAILER!!!", entries)

    def test_minimal_extraction_from_synthetic_vendor_boot(self):
        out = self.tmp / "out_min"
        proc = self._run("--vendor-boot", str(self.vb), "--out", str(out), "--no-archive")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        expected = sorted(["dep1.ko", "gdsc-regulator.ko", "phy-generic.ko", "phy-msm-m31-eusb2.ko",
                           "qcom-ipcc.ko", "qcom_dynamic_ramoops.ko", "qcom_hwspinlock.ko",
                           "qti_pmic_glink.ko", "smem.ko", "usbmod.ko"])
        self.assertEqual(sorted(p.name for p in out.glob("*.ko")), expected)
        self.assertFalse((out / "extra.ko").exists())
        load = [ln.strip() for ln in (out / "modules.load").read_text().splitlines()
                if ln.strip() and not ln.startswith("#")]
        self.assertEqual(sorted(load), expected)
        # pstore bridge is loaded first; hard deps, softdep pre: edges and DT supplier edges hold
        self.assertEqual(load[0], "qcom_dynamic_ramoops.ko")
        self.assertLess(load.index("dep1.ko"), load.index("usbmod.ko"))
        self.assertLess(load.index("dep1.ko"), load.index("gdsc-regulator.ko"))
        self.assertLess(load.index("qcom_hwspinlock.ko"), load.index("smem.ko"))
        self.assertLess(load.index("phy-generic.ko"), load.index("usbmod.ko"))
        self.assertLess(load.index("qcom-ipcc.ko"), load.index("qti_pmic_glink.ko"))
        meta = json.loads((out / "MODULES.json").read_text())
        self.assertEqual(meta["mode"], "usb-minimal")
        self.assertEqual(meta["module_count"], 10)
        self.assertEqual(meta["source"], "vendor_boot.img")
        self.assertEqual(meta["diagnostic_modules"], ["qcom_dynamic_ramoops"])
        self.assertEqual(meta["ordering_pre"],
                         {"qti_pmic_glink": ["qcom-ipcc"], "smem": ["qcom_hwspinlock"],
                          "usbmod": ["phy-generic"]})
        self.assertIn("qcom,dwc-usb3-msm", meta["provider_compatibles"])
        self.assertIn("qcom,gdsc", meta["provider_compatibles"])
        self.assertIn("qcom,usb-m31-eusb2-phy", meta["provider_compatibles"])
        self.assertIn("qcom,ramoops", meta["provider_compatibles"])
        self.assertIn("qcom,ipcc", meta["provider_compatibles"])
        self.assertNotIn("/Users/", (out / "MODULES.json").read_text())
        # SHA256SUMS covers every output file and verifies
        sums = {}
        for line in (out / "SHA256SUMS").read_text().splitlines():
            digest, name = line.split("  ", 1)
            sums[name] = digest
        self.assertEqual(set(sums), set(expected) | {"modules.load", "MODULES.json"})
        for name, digest in sums.items():
            self.assertEqual(hashlib.sha256((out / name).read_bytes()).hexdigest(), digest, name)

    def test_all_flag_ships_every_module(self):
        out = self.tmp / "out_all"
        proc = self._run("--vendor-boot", str(self.vb), "--out", str(out), "--all", "--no-archive")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(list(out.glob("*.ko"))), 11)
        self.assertTrue((out / "extra.ko").is_file())
        meta = json.loads((out / "MODULES.json").read_text())
        self.assertEqual(meta["mode"], "all")
        self.assertEqual(meta["module_count"], 11)
        load = [ln.strip() for ln in (out / "modules.load").read_text().splitlines()
                if ln.strip() and not ln.startswith("#")]
        self.assertEqual(load[0], "qcom_dynamic_ramoops.ko")
        self.assertLess(load.index("dep1.ko"), load.index("usbmod.ko"))
        self.assertLess(load.index("qcom_hwspinlock.ko"), load.index("smem.ko"))
        self.assertLess(load.index("phy-generic.ko"), load.index("usbmod.ko"))
        self.assertLess(load.index("qcom-ipcc.ko"), load.index("qti_pmic_glink.ko"))

    def test_archive_is_deterministic_and_verified(self):
        if not shutil.which("zstd"):
            self.skipTest("zstd CLI not installed")
        out = self.tmp / "out_arc"
        arc = self.tmp / "arc" / "tb378fc-vendor-modules.tar.zst"
        proc = self._run("--vendor-boot", str(self.vb), "--out", str(out), "--archive", str(arc))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(arc.is_file())
        side = (arc.parent / (arc.name + ".sha256")).read_text().strip()
        self.assertEqual(side.split()[0], hashlib.sha256(arc.read_bytes()).hexdigest())
        proc2 = subprocess.run(["zstd", "-dc", str(arc)], capture_output=True)
        self.assertEqual(proc2.returncode, 0)
        with tarfile.open(fileobj=io.BytesIO(proc2.stdout)) as tf:
            names = tf.getnames()
        self.assertEqual(sorted(names), sorted(p.name for p in out.iterdir()))
        # second run produces the same archive bytes (mtime 0, uid/gid 0, sorted members)
        arc2 = self.tmp / "arc2" / "tb378fc-vendor-modules.tar.zst"
        out2 = self.tmp / "out_arc2"
        proc3 = self._run("--vendor-boot", str(self.vb), "--out", str(out2), "--archive", str(arc2))
        self.assertEqual(proc3.returncode, 0, proc3.stderr)
        self.assertEqual(arc.read_bytes(), arc2.read_bytes())

    def test_refuses_out_inside_repo_outside_out_dir(self):
        bad = V2 / "ci" / "forbidden-vendor-out"
        proc = self._run("--vendor-boot", str(self.vb), "--out", str(bad), "--no-archive")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("never be committed", proc.stderr)
        self.assertFalse(bad.exists())

    def test_no_ko_files_are_committed_in_repo(self):
        offenders = [str(p.relative_to(V2)) for p in V2.rglob("*.ko")
                     if "out" not in p.relative_to(V2).parts]
        self.assertEqual(offenders, [])

    def test_real_vendor_boot_b_extracts_usb_chain(self):
        real = V2.parents[1] / "原厂备份" / "vendor_boot_b.img"
        if not real.is_file():
            self.skipTest("local 原厂备份/vendor_boot_b.img not present")
        out = self.tmp / "out_real"
        proc = self._run("--vendor-boot", str(real), "--out", str(out), "--no-archive")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        meta = json.loads((out / "MODULES.json").read_text())
        self.assertEqual(meta["mode"], "usb-minimal")
        self.assertEqual(meta["module_count"], 57)
        self.assertEqual(meta["diagnostic_modules"], ["qcom_dynamic_ramoops"])
        load = [ln.strip()[:-3] for ln in (out / "modules.load").read_text().splitlines()
                if ln.strip() and not ln.startswith("#")]
        self.assertEqual(len(load), meta["module_count"])
        self.assertEqual(load[0], "qcom_dynamic_ramoops")
        for name in ("dwc3-msm", "phy-msm-m31-eusb2", "phy-msm-ssusb-qmp", "eud", "gcc-sun", "clk-rpmh",
                     "qcom-pdc", "rpmh-regulator", "qcom_rpmh", "cmd-db", "pinctrl-sun", "pinctrl-msm",
                     "tcsrcc-sun", "qnoc-sun", "icc-rpmh", "arm_smmu", "gdsc-regulator", "qcom-scm",
                     "qcom_hwspinlock", "qcom-ipcc", "qcom_dynamic_ramoops", "phy-generic", "smem",
                     "qti_pmic_glink", "ucsi_qti_glink", "wcd_usbss_i2c"):
            self.assertIn(name, load)
        for dropped in ("debugcc-sun", "clk-dummy", "camcc-sun", "dispcc-sun", "msm_drm"):
            self.assertNotIn(dropped, load)
        # dependencies from the real modules.dep always appear before their dependents
        raw = self.x.decompress_vendor_ramdisk(boot_v2.parse_vendor_boot(real.read_bytes())["vendor_ramdisk"])
        entries = self.x.parse_cpio_newc(raw)
        deps = self.x.parse_modules_dep(entries["lib/modules/modules.dep"])
        pos = {name: i for i, name in enumerate(load)}
        for name in load:
            for dep in deps.get(name, []):
                if dep in pos:
                    self.assertLess(pos[dep], pos[name], f"{dep} must load before {name}")
        # softdep pre: providers and DT supplier edges are ordered too
        self.assertLess(pos["qcom_hwspinlock"], pos["smem"])
        self.assertLess(pos["phy-generic"], pos["dwc3-msm"])
        self.assertLess(pos["qcom-ipcc"], pos["qti_pmic_glink"])
        self.assertLess(pos["qcom-pdc"], pos["pinctrl-msm"])
        self.assertEqual(meta["ordering_pre"].get("smem"), ["qcom_hwspinlock"])
        self.assertIn("qcom-ipcc", meta["ordering_pre"].get("qti_pmic_glink", []))
        self.assertIn("phy-generic", meta["ordering_pre"].get("dwc3-msm", []))
        for line in (out / "SHA256SUMS").read_text().splitlines():
            digest, name = line.split("  ", 1)
            self.assertEqual(hashlib.sha256((out / name).read_bytes()).hexdigest(), digest, name)

    def test_upstream_staging_populates_opt_foxshuo_upstream(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "rootfs"
            sysroot = make_sysroot(Path(td) / "sysroot")
            up = Path(td) / "upstream"
            for rel in ("VERSION", "LICENSE", "image/system_disk.py", "tools/board.py",
                        "tools/project_identity.py", "tools/build-support/desktop.py",
                        "boot/adt/make-erhai-adt.py", "boards/zhiyu/board.toml",
                        "pins/apple.lock.toml", "kernel/config/desktop-kc-keep.txt",
                        "drivers/board/zhiyu/gpu/StockFirmware.h"):
                p = up / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("# stub\n", encoding="utf-8")
            (up / "drivers/soc/test/Foo.json").parent.mkdir(parents=True, exist_ok=True)
            (up / "drivers/soc/test/Foo.json").write_text("{}\n", encoding="utf-8")
            # Ensure .dts and __pycache__ are skipped
            (up / "boards/zhiyu/zhiyu.dts").write_text("/dts-v1/;\n", encoding="utf-8")
            meta = bi.stage_rootfs(sysroot, root, foxshuo_src=V2 / "src" / "installer",
                                   init_file=BUILD_DIR / "init", upstream_dir=up)
            self.assertGreaterEqual(meta["upstream_files"], 12)
            self.assertTrue((root / "opt/foxshuo/upstream/image/system_disk.py").is_file())
            self.assertTrue((root / "opt/foxshuo/upstream/drivers/soc/test/Foo.json").is_file())
            self.assertTrue((root / "opt/foxshuo/upstream/boards/zhiyu/zhiyu.dts").is_file())


if __name__ == "__main__":
    unittest.main()
