<p align="center">
  <img src="docs/images/cover.webp" alt="A ThinkSmart View showing a world clock on a wooden desk, next to headphones and a pen" width="100%">
</p>

<h1 align="center">ThinkSmart View</h1>

<p align="center">
  <b>Turn a spare Lenovo ThinkSmart View into an AI voice display for your home</b><br>
  Meta Muse integration · Voice assistant · Weather &amp; calendar · Lossless music · AI tutor
</p>

<p align="center">
  <a href="https://github.com/fubin0478/thinksmart-view/releases/latest"><img src="https://img.shields.io/github/v/release/fubin0478/thinksmart-view?display_name=tag&label=Release&color=0b7470" alt="Latest release"></a>
  <a href="#installation"><img src="https://img.shields.io/badge/Hardware-CD--18781Y-2a2d31" alt="Hardware CD-18781Y"></a>
  <a href="https://github.com/justhalfbit/thinksmart-ubuntu-image"><img src="https://img.shields.io/badge/Ubuntu-24.04%20ARM64-E95420" alt="Ubuntu 24.04 ARM64"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-blue" alt="GPL-3.0"></a>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <b>English</b><br>
  <a href="#muse-integration">Muse integration</a>&nbsp;· <a href="#more-features">More features</a>&nbsp;· <a href="#installation">Installation</a>&nbsp;· <a href="docs/USER_GUIDE_EN.md">Setup guide</a>&nbsp;· <a href="https://github.com/fubin0478/thinksmart-view/releases">Releases</a>&nbsp;· <a href="#faq">FAQ</a>
</p>

The ThinkSmart View was built as an office meeting display. With this system it becomes a standalone home screen you can talk to or tap, in landscape or portrait.

**New in v2.0.0** — [Use a Xiaomi Bluetooth Remote 2 or 2 Pro](docs/USER_GUIDE_EN.md#wireless-mic-and-xiaomi-remote) to talk to XiaoZhi, edit Muse drafts or control music. The wireless mic is off by default.

<sub>The top picture is a design mock-up. Everything below shows the real interface, with made-up conversations, names, songs and servers. The interface and the voice assistants are in Chinese.</sub>

## Muse integration

One screen, two AI assistants, each with its own job:

- **"你好小智" (Hello Xiaozhi)**: things you want answered now, such as the weather, a song or an alarm, answered in seconds by the LLM you chose
- **"你好缪斯" (Hello Muse)**: things that take time, such as research, price comparisons or trip planning, handed to Muse to work on in its cloud computer; it comes back when it is done

Muse can also operate the screen: call it at home, or send a line from the Muse app on your phone when you are out.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/muse-dark.webp">
    <img src="docs/images/muse-light.webp" alt="The Muse page on the screen: a background task, a message read out to the kids and a price-drop card with a QR code, in landscape and portrait" width="100%">
  </picture>
</p>

### Hand it over, and it reports back

- Say "你好缪斯", or type or hold to talk on the Muse page, to hand something over
- While it works in the background, the screen shows 后台执行中 (working), with buttons to confirm, continue, cancel or check progress at any time
- When it is done, it reads the result aloud; for details, it sends a card to the screen with the key number in large type and links turned into QR codes you can scan with your phone
- For a longer conversation, tap the phone button in the top right to talk directly; the music turns down and comes back after you hang up

### Out of the house, home still listens

Say a line in the Muse app on your phone, and the screen at home does it:

- "Tell the kids: homework first, I'll be home at 7": the screen plays a chime, then reads it out loud
- "Wake the older kid at 6:40 tomorrow": the alarm is set on the screen at home; workday alarms follow Chinese public holidays and make-up workdays
- "The older kid's third class tomorrow is now PE": the timetable is updated right away; send it a photo of a timetable to import the whole thing
- "How is the screen at home?": volume, brightness and the current song in one answer; it can also play music, change the brightness or open a page
- "What's on at home today?": weather, alarms, the kids' classes, check-ins, countdowns and unread messages in one answer

### When something comes up, it tells you first

No need to keep an eye on it. The screen messages Muse on your phone when:

- an alarm rang and nobody turned it off
- medicine or another check-in is overdue
- a server goes offline, or comes back
- a light is still on late at night (measured by the light sensor, off by default)
- a child taps 我到家了 (I'm home), 家里缺东西 (we need something) or 回个电话 (call me back) on the screen

### One word changes the whole house

- **Goodnight**: screen off, volume capped at 35%, 30 minutes of rain sounds, do not disturb
- **Quiet**: the screen stays on, playback pauses and sound is muted for 60 minutes, then it all comes back
- **Normal**: screen on with auto brightness, sleep sounds off, volume restored

Switch from the screen, the web admin or the Muse app on your phone.

### Safe to hand over

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/muse-admin-dark.webp">
    <img src="docs/images/muse-admin-light.webp" alt="Muse settings in the web admin: 7 permission switches and night quiet hours on a computer, three scenes and the 你好缪斯 switch on a phone" width="100%">
  </picture>
</p>

- **You decide what it can do**: independent permissions, and one tap on 仅只读 (read only) lets it look without touching
- **Quiet hours** run from 23:00 to 07:00 by default. Phone cards appear silently on a lit display. A dark display saves the card and stays asleep. Alarms and urgent messages still ring.
- **Asks before deleting**: it must check with you before removing a batch of alarms, messages and the like
- **Storage** defaults to the display. To expand it, [authorize one local NAS folder](docs/USER_GUIDE_EN.md#muse-storage) under Muse → 存储空间. Each display has independent settings. Muse can read, overwrite and delete files in the authorized folder.

### Turn a notice into a checklist

In the Muse app, choose a paired display, attach a photo or PDF and ask Muse to send it to the smart inbox and extract the meeting time and things to bring. On the display, open **Muse → 家庭助手 → 收件箱**, review the details and tap **加入任务**. This works without a NAS.

- [Send pictures, files and choice buttons](docs/USER_GUIDE_EN.md#send-cards-from-the-muse-app) or use the [smart inbox](docs/USER_GUIDE_EN.md#smart-file-inbox) to archive a notice and extract its text.
- The [family assistant](docs/USER_GUIDE_EN.md#muse-family-assistant) lets you pin tasks, search a private library and opt into briefings at 08:00 and 21:00.
- Select the optional [Muse desktop](docs/USER_GUIDE_EN.md#muse-desktop-screensaver) to show progress and household notes. Your current screensaver stays selected until you change it.
- [Check the SDK and connection history](docs/USER_GUIDE_EN.md#muse-upgrades-and-reconnection) from the admin page. Upgrades preserve pairing and storage settings.

### Turn it on in four steps

1. In the web admin, switch on 「Muse 云电脑助手」 under **设置 → 功能插件** (Settings → Plugins)
2. Open **设置 → 设备与系统 → 维护与更新** (Settings → Device & System → Maintenance & Updates) and tap **「一键安装 Muse SDK」** in the unified Environment Check & Component Install Center (fill in the shared HTTP proxy if needed; the device installs the SDK runtime, isolated account, and local storage quota with live step progress)
3. Create an SDK token on the [Muse website](https://gadgets.muse.ai/settings/sdk-tokens), paste and save it, then tap 开启蓝牙配对 (start Bluetooth pairing)
4. In the Muse app on your phone, turn on **Allow community devices** under **Settings → Devices → Developer mode**, then use **Add Device** to add 「MuseGadget」

When the admin shows 已连上 Muse 云电脑 (connected), you are done. To use "你好缪斯", switch it on under 总览与场景 (Overview and scenes); it does not take a custom wake word slot.

<sub>Muse is a Meta service and needs your own Muse account. This project connects through Muse's official Gadget SDK and is not affiliated with Meta.</sub>

## More features

Even without Muse, it is a capable home display:

- **Works on its own**: wake words and speech recognition run on the device, so no extra computer is needed
- **Can be free to run**: all it needs is one LLM API key, and Zhipu's `glm-4-flash` costs nothing
- **Your data stays home**: chats, messages and keys are stored on the device, and the admin page opens only from your home network by default
- **Easy to update**: install new versions with one tap on the screen; if the self-check fails, it goes back to the previous version

### Voice assistant

Say "你好小智" to chat, check the weather, play music, set alarms or control the screen.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/voice-dark.webp">
    <img src="docs/images/voice-light.webp" alt="Voice assistant: a weather card appears at the top of the screen with the answer" width="100%">
  </picture>
</p>

- Choose your own wake word and test it on the screen right away
- Questions about the time, weather and alarms are answered by the device, with no LLM and no cost

### Home screen

Time, weather, calendar, the current song and family messages, all on one page. Stand it upright and the layout turns to portrait by itself.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/home-dark.webp">
    <img src="docs/images/home-light.webp" alt="Home screen in landscape and portrait" width="100%">
  </picture>
</p>

- Switch between four desktop themes at any time: Classic, Gallery with full-screen photos, Buddy, a little character that reacts as you talk, and Spectrum, a ring of light that moves with the music. [How to switch](docs/USER_GUIDE_EN.md#switch-the-desktop-theme)

### Music

Lossless music from your NAS, QQ Music and radio in one player.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/music-dark.webp">
    <img src="docs/images/music-light.webp" alt="Music: an fnOS Music library with lyrics" width="100%">
  </picture>
</p>

- OpenSubsonic / Navidrome, fnOS Music, SMB shared folders and USB drives, all usable at the same time
- Also works as an AirPlay display and a Bluetooth speaker

### AI tutor

Take a photo of a problem. Like a teacher, it draws, asks step by step and helps the child work it out instead of giving the answer away.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/tutor-dark.webp">
    <img src="docs/images/tutor-light.webp" alt="AI tutor: drawing the height of a trapezoid on the blackboard and asking step by step" width="100%">
  </picture>
</p>

- Send homework photos by scanning a QR code, or connect a document camera that checks the page a few seconds after the pen stops
- Missed problems go into a mistake book and come back for review at the right time

### And more

- **Toolbox**: scientific calculator, English dictionary, timetable and currency converter
- **Messages and reminders**: family members leave messages on the screen from their phones; medication reminders, alarms and countdowns
- **Focus and sleep**: a focus timer with 12 ambient sounds; sleep sounds that fade out, and a screen that slowly brightens to wake you
- **World clock and screensaver**: time and weather around the world on one screen; large clock, flip clock and pure black screensavers
- **Server dashboard**: enter your Nezha v1 address and every server's load and traffic appear automatically
- **Video calls**: open a web page on your phone to call the screen at home
- **Plugin center**: switch off any feature you don't use to free up memory

Curious how it works? See [Architecture and development](docs/ARCHITECTURE_EN.md).

## Installation

> [!IMPORTANT]
> Only the Lenovo ThinkSmart View **`CD-18781Y`** is supported (2 GB RAM, 8 GB storage; the model is printed on the back or bottom). The ThinkSmart View Plus and other models will not work.

Find your situation first:

- **Factory system**: follow the [full installation guide](docs/INSTALL_EN.md) to flash Ubuntu 24.04 from a computer (about 15 minutes), then run the commands below
- **Already on [`thinksmart-ubuntu-image`](https://github.com/justhalfbit/thinksmart-ubuntu-image)**: run the commands below (2–3 minutes)
- **Already running this system**: on the screen, tap **设置 → 系统 → 检查更新 → 立即更新** (Settings → System → Check for updates → Update now, 1–2 minutes). On v1.1.0 or earlier, first run the one-line command in the [v1.2.0 notes](https://github.com/fubin0478/thinksmart-view/releases/tag/v1.2.0)

Log in to the device over SSH and run:

```bash
git clone https://github.com/fubin0478/thinksmart-view.git
cd thinksmart-view
bash device/install.sh --check          # Check only, changes nothing
sudo bash device/install.sh --apply     # Install everything
sudo reboot                             # Restart to finish
```

After the restart, open `http://<device-ip>:18091/admin/` on a phone or computer:

1. Sign in with **`admin`** / **`admin`** and change the password right away
2. Add one API key under **设置 → 大模型** (Settings → LLM)
3. Say "你好小智" to the screen
4. To use Muse, follow the [four steps](#turn-it-on-in-four-steps) above
5. All runtime dependencies and optional components are managed in one place under **设置 → 设备与系统 → 维护与更新** (Environment Check & Component Install Center): run a full environment check and use the three dedicated one-click installers for system dependencies, Clash / Mihomo, and Muse SDK with live step-by-step progress

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/web-admin-dark.webp">
    <img src="docs/images/web-admin-light.webp" alt="Web admin: the LLM settings page on a computer and a phone" width="100%">
  </picture>
</p>

The device IP is shown under **设置 → 系统** (Settings → System). For what weather, music and the tutor need, see the [setup guide](docs/USER_GUIDE_EN.md).

> [!TIP]
> Connect document cameras and USB drives through a **USB hub with its own power supply**. The port on the device cannot power them reliably.

## Documentation

- [Full installation guide](docs/INSTALL_EN.md): back up the factory firmware, flash Ubuntu, install offline, move to a new unit
- [Setup guide](docs/USER_GUIDE_EN.md): which accounts you need, choosing an LLM, music libraries and wake words
- [Architecture and development](docs/ARCHITECTURE_EN.md): system diagram, repository layout, technical details and common commands
- [Releases](https://github.com/fubin0478/thinksmart-view/releases): what changed in each version

## FAQ

<details>
<summary><b>Does it work without Muse?</b></summary>

Yes. Muse is an optional plugin and is off by default; while it is off it uses no memory, and everything else works as usual.

</details>

<details>
<summary><b>Will "你好小智" and "你好缪斯" get mixed up?</b></summary>

No. The two wake words are handled separately: "你好小智" goes to the LLM you chose and answers right away; "你好缪斯" goes straight to Muse. "你好缪斯" comes on top and does not take one of the 2 active wake word slots.

</details>

<details>
<summary><b>Does it work without a Mac? What does it cost per month?</b></summary>

Yes, with every feature. A Mac is optional and only used for local voice cloning and local image understanding.

You only need one LLM API key. Zhipu's `glm-4-flash` and `glm-4v-flash` are free; with DeepSeek or Qwen, a typical home spends about ¥1–5 ($0.2–$1) per month.

</details>

<details>
<summary><b>Will an update overwrite my settings or chat history?</b></summary>

No. Wi-Fi, API keys, passwords, wake words, alarms, music logins, the Muse token and pairing, and chat history are protected and are never overwritten or deleted. If the new version fails its self-check, the device returns to the previous one.

</details>

<details>
<summary><b>What are the rules for custom wake words?</b></summary>

- 4–5 common Simplified Chinese characters; no letters, digits or punctuation
- No single repeated character and no everyday phrases, because they would wake the device by accident
- Tap a character with several readings to change its tone
- Save up to 5, with 2 active at a time

These limits keep it responsive without false wake-ups on a device with 2 GB of memory.

</details>

<details>
<summary><b>Can a wrong DNS or proxy setting lock me out?</b></summary>

No. You can test before saving, and if the network stops working after a change, the old settings come back automatically. Addresses on your home network never go through the proxy.

</details>

<details>
<summary><b>Why does my document camera or USB drive disconnect?</b></summary>

The USB-C port on the device supplies little power, not enough for a camera with a light or a fast USB drive. Use a USB hub with its own 5V or PD power supply.

</details>

<details>
<summary><b>My iPhone can't find the device, or mirroring stays black. What now?</b></summary>

The AirPlay switch is under Settings → Sound on the screen, and on the Device page of the admin site. Since 1.2.1 it is no longer in the plugin center.

- The device is not in the list: turn the switch on, and put the phone and the device on the same Wi-Fi (not a guest network).
- Mirroring stays black: since iOS 27, some iPhones want a receiver that supports H.265. The device notices this and switches by itself; tap Screen Mirroring on the phone once more.

</details>

## Privacy and security

- **No passwords or keys in this repository**: they are created and stored only on your device
- **Sign-in is required and remote access is off by default**: calls, the tutor and the admin page share one admin account; access from outside your home is refused until you turn it on, and changing the password signs everyone out
- **What leaves the device**: by default, speech is recognized on the device; the text of a conversation goes to the LLM you chose, and replies are spoken by Microsoft EdgeTTS
- **What Muse can reach**: what you say to Muse and the tasks you give it go to Muse's cloud; it can operate the screen only through the permissions you switch on, and cannot reach other devices on your home network

## Credits and license

- **Upstream projects**: [`justhalfbit/thinksmart-ubuntu-image`](https://github.com/justhalfbit/thinksmart-ubuntu-image), [`rickx/ubuntu-thinksmart`](https://github.com/rickx/ubuntu-thinksmart), [`xiaozhi-esp32-server`](https://github.com/xinnan-tech/xiaozhi-esp32-server), [`Sherpa-ONNX`](https://github.com/k2-fsa/sherpa-onnx), [`UxPlay`](https://github.com/FDH2/UxPlay)
- **Contributors**: [swizardlv](https://github.com/swizardlv) wrote the first versions of the world clock, fnOS Music and SMB support; [linysky](https://github.com/linysky) found and fixed problems in the plugin center and online updates; [khao1110](https://github.com/khao1110) sent many useful suggestions and tracked down why the screen sometimes went black for a moment; [fly2fire](https://github.com/fly2fire) wrote the first version of Immich album support
- **License**: [GPL-3.0](LICENSE). Drivers and low-level components in [`device/prebuilt/arm64/`](device/prebuilt/arm64/) keep their upstream licenses, see the [notes](device/prebuilt/arm64/README.md)

If you find this useful, a star is welcome. For problems, please open an [issue](https://github.com/fubin0478/thinksmart-view/issues).
