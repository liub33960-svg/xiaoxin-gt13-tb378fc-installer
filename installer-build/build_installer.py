#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build the TB378FC RAM installer image: installer.img (Android boot v4, AVB signed, <= 96 MiB).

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
    --dtb FILE          | env TB378FC_DTB      arm64 DTB, appended to the kernel (8-byte aligned) unless
                                               --dtb-mode none; missing DTB is a hard error unless --allow-no-dtb.
A missing kernel aborts with an explicit message naming both routes and the environment variables.

Verification built in: boot signature vbmeta + AVB footer are produced in pure Python
(foxshuo.boot_pack), and the finished image is re-verified (hash, RSA signature, boot signature,
kernel/ramdisk presence, embedded SUMS, hard 96 MiB limit) before the command exits 0.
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

import boot_v4  # noqa: E402
from foxshuo import boot_pack  # noqa: E402
from foxshuo import __version__ as FOXSHUO_VERSION  # noqa: E402

HARD_LIMIT = 96 * 1024 * 1024          # boot_a partition size on TB378FC (100,663,296 B)
DEFAULT_BOOT_BYTES = HARD_LIMIT
AVB_RESERVE = 64 * 1024
DEFAULT_CMDLINE = ("rdinit=/init foxshuo.installer=1 console=tty0 panic=10 softlockup_panic=1 "
                   "cpuidle.off=1 loglevel=7")

APPLETS = ("sh mount umount mkdir ln cat sed head tail tr awk sleep sync stty watchdog blockdev dd "
           "base64 gzip gunzip sha256sum stat cp mv rm printf reboot poweroff insmod rmmod lsmod "
           "modprobe readlink ls ip udhcpc date chown du env grep cut wc kill ps pidof dmesg chmod "
           "touch mktemp timeout hexdump find sort uniq df free seq losetup blkid mountpoint "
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
            "  and the matching DTB with --dtb <zhiyu.dtb> or TB378FC_DTB=/path/to/zhiyu.dtb.")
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


def resolve_dtb(dtb_arg: str | None, *, allow_no_dtb: bool = False,
                environ: dict | None = None) -> tuple[bytes | None, str]:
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
    if blob is None:
        if allow_no_dtb:
            return None, "none (--allow-no-dtb)"
        raise BuildError(
            "no DTB given: pass --dtb <tb378fc.dtb> or set TB378FC_DTB=/path/to/tb378fc.dtb\n"
            "  (the TB378FC Linux DTB is not bundled in Git; for an experiment without one, add --allow-no-dtb)")
    if blob[:4] != b"\xd0\x0d\xfe\xed":
        raise BuildError(f"DTB from {origin} does not start with the FDT magic d00dfeed")
    return blob, origin


def append_dtb(kernel: bytes, dtb: bytes, align: int = 8) -> tuple[bytes, int]:
    """Append DTB to the arm64 Image (8-byte aligned, the usual CONFIG_ARM64_APPENDED_DTB layout)."""
    offset = len(kernel) + (-len(kernel) % align)
    out = kernel + b"\x00" * (offset - len(kernel)) + dtb
    return out, offset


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


def stage_rootfs(sysroot: Path, root: Path, *, foxshuo_src: Path, init_file: Path,
                 prebuilt_sums: Path | None = None, modules_dir: Path | None = None,
                 release: dict | None = None) -> dict:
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

    # kernel modules (optional)
    module_count = 0
    if modules_dir:
        if not Path(modules_dir).is_dir():
            raise BuildError(f"--modules directory not found: {modules_dir}")
        for ko in sorted(Path(modules_dir).glob("*.ko")):
            _copy_file(ko, root / "lib/modules" / ko.name, 0o644)
            module_count += 1

    # the foxshuo core (pure stdlib) -> /opt/foxshuo/src/foxshuo (PYTHONPATH=/opt/foxshuo/src in init)
    shutil.copytree(foxshuo_src / "foxshuo", root / "opt/foxshuo/src/foxshuo", symlinks=False,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"), dirs_exist_ok=True)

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

    _copy_file(init_file, root / "init", 0o755)

    return dict(libs=lib_count, modules=module_count,
                stdlib_files=sum(1 for _ in (root / "usr/lib/python3.12").rglob("*.py")),
                tools=sorted(t.name for t in tools.values()), sums_sha256=sums_sha)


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
                     props=boot_pack.AVB_DEFAULT_PROPS, dtb_align: int = 8) -> dict:
    """Assemble header + kernel (+dtb) + ramdisk + boot signature + AVB footer. Returns parts."""
    if boot_bytes > HARD_LIMIT:
        raise BuildError(f"boot_bytes {boot_bytes} exceeds the 96 MiB boot_a limit ({HARD_LIMIT})")
    if boot_bytes % 4096:
        raise BuildError("boot_bytes must be a multiple of 4096")
    boot_kernel, dtb_offset = kernel, None
    if dtb is not None and dtb_mode == "embed":
        boot_kernel, dtb_offset = append_dtb(kernel, dtb, dtb_align)
    prefix = boot_v4.build_prefix(boot_kernel, initramfs, cmdline=cmdline)
    sig_vbmeta = boot_pack.avb_make_vbmeta(prefix, partition_name="boot", key_pem=key_pem,
                                           props=props, salt=salt)
    image = boot_v4.attach_signature(prefix, sig_vbmeta)
    budget = boot_bytes - AVB_RESERVE
    if len(image) > budget:
        raise BuildError(
            "installer.img does not fit into the boot partition:\n"
            f"  header page        4096 B\n"
            f"  kernel              {len(kernel)} B (arm64 Image)"
            + (f" + dtb {len(dtb)} B" if dtb is not None and dtb_mode == "embed" else "") + "\n"
            f"  ramdisk             {len(initramfs)} B (gzip initramfs)\n"
            f"  boot signature     16384 B (4-page vbmeta)\n"
            f"  total image        {len(image)} B vs budget {budget} B "
            f"(boot partition {boot_bytes} B - 64 KiB AVB reserve); "
            f"shrink the sysroot (drop unused .so files / stdlib) or free space in the kernel")
    try:
        sealed = boot_pack.avb_add_hash_footer(image, partition_size=boot_bytes, partition_name="boot",
                                               key_pem=key_pem, props=props, salt=salt)
    except boot_pack.BootPackError as exc:
        raise BuildError(f"AVB sealing failed: {exc}") from None
    return dict(sealed=sealed, image=image, prefix=prefix, sig_vbmeta=sig_vbmeta,
                boot_kernel=boot_kernel, dtb_offset=dtb_offset)


def verify_installer(image: bytes, *, key_pem: str | bytes, expect_sums: bytes | None = None,
                     limit: int = HARD_LIMIT) -> dict:
    """Re-verify a finished installer.img; raises BuildError on any inconsistency."""
    problems: list[str] = []
    if len(image) > limit:
        problems.append(f"image {len(image)} B exceeds the limit {limit} B")
    if len(image) % 4096:
        problems.append("image size is not page aligned")
    avb = boot_pack.avb_verify(image, key_pem)
    if not avb["ok"]:
        problems.extend(f"AVB footer: {p}" for p in avb["problems"])
    parsed = boot_v4.parse_boot_v4(image)
    if parsed["kernel_size"] == 0:
        problems.append("kernel_size is 0")
    if parsed["ramdisk_size"] == 0:
        problems.append("ramdisk_size is 0 (initramfs missing)")
    if not parsed["ramdisk"].startswith(b"\x1f\x8b"):
        problems.append("ramdisk is not gzip compressed")
    sig = parsed["boot_signature"]
    if len(sig) != boot_v4.SIGNATURE_SIZE:
        problems.append(f"boot signature is {len(sig)} B, expected {boot_v4.SIGNATURE_SIZE}")
    else:
        sig_check = boot_pack.avb_verify_vbmeta(sig, key_pem)
        if not sig_check["ok"]:
            problems.extend(f"boot signature: {p}" for p in sig_check["problems"])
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
    return dict(boot_signature=sig_check if len(sig) == boot_v4.SIGNATURE_SIZE else None,
                parsed=parsed, avb=avb)


# ---------------------------------------------------------------------------------------------
# main build
# ---------------------------------------------------------------------------------------------

def build_installer(args) -> dict:
    sysroot = Path(args.sysroot).resolve()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    version = args.version
    release_base = args.release_base

    kernel, kernel_origin = resolve_kernel(args.kernel, args.stock_boot_a)
    dtb, dtb_origin = resolve_dtb(args.dtb, allow_no_dtb=args.allow_no_dtb)
    key_pem = Path(args.key).read_text(encoding="utf-8")
    salt = bytes.fromhex(args.salt_hex) if args.salt_hex else b"\x00" * 32
    if len(salt) != 32:
        raise BuildError("--salt must be exactly 32 bytes of hex")
    cmdline = args.cmdline or DEFAULT_CMDLINE
    if len(cmdline.encode()) > boot_v4.CMDLINE_SIZE:
        raise BuildError(f"cmdline is too long ({len(cmdline.encode())} > {boot_v4.CMDLINE_SIZE})")
    sums_path = Path(args.prebuilt_sums) if args.prebuilt_sums else None
    expect_sums = sums_path.read_bytes() if sums_path else None

    with tempfile.TemporaryDirectory(prefix="foxshuo_installer_") as tmp:
        work = Path(tmp)
        root = work / "root"
        stage = stage_rootfs(sysroot, root, foxshuo_src=Path(args.foxshuo_src).resolve(),
                             init_file=Path(args.init).resolve(), prebuilt_sums=sums_path,
                             modules_dir=Path(args.modules) if args.modules else None,
                             release=dict(version=version, kernel_source=args.kernel_source,
                                          release_base=release_base))
        initramfs, raw_size = build_initramfs(root, work)

    parts = build_boot_image(kernel, dtb, dtb_mode=args.dtb_mode, initramfs=initramfs, cmdline=cmdline,
                             key_pem=key_pem, boot_bytes=args.boot_bytes, salt=salt)
    sealed = parts["sealed"]
    checks = verify_installer(sealed, key_pem=key_pem, expect_sums=expect_sums, limit=HARD_LIMIT)

    image_path = out / "installer.img"
    image_path.write_bytes(sealed)
    dtb_sha = hashlib.sha256(dtb).hexdigest() if dtb is not None else None
    summary = dict(
        version=version, image=image_path.name, image_bytes=len(sealed),
        image_sha256=hashlib.sha256(sealed).hexdigest(),
        boot_bytes=args.boot_bytes, limit_bytes=HARD_LIMIT,
        kernel_source=args.kernel_source, kernel_origin=kernel_origin,
        kernel_sha256=hashlib.sha256(kernel).hexdigest(), kernel_bytes=len(kernel),
        dtb_origin=dtb_origin, dtb_sha256=dtb_sha, dtb_bytes=len(dtb) if dtb is not None else 0,
        dtb_mode=args.dtb_mode, dtb_offset=parts["dtb_offset"],
        cmdline=cmdline, cmdline_bytes=len(cmdline.encode()),
        initramfs_gz_bytes=len(initramfs), initramfs_raw_bytes=raw_size,
        initramfs_sha256=hashlib.sha256(initramfs).hexdigest(),
        boot_signature_vbmeta_bytes=len(parts["sig_vbmeta"]),
        embedded_sums_sha256=stage["sums_sha256"],
        foxshuo_version=FOXSHUO_VERSION, tools=stage["tools"],
        rootfs=dict(libs=stage["libs"], modules=stage["modules"], stdlib_files=stage["stdlib_files"]),
    )
    (out / "build.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return summary


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sysroot", required=True, help="Ubuntu arm64 sysroot (busybox, python3.12, e2fsprogs, f2fs-tools)")
    p.add_argument("--kernel", help="arm64 Linux Image (plain or gzip); env TB378FC_KERNEL")
    p.add_argument("--stock-boot-a", help="stock boot v4 image to take the kernel from (hybrid route)")
    p.add_argument("--dtb", help="arm64 DTB; env TB378FC_DTB")
    p.add_argument("--dtb-mode", choices=("embed", "none"), default="embed",
                   help="embed = append the DTB to the kernel (default); none = record it only")
    p.add_argument("--allow-no-dtb", action="store_true", help="build without a DTB (experiment only)")
    p.add_argument("--modules", help="directory with *.ko to ship in /lib/modules")
    p.add_argument("--prebuilt-sums", help="PREBUILT-SHA256SUMS to embed at /opt/foxshuo/prebuilt.sha256")
    p.add_argument("--foxshuo-src", default=str(REPO / "src" / "installer"), help="directory holding foxshuo/")
    p.add_argument("--init", default=str(HERE / "init"), help="init script to place at /init")
    p.add_argument("--key", default=str(REPO / "resources" / "keys" / "avb_testkey_rsa4096.pem"),
                   help="AVB RSA-4096 signing key (PEM)")
    p.add_argument("--out", required=True, help="output directory (installer.img + build.json)")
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
