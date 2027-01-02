# SPDX-License-Identifier: BSD-2-Clause-Patent
"""On-tablet macOS Pad local boot_a rebuild (`foxshuo-pad-update assemble`).

Unlike Mode C inside the Linux installer.img, this runs directly on the installed macOS and does not mount apfs.ko or
touch the system disk:
  * verifies/unpacks the four prebuilt archives from --prebuilt-dir (pure Python + lz4 / macOS bsdtar);
  * verifies the ~32 MiB Apple boot components from --apple-dir (pinned by pins/apple.lock.toml);
  * preserves the tablet's Serial / MLB / ECID / Wi-Fi MAC (from --current-boot's ADT), the System volume UUID and the
    current ZHYB seed (Data seed + Project image, including the 13 stock firmware files and sm8750-sensors.pack);
  * reads the running macOS System/Preboot Mach-O inventory and trusts the new prebuilt userland (TrustCache rebuild);
  * links a new KernelCollection, regenerates the board ADT (new project identity) and signs a 96 MiB boot_a image.

CLI:
    foxshuo-pad-update assemble --prebuilt-dir <dir> --apple-dir <dir> \\
        --current-boot <backup_boot_a.img> --out <new_boot_a.img>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from . import apple_fetch, boot_pack as bp, boot_parts, firmware, pad_trust, tablet_assemble, tablet_identity as tid


class PadUpdateError(RuntimeError):
    pass


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(1 << 20):
            h.update(block)
    return h.hexdigest()


GUARD_END = 0x2C00000
_HEADER_PAGE = 0x1000
_HDR_SIZE_OFF = 8
_HDR_SIZE_LEN = 8


def stage0_guard_diff(new_image: bytes, current: bytes) -> bool:
    """True when the protected pre-macOS region differs from the current boot_a.

    Mirrors `boot_a_guard_diff` in drivers/soc/ufs/foxshuo-boot-flash.c: the Android kernel + stage0 + frames
    (0x1000..0x2c00000) and the boot header identity fields must match byte for byte, while the header's
    kernel_size/ramdisk_size pair (offsets 8..16) is excluded because kernel_size covers the macOS payload whose
    TrustCache / KernelCollection size changes on legitimate updates.
    """
    if new_image[:_HDR_SIZE_OFF] != current[:_HDR_SIZE_OFF]:
        return True
    tail = _HDR_SIZE_OFF + _HDR_SIZE_LEN
    if new_image[tail:_HEADER_PAGE] != current[tail:_HEADER_PAGE]:
        return True
    return new_image[_HEADER_PAGE:GUARD_END] != current[_HEADER_PAGE:GUARD_END]


def default_upstream() -> Path:
    here = Path(__file__).resolve()
    candidates = [here.parents[1] / "upstream", here.parents[3], Path.cwd()]
    for cand in candidates:
        if (cand / "tools/build-support/collection.py").is_file() and \
           (cand / "boot/adt/make-erhai-adt.py").is_file():
            return cand
    raise PadUpdateError("cannot locate the upstream tools tree (pass --upstream DIR)")


def _extract_current_boot(image: bytes) -> dict:
    if len(image) != bp.PARTITION_BYTES:
        raise PadUpdateError(f"current boot image is {len(image)} bytes, expected {bp.PARTITION_BYTES} (96 MiB)")
    avb = bp.avb_verify(image)
    if not avb["ok"]:
        raise PadUpdateError("current boot_a failed AVB verification: " + "; ".join(avb["problems"]))
    try:
        parsed = bp.parse_boot_a(image)
    except bp.BootPackError as exc:
        raise PadUpdateError(f"current boot_a is not a macOS boot image: {exc}") from exc
    if not parsed.get("stage0"):
        raise PadUpdateError("current boot_a has no stage0 metadata (not a dual-boot image)")
    zhyb_info = parsed.get("zhyb")
    if not zhyb_info:
        raise PadUpdateError("current boot_a has no ZHYB payload: " + str(parsed.get("zhyb_error", "unknown")))
    head = parsed["header"]
    payload = image[bp.PAGE + bp.MACOS_KERNEL_OFFSET: bp.PAGE + int(head["kernel_size"])]
    try:
        zhyb = bp.find_zhyb(payload)
    except bp.BootPackError as exc:
        raise PadUpdateError(f"current boot_a ZHYB parse failed: {exc}") from exc
    if not zhyb.adt:
        raise PadUpdateError("current boot_a ZHYB carries no ADT")
    identity = tid.extract_identity_from_adt(zhyb.adt)
    if identity is None:
        raise PadUpdateError("current boot_a ADT has no valid tablet identity (serial/MLB/ECID/Wi-Fi MAC)")
    try:
        system_uuid = bp.read_system_uuid(zhyb.adt)
    except bp.BootPackError as exc:
        raise PadUpdateError(f"current boot_a ADT has no System volume UUID: {exc}") from exc
    return dict(zhyb=zhyb, adt=zhyb.adt, identity=identity, system_uuid=system_uuid, parsed=parsed)


def _adt_base_version(adt: bytes) -> str | None:
    try:
        _root, chosen, _end = tid._walk_adt(adt)
    except tid.IdentityError:
        return None
    raw = chosen.get("system-firmware-version")
    if not raw:
        return None
    return raw.split(b"\0", 1)[0].decode("utf-8", "replace")


def running_system_uuid(root: str | Path = "/") -> str | None:
    """Read the mounted System volume's UUID via diskutil (macOS only); None when unavailable."""
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", str(root)],
                              capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = plistlib.loads(proc.stdout)
    except Exception:  # noqa: BLE001
        return None
    value = data.get("VolumeUUID") or data.get("DiskUUID")
    if not value:
        return None
    try:
        return bp.canonical_uuid(str(value))
    except bp.BootPackError:
        return None


def _stage_firmware(work: Path, firmware_dir: Path | None, macos_root: Path | None) -> Path | None:
    """Collect the 13 stock firmware files + sm8750-sensors.pack into WORK/firmware when available."""
    dest = work / "firmware"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    copied = 0
    if firmware_dir is not None:
        src = Path(firmware_dir)
        if not src.is_dir():
            raise PadUpdateError(f"firmware directory not found: {src}")
        shutil.copytree(src, dest, symlinks=False, dirs_exist_ok=True)
        copied = sum(1 for p in dest.rglob("*") if p.is_file())
    elif macos_root is not None:
        manifest = firmware.load_manifest()
        fw_root = Path(macos_root) / "Library/Firmware"
        for item in manifest["files"]:
            src = fw_root / item["path"]
            if src.is_file():
                dst = dest / item["path"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied += 1
        pack = Path(macos_root) / "opt/erhai/share/sm8750-sensors.pack"
        if pack.is_file():
            shutil.copy2(pack, dest / "sm8750-sensors.pack")
            copied += 1
    return dest if copied else None


def _prepare_workspace(upstream_src: Path, firmware_dir: Path | None, prebuilt_dirs: dict[str, Path],
                       work_dir: Path, *, kernelcache_im4p: Path) -> tuple[Path, Path]:
    """Create env/repo + build/ for collection.py, boot-build-kc.py and make-erhai-adt.py."""
    upstream_src = Path(upstream_src).resolve()
    work_dir = Path(work_dir).resolve()
    env_root = work_dir / "env"
    repo_dir = env_root / "repo"
    build_dir = work_dir / "build"
    shutil.rmtree(env_root, ignore_errors=True)
    shutil.rmtree(build_dir, ignore_errors=True)
    shutil.copytree(upstream_src, repo_dir, symlinks=False, dirs_exist_ok=True)

    fw_parent = repo_dir / "firmware/vendor"
    if (repo_dir / "firmware").is_symlink():
        (repo_dir / "firmware").unlink()
    fw_dest = fw_parent / "zhiyu"
    fw_dest.mkdir(parents=True, exist_ok=True)
    if firmware_dir and Path(firmware_dir).is_dir():
        shutil.copytree(firmware_dir, fw_dest, symlinks=False, dirs_exist_ok=True)

    (build_dir / "builder/out/k27").mkdir(parents=True, exist_ok=True)
    shutil.copy2(prebuilt_dirs["kernel"] / "kernel.macho", build_dir / "builder/out/k27/kernel.macho")
    shutil.copytree(prebuilt_dirs["kexts"] / "native-kexts", build_dir / "native-kexts", symlinks=True)
    if (prebuilt_dirs["kexts"] / "persistent-kexts").is_dir():
        shutil.copytree(prebuilt_dirs["kexts"] / "persistent-kexts", build_dir / "persistent-kexts", symlinks=True)
    else:
        (build_dir / "persistent-kexts").mkdir(parents=True, exist_ok=True)

    userland_dir = prebuilt_dirs["userland"]
    for sub in ("graphics", "utilities", "wifi", "rotate", "krunkit"):
        src_sub = userland_dir / sub
        if src_sub.is_dir():
            shutil.copytree(src_sub, build_dir / sub, symlinks=True)

    k_pin = tomllib.loads((repo_dir / "pins/kernel-build.lock.toml").read_text(encoding="utf-8"))
    kc_sha = k_pin["desktop_collection"]["sha256"]
    tablet_assemble.decompress_kernelcache(
        Path(kernelcache_im4p), build_dir / "driver-inputs/desktop_collection.bin", expected_sha256=kc_sha,
    )
    return repo_dir, build_dir


def _run_with_lz4_env(env_extra: dict[str, str] | None = None):
    """Return an os.environ copy with the chosen lz4 directory first on PATH."""
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return env


def build_trust(prebuilt_dirs: dict[str, Path], apple_dir: Path, macos_root: Path | None,
                old_trust: bytes, *, scan_system: bool = True,
                build: str = apple_fetch.DEFAULT_BUILD,
                progress=None) -> tuple[bytes, dict]:
    """Rebuild the TrustCache blob: Apple base + preserved current trust + new userland + live macOS inventory."""
    emit = progress or (lambda *_a, **_k: None)
    _source, members = apple_fetch.load_apple_members(build, components=apple_fetch.BOOT_COMPONENTS)
    base_apple = pad_trust.apple_bundle(Path(apple_dir), members)
    entries: set[tuple[bytes, int]] = set()
    emit("trust", 0.0, "收集新用户态组件 CDHash")
    entries |= pad_trust.entries_for_tree(prebuilt_dirs["userland"])
    scanned = 0
    if scan_system and macos_root is not None and Path(macos_root).is_dir():
        emit("trust", 0.3, "扫描本机 macOS 系统卷动态库清单")
        try:
            system = pad_trust.system_entries(Path(macos_root))
            scanned = len(system)
            entries |= system
        except Exception as exc:  # noqa: BLE001 — base trust from the current boot still covers the running OS
            emit("trust", 0.5, f"本机系统扫描跳过: {exc}")
    base = pad_trust.merge_bundles(base_apple, old_trust)
    final = pad_trust.make_trust(entries, base)
    return final, {"new_entries": len(entries), "system_entries": scanned, "bytes": len(final)}


def _link_kernel_collection(repo_dir: Path, build_dir: Path, out_lz4: Path, out_raw_size: Path,
                            *, lz4_bin: str, env_extra: dict[str, str], progress=None) -> None:
    emit = progress or (lambda *_a, **_k: None)
    emit("kc", 0.0, "链接 KernelCollection")
    old_path = os.environ.get("PATH", "")
    lz4_path = Path(lz4_bin)
    if lz4_path.is_file():
        os.environ["PATH"] = str(lz4_path.parent) + os.pathsep + old_path
    try:
        tablet_assemble.link_kernel_collection(repo_dir, build_dir, out_lz4, out_raw_size, env_extra=env_extra)
    finally:
        os.environ["PATH"] = old_path


def assemble_on_pad(*, prebuilt_dir: Path, apple_dir: Path, current_boot: Path, out: Path,
                    work_dir: Path | None = None, keep_work: bool = False,
                    build: str = apple_fetch.DEFAULT_BUILD, debug: bool = False,
                    system_uuid: str | None = None, upstream_src: Path | None = None,
                    lz4_bin: str | None = None, macos_root: Path | None = None,
                    scan_system: bool | None = None, firmware_dir: Path | None = None,
                    progress=None) -> dict:
    """Rebuild the 96 MiB boot_a image on the running Pad (no apfs.ko, no system-disk writes)."""
    emit = progress or (lambda *_a, **_k: None)
    prebuilt_dir = Path(prebuilt_dir)
    apple_dir = Path(apple_dir)
    current_boot = Path(current_boot)
    out = Path(out)
    if not current_boot.is_file():
        raise PadUpdateError(f"current boot image not found: {current_boot}")
    current = current_boot.read_bytes()
    old = _extract_current_boot(current)
    old_zhyb = old["zhyb"]
    identity = old["identity"]
    old_uuid = old["system_uuid"]

    if system_uuid:
        chosen_uuid = bp.canonical_uuid(system_uuid)
    else:
        live_uuid = running_system_uuid("/") if macos_root in (None, Path("/")) or str(macos_root) == "/" else None
        chosen_uuid = live_uuid or old_uuid
    if chosen_uuid != old_uuid:
        emit("identity", 0.0, f"注意: System UUID {chosen_uuid} 与当前 boot_a ADT {old_uuid} 不一致，按实际系统卷写入")

    if lz4_bin is None:
        lz4_bin = os.environ.get("LZ4") or shutil.which("lz4")
    if not lz4_bin or not Path(lz4_bin).is_file():
        raise PadUpdateError("lz4 CLI not found (bundled tools/lz4 or --lz4 PATH required)")
    if upstream_src is None:
        upstream_src = default_upstream()
    upstream_src = Path(upstream_src)
    if not (upstream_src / "tools/build-support/collection.py").is_file():
        raise PadUpdateError(f"invalid upstream tools tree: {upstream_src}")

    if macos_root is None and sys.platform == "darwin":
        macos_root = Path("/")
    if scan_system is None:
        scan_system = macos_root is not None

    owned_work = work_dir is None
    work = Path(tempfile.mkdtemp(prefix="foxshuo_pad_update_")) if owned_work else Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    try:
        emit("verify", 0.05, "校验并解包预编译系统组件")
        manifest, prebuilt_dirs = tablet_assemble.verify_and_unpack_prebuilts(
            prebuilt_dir, work / "prebuilt", expected_sums_file=None, allow_unpinned=True,
        )

        emit("decrypt", 0.15, "校验 Apple 启动组件（TrustCache / KernelCache）")
        apple_files = tablet_assemble.prepare_apple_inputs(
            apple_dir, build=build, unlink_encrypted=False, components=apple_fetch.BOOT_COMPONENTS,
        )
        for comp in ("StaticTrustCache", "Cryptex1,SystemTrustCache", "Cryptex1,AppTrustCache", "KernelCache"):
            if comp not in apple_files:
                raise PadUpdateError(f"apple-dir is missing the {comp} boot component")

        staged_fw = _stage_firmware(work, firmware_dir, macos_root if not firmware_dir else None)
        revision_short = (str(manifest.get("commit") or "unknown"))[:12]
        epoch = str(manifest.get("source_date_epoch") or 1794009600)
        env_extra = {"PROJECT_REVISION": revision_short, "SOURCE_DATE_EPOCH": epoch}

        emit("prepare", 0.25, "准备内核链接工作区")
        repo_dir, build_dir = _prepare_workspace(
            upstream_src, staged_fw, prebuilt_dirs, work / "up",
            kernelcache_im4p=apple_files["KernelCache"],
        )

        emit("trust", 0.35, "重算 TrustCache")
        final_trust, trust_info = build_trust(
            prebuilt_dirs, apple_dir, macos_root, old_zhyb.trust if old_zhyb.trust else b"",
            scan_system=scan_system, build=build, progress=emit,
        )

        parts_dir = work / "parts"
        shutil.rmtree(parts_dir, ignore_errors=True)
        for sub in ("boot", "kernel"):
            (parts_dir / sub).mkdir(parents=True, exist_ok=True)
        _link_kernel_collection(repo_dir, build_dir, parts_dir / boot_parts.KC_LZ4,
                                parts_dir / boot_parts.KC_RAW_SIZE, lz4_bin=str(lz4_bin),
                                env_extra=env_extra, progress=emit)

        emit("adt", 0.7, "生成 ADT（保留原机 Serial/MLB/ECID/Wi-Fi MAC）")
        tablet_assemble.build_board_adt(
            repo_dir, prebuilt_dirs["boot"] / "zhiyu.hw.dtb", chosen_uuid, parts_dir / boot_parts.ADT,
            debug=debug, env_extra=env_extra, identity=identity,
        )
        for rel in (boot_parts.STAGE0, boot_parts.FRAME_MACOS, boot_parts.FRAME_ANDROID, boot_parts.SHIM):
            shutil.copy2(prebuilt_dirs["boot"] / Path(rel).name, parts_dir / rel)
        key_src = prebuilt_dirs["boot"] / "avb_testkey_rsa4096.pem"
        if key_src.is_file():
            shutil.copy2(key_src, parts_dir / boot_parts.KEY)
        # Preserve the current Data seed + Project image (firmware files, sm8750-sensors.pack, project apps).
        (parts_dir / boot_parts.SEED).write_bytes(old_zhyb.seed)
        (parts_dir / boot_parts.TRUST).write_bytes(final_trust)

        emit("assemble", 0.85, "合成 AVB 签名 boot_a")
        loaded_parts = boot_parts.load_parts(parts_dir)
        key_pem = loaded_parts.get(boot_parts.KEY) or boot_parts.DEFAULT_KEY_PATH.read_text(encoding="utf-8")
        payload = boot_parts.build_payload(loaded_parts, debug=debug, lz4_bin=str(lz4_bin))
        new_image = boot_parts.assemble_boot_a(
            loaded_parts, current, debug=debug, system_uuid=chosen_uuid, key_pem=key_pem, payload=payload,
        )
        verify = boot_parts.verify_boot_a(new_image, key_pem=key_pem, debug=debug, system_uuid=chosen_uuid)
        if not verify["ok"]:
            raise PadUpdateError("assembled boot_a self-check failed: " + "; ".join(verify["problems"]))
        new_zhyb = bp.find_zhyb(new_image[bp.PAGE + bp.MACOS_KERNEL_OFFSET: bp.PAGE + int(verify["parsed"]["header"]["kernel_size"])])
        new_identity = tid.extract_identity_from_adt(new_zhyb.adt)
        if new_identity != identity:
            raise PadUpdateError("rebuilt boot_a did not preserve the tablet identity")
        new_sha = _sha256_bytes(new_image)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_bytes(new_image)
        os.replace(tmp, out)
        if out.stat().st_size != bp.PARTITION_BYTES or _sha256_file(out) != new_sha:
            raise PadUpdateError(f"written image verification failed: {out}")

        base_version = _adt_base_version(new_zhyb.adt)
        guard_unchanged = not stage0_guard_diff(new_image, current)
        return {
            "ok": True,
            "out": str(out),
            "bytes": len(new_image),
            "sha256": new_sha,
            "system_uuid": chosen_uuid,
            "base_version": base_version,
            "identity": {
                "serial": identity.serial,
                "mlb": identity.mlb,
                "ecid": identity.ecid_hex,
                "wifi_mac": identity.wifi_mac_hex,
            },
            "preserved": {
                "seed_bytes": len(old_zhyb.seed),
                "trust_bytes": len(final_trust),
                "system_uuid_source": "live" if (not system_uuid and chosen_uuid != old_uuid) else "current-boot",
            },
            "trust": trust_info,
            "upstream_version": revision_short,
            "stage0_guard": {"unchanged": guard_unchanged, "allow_stage0_update_required": not guard_unchanged},
        }
    finally:
        if owned_work and not keep_work:
            shutil.rmtree(work, ignore_errors=True)
        elif keep_work:
            emit("work", 1.0, f"工作目录保留在 {work}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="foxshuo-pad-update", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    ap = sub.add_parser("assemble", help="rebuild a 96 MiB boot_a on the Pad from prebuilt + Apple boot components")
    ap.add_argument("--prebuilt-dir", type=Path, required=True,
                    help="directory with zhiyu-prebuilt-{boot,kernel,kexts,userland}.tar.zst, manifest and SUMS")
    ap.add_argument("--apple-dir", type=Path, required=True,
                    help="directory with the 4 pinned Apple boot components (KernelCache + 3 TrustCache files)")
    ap.add_argument("--current-boot", type=Path, required=True, help="backup of the online boot_a (96 MiB)")
    ap.add_argument("--out", type=Path, required=True, help="new boot_a image to write")
    ap.add_argument("--work-dir", type=Path, help="scratch directory (default: temporary under /tmp)")
    ap.add_argument("--keep-work", action="store_true", help="keep the scratch workspace")
    ap.add_argument("--build", default=apple_fetch.DEFAULT_BUILD, help="macOS build of the Apple components (26C91)")
    ap.add_argument("--debug", action="store_true", help="assemble with the debug boot-args policy")
    ap.add_argument("--system-uuid", help="override the System volume UUID (default: running macOS / current boot)")
    ap.add_argument("--upstream", type=Path, help="upstream tools tree (default: bundled upstream/)")
    ap.add_argument("--lz4", help="lz4 CLI path (default: bundled tools/lz4 or PATH)")
    ap.add_argument("--macos-root", type=Path, help="mounted macOS root to inspect (default: / on macOS)")
    ap.add_argument("--no-system-scan", action="store_true", help="skip scanning the live System/Preboot volumes")
    ap.add_argument("--firmware-dir", type=Path, help="directory holding the 13 firmware files + sm8750-sensors.pack")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "assemble":
            result = assemble_on_pad(
                prebuilt_dir=args.prebuilt_dir, apple_dir=args.apple_dir,
                current_boot=args.current_boot, out=args.out,
                work_dir=args.work_dir, keep_work=args.keep_work, build=args.build,
                debug=args.debug, system_uuid=args.system_uuid, upstream_src=args.upstream,
                lz4_bin=args.lz4, macos_root=args.macos_root,
                scan_system=False if args.no_system_scan else None,
                firmware_dir=args.firmware_dir,
            )
            if args.json:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            else:
                print(f"out: {result['out']}")
                print(f"bytes: {result['bytes']}")
                print(f"sha256: {result['sha256']}")
                print(f"system_uuid: {result['system_uuid']}")
                print(f"base_version: {result['base_version']}")
                print(f"stage0_unchanged: {str(result['stage0_guard']['unchanged']).lower()}")
                print(f"trust_bytes: {result['preserved']['trust_bytes']}")
            return 0
    except (PadUpdateError, tablet_assemble.AssembleError, bp.BootPackError,
            tid.IdentityError, os.error) as exc:
        print(f"foxshuo-pad-update: error: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
