# AGENT-INSTALL.md — 供 AI Agent 指导零基础用户刷机 / 升级的操作总手册

本文档面向帮助人类用户为 **Lenovo 小新 Pad Pro GT 13（`TB378FC` / `zhiyu`，12+256 / 高通 SM8750P）** 安装或升级双系统 macOS 的 AI Agent。  
如果你要引导一名完全不懂命令行的用户走完全流程，**请严格遵守以下已真机实测验证的铁律、话术与排错策略**。

---

## 一、必须死守的安全红线（违反即变砖风险）

1. **绝不直接刷写关键分区**：
   - 严禁执行 `fastboot flash partition:0`（TB378FC ABL 直接拒绝关键分区刷写）或任何触碰 1..17 号受保护分区（`xbl`、`abl`、`modem`、`persist`、`metadata` 之外的固件分区）的操作；
   - 严禁自动执行 `fastboot set_active b` 或写 `boot_b`。本工具链永远只通过 `fastboot boot installer.img` 免刷启动，所有分区/镜像操作均在平板内存安装器内完成，且 `boot_a` 永远先强制备份 `boot_a`/`boot_b`/`GPT` 并通过核验后最后写入。
2. **明确告知数据风险**：
   - TB378FC 原厂 Android 16（如 ZUXOS `2.0.10.252` / `.278` / `.320`）默认启用硬件元数据加密（`wrappedkey_v0`），外部安装器**无法无损读取 F2FS 已用空间并缩小**。
   - **模式 A（全新双系统）** 在加密原厂安卓上需要 `--erase-userdata` / 勾选清空安卓数据，**会彻底擦除安卓应用与资料**（重启后 `.320` Android 会自动重建 F2FS 并恢复开机）。引导用户前**必须**提醒先备份重要资料！
   - **模式 B（升级 macOS）**：仅在苹果 macOS 底层大版本变化或 `SHNGDATA` 损坏需要重装时使用，**完全不碰 GPT 分区表与安卓 `userdata`**（但会重写 macOS 系统盘）。
   - **模式 C（仅更新引导 · 保资料增量升级，日常默认首选）**：已有双系统且不换 macOS 底层大版本时使用。**对分区表、安卓 `userdata` 与 macOS `Data` 个人资料 100% 零写入**；省略 `--boot-image` 时仅向平板内存 `tmpfs` 传输约 45 MiB 组件并只读重建新 `boot_a`（含全部最新内核、kext、TurnipMetal 与自研 App），约 1 分钟升级完毕。

---

## 二、真机硬件交互实测真相（不要凭常识误导用户！）

1. **安装器串口就绪的视觉特征**：
   - `fastboot boot installer.img` 成功后约 10 秒，平板屏幕会出现 **「左上角一只 Linux 小企鹅 + 一串黑底白字跑码文字（跑完停住不动）」**。
   - 这代表安装器已启动、`USB CDC-ACM (/dev/ttyGS0)` 串口已就绪，**并不是卡在开机 logo**！
2. **Data 线必须插正确接口**：
   - 小新 GT 13 有两个 USB-C 口，请用户务必把数据线插在 **与电源键同侧的主 Type-C 口**（另一侧副口在某些状态下无法正常识别 ADB/Fastboot/串口）。
   - 安卓状态下开启 USB 调试路径：`设置 → 关于平板 → 连点「ZUXOS/软件版本号」7 次 → 返回系统/通用设置 → 开发者选项 → 打开 USB 调试`，并在下拉通知栏将 USB 用途从「仅充电」改为 **「传输文件（MTP）」**。
3. **小新 GT 13 物理按键真实行为（务必准确转告用户）**：
   - 在 `installer.img`（小企鹅界面）里：**单按电源键不会关机或重启**。
   - 必须 **同时长按「电源键 + 音量减」约 8 秒** → 平板会 **直接黑屏关机（不会自动重启！）**；
   - 松手后再 **长按电源键开机** → 看到 **黄色英文提示** 时 **短按一下电源键** → 用 **音量键选择 `macOS`（默认）或 `Android`**。
4. **耗时预期与防误拔话术**：
   - 传 13 GB Apple 系统包到平板暂存区：约 8~10 分钟；
   - 平板内组装（解压 Apple 镜像 + 写 APFS `system_disk` + `Project` + `KernelCollection` + `apfsck` 全盘校验）：总计约 **8~10 分钟**，其中写系统盘约 3~5 分钟、**`apfsck` 全盘校验约 3~4 分钟**。
   - 期间平板屏幕保持静止、平板本身**没有任何进度条**，请叮嘱用户 **只看电脑网页进度条，绝对不要拔线或强关**。
5. **首次进入系统信息**：
   - macOS 默认账户名：**`zhiyu`**，默认密码：**`zhiyu`**（已启用默认内置输入法/软键盘、TurnipMetal v1.3.0、foxshuoControl、zhiyu-dsp v4.1 预置文件）。
   - 若执行过清空 `userdata`，**首次切入 Android 开机动画会多停留 1~2 分钟** 自重建加密数据分区，属正常现象。

---

## 三、推荐引导流程（按用户电脑环境选一条）

### 路线 1（首选：引导用户使用图形化网页面板）
让用户双击对应启动器（或 CLI `--gui`）：
- macOS / Linux：`./install.sh --gui` 或双击 **`点我打开图形安装界面.command`**
- Windows：`install.cmd --gui` 或双击 **`双击打开图形安装界面.bat`**

控制面板已集成：
- ADB / Fastboot / 串口 **三态自动识别与自动引导**（如果平板连在安卓 ADB 或停在 Fastboot，点开始会自动完成 `adb reboot bootloader` → `fastboot boot installer.img`）；
- **苹果 26C91 安装包独立下载与断点续传卡片**（建议先提前下好 `~/.cache/foxshuo/apple` 7 个文件共 ~13.15 GB 再点开始刷机）；
- 只读体检弹窗内 **直接内置确认清空 `userdata` 勾选框**（遇到加密安卓不再报错卡死）；
- 暂停在「先免刷验证」若用户选「稍后再固化」，下次打开界面顶部会自动弹出 **一键继续固化 `boot_a-pending.img`** 恢复卡片；
- 完成后点击界面上的 **「一键重启平板」**（调用安全 `reboot` RPC）即可重启进入双系统选单。

### 路线 2（CLI 命令行，适合你代用户执行或自动化排错）

```bash
# macOS / Linux（发布包根目录内）
./install.sh --dry-run --mode A              # 1. 只校验本地包与打印计划
./install.sh --mode A --macos-gib 128 --erase-userdata  # 2. 全新双系统（首次加密安卓）
./install.sh --mode B                        # 3. 已有双系统重装/大版本升级 macOS（保留安卓）
./install.sh --mode C                        # 4. 日常保资料增量升级驱动/内核/App（不传 13 GB、不留痕、留空 .img 即自动就地重编）
./install.sh --mode C --boot-image path/to/boot_a.img   # 5. 可选：直接刷入已有 96 MiB boot_a 镜像
```

如果脚本启动 `fastboot boot installer.img` 后串口枚举较慢，支持直接复用现成串口补跑，无需重进：
```bash
PYTHONPATH=./installer python3 -m foxshuo host-run --mode A --work-dir ./foxshuo-work --wait 60 --erase-userdata
```
两阶段验证（`--no-flash-boot` 停下后用 `fastboot boot` 试启动，通过后重进安装器再固化）：
```bash
PYTHONPATH=./installer python3 -m foxshuo host-run --mode A --work-dir ./foxshuo-work/run1 --no-flash-boot --erase-userdata
# 验证完重启进 Fastboot -> fastboot boot installer.img -> 串口就绪后执行：
PYTHONPATH=./installer python3 -m foxshuo host-run --mode A --work-dir ./foxshuo-work/run1 --flash-only
```

---

## 四、高频故障速查表

| 报错 / 现象 | 真实原因 | 正确处理方式 |
| :--- | :--- | :--- |
| `adb devices` 为空 | USB 口插在副口 / 平板处于仅充电模式 / 未点授权弹窗 | 换到电源键同侧主 Type-C 口；通知栏切换「传输文件（MTP）」；勾选永远允许调试 |
| 网页显示 `未连接` 但屏幕已出现小企鹅+跑码 | 旧驱动占用或尚未点刷新检测，或串口号刚枚举 | 点右上角 **「刷新检测」**；Linux 需按提示安装 `udev/70-foxshuo-tb378fc.rules` |
| `userdata_unknown` | 原厂安卓已开启 `wrappedkey_v0` 全盘硬件加密 | 仅当需要新建 macOS 时确认备份后勾选「允许清空已加密的 Android userdata」（或 `--erase-userdata`）；已有双系统改选模式 B |
| `backup_read` 偶发 `SerialTimeout` | macOS USB CDC-ACM 连续传输 96 MiB 偶发阻塞 | 本版已放宽超时至 60s 并自带 2 次断点重试；如旧环境偶发直接重试即可，不用重启平板 |
| 未知新版 ZUXOS 固件指纹报错 | 新版系统修改了 `modem`/`vendor` 内部固件哈希 | 若确认同机型官方系统，可勾选「高级选项 → 允许未收录固件」或 CLI 加 `--allow-unlisted-firmware` 放行提取 |
| 遇到 `Virtual A/B snapshot is active` | 安卓刚下完系统 OTA 更新还没重启合并完成 | 先重启进一次原厂 Android 等几分钟让系统合并完 OTA，再刷机 |
| 刷完模式 A 第一次进安卓黑屏久 | `userdata` 重建后 F2FS 首次初始化与密钥生成 | 正常等待 **1~2 分钟** 即可进安卓桌面 |
