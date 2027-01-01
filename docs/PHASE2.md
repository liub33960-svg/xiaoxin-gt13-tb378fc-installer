# Phase 2 进展与说明（TB378FC 专用 installer 核心）

> 更新：2027-01-01　分支/目录：`stage4/foxshuoInstaller_v2/`（未改动 `stage4/foxshuoInstaller/`、`voiddel_26c91/`、`原厂备份/`）

## 1. 本轮已完成并验证的部分（纯 Python，可在任意系统上运行/测试）

目录：`src/installer/foxshuo/`

| 模块 | 职责 |
| --- | --- |
| `board.py` + `resources/boards/tb378fc.toml` | 自包含的 TB378FC 板级事实（来自 `voiddel_26c91/boards/zhiyu/board.toml`）：17 个受保护分区、`disk_sectors=61390848`（256G）/`123871232`（512G）、8 MiB 对齐、macOS 最小 64 GiB / 默认 128 GiB、APFS 类型 GUID、userdata 余量 1 GiB |
| `gpt.py` | 纯 Python GPT 引擎（不依赖 `sgdisk`/`parted`）：读写主/备两份 GPT、CRC32 校验（头 + 条目）、主损坏时从备份恢复、混合端序 GUID、属性位原样保留；4 KiB 扇区下条目数组占 4 扇区、首个可用 LBA=6、末可用 LBA=总数-6，与真机一致 |
| `disk.py` | 磁盘抽象：`FileDisk`（镜像文件，测试/离线）与 `BlockDisk`（Linux 块设备，平板端） |
| `device_check.py` | 体检：几何/扇区数校验 → 17 个受保护分区逐项比对（编号/起止/名称/类型）→ 识别布局 `stock`（纯安卓）/ `dual`（已双系统，含 userdata+macos）→ 拒绝任何篡改与未知布局；读取 macos 现有大小 |
| `fsprobe.py` | 识别 userdata 文件系统：ext4（解析超级块得到已用字节数）/ f2fs（标记，需平板端 `resize.f2fs` 取占用） |
| `plan.py` | 模式 A：无损缩容 `userdata` + 新建 `macos`（起始 8 MiB 对齐、结尾贴合末可用 LBA，默认 128 GiB，不够时自动降级但不低于 64 GiB，保证 userdata ≥ max(已用+1 GiB, 16 GiB)）；模式 B/C：**分区表完全不动**，按现有 `macos` 实际字节数计算 store 容量（64/96/128 GiB 机型自适应） |
| `store.py` | `SHNGDATA`/`SHNGEXT1` 存储写入器：零头块 + 位图 → 数据页（段级 SHA-256 校验）→ **头块最后写** → fsync → 回读校验；只读 `verify_store`；`store_pages` 与上游 `system_disk.py` 完全一致（0x2079DFB000 → 34,052,352 页 = 129.8994 GiB 逻辑盘） |
| `firmware.py` + `resources/firmware/tb378fc.toml` | 13 个 OEM 固件的（大小 + **多摘要 SHA-256 白名单**）清单（每个文件 `sha256 = [...]` 列表，任一命中即通过；当前收录 `.169` 与 `.278` 实测一致的摘要）；`--allow-unlisted` 时对未知新版本只做结构校验并标记 `unlisted`，不会硬失败；`sm8750-sensors.pack` 因按设备生成（persist 注册表 + SoC），不列入固定摘要，仅做 `SSCPACK1` 头校验 |
| `cli.py` | `PYTHONPATH=src/installer python3 -m foxshuo ...`：`inspect` / `plan-install` / `plan-upgrade` / `verify-firmware` / `store-geometry` / `verify-store` / `manifest` |

### 验证结果（全部在本机 macOS 实测）

- `python3 -m unittest discover -s tests -p "test_*.py"` → **27 个测试全部通过**（合成 4 KiB 扇区 TB378FC 磁盘镜像：原厂 GPT、主 GPT 损坏回退备份、17 分区被篡改拒绝、512G/未知盘拒绝、模式 A 默认 128G 与显式 64G、已用 100G 时自动降档、219G 不足拒绝、v1 实机布局（userdata 80 GiB + macos 0x2079DFB000）识别、96 GiB macos 识别、store 全流程与头最后写/单比特翻转检测、ext4/f2fs 探测、13 固件校验与缺文件/篡改/未列出分支、CLI 端到端）。
- CLI 端到端演示（合成原厂盘 → `plan-install` → `--apply --yes` → `inspect` 显示 `dual` → `plan-upgrade`）输出正确：
  - 模式 A 默认：userdata `209.90 GiB → 81.90 GiB`（LBA `6365608..27834367`），新 `macos` #19 LBA `27834368..61390842` = `128.008 GiB (137,447,321,600 B)`，受保护 1..17 不变；
  - 模式 B/C：分区表 `UNCHANGED`，从现有分区动态读大小；
  - 固件校验：`13/13 ok -> PASS`（`vendor-fw-zhiyu/`）。

### 本轮没有做的（受环境/设备限制，明确说明）

- 本机 **Docker/OrbStack 无法启动**（`sandbox initialization failed: Operation not permitted`），没有 Linux 环境，故尚未实际产出 `installer.img`（上游 `tools/installer-build` 需要 x86_64/aarch64 Linux 工具链与 Ubuntu deb 解包）。
- 真机未连接（`adb devices` / `fastboot devices` 为空），故**未执行任何 `fastboot boot`/写分区操作**；本轮没有碰过平板。
- 固件“从平板分区现场提取”的设备侧脚本（挂载 `vendor`（super 内逻辑分区）、`persist`、`modem` 等）与 `sm8750-sensors.pack` 现场生成**尚未实机验证**；“FB 分区路径/文件名”需在真机 Phase 2 联调时确认。
- 平板端备份（boot_a / boot_b / GPT 回传宿主机）、USB 串口协议、`installer.img` 的 TB378FC 内核/DTB/触摸/显示适配属于 Phase 2 后续步骤。

## 2. 下一步（Phase 2 收尾）工作清单

1. **在有 Linux（或允许 Docker 的机器）上跑 `tools/installer-build`**：先确认上游钉住的 Ubuntu `linux_boot`（OnePlus setup-boot）在 TB378FC 上能否启动到串口/触摸；不行则换 TB378FC 的 Linux 内核 + DTB（需 `tb378fc-ubuntu` 的 zhiyu DTS，本机仓库中目前没有）。
2. `installer.img` 里替换/分叉事务为 TB378FC 版（基于本轮 `foxshuo` 核心 + 上游 `transport.py`/`boot/installer` 外壳）：
   - 体检（device_check）→ 回传备份 → 固件提取 + sensors pack → 模式 A/B/C 的分区/store 操作。
3. 真机验证顺序（每次均先 dry-run / `fastboot boot` 免刷）：
   - 连接平板 → `inspect` 读出真机 GPT（只读）并与 `原厂备份/gpt/sda_sgdisk_print.txt` 对齐；
   - 真机 `fastboot boot installer.img` 零刷入启动、dry-run 体检；
   - 再决定是否进入写分区阶段（写前必须你确认）。

## 3. 使用示例

```bash
cd stage4/foxshuoInstaller_v2
PYTHONPATH=src/installer python3 -m foxshuo inspect --disk <镜像或设备>
PYTHONPATH=src/installer python3 -m foxshuo plan-install --disk <镜像> --userdata-used-bytes <字节>            # 只打计划
PYTHONPATH=src/installer python3 -m foxshuo plan-install --disk <镜像> --userdata-used-bytes <字节> --apply --yes
PYTHONPATH=src/installer python3 -m foxshuo plan-upgrade --disk <镜像>
PYTHONPATH=src/installer python3 -m foxshuo verify-firmware --dir vendor-fw-zhiyu
python3 -m unittest discover -s tests -p "test_*.py"
```

## 4. 复核记录（2027-01-01 晚，Phase 2 复核后补记）

- **固件哈希复核**：对 `vendor-fw-zhiyu-TB378FC-169.zip`（zip 内原始字节）、`vendor-fw-zhiyu/` 解压目录、`vendor-fw-zhiyu-TB378FC-278-zap-vpu.zip`（从 slot_a `.278` vendor_a 提取）和 `vendor-fw-zhiyu-278/` 直接计算 SHA-256：`gen80000_zap.mbn = d1495cb1…a39cd656`、`vpu35_4v.mbn = 38a2a23c…224473655` 在 **`.169` 与 `.278` 两版完全一致**（`logs/36_slot_a_278_extract.log` 也记录 `.278 == .169 ? True`）；与本地两版都不同的是 `.252`（日志记录 zap `5555a241…`、vpu `523468f5…`，本机无 `.252` 文件，未收录）。无论版本是否相同，清单已升级为**多摘要白名单**，以后任何 OTA 只需向对应文件的列表追加实测摘要即可。
- `boot_pack.py` 与新增测试见 `docs/PHASE3.md`；入口脚本见 `docs/PHASE4.md`。
