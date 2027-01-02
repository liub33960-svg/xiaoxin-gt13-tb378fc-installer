# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 yzddMr6
# Origin: stage4/voiddel_26c91/tools/fetch-inputs.py (adapted for cross-platform host caching + mirror fallback).
"""Resumable host-side fetcher for the 7 pinned macOS 27.3.1 (26C91) IPSW members and FCS keys.

Uses Python stdlib only (works identically under Windows python-embed, macOS, and Linux). Supports
resumable chunk downloads into <cache>/<build>/<member>.part + .part.json, SHA-256 verification,
or reusing an offline --apple-mirror directory.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import threading
import tomllib
import urllib.request
import zlib
from pathlib import Path

from . import apple_aea
from .board import PINS

DEFAULT_BUILD = "26C91"
COMPONENTS = (
    "OS",
    "Cryptex1,SystemOS",
    "Cryptex1,AppOS",
    "StaticTrustCache",
    "Cryptex1,SystemTrustCache",
    "Cryptex1,AppTrustCache",
    "KernelCache",
)
BOOT_COMPONENTS = (
    "StaticTrustCache",
    "Cryptex1,SystemTrustCache",
    "Cryptex1,AppTrustCache",
    "KernelCache",
)
CHUNK = 32 << 20
READ = 256 << 10


class FetchError(RuntimeError):
    pass


def load_apple_members(build: str = DEFAULT_BUILD, lock_path: Path | None = None,
                       components: tuple[str, ...] = COMPONENTS) -> tuple[dict, list[dict]]:
    path = lock_path or (PINS / "apple.lock.toml")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    source = data["source"][build]
    members = [m for m in data["member"] if m.get("source") == build and m.get("component") in components]
    by_comp = {m["component"]: m for m in members}
    missing = [c for c in components if c not in by_comp]
    if missing:
        raise FetchError(f"apple.lock.toml ({build}) missing components: {', '.join(missing)}")
    return source, [by_comp[c] for c in components]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        while block := stream.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def _present(path: Path, size: int | None, want_sha: str) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    if size is not None and path.stat().st_size != size:
        return False
    sidecar = path.with_name(path.name + ".sha256")
    st = path.stat()
    if sidecar.is_file():
        try:
            meta = json.loads(sidecar.read_text(encoding="utf-8"))
            if meta == {"bytes": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": want_sha}:
                return True
        except ValueError:
            pass
    actual = sha256_file(path)
    if actual != want_sha:
        return False
    _remember(path, actual)
    return True


def _remember(path: Path, sha256: str) -> None:
    st = path.stat()
    path.with_name(path.name + ".sha256").write_text(
        json.dumps({"bytes": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": sha256}) + "\n",
        encoding="utf-8",
    )


def _get_range(url: str, start: int, end: int, total: int, progress=None, stop=None, opener=None) -> bytearray:
    op = opener or urllib.request.build_opener(apple_aea.AppleRedirect()).open

    def go_on():
        if stop and stop.is_set():
            raise FetchError("download interrupted")

    def get():
        go_on()
        req = urllib.request.Request(
            apple_aea.official(url),
            headers={"Accept-Encoding": "identity", "User-Agent": "foxshuo-fetch/2",
                     "Range": f"bytes={start}-{end}"},
        )
        with op(req, timeout=60) as resp:
            apple_aea.official(resp.geturl())
            if resp.status != 206 or (total and resp.headers.get("Content-Range") != f"bytes {start}-{end}/{total}"):
                raise OSError(f"unexpected range status {resp.status} ({resp.headers.get('Content-Range')})")
            data = bytearray()
            while block := resp.read(READ):
                go_on()
                data += block
                if progress:
                    progress(len(data))
        if len(data) != end - start + 1:
            raise OSError(f"short range read: got {len(data)} of {end - start + 1}")
        return data

    try:
        return apple_aea.persistent(get)
    except OSError as exc:
        raise FetchError(f"{url} {start}-{end}: {exc}") from exc


def _data_start(url: str, header: int, method: int, total: int, stop=None, opener=None) -> int:
    local = _get_range(url, header, header + 29, total, stop=stop, opener=opener)
    if local[:4] != b"PK\x03\x04":
        raise FetchError(f"{url}: missing ZIP local header at {header}")
    (local_method,) = struct.unpack_from("<H", local, 8)
    nlen, elen = struct.unpack_from("<HH", local, 26)
    if local_method != method:
        raise FetchError(f"{url}: ZIP method changed at {header}")
    return header + 30 + nlen + elen


def _download_member_zip(source: dict, member: dict, directory: Path, jobs: int = 4,
                         progress=None, stop=None, opener=None) -> Path:
    name, total = member["file"], int(member["compressed"])
    part = directory / (name + ".part")
    state_path = directory / (name + ".part.json")
    state = {}
    if part.exists() and state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except ValueError:
            state = {}
    if state.get("path") != member["path"] or state.get("chunk") != CHUNK or state.get("bytes") != total:
        state = {}
    chunks = max(1, (total + CHUNK - 1) // CHUNK)
    done = set(state.get("done", []))
    missing = [i for i in range(chunks) if i not in done]
    need = sum(min(CHUNK, total - i * CHUNK) for i in missing)
    if shutil.disk_usage(directory).free < need + (256 << 20):
        raise FetchError(f"{name}: insufficient disk space in {directory} for {need >> 20} MiB")
    start = state.get("start") or _data_start(source["url"], member["header"], member["method"],
                                              source["bytes"], stop, opener)
    lock, errors = threading.Lock(), []
    queue = list(missing)
    arrived = total - need
    with open(part, "a+b") as handle:
        handle.truncate(total)

    def save():
        tmp = state_path.with_name(state_path.name + ".new")
        tmp.write_text(json.dumps({"path": member["path"], "start": start, "chunk": CHUNK,
                                   "bytes": total, "done": sorted(done)}), encoding="utf-8")
        os.replace(tmp, state_path)

    save()

    def worker():
        nonlocal arrived
        with open(part, "r+b") as handle:
            while not errors:
                with lock:
                    if not queue:
                        return
                    index = queue.pop(0)
                first = index * CHUNK
                length = min(CHUNK, total - first)
                high = 0

                def adv(cnt):
                    nonlocal arrived, high
                    if cnt > high:
                        with lock:
                            arrived += cnt - high
                            if progress:
                                progress(arrived, total)
                        high = cnt

                try:
                    buf = _get_range(source["url"], start + first, start + first + length - 1,
                                     source["bytes"], adv, stop, opener)
                    handle.seek(first)
                    handle.write(buf)
                    handle.flush()
                    with lock:
                        done.add(index)
                        save()
                except (FetchError, OSError) as exc:
                    errors.append(exc)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, min(jobs, len(missing))))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0] if isinstance(errors[0], FetchError) else FetchError(str(errors[0]))
    if len(done) != chunks:
        raise FetchError(f"{name}: incomplete download")
    return part


def _finish_zip(member: dict, part: Path, final: Path) -> Path:
    crc, sha, size = 0, hashlib.sha256(), 0
    if member["method"] == 8:
        content = final.with_name(final.name + ".inflate")
        eng = zlib.decompressobj(-15)
        try:
            with open(part, "rb") as src, open(content, "wb") as out:
                while blk := src.read(16 << 20):
                    data = eng.decompress(blk)
                    crc, size = zlib.crc32(data, crc), size + len(data)
                    sha.update(data)
                    out.write(data)
                data = eng.flush()
                crc, size = zlib.crc32(data, crc), size + len(data)
                sha.update(data)
                out.write(data)
        except zlib.error as exc:
            content.unlink(missing_ok=True)
            part.unlink(missing_ok=True)
            raise FetchError(f"{member['file']}: inflate failed: {exc}") from exc
    elif member["method"] == 0:
        content = part
        with open(part, "rb") as src:
            while blk := src.read(16 << 20):
                crc, size = zlib.crc32(blk, crc), size + len(blk)
                sha.update(blk)
    else:
        raise FetchError(f"{member['file']}: unsupported ZIP method {member['method']}")
    digest = sha.hexdigest()
    if size != member["bytes"] or f"{crc:08x}" != member["crc32"] or digest != member["sha256"]:
        if content != part:
            content.unlink(missing_ok=True)
        part.unlink(missing_ok=True)
        part.with_name(part.name + ".json").unlink(missing_ok=True)
        raise FetchError(f"{member['file']}: checksum mismatch ({size}B {digest} != {member['sha256']})")
    os.replace(content, final)
    part.unlink(missing_ok=True)
    part.with_name(part.name + ".json").unlink(missing_ok=True)
    _remember(final, digest)
    return final


def ensure_fcs_key(member: dict, archive: Path, key_dest: Path, mirror: Path | None = None, opener=None) -> Path | None:
    """Fetch and SHA-256-verify the FCS PEM key for an .aea member (saved alongside for tablet decrypt)."""
    want = member.get("fcs_key_sha256")
    if not want:
        return None
    if _present(key_dest, None, want):
        return key_dest
    key_dest.parent.mkdir(parents=True, exist_ok=True)
    if mirror:
        for cand in (mirror / "keys" / f"{member['file']}.fcs.pem",
                     mirror / DEFAULT_BUILD / "keys" / f"{member['file']}.fcs.pem",
                     mirror / f"{member['file']}.fcs.pem",
                     mirror / DEFAULT_BUILD / f"{member['file']}.fcs.pem"):
            if cand.is_file():
                data = cand.read_bytes()
                if hashlib.sha256(data).hexdigest() == want:
                    key_dest.write_bytes(data)
                    _remember(key_dest, want)
                    return key_dest
    _, _, values = apple_aea.metadata(archive)
    pem = apple_aea.fcs_key_pem(values, opener=opener)
    got = hashlib.sha256(pem).hexdigest()
    if got != want:
        raise FetchError(f"{member['file']}: FCS key SHA-256 {got} != pinned {want}")
    key_dest.write_bytes(pem)
    _remember(key_dest, want)
    return key_dest


def _resolve_build_dir(base_dir: Path, members: list[dict], build: str) -> Path:
    base = Path(base_dir)
    if base.name == build or (members and (base / members[0]["file"]).is_file()):
        return base
    return base / build


def inspect_apple_dir(directory: str | Path, *, build: str = DEFAULT_BUILD, lock_path: Path | None = None,
                      components: tuple[str, ...] = COMPONENTS) -> dict:
    """Inspect a local directory for complete, SHA-verified Apple IPSW members without network calls."""
    _source, members = (
        load_apple_members(build, lock_path)
        if components == COMPONENTS
        else load_apple_members(build, lock_path, components=components)
    )
    base = Path(directory).expanduser()
    cand = base / build if (base / build).is_dir() else base
    if not cand.is_dir():
        return dict(dir=str(base), resolved_dir=str(cand), build=build, ready=False,
                    present_count=0, total_count=len(members),
                    missing=[m["file"] for m in members],
                    bytes_done=0, bytes_total=sum(int(m["bytes"]) for m in members))
    present_count = 0
    bytes_done = 0
    bytes_total = sum(int(m["bytes"]) for m in members)
    missing: list[str] = []
    keys_dir = cand / "keys"
    for m in members:
        fpath = cand / m["file"]
        file_ok = _present(fpath, int(m["bytes"]), m["sha256"])
        key_sha = m.get("fcs_key_sha256")
        key_ok = True
        if key_sha:
            kpath = keys_dir / f"{m['file']}.fcs.pem"
            if not kpath.is_file():
                kpath = cand / f"{m['file']}.fcs.pem"
            key_ok = _present(kpath, None, key_sha)
        if file_ok and key_ok:
            present_count += 1
            bytes_done += int(m["bytes"])
        else:
            if not file_ok:
                missing.append(m["file"])
            if not key_ok:
                missing.append(f"keys/{m['file']}.fcs.pem")
    return dict(dir=str(base), resolved_dir=str(cand), build=build,
                ready=(present_count == len(members)),
                present_count=present_count, total_count=len(members),
                missing=missing, bytes_done=bytes_done, bytes_total=bytes_total)


def inspect_apple_boot_dir(directory: str | Path, *, build: str = DEFAULT_BUILD, lock_path: Path | None = None) -> dict:
    """Inspect local directory for the 4 lightweight (~32 MiB) Apple boot/TrustCache members."""
    return inspect_apple_dir(directory, build=build, lock_path=lock_path, components=BOOT_COMPONENTS)


def fetch_apple_inputs(cache_dir: Path, *, build: str = DEFAULT_BUILD, mirror: Path | None = None,
                       lock_path: Path | None = None, jobs: int = 4, progress=None,
                       stop=None, opener=None, components: tuple[str, ...] = COMPONENTS) -> dict[str, Path]:
    """Download/verify Apple members + FCS keys; returns {relative_scratch_name: host_path}."""
    source, members = (
        load_apple_members(build, lock_path)
        if components == COMPONENTS
        else load_apple_members(build, lock_path, components=components)
    )
    out_dir = _resolve_build_dir(Path(cache_dir), members, build)
    out_dir.mkdir(parents=True, exist_ok=True)
    keys_dir = out_dir / "keys"
    keys_dir.mkdir(parents=True, exist_ok=True)
    total_all = sum(int(m["compressed"]) for m in members)
    done_before = 0
    staged: dict[str, Path] = {}
    for member in members:
        comp = member["component"]
        dest = out_dir / member["file"]
        if not _present(dest, int(member["bytes"]), member["sha256"]):
            if mirror:
                mpath = Path(mirror)
                src = mpath / member["file"]
                if not src.is_file():
                    src = mpath / build / member["file"]
                if not src.is_file():
                    raise FetchError(f"mirror missing {member['file']} (component {comp})")
                shutil.copyfile(src, dest)
                got = sha256_file(dest)
                if dest.stat().st_size != member["bytes"] or got != member["sha256"]:
                    dest.unlink(missing_ok=True)
                    raise FetchError(f"mirror checksum mismatch for {member['file']}")
                _remember(dest, got)
            else:
                def cb(got_member, _tot, base=done_before, m=member):
                    if progress:
                        progress("apple_download", min(1.0, (base + got_member) / (total_all or 1)),
                                 f"下载 Apple {m['component']} ({(base + got_member) >> 20}/{total_all >> 20} MiB)")

                part = _download_member_zip(source, member, out_dir, jobs=jobs, progress=cb, stop=stop, opener=opener)
                _finish_zip(member, part, dest)
        done_before += int(member["compressed"])
        if progress:
            progress("apple_download", min(1.0, done_before / (total_all or 1)), f"已就绪 Apple {comp}")
        staged[f"apple/{member['file']}"] = dest
        key_dest = keys_dir / f"{member['file']}.fcs.pem"
        key_path = ensure_fcs_key(member, dest, key_dest, mirror=Path(mirror) if mirror else None, opener=opener)
        if key_path is not None:
            staged[f"apple/keys/{member['file']}.fcs.pem"] = key_path
    return staged


def fetch_apple_boot_inputs(cache_dir: Path, *, build: str = DEFAULT_BUILD, mirror: Path | None = None,
                            lock_path: Path | None = None, jobs: int = 4, progress=None,
                            stop=None, opener=None) -> dict[str, Path]:
    """Fetch only the 4 lightweight (~32 MiB) TrustCache + KernelCache files needed for preserve-data upgrades."""
    return fetch_apple_inputs(cache_dir, build=build, mirror=mirror, lock_path=lock_path, jobs=jobs,
                              progress=progress, stop=stop, opener=opener, components=BOOT_COMPONENTS)
