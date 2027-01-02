# SPDX-License-Identifier: BSD-2-Clause-Patent
"""On-tablet transaction agent for TB378FC: the state machine that actually mutates the device.

`TabletAgent` wraps a LUN-0 `Disk` (the partition table + `userdata` + `macos`) plus the `boot_a`
/ `boot_b` partition targets.  It is exposed to the host as plain `op_*` operations over
`foxshuo.wire.Channel` (one op per RPC).  Every write is gated:

    plan  ->  full backup downloaded and acknowledged  ->  [mode A: shrink userdata FS, write GPT]
          ->  [mode A/B: store pages, header written LAST]  ->  boot_a written LAST of all
          ->  finalize

Invariants enforced here (not by the host):
  * mode B / C never write the partition table; mode C never touches the `macos` partition;
  * no mutation of any kind before every backup item (MBR, primary/backup GPT, boot_a, boot_b)
    has been read by the host and its SHA-256 acknowledged;
  * `boot_a` uploads must be exactly 96.00 MiB, AVB-SHA256_RSA4096 valid, carry the stage0
    metadata block and a ZHYB whose boot-args obey the policy of the plan (debug flag, expected
    System UUID), and are read back and compared after writing;
  * once `finalize` ran (or after boot_a was written) no further write is accepted.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path, PurePosixPath

from . import boot_pack
from .board import Board, load_board
from .device_check import inspect_table
from .disk import Disk
from .fsprobe import probe_partition
from .gpt import GPTError, PartitionTable, read_table, write_table
from .plan import InstallPlan, PlanError, plan_install, plan_upgrade
from .store import StoreError, StoreGeometry, StoreWriter, verify_store

AGENT_VERSION = "2.1.1"
READ_LIMIT = 2 * 1024 * 1024  # max bytes in one backup_read reply
HASH_CHUNK = 1 * 1024 * 1024


class AgentError(Exception):
    """A refusal or failure with a stable machine-readable `code`."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class TabletAgent:
    """Tablet-side transaction agent.  All parameters are injected (disk, boot targets, resizer)."""

    def __init__(self, disk: Disk, board: Board | None = None, *, boot_a: Disk | None = None,
                 boot_b: Disk | None = None, fs_resizer=None, device: dict | None = None,
                 userdata_node: str | None = None, modem_image: str | None = None,
                 vendor_image: str | None = None, super_node: str | None = None,
                 vendor_extents=None, metadata_node: str | None = None,
                 persist_node: str | None = None, probe_problems=None,
                 work_root: str | None = None, scratch_dir: str | Path | None = None,
                 assembler=None, preserve_assembler=None, version: str = AGENT_VERSION, rebooter=None):
        self.disk = disk
        self.board = board or load_board()
        self.boot_targets = {"boot_a": boot_a, "boot_b": boot_b}
        self.fs_resizer = fs_resizer
        self.device = dict(device or {})
        self.userdata_node = userdata_node
        self.modem_image = modem_image
        self.vendor_image = vendor_image
        self.super_node = super_node
        self.vendor_extents = [(int(o), int(s)) for o, s in vendor_extents] if vendor_extents else None
        self.metadata_node = metadata_node
        self.persist_node = persist_node
        self.probe_problems = [str(p) for p in (probe_problems or ())]
        self.work_root = work_root or "/run/foxshuo-work"
        self.scratch_dir_override = Path(scratch_dir) if scratch_dir else None
        self.assembler = assembler
        self.preserve_assembler = preserve_assembler
        self.version = version
        self.rebooter = rebooter
        self.progress_cb = None
        self.log: list[str] = []
        self._reset_state()

    # ------------------------------------------------------------------------------ state
    def _reset_state(self) -> None:
        self.mode: str | None = None
        self.table: PartitionTable | None = None
        self.info = None
        self.plan = None
        self.geometry: StoreGeometry | None = None
        self.macos_first: int | None = None
        self.debug = False
        self.system_uuid: str | None = None
        self.userdata_fs: str | None = None
        self._estimate_only: bool = False
        self._plan_fingerprint = None
        self._entries: list | None = None
        self._acked: dict = {}
        self._writer: StoreWriter | None = None
        self._sealed = False
        self._sealed_verify: dict | None = None
        self._gpt_applied = False
        self._boot_buf: bytearray | None = None
        self._boot_size = 0
        self._boot_written = False
        self._boot_sha: str | None = None
        self._pending_boot_path: Path | None = None
        self._done = False
        self._scratch_root: Path | None = None
        self._scratch_loop: str | None = None
        self._scratch_meta: dict | None = None
        self._scratch_files: dict[str, dict] = {}

    def _note(self, text: str) -> None:
        self.log.append(f"{time.strftime('%H:%M:%S')} {text}")

    def state_name(self) -> str:
        if self._done:
            return "done"
        if self._boot_written:
            return "boot_written"
        if self._sealed:
            return "sealed"
        if self._writer is not None:
            return "storing"
        if self._gpt_applied:
            return "gpt_applied"
        if self._entries is not None and self._backup_complete():
            return "backed_up"
        if self.plan is not None:
            return "planned"
        if self.info is not None:
            return "inspected"
        return "new"

    # ------------------------------------------------------------------------------ helpers
    def _table(self) -> PartitionTable:
        try:
            return read_table(self.disk, sector=self.board.sector_bytes)
        except GPTError as exc:
            raise AgentError("gpt_invalid", str(exc))

    def _fingerprint(self, table: PartitionTable):
        return (table.disk_guid, tuple(
            (n, e.first, e.last, e.name, e.type_guid, e.unique_guid) for n, e in table.numbered()))

    def _source_disk(self, source: str) -> Disk:
        if source == "disk":
            return self.disk
        disk = self.boot_targets.get(source)
        if disk is None:
            raise AgentError("backup_target_missing", f"{source} target is not attached")
        return disk

    def _hash_source(self, source: str, offset: int, size: int) -> str:
        disk = self._source_disk(source)
        digest = hashlib.sha256()
        pos = 0
        while pos < size:
            n = min(HASH_CHUNK, size - pos)
            digest.update(disk.read(offset + pos, n))
            pos += n
        return digest.hexdigest()

    def _build_backup_items(self) -> list:
        if self._entries is not None:
            return self._entries
        table = self.table or self._table()
        sector = self.board.sector_bytes
        total = self.disk.size_bytes // sector
        entry_sectors = table.entry_sectors
        primary_entry_sectors = max(entry_sectors, max(0, table.first_usable - 2))
        backup_entry_sectors = max(entry_sectors, max(0, total - 2 - table.last_usable))
        items = [
            ("mbr", "disk", 0, sector),
            ("gpt_primary", "disk", sector, (1 + primary_entry_sectors) * sector),
            ("gpt_backup", "disk", (total - 1 - backup_entry_sectors) * sector, (1 + backup_entry_sectors) * sector),
        ]
        boot_a = self.boot_targets.get("boot_a")
        if boot_a is None:
            raise AgentError("backup_target_missing",
                             "boot_a target not attached: refusing to start without a boot_a backup")
        for name in ("boot_a", "boot_b"):
            target = self.boot_targets.get(name)
            if target is not None:
                items.append((name, name, 0, target.size_bytes))
        entries = []
        for name, source, offset, size in items:
            entries.append(dict(name=name, source=source, offset=offset, size=size,
                                sha256=self._hash_source(source, offset, size)))
        self._entries = entries
        return entries

    def _entry(self, name: str) -> dict:
        for entry in self._build_backup_items():
            if entry["name"] == name:
                return entry
        raise AgentError("unknown_backup_item", f"no backup item named {name!r}")

    def _backup_complete(self) -> bool:
        if self._entries is None:
            return False
        return all(entry["sha256"] == self._acked.get(entry["name"]) for entry in self._entries)

    def _require_backup(self) -> None:
        if self._entries is None:
            self._build_backup_items()
        missing = [e["name"] for e in self._entries if e["sha256"] != self._acked.get(e["name"])]
        if missing:
            raise AgentError("backup_incomplete",
                             "refusing to write before the full backup is acknowledged; missing: "
                             + ", ".join(missing))

    def _require_not_done(self) -> None:
        if self._done:
            raise AgentError("state_error", "installation already finalized")
        if self._boot_written:
            raise AgentError("state_error", "boot_a was already written; no further changes allowed")

    def _require_mode(self, *modes: str) -> None:
        if self.mode is None:
            raise AgentError("state_error", "no plan yet: call plan first")
        if self.mode not in modes:
            raise AgentError("not_allowed", f"mode {self.mode} does not allow this operation (allowed: {', '.join(modes)})")

    # ------------------------------------------------------------------------------ ops
    def handle(self, op: str, params: dict | None = None, blob: bytes = b""):
        method = getattr(self, "op_" + str(op), None)
        if method is None:
            raise AgentError("unknown_op", f"no such operation: {op!r}")
        return method(params or {}, bytes(blob or b""))

    def op_hello(self, params: dict, blob: bytes) -> dict:
        product = str(self.device.get("product", ""))
        if product and "TB378FC" not in product.upper():
            raise AgentError("wrong_device", f"this is a {product!r} installer for {self.board.model}; got {product!r}")
        return dict(agent_version=self.version, board=self.board.name, model=self.board.model, soc=self.board.soc,
                    sector_bytes=self.board.sector_bytes, disk_bytes=self.disk.size_bytes,
                    disk_sectors=self.disk.size_bytes // self.board.sector_bytes,
                    serial=self.device.get("serial"), layout=(self.info.layout if self.info else None),
                    state=self.state_name())

    def _collect_diagnostics(self, info) -> dict:
        apfs_loaded = False
        for proc_file in ("/proc/filesystems", "/proc/modules"):
            try:
                if "apfs" in Path(proc_file).read_text(encoding="utf-8", errors="replace"):
                    apfs_loaded = True
                    break
            except OSError:
                pass
        userdata_probe = None
        if info and info.userdata:
            try:
                userdata_probe = probe_partition(self.disk, info.userdata["first"],
                                                 self.board.sector_bytes, node_path=self.userdata_node)
            except Exception as exc:
                userdata_probe = dict(fs="error", detail=str(exc))
        path_with_opt = os.environ.get("PATH", "") + ":/opt/foxshuo/bin"
        tools = {}
        for tool in ("mkapfs", "apfsck", "macho-inventory", "debugfs", "losetup",
                     "dump.f2fs", "resize.f2fs", "e2fsck", "resize2fs", "mount", "umount", "unshare", "lz4"):
            tools[tool] = bool(shutil.which(tool, path=path_with_opt))
        aea_crypto, aea_lzfse, aea_err = False, False, None
        from . import apple_aea
        try:
            apple_aea._require_cryptography()
            aea_crypto = True
            apple_aea._Lzfse()
            aea_lzfse = True
        except Exception as exc:
            aea_err = f"{type(exc).__name__}: {exc}"
        aea_ready = dict(ok=(aea_crypto and aea_lzfse and hasattr(apple_aea, "decrypt_file")),
                         cryptography=aea_crypto, lzfse=aea_lzfse,
                         decrypt_file=hasattr(apple_aea, "decrypt_file"), error=aea_err)
        return dict(
            apfs_ko=Path("/lib/modules/apfs.ko").is_file(),
            apfs_loaded=apfs_loaded,
            loop_control=Path("/dev/loop-control").exists(),
            aea_ready=aea_ready,
            modem_image=self.modem_image,
            vendor_image=self.vendor_image,
            super_node=self.super_node,
            vendor_extents=[[o, s] for o, s in self.vendor_extents] if self.vendor_extents else None,
            metadata_node=self.metadata_node,
            persist_node=self.persist_node,
            userdata_node=self.userdata_node,
            userdata_probe=userdata_probe,
            probe_problems=list(self.probe_problems),
            tools=tools,
        )

    def op_inspect(self, params: dict, blob: bytes) -> dict:
        table = self._table()
        info = inspect_table(table, self.board)
        self.table = table
        self.info = info
        self._note(f"inspect: layout={info.layout} ok={info.ok}")
        return dict(ok=info.ok, layout=info.layout, disk_sectors=info.disk_sectors, sector=info.sector,
                    userdata=info.userdata, macos=info.macos, problems=info.problems, notes=info.notes,
                    gpt_source=table.source, gpt_problems=table.problems,
                    diagnostics=self._collect_diagnostics(info))

    def op_plan(self, params: dict, blob: bytes) -> dict:
        if self._gpt_applied or self._sealed or self._boot_written or self._writer is not None:
            raise AgentError("state_error", "cannot re-plan after writes have started")
        mode = str(params.get("mode", "")).upper()
        if mode not in ("A", "B", "C"):
            raise AgentError("bad_mode", f"mode must be A, B or C (got {params.get('mode')!r})")
        debug = bool(params.get("debug", False))
        system_uuid = params.get("system_uuid")
        if system_uuid is not None:
            try:
                system_uuid = boot_pack.canonical_uuid(str(system_uuid))
            except boot_pack.BootPackError as exc:
                raise AgentError("bad_uuid", str(exc))
        table = self._table()
        if self.info is None or self.info.disk_sectors != table.total_sectors:
            self.info = inspect_table(table, self.board)
        self.table = table
        warnings: list[str] = []
        requires_erase_userdata = False
        estimate_only = False
        if mode == "A":
            used = params.get("userdata_used_bytes")
            fs = params.get("userdata_fs")
            if used is None:
                if not self.info.ok or not self.info.userdata:
                    raise AgentError("inspect_failed", "cannot probe userdata: " + "; ".join(self.info.problems))
                probe = probe_partition(self.disk, self.info.userdata["first"], self.board.sector_bytes,
                                        node_path=self.userdata_node)
                if probe["fs"] == "unknown":
                    if bool(params.get("erase_userdata", False)):
                        used, fs = 0, "wipe"
                        requires_erase_userdata = True
                    elif bool(params.get("estimate_only", False)):
                        used, fs = 0, "wipe"
                        requires_erase_userdata = True
                        estimate_only = True
                    else:
                        raise AgentError("userdata_unknown",
                                         "cannot determine userdata usage on the tablet "
                                         "(encrypted Android userdata requires erase_userdata=true, or pass userdata_used_bytes/f2fs)")
                elif probe["used_bytes"] is None:
                    raise AgentError("userdata_unknown", "f2fs userdata: pass userdata_used_bytes explicitly")
                else:
                    used, fs = probe["used_bytes"], probe["fs"]
            fs = fs or "ext4"
            try:
                plan = plan_install(table, self.board, macos_gib=params.get("macos_gib"),
                                    userdata_used_bytes=int(used), userdata_fs=fs,
                                    min_keep_gib=params.get("min_keep_gib"),
                                    margin_bytes=params.get("margin_bytes"), strict_usage=True,
                                    device_path=self.board.disk)
            except PlanError as exc:
                raise AgentError("plan_failed", str(exc))
            self.plan = plan
            self.userdata_fs = fs
            self._estimate_only = estimate_only
            self.geometry = StoreGeometry(plan.macos.size_bytes(self.board.sector_bytes))
            self.macos_first = plan.macos.first
            warnings.extend(plan.warnings)
            result = dict(
                mode=mode,
                macos=dict(number=plan.macos_number, first=plan.macos.first, last=plan.macos.last,
                           size_bytes=plan.macos.size_bytes(self.board.sector_bytes)),
                userdata=dict(number=plan.userdata_number, old_first=plan.userdata_old.first,
                              old_last=plan.userdata_old.last, new_last=plan.userdata_new.last,
                              new_bytes=plan.userdata_new.size_bytes(self.board.sector_bytes)),
                required_keep_bytes=plan.required_keep_bytes, max_macos_gib=plan.max_macos_gib,
                requires_erase_userdata=requires_erase_userdata,
                shrink=plan.shrink)
        else:
            try:
                upgrade = plan_upgrade(table, self.board)
            except PlanError as exc:
                raise AgentError("plan_failed", str(exc))
            self.plan = upgrade
            self.geometry = upgrade.geometry
            self.macos_first = upgrade.macos_entry.first
            warnings.extend(upgrade.warnings)
            result = dict(
                mode=mode,
                macos=dict(number=upgrade.macos_number, first=upgrade.macos_entry.first,
                           last=upgrade.macos_entry.last,
                           size_bytes=upgrade.macos_entry.size_bytes(self.board.sector_bytes)),
                partition_table="unchanged")
        self.mode = mode
        self.debug = debug
        self.system_uuid = system_uuid
        self._plan_fingerprint = self._fingerprint(table)
        result.update(geometry=self.geometry.to_dict(), warnings=warnings, debug=debug,
                      system_uuid=system_uuid)
        self._note(f"plan: mode={mode} macos={result['macos']['first']}..{result['macos']['last']}")
        return result

    # -- backup ---------------------------------------------------------------------------
    def op_backup_info(self, params: dict, blob: bytes) -> dict:
        entries = self._build_backup_items()
        return dict(items=[dict(name=e["name"], size=e["size"], sha256=e["sha256"]) for e in entries],
                    acked=sorted(self._acked), complete=self._backup_complete())

    def op_backup_read(self, params: dict, blob: bytes) -> bytes:
        entry = self._entry(str(params.get("name", "")))
        try:
            offset = int(params.get("offset", 0))
            length = int(params.get("length", 0))
        except (TypeError, ValueError):
            raise AgentError("bad_request", "offset and length must be integers")
        if offset < 0 or length <= 0 or length > READ_LIMIT or offset + length > entry["size"]:
            raise AgentError("bad_request",
                             f"backup read range {offset}+{length} is invalid (size {entry['size']}, limit {READ_LIMIT})")
        disk = self._source_disk(entry["source"])
        return disk.read(entry["offset"] + offset, length)

    def op_backup_ack(self, params: dict, blob: bytes) -> dict:
        entries = {e["name"]: e for e in self._build_backup_items()}
        given = params.get("entries")
        if not isinstance(given, dict) or not given:
            raise AgentError("bad_request", "entries must be a non-empty {name: sha256} object")
        for name, digest in given.items():
            entry = entries.get(name)
            if entry is None:
                raise AgentError("unknown_backup_item", f"no backup item named {name!r}")
            if str(digest).lower() != entry["sha256"]:
                raise AgentError("backup_digest_mismatch", f"{name}: host digest {digest} != agent digest {entry['sha256']}")
        for name, digest in given.items():
            self._acked[name] = str(digest).lower()
        missing = [e["name"] for e in self._build_backup_items() if e["name"] not in self._acked]
        if not missing:
            self._note("backup acknowledged: " + ", ".join(e["name"] for e in self._build_backup_items()))
        return dict(complete=not missing, missing=missing)

    # -- partition table ------------------------------------------------------------------
    def op_apply_gpt(self, params: dict, blob: bytes) -> dict:
        self._require_not_done()
        self._require_mode("A")
        self._require_backup()
        if self._gpt_applied:
            raise AgentError("state_error", "partition table already written")
        if self._estimate_only:
            raise AgentError("userdata_unknown",
                             "encrypted Android userdata requires erase_userdata=true before writing GPT")
        plan = self.plan
        assert isinstance(plan, InstallPlan)
        if self.fs_resizer is None:
            raise AgentError("resizer_unavailable", "no userdata filesystem resizer is available on this agent")
        current = self._table()
        if self._fingerprint(current) != self._plan_fingerprint:
            raise AgentError("state_error", "partition table changed since the plan was computed; re-plan")
        new_user_bytes = plan.userdata_new.size_bytes(self.board.sector_bytes)
        fs_type = self.userdata_fs or "ext4"
        self._note(f"apply_gpt: shrinking {fs_type} userdata filesystem to {new_user_bytes} B first")
        self.fs_resizer(new_user_bytes, fs_type)
        write_table(self.disk, plan.table_new)
        fresh = self._table()
        check = inspect_table(fresh, self.board)
        if not check.ok or check.layout != "dual":
            raise AgentError("gpt_verify_failed",
                             "partition table readback is not a valid dual-boot layout: " + "; ".join(check.problems))
        if (check.macos["first"], check.macos["last"]) != (plan.macos.first, plan.macos.last):
            raise AgentError("gpt_verify_failed", "macos partition readback differs from the plan")
        if fresh.disk_guid != current.disk_guid:
            raise AgentError("gpt_verify_failed", "disk GUID changed unexpectedly")
        self.table = fresh
        self.info = check
        self._gpt_applied = True
        self._note(f"apply_gpt: wrote GPT, macos #{check.macos['number']} LBA {check.macos['first']}..{check.macos['last']}")
        return dict(applied=True, macos=check.macos, userdata=check.userdata,
                    userdata_fs_shrunk_to=new_user_bytes)

    # -- macOS store ----------------------------------------------------------------------
    def op_store_begin(self, params: dict, blob: bytes) -> dict:
        self._require_not_done()
        self._require_mode("A", "B")
        self._require_backup()
        if self.mode == "A" and not self._gpt_applied:
            raise AgentError("state_error", "mode A: the partition table must be written before the store")
        if self._sealed:
            raise AgentError("state_error", "store already sealed")
        if self._writer is not None:
            raise AgentError("state_error", "store already open")
        assert self.geometry is not None and self.macos_first is not None
        writer = StoreWriter(self.disk, self.macos_first, self.geometry, sector=self.board.sector_bytes)
        digest = hashlib.sha256(blob).hexdigest()
        want = params.get("bitmap_sha256")
        if want is not None and str(want).lower() != digest:
            raise AgentError("bitmap_digest_mismatch", f"bitmap sha256 {digest} != declared {want}")
        try:
            bitmap_sha = writer.begin(blob)
        except StoreError as exc:
            raise AgentError("store_error", str(exc))
        self._writer = writer
        self._note(f"store_begin: bitmap {len(blob)} B sha256={bitmap_sha[:16]}…")
        return dict(bitmap_sha256=bitmap_sha, bitmap_bytes=len(blob), **self.geometry.to_dict())

    def op_store_pages(self, params: dict, blob: bytes) -> dict:
        self._require_not_done()
        if self._writer is None:
            raise AgentError("state_error", "store is not open")
        if self._sealed:
            raise AgentError("state_error", "store already sealed")
        try:
            start_page = int(params.get("start_page"))
        except (TypeError, ValueError):
            raise AgentError("bad_request", "start_page must be an integer")
        expected = params.get("sha256")
        try:
            record = self._writer.write_pages(start_page, blob,
                                               expected_sha256=str(expected).lower() if expected else None)
        except StoreError as exc:
            raise AgentError("store_error", str(exc))
        return dict(record)

    def op_store_seal(self, params: dict, blob: bytes) -> dict:
        self._require_not_done()
        if self._writer is None:
            raise AgentError("state_error", "store is not open")
        if self._sealed:
            raise AgentError("state_error", "store already sealed")
        assert self.geometry is not None and self.macos_first is not None
        try:
            result = self._writer.finish(expected_present=params.get("present"))
        except StoreError as exc:
            raise AgentError("store_error", str(exc))
        verify = verify_store(self.disk, self.macos_first, self.geometry.partition_bytes,
                              sector=self.board.sector_bytes)
        if not verify["valid"]:
            raise AgentError("store_verify_failed", "; ".join(verify["errors"]))
        self._sealed = True
        self._sealed_verify = verify
        self._note(f"store_seal: {result['present']} pages, header sha256={result['header_sha256'][:16]}…")
        return dict(sealed=True, present=result["present"], header_sha256=result["header_sha256"],
                    bitmap_sha256=result["bitmap_sha256"], pages=result["pages"], verify=verify)

    # -- boot_a ---------------------------------------------------------------------------
    def _validate_boot_image(self, image: bytes) -> dict:
        disk = self.boot_targets.get("boot_a")
        if disk is None:
            raise AgentError("boot_target_missing", "boot_a target is not attached")
        if len(image) != disk.size_bytes:
            raise AgentError("bad_image", f"boot_a image is {len(image)} B, partition expects {disk.size_bytes} B")
        if len(image) != boot_pack.PARTITION_BYTES:
            raise AgentError("bad_image", f"boot_a image must be exactly {boot_pack.PARTITION_BYTES} B (96.00 MiB)")
        avb = boot_pack.avb_verify(image)
        if not avb["ok"]:
            raise AgentError("avb_invalid", "; ".join(avb["problems"]))
        parsed = boot_pack.parse_boot_a(image)
        if not parsed.get("stage0"):
            raise AgentError("bad_image", "stage0 bento metadata block is missing")
        zhyb = parsed.get("zhyb")
        if not zhyb:
            raise AgentError("bad_image", "ZHYB bundle is missing: " + str(parsed.get("zhyb_error", "unknown")))
        problems = boot_pack.cmdline_problems(zhyb["cmdline"], debug_allowed=self.debug)
        if problems:
            raise AgentError("cmdline_invalid", "; ".join(problems))
        if self.system_uuid is not None and zhyb.get("system_uuid") != self.system_uuid:
            raise AgentError("system_uuid_mismatch",
                             f"ADT System UUID is {zhyb.get('system_uuid')}, expected {self.system_uuid}")
        return zhyb

    def op_boot_begin(self, params: dict, blob: bytes) -> dict:
        self._require_not_done()
        self._require_mode("A", "B", "C")
        disk = self.boot_targets.get("boot_a")
        if disk is None:
            raise AgentError("boot_target_missing", "boot_a target is not attached")
        try:
            size = int(params.get("size"))
        except (TypeError, ValueError):
            raise AgentError("bad_request", "size must be an integer")
        if size != disk.size_bytes or size != boot_pack.PARTITION_BYTES:
            raise AgentError("bad_image", f"declared image size {size} does not match boot_a ({disk.size_bytes} B)")
        self._boot_buf = bytearray()
        self._boot_size = size
        return dict(received=0, size=size)

    def op_boot_chunk(self, params: dict, blob: bytes) -> dict:
        self._require_not_done()
        if self._boot_buf is None:
            raise AgentError("state_error", "boot upload is not open (call boot_begin)")
        try:
            offset = int(params.get("offset"))
        except (TypeError, ValueError):
            raise AgentError("bad_request", "offset must be an integer")
        if offset != len(self._boot_buf):
            raise AgentError("bad_request", f"chunk offset {offset} != received {len(self._boot_buf)}")
        if len(self._boot_buf) + len(blob) > self._boot_size:
            raise AgentError("bad_request", "boot_a upload exceeds the declared size")
        self._boot_buf.extend(blob)
        return dict(received=len(self._boot_buf))

    def op_boot_finish(self, params: dict, blob: bytes) -> dict:
        self._require_not_done()
        if self._boot_buf is None:
            raise AgentError("state_error", "boot upload is not open (call boot_begin)")
        image = bytes(self._boot_buf)
        self._boot_buf = None
        if len(image) != self._boot_size:
            raise AgentError("bad_image", f"boot_a upload is {len(image)} B, declared {self._boot_size} B")
        self._require_backup()
        self._require_mode("A", "B", "C")
        if self.mode == "A" and not self._gpt_applied:
            raise AgentError("state_error", "mode A: partition table must be written before boot_a")
        if self.mode in ("A", "B") and not self._sealed:
            raise AgentError("state_error", f"mode {self.mode}: store must be sealed before boot_a")
        zhyb = self._validate_boot_image(image)
        disk = self.boot_targets["boot_a"]
        digest = hashlib.sha256(image).hexdigest()
        disk.write(0, image)
        disk.flush()
        back = disk.read(0, len(image))
        if hashlib.sha256(back).hexdigest() != digest:
            raise AgentError("boot_verify_failed", "boot_a readback differs from the uploaded image")
        self._boot_written = True
        self._boot_sha = digest
        self._note(f"boot_finish: boot_a written and read back, sha256={digest[:16]}…")
        return dict(verified=True, sha256=digest, cmdline_len=zhyb["cmdline_len"],
                    system_uuid=zhyb.get("system_uuid"), debug=any(
                        token.startswith("sm8750-usb-shell") for token in zhyb["cmdline"].split()))

    # -- finalize -------------------------------------------------------------------------
    def op_finalize(self, params: dict, blob: bytes) -> dict:
        if self._done:
            raise AgentError("state_error", "already finalized")
        if not self._boot_written:
            raise AgentError("state_error", "finalize needs boot_a to be written first")
        store_verify = None
        if self.mode in ("A", "B"):
            assert self.geometry is not None and self.macos_first is not None
            store_verify = verify_store(self.disk, self.macos_first, self.geometry.partition_bytes,
                                        sector=self.board.sector_bytes)
            if not store_verify["valid"]:
                raise AgentError("store_verify_failed", "; ".join(store_verify["errors"]))
        self._done = True
        self._note("finalize: done")
        return dict(done=True, mode=self.mode, boot_a_sha256=self._boot_sha,
                    store=store_verify,
                    backup={e["name"]: e["sha256"] for e in (self._entries or [])},
                    log=list(self.log))

    def _safe_scratch_path(self, rel: str) -> Path:
        if self._scratch_root is None:
            raise AgentError("state_error", "scratch area is not open (call scratch_prepare first)")
        p = PurePosixPath(str(rel))
        if p.is_absolute() or not p.parts or any(part in ("", ".", "..") for part in p.parts):
            raise AgentError("bad_request", f"invalid scratch path: {rel!r}")
        target = self._scratch_root.joinpath(*p.parts)
        return target

    def _scratch_layout(self) -> tuple[int, int, int]:
        """Return (store_first_page_byte, workspace_bytes, scratch_bytes) inside macos partition."""
        assert self.geometry is not None
        first_byte = self.geometry.first_page_block * self.geometry.page
        pbytes = self.geometry.partition_bytes
        reserve_scratch = 31 * (1 << 30)
        workspace_cap = 36 * (1 << 30)
        workspace = min(workspace_cap, pbytes - first_byte - reserve_scratch)
        workspace = (workspace // (4 * (1 << 20))) * (4 * (1 << 20))
        if workspace < 24 * (1 << 30) or pbytes - first_byte - workspace < 20 * (1 << 30):
            raise AgentError("store_error", f"macos partition ({pbytes} B) too small for in-place workspace+scratch")
        scratch_bytes = pbytes - first_byte - workspace
        return first_byte, workspace, scratch_bytes

    @staticmethod
    def _cleanup_stale_scratch(mount_dir: Path, disk_path: str, abs_off: int) -> None:
        """Unmount any leftover scratch mount and detach stale loops from an interrupted prior run."""
        if os.path.ismount(mount_dir):
            os.sync()
            res = subprocess.run(["umount", str(mount_dir)], capture_output=True, text=True)
            if res.returncode != 0 and os.path.ismount(mount_dir):
                raise AgentError("scratch_busy", f"cannot unmount leftover {mount_dir}: {res.stderr.strip()}")
        try:
            want_dev = str(Path(disk_path).resolve())
        except OSError:
            want_dev = disk_path
        sys_block = Path("/sys/block")
        if sys_block.is_dir():
            for lp_dir in sorted(sys_block.glob("loop*")):
                try:
                    bf = (lp_dir / "loop/backing_file").read_text(encoding="utf-8", errors="replace").strip()
                    off = int((lp_dir / "loop/offset").read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    continue
                if bf in (disk_path, want_dev) and off == abs_off:
                    subprocess.run(["losetup", "--detach", f"/dev/{lp_dir.name}"], check=False)

    def op_scratch_prepare(self, params: dict, blob: bytes) -> dict:
        self._require_not_done()
        self._require_mode("A", "B", "C")
        self._require_backup()
        if self.mode == "A" and not self._gpt_applied:
            raise AgentError("state_error", "mode A: partition table must be written before scratch")
        if self._sealed:
            raise AgentError("state_error", "store already sealed")
        assert self.geometry is not None and self.macos_first is not None
        build = str(params.get("build") or "26C91")
        if self._scratch_root is not None:
            return dict(self._scratch_meta, reused=True)
        if self.mode == "C":
            v_store = verify_store(self.disk, self.macos_first, self.geometry.partition_bytes,
                                   sector=self.board.sector_bytes, allow_runtime_writes=True)
            if not v_store["valid"]:
                raise AgentError("store_verify_failed",
                                 "existing macos SHNGDATA store is invalid (use Mode B to reinstall): "
                                 + "; ".join(v_store["errors"]))
            mount_dir = self.scratch_dir_override if self.scratch_dir_override is not None else Path("/run/foxshuo-scratch-c")
            mount_dir.mkdir(parents=True, exist_ok=True)
            state = "override" if self.scratch_dir_override is not None else "ram_tmpfs"
            self._scratch_root = mount_dir
            self._scratch_meta = dict(mount=str(mount_dir), state=state, preserve_data=True,
                                      first_byte=0, workspace_bytes=0, scratch_bytes=0, build=build)
            self._note(f"scratch_prepare: mode C {state} at {mount_dir} (macos partition untouched)")
            return dict(self._scratch_meta)
        # Clear store header block 0 before touching workspace/scratch so incomplete stores stay closed.
        part_base = self.macos_first * self.board.sector_bytes
        self.disk.write(part_base, bytes(self.geometry.page))
        self.disk.flush()
        first_byte, workspace, scratch_bytes = self._scratch_layout()
        if self.scratch_dir_override is not None:
            mount_dir = self.scratch_dir_override
            mount_dir.mkdir(parents=True, exist_ok=True)
            state = "override"
        else:
            mount_dir = Path("/run/foxshuo-scratch")
            mount_dir.mkdir(parents=True, exist_ok=True)
            abs_off = part_base + first_byte + workspace
            self._cleanup_stale_scratch(mount_dir, self.disk.path, abs_off)
            loop_dev = subprocess.check_output(
                ["losetup", "--find", "--show", "--offset", str(abs_off), "--sizelimit", str(scratch_bytes),
                 self.disk.path], text=True).strip()
            self._scratch_loop = loop_dev
            try:
                key = {"macos": build, "offset": abs_off, "bytes": scratch_bytes}
                marker = mount_dir / "scratch.json"
                state = "new"
                fsck = subprocess.run(["e2fsck", "-p", loop_dev], capture_output=True)
                if fsck.returncode in (0, 1) and subprocess.run(
                        ["mount", "-t", "ext4", loop_dev, str(mount_dir)], capture_output=True).returncode == 0:
                    try:
                        if json.loads(marker.read_text(encoding="utf-8")) == key:
                            state = "reused"
                    except (OSError, ValueError):
                        pass
                    if state != "reused":
                        subprocess.run(["umount", str(mount_dir)], check=True)
                if state == "new":
                    subprocess.run(["mkfs.ext4", "-q", "-F", "-O", "^has_journal", "-E",
                                    "nodiscard,lazy_itable_init=1", "-m", "0", loop_dev], check=True)
                    subprocess.run(["mount", "-t", "ext4", loop_dev, str(mount_dir)], check=True)
                    marker.write_text(json.dumps(key) + "\n", encoding="utf-8")
            except BaseException:
                try:
                    self._detach_scratch()
                except Exception:
                    pass
                raise
        self._scratch_root = mount_dir
        self._scratch_meta = dict(mount=str(mount_dir), state=state, first_byte=first_byte,
                                  workspace_bytes=workspace, scratch_bytes=scratch_bytes, build=build)
        self._note(f"scratch_prepare: {state} ({scratch_bytes >> 30} GiB) at {mount_dir}")
        return dict(self._scratch_meta)

    def op_scratch_open(self, params: dict, blob: bytes) -> dict:
        name = str(params.get("name") or "")
        want_size = int(params.get("size", -1))
        want_sha = str(params.get("sha256") or "").lower()
        if want_size < 0 or len(want_sha) != 64:
            raise AgentError("bad_request", "size (>=0) and 64-hex sha256 are required")
        target = self._safe_scratch_path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file():
            if target.stat().st_size == want_size:
                h = hashlib.sha256()
                with open(target, "rb") as fh:
                    while blk := fh.read(1 << 20):
                        h.update(blk)
                if h.hexdigest() == want_sha:
                    return dict(already_present=True, received=want_size)
            # Remove corrupt/mismatched archive so decrypted cache lookup and fresh upload work cleanly.
            target.unlink(missing_ok=True)
        # If an already-decrypted Apple DMG matches pins/apple.lock.toml byte-for-byte
        # (left on scratch from an earlier run after unlink_encrypted=True), skip re-uploading .aea.
        if not target.is_file() and name.startswith("apple/") and self._scratch_meta:
            build = str(self._scratch_meta.get("build") or "26C91")
            try:
                from . import apple_fetch
                _, members = apple_fetch.load_apple_members(build)
            except Exception:
                members = []
            rel_apple = name[len("apple/"):]
            for m in members:
                if (m.get("file") == rel_apple and "plain" in m
                        and int(m.get("bytes", -1)) == want_size
                        and str(m.get("sha256") or "").lower() == want_sha):
                    plain_target = self._safe_scratch_path("apple/" + m["plain"])
                    want_plain = int(m["plain_bytes"])
                    want_plain_sha = str(m["plain_sha256"]).lower()
                    if plain_target.is_file():
                        if plain_target.stat().st_size == want_plain:
                            ph = hashlib.sha256()
                            with open(plain_target, "rb") as fh:
                                while blk := fh.read(1 << 20):
                                    ph.update(blk)
                            if ph.hexdigest() == want_plain_sha:
                                target.with_name(target.name + ".part").unlink(missing_ok=True)
                                return dict(already_present=True, received=want_size)
                        # Remove corrupt/truncated leftover decrypted file so disk space isn't wasted.
                        plain_target.unlink(missing_ok=True)
        part = target.with_name(target.name + ".part")
        received = part.stat().st_size if part.is_file() else 0
        if received > want_size:
            part.unlink(missing_ok=True)
            received = 0
        self._scratch_files[name] = dict(part=part, target=target, size=want_size, sha256=want_sha, received=received)
        return dict(already_present=False, received=received)

    def op_scratch_chunk(self, params: dict, blob: bytes) -> dict:
        name = str(params.get("name") or "")
        entry = self._scratch_files.get(name)
        if entry is None:
            raise AgentError("state_error", f"scratch file not open: {name!r}")
        offset = int(params.get("offset", -1))
        if offset != entry["received"]:
            raise AgentError("bad_request", f"chunk offset {offset} != received {entry['received']}")
        if offset + len(blob) > entry["size"]:
            raise AgentError("bad_request", "scratch chunk exceeds declared size")
        with open(entry["part"], "r+b" if entry["part"].exists() else "wb") as fh:
            fh.seek(offset)
            fh.write(blob)
            fh.flush()
        entry["received"] += len(blob)
        return dict(received=entry["received"])

    def op_scratch_finish(self, params: dict, blob: bytes) -> dict:
        name = str(params.get("name") or "")
        entry = self._scratch_files.pop(name, None)
        if entry is None:
            raise AgentError("state_error", f"scratch file not open: {name!r}")
        part = entry["part"]
        if not part.is_file() or part.stat().st_size != entry["size"]:
            raise AgentError("bad_request", f"scratch size mismatch for {name}")
        h = hashlib.sha256()
        with open(part, "rb") as fh:
            while blk := fh.read(1 << 20):
                h.update(blk)
        got = h.hexdigest()
        if got != entry["sha256"]:
            part.unlink(missing_ok=True)
            raise AgentError("scratch_digest_mismatch", f"{name}: got {got}, expected {entry['sha256']}")
        os.replace(part, entry["target"])
        return dict(ok=True, name=name, size=entry["size"], sha256=got)

    def op_extract_firmware(self, params: dict, blob: bytes) -> dict:
        from pathlib import Path
        from .firmware_extract import FirmwareExtractError, extract_firmware
        modem = params.get("modem_image") or self.modem_image
        explicit_vendor = params.get("vendor_image")
        vendor = explicit_vendor or self.vendor_image
        vendor_extents = params.get("vendor_extents")
        if vendor_extents is None and not vendor and self.super_node and self.vendor_extents:
            vendor = self.super_node
            vendor_extents = self.vendor_extents
        if not modem or not vendor:
            raise AgentError("firmware_source_missing",
                             f"modem_image={modem!r}, vendor_image={vendor!r}, super_node={self.super_node!r}: "
                             "both modem and vendor sources are required to extract TB378FC firmware")
        out_dir = Path(params.get("out_dir") or (Path(self.work_root) / "firmware"))
        allow_unlisted = bool(params.get("allow_unlisted", False))
        kw = dict(allow_unlisted=allow_unlisted, verify=True)
        if vendor_extents is not None:
            kw["vendor_extents"] = vendor_extents
        if self.persist_node:
            kw["persist_image"] = self.persist_node
        try:
            summary = extract_firmware(modem, vendor, out_dir, **kw)
        except FirmwareExtractError as exc:
            raise AgentError("firmware_extract_failed", str(exc))
        except FileNotFoundError as exc:
            raise AgentError("firmware_source_missing", str(exc))
        if isinstance(summary, dict) and out_dir.is_dir():
            (out_dir / "FIRMWARE.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        self._note(f"extract_firmware: {len(summary.get('files', []))} files -> {out_dir}")
        return summary

    def _detach_scratch(self) -> None:
        if self._scratch_root is not None and self.scratch_dir_override is None:
            os.sync()
            if os.path.ismount(self._scratch_root):
                res = subprocess.run(["umount", str(self._scratch_root)], capture_output=True, text=True)
                if res.returncode != 0 and os.path.ismount(self._scratch_root):
                    time.sleep(0.2)
                    res2 = subprocess.run(["umount", str(self._scratch_root)], capture_output=True, text=True)
                    if res2.returncode != 0 and os.path.ismount(self._scratch_root):
                        raise AgentError("scratch_busy",
                                         f"failed to unmount {self._scratch_root}: {res2.stderr.strip()}")
            elif self._scratch_meta and self._scratch_meta.get("preserve_data"):
                shutil.rmtree(self._scratch_root, ignore_errors=True)
        if self._scratch_loop is not None:
            lp = self._scratch_loop
            self._scratch_loop = None
            res = subprocess.run(["losetup", "--detach", lp], capture_output=True, text=True)
            if res.returncode != 0:
                raise AgentError("scratch_busy", f"failed to detach loop {lp}: {res.stderr.strip()}")
        self._scratch_root = None

    def op_assemble_install(self, params: dict, blob: bytes) -> dict:
        self._require_not_done()
        self._require_mode("A", "B", "C")
        self._require_backup()
        if self.mode == "A" and not self._gpt_applied:
            raise AgentError("state_error", "mode A: partition table must be written before assemble_install")
        if self._sealed:
            raise AgentError("state_error", "store already sealed")
        if self._scratch_root is None or self._scratch_meta is None:
            raise AgentError("state_error", "scratch area is not open (call scratch_prepare first)")
        boot_disk = self.boot_targets.get("boot_a")
        if boot_disk is None:
            raise AgentError("boot_target_missing", "boot_a target is not attached")
        assert self.geometry is not None and self.macos_first is not None

        from . import tablet_assemble
        emit = self.progress_cb or (lambda *_a, **_k: None)
        fw_dir = Path(self.work_root) / "firmware"
        if bool(params.get("force_firmware")) or not (fw_dir / "FIRMWARE.json").is_file():
            emit("extract_firmware", 0.0, "正在从平板提取原厂硬件固件并校验白名单")
            self.op_extract_firmware(
                {"out_dir": str(fw_dir), "allow_unlisted": bool(params.get("allow_unlisted_firmware", False))},
                b"",
            )
            emit("extract_firmware", 1.0, "原厂硬件固件提取通过")

        read_len = min(boot_disk.size_bytes, boot_pack.PARTITION_BYTES)
        stock_boot_a = boot_disk.read(0, read_len)
        workspace_bytes = int(self._scratch_meta["workspace_bytes"])
        build = str(params.get("build") or "26C91")
        req_uuid = params.get("system_uuid") or self.system_uuid
        debug = bool(params.get("debug", self.debug))
        account = params.get("account")
        flash_boot = bool(params.get("flash_boot", True))
        boot_out_dir = Path(params.get("boot_out_dir") or (Path(self.work_root) / "boot"))
        preserve_data = (self.mode == "C")
        if preserve_data:
            assemble_fn = self.preserve_assembler or tablet_assemble.assemble_boot_preserve_data
        else:
            assemble_fn = self.assembler or tablet_assemble.assemble_on_tablet

        try:
            import inspect
            extra_kw = {"allow_unlisted_firmware": True} if bool(params.get("allow_unlisted_firmware", False)) else {}
            if not preserve_data:
                extra_kw["workspace_bytes"] = workspace_bytes
            try:
                sig = inspect.signature(assemble_fn)
                if "progress" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    extra_kw["progress"] = emit
            except (TypeError, ValueError):
                pass
            res = assemble_fn(
                disk=self.disk,
                macos_first_sector=self.macos_first,
                macos_partition_bytes=self.geometry.partition_bytes,
                scratch_dir=self._scratch_root,
                firmware_dir=fw_dir,
                stock_boot_a=stock_boot_a,
                sector=self.board.sector_bytes,
                build=build,
                system_uuid=req_uuid,
                debug=debug,
                account=account,
                detach_scratch=self._detach_scratch,
                boot_out_dir=boot_out_dir,
                **extra_kw,
            )
        except (tablet_assemble.AssembleError, SystemExit) as exc:
            raise AgentError("assemble_failed", str(exc))

        self.system_uuid = res.get("system_uuid") or self.system_uuid
        self._sealed = True
        self._sealed_verify = res.get("store_verify")
        boot_path = Path(res["boot_a_path"])
        self._pending_boot_path = boot_path
        boot_sha = str(res["boot_a_sha256"])
        boot_bytes = int(res.get("boot_a_bytes") or boot_path.stat().st_size)
        boot_written = False

        if flash_boot:
            image = boot_path.read_bytes()
            if len(image) != boot_disk.size_bytes or len(image) != boot_pack.PARTITION_BYTES:
                raise AgentError("bad_image", f"assembled boot_a size {len(image)} != {boot_disk.size_bytes}")
            self._validate_boot_image(image)
            boot_disk.write(0, image)
            boot_disk.flush()
            back = boot_disk.read(0, len(image))
            if hashlib.sha256(back).hexdigest() != boot_sha:
                raise AgentError("boot_verify_failed", "boot_a readback differs from assembled image")
            self._boot_written = True
            self._boot_sha = boot_sha
            boot_written = True
            self._note(f"assemble_install: store sealed + boot_a written, sha256={boot_sha[:16]}…")
        else:
            self._note(f"assemble_install: store sealed, boot_a staged for pull ({boot_sha[:16]}…)")

        return dict(
            assembled=True,
            mode=self.mode,
            system_uuid=self.system_uuid,
            boot_a_sha256=boot_sha,
            boot_a_bytes=boot_bytes,
            boot_written=boot_written,
            store=res.get("store"),
            foxshuo_slim=res.get("foxshuo_slim"),
        )

    def op_boot_pull(self, params: dict, blob: bytes) -> bytes:
        if self._pending_boot_path is None or not self._pending_boot_path.is_file():
            raise AgentError("state_error", "no assembled boot_a image available to pull")
        total = self._pending_boot_path.stat().st_size
        offset = int(params.get("offset", 0))
        length = int(params.get("length", 0))
        if offset < 0 or length < 0 or offset + length > total or length > HASH_CHUNK * 4:
            raise AgentError("bad_request", f"boot_pull range ({offset}, {length}) out of bounds (size={total})")
        with open(self._pending_boot_path, "rb") as fh:
            fh.seek(offset)
            return fh.read(length)

    def op_status(self, params: dict, blob: bytes) -> dict:
        return dict(state=self.state_name(), mode=self.mode, gpt_applied=self._gpt_applied,
                    store_open=self._writer is not None, sealed=self._sealed,
                    boot_written=self._boot_written, done=self._done,
                    backup_complete=self._backup_complete(), acked=sorted(self._acked),
                    log=list(self.log))

    def op_reboot(self, params: dict, blob: bytes) -> dict:
        target = str(params.get("target") or "normal").strip().lower()
        if target not in ("normal", "bootloader"):
            raise AgentError("bad_request", f"unsupported reboot target: {target!r}")
        if self._writer is not None:
            raise AgentError("busy", "refusing to reboot while macOS store write is in progress")
        self._note(f"reboot requested: target={target}")

        def _do_reboot() -> None:
            if self.rebooter is not None:
                self.rebooter(target)
                return
            subprocess.run(["sync"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            cmd = ["reboot", "-f", "bootloader"] if target == "bootloader" else ["reboot", "-f"]
            proc = subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if proc.returncode != 0:
                subprocess.run(["reboot"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        timer = __import__("threading").Timer(0.25, _do_reboot)
        timer.daemon = True
        timer.start()
        return dict(rebooting=True, target=target)
