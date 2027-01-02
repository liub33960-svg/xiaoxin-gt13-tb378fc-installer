#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build the lightweight Pad local-update assets that ride along with a GitHub Release.

The Pad already booted the release's ``boot_a`` (kernel + project image).  ``foxshuoControl`` can update the
user-space pieces without reflashing ``boot_a``; this tool turns the built userland archive into small,
independently downloadable + SHA-256 verifiable packages and writes ``pad-update-manifest.json`` describing
them and the release baseline:

    pad-update-manifest.json       release version, kernel / TurnipMetal / boot_a baseline, component digests
    foxshuoControl.app.zip         top-level foxshuoControl.app/ (compatible with the existing updater)
    foxshuoCamera.app.zip          top-level foxshuoCamera.app/
    ErhaiTouchKeyboard.tar.gz      Library/Input Methods/ErhaiTouchKeyboard.app + erhai-osk + LaunchAgents
    zhiyu-dsp.tar.gz               usr/local/bin/zhiyu-dsp + LaunchAgent plist
    foxshuo-defaults.tar.gz        zhiyu-dsp.conf preset + image/system-settings list

Usage:
    python3 ci/pad_update.py build --dist DIST --release RELEASE [--repo REPO]
                                   [--version V] [--tag TAG] [--commit SHA]

All packages are scanned by ci/compliance_check.py before they are written.  No Apple SDK/OS files, stock
firmware or build-host home paths are allowed in them.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import plistlib
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
DEFAULT_REPO = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import compliance_check  # noqa: E402

SCHEMA = 1
DEFAULT_EPOCH = 1794009600  # 2026-11-07T00:00:00Z (same fixed mtime as package_prebuilt.py)
MANIFEST_NAME = "pad-update-manifest.json"
DEFAULTS_NAME = "foxshuo-defaults.tar.gz"
UPDATER_NAME = "foxshuo-pad-updater.tar.gz"
COMPONENT_FILES = {
    "foxshuoControl": "foxshuoControl.app.zip",
    "foxshuoCamera": "foxshuoCamera.app.zip",
    "ErhaiTouchKeyboard": "ErhaiTouchKeyboard.tar.gz",
    "zhiyu-dsp": "zhiyu-dsp.tar.gz",
}
PAD_ASSETS = (MANIFEST_NAME, *COMPONENT_FILES.values(), DEFAULTS_NAME, UPDATER_NAME)


class PadUpdateError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tree_digest(directory: Path) -> str:
    """Stable digest of a directory tree (relative paths + modes + file bytes)."""
    directory = Path(directory)
    h = hashlib.sha256()
    for p in sorted(directory.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(directory).as_posix()
        h.update(rel.encode("utf-8") + b"\0")
        h.update(f"{p.stat().st_mode & 0o777:o}".encode("ascii") + b"\0")
        h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def _extract_tar(tf: tarfile.TarFile, dest: Path) -> None:
    dest = dest.resolve()
    for member in tf:
        raw = PurePosixPath(member.name)
        parts = [p for p in raw.parts if p not in ("", ".")]
        if raw.is_absolute() or ".." in parts or not parts:
            raise PadUpdateError(f"unsafe archive member: {member.name!r}")
        target = dest.joinpath(*parts)
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            os.chmod(target, (member.mode & 0o777) | 0o700)
        elif member.isfile():
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            with open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(target, (member.mode & 0o777) or 0o644)
        elif member.issym():
            link = PurePosixPath(member.linkname)
            if link.is_absolute() or ".." in link.parts:
                raise PadUpdateError(f"unsafe symlink {member.name!r} -> {member.linkname!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                target.unlink()
            os.symlink(member.linkname, target)


def extract_archive(archive: Path, dest: Path) -> None:
    """Safely extract a .tar.zst / .tar.gz / .tar archive into DEST."""
    archive = Path(archive)
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    if archive.name.endswith(".zst"):
        zstd = os.environ.get("ZSTD") or shutil.which("zstd")
        if not zstd:
            raise PadUpdateError("zstd CLI is required to read .tar.zst archives")
        proc = subprocess.Popen([zstd, "-dc", str(archive)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        error = None
        try:
            assert proc.stdout is not None
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                _extract_tar(tf, dest)
        except Exception as exc:  # noqa: BLE001 — preserve the real error after reaping zstd
            error = exc
        finally:
            if proc.stdout:
                proc.stdout.close()
            stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            if proc.stderr:
                proc.stderr.close()
            rc = proc.wait()
        if error is not None:
            if rc != 0:
                raise PadUpdateError(f"zstd failed on {archive}: {stderr.strip()}") from error
            raise error
        if rc != 0:
            raise PadUpdateError(f"zstd failed on {archive}: {stderr.strip()}")
    else:
        with tarfile.open(archive, mode="r:*") as tf:
            _extract_tar(tf, dest)


def _find_path(root: Path, name: str, *, is_dir: bool | None = None, prefer: str | None = None) -> Path | None:
    matches = []
    for p in root.rglob(name):
        if is_dir is True and not p.is_dir():
            continue
        if is_dir is False and not p.is_file():
            continue
        matches.append(p)
    if not matches:
        return None

    def key(p: Path):
        rel = p.relative_to(root)
        parts = rel.parts
        preferred = 2
        if prefer:
            low = prefer.lower()
            if any(part.lower() == low for part in parts):
                preferred = 0
            elif any(low in part.lower() for part in parts):
                preferred = 1
            else:
                preferred = 2
        return (preferred, len(parts), rel.as_posix())

    return sorted(matches, key=key)[0]


def _copy_file(src: Path, dst: Path, mode: int | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    os.chmod(dst, mode if mode is not None else (src.stat().st_mode & 0o777) or 0o644)


def _copy_tree(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns(".DS_Store"))


def _plist_version(app: Path) -> str:
    info = app / "Contents" / "Info.plist"
    if not info.is_file():
        return "0.0.0"
    try:
        data = plistlib.loads(info.read_bytes())
    except Exception:  # noqa: BLE001 — malformed fixture should not crash packaging
        return "0.0.0"
    version = data.get("CFBundleShortVersionString") or data.get("CFBundleVersion") or "0.0.0"
    return str(version)


def _plist_identifier(app: Path) -> str | None:
    info = app / "Contents" / "Info.plist"
    try:
        data = plistlib.loads(info.read_bytes())
    except Exception:  # noqa: BLE001
        return None
    value = data.get("CFBundleIdentifier")
    return str(value) if value else None


def _dsp_version(repo: Path, conf: Path | None) -> str:
    candidates = []
    if conf and conf.is_file():
        candidates.append(conf)
    candidates.append(repo / "apps" / "zhiyuDsp" / "zhiyu-dsp.conf")
    for candidate in candidates:
        if not candidate.is_file():
            continue
        text = candidate.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"zhiyu-dsp\s+v(\d+(?:\.\d+)*)", text, re.IGNORECASE)
        if match:
            return match.group(1)
    try:
        return (repo / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"


def _net_string(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.rstrip(b"\0").decode("utf-8", "replace")
    if isinstance(value, str):
        return value.rstrip("\0")
    return str(value)


def _firmware_identity(repo: Path, version: str, short_rev: str) -> tuple[str, str]:
    """Return (system-firmware-version, firmware-version) exactly as injected into boot_a's /chosen."""
    project_name = "XiaoxinPad-Pro-GT13-macOS"
    try:
        board = (repo / "boards" / "zhiyu" / "board.toml").read_text(encoding="utf-8")
        m = re.search(r'^name\s*=\s*"([^"]+)"', board, re.M)
        if m:
            project_name = m.group(1)
    except OSError:
        pass
    loader = "DarwinBoot / UEFI"
    try:
        pin = (repo / "pins" / "firmware.lock.toml").read_text(encoding="utf-8")
        commits = re.findall(r'^\s*commit\s*=\s*"([0-9a-fA-F]+)"', pin, re.M)
        darwinboot = "8544957e04bdc43e2aac9243764ac16979f15c42"
        try:
            identity_text = (repo / "tools" / "project_identity.py").read_text(encoding="utf-8")
            m = re.search(r"DARWINBOOT\s*=\s*'([0-9a-fA-F]+)'", identity_text)
            if m:
                darwinboot = m.group(1)
        except OSError:
            pass
        uefi_commit = commits[-1] if commits else ""
        if uefi_commit:
            loader = f"DarwinBoot {darwinboot[:12]} / UEFI {uefi_commit[:12]}"
    except OSError:
        pass
    sysfw = f"{project_name} {version} ({short_rev})"
    # Prefer the project's own implementation so the strings match boot_a byte for byte.
    identity = repo / "tools" / "project_identity.py"
    if identity.is_file():
        old = os.environ.get("PROJECT_REVISION")
        os.environ["PROJECT_REVISION"] = short_rev
        try:
            values = runpy.run_path(str(identity))["firmware"]()
            # Keep our constructed system-firmware-version (same "{name} {version} ({short_rev})" format as
            # project_identity.firmware()) so an explicit --version override is reflected; take the loader string.
            loader = _net_string(values.get("firmware-version")) or loader
        except Exception:  # noqa: BLE001 — fixtures may not carry the full tools tree
            pass
        finally:
            if old is None:
                os.environ.pop("PROJECT_REVISION", None)
            else:
                os.environ["PROJECT_REVISION"] = old
    return sysfw, loader


def _turnipmetal_commit(repo: Path) -> str:
    pin = repo / "pins" / "turnipmetal.lock.toml"
    if not pin.is_file():
        return "unknown"
    try:
        import tomllib

        return str(tomllib.loads(pin.read_text(encoding="utf-8")).get("source", {}).get("commit", "unknown"))
    except Exception:  # noqa: BLE001
        text = pin.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'^\s*commit\s*=\s*"([0-9a-fA-F]+)"', text, re.M)
        return m.group(1) if m else "unknown"


def _write_zip(src: Path, arc_root: str, dest: Path, epoch: int) -> list[str]:
    """Write SRC as a deterministic zip with entries rooted at ARC_ROOT/; returns member names."""
    members: list[str] = []
    date_time = time.gmtime(epoch)[:6]
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in sorted(src.rglob("*")):
            if p.is_symlink() or not p.is_file() or p.name == ".DS_Store":
                continue
            rel = p.relative_to(src).as_posix()
            arcname = f"{arc_root}/{rel}" if arc_root else rel
            st = p.stat()
            zi = zipfile.ZipInfo(arcname, date_time=date_time)
            zi.create_system = 3
            mode = st.st_mode & 0o777
            if mode & 0o111:
                mode = (mode | 0o755) & 0o777
            zi.external_attr = ((0o100000 | mode) & 0xFFFF) << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.flag_bits |= 0x800  # UTF-8 names
            with p.open("rb") as fh:
                zf.writestr(zi, fh.read())
            members.append(arcname)
    return sorted(members)


def _write_tar_gz(src_root: Path, dest: Path, epoch: int) -> list[str]:
    """Write SRC_ROOT as a deterministic gzip-compressed GNU tar; returns member names."""
    src_root = Path(src_root)
    dirs: list[Path] = []
    files: list[Path] = []
    for p in sorted(src_root.rglob("*")):
        if p.name == ".DS_Store" or p.is_symlink():
            continue
        rel = p.relative_to(src_root)
        if p.is_dir():
            dirs.append(rel)
        elif p.is_file():
            files.append(rel)
    members: list[str] = []
    with open(dest, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=epoch, compresslevel=9) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tf:
                for rel in sorted(dirs, key=lambda r: r.as_posix()):
                    arc = rel.as_posix()
                    ti = tarfile.TarInfo(arc)
                    ti.type = tarfile.DIRTYPE
                    ti.mode = 0o755
                    ti.mtime = epoch
                    ti.uid = ti.gid = 0
                    ti.uname = ti.gname = ""
                    tf.addfile(ti)
                    members.append(arc)
                for rel in sorted(files, key=lambda r: r.as_posix()):
                    arc = rel.as_posix()
                    p = src_root / rel
                    st = p.stat()
                    mode = st.st_mode & 0o777
                    if mode & 0o111:
                        mode = (mode | 0o755) & 0o777
                    else:
                        mode = mode or 0o644
                    ti = tarfile.TarInfo(arc)
                    ti.size = st.st_size
                    ti.mode = mode
                    ti.mtime = epoch
                    ti.uid = ti.gid = 0
                    ti.uname = ti.gname = ""
                    with p.open("rb") as fh:
                        tf.addfile(ti, fh)
                    members.append(arc)
    return sorted(members)


def _check_tree(path: Path, label: str) -> None:
    report = compliance_check.scan_tree(path)
    if not report["ok"]:
        details = "; ".join(f"[{v['rule']}] {v['path']}: {v['detail']}" for v in report["violations"][:10])
        raise PadUpdateError(f"compliance gate failed for {label}: {details}")


def _check_file(path: Path, forbidden_text: tuple[bytes, ...] = ()) -> None:
    report = compliance_check.scan_path(path, forbidden_text=forbidden_text)
    if not report["ok"]:
        details = "; ".join(f"[{v['rule']}] {v['path']}: {v['detail']}" for v in report["violations"][:10])
        raise PadUpdateError(f"compliance gate failed for {path.name}: {details}")


def _installer_sha256(dist: Path) -> str | None:
    installer = dist / "installer.img"
    if installer.is_file():
        return sha256_file(installer)
    sums = dist / "PREBUILT-SHA256SUMS"
    if sums.is_file():
        for line in sums.read_text(encoding="utf-8").splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[1].strip().lstrip("*") == "installer.img":
                return parts[0].lower()
    return None


def _git_commit(repo: Path) -> str | None:
    if not (repo / ".git").exists():
        return None
    try:
        return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except Exception:  # noqa: BLE001
        return None


def build_pad_update(
    dist: Path,
    release: Path,
    *,
    repo: Path = DEFAULT_REPO,
    version: str | None = None,
    tag: str | None = None,
    commit: str | None = None,
    epoch: int = DEFAULT_EPOCH,
    published_at: str | None = None,
    summary: str | None = None,
    lz4: Path | None = None,
) -> dict:
    """Create the Pad update packages + manifest in RELEASE; returns the parsed manifest."""
    dist = Path(dist).resolve()
    release = Path(release).resolve()
    repo = Path(repo).resolve()
    release.mkdir(parents=True, exist_ok=True)

    prebuilt_path = dist / "prebuilt-manifest.json"
    prebuilt: dict = {}
    if prebuilt_path.is_file():
        prebuilt = json.loads(prebuilt_path.read_text(encoding="utf-8"))
    if not version:
        vfile = repo / "VERSION"
        if vfile.is_file():
            version = vfile.read_text(encoding="utf-8").strip()
        else:
            version = str(prebuilt.get("version") or "0.0.0-dev")
    if tag is None:
        tag = os.environ.get("RELEASE_TAG") or os.environ.get("GITHUB_REF_NAME") or ""
        if tag.startswith("refs/tags/"):
            tag = tag[len("refs/tags/"):]
        if not tag and (os.environ.get("GITHUB_REF") or "").startswith("refs/tags/"):
            tag = os.environ.get("GITHUB_REF_NAME", "")
    if not tag:
        tag = f"v{version}"
    if not published_at:
        env_epoch = os.environ.get("PAD_UPDATE_EPOCH") or os.environ.get("SOURCE_DATE_EPOCH")
        when = int(env_epoch) if env_epoch and str(env_epoch).isdigit() else epoch
        published_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
    if summary is None:
        summary = (f"小新 GT13 Pad 本地更新 {tag}：用户态组件（foxshuoControl / foxshuoCamera / "
                   f"ErhaiTouchKeyboard / zhiyu-dsp）与默认配置")
    full_commit = (commit or os.environ.get("GITHUB_SHA") or prebuilt.get("commit")
                   or _git_commit(repo) or "unknown")
    short_rev = str(full_commit)[:12] if full_commit else "unknown"
    macos_build = str(prebuilt.get("macos_build") or "26C91")
    packages_info = prebuilt.get("packages") or {}

    def dist_digest(key: str, filename: str) -> str:
        meta = packages_info.get(key) or {}
        if meta.get("sha256"):
            return str(meta["sha256"]).lower()
        p = dist / filename
        if p.is_file():
            return sha256_file(p)
        raise PadUpdateError(f"missing prebuilt package in dist: {filename}")

    kernel_sha = dist_digest("kernel", "zhiyu-prebuilt-kernel.tar.zst")
    boot_sha = dist_digest("boot", "zhiyu-prebuilt-boot.tar.zst")
    userland_archive = dist / "zhiyu-prebuilt-userland.tar.zst"
    if not userland_archive.is_file():
        raise PadUpdateError(f"missing prebuilt package in dist: {userland_archive.name}")
    installer_sha = _installer_sha256(dist)
    sysfw_version, fw_version = _firmware_identity(repo, version, short_rev)
    tm_commit = _turnipmetal_commit(repo)

    with tempfile.TemporaryDirectory(prefix="foxshuo_pad_update_") as td:
        work = Path(td)
        userland = work / "userland"
        extract_archive(userland_archive, userland)

        def require(name: str, *, is_dir: bool, prefer: str | None = None) -> Path:
            p = _find_path(userland, name, is_dir=is_dir, prefer=prefer)
            if p is None:
                raise PadUpdateError(f"{userland_archive.name} does not contain {name} "
                                     f"(cannot build Pad update assets)")
            return p

        ctrl_app = require("foxshuoControl.app", is_dir=True, prefer="foxshuoControl")
        cam_app = require("foxshuoCamera.app", is_dir=True, prefer="foxshuoCamera")
        osk_app = require("ErhaiTouchKeyboard.app", is_dir=True, prefer="ErhaiTouchKeyboard")
        osk_bin = _find_path(userland, "erhai-osk", is_dir=False, prefer="ErhaiTouchKeyboard")
        dsp_bin = require("zhiyu-dsp", is_dir=False, prefer="zhiyuDsp")
        dsp_conf_in_archive = _find_path(userland, "zhiyu-dsp.conf", is_dir=False, prefer="zhiyuDsp")

        # --- TurnipMetal baseline (from the userland archive + pin) -------------------------------
        tm_bundle = _find_path(userland, "TurnipMetal.bundle", is_dir=True, prefer="graphics")
        compiler_identity = None
        bundle_version = None
        if tm_bundle is not None:
            ci = tm_bundle / "Contents" / "Resources" / "compiler.identity"
            if ci.is_file():
                compiler_identity = sha256_file(ci)
            info = tm_bundle / "Contents" / "Info.plist"
            if info.is_file():
                try:
                    bundle_version = _net_string(plistlib.loads(info.read_bytes()).get("CFBundleShortVersionString"))
                except Exception:  # noqa: BLE001
                    bundle_version = None
        tm_bundle_sha = _tree_digest(tm_bundle) if tm_bundle is not None else None

        # --- packages ----------------------------------------------------------------------------
        _check_tree(ctrl_app, "foxshuoControl.app")
        _check_tree(cam_app, "foxshuoCamera.app")

        ctrl_zip = release / COMPONENT_FILES["foxshuoControl"]
        _write_zip(ctrl_app, "foxshuoControl.app", ctrl_zip, epoch)
        _check_file(ctrl_zip)
        ctrl_members = sorted(p.relative_to(ctrl_app).as_posix() for p in ctrl_app.rglob("*")
                              if p.is_file() and not p.is_symlink())

        cam_zip = release / COMPONENT_FILES["foxshuoCamera"]
        _write_zip(cam_app, "foxshuoCamera.app", cam_zip, epoch)
        _check_file(cam_zip)
        cam_members = sorted(p.relative_to(cam_app).as_posix() for p in cam_app.rglob("*")
                             if p.is_file() and not p.is_symlink())

        # ErhaiTouchKeyboard: app bundle + erhai-osk + its LaunchAgents, rooted at the Data volume.
        osk_stage = work / "osk-stage"
        _copy_tree(osk_app, osk_stage / "Library" / "Input Methods" / "ErhaiTouchKeyboard.app")
        if osk_bin is not None:
            _copy_file(osk_bin, osk_stage / "usr" / "local" / "libexec" / "erhai-osk", 0o755)
        for plist_name in ("org.erhai.touchkeyboard.plist", "org.erhai.osk.plist"):
            src = _find_path(userland, plist_name, is_dir=False)
            if src is None:
                fallback = repo / "apps" / "ErhaiTouchKeyboard" / "src" / "userland" / "osk" / plist_name
                src = fallback if fallback.is_file() else None
            if src is not None:
                _copy_file(src, osk_stage / "Library" / "LaunchAgents" / plist_name, 0o644)
        _check_tree(osk_stage, "ErhaiTouchKeyboard")
        osk_tgz = release / COMPONENT_FILES["ErhaiTouchKeyboard"]
        osk_members = _write_tar_gz(osk_stage, osk_tgz, epoch)
        _check_file(osk_tgz)

        # zhiyu-dsp: binary + LaunchAgent plist, rooted at the Data volume.
        dsp_stage = work / "dsp-stage"
        _copy_file(dsp_bin, dsp_stage / "usr" / "local" / "bin" / "zhiyu-dsp", 0o755)
        dsp_plist = _find_path(userland, "org.foxshuo.zhiyu-dsp.plist", is_dir=False)
        if dsp_plist is None:
            fallback = repo / "apps" / "zhiyuDsp" / "org.foxshuo.zhiyu-dsp.plist"
            dsp_plist = fallback if fallback.is_file() else None
        if dsp_plist is not None:
            _copy_file(dsp_plist, dsp_stage / "Library" / "LaunchAgents" / "org.foxshuo.zhiyu-dsp.plist", 0o644)
        _check_tree(dsp_stage, "zhiyu-dsp")
        dsp_tgz = release / COMPONENT_FILES["zhiyu-dsp"]
        dsp_members = _write_tar_gz(dsp_stage, dsp_tgz, epoch)
        _check_file(dsp_tgz)

        # Default configs: zhiyu-dsp.conf preset + image/system-settings list.
        defaults_stage = work / "defaults-stage"
        defaults_stage.mkdir(parents=True, exist_ok=True)
        conf_src = repo / "apps" / "zhiyuDsp" / "zhiyu-dsp.conf"
        if not conf_src.is_file():
            conf_src = dsp_conf_in_archive
        settings_src = repo / "image" / "system-settings"
        if conf_src is None or not conf_src.is_file():
            raise PadUpdateError("missing canonical zhiyu-dsp.conf (repo apps/zhiyuDsp or userland archive)")
        if not settings_src.is_file():
            raise PadUpdateError(f"missing canonical system-settings: {settings_src}")
        _copy_file(conf_src, defaults_stage / "zhiyu-dsp.conf", 0o644)
        _copy_file(settings_src, defaults_stage / "system-settings", 0o644)
        _check_tree(defaults_stage, "defaults")
        defaults_tgz = release / DEFAULTS_NAME
        _write_tar_gz(defaults_stage, defaults_tgz, epoch)
        _check_file(defaults_tgz)

        defaults_files = []
        defaults_targets = {
            "system-settings": "/private/var/db/foxshuo-local-overrides/system-settings",
            "zhiyu-dsp.conf": "~/.config/zhiyu-dsp.conf",
        }
        for name in sorted(("system-settings", "zhiyu-dsp.conf")):
            p = defaults_stage / name
            defaults_files.append({
                "name": name,
                "install_path": defaults_targets[name],
                "bytes": p.stat().st_size,
                "sha256": sha256_file(p),
            })
        list_digest = hashlib.sha256(
            "".join(f"{f['name']}\0{f['sha256']}\n" for f in defaults_files).encode("utf-8")
        ).hexdigest()

        # Pad boot_a updater package (pure-Python tool + minimal upstream tree + lz4 CLI).  It is already staged in the
        # userland archive by ci/build-prebuilt.sh; a repository fallback keeps fixture builds working.
        updater_src = _find_path(userland, "pad-updater", is_dir=True)
        updater_stage = work / "updater-stage" / "foxshuo-pad-updater"
        if updater_src is not None:
            shutil.copytree(updater_src, updater_stage, symlinks=False,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"))
        else:
            import stage_pad_updater  # noqa: E402 — same ci/ directory
            stage_pad_updater.build_pad_updater(repo, updater_stage, lz4=lz4)
        for rel, mode in (("foxshuo-pad-update", 0o755), ("tools/lz4", 0o755)):
            p = updater_stage / rel
            if p.is_file():
                os.chmod(p, mode)
        _check_tree(updater_stage, "foxshuo-pad-updater")
        updater_tgz = release / UPDATER_NAME
        _write_tar_gz(updater_stage, updater_tgz, epoch)
        _check_file(updater_tgz)

        def pkg_sha(path: Path) -> str:
            return sha256_file(path)

        components = [
            {"name": "foxshuoControl", "version": _plist_version(ctrl_app),
             "asset": COMPONENT_FILES["foxshuoControl"], "sha256": pkg_sha(ctrl_zip)},
            {"name": "foxshuoCamera", "version": _plist_version(cam_app),
             "asset": COMPONENT_FILES["foxshuoCamera"], "sha256": pkg_sha(cam_zip)},
            {"name": "ErhaiTouchKeyboard", "version": _plist_version(osk_app),
             "asset": COMPONENT_FILES["ErhaiTouchKeyboard"], "sha256": pkg_sha(osk_tgz)},
            {"name": "zhiyu-dsp", "version": _dsp_version(repo, conf_src),
             "asset": COMPONENT_FILES["zhiyu-dsp"], "sha256": pkg_sha(dsp_tgz)},
        ]
        configs = [
            {"name": "zhiyu-dsp.conf", "version": _dsp_version(repo, conf_src),
             "asset": DEFAULTS_NAME, "sha256": pkg_sha(defaults_tgz)},
            {"name": "system-settings", "version": f"cfg-{list_digest[:12]}",
             "asset": DEFAULTS_NAME, "sha256": pkg_sha(defaults_tgz)},
        ]
        manifest = {
            "release_tag": tag,
            "published_at": published_at,
            "summary": summary,
            "base_version": sysfw_version,
            "components": components,
            "configs": configs,
            "pad_updater": {
                "asset": UPDATER_NAME,
                "sha256": pkg_sha(updater_tgz),
                "bytes": updater_tgz.stat().st_size,
                "version": version,
            },
        }
        manifest_path = release / MANIFEST_NAME
        tmp = manifest_path.with_name(manifest_path.name + ".tmp")
        tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(manifest_path)
        _check_file(manifest_path)
    return manifest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="create Pad update packages + manifest in RELEASE")
    b.add_argument("--dist", type=Path, required=True)
    b.add_argument("--release", type=Path, required=True)
    b.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    b.add_argument("--version")
    b.add_argument("--tag", default=None)
    b.add_argument("--commit")
    b.add_argument("--epoch", type=int, default=DEFAULT_EPOCH)
    b.add_argument("--published-at", default=None)
    b.add_argument("--summary", default=None)
    b.add_argument("--lz4", type=Path, default=None)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "build":
            manifest = build_pad_update(
                args.dist,
                args.release,
                repo=args.repo,
                version=args.version,
                tag=args.tag,
                commit=args.commit,
                epoch=args.epoch,
                published_at=args.published_at,
                summary=args.summary,
                lz4=args.lz4,
            )
            print(f"Pad update assets ready in {args.release}: "
                  f"release_tag={manifest['release_tag']!r} base_version={manifest['base_version']!r}")
            for name in PAD_ASSETS:
                p = args.release / name
                print(f"  {name}: {p.stat().st_size} bytes")
            return 0
    except PadUpdateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
