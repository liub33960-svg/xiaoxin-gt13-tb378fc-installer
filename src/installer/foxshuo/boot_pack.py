# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Pure-Python TB378FC dual-boot boot_a synthesizer (no template, no avbtool, no mkbootimg).

Layout of the 96 MiB (100,663,296 B) boot_a produced here.  Offsets are file offsets; the kernel
offsets inside the parentheses are relative to the ARM64 Image base (file offset 0x1000):

  0x0000000  Android v4 boot header (4 KiB page copied from the stock .278 boot_a, kernel_size patched)
  0x0001000  stock Lenovo/Android ARM64 Image (36,456,960 B) copied verbatim except two words:
               +0x04  code1  -> `b stage0` (imm26 branch to 0x2360000)
               +0x10  image_size (u64) -> the partition size (0x6000000), as in the verified image
  0x02361000 stage0_bento_zhiyu.bin (at kernel offset 0x2360000): blitted UI + boot menu;
             its 208-byte metadata block at blob+0x90 is filled in by this module
  0x02363000 menu_macos.rgb565     (kernel offset 0x2362000, 1752x1095 RGB565 = 3,836,880 B)
  0x0270c000 menu_android.rgb565   (kernel offset 0x270b000, same size)
  0x02c01000 ZHYB payload          (kernel offset 0x2c00000 = 2 MiB aligned):
             zhiyu-xnu-shim.bin (ARM64 Image padded to image_size) followed by a ZHYB bundle
   ...        zero padding up to the vbmeta blob
  end-64 KiB AVB: AvbVbmetaImageHeader + hash + RSA-4096 signature + public key + descriptors,
             then the 64-byte AvbFooter at partition_size - 64

Everything is deterministic: with the same inputs, same key and same salt the produced bytes are
identical to the bytes signed by `avbtool 1.3.0 add_hash_footer` (see the reference test).
"""
from __future__ import annotations

import base64
import hashlib
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

PAGE = 4096
PARTITION_BYTES = 96 * 1024 * 1024
AVB_FOOTER_SIZE = 64
AVB_RESERVE = 64 * 1024
BOOT_MAGIC = b"ANDROID!"
BOOT_HEADER_SIZE = 1584
BOOT_HEADER_VERSION = 4

ARM64_IMAGE_MAGIC = b"ARM\x64"  # at offset 0x38 of an arm64 Linux/Android Image header

STAGE0_KERNEL_OFFSET = 0x2360000
STAGE0_META_IN_BLOB = 0x90
STAGE0_META_SIZE = 208
STAGE0_MAGIC = b"ZHIYU-BENTO-V1\x00\x00"
STAGE0_IMG_MAC_OFFSET = 0x2362000
STAGE0_IMG_AND_OFFSET = 0x270B000
STAGE0_KERNEL_ARG_OFFSETS = ("stage0_offset", "orig_code1", "pad", "macos_offset", "spmi_core",
                             "spmi_cnfg", "spmi_obsv", "fb_base", "img_mac_offset", "img_and_offset")
_STAGE0_META = struct.Struct("<16sQII7QHHBBBB64s48s")
assert _STAGE0_META.size == STAGE0_META_SIZE

MACOS_KERNEL_OFFSET = 0x2C00000
FRAME_WIDTH = 1752
FRAME_HEIGHT = 1095
FRAME_BYTES = FRAME_WIDTH * FRAME_HEIGHT * 2

SPMI_CORE = 0x0C400000
SPMI_CNFG = 0x0C42D000
SPMI_OBSV = 0x0C440000
FB_BASE = 0xFC800000
PON_PPID = 0x0013
GPIO_PPID = 0x018D
PON_POWER_BIT = 0x80
PON_VOL_DOWN_BIT = 0x40
GPIO_VOL_UP_BIT = 0x01
STAGE0_DEFAULT_OS = 1  # 1 = macOS, 0 = Android
STAGE0_CHARGER_ARGS = b"androidboot.mode=charger"
STAGE0_RECOVERY_ARGS = b"androidboot.mode=recovery"

ZHYB_MAGIC = 0x4259485A  # "ZHYB"
ZHYB_VERSION = 1
ZHYB_HEADER_BYTES = 1072
ZHYB_FLAG_KC_LZ4 = 1 << 0

CMDLINE_LIMIT = 1024  # ZHYB stores boot-args in a 1024-byte buffer, must be NUL-terminated
DEFAULT_SYSTEM_UUID = "F0E48403-5DA1-4FCB-9A47-9ECA8B7D9D5A"

# --------------------------------------------------------------------------------------------------
# boot-args (the `boot-args` red line: sm8750-usb-shell=1 is DEBUG ONLY)
# --------------------------------------------------------------------------------------------------

# Ordered exactly like the verified 26C91 foxshuo cmdline (1003 chars including the debug token), so
# build_cmdline(debug=True) reproduces it byte-for-byte and build_cmdline() only drops the debug token.
_FULL_CMDLINE = (
    "pstore-console=0xa3500000 pstore-console-size=0x200000 sheng-smp=1 vm_compressor=4 "
    "sm8750-usb=2 sm8750-usb-shell=1 sm8750-usb-handoff=1 sm8750-usb-smmu=2 sm8750-usbhost=1 "
    "droidvm-timebase-hz=24000000 native-ufs-root=1 offline-apfs-load=1 rootauth=0 "
    "sm8750-gpu=2 sm8750-gpu-suspend=1 native-ufs-suspend=1 panic_on_crash_disabled=1 "
    "acm_fastsim=1 data-persist=2 native-gop-display-builtin=1 project-image=1 "
    "sm8750-cpuidle=2 cs-native4k-threads=6 sm8750-rtc=1 sm8750-rtc-sdam-offset=0x60 "
    "sm8750-wifi=8 sm8750-wifi-iova=1 sm8750-wifi-apple80211=1 sm8750-wifi-phy=3 "
    "sm8750-wifi-country=CN sm8750-wifi-sheng=0x7b sm8750-wifi-sleepoff=2 "
    "sm8750-bt=1 bt_pcie_srs=2 bt-transport-override=3 "
    "sm8750-policy=2 sm8750-sleep=1 sm8750-sleep-wake=0x5 zhiyu-double-tap=1 "
    "erhai-backlight=2 erhai-buttons=1 sm8750-torch=2 sm8750-dpu=2 sm8750-dpu-flip=4 "
    "sm8750-dpu-ahb-vote=1 native-gop-display-flip=1 native-gop-display-night-shift=1 "
    "native-gop-display-shot=1 sm8750-video=1 sm8750-video-vt=1 sm8750-sensors=1 sm8750-rotate=3"
)

# Every one of these MUST be present with this exact value in a shipping boot_a.
REQUIRED_FLAGS: tuple[tuple[str, str], ...] = (
    ("erhai-backlight", "2"),
    ("sm8750-usbhost", "1"),
    ("sm8750-usb-handoff", "1"),
    ("sm8750-usb-smmu", "2"),
    ("zhiyu-double-tap", "1"),
    ("erhai-buttons", "1"),
    ("sm8750-torch", "2"),
    ("sm8750-sensors", "1"),
    ("sm8750-rotate", "3"),
    ("sm8750-sleep-wake", "0x5"),
)
DEBUG_ONLY_FLAGS: tuple[tuple[str, str], ...] = (("sm8750-usb-shell", "1"),)
_DEBUG_ONLY_KEYS = frozenset(k for k, _ in DEBUG_ONLY_FLAGS)
_REQUIRED = dict(REQUIRED_FLAGS)


class BootPackError(ValueError):
    """Raised for any invalid boot_a / ZHYB / AVB input."""


def _parse_token(token: str) -> tuple[str, str | None]:
    token = token.strip()
    if not token:
        raise BootPackError("empty boot-arg token")
    if "=" in token:
        key, value = token.split("=", 1)
        if not key:
            raise BootPackError(f"bad boot-arg token: {token!r}")
        return key, value
    return token, None


_BASE_TOKENS: tuple[tuple[str, str | None], ...] = tuple(_parse_token(t) for t in _FULL_CMDLINE.split())


def build_cmdline(*, debug: bool = False, extra: tuple[str, ...] | list[str] = ()) -> str:
    """Return the shipping boot-args (debug=False) or the debug boot-args (debug=True).

    The required hardware flags are always present with their mandated values; ``sm8750-usb-shell=1``
    is only present when ``debug`` is True; the result must be ASCII and shorter than 1024 bytes.
    """
    order: list[str] = []
    values: dict[str, str | None] = {}
    for key, value in _BASE_TOKENS:
        if key in _DEBUG_ONLY_KEYS and not debug:
            continue
        if key in _REQUIRED:
            value = _REQUIRED[key]
        if key not in values:
            order.append(key)
        values[key] = value
    for key, value in REQUIRED_FLAGS:
        if key not in values:
            order.append(key)
            values[key] = value
    for token in extra:
        key, value = _parse_token(token)
        if key in _DEBUG_ONLY_KEYS and not debug:
            raise BootPackError(f"{key} is a debug-only boot-arg (pass --debug)")
        if key in _REQUIRED and value != _REQUIRED[key]:
            raise BootPackError(f"{key}={value} conflicts with required {key}={_REQUIRED[key]}")
        if key not in values:
            order.append(key)
        values[key] = value
    cmdline = " ".join(k if values[k] is None else f"{k}={values[k]}" for k in order)
    _check_cmdline_bytes(cmdline)
    return cmdline


def _check_cmdline_bytes(cmdline: str) -> bytes:
    try:
        raw = cmdline.encode("ascii")
    except UnicodeEncodeError as exc:
        raise BootPackError("boot-args must be ASCII") from exc
    if len(raw) >= CMDLINE_LIMIT:
        raise BootPackError(f"boot-args too long: {len(raw)} >= {CMDLINE_LIMIT} bytes")
    if "\x00" in cmdline or "\n" in cmdline or "\r" in cmdline:
        raise BootPackError("boot-args must not contain NUL or newline characters")
    return raw


def cmdline_problems(cmdline: str, *, debug_allowed: bool = False) -> list[str]:
    """Return a list of policy violations for CMDLINE (empty list == valid)."""
    problems: list[str] = []
    try:
        raw = cmdline.encode("ascii")
    except UnicodeEncodeError:
        return ["boot-args must be ASCII"]
    if len(raw) >= CMDLINE_LIMIT:
        problems.append(f"boot-args too long: {len(raw)} >= {CMDLINE_LIMIT} bytes")
    if "\x00" in cmdline:
        problems.append("boot-args contain NUL")
    seen: dict[str, list[str | None]] = {}
    for token in cmdline.split():
        try:
            key, value = _parse_token(token)
        except BootPackError as exc:
            problems.append(str(exc))
            continue
        seen.setdefault(key, []).append(value)
    for key, values in seen.items():
        if len(values) > 1:
            problems.append(f"duplicate boot-arg {key}")
    for key, want in REQUIRED_FLAGS:
        values = seen.get(key)
        if values is None:
            problems.append(f"missing required boot-arg {key}={want}")
        elif values[0] != want:
            problems.append(f"required boot-arg {key} must be {want} (got {values[0]!r})")
    for key, want in DEBUG_ONLY_FLAGS:
        values = seen.get(key)
        if values is not None and not debug_allowed:
            problems.append(f"{key} is debug-only (must not be in a shipping boot-args)")
        elif values is not None and values[0] != want:
            problems.append(f"{key} must be {want} when enabled (got {values[0]!r})")
    return problems


# --------------------------------------------------------------------------------------------------
# ZHYB payload (zhiyu-xnu-shim + LZ4 KC + ADT + seed + trustcache)
# --------------------------------------------------------------------------------------------------

_UUID_RE = re.compile(rb"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
_UUID_MARK = b"<key>UUID</key><string>"


def canonical_uuid(value: str) -> str:
    value = value.strip().upper()
    if not re.fullmatch(r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}", value):
        raise BootPackError(f"not a UUID: {value!r}")
    return value


def read_system_uuid(adt: bytes) -> str:
    """Return the System volume UUID (the `<key>UUID</key><string>...` PropertyMatch value) of an ADT."""
    found: list[str] = []
    start = 0
    while True:
        pos = adt.find(_UUID_MARK, start)
        if pos < 0:
            break
        begin = pos + len(_UUID_MARK)
        match = _UUID_RE.fullmatch(adt[begin:begin + 36])
        if match and adt[begin + 36:begin + 45] == b"</string>":
            found.append(match.group().decode("ascii").upper())
        start = pos + 1
    if not found:
        # Fall back to the fixed 26C91 identity UUID if the ADT was rendered without the plist wrapper.
        fallback = adt.count(DEFAULT_SYSTEM_UUID.encode("ascii"))
        if fallback == 1:
            return DEFAULT_SYSTEM_UUID
        raise BootPackError("cannot locate the System volume UUID in the ADT")
    uniq = sorted(set(found))
    if len(uniq) != 1:
        raise BootPackError(f"ambiguous System volume UUID in the ADT: {uniq}")
    return uniq[0]


def replace_system_uuid(adt: bytes, new_uuid: str) -> bytes:
    """Replace the System volume UUID (root-matching) inside an ADT.  Same-length in-place swap."""
    new_uuid = canonical_uuid(new_uuid)
    out = bytearray(adt)
    hits: list[int] = []
    start = 0
    while True:
        pos = adt.find(_UUID_MARK, start)
        if pos < 0:
            break
        begin = pos + len(_UUID_MARK)
        if _UUID_RE.fullmatch(adt[begin:begin + 36]) and adt[begin + 36:begin + 45] == b"</string>":
            hits.append(begin)
        start = pos + 1
    if not hits:
        begin = adt.find(DEFAULT_SYSTEM_UUID.encode("ascii"))
        if begin < 0 or adt.count(DEFAULT_SYSTEM_UUID.encode("ascii")) != 1:
            raise BootPackError("cannot locate the System volume UUID in the ADT")
        hits = [begin]
    if len(hits) != 1:
        raise BootPackError(f"expected exactly 1 System volume UUID in the ADT, found {len(hits)}")
    out[hits[0]:hits[0] + 36] = new_uuid.encode("ascii")
    return bytes(out)


@dataclass(frozen=True)
class Zhyb:
    """A parsed ZHYB bundle.  ``offset`` is only meaningful when returned by find_zhyb()."""
    flags: int
    kdata: bytes
    adt: bytes
    seed: bytes = b""
    trust: bytes = b""
    addon: bytes = b""
    policy: bytes = b""
    raw_klen: int = 0
    cmdline: str = ""
    header_bytes: int = ZHYB_HEADER_BYTES
    offset: int = 0

    @property
    def total_size(self) -> int:
        return (self.header_bytes + len(self.kdata) + len(self.adt) + len(self.seed) +
                len(self.trust) + len(self.addon) + len(self.policy))

    @property
    def kc_is_lz4(self) -> bool:
        return bool(self.flags & ZHYB_FLAG_KC_LZ4)

    @staticmethod
    def header(cmdline: str, flags: int, header_bytes: int, kdata: bytes, adt: bytes, seed: bytes,
               trust: bytes, addon: bytes, policy: bytes, raw_klen: int) -> bytes:
        raw = _check_cmdline_bytes(cmdline)
        head = struct.pack("<12I", ZHYB_MAGIC, ZHYB_VERSION, flags, header_bytes, len(kdata), len(adt),
                           len(seed), len(trust), len(addon), len(policy), raw_klen, 0)
        return head + raw + b"\x00" * (CMDLINE_LIMIT - len(raw))

    def to_bytes(self) -> bytes:
        return (self.header(self.cmdline, self.flags, self.header_bytes, self.kdata, self.adt, self.seed,
                            self.trust, self.addon, self.policy, self.raw_klen) +
                self.kdata + self.adt + self.seed + self.trust + self.addon + self.policy)

    def with_cmdline(self, cmdline: str) -> "Zhyb":
        _check_cmdline_bytes(cmdline)
        return replace(self, cmdline=cmdline)

    def with_system_uuid(self, uuid: str) -> "Zhyb":
        return replace(self, adt=replace_system_uuid(self.adt, uuid))

    def with_debug_policy(self, debug_allowed: bool) -> "Zhyb":
        """Validate the embedded cmdline against the shipping/debug policy."""
        problems = cmdline_problems(self.cmdline, debug_allowed=debug_allowed)
        if problems:
            raise BootPackError("ZHYB cmdline violates boot-args policy: " + "; ".join(problems))
        return self

    @classmethod
    def from_bytes(cls, data: bytes, offset: int = 0) -> "Zhyb":
        if len(data) - offset < ZHYB_HEADER_BYTES:
            raise BootPackError("truncated ZHYB header")
        (magic, version, flags, header_bytes, klen, alen, slen, tlen, glen, plen, raw_klen,
         reserved) = struct.unpack_from("<12I", data, offset)
        if magic != ZHYB_MAGIC:
            raise BootPackError("bad ZHYB magic")
        if version != ZHYB_VERSION or header_bytes != ZHYB_HEADER_BYTES or reserved != 0:
            raise BootPackError(f"unsupported ZHYB header (version={version}, header={header_bytes})")
        if flags & ~ZHYB_FLAG_KC_LZ4:
            raise BootPackError(f"unknown ZHYB flags {flags:#x}")
        if flags & ZHYB_FLAG_KC_LZ4 and raw_klen == 0:
            raise BootPackError("ZHYB LZ4 kernel without raw length")
        total = header_bytes + klen + alen + slen + tlen + glen + plen
        if offset + total > len(data):
            raise BootPackError("ZHYB bundle truncated")
        raw_cmd = data[offset + 48:offset + header_bytes].split(b"\x00", 1)[0]
        try:
            cmdline = raw_cmd.decode("ascii")
        except UnicodeDecodeError as exc:
            raise BootPackError("ZHYB cmdline is not ASCII") from exc
        pos = offset + header_bytes
        kdata = data[pos:pos + klen]; pos += klen
        adt = data[pos:pos + alen]; pos += alen
        seed = data[pos:pos + slen]; pos += slen
        trust = data[pos:pos + tlen]; pos += tlen
        addon = data[pos:pos + glen]; pos += glen
        policy = data[pos:pos + plen]; pos += plen
        return cls(flags=flags, kdata=kdata, adt=adt, seed=seed, trust=trust, addon=addon,
                   policy=policy, raw_klen=raw_klen, cmdline=cmdline, header_bytes=header_bytes,
                   offset=offset)


def find_zhyb(payload: bytes) -> Zhyb:
    """Locate the real ZHYB bundle inside a v2 kernel payload (the shim is prepended to it)."""
    needle = struct.pack("<I", ZHYB_MAGIC) + struct.pack("<I", ZHYB_VERSION)
    best: Zhyb | None = None
    start = 0
    while True:
        pos = payload.find(needle, start)
        if pos < 0:
            break
        start = pos + 1
        if pos % 4:
            continue
        try:
            zhyb = Zhyb.from_bytes(payload, pos)
        except BootPackError:
            continue
        if best is None or zhyb.total_size > best.total_size:
            best = zhyb
    if best is None:
        raise BootPackError("no valid ZHYB bundle found in the payload")
    tail = payload[best.offset + best.total_size:]
    if any(tail):
        raise BootPackError("non-zero bytes after the ZHYB bundle inside the payload")
    return best


def build_zhyb(kernel_kc: bytes, adt: bytes, *, cmdline: str | None = None, seed: bytes = b"",
               trust: bytes = b"", addon: bytes = b"", policy: bytes = b"",
               compress: bool = True, debug: bool = False, lz4_bin: str | None = None) -> bytes:
    """Build a ZHYB bundle.  With compress=True the KC is LZ4-frame compressed via the `lz4` CLI."""
    cmdline = build_cmdline(debug=debug) if cmdline is None else cmdline
    _check_cmdline_bytes(cmdline)
    flags = 0
    raw_klen = 0
    if compress:
        exe = lz4_bin or shutil.which("lz4")
        if not exe:
            raise BootPackError("building a compressed ZHYB needs the `lz4` CLI on PATH")
        # lz4 only writes the frame content size (needed by the shim's LZ4F decoder) for a regular
        # file, not for stdin, so the kernel is staged in a temporary file first.
        import tempfile
        with tempfile.TemporaryDirectory(prefix="foxshuo_lz4_") as td:
            src = Path(td) / "kernelcollection.bin"
            src.write_bytes(kernel_kc)
            proc = subprocess.run([exe, "-9", "-BI", "--no-frame-crc", "--content-size", "-c", str(src)],
                                  capture_output=True, check=False)
        if proc.returncode != 0:
            raise BootPackError("lz4 compression failed: " + proc.stderr.decode("utf-8", "replace"))
        kdata = proc.stdout
        flags = ZHYB_FLAG_KC_LZ4
        raw_klen = len(kernel_kc)
    else:
        kdata = kernel_kc
    return Zhyb(flags=flags, kdata=kdata, adt=adt, seed=seed, trust=trust, addon=addon, policy=policy,
                raw_klen=raw_klen, cmdline=cmdline).to_bytes()


# --------------------------------------------------------------------------------------------------
# stage0 metadata + kernel region
# --------------------------------------------------------------------------------------------------

def arm64_b(pc: int, target: int) -> int:
    """Encode `b target` (imm26) located at ``pc``."""
    delta = target - pc
    if delta % 4:
        raise BootPackError("branch target must be 4-byte aligned")
    imm = delta >> 2
    if not -(1 << 25) <= imm < (1 << 25):
        raise BootPackError("branch target out of range")
    return 0x14000000 | (imm & 0x03FFFFFF)


def stage0_metadata(*, orig_code1: int, macos_offset: int = MACOS_KERNEL_OFFSET,
                    stage0_offset: int = STAGE0_KERNEL_OFFSET) -> bytes:
    """Encode the 208-byte stage0_meta block (constants match the verified boxmenu image)."""
    return _STAGE0_META.pack(
        STAGE0_MAGIC, stage0_offset, orig_code1, 0, macos_offset,
        SPMI_CORE, SPMI_CNFG, SPMI_OBSV, FB_BASE, STAGE0_IMG_MAC_OFFSET, STAGE0_IMG_AND_OFFSET,
        PON_PPID, GPIO_PPID, PON_POWER_BIT, PON_VOL_DOWN_BIT, GPIO_VOL_UP_BIT, STAGE0_DEFAULT_OS,
        STAGE0_CHARGER_ARGS, STAGE0_RECOVERY_ARGS,
    )


def parse_stage0_metadata(blob: bytes) -> dict:
    if blob[STAGE0_META_IN_BLOB:STAGE0_META_IN_BLOB + 16] != STAGE0_MAGIC:
        raise BootPackError("stage0 blob has no ZHIYU-BENTO-V1 metadata")
    vals = struct.unpack_from("<16sQII7QHHBBBB64s48s", blob, STAGE0_META_IN_BLOB)
    keys = ("magic", "stage0_offset", "orig_code1", "pad", "macos_offset", "spmi_core", "spmi_cnfg",
            "spmi_obsv", "fb_base", "img_mac_offset", "img_and_offset", "pon_ppid", "gpio_ppid",
            "pon_power_bit", "pon_vol_down_bit", "gpio_vol_up_bit", "default_os", "charger_args",
            "recovery_args")
    meta = dict(zip(keys, vals))
    meta["charger_args"] = meta["charger_args"].split(b"\x00", 1)[0].decode("ascii", "replace")
    meta["recovery_args"] = meta["recovery_args"].split(b"\x00", 1)[0].decode("ascii", "replace")
    return meta


def inject_stage0(blob: bytes, orig_code1: int, *, macos_offset: int = MACOS_KERNEL_OFFSET) -> bytes:
    """Return a copy of the stage0 blob with its metadata block filled in."""
    if len(blob) < STAGE0_META_IN_BLOB + STAGE0_META_SIZE:
        raise BootPackError("stage0 blob too small")
    if blob[STAGE0_META_IN_BLOB:STAGE0_META_IN_BLOB + 16] != STAGE0_MAGIC:
        raise BootPackError("stage0 blob has no ZHIYU-BENTO-V1 metadata")
    if len(blob) > STAGE0_IMG_MAC_OFFSET - STAGE0_KERNEL_OFFSET:
        raise BootPackError(f"stage0 blob is {len(blob)} B, must fit in 8 KiB before the macOS frame")
    out = bytearray(blob)
    out[STAGE0_META_IN_BLOB:STAGE0_META_IN_BLOB + STAGE0_META_SIZE] = stage0_metadata(
        orig_code1=orig_code1, macos_offset=macos_offset)
    return bytes(out)


def _check_arm64_image(blob: bytes, label: str) -> int:
    if len(blob) < 0x40 or blob[0x38:0x3C] != ARM64_IMAGE_MAGIC:
        raise BootPackError(f"{label}: not an ARM64 Image (missing 'ARMd' magic at 0x38)")
    return struct.unpack_from("<Q", blob, 0x10)[0]  # image_size field


def build_kernel_region(stock_kernel: bytes, *, stage0_blob: bytes, frame_macos: bytes,
                        frame_android: bytes, payload: bytes,
                        partition_bytes: int = PARTITION_BYTES) -> bytes:
    """Assemble the kernel region (kernel + stage0 + frames + ZHYB payload) without any template."""
    if len(stock_kernel) < PAGE:
        raise BootPackError("stock kernel too small")
    _check_arm64_image(stock_kernel, "stock kernel")
    if len(stage0_blob) > STAGE0_IMG_MAC_OFFSET - STAGE0_KERNEL_OFFSET:
        raise BootPackError("stage0 blob does not fit before the macOS frame")
    if len(frame_macos) != FRAME_BYTES:
        raise BootPackError(f"macOS frame must be {FRAME_BYTES} B (1752x1095 RGB565)")
    if len(frame_android) != FRAME_BYTES:
        raise BootPackError(f"Android frame must be {FRAME_BYTES} B (1752x1095 RGB565)")
    if STAGE0_IMG_AND_OFFSET + len(frame_android) > MACOS_KERNEL_OFFSET:
        raise BootPackError("Android frame overlaps the ZHYB payload offset")
    if not payload:
        raise BootPackError("empty payload")
    _check_arm64_image(payload, "ZHYB payload (shim)")
    orig_code1 = struct.unpack_from("<I", stock_kernel, 4)[0]
    patched_stage0 = inject_stage0(stage0_blob, orig_code1)

    total = MACOS_KERNEL_OFFSET + len(payload)
    total = (total + PAGE - 1) & ~(PAGE - 1)
    if total > partition_bytes - AVB_RESERVE:
        raise BootPackError(
            f"payload does not fit: kernel region {total / 1048576:.2f} MiB + AVB reserve exceeds "
            f"{partition_bytes / 1048576:.2f} MiB")

    region = bytearray(total)
    region[0:len(stock_kernel)] = stock_kernel
    struct.pack_into("<I", region, 4, arm64_b(4, STAGE0_KERNEL_OFFSET))       # code1 -> b stage0
    struct.pack_into("<Q", region, 0x10, partition_bytes)                    # Image.image_size
    region[STAGE0_KERNEL_OFFSET:STAGE0_KERNEL_OFFSET + len(patched_stage0)] = patched_stage0
    region[STAGE0_IMG_MAC_OFFSET:STAGE0_IMG_MAC_OFFSET + FRAME_BYTES] = frame_macos
    region[STAGE0_IMG_AND_OFFSET:STAGE0_IMG_AND_OFFSET + FRAME_BYTES] = frame_android
    region[MACOS_KERNEL_OFFSET:MACOS_KERNEL_OFFSET + len(payload)] = payload
    return bytes(region)


# --------------------------------------------------------------------------------------------------
# pure-Python RSA (PKCS#1 v1.5 / SHA-256) + AVB hash footer
# --------------------------------------------------------------------------------------------------

_AVB_HEADER = struct.Struct(">4s2L2QL2Q2Q2Q2Q2QQLL47sx80x")
_AVB_FOOTER = struct.Struct(">4s2L3Q28x")
_DIGESTINFO_SHA256 = bytes.fromhex("3031300d060960864801650304020105000420")
AVB_ALGORITHM_SHA256_RSA4096 = 2
AVB_DEFAULT_PROPS: tuple[tuple[str, str], ...] = (
    ("com.android.build.boot.os_version", "15"),
    ("com.android.build.boot.security_patch", "2025-06-05"),
)
AVB_RELEASE_STRING = "avbtool 1.3.0"


def _der_tlv(data: bytes, off: int) -> tuple[int, bytes, int]:
    if off + 2 > len(data):
        raise BootPackError("truncated DER")
    tag = data[off]
    length = data[off + 1]
    off += 2
    if length & 0x80:
        nbytes = length & 0x7F
        if nbytes == 0 or off + nbytes > len(data):
            raise BootPackError("unsupported DER length")
        length = int.from_bytes(data[off:off + nbytes], "big")
        off += nbytes
    if off + length > len(data):
        raise BootPackError("truncated DER value")
    return tag, data[off:off + length], off + length


def _pem_der(pem: str | bytes) -> bytes:
    text = pem.decode("ascii") if isinstance(pem, bytes) else pem
    body = "".join(line.strip() for line in text.splitlines() if not line.startswith("-----"))
    try:
        return base64.b64decode(body)
    except Exception as exc:  # noqa: BLE001
        raise BootPackError("not a valid PEM file") from exc


def load_rsa_private_key(pem: str | bytes) -> tuple[int, int, int]:
    """Parse an unencrypted PKCS#8 (`PRIVATE KEY`) or PKCS#1 (`RSA PRIVATE KEY`) PEM -> (n, e, d)."""
    der = _pem_der(pem)
    tag, outer, _ = _der_tlv(der, 0)
    if tag != 0x30:
        raise BootPackError("RSA key: expected SEQUENCE")
    tag, _version, off = _der_tlv(outer, 0)
    if tag != 0x02:
        raise BootPackError("RSA key: expected INTEGER version")
    tag, first, off = _der_tlv(outer, off)
    if tag == 0x30:  # PKCS#8: AlgorithmIdentifier (already consumed) + OCTET STRING
        tag, octet, off = _der_tlv(outer, off)
        if tag != 0x04:
            raise BootPackError("RSA key: expected OCTET STRING")
        tag, rsa_seq, _ = _der_tlv(octet, 0)
        if tag != 0x30:
            raise BootPackError("RSA key: expected RSAPrivateKey SEQUENCE")
    elif tag == 0x02:  # PKCS#1: version, n, e, d, ...
        rsa_seq = outer
    else:
        raise BootPackError("RSA key: unsupported structure")
    ints: list[int] = []
    pos = 0
    for _ in range(4):
        t, v, pos = _der_tlv(rsa_seq, pos)
        if t != 0x02:
            raise BootPackError("RSA key: expected INTEGER")
        ints.append(int.from_bytes(v, "big"))
    _ver, n, e, d = ints
    if n.bit_length() != 4096 or e != 65537:
        raise BootPackError(f"AVB needs RSA-4096 / e=65537, got {n.bit_length()} bits / e={e}")
    return n, e, d


def rsa_public_blob(n: int) -> bytes:
    """AvbRSAPublicKeyHeader + n + rr (what libavb stores in the auxiliary block)."""
    bits = n.bit_length()
    n0inv = (-pow(n, -1, 1 << 32)) & 0xFFFFFFFF
    rr = (1 << bits) ** 2 % n
    return struct.pack(">II", bits, n0inv) + n.to_bytes(bits // 8, "big") + rr.to_bytes(bits // 8, "big")


def rsa_sign_sha256(hash32: bytes, n: int, d: int) -> bytes:
    """RSASSA-PKCS1-v1_5 with SHA-256 DigestInfo, 4096-bit key -> 512-byte signature."""
    k = n.bit_length() // 8
    t = _DIGESTINFO_SHA256 + hash32
    if k < len(t) + 11:
        raise BootPackError("RSA key too small")
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    sig = pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")
    em_check = pow(int.from_bytes(sig, "big"), 65537, n).to_bytes(k, "big")
    if em_check != em:
        raise BootPackError("RSA signature self-check failed (bad private key)")
    return sig


def _avb_hash_descriptor(partition_name: str, image_size: int, salt: bytes, digest: bytes,
                         hash_algorithm: str = "sha256", flags: int = 0) -> bytes:
    name = partition_name.encode("utf-8")
    nbf = 132 + len(name) + len(salt) + len(digest) - 16
    nbf = (nbf + 7) & ~7
    desc = struct.pack(">QQQ32sLLLL", 2, nbf, image_size, hash_algorithm.encode("ascii"), len(name),
                       len(salt), len(digest), flags) + b"\x00" * 60
    body = desc + name + salt + digest
    return body + b"\x00" * (16 + nbf - len(body))


def _avb_prop_descriptor(key: str, value: str) -> bytes:
    kb, vb = key.encode("utf-8"), value.encode("utf-8")
    nbf = 32 + len(kb) + len(vb) + 2 - 16
    nbf = (nbf + 7) & ~7
    out = struct.pack(">QQQQ", 0, nbf, len(kb), len(vb)) + kb + b"\x00" + vb + b"\x00"
    return out + b"\x00" * (16 + nbf - len(out))


def avb_make_vbmeta(image: bytes, *, partition_name: str = "boot", key_pem: str | bytes,
                    props: tuple[tuple[str, str], ...] = AVB_DEFAULT_PROPS,
                    salt: bytes = b"\x00" * 32,
                    release_string: str = AVB_RELEASE_STRING, rollback_index: int = 0,
                    flags: int = 0, rollback_index_location: int = 0) -> bytes:
    """Build and sign a standalone vbmeta blob (AVB0 header + hash + RSA-4096 signature + aux).

    Used both for a partition's AVB footer meta and for the Android boot v4 "boot signature"
    (4 pages appended after the ramdisk, hashing everything before it).
    """
    if len(salt) != 32:
        raise BootPackError("AVB SHA256 salt must be 32 bytes")
    n, _e, d = load_rsa_private_key(key_pem)
    digest = hashlib.sha256(salt + image).digest()
    descriptors = _avb_hash_descriptor(partition_name, len(image), salt, digest)
    for key, value in props:
        descriptors += _avb_prop_descriptor(key, value)
    public_key = rsa_public_blob(n)
    aux_raw = descriptors + public_key
    aux_size = (len(aux_raw) + 63) & ~63
    aux = aux_raw + b"\x00" * (aux_size - len(aux_raw))
    auth_size = 64 + 512  # hash + RSA-4096 signature, padded to 64
    pk_off = len(descriptors)
    header = _AVB_HEADER.pack(
        b"AVB0", 1, 0, auth_size, aux_size, AVB_ALGORITHM_SHA256_RSA4096,
        0, 32, 32, 512, pk_off, len(public_key), pk_off + len(public_key), 0,
        0, len(descriptors), rollback_index, flags, rollback_index_location,
        release_string.encode("ascii"),
    )
    vb_hash = hashlib.sha256(header + aux).digest()
    signature = rsa_sign_sha256(vb_hash, n, d)
    return header + vb_hash + signature + b"\x00" * (auth_size - 544) + aux


def avb_add_hash_footer(image: bytes, *, partition_size: int = PARTITION_BYTES,
                        partition_name: str = "boot", key_pem: str | bytes,
                        props: tuple[tuple[str, str], ...] = AVB_DEFAULT_PROPS,
                        salt: bytes = b"\x00" * 32,
                        release_string: str = AVB_RELEASE_STRING, rollback_index: int = 0,
                        flags: int = 0, rollback_index_location: int = 0) -> bytes:
    """Sign IMAGE and return the full PARTITION_SIZE partition with AVB footer (pure Python)."""
    if partition_size % 64:
        raise BootPackError("partition_size must be a multiple of 64")
    if len(image) % 64:
        raise BootPackError("image size must be a multiple of 64 (pad before signing)")
    vbmeta = avb_make_vbmeta(image, partition_name=partition_name, key_pem=key_pem, props=props,
                             salt=salt, release_string=release_string, rollback_index=rollback_index,
                             flags=flags, rollback_index_location=rollback_index_location)
    image_size = len(image)
    vbmeta_offset = image_size
    if vbmeta_offset + len(vbmeta) > partition_size - AVB_FOOTER_SIZE:
        raise BootPackError(
            f"vbmeta ({len(vbmeta)} B) does not fit: image {image_size} B + vbmeta exceeds "
            f"partition {partition_size} B minus {AVB_FOOTER_SIZE} B footer")
    footer = _AVB_FOOTER.pack(b"AVBf", 1, 0, image_size, vbmeta_offset, len(vbmeta))
    out = bytearray(partition_size)
    out[0:image_size] = image
    out[vbmeta_offset:vbmeta_offset + len(vbmeta)] = vbmeta
    out[partition_size - AVB_FOOTER_SIZE:] = footer
    return bytes(out)


def avb_verify_vbmeta(blob: bytes, public_key_pem: str | bytes | None = None) -> dict:
    """Verify a standalone vbmeta blob's own hash and RSA-4096 signature (no footer needed)."""
    problems: list[str] = []
    if len(blob) < 256:
        return dict(ok=False, problems=["vbmeta blob shorter than its header"])
    (magic, hmaj, hmin, auth_size, aux_size, algo, hash_off, hash_size, sig_off, sig_size,
     pk_off, pk_size, pkm_off, pkm_size, desc_off, desc_size, rollback, vflags, rb_loc,
     release) = _AVB_HEADER.unpack_from(blob, 0)
    if magic != b"AVB0":
        return dict(ok=False, problems=["bad vbmeta magic"])
    if 256 + auth_size + aux_size > len(blob):
        return dict(ok=False, problems=["vbmeta blocks exceed blob bounds"])
    if algo != AVB_ALGORITHM_SHA256_RSA4096:
        problems.append(f"unexpected vbmeta algorithm {algo}")
    header_bytes = blob[:256]
    auth = blob[256:256 + auth_size]
    aux = blob[256 + auth_size:256 + auth_size + aux_size]
    stored_hash = auth[hash_off:hash_off + hash_size]
    computed = hashlib.sha256(header_bytes + aux).digest()
    if computed[:hash_size] != stored_hash:
        problems.append("vbmeta self hash mismatch")
    if pk_off + pk_size > len(aux):
        problems.append("public key outside the auxiliary block")
        return dict(ok=False, problems=problems)
    pk = aux[pk_off:pk_off + pk_size]
    bits = struct.unpack_from(">I", pk, 0)[0]
    n = int.from_bytes(pk[8:8 + bits // 8], "big")
    if public_key_pem is not None:
        n_key, _e, _d = load_rsa_private_key(public_key_pem)
        if n_key != n:
            problems.append("vbmeta is signed by a different key")
    sig = auth[sig_off:sig_off + sig_size]
    k = bits // 8
    em = pow(int.from_bytes(sig, "big"), 65537, n).to_bytes(k, "big")
    t = _DIGESTINFO_SHA256 + computed
    expected_em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    if em != expected_em:
        problems.append("RSA signature invalid")
    return dict(ok=not problems, problems=problems,
                header=dict(algorithm=algo, auth_size=auth_size, aux_size=aux_size,
                            descriptors_size=desc_size, public_key_bits=bits,
                            release_string=release.split(b"\x00", 1)[0].decode("ascii", "replace")),
                hash=stored_hash.hex())


def avb_parse(image: bytes) -> dict:
    """Parse the AVB footer / vbmeta of a signed partition into plain dicts (pure Python)."""
    if len(image) < AVB_FOOTER_SIZE + 256:
        raise BootPackError("image too small for AVB")
    footer = _AVB_FOOTER.unpack_from(image, len(image) - AVB_FOOTER_SIZE)
    magic, maj, minr, original_size, vb_offset, vb_size = footer
    if magic != b"AVBf":
        raise BootPackError("no AVB footer at the end of the image")
    if vb_offset + vb_size > len(image) - AVB_FOOTER_SIZE:
        raise BootPackError("vbmeta blob outside the image bounds")
    vb = image[vb_offset:vb_offset + vb_size]
    fields = _AVB_HEADER.unpack_from(vb, 0)
    (hmagic, hmaj, hmin, auth_size, aux_size, algo, hash_off, hash_size, sig_off, sig_size,
     pk_off, pk_size, pkm_off, pkm_size, desc_off, desc_size, rollback, vflags, rb_loc,
     release) = fields
    if hmagic != b"AVB0":
        raise BootPackError("bad vbmeta magic")
    auth = vb[256:256 + auth_size]
    aux = vb[256 + auth_size:256 + auth_size + aux_size]
    if desc_off + desc_size > len(aux) or pk_off + pk_size > len(aux):
        raise BootPackError("vbmeta descriptor/public-key offsets out of range")
    desc = aux[desc_off:desc_off + desc_size]
    parsed_desc = []
    pos = 0
    while pos + 16 <= len(desc):
        tag, nbf = struct.unpack_from(">QQ", desc, pos)
        body = desc[pos:pos + 16 + nbf]
        if tag == 2:
            (image_size, alg, name_len, salt_len, dig_len, dflags) = struct.unpack_from(
                ">Q32sLLLL", body, 16)
            p = 16 + 56 + 60
            name = body[p:p + name_len].decode("utf-8", "replace"); p += name_len
            salt = body[p:p + salt_len]; p += salt_len
            dig = body[p:p + dig_len]
            parsed_desc.append(dict(tag="hash", image_size=image_size,
                                    hash_algorithm=alg.split(b"\x00", 1)[0].decode("ascii"),
                                    partition_name=name, salt=salt.hex(), digest=dig.hex(),
                                    flags=dflags))
        elif tag == 0:
            key_len, val_len = struct.unpack_from(">QQ", body, 16)
            key = body[32:32 + key_len].decode("utf-8", "replace")
            val = body[32 + key_len + 1:32 + key_len + 1 + val_len].decode("utf-8", "replace")
            parsed_desc.append(dict(tag="prop", key=key, value=val))
        pos += 16 + nbf
        if pos <= 0:
            break
    pk = aux[pk_off:pk_off + pk_size]
    if len(pk) < 8:
        raise BootPackError("vbmeta public key missing")
    pk_bits = struct.unpack_from(">I", pk, 0)[0]
    return dict(footer=dict(original_image_size=original_size, vbmeta_offset=vb_offset,
                            vbmeta_size=vb_size, version=(maj, minr)),
                header=dict(required_version=(hmaj, hmin), auth_size=auth_size, aux_size=aux_size,
                            algorithm=algo, hash_offset=hash_off, hash_size=hash_size,
                            signature_offset=sig_off, signature_size=sig_size,
                            public_key_offset=pk_off, public_key_size=pk_size,
                            descriptors_offset=desc_off, descriptors_size=desc_size,
                            rollback_index=rollback, flags=vflags,
                            rollback_index_location=rb_loc,
                            release_string=release.split(b"\x00", 1)[0].decode("ascii", "replace")),
                hash=auth[hash_off:hash_off + hash_size].hex(),
                signature=auth[sig_off:sig_off + sig_size].hex(),
                public_key_bits=pk_bits,
                descriptors=parsed_desc,
                header_bytes=vb[:256].hex(), aux_sha256=hashlib.sha256(aux).hexdigest())


def avb_verify(image: bytes, public_key_pem: str | bytes | None = None) -> dict:
    """Verify hash, RSA signature and hash descriptor of an AVB-signed partition (pure Python)."""
    problems: list[str] = []
    try:
        info = avb_parse(image)
    except BootPackError as exc:
        return dict(ok=False, problems=[str(exc)])
    vb = image[info["footer"]["vbmeta_offset"]:info["footer"]["vbmeta_offset"] +
               info["footer"]["vbmeta_size"]]
    hdr = info["header"]
    auth = vb[256:256 + hdr["auth_size"]]
    aux = vb[256 + hdr["auth_size"]:256 + hdr["auth_size"] + hdr["aux_size"]]
    header_bytes = vb[:256]
    want_hash = hashlib.sha256(header_bytes + aux).digest()
    if want_hash.hex() != info["hash"]:
        problems.append("vbmeta hash mismatch")
    # signature
    pk = aux[hdr["public_key_offset"]:hdr["public_key_offset"] + hdr["public_key_size"]]
    bits = struct.unpack_from(">I", pk, 0)[0]
    n = int.from_bytes(pk[8:8 + bits // 8], "big")
    if public_key_pem is not None:
        n_key, _e, _d = load_rsa_private_key(public_key_pem)
        if n_key != n:
            problems.append("vbmeta is signed by a different key")
    sig = bytes.fromhex(info["signature"])
    k = bits // 8
    em = pow(int.from_bytes(sig, "big"), 65537, n).to_bytes(k, "big")
    t = _DIGESTINFO_SHA256 + want_hash
    expected_em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    if em != expected_em:
        problems.append("RSA signature invalid")
    # hash descriptor(s)
    digest_ok = None
    for d in info["descriptors"]:
        if d["tag"] == "hash":
            if d["image_size"] > info["footer"]["original_image_size"]:
                problems.append("hash descriptor image_size exceeds original image size")
                continue
            got = hashlib.sha256(bytes.fromhex(d["salt"]) + image[:d["image_size"]]).hexdigest()
            digest_ok = got == d["digest"]
            if not digest_ok:
                problems.append(f"hash descriptor digest mismatch for partition {d['partition_name']!r}")
    if digest_ok is None:
        problems.append("no hash descriptor in vbmeta")
    return dict(ok=not problems, problems=problems, info=info)


# --------------------------------------------------------------------------------------------------
# boot_a synthesis
# --------------------------------------------------------------------------------------------------

def parse_boot_header(page: bytes) -> dict:
    if len(page) < BOOT_HEADER_SIZE or page[:8] != BOOT_MAGIC:
        raise BootPackError("not an Android boot image (bad ANDROID! magic)")
    kernel_size, ramdisk_size, os_version, header_size = struct.unpack_from("<4I", page, 8)
    header_version = struct.unpack_from("<I", page, 40)[0]
    cmdline = page[44:44 + 1536].split(b"\x00", 1)[0].decode("ascii", "replace")
    return dict(kernel_size=kernel_size, ramdisk_size=ramdisk_size, os_version=os_version,
                header_size=header_size, header_version=header_version, cmdline=cmdline)


def build_boot_a(stock_boot_a: bytes, *, stage0_blob: bytes, frame_macos: bytes, frame_android: bytes,
                 payload: bytes, key_pem: str | bytes, cmdline: str | None = None, debug: bool = False,
                 system_uuid: str | None = None, salt: bytes = b"\x00" * 32,
                 partition_name: str = "boot", partition_bytes: int = PARTITION_BYTES,
                 props: tuple[tuple[str, str], ...] = AVB_DEFAULT_PROPS) -> bytes:
    """Synthesize the complete 96 MiB AVB-signed dual-boot boot_a from its parts (no template)."""
    if len(stock_boot_a) < PAGE:
        raise BootPackError("stock boot_a too small")
    head = parse_boot_header(stock_boot_a[:PAGE])
    if head["header_version"] != BOOT_HEADER_VERSION or head["header_size"] != BOOT_HEADER_SIZE:
        raise BootPackError(f"stock boot_a must be header v4 (1584 B), got v{head['header_version']} "
                            f"({head['header_size']} B)")
    kernel_size = head["kernel_size"]
    if kernel_size <= 0 or PAGE + kernel_size > len(stock_boot_a):
        raise BootPackError("stock boot_a kernel_size out of range")
    stock_kernel = stock_boot_a[PAGE:PAGE + kernel_size]

    zhyb = find_zhyb(payload)
    if cmdline is None:
        cmdline = build_cmdline(debug=debug)
    problems = cmdline_problems(cmdline, debug_allowed=debug)
    if problems:
        raise BootPackError("refusing boot-args: " + "; ".join(problems))
    zhyb = zhyb.with_cmdline(cmdline)
    if system_uuid is not None:
        zhyb = zhyb.with_system_uuid(system_uuid)
    new_zhyb = zhyb.to_bytes()
    new_payload = payload[:zhyb.offset] + new_zhyb + payload[zhyb.offset + zhyb.total_size:]

    region = build_kernel_region(stock_kernel, stage0_blob=stage0_blob, frame_macos=frame_macos,
                                 frame_android=frame_android, payload=new_payload,
                                 partition_bytes=partition_bytes)
    header_page = bytearray(stock_boot_a[:PAGE])
    struct.pack_into("<I", header_page, 8, len(region))
    struct.pack_into("<I", header_page, 12, 0)  # no ramdisk
    image = bytes(header_page) + region
    return avb_add_hash_footer(image, partition_size=partition_bytes, partition_name=partition_name,
                               key_pem=key_pem, props=props, salt=salt)


def extract_stock_boot_a(boot_a: bytes) -> bytes:
    """Return a clean stock v4 boot_a image from a stock OR already-dual-boot boot_a.

    In Mode B/C, boot_a already carries `stage0` + ZHYB with code1 patched to branch to stage0.
    Feeding that straight back into `build_kernel_region` would capture the `b stage0` instruction
    as `orig_code1` (looping forever on Android boot). When stage0 metadata is present, slice the
    kernel region at `STAGE0_KERNEL_OFFSET` and restore `orig_code1` from stage0's metadata block.
    """
    if len(boot_a) < PAGE:
        raise BootPackError("boot_a too small")
    head = parse_boot_header(boot_a[:PAGE])
    if head["header_version"] != BOOT_HEADER_VERSION or head["header_size"] != BOOT_HEADER_SIZE:
        raise BootPackError(f"boot_a must be header v4 ({BOOT_HEADER_SIZE} B), got v{head['header_version']}")
    kernel_size = head["kernel_size"]
    if kernel_size <= 0 or PAGE + kernel_size > len(boot_a):
        raise BootPackError("boot_a kernel_size out of range")
    region = boot_a[PAGE:PAGE + kernel_size]
    if kernel_size <= STAGE0_KERNEL_OFFSET + STAGE0_META_IN_BLOB + STAGE0_META_SIZE:
        return boot_a
    try:
        meta = parse_stage0_metadata(
            region[STAGE0_KERNEL_OFFSET:STAGE0_KERNEL_OFFSET + STAGE0_META_IN_BLOB + STAGE0_META_SIZE])
    except BootPackError:
        return boot_a
    orig_code1 = int(meta["orig_code1"])
    raw_kernel = bytearray(region[:STAGE0_KERNEL_OFFSET])
    _check_arm64_image(raw_kernel, "embedded stock kernel")
    struct.pack_into("<I", raw_kernel, 4, orig_code1)
    # Trim trailing zero pages (preserving a non-empty arm64 Image >= 64 KB)
    end = len(raw_kernel)
    while end > 65536 and raw_kernel[end - PAGE:end] == b"\x00" * PAGE:
        end -= PAGE
    header_page = bytearray(boot_a[:PAGE])
    struct.pack_into("<I", header_page, 8, end)
    struct.pack_into("<I", header_page, 12, 0)
    return bytes(header_page) + bytes(raw_kernel[:end])


def stock_avb_props(boot_a: bytes) -> tuple[tuple[str, str], ...]:
    """Read AVB string property descriptors from a stock/existing boot_a, else AVB_DEFAULT_PROPS."""
    try:
        parsed = avb_parse(boot_a)
    except BootPackError:
        return AVB_DEFAULT_PROPS
    props = tuple(
        (d["key"], d["value"])
        for d in parsed.get("descriptors", [])
        if d.get("tag") == "prop" and d.get("key")
    )
    return props or AVB_DEFAULT_PROPS


def parse_boot_a(image: bytes) -> dict:
    """Describe a synthesized/stock boot_a: header, stage0 metadata, ZHYB summary, AVB info."""
    head = parse_boot_header(image[:PAGE])
    out: dict = dict(size=len(image), header=head)
    kernel = image[PAGE:PAGE + head["kernel_size"]]
    payload_off = PAGE + MACOS_KERNEL_OFFSET
    if head["kernel_size"] > MACOS_KERNEL_OFFSET:
        try:
            meta = parse_stage0_metadata(kernel[STAGE0_KERNEL_OFFSET:STAGE0_KERNEL_OFFSET + STAGE0_META_SIZE +
                                                STAGE0_META_IN_BLOB])
            meta["code1_patched"] = struct.unpack_from("<I", kernel, 4)[0]
            meta["image_size"] = struct.unpack_from("<Q", kernel, 0x10)[0]
            out["stage0"] = meta
        except BootPackError:
            out["stage0"] = None
        try:
            payload_len = head["kernel_size"] - MACOS_KERNEL_OFFSET
            z = find_zhyb(image[payload_off:payload_off + payload_len])
            out["zhyb"] = dict(offset=payload_off + z.offset, flags=z.flags, kc_kb=len(z.kdata) // 1024,
                               kc_is_lz4=z.kc_is_lz4, raw_klen=z.raw_klen, adt_bytes=len(z.adt),
                               seed_bytes=len(z.seed), trust_bytes=len(z.trust),
                               cmdline=z.cmdline,
                               cmdline_len=len(z.cmdline.encode("ascii")),
                               cmdline_problems=cmdline_problems(z.cmdline, debug_allowed=True),
                               system_uuid=read_system_uuid(z.adt) if z.adt else None)
        except BootPackError as exc:
            out["zhyb"] = None
            out["zhyb_error"] = str(exc)
    else:
        out["stage0"] = None
        out["zhyb"] = None
    try:
        out["avb"] = avb_parse(image)
    except BootPackError as exc:
        out["avb"] = None
        out["avb_error"] = str(exc)
    return out
