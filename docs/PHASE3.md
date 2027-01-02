# Phase 3 进展与说明（boot_a 纯 Python 合成签名 + CI 预编译 + 合规门禁）

> 更新：2027-01-01　目录：`stage4/foxshuoInstaller_v2/`（未改动 `stage4/foxshuoInstaller/`、`voiddel_26c91/`、`原厂备份/`）
> 验证命令：`python3 -m unittest discover -s tests -p "test_*.py"` → **80 tests OK（1 skipped：本机没装 PyYAML，工作流 YAML 用 ruby 另外校验通过）**

## 1. 固件清单：多版本摘要白名单（Task 1）

- `resources/firmware/tb378fc.toml`：每个文件改为 `sha256 = [ "…", … ]`；`firmware.py` 的 `load_manifest()` 接受字符串（兼容旧格式）或列表，`verify_dir()` 只要命中列表里**任一**摘要即 `ok`，报告里带 `accepted=N`。
- **实测结论（与复核意见不同，按证据说明）**：本机 `.169`（`vendor-fw-zhiyu-TB378FC-169.zip` 内字节）与 `.278`（`vendor-fw-zhiyu-278/`，来自 slot_a `.278` 的 vendor_a 只读提取）的 `gen80000_zap.mbn` 与 `vpu35_4v.mbn` **哈希完全相同**：
  - `zap.mbn`：`d1495cb14cdf8baa009803285282f9298f433fe306569480ed9870a8f39cd656`（两边一致）
  - `vpu35_4v.mbn`：`38a2a23c137efc3d6a7b711983cd059d886c0c5f5cce080a95b31bd224473655`（两边一致）
  - 日志 `logs/36_slot_a_278_extract.log` 记录 `.278 == .169 ? True`、`.278 == .252 ? False`；真正不同的是 **`.252`**（zap `5555a2410ef5ed34…`、vpu `523468f5bc86d740…`），本机没有 `.252` 的文件，未凭日志数字硬收。
- 新增测试：列表格式解析、命中第 2 个摘要仍通过、全不命中严格失败/宽松 `unlisted`、旧单字符串格式兼容、`.278` 提取件能被白名单命中。
- 后续若收到别的版本：只需把实测摘要追加进对应文件的数组（不要删旧的）。

## 2. `boot_pack.py`：无模板、纯 Python 合成 + AVB 签名（Task 2）

`src/installer/foxshuo/boot_pack.py`（零第三方依赖，纯标准库）：

| 能力 | 实现 |
| --- | --- |
| 96.00 MiB `boot_a` 合成 | 取原厂 `.278` `boot_a` 的 v4 头页（仅改 `kernel_size`）与内核（36,456,960 B）；纯代码埋入：`+0x04` code1 → `b 0x2360000`（编码 `0x148D7FFF`）、`+0x10` `image_size = 0x6000000`、`0x2360000` stage0 bento（bento 自身 208 B 元数据块 `+0x90` 由代码填写：`stage0_offset / orig_code1 / macos_offset / SPMI / fb / img_mac / img_and / ppid / 默认 macOS`）、`0x2362000` 与 `0x270b000` 两帧 1752×1095 RGB565 选单图、`0x2c00000` ZHYB 载荷；尾部补零到 vbmeta |
| ZHYB 载荷 | 解析/校验/重建头（1072 B，cmdline 1024 字节槽）；`build_zhyb()` 可从小 KC + ADT + seed + trust 直接出包（`lz4 -9 -BI --no-frame-crc --content-size`，需 `lz4` CLI；用户端不压缩，用预编译载荷）；`find_zhyb()` 能跳过压缩数据里的假 `ZHYB` 魔数 |
| ADT System UUID 动态替换 | `read_system_uuid()` / `replace_system_uuid()` 按 `<key>UUID</key><string>…</string>` 定位（唯一匹配才允许替换，长度不变原位覆盖），`Zhyb.with_system_uuid()` 直接改载荷里的 ADT |
| `boot-args` 校验与红线 | `build_cmdline(debug=False)` → **984 B，不含 `sm8750-usb-shell`**；`debug=True` → 1003 B，含 `sm8750-usb-shell=1`（与已验证镜像逐字节相同）；强制包含 `erhai-backlight=2`、`sm8750-usbhost=1`、`sm8750-usb-handoff=1`、`sm8750-usb-smmu=2`、`zhiyu-double-tap=1`、`erhai-buttons=1`、`sm8750-torch=2`、`sm8750-sensors=1`、`sm8750-rotate=3`、`sm8750-sleep-wake=0x5`；总长 `<1024 B`、ASCII；`cmdline_problems()` 检查缺失/篡改/重复/非 ASCII/超长/非 debug 带 shell；`build_boot_a()` 对显式传入的 cmdline 同样执行该检查 |
| 纯 Python AVB | 自己解析 PKCS#8/PKCS#1 RSA-4096 私钥（DER），按 `AvbRSAPublicKeyHeader + n + rr` 构造公钥 blob，按 avbtool 1.3.0 的格式写 `AvbHashDescriptor`（salt 32 B、digest、partition_name）、`AvbPropertyDescriptor`（os_version=15、security_patch=2025-06-05）、`AvbVBMetaImageHeader`、auth/aux 块 64 字节对齐、vbmeta 放内容末尾、64 B `AvbFooter` 放 `partition_size-64`；RSA 签名 = PKCS#1 v1.5 + SHA-256 DigestInfo；`avb_verify()` 独立复核 hash/签名/描述符/密钥一致性 |
| CLI | `foxshuo boot-cmdline [--debug|--check …]`、`boot-info --image`、`boot-verify --image [--key]`、`boot-build …`（见 §5 示例） |
| 密钥 | `resources/keys/avb_testkey_rsa4096.pem` + `NOTICE.txt`（公开测试密钥，随包分发供本机签名，非机密） |

### 验证结果（本机实测）

- **逐字节复现已验证的 `zhiyu-boot-26C91-foxshuo-dualboot-boxmenu-avb.img`**：用原厂 `boot_a_278.img` + `stage0_bento_zhiyu.bin` + 两张 RGB565 帧 + 参考镜像里的 ZHYB 载荷与 salt + `debug=True`（1003 B cmdline）→ 产物与参考镜像 **100,663,296 字节完全一致**，SHA-256 = `019ba2a9c36275234066a5eada2d9986bc1f9bdf0b5582943de7c0ea5f1b7ae3`。
- **从原始部件重建 ZHYB 再重建整图**：用当前 `kernelcollection-persistent.bin`（114,884,608 B，22:24 重建后）+ 参考 ADT + seed + trustcache 调 `build_zhyb()`，压缩后的 kernel 数据（23,959,921 B）与由同一 KC 重新生成的参考镜像 `zhiyu-boot-26C91-tm130-dualboot-boxmenu-avb.img`（22:36，SHA-256 = `de1fd60d368cd8c9ecb4b8bfe1d7544f7fbdad992069c23230262a950125ba30`）**逐字节一致**，拼出的整张 `boot_a` 同样与该参考完全一致；旧的 18:45 `boxmenu-avb.img`（对应重建前 KC，压缩数据 23,959,578 B）仍用于历史逐字节复现用例。
- **AVB 交叉验证**：本机 `stage4/voiddel_26c91/tools/build-support/avbtool.py verify_image --key resources/keys/avb_testkey_rsa4096.pem` 对合成镜像返回 `Successfully verified footer and SHA256_RSA4096 vbmeta struct` 与 `Successfully verified sha256 hash`；公钥 sha1 = `56edcd4e3249982cc961ef62b20f5f4af9d94c5d` 与 avbtool `info_image` 一致。
- **默认（发布）重建**：同一输入不传 `--debug` → 长度 96.00 MiB 不变、ZHYB cmdline 984 B 且无 `sm8750-usb-shell`、其余布局与非 cmdline/vbmeta 区域逐字节不变、`avb_verify` 通过；传 `--system-uuid` 后 ADT 内 UUID 替换且旧 UUID 不再出现。
- **单测**：`tests/test_boot_pack.py` 25 个用例（cmdline 策略、ZHYB、UUID、AVB 篡改/换钥/参数错误、合成布局与坏输入、参考逐字节复现），全绿。

## 3. GitHub Actions CI + 预编译打包 + 合规门禁（Task 3）

新增文件：

```
.github/workflows/prebuilt.yml     devkit-check → devkit-extract → swift-apps → build-prebuilt → build-installer → release(tag)
.github/workflows/installer.yml    ubuntu/macos 单测 + install.sh A/B/C dry-run 矩阵 + install.cmd 静态检查
pins/devkit.lock.toml             SDK/KDK pin（目录名、SDKSettings sha256、KDK dmg sha256、固定镜像、cache key）
ci/keys.py                        从 pin 生成 cache key / 目录 / sha，写 $GITHUB_OUTPUT
ci/devkit/extract-devkit.sh       macos-26：从 runner 预装 Xcode 找 iPhoneOS26.5.sdk / MacOSX26.1.sdk 并校验 pin；
                                  KDK 用 secrets.KDK_URL 下载校验 sha 后调 tools/build-support/kdk-headers.py 只抽头文件；
                                  可选 secrets.DEVKIT_ARCHIVE_URL 私有预打包直链加速；未设置/失败时回退本机提取；不用 APPLE_ID
ci/devkit/verify-cache.sh         校验缓存目录 pin、头文件-only（禁止 .a/.dylib/.o/.dmg/.ipkg）
ci/build-swift-apps.sh            macos-26：编译我们自己的 Swift 应用（foxshuoControl/foxshuoCamera/ErhaiTouchKeyboard）
ci/build-prebuilt.sh              ubuntu：恢复的 SDK/KDK 放 inputs/ → 调 tools/build 交叉编译 → 归集 stage/{kernel,kexts,userland,boot} → 打包 → 合规
ci/build-installer.sh             ubuntu：tools/installer-build 内嵌 PREBUILT-SHA256SUMS 出 installer.img → ≤96 MiB 校验 → 追加 installer.img 到 SUMS → 合规
ci/package_prebuilt.py            确定性的 tar.zst（固定 mtime/uid/gid/排序）+ prebuilt-manifest.json + PREBUILT-SHA256SUMS + selfcheck
ci/compliance_check.py            零闭源/零固件/零隐私门禁（可扫目录 / .tar / .tar.zst）
```

要点：

- **私有 devkit 缓存**：3 个 cache（`zhiyu-devkit-ios-26.5-v1`、`zhiyu-devkit-macosx-26.1-v1`、`zhiyu-devkit-kdk-26.5.2-25F84-v1`）只在 `devkit-extract`（macos-26）里产生并 `actions/cache/save`；该 job **没有任何 upload-artifact**，最后 `if: always()` 清理 `inputs/`；缓存 7 天淘汰后下次 `devkit-check` 的 lookup-only 未命中会自动重新触发提取（`workflow_dispatch` 的 `force_devkit` 可强制）。
- **公开产物**：`zhiyu-prebuilt-{kernel,kexts,userland,boot}.tar.zst` + `prebuilt-manifest.json` + `PREBUILT-SHA256SUMS`（+ `installer.img`，tag 时发 Release）。
  - `kexts` 包数量**自动统计**：`discover_kexts()` 数 `native-kexts/*.json` 且有同名对象（或无扩展名/`.o`）的成对项；只有 json 没有对象的记入 `kext_unlinked_json` 不计入（本机旧 build 目录就是 30 对 + 1 个 `Sm8750UsbHostStackA2.json` 无对象；新的 CI 编译结果按实际产物写 manifest，不写死 31）。
  - 打包是**确定性**的：排序、`mtime=1794009600`、uid/gid=0、uname/gname 空、文件 mode 只保留可执行位；同输入两次打包字节一致（有测试）。
- **合规门禁**规则：`APPLE-SDK-FILE`（`*.sdk`/`SDKSettings.json`/KDK 树）、`APPLE-OS-IMAGE`（`.dmg/.ipsw/.aea/.xip/.pkg`）、`KERNELCACHE`（kernelcache/kernelcollection/dyld_shared_cache）、`STOCK-FIRMWARE`（`.mbn/.mdt/.elf`、`regdb.bin`、`bdwlan*`、`amss*`、`adsp*`、`gen80000_*`、`vpu35*`、`novatek_ts_fw*`、`aw882xx*`、`*sensors*.pack` 等）、`IDENTITY`（`IDENTITY.BIN`/`persist*.img`）、`BUILD-PATH`（文件内容里出现 `/Users/<name>/` 或 `/home/<name>/`）、`FORBIDDEN-TEXT`（`--forbid` 追加，如真实姓名/序列号）。本项目自己的 `menu_*.rgb565`、`avb_testkey_rsa4096.pem`、`avbtool.py` 明确放行。`package_prebuilt.py package` 结束会自己跑一遍门禁，失败直接 Ctrl-C 级别退出。
- **CI 中尚未接通的接口（如实说明）**：`ci/build-prebuilt.sh` 认的是发布仓库里 fork 后的 `tools/build` 子命令（`kernel / drivers / stage0 / boot / graphics / utilities / wifi / rotate / torch / dp / camera` 及产物路径 `builder/out/k27/kernel.macho`、`native-kexts/`、`boot/zhiyu-xnu-shim.bin`、`boot/zhiyu.hw.dtb`）；`v2` 目录目前只有安装器核心，**这些子命令和 `boot/bento/menu_*.rgb565`、`apps/`、`tools/installer-build --kernel-source hybrid` 参数要等发布仓库合并 `tools/`、`boot/`、`apps/` 后才存在**。在此之前 `prebuilt.yml` 的编译 job 会在 `require` 处明确报出缺哪个产物，不会产出半成品。`ci/package_prebuilt.py`、`ci/compliance_check.py`、`ci/keys.py` 和 `installer.yml` 已在本机全部实测通过。
- 工作流 YAML 已用 Ruby YAML 解析通过（本机 Python 无 PyYAML，测试里对该用例 skip）。

### `installer.img` 内核方案评估（任务要求：评估复用 `boot_a_278.img` + `vendor_boot_b.img` 原厂内核配精简 initramfs）

| 方案 | 做法 | 96 MiB 预算 | 风险/结论 |
| --- | --- | --- | --- |
| **H（默认，`INSTALLER_KERNEL=hybrid`）** | 复用原厂 `.278` 的 `boot_a` 内核（已带 TB378FC 的 UFS/显示/电源/触控基础驱动）+ `vendor_boot_b` 的 GKI 模块与 DTBO（同版本 vermagic 匹配）+ 我们自己的精简 initramfs（busybox + Python 3 + USB ACM gadget + `/opt/erhai/src`） | 内核 34.77 MiB + initramfs 约 25–35 MiB（视 Python/源码裁剪），合计 < 96 MiB，余量 25 MiB+ | **推荐主路线**：不需要新写 DTB/驱动，复用原厂启动链；但 stock Android 内核能否把我们的 `/init` 当 first-stage 拉起、以及 fbcon/触摸/串口 gadget 是否够用，**必须真机 `fastboot boot` 验证**。CI 里由 `build-installer.sh` 的 `--kernel-source hybrid` 走这条。现阶段未产出镜像（缺 `tools/installer-build` fork 与真机） |
| M（`INSTALLER_KERNEL=mainline`） | Ubuntu/主线 SM8750 内核（上游 onepluspad 的 `linux_boot` 路线）+ 自写 zhiyu DTB | 内核 ~20 MiB + initramfs ~30 MiB，更宽裕 | **备选/研发线**：本机没有 `tb378fc-ubuntu` 的 DTS/DTB 与显示/触控/UFS 驱动，上游 `ubuntu-pad2pro-v1.0.2-setup-boot.img` 是 OnePlus 的；不保证能点亮 TB378FC 的屏和触摸。留作 `INSTALLER_KERNEL=mainline` 选项 |
| X 排除 | 原样用 `boot_a_278.img` 整包当 installer | — | 不行：它只启动 Android 原厂系统，不会运行我们的 init/事务代码 |

## 4. 本轮未做/限制

- 没有真机连接：本轮**没有任何 fastboot/刷写操作**；`installer.img` 未实际产出（本机没有 Linux 构建环境与 fork 后的 `tools/installer-build`）。
- `prebuilt.yml` 未在 GitHub 上实际跑过（无法在本机执行 Actions）；devkit 提取脚本里 `tools/build-support/kdk-headers.py` 来自 `voiddel_26c91`，需随发布仓库一并带过去；`KDK_URL`、`DEVKIT_ARCHIVE_URL` 需在仓库 secrets 配置。
- Windows `install.cmd` 本机没有 PowerShell，未实际执行；只做了结构/安全不变量静态检查（见 PHASE4）。

## 5. 用法示例（新增命令，纯本机可跑）

```bash
cd stage4/foxshuoInstaller_v2
export PYTHONPATH=src/installer
python3 -m foxshuo boot-cmdline --json                        # 984 B，无 usb-shell
python3 -m foxshuo boot-cmdline --debug --json                # 1003 B，含 usb-shell（仅调试）
python3 -m foxshuo boot-info   --image <boot_a.img>           # header/stage0/ZHYB/AVB 全解析
python3 -m foxshuo boot-verify --image <boot_a.img> --key resources/keys/avb_testkey_rsa4096.pem
python3 -m foxshuo boot-build --stock boot_a_278.img --stage0 stage0_bento_zhiyu.bin \
    --frames <menu 目录> --payload v2-payload.bin --key resources/keys/avb_testkey_rsa4096.pem \
    --system-uuid <新 System UUID> --out boot_a_new.img --yes

# 打包与合规门禁（可脱离 GitHub 本地检查）
python3 ci/compliance_check.py out/stage out/dist
python3 ci/package_prebuilt.py package --stage out/stage --dist out/dist --version 1.0.0
python3 ci/package_prebuilt.py selfcheck --dist out/dist
```
