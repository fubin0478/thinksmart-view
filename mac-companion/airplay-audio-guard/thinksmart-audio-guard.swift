import CoreAudio
import Foundation

// ThinkSmart AirPlay 显示器音频守护（Mac 端可选工具）。
// macOS 把 ThinkSmart 当作 AirPlay 扩展屏连接时，会自动把默认音频输出切到
// ThinkSmart 的 AirPlay 音频设备。本守护监听 CoreAudio 默认设备变化，一旦默认
// 输出 / 系统输出 / 输入落到 ThinkSmart 音频设备上，就立即切回 Mac 内置设备；
// 其他显示器或音频设备（HDMI、USB、蓝牙、虚拟声卡等）完全不干预。
//
// 可选配置：~/.config/thinksmart-audio-guard.json
// 临时放行：touch ~/.config/thinksmart-audio-guard.allow（存在期间不干预）

let systemObject = AudioObjectID(kAudioObjectSystemObject)
let home = FileManager.default.homeDirectoryForCurrentUser.path
let configPath = "\(home)/.config/thinksmart-audio-guard.json"
let allowPath = "\(home)/.config/thinksmart-audio-guard.allow"

struct Config {
    var blockedUIDPrefixes: [String] = []
    var blockedNameContains: [String] = ["ThinkSmart"]
    var fallbackOutputUID: String = "BuiltInSpeakerDevice"
    var fallbackInputUID: String = "BuiltInMicrophoneDevice"
}

func loadConfig() -> Config {
    var c = Config()
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: configPath)),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
        return c
    }
    if let v = obj["blocked_uid_prefixes"] as? [String] { c.blockedUIDPrefixes = v }
    if let v = obj["blocked_name_contains"] as? [String] { c.blockedNameContains = v }
    if let v = obj["fallback_output_uid"] as? String, !v.isEmpty { c.fallbackOutputUID = v }
    if let v = obj["fallback_input_uid"] as? String, !v.isEmpty { c.fallbackInputUID = v }
    return c
}

let config = loadConfig()

let isoFormatter: ISO8601DateFormatter = {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime, .withFractionalSeconds, .withTimeZone]
    f.timeZone = TimeZone.current
    return f
}()

func log(_ msg: String) {
    print("\(isoFormatter.string(from: Date())) \(msg)")
    fflush(stdout)
}

func propAddr(_ sel: AudioObjectPropertySelector,
              _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: sel, mScope: scope, mElement: kAudioObjectPropertyElementMain)
}

func getUInt32(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> UInt32 {
    var a = propAddr(sel)
    var v: UInt32 = 0
    var size = UInt32(MemoryLayout<UInt32>.size)
    let st = AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &v)
    return st == noErr ? v : 0
}

func getString(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> String {
    var a = propAddr(sel)
    var v: Unmanaged<CFString>? = nil
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    let st = AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &v)
    if st != noErr || v == nil { return "" }
    return v!.takeRetainedValue() as String
}

func allDeviceIDs() -> [AudioObjectID] {
    var a = propAddr(kAudioHardwarePropertyDevices)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(systemObject, &a, 0, nil, &size) == noErr, size > 0 else { return [] }
    let n = Int(size) / MemoryLayout<AudioObjectID>.size
    var ids = [AudioObjectID](repeating: 0, count: n)
    if AudioObjectGetPropertyData(systemObject, &a, 0, nil, &size, &ids) != noErr { return [] }
    return ids
}

func channels(_ obj: AudioObjectID, _ scope: AudioObjectPropertyScope) -> Int {
    var a = propAddr(kAudioDevicePropertyStreamConfiguration, scope)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(obj, &a, 0, nil, &size) == noErr, size > 0 else { return 0 }
    let buf = UnsafeMutableRawPointer.allocate(byteCount: Int(size), alignment: 8)
    defer { buf.deallocate() }
    guard AudioObjectGetPropertyData(obj, &a, 0, nil, &size, buf) == noErr else { return 0 }
    let abl = buf.assumingMemoryBound(to: AudioBufferList.self)
    var total = 0
    for b in UnsafeMutableAudioBufferListPointer(abl) { total += Int(b.mNumberChannels) }
    return total
}

func deviceName(_ id: AudioObjectID) -> String {
    return getString(id, kAudioObjectPropertyName)
}

func deviceUID(_ id: AudioObjectID) -> String {
    return getString(id, kAudioDevicePropertyDeviceUID)
}

func desc(_ id: AudioObjectID) -> String {
    if id == 0 { return "none" }
    return "\(deviceName(id))[\(deviceUID(id))]#\(id)"
}

func isBlocked(_ id: AudioObjectID) -> Bool {
    if id == 0 { return false }
    let uid = deviceUID(id)
    let name = deviceName(id)
    for p in config.blockedUIDPrefixes where !p.isEmpty {
        if uid.hasPrefix(p) { return true }
    }
    for n in config.blockedNameContains where !n.isEmpty {
        if name.localizedCaseInsensitiveContains(n) { return true }
    }
    return false
}

@discardableResult
func setDefault(_ selector: AudioObjectPropertySelector, to id: AudioObjectID) -> Bool {
    var a = propAddr(selector)
    var dev = id
    let st = AudioObjectSetPropertyData(systemObject, &a, 0, nil,
                                        UInt32(MemoryLayout<AudioDeviceID>.size), &dev)
    return st == noErr
}

func findFallback(uid: String, scope: AudioObjectPropertyScope) -> AudioObjectID? {
    let ids = allDeviceIDs()
    if !uid.isEmpty {
        for id in ids where deviceUID(id) == uid && channels(id, scope) > 0 { return id }
    }
    for id in ids where channels(id, scope) > 0 && !isBlocked(id) { return id }
    return nil
}

var lastState = ""
var allowLogged = false

func stateSummary() -> String {
    let defOut = AudioObjectID(getUInt32(systemObject, kAudioHardwarePropertyDefaultOutputDevice))
    let defSys = AudioObjectID(getUInt32(systemObject, kAudioHardwarePropertyDefaultSystemOutputDevice))
    let defIn = AudioObjectID(getUInt32(systemObject, kAudioHardwarePropertyDefaultInputDevice))
    let blocked = allDeviceIDs().filter { isBlocked($0) }.map { desc($0) }.sorted().joined(separator: ",")
    return "defaultOut=\(desc(defOut)) defaultSys=\(desc(defSys)) defaultIn=\(desc(defIn)) blockedDevices=[\(blocked)]"
}

func evaluate(_ reason: String) {
    if FileManager.default.fileExists(atPath: allowPath) {
        if !allowLogged {
            allowLogged = true
            log("allow file present, guard paused: \(allowPath)")
        }
        return
    }
    allowLogged = false

    let defOut = AudioObjectID(getUInt32(systemObject, kAudioHardwarePropertyDefaultOutputDevice))
    let defSys = AudioObjectID(getUInt32(systemObject, kAudioHardwarePropertyDefaultSystemOutputDevice))
    let defIn = AudioObjectID(getUInt32(systemObject, kAudioHardwarePropertyDefaultInputDevice))

    if isBlocked(defOut), let target = findFallback(uid: config.fallbackOutputUID, scope: kAudioObjectPropertyScopeOutput) {
        let ok = setDefault(kAudioHardwarePropertyDefaultOutputDevice, to: target)
        log("revert default-output \(desc(defOut)) -> \(desc(target)) ok=\(ok) reason=\(reason)")
    }
    if isBlocked(defSys), let target = findFallback(uid: config.fallbackOutputUID, scope: kAudioObjectPropertyScopeOutput) {
        let ok = setDefault(kAudioHardwarePropertyDefaultSystemOutputDevice, to: target)
        log("revert default-system-output \(desc(defSys)) -> \(desc(target)) ok=\(ok) reason=\(reason)")
    }
    if isBlocked(defIn), let target = findFallback(uid: config.fallbackInputUID, scope: kAudioObjectPropertyScopeInput) {
        let ok = setDefault(kAudioHardwarePropertyDefaultInputDevice, to: target)
        log("revert default-input \(desc(defIn)) -> \(desc(target)) ok=\(ok) reason=\(reason)")
    }

    let s = stateSummary()
    if s != lastState {
        lastState = s
        log("state \(s)")
    }
}

let queue = DispatchQueue(label: "com.thinksmart.airplay-audio-guard")
let selectors: [AudioObjectPropertySelector] = [
    kAudioHardwarePropertyDefaultOutputDevice,
    kAudioHardwarePropertyDefaultSystemOutputDevice,
    kAudioHardwarePropertyDefaultInputDevice,
    kAudioHardwarePropertyDevices,
]

for sel in selectors {
    var a = propAddr(sel)
    AudioObjectAddPropertyListenerBlock(systemObject, &a, queue) { _, _ in
        evaluate("prop-\(sel)")
    }
}

log("started blockedUIDPrefixes=\(config.blockedUIDPrefixes) blockedNameContains=\(config.blockedNameContains) fallbackOut=\(config.fallbackOutputUID) fallbackIn=\(config.fallbackInputUID)")
evaluate("startup")
dispatchMain()
