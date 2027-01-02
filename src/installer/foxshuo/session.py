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
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import apple_fetch, boot_pack
from .boot_parts import verify_boot_a
from .store import PAGE
from .transport import SerialError
from .wire import CHUNK, MAX_PAYLOAD, WireError

DEFAULT_APPLE_CACHE = Path.home() / ".cache" / "foxshuo" / "apple"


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
    @contextmanager
    def _long_rpc_timeout(self, min_seconds: float = 3600.0):
        streams = []
        seen = set()
        for attr in ("reader", "writer"):
            ep = getattr(self.channel, attr, None)
            st = getattr(ep, "stream", None)
            if st is not None and hasattr(st, "timeout") and id(st) not in seen:
                seen.add(id(st))
                prev = getattr(st, "timeout", None)
                if prev is not None and prev < min_seconds:
                    streams.append((st, prev))
                    st.timeout = min_seconds
        try:
            yield
        finally:
            for st, prev in streams:
                st.timeout = prev

    def call(self, op: str, params: dict | None = None, *, blob: bytes = b"", on_progress=None):
        if on_progress is None:
            return self.channel.call(op, params, blob=blob)
        import inspect
        try:
            sig = inspect.signature(self.channel.call)
            if "on_progress" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return self.channel.call(op, params, blob=blob, on_progress=on_progress)
        except (TypeError, ValueError):
            pass
        return self.channel.call(op, params, blob=blob)

    def hello(self) -> dict:
        self.hello_info = self.call("hello")
        return self.hello_info

    def inspect(self) -> dict:
        return self.call("inspect")

    def plan(self, mode: str, *, macos_gib: int | None = None, debug: bool = False,
             system_uuid: str | None = None, userdata_used_bytes: int | None = None,
             userdata_fs: str | None = None, erase_userdata: bool = False,
             estimate_only: bool = False,
             min_keep_gib: int | None = None, margin_bytes: int | None = None) -> dict:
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
        if erase_userdata:
            params["erase_userdata"] = True
        if estimate_only:
            params["estimate_only"] = True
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
                with self._long_rpc_timeout(60.0):
                    while written < size:
                        n = min(self.chunk, size - written)
                        last_exc: Exception | None = None
                        data = None
                        for attempt in range(3):
                            try:
                                data = self.call("backup_read", {"name": name, "offset": written, "length": n})
                                break
                            except (SerialError, WireError) as exc:
                                last_exc = exc
                                if attempt < 2:
                                    self.log(f"backup_read {name}@{written} timed out/errored ({exc}), retry {attempt + 1}/2")
                        if data is None:
                            raise SessionError(f"backup_read {name}@{written} failed after retries: {last_exc}")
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
        with self._long_rpc_timeout(3600.0):
            return self.call("apply_gpt")

    def upload_scratch_files(self, files: dict[str, Path], *, build: str = "26C91", progress=None) -> dict:
        """Stream {relative_scratch_name: local_path} to tablet scratch ext4 with per-file SHA resume."""
        with self._long_rpc_timeout(600.0):
            prep = self.call("scratch_prepare", {"build": build})
        items: list[tuple[str, Path, int, str]] = []
        total_bytes = 0
        for rel, path in sorted(files.items()):
            p = Path(path)
            sz = p.stat().st_size
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                while blk := fh.read(1 << 20):
                    h.update(blk)
            items.append((rel, p, sz, h.hexdigest()))
            total_bytes += sz
        sent_total = 0
        for rel, p, sz, digest in items:
            with self._long_rpc_timeout(600.0):
                opened = self.call("scratch_open", {"name": rel, "size": sz, "sha256": digest})
            if opened.get("already_present"):
                sent_total += sz
                if progress is not None:
                    progress("transfer", min(1.0, sent_total / (total_bytes or 1)), f"已缓存 {rel}")
                continue
            off = int(opened.get("received", 0))
            sent_total += off
            with open(p, "rb") as fh:
                fh.seek(off)
                while off < sz:
                    data = fh.read(self.chunk)
                    if not data:
                        break
                    self.call("scratch_chunk", {"name": rel, "offset": off}, blob=data)
                    off += len(data)
                    sent_total += len(data)
                    if progress is not None:
                        progress("transfer", min(1.0, sent_total / (total_bytes or 1)),
                                 f"传输 {rel} ({sent_total >> 20}/{total_bytes >> 20} MiB)")
            self.call("scratch_finish", {"name": rel})
        return dict(prepare=prep, count=len(items), total_bytes=total_bytes)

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
        with self._long_rpc_timeout(600.0):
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
        with self._long_rpc_timeout(300.0):
            result = self.call("boot_finish")
        if not result.get("verified"):
            raise SessionError("agent did not confirm the boot_a readback")
        return result

    def finalize(self) -> dict:
        return self.call("finalize")

    def reboot(self, target: str = "normal") -> dict:
        return self.call("reboot", {"target": target})

    def pull_boot(self, dest_path: Path, total_bytes: int, expected_sha256: str, *,
                  debug: bool = False, system_uuid: str | None = None,
                  key_pem: str | bytes | None = None, progress=None) -> Path:
        """Download an assembled-but-unflashed boot_a image from the tablet and verify it locally."""
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        buf = bytearray()
        off = 0
        while off < total_bytes:
            take = min(self.chunk, total_bytes - off)
            part = self.call("boot_pull", {"offset": off, "length": take})
            if not isinstance(part, (bytes, bytearray)) or len(part) != take:
                raise SessionError(f"boot_pull truncated at offset {off}")
            buf.extend(part)
            off += take
            if progress is not None:
                progress("boot_pull", min(1.0, off / (total_bytes or 1)),
                         f"回传免刷验证引导镜像 {off >> 20}/{total_bytes >> 20} MiB")
        data = bytes(buf)
        got = hashlib.sha256(data).hexdigest()
        if got != expected_sha256:
            raise SessionError(f"pulled boot_a SHA-256 mismatch ({got} != {expected_sha256})")
        check = verify_boot_a(data, key_pem=key_pem, debug=debug, system_uuid=system_uuid)
        if not check["ok"]:
            raise SessionError("pulled boot_a image rejected: " + "; ".join(check["problems"]))
        dest_path.write_bytes(data)
        return dest_path

    def _collect_prebuilt_files(self, prebuilt_dir: Path) -> dict[str, Path]:
        pdir = Path(prebuilt_dir)
        sums_path = pdir / "PREBUILT-SHA256SUMS"
        manifest_path = pdir / "prebuilt-manifest.json"
        if not sums_path.is_file() or not manifest_path.is_file():
            raise SessionError(f"prebuilt directory missing PREBUILT-SHA256SUMS or prebuilt-manifest.json: {pdir}")
        raw_sums = sums_path.read_text(encoding="utf-8")
        kept_lines: list[str] = []
        has_installer_line = False
        files: dict[str, Path] = {
            "prebuilt/PREBUILT-SHA256SUMS": sums_path,
            "prebuilt/prebuilt-manifest.json": manifest_path,
        }
        for line in raw_sums.splitlines(keepends=True):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                kept_lines.append(line)
                continue
            parts = stripped.split(None, 1)
            if len(parts) != 2 or len(parts[0]) != 64:
                raise SessionError(f"malformed PREBUILT-SHA256SUMS line: {stripped!r}")
            digest, name = parts[0].lower(), parts[1].lstrip("*").strip()
            if name == "installer.img":
                has_installer_line = True
                continue
            kept_lines.append(line)
            cand = pdir / name
            if not cand.is_file():
                raise SessionError(f"prebuilt file missing: {cand}")
            h = hashlib.sha256()
            with open(cand, "rb") as fh:
                while blk := fh.read(1 << 20):
                    h.update(blk)
            if h.hexdigest() != digest:
                raise SessionError(f"prebuilt checksum mismatch for {name}")
            if name != "prebuilt-manifest.json":
                files[f"prebuilt/{name}"] = cand
        if has_installer_line:
            embed_text = "".join(kept_lines)
            if self.workdir is not None:
                self.workdir.mkdir(parents=True, exist_ok=True)
                embed_path = self.workdir / "prebuilt-embed.sha256"
            else:
                fd, tmp_name = tempfile.mkstemp(prefix="foxshuo_sums_", suffix=".sha256")
                os.close(fd)
                embed_path = Path(tmp_name)
            embed_path.write_text(embed_text, encoding="utf-8")
            files["prebuilt/PREBUILT-SHA256SUMS"] = embed_path
        return files

    def _resolve_prebuilt_dir(self, prebuilt_dir: str | Path | None) -> Path:
        if prebuilt_dir:
            return Path(prebuilt_dir)
        here = Path(__file__).resolve()
        candidates = []
        if self.workdir is not None:
            candidates.append(self.workdir / "dist")
        for parent in here.parents[:5]:
            candidates.append(parent)
            candidates.append(parent / "dist")
            candidates.append(parent / "out/dist")
        cwd = Path.cwd()
        candidates.extend((cwd, cwd / "dist", cwd / "out/dist"))
        for cand in candidates:
            if (cand / "PREBUILT-SHA256SUMS").is_file() and (cand / "prebuilt-manifest.json").is_file():
                return cand
        raise SessionError("mode A/B requires prebuilt_dir containing PREBUILT-SHA256SUMS and zhiyu-prebuilt-*.tar.zst")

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
            erase_userdata: bool = False, key_pem: str | bytes | None = None,
            min_keep_gib: int | None = None, margin_bytes: int | None = None,
            flash_boot: bool = True, allow_existing_backup: bool = False,
            apple_dir: str | Path | None = None,
            apple_mirror: str | Path | None = None, prebuilt_dir: str | Path | None = None,
            account: dict | None = None, allow_unlisted_firmware: bool = False, progress=None) -> dict:
        """Run one complete mode A / B / C transaction (or a read-only dry run).

        In mode A/B when `store` and `boot_image` are omitted, Option 2 in-tablet assembly is
        used: Apple IPSW members are fetched/verified on the host, streamed alongside verified
        prebuilt archives to the tablet's scratch ext4, and APFS + TrustCache + KC/ADT + boot_a
        are assembled natively on the tablet. With flash_boot=False the run stops after sealing
        the store and pulls `boot_a-pending.img` back to the host for `fastboot boot` testing.
        """
        mode = str(mode).upper()
        if mode not in ("A", "B", "C"):
            raise SessionError(f"mode must be A, B or C (got {mode!r})")
        emit = progress or (lambda *_a, **_k: None)
        on_tablet_assemble = (store is None and boot_image is None and not dry_run)
        staged_uploads: dict[str, Path] | None = None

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
                         erase_userdata=erase_userdata,
                         estimate_only=bool(dry_run and mode == "A" and not erase_userdata and userdata_used_bytes is None),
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
        if on_tablet_assemble:
            pdir = self._resolve_prebuilt_dir(prebuilt_dir)
            emit("prebuilt", 0.0, "正在校验本地预编译包")
            prebuilt_files = self._collect_prebuilt_files(pdir)
            mirror_path = Path(apple_mirror).expanduser() if apple_mirror else None
            if apple_dir is not None:
                cache_dir = Path(apple_dir).expanduser()
            elif mirror_path is not None and (
                apple_fetch.inspect_apple_boot_dir(mirror_path)["ready"]
                if mode == "C" else apple_fetch.inspect_apple_dir(mirror_path)["ready"]
            ):
                cache_dir = mirror_path
            else:
                cache_dir = DEFAULT_APPLE_CACHE
            if mode == "C":
                emit("apple_download", 0.0, "正在准备轻量化 Apple 引导校验输入（约 32 MiB）")
                apple_files = apple_fetch.fetch_apple_boot_inputs(cache_dir, mirror=mirror_path, progress=progress)
            else:
                emit("apple_download", 0.0, "正在准备 Apple macOS 镜像输入")
                apple_files = apple_fetch.fetch_apple_inputs(cache_dir, mirror=mirror_path, progress=progress)
            staged_uploads = {**apple_files, **prebuilt_files}
        if not on_tablet_assemble and boot_image is None:
            raise SessionError(f"mode {mode} needs a boot_a image")
        if mode in ("A", "B") and not on_tablet_assemble:
            if store is None:
                raise SessionError(f"mode {mode} needs the macOS store payload (bitmap + page runs)")
            if callable(store):
                store = store(plan)
            bitmap, segments = store
        else:
            bitmap, segments = None, None
        emit("backup", 0.0, "开始完整备份（分区表与引导）")
        backup = self.backup(allow_existing=allow_existing_backup, progress=progress)
        emit("backup", 1.0, "备份完成并已校验")
        if mode == "A":
            emit("gpt", 0.0, "正在无损缩小安卓数据分区并写入新分区表")
            gpt = self.apply_gpt()
            emit("gpt", 1.0, "分区调整完成")
        else:
            gpt = None
            emit("gpt", 1.0, "分区表保持不变")
        if on_tablet_assemble:
            assert staged_uploads is not None
            msg_tx = ("正在向平板暂存区传输保资料增量升级包（约 45 MiB）" if mode == "C"
                      else "正在向平板暂存区传输系统资源（支持断点续传）")
            emit("transfer", 0.0, msg_tx)
            transfer = self.upload_scratch_files(staged_uploads, progress=progress)
            msg_asm = ("正在平板端保资料增量升级驱动与引导（macOS 数据盘保持不动）" if mode == "C"
                       else "正在平板端就地组装 macOS 系统盘与引导")
            emit("assemble", 0.0, msg_asm)
            with self._long_rpc_timeout(3600.0):
                asm = self.call("assemble_install", {
                    "build": apple_fetch.DEFAULT_BUILD,
                    "system_uuid": system_uuid,
                    "debug": bool(debug),
                    "account": account,
                    "flash_boot": bool(flash_boot),
                    "allow_unlisted_firmware": bool(allow_unlisted_firmware),
                }, on_progress=progress)
            store_result = dict(assembled=asm, transfer=transfer)
            pending_path = None
            if not flash_boot:
                if self.workdir is None:
                    raise SessionError("workdir is required to save pulled pending boot_a")
                pending_path = self.pull_boot(
                    self.workdir / "boot_a-pending.img",
                    int(asm["boot_a_bytes"]),
                    str(asm["boot_a_sha256"]),
                    debug=debug,
                    system_uuid=asm.get("system_uuid") or system_uuid,
                    key_pem=key_pem,
                    progress=progress,
                )
                state = self.status()
                self.log("boot_a deferred: assembled store sealed, boot_a NOT written yet")
                emit("pending", 1.0, "系统盘已就地封装完成，等待免刷验证后固化引导")
                return dict(dry_run=False, mode=mode, hello=hello, inspect=inspection, plan=plan,
                            boot_check=boot_check, backup=backup, gpt=gpt, store=store_result,
                            boot=None, final=None, pending_boot=True, state=state.get("state"),
                            boot_a_pending_path=str(pending_path),
                            boot_a_sha256=asm["boot_a_sha256"],
                            system_uuid=asm.get("system_uuid"))
            boot = dict(verified=True, sha256=asm["boot_a_sha256"], assembled_in_place=True)
            emit("finalize", 0.0, "正在完成最后检查")
            final = self.finalize()
            emit("finalize", 1.0, "全部完成")
            return dict(dry_run=False, mode=mode, hello=hello, inspect=inspection, plan=plan,
                        boot_check=boot_check, backup=backup, gpt=gpt, store=store_result,
                        boot=boot, final=final, pending_boot=False,
                        system_uuid=asm.get("system_uuid"))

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
