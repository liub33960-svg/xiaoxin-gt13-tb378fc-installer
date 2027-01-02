# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host entry tests: install.sh self-test + dry-run matrix A/B/C, install.cmd static check."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
INSTALL_SH = V2 / "src" / "scripts" / "install.sh"
INSTALL_CMD = V2 / "src" / "scripts" / "install.cmd"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(V2 / "ci"))
import check_install_cmd  # noqa: E402
import make_release_fixture  # noqa: E402

BASH = shutil.which("bash")


def run_sh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([BASH, str(INSTALL_SH), *args], capture_output=True, text=True)


@unittest.skipUnless(BASH, "bash not available")
class InstallShTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_host_test_"))
        self.rel = make_release_fixture.make(self.tmp / "release")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_self_test(self):
        proc = run_sh("--self-test")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("self-test: PASS", proc.stdout)
        self.assertIn("[ok] guidance recommends Deskflow first", proc.stdout)

    def test_dry_run_all_modes(self):
        for mode, needle in (("A", "全新双系统安装"), ("B", "大版本升级"), ("C", "仅更新引导")):
            proc = run_sh("--dry-run", "--yes", "--mode", mode, "--release-dir", str(self.rel),
                          "--work-dir", str(self.tmp / "work"))
            self.assertEqual(proc.returncode, 0, f"mode {mode}: {proc.stdout}\n{proc.stderr}")
            out = proc.stdout
            self.assertIn(needle, out)
            self.assertIn("DRY-RUN", out)
            self.assertIn("0.0.0-fixture", out)
            self.assertIn("版本 Version", out)
            self.assertIn("[dry-run] 未连接设备", out)
            # dry-run must never create the work dir or touch the device
            self.assertFalse((self.tmp / "work").exists())
        # mode specs: B must state the partition table is untouched, C must keep macos data
        out_b = run_sh("--dry-run", "--yes", "--mode", "B", "--release-dir", str(self.rel)).stdout
        self.assertIn("严格不动分区表", out_b)
        out_c = run_sh("--dry-run", "--yes", "--mode", "C", "--release-dir", str(self.rel)).stdout
        self.assertIn("不碰 macos 分区", out_c)
        # default (shipping) boot-args note
        self.assertIn("不含 usb-shell", out_c)
        out_dbg = run_sh("--dry-run", "--yes", "--mode", "C", "--debug", "--release-dir", str(self.rel)).stdout
        self.assertIn("sm8750-usb-shell=1", out_dbg)

    def test_invalid_mode_and_option(self):
        self.assertEqual(run_sh("--dry-run", "--mode", "D", "--release-dir", str(self.rel)).returncode, 2)
        self.assertEqual(run_sh("--no-such-option").returncode, 2)
        self.assertEqual(run_sh("--help").returncode, 0)

    def test_release_verification_failures(self):
        self.rel.joinpath("zhiyu-prebuilt-boot.tar.zst").write_bytes(b"tampered")
        proc = run_sh("--dry-run", "--yes", "--mode", "C", "--release-dir", str(self.rel))
        self.assertEqual(proc.returncode, 3)
        self.assertIn("SHA-256 不匹配", proc.stderr)
        self.rel.joinpath("zhiyu-prebuilt-boot.tar.zst").unlink()
        proc = run_sh("--dry-run", "--yes", "--mode", "C", "--release-dir", str(self.rel))
        self.assertEqual(proc.returncode, 3)
        self.assertIn("缺失", proc.stderr)

    def test_not_interactive_without_mode_requires_mode(self):
        proc = subprocess.run([BASH, str(INSTALL_SH), "--dry-run", "--release-dir", str(self.rel)],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--mode", proc.stderr)

    def test_script_safety_invariants(self):
        text = INSTALL_SH.read_text(encoding="utf-8")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        # the shell entry never writes a partition itself: no `fastboot flash`, no `set_active`
        self.assertNotIn("fastboot flash", code)
        self.assertNotIn("flash boot", code)
        self.assertNotIn("set_active", code)
        self.assertIn('boot "$RELEASE_DIR/installer.img"', text)
        self.assertIn("host-run", text)            # serial hand-off to the Python core
        self.assertIn("find_python_pkg", text)
        self.assertIn("Deskflow", text)
        self.assertIn("建议第一个安装", text)
        proc = subprocess.run([BASH, "-n", str(INSTALL_SH)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_new_port_and_boot_image_options_parse(self):
        proc = run_sh("--dry-run", "--yes", "--mode", "A", "--release-dir", str(self.rel),
                      "--port", "/dev/null", "--boot-image", "/dev/null",
                      "--macos-gib", "160", "--erase-userdata", "--allow-unlisted-firmware")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        # dry-run still never creates the work directory
        self.assertFalse((self.tmp / "work2").exists())


class InstallCmdTests(unittest.TestCase):
    def test_install_cmd_structure(self):
        errors = check_install_cmd.check(INSTALL_CMD)
        self.assertEqual(errors, [])

    def test_install_cmd_safety(self):
        raw = INSTALL_CMD.read_bytes()
        text = raw.decode("utf-8")
        self.assertIn(b"\r\n", raw)
        batch = text[:text.index("#PS_BEGIN")]
        ps = text[text.index("#PS_BEGIN"):]
        self.assertIn("no python", batch.lower())          # no system Python installation required
        self.assertIn("python-embed", batch.lower())       # ... a bundled runtime ships in the release
        self.assertIn("Deskflow", ps)
        self.assertIn("建议第一个安装", ps)
        self.assertIn("sm8750-usb-shell", ps)
        self.assertNotIn("set_active", ps)
        self.assertNotIn("@('flash'", ps)
        # python-embed route: only ever `-m foxshuo host-run` through the bundled interpreter
        self.assertIn("'python-embed\\python.exe'", ps)
        self.assertIn("'host-run'", ps)
        self.assertIn("function Find-BundledPython", ps)
        self.assertIn("function Find-FoxshuoPkg", ps)
        self.assertIn("function Invoke-HostRun", ps)
        self.assertIn("Invoke-HostRun $py $pkg", ps)
        self.assertIn("$env:PYTHONPATH = $Pkg", ps)
        self.assertNotIn("pip install", ps.lower())
        self.assertNotIn("winget", ps.lower())
        # batch wrapper invokes PowerShell 5.1 compatible switches
        self.assertIn("chcp 65001", batch)
        self.assertIn("powershell.exe", batch)

    def test_gui_flag_and_double_click_launchers(self):
        sh_text = INSTALL_SH.read_text(encoding="utf-8")
        cmd_text = INSTALL_CMD.read_text(encoding="utf-8")
        self.assertIn("--gui", sh_text)
        self.assertIn("--gui", cmd_text)
        self.assertTrue((V2 / "src/scripts/点我打开图形安装界面.command").is_file())
        self.assertTrue((V2 / "src/scripts/双击打开图形安装界面.bat").is_file())


if __name__ == "__main__":
    unittest.main()
