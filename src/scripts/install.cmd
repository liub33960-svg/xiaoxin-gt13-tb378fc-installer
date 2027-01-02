@echo off
rem SPDX-License-Identifier: BSD-2-Clause-Patent
rem ============================================================================
rem foxshuoInstaller v2 - Windows entry (batch wrapper + embedded PowerShell)
rem Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu).  No Python installation required:
rem the release bundle carries a portable python-embed\python.exe, which this entry uses
rem for the serial session (host-run) with the same core shared by macOS and Linux.
rem All partition/store/boot work runs on the tablet inside installer.img.
rem ============================================================================
setlocal EnableExtensions
chcp 65001 >nul
title foxshuoInstaller v2

set "SELF=%~f0"
set "FOXSHUO_HOME=%~dp0"
if "%FOXSHUO_HOME:~-1%"=="\" set "FOXSHUO_HOME=%FOXSHUO_HOME:~0,-1%"
set "PSFILE=%TEMP%\foxshuo_install_%RANDOM%%RANDOM%.ps1"

rem Extract the embedded PowerShell script (between the PS markers) into a temp .ps1 as UTF-8 with BOM.
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $c=[IO.File]::ReadAllText($env:SELF,[Text.Encoding]::UTF8); $a=$c.IndexOf('#PS_BEGIN'); $b=$c.LastIndexOf('#PS_END'); if(($a -lt 0) -or ($b -le $a)){ [Console]::Error.WriteLine('embedded PowerShell markers not found'); exit 9 }; $s=$c.Substring($a+9,$b-$a-9); [IO.File]::WriteAllText($env:PSFILE,$s,(New-Object Text.UTF8Encoding($true)))"
if errorlevel 1 (
  echo [error] failed to extract the embedded PowerShell script.
  exit /b 9
)

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%PSFILE%" %*
set "RC=%ERRORLEVEL%"
if exist "%PSFILE%" del /f /q "%PSFILE%" >nul 2>nul
exit /b %RC%

rem The batch part ends here. Everything below is the embedded PowerShell script.
#PS_BEGIN
# foxshuoInstaller v2 - Windows entry (embedded PowerShell 5.1+, no system Python, no external modules)
# Modes: A fresh dual-boot install | B macOS major upgrade (GPT untouched) | C boot/driver update
# Serial session: prefers <release>\python-embed\python.exe -m foxshuo host-run (same core as macOS/Linux)
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }

$script:Mode = ''
$script:DryRun = $false
$script:AssumeYes = $false
$script:DebugBuild = $false
$script:Serial = ''
$script:Port = ''
$script:BootImage = ''
$script:ReleaseDir = ''
$script:WorkDir = ''
$script:MacosGib = ''
$script:EraseUserdata = $false
$script:AppleMirror = ''
$script:PrebuiltDir = ''
$script:NoFlashBoot = $false
$script:FlashOnly = $false
$script:SaveBoot = ''
$script:AllowUnlistedFw = $false
$script:SelfTest = $false
$script:GuiMode = $false
$script:ReleaseVersion = 'unknown'
$script:ImageSha = ''
$script:ImageSize = 0

function Say([string]$Text) { Write-Host $Text }
function Warn([string]$Text) { [Console]::Error.WriteLine("[warn] $Text") }
function Die([string]$Text, [int]$Code = 1) { [Console]::Error.WriteLine("[error] $Text"); exit $Code }

function Show-Usage {
  @'
foxshuoInstaller v2 - 联想小新 Pad Pro GT 13 (TB378FC) 一键双系统安装 / 升级器 (Windows)

用法 Usage:
  install.cmd [选项 options]

模式 Modes:
  --mode A    全新双系统安装: 纯安卓 → 备份 → 无损缩容 userdata 划出 macos 分区(默认 128 GiB)
              → 平板内组装 rootfs → 免刷试启动确认 → 写 boot_a
  --mode B    macOS 大版本升级: 严格不动分区表，只重写现有 macos 分区与 boot_a（会清空 macos，请先备份）
  --mode C    仅更新引导/驱动/选单 (保数据): 不碰 macos 分区，只更新 boot_a（Apple 输入约 36 MiB）
  不带 --mode 时：交互式选择。

选项 Options:
  --gui             启动网页图形控制面板（推荐新手使用，内置免安装 python-embed）
  --dry-run         只做资产校验 / 打印计划，不连接、不写入任何设备（无需连接平板）
  --yes, -y         跳过交互确认
  --debug           使用调试 boot-args（会加入 sm8750-usb-shell=1；仅调试用，普通用户不要开）
  --release-dir D   发布资产目录（installer.img、PREBUILT-SHA256SUMS、prebuilt-manifest.json 等）
                    默认：install.cmd 所在目录
  --work-dir D      宿主机工作目录（备份、日志、会话状态）默认：.\foxshuo-work
  -s, --serial S    指定 fastboot 序列号（多设备时必填）
  --port P          平板 installer.img 的 USB 串口（COM 口，如 COM7；默认自动探测）
  --boot-image F    已验证的 96 MiB boot_a 镜像（Release 内置 python-embed 走 host-run 时需要）
  --macos-gib N     模式 A：macOS 分区容量（GiB，>= 64）
  --erase-userdata  模式 A：若原厂安卓 userdata 已加密无法无损缩容，允许清空重建 userdata
  --apple-mirror D  Apple IPSW 离线镜像/缓存目录（留空则联网下载）
  --prebuilt-dir D  本机 prebuilt 包目录（留空自动探测 dist\ 或 out\dist\）
  --no-flash-boot   只准备系统，先不写 boot_a（配合后续 --flash-only）
  --flash-only      第二阶段：上传已验证 boot_a 并固化写入（可读取 work-dir 下 boot_a-pending.img）
  --save-boot F     配合 --no-flash-boot 保存生成的 boot_a 镜像路径
  --allow-unlisted-firmware  允许使用未收录的原厂固件指纹
  --self-test       运行脚本内置自测（不接触设备/网络）
  -h, --help        显示本帮助

说明 Notes:
  Release 内置免安装 python-embed\python.exe 时，fastboot boot 之后会自动经 USB 串口驱动平板端事务代理
  （同一套 foxshuo host-run 核心，与 macOS/Linux 完全一致）；系统无需安装 Python。

示例 Examples:
  install.cmd --gui
  install.cmd --dry-run --mode C
  install.cmd --mode A
  install.cmd --mode C --boot-image .\boot_a_new.img --port COM7
'@ | Write-Host
}

function Parse-Args {
  $a = @($args)
  $i = 0
  while ($i -lt $a.Count) {
    $t = [string]$a[$i]
    switch -Regex ($t) {
      '^(--mode|-m|/mode)$' {
        if ($i + 1 -ge $a.Count) { Die '--mode 需要一个值 (A/B/C)' 2 }
        $script:Mode = ([string]$a[$i + 1]).Trim().ToUpperInvariant(); $i += 2; continue
      }
      '^--mode=(.+)$' { $script:Mode = $Matches[1].Trim().ToUpperInvariant(); $i++; continue }
      '^(--dry-run|-DryRun|--dryrun)$' { $script:DryRun = $true; $i++; continue }
      '^(--yes|-y|-Yes)$' { $script:AssumeYes = $true; $i++; continue }
      '^--debug$' { $script:DebugBuild = $true; $i++; continue }
      '^--release-dir$' {
        if ($i + 1 -ge $a.Count) { Die '--release-dir 需要一个目录' 2 }
        $script:ReleaseDir = [string]$a[$i + 1]; $i += 2; continue
      }
      '^--release-dir=(.+)$' { $script:ReleaseDir = $Matches[1]; $i++; continue }
      '^--work-dir$' {
        if ($i + 1 -ge $a.Count) { Die '--work-dir 需要一个目录' 2 }
        $script:WorkDir = [string]$a[$i + 1]; $i += 2; continue
      }
      '^--work-dir=(.+)$' { $script:WorkDir = $Matches[1]; $i++; continue }
      '^(-s|--serial)$' {
        if ($i + 1 -ge $a.Count) { Die '--serial 需要一个值' 2 }
        $script:Serial = [string]$a[$i + 1]; $i += 2; continue
      }
      '^--serial=(.+)$' { $script:Serial = $Matches[1]; $i++; continue }
      '^--port$' {
        if ($i + 1 -ge $a.Count) { Die '--port 需要一个值（如 COM7）' 2 }
        $script:Port = [string]$a[$i + 1]; $i += 2; continue
      }
      '^--port=(.+)$' { $script:Port = $Matches[1]; $i++; continue }
      '^--boot-image$' {
        if ($i + 1 -ge $a.Count) { Die '--boot-image 需要一个文件路径' 2 }
        $script:BootImage = [string]$a[$i + 1]; $i += 2; continue
      }
      '^--boot-image=(.+)$' { $script:BootImage = $Matches[1]; $i++; continue }
      '^--macos-gib$' {
        if ($i + 1 -ge $a.Count) { Die '--macos-gib 需要一个整数' 2 }
        $script:MacosGib = [string]$a[$i + 1]; $i += 2; continue
      }
      '^--macos-gib=(.+)$' { $script:MacosGib = $Matches[1]; $i++; continue }
      '^--erase-userdata$' { $script:EraseUserdata = $true; $i++; continue }
      '^--apple-mirror$' {
        if ($i + 1 -ge $a.Count) { Die '--apple-mirror 需要一个目录路径' 2 }
        $script:AppleMirror = [string]$a[$i + 1]; $i += 2; continue
      }
      '^--apple-mirror=(.+)$' { $script:AppleMirror = $Matches[1]; $i++; continue }
      '^--prebuilt-dir$' {
        if ($i + 1 -ge $a.Count) { Die '--prebuilt-dir 需要一个目录路径' 2 }
        $script:PrebuiltDir = [string]$a[$i + 1]; $i += 2; continue
      }
      '^--prebuilt-dir=(.+)$' { $script:PrebuiltDir = $Matches[1]; $i++; continue }
      '^--no-flash-boot$' { $script:NoFlashBoot = $true; $i++; continue }
      '^--flash-only$' { $script:FlashOnly = $true; $i++; continue }
      '^--save-boot$' {
        if ($i + 1 -ge $a.Count) { Die '--save-boot 需要一个文件路径' 2 }
        $script:SaveBoot = [string]$a[$i + 1]; $i += 2; continue
      }
      '^--save-boot=(.+)$' { $script:SaveBoot = $Matches[1]; $i++; continue }
      '^--allow-unlisted-firmware$' { $script:AllowUnlistedFw = $true; $i++; continue }
      '^--gui$' { $script:GuiMode = $true; $i++; continue }
      '^--self-test$' { $script:SelfTest = $true; $i++; continue }
      '^(-h|--help|/\?)$' { Show-Usage; exit 0 }
      default { Die "未知参数 unknown option: $t（用 --help 查看用法）" 2 }
    }
  }
  if ($script:Mode -ne '' -and @('A', 'B', 'C') -notcontains $script:Mode) {
    Die "无效模式 invalid --mode '$($script:Mode)'（只支持 A / B / C）" 2
  }
}

function Get-Sha256([string]$Path) {
  return (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
}

function Test-Release([string]$Dir) {
  $sums = Join-Path $Dir 'PREBUILT-SHA256SUMS'
  $img = Join-Path $Dir 'installer.img'
  if (-not (Test-Path -LiteralPath $sums -PathType Leaf)) { Warn "缺少 ${sums}（发布目录不完整）"; return $false }
  if (-not (Test-Path -LiteralPath $img -PathType Leaf)) { Warn "缺少 ${img}"; return $false }
  $count = 0; $haveImg = $false
  foreach ($line in (Get-Content -LiteralPath $sums -Encoding UTF8)) {
    $l = $line.Trim()
    if ($l -eq '' -or $l.StartsWith('#')) { continue }
    $parts = $l -split '\s+', 2
    if ($parts.Count -lt 2) { continue }
    $digest = $parts[0].ToLowerInvariant()
    $name = $parts[1].TrimStart('*').Trim()
    $p = Join-Path $Dir $name
    if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { Warn "SUMS 列出的文件缺失: $name"; return $false }
    $actual = Get-Sha256 $p
    if ($actual -ne $digest) { Warn "SHA-256 不匹配: $name"; return $false }
    $count++
    if ($name -eq 'installer.img') { $haveImg = $true }
  }
  if ($count -lt 1) { Warn 'PREBUILT-SHA256SUMS 为空'; return $false }
  if (-not $haveImg) { Warn 'PREBUILT-SHA256SUMS 未列出 installer.img'; return $false }
  $script:ImageSha = Get-Sha256 $img
  $script:ImageSize = (Get-Item -LiteralPath $img).Length
  $mf = Join-Path $Dir 'prebuilt-manifest.json'
  if (Test-Path -LiteralPath $mf -PathType Leaf) {
    $text = Get-Content -LiteralPath $mf -Raw -Encoding UTF8
    if ($text -match '"version"\s*:\s*"([^"]+)"') { $script:ReleaseVersion = $Matches[1] } else { $script:ReleaseVersion = 'unknown' }
  }
  return $true
}

function Get-DeviceProblems([string]$Product, [string]$Slot, [string]$Unlocked, [string]$Battery) {
  $out = @()
  if ($Product -notlike '*TB378FC*') { $out += "机型不匹配: 需要 TB378FC，检测到 '$Product'" }
  if (@('a', 'b') -notcontains $Slot) { $out += "当前槽位异常 (current-slot=$Slot)；需要 a 或 b" }
  if ($Unlocked -ne 'yes') { $out += "Bootloader 未解锁 (unlocked=$Unlocked)；请先解锁并确认已备份" }
  if ($Battery -match '^\d+$') {
    if ([int]$Battery -lt 30) { $out += "电量过低 (${Battery}% < 30%)；请先充电到至少 30%" }
  }
  return $out
}

function Mode-Title([string]$M) {
  switch ($M) {
    'A' { return '模式 A · 全新双系统安装（纯安卓 → 安卓 + macOS 双系统）' }
    'B' { return '模式 B · macOS 大版本升级（分区表不动，重写 macos + boot_a）' }
    'C' { return '模式 C · 仅更新引导 / 驱动 / 选单（保留数据）' }
  }
  return ''
}

function Mode-Steps([string]$M) {
  switch ($M) {
    'A' {
      Say '  1. 体检：TB378FC / current-slot=a 或 b / unlocked / 电量 >= 30%'
      Say '  2. 强制备份 boot_a、boot_b 与整盘 GPT（含备份表头与 17 个保护区）到宿主机 work\backup\'
      Say '  3. 划分 macos 分区（默认 128 GiB；若原厂安卓加密则需加 --erase-userdata 清空重建 userdata）'
      Say '  4. 平板 installer.img 现场提取 13 个原厂固件 + 生成 sm8750-sensors.pack，并原地组装 rootfs'
      Say '  5. 免刷试启动 fastboot boot 验证（看到选单/桌面并确认后）才写 boot_a（回读校验）'
    }
    'B' {
      Say '  1. 体检：TB378FC / current-slot=a / unlocked / 电量 >= 30%'
      Say '  2. 强制备份 boot_a、boot_b 与整盘 GPT 到宿主机 work\backup\'
      Say '  3. 严格不动分区表（GPT 校验通过后原样保留）'
      Say '  4. 按现有 macos 分区实际容量（64 / 96 / 128 GiB 自适应）重写 rootfs，覆盖 boot_a'
      Say '  ! 模式 B 会清空 macos 分区内容，请先自行备份 macOS 数据'
    }
    'C' {
      Say '  1. 体检：TB378FC / current-slot=a / unlocked / 电量 >= 30%'
      Say '  2. 备份 boot_a（与 boot_b / GPT 一起）到宿主机 work\backup\'
      Say '  3. 完全不碰 macos 分区与分区表；只重建 boot_a（内核/驱动/选单；Apple 输入约 36 MiB）'
      Say '  4. 免刷试启动确认后写 boot_a（回读校验）'
    }
  }
}

function Show-Plan {
  Say 'foxshuoInstaller v2 · 计划摘要'
  Say "  版本 Version     : $($script:ReleaseVersion)"
  Say "  模式 Mode        : $(Mode-Title $script:Mode)"
  if ($script:DebugBuild) { Say '  调试 boot-args   : 开 (含 sm8750-usb-shell=1)' } else { Say '  调试 boot-args   : 关 (正式发布参数，不含 usb-shell)' }
  Say "  发布目录 Release : $($script:ReleaseDir)"
  Say ("  installer.img    : {0} 字节 ({1:N2} MiB), sha256={2}" -f $script:ImageSize, ($script:ImageSize / 1MB), $script:ImageSha)
  Say "  工作目录 Work    : $($script:WorkDir)"
  if ($script:DryRun) { Say '  DRY-RUN          : 是（只校验资产 + 打印计划，不连接/不写入设备）' }
  Say ''
  Say '步骤 Steps:'
  Mode-Steps $script:Mode
  Say ''
}

function Show-DeskflowGuidance {
  Say '────────────────────────────────────────────────────────────────────────────'
  Say '下一步建议（第一次装完 macOS 后强烈推荐先做这一步）：'
  Say '  1) macOS 默认账号：用户名 zhiyu / 默认密码 zhiyu（进桌面后可在系统设置修改）'
  Say '  2) 开机进系统按键：若在安装器里，同时长按「电源键 + 音量减」约 8 秒关机 → 再长按电源键开机'
  Say '     → 看到黄色英文界面短按一下电源键 → 音量键选择系统（默认 macOS；首次进清空后的安卓多等 1~2 分钟）'
  Say '  3) Deskflow（键鼠共享，一套键鼠同时控制平板和电脑）—— 建议第一个安装：'
  Say '       https://github.com/deskflow/deskflow/releases'
  Say '     安装后把平板设为 Server 或 Client，与电脑同网段即可共享键盘鼠标。'
  Say '  4) Mos（触控板 / 滚轮平滑滚动）：https://mos.caldis.me'
  Say '  5) zhiyu-dsp v4.1（音效）与 zhiyu-rotate（自动旋转）已预装在系统内；如启用 zhiyu-dsp 低音增强，'
  Say '     请在 macOS 中额外安装官方免费虚拟声卡 BlackHole 2ch（brew install blackhole-2ch）后重启即生效。'
  Say '────────────────────────────────────────────────────────────────────────────'
}

function Find-BundledPython {
  $cands = @()
  if ($script:ReleaseDir) { $cands += (Join-Path $script:ReleaseDir 'python-embed\python.exe') }
  if ($env:FOXSHUO_HOME) { $cands += (Join-Path $env:FOXSHUO_HOME 'python-embed\python.exe') }
  $cands += (Join-Path (Get-Location).Path 'python-embed\python.exe')
  foreach ($c in $cands) {
    if ($c -and (Test-Path -LiteralPath $c -PathType Leaf)) { return $c }
  }
  return $null
}

function Find-FoxshuoPkg {
  $cands = @()
  foreach ($root in @($script:ReleaseDir, $env:FOXSHUO_HOME, (Get-Location).Path)) {
    if (-not $root) { continue }
    $cands += (Join-Path $root 'installer')
    $cands += (Join-Path $root 'src\installer')
    $cands += $root
  }
  foreach ($c in $cands) {
    if ($c -and (Test-Path -LiteralPath (Join-Path $c 'foxshuo\__init__.py') -PathType Leaf)) { return $c }
  }
  return $null
}

function Invoke-HostRun([string]$Py, [string]$Pkg) {
  $argv = @('-m', 'foxshuo', 'host-run', '--mode', $script:Mode, '--work-dir', $script:WorkDir, '--wait', '60')
  if ($script:Port) { $argv += @('--port', $script:Port) }
  if ($script:BootImage) { $argv += @('--boot-image', $script:BootImage) }
  if ($script:DebugBuild) { $argv += '--debug' }
  if ($script:MacosGib) { $argv += @('--macos-gib', $script:MacosGib) }
  if ($script:EraseUserdata) { $argv += '--erase-userdata' }
  if ($script:AppleMirror) { $argv += @('--apple-mirror', $script:AppleMirror) }
  if ($script:PrebuiltDir) { $argv += @('--prebuilt-dir', $script:PrebuiltDir) }
  if ($script:NoFlashBoot) { $argv += '--no-flash-boot' }
  if ($script:FlashOnly) { $argv += '--flash-only' }
  if ($script:SaveBoot) { $argv += @('--save-boot', $script:SaveBoot) }
  if ($script:AllowUnlistedFw) { $argv += '--allow-unlisted-firmware' }
  $prevPath = $env:PYTHONPATH
  $prevEnc = $env:PYTHONIOENCODING
  $env:PYTHONPATH = $Pkg
  $env:PYTHONIOENCODING = 'utf-8'
  try {
    & $Py @argv
    $rc = $LASTEXITCODE
  } finally {
    if ($null -eq $prevPath) { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue } else { $env:PYTHONPATH = $prevPath }
    if ($null -eq $prevEnc) { Remove-Item Env:PYTHONIOENCODING -ErrorAction SilentlyContinue } else { $env:PYTHONIOENCODING = $prevEnc }
  }
  return $rc
}

function Find-Fastboot {
  $envFb = $env:FASTBOOT
  if ($envFb -and (Test-Path -LiteralPath $envFb -PathType Leaf)) { return $envFb }
  $cmd = Get-Command fastboot.exe -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  foreach ($c in @((Join-Path $script:ReleaseDir 'platform-tools\fastboot.exe'),
                   (Join-Path $env:FOXSHUO_HOME 'platform-tools\fastboot.exe'),
                   (Join-Path (Get-Location).Path 'platform-tools\fastboot.exe'))) {
    if ($c -and (Test-Path -LiteralPath $c -PathType Leaf)) { return $c }
  }
  return $null
}

function Invoke-Fastboot([string]$Fb, [string[]]$FbArgs) {
  $all = @()
  if ($script:Serial) { $all += @('-s', $script:Serial) }
  $all += $FbArgs
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try { $out = & $Fb @all 2>&1 | Out-String } finally { $ErrorActionPreference = $prev }
  return $out
}

function Get-FastbootVar([string]$Fb, [string]$Key) {
  $out = Invoke-Fastboot $Fb @('getvar', $Key)
  foreach ($line in ($out -split "`r?`n")) {
    if ($line -match ('^\s*(?:\(bootloader\)\s*)?' + [regex]::Escape($Key) + ':\s*(.*?)\s*$')) { return $Matches[1] }
  }
  return ''
}

function Test-DeviceReal([string]$Fb) {
  $devs = @((Invoke-Fastboot $Fb @('devices')) -split "`r?`n" | Where-Object { $_.Trim() -ne '' })
  if ($script:Serial) {
    $hit = $devs | Where-Object { ($_ -split '\s+')[0] -eq $script:Serial }
    if (-not $hit) { Warn "未找到序列号为 $($script:Serial) 的 fastboot 设备"; return $false }
  } else {
    if ($devs.Count -eq 0) { Warn '未检测到 fastboot 设备。请关机后按住 音量- + 电源 进入 fastboot，再重试。'; return $false }
    if ($devs.Count -gt 1) { Warn "检测到 $($devs.Count) 台 fastboot 设备，请用 -s <serial> 指定目标。"; return $false }
  }
  $product = Get-FastbootVar $Fb 'product'
  $slot = Get-FastbootVar $Fb 'current-slot'
  $unlocked = Get-FastbootVar $Fb 'unlocked'
  $battery = Get-FastbootVar $Fb 'battery-soc'
  if ($battery -eq '') { Say '  [提示] 此 fastboot 版本未报告 battery-soc，请自行确认电量 >= 30%' }
  $problems = @(Get-DeviceProblems $product $slot $unlocked $battery)
  if ($problems.Count -gt 0) { foreach ($p in $problems) { Warn $p }; return $false }
  Say "  设备检查通过: product=$product current-slot=$slot unlocked=$unlocked battery=$(if ($battery) { $battery } else { 'unknown' })"
  if ($slot -eq 'b') { Say '  [提示] 当前活动槽位为 b；本安装器只写 boot_a，不影响槽位 b。' }
  return $true
}

function Choose-ModeInteractive {
  if ([Console]::IsInputRedirected) { Die '非交互环境请用 --mode A|B|C 指定模式' 2 }
  Say '请选择安装模式：'
  Say '  A 全新双系统安装（纯安卓 → 双系统，无损缩容 userdata）'
  Say '  B macOS 大版本升级（分区表不动，重写 macos + boot_a；会清空 macos）'
  Say '  C 仅更新引导/驱动/选单（保留全部数据）'
  $ans = (Read-Host '输入 A / B / C').Trim().ToUpperInvariant()
  if (@('A', 'B', 'C') -notcontains $ans) { Die "无效选择: $ans" 2 }
  $script:Mode = $ans
}

function Confirm-OrAbort {
  if ($script:AssumeYes) { return }
  if ([Console]::IsInputRedirected) { Die '非交互环境请加 --yes 确认执行' 2 }
  $ans = (Read-Host '确认按上述计划继续？[y/N]').Trim().ToLowerInvariant()
  if (@('y', 'yes') -notcontains $ans) { Die '用户取消，未对设备做任何操作。' 5 }
}

function Invoke-Real {
  $fb = Find-Fastboot
  if (-not $fb) { Die "未找到 fastboot。请安装 Android platform-tools 并加入 PATH，或放到 $($script:ReleaseDir)\platform-tools\fastboot.exe。" 4 }
  Say '[1/4] 检查设备 ...'
  if (-not (Test-DeviceReal $fb)) { exit 4 }
  Show-Plan
  Confirm-OrAbort
  $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
  $ser = if ($script:Serial) { $script:Serial } else { 'default' }
  $session = Join-Path $script:WorkDir ("{0}-{1}" -f ($ser -replace '[^A-Za-z0-9._-]', '_'), $stamp)
  $backup = Join-Path $session 'backup'
  New-Item -ItemType Directory -Force -Path $backup, (Join-Path $session 'logs') | Out-Null
  @("MODE=$($script:Mode)", "DEBUG=$($script:DebugBuild)", "RELEASE_VERSION=$($script:ReleaseVersion)",
    "INSTALLER_SHA256=$($script:ImageSha)", "CREATED=$((Get-Date).ToString('s'))") |
    Set-Content -LiteralPath (Join-Path $session 'session.env') -Encoding UTF8
  Say '[2/4] 启动平板 installer.img（免刷 fastboot boot，不写任何分区）...'
  Say "  备份与会话目录: $session"
  Say '  平板启动后请在平板上按提示操作：先只读体检 → 备份 boot_a/boot_b/GPT 到宿主机 → 再继续。'
  $img = Join-Path $script:ReleaseDir 'installer.img'
  $out = Invoke-Fastboot $fb @('boot', $img)
  if ($LASTEXITCODE -ne 0) { Warn $out.Trim(); Die 'fastboot boot 失败（未写入任何分区）' 4 }
  $py = Find-BundledPython
  $pkg = Find-FoxshuoPkg
  if ($py -and $pkg -and ($script:BootImage -or $script:Mode -ne 'C' -or $script:FlashOnly)) {
    Say "[3/4] 经 USB 串口驱动平板事务代理（host-run，模式 $($script:Mode)）..."
    $rc = Invoke-HostRun $py $pkg
    if ($rc -ne 0) { Warn "host-run 退出码 $rc（若平板仍在安装器界面可加 --port / --wait 60 重试；若报 userdata_unknown 请加 --erase-userdata）" }
    Say "[4/4] 备份与日志位于: $session"
    Show-DeskflowGuidance
    return
  }
  if ($py -and $pkg -and $script:Mode -eq 'C') {
    Say "[提示] 已找到内置 Python，但未提供 --boot-image；模式 C 走 host-run 需要已验证的 boot_a 镜像。"
  } elseif (-not $py) {
    Say '[提示] 未找到 python-embed\python.exe：将走平板端手动操作流程（不影响免刷安装）。'
  }
  Say '[3/4] installer.img 已启动。请在平板触摸屏上完成剩余步骤：'
  Say "      · 模式 $($script:Mode) 的写入操作由平板端执行；boot_a 始终最后写入并回读校验"
  Say "      · 本机会话目录会接收备份与日志：$session"
  Say '[4/4] 平板端提示完成后，回到本机按回车收尾 ...'
  if (-not [Console]::IsInputRedirected) { [void](Read-Host) }
  Say ''
  Say "安装流程结束（模式 $($script:Mode)）。日志与备份位于: $session"
  Show-DeskflowGuidance
}

function Invoke-SelfTest {
  Say '== install.cmd self-test =='
  $fails = 0
  function Check([string]$Desc, [bool]$Ok) {
    if ($Ok) { Say "  [ok] $Desc" } else { Say "  [FAIL] $Desc"; $script:stFails++ }
  }
  $script:stFails = 0
  $tmp = Join-Path ([IO.Path]::GetTempPath()) ("foxshuo_selftest_" + [Guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Force -Path $tmp | Out-Null
  try {
    $abc = Join-Path $tmp 'abc'; [IO.File]::WriteAllBytes($abc, [Text.Encoding]::ASCII.GetBytes('abc'))
    Check "sha256('abc') known vector" ((Get-Sha256 $abc) -eq 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad')
    $script:Mode = ''
    Parse-Args '--mode' 'a'
    Check 'lowercase mode a -> A' ($script:Mode -eq 'A')
    $script:Mode = 'C'
    Check 'mode titles present' ((Mode-Title 'A') -like '*全新双系统安装*' -and (Mode-Title 'B') -like '*大版本升级*' -and (Mode-Title 'C') -like '*仅更新引导*')
    Check 'good device passes' (@(Get-DeviceProblems 'TB378FC' 'a' 'yes' '55').Count -eq 0)
    Check 'wrong product fails' (@(Get-DeviceProblems 'TB378XX' 'a' 'yes' '55').Count -ge 1)
    Check 'slot b passes' (@(Get-DeviceProblems 'TB378FC' 'b' 'yes' '55').Count -eq 0)
    Check 'invalid slot refused' (@(Get-DeviceProblems 'TB378FC' 'c' 'yes' '55')[0] -like '*当前槽位异常*')
    Check 'locked refused' (@(Get-DeviceProblems 'TB378FC' 'a' 'no' '55')[0] -like '*Bootloader 未解锁*')
    Check 'low battery refused' (@(Get-DeviceProblems 'TB378FC' 'a' 'yes' '12')[0] -like '*电量过低*')
    Check 'unknown battery ok' (@(Get-DeviceProblems 'TB378FC' 'a' 'yes' '').Count -eq 0)

    $rel = Join-Path $tmp 'rel'; New-Item -ItemType Directory -Force -Path $rel | Out-Null
    [IO.File]::WriteAllBytes((Join-Path $rel 'installer.img'), [Text.Encoding]::ASCII.GetBytes('ANDROID!' + ('0' * 4088)))
    [IO.File]::WriteAllText((Join-Path $rel 'prebuilt-manifest.json'), '{"version": "9.9.9-selftest"}')
    [IO.File]::WriteAllText((Join-Path $rel 'zhiyu-prebuilt-kernel.tar.zst'), 'PKG')
    $lines = @()
    foreach ($n in @('installer.img', 'prebuilt-manifest.json', 'zhiyu-prebuilt-kernel.tar.zst')) {
      $lines += ((Get-Sha256 (Join-Path $rel $n)) + '  ' + $n)
    }
    [IO.File]::WriteAllLines((Join-Path $rel 'PREBUILT-SHA256SUMS'), $lines)
    $script:ReleaseVersion = 'unknown'; $script:ImageSha = ''; $script:ImageSize = 0
    Check 'Test-Release accepts valid assets' (Test-Release $rel)
    Check 'version parsed from manifest' ($script:ReleaseVersion -eq '9.9.9-selftest')
    Add-Content -LiteralPath (Join-Path $rel 'zhiyu-prebuilt-kernel.tar.zst') -Value 'x'
    Check 'Test-Release rejects tampered archive' (-not (Test-Release $rel))
    Remove-Item -LiteralPath (Join-Path $rel 'installer.img')
    Check 'Test-Release rejects missing installer.img' (-not (Test-Release $rel))
    Check 'Deskflow guidance present' ((Show-DeskflowGuidance | Out-String) -like '*建议第一个安装*')
    $script:Mode = 'C'
    Check 'mode C title present' ((Mode-Title 'C') -like '*仅更新引导*')
    $src = Get-Content -LiteralPath $PSCommandPath -Raw -Encoding UTF8
    Check 'Deskflow guidance + link present' ($src -like '*Deskflow*' -and $src -like '*github.com/deskflow/deskflow/releases*')
    Check 'shipping plan notes usb-shell excluded' ($src -like '*不含 usb-shell*')
    Check 'python-embed host-run route present' ($src -like '*python-embed*' -and $src -like '*host-run*')
    $script:Port = ''; $script:BootImage = ''
    Parse-Args '--mode' 'c' '--port' 'COM12' '--boot-image' (Join-Path $tmp 'boot_a.img') '--macos-gib' '160' '--erase-userdata' '--allow-unlisted-firmware'
    Check 'COM port + boot image parsed' ($script:Port -eq 'COM12' -and $script:BootImage -like '*boot_a.img' -and $script:MacosGib -eq '160' -and $script:EraseUserdata -and $script:AllowUnlistedFw)
  } finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
  }
  if ($script:stFails -eq 0) { Say 'self-test: PASS'; return 0 }
  Say "self-test: FAIL ($($script:stFails))"
  return 1
}

# ------------------------------- main -------------------------------
Parse-Args @args
if ($script:SelfTest) { exit (Invoke-SelfTest) }
if (-not $script:ReleaseDir) {
  if ($env:FOXSHUO_HOME) { $script:ReleaseDir = $env:FOXSHUO_HOME } else { $script:ReleaseDir = (Get-Location).Path }
}
if (-not $script:WorkDir) { $script:WorkDir = (Join-Path (Get-Location).Path 'foxshuo-work') }
if ($script:GuiMode) {
  $py = Find-BundledPython
  if (-not $py) { $cmd = Get-Command python -ErrorAction SilentlyContinue; if ($cmd) { $py = $cmd.Source } }
  $pkg = Find-FoxshuoPkg
  if (-not $py) { Die '未找到 python-embed\python.exe 或系统 Python，无法启动图形界面' 1 }
  if (-not $pkg) { Die '未找到 installer\foxshuo 模块' 1 }
  Set-Location -LiteralPath $script:ReleaseDir
  $env:PYTHONPATH = $pkg
  & $py -m foxshuo gui
  exit $LASTEXITCODE
}

Say 'foxshuoInstaller v2 · TB378FC'
Say '[*] 校验发布资产 SHA-256 ...'
if (-not (Test-Release $script:ReleaseDir)) { Die "发布资产校验失败（目录: $($script:ReleaseDir)）" 3 }
Say ("  OK: installer.img {0:N2} MiB, 版本 {1}" -f ($script:ImageSize / 1MB), $script:ReleaseVersion)

if (-not $script:Mode) { Choose-ModeInteractive }
Show-Plan

if ($script:DryRun) {
  $fb = Find-Fastboot
  if ($fb) { Say "  fastboot: 已找到 ($fb)" } else { Say '  fastboot: 未找到（dry-run 不需要）' }
  Say '[dry-run] 未连接设备、未写入任何内容。计划有效。'
  if ($script:Mode -ne 'C') { Say "[提示] 模式 $($script:Mode) 正式执行时会先强制备份 boot_a/boot_b/GPT，再免刷验证。" }
  exit 0
}
Invoke-Real
#PS_END
