# Phase 4 进展与说明（三端入口 install.sh / install.cmd）

> 更新：2027-01-01　文件：`src/scripts/install.sh`（macOS / Linux），`src/scripts/install.cmd`（Windows，batch + 内嵌 PowerShell，**不需要 Python**）

## 1. 两个入口的共同行为

| 项 | 说明 |
| --- | --- |
| 定位 | 薄启动器：`校验发布资产 SHA-256 → 指针体检 → 确认计划 → fastboot boot installer.img`；分区/rootfs/boot_a 的所有写入都由平板 `installer.img` 执行，脚本**从不**调用 `fastboot flash`，**从不**调用 `set_active`，不自动切 slot b |
| 模式 | `--mode A` 全新双系统安装 · `--mode B` macOS 大版本升级（严格不动分区表，只重写 `macos` + `boot_a`）· `--mode C` 仅更新引导/驱动/选单（保数据，不碰 `macos`）；不带 `--mode` 且为终端时交互选择 |
| 选项 | `--dry-run`（只校验资产 + 打印计划，不需设备、不建工作目录、不写任何东西）、`--yes/-y`、`--debug`（计划里注明调试 boot-args 含 `sm8750-usb-shell=1`；正式默认不含）、`--release-dir`、`--work-dir`、`-s/--serial`、`--self-test`、`-h/--help` |
| 资产校验 | 读 `PREBUILT-SHA256SUMS`，逐个核对文件存在与 SHA-256（含 `installer.img` 必须在列）；`prebuilt-manifest.json` 读出 `version`；任何缺失/不匹配 → 退出码 3 |
| 设备体检（非 dry-run） | `fastboot devices` 0 台/多台报错、序列号匹配；`product` 必须含 `TB378FC`、`current-slot` 必须 `a`、`unlocked` 必须 `yes`、`battery-soc < 30%` 拒绝（该变量没报告时提示自行确认）；任一不符 → 退出码 4 |
| 工作目录 | 真跑时建 `<work>/<serial|default>-<时间戳>/{backup,logs}` 和 `session.env`（MODE/DEBUG/版本/installer sha/时间），日志与后续平板回传的备份都落在这里 |
| 退出码 | 0 成功 · 2 用法错误 · 3 资产校验失败 · 4 fastboot/设备检查失败 · 5 用户取消 |
| 完成提示 | 明确引导**第一步先装 Deskflow**（键鼠共享，附 GitHub releases 链接），其次 Mos（平滑滚动），并说明 zhiyu-dsp / zhiyu-rotate 已内置 |

安全顺序文案与架构一致：体检 → 强制备份 `boot_a`/`boot_b`/GPT 到宿主机 `work/backup/` → 分区表校验（1–17 保护区）/GPT 不动（B/C）→ 免刷 `fastboot boot` 验证 → 用户确认后才写 `boot_a`（最后写入 + 回读校验）。

## 2. `install.sh`（macOS / Linux）

- 纯 bash（兼容 macOS 自带 bash 3.2），不依赖 Python；SHA-256 用 `sha256sum` / `shasum -a 256` / `openssl dgst` 任一。
- `fastboot` 查找顺序：`$FASTBOOT` → `PATH` → `<release-dir>/platform-tools/fastboot(.exe)` → 脚本目录 `platform-tools/`。
- `--self-test`：18 条内置断言（sha256 已知向量、模式解析与拒绝、设备规则 5 组、资产校验 4 组、计划文案、Deskflow 提示等），本机 `bash src/scripts/install.sh --self-test` → **18/18 PASS**。
- 用法：
  ```bash
  ./install.sh --dry-run --mode C                       # 只验证发布资产 + 打印计划
  ./install.sh --mode A                                 # 正式（交互确认）
  ./install.sh --mode B --yes                           # 模式 B 需自行先备份 macOS 数据
  ```

## 3. `install.cmd`（Windows，batch + 内嵌 PowerShell）

- 顶层 batch（ASCII、CRLF、`chcp 65001`）只用系统自带 `powershell.exe`（5.1 兼容，不用 pwsh/模块/Python）：把自身 `#PS_BEGIN…#PS_END` 之间的内嵌 PowerShell 提取到 `%TEMP%\foxshuo_install_*.ps1`（UTF-8 带 BOM，保证中文输出），`-ExecutionPolicy Bypass -File` 执行后删除临时文件并透传退出码。
- 内嵌 PowerShell 与 `install.sh` **同构**：同样的参数（`--mode/-Mode` 等，大小写与 `--xxx=val` 都接受）、同样的资产校验（`Get-FileHash -Algorithm SHA256`）、同样的设备规则、同样的计划/模式/退出码、同样的 Deskflow 提示、同样的安全不变量（无 `flash`、无 `set_active`、只 `fastboot boot`）；另有 `--self-test`。
- 没有 Python 也能跑：下载/校验/fastboot 调用全部是 PowerShell 内建能力；`fastboot.exe` 可用 `PATH`、`%FASTBOOT%` 或 `<release-dir>\platform-tools\fastboot.exe`。
- **验证限制（如实）**：本机没有 Windows / PowerShell，**没有实际执行过 `install.cmd`**；只做了：`tests/check_install_cmd.py` 结构检查（CRLF、batch 段纯 ASCII、单一 `#PS_BEGIN/#PS_END` 行、提取命令与清理、必需特性命名、A/B/C 白名单、括号配对、禁止 `flash`/`set_active`、行宽 < 8191）与 `tests/test_host_scripts.py` 的安全断言。首次在 Windows 上运行前需做一次 `install.cmd --self-test`（不接设备）。

## 4. 测试与夹具

- `tests/make_release_fixture.py`：生成假发布目录（`installer.img` 带 `ANDROID!` 魔数 + 4 个占位 `zhiyu-prebuilt-*.tar.zst` + `prebuilt-manifest.json` + `PREBUILT-SHA256SUMS`），供三端 dry-run 与 CI 使用。
- `tests/test_host_scripts.py`（8 个用例）：`install.sh --self-test`、A/B/C dry-run 矩阵（含 `--debug` 文案、B 的“严格不动分区表”、C 的“不碰 macos 分区”、dry-run 不创建 work 目录）、非法模式/参数退出码、资产被篡改/缺失退出码 3、非交互无 `--mode` 退出码 2、脚本安全不变量；`install.cmd` 结构检查与静态断言。
- `.github/workflows/installer.yml`：ubuntu-24.04 + macos-26 跑全量单测；`bash -n` 所有 shell 脚本；fixture 下三模式 dry-run；`check_install_cmd.py`。

## 5. 尚未做 / 依赖后续

1. **平板端 `installer.img` 事务联调**：真机上 `fastboot boot installer.img` 后平板完成体检/备份回传/固件提取/分区/store/写 `boot_a`；宿主机目前停在启动镜像并等待用户回车收尾。**更新（见 `PHASE5.md`）**：串口侧协议（`wire.py` 帧）、平板事务代理（`agent.py`）、主机会话（`session.py`）与 `boot_parts.py` 已落地并在本机以 socketpair 模拟通过 A/B/C 全流程；尚未做的是把 USB ACM 串口 fd 与 `install.sh`/`install.cmd` 接到这套帧（物理串口封装 + 脚本侧收发工具）。**再次更新（见 `PHASE6.md`）**：`transport.py`（POSIX 串口 + pty 实测）、`fsresize.py`、`firmware_extract.py`、`install.sh --port/--boot-image` 接线与 Windows `foxshuo_serial.ps1` 帧层均已落地；真机验证仍未做。
2. Windows 真机执行验证（本环境无 PowerShell）。
3. 模式 C 在 macOS 上走本机 Python 核心的“完全脱离平板”快速路径（架构里保留的可选优化），当前三端统一经 `installer.img`。
