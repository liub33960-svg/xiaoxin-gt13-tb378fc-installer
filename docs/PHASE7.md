# Phase 7 进展与说明（上线收口：installer-build + Windows python-embed + 设备探测 + CI 对齐）

> 更新：2027-01-01 深夜　目录：`stage4/foxshuoInstaller_v2/`（未改动 `stage4/foxshuoInstaller/`、`voiddel_26c91/`、`原厂备份/`；未连接真机，无任何 fastboot 操作）
> 验证：`python3 -m unittest discover -s tests -p "test_*.py"` → **278 tests OK（1 skipped：本机无 PyYAML），约 107 s**；`python3 ci/compliance_check.py src resources ci pins installer-build` 在存在 `__pycache__` 时 PASS。
> 首次 CI 试跑请直接看 [`docs/GITHUB_CI_FIRST_RUN.md`](GITHUB_CI_FIRST_RUN.md)。

## 1. 两个拍板决策的落地

### 1.1 Windows：内置官方 `python-embed`，三端共用一套核心（不再重写 PS 编排）

- 新增 `pins/python-embed.lock.toml`：钉死官方 `python-3.12.7-embed-amd64.zip`（`size = 11,062,583`，`sha256 = 0d57bb6cb078b74d23dbfe91f77d6780d45bed328911609f1f7ee2ba1606bf44`，2027-01-01 从 python.org 实测；`pth = ["python312.zip", ".", "..\\installer"]`）。
- 新增 `ci/fetch-python-embed.sh [RELEASE_DIR]`：下载 → 按锁文件校验 size+SHA-256（不匹配立即删除归档并失败，不解包任何东西）→ 纯 Python zipfile 解包到 `RELEASE_DIR/python-embed/` → 写入 `python312._pth`（CRLF，指向 `..\installer`）。本机已实跑：校验通过，解包 21 MiB，`_pth` 内容正确。
- 新增 `ci/stage-release.sh [DIST] [RELEASE]`：组装最终用户发布包 —— `dist` 资产 + `install.sh` + `install.cmd` + `installer/foxshuo/*.py`（共用核心，剔除 `__pycache__`）+ `python-embed/` + `udev/70-foxshuo-tb378fc.rules`，随后断言发布包不变量并跑合规门禁。本机用夹具 dist 实跑：**64 files, 21.60 MiB, 0 violation**，PASS。
- `src/scripts/install.cmd`（CRLF，batch 依旧 ASCII-only）：
  - 新增函数 `Find-BundledPython`（找 `<release>\python-embed\python.exe`）、`Find-FoxshuoPkg`（找 `<release>\installer\foxshuo\__init__.py` 所在目录）、`Invoke-HostRun`（`-m foxshuo host-run --mode <M> --work-dir <dir> [--port COMx] [--boot-image f] [--debug]`，临时设置 `PYTHONPATH` / `PYTHONIOENCODING=utf-8` 并在 `finally` 还原）。
  - `Invoke-Real` 在 `fastboot boot installer.img` 成功后：若内置 Python + 核心包 + `--boot-image` 都有 → 直接走 `host-run`（与 macOS/Linux 完全同一套代码），完成后打印 Deskflow 指引并返回；否则退回原有“平板端手动操作”提示，并说明缺的是哪一项。
  - 新增 `--port` / `--boot-image` 参数解析与用法说明；自测新增 2 项（`python-embed host-run route present`、`COM port + boot image parsed`）。
  - 系统层仍**不要求安装 Python**（发布包自带运行时；`install.cmd` 中不会 `pip install` / `winget`）。
- `tests/check_install_cmd.py` 与 `tests/test_host_scripts.py` 同步升级：要求 `python-embed`、`host-run`、`Find-BundledPython/Find-FoxshuoPkg/Invoke-HostRun`、`--port/--boot-image`，且**禁止**把内置 Python 用于任何 flash 命令。
- `foxshuo_serial.ps1` 保留为轻量诊断客户端（帧层 + `hello/inspect/plan`），不再承担全流程编排。

### 1.2 跨重启固化：不做 `adopt`，直接复用模式 C

- `--no-flash-boot` 完成模式 A/B 的 GPT + store 后，用 `fastboot boot boot_a_new.img` 免刷验证；确认后**重新进入 `installer.img` 跑模式 C**（模式 C 绝不碰 GPT 与 `macos`，只校验备份并写 `boot_a`），或在同一会话里用 `host-run --flash-only` 收尾。协议与状态机不需要新增 `adopt`/持久化会话摘要（`docs/PHASE6.md` §5 缺口 6 由此关闭）。

## 2. `installer-build/`（TB378FC 专用 installer.img 构建）

新增文件全部纯 Python/标准库，无 Docker、无 mkbootimg、无 avbtool。**2027-01-02 真机实测后已从 boot v4 切换为 Android boot header v2**（真机 `fastboot boot` 一个 boot v4 镜像时，TB378FC 的 ABL 会强制加载磁盘上的原厂 `vendor_boot_a`+`init_boot_a` 并忽略镜像内 ramdisk，直接进入原厂 Android；独立内存安装器必须用自带独立 DTB 段的 boot v2）。

### 2.1 `installer-build/boot_v2.py` — Android boot v2 镜像 + vendor_boot DTB 提取

- `build_boot_v2(kernel, ramdisk, dtb, cmdline=…, os_version=0, addresses=DEFAULT_ADDRESSES)`：header 页（`ANDROID!`、`header_version=2`、`header_size=1660`、cmdline 512 B 字段、SHA-1 `id` 覆盖 kernel/ramdisk/second/recovery_dtbo/dtb、`dtb_size@1648`/`dtb_addr@1652`）+ kernel 页对齐 + ramdisk 页对齐 + **独立 DTB 段**（页对齐，不再拼到 kernel 末尾）。字段布局与上游 `tools/boot-hook.py::write_v2_boot` 一致。
- **加载地址改为不重叠（2027-01-02 第四次真机实测后修复）**：`DEFAULT_ADDRESSES = (0x00008000, 0x04000000, 0x00000100, 0x06000000)`（kernel / ramdisk / tags / dtb）。原厂 `vendor_boot_b.img` 头里的旧布局 `0x8000 / 0x1000000 / 0x1F00000` 是给 8.2 MiB vendor ramdisk 用的；我们的 `.278` Image 未压缩 36,456,960 B（arm64 Image 头 `image_size=37,093,376` B，含 BSS 尾），在 `0x8000` 起占 `[0x00008000, 0x02368000)`，直接穿过 `0x01000000` 的 ramdisk 与 `0x01F00000` 的 DTB —— 三段在 RAM 里互相覆盖，内核还没跑起来就被踩碎（Lenovo Logo 卡死、pstore 无任何记录）。新布局实测跨度：kernel `[0x00008000, 0x02368000)`（gzip 镜像 14,533,400 B，解压后 footprint 37,093,376 B）、ramdisk `[0x04000000, 0x05123082)`（17,969,282 B）、dtb `[0x06000000, 0x0607c58c)`（509,324 B），互不接触且距 64/96 MiB 边界留有余量（若 ABL 给地址加 base，非重叠关系保持不变）。
- `kernel_payload_info(kernel)`：识别 plain 与 gzip 的 arm64 Image，读取 `image_size@0x10`（`MAX_KERNEL_FOOTPRINT=512 MiB` 防脏头；`image_size` 可大于文件长度，如原厂 37,093,376 > 36,456,960），gzip 内核按解压后长度与 `image_size` 的较大值计算 footprint；gzip 损坏、头部截断或 `image_size` 不合理抛 `BootV2Error`。
- `check_load_layout(addresses, kernel_size, ramdisk_size, dtb_size)`：`build_boot_v2()` 写入 header 前强制校验 `[kernel_addr, +kernel_footprint)`、`[ramdisk_addr, +len(ramdisk))`、`[dtb_addr, +len(dtb))`（gzip 内核用解压后的 footprint）两两不重叠，重叠直接抛 `BootV2Error` 并列出三段十六进制区间。`verify_installer()` 对成品镜像再校验一次同一布局。
- `parse_boot_v2(data, verify_id=…)`：解析 header/各段偏移与字节，校验 `header_version==2`、`header_size==1660`、无 second、`id` SHA-1；遇到 v4 明确报错（指出 v4 会让 ABL 回退原厂 vendor_boot）。
- `parse_vendor_boot(data)`：纯 Python 解析 `vendor_boot` v3/v4（`VNDRBOOT`，page 4096，header 2112/2128，提取 cmdline/vendor_ramdisk/dtb 段偏移）。
- `extract_dtb_from_vendor_boot(data, socs=TB378FC_SOCS)`：遍历 dtb 段内串联的 FDT（本机 `vendor_boot_b.img` 有 15 棵：Kera/Sun/SunP/Tuna），按根节点 `qcom,msm-id` 选出 TB378FC 的 **SunP** 树（`[639,65536]`，`compatible=["qcom,sunp"]`），再用 `list_socs()` 把根 `qcom,msm-id` 改写为上游 `boards/zhiyu/board.toml [boot] socs` 的四组 `[[639,65536],[639,131072],[16777855,65536],[16777855,131072]]`（同 `boot-hook.py::list_socs`，ABL 才能在任意 TB378FC SoC 修订上接受这棵树）。本机实测：选中 index 7 `Qualcomm Technologies, Inc. SunP SoC`，归一化后 509,324 B。


### 2.1c GKI vendor 模块（2027-01-02 真机第二次实测后新增，点亮 `/dev/ttyGS0`）

- 真机 `fastboot boot installer.img`（boot v2 + `tb378fc.dtb`）不再回退原厂 Android，但停在 Lenovo Logo 且无 `/dev/cu.usbmodem*`。根因：`.278` GKI 内核内建 `USB_CONFIGFS_ACM`，但 UDC 驱动 `dwc3-msm.ko`（及 clock/PHY/regulator/interconnect/IOMMU 依赖）只在 `vendor_boot_b.img` 的 vendor ramdisk（322 个模块，`lib/modules`）。
- 新增 `ci/extract-vendor-modules.py`：解析 `VNDRBOOT` → legacy LZ4 解 vendor ramdisk（优先 `lz4` CLI，内置纯 Python legacy 解码器兜底）→ newc cpio → 从 `vendor_boot_b.img` 的 SunP DTB 走 USB provider 图（`clocks/resets/power-domains/phys/usb-phy/hwlocks/extcon/interconnects/interrupts-extended/pinctrl-*/*-supply` 含 `depends-on-supply` + 祖先 provider + SoC base：`qcom,aoss-qmp`/`qcom,cmd-db`/`qcom,smem`/`qcom,sun-tlmm`/`qcom,qti-pmic-glink`，以及诊断用 `qcom,ramoops`），用模块 `of:` alias（+ `qcom,gdsc`→`gdsc-regulator`、`qcom,rpmh-{vrm,arc}-regulator`→`rpmh-regulator` 覆盖）匹配；再按 stock `modules.dep` **及 `modules.softdep` 的 `pre:` 边**（`smem`→`qcom_hwspinlock`、`dwc3-msm`→`phy-generic`、`pinctrl-msm`→`qcom-pdc`等；`phy-msm-snps-hs` 不在该 vendor ramdisk 中则忽略）和 DT supplier 边（`qti_pmic_glink`→`qcom-ipcc`）求闭包，并固定加入 pstore 桥接模块 `qcom_dynamic_ramoops` → **57 个 `.ko`**（4,512,568 B）：原 53 个 + `qcom_hwspinlock` + `qcom-ipcc` + `phy-generic` + `qcom_dynamic_ramoops`。拓扑序（`qcom_dynamic_ramoops` 置首）写入 `modules.load`，另写 `MODULES.json`（含 `diagnostic_modules`/`ordering_pre`）+ `SHA256SUMS` 与确定性 `tb378fc-vendor-modules.tar.zst`（730,842 B，sha256 `f5de9ca1…`）。`--all` 可改为全部 322 个模块（30.5 MB 原始）作兜底，同样遵守 softdep/DT 排序。脚本拒绝把 `.ko` 写到仓库 `out/` 之外。
- `installer-build/build_installer.py`：`--modules DIR` 要求至少 1 个 `.ko`，校验并搬运 `modules.load` 到 `/lib/modules/`，`build.json` 记录 `rootfs.modules` 与 `rootfs.modules_load`。`installer-build/init`：优先按 `modules.load` 逐条 `insmod`（每条结果写 `/dev/kmsg`、失败不退出），否则 24 轮 multi-pass；加载后打印 `/sys/class/udc` 到 kmsg。`ci/build-installer.sh` 传 `--modules`（默认采用 `out/vendor-modules`）；`ci/fetch-installer-inputs.sh` 支持 `VENDOR_MODULES_URL`/`VENDOR_MODULES_SHA256`（解包 + 内层 `SHA256SUMS` 校验 → `INSTALLER_MODULES_DIR`）或本地 `INSTALLER_MODULES_DIR`；`prebuilt.yml` 的 `build-installer` 透传这两个变量。
- 关键数据事实：`boot_b.img` 的内核与 `boot_a_278.img` 逐字节相同（36,456,960 B，`2238e47a…`）；`vendor_boot_b.img` 322 个模块 vermagic 均为 `6.6.82-android15-8-maybe-dirty-4k`，但 `CONFIG_MODVERSIONS=y` 下 `same_magic()` 跳过版本串，`module_layout` CRC `0x4e276f37` 与内核一致、选定集合符号 CRC 全部可由内核/集合内模块解析（0 未解析）→ 可直接 insmod。`vendor_b.img`（ext2，ZUXOS .169）不含任何 `.ko`；`init_boot_b.img` 仅有通用 init/snapuserd。

### 2.1b `installer-build/boot_v4.py` — Android boot v4（仅保留用于解析原厂 `boot_a_278.img`）

- `build_prefix(kernel, ramdisk, cmdline=…, os_version=0, page_size=4096, signature_size=0)`：header 页（1584 B 头，`header_version=4`，`cmdline` 1536 B）+ kernel 页对齐 + ramdisk 页对齐。
- `attach_signature(prefix, vbmeta)`：追加 4 页（16 KiB）boot signature vbmeta（零填充）。
- `parse_boot_v4(data)`：解析 header 字段与 kernel/ramdisk/boot signature 切片。
  - **与原厂 `boot_a_278.img` 实测对齐**：原厂 header 的 `signature_size` 字段为 0，但文件里仍跟着一个 16 KiB 已签名 vbmeta（`0x22c6000..0x22ca000`，AVB footer 的哈希描述符 `image_size=0x22ca000` 覆盖它）。为与原厂 bootloader 行为一致，生成时 `signature_size` 默认也写 0；解析器对 `signature_size==0` 且随后出现 `AVB0` 魔数的情况做隐式识别（`signature_implicit=True`）。
- `is_arm64_image(blob)`：检查 ARM64 Image 头部 `0x38` 处 `ARM\x64` 魔数。

### 2.2 `installer-build/build_installer.py` — ramdisk + installer.img

- **内核/DTB 注入契约**（都不入库）：
  - kernel：`--kernel FILE` / env `TB378FC_KERNEL`（plain 或 gzip，自动解压并校验 `ARM\x64`）；或 `--stock-boot-a FILE`（hybrid 路线，从原厂 boot v4 镜像里取 kernel，忽略其 ramdisk）。
  - dtb：`--dtb FILE` / env `TB378FC_DTB`（校验 `d00dfeed` 魔数）；或 `--vendor-boot FILE` / env `TB378FC_VENDOR_BOOT`（自动从原厂 vendor_boot 提取 SunP DTB 并归一化 `qcom,msm-id`；把 VNDRBOOT 镜像误传给 `--dtb` 会得到明确指引）。默认 `--dtb-mode embed` 把 DTB 放进 boot v2 的独立 `dtb` 段并记录 `dtb_offset`；`--dtb-mode none` 省略该段（仅实验）；确需无 DTB 实验时须显式 `--allow-no-dtb`。优先级：`--dtb`/`TB378FC_DTB` > `--vendor-boot`/`TB378FC_VENDOR_BOOT` > `--allow-no-dtb`。
  - 独立提取命令（无需 sysroot，不写死任何路径）：`python3 installer-build/build_installer.py --extract-dtb-from-vendor-boot <vendor_boot.img> --dtb-out <out.dtb>` → 写出归一化 DTB + 同名 `.json` 元数据（选中 index/model/源 msm-id/归一化 msm-id/sha256）。**任何原厂镜像/DTB 都不入库**。
  - **缺失时报错明确**：没有 kernel 时一次性列出 `--kernel`、`TB378FC_KERNEL`、`--stock-boot-a`、`--dtb`、`TB378FC_DTB`、`--vendor-boot`、`TB378FC_VENDOR_BOOT` 及提取命令；把 boot 镜像误传给 `--kernel` 也会得到同样指引。
- **ramdisk 内容**（`stage_rootfs`）：`/bin/busybox` + 约 70 个 applet 链接、`/usr/bin/python3.12` + 标准库（剔除 `test/idlelib/tkinter/unittest/venv/...`，忽略 `__pycache__`）、`/usr/sbin/{e2fsck,resize2fs,debugfs}` 与 `resize.f2fs`、`/lib/aarch64-linux-gnu/*.so*`（解引用为实体文件）与 `ld-linux-aarch64.so.1` 链接、`/lib/modules/*.ko`（可选）、`/opt/foxshuo/src/foxshuo`（整个包）、`/opt/foxshuo/prebuilt.sha256`、`/opt/foxshuo/release.json`、`/etc/{hosts,passwd,group,nsswitch.conf}`、`/init`。缺工具时报告缺哪些工具 + 对应的 Ubuntu 包名（`busybox-static python3.12-minimal e2fsprogs f2fs-tools`）。
- **initramfs**：确定性 newc cpio（排序、mtime=0、uid/gid=0）→ `gzip.compress(level=9, mtime=0)`。
- **镜像合成与签名**：`build_boot_image()` 先对 plain arm64 Image 做**确定性 gzip**（`gzip.compress(kernel, 9, mtime=0)`，同上游 `tools/installer-build`；ABL 的 boot v2 加载器会解压 gzip 内核；`.278` 内核 36,456,960 B → 14,533,400 B）→ `boot_v2.build_boot_v2(kernel_gz, initramfs, dtb_section, cmdline=…, addresses=DEFAULT_ADDRESSES)` 生成 v2 payload（v2 没有 4 页 boot signature；超长/重叠由 `boot_v2` 拒绝）→ `boot_pack.avb_add_hash_footer(payload, partition_size=boot_bytes, partition_name="boot", ...)`（纯 Python RSA-4096 / `SHA256_RSA4096`）→ 重新 `verify_installer()` 自检（AVB 校验、`parse_boot_v2(verify_id=True)`、header_version=2/header_size=1660、kernel 必须是 gzip 且解压后为 arm64 Image 且**不含追加 DTB**、解压后 `image_size` 与 ramdisk/dtb 地址不重叠、dtb 段以 `d00dfeed` 开头、ramdisk 为 gzip、**解压 initramfs 查找嵌入的 PREBUILT-SHA256SUMS**、`<= 96 MiB` 硬上限）。超预算时报错会列出 header/kernel(gzip+原始)/ramdisk/dtb 段各项字节数与预算对比。
- 预算与产物：`installer.img` 恰为 `boot_bytes`（默认 100,663,296 B = 96.00 MiB），同时写出 `build.json`（`boot_header="android-v2"`、`boot_header_size=1660`、各段 sha256/字节数、kernel/dtb 来源、`kernel_packed="gzip"`、`kernel_gz_bytes`/`kernel_footprint_bytes`、`dtb_section_bytes`/`dtb_offset`、load addresses（新不重叠布局）、cmdline、payload 字节数、嵌入 SUMS 的 sha256；**不写构建机绝对路径**，避免触发合规 BUILD-PATH）。同输入二次构建逐字节一致（有测试）。
- **原厂 `.278` GKI 内核实测核对（从 `boot_a_278.img` 内嵌 IKCONFIG 解出）**：`CONFIG_BLK_DEV_INITRD=y`/`CONFIG_RD_GZIP=y`（`rdinit=/init` 可拉起 gzip initramfs）；`CONFIG_USB_CONFIGFS=y` + `CONFIG_USB_CONFIGFS_ACM=y` + `CONFIG_USB_F_ACM=y` + `CONFIG_USB_LIBCOMPOSITE=y`（configfs CDC-ACM gadget 编进内核）；**`CONFIG_DEVTMPFS=n`、`CONFIG_VT=n`、`CONFIG_FB=n`**（无 devtmpfs/无 tty0，`/dev` 需自己建、console 用 `ttynull`）；`CONFIG_USB_DWC3_QCOM=y` 只匹配 `qcom,dwc3`，而原厂 DTB 里 USB 节点 compatible 是 `qcom,dwc-usb3-msm`（驱动是 vendor_boot 的 `dwc3-msm.ko` 模块，且依赖 gcc-sun/clk-rpmh/rpmh-regulator/phy-msm-*-eusb2 等 vendor 模块）→ boot v2 启动后若未带入这些模块 `/sys/class/udc` 可能为空，需真机确认；`--modules DIR` 已可随 initramfs 带入 `.ko`，init 会多轮 `insmod` 解决顺序依赖。
- 本机实测（合成 sysroot + 合成 arm64 kernel + 合成 DTB + 夹具 SUMS）：hybrid 路线 `--stock-boot-a` 可取 kernel；`installer.img` = 96.00 MiB、AVB 校验通过、boot v2 解析/`id` 校验通过、initramfs 内 foxshuo 模块齐全；`--vendor-boot` / `--extract-dtb-from-vendor-boot` 在真实 `原厂备份/vendor_boot_b.img` 上实测选出 SunP DTB（509,324 B，sha256 `0a02660e…`）；单测 44 项（含 GKI vendor 模块打包 `--modules`/`modules.load`、`ci/extract-vendor-modules.py` 的 10 项，以及地址重叠拦截 / gzip 内核往返 / 成品镜像重叠校验 5 项新增）。真机尺寸核算（原厂 `.278` 内核 + 17,969,282 B initramfs + 509,324 B DTB）：新布局 payload 由 54,947,840 B 降到 33,026,048 B（kernel gzip 14,536,704 页对齐 + ramdisk 17,973,248 + dtb 512,000 + header 4,096）。

### 2.3 `installer-build/init`（busybox ash，PID 1）

- 挂载 proc/sys；`devtmpfs` 挂载失败（原厂 GKI `CONFIG_DEVTMPFS=n`）时退回 `tmpfs /dev` 并 `mknod` 建 console/null/zero/full/random/urandom/kmsg/tty/ptmx；`/sys/class/tty/ttyGS0/dev` 出现后用 `mknod` 建 `/dev/ttyGS0`；`/sys/class/pmsg/*/dev` 出现后建 `/dev/pmsg0`。启动时把 `/proc/cmdline`、`/proc/version` 打到 kmsg。
- 如有 `/lib/modules/modules.load`（`ci/extract-vendor-modules.py` 生成的依赖优先序）：按顺序逐条 `insmod`，**捕获每条内核 stderr/rc**（`insmod X: ok` / `failed rc=N: <err>` / `missing`）写入日志，失败不退出；无 `modules.load` 时退回最多 24 轮 multi-pass `insmod`。
- **启动诊断与 pstore 留痕（2027-01-02 真机第三次实测后新增）**：`qcom_dynamic_ramoops.ko`（`modules.load` 第一位）把 DT 的 `qcom,ramoops` 桥接为内置 `ramoops` 平台设备，`PSTORE_RAM/PSTORE_CONSOLE/PSTORE_PMSG=y` 因而注册 `/sys/fs/pstore` 与 `/dev/pmsg0`（原厂 4 MiB 保留区 `0xc2000000`：console 2 MiB + pmsg 2 MiB；DT 无 `record-size` 故无独立 dmesg oops record，panic 走 console zone）。`init` 的 `say()` 在 pmsg 就绪后把启动日志同时写 `/dev/kmsg` 与 `/dev/pmsg0`（此前日志先入 shell backlog，节点就绪后一次回放）；写新记录前先把 `/sys/fs/pstore/*` 上次启动内容快照到 `/run/prev-pstore-*` 并记大小。随后记录 `/sys/class/udc` 列表与每个 UDC 的 `state`、extcon `state`、`usb_role/*/role`、挂 debugfs 读 `/sys/kernel/debug/devices_deferred`，并过滤 `dmesg` 的 USB/SoC 相关行（≤120 行，单行截 200 字符）。暖重启回已 root 的 Android/GSI 后可 `cat /sys/fs/pstore/pmsg-ramoops-0` / `console-ramoops-0`（Android 侧若未加载 `qcom_dynamic_ramoops.ko`，root shell `insmod` 其 vendor/vendor_dlkm 副本即可）。
- **USB CDC-ACM gadget**：configfs 建 `usb_gadget/foxshuo`（`idVendor=0x18d1`、`idProduct=0x4ee7` 可被环境变量覆盖，serial `TB378FC0000`）、`functions/acm.usb0` 绑到配置；先等 UDC 出现（最长 ~10 s，优先选名字含 `a600000` 的 `a600000.dwc3`，与 vendor_boot bootconfig 一致，否则取第一个）再写 `/sys/class/udc/.../UDC` → 等 `/dev/ttyGS0`（最长约 10 s，含 mknod 兜底）。
- **设备探测**：`python3 -m foxshuo device-probe --env-file /run/board.env`，失败时把问题逐行打到 `/dev/kmsg`，但不中断（只要 DISK/BOOT_A 齐全就继续）；两者缺失则 `die` 打印缺失项并等待/落入救援 shell。
- **拉事务代理**：`exec python3 -m foxshuo agent-serve --disk $DISK --boot-a $BOOT_A [--boot-b …] [--userdata-node …] [--serial …] --product TB378FC`；stdin/stdout 绑同一个 `/dev/ttyGS0` fd（`exec 3<>`），**stderr 只去 `/dev/kmsg`，绝不与 FSW1 线缆混流**。
- 脚本中没有任何 `fastboot`/`dd`/`mkfs`（测试断言）。

## 3. 设备侧只读探测（`lp.py` + `device_probe.py` + CLI `device-probe`）

- `lp.py`：纯 Python 解析 Android dynamic-partition（super）LP 元数据 —— 几何结构校验（魔数/结构大小/校验和）、元数据头（magic `0PLA`、major 10、头/表校验和、四张表描述符）、分区/区段/块设备表；`find_metadata()` 在前 1 MiB 内扫描定位并验证，`partition_extents("vendor_a")` 返回字节区间（线性区段；非线性和非 super 源给明确错误）。不依赖 `lpdump`/`lptools`。
- `device_probe.py`：**只读**定位 `DISK / BOOT_A / BOOT_B / USERDATA_NODE / MODEM_IMAGE / VENDOR_IMAGE`：
  - 候选来源 `/dev/block/by-name/<name>`（Android 风格）与 `/dev/disk/by-partlabel/<name>`（Linux 风格）；`modem_a|modem`；`vendor_a|vendor`。
  - 整盘 `DISK`：优先 sysfs `/sys/class/block/<part>` → `.../block/<disk>/<part>` 取父盘；无 sysfs 时按命名去分区后缀（`sda18→sda`、`mmcblk0p5→mmcblk0`、`nvme0n1p3→nvme0n1`、`loop0p1→loop0`）。
  - `vendor_a` 不是独立分区时：读 `super` 头部 → `lp.partition_extents("vendor_a")`（回退 `vendor`）→ 记录 `VENDOR_SOURCE=super:vendor_a`、`VENDOR_OFFSET`、`VENDOR_SIZE`；`--attach-loop` 时用 `losetup --find --show --read-only --offset … --sizelimit …` 暴露成只读 loop 设备，写入 `VENDOR_IMAGE`。多个区段/挂载失败/元数据损坏都有逐条清晰报错。
  - `--env-file` 写 shell 可 source 的 `KEY=value`（`shlex.quote` 转义）；CLI 退出码：全部必需项齐全 0，否则 1（仍会写出 env 文件，供 init 打印）。`--json` 输出结构化结果。
- 接线：`init` 已调用该子命令；`device-probe` 已注册进 `foxshuo` CLI。
- 测试 `tests/test_device_probe.py`（14 项）：自造 super 镜像（合法/坏校验和/非线型/跨块设备/多区段/空分区/回退名）、节点发现与整盘推导（含 sysfs symlink 夹具）、`--attach-loop` 命令参数与失败报错、缺失项清单、CLI 输出/退出码/env 转义。

## 4. 三端传输层补充（Windows COM）

- `transport.py` 改为 `termios/tty/grp` 可选导入（Windows 可 import），新增：`windows_ports()`（读注册表 `HKLM\HARDWARE\DEVICEMAP\SERIALCOMM`，非 Windows 返回 `[]`）、`port_name()`（`COM7 → \\.\COM7`）、`windows_dcb()`（28 字节 DCB，8N1 + DTR/RTS，无流控）、`windows_commtimeouts()`（20 字节）、`WindowsSerialPort`（仅 ctypes+kernel32：`CreateFileW/SetupComm/SetCommState/SetCommTimeouts/PurgeComm/ReadFile/WriteFile/CloseHandle`；读循环按 deadline 超时、写循环处理部分写）、`_open_serial()` 按平台分发、`wait_for_port()` 在 Windows 下直接接受 `COMx` 名称。
- 仍零第三方依赖（无 pyserial）；`tests/test_transport.py` 新增 `WindowsComTests` 6 项（DCB/COMMTIMEOUTS 字节布局、`port_name`、COM 名接受、内核 32 调用清单、平台分发）。**未在真实 Windows 上运行过**（本机无 Windows/PowerShell）。

## 5. CI 对齐与文档

- `ci/build-installer.sh` 重写：改为调用 `installer-build/build_installer.py`（`--sysroot/--kernel 或 --stock-boot-a/--dtb 或 --vendor-boot/--prebuilt-sums/--out/--version/--kernel-source`），并校验 `build.json.boot_header == "android-v2"` 与 dtb 段非空，先算 `prebuilt.sha256`，再按 hybrid/mainline 组装参数；校验 `installer.img` 存在、`<= 96 MiB`、`build.json.embedded_sums_sha256` 与 `prebuilt.sha256` 一致（不再用“SUMS 原文出现在镜像里”这种对 gzip ramdisk 失效的检查）；追加 `installer.img` 到 `PREBUILT-SHA256SUMS`，复制 `installer-build.json`，最后跑合规与 selfcheck。
- 新增 `ci/fetch-installer-sysroot.sh`：CI 上 `dpkg --add-architecture arm64` + ports 源 + `apt-get download` 解析 busybox-static/python3.12-minimal/e2fsprogs/f2fs-tools/libssl3t64 等依赖闭包 → `dpkg-deb -x` 到 `out/installer-sysroot` → 裁剪 docs/man/locale → 校验六个必需工具存在；可用 `INSTALLER_SYSROOT` 复用预置 sysroot。
- 新增 `ci/fetch-installer-inputs.sh`：从 `INSTALLER_KERNEL_URL` / `STOCK_BOOT_A_URL` / `INSTALLER_DTB_URL`（本地路径或 URL）+ 可选 `*_SHA256` 拉取私有输入到 `out/installer-inputs`，并支持 `INSTALLER_VENDOR_BOOT_URL`（导出 `INSTALLER_VENDOR_BOOT`；未给 `INSTALLER_DTB_URL` 时顺带提取归一化 DTB 并导出 `INSTALLER_DTB`）；向 `$GITHUB_ENV` 导出 `INSTALLER_KERNEL_IMAGE` / `STOCK_BOOT_A` / `INSTALLER_DTB`。
- `.github/workflows/prebuilt.yml`：`build-installer` 增加“拉取私有输入”步骤（secrets/vars 注入）与 `INSTALLER_KERNEL` 变量；新增 `stage-release` 作业（下载 `release-dist` → `ci/stage-release.sh` → 上传 `release-bundle`）；`release` 改为依赖 `stage-release` 并发布 `release-bundle`。YAML 已用 Ruby 解析校验。
- `.github/workflows/installer.yml`：`bash -n` 覆盖全部新脚本；源树合规范围扩为 `resources ci pins installer-build src`。
- 跨重启固化（原 PHASE6 缺口 6）按拍板直接复用模式 C，见 §1.2。

## 6. 本轮新增/修改文件

```
installer-build/boot_v4.py                 Android boot v4 头/镜像（纯 Python）
installer-build/build_installer.py         ramdisk 组装 + initramfs + boot v4 + AVB + 自检
installer-build/init                       ramdisk /init（gadget → probe → agent-serve）
pins/python-embed.lock.toml                官方 python-3.12.7-embed-amd64 锁（size+sha256+pth）
ci/fetch-python-embed.sh                   下载→校验→解包→写 ._pth
ci/stage-release.sh                        发布包组装（入口+核心+python-embed+合规）
ci/fetch-installer-sysroot.sh              Ubuntu arm64 sysroot（apt ports）
ci/fetch-installer-inputs.sh               私有 kernel/DTB/stock boot_a 拉取与导出
ci/build-installer.sh                      改为调用 installer-build/ + 新校验
src/installer/foxshuo/lp.py                super LP 元数据解析
src/installer/foxshuo/device_probe.py       设备节点只读探测 + losetup 映射
src/installer/foxshuo/transport.py         Windows COM（ctypes/kernel32）+ 可选 termios
src/installer/foxshuo/boot_pack.py         avb_make_vbmeta / avb_verify_vbmeta 抽取
src/installer/foxshuo/cli.py               + device-probe 子命令
src/scripts/install.cmd                    python-embed → host-run 路由 + --port/--boot-image
.github/workflows/{prebuilt,installer}.yml CI 对齐
tests/test_installer_build.py              21 项
tests/test_device_probe.py                 14 项
tests/{test_transport,test_ci_tools,test_host_scripts}.py  Windows COM / python-embed / install.cmd 更新
docs/GITHUB_CI_FIRST_RUN.md                《GitHub 首次 CI 试跑清单》
docs/PHASE7.md                             本文
```

## 7. 如实说明：仍未完成 / 未验证

1. **`installer-build` 未在真实 Linux/设备上跑过**：本机是 macOS，ramdisk 是用合成 sysroot 验证的；`init` 的 configfs gadget 路径、`/dev/ttyGS0` 节点名、`resize.f2fs` 在 Ubuntu 24.04 包里的确切路径（脚本接受 `usr/sbin|sbin|usr/bin` 三个候选）都要以首次 CI 真包和真机 `fastboot boot` 为准。
2. **TB378FC 的 Linux 内核与 DTB 仍不在本机**：需要你在私有存储准备 `STOCK_BOOT_A_URL`（hybrid）或 `INSTALLER_KERNEL_URL + INSTALLER_DTB_URL`（mainline）；`hybrid` 路线里原厂 Android 内核是否把我们的 `/init` 当 first-stage 启动、是否认 `rdinit=`，只有真机能回答。
3. **Windows 端未实跑**：`install.cmd` 的 python-embed 路由、`WindowsSerialPort` 只做了静态/字节布局/分发测试；需要在真实 Windows 上跑 `install.cmd --self-test` 与一次 `host-run --dry-run`（串口驱动、`COM` 枚举、`python312._pth` 路径都待实测）。
4. **`ci/fetch-installer-sysroot.sh` 未在 ubuntu runner 实跑**：apt arm64 源 + 依赖闭包解析是最可能在首次 CI 里需要微调的步骤（清单里已列为观察点）。
5. **设备侧固件提取仍手动触发**：`init` 只把 `MODEM_IMAGE / VENDOR_SOURCE / VENDOR_OFFSET / VENDOR_SIZE` 放进 `/run/board.env`，还没有把 `extract_firmware()` 接成 agent 的一个 op（写入 Project 卷也未接）；`vendor_a` 用 loop 映射需要内核启用 loop 模块，`init` 目前没自动 `--attach-loop`。
6. **`build-prebuilt.sh` 依赖的上游 `tools/build` 产物路径仍按上游原样假设**（`builder/out/k27/kernel.macho`、`native-kexts`、`graphics/...`），合并上游目录后的第一次 CI 才是检验点。

## 8. 复核后收口补丁（tty raw / host-tools 作业 / 发布仓库组装）

> 2027-01-01 深夜补丁。未改 `stage4/foxshuoInstaller/`、`voiddel_26c91/`、`原厂备份/`；未连接真机、无任何 fastboot 操作。

### 8.1 `/dev/ttyGS0` 串口 raw 模式（真机必踩）

- 问题：`installer-build/init` 把 `/dev/ttyGS0` 的 fd 3 重定向给 `agent-serve`，但 Linux CDC-ACM 默认行规程 `ECHO/ICANON/ISIG/ICRNL/OPOST` 会回显输入、改写 `\n→\r\n`、把 `0x03` 变 SIGINT，FSW1 二进制帧必坏。
- 修复：
  - `transport.raw_tty(*fds)` 上下文管理器：`isatty` 且**不是 pty 主端**（Linux `ttyname` 以 `/dev/pts/ptmx` 结尾；macOS pty 主端 `ttyname` 抛 errno 34）时用 `tty.setraw(fd, TCSANOW)`（绝不清输入缓冲，避免吞掉主机抢发的首个 hello 帧），退出时 `tcsetattr(TCSANOW)` 恢复原属性；非 tty / 无效 fd 静默忽略。
  - `cli.cmd_agent_serve` 在 `with raw_tty(0, 1):` 内 `Channel(...).serve(agent.handle)`。
  - `installer-build/init` 在 `exec 3<> /dev/ttyGS0` 之后、exec Python 之前加兜底 `stty raw -echo <&3 2>/dev/null || true`。
- 测试（`test_transport.TtyRawModeTests`，3 项）：新 pty 默认 cooked 断言；`raw_tty` 切换/恢复（忽略 macOS `PENDIN`、管道/坏 fd、绝不触碰 pty 主端）；真实 `agent-serve` 子进程 stdio 绑在**未预置 raw 的 pty 从端**上，客户端从主端发 `0x03/0x04/0x0a/0x0d/0x11/0x13/0x1a/0x7f/0xff` 二进制 blob 并校验 BLOB 回复逐字节一致、agent 在收到 `0x03` 后仍存活。`InitScriptTests.test_contract` 新增断言 `stty raw -echo <&3` 位于 exec 之前且 `cli.py` 含 `with raw_tty(0, 1):`。

### 8.2 `prebuilt.yml` 的 `host-tools` 作业（首次云端试跑必挂项）

- 新增 `pins/host-tools.lock.toml`：`apfsprogs`（与 `image-tools.lock.toml` 同 commit `1bd1c1c2…` + 3 个 `image/` 补丁）、`lzfse`（tag `lzfse-1.0`）、`lz4`（tag `v1.10.0`）。
- 新增 `ci/host_tools.py`（纯标准库）：锁文件读取 `get/patches/identity`；`manifest` 校验必需文件与 ELF x86_64 / Mach-O arm64 / x86_64 / `!<arch>` / `lzfse.h` 类型并写 `manifest.json`（sha256、字节数、kind、pins）；`verify-one` / `verify` 校验三平台目录（含未列入文件、缺文件、篡改、架构错配）。
- 新增 `ci/build-host-tools.sh`（bash 3.2 兼容）：`linux-x86_64` 用 `gcc -static` 编 `mkapfs/apfsck`（含补丁）并编 `lzfse`/`liblzfse.a`/`lzfse.h`/`lz4`；`darwin-arm64/x86_64` 用 `clang`（交叉时 `clang -arch` + `ld -arch`）编 `lzfse`/`liblzfse.a`/`lzfse.h`/`lz4`；全部 `-ffile-prefix-map` 去构建路径。`apfsprogs` 依赖 glibc `<linux/types.h>/<linux/fs.h>`，CI 只在 linux 构建。
- `prebuilt.yml`：新增 `host-tools` 矩阵作业（ubuntu-24.04 + macos-26×2），每平台 `upload-artifact`（`path: out/host-tools`，保留 `<platform>/` 前缀，名字 `host-tools-<platform>`）；`build-prebuilt` 的 `needs` 加 `host-tools` 且 `if` 检查 `needs.host-tools.result == 'success'`，下载 `pattern: host-tools-*` + `merge-multiple: true` 合并到 `out/host-tools` 后 `python3 ci/host_tools.py verify out/host-tools`；`ci/build-prebuilt.sh` 断言 `out/host-tools/linux-x86_64` 存在再拷入 `stage/userland/host-tools/`。
- 测试（`test_ci_tools.HostToolsTests`，4 项）：锁文件格式与上游 commit 一致性；三平台 manifest/verify/篡改/错架构/多余文件/缺件；CLI helpers；脚本语法与 workflow 接线断言。本机已实跑 `darwin-arm64`、`darwin-x86_64` 真实编译并通过 `verify-one`；linux 分支待首次 ubuntu runner 验证（本机无可用 docker daemon）。

### 8.3 发布仓库组装脚本 `ci/assemble-publish-repo.sh`

- 只读源目录；`--out` 必须为新/空目录；按 `docs/GITHUB_CI_FIRST_RUN.md` §1.1 白名单拷上游工作树（剔除旧 `tools/installer-build`），§1.2 overlay v2，清理 `__pycache__/.DS_Store/*.pyc`。
- 原厂固件零拷贝：`firmware/` 只拷 `vendor/zhiyu/README.md`（工作树缺失时只读 `git show HEAD:` 恢复），拷后断言 `firmware/` 无其它文件、`boot/` 无 `.mbn/.mdt/.elf`。
- 自动处理 §1.3：写 `VERSION`（取 `foxshuo.__version__` = `2.1.0`）；`boot/bento/menu_*.rgb565` 从 `<source>/../stage0_boot` 或 `--bento-dir`；`apps/` 从本地 `foxshuoControl/`、`foxshuoCamera/`、`osk_v110/`（重命名为 `ErhaiTouchKeyboard`，排除构建产物/压缩包）或 `--apps-dir`，并把 `EldenIcon.swift` 放到 `apps/EldenIcon.swift`。
- 结束前跑 overlay 合规门禁 + `bash -n` + 拷贝树本机路径扫描（`apps tools boot drivers image userland boards kernel pins resources ci installer-build src`，不扫含夹具串的 `tests/`、`docs/`）；缺失项（`MISSING`）与本机路径残留（`BLOCKERS`）直接列出并退出 3；就绪退出 0。
- 测试（`test_ci_tools.AssemblePublishRepoTests`，6 项）：完整组装与源目录只读快照比对/固件零拷贝/构建产物排除；缺失项与硬编码路径报告；缺 `EldenIcon.swift` 阻断；非空 `--out` 拒绝且不触碰；工作树删除 README 时从 git HEAD 只读恢复；上游 `image/` 本机路径命中列为 BLOCKER。
- 本机复跑（osk `build_local.sh` 改相对路径后）：`exit 3`，仅剩 1 条 BLOCKER —— 上游工作树未跟踪文件 `voiddel_26c91/image/apfs_mac.py:10` 写死 `/Users/<name>/.../stage4/build_26c91/apfsprogs`；改由 `APFS_PREBUILT_DIR`/相对路径取值后可 READY。`tests/test_core.py` 的本机固件根路径也改为 `Path(__file__).resolve().parents[3]` + `FOXSHUO_STAGE_ROOT` 覆盖（发布仓库内自动跳过本地夹具断言）。
