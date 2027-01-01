# SPDX-License-Identifier: BSD-2-Clause-Patent
"""GUI tests: HTTP API, token auth, strict request validation, real demo flows, safety red lines."""
from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
sys.path.insert(0, str(V2 / "src" / "installer"))

from foxshuo import gui  # noqa: E402
from foxshuo import transport  # noqa: E402

GUI_PY = V2 / "src" / "installer" / "foxshuo" / "gui.py"
STATIC = V2 / "src" / "installer" / "foxshuo" / "gui_static"


class GuiServerBase(unittest.TestCase):
    demo_only = True
    demo_pace = 0.0

    def setUp(self):
        self.server = gui.make_server(demo_only=self.demo_only, port=0, demo_pace=self.demo_pace)
        self.port = self.server.server_address[1]
        self.token = self.server.gui.token
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        try:
            self.server.gui.shutdown()
        finally:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)

    def request(self, method, path, body=None, *, token=True, headers=None, raw_body=None,
                content_type="application/json"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        hdrs = dict(headers or {})
        if token is True:
            hdrs["X-Foxshuo-Token"] = self.token
        elif token:
            hdrs["X-Foxshuo-Token"] = token
        payload = None
        if raw_body is not None:
            payload = raw_body
            hdrs.setdefault("Content-Type", content_type)
        elif body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", content_type)
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def json_call(self, method, path, body=None, **kw):
        status, headers, raw = self.request(method, path, body, **kw)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            data = None
        return status, data, headers

    def wait_job(self, predicate, timeout=90.0, label="job"):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            status, data, _ = self.json_call("GET", "/api/status")
            self.assertEqual(status, 200, data)
            last = data.get("job")
            if last is not None and predicate(last):
                return last
            time.sleep(0.05)
        self.fail(f"timed out waiting for {label}; last={last}")


class StaticAndAuthTests(GuiServerBase):
    def test_static_page_and_security_headers(self):
        status, headers, raw = self.request("GET", "/", token=False)
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn("小新 GT13 双系统安装器", html)
        self.assertIn("prefers-color-scheme", self.request("GET", "/app.css", token=False)[2].decode("utf-8"))
        self.assertIn("X-Foxshuo-Token", self.request("GET", "/app.js", token=False)[2].decode("utf-8"))
        csp = headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        # the random session token never appears in the page or static assets
        for name in ("/", "/app.css", "/app.js"):
            body = self.request("GET", name, token=False)[2].decode("utf-8")
            self.assertNotIn(self.token, body, name)
        # no external resources (must work offline)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("<script>", html)  # no inline script

    def test_static_whitelist_blocks_traversal(self):
        for path in ("/../__init__.py", "/%2e%2e/__init__.py", "/gui.py", "/etc/passwd"):
            status, _, _ = self.request("GET", path, token=False)
            self.assertEqual(status, 404, path)
        status, _, _ = self.request("GET", "/favicon.ico", token=False)
        self.assertEqual(status, 204)

    def test_api_requires_session_token(self):
        for token in (False, "wrong-token", ""):
            status, data, _ = self.json_call("GET", "/api/status", token=token)
            self.assertEqual(status, 401, token)
            self.assertEqual(data["error"]["code"], "unauthorized")
        # token via query string is NOT accepted (header only)
        status, _, _ = self.request("GET", f"/api/status?token={self.token}", token=False)
        self.assertEqual(status, 401)
        for path, body in (("/api/run", {"mode": "C"}),
                           ("/api/confirm-write", {"ack_write": True}),
                           ("/api/confirm-flash", {}),
                           ("/api/cancel", {}),
                           ("/api/env/refresh", {})):
            status, data, _ = self.json_call("POST", path, body, token=False)
            self.assertEqual(status, 401, path)
            self.assertEqual(data["error"]["code"], "unauthorized")

    def test_cross_origin_post_is_rejected_even_with_token(self):
        status, data, _ = self.json_call("POST", "/api/env/refresh", {},
                                         headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "bad_origin")
        # same-origin (the local page) is allowed
        status, data, _ = self.json_call("POST", "/api/env/refresh", {},
                                         headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 200, data)

    def test_non_json_content_type_rejected(self):
        status, data, _ = self.json_call("POST", "/api/run", raw_body=b"mode=C",
                                         content_type="application/x-www-form-urlencoded")
        self.assertEqual(status, 415, data)
        self.assertEqual(data["error"]["code"], "bad_content_type")

    def test_status_shape_has_no_secrets(self):
        status, data, _ = self.json_call("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["title"], "小新 GT13 双系统安装器")
        self.assertEqual(data["demo_only"], True)
        self.assertEqual(data["badge"]["kind"], "demo")
        self.assertEqual([m["id"] for m in data["modes"]], ["A", "B", "C"])
        self.assertTrue(data["env"]["ok"])
        keys = [item["key"] for item in data["env"]["items"]]
        self.assertIn("python", keys)
        self.assertIn("port", keys)
        dumped = json.dumps(data, ensure_ascii=False)
        self.assertNotIn(self.token, dumped)
        self.assertIsNone(data["job"])


class ValidationTests(GuiServerBase):
    demo_only = False

    def assert_rejected(self, body, code, expect_status=400, **kw):
        status, data, _ = self.json_call("POST", "/api/run", body, **kw)
        self.assertEqual(status, expect_status, f"{body!r} -> {data}")
        self.assertEqual(data["error"]["code"], code, data)
        # nothing must have started
        st, snap, _ = self.json_call("GET", "/api/status")
        self.assertEqual(st, 200)
        self.assertIsNone(snap["job"], f"rejected request started a job: {body!r}")

    def test_mode_whitelist(self):
        for mode in ("D", "E", "set_active b", "a", "", None, 0, "A ", ["C"], "boot_b"):
            self.assert_rejected({"mode": mode}, "bad_mode")

    def test_dangerous_or_unknown_fields_rejected(self):
        base = {"mode": "C", "options": {"readonly_check": True}}
        # top-level injection attempts
        for extra in ({"set_active": "b"}, {"boot_b": True}, {"skip_backup": True},
                      {"force_flash": True}, {"shell": "rm -rf /"}):
            body = dict(base, **extra)
            self.assert_rejected(body, "bad_field")
        # option-level injection attempts
        for extra in ({"set_active": "b"}, {"boot_b": "/dev/sda1"}, {"skip_backup": True},
                      {"skip_verify": True}, {"flash_boot_b": True}, {"erase_userdata": True}):
            body = {"mode": "C", "options": dict(readonly_check=True, **extra)}
            self.assert_rejected(body, "bad_option")

    def test_ack_write_required_before_writes(self):
        body = {"mode": "C", "demo": True, "options": {"readonly_check": False}}
        self.assert_rejected(body, "confirm_required")
        # wrong type for ack is rejected as bad_field
        self.assert_rejected(dict(body, ack_write="yes"), "bad_field")

    def test_auto_only_for_demo(self):
        self.assert_rejected({"mode": "C", "auto": True, "options": {}}, "bad_field")
        self.assert_rejected({"mode": "C", "auto": "yes", "demo": True, "options": {}}, "bad_field")

    def test_macos_gib_bounds_and_types(self):
        for gib in (32, 63, 2048, "128.5", True, [128], {"v": 128}):
            self.assert_rejected({"mode": "A", "options": {"readonly_check": True, "macos_gib": gib}},
                                 "bad_option")
        # malformed port / path values
        self.assert_rejected({"mode": "C", "options": {"readonly_check": True, "port": "/dev/ttyACM0\n"}},
                             "bad_option")
        self.assert_rejected({"mode": "C", "options": {"readonly_check": True, "boot_image": "/tmp/x\x00.img"}},
                             "bad_option")
        self.assert_rejected({"mode": "C", "options": {"readonly_check": True, "port": 123}},
                             "bad_option")
        self.assert_rejected("C", "bad_json")

    def test_validate_request_direct_defaults(self):
        req = gui.validate_run_request({"mode": "A", "options": {}})
        self.assertEqual(req["options"]["macos_gib"], 128)
        self.assertTrue(req["options"]["readonly_check"])
        self.assertTrue(req["options"]["verify_first"])
        self.assertFalse(req["demo"])
        # mode B/C ignore macos_gib; string digits accepted for A
        self.assertIsNone(gui.validate_run_request({"mode": "B", "options": {"macos_gib": 200}})["options"]["macos_gib"])
        self.assertEqual(gui.validate_run_request({"mode": "A", "options": {"macos_gib": "256"}})["options"]["macos_gib"], 256)
        # demo_only forces demo; auto normalises safety switches and supplies the ack
        forced = gui.validate_run_request({"mode": "C", "options": {}}, demo_only=True)
        self.assertTrue(forced["demo"])
        auto = gui.validate_run_request({"mode": "A", "demo": True, "auto": True, "options": {}})
        self.assertFalse(auto["options"]["readonly_check"])
        self.assertFalse(auto["options"]["verify_first"])
        self.assertTrue(auto["ack_write"])
        self.assertTrue(auto["demo"])

    def test_confirm_endpoints_require_pending_state(self):
        status, data, _ = self.json_call("POST", "/api/confirm-write", {"ack_write": True})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "no_pending")
        status, data, _ = self.json_call("POST", "/api/confirm-write", {})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "confirm_required")
        status, data, _ = self.json_call("POST", "/api/confirm-flash", {})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "no_pending")


class DemoFlowTests(GuiServerBase):
    def _start(self, body):
        status, data, _ = self.json_call("POST", "/api/run", body)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        return data["job"]

    def test_readonly_check_pause_confirm_write_pause_flash_done(self):
        self._start({"mode": "A", "demo": True,
                     "options": {"readonly_check": True, "verify_first": True, "macos_gib": 128}})
        job = self.wait_job(lambda j: j["status"] == "paused" and j["pending"] == "confirm_write", label="dry pause")
        self.assertEqual(job["step"], 1)
        self.assertEqual(job["percent"], 18)
        self.assertTrue(job["summary"])
        self.assertIn("只读体检", job["message"])
        # no write happened yet: no boot log lines
        joined = "\n".join(job["logs"])
        self.assertNotIn("FSW1", joined)
        # a second start while paused is refused (busy)
        status, data, _ = self.json_call("POST", "/api/run", {"mode": "C", "demo": True, "options": {}})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "busy")
        # writing needs the explicit ack
        status, data, _ = self.json_call("POST", "/api/confirm-write", {})
        self.assertEqual(status, 400)
        status, data, _ = self.json_call("POST", "/api/confirm-write", {"ack_write": True})
        self.assertEqual(status, 200, data)
        job = self.wait_job(lambda j: j["status"] == "paused" and j["pending"] == "confirm_flash", label="flash pause")
        self.assertEqual(job["step"], 4)
        self.assertTrue(any("备份" in line or "backup" in line.lower() for line in job["logs"]))
        self.assertIn("尚未写入", "".join(job["summary"]))
        # confirm the zero-flash verification -> boot gets written and verified
        status, data, _ = self.json_call("POST", "/api/confirm-flash", {})
        self.assertEqual(status, 200, data)
        job = self.wait_job(lambda j: j["status"] == "done", label="final done")
        self.assertEqual(job["step"], 5)
        self.assertEqual(job["percent"], 100)
        self.assertIsNone(job["pending"])
        self.assertTrue(job["summary"])
        joined = "\n".join(job["logs"])
        self.assertIn("引导", joined)
        self.assertNotIn(self.token, json.dumps(job, ensure_ascii=False))

    def test_auto_demo_all_three_modes_reach_done(self):
        for mode in ("A", "B", "C"):
            job = self._start({"mode": mode, "demo": True, "auto": True, "options": {"macos_gib": 128}})
            self.assertEqual(job["mode"], mode)
            done = self.wait_job(lambda j: j["status"] in ("done", "error") and j["mode"] == mode,
                                 label=f"auto {mode}")
            self.assertEqual(done["status"], "done", done.get("error"))
            self.assertEqual(done["percent"], 100)
            self.assertTrue(done["summary"], mode)
            self.assertTrue(done["logs"], mode)

    def test_cancel_while_paused_is_safe(self):
        self._start({"mode": "C", "demo": True, "options": {"readonly_check": True, "verify_first": True}})
        self.wait_job(lambda j: j["status"] == "paused" and j["pending"] == "confirm_write")
        status, data, _ = self.json_call("POST", "/api/cancel", {})
        self.assertEqual(status, 200, data)
        job = data["job"]
        self.assertEqual(job["status"], "stopped")
        self.assertIsNone(job["pending"])
        self.assertIn("安全停止", job["message"])

    def test_demo_pause_flash_then_cancel_keeps_nothing_written(self):
        self._start({"mode": "C", "demo": True,
                     "options": {"readonly_check": False, "verify_first": True}, "ack_write": True})
        self.wait_job(lambda j: j["status"] == "paused" and j["pending"] == "confirm_flash", label="C flash pause")
        status, data, _ = self.json_call("POST", "/api/cancel", {})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["job"]["status"], "stopped")


class RealPathErrorTests(GuiServerBase):
    """Without a device, real requests must fail with a friendly message and never crash the server."""

    demo_only = False

    # These tests target later branches (missing image / mode A refusal). On CI runners (e.g. the
    # GitHub ubuntu-24.04 image with ModemManager and no udev rule) a real preflight_for_port()
    # would fail first with the serial-permission message, so stub it to "all clear" here.
    def _run_with_preflight_ok(self, body, label):
        with mock.patch.object(transport, "preflight_for_port", return_value=[]):
            status, data, _ = self.json_call("POST", "/api/run", body)
            self.assertEqual(status, 200, data)
            return self.wait_job(lambda j: j["status"] == "error", label=label)

    def test_missing_boot_image_is_friendly(self):
        body = {"mode": "C", "options": {"readonly_check": False, "verify_first": False,
                                         "boot_image": "/nonexistent/boot.img"}, "ack_write": True}
        job = self._run_with_preflight_ok(body, "missing boot image")
        self.assertEqual(job["error"]["title"], "找不到你选择的引导镜像文件")
        self.assertTrue(job["error"]["hint"])

    def test_real_mode_a_write_is_refused_with_explanation(self):
        body = {"mode": "A", "options": {"readonly_check": False, "verify_first": False,
                                         "macos_gib": 128}, "ack_write": True}
        job = self._run_with_preflight_ok(body, "real A refused")
        self.assertIn("模式 C", job["error"]["title"])
        self.assertIn("演示", job["error"]["hint"])


class SafetyRedLineTests(unittest.TestCase):
    def test_gui_source_has_no_dangerous_slot_switching(self):
        source = GUI_PY.read_text(encoding="utf-8")
        self.assertNotIn("set_active", source)
        # the only reference to the spare slot is the demo fixture opened strictly read-only for backup
        self.assertNotIn("boot_b_path, writable=True", source)
        self.assertIn("self.boot_b = open_disk(self.boot_b_path, writable=False)", source)
        # never any fastboot flash / erase command; devices probe is read-only
        self.assertNotIn("fastboot flash", source)
        self.assertNotIn("fastboot erase", source)
        self.assertNotIn("fastboot set_active", source)
        self.assertEqual(gui.ALLOWED_MODES, ("A", "B", "C"))
        self.assertNotIn("skip_backup", gui.OPTION_KEYS)
        self.assertNotIn("set_active", gui.TOP_KEYS)

    def test_frontend_offers_no_dangerous_controls(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        for needle in ("set_active", "boot_b", "跳过备份"):
            self.assertNotIn(needle, js, needle)
        for needle in ("set_active", "boot_b"):
            self.assertNotIn(needle, html, needle)
        self.assertIn("不会跳过备份", html)
        # destructive start always goes through the typed acknowledgement modal
        self.assertIn("我已了解", html)
        self.assertIn('/api/confirm-write', js)
        self.assertIn('/api/confirm-flash', js)
        # novices see plain-language labels, not raw technical jargon in the main flow
        for text in ("全新双系统", "升级 macOS", "仅更新引导", "先做只读体检", "先免刷验证"):
            self.assertIn(text, html)

    def test_cli_gui_subcommand_help(self):
        proc = subprocess.run([sys.executable, "-m", "foxshuo", "gui", "--help"],
                              cwd=str(V2), env={"PYTHONPATH": str(V2 / "src" / "installer"),
                                                "PATH": "/usr/bin:/bin:/usr/local/bin"},
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--demo", proc.stdout)
        self.assertIn("--port", proc.stdout)


if __name__ == "__main__":
    unittest.main()
