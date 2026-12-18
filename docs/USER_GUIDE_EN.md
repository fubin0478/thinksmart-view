# Setup guide

[Back to the overview](../README_EN.md) · [简体中文](USER_GUIDE.md) · **English** · [Full installation guide](INSTALL_EN.md) · [Architecture and development](ARCHITECTURE_EN.md)

Most features work right after the installation. This page covers the accounts you still need, where each setting is, and how to choose an LLM. The interface is in Chinese, so menu names are given in Chinese with a translation.

- [What you need](#what-you-need)
- [First visit to the web admin](#first-visit-to-the-web-admin)
- [Choosing an LLM](#choosing-an-llm)
- [Settings on the screen](#settings-on-the-screen)
- [Your own wake word](#your-own-wake-word)
- [Connecting your music library](#connecting-your-music-library)
- [Using an Immich album as a screensaver](#using-an-immich-album-as-a-screensaver)
- [AI tutor and document camera](#ai-tutor-and-document-camera)
- [Updates, backups and a new device](#updates-backups-and-a-new-device)
- [Optional: Mac companion](#optional-mac-companion)

## What you need

**Required**

- **One LLM API key** for conversations and screen control. Zhipu, DeepSeek, Qwen, Doubao, Kimi, OpenAI, Claude, Gemini and others work. Zhipu's `glm-4-flash` is free; with DeepSeek or Qwen, a typical home spends about ¥1–5 ($0.2–$1) per month

**Recommended**

- **A QWeather API Host and API Key** ([dev.qweather.com](https://dev.qweather.com/)) for live weather, hourly forecasts and air quality on the home screen. The free personal plan is enough for one device
- **A model that understands images** for the photo tutor. Qwen's `qwen-vl-plus` is very cheap and Zhipu's `glm-4v-flash` is free. If you leave this empty, the tutor uses the conversation LLM

**If you want these features**

- **Your own music library**: address and account for OpenSubsonic / Navidrome, fnOS Music or an SMB shared folder
- **QQ Music**: scan the QR code on the music page with QQ or WeChat; a VIP account plays lossless music
- **Server dashboard**: the address of your Nezha v1 dashboard
- **Web search**: a DeepSeek or Claude API key is enough for live information; add a Metaso (秘塔) key for better Chinese results and an Amap (高德) Web Service key for routes and places nearby
- **Study companion**: a model that understands images, or an Apple silicon Mac
- **Document camera or USB drive**: a USB hub with its own power supply

**Nothing needed**

- Alarms, messages, countdowns, medication reminders and the calendar
- World clock, scientific calculator, English dictionary, timetable and currency rates
- 76 radio and audiobook streams, 12 ambient sounds and the focus timer
- AirPlay, Bluetooth speaker and video calls
- Offline wake words, speech recognition and 14 voices

## First visit to the web admin

Open `http://<device-ip>:18091/admin/` on a phone or computer. The device IP is shown on the screen under **设置 → 系统** (Settings → System).

1. Sign in with **`admin`** / **`admin`** and change the password at the top right
2. Under **设置 → 大模型** (Settings → LLM), choose a provider, enter your API key and run the test
3. Under **设置 → 天气与搜索** (Settings → Weather and search), enter your QWeather host and key and choose your city

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/web-admin-dark.webp">
    <img src="images/web-admin-light.webp" alt="Web admin: the LLM settings page on a computer and a phone" width="100%">
  </picture>
</p>

By default the web admin opens only from your home network, and access from outside is refused. You can turn on remote access in the web admin if you really need it.

> [!TIP]
> Forgot the password? Reset it on the device: `printf 'admin:NEW_PASSWORD\n' | sudo /usr/local/sbin/thinksmart-set-admin-password`

## Choosing an LLM

**Everyday conversations**: choose a fast model such as `qwen-flash`, `glm-4-flash` or `deepseek-chat`. Avoid models that think for a long time, or you will wait after every sentence.

**The AI tutor** can use three different models, set under **设置 → 大模型** (Settings → LLM) in the card **AI 拍题黑板老师**:

- **主力快讲** (everyday photo questions): a model that understands images, such as `qwen-vl-max`, `qwen-vl-plus`, `glm-4v-flash` or `gpt-4o`
- **深度推理** (hard problems): for example `deepseek-reasoner` or `qwen3-max`
- **兜底备份** (takes over when the other two fail): preferably from another provider

For a local or slower model, increase the waiting times under **高级超时设置** (advanced time limits) in the same place.

## Settings on the screen

Tap **设置** (Settings) at the bottom right of the home screen, or say "打开网络设置" (open network settings). There are 10 sections, and you don't need a computer for any of them.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/settings-voice-network-dark.webp">
    <img src="images/settings-voice-network-light.webp" alt="Settings: the XiaoZhi and network sections" width="100%">
  </picture>
</p>

- **显示** (Display): brightness, light or dark mode, orientation, screensaver and automatic screen-off
- **声音** (Sound): volume, Bluetooth speaker and AirPlay
- **网络** (Network): join Wi-Fi, change DNS or set a proxy. Test before saving; a wrong setting is undone automatically
- **小智, 对话** (Voice assistant, Conversation): LLM, wake words, sensitivity, voices and follow-up questions
- **天气** (Weather): search cities in Pinyin or Chinese, with up to 8 favorites
- **音乐** (Music): quality, play order and your own libraries
- **学习** (Study): dictation and the tutor
- **插件** (Plugins): 16 switches, with the memory used by each service
- **系统** (System): updates, device status, restart and shutdown

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/settings-music-display-dark.webp">
    <img src="images/settings-music-display-light.webp" alt="Settings: the music section and the screensaver settings" width="100%">
  </picture>
</p>

The screensaver has three styles: 大时钟 (large clock), 翻页时钟 (flip clock) and 纯黑 (pure black). Pure black switches the backlight off completely. Turning off **屏保总开关** (screensaver on/off) stops the screensaver and keeps the style you chose.

## Your own wake word

Add it under **设置 → 小智**. It works right away, without a restart.

- Use 4–5 common Simplified Chinese characters, without spaces, letters, digits or punctuation
- No single repeated character and no everyday phrases; pairs such as "小杉小杉" are fine
- Characters with several readings are shown in blue; tap one to change the reading
- Save up to 5, with 2 active at a time. 你好小智, 小爱同学 and 你好豆包 always stay available
- Tap **试喊检测** (trial test) and say it within 18 seconds to see how well it works. The test never starts a real conversation

## Connecting your music library

Enter it on the screen under **设置 → 音乐** (Settings → Music) or in the web admin. All three can be on at the same time:

- **NAS** (OpenSubsonic / Navidrome / Gonic): an address like `http://192.168.1.10:4533`
- **fnOS Music** (飞牛音乐): an address like `http://192.168.1.10:5666`, with your fnOS account
- **SMB share**: an address like `smb://192.168.1.10/music`; shares without a password need no account

You can rename each library. fnOS Music support is new; if it does not connect, please open an [issue](https://github.com/fubin0478/thinksmart-view/issues).

Songs on the device or a USB drive need no setup: file names like "artist - title" are recognized, and covers and `.lrc` lyrics in the same folder are shown as well.

## Using an Immich album as a screensaver

1. Create an Immich API key for the photo frame with `album.read`, `asset.read`, and `asset.view`. You can share the album with a dedicated account as a viewer and create the key from that account.
2. In the web admin, open **电子相框 → Immich 相册** (Photo Frame → Immich album). Enter the server address and key, click **读取相册** (Load albums), select one album, and click **保存并同步** (Save and sync).
3. After syncing, click **设为播放相册** (Set as playback album). To show it while the device is idle, select **设置 → 显示 → 屏保样式 → 电子相框** (Settings → Display → Screensaver style → Photo frame) on the display.

When hourly sync is enabled, additions and removals are picked up on the next sync. Cached previews remain available during a network outage.

## AI tutor and document camera

- **With a phone**: scan the QR code on the tutor page; phone and device must be on the same network. Upload a whole page of homework and go through it one problem at a time
- **With a document camera**: point it at the exercise book. It stays quiet while the child writes, checks the page a few seconds after the pen stops and marks the step that went wrong. It can also photograph word lists for dictation
- **Placement**: standing upright is best for tutoring; the layout turns to portrait by itself
- **Power**: always connect document cameras and USB drives to a USB hub with its own 5V or PD power supply, not directly to the device

## Updates, backups and a new device

- **Updates**: **设置 → 系统 → 检查更新** (Settings → System → Check for updates). With automatic updates on, the device updates itself at 03:30 when nobody is using it
- **Backups**: export them in the web admin under **设置 → 设备与系统** (Settings → Device and system)
  - **脱敏配置包** (sanitized): no keys or logins, fine for sharing or archiving
  - **完整迁移备份** (full): all settings, keys and chat history, for moving to a new device; keep it private
- **New device**: upload the backup in its web admin to restore everything. To restore during the installation, see the [full installation guide](INSTALL_EN.md#offline-installer-and-moving-to-a-new-device)

## Optional: Mac companion

With an Apple silicon Mac you can run voice cloning and image understanding locally instead of in the cloud:

```bash
bash mac-companion/install-mac.sh
```

See [`mac-companion/`](../mac-companion/) for details. Everything else works without a Mac.
