#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# =============================================================================
# foxshuoInstaller v2 — host entry for macOS / Linux (Lenovo TB378FC / zhiyu)
# =============================================================================
# Thin launcher (pure shell, no Python needed on the host):
#   verify release assets (SHA-256) -> device checks -> do/confirm -> fastboot boot installer.img
# All partition/store/boot work is done ON THE TABLET inside installer.img (RAM only, zero flash
# until you confirm the test boot).  Never calls `fastboot flash` or `fastboot set_active b`.
#
# Modes:
#   A  fresh dual-boot install   (stock Android -> backup -> shrink userdata -> new macos 128 GiB -> boot_a)
#   B  macOS major upgrade       (partition table untouched; rewrites macos + boot_a only)
#   C  boot/driver-only update   (keeps macos data; updates boot_a only, ~36 MiB Apple input)
#
# Safety order (enforced by the tablet installer): check device -> BACKUP boot_a/boot_b/GPT ->
# dry-run -> zero-flash `fastboot boot` verification -> only then write boot_a.
# =============================================================================
set -u

MODE=""
DRY_RUN=0
ASSUME_YES=0
DEBUG_BUILD=0
SERIAL=""
PORT=""
BOOT_IMAGE=""
RELEASE_DIR=""
WORK_DIR=""
MACOS_GIB=""
ERASE_USERDATA=0
APPLE_MIRROR=""
PREBUILT_DIR=""
NO_FLASH_BOOT=0
FLASH_ONLY=0
SAVE_BOOT=""
ALLOW_UNLISTED_FW=0
SELF_TEST=0
GUI_MODE=0
RELEASE_VERSION="unknown"
IMAGE_SHA=""
IMAGE_SIZE=0

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
DEFAULT_RELEASE_DIR="$SCRIPT_DIR"

say()  { printf '%s\n' "$*"; }
warn() { printf '[warn] %s\n' "$*" >&2; }
die()  { printf '[error] %s\n' "$*" >&2; exit "${2:-1}"; }

usage() {
  cat <<'EOF'
foxshuoInstaller v2 — 联想小新 Pad Pro GT 13 (TB378FC) 一键双系统安装 / 升级器

用法 Usage:
  install.sh [选项 options]
  install.cmd [选项 options]          (Windows: 无需 Python)

模式 Modes:
  --mode A    全新双系统安装: 纯安卓 → 备份 → 无损缩容 userdata 划出 macos 分区(默认 128 GiB)
              → 平板内组装 rootfs → 免刷试启动确认 → 写 boot_a
  --mode B    macOS 大版本升级: 严格不动分区表，只重写现有 macos 分区与 boot_a（模式 B 会清空 macos，请先备份）
  --mode C    仅更新引导/驱动/选单 (保数据): 不碰 macos 分区，只更新 boot_a（Apple 输入约 36 MiB）
  不带 --mode 时：交互式选择。

选项 Options:
  --gui             启动网页图形控制面板（推荐新手使用，需系统有 python3）
  --dry-run         只做资产校验 / 打印计划，不连接、不写入任何设备（无需连接平板）
  --yes, -y         跳过交互确认
  --debug           使用调试 boot-args（会加入 sm8750-usb-shell=1；仅调试用，普通用户不要开）
  --release-dir D   发布资产目录（installer.img、PREBUILT-SHA256SUMS、prebuilt-manifest.json 等）
                    默认：脚本所在目录
  --work-dir D      宿主机工作目录（备份、日志、会话状态）默认：./foxshuo-work
  -s, --serial S    指定 fastboot 序列号（多设备时必填）
  --port P          平板 installer.img 的 USB 串口设备（默认自动探测 /dev/cu.usbmodem* 或 /dev/ttyACM*）
  --boot-image F    已验证的 96 MiB boot_a 镜像（Python 核心 host-run 在模式 C 需要它）
  --macos-gib N     模式 A：macOS 分区容量（GiB，>= 64）
  --erase-userdata  模式 A：若原厂安卓 userdata 已加密无法无损缩容，允许清空重建 userdata
  --apple-mirror D  Apple IPSW 离线镜像/缓存目录（留空则联网下载）
  --prebuilt-dir D  本机 prebuilt 包目录（留空自动探测 dist/ 或 out/dist/）
  --no-flash-boot   只准备系统，先不写 boot_a（配合后续 --flash-only）
  --flash-only      第二阶段：上传已验证 boot_a 并固化写入（可读取 work-dir 下 boot_a-pending.img）
  --save-boot F     配合 --no-flash-boot 保存生成的 boot_a 镜像路径
  --allow-unlisted-firmware  允许使用未收录的原厂固件指纹
  --self-test       运行脚本内置自测（不接触设备/网络）
  -h, --help        显示本帮助

示例 Examples:
  ./install.sh --gui
  ./install.sh --dry-run --mode C
  ./install.sh --mode A
  install.cmd --mode B --yes
EOF
}

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --mode)        [ $# -ge 2 ] || die "--mode 需要一个值 (A/B/C)" 2; MODE="$2"; shift 2 ;;
      --mode=*)      MODE="${1#--mode=}"; shift ;;
      -m)            [ $# -ge 2 ] || die "-m 需要一个值 (A/B/C)" 2; MODE="$2"; shift 2 ;;
      --dry-run)     DRY_RUN=1; shift ;;
      --yes|-y)      ASSUME_YES=1; shift ;;
      --debug)       DEBUG_BUILD=1; shift ;;
      --release-dir) [ $# -ge 2 ] || die "--release-dir 需要一个目录" 2; RELEASE_DIR="$2"; shift 2 ;;
      --release-dir=*) RELEASE_DIR="${1#--release-dir=}"; shift ;;
      --work-dir)    [ $# -ge 2 ] || die "--work-dir 需要一个目录" 2; WORK_DIR="$2"; shift 2 ;;
      --work-dir=*)  WORK_DIR="${1#--work-dir=}"; shift ;;
      -s|--serial)   [ $# -ge 2 ] || die "--serial 需要一个值" 2; SERIAL="$2"; shift 2 ;;
      --serial=*)    SERIAL="${1#--serial=}"; shift ;;
      --port)        [ $# -ge 2 ] || die "--port 需要一个值" 2; PORT="$2"; shift 2 ;;
      --port=*)      PORT="${1#--port=}"; shift ;;
      --boot-image)  [ $# -ge 2 ] || die "--boot-image 需要一个值" 2; BOOT_IMAGE="$2"; shift 2 ;;
      --boot-image=*) BOOT_IMAGE="${1#--boot-image=}"; shift ;;
      --macos-gib)   [ $# -ge 2 ] || die "--macos-gib 需要一个整数" 2; MACOS_GIB="$2"; shift 2 ;;
      --macos-gib=*) MACOS_GIB="${1#--macos-gib=}"; shift ;;
      --erase-userdata) ERASE_USERDATA=1; shift ;;
      --apple-mirror) [ $# -ge 2 ] || die "--apple-mirror 需要一个目录" 2; APPLE_MIRROR="$2"; shift 2 ;;
      --apple-mirror=*) APPLE_MIRROR="${1#--apple-mirror=}"; shift ;;
      --prebuilt-dir) [ $# -ge 2 ] || die "--prebuilt-dir 需要一个目录" 2; PREBUILT_DIR="$2"; shift 2 ;;
      --prebuilt-dir=*) PREBUILT_DIR="${1#--prebuilt-dir=}"; shift ;;
      --no-flash-boot) NO_FLASH_BOOT=1; shift ;;
      --flash-only)  FLASH_ONLY=1; shift ;;
      --save-boot)   [ $# -ge 2 ] || die "--save-boot 需要一个路径" 2; SAVE_BOOT="$2"; shift 2 ;;
      --save-boot=*) SAVE_BOOT="${1#--save-boot=}"; shift ;;
      --allow-unlisted-firmware) ALLOW_UNLISTED_FW=1; shift ;;
      --gui)         GUI_MODE=1; shift ;;
      --self-test)   SELF_TEST=1; shift ;;
      -h|--help)     usage; exit 0 ;;
      *)             die "未知参数 unknown option: $1（用 --help 查看用法）" 2 ;;
    esac
  done
  case "$MODE" in
    ""|A|B|C) ;;
    a) MODE="A" ;;
    b) MODE="B" ;;
    c) MODE="C" ;;
    *) die "无效模式 invalid --mode '$MODE'（只支持 A / B / C）" 2 ;;
  esac
}

sha256_of() { # sha256_of <file>
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha256 "$1" | awk '{print $NF}'
  else
    return 1
  fi
}

mode_title() {
  case "$1" in
    A) printf '%s' "模式 A · 全新双系统安装（纯安卓 → 安卓 + macOS 双系统）" ;;
    B) printf '%s' "模式 B · macOS 大版本升级（分区表不动，重写 macos + boot_a）" ;;
    C) printf '%s' "模式 C · 仅更新引导 / 驱动 / 选单（保留数据）" ;;
  esac
}

mode_steps() {
  case "$1" in
    A) cat <<'EOF'
  1. 体检：TB378FC / current-slot=a 或 b / unlocked / 电量 >= 30%
  2. 强制备份 boot_a、boot_b 与整盘 GPT（含备份表头与 17 个保护区）到宿主机 work/backup/
  3. 划分 macos 分区（默认 128 GiB；若原厂安卓加密则需加 --erase-userdata 清空重建 userdata）
  4. 平板 installer.img 现场提取 13 个原厂固件 + 生成 sm8750-sensors.pack，并原地组装 rootfs
  5. 免刷试启动 fastboot boot 验证（看到选单/桌面并确认后）才写 boot_a（回读校验）
EOF
      ;;
    B) cat <<'EOF'
  1. 体检：TB378FC / current-slot=a / unlocked / 电量 >= 30%
  2. 强制备份 boot_a、boot_b 与整盘 GPT 到宿主机 work/backup/
  3. 严格不动分区表（GPT 校验通过后原样保留）
  4. 按现有 macos 分区实际容量（64 / 96 / 128 GiB 自适应）重写 rootfs，覆盖 boot_a
  ! 模式 B 会清空 macos 分区内容，请先自行备份 macOS 数据
EOF
      ;;
    C) cat <<'EOF'
  1. 体检：TB378FC / current-slot=a / unlocked / 电量 >= 30%
  2. 备份 boot_a（与 boot_b / GPT 一起）到宿主机 work/backup/
  3. 完全不碰 macos 分区与分区表；只重建 boot_a（内核/驱动/选单；Apple 输入约 36 MiB）
  4. 免刷试启动确认后写 boot_a（回读校验）
EOF
      ;;
  esac
}

find_fastboot() {
  if [ -n "${FASTBOOT:-}" ] && [ -x "${FASTBOOT}" ]; then printf '%s' "${FASTBOOT}"; return 0; fi
  if command -v fastboot >/dev/null 2>&1; then command -v fastboot; return 0; fi
  for cand in "$RELEASE_DIR/platform-tools/fastboot" "$RELEASE_DIR/platform-tools/fastboot.exe" \
              "$SCRIPT_DIR/platform-tools/fastboot" "$SCRIPT_DIR/platform-tools/fastboot.exe"; do
    if [ -x "$cand" ]; then printf '%s' "$cand"; return 0; fi
  done
  return 1
}

# verify_release <dir>  -> sets RELEASE_VERSION, IMAGE_SHA, IMAGE_SIZE; returns 0/1
verify_release() {
  local dir="$1" sums lines digest name path actual count=0 have_img=0
  sums="$dir/PREBUILT-SHA256SUMS"
  [ -f "$sums" ] || { warn "缺少 ${sums}（发布目录不完整）"; return 1; }
  [ -f "$dir/installer.img" ] || { warn "缺少 $dir/installer.img"; return 1; }
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ""|\#*) continue ;; esac
    digest="$(printf '%s' "$line" | awk '{print $1}')"
    name="$(printf '%s' "$line" | awk '{print $2}' | sed 's/^\*//')"
    [ -n "$name" ] || continue
    path="$dir/$name"
    if [ ! -f "$path" ]; then warn "SUMS 列出的文件缺失: $name"; return 1; fi
    actual="$(sha256_of "$path")" || { warn "无法计算 SHA-256（缺少 sha256sum/shasum/openssl）"; return 1; }
    actual="$(printf '%s' "$actual" | tr 'A-F' 'a-f')"
    if [ "$actual" != "$digest" ]; then
      warn "SHA-256 不匹配: $name"; return 1
    fi
    count=$((count + 1))
    [ "$name" = "installer.img" ] && have_img=1
  done < "$sums"
  [ "$count" -ge 1 ] || { warn "PREBUILT-SHA256SUMS 为空"; return 1; }
  [ "$have_img" = "1" ] || { warn "PREBUILT-SHA256SUMS 未列出 installer.img"; return 1; }
  IMAGE_SHA="$(sha256_of "$dir/installer.img" | tr 'A-F' 'a-f')"
  IMAGE_SIZE="$(wc -c < "$dir/installer.img" | tr -d ' ')"
  if [ -f "$dir/prebuilt-manifest.json" ]; then
    RELEASE_VERSION="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$dir/prebuilt-manifest.json" | head -1)"
    [ -n "$RELEASE_VERSION" ] || RELEASE_VERSION="unknown"
  fi
  return 0
}

# device_problems <product> <current-slot> <unlocked> <battery-soc> ; prints one problem per line
device_problems() {
  local product="$1" slot="$2" unlocked="$3" battery="$4"
  case "$product" in
    *TB378FC*) ;;
    *) printf '%s\n' "机型不匹配: 需要 TB378FC，检测到 '${product:-<空>}'" ;;
  esac
  case "$slot" in
    a|b) ;;
    *) printf '%s\n' "当前槽位异常 (current-slot=${slot:-<空>})；需要 a 或 b" ;;
  esac
  if [ "$unlocked" != "yes" ]; then
    printf '%s\n' "Bootloader 未解锁 (unlocked=${unlocked:-<空>})；请先解锁并确认已备份"
  fi
  case "$battery" in
    "") ;;  # not reported by this bootloader version: caller prints a note
    *[!0-9]*) ;;
    *)
      if [ "$battery" -lt 30 ]; then
        printf '%s\n' "电量过低 (${battery}% < 30%)；请先充电到至少 30%"
      fi
      ;;
  esac
  return 0
}

fb_getvar() { # fb_getvar <fastboot> <key> [serial]
  local fb="$1" key="$2" ser="${3:-}" out
  if [ -n "$ser" ]; then
    out="$("$fb" -s "$ser" getvar "$key" 2>&1)"
  else
    out="$("$fb" getvar "$key" 2>&1)"
  fi
  printf '%s\n' "$out" | sed -n "s/^${key}:[[:space:]]*//p" | head -1 | tr -d '\r'
}

check_device_real() { # returns 0 if ok, prints problems
  local fb="$1" product slot unlocked battery problems
  if [ -n "$SERIAL" ]; then
    [ -n "$("$fb" devices 2>/dev/null | awk -v s="$SERIAL" '$1==s{print $1}')" ] \
      || { warn "未找到序列号为 $SERIAL 的 fastboot 设备"; return 1; }
  else
    local n
    n="$("$fb" devices 2>/dev/null | grep -c . || true)"
    if [ "$n" = "0" ]; then warn "未检测到 fastboot 设备。请关机后按住 音量- + 电源 进入 fastboot，再重试。"; return 1; fi
    if [ "$n" -gt 1 ]; then warn "检测到 $n 台 fastboot 设备，请用 -s <serial> 指定目标。"; return 1; fi
  fi
  product="$(fb_getvar "$fb" product "$SERIAL")"
  slot="$(fb_getvar "$fb" current-slot "$SERIAL")"
  unlocked="$(fb_getvar "$fb" unlocked "$SERIAL")"
  battery="$(fb_getvar "$fb" battery-soc "$SERIAL")"
  if [ -z "$battery" ]; then
    say "  [提示] 此 fastboot 版本未报告 battery-soc，请自行确认电量 >= 30%"
  fi
  problems="$(device_problems "$product" "$slot" "$unlocked" "$battery")"
  if [ -n "$problems" ]; then
    printf '%s\n' "$problems" | while IFS= read -r p; do warn "$p"; done
    return 1
  fi
  say "  设备检查通过: product=$product current-slot=$slot unlocked=$unlocked battery=${battery:-unknown}"
  if [ "$slot" = "b" ]; then
    say "  [提示] 当前活动槽位为 b；本安装器只写 boot_a，不影响槽位 b。"
  fi
  return 0
}

# Directory to put on PYTHONPATH for the bundled Python core (contains foxshuo/).
find_python_pkg() {
  local cand
  for cand in "$SCRIPT_DIR/../installer" "$SCRIPT_DIR/src/installer" "$RELEASE_DIR/src/installer" "$SCRIPT_DIR/installer"; do
    if [ -f "$cand/foxshuo/__init__.py" ]; then printf '%s' "$cand"; return 0; fi
  done
  return 1
}

deskflow_guidance() {
  cat <<'EOF'
────────────────────────────────────────────────────────────────────────────
下一步建议（第一次装完 macOS 后强烈推荐先做这一步）：
  1) macOS 默认账号：用户名 zhiyu / 默认密码 zhiyu（进桌面后可在系统设置修改）
  2) 开机进系统按键：若在安装器里，同时长按「电源键 + 音量减」约 8 秒关机 → 再长按电源键开机
     → 看到黄色英文界面短按一下电源键 → 音量键选择系统（默认 macOS；首次进清空后的安卓多等 1~2 分钟）
  3) Deskflow（键鼠共享，一套键鼠同时控制平板和电脑）—— 建议第一个安装：
       https://github.com/deskflow/deskflow/releases
     安装后把平板设为 Server 或 Client，与电脑同网段即可共享键盘鼠标。
  4) Mos（触控板 / 滚轮平滑滚动）：https://mos.caldis.me
  5) zhiyu-dsp v4.1（音效）与 zhiyu-rotate（自动旋转）已预装在系统内；如启用 zhiyu-dsp 低音增强，
     请在 macOS 中额外安装官方免费虚拟声卡 BlackHole 2ch（brew install blackhole-2ch）后重启即生效。
────────────────────────────────────────────────────────────────────────────
EOF
}

print_plan() {
  say "foxshuoInstaller v2 · 计划摘要"
  say "  版本 Version     : $RELEASE_VERSION"
  say "  模式 Mode        : $(mode_title "$MODE")"
  say "  调试 boot-args   : $([ "$DEBUG_BUILD" = 1 ] && echo '开 (含 sm8750-usb-shell=1)' || echo '关 (正式发布参数，不含 usb-shell)')"
  say "  发布目录 Release : $RELEASE_DIR"
  say "  installer.img    : $IMAGE_SIZE 字节 ($(awk -v s="$IMAGE_SIZE" 'BEGIN{printf "%.2f", s/1048576}') MiB), sha256=$IMAGE_SHA"
  say "  工作目录 Work    : $WORK_DIR"
  [ "$DRY_RUN" = 1 ] && say "  DRY-RUN          : 是（只校验资产 + 打印计划，不连接/不写入设备）"
  say ""
  say "步骤 Steps:"
  mode_steps "$MODE"
  say ""
}

choose_mode_interactive() {
  [ -t 0 ] || die "非交互环境请用 --mode A|B|C 指定模式" 2
  say "请选择安装模式："
  say "  A 全新双系统安装（纯安卓 → 双系统，无损缩容 userdata）"
  say "  B macOS 大版本升级（分区表不动，重写 macos + boot_a；会清空 macos）"
  say "  C 仅更新引导/驱动/选单（保留全部数据）"
  printf '输入 A / B / C: '
  read -r ans || die "读取输入失败" 2
  case "$ans" in
    A|a) MODE="A" ;; B|b) MODE="B" ;; C|c) MODE="C" ;;
    *) die "无效选择: $ans" 2 ;;
  esac
}

confirm_or_abort() {
  [ "$ASSUME_YES" = 1 ] && return 0
  [ -t 0 ] || die "非交互环境请加 --yes 确认执行" 2
  printf '确认按上述计划继续？[y/N]: '
  read -r ans || die "读取输入失败" 2
  case "$ans" in y|Y|yes|YES) return 0 ;; *) die "用户取消，未对设备做任何操作。" 5 ;; esac
}

run_real() {
  local fb work_boot session backup
  fb="$(find_fastboot)" || die "未找到 fastboot。请安装 Android platform-tools 并加入 PATH，或放到 $RELEASE_DIR/platform-tools/。" 4
  say "[1/4] 检查设备 ..."
  check_device_real "$fb" || exit 4
  print_plan
  confirm_or_abort
  session="$WORK_DIR/$(printf '%s' "${SERIAL:-default}" | tr -c 'A-Za-z0-9._-' '_')-$(date +%Y%m%d-%H%M%S)"
  backup="$session/backup"
  mkdir -p "$backup" "$session/logs" || die "无法创建工作目录 $session" 1
  {
    printf 'MODE=%s\n' "$MODE"
    printf 'DEBUG=%s\n' "$DEBUG_BUILD"
    printf 'RELEASE_VERSION=%s\n' "$RELEASE_VERSION"
    printf 'INSTALLER_SHA256=%s\n' "$IMAGE_SHA"
    printf 'CREATED=%s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')"
  } > "$session/session.env"
  say "[2/4] 启动平板 installer.img（免刷 fastboot boot，不写任何分区）..."
  say "  备份与会话目录: $session"
  say "  平板启动后请保持数据线连接：本机会通过 USB 串口与平板端事务代理通信。"
  if [ -n "$SERIAL" ]; then
    "$fb" -s "$SERIAL" boot "$RELEASE_DIR/installer.img" || die "fastboot boot 失败（未写入任何分区）" 4
  else
    "$fb" boot "$RELEASE_DIR/installer.img" || die "fastboot boot 失败（未写入任何分区）" 4
  fi
  local py pkg
  py="$(command -v python3 2>/dev/null || true)"
  pkg="$(find_python_pkg 2>/dev/null || true)"
  if [ -n "$py" ] && [ -n "$pkg" ] && { [ -n "$BOOT_IMAGE" ] || [ "$MODE" != "C" ] || [ "$FLASH_ONLY" = 1 ]; }; then
    say "[3/4] 连接平板串口代理并执行模式 $MODE（host-run）..."
    local hr_args=(--mode "$MODE" --work-dir "$session" --wait 60)
    [ -z "$PORT" ] || hr_args+=(--port "$PORT")
    [ -z "$BOOT_IMAGE" ] || hr_args+=(--boot-image "$BOOT_IMAGE")
    [ "$DEBUG_BUILD" != 1 ] || hr_args+=(--debug)
    [ -z "$MACOS_GIB" ] || hr_args+=(--macos-gib "$MACOS_GIB")
    [ "$ERASE_USERDATA" != 1 ] || hr_args+=(--erase-userdata)
    [ -z "$APPLE_MIRROR" ] || hr_args+=(--apple-mirror "$APPLE_MIRROR")
    [ -z "$PREBUILT_DIR" ] || hr_args+=(--prebuilt-dir "$PREBUILT_DIR")
    [ "$NO_FLASH_BOOT" != 1 ] || hr_args+=(--no-flash-boot)
    [ "$FLASH_ONLY" != 1 ] || hr_args+=(--flash-only)
    [ -z "$SAVE_BOOT" ] || hr_args+=(--save-boot "$SAVE_BOOT")
    [ "$ALLOW_UNLISTED_FW" != 1 ] || hr_args+=(--allow-unlisted-firmware)
    PYTHONPATH="$pkg" "$py" -m foxshuo host-run "${hr_args[@]}" \
      || warn "host-run 未能完成（详见上方输出）；平板若仍在安装器界面可加 --port / --wait 60 重试；如报 userdata_unknown 请加 --erase-userdata"
    say "[4/4] 备份与日志位于: $session"
    deskflow_guidance
    return 0
  fi
  say "[3/4] installer.img 已启动。请在平板触摸屏上完成剩余步骤："
  say "      · 模式 $MODE 的写入操作由平板端执行；boot_a 始终最后写入并回读校验"
  if [ -z "$BOOT_IMAGE" ] && [ "$MODE" = "C" ]; then
    say "      · 提示：带 --boot-image <已验证的 boot_a 镜像> 重新运行可由本机 Python 核心自动串口驱动"
  fi
  say "      · 本机会话目录会接收备份与日志：$session"
  say "[4/4] 平板端提示完成后，回到本机按回车收尾 ..."
  if [ -t 0 ]; then read -r _ || true; fi
  say ""
  say "安装流程结束（模式 ${MODE}）。日志与备份位于: $session"
  deskflow_guidance
}

self_test() {
  local tmp fails=0
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/foxshuo_selftest.XXXXXX")" || die "mktemp failed" 1
  SELFTEST_TMP="$tmp"
  trap 'rm -rf "${SELFTEST_TMP:-}"' EXIT
  _check() { # _check <desc> <0|1 ok>
    if [ "$2" = 0 ]; then say "  [ok] $1"; else say "  [FAIL] $1"; fails=$((fails + 1)); fi
  }
  _eq() { [ "$1" = "$2" ] && echo 0 || { say "      expected [$2] got [$1]"; echo 1; }; }
  _has() { case "$1" in *"$2"*) echo 0 ;; *) say "      missing [$2] in [$1]"; echo 1 ;; esac; }
  say "== install.sh self-test =="
  local h
  printf 'abc' > "$tmp/abc"; h="$(sha256_of "$tmp/abc")"
  _check "sha256('abc') known vector" "$(_eq "$h" "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")"
  _check "mode A accepted"    "$( (parse_args --mode A) >/dev/null 2>&1; [ $? -eq 0 ] && echo 0 || echo 1 )"
  _check "lowercase mode b -> B" "$( (MODE=""; parse_args --mode b; printf '%s' "$MODE") 2>/dev/null | grep -qx B && echo 0 || echo 1 )"
  _check "reject mode D (rc 2)"   "$( (parse_args --mode D) >/dev/null 2>&1; [ $? -eq 2 ] && echo 0 || echo 1 )"
  _check "reject unknown option"  "$( (parse_args --bogus) >/dev/null 2>&1; [ $? -eq 2 ] && echo 0 || echo 1 )"
  _check "good device passes"    "$(_eq "$(device_problems TB378FC a yes 55)" "")"
  _check "wrong product fails"   "$(_has "$(device_problems TB378XX a yes 55)" "机型不匹配")"
  _check "slot b passes"         "$(_eq "$(device_problems TB378FC b yes 55)" "")"
  _check "invalid slot refused"  "$(_has "$(device_problems TB378FC c yes 55)" "当前槽位异常")"
  _check "new host flags parsed" "$( (MACOS_GIB=""; ERASE_USERDATA=0; parse_args --mode A --macos-gib 160 --erase-userdata --allow-unlisted-firmware; [ "$MACOS_GIB" = 160 ] && [ "$ERASE_USERDATA" = 1 ] && [ "$ALLOW_UNLISTED_FW" = 1 ]) 2>/dev/null; [ $? -eq 0 ] && echo 0 || echo 1 )"
  _check "locked refused"        "$(_has "$(device_problems TB378FC a no 55)" "Bootloader 未解锁")"
  _check "low battery refused"   "$(_has "$(device_problems TB378FC a yes 12)" "电量过低")"
  _check "unknown battery ok"    "$(_eq "$(device_problems TB378FC a yes "")" "")"
  mkdir -p "$tmp/rel"
  { printf 'ANDROID!'; dd if=/dev/zero bs=1 count=4088 2>/dev/null; } > "$tmp/rel/installer.img"
  printf '{"version": "9.9.9-selftest"}\n' > "$tmp/rel/prebuilt-manifest.json"
  printf 'PKG' > "$tmp/rel/zhiyu-prebuilt-kernel.tar.zst"
  { printf '%s  installer.img\n' "$(sha256_of "$tmp/rel/installer.img")"
    printf '%s  prebuilt-manifest.json\n' "$(sha256_of "$tmp/rel/prebuilt-manifest.json")"
    printf '%s  zhiyu-prebuilt-kernel.tar.zst\n' "$(sha256_of "$tmp/rel/zhiyu-prebuilt-kernel.tar.zst")"
  } > "$tmp/rel/PREBUILT-SHA256SUMS"
  RELEASE_VERSION=unknown; IMAGE_SHA=""; IMAGE_SIZE=0
  verify_release "$tmp/rel" >/dev/null 2>&1
  _check "verify_release accepts valid assets" "$([ $? -eq 0 ] && echo 0 || echo 1)"
  _check "version parsed from manifest" "$(_eq "$RELEASE_VERSION" "9.9.9-selftest")"
  printf 'x' >> "$tmp/rel/zhiyu-prebuilt-kernel.tar.zst"
  verify_release "$tmp/rel" >/dev/null 2>&1
  _check "verify_release rejects tampered archive" "$([ $? -eq 1 ] && echo 0 || echo 1)"
  rm -f "$tmp/rel/installer.img"
  verify_release "$tmp/rel" >/dev/null 2>&1
  _check "verify_release rejects missing installer.img" "$([ $? -eq 1 ] && echo 0 || echo 1)"
  MODE="C"
  local plan; plan="$(print_plan 2>&1)"
  _check "plan shows mode C title" "$(_has "$plan" "仅更新引导")"
  _check "plan: shipping boot-args exclude usb-shell" "$(_has "$plan" "不含 usb-shell")"
  MODE="A"; plan="$(print_plan 2>&1)"
  _check "plan A mentions backup + userdata" "$(_has "$plan" "强制备份")"
  _check "guidance recommends Deskflow first" "$(_has "$(deskflow_guidance)" "建议第一个安装")"
  if [ "$fails" -eq 0 ]; then say "self-test: PASS"; return 0; fi
  say "self-test: FAIL ($fails)"; return 1
}

main() {
  parse_args "$@"
  if [ "$SELF_TEST" = 1 ]; then self_test; exit $?; fi
  [ -n "$RELEASE_DIR" ] || RELEASE_DIR="$DEFAULT_RELEASE_DIR"
  [ -n "$WORK_DIR" ] || WORK_DIR="$(pwd)/foxshuo-work"
  if [ "$GUI_MODE" = 1 ]; then
    local py pkg
    py="$(command -v python3 2>/dev/null || true)"
    pkg="$(find_python_pkg 2>/dev/null || true)"
    [ -n "$py" ] || die "启动图形界面需要 python3（未在 PATH 中找到）" 1
    [ -n "$pkg" ] || die "未找到 installer/foxshuo 安装器核心模块" 1
    cd "$RELEASE_DIR" || die "无法进入发布目录 $RELEASE_DIR" 1
    PYTHONPATH="$pkg" exec "$py" -m foxshuo gui
  fi

  say "foxshuoInstaller v2 · TB378FC"
  say "[*] 校验发布资产 SHA-256 ..."
  verify_release "$RELEASE_DIR" || die "发布资产校验失败（目录: ${RELEASE_DIR}）" 3
  say "  OK: installer.img $(awk -v s="$IMAGE_SIZE" 'BEGIN{printf "%.2f", s/1048576}') MiB, 版本 $RELEASE_VERSION"

  [ -n "$MODE" ] || choose_mode_interactive
  print_plan

  if [ "$DRY_RUN" = 1 ]; then
    if command -v "$(command -v fastboot 2>/dev/null || echo fastboot)" >/dev/null 2>&1 2>/dev/null; then
      say "  fastboot: 已找到 ($(command -v fastboot))"
    else
      say "  fastboot: 未找到（dry-run 不需要）"
    fi
    say "[dry-run] 未连接设备、未写入任何内容。计划有效。"
    [ "$MODE" = "C" ] || say "[提示] 模式 $MODE 正式执行时会先强制备份 boot_a/boot_b/GPT，再免刷验证。"
    exit 0
  fi
  run_real
}

main "$@"
