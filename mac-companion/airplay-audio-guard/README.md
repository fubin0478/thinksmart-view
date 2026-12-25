# AirPlay 音频守护（Mac 端可选）

[返回 Mac 伴侣](../README.md)

## 解决什么问题

Mac 把 ThinkSmart View 当作 AirPlay 扩展屏连接时，macOS 会自动把默认音频输出切到 ThinkSmart 的 AirPlay 音频设备（`ThinkSmart-*`，只有输出、没有输入通道），导致声音跑到 ThinkSmart 上。

这个 LaunchAgent 常驻监听 CoreAudio 默认设备变化：

- 默认输出 / 系统输出 / 默认输入一旦落到名称含 `ThinkSmart`（或配置里指定的 UID 前缀）的设备上，立即切回 Mac 内置扬声器/麦克风；
- 其他显示器或音频设备（HDMI、USB-C、蓝牙、虚拟声卡等）完全不干预，保持 macOS 默认的自动切换行为；
- 不是必需组件：不装它也能正常扩展投屏，只是每次重连后 macOS 可能把声音切到 ThinkSmart，需要手动在「控制中心 → 声音」或「系统设置 → 声音」里切回 Mac 扬声器。

## 安装

需要 Xcode Command Line Tools（提供 `swiftc`）：

```bash
bash mac-companion/airplay-audio-guard/install-mac.sh
```

脚本会编译 `thinksmart-audio-guard.swift`，把可执行文件放到 `~/Library/Application Support/ThinkSmartAudioGuard/`，并生成、加载 LaunchAgent `com.thinksmart.airplay-audio-guard`。

首次安装后 macOS 会弹出「后台项目已添加」提示，属于正常现象，可在「系统设置 → 通用 → 登录项与扩展 → 后台项目」里管理。

## 日志

`~/Library/Logs/thinksmart-audio-guard.log`

正常触发记录类似：

```
started blockedUIDPrefixes=[] blockedNameContains=["ThinkSmart"] ...
state defaultOut=MacBook Air扬声器[BuiltInSpeakerDevice]#92 ... blockedDevices=[ThinkSmart-米爸[...]#106]
revert default-output ThinkSmart-米爸[...] -> MacBook Air扬声器[BuiltInSpeakerDevice]#92 ok=true reason=prop-...
```

## 配置

可选配置文件 `~/.config/thinksmart-audio-guard.json`：

```json
{
  "blocked_uid_prefixes": ["8a:e9:49:4e:b2:92-"],
  "blocked_name_contains": ["ThinkSmart"],
  "fallback_output_uid": "BuiltInSpeakerDevice",
  "fallback_input_uid": "BuiltInMicrophoneDevice"
}
```

- `blocked_name_contains`：设备名称包含任一关键字即视为要拦截的 ThinkSmart 设备，默认 `["ThinkSmart"]`；改了 AirPlay 设备名后可在这里补充。
- `blocked_uid_prefixes`：按 CoreAudio 设备 UID 前缀匹配，适合设备改名后仍精确识别（ThinkSmart 的 AirPlay 音频设备 UID 形如 `<AirPlay MAC>-<id>-screen`）。
- `fallback_output_uid` / `fallback_input_uid`：要切回的内置设备 UID，默认 Mac 内置扬声器/麦克风。

临时放行（例如确实想手动把声音投到 ThinkSmart）：`touch ~/.config/thinksmart-audio-guard.allow`，删掉该文件即恢复守护。

修改配置后重启服务：

```bash
launchctl kickstart -k gui/$(id -u)/com.thinksmart.airplay-audio-guard
```

## 卸载

```bash
launchctl bootout gui/$(id -u)/com.thinksmart.airplay-audio-guard
rm -f ~/Library/LaunchAgents/com.thinksmart.airplay-audio-guard.plist
rm -rf "$HOME/Library/Application Support/ThinkSmartAudioGuard"
```

## 验证记录

macOS 15.8.3，MacBook Air M4（Mac16,13）连接 150（ThinkSmart View，AirPlay 扩展屏）：

- 断开重连后 ThinkSmart 以新 CoreAudio 设备重新出现，macOS 确实自动把默认输出切到 ThinkSmart；守护在同一秒切回 `BuiltInSpeakerDevice`；
- 播放测试语音时只有 MacBook Air 扬声器 `runningSomewhere=true`，设备端 uxplay 无新的音频连接；
- mac mini M2 同样安装运行，默认输出/输入保持原样未受影响。
