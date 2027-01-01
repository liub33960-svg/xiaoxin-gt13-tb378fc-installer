# Phase 6 进展与说明（三个复核修复 + 串口传输 + 真实缩容/提取 + 脚本接线 + 上线缺口清单）

> 更新：2027-01-01 深夜　目录：`stage4/foxshuoInstaller_v2/`（仍未改动 `stage4/foxshuoInstaller/`、`voiddel_26c91/`、`原厂备份/`；未连接真机）
> 验证：`python3 -m unittest discover -s tests -p "test_*.py"` → **147 tests OK（1 skipped：本机无 PyYAML），约 71 s**；`ci/compliance_check.py src resources ci pins` 在存在 `__pycache__` 的情况下 PASS。

## 1. 复核抓出的 3 个问题（已修，含回归测试）

| # | 问题 | 修复 | 回归测试 |
| --- | --- | --- | --- |
| 1 | 生成 `__pycache__/*.pyc` 后合规扫描把 `.pyc` 里嵌的宿主机路径当 `BUILD-PATH` 红灯 | `compliance_check.py` 新增 `IGNORE_DIRS = {__pycache__, .pytest_cache, .mypy_cache, .ruff_cache}`：目录遍历时直接剪枝；`_allowed_name()` 同时忽略这些目录下的任何文件与 `.pyc/.pyo`（tar 成员同样生效） | `test_ci_tools.py` 新增 `test_pycache_and_pyc_are_ignored`（`.pyc` 含 `/Users/...` 不报、同文本的普通文件仍报 `BUILD-PATH`）、`test_pycache_inside_tar_is_ignored`；本机保留 `ci/__pycache__` 实跑 `test_real_files_pass` 通过 |
| 2 | `#PS_BEGIN` 之前的上一轮遗留：`cli.py` 把 `boot_b` 以 `writable=True` 打开 | `cmd_agent_serve` 与 `cmd_sim` 都改为 `open_disk(args.boot_b, writable=False)`（OS 只读句柄，任何误写都会直接 `EBADF`）；`--boot-b` 帮助注明只读 | `CliTests.test_boot_b_is_opened_read_only`（源码断言 `writable=True` 不出现、`writable=False` 恰 2 处）；所有模式 B/C 测试都验证 `boot_b` 内容未变 |
| 3 | 没有“先免刷 `fastboot boot` 验证、再固化 `boot_a`”的拆步开关 | `HostSession.run(..., flash_boot=False)` 在备份/GPT/store 封存后停下（`pending_boot=True`、`state="sealed"/"backed_up"`，**不写 boot_a**），随后调用 `HostSession.flash_boot(image)` 完成上传+回读+`finalize`；`sim --no-flash-boot [--confirm-flash]`、`host-run --no-flash-boot / --flash-only` 对应 | `ModeATests.test_mode_a_deferred_flash_waits_for_confirmation`（GPT 已写/store 已封存但 boot_a 字节未动 → `flash_boot` 后 done）、`GateTests.test_deferred_flash_two_phase_mode_c`、`CliTests.test_sim_cli_two_phase_no_flash_then_confirm` |

## 2. 物理串口传输层 `transport.py`

对照 `voiddel_26c91/tools/installer/transport.py` 重写为纯标准库模块：

- `SerialPort(path, baud=B115200, timeout=...)`：`os.open(O_RDWR|O_NOCTTY|O_NONBLOCK)` + `tty.setraw` + termios 波特率（pty 等虚拟口 `tcsetattr` 失败则忽略），`write()` 用 `select` 循环处理部分写、`read(n)` 用 `select`+累积缓冲保证返回正好 n 字节；超时抛 `SerialTimeout(TimeoutError)`，断开/EOF 抛 `wire.ConnectionClosed`；`timeout=None` 为阻塞模式（平板 agent 侧）。直接作为 `wire.Channel(port, port)` 的读写流。
- 端口发现：macOS `/dev/cu.usbmodem*`、Linux `/dev/ttyACM*`；`wait_for_port(port, wait)` 支持显式 `--port` 或自动探测（多口时要求指定）；`open_channel()`（主机）/`serve_channel("/dev/ttyGS0")`（平板）。
- Linux `preflight()`（全部输入可注入以便单测）：`ModemManager` 进程存在且 udev 规则未写 `ID_MM_DEVICE_IGNORE` → 拒绝；非 root 且无规则且不在 `dialout` 组 → 给出 `ACCESS_HELP`。随包 udev 规则 `resources/udev/70-foxshuo-tb378fc.rules`（`KERNEL=="ttyACM[0-9]*"`, `DRIVER=="cdc_acm"`, `ID_MM_DEVICE_IGNORE=1`, `MODE=0660`, `GROUP=dialout`；VID/PID 待真机固定后再收紧）。
- `wire.py` 两处加固：`send_frame` 循环写直到整帧写完（串口短写/部分写安全）；`FrameReader` 把 stream 的 `OSError` 转 `wire.ConnectionClosed`（`TimeoutError` 原样上抛）。
- **测试（`tests/test_transport.py`）**：`pty` 真实伪终端上跑 `TabletAgent` + `HostSession`（`hello`/`inspect`/64 KiB 二进制 blob 回读/`plan C`），另有 `open_channel` 超时、对端关闭、端口选择、preflight 5 个分支、部分写循环；再加两类**双进程**测试：`agent-serve`（stdin/stdout 接 pty master）↔ `host-run --port <pty slug>` 跑完整模式 C（备份 192 MiB → 校验 `boot_a` 写入并回读 → `boot_b` 字节不变 → `backup.json` 落盘）与 `host-run --dry-run`。两进程测试 17 s。

### Windows（无 Python）：`src/scripts/foxshuo_serial.ps1`

- PowerShell 5.1 兼容（ASCII-only、无 BOM 依赖），用 `System.IO.Ports.SerialPort` 打开串口，完整实现 `FSW1` 帧层：CRC32（0xEDB88320 表 + `crc32("123456789")=0xCBF43926` 自检）、`New-FswFrame / ConvertFrom-FswFrame / Send-FswFrame / Read-FswFrame`、`Invoke-FswCall`（JSON 请求+可选 blob、解析 RESP/BLOB/ERR）与 `-Op hello|inspect|plan -ParamsJson '{...}'` 命令行。
- **未在 Windows 上实际运行**（本机无 PowerShell/pwsh）：只做了静态检查（`test_transport.WindowsFrameScriptTests`：ASCII、关键常量与 Python `wire` 常量一致、函数齐全、括号配对、无 flash/set_active）。备份/上传编排（模式 C 全程）目前仍由 Python `host-run` 承担，Windows 端要补齐“纯 PowerShell 全流程”还需把 backup/store/boot 编排搬进去——见 §5 缺口 5。

## 3. 真实 `fs_resizer` 与平板 `agent-serve`

新增 `fsresize.py`：

- `resize_userdata(new_bytes, fs, node, runner, mounts_text/path)`：先读挂载表（默认 `/proc/mounts`）——只要 `node`、其 `realpath` 或同盘分区（`/dev/sde` 对 `/dev/sde18`、`mmcblk0` 对 `mmcblk0p5`）出现在任何挂载源里就**在跑任何命令前拒绝**；
  - ext4：`e2fsck -f -y <node>` → `resize2fs <node> <new_bytes>`；
  - f2fs：`resize.f2fs -t <new_bytes> <node>`；
  - 任一步非 0 立即抛 `ResizeError`（含输出尾部），后续命令不再执行；`SubprocessRunner` 捕获输出并处理“工具不存在/超时”。
- `make_resizer(node, runner, mounts_path, extra_nodes)` 生成 `(new_bytes, fs)` 可调用对象；`TabletAgent` 现在把 `userdata_fs`（模式 A plan 时确定）传给 resizer（`self.fs_resizer(new_bytes, fs_type)`）。`agent-serve` 默认装入真实 resizer（`--userdata-node`，默认 `/dev/disk/by-partlabel/userdata`，`extra_nodes=(board.disk,)`；`--no-fs-resizer` 可关闭）。
- 测试 `tests/test_fsresize.py`（11 项）：命令顺序、f2fs、挂载拒绝（节点/整盘/分区三种匹配）、e2fsck 失败不继续、resize2fs 失败、未知 fs/非法大小、挂载表文件缺失；以及 `TabletAgent.apply_gpt` 集成（真实 resizer + 假 runner：先缩容后写 GPT、盘变 dual）与挂载时拒绝且盘保持原样。

## 4. 平板侧固件提取 + 传感器包（`firmware_extract.py`）

移植上游 `voiddel_26c91/tools/extract-zuxos-fw.py` 与 `make-erhai-sensor-pack.py` 的核心逻辑（保留 BSD-2-Clause-Patent 与 UniXNU 署名）：

- `FatReader`：纯 Python FAT16/32 只读解析（含 LFN），`read_file("image/peach/amss20.bin")` 级别路径读取；6 个 WCN7860 文件来自 modem 镜像。
- `debugfs_dump` / `extract_sensors_tree`：通过可注入 runner 调 `debugfs dump` / `debugfs rdump`（e2fsprogs 在 installer.img 内）读取 vendor 镜像的 7 个固件文件与 `/etc/sensors/{sns_reg_config,config/**}`，缺 `json.lst`、空文件、符号链接都明确报错。
- `build_sensor_pack(rom_config_dir, persist_dir, soc0_dir) -> bytes`：完整 `SSCPACK1` 打包（目录表 + 名称区 + 数据区、4 MiB / 8192 项 / 256 B 路径上限、文件与目录冲突检测），输出可被 `firmware.check_sensor_pack()` 通过。
- `extract_firmware(modem_image, vendor_image, out_dir)` → 13 个文件按 `resources/firmware/tb378fc.toml` 的相对路径落盘 + `sensors/` 树，返回文件清单/传感器文件数。
- CLI：`foxshuo extract-firmware --modem NON-HLOS.bin --vendor vendor.img --out DIR [--allow-unlisted]`（提取后自动 `firmware.verify_dir()` 并用多版本摘要白名单判定，未列摘要用 `--allow-unlisted`）。
- 测试 `tests/test_firmware_extract.py`（7 项）：**自建 FAT16 镜像**（短名 8.3 + LFN 长名、多级目录）验证 `FatReader` 读出逐字节一致、大小写不敏感、缺文件/非目录/是目录三类错误、坏引导扇区；假 debugfs 验证 13 个文件与传感器树提取、7 次 `/firmware/` dump；用提取产物构造 synthetic manifest 喂 `firmware.verify_dir()` → `13/13 ok`；缺输入、dump 失败、缺 `json.lst` 的报错；传感器包格式与缺失输入。
- **未接线部分（如实）**：平板上 `modem` 与 `vendor` 镜像的**设备节点/镜像路径**仍需真机确认（`super` 内逻辑分区 vendor_a 的 LP 元数据解析或块设备映射），本模块只接收“已经拿到的两个镜像路径”；提取后的固件如何交给用户态（写入 Project 卷/`NgpuAddon`）也未接入。

## 5. 脚本接线与上线缺口清单

`src/scripts/install.sh` 更新：新增 `--port P`、`--boot-image F`；`find_python_pkg()` 在 `$SCRIPT_DIR/../installer`、`$SCRIPT_DIR/src/installer`、`$RELEASE_DIR/src/installer`、`$SCRIPT_DIR/installer` 里找含 `foxshuo/__init__.py` 的目录；`fastboot boot installer.img` 之后若本机有 `python3` + 包 + `--boot-image`，则直接调用 `python3 -m foxshuo host-run --mode … --work-dir … --[port] --boot-image … [--debug]`，否则打印原有的平板手动操作提示。shell 仍然不做任何分区写入（测试断言代码中无 `fastboot flash`、`flash boot`、`set_active`）。CLI 新增 `host-run`（串口 + `--dry-run/--no-flash-boot/--flash-only/--save-boot/--parts/--stock`；模式 A/B 的 store 组装在平板侧，未接通前 host-run 对非 dry-run 的 A/B 明确报错退出）。

### 推到 GitHub 后要产出第一版真实 `installer.img` 与 `prebuilt-*.tar.zst`，还差：

1. **发布仓库合并上游树**：`ci/build-prebuilt.sh` 认的是 `voiddel_26c91` 的 `tools/build` 子命令（`kernel / drivers / stage0 / boot / graphics / utilities / wifi / rotate / torch / dp / camera`）与 `boot/`、`drivers/`、`image/`、`userland/`、`kernel/`；需要把 `voiddel_26c91` 的 `tools/build` + `tools/build-support` + `boot/` + `drivers/`（含 zhiyu 板级）拷入发布仓库（保留 SPDX 与 `UPSTREAM_CREDITS.md` 登记），并修 `ci/build-prebuilt.sh` 里 `require` 的产物路径差异。
2. **`installer.img` 的 Linux 内核与 DTB**：本机没有 `tb378fc-ubuntu`（或主线 SM8750）内核源码与 zhiyu DTB；hybrid 路线（原厂 `.278` boot_a 内核的 Linux 部分 + `vendor_boot_b` 模块 + 精简 initramfs）在真机是否把我们的 `/init` 当 first-stage 拉起、USB gadget ACM 是否可用，**必须真机 `fastboot boot` 验证**。CI 里需要能获取该内核/模块的固定下载源或构建源。
3. **`tools/installer-build` 的 v2 fork**：现有上游脚本打的是 OnePlus `setup-boot` 内核与 `erhai` 板级；v2 需要（a）ramdisk 里放 `busybox + python3 + e2fsprogs(debugfs/e2fsck/resize2fs) + resize.f2fs + sgdisk/util-linux + 我们的 `foxshuo` 包`；（b）init 启动后配置 USB CDC-ACM gadget（`/dev/ttyGS0`）并运行 `foxshuo agent-serve --disk /dev/disk/internal --boot-a /dev/block/by-name/boot_a --boot-b … --userdata-node … --product TB378FC`；（c）把 `PREBUILT-SHA256SUMS` 嵌入镜像并做 `<= 96 MiB` 校验（`ci/build-installer.sh` 已写，但依赖 (1)(2)(3)）。
4. **设备侧固件/传感器来源接线**：确认 TB378FC 上 modem 镜像与 vendor 镜像的实际来源（`super` 逻辑分区解析或独立 LUN 块设备），再把 `firmware_extract.extract_firmware()` 与 `make_resizer` 接入 installer init；`sm8750-sensors.pack` 需要的 persist 树与 soc0 属性在 Linux RAM 环境中的采集方式同样待接。
5. **Windows 全流程**：~~`foxshuo_serial.ps1` 目前只是帧层 + `hello/inspect/plan`…~~ **已解决（见 `PHASE7.md` §1.1）**：Release 内置官方 `python-embed`，`install.cmd` 直接调用同一套 `foxshuo host-run`；`transport.py` 增加 Windows COM（ctypes/kernel32）；仍未在真实 Windows 上运行验证。
6. **拆步跨重启的状态保持**：~~需要 `adopt`/持久化摘要~~ **已拍板不实现（见 `PHASE7.md` §1.2）**：`--no-flash-boot` 免刷验证通过后，重进 `installer.img` 走**模式 C**（不碰 GPT 与 `macos`，只校验备份并写 `boot_a`），或同会话 `host-run --flash-only`。
7. **真机验证**：`fastboot boot installer.img`、串口枚举（macOS `/dev/cu.usbmodem*`、Linux udev 规则、Windows COM 口）、完整 A/B/C 端到端。

## 6. 新/改文件清单（本阶段）

```
src/installer/foxshuo/transport.py          串口传输 + preflight + 端口发现（+ wire.send_frame/read 加固）
src/installer/foxshuo/fsresize.py           离线 userdata 缩容（挂载门禁 + ext4/f2fs）
src/installer/foxshuo/firmware_extract.py   FAT 读取 + debugfs + SSCPACK1 传感器包 + extract_firmware
src/installer/foxshuo/agent.py              resizer 协议传 (new_bytes, fs)；userdata_fs 记录
src/installer/foxshuo/session.py            flash_boot 参数 + flash_boot() 二阶段
src/installer/foxshuo/cli.py                boot_b 只读；host-run / extract-firmware；sim --no-flash-boot/--confirm-flash；agent-serve 真实 resizer
src/scripts/foxshuo_serial.ps1              Windows PowerShell FSW1 帧客户端（静态检查）
src/scripts/install.sh                      --port / --boot-image / find_python_pkg / host-run 接线
resources/udev/70-foxshuo-tb378fc.rules     Linux udev 规则（ID_MM_DEVICE_IGNORE / dialout）
ci/compliance_check.py                      跳过 __pycache__/*.pyc 等
tests/test_transport.py                     pty 往返、preflight、端口选择、双进程 agent-serve↔host-run、PS1 静态检查
tests/test_fsresize.py                      缩容命令/挂载拒绝/失败/agent 集成
tests/test_firmware_extract.py              FAT16 镜像构造与读取、传感器包、提取编排
tests/test_session.py                       +拆步测试、boot_b 只读断言
tests/test_ci_tools.py                      +__pycache__/.pyc 合规回归
tests/test_host_scripts.py                  +新选项解析、安全不变量更新
```
