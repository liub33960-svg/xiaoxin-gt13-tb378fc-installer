# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Pure-stdlib TrustCache helpers for the on-tablet Pad boot_a updater.

Builds the Apple sidecar bundle from the pinned trust-cache members, parses existing v2 TrustCache bundles, computes
CDHashes of Mach-O files without the Linux macho-inventory binary, and synthesizes the merged TrustCache blob that goes
into the rebuilt boot_a's ZHYB payload.
"""
from __future__ import annotations

import hashlib
import os
import struct
import uuid
from pathlib import Path

PAGE = 4096
MH_MAGIC_64 = 0xFEEDFACF
FAT_MAGIC = 0xCAFEBABE
FAT_MAGIC_64 = 0xCAFEBABF
LC_CODE_SIGNATURE = 0x1D
CSMAGIC_EMBEDDED_SIGNATURE = 0xFADE0CC0
CSMAGIC_CODEDIRECTORY = 0xFADE0C02
_ALGORITHMS = {1: "sha1", 2: "sha256", 3: "sha256", 4: "sha384"}
_RANK = {1: 1, 3: 2, 2: 3, 4: 4}


class TrustError(ValueError):
    pass


# ---------------------------------------------------------------------------------------------
# Apple trust-cache sidecar
# ---------------------------------------------------------------------------------------------
def _der_field(blob: bytes, at: int, tag: int) -> tuple[bytes, int]:
    if at + 2 > len(blob) or blob[at] != tag:
        raise TrustError("unexpected DER field")
    size = blob[at + 1]
    at += 2
    if size >= 128:
        count = size - 128
        if not 1 <= count <= 4 or at + count > len(blob):
            raise TrustError("invalid DER length")
        size = int.from_bytes(blob[at:at + count], "big")
        at += count
    if at + size > len(blob):
        raise TrustError("truncated DER field")
    return blob[at:at + size], at + size


def apple_bundle(cache: Path, members: list[dict]) -> bytes:
    """The 3-module Apple trust-cache bundle from the pinned Static/SystemTrustCache/AppTrustCache members."""
    modules = []
    kinds = {
        "StaticTrustCache": b"trst",
        "Cryptex1,SystemTrustCache": b"trcs",
        "Cryptex1,AppTrustCache": b"trca",
    }
    for name, expected in kinds.items():
        pin = next((m for m in members if m.get("component") == name), None)
        if pin is None:
            raise TrustError(f"apple lock has no {name} member")
        raw = (Path(cache) / pin["file"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != pin["sha256"]:
            raise TrustError(f"{name}: digest mismatch")
        seq, end = _der_field(raw, 0, 0x30)
        magic, pos = _der_field(seq, 0, 0x16)
        kind, pos = _der_field(seq, pos, 0x16)
        _, pos = _der_field(seq, pos, 0x16)
        data, _ = _der_field(seq, pos, 0x04)
        if end != len(raw) or (magic, kind) != (b"IM4P", expected):
            raise TrustError(f"{name}: invalid IM4P")
        version, _, count = struct.unpack_from("<I16sI", data)
        if version != 2 or len(data) != 24 + count * 24:
            raise TrustError(f"{name}: invalid trust cache")
        modules.append(data)
    a, b, c = map(len, modules)
    return struct.pack("<4I", 3, 16, 16 + a, 16 + a + b) + b"".join(modules)


# ---------------------------------------------------------------------------------------------
# v2 TrustCache bundle parsing / merging
# ---------------------------------------------------------------------------------------------
def split_modules(blob: bytes) -> list[bytes]:
    if not blob:
        return []
    if len(blob) < 4:
        raise TrustError("trust cache bundle shorter than its header")
    count, = struct.unpack_from("<I", blob, 0)
    if count < 1 or 4 + 4 * count > len(blob):
        raise TrustError("invalid trust-cache module table")
    starts = list(struct.unpack_from(f"<{count}I", blob, 4))
    if starts[0] != 4 + 4 * count or starts != sorted(set(starts)):
        raise TrustError("invalid trust-cache module offsets")
    return [blob[a:b] for a, b in zip(starts, (*starts[1:], len(blob)))]


def bundle_from_modules(modules: list[bytes]) -> bytes:
    modules = [m for m in modules if m]
    if not modules:
        return b""
    cursor = 4 + 4 * len(modules)
    head = [len(modules)]
    for module in modules:
        head.append(cursor)
        cursor += len(module)
    return struct.pack(f"<{len(head)}I", *head) + b"".join(modules)


def merge_bundles(*blobs: bytes) -> bytes:
    modules: list[bytes] = []
    for blob in blobs:
        if not blob:
            continue
        try:
            for module in split_modules(blob):
                if module not in modules:
                    modules.append(module)
        except TrustError:
            continue
    return bundle_from_modules(modules)


def trusted_entries(blob: bytes) -> set[tuple[bytes, int]]:
    entries: set[tuple[bytes, int]] = set()
    if not blob:
        return entries
    for module in split_modules(blob):
        if len(module) < 24:
            raise TrustError("truncated trust-cache module")
        version, _, count = struct.unpack_from("<I16sI", module)
        if version != 2 or len(module) != 24 + 24 * count:
            raise TrustError("expected version-2 trust cache")
        for i in range(count):
            at = 24 + 24 * i
            entries.add((bytes(module[at:at + 20]), int(module[at + 20])))
    return entries


def make_trust(entries, base: bytes) -> bytes:
    """Append a new module with ENTRIES not already trusted by BASE, keeping BASE's modules intact."""
    base_modules = split_modules(base) if base else []
    already = trusted_entries(base)
    new = sorted({(bytes(h), int(t)) for h, t in entries} - already)
    layers: list[bytes] = []
    if new:
        raw = b"".join(h + bytes([t, 0, 0, 0]) for h, t in new)
        identifier = uuid.uuid5(uuid.NAMESPACE_URL, "onepluspad-2pro-macos:" + hashlib.sha256(raw).hexdigest())
        layers.append(struct.pack("<I16sI", 2, identifier.bytes, len(new)) + raw)
    layers.extend(base_modules)
    return bundle_from_modules(layers)


# ---------------------------------------------------------------------------------------------
# Mach-O CDHash parsing (pure Python equivalent of image/macho_inventory.c)
# ---------------------------------------------------------------------------------------------
def _u32(data: bytes, offset: int, big_endian: bool = False) -> int:
    return struct.unpack_from(">I" if big_endian else "<I", data, offset)[0]


def _u64(data: bytes, offset: int, big_endian: bool = False) -> int:
    return struct.unpack_from(">Q" if big_endian else "<Q", data, offset)[0]


def _thin_cdhash(data: bytes) -> tuple[bytes, int, int, int] | None:
    """Return (digest20, algorithm, cpu_type, filetype) for a thin 64-bit Mach-O, or None if unsigned."""
    if len(data) < 32:
        return None
    magic = _u32(data, 0)
    if magic not in (MH_MAGIC_64, 0xCFFAEDFE):
        return None
    big_endian = magic == 0xCFFAEDFE
    ncmds = _u32(data, 16, big_endian)
    sizeofcmds = _u32(data, 20, big_endian)
    if 32 + sizeofcmds > len(data):
        return None
    cpu = _u32(data, 4, big_endian)
    filetype = _u32(data, 12, big_endian)
    offset = 32
    sig_off = sig_len = None
    for _ in range(ncmds):
        if offset + 8 > 32 + sizeofcmds:
            break
        cmd = _u32(data, offset, big_endian)
        size = _u32(data, offset + 4, big_endian)
        if size < 8 or offset + size > 32 + sizeofcmds:
            break
        if cmd == LC_CODE_SIGNATURE and size >= 16:
            sig_off = _u32(data, offset + 8, big_endian)
            sig_len = _u32(data, offset + 12, big_endian)
        offset += size
    if sig_off is None or sig_len is None or sig_off + sig_len > len(data):
        return None
    sig = data[sig_off:sig_off + sig_len]
    if len(sig) < 12 or _u32(sig, 0, True) != CSMAGIC_EMBEDDED_SIGNATURE:
        return None
    count = _u32(sig, 8, True)
    if 12 + 8 * count > len(sig):
        return None
    best = (0, None)
    for i in range(count):
        kind = _u32(sig, 12 + 8 * i, True)
        pos = _u32(sig, 16 + 8 * i, True)
        if kind != CSMAGIC_CODEDIRECTORY or pos + 44 > len(sig):
            continue
        length = _u32(sig, pos + 4, True)
        if pos + length > len(sig) or length < 44:
            continue
        alg = sig[pos + 37]
        name = _ALGORITHMS.get(alg)
        if not name:
            continue
        digest = hashlib.new(name, sig[pos:pos + length]).digest()[:20]
        if _RANK[alg] > best[0]:
            best = (_RANK[alg], (digest, alg, cpu, filetype))
    return best[1]


def cdhash_slices(data: bytes) -> list[tuple[bytes, int, int, int]]:
    """All signed slices of a Mach-O (thin or FAT): (digest20, algorithm, cpu, filetype)."""
    if len(data) < 4:
        return []
    magic = _u32(data, 0, True)
    if magic in (FAT_MAGIC, FAT_MAGIC_64):
        if len(data) < 8:
            return []
        count = _u32(data, 4, True)
        is64 = magic == FAT_MAGIC_64
        step = 32 if is64 else 20
        if count == 0 or 8 + count * step > len(data):
            return []
        out = []
        for i in range(count):
            base = 8 + i * step
            off = _u64(data, base + 8, True) if is64 else _u32(data, base + 8, True)
            size = _u64(data, base + 16, True) if is64 else _u32(data, base + 12, True)
            if off + size <= len(data):
                r = _thin_cdhash(data[off:off + size])
                if r is not None:
                    out.append(r)
        return out
    if len(data) >= 4 and _u32(data, 0) in (MH_MAGIC_64, 0xCFFAEDFE):
        r = _thin_cdhash(data)
        return [r] if r is not None else []
    return []


def entries_for_file(path: Path) -> set[tuple[bytes, int]]:
    try:
        with open(path, "rb") as fh:
            head = fh.read(4)
            if len(head) < 4:
                return set()
            if head[:4] == b"\xca\xfe\xba\xbe" or head[:4] == b"\xca\xfe\xba\xbf":
                data = head + fh.read()
            elif head == b"\xcf\xfa\xed\xfe" or head == b"\xfe\xed\xfa\xcf":
                data = head + fh.read()
            else:
                return set()
    except OSError:
        return set()
    return {(r[0], r[1]) for r in cdhash_slices(data)}


def entries_for_tree(root: Path, *, skip_dir_names: frozenset[str] = frozenset(),
                      skip_rel_prefixes: tuple[str, ...] = ()) -> set[tuple[bytes, int]]:
    """CDHashes of every signed Mach-O under ROOT (regular files, symlinks not followed)."""
    root = Path(root)
    entries: set[tuple[bytes, int]] = set()
    if not root.is_dir():
        return entries
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in skip_dir_names
            and not (rel_dir == "." and d in skip_rel_prefixes)
            and not (rel_dir != "." and any(
                os.path.join(rel_dir, d).replace(os.sep, "/").startswith(p.rstrip("/") + "/")
                for p in skip_rel_prefixes))
        )
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            entries |= entries_for_file(Path(path))
    return entries


def system_entries(macos_root: Path) -> set[tuple[bytes, int]]:
    """Signed Mach-O entries of the running macOS System + Preboot volumes (read from mounted paths)."""
    root = Path(macos_root)
    entries: set[tuple[bytes, int]] = set()
    targets = [
        (root / "System", frozenset({"Volumes"}), ("Templates",)),
        (root / "System/Volumes/Preboot", frozenset(), ()),
        (root / "usr", frozenset(), ("local",)),
        (root / "bin", frozenset(), ()),
        (root / "sbin", frozenset(), ()),
    ]
    for path, skip_names, skip_prefixes in targets:
        if path.is_dir():
            entries |= entries_for_tree(path, skip_dir_names=skip_names, skip_rel_prefixes=skip_prefixes)
    return entries
