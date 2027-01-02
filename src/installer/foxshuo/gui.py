# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Friendly local web GUI for foxshuoInstaller v2 (pure standard library, browser based).

Run:  python3 -m foxshuo gui [--demo] [--port 0] [--no-browser]
      PYTHONPATH=src/installer python3 -m foxshuo gui

Design:
  * one `http.server.ThreadingHTTPServer` bound to 127.0.0.1 on a random port
  * every `/api/*` call requires the random per-process `X-Foxshuo-Token` header (plus a
    same-origin `Origin` check on POST); the token is never written to logs or responses
  * static UI lives in `gui_static/` (index.html, app.css, app.js) and uses no external assets
  * all real transactions reuse `transport.open_channel` + `HostSession` (no duplicated
    transaction logic); the mode whitelist is strictly A / B / C and the request validator
    accepts only known option keys, so there is no way to reach the spare boot slot or to
    skip the mandatory backup gate through the API
  * the built-in demo mode drives the *real* host/agent/session stack against a temporary
    synthetic disk (same fixtures as the unit tests) so the UI can be experienced without a
    device; fake asset writes only go to a private temp directory that is deleted afterwards
"""
from __future__ import annotations

import copy
import hmac
import inspect
import json
import platform
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import __version__

TITLE = "小新 GT13 双系统安装器"
STATIC_DIR = Path(__file__).resolve().parent / "gui_static"
HOST = "127.0.0.1"
ALLOWED_MODES = ("A", "B", "C")
TOP_KEYS = frozenset({"mode", "demo", "auto", "options", "ack_write"})
OPTION_KEYS = frozenset({"readonly_check", "verify_first", "port", "boot_image", "work_dir", "macos_gib",
                         "apple_dir", "apple_mirror", "prebuilt_dir",
                         "erase_userdata", "allow_unlisted_firmware"})
PHASE_MESSAGES = {
    "inspect": "正在读取平板信息与方案（看到小企鹅+跑码即串口已就绪）", "prebuilt": "正在校验本地系统组件",
    "apple_download": "正在获取 Apple 恢复镜像", "backup": "正在备份原有引导和分区表（很安全）",
    "gpt": "正在划出 macOS 分区空间", "transfer": "正在传输 macOS 系统镜像到平板（约 13 GB，请勿拔线）",
    "store": "正在写入 macOS 系统盘", "assemble": "正在平板内组装 macOS 系统与引导",
    "extract_firmware": "正在从平板提取硬件驱动固件（需几十秒）",
    "verify": "正在校验传输过去的系统组件",
    "decrypt": "正在平板内解密 Apple 系统镜像（约 1~2 分钟）",
    "prepare": "正在整理驱动配置与解压苹果内核",
    "system_disk": "正在平板内写入 macOS 系统盘（约 3~5 分钟，平板黑屏/静止属正常，切勿拔线）",
    "project": "正在注入硬件驱动并计算 TrustCache 签名",
    "kc_adt": "正在链接 macOS 内核与设备树",
    "seal": "正在做磁盘全盘校验并封存系统（apfsck 约需 3~4 分钟，请耐心等待）",
    "boot_pull": "正在把待试启动引导回传到电脑", "pending": "已暂停：等待免刷验证确认",
    "boot": "正在写入 boot_a 正式引导并回读校验", "finalize": "正在执行最后全盘核对",
}
MAX_BODY = 64 * 1024
MAX_GIB = 1024
MIN_GIB = 64
STEP_TITLES = {1: "连接检测", 2: "完整备份", 3: "分区 / 系统准备", 4: "写入与校验", 5: "完成"}
PHASE_STEP = {
    "inspect": 1, "prebuilt": 1, "apple_download": 1,
    "backup": 2,
    "gpt": 3, "transfer": 3, "store": 3, "assemble": 3, "extract_firmware": 3, "verify": 3, "decrypt": 3, "prepare": 3,
    "system_disk": 4, "project": 4, "kc_adt": 4, "seal": 4, "boot_pull": 4, "pending": 4, "boot": 4,
    "finalize": 5,
}
PHASE_RANGE = {
    "inspect": (0, 10), "prebuilt": (10, 14), "apple_download": (14, 18),
    "backup": (18, 32),
    "gpt": (32, 41), "transfer": (41, 53), "store": (41, 64), "assemble": (53, 53),
    "extract_firmware": (53, 55), "verify": (55, 56), "decrypt": (56, 62), "prepare": (62, 64),
    "system_disk": (64, 75), "project": (75, 80), "kc_adt": (80, 83), "seal": (83, 88),
    "boot_pull": (88, 92), "pending": (92, 92), "boot": (88, 94),
    "finalize": (94, 100),
}
STEP_BASE = {1: 0, 2: 18, 3: 41, 4: 64, 5: 87}
STEP_SPAN = {1: 18, 2: 23, 3: 23, 4: 23, 5: 13}

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}


class BadRequest(Exception):
    def __init__(self, code: str, message: str, hint: str = "", status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.status = status


class _Stopped(Exception):
    pass


def validate_run_request(payload, *, demo_only: bool = False) -> dict:
    """Strict whitelist validation. Raises BadRequest with a human readable reason."""
    if not isinstance(payload, dict):
        raise BadRequest("bad_json", "请求格式不正确", "请刷新页面后重试。")
    unknown = sorted(set(payload) - TOP_KEYS)
    if unknown:
        raise BadRequest("bad_field", "请求里包含不支持的选项", "请刷新页面后重试；界面不会发送额外的危险指令。")
    mode = payload.get("mode")
    if not isinstance(mode, str) or mode not in ALLOWED_MODES:
        raise BadRequest("bad_mode", "只能选择模式 A、B 或 C", "请在上方三张卡片里重新选择安装方式。")
    demo = payload.get("demo", False)
    if not isinstance(demo, bool):
        raise BadRequest("bad_field", "demo 参数格式不正确", "请刷新页面后重试。")
    if demo_only:
        demo = True
    auto = payload.get("auto", False)
    if not isinstance(auto, bool):
        raise BadRequest("bad_field", "auto 参数格式不正确", "请刷新页面后重试。")
    if auto and not demo:
        raise BadRequest("bad_field", "自动播放仅用于演示模式", "真机写入必须逐步确认，不能自动执行。")
    opts = payload.get("options", {})
    if opts is None:
        opts = {}
    if not isinstance(opts, dict):
        raise BadRequest("bad_option", "高级选项格式不正确", "请展开“高级选项”检查输入。")
    unknown_opt = sorted(set(opts) - OPTION_KEYS)
    if unknown_opt:
        raise BadRequest("bad_option", "高级选项里有不支持的设置", "请只使用界面上提供的开关与输入框。")
    out: dict = {}
    for key in ("readonly_check", "verify_first"):
        value = opts.get(key, True)
        if not isinstance(value, bool):
            raise BadRequest("bad_option", f"{key} 只能是开或关", "请刷新页面后重试。")
        out[key] = value
    for key in ("erase_userdata", "allow_unlisted_firmware"):
        value = opts.get(key, False)
        if not isinstance(value, bool):
            raise BadRequest("bad_option", f"{key} 只能是开或关", "请刷新页面后重试。")
        out[key] = value
    if out["erase_userdata"] and mode != "A":
        raise BadRequest("bad_option", "只有模式 A 允许清空 userdata",
                         "模式 B 和模式 C 严禁清空用户数据。")
    out["port"] = _clean_text(opts.get("port"), "串口", 200, allow_empty=True)
    out["boot_image"] = _clean_text(opts.get("boot_image"), "引导镜像路径", 4096, allow_empty=True)
    out["work_dir"] = _clean_text(opts.get("work_dir"), "工作目录", 4096, allow_empty=True)
    out["apple_dir"] = _clean_text(opts.get("apple_dir"), "Apple 镜像目录", 4096, allow_empty=True)
    out["apple_mirror"] = _clean_text(opts.get("apple_mirror"), "Apple 离线镜像目录", 4096, allow_empty=True)
    out["prebuilt_dir"] = _clean_text(opts.get("prebuilt_dir"), "prebuilt 包目录", 4096, allow_empty=True)
    gib = opts.get("macos_gib")
    if gib is None or gib == "":
        out["macos_gib"] = 128
    else:
        if isinstance(gib, bool) or not isinstance(gib, int):
            if isinstance(gib, str) and gib.strip().isdigit():
                gib = int(gib.strip())
            else:
                raise BadRequest("bad_option", "macOS 容量需要填整数（单位 GiB）", "例如填 128。")
        if not MIN_GIB <= gib <= MAX_GIB:
            raise BadRequest("bad_option", f"macOS 容量需要在 {MIN_GIB}–{MAX_GIB} GiB 之间",
                             "首次安装建议保持默认 128 GiB。")
        out["macos_gib"] = gib
    if mode != "A":
        out["macos_gib"] = None
    ack_write = payload.get("ack_write", False)
    if not isinstance(ack_write, bool):
        raise BadRequest("bad_field", "确认参数格式不正确", "请重新点击确认按钮。")
    if auto:
        out["readonly_check"] = False
        out["verify_first"] = False
        ack_write = True
    if not out["readonly_check"] and not ack_write:
        raise BadRequest("confirm_required", "写入前需要再确认一次",
                         "请在确认弹窗里勾选“我已了解”，或先选择只读体检。")
    return dict(mode=mode, demo=demo, auto=auto, options=out, ack_write=ack_write)


def _clean_text(value, label: str, max_len: int, *, allow_empty: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise BadRequest("bad_option", f"{label}格式不正确", "请检查后重试。")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise BadRequest("bad_option", f"{label}里包含不可见的控制字符", "请重新输入。")
    text = value.strip()
    if len(text) > max_len:
        raise BadRequest("bad_option", f"{label}太长了", "请缩短后重试。")
    if not allow_empty and not text:
        raise BadRequest("bad_option", f"请填写{label}", "")
    return text


def _session_run_kwargs(run_callable, kwargs: dict) -> dict:
    """Forward agreed keyword arguments to session.run when the host session supports them.

    Newer HostSession.run() accepts apple_mirror / prebuilt_dir; older ones only know
    macos_gib.  Filtering by signature keeps both working while still passing every agreed
    key through to any implementation that declares it (or takes **kwargs, e.g. test doubles).
    """
    try:
        params = inspect.signature(run_callable).parameters
    except (TypeError, ValueError):
        return dict(kwargs)
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return dict(kwargs)
    return {key: value for key, value in kwargs.items() if key in params}


def capacity_summary(result: dict) -> dict:
    """Extract userdata total / required keep / safe macOS ceiling from a dry-run result."""
    plan = result.get("plan") or {}
    inspection = result.get("inspect") or {}
    userdata = inspection.get("userdata") or {}
    total = userdata.get("size_bytes")
    max_gib = plan.get("max_macos_gib")
    keep = plan.get("required_keep_bytes")
    macos = plan.get("macos") or {}
    planned = macos.get("size_bytes")
    out: dict = {}
    if isinstance(total, int) and total > 0:
        out["userdata_total_bytes"] = total
    if isinstance(max_gib, int) and max_gib >= 0:
        out["max_macos_gib"] = max_gib
    if isinstance(keep, int) and keep > 0:
        out["required_keep_bytes"] = keep
    if isinstance(planned, int) and planned > 0:
        out["planned_macos_bytes"] = planned
    return out


# ---------------------------------------------------------------------------------------------
# friendly errors
# ---------------------------------------------------------------------------------------------

def friendly_error(exc: BaseException) -> dict:
    """Turn a technical exception into plain language + a concrete next step."""
    name = type(exc).__name__
    text = str(exc)
    low = text.lower()
    code = getattr(exc, "code", "") or ""
    title, hint = "操作没有完成", "请查看详细日志；如果反复失败，请重新连接数据线后再试。"
    if isinstance(exc, BadRequest):
        return dict(title=exc.message, message=exc.message, hint=exc.hint, detail=f"{exc.code}: {exc.message}")
    if isinstance(exc, PermissionError):
        title = "电脑还没有权限访问平板的串口"
        hint = "按下面的提示安装一次串口规则文件（只需要做一次），然后重新插拔数据线并点“刷新检测”。"
    elif code == "wrong_device" or "product" in low and "tb378fc" in low:
        title = "连接的设备不是小新 GT13（TB378FC）"
        hint = "请确认数据线插在平板的 USB-C 数据口上，并重新进入安装器引导后重试。"
    elif code == "userdata_unknown":
        title = "这台平板的安卓数据已加密，需要确认后才可重分盘"
        hint = ("原厂安卓默认开启硬件加密，无法在不擦除的前提下缩小安卓分区。"
                "如果你是第一次安装双系统且已备份好安卓里的资料，请在下方勾选“允许清空已加密的 Android userdata”再试；"
                "如果平板里已有 macOS 分区，请选“模式 B”。")
    elif code == "plan_failed":
        title = "当前设备状态不适合这个安装模式"
        if any(tok in low for tok in ("dual", "macos", "mode b", "mode c")):
            hint = "模式 B / C 需要平板上已经存在我们的 macOS 分区；首次安装请先选择模式 A。"
        elif any(tok in low for tok in ("space", "shrink", "userdata", "too large", "too small")):
            hint = "剩余可用空间不足或所选 macOS 容量超出安全上限，请调小 macOS 容量（或清理安卓空间）后重试。"
        else:
            hint = f"请检查设备状态与所选模式是否匹配（详情：{exc.message}）。"
    elif "not found" in low and ("serial" in low or "port" in low):
        title = "没有找到平板"
        hint = "请检查 USB 数据线，确认平板已启动到 installer.img（若刚做完 fastboot boot 测试，请重进 Fastboot 执行 fastboot boot installer.img 打开串口后再点“刷新检测”或继续）。"
    elif "multiple serial" in low:
        title = "发现了多个串口，不知道该用哪一个"
        hint = "展开“高级选项”，在“串口”里手动选择属于你平板的那一个。"
    elif "multiplex" in low or "exclusive" in low or "busy" in low:
        title = "串口正被其他程序占用"
        hint = "请关闭正在使用平板的其它工具（如 fastboot 窗口、串口助手），再重试。"
    elif "boot_a image rejected" in low or "boot image" in low or "boot_a" in low and "expected" in low:
        title = "引导镜像校验没通过"
        hint = "请确认高级选项里选择的 .img 是本次发布配套的引导镜像（96 MiB），不要用其它版本。"
    elif "no kernel source" in low:
        title = "缺少可用的引导镜像"
        hint = "展开“高级选项”，在“引导镜像（--boot-image）”里选择一个 96 MiB 的 .img 文件。"
    elif "timeout" in low or "timed out" in low:
        title = "等待平板响应超时"
        hint = "请保持数据线连接，确认平板屏幕没有熄灭，然后重新开始。"
    elif "backup" in low:
        title = "备份没有完成"
        hint = "请确认备份目录有足够空间且可写；如果目录里已有旧的备份，请换一个新的工作目录。"
    elif ("firmware" in low and ("mismatch" in low or "accepted digest" in low or "verification" in low)) or "accepted digest" in low:
        title = "当前平板的安卓系统版本较新，驱动固件暂未收录"
        hint = ("安装器默认收录了 ZUXOS .169 / .278 / .320。你的平板可能是更新的官方 OTA 版本。"
                "请点击下方「开启未收录固件兼容模式并重试」（或在“高级选项”勾选“允许未收录的原厂固件版本”），"
                "通过完整性结构校验并配合免刷试启动一样可安全安装。")
    return dict(title=title, message=text or name, hint=hint, detail=f"{name}: {text}")


def summarize_plan(mode: str, plan: dict, *, erase_userdata: bool = False) -> list[str]:
    """A few short lines for the human summary card."""
    lines: list[str] = []
    try:
        macos = plan.get("macos") or {}
        if mode == "A":
            userdata = plan.get("userdata") or {}
            wiping = bool(erase_userdata or plan.get("requires_erase_userdata"))
            if userdata.get("new_bytes"):
                gib = userdata["new_bytes"] / (1024 ** 3)
                if wiping:
                    lines.append(f"安卓数据分区将清空重建约 {gib:.1f} GiB（首次开机需重建系统，请确认已备份）")
                else:
                    lines.append(f"安卓数据分区保留约 {gib:.1f} GiB（不乱删数据）")
            if macos.get("size_bytes"):
                lines.append(f"新建 macOS 空间约 {macos['size_bytes'] / (1024 ** 3):.1f} GiB")
            lines.append("分区表会被安全更新，受保护分区保持原样")
        elif mode == "B":
            if macos.get("size_bytes"):
                lines.append(f"现有 macOS 空间约 {macos['size_bytes'] / (1024 ** 3):.1f} GiB")
            lines.append("安卓数据和分区表完全不动")
            lines.append("仅重写 macOS 系统盘并更新引导")
        else:
            lines.append("分区表、macOS 系统盘与所有数据都不会改动")
            lines.append("只更新引导（boot）与驱动参数")
    except Exception:
        pass
    return lines


# ---------------------------------------------------------------------------------------------
# demo runtime (real host<->agent session on synthetic files in a temp dir)
# ---------------------------------------------------------------------------------------------

_DEMO_BOOT_LOCK = threading.Lock()
_DEMO_BOOT_CACHE: dict[str, bytes] = {}
_DEMO_CHUNK = 1024 * 1024
_DEMO_USED = 20 << 30


def _demo_stock_boot() -> bytes:
    from . import boot_pack as bp
    kernel_len = 4096
    kernel = bytearray(kernel_len)
    struct.pack_into("<I", kernel, 0, 0xFA405A4D)
    struct.pack_into("<I", kernel, 4, 0x14729019)
    kernel[0x38:0x3C] = bp.ARM64_IMAGE_MAGIC
    struct.pack_into("<Q", kernel, 0x10, kernel_len)
    page = bytearray(4096)
    page[0:8] = bp.BOOT_MAGIC
    struct.pack_into("<4I", page, 8, kernel_len, 0, 0, bp.BOOT_HEADER_SIZE)
    struct.pack_into("<I", page, 40, bp.BOOT_HEADER_VERSION)
    return bytes(page) + bytes(kernel)


def _demo_parts() -> dict:
    from . import boot_pack as bp
    from . import boot_parts as bparts
    unit_a = bytes((i * 7 + 3) & 0xFF for i in range(4096))
    unit_b = bytes((i * 13 + 5) & 0xFF for i in range(4096))
    frame_macos = (unit_a * (bp.FRAME_BYTES // 4096 + 1))[:bp.FRAME_BYTES]
    frame_android = (unit_b * (bp.FRAME_BYTES // 4096 + 1))[:bp.FRAME_BYTES]
    stage0 = bytearray(7544)
    stage0[bp.STAGE0_META_IN_BLOB:bp.STAGE0_META_IN_BLOB + 16] = bp.STAGE0_MAGIC
    stage0[-16:] = b"\x5a" * 16
    adt = (b"ADT\x00\x01<key>PropertyMatch</key><dict><key>UUID</key><string>"
           + bp.DEFAULT_SYSTEM_UUID.encode("ascii") + b"</string></dict>" + b"\x00" * 64)
    shim = bytearray(0x4000)
    shim[0x38:0x3C] = bp.ARM64_IMAGE_MAGIC
    struct.pack_into("<Q", shim, 0x10, len(shim))
    return {
        bparts.STAGE0: bytes(stage0),
        bparts.FRAME_MACOS: frame_macos,
        bparts.FRAME_ANDROID: frame_android,
        bparts.SHIM: bytes(shim),
        bparts.ADT: adt,
        bparts.SEED: b"DBRDISK1" + b"\x00" * 24,
        bparts.TRUST: b"TRUST" * 4,
        bparts.KC_RAW: b"\x11\x22\x33\x44" * 512,
    }


def _demo_boot_image() -> bytes:
    with _DEMO_BOOT_LOCK:
        cached = _DEMO_BOOT_CACHE.get("image")
        if cached is not None:
            return cached
        from .boot_parts import assemble_boot_a
        image = assemble_boot_a(_demo_parts(), _demo_stock_boot())
        _DEMO_BOOT_CACHE["image"] = image
        return image


def _demo_stock_table(board):
    from .device_check import ANDROID_USERDATA_GUID
    from .gpt import Entry, PartitionTable, geometry
    total = board.disk_sectors
    first, last = geometry(total, board.sector_bytes)
    table = PartitionTable(sector=board.sector_bytes, total_sectors=total,
                           disk_guid="C9719D7A-FB83-38C1-8675-2C3E077EE972",
                           first_usable=first, last_usable=last)
    entries = []
    for part in board.protected:
        entries.append(Entry(type_guid=part.type_guid,
                             unique_guid=f"00000000-0000-4000-8000-{part.number:012d}",
                             first=part.first, last=part.last, attributes=0, name=part.name))
    entries.append(Entry(type_guid=ANDROID_USERDATA_GUID,
                         unique_guid="00000000-0000-4000-8000-000000000018",
                         first=board.userdata_first, last=last, attributes=0, name="userdata"))
    for index, entry in enumerate(entries):
        table.set_entry(index + 1, entry)
    return table


def _demo_store_payload(geometry: dict) -> tuple[bytes, list]:
    from .store import PAGE
    bitmap = bytearray(int(geometry["bitmap_blocks"]) * PAGE)
    chunks = []
    for index, page in enumerate((0, 5, 17)):
        for p in (page, page + 1):
            bitmap[p >> 3] |= 1 << (p & 7)
        chunks.append((page, bytes([0x41 + index]) * (2 * PAGE)))
    return bytes(bitmap), chunks


class _DemoRuntime:
    """A complete, disposable host<->agent session on synthetic files."""

    def __init__(self, mode: str):
        from .agent import TabletAgent
        from .board import load_board
        from .device_check import inspect_table
        from .disk import open_disk
        from .gpt import read_table, write_table
        from .plan import plan_install
        from .session import HostSession
        from .wire import Channel
        self.board = load_board()
        self.mode = mode
        self.tmp = Path(tempfile.mkdtemp(prefix="foxshuo_gui_demo_"))
        self.disk_path = self.tmp / "disk.img"
        self.boot_a_path = self.tmp / "boot_a.img"
        self.boot_b_path = self.tmp / "boot_b.img"
        self.work = self.tmp / "work"
        try:
            self._build_disk(mode, plan_install, inspect_table, read_table, write_table, open_disk)
            self.boot_image = _demo_boot_image()
            self.disk = open_disk(self.disk_path, writable=True)
            self.boot_a = open_disk(self.boot_a_path, writable=True)
            self.boot_b = open_disk(self.boot_b_path, writable=False)
            self.resized: list = []
            self.agent = TabletAgent(self.disk, self.board, boot_a=self.boot_a, boot_b=self.boot_b,
                                     fs_resizer=lambda new_bytes, fs_type: self.resized.append((new_bytes, fs_type)),
                                     device={"product": "TB378FC", "serial": "DEMO-GT13"})
            self.sock_l, self.sock_r = socket.socketpair()
            self.server = Channel(self.sock_r.makefile("rb"), self.sock_r.makefile("wb"), name="demo-agent")
            self.client = Channel(self.sock_l.makefile("rb"), self.sock_l.makefile("wb"), name="demo-host")
            self.thread = threading.Thread(target=self.server.serve, args=(self.agent.handle,), daemon=True)
            self.thread.start()
            self.session = HostSession(self.client, workdir=self.work, chunk=_DEMO_CHUNK)
            self.closed = False
        except Exception:
            self.close()
            raise

    def _build_disk(self, mode, plan_install, inspect_table, read_table, write_table, open_disk):
        from .gpt import protective_mbr
        board = self.board
        total = board.disk_sectors
        sector = board.sector_bytes
        with open(self.disk_path, "wb") as handle:
            handle.truncate(total * sector)
        for path, size in ((self.boot_a_path, 96 * 1024 * 1024), (self.boot_b_path, 96 * 1024 * 1024)):
            with open(path, "wb") as handle:
                handle.truncate(size)
        table = _demo_stock_table(board)
        if mode in ("B", "C"):
            table = plan_install(table, board, userdata_used_bytes=_DEMO_USED).table_new
        with open_disk(self.disk_path, writable=True) as disk:
            disk.write(0, protective_mbr(total))
            write_table(disk, table)
            disk.flush()
        if mode == "A":
            self.plan_hint = None
        else:
            with open_disk(self.disk_path, writable=False) as disk:
                _ = inspect_table(read_table(disk, sector=sector), board)

    def store(self, plan: dict) -> tuple[bytes, list]:
        return _demo_store_payload(plan["geometry"])

    def close(self) -> None:
        if getattr(self, "closed", True):
            return
        self.closed = True
        try:
            if getattr(self, "client", None) is not None:
                try:
                    self.client.close()
                except Exception:
                    pass
            for sock in (getattr(self, "sock_l", None), getattr(self, "sock_r", None)):
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            thread = getattr(self, "thread", None)
            if thread is not None:
                thread.join(timeout=10)
            try:
                self.server.close()
            except Exception:
                pass
            for sock in (getattr(self, "sock_l", None), getattr(self, "sock_r", None)):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            for obj in (getattr(self, "disk", None), getattr(self, "boot_a", None), getattr(self, "boot_b", None)):
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:
                        pass
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)


# ---------------------------------------------------------------------------------------------
# controller (state + workers)
# ---------------------------------------------------------------------------------------------

class GuiController:
    def __init__(self, *, demo_only: bool = False, demo_pace: float = 0.2, static_dir: Path | None = None,
                 prefs_path: Path | None = None):
        self.demo_only = bool(demo_only)
        self.demo_pace = float(demo_pace)
        self.static_dir = Path(static_dir) if static_dir else STATIC_DIR
        self.prefs_path = Path(prefs_path) if prefs_path else (Path.home() / ".cache" / "foxshuo" / "gui-prefs.json")
        self.token = secrets.token_urlsafe(32)
        self._lock = threading.RLock()
        self._job: dict | None = None
        self._req: dict | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._apple_job: dict | None = None
        self._apple_thread: threading.Thread | None = None
        self._apple_stop = threading.Event()
        self._apple_status_cache: tuple[float, str, dict] | None = None
        self._pending_demo: _DemoRuntime | None = None
        self._pending_boot_path: Path | None = None
        self._serial_active = False
        self._env_cache: tuple[float, dict] | None = None
        self._fastboot_cache: tuple[float, list[str]] | None = None
        self._adb_cache: tuple[float, list[str]] | None = None

    # ------------------------------------------------------------------------------ preferences & Apple cache
    def _default_apple_dir(self) -> Path:
        return Path.home() / ".cache" / "foxshuo" / "apple"

    def _read_prefs(self) -> dict:
        try:
            if self.prefs_path.is_file():
                data = json.loads(self.prefs_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except (OSError, ValueError):
            pass
        return {}

    def _write_prefs(self, updates: dict) -> dict:
        cur = self._read_prefs()
        cur.update(updates)
        try:
            self.prefs_path.parent.mkdir(parents=True, exist_ok=True)
            self.prefs_path.write_text(json.dumps(cur, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError:
            pass
        return cur

    def _current_apple_dir(self) -> Path:
        saved = str(self._read_prefs().get("apple_dir") or "").strip()
        return Path(saved).expanduser() if saved else self._default_apple_dir()

    def apple_status(self, directory: str | None = None, *, refresh: bool = False) -> dict:
        from . import apple_fetch
        target = Path(directory).expanduser() if (directory and str(directory).strip()) else self._current_apple_dir()
        key = str(target)
        now = time.monotonic()
        with self._lock:
            ajob = copy.deepcopy(self._apple_job)
            cached = self._apple_status_cache
        if not refresh and cached and cached[1] == key and now - cached[0] < 2.0:
            info = copy.deepcopy(cached[2])
        else:
            info = apple_fetch.inspect_apple_dir(target)
            with self._lock:
                self._apple_status_cache = (now, key, copy.deepcopy(info))
        return dict(dir=key, status=info, job=ajob)

    def select_apple_dir(self, directory: str) -> dict:
        raw = str(directory or "").strip()
        if not raw:
            target = self._default_apple_dir()
        else:
            target = Path(raw).expanduser()
        self._write_prefs({"apple_dir": str(target)})
        with self._lock:
            self._apple_status_cache = None
        return self.apple_status(str(target), refresh=True)

    def pick_directory(self, initial: str = "") -> dict:
        start = Path(initial).expanduser() if initial else self._current_apple_dir()
        while not start.exists() and start != start.parent:
            start = start.parent
        sysname = platform.system()
        if sysname == "Darwin":
            escaped = str(start).replace("\\", "\\\\").replace('"', '\\"')
            script = (
                f'try\n'
                f'  POSIX path of (choose folder with prompt "选择 macOS 26C91 安装包的保存或所在目录" '
                f'default location (POSIX file "{escaped}"))\n'
                f'on error number -128\n'
                f'  return "__CANCELLED__"\n'
                f'end try'
            )
            proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=120)
            if proc.returncode != 0:
                raise BadRequest("picker_failed", "未能打开目录选择窗口", (proc.stderr or "").strip())
            out = (proc.stdout or "").strip()
            if not out or out == "__CANCELLED__":
                return dict(ok=True, cancelled=True, path="")
            return dict(ok=True, cancelled=False, path=out.rstrip("/") or "/")
        if sysname == "Windows":
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
                "$d.Description = '选择 macOS 26C91 安装包目录';"
                f"$d.SelectedPath = {json.dumps(str(start))};"
                "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.SelectedPath }"
            )
            proc = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                                  capture_output=True, text=True, timeout=120)
            out = (proc.stdout or "").strip()
            if not out:
                return dict(ok=True, cancelled=True, path="")
            return dict(ok=True, cancelled=False, path=out)
        for cmd in (["zenity", "--file-selection", "--directory", f"--filename={start}/"],
                    ["kdialog", "--getexistingdirectory", str(start)]):
            if shutil.which(cmd[0]):
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                if proc.returncode == 0 and (proc.stdout or "").strip():
                    return dict(ok=True, cancelled=False, path=proc.stdout.strip())
                return dict(ok=True, cancelled=True, path="")
        raise BadRequest("picker_unavailable", "当前系统缺少图形目录选择器", "请直接把文件夹路径粘贴到输入框中。")

    def start_apple_download(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise BadRequest("bad_json", "请求格式不正确", "")
        raw_dir = str(payload.get("dir") or "").strip()
        target = Path(raw_dir).expanduser() if raw_dir else self._current_apple_dir()
        with self._lock:
            if self._apple_job and self._apple_job.get("status") == "running":
                raise BadRequest("apple_busy", "macOS 26C91 正在下载中", "请等待下载完成或先点击停止。", 409)
            self._apple_stop.clear()
            ajob = dict(
                status="running",
                dir=str(target),
                percent=0,
                message="正在检查本地与 Apple 服务器…",
                detail="",
                error=None,
                started_at=time.time(),
                finished_at=None,
            )
            self._apple_job = ajob
            self._apple_status_cache = None
        self._write_prefs({"apple_dir": str(target)})
        t = threading.Thread(target=self._worker_apple_download, args=(target, ajob), daemon=True)
        self._apple_thread = t
        t.start()
        return self.apple_status(str(target), refresh=True)

    def cancel_apple_download(self) -> dict:
        with self._lock:
            if not self._apple_job or self._apple_job.get("status") != "running":
                return self.apple_status(refresh=True)
            self._apple_stop.set()
            self._apple_job["message"] = "正在停止下载（断点已保留，下次可续传）…"
        return self.apple_status(refresh=True)

    def _worker_apple_download(self, target: Path, ajob: dict) -> None:
        from . import apple_fetch
        try:
            def prog(_ph, fr, detail=""):
                if self._apple_stop.is_set():
                    raise _Stopped()
                with self._lock:
                    ajob["percent"] = int(min(100, max(ajob.get("percent", 0), fr * 100)))
                    if detail:
                        ajob["detail"] = detail
                        ajob["message"] = detail

            staged = apple_fetch.fetch_apple_inputs(target, progress=prog, stop=self._apple_stop)
            with self._lock:
                self._apple_status_cache = None
                ajob.update(
                    status="done",
                    percent=100,
                    message=f"macOS 26C91 已全部下载并通过校验（{len(staged)} 个文件）",
                    detail=f"保存位置：{target}",
                    finished_at=time.time(),
                )
        except (_Stopped, apple_fetch.FetchError) as exc:
            cancelled = isinstance(exc, _Stopped) or self._apple_stop.is_set()
            with self._lock:
                self._apple_status_cache = None
                ajob.update(
                    status="stopped" if cancelled else "error",
                    message="下载已暂停（断点已保留，下次可继续）" if cancelled else "下载没有完成",
                    detail="" if cancelled else str(exc),
                    error=None if cancelled else dict(title="下载失败", message=str(exc), hint="可点“下载 / 校验”从断点续传。"),
                    finished_at=time.time(),
                )
        except Exception as exc:
            with self._lock:
                self._apple_status_cache = None
                ajob.update(
                    status="error",
                    message="下载遇到了一点问题",
                    detail=str(exc),
                    error=dict(title="下载失败", message=str(exc), hint="请检查网络和目录写入权限后重试。"),
                    finished_at=time.time(),
                )

    # ------------------------------------------------------------------------------ env/status
    def _ports(self) -> list[str]:
        try:
            from .transport import candidate_ports
            return list(candidate_ports())
        except Exception:
            return []

    @staticmethod
    def _find_platform_tool(name: str) -> str | None:
        found = shutil.which(name)
        if found:
            return found
        here = Path(__file__).resolve()
        bases = [Path.cwd()]
        for idx in (2, 3):
            if idx < len(here.parents):
                bases.append(here.parents[idx])
        for base in bases:
            for filename in (name, f"{name}.exe"):
                cand = base / "platform-tools" / filename
                if cand.is_file():
                    return str(cand)
        return None

    def _fastboot_devices(self) -> list[str]:
        if self.demo_only:
            return []
        now = time.monotonic()
        if self._fastboot_cache and now - self._fastboot_cache[0] < 5.0:
            return self._fastboot_cache[1]
        devices: list[str] = []
        exe = self._find_platform_tool("fastboot")
        if exe:
            try:
                proc = subprocess.run([exe, "devices"], capture_output=True, text=True, timeout=3)
                for line in proc.stdout.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].lower() == "fastboot":
                        devices.append(parts[0])
            except Exception:
                devices = []
        self._fastboot_cache = (now, devices)
        return devices

    def _adb_devices(self) -> list[str]:
        if self.demo_only:
            return []
        now = time.monotonic()
        if self._adb_cache and now - self._adb_cache[0] < 5.0:
            return self._adb_cache[1]
        devices: list[str] = []
        exe = self._find_platform_tool("adb")
        if exe:
            try:
                proc = subprocess.run([exe, "devices"], capture_output=True, text=True, timeout=3)
                for line in proc.stdout.splitlines()[1:]:
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].lower() == "device":
                        devices.append(parts[0])
            except Exception:
                devices = []
        self._adb_cache = (now, devices)
        return devices

    @staticmethod
    def _find_installer_img() -> Path | None:
        here = Path(__file__).resolve()
        for cand in (
            Path.cwd() / "installer.img",
            here.parents[2] / "installer.img",
            here.parents[3] / "installer.img",
        ):
            if cand.is_file():
                return cand
        return None

    def _boot_image_candidates(self) -> list[dict]:
        roots = [Path.cwd() / "foxshuo-backup", Path.cwd()]
        seen: set[Path] = set()
        found: list[Path] = []
        for root in roots:
            if not root.is_dir():
                continue
            for pat in ("*/boot_a-pending.img", "*/verified_boot_a.img", "boot_a*.img"):
                for p in root.glob(pat):
                    rp = p.resolve()
                    if rp in seen or not rp.is_file():
                        continue
                    try:
                        if rp.stat().st_size >= 64 * 1024 * 1024:
                            seen.add(rp)
                            found.append(rp)
                    except OSError:
                        pass
        found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        out: list[dict] = []
        for p in found[:8]:
            st = p.stat()
            out.append(dict(
                path=str(p),
                label=f"{p.parent.name}/{p.name}" if p.parent != Path.cwd() else p.name,
                size_mib=round(st.st_size / (1024 * 1024), 1),
                mtime=time.strftime("%m-%d %H:%M", time.localtime(st.st_mtime)),
                pending=p.name == "boot_a-pending.img",
            ))
        return out

    def environment(self, *, refresh: bool = False) -> dict:
        now = time.monotonic()
        if not refresh and self._env_cache and now - self._env_cache[0] < 3.0:
            return copy.deepcopy(self._env_cache[1])
        items: list[dict] = []
        py_ok = sys.version_info >= (3, 10)
        items.append(dict(key="python", title="运行环境",
                          detail=f"Python {platform.python_version()} · 纯标准库，无需安装依赖" if py_ok
                          else f"Python {platform.python_version()} 版本偏低，建议 3.10 或更新",
                          ok=py_ok))
        board_ok = False
        board_detail = "内置板级配置不可用"
        try:
            from .board import load_board
            board = load_board()
            board_ok = True
            board_detail = f"已识别机型：{board.model}（{board.name}）"
        except Exception:
            board_detail = "内置板级配置不可用（请从完整发布包运行）"
        items.append(dict(key="board", title="机型资料", detail=board_detail, ok=board_ok))
        fw_ok = False
        fw_detail = "固件清单不可用"
        try:
            from .firmware import load_manifest
            manifest = load_manifest()
            fw_ok = True
            fw_detail = f"已加载 {len(manifest.get('files') or [])} 项固件校验清单"
        except Exception:
            fw_detail = "固件校验清单不可用（不影响演示模式）"
        items.append(dict(key="firmware", title="固件校验清单", detail=fw_detail, ok=fw_ok or self.demo_only))
        ports = self._ports()
        if self.demo_only:
            items.append(dict(key="port", title="平板连接", detail="演示模式：使用合成盘，不会连接真机", ok=True))
        elif ports:
            items.append(dict(key="port", title="平板连接",
                              detail=f"发现 {len(ports)} 个串口（平板显示小企鹅+跑码即串口已就绪）：{', '.join(ports[:3])}",
                              ok=True))
        elif self._fastboot_devices():
            items.append(dict(key="port", title="平板连接",
                              detail="检测到平板处于 Fastboot（点开始时会自动加载 installer.img 并等待串口）",
                              ok=True))
        elif self._adb_devices():
            items.append(dict(key="port", title="平板连接",
                              detail="检测到安卓 USB 调试在线（点开始时会自动重启进 Fastboot 并加载安装器）",
                              ok=True))
        else:
            items.append(dict(key="port", title="平板连接",
                              detail="暂未发现平板：请用数据线插电源键同侧的主 Type-C 口连电脑，在安卓开启 USB 调试并选“传输文件”，或手动进入 Fastboot / 安装器小企鹅界面后点“刷新检测”。",
                              ok=False))
        adb_devs = self._adb_devices()
        if not self.demo_only:
            items.append(dict(key="adb", title="ADB 调试",
                              detail=(f"已检测到安卓设备：{', '.join(adb_devs[:2])}" if adb_devs
                                      else "当前无 ADB 设备（如已进 Fastboot 或小企鹅安装器属正常）"),
                              ok=True))
        devices = self._fastboot_devices()
        if self.demo_only:
            items.append(dict(key="fastboot", title="Fastboot", detail="演示模式不检测 Fastboot", ok=True))
        else:
            exe = self._find_platform_tool("fastboot")
            if devices:
                items.append(dict(key="fastboot", title="Fastboot",
                                  detail=f"检测到 Fastboot 设备：{', '.join(devices[:2])}", ok=True))
            elif exe:
                items.append(dict(key="fastboot", title="Fastboot",
                                  detail="已找到 fastboot 工具，当前没有处于 Fastboot 的平板（串口模式可正常使用）", ok=True))
            else:
                items.append(dict(key="fastboot", title="Fastboot",
                                  detail="未找到 fastboot（如需自动从安卓进安装器，请安装 platform-tools 或解压到同目录 platform-tools/）", ok=True))
        ok = all(item["ok"] for item in items)
        env = dict(ok=ok, label="一切就绪" if ok else "有项目需要处理", items=items, ports=ports)
        self._env_cache = (now, env)
        return copy.deepcopy(env)

    def refresh_env(self) -> dict:
        return self.environment(refresh=True)

    def _badge(self, job: dict | None, ports: list[str] | None = None) -> dict:
        if self.demo_only or (job and job.get("demo")):
            return dict(kind="demo", label="演示模式")
        if self._serial_active:
            return dict(kind="serial", label="串口已连接")
        if ports:
            return dict(kind="serial", label="串口已就绪")
        devices = self._fastboot_devices()
        if devices:
            return dict(kind="fastboot", label="Fastboot 已就绪")
        adb_devs = self._adb_devices()
        if adb_devs:
            return dict(kind="fastboot", label="Android 已连接 (ADB)")
        return dict(kind="idle", label="未连接")

    @staticmethod
    def _public(job: dict | None) -> dict | None:
        if job is None:
            return None
        return copy.deepcopy({k: v for k, v in job.items() if not k.startswith("_")})

    def snapshot(self) -> dict:
        env = self.environment()
        with self._lock:
            job = self._public(self._job)
            badge = self._badge(job, ports=env.get("ports"))
            busy = bool(job and job.get("status") in ("running", "paused"))
        apple = self.apple_status()
        candidates = self._boot_image_candidates()
        pending_boot = next((c for c in candidates if c.get("pending")), None)
        return dict(ok=True, title=TITLE, version=__version__, demo_only=self.demo_only,
                    badge=badge, env=env, busy=busy, job=job, apple=apple, step_titles=STEP_TITLES,
                    modes=self._mode_meta(), boot_candidates=candidates, pending_boot=pending_boot)

    def _mode_meta(self) -> list[dict]:
        return [
            dict(id="A", name="全新双系统", tagline="从纯安卓分出 macOS",
                 desc="在平板划出一块 macOS 空间实现双系统（原厂已加密的安卓首次分盘会清空安卓应用与数据，请提前备份）。",
                 risks=["首次安装选这个", "自动备份原系统引导与分区表"]),
            dict(id="B", name="升级 macOS", tagline="重写 macOS 系统与最新驱动",
                 desc="安卓数据与分区表完全不动，只把 macOS 系统盘和引导升级成最新版（预置驱动与软件一起更新）。",
                 risks=["已有双系统时选这个", "安卓数据与分区表完全不动"]),
            dict(id="C", name="仅更新引导", tagline="十几秒更新引导，留着以后升级用",
                 desc="不动系统盘和任何数据，只更新 96 MiB 引导镜像（内核 / kext 驱动 / 启动参数）。",
                 risks=["十几秒完成", "需要指定 96 MiB .img 引导文件"]),
        ]

    # ------------------------------------------------------------------------------ run control
    def start_run(self, payload) -> dict:
        req = validate_run_request(payload, demo_only=self.demo_only)
        with self._lock:
            if self._job and self._job.get("status") in ("running", "paused"):
                raise BadRequest("busy", "上一个任务还没有结束", "请等它完成，或先点击“停止”。", 409)
            self._cleanup_pending_demo_locked()
            self._pending_boot_path = None
            self._job = self._new_job(req)
            self._req = req
            self._stop.clear()
        if req["options"]["readonly_check"]:
            self._spawn(self._worker_demo_dry if req["demo"] else self._worker_real_dry, req)
        else:
            self._spawn(self._worker_demo_write if req["demo"] else self._worker_real_write, req)
        return self.job_snapshot()

    def _new_job(self, req: dict) -> dict:
        return dict(id=secrets.token_hex(4), mode=req["mode"], demo=req["demo"],
                    status="running", step=1, percent=1, message="准备开始…", detail="",
                    pending=None, logs=[], result=None, error=None, summary=[],
                    started_at=time.time(), finished_at=None)

    def job_snapshot(self) -> dict | None:
        with self._lock:
            return self._public(self._job)

    def _spawn(self, fn, *args) -> None:
        thread = threading.Thread(target=fn, args=args, daemon=True)
        self._thread = thread
        thread.start()

    def _cleanup_pending_demo_locked(self) -> None:
        runtime = self._pending_demo
        self._pending_demo = None
        if runtime is not None:
            try:
                runtime.close()
            except Exception:
                pass

    def confirm_write(self, payload) -> dict:
        if not isinstance(payload, dict) or payload.get("ack_write") is not True:
            raise BadRequest("confirm_required", "请先勾选“我已了解”再继续", "这是写入前的二次确认，不能跳过。")
        unknown = sorted(set(payload) - {"ack_write", "erase_userdata"})
        if unknown:
            raise BadRequest("bad_field", "确认请求里包含多余字段", "请刷新页面后重试。")
        erase_override = payload.get("erase_userdata")
        if erase_override is not None and not isinstance(erase_override, bool):
            raise BadRequest("bad_option", "erase_userdata 只能是开或关", "请刷新页面后重试。")
        with self._lock:
            job = self._job
            req = copy.deepcopy(self._req) if self._req else None
            if not job or not req or job.get("status") != "paused" or job.get("pending") != "confirm_write":
                raise BadRequest("no_pending", "现在没有等待确认的体检结果", "请重新点击开始。", 409)
            if erase_override is not None:
                if erase_override and req["mode"] != "A":
                    raise BadRequest("bad_option", "只有模式 A 允许清空 userdata", "请刷新页面后重试。")
                req["options"]["erase_userdata"] = erase_override
            job.update(status="running", pending=None, error=None, step=2, percent=18,
                       message="你已确认写入，正在开始…", detail="")
            job["logs"].append("已收到二次确认，开始写入流程" + ("（允许清空加密 userdata）" if req["options"].get("erase_userdata") else ""))
            req["options"]["readonly_check"] = False
            self._req = req
            self._stop.clear()
        self._spawn(self._worker_demo_write if req["demo"] else self._worker_real_write, req)
        return self.job_snapshot()

    def confirm_flash(self, payload) -> dict:
        if payload is not None and not isinstance(payload, dict):
            raise BadRequest("bad_json", "请求格式不正确", "请刷新页面后重试。")
        with self._lock:
            job = self._job
            req = copy.deepcopy(self._req) if self._req else None
            if not job or not req or job.get("status") != "paused" or job.get("pending") != "confirm_flash":
                raise BadRequest("no_pending", "现在没有等待确认的引导写入", "请重新开始。", 409)
            job.update(status="running", pending=None, error=None, step=4, percent=72,
                       message="已确认免刷验证通过，正在固化引导…", detail="")
            job["logs"].append("已确认免刷验证通过，继续写入引导")
            runtime = self._pending_demo
            self._pending_demo = None
            pending_boot = self._pending_boot_path
            self._stop.clear()
        if req["demo"]:
            if runtime is None:
                self._fail(job, BadRequest("demo_lost", "演示会话已结束，请重新开始演示。", ""))
                return self.job_snapshot()
            self._spawn(self._worker_demo_flash, req, runtime)
        else:
            self._spawn(self._worker_real_flash, req, pending_boot)
        return self.job_snapshot()

    def cancel(self) -> dict:
        with self._lock:
            job = self._job
            if not job:
                raise BadRequest("no_job", "现在没有正在运行的任务", "")
            status = job.get("status")
            if status == "paused":
                self._cleanup_pending_demo_locked()
                job.update(status="stopped", pending=None, finished_at=time.time(), step=1, percent=0 if job.get("percent", 0) == 0 else job.get("percent"),
                           message="已安全停止：没有写入任何引导数据。", detail="你的平板没有被改动。")
                self._stop.set()
                return copy.deepcopy(job)
            if status == "running":
                if job.get("demo"):
                    self._stop.set()
                    job["message"] = "正在停止演示…"
                else:
                    raise BadRequest("cannot_stop", "真实写入正在进行中，不能中途停止",
                                     "请保持数据线和电源连接，耐心等待它完成。", 409)
            return copy.deepcopy(job)

    # ------------------------------------------------------------------------------ job helpers
    def _log(self, job: dict, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        with self._lock:
            logs = job["logs"]
            logs.append(f"[{stamp}] {line}")
            if len(logs) > 400:
                del logs[: len(logs) - 300]

    def _update(self, job: dict, **fields) -> None:
        with self._lock:
            job.update(fields)

    def _fail(self, job: dict, exc: BaseException) -> None:
        info = friendly_error(exc)
        self._log(job, f"出错：{type(exc).__name__}: {exc}")
        with self._lock:
            job.update(status="error", error=info, message=info["title"], detail=info["hint"],
                       pending=None, finished_at=time.time())

    def _finish(self, job: dict, summary_lines: list[str], logs: list[str]) -> None:
        for line in logs:
            self._log(job, line)
        with self._lock:
            job.update(status="done", step=5, percent=100, pending=None,
                       message="全部完成，可以拔掉数据线了。", detail="如果平板没有自动重启，请手动长按电源键重启一次。",
                       summary=summary_lines, finished_at=time.time())

    def _demo_progress(self, job: dict, phase: str, fraction: float, detail: str = "") -> None:
        if self._stop.is_set():
            raise _Stopped()
        step = PHASE_STEP.get(phase, 1)
        if step == 1:
            percent = STEP_BASE[1] + fraction * STEP_SPAN[1]
        else:
            percent = STEP_BASE[step] + min(1.0, max(0.0, fraction)) * STEP_SPAN[step]
        phase_text = {
            "inspect": "正在检查设备和方案", "backup": "正在备份分区表和引导",
            "gpt": "正在准备分区空间", "store": "正在准备 macOS 系统盘",
            "pending": "已停在写入引导之前", "boot": "正在写入并校验引导",
            "finalize": "正在完成最后检查",
        }.get(phase, "正在处理")
        message = detail or phase_text
        with self._lock:
            job.update(step=step, percent=int(min(100, max(job.get("percent", 0), percent))), message=message)
            key = (phase, round(fraction * 4))
            if detail and job.get("_last_log_key") != key:
                job["_last_log_key"] = key
                stamp = time.strftime("%H:%M:%S")
                job["logs"].append(f"[{stamp}] {detail}")
            should_pace = job.get("_last_pace_key") != key
            if should_pace:
                job["_last_pace_key"] = key
        if should_pace and self.demo_pace > 0:
            time.sleep(self.demo_pace)

    def _phase_to_job(self, job: dict, phase: str, fraction: float, detail: str = "") -> None:
        """Progress callback for real runs (no artificial pacing)."""
        step = PHASE_STEP.get(phase, 1)
        frac = min(1.0, max(0.0, float(fraction)))
        if phase in PHASE_RANGE:
            lo, hi = PHASE_RANGE[phase]
            percent = lo + frac * (hi - lo)
        else:
            percent = STEP_BASE[step] + frac * STEP_SPAN[step]
        msg = PHASE_MESSAGES.get(phase, STEP_TITLES.get(step, "正在处理"))
        with self._lock:
            job.update(step=step, percent=int(min(100, max(job.get("percent", 0), percent))), message=msg)
            if detail:
                job["detail"] = detail
            log_text = detail or msg
            log_key = (phase, log_text)
            if phase != "transfer" and job.get("_last_log_key") != log_key:
                job["_last_log_key"] = log_key
                stamp = time.strftime("%H:%M:%S")
                job["logs"].append(f"[{stamp}] {log_text}")

    # ------------------------------------------------------------------------------ demo workers
    def _worker_demo_dry(self, req: dict) -> None:
        job = self._job
        runtime = None
        opts = req["options"]
        try:
            runtime = _DemoRuntime(req["mode"])
            self._log(job, f"演示模式：合成盘准备完成（模式 {req['mode']}）")
            progress = lambda ph, fr, det="": self._demo_progress(job, ph, fr, det)
            kwargs = dict(macos_gib=(opts.get("macos_gib") or 128) if req["mode"] == "A" else None,
                          apple_mirror=opts.get("apple_mirror") or "",
                          prebuilt_dir=opts.get("prebuilt_dir") or "")
            if req["mode"] == "A":
                kwargs.update(userdata_used_bytes=_DEMO_USED, userdata_fs="ext4")
            result = runtime.session.run(req["mode"], dry_run=True, progress=progress,
                                         **_session_run_kwargs(runtime.session.run, kwargs))
            summary = summarize_plan(req["mode"], result.get("plan") or {})
            result_payload = dict(mode=req["mode"], dry_run=True)
            cap = capacity_summary(result)
            if cap:
                result_payload["capacity"] = cap
            self._log(job, "只读体检完成：没有写入任何数据")
            with self._lock:
                job.update(status="paused", pending="confirm_write", step=1, percent=18,
                           message="只读体检完成，一切正常。要现在开始写入吗？",
                           detail="接下来会写入分区/引导，可能需要几分钟。点“继续写入”后会再确认一次。",
                           summary=summary, result=result_payload)
        except _Stopped:
            with self._lock:
                job.update(status="stopped", pending=None, message="已停止：没有写入任何数据。", finished_at=time.time())
        except Exception as exc:
            self._fail(job, exc)
        finally:
            if runtime is not None:
                runtime.close()

    def _worker_demo_write(self, req: dict) -> None:
        job = self._job
        runtime = None
        try:
            runtime = _DemoRuntime(req["mode"])
            self._log(job, f"演示模式：开始用合成盘执行模式 {req['mode']}")
            progress = lambda ph, fr, det="": self._demo_progress(job, ph, fr, det)
            opts = req["options"]
            kwargs = dict(store=runtime.store, boot_image=runtime.boot_image, progress=progress,
                          flash_boot=(not opts["verify_first"]) or bool(req.get("force_flash")),
                          macos_gib=(opts.get("macos_gib") or 128) if req["mode"] == "A" else None,
                          apple_mirror=opts.get("apple_mirror") or "",
                          prebuilt_dir=opts.get("prebuilt_dir") or "")
            if req["mode"] == "A":
                kwargs.update(userdata_used_bytes=_DEMO_USED, userdata_fs="ext4")
            result = runtime.session.run(req["mode"], **_session_run_kwargs(runtime.session.run, kwargs))
            if result.get("pending_boot"):
                with self._lock:
                    self._pending_demo = runtime
                    runtime = None
                    job.update(status="paused", pending="confirm_flash", step=4, percent=76,
                               message="已停在写入引导之前（安全）",
                               detail="这就是“先免刷验证”：引导还没有写进平板。演示里请点“模拟验证通过”继续。",
                               summary=self._result_summary(req["mode"], result))
                self._log(job, "已停在写入引导之前：等待用户确认免刷验证")
                return
            summary = self._result_summary(req["mode"], result)
            logs = [f"备份已保存（演示用临时目录，结束后自动清理）", "写入与回读校验全部通过"]
            runtime.close()
            runtime = None
            self._finish(job, summary, logs)
        except _Stopped:
            with self._lock:
                job.update(status="stopped", pending=None, message="已停止演示：真实平板没有受到任何影响。",
                           finished_at=time.time())
        except Exception as exc:
            self._fail(job, exc)
        finally:
            if runtime is not None:
                runtime.close()

    def _worker_demo_flash(self, req: dict, runtime: _DemoRuntime) -> None:
        job = self._job
        try:
            self._log(job, "演示模式：继续完成引导写入与收尾")
            progress = lambda ph, fr, det="": self._demo_progress(job, ph, fr, det)
            second = runtime.session.flash_boot(runtime.boot_image, progress=progress)
            summary = [f"引导已写入并逐字节校验通过", "分区表、受保护分区与数据均符合预期"]
            runtime.close()
            self._finish(job, summary, ["免刷验证已确认，引导固化完成"])
        except _Stopped:
            with self._lock:
                job.update(status="stopped", pending=None, message="已停止演示。", finished_at=time.time())
            runtime.close()
        except Exception as exc:
            self._fail(job, exc)
            runtime.close()

    def _result_summary(self, mode: str, result: dict, *, erase_userdata: bool = False) -> list[str]:
        lines = summarize_plan(mode, result.get("plan") or {}, erase_userdata=erase_userdata)
        backup = result.get("backup") or {}
        items = backup.get("items") or {}
        if items:
            lines.append(f"已备份 {len(items)} 项（分区表、引导等）并校验")
        final = result.get("final") or {}
        if final.get("done"):
            lines.append("写入完成，回读校验通过")
        if result.get("pending_boot"):
            lines.append("引导尚未写入（等待免刷验证确认）")
        return lines

    # ------------------------------------------------------------------------------ real workers
    def _real_workdir(self, base: str, mode: str) -> Path:
        root = Path(base).expanduser() if base else (Path.cwd() / "foxshuo-backup")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        candidate = root / f"{mode}-{stamp}"
        index = 1
        while candidate.exists():
            candidate = root / f"{mode}-{stamp}-{index}"
            index += 1
        return candidate

    def _read_boot_image(self, path_text: str) -> bytes | None:
        if not path_text:
            return None
        path = Path(path_text).expanduser()
        if not path.is_file():
            raise BadRequest("boot_image_missing", "找不到你选择的引导镜像文件",
                             "请展开“高级选项”，重新选择 96 MiB 的引导镜像 .img 文件。")
        data = path.read_bytes()
        if len(data) != 96 * 1024 * 1024:
            raise BadRequest("boot_image_size", "引导镜像大小不对（应为 96 MiB）",
                             "请选择本次发布包里的 installer 引导镜像，不要选错文件。")
        return data

    def _worker_real_dry(self, req: dict) -> None:
        job = self._job
        self._real_run(req, write=False)

    def _worker_real_write(self, req: dict) -> None:
        job = self._job
        self._real_run(req, write=True)

    def _open_real_session(self, req: dict, job: dict, *, work_mode: str | None = None):
        from .session import HostSession
        from .transport import open_channel, preflight_for_port
        opts = req["options"]
        port = opts.get("port") or None
        problems = preflight_for_port(port)
        if problems:
            raise PermissionError("\n".join(problems))
        wait_sec = 5.0
        if not port and not self._ports():
            installer_img = self._find_installer_img()
            fb = self._find_platform_tool("fastboot")
            adb = self._find_platform_tool("adb")
            fb_devs = self._fastboot_devices()
            adb_devs = self._adb_devices()
            if not fb_devs and adb_devs and adb and fb and installer_img:
                self._log(job, "检测到安卓设备（ADB），正在重启进 Fastboot 并加载安装器…")
                self._phase_to_job(job, "inspect", 0.05, "正在从安卓重启进入 Fastboot 模式…")
                subprocess.run([adb, "-s", adb_devs[0], "reboot", "bootloader"],
                               capture_output=True, text=True, timeout=15)
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline:
                    self._fastboot_cache = None
                    fb_devs = self._fastboot_devices()
                    if fb_devs:
                        break
                    time.sleep(1.0)
            if fb_devs and fb and installer_img:
                self._log(job, f"检测到 Fastboot 设备，正在免刷启动 {installer_img.name}…")
                self._phase_to_job(job, "inspect", 0.12, "正在启动安装器（待平板屏幕出现小企鹅+跑码即连上串口）…")
                proc = subprocess.run([fb, "-s", fb_devs[0], "boot", str(installer_img)],
                                      capture_output=True, text=True, timeout=30)
                if proc.returncode != 0:
                    raise RuntimeError(f"fastboot boot installer.img 失败: {(proc.stderr or proc.stdout).strip()}")
                wait_sec = 45.0
        self._log(job, f"正在连接平板串口：{port or '自动检测'}")
        channel = open_channel(port, timeout=20.0, wait=wait_sec)
        with self._lock:
            self._serial_active = True
        workdir = self._real_workdir(opts.get("work_dir") or "", work_mode) if work_mode else None
        return channel, HostSession(channel, workdir=workdir, chunk=1024 * 1024)

    def _close_real_channel(self, channel) -> None:
        if channel is not None:
            try:
                channel.close()
            except Exception:
                pass
        with self._lock:
            self._serial_active = False

    def _worker_real_flash(self, req: dict, pending_boot: Path | None) -> None:
        job = self._job
        channel = None
        try:
            if pending_boot is None or not Path(pending_boot).is_file():
                base_work = Path(req["options"].get("work_dir") or (Path.cwd() / "foxshuo-backup")).expanduser()
                candidates = sorted(base_work.glob("*/boot_a-pending.img"),
                                    key=lambda p: p.stat().st_mtime, reverse=True) if base_work.is_dir() else []
                if candidates:
                    pending_boot = candidates[0]
            if pending_boot is None or not Path(pending_boot).is_file():
                raise BadRequest("pending_boot_missing", "找不到待验证的引导镜像",
                                 "请重新开始安装或使用 CLI `--flash-only --boot-image` 指定镜像文件。")
            boot_bytes = Path(pending_boot).read_bytes()
            channel, session = self._open_real_session(req, job, work_mode=req["mode"])
            progress = lambda ph, fr, det="": self._phase_to_job(job, ph, fr, det)
            status = session.call("status")
            state = status.get("state")
            if state in ("new", "inspected", "planned"):
                # Across a tablet reboot (after `fastboot boot` test), re-validate store & backup via mode C.
                flash_kw = dict(boot_image=boot_bytes, flash_boot=True, allow_existing_backup=True, progress=progress)
                result = session.run("C", **_session_run_kwargs(session.run, flash_kw))
            else:
                result = session.flash_boot(boot_bytes, progress=progress)
            with self._lock:
                self._pending_boot_path = None
            self._finish(job, self._result_summary(req["mode"], result),
                         ["免刷验证确认通过，引导已固化到 boot_a 并回读校验"])
        except Exception as exc:
            self._fail(job, exc)
        finally:
            self._close_real_channel(channel)

    def _real_run(self, req: dict, *, write: bool) -> None:
        job = self._job
        opts = req["options"]
        channel = None
        try:
            boot_image = self._read_boot_image(opts.get("boot_image") or "")
            # Modes A/B synthesise boot_a on the tablet itself, so no local --boot-image is
            # required.  Mode C only updates the boot partition and still needs a verified image.
            if write and req["mode"] == "C" and boot_image is None:
                raise BadRequest("boot_image_missing", "还缺少引导镜像",
                                 "模式 C 需要上传 96 MiB 引导镜像：请展开“高级选项”，在“引导镜像”里选择 .img 文件。")
            channel, session = self._open_real_session(req, job, work_mode=req["mode"] if write else None)
            workdir = session.workdir
            progress = lambda ph, fr, det="": self._phase_to_job(job, ph, fr, det)
            dir_opt = (opts.get("apple_dir") or "").strip()
            mirror_opt = (opts.get("apple_mirror") or "").strip()
            chosen_apple_dir = (
                Path(dir_opt).expanduser() if dir_opt
                else (Path(mirror_opt).expanduser() if mirror_opt else self._current_apple_dir())
            )
            kwargs = dict(boot_image=boot_image, dry_run=not write, progress=progress,
                          macos_gib=(opts.get("macos_gib") or 128) if req["mode"] == "A" else None,
                          erase_userdata=bool(opts.get("erase_userdata")) if req["mode"] == "A" else False,
                          allow_unlisted_firmware=bool(opts.get("allow_unlisted_firmware")),
                          apple_dir=chosen_apple_dir,
                          apple_mirror=mirror_opt,
                          prebuilt_dir=opts.get("prebuilt_dir") or "")
            if write:
                kwargs["flash_boot"] = (not opts["verify_first"]) or bool(req.get("force_flash"))
            result = session.run(req["mode"], **_session_run_kwargs(session.run, kwargs))
            if result.get("pending_boot"):
                saved = None
                pending_pulled = result.get("boot_a_pending_path")
                if pending_pulled and Path(pending_pulled).is_file():
                    saved = Path(pending_pulled)
                elif boot_image is not None and workdir is not None:
                    try:
                        workdir.mkdir(parents=True, exist_ok=True)
                        saved = workdir / "verified_boot_a.img"
                        saved.write_bytes(boot_image)
                    except OSError:
                        saved = None
                detail = ("引导还没有写入（安全）。请按 3 步完成免刷验证："
                          "① 关机进 Fastboot，用 fastboot boot 测试引导镜像能否进系统；"
                          "② 测试通过后重进 Fastboot，执行 fastboot boot installer.img 重连串口；"
                          "③ 回到本页点下方确认按钮固化引导。")
                if saved is not None:
                    detail += f" 已保存一份到：{saved}"
                elif boot_image is None:
                    detail += " 本次引导镜像由平板就地合成，请按平板屏幕提示完成免刷验证。"
                with self._lock:
                    self._pending_boot_path = saved
                    job.update(status="paused", pending="confirm_flash", step=4, percent=76,
                               message="已停在写入引导之前（安全）", detail=detail,
                               summary=self._result_summary(req["mode"], result, erase_userdata=bool(opts.get("erase_userdata"))))
                self._log(job, "已停在写入引导之前：等待用户确认免刷验证")
                return
            if write:
                self._finish(job, self._result_summary(req["mode"], result, erase_userdata=bool(opts.get("erase_userdata"))),
                             ["真实备份已保存到工作目录", "引导写入并回读校验通过"])
            else:
                plan_obj = result.get("plan") or {}
                summary = summarize_plan(req["mode"], plan_obj, erase_userdata=bool(opts.get("erase_userdata")))
                result_payload = dict(mode=req["mode"], dry_run=True)
                if plan_obj.get("requires_erase_userdata"):
                    result_payload["requires_erase_userdata"] = True
                    if not opts.get("erase_userdata"):
                        summary.append("注意：检测到 Android userdata 已加密，无法无损测量已用空间；如需正式写入模式 A，请先在容量卡片勾选“允许清空 Android userdata”。")
                cap = capacity_summary(result)
                if cap:
                    result_payload["capacity"] = cap
                with self._lock:
                    job.update(status="paused", pending="confirm_write", step=1, percent=18,
                               message="只读体检完成，没有写入任何数据。要现在继续吗？",
                               detail="点“继续写入”后会再弹出一次确认。",
                               summary=summary, result=result_payload)
                self._log(job, "只读体检完成：没有写入任何数据")
        except Exception as exc:
            self._fail(job, exc)
        finally:
            self._close_real_channel(channel)

    def reboot_tablet(self, target: str = "normal") -> dict:
        if target not in ("normal", "bootloader"):
            raise BadRequest("bad_request", "不支持的重启目标", "")
        if self.demo_only:
            return dict(rebooting=True, target=target, method="demo")
        ports = self._ports()
        if ports:
            from .session import HostSession
            from .transport import open_channel
            ch = open_channel(ports[0], timeout=10.0, wait=0.0)
            try:
                res = HostSession(ch).reboot(target)
                return dict(rebooting=True, target=target, method="serial", result=res)
            finally:
                ch.close()
        fb_devs = self._fastboot_devices()
        fb = self._find_platform_tool("fastboot")
        if fb_devs and fb:
            args = [fb, "-s", fb_devs[0], "reboot"] + (["bootloader"] if target == "bootloader" else [])
            subprocess.run(args, capture_output=True, text=True, timeout=10, check=True)
            return dict(rebooting=True, target=target, method="fastboot")
        adb_devs = self._adb_devices()
        adb = self._find_platform_tool("adb")
        if adb_devs and adb:
            args = [adb, "-s", adb_devs[0], "reboot"] + (["bootloader"] if target == "bootloader" else [])
            subprocess.run(args, capture_output=True, text=True, timeout=10, check=True)
            return dict(rebooting=True, target=target, method="adb")
        raise BadRequest("no_device", "没有检测到在线的平板",
                         "请用长按「电源键 + 音量减」约 8 秒关机，再长按电源键开机（见黄字短按电源键、音量键选系统）。")

    def shutdown(self) -> None:
        self._stop.set()
        with self._lock:
            self._cleanup_pending_demo_locked()
        thread = self._thread
        if thread is not None and thread.is_alive() and self.demo_only:
            thread.join(timeout=5)


# ---------------------------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------------------------

class GuiHandler(BaseHTTPRequestHandler):
    server_version = "FoxshuoGui/2"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # never log request lines (the page URL contains the token)
        return

    # ------------------------------------------------------------------------------ plumbing
    @property
    def gui(self) -> GuiController:
        return self.server.gui  # type: ignore[attr-defined]

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if content_type.startswith("text/html"):
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self'; style-src 'self'; "
                             "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'")
            self.send_header("X-Frame-Options", "DENY")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, code: str, title: str, message: str = "", hint: str = "") -> None:
        # close the connection on any error so an unread request body can never desync keep-alive
        self.close_connection = True
        self._json(status, dict(ok=False, error=dict(code=code, title=title, message=message or title, hint=hint)))

    def _check_auth(self) -> bool:
        token = self.headers.get("X-Foxshuo-Token") or ""
        if not token or not hmac.compare_digest(token, self.gui.token):
            self._error(401, "unauthorized", "没有访问权限", "请从终端里显示的完整链接（带 token）打开本页面。",
                        "刷新页面或重新运行启动命令。")
            return False
        origin = self.headers.get("Origin")
        if origin:
            allowed = getattr(self.server, "allowed_origins", set())
            if origin not in allowed:
                self._error(403, "bad_origin", "请求来源不被允许", "", "请直接在本机浏览器里操作。")
                return False
        return True

    def _read_json(self) -> dict:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise BadRequest("bad_content_type", "请求格式不正确", "请刷新页面后重试。", 415)
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise BadRequest("bad_request", "请求格式不正确", "")
        if length <= 0 or length > MAX_BODY:
            raise BadRequest("bad_request", "请求内容过大或为空", "", 413 if length > MAX_BODY else 400)
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise BadRequest("bad_json", "请求内容不是有效的 JSON", "请刷新页面后重试。")
        if not isinstance(data, dict):
            raise BadRequest("bad_json", "请求内容格式不正确", "")
        return data

    # ------------------------------------------------------------------------------ verbs
    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if path in STATIC_FILES:
            name, ctype = STATIC_FILES[path]
            file = self.gui.static_dir / name
            try:
                data = file.read_bytes()
            except OSError:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            self._send(200, data, ctype)
            return
        if path == "/api/status":
            if not self._check_auth():
                return
            self._json(200, self.gui.snapshot())
            return
        if path == "/api/apple/status":
            if not self._check_auth():
                return
            qs = parse_qs(urlsplit(self.path).query)
            dir_param = (qs.get("dir") or [""])[0]
            self._json(200, dict(ok=True, **self.gui.apple_status(dir_param or None, refresh=True)))
            return
        if path.startswith("/api/"):
            self._error(404, "not_found", "接口不存在", "", "")
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")

    do_HEAD = do_GET

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if not path.startswith("/api/"):
            self._error(404, "not_found", "接口不存在", "", "")
            return
        if not self._check_auth():
            return
        try:
            data = self._read_json()
            if path == "/api/run":
                job = self.gui.start_run(data)
                self._json(200, dict(ok=True, job=job))
            elif path == "/api/confirm-write":
                job = self.gui.confirm_write(data)
                self._json(200, dict(ok=True, job=job))
            elif path == "/api/confirm-flash":
                job = self.gui.confirm_flash(data)
                self._json(200, dict(ok=True, job=job))
            elif path == "/api/cancel":
                job = self.gui.cancel()
                self._json(200, dict(ok=True, job=job))
            elif path == "/api/env/refresh":
                env = self.gui.refresh_env()
                self._json(200, dict(ok=True, env=env, badge=self.gui.snapshot()["badge"]))
            elif path == "/api/pick-dir":
                picked = self.gui.pick_directory(str(data.get("initial") or ""))
                self._json(200, picked)
            elif path == "/api/apple/select":
                apple = self.gui.select_apple_dir(str(data.get("dir") or ""))
                self._json(200, dict(ok=True, apple=apple))
            elif path == "/api/apple/download":
                apple = self.gui.start_apple_download(data)
                self._json(200, dict(ok=True, apple=apple))
            elif path == "/api/apple/cancel":
                apple = self.gui.cancel_apple_download()
                self._json(200, dict(ok=True, apple=apple))
            elif path == "/api/device/reboot":
                res = self.gui.reboot_tablet(str(data.get("target") or "normal").strip().lower())
                self._json(200, dict(ok=True, **res))
            else:
                self._error(404, "not_found", "接口不存在", "", "")
        except BadRequest as exc:
            self._error(exc.status, exc.code, exc.message, exc.message, exc.hint)
        except Exception as exc:  # never leak stack traces to the browser
            info = friendly_error(exc)
            self._json(500, dict(ok=False, error=dict(code="internal", title="界面遇到了一点意外",
                                                      message=info["message"], hint=info["hint"])))


class GuiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, gui: GuiController, address=(HOST, 0)):
        self.gui = gui
        super().__init__(address, GuiHandler)
        port = self.server_address[1]
        self.allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}


def make_server(*, demo_only: bool = False, port: int = 0, demo_pace: float = 0.2,
                static_dir: Path | None = None, prefs_path: Path | None = None) -> GuiServer:
    gui = GuiController(demo_only=demo_only, demo_pace=demo_pace, static_dir=static_dir, prefs_path=prefs_path)
    server = GuiServer(gui, (HOST, int(port)))
    return server


def page_url(server: GuiServer) -> str:
    port = server.server_address[1]
    return f"http://127.0.0.1:{port}/?token={server.gui.token}"


def serve(*, demo_only: bool = False, port: int = 0, open_browser: bool = True,
          demo_pace: float = 0.2) -> int:
    server = make_server(demo_only=demo_only, port=port, demo_pace=demo_pace)
    url = page_url(server)
    print(f"{TITLE} v{__version__} 图形界面已启动", flush=True)
    print(f"  打开这个地址（包含本次专用访问令牌，请勿分享）：\n  {url}", flush=True)
    print("  按 Ctrl+C 结束。界面只监听本机 127.0.0.1，不会对外网开放。", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n正在关闭…")
    finally:
        try:
            server.gui.shutdown()
        finally:
            server.server_close()
    return 0
