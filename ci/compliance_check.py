#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Compliance gate for foxshuoInstaller release artifacts: zero closed-source, zero stock firmware, zero privacy.

Usage:
    python3 ci/compliance_check.py [--json] [--forbid TEXT]... PATH [PATH ...]

PATH may be a directory (walked recursively), a .tar archive, or a .tar.zst archive (streamed through
the `zstd` CLI).  The gate fails (exit 1) on any violation; exit 2 on usage errors, exit 3 when a
.tar.zst cannot be read because zstd is missing.

Rules
-----
APPLE-SDK-FILE   Apple SDK / KDK trees (MacOSX*.sdk, iPhoneOS*.sdk, *.sdk, SDKSettings.json/plist, KDK)
APPLE-OS-IMAGE   Apple OS images/installers (*.dmg, *.ipsw, *.aea, *.xip, *.pkg)
KERNELCACHE      linked kernel collections / Apple kernelcaches / dyld shared caches
STOCK-FIRMWARE   vendor firmware blobs (Qualcomm .mbn/.mdt/.elf, Wi-Fi, GPU zap, sensors pack, ...)
IDENTITY         per-device identity / calibration partitions (IDENTITY.BIN, persist dumps)
BUILD-PATH       build-machine home paths baked into files (/Users/<name>/, /home/<name>/)
FORBIDDEN-TEXT   extra --forbid strings (private names, hostnames, serial-like tokens)
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

# (rule, [glob patterns]) — matched case-insensitively against the *file name* and the full path.
NAME_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("APPLE-SDK-FILE", ("*.sdk", "sdksettings.json", "sdksettings.plist", "MacOSX*.sdk", "iPhoneOS*.sdk",
                        "kdk*.pkg", "kernel_debug_kit*")),
    ("APPLE-OS-IMAGE", ("*.dmg", "*.dmg.aea", "*.ipsw", "*.aea", "*.xip", "*.pkg")),
    ("KERNELCACHE", ("kernelcache*", "kernelcollection*", "dyld_shared_cache*", "*.kc", "*.kcs")),
    ("STOCK-FIRMWARE", ("*.mbn", "*.mdt", "*.elf", "regdb.bin", "bdwlan*", "amss*.bin", "adsp*.bin",
                        "adsp*.mdt", "gen80000_*", "vpu35*", "novatek_ts_fw*", "aw882xx*",
                        "qdss_trace_config*", "*sensors*.pack", "modem*.bin", "modem*.mdt")),
    ("IDENTITY", ("identity.bin", "persist*.img", "persist*.bin", "*.cal", "devinfo.img")),
)

# Rules that must never match an *archive member name* (directories are allowed to be mentioned).
BUILD_PATH_RE = re.compile(rb"(?<![A-Za-z0-9_.-])/(?:Users|home)/[A-Za-z0-9_.-]{2,}/")
DEFAULT_FORBIDDEN_TEXT: tuple[bytes, ...] = ()
IGNORE_BASENAMES = frozenset({".DS_Store"})


class Violation(dict):
    def __init__(self, rule: str, path: str, detail: str):
        super().__init__(rule=rule, path=path, detail=detail)


def check_name(name: str, *, is_dir: bool = False) -> list[Violation]:
    """Check a member name / relative path.  Directories are only checked for forbidden trees."""
    clean = name.replace("\\", "/")
    lower = clean.lower()
    parts = [p for p in lower.split("/") if p]
    out: list[Violation] = []
    if any(part in ("macosx26.1.sdk", "iphoneos26.5.sdk", "macosx26.2.sdk", "iphoneos26.6.sdk")
           for part in parts) or "sdksettings.json" in parts or "sdksettings.plist" in parts:
        out.append(Violation("APPLE-SDK-FILE", name, "Apple SDK / KDK tree"))
        return out
    if is_dir:
        return out
    base = parts[-1] if parts else ""
    for rule, patterns in NAME_RULES:
        for pat in patterns:
            if fnmatch.fnmatch(base, pat.lower()) or fnmatch.fnmatch(lower, pat.lower()):
                # the project's own AVB test key and UI frames are explicitly allowed
                if rule == "APPLE-OS-IMAGE" and base.endswith(".pem"):
                    continue
                out.append(Violation(rule, name, f"matches forbidden pattern {pat!r}"))
                break
    return out


def check_content(name: str, data: bytes, *, forbidden_text: tuple[bytes, ...] = DEFAULT_FORBIDDEN_TEXT
                  ) -> list[Violation]:
    """Content checks: build-host home paths and caller supplied forbidden strings."""
    out: list[Violation] = []
    if not data:
        return out
    match = BUILD_PATH_RE.search(data)
    if match:
        start = max(0, match.start() - 8)
        out.append(Violation("BUILD-PATH", name,
                             f"contains build-host path near {data[start:match.end() + 16]!r}"))
    for needle in forbidden_text:
        if needle and needle in data:
            out.append(Violation("FORBIDDEN-TEXT", name, f"contains forbidden text {needle!r}"))
    return out


IGNORE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def _allowed_name(rel: str) -> bool:
    """Files that are never shipped and must not be scanned: OS junk and Python bytecode caches
    (.pyc files embed the build machine's absolute source paths)."""
    clean = rel.replace("\\", "/")
    parts = [p for p in clean.split("/") if p]
    if any(p in IGNORE_DIRS for p in parts):
        return True
    base = parts[-1] if parts else ""
    return base in IGNORE_BASENAMES or base.endswith((".pyc", ".pyo"))


def scan_tree(root: Path, *, forbidden_text: tuple[bytes, ...] = DEFAULT_FORBIDDEN_TEXT) -> dict:
    root = Path(root)
    violations: list[Violation] = []
    files = 0
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        # prune interpreter/bytecode caches so .pyc host paths never trip BUILD-PATH
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
        # also check directory names for forbidden SDK trees
        for d in dirnames:
            rel = (Path(dirpath) / d).relative_to(root).as_posix()
            violations.extend(check_name(rel, is_dir=True))
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            rel = p.relative_to(root).as_posix()
            if _allowed_name(rel):
                continue
            files += 1
            violations.extend(check_name(rel))
            try:
                if p.is_symlink():
                    target = os.readlink(p)
                    violations.extend(check_content(rel, target.encode("utf-8", "replace"),
                                                    forbidden_text=forbidden_text))
                    continue
                data = p.read_bytes()
            except OSError as exc:
                violations.append(Violation("READ-ERROR", rel, str(exc)))
                continue
            scanned += len(data)
            violations.extend(check_content(rel, data, forbidden_text=forbidden_text))
    return dict(ok=not violations, files=files, bytes=scanned, violations=violations)


def _scan_tar_members(tf: tarfile.TarFile, prefix: str, forbidden_text: tuple[bytes, ...]) -> dict:
    violations: list[Violation] = []
    files = 0
    scanned = 0
    for member in tf:
        rel = member.name
        if _allowed_name(rel):
            continue
        violations.extend(check_name(rel, is_dir=member.isdir()))
        if not member.isfile():
            continue
        files += 1
        fh = tf.extractfile(member)
        if fh is None:
            continue
        data = fh.read()
        scanned += len(data)
        violations.extend(check_content(f"{prefix}:{rel}", data, forbidden_text=forbidden_text))
    return dict(ok=not violations, files=files, bytes=scanned, violations=violations)


def scan_tar(path: Path, *, forbidden_text: tuple[bytes, ...] = DEFAULT_FORBIDDEN_TEXT) -> dict:
    path = Path(path)
    if str(path).endswith(".zst"):
        zstd = os.environ.get("ZSTD") or "zstd"
        try:
            proc = subprocess.Popen([zstd, "-dc", str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError as exc:
            raise RuntimeError("zstd CLI is required to scan .tar.zst archives") from exc
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                result = _scan_tar_members(tf, path.name, forbidden_text)
        finally:
            if proc.stdout:
                proc.stdout.close()
        stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        if proc.stderr:
            proc.stderr.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"zstd failed on {path}: {stderr.strip()}")
        return result
    with tarfile.open(path, mode="r:*") as tf:
        return _scan_tar_members(tf, path.name, forbidden_text)


def scan_zip(path: Path, *, forbidden_text: tuple[bytes, ...] = DEFAULT_FORBIDDEN_TEXT) -> dict:
    """Scan members of a .zip archive (file names + uncompressed contents)."""
    path = Path(path)
    violations: list[Violation] = []
    files = 0
    scanned = 0
    try:
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                rel = info.filename
                if _allowed_name(rel):
                    continue
                violations.extend(check_name(rel, is_dir=info.is_dir()))
                if info.is_dir():
                    continue
                files += 1
                try:
                    data = zf.read(info)
                except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                    violations.append(Violation("READ-ERROR", rel, str(exc)))
                    continue
                scanned += len(data)
                violations.extend(check_content(f"{path.name}:{rel}", data, forbidden_text=forbidden_text))
    except (OSError, zipfile.BadZipFile) as exc:
        return dict(ok=False, files=0, bytes=0,
                    violations=[Violation("UNREADABLE", path.name, str(exc))])
    return dict(ok=not violations, files=files, bytes=scanned, violations=violations)


def scan_path(path: Path, *, forbidden_text: tuple[bytes, ...] = DEFAULT_FORBIDDEN_TEXT) -> dict:
    path = Path(path)
    if path.is_dir():
        return scan_tree(path, forbidden_text=forbidden_text)
    if path.is_file():
        if str(path).endswith((".tar", ".tar.gz", ".tgz", ".tar.zst", ".tar.xz")):
            return scan_tar(path, forbidden_text=forbidden_text)
        if str(path).lower().endswith(".zip"):
            return scan_zip(path, forbidden_text=forbidden_text)
        rel = path.name
        violations = check_name(rel)
        data = path.read_bytes()
        violations.extend(check_content(rel, data, forbidden_text=forbidden_text))
        return dict(ok=not violations, files=1, bytes=len(data), violations=violations)
    return dict(ok=False, files=0, bytes=0,
                violations=[Violation("NOT-FOUND", str(path), "path does not exist")])


def scan_many(paths, *, forbidden_text: tuple[bytes, ...] = DEFAULT_FORBIDDEN_TEXT) -> dict:
    results = []
    for p in paths:
        res = scan_path(Path(p), forbidden_text=forbidden_text)
        res["path"] = str(p)
        results.append(res)
    violations = [v for r in results for v in r["violations"]]
    return dict(ok=not violations, results=results, violations=violations)


def summarize(report: dict) -> str:
    lines = []
    for res in report["results"]:
        status = "PASS" if res["ok"] else "FAIL"
        lines.append(f"[{status}] {res['path']}: {res['files']} files, {res['bytes'] / 1048576:.2f} MiB, "
                     f"{len(res['violations'])} violation(s)")
        for v in res["violations"][:50]:
            lines.append(f"    [{v['rule']}] {v['path']}: {v['detail']}")
        if len(res["violations"]) > 50:
            lines.append(f"    ... and {len(res['violations']) - 50} more")
    lines.append("compliance gate: " + ("PASS" if report["ok"] else "FAIL"))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+", help="directories, files, .tar or .tar.zst archives")
    ap.add_argument("--forbid", action="append", default=[], help="extra forbidden text (repeatable)")
    ap.add_argument("--forbid-file", type=Path, help="file with one forbidden text per line")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    extra = [s.encode("utf-8") for s in args.forbid if s]
    if args.forbid_file:
        extra += [line.strip().encode("utf-8") for line in args.forbid_file.read_text(encoding="utf-8").splitlines()
                  if line.strip() and not line.startswith("#")]
    forbidden = tuple(extra)
    try:
        report = scan_many(args.paths, forbidden_text=forbidden)
    except RuntimeError as exc:
        print(f"compliance check error: {exc}", file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(summarize(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
