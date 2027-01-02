# SPDX-License-Identifier: BSD-2-Clause-Patent
"""TB378FC stock firmware manifest verification (13 files) + per-device sm8750-sensors.pack sanity check.

Digests live in resources/firmware/tb378fc.toml; the binaries themselves are extracted from the user's
own tablet (or ZUXOS image) and never shipped.

Each manifest entry carries a *list* of accepted SHA-256 digests (`sha256 = [...]`) so more than one
official ZUXOS build can pass strict verification.  Unknown OEM builds are accepted only with
--allow-unlisted and are reported as "unlisted" (structural check only), so a later ZUXOS release
does not fail hard on a missing digest entry.
"""
from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path

from .board import RESOURCES

SENSOR_PACK_MAGIC = b"SSCPACK1"
_HEX = frozenset("0123456789abcdef")


def _valid_digest(value: str) -> bool:
    return len(value) == 64 and all(c in _HEX for c in value)


def _normalise_digests(raw) -> tuple[str, ...]:
    """Accept a single digest string (legacy) or a list of digests; de-duplicate, keep order."""
    values = [raw] if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for value in values:
        digest = str(value).strip().lower()
        if not _valid_digest(digest):
            raise ValueError(f"invalid SHA-256 digest in firmware manifest: {value!r}")
        if digest not in out:
            out.append(digest)
    if not out:
        raise ValueError("firmware manifest entry has an empty sha256 list")
    return tuple(out)


def load_manifest(path: Path | None = None) -> dict:
    path = path or (RESOURCES / "firmware" / "tb378fc.toml")
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    files = []
    for f in data["file"]:
        files.append(dict(path=str(f["path"]), size=int(f["size"]), sha256=_normalise_digests(f["sha256"])))
    return dict(release=data.get("release", ""), files=files)


def _structural_ok(rel: str, data: bytes) -> tuple[bool, str]:
    if not data:
        return False, "empty file"
    if rel.endswith(".elf") and not data.startswith(b"\x7fELF"):
        return False, "expected ELF magic"
    return True, "structural check only (digest not listed)"


def verify_dir(directory, *, allow_unlisted: bool = False, manifest: dict | None = None) -> dict:
    """Verify the 13 stock firmware files under DIRECTORY (relative paths as in the manifest).

    A file passes when its SHA-256 matches *any* digest in its accepted whitelist.
    """
    directory = Path(directory)
    manifest = manifest or load_manifest()
    results = []
    ok = True
    for item in manifest["files"]:
        accepted = _normalise_digests(item["sha256"])
        path = directory / item["path"]
        if not path.is_file():
            results.append(dict(path=item["path"], status="missing", detail=f"not found under {directory}"))
            ok = False
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        size_ok = len(data) == item["size"]
        if digest in accepted and size_ok:
            results.append(dict(path=item["path"], status="ok", detail="",
                                matched=digest, accepted=len(accepted)))
        elif allow_unlisted:
            good, detail = _structural_ok(item["path"], data)
            size_note = "" if size_ok else f" (size {len(data)} != expected {item['size']})"
            results.append(dict(path=item["path"], status="unlisted" if good else "mismatch",
                                detail=f"sha256 {digest} not in {len(accepted)} accepted digest(s){size_note}; {detail}",
                                accepted=len(accepted)))
            if not good:
                ok = False
        elif not size_ok:
            results.append(dict(path=item["path"], status="mismatch",
                                detail=f"size {len(data)} != expected {item['size']}"))
            ok = False
        else:
            results.append(dict(path=item["path"], status="mismatch",
                                detail=f"sha256 {digest} not in {len(accepted)} accepted digest(s)",
                                accepted=len(accepted)))
            ok = False
    return dict(ok=ok, release=manifest["release"], files=results,
                ok_count=sum(1 for r in results if r["status"] == "ok"),
                unlisted=sum(1 for r in results if r["status"] == "unlisted"),
                total=len(results))


def check_sensor_pack(path) -> dict:
    """Sanity-check a built sm8750-sensors.pack (SSCPACK1 header)."""
    path = Path(path)
    if not path.is_file():
        return dict(ok=False, detail="missing")
    head = path.read_bytes()[:64]
    if not head.startswith(SENSOR_PACK_MAGIC):
        return dict(ok=False, detail="bad SSCPACK1 magic")
    if len(head) < 40:
        return dict(ok=False, detail="truncated header")
    return dict(ok=True, detail=f"{path.stat().st_size} bytes")


def summarize(result: dict) -> str:
    lines = [f"firmware manifest {result['release']}: {result['ok_count']}/{result['total']} ok"
             + (f", {result['unlisted']} unlisted" if result.get("unlisted") else "")
             + f" -> {'PASS' if result['ok'] else 'FAIL'}"]
    for r in result["files"]:
        if r["status"] != "ok":
            lines.append(f"  [{r['status']}] {r['path']}: {r['detail']}")
    return "\n".join(lines)
