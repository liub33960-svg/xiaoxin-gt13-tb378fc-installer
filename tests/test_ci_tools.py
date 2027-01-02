# SPDX-License-Identifier: BSD-2-Clause-Patent
"""CI tooling tests: devkit key helper, compliance gate, deterministic prebuilt packaging."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
CI = V2 / "ci"
sys.path.insert(0, str(CI))

import compliance_check as cc  # noqa: E402
import host_tools as ht  # noqa: E402
import package_prebuilt as pp  # noqa: E402

HAVE_ZSTD = bool(shutil.which("zstd"))
HAVE_LZ4 = bool(shutil.which("lz4"))


def make_stage(root: Path) -> Path:
    stage = root / "stage"
    (stage / "kernel").mkdir(parents=True)
    (stage / "kernel" / "kernel.macho").write_bytes(b"\xcf\xfa\xed\xfe" + b"K" * 128)
    nk = stage / "kexts" / "native-kexts"
    nk.mkdir(parents=True)
    for name in ("KextA", "KextB", "KextC"):
        (nk / name).write_bytes(b"O" * 64)          # object without extension (upstream layout)
        (nk / (name + ".json")).write_text(json.dumps({"name": name}))
    (nk / "KextB.o").write_bytes(b"O" * 64)          # alternative .o naming also accepted
    (nk / "Unlinked.json").write_text("{}")           # descriptor without object -> reported, not counted
    (stage / "userland" / "TurnipMetal").mkdir(parents=True)
    (stage / "userland" / "TurnipMetal" / "libvulkan.dylib").write_bytes(b"V" * 32)
    (stage / "userland" / "host-tools").mkdir()
    (stage / "userland" / "host-tools" / "mkapfs").write_bytes(b"#!/bin/sh\n")
    boot = stage / "boot"
    boot.mkdir(parents=True)
    for name, data in {
        "stage0_bento_zhiyu.bin": b"\x00" * 32, "zhiyu-xnu-shim.bin": b"ARMd" + b"\x00" * 60,
        "zhiyu.hw.dtb": b"\xd0\x0d\xfe\xed" + b"\x00" * 32, "avbtool.py": b"# avbtool\n",
        "avb_testkey_rsa4096.pem": b"-----BEGIN PRIVATE KEY-----\n",
        "menu_macos.rgb565": b"M" * 64, "menu_android.rgb565": b"A" * 64,
    }.items():
        (boot / name).write_bytes(data)
    return stage


class KeysTests(unittest.TestCase):
    def test_keys_from_pins(self):
        proc = subprocess.run([sys.executable, str(CI / "keys.py")], capture_output=True, text=True, check=True)
        vals = dict(line.split("=", 1) for line in proc.stdout.strip().splitlines())
        self.assertEqual(vals["ios_dir"], "iPhoneOS26.5.sdk")
        self.assertEqual(vals["kdk_key"], "zhiyu-devkit-kdk-26.5.2-25F84-v1")
        self.assertEqual(len(vals["kdk_sha"]), 64)
        self.assertTrue(vals["ios_key"].startswith("zhiyu-devkit-ios-"))
        proc = subprocess.run([sys.executable, str(CI / "keys.py"), "--get", "macos_dir"],
                              capture_output=True, text=True, check=True)
        self.assertEqual(proc.stdout.strip(), "MacOSX26.1.sdk")


class ComplianceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_ci_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_clean_stage_passes(self):
        report = cc.scan_path(make_stage(self.tmp))
        self.assertTrue(report["ok"], report["violations"])

    def test_forbidden_names_by_rule(self):
        cases = {
            "lib/regdb.bin": "STOCK-FIRMWARE",
            "lib/amss20.bin": "STOCK-FIRMWARE",
            "lib/gen80000_zap.mbn": "STOCK-FIRMWARE",
            "lib/vpu35_4v.mbn": "STOCK-FIRMWARE",
            "lib/sm8750-sensors.pack": "STOCK-FIRMWARE",
            "fw/adsp.mdt": "STOCK-FIRMWARE",
            "icu/iPhoneOS26.5.sdk/SDKSettings.json": "APPLE-SDK-FILE",
            "img/foo.dmg": "APPLE-OS-IMAGE",
            "img/foo.ipsw": "APPLE-OS-IMAGE",
            "img/kernelcache.release.mac17j": "KERNELCACHE",
            "img/dyld_shared_cache_arm64e": "KERNELCACHE",
            "id/IDENTITY.BIN": "IDENTITY",
            "id/persist.img": "IDENTITY",
        }
        for name, rule in cases.items():
            rules = [v["rule"] for v in cc.check_name(name)]
            self.assertIn(rule, rules, f"{name}: {rules}")

    def test_allowed_names(self):
        for name in ("menu_macos.rgb565", "menu_android.rgb565", "avb_testkey_rsa4096.pem",
                     "avbtool.py", "stage0_bento_zhiyu.bin", "kernel.macho", "native-kexts/ErhaiAdsp"):
            self.assertEqual(cc.check_name(name), [], name)

    def test_content_build_path_and_forbidden_text(self):
        self.assertTrue(cc.check_content("x.bin", b"/Users/alice/projects/zhiyu/file"))
        self.assertTrue(cc.check_content("x", b"prefix /home/runner/work/repo/x suffix"))
        self.assertEqual(cc.check_content("x", b"/user/home/not-a-home-path"), [])
        self.assertEqual(cc.check_content("x", b"/Users/"), [])  # no username after /Users/
        hits = cc.check_content("x", b"my serial is SECRET123", forbidden_text=(b"SECRET123",))
        self.assertEqual([v["rule"] for v in hits], ["FORBIDDEN-TEXT"])

    def test_tree_scan_detects_nested_violation(self):
        stage = make_stage(self.tmp)
        (stage / "userland" / "wifi").mkdir()
        (stage / "userland" / "wifi" / "bdwlan.elf").write_bytes(b"\x7fELF" + b"\x00" * 16)
        report = cc.scan_path(stage)
        self.assertFalse(report["ok"])
        self.assertEqual({v["rule"] for v in report["violations"]}, {"STOCK-FIRMWARE"})

    def test_dir_named_like_sdk_flagged(self):
        (self.tmp / "MacOSX26.1.sdk").mkdir()
        (self.tmp / "MacOSX26.1.sdk" / "x").write_bytes(b"1")
        report = cc.scan_path(self.tmp)
        self.assertFalse(report["ok"])
        self.assertTrue(any(v["rule"] == "APPLE-SDK-FILE" for v in report["violations"]))

    @unittest.skipUnless(HAVE_ZSTD, "zstd CLI not installed")
    def test_tar_and_tar_zst_scan(self):
        stage = make_stage(self.tmp)
        tar = self.tmp / "clean.tar"
        with __import__("tarfile").open(tar, "w") as tf:
            tf.add(stage / "kernel" / "kernel.macho", arcname="kernel.macho")
        self.assertTrue(cc.scan_tar(tar)["ok"])
        zst = self.tmp / "clean.tar.zst"
        with open(tar, "rb") as src, open(zst, "wb") as dst:
            subprocess.run(["zstd", "-q", "-T0", "-c"], stdin=src, stdout=dst, check=True)
        self.assertTrue(cc.scan_tar(zst)["ok"], cc.scan_tar(zst)["violations"])
        # a forbidden member inside the archive is caught without extracting
        bad = self.tmp / "bad.tar"
        with __import__("tarfile").open(bad, "w") as tf:
            tf.add(stage / "kernel" / "kernel.macho", arcname="ok/kernel.macho")
            info = __import__("tarfile").TarInfo("fw/regdb.bin")
            info.size = 4
            tf.addfile(info, __import__("io").BytesIO(b"data"))
        report = cc.scan_tar(bad)
        self.assertFalse(report["ok"])
        self.assertEqual(report["violations"][0]["rule"], "STOCK-FIRMWARE")

    def test_pycache_and_pyc_are_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "__pycache__"
            cache.mkdir()
            # a .pyc embeds the build host's absolute source path -> must NOT trip BUILD-PATH
            (cache / "mod.cpython-313.pyc").write_bytes(b"\xcb\r\r\n" + b"/Users/someone/proj/mod.py\x00")
            (root / "loose.pyc").write_bytes(b"/Users/someone/proj/other.py")
            res = cc.scan_tree(root)
            self.assertTrue(res["ok"], res["violations"])
            self.assertEqual(res["files"], 0)
            # the same text in a real file is still a violation
            (root / "notes.txt").write_text("built in /Users/someone/proj\n")
            res = cc.scan_tree(root)
            self.assertFalse(res["ok"])
            self.assertEqual([v["rule"] for v in res["violations"]], ["BUILD-PATH"])

    def test_pycache_inside_tar_is_ignored(self):
        import io as _io, tarfile as _tarfile
        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / "pkg.tar"
            with _tarfile.open(tar_path, "w") as tf:
                for name, data in (("pkg/__pycache__/x.pyc", b"/Users/me/x.py"), ("pkg/mod.py", b"print(1)\n")):
                    info = _tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, _io.BytesIO(data))
            res = cc.scan_path(tar_path)
            self.assertTrue(res["ok"], res["violations"])
            self.assertEqual(res["files"], 1)

    def test_real_files_pass(self):
        # our own tooling / key / board resources are clean
        for rel in ("resources", "ci", "pins", "installer-build", "src"):
            report = cc.scan_path(V2 / rel)
            self.assertTrue(report["ok"], f"{rel}: {report['violations'][:3]}")

    def test_cli_exit_codes(self):
        stage = make_stage(self.tmp)
        proc = subprocess.run([sys.executable, str(CI / "compliance_check.py"), str(stage)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        (stage / "userland" / "x.mbn").write_bytes(b"1")
        proc = subprocess.run([sys.executable, str(CI / "compliance_check.py"), "--json", str(stage)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(json.loads(proc.stdout)["ok"])


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_pkg_test_"))
        self.stage = make_stage(self.tmp)
        self.dist = self.tmp / "dist"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @unittest.skipUnless(HAVE_ZSTD, "zstd CLI not installed")
    def test_package_manifest_sums_and_kext_autocount(self):
        manifest = pp.package(self.stage, self.dist, version="1.2.3", commit="deadbeef")
        self.assertEqual(manifest["kext_count"], 3)  # KextA, KextB, KextC (Unlinked has no object)
        self.assertEqual(manifest["kext_names"], ["KextA", "KextB", "KextC"])
        self.assertEqual(manifest["kext_unlinked_json"], ["Unlinked"])
        self.assertEqual(manifest["kext_descriptors"], 4)
        self.assertEqual(manifest["version"], "1.2.3")
        self.assertEqual(manifest["macos_build"], "26C91")
        for key, name in (("kernel", "zhiyu-prebuilt-kernel.tar.zst"), ("kexts", "zhiyu-prebuilt-kexts.tar.zst"),
                          ("userland", "zhiyu-prebuilt-userland.tar.zst"), ("boot", "zhiyu-prebuilt-boot.tar.zst")):
            p = self.dist / name
            self.assertTrue(p.is_file(), name)
            self.assertEqual(manifest["packages"][key]["file"], name)
            self.assertEqual(manifest["packages"][key]["sha256"], hashlib.sha256(p.read_bytes()).hexdigest())
            self.assertEqual(manifest["packages"][key]["bytes"], p.stat().st_size)
        entries = dict((n, d) for d, n in pp.parse_sums(self.dist / "PREBUILT-SHA256SUMS"))
        self.assertEqual(set(entries), {m["file"] for m in manifest["packages"].values()} |
                         {"prebuilt-manifest.json"})
        self.assertTrue(pp.selfcheck(self.dist)["ok"])

    @unittest.skipUnless(HAVE_ZSTD, "zstd CLI not installed")
    def test_deterministic_rebuild(self):
        pp.package(self.stage, self.dist, version="1.2.3", commit="deadbeef")
        dist2 = self.tmp / "dist2"
        pp.package(self.stage, dist2, version="1.2.3", commit="deadbeef")
        for name in ("zhiyu-prebuilt-kernel.tar.zst", "zhiyu-prebuilt-kexts.tar.zst",
                     "zhiyu-prebuilt-userland.tar.zst", "zhiyu-prebuilt-boot.tar.zst",
                     "prebuilt-manifest.json", "PREBUILT-SHA256SUMS"):
            self.assertEqual((self.dist / name).read_bytes(), (dist2 / name).read_bytes(), name)

    @unittest.skipUnless(HAVE_ZSTD, "zstd CLI not installed")
    def test_archive_contents_and_mtime(self):
        pp.package(self.stage, self.dist, version="1.2.3", commit="x")
        import tarfile
        with tempfile.TemporaryDirectory() as td:
            tar = Path(td) / "k.tar"
            with open(self.dist / "zhiyu-prebuilt-kexts.tar.zst", "rb") as src, open(tar, "wb") as dst:
                subprocess.run(["zstd", "-dc"], stdin=src, stdout=dst, check=True)
            with tarfile.open(tar) as tf:
                names = tf.getnames()
                self.assertIn("native-kexts/KextA", names)
                self.assertIn("native-kexts/KextA.json", names)
                member = tf.getmember("native-kexts/KextA")
                self.assertEqual(member.mtime, pp.DEFAULT_EPOCH)
                self.assertEqual((member.uid, member.gid, member.uname, member.gname), (0, 0, "", ""))

    @unittest.skipUnless(HAVE_ZSTD, "zstd CLI not installed")
    def test_compliance_blocks_forbidden_stage_file(self):
        (self.stage / "userland" / "wifi").mkdir()
        (self.stage / "userland" / "wifi" / "regdb.bin").write_bytes(b"firmware")
        with self.assertRaises(pp.PackageError) as ctx:
            pp.package(self.stage, self.dist, version="1.2.3")
        self.assertIn("STOCK-FIRMWARE", str(ctx.exception))

    @unittest.skipUnless(HAVE_ZSTD, "zstd CLI not installed")
    def test_missing_required_entry_rejected(self):
        (self.stage / "boot" / "stage0_bento_zhiyu.bin").unlink()
        with self.assertRaises(pp.PackageError):
            pp.package(self.stage, self.dist, version="1.2.3")

    @unittest.skipUnless(HAVE_ZSTD, "zstd CLI not installed")
    def test_append_installer_and_selfcheck_tamper(self):
        pp.package(self.stage, self.dist, version="1.2.3")
        embedded = pp.embed_sums_text(self.dist)
        self.assertNotIn("installer.img", embedded)
        (self.dist / "installer.img").write_bytes(b"I" * 4096)
        pp.append_installer(self.dist, self.dist / "installer.img")
        pp.append_installer(self.dist, self.dist / "installer.img")  # idempotent
        entries = pp.parse_sums(self.dist / "PREBUILT-SHA256SUMS")
        self.assertEqual([n for _d, n in entries].count("installer.img"), 1)
        self.assertTrue(pp.selfcheck(self.dist)["ok"])
        self.assertEqual(pp.embed_sums_text(self.dist), embedded)  # installer line stays out of embeds
        # tampering with an archive is detected by selfcheck
        with open(self.dist / "zhiyu-prebuilt-boot.tar.zst", "ab") as fh:
            fh.write(b"\x00")
        report = pp.selfcheck(self.dist)
        self.assertFalse(report["ok"])
        self.assertTrue(any("sha256 mismatch" in p for p in report["problems"]))


class PythonEmbedTests(unittest.TestCase):
    """Windows zero-install route: pinned official python-embed + release staging."""

    def test_lock_is_well_formed(self):
        import tomllib
        lock = tomllib.loads((V2 / "pins" / "python-embed.lock.toml").read_text(encoding="utf-8"))
        pe = lock["python_embed"]
        self.assertRegex(pe["version"], r"^3\.\d+\.\d+$")
        self.assertTrue(pe["url"].endswith("/" + pe["filename"]))
        self.assertEqual(len(pe["sha256"]), 64)
        int(pe["sha256"], 16)
        self.assertGreater(pe["size"], 5_000_000)
        self.assertIn("..\\installer", pe["pth"])
        self.assertTrue(pe["filename"].endswith("-embed-amd64.zip"))

    def test_scripts_syntax_and_contract(self):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        fetch = CI / "fetch-python-embed.sh"
        stage = CI / "stage-release.sh"
        for script in (fetch, stage):
            proc = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{script.name}: {proc.stderr}")
        fetch_text = fetch.read_text(encoding="utf-8")
        for needle in ("pins/python-embed.lock.toml", "sha256 mismatch", "python312._pth", "python.exe"):
            self.assertIn(needle, fetch_text)
        self.assertNotIn("unzip", fetch_text.replace("unpack", ""))  # pure python zip extraction
        stage_text = stage.read_text(encoding="utf-8")
        for needle in ("install.sh", "install.cmd", "installer/foxshuo", "fetch-python-embed.sh",
                       "compliance_check.py", "python312._pth"):
            self.assertIn(needle, stage_text)
        # the release bundle must never ship a flash command
        self.assertNotIn("fastboot flash", stage_text)

    def test_fetch_rejects_tampered_archive_without_network(self):
        """Verify the size/SHA-256 gate trips before anything is written to the release dir."""
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            cache.mkdir()
            (cache / "python-3.12.7-embed-amd64.zip").write_bytes(b"not the real archive")
            rel = Path(td) / "rel"
            env = dict(__import__("os").environ, CACHE_DIR=str(cache), RELEASE_DIR=str(rel))
            proc = subprocess.run([bash, str(CI / "fetch-python-embed.sh"), str(rel)],
                                  capture_output=True, text=True, env=env)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("mismatch", (proc.stdout + proc.stderr).lower())
            self.assertFalse((rel / "python-embed").exists(), "nothing may be unpacked from a bad archive")


class WorkflowYamlTests(unittest.TestCase):
    def test_workflows_parse_and_expected_jobs_exist(self):
        try:
            import yaml  # type: ignore
        except Exception:
            self.skipTest("PyYAML not installed")
        for name, jobs in (("prebuilt.yml", {"devkit-check", "devkit-extract", "devkit-extract-linux",
                                             "swift-apps", "host-tools", "host-tools-macos",
                                             "build-prebuilt", "build-installer", "stage-release", "release"}),
                           ("installer.yml", {"matrix-plan", "unit-tests", "host-dry-run",
                                              "windows-entry-check"})):
            data = yaml.safe_load((V2 / ".github" / "workflows" / name).read_text())
            self.assertTrue(jobs.issubset(set(data["jobs"])), f"{name}: {sorted(data['jobs'])}")
        # the private devkit cache must never be uploaded as an artifact
        text = (V2 / ".github" / "workflows" / "prebuilt.yml").read_text()
        self.assertNotIn("upload-artifact", text.split("devkit-extract:")[1].split("swift-apps:")[0])
        # ubuntu-24.04 only by default: all macOS jobs are gated on the manual run_macos_jobs input
        wf = (V2 / ".github" / "workflows" / "prebuilt.yml").read_text(encoding="utf-8")
        for job, next_job, gate in (
                ("swift-apps", "host-tools",
                 "if: github.event_name == 'workflow_dispatch' && inputs.run_macos_jobs == true"),
                ("devkit-extract", "devkit-extract-linux",
                 "if: needs.devkit-check.outputs.need_any == 'true' && "
                 "github.event_name == 'workflow_dispatch' && inputs.run_macos_jobs == true"),
                ("host-tools-macos", "build-prebuilt",
                 "if: github.event_name == 'workflow_dispatch' && inputs.run_macos_jobs == true")):
            block = wf.split(f"\n  {job}:\n")[1].split(f"\n  {next_job}:\n")[0]
            self.assertIn(gate, block, job)
            self.assertIn("inputs.run_macos_jobs == true", block, job)
        linux_extract = wf.split("\n  devkit-extract-linux:\n")[1].split("\n  swift-apps:\n")[0]
        self.assertIn("runs-on: ubuntu-24.04", linux_extract)
        self.assertIn("DEVKIT_ARCHIVE_URL: ${{ secrets.DEVKIT_ARCHIVE_URL }}", linux_extract)
        self.assertIn("PRIVATE_ASSET_TOKEN: ${{ secrets.PRIVATE_ASSET_TOKEN }}", linux_extract)
        self.assertNotIn("macos-", linux_extract)
        host_linux = wf.split("\n  host-tools:\n")[1].split("\n  host-tools-macos:\n")[0]
        self.assertIn("runs-on: ubuntu-24.04", host_linux)
        self.assertIn("--platform linux-x86_64", host_linux)
        self.assertIn("name: host-tools-linux-x86_64", host_linux)
        build_pre = wf.split("\n  build-prebuilt:\n")[1].split("\n  build-installer:\n")[0]
        self.assertIn("needs: [devkit-check, devkit-extract, devkit-extract-linux, swift-apps, host-tools, host-tools-macos]", build_pre)
        self.assertIn("needs.host-tools.result == 'success'", build_pre)
        self.assertIn("needs.host-tools-macos.result == 'success'", build_pre)
        self.assertIn("MAC_BUNDLE_URL: ${{ secrets.MAC_BUNDLE_URL }}", build_pre)
        self.assertIn("BUILD_EXTRAS_URL: ${{ secrets.BUILD_EXTRAS_URL }}", build_pre)
        self.assertIn("ci/build-mac-bundle.sh", build_pre)
        self.assertIn("ci/pack-build-extras.sh", build_pre)
        self.assertIn("name: host-tools-linux-x86_64", build_pre)
        # installer.yml: default ubuntu only, macOS only via workflow_dispatch switch
        inst = (V2 / ".github" / "workflows" / "installer.yml").read_text(encoding="utf-8")
        self.assertIn("os: ${{ fromJSON(needs.matrix-plan.outputs.os_json) }}", inst)
        self.assertIn("run_macos_jobs", inst)
        self.assertIn('os_json=["ubuntu-24.04"]', inst)
        self.assertNotIn("os: [ubuntu-24.04, macos-15]", inst)


class BuildPrebuiltInterfaceTests(unittest.TestCase):
    """ci/build-prebuilt.sh must speak the REAL voiddel_26c91 tools/build interface (no guessed targets)."""

    SCRIPT = CI / "build-prebuilt.sh"
    UPSTREAM = V2.parent / "voiddel_26c91"

    def _code_lines(self):
        return [ln for ln in self.SCRIPT.read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")]

    def test_only_real_upstream_prebuilt_entry_is_invoked(self):
        code = "\n".join(self._code_lines())
        self.assertIn('python3 tools/build prebuilt --inputs "$INPUTS" --output "$BUILD" --dist "$UPSTREAM_DIST"',
                      code)
        # zhiyu builds run the upstream target in FOXSHUO_ZHIYU_SOURCES_ONLY=1 mode (commit 6fb2e69):
        # it skips the OnePlus-only firmware/DTB/krunkit/upstream installer-build steps
        self.assertIn('FOXSHUO_ZHIYU_SOURCES_ONLY=1 python3 tools/build prebuilt --inputs "$INPUTS" '
                      '--output "$BUILD" --dist "$UPSTREAM_DIST"', code)
        # every other tools/build target must be absent (drivers does not exist; boot/wifi/rotate/
        # desktop/collection require Apple's 13 GiB desktop kernelcache)
        import re
        called = re.findall(r"python3 tools/build\s+([a-z][a-z-]*)", code)
        self.assertEqual(sorted(set(called)), ["prebuilt"])
        for forbidden in ("tools/build drivers", "tools/build boot", "tools/build wifi",
                          "tools/build rotate", "tools/build collection"):
            self.assertNotIn(forbidden, code)
        if (self.UPSTREAM / "tools" / "build").is_file():
            upstream = (self.UPSTREAM / "tools" / "build").read_text(encoding="utf-8")
            self.assertIn("'prebuilt'", upstream)
            self.assertIn("if args.target == 'prebuilt':", upstream)

    def test_sources_only_mode_limits_archives_and_stages_optional_krunkit(self):
        """FOXSHUO_ZHIYU_SOURCES_ONLY=1 emits only manifest + staged dirs; krunkit/probes are optional/dropped."""
        code = "\n".join(self._code_lines())
        # log reflects the reduced zhiyu source set (no krunkit/boot parts from upstream in this mode)
        self.assertIn("tools/build prebuilt (zhiyu sources: kernel + KEXT objects + graphics/utilities/wifi/rotate)",
                      code)
        # full erhai-prebuilt-* archives are only required when reusing an existing build
        self.assertIn(
            'if [ "${PREBUILT_SKIP_BUILD:-0}" = "1" ]; then\n'
            "  for archive in erhai-prebuilt-kernel.tar.zst erhai-prebuilt-userland.tar.zst \\\n"
            "                 erhai-prebuilt-boot.tar.zst erhai-prebuilt-host-tools.tar.zst; do\n"
            '    require "$UPSTREAM_DIST/$archive"\n'
            "  done\n"
            "fi",
            code,
        )
        # requirement order: manifest always, archives only in PREBUILT_SKIP_BUILD=1 mode
        manifest_at = code.index('require "$UPSTREAM_DIST/prebuilt-manifest.json"')
        guard_at = code.index('if [ "${PREBUILT_SKIP_BUILD:-0}" = "1" ]; then\n  for archive')
        archive_at = code.index('require "$UPSTREAM_DIST/$archive"')
        self.assertLess(manifest_at, guard_at)
        self.assertLess(guard_at, archive_at)
        # krunkit/install from upstream is optional (may be absent); never `require`d
        self.assertNotIn('require "$BUILD/krunkit/install"', code)
        self.assertIn('if [ -d "$BUILD/krunkit/install" ]; then\n'
                      '  mkdir -p "$STAGE/userland/krunkit/install"\n'
                      '  cp -R "$BUILD/krunkit/install"/. "$STAGE/userland/krunkit/install/"\n'
                      "fi", code)
        # debug probes are dropped from the staged utilities (erhai-metal-probe is a separate product)
        self.assertIn('rm -f "$STAGE/userland/utilities/install/usr/local/bin/erhai-bt-probe"', code)
        self.assertIn('"$STAGE/userland/utilities/install/usr/local/bin/erhai-abi-probe"', code)
        self.assertIn('require "$BUILD/graphics/erhai-metal-probe"', code)
        # busybox-style stage dirs must not pre-create krunkit before the optional copy
        self.assertNotIn('"$STAGE/userland/wifi/install" "$STAGE/userland/rotate/install" '
                         '"$STAGE/userland/krunkit/install"', code)

    def test_staged_paths_match_prebuilt_py_pack_verbatim(self):
        code = "\n".join(self._code_lines())
        real_paths = (
            "$BUILD/builder/out/k27/kernel.macho",
            "$BUILD/native-kexts",
            "$BUILD/persistent-kexts/NativeUfs",
            "$BUILD/graphics/TurnipMetal.bundle",
            "$BUILD/graphics/adreno-firmware",
            "$BUILD/graphics/erhai-metal-probe",
            "$BUILD/utilities/install",
            "$BUILD/wifi/install",
            "$BUILD/rotate/install",
            "$BUILD/krunkit/install",
        )
        for rel in real_paths:
            self.assertIn(rel, code, rel)
        # stale guessed product paths from the old script must be gone
        for stale in ("$BUILD/torch", "$BUILD/dsp", "$BUILD/boot/zhiyu-xnu-shim.bin",
                      "$BUILD/boot/zhiyu.hw.dtb", "$BUILD/stage0_bento_zhiyu.bin",
                      "cp -R \"$BUILD/$sub\"", 'tools/build "$target"'):
            self.assertNotIn(stale, code, stale)
        self.assertIn("wifi/install/Library/Firmware", code)
        # when the upstream tree is present, every staged literal must occur in prebuilt.py itself
        prebuilt = self.UPSTREAM / "tools" / "build-support" / "prebuilt.py"
        if prebuilt.is_file():
            src = prebuilt.read_text(encoding="utf-8")
            for literal in ("builder/out/k27/kernel.macho", "'graphics/TurnipMetal.bundle'",
                            "'graphics/adreno-firmware'", "'graphics/erhai-metal-probe'",
                            "'utilities/install'", "'wifi/install'", "'rotate/install'",
                            "'krunkit/install'", "'native-kexts'", "'persistent-kexts'",
                            "'builtin-kexts'"):
                if literal == "'builtin-kexts'":
                    continue
                self.assertIn(literal, src, literal)
            self.assertIn("'persistent-kexts'", src)

    def test_builds_own_bento_stage0_and_guards_outside_repo_paths(self):
        text = self.SCRIPT.read_text(encoding="utf-8")
        for needle in ("boot/bento", "stage0_bento_zhiyu.c", "--target=aarch64-none-elf",
                       "-fno-pic -fno-pie", "dirs_exist_ok=True" if False else ".text",
                       "1..8192 B", "check_outside_repo", "must be outside REPO_ROOT",
                       "inputs / 'kdk'", "tools/installer-build",
                       "boot-inputs/esp-shim.bin", "boot-inputs/erhai-hw.dtb"):
            self.assertIn(needle, text, needle)
        code = "\n".join(self._code_lines())
        # stage0_bento_zhiyu.bin is produced from source, not copied out of an upstream $BUILD path
        self.assertIn('"$BENTO_WORK/stage0_bento_zhiyu.bin" "$STAGE/boot/stage0_bento_zhiyu.bin"', code)
        self.assertNotIn("tools/build stage0", code)

    def test_requires_private_extra_inputs_before_upstream_build(self):
        """build extras (secrets.BUILD_EXTRAS_URL) must be pre-checked before the long upstream build."""
        text = self.SCRIPT.read_text(encoding="utf-8")
        code = "\n".join(self._code_lines())
        for needle in ("pins/kernel-build.lock.toml", "desktop_collection",
                       "INPUTS/apple/$KC_REL", "firmware/vendor/zhiyu",
                       "! -name README.md", "pack-build-extras.sh", "BUILD_EXTRAS_URL"):
            self.assertIn(needle, text, needle)
        # guards must run before `python3 tools/build prebuilt ...` (fast failure, not 40 min later)
        self.assertLess(code.index("KC_REL="), code.index("python3 tools/build prebuilt"))
        self.assertLess(code.index("INPUTS/apple/$KC_REL"),
                        code.index("python3 tools/build prebuilt"))
        self.assertLess(code.index('"$REPO_ROOT/firmware/vendor/zhiyu"'),
                        code.index("python3 tools/build prebuilt"))
        # upstream `tools/build` already resolves inputs/apple/<build>/<member> itself
        upstream_build = self.UPSTREAM / "tools" / "build"
        if upstream_build.is_file():
            ub = upstream_build.read_text(encoding="utf-8")
            self.assertIn("local = inputs / 'apple' / relative", ub)
            self.assertIn("Path(pin['build']) / member['file']", ub)
        modules = self.UPSTREAM / "boards" / "zhiyu" / "modules.toml"
        if modules.is_file():
            self.assertIn('firmware = "../../firmware/vendor/zhiyu"',
                          modules.read_text(encoding="utf-8"))

    def test_kext_discovery_accepts_upstream_directory_layout(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_kextdir_") as td:
            stage = Path(td) / "kexts"
            nk = stage / "native-kexts"
            (nk / "ErhaiAdsp").mkdir(parents=True)
            (nk / "ErhaiAdsp" / "ErhaiAdsp.o").write_bytes(b"obj")
            (nk / "ErhaiAdsp.json").write_text("{}")
            (nk / "ZhiyuTouch").mkdir()
            (nk / "ZhiyuTouch" / "sub").mkdir()
            (nk / "ZhiyuTouch" / "sub" / "a.o").write_bytes(b"obj")
            (nk / "ZhiyuTouch.json").write_text("{}")
            (nk / "NoObjects.json").write_text("{}")
            pers = stage / "persistent-kexts"
            (pers / "NativeUfs").mkdir(parents=True)
            (pers / "NativeUfs" / "NativeUfs.o").write_bytes(b"obj")
            (pers / "NativeUfs.json").write_text("{}")
            info = pp.discover_kexts(stage)
            self.assertEqual(info["count"], 3)
            self.assertEqual(info["names"], ["ErhaiAdsp", "NativeUfs", "ZhiyuTouch"])
            self.assertEqual(info["unlinked_json"], ["NoObjects"])

    def test_syntax(self):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        for script in ("build-prebuilt.sh", "assemble-publish-repo.sh", "pack-build-extras.sh",
                       "package_prebuilt.py", "extract-vendor-modules.py"):
            if script.endswith(".py"):
                proc = subprocess.run([sys.executable, "-m", "py_compile", str(CI / script)],
                                      capture_output=True, text=True)
            else:
                proc = subprocess.run([bash, "-n", str(CI / script)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{script}: {proc.stderr}")


def _stub_bin(root: Path) -> Path:
    """Fake gh/curl binaries that record argv + GH_TOKEN and materialise the -O/-o output file."""
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        '{ printf "GH"; for a in "$@"; do printf "|%s" "$a"; done;\n'
        '  printf "|TOKEN=%s\\n" "${GH_TOKEN:-}"; } >> "${STUB_LOG:?}"\n'
        'out=""; prev=""; for a in "$@"; do [ "$prev" = "-O" ] && out="$a"; prev="$a"; done\n'
        '[ -n "$out" ] && printf "RELEASE-DATA" > "$out"\n'
        'exit 0\n', encoding="utf-8")
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/usr/bin/env bash\n"
        '{ printf "CURL"; for a in "$@"; do printf "|%s" "$a"; done; printf "\\n"; } >> "${STUB_LOG:?}"\n'
        '[ "${STUB_FAIL:-0}" = "1" ] && exit 22\n'
        'out=""; prev=""; for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done\n'
        '[ -n "$out" ] && printf "CURL-DATA" > "$out"\n'
        'exit 0\n', encoding="utf-8")
    gh.chmod(0o755)
    curl.chmod(0o755)
    return bin_dir


class PrivateAssetDownloadTests(unittest.TestCase):
    """ci/private_download.sh: URL parsing + gh/curl dispatch for private GitHub Release assets."""

    HELPER = CI / "private_download.sh"
    SECRET = "tok-SECRET-do-not-print"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_privdl_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin_dir = _stub_bin(self.tmp)
        self.log = self.tmp / "stub.log"

    def _run(self, script: str, *, token: str | None = None, xtrace: bool = False, fail: bool = False):
        env = {"PATH": str(self.bin_dir) + ":/usr/bin:/bin:/usr/local/bin", "STUB_LOG": str(self.log),
               "HOME": str(self.tmp), "PRIVATE_ASSET_TOKEN": token or "", "STUB_FAIL": "1" if fail else "0"}
        proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
        return proc

    def _head(self, xtrace: bool = False) -> str:
        pre = "set -euo pipefail\n"
        if xtrace:
            pre += "set -x\n"
        return pre + f'. "{self.HELPER}"\n'

    def _calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [line.split("|") for line in self.log.read_text(encoding="utf-8").splitlines() if line]

    def test_url_classification_and_release_parts(self):
        urls = [
            ("https://github.com/acme/private-inputs/releases/download/private-inputs-2027-01/KDK_26.5.2.dmg", "release"),
            ("https://github.com/acme/private-inputs/releases/download/v1/boot_a_278.img", "release"),
            ("https://api.github.com/repos/acme/private-inputs/releases/assets/42", "api"),
            ("https://example.com/kdk.dmg", "plain"),
            ("https://github.com/acme/private-inputs/archive/refs/tags/v1.tar.gz", "plain"),
            ("http://github.com/acme/r/releases/download/t/a", "plain"),
        ]
        script = self._head() + "".join(
            f'printf "%s\\n" "$(private_url_kind {u!r})"\n'.replace("'", '"') for u, _ in urls)
        # build without shell quoting surprises: URLs contain no spaces/quotes
        script = self._head() + "".join(f'printf "kind=%s\\n" "$(private_url_kind {u})"\n' for u, _ in urls)
        script += ('printf "parts=%s\\n" "$(private_release_parts '
                   'https://github.com/acme/private-inputs/releases/download/private-inputs-2027-01/KDK_26.5.2.dmg)"\n')
        script += 'if private_release_parts https://example.com/x >/dev/null; then echo bad; else echo parts_rc=1; fi\n'
        proc = self._run(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kinds = [line.split("=", 1)[1] for line in proc.stdout.splitlines() if line.startswith("kind=")]
        self.assertEqual(kinds, [want for _, want in urls])
        self.assertIn("parts=acme\tprivate-inputs\tprivate-inputs-2027-01\tKDK_26.5.2.dmg", proc.stdout)
        self.assertIn("parts_rc=1", proc.stdout)

    def test_release_url_with_token_uses_gh_release_download(self):
        url = "https://github.com/acme/private-inputs/releases/download/private-inputs-2027-01/boot_a_278.img"
        dest = self.tmp / "boot_a.part"
        proc = self._run(self._head() + f'private_download {url} {dest} 2\n', token=self.SECRET)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self._calls()
        self.assertEqual([c[0] for c in calls], ["GH"])
        self.assertEqual(calls[0][1:11], ["release", "download", "private-inputs-2027-01", "-R",
                                          "acme/private-inputs", "-p", "boot_a_278.img", "-O", str(dest), "--clobber"])
        self.assertIn(f"TOKEN={self.SECRET}", calls[0])
        self.assertEqual(dest.read_bytes(), b"RELEASE-DATA")
        self.assertNotIn(self.SECRET, proc.stdout + proc.stderr)

    def test_api_url_with_token_uses_curl_bearer_octet_stream(self):
        url = "https://api.github.com/repos/acme/private-inputs/releases/assets/42"
        dest = self.tmp / "asset.part"
        proc = self._run(self._head() + f'private_download {url} {dest} 7\n', token=self.SECRET)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self._calls()
        self.assertEqual([c[0] for c in calls], ["CURL"])
        args = calls[0]
        self.assertIn("Authorization: Bearer " + self.SECRET, args)
        self.assertIn("Accept: application/octet-stream", args)
        self.assertIn("-fsSL", args)
        # retry delay from the caller (7) is forwarded to curl
        self.assertEqual(args[args.index("--retry-delay") + 1], "7")
        self.assertEqual(args[args.index("-o") + 1], str(dest))
        self.assertEqual(args[-1], url)
        self.assertEqual(dest.read_bytes(), b"CURL-DATA")
        self.assertNotIn(self.SECRET, proc.stdout + proc.stderr)

    def test_plain_url_with_token_stays_plain_curl_without_auth_header(self):
        url = "https://cdn.example.com/releases/kernel.img"
        dest = self.tmp / "kernel.part"
        proc = self._run(self._head() + f'private_download {url} {dest} 2\n', token=self.SECRET)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self._calls()
        self.assertEqual([c[0] for c in calls], ["CURL"])
        self.assertNotIn("Authorization: Bearer " + self.SECRET, calls[0])
        self.assertFalse(any("application/octet-stream" in a for a in calls[0]))
        self.assertEqual(calls[0][-1], url)
        self.assertEqual(dest.read_bytes(), b"CURL-DATA")

    def test_release_url_without_token_falls_back_to_curl_and_hints_on_failure(self):
        url = "https://github.com/acme/private-inputs/releases/download/t/KDK_26.5.2.dmg"
        dest = self.tmp / "kdk.part"
        proc = self._run(self._head() + f'private_download {url} {dest} 5\nexit 0\n', token="", fail=True)
        calls = self._calls()
        self.assertEqual([c[0] for c in calls], ["CURL"])
        self.assertEqual(calls[0][-1], url)
        self.assertNotIn("Authorization", " ".join(calls[0]))
        self.assertIn("PRIVATE_ASSET_TOKEN", proc.stderr)
        self.assertIn("private GitHub Release", proc.stderr)
        self.assertFalse(dest.exists())

    def test_xtrace_never_leaks_token(self):
        url = "https://github.com/acme/private-inputs/releases/download/t/kdk.dmg"
        dest = self.tmp / "k.part"
        proc = self._run(self._head(xtrace=True) + f'private_download {url} {dest} 2\necho done\n',
                         token=self.SECRET, xtrace=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # the stub recorded the token as GH_TOKEN, but our own trace output must not contain it
        self.assertIn(f"TOKEN={self.SECRET}", self.log.read_text(encoding="utf-8"))
        self.assertNotIn(self.SECRET, proc.stdout)
        self.assertNotIn(self.SECRET, proc.stderr)
        self.assertIn("done", proc.stdout)
        # xtrace is restored after the guarded call
        self.assertIn("+ echo done", proc.stderr)

    def test_scripts_and_workflow_wire_the_token(self):
        fi = (CI / "fetch-installer-inputs.sh").read_text(encoding="utf-8")
        ed = (CI / "devkit" / "extract-devkit.sh").read_text(encoding="utf-8")
        self.assertIn('. "$SCRIPT_DIR/private_download.sh"', fi)
        self.assertIn('. "$SCRIPT_DIR/../private_download.sh"', ed)
        self.assertIn('private_download "$src" "$dest.part" 2', fi)
        self.assertIn('private_download "$KDK_URL" "$dmg" 10', ed)
        self.assertIn('private_download "$DEVKIT_ARCHIVE_URL" "$arc" 5', ed)
        # no bare curl download of the KDK / archive / inputs may remain (comments excluded)
        for text, name in ((fi, "fetch-installer-inputs.sh"), (ed, "extract-devkit.sh")):
            code = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
            self.assertFalse([ln for ln in code if "curl " in ln], name)
        wf = (V2 / ".github" / "workflows" / "prebuilt.yml").read_text(encoding="utf-8")
        devkit = wf.split("  devkit-extract:")[1].split("  swift-apps:")[0]
        inst = wf.split("  build-installer:")[1].split("  stage-release:")[0]
        self.assertIn("PRIVATE_ASSET_TOKEN: ${{ secrets.PRIVATE_ASSET_TOKEN }}", devkit)
        self.assertIn("PRIVATE_ASSET_TOKEN: ${{ secrets.PRIVATE_ASSET_TOKEN }}", inst)
        self.assertIn("PRIVATE_ASSET_TOKEN: ${{ secrets.PRIVATE_ASSET_TOKEN }}", wf.split("  build-installer:")[1])


def _fake_elf() -> bytes:
    data = bytearray(64)
    data[0:4] = b"\x7fELF"
    data[4] = 2   # ELFCLASS64
    data[5] = 1   # little endian
    data[18:20] = (0x3E).to_bytes(2, "little")  # EM_X86_64
    return bytes(data)


def _fake_macho(cpu: int) -> bytes:
    return b"\xcf\xfa\xed\xfe" + cpu.to_bytes(4, "little") + b"\x00" * 56


def _populate_platform(stage: Path, platform: str) -> None:
    stage.mkdir(parents=True, exist_ok=True)
    if platform == "linux-x86_64":
        for name in ("mkapfs", "apfsck", "lzfse", "lz4"):
            (stage / name).write_bytes(_fake_elf())
    elif platform == "darwin-arm64":
        for name in ("lzfse", "lz4"):
            (stage / name).write_bytes(_fake_macho(0x0100000C))
    else:
        for name in ("lzfse", "lz4"):
            (stage / name).write_bytes(_fake_macho(0x01000007))
    (stage / "liblzfse.a").write_bytes(b"!<arch>\n\n")
    (stage / "lzfse.h").write_text("size_t lzfse_decode_buffer(void *, size_t);\n", encoding="utf-8")


def _fake_host_tools_repo(root: Path) -> Path:
    (root / "pins").mkdir(parents=True)
    (root / "pins" / "host-tools.lock.toml").write_text(
        (V2 / "pins" / "host-tools.lock.toml").read_text(encoding="utf-8"), encoding="utf-8")
    for rel in ("image/patches/apfsprogs-root-owner.patch",
                "image/patches/apfsprogs-volume-limit.patch",
                "image/apfs-tools/patches/apfsprogs/0001-apfsck-weird-compressed-metadata.patch"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("--- a/x\n+++ b/x\n", encoding="utf-8")
    return root


class HostToolsTests(unittest.TestCase):
    """pins/host-tools.lock.toml + ci/host_tools.py + ci/build-host-tools.sh + prebuilt.yml wiring."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_hosttools_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_lock_is_well_formed(self):
        import tomllib
        lock = tomllib.loads((V2 / "pins" / "host-tools.lock.toml").read_text(encoding="utf-8"))
        for section in ("apfsprogs", "lzfse", "lz4"):
            entry = lock[section]
            self.assertTrue(entry["git"].startswith("https://github.com/"), section)
            self.assertRegex(entry["commit"], r"^[0-9a-f]{40}$")
        self.assertEqual(len(lock["apfsprogs"]["patches"]), 3)
        # the apfsprogs commit must match the upstream image-tools pin when that tree is available
        upstream_lock = V2.parent / "voiddel_26c91" / "pins" / "image-tools.lock.toml"
        if upstream_lock.is_file():
            upstream = tomllib.loads(upstream_lock.read_text(encoding="utf-8"))
            self.assertEqual(lock["apfsprogs"]["commit"], upstream["apfsprogs"]["commit"])

    def test_manifest_verify_and_tamper(self):
        repo = _fake_host_tools_repo(self.tmp / "repo")
        out = self.tmp / "out"
        for platform in ht.PLATFORMS:
            _populate_platform(out / platform, platform)
            manifest = ht.build_manifest(out / platform, platform, repo_root=repo)
            self.assertEqual(manifest["platform"], platform)
            self.assertEqual(set(manifest["files"]), set(ht.REQUIRED[platform]))
            self.assertIn("lzfse", manifest["pins"])
            if platform == "linux-x86_64":
                self.assertIn("apfsprogs", manifest["pins"])
                self.assertEqual(len(manifest["pins"]["apfsprogs"]["patches"]), 3)
        report = ht.verify(out)
        self.assertTrue(report["ok"], report["problems"])
        proc = subprocess.run([sys.executable, str(CI / "host_tools.py"), "verify", str(out)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("HOST-TOOLS OK", proc.stdout)
        proc = subprocess.run([sys.executable, str(CI / "host_tools.py"), "verify-one",
                               str(out / "darwin-arm64")], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        # tampered bytes -> sha256/size mismatch
        target = out / "darwin-arm64" / "lz4"
        original = target.read_bytes()
        target.write_bytes(original + b"\x00")
        report = ht.verify(out)
        self.assertFalse(report["ok"])
        self.assertTrue(any("darwin-arm64/lz4" in p and ("sha256" in p or "size" in p) for p in report["problems"]))
        target.write_bytes(original)
        self.assertTrue(ht.verify(out)["ok"])

        # wrong architecture in a platform dir is rejected
        target.write_bytes(_fake_elf())
        report = ht.verify(out)
        self.assertFalse(report["ok"])
        self.assertTrue(any("expected macho-arm64" in p for p in report["problems"]))
        target.write_bytes(original)
        self.assertTrue(ht.verify(out)["ok"])

        # an unlisted extra file is flagged
        (out / "linux-x86_64" / "surprise.bin").write_bytes(b"x")
        report = ht.verify(out)
        self.assertFalse(report["ok"])
        self.assertTrue(any("unlisted file" in p for p in report["problems"]))
        (out / "linux-x86_64" / "surprise.bin").unlink()
        self.assertTrue(ht.verify(out)["ok"])

        # missing required tool -> verify fails and manifest refuses to be written
        (out / "linux-x86_64" / "apfsck").unlink()
        self.assertFalse(ht.verify(out)["ok"])
        with self.assertRaises(ht.HostToolsError):
            ht.build_manifest(out / "linux-x86_64", "linux-x86_64", repo_root=repo)

    def test_lock_cli_helpers(self):
        lock = V2 / "pins" / "host-tools.lock.toml"
        proc = subprocess.run([sys.executable, str(CI / "host_tools.py"), "get", str(lock), "lz4", "tag"],
                              capture_output=True, text=True, check=True)
        self.assertEqual(proc.stdout.strip(), "v1.10.0")
        proc = subprocess.run([sys.executable, str(CI / "host_tools.py"), "patches", str(lock), "apfsprogs"],
                              capture_output=True, text=True, check=True)
        self.assertEqual(len(proc.stdout.strip().splitlines()), 3)
        repo = _fake_host_tools_repo(self.tmp / "repo")
        proc = subprocess.run([sys.executable, str(CI / "host_tools.py"), "identity", str(lock), "apfsprogs",
                               str(repo)], capture_output=True, text=True, check=True)
        self.assertRegex(proc.stdout.strip(), r"^[0-9a-f]{64}$")
        with self.assertRaises(ht.HostToolsError):
            ht.lock_value(lock, "lz4", "nope")

    def test_scripts_syntax_and_workflow_wiring(self):
        bash = shutil.which("bash")
        if bash:
            for script in ("build-host-tools.sh", "build-mac-bundle.sh", "assemble-publish-repo.sh",
                           "devkit/extract-devkit.sh", "devkit/verify-cache.sh"):
                proc = subprocess.run([bash, "-n", str(CI / script)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, f"{script}: {proc.stderr}")
        text = (V2 / ".github" / "workflows" / "prebuilt.yml").read_text(encoding="utf-8")
        for needle in ("\n  host-tools:\n",
                       "\n  host-tools-macos:\n",
                       "platform: darwin-arm64", "platform: darwin-x86_64",
                       "bash ci/build-host-tools.sh --platform linux-x86_64",
                       "bash ci/build-host-tools.sh --platform",
                       "name: host-tools-${{ matrix.platform }}",
                       "name: host-tools-linux-x86_64",
                       "needs: [devkit-check, devkit-extract, devkit-extract-linux, swift-apps, host-tools, host-tools-macos]",
                       "needs.host-tools.result == 'success'",
                       "pattern: host-tools-darwin-*",
                       "merge-multiple: true",
                       "python3 ci/host_tools.py verify-one out/host-tools/linux-x86_64",
                       "python3 ci/host_tools.py verify-one \"out/host-tools/$p\"",
                       "bash ci/devkit/extract-devkit.sh",
                       "run_macos_jobs"):
            self.assertIn(needle, text, needle)
        prebuilt = (CI / "build-prebuilt.sh").read_text(encoding="utf-8")
        self.assertIn("out/host-tools", prebuilt)
        self.assertIn('$HOST_TOOLS_DIR/linux-x86_64', prebuilt)
        installer = (V2 / ".github" / "workflows" / "installer.yml").read_text(encoding="utf-8")
        self.assertIn("ci/build-host-tools.sh ci/build-mac-bundle.sh ci/assemble-publish-repo.sh", installer)


class HostToolsPlatformSelectionTests(unittest.TestCase):
    """ci/host_tools.py verify can be limited to a subset (build-prebuilt requires linux-x86_64)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_htsel_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = _fake_host_tools_repo(self.tmp / "repo")

    def test_verify_subset_and_cli(self):
        root = self.tmp / "host-tools"
        _populate_platform(root / "linux-x86_64", "linux-x86_64")
        ht.build_manifest(root / "linux-x86_64", "linux-x86_64", repo_root=self.repo)
        report = ht.verify(root, ["linux-x86_64"])
        self.assertTrue(report["ok"], report)
        self.assertEqual(list(report["platforms"]), ["linux-x86_64"])
        # full verification (default) rightly reports the missing darwin dirs
        self.assertFalse(ht.verify(root)["ok"])
        proc = subprocess.run([sys.executable, str(CI / "host_tools.py"), "verify", str(root),
                               "--platforms", "linux-x86_64"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("HOST-TOOLS OK", proc.stdout)
        with self.assertRaises(ht.HostToolsError):
            ht.verify(root, ["bogus-platform"])
        # once darwin dirs exist, the subset can include them too
        for platform in ("darwin-arm64", "darwin-x86_64"):
            _populate_platform(root / platform, platform)
            ht.build_manifest(root / platform, platform, repo_root=self.repo)
        self.assertTrue(ht.verify(root, ["linux-x86_64", "darwin-arm64", "darwin-x86_64"])["ok"])


class DevkitArchiveModeTests(unittest.TestCase):
    """ci/devkit/extract-devkit.sh on ubuntu without Xcode: restore SDK/KDK from DEVKIT_ARCHIVE_URL."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_devkitarc_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _make_fixture(self):
        arch = self.tmp / "archive"
        shas = {}
        for sdk in ("iPhoneOS26.5.sdk", "MacOSX26.1.sdk"):
            (arch / sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
            (arch / sdk / "System" / "Library" / "Frameworks" / "placeholder.txt").write_text("framework\n")
            payload = json.dumps({"sdk": sdk}).encode()
            (arch / sdk / "SDKSettings.json").write_bytes(payload)
            shas[sdk] = hashlib.sha256(payload).hexdigest()
        for mod in ("CoreEntitlements", "TrustCache", "CodeSignature", "TrustedExecutionMonitor"):
            (arch / "kdk" / mod).mkdir(parents=True)
            (arch / "kdk" / mod / f"{mod}.h").write_text(f"/* {mod} header */\n", encoding="utf-8")
        pin = self.tmp / "devkit.lock.toml"
        pin.write_text(
            "[image]\nbuild_container = \"test\"\n\n"
            '[sdk_ios]\ndirectory = "iPhoneOS26.5.sdk"\n'
            f'settings_sha256 = "{shas["iPhoneOS26.5.sdk"]}"\ncache_key = "k-ios"\n\n'
            '[sdk_macos]\ndirectory = "MacOSX26.1.sdk"\n'
            f'settings_sha256 = "{shas["MacOSX26.1.sdk"]}"\ncache_key = "k-mac"\n\n'
            '[kdk]\nfilename = "test.dmg"\nsha256 = "' + "0" * 64 + '"\ncache_key = "k-kdk"\n',
            encoding="utf-8")
        tar_path = self.tmp / "devkit.tar"
        with tarfile.open(tar_path, "w") as tf:
            for p in sorted(arch.rglob("*")):
                if p.is_file():
                    tf.add(p, arcname=p.relative_to(arch).as_posix())
        zstd = shutil.which("zstd")
        if zstd:
            zst = self.tmp / "devkit.tar.zst"
            subprocess.run([zstd, "-q", "-f", "-o", str(zst), str(tar_path)], check=True)
            return pin, zst
        gz = self.tmp / "devkit.tar.gz"
        with tarfile.open(gz, "w:gz") as tf:
            for p in sorted(arch.rglob("*")):
                if p.is_file():
                    tf.add(p, arcname=p.relative_to(arch).as_posix())
        return pin, gz

    def test_requires_zstd_or_gzip_and_runs_archive_only(self):
        if not shutil.which("bash"):
            self.skipTest("bash not available")
        pin, archive = self._make_fixture()
        out = self.tmp / "inputs"
        env = dict(os.environ, PIN_FILE=str(pin), OUT_DIR=str(out), NEED_IOS="true", NEED_MACOS="true",
                   NEED_KDK="true", DEVKIT_ARCHIVE_ONLY="1", DEVKIT_ARCHIVE_URL=archive.as_uri(),
                   PRIVATE_ASSET_TOKEN="tok-should-not-leak", RUNNER_TEMP=str(self.tmp))
        proc = subprocess.run(["bash", str(CI / "devkit" / "extract-devkit.sh")],
                              capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("iPhoneOS SDK OK", proc.stdout)
        self.assertIn("MacOSX SDK OK", proc.stdout)
        self.assertIn("KDK headers OK", proc.stdout)
        self.assertIn("devkit extraction complete", proc.stdout)
        self.assertTrue((out / "iPhoneOS26.5.sdk" / "SDKSettings.json").is_file())
        self.assertTrue((out / "MacOSX26.1.sdk" / "SDKSettings.json").is_file())
        self.assertTrue((out / "kdk" / "CoreEntitlements" / "CoreEntitlements.h").is_file())
        self.assertTrue((out / "kdk" / "TrustedExecutionMonitor" / "TrustedExecutionMonitor.h").is_file())
        self.assertNotIn(env["PRIVATE_ASSET_TOKEN"], proc.stdout + proc.stderr)

    def test_archive_only_without_url_fails_with_actionable_message(self):
        if not shutil.which("bash"):
            self.skipTest("bash not available")
        pin, _archive = self._make_fixture()
        out = self.tmp / "inputs-missing"
        env = dict(os.environ, PIN_FILE=str(pin), OUT_DIR=str(out), NEED_IOS="true", NEED_MACOS="false",
                   NEED_KDK="false", DEVKIT_ARCHIVE_ONLY="1", DEVKIT_ARCHIVE_URL="",
                   RUNNER_TEMP=str(self.tmp))
        proc = subprocess.run(["bash", str(CI / "devkit" / "extract-devkit.sh")],
                              capture_output=True, text=True, env=env, timeout=120)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("DEVKIT_ARCHIVE_URL", proc.stdout + proc.stderr)
        self.assertIn("run_macos_jobs=true", proc.stdout + proc.stderr)

    def test_script_auto_archive_only_off_darwin_and_portable_sha(self):
        text = (CI / "devkit" / "extract-devkit.sh").read_text(encoding="utf-8")
        self.assertIn('if [ "$(uname -s)" != "Darwin" ]; then', text)
        self.assertIn("sha256sum", text)
        self.assertIn('if [ "$ARCHIVE_ONLY" != "1" ] && [ -n "$KDK_URL" ]; then', text)
        verify = (CI / "devkit" / "verify-cache.sh").read_text(encoding="utf-8")
        self.assertIn("sha256sum", verify)


class MacBundleScriptTests(unittest.TestCase):
    """ci/build-mac-bundle.sh: stage swift-apps + darwin host-tools, checksum and pack."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_macbundle_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _run(self, *args, env_extra=None):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        env = dict(os.environ, **(env_extra or {}))
        return subprocess.run(["bash", str(CI / "build-mac-bundle.sh"), *map(str, args)],
                              capture_output=True, text=True, env=env, timeout=120)

    def test_syntax_and_help(self):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        proc = subprocess.run(["bash", "-n", str(CI / "build-mac-bundle.sh")], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self._run("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--skip-swift-build", proc.stdout)
        self.assertIn("--skip-host-tools-build", proc.stdout)
        self.assertIn("MAC_BUNDLE_URL", proc.stdout)

    def _make_artifacts(self):
        swift = self.tmp / "artifacts" / "swift-apps"
        (swift / "foxshuoControl" / "foxshuoControl.app").mkdir(parents=True)
        (swift / "foxshuoControl" / "foxshuoControl.app" / "Info.plist").write_text("<plist/>\n", encoding="utf-8")
        (swift / "foxshuoControl" / "org.foxshuo.control.plist").write_text("<plist/>\n", encoding="utf-8")
        (swift / "foxshuoCamera" / "foxshuoCamera.app").mkdir(parents=True)
        (swift / "foxshuoCamera" / "foxshuoCamera.app" / "Info.plist").write_text("<plist/>\n", encoding="utf-8")
        (swift / "ErhaiTouchKeyboard" / "ErhaiTouchKeyboard.app").mkdir(parents=True)
        (swift / "ErhaiTouchKeyboard" / "ErhaiTouchKeyboard.app" / "Info.plist").write_text("<plist/>\n", encoding="utf-8")
        (swift / "foxshuoControl" / ".DS_Store").write_text("junk", encoding="utf-8")
        repo = _fake_host_tools_repo(self.tmp / "pinrepo")
        host = self.tmp / "artifacts" / "host-tools"
        for platform in ("darwin-arm64", "darwin-x86_64"):
            _populate_platform(host / platform, platform)
            ht.build_manifest(host / platform, platform, repo_root=repo)
        return swift, host

    @unittest.skipUnless(sys.platform == "darwin", "build-mac-bundle.sh is macOS-only")
    def test_packs_bundle_with_checksums(self):
        zstd = shutil.which("zstd")
        if not zstd:
            self.skipTest("zstd not installed")
        swift, host = self._make_artifacts()
        out = self.tmp / "bundle-out"
        env = {"SWIFT_APPS_OUT": str(swift), "HOST_TOOLS_DIR": str(host)}
        proc = self._run("--skip-swift-build", "--skip-host-tools-build",
                         "--out", out, "--work", self.tmp / "bundle-work", env_extra=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        archive = out / "foxshuo-mac-bundle.tar.zst"
        sha_file = out / "foxshuo-mac-bundle.tar.zst.sha256"
        self.assertTrue(archive.is_file())
        self.assertTrue(sha_file.is_file())
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(sha_file.read_text(encoding="utf-8").strip(), f"{digest}  foxshuo-mac-bundle.tar.zst")
        self.assertIn(digest, proc.stdout)
        # inspect the archive without external tar quirks
        raw = subprocess.run([zstd, "-dc", str(archive)], capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
            names = tf.getnames()
            self.assertIn("./swift-apps/foxshuoControl/foxshuoControl.app/Info.plist", names)
            self.assertIn("./host-tools/darwin-arm64/manifest.json", names)
            self.assertIn("./host-tools/darwin-x86_64/manifest.json", names)
            self.assertIn("./BUNDLE.json", names)
            self.assertIn("./SHA256SUMS", names)
            self.assertFalse(any("linux-x86_64" in n for n in names), "linux host tools must not be bundled")
            self.assertFalse(any(".DS_Store" in n for n in names), ".DS_Store must be stripped")
            try:
                tf.extractall(self.tmp / "extracted", filter="data")
            except TypeError:  # Python < 3.12
                tf.extractall(self.tmp / "extracted")
        root = self.tmp / "extracted"
        meta = json.loads((root / "BUNDLE.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["schema"], 1)
        self.assertEqual(sorted(meta["platforms"]), ["darwin-arm64", "darwin-x86_64"])
        # every file listed in SHA256SUMS must match
        listed = {}
        for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
            digest_line, rel = line.split("  ", 1)
            listed[rel] = digest_line
        self.assertIn("host-tools/darwin-arm64/lzfse", listed)
        self.assertIn("swift-apps/ErhaiTouchKeyboard/ErhaiTouchKeyboard.app/Info.plist", listed)
        for rel, want in listed.items():
            self.assertEqual(hashlib.sha256((root / rel).read_bytes()).hexdigest(), want, rel)
        # extracted darwin host tools pass the same verifier CI runs
        verify = subprocess.run([sys.executable, str(CI / "host_tools.py"), "verify", str(root / "host-tools"),
                                 "--platforms", "darwin-arm64", "darwin-x86_64"], capture_output=True, text=True)
        self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "build-mac-bundle.sh is macOS-only")
    def test_refuses_empty_swift_apps_or_broken_host_tools(self):
        zstd = shutil.which("zstd")
        if not zstd:
            self.skipTest("zstd not installed")
        swift, host = self._make_artifacts()
        empty = self.tmp / "empty-swift"
        empty.mkdir()
        env = {"SWIFT_APPS_OUT": str(empty), "HOST_TOOLS_DIR": str(host)}
        proc = self._run("--skip-swift-build", "--skip-host-tools-build",
                         "--out", self.tmp / "o1", "--work", self.tmp / "w1", env_extra=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("empty", (proc.stdout + proc.stderr).lower())
        # corrupted host tool rejected by verify-one
        (host / "darwin-x86_64" / "lz4").write_bytes(_fake_macho(0x01000007) + b"tampered")
        env = {"SWIFT_APPS_OUT": str(swift), "HOST_TOOLS_DIR": str(host)}
        proc = self._run("--skip-swift-build", "--skip-host-tools-build",
                         "--out", self.tmp / "o2", "--work", self.tmp / "w2", env_extra=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL", proc.stdout + proc.stderr)


class BuildExtrasScriptTests(unittest.TestCase):
    """ci/pack-build-extras.sh + prebuilt.yml staging/cleanup of secrets.BUILD_EXTRAS_URL."""

    SCRIPT = CI / "pack-build-extras.sh"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_extras_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _run(self, *args, env_extra=None):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        env = dict(os.environ, **(env_extra or {}))
        return subprocess.run(["bash", str(self.SCRIPT), *map(str, args)],
                              capture_output=True, text=True, env=env, timeout=180)

    def _fake_tree(self, *, secparti_in_vendor=True, tamper_apple=False, tamper_vendor=False,
                   drop_vendor_file=None):
        stage4 = self.tmp / "stage4"
        source = stage4 / "voiddel_26c91"
        pins = source / "pins"
        pins.mkdir(parents=True, exist_ok=True)
        kc_path = stage4 / "inputs_26c91" / "apple" / "26C91" / "kernelcache.release.mac17j"
        kc_path.parent.mkdir(parents=True, exist_ok=True)
        kc_bytes = b"IM4P" + b"K" * 60
        kc_path.write_bytes(kc_bytes)
        (pins / "kernel-build.lock.toml").write_text(
            '[desktop_collection]\nbuild = "26C91"\nmember = "kernelcache.release.mac17j"\n'
            'sha256 = "' + hashlib.sha256(b"decompressed").hexdigest() + '"\n', encoding="utf-8")
        apple_sha = hashlib.sha256(kc_bytes + (b"X" if tamper_apple else b"")).hexdigest()
        (pins / "apple.lock.toml").write_text(
            '[[member]]\nfile = "kernelcache.release.mac17j"\nsource = "26C91"\n'
            f'sha256 = "{apple_sha}"\nbytes = {len(kc_bytes)}\n', encoding="utf-8")
        vendor = source / "firmware" / "vendor" / "zhiyu"
        pinned = {
            "WCN7860/regdb.bin": b"REGDB" * 4,
            "novatek/novatek_ts_fw.bin": b"NT" * 5,
            "audio/aw882xx_acf.bin": b"AW" * 3,
            "SecParti.cfg": b"SECPARTI" * 2,
        }
        (vendor).mkdir(parents=True, exist_ok=True)
        (vendor / "README.md").write_text("# vendor firmware placeholder\n", encoding="utf-8")
        lock = ['release = "TB378_ZUXOS_2.0.10.278"\n']
        for rel, data in pinned.items():
            # the lock always pins every file; placement/tampering varies by test case
            lock.append(f'[[file]]\npath = "{rel}"\nsize = {len(data)}\n'
                        f'sha256 = "{hashlib.sha256(data).hexdigest()}"')
            if rel == drop_vendor_file:
                continue
            if rel == "SecParti.cfg" and not secparti_in_vendor:
                continue
            target = vendor / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = data + (b"TAMPER" if tamper_vendor else b"")
            target.write_bytes(payload)
        (pins / "vendor-firmware.lock.toml").write_text("\n".join(lock) + "\n", encoding="utf-8")
        if not secparti_in_vendor:
            fb = self.tmp / "repos" / "onepluspad-2pro-macos" / "firmware" / "vendor" / "erhai"
            fb.mkdir(parents=True, exist_ok=True)
            (fb / "SecParti.cfg").write_bytes(pinned["SecParti.cfg"])
        return stage4, source, vendor

    def test_syntax_and_help(self):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        proc = subprocess.run([bash, "-n", str(self.SCRIPT)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.access(self.SCRIPT, os.X_OK), "script should be executable")
        proc = self._run("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for needle in ("--apple-dir", "--vendor-fw", "--out", "BUILD_EXTRAS_URL",
                       "build-extras.tar.zst", "firmware/vendor/zhiyu"):
            self.assertIn(needle, proc.stdout, needle)

    @unittest.skipUnless(HAVE_ZSTD, "zstd CLI not installed")
    def test_packs_extras_archive_with_checksums(self):
        zstd = shutil.which("zstd")
        stage4, source, vendor = self._fake_tree(secparti_in_vendor=False)
        # a non-pinned extra file in the vendor dir is carried along as a regular file; a symlink is
        # dereferenced into file content (never packed as a symlink to a local path)
        (vendor / "extra").mkdir()
        (vendor / "extra" / "note.bin").write_bytes(b"EXTRA")
        (vendor / "extra" / "alias.bin").symlink_to(vendor / "audio" / "aw882xx_acf.bin")
        out = self.tmp / "out"
        proc = self._run("--source", source, "--apple-dir", stage4 / "inputs_26c91" / "apple",
                         "--vendor-fw", vendor, "--out", out)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        # SecParti.cfg was absent from the vendor dir and taken from the verified fallback
        self.assertIn("SecParti.cfg", proc.stdout)
        self.assertIn("matches pin sha256", proc.stdout)
        archive = out / "build-extras.tar.zst"
        sha_file = out / "build-extras.tar.zst.sha256"
        self.assertTrue(archive.is_file())
        self.assertTrue(sha_file.is_file())
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(sha_file.read_text(encoding="utf-8").strip(),
                         f"{digest}  build-extras.tar.zst")
        for needle in (digest, "gh release upload", "BUILD_EXTRAS_URL", "PRIVATE_ASSET_TOKEN"):
            self.assertIn(needle, proc.stdout, needle)
        raw = subprocess.run([zstd, "-dc", str(archive)], capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
            members = {m.name: m for m in tf.getmembers()}
            names = set(members)
            self.assertIn("./apple/26C91/kernelcache.release.mac17j", names)
            self.assertIn("./vendor-fw/WCN7860/regdb.bin", names)
            self.assertIn("./vendor-fw/SecParti.cfg", names)
            self.assertIn("./vendor-fw/extra/note.bin", names)
            self.assertIn("./vendor-fw/extra/alias.bin", names)
            self.assertIn("./EXTRAS.json", names)
            self.assertIn("./SHA256SUMS", names)
            self.assertNotIn("./vendor-fw/README.md", names, "repo placeholder must not be packed")
            self.assertFalse(any(m.issym() or m.islnk() for m in members.values()),
                             "archive must contain only regular files/dirs (no symlinks)")
            try:
                tf.extractall(self.tmp / "extracted", filter="data")
            except TypeError:  # Python < 3.12
                tf.extractall(self.tmp / "extracted")
        root = self.tmp / "extracted"
        self.assertEqual((root / "apple/26C91/kernelcache.release.mac17j").read_bytes(),
                         b"IM4P" + b"K" * 60)
        self.assertEqual((root / "vendor-fw/SecParti.cfg").read_bytes(), b"SECPARTI" * 2)
        self.assertEqual((root / "vendor-fw/extra/alias.bin").read_bytes(), b"AW" * 3)
        meta = json.loads((root / "EXTRAS.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["schema"], 1)
        self.assertEqual(meta["apple"]["path"], "apple/26C91/kernelcache.release.mac17j")
        self.assertEqual(meta["apple"]["bytes"], 64)
        self.assertEqual(meta["vendor_fw"]["path"], "vendor-fw")
        self.assertEqual(meta["vendor_fw"]["pinned"], 4)
        self.assertEqual(meta["vendor_fw"]["files"], 6)  # 4 pinned (incl. fallback) + 2 extras
        listed = {}
        for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
            digest_line, rel = line.split("  ", 1)
            listed[rel] = digest_line
        self.assertIn("apple/26C91/kernelcache.release.mac17j", listed)
        self.assertIn("vendor-fw/SecParti.cfg", listed)
        self.assertIn("EXTRAS.json", listed)
        for rel, want in listed.items():
            self.assertEqual(hashlib.sha256((root / rel).read_bytes()).hexdigest(), want, rel)

    @unittest.skipUnless(HAVE_ZSTD, "zstd CLI not installed")
    def test_rejects_tampered_inputs_and_missing_vendor_files(self):
        # 1. Apple input differs from pins/apple.lock.toml
        stage4, source, vendor = self._fake_tree(tamper_apple=True)
        proc = self._run("--source", source, "--apple-dir", stage4 / "inputs_26c91" / "apple",
                         "--vendor-fw", vendor, "--out", self.tmp / "o1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("differs from pins/apple.lock.toml", proc.stderr)
        # 2. vendor firmware differs from pins/vendor-firmware.lock.toml
        shutil.rmtree(self.tmp / "stage4")
        stage4, source, vendor = self._fake_tree(tamper_vendor=True)
        proc = self._run("--source", source, "--apple-dir", stage4 / "inputs_26c91" / "apple",
                         "--vendor-fw", vendor, "--out", self.tmp / "o2")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("differs from pins/vendor-firmware.lock.toml", proc.stderr)
        # 3. pinned vendor file missing everywhere -> actionable error naming the file
        shutil.rmtree(self.tmp / "stage4")
        stage4, source, vendor = self._fake_tree(secparti_in_vendor=False,
                                                 drop_vendor_file="novatek/novatek_ts_fw.bin")
        proc = self._run("--source", source, "--apple-dir", stage4 / "inputs_26c91" / "apple",
                         "--vendor-fw", vendor, "--out", self.tmp / "o3")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("vendor firmware incomplete", proc.stderr)
        self.assertIn("novatek/novatek_ts_fw.bin", proc.stderr)

    def test_workflow_stages_extras_and_cleans_up_always(self):
        wf = (V2 / ".github" / "workflows" / "prebuilt.yml").read_text(encoding="utf-8")
        build_pre = wf.split("\n  build-prebuilt:\n")[1].split("\n  build-installer:\n")[0]
        for needle in (
                "Restore private build extras (pinned kernelcache + vendor firmware)",
                "BUILD_EXTRAS_URL: ${{ secrets.BUILD_EXTRAS_URL }}",
                "PRIVATE_ASSET_TOKEN: ${{ secrets.PRIVATE_ASSET_TOKEN }}",
                ". ci/private_download.sh",
                'private_download "$BUILD_EXTRAS_URL" out/build-extras/extras.tar.zst 10',
                "sha256sum -c SHA256SUMS",
                'cp -R "$ROOT/apple/." inputs/apple/',
                'cp -R "$ROOT/vendor-fw/." firmware/vendor/zhiyu/',
                "ci/pack-build-extras.sh",
        ):
            self.assertIn(needle, build_pre, needle)
        # the extras are staged before the upstream build and removed by an always() step afterwards
        extras_at = build_pre.index("Restore private build extras")
        build_at = build_pre.index("Build kernel / KEXT objects / userland / boot artifacts")
        clean_header = "- name: Clean Apple devkit and vendor firmware from the runner\n        if: always()"
        clean_at = build_pre.index(clean_header)
        self.assertLess(extras_at, build_at)
        self.assertLess(build_at, clean_at)
        clean = build_pre[clean_at:]
        for needle in ("rm -rf inputs out/build-extras",
                       "find firmware/vendor/zhiyu -mindepth 1 -maxdepth 1 ! -name README.md -exec rm -rf {} +",
                       "firmware/vendor/zhiyu"):
            self.assertIn(needle, clean, needle)
        # vendor firmware / extras are never uploaded as an artifact
        upload = build_pre.split("- name: Upload public prebuilt dist")[1].split("- name:", 1)[0]
        self.assertNotIn("vendor", upload)
        self.assertNotIn("build-extras", upload)
        self.assertNotIn("inputs", upload)


def _write(path: Path, text: str = "x\n", mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def _fake_prebuilt_py() -> str:
    """Minimal tools/build-support/prebuilt.py carrying the exact anchors the overlay patches."""
    return (
        "#!/usr/bin/env python3\n"
        "import json\n"
        "import os\n"
        "from pathlib import Path\n"
        "import runpy\n"
        "\n"
        "MANIFEST_NAME = 'prebuilt-manifest.json'\n"
        "REPO = Path(__file__).resolve().parents[2]\n"
        "\n"
        "\n"
        "def _ensure_source_products(output, inputs, build):\n"
        "    versions = build['driver_versions']()\n"
        "    build['ensure_driver_groups'](output, inputs, versions, versions, persistent=True)\n"
        "    build['firmware'](output, inputs, esp=True)\n"
        "    return versions\n"
        "\n"
        "\n"
        "def pack(output, inputs, dist, build, *, build_missing=True):\n"
        "    if build_missing:\n"
        "        _ensure_source_products(output, inputs, build)\n"
        "    dist.mkdir(parents=True, exist_ok=True)\n"
        "    components = expected_components(build)\n"
        "    return components\n"
    )


def _make_fake_source(root: Path) -> Path:
    src = root / "voiddel_26c91"
    files = {
        # minimal anchor so assemble-publish-repo.sh can apply the 3-line INPUTS/kdk hook
        "tools/build": (
            "#!/usr/bin/env python3\n"
            "import shutil\n"
            "def build_kernel_fresh(output, inputs, *, replace=False):\n"
            "    pc = product_cache_tools()\n"
            "    cache_root = pc['resolve'](inputs)\n"
            "    kdk_key = kernel_kdk_version()\n"
            "    kdk_items = [('kdk', sources / 'out/x12377/kdk')]\n"
            "    kdk_hit = pc['restore_tree'](cache_root, 'kernel-kdk', kdk_key, kdk_items, private=True) is not None\n"
        ),
        "tools/build-support/prebuilt.py": _fake_prebuilt_py(),
        "tools/installer-build": "#!/usr/bin/env python3\n# upstream installer builder kept for tools/build prebuilt\n",
        "boot/adt/board.dtb": "dtb\n",
        "drivers/board/zhiyu/StockFirmware.h": "// clean header\n",
        "image/patches/apfsprogs-root-owner.patch": "--- a/x\n+++ b/x\n",
        "image/patches/apfsprogs-volume-limit.patch": "--- a/x\n+++ b/x\n",
        "image/apfs-tools/patches/apfsprogs/0001-apfsck-weird-compressed-metadata.patch": "--- a/x\n+++ b/x\n",
        "userland/firmware-loader/org.unixnu.adreno-firmware.plist": "<plist/>\n",
        "boards/zhiyu/board.toml": "x = 1\n",
        "pins/upstream.lock.toml": "x = 1\n",
        "LICENSES/MIT.txt": "MIT\n",
        "LICENSE": "license\n",
        "NOTICE": "notice\n",
        # upstream .gitignore without a trailing newline: assembly must still add out/ on its own line
        ".gitignore": "cache/\n__pycache__/",
        "kernel/config/desktop-kc-keep.txt": "symbol\n",
        "kernel/patches/xnu-12377.121.6/series": "sm8750\nplatform\n",
        "kernel/patches/xnu-12377.121.6/platform/armdt-options.patch": "--- a/x\n+++ b/x\n",
        "kernel/patches/xnu-12377.121.6/droidvm/0002-merge-our-port-diff-on-top-of-their-21-patches.patch":
            "--- a/gunyah-linux.mk\n+++ b/gunyah-linux.mk\n",
        "VERSION": "1.2.0\n",
        # open-source UEFI firmware sources/patches (commit 06bb65f): must be copied
        "firmware/boot-manager/ErhaiBootBridge.c": "// boot manager\n",
        "firmware/boot-manager/unixnu-boot-manager.patch": "--- a/x\n+++ b/x\n",
        "firmware/erhai/DiagnosticMemory.c.inc": "// diagnostic memory\n",
        "firmware/erhai/uefi-erhai.patch": "--- a/x\n+++ b/x\n",
        "firmware/diagnostic/Checkpoint.h": "// checkpoint\n",
        "firmware/ufs-loader/EspVolume.c": "// ufs volume\n",
        "firmware/vendor/zhiyu/README.md": "# vendor firmware placeholder\n",
        # vendor firmware binaries that must NEVER be copied into the publish repo:
        "firmware/vendor/zhiyu/Adreno830/gen80000_zap.mbn": "BINARY",
        "firmware/vendor/zhiyu/WCN7860/regdb.bin": "BINARY",
        "firmware/vendor/erhai/SecParti.cfg": "VENDOR-BYTE",
    }
    for rel, text in files.items():
        _write(src / rel, text)
    return src


def _make_fake_overlay(root: Path) -> Path:
    ov = root / "overlay"
    _write(ov / "src/scripts/install.sh", "#!/bin/sh\n", 0o755)
    _write(ov / "src/installer/foxshuo/__init__.py", '__version__ = "9.8.7"\n')
    (ov / "ci").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(CI / "compliance_check.py", ov / "ci" / "compliance_check.py")
    _write(ov / "ci/build-host-tools.sh", "#!/usr/bin/env bash\nset -euo pipefail\n", 0o755)
    _write(ov / "ci/host_tools.py", "# stub\n")
    _write(ov / "installer-build/init", "#!/bin/sh\n", 0o755)
    _write(ov / "resources/boards/tb378fc.toml", "schema = 1\n")
    _write(ov / "pins/devkit.lock.toml", "schema = 1\n")
    _write(ov / "pins/host-tools.lock.toml", "schema = 1\n")
    _write(ov / "tests/test_placeholder.py", "# placeholder\n")
    _write(ov / "docs/README.md", "# docs\n")
    _write(ov / ".github/workflows/prebuilt.yml",
           "name: prebuilt\njobs:\n  host-tools:\n    runs-on: ubuntu-24.04\n")
    return ov


def _make_fake_apps(root: Path, *, include_keyboard: bool = True) -> Path:
    apps = root / "apps-src"
    _write(apps / "foxshuoControl/build_foxshuo_control.sh", "#!/bin/sh\necho ok\n", 0o755)
    _write(apps / "foxshuoControl/foxshuoControl.swift", "// swift\n")
    _write(apps / "foxshuoControl/build/artifact.o", "obj")
    _write(apps / "foxshuoControl/foxshuoControl.app.zip", "zip")
    _write(apps / "foxshuoCamera/build.sh", "#!/bin/sh\necho ok\n", 0o755)
    _write(apps / "foxshuoCamera/main.swift", "// swift\n")
    if include_keyboard:
        _write(apps / "ErhaiTouchKeyboard/build_local.sh", "#!/bin/sh\necho ok\n", 0o755)
        _write(apps / "ErhaiTouchKeyboard/src/osk.c", "// c\n")
    _write(apps / "EldenIcon.swift", "// icon\n")
    return apps


def _make_bento(root: Path) -> Path:
    bento = root / "bento"
    _write(bento / "menu_macos.rgb565", "M" * 32)
    _write(bento / "menu_android.rgb565", "A" * 32)
    _write(bento / "stage0_bento_zhiyu.c", "int stage0_main(void) { return 0; }\n")
    _write_bytes = "\xd0\x0d\xfe\xed" + "\x00" * 16
    (bento / "zhiyu-xnu-shim.bin").write_bytes(b"ARMd" + b"\x00" * 28)
    (bento / "zhiyu.hw.dtb").write_bytes(b"\xd0\x0d\xfe\xed" + b"\x00" * 16)
    return bento


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


class AssemblePublishRepoTests(unittest.TestCase):
    """ci/assemble-publish-repo.sh: overlay v2 onto the upstream working tree without leaking firmware."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_assemble_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _run(self, *args):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        return subprocess.run([bash, str(CI / "assemble-publish-repo.sh"), *map(str, args)],
                              capture_output=True, text=True, timeout=120)

    def test_assembles_clean_repo_and_preserves_sources(self):
        src = _make_fake_source(self.tmp)
        ov = _make_fake_overlay(self.tmp)
        apps = _make_fake_apps(self.tmp)
        bento = _make_bento(self.tmp)
        before_src = _snapshot(src)
        before_ov = _snapshot(ov)
        out = self.tmp / "publish"
        proc = self._run("--source", src, "--out", out, "--overlay", ov,
                         "--bento-dir", bento, "--apps-dir", apps)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("status: READY", proc.stdout)
        self.assertEqual(_snapshot(src), before_src, "source tree must stay read-only")
        self.assertEqual(_snapshot(ov), before_ov, "overlay tree must stay read-only")
        # allow-listed upstream content
        for rel in ("tools/build", "tools/installer-build", "boot/adt/board.dtb",
                    "drivers/board/zhiyu/StockFirmware.h",
                    "image/patches/apfsprogs-root-owner.patch", "userland/firmware-loader/org.unixnu.adreno-firmware.plist",
                    "boards/zhiyu/board.toml", "pins/upstream.lock.toml", "LICENSE", "LICENSES/MIT.txt",
                    "NOTICE", "kernel/config/desktop-kc-keep.txt",
                    "kernel/patches/xnu-12377.121.6/series",
                    "kernel/patches/xnu-12377.121.6/platform/armdt-options.patch",
                    "kernel/patches/xnu-12377.121.6/droidvm/0002-merge-our-port-diff-on-top-of-their-21-patches.patch",
                    "firmware/vendor/zhiyu/README.md",
                    # open-source UEFI firmware sources/patches (commit 06bb65f)
                    "firmware/boot-manager/ErhaiBootBridge.c",
                    "firmware/boot-manager/unixnu-boot-manager.patch",
                    "firmware/erhai/DiagnosticMemory.c.inc",
                    "firmware/erhai/uefi-erhai.patch",
                    "firmware/diagnostic/Checkpoint.h",
                    "firmware/ufs-loader/EspVolume.c"):
            self.assertTrue((out / rel).is_file(), rel)
        self.assertIn("firmware/{boot-manager,erhai,diagnostic,ufs-loader} copied", proc.stdout)
        # upstream tools/installer-build is kept: tools/build prebuilt calls it
        self.assertIn("upstream installer builder kept",
                      (out / "tools" / "installer-build").read_text(encoding="utf-8"))
        # the copied (never the source) tools/build gains the 3-line INPUTS/kdk reuse hook
        patched_build = (out / "tools" / "build").read_text(encoding="utf-8")
        self.assertIn("(inputs / 'kdk').is_dir()", patched_build)
        self.assertIn("shutil.copytree(inputs / 'kdk', sources / 'out/x12377/kdk', dirs_exist_ok=True)",
                      patched_build)
        self.assertNotIn("inputs / 'kdk'", (src / "tools" / "build").read_text(encoding="utf-8"))
        self.assertIn("tools/build patched in --out to reuse INPUTS/kdk/ headers", proc.stdout)
        # the copied tools/build-support/prebuilt.py gains the FOXSHUO_ZHIYU_SOURCES_ONLY=1 branch
        # (commit 6fb2e69) in both _ensure_source_products() and pack(); the source stays untouched
        patched_prebuilt = (out / "tools" / "build-support" / "prebuilt.py").read_text(encoding="utf-8")
        self.assertIn("if os.environ.get('FOXSHUO_ZHIYU_SOURCES_ONLY') == '1':\n"
                      "        build['graphics'](output, inputs)\n"
                      "        runpy.run_path(str(REPO / 'tools/build-support/utilities.py'))"
                      "['artifacts'](output, inputs, build, development=False)\n"
                      "        runpy.run_path(str(REPO / 'tools/build-support/wifi.py'))"
                      "['artifacts'](output, inputs, build)\n"
                      "        runpy.run_path(str(REPO / 'tools/build-support/rotate.py'))"
                      "['artifacts'](output, inputs, build)\n"
                      "        return\n"
                      "    build['firmware'](output, inputs, esp=True)", patched_prebuilt)
        self.assertIn("if os.environ.get('FOXSHUO_ZHIYU_SOURCES_ONLY') == '1':\n"
                      "        dist.mkdir(parents=True, exist_ok=True)\n"
                      "        (dist / MANIFEST_NAME).write_text("
                      "json.dumps({'mode': 'zhiyu-sources-only'}, indent=2) + '\\n')\n"
                      "        return\n"
                      "    dist.mkdir(parents=True, exist_ok=True)", patched_prebuilt)
        import ast
        ast.parse(patched_prebuilt)  # patched file must remain valid Python
        self.assertNotIn("FOXSHUO_ZHIYU_SOURCES_ONLY",
                         (src / "tools/build-support/prebuilt.py").read_text(encoding="utf-8"))
        self.assertIn("tools/build-support/prebuilt.py patched in --out", proc.stdout)
        # .gitignore: keeps upstream entries, appends out/ (and private input ignores) on their own lines
        gitignore = (out / ".gitignore").read_text(encoding="utf-8").splitlines()
        for line in ("cache/", "__pycache__/", "out/", "inputs/",
                     "firmware/vendor/zhiyu/*", "!firmware/vendor/zhiyu/README.md"):
            self.assertIn(line, gitignore, line)
        self.assertEqual(gitignore.count("out/"), 1)
        self.assertIn(".gitignore written with out/", proc.stdout)
        # vendor firmware binaries must never be copied, only the open-source UEFI dirs are present
        self.assertEqual((out / "firmware/vendor/zhiyu/README.md").read_text(encoding="utf-8"),
                         "# vendor firmware placeholder\n")
        self.assertEqual(sorted(p.relative_to(out / "firmware/vendor").as_posix()
                                for p in (out / "firmware/vendor").rglob("*") if p.is_file()),
                         ["zhiyu/README.md"])
        fw_files = sorted(p.relative_to(out).as_posix() for p in (out / "firmware").rglob("*") if p.is_file())
        self.assertEqual(fw_files, [
            "firmware/boot-manager/ErhaiBootBridge.c",
            "firmware/boot-manager/unixnu-boot-manager.patch",
            "firmware/diagnostic/Checkpoint.h",
            "firmware/erhai/DiagnosticMemory.c.inc",
            "firmware/erhai/uefi-erhai.patch",
            "firmware/ufs-loader/EspVolume.c",
            "firmware/vendor/zhiyu/README.md",
        ])
        self.assertEqual(list(out.rglob("*.mbn")), [])
        self.assertEqual(list(out.rglob("regdb.bin")), [])
        self.assertEqual(list(out.rglob("SecParti.cfg")), [])
        # overlay + version + bento + apps
        self.assertTrue((out / "src/scripts/install.sh").is_file())
        self.assertTrue((out / ".github/workflows/prebuilt.yml").is_file())
        self.assertTrue((out / "pins/devkit.lock.toml").is_file())
        self.assertTrue((out / "pins/host-tools.lock.toml").is_file())
        self.assertEqual((out / "VERSION").read_text(encoding="utf-8"), "9.8.7\n")
        self.assertEqual((out / "boot/bento/menu_macos.rgb565").read_bytes(), b"M" * 32)
        self.assertEqual((out / "boot/bento/menu_android.rgb565").read_bytes(), b"A" * 32)
        self.assertTrue((out / "boot/bento/stage0_bento_zhiyu.c").is_file())
        self.assertTrue((out / "boot/bento/zhiyu-xnu-shim.bin").is_file())
        self.assertTrue((out / "boot/bento/zhiyu.hw.dtb").is_file())
        for rel in ("apps/foxshuoControl/build_foxshuo_control.sh", "apps/foxshuoCamera/build.sh",
                    "apps/ErhaiTouchKeyboard/build_local.sh", "apps/EldenIcon.swift"):
            self.assertTrue((out / rel).is_file(), rel)
        self.assertFalse((out / "apps/foxshuoControl/build").exists(), "app build outputs must be excluded")
        self.assertFalse((out / "apps/foxshuoControl/foxshuoControl.app.zip").exists())
        # no python bytecode caches in the assembled tree
        self.assertEqual(list(out.rglob("__pycache__")), [])

    def test_reports_missing_inputs_and_hardcoded_paths(self):
        src = _make_fake_source(self.tmp)
        ov = _make_fake_overlay(self.tmp)
        apps = _make_fake_apps(self.tmp, include_keyboard=False)
        _write(apps / "foxshuoControl/build_foxshuo_control.sh",
               "#!/bin/bash\nBASE=\"/Users/someone/secret-path\"\n", 0o755)
        bento = self.tmp / "empty-bento"
        bento.mkdir()
        out = self.tmp / "publish-missing"
        proc = self._run("--source", src, "--out", out, "--overlay", ov,
                         "--bento-dir", bento, "--apps-dir", apps)
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        text = proc.stdout + proc.stderr
        self.assertIn("boot/bento/menu_macos.rgb565", text)
        self.assertIn("boot/bento/menu_android.rgb565", text)
        self.assertIn("boot/bento/stage0_bento_zhiyu.c", text)
        self.assertIn("boot/bento/zhiyu-xnu-shim.bin", text)
        self.assertIn("boot/bento/zhiyu.hw.dtb", text)
        self.assertIn("apps/ErhaiTouchKeyboard", text)
        self.assertIn("hard-codes a local home path", text)
        self.assertIn("NOT READY", text)
        # the repo is still written for inspection, with VERSION set
        self.assertEqual((out / "VERSION").read_text(encoding="utf-8"), "9.8.7\n")

    def test_missing_elden_icon_is_a_blocker(self):
        src = _make_fake_source(self.tmp)
        ov = _make_fake_overlay(self.tmp)
        apps = _make_fake_apps(self.tmp)
        (apps / "EldenIcon.swift").unlink()
        _write(apps / "foxshuoControl/build_foxshuo_control.sh",
               "#!/bin/sh\nICON_SCRIPT=\"$SCRIPT_DIR/../EldenIcon.swift\"\n", 0o755)
        bento = _make_bento(self.tmp)
        out = self.tmp / "publish-icon"
        proc = self._run("--source", src, "--out", out, "--overlay", ov,
                         "--bento-dir", bento, "--apps-dir", apps)
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("apps/EldenIcon.swift missing", proc.stdout + proc.stderr)

    def test_flags_upstream_local_home_path(self):
        src = _make_fake_source(self.tmp)
        ov = _make_fake_overlay(self.tmp)
        apps = _make_fake_apps(self.tmp)
        bento = _make_bento(self.tmp)
        _write(src / "image/apfs_mac.py",
               'import os\nDEFAULT = "/Users/someone/stage4/build_26c91/apfsprogs"\n')
        out = self.tmp / "publish-home"
        proc = self._run("--source", src, "--out", out, "--overlay", ov,
                         "--bento-dir", bento, "--apps-dir", apps)
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        text = proc.stdout + proc.stderr
        self.assertIn("local home path in image/apfs_mac.py:2", text)
        self.assertIn("NOT READY", text)

    def test_refuses_non_empty_out_and_never_touches_it(self):
        src = _make_fake_source(self.tmp)
        ov = _make_fake_overlay(self.tmp)
        apps = _make_fake_apps(self.tmp)
        bento = _make_bento(self.tmp)
        out = self.tmp / "publish-existing"
        out.mkdir()
        (out / "keep.txt").write_text("keep\n", encoding="utf-8")
        proc = self._run("--source", src, "--out", out, "--overlay", ov,
                         "--bento-dir", bento, "--apps-dir", apps)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("refusing to overwrite", proc.stderr)
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["keep.txt"])
        self.assertEqual((out / "keep.txt").read_text(encoding="utf-8"), "keep\n")

    def test_restores_deleted_firmware_readme_from_git_head(self):
        git = shutil.which("git")
        if not git:
            self.skipTest("git not available")
        src = _make_fake_source(self.tmp)
        ov = _make_fake_overlay(self.tmp)
        apps = _make_fake_apps(self.tmp)
        bento = _make_bento(self.tmp)
        subprocess.run([git, "-C", str(src), "init", "-q"], check=True)
        subprocess.run([git, "-C", str(src), "add", "-A"], check=True)
        subprocess.run([git, "-C", str(src), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                        "commit", "-q", "-m", "fixture"], check=True)
        (src / "firmware/vendor/zhiyu/README.md").unlink()
        out = self.tmp / "publish-git"
        proc = self._run("--source", src, "--out", out, "--overlay", ov,
                         "--bento-dir", bento, "--apps-dir", apps)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((out / "firmware/vendor/zhiyu/README.md").read_text(encoding="utf-8"),
                         "# vendor firmware placeholder\n")
        self.assertIn("restored from git HEAD", proc.stdout)

    def test_prebuilt_patch_transforms_real_upstream_copy_like_publish_repo(self):
        """With the real upstream prebuilt.py the injected file must equal publish-installer-v2's."""
        upstream = V2.parent / "voiddel_26c91" / "tools" / "build-support" / "prebuilt.py"
        published = V2.parent / "publish-installer-v2" / "tools" / "build-support" / "prebuilt.py"
        if not upstream.is_file():
            self.skipTest("real upstream prebuilt.py not present")
        src = _make_fake_source(self.tmp)
        _write(src / "tools/build-support/prebuilt.py", upstream.read_text(encoding="utf-8"))
        ov = _make_fake_overlay(self.tmp)
        apps = _make_fake_apps(self.tmp)
        bento = _make_bento(self.tmp)
        out = self.tmp / "publish-realprebuilt"
        proc = self._run("--source", src, "--out", out, "--overlay", ov,
                         "--bento-dir", bento, "--apps-dir", apps)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        patched = (out / "tools" / "build-support" / "prebuilt.py").read_text(encoding="utf-8")
        self.assertEqual(patched.count("FOXSHUO_ZHIYU_SOURCES_ONLY"), 2)
        self.assertIn("(dist / MANIFEST_NAME).write_text(json.dumps({'mode': 'zhiyu-sources-only'}, indent=2)",
                      patched)
        if published.is_file():
            self.assertEqual(patched, published.read_text(encoding="utf-8"),
                             "injected prebuilt.py must match publish-repo commit 6fb2e69 byte-for-byte")

    def test_refuses_prebuilt_py_without_expected_anchor(self):
        src = _make_fake_source(self.tmp)
        broken = _fake_prebuilt_py().replace(
            "    build['firmware'](output, inputs, esp=True)\n", "    build['firmware'](output, inputs)\n")
        _write(src / "tools/build-support/prebuilt.py", broken)
        ov = _make_fake_overlay(self.tmp)
        apps = _make_fake_apps(self.tmp)
        bento = _make_bento(self.tmp)
        out = self.tmp / "publish-noanchor"
        proc = self._run("--source", src, "--out", out, "--overlay", ov,
                         "--bento-dir", bento, "--apps-dir", apps)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("anchor found 0 times", proc.stderr)
        self.assertIn("refusing to guess", proc.stderr)

    def test_rejects_binary_firmware_under_firmware_tree(self):
        src = _make_fake_source(self.tmp)
        # a vendor-style binary smuggled into an otherwise allowed open-source firmware directory
        _write(src / "firmware/boot-manager/generated/smuggled.mbn", "BINARY")
        ov = _make_fake_overlay(self.tmp)
        apps = _make_fake_apps(self.tmp)
        bento = _make_bento(self.tmp)
        out = self.tmp / "publish-fwbin"
        proc = self._run("--source", src, "--out", out, "--overlay", ov,
                         "--bento-dir", bento, "--apps-dir", apps)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("binary firmware payloads", proc.stderr)
        self.assertIn("smuggled.mbn", proc.stderr)

    def test_overlay_gitignore_takes_precedence(self):
        src = _make_fake_source(self.tmp)
        ov = _make_fake_overlay(self.tmp)
        _write(ov / ".gitignore", "out/\n.build/\n")
        apps = _make_fake_apps(self.tmp)
        bento = _make_bento(self.tmp)
        out = self.tmp / "publish-gitignore"
        proc = self._run("--source", src, "--out", out, "--overlay", ov,
                         "--bento-dir", bento, "--apps-dir", apps)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = (out / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn(".build/", lines)
        self.assertNotIn("cache/", lines, "overlay .gitignore wins over the upstream one")
        for required in ("out/", "inputs/", "firmware/vendor/zhiyu/*", "!firmware/vendor/zhiyu/README.md"):
            self.assertIn(required, lines)
        self.assertEqual(lines.count("out/"), 1)


def _make_modules_archive(tmp: Path, files: dict[str, bytes], *, inner_break: bool = False) -> Path:
    """Create a tb378fc-vendor-modules.tar.zst (flat files + SHA256SUMS) for fetch-installer-inputs tests."""
    files = dict(files)
    sums = []
    for name in sorted(files):
        digest = hashlib.sha256(files[name]).hexdigest()
        if inner_break and name.endswith(".ko"):
            digest = "0" * 64
        sums.append(f"{digest}  {name}")
    files["SHA256SUMS"] = ("\n".join(sums) + "\n").encode()
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as tf:
        for name in sorted(files):
            info = tarfile.TarInfo(name)
            info.size = len(files[name])
            info.mtime = 0
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(files[name]))
    arc = tmp / "tb378fc-vendor-modules.tar.zst"
    proc = subprocess.run(["zstd", "-q", "-f", "-o", str(arc)], input=raw.getvalue(), capture_output=True)
    assert proc.returncode == 0, proc.stderr
    return arc


class VendorModulesWiringTests(unittest.TestCase):
    """Vendor kernel modules (USB CDC-ACM chain): fetch script, build-installer.sh and workflow wiring."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_vendor_modules_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scripts_and_workflow_expose_vendor_modules(self):
        fetch = (CI / "fetch-installer-inputs.sh").read_text(encoding="utf-8")
        build = (CI / "build-installer.sh").read_text(encoding="utf-8")
        wf = (V2 / ".github" / "workflows" / "prebuilt.yml").read_text(encoding="utf-8")
        inst = wf.split("  build-installer:")[1].split("  stage-release:")[0]
        for needle in ("VENDOR_MODULES_URL", "VENDOR_MODULES_SHA256", "INSTALLER_MODULES_DIR",
                       "vendor-modules.tar.zst", 'emit INSTALLER_MODULES_DIR "$MOD_DIR"',
                       "SHA256SUMS", "zstd -dc", "vendor-modules"):
            self.assertIn(needle, fetch, needle)
        for needle in ("INSTALLER_MODULES_DIR", "out/vendor-modules", "--modules", 'ARGS+=(--modules "$MODULES_DIR")',
                       "rootfs.modules", "modules.load"):
            self.assertIn(needle, build, needle)
        self.assertIn("VENDOR_MODULES_URL: ${{ secrets.VENDOR_MODULES_URL }}", inst)
        self.assertIn("VENDOR_MODULES_SHA256: ${{ vars.VENDOR_MODULES_SHA256 }}", inst)
        self.assertIn("PRIVATE_ASSET_TOKEN: ${{ secrets.PRIVATE_ASSET_TOKEN }}", inst)
        self.assertLess(inst.index("VENDOR_MODULES_URL"), inst.index("run: bash ci/fetch-installer-inputs.sh"))
        self.assertIn("INSTALLER_KERNEL: ${{ vars.INSTALLER_KERNEL || 'mainline' }}", inst)
        self.assertIn("skipping GKI vendor modules", build)

    def test_fetch_extracts_vendor_modules_and_emits_env(self):
        if not HAVE_ZSTD:
            self.skipTest("zstd CLI not installed")
        if not shutil.which("tar"):
            self.skipTest("tar not installed")
        arc = _make_modules_archive(self.tmp, {
            "a.ko": b"\x7fELF module-a",
            "b.ko": b"\x7fELF module-b",
            "modules.load": b"# deps first\na.ko\nb.ko\n",
            "MODULES.json": b'{"mode": "usb-minimal", "module_count": 2}\n',
        })
        boot_a = self.tmp / "fake_boot_a.img"
        boot_a.write_bytes(b"BOOT")
        out_dir = self.tmp / "inputs"
        env_file = self.tmp / "github_env"
        env = dict(os.environ, INSTALLER_INPUT_DIR=str(out_dir), STOCK_BOOT_A_URL=str(boot_a),
                   VENDOR_MODULES_URL=str(arc),
                   VENDOR_MODULES_SHA256=hashlib.sha256(arc.read_bytes()).hexdigest(),
                   GITHUB_ENV=str(env_file), PRIVATE_ASSET_TOKEN="")
        env.pop("INSTALLER_MODULES_DIR", None)
        proc = subprocess.run(["bash", str(CI / "fetch-installer-inputs.sh")], env=env,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("vendor modules verified: 2 .ko", proc.stdout)
        mod_dir = out_dir / "vendor-modules"
        self.assertEqual((mod_dir / "a.ko").read_bytes(), b"\x7fELF module-a")
        self.assertEqual((mod_dir / "b.ko").read_bytes(), b"\x7fELF module-b")
        self.assertEqual((mod_dir / "modules.load").read_bytes(), b"# deps first\na.ko\nb.ko\n")
        env_text = env_file.read_text(encoding="utf-8")
        self.assertIn(f"INSTALLER_MODULES_DIR={mod_dir}", env_text)

    def test_fetch_rejects_tampered_inner_checksums_and_outer_sha(self):
        if not HAVE_ZSTD:
            self.skipTest("zstd CLI not installed")
        boot_a = self.tmp / "fake_boot_a.img"
        boot_a.write_bytes(b"BOOT")
        # 1. outer VENDOR_MODULES_SHA256 mismatch
        arc = _make_modules_archive(self.tmp, {
            "a.ko": b"\x7fELF a", "modules.load": b"a.ko\n", "MODULES.json": b"{}\n",
        })
        env = dict(os.environ, INSTALLER_INPUT_DIR=str(self.tmp / "in1"), STOCK_BOOT_A_URL=str(boot_a),
                   VENDOR_MODULES_URL=str(arc), VENDOR_MODULES_SHA256="0" * 64,
                   GITHUB_ENV=str(self.tmp / "env1"), PRIVATE_ASSET_TOKEN="")
        env.pop("INSTALLER_MODULES_DIR", None)
        proc = subprocess.run(["bash", str(CI / "fetch-installer-inputs.sh")], env=env,
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("SHA-256 mismatch", proc.stderr)
        # 2. inner SHA256SUMS mismatch
        bad_tmp = self.tmp / "bad"
        bad_tmp.mkdir()
        bad = _make_modules_archive(bad_tmp, {
            "a.ko": b"\x7fELF a", "modules.load": b"a.ko\n", "MODULES.json": b"{}\n",
        }, inner_break=True)
        env = dict(os.environ, INSTALLER_INPUT_DIR=str(self.tmp / "in2"), STOCK_BOOT_A_URL=str(boot_a),
                   VENDOR_MODULES_URL=str(bad),
                   VENDOR_MODULES_SHA256=hashlib.sha256(bad.read_bytes()).hexdigest(),
                   GITHUB_ENV=str(self.tmp / "env2"), PRIVATE_ASSET_TOKEN="")
        env.pop("INSTALLER_MODULES_DIR", None)
        proc = subprocess.run(["bash", str(CI / "fetch-installer-inputs.sh")], env=env,
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("vendor module checksum mismatch for a.ko", proc.stderr)


if __name__ == "__main__":
    unittest.main()
