# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Pad local-update release assets + boot-time local override preservation tests."""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
CI = REPO / "ci"
sys.path.insert(0, str(CI))

import compliance_check as cc  # noqa: E402
import pad_update  # noqa: E402

ZSTD = shutil.which("zstd")
SH = "/bin/sh" if Path("/bin/sh").exists() else shutil.which("sh")
PROJECT_LINKS = REPO / "image" / "project-links.sh"


def _write(path: Path, data: bytes | str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)
    os.chmod(path, mode)


def _info_plist(identifier: str, version: str) -> bytes:
    return plistlib.dumps({
        "CFBundleIdentifier": identifier,
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version,
        "CFBundleExecutable": identifier.rsplit(".", 1)[-1],
    })


def _make_fake_dist(root: Path) -> Path:
    dist = root / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    _write(dist / "zhiyu-prebuilt-kernel.tar.zst", b"kernel-archive")
    _write(dist / "zhiyu-prebuilt-boot.tar.zst", b"boot-archive")
    _write(dist / "installer.img", b"installer-image")
    if not ZSTD:
        return dist
    stage = root / "userland-src"
    _write(stage / "foxshuoControl/build/foxshuoControl.app/Contents/Info.plist",
           _info_plist("com.foxshuo.control", "9.9.9"))
    _write(stage / "foxshuoControl/build/foxshuoControl.app/Contents/MacOS/foxshuoControl", b"ctrl", 0o755)
    _write(stage / "foxshuoControl/build/foxshuoControl.app/Contents/Resources/AppIcon.icns", b"icon")
    _write(stage / "foxshuoCamera/foxshuoCamera.app/Contents/Info.plist",
           _info_plist("com.foxshuo.camera", "8.8.8"))
    _write(stage / "foxshuoCamera/foxshuoCamera.app/Contents/MacOS/foxshuoCamera", b"cam", 0o755)
    # The project's own keyboard build must win over the upstream utilities/ copy.
    _write(stage / "ErhaiTouchKeyboard/build/install/Library/Input Methods/ErhaiTouchKeyboard.app/Contents/Info.plist",
           _info_plist("org.erhai.inputmethod.touchkeyboard", "7.7.7"))
    _write(stage / "ErhaiTouchKeyboard/build/install/Library/Input Methods/ErhaiTouchKeyboard.app/Contents/MacOS/ErhaiTouchKeyboard",
           b"osk-app", 0o755)
    _write(stage / "ErhaiTouchKeyboard/build/install/usr/local/libexec/erhai-osk", b"osk-bin", 0o755)
    _write(stage / "ErhaiTouchKeyboard/build/install/Library/LaunchAgents/org.erhai.touchkeyboard.plist", b"<plist/>")
    _write(stage / "ErhaiTouchKeyboard/build/install/Library/LaunchAgents/org.erhai.osk.plist", b"<plist/>")
    _write(stage / "utilities/install/Library/Input Methods/ErhaiTouchKeyboard.app/Contents/Info.plist",
           _info_plist("org.erhai.inputmethod.touchkeyboard", "0.1"))
    _write(stage / "zhiyuDsp/build/zhiyu-dsp", b"dsp-bin", 0o755)
    _write(stage / "zhiyuDsp/build/org.foxshuo.zhiyu-dsp.plist", b"<plist/>")
    _write(stage / "zhiyuDsp/zhiyu-dsp.conf", "zhiyu-dsp v4.1\nhwVolume=0.99\n")
    _write(stage / "graphics/TurnipMetal.bundle/Contents/Info.plist",
           plistlib.dumps({"CFBundleShortVersionString": "1"}))
    _write(stage / "graphics/TurnipMetal.bundle/Contents/Resources/compiler.identity", b"turnip-identity")
    # Pad-local updater staged inside userland (normally produced by ci/stage_pad_updater.py).
    _write(stage / "pad-updater/foxshuo-pad-update", "#!/bin/sh\nexec true\n", 0o755)
    _write(stage / "pad-updater/foxshuo/__init__.py", b"")
    _write(stage / "pad-updater/foxshuo/pad_update.py", b"# stub\n")
    _write(stage / "pad-updater/tools/lz4", b"fake-lz4-binary", 0o755)
    _write(stage / "pad-updater/README.txt", "foxshuo-pad-update\n")

    tar_path = root / "userland.tar"
    with tarfile.open(tar_path, "w") as tf:
        for p in sorted(stage.rglob("*")):
            if p.is_file():
                tf.add(p, arcname=p.relative_to(stage).as_posix())
    subprocess.run([ZSTD, "-q", "-f", "-o", str(dist / "zhiyu-prebuilt-userland.tar.zst"), str(tar_path)],
                   check=True)

    def sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    prebuilt = {
        "schema": 1,
        "version": "3.0.0",
        "macos_build": "26C91",
        "commit": "0123456789abcdef0123456789abcdef01234567",
        "packages": {
            "kernel": {"file": "zhiyu-prebuilt-kernel.tar.zst",
                       "bytes": (dist / "zhiyu-prebuilt-kernel.tar.zst").stat().st_size,
                       "sha256": sha(dist / "zhiyu-prebuilt-kernel.tar.zst")},
            "boot": {"file": "zhiyu-prebuilt-boot.tar.zst",
                     "bytes": (dist / "zhiyu-prebuilt-boot.tar.zst").stat().st_size,
                     "sha256": sha(dist / "zhiyu-prebuilt-boot.tar.zst")},
            "userland": {"file": "zhiyu-prebuilt-userland.tar.zst",
                         "bytes": (dist / "zhiyu-prebuilt-userland.tar.zst").stat().st_size,
                         "sha256": sha(dist / "zhiyu-prebuilt-userland.tar.zst")},
        },
    }
    (dist / "prebuilt-manifest.json").write_text(json.dumps(prebuilt, indent=2) + "\n", encoding="utf-8")
    (dist / "PREBUILT-SHA256SUMS").write_text(
        f"{sha(dist / 'installer.img')}  installer.img\n", encoding="utf-8")
    return dist


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@unittest.skipUnless(ZSTD, "zstd CLI not installed")
class PadUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_pad_test_"))
        self.dist = _make_fake_dist(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_builds_packages_and_manifest(self):
        release = self.tmp / "release"
        manifest = pad_update.build_pad_update(
            self.dist, release, repo=REPO, version="3.0.0", tag="v3.0.0",
            commit="0123456789abcdef0123456789abcdef01234567",
        )
        for name in pad_update.PAD_ASSETS:
            self.assertTrue((release / name).is_file(), name)
        self.assertEqual(manifest["release_tag"], "v3.0.0")
        # published_at defaults to an ISO-8601 UTC stamp; summary defaults to a Chinese blurb.
        self.assertRegex(manifest["published_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertIn("小新 GT13", manifest["summary"])
        self.assertIn("v3.0.0", manifest["summary"])
        self.assertEqual(manifest["base_version"], "XiaoxinPad-Pro-GT13-macOS 3.0.0 (0123456789ab)")

        # components[] (array contract)
        comps = {c["name"]: c for c in manifest["components"]}
        self.assertEqual(set(comps), {"foxshuoControl", "foxshuoCamera", "ErhaiTouchKeyboard", "zhiyu-dsp"})
        self.assertEqual(comps["foxshuoControl"]["version"], "9.9.9")
        self.assertEqual(comps["foxshuoCamera"]["version"], "8.8.8")
        self.assertEqual(comps["ErhaiTouchKeyboard"]["version"], "7.7.7")
        self.assertEqual(comps["zhiyu-dsp"]["version"], "4.1")
        self.assertIsInstance(manifest["components"], list)
        for key, name in (("foxshuoControl", "foxshuoControl.app.zip"),
                          ("foxshuoCamera", "foxshuoCamera.app.zip"),
                          ("ErhaiTouchKeyboard", "ErhaiTouchKeyboard.tar.gz"),
                          ("zhiyu-dsp", "zhiyu-dsp.tar.gz")):
            p = release / name
            self.assertEqual(comps[key]["asset"], name)
            self.assertEqual(comps[key]["sha256"], _sha(p.read_bytes()), name)
            self.assertEqual(set(comps[key]), {"name", "version", "asset", "sha256"})

        # configs[] (array contract): zhiyu-dsp.conf + system-settings both ride in foxshuo-defaults.tar.gz
        self.assertIsInstance(manifest["configs"], list)
        configs = {c["name"]: c for c in manifest["configs"]}
        self.assertEqual(set(configs), {"zhiyu-dsp.conf", "system-settings"})
        defaults_path = release / "foxshuo-defaults.tar.gz"
        for name, meta in configs.items():
            self.assertEqual(meta["asset"], "foxshuo-defaults.tar.gz")
            self.assertEqual(meta["sha256"], _sha(defaults_path.read_bytes()), name)
            self.assertEqual(set(meta), {"name", "version", "asset", "sha256"})
        self.assertEqual(configs["zhiyu-dsp.conf"]["version"], "4.1")
        self.assertRegex(configs["system-settings"]["version"], r"^cfg-[0-9a-f]{12}$")
        with tarfile.open(defaults_path, "r:gz") as tf:
            zconf = tf.extractfile("zhiyu-dsp.conf").read()
            settings = tf.extractfile("system-settings").read()
            self.assertIn(b"zhiyu-dsp v4.1", zconf)
            self.assertIn(b"com.apple", settings)
        list_digest = hashlib.sha256(
            b"".join(f"{n}\0{_sha(zconf if n == 'zhiyu-dsp.conf' else settings)}\n".encode("utf-8")
                     for n in sorted(("system-settings", "zhiyu-dsp.conf")))).hexdigest()
        self.assertEqual(configs["system-settings"]["version"], f"cfg-{list_digest[:12]}")

        # pad_updater block points at the runnable updater tarball
        upd = manifest["pad_updater"]
        upd_path = release / "foxshuo-pad-updater.tar.gz"
        self.assertEqual(upd["asset"], "foxshuo-pad-updater.tar.gz")
        self.assertEqual(upd["sha256"], _sha(upd_path.read_bytes()))
        self.assertEqual(upd["bytes"], upd_path.stat().st_size)
        self.assertEqual(upd["version"], "3.0.0")
        with tarfile.open(upd_path, "r:gz") as tf:
            members = {m.name: m for m in tf.getmembers()}
            self.assertEqual(members["foxshuo-pad-update"].mode & 0o777, 0o755)
            self.assertEqual(members["tools/lz4"].mode & 0o777, 0o755)
            self.assertIn("foxshuo/pad_update.py", members)

        # no legacy flat schema keys left behind
        for legacy in ("version", "tag", "commit", "macos_build", "baseline", "defaults", "schema"):
            self.assertNotIn(legacy, manifest)

        # zip keeps the app bundle at the archive root and executable bits
        with zipfile.ZipFile(release / "foxshuoControl.app.zip") as zf:
            names = set(zf.namelist())
            self.assertIn("foxshuoControl.app/Contents/Info.plist", names)
            self.assertIn("foxshuoControl.app/Contents/MacOS/foxshuoControl", names)
            info = zf.getinfo("foxshuoControl.app/Contents/MacOS/foxshuoControl")
            self.assertEqual((info.external_attr >> 16) & 0o111, 0o111)
        with zipfile.ZipFile(release / "foxshuoCamera.app.zip") as zf:
            self.assertIn("foxshuoCamera.app/Contents/MacOS/foxshuoCamera", zf.namelist())

        # tar.gz members are rooted at their Data-volume install paths
        with tarfile.open(release / "ErhaiTouchKeyboard.tar.gz", "r:gz") as tf:
            names = set(tf.getnames())
            self.assertIn("Library/Input Methods/ErhaiTouchKeyboard.app/Contents/Info.plist", names)
            self.assertIn("usr/local/libexec/erhai-osk", names)
            self.assertIn("Library/LaunchAgents/org.erhai.touchkeyboard.plist", names)
            self.assertEqual(tf.getmember("usr/local/libexec/erhai-osk").mode & 0o111, 0o111)
        with tarfile.open(release / "zhiyu-dsp.tar.gz", "r:gz") as tf:
            names = set(tf.getnames())
            self.assertIn("usr/local/bin/zhiyu-dsp", names)
            self.assertEqual(tf.getmember("usr/local/bin/zhiyu-dsp").mode & 0o111, 0o111)

        # whole release output passes the compliance gate (including zip members)
        report = cc.scan_path(release)
        self.assertTrue(report["ok"], report["violations"])
        self.assertTrue((release / "pad-update-manifest.json").is_file())

    def test_deterministic_rebuild(self):
        rel1 = self.tmp / "release1"
        rel2 = self.tmp / "release2"
        for rel in (rel1, rel2):
            pad_update.build_pad_update(self.dist, rel, repo=REPO, version="3.0.0", tag="v3.0.0",
                                        commit="0123456789abcdef0123456789abcdef01234567")
        for name in pad_update.PAD_ASSETS:
            self.assertEqual((rel1 / name).read_bytes(), (rel2 / name).read_bytes(), name)

    def test_compliance_gate_rejects_forbidden_component(self):
        if not ZSTD:
            self.skipTest("zstd CLI not installed")
        # Rebuild the archive with a forbidden vendor firmware blob inside the app bundle.
        stage = self.tmp / "userland-src"
        _write(stage / "foxshuoControl/build/foxshuoControl.app/Contents/Resources/regdb.bin", b"radio")
        tar_path = self.tmp / "bad-userland.tar"
        with tarfile.open(tar_path, "w") as tf:
            for p in sorted(stage.rglob("*")):
                if p.is_file():
                    tf.add(p, arcname=p.relative_to(stage).as_posix())
        subprocess.run([ZSTD, "-q", "-f", "-o", str(self.dist / "zhiyu-prebuilt-userland.tar.zst"), str(tar_path)],
                       check=True)
        with self.assertRaises(pad_update.PadUpdateError) as ctx:
            pad_update.build_pad_update(self.dist, self.tmp / "bad-release", repo=REPO, version="3.0.0")
        self.assertIn("STOCK-FIRMWARE", str(ctx.exception))

    def test_zip_scanning_in_compliance_gate(self):
        zpath = self.tmp / "bad.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("ok/readme.txt", "hello")
            zf.writestr("fw/regdb.bin", "blob")
        report = cc.scan_path(zpath)
        self.assertFalse(report["ok"])
        self.assertIn("STOCK-FIRMWARE", {v["rule"] for v in report["violations"]})


@unittest.skipUnless(SH and Path(SH).exists(), "POSIX sh not available")
class ProjectLinksLocalOverrideTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_links_test_"))
        self.root = self.tmp / "root"
        self.root.mkdir()
        self.list = self.tmp / "relocated"
        self.list.write_text(
            "Applications/foxshuoControl.app\topt/erhai/Applications/New.app\n"
            "Applications/foxshuoCamera.app\topt/erhai/Applications/New.app\n"
            "Applications/Old.app\topt/erhai/Applications/New.app\n"
            "usr/local/bin/zhiyu-dsp\topt/erhai/bin/zhiyu-dsp\n"
            "usr/local/bin/local-tool\topt/erhai/bin/zhiyu-dsp\n",
            encoding="utf-8")
        # Image-backed targets so the cleanup pass keeps links created by the script.
        (self.root / "opt/erhai/Applications/New.app").mkdir(parents=True)
        _write(self.root / "opt/erhai/bin/zhiyu-dsp", b"image-dsp", 0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self):
        return subprocess.run([SH, str(PROJECT_LINKS), str(self.list), str(self.root)],
                              capture_output=True, text=True)

    def _assert_not_nested(self, directory: Path):
        for child in directory.iterdir():
            self.assertFalse(child.is_symlink() and child.name == directory.name,
                             f"nested self-link inside {directory}")

    def test_keeps_real_files_dirs_and_foreign_links(self):
        real_dir = self.root / "Applications/foxshuoControl.app"
        _write(real_dir / "Contents/Info.plist", b"local-control")
        local_link = self.root / "Applications/foxshuoCamera.app"
        local_link.symlink_to("/Users/local/Updates/foxshuoCamera.app")
        old_link = self.root / "Applications/Old.app"
        old_link.symlink_to("/opt/erhai/Applications/Old.app")
        real_bin = self.root / "usr/local/bin/local-tool"
        _write(real_bin, b"local-tool", 0o755)

        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        self.assertTrue(real_dir.is_dir() and not real_dir.is_symlink())
        self.assertEqual((real_dir / "Contents/Info.plist").read_bytes(), b"local-control")
        self._assert_not_nested(real_dir)
        self.assertTrue(local_link.is_symlink())
        self.assertEqual(os.readlink(local_link), "/Users/local/Updates/foxshuoCamera.app")
        # An image-owned old link is still updated to the new image target.
        self.assertTrue(old_link.is_symlink())
        self.assertEqual(os.readlink(old_link), "/opt/erhai/Applications/New.app")
        self.assertTrue(real_bin.is_file() and not real_bin.is_symlink())
        self.assertEqual(real_bin.read_bytes(), b"local-tool")
        # Missing entries still get their image links.
        new_bin = self.root / "usr/local/bin/zhiyu-dsp"
        self.assertTrue(new_bin.is_symlink())
        self.assertEqual(os.readlink(new_bin), "/opt/erhai/bin/zhiyu-dsp")
        self.assertIn("kept local override /Applications/foxshuoControl.app", proc.stdout)
        self.assertIn("kept local override /Applications/foxshuoCamera.app", proc.stdout)
        self.assertIn("kept local override /usr/local/bin/local-tool", proc.stdout)

    def test_marker_directory_skips_overwrites(self):
        marker = self.root / "private/var/db/foxshuo-local-overrides"
        marker.mkdir(parents=True)
        existing = self.root / "Applications/Old.app"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.symlink_to("/opt/erhai/Applications/Old.app")
        real_dir = self.root / "Applications/foxshuoControl.app"
        _write(real_dir / "keep.txt", b"keep")

        # A dangling image link must survive too: the marker also suppresses the cleanup pass.
        dangling = self.root / "Applications/Dangling.app"
        dangling.symlink_to("/opt/erhai/Applications/Gone.app")

        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("local overrides marker", proc.stdout)
        self.assertTrue(existing.is_symlink())
        self.assertEqual(os.readlink(existing), "/opt/erhai/Applications/Old.app")
        self.assertTrue(dangling.is_symlink())
        self.assertEqual(os.readlink(dangling), "/opt/erhai/Applications/Gone.app")
        self.assertEqual((real_dir / "keep.txt").read_bytes(), b"keep")
        # Truly missing entries still get their normal image link.
        self.assertTrue((self.root / "Applications/foxshuoCamera.app").is_symlink())
        self.assertTrue((self.root / "usr/local/bin/zhiyu-dsp").is_symlink())

    def test_marker_directory_protects_only_marked_components(self):
        marker = self.root / "private/var/db/foxshuo-local-overrides"
        marker.mkdir(parents=True)
        # component marker by app short name: foxshuoControl.app is locally owned (a real directory)
        _write(marker / "foxshuoControl.app", b"", 0o644)
        real_dir = self.root / "Applications/foxshuoControl.app"
        _write(real_dir / "Contents/Info.plist", b"local-control")
        # Old image-owned symlink for an unmarked component must still be retargeted
        old_link = self.root / "Applications/Old.app"
        old_link.parent.mkdir(parents=True, exist_ok=True)
        old_link.symlink_to("/opt/erhai/Applications/Old.app")
        # Marked component with an old image symlink: stays untouched (no overwrite)
        cam_link = self.root / "Applications/foxshuoCamera.app"
        _write(marker / "foxshuoCamera", b"", 0o644)
        cam_link.symlink_to("/opt/erhai/Applications/Old.app")
        # Unmarked real file still kept as a local override
        real_bin = self.root / "usr/local/bin/local-tool"
        _write(real_bin, b"local-tool", 0o755)

        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((real_dir / "Contents/Info.plist").read_bytes(), b"local-control")
        self._assert_not_nested(real_dir)
        self.assertTrue(cam_link.is_symlink())
        self.assertEqual(os.readlink(cam_link), "/opt/erhai/Applications/Old.app")
        self.assertTrue(old_link.is_symlink())
        self.assertEqual(os.readlink(old_link), "/opt/erhai/Applications/New.app")
        self.assertEqual(real_bin.read_bytes(), b"local-tool")
        self.assertIn("kept local override /Applications/foxshuoControl.app", proc.stdout)
        self.assertIn("kept local override /Applications/foxshuoCamera.app", proc.stdout)

    def test_marker_directory_cleanup_skips_marked_entry(self):
        marker = self.root / "private/var/db/foxshuo-local-overrides"
        marker.mkdir(parents=True)
        _write(marker / "foxshuoControl.app", b"", 0o644)
        # A marked entry whose symlink points at a missing image target must not be cleaned up
        marked_dangling = self.root / "Applications/foxshuoControl.app"
        marked_dangling.parent.mkdir(parents=True, exist_ok=True)
        marked_dangling.symlink_to("/opt/erhai/Applications/Missing.app")
        unmarked_dangling = self.root / "Applications/Gone.app"
        unmarked_dangling.symlink_to("/opt/erhai/Applications/Missing.app")

        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(marked_dangling.is_symlink())
        self.assertFalse(unmarked_dangling.is_symlink() or unmarked_dangling.exists())

    def test_no_marker_still_keeps_real_files(self):
        real_dir = self.root / "Applications/foxshuoControl.app"
        _write(real_dir / "Contents/Info.plist", b"local-control")
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((real_dir / "Contents/Info.plist").read_bytes(), b"local-control")
        self._assert_not_nested(real_dir)


class PadReleaseWiringTests(unittest.TestCase):
    def test_stage_release_builds_pad_assets_and_workflow_publishes_them(self):
        stage = (REPO / "ci" / "stage-release.sh").read_text(encoding="utf-8")
        for token in ("ci/pad_update.py", "pad-update-manifest.json", "foxshuoControl.app.zip",
                      "foxshuoCamera.app.zip", "ErhaiTouchKeyboard.tar.gz", "zhiyu-dsp.tar.gz",
                      "foxshuo-defaults.tar.gz", "foxshuo-pad-updater.tar.gz", "RELEASE_SUMMARY",
                      "PAD_UPDATE_PUBLISHED_AT", "PAD_UPDATER_LZ4",
                      "zhiyu-prebuilt-kernel.tar.zst", "zhiyu-prebuilt-kexts.tar.zst",
                      "zhiyu-prebuilt-userland.tar.zst", "zhiyu-prebuilt-boot.tar.zst",
                      "PREBUILT-SHA256SUMS", "prebuilt-manifest.json"):
            self.assertIn(token, stage)
        wf = (REPO / ".github" / "workflows" / "prebuilt.yml").read_text(encoding="utf-8")
        stage_release = wf.split("  stage-release:\n")[1].split("  release:\n")[0]
        self.assertIn("RELEASE_TAG:", stage_release)
        self.assertIn("RELEASE_SUMMARY:", stage_release)
        release_job = wf.split("  release:\n")[1]
        for asset in ("pad-update-manifest.json", "foxshuoControl.app.zip", "foxshuoCamera.app.zip",
                      "ErhaiTouchKeyboard.tar.gz", "zhiyu-dsp.tar.gz", "foxshuo-defaults.tar.gz",
                      "foxshuo-pad-updater.tar.gz", "PREBUILT-SHA256SUMS", "prebuilt-manifest.json",
                      "zhiyu-prebuilt-*.tar.zst"):
            self.assertIn(asset, release_job)
        self.assertIn("out/release-archives", release_job)
        self.assertIn("gh release upload", release_job)


if __name__ == "__main__":
    unittest.main()
