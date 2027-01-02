# SPDX-License-Identifier: BSD-2-Clause-Patent
"""On-tablet in-place macOS system disk + TrustCache + KC/ADT + boot_a assembler (Option 2).

Runs inside the Linux installer initramfs (`installer.img`) as root with:
  * `/opt/foxshuo/bin/{mkapfs,apfsck,macho-inventory}`
  * `/lib/modules/apfs.ko` (out-of-tree `linux-apfs-rw` matching the mainline 7.4 kernel)
  * `/opt/foxshuo/upstream/` (reused upstream `image/`, `tools/build-support/`, `boot/adt/`, `boards/zhiyu/`)
  * `/opt/foxshuo/prebuilt.sha256` (pinned release `PREBUILT-SHA256SUMS`)

Heavy disk stages are cleanly isolated so `64 GiB` `macos` partitions work reliably:
  1. Scratch ext4 lives at `[first_byte + workspace_bytes .. partition_end)` (>= 24 GiB).
  2. APFS assembly writes only within `[0 .. main_off + container_bytes)` (< `workspace_bytes`).
  3. Encrypted `.aea` archives are removed as soon as their decrypted `.dmg` passes SHA-256.
  4. Scratch is unmounted & detached BEFORE `system_disk.finish()` grows the container + backup GPT.
  5. Only `[0 .. main_off + container_bytes)` + `finish()`-touched pages are marked in the
     `SHNGDATA` bitmap so leftover ext4 blocks are invisible to macOS; header block 0 is written LAST.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import runpy
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path, PurePosixPath

from . import apple_aea, apple_fetch, boot_pack as bp, boot_parts, store as store_mod, tablet_identity as tid
from .disk import Disk

PAGE = 4096
MIB = 1 << 20
GIB = 1 << 30

UPSTREAM_DIR = Path("/opt/foxshuo/upstream")
BIN_DIR = Path("/opt/foxshuo/bin")
APFS_KO = Path("/lib/modules/apfs.ko")
PREBUILT_SUMS_PIN = Path("/opt/foxshuo/prebuilt.sha256")
PREBUILT_ARCHIVE_ROLES = ("boot", "kernel", "kexts", "userland")


class AssembleError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while blk := fh.read(1 << 20):
            h.update(blk)
    return h.hexdigest()


# ---------------------------------------------------------------------------------------------
# 1. Prebuilt verification & safe extraction
# ---------------------------------------------------------------------------------------------

def _parse_sums(sums_path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or len(parts[0]) != 64:
            raise AssembleError(f"malformed SHA256SUMS line in {sums_path}: {line!r}")
        digest = parts[0].lower()
        name = parts[1].lstrip("*").strip()
        entries[name] = digest
    return entries


def _safe_extract_tar_stream(tar: tarfile.TarFile, dest: Path) -> None:
    root = dest.resolve()
    root.mkdir(parents=True, exist_ok=True)
    for member in tar:
        p = PurePosixPath(member.name)
        if p.is_absolute() or ".." in p.parts:
            raise AssembleError(f"unsafe path in prebuilt archive: {member.name!r}")
        if not p.parts or str(p) == ".":
            continue
        target = root.joinpath(*p.parts)
        if not target.resolve().is_relative_to(root):
            raise AssembleError(f"path escapes extraction root: {member.name!r}")
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
        elif member.issym():
            link_target = (target.parent / member.linkname).resolve()
            if not link_target.is_relative_to(root):
                raise AssembleError(f"symlink escapes root: {member.name} -> {member.linkname}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            target.symlink_to(member.linkname)
        elif member.isfile():
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(member)
            if src is None:
                continue
            with src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
            target.chmod(0o755 if (member.mode & 0o111) else 0o644)


def verify_and_unpack_prebuilts(prebuilt_dir: Path, unpack_dir: Path, *,
                                expected_sums_file: Path | None = PREBUILT_SUMS_PIN,
                                allow_unpinned: bool = False) -> tuple[dict, dict[str, Path]]:
    """Verify PREBUILT-SHA256SUMS + all 4 archives and unpack into unpack_dir/{boot,kernel,kexts,userland}."""
    prebuilt_dir = Path(prebuilt_dir)
    unpack_dir = Path(unpack_dir)
    sums_path = prebuilt_dir / "PREBUILT-SHA256SUMS"
    manifest_path = prebuilt_dir / "prebuilt-manifest.json"
    if not sums_path.is_file() or not manifest_path.is_file():
        raise AssembleError(f"prebuilt directory missing PREBUILT-SHA256SUMS or prebuilt-manifest.json: {prebuilt_dir}")
    if expected_sums_file and expected_sums_file.is_file():
        if sha256_file(sums_path) != sha256_file(expected_sums_file):
            actual_no_img = {k: v for k, v in _parse_sums(sums_path).items() if k != "installer.img"}
            expected_map = {k: v for k, v in _parse_sums(expected_sums_file).items() if k != "installer.img"}
            if actual_no_img != expected_map:
                raise AssembleError("PREBUILT-SHA256SUMS does not match the sums pinned inside installer.img")
    elif not allow_unpinned:
        raise AssembleError(f"pinned prebuilt sums missing: {expected_sums_file}")

    sums = _parse_sums(sums_path)
    if sums.get("prebuilt-manifest.json") != sha256_file(manifest_path):
        raise AssembleError("prebuilt-manifest.json checksum mismatch")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    packages = manifest.get("packages", {})

    zstd = shutil.which("zstd")
    tar_cli = shutil.which("tar")
    if not zstd and not tar_cli:
        raise AssembleError("zstd CLI (or macOS bsdtar with zstd support) is required to unpack prebuilt archives")

    dirs: dict[str, Path] = {}
    for role in PREBUILT_ARCHIVE_ROLES:
        info = packages.get(role) or {}
        filename = info.get("file") or f"zhiyu-prebuilt-{role}.tar.zst"
        archive = prebuilt_dir / filename
        if not archive.is_file():
            raise AssembleError(f"missing prebuilt archive: {archive}")
        want = sums.get(filename)
        if not want or sha256_file(archive) != want:
            raise AssembleError(f"checksum mismatch for {filename}")
        if info.get("bytes") and archive.stat().st_size != int(info["bytes"]):
            raise AssembleError(f"byte size mismatch for {filename}")
        dest = unpack_dir / role
        shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True, exist_ok=True)
        if zstd:
            proc = subprocess.Popen([zstd, "-dc", str(archive)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                with tarfile.open(fileobj=proc.stdout, mode="r|*") as tf:
                    _safe_extract_tar_stream(tf, dest)
            finally:
                if proc.stdout:
                    proc.stdout.close()
                stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
                if proc.stderr:
                    proc.stderr.close()
                rc = proc.wait()
                if rc != 0:
                    raise AssembleError(f"zstd extract failed for {filename}: {stderr.strip()}")
        else:
            # macOS bsdtar reads zstd-compressed tar streams natively (no zstd CLI needed on the Pad).
            listing = subprocess.run([tar_cli, "-tf", str(archive)], capture_output=True, text=True)
            if listing.returncode != 0:
                raise AssembleError(f"tar list failed for {filename}: {listing.stderr.strip()}")
            for name in listing.stdout.splitlines():
                p = PurePosixPath(name)
                if p.is_absolute() or ".." in p.parts:
                    raise AssembleError(f"unsafe path in prebuilt archive: {name!r}")
            extracted = subprocess.run(
                [tar_cli, "-xf", str(archive), "-C", str(dest), "--no-same-owner", "--no-same-permissions"],
                capture_output=True, text=True,
            )
            if extracted.returncode != 0:
                raise AssembleError(f"tar extract failed for {filename}: {extracted.stderr.strip()}")
        dirs[role] = dest
    return manifest, dirs


# ---------------------------------------------------------------------------------------------
# 2. Apple IPSW members: SHA verification, .aea decryption & IM4P KernelCache decompression
# ---------------------------------------------------------------------------------------------

def prepare_apple_inputs(apple_dir: Path, *, build: str = "26C91", lock_path: Path | None = None,
                         unlink_encrypted: bool = True, components: tuple[str, ...] = apple_fetch.COMPONENTS,
                         progress=None) -> dict[str, Path]:
    """Verify pinned Apple members and decrypt .aea archives in-place."""
    apple_dir = Path(apple_dir)
    _source, members = apple_fetch.load_apple_members(build, lock_path, components=components)
    out: dict[str, Path] = {}
    keys_dir = apple_dir / "keys"
    for idx, m in enumerate(members, 1):
        comp = m["component"]
        enc_path = apple_dir / m["file"]
        if "plain" in m:
            plain_path = apple_dir / m["plain"]
            if (plain_path.is_file() and plain_path.stat().st_size == int(m["plain_bytes"])
                    and sha256_file(plain_path) == m["plain_sha256"]):
                out[comp] = plain_path
                if unlink_encrypted and enc_path.is_file():
                    enc_path.unlink(missing_ok=True)
                continue
            if not enc_path.is_file():
                raise AssembleError(f"missing Apple archive {enc_path.name} ({comp})")
            if enc_path.stat().st_size != int(m["bytes"]) or sha256_file(enc_path) != m["sha256"]:
                raise AssembleError(f"Apple archive checksum mismatch: {enc_path.name}")
            pem_path = keys_dir / f"{m['file']}.fcs.pem"
            if not pem_path.is_file():
                raise AssembleError(f"missing FCS key file: {pem_path}")
            if sha256_file(pem_path) != m["fcs_key_sha256"]:
                raise AssembleError(f"FCS key checksum mismatch: {pem_path.name}")
            if progress:
                progress("decrypt", idx / len(members), f"解密 Apple {comp} ({m['plain_bytes'] >> 20} MiB)")
            tmp_plain = plain_path.with_name(plain_path.name + ".tmp")
            tmp_plain.unlink(missing_ok=True)
            apple_aea.decrypt_file(enc_path, tmp_plain, key=pem_path)
            if tmp_plain.stat().st_size != int(m["plain_bytes"]) or sha256_file(tmp_plain) != m["plain_sha256"]:
                tmp_plain.unlink(missing_ok=True)
                raise AssembleError(f"decrypted {comp} checksum mismatch against apple.lock.toml")
            os.replace(tmp_plain, plain_path)
            if unlink_encrypted:
                enc_path.unlink(missing_ok=True)
            out[comp] = plain_path
        else:
            if not enc_path.is_file():
                raise AssembleError(f"missing Apple file {enc_path.name} ({comp})")
            if enc_path.stat().st_size != int(m["bytes"]) or sha256_file(enc_path) != m["sha256"]:
                raise AssembleError(f"Apple file checksum mismatch: {enc_path.name}")
            out[comp] = enc_path
    return out


def _der_field(data: bytes, at: int) -> tuple[int, int, int]:
    tag, length = data[at], data[at + 1]
    at += 2
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(data[at:at + count], "big")
        at += count
    return tag, at, length


def decompress_kernelcache(im4p_path: Path, out_path: Path, *, expected_sha256: str | None = None) -> Path:
    """Decode IM4P LZFSE KernelCache into an arm64e MH_FILESET Mach-O verified by SHA-256."""
    data = Path(im4p_path).read_bytes()
    tag, start, length = _der_field(data, 0)
    if tag != 0x30:
        raise AssembleError("KernelCache is not an ASN.1 SEQUENCE (IM4P)")
    at, items = start, []
    while at < start + length:
        _, body, size = _der_field(data, at)
        items.append(data[body:body + size])
        at = body + size
    if len(items) < 4 or items[0] != b"IM4P":
        raise AssembleError("KernelCache is missing IM4P header")
    raw = apple_aea.decompress_lzfse(items[3])
    if raw[:4] == b"\xca\xfe\xba\xbe":
        count = struct.unpack(">I", raw[4:8])[0]
        slices = [struct.unpack(">5I", raw[8 + 20 * i:28 + 20 * i]) for i in range(count)]
        arm64 = [s for s in slices if s[0] == 0x0100000C]
        if len(arm64) != 1:
            raise AssembleError("FAT KernelCache does not contain a unique arm64 slice")
        raw = raw[arm64[0][2]:arm64[0][2] + arm64[0][3]]
    if raw[:4] != b"\xcf\xfa\xed\xfe":
        raise AssembleError("decompressed KernelCache is not a 64-bit Mach-O")
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 and digest != expected_sha256:
        raise AssembleError(f"KernelCache SHA-256 {digest} != pinned {expected_sha256}")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(raw)
    return out_path


# ---------------------------------------------------------------------------------------------
# 3. Upstream workspace setup & native Linux APFS runner (no QEMU)
# ---------------------------------------------------------------------------------------------


def _merge_swift_apps(userland_dir: Path, env_root: Path, build_dir: Path, firmware_dir: Path) -> bool:
    """Locate foxshuoControl/foxshuoCamera/ErhaiTouchKeyboard inside unpacked userland and link for desktop.py."""
    ctrl_app = next((p for p in sorted(userland_dir.rglob("foxshuoControl.app")) if p.is_dir()), None)
    cam_app = next((p for p in sorted(userland_dir.rglob("foxshuoCamera.app")) if p.is_dir()), None)
    osk_app = next((p for p in sorted(userland_dir.rglob("ErhaiTouchKeyboard.app")) if p.is_dir()), None)
    if osk_app is not None:
        dest_osk = build_dir / "utilities/install/Library/Input Methods/ErhaiTouchKeyboard.app"
        shutil.rmtree(dest_osk, ignore_errors=True)
        dest_osk.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(osk_app, dest_osk, symlinks=True)
    osk_bin = next((p for p in sorted(userland_dir.rglob("erhai-osk")) if p.is_file()), None)
    if osk_bin is not None:
        dest_bin = build_dir / "utilities/install/usr/local/libexec/erhai-osk"
        dest_bin.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(osk_bin, dest_bin)
        dest_bin.chmod(0o755)
    if ctrl_app is None and cam_app is None:
        return False
    if ctrl_app is not None:
        cdir = env_root / "foxshuoControl/build"
        cdir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(ctrl_app, cdir / "foxshuoControl.app", symlinks=True, dirs_exist_ok=True)
        plist = next((p for p in sorted(userland_dir.rglob("org.foxshuo.control.plist")) if p.is_file()), None)
        if plist is not None:
            shutil.copy2(plist, env_root / "foxshuoControl/org.foxshuo.control.plist")
    if cam_app is not None:
        kdir = env_root / "foxshuoCamera"
        kdir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(cam_app, kdir / "foxshuoCamera.app", symlinks=True, dirs_exist_ok=True)
    dsp_bin = next((p for p in sorted(userland_dir.rglob("zhiyu-dsp")) if p.is_file()), None)
    if dsp_bin is not None:
        ddir = env_root / "zhiyuDsp"
        ddir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dsp_bin, ddir / "zhiyu-dsp")
        (ddir / "zhiyu-dsp").chmod(0o755)
        for extra_name in ("zhiyu-dsp.conf", "org.foxshuo.zhiyu-dsp.plist"):
            extra = next((p for p in sorted(userland_dir.rglob(extra_name)) if p.is_file()), None)
            if extra is not None:
                shutil.copy2(extra, ddir / extra_name)
    sensor_pack = Path(firmware_dir) / "sm8750-sensors.pack"
    if sensor_pack.is_file():
        bdir = env_root / "build_26c91"
        bdir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sensor_pack, bdir / "sm8750-sensors.pack")
    return True


def prepare_upstream_workspace(upstream_src: Path, firmware_dir: Path, prebuilt_dirs: dict[str, Path],
                               work_dir: Path, *, kernelcache_im4p: Path) -> dict:
    """Create `<work>/env/repo` + `<work>/build` ready for unmodified upstream scripts."""
    upstream_src = Path(upstream_src).resolve()
    firmware_dir = Path(firmware_dir).resolve()
    work_dir = Path(work_dir).resolve()
    env_root = work_dir / "env"
    repo_dir = env_root / "repo"
    build_dir = work_dir / "build"
    shutil.rmtree(env_root, ignore_errors=True)
    shutil.rmtree(build_dir, ignore_errors=True)
    # Copy (never symlink) into env/repo so upstream scripts calling Path(__file__).resolve()
    # stay rooted in env/repo (where firmware/vendor/zhiyu & slim apps live) instead of ro upstream.
    shutil.copytree(upstream_src, repo_dir, symlinks=False, dirs_exist_ok=True)

    # Mount the extracted stock firmware directory at firmware/vendor/zhiyu inside repo copy
    fw_parent = repo_dir / "firmware/vendor"
    if (repo_dir / "firmware").is_symlink():
        (repo_dir / "firmware").unlink()
    fw_parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(firmware_dir, fw_parent / "zhiyu", symlinks=False, dirs_exist_ok=True)

    # Populate build_dir following upstream pack() / hydrate() layout
    (build_dir / "builder/out/k27").mkdir(parents=True, exist_ok=True)
    shutil.copy2(prebuilt_dirs["kernel"] / "kernel.macho", build_dir / "builder/out/k27/kernel.macho")
    shutil.copytree(prebuilt_dirs["kexts"] / "native-kexts", build_dir / "native-kexts", symlinks=True)
    if (prebuilt_dirs["kexts"] / "persistent-kexts").is_dir():
        shutil.copytree(prebuilt_dirs["kexts"] / "persistent-kexts", build_dir / "persistent-kexts", symlinks=True)
    else:
        (build_dir / "persistent-kexts").mkdir(parents=True, exist_ok=True)

    u_dir = prebuilt_dirs["userland"]
    for sub in ("graphics", "utilities", "wifi", "rotate", "krunkit"):
        src_sub = u_dir / sub
        if src_sub.is_dir():
            shutil.copytree(src_sub, build_dir / sub, symlinks=True)

    # Inject WCN7860 firmware into wifi/install/Library/Firmware/WCN7860 via upstream wifi.py
    wifi_mod = runpy.run_path(str(repo_dir / "tools/build-support/wifi.py"))
    wifi_mod["place_firmware"](build_dir / "wifi/install")

    # Merge foxshuoControl/foxshuoCamera/ErhaiTouchKeyboard when present in userland archive
    use_foxshuo_slim = _merge_swift_apps(u_dir, env_root, build_dir, firmware_dir)

    # Decompress Apple KernelCache IM4P to build/driver-inputs/desktop_collection.bin
    k_pin = tomllib.loads((repo_dir / "pins/kernel-build.lock.toml").read_text(encoding="utf-8"))
    kc_sha = k_pin["desktop_collection"]["sha256"]
    decompress_kernelcache(kernelcache_im4p, build_dir / "driver-inputs/desktop_collection.bin",
                           expected_sha256=kc_sha)

    return dict(env_root=env_root, repo_dir=repo_dir, build_dir=build_dir,
                boot_dir=prebuilt_dirs["boot"], foxshuo_slim=use_foxshuo_slim)


def _sh_cmd_exists(name: str) -> str:
    found = shutil.which(name) or str(BIN_DIR / name)
    if not Path(found).exists():
        raise AssembleError(f"required on-tablet tool not found: {name}")
    return found


def ensure_apfs_module(ko_path: Path = APFS_KO) -> None:
    if Path("/sys/module/apfs").is_dir():
        return
    ko = Path(ko_path)
    if not ko.is_file():
        raise AssembleError(f"apfs kernel module missing: {ko}")
    proc = subprocess.run(["insmod", str(ko)], capture_output=True, text=True)
    if rc := proc.returncode:
        raise AssembleError(f"insmod {ko} failed (rc={rc}): {(proc.stderr or proc.stdout).strip()}")


def _attach_loop(path: Path, *, offset: int | None = None, size: int | None = None,
                 readonly: bool = False) -> str:
    cmd = ["losetup", "--find", "--show"]
    if readonly:
        cmd.append("--read-only")
    if offset is not None:
        cmd += ["--offset", str(offset)]
    if size is not None:
        cmd += ["--sizelimit", str(size)]
    cmd.append(str(path))
    return subprocess.check_output(cmd, text=True).strip()


def _detach_loop(dev: str) -> None:
    subprocess.run(["losetup", "--detach", dev], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make_native_local_job(apfs_ko: Path = APFS_KO):
    """Return a replacement for `apfs_vm.job` that runs directly under Linux without requiring pipefail."""
    pipefail_ok = subprocess.run(["sh", "-c", "set -o pipefail"], capture_output=True).returncode == 0

    def native_job(tools, name, script, disks, log, memory_mib=4096, cpus=4, timeout=7200,
                   ranges=None, binaries=None):
        ensure_apfs_module(apfs_ko)
        loops: list[str] = []
        mounts_before = set(Path("/proc/mounts").read_text(errors="replace").splitlines()) if Path("/proc/mounts").is_file() else set()
        log_path = Path(log)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            for index, (path, writable) in enumerate(disks):
                win = ranges[index] if ranges and index in ranges else None
                loops.append(_attach_loop(
                    Path(path),
                    offset=win[0] if win else None,
                    size=win[1] if win else None,
                    readonly=not writable,
                ))
            body = re.sub(r"/dev/vd([a-z])\b", lambda m: loops[ord(m[1]) - ord("a")], script)
            if not pipefail_ok:
                body = body.replace("set -o pipefail", "true")
            script_path = Path(tools.work) / f"{name}.sh"
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text("mkdir -p /m\n" + body, encoding="utf-8")
            with open(log_path, "w", encoding="utf-8") as out:
                proc = subprocess.run(["sh", "-e", str(script_path)], stdin=subprocess.DEVNULL,
                                      stdout=out, stderr=subprocess.STDOUT, timeout=timeout, cwd="/")
        finally:
            # Ensure any lingering mount points inside /m or /in/* are unmounted before detaching loops
            if Path("/proc/mounts").is_file():
                now = Path("/proc/mounts").read_text(errors="replace").splitlines()
                for line in reversed(now):
                    if line in mounts_before:
                        continue
                    cols = line.split()
                    if len(cols) >= 2 and (cols[1] == "/m" or cols[1].startswith("/in/")):
                        subprocess.run(["umount", "-l", cols[1]], check=False)
            for loop in reversed(loops):
                _detach_loop(loop)
        text = log_path.read_text(errors="replace")
        if proc.returncode:
            tail = "\n".join(text.splitlines()[-25:])
            raise AssembleError(f"native APFS job {name} failed (rc={proc.returncode}, log={log_path}):\n{tail}")
        return text + "APFS-JOB-OK\n"

    return native_job


def scan_inventory_native(root_disk: Path, layout: dict, data_seed: Path, work_dir: Path,
                          scanner: Path, *, project_image: Path | None = None,
                          include_data: bool = True, apfs_ko: Path = APFS_KO) -> dict:
    """Native-Linux replacement for trust_gate.scan (mounts volumes read-only cleanly, zero QEMU)."""
    ensure_apfs_module(apfs_ko)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    main = layout["main"]
    roles = {v["role"]: v["index"] for v in main["volumes"]}
    vol_specs = [("OS", roles[0x1], main["offset"], main["size"]),
                 ("Preboot", roles[0x10], main["offset"], main["size"])]
    if include_data:
        vol_specs.append(("Data", roles[0x40], main["offset"], main["size"]))
    targets: list[tuple[str, Path, int | None, int | None, str]] = [
        (label, root_disk, off, sz, f"ro,vol={idx}") for label, idx, off, sz in vol_specs
    ]

    unpacked_proj: Path | None = None
    if project_image is not None:
        packed_mod = sys.modules["packed_ramdisk"]
        blob = Path(project_image).read_bytes()
        logical, extents = packed_mod.regions(blob)
        unpacked_proj = work_dir / "scan-project.img"
        with open(unpacked_proj, "wb") as f:
            f.truncate(logical)
            for off, blk in extents:
                f.seek(off)
                f.write(blk)
        targets.append(("Project", unpacked_proj, None, None, "ro"))

    inv_files: list[Path] = []
    mnt_base = work_dir / "scan-mnt"
    mnt_base.mkdir(parents=True, exist_ok=True)
    try:
        for label, img_path, off, sz, opts in targets:
            loop = _attach_loop(img_path, offset=off, size=sz, readonly=True)
            mnt = mnt_base / label
            mnt.mkdir(parents=True, exist_ok=True)
            inv_out = work_dir / f"{label}.inventory"
            try:
                subprocess.run(["mount", "-t", "apfs", "-o", opts, loop, str(mnt)], check=True)
                try:
                    with open(inv_out, "wb") as fh:
                        subprocess.run([str(scanner), str(mnt)], stdout=fh, check=True)
                finally:
                    subprocess.run(["umount", str(mnt)], check=True)
            finally:
                _detach_loop(loop)
            inv_files.append(inv_out)
    finally:
        if unpacked_proj is not None:
            unpacked_proj.unlink(missing_ok=True)

    trust_gate = sys.modules["trust_gate"]
    # Rewrite recorded paths to start with '/image/<Label>/' so signable_records() filters match upstream
    records = []
    for (label, *_), inv_file in zip(targets, inv_files):
        mnt_prefix = str(mnt_base / label)
        for rec in trust_gate.inventory_records(inv_file):
            p = rec["path"]
            if p.startswith(mnt_prefix):
                rec["path"] = f"/image/{label}" + p[len(mnt_prefix):]
            records.append(rec)

    binding = trust_gate.root_binding(root_disk)
    return dict(**binding,
                seed_sha256=sha256_file(data_seed),
                project_sha256=sha256_file(project_image) if project_image else None,
                records=records)


# ---------------------------------------------------------------------------------------------
# 4. KernelCollection linking & board ADT synthesis
# ---------------------------------------------------------------------------------------------

def link_kernel_collection(repo_dir: Path, build_dir: Path, out_lz4: Path, out_raw_size: Path, *,
                           env_extra: dict[str, str] | None = None) -> tuple[Path, Path]:
    """Run upstream `collection.py --persistent-data` and LZ4-compress for ZHYB."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    if env_extra:
        env.update(env_extra)
    subprocess.run([sys.executable, str(repo_dir / "tools/build-support/collection.py"),
                    str(build_dir), "--persistent-data"], check=True, env=env,
                   stdout=subprocess.DEVNULL)
    kc_raw = build_dir / "kernelcollection-persistent.bin"
    if not kc_raw.is_file():
        raise AssembleError(f"collection.py did not produce {kc_raw}")
    lz4 = _sh_cmd_exists("lz4")
    out_lz4 = Path(out_lz4)
    out_raw_size = Path(out_raw_size)
    out_lz4.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run([lz4, "-9", "-BI", "--no-frame-crc", "--content-size", "-c", str(kc_raw)],
                          capture_output=True, check=True)
    out_lz4.write_bytes(proc.stdout)
    out_raw_size.write_text(str(kc_raw.stat().st_size), encoding="utf-8")
    return out_lz4, out_raw_size


def build_board_adt(repo_dir: Path, hw_dtb: Path, system_uuid: str, out_adt: Path, *,
                    product: str = "TB378FC", debug: bool = False,
                    env_extra: dict[str, str] | None = None,
                    identity: tid.TabletIdentity | None = None) -> Path:
    """Build `zhiyu-26c91.adt` bound to the generated APFS System volume UUID and tablet identity."""
    repo_dir = Path(repo_dir)
    out_adt = Path(out_adt)
    out_adt.parent.mkdir(parents=True, exist_ok=True)
    active_identity = identity or tid.generate_random_identity()
    boot_kc = runpy.run_path(str(repo_dir / "tools/boot-build-kc.py"))
    board_mod = runpy.run_path(str(repo_dir / "tools/board.py"))
    with tempfile.TemporaryDirectory(dir=out_adt.parent) as td:
        work = Path(td)
        device = work / "board"
        (device / "tooling/adt").mkdir(parents=True)
        (device / "configs").mkdir(parents=True)
        generator = device / "tooling/adt/make-erhai-adt.py"
        shutil.copyfile(repo_dir / "boot/adt/make-erhai-adt.py", generator)

        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        if env_extra:
            env.update(env_extra)
        # Provide board identity tail + firmware versions matching tools/build persistent desktop
        cmd_str = bp.build_cmdline(debug=debug)
        head, tail = boot_kc["split_boot_args"](cmd_str)
        _ = head
        identity_path = work / "board-identity.toml"
        prev_env = os.environ.copy()
        try:
            os.environ.update(env)
            boot_kc["write_identity_with_tail"](board_mod["TOML"], identity_path, tail,
                                                persistent=True, product=None)
        finally:
            os.environ.clear()
            os.environ.update(prev_env)
        identity_path.write_text(
            tid.patch_identity_toml(identity_path.read_text(encoding="utf-8"), active_identity),
            encoding="utf-8",
        )
        (device / "board.toml").symlink_to(identity_path)
        (device / "configs/k27-gop-display.toml").symlink_to(board_mod["GOP"])
        modules = work / "UniXNU/scripts"
        modules.mkdir(parents=True)
        (modules / "unixnu").symlink_to(repo_dir / "boot/adt/unixnu")
        env["UNIXNU_RESEARCH"] = str(work)
        subprocess.run(
            [sys.executable, str(generator), str(out_adt),
             "--dtb-in", str(hw_dtb),
             "--identity", str(identity_path),
             "--root-volume-uuid", bp.canonical_uuid(system_uuid),
             "--unique-chip-id", active_identity.ecid_hex,
             "--data", "--trust"],
            check=True, env=env, stdout=subprocess.DEVNULL,
        )
        out_adt.write_bytes(tid.patch_adt_nvram(out_adt.read_bytes(), active_identity))
    return out_adt


# ---------------------------------------------------------------------------------------------
# 5. Fast store bitmap commit + full on-tablet orchestration
# ---------------------------------------------------------------------------------------------

def seal_store_inplace(disk: Disk, macos_first_sector: int, geometry: store_mod.StoreGeometry,
                       scan_limit_byte: int, extra_pages: set[int], *, sector: int = 4096) -> dict:
    """Scan `[first_byte .. scan_limit_byte)` + `extra_pages` and write `SHNGDATA` bitmap & block 0 header."""
    part_base = macos_first_sector * sector
    first_byte = geometry.first_page_block * PAGE
    bitmap = bytearray(geometry.bitmap_blocks * PAGE)
    zero_page = b"\x00" * PAGE
    present = 0

    def mark_page(p: int) -> None:
        nonlocal present
        byte_idx = p >> 3
        bit_mask = 1 << (p & 7)
        if not (bitmap[byte_idx] & bit_mask):
            bitmap[byte_idx] |= bit_mask
            present += 1

    # 1. Scan initial populated region (GPT + ISC + main up to container_bytes)
    chunk_pages = 1024  # 4 MiB chunks
    limit_pages = min(geometry.pages, (scan_limit_byte + PAGE - 1) // PAGE)
    for base_p in range(0, limit_pages, chunk_pages):
        n = min(chunk_pages, limit_pages - base_p)
        buf = disk.read(part_base + first_byte + base_p * PAGE, n * PAGE)
        mv = memoryview(buf)
        for i in range(n):
            if mv[i * PAGE:(i + 1) * PAGE] != zero_page:
                mark_page(base_p + i)

    # 2. Scan pages written later by system_disk.finish() (grown superblock/spaceman + backup GPT)
    for p in sorted(extra_pages):
        if limit_pages <= p < geometry.pages:
            blk = disk.read(part_base + first_byte + p * PAGE, PAGE)
            if blk != zero_page:
                mark_page(p)

    # Write bitmap first, fsync, then write SHNGDATA block 0 header LAST.
    disk.write(part_base + PAGE, bytes(bitmap))
    disk.flush()
    header = store_mod.store_header(geometry.pages, present)
    disk.write(part_base, header)
    disk.flush()
    return dict(pages=geometry.pages, present_pages=present, logical_bytes=geometry.logical_bytes)


def _read_only_volumes(disk_path: Path, base_offset: int, logical: int, mkapfs: Path,
                       system_disk_mod, repo_dir: Path) -> dict:
    """Parse APFS containers and volume layout strictly read-only (zero writes to macos partition)."""
    import uuid
    tools = system_disk_mod.volume_tools(mkapfs)
    grow_mod = getattr(tools, "grow", None)
    if grow_mod is None:
        spec = importlib.util.spec_from_file_location(
            "grow_data_store", repo_dir / "image/apfs-tools/scripts/grow-data-store.py"
        )
        assert spec and spec.loader
        grow_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(grow_mod)
    fletcher64 = grow_mod.fletcher64

    class _ReadOnlySliceView:
        def __init__(self, fd: int, offset: int, length: int):
            self.fd = fd
            self.offset = offset
            self.length = length

        def __getitem__(self, key):
            if not isinstance(key, slice) or key.step not in (None, 1):
                raise TypeError("_ReadOnlySliceView only supports contiguous slices")
            start, stop, _ = key.indices(self.length)
            if stop <= start:
                return b""
            data = os.pread(self.fd, stop - start, self.offset + start)
            if len(data) != stop - start:
                raise AssembleError(f"APFS short read at byte {start}: got {len(data)} of {stop - start} B")
            return data

    class _ReadOnlyImage:
        def __init__(self, offset: int, length: int):
            self.handle = open(disk_path, "rb")
            self.fd = self.handle.fileno()
            self.offset = base_offset + offset
            self.length = length
            self.changed: set[int] = set()
            self.map = _ReadOnlySliceView(self.fd, self.offset, self.length)

        def block(self, number: int, kind: int | None = None) -> bytearray:
            if number < 0 or (number + 1) * PAGE > self.length:
                raise AssembleError(f"APFS block {number} out of range (length={self.length})")
            data = bytearray(os.pread(self.fd, PAGE, self.offset + number * PAGE))
            if len(data) != PAGE:
                raise AssembleError(f"APFS short read at block {number}: got {len(data)} B")
            if fletcher64(data[8:]) != data[:8]:
                raise AssembleError(f"APFS checksum mismatch at block {number}")
            if kind is not None and struct.unpack_from("<I", data, 24)[0] & 0xFFFF != kind:
                raise AssembleError(f"APFS block {number}: unexpected object type {kind:#x}")
            return data

        def close(self) -> None:
            self.handle.close()

    result = {}
    for name, (offset, size) in zip(("isc", "main"), system_disk_mod.geometry(logical)):
        ro_img = _ReadOnlyImage(offset, size)
        try:
            entries = []
            for index, _, _, apsb in tools.Container(ro_img).volumes():
                role, = struct.unpack_from("<H", apsb, tools.APSB_ROLE)
                entries.append(dict(
                    index=index,
                    name=bytes(apsb[tools.APSB_NAME:tools.APSB_NAME + 256]).split(b"\0")[0].decode("utf-8", "replace"),
                    role=role,
                    uuid=str(uuid.UUID(bytes=bytes(apsb[tools.APSB_UUID:tools.APSB_UUID + 16]))).upper(),
                    group=str(uuid.UUID(bytes=bytes(apsb[tools.APSB_GROUP:tools.APSB_GROUP + 16]))).upper(),
                    features=tools.u64(apsb, tools.APSB_FEATURES),
                ))
            result[name] = dict(offset=offset, size=size, volumes=entries)
        finally:
            ro_img.close()
    return result


def _prepare_assemble_context(*, scratch_dir: Path, firmware_dir: Path, upstream_src: Path, bin_dir: Path,
                              apfs_ko: Path, build: str, account: dict | None,
                              apple_components: tuple[str, ...], prebuilt_sums_pin: Path | None,
                              allow_unlisted_firmware: bool, emit) -> dict:
    """Verify prebuilts + Apple inputs, build upstream workspace and desktop recipe."""
    scratch_dir = Path(scratch_dir)
    prebuilt_dir = scratch_dir / "prebuilt"
    apple_dir = scratch_dir / "apple"
    work_dir = scratch_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    mkapfs = bin_dir / "mkapfs"
    apfsck = bin_dir / "apfsck"
    scanner = bin_dir / "macho-inventory"
    for tool in (mkapfs, apfsck, scanner):
        if not tool.is_file():
            raise AssembleError(f"missing on-tablet binary: {tool}")

    emit("verify", 0.0, "校验并解包预编译系统组件")
    manifest, prebuilt_dirs = verify_and_unpack_prebuilts(
        prebuilt_dir, work_dir / "prebuilts", expected_sums_file=prebuilt_sums_pin,
    )

    emit("decrypt", 0.0, "校验并准备 Apple macOS 镜像输入")
    apple_files = prepare_apple_inputs(
        apple_dir, build=build, unlink_encrypted=True, components=apple_components, progress=emit,
    )

    revision = (manifest.get("commit") or "unknown")[:12]
    epoch = str(manifest.get("source_date_epoch") or 1794009600)
    env_extra = {
        "PROJECT_REVISION": revision,
        "SOURCE_DATE_EPOCH": epoch,
        "APFS_PREBUILT_DIR": str(bin_dir),
    }

    emit("prepare", 0.2, "准备工作目录与驱动配置")
    ws = prepare_upstream_workspace(upstream_src, firmware_dir, prebuilt_dirs, work_dir / "up",
                                    kernelcache_im4p=apple_files["KernelCache"])
    repo_dir, build_dir, boot_dir = ws["repo_dir"], ws["build_dir"], ws["boot_dir"]
    if ws["foxshuo_slim"]:
        env_extra["FOXSHUO_SLIM"] = "1"
    if allow_unlisted_firmware:
        env_extra["FOXSHUO_ALLOW_UNLISTED_FIRMWARE"] = "1"

    img_dir = str(repo_dir / "image")
    if img_dir not in sys.path:
        sys.path.insert(0, img_dir)
    import apfs_vm  # type: ignore
    import apple_trust  # type: ignore
    import build_volumes  # type: ignore
    import packed_ramdisk  # type: ignore
    import system_disk  # type: ignore
    import trust_gate  # type: ignore

    native_job = make_native_local_job(apfs_ko)
    apfs_vm.job = native_job
    build_volumes.job = native_job
    trust_gate.apfs_vm.job = native_job

    tools = apfs_vm.Local(work_dir / "apfs-work", apfs_ko, bin_dir)
    desktop_mod = runpy.run_path(str(repo_dir / "tools/build-support/desktop.py"))
    recipe_work = work_dir / "recipe"
    recipe_work.mkdir(parents=True, exist_ok=True)
    prev_env = os.environ.copy()
    try:
        os.environ.update(env_extra)
        recipe_in: Path | None = None
        if account:
            recipe_in = recipe_work / "account.toml"
            lines = ["[settings]"]
            for k, v in account.items():
                lines.append(f"{json.dumps(k)} = {json.dumps(v, ensure_ascii=False)}")
            recipe_in.write_text("\n".join(lines) + "\n", encoding="utf-8")
        recipe_toml = desktop_mod["desktop_recipe"](build_dir, recipe_in, recipe_work, development=False)
    finally:
        os.environ.clear()
        os.environ.update(prev_env)
    recipe = tomllib.loads(recipe_toml.read_text(encoding="utf-8"))
    recipe["base"] = recipe_toml.parent

    return dict(
        scratch_dir=scratch_dir, apple_dir=apple_dir, work_dir=work_dir,
        mkapfs=mkapfs, apfsck=apfsck, scanner=scanner, manifest=manifest,
        env_extra=env_extra, repo_dir=repo_dir, build_dir=build_dir, boot_dir=boot_dir,
        foxshuo_slim=ws["foxshuo_slim"], apfs_vm=apfs_vm, apple_trust=apple_trust,
        build_volumes=build_volumes, packed_ramdisk=packed_ramdisk,
        system_disk=system_disk, trust_gate=trust_gate, tools=tools,
        apple_files=apple_files, recipe=recipe,
    )


def _build_boot_from_layout(*, ctx: dict, window_dev: Path, layout: dict, logical: int,
                            stock_boot_a: bytes, build: str, system_uuid: str | None,
                            debug: bool, boot_out_dir: Path, apple_components: tuple[str, ...],
                            apfs_ko: Path, include_data: bool, emit) -> tuple[str, Path, bytes]:
    """Build Project volume, TrustCache, KC, ADT and assemble/verify 96 MiB `boot_a.img`."""
    work_dir = ctx["work_dir"]
    mkapfs = ctx["mkapfs"]
    scanner = ctx["scanner"]
    build_volumes = ctx["build_volumes"]
    packed_ramdisk = ctx["packed_ramdisk"]
    system_disk = ctx["system_disk"]
    apple_trust = ctx["apple_trust"]
    trust_gate = ctx["trust_gate"]
    tools = ctx["tools"]
    repo_dir = ctx["repo_dir"]
    build_dir = ctx["build_dir"]
    boot_dir = ctx["boot_dir"]
    env_extra = ctx["env_extra"]
    recipe = ctx["recipe"]

    sys_vol = next((v for v in layout["main"]["volumes"] if v["role"] == 0x1), None)
    if sys_vol is None:
        raise AssembleError("APFS main container missing System (OS) volume")
    if system_uuid and bp.canonical_uuid(system_uuid) != sys_vol["uuid"]:
        raise AssembleError(f"built System UUID {sys_vol['uuid']} != requested {system_uuid}")
    chosen_uuid = sys_vol["uuid"]

    emit("project", 0.65, "构建只读项目卷并计算 TrustCache 签名")
    proj_work = work_dir / "proj-work"
    shutil.rmtree(proj_work, ignore_errors=True)
    proj_work.mkdir(parents=True, exist_ok=True)
    proj_img = proj_work / "project.img"
    proj_mib = build_volumes.project_size_mib(recipe)
    build_volumes.empty(proj_img, proj_mib << 20)
    subprocess.run([str(mkapfs), "-L", "Project", "-u", build_volumes.UUID["Project"], str(proj_img)],
                   check=True, stdout=subprocess.DEVNULL)
    build_volumes.project(tools, proj_img, proj_work, recipe)
    proj_packed = proj_work / "scratch-project.img"
    packed_ramdisk.pack(proj_img, proj_packed)
    disk_seed = proj_work / "scratch-disk.img"
    system_disk.empty_seed(disk_seed, logical)

    (work_dir / "disk.json").write_text(json.dumps(layout, indent=2) + "\n", encoding="utf-8")
    trust_scan = work_dir / "trust-scan"
    shutil.rmtree(trust_scan, ignore_errors=True)
    inv = scan_inventory_native(window_dev, layout, disk_seed, trust_scan,
                                scanner, project_image=proj_packed,
                                include_data=include_data, apfs_ko=apfs_ko)
    apple_cache_link = work_dir / "apple-links"
    apple_cache_link.mkdir(parents=True, exist_ok=True)
    _, apple_members = apple_fetch.load_apple_members(build, components=apple_components)
    base_trust = apple_trust.apple_bundle(ctx["apple_dir"], apple_members)
    final_trust = trust_gate.make_trust(inv["records"], base_trust)

    emit("kc_adt", 0.8, "链接 KernelCollection 并生成设备树与唯一硬件身份")
    boot_out_dir = Path(boot_out_dir)
    parts_dir = boot_out_dir / "parts"
    shutil.rmtree(parts_dir, ignore_errors=True)
    for sub in ("boot", "kernel"):
        (parts_dir / sub).mkdir(parents=True, exist_ok=True)
    link_kernel_collection(repo_dir, build_dir, parts_dir / boot_parts.KC_LZ4,
                           parts_dir / boot_parts.KC_RAW_SIZE, env_extra=env_extra)
    identity, _ = tid.resolve_tablet_identity(stock_boot_a)
    build_board_adt(repo_dir, boot_dir / "zhiyu.hw.dtb", chosen_uuid, parts_dir / boot_parts.ADT,
                    debug=debug, env_extra=env_extra, identity=identity)

    for rel in (boot_parts.STAGE0, boot_parts.FRAME_MACOS, boot_parts.FRAME_ANDROID, boot_parts.SHIM):
        fname = Path(rel).name
        shutil.copy2(boot_dir / fname, parts_dir / rel)
    key_src = boot_dir / "avb_testkey_rsa4096.pem"
    if key_src.is_file():
        shutil.copy2(key_src, parts_dir / boot_parts.KEY)
    (parts_dir / boot_parts.SEED).write_bytes(disk_seed.read_bytes() + proj_packed.read_bytes())
    (parts_dir / boot_parts.TRUST).write_bytes(final_trust)
    loaded_parts = boot_parts.load_parts(parts_dir)
    key_pem = loaded_parts.get(boot_parts.KEY) or boot_parts.DEFAULT_KEY_PATH.read_text(encoding="utf-8")
    payload = boot_parts.build_payload(loaded_parts, debug=debug)
    boot_image = boot_parts.assemble_boot_a(
        loaded_parts, stock_boot_a, debug=debug, system_uuid=chosen_uuid, key_pem=key_pem, payload=payload,
    )
    v_boot = boot_parts.verify_boot_a(boot_image, key_pem=key_pem, debug=debug, system_uuid=chosen_uuid)
    if not v_boot["ok"]:
        raise AssembleError("assembled boot_a self-check failed: " + "; ".join(v_boot["problems"]))
    boot_out = boot_out_dir / "boot_a.img"
    boot_out.write_bytes(boot_image)
    return chosen_uuid, boot_out, boot_image


def assemble_on_tablet(*, disk: Disk, macos_first_sector: int, macos_partition_bytes: int,
                       workspace_bytes: int, scratch_dir: Path, firmware_dir: Path,
                       stock_boot_a: bytes, sector: int = 4096, build: str = "26C91",
                       system_uuid: str | None = None, debug: bool = False,
                       account: dict | None = None, detach_scratch=None,
                       boot_out_dir: Path = Path("/run/foxshuo-boot"),
                       upstream_src: Path = UPSTREAM_DIR, bin_dir: Path = BIN_DIR,
                       apfs_ko: Path = APFS_KO, prebuilt_sums_pin: Path | None = PREBUILT_SUMS_PIN,
                       allow_unlisted_firmware: bool = False,
                       progress=None) -> dict:
    """Assemble macOS system disk in-place on the `macos` partition and synthesize 96 MiB `boot_a`."""
    try:
        return _assemble_on_tablet_impl(
            disk=disk, macos_first_sector=macos_first_sector,
            macos_partition_bytes=macos_partition_bytes, workspace_bytes=workspace_bytes,
            scratch_dir=scratch_dir, firmware_dir=firmware_dir, stock_boot_a=stock_boot_a,
            sector=sector, build=build, system_uuid=system_uuid, debug=debug, account=account,
            detach_scratch=detach_scratch, boot_out_dir=boot_out_dir, upstream_src=upstream_src,
            bin_dir=bin_dir, apfs_ko=apfs_ko, prebuilt_sums_pin=prebuilt_sums_pin,
            allow_unlisted_firmware=allow_unlisted_firmware,
            progress=progress,
        )
    except SystemExit as exc:
        raise AssembleError(f"upstream helper aborted cleanly (SystemExit {exc.code})") from exc


def assemble_boot_preserve_data(*, disk: Disk, macos_first_sector: int, macos_partition_bytes: int,
                                scratch_dir: Path, firmware_dir: Path, stock_boot_a: bytes,
                                sector: int = 4096, build: str = "26C91",
                                system_uuid: str | None = None, debug: bool = False,
                                account: dict | None = None, detach_scratch=None,
                                boot_out_dir: Path = Path("/run/foxshuo-boot"),
                                upstream_src: Path = UPSTREAM_DIR, bin_dir: Path = BIN_DIR,
                                apfs_ko: Path = APFS_KO, prebuilt_sums_pin: Path | None = PREBUILT_SUMS_PIN,
                                allow_unlisted_firmware: bool = False,
                                progress=None) -> dict:
    """Preserve existing macOS System/Data/Preboot partition untouched and rebuild 96 MiB `boot_a`."""
    try:
        return _assemble_boot_preserve_data_impl(
            disk=disk, macos_first_sector=macos_first_sector,
            macos_partition_bytes=macos_partition_bytes, scratch_dir=scratch_dir,
            firmware_dir=firmware_dir, stock_boot_a=stock_boot_a, sector=sector,
            build=build, system_uuid=system_uuid, debug=debug, account=account,
            detach_scratch=detach_scratch, boot_out_dir=boot_out_dir,
            upstream_src=upstream_src, bin_dir=bin_dir, apfs_ko=apfs_ko,
            prebuilt_sums_pin=prebuilt_sums_pin,
            allow_unlisted_firmware=allow_unlisted_firmware,
            progress=progress,
        )
    except SystemExit as exc:
        raise AssembleError(f"upstream helper aborted cleanly (SystemExit {exc.code})") from exc


def _assemble_boot_preserve_data_impl(*, disk: Disk, macos_first_sector: int, macos_partition_bytes: int,
                                      scratch_dir: Path, firmware_dir: Path, stock_boot_a: bytes,
                                      sector: int = 4096, build: str = "26C91",
                                      system_uuid: str | None = None, debug: bool = False,
                                      account: dict | None = None, detach_scratch=None,
                                      boot_out_dir: Path = Path("/run/foxshuo-boot"),
                                      upstream_src: Path = UPSTREAM_DIR, bin_dir: Path = BIN_DIR,
                                      apfs_ko: Path = APFS_KO,
                                      prebuilt_sums_pin: Path | None = PREBUILT_SUMS_PIN,
                                      allow_unlisted_firmware: bool = False,
                                      progress=None) -> dict:
    if sector <= 0 or sector % 512:
        raise AssembleError(f"invalid sector size: {sector}")
    emit = progress or (lambda *_a, **_k: None)
    v_store = store_mod.verify_store(disk, macos_first_sector, macos_partition_bytes,
                                     sector=sector, allow_runtime_writes=True)
    if not v_store["valid"]:
        raise AssembleError("existing macos SHNGDATA store is invalid (use Mode B to reinstall): "
                            + "; ".join(v_store["errors"]))

    ctx = _prepare_assemble_context(
        scratch_dir=scratch_dir, firmware_dir=firmware_dir, upstream_src=upstream_src,
        bin_dir=bin_dir, apfs_ko=apfs_ko, build=build, account=account,
        apple_components=apple_fetch.BOOT_COMPONENTS,
        prebuilt_sums_pin=prebuilt_sums_pin,
        allow_unlisted_firmware=allow_unlisted_firmware,
        emit=emit,
    )
    geometry = store_mod.StoreGeometry(macos_partition_bytes)
    part_base = macos_first_sector * sector
    first_byte = geometry.first_page_block * PAGE
    logical = geometry.logical_bytes

    ensure_apfs_module(apfs_ko)
    emit("system_disk", 0.2, "正在只读扫描现有 macOS 系统卷（完全不动个人数据）")
    layout = _read_only_volumes(Path(disk.path), part_base + first_byte, logical,
                                ctx["mkapfs"], ctx["system_disk"], ctx["repo_dir"])
    roles_present = {v["role"] for v in layout["main"]["volumes"]}
    for need_role, label in ((0x1, "OS"), (0x10, "Preboot"), (0x40, "Data")):
        if need_role not in roles_present:
            raise AssembleError(f"existing macOS container missing {label} volume (use Mode B to reinstall)")

    window_dev = Path(_attach_loop(Path(disk.path), offset=part_base + first_byte, size=logical, readonly=True))
    try:
        chosen_uuid, boot_out, boot_image = _build_boot_from_layout(
            ctx=ctx, window_dev=window_dev, layout=layout, logical=logical,
            stock_boot_a=stock_boot_a, build=build, system_uuid=system_uuid,
            debug=debug, boot_out_dir=boot_out_dir,
            apple_components=apple_fetch.BOOT_COMPONENTS,
            apfs_ko=apfs_ko, include_data=False, emit=emit,
        )
    finally:
        _detach_loop(str(window_dev))
    if detach_scratch is not None:
        detach_scratch()
    emit("seal", 1.0, "保资料增量引导构建与自检全部通过（macOS 盘 0 字节写入）")
    return dict(
        ok=True,
        preserve_data=True,
        system_uuid=chosen_uuid,
        boot_a_path=str(boot_out),
        boot_a_sha256=hashlib.sha256(boot_image).hexdigest(),
        boot_a_bytes=len(boot_image),
        store_verify=v_store,
        foxshuo_slim=ctx["foxshuo_slim"],
    )


def _assemble_on_tablet_impl(*, disk: Disk, macos_first_sector: int, macos_partition_bytes: int,
                             workspace_bytes: int, scratch_dir: Path, firmware_dir: Path,
                             stock_boot_a: bytes, sector: int = 4096, build: str = "26C91",
                             system_uuid: str | None = None, debug: bool = False,
                             account: dict | None = None, detach_scratch=None,
                             boot_out_dir: Path = Path("/run/foxshuo-boot"),
                             upstream_src: Path = UPSTREAM_DIR, bin_dir: Path = BIN_DIR,
                             apfs_ko: Path = APFS_KO,
                             prebuilt_sums_pin: Path | None = PREBUILT_SUMS_PIN,
                             allow_unlisted_firmware: bool = False,
                             progress=None) -> dict:
    if sector <= 0 or sector % 512:
        raise AssembleError(f"invalid sector size: {sector}")
    emit = progress or (lambda *_a, **_k: None)
    ctx = _prepare_assemble_context(
        scratch_dir=scratch_dir, firmware_dir=firmware_dir, upstream_src=upstream_src,
        bin_dir=bin_dir, apfs_ko=apfs_ko, build=build, account=account,
        apple_components=apple_fetch.COMPONENTS,
        prebuilt_sums_pin=prebuilt_sums_pin,
        allow_unlisted_firmware=allow_unlisted_firmware,
        emit=emit,
    )
    work_dir = ctx["work_dir"]
    mkapfs = ctx["mkapfs"]
    apfsck = ctx["apfsck"]
    apple_files = ctx["apple_files"]
    build_volumes = ctx["build_volumes"]
    system_disk = ctx["system_disk"]
    tools = ctx["tools"]
    recipe = ctx["recipe"]

    geometry = store_mod.StoreGeometry(macos_partition_bytes)
    part_base = macos_first_sector * sector
    first_byte = geometry.first_page_block * PAGE
    logical = geometry.logical_bytes
    # Initial APFS main container size sits cleanly below workspace_bytes so scratch ext4 stays untouched.
    main_off = MIB + system_disk.ISC_BYTES
    container_bytes = min(workspace_bytes - main_off - GIB, max(22 * GIB, workspace_bytes - main_off - (2 * GIB)))
    container_bytes = (container_bytes // MIB) * MIB
    if container_bytes < 20 * GIB:
        raise AssembleError(f"workspace {workspace_bytes >> 30} GiB too small for initial APFS container")

    # Clear block 0 before writing anything inside workspace
    disk.write(part_base, bytes(PAGE))
    disk.flush()

    ensure_apfs_module(apfs_ko)
    emit("system_disk", 0.1, "正在就地写入 APFS 系统盘（System / Preboot / Data）")
    window_dev = Path(_attach_loop(Path(disk.path), offset=part_base + first_byte, size=logical))
    layout = None
    try:
        vol_tmp = work_dir / "vol-tmp"
        shutil.rmtree(vol_tmp, ignore_errors=True)
        vol_tmp.mkdir(parents=True, exist_ok=True)
        layout = build_volumes.system(
            tools, window_dev, logical, lambda name: apple_files[name], recipe,
            in_system=False, tmp=vol_tmp, grown=container_bytes,
        )
        chosen_uuid, boot_out, boot_image = _build_boot_from_layout(
            ctx=ctx, window_dev=window_dev, layout=layout, logical=logical,
            stock_boot_a=stock_boot_a, build=build, system_uuid=system_uuid,
            debug=debug, boot_out_dir=boot_out_dir,
            apple_components=apple_fetch.COMPONENTS,
            apfs_ko=apfs_ko, include_data=True, emit=emit,
        )

        # Preload apfs-add-volumes + grow-data-store BEFORE detaching scratch, since system_disk
        # lives under <scratch>/work/up/env/repo/image which vanishes once scratch unmounts.
        if hasattr(system_disk, "volume_tools"):
            system_disk.volume_tools(mkapfs)
        # Unmount scratch BEFORE finish() expands the container and writes backup GPT into scratch zone!
        emit("seal", 0.9, "扩展 APFS 主容器并封存 SHNGDATA 磁盘存储")
        if detach_scratch is not None:
            detach_scratch()
        finish_pages = system_disk.finish(window_dev, mkapfs)
        os.sync()
        subprocess.run(["blockdev", "--flushbufs", str(window_dev)], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    finally:
        _detach_loop(str(window_dev))
    subprocess.run(["blockdev", "--flushbufs", str(disk.path)], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Read-only apfsck verification across ISC and grown Main container
    emit("seal", 0.94, "正在校验 APFS 系统卷结构完整性 (apfsck)")
    for name, (off, sz) in (("isc", (MIB, system_disk.ISC_BYTES)),
                            ("main", (MIB + system_disk.ISC_BYTES, logical - 2 * MIB - system_disk.ISC_BYTES))):
        chk_loop = _attach_loop(Path(disk.path), offset=part_base + first_byte + off, size=sz, readonly=True)
        try:
            proc = subprocess.run([str(apfsck), chk_loop], capture_output=True, text=True)
            if proc.returncode != 0:
                raise AssembleError(f"apfsck {name} failed (rc={proc.returncode}): {proc.stdout}\n{proc.stderr}")
        finally:
            _detach_loop(chk_loop)

    emit("seal", 0.97, "正在写入 SHNGDATA 封存校验头")
    seal_info = seal_store_inplace(disk, macos_first_sector, geometry, main_off + container_bytes,
                                   finish_pages, sector=sector)
    v_store = store_mod.verify_store(disk, macos_first_sector, macos_partition_bytes, sector=sector)
    if not v_store["valid"]:
        raise AssembleError("SHNGDATA store verification failed: " + "; ".join(v_store["errors"]))
    emit("seal", 1.0, "平板端系统盘封存与自检全部通过")

    return dict(
        ok=True,
        system_uuid=chosen_uuid,
        boot_a_path=str(boot_out),
        boot_a_sha256=hashlib.sha256(boot_image).hexdigest(),
        boot_a_bytes=len(boot_image),
        store=seal_info,
        store_verify=v_store,
        foxshuo_slim=ctx["foxshuo_slim"],
    )
