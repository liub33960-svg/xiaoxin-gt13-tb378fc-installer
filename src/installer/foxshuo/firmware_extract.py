# SPDX-License-Identifier: BSD-2-Clause-Patent
"""On-tablet extraction of TB378FC stock firmware blobs + sensor configuration + sensor pack.

Ported from `stage4/voiddel_26c91/tools/extract-zuxos-fw.py` (BSD-2-Clause-Patent) and
`stage4/voiddel_26c91/drivers/soc/sensors/make-erhai-sensor-pack.py`
(BSD-2-Clause-Patent, Copyright (c) 2026 UniXNU contributors and Leo Zhang).

Sources (as shipped by the user's own device / ZUXOS; never redistributed):
  * modem image (FAT16/32: NON-HLOS.bin or the modem partition) -> WCN7860/*  (6 files)
  * vendor image (ext4: super's vendor_a or the vendor partition) -> Adreno830/*, Sm8750Video/*,
    audio/aw882xx_acf.bin, novatek/novatek_ts_fw.bin (7 files) and /etc/sensors/{sns_reg_config,config/**}
  * persist tree (sensors/registry + media/aw_cali*.bin) and the SoC attributes (soc0) feed
    `build_sensor_pack()` -> sm8750-sensors.pack (SSCPACK1).

Everything here is pure Python except the ext4 reads, which call `debugfs` (e2fsprogs, inside
installer.img) through an injectable runner so the logic can be verified without a device.
After extraction run `firmware.verify_dir(out, allow_unlisted=...)` against the multi-version
digest whitelist in resources/firmware/tb378fc.toml.
"""
from __future__ import annotations

import struct
from pathlib import Path, PurePosixPath

DEFAULT_DEBUGFS = "debugfs"

# modem image (FAT) -> relative output path
NON_HLOS_MAP = {
    "WCN7860/amss20.bin": "image/peach/amss20.bin",
    "WCN7860/phy_ucode20.elf": "image/peach/phy_ucode20.elf",
    "WCN7860/aux_ucode20.elf": "image/peach/aux_ucode20.elf",
    "WCN7860/regdb.bin": "image/peach/regdb.bin",
    "WCN7860/qdss_trace_config_v2.cfg": "image/peach/qdss_trace_config_v2.cfg",
    "WCN7860/bdwlan.elf": "image/peach/bdwlan.elf",
}

# vendor image (ext4) path -> relative output path
VENDOR_MAP = {
    "Adreno830/gen80000_gmu.bin": "/firmware/gen80000_gmu.bin",
    "Adreno830/gen80000_sqe.fw": "/firmware/gen80000_sqe.fw",
    "Adreno830/gen80000_aqe.fw": "/firmware/gen80000_aqe.fw",
    "Adreno830/gen80000_zap.mbn": "/firmware/gen80000_zap.mbn",
    "Sm8750Video/vpu35_4v.mbn": "/firmware/vpu35_4v.mbn",
    "audio/aw882xx_acf.bin": "/firmware/aw882xx_acf.bin",
    "novatek/novatek_ts_fw.bin": "/firmware/novatek_ts_fw.bin",
}

SENSOR_SOC_ATTRS = ("hw_platform", "platform_subtype", "platform_subtype_id", "platform_version",
                    "soc_id", "revision")
SENSOR_PACK_MAGIC = b"SSCPACK1"
MAX_PACK = 4 << 20
MAX_ENTRIES = 8192
MAX_NAMES = 0x100000


class FirmwareExtractError(RuntimeError):
    pass


# ---------------------------------------------------------------------------------------------
# FAT16/FAT32 reader (read-only, LFN support) for the modem image
# ---------------------------------------------------------------------------------------------

class FatReader:
    """Minimal read-only FAT16/FAT32 reader with LFN support for Qualcomm modem images."""

    def __init__(self, image):
        self.image = Path(image)
        self.f = self.image.open("rb")
        try:
            self._parse_bpb()
        except Exception:
            self.f.close()
            raise

    def _parse_bpb(self) -> None:
        bpb = self.f.read(512)
        if len(bpb) < 512 or bpb[510:512] != b"\x55\xaa":
            raise ValueError(f"{self.image}: not a valid FAT boot sector")
        self.bps = struct.unpack_from("<H", bpb, 11)[0]
        self.spc = bpb[13]
        self.reserved = struct.unpack_from("<H", bpb, 14)[0]
        self.num_fats = bpb[16]
        self.root_entries = struct.unpack_from("<H", bpb, 17)[0]
        tot16 = struct.unpack_from("<H", bpb, 19)[0]
        fat16 = struct.unpack_from("<H", bpb, 22)[0]
        tot32 = struct.unpack_from("<I", bpb, 32)[0]
        fat32 = struct.unpack_from("<I", bpb, 36)[0]
        self.root_cluster = struct.unpack_from("<I", bpb, 44)[0]
        self.fat_sectors = fat16 if fat16 else fat32
        self.total_sectors = tot16 if tot16 else tot32
        if self.bps not in (512, 1024, 2048, 4096) or self.spc == 0 or self.fat_sectors == 0:
            raise ValueError(f"{self.image}: implausible FAT geometry")
        self.fat_off = self.reserved * self.bps
        self.root_dir_sectors = ((self.root_entries * 32) + (self.bps - 1)) // self.bps
        self.first_data_sector = self.reserved + (self.num_fats * self.fat_sectors) + self.root_dir_sectors
        data_sectors = self.total_sectors - self.first_data_sector
        cluster_count = data_sectors // self.spc
        self.is_fat32 = (fat16 == 0) or (cluster_count >= 65525)
        self.cluster_size = self.bps * self.spc
        self.f.seek(self.fat_off)
        self.fat = self.f.read(self.fat_sectors * self.bps)

    def close(self) -> None:
        self.f.close()

    def __enter__(self) -> "FatReader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _next_cluster(self, clus: int) -> int:
        if self.is_fat32:
            val = struct.unpack_from("<I", self.fat, clus * 4)[0] & 0x0FFFFFFF
            return 0 if val >= 0x0FFFFFF8 else val
        val = struct.unpack_from("<H", self.fat, clus * 2)[0]
        return 0 if val >= 0xFFF8 else val

    def _read_cluster(self, clus: int) -> bytes:
        sector = self.first_data_sector + (clus - 2) * self.spc
        self.f.seek(sector * self.bps)
        return self.f.read(self.cluster_size)

    def _read_chain(self, start: int, max_bytes: int | None = None) -> bytes:
        out = bytearray()
        clus = start
        seen: set[int] = set()
        while clus >= 2 and clus not in seen:
            seen.add(clus)
            out += self._read_cluster(clus)
            if max_bytes is not None and len(out) >= max_bytes:
                return bytes(out[:max_bytes])
            clus = self._next_cluster(clus)
        return bytes(out if max_bytes is None else out[:max_bytes])

    def _parse_dir(self, raw: bytes) -> dict:
        entries: dict[str, tuple[bool, int, int]] = {}
        lfn_parts: dict[int, str] = {}
        for off in range(0, len(raw), 32):
            rec = raw[off:off + 32]
            if len(rec) < 32 or rec[0] == 0x00:
                break
            if rec[0] == 0xE5:
                lfn_parts.clear()
                continue
            attr = rec[11]
            if attr == 0x0F:
                seq = rec[0] & 0x3F
                chars = rec[1:11] + rec[14:26] + rec[28:32]
                text = chars.decode("utf-16le", errors="ignore").split("\x00", 1)[0]
                lfn_parts[seq] = text
                continue
            if attr & 0x08:  # volume label
                lfn_parts.clear()
                continue
            if lfn_parts:
                name = "".join(lfn_parts[k] for k in sorted(lfn_parts))
                lfn_parts.clear()
            else:
                base = rec[0:8].decode("ascii", errors="replace").rstrip()
                ext = rec[8:11].decode("ascii", errors="replace").rstrip()
                name = f"{base}.{ext}" if ext else base
            if name in (".", ".."):
                continue
            hi = struct.unpack_from("<H", rec, 20)[0]
            lo = struct.unpack_from("<H", rec, 26)[0]
            size = struct.unpack_from("<I", rec, 28)[0]
            clus = (hi << 16) | lo
            entries[name.lower()] = (bool(attr & 0x10), clus, size)
        return entries

    def read_file(self, posix_path: str) -> bytes:
        parts = [p.lower() for p in PurePosixPath(posix_path).parts if p not in ("", "/")]
        if self.is_fat32:
            dir_raw = self._read_chain(self.root_cluster)
        else:
            root_off = (self.reserved + self.num_fats * self.fat_sectors) * self.bps
            self.f.seek(root_off)
            dir_raw = self.f.read(self.root_dir_sectors * self.bps)
        for idx, part in enumerate(parts):
            entries = self._parse_dir(dir_raw)
            if part not in entries:
                raise FileNotFoundError(f"FAT path not found: {posix_path} (missing {part!r})")
            is_dir, clus, size = entries[part]
            if idx + 1 == len(parts):
                if is_dir:
                    raise IsADirectoryError(posix_path)
                return self._read_chain(clus, max_bytes=size) if size else b""
            if not is_dir:
                raise NotADirectoryError(part)
            dir_raw = self._read_chain(clus)
        raise FileNotFoundError(posix_path)


# ---------------------------------------------------------------------------------------------
# ext4 files via debugfs (e2fsprogs in installer.img)
# ---------------------------------------------------------------------------------------------

def default_debugfs_runner(argv) -> tuple[int, str]:
    import subprocess
    try:
        proc = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              errors="replace", timeout=600)
    except FileNotFoundError as exc:
        raise FirmwareExtractError(f"debugfs not found ({argv[0]}); e2fsprogs is required") from exc
    return proc.returncode, proc.stdout or ""


def debugfs_dump(vendor_image, remote_path: str, dest: Path, *, runner=None, debugfs=DEFAULT_DEBUGFS) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    run = runner or default_debugfs_runner
    rc, output = run([debugfs, "-R", f"dump {remote_path} {dest}", str(vendor_image)])
    if rc != 0 or not dest.is_file() or dest.stat().st_size == 0:
        raise FirmwareExtractError(f"debugfs dump {remote_path} failed (rc={rc}): {str(output).strip()[-300:]}")


def extract_sensors_tree(vendor_image, out_sensors: Path, *, runner=None,
                         debugfs=DEFAULT_DEBUGFS) -> int:
    """Extract /etc/sensors/{sns_reg_config,config/**} into OUT_SENSORS; returns the file count."""
    run = runner or default_debugfs_runner
    staged = out_sensors
    if staged.exists():
        import shutil
        shutil.rmtree(staged)
    staged.mkdir(parents=True)
    debugfs_dump(vendor_image, "/etc/sensors/sns_reg_config", staged / "sns_reg_config",
                 runner=run, debugfs=debugfs)
    rc, output = run([debugfs, "-R", f"rdump /etc/sensors/config {staged}", str(vendor_image)])
    cfg = staged / "config"
    if rc != 0 or not cfg.is_dir():
        raise FirmwareExtractError(f"debugfs rdump /etc/sensors/config failed (rc={rc}): "
                                   f"{str(output).strip()[-300:]}")
    count = 1
    for path in sorted(cfg.rglob("*")):
        if path.is_symlink():
            raise FirmwareExtractError(f"unexpected symlink in sensor config: {path.relative_to(staged)}")
        if path.is_file():
            count += 1
    json_lst = cfg / "json.lst"
    if not json_lst.is_file() or json_lst.stat().st_size == 0:
        raise FirmwareExtractError("missing required /etc/sensors/config/json.lst in the vendor image")
    return count


# ---------------------------------------------------------------------------------------------
# sensor pack (SSCPACK1) — port of make-erhai-sensor-pack.py pack()
# ---------------------------------------------------------------------------------------------

def _pack_sensor_files(files: dict) -> bytes:
    directories = {"/"}
    for path in files:
        parent = PurePosixPath(path).parent
        while str(parent) != "/":
            directories.add(str(parent))
            parent = parent.parent
    clash = directories & set(files)
    if clash:
        raise FirmwareExtractError("both a file and a directory: " + ", ".join(sorted(clash)))
    names = sorted(directories | set(files), key=lambda text: text.encode())
    if len(names) > MAX_ENTRIES:
        raise FirmwareExtractError(f"{len(names)} entries, the kernel takes {MAX_ENTRIES}")
    area, offsets = b"", {}
    for name in names:
        encoded = name.encode()
        if len(encoded) >= 256:
            raise FirmwareExtractError(f"path too long: {name}")
        offsets[name] = len(area)
        area += encoded + b"\0"
    if len(area) > MAX_NAMES:
        raise FirmwareExtractError(f"{len(area)} bytes of names, the kernel takes {MAX_NAMES}")
    at = 32 + 24 * len(names) + len(area)
    table, data = b"", []
    for name in names:
        if name in directories:
            table += struct.pack("<QQII", 0, 0, offsets[name], 1)
        else:
            body = files[name]
            table += struct.pack("<QQII", at, len(body), offsets[name], 0)
            data.append(body)
            at += len(body)
    head = table + area
    header = b"SSCPACK1" + struct.pack("<IIQII", len(names), len(area), at, sum(head) & 0xFFFFFFFF, 0)
    blob = header + head + b"".join(data)
    if len(blob) > MAX_PACK:
        raise FirmwareExtractError(f"sensor pack exceeds the loader's 4 MiB limit ({len(blob)} bytes)")
    return blob


def _regular(path: Path, label: str = "") -> bytes:
    if path.is_symlink() or not path.is_file():
        raise FirmwareExtractError(f"expected a regular file: {path}{(' (' + label + ')') if label else ''}")
    return path.read_bytes()


def _add_tree(files: dict, root: Path, prefix: str) -> int:
    if root.is_symlink() or not root.is_dir():
        raise FirmwareExtractError(f"expected an input directory: {root}")
    count = 0
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise FirmwareExtractError(f"symlinks are not accepted in sensor inputs: {path}")
        if path.is_file():
            files[prefix + "/" + path.relative_to(root).as_posix()] = _regular(path)
            count += 1
    if not count:
        raise FirmwareExtractError(f"empty sensor input directory: {root}")
    return count


def build_sensor_pack(rom_config_dir, persist_dir, soc0_dir) -> bytes:
    """Build sm8750-sensors.pack (SSCPACK1) from the vendor sensor config, persist and soc0 trees."""
    rom = Path(rom_config_dir)
    persist = Path(persist_dir)
    soc0 = Path(soc0_dir)
    files: dict[str, bytes] = {
        "/vendor/etc/sensors/sns_reg_config": _regular(rom / "sns_reg_config", "sensor config"),
    }
    _add_tree(files, rom / "config", "/vendor/etc/sensors/config")
    if "/vendor/etc/sensors/config/json.lst" not in files:
        raise FirmwareExtractError("missing sensor configuration list json.lst")
    registry = persist / "sensors" / "registry"
    if registry.is_symlink() or not registry.is_dir():
        raise FirmwareExtractError(f"persist sensor registry not found: {registry}")
    prefix = "/mnt/vendor/persist/sensors/registry"
    _add_tree(files, registry / "registry", prefix + "/registry")
    for name in ("sns_reg_version", "parsed_file_list.csv", "file1", "file2"):
        if (registry / name).is_file():
            files[prefix + "/" + name] = _regular(registry / name)
    media = persist / "media"
    if media.is_dir():
        for path in sorted(media.glob("aw_cali*.bin")):
            files["/mnt/vendor/persist/media/" + path.name] = _regular(path)
    for name in SENSOR_SOC_ATTRS:
        files["/sys/devices/soc0/" + name] = _regular(soc0 / name, "soc0 attribute")
    return _pack_sensor_files(files)


# ---------------------------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------------------------

def extract_firmware(modem_image, vendor_image, out_dir, *, runner=None, debugfs=DEFAULT_DEBUGFS,
                     sensors: bool = True) -> dict:
    """Extract the 13 stock blobs (+ the sensor config tree) from local modem/vendor images."""
    modem_image, vendor_image, out_dir = Path(modem_image), Path(vendor_image), Path(out_dir)
    if not modem_image.is_file():
        raise FileNotFoundError(f"missing modem image: {modem_image}")
    if not vendor_image.is_file():
        raise FileNotFoundError(f"missing vendor image: {vendor_image}")
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    with FatReader(modem_image) as fat:
        for rel, fat_path in NON_HLOS_MAP.items():
            dest = out_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(fat.read_file(fat_path))
            written.append(rel)
    for rel, remote in VENDOR_MAP.items():
        debugfs_dump(vendor_image, remote, out_dir / rel, runner=runner, debugfs=debugfs)
        written.append(rel)
    sensor_files = 0
    if sensors:
        sensor_files = extract_sensors_tree(vendor_image, out_dir / "sensors", runner=runner,
                                           debugfs=debugfs)
    return dict(out_dir=str(out_dir), files=written, sensors=sensor_files)
