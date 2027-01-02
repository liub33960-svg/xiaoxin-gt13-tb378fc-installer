# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Assemble a 96 MiB dual-boot `boot_a` image from prebuilt open-source parts (no SDK/KDK/Xcode).

Parts layout (a directory, or the same relative names in a mapping):

    boot/stage0_bento_zhiyu.bin      stage0 bento menu (<= 8192 B, zero relocations)
    boot/menu_macos.rgb565           1752x1095 RGB565 frame shown for macOS
    boot/menu_android.rgb565         1752x1095 RGB565 frame shown for Android
    boot/zhiyu-xnu-shim.bin          bare-metal shim (ARM64 Image header + appended ZHYB)
    boot/avb_testkey_rsa4096.pem     optional AVB signing key; bundled test key if absent
    kernel/zhiyu-26c91.adt           ADT (System volume UUID replaced dynamically)
    kernel/kernelcollection.lz4      pre-compressed kernel collection (preferred)
    kernel/kernelcollection.raw_size ASCII decimal raw size of the collection (with the .lz4)
    kernel/kernelcollection.bin      raw kernel collection (compressed here via the `lz4` CLI)
    kernel/seed.bin, trust.bin, addon.bin, policy.bin   optional ZHYB payload slots

The kernel region layout and the AVB footer are produced by `boot_pack.build_boot_a`; this module
only turns a parts tree into the payload (shim padded to its header image_size + ZHYB bundle) and
verifies the finished image against the boot-args / UUID policy.
"""
from __future__ import annotations

import struct
from pathlib import Path
from typing import Mapping

from . import boot_pack as bp
from .board import RESOURCES, V2_ROOT

DEFAULT_KEY_PATH = RESOURCES / "keys" / "avb_testkey_rsa4096.pem"

STAGE0 = "boot/stage0_bento_zhiyu.bin"
FRAME_MACOS = "boot/menu_macos.rgb565"
FRAME_ANDROID = "boot/menu_android.rgb565"
SHIM = "boot/zhiyu-xnu-shim.bin"
KEY = "boot/avb_testkey_rsa4096.pem"
ADT = "kernel/zhiyu-26c91.adt"
KC_LZ4 = "kernel/kernelcollection.lz4"
KC_RAW = "kernel/kernelcollection.bin"
KC_RAW_SIZE = "kernel/kernelcollection.raw_size"
SEED = "kernel/seed.bin"
TRUST = "kernel/trust.bin"
ADDON = "kernel/addon.bin"
POLICY = "kernel/policy.bin"

REQUIRED = (STAGE0, FRAME_MACOS, FRAME_ANDROID, SHIM, ADT)


class PartsError(ValueError):
    pass


def load_parts(directory) -> dict:
    """Read every regular file under DIRECTORY into {posix relative path: bytes}."""
    root = Path(directory)
    if not root.is_dir():
        raise PartsError(f"parts directory not found: {root}")
    parts = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            parts[path.relative_to(root).as_posix()] = path.read_bytes()
    return parts


def _as_parts(parts) -> dict:
    if isinstance(parts, (str, Path)):
        return load_parts(parts)
    if isinstance(parts, Mapping):
        return dict(parts)
    raise PartsError("parts must be a directory or a {name: bytes} mapping")


def check_parts(parts) -> list:
    parts = _as_parts(parts)
    missing = [name for name in REQUIRED if name not in parts]
    if missing:
        return [f"missing part: {name}" for name in missing]
    problems = []
    if KC_LZ4 not in parts and KC_RAW not in parts:
        problems.append(f"neither {KC_LZ4} nor {KC_RAW} present")
    if KC_LZ4 in parts and KC_RAW_SIZE not in parts:
        problems.append(f"{KC_LZ4} needs {KC_RAW_SIZE} (raw collection size)")
    if not 0 < len(parts[STAGE0]) <= 8192:
        problems.append(f"{STAGE0} is {len(parts[STAGE0])} B (must be 1..8192 B)")
    for name in (FRAME_MACOS, FRAME_ANDROID):
        if name in parts and len(parts[name]) != bp.FRAME_BYTES:
            problems.append(f"{name} is {len(parts[name])} B, expected {bp.FRAME_BYTES} B (1752x1095 RGB565)")
    if SHIM in parts:
        shim = parts[SHIM]
        if len(shim) < 64 or shim[0x38:0x3C] != bp.ARM64_IMAGE_MAGIC:
            problems.append(f"{SHIM} has no ARM64 Image magic at 0x38")
        else:
            size, = struct.unpack_from("<Q", shim, 0x10)
            if size < len(shim):
                problems.append(f"{SHIM} header image_size {size:#x} < file size {len(shim):#x}")
    if ADT in parts:
        try:
            bp.read_system_uuid(parts[ADT])
        except bp.BootPackError as exc:
            problems.append(f"{ADT}: {exc}")
    return problems


def _raw_kc_size(text: bytes) -> int:
    try:
        value = int(text.decode("ascii").strip().split()[0])
    except (UnicodeDecodeError, ValueError, IndexError) as exc:
        raise PartsError(f"{KC_RAW_SIZE} must be a decimal byte count") from exc
    if value <= 0:
        raise PartsError(f"{KC_RAW_SIZE} must be positive")
    return value


def build_payload(parts, *, debug: bool = False, cmdline: str | None = None,
                  lz4_bin: str | None = None) -> bytes:
    """Build the v2 kernel payload: shim (padded to its Image image_size) followed by a ZHYB bundle."""
    parts = _as_parts(parts)
    problems = check_parts(parts)
    if problems:
        raise PartsError("invalid parts: " + "; ".join(problems))
    cmd = bp.build_cmdline(debug=debug) if cmdline is None else cmdline
    adt = parts[ADT]
    extra = dict(seed=parts.get(SEED, b""), trust=parts.get(TRUST, b""),
                 addon=parts.get(ADDON, b""), policy=parts.get(POLICY, b""))
    if KC_LZ4 in parts:
        raw_klen = _raw_kc_size(parts[KC_RAW_SIZE])
        zhyb = bp.Zhyb(flags=bp.ZHYB_FLAG_KC_LZ4, kdata=parts[KC_LZ4], adt=adt, raw_klen=raw_klen,
                       cmdline=cmd, **extra)
        bundle = zhyb.to_bytes()
    else:
        # raw collection: compress with the lz4 CLI (same flags as the reference build)
        bundle = bp.build_zhyb(parts[KC_RAW], adt, cmdline=cmd, compress=True, lz4_bin=lz4_bin, **extra)

    shim = parts[SHIM]
    shim_size, = struct.unpack_from("<Q", shim, 0x10)
    combined = bytearray(shim) + bytes(shim_size - len(shim)) + bundle
    padded = (len(combined) + bp.PAGE - 1) & ~(bp.PAGE - 1)
    combined += bytes(padded - len(combined))
    struct.pack_into("<Q", combined, 0x10, padded)  # Image.image_size covers the appended bundle
    return bytes(combined)


def assemble_boot_a(parts, stock_boot_a: bytes, *, debug: bool = False, system_uuid: str | None = None,
                    key_pem: str | bytes | None = None, salt: bytes | None = None,
                    partition_bytes: int = bp.PARTITION_BYTES, payload: bytes | None = None,
                    props: tuple[tuple[str, str], ...] | None = None) -> bytes:
    """Synthesize the complete AVB-signed boot_a from a parts tree and the device's stock boot_a."""
    parts = _as_parts(parts)
    if key_pem is None:
        key_pem = parts.get(KEY) or DEFAULT_KEY_PATH.read_text(encoding="utf-8")
    if payload is None:
        payload = build_payload(parts, debug=debug)
    avb_props = bp.stock_avb_props(stock_boot_a) if props is None else props
    clean_stock = bp.extract_stock_boot_a(stock_boot_a)
    return bp.build_boot_a(
        clean_stock, stage0_blob=parts[STAGE0], frame_macos=parts[FRAME_MACOS],
        frame_android=parts[FRAME_ANDROID], payload=payload, key_pem=key_pem, debug=debug,
        system_uuid=system_uuid, salt=salt if salt is not None else b"\x00" * 32,
        partition_bytes=partition_bytes, props=avb_props)


def verify_boot_a(image: bytes, *, key_pem: str | bytes | None = None, debug: bool = False,
                  system_uuid: str | None = None, partition_bytes: int = bp.PARTITION_BYTES) -> dict:
    """Check a finished boot_a against size, AVB signature, stage0/ZHYB presence and the boot-args policy."""
    problems: list[str] = []
    if len(image) != partition_bytes:
        problems.append(f"image is {len(image)} B, expected {partition_bytes} B ({partition_bytes >> 20} MiB)")
    avb = bp.avb_verify(image, key_pem)
    if not avb["ok"]:
        problems.extend("avb: " + p for p in avb["problems"])
    parsed = None
    try:
        parsed = bp.parse_boot_a(image)
    except bp.BootPackError as exc:
        problems.append(f"boot image: {exc}")
    zhyb_summary = None
    if parsed is not None:
        if not parsed.get("stage0"):
            problems.append("stage0 metadata block missing at the bento offset")
        zhyb_summary = parsed.get("zhyb")
        if not zhyb_summary:
            problems.append("ZHYB bundle missing: " + str(parsed.get("zhyb_error", "unknown")))
        else:
            problems.extend("boot-args: " + p for p in
                            bp.cmdline_problems(zhyb_summary["cmdline"], debug_allowed=debug))
            if system_uuid is not None:
                want = bp.canonical_uuid(system_uuid)
                if zhyb_summary.get("system_uuid") != want:
                    problems.append(f"ADT System UUID is {zhyb_summary.get('system_uuid')}, expected {want}")
    return dict(ok=not problems, problems=problems, parsed=parsed, zhyb=zhyb_summary)
