# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host-side orchestrator for one install/upgrade session against `foxshuo.agent.TabletAgent`.

`HostSession` drives the tablet agent over a `wire.Channel` (real USB serial, a socketpair in
tests, or stdio).  It never decides policy on its own: the agent enforces the ordering gates; the
session performs the steps in the safe order and persists what the user must keep:

    1. hello / inspect / plan          (read-only)
    2. verify the boot_a image locally (size, AVB, stage0, ZHYB, boot-args policy, System UUID)
    3. backup                          (MBR + GPT copies + boot_a + boot_b -> workdir/backup/, sha256
                                        verified on arrival and acknowledged to the agent)
    4. mode A only: apply_gpt          (userdata filesystem shrunk first, then GPT rewritten)
    5. mode A/B only: upload_store     (bitmap, page runs, header sealed LAST)
    6. write_boot                      (96.00 MiB boot_a uploaded in chunks, verified after write)
    7. finalize                        (agent re-verifies the store and reports the summary)

Two-phase flow ("verify zero-flash first, then commit"): pass `flash_boot=False` to `run()` to stop
after step 5/4 with the boot image validated locally but NOT written to boot_a; the verified image is
saved by the caller for `fastboot boot` testing; once the user confirms, call `flash_boot(image)` on
the same session (agent state is still `sealed`) to upload, verify and finalize.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from . import boot_pack
from .boot_parts import verify_boot_a
from .store import PAGE
from .wire import CHUNK, MAX_PAYLOAD


class SessionError(Exception):
    pass


class HostSession:
    def __init__(self, channel, workdir=None, *, chunk: int = CHUNK, log=None):
        if chunk <= 0 or chunk % PAGE or chunk > MAX_PAYLOAD - 4096:
            raise SessionError(f"chunk must be a positive multiple of {PAGE} and <= {MAX_PAYLOAD - 4096}")
        self.channel = channel
        self.workdir = Path(workdir) if workdir is not None else None
        self.chunk = int(chunk)
        self.log = log or (lambda *_args, **_kwargs: None)
        self.mode: str | None = None
        self.hello_info: dict | None = None
        self.plan_info: dict | None = None

    # ------------------------------------------------------------------------------ calls
    def call(self, op: str, params: dict | None = None, *, blob: bytes = b""):
        return self.channel.call(op, params, blob=blob)

    def hello(self) -> dict:
        self.hello_info = self.call("hello")
        return self.hello_info

    def inspect(self) -> dict:
        return self.call("inspect")

    def plan(self, mode: str, *, macos_gib: int | None = None, debug: bool = False,
             system_uuid: str | None = None, userdata_used_bytes: int | None = None,
             userdata_fs: str | None = None, min_keep_gib: int | None = None,
             margin_bytes: int | None = None) -> dict:
        mode = str(mode).upper()
        if mode not in ("A", "B", "C"):
            raise SessionError(f"mode must be A, B or C (got {mode!r})")
        params = dict(mode=mode, debug=bool(debug))
        if macos_gib is not None:
            params["macos_gib"] = int(macos_gib)
        if system_uuid is not None:
            params["system_uuid"] = system_uuid
        if userdata_used_bytes is not None:
            params["userdata_used_bytes"] = int(userdata_used_bytes)
        if userdata_fs is not None:
            params["userdata_fs"] = userdata_fs
        if min_keep_gib is not None:
            params["min_keep_gib"] = int(min_keep_gib)
        if margin_bytes is not None:
            params["margin_bytes"] = int(margin_bytes)
        self.plan_info = self.call("plan", params)
        self.mode = mode
        return self.plan_info

    def status(self) -> dict:
        return self.call("status")

    # ------------------------------------------------------------------------------ backup
    def backup_info(self) -> dict:
        return self.call("backup_info")

    def backup(self, *, allow_existing: bool = False, progress=None) -> dict:
        """Download every backup item into workdir/backup, verify each digest and acknowledge it."""
        if self.workdir is None:
            raise SessionError("a work directory is required to store the backup")
        info = self.backup_info()
        items = info.get("items") or []
        names = [item["name"] for item in items]
        for required in ("mbr", "gpt_primary", "gpt_backup", "boot_a"):
            if required not in names:
                raise SessionError(f"agent backup plan is missing {required!r} (got {', '.join(names)})")
        bdir = self.workdir / "backup"
        if bdir.exists() and any(bdir.iterdir()) and not allow_existing:
            raise SessionError(f"backup directory already has files: {bdir}; use a fresh work directory")
        bdir.mkdir(parents=True, exist_ok=True)
        manifest_items: dict = {}
        total_bytes = sum(int(item["size"]) for item in items) or 1
        done_bytes = 0
        for item in items:
            name, size, want = item["name"], int(item["size"]), str(item["sha256"]).lower()
            if size <= 0:
                raise SessionError(f"agent reports an empty backup item {name!r}")
            path = bdir / f"{name}.bin"
            digest = hashlib.sha256()
            written = 0
            with open(path, "wb") as handle:
                while written < size:
                    n = min(self.chunk, size - written)
                    data = self.call("backup_read", {"name": name, "offset": written, "length": n})
                    if not isinstance(data, (bytes, bytearray)) or len(data) != n:
                        got = len(data) if isinstance(data, (bytes, bytearray)) else type(data).__name__
                        raise SessionError(f"backup_read {name}@{written}: expected {n} bytes, got {got}")
                    digest.update(data)
                    handle.write(data)
                    written += n
                handle.flush()
                os.fsync(handle.fileno())
            got = digest.hexdigest()
            if got != want:
                raise SessionError(f"backup digest mismatch for {name}: got {got}, expected {want}")
            if path.stat().st_size != size:
                raise SessionError(f"backup file {path} is {path.stat().st_size} B, expected {size} B")
            manifest_items[name] = dict(size=size, sha256=got, file=path.name)
            done_bytes += size
            if progress is not None:
                progress("backup", min(1.0, done_bytes / total_bytes), f"{name} ({done_bytes >> 20}/{total_bytes >> 20} MiB)")
        ack = self.call("backup_ack", {"entries": {k: v["sha256"] for k, v in manifest_items.items()}})
        if not ack.get("complete"):
            raise SessionError("agent did not accept the whole backup; still missing: "
                               + ", ".join(ack.get("missing") or ["unknown"]))
        manifest = dict(schema=1, created=time.strftime("%Y-%m-%dT%H:%M:%S%z"), mode=self.mode,
                        items=manifest_items)
        (bdir / "backup.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return manifest

    # ------------------------------------------------------------------------------ writes
    def apply_gpt(self) -> dict:
        return self.call("apply_gpt")

    def upload_store(self, bitmap: bytes, segments, progress=None) -> dict:
        if not isinstance(bitmap, (bytes, bytearray)):
            raise SessionError("bitmap must be bytes")
        begin = self.call("store_begin", {"bitmap_sha256": hashlib.sha256(bitmap).hexdigest()},
                          blob=bytes(bitmap))
        max_pages = self.chunk // PAGE
        total_pages = sum(len(data) // PAGE for _start, data in segments) or 1
        done_pages = 0
        for index, (start_page, data) in enumerate(segments):
            if not isinstance(data, (bytes, bytearray)) or not data:
                raise SessionError(f"store segment {index} is empty")
            if len(data) % PAGE:
                raise SessionError(f"store segment {index} length {len(data)} is not a multiple of {PAGE} B")
            page, pos = int(start_page), 0
            while pos < len(data):
                take = min(max_pages * PAGE, len(data) - pos)
                piece = bytes(data[pos:pos + take])
                self.call("store_pages", {"start_page": page, "sha256": hashlib.sha256(piece).hexdigest()},
                          blob=piece)
                page += take // PAGE
                pos += take
                done_pages += take // PAGE
                if progress is not None:
                    progress("store", min(1.0, done_pages / total_pages), "写入系统盘数据页")
        if progress is not None:
            progress("store", 1.0, "封存系统盘索引")
        seal = self.call("store_seal")
        if not seal.get("sealed"):
            raise SessionError("agent did not seal the store")
        return dict(begin=begin, seal=seal)

    def write_boot(self, image: bytes, progress=None) -> dict:
        if len(image) != boot_pack.PARTITION_BYTES:
            raise SessionError(f"boot_a image is {len(image)} B, expected {boot_pack.PARTITION_BYTES} B")
        opened = self.call("boot_begin", {"size": len(image)})
        if int(opened.get("size", -1)) != len(image):
            raise SessionError(f"agent accepted {opened.get('size')} B for boot_a, sent {len(image)} B")
        offset = 0
        while offset < len(image):
            take = min(self.chunk, len(image) - offset)
            self.call("boot_chunk", {"offset": offset}, blob=image[offset:offset + take])
            offset += take
            if progress is not None:
                progress("boot", min(1.0, offset / len(image)), f"上传引导镜像 {offset >> 20}/{len(image) >> 20} MiB")
        if progress is not None:
            progress("boot", 1.0, "回读校验引导镜像")
        result = self.call("boot_finish")
        if not result.get("verified"):
            raise SessionError("agent did not confirm the boot_a readback")
        return result

    def finalize(self) -> dict:
        return self.call("finalize")

    def flash_boot(self, boot_image: bytes, progress=None) -> dict:
        """Second phase of the deferred flow: upload boot_a, confirm the readback, finalize."""
        emit = progress or (lambda *_a, **_k: None)
        emit("boot", 0.0, "开始写入引导镜像")
        boot = self.write_boot(boot_image, progress=progress)
        emit("boot", 1.0, "引导镜像写入并校验通过")
        emit("finalize", 0.0, "完成收尾检查")
        final = self.finalize()
        emit("finalize", 1.0, "全部完成")
        return dict(boot=boot, final=final)

    # ------------------------------------------------------------------------------ full flow
    def run(self, mode: str, *, store=None, boot_image: bytes | None = None, macos_gib: int | None = None,
            debug: bool = False, system_uuid: str | None = None, dry_run: bool = False,
            userdata_used_bytes: int | None = None, userdata_fs: str | None = None,
            key_pem: str | bytes | None = None, min_keep_gib: int | None = None,
            margin_bytes: int | None = None, flash_boot: bool = True, progress=None) -> dict:
        """Run one complete mode A / B / C transaction (or a read-only dry run).

        With flash_boot=False the run stops after the store is sealed (or after backup for mode C)
        and boot_a is NOT written: the caller keeps the verified image for a zero-flash
        `fastboot boot` check and calls flash_boot(image) once the user confirms.
        """
        mode = str(mode).upper()
        if mode not in ("A", "B", "C"):
            raise SessionError(f"mode must be A, B or C (got {mode!r})")
        emit = progress or (lambda *_a, **_k: None)
        self.log(f"== mode {mode} ==")
        emit("inspect", 0.0, "正在连接平板并读取设备信息")
        hello = self.hello()
        emit("inspect", 0.35, "正在检查分区表与设备状态")
        inspection = self.inspect()
        if not inspection.get("ok"):
            raise SessionError("device check failed: " + "; ".join(inspection.get("problems") or []))
        emit("inspect", 0.6, "正在计算安全的安装方案")
        plan = self.plan(mode, macos_gib=macos_gib, debug=debug, system_uuid=system_uuid,
                         userdata_used_bytes=userdata_used_bytes, userdata_fs=userdata_fs,
                         min_keep_gib=min_keep_gib, margin_bytes=margin_bytes)
        boot_check = None
        if boot_image is not None:
            emit("inspect", 0.85, "正在验证引导镜像的完整性与签名")
            check = verify_boot_a(boot_image, key_pem=key_pem, debug=debug, system_uuid=system_uuid)
            boot_check = dict(ok=check["ok"], problems=check["problems"])
            if not check["ok"]:
                raise SessionError("boot_a image rejected: " + "; ".join(check["problems"]))
        emit("inspect", 1.0, "设备检查与方案生成通过")
        if dry_run:
            return dict(dry_run=True, mode=mode, hello=hello, inspect=inspection, plan=plan,
                        boot_check=boot_check)
        if boot_image is None:
            raise SessionError(f"mode {mode} needs a boot_a image")
        if mode in ("A", "B"):
            if store is None:
                raise SessionError(f"mode {mode} needs the macOS store payload (bitmap + page runs)")
            if callable(store):
                store = store(plan)
            bitmap, segments = store
        else:
            bitmap, segments = None, None
        emit("backup", 0.0, "开始完整备份（分区表与引导）")
        backup = self.backup(progress=progress)
        emit("backup", 1.0, "备份完成并已校验")
        if mode == "A":
            emit("gpt", 0.0, "正在无损缩小安卓数据分区并写入新分区表")
            gpt = self.apply_gpt()
            emit("gpt", 1.0, "分区调整完成")
        else:
            gpt = None
            emit("gpt", 1.0, "分区表保持不变")
        if mode in ("A", "B"):
            emit("store", 0.0, "正在准备 macOS 系统盘数据")
            store_result = self.upload_store(bitmap, segments, progress=progress)
            emit("store", 1.0, "系统盘数据已写入并封存")
        else:
            store_result = None
            emit("store", 1.0, "模式 C 不触碰系统盘与数据")
        if not flash_boot:
            state = self.status()
            self.log("boot_a deferred: backup/table/store complete, boot_a NOT written yet")
            emit("pending", 1.0, "已停在写入引导之前：等待免刷验证确认")
            return dict(dry_run=False, mode=mode, hello=hello, inspect=inspection, plan=plan,
                        boot_check=boot_check, backup=backup, gpt=gpt, store=store_result,
                        boot=None, final=None, pending_boot=True, state=state.get("state"))
        emit("boot", 0.0, "正在写入引导镜像")
        boot = self.write_boot(boot_image, progress=progress)
        emit("boot", 1.0, "引导镜像写入并校验通过")
        emit("finalize", 0.0, "正在完成最后检查")
        final = self.finalize()
        emit("finalize", 1.0, "全部完成")
        return dict(dry_run=False, mode=mode, hello=hello, inspect=inspection, plan=plan,
                    boot_check=boot_check, backup=backup, gpt=gpt, store=store_result, boot=boot,
                    final=final, pending_boot=False)
