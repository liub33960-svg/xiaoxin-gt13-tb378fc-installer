// SPDX-License-Identifier: BSD-2-Clause-Patent
// foxshuoControl.app — 联想小新 Pad Pro GT 13（TB378FC）控制中心
// 纯用户态、零内核风险：整合紧凑控制总览、Pad 本地更新（驱动/伴侣应用/配置与版本推送）、DSP/系统配置中心与硬件遥测。

import AppKit
import CoreGraphics
import CryptoKit
import Darwin
import Foundation
import IOKit
import SwiftUI
import UniformTypeIdentifiers
@preconcurrency import UserNotifications
import notify

// MARK: - 1. 充电保护与旁路供电 (IOKit: ZhiyuPower / ErhaiPower)

enum ChargeMode: Int, CaseIterable {
    case stock = 0
    case limit80 = 2
    case window4060 = 3
    case bypass = 1

    var title: String {
        switch self {
        case .stock: return "原厂满速"
        case .limit80: return "80% 限充"
        case .window4060: return "40–60%"
        case .bypass: return "纯旁路"
        }
    }

    var shortBadge: String {
        switch self {
        case .stock: return ""
        case .limit80: return "80%"
        case .window4060: return "60%"
        case .bypass: return "旁路"
        }
    }
}

struct PowerTelemetry {
    var available = false
    var ctrlEnabled = false
    var modeCode = 0
    var held = false
    var socPct = 0
    var netMa = 0
    var voltV = 0.0
    var fwLimitA = 0.0
    var online = false
}

enum PowerDriver {
    static func findService() -> (io_service_t, Bool) {
        let z = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("ZhiyuPower"))
        if z != 0 { return (z, false) }
        let e = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("ErhaiPower"))
        return (e, true)
    }

    static func readTelemetry() -> PowerTelemetry {
        var t = PowerTelemetry()
        let (svc, isErhai) = findService()
        guard svc != 0 else { return t }
        defer { IOObjectRelease(svc) }
        var propsRef: Unmanaged<CFMutableDictionary>?
        guard IORegistryEntryCreateCFProperties(svc, &propsRef, kCFAllocatorDefault, 0) == KERN_SUCCESS,
              let dict = propsRef?.takeRetainedValue() as? [String: Any] else { return t }
        t.available = true
        if isErhai {
            t.ctrlEnabled = true
            let cm = dict["ChargeModel"] as? [String: Any]
            let limit = (cm?["ChargeLimit"] as? Int)
                ?? (dict["ChargeLimit"] as? Int)
                ?? (dict["erhai-charge-limit"] as? Int)
                ?? 0
            if limit == 0 || limit >= 100 { t.modeCode = ChargeMode.stock.rawValue }
            else if limit >= 75 { t.modeCode = ChargeMode.limit80.rawValue }
            else if limit >= 58 { t.modeCode = ChargeMode.window4060.rawValue }
            else { t.modeCode = ChargeMode.bypass.rawValue }
            if let cm = cm {
                t.held = (cm["Held"] as? Bool) ?? (cm["BypassMode"] as? Bool) ?? false
            }
        } else {
            t.ctrlEnabled = (dict["ZhiyuChargeCtrlEnabled"] as? Bool) ?? false
            t.modeCode = (dict["ZhiyuChargeModeCode"] as? Int) ?? 0
            t.held = (dict["ZhiyuChargeHeld"] as? Bool) ?? false
        }
        if let cap = dict["PackCapacityHundredthPercent"] as? Int { t.socPct = cap / 100 }
        else if let cap = dict["CurrentCapacity"] as? Int { t.socPct = cap }
        if let ma = dict["NetChargeCurrentUA"] as? Int64 { t.netMa = Int(ma / 1000) }
        else if let ma = dict["NetChargeCurrentUA"] as? Int { t.netMa = ma / 1000 }
        else if let ma = dict["InstantAmperage"] as? Int { t.netMa = ma }
        if let uv = dict["PackVoltageUV"] as? Int { t.voltV = Double(uv) / 1_000_000.0 }
        else if let mv = dict["Voltage"] as? Int { t.voltV = Double(mv) / 1000.0 }
        if let ua = dict["FirmwareChargeLimitUA"] as? Int { t.fwLimitA = Double(ua) / 1_000_000.0 }
        if let on = dict["ExternalOnline"] as? Int { t.online = (on != 0) }
        else if let on = dict["ExternalConnected"] as? Bool { t.online = on }
        return t
    }

    static func setMode(_ mode: ChargeMode) -> kern_return_t {
        let (svc, isErhai) = findService()
        guard svc != 0 else { return KERN_FAILURE }
        defer { IOObjectRelease(svc) }
        if isErhai {
            let pct: Int
            switch mode {
            case .stock: pct = 0
            case .limit80: pct = 80
            case .window4060: pct = 60
            case .bypass: pct = 55
            }
            let dict: [String: Any] = ["erhai-charge-limit": NSNumber(value: pct)]
            return IORegistryEntrySetCFProperties(svc, dict as CFDictionary)
        }
        let dict: [String: Any] = ["zhiyu-charge-mode": NSNumber(value: mode.rawValue)]
        return IORegistryEntrySetCFProperties(svc, dict as CFDictionary)
    }
}

// MARK: - 2. 后置手电筒 (IOKit: Sm8750Torch)

struct TorchState {
    var available = false
    var lit = false
    var writable = false
    var summary = ""
}

enum TorchDriver {
    static func findService() -> io_service_t {
        IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("Sm8750Torch"))
    }

    static func readState() -> TorchState {
        var st = TorchState()
        let svc = findService()
        guard svc != 0 else { return st }
        defer { IOObjectRelease(svc) }
        var propsRef: Unmanaged<CFMutableDictionary>?
        guard IORegistryEntryCreateCFProperties(svc, &propsRef, kCFAllocatorDefault, 0) == KERN_SUCCESS,
              let dict = propsRef?.takeRetainedValue() as? [String: Any] else { return st }
        st.available = true
        st.lit = (dict["sm8750-torch-lit"] as? Bool) ?? false
        if let lvl = dict["sm8750-torch"] as? Int { st.writable = lvl >= 2 }
        else if let lvlStr = dict["sm8750-torch"] as? String { st.writable = (Int(lvlStr) ?? 0) >= 2 }
        else { st.writable = true }
        st.summary = (dict["sm8750-torch-state"] as? String) ?? ""
        return st
    }

    static func setLit(_ on: Bool, ma: Int = 100) -> kern_return_t {
        let svc = findService()
        guard svc != 0 else { return KERN_FAILURE }
        defer { IOObjectRelease(svc) }
        let val: Any = on ? NSNumber(value: ma) : NSNumber(value: 0)
        let dict: [String: Any] = ["sm8750-torch-set": val]
        return IORegistryEntrySetCFProperties(svc, dict as CFDictionary)
    }
}

// MARK: - 2.5 短按电源键熄屏延迟深睡 (IOKit: Sm8750Policy PowerKeySleepDelaySec)

enum PowerKeyDelayController {
    static let prefKey = "ZhiyuControlPowerKeyDelaySec"
    private static var notifyPort: IONotificationPortRef?
    private static var interestNotif: io_object_t = 0
    private static var lastHandledReq: UInt32 = 0

    private static func findService() -> io_service_t {
        IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("Sm8750Policy"))
    }

    static func readDisplaySleepReq() -> UInt32 {
        let svc = findService()
        guard svc != 0 else { return 0 }
        defer { IOObjectRelease(svc) }
        guard let ref = IORegistryEntryCreateCFProperty(svc, "PowerKeyDisplaySleepReq" as CFString, kCFAllocatorDefault, 0),
              let num = ref.takeRetainedValue() as? NSNumber else {
            return 0
        }
        return num.uint32Value
    }

    static func setHandlerReady(_ ready: Bool) {
        let svc = findService()
        guard svc != 0 else { return }
        defer { IOObjectRelease(svc) }
        let dict: [String: Any] = ["PowerKeyDisplaySleepHandler": ready]
        _ = IORegistryEntrySetCFProperties(svc, dict as CFDictionary)
    }

    static func triggerDisplaySleepNow() {
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/usr/bin/pmset")
        task.arguments = ["displaysleepnow"]
        task.standardOutput = FileHandle.nullDevice
        task.standardError = FileHandle.nullDevice
        try? task.run()
    }

    static func startListening() {
        let svc = findService()
        guard svc != 0 else { return }
        defer { IOObjectRelease(svc) }
        lastHandledReq = readDisplaySleepReq()
        setHandlerReady(true)

        guard let port = IONotificationPortCreate(kIOMainPortDefault) else { return }
        notifyPort = port
        let src = IONotificationPortGetRunLoopSource(port).takeUnretainedValue()
        CFRunLoopAddSource(CFRunLoopGetMain(), src, .defaultMode)

        let cb: IOServiceInterestCallback = { _, _, _, _ in
            let req = PowerKeyDelayController.readDisplaySleepReq()
            if req != 0 && req != PowerKeyDelayController.lastHandledReq {
                PowerKeyDelayController.lastHandledReq = req
                PowerKeyDelayController.triggerDisplaySleepNow()
            }
        }
        _ = IOServiceAddInterestNotification(port, svc, kIOGeneralInterest, cb, nil, &interestNotif)
    }

    static func stopListening() {
        setHandlerReady(false)
        if interestNotif != 0 {
            IOObjectRelease(interestNotif)
            interestNotif = 0
        }
        if let port = notifyPort {
            IONotificationPortDestroy(port)
            notifyPort = nil
        }
    }

    static func readSeconds() -> Int? {
        let svc = findService()
        guard svc != 0 else { return nil }
        defer { IOObjectRelease(svc) }
        guard let ref = IORegistryEntryCreateCFProperty(svc, "PowerKeySleepDelaySec" as CFString, kCFAllocatorDefault, 0),
              let num = ref.takeRetainedValue() as? NSNumber else {
            return nil
        }
        return num.intValue
    }

    static func setSeconds(_ sec: Int) -> kern_return_t {
        let svc = findService()
        guard svc != 0 else { return KERN_FAILURE }
        defer { IOObjectRelease(svc) }
        let dict: [String: Any] = ["PowerKeySleepDelaySec": NSNumber(value: max(0, min(3600, sec)))]
        return IORegistryEntrySetCFProperties(svc, dict as CFDictionary)
    }

    static func shortLabel(for sec: Int) -> String {
        if sec <= 0 { return "关闭" }
        if sec % 60 == 0 { return "\(sec / 60) 分钟" }
        return "\(sec) 秒"
    }
}

// MARK: - 3. TF 卡与硬件探针 (IOKit)

enum SdhcReader {
    static func readSummary() -> String? {
        let svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("EldenSdhcDisk"))
        guard svc != 0 else { return nil }
        defer { IOObjectRelease(svc) }
        guard let ref = IORegistryEntryCreateCFProperty(svc, "ZhiyuSdhcStatus" as CFString, kCFAllocatorDefault, 0),
              let raw = ref.takeRetainedValue() as? String else {
            return nil
        }
        if raw.hasPrefix("READY") {
            let parts = raw.split(separator: " ")
            var pnm = ""
            var mode = ""
            var mhz = ""
            for p in parts {
                if p.hasPrefix("pnm=") { pnm = String(p.dropFirst(4)) }
                else if p.hasPrefix("mode=") { mode = p == "mode=rw" ? "读写" : "只读" }
                else if p.hasSuffix("MHz") { mhz = String(p) }
            }
            let detail = [pnm, mode, mhz].filter { !$0.isEmpty }.joined(separator: " · ")
            return detail.isEmpty ? "已挂载" : detail
        }
        if raw.hasPrefix("EJECTED") { return "已弹出" }
        if raw.hasPrefix("NO_CARD") { return "未插卡" }
        return "已就绪"
    }
}

enum HardwareProbe {
    static func touchStatus() -> String {
        for cls in ["ZhiyuTouch", "Nt36536", "ErhaiTouch"] {
            let svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching(cls))
            if svc != 0 {
                IOObjectRelease(svc)
                return "DMA 9.6MHz"
            }
        }
        return "HID 就绪"
    }

    static func sensorStatus(hasRotate: Bool) -> String {
        let svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("Sm8750Sensors"))
        if svc != 0 {
            IOObjectRelease(svc)
            return hasRotate ? "正常 · 自动旋屏" : "传感器在线"
        }
        return hasRotate ? "旋屏进程在线" : "未检测到"
    }

    static func fullBootBaseline() -> String {
        let chosen = IORegistryEntryFromPath(kIOMainPortDefault, "IODeviceTree:/chosen")
        if chosen != 0 {
            defer { IOObjectRelease(chosen) }
            for key in ["system-firmware-version", "foxshuo-release-tag", "erhai-release-tag", "firmware-version"] {
                if let ref = IORegistryEntryCreateCFProperty(chosen, key as CFString, kCFAllocatorDefault, 0) {
                    let val = ref.takeRetainedValue()
                    if let str = val as? String, !str.isEmpty { return str }
                    if let data = val as? Data,
                       let str = String(data: data, encoding: .utf8)?
                        .trimmingCharacters(in: CharacterSet(charactersIn: "\0 \r\n")),
                       !str.isEmpty {
                        return str
                    }
                }
            }
        }
        return ""
    }

    static func currentBootBaseline() -> String {
        let full = fullBootBaseline()
        if !full.isEmpty {
            // e.g. "XiaoxinPad-Pro-GT13-macOS 2.1.1 (038aa25b2c8a)" -> "2.1.1 (038aa25b)"
            if let range = full.range(of: #"\d+\.\d+(?:\.\d+)?\s*\([0-9a-fA-F]+\)"#, options: .regularExpression) {
                return String(full[range])
            }
            return full
        }
        let build = ProcessInfo.processInfo.operatingSystemVersionString
        return build.contains("26C") ? "26C91" : "v1.3 · 26C91"
    }
}

// MARK: - 3.5 Wi-Fi 低延迟切换 (sysctl: machdep.sm8750_wifi_ps)

enum WifiController {
    private static let key = "machdep.sm8750_wifi_ps"

    static func readPowerSave() -> Int? {
        var value: Int32 = 0
        var size = MemoryLayout<Int32>.size
        guard sysctlbyname(key, &value, &size, nil, 0) == 0 else { return nil }
        return Int(value)
    }

    static func setPowerSave(_ value: Int) -> Bool {
        let v = (value == 0) ? 0 : 1
        let src = "do shell script \"/usr/sbin/sysctl -w \(key)=\(v)\" with administrator privileges"
        let script = NSAppleScript(source: src)
        var err: NSDictionary?
        _ = script?.executeAndReturnError(&err)
        return err == nil
    }
}

// MARK: - 3.6 AirPlay 扩展屏 / 隔空播放接收器开关

enum AirPlayReceiverController {
    private static let domain = "com.apple.controlcenter"
    private static let prefKey = "AirPlayRecieverEnabled"

    static func isEnabled() -> Bool {
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/usr/bin/defaults")
        task.arguments = ["-currentHost", "read", domain, prefKey]
        let pipe = Pipe()
        task.standardOutput = pipe
        task.standardError = FileHandle.nullDevice
        do {
            try task.run()
            task.waitUntilExit()
            guard task.terminationStatus == 0 else { return false }
            let out = String(data: pipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return out == "1" || out.lowercased() == "true"
        } catch {
            return false
        }
    }

    static func setEnabled(_ enabled: Bool) {
        let writeTask = Process()
        writeTask.executableURL = URL(fileURLWithPath: "/usr/bin/defaults")
        writeTask.arguments = ["-currentHost", "write", domain, prefKey, "-bool", enabled ? "true" : "false"]
        try? writeTask.run()
        writeTask.waitUntilExit()

        let kick = Process()
        kick.executableURL = URL(fileURLWithPath: "/usr/bin/killall")
        kick.arguments = ["ControlCenter"]
        kick.standardError = FileHandle.nullDevice
        try? kick.run()
        kick.waitUntilExit()
    }
}

// MARK: - 4. 自动旋屏与方向锁定 (sm8750-rotated SIGSTOP/SIGCONT)

enum RotateController {
    private static let processName = "sm8750-rotated"
    private static let prefKey = "ZhiyuControlRotationLocked"

    static var isLocked: Bool {
        get { UserDefaults.standard.bool(forKey: prefKey) }
        set { UserDefaults.standard.set(newValue, forKey: prefKey) }
    }

    static func findPid() -> pid_t? {
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
        task.arguments = ["-x", processName]
        let pipe = Pipe()
        task.standardOutput = pipe
        task.standardError = FileHandle.nullDevice
        do {
            try task.run()
            task.waitUntilExit()
            guard task.terminationStatus == 0 else { return nil }
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            let str = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return str.split(whereSeparator: { $0.isNewline }).first.flatMap { pid_t($0) }
        } catch {
            return nil
        }
    }

    static func apply(locked: Bool) -> Bool {
        isLocked = locked
        guard let pid = findPid() else { return false }
        let sig: Int32 = locked ? SIGSTOP : SIGCONT
        return kill(pid, sig) == 0
    }
}

// MARK: - 5. 虚拟键盘自动弹出开关 (ErhaiTouchKeyboard 原生 ERHAI_OSK_MODE notify 协议)

enum KeyboardController {
    private static let oskProcessName = "erhai-osk"
    private static let prefKey = "ZhiyuControlKbdAutoShow"
    private static let modeBits: UInt64 = 7
    private static let modeManual: UInt64 = 1
    private static let modeAuto: UInt64 = 2
    private static let modeFinger: UInt64 = 3
    private static var modeToken: Int32 = 0
    private static var modeRegistered = false
    private static var lastAppliedMode: UInt64? = nil

    static var isAutoShowEnabled: Bool {
        get {
            if UserDefaults.standard.object(forKey: prefKey) == nil { return false }
            return UserDefaults.standard.bool(forKey: prefKey)
        }
        set {
            UserDefaults.standard.set(newValue, forKey: prefKey)
        }
    }

    static var isScreenLocked: Bool {
        guard let dict = CGSessionCopyCurrentDictionary() as? [String: Any] else { return false }
        if let locked = dict["CGSSessionScreenIsLocked"] as? Bool { return locked }
        if let num = dict["CGSSessionScreenIsLocked"] as? NSNumber { return num.boolValue }
        return false
    }

    static func findOskPid() -> pid_t? {
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
        task.arguments = ["-x", oskProcessName]
        let pipe = Pipe()
        task.standardOutput = pipe
        task.standardError = FileHandle.nullDevice
        do {
            try task.run()
            task.waitUntilExit()
            guard task.terminationStatus == 0 else { return nil }
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            let str = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return str.split(whereSeparator: { $0.isNewline }).first.flatMap { pid_t($0) }
        } catch {
            return nil
        }
    }

    private static func postTouchKeyboardMode(_ mode: UInt64) -> Bool {
        let name = "user.uid.\(getuid()).org.erhai.osk.mode"
        if !modeRegistered {
            if notify_register_check(name, &modeToken) != NOTIFY_STATUS_OK {
                return false
            }
            modeRegistered = true
        }
        let now = clock_gettime_nsec_np(CLOCK_UPTIME_RAW)
        let state = (now & ~modeBits) | (mode & modeBits)
        let s1 = notify_set_state(modeToken, state)
        let s2 = notify_post(name)
        return s1 == NOTIFY_STATUS_OK && s2 == NOTIFY_STATUS_OK
    }

    @discardableResult
    static func applyEffectiveMode(screenLocked: Bool? = nil) -> Bool {
        let locked = screenLocked ?? isScreenLocked
        if locked {
            if let pid = findOskPid() { _ = kill(pid, SIGCONT) }
            let ok = postTouchKeyboardMode(modeFinger)
            if ok { lastAppliedMode = modeFinger }
            return ok
        }
        if !isAutoShowEnabled {
            if let pid = findOskPid() { _ = kill(pid, SIGSTOP) }
            let ok = postTouchKeyboardMode(modeManual)
            if ok { lastAppliedMode = modeManual }
            return ok
        }
        let ok = postTouchKeyboardMode(modeAuto)
        if let pid = findOskPid() { _ = kill(pid, SIGCONT) }
        if ok { lastAppliedMode = modeAuto }
        return ok
    }

    static func syncIfLockStateChanged() {
        let locked = isScreenLocked
        let wantMode: UInt64 = locked ? modeFinger : (isAutoShowEnabled ? modeAuto : modeManual)
        if lastAppliedMode != wantMode {
            _ = applyEffectiveMode(screenLocked: locked)
        }
    }

    static func setAutoShow(enabled: Bool) -> Bool {
        isAutoShowEnabled = enabled
        return applyEffectiveMode(screenLocked: isScreenLocked)
    }
}

// MARK: - 6. 内屏刷新率切换 (CoreGraphics)

enum DisplayController {
    static func targetDisplayID() -> CGDirectDisplayID {
        let maxDisplays: UInt32 = 8
        var active = [CGDirectDisplayID](repeating: 0, count: Int(maxDisplays))
        var count: UInt32 = 0
        if CGGetActiveDisplayList(maxDisplays, &active, &count) == .success {
            let list = active.prefix(Int(count))
            if let builtin = list.first(where: { CGDisplayIsBuiltin($0) != 0 }) {
                return builtin
            }
        }
        return CGMainDisplayID()
    }

    static func currentHz(for id: CGDirectDisplayID) -> Int {
        guard let mode = CGDisplayCopyDisplayMode(id) else { return 0 }
        return Int(llround(mode.refreshRate))
    }

    static func availableRates(for id: CGDirectDisplayID) -> [Int] {
        guard let current = CGDisplayCopyDisplayMode(id) else { return [] }
        let opts = [kCGDisplayShowDuplicateLowResolutionModes: kCFBooleanTrue as Any] as CFDictionary
        guard let modes = CGDisplayCopyAllDisplayModes(id, opts) as? [CGDisplayMode] else { return [] }
        let w = current.width, h = current.height
        let pw = current.pixelWidth, ph = current.pixelHeight
        var rates = Set<Int>()
        for m in modes where m.width == w && m.height == h && m.pixelWidth == pw && m.pixelHeight == ph {
            let hz = Int(llround(m.refreshRate))
            if hz > 0 { rates.insert(hz) }
        }
        return rates.sorted()
    }

    @discardableResult
    static func switchDisplay(id: CGDirectDisplayID, toHz targetHz: Int) -> Bool {
        guard let current = CGDisplayCopyDisplayMode(id) else { return false }
        let opts = [kCGDisplayShowDuplicateLowResolutionModes: kCFBooleanTrue as Any] as CFDictionary
        guard let modes = CGDisplayCopyAllDisplayModes(id, opts) as? [CGDisplayMode] else { return false }
        let w = current.width, h = current.height
        let pw = current.pixelWidth, ph = current.pixelHeight
        guard let desired = modes.first(where: {
            $0.width == w && $0.height == h &&
            $0.pixelWidth == pw && $0.pixelHeight == ph &&
            Int(llround($0.refreshRate)) == targetHz
        }) else { return false }

        var cfg: CGDisplayConfigRef?
        guard CGBeginDisplayConfiguration(&cfg) == .success, let cfg else { return false }
        guard CGConfigureDisplayWithDisplayMode(cfg, id, desired, nil) == .success else {
            CGCancelDisplayConfiguration(cfg)
            return false
        }
        return CGCompleteDisplayConfiguration(cfg, .permanently) == .success
    }
}

// MARK: - 7. Pad 本地配置引擎 (zhiyu-dsp.conf / 系统兼容 / 配置备份)

enum DspPreset: String, CaseIterable {
    case dolby = "杜比"
    case vocal = "人声"
    case bypass = "直通"
}

struct DspConfigState: Equatable {
    var bassHarmMix: Double = 1.32
    var width: Double = 2.15
    var ceilingDb: Double = -1.6
    var bypass: Bool = false

    static let dolbyDefault = DspConfigState(bassHarmMix: 1.32, width: 2.15, ceilingDb: -1.6, bypass: false)
    static let vocalPreset = DspConfigState(bassHarmMix: 0.65, width: 1.60, ceilingDb: -1.6, bypass: false)

    static var defaultConfText: String {
        """
        # zhiyu-dsp v4.1 杜比LR4 强弹性低音定版（平板路径：~/.config/zhiyu-dsp.conf）
        inputGainDb=2.0
        bassHarmMix=1.32
        width=2.15
        spatialMix=0.80
        eqLowDb=12.2
        eqWarmDb=5.4
        eqBoxCutDb=-5.8
        eqPresDb=2.2
        eqAirDb=4.6
        compMakeupDb=5.8
        ceilingDb=-1.6
        hpfBaseHz=88.0
        hpfMaxHz=136.0
        hwVolume=0.99
        bypass=0
        """
    }
}

struct SystemCompatStatus {
    var s2idleCalibrated = false
    var btMtuEnabled = false
    var airplayCompatEnabled = false
}

enum PadConfigManager {
    static var dspConfURL: URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/zhiyu-dsp.conf")
    }

    static func loadDspConfig() -> DspConfigState {
        var st = DspConfigState.dolbyDefault
        guard let text = try? String(contentsOf: dspConfURL, encoding: .utf8) else { return st }
        for rawLine in text.components(separatedBy: .newlines) {
            let line = rawLine.trimmingCharacters(in: .whitespaces)
            if line.isEmpty || line.hasPrefix("#") { continue }
            let parts = line.split(separator: "=", maxSplits: 1)
            guard parts.count == 2 else { continue }
            let key = parts[0].trimmingCharacters(in: .whitespaces)
            let val = parts[1].trimmingCharacters(in: .whitespaces)
            switch key {
            case "bassHarmMix": if let d = Double(val) { st.bassHarmMix = d }
            case "width": if let d = Double(val) { st.width = d }
            case "ceilingDb": if let d = Double(val) { st.ceilingDb = d }
            case "bypass": st.bypass = (val == "1" || val.lowercased() == "true")
            default: break
            }
        }
        return st
    }

    @discardableResult
    static func saveDspConfig(_ st: DspConfigState, preset: DspPreset? = nil) -> Bool {
        let fm = FileManager.default
        let dir = dspConfURL.deletingLastPathComponent()
        try? fm.createDirectory(at: dir, withIntermediateDirectories: true)

        let existing = (try? String(contentsOf: dspConfURL, encoding: .utf8)) ?? DspConfigState.defaultConfText
        var lines = existing.components(separatedBy: .newlines)
        var updates: [String: String] = [
            "bassHarmMix": String(format: "%.2f", st.bassHarmMix),
            "width": String(format: "%.2f", st.width),
            "ceilingDb": String(format: "%.1f", st.ceilingDb),
            "bypass": st.bypass ? "1" : "0",
        ]
        if preset == .dolby {
            updates["eqLowDb"] = "12.2"
            updates["eqWarmDb"] = "5.4"
            updates["eqPresDb"] = "2.2"
            updates["spatialMix"] = "0.80"
        } else if preset == .vocal {
            updates["eqLowDb"] = "6.0"
            updates["eqWarmDb"] = "3.0"
            updates["eqPresDb"] = "4.2"
            updates["spatialMix"] = "0.55"
        }

        var seen = Set<String>()
        for i in lines.indices {
            let trimmed = lines[i].trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty || trimmed.hasPrefix("#") { continue }
            let parts = trimmed.split(separator: "=", maxSplits: 1)
            guard parts.count == 2 else { continue }
            let k = parts[0].trimmingCharacters(in: .whitespaces)
            if let v = updates[k] {
                lines[i] = "\(k)=\(v)"
                seen.insert(k)
            }
        }
        for (k, v) in updates.sorted(by: { $0.key < $1.key }) where !seen.contains(k) {
            lines.append("\(k)=\(v)")
        }
        let body = lines.joined(separator: "\n").trimmingCharacters(in: .newlines) + "\n"
        do {
            try body.write(to: dspConfURL, atomically: true, encoding: .utf8)
            reloadDspAgent()
            return true
        } catch {
            return false
        }
    }

    static func resetDspDefault() -> DspConfigState {
        let fm = FileManager.default
        try? fm.createDirectory(at: dspConfURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? (DspConfigState.defaultConfText + "\n").write(to: dspConfURL, atomically: true, encoding: .utf8)
        reloadDspAgent()
        return .dolbyDefault
    }

    static func reloadDspAgent() {
        let uid = getuid()
        for label in ["org.foxshuo.zhiyu-dsp", "com.foxshuo.zhiyu-dsp", "org.erhai.zhiyu-dsp"] {
            let t = Process()
            t.executableURL = URL(fileURLWithPath: "/bin/launchctl")
            t.arguments = ["kickstart", "-k", "gui/\(uid)/\(label)"]
            t.standardOutput = FileHandle.nullDevice
            t.standardError = FileHandle.nullDevice
            try? t.run()
            t.waitUntilExit()
        }
    }

    static func runOutput(_ path: String, _ args: [String]) -> String? {
        let t = Process()
        t.executableURL = URL(fileURLWithPath: path)
        t.arguments = args
        let pipe = Pipe()
        t.standardOutput = pipe
        t.standardError = FileHandle.nullDevice
        do {
            try t.run()
            t.waitUntilExit()
            guard t.terminationStatus == 0 else { return nil }
            return String(data: pipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8)
        } catch {
            return nil
        }
    }

    static func readSystemCompat() -> SystemCompatStatus {
        var st = SystemCompatStatus()
        if let pm = runOutput("/usr/bin/pmset", ["-g"]) {
            let hasZero: (String) -> Bool = { key in
                pm.range(of: "\\b\(key)\\s+0\\b", options: .regularExpression) != nil
            }
            st.s2idleCalibrated = hasZero("powernap") && hasZero("tcpkeepalive") && hasZero("ttyskeepawake")
        }
        if let bt = runOutput("/usr/bin/defaults", ["read", "/Library/Preferences/com.apple.MobileBluetooth.debug", "GATT"]) {
            st.btMtuEnabled = bt.contains("MTU = 512") || bt.contains("MTU = \"512\"")
        }
        if let cm = runOutput("/usr/bin/defaults", ["read", "/Library/Preferences/com.apple.coremedia", "wirelessdisplay_encoder_codec_type"]) {
            st.airplayCompatEnabled = cm.trimmingCharacters(in: .whitespacesAndNewlines) == "avc1"
        }
        return st
    }

    static func applySystemCompatCalibration() -> Bool {
        let cmds = [
            "/usr/bin/pmset -a powernap 0 tcpkeepalive 0 ttyskeepawake 0 proximitywake 0",
            "/usr/bin/defaults write /Library/Preferences/com.apple.MobileBluetooth.debug GATT -dict-add MTU -int 512",
            "/usr/bin/defaults write /Library/Preferences/com.apple.airplay AVConferenceBasedScreenMirroring -int 0",
            "/usr/bin/defaults write /Library/Preferences/com.apple.airplay senderSupports4k60444 -int 0",
            "/usr/bin/defaults write /Library/Preferences/com.apple.coremedia wirelessdisplay_encoder_codec_type -string avc1",
            "/usr/bin/defaults write /Library/Preferences/com.apple.Sharing PINPairingAirDrop -bool false",
        ].joined(separator: " && ")
        let src = "do shell script \"\(cmds)\" with administrator privileges"
        let script = NSAppleScript(source: src)
        var err: NSDictionary?
        _ = script?.executeAndReturnError(&err)
        return err == nil
    }
}

// MARK: - 8. Pad 本地驱动与组件更新引擎 (推送检测 / 下载校验 / 本地包导入)

struct PadManifestEntry: Codable {
    let name: String
    let version: String?
    let asset: String?
    let sha256: String?
}

struct PadUpdaterMeta: Codable {
    let asset: String?
    let sha256: String?
    let bytes: Int64?
    let version: String?
}

struct PadUpdateManifest: Codable {
    let release_tag: String?
    let published_at: String?
    let summary: String?
    let base_version: String?
    let components: [PadManifestEntry]?
    let configs: [PadManifestEntry]?
    let pad_updater: PadUpdaterMeta?
}

struct ReleaseAssetInfo {
    let name: String
    let downloadURL: URL
    let size: Int64
}

struct RemoteReleaseInfo {
    let tag: String
    let version: String
    let publishedAt: String
    let summary: String
    let isPreRelease: Bool
    let assets: [ReleaseAssetInfo]
    let manifest: PadUpdateManifest?
}

struct LocalComponentStatus: Identifiable {
    let id: String
    let title: String
    let localVersion: String
    let remoteVersion: String?
    let hasUpdate: Bool
    let assetName: String?
    let downloadURL: URL?
    let expectedSha256: String?
    let extraDownloads: [(name: String, url: URL, sha256: String?)]
    let installKind: InstallKind

    enum InstallKind {
        case appBundle(destPath: String, launchLabel: String?)
        case dspBinary
        case configSync
        case bootAFlash
        case bootBaselineCache
    }
}

enum PadLocalInstaller {
    static let overrideMarkerDir = "/private/var/db/foxshuo-local-overrides"

    static func installedBundleVersion(paths: [String]) -> String? {
        for p in paths {
            let plist = URL(fileURLWithPath: p).appendingPathComponent("Contents/Info.plist")
            if let dict = NSDictionary(contentsOf: plist) as? [String: Any],
               let ver = dict["CFBundleShortVersionString"] as? String, !ver.isEmpty {
                return ver
            }
        }
        return nil
    }

    static func sha256Hex(of url: URL) -> String? {
        guard let fh = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? fh.close() }
        var hasher = SHA256()
        while true {
            let data = fh.readData(ofLength: 1 << 20)
            if data.isEmpty { break }
            hasher.update(data: data)
        }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }

    static func findZstdBinary() -> String? {
        for cand in ["/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/opt/erhai/bin/zstd", "/usr/bin/zstd"] {
            if FileManager.default.isExecutableFile(atPath: cand) { return cand }
        }
        return nil
    }

    static func extractArchive(_ archiveURL: URL, to stageDir: URL) -> Bool {
        let fm = FileManager.default
        try? fm.createDirectory(at: stageDir, withIntermediateDirectories: true)
        let name = archiveURL.lastPathComponent.lowercased()
        if name.hasSuffix(".zip") {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/ditto")
            p.arguments = ["-xk", archiveURL.path, stageDir.path]
            p.standardError = FileHandle.nullDevice
            try? p.run()
            p.waitUntilExit()
            return p.terminationStatus == 0
        }
        if name.hasSuffix(".tar.gz") || name.hasSuffix(".tgz") {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/tar")
            p.arguments = ["-xzf", archiveURL.path, "-C", stageDir.path]
            p.standardError = FileHandle.nullDevice
            try? p.run()
            p.waitUntilExit()
            return p.terminationStatus == 0
        }
        if name.hasSuffix(".tar.zst") || name.hasSuffix(".zst") {
            guard let zstd = findZstdBinary() else { return false }
            let tarOut = stageDir.appendingPathComponent(".unpacked.tar")
            let dec = Process()
            dec.executableURL = URL(fileURLWithPath: zstd)
            dec.arguments = ["-d", "-q", "-f", archiveURL.path, "-o", tarOut.path]
            try? dec.run()
            dec.waitUntilExit()
            guard dec.terminationStatus == 0 else { return false }
            let untar = Process()
            untar.executableURL = URL(fileURLWithPath: "/usr/bin/tar")
            untar.arguments = ["-xf", tarOut.path, "-C", stageDir.path]
            try? untar.run()
            untar.waitUntilExit()
            try? fm.removeItem(at: tarOut)
            return untar.terminationStatus == 0
        }
        return false
    }

    static func locateItem(named targetName: String, inside root: URL) -> URL? {
        let fm = FileManager.default
        guard let en = fm.enumerator(at: root, includingPropertiesForKeys: nil) else { return nil }
        for case let item as URL in en where item.lastPathComponent == targetName {
            return item
        }
        return nil
    }

    static func installAppBundle(from srcApp: URL, to destPath: String, markerName: String, relaunchSelf: Bool) -> Bool {
        let fm = FileManager.default
        let dstURL = URL(fileURLWithPath: destPath)

        // Strip quarantine first
        let xattr = Process()
        xattr.executableURL = URL(fileURLWithPath: "/usr/bin/xattr")
        xattr.arguments = ["-dr", "com.apple.quarantine", srcApp.path]
        xattr.standardError = FileHandle.nullDevice
        try? xattr.run()
        xattr.waitUntilExit()

        if relaunchSelf {
            let pid = ProcessInfo.processInfo.processIdentifier
            let script = """
            while kill -0 \(pid) 2>/dev/null; do sleep 0.2; done
            rm -rf "\(destPath)"
            /usr/bin/ditto "\(srcApp.path)" "\(destPath)"
            mkdir -p "\(overrideMarkerDir)" 2>/dev/null && touch "\(overrideMarkerDir)/\(markerName)" 2>/dev/null || true
            open "\(destPath)"
            """
            let sh = Process()
            sh.executableURL = URL(fileURLWithPath: "/bin/sh")
            sh.arguments = ["-c", script]
            try? sh.run()
            DispatchQueue.main.async { NSApp.terminate(nil) }
            return true
        }

        // Try direct replacement first (removes symlink safely so ditto won't nest)
        do {
            if fm.fileExists(atPath: destPath) || (try? fm.attributesOfItem(atPath: destPath)) != nil {
                try fm.removeItem(at: dstURL)
            }
            try fm.createDirectory(at: dstURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            try fm.copyItem(at: srcApp, to: dstURL)
            try? fm.createDirectory(atPath: overrideMarkerDir, withIntermediateDirectories: true)
            fm.createFile(atPath: "\(overrideMarkerDir)/\(markerName)", contents: Data())
            return true
        } catch {
            let cmd = "rm -rf '\(destPath)' && /usr/bin/ditto '\(srcApp.path)' '\(destPath)' && /bin/mkdir -p '\(overrideMarkerDir)' && /usr/bin/touch '\(overrideMarkerDir)/\(markerName)'"
            let script = NSAppleScript(source: "do shell script \"\(cmd)\" with administrator privileges")
            var err: NSDictionary?
            _ = script?.executeAndReturnError(&err)
            return err == nil
        }
    }

    static func findPython3() -> String? {
        var candidates: [String] = []
        if let envPy = ProcessInfo.processInfo.environment["FOXSHUO_PYTHON"], !envPy.isEmpty {
            candidates.append(envPy)
        }
        candidates += [
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
            "/Library/Developer/CommandLineTools/usr/bin/python3",
        ]
        // Only probe /usr/bin/python3 when CLT/Xcode is configured so macOS won't pop the CLT install dialog.
        let sel = Process()
        sel.executableURL = URL(fileURLWithPath: "/usr/bin/xcode-select")
        sel.arguments = ["-p"]
        sel.standardOutput = FileHandle.nullDevice
        sel.standardError = FileHandle.nullDevice
        if (try? sel.run()) != nil {
            sel.waitUntilExit()
            if sel.terminationStatus == 0 {
                candidates.append("/usr/bin/python3")
            }
        }
        for path in candidates where FileManager.default.isExecutableFile(atPath: path) {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: path)
            p.arguments = ["--version"]
            p.standardOutput = FileHandle.nullDevice
            p.standardError = FileHandle.nullDevice
            if (try? p.run()) != nil {
                p.waitUntilExit()
                if p.terminationStatus == 0 { return path }
            }
        }
        return nil
    }
}

enum PadBootUpdater {
    static let requiredPrebuiltFiles = [
        "PREBUILT-SHA256SUMS",
        "prebuilt-manifest.json",
        "zhiyu-prebuilt-boot.tar.zst",
        "zhiyu-prebuilt-kernel.tar.zst",
        "zhiyu-prebuilt-kexts.tar.zst",
        "zhiyu-prebuilt-userland.tar.zst",
    ]

    static func hasKernelBootASysctl() -> Bool {
        var mib = [Int32](repeating: 0, count: 8)
        var count = mib.count
        return sysctlnametomib("machdep.foxshuo_boot_a", &mib, &count) == 0
    }

    static func findBootFlashBinary() -> String? {
        for cand in ["/usr/local/bin/foxshuo-boot-flash", "/opt/erhai/bin/foxshuo-boot-flash"] {
            if FileManager.default.isExecutableFile(atPath: cand) { return cand }
        }
        return nil
    }

    static func findInstalledUpdaterDir() -> URL? {
        for cand in ["/usr/local/libexec/foxshuo-pad-update", "/opt/erhai/libexec/foxshuo-pad-update"] {
            let bin = URL(fileURLWithPath: cand).appendingPathComponent("foxshuo-pad-update")
            if FileManager.default.isExecutableFile(atPath: bin.path) {
                return URL(fileURLWithPath: cand)
            }
        }
        return nil
    }

    static func isSupported() -> Bool {
        hasKernelBootASysctl() && findBootFlashBinary() != nil
    }

    static func hasAllPrebuiltAssets(_ assets: [ReleaseAssetInfo]) -> Bool {
        let names = Set(assets.map { $0.name })
        return requiredPrebuiltFiles.allSatisfy { names.contains($0) }
    }

    static func parseSha256Sums(_ text: String) -> [String: String] {
        var out: [String: String] = [:]
        for rawLine in text.components(separatedBy: .newlines) {
            let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            if line.isEmpty || line.hasPrefix("#") { continue }
            let parts = line.split(maxSplits: 1, omittingEmptySubsequences: true) { $0 == " " || $0 == "\t" }
            guard parts.count == 2, parts[0].count == 64 else { continue }
            var name = String(parts[1]).trimmingCharacters(in: .whitespaces)
            if name.hasPrefix("*") { name.removeFirst() }
            out[name] = String(parts[0]).lowercased()
        }
        return out
    }

    static func downloadSync(url: URL, to dest: URL) -> Bool {
        let fm = FileManager.default
        try? fm.createDirectory(at: dest.deletingLastPathComponent(), withIntermediateDirectories: true)
        let sem = DispatchSemaphore(value: 0)
        var ok = false
        URLSession.shared.downloadTask(with: url) { tmpURL, resp, err in
            defer { sem.signal() }
            if let http = resp as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
                return
            }
            guard let tmpURL, err == nil else { return }
            try? fm.removeItem(at: dest)
            if (try? fm.moveItem(at: tmpURL, to: dest)) != nil {
                ok = true
            }
        }.resume()
        sem.wait()
        return ok
    }

    static func runPythonScript(_ python: String, script: String, pythonPath: URL, args: [String] = []) -> (Int32, String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: python)
        p.arguments = ["-c", script] + args
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPATH"] = pythonPath.path
        p.environment = env
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = pipe
        do {
            try p.run()
            p.waitUntilExit()
            let out = String(data: pipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
            return (p.terminationStatus, out)
        } catch {
            return (-1, error.localizedDescription)
        }
    }

    static func runAppleScriptPrivilegedShell(_ command: String) -> (Bool, String) {
        let esc = command.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"")
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        p.arguments = ["-e", "do shell script \"\(esc)\" with administrator privileges"]
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = pipe
        do {
            try p.run()
            p.waitUntilExit()
            let out = String(data: pipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
            return (p.terminationStatus == 0, out.trimmingCharacters(in: .whitespacesAndNewlines))
        } catch {
            return (false, error.localizedDescription)
        }
    }
}

@MainActor
final class UpdateManager: ObservableObject {
    @Published var autoCheck: Bool {
        didSet { UserDefaults.standard.set(autoCheck, forKey: "FoxshuoUpdateAutoCheck") }
    }
    @Published var pushNotify: Bool {
        didSet { UserDefaults.standard.set(pushNotify, forKey: "FoxshuoUpdatePushNotify") }
    }
    @Published var includePreRelease: Bool {
        didSet { UserDefaults.standard.set(includePreRelease, forKey: "FoxshuoUpdatePreRelease") }
    }
    @Published var repoSlug: String {
        didSet { UserDefaults.standard.set(repoSlug, forKey: "FoxshuoUpdateRepo") }
    }

    @Published var isChecking = false
    @Published var isApplying = false
    @Published var statusMessage: String = ""
    @Published var latestRelease: RemoteReleaseInfo? = nil
    @Published var lastCheckedText: String = "尚未检查"
    @Published var components: [LocalComponentStatus] = []

    private var lastNotifiedTag: String {
        get { UserDefaults.standard.string(forKey: "FoxshuoLastNotifiedTag") ?? "" }
        set { UserDefaults.standard.set(newValue, forKey: "FoxshuoLastNotifiedTag") }
    }

    var currentAppVersion: String {
        (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "2.0.0"
    }

    var hasUpdateBanner: Bool {
        guard let rel = latestRelease else { return false }
        if components.contains(where: { $0.hasUpdate }) { return true }
        if rel.manifest == nil {
            return Self.isVersionNewer(rel.version, than: currentBaselineTag)
        }
        return false
    }

    var bootFlashSupported: Bool {
        PadBootUpdater.isSupported()
    }

    var currentBaselineTag: String {
        UserDefaults.standard.string(forKey: "FoxshuoKnownPadReleaseTag") ?? "v17"
    }

    private var appliedSystemSettingsVersion: String {
        get { UserDefaults.standard.string(forKey: "FoxshuoAppliedSystemSettingsVersion") ?? "" }
        set { UserDefaults.standard.set(newValue, forKey: "FoxshuoAppliedSystemSettingsVersion") }
    }

    init() {
        let ud = UserDefaults.standard
        self.autoCheck = ud.object(forKey: "FoxshuoUpdateAutoCheck") == nil ? true : ud.bool(forKey: "FoxshuoUpdateAutoCheck")
        self.pushNotify = ud.object(forKey: "FoxshuoUpdatePushNotify") == nil ? true : ud.bool(forKey: "FoxshuoUpdatePushNotify")
        self.includePreRelease = ud.bool(forKey: "FoxshuoUpdatePreRelease")
        self.repoSlug = ud.string(forKey: "FoxshuoUpdateRepo") ?? "liub33960-svg/xiaoxin-gt13-tb378fc-installer"
        rebuildLocalComponents()
    }

    nonisolated static func normalizeVersion(_ raw: String) -> String {
        raw.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: #"^[vV]"#, with: "", options: .regularExpression)
    }

    static func isVersionNewer(_ candidate: String, than current: String) -> Bool {
        let a = normalizeVersion(candidate)
        let b = normalizeVersion(current)
        if a.isEmpty || b.isEmpty { return false }
        return a.compare(b, options: .numeric) == .orderedDescending
    }

    private static func compactBaselineDisplay(_ full: String) -> String {
        if let range = full.range(of: #"\d+\.\d+(?:\.\d+)?\s*\([0-9a-fA-F]+\)"#, options: .regularExpression) {
            return String(full[range])
        }
        return full
    }

    func rebuildLocalComponents() {
        let controlVer = currentAppVersion
        let cameraVer = PadLocalInstaller.installedBundleVersion(paths: [
            "/Applications/foxshuoCamera.app",
            "/opt/erhai/Applications/foxshuoCamera.app",
        ]) ?? "1.2.3"
        let kbdVer = PadLocalInstaller.installedBundleVersion(paths: [
            "/Library/Input Methods/ErhaiTouchKeyboard.app",
            "/System/Library/TextInput/ErhaiTouchKeyboard.app",
        ]) ?? "1.1.0"
        let dspExists = FileManager.default.fileExists(atPath: "/usr/local/bin/zhiyu-dsp")
            || FileManager.default.fileExists(atPath: "/opt/erhai/bin/zhiyu-dsp")
        let dspConfText = (try? String(contentsOf: PadConfigManager.dspConfURL, encoding: .utf8)) ?? ""
        let dspConfVer: String? = {
            guard let r = dspConfText.range(of: #"zhiyu-dsp\s+v(\d+(?:\.\d+)*)"#, options: [.regularExpression, .caseInsensitive]) else {
                return nil
            }
            let s = String(dspConfText[r])
            return s.components(separatedBy: CharacterSet(charactersIn: "vV ")).last
        }()
        let dspVer = dspExists ? (dspConfVer ?? "4.1") : "未安装"
        let fullBootVer = HardwareProbe.fullBootBaseline()
        let bootVer = HardwareProbe.currentBootBaseline()

        let rel = latestRelease
        let manifest = rel?.manifest

        func findComp(_ name: String) -> PadManifestEntry? {
            manifest?.components?.first(where: { $0.name == name })
        }
        func findConfig(_ name: String) -> PadManifestEntry? {
            manifest?.configs?.first(where: { $0.name == name })
        }
        func assetURL(for entry: PadManifestEntry?, fallbackNames: [String]) -> (String?, URL?, String?) {
            if let entry, let a = entry.asset, let found = rel?.assets.first(where: { $0.name == a }) {
                return (a, found.downloadURL, entry.sha256)
            }
            for n in fallbackNames {
                if let found = rel?.assets.first(where: { $0.name == n }) {
                    return (n, found.downloadURL, entry?.sha256)
                }
            }
            return (nil, nil, nil)
        }

        let ctrlRemote = findComp("foxshuoControl")
        let ctrlAsset = assetURL(for: ctrlRemote, fallbackNames: ["foxshuoControl.app.zip"])
        let ctrlNewer = ctrlRemote?.version.map { Self.isVersionNewer($0, than: controlVer) } ?? false

        let dspRemote = findComp("zhiyu-dsp")
        let dspAsset = assetURL(for: dspRemote, fallbackNames: ["zhiyu-dsp.tar.gz", "zhiyu-dsp.zip"])
        let dspNewer = dspRemote?.version.map { Self.isVersionNewer($0, than: dspVer) } ?? false

        let kbdRemote = findComp("ErhaiTouchKeyboard")
        let camRemote = findComp("foxshuoCamera")
        let kbdAsset = assetURL(for: kbdRemote, fallbackNames: ["ErhaiTouchKeyboard.tar.gz"])
        let camAsset = assetURL(for: camRemote, fallbackNames: ["foxshuoCamera.app.zip"])
        let kbdNewer = kbdRemote?.version.map { Self.isVersionNewer($0, than: kbdVer) } ?? false
        let camNewer = camRemote?.version.map { Self.isVersionNewer($0, than: cameraVer) } ?? false

        var appsPrimary = (kbdAsset.1 != nil ? kbdAsset : camAsset)
        var appsExtras: [(name: String, url: URL, sha256: String?)] = []
        if kbdNewer && camNewer {
            appsPrimary = kbdAsset
            if let cn = camAsset.0, let cu = camAsset.1 {
                appsExtras.append((name: cn, url: cu, sha256: camAsset.2))
            }
        } else if camNewer && !kbdNewer {
            appsPrimary = camAsset
        }
        let appsRemoteVer: String? = {
            if kbdNewer && camNewer, let kv = kbdRemote?.version, let cv = camRemote?.version {
                return "v\(Self.normalizeVersion(kv)) / v\(Self.normalizeVersion(cv))"
            }
            if camNewer && !kbdNewer {
                return camRemote?.version.map { "v\(Self.normalizeVersion($0))" }
            }
            return (kbdRemote?.version ?? camRemote?.version).map { "v\(Self.normalizeVersion($0))" }
        }()

        let dspConfRemote = findConfig("zhiyu-dsp.conf")
        let sysSettingsRemote = findConfig("system-settings")
        let defaultsAsset = assetURL(for: dspConfRemote ?? sysSettingsRemote, fallbackNames: ["foxshuo-defaults.tar.gz"])
        let defaultsRemoteVer = dspConfRemote?.version.map { "v\(Self.normalizeVersion($0))" } ?? sysSettingsRemote?.version
        let dspConfNewer = dspConfRemote?.version.map { Self.isVersionNewer($0, than: dspConfVer ?? "4.1") } ?? false

        let remoteSysFw = manifest?.base_version
        let bootNewer: Bool = {
            if let remoteSysFw, !remoteSysFw.isEmpty, !fullBootVer.isEmpty {
                return remoteSysFw != fullBootVer
            }
            return rel.map { Self.isVersionNewer($0.version, than: currentBaselineTag) } ?? false
        }()
        let bootRemote = remoteSysFw.map { Self.compactBaselineDisplay($0) } ?? manifest?.release_tag ?? rel?.tag
        let sysSettingsNewer: Bool = {
            guard let sv = sysSettingsRemote?.version, !sv.isEmpty else { return false }
            if !appliedSystemSettingsVersion.isEmpty {
                return sv != appliedSystemSettingsVersion
            }
            return bootNewer
        }()
        let defaultsNewer = dspConfNewer || sysSettingsNewer

        let prebuiltReady = rel.map { PadBootUpdater.hasAllPrebuiltAssets($0.assets) } ?? false
        let bootKind: LocalComponentStatus.InstallKind = (prebuiltReady && PadBootUpdater.isSupported()) ? .bootAFlash : .bootBaselineCache
        let installerAsset = rel?.assets.first { $0.name == "prebuilt-manifest.json" }
            ?? rel?.assets.first { $0.name.hasSuffix(".zip") && $0.name.contains("foxshuoInstaller") }
            ?? rel?.assets.first { $0.name == "zhiyu-prebuilt-userland.tar.zst" }

        components = [
            LocalComponentStatus(
                id: "control",
                title: "foxshuoControl",
                localVersion: "v\(controlVer)",
                remoteVersion: ctrlRemote?.version.map { "v\(Self.normalizeVersion($0))" },
                hasUpdate: ctrlNewer,
                assetName: ctrlAsset.0,
                downloadURL: ctrlAsset.1,
                expectedSha256: ctrlAsset.2,
                extraDownloads: [],
                installKind: .appBundle(destPath: Bundle.main.bundlePath, launchLabel: nil)
            ),
            LocalComponentStatus(
                id: "dsp",
                title: "zhiyu-dsp 引擎",
                localVersion: dspVer == "未安装" ? dspVer : "v\(dspVer)",
                remoteVersion: dspRemote?.version.map { "v\(Self.normalizeVersion($0))" },
                hasUpdate: dspNewer,
                assetName: dspAsset.0,
                downloadURL: dspAsset.1,
                expectedSha256: dspAsset.2,
                extraDownloads: [],
                installKind: .dspBinary
            ),
            LocalComponentStatus(
                id: "apps",
                title: "软键盘 / 双摄",
                localVersion: "v\(kbdVer) / v\(cameraVer)",
                remoteVersion: appsRemoteVer,
                hasUpdate: kbdNewer || camNewer,
                assetName: appsPrimary.0,
                downloadURL: appsPrimary.1,
                expectedSha256: appsPrimary.2,
                extraDownloads: appsExtras,
                installKind: .appBundle(destPath: (camNewer && !kbdNewer) ? "/Applications/foxshuoCamera.app" : "/Library/Input Methods/ErhaiTouchKeyboard.app", launchLabel: nil)
            ),
            LocalComponentStatus(
                id: "defaults",
                title: "系统默认配置",
                localVersion: "v\(dspConfVer ?? "4.1")",
                remoteVersion: defaultsRemoteVer,
                hasUpdate: defaultsNewer,
                assetName: defaultsAsset.0,
                downloadURL: defaultsAsset.1,
                expectedSha256: defaultsAsset.2,
                extraDownloads: [],
                installKind: .configSync
            ),
            LocalComponentStatus(
                id: "boot",
                title: "内核 / Kext (boot_a)",
                localVersion: bootVer,
                remoteVersion: bootRemote,
                hasUpdate: bootNewer,
                assetName: prebuiltReady ? "zhiyu-prebuilt-*.tar.zst" : installerAsset?.name,
                downloadURL: installerAsset?.downloadURL,
                expectedSha256: nil,
                extraDownloads: [],
                installKind: bootKind
            ),
        ]
    }

    func checkForUpdates(userInitiated: Bool) {
        guard !isChecking else { return }
        isChecking = true
        if userInitiated { statusMessage = "正在从 GitHub 拉取推送清单…" }

        let endpoint = includePreRelease
            ? "https://api.github.com/repos/\(repoSlug)/releases?per_page=5"
            : "https://api.github.com/repos/\(repoSlug)/releases/latest"
        guard let url = URL(string: endpoint) else {
            isChecking = false
            statusMessage = "更新源地址无效"
            return
        }

        var req = URLRequest(url: url)
        req.setValue("foxshuoControl/\(currentAppVersion)", forHTTPHeaderField: "User-Agent")
        req.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        req.timeoutInterval = 15

        URLSession.shared.dataTask(with: req) { [weak self] data, _, err in
            guard let self else { return }
            if let err {
                Task { @MainActor in
                    self.isChecking = false
                    if userInitiated { self.statusMessage = "检查失败：\(err.localizedDescription)" }
                }
                return
            }
            guard let data else {
                Task { @MainActor in
                    self.isChecking = false
                    if userInitiated { self.statusMessage = "未收到发布响应" }
                }
                return
            }

            let parsedObj: [String: Any]?
            if let single = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                parsedObj = single
            } else if let arr = (try? JSONSerialization.jsonObject(with: data)) as? [[String: Any]] {
                parsedObj = arr.first
            } else {
                parsedObj = nil
            }

            guard let json = parsedObj, let tag = json["tag_name"] as? String else {
                Task { @MainActor in
                    self.isChecking = false
                    if userInitiated { self.statusMessage = "未解析到版本信息" }
                }
                return
            }

            let rawAssets = (json["assets"] as? [[String: Any]]) ?? []
            let assets: [ReleaseAssetInfo] = rawAssets.compactMap { item in
                guard let name = item["name"] as? String,
                      let dlStr = item["browser_download_url"] as? String,
                      let dl = URL(string: dlStr) else { return nil }
                let size = (item["size"] as? NSNumber)?.int64Value ?? 0
                return ReleaseAssetInfo(name: name, downloadURL: dl, size: size)
            }
            let body = (json["body"] as? String) ?? ""
            let firstLineSummary = body.components(separatedBy: .newlines)
                .map { $0.trimmingCharacters(in: CharacterSet(charactersIn: " #*-•>")) }
                .first { !$0.isEmpty } ?? "包含新驱动、配置与体验优化"
            let pub = String(((json["published_at"] as? String) ?? "").prefix(10))
            let isPre = (json["prerelease"] as? Bool) ?? false

            let manifestAsset = assets.first { $0.name == "pad-update-manifest.json" }
            let finishWithManifest: (PadUpdateManifest?) -> Void = { manifest in
                let summary = manifest?.summary ?? firstLineSummary
                let info = RemoteReleaseInfo(
                    tag: tag,
                    version: Self.normalizeVersion(tag),
                    publishedAt: pub,
                    summary: summary,
                    isPreRelease: isPre,
                    assets: assets,
                    manifest: manifest
                )
                Task { @MainActor in
                    self.latestRelease = info
                    let df = DateFormatter()
                    df.dateFormat = "HH:mm"
                    self.lastCheckedText = "检查于 \(df.string(from: Date()))"
                    self.isChecking = false
                    self.rebuildLocalComponents()
                    if self.hasUpdateBanner {
                        self.statusMessage = "发现新版本推送 \(tag)：\(summary)"
                        if self.pushNotify && self.lastNotifiedTag != tag {
                            self.lastNotifiedTag = tag
                            self.deliverPushNotification(tag: tag, summary: summary)
                        }
                    } else if userInitiated {
                        self.statusMessage = "当前已同步最新版本（\(tag)）"
                    }
                }
            }

            if let mURL = manifestAsset?.downloadURL {
                var mReq = URLRequest(url: mURL)
                mReq.timeoutInterval = 12
                URLSession.shared.dataTask(with: mReq) { mData, _, _ in
                    let manifest = mData.flatMap { try? JSONDecoder().decode(PadUpdateManifest.self, from: $0) }
                    finishWithManifest(manifest)
                }.resume()
            } else {
                finishWithManifest(nil)
            }
        }.resume()
    }

    private func deliverPushNotification(tag: String, summary: String) {
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
            guard granted else { return }
            let content = UNMutableNotificationContent()
            content.title = "foxshuo 新版本推送 \(tag)"
            content.body = summary
            content.sound = .default
            let req = UNNotificationRequest(identifier: "foxshuo.push.\(tag)", content: content, trigger: nil)
            center.add(req, withCompletionHandler: nil)
        }
    }

    func applyComponentUpdate(_ comp: LocalComponentStatus) {
        guard !isApplying else { return }
        if case .bootAFlash = comp.installKind {
            guard let rel = latestRelease else { return }
            startBootAUpdate(release: rel)
            return
        }
        guard let url = comp.downloadURL else {
            statusMessage = "当前 Release 未提供 \(comp.title) 独立包，请使用「导入本地包」"
            return
        }
        let releaseTag = latestRelease?.tag
        let sysSettingsVer = latestRelease?.manifest?.configs?.first(where: { $0.name == "system-settings" })?.version
        isApplying = true
        statusMessage = "正在下载 \(comp.assetName ?? comp.title)…"

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            let stage = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("foxshuo_upd_\(UUID().uuidString)")
            let fm = FileManager.default
            try? fm.createDirectory(at: stage, withIntermediateDirectories: true)
            defer { try? fm.removeItem(at: stage) }

            let allItems: [(name: String, url: URL, sha256: String?)] = [(comp.assetName ?? "package.zip", url, comp.expectedSha256)] + comp.extraDownloads
            var downloadedFiles: [URL] = []

            for item in allItems {
                let dst = stage.appendingPathComponent(item.name)
                guard PadBootUpdater.downloadSync(url: item.url, to: dst) else {
                    Task { @MainActor in
                        self.isApplying = false
                        self.statusMessage = "下载失败：\(item.name)"
                    }
                    return
                }
                if let expected = item.sha256?.lowercased(),
                   let actual = PadLocalInstaller.sha256Hex(of: dst)?.lowercased(),
                   actual != expected {
                    Task { @MainActor in
                        self.isApplying = false
                        self.statusMessage = "SHA-256 校验失败（\(item.name)），已终止安装"
                    }
                    return
                }
                downloadedFiles.append(dst)
            }

            if case .bootBaselineCache = comp.installKind, let first = downloadedFiles.first {
                let dlDir = fm.homeDirectoryForCurrentUser.appendingPathComponent("Downloads/foxshuo-updates")
                try? fm.createDirectory(at: dlDir, withIntermediateDirectories: true)
                let dst = dlDir.appendingPathComponent(first.lastPathComponent)
                try? fm.removeItem(at: dst)
                do {
                    try fm.moveItem(at: first, to: dst)
                    let hint = PadBootUpdater.isSupported() ? "已缓存到 Downloads/foxshuo-updates/\(dst.lastPathComponent)"
                        : "当前底包暂不支持免电脑直刷（请先用电脑有线 Mode C 升一次），包已缓存至 Downloads/foxshuo-updates"
                    Task { @MainActor in
                        self.isApplying = false
                        self.statusMessage = hint
                    }
                } catch {
                    Task { @MainActor in
                        self.isApplying = false
                        self.statusMessage = "保存缓存包失败：\(error.localizedDescription)"
                    }
                }
                return
            }

            var ok = false
            for file in downloadedFiles {
                if self.installFromLocalArchive(file, preferredId: comp.id, tag: releaseTag) {
                    ok = true
                }
            }
            Task { @MainActor in
                self.isApplying = false
                if ok {
                    if comp.id == "defaults", let sysSettingsVer, !sysSettingsVer.isEmpty {
                        self.appliedSystemSettingsVersion = sysSettingsVer
                    }
                    self.statusMessage = "\(comp.title) 本地更新成功"
                    self.rebuildLocalComponents()
                } else {
                    self.statusMessage = "安装失败或压缩包内未找到目标组件"
                }
            }
        }
    }

    private func startBootAUpdate(release rel: RemoteReleaseInfo) {
        guard !isApplying else { return }
        guard PadBootUpdater.isSupported(), let bootFlashBin = PadBootUpdater.findBootFlashBinary() else {
            statusMessage = "当前底包缺少 machdep.foxshuo_boot_a 或 foxshuo-boot-flash，请先有线 Mode C 升级一次"
            return
        }
        guard let python3 = PadLocalInstaller.findPython3() else {
            statusMessage = "未检测到可用的 Python 3（请先安装 Homebrew python3 或 Xcode CLT）"
            return
        }
        let telem = PowerDriver.readTelemetry()
        if telem.available && !telem.online && telem.socPct < 35 {
            statusMessage = "当前电量 \(telem.socPct)% 低于 35% 且未接电源，请充电或插电后再更新 boot_a"
            return
        }

        let alert = NSAlert()
        alert.messageText = "确认本机更新内核与驱动（boot_a）？"
        alert.informativeText = "目标版本：\(rel.tag)\n将从当前在线 boot_a 读取并保留本机序列号 / MLB / ECID / Wi-Fi MAC 与 System UUID，下载预编译包与 Apple 启动检验组件后重组并写入 LUN 4 boot_a（完成后需重启平板生效）。"
        alert.alertStyle = .informational
        alert.addButton(withTitle: "开始本机更新")
        alert.addButton(withTitle: "取消")
        guard alert.runModal() == .alertFirstButtonReturn else { return }

        isApplying = true
        statusMessage = "正在准备 Pad 更新器…"

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            let fm = FileManager.default
            let caches = fm.homeDirectoryForCurrentUser.appendingPathComponent("Library/Caches/foxshuo")
            let prebuiltDir = caches.appendingPathComponent("prebuilt/\(rel.tag)")
            let appleDir = caches.appendingPathComponent("apple-boot")
            let work = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("foxshuo_boot_upd_\(UUID().uuidString)")
            try? fm.createDirectory(at: prebuiltDir, withIntermediateDirectories: true)
            try? fm.createDirectory(at: appleDir, withIntermediateDirectories: true)
            try? fm.createDirectory(at: work, withIntermediateDirectories: true)

            let fail: (String) -> Void = { msg in
                try? fm.removeItem(at: work)
                Task { @MainActor in
                    self.isApplying = false
                    self.statusMessage = msg
                }
            }

            // 1. 准备 foxshuo-pad-updater（优先 Release 下载并校验 SHA-256，兜底内置 /usr/local/libexec/foxshuo-pad-update）
            var updaterDir = PadBootUpdater.findInstalledUpdaterDir()
            let updaterMeta = rel.manifest?.pad_updater
            let updaterAssetName = updaterMeta?.asset ?? "foxshuo-pad-updater.tar.gz"
            if let updAsset = rel.assets.first(where: { $0.name == updaterAssetName }) {
                let tagDir = caches.appendingPathComponent("pad-updater/\(rel.tag)")
                let cachedBin = tagDir.appendingPathComponent("foxshuo-pad-updater/foxshuo-pad-update")
                if !fm.isExecutableFile(atPath: cachedBin.path) {
                    Task { @MainActor in self.statusMessage = "正在下载 \(updaterAssetName)…" }
                    let tgz = work.appendingPathComponent(updaterAssetName)
                    if PadBootUpdater.downloadSync(url: updAsset.downloadURL, to: tgz) {
                        let shaOk: Bool = {
                            guard let want = updaterMeta?.sha256?.lowercased(), !want.isEmpty else { return true }
                            return PadLocalInstaller.sha256Hex(of: tgz)?.lowercased() == want
                        }()
                        if shaOk {
                            try? fm.removeItem(at: tagDir)
                            if PadLocalInstaller.extractArchive(tgz, to: tagDir) {
                                if let found = PadLocalInstaller.locateItem(named: "foxshuo-pad-update", inside: tagDir) {
                                    try? fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: found.path)
                                    updaterDir = found.deletingLastPathComponent()
                                }
                            }
                        } else {
                            fail("foxshuo-pad-updater SHA-256 校验失败，已中止")
                            return
                        }
                    }
                } else {
                    updaterDir = cachedBin.deletingLastPathComponent()
                }
            }
            guard let updaterRoot = updaterDir,
                  fm.isExecutableFile(atPath: updaterRoot.appendingPathComponent("foxshuo-pad-update").path) else {
                fail("未找到可用的 foxshuo-pad-update 工具包")
                return
            }

            // 2. 下载并校验 PREBUILT-SHA256SUMS、manifest 与 4 个 prebuilt tar.zst
            guard let sumsAsset = rel.assets.first(where: { $0.name == "PREBUILT-SHA256SUMS" }) else {
                fail("Release 缺少 PREBUILT-SHA256SUMS")
                return
            }
            let sumsPath = prebuiltDir.appendingPathComponent("PREBUILT-SHA256SUMS")
            Task { @MainActor in self.statusMessage = "正在校验并下载预编译包 (1/6)…" }
            guard PadBootUpdater.downloadSync(url: sumsAsset.downloadURL, to: sumsPath),
                  let sumsText = try? String(contentsOf: sumsPath, encoding: .utf8) else {
                fail("下载 PREBUILT-SHA256SUMS 失败")
                return
            }
            let sumsMap = PadBootUpdater.parseSha256Sums(sumsText)
            let prebuiltNames = [
                "prebuilt-manifest.json",
                "zhiyu-prebuilt-boot.tar.zst",
                "zhiyu-prebuilt-kernel.tar.zst",
                "zhiyu-prebuilt-kexts.tar.zst",
                "zhiyu-prebuilt-userland.tar.zst",
            ]
            for (idx, fname) in prebuiltNames.enumerated() {
                guard let asset = rel.assets.first(where: { $0.name == fname }),
                      let expectedSha = sumsMap[fname] else {
                    fail("Release 或校验文件缺少 \(fname)")
                    return
                }
                let local = prebuiltDir.appendingPathComponent(fname)
                let alreadyValid = fm.fileExists(atPath: local.path)
                    && PadLocalInstaller.sha256Hex(of: local)?.lowercased() == expectedSha
                if !alreadyValid {
                    Task { @MainActor in self.statusMessage = "正在下载 \(fname) (\(idx + 2)/6)…" }
                    guard PadBootUpdater.downloadSync(url: asset.downloadURL, to: local) else {
                        fail("下载 \(fname) 失败")
                        return
                    }
                    guard PadLocalInstaller.sha256Hex(of: local)?.lowercased() == expectedSha else {
                        try? fm.removeItem(at: local)
                        fail("\(fname) SHA-256 校验失败，已中止")
                        return
                    }
                }
            }

            // 3. 检查 / 下载 4 个轻量 Apple 启动组件 (~32 MiB)
            let inspectPy = "import json, sys; from foxshuo.apple_fetch import inspect_apple_boot_dir; print(json.dumps(inspect_apple_boot_dir(sys.argv[1])))"
            let (inspRc, inspOut) = PadBootUpdater.runPythonScript(python3, script: inspectPy, pythonPath: updaterRoot, args: [appleDir.path])
            var appleReady = false
            if inspRc == 0, let d = inspOut.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
               let ready = obj["ready"] as? Bool {
                appleReady = ready
            }
            if !appleReady {
                Task { @MainActor in self.statusMessage = "正在获取 Apple 启动校验组件 (~32 MB)…" }
                let fetchPy = "import sys; from foxshuo.apple_fetch import fetch_apple_boot_inputs; fetch_apple_boot_inputs(sys.argv[1], jobs=4)"
                let (fetchRc, fetchOut) = PadBootUpdater.runPythonScript(python3, script: fetchPy, pythonPath: updaterRoot, args: [appleDir.path])
                if fetchRc != 0 {
                    let tail = fetchOut.split(separator: "\n").last.map(String.init) ?? fetchOut
                    fail("获取 Apple 启动组件失败：\(tail)")
                    return
                }
            }

            // 4. 单次提权执行：备份当前 boot_a -> 离线重组新 boot_a -> 护栏校验与 FUA 写入
            let backupImg = work.appendingPathComponent("boot_a-backup.img")
            let newImg = work.appendingPathComponent("boot_a-new.img")
            let asmJson = work.appendingPathComponent("assemble.json")
            let asmWork = work.appendingPathComponent("asm")
            let statusFile = work.appendingPathComponent("status.txt")
            let errFile = work.appendingPathComponent("error.txt")
            let runner = work.appendingPathComponent("run_boot_a_update.sh")
            let updaterBin = updaterRoot.appendingPathComponent("foxshuo-pad-update")

            let scriptBody = """
            #!/bin/bash
            set -uo pipefail
            STATUS_FILE='\(statusFile.path)'
            ERR_FILE='\(errFile.path)'
            echo '步骤 1/3：正在备份当前在线 boot_a…' > "$STATUS_FILE"
            if ! '\(bootFlashBin)' --backup '\(backupImg.path)' 2> "$ERR_FILE"; then
              echo 'FAILED:备份当前 boot_a 失败' > "$STATUS_FILE"
              exit 1
            fi
            echo '步骤 2/3：正在本地重编 KernelCollection / TrustCache / ADT…' > "$STATUS_FILE"
            export FOXSHUO_PYTHON='\(python3)'
            if ! '\(updaterBin.path)' assemble --prebuilt-dir '\(prebuiltDir.path)' --apple-dir '\(appleDir.path)' --current-boot '\(backupImg.path)' --out '\(newImg.path)' --work-dir '\(asmWork.path)' --json > '\(asmJson.path)' 2> "$ERR_FILE"; then
              echo 'FAILED:重编 boot_a 失败' > "$STATUS_FILE"
              exit 1
            fi
            echo '步骤 3/3：正在校验 AVB 签名并安全写入 LUN 4 boot_a…' > "$STATUS_FILE"
            if '\(bootFlashBin)' --flash '\(newImg.path)' 2> "$ERR_FILE"; then
              echo 'DONE' > "$STATUS_FILE"
              exit 0
            fi
            if grep -q 'allow-stage0-update' "$ERR_FILE" 2>/dev/null; then
              echo 'NEED_STAGE0_CONFIRM' > "$STATUS_FILE"
              exit 2
            fi
            echo 'FAILED:写入 boot_a 失败' > "$STATUS_FILE"
            exit 1
            """
            do {
                try scriptBody.write(to: runner, atomically: true, encoding: .utf8)
                try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: runner.path)
            } catch {
                fail("创建本地更新脚本失败：\(error.localizedDescription)")
                return
            }

            Task { @MainActor in self.statusMessage = "请在弹窗授权后开始重编与写入 boot_a…" }

            let pollStopFile = work.appendingPathComponent("poll.stop")
            DispatchQueue.global(qos: .utility).async {
                var lastSeen = ""
                while !FileManager.default.fileExists(atPath: pollStopFile.path) {
                    if let cur = try? String(contentsOf: statusFile, encoding: .utf8)
                        .trimmingCharacters(in: .whitespacesAndNewlines),
                       !cur.isEmpty, cur != lastSeen, !cur.hasPrefix("DONE"), !cur.hasPrefix("FAILED"), cur != "NEED_STAGE0_CONFIRM" {
                        lastSeen = cur
                        Task { @MainActor in self.statusMessage = cur }
                    }
                    Thread.sleep(forTimeInterval: 0.4)
                }
            }

            let (ok, osaOut) = PadBootUpdater.runAppleScriptPrivilegedShell("/bin/bash '\(runner.path)'")
            fm.createFile(atPath: pollStopFile.path, contents: Data())

            let finalState = (try? String(contentsOf: statusFile, encoding: .utf8)
                .trimmingCharacters(in: .whitespacesAndNewlines)) ?? ""

            if !ok && finalState == "NEED_STAGE0_CONFIRM" {
                var confirmedStage0 = false
                let sem = DispatchSemaphore(value: 0)
                Task { @MainActor in
                    let sAlert = NSAlert()
                    sAlert.messageText = "检测到启动菜单（stage0）也有版本更新"
                    sAlert.informativeText = "新版本包含了更新后的启动菜单（已保留本机硬件标识，且已通过 ZHIYU-BENTO-V1 与 AVB 校验）。是否允许一并更新 stage0 区域？"
                    sAlert.alertStyle = .warning
                    sAlert.addButton(withTitle: "允许并写入")
                    sAlert.addButton(withTitle: "取消")
                    confirmedStage0 = (sAlert.runModal() == .alertFirstButtonReturn)
                    sem.signal()
                }
                sem.wait()
                if !confirmedStage0 {
                    fail("已取消写入（未改动在线 boot_a）")
                    return
                }
                Task { @MainActor in self.statusMessage = "正在授权写入含 stage0 更新的新 boot_a…" }
                let (sOk, sOut) = PadBootUpdater.runAppleScriptPrivilegedShell("'\(bootFlashBin)' --flash '\(newImg.path)' --allow-stage0-update")
                if !sOk {
                    fail("写入失败：\(sOut)")
                    return
                }
            } else if !ok {
                let errTxt = (try? String(contentsOf: errFile, encoding: .utf8)
                    .trimmingCharacters(in: .whitespacesAndNewlines)) ?? ""
                let reason = errTxt.isEmpty ? osaOut : errTxt
                fail(reason.isEmpty ? "boot_a 更新已取消或执行失败" : "boot_a 更新失败：\(reason)")
                return
            }

            try? fm.removeItem(at: work)
            Task { @MainActor in
                self.isApplying = false
                self.statusMessage = "boot_a 已完成重编并校验写入，请重启平板生效！"
                let doneAlert = NSAlert()
                doneAlert.messageText = "boot_a 本机更新成功"
                doneAlert.informativeText = "新内核、Kext 与 TrustCache 已写入 LUN 4 boot_a 并完成 AVB + 整盘回读 SHA-256 校验。\n需要重启平板后正式生效。"
                doneAlert.alertStyle = .informational
                doneAlert.addButton(withTitle: "立即重启")
                doneAlert.addButton(withTitle: "稍后手动重启")
                if doneAlert.runModal() == .alertFirstButtonReturn {
                    let rb = Process()
                    rb.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
                    rb.arguments = ["-e", "tell application \"Finder\" to restart"]
                    try? rb.run()
                }
            }
        }
    }

    func importLocalPackage() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.message = "选择本地驱动/应用更新包（.zip / .tar.zst / .tar.gz / .conf / .json）"
        panel.allowedContentTypes = [.zip, .gzip, .json, .plainText, UTType(filenameExtension: "zst") ?? .data]
        guard panel.runModal() == .OK, let url = panel.url else { return }

        let ext = url.pathExtension.lowercased()
        if ext == "conf" {
            if let txt = try? String(contentsOf: url, encoding: .utf8) {
                try? FileManager.default.createDirectory(at: PadConfigManager.dspConfURL.deletingLastPathComponent(), withIntermediateDirectories: true)
                try? txt.write(to: PadConfigManager.dspConfURL, atomically: true, encoding: .utf8)
                PadConfigManager.reloadDspAgent()
                statusMessage = "已导入并应用 DSP 配置：\(url.lastPathComponent)"
            }
            return
        }
        if ext == "json" {
            if let data = try? Data(contentsOf: url),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let dsp = obj["dspConf"] as? String {
                try? FileManager.default.createDirectory(at: PadConfigManager.dspConfURL.deletingLastPathComponent(), withIntermediateDirectories: true)
                try? dsp.write(to: PadConfigManager.dspConfURL, atomically: true, encoding: .utf8)
                PadConfigManager.reloadDspAgent()
                statusMessage = "已导入恢复配置文件：\(url.lastPathComponent)"
                return
            }
        }

        isApplying = true
        statusMessage = "正在解压并安装 \(url.lastPathComponent)…"
        DispatchQueue.global(qos: .userInitiated).async {
            let ok = self.installFromLocalArchive(url, preferredId: nil, tag: nil)
            Task { @MainActor in
                self.isApplying = false
                self.statusMessage = ok ? "本地包已安装生效" : "未在本地包内找到可更新组件（或缺少 zstd）"
                self.rebuildLocalComponents()
            }
        }
    }

    nonisolated private func installFromLocalArchive(_ archiveURL: URL, preferredId: String?, tag: String?) -> Bool {
        let fm = FileManager.default
        let stage = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("foxshuo_stage_\(UUID().uuidString)")
        defer { try? fm.removeItem(at: stage) }

        guard PadLocalInstaller.extractArchive(archiveURL, to: stage) else { return false }
        var installedAny = false

        if (preferredId == nil || preferredId == "dsp"),
           let dspBin = PadLocalInstaller.locateItem(named: "zhiyu-dsp", inside: stage) {
            let dspPlist = PadLocalInstaller.locateItem(named: "org.foxshuo.zhiyu-dsp.plist", inside: stage)
            var cmds = [
                "/bin/mkdir -p /usr/local/bin /Library/LaunchAgents '\(PadLocalInstaller.overrideMarkerDir)'",
                "/bin/cp -f '\(dspBin.path)' /usr/local/bin/zhiyu-dsp",
                "/bin/chmod 755 /usr/local/bin/zhiyu-dsp",
                "/usr/bin/xattr -dr com.apple.quarantine /usr/local/bin/zhiyu-dsp 2>/dev/null || true",
                "/usr/bin/touch '\(PadLocalInstaller.overrideMarkerDir)/zhiyu-dsp'",
            ]
            if let dspPlist {
                cmds.append("/bin/cp -f '\(dspPlist.path)' /Library/LaunchAgents/org.foxshuo.zhiyu-dsp.plist")
                cmds.append("/bin/chmod 644 /Library/LaunchAgents/org.foxshuo.zhiyu-dsp.plist")
            }
            let script = NSAppleScript(source: "do shell script \"\(cmds.joined(separator: " && "))\" with administrator privileges")
            var err: NSDictionary?
            _ = script?.executeAndReturnError(&err)
            if err == nil {
                installedAny = true
                Task { @MainActor in PadConfigManager.reloadDspAgent() }
            }
        }

        if (preferredId == nil || preferredId == "apps"),
           let camApp = PadLocalInstaller.locateItem(named: "foxshuoCamera.app", inside: stage) {
            if PadLocalInstaller.installAppBundle(from: camApp, to: "/Applications/foxshuoCamera.app", markerName: "foxshuoCamera.app", relaunchSelf: false) {
                installedAny = true
            }
        }

        if (preferredId == nil || preferredId == "apps"),
           let kbdApp = PadLocalInstaller.locateItem(named: "ErhaiTouchKeyboard.app", inside: stage) {
            if PadLocalInstaller.installAppBundle(from: kbdApp, to: "/Library/Input Methods/ErhaiTouchKeyboard.app", markerName: "ErhaiTouchKeyboard.app", relaunchSelf: false) {
                installedAny = true
            }
            var extraCmds: [String] = []
            if let oskBin = PadLocalInstaller.locateItem(named: "erhai-osk", inside: stage) {
                extraCmds += [
                    "/bin/mkdir -p /usr/local/libexec '\(PadLocalInstaller.overrideMarkerDir)'",
                    "/bin/cp -f '\(oskBin.path)' /usr/local/libexec/erhai-osk",
                    "/bin/chmod 755 /usr/local/libexec/erhai-osk",
                    "/usr/bin/xattr -dr com.apple.quarantine /usr/local/libexec/erhai-osk 2>/dev/null || true",
                    "/usr/bin/touch '\(PadLocalInstaller.overrideMarkerDir)/erhai-osk'",
                ]
            }
            for plistName in ["org.erhai.touchkeyboard.plist", "org.erhai.osk.plist"] {
                if let p = PadLocalInstaller.locateItem(named: plistName, inside: stage) {
                    extraCmds.append("/bin/mkdir -p /Library/LaunchAgents && /bin/cp -f '\(p.path)' '/Library/LaunchAgents/\(plistName)' && /bin/chmod 644 '/Library/LaunchAgents/\(plistName)'")
                }
            }
            if !extraCmds.isEmpty {
                let script = NSAppleScript(source: "do shell script \"\(extraCmds.joined(separator: " && "))\" with administrator privileges")
                var err: NSDictionary?
                _ = script?.executeAndReturnError(&err)
            }
        }

        if (preferredId == nil || preferredId == "defaults") {
            if let settingsFile = PadLocalInstaller.locateItem(named: "system-settings", inside: stage) {
                let cmd = "/bin/mkdir -p '\(PadLocalInstaller.overrideMarkerDir)' && /bin/cp -f '\(settingsFile.path)' '\(PadLocalInstaller.overrideMarkerDir)/system-settings' && /bin/chmod 644 '\(PadLocalInstaller.overrideMarkerDir)/system-settings'"
                let script = NSAppleScript(source: "do shell script \"\(cmd)\" with administrator privileges")
                var err: NSDictionary?
                _ = script?.executeAndReturnError(&err)
                if err == nil { installedAny = true }
            }
            if let dspConf = PadLocalInstaller.locateItem(named: "zhiyu-dsp.conf", inside: stage),
               let txt = try? String(contentsOf: dspConf, encoding: .utf8) {
                let dst = PadConfigManager.dspConfURL
                try? fm.createDirectory(at: dst.deletingLastPathComponent(), withIntermediateDirectories: true)
                try? txt.write(to: dst, atomically: true, encoding: .utf8)
                Task { @MainActor in PadConfigManager.reloadDspAgent() }
                installedAny = true
            }
        }

        if (preferredId == nil || preferredId == "control"),
           let ctrlApp = PadLocalInstaller.locateItem(named: "foxshuoControl.app", inside: stage) {
            if let tag {
                UserDefaults.standard.set(tag, forKey: "FoxshuoKnownPadReleaseTag")
            }
            if PadLocalInstaller.installAppBundle(from: ctrlApp, to: Bundle.main.bundlePath, markerName: "foxshuoControl.app", relaunchSelf: true) {
                installedAny = true
            }
        }

        return installedAny
    }
}

// MARK: - 9. 纯剪影可爱猫咪大头菜单栏图标绘制 (Template NSImage)

enum CatSilhouetteIcon {
    static func menuBarImage() -> NSImage {
        let size = NSSize(width: 18, height: 18)
        let image = NSImage(size: size, flipped: false) { _ in
            let path = NSBezierPath()
            // 纯实心圆润猫咪大头剪影（无外框、无镂空，极简柔和曲线）
            path.move(to: NSPoint(x: 9.0, y: 2.2))
            path.curve(to: NSPoint(x: 16.5, y: 7.8),
                       controlPoint1: NSPoint(x: 13.7, y: 2.2),
                       controlPoint2: NSPoint(x: 16.5, y: 4.5))
            path.curve(to: NSPoint(x: 15.8, y: 15.0),
                       controlPoint1: NSPoint(x: 16.5, y: 10.1),
                       controlPoint2: NSPoint(x: 16.4, y: 13.1))
            path.curve(to: NSPoint(x: 14.2, y: 15.6),
                       controlPoint1: NSPoint(x: 15.5, y: 15.7),
                       controlPoint2: NSPoint(x: 14.9, y: 15.9))
            path.curve(to: NSPoint(x: 11.7, y: 13.1),
                       controlPoint1: NSPoint(x: 13.3, y: 15.2),
                       controlPoint2: NSPoint(x: 12.4, y: 14.0))
            path.curve(to: NSPoint(x: 6.3, y: 13.1),
                       controlPoint1: NSPoint(x: 10.1, y: 13.6),
                       controlPoint2: NSPoint(x: 7.9, y: 13.6))
            path.curve(to: NSPoint(x: 3.8, y: 15.6),
                       controlPoint1: NSPoint(x: 5.6, y: 14.0),
                       controlPoint2: NSPoint(x: 4.7, y: 15.2))
            path.curve(to: NSPoint(x: 2.2, y: 15.0),
                       controlPoint1: NSPoint(x: 3.1, y: 15.9),
                       controlPoint2: NSPoint(x: 2.5, y: 15.7))
            path.curve(to: NSPoint(x: 1.5, y: 7.8),
                       controlPoint1: NSPoint(x: 1.6, y: 13.1),
                       controlPoint2: NSPoint(x: 1.5, y: 10.1))
            path.curve(to: NSPoint(x: 9.0, y: 2.2),
                       controlPoint1: NSPoint(x: 1.5, y: 4.5),
                       controlPoint2: NSPoint(x: 4.3, y: 2.2))
            path.close()

            NSColor.labelColor.setFill()
            path.fill()
            return true
        }
        image.isTemplate = true
        return image
    }
}

// MARK: - 10. 控制中心数据模型

enum NavTab: String, CaseIterable, Identifiable {
    case overview = "控制总览"
    case updates = "本地更新"
    case config = "参数配置"
    case device = "设备信息"

    var id: String { rawValue }

    var shortLabel: String {
        switch self {
        case .overview: return "总览"
        case .updates: return "更新"
        case .config: return "配置"
        case .device: return "设备"
        }
    }

    var symbol: String {
        switch self {
        case .overview: return "square.grid.2x2"
        case .updates: return "arrow.down.circle"
        case .config: return "slider.horizontal.3"
        case .device: return "ipad.landscape"
        }
    }
}

@MainActor
final class ControlCenterModel: ObservableObject {
    @Published var selectedTab: NavTab = .overview
    @Published var curHz: Int = 120
    @Published var rates: [Int] = []
    @Published var pwr: PowerTelemetry = PowerTelemetry()
    @Published var curCharge: ChargeMode = .stock
    @Published var torch: TorchState = TorchState()
    @Published var hasRotate: Bool = false
    @Published var rotLocked: Bool = false
    @Published var kbdAuto: Bool = false
    @Published var delaySec: Int? = nil
    @Published var wifiPs: Int? = nil
    @Published var airplayOn: Bool = false
    @Published var sdhcSummary: String? = nil
    @Published var touchSummary: String = "DMA 9.6MHz"
    @Published var sensorSummary: String = "正常"
    @Published var launchAtLogin: Bool = false
    @Published var showMenuBarMetrics: Bool {
        didSet {
            UserDefaults.standard.set(showMenuBarMetrics, forKey: "FoxshuoShowMenuBarMetrics")
            appDelegate?.updateStatusButton()
        }
    }

    @Published var dspConfig: DspConfigState = PadConfigManager.loadDspConfig()
    @Published var activeDspPreset: DspPreset = .dolby
    @Published var compatStatus: SystemCompatStatus = SystemCompatStatus()
    @Published var configToast: String = ""

    let updater = UpdateManager()
    weak var appDelegate: ZhiyuControlApp?

    init() {
        let ud = UserDefaults.standard
        self.showMenuBarMetrics = ud.object(forKey: "FoxshuoShowMenuBarMetrics") == nil ? true : ud.bool(forKey: "FoxshuoShowMenuBarMetrics")
    }

    func refresh() {
        let dispId = DisplayController.targetDisplayID()
        curHz = DisplayController.currentHz(for: dispId)
        rates = DisplayController.availableRates(for: dispId)
        pwr = PowerDriver.readTelemetry()
        curCharge = ChargeMode(rawValue: pwr.modeCode) ?? .stock
        torch = TorchDriver.readState()
        hasRotate = (RotateController.findPid() != nil)
        rotLocked = RotateController.isLocked
        kbdAuto = KeyboardController.isAutoShowEnabled
        delaySec = PowerKeyDelayController.readSeconds()
        wifiPs = WifiController.readPowerSave()
        airplayOn = AirPlayReceiverController.isEnabled()
        sdhcSummary = SdhcReader.readSummary()
        touchSummary = HardwareProbe.touchStatus()
        sensorSummary = HardwareProbe.sensorStatus(hasRotate: hasRotate)
        launchAtLogin = appDelegate?.isLaunchAtLoginEnabled ?? false
        compatStatus = PadConfigManager.readSystemCompat()
        updater.rebuildLocalComponents()
    }

    func exportDiagnosticReport() {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = "TB378FC-诊断报告.txt"
        panel.allowedContentTypes = [.plainText]
        guard panel.runModal() == .OK, let url = panel.url else { return }
        let lines = [
            "foxshuoControl 诊断报告 (\(Date()))",
            "App 版本: v\(updater.currentAppVersion)",
            "引导基线: \(HardwareProbe.currentBootBaseline())",
            "刷新率: \(curHz) Hz (可选: \(rates.map { "\($0)" }.joined(separator: "/")))",
            "电量遥测: \(pwr.socPct)% | \(pwr.netMa) mA | \(String(format: "%.2f", pwr.voltV)) V | 模式: \(curCharge.title)",
            "触控驱动: \(touchSummary)",
            "传感器/旋屏: \(sensorSummary) | 锁定: \(rotLocked)",
            "TF 卡槽: \(sdhcSummary ?? "未检测")",
            "Wi-Fi PS: \(wifiPs.map { "\($0)" } ?? "不可用") | AirPlay: \(airplayOn)",
            "系统兼容: s2idle=\(compatStatus.s2idleCalibrated), btMTU=\(compatStatus.btMtuEnabled), airplayCompat=\(compatStatus.airplayCompatEnabled)",
        ].joined(separator: "\n") + "\n"
        try? lines.write(to: url, atomically: true, encoding: .utf8)
        configToast = "已导出诊断报告"
    }

    func exportAllConfigs() {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = "foxshuoControl-配置备份.json"
        panel.allowedContentTypes = [.json]
        guard panel.runModal() == .OK, let url = panel.url else { return }
        let dspRaw = (try? String(contentsOf: PadConfigManager.dspConfURL, encoding: .utf8)) ?? DspConfigState.defaultConfText
        let payload: [String: Any] = [
            "schema": 1,
            "exportedAt": ISO8601DateFormatter().string(from: Date()),
            "chargeMode": curCharge.rawValue,
            "powerKeyDelaySec": delaySec ?? 60,
            "rotLocked": rotLocked,
            "kbdAuto": kbdAuto,
            "showMenuBarMetrics": showMenuBarMetrics,
            "updateRepo": updater.repoSlug,
            "dspConf": dspRaw,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: url)
            configToast = "配置已导出备份"
        }
    }

    func importAllConfigs() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.json]
        guard panel.runModal() == .OK, let url = panel.url,
              let data = try? Data(contentsOf: url),
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        if let dsp = json["dspConf"] as? String {
            try? FileManager.default.createDirectory(at: PadConfigManager.dspConfURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? dsp.write(to: PadConfigManager.dspConfURL, atomically: true, encoding: .utf8)
            PadConfigManager.reloadDspAgent()
            dspConfig = PadConfigManager.loadDspConfig()
        }
        if let cm = json["chargeMode"] as? Int, let mode = ChargeMode(rawValue: cm) {
            appDelegate?.selectChargeModeValue(mode)
        }
        if let sec = json["powerKeyDelaySec"] as? Int {
            appDelegate?.selectPowerKeyDelayValue(sec)
        }
        if let locked = json["rotLocked"] as? Bool {
            _ = RotateController.apply(locked: locked)
        }
        if let kbd = json["kbdAuto"] as? Bool {
            _ = KeyboardController.setAutoShow(enabled: kbd)
        }
        if let metrics = json["showMenuBarMetrics"] as? Bool {
            showMenuBarMetrics = metrics
        }
        if let repo = json["updateRepo"] as? String, !repo.isEmpty {
            updater.repoSlug = repo
        }
        refresh()
        configToast = "配置已恢复并生效"
    }
}

// MARK: - 11. 高端简洁 Bento UI（560×368 紧凑窗口）

private struct MicroCard<Content: View>: View {
    let content: Content
    init(@ViewBuilder content: () -> Content) { self.content = content() }

    var body: some View {
        content
            .background(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(Color.white)
            )
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(Color.black.opacity(0.06), lineWidth: 0.7)
            )
            .shadow(color: Color.black.opacity(0.025), radius: 2, x: 0, y: 1)
    }
}

private struct MicroTile: View {
    let title: String
    let subtitle: String
    let symbol: String
    let tint: Color
    let active: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    ZStack {
                        RoundedRectangle(cornerRadius: 6, style: .continuous)
                            .fill(tint.opacity(0.12))
                            .frame(width: 20, height: 20)
                        Image(systemName: symbol)
                            .font(.system(size: 10.5, weight: .semibold))
                            .foregroundStyle(tint)
                    }
                    Spacer()
                    Circle()
                        .fill(active ? Color.accentColor : Color.gray.opacity(0.3))
                        .frame(width: 6, height: 6)
                }
                Text(title)
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(Color(nsColor: .labelColor))
                    .lineLimit(1)
                Text(subtitle)
                    .font(.system(size: 9.5, weight: active ? .medium : .regular))
                    .foregroundStyle(active ? Color.accentColor : Color.secondary)
                    .lineLimit(1)
            }
            .padding(.horizontal, 9)
            .padding(.vertical, 8)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(active ? Color.accentColor.opacity(0.08) : Color.white)
            )
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(active ? Color.accentColor.opacity(0.30) : Color.black.opacity(0.06), lineWidth: 0.8)
            )
            .contentShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        }
        .buttonStyle(.plain)
    }
}

private struct CompactSegBar<Item: Hashable>: View {
    let items: [(String, Item)]
    let selected: Item
    let tint: Color
    let onSelect: (Item) -> Void

    var body: some View {
        HStack(spacing: 2) {
            ForEach(items, id: \.1) { item in
                let isSel = (item.1 == selected)
                Button {
                    onSelect(item.1)
                } label: {
                    Text(item.0)
                        .font(.system(size: 10, weight: isSel ? .semibold : .medium))
                        .foregroundStyle(isSel ? tint : Color.secondary)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 3.5)
                        .background(
                            RoundedRectangle(cornerRadius: 6, style: .continuous)
                                .fill(isSel ? Color.white : Color.clear)
                                .shadow(color: isSel ? Color.black.opacity(0.06) : .clear, radius: 1, x: 0, y: 0.5)
                        )
                }
                .buttonStyle(.plain)
            }
        }
        .padding(2.5)
        .background(
            RoundedRectangle(cornerRadius: 7.5, style: .continuous)
                .fill(Color.black.opacity(0.05))
        )
    }
}

struct ControlCenterRootView: View {
    @ObservedObject var model: ControlCenterModel
    @ObservedObject var updater: UpdateManager
    @State private var showRepoSheet = false
    @State private var draftRepo = ""

    var body: some View {
        HStack(spacing: 0) {
            sidebar
            Divider().opacity(0.35)
            mainContent
        }
        .frame(width: 560, height: 368)
        .background(Color(red: 0.957, green: 0.961, blue: 0.969))
        .environment(\.colorScheme, .light)
        .sheet(isPresented: $showRepoSheet) {
            VStack(alignment: .leading, spacing: 10) {
                Text("自定义 GitHub 更新源")
                    .font(.system(size: 13, weight: .semibold))
                TextField("owner/repo", text: $draftRepo)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 12))
                HStack {
                    Spacer()
                    Button("取消") { showRepoSheet = false }
                    Button("保存并检查") {
                        let clean = draftRepo.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !clean.isEmpty { updater.repoSlug = clean }
                        showRepoSheet = false
                        updater.checkForUpdates(userInitiated: true)
                    }
                    .buttonStyle(.borderedProminent)
                }
            }
            .padding(14)
            .frame(width: 310)
        }
    }

    // 左侧 60px 紧凑导航栏
    private var sidebar: some View {
        VStack(spacing: 6) {
            Spacer().frame(height: 24) // 为窗口红黄绿交通灯留白

            VStack(spacing: 4) {
                ForEach(NavTab.allCases) { tab in
                    let active = (model.selectedTab == tab)
                    Button {
                        model.selectedTab = tab
                    } label: {
                        ZStack(alignment: .topTrailing) {
                            VStack(spacing: 2.5) {
                                Image(systemName: tab.symbol)
                                    .font(.system(size: 13, weight: active ? .semibold : .regular))
                                    .foregroundStyle(active ? Color.accentColor : Color.secondary)
                                Text(tab.shortLabel)
                                    .font(.system(size: 9.5, weight: active ? .semibold : .medium))
                                    .foregroundStyle(active ? Color.primary : Color.secondary)
                            }
                            .frame(width: 48, height: 40)
                            .background(
                                RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    .fill(active ? Color.white : Color.clear)
                                    .shadow(color: active ? Color.black.opacity(0.05) : .clear, radius: 1.5, x: 0, y: 1)
                            )
                            .overlay(
                                RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    .strokeBorder(active ? Color.black.opacity(0.06) : .clear, lineWidth: 0.6)
                            )

                            if tab == .updates && updater.hasUpdateBanner {
                                Circle()
                                    .fill(Color.accentColor)
                                    .frame(width: 6, height: 6)
                                    .offset(x: -6, y: 5)
                            }
                        }
                    }
                    .buttonStyle(.plain)
                }
            }

            Spacer()

            Button {
                model.appDelegate?.quitApp()
            } label: {
                VStack(spacing: 2) {
                    Image(systemName: "rectangle.portrait.and.arrow.right")
                        .font(.system(size: 11.5))
                    Text("退出")
                        .font(.system(size: 9, weight: .medium))
                }
                .foregroundStyle(Color.secondary)
                .frame(width: 44, height: 34)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .padding(.bottom, 8)
        }
        .frame(width: 60)
        .background(Color(red: 0.925, green: 0.933, blue: 0.949).opacity(0.9))
    }

    private var mainContent: some View {
        VStack(spacing: 9) {
            // 顶栏（含新版本推送胶囊）
            HStack(spacing: 6) {
                Text(model.selectedTab.rawValue)
                    .font(.system(size: 14.5, weight: .semibold))
                Text("TB378FC · \(updater.currentBaselineTag)")
                    .font(.system(size: 10, weight: .medium).monospacedDigit())
                    .foregroundStyle(Color.secondary)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(Capsule().fill(Color.black.opacity(0.055)))

                Spacer()

                if let rel = updater.latestRelease, updater.hasUpdateBanner {
                    Button {
                        model.selectedTab = .updates
                    } label: {
                        HStack(spacing: 4) {
                            Circle().fill(Color.accentColor).frame(width: 5.5, height: 5.5)
                            Text("新版本推送 \(rel.tag)")
                                .font(.system(size: 10, weight: .semibold))
                        }
                        .foregroundStyle(Color.accentColor)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3.5)
                        .background(Capsule().fill(Color.accentColor.opacity(0.11)))
                        .overlay(Capsule().strokeBorder(Color.accentColor.opacity(0.25), lineWidth: 0.6))
                    }
                    .buttonStyle(.plain)
                } else {
                    Button {
                        model.selectedTab = .updates
                    } label: {
                        Text("v\(updater.currentAppVersion)")
                            .font(.system(size: 10, weight: .medium).monospacedDigit())
                            .foregroundStyle(Color.secondary)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 3)
                            .background(Capsule().fill(Color.black.opacity(0.045)))
                    }
                    .buttonStyle(.plain)
                }

                Button {
                    model.refresh()
                    updater.checkForUpdates(userInitiated: false)
                } label: {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(Color.secondary)
                        .frame(width: 24, height: 24)
                        .background(Circle().fill(Color.white))
                        .overlay(Circle().strokeBorder(Color.black.opacity(0.07), lineWidth: 0.7))
                }
                .buttonStyle(.plain)
                .help("刷新状态与检查更新")
            }

            switch model.selectedTab {
            case .overview: overviewTab
            case .updates: updatesTab
            case .config: configTab
            case .device: deviceTab
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 11)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
    }

    // MARK: 1. 控制总览
    private var overviewTab: some View {
        VStack(spacing: 7) {
            // 顶部状态条 + 刷新率
            HStack(spacing: 8) {
                HStack(spacing: 9) {
                    ZStack {
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .fill(Color.accentColor)
                            .frame(width: 28, height: 28)
                        Image(systemName: "ipad.landscape")
                            .font(.system(size: 13, weight: .semibold))
                            .foregroundStyle(Color.white)
                    }
                    VStack(alignment: .leading, spacing: 1.5) {
                        HStack(spacing: 5) {
                            Text("小新 GT 13")
                                .font(.system(size: 12.5, weight: .semibold))
                            Text(HardwareProbe.currentBootBaseline())
                                .font(.system(size: 9.5, weight: .medium))
                                .foregroundStyle(Color(red: 0.02, green: 0.55, blue: 0.34))
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1)
                                .background(RoundedRectangle(cornerRadius: 4).fill(Color.green.opacity(0.12)))
                        }
                        if model.pwr.available {
                            HStack(spacing: 4) {
                                Text("\(model.pwr.socPct)%")
                                    .fontWeight(.semibold)
                                    .foregroundStyle(Color.primary)
                                Text("·")
                                Text("\(model.pwr.netMa >= 0 ? "+" : "")\(model.pwr.netMa) mA")
                                    .foregroundStyle(model.pwr.netMa >= 0 ? Color.green : Color.secondary)
                                Text("·")
                                Text(String(format: "%.2fV", model.pwr.voltV))
                            }
                            .font(.system(size: 10.5).monospacedDigit())
                            .foregroundStyle(Color.secondary)
                        } else {
                            Text("电源遥测离线")
                                .font(.system(size: 10.5))
                                .foregroundStyle(Color.secondary)
                        }
                    }
                }
                Spacer(minLength: 4)
                if !model.rates.isEmpty {
                    CompactSegBar(
                        items: model.rates.map { ("\($0)", $0) },
                        selected: model.curHz,
                        tint: .accentColor
                    ) { hz in model.appDelegate?.selectRateValue(hz) }
                    .frame(width: min(176, CGFloat(model.rates.count * 44)))
                }
            }
            .padding(.horizontal, 11)
            .padding(.vertical, 8)
            .background(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(
                        LinearGradient(
                            colors: [Color.white, Color(red: 0.94, green: 0.965, blue: 1.0)],
                            startPoint: .leading,
                            endPoint: .trailing
                        )
                    )
            )
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(Color.accentColor.opacity(0.12), lineWidth: 0.7)
            )

            // 4 列紧凑开关微卡片
            LazyVGrid(columns: Array(repeating: GridItem(.flexible(), spacing: 6), count: 4), spacing: 6) {
                MicroTile(
                    title: "旋屏锁定",
                    subtitle: model.rotLocked ? "已锁定" : "自动旋转",
                    symbol: model.rotLocked ? "lock.rotation" : "rectangle.portrait.rotate",
                    tint: .indigo,
                    active: model.rotLocked
                ) { model.appDelegate?.toggleRotationLock() }

                MicroTile(
                    title: "手电筒",
                    subtitle: model.torch.lit ? "已开启" : "已关闭",
                    symbol: model.torch.lit ? "flashlight.on.fill" : "flashlight.off.fill",
                    tint: .orange,
                    active: model.torch.lit
                ) { model.appDelegate?.toggleTorch() }

                MicroTile(
                    title: "桌面键盘",
                    subtitle: model.kbdAuto ? "自动弹出" : "仅锁屏",
                    symbol: model.kbdAuto ? "keyboard.fill" : "keyboard",
                    tint: .blue,
                    active: model.kbdAuto
                ) { model.appDelegate?.toggleKeyboardAutoShow() }

                let wifiLow = (model.wifiPs == 0)
                MicroTile(
                    title: "Wi-Fi 模式",
                    subtitle: model.wifiPs == nil ? "未就绪" : (wifiLow ? "低延迟" : "省电模式"),
                    symbol: "wifi",
                    tint: .teal,
                    active: wifiLow
                ) { model.appDelegate?.toggleWifiLowLatency() }
            }

            // 2 列紧凑分段控制
            HStack(spacing: 6) {
                MicroCard {
                    VStack(spacing: 6) {
                        HStack {
                            Text("充电保护")
                                .font(.system(size: 11, weight: .semibold))
                                .foregroundStyle(Color.secondary)
                            Spacer()
                            Text(model.curCharge.title)
                                .font(.system(size: 10, weight: .semibold))
                                .foregroundStyle(model.curCharge == .stock ? Color.secondary : Color.green)
                        }
                        CompactSegBar(
                            items: [
                                ("满速", ChargeMode.stock),
                                ("80%", ChargeMode.limit80),
                                ("60%", ChargeMode.window4060),
                                ("旁路", ChargeMode.bypass),
                            ],
                            selected: model.curCharge,
                            tint: .green
                        ) { mode in model.appDelegate?.selectChargeModeValue(mode) }
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 8)
                }

                MicroCard {
                    VStack(spacing: 6) {
                        HStack {
                            Text("双击亮屏待机")
                                .font(.system(size: 11, weight: .semibold))
                                .foregroundStyle(Color.secondary)
                            Spacer()
                            Text(model.delaySec.map { PowerKeyDelayController.shortLabel(for: $0) } ?? "不可用")
                                .font(.system(size: 10, weight: .semibold))
                                .foregroundStyle(Color.accentColor)
                        }
                        CompactSegBar(
                            items: [("关", 0), ("30s", 30), ("1m", 60), ("5m", 300)],
                            selected: model.delaySec ?? 0,
                            tint: .accentColor
                        ) { val in model.appDelegate?.selectPowerKeyDelayValue(val) }
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 8)
                }
            }

            // 底排 2 格：AirPlay + DSP 快捷入口
            HStack(spacing: 6) {
                MicroCard {
                    HStack {
                        Text("AirPlay 副屏接收")
                            .font(.system(size: 11, weight: .medium))
                        Spacer()
                        Toggle("", isOn: Binding(
                            get: { model.airplayOn },
                            set: { _ in model.appDelegate?.toggleAirPlayReceiver() }
                        ))
                        .toggleStyle(.switch)
                        .controlSize(.mini)
                        .labelsHidden()
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 7)
                }

                MicroCard {
                    Button {
                        model.selectedTab = .config
                    } label: {
                        HStack {
                            Text("zhiyu-dsp 音效")
                                .font(.system(size: 11, weight: .medium))
                                .foregroundStyle(Color.primary)
                            Spacer()
                            Text(model.dspConfig.bypass ? "直通旁路 ›" : "v4.1 \(model.activeDspPreset.rawValue) ›")
                                .font(.system(size: 10.5))
                                .foregroundStyle(Color.secondary)
                        }
                        .padding(.horizontal, 10)
                        .padding(.vertical, 8)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }

    // MARK: 2. 本地更新（含版本推送通知与更新选项）
    private var updatesTab: some View {
        VStack(spacing: 7) {
            // 顶部推送提示卡
            HStack(spacing: 8) {
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 5) {
                        if let rel = updater.latestRelease, updater.hasUpdateBanner {
                            Text("新推送")
                                .font(.system(size: 9, weight: .semibold))
                                .foregroundStyle(Color.white)
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1.5)
                                .background(RoundedRectangle(cornerRadius: 4).fill(Color.accentColor))
                            Text("foxshuo \(rel.tag)")
                                .font(.system(size: 11.5, weight: .semibold))
                            Text(rel.summary)
                                .font(.system(size: 10))
                                .foregroundStyle(Color.secondary)
                                .lineLimit(1)
                        } else {
                            Text("版本推送中心")
                                .font(.system(size: 11.5, weight: .semibold))
                            Text(updater.lastCheckedText)
                                .font(.system(size: 10))
                                .foregroundStyle(Color.secondary)
                        }
                    }
                    if !updater.statusMessage.isEmpty {
                        Text(updater.statusMessage)
                            .font(.system(size: 9.5))
                            .foregroundStyle(Color.accentColor)
                            .lineLimit(1)
                    }
                }
                Spacer(minLength: 4)
                Button("导入本地包") {
                    updater.importLocalPackage()
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .font(.system(size: 10))

                Button(updater.isChecking ? "检查中…" : "检查 / 更新") {
                    updater.checkForUpdates(userInitiated: true)
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.small)
                .font(.system(size: 10, weight: .semibold))
                .disabled(updater.isChecking || updater.isApplying)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 8)
            .background(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(
                        LinearGradient(
                            colors: [Color.accentColor.opacity(0.08), Color.white],
                            startPoint: .leading,
                            endPoint: .trailing
                        )
                    )
            )
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(Color.accentColor.opacity(0.20), lineWidth: 0.7)
            )

            // 2x2 Pad 本地热更新组件卡
            let userComps = updater.components.filter { $0.id != "boot" }
            LazyVGrid(columns: [GridItem(.flexible(), spacing: 6), GridItem(.flexible(), spacing: 6)], spacing: 6) {
                ForEach(userComps) { comp in
                    MicroCard {
                        HStack {
                            VStack(alignment: .leading, spacing: 1.5) {
                                Text(comp.title)
                                    .font(.system(size: 11, weight: .semibold))
                                    .lineLimit(1)
                                HStack(spacing: 3) {
                                    Text(comp.localVersion)
                                        .foregroundStyle(Color.secondary)
                                    if let r = comp.remoteVersion, comp.hasUpdate {
                                        Text("→ \(r)")
                                            .fontWeight(.semibold)
                                            .foregroundStyle(Color.accentColor)
                                    }
                                }
                                .font(.system(size: 9.5).monospacedDigit())
                            }
                            Spacer(minLength: 4)
                            if comp.hasUpdate && comp.downloadURL != nil {
                                Button("更新") {
                                    updater.applyComponentUpdate(comp)
                                }
                                .buttonStyle(.borderedProminent)
                                .controlSize(.mini)
                                .font(.system(size: 10, weight: .semibold))
                                .disabled(updater.isApplying)
                            } else {
                                Text(comp.hasUpdate ? "有新版" : "最新")
                                    .font(.system(size: 9.5, weight: .medium))
                                    .foregroundStyle(comp.hasUpdate ? Color.orange : Color.green)
                            }
                        }
                        .padding(.horizontal, 10)
                        .padding(.vertical, 6.5)
                    }
                }
            }

            // 底层 boot_a 基线状态条（对接 IODeviceTree:/chosen/system-firmware-version）
            if let boot = updater.components.first(where: { $0.id == "boot" }) {
                MicroCard {
                    HStack(spacing: 8) {
                        Text(boot.title)
                            .font(.system(size: 10.5, weight: .semibold))
                        Text(boot.localVersion)
                            .font(.system(size: 9.5).monospacedDigit())
                            .foregroundStyle(Color.secondary)
                            .lineLimit(1)
                        if let r = boot.remoteVersion, boot.hasUpdate {
                            Text("→ \(r)")
                                .font(.system(size: 9.5, weight: .semibold).monospacedDigit())
                                .foregroundStyle(Color.orange)
                                .lineLimit(1)
                        }
                        Spacer(minLength: 4)
                        if case .bootAFlash = boot.installKind, boot.hasUpdate {
                            Button("本机更新") {
                                updater.applyComponentUpdate(boot)
                            }
                            .buttonStyle(.borderedProminent)
                            .controlSize(.mini)
                            .font(.system(size: 9.5, weight: .semibold))
                            .disabled(updater.isApplying)
                        } else if boot.hasUpdate && boot.downloadURL != nil {
                            Button(updater.bootFlashSupported ? "缓存预编译包" : "缓存更新包") {
                                updater.applyComponentUpdate(boot)
                            }
                            .buttonStyle(.bordered)
                            .controlSize(.mini)
                            .font(.system(size: 9.5, weight: .semibold))
                            .disabled(updater.isApplying)
                        } else {
                            Text(boot.hasUpdate ? "基线有新版" : "基线一致")
                                .font(.system(size: 9.5, weight: .medium))
                                .foregroundStyle(boot.hasUpdate ? Color.orange : Color.green)
                        }
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 5.5)
                }
            }

            // 更新选项与推送设置
            MicroCard {
                VStack(spacing: 6) {
                    HStack {
                        Text("更新选项与推送设置")
                            .font(.system(size: 10.5, weight: .semibold))
                        Spacer()
                        Button {
                            draftRepo = updater.repoSlug
                            showRepoSheet = true
                        } label: {
                            Text("源：\(updater.repoSlug.split(separator: "/").last ?? "GitHub") ✎")
                                .font(.system(size: 9.5))
                                .foregroundStyle(Color.secondary)
                        }
                        .buttonStyle(.plain)
                    }
                    HStack(spacing: 6) {
                        compactOptToggle("自动检查", isOn: $updater.autoCheck)
                        compactOptToggle("弹窗推送", isOn: $updater.pushNotify)
                        compactOptToggle("接收测试版", isOn: $updater.includePreRelease)
                    }
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7.5)
            }
        }
    }

    private func compactOptToggle(_ title: String, isOn: Binding<Bool>) -> some View {
        HStack {
            Text(title)
                .font(.system(size: 10))
                .foregroundStyle(Color.primary.opacity(0.85))
            Spacer(minLength: 2)
            Toggle("", isOn: isOn)
                .toggleStyle(.switch)
                .controlSize(.mini)
                .labelsHidden()
        }
        .padding(.horizontal, 7)
        .padding(.vertical, 4)
        .background(RoundedRectangle(cornerRadius: 6, style: .continuous).fill(Color.black.opacity(0.035)))
    }

    // MARK: 3. 参数配置
    private var configTab: some View {
        VStack(spacing: 6) {
            HStack(alignment: .top, spacing: 6) {
                // 左：zhiyu-dsp 音效
                MicroCard {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Text("zhiyu-dsp 音效")
                                .font(.system(size: 11, weight: .semibold))
                            Spacer()
                            CompactSegBar(
                                items: [("杜比", DspPreset.dolby), ("人声", DspPreset.vocal), ("直通", DspPreset.bypass)],
                                selected: model.activeDspPreset,
                                tint: .accentColor
                            ) { preset in
                                model.activeDspPreset = preset
                                switch preset {
                                case .dolby: model.dspConfig = .dolbyDefault
                                case .vocal: model.dspConfig = .vocalPreset
                                case .bypass: model.dspConfig.bypass = true
                                }
                            }
                            .frame(width: 112)
                        }

                        dspSlider("低音泛音", value: $model.dspConfig.bassHarmMix, range: 0...2.0, fmt: "%.2f")
                        dspSlider("声场宽度", value: $model.dspConfig.width, range: 1.0...3.0, fmt: "%.2f")
                        dspSlider("压限上限", value: $model.dspConfig.ceilingDb, range: -6.0...0.0, fmt: "%.1f dB")

                        Spacer(minLength: 0)

                        HStack(spacing: 6) {
                            Button("保存并重载") {
                                let ok = PadConfigManager.saveDspConfig(model.dspConfig, preset: model.activeDspPreset)
                                model.configToast = ok ? "已写入 ~/.config/zhiyu-dsp.conf 并重载" : "写入失败"
                            }
                            .buttonStyle(.borderedProminent)
                            .controlSize(.small)
                            .font(.system(size: 10, weight: .semibold))

                            Button("恢复默认") {
                                model.activeDspPreset = .dolby
                                model.dspConfig = PadConfigManager.resetDspDefault()
                                model.configToast = "已恢复 v4.1 默认音效参数"
                            }
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                            .font(.system(size: 10))
                        }
                    }
                    .padding(10)
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                }

                // 右：系统兼容策略与导入导出
                MicroCard {
                    VStack(alignment: .leading, spacing: 7) {
                        HStack {
                            Text("系统兼容策略")
                                .font(.system(size: 11, weight: .semibold))
                            Spacer()
                            Text("实时检测")
                                .font(.system(size: 9.5, weight: .medium))
                                .foregroundStyle(Color.green)
                        }

                        compatRow("s2idle 省电 (pmset)", ok: model.compatStatus.s2idleCalibrated)
                        compatRow("蓝牙 GATT MTU=512", ok: model.compatStatus.btMtuEnabled)
                        compatRow("AirPlay avc1 / 免配对", ok: model.compatStatus.airplayCompatEnabled)

                        Spacer(minLength: 0)

                        HStack(spacing: 5) {
                            Button("校准") {
                                let ok = PadConfigManager.applySystemCompatCalibration()
                                model.compatStatus = PadConfigManager.readSystemCompat()
                                model.configToast = ok ? "系统兼容与省电策略已校准" : "已取消授权"
                            }
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                            .font(.system(size: 10))
                            .frame(maxWidth: .infinity)

                            Button("导出") { model.exportAllConfigs() }
                                .buttonStyle(.bordered)
                                .controlSize(.small)
                                .font(.system(size: 10))
                                .frame(maxWidth: .infinity)

                            Button("导入") { model.importAllConfigs() }
                                .buttonStyle(.bordered)
                                .controlSize(.small)
                                .font(.system(size: 10))
                                .frame(maxWidth: .infinity)
                        }
                    }
                    .padding(10)
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                }
            }
            if !model.configToast.isEmpty {
                Text(model.configToast)
                    .font(.system(size: 9.5))
                    .foregroundStyle(Color.accentColor)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 2)
            }
        }
    }

    private func dspSlider(_ label: String, value: Binding<Double>, range: ClosedRange<Double>, fmt: String) -> some View {
        VStack(spacing: 2) {
            HStack {
                Text(label).font(.system(size: 10)).foregroundStyle(Color.secondary)
                Spacer()
                Text(String(format: fmt, value.wrappedValue))
                    .font(.system(size: 10, weight: .semibold).monospacedDigit())
            }
            Slider(value: value, in: range)
                .controlSize(.mini)
        }
    }

    private func compatRow(_ title: String, ok: Bool) -> some View {
        HStack {
            Text(title)
                .font(.system(size: 10))
                .foregroundStyle(Color.primary.opacity(0.85))
            Spacer()
            Text(ok ? "已校准" : "待校准")
                .font(.system(size: 9.5, weight: .semibold))
                .foregroundStyle(ok ? Color.green : Color.orange)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 5)
        .background(RoundedRectangle(cornerRadius: 6, style: .continuous).fill(Color.black.opacity(0.035)))
    }

    // MARK: 4. 设备信息
    private var deviceTab: some View {
        HStack(alignment: .top, spacing: 6) {
            MicroCard {
                VStack(alignment: .leading, spacing: 6) {
                    Text("硬件健康状态")
                        .font(.system(size: 11, weight: .semibold))
                        .padding(.bottom, 2)
                    infoRow("设备型号", "TB378FC (zhiyu)", ok: true)
                    infoRow("触控驱动", model.touchSummary, ok: true)
                    infoRow("传感器 / 旋屏", model.sensorSummary, ok: model.hasRotate)
                    infoRow("TF 卡槽", model.sdhcSummary ?? "未插卡", ok: model.sdhcSummary != nil)
                    infoRow("控制中心版本", "v\(updater.currentAppVersion)", ok: true)
                    Spacer(minLength: 0)
                }
                .padding(10)
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            }

            MicroCard {
                VStack(alignment: .leading, spacing: 9) {
                    Text("系统与常驻")
                        .font(.system(size: 11, weight: .semibold))

                    if !FileManager.default.fileExists(atPath: "/System/Library/LaunchAgents/org.foxshuo.control.plist") {
                        HStack {
                            Text("开机自动启动")
                                .font(.system(size: 11))
                            Spacer()
                            Toggle("", isOn: Binding(
                                get: { model.launchAtLogin },
                                set: { _ in model.appDelegate?.toggleLaunchAtLogin() }
                            ))
                            .toggleStyle(.switch)
                            .controlSize(.mini)
                            .labelsHidden()
                        }
                    }

                    HStack {
                        Text("菜单栏仅显示猫猫头图标")
                            .font(.system(size: 11))
                            .foregroundStyle(Color.secondary)
                        Spacer()
                    }

                    Spacer(minLength: 0)

                    HStack(spacing: 6) {
                        Button("导出报告") { model.exportDiagnosticReport() }
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                            .font(.system(size: 10))
                            .frame(maxWidth: .infinity)

                        Button("刷新状态") { model.refresh() }
                            .buttonStyle(.borderedProminent)
                            .controlSize(.small)
                            .font(.system(size: 10, weight: .semibold))
                            .frame(maxWidth: .infinity)
                    }
                }
                .padding(10)
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            }
        }
    }

    private func infoRow(_ k: String, _ v: String, ok: Bool) -> some View {
        HStack {
            Text(k).font(.system(size: 10)).foregroundStyle(Color.secondary)
            Spacer()
            Text(v)
                .font(.system(size: 10, weight: .medium).monospacedDigit())
                .foregroundStyle(ok ? Color.primary : Color.secondary)
                .lineLimit(1)
        }
        .padding(.vertical, 2.5)
        .overlay(Divider().opacity(0.4), alignment: .bottom)
    }
}

// MARK: - 12. 菜单栏主程序 (狐狸剪影图标 + 紧凑悬浮窗)

@MainActor
final class ZhiyuControlApp: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private var statusItem: NSStatusItem!
    private var panelWindow: NSWindow!
    private let model = ControlCenterModel()
    private var timer: Timer?
    private var updateTimer: Timer?
    private let chargePrefKey = "ZhiyuControlSavedChargeMode"
    private let launchAgentLabel = "com.foxshuo.control"

    private var launchAgentURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(launchAgentLabel).plist")
    }

    var isLaunchAtLoginEnabled: Bool {
        FileManager.default.fileExists(atPath: launchAgentURL.path)
            || FileManager.default.fileExists(atPath: "/System/Library/LaunchAgents/org.foxshuo.control.plist")
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let bid = Bundle.main.bundleIdentifier {
            let others = NSRunningApplication.runningApplications(withBundleIdentifier: bid)
                .filter { $0.processIdentifier != ProcessInfo.processInfo.processIdentifier }
            if !others.isEmpty {
                NSApp.terminate(nil)
                return
            }
        }
        model.appDelegate = self

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let btn = statusItem.button {
            btn.target = self
            btn.action = #selector(handleStatusClick(_:))
            btn.sendAction(on: [.leftMouseUp, .rightMouseUp])
            btn.imagePosition = .imageOnly
        }

        let root = ControlCenterRootView(model: model, updater: model.updater)
        let hosting = NSHostingController(rootView: root)
        let win = NSWindow(contentViewController: hosting)
        win.setContentSize(NSSize(width: 560, height: 368))
        win.styleMask = [.titled, .closable, .miniaturizable, .fullSizeContentView]
        win.titleVisibility = .hidden
        win.titlebarAppearsTransparent = true
        win.isMovableByWindowBackground = true
        win.isReleasedWhenClosed = false
        win.delegate = self
        win.center()
        panelWindow = win

        if UserDefaults.standard.object(forKey: chargePrefKey) != nil {
            let saved = UserDefaults.standard.integer(forKey: chargePrefKey)
            if let m = ChargeMode(rawValue: saved), m != .stock {
                _ = PowerDriver.setMode(m)
            }
        }
        if RotateController.isLocked {
            _ = RotateController.apply(locked: true)
        }
        _ = KeyboardController.applyEffectiveMode()

        if UserDefaults.standard.object(forKey: PowerKeyDelayController.prefKey) != nil {
            let savedSec = UserDefaults.standard.integer(forKey: PowerKeyDelayController.prefKey)
            _ = PowerKeyDelayController.setSeconds(savedSec)
        }
        if FileManager.default.fileExists(atPath: launchAgentURL.path) {
            writeLaunchAgentPlist()
        }
        PowerKeyDelayController.startListening()

        let dnc = DistributedNotificationCenter.default()
        dnc.addObserver(self, selector: #selector(handleScreenLocked), name: NSNotification.Name("com.apple.screenIsLocked"), object: nil)
        dnc.addObserver(self, selector: #selector(handleScreenUnlocked), name: NSNotification.Name("com.apple.screenIsUnlocked"), object: nil)
        NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(handleScreenLocked), name: NSWorkspace.screensDidSleepNotification, object: nil)
        NotificationCenter.default.addObserver(self, selector: #selector(refreshAll), name: NSApplication.didChangeScreenParametersNotification, object: nil)
        NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(refreshAll), name: NSWorkspace.didWakeNotification, object: nil)

        refreshAll()
        if model.updater.autoCheck {
            model.updater.checkForUpdates(userInitiated: false)
        }

        timer = Timer.scheduledTimer(withTimeInterval: 3.0, repeats: true) { [weak self] _ in
            Task { @MainActor in
                KeyboardController.syncIfLockStateChanged()
                self?.refreshAll()
            }
        }
        updateTimer = Timer.scheduledTimer(withTimeInterval: 6 * 3600, repeats: true) { [weak self] _ in
            Task { @MainActor in
                if self?.model.updater.autoCheck == true {
                    self?.model.updater.checkForUpdates(userInitiated: false)
                }
            }
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        sender.orderOut(nil)
        return false
    }

    @objc private func handleStatusClick(_ sender: AnyObject?) {
        if let event = NSApp.currentEvent, event.type == .rightMouseUp {
            let menu = NSMenu()
            menu.addItem(withTitle: "打开控制中心", action: #selector(showMainWindow), keyEquivalent: "")
            menu.addItem(withTitle: "检查新版本推送", action: #selector(openUpdatesTab), keyEquivalent: "")
            menu.addItem(.separator())
            menu.addItem(withTitle: "退出 foxshuoControl", action: #selector(quitAction), keyEquivalent: "q")
            statusItem.menu = menu
            statusItem.button?.performClick(nil)
            statusItem.menu = nil
            return
        }
        if panelWindow.isVisible {
            panelWindow.orderOut(nil)
        } else {
            showMainWindow()
        }
    }

    @objc private func showMainWindow() {
        refreshAll()
        if let btn = statusItem.button, let btnWin = btn.window {
            let rect = btn.convert(btn.bounds, to: nil)
            let screenRect = btnWin.convertToScreen(rect)
            let winSize = panelWindow.frame.size
            var origin = NSPoint(x: screenRect.midX - winSize.width / 2, y: screenRect.minY - winSize.height - 6)
            if let screen = btnWin.screen ?? NSScreen.main {
                let vf = screen.visibleFrame
                origin.x = max(vf.minX + 8, min(origin.x, vf.maxX - winSize.width - 8))
                origin.y = max(vf.minY + 8, min(origin.y, vf.maxY - winSize.height - 8))
            }
            panelWindow.setFrameOrigin(origin)
        }
        NSApp.activate(ignoringOtherApps: true)
        panelWindow.makeKeyAndOrderFront(nil)
    }

    @objc private func openUpdatesTab() {
        model.selectedTab = .updates
        showMainWindow()
        model.updater.checkForUpdates(userInitiated: true)
    }

    @objc private func quitAction() {
        quitApp()
    }

    @objc private func handleScreenLocked() {
        _ = KeyboardController.applyEffectiveMode(screenLocked: true)
    }

    @objc private func handleScreenUnlocked() {
        _ = KeyboardController.applyEffectiveMode(screenLocked: false)
        refreshAll()
    }

    @objc private func refreshAll() {
        KeyboardController.syncIfLockStateChanged()
        model.refresh()
        updateStatusButton()
    }

    func updateStatusButton() {
        guard let btn = statusItem.button else { return }
        btn.image = CatSilhouetteIcon.menuBarImage()
        btn.imagePosition = .imageOnly
        btn.title = ""
        if let rel = model.updater.latestRelease, model.updater.hasUpdateBanner {
            btn.toolTip = "foxshuoControl · 新版本推送 \(rel.tag)"
        } else {
            btn.toolTip = "foxshuoControl · 小新 GT 13 控制中心"
        }
    }

    func selectRateValue(_ hz: Int) {
        let id = DisplayController.targetDisplayID()
        if !DisplayController.switchDisplay(id: id, toHz: hz) {
            NSSound.beep()
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) { [weak self] in
            self?.refreshAll()
        }
    }

    func toggleRotationLock() {
        let next = !RotateController.isLocked
        if !RotateController.apply(locked: next) {
            NSSound.beep()
        }
        refreshAll()
    }

    func toggleKeyboardAutoShow() {
        let next = !KeyboardController.isAutoShowEnabled
        if !KeyboardController.setAutoShow(enabled: next) {
            NSSound.beep()
        }
        refreshAll()
    }

    func selectPowerKeyDelayValue(_ sec: Int) {
        let kr = PowerKeyDelayController.setSeconds(sec)
        if kr == KERN_SUCCESS {
            UserDefaults.standard.set(sec, forKey: PowerKeyDelayController.prefKey)
        } else {
            NSSound.beep()
        }
        refreshAll()
    }

    func toggleTorch() {
        let st = TorchDriver.readState()
        let kr = TorchDriver.setLit(!st.lit, ma: 100)
        if kr != KERN_SUCCESS {
            NSSound.beep()
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { [weak self] in
            self?.refreshAll()
        }
    }

    func toggleWifiLowLatency() {
        guard let cur = WifiController.readPowerSave() else {
            NSSound.beep()
            return
        }
        let target = (cur == 0) ? 1 : 0
        if !WifiController.setPowerSave(target) {
            NSSound.beep()
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in
            self?.refreshAll()
        }
    }

    func toggleAirPlayReceiver() {
        let next = !AirPlayReceiverController.isEnabled()
        AirPlayReceiverController.setEnabled(next)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in
            self?.refreshAll()
        }
    }

    func selectChargeModeValue(_ mode: ChargeMode) {
        let kr = PowerDriver.setMode(mode)
        if kr == KERN_SUCCESS {
            UserDefaults.standard.set(mode.rawValue, forKey: chargePrefKey)
        } else {
            let alert = NSAlert()
            alert.messageText = "切换充电模式失败"
            alert.informativeText = String(format: "IORegistryEntrySetCFProperties 返回 0x%08x", kr)
            alert.runModal()
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [weak self] in
            self?.refreshAll()
        }
    }

    private func writeLaunchAgentPlist() {
        let dir = launchAgentURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let execPath = Bundle.main.executablePath ?? "/Applications/foxshuoControl.app/Contents/MacOS/foxshuoControl"
        let plist: [String: Any] = [
            "Label": launchAgentLabel,
            "ProgramArguments": [execPath],
            "RunAtLoad": true,
            "KeepAlive": false,
            "LimitLoadToSessionType": "Aqua",
            "ProcessType": "Interactive",
        ]
        if let data = try? PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0) {
            try? data.write(to: launchAgentURL)
        }
    }

    func toggleLaunchAtLogin() {
        let fm = FileManager.default
        if fm.fileExists(atPath: launchAgentURL.path) {
            try? fm.removeItem(at: launchAgentURL)
        } else {
            writeLaunchAgentPlist()
        }
        refreshAll()
    }

    func applicationWillTerminate(_ notification: Notification) {
        PowerKeyDelayController.stopListening()
    }

    func quitApp() {
        NSApp.terminate(nil)
    }
}

@main
enum Main {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let delegate = ZhiyuControlApp()
        app.delegate = delegate
        app.run()
    }
}
