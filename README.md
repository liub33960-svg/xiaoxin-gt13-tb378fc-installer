# 小新 Pad Pro GT 13（TB378FC）macOS 一键安装与升级器

![Release](https://img.shields.io/badge/Release-v17%20(Installer%20v2.1.1)-1D4ED8?style=for-the-badge)
![macOS](https://img.shields.io/badge/macOS-27.3.1%20(26C91)-111827?style=for-the-badge)
![底层内核与驱动底座](https://img.shields.io/badge/Kernel%20%26%20Base-v1.3%20(2.1.0%20%2F%20xnu--12377.121.6)-D4AF37?style=for-the-badge)
![TurnipMetal](https://img.shields.io/badge/TurnipMetal-v1.3.0%20(ABI%203)-gold?style=for-the-badge)
![Device](https://img.shields.io/badge/Device-Lenovo%20TB378FC%20(SM8750P)-4B5563?style=for-the-badge)

> **底层内核与核心版本金标说明**：本发布包搭载的底层内核与图形驱动基线为 **`v1.3` 系列**——以 **`yzddmr6/onepluspad-2pro-macos` `v1.3 / 2.1.0`** 驱动底座 + **Apple `xnu-12377.121.6`**（`Darwin 25.5.0` / `macOS 27.3.1 26C91`）+ **`TurnipMetal v1.3.0`（`GpuAbiVersion = 3`）** 为核心，结合小新 `TB378FC` 专属优化构建。

把苹果官方系统包直接装进 **联想小新 Pad Pro GT 13（`TB378FC` / `zhiyu`，骁龙 8 至尊版）**，与原厂安卓 16（ZUXOS `.169` / `.252` / `.278` / `.320`）双系统独立共存。支持在平板内直接下载/组装 macOS、自动备份原厂引导与分区表，并提供网页可视化引导界面与免刷试启动保护。

> [!IMPORTANT]
> **安装前必读**：
> 1. 仅限 **已解锁 Bootloader（BL）** 的联想小新 Pad Pro GT 13（`TB378FC`）。
> 2. **原厂安卓已默认开启全盘硬件加密**：首次通过「模式 A」划分 macOS 分区时，**必须清空安卓用户数据区（`userdata`）并在开机后由安卓自动重建**，请务必提前把微信聊天记录、照片和重要文件备份出平板！
> 3. **日常升级驱动 / 内核 / 自研工具（保留 macOS 所有软件与个人资料）**：请使用 **「模式 C（仅更新引导 · 保资料增量升级）」**，只需传输约 45 MiB 组件、无需重传 13 GB 系统，**macOS 个人数据、已装软件与安卓全部原封不动**。
> 4. 仅当 **苹果底层 macOS 大版本更新** 或需要彻底重装 `macOS` 系统盘时，才需要使用 **「模式 B（升级 macOS）」**（仍 100% 保留安卓数据与分区表）。

---

## 底层版本基线一览

| 组件层级 | 版本 / 标识 | 说明 |
| :--- | :--- | :--- |
| **底层驱动 / GPU 基线（金标）** | **`v1.3` 系列**（`TurnipMetal v1.3.0` / `GpuAbiVersion=3` + `onepluspad-2pro-macos v1.3 / 2.1.0`） | 完整 `Sm8750*` 原生驱动架构、Metal 图形与着色器编译、VPU 3.5 4K 10-bit 硬件视频解码 |
| **Apple XNU 内核 / 目标系统** | **`xnu-12377.121.6`**（`Darwin 25.5.0` / **`macOS 27.3.1 (26C91)`**） | 对应官方 `UniversalMac_27.3.1_26C91_Restore.ipsw`（`Mac17,11` / `mac17j`） |
| **安装器核心版本** | **`foxshuoInstaller v2.1.1`**（Public Release **`v17`**） | 跨平台桌面引导 + 平板内存盘就地组装 + 模式 A/B/C 事务状态机 |
| **安装器临时 Linux 内核** | **Mainline Linux `7.4`** | 基于 `yzddmr6/onepluspad-2pro-mainline`（`v1.0.2`）裁剪适配 TB378FC 53 模块 USB CDC-ACM 闭环 |
| **原厂安卓兼容版本** | **ZUXOS `2.0.10.169` / `.252` / `.278` / `.320`** | 支持高级选项一键实验性放行未收录新 OTA 版本（保留结构校验与免刷试启动） |

---

## 核心优化与完整功能清单

### 1. 小新 GT13（`TB378FC`）重点优化与专属特性
- **每台平板独立随机硬件身份 & Apple ID 完整可用（`v2.1.1 / v17` 新增）**：
  - 针对无 ESP 分区的 `boot_a` 架构，新增 `tablet_identity.py`，首次安装自动使用加密级随机数生成唯一且非占位的 **10 位系统序列号（`Serial`）、17 位主板序列号（`MLB`）、8 字节 `ECID`、本地单播 `Wi-Fi MAC` 与 V3 NVRAM `MLB`/`ROM`**，彻底解决占位 `ECID=1` / 无序列号导致 `apsd` 无法申请推送证书的问题；后续模式 B/C 升级自动从旧 `boot_a` 提取并保留原身份。经真机实测可正常签发 APNs 推送证书并 **登录 Apple ID**。
- **触控满血 GENI SE-DMA（9.6 MHz，SMMU CB3 硬件隔离）**：
  - `ZhiyuTouch`（`NT36526E`）全面启用 9.6 MHz SPI DMA 与 SMMU CB3 隔离（含异常自动回退保护），单次触控读取延迟由 `1376 us` 降至 **`149 us`（降低 89.2%）**，滑动、多指手势与窗口拖拽显著跟手，并支持双击亮屏与手写笔适配。
- **传感器自动旋屏全流程修复（`v17` 补全）**：
  - `firmware_extract.py` 兼容主线 Linux `7.4` 安装环境缺少下游 `soc0` 属性与 `persist` 缺省回落场景，稳定合成 `sm8750-sensors.pack`，配合 `Sm8750Sensors` 与 `sm8750-rotated` 实现开机即用的重力感应自动旋屏与光照检测。
- **`s2idle` 深睡防过夜耗电调优**：
  - 首次进入系统自动下发 `pmset` 深度省电配置（`powernap 0`、`ttyskeepawake 0`、`tcpkeepalive 0`），显著压低锁屏待机功耗；同时支持 `9.4A` 快充、限充与纯旁路供电。
- **`zhiyu-dsp v4.1` 杜比弹性低音实时音效引擎（原创 C++ 引擎）**：
  - 原生 arm64 用户态实时音频处理器（`apps/zhiyuDsp/zhiyu_dsp.cpp`），采用 LR4 `@ 280 Hz` 双频段分频 + 2-Band 独立压限 + Missing Fundamental 虚拟低音增强 + 高频轻度串扰消除，兼顾大响度、零破音与立体声层次，并支持静音自动休眠释放（安装开源免费 `BlackHole 2ch` 后即自动接管生效）。
- **Bento 极简圆角双系统启动选单（`stage0_bento_zhiyu`）**：
  - 零 UEFI 架构下直接运行在 `boot_a` Stage 0 的 `3504×2190` Retina 居中圆角双系统选单，局部区域刷新无闪烁，支持音量键无感切换 macOS / Android、电源键秒进。
- **三大自研桌面 / 系统配套工具**：
  - **`foxshuoControl.app`（菜单栏控制中心）**：一键切换 `60 / 90 / 120 / 144 Hz` 刷新率、锁旋屏、后置手电筒、旁路供电、软键盘开关与重启；
  - **`ErhaiTouchKeyboard`（防误弹软键盘）**：基于焦点输入框精确探测（仅输入场景弹出、不乱弹），支持锁屏界面触控输密码；
  - **`foxshuoCamera.app`**：支持前后双摄、后摄 `DW9807` 自动对焦及 `200 mA` 闪光灯/手电筒直控。
- **全自动零配置安装器（`foxshuoInstaller`）**：
  - 支持 macOS / Linux / Windows（Windows 免安装内置 Python），提供本机浏览器控制面板与命令行双入口，自动执行 **ADB / Fastboot / USB 串口三态识别**、苹果官方 `26C91` IPSW 在线拉取与 `AEA` 解密、全盘 `boot_a`/`boot_b`/`GPT` 强制备份、平板内存盘内无损组装、`apfsck` 全卷校验以及 **免刷 `fastboot boot` 试启动保护**；
  - **模式 C 保资料增量升级**：通过内存 `ram_tmpfs` 只读扫描现有 APFS 卷组装新版 `boot_a`，对 `macos` 与 `userdata` 分区 **0 字节写入**，仅传输 ~45 MiB 组件，约 1~2 分钟保留全部软件、账号与文件无损升级。

### 2. 完整硬件功能支持一览
- **图形与显示**：`TurnipMetal v1.3.0`（`GpuAbiVersion=3`）Metal 渲染、VPU 3.5 4K 10-bit 硬件解码、`Sm8750Dpu` 60/90/120/144 Hz 刷新率切换、背光控制（`Aw99706`）、重力自动旋屏。
- **网络与生态**：WCN7860 Wi-Fi 7（支持 WPA3-SAE H2E）、双向隔空投送（AirDrop）、AirPlay 1080p 防黑屏、蓝牙（含蓝牙键盘 `MTU=512` 修复）、可正常申请推送证书并登录 Apple ID。
- **输入、外设与影音**：`ZhiyuTouch`（GENI SE-DMA + 双击亮屏 + 手写笔）、Lenovo Pogo 磁吸键盘与触控板（含深睡唤醒恢复）、202 MHz SDR104 满血 TF 卡槽、USB-C 10Gbps 与外接 4K60 显示器、四扬声器 + `zhiyu-dsp v4.1`、前后双摄 + `DW9807` 自动对焦 + 200 mA 后置手电筒。
- **电源与平台**：`9.4A` 快充 / 限充 / 纯旁路供电、`pmset` `s2idle` 深睡优化、`ErhaiBootMailbox`、支持 `krunkit` / `libkrun` 轻量虚拟机组件。

---

## 一、快速上手：4 步完成全新双系统安装（模式 A）

### 第 1 步：准备安装包、电脑工具与平板 USB 调试
1. 从 GitHub Releases 下载并解压本发布包（含 `installer.img`、`installer/`、预编译驱动包与启动脚本）。
2. **在电脑上备好 `adb` 与 `fastboot`（Android Platform-Tools）**：
   - **macOS**：终端运行 `brew install android-platform-tools`（或解压官方 Platform-Tools 放入本安装包同级的 `platform-tools/` 目录）；首次使用系统若弹窗提示安装命令行开发者工具（含 `python3`），点安装即可。
   - **Windows**：下载 Google 官方 [SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools) 并解压出 `platform-tools` 文件夹放到本安装包同目录（无需手动配置环境变量）；若平板进入 Fastboot 后电脑设备管理器出现黄色感叹号（`Android`），请在设备管理器更新/安装 Android Bootloader Interface 驱动。
3. 在平板安卓端打开 USB 调试：
   - 进入 **设置 → 关于平板**，连续点击 **「ZUXOS 版本号 / 软件版本号」** 7 次，提示已进入开发者模式；
   - 返回 **设置 → 通用设置 → 开发者选项**，打开 **「USB 调试」**（如有「仅充电模式下允许 ADB 调试」建议同时打开）；
   - **关键插线位置**：用数据线插在平板 **电源键同侧的主 Type-C 口** 连上电脑，下拉平板通知栏把 USB 用途从「仅充电」切换为 **「传输文件（MTP）」**，屏幕弹出调试授权弹窗时勾选 **「一律允许使用这台计算机进行调试」** 并点确定。

### 第 2 步：双击打开图形控制面板
- **macOS / Linux**：直接双击目录里的 **`点我打开图形安装界面.command`**（或在终端进入该目录运行 `./install.sh --gui`）。若 macOS 提示“无法验证开发者”，右键该文件选「打开」，或在终端进入该目录执行一次 `xattr -cr . && chmod +x *.sh *.command`。
- **Windows**：直接双击 **`双击打开图形安装界面.bat`**（或运行 `install.cmd --gui`，内置免安装 Python，无需单独装环境）。

浏览器会自动打开本地控制面板（仅监听本机 `127.0.0.1`），界面正常识别环境后如下：

![图形安装控制面板：环境检查与模式选择](docs/images/gui-mode-select.jpg)

### 第 3 步：理解界面选项，按需选定开始
1. **选择安装方式（3 种模式对比）**：
   | 模式 | 适用场景 | 是否动安卓数据 | 是否动 macOS 系统与个人资料 | 传输耗时 |
   | :--- | :--- | :--- | :--- | :--- |
   | **模式 A · 全新双系统** | 首次把纯安卓平板刷成双系统 | **首次在加密安卓上分盘会清空安卓数据，请先备份** | 新建 macOS 空间（默认 `128 GiB`） | ~13 GB / 约 20 分钟 |
   | **模式 B · 升级 macOS** | 已有双系统，升级苹果 macOS 大版本或重装系统盘 | **完全不动** | **重写 macOS 系统盘**（会清空原 macOS 资料，请先备份） | ~13 GB / 约 15 分钟 |
   | **模式 C · 仅更新引导（日常推荐）** | 已有双系统，日常更新硬件驱动、内核、显卡、`foxshuoControl` 等自研组件 | **完全不动** | **完全不动（macOS 资料/软件/设置全保留）**，只更新 `boot_a` | **~45 MiB / 约 1 分钟** |

2. **下载原版 macOS `26C91` 系统包（模式 A / B 约 13.15 GB，模式 C 仅需 ~32 MiB 启动组件）**：
   - **不需要自己上网找第三方系统包或手动解包**：在控制面板下方的 **「macOS 26C91 系统包」** 卡片中，默认保存到 `~/.cache/foxshuo/apple`（也可点 **「选择目录…」** 换到空间大于 15 GB 的硬盘目录）。
   - **如果只是用模式 C 日常升级驱动/App**：**无需提前下载 13 GB 系统包**——安装时自动只拉取约 32 MiB 苹果启动校验组件（若本地已有 26C91 完整缓存则直接秒复用到零流量）。
   - **如果是首次刷机（模式 A）或大版本升级（模式 B）**：点击 **「下载 / 校验 macOS 26C91」**，安装器会直接从苹果官方服务器在线拉取原版系统组件与解密密钥并自动完成 SHA-256 校验；**支持断点续传**，随时可点「停止下载」暂停，下次接着下。建议提前下好再连接平板，刷机时不会重复下载。

3. **macOS 分区大小（仅模式 A）**：
   - 默认 **`128 GiB`**（256 GB 版平板建议留给 macOS 128 GiB、安卓约 82 GiB）；也可选 `64 / 96 / 160 GiB`，前提是不少于 `64 GiB` 且不超过系统探测出的安全上限。
   - **关于「允许清空已加密的 Android userdata」**：首次安装可先不用管，体检检测到原厂加密时，弹窗内会直接出现红色勾选框让你一步确认（或提前在容量卡底部开启）。

4. **底部两个安全开关怎么选**：
   - **「正式写入前先做只读体检（推荐开启）」**：保持**开启**。点开始后先检查硬件、槽位和容量，弹窗给你看清后再正式写入。
   - **「先免刷验证试启动，确认能进系统再固化引导（最稳防变砖）」**：
     - 安装器先把做好的系统封盘，并导出测试文件 `boot_a-pending.img`，暂停在写入引导前：
       - 若你在刷**自己新编或未经测试的未知引导**：可先按弹窗 3 步去 Fastboot 用 `fastboot boot` 临时试启动进桌面，确认能亮机后再回 Fastboot 开安装器点「固化引导」；
       - 若你刷的是**官方正式发布包**，直接点蓝色按钮 **「我已确认能进系统，固化引导」**（或者开始前就关闭这个开关，全程一步到位刷完）。

5. **点击「开始只读体检」**：
   - 如果平板当前在安卓桌面（ADB 在线）或 Fastboot，面板会**自动帮你重启进 Fastboot 并加载 `installer.img`**！
   - 若手动进入 Fastboot：关机状态下按住音量减插线进黑底黄字 Fastboot 界面即可。

### 第 4 步：对照平板画面等待完成，然后重启进入桌面

安装过程中，电脑网页端会实时显示整体百分比、当前步骤预计耗时、设备心跳及详细中文日志：

![安装进行中：实时百分比进度条、阶段耗时提示与详细日志](docs/images/gui-progress.jpg)

#### 各阶段平板屏幕真实画面对照表（切勿误判死机强关！）
| 所处阶段 | 平板屏幕会显示什么 | 该做什么 |
| :--- | :--- | :--- |
| **Fastboot 阶段** | 黑底黄字英文信息（`Android Fastboot / Product name - TB378FC`） | 等待电脑发送安装器镜像（约 10 秒） |
| **安装器串口就绪** | **左上角出现一只 Linux 小企鹅 + 一串黑底白字跑码文字（跑完后停在屏幕上不动）** | **这就是串口已就绪的正常画面！** 电脑网页右上角会变绿显示 `串口已就绪` |
| **传系统 & 平板内组装（10~15 分钟）** | 平板屏幕仍停在控制台文字或微微亮背光黑屏（**平板上无进度条属正常**） | **保持数据线连接不要动！** 只看电脑网页端百分比，其中 APFS 写入约 3~5 分钟、`apfsck` 全盘校验约 3~4 分钟 |
| **全部完成 100%** | 电脑网页显示绿色「全部完成」卡片 | 点击网页上的 **「一键重启平板」** 即可（或按下方物理按键步骤） |

#### 完成后的重启按键顺序 & 默认密码（非常重要！）
- **默认登录账号与密码**：
  - 用户名：**`zhiyu`**
  - 默认密码：**`zhiyu`**（进桌面后可在系统设置自行改密）
- **如果安装后手动退出安装器（未自动重启）**：
  1. 在小企鹅安装器界面**单按电源键不会重启**——必须同时长按 **「电源键 + 音量减」约 8 秒**直到屏幕黑掉彻底关机；
  2. 松手后再**长按电源键开机**；
  3. 屏幕先出现**黄色英文提示**时，**短按一下电源键**进入双系统选单；
  4. 用 **音量键** 切换选择 **macOS**（默认）或 **Android**。
  5. **首次切回刚被清空的安卓**：首次开机会在开机动画多停留 **1~2 分钟** 重建加密环境，属于正常现象，请耐心等进桌面。

---

## 二、日常保资料升级：4 步更新全部驱动 / 内核 / 软件（模式 C）

只要平板**已经通过模式 A 装过双系统**，且本次苹果底包版本仍是 `26C91`（仅更新本仓库的新驱动、显卡 `TurnipMetal`、触控固件、电源策略或 `foxshuoControl` 等），**不需要走会清数据的模式 B**，直接按下面流程走 **模式 C**：

> [!TIP]
> **为什么模式 C 能完全不丢 macOS 个人资料？**
> 本项目全部自研/移植驱动、内核 `KernelCollection`、设备树、无线固件及 `foxshuoControl` / `foxshuoCamera` / `ErhaiTouchKeyboard` / `zhiyu-dsp` 等全部封装在 `boot_a` 分区中；而你的 macOS 系统盘只存放苹果官方系统与个人软件数据。模式 C 仅以 **只读模式** 扫描现有系统 UUID 与动态库清单并重编新的 `boot_a`，对 `macos` 分区 **0 字节写入**。

### 操作步骤
1. **下载最新版发布包并打开图形面板**：
   - 解压新版发布包，双击 **`点我打开图形安装界面.command`**（macOS/Linux）或 **`双击打开图形安装界面.bat`**（Windows）。
2. **连接平板进入安装器**：
   - 在安卓开机打开 USB 调试并用主 Type-C 口（电源键同侧）连电脑；或开机进入黑色 Fastboot 界面连电脑（无需手动切系统）。
3. **选中「模式 C · 仅更新引导」并保持镜像路径留空**：
   - 点击第三张卡片 **「模式 C · 仅更新引导（保资料增量更新）」**；
   - 卡片下方的「引导镜像路径（可选）」**保持留空**，这样会自动执行平板端在线增量组装；
   - *仅当你手头已有现成匹配本机的 96 MiB `boot_a.img` 想十几秒直接覆盖时，才需要在下拉框或输入框里选用该 `.img` 文件。*
   - 安全开关：建议先勾选「正式写入前先做只读体检」体检一次（或直接取消只读体检、保持勾选「先免刷验证试启动」），点击开始并按弹窗输入确认。
4. **等待 ~1 分钟组装与免刷试启动固化**：
   - 安装器会自动拉起 `installer.img`（平板左上角出现小企鹅跑码），只备份原厂分区表与旧引导，然后仅传约 **45 MiB**（prebuilt 驱动包 + 32 MiB 苹果启动组件）到平板内存暂存区；
   - 几十秒组装完成后暂停在 **「已停在写入引导之前（安全）」** 并回传 `boot_a-pending.img`：
     - **严谨验证（推荐）**：关机（长按`电源+音量减` 8 秒）→ 音量减进 Fastboot → 电脑跑 `fastboot boot boot_a-pending.img` 直接试进新版 macOS，确认触屏/Wi-Fi/个人软件和资料全在后，重启再进 Fastboot 用 `fastboot boot installer.img` 连回网页，点 **「我已确认能进系统，固化引导」** 写入 `boot_a`；
     - **官方包快捷方式**：若刷的是已验证的官方正式包，确认前面无报错可直接点击按钮固化，重启即生效（原 macOS 里的所有 App、账号、文件、桌面设置全部原样保留）。

*命令行等价用法：`./install.sh --mode C`（Windows 用 `install.cmd --mode C`），不带 `--boot-image` 即默认走平板就地保资料增量组装。*

---

## 三、进入 macOS 桌面后建议做的两件事

1. **键鼠协同与滚轮优化**：
   - **Deskflow（跨屏共享键鼠与剪贴板，强烈推荐第一个装）**：<https://github.com/deskflow/deskflow/releases>
   - **Mos（外接鼠标滚轮顺滑）**：<https://mos.caldis.me>
2. **启用 `zhiyu-dsp v4.1` 杜比弹性低音音效**：
   - `zhiyu-dsp`（`/usr/local/bin/zhiyu-dsp`）和 `v4.1` 配置文件已预装在系统里，但需要免费开源虚拟声卡 **BlackHole 2ch** 接管输出；
   - 在 macOS 终端安装 `BlackHole 2ch`（如 `brew install blackhole-2ch` 或官方 pkg）后重启/注销重登即可自动生效。
3. **顶部菜单栏 `foxshuoControl` 提示**：
   - 软键盘默认为 **「仅锁屏弹出」**（桌面下点菜单栏键盘图标手动开关，锁屏界面手指一点就弹），切为 **「自动弹出」** 后仅在真正输入框弹出、不会随便点空白乱弹。

---

## 四、常见问题：如果安卓版本不在已支持列表怎么办？

安装器需要从你平板里现场提取 13 个原厂驱动固件（Wi-Fi、GPU、视频解码、触控、功放），目前已默认收录 **ZUXOS `2.0.10.169` / `.278` / `.320`**（及相同底层固件的相邻版本）。如果你刷机前平板已经升级到了更新的官方 OTA 版本：

1. **在图形控制面板里一键放行（推荐）**：
   - 打开安装界面顶部 **`高级选项 >`** → 勾选 **`「允许未收录的原厂固件版本（实验性）」`**，然后再点「开始只读体检」继续刷机。
   - **原理与安全性**：开启后不会因为新系统哈希不在旧白名单里而拦截，安装器仍会对提取出的固件做完整性结构校验（非空、ELF 头检查）；且安装过程有完整备份 + **免刷试启动（`fastboot boot`）** 保护，先试开机进桌面确认 Wi-Fi / 触控 / 画面都正常再固化引导，不会变砖。
   - 如果用命令行刷机，加上 `--allow-unlisted-firmware` 参数即可。
2. **如果试启动进 macOS 后发现个别硬件异常（或极少数大跨度 OTA 结构变更导致提取失败）**：
   - **只要能刷或保持官方原厂系统**：联系作者或提 Issue 时附上报错日志里的哈希，将新版本指纹追加进 `resources/firmware/tb378fc.toml` 白名单即可；若新版安卓底层芯片固件接口不兼容，需刷回已验证的官方 ZUXOS 版本（如 `.320`）。

---

## 五、让 AI 助手带你刷机

如果你想把本项目丢给你的 AI 助手（Antigravity / Claude / Codex / Gemini 等）让它手把手检查环境、指导你或帮你敲命令，请直接让它阅读仓库根目录的：
- **[`AGENT-INSTALL.md`](AGENT-INSTALL.md)**

---

## 上游借鉴与开源致谢

> **开源归属原则**：本项目**并非从零原创**的驱动工程，而是站在众多上游先驱与开源社区项目的基础上，针对 **联想小新 Pad Pro GT 13（`TB378FC` / `zhiyu`）** 完成板级适配、专属硬件调优、自研工具开发与一键安装器整合。所有文件级许可证与完整上游修订记录均以 [`NOTICE`](NOTICE) 为准。

| 上游项目 / 社区贡献者 | 借鉴与使用的核心内容 | 在本仓中的角色与说明 |
| :--- | :--- | :--- |
| **[yzddmr6/onepluspad-2pro-macos](https://github.com/yzddmr6/onepluspad-2pro-macos)** | **底层核心 `v1.3 / 2.1.0` 驱动与构建底座**（`Sm8750Wifi`、`Sm8750Power`、`Sm8750Dpu`、`Sm8750Video`、`Sm8750Camera`、`Sm8750UsbHost`/`Dwc3`、`Sm8750Thermal`、`Sm8750Policy`、`NativeUfs`、`ErhaiBootMailbox`、XNU 交叉编译工具链、安装器架构原型） | 本项目直接承继的核心 SM8750 macOS 底座；在此之上叠加 `TB378FC` 板级硬件适配、`tablet_identity` 随机身份、模式 C 增量升级与自研 App |
| **[yzddmr6/TurnipMetal](https://github.com/yzddmr6/TurnipMetal)** | **`TurnipMetal v1.3.0`**（`GpuAbiVersion=3`，pinned `59a4371f`）：Adreno 830 Metal 用户态驱动、AIR 着色器编译器、GPU 内核核心代码与表面像素布局（含 Mesa / LLVM / ArmSmmu4K） | 提供完整 Metal 3D 硬件加速基线（金标 `v1.3.0`） |
| **[yzddmr6/onepluspad-2pro-mainline](https://github.com/yzddmr6/onepluspad-2pro-mainline)** & **[linux-sm8750](https://github.com/yzddmr6/linux-sm8750)** | **Mainline Linux `7.4` 内核**（`erhai-v1.0.2`）、基础设备树、`socinfo` 与 `linux-apfs-rw` | 驱动平板端 `installer.img` 内存运行环境（裁剪适配 TB378FC 53 模块 USB 串口闭环） |
| **[yzddmr6/ErhaiStatus](https://github.com/yzddmr6/ErhaiStatus)** | 早期状态栏交互框架与开关思路参考 | 在此基础重写扩展为 `foxshuoControl.app` 菜单栏控制中心 |
| **[PickaxeHit/zhiyu-macos](https://github.com/PickaxeHit/zhiyu-macos)** & **[VoidDel/XiaoxinPad-Pro-GT13-macOS](https://github.com/VoidDel/XiaoxinPad-Pro-GT13-macOS)** | 小新 `TB378FC` 早期板级硬件参数参考、音量对数曲线（`OutputVolume.h`）、四扬声器随旋屏声道映射（`SpeakerRoute.h`）及 `Sm8750Torch` 闪光灯适配思路 | 为 TB378FC 板级参数校核、音频与手电筒驱动提供直接依据 |
| **[lenzhang/UniXNU-xiaomipad8pro](https://github.com/lenzhang/UniXNU-xiaomipad8pro)**（Leo Zhang）& **UniXNU 社区贡献者** | SM8750 原生驱动早期源头、`KernelCollection` 链接器、原厂触控/UFS/Adreno 830/Stage 0 选择器、`sm8750.dtsi`（`zenkernelsam/UniXNU_elden`）、UEFI/DarwinBoot 组件（`UniXNU/DarwinBoot`、`UniXNU/uefi-sheng`、`xuqian-git/UniXNU-erhai`、`linux0922/UniXNU-erhai`） | SM8750 macOS 移植生态与驱动架构源头，本仓保留完整 SPDX 与历史归属 |
| **[chenyuhao0628/legion-y700-gen4-macos](https://github.com/chenyuhao0628/legion-y700-gen4-macos)** | 触控双击亮屏方案、虚拟键盘 HID（`VirtualKbdHid`）、SDHC TF 卡驱动基础，以及 GENI SE-DMA 触控加速与限充/旁路供电设计思路 | 借鉴其设计思路并针对小新 `NT36526E` 面板、`SMMU CB3` 与 `9.4A` 充电链路重新适配 |
| **[Droid-VM/macOS-DroidVM](https://github.com/Droid-VM/macOS-DroidVM)** & **[apple-oss-distributions/xnu](https://github.com/apple-oss-distributions/xnu)** | Apple **`xnu-12377.121.6`** 内核源码及基础 ARM64 高通移植补丁序列 | 构成底层 XNU 内核运行基石 |
| **第三方开源组件与工具** | `Project Mu` / `Project-SunUEFI`、`apple-platform-rs`（`apple-codesign`）、`krunkit` / `libkrun`、`BlackHole 2ch`（虚拟声卡路由）、`Deskflow`（跨屏键鼠协同）、`blu-sharky`（UFS 基础代码） | 作为构建工具链、虚拟化组件或推荐生态软件协同使用 |

---

## 相关仓库与源码架构

- 安装器核心源码：`src/installer/foxshuo/`（纯 Python 标准库，无第三方运行时依赖；支持 macOS / Linux / Windows 共享同一事务状态机）
- 本地前端控制面板：`src/installer/foxshuo/gui.py` + `gui_static/`
- 硬件驱动与 macOS 源码：`drivers/`、`userland/`、`apps/`、`image/`
- 完整开源致谢与文件级许可证说明：[`NOTICE`](NOTICE) · [`LICENSE`](LICENSE)
- 相关项目：[xiaoxin-gt13-tb378fc-macos](https://github.com/liub33960-svg/xiaoxin-gt13-tb378fc-macos) · [onepluspad-2pro-macos（上游参考）](https://github.com/yzddmr6/onepluspad-2pro-macos) · [TurnipMetal](https://github.com/yzddmr6/TurnipMetal) · QQ 交流群 `1087327934`

许可协议见 `LICENSE` 与 `LICENSES/`。本公开仓库与发布包严格遵守合规红线，不含苹果系统文件与联想闭源固件。
