# Pad 本地更新（用户态 / 配置 / boot_a）

本页描述 `foxshuoControl` 在平板 macOS 本机免电脑直接更新时的 Release 产物、清单契约、启动覆盖规则、基线读取方式，以及 `boot_a`（内核 / Kext / boot_a 签名镜像）的本机重编与提权写入工具。

## 1. Release 附带产物

`ci/stage-release.sh` 在组装发布目录（`out/release/`）时，从 `zhiyu-prebuilt-userland.tar.zst` 取出轻量组件并生成下列文件；`prebuilt.yml` 会把它们与 Mode C 所需的 4 个 `zhiyu-prebuilt-*.tar.zst`、`prebuilt-manifest.json`、`PREBUILT-SHA256SUMS` 一起作为独立 GitHub Release asset 上传：

| 文件 | 内容 / 安装位置 |
| --- | --- |
| `pad-update-manifest.json` | 发布标签、发布时间、中文说明、当前基线标识、组件/配置/更新器清单 |
| `foxshuoControl.app.zip` | 顶层 `foxshuoControl.app/`，解压到 `/Applications/` |
| `foxshuoCamera.app.zip` | 顶层 `foxshuoCamera.app/`，解压到 `/Applications/` |
| `ErhaiTouchKeyboard.tar.gz` | `Library/Input Methods/ErhaiTouchKeyboard.app`、`usr/local/libexec/erhai-osk`、`Library/LaunchAgents/org.erhai.{touchkeyboard,osk}.plist` |
| `zhiyu-dsp.tar.gz` | `usr/local/bin/zhiyu-dsp`、`Library/LaunchAgents/org.foxshuo.zhiyu-dsp.plist` |
| `foxshuo-defaults.tar.gz` | `zhiyu-dsp.conf` 预设与 `system-settings` 默认配置清单 |
| `foxshuo-pad-updater.tar.gz` | Pad 本机 `boot_a` 离线重编工具（`foxshuo-pad-update` + 纯 Python `foxshuo/` + 最小 `upstream/` + 内置 `tools/lz4`） |

所有包在写出前都经过 `ci/compliance_check.py` 文件树扫描，写出后再对最终文件（含 `.zip` 成员）再过一次门禁；不包含任何 Apple SDK/OS 镜像、厂商固件或构建机用户目录路径。

### 清单结构

```json
{
  "release_tag": "v18",
  "published_at": "2026-11-07T00:00:00Z",
  "summary": "简短中文更新说明",
  "base_version": "XiaoxinPad-Pro-GT13-macOS 2.1.1 (3b052f4abcde)",
  "components": [
    { "name": "foxshuoControl", "version": "1.2.3", "asset": "foxshuoControl.app.zip", "sha256": "..." },
    { "name": "foxshuoCamera", "version": "1.2.3", "asset": "foxshuoCamera.app.zip", "sha256": "..." },
    { "name": "ErhaiTouchKeyboard", "version": "1.1.0", "asset": "ErhaiTouchKeyboard.tar.gz", "sha256": "..." },
    { "name": "zhiyu-dsp", "version": "4.1", "asset": "zhiyu-dsp.tar.gz", "sha256": "..." }
  ],
  "configs": [
    { "name": "zhiyu-dsp.conf", "version": "4.1", "asset": "foxshuo-defaults.tar.gz", "sha256": "..." },
    { "name": "system-settings", "version": "cfg-<list digest 前 12 位>", "asset": "foxshuo-defaults.tar.gz", "sha256": "..." }
  ],
  "pad_updater": {
    "asset": "foxshuo-pad-updater.tar.gz", "sha256": "...", "bytes": 0, "version": "2.1.1"
  }
}
```

- `release_tag` 取 `RELEASE_TAG` / `GITHUB_REF_NAME`，缺省为 `v<VERSION>`；`published_at` 取 `PAD_UPDATE_PUBLISHED_AT` / `SOURCE_DATE_EPOCH`，缺省为构建时刻 UTC；`summary` 取 `RELEASE_SUMMARY`，缺省为中文模板。
- `components[]` 与 `configs[]` 均为数组；每项的 `sha256` 是对应 asset 文件的 SHA-256（`foxshuo-defaults.tar.gz` 内两个配置共用同一 asset）。
- `base_version` 与该 Release 的 `boot_a` 内 `/chosen/system-firmware-version` 逐字节一致。
- 下载方应校验每个 `asset` 的 `sha256` 后再安装。

## 2. 本地覆盖与开机不还原

`image/project-links.sh` 每次开机会把 `/Applications`、`/usr/local/bin`、`/Library/Input Methods` 等共享目录里的项目路径重建为指向 `/opt/erhai` 的链接。它遵守以下本地覆盖规则：

- 目标位置是真实文件 / 目录（例如 `/Applications/foxshuoControl.app` 或 `/usr/local/bin/zhiyu-dsp` 已不是软链接），保留本地版本，**不会**对其执行 `ln -sfn`（避免真实目录里产生嵌套链接）。
- 目标位置是指向别处的软链接（不在 `/opt/erhai/*` 或 `/System/Library/TextInput/*` 内），视为本地覆盖并保留。
- 标记目录 `/private/var/db/foxshuo-local-overrides/`：
  - 若它是**文件/软链**（或为空目录），视为全局标记：所有已存在的共享路径条目保持不动，且跳过“删除旧镜像悬空链接”的清理；缺失的链接仍照常创建。
  - 若它是**非空目录**，按组件保护：目录内存在同名条目（`foxshuoControl.app`、`foxshuoCamera`、`ErhaiTouchKeyboard.app`、`usr/local/bin/zhiyu-dsp` 等，按 basename / 去 `.app` 短名 / 相对路径匹配）时，该组件跳过更新与清理；其余条目照常更新为新镜像链接。
- 只有在目标是指向旧 `/opt/erhai/...` 路径的软链接时，才按新镜像的 `relocated` 列表更新链接。
- 若存在 `/private/var/db/foxshuo-local-overrides/system-settings`，`project-links.sh` 会优先采用这份本地默认配置清单；`zhiyu-dsp.conf` 预设可由更新器写入对应账户的 `~/.config/zhiyu-dsp.conf`（`zhiyu-dsp` 支持热重载）。

因此本地更新器可在替换软链接为真实文件/目录前后创建组件标记（如 `touch /private/var/db/foxshuo-local-overrides/foxshuoControl.app`），重启后不会被 `/opt/erhai` 只读旧版还原，同时仍能接收其它组件的镜像更新。

## 3. 运行态读取当前 `boot_a` 基线

`boot_a` 里的 ADT `/chosen` 节点带有构建时写入的版本属性（`tools/project_identity.py` 的 `firmware()`，由 `tools/boot-build-kc.py` 注入）：

- 精确属性路径：`IODeviceTree:/chosen/system-firmware-version`
  - 原始属性名：`system-firmware-version`（`OSData`，内容是 NUL 结尾的 UTF-8 字符串）
  - 值格式：`<项目名> <VERSION> (<commit 前 12 位>)`，例如 `XiaoxinPad-Pro-GT13-macOS 2.1.1 (3b052f4abcde)`
  - 与 `pad-update-manifest.json` 的 `base_version` 逐字节一致。
- 辅助属性：`IODeviceTree:/chosen/firmware-version`（`firmware-version`，值为 `DarwinBoot <12位> / UEFI <12位>`）。
- 镜像内**不存在** `/opt/erhai/share/release-version` 之类的基线文件；运行态唯一权威来源就是上述 IODeviceTree 属性（`base_version` 即由 `foxshuo-pad-update` 重编 `boot_a` 时从新 ADT 读出）。

Shell 验证：

```sh
ioreg -p IODeviceTree -n chosen -r -l | grep -E '"(system-firmware-version|firmware-version)"'
```

Swift / IOKit 读取（注意属性是 `Data` 而不是 `String`）：

```swift
let entry = IORegistryEntryFromPath(kIOMainPortDefault, "IODeviceTree:/chosen")
let prop = IORegistryEntryCreateCFProperty(entry, "system-firmware-version" as CFString,
                                           kCFAllocatorDefault, 0)?.takeRetainedValue() as? Data
let baseline = prop.flatMap { String(data: $0, encoding: .utf8) }?
    .trimmingCharacters(in: CharacterSet(charactersIn: "\0"))
```

`uname -v` 和 `sw_vers -buildVersion` 可分别作为内核构建信息和 macOS 构建号（如 `26C91`）的辅助核对，但判断当前 `boot_a` 是否与 Release 基线一致应以 `/chosen/system-firmware-version` 为准。

## 4. Pad 本机重编 `boot_a`：`foxshuo-pad-update assemble`

纯 Python 工具，随 `foxshuo-pad-updater.tar.gz` 下发（内置 `lz4` CLI），普通已刷机平板**无需 Xcode / KDK / apfs.ko**，也不挂载或改写系统盘：

```sh
./foxshuo-pad-update assemble \
    --prebuilt-dir <含 zhiyu-prebuilt-{boot,kernel,kexts,userland}.tar.zst + prebuilt-manifest.json + PREBUILT-SHA256SUMS 的目录> \
    --apple-dir    <含 4 个已固定 SHA-256 的 Apple 启动组件（KernelCache + 3 个 TrustCache IM4P）的目录> \
    --current-boot <foxshuo-boot-flash --backup 导出的在线 boot_a（96 MiB）> \
    --out          <新 boot_a（96 MiB）>
```

可选参数：`--work-dir DIR --keep-work --build 26C91 --debug --system-uuid UUID --upstream DIR --lz4 PATH --macos-root DIR --no-system-scan --firmware-dir DIR --json`。

与 Linux `installer.img` 模式 C 的唯一差异是不挂载 `apfs.ko`：

- System 卷 UUID 来自运行中的 macOS（`diskutil info -plist /` 的 `VolumeUUID`），缺省回退到 `--current-boot` 的 ADT；可用 `--system-uuid` 显式指定。
- 动态库清单由纯 Python 扫描运行中 macOS 的 `/System`（跳过 `Volumes`、`Templates`）、`/System/Volumes/Preboot`、`/usr`（跳过 `local`）、`/bin`、`/sbin` 下已签名 Mach-O 生成（等价 `macho_inventory.c` 的 CDHash 解析），并与当前 `boot_a` 的 TrustCache、新预编译用户态树合并。
- 原机 `Serial / MLB / ECID / Wi-Fi MAC` 从 `--current-boot` 的 ADT 提取并原样写回新 ADT；13 项固件与 `sm8750-sensors.pack` 不重打，直接保留当前 ZHYB 的 `seed`（Data seed + Project 镜像）；新 TrustCache 写入 ZHYB `trust`。
- 其余步骤（校验 4 个预编译包、校验 Apple 组件、解包 KernelCache、链接 KernelCollection、生成 ADT、合成 AVB 签名 96 MiB 镜像）与模式 C 共用同一套实现。

成功时的标准输出（`--json` 时为同名字段的 JSON）：

```
out: <路径>
bytes: 100663296
sha256: <64 hex>
system_uuid: <UUID>
base_version: XiaoxinPad-Pro-GT13-macOS 2.1.1 (038aa25b2c8a)
stage0_unchanged: true
trust_bytes: 123456
```

### stage0 / 启动选单护栏

`boot_a` 中 `0x0..0x2c00000` 为原厂 Android 内核、stage0、双启动选单帧与 ZHYB 头部。`assemble` 与 `foxshuo-boot-flash --flash` 使用同一比较规则：

- `0x1000..0x2c00000`（Android 内核 + stage0 + 两帧）与 boot 头页中除 `kernel_size/ramdisk_size`（偏移 `8..16`）外的字段必须与在线 `boot_a` **字节级一致**；`kernel_size/ramdisk_size` 被排除是因为 `kernel_size` 覆盖整个 macOS payload（TrustCache / KernelCollection 大小每次更新都会变化），不排除会导致每次例行更新都必须走 `--allow-stage0-update`。
- 若受保护区域确实发生变化，`--flash` 默认拒绝；仅当显式 `--allow-stage0-update` 且新镜像 `0x2361090` 处带有 `ZHIYU-BENTO-V1\0\0` 魔数时才允许写入。

## 5. 提权写入工具：`foxshuo-boot-flash`

仅 root 可执行（`sudo`），随 userland 安装到 `/usr/local/bin/foxshuo-boot-flash`。内部通过内核 `NativeUfs` 的 root-only sysctl `machdep.foxshuo_boot_a` 读写 LUN 4 `boot_a`（kernel 端白名单 `gAllowedBootA` 仅接受 GPT 中名称精确为 `boot_a` 且长度精确等于 96 MiB / 24576×4K 块的分区；`boot_b` 与其它 LUN/分区一律拒绝；写入只接受携带 FUA 的 WRITE(10) 且范围必须完全落在白名单内）。

```sh
sudo foxshuo-boot-flash --backup /path/boot_a.img          # 读完整 96 MiB 并输出 SHA-256
sudo foxshuo-boot-flash --flash  /path/new_boot_a.img      # 校验格式 + 护栏 + FUA 写入 + 回读比对
sudo foxshuo-boot-flash --flash  /path/new_boot_a.img --allow-stage0-update
sudo foxshuo-boot-flash --info                             # boot_a 几何（lun/bytes/blocks）
```

`--flash` 的校验顺序：

1. 镜像必须精确为 100663296 字节，`ANDROID!` boot v4 头（`header_version=4`、`header_size=1584`、`kernel_size >= 0x2c00000`）有效；
2. 尾部 64 字节 `AVBf` 页脚 + `AVB0` vbmeta 有效：自哈希、RSA-4096 签名（纯 C Montgomery 实现，无外部依赖）、所有 hash descriptor 的 `SHA-256(salt || image[:image_size])` 匹配；
3. 默认 stage0 护栏比对（见上节）；写入后强制 FUA 落盘；
4. 从设备回读完整 96 MiB，SHA-256 与字节级均与输入完全一致才返回 0。

`--backup` 输出：`backup: <path>`、`lun: 4`、`bytes: 100663296`、`sha256: <hex>`；
`--flash` 输出：`flash: verified`、`lun: 4`、`bytes: 100663296`、`sha256: <hex>`、`stage0_update: unchanged|allowed`。

> 注：内核侧 `NativeUfs` 仅在 persistent kext 构建（`NATIVE_UFS_DATA_WRITES=1`）下启用 LUN 4 写入；`boot_a` 未发布（GPT 白名单未命中）时 sysctl `INFO` 返回 `ENODEV`，工具安全失败。
