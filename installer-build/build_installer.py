#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build the TB378FC RAM installer image: installer.img (Android boot v2, AVB signed, <= 96 MiB).

Android boot header v2 (NOT v4): on Android 15 / TB378FC the Qualcomm ABL treats a boot v4 image as
a GKI boot image and forces loading the on-disk vendor_boot_a + init_boot_a, ignoring the ramdisk
inside installer.img (the tablet just boots stock Android).  A self-contained in-RAM installer
must use boot header v2 with kernel + ramdisk + an independent DTB section (same as upstream
tools/boot-hook.py write_v2_boot); the DTB comes from --dtb FILE or is extracted from a stock
vendor_boot image with --vendor-boot FILE (pure Python, nothing stock is stored in Git).

What goes into the ramdisk (staged from an Ubuntu arm64 sysroot, no host tools needed):
    /bin/busybox (+ applets)            shell + coreutils
    /usr/bin/python3.12 + stdlib        runs foxshuo (pure stdlib)
    /usr/sbin/{e2fsck,resize2fs,debugfs}  ext4 offline resize / firmware extraction
    /usr/sbin/resize.f2fs               f2fs offline resize
    /opt/foxshuo/src/foxshuo            this project's agent (agent-serve, device-probe, fsresize, ...)
    /opt/foxshuo/prebuilt.sha256        PREBUILT-SHA256SUMS of the release (verified by the agent/host)
    /init                               mounts, starts CDC-ACM gadget (/dev/ttyGS0), probes devices, execs agent

Kernel / DTB injection contract (nothing is bundled in Git):
    --kernel FILE       | env TB378FC_KERNEL   arm64 Linux Image (plain or gzip)
    --stock-boot-a FILE                        take the kernel out of a stock boot v4 image (hybrid route)
    --dtb FILE          | env TB378FC_DTB      arm64 DTB placed in the boot v2 DTB section
    --vendor-boot FILE  | env TB378FC_VENDOR_BOOT
                                               stock vendor_boot image; its SunP Linux DTB is extracted
                                               automatically and its qcom,msm-id normalized to the four
                                               TB378FC SoC pairs (see boot_v2.extract_dtb_from_vendor_boot)
    --dtb-mode embed|none                      embed (default) puts the DTB in the v2 dtb section;
                                               none records it only (experiment; ABL will not boot it)
    --extract-dtb-from-vendor-boot FILE --dtb-out FILE
                                               standalone helper: extract + normalize the DTB and exit
A missing kernel or DTB aborts with an explicit message naming every route and environment variable.

Verification built in: the boot v2 header (id SHA-1 over sections, header_version=2, header_size=1660,
clean kernel without appended DTB), independent dtb section, gzip ramdisk, embedded
PREBUILT-SHA256SUMS and the AVB footer are produced/checked in pure Python (foxshuo.boot_pack), and
the finished image is re-verified (hash, RSA signature, sections, embedded SUMS, hard 96 MiB limit)
before the command exits 0.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "src" / "installer"))
sys.path.insert(0, str(HERE))

import boot_v2  # noqa: E402
import boot_v4  # noqa: E402
from foxshuo import boot_pack  # noqa: E402
from foxshuo import __version__ as FOXSHUO_VERSION  # noqa: E402

HARD_LIMIT = 96 * 1024 * 1024          # boot_a partition size on TB378FC (100,663,296 B)
DEFAULT_BOOT_BYTES = HARD_LIMIT
AVB_RESERVE = 64 * 1024
# Stock .278 GKI kernel notes (checked against its embedded IKCONFIG):
#   * CONFIG_BLK_DEV_INITRD=y + CONFIG_RD_GZIP=y: rdinit=/init runs our /init from the gzip initramfs.
#   * CONFIG_VT=n / CONFIG_FB=n: there is no tty0 console; the GKI built-in cmdline already carries
#     console=ttynull, so we keep it plus console=tty0 for non-GKI kernels.
#   * CONFIG_DEVTMPFS=n: /init must create device nodes itself (tmpfs + mknod) - see installer-build/init.
#   * CONFIG_USB_CONFIGFS=y + CONFIG_USB_CONFIGFS_ACM=y + CONFIG_USB_F_ACM=y + CONFIG_USB_LIBCOMPOSITE=y:
#     the configfs CDC-ACM gadget is built into the kernel; the UDC itself comes from the SoC USB driver.
#   * Android boot v2 cmdline field is 512 bytes (max 511); this string is ~110 bytes.
DEFAULT_CMDLINE = ("rdinit=/init foxshuo.installer=1 console=ttynull console=tty0 loglevel=7 "
                   "panic=10 softlockup_panic=1 cpuidle.off=1")
# Mainline Linux 7.4 kernel (CONFIG_DEVTMPFS=y, CONFIG_VT=y, CONFIG_FB=y, USB/UFS/FB built-in):
# uses clean tty0 framebuffer console without ttynull / cpuidle.off=1.
MAINLINE_CMDLINE = ("rdinit=/init foxshuo.installer=1 console=tty0 loglevel=7 "
                    "panic=15 mem_sleep_default=s2idle")

APPLETS = ("sh mount umount mkdir ln cat sed head tail tr awk sleep sync stty watchdog blockdev dd "
           "base64 gzip gunzip sha256sum stat cp mv rm printf reboot poweroff insmod rmmod lsmod "
           "modprobe readlink ls ip udhcpc date chown du env grep cut wc kill ps pidof dmesg chmod "
           "touch mktemp timeout hexdump find sort uniq df free seq losetup blkid mountpoint mknod "
           "switch_root").split()

# name -> candidate paths inside the sysroot (relative)
TOOLS = (
    ("busybox", ("usr/bin/busybox", "bin/busybox")),
    ("python3.12", ("usr/bin/python3.12", "usr/bin/python3")),
    ("e2fsck", ("usr/sbin/e2fsck", "sbin/e2fsck")),
    ("resize2fs", ("usr/sbin/resize2fs", "sbin/resize2fs")),
    ("debugfs", ("usr/sbin/debugfs", "sbin/debugfs")),
    ("resize.f2fs", ("usr/sbin/resize.f2fs", "sbin/resize.f2fs", "usr/bin/resize.f2fs")),
)
# Extra userland utilities staged when present in the sysroot (used by in-place Mode A/B assembly).
OPTIONAL_TOOLS = (
    ("mke2fs", ("usr/sbin/mke2fs", "sbin/mke2fs"), "usr/sbin/mke2fs"),
    ("tune2fs", ("usr/sbin/tune2fs", "sbin/tune2fs"), "usr/sbin/tune2fs"),
    ("dumpe2fs", ("usr/sbin/dumpe2fs", "sbin/dumpe2fs"), "usr/sbin/dumpe2fs"),
    ("dump.f2fs", ("usr/sbin/dump.f2fs", "sbin/dump.f2fs", "usr/bin/dump.f2fs"), "usr/sbin/dump.f2fs"),
    ("fsck.f2fs", ("usr/sbin/fsck.f2fs", "sbin/fsck.f2fs"), "usr/sbin/fsck.f2fs"),
    ("losetup", ("usr/sbin/losetup", "sbin/losetup"), "usr/sbin/losetup"),
    ("blkid", ("usr/sbin/blkid", "sbin/blkid"), "usr/sbin/blkid"),
    ("wipefs", ("usr/sbin/wipefs", "sbin/wipefs"), "usr/sbin/wipefs"),
    ("blockdev", ("usr/sbin/blockdev", "sbin/blockdev"), "usr/sbin/blockdev"),
    ("zstd", ("usr/bin/zstd", "bin/zstd"), "usr/bin/zstd"),
    ("lz4", ("usr/bin/lz4", "bin/lz4"), "usr/bin/lz4"),
    ("tar", ("usr/bin/tar", "bin/tar"), "usr/bin/tar"),
    ("unshare", ("usr/bin/unshare", "bin/unshare"), "usr/bin/unshare"),
    ("mount", ("usr/bin/mount", "bin/mount"), "usr/bin/mount"),
    ("umount", ("usr/bin/umount", "bin/umount"), "usr/bin/umount"),
)
TOOL_PACKAGES = {"busybox": "busybox-static", "python3.12": "python3.12-minimal",
                 "e2fsck": "e2fsprogs", "resize2fs": "e2fsprogs", "debugfs": "e2fsprogs",
                 "resize.f2fs": "f2fs-tools"}

# Python stdlib parts the installer never imports (mirrors upstream installer-build).
STDLIB_DROP = ("test", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "pydoc_data",
               "unittest", "venv", "distutils", "config-3.12-aarch64-linux-gnu")


class BuildError(RuntimeError):
    """Invalid input or an image that cannot be built / verified."""


# ---------------------------------------------------------------------------------------------
# kernel / dtb resolution
# ---------------------------------------------------------------------------------------------

def resolve_kernel(kernel_arg: str | None, stock_boot_a: str | None = None, *,
                   environ: dict | None = None) -> tuple[bytes, str]:
    """Return (arm64 Image bytes, origin description). Raises BuildError when unavailable."""
    env = os.environ if environ is None else environ
    origin = None
    blob = None
    if kernel_arg:
        path = Path(kernel_arg)
        if not path.is_file():
            raise BuildError(f"--kernel file not found: {path}")
        blob, origin = path.read_bytes(), f"--kernel {path.name}"
    elif env.get("TB378FC_KERNEL"):
        path = Path(env["TB378FC_KERNEL"])
        if not path.is_file():
            raise BuildError(f"TB378FC_KERNEL points to a missing file: {path}")
        blob, origin = path.read_bytes(), f"TB378FC_KERNEL {path.name}"
    elif stock_boot_a:
        path = Path(stock_boot_a)
        if not path.is_file():
            raise BuildError(f"--stock-boot-a file not found: {path}")
        parsed = boot_v4.parse_boot_v4(path.read_bytes())
        blob = parsed["kernel"]
        origin = f"--stock-boot-a {path.name} (stock boot v4 kernel, {len(blob)} B)"
        if parsed["ramdisk_size"]:
            origin += f"; stock ramdisk ({parsed['ramdisk_size']} B) ignored, our initramfs is used"
    if blob is None:
        raise BuildError(
            "no kernel image given.\n"
            "  For the TB378FC installer you must supply the arm64 Linux kernel (not bundled in Git):\n"
            "    --kernel <Image>            (or env TB378FC_KERNEL=/path/to/Image; plain or gzip)\n"
            "    --stock-boot-a <boot_a.img> (hybrid route: reuse the kernel inside the stock .278 boot image)\n"
            "  and the matching DTB with --dtb <zhiyu.dtb> (env TB378FC_DTB) or extracted from a stock\n"
            "  vendor_boot image with --vendor-boot <vendor_boot.img> (env TB378FC_VENDOR_BOOT).\n"
            "  To produce the standalone DTB file first:\n"
            "    python3 installer-build/build_installer.py --extract-dtb-from-vendor-boot vendor_boot.img --dtb-out tb378fc.dtb")
    if blob[:2] == b"\x1f\x8b":
        try:
            blob = gzip.decompress(blob)
        except OSError as exc:
            raise BuildError(f"kernel from {origin} is gzip but cannot be decompressed: {exc}") from None
        origin += " [gunzipped]"
    if not boot_v4.is_arm64_image(blob):
        raise BuildError(
            f"kernel from {origin} is not an arm64 Linux Image "
            f"(missing 'ARM\\x64' magic at offset 0x{boot_v4.ARM64_MAGIC_OFFSET:x}; got {blob[:16].hex()}).\n"
            "  A full boot image (ANDROID! magic) is not a kernel: pass it with --stock-boot-a instead.")
    return blob, origin


def extract_dtb_from_vendor_boot_file(vendor_boot: str | Path, *, socs=boot_v2.TB378FC_SOCS
                                      ) -> tuple[bytes, dict]:
    """Read a stock vendor_boot image and return (normalized TB378FC DTB bytes, metadata)."""
    path = Path(vendor_boot)
    if not path.is_file():
        raise BuildError(f"--vendor-boot file not found: {path}")
    try:
        return boot_v2.extract_dtb_from_vendor_boot(path.read_bytes(), socs=socs)
    except boot_v2.BootV2Error as exc:
        raise BuildError(f"cannot extract TB378FC DTB from {path.name}: {exc}") from None


def resolve_dtb(dtb_arg: str | None, *, vendor_boot_arg: str | None = None,
                allow_no_dtb: bool = False, environ: dict | None = None) -> tuple[bytes | None, str]:
    """Return (arm64 DTB bytes | None, origin description).

    Precedence: --dtb / TB378FC_DTB  >  --vendor-boot / TB378FC_VENDOR_BOOT (extract + normalize
    the SunP DTB from a stock vendor_boot image)  >  --allow-no-dtb (experiment only).
    """
    env = os.environ if environ is None else environ
    blob, origin = None, "none"
    if dtb_arg:
        path = Path(dtb_arg)
        if not path.is_file():
            raise BuildError(f"--dtb file not found: {path}")
        blob, origin = path.read_bytes(), f"--dtb {path.name}"
    elif env.get("TB378FC_DTB"):
        path = Path(env["TB378FC_DTB"])
        if not path.is_file():
            raise BuildError(f"TB378FC_DTB points to a missing file: {path}")
        blob, origin = path.read_bytes(), f"TB378FC_DTB {path.name}"
    if blob is not None and blob[:8] == boot_v2.VENDOR_BOOT_MAGIC:
        raise BuildError(
            f"{origin} is a vendor_boot image (VNDRBOOT), not a standalone DTB: pass it with "
            "--vendor-boot <vendor_boot.img> (or env TB378FC_VENDOR_BOOT) to extract the TB378FC DTB")
    if blob is None:
        vb_arg = vendor_boot_arg or env.get("TB378FC_VENDOR_BOOT")
        if vb_arg:
            path = Path(vb_arg)
            label = "--vendor-boot" if vendor_boot_arg else "TB378FC_VENDOR_BOOT"
            blob, info = extract_dtb_from_vendor_boot_file(path)
            origin = (f"{label} {path.name} (stock SunP DTB #{info['selected_index']} "
                      f"{info['selected_model']!r}, {info['dtb_count']} dtb(s); "
                      f"qcom,msm-id normalized to {len(info['normalized_msm_id'])} TB378FC SoC pairs)")
    if blob is None:
        if allow_no_dtb:
            return None, "none (--allow-no-dtb)"
        raise BuildError(
            "no DTB given: pass --dtb <tb378fc.dtb> / TB378FC_DTB=/path/to/tb378fc.dtb, or\n"
            "  --vendor-boot <vendor_boot.img> / TB378FC_VENDOR_BOOT=/path/to/vendor_boot.img to extract\n"
            "  the stock TB378FC Linux DTB automatically (it is never stored in Git). For an experiment\n"
            "  without a DTB, add --allow-no-dtb.\n"
            "  Standalone extraction: python3 installer-build/build_installer.py \\\n"
            "    --extract-dtb-from-vendor-boot vendor_boot.img --dtb-out tb378fc.dtb")
    if blob[:4] != b"\xd0\x0d\xfe\xed":
        raise BuildError(f"DTB from {origin} does not start with the FDT magic d00dfeed")
    return blob, origin


# ---------------------------------------------------------------------------------------------
# rootfs staging + initramfs
# ---------------------------------------------------------------------------------------------

def _locate_tools(sysroot: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    missing: list[str] = []
    for name, candidates in TOOLS:
        hit = next((sysroot / c for c in candidates if (sysroot / c).is_file()), None)
        if hit is None:
            missing.append(f"{name} ({' | '.join(candidates)})")
        else:
            found[name] = hit
    if missing:
        pkgs = sorted({TOOL_PACKAGES[name] for name, cands in TOOLS
                       if not any((sysroot / c).is_file() for c in cands)})
        raise BuildError("sysroot is missing required installer tools: " + ", ".join(missing)
                         + "\n  Install these Ubuntu arm64 packages into the sysroot first: "
                         + " ".join(pkgs)
                         + "\n  e.g. apt-get download <pkg>:arm64 && dpkg -x <deb> <sysroot>")
    return found


def _copy_file(src: Path, dst: Path, mode: int | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)                      # follows symlinks: the ramdisk gets real bytes
    if mode is None:
        mode = 0o755 if (src.stat().st_mode & 0o111) else 0o644
    dst.chmod(mode)


def _symlink(target: str, link: Path) -> None:
    if link.is_symlink() or link.exists():
        link.unlink()
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)


def _stage_upstream(upstream_dir: Path, dst: Path) -> int:
    """Copy minimal pure-Python/config upstream runtime files into /opt/foxshuo/upstream."""
    copied = 0

    def put_file(src: Path, rel: str) -> None:
        nonlocal copied
        mode = 0o755 if (src.stat().st_mode & 0o111) else 0o644
        _copy_file(src, dst / rel, mode)
        copied += 1

    for name in ("VERSION", "LICENSE", "NOTICE"):
        p = upstream_dir / name
        if p.is_file():
            put_file(p, name)
    for rel_dir in ("LICENSES", "pins", "boards/zhiyu", "boot/adt", "image", "tools/build-support"):
        src_dir = upstream_dir / rel_dir
        if not src_dir.is_dir():
            continue
        for p in sorted(src_dir.rglob("*")):
            if not p.is_file() or "__pycache__" in p.parts or p.suffix == ".pyc" or p.name == ".DS_Store":
                continue
            put_file(p, p.relative_to(upstream_dir).as_posix())
    for rel_file in ("tools/board.py", "tools/project_identity.py", "tools/boot-build-kc.py",
                     "tools/boot-build-diagnostics.py", "tools/boot-hook.py",
                     "kernel/config/desktop-kc-keep.txt",
                     "userland/firmware-loader/org.unixnu.adreno-firmware.plist",
                     "userland/camera/trust.py",
                     "drivers/board/zhiyu/gpu/StockFirmware.h",
                     "drivers/soc/usb/host/tooling/k27/xhci-abi.py"):
        p = upstream_dir / rel_file
        if p.is_file():
            put_file(p, rel_file)
    drivers_dir = upstream_dir / "drivers"
    if drivers_dir.is_dir():
        for pat in ("*.json", "ORIGIN.toml"):
            for p in sorted(drivers_dir.rglob(pat)):
                if p.is_file():
                    put_file(p, p.relative_to(upstream_dir).as_posix())
    return copied


def stage_rootfs(sysroot: Path, root: Path, *, foxshuo_src: Path, init_file: Path,
                 prebuilt_sums: Path | None = None, modules_dir: Path | None = None,
                 tablet_tools_dir: Path | None = None, apfs_ko: Path | None = None,
                 upstream_dir: Path | None = None, release: dict | None = None) -> dict:
    """Populate ROOT with everything the installer initramfs needs; returns a manifest dict."""
    if not sysroot.is_dir():
        raise BuildError(f"sysroot directory not found: {sysroot}")
    if not (foxshuo_src / "foxshuo" / "__init__.py").is_file():
        raise BuildError(f"foxshuo package not found under {foxshuo_src} (expected foxshuo/__init__.py)")
    if not init_file.is_file():
        raise BuildError(f"init script not found: {init_file}")
    tools = _locate_tools(sysroot)

    for d in ("bin", "sbin", "lib/aarch64-linux-gnu", "lib/modules", "proc", "sys", "dev", "run", "tmp",
              "etc", "mnt", "usr/bin", "usr/sbin", "usr/lib", "usr/lib/aarch64-linux-gnu",
              "opt/foxshuo/src"):
        (root / d).mkdir(parents=True, exist_ok=True)
    # busybox + applet links
    _copy_file(tools["busybox"], root / "bin/busybox", 0o755)
    for applet in APPLETS:
        link = root / "bin" / applet
        if not link.exists() and not link.is_symlink():
            link.symlink_to("busybox")

    # python3.12 + stdlib
    _copy_file(tools["python3.12"], root / "usr/bin/python3.12", 0o755)
    _symlink("python3.12", root / "usr/bin/python3")
    _symlink("../usr/bin/python3.12", root / "bin/python3")
    stdlib = sysroot / "usr/lib/python3.12"
    if not stdlib.is_dir():
        raise BuildError(f"sysroot is missing usr/lib/python3.12 (python3.12-minimal stdlib)")
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", *STDLIB_DROP)
    shutil.copytree(stdlib, root / "usr/lib/python3.12", symlinks=False, ignore=ignore, dirs_exist_ok=True)
    dist_packages = sysroot / "usr/lib/python3/dist-packages"
    if dist_packages.is_dir():
        shutil.copytree(dist_packages, root / "usr/lib/python3/dist-packages", symlinks=False,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"), dirs_exist_ok=True)

    # e2fsprogs + resize.f2fs
    for name in ("e2fsck", "resize2fs", "debugfs", "resize.f2fs"):
        _copy_file(tools[name], root / "usr/sbin" / name, 0o755)
        _symlink(f"../usr/sbin/{name}", root / "bin" / name)

    # Optional in-place Mode A/B tools from full Ubuntu arm64 sysroot
    staged_extra_tools: list[str] = []
    for name, candidates, dest_rel in OPTIONAL_TOOLS:
        hit = next((sysroot / c for c in candidates if (sysroot / c).is_file()), None)
        if hit is not None:
            _copy_file(hit, root / dest_rel, 0o755)
            _symlink(f"../{dest_rel}", root / "bin" / name)
            staged_extra_tools.append(name)
    if "mke2fs" in staged_extra_tools:
        _symlink("mke2fs", root / "usr/sbin/mkfs.ext4")
        _symlink("../usr/sbin/mke2fs", root / "bin/mkfs.ext4")
    if "zstd" in staged_extra_tools:
        _symlink("zstd", root / "usr/bin/unzstd")
        _symlink("../usr/bin/zstd", root / "bin/unzstd")

    # Tablet APFS assembly helpers (/opt/foxshuo/bin/{mkapfs,apfsck,macho-inventory})
    tablet_bins: list[str] = []
    if tablet_tools_dir:
        tdir = Path(tablet_tools_dir)
        if not tdir.is_dir():
            raise BuildError(f"--tablet-tools directory not found: {tablet_tools_dir}")
        (root / "opt/foxshuo/bin").mkdir(parents=True, exist_ok=True)
        for name in ("mkapfs", "apfsck", "macho-inventory"):
            cand = tdir / name
            if not cand.is_file():
                cand = tdir / "bin" / name
            if cand.is_file():
                _copy_file(cand, root / "opt/foxshuo/bin" / name, 0o755)
                tablet_bins.append(name)
        if not tablet_bins:
            raise BuildError(f"--tablet-tools directory has no mkapfs/apfsck/macho-inventory binaries: {tablet_tools_dir}")

    # shared libraries (resolved to real files so the newc archive has no dangling links)
    lib_count = 0
    for sub in ("lib/aarch64-linux-gnu", "usr/lib/aarch64-linux-gnu"):
        src_dir = sysroot / sub
        if not src_dir.is_dir():
            continue
        for lib in sorted(src_dir.iterdir()):
            if not (lib.name.endswith(".so") or ".so." in lib.name):
                continue
            if not lib.is_file():
                continue
            target = root / "lib/aarch64-linux-gnu" / lib.name
            mode = 0o755 if lib.name.startswith("ld-linux") else 0o644
            _copy_file(lib, target, mode)
            lib_count += 1
    loader = root / "lib/aarch64-linux-gnu/ld-linux-aarch64.so.1"
    if loader.is_file():
        _symlink("aarch64-linux-gnu/ld-linux-aarch64.so.1", root / "lib/ld-linux-aarch64.so.1")
    ossl = sysroot / "usr/lib/aarch64-linux-gnu/ossl-modules"
    if ossl.is_dir():
        shutil.copytree(ossl, root / "lib/aarch64-linux-gnu/ossl-modules", symlinks=False,
                        ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)

    # kernel modules (optional): *.ko + optional deps-first modules.load (ci/extract-vendor-modules.py)
    module_count = 0
    modules_load_count = 0
    if modules_dir:
        mdir = Path(modules_dir)
        if not mdir.is_dir():
            raise BuildError(f"--modules directory not found: {modules_dir}")
        kos = sorted(mdir.glob("*.ko"))
        if not kos:
            raise BuildError(f"--modules directory has no *.ko files: {modules_dir}")
        for ko in kos:
            _copy_file(ko, root / "lib/modules" / ko.name, 0o644)
            module_count += 1
        load_file = mdir / "modules.load"
        if load_file.is_file():
            names: list[str] = []
            for raw_line in load_file.read_text(encoding="utf-8").splitlines():
                entry = raw_line.split("#", 1)[0].strip()
                if not entry:
                    continue
                if not entry.endswith(".ko"):
                    raise BuildError(f"modules.load entry is not a .ko file: {entry!r}")
                if not (mdir / entry).is_file():
                    raise BuildError(f"modules.load lists missing module: {entry}")
                names.append(entry)
            if not names:
                raise BuildError(f"modules.load is empty: {load_file}")
            _copy_file(load_file, root / "lib/modules/modules.load", 0o644)
            modules_load_count = len(names)
    if apfs_ko:
        apfs_path = Path(apfs_ko)
        if not apfs_path.is_file():
            raise BuildError(f"--apfs-ko file not found: {apfs_ko}")
        _copy_file(apfs_path, root / "lib/modules/apfs.ko", 0o644)
        module_count += 1

    # the foxshuo core (pure stdlib) -> /opt/foxshuo/src/foxshuo (PYTHONPATH=/opt/foxshuo/src in init)
    shutil.copytree(foxshuo_src / "foxshuo", root / "opt/foxshuo/src/foxshuo", symlinks=False,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"), dirs_exist_ok=True)
    # Bundled board/firmware manifests & test key -> /opt/foxshuo/resources (resolved by board.py)
    resources_src = foxshuo_src.parents[1] / "resources" if len(foxshuo_src.parents) >= 2 else REPO / "resources"
    if not (resources_src / "boards" / "tb378fc.toml").is_file():
        resources_src = REPO / "resources"
    for sub in ("boards", "firmware", "keys"):
        src_sub = resources_src / sub
        if src_sub.is_dir():
            shutil.copytree(src_sub, root / "opt/foxshuo/resources" / sub, symlinks=False, dirs_exist_ok=True)
    pins_src = foxshuo_src.parents[1] / "pins" if len(foxshuo_src.parents) >= 2 else REPO / "pins"
    if not (pins_src / "apple.lock.toml").is_file():
        pins_src = REPO / "pins"
    if (pins_src / "apple.lock.toml").is_file():
        _copy_file(pins_src / "apple.lock.toml", root / "opt/foxshuo/pins/apple.lock.toml", 0o644)

    upstream_files = 0
    if upstream_dir is not None:
        up = Path(upstream_dir)
        if not (up / "image" / "system_disk.py").is_file():
            raise BuildError(f"--upstream directory missing image/system_disk.py: {upstream_dir}")
        upstream_files = _stage_upstream(up, root / "opt/foxshuo/upstream")

    sums_sha = None
    if prebuilt_sums:
        sums_path = Path(prebuilt_sums)
        if not sums_path.is_file():
            raise BuildError(f"--prebuilt-sums file not found: {sums_path}")
        data = sums_path.read_bytes()
        (root / "opt/foxshuo/prebuilt.sha256").write_bytes(data)
        sums_sha = hashlib.sha256(data).hexdigest()

    meta = dict(version=(release or {}).get("version", "0.0.0-dev"),
                foxshuo_version=FOXSHUO_VERSION,
                kernel_source=(release or {}).get("kernel_source", "hybrid"),
                release_base=(release or {}).get("release_base"),
                image="installer.img",
                prebuilt_sums_sha256=sums_sha)
    (root / "opt/foxshuo/release.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n",
                                                   encoding="utf-8")

    # minimal /etc
    (root / "etc/hosts").write_text("127.0.0.1 localhost\n", encoding="utf-8")
    (root / "etc/nsswitch.conf").write_text("hosts: files dns\n", encoding="utf-8")
    (root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\n", encoding="utf-8")
    (root / "etc/group").write_text("root:x:0:\n", encoding="utf-8")
    mke2fs_conf = sysroot / "etc/mke2fs.conf"
    if mke2fs_conf.is_file():
        _copy_file(mke2fs_conf, root / "etc/mke2fs.conf", 0o644)

    _copy_file(init_file, root / "init", 0o755)

    return dict(libs=lib_count, modules=module_count, modules_load=modules_load_count,
                tablet_bins=tablet_bins, extra_tools=staged_extra_tools,
                upstream_files=upstream_files,
                stdlib_files=sum(1 for _ in (root / "usr/lib/python3.12").rglob("*.py")),
                tools=sorted({t.name for t in tools.values()} | set(staged_extra_tools)),
                sums_sha256=sums_sha)


def newc(root: Path, target: Path) -> None:
    """Write a deterministic uncompressed newc cpio archive of ROOT (mtime 0, uid/gid 0)."""
    def record(fh, name: str, mode: int, data: bytes, ino: int) -> None:
        nb = name.encode("utf-8") + b"\x00"
        fields = [ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(nb), 0]
        header = b"070701" + b"".join(f"{n:08x}".encode("ascii") for n in fields)
        fh.write(header + nb + b"\x00" * (-(len(header) + len(nb)) % 4))
        fh.write(data + b"\x00" * (-len(data) % 4))

    entries = sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix())
    with target.open("wb") as fh:
        for ino, path in enumerate(entries, 1):
            rel = path.relative_to(root).as_posix()
            st = path.lstat()
            if path.is_symlink():
                mode, data = 0o120777, os.readlink(path).encode("utf-8")
            elif path.is_dir():
                mode, data = 0o040755, b""
            elif path.is_file():
                mode, data = 0o100000 | (st.st_mode & 0o777), path.read_bytes()
            else:
                continue
            record(fh, rel, mode, data, ino)
        record(fh, "TRAILER!!!", 0, b"", 0)


def build_initramfs(root: Path, work: Path) -> tuple[bytes, bytes]:
    """Return (gzip-compressed initramfs, raw newc size); deterministic (mtime 0, level 9)."""
    raw_path = work / "initramfs.cpio"
    newc(root, raw_path)
    raw = raw_path.read_bytes()
    raw_path.unlink()
    gz = gzip.compress(raw, 9, mtime=0)
    return gz, len(raw)


# ---------------------------------------------------------------------------------------------
# boot image + AVB
# ---------------------------------------------------------------------------------------------

def build_boot_image(kernel: bytes, dtb: bytes | None, *, dtb_mode: str, initramfs: bytes, cmdline: str,
                     key_pem: str | bytes, boot_bytes: int, salt: bytes = b"\x00" * 32,
                     props=boot_pack.AVB_DEFAULT_PROPS,
                     addresses: tuple[int, int, int, int] = boot_v2.DEFAULT_ADDRESSES) -> dict:
    """Assemble an Android boot v2 payload (header + gzip kernel + ramdisk + independent DTB)
    and seal it with a pure-Python signed AVB hash footer into the boot partition size.

    The arm64 Linux Image is gzip-compressed deterministically (level 9, mtime 0), exactly like
    upstream tools/installer-build ("ABL inflates a gzip kernel"): the 36.5 MB stock .278 Image
    shrinks to ~14.5 MB in the 96 MiB boot_a, and ABL's boot v2 loader handles gzip kernels.
    Load addresses come from boot_v2.DEFAULT_ADDRESSES (non-overlapping, 64 MiB ramdisk / 96 MiB
    DTB) and boot_v2.build_boot_v2 refuses any layout whose RAM spans collide.
    """
    if boot_bytes > HARD_LIMIT:
        raise BuildError(f"boot_bytes {boot_bytes} exceeds the 96 MiB boot_a limit ({HARD_LIMIT})")
    if boot_bytes % 4096:
        raise BuildError("boot_bytes must be a multiple of 4096")
    dtb_section = dtb if (dtb is not None and dtb_mode == "embed") else b""
    kernel_image = gzip.compress(kernel, 9, mtime=0)
    try:
        payload = boot_v2.build_boot_v2(kernel_image, initramfs, dtb_section, cmdline=cmdline,
                                        addresses=addresses)
    except boot_v2.BootV2Error as exc:
        raise BuildError(f"cannot build Android boot v2 image: {exc}") from None
    parsed_header = boot_v2.parse_boot_v2(payload, verify_id=True)
    if parsed_header["kernel"] != kernel_image or parsed_header["ramdisk"] != initramfs \
            or parsed_header["dtb"] != dtb_section:
        raise BuildError("boot v2 payload self-check failed: section bytes differ from inputs")
    budget = boot_bytes - AVB_RESERVE
    if len(payload) > budget:
        raise BuildError(
            "installer.img does not fit into the boot partition:\n"
            f"  header page        4096 B (Android boot v2, header_size {boot_v2.HEADER_V2_SIZE})\n"
            f"  kernel              {len(kernel_image)} B (gzip arm64 Image; {len(kernel)} B uncompressed)\n"
            f"  ramdisk             {len(initramfs)} B (gzip initramfs)\n"
            f"  dtb section         {len(dtb_section)} B (v2 dtb_size; independent of the kernel)\n"
            f"  total payload       {len(payload)} B vs budget {budget} B "
            f"(boot partition {boot_bytes} B - 64 KiB AVB reserve); "
            f"shrink the sysroot (drop unused .so files / stdlib) or free space in the kernel")
    try:
        sealed = boot_pack.avb_add_hash_footer(payload, partition_size=boot_bytes, partition_name="boot",
                                               key_pem=key_pem, props=props, salt=salt)
    except boot_pack.BootPackError as exc:
        raise BuildError(f"AVB sealing failed: {exc}") from None
    return dict(sealed=sealed, payload=payload, dtb_section=dtb_section, kernel_image=kernel_image,
                dtb_offset=parsed_header["dtb_off"] if dtb_section else None,
                parsed=parsed_header)


def verify_installer(image: bytes, *, key_pem: str | bytes, expect_sums: bytes | None = None,
                     limit: int = HARD_LIMIT, require_dtb: bool | None = None) -> dict:
    """Re-verify a finished installer.img (Android boot v2 + AVB footer); raises BuildError."""
    problems: list[str] = []
    if len(image) > limit:
        problems.append(f"image {len(image)} B exceeds the limit {limit} B")
    if len(image) % 4096:
        problems.append("image size is not page aligned")
    avb = boot_pack.avb_verify(image, key_pem)
    if not avb["ok"]:
        problems.extend(f"AVB footer: {p}" for p in avb["problems"])
    try:
        parsed = boot_v2.parse_boot_v2(image)
    except boot_v2.BootV2Error as exc:
        raise BuildError(f"installer.img verification failed:\n  not a boot v2 image: {exc}") from None
    if parsed["header_version"] != 2 or parsed["header_size"] != boot_v2.HEADER_V2_SIZE:
        problems.append(f"unexpected boot header v{parsed['header_version']} / size {parsed['header_size']}")
    if parsed["kernel_size"] == 0:
        problems.append("kernel_size is 0")
    if parsed["ramdisk_size"] == 0:
        problems.append("ramdisk_size is 0 (initramfs missing)")
    if not parsed["ramdisk"].startswith(b"\x1f\x8b"):
        problems.append("ramdisk is not gzip compressed")
    kernel_blob = parsed["kernel"]
    kernel_ok = False
    if kernel_blob.startswith(boot_v2.GZIP_MAGIC):
        try:
            kernel_plain = gzip.decompress(kernel_blob)
        except (OSError, EOFError, ValueError) as exc:
            problems.append(f"kernel gzip cannot be decompressed: {exc}")
        else:
            kernel_ok = boot_v2.is_arm64_image(kernel_plain)
            if not kernel_ok:
                problems.append("gzip kernel payload is not an arm64 Linux Image")
    else:
        problems.append("kernel is not gzip compressed (boot v2 kernel must be a deterministic gzip Image)")
        kernel_ok = boot_v2.is_arm64_image(kernel_blob)
    if kernel_ok:
        # The inflated kernel (Image header image_size, including BSS) and the ramdisk/DTB must
        # not overlap at their header load addresses.
        try:
            footprint, kernel_note = boot_v2.kernel_payload_info(kernel_blob)
            boot_v2.check_load_layout(
                (parsed["kernel_addr"], parsed["ramdisk_addr"], parsed["tags_addr"], parsed["dtb_addr"]),
                footprint, parsed["ramdisk_size"], parsed["dtb_size"], kernel_note=kernel_note)
        except boot_v2.BootV2Error as exc:
            problems.append(f"load layout: {exc}")
    if parsed["dtb_size"]:
        if parsed["dtb"][:4] != b"\xd0\x0d\xfe\xed":
            problems.append("dtb section does not start with the FDT magic d00dfeed")
        if not parsed["id_ok"]:
            problems.append("boot v2 header id (SHA-1 of kernel/ramdisk/dtb) is stale")
    else:
        if require_dtb is True:
            problems.append("dtb_size is 0 (independent boot v2 DTB section missing)")
        if any(parsed["dtb"]):
            problems.append("dtb section has bytes but dtb_size is 0")
    if parsed["dtb_size"] and not parsed["dtb"]:
        problems.append("dtb_size exceeds the image")
    if expect_sums is not None:
        try:
            raw_cpio = gzip.decompress(parsed["ramdisk"]) if parsed["ramdisk"].startswith(b"\x1f\x8b") else b""
        except OSError as exc:
            raw_cpio = b""
            problems.append(f"ramdisk gzip cannot be decompressed: {exc}")
        if expect_sums.strip() not in raw_cpio:
            problems.append("embedded PREBUILT-SHA256SUMS not found inside the initramfs")
    if problems:
        raise BuildError("installer.img verification failed:\n  " + "\n  ".join(problems))
    return dict(parsed=parsed, avb=avb)


# ---------------------------------------------------------------------------------------------
# main build
# ---------------------------------------------------------------------------------------------

def build_installer(args) -> dict:
    if not getattr(args, "sysroot", None):
        raise BuildError("--sysroot is required to build installer.img")
    if not getattr(args, "out", None):
        raise BuildError("--out is required to build installer.img")
    sysroot = Path(args.sysroot).resolve()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    version = args.version
    release_base = args.release_base

    kernel, kernel_origin = resolve_kernel(args.kernel, args.stock_boot_a)
    dtb, dtb_origin = resolve_dtb(args.dtb, vendor_boot_arg=getattr(args, "vendor_boot", None),
                                  allow_no_dtb=args.allow_no_dtb)
    key_pem = Path(args.key).read_text(encoding="utf-8")
    salt = bytes.fromhex(args.salt_hex) if args.salt_hex else b"\x00" * 32
    if len(salt) != 32:
        raise BuildError("--salt must be exactly 32 bytes of hex")
    default_cmdline = MAINLINE_CMDLINE if args.kernel_source == "mainline" else DEFAULT_CMDLINE
    cmdline = args.cmdline or default_cmdline
    if len(cmdline.encode()) > boot_v2.MAX_CMDLINE_BYTES:
        raise BuildError(f"cmdline is too long ({len(cmdline.encode())} > {boot_v2.MAX_CMDLINE_BYTES} "
                         "bytes; Android boot v2 cmdline field is 512 bytes including NUL)")
    sums_path = Path(args.prebuilt_sums) if args.prebuilt_sums else None
    expect_sums = sums_path.read_bytes() if sums_path else None

    upstream_arg = getattr(args, "upstream", None)
    if upstream_arg:
        upstream_dir = Path(upstream_arg)
    elif (REPO / "image" / "system_disk.py").is_file() and (REPO / "tools" / "board.py").is_file():
        upstream_dir = REPO
    else:
        upstream_dir = None

    with tempfile.TemporaryDirectory(prefix="foxshuo_installer_") as tmp:
        work = Path(tmp)
        root = work / "root"
        stage = stage_rootfs(sysroot, root, foxshuo_src=Path(args.foxshuo_src).resolve(),
                             init_file=Path(args.init).resolve(), prebuilt_sums=sums_path,
                             modules_dir=Path(args.modules) if args.modules else None,
                             tablet_tools_dir=Path(args.tablet_tools) if args.tablet_tools else None,
                             apfs_ko=Path(args.apfs_ko) if args.apfs_ko else None,
                             upstream_dir=upstream_dir,
                             release=dict(version=version, kernel_source=args.kernel_source,
                                          release_base=release_base))
        initramfs, raw_size = build_initramfs(root, work)

    parts = build_boot_image(kernel, dtb, dtb_mode=args.dtb_mode, initramfs=initramfs, cmdline=cmdline,
                             key_pem=key_pem, boot_bytes=args.boot_bytes, salt=salt)
    sealed = parts["sealed"]
    checks = verify_installer(sealed, key_pem=key_pem, expect_sums=expect_sums, limit=HARD_LIMIT,
                              require_dtb=(dtb is not None and args.dtb_mode == "embed"))

    image_path = out / "installer.img"
    image_path.write_bytes(sealed)
    dtb_sha = hashlib.sha256(dtb).hexdigest() if dtb is not None else None
    parsed = parts["parsed"]
    summary = dict(
        version=version, image=image_path.name, image_bytes=len(sealed),
        image_sha256=hashlib.sha256(sealed).hexdigest(),
        boot_header="android-v2", boot_header_size=boot_v2.HEADER_V2_SIZE,
        boot_bytes=args.boot_bytes, limit_bytes=HARD_LIMIT, payload_bytes=len(parts["payload"]),
        kernel_source=args.kernel_source, kernel_origin=kernel_origin,
        kernel_sha256=hashlib.sha256(kernel).hexdigest(), kernel_bytes=len(kernel),
        kernel_packed="gzip", kernel_gz_bytes=len(parts["kernel_image"]),
        kernel_footprint_bytes=boot_v2.kernel_payload_info(parts["kernel_image"])[0],
        kernel_addr=parsed["kernel_addr"], ramdisk_addr=parsed["ramdisk_addr"],
        tags_addr=parsed["tags_addr"], dtb_addr=parsed["dtb_addr"],
        dtb_origin=dtb_origin, dtb_sha256=dtb_sha, dtb_bytes=len(dtb) if dtb is not None else 0,
        dtb_mode=args.dtb_mode, dtb_section_bytes=len(parts["dtb_section"]),
        dtb_offset=parts["dtb_offset"],
        cmdline=cmdline, cmdline_bytes=len(cmdline.encode()),
        initramfs_gz_bytes=len(initramfs), initramfs_raw_bytes=raw_size,
        initramfs_sha256=hashlib.sha256(initramfs).hexdigest(),
        avb_partition_bytes=args.boot_bytes,
        embedded_sums_sha256=stage["sums_sha256"],
        foxshuo_version=FOXSHUO_VERSION, tools=stage["tools"],
        rootfs=dict(libs=stage["libs"], modules=stage["modules"],
                    modules_load=stage["modules_load"], stdlib_files=stage["stdlib_files"],
                    tablet_bins=stage["tablet_bins"], upstream_files=stage["upstream_files"]),
    )
    (out / "build.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return summary


def run_extract_dtb(args) -> dict:
    """Standalone: extract + normalize the TB378FC DTB from a stock vendor_boot image."""
    dtb, info = extract_dtb_from_vendor_boot_file(args.extract_dtb_from_vendor_boot)
    target = args.dtb_out
    if not target:
        if not args.out:
            raise BuildError("--extract-dtb-from-vendor-boot needs --dtb-out FILE (or --out DIR)")
        target = str(Path(args.out) / "tb378fc.dtb")
    out_path = Path(target)
    if out_path.is_dir():
        out_path = out_path / "tb378fc.dtb"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(dtb)
    summary = dict(
        action="extract-dtb",
        dtb_file=out_path.name, dtb_bytes=len(dtb), dtb_sha256=info["sha256"],
        selected_dtb_index=info["selected_index"], available_dtbs=info["dtb_count"],
        selected_model=info["selected_model"], selected_compatible=info["selected_compatible"],
        source_msm_id=info["selected_msm_id"], msm_id=info["normalized_msm_id"],
        source_dtb_offset=info["source_dtb_offset"],
    )
    (out_path.parent / (out_path.name + ".json")).write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return summary


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sysroot", help="Ubuntu arm64 sysroot (busybox, python3.12, e2fsprogs, f2fs-tools)")
    p.add_argument("--kernel", help="arm64 Linux Image (plain or gzip); env TB378FC_KERNEL")
    p.add_argument("--stock-boot-a", help="stock boot v4 image to take the kernel from (hybrid route)")
    p.add_argument("--dtb", help="arm64 DTB placed in the boot v2 dtb section; env TB378FC_DTB")
    p.add_argument("--vendor-boot", help="stock vendor_boot v3/v4 image to extract the TB378FC DTB "
                   "from (SunP tree, qcom,msm-id normalized); env TB378FC_VENDOR_BOOT")
    p.add_argument("--dtb-mode", choices=("embed", "none"), default="embed",
                   help="embed = put the DTB in the boot v2 dtb section (default); none = omit it (experiment)")
    p.add_argument("--allow-no-dtb", action="store_true", help="build without a DTB (experiment only)")
    p.add_argument("--extract-dtb-from-vendor-boot", metavar="VENDOR_BOOT",
                   help="standalone: extract + normalize the TB378FC DTB and exit (no sysroot needed)")
    p.add_argument("--dtb-out", help="output DTB path for --extract-dtb-from-vendor-boot")
    p.add_argument("--modules", help="directory with *.ko to ship in /lib/modules")
    p.add_argument("--tablet-tools", help="directory with arm64 mkapfs/apfsck/macho-inventory binaries")
    p.add_argument("--apfs-ko", help="linux-apfs-rw apfs.ko built for the installer kernel")
    p.add_argument("--upstream", help="assembled upstream runtime directory (image/, tools/build-support/, etc.)")
    p.add_argument("--prebuilt-sums", help="PREBUILT-SHA256SUMS to embed at /opt/foxshuo/prebuilt.sha256")
    p.add_argument("--foxshuo-src", default=str(REPO / "src" / "installer"), help="directory holding foxshuo/")
    p.add_argument("--init", default=str(HERE / "init"), help="init script to place at /init")
    p.add_argument("--key", default=str(REPO / "resources" / "keys" / "avb_testkey_rsa4096.pem"),
                   help="AVB RSA-4096 signing key (PEM)")
    p.add_argument("--out", help="output directory (installer.img + build.json)")
    p.add_argument("--version", default="0.0.0-dev")
    p.add_argument("--release-base", help="URL prefix where this release's assets live")
    p.add_argument("--kernel-source", choices=("hybrid", "mainline"), default="hybrid")
    p.add_argument("--boot-bytes", type=int, default=DEFAULT_BOOT_BYTES, help="boot partition size (<= 96 MiB)")
    p.add_argument("--salt", dest="salt_hex", help="32-byte AVB salt as hex (default: zeros)")
    p.add_argument("--cmdline", help="override the kernel cmdline")
    return p


def main(argv=None) -> int:
    args = make_parser().parse_args(argv)
    try:
        if args.extract_dtb_from_vendor_boot:
            summary = run_extract_dtb(args)
            print(json.dumps(summary, indent=2, sort_keys=True))
            print(f"\nwrote {summary['dtb_file']}: {summary['dtb_bytes']} B, "
                  f"sha256={summary['dtb_sha256']} ({summary['selected_model']})")
            return 0
        summary = build_installer(args)
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    print(f"\nwrote {summary['image']}: {summary['image_bytes']} B "
          f"({summary['image_bytes'] / 1048576:.2f} MiB, limit 96.00 MiB), sha256={summary['image_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
