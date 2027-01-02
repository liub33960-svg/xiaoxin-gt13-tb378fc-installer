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

import bisect
import stat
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
# Fallback Qualcomm soc0 attributes for Lenovo TB378FC (SM8750P) when running under a mainline
# Linux ramdisk kernel whose /sys/devices/soc0 lacks Android downstream sysfs nodes.
TB378FC_SOC0_DEFAULTS: dict[str, bytes] = {
    "hw_platform": b"QRD\n",
    "platform_subtype": b"Unknown\n",
    "platform_subtype_id": b"0\n",
    "platform_version": b"131072\n",
    "soc_id": b"639\n",
    "revision": b"2.0\n",
}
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
# ext4 files via pure-Python reader (supports regular files, block devs & multi-extent super)
# with debugfs fallback for legacy/mock runners
# ---------------------------------------------------------------------------------------------

EXT4_MAGIC = 0xEF53
EXT4_EXTENTS_FL = 0x80000
EXT4_EXTENT_MAGIC = 0xF30A
EXT4_INCOMPAT_FILETYPE = 0x02
EXT4_INCOMPAT_64BIT = 0x80


def _is_readable_source(path: Path) -> bool:
    try:
        st = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) or stat.S_ISBLK(st.st_mode)


class _ExtentStream:
    """Read-only virtual byte stream backed by sequential extents on a file/block device."""

    def __init__(self, image_path, extents: list[tuple[int, int]] | None = None):
        self.path = Path(image_path)
        self.f = self.path.open("rb")
        if extents is not None:
            norm: list[tuple[int, int]] = []
            for off, size in extents:
                off_i, size_i = int(off), int(size)
                if off_i < 0 or size_i <= 0:
                    self.f.close()
                    raise FirmwareExtractError(f"invalid extent ({off_i}, {size_i}) on {self.path}")
                norm.append((off_i, size_i))
            if not norm:
                self.f.close()
                raise FirmwareExtractError(f"empty extent list for {self.path}")
            self.extents = norm
            self._vstarts = []
            acc = 0
            for _off, sz in norm:
                self._vstarts.append(acc)
                acc += sz
            self.total_size = acc
        else:
            self.extents = None
            self._vstarts = [0]
            self.f.seek(0, 2)
            self.total_size = self.f.tell()

    def close(self) -> None:
        self.f.close()

    def __enter__(self) -> "_ExtentStream":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def pread(self, pos: int, length: int) -> bytes:
        if pos < 0 or length <= 0:
            return b""
        if self.extents is None:
            self.f.seek(pos)
            return self.f.read(length)
        if pos >= self.total_size:
            return b""
        remain = min(length, self.total_size - pos)
        out = bytearray()
        cur = pos
        while remain > 0:
            idx = bisect.bisect_right(self._vstarts, cur) - 1
            if idx < 0 or idx >= len(self.extents):
                break
            ext_off, ext_len = self.extents[idx]
            within = cur - self._vstarts[idx]
            take = min(remain, ext_len - within)
            if take <= 0:
                break
            self.f.seek(ext_off + within)
            chunk = self.f.read(take)
            out += chunk
            if len(chunk) < take:
                break
            cur += take
            remain -= take
        return bytes(out)


class Ext4Reader:
    """Minimal read-only pure-Python ext2/ext3/ext4 reader supporting extents & multi-extent super."""

    def __init__(self, image_path, *, extents: list[tuple[int, int]] | None = None):
        self.image = Path(image_path)
        self.stream = _ExtentStream(image_path, extents=extents)
        try:
            self._parse_super()
        except Exception:
            self.stream.close()
            raise

    @classmethod
    def can_open(cls, image_path, *, extents: list[tuple[int, int]] | None = None) -> bool:
        try:
            with cls(image_path, extents=extents):
                return True
        except Exception:
            return False

    def close(self) -> None:
        self.stream.close()

    def __enter__(self) -> "Ext4Reader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _parse_super(self) -> None:
        sb = self.stream.pread(1024, 1024)
        if len(sb) < 1024:
            raise FirmwareExtractError(f"{self.image}: short read reading ext4 superblock")
        magic = struct.unpack_from("<H", sb, 0x38)[0]
        if magic != EXT4_MAGIC:
            raise FirmwareExtractError(f"{self.image}: bad ext4 magic 0x{magic:04x}")
        log_blk = struct.unpack_from("<I", sb, 0x18)[0]
        if log_blk > 6:
            raise FirmwareExtractError(f"{self.image}: implausible ext4 block size log={log_blk}")
        self.block_size = 1024 << log_blk
        self.first_data_block = struct.unpack_from("<I", sb, 0x14)[0]
        self.inodes_per_group = struct.unpack_from("<I", sb, 0x28)[0]
        self.rev_level = struct.unpack_from("<I", sb, 0x4C)[0]
        self.inode_size = struct.unpack_from("<H", sb, 0x58)[0] if self.rev_level >= 1 else 128
        incompat = struct.unpack_from("<I", sb, 0x60)[0]
        desc_size = struct.unpack_from("<H", sb, 0xFE)[0]
        self.is_64bit = bool(incompat & EXT4_INCOMPAT_64BIT)
        self.has_filetype = bool(incompat & EXT4_INCOMPAT_FILETYPE)
        self.desc_size = max(32, desc_size) if (self.is_64bit and desc_size >= 64) else 32
        if not self.inodes_per_group or self.inode_size < 128:
            raise FirmwareExtractError(f"{self.image}: invalid ext4 superblock geometry")
        self.gdt_offset = (self.first_data_block + 1) * self.block_size

    def _read_inode(self, ino: int) -> tuple[int, int, int, bytes]:
        if ino <= 0:
            raise FirmwareExtractError(f"invalid ext4 inode number {ino}")
        bg = (ino - 1) // self.inodes_per_group
        idx = (ino - 1) % self.inodes_per_group
        gd = self.stream.pread(self.gdt_offset + bg * self.desc_size, self.desc_size)
        if len(gd) < 32:
            raise FirmwareExtractError(f"truncated group descriptor {bg} in {self.image}")
        itable_lo = struct.unpack_from("<I", gd, 8)[0]
        itable_hi = struct.unpack_from("<I", gd, 40)[0] if (self.desc_size >= 64 and self.is_64bit) else 0
        itable = itable_lo | (itable_hi << 32)
        raw = self.stream.pread(itable * self.block_size + idx * self.inode_size, self.inode_size)
        if len(raw) < 128:
            raise FirmwareExtractError(f"truncated inode {ino} in {self.image}")
        mode = struct.unpack_from("<H", raw, 0x00)[0]
        size_lo = struct.unpack_from("<I", raw, 0x04)[0]
        flags = struct.unpack_from("<I", raw, 0x20)[0]
        size_hi = struct.unpack_from("<I", raw, 0x6C)[0] if stat.S_ISREG(mode) else 0
        size = size_lo | (size_hi << 32)
        return mode, size, flags, raw[0x28:0x64]

    def _extent_runs(self, node_bytes: bytes, runs: list[tuple[int, int, int]]) -> None:
        eh_magic, eh_entries, _eh_max, eh_depth, _eh_gen = struct.unpack_from("<HHHHI", node_bytes, 0)
        if eh_magic != EXT4_EXTENT_MAGIC:
            raise FirmwareExtractError(f"corrupt ext4 extent header magic 0x{eh_magic:04x}")
        for i in range(eh_entries):
            off = 12 + i * 12
            if off + 12 > len(node_bytes):
                raise FirmwareExtractError("truncated ext4 extent entry")
            if eh_depth == 0:
                ee_block, ee_len, ee_start_hi, ee_start_lo = struct.unpack_from("<IHHI", node_bytes, off)
                phys = ee_start_lo | (ee_start_hi << 32)
                if ee_len > 32768:
                    runs.append((ee_block, ee_len - 32768, 0))  # unwritten = zeros
                else:
                    runs.append((ee_block, ee_len, phys))
            else:
                _ei_block, ei_leaf_lo, ei_leaf_hi, _unused = struct.unpack_from("<IIHH", node_bytes, off)
                child = ei_leaf_lo | (ei_leaf_hi << 32)
                child_bytes = self.stream.pread(child * self.block_size, self.block_size)
                self._extent_runs(child_bytes, runs)

    def _read_indirect(self, blk: int, level: int, remaining_blocks: int, out_blocks: list[int]) -> None:
        if len(out_blocks) >= remaining_blocks:
            return
        if blk == 0:
            step = (self.block_size // 4) ** level
            take = min(step, remaining_blocks - len(out_blocks))
            out_blocks.extend([0] * take)
            return
        raw = self.stream.pread(blk * self.block_size, self.block_size)
        ptrs = struct.unpack_from(f"<{self.block_size // 4}I", raw, 0)
        for p in ptrs:
            if len(out_blocks) >= remaining_blocks:
                break
            if level == 1:
                out_blocks.append(p)
            else:
                self._read_indirect(p, level - 1, remaining_blocks, out_blocks)

    def _read_data(self, size: int, flags: int, i_block: bytes) -> bytes:
        if size == 0:
            return b""
        num_blocks = (size + self.block_size - 1) // self.block_size
        out = bytearray(num_blocks * self.block_size)
        if flags & EXT4_EXTENTS_FL:
            runs: list[tuple[int, int, int]] = []
            self._extent_runs(i_block, runs)
            for ee_block, ee_len, phys in runs:
                if phys == 0 or ee_block >= num_blocks:
                    continue
                cnt = min(ee_len, num_blocks - ee_block)
                chunk = self.stream.pread(phys * self.block_size, cnt * self.block_size)
                dst = ee_block * self.block_size
                out[dst:dst + len(chunk)] = chunk
        else:
            ptrs = list(struct.unpack_from("<15I", i_block, 0))
            blocks: list[int] = list(ptrs[:12])[:num_blocks]
            if len(blocks) < num_blocks:
                self._read_indirect(ptrs[12], 1, num_blocks, blocks)
            if len(blocks) < num_blocks:
                self._read_indirect(ptrs[13], 2, num_blocks, blocks)
            if len(blocks) < num_blocks:
                self._read_indirect(ptrs[14], 3, num_blocks, blocks)
            for idx, phys in enumerate(blocks):
                if phys:
                    chunk = self.stream.pread(phys * self.block_size, self.block_size)
                    dst = idx * self.block_size
                    out[dst:dst + len(chunk)] = chunk
        return bytes(out[:size])

    def _iter_dir(self, ino: int) -> list[tuple[int, str, int]]:
        mode, size, flags, i_block = self._read_inode(ino)
        if not stat.S_ISDIR(mode):
            raise FirmwareExtractError(f"inode {ino} is not a directory")
        data = self._read_data(size, flags, i_block)
        entries: list[tuple[int, str, int]] = []
        for blk_start in range(0, len(data), self.block_size):
            blk = data[blk_start:blk_start + self.block_size]
            pos = 0
            while pos + 8 <= len(blk):
                d_ino, rec_len = struct.unpack_from("<IH", blk, pos)
                if rec_len < 8 or pos + rec_len > len(blk):
                    break
                if self.has_filetype:
                    name_len = blk[pos + 6]
                    ftype = blk[pos + 7]
                else:
                    name_len = blk[pos + 6] | (blk[pos + 7] << 8)
                    ftype = 0
                if d_ino != 0 and name_len > 0 and ftype != 0xDE and 8 + name_len <= rec_len:
                    name = blk[pos + 8:pos + 8 + name_len].decode("utf-8", "replace")
                    if name not in (".", ".."):
                        entries.append((d_ino, name, ftype))
                pos += rec_len
        return entries

    def _lookup(self, posix_path: str) -> tuple[int, int, int, int, bytes]:
        parts = [p for p in PurePosixPath(posix_path).parts if p not in ("", "/")]
        cur = 2  # EXT4_ROOT_INO
        for part in parts:
            children = {name: d_ino for d_ino, name, _ft in self._iter_dir(cur)}
            if part not in children:
                raise FirmwareExtractError(f"ext4 path not found: {posix_path} (missing {part!r})")
            cur = children[part]
        return (cur, *self._read_inode(cur))

    def read_file(self, posix_path: str) -> bytes:
        _ino, mode, size, flags, i_block = self._lookup(posix_path)
        if not stat.S_ISREG(mode):
            raise FirmwareExtractError(f"expected regular file at {posix_path} (mode=0o{mode:o})")
        return self._read_data(size, flags, i_block)

    def dump_tree(self, posix_path: str, dest_dir: Path) -> int:
        root_ino, mode, _sz, _fl, _ib = self._lookup(posix_path)
        if not stat.S_ISDIR(mode):
            raise FirmwareExtractError(f"expected directory at {posix_path}")
        dest_dir.mkdir(parents=True, exist_ok=True)
        count = 0
        stack = [(root_ino, dest_dir, posix_path)]
        while stack:
            dir_ino, local_dir, cur_posix = stack.pop()
            for child_ino, name, _ft in self._iter_dir(dir_ino):
                if "/" in name or name in ("", ".", ".."):
                    continue
                c_mode, c_size, c_flags, c_iblock = self._read_inode(child_ino)
                child_posix = f"{cur_posix.rstrip('/')}/{name}"
                local_path = local_dir / name
                if stat.S_ISLNK(c_mode):
                    raise FirmwareExtractError(f"unexpected symlink in sensor config: {child_posix}")
                if stat.S_ISDIR(c_mode):
                    local_path.mkdir(parents=True, exist_ok=True)
                    stack.append((child_ino, local_path, child_posix))
                elif stat.S_ISREG(c_mode):
                    local_path.write_bytes(self._read_data(c_size, c_flags, c_iblock))
                    count += 1
        return count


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


def _read_soc0_attr(soc0: Path, name: str, defaults: dict[str, bytes] | None) -> tuple[bytes, bool]:
    path = soc0 / name
    if not path.is_symlink() and path.is_file():
        data = path.read_bytes()
        if data:
            return data, False
    if defaults is not None and name in defaults:
        return defaults[name], True
    raise FirmwareExtractError(f"expected a regular file: {path} (soc0 attribute)")


def build_sensor_pack(rom_config_dir, persist_dir, soc0_dir, *,
                      allow_missing_persist: bool = False,
                      soc0_defaults: dict[str, bytes] | None = None) -> bytes:
    """Build sm8750-sensors.pack (SSCPACK1) from the vendor sensor config, persist and soc0 trees."""
    rom = Path(rom_config_dir)
    persist = Path(persist_dir) if persist_dir is not None else None
    soc0 = Path(soc0_dir)
    files: dict[str, bytes] = {
        "/vendor/etc/sensors/sns_reg_config": _regular(rom / "sns_reg_config", "sensor config"),
    }
    _add_tree(files, rom / "config", "/vendor/etc/sensors/config")
    if "/vendor/etc/sensors/config/json.lst" not in files:
        raise FirmwareExtractError("missing sensor configuration list json.lst")
    registry = persist / "sensors" / "registry" if persist is not None else None
    if registry is not None and not registry.is_symlink() and (registry / "registry").is_dir():
        prefix = "/mnt/vendor/persist/sensors/registry"
        _add_tree(files, registry / "registry", prefix + "/registry")
        for name in ("sns_reg_version", "parsed_file_list.csv", "file1", "file2"):
            if (registry / name).is_file():
                files[prefix + "/" + name] = _regular(registry / name)
    elif not allow_missing_persist:
        raise FirmwareExtractError(f"persist sensor registry not found: {registry}")
    media = persist / "media" if persist is not None else None
    if media is not None and media.is_dir():
        for path in sorted(media.glob("aw_cali*.bin")):
            files["/mnt/vendor/persist/media/" + path.name] = _regular(path)
    for name in SENSOR_SOC_ATTRS:
        files["/sys/devices/soc0/" + name], _used_default = _read_soc0_attr(soc0, name, soc0_defaults)
    return _pack_sensor_files(files)


def _synthesize_tablet_sensor_pack(sensors_dir: Path, out_pack: Path, persist_image=None,
                                   soc0_dir=None) -> dict:
    """Synthesize sm8750-sensors.pack using persist when readable and TB378FC soc0 fallbacks."""
    import tempfile
    soc0 = Path(soc0_dir or "/sys/devices/soc0")
    soc0_fallback = [
        name for name in SENSOR_SOC_ATTRS
        if (soc0 / name).is_symlink() or not (soc0 / name).is_file() or not (soc0 / name).read_bytes()
    ]
    has_persist_registry = False
    persist_note = "absent"
    with tempfile.TemporaryDirectory(prefix="foxshuo_persist_") as td:
        p_dir = Path(td)
        if persist_image is not None and _is_readable_source(Path(persist_image)):
            try:
                with Ext4Reader(persist_image) as pext:
                    try:
                        cnt = pext.dump_tree("/sensors/registry", p_dir / "sensors" / "registry")
                        has_persist_registry = cnt > 0 and (p_dir / "sensors" / "registry" / "registry").is_dir()
                        persist_note = "ok" if has_persist_registry else "empty_registry"
                    except FirmwareExtractError:
                        persist_note = "no_registry"
                    media_dir = p_dir / "media"
                    media_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        media_entries = pext._iter_dir(pext._lookup("/media")[0])
                    except FirmwareExtractError:
                        media_entries = []
                    for _ino, name, _ft in media_entries:
                        if name.startswith("aw_cali") and name.endswith(".bin"):
                            (media_dir / name).write_bytes(pext.read_file(f"/media/{name}"))
            except Exception as exc:
                persist_note = f"read_error:{exc}"
        pack_bytes = build_sensor_pack(
            sensors_dir,
            p_dir,
            soc0,
            allow_missing_persist=True,
            soc0_defaults=TB378FC_SOC0_DEFAULTS,
        )
    out_pack.write_bytes(pack_bytes)
    return dict(
        ok=True,
        bytes=len(pack_bytes),
        has_persist_registry=has_persist_registry,
        persist_status=persist_note,
        soc0_fallback=soc0_fallback,
    )


# ---------------------------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------------------------

def extract_firmware(modem_image, vendor_image, out_dir, *, runner=None, debugfs=DEFAULT_DEBUGFS,
                     sensors: bool = True, vendor_extents=None, allow_unlisted: bool = False,
                     verify: bool = False, persist_image=None, soc0_dir=None) -> dict:
    """Extract the 13 stock blobs (+ the sensor config tree) from local modem/vendor images.

    Supports plain files, Linux block devices (`/dev/sde6`), and multi-extent logical partitions
    inside Android `super` when `vendor_extents=[(offset, length), ...]` is provided.
    """
    modem_image, vendor_image, out_dir = Path(modem_image), Path(vendor_image), Path(out_dir)
    if not _is_readable_source(modem_image):
        raise FileNotFoundError(f"missing modem image: {modem_image}")
    if not _is_readable_source(vendor_image):
        raise FileNotFoundError(f"missing vendor image: {vendor_image}")
    ext_list = [(int(o), int(s)) for o, s in vendor_extents] if vendor_extents else None
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    with FatReader(modem_image) as fat:
        for rel, fat_path in NON_HLOS_MAP.items():
            dest = out_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(fat.read_file(fat_path))
            written.append(rel)

    use_python_ext4 = ext_list is not None or (runner is None and Ext4Reader.can_open(vendor_image))
    if use_python_ext4:
        with Ext4Reader(vendor_image, extents=ext_list) as ext4:
            for rel, remote in VENDOR_MAP.items():
                dest = out_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                data = ext4.read_file(remote)
                if not data:
                    raise FirmwareExtractError(f"empty firmware file in vendor ext4: {remote}")
                dest.write_bytes(data)
                written.append(rel)
            sensor_files = 0
            if sensors:
                import shutil
                staged = out_dir / "sensors"
                if staged.exists():
                    shutil.rmtree(staged)
                staged.mkdir(parents=True)
                sns_cfg = ext4.read_file("/etc/sensors/sns_reg_config")
                if not sns_cfg:
                    raise FirmwareExtractError("empty /etc/sensors/sns_reg_config in vendor ext4")
                (staged / "sns_reg_config").write_bytes(sns_cfg)
                sensor_files = 1 + ext4.dump_tree("/etc/sensors/config", staged / "config")
                json_lst = staged / "config" / "json.lst"
                if not json_lst.is_file() or json_lst.stat().st_size == 0:
                    raise FirmwareExtractError("missing required /etc/sensors/config/json.lst in the vendor image")
    else:
        for rel, remote in VENDOR_MAP.items():
            debugfs_dump(vendor_image, remote, out_dir / rel, runner=runner, debugfs=debugfs)
            written.append(rel)
        sensor_files = 0
        if sensors:
            sensor_files = extract_sensors_tree(vendor_image, out_dir / "sensors", runner=runner,
                                               debugfs=debugfs)

    sensor_pack_info: dict | None = None
    if sensors:
        sensor_pack_info = _synthesize_tablet_sensor_pack(
            out_dir / "sensors",
            out_dir / "sm8750-sensors.pack",
            persist_image=persist_image,
            soc0_dir=soc0_dir,
        )

    summary = dict(out_dir=str(out_dir), files=written, sensors=sensor_files)
    if sensor_pack_info is not None:
        summary["sensor_pack"] = sensor_pack_info
    if verify:
        from . import firmware as fw_mod
        report = fw_mod.verify_dir(out_dir, allow_unlisted=allow_unlisted)
        if not report["ok"]:
            bad = [f"{r['path']}:{r['status']}({r['detail']})" for r in report["files"] if r["status"] not in ("ok", "unlisted")]
            raise FirmwareExtractError("extracted firmware verification failed: " + "; ".join(bad[:6]))
        summary["verify"] = dict(ok=report["ok"], release=report["release"],
                                 ok_count=report["ok_count"], unlisted=report["unlisted"])
    return summary
