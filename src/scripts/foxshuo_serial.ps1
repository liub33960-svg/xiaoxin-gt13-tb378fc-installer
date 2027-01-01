# SPDX-License-Identifier: BSD-2-Clause-Patent
# foxshuoInstaller v2 - FSW1 frame client over .NET SerialPort (Windows, PowerShell 5.1, no Python)
#
# Wire format (big-endian), identical to src/installer/foxshuo/wire.py:
#   "FSW1"(4) | kind(1) | rpc_id(4) | length(4) | payload(length) | crc32(4)
#   crc32 covers kind..payload (IEEE 802.3, polynomial 0xEDB88320)
#   kinds: REQ=1 RESP=2(json) BLOB=3(raw bytes) ERR=4({"code","message"})
#   request payload: <u32 json_len><json {"op":..,"params":{..}}><optional raw blob>
#
# Examples:
#   powershell -ExecutionPolicy Bypass -File foxshuo_serial.ps1 -SelfTest
#   powershell -ExecutionPolicy Bypass -File foxshuo_serial.ps1 -PortName COM5 -Op hello
#   powershell -ExecutionPolicy Bypass -File foxshuo_serial.ps1 -PortName COM5 -Op plan -ParamsJson '{"mode":"C"}'
param(
  [string]$PortName = "",
  [int]$Baud = 115200,
  [string]$Op = "hello",
  [string]$ParamsJson = "{}",
  [int]$TimeoutMs = 60000,
  [switch]$SelfTest
)

$ErrorActionPreference = "Stop"
$script:FswMagic = [byte[]](0x46, 0x53, 0x57, 0x31)
$script:KindReq = 1
$script:KindResp = 2
$script:KindBlob = 3
$script:KindErr = 4
$script:RpcId = 0

function New-Crc32Table {
  $table = New-Object 'UInt32[]' 256
  for ($i = 0; $i -lt 256; $i++) {
    $c = [UInt32]$i
    for ($k = 0; $k -lt 8; $k++) {
      if (($c -band 1) -ne 0) { $c = [UInt32](0xEDB88320 -bxor ($c -shr 1)) } else { $c = [UInt32]($c -shr 1) }
    }
    $table[$i] = $c
  }
  return $table
}
$script:CrcTable = New-Crc32Table

function Get-Crc32([byte[]]$Data) {
  [UInt32]$crc = 0xFFFFFFFF
  foreach ($b in $Data) {
    $idx = [int](($crc -bxor [UInt32]$b) -band 0xFF)
    $crc = [UInt32]($script:CrcTable[$idx] -bxor ($crc -shr 8))
  }
  return [UInt32]($crc -bxor 0xFFFFFFFF)
}

function Get-BE32([UInt32]$Value) {
  return [byte[]]@([byte](($Value -shr 24) -band 0xFF), [byte](($Value -shr 16) -band 0xFF), [byte](($Value -shr 8) -band 0xFF), [byte]($Value -band 0xFF))
}

function Read-BE32([byte[]]$Buf, [int]$Offset) {
  [UInt32]$v = 0
  for ($i = 0; $i -lt 4; $i++) { $v = [UInt32](($v -shl 8) -bor [UInt32]$Buf[$Offset + $i]) }
  return $v
}

function New-FswFrame([byte]$Kind, [UInt32]$RpcId, [byte[]]$Payload) {
  if ($null -eq $Payload) { $Payload = [byte[]]@() }
  $body = New-Object 'System.Collections.Generic.List[byte]'
  $body.AddRange([byte[]]@($Kind))
  $body.AddRange((Get-BE32 $RpcId))
  $body.AddRange((Get-BE32 ([UInt32]$Payload.Length)))
  $body.AddRange($Payload)
  $crc = Get-Crc32 $body.ToArray()
  $body.AddRange((Get-BE32 $crc))
  $frame = New-Object 'System.Collections.Generic.List[byte]'
  $frame.AddRange($script:FswMagic)
  $frame.AddRange($body.ToArray())
  return $frame.ToArray()
}

function ConvertFrom-FswFrame([byte[]]$Frame) {
  if ($Frame.Length -lt 17) { throw "frame too short" }
  for ($i = 0; $i -lt 4; $i++) { if ($Frame[$i] -ne $script:FswMagic[$i]) { throw "bad frame magic" } }
  $kind = $Frame[4]
  $rpcId = Read-BE32 $Frame 5
  $len = [int](Read-BE32 $Frame 9)
  if ($Frame.Length -ne 13 + $len + 4) { throw "frame length mismatch" }
  $payload = New-Object 'byte[]' $len
  if ($len -gt 0) { [Array]::Copy($Frame, 13, $payload, 0, $len) }
  $crcBody = New-Object 'byte[]' (1 + 8 + $len)
  [Array]::Copy($Frame, 4, $crcBody, 0, $crcBody.Length)
  $want = Get-Crc32 $crcBody
  $got = Read-BE32 $Frame (13 + $len)
  if ($want -ne $got) { throw "crc mismatch" }
  return @{ Kind = $kind; RpcId = $rpcId; Payload = $payload }
}

function Read-Exact($Port, [int]$Count) {
  $buf = New-Object 'byte[]' $Count
  $got = 0
  while ($got -lt $Count) {
    $n = $Port.Read($buf, $got, $Count - $got)
    if ($n -le 0) { throw "serial port closed while reading" }
    $got += $n
  }
  return $buf
}

function Read-FswFrame($Port) {
  $head = Read-Exact $Port 13
  for ($i = 0; $i -lt 4; $i++) { if ($head[$i] -ne $script:FswMagic[$i]) { throw "bad frame magic" } }
  $len = [int](Read-BE32 $head 9)
  if ($len -gt 20971520) { throw "frame too large" }
  $rest = Read-Exact $Port ($len + 4)
  $whole = New-Object 'byte[]' (13 + $len + 4)
  [Array]::Copy($head, 0, $whole, 0, 13)
  [Array]::Copy($rest, 0, $whole, 13, $len + 4)
  return ConvertFrom-FswFrame $whole
}

function Send-FswFrame($Port, [byte]$Kind, [UInt32]$RpcId, [byte[]]$Payload) {
  $frame = New-FswFrame $Kind $RpcId $Payload
  $Port.Write($frame, 0, $frame.Length)
}

function Invoke-FswCall($Port, [string]$Op, [string]$ParamsJson, [byte[]]$Blob) {
  if ($null -eq $Blob) { $Blob = [byte[]]@() }
  $json = '{"op":"' + $Op + '","params":' + $ParamsJson + '}'
  $jsonBytes = [System.Text.Encoding]::UTF8.GetBytes($json)
  $payload = New-Object 'System.Collections.Generic.List[byte]'
  $payload.AddRange((Get-BE32 ([UInt32]$jsonBytes.Length)))
  $payload.AddRange($jsonBytes)
  $payload.AddRange($Blob)
  $script:RpcId = ($script:RpcId + 1)
  Send-FswFrame $Port $script:KindReq ([UInt32]$script:RpcId) $payload.ToArray()
  $reply = Read-FswFrame $Port
  if ($reply.RpcId -ne $script:RpcId) { throw "rpc id mismatch" }
  if ($reply.Kind -eq $script:KindResp) {
    $text = [System.Text.Encoding]::UTF8.GetString($reply.Payload)
    return ConvertFrom-Json $text
  }
  if ($reply.Kind -eq $script:KindBlob) { return $reply.Payload }
  if ($reply.Kind -eq $script:KindErr) {
    $err = ConvertFrom-Json ([System.Text.Encoding]::UTF8.GetString($reply.Payload))
    throw ("agent error " + $err.code + ": " + $err.message)
  }
  throw "unexpected reply kind"
}

function Invoke-SelfTest {
  $fails = 0
  function Check([string]$Name, [bool]$Ok) {
    if ($Ok) { Write-Host ("  [ok] " + $Name) } else { Write-Host ("  [FAIL] " + $Name); $script:SelfTestFails++ }
  }
  $script:SelfTestFails = 0
  $crc = Get-Crc32 ([System.Text.Encoding]::ASCII.GetBytes("123456789"))
  Check "crc32('123456789') == 0xCBF43926" ($crc -eq [UInt32]0xCBF43926)
  $frame = New-FswFrame $script:KindResp 7 ([System.Text.Encoding]::UTF8.GetBytes('{"a":1}'))
  $decoded = ConvertFrom-FswFrame $frame
  Check "frame decodes (kind/rpc/payload)" ($decoded.Kind -eq 2 -and $decoded.RpcId -eq 7 -and $decoded.Payload.Length -eq 7)
  $bad = [byte[]]$frame.Clone()
  $bad[$bad.Length - 1] = [byte]($bad[$bad.Length - 1] -bxor 0xFF)
  $rejected = $false
  try { $null = ConvertFrom-FswFrame $bad } catch { $rejected = $true }
  Check "corrupted crc rejected" $rejected
  $rev = [byte[]]$frame.Clone()
  [Array]::Reverse($rev, 0, 4)
  $want = [byte[]](0x46, 0x53, 0x57, 0x31)
  $magicOk = $true
  for ($i = 0; $i -lt 4; $i++) { if ($rev[$i] -ne $want[3 - $i]) { $magicOk = $false } }
  Check "reverse magic differs" $magicOk
  if ($script:SelfTestFails -eq 0) { Write-Host "self-test: PASS"; return 0 }
  Write-Host ("self-test: FAIL (" + $script:SelfTestFails + ")"); return 1
}

if ($SelfTest) { exit (Invoke-SelfTest) }

if (-not $PortName) { Write-Host "usage: foxshuo_serial.ps1 -PortName COMx -Op hello|inspect|plan [-ParamsJson '{...}'] [-SelfTest]"; exit 2 }

$port = New-Object System.IO.Ports.SerialPort($PortName, $Baud, [System.IO.Ports.Parity]::None, 8, [System.IO.Ports.StopBits]::One)
$port.Handshake = [System.IO.Ports.Handshake]::None
$port.DtrEnable = $true
$port.RtsEnable = $true
$port.ReadTimeout = 1000
$port.WriteTimeout = 10000
try {
  $port.Open()
  $result = Invoke-FswCall $port $Op $ParamsJson $null
  if ($result -is [byte[]]) { [Convert]::ToBase64String($result) } else { $result | ConvertTo-Json -Depth 8 }
  exit 0
} catch {
  Write-Host ("error: " + $_.Exception.Message)
  exit 1
} finally {
  if ($port.IsOpen) { $port.Close() }
}
