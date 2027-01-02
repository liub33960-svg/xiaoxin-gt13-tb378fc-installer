# GitHub 首次 CI 试跑清单（TB378FC 安装器 v2）

> 适用：把 `stage4/foxshuoInstaller_v2/` overlay 到 `stage4/voiddel_26c91/` 后推到 GitHub，首次跑 `prebuilt.yml` 产出真实 `installer.img` 与 4 个 `prebuilt-*.tar.zst`。
> 原则：**任何 Apple SDK/KDK、原厂固件、内核/DTB、stock boot 镜像都不进公开仓库**；私有输入只经 Actions secrets 注入，用完即清。
> 快速组装：在 `foxshuoInstaller_v2/` 下执行 `bash ci/assemble-publish-repo.sh --out <新的空目录>`（详见 §六），会按 §1.1–§1.3 自动拷贝工作树、overlay v2、剔除原厂固件二进制、写 `VERSION`，并在缺件/存在硬编码路径时以退出码 3 列出 `MISSING` / `BLOCKERS`。

---

## 一、发布仓库目录怎么拼

以 `voiddel_26c91/` 的工作树为底（**注意：它当前有未提交改动，请复制工作树而不是 `git archive HEAD`** —— `git status` 显示 `drivers/`、`image/`、`pins/`、`boards/`、`tools/build-support/desktop.py` 等多处已修改），再把 v2 overlay 上去。

### 1.1 从 `voiddel_26c91/` 复制（上游底座）

| 路径 | 用途 | 备注 |
| --- | --- | --- |
| `tools/`（含 `tools/build`、`tools/build-support/`、`tools/board.py`、`tools/installer/`、`tools/fetch-inputs.py` 等） | `ci/build-prebuilt.sh` 交叉编译内核/KEXT/用户态/引导产物的入口；`installer-build` 的参考来源 | **不要**用 v2 的 `installer-build/` 覆盖任何 `tools/` 内容；上游旧 `tools/installer-build` 可删（已由 `installer-build/` 取代） |
| `boot/`（`boot/menu`、`boot/adt`、`boot/installer/` 等） | ADT 生成、boot 资源 | 另见 §1.3 需补 `boot/bento/menu_*.rgb565` |
| `drivers/`（含 `drivers/board/zhiyu/`、`drivers/soc/`、`drivers/common/`、`drivers/board/zhiyu/gpu/StockFirmware.h`） | 驱动对象 + 板级配置 | v2 的 `ci/build-prebuilt.sh` 依赖其中 `socinfo.ko` 等 |
| `image/` | `system_disk.py`、`build_volumes.py`、`apfs_mac.py` 等 | 参考实现 |
| `userland/`（含 `userland/firmware-loader/org.unixnu.adreno-firmware.plist`） | 用户态链接输入 | |
| `kernel/config/desktop-kc-keep.txt`、`kernel/patches/`（`xnu-12377.121.6/series`、`platform/armdt-options.patch`、`droidvm/*` 等） | 内核保留符号表 + XNU 26C91 补丁系列 | 缺 `kernel/patches/` 会导致 XNU 不打补丁、没有 `gunyah-linux.mk`（该文件由 droidvm `0002` 补丁创建）。`assemble-publish-repo.sh` 会整目录拷贝并校验三个必需文件；上游 `tools/installer-build` 予以保留（上游 `tools/build prebuilt` 完整模式用它封 `PREBUILT-SHA256SUMS`；v2 的 `FOXSHUO_ZHIYU_SOURCES_ONLY=1` 精简模式不调用它），与根目录 `installer-build/` 不冲突 |
| `pins/` **除** v2 已有文件外的其余锁文件（`kernel-build.lock.toml`、`apple.lock.toml`、`installer.lock.toml`、`image-tools.lock.toml`、`vendor-firmware.lock.toml`、`sensors.lock.toml`、`firmware.lock.toml` 等） | 构建/输入钉死 | 与 v2 的 `pins/devkit.lock.toml`、`pins/python-embed.lock.toml` 并存（不冲突） |
| `firmware/vendor/zhiyu/README.md` | 仅占位说明 | **只拷 README.md**；不要拷 `Adreno830/ Sm8750Video/ WCN7860/` 等原厂二进制 |
| `firmware/{boot-manager,erhai,diagnostic,ufs-loader}/` | 开源 UEFI 源码/补丁（`uefi-erhai.patch`、`unixnu-boot-manager.patch`、`ErhaiBootBridge.c`、`Checkpoint.h`、`ufs-loader/*` 等） | `assemble-publish-repo.sh` 整目录拷贝这 4 个目录（不含任何 `firmware/vendor/` 内容），并拒绝 `firmware/` 下的 `.mbn/.mdt/.bin/.elf/.fw/.pack/.img` 二进制 |
| `boards/`、`LICENSE`、`LICENSES/`、`NOTICE`、`VERSION` | 许可证/合规/版本 | `VERSION` 建议改为 v2 版本号（如 `2.0.0`）；`ci/build-prebuilt.sh` 读它 |

### 1.2 从 `foxshuoInstaller_v2/` 复制（v2 overlay，覆盖同名）

| 路径 | 说明 |
| --- | --- |
| `.github/workflows/prebuilt.yml`、`installer.yml` | 覆盖上游 workflow；新增 `stage-release` 作业与私有输入步骤 |
| `src/installer/foxshuo/` | 纯标准库核心（`agent/session/wire/boot_pack/boot_parts/transport/fsresize/firmware_extract/device_probe/lp/...`）＋本地图形面板 `gui.py` + `gui_static/`（`python3 -m foxshuo gui [--demo]`，说明见 `docs/GUI.md`） |
| `src/scripts/install.sh`、`install.cmd`、`foxshuo_serial.ps1` | 三端入口 + PS 诊断客户端 |
| `ci/`（含 `build-prebuilt.sh`、`build-installer.sh`、`build-host-tools.sh`、`build-mac-bundle.sh`、`pack-build-extras.sh`、`assemble-publish-repo.sh`、`stage-release.sh`、`fetch-python-embed.sh`、`fetch-installer-sysroot.sh`、`fetch-installer-inputs.sh`、`extract-vendor-modules.py`（GKI vendor 模块提取）、`private_download.sh`（私有 Release 资产下载分发）、`package_prebuilt.py`、`compliance_check.py`、`host_tools.py`、`keys.py`、`devkit/*.sh`） | 构建/打包/合规门禁/发布仓库组装 |
| `installer-build/`（`build_installer.py`、`boot_v2.py`、`boot_v4.py`、`init`） | installer.img 构建器（ramdisk + **Android boot v2** + 独立 DTB 段 + AVB + 可选 `--modules`/`modules.load`）；`init` 按 `modules.load` 顺序 insmod（逐条写 `/dev/kmsg`，失败不退出）并打印 `/sys/class/udc`，在把 `/dev/ttyGS0` 交给代理前执行 `stty raw -echo` |
| `resources/`（`boards/tb378fc.toml`、`firmware/tb378fc.toml`、`keys/avb_testkey_rsa4096.pem` + `NOTICE.txt`、`udev/70-foxshuo-tb378fc.rules`） | 板级/固件白名单/签名测试密钥/udev |
| `pins/devkit.lock.toml`、`pins/python-embed.lock.toml`、`pins/host-tools.lock.toml` | devkit 缓存键 + python-embed 钉死 + 主机侧开源工具（apfsprogs/lzfse/lz4）钉死 |
| `tests/`、`docs/` | 单测（278 项）与文档（本清单、PHASE2–7、GUI.md） |

### 1.3 首次推送前的 4 件仓库缺口及现状

1. **`boot/bento/` 的 5 个文件**：上游仓库里不存在。`assemble-publish-repo.sh` 按顺序在 `--bento-dir`、`<source>/../stage0_boot/`、`<source>/../kext_work/zhiyu-macos/out/`、`<source>/../repos/zhiyu-macos/out/` 查找并拷入：
   - `menu_macos.rgb565` / `menu_android.rgb565`（自制选单帧）；
   - `stage0_bento_zhiyu.c`（**源码**，CI 用 `clang --target=aarch64-none-elf` 编译并只提取 `.text` 段生成 `stage0_bento_zhiyu.bin`；`tools/build stage0` 只产出上游自己的 `stage0.bin`，不产出这个文件）；
   - `zhiyu-xnu-shim.bin` / `zhiyu.hw.dtb`（我们自己的裸机件，**不是**上游产物；上游 boot 包是 `erhai-esp.fd`/`UniXNU.efi`/`Ext4Dxe.efi`/`boot-inputs/{esp-shim.bin,erhai-hw.dtb}`）。
   任何一项找不到都会列入 `MISSING` 并退出 3。
2. **`apps/` Swift 应用源码**：`ci/build-swift-apps.sh` 认的是 `apps/foxshuoControl/`（含 `build_foxshuo_control.sh`）、`apps/foxshuoCamera/`（含 `build.sh`）、`apps/ErhaiTouchKeyboard/`（含 `build_local.sh`）。组装脚本自动从 `<source>/../{foxshuoControl,foxshuoCamera,osk_v110}` 拷入（`osk_v110` 重命名为 `apps/ErhaiTouchKeyboard`，并排除 `build/`、`*.app`、`*.app.zip`、`*.tar.gz`、`__pycache__`），同时把 `EldenIcon.swift` 放到 `apps/EldenIcon.swift`（`foxshuoControl/build_foxshuo_control.sh` 读 `../EldenIcon.swift`）。也可用 `--apps-dir`。
   - **实查会阻断首次 CI**：本地 `osk_v110/build_local.sh` 第 4 行写死 `BASE="/Users/<name>/.../stage4/osk_v110"`，在 GitHub runner 上必挂；组装脚本会把它列为 `BLOCKERS`（退出 3），推之前需改成 `BASE="$(cd "$(dirname "$0")" && pwd)"`（其余脚本也要避免硬编码 `/Users/`、`/home/`）。
3. **`host-tools` 作业**（已补齐）：`prebuilt.yml` 新增 `host-tools` 矩阵作业，调用 `ci/build-host-tools.sh --platform <id>`，按 `pins/host-tools.lock.toml` 钉死版本构建开源主机工具：
   - `linux-x86_64`（ubuntu-24.04）：`mkapfs`、`apfsck`（`apfsprogs` commit `1bd1c1c2…` + `image/patches/` 3 个补丁，`gcc -static`）、`lzfse` + `liblzfse.a` + `lzfse.h`、`lz4`（v1.10.0）；
   - `darwin-arm64` / `darwin-x86_64`（macos-26）：`clang`（x86_64 用 `clang -arch x86_64` / `ld -arch x86_64`）编译 `lzfse` + `liblzfse.a` + `lzfse.h`、`lz4`；
   - `apfsprogs` 依赖 glibc 的 `<linux/types.h>/<linux/fs.h>`，CI 只在 linux-x86_64 提供（macOS 侧不编译 mkapfs/apfsck）。
   - 每个平台目录含 `manifest.json`（sha256/字节数/ELF 或 Mach-O 架构），作业内跑 `ci/host_tools.py verify-one`；`build-prebuilt` 通过 `download-artifact`（`pattern: host-tools-*`, `merge-multiple: true`）合并到 `out/host-tools/<platform>/` 并跑 `ci/host_tools.py verify`，再由 `ci/build-prebuilt.sh` 拷进 `stage/userland/host-tools/`（路径与脚本断言严格一致）。
4. **`VERSION`**：组装脚本自动写入 v2 版本（取自 `src/installer/foxshuo/__init__.py` 的 `__version__`，当前 `2.1.0`；上游工作树是 `1.2.0`），也可用 `--version` 覆盖；`build-installer.sh` 的 `--version`、`installer-build.json` 与 `release.json` 都以它为准。

---

## 二、需要配置的 Secrets 与 Variables（仓库 Settings → Secrets and variables → Actions）

### 2.1 Secrets（私有二进制/下载源，**不写入仓库**）

| 名称 | 必需性 | 内容 | 说明 |
| --- | --- | --- | --- |
| `DEVKIT_ARCHIVE_URL` | **必需**（默认 ubuntu 路径，首次缓存 miss 时用） | 私有预打包归档（`.tar.zst`/`.tar`，内含 `iPhoneOS26.5.sdk/`、`MacOSX26.1.sdk/`、`kdk/` 只含头文件） | `devkit-extract-linux`（ubuntu-24.04）直接解包并按 `pins/devkit.lock.toml` 校验后写入私有 Actions cache；不需要 Xcode/macOS runner。跑完即删临时文件，**绝不**作为 artifact 上传 |
| `MAC_BUNDLE_URL` | **必需**（当不勾选 `run_macos_jobs` 时） | 本地 Mac 用 `ci/build-mac-bundle.sh` 编好的私有归档直链（`out/mac-bundle/foxshuo-mac-bundle.tar.zst`） | 内含 `swift-apps/`、`host-tools/darwin-arm64/`、`host-tools/darwin-x86_64/`、`BUNDLE.json`、`SHA256SUMS`；`build-prebuilt` 在 ubuntu 上校验 `SHA256SUMS` 后展开使用 |
| `BUILD_EXTRAS_URL` | **必需**（`build-prebuilt` 调 `tools/build prebuilt` 时） | 本地 Mac 用 `ci/pack-build-extras.sh` 打好的私有归档直链（`out/build-extras.tar.zst`） | 内含 `apple/<build>/<member>`（钉死的 Apple `desktop_collection` 成员，当前 `apple/26C91/kernelcache.release.mac17j`）、`vendor-fw/`（板级原厂固件，对应 `firmware/vendor/zhiyu/`）、`EXTRAS.json`、`SHA256SUMS`。`build-prebuilt` 校验后合并到 `inputs/apple/` 与 `firmware/vendor/zhiyu/`（**仅编译期**），`if: always()` 清理步骤删除二者只保留 `firmware/vendor/zhiyu/README.md`；**绝不提交、绝不上传 artifact、绝不进 `dist/`**（`ci/compliance_check.py` 兜底） |
| `KDK_URL` | 可选（仅 macOS `run_macos_jobs=true` 路径） | KDK 26.5.2 dmg 的私有直链 | 仅 `devkit-extract`（macos-15）从 Xcode 取 SDK 时使用；默认 ubuntu 路径不需要 |
| `STOCK_BOOT_A_URL` | hybrid 路线必需 | 原厂 `.278` `boot_a` 镜像（96 MiB）的私有直链（http(s)） | 仅 hybrid：`installer-build --stock-boot-a` 取其中的内核字节；**永不公开** |
| `INSTALLER_KERNEL_URL` | mainline 路线必需（与上项二选一） | arm64 Linux `Image`（plain 或 `.gz`） | `INSTALLER_KERNEL=mainline` 时使用 |
| `INSTALLER_DTB_URL` | 强烈建议（与 `INSTALLER_VENDOR_BOOT_URL` 二选一） | TB378FC 的 arm64 DTB（用 `--extract-dtb-from-vendor-boot` 从原厂 vendor_boot 提取并归一化 `qcom,msm-id` 后的 `tb378fc.dtb`，见 §2.4） | 装进 **Android boot v2** 的独立 DTB 段；boot v4 会被 TB378FC ABL 忽略 ramdisk 去启动原厂 Android。除非在 Variables 设 `INSTALLER_ALLOW_NO_DTB=1`（仅实验） |
| `INSTALLER_VENDOR_BOOT_URL` | 可选（替代 `INSTALLER_DTB_URL`） | 原厂 `vendor_boot_b.img`（100 MiB，内含 TB378FC 的 SunP Linux DTB） | `fetch-installer-inputs.sh` 导出 `INSTALLER_VENDOR_BOOT`，未给 `INSTALLER_DTB_URL` 时自动提取归一化 DTB 到 `out/installer-inputs/tb378fc.dtb` 并导出 `INSTALLER_DTB`；`build_installer.py --vendor-boot` 也可直接吃该镜像；**永不公开** |
| `VENDOR_MODULES_URL` | **必需**（给 `installer.img` 提供 GKI USB/UDC 驱动链） | 本地用 `ci/extract-vendor-modules.py` 生成的 `out/tb378fc-vendor-modules.tar.zst`（57 个 vendor `.ko` + `modules.load` + `MODULES.json` + `SHA256SUMS`）的私有 Release 直链 | `fetch-installer-inputs.sh` 拉取→校验外层 `VENDOR_MODULES_SHA256`→`zstd -dc \| tar` 解到 `out/installer-inputs/vendor-modules`→校验内层 `SHA256SUMS`→导出 `INSTALLER_MODULES_DIR`；`build-installer.sh` 传给 `--modules`，`build.json` 记录 `rootfs.modules`/`rootfs.modules_load`。**永不提交、不进公开 artifact**（`.gitignore` 已加 `*.ko`），CI `out/dist` 仍过 `compliance_check.py`。可选改为本地 `INSTALLER_MODULES_DIR` 直接提供目录 |
| `PRIVATE_ASSET_TOKEN` | 可选（URL 指向**私有** Release/API 资产时必需） | 有私有仓库 `Contents: read` 权限的 token（fine-grained PAT 或 classic PAT） | 由 `ci/private_download.sh` 使用：私有 Release 链接走 `gh release download`，`api.github.com` 链接走 `curl` + Bearer；**绝不打印/回显**（脚本内会临时 `set +x`）；在 `devkit-extract`、`devkit-extract-linux`、`build-prebuilt`、`build-installer` 作业中透传 |

> **私有输入的推荐托管方式：GitHub Private 仓库的 Release 附件**（不再依赖会过期的签名直链）。
> 做法：建一个 Private 仓库（可与构建仓库同一个，也可单独一个只存附件的仓库），把 KDK dmg、stock `boot_a`、内核 `Image`、DTB 上传到某个 Release tag（例如 `private-inputs-2027-01`），然后把 URL 填进 Secrets：
>
> | Secret | 私有 Release 链接示例 |
> | --- | --- |
> | `DEVKIT_ARCHIVE_URL` | `https://github.com/<owner>/<private-repo>/releases/download/private-inputs-2027-01/devkit-sdk-kdk.tar.zst` |
> | `MAC_BUNDLE_URL` | `https://github.com/<owner>/<private-repo>/releases/download/mac-bundle-2027-01/foxshuo-mac-bundle.tar.zst` |
> | `BUILD_EXTRAS_URL` | `https://github.com/<owner>/<private-repo>/releases/download/private-inputs-2027-01/build-extras.tar.zst` |
> | `STOCK_BOOT_A_URL` | `https://github.com/<owner>/<private-repo>/releases/download/private-inputs-2027-01/boot_a_278.img` |
> | `KDK_URL`（仅 `run_macos_jobs=true`） | `https://github.com/<owner>/<private-repo>/releases/download/private-inputs-2027-01/KDK_26.5.2.dmg` |
> | `INSTALLER_KERNEL_URL` / `INSTALLER_DTB_URL` | 同上格式 |
> | `INSTALLER_VENDOR_BOOT_URL`（可选） | `https://github.com/<owner>/<private-repo>/releases/download/private-inputs-2027-01/vendor_boot_b.img` |
> | `VENDOR_MODULES_URL` | `https://github.com/<owner>/<private-repo>/releases/download/private-inputs-2027-01/tb378fc-vendor-modules.tar.zst` |
>
> `ci/fetch-installer-inputs.sh`（`STOCK_BOOT_A_URL`、`INSTALLER_KERNEL_URL`、`INSTALLER_DTB_URL`、`INSTALLER_VENDOR_BOOT_URL`、`VENDOR_MODULES_URL`）、`ci/devkit/extract-devkit.sh`（`KDK_URL`、`DEVKIT_ARCHIVE_URL`）以及 `build-prebuilt` 的 Mac bundle / build extras 恢复步骤（`MAC_BUNDLE_URL`、`BUILD_EXTRAS_URL`）共用 `ci/private_download.sh`，按以下规则分发（**设置 `PRIVATE_ASSET_TOKEN` 时生效**）：
>
> 1. URL 匹配 `https://github.com/<owner>/<repo>/releases/download/<tag>/<asset>` → `GH_TOKEN="$PRIVATE_ASSET_TOKEN" gh release download "$tag" -R "$owner/$repo" -p "$asset" -O "<dest>.part" --clobber`（`curl` 直连私有 Release 链接会 404）；
> 2. URL 为 `https://api.github.com/...` → `curl -H "Authorization: Bearer $PRIVATE_ASSET_TOKEN" -H "Accept: application/octet-stream"`；
> 3. 其余普通 URL（对象存储/自建镜像/本地路径）→ 保持原 `curl -fsSL --retry 3` 逻辑，不带任何 token。
>
> **安全**：`PRIVATE_ASSET_TOKEN` 仅作为 `GH_TOKEN` 传给 `gh` 或作为 `curl` 请求头，脚本不会 `echo`/写日志/写入 `$GITHUB_ENV`，并在下载期间临时关闭 `xtrace`（`set +x`）防止 runner 开着 `-x` 时泄漏。token 权限只需对私有资产仓库的 **Contents: Read-only**，不要给 `write`；备注不需要放进公开仓库或 Release。
> 也可用对象存储的短期签名 URL（有效期覆盖首次构建），或用 self-hosted runner 预放 `out/installer-inputs/` 跳过 `fetch-installer-inputs.sh`。无论哪种，都**不要**把文件 commit 或上传为公开 artifact。

### 2.2 Variables（非敏感参数）

| 名称 | 示例 | 说明 |
| --- | --- | --- |
| `INSTALLER_KERNEL` | `hybrid`（默认）或 `mainline` | `build-installer` 作业读取 |
| `STOCK_BOOT_A_SHA256` | `…`（64 hex） | 建议配置：`fetch-installer-inputs.sh` 会校验；不匹配直接失败 |
| `INSTALLER_KERNEL_SHA256` | `…` | 同上 |
| `INSTALLER_DTB_SHA256` | `…` | 同上 |
| `INSTALLER_VENDOR_BOOT_SHA256` | `…` | 可选：`INSTALLER_VENDOR_BOOT_URL` 的 SHA-256 校验 |
| `VENDOR_MODULES_SHA256` | `…` | `VENDOR_MODULES_URL`（`tb378fc-vendor-modules.tar.zst`）的 SHA-256；本机当前归档为 `f5de9ca1e40ef191ac937db51d5fca3b8aeb75bac57965a51d6b1ad984c4fbd4` |
| `INSTALLER_ALLOW_NO_DTB` | `1` 或留空 | 仅实验；正常发布不要设（boot v2 真机必须有 DTB） |

### 2.3 方案 1：本地 Mac 编包 + ubuntu 主流水线（默认路径，完全不依赖免费 macOS runner）

免费 hosted macOS runner 目前常出现 `runner=null` 排队 15 分钟被自动取消，所以默认路径改为：

- `installer.yml`：`unit-tests` / `host-dry-run` 只在 `ubuntu-24.04` 跑；macOS（`macos-15`）只有在 `workflow_dispatch` 手动勾选 `run_macos_jobs=true` 时才加入矩阵。
- `prebuilt.yml`：`devkit-check`、`devkit-extract-linux`、`host-tools`（仅 `linux-x86_64`）、`build-prebuilt`、`build-installer`、`stage-release`、`release` 全部是 `ubuntu-24.04`；`swift-apps`、`host-tools-macos`（`darwin-arm64`/`darwin-x86_64`）、`devkit-extract`（从 Xcode 提取）只在 `workflow_dispatch` 且 `run_macos_jobs=true` 时才排队。
- 默认（不勾 `run_macos_jobs`）时，`build-prebuilt` 从 `secrets.MAC_BUNDLE_URL` 拉取本地 Mac 编好的私有归档，从 `secrets.DEVKIT_ARCHIVE_URL` 解包恢复 SDK/KDK 缓存。`build-prebuilt` 只**强依赖** `host-tools` 作业的 `linux-x86_64`；`darwin-*` 目录有就校验，没有就注明 optional（但 Swift 应用载荷必须存在）。

**本地 Mac 一键编包**（在发布仓库根目录，已 `bash ci/assemble-publish-repo.sh` 组装好且有 `apps/`）：

```bash
bash ci/build-mac-bundle.sh
# 产物：
#   out/mac-bundle/foxshuo-mac-bundle.tar.zst
#   out/mac-bundle/foxshuo-mac-bundle.tar.zst.sha256
# 可选参数：--out DIR --work DIR --apps-dir DIR
#           --skip-swift-build / --skip-host-tools-build（复用已有 out/swift-apps、out/host-tools）
```

脚本依次：`ci/build-swift-apps.sh` 编三个 Swift 应用 → `ci/build-host-tools.sh --platform darwin-arm64` 与 `darwin-x86_64` 编 lzfse/lz4 并生成 `manifest.json` → `host_tools.py verify-one` 校验 → 打包 `swift-apps/`、`host-tools/darwin-*/`、`BUNDLE.json`、`SHA256SUMS` → `zstd -19` 压缩 → 打印归档 SHA-256 并写 `.sha256`。要求本机有 `zstd`（`brew install zstd`）。

上传与配置：
1. 把 `foxshuo-mac-bundle.tar.zst` 上传为**私有 GitHub Release** 的附件（不要把 `swift-apps`/工具包推入公开仓库或公开 Release）。
2. 仓库 Settings → Secrets 新增 `MAC_BUNDLE_URL` = 该私有 Release 附件的下载链接；`PRIVATE_ASSET_TOKEN` 需有该私有仓库的 `Contents: read`。
3. `DEVKIT_ARCHIVE_URL` 需是包含 `iPhoneOS26.5.sdk/`、`MacOSX26.1.sdk/`、`kdk/`（只含头文件）的 `.tar.zst`/`.tar` 私有归档；ubuntu runner 用 `extract-devkit.sh` 直接解包、按 `pins/devkit.lock.toml` 校验后保存缓存，不需要 `KDK_URL`。
4. 触发 `prebuilt.yml`（push 或 `workflow_dispatch`），`run_macos_jobs` 保持 `false`。若 `build-prebuilt` 报 `macOS jobs were skipped and secrets.MAC_BUNDLE_URL is not set`，按上面 1–2 步补齐即可。

**本机打包额外编译输入**（`tools/build prebuilt` 在 SDK/KDK 之外还需要的最小闭源输入，由私有归档提供，不拆散上游整链）：

```bash
bash ci/pack-build-extras.sh
# 产物：
#   out/build-extras.tar.zst
#   out/build-extras.tar.zst.sha256
# 可选参数：--source <voiddel_26c91> --apple-dir <inputs_26c91/apple> --vendor-fw <firmware/vendor/zhiyu> --out DIR
```

脚本行为：按 `pins/kernel-build.lock.toml` 的 `[desktop_collection]` + `pins/apple.lock.toml` 校验并打包 `apple/<build>/<member>`（当前 `apple/26C91/kernelcache.release.mac17j`，32,747,338 B / sha256 `321f5be0…`，即 `tools/build` 的 `ensure_display_abi()` 读取的 `inputs/apple/` 路径）；按 `pins/vendor-firmware.lock.toml` 逐个 sha256 校验 `firmware/vendor/zhiyu/` 的 14 个钉死文件并打进 `vendor-fw/`（`boards/zhiyu/modules.toml` 的 `firmware = "../../firmware/vendor/zhiyu"`，`firmware()`/`wifi.py`/`drivers.py`/上游 `tools/installer-build` 都读它）。本机 `stage4/voiddel_26c91/firmware/vendor/zhiyu` 是指向 `vendor-fw-zhiyu/` 的符号链接且缺 `SecParti.cfg`：脚本按 pin 自动从同机 `repos/onepluspad-2pro-macos/firmware/vendor/erhai/SecParti.cfg` 校验取用并打印 `note:`（可用 `VENDOR_FW_EXTRA_DIR` 追加回退目录）；仍缺则直接报错。归档内符号链接一律解引用为普通文件、mtime 归一，`SHA256SUMS` 覆盖全部成员，`EXTRAS.json` 记录元数据。

上传与配置：
1. 把 `build-extras.tar.zst` 上传到私有 GitHub Release 附件：
   ```bash
   gh release upload private-inputs-2027-01 out/build-extras.tar.zst --repo <owner>/<private-repo> --clobber
   ```
2. 仓库 Settings → Secrets 新增 `BUILD_EXTRAS_URL` = 该私有 Release 附件的下载链接（`PRIVATE_ASSET_TOKEN` 同前，需私有仓库 `Contents: read`）。若未配置，`build-prebuilt` 会直接报 `secrets.BUILD_EXTRAS_URL is not set`。
3. `build-prebuilt` 在恢复 Mac bundle 之后、调 `tools/build prebuilt` 之前，经 `ci/private_download.sh` 拉取该归档 → `sha256sum -c SHA256SUMS` → `apple/` 合并到 `inputs/apple/`、`vendor-fw/` 合并到 `firmware/vendor/zhiyu/` → `ci/build-prebuilt.sh` 再用 `pins/kernel-build.lock.toml` 预检这两类输入是否到位；作业最后的 `if: always()` 清理步骤执行 `rm -rf inputs out/build-extras` 并清空 `firmware/vendor/zhiyu/`（只保留 `README.md`，并断言无残留）。最终 `out/dist` 仍由 `ci/compliance_check.py` 强制 0 固件/0 Apple 文件泄露。

### 2.4 boot v2 与 TB378FC DTB 提取命令（真机实测后新增）

- **为什么必须是 boot v2**：真机 `fastboot boot installer.img` 实测时，boot v4 镜像会被 TB378FC 的高通 ABL 当成 GKI boot 镜像，强制加载磁盘上的原厂 `vendor_boot_a` + `init_boot_a` 并忽略镜像里的 ramdisk → 直接启动原厂 Android。`installer-build/` 已改为输出 **Android boot header v2**（kernel + ramdisk + 独立 DTB 段，AVB footer 与 `<= 96 MiB` 校验不变；上游参考 `tools/boot-hook.py::write_v2_boot`）。
- **从原厂 vendor_boot 提取 DTB（不上传 100 MiB 镜像的推荐路线）**——在 `foxshuoInstaller_v2/` 下执行（本机已验证）：
  ```bash
  mkdir -p out/installer-inputs
  python3 installer-build/build_installer.py \
    --extract-dtb-from-vendor-boot "/Users/fox/吉米项目/小新GT13刷macOS/原厂备份/vendor_boot_b.img" \
    --dtb-out out/installer-inputs/tb378fc.dtb
  # 产出：
  #   out/installer-inputs/tb378fc.dtb        509,324 B  (sha256 0a02660e4a466c33969c880a0d8cbd49a183d5d2dc2a82150f8462127ef2083f)
  #   out/installer-inputs/tb378fc.dtb.json   元数据（选中的 SunP DTB #7、源/归一化 msm-id）
  ```
  逻辑：解析 vendor_boot v4 的 dtb 段（15 棵串联 FDT），按根 `qcom,msm-id` 选中 TB378FC 的 SunP 树（`[639,65536]`、`compatible=["qcom,sunp"]`、`model="Qualcomm Technologies, Inc. SunP SoC"`），并把根 `qcom,msm-id` 归一化为四组 TB378FC SoC `[[639,65536],[639,131072],[16777855,65536],[16777855,131072]]`（同上游 `boot-hook.py::list_socs`，ABL 在任意 SoC 修订上都接受）。
- 然后把它作为私有 Release 附件上传（**只传 `tb378fc.dtb`，不要提交进仓库**），设置 `INSTALLER_DTB_URL`（和 `INSTALLER_DTB_SHA256` = 上面的 sha256）；或上传 `vendor_boot_b.img` 设置 `INSTALLER_VENDOR_BOOT_URL`。本地直接构建也可 `INSTALLER_DTB=out/installer-inputs/tb378fc.dtb` 或 `INSTALLER_VENDOR_BOOT=原厂备份/vendor_boot_b.img`。
- **GKI 内核 / init 核对（原厂 `.278` boot_a 内嵌 IKCONFIG）**：`CONFIG_USB_CONFIGFS=y`、`USB_CONFIGFS_ACM=y`、`USB_F_ACM=y`、`USB_LIBCOMPOSITE=y`（CDC-ACM gadget 内核自带）；`CONFIG_DEVTMPFS=n`、`CONFIG_VT=n`（无 devtmpfs/tty0，`init` 已改为 tmpfs `/dev` + `mknod`，并从 `/sys/class/tty/ttyGS0/dev` 建 `/dev/ttyGS0`）；默认 cmdline 带 `rdinit=/init foxshuo.installer=1 console=ttynull console=tty0 loglevel=7 ...`（`rdinit=/init` 被 GKI 的 `CONFIG_CMDLINE_EXTEND` 追加生效）。**注意**：原厂 DTB 的 USB 节点是 `compatible="qcom,dwc-usb3-msm"`，内核内建 `CONFIG_USB_DWC3_QCOM` 只匹配 `qcom,dwc3`，该 UDC 驱动来自 vendor_boot 的 `dwc3-msm.ko`（依赖 gcc-sun/clk-rpmh/rpmh-regulator/phy-msm-*-eusb2 等模块）；boot v2 不加载 vendor_boot 时若 `/sys/class/udc` 为空，需要把对应 `.ko` 用 `--modules DIR` 打进 initramfs——已由 §2.5 的 `ci/extract-vendor-modules.py` 最小集合（57 个，含 softdep/DT 依赖优先序与 pstore 桥接）实现。

### 2.5 GKI vendor 模块（点亮 `/dev/ttyGS0`，真机第二次实测后新增）

- **背景**：真机 `fastboot boot installer.img`（boot v2 + `tb378fc.dtb`）已不再回退原厂 Android，但停在 Lenovo Logo 且 45 s 无 `/dev/cu.usbmodem*`。核对原厂 `.278` GKI 的 IKCONFIG：`CONFIG_USB_CONFIGFS_ACM=y` 等 gadget 功能在内核里，但 **`CONFIG_USB_DWC3_QCOM` 只匹配 `qcom,dwc3`**，而原厂 DTB 的 USB 节点是 `qcom,dwc-usb3-msm`——UDC 驱动 `dwc3-msm.ko` 在 `vendor_boot_b.img` 的 vendor ramdisk 里（322 个模块），boot v2 不会加载 vendor_boot。
- **模块相容性**：`vendor_boot_b.img` 的模块 vermagic 为 `6.6.82-android15-8-maybe-dirty-4k`，内核是 `6.6.82-android15-8-g076ac12bde16-ab13715361-4k`；内核 `CONFIG_MODVERSIONS=y` 时 `same_magic()` 跳过版本号仅比 `SMP preempt mod_unload modversions aarch64`，且 `MODULE_SIG_FORCE=n`。静态核对：`module_layout` CRC `0x4e276f37` 与内核一致；选定集合的 `__versions` 符号 CRC 全部由内核或集合内模块提供（0 未解析）。`boot_b.img` 内核与 `boot_a_278.img` 逐字节相同，无需换内核。
- **最小集合 57 个**（`ci/extract-vendor-modules.py`，DTB USB provider 图含 `hwlocks`/`depends-on-supply` + stock `modules.dep` + `modules.softdep pre:` 闭包 + pstore 桥接）：原 53 个（`dwc3-msm`、`phy-msm-m31-eusb2`、`phy-msm-ssusb-qmp`、`eud`、`gcc-sun`、`clk-rpmh`、`tcsrcc-sun`、`qcom-pdc`、`qnoc-sun`、`icc-rpmh`、`rpmh-regulator`、`qcom_rpmh`、`cmd-db`、`qcom_aoss`、`arm_smmu`、`gdsc-regulator`、`pinctrl-sun`/`pinctrl-msm`、`qcom-scm`、`smem` 及其硬依赖闭包）+ **`qcom_hwspinlock`**（`smem` DT `hwlocks = <&hwlock 3>` / softdep `pre:`：缺它时 `qcom_smem_probe` 取锁失败直接 `-ENODEV`，aoss/rpmh/glink 整条链起不来、无 UDC）+ **`qcom-ipcc`**（`qcom,qti-pmic-glink` 的 `depends-on-supply`）+ **`phy-generic`**（`dwc3-msm` softdep `pre:`）+ **`qcom_dynamic_ramoops`**（把 `qcom,ramoops` 桥接为内置 ramoops，注册 `/sys/fs/pstore` + `/dev/pmsg0`；原厂 DT 只有 `qcom,ramoops` 没有 `ramoops`，不加载时 pstore 后端不注册，`/dev/kmsg` 重启即失）。共 4,512,568 B 原始 / 归档 730,842 B。`modules.load` 顺序：`qcom_dynamic_ramoops` 置首，`qcom_hwspinlock` 在 `smem` 前、`qcom-ipcc` 在 `qti_pmic_glink` 前、`phy-generic` 在 `dwc3-msm` 前、`qcom-pdc` 在 `pinctrl-msm` 前。
- **本机生成与上传**（在 `foxshuoInstaller_v2/` 下）：
  ```bash
  python3 ci/extract-vendor-modules.py \
    --vendor-boot "/Users/fox/吉米项目/小新GT13刷macOS/原厂备份/vendor_boot_b.img"
  # 产物：
  #   out/vendor-modules/                     57 个 .ko + modules.load（依赖优先序）+ MODULES.json + SHA256SUMS
  #   out/tb378fc-vendor-modules.tar.zst      730,842 B
  #   out/tb378fc-vendor-modules.tar.zst.sha256
  #     sha256 f5de9ca1e40ef191ac937db51d5fca3b8aeb75bac57965a51d6b1ad984c4fbd4
  # 兜底：加 --all 打包 vendor ramdisk 里全部 322 个模块（30.5 MB 原始 / 7.3 MB gzip）
  gh release upload private-inputs-2027-01 out/tb378fc-vendor-modules.tar.zst \
    --repo <owner>/<private-repo> --clobber
  ```
  然后设置 Secret `VENDOR_MODULES_URL`（该附件直链）与 Variable `VENDOR_MODULES_SHA256`。本地直接构建可 `INSTALLER_MODULES_DIR=out/vendor-modules bash ci/build-installer.sh`（`build-installer.sh` 也会自动采用 `out/vendor-modules`）。`init` 优先按 `modules.load` 顺序 `insmod`（结果含内核 stderr/rc 逐条写日志，失败不退出），加载 `qcom_dynamic_ramoops` 后建 `/dev/pmsg0` 把启动日志镜像进 pstore，记录 `/sys/class/udc`+`state`、extcon、`usb_role`、`devices_deferred` 与过滤后 dmesg，并把 `usb_role/*/role` 主动写 `device`；无 `modules.load` 时退回最多 24 轮 insmod。真机失败后暖重启回已 root 的 Android/GSI 可读 `/sys/fs/pstore/pmsg-ramoops-0` 与 `console-ramoops-0`（Android 侧未加载 `qcom_dynamic_ramoops.ko` 时 root 手动 `insmod` 一次；原厂 `CONFIG_DEVMEM=n`，不能裸读 `0xc2000000`）。提取出的 `.ko` 属原厂二进制，只能放在 `out/`（已 gitignore `*.ko`），脚本也会拒绝写入仓库 `out/` 以外的位置。

---

## 三、触发顺序（首次试跑）

1. **推分支**（`push` 或 PR）→ 自动触发 `installer.yml`：
   - `matrix-plan`（ubuntu-24.04）：默认输出 `["ubuntu-24.04"]`；只有 `workflow_dispatch` 且勾选 `run_macos_jobs=true` 时输出 `["ubuntu-24.04","macos-15"]`。
   - `unit-tests`：默认只在 ubuntu-24.04 跑全部单测 + 合规门禁（范围 `resources ci pins installer-build src`）。**先确认这个全绿再往下**。
   - `host-dry-run`：默认只在 ubuntu-24.04 跑 `install.sh` 的 `--self-test`、三模式 `--dry-run`、以及全部构建脚本 `bash -n`。
   - `windows-entry-check`：`install.cmd` 结构检查（CRLF、ASCII batch、`#PS_BEGIN/#PS_END`、括号平衡、无 flash/set_active、含 `python-embed`/`host-run`）。
   - 注意：PR 也会触发 `prebuilt.yml`（`pull_request` 事件）；若 secrets 未配好，`build-installer` 会把“缺少私有输入”作为明确错误报出来。
2. **配好 §二 的 Secrets / Variables**。
3. **Actions → “prebuilt” → Run workflow**（`workflow_dispatch`），首次勾选 `force_devkit = true`，`run_macos_jobs` 保持 `false`（默认只跑 ubuntu-24.04）：
   - `devkit-check`（ubuntu）：`lookup-only` 探测 3 个私有缓存键；miss → 进入下一步。
   - `devkit-extract-linux`（ubuntu-24.04，默认）：解包 `secrets.DEVKIT_ARCHIVE_URL`（需含 `iPhoneOS26.5.sdk/`、`MacOSX26.1.sdk/`、`kdk/` 头文件），按 `pins/devkit.lock.toml` 校验 → `actions/cache/save` → 清临时文件。不依赖 Xcode/macOS。
   - （可选）勾选 `run_macos_jobs=true` 时才出现的 Mac 作业：`devkit-extract`（macos-15，从 runner Xcode 取 SDK + `KDK_URL`）、`swift-apps`（macos-15）、`host-tools-macos`（macos-15，`darwin-arm64`/`darwin-x86_64`）。
   - `host-tools`（ubuntu-24.04，必需）：只编 `linux-x86_64`（`mkapfs`/`apfsck`/`lzfse`/`lz4`）→ `manifest.json` 自检 → artifact `host-tools-linux-x86_64`。
   - `build-prebuilt`（ubuntu-24.04）：恢复私有缓存 → 下载必需 `host-tools-linux-x86_64` 到 `out/host-tools`（`verify-one linux-x86_64`）→ 若 Mac 作业被跳过则从 `secrets.MAC_BUNDLE_URL` 下载并校验 `SHA256SUMS`，把 `swift-apps/` 与 `host-tools/darwin-*` 展开到 `out/`（darwin 目录有则 `verify-one`，无则标注 optional）→ 确认 `out/swift-apps` 非空 → 从 `secrets.BUILD_EXTRAS_URL` 下载 build extras、校验 `SHA256SUMS`，把 `apple/` 合并到 `inputs/apple/`、`vendor-fw/` 合并到 `firmware/vendor/zhiyu/`（仅编译期）→ `tools/build prebuilt` 交叉编译 → 4 个确定性 `tar.zst` + `prebuilt-manifest.json`（kext 数自动统计）+ `PREBUILT-SHA256SUMS` → 合规门禁 → artifact `prebuilt-dist` → `if: always()` 清理 `inputs/`、`out/build-extras` 与 `firmware/vendor/zhiyu/*`（保留 `README.md`）。
   - `build-installer`（ubuntu-24.04）：下载 `prebuilt-dist` → 校验/合规 → **拉取私有输入**（`fetch-installer-inputs.sh`）→ 跑 `ci/build-installer.sh`（内部：准备/复用 arm64 sysroot → `installer-build/build_installer.py` → 生成 `installer.img` 96 MiB + `installer-build.json` → 校验嵌入 SUMS → 追加 `installer.img` 到 SUMS → 合规 + selfcheck）→ artifact `release-dist`。
   - `stage-release`（ubuntu-24.04）：下载 `release-dist` → `ci/stage-release.sh` 组装发布包（`install.sh`、`install.cmd`、`installer/foxshuo/`、`python-embed/`、`udev/`）→ 合规 → artifact `release-bundle`。
4. **检查产物**（Actions 页面下载 artifact，或本地对照）：
   - `release-dist`：`installer.img`（= 100,663,296 B）、`installer-build.json`、4 个 `zhiyu-prebuilt-*.tar.zst`、`prebuilt-manifest.json`、`PREBUILT-SHA256SUMS`。
   - `release-bundle`：上述全部 + `install.sh` + `install.cmd` + `installer/foxshuo/*.py` + `python-embed/`（含 `python.exe`、`python312._pth` 指向 `..\installer`）+ `udev/70-foxshuo-tb378fc.rules`。
   - 本地快速复核（在下载的 bundle 里）：
     ```bash
     python3 -c "import hashlib,pathlib;print(hashlib.sha256(pathlib.Path('installer.img').read_bytes()).hexdigest())"   # 对照 SUMS 的 installer.img 行
     sheet=$(python3 -m json.tool installer-build.json | head -40)    # 记录 kernel_origin / dtb_sha256 / cmdline / image_sha256
     bash install.sh --self-test
     python3 -m unittest discover -s tests -p "test_*.py"            # 若连同 tests/ 一起在发布仓库里
     ```
5. **打 tag `vX.Y.Z` 并 push** → `prebuilt.yml` 走 `release` 作业：下载 `release-bundle`，`gh release create/upload release/*`，只发布公开产物。

---

## 四、首次试跑最可能出问题的 6 个观察点（按概率排序）

1. **`ci/fetch-installer-sysroot.sh`（apt arm64 ports）**：`dpkg --add-architecture arm64` + `ports.ubuntu.com` 源在 runner 镜像上可能有镜像/签名差异；`f2fs-tools` 在 noble 里 `resize.f2fs` 的路径若不是 `/usr/sbin/resize.f2fs` 需在 `installer-build/build_installer.py` 的 `TOOLS` 里补候选（已容忍 `usr/sbin|sbin|usr/bin`）。若实在拉不到，可先用 `INSTALLER_SYSROOT` 指向自备的 arm64 rootfs。
2. **私有输入与 Mac 包**：`STOCK_BOOT_A_URL` / `INSTALLER_KERNEL_URL` / `INSTALLER_DTB_URL` 缺失或链接过期 → `fetch-installer-inputs.sh` 会给出明确 `ERROR: ...`；若日志出现 `private GitHub Release assets need PRIVATE_ASSET_TOKEN`，说明 URL 指向私有 Release 但 token 未配或权限不足（需要私有资产仓库的 `Contents: read`）。默认路径下：
   - `DEVKIT_ARCHIVE_URL` 未配/归档缺少 SDK 或 `kdk/` 目录 → `devkit-extract-linux` 报 `DEVKIT_ARCHIVE_URL` 相关错误（不会自动跑去开 Mac runner）；归档内 `SDKSettings.json` 与 `pins/devkit.lock.toml` 不一致会直接 pin mismatch。
   - 未勾 `run_macos_jobs` 且未配 `MAC_BUNDLE_URL` → `build-prebuilt` 明确报 `macOS jobs were skipped and secrets.MAC_BUNDLE_URL is not set`；`MAC_BUNDLE_URL` 的 `SHA256SUMS` 校验失败/缺 `host-tools/darwin-*` 也会在 `out/mac-bundle` 步骤直接失败。
   - 未配 `VENDOR_MODULES_URL` 且无 `INSTALLER_MODULES_DIR` → `fetch-installer-inputs.sh` 警告且 `installer.img` 会带 0 个模块（`build.json` `rootfs.modules=0`），真机不会出现 `/dev/ttyGS0`；外层 `VENDOR_MODULES_SHA256` 不匹配或内层 `SHA256SUMS` 不匹配会直接失败。
   - 未配 `BUILD_EXTRAS_URL` → `build-prebuilt` 明确报 `secrets.BUILD_EXTRAS_URL is not set`；归档缺 `apple/26C91/kernelcache.release.mac17j` / `vendor-fw/` / `SecParti.cfg` 或 `SHA256SUMS` 校验失败会在 `Build Kernel` 之前的 extras 步骤直接失败；若绕过步骤，`ci/build-prebuilt.sh` 也会在调 `tools/build prebuilt` 前按 `pins/kernel-build.lock.toml` 预检并给出同样可操作的报错。
   - `PRIVATE_ASSET_TOKEN`/`MAC_BUNDLE_URL`/`BUILD_EXTRAS_URL`/`DEVKIT_ARCHIVE_URL` 的 owner/repo/tag/asset 拼写错误同样会体现在下载失败日志中。`*_SHA256` 不匹配会立刻失败并删除文件。
3. **`build-prebuilt` 与上游接口（已对齐）**：`ci/build-prebuilt.sh` 只调用真实存在的子命令 `FOXSHUO_ZHIYU_SOURCES_ONLY=1 python3 tools/build prebuilt --inputs "$INPUTS" --output "$BUILD" --dist "$UPSTREAM_DIST"`（`--output`/`--dist` 在仓库外，默认 `${RUNNER_TEMP:-/tmp}/foxshuo-build/...`），不再调用不存在的 `drivers`，也不调用会触发 `collection()`（需要 Apple 13 GiB desktop kernelcache）的 `boot`/`wifi`/`rotate`。staging 路径逐字对应 `tools/build-support/prebuilt.py pack()`：`$BUILD/builder/out/k27/kernel.macho`、`$BUILD/{native-kexts,persistent-kexts}`、`$BUILD/graphics/{TurnipMetal.bundle,adreno-firmware,erhai-metal-probe}`、`$BUILD/{utilities,wifi,rotate,krunkit}/install`。
   **额外编译输入（已由 `secrets.BUILD_EXTRAS_URL` 私有归档提供）**：`tools/build prebuilt` 的 `_ensure_source_products()` 需要 ① Apple `desktop_collection` 成员（`inputs/apple/26C91/kernelcache.release.mac17j`，`ensure_display_abi()` 用）与 ② `firmware/vendor/zhiyu/` 板级原厂固件（`SecParti.cfg` 及 WCN7860、Adreno830、Sm8750Video、audio、novatek、sensors；`FOXSHUO_ZHIYU_SOURCES_ONLY=1` 下 `firmware()` 本身被跳过，但 `wifi.py`/`graphics`/KEXT 编译仍读取这些文件）。公开仓库按合规只带 `firmware/vendor/zhiyu/README.md`，所以这两类由 `ci/pack-build-extras.sh` 在本机打包、经 `secrets.BUILD_EXTRAS_URL` 在 `build-prebuilt` 中临时展开，`if: always()` 清理步骤删回只剩 `README.md`，保证不提交、不进 artifact、不进 `dist/`。
   **`FOXSHUO_ZHIYU_SOURCES_ONLY=1` 精简模式（已接入，上游对齐）**：`ci/assemble-publish-repo.sh` 在输出树的 `tools/build-support/prebuilt.py` 注入该分支（与发布仓库提交 `6fb2e69` 逐字节一致）：`_ensure_source_products()` 只做 `graphics`/`utilities`/`wifi`/`rotate`，跳过 `firmware()`（OnePlus 专属 UEFI/vendor）、`stage0()`、`boot_device_tree()`、`krunkit`；`pack()` 只写 `prebuilt-manifest.json`（`{'mode': 'zhiyu-sources-only'}`）后返回。`ci/build-prebuilt.sh` 以 `FOXSHUO_ZHIYU_SOURCES_ONLY=1 python3 tools/build prebuilt ...` 调用，并且：完整 `erhai-prebuilt-*.tar.zst` 仅 `PREBUILT_SKIP_BUILD=1` 时要求；`krunkit/install` 改为可选（存在才拷，提交 `3aec35d`）；staged `utilities/install/usr/local/bin/{erhai-bt-probe,erhai-abi-probe}` 调试探针会被删除（`erhai-metal-probe` 保留）。因此上游 `tools/installer-build` 不再在 CI 中执行，也无需它的 Ubuntu 内核/包输入；CI 仍需 SDK/KDK 私有缓存、`BUILD_EXTRAS_URL`（kernelcache + vendor 固件）与 `MAC_BUNDLE_URL`。另外 `tools/build` 的 v2 overlay 在组装脚本中注入 3 行 `INPUTS/kdk` 复用逻辑（`build_kernel_fresh` 直接用 `inputs/kdk` 头文件，不再下载 KDK dmg），且 `tools/installer-build` 文件仍保留。
4. **Windows：`install.cmd --self-test` 与 `host-run --dry-run`** 仍未在真实 Windows 上跑过（本机是 macOS）；`python-embed` 解包与 `._pth` 已在本机验证过字节与路径，但 COM 口实收（`WindowsSerialPort`）需真机验证。
5. **`installer.img` 真机启动**：hybrid 路线（原厂 `.278` kernel + 我们的 initramfs）是否被 ABL 以 `rdinit=/init` 拉起、configfs gadget 是否出现 `/dev/ttyGS0`、`resize.f2fs`/`e2fsck` 是否在 ramdisk 中可执行——全部只能在真机 `fastboot boot`（免刷）验证，CI 无法覆盖。
6. **合规门禁**：`installer-build.json` 已删除构建机绝对路径（只写文件名），但因新增了文件若触发 `BUILD-PATH`/`FORBIDDEN-TEXT`，优先看 `compliance_check.py --json <dist>` 的 `violations` 里具体文件与匹配片段。

---

## 五、本地已做的预检（推之前可重跑）

```bash
cd stage4/foxshuoInstaller_v2
python3 -m unittest discover -s tests -p "test_*.py"       # 278 tests：本机 277 pass / 0 fail / 1 skip（无 PyYAML）
python3 ci/compliance_check.py src resources ci pins installer-build
bash -n ci/build-prebuilt.sh ci/build-installer.sh ci/stage-release.sh \
        ci/fetch-python-embed.sh ci/fetch-installer-sysroot.sh ci/fetch-installer-inputs.sh \
        ci/private_download.sh ci/devkit/extract-devkit.sh
bash -n ci/build-host-tools.sh ci/build-mac-bundle.sh ci/pack-build-extras.sh ci/assemble-publish-repo.sh
python3 ci/extract-vendor-modules.py --vendor-boot 原厂备份/vendor_boot_b.img   # 本机实跑：57 modules + tar.zst
bash -n ci/devkit/extract-devkit.sh ci/devkit/verify-cache.sh
python3 tests/check_install_cmd.py src/scripts/install.cmd
python3 -m unittest tests.test_ci_tools -v                  # 含 mac bundle / devkit 归档 / 平台选择校验
bash src/scripts/install.sh --self-test
bash ci/build-host-tools.sh --platform darwin-arm64       # 本机实跑通过（lzfse/lz4 + manifest）
bash ci/assemble-publish-repo.sh --out <新的空目录>        # 本机实跑：合规 PASS，列出 osk 硬编码 BLOCKER
```

本机（macOS）已实跑通过：`fetch-python-embed.sh`（真实下载 + sha256 校验 + 解包 + `_pth`）、`stage-release.sh`（夹具 dist → 64 files / 21.6 MiB 合规 PASS）、`build_installer.py` + `ci/build-installer.sh`（合成 sysroot/kernel/DTB → 96.00 MiB 的 `installer.img`，AVB 与 boot signature 校验通过，嵌入 SUMS 校验通过）、`build-host-tools.sh`（darwin-arm64 / darwin-x86_64 真实编译 + `host_tools.py verify-one` PASS；linux 分支待首次 ubuntu 云端验证）、`assemble-publish-repo.sh`（真实上游工作树 → 1610 文件 / 29 MiB，固件二进制零拷贝，合规模块 PASS）。
本机参考夹具说明：`test_zhyb_from_raw_parts_equals_reference_payload` 已修复——`kernelcollection-persistent.bin` 于 22:24 重建后，原始部件测试改为对照同一 KC 重新生成的 `zhiyu-boot-26C91-tm130-dualboot-boxmenu-avb.img`（22:36，SHA-256 `de1fd60d…`，压缩 kernel 23,959,921 B，逐字节一致）；18:45 的已验证 `zhiyu-boot-26C91-foxshuo-dualboot-boxmenu-avb.img`（`019ba2a9…`）继续用于其自带的逐字节复现用例。

## 六、发布仓库组装脚本 `ci/assemble-publish-repo.sh`

```bash
# 在 foxshuoInstaller_v2/ 下：
bash ci/assemble-publish-repo.sh --out /path/to/new-repo
# 可选：--source <voiddel_26c91>  --overlay <foxshuoInstaller_v2>
#       --bento-dir <menu_*.rgb565 目录>  --apps-dir <含三个 app 子目录>  --version X.Y.Z
```

- 只读源目录与 overlay；`--out` 必须是新目录或空目录（非空直接拒绝，退出 2）。
- 上游按 §1.1 白名单拷贝（`tools/`（含上游 `tools/installer-build`、`tools/build-support/prebuilt.py`）、`boot/`、`drivers/`、`image/`、`userland/`、`boards/`、`pins/`、`LICENSES/`、`LICENSE`、`NOTICE`、`kernel/config/desktop-kc-keep.txt`、`kernel/patches/` 整目录、`firmware/{boot-manager,erhai,diagnostic,ufs-loader}` 开源 UEFI 源码/补丁）；拷贝后只改输出目录、不动源树：
  - `$OUT/tools/build` 注入 3 行 `INPUTS/kdk` 复用逻辑；
  - `$OUT/tools/build-support/prebuilt.py` 注入 `FOXSHUO_ZHIYU_SOURCES_ONLY=1` 分支（`_ensure_source_products()` 与 `pack()` 两处，`ast.parse` 校验；锚点缺失/不唯一直接失败；与提交 `6fb2e69` 逐字节一致）。
  - `firmware/` 仅拷 4 个开源 UEFI 目录 + `vendor/zhiyu/README.md`（工作树里被删时从 `git HEAD` 只读恢复），原厂固件二进制绝不复制；拷贝后断言 `firmware/vendor/` 只有 `zhiyu/README.md`、`firmware/` 无白名单外文件且无 `.mbn/.mdt/.bin/.elf/.fw/.pack/.img`、`boot/` 无 `.mbn/.mdt/.elf`。
- 写 `.gitignore`（基线取 overlay 的 `.gitignore`，其次上游的），并确保含 `out/`、`inputs/`、`firmware/vendor/zhiyu/*`、`!firmware/vendor/zhiyu/README.md`（缺则按行补齐）。
- overlay v2：`.github/workflows/`、`src/`、`ci/`、`installer-build/`、`resources/`、`pins/`（与上游 pins 合并）、`tests/`、`docs/`；清理 `__pycache__`/`*.pyc`/`.DS_Store`。
- 写 `VERSION`（v2 版本）；自动处理 §1.3 的 `boot/bento/`（`menu_*.rgb565`、`stage0_bento_zhiyu.c`、`zhiyu-xnu-shim.bin`、`zhiyu.hw.dtb`）与 `apps/*`（含 `osk_v110` → `ErhaiTouchKeyboard`、`EldenIcon.swift`）。
- 结束前跑 overlay 目录合规门禁 + 全部 `bash -n` + 拷贝树本机路径扫描（对 `apps tools boot drivers image userland boards kernel pins resources ci installer-build src` 跑 `grep -rInE '/(Users|home)/[A-Za-z0-9_.-]{2,}/'`，`tests/`、`docs/` 因含测试夹具串不扫），打印 `notes` / `MISSING` / `BLOCKERS`：缺失项或本机路径残留时退出 3 并给出 `NOT READY`，全部就绪退出 0（`READY`）。
- 本机路径残留（已修复）：上游工作树未跟踪文件 `voiddel_26c91/image/apfs_mac.py:10` 原写死 `DEFAULT_APFSPROGS = Path("/Users/<name>/.../stage4/build_26c91/apfsprogs")`，已改为 `Path(os.environ.get("APFS_PREBUILT_DIR") or Path(__file__).resolve().parent / "apfsprogs")`；`apps/`、v2 源码与文档均无本机路径。
