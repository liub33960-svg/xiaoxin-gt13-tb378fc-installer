# SPDX-License-Identifier: BSD-2-Clause-Patent
"""GUI tests: HTTP API, token auth, strict request validation, real demo flows, safety red lines."""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
sys.path.insert(0, str(V2 / "src" / "installer"))

from foxshuo import cli  # noqa: E402
from foxshuo import gui  # noqa: E402
from foxshuo import session as session_mod  # noqa: E402
from foxshuo import transport  # noqa: E402

GUI_PY = V2 / "src" / "installer" / "foxshuo" / "gui.py"
STATIC = V2 / "src" / "installer" / "foxshuo" / "gui_static"


class GuiServerBase(unittest.TestCase):
    demo_only = True
    demo_pace = 0.0

    def setUp(self):
        self._prefs_tmp = tempfile.TemporaryDirectory(prefix="foxshuo_gui_prefs_")
        self.addCleanup(shutil.rmtree, self._prefs_tmp.name, True)
        self.server = gui.make_server(
            demo_only=self.demo_only,
            port=0,
            demo_pace=self.demo_pace,
            prefs_path=Path(self._prefs_tmp.name) / "gui-prefs.json",
        )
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

    def test_apple_endpoints_require_auth_and_save_dir(self):
        for method, path, body in (("GET", "/api/apple/status", None),
                                   ("POST", "/api/pick-dir", {}),
                                   ("POST", "/api/apple/select", {"dir": "/tmp"}),
                                   ("POST", "/api/apple/download", {"dir": "/tmp"})):
            status, _data, _hdr = self.json_call(method, path, body, token=False)
            self.assertEqual(status, 401)
        with tempfile.TemporaryDirectory() as td:
            self.server.gui.prefs_path = Path(td) / "prefs.json"
            chosen = str(Path(td) / "my-macos")
            status, data, _hdr = self.json_call("POST", "/api/apple/select", {"dir": chosen})
            self.assertEqual(status, 200, data)
            self.assertEqual(data["apple"]["dir"], chosen)
            self.assertFalse(data["apple"]["status"]["ready"])
            self.assertEqual(json.loads(self.server.gui.prefs_path.read_text())["apple_dir"], chosen)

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
        self.assertEqual(req["options"]["apple_mirror"], "")
        self.assertEqual(req["options"]["prebuilt_dir"], "")
        self.assertTrue(req["options"]["readonly_check"])
        self.assertTrue(req["options"]["verify_first"])
        self.assertFalse(req["demo"])
        # mode B/C ignore macos_gib; string digits accepted for A
        self.assertIsNone(gui.validate_run_request({"mode": "B", "options": {"macos_gib": 200}})["options"]["macos_gib"])
        self.assertEqual(gui.validate_run_request({"mode": "A", "options": {"macos_gib": "256"}})["options"]["macos_gib"], 256)
        # offline package / cache paths are optional free-form paths (cleaned, can be blank)
        opt = gui.validate_run_request({"mode": "A", "options": {
            "readonly_check": True,
            "apple_mirror": "  /Volumes/MyDisk/apple-ipsw  ",
            "prebuilt_dir": "/opt/foxshuo-prebuilt",
        }})["options"]
        self.assertEqual(opt["apple_mirror"], "/Volumes/MyDisk/apple-ipsw")
        self.assertEqual(opt["prebuilt_dir"], "/opt/foxshuo-prebuilt")
        # both are accepted empty for any mode
        b = gui.validate_run_request({"mode": "B", "options": {"apple_mirror": "", "prebuilt_dir": ""}})["options"]
        self.assertEqual((b["apple_mirror"], b["prebuilt_dir"]), ("", ""))
        # malformed offline path values are rejected like other text options
        for key in ("apple_mirror", "prebuilt_dir"):
            for bad in (123, True, ["/tmp"], "/tmp/a\x00b", "/tmp/a\nb", "x" * 5000):
                with self.assertRaises(gui.BadRequest, msg=f"{key}={bad!r}") as ctx:
                    gui.validate_run_request({"mode": "A", "options": {key: bad}})
                self.assertEqual(ctx.exception.code, "bad_option")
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


class _FakeChannel:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _RecordingHostSession:
    """Stand-in for HostSession that records run(...) keyword arguments."""

    next_state = "sealed"

    def __init__(self, channel, workdir=None, chunk=None):
        self.channel = channel
        self.workdir = workdir
        self.calls = []
        type(self).last = self

    def call(self, method, params=None):
        self.calls.append(("call", method, params))
        if method == "status":
            return {"state": self.next_state}
        return {}

    def flash_boot(self, boot_image, progress=None):
        self.calls.append(("flash_boot", len(boot_image)))
        return {"boot": {"done": True}, "final": {"done": True}, "plan": {}}

    def run(self, mode, **kwargs):
        self.calls.append((mode, kwargs))
        pending = kwargs.get("_pending_boot", False)
        return dict(
            mode=mode, dry_run=bool(kwargs.get("dry_run")), pending_boot=pending,
            plan={"macos": {"size_bytes": 128 * (1 << 30)},
                  "userdata": {"new_bytes": 48 * (1 << 30)},
                  "max_macos_gib": 160, "required_keep_bytes": 40 * (1 << 30)},
            inspect={"userdata": {"size_bytes": 200 * (1 << 30)}},
            backup={"items": {"gpt": {"size": 4096}}},
            final=None if pending else {"done": True},
        )


class RealPathTests(GuiServerBase):
    """Real-device path with a mocked serial channel: modes A/B are open, C keeps boot_image validation."""

    demo_only = False

    def _run_real(self, body, label, *, pending_boot=False):
        recorded = []

        class Recording(_RecordingHostSession):
            def run(self, mode, **kwargs):
                recorded.append((mode, dict(kwargs)))
                out = super().run(mode, **kwargs)
                out["pending_boot"] = pending_boot
                return out

        channel = _FakeChannel()
        with mock.patch.object(transport, "preflight_for_port", return_value=[]), \
                mock.patch.object(transport, "open_channel", return_value=channel), \
                mock.patch.object(session_mod, "HostSession", Recording):
            status, data, _ = self.json_call("POST", "/api/run", body)
            self.assertEqual(status, 200, data)
            job = self.wait_job(lambda j: j["status"] in ("paused", "done", "error"), label=label)
        return job, recorded, channel

    def test_real_mode_a_write_forwards_agreed_kwargs_without_boot_image(self):
        body = {"mode": "A", "options": {
            "readonly_check": False, "verify_first": True, "macos_gib": 160,
            "apple_mirror": "/mnt/apple-ipsw", "prebuilt_dir": "/opt/foxshuo/prebuilt",
            "work_dir": str(V2 / "tests" / "_unused_never_created"),
        }, "ack_write": True}
        job, recorded, channel = self._run_real(body, "real A write")
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertTrue(channel.closed)
        self.assertEqual(len(recorded), 1)
        mode, kwargs = recorded[0]
        self.assertEqual(mode, "A")
        self.assertEqual(kwargs["macos_gib"], 160)
        self.assertEqual(kwargs["apple_mirror"], "/mnt/apple-ipsw")
        self.assertEqual(kwargs["prebuilt_dir"], "/opt/foxshuo/prebuilt")
        self.assertIsNone(kwargs["boot_image"])
        self.assertFalse(kwargs["dry_run"])
        self.assertFalse(kwargs["flash_boot"])  # verify_first=True -> stop before flashing boot_a
        self.assertIsNone(job.get("error"))

    def test_real_mode_b_write_is_open_and_forwards_offline_kwargs(self):
        body = {"mode": "B", "options": {
            "readonly_check": False, "verify_first": False, "macos_gib": 160,
            "apple_mirror": "", "prebuilt_dir": "/srv/prebuilt",
        }, "ack_write": True}
        job, recorded, _ = self._run_real(body, "real B write")
        self.assertEqual(job["status"], "done", job.get("error"))
        mode, kwargs = recorded[0]
        self.assertEqual(mode, "B")
        # mode B never resizes: validation yields macos_gib=None, but the key is still forwarded
        self.assertIn("macos_gib", kwargs)
        self.assertIsNone(kwargs["macos_gib"])
        self.assertEqual(kwargs["apple_mirror"], "")
        self.assertEqual(kwargs["prebuilt_dir"], "/srv/prebuilt")
        self.assertIsNone(kwargs["boot_image"])
        self.assertTrue(kwargs["flash_boot"])  # verify_first=False -> write boot_a in this run

    def test_real_mode_a_dry_run_publishes_capacity_for_size_card(self):
        body = {"mode": "A", "options": {
            "readonly_check": True, "verify_first": True, "macos_gib": 128,
            "apple_mirror": "/cache/ipsw", "prebuilt_dir": "",
        }}
        job, recorded, _ = self._run_real(body, "real A dry")
        self.assertEqual(job["status"], "paused", job.get("error"))
        self.assertEqual(job["pending"], "confirm_write")
        cap = job["result"]["capacity"]
        self.assertEqual(cap["userdata_total_bytes"], 200 * (1 << 30))
        self.assertEqual(cap["max_macos_gib"], 160)
        self.assertEqual(cap["required_keep_bytes"], 40 * (1 << 30))
        mode, kwargs = recorded[0]
        self.assertTrue(kwargs["dry_run"])
        self.assertEqual(kwargs["apple_mirror"], "/cache/ipsw")
        self.assertEqual(kwargs["prebuilt_dir"], "")
        self.assertEqual(kwargs["macos_gib"], 128)

    def test_real_mode_c_dry_run_without_boot_image_is_allowed(self):
        body = {"mode": "C", "options": {"readonly_check": True, "verify_first": True}}
        job, recorded, _ = self._run_real(body, "real C dry")
        self.assertEqual(job["status"], "paused", job.get("error"))
        mode, kwargs = recorded[0]
        self.assertEqual(mode, "C")
        self.assertIsNone(kwargs["boot_image"])
        self.assertTrue(kwargs["dry_run"])

    def test_real_mode_c_write_without_boot_image_uses_preserve_data_upgrade(self):
        body = {"mode": "C", "options": {"readonly_check": False, "verify_first": True,
                                         "prebuilt_dir": "/srv/prebuilt"},
                "ack_write": True}
        job, recorded, channel = self._run_real(body, "real C preserve-data", pending_boot=True)
        self.assertEqual(job["status"], "paused", job.get("error"))
        self.assertEqual(job["pending"], "confirm_flash")
        self.assertTrue(channel.closed)
        mode, kwargs = recorded[0]
        self.assertEqual(mode, "C")
        self.assertIsNone(kwargs["boot_image"])
        self.assertEqual(kwargs["prebuilt_dir"], "/srv/prebuilt")
        self.assertFalse(kwargs["dry_run"])
        self.assertFalse(kwargs["flash_boot"])

    def test_real_missing_boot_image_file_is_friendly(self):
        body = {"mode": "C", "options": {"readonly_check": False, "verify_first": False,
                                         "boot_image": "/nonexistent/boot.img"}, "ack_write": True}
        job, recorded, _ = self._run_real(body, "missing boot image")
        self.assertEqual(job["status"], "error")
        self.assertEqual(job["error"]["title"], "找不到你选择的引导镜像文件")
        self.assertTrue(job["error"]["hint"])
        self.assertEqual(recorded, [])

    def test_real_mode_a_pending_boot_without_local_image_is_honest(self):
        body = {"mode": "A", "options": {
            "readonly_check": False, "verify_first": True, "macos_gib": 128,
        }, "ack_write": True}
        job, recorded, _ = self._run_real(body, "real A pending", pending_boot=True)
        self.assertEqual(job["status"], "paused", job.get("error"))
        self.assertEqual(job["pending"], "confirm_flash")
        self.assertIn("就地合成", job["detail"])
        self.assertIsNone(recorded[0][1]["boot_image"])

    def test_apple_dir_does_not_overwrite_apple_mirror(self):
        body = {"mode": "A", "options": {
            "readonly_check": False, "verify_first": False, "macos_gib": 128,
            "apple_dir": "/tmp/custom-apple-dl", "apple_mirror": "",
        }, "ack_write": True}
        job, recorded, _ = self._run_real(body, "apple dir separate")
        self.assertEqual(job["status"], "done", job.get("error"))
        _, kwargs = recorded[0]
        self.assertEqual(kwargs["apple_dir"], Path("/tmp/custom-apple-dl"))
        self.assertEqual(kwargs["apple_mirror"], "")

    def test_erase_userdata_allowed_in_mode_a_rejected_in_mode_b(self):
        st, err_data, _ = self.json_call("POST", "/api/run", {"mode": "B", "options": {"erase_userdata": True}})
        self.assertEqual(st, 400)
        self.assertEqual(err_data["error"]["code"], "bad_option")
        body = {"mode": "A", "options": {
            "readonly_check": False, "verify_first": False, "macos_gib": 128,
            "erase_userdata": True, "allow_unlisted_firmware": True,
        }, "ack_write": True}
        job, recorded, _ = self._run_real(body, "mode A erase userdata")
        self.assertEqual(job["status"], "done", job.get("error"))
        _, kwargs = recorded[0]
        self.assertTrue(kwargs["erase_userdata"])
        self.assertTrue(kwargs["allow_unlisted_firmware"])

    def test_confirm_flash_handles_both_sealed_and_new_states(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_gui_flash_") as td:
            boot_path = Path(td) / "pending.img"
            boot_path.write_bytes(b"\x5a" * (96 * 1024 * 1024))
            for agent_state in ("sealed", "new"):
                recorded_calls = []

                class StatefulRecording(_RecordingHostSession):
                    next_state = agent_state

                    def call(self, method, params=None):
                        res = super().call(method, params)
                        recorded_calls.extend(self.calls[-1:])
                        return res

                    def flash_boot(self, boot_image, progress=None):
                        res = super().flash_boot(boot_image, progress=progress)
                        recorded_calls.extend(self.calls[-1:])
                        return res

                    def run(self, mode, **kwargs):
                        out = super().run(mode, **kwargs)
                        if not recorded_calls:
                            out["pending_boot"] = True
                            out["boot_a_pending_path"] = str(boot_path)
                        else:
                            out["pending_boot"] = False
                        recorded_calls.append(("run", mode, dict(kwargs)))
                        return out

                channel = _FakeChannel()
                body = {"mode": "A", "options": {
                    "readonly_check": False, "verify_first": True, "macos_gib": 128,
                }, "ack_write": True}
                with mock.patch.object(transport, "preflight_for_port", return_value=[]), \
                        mock.patch.object(transport, "open_channel", return_value=channel), \
                        mock.patch.object(session_mod, "HostSession", StatefulRecording):
                    st, data, _ = self.json_call("POST", "/api/run", body)
                    self.assertEqual(st, 200, data)
                    paused = self.wait_job(lambda j: j["status"] == "paused", label=f"pause-{agent_state}")
                    self.assertEqual(paused["pending"], "confirm_flash")
                    st2, data2, _ = self.json_call("POST", "/api/confirm-flash", {})
                    self.assertEqual(st2, 200, data2)
                    done = self.wait_job(lambda j: j["status"] in ("done", "error"), label=f"done-{agent_state}")
                    self.assertEqual(done["status"], "done", done.get("error"))
                if agent_state == "sealed":
                    self.assertTrue(any(c[0] == "flash_boot" for c in recorded_calls), recorded_calls)
                else:
                    self.assertTrue(any(c[0] == "run" and c[1] == "C" and c[2].get("flash_boot") for c in recorded_calls),
                                    recorded_calls)


class CliHostRunTests(unittest.TestCase):
    """host-run: modes A/B open without --boot-image and forwards the new kwargs."""

    def _run_cli(self, argv, result=None):
        recorded = []
        channel = _FakeChannel()

        class Recording(_RecordingHostSession):
            def run(self, mode, **kwargs):
                recorded.append((mode, dict(kwargs)))
                out = super().run(mode, **kwargs)
                if result is not None:
                    out.update(result)
                return out

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(transport, "preflight_for_port", return_value=[]), \
                mock.patch.object(transport, "open_channel", return_value=channel), \
                mock.patch.object(session_mod, "HostSession", Recording), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
        return rc, recorded, out.getvalue(), err.getvalue()

    def test_host_run_mode_a_without_boot_image_forwards_new_args(self):
        rc, recorded, out, err = self._run_cli([
            "host-run", "--mode", "A", "--macos-gib", "160",
            "--apple-mirror", "/data/apple-ipsw", "--prebuilt-dir", "/data/prebuilt",
        ])
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(recorded), 1)
        mode, kw = recorded[0]
        self.assertEqual(mode, "A")
        self.assertEqual(kw["macos_gib"], 160)
        self.assertEqual(kw["apple_mirror"], "/data/apple-ipsw")
        self.assertEqual(kw["prebuilt_dir"], "/data/prebuilt")
        self.assertIsNone(kw["boot_image"])
        self.assertFalse(kw["dry_run"])
        self.assertIn("HOST-RUN OK", out)

    def test_host_run_mode_b_without_boot_image_is_open(self):
        rc, recorded, out, err = self._run_cli([
            "host-run", "--mode", "B", "--prebuilt-dir", "/data/prebuilt",
        ])
        self.assertEqual(rc, 0, err)
        mode, kw = recorded[0]
        self.assertEqual(mode, "B")
        self.assertIsNone(kw["boot_image"])
        self.assertIsNone(kw["macos_gib"])
        self.assertEqual(kw["apple_mirror"], "")
        self.assertEqual(kw["prebuilt_dir"], "/data/prebuilt")
        self.assertIn("HOST-RUN OK", out)

    def test_host_run_mode_c_without_boot_image_is_open(self):
        rc, recorded, out, err = self._run_cli(["host-run", "--mode", "C", "--prebuilt-dir", "/data/prebuilt"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(recorded), 1)
        mode, kw = recorded[0]
        self.assertEqual(mode, "C")
        self.assertIsNone(kw["boot_image"])
        self.assertEqual(kw["prebuilt_dir"], "/data/prebuilt")
        self.assertIn("HOST-RUN OK", out)

    def test_host_run_flash_only_requires_boot_image(self):
        rc, recorded, out, err = self._run_cli(["host-run", "--mode", "B", "--flash-only"])
        self.assertEqual(rc, 2)
        self.assertEqual(recorded, [])
        self.assertIn("--flash-only needs --boot-image", err)

    def test_host_run_mode_a_dry_run_forwards_args(self):
        rc, recorded, out, err = self._run_cli([
            "host-run", "--mode", "A", "--dry-run", "--macos-gib", "96",
            "--apple-mirror", "/mnt/ipsw", "--prebuilt-dir", "/mnt/prebuilt",
        ])
        self.assertEqual(rc, 0, err)
        mode, kw = recorded[0]
        self.assertEqual((mode, kw["macos_gib"], kw["apple_mirror"], kw["prebuilt_dir"], kw["dry_run"]),
                         ("A", 96, "/mnt/ipsw", "/mnt/prebuilt", True))

    def test_host_run_help_lists_offline_and_size_options(self):
        help_text = cli.build_parser().format_help()
        # find the host-run subparser by parsing --help output of the parser action
        sub = [a for a in cli.build_parser()._subparsers._group_actions[0].choices.items()
               if a[0] == "host-run"][0][1]
        text = sub.format_help()
        for flag in ("--macos-gib", "--apple-mirror", "--prebuilt-dir", "--boot-image"):
            self.assertIn(flag, text)
        self.assertIn("mode A", text)
        self.assertIn("Apple IPSW", text)
        self.assertIn("prebuilt", text)
        self.assertTrue(help_text)

    def test_session_run_kwargs_filter_keeps_legacy_signature_working(self):
        def legacy_run(self, mode, *, boot_image=None, macos_gib=None, dry_run=False):
            return None

        out = cli._session_run_kwargs(legacy_run, dict(macos_gib=128, apple_mirror="/x", prebuilt_dir="/y"))
        self.assertEqual(out, {"macos_gib": 128})

        def modern_run(self, mode, **kwargs):
            return None

        out = gui._session_run_kwargs(modern_run, dict(macos_gib=128, apple_mirror="/x", prebuilt_dir="/y"))
        self.assertEqual(out, {"macos_gib": 128, "apple_mirror": "/x", "prebuilt_dir": "/y"})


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
        # modes A/B/C real entry are all open without mandatory boot_image
        self.assertNotIn("real_ab_unsupported", source)
        self.assertNotIn('boot_image_missing", "还缺少引导镜像', source)
        self.assertIn("apple_mirror", gui.OPTION_KEYS)
        self.assertIn("prebuilt_dir", gui.OPTION_KEYS)
        self.assertIn("安卓数据和分区表完全不动", source)
        self.assertIn("仅重写 macOS 系统盘并更新引导", source)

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

    def test_frontend_macos_size_card_and_offline_inputs(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        css = (STATIC / "app.css").read_text(encoding="utf-8")
        # size card lives on the main page (visible for mode A) and no longer inside 高级选项
        self.assertIn('id="mode-a-size"', html)
        self.assertLess(html.index('id="mode-a-size"'), html.index('id="advanced"'))
        card = html.split('id="mode-a-size"', 1)[1].split("</section>", 1)[0]
        adv = html.split('id="advanced"', 1)[1].split("</details>", 1)[0]
        for needle in ('data-gib="64"', 'data-gib="96"', 'data-gib="128"', 'data-gib="160"',
                       'id="opt-gib-range"', 'id="opt-gib"', 'id="gib-estimate"',
                       'id="gib-warning"', "macOS 分区大小"):
            self.assertIn(needle, card, needle)
        self.assertNotIn('id="opt-gib"', adv)
        # offline cache / prebuilt directory inputs are optional fields in 高级选项
        for needle in ('id="opt-apple-mirror"', 'id="opt-prebuilt-dir"', "--apple-mirror", "--prebuilt-dir",
                       "dist/", "out/dist/"):
            self.assertIn(needle, adv, needle)
        # mode B wording is honest: Android data + partition table untouched, only macOS disk/boot rewritten
        self.assertIn("安卓数据和分区表完全不动", html)
        self.assertIn("仅重写 macOS 系统盘并更新引导", html)
        # live estimate + guard rails in JS
        for needle in ("macOS 分得", "安卓剩余约", "max_macos_gib", "MIN_GIB", "HARD_MAX_GIB",
                       "apple_mirror", "prebuilt_dir", "opt-gib-range", "data-gib", "mode-a-size"):
            self.assertIn(needle, js, needle)
        # styling present (accent estimate / warning state)
        self.assertIn(".size-card", css)
        self.assertIn(".gib-preset.selected", css)
        self.assertIn(".size-estimate", css)

    def test_cli_gui_subcommand_help(self):
        proc = subprocess.run([sys.executable, "-m", "foxshuo", "gui", "--help"],
                              cwd=str(V2), env={"PYTHONPATH": str(V2 / "src" / "installer"),
                                                "PATH": "/usr/bin:/bin:/usr/local/bin"},
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--demo", proc.stdout)
        self.assertIn("--port", proc.stdout)

    def test_apple_package_card_frontend_present(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        css = (STATIC / "app.css").read_text(encoding="utf-8")
        for needle in ('id="apple-panel"', 'id="opt-apple-dir"', 'id="apple-pick-btn"',
                       'id="apple-dl-btn"', 'id="apple-cancel-btn"'):
            self.assertIn(needle, html, needle)
        for needle in ('/api/pick-dir', '/api/apple/select', '/api/apple/download', '/api/apple/cancel'):
            self.assertIn(needle, js, needle)
        self.assertIn(".apple-card", css)
        self.assertIn('id="opt-erase-userdata"', html)
        self.assertNotIn('$("#opt-apple-mirror").value =', js)

    def test_beginner_ui_reboot_pending_and_creds_present(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        for needle in ('id="pending-banner"', 'id="mode-c-boot"', 'id="result-creds"',
                       'id="reboot-tablet-btn"', 'id="modal-erase-row"', 'id="retry-erase-btn"',
                       'zhiyu', '电源键 + 音量减'):
            self.assertIn(needle, html, needle)
        for needle in ('/api/device/reboot', 'erase_userdata', 'renderBootCandidates'):
            self.assertIn(needle, js, needle)

    def test_badge_adb_fastboot_and_summarize_plan_wipe(self):
        real_ctrl = gui.GuiController(demo_only=False)
        with mock.patch.object(real_ctrl, "_ports", return_value=[]), \
             mock.patch.object(real_ctrl, "_fastboot_devices", return_value=[]), \
             mock.patch.object(real_ctrl, "_adb_devices", return_value=["SER123"]):
            self.assertEqual(real_ctrl._badge(None, ports=[]), dict(kind="fastboot", label="Android 已连接 (ADB)"))
        with mock.patch.object(real_ctrl, "_ports", return_value=["/dev/cu.usbmodem1"]):
            self.assertEqual(real_ctrl._badge(None, ports=["/dev/cu.usbmodem1"]), dict(kind="serial", label="串口已就绪"))
        wipe_lines = gui.summarize_plan("A", {"userdata": {"new_bytes": 80 << 30}, "macos": {"size_bytes": 128 << 30}},
                                        erase_userdata=True)
        self.assertTrue(any("清空重建" in s for s in wipe_lines), wipe_lines)

    def test_unlisted_firmware_error_and_platform_tool_lookup(self):
        import os
        err = gui.friendly_error(RuntimeError("firmware verification failed: sha256 abc not in 3 accepted digest(s)"))
        self.assertIn("暂未收录", err["title"])
        self.assertIn("允许未收录", err["hint"])
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="retry-unlisted-btn"', html)
        self.assertIn('retry-unlisted-btn', js)
        with tempfile.TemporaryDirectory() as td:
            pt = Path(td) / "platform-tools"
            pt.mkdir()
            fake = pt / "fastboot"
            fake.write_text("#!/bin/sh\n", encoding="utf-8")
            with mock.patch("shutil.which", return_value=None):
                old = Path.cwd()
                os.chdir(td)
                try:
                    got = gui.GuiController._find_platform_tool("fastboot")
                    self.assertIsNotNone(got)
                    self.assertEqual(Path(got).resolve(), fake.resolve())
                finally:
                    os.chdir(old)

class BeginnerUXServerTests(GuiServerBase):
    def test_device_reboot_endpoint_and_inline_erase_validation(self):
        status, data, _ = self.json_call("POST", "/api/device/reboot", {"target": "normal"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["method"], "demo")
        status_bad, data_bad, _ = self.json_call("POST", "/api/device/reboot", {"target": "recovery"})
        self.assertEqual(status_bad, 400, data_bad)
        status_auth, _, _ = self.json_call("POST", "/api/device/reboot", {"target": "normal"}, token=False)
        self.assertEqual(status_auth, 401)
        status_cw, data_cw, _ = self.json_call("POST", "/api/confirm-write",
                                               {"ack_write": True, "erase_userdata": "yes"})
        self.assertEqual(status_cw, 400, data_cw)


if __name__ == "__main__":
    unittest.main()
