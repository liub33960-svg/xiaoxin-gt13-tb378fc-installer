# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for on-tablet firmware extraction: FAT16/32 reader, debugfs runner glue, sensor pack builder."""
from __future__ import annotations

import hashlib
import struct
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(V2 / "src" / "installer"))

from foxshuo import firmware, firmware_extract as fx  # noqa: E402

BPS = 512
SPC = 1
RESERVED = 1
NUM_FATS = 1
ROOT_ENTRIES = 64
FAT_SECTORS = 16


# ---------------------------------------------------------------------------------------------
# minimal FAT16 image builder (8.3 entries + LFN where needed) used only by these tests
# ---------------------------------------------------------------------------------------------

def _checksum(short11: bytes) -> int:
    s = 0
    for byte in short11:
        s = (((s & 1) << 7) + (s >> 1) + byte) & 0xFF
    return s


def _lfn_entries(name: str, short11: bytes) -> list[bytes]:
    checksum = _checksum(short11)
    units = [ord(c) for c in name] + [0]
    count = (len(units) + 12) // 13
    units += [0xFFFF] * (count * 13 - len(units))
    out = []
    for seq in range(count, 0, -1):
        chunk = units[(seq - 1) * 13:seq * 13]
        rec = bytearray(32)
        rec[0] = seq | (0x40 if seq == count else 0)
        rec[11] = 0x0F
        rec[13] = checksum
        struct.pack_into("<5H", rec, 1, *chunk[0:5])
        struct.pack_into("<6H", rec, 14, *chunk[5:11])
        struct.pack_into("<2H", rec, 28, *chunk[11:13])
        out.append(bytes(rec))
    return out


def _fits_83(name: str) -> bool:
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    if not (0 < len(stem) <= 8 and len(ext) <= 3):
        return False
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$~!#%&-{}()@^")
    return all(c in allowed for c in stem.upper()) and all(c in allowed for c in ext.upper())


def _short_name(name: str, used: set) -> bytes:
    if _fits_83(name):
        stem, dot, ext = name.rpartition(".")
        if not dot:
            stem, ext = name, ""
        short = (stem.upper().ljust(8) + ext.upper().ljust(3)).encode("ascii")
        used.add(short)
        return short
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    base = "".join(c for c in stem.upper() if c.isalnum() or c in "_$~")[:6] or "FILE"
    n = 1
    while True:
        short = ((base + f"~{n}").ljust(8) + ext.upper()[:3].ljust(3)).encode("ascii")
        if short not in used:
            used.add(short)
            return short
        n += 1


def build_fat16(files: dict) -> bytes:
    """Create a FAT16 image from {posix path: bytes}.  Directories are implied by the paths."""
    root: dict = {}
    for path, data in files.items():
        parts = path.strip("/").split("/")
        node = root
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = data

    clusters: list[bytes] = []
    fat: list[int] = [0xFFF8, 0xFFFF]

    def alloc(data: bytes) -> int:
        if not data:
            return 0
        n = (len(data) + BPS - 1) // BPS
        padded = data.ljust(n * BPS, b"\x00")
        first = len(clusters) + 2
        for i in range(n):
            clusters.append(padded[i * BPS:(i + 1) * BPS])
            fat.append(first + i + 1 if i + 1 < n else 0xFFFF)
        return first

    def record(name: str, is_dir: bool, cluster: int, size: int, used: set) -> bytes:
        fits = _fits_83(name)
        short = _short_name(name, used)
        out = b"" if fits else b"".join(_lfn_entries(name, short))
        rec = bytearray(32)
        rec[0:11] = short
        rec[11] = 0x10 if is_dir else 0x20
        struct.pack_into("<H", rec, 20, (cluster >> 16) & 0xFFFF)
        struct.pack_into("<H", rec, 26, cluster & 0xFFFF)
        struct.pack_into("<I", rec, 28, size if not is_dir else 0)
        return out + bytes(rec)

    def make_dir(node: dict) -> int:
        used: set = set()
        entries = []
        for name in sorted(node):
            value = node[name]
            if isinstance(value, dict):
                child = make_dir(value)
                entries.append(record(name, True, child, 0, used))
            else:
                entries.append(record(name, False, alloc(value), len(value), used))
        return alloc(b"".join(entries))

    root_entries_raw = b""
    used_root: set = set()
    for name in sorted(root):
        value = root[name]
        if isinstance(value, dict):
            root_entries_raw += record(name, True, make_dir(value), 0, used_root)
        else:
            root_entries_raw += record(name, False, alloc(value), len(value), used_root)

    fat_bytes = b"".join(struct.pack("<H", v) for v in fat)
    fat_bytes = fat_bytes.ljust(FAT_SECTORS * BPS, b"\x00")
    root_bytes = root_entries_raw.ljust((ROOT_ENTRIES * 32 // BPS) * BPS, b"\x00")
    data_bytes = b"".join(clusters)
    total_sectors = RESERVED + FAT_SECTORS + len(root_bytes) // BPS + len(clusters)
    boot = bytearray(512)
    boot[0:3] = b"\xEB\x3C\x90"
    boot[3:11] = b"MSDOS5.0"
    struct.pack_into("<HBHBHHBHHHII", boot, 11, BPS, SPC, RESERVED, NUM_FATS, ROOT_ENTRIES,
                     total_sectors if total_sectors < 65536 else 0, 0xF8, FAT_SECTORS, 63, 255, 0, 0)
    boot[510:512] = b"\x55\xAA"
    return bytes(boot) + fat_bytes + root_bytes + data_bytes


REAL_MODEM_FILES = {
    "image/peach/amss20.bin": b"AMSS20" + b"\x01" * 100,
    "image/peach/phy_ucode20.elf": b"\x7fELF" + b"\x02" * 600,       # LFN needed (name > 8.3)
    "image/peach/aux_ucode20.elf": b"\x7fELF" + b"\x03" * 700,       # LFN needed
    "image/peach/regdb.bin": b"REGDB" + b"\x04" * 50,
    "image/peach/qdss_trace_config_v2.cfg": b"qdss" + b"\x05" * 80,  # LFN needed
    "image/peach/bdwlan.elf": b"\x7fELF" + b"\x06" * 300,
}

VENDOR_FILES = {
    "/firmware/gen80000_gmu.bin": b"gmu" * 20,
    "/firmware/gen80000_sqe.fw": b"sqe" * 20,
    "/firmware/gen80000_aqe.fw": b"aqe" * 20,
    "/firmware/gen80000_zap.mbn": b"zap" * 20,
    "/firmware/vpu35_4v.mbn": b"vpu" * 20,
    "/firmware/aw882xx_acf.bin": b"aw8" * 20,
    "/firmware/novatek_ts_fw.bin": b"ntk" * 20,
}
SENSOR_TREE = {
    "sns_reg_config": b"reg-config" * 5,
    "config": {"json.lst": b'{"sensors":[]}\n', "sub/extra.json": b'{"x":1}\n'},
}


class FakeDebugfs:
    def __init__(self, files: dict, sensors: dict):
        self.files = files
        self.sensors = sensors
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] != "debugfs":
            return 1, "unexpected tool"
        cmd = argv[2]
        if cmd.startswith("dump "):
            remote, dest = cmd[5:].split(" ", 1)
            dest = Path(dest)
            if remote == "/etc/sensors/sns_reg_config":
                dest.write_bytes(self.sensors["sns_reg_config"])
                return 0, ""
            if remote not in self.files:
                return 2, f"{remote}: File not found"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(self.files[remote])
            return 0, ""
        if cmd.startswith("rdump /etc/sensors/config "):
            dest = Path(cmd[len("rdump /etc/sensors/config "):]) / "config"
            for name, data in self.sensors["config"].items():
                target = dest / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            return 0, ""
        return 1, f"unsupported: {cmd}"


class FatReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.img = Path(self.tmp.name) / "NON-HLOS.bin"
        self.img.write_bytes(build_fat16(REAL_MODEM_FILES))

    def test_reads_short_and_lfn_paths(self):
        with fx.FatReader(self.img) as fat:
            self.assertFalse(fat.is_fat32)
            for path, want in REAL_MODEM_FILES.items():
                self.assertEqual(fat.read_file(path), want, path)

    def test_lookup_is_case_insensitive_and_errors(self):
        with fx.FatReader(self.img) as fat:
            self.assertEqual(fat.read_file("IMAGE/PEACH/AMSS20.BIN"), REAL_MODEM_FILES["image/peach/amss20.bin"])
            with self.assertRaises(FileNotFoundError):
                fat.read_file("image/peach/nope.bin")
            with self.assertRaises(NotADirectoryError):
                fat.read_file("image/peach/amss20.bin/x")
            with self.assertRaises(IsADirectoryError):
                fat.read_file("image/peach")

    def test_rejects_non_fat_boot_sector(self):
        bad = Path(self.tmp.name) / "bad.bin"
        bad.write_bytes(b"\x00" * 1024)
        with self.assertRaises(ValueError):
            fx.FatReader(bad)


class SensorPackTests(unittest.TestCase):
    def _trees(self, root: Path, *, with_json_lst=True):
        rom = root / "rom"
        (rom / "config" / "sub").mkdir(parents=True)
        (rom / "sns_reg_config").write_bytes(b"reg")
        if with_json_lst:
            (rom / "config" / "json.lst").write_text("{}\n")
        (rom / "config" / "sub" / "a.json").write_text("{}\n")
        persist = root / "persist"
        (persist / "sensors" / "registry" / "registry").mkdir(parents=True)
        (persist / "sensors" / "registry" / "registry" / "sns.reg").write_bytes(b"reg")
        (persist / "sensors" / "registry" / "sns_reg_version").write_bytes(b"1")
        (persist / "media").mkdir(parents=True)
        (persist / "media" / "aw_cali.bin").write_bytes(b"cali")
        soc0 = root / "soc0"
        soc0.mkdir()
        for name in fx.SENSOR_SOC_ATTRS:
            (soc0 / name).write_text("x\n")
        return rom, persist, soc0

    def test_pack_format_and_check(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rom, persist, soc0 = self._trees(root)
            blob = fx.build_sensor_pack(rom, persist, soc0)
            self.assertTrue(blob.startswith(b"SSCPACK1"))
            entries, area, total, head_sum, reserved = struct.unpack_from("<IIQII", blob, 8)
            self.assertEqual(total, len(blob))
            self.assertEqual(reserved, 0)
            self.assertGreater(entries, 8)
            self.assertEqual(entries, sum(1 for _ in range(entries)))  # header count parsed as a positive int
            out = root / "sm8750-sensors.pack"
            out.write_bytes(blob)
            res = firmware.check_sensor_pack(out)
            self.assertTrue(res["ok"], res)
            # names include the persist registry, media calibration and soc0 attributes
            names = blob[32:total]
            for needle in (b"/vendor/etc/sensors/config/json.lst", b"/mnt/vendor/persist/sensors/registry/registry/sns.reg",
                           b"/mnt/vendor/persist/media/aw_cali.bin", b"/sys/devices/soc0/soc_id"):
                self.assertIn(needle, names)

    def test_missing_inputs_raise(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rom, persist, soc0 = self._trees(root, with_json_lst=False)
            with self.assertRaises(fx.FirmwareExtractError):
                fx.build_sensor_pack(rom, persist, soc0)
            rom2, persist2, soc02 = self._trees(root / "b")
            (soc02 / "revision").unlink()
            with self.assertRaises(fx.FirmwareExtractError):
                fx.build_sensor_pack(rom2, persist2, soc02)

    def test_pack_mainline_soc0_fallback_and_missing_persist(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rom, persist, soc0 = self._trees(root)
            # Simulate mainline Linux /sys/devices/soc0 lacking downstream attributes
            for attr in ("hw_platform", "platform_subtype", "platform_subtype_id", "platform_version"):
                (soc0 / attr).unlink()
            (soc0 / "soc_id").write_text("639\n")
            empty_persist = root / "empty_persist"
            empty_persist.mkdir()
            blob = fx.build_sensor_pack(
                rom,
                empty_persist,
                soc0,
                allow_missing_persist=True,
                soc0_defaults=fx.TB378FC_SOC0_DEFAULTS,
            )
            self.assertTrue(blob.startswith(b"SSCPACK1"))
            out = root / "sm8750-sensors.pack"
            out.write_bytes(blob)
            self.assertTrue(firmware.check_sensor_pack(out)["ok"])
            self.assertIn(b"/vendor/etc/sensors/sns_reg_config", blob)
            self.assertIn(b"/vendor/etc/sensors/config/json.lst", blob)
            self.assertIn(b"/sys/devices/soc0/hw_platform", blob)
            self.assertIn(b"/sys/devices/soc0/soc_id", blob)
            self.assertIn(b"QRD\n", blob)
            self.assertNotIn(b"/mnt/vendor/persist/sensors/registry", blob)


class ExtractFirmwareTests(unittest.TestCase):
    def test_extract_13_files_and_sensors_with_fake_debugfs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            modem = root / "NON-HLOS.bin"
            modem.write_bytes(build_fat16(REAL_MODEM_FILES))
            vendor = root / "vendor.img"
            vendor.write_bytes(b"\x00" * 512)
            runner = FakeDebugfs(VENDOR_FILES, SENSOR_TREE)
            out = root / "fw-out"
            res = fx.extract_firmware(modem, vendor, out, runner=runner)
            self.assertEqual(len(res["files"]), 13)
            self.assertEqual(res["sensors"], 3)  # sns_reg_config + json.lst + sub/extra.json
            for rel in fx.NON_HLOS_MAP:
                self.assertTrue((out / rel).is_file(), rel)
            for rel in fx.VENDOR_MAP:
                self.assertTrue((out / rel).is_file(), rel)
            self.assertEqual((out / "Adreno830/gen80000_zap.mbn").read_bytes(), VENDOR_FILES["/firmware/gen80000_zap.mbn"])
            self.assertEqual((out / "sensors/sns_reg_config").read_bytes(), SENSOR_TREE["sns_reg_config"])
            self.assertTrue((out / "sensors/config/sub/extra.json").is_file())
            # six FAT reads + seven dumps + rdump happened via the injected runner only
            dumps = [c for c in runner.calls if c[2].startswith("dump /firmware/")]
            self.assertEqual(len(dumps), 7)

            # pairing with firmware.verify_dir using a manifest built from the extracted files
            manifest = dict(release="synthetic", files=[
                dict(path=rel, size=len((out / rel).read_bytes()),
                     sha256=[hashlib.sha256((out / rel).read_bytes()).hexdigest()])
                for rel in sorted(list(fx.NON_HLOS_MAP) + list(fx.VENDOR_MAP))])
            report = firmware.verify_dir(out, manifest=manifest)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["ok_count"], 13)
            # Even without persist_image or full Android soc0 sysfs, extract_firmware synthesizes sm8750-sensors.pack
            self.assertTrue(res["sensor_pack"]["ok"])
            pack_path = out / "sm8750-sensors.pack"
            self.assertTrue(firmware.check_sensor_pack(pack_path)["ok"])
            blob = pack_path.read_bytes()
            self.assertIn(b"/vendor/etc/sensors/sns_reg_config", blob)
            self.assertIn(b"/vendor/etc/sensors/config/json.lst", blob)
            self.assertIn(b"/sys/devices/soc0/soc_id", blob)

    def test_debugfs_failure_and_missing_inputs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            modem = root / "NON-HLOS.bin"
            modem.write_bytes(build_fat16(REAL_MODEM_FILES))
            vendor = root / "vendor.img"
            vendor.write_bytes(b"\x00" * 512)
            with self.assertRaises(FileNotFoundError):
                fx.extract_firmware(root / "nope.bin", vendor, root / "o1", runner=FakeDebugfs({}, SENSOR_TREE))
            partial = dict(VENDOR_FILES)
            del partial["/firmware/vpu35_4v.mbn"]
            with self.assertRaises(fx.FirmwareExtractError) as ctx:
                fx.extract_firmware(modem, vendor, root / "o2", runner=FakeDebugfs(partial, SENSOR_TREE))
            self.assertIn("vpu35_4v.mbn", str(ctx.exception))
            bad_sensors = {"sns_reg_config": b"x", "config": {"a.json": b"{}"}}  # no json.lst
            with self.assertRaises(fx.FirmwareExtractError) as ctx:
                fx.extract_firmware(modem, vendor, root / "o3",
                                    runner=FakeDebugfs(VENDOR_FILES, bad_sensors))
            self.assertIn("json.lst", str(ctx.exception))

    def test_pure_python_ext4_reader_and_multi_extent_stream(self):
        """Build a tiny valid ext4 filesystem in RAM, split across two extents, and read files + tree."""
        bs = 4096
        img = bytearray(12 * bs)
        # Superblock at 1024 (block 0): rev 1, 16 inodes per group, inode size 256, extents + filetype
        struct.pack_into("<I", img, 1024 + 0x14, 0)        # s_first_data_block = 0
        struct.pack_into("<I", img, 1024 + 0x18, 2)        # s_log_block_size = 2 -> 4096 B
        struct.pack_into("<I", img, 1024 + 0x20, 64)       # s_blocks_per_group
        struct.pack_into("<I", img, 1024 + 0x28, 16)       # s_inodes_per_group
        struct.pack_into("<I", img, 1024 + 0x4C, 1)        # s_rev_level = 1
        struct.pack_into("<H", img, 1024 + 0x38, 0xEF53)   # s_magic
        struct.pack_into("<H", img, 1024 + 0x58, 256)      # s_inode_size
        struct.pack_into("<I", img, 1024 + 0x60, 0x42)     # INCOMPAT_FILETYPE | INCOMPAT_EXTENTS
        # GDT at block 1 (4096): bg_inode_table_lo = block 2
        struct.pack_into("<I", img, bs + 8, 2)

        def write_inode(ino: int, mode: int, size: int, phys_blk: int) -> None:
            off = 2 * bs + (ino - 1) * 256
            struct.pack_into("<H", img, off + 0x00, mode)
            struct.pack_into("<I", img, off + 0x04, size)
            struct.pack_into("<I", img, off + 0x20, fx.EXT4_EXTENTS_FL)
            # extent header (magic 0xF30A, entries=1, max=4, depth=0) + extent (logical=0, len=1, phys=phys_blk)
            struct.pack_into("<HHHHI", img, off + 0x28, 0xF30A, 1, 4, 0, 0)
            struct.pack_into("<IHHI", img, off + 0x28 + 12, 0, 1, 0, phys_blk)

        def write_dir(blk: int, entries: list[tuple[int, str, int]]) -> None:
            pos = blk * bs
            for idx, (ino, name, ftype) in enumerate(entries):
                nb = name.encode("utf-8")
                rec_len = (bs - (pos - blk * bs)) if idx + 1 == len(entries) else ((8 + len(nb) + 3) & ~3)
                struct.pack_into("<IHBB", img, pos, ino, rec_len, len(nb), ftype)
                img[pos + 8:pos + 8 + len(nb)] = nb
                pos += rec_len

        payload = b"HELLO_EXT4_MULTI_EXTENT"
        # ino 2 = root dir (blk 4), ino 3 = firmware dir (blk 5), ino 4 = hello.bin (blk 6)
        write_inode(2, 0o040755, bs, 4)
        write_dir(4, [(2, ".", 2), (2, "..", 2), (3, "firmware", 2)])
        write_inode(3, 0o040755, bs, 5)
        write_dir(5, [(3, ".", 2), (2, "..", 2), (4, "hello.bin", 1)])
        write_inode(4, 0o100644, len(payload), 6)
        img[6 * bs:6 * bs + len(payload)] = payload

        with tempfile.TemporaryDirectory() as td:
            super_path = Path(td) / "super.bin"
            # Place first 20 KiB at offset 8192 and remaining tail at offset 65536 (split across 2 extents!)
            split = 5 * bs
            backing = bytearray(65536 + len(img))
            backing[8192:8192 + split] = img[:split]
            backing[65536:65536 + (len(img) - split)] = img[split:]
            super_path.write_bytes(bytes(backing))
            with fx.Ext4Reader(super_path, extents=[(8192, split), (65536, len(img) - split)]) as reader:
                self.assertEqual(reader.read_file("/firmware/hello.bin"), payload)


if __name__ == "__main__":
    unittest.main()
