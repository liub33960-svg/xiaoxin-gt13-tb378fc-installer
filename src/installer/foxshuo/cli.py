# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Command-line entry: `PYTHONPATH=src/installer python3 -m foxshuo <command>` (pure stdlib)."""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import shutil
import signal
import sys

from . import __version__
from .board import load_board
from .device_check import inspect_table, summarize
from .disk import open_disk
from .firmware import check_sensor_pack, load_manifest, summarize as fw_summarize, verify_dir
from .fsprobe import probe_partition
from .gpt import GPTError, read_table, write_table
from .plan import PlanError, plan_install, plan_upgrade
from .store import StoreError, StoreGeometry, verify_store


def _board(args):
    return load_board(args.board)


def _read_table(args):
    board = _board(args)
    with open_disk(args.disk, writable=False) as disk:
        return board, disk, read_table(disk, sector=board.sector_bytes)


def cmd_inspect(args):
    board, disk, table = _read_table(args)
    info = inspect_table(table, board)
    if args.json:
        print(json.dumps(dict(ok=info.ok, layout=info.layout, disk_sectors=info.disk_sectors,
                              sector=info.sector, userdata=info.userdata, macos=info.macos,
                              problems=info.problems, notes=info.notes,
                              gpt_source=table.source, gpt_problems=table.problems), indent=2, ensure_ascii=False))
    else:
        print(summarize(info))
        if args.table:
            for number, entry in table.numbered():
                print(f"  {number:2}  {entry.first:10}..{entry.last:<10} {entry.name}  [{entry.type_guid}]")
    return 0 if info.ok else 2


def cmd_plan_install(args):
    board, disk, table = _read_table(args)
    used = args.userdata_used_bytes
    fs = args.userdata_fs
    if args.probe_userdata:
        info = inspect_table(table, board)
        if not info.userdata:
            print("cannot probe userdata: layout not recognised", file=sys.stderr)
            return 2
        probe = probe_partition(disk, info.userdata["first"], board.sector_bytes)
        print(f"userdata fs probe: {probe['fs']} used={probe['used_bytes']} total={probe['total_bytes']} ({probe['detail']})")
        if probe["fs"] == "unknown":
            print("unrecognised userdata filesystem; refusing", file=sys.stderr)
            return 2
        fs = probe["fs"]
        if probe["used_bytes"] is not None:
            used = probe["used_bytes"]
    plan = plan_install(table, board, macos_gib=args.macos_gib, userdata_used_bytes=used, userdata_fs=fs,
                        min_keep_gib=args.min_keep_gib, margin_bytes=args.margin_bytes,
                        strict_usage=args.strict, device_path=args.disk)
    print(plan.summary(board))
    if args.apply:
        if args.dry_run:
            print("--apply and --dry-run are mutually exclusive", file=sys.stderr)
            return 2
        if not args.yes:
            print("refusing to write the partition table without --yes", file=sys.stderr)
            return 2
        with open_disk(args.disk, writable=True) as wdisk:
            write_table(wdisk, plan.table_new)
            fresh = read_table(wdisk, sector=board.sector_bytes)
            check = inspect_table(fresh, board)
            if not check.ok or check.layout != "dual":
                print("post-write verification FAILED: " + "; ".join(check.problems), file=sys.stderr)
                return 3
            print("partition table written and re-read: layout=" + check.layout)
    elif not args.dry_run:
        print("(dry-run: nothing written; pass --apply --yes to write the new GPT)")
    return 0


def cmd_plan_upgrade(args):
    board, disk, table = _read_table(args)
    plan = plan_upgrade(table, board)
    if args.json:
        print(json.dumps(dict(macos=dict(number=plan.macos_number, first=plan.macos_entry.first,
                                         last=plan.macos_entry.last,
                                         size_bytes=plan.macos_entry.size_bytes(board.sector_bytes)),
                              geometry=plan.geometry.to_dict(), warnings=plan.warnings), indent=2))
    else:
        print(plan.summary(board))
    return 0


def cmd_verify_firmware(args):
    res = verify_dir(args.dir, allow_unlisted=args.allow_unlisted)
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(fw_summarize(res))
    if args.sensor_pack:
        sp = check_sensor_pack(args.sensor_pack)
        print(("sensor pack OK: " if sp["ok"] else "sensor pack FAIL: ") + sp["detail"])
        if not sp["ok"]:
            return 2
    return 0 if res["ok"] else 2


def cmd_store_geometry(args):
    geo = StoreGeometry(args.partition_bytes)
    print(json.dumps(geo.to_dict(), indent=2))


def cmd_verify_store(args):
    board = _board(args)
    with open_disk(args.disk, writable=False) as disk:
        res = verify_store(disk, args.first_sector, args.partition_bytes, sector=board.sector_bytes)
    print(json.dumps(res, indent=2))
    return 0 if res["valid"] else 2


def cmd_manifest(args):
    m = load_manifest()
    print(json.dumps(m, indent=2))
    return 0


def cmd_boot_cmdline(args):
    from .boot_pack import BootPackError, build_cmdline, cmdline_problems
    if args.check is not None:
        problems = cmdline_problems(args.check, debug_allowed=args.allow_debug)
        print(json.dumps(dict(ok=not problems, length=len(args.check.encode("utf-8",
                                                                             "replace")),
                              problems=problems), indent=2))
        return 0 if not problems else 2
    try:
        line = build_cmdline(debug=args.debug)
    except BootPackError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(dict(cmdline=line, length=len(line), debug=args.debug,
                              problems=cmdline_problems(line, debug_allowed=args.debug)), indent=2))
    else:
        print(line)
        print(f"# length={len(line)} bytes (< 1024), usb-shell={'yes' if 'sm8750-usb-shell' in line else 'no'}",
              file=sys.stderr)
    return 0


def cmd_boot_info(args):
    from .boot_pack import parse_boot_a
    from pathlib import Path
    image = Path(args.image).read_bytes()
    info = parse_boot_a(image)
    print(json.dumps(info, indent=2, ensure_ascii=False, default=str))
    z = info.get("zhyb") or {}
    bad = bool(z.get("cmdline_problems"))
    return 0 if info.get("avb") and info.get("stage0") and z and not bad else 2


def cmd_boot_verify(args):
    from .boot_pack import avb_verify
    from pathlib import Path
    image = Path(args.image).read_bytes()
    key = Path(args.key).read_text(encoding="utf-8") if args.key else None
    res = avb_verify(image, key)
    print(json.dumps(dict(ok=res["ok"], problems=res["problems"]), indent=2, ensure_ascii=False))
    return 0 if res["ok"] else 2


def cmd_boot_build(args):
    from pathlib import Path
    from .boot_pack import build_boot_a
    if not args.yes:
        print("refusing to write the boot_a image without --yes", file=sys.stderr)
        return 2
    payload = Path(args.payload).read_bytes()
    salt = bytes.fromhex(args.salt_hex) if args.salt_hex else b"\x00" * 32
    image = build_boot_a(
        Path(args.stock).read_bytes(), stage0_blob=Path(args.stage0).read_bytes(),
        frame_macos=Path(args.frames, "menu_macos.rgb565").read_bytes(),
        frame_android=Path(args.frames, "menu_android.rgb565").read_bytes(),
        payload=payload, key_pem=Path(args.key).read_text(), cmdline=args.cmdline,
        debug=args.debug, system_uuid=args.system_uuid, salt=salt, partition_bytes=args.partition_bytes)
    Path(args.out).write_bytes(image)
    print(f"wrote {args.out}: {len(image)} bytes ({len(image) / 1048576:.2f} MiB), sha256={hashlib.sha256(image).hexdigest()}")
    return 0


def cmd_assemble_boot(args):
    from pathlib import Path
    from .boot_parts import PartsError, assemble_boot_a, load_parts, verify_boot_a
    parts = load_parts(args.parts)
    key_pem = Path(args.key).read_text(encoding="utf-8") if args.key else (parts.get("boot/avb_testkey_rsa4096.pem"))
    try:
        image = assemble_boot_a(parts, Path(args.stock).read_bytes(), debug=args.debug,
                                system_uuid=args.system_uuid, key_pem=key_pem,
                                salt=bytes.fromhex(args.salt_hex) if args.salt_hex else None)
    except PartsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    check = verify_boot_a(image, key_pem=key_pem, debug=args.debug, system_uuid=args.system_uuid)
    summary = dict(ok=check["ok"], problems=check["problems"], size=len(image),
                   sha256=hashlib.sha256(image).hexdigest(),
                   system_uuid=(check.get("zhyb") or {}).get("system_uuid"),
                   cmdline_len=(check.get("zhyb") or {}).get("cmdline_len"),
                   debug=args.debug)
    if not check["ok"]:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 2
    if args.out:
        if not args.yes:
            print("refusing to write the boot_a image without --yes", file=sys.stderr)
            return 2
        Path(args.out).write_bytes(image)
        print(f"wrote {args.out}: {len(image)} bytes ({len(image) / 1048576:.2f} MiB), sha256={summary['sha256']}")
    else:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def cmd_agent_serve(args):
    from .agent import TabletAgent
    from .disk import open_disk
    from .transport import raw_tty
    from .wire import Channel
    board = _board(args)
    disk = open_disk(args.disk, writable=True)
    boot_a = open_disk(args.boot_a, writable=True) if args.boot_a else None
    # boot_b is a fallback slot: open it READ-ONLY so the OS itself makes any write impossible
    boot_b = open_disk(args.boot_b, writable=False) if args.boot_b else None
    device = {}
    if args.serial:
        device["serial"] = args.serial
    if args.product:
        device["product"] = args.product
    from . import fsresize
    fs_resizer = None if args.no_fs_resizer else fsresize.make_resizer(
        args.userdata_node, extra_nodes=(args.disk, board.disk), metadata_node=args.metadata_node)
    vendor_extents = None
    if args.vendor_extents:
        vendor_extents = []
        for item in args.vendor_extents.split(","):
            item = item.strip()
            if not item:
                continue
            off_s, sz_s = item.split(":", 1)
            vendor_extents.append((int(off_s), int(sz_s)))
    probe_problems = [p.strip() for p in (args.probe_problems or "").split(";") if p.strip()]
    agent = TabletAgent(disk, board, boot_a=boot_a, boot_b=boot_b, fs_resizer=fs_resizer, device=device,
                        userdata_node=args.userdata_node, modem_image=args.modem_image,
                        vendor_image=args.vendor_image, super_node=args.super_node,
                        vendor_extents=vendor_extents, metadata_node=args.metadata_node,
                        persist_node=args.persist_node, probe_problems=probe_problems)
    try:
        # Isolate the FSW1 binary channel onto duplicated descriptors and point fd 0/1 at /dev/null
        # and stderr so upstream print() calls or child processes never read from or write to ttyGS0.
        sys.stdout.flush()
        wire_in_fd = os.dup(0)
        wire_out_fd = os.dup(1)
        saved_stdin_fd = os.dup(0)
        saved_stdout_fd = os.dup(1)
        saved_sys_stdout = sys.stdout
        stderr_fd = 2
        devnull_fd = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull_fd, 0)
        os.close(devnull_fd)
        os.dup2(stderr_fd, 1)
        sys.stdout = sys.stderr
        try:
            with os.fdopen(wire_in_fd, "rb", buffering=0) as wire_rx, \
                 os.fdopen(wire_out_fd, "wb", buffering=0) as wire_tx:
                with raw_tty(wire_in_fd, wire_out_fd):
                    channel = Channel(wire_rx, wire_tx, name="stdio")
                    agent.progress_cb = channel.send_progress
                    channel.serve(agent.handle)
        finally:
            try:
                sys.stdout.flush()
            except Exception:
                pass
            os.dup2(saved_stdin_fd, 0)
            os.dup2(saved_stdout_fd, 1)
            os.close(saved_stdin_fd)
            os.close(saved_stdout_fd)
            sys.stdout = saved_sys_stdout
    finally:
        for obj in (disk, boot_a, boot_b):
            if obj is not None:
                obj.close()
    return 0


def _empty_store_factory(board):
    def factory(plan):
        geo = plan["geometry"]
        bitmap = bytes(int(geo["bitmap_blocks"]) * int(geo["page"]))
        return bitmap, []
    return factory


def cmd_sim(args):
    """End-to-end simulation: HostSession <-> wire <-> TabletAgent over an in-process socketpair."""
    import socket
    import threading
    from .agent import TabletAgent
    from .boot_parts import assemble_boot_a, load_parts
    from .disk import open_disk
    from .session import HostSession, SessionError
    from .wire import Channel, RemoteError, WireError
    board = _board(args)
    disk = open_disk(args.disk, writable=True)
    boot_a = open_disk(args.boot_a, writable=True)
    boot_b = open_disk(args.boot_b, writable=False) if args.boot_b else None  # read-only fallback slot
    resized = []

    def resizer(new_bytes, _fs_type=None):
        resized.append(new_bytes)

    agent = TabletAgent(disk, board, boot_a=boot_a, boot_b=boot_b, fs_resizer=resizer,
                        device={"product": "TB378FC"})
    left, right = socket.socketpair()
    server_chan = Channel(right.makefile("rb"), right.makefile("wb"), name="agent")
    client_chan = Channel(left.makefile("rb"), left.makefile("wb"), name="host")
    thread = threading.Thread(target=server_chan.serve, args=(agent.handle,), daemon=True)
    thread.start()
    rc = 0
    try:
        session = HostSession(client_chan, workdir=args.work, chunk=args.chunk)
        boot_image = None
        if args.boot_image:
            from pathlib import Path
            boot_image = Path(args.boot_image).read_bytes()
        elif args.parts:
            from pathlib import Path
            parts = load_parts(args.parts)
            key_pem = parts.get("boot/avb_testkey_rsa4096.pem")
            boot_image = assemble_boot_a(parts, boot_a.read(0, boot_a.size_bytes), debug=args.debug,
                                         system_uuid=args.system_uuid, key_pem=key_pem)
        store = None
        if args.mode.upper() in ("A", "B") and not args.no_store:
            store = _empty_store_factory(board)
        sim_kwargs = dict(store=store, boot_image=boot_image, macos_gib=args.macos_gib,
                          debug=args.debug, system_uuid=args.system_uuid, dry_run=args.dry_run,
                          userdata_used_bytes=args.userdata_used_bytes,
                          userdata_fs=args.userdata_fs, erase_userdata=args.erase_userdata,
                          allow_unlisted_firmware=args.allow_unlisted_firmware,
                          flash_boot=not args.no_flash_boot)
        result = session.run(args.mode, **_session_run_kwargs(session.run, sim_kwargs))
        if result.get("pending_boot") and args.confirm_flash:
            print("【免刷验证】boot_a 尚未写入；模拟 fastboot boot 验证通过、用户确认后继续固化 ...",
                  file=sys.stderr)
            second = session.flash_boot(boot_image)
            result.update(boot=second["boot"], final=second["final"], pending_boot=False)
        final = result.get("final")
        summary = dict(dry_run=result["dry_run"], mode=result["mode"],
                       plan=result["plan"], backup=result.get("backup"),
                       gpt=result.get("gpt"), store=(result.get("store") or {}).get("seal"),
                       boot=result.get("boot"), pending_boot=bool(result.get("pending_boot")),
                       final=({k: final[k] for k in ("done", "mode", "boot_a_sha256", "store")}
                              if final is not None else None),
                       resizer_calls=resized)
        if args.json:
            print(json.dumps(summary, indent=2, ensure_ascii=False, default=str))
        else:
            print(f"SIMULATION OK: mode {result['mode']} dry_run={result['dry_run']}")
            print(f"  plan: macos={result['plan']['macos']} geometry pages={result['plan']['geometry']['pages']}")
            if result.get("backup"):
                print("  backup: " + ", ".join(f"{n}={v['size']}B" for n, v in result["backup"]["items"].items()))
            if result.get("gpt"):
                print(f"  gpt: applied, macos #{result['gpt']['macos']['number']}")
            if result.get("store"):
                print(f"  store: sealed, present={result['store']['seal']['present']} pages")
            if result.get("boot"):
                print(f"  boot: boot_a sha256={result['boot']['sha256'][:16]}… cmdline_len={result['boot']['cmdline_len']}")
            if result.get("pending_boot"):
                print("  PENDING: boot_a 尚未写入（先免刷 fastboot boot 验证，确认后再固化）")
            else:
                print("  boot_a: 已写入并回读校验")
        if resized:
            print(f"  userdata fs resize calls: {resized}", file=sys.stderr)
    except (SessionError, RemoteError, WireError) as exc:
        print(f"SIMULATION FAILED: {getattr(exc, 'code', type(exc).__name__)}: {exc}", file=sys.stderr)
        rc = 1
    finally:
        try:
            client_chan.close()
        finally:
            thread.join(timeout=5)
            for obj in (disk, boot_a, boot_b):
                if obj is not None:
                    obj.close()
    return rc


def _session_run_kwargs(run_callable, kwargs: dict) -> dict:
    """Pass agreed session.run kwargs through when supported (older HostSession.run only knows
    macos_gib; newer builds also accept apple_mirror / prebuilt_dir; test doubles with **kwargs
    receive all of them)."""
    try:
        params = inspect.signature(run_callable).parameters
    except (TypeError, ValueError):
        return dict(kwargs)
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return dict(kwargs)
    return {key: value for key, value in kwargs.items() if key in params}


def cmd_host_run(args):
    """Host side over a real USB serial link: connect to the tablet agent (installer.img) and run a mode."""
    from pathlib import Path
    from .boot_parts import assemble_boot_a, load_parts, verify_boot_a
    from .session import HostSession, SessionError
    from .transport import SerialError, open_channel, preflight_for_port
    from .wire import ConnectionClosed, RemoteError, WireError
    problems = preflight_for_port(args.port)
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 4
    mode = str(args.mode).upper()
    if mode not in ("A", "B", "C"):
        print("error: --mode must be A, B or C", file=sys.stderr)
        return 2
    boot_image = None
    if args.boot_image:
        boot_image = Path(args.boot_image).read_bytes()
    elif args.parts:
        if not args.stock:
            print("error: --parts needs --stock <stock boot_a image>", file=sys.stderr)
            return 2
        boot_image = assemble_boot_a(load_parts(args.parts), Path(args.stock).read_bytes(),
                                     debug=args.debug, system_uuid=args.system_uuid)
    if boot_image is None and args.flash_only and args.work_dir:
        cand = Path(args.work_dir) / "boot_a-pending.img"
        if cand.is_file():
            boot_image = cand.read_bytes()
    if boot_image is None and args.flash_only:
        print("error: --flash-only needs --boot-image FILE (or boot_a-pending.img in --work-dir)",
              file=sys.stderr)
        return 2
    if boot_image is None and mode == "C" and not args.dry_run:
        print("error: mode C needs --boot-image FILE or --parts DIR --stock FILE "
              "(modes A/B synthesise boot_a on the tablet)", file=sys.stderr)
        return 2
    try:
        channel = open_channel(args.port, timeout=args.timeout, wait=args.wait)
    except SerialError as exc:
        print(f"error: {exc}\n提示：若平板仍在 installer.img 界面但未枚举出串口，请重插线并加 --wait 60 / --port 重试。",
              file=sys.stderr)
        return 4
    rc = 0
    try:
        session = HostSession(channel, workdir=args.work_dir, chunk=args.chunk)
        if args.flash_only:
            status = session.call("status")
            state = status.get("state")
            check = verify_boot_a(boot_image, debug=args.debug, system_uuid=args.system_uuid)
            if not check["ok"]:
                print("error: boot_a image rejected: " + "; ".join(check["problems"]), file=sys.stderr)
                return 3
            if state in ("new", "inspected", "planned"):
                # Across a tablet reboot (after `fastboot boot` test), re-validate store & backup via mode C.
                flash_kw = dict(boot_image=boot_image, debug=args.debug,
                                system_uuid=args.system_uuid, flash_boot=True,
                                allow_existing_backup=True,
                                allow_unlisted_firmware=bool(args.allow_unlisted_firmware))
                res = session.run("C", **_session_run_kwargs(session.run, flash_kw))
                result = dict(mode="C", phase="flash", boot=res.get("boot"), final=res.get("final"))
            else:
                out = session.flash_boot(boot_image)
                result = dict(mode=status.get("mode"), phase="flash", boot=out["boot"], final=out["final"])
        else:
            run_kwargs = dict(boot_image=boot_image, macos_gib=args.macos_gib, debug=args.debug,
                              system_uuid=args.system_uuid, dry_run=args.dry_run,
                              userdata_used_bytes=args.userdata_used_bytes,
                              userdata_fs=args.userdata_fs, erase_userdata=args.erase_userdata,
                              flash_boot=not args.no_flash_boot,
                              apple_mirror=args.apple_mirror or "",
                              prebuilt_dir=args.prebuilt_dir or "",
                              allow_unlisted_firmware=bool(args.allow_unlisted_firmware))
            result = session.run(mode, **_session_run_kwargs(session.run, run_kwargs))
            result["phase"] = "dry-run" if args.dry_run else "prepare"
            if result.get("pending_boot") and args.save_boot:
                pulled = result.get("boot_a_pending_path")
                if pulled and Path(pulled).is_file():
                    if Path(pulled).resolve() != Path(args.save_boot).resolve():
                        shutil.copyfile(pulled, args.save_boot)
                    print(f"boot_a 尚未写入；已从平板回传并保存验证镜像到 {args.save_boot}")
                    print(f"下一步：在平板上执行 `fastboot boot {args.save_boot}` 验证，确认后重新运行本命令并加 --flash-only")
                elif boot_image is not None:
                    Path(args.save_boot).write_bytes(boot_image)
                    print(f"boot_a 尚未写入；已验证镜像保存到 {args.save_boot}")
                    print(f"下一步：在平板上执行 `fastboot boot {args.save_boot}` 验证，确认后重新运行本命令并加 --flash-only")
                else:
                    print("boot_a 由平板就地合成，本机没有可保存的镜像；请按平板提示完成免刷验证后继续",
                          file=sys.stderr)
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        else:
            print(f"HOST-RUN OK: phase={result.get('phase')} mode={result.get('mode')}")
            plan_info = result.get("plan") or {}
            if plan_info:
                print(f"  plan: macos={plan_info.get('macos')}")
            if result.get("backup"):
                print("  backup: " + ", ".join(f"{k}={v['size']}B" for k, v in result["backup"]["items"].items()))
            if result.get("gpt"):
                print(f"  gpt: applied macos #{result['gpt']['macos']['number']}")
            if result.get("boot"):
                print(f"  boot_a: written sha256={result['boot']['sha256'][:16]}… (readback verified)")
            if result.get("pending_boot"):
                print("  PENDING: boot_a 尚未写入（先免刷 fastboot boot 验证，再用 --flash-only 固化）")
            if result.get("final"):
                print(f"  final: done={result['final']['done']} boot_a_sha256={result['final'].get('boot_a_sha256', '')[:16]}…")
    except (SessionError, RemoteError, WireError, ConnectionClosed, SerialError, TimeoutError,
            ValueError, OSError) as exc:
        print(f"error: {getattr(exc, 'code', type(exc).__name__)}: {exc}", file=sys.stderr)
        rc = 1
    finally:
        channel.close()
    return rc


def cmd_extract_firmware(args):
    from . import firmware_extract as fx
    from .firmware import summarize as fw_summarize, verify_dir
    res = fx.extract_firmware(args.modem, args.vendor, args.out, sensors=not args.no_sensors)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    report = verify_dir(args.out, allow_unlisted=args.allow_unlisted)
    print(fw_summarize(report))
    return 0 if report["ok"] else 2


def cmd_device_probe(args):
    from pathlib import Path
    from .device_probe import probe, to_env
    result = probe(args.dev_root, args.sys_root, attach_loop=args.attach_loop)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    if args.env_file:
        Path(args.env_file).write_text(to_env(result) + "\n", encoding="utf-8")
    elif not args.json:
        print(to_env(result))
    for problem in result["problems"]:
        print(f"device-probe: {problem}", file=sys.stderr)
    for warning in result["warnings"]:
        print(f"device-probe: warning: {warning}", file=sys.stderr)
    return 0 if not result["problems"] else 1


def cmd_gui(args):
    """Local browser GUI (pure stdlib http.server, 127.0.0.1 + random port + session token)."""
    from .gui import serve
    return serve(demo_only=bool(args.demo), port=int(args.port or 0), open_browser=not args.no_browser)


def cmd_fetch_apple(args):
    from pathlib import Path
    from . import apple_fetch
    from .session import DEFAULT_APPLE_CACHE
    target = Path(args.dir).expanduser() if args.dir else DEFAULT_APPLE_CACHE
    if args.check_only:
        info = apple_fetch.inspect_apple_dir(target, build=args.build)
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0 if info["ready"] else 2
    last = [-1]

    def prog(_ph, fr, detail=""):
        pct = int(fr * 100)
        if pct >= last[0] + 5 or pct == 100:
            last[0] = pct
            print(f"[{pct:3d}%] {detail}", flush=True)

    staged = apple_fetch.fetch_apple_inputs(target, build=args.build, progress=prog)
    print(f"OK: {len(staged)} Apple files ready at {target}")
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="foxshuo", description=f"foxshuoInstaller v2 core {__version__} (TB378FC)")
    p.add_argument("--board", help="path to a board TOML (default: bundled tb378fc.toml)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("inspect", help="validate geometry, protected 17 partitions and layout of a disk image/device")
    s.add_argument("--disk", required=True)
    s.add_argument("--json", action="store_true")
    s.add_argument("--table", action="store_true", help="also print every partition")
    s.set_defaults(func=cmd_inspect)

    s = sub.add_parser("plan-install", help="mode A plan: lossless userdata shrink + macos partition (dry-run unless --apply)")
    s.add_argument("--disk", required=True)
    s.add_argument("--macos-gib", type=int, help="macos partition size in GiB (default: 128, or the largest that fits)")
    s.add_argument("--userdata-used-bytes", type=int, help="bytes currently used inside userdata")
    s.add_argument("--probe-userdata", action="store_true", help="read the ext4/f2fs superblock to get used bytes")
    s.add_argument("--userdata-fs", choices=("ext4", "f2fs"), default="ext4")
    s.add_argument("--min-keep-gib", type=int, help="minimum GiB that userdata must keep")
    s.add_argument("--margin-bytes", type=int, help="extra headroom kept free beyond used bytes")
    s.add_argument("--strict", action="store_true", help="fail if userdata usage is unknown")
    s.add_argument("--apply", action="store_true", help="write the new GPT (needs --yes)")
    s.add_argument("--yes", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_plan_install)

    s = sub.add_parser("plan-upgrade", help="mode B/C plan: keep GPT untouched, read actual macos partition size")
    s.add_argument("--disk", required=True)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_plan_upgrade)

    s = sub.add_parser("verify-firmware", help="verify the 13 TB378FC stock firmware files under a directory")
    s.add_argument("--dir", required=True)
    s.add_argument("--allow-unlisted", action="store_true")
    s.add_argument("--sensor-pack", help="also check a sm8750-sensors.pack file")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_verify_firmware)

    s = sub.add_parser("store-geometry", help="print store geometry for a macos partition size in bytes")
    s.add_argument("--partition-bytes", type=int, required=True)
    s.set_defaults(func=cmd_store_geometry)

    s = sub.add_parser("verify-store", help="read-only validation of a sealed store at a partition offset")
    s.add_argument("--disk", required=True)
    s.add_argument("--first-sector", type=int, required=True)
    s.add_argument("--partition-bytes", type=int, required=True)
    s.set_defaults(func=cmd_verify_store)

    s = sub.add_parser("manifest", help="print the bundled firmware manifest")
    s.set_defaults(func=cmd_manifest)

    s = sub.add_parser("boot-cmdline", help="print the shipping/debug boot-args or check a boot-args string")
    s.add_argument("--debug", action="store_true", help="enable the debug-only sm8750-usb-shell=1")
    s.add_argument("--check", help="validate this boot-args string instead of generating one")
    s.add_argument("--allow-debug", action="store_true", help="with --check: allow sm8750-usb-shell=1")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_boot_cmdline)

    s = sub.add_parser("boot-info", help="parse a synthesized/stock boot_a (header, stage0, ZHYB, AVB)")
    s.add_argument("--image", required=True)
    s.set_defaults(func=cmd_boot_info)

    s = sub.add_parser("boot-verify", help="verify the AVB hash footer and RSA signature of a boot_a image")
    s.add_argument("--image", required=True)
    s.add_argument("--key", help="optional private-key PEM; verifies the vbmeta was signed by this key")
    s.set_defaults(func=cmd_boot_verify)

    s = sub.add_parser("boot-build", help="synthesize the 96 MiB AVB-signed dual-boot boot_a from parts")
    s.add_argument("--stock", required=True, help="stock .278 boot_a image (kernel source)")
    s.add_argument("--stage0", required=True, help="stage0_bento_zhiyu.bin")
    s.add_argument("--frames", required=True, help="directory with menu_macos.rgb565 and menu_android.rgb565")
    s.add_argument("--payload", required=True, help="v2 kernel payload (shim + ZHYB bundle)")
    s.add_argument("--key", required=True, help="AVB RSA-4096 private key PEM")
    s.add_argument("--out", required=True)
    s.add_argument("--cmdline", help="override boot-args (still validated against the policy)")
    s.add_argument("--debug", action="store_true", help="allow sm8750-usb-shell=1 (debug builds only)")
    s.add_argument("--system-uuid", help="replace the ADT System volume UUID")
    s.add_argument("--salt", dest="salt_hex", help="32-byte AVB salt as hex (default: 32 zero bytes)")
    s.add_argument("--partition-bytes", type=int, default=96 * 1024 * 1024)
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_boot_build)
    s = sub.add_parser("assemble-boot", help="assemble a 96 MiB boot_a from a prebuilt parts directory (no SDK/lz4 needed with .lz4 KC)")
    s.add_argument("--parts", required=True, help="parts directory (boot/ and kernel/ trees)")
    s.add_argument("--stock", required=True, help="stock boot_a image of the device (kernel source)")
    s.add_argument("--key", help="AVB signing key (default: parts/boot/avb_testkey_rsa4096.pem or bundled test key)")
    s.add_argument("--system-uuid", help="replace the ADT System volume UUID")
    s.add_argument("--salt", dest="salt_hex", help="32-byte AVB salt as hex (default: zeros)")
    s.add_argument("--debug", action="store_true", help="allow sm8750-usb-shell=1 (debug builds only)")
    s.add_argument("--out", help="write the image here (requires --yes)")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_assemble_boot)

    s = sub.add_parser("agent-serve", help="serve the tablet transaction agent over stdin/stdout frames (wire protocol)")
    s.add_argument("--disk", required=True, help="LUN-0 disk image or block device (partition table + userdata + macos)")
    s.add_argument("--boot-a", required=True, help="boot_a partition file or block device (96 MiB)")
    s.add_argument("--boot-b", help="boot_b partition file or block device (optional backup item; opened read-only)")
    s.add_argument("--serial", help="device serial reported by hello")
    s.add_argument("--product", help="device product reported by hello (must contain TB378FC)")
    s.add_argument("--userdata-node", default="/dev/disk/by-partlabel/userdata",
                   help="userdata block node for the offline ext4/f2fs resize (default: by-partlabel)")
    s.add_argument("--modem-image", help="modem_a/modem partition node for read-only firmware extraction")
    s.add_argument("--vendor-image", help="vendor_a/vendor partition or loop node for read-only firmware extraction")
    s.add_argument("--super-node", help="super block device when vendor_a lives inside dynamic partitions")
    s.add_argument("--vendor-extents", help="comma-separated off:size byte pairs for multi-extent vendor inside super")
    s.add_argument("--metadata-node", help="Android metadata partition node (wiped with userdata when erasing)")
    s.add_argument("--persist-node", help="Android persist partition node for optional sensor pack synthesis")
    s.add_argument("--probe-problems", help="semicolon-separated device-probe warnings/problems from init")
    s.add_argument("--no-fs-resizer", action="store_true",
                   help="do not install the real filesystem resizer (mode A apply_gpt will then refuse)")
    s.set_defaults(func=cmd_agent_serve)

    s = sub.add_parser("sim", help="simulate a full host<->tablet transaction (wire + agent + session) on local files")
    s.add_argument("--disk", required=True)
    s.add_argument("--boot-a", required=True)
    s.add_argument("--boot-b")
    s.add_argument("--mode", required=True, choices=("A", "B", "C", "a", "b", "c"))
    s.add_argument("--work", help="work directory for the backup (required unless --dry-run)")
    s.add_argument("--parts", help="parts directory: assemble boot_a from it (needs --boot-a as device stock)")
    s.add_argument("--boot-image", help="use this pre-built boot_a image instead of assembling")
    s.add_argument("--macos-gib", type=int)
    s.add_argument("--system-uuid")
    s.add_argument("--userdata-used-bytes", type=int)
    s.add_argument("--userdata-fs", choices=("ext4", "f2fs"))
    s.add_argument("--erase-userdata", action="store_true")
    s.add_argument("--allow-unlisted-firmware", action="store_true")
    s.add_argument("--debug", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--no-store", action="store_true", help="skip the store upload in modes A/B (boot-only simulation)")
    s.add_argument("--no-flash-boot", action="store_true",
                   help="two-phase flow: stop after backup/GPT/store seal, do NOT write boot_a yet")
    s.add_argument("--confirm-flash", action="store_true",
                   help="with --no-flash-boot: simulate the user confirming the zero-flash test and flash boot_a")
    s.add_argument("--chunk", type=int, default=1024 * 1024)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_sim)

    s = sub.add_parser("host-run", help="run a mode against the tablet agent over a real USB serial port")
    s.add_argument("--port", help="serial device (default: auto-detect /dev/cu.usbmodem* or /dev/ttyACM*)")
    s.add_argument("--mode", required=True, help="A, B or C")
    s.add_argument("--boot-image", help="verified 96 MiB boot_a image to upload (mode C / --flash-only)")
    s.add_argument("--parts", help="parts directory: assemble boot_a locally from it")
    s.add_argument("--stock", help="stock boot_a image providing the kernel region (with --parts)")
    s.add_argument("--work-dir", help="host work directory (backup + backup.json go to <work-dir>/backup)")
    s.add_argument("--system-uuid", help="expected ADT System volume UUID")
    s.add_argument("--debug", action="store_true", help="allow debug boot-args (sm8750-usb-shell=1)")
    s.add_argument("--dry-run", action="store_true", help="inspect + plan only (no backup, no writes)")
    s.add_argument("--no-flash-boot", action="store_true", help="prepare phases only; do NOT write boot_a")
    s.add_argument("--flash-only", action="store_true", help="second phase: upload boot_a + finalize on a prepared agent")
    s.add_argument("--save-boot", help="with --no-flash-boot: where to save the verified boot_a image")
    s.add_argument("--macos-gib", type=int, help="mode A: macOS partition size in GiB (>= 64)")
    s.add_argument("--apple-mirror", help="local Apple IPSW offline mirror/cache directory (empty: download online)")
    s.add_argument("--prebuilt-dir",
                   help="local prebuilt package directory (empty: auto-detect dist/ next to release or out/dist/)")
    s.add_argument("--userdata-used-bytes", type=int)
    s.add_argument("--userdata-fs", choices=("ext4", "f2fs"))
    s.add_argument("--erase-userdata", action="store_true",
                   help="mode A: confirm wiping encrypted Android userdata + metadata so Android reformats on next boot")
    s.add_argument("--allow-unlisted-firmware", action="store_true",
                   help="accept extracted stock firmware builds whose SHA-256 digests are not yet pinned")
    s.add_argument("--chunk", type=int, default=1024 * 1024)
    s.add_argument("--timeout", type=float, default=60.0, help="per-read serial timeout in seconds")
    s.add_argument("--wait", type=float, default=0.0, help="seconds to wait for the serial port to appear")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_host_run)

    s = sub.add_parser("extract-firmware", help="extract the 13 stock blobs + sensor tree from local modem/vendor images and verify")
    s.add_argument("--modem", required=True, help="modem image (FAT16/32: NON-HLOS.bin or modem partition)")
    s.add_argument("--vendor", required=True, help="vendor image (ext4: super vendor_a or vendor partition)")
    s.add_argument("--out", required=True, help="output directory (layout matches resources/firmware/tb378fc.toml)")
    s.add_argument("--no-sensors", action="store_true", help="skip the /etc/sensors tree")
    s.add_argument("--allow-unlisted", action="store_true", help="accept digests not listed in the manifest (structural check)")
    s.set_defaults(func=cmd_extract_firmware)

    s = sub.add_parser("device-probe", help="read-only probe of block devices inside the installer ramdisk")
    s.add_argument("--env-file", help="write shell KEY=value lines here (e.g. /run/board.env)")
    s.add_argument("--dev-root", default="/dev")
    s.add_argument("--sys-root", default="/sys")
    s.add_argument("--attach-loop", action="store_true",
                   help="map vendor_a inside super read-only with losetup when it is a logical partition")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_device_probe)

    s = sub.add_parser("gui", help="friendly local web installer panel in the browser (pure stdlib, 127.0.0.1 only)")
    s.add_argument("--demo", action="store_true",
                   help="use the built-in synthetic-disk demo only (never opens a real serial port)")
    s.add_argument("--port", type=int, default=0, help="localhost port to listen on (0 = pick a free random port)")
    s.add_argument("--no-browser", action="store_true", help="do not open the default browser automatically")
    s.set_defaults(func=cmd_gui)

    s = sub.add_parser("fetch-apple", help="download or verify the pinned Apple macOS 26C91 inputs into a chosen directory")
    s.add_argument("--dir", help="target directory (default: ~/.cache/foxshuo/apple)")
    s.add_argument("--build", default="26C91")
    s.add_argument("--check-only", action="store_true", help="only check whether the directory already has verified files")
    s.set_defaults(func=cmd_fetch_apple)

    return p


def main(argv=None):
    signal.signal(signal.SIGPIPE, signal.SIG_DFL) if hasattr(signal, "SIGPIPE") else None
    args = build_parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except (GPTError, PlanError, StoreError, ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
