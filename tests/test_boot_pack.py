# SPDX-License-Identifier: BSD-2-Clause-Patent
"""boot_pack tests: boot-args policy, ZHYB, pure-Python AVB, 96 MiB boot_a synthesis.

The synthetic tests run anywhere (pure Python, no fixtures).  The reference tests additionally
reproduce the verified `zhiyu-boot-26C91-foxshuo-dualboot-boxmenu-avb.img` byte-for-byte when the
local build fixtures are present, and are skipped otherwise.
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src" / "installer"))

from foxshuo import boot_pack as bp  # noqa: E402
from foxshuo import cli  # noqa: E402

ROOT = HERE.parents[2]
KEY_PATH = HERE.parent / "resources" / "keys" / "avb_testkey_rsa4096.pem"
KEY = KEY_PATH.read_text()

SYNTH_PARTITION = 46 * 1024 * 1024
NEW_UUID = "11223344-5566-4777-8899-AABBCCDDEEFF"


def synth_adt(uuid: str = bp.DEFAULT_SYSTEM_UUID) -> bytes:
    return (b"ADT\x00\x01" + b"<key>PropertyMatch</key><dict><key>UUID</key><string>" +
            uuid.encode("ascii") + b"</string></dict>" + b"\x00" * 64)


def synth_stage0() -> bytes:
    blob = bytearray(7544)
    blob[bp.STAGE0_META_IN_BLOB:bp.STAGE0_META_IN_BLOB + 16] = bp.STAGE0_MAGIC
    blob[-16:] = b"\x5a" * 16  # payload after the metadata must survive untouched
    return bytes(blob)


def synth_stock_boot(kernel_len: int = 4096, code1: int = 0x14729019) -> bytes:
    kernel = bytearray(kernel_len)
    struct.pack_into("<I", kernel, 0, 0xFA405A4D)
    struct.pack_into("<I", kernel, 4, code1)
    kernel[0x38:0x3C] = bp.ARM64_IMAGE_MAGIC
    struct.pack_into("<Q", kernel, 0x10, kernel_len)
    page = bytearray(4096)
    page[0:8] = bp.BOOT_MAGIC
    struct.pack_into("<4I", page, 8, kernel_len, 0, 0, bp.BOOT_HEADER_SIZE)
    struct.pack_into("<I", page, 40, bp.BOOT_HEADER_VERSION)
    return bytes(page) + bytes(kernel)


def synth_shim(padded: int = 0x2000) -> bytes:
    shim = bytearray(padded)
    shim[0x38:0x3C] = bp.ARM64_IMAGE_MAGIC
    struct.pack_into("<Q", shim, 0x10, padded)
    return bytes(shim)


def synth_payload(cmdline: str | None = None, adt: bytes | None = None) -> bytes:
    cmd = bp.build_cmdline() if cmdline is None else cmdline
    zhyb = bp.build_zhyb(b"\x11" * 512, synth_adt() if adt is None else adt, cmdline=cmd, compress=False,
                         seed=b"DBRDISK1" + b"\x00" * 24, trust=b"TRUST", )
    return synth_shim() + zhyb


class CmdlineTests(unittest.TestCase):
    def test_shipping_cmdline_has_all_required_flags_and_no_shell(self):
        line = bp.build_cmdline()
        self.assertEqual(len(line), 984)
        self.assertLess(len(line), bp.CMDLINE_LIMIT)
        self.assertNotIn("sm8750-usb-shell", line)
        self.assertEqual(bp.cmdline_problems(line), [])
        tokens = dict(t.split("=", 1) for t in line.split())
        for key, want in bp.REQUIRED_FLAGS:
            self.assertEqual(tokens.get(key), want, key)

    def test_debug_cmdline_adds_shell_and_stays_under_limit(self):
        line = bp.build_cmdline(debug=True)
        self.assertEqual(line, bp._FULL_CMDLINE)
        self.assertEqual(len(line), 1003)
        self.assertIn("sm8750-usb-shell=1", line)
        self.assertEqual(bp.cmdline_problems(line, debug_allowed=True), [])
        # the same debug string shipped without --debug is a policy violation
        self.assertTrue(any("debug-only" in p for p in bp.cmdline_problems(line)))
        # and the shipping string is not flagged even when debug is allowed
        self.assertEqual(bp.cmdline_problems(bp.build_cmdline(), debug_allowed=True), [])

    def test_policy_rejects_missing_mismatch_shell_long_nonascii(self):
        base = bp.build_cmdline()
        self.assertTrue(any("missing required boot-arg erhai-backlight=2" in p
                            for p in bp.cmdline_problems(base.replace("erhai-backlight=2 ", ""))))
        self.assertTrue(any("required boot-arg sm8750-rotate must be 3" in p
                            for p in bp.cmdline_problems(base.replace("sm8750-rotate=3", "sm8750-rotate=2"))))
        self.assertTrue(any("debug-only" in p for p in bp.cmdline_problems(base + " sm8750-usb-shell=1")))
        self.assertTrue(any("too long" in p for p in bp.cmdline_problems(base + " " + "x=1" * 20)))
        self.assertTrue(any("ASCII" in p for p in bp.cmdline_problems(base + " 名字=1")))
        self.assertTrue(any("duplicate" in p for p in bp.cmdline_problems(base + " sm8750-torch=2")))
        self.assertEqual(len(bp.cmdline_problems("")), len(bp.REQUIRED_FLAGS))

    def test_extra_tokens_and_conflicts(self):
        line = bp.build_cmdline(extra=["my-flag", "foo=bar"])
        self.assertTrue(line.endswith("my-flag foo=bar"))
        self.assertEqual(bp.cmdline_problems(line), [])
        with self.assertRaises(bp.BootPackError):
            bp.build_cmdline(extra=["sm8750-usb-shell=1"])  # debug-only without debug
        with self.assertRaises(bp.BootPackError):
            bp.build_cmdline(extra=["sm8750-sleep-wake=0x9"])  # conflicts with required value
        dbg = bp.build_cmdline(debug=True, extra=["sm8750-usb-shell=1"])
        self.assertEqual(dbg, bp._FULL_CMDLINE)
        with self.assertRaises(bp.BootPackError):
            bp.build_cmdline(extra=["x=" * 700])

    def test_cmdline_cli(self):
        out = StringIO()
        with redirect_stdout(out):
            rc = cli.main(["boot-cmdline", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["length"], 984)
        self.assertEqual(data["problems"], [])
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["boot-cmdline", "--check", bp.build_cmdline(debug=True)]), 2)
        self.assertFalse(json.loads(out.getvalue())["ok"])
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["boot-cmdline", "--check", bp.build_cmdline(debug=True),
                                       "--allow-debug"]), 0)
        self.assertTrue(json.loads(out.getvalue())["ok"])


class ZhybTests(unittest.TestCase):
    def test_build_parse_find_roundtrip(self):
        adt = synth_adt()
        cmd = bp.build_cmdline()
        raw = bp.build_zhyb(b"\x22" * 1000, adt, cmdline=cmd, compress=False, seed=b"S" * 32,
                            trust=b"T" * 64, addon=b"A" * 8, policy=b"P" * 4)
        z = bp.Zhyb.from_bytes(raw)
        self.assertFalse(z.kc_is_lz4)
        self.assertEqual(z.raw_klen, 0)
        self.assertEqual((len(z.kdata), len(z.adt), len(z.seed), len(z.trust), len(z.addon), len(z.policy)),
                         (1000, len(adt), 32, 64, 8, 4))
        self.assertEqual(z.cmdline, cmd)
        self.assertEqual(z.to_bytes(), raw)
        payload = synth_shim() + raw
        found = bp.find_zhyb(payload)
        self.assertEqual(found.offset, 0x2000)
        self.assertEqual(found.total_size, len(raw))
        self.assertEqual(found.to_bytes(), raw)

    def test_find_ignores_false_magic(self):
        raw = bp.build_zhyb(b"\x33" * 64, synth_adt(), cmdline=bp.build_cmdline(), compress=False)
        junk = struct.pack("<II", bp.ZHYB_MAGIC, 1) + b"\x00" * 60  # valid magic, invalid header
        found = bp.find_zhyb(synth_shim() + junk + raw)
        self.assertEqual(found.offset, 0x2000 + len(junk))

    def test_with_cmdline_changes_only_the_cmdline(self):
        raw = bp.build_zhyb(b"\x44" * 64, synth_adt(), cmdline=bp.build_cmdline(), compress=False)
        z = bp.Zhyb.from_bytes(raw)
        new = z.with_cmdline(bp.build_cmdline(debug=True))
        self.assertEqual(len(new.to_bytes()), len(raw))
        self.assertEqual(new.with_cmdline(z.cmdline).to_bytes(), raw)
        diff = [i for i, (a, b) in enumerate(zip(new.to_bytes(), raw)) if a != b]
        self.assertLess(max(diff), bp.ZHYB_HEADER_BYTES)
        self.assertGreaterEqual(min(diff), 48)
        with self.assertRaises(bp.BootPackError):
            z.with_cmdline("x" * 1024)

    def test_system_uuid_helpers(self):
        adt = synth_adt()
        self.assertEqual(bp.read_system_uuid(adt), bp.DEFAULT_SYSTEM_UUID)
        patched = bp.replace_system_uuid(adt, NEW_UUID.lower())
        self.assertEqual(bp.read_system_uuid(patched), NEW_UUID)
        self.assertNotIn(bp.DEFAULT_SYSTEM_UUID.encode(), patched)
        self.assertEqual(len(patched), len(adt))
        z = bp.Zhyb.from_bytes(bp.build_zhyb(b"k", adt, cmdline=bp.build_cmdline(), compress=False))
        z2 = z.with_system_uuid(NEW_UUID)
        self.assertEqual(bp.read_system_uuid(z2.adt), NEW_UUID)
        with self.assertRaises(bp.BootPackError):
            bp.replace_system_uuid(adt, "not-a-uuid")
        with self.assertRaises(bp.BootPackError):
            bp.replace_system_uuid(b"no uuid here", NEW_UUID)
        # two UUID markers is ambiguous -> refuse
        with self.assertRaises(bp.BootPackError):
            bp.replace_system_uuid(adt + adt, NEW_UUID)

    def test_reject_garbage(self):
        raw = bp.build_zhyb(b"\x55" * 32, synth_adt(), cmdline=bp.build_cmdline(), compress=False)
        with self.assertRaises(bp.BootPackError):
            bp.find_zhyb(synth_shim() + raw + b"\x01")
        with self.assertRaises(bp.BootPackError):
            bp.find_zhyb(synth_shim())
        with self.assertRaises(bp.BootPackError):
            bp.Zhyb.from_bytes(raw[:-10])

    def test_lz4_roundtrip(self):
        if not bp.shutil.which("lz4"):
            self.skipTest("lz4 CLI not installed")
        kc = bytes(range(256)) * 64
        raw = bp.build_zhyb(kc, synth_adt(), cmdline=bp.build_cmdline(), compress=True)
        z = bp.Zhyb.from_bytes(raw)
        self.assertTrue(z.kc_is_lz4)
        self.assertEqual(z.raw_klen, len(kc))
        self.assertEqual(z.flags, bp.ZHYB_FLAG_KC_LZ4)
        self.assertLess(len(z.kdata), len(kc))
        self.assertEqual(z.to_bytes(), raw)


class AvbTests(unittest.TestCase):
    def setUp(self):
        self.content = bytes((i * 37 + 11) & 0xFF for i in range(4096)) * 64  # 256 KiB, 64-aligned
        self.image = bp.avb_add_hash_footer(self.content, partition_size=1024 * 1024, key_pem=KEY)

    def test_footer_vbmeta_and_descriptors(self):
        self.assertEqual(len(self.image), 1024 * 1024)
        res = bp.avb_verify(self.image, KEY)
        self.assertTrue(res["ok"], res["problems"])
        info = bp.avb_parse(self.image)
        self.assertEqual(info["footer"]["original_image_size"], 262144)
        self.assertEqual(info["footer"]["vbmeta_size"], 2240)
        self.assertEqual(info["header"]["algorithm"], bp.AVB_ALGORITHM_SHA256_RSA4096)
        self.assertEqual(info["header"]["release_string"], "avbtool 1.3.0")
        self.assertEqual(info["public_key_bits"], 4096)
        props = {d["key"]: d["value"] for d in info["descriptors"] if d["tag"] == "prop"}
        self.assertEqual(props, {"com.android.build.boot.os_version": "15",
                                 "com.android.build.boot.security_patch": "2025-06-05"})
        hd = [d for d in info["descriptors"] if d["tag"] == "hash"][0]
        self.assertEqual(hd["partition_name"], "boot")
        self.assertEqual(hd["salt"], "00" * 32)
        self.assertEqual(hd["digest"], hashlib.sha256(bytes(32) + self.content).hexdigest())
        # footer sits at partition_size - 64, vbmeta right after the content
        self.assertEqual(self.image[-64:-60], b"AVBf")
        self.assertEqual(info["footer"]["vbmeta_offset"], 262144)
        self.assertEqual(self.image[262144:262148], b"AVB0")

    def test_public_key_blob_matches_known_sha1(self):
        info = bp.avb_parse(self.image)
        vb = self.image[info["footer"]["vbmeta_offset"]:]
        aux = vb[256 + info["header"]["auth_size"]:]
        pk = aux[info["header"]["public_key_offset"]:
                 info["header"]["public_key_offset"] + info["header"]["public_key_size"]]
        self.assertEqual(hashlib.sha1(pk).hexdigest(), "56edcd4e3249982cc961ef62b20f5f4af9d94c5d")

    def test_tamper_and_wrong_key_detected(self):
        bad = bytearray(self.image); bad[100] ^= 1
        self.assertFalse(bp.avb_verify(bytes(bad))["ok"])
        bad = bytearray(self.image); bad[1024 * 1024 - 64 + 12 + 20] ^= 1  # vbmeta_size byte
        self.assertFalse(bp.avb_verify(bytes(bad))["ok"])
        vb_off = bp.avb_parse(self.image)["footer"]["vbmeta_offset"]
        bad = bytearray(self.image); bad[vb_off + 256 + 40] ^= 1  # signature byte
        res = bp.avb_verify(bytes(bad))
        self.assertFalse(res["ok"])
        if bp.shutil.which("openssl"):
            with tempfile.TemporaryDirectory() as td:
                other = Path(td) / "k.pem"
                subprocess.run(["openssl", "genrsa", "-out", str(other), "4096"], check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                res = bp.avb_verify(self.image, other.read_text())
        self.assertFalse(res["ok"])
        self.assertTrue(any("different key" in p for p in res["problems"]))

    def test_invalid_arguments(self):
        with self.assertRaises(bp.BootPackError):
            bp.avb_add_hash_footer(self.content[:100], partition_size=1024 * 1024, key_pem=KEY)
        with self.assertRaises(bp.BootPackError):
            bp.avb_add_hash_footer(self.content, partition_size=262144 + 64, key_pem=KEY)  # no room
        with self.assertRaises(bp.BootPackError):
            bp.avb_add_hash_footer(self.content, partition_size=1024 * 1024, key_pem=KEY, salt=b"x")
        with self.assertRaises(bp.BootPackError):
            bp.avb_add_hash_footer(self.content, partition_size=1024 * 1024, key_pem="not a pem")

    def test_cross_check_with_upstream_avbtool(self):
        avbtool = Path(os.environ.get("AVBTOOL", str(ROOT / "stage4/voiddel_26c91/tools/build-support/avbtool.py")))
        if not avbtool.is_file():
            self.skipTest("upstream avbtool.py not available locally")
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "boot.img"  # avbtool verify_image resolves the partition by file name
            f.write_bytes(self.image)
            proc = subprocess.run([sys.executable, str(avbtool), "verify_image", "--image", str(f),
                                   "--key", str(KEY_PATH)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Successfully verified", proc.stdout)


class BootASynthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stock = synth_stock_boot()
        cls.stage0 = synth_stage0()
        pattern = bytes((i * 7) & 0xFF for i in range(4096))
        cls.frame_mac = (pattern * (bp.FRAME_BYTES // 4096 + 1))[:bp.FRAME_BYTES]
        cls.frame_and = bytes([0xA5]) * bp.FRAME_BYTES
        cls.adt = synth_adt()
        cls.payload = synth_payload(adt=cls.adt)
        cls.image = bp.build_boot_a(
            cls.stock, stage0_blob=cls.stage0, frame_macos=cls.frame_mac, frame_android=cls.frame_and,
            payload=cls.payload, key_pem=KEY, partition_bytes=SYNTH_PARTITION)

    def test_layout_structure(self):
        img = self.image
        self.assertEqual(len(img), SYNTH_PARTITION)
        head = bp.parse_boot_header(img[:4096])
        region = img[4096:4096 + head["kernel_size"]]
        self.assertEqual(len(region) % 4096, 0)
        self.assertEqual(struct.unpack_from("<I", region, 4)[0], 0x148D7FFF)  # b 0x2360000 from pc=4
        self.assertEqual(struct.unpack_from("<I", region, 4)[0], bp.arm64_b(4, bp.STAGE0_KERNEL_OFFSET))
        self.assertEqual(struct.unpack_from("<Q", region, 0x10)[0], SYNTH_PARTITION)
        meta = bp.parse_stage0_metadata(region[bp.STAGE0_KERNEL_OFFSET:bp.STAGE0_KERNEL_OFFSET + 0x1000])
        self.assertEqual(meta["stage0_offset"], bp.STAGE0_KERNEL_OFFSET)
        self.assertEqual(meta["orig_code1"], 0x14729019)
        self.assertEqual(meta["macos_offset"], bp.MACOS_KERNEL_OFFSET)
        self.assertEqual(meta["spmi_core"], 0x0C400000)
        self.assertEqual(meta["fb_base"], 0xFC800000)
        self.assertEqual(meta["img_mac_offset"], bp.STAGE0_IMG_MAC_OFFSET)
        self.assertEqual(meta["img_and_offset"], bp.STAGE0_IMG_AND_OFFSET)
        self.assertEqual(meta["default_os"], 1)
        self.assertEqual(meta["charger_args"], "androidboot.mode=charger")
        self.assertEqual(meta["recovery_args"], "androidboot.mode=recovery")
        self.assertEqual(region[bp.STAGE0_IMG_MAC_OFFSET:bp.STAGE0_IMG_MAC_OFFSET + 64], self.frame_mac[:64])
        self.assertEqual(region[bp.STAGE0_IMG_AND_OFFSET:bp.STAGE0_IMG_AND_OFFSET + 64], self.frame_and[:64])
        # bytes after the stage0 metadata block are untouched
        self.assertEqual(region[bp.STAGE0_KERNEL_OFFSET + len(self.stage0) - 16:
                                bp.STAGE0_KERNEL_OFFSET + len(self.stage0)], b"\x5a" * 16)
        # ZHYB right after the 2 MiB-aligned shim
        self.assertEqual(region[bp.MACOS_KERNEL_OFFSET + 0x2000:
                                bp.MACOS_KERNEL_OFFSET + 0x2000 + 4], b"ZHYB")
        # padding is zero up to vbmeta, vbmeta at the end of the (padded) image
        info = bp.avb_parse(img)
        self.assertEqual(info["footer"]["vbmeta_offset"], 4096 + len(region))

    def test_shipping_policy_and_avb(self):
        parsed = bp.parse_boot_a(self.image)
        z = parsed["zhyb"]
        self.assertEqual(z["cmdline"], bp.build_cmdline())
        self.assertEqual(z["cmdline_len"], 984)
        self.assertNotIn("sm8750-usb-shell", z["cmdline"])
        self.assertEqual(z["cmdline_problems"], [])
        self.assertEqual(z["system_uuid"], bp.DEFAULT_SYSTEM_UUID)
        self.assertEqual(z["seed_bytes"], 32)
        self.assertEqual(z["trust_bytes"], 5)
        res = bp.avb_verify(self.image, KEY)
        self.assertTrue(res["ok"], res["problems"])
        hd = [d for d in res["info"]["descriptors"] if d["tag"] == "hash"][0]
        self.assertEqual(hd["image_size"], res["info"]["footer"]["original_image_size"])
        self.assertEqual(hd["image_size"], 4096 + parsed["header"]["kernel_size"])
        self.assertTrue(res["info"]["footer"]["original_image_size"] < SYNTH_PARTITION)

    def test_debug_build_and_policy_guard(self):
        dbg = bp.build_boot_a(
            self.stock, stage0_blob=self.stage0, frame_macos=self.frame_mac, frame_android=self.frame_and,
            payload=self.payload, key_pem=KEY, partition_bytes=SYNTH_PARTITION, debug=True)
        z = bp.parse_boot_a(dbg)["zhyb"]
        self.assertEqual(z["cmdline"], bp._FULL_CMDLINE)
        self.assertEqual(z["cmdline_len"], 1003)
        self.assertIn("sm8750-usb-shell=1", z["cmdline"])
        self.assertTrue(bp.avb_verify(dbg, KEY)["ok"])
        with self.assertRaises(bp.BootPackError):
            bp.build_boot_a(
                self.stock, stage0_blob=self.stage0, frame_macos=self.frame_mac,
                frame_android=self.frame_and, payload=self.payload, key_pem=KEY,
                partition_bytes=SYNTH_PARTITION, cmdline=bp.build_cmdline(debug=True), debug=False)
        # missing required flag in an explicit cmdline is refused even with debug=True
        with self.assertRaises(bp.BootPackError):
            bp.build_boot_a(
                self.stock, stage0_blob=self.stage0, frame_macos=self.frame_mac,
                frame_android=self.frame_and, payload=self.payload, key_pem=KEY,
                partition_bytes=SYNTH_PARTITION, debug=True,
                cmdline=bp.build_cmdline(debug=True).replace("erhai-backlight=2 ", ""))

    def test_system_uuid_dynamic_replacement(self):
        img = bp.build_boot_a(
            self.stock, stage0_blob=self.stage0, frame_macos=self.frame_mac, frame_android=self.frame_and,
            payload=self.payload, key_pem=KEY, partition_bytes=SYNTH_PARTITION, system_uuid=NEW_UUID.lower())
        parsed = bp.parse_boot_a(img)
        self.assertEqual(parsed["zhyb"]["system_uuid"], NEW_UUID)
        z = bp.find_zhyb(img[4096 + bp.MACOS_KERNEL_OFFSET: 4096 + parsed["header"]["kernel_size"]])
        self.assertNotIn(bp.DEFAULT_SYSTEM_UUID.encode(), z.adt)
        self.assertTrue(bp.avb_verify(img, KEY)["ok"])
        self.assertEqual(len(img), len(self.image))

    def test_bad_inputs_refused(self):
        kw = dict(stage0_blob=self.stage0, frame_macos=self.frame_mac, frame_android=self.frame_and,
                  payload=self.payload, key_pem=KEY, partition_bytes=SYNTH_PARTITION)
        with self.assertRaises(bp.BootPackError):
            bp.build_boot_a(self.stock, **{**kw, "frame_macos": self.frame_mac[:-1]})
        with self.assertRaises(bp.BootPackError):
            bp.build_boot_a(self.stock, **{**kw, "stage0_blob": b"\x00" * 7544})
        with self.assertRaises(bp.BootPackError):
            bp.build_boot_a(b"NOTBOOT" + self.stock[8:], **kw)
        with self.assertRaises(bp.BootPackError):
            bp.build_boot_a(self.stock, **{**kw, "partition_bytes": 44 * 1024 * 1024})
        with self.assertRaises(bp.BootPackError):
            bp.build_boot_a(self.stock, **{**kw, "payload": b"junk"})
        # header v3 (not 1584 B / v4) is refused
        old = bytearray(self.stock); struct.pack_into("<I", old, 40, 3)
        with self.assertRaises(bp.BootPackError):
            bp.build_boot_a(bytes(old), **kw)

    def test_cli_boot_info(self):
        with tempfile.NamedTemporaryFile(suffix=".img") as f:
            f.write(self.image); f.flush()
            out = StringIO()
            with redirect_stdout(out):
                rc = cli.main(["boot-info", "--image", f.name])
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data["size"], SYNTH_PARTITION)
            self.assertEqual(data["header"]["kernel_size"] % 4096, 0)
            self.assertEqual(data["zhyb"]["cmdline"], bp.build_cmdline())
            self.assertTrue(data["avb"]["header"]["algorithm"] == bp.AVB_ALGORITHM_SHA256_RSA4096)


class ReferenceFixtureTests(unittest.TestCase):
    """Byte-for-byte reproduction of the verified boxmenu boot_a (skipped without local fixtures).

    `ref` is the verified 18:45 boxmenu image; `current_ref` is the regenerated boxmenu image built
    after the 22:24 rebuild of kernelcollection-persistent.bin.  The raw-parts test compares against
    the reference that embeds the current KC (the older image's compressed kernel no longer matches).
    """

    @classmethod
    def setUpClass(cls):
        base = ROOT / "stage4"
        cls.paths = dict(
            stock=base / "stage0_boot/boot_a_278.img",
            ref=base / "build_26c91/zhiyu-boot-26C91-foxshuo-dualboot-boxmenu-avb.img",
            blob=base / "stage0_boot/stage0_bento_zhiyu.bin",
            mac=base / "stage0_boot/menu_macos.rgb565",
            android=base / "stage0_boot/menu_android.rgb565",
            kc=base / "build_26c91/kernelcollection-persistent.bin",
        )
        if not all(p.is_file() for p in cls.paths.values()):
            raise unittest.SkipTest("local reference fixtures not present")
        cls.ref = cls.paths["ref"].read_bytes()
        cls.payload_off = 0x2C01000  # 4096 (boot header page) + 0x2C00000 (kernel offset)
        cls.payload_len = struct.unpack_from("<I", cls.ref, 8)[0] - bp.MACOS_KERNEL_OFFSET
        cls.current_ref_path = base / "build_26c91/zhiyu-boot-26C91-tm130-dualboot-boxmenu-avb.img"
        cls.current_ref = cls.current_ref_path.read_bytes() if cls.current_ref_path.is_file() else None

    def _payload_of(self, ref: bytes) -> bytes:
        length = struct.unpack_from("<I", ref, 8)[0] - bp.MACOS_KERNEL_OFFSET
        return ref[self.payload_off:self.payload_off + length]

    def _ref_parts(self):
        return dict(
            stage0_blob=self.paths["blob"].read_bytes(),
            frame_macos=self.paths["mac"].read_bytes(),
            frame_android=self.paths["android"].read_bytes(),
            payload=self.ref[self.payload_off:self.payload_off + self.payload_len],
        )

    def test_reproduces_verified_boxmenu_image_byte_for_byte(self):
        info = bp.avb_parse(self.ref)
        salt = bytes.fromhex([d for d in info["descriptors"] if d["tag"] == "hash"][0]["salt"])
        ref_cmd = bp.find_zhyb(self.ref[self.payload_off:self.payload_off + self.payload_len]).cmdline
        self.assertEqual(ref_cmd, bp.build_cmdline(debug=True))
        out = bp.build_boot_a(self.paths["stock"].read_bytes(), key_pem=KEY, cmdline=ref_cmd,
                              debug=True, salt=salt, **self._ref_parts())
        self.assertEqual(out, self.ref)
        self.assertEqual(hashlib.sha256(out).hexdigest(),
                         "019ba2a9c36275234066a5eada2d9986bc1f9bdf0b5582943de7c0ea5f1b7ae3")

    def test_zhyb_from_raw_parts_equals_reference_payload(self):
        if not bp.shutil.which("lz4"):
            self.skipTest("lz4 CLI not installed")
        if self.current_ref is None:
            self.skipTest("reference fixture built from the current kernel collection not present: "
                          f"{self.current_ref_path}")
        # the current KC fixture was rebuilt after the 18:45 boxmenu image; compare raw parts
        # against the regenerated reference that embeds the current kernelcollection-persistent.bin
        ref = self.current_ref
        payload = self._payload_of(ref)
        zref = bp.find_zhyb(payload)
        shim_prefix = payload[:zref.offset]
        built = bp.build_zhyb(self.paths["kc"].read_bytes(), zref.adt, cmdline=zref.cmdline,
                             seed=zref.seed, trust=zref.trust)
        self.assertEqual(shim_prefix + built, payload[:len(shim_prefix) + len(built)])
        self.assertFalse(any(payload[len(shim_prefix) + len(built):]), "payload tail must be zero")
        # full boot_a from stock .278 kernel + stage0 + frames + rebuilt payload + reference salt
        info = bp.avb_parse(ref)
        salt = bytes.fromhex([d for d in info["descriptors"] if d["tag"] == "hash"][0]["salt"])
        parts = dict(
            stage0_blob=self.paths["blob"].read_bytes(),
            frame_macos=self.paths["mac"].read_bytes(),
            frame_android=self.paths["android"].read_bytes(),
            payload=shim_prefix + built,
        )
        out = bp.build_boot_a(self.paths["stock"].read_bytes(), key_pem=KEY, cmdline=zref.cmdline,
                              debug=True, salt=salt, **parts)
        self.assertEqual(out, ref)

    def test_shipping_rebuild_keeps_layout_and_drops_debug_flag(self):
        info = bp.avb_parse(self.ref)
        ref_salt = bytes.fromhex([d for d in info["descriptors"] if d["tag"] == "hash"][0]["salt"])
        out = bp.build_boot_a(self.paths["stock"].read_bytes(), key_pem=KEY, **self._ref_parts())
        self.assertEqual(len(out), len(self.ref))
        parsed = bp.parse_boot_a(out)
        zref = bp.find_zhyb(self.ref[self.payload_off:self.payload_off + self.payload_len])
        self.assertEqual(parsed["zhyb"]["offset"], self.payload_off + zref.offset)
        self.assertEqual(parsed["zhyb"]["cmdline"], bp.build_cmdline())
        self.assertNotIn("sm8750-usb-shell", parsed["zhyb"]["cmdline"])
        self.assertEqual(parsed["zhyb"]["cmdline_problems"], [])
        self.assertTrue(bp.avb_verify(out, KEY)["ok"])
        self.assertEqual(parsed["stage0"]["orig_code1"], 0x14729019)
        self.assertEqual(parsed["stage0"]["macos_offset"], bp.MACOS_KERNEL_OFFSET)
        # identical everywhere except the ZHYB cmdline block and the AVB tail
        cmd_lo = self.payload_off + zref.offset + 48
        cmd_hi = self.payload_off + zref.offset + bp.ZHYB_HEADER_BYTES
        vb_lo = info["footer"]["vbmeta_offset"]
        diff = [i for i, (a, b) in enumerate(zip(out, self.ref)) if a != b]
        outside = [i for i in diff if not (cmd_lo <= i < cmd_hi or i >= vb_lo)]
        self.assertEqual(outside, [], f"unexpected layout differences at {[hex(i) for i in outside[:8]]}")
        # and with the reference salt only the cmdline region differs (AVB tail becomes identical)
        out2 = bp.build_boot_a(self.paths["stock"].read_bytes(), key_pem=KEY, salt=ref_salt,
                               **self._ref_parts())
        diff2 = [i for i, (a, b) in enumerate(zip(out2, self.ref)) if a != b]
        self.assertTrue(diff2)
        self.assertTrue(all(cmd_lo <= i < cmd_hi or i >= vb_lo for i in diff2))
        self.assertTrue(any(cmd_lo <= i < cmd_hi for i in diff2))

    def test_extract_stock_boot_a_recovers_orig_code1_across_mode_b_rebuilds(self):
        stock = synth_stock_boot()
        orig_code1 = struct.unpack_from("<I", stock, bp.PAGE + 4)[0]
        parts = dict(
            stage0_blob=synth_stage0(),
            frame_macos=bytes([0x11]) * bp.FRAME_BYTES,
            frame_android=bytes([0x22]) * bp.FRAME_BYTES,
            payload=synth_payload(adt=synth_adt()),
        )
        first = bp.build_boot_a(stock, key_pem=KEY, partition_bytes=SYNTH_PARTITION, **parts)
        self.assertNotEqual(struct.unpack_from("<I", first, bp.PAGE + 4)[0], orig_code1)

        # Pass already-dual-boot image into extract_stock_boot_a (as Mode B does)
        recovered = bp.extract_stock_boot_a(first)
        self.assertEqual(struct.unpack_from("<I", recovered, bp.PAGE + 4)[0], orig_code1)
        second = bp.build_boot_a(recovered, key_pem=KEY, partition_bytes=SYNTH_PARTITION, **parts)
        parsed = bp.parse_boot_a(second)
        self.assertEqual(parsed["stage0"]["orig_code1"], orig_code1)
        self.assertTrue(bp.avb_verify(second, KEY)["ok"])


if __name__ == "__main__":
    unittest.main()
