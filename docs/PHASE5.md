# Phase 5 进展与说明（主机↔平板事务层：wire 协议 + 平板事务代理 + 主机会话 + 预编译部件装配）

> 更新：2027-01-01 晚　目录：`stage4/foxshuoInstaller_v2/`（未改动 `stage4/foxshuoInstaller/`、`voiddel_26c91/`、`原厂备份/`）
> 验证：`python3 -m unittest discover -s tests -p "test_*.py"` → **104 tests OK（1 skipped，与之前相同：本机无 PyYAML）**，耗时约 37 s。
> 本轮补齐的是 `docs/PHASE4.md` §5 里列为“后续 Phase（transport）”的那一块：之前 `install.sh` / `install.cmd` 只能停在 `fastboot boot installer.img`，现在平板端要执行的事务和主机↔平板之间的协议、状态机门禁都已落地并有端到端模拟验证（仍全部是纯标准库、零第三方依赖）。

## 1. 新增模块一览

| 模块 | 作用 |
| --- | --- |
| `src/installer/foxshuo/wire.py` | 帧协议（`FSW1` 魔数 + kind + rpc_id + length + payload + CRC32）；`Channel.call(op, params, blob=…)` 同步请求/响应；二进制大块走请求/响应里的裸 blob，不做 base64；`FrameReader` 处理短读、截断、超大帧、CRC 错误、干净 EOF（`ConnectionClosed`） |
| `src/installer/foxshuo/agent.py` | `TabletAgent`：平板侧事务状态机（`op_hello / inspect / plan / backup_info / backup_read / backup_ack / apply_gpt / store_begin / store_pages / store_seal / boot_begin / boot_chunk / boot_finish / finalize / status`）。所有写入都由它自己按状态门禁，不信任主机顺序 |
| `src/installer/foxshuo/boot_parts.py` | 从预编译部件目录（或 `{路径: bytes}` 映射）装配 v2 载荷与 `96.00 MiB` `boot_a`：`load_parts / check_parts / build_payload / assemble_boot_a / verify_boot_a`；支持预压缩 `kernel/kernelcollection.lz4`（**不需要 lz4 CLI**）或原始 KC（用 lz4 CLI 压） |
| `src/installer/foxshuo/session.py` | `HostSession`：主机侧编排（校验 boot 镜像 → 落盘备份并逐项校验/确认 → 模式 A 写 GPT → 上传并封存 store → 分块上传 boot_a → finalize），`run(mode, …)` 一条龙 |
| `cli.py` 新增 | `assemble-boot`、`agent-serve`（stdio 帧服务）、`sim`（socketpair 环回，本地完整模拟一次 A/B/C 事务） |

版本号 `__version__` 从 `2.0.0-phase2` 升为 `2.1.0`。

## 2. `wire.py` 协议

```
帧: "FSW1"(4) | kind(1) | rpc_id(4) | length(4) | payload(length) | crc32(4)   (大端；crc 覆盖 kind..payload)
kind: REQ=1  RESP=2(JSON)  BLOB=3(裸字节)  ERR=4({"code","message"})
REQ payload: <u32 json_len><json {"op":..,"params":{..}}><可选二进制 blob>
```

- 严格一发一收（单 outstanding call）；`MAX_PAYLOAD = 20 MiB`，默认分块 `CHUNK = 1 MiB`。
- 错误以稳定 `code` 回传（`RemoteError.code`），服务端任何 handler 异常都会变成 ERR 帧而不会把连接打死。
- 对端断开（写回复时 `OSError`）转成 `ConnectionClosed`，`serve()` 干净退出。
- 这个字节流对传输层无感知：平板端接 USB ACM（`/dev/ttyGS0`）或 Windows 串口只需把 fd 包成二进制流交给 `wire.Channel`；本机用 `socketpair` / `subprocess` 管道验证。

## 3. `TabletAgent`：事务状态与门禁

状态串：`new → inspected → planned → backed_up → gpt_applied → storing → sealed → boot_written → done`（`status` 可查）。

**备份项**（全部由 agent 从真实 disk 现算 SHA-256，主机必须逐项下载并回传摘要才算确认）：

| 名称 | 来源 | 内容 |
| --- | --- | --- |
| `mbr` | LUN0 | LBA 0（保护性 MBR 所在 4 KiB） |
| `gpt_primary` | LUN0 | LBA 1…(1+entry_sectors)，4 KiB 扇区下为 20 KiB（header + 128 项表） |
| `gpt_backup` | LUN0 | 盘尾同尺寸备份副本 |
| `boot_a` / `boot_b` | `boot_a` / `boot_b` 分区目标（`Disk` 抽象：文件或块设备） | 各 `96.00 MiB`（`boot_b` 未接时只备份 `boot_a`；`boot_a` 未接则**拒绝进入备份、也就拒绝一切写入**） |

**门禁表**（每条都有对应测试）：

| 操作 | 允许前提 | 拒绝码（示例） |
| --- | --- | --- |
| `plan` | 尚未开始任何写入（`_gpt_applied / _sealed / _boot_written / store open` 任一为真就拒绝重规划） | `state_error`、`bad_mode`、`plan_failed`（模式 A 在非纯安卓盘 / 空间不足；B/C 在非双系统盘） |
| `apply_gpt` | 仅模式 A；备份全部确认；`fs_resizer` 可用；GPT 与 plan 时指纹一致 | `not_allowed`（B/C 永远拒绝写分区表）、`backup_incomplete`、`resizer_unavailable`、`gpt_verify_failed` |
| `store_begin/pages/seal` | 模式 A（GPT 已写）或 B；备份确认；C 一律拒绝；`boot_a` 写入后拒绝 | `not_allowed`、`backup_incomplete`、`state_error`、`store_verify_failed` |
| `boot_finish` | 备份确认；模式 A：GPT 已写且 store 已封存；B：store 已封存；C：仅备份确认 | `bad_image`（长度不是 96 MiB / 无 stage0 / 无 ZHYB）、`avb_invalid`、`cmdline_invalid`（非 debug 计划却带 `sm8750-usb-shell`、缺必备参数、超长）、`system_uuid_mismatch`、`boot_verify_failed`（回读不一致） |
| `finalize` | `boot_a` 已写；模式 A/B 再次 `verify_store` | `state_error`、`store_verify_failed` |

写入顺序由 agent 强制：`模式 A = 用户态 FS 缩容 → 写 GPT → 页数据 → 头块（最后）→ boot_a（最后中的最后）`；`模式 B = 页数据 → 头块 → boot_a`；`模式 C = 仅 boot_a`。模式 A 的 userdata 缩容通过注入的 `fs_resizer(new_user_bytes)` 完成（平板上对应 `resize2fs` / `resize.f2fs` 包装），**先缩文件系统再改 GPT**，顺序不可颠倒。

`boot_a` 上传走 `boot_begin(size) → boot_chunk(offset, blob)… → boot_finish`（偏移必须连续，防止乱序拼接）；`boot_finish` 校验长度为分区实际大小且必须恰为 `100,663,296 B`。

## 4. `HostSession` 与模式 A/B/C

`run(mode, store=…, boot_image=…, debug=…, system_uuid=…, dry_run=…)` 的顺序：

1. `hello / inspect`（`inspect.ok` 为假直接失败）→ `plan`
2. 用 `boot_parts.verify_boot_a` 在**本机先校验** boot 镜像（尺寸、AVB、stage0、ZHYB、boot-args 策略、System UUID），不合法立刻失败——此时备份都还没开始，更没有任何写入
3. `backup()`：逐项分块下载到 `<work>/backup/{mbr,gpt_primary,gpt_backup,boot_a,boot_b}.bin`，边下边算 SHA-256，与 agent 声明值不一致立即中止且不 ack；写 `backup.json`（记录大小/摘要/模式/时间）；已存在的非空备份目录不会被静默覆盖
4. 模式 A：`apply_gpt`
5. 模式 A/B：`upload_store(bitmap, segments)`（bitmap 一次发；页数据按 1 MiB 分块并逐块带 `sha256` 校验；`store_seal`）
6. `write_boot(image)`（分块上传 → `boot_finish` 回读校验）
7. `finalize()`（返回最终摘要：boot sha、store 复验结果、备份摘要、agent 日志）

`store` 可以是 `(bitmap, [(start_page, data), …])`，也可以是 `store_factory(plan)` 回调（模式 A 下 geometry 只有在 plan 之后才知道）。

## 5. `boot_parts.py`：从预编译部件装配 `boot_a`

```
parts/
  boot/stage0_bento_zhiyu.bin     （1..8192 B）
  boot/menu_macos.rgb565          （1752x1095 RGB565 = 3,836,880 B）
  boot/menu_android.rgb565
  boot/zhiyu-xnu-shim.bin         （ARM64 Image，image_size 字段决定 ZHYB 起始偏移）
  boot/avb_testkey_rsa4096.pem    （可选；缺省用包内测试密钥）
  kernel/zhiyu-26c91.adt
  kernel/kernelcollection.lz4 + kernel/kernelcollection.raw_size   ← 预压缩，主机无需 lz4
  kernel/kernelcollection.bin                                      ← 或原始 KC，自行调 lz4 CLI
  kernel/{seed,trust,addon,policy}.bin                             ← 可选 ZHYB 槽位
```

`build_payload` 按上游 `pack-boot.py` 的 `appended` 规则：`shim + 零填充到 image_size + ZHYB`，再按 4096 对齐并回写 shim 的 `image_size`。`assemble_boot_a` 调 `boot_pack.build_boot_a`（内核区、stage0 元数据注入、两帧、ZHYB 偏移、`SHA256_RSA4096` AVB 尾部全在 boot_pack 内完成）。`verify_boot_a` 独立复核尺寸、AVB、stage0、ZHYB、`cmdline_problems(debug_allowed=debug)` 与 System UUID。

实测：`check_parts` 对缺件 / 帧尺寸错 / 无 KC / lz4 缺 `raw_size` 都给出明确原因；`.lz4` 路径在把 `shutil.which` 打成返回 `None` 的情况下依然成功（证明不依赖 lz4 CLI）；shipping 镜像 `cmdline_len=984` 且无 `sm8750-usb-shell`，debug 镜像带该参数且被非 debug 校验拒绝。

## 6. CLI 与本地模拟演示

```bash
cd stage4/foxshuoInstaller_v2
export PYTHONPATH=src/installer

# 1) 从预编译部件装配 boot_a（--out 需 --yes）
python3 -m foxshuo assemble-boot --parts <parts 目录> --stock boot_a_278.img \
    --system-uuid <新 System UUID> --out boot_a_new.img --yes

# 2) 平板端：在 stdio 上提供事务代理（真实设备上把 stdin/stdout 换成 USB 串口 fd）
python3 -m foxshuo agent-serve --disk /dev/block/by-name/... --boot-a /dev/block/by-name/boot_a \
    --boot-b /dev/block/by-name/boot_b --product TB378FC

# 3) 本机环回模拟一整次事务（socketpair + 线程 + 同一套 wire/agent/session 代码）
python3 -m foxshuo sim --disk disk.img --boot-a boot_a.bin --boot-b boot_b.bin \
    --parts parts/ --mode A --work work/ --userdata-used-bytes 21474836480 --userdata-fs ext4 \
    --system-uuid 11223344-5566-4777-8899-aabbccddeeff
```

本机实测（合成 256 GB 原厂盘 + 合成部件，空 store）：

```
userdata fs resize calls: [87936040960]
SIMULATION OK: mode A dry_run=False
  plan: macos={'number': 19, 'first': 27834368, 'last': 61390842, 'size_bytes': 137447321600} geometry pages=33555200
  backup: mbr=4096B, gpt_primary=20480B, gpt_backup=20480B, boot_a=100663296B, boot_b=100663296B
  gpt: applied, macos #19
  store: sealed, present=0 pages
  boot: boot_a sha256=cf027a9404583f26… cmdline_len=984
```

（缩容目标 `87,936,040,960 B = 81.90 GiB` 与真实 v1 划出的 userdata 一致；macos 恰好从 8 MiB 对齐的 `27834368` 到末可用 LBA `61390842`。）

## 7. 测试（新增 `tests/test_session.py`，共 24 项）

- **WireTests（7）**：帧编解码与 CRC/魔数/截断/超长拒绝、请求信封、逐 3 字节喂流的短读、截断与空流、JSON+BLOB+远程错误（`AgentError` → code；普通异常 → 类型名）、坏请求 `bad_request` 后连接仍可用、对端中途掉线时服务端线程干净退出。
- **BootPartsTests（4）**：shipping 装配与校验（UUID/984B/无 shell）；debug 镜像与非 debug 校验拒绝；缺件/错尺寸/缺 KC 的明确报错；预压缩 `.lz4` 不调用 lz4 CLI。
- **ModeATests（2）**：完整模式 A（`store` 回调、备份落盘逐项校验、GPT 变为 userdata+macos、store 可复验、`resizer` 收到新字节数、boot_a 写入且 boot_b 与 17 个保护分区字节不变、`backup.json` 清单完整、`gpt_primary.bin` 等于**改前**分区表）；无 ext4 超级块又未给用量 → `userdata_unknown`、纯安卓盘上 plan B → `plan_failed`、非 TB378FC 产品 → `wrong_device`。
- **ModeBAndCTests（2）**：模式 B 前后盘头/盘尾 GPT 字节逐字节相同、store 被重写（`present=4`）、boot_b 未动；模式 C 只改 boot_a，`macos` 分区区域与 GPT 逐字节不变且 `store_begin` 被拒。
- **GateTests（6）**：备份未确认时 `store_begin` → `not_allowed`、上传不连续、`boot_finish` 备份门禁、`finalize` 前置；备份读取越界/超限/`backup_ack` 摘要不符/未知项/部分确认；完整备份后 3 类恶意/错误镜像（篡改 → `avb_invalid`、debug cmdline → `cmdline_invalid`、错 System UUID → `system_uuid_mismatch`）均被拒且 boot_a 未被写入，随后正确镜像通过、再写一律 `state_error`；GPT 写后重规划 `state_error`；主机侧备份传输被翻转 1 字节 → `SessionError("digest mismatch")` 且 agent 未收到确认；boot 镜像损坏时在备份开始前就失败。
- **CliTests（3）**：`agent-serve` 子进程走 stdio 帧（hello/inspect/拒绝 `store_begin`，退出码 0）；`sim --parts --mode c` 全流程（boot_a 文件从原厂 stock 变成 `ANDROID!` 96 MiB、boot_b 不变、备份落盘）；`sim --dry-run --mode A` 输出计划。

## 8. 如实说明的限制

1. **物理串口封装还没写**：`wire.Channel` 接受任意二进制流，但把 `/dev/ttyGS0`（平板）或 Windows 串口句柄、以及 Linux udev/ModemManager 规避（参考上游 `voiddel_26c91/tools/installer/transport.py` 的 `preflight()` 与 `70-*.rules`）包进来的那一层没有落地，也没有真机串口往返验证。
2. **`fs_resizer` 目前只是注入接口**：平板上的 `resize2fs` / `resize.f2fs` 实际调用（以及挂载检查、“必须先卸载 userdata”）要等 `installer.img` 的用户态程序接上。
3. **`installer.img` 仍未产出**，`ci/build-prebuilt.sh` 依赖的 `tools/` fork 仍未在 v2 落地（与 PHASE3 §4 相同）；`install.sh` / `install.cmd` 的 `fastboot` 文件传输（`fetch boot_a` 等备份获取、`flash boot_a` 最终写入）仍是原来的薄启动器逻辑，尚未接上本轮的 `HostSession`（因为真实链路是“脚本 → 串口帧 → 平板 agent”，脚本侧还需要一个能收发帧的本地小工具或 PowerShell 串口实现）。
4. **`sim` 模式 A 的 store 是空盘**（`present=0`）：真实 store 需要 CI 产出的 userland 文件树在平板上现场生成，本机没有该产物；协议与数据路径已用真实页数据在单元测试和 B 模式测试里验证。
5. 全部模拟都在本机合成盘/合成部件上完成，**未连接真机**，未做任何 `fastboot` 操作。
