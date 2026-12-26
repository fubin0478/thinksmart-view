<p align="center">
  <img src="docs/images/cover-v2.webp" alt="ThinkSmart View 2.0 poster: the Lenovo display on a wooden desk next to a Xiaomi Bluetooth remote and headphones, captioned 「新增小米蓝牙语音遥控器支持」 (now works with Xiaomi Bluetooth voice remotes)" width="100%">
</p>

<h1 align="center">ThinkSmart View</h1>

<p align="center">
  <b>Turn a spare Lenovo ThinkSmart View into an AI voice display for your home</b><br>
  Wireless mic · Meta Muse integration · Theme store · Voice assistant · Lossless music · AI tutor · Financial markets
</p>

<p align="center">
  <a href="https://github.com/fubin0478/thinksmart-view/releases/latest"><img src="https://img.shields.io/github/v/release/fubin0478/thinksmart-view?display_name=tag&label=Release&color=0b7470" alt="Latest release"></a>
  <a href="#installation"><img src="https://img.shields.io/badge/Hardware-CD--18781Y-2a2d31" alt="Hardware CD-18781Y"></a>
  <a href="https://github.com/justhalfbit/thinksmart-ubuntu-image"><img src="https://img.shields.io/badge/Ubuntu-24.04%20ARM64-E95420" alt="Ubuntu 24.04 ARM64"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-blue" alt="GPL-3.0"></a>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <b>English</b><br>
  <a href="#wireless-mic">Wireless mic</a>&nbsp;· <a href="#muse-integration">Muse integration</a>&nbsp;· <a href="#theme-store">Theme store</a>&nbsp;· <a href="#more-features">More features</a>&nbsp;· <a href="#installation">Installation</a>&nbsp;· <a href="docs/USER_GUIDE_EN.md">Setup guide</a>&nbsp;· <a href="https://github.com/fubin0478/thinksmart-view/releases">Releases</a>&nbsp;· <a href="#faq">FAQ</a>
</p>

The ThinkSmart View was built as an office meeting display. With this system it becomes a standalone home screen you can talk to or tap, in landscape or portrait. The interface and the voice assistants are in Chinese.

## Wireless mic

Pick up a Xiaomi Bluetooth remote, hold the voice key and talk, and let go to send. No wake word, and no need to walk over to the screen.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/remote-mic-dark.webp">
    <img src="docs/images/remote-mic-light.webp" alt="The wireless mic page in the web admin: the remote is connected at 88% battery, with a model picker and separate single, double and long presses; clicking a key on the picture changes what it does, on a computer and a phone" width="100%">
  </picture>
</p>

- **Hold to talk**: the voice key goes to Xiaozhi by default. Give it to Muse instead, or set another key to 「下一句用 Muse」 (next sentence to Muse)
- **One remote for the whole screen**: TV opens music, Up and Down change tracks, Left and Right skip 10 seconds, OK plays or pauses, the volume keys set the volume, Home goes home, Menu opens Muse and Power turns the screen on or off
- **Change any key**: each of the three models has its own profile. Assign single, double and long presses to regular buttons, then use 「测试按键」 (test keys) to check the layout

### Connect in three steps

1. Open 「无线麦」 (wireless mic) in the web admin and turn on the switch at the top right
2. Hold the remote near the screen, hold Home + Menu on Xiaomi or Home + Back on Chromecast, then click 「搜索遥控器」 (search for remotes)
3. Click your remote in the results and confirm. When it shows 「已连接」 (connected), you are done

<sub>The Xiaomi Bluetooth Remote 2 Pro (RC003) has been tested on the Lenovo display. Support for the standard Xiaomi Remote 2 (RC001) and Google Chromecast Voice Remote is experimental. Both still need testing with physical remotes. Pairing may disconnect the remote from your TV or computer. The wireless mic is off by default and does not save recordings. It does not record while the hardware mic switch is off or during a call. [More details](docs/USER_GUIDE_EN.md#wireless-mic-and-xiaomi-remote)</sub>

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

### Talk to Muse with the remote

With the [wireless mic](#wireless-mic), you can hand things to Muse from the sofa:

- In the web admin, set the remote's voice key to 「按住说话 · Muse」 (hold to talk · Muse)
- Press Menu to open the Muse page, then hold the voice key and talk. What you say becomes a draft first
- Left and Right move the cursor, Back deletes one character and OK sends it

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
    <img src="docs/images/muse-admin-light.webp" alt="The Muse page in the web admin: permission switches in groups on a computer, three scenes and the 你好缪斯 switch on a phone" width="100%">
  </picture>
</p>

- **You decide what it can do**: independent permissions, and one tap on **只许看，不许改** (look, don't change) lets it look without touching
- **Quiet hours**: 23:00 to 07:00 by default. Cards from the phone appear silently on a lit display; a dark display just saves them and stays asleep. Alarms and urgent messages still ring
- **Asks before deleting**: it must check with you before removing a batch of alarms, messages and the like
- **Storage**: on the display by default. For more space, [authorize one NAS folder](docs/USER_GUIDE_EN.md#muse-storage) under Muse 云电脑 → 家庭与文件 (Family and files). Each display is set up on its own, and Muse can read, overwrite and delete files in that folder

### Turn a notice into a checklist

In the Muse app on your phone, choose this display, attach a photo or PDF of the notice and tell Muse to send it to the smart inbox, pull out the meeting time and the things to bring, and wait for you to check. At home, open **Muse → 家庭助手 → 收件箱** (Muse → family assistant → inbox) on the screen, check the details and tap 「加入任务」 (add as task). No NAS needed.

- **Cards for the family to choose from**: pictures, files and buttons can all be [sent to the screen](docs/USER_GUIDE_EN.md#send-cards-from-the-muse-app); one tap sends the answer back to your phone
- **Notices filed for you**: the [smart inbox](docs/USER_GUIDE_EN.md#smart-file-inbox) keeps the original and pulls out the time, place and things to bring
- **Tasks and briefings**: the [family assistant](docs/USER_GUIDE_EN.md#muse-family-assistant) pins tasks, searches your private files and can send briefings at 08:00 and 21:00
- **Tasks on the screensaver**: choose [Muse desktop](docs/USER_GUIDE_EN.md#muse-desktop-screensaver) as the screensaver style to see task progress and family notes; otherwise your current screensaver stays

Upgrades keep Muse's pairing and storage settings. If it won't connect, check the disconnect history under [connection and pairing](docs/USER_GUIDE_EN.md#muse-upgrades-and-reconnection).

### Turn it on in four steps

1. In the web admin, switch on 「Muse 云电脑」 under **设置 → 功能开关** (Settings → Features)
2. Open **设置 → 系统更新** (Settings → Updates), find 「Muse 云电脑」 under **组件** (Components), tap **安装** (Install) and wait for the progress bar to finish. If you need a proxy, fill in **安装时走代理** (install through a proxy) at the bottom of that page first
3. Create an SDK token on the [Muse website](https://gadgets.muse.ai/settings/sdk-tokens), paste and save it, then tap 开启蓝牙配对 (start Bluetooth pairing)
4. In the Muse app on your phone, turn on **Allow community devices** under **Settings → Devices → Developer mode**, then use **Add Device** to add 「MuseGadget」

When 状态 (Status) shows 已连上 (connected), you are done. To use "你好缪斯", switch it on on the same page; it does not take a custom wake word slot.

<sub>Muse is a Meta service and needs your own Muse account. This project connects through Muse's official Gadget SDK and is not affiliated with Meta.</sub>

## Theme store

Five desktop themes. Switch with one click in the 「主题商店」 (theme store) of the web admin; it takes a few seconds and needs no restart. This one is Vista:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/vista-dark.webp">
    <img src="docs/images/vista-light.webp" alt="The Vista theme: a lake and distant mountains at dawn in landscape, snowy peaks on a sunny day in portrait, with a large clock, weather, countdowns, a message, music and the dock on top of the scenery" width="100%">
  </picture>
</p>

- **Classic**: time, weather, calendar, music and the dock on one page
- **Vista**: a quiet landscape photo fills the screen and changes with the weather and the time of day. The weather, music, tutor and settings pages take on the same look
- **Gallery**: photos fill the screen, and a tap brings up the calendar, music and dock. With no photos, it shows scenery that follows the weather
- **Buddy**: a little animated ball called 「球球」 (Qiuqiu) opens its eyes wide to listen when you call Xiaozhi and moves its mouth as it answers
- **Spectrum**: a ring of light that moves with the song. Tap the ring for full-screen listening, swipe left or right to change songs, and up or down for volume

Before you switch, you can look at landscape, portrait, dark and light versions:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/theme-store-dark.webp">
    <img src="docs/images/theme-store-light.webp" alt="The theme store in the web admin: Classic, Vista and Gallery in landscape and portrait on a computer, and the Vista page with its 换上这个主题 (use this theme) button on a phone" width="100%">
  </picture>
</p>

You can reorder the dock icons and turn off the ones you don't use. All five themes share one dock, so switching themes keeps your layout. [More details](docs/USER_GUIDE_EN.md#switch-the-desktop-theme)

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
- Three sensitivity levels: 「默认」 (default) for everyday use, 「防误醒」 (fewer false wake-ups) if the TV is often on, and 「高灵敏」 (high) for calling from far away or in a soft voice
- Questions about the time, weather and alarms are answered by the device, with no LLM and no cost

### Home screen

Time, weather, calendar, the current song and family messages, all on one page. Stand it upright and the layout turns to portrait by itself.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/home-dark.webp">
    <img src="docs/images/home-light.webp" alt="Home screen in landscape and portrait" width="100%">
  </picture>
</p>

- Want a different look? The [theme store](#theme-store) also has Vista, Gallery, Buddy and Spectrum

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

### Financial markets

Mainland China, Hong Kong and US stocks, futures, gold and exchange rates on one screen, refreshed as often as about every 3 seconds during trading hours.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/market-dark.webp">
    <img src="docs/images/market-light.webp" alt="Financial markets: in landscape, today's chart of the Shanghai Composite with the watchlist beside it; in portrait, the overview page with major indexes, rising and falling stocks, turnover and industries" width="100%">
  </picture>
</p>

- Keep up to 64 items in your watchlist and add them by name, pinyin initials or code; the overview page also shows rising and falling stocks, turnover and industries
- If one data source fails, the next one takes over by itself; it can also be a screensaver that shows charts while the screen is idle
- Off by default; turn it on under **设置 → 功能开关** (Settings → Features) in the web admin. Quotes can be delayed and are for reference only, not investment advice. [More details](docs/USER_GUIDE_EN.md#financial-markets)

### And more

- **Toolbox**: scientific calculator, English dictionary, timetable and currency converter
- **Messages and reminders**: family members leave messages on the screen from their phones; medication reminders, alarms and countdowns
- **Focus and sleep**: a focus timer with 12 ambient sounds; sleep sounds that fade out, and a screen that slowly brightens to wake you
- **World clock and screensaver**: time and weather around the world on one screen; large clock, flip clock and pure black screensavers
- **Photo frame**: upload photos in the web admin or follow an Immich album; pick it as the screensaver to show them while the screen is idle
- **Server dashboard**: track load and traffic with Nezha or service uptime, latency and certificate expiry with Uptime Kuma. Enable either source or swipe between both
- **Video calls**: open a web page on your phone to call the screen at home
- **Feature switches**: switch off any feature you don't use to free up memory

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
5. To talk through a Xiaomi remote, follow the [three steps](#connect-in-three-steps) above
6. If a component is missing, open **设置 → 系统更新** (Settings → Updates) and look at **组件** (Components): tap **补齐** (Fix) for missing system packages, or **安装** (Install) for Clash, Muse or the offline camera model

Not sure where an option is? Search at the top of **设置** (Settings) in the web admin with everyday Chinese words, such as 「叫不醒」 (it doesn't wake up) or 「太亮」 (too bright):

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/web-admin-dark.webp">
    <img src="docs/images/web-admin-light.webp" alt="Settings in the web admin: on a computer, a search for 「叫不醒」 (it doesn't wake up) leads straight to the three wake sensitivity levels; on a phone, a search for 「音乐」 (music) lists every related option" width="100%">
  </picture>
</p>

The device IP is shown under **设置 → 系统** (Settings → System). For what weather, music and the tutor need, see the [setup guide](docs/USER_GUIDE_EN.md).

> [!TIP]
> Connect document cameras and USB drives through a **USB hub with its own power supply**. The port on the device cannot power them reliably.

## Documentation

- [Full installation guide](docs/INSTALL_EN.md): back up the factory firmware, flash Ubuntu, install offline, move to a new unit
- [Setup guide](docs/USER_GUIDE_EN.md): which accounts you need, and how to set up the LLM, wake words, music libraries, the wireless mic and Muse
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
<summary><b>Does it work without a Xiaomi remote?</b></summary>

Yes. The wireless mic is optional and off by default. Without it, touch and wake words work as usual.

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
<summary><b>It doesn't hear the wake word, or it wakes up by itself. What can I do?</b></summary>

First check that the microphone switch on the device is not off. Then change the **灵敏度** (sensitivity) under **设置 → 小智** (Settings → Voice assistant) on the screen, or under **设置 → 唤醒与对话** (Settings → Wake word and conversation) in the web admin:

- It doesn't hear you from far away or in a soft voice: choose **高灵敏** (high)
- The TV is often on and it wakes up by itself: choose **防误醒** (fewer false wake-ups)
- Otherwise, keep **默认** (default)

Then tap **试喊检测** (trial test) on the screen and call it within 18 seconds to see how well it works.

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
<summary><b>My iPhone can't find the device, or mirroring is black or stretched. What now?</b></summary>

The AirPlay switch is under Settings → Sound on the screen, and under **设置 → 屏幕与声音** (Settings → Screen and sound) in the web admin. Since 1.2.1 it is no longer one of the feature switches.

- The device is not in the list: turn the switch on, and put the phone and the device on the same Wi-Fi (not a guest network).
- Mirroring stays black: since iOS 27, some iPhones want a receiver that supports H.265. The device notices this and switches by itself; tap Screen Mirroring on the phone once more.
- Landscape mirroring looks stretched: this is fixed in v2.0, so update to the latest version.
- Mirroring a Mac moves its sound to the device too: on the Mac, choose the Mac's speakers again under Control Center → Sound. The picture keeps mirroring.

</details>

## Privacy and security

- **No passwords or keys in this repository**: they are created and stored only on your device
- **Sign-in is required and remote access is off by default**: calls, the tutor and the admin page share one admin account; access from outside your home is refused until you turn it on, and changing the password signs everyone out
- **What leaves the device**: by default, speech is recognized on the device; the text of a conversation goes to the LLM you chose, and replies are spoken by Microsoft EdgeTTS
- **The wireless mic only listens after you press the voice key**: recordings are not saved, and speech goes to the speech service you set up
- **What Muse can reach**: what you say to Muse and the tasks you give it go to Muse's cloud; it can operate the screen only through the permissions you switch on, and cannot reach other devices on your home network

## Credits and license

- **Upstream projects**: [`justhalfbit/thinksmart-ubuntu-image`](https://github.com/justhalfbit/thinksmart-ubuntu-image), [`rickx/ubuntu-thinksmart`](https://github.com/rickx/ubuntu-thinksmart), [`xiaozhi-esp32-server`](https://github.com/xinnan-tech/xiaozhi-esp32-server), [`Sherpa-ONNX`](https://github.com/k2-fsa/sherpa-onnx), [`UxPlay`](https://github.com/FDH2/UxPlay)
- **Contributors**: [swizardlv](https://github.com/swizardlv) wrote the first versions of the world clock, fnOS Music and SMB support; [linysky](https://github.com/linysky) found and fixed problems in the plugin center and online updates; [khao1110](https://github.com/khao1110) sent many useful suggestions and tracked down why the screen sometimes went black for a moment; [fly2fire](https://github.com/fly2fire) wrote the first version of Immich album support; [morecrazyang](https://github.com/morecrazyang) found several problems with Wi-Fi on the screen, Muse calls and Mac mirroring, and showed how to fix them
- **Ideas and bug reports**: [thejimkeen](https://github.com/thejimkeen) suggested Uptime Kuma support and the market dashboard; [wenxin1221-design](https://github.com/wenxin1221-design) suggested collapsing long model lists and noticed that answers did not appear when speech failed; [irol765](https://github.com/irol765) noticed the dark edges in the photo frame screensaver; [wanjq1991](https://github.com/wanjq1991) suggested a record of what lights the screen and found out why the Wi-Fi list was incomplete
- **License**: [GPL-3.0](LICENSE). Drivers and low-level components in [`device/prebuilt/arm64/`](device/prebuilt/arm64/) keep their upstream licenses, see the [notes](device/prebuilt/arm64/README.md)

If you find this useful, a star is welcome. For problems, please open an [issue](https://github.com/fubin0478/thinksmart-view/issues).

<sub>Screenshots show the real interface with made-up conversations, names, songs and servers; the market data is from after the close on December 25, 2026. The photos in the Vista pictures are by Michal Klajban, Isiwal and Roy Egloff (CC BY-SA 4.0) and Kenny Muir (CC BY 2.0), cropped and adjusted in brightness, and stay under their original licenses ([sources](device/home/web/vista/CREDITS.md)).</sub>
