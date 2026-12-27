# Setup guide

[Back to the overview](../README_EN.md) · [简体中文](USER_GUIDE.md) · **English** · [Full installation guide](INSTALL_EN.md) · [Architecture and development](ARCHITECTURE_EN.md)

Most features work right after the installation. This page covers the accounts you still need, where each setting is, and how to choose an LLM. The interface is in Chinese, so menu names are given in Chinese with a translation.

- **Getting started**: [What you need](#what-you-need) · [First visit to the web admin](#first-visit-to-the-web-admin) · [Choosing an LLM](#choosing-an-llm) · [Settings on the screen](#settings-on-the-screen)
- **Everyday features**: [Switch the desktop theme](#switch-the-desktop-theme) · [Financial markets](#financial-markets) · [Your own wake word](#your-own-wake-word) · [Wireless mic and Xiaomi remote](#wireless-mic-and-xiaomi-remote) · [Connecting your music library](#connecting-your-music-library) · [What to say for music and stories](#what-to-say-for-music-and-stories) · [Alarms, reminders and small tools](#alarms-reminders-and-small-tools) · [Using an Immich album as a screensaver](#using-an-immich-album-as-a-screensaver) · [AI tutor and document camera](#ai-tutor-and-document-camera)
- **Muse integration**: [Family assistant](#muse-family-assistant) · [Smart file inbox](#smart-file-inbox) · [Send cards from the Muse app](#send-cards-from-the-muse-app) · [Desktop screensaver](#muse-desktop-screensaver) · [Storage](#muse-storage) · [Upgrades and reconnection](#muse-upgrades-and-reconnection)
- **Maintenance**: [Updates, backups and a new device](#updates-backups-and-a-new-device) · [Optional: Mac companion](#optional-mac-companion)

## What you need

**Required**

- **One LLM API key** for conversations and screen control. Zhipu, DeepSeek, Qwen, Doubao, Kimi, OpenAI, Claude, Gemini and others work. Zhipu's `glm-4-flash` is free; with DeepSeek or Qwen, a typical home spends about ¥1–5 ($0.2–$1) per month

**Recommended**

- **Optional QWeather API Host with JWT or API Key** ([developer console](https://dev.qweather.com/)). Use your own project with Weather v1 current, hourly and daily forecasts enabled.
- **A model that understands images** for the photo tutor. Qwen's `qwen-vl-plus` is very cheap and Zhipu's `glm-4v-flash` is free. If you leave this empty, the tutor uses the conversation LLM

**If you want these features**

- **Muse integration**: your own Muse account, a phone with the Muse app, and an SDK token from the Muse website
- **Wireless mic**: a Xiaomi Bluetooth Remote 2 Pro; the standard Remote 2 and the Chromecast Voice Remote have experimental support
- **Your own music library**: address and account for OpenSubsonic / Navidrome, fnOS Music or an SMB shared folder
- **QQ Music**: scan the QR code on the music page with QQ or WeChat; a VIP account plays lossless music
- **Server dashboard**: a Nezha dashboard (V1 or later), an Uptime Kuma status page or metrics endpoint, or both services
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
3. Under **设置 → 天气** (Settings → Weather), select your city. Add QWeather credentials for official alerts where available.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/web-admin-dark.webp">
    <img src="images/web-admin-light.webp" alt="Settings in the web admin: on a computer, a search for 「叫不醒」 (it doesn't wake up) leads straight to the three wake sensitivity levels; on a phone, a search for 「音乐」 (music) lists every related option" width="100%">
  </picture>
</p>

Can't find an option? Type everyday words into the search box at the top of 设置 (Settings), such as 「叫不醒」 (it doesn't wake up) or 「太亮」 (too bright), and tap a result to go straight there. The search understands Chinese.

By default the web admin opens only from your home network, and access from outside is refused. You can turn on remote access in the web admin if you really need it.

> [!TIP]
> Forgot the password? Reset it on the device: `printf 'admin:NEW_PASSWORD\n' | sudo /usr/local/sbin/thinksmart-set-admin-password`

## Choosing an LLM

**Everyday conversations**: choose a fast model such as `qwen-flash`, `glm-4-flash` or `deepseek-chat`. Avoid models that think for a long time, or you will wait after every sentence.

Not sure what a model is called? Press **拉取可用模型** (fetch available models) to list what the provider offers right now, and click a name to fill it in. Long lists have a search box. Models that cannot chat, such as speech and image models, stay hidden until you press **显示** (show).

**The AI tutor** can use three different models, set under **设置 → 拍照讲题** (Settings → Photo tutor) in the card **讲题用的模型**:

- **平时用** (everyday photo questions): a model that understands images, such as `qwen-vl-max`, `qwen-vl-plus`, `glm-4v-flash` or `gpt-4o`
- **难题用** (hard problems): for example `deepseek-reasoner` or `qwen3-max`
- **前两个不通时用** (takes over when the other two fail): preferably from another provider

All three can stay empty: the tutor then follows the model Xiaozhi uses. For a local or slower model, choose a longer time under **拍题后最多等多久** (longest wait) in the same place.

## Settings on the screen

Tap **设置** (Settings) at the bottom right of the home screen, or say "打开网络设置" (open network settings). There are 10 sections, and you don't need a computer for any of them.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/settings-voice-network-dark.webp">
    <img src="images/settings-voice-network-light.webp" alt="Settings: the XiaoZhi and network sections" width="100%">
  </picture>
</p>

- **显示** (Display): brightness, light or dark mode, orientation, screensaver and automatic screen-off
- **声音** (Sound): volume, Bluetooth speaker and AirPlay. See the optional [AirPlay 2 audio-only receiver](AIRPLAY_SPEAKER.md).
- **网络** (Network): join Wi-Fi, change DNS or set a proxy. Test before saving; a wrong setting is undone automatically. The address and QR code of the web admin are at the bottom
- **小智, 对话** (Voice assistant, Conversation): LLM, wake words, sensitivity, voices and follow-up questions
- **天气** (Weather): search cities in Pinyin or Chinese, with up to 8 favorites
  - No key is required. The device first tries [Open-Meteo](https://open-meteo.com/), then [MET Norway](https://api.met.no/weatherapi/locationforecast/2.0/documentation), then [7Timer! CIVIL](https://www.7timer.info/doc.php?lang=en). If configured, QWeather has priority. The device switches automatically when core weather requests fail or the local allowance runs out and resumes using QWeather when it recovers.
  - The weather page names the source. MET Norway provides hourly model forecasts. 7Timer! provides three-hour periods. Neither supplies official QWeather alerts or minute-by-minute precipitation. Air quality is estimated from [CAMS ENSEMBLE data via Open-Meteo](https://open-meteo.com/en/docs/air-quality-api) when available. The device shows lifestyle suggestions only when the required measurements are available. The voice assistant skips a dry forecast if precipitation data are missing. During an outage, check the timestamp on the last result cached for that city. The screen hides expired forecasts, sun times and daily indices according to the city's local date.
  - The main city checks observations and alerts every 15 minutes. Where available, the two-hour precipitation chart refreshes every 10 minutes. Other cities refresh their tab temperatures hourly. Opening a city loads its details and reuses fresh observations for up to 15 minutes. When a favorite becomes the main city, its forecast keeps the original update time and the precipitation chart switches to the new location.
  - The display processes QWeather alerts and cancellations even if the current observation fails. If the alert service is down, alerts disappear at expiry or after six hours, whichever comes first.
  - If the last update was more than 30 minutes ago, the home screen shows 待更新 (update pending) and the voice assistant reports the age of the data. World Clock and Tides label model forecasts. Tides updates the tide table and coastal weather independently so either can stay visible when the other is unavailable.
  - The home service limits basic QWeather requests to 700 per device per day, including searches, retries and manual refreshes. Successful city searches are cached in memory for five minutes. Over 31 days, two displays sharing an account can make up to 43,400 requests in total, and three can make up to 65,100. Check the account total in the QWeather console. Credential tests, tides and other applications count separately.
  - The device sends the selected coordinates to weather services and may send city names to search providers. It saves coordinates and time zones locally for selected cities, including older configurations that only store names. For cities confirmed by QWeather, it also stores the city ID, name, region and confirmation time. After a restart, it can skip a lookup if the selection still matches a record confirmed within the last seven days. Public providers can use saved coordinates during a lookup outage. Removing a city clears its record. QWeather credentials are never sent to public providers. Review the [Open-Meteo non-commercial terms](https://open-meteo.com/en/terms) and [MET Norway terms](https://api.met.no/doc/TermsOfService). Open-Meteo and MET Norway data are credited under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The device translates weather symbols, converts units and groups forecasts by local date.
- **音乐** (Music): quality, play order and your own libraries
- **学习** (Study): dictation and the tutor
- **插件** (Plugins): one switch per feature, with the memory used by each service
- **系统** (System): updates, device status, restart and shutdown

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/settings-display-dark.webp">
    <img src="images/settings-display-light.webp" alt="Display settings: the screensaver and automatic screen-off each have their own switch, idle time and time window" width="100%">
  </picture>
</p>

Up to six screensaver styles are available, depending on which plugins are enabled.

- **大时钟** (large clock) and **翻页时钟** (flip clock) default to the lowest visible brightness.
- **电子相框** (photo frame) follows system brightness by default.
- **[行情看板](#financial-markets)** shows your watchlist and can rotate through the charts. Each round ends with the market overview.
- **[Muse 桌面](#muse-desktop-screensaver)** (Muse desktop): tasks and a family note
- **纯黑** (pure black) displays a black picture with the backlight on.

Go to **设置 → 显示** (Settings → Display) on the device or **设置 → 屏幕与声音** (Settings → Screen and sound) in the web admin. The screensaver and automatic screen-off each have their own switch, idle delay and optional schedule. With scheduling off, an enabled rule applies all day. Turning a rule off preserves your selections. Screensaver brightness can use the style default, follow the system or use a custom level.

Both timers start at the last interaction. When both rules apply, a two-minute screensaver and a three-minute screen-off show the saver at minute two and turn off the backlight at minute three. If both are due together, the display goes straight to sleep. Music keeps playing.

To keep the screen lit by day, schedule automatic screen-off for **23:00 to 06:30**. With a three-minute delay, the screen turns off at 23:00 if already idle for three minutes, or at 23:02 if last used at 22:59. Enable **时段结束时亮屏** to restore the display in the morning, directly to the screensaver if due. A screen you turned off manually stays off.

The full-screen photo frame follows the automatic screen-off rule. To see what woke the screen, open **设置 → 屏幕与声音 → 亮屏记录** (Settings → Screen and sound → Screen record) in the web admin.

## Financial markets

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/market-dark.webp">
    <img src="images/market-light.webp" alt="Financial markets: in landscape, today's chart of the Shanghai Composite with the watchlist beside it; in portrait, the overview page with major indexes, rising and falling stocks, turnover and industries" width="100%">
  </picture>
</p>

1. In the web admin, switch on **金融行情** under **设置 → 功能开关** (Settings → Features). Its own page then appears in the menu on the left. Tap **行情** on the home screen to see the board.
2. The watchlist holds 1 to 64 instruments. Edit it in the web admin or on the screen. Landscape uses one column and portrait uses two. Swipe vertically through the list to see more than eight. Tap **默认排序** in the corner of the list to sort by the biggest gain or the biggest loss.
3. The board has three tabs in both orientations. Set the default period, colors, polling interval and optional rotation in the web admin. Tap **设为屏保** separately to make it the screensaver.

- **自选** (watchlist): tap an instrument to change the main chart. Choose intraday, five days, or daily, weekly and monthly candles, with volume below. Hold a finger on the chart to read the price at that moment. The figures above include open, previous close, range, turnover, P/E, days up or down in a row, averages and the distance from the one-year high and low. Figures the source does not provide are left out. Candles of stocks are adjusted for dividends and splits. Tap the star beside the name to add the instrument to the watchlist or take it off
- **大盘** (markets) has six pages: favorites, mainland China, Hong Kong, the US, Asia and Europe, and gold, currencies and bonds. Each lists 14 indices, companies or rates. Tap a row to see the chart. Below are breadth and turnover of the mainland market and four rankings: industries, concepts, biggest moves and most traded. Tap an industry or concept for its leading stock, or a stock for its chart
- **期货** (futures) offers 85 continuous series in eight groups: favorites, financial, energy, precious metals, base metals, ferrous metals, chemicals and agriculture. Chinese contracts use the previous settlement for the daily change. Overseas contracts use the reference price from the feed. Stock index futures show the gap to the index, and Chinese contracts show open interest and its change today. Check the price unit. Rolling to a new contract can cause a price gap

**Editing the watchlist in the web admin.** Every change is saved at once and reaches the screen within about 15 seconds.

- Type a name, pinyin initials or a code and press Enter. Mainland codes look like 600519, Hong Kong codes like 00700 and US tickers like AAPL. Paste a whole list of names or codes, separated by spaces, commas or line breaks, to add them all
- **从常用品种里挑** lists common indices, companies, currencies, metals and futures by group. Tap to add, tap again to remove
- Drag the dots on the left to reorder, use the arrow keys, or move an item to the top. **撤销** brings back a removed item
- With two screens, use **复制清单** on one and paste into the search box of the other
- **检测全部来源** checks availability, response times and timestamps

**Refresh rate.** Automatic polling during trading starts at about 3 seconds for mainland, Hong Kong and US securities and futures, 5 for crypto, 10 for Asian and European indices and spot metals, 20 for currencies and 30 for government bonds. Manual options are 3, 5, 10, 15 or 30 seconds and 1, 2 or 5 minutes. The per-market minimums still apply. Polling slows down in the screensaver and usually falls to every 5 minutes after the close. Check the quote timestamp. Faster polling cannot remove a feed delay.

**Sources.** Automatic mode asks Tencent first for mainland, Hong Kong and US securities, Eastmoney for spot metals, Sina for other global indices, futures, currencies and bonds, and Coinbase for crypto. If Sina does not answer, quotes of Chinese futures come from Eastmoney, of overseas futures from Tencent, and currencies, the dollar index and the US bond can use Tencent or Yahoo. A few instruments, such as the Chinese bond and the FTSE A50 future, only have Sina. Quotes and charts have separate fallbacks. In the market overview, the distribution of gains and losses comes from Eastmoney, which clears it at midnight. Until the market opens, the card shows the result of the last session, and charts show the last session with its date. From 9:15 shares show the price of the opening auction, and at 9:30 everything switches to the new day. Turnover and the rankings come from Tencent, with Eastmoney as the backup for industries. If one block is unavailable, only that block says so. The screen requests data while the board or screensaver is visible or when you run a check. Text typed into the search box is sent to Tencent's stock search. Look at the timestamp and labels for delayed or cached quotes, daily bars and gaps. Coverage depends on the instrument and network.

**Switching sources.** If the preferred source stays silent for a second, fails, or its prices stand still during trading hours, the next one is asked at once. Only the instruments without valid data switch, and they are marked **备用** (fallback). A source that failed rests for 15 seconds, or up to 2 minutes if it keeps failing, and is used again once it recovers. Older quotes cannot replace newer ones. The chart and price can use different sources, and cached charts are marked **缓存**. If the previous close is missing, an earlier session will not be substituted.

- After the daytime session, Au99.99 prioritizes the [Shanghai Gold Exchange close](https://www.sge.com.cn/sjzx/quotation_daily_new) until evening trading starts.
- The [Gold API](https://gold-api.com/faqs) fallback provides spot gold and silver prices in USD per troy ounce. It has no previous close of its own, so the change is calculated from the one another source has given for the same day. **仅现价** means no source has given one yet, and the change is left blank.
- BTC and ETH use [Coinbase trades](https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-ticker) and a UTC daily boundary. The board displays a dated daily bar if the latest trade cannot be matched to that session. Yahoo and Coinbase use the screen's existing proxy settings.

To prioritize Hithink for mainland equity and index snapshots, set an admin password first. Use a secure connection to enter your own [Financial-API](https://github.com/Hithink-Tech-Org/Financial-API/blob/main/README.md) key and select **同花顺**. The key is stored on this screen. Automatic mode stops using it. Select the delete option and save to remove it.

## Server monitoring

Go to **Settings → Server monitoring** in the web admin. Existing installations keep Nezha and send no requests to Kuma. Choosing Kuma alone pauses Nezha without deleting its settings. With both enabled, tap 服务 or swipe horizontally to switch from the Nezha view.

### Nezha

- Use Nezha V1 or later. Enter only the front part of the address, such as `https://nezha.example.org`. Tap **测试** (Test), check the server count, then save. The display connects shortly after
- The dashboard must allow guests, and the servers you want to see must not be hidden from guests. If a reverse proxy sits in front of it, let WebSocket connections through
- Prices, expiry dates and traffic plans come from the [public note](https://nezha.wiki/en_US/guide/servers.html) of each server. Servers marked as auto-renewing raise no alarm before they renew
- When a server stops reporting, its card turns red at once. The alert and the outage record follow after a full minute. When most servers go silent together, the dashboard is the likely cause, so the display says 没有上报 (no reports) and records no separate outages

### Uptime Kuma

- For a **public status page**, enter the full URL, such as `https://kuma.example.org/status/home`. Include the status slug even for a custom domain. Only monitors published on that page are shown.
- For **metrics**, enter the HTTPS site URL and a Kuma API key. The display reads `/metrics` directly. Creating the first key disables username and password authentication for that endpoint. Check existing collectors first. [Kuma key documentation](https://github.com/louislam/uptime-kuma/wiki/Prometheus-API-Keys)
- Test the connection, check the count and save. Kuma connects directly and does not use the Nezha proxy. Enter a new key when the endpoint changes. To delete stored Kuma settings, switch back to Nezha and check the removal option. Sanitized backups exclude Kuma settings. Protect full backups because they include the key.

The display supports up to 128 monitors, eight per page. Pages rotate every 15 seconds. Tap the page number to pause or resume. The last 36 checks run from left to right. Green means up, red down, amber pending and blue maintenance. Outages and recoveries appear on screen. A failed connection to Kuma dims the last readings and marks them stale.

The display normally samples once per minute. When public heartbeat timestamps are available to estimate the interval, a monitor becomes unknown after the longer of five minutes or three times the longest recent interval plus 90 seconds. It uses upstream 24-hour and 7-day availability if provided. Otherwise, it shows the local sample duration next to the window and counts only up and down samples. History is saved about every 15 minutes, so a restart can lose recent samples. A dash means latency or certificate data is unavailable.

## Switch the desktop theme

Open **主题商店** (Theme store) in the web admin and tap a theme to see it in landscape, portrait, dark and light. Tap **换上这个主题** (Use this theme) and the screen changes within a few seconds, without a restart.

- **经典桌面** (Classic): time, weather, calendar, music and the dock on one page
- **窗景** (Vista): a quiet landscape photo fills the screen, with the time and weather written on it and everything else on frosted glass. The photo changes with the weather and the time of day, with separate sets for dark and light. Tap the date for the calendar and the weather for the full forecast. The dock is a single row; on a portrait screen, swipe it sideways when the buttons don't all fit. Alarms and messages, the toolbox, music, AI tutor, servers, settings and ringing alarms take on the same look; the photo frame, screensaver, phone pages and web admin stay as they are
- **画报** (Gallery): photos fill the screen, and one tap brings up the calendar, music and dock. The photos come from the digital photo frame; without any, you see landscapes that follow the weather
- **小伙伴** (Buddy): a little ball that lives on a black screen. Its eyes open wide when you call XiaoZhi, and its mouth moves as it answers
- **光谱** (Spectrum): a ring of light moves with the song that is playing. Tap the ring to listen full screen, or swipe on it: left and right to change songs, up and down for the volume. Tap the song title for lyrics, the time for a desk clock, or the top right corner for all apps

You can reorder the dock buttons and turn off the ones you don't use. All themes share one dock, so switching themes keeps the order. When you update from an older version, the dock of the theme you are using is kept.

## Your own wake word

Add it under **设置 → 小智**. It works right away, without a restart.

- Use 4–5 common Simplified Chinese characters, without spaces, letters, digits or punctuation
- No single repeated character and no everyday phrases; pairs such as "小杉小杉" are fine
- Characters with several readings are shown in blue; tap one to change the reading
- Save up to 5, with 2 active at a time. 你好小智, 小爱同学 and 你好豆包 always stay available
- Tap **试喊检测** (trial test) and say it within 18 seconds to see how well it works. The test never starts a real conversation
- **灵敏度** (sensitivity) has three choices: **默认** (default) for everyday use, **防误醒** if the TV is often on and the screen wakes by itself, **高灵敏** for calling from far away or in a soft voice

## Wireless mic and Xiaomi remote

The Xiaomi Bluetooth Remote **2 Pro (RC003)** has been tested on the display. The standard **Remote 2 (RC001)** and **Google Chromecast Voice Remote** have experimental support and still need testing with physical remotes. Only compatible 16 kHz voice firmware is supported. The plugin is off by default.

1. Open **无线麦** in the web admin and enable the plugin. Hold **Home + Menu** on Xiaomi or **Home + Back** on Chromecast. Select **搜索遥控器**, choose your remote within 45 seconds and confirm. Pairing may disconnect it from a TV or computer. Each display pairs with one remote at a time.
2. Select a model under **按键** (Keys), click a button in the diagram and save its action. The three profiles are independent. Editing another model leaves the current binding intact. The two Xiaomi models share a layout. If the device reports only MI RC, select and save the correct Xiaomi model before pairing. That choice survives switching to Chromecast. Existing 2 Pro bindings and mappings carry over.
3. Hold the voice key to talk to XiaoZhi and release to finish. A turn can last about 30 seconds. At the limit it ends by itself and what you said is still used. After enabling and pairing Muse, choose it as the default or assign a regular key to **下一句用 Muse**. Press that shortcut once, then hold the voice key within 12 seconds.
4. On the Muse page, speech for Muse becomes an editable draft. By default, Left and Right move the cursor, Back deletes one character and OK sends. Elsewhere, Left and Right seek by ten seconds on supported tracks and OK toggles playback.

**测试按键** pauses button actions for 15 seconds. Regular buttons can have double and long presses. Keys without extra gestures respond immediately. Configuring a double press adds a 290 ms wait to single presses on that button. Long presses trigger after about 580 ms. The voice key has dedicated recording controls.

Chromecast defaults to hold-to-talk. YouTube opens Music, Netflix opens Muse and Input opens Settings. On compatible firmware, choose **按一下开始（试用）** (press once to start, experimental) to try toggle recording. Tap and release, wait for **正在录音**, then speak. Tap again to finish. Tapping during startup cancels recording. Recording ends automatically after about 19 seconds. Switch back to hold-to-talk if audio fails or cuts out.

Recording is blocked during calls and when the hardware microphone is off. If a press records nothing, the display says why, such as a press that was too short, a microphone that is off or a call in progress. The plugin uses your configured speech service and does not save recordings. If disconnected, wake the remote with an arrow key and choose **重新连接**. Redact Bluetooth addresses, pairing data and settings from issue reports.

## Connecting your music library

Enter it in the web admin under **本地歌曲 → NAS、飞牛** (Local songs → NAS, fnOS), or on the screen under **设置 → 音乐** (Settings → Music). All three can be on at the same time:

- **NAS** (OpenSubsonic / Navidrome / Gonic): an address like `http://192.168.1.10:4533`
- **fnOS Music** (飞牛音乐): an address like `http://192.168.1.10:5666`, with your fnOS account. If you normally sign in to it through your NAS account, first set a music password for that account in fnOS Music
- **SMB share**: an address like `smb://192.168.1.10/music`; shares without a password need no account

You can rename each library. fnOS Music support is new; if it does not connect, please open an [issue](https://github.com/fubin0478/thinksmart-view/issues).

Songs on the device or a USB drive need no setup: file names like "artist - title" are recognized, and covers and `.lrc` lyrics in the same folder are shown as well.

## What to say for music and stories

Say 「你好小智」 first, then what you want (the assistant speaks Chinese):

- **What to play**: 「放周杰伦的晴天」 (a song by a singer), 「放我喜欢的歌」 (your liked songs), or the name of one of your own QQ playlists, such as 「放跑步歌单」
- **What is playing**: 「下一首」 (next), 「从头放」 (from the beginning), 「快进一分钟」 (one minute ahead), 「放第三首」 (the third song), 「单曲循环」 (repeat one), 「收藏这首」 (like it)
- **Stories and storytelling**: 「继续讲故事」 goes on with the one you heard last; 「三国演义第三回」 plays that chapter, and if it is not in the list you hear which one comes closest
- **Timers**: 「放雨声，半小时后关」 (rain, off in half an hour), 「听完这首就停」 (stop after this song)

When a song cannot be played it says why, for example no internet, an expired QQ Music login, or a file that is gone.

Rain, waves, crickets and the other nature sounds are real recordings, cut from nine free tracks on QQ Music; the installer does not contain them. The first time you play one, the screen starts with a simple stand-in, saves the short piece it needs and changes over by itself, usually within half a minute and without a login. After that it plays offline too. All nine take about 160 MB.

## Alarms, reminders and small tools

Tap them on the screen, or say 「你好小智」 and then what you want:

- **Alarms**: tap 「编辑」 (edit) to change the time, repeat rule or name, or say 「把 7 点的闹钟改到 6 点 50」 (move the 7:00 alarm to 6:50). 「工作日」 (workdays) follows Chinese public holidays and make-up workdays
- **Timers**: several can run at once, such as noodles for 8 minutes and soup for 40. 「还剩多久」 (how long is left) tells you each of them
- **Reminders**: up to a year ahead, or every month: 「每月 15 号提醒我交物业费」 (remind me on the 15th of every month). On the phone page you can pick a date
- **Medicine**: when it rings, tap 「吃过了，打勾」 or say 「药吃过了」 (taken). If nobody answers it rings once more after 10 minutes. Tick a dose you took early and it does not ring; pause a medicine for a few days and the course is extended
- **Time and exchange rates**: 「纽约现在几点」 (the time in New York), 「东京和我们差几个小时」 (the difference to Tokyo) and 「100 美元是多少人民币」 (100 dollars in yuan) are answered without a web search
- **Timetable**: it shows an example until you fill it in; tap 「编辑排课」 to enter your own lessons. Holidays are skipped; for a make-up school day, follow the school's notice

## Using an Immich album as a screensaver

1. Create an Immich API key for the photo frame with `album.read`, `asset.read`, and `asset.view`. You can share the album with a dedicated account as a viewer and create the key from that account.
2. In the web admin, open **电子相框 → Immich** (Photo frame → Immich). Enter the server address and key, click **读取相册** (Load albums), select one album, and click **保存并同步** (Save and sync).
3. Photos arrive in batches. Once the first batch is there, click **只放这个相册** (Play only this album). To show it while the device is idle, select **设置 → 显示 → 屏保样式 → 电子相框** (Settings → Display → Screensaver style → Photo frame) on the display.

When hourly sync is enabled, additions and removals are picked up on the next sync. The photos are stored on the device, so they keep playing during a network outage.

- The device holds up to 1000 photos, counting the ones you uploaded. From a larger album it takes the newest ones. Videos are left out. The first sync takes about two seconds per photo; if it is interrupted, the next one continues from there.
- Photos you delete in the web admin stay away on later syncs. Click **放回来** (Put back) to get them back.
- To stop, click **停止跟随** (Stop following). This deletes the address, the key and these photos from the device. The originals in Immich are not touched.

## AI tutor and document camera

- **With a phone**: scan the QR code on the tutor page; phone and device must be on the same network. Upload a whole page of homework and go through it one problem at a time
- **With a document camera**: point it at the exercise book. It stays quiet while the child writes, checks the page a few seconds after the pen stops and marks the step that went wrong. It can also photograph word lists for dictation
- **Placement**: standing upright is best for tutoring; the layout turns to portrait by itself
- **Power**: always connect document cameras and USB drives to a USB hub with its own 5V or PD power supply, not directly to the device

## Muse family assistant

Not connected yet? Pair first with the [four setup steps](../README_EN.md#turn-it-on-in-four-steps).

Open **Muse → 家庭助手** (family assistant) on the display. Each screen keeps its own tasks, schedule and search index, and the three parts below work without a NAS. The library, scheduled editions, read-aloud and outbound updates are off on a fresh installation.

### Task cards

Create a checklist on the display, or tell the paired Muse app “Make a checklist on the kitchen display for tomorrow's trip with water, a raincoat and a bus pass.”

- Tap an item to check or undo it. You can also append items, edit the owner or deadline, or set a 15-minute reminder
- The home calendar shows one pinned checklist at a time. Completed and cancelled lists can be restored
- Changes stay on this display. Optional progress reports send the latest state per task

### Private library

In **Muse 云电脑 → 家庭与文件** (Family and files), choose under **家里的资料** (home library) where it lives:

- **自动** (Auto, the default): prefers a NAS authorized on this display and uses local storage if there is no grant
- **只用本机** (Local only) or **只用 NAS** (NAS only): NAS only needs an authorized NAS

Enter a folder name such as `知识库`, turn on **让 Muse 能搜家里的资料** (let Muse search these files) and save. If the folder does not exist yet, the page says so and **建这个文件夹** (create this folder) makes it. This choice is independent of the default file destination.

Search by filename or keyword, check the excerpt and its source line or page, then edit and confirm the draft to create or extend a checklist. Indexing checks for changes every 15 minutes and on demand.

- **Supported files**: UTF-8 TXT, Markdown, CSV, LOG and text-layer PDF files. Scanned pages need OCR elsewhere
- **Limits**: 100 files, 8 MiB per file, 40 PDF pages, 60,000 characters per file and around 2 MB of stored text
- **Changing the source**: switching clears the old index and phone excerpt permission without moving files. Auto uses the same relative folder in the new location when a grant is added or revoked. NAS only stops indexing upon revocation
- **NAS offline**: a temporary outage keeps the selection in place
- **Turning indexing off**: removes the local excerpts and leaves the originals intact

### Morning and evening briefings

Enable the morning and evening editions separately in the same admin tab. Suggested display-local times are **08:00** and **21:00**.

- Choose sections including tasks, weather, school timetable and alarms. The evening edition summarizes today and looks ahead to tomorrow
- Previewing does not send anything. History keeps the last 14 editions
- During night quiet hours a lit screen shows a silent card, and a sleeping display only saves it. Missed editions expire after ten minutes
- The device can prepare a local edition while Muse is offline

### Privacy and permissions

Anyone at the screen can see indexed excerpts and tasks. Only select documents suitable for the shared display. The phone's search access, spoken briefings, phone delivery and task updates have separate switches. Search consent controls excerpts returned by `thinksmart.family`. Existing `thinksmart.storage` file permissions still apply. Optional news reads one public HTTPS feed.
### Reminders and retries

A manual pin takes priority. Editing a title or assignee preserves snooze. When more than five lists are due, further lists appear in the next batches of up to five. If saving a briefing card fails, the display retries within ten minutes of the scheduled time. If a task save times out, retry in the same form without changing the fields.

<details>
<summary>For developers</summary>

Call `thinksmart.family` with `action=list`, then pass the task `id` to `list` for the latest version and item IDs. Supply the current `version` for edits and reuse the same unique `request_id` when retrying the same change. Ask for confirmation before using an excerpt to create or extend a task.

</details>

## Smart file inbox

In the Muse phone app, select the target screen and send a screenshot, PDF or text with a request such as “Send this notice to the smart inbox. Extract the time, place and things to bring. Let me confirm on the screen.” Regular photo display and polls still work as before.

Open **Muse → 家庭助手 → 收件箱** for the latest 30 receipts. The screen saves the original on arrival and suggests the details. Check them, then choose:

- **加入任务** (Add task): edit and confirm a pinned checklist
- **设置提醒** (Set reminder): a task reminder card at a future local time. A reminder uses the family assistant. It does not set a system alarm
- **仅保存** (Save only): keep just the archive. Intake is silent and you can return later when the screen is awake

A confirmed receipt keeps your edited title, time and items alongside the original excerpt. Confirming the same receipt again does not create another task.

In Auto mode the inbox uses this screen’s authorized NAS, or local storage if no NAS is configured. Files go under `收件箱/<category>/` inside the library folder when indexing is on, or at the selected workspace root when indexing is off. Successful image and scan recognition adds searchable text copies. Reconnect a temporarily unavailable NAS before retrying. Changing locations leaves old files in place. The 30-receipt limit does not delete archived files. Review local disk use periodically.

Files up to 8 MiB can be JPEG, PNG, WebP, GIF, PDF, or UTF-8 TXT, MD, CSV or LOG. Intake reads up to eight PDF text pages or tries OCR on the first two pages when no text is found. Check recognition against the original and fill in missing details. Send only material suitable for people near the screen.

Enable Muse home read, workspace read and write, and card permissions. Creating a task also requires home write.

Recognition runs on the display. On Ubuntu 24.04 ARM64, run `sudo python3 -B tools/install_muse_ocr.py` from the project root on the display to download optional OCR components. Archiving and plain text intake work without OCR.

<details>
<summary>For developers</summary>

Use `thinksmart.card` with `inbox=true`, title and body, plus an authorized temporary HTTPS direct link or an existing file in the selected workspace. Text alone also works. Keep private files private.

</details>

## Send cards from the Muse app

In the paired **Muse app** on your phone, name the target display. Try these requests.

- “On my 10-inch display, ask what we should have for dinner. Offer dumplings, noodles or rice as buttons. Tell me which one the family chooses. Keep the screen silent.”
- Attach a photo and say “Save this photo in the display workspace. Show it in a popup with two buttons, Sunday picnic and Another day.”
- Attach a PDF and say “Save this PDF to the default workspace on the display. Show its name, size and location with a Received button.”

- **On the screen**: a capsule expands into a card after about a second. Tap the image to enlarge it, the arrow to collapse the card, or the title to reopen it. Use **下一个** (Next) to switch cards
- **Replies**: a tap on a choice sends a single reply through Muse. Closing the popup leaves the choice open
- **How long it stays**: the card folds after about 45 seconds and leaves the overlay after ten minutes. Recent cards stay in **Muse** on the display
- **Quiet times**: popups default to no speech. During scheduled quiet hours a lit screen, including a visible clock screensaver, shows phone cards silently. If the screen is off, the card goes to the inbox without waking the display or popping up later. Manual Quiet and Goodnight scenes keep cards in the inbox

**Send the original with a temporary link**: if Muse supports expiring HTTPS download links, try “You may create a temporary direct link for this photo. Have the 10-inch screen download the original, verify its byte count, save it to the default workspace and show it silently. Report the saved size and location.” Anyone with the link may be able to download the file until it expires. Use a short lifetime, revoke it after transfer when possible and only use this option for content you are willing to share this way. The NAS can stay on the private network.

One file up to 16 MiB per direct download. The screen needs a public HTTPS file link without a login, interstitial page or private address. It validates the download before saving and never overwrites an existing file. A NAS failure does not switch the destination. Chunked uploads and existing workspace files remain supported.

**Attachments**: Muse needs access to the original attachment bytes. If it only has a description or filename, ask it to send a text summary or show an existing workspace file. Each card can reference one file. Originals stay in the target workspace, which defaults to local storage without NAS. The display caches small previews for JPEG, PNG, WebP and GIF (first frame only) up to 16 MiB and 24 MP. UTF-8 TXT, MD, CSV and LOG files show a short excerpt. Other files, including PDFs, show the saved file details. Closing a card keeps the original file.

<details>
<summary>For developers</summary>

Use `thinksmart.card` with `title`, `body` and `popup=true`. Optional `actions` accept one to three choices with `id`, `label` and `reply`. Popup choices only reply or dismiss. For a direct download, put the link only in `attachment_url`. Keep it out of the QR field `url` and all card text. Pass `attachment_bytes` and `attachment_sha256` when known. Set `attachment` to a new filename or omit it for auto-named photos. Omit both `location` and `revision` to use this screen’s default. For a file already saved with `thinksmart.storage`, supply only its relative `attachment` path with the original `location` and `revision`. Check `logged` for receipt and `popup_queued` for popup status. The permissions are `notify_card` to show a card, `storage_read` for attachments and `storage_write` to save files.

</details>

## Muse desktop screensaver

Enable the Muse plugin and screensaver, then choose **设置 → 显示 → 屏保 → 屏保样式 → Muse 桌面** and tap **预览** (Preview). This optional style works on both screen sizes without a NAS. Choose a different style here to switch back.

- **Time and tasks**: the clock and lake scene follow local time. The display shows available weather, the pinned or earliest task with up to three unfinished items, upcoming tasks, and one household note. Tap to exit, then edit lists in **Muse → 家庭助手**. Without tasks or a note, the clock takes center stage
- **Let Muse manage it**: ask Muse on the phone to pin a checklist or “Leave a note on the Muse desktop for six hours saying dinner is at six.” A new note replaces the previous one. It holds up to 48 characters and stays for 24 hours unless you ask for 1 to 168 hours. To clear it, ask Muse to remove the desktop note
- **Privacy and permissions**: only share content suitable for everyone near the screen. The display refreshes local data about once per minute while visible. Home read is required. Inbox counts require storage read and exclude file content. Posting a note also requires home write and card permissions. Notes do not wake the display. The panel follows the screensaver schedule and stays hidden while the screen is off. Disabling Muse falls back to the flip clock

<details>
<summary>For developers</summary>

Use `thinksmart.family` with action `desk_note`, field `note` (up to 48 characters, empty to clear) and optional `hours` (1–168, default 24). Use `create` or `update` with `pinned=true` to pin a list.

</details>

## Muse storage

No NAS setup is required. Muse saves workspace files under `/home/musegadget/workspace` by default. This shares the SDK's existing local quota, normally 1 GiB on the 8-inch model and 500 MiB on the 10.1-inch model. The web admin shows actual usage.

Each display connects to its own local network. Two locations can have the same private addresses and filenames. Files stay where you saved them, even when you change the default. The display does not sync data across sites or reuse photo or music credentials.

1. Create an SMB 2/3 share and a dedicated account with full access only to the intended folder. Disable links outside it and enable snapshots or a recycle bin. Open the chosen display's web admin over HTTPS on a trusted network.
2. Open **Muse 云电脑 → 家庭与文件** and tap **添加 NAS 文件夹** (Add a NAS folder). Enter the LAN IPv4 address or hostname, port (usually 445), share, optional subfolder, username and password. For `smb://nas.local/home/assistant`, enter `home` as the share and `assistant` as the folder. A blank folder grants the whole share. Use the SMB share name in place of a volume path.
3. Click **测试权限**. A temporary directory is created for listing, writing, replacing, reading, moving, renaming and deleting test files, then removed. Check the display name and full path before clicking **授权并设为默认**. A failed test leaves the old settings intact.
4. Ask Muse to save a weekly plan to the workspace and tell you where it went. If the NAS goes offline, retry or explicitly choose the display. **新文件存本机** (save new files here) retains access to the NAS. **解除授权** removes the credentials from this display and keeps the NAS files. Authorize each new device separately.

The grant covers all current and future files and subfolders, including overwrites and recursive deletes without per-file prompts. File contents required for a task may go to Muse in the cloud. The **权限** (Permissions) tab has separate switches for reading (看文件) and changing (改文件) workspace files. The display keeps credentials out of configuration exports. Workspace operations cannot rename or remove the root, access parent folders or use DFS referrals.

<details>
<summary>For developers</summary>

Use `thinksmart.storage` with `status / list / search / stat / read / write / append / mkdir / copy / move / rename / delete`. Call `status` first, carry its `location` and `revision` throughout the task and recheck the target if the revision changes. Use relative paths, byte offsets and base64 for binary files. Reads and writes are limited to 24 KiB per call. Append chunks to a unique `.part` file, then commit with `move` and `expected_size`. Replacements require `overwrite=true`. Directory copies and recursive deletes require `recursive=true` and handle up to 2048 entries per call. Check the target and temporary file after an interruption. Existing SDK paths, system storage and cloud quotas are unchanged.

</details>

## Muse upgrades and reconnection

For first-time pairing, follow the [four setup steps](../README_EN.md#turn-it-on-in-four-steps). Existing users should update the display software first and check that 「Muse 云电脑」 in the web admin has a 家庭与文件 tab. Updating the SDK alone updates only the connection component. Pair and configure each display independently.

**When reporting an issue**, share the model, version and a redacted error. Keep pairing files, SDK tokens, NAS settings, private download links and QR codes out of reports.

On each display, open **设置 → 系统更新** (Settings → Updates) in the web admin and tap **重新检查** (Check again) under **组件** (Components); if 「Muse 云电脑」 has a new version, tap **更新 / 重装** (Update / reinstall). It checks [Meta’s official repository](https://github.com/meta/muse-gadget-sdk). Compare commit IDs, since different builds can share a version number. An older archive with an unknown commit can still be upgraded.

End any Muse call first. The display builds and checks a separate environment, then briefly stops a running Muse service. If the new local service fails its startup check, the display attempts to restore the previous SDK. Pairing, SDK token, proxy settings, workspace files and NAS access stay in place. An inactive service stays inactive. A temporary cloud outage lets the new SDK keep retrying.

**最近的连接记录** (recent connections) shows when the current connection or outage began and recent events since the service started. The SDK reconnects automatically. HTTP 502, 503 or 504 can indicate a sleeping or unreachable cloud instance. The SDK attempts a wake subject to Meta’s retry limits. **网络不通** means the display cannot reach Muse’s servers, so check your network and proxy. The Muse page on the display also says whether the cloud is asleep, the network is down or pairing is missing. If it says **云端可能在休眠** (the cloud may be asleep), open the Muse phone app to wake it. You do not need to pair again. The event history excludes tokens, chat content and NAS credentials.

## Updates, backups and a new device

- **Updates**: **设置 → 系统 → 检查更新** (Settings → System → Check for updates). With automatic updates on, the device updates itself at 03:30 when nobody is using it
- **Download mirrors** are off by default. In Settings → System, turn on 国内镜像加速 to try gh-proxy.org and then ghproxy.net. You can also select one mirror in the web admin under **设置 → 系统更新 → 更新设置** (Update settings). Third parties serve only the public archive. The device still needs GitHub for release metadata and checks each file against the GitHub tree. If the tree is unavailable, downloads fail or verification fails, the device falls back to GitHub.
- **Backups**: export them in the web admin under **设置 → 重启与备份** (Settings → Restart and backup)
  - **导出不含密钥的** (without keys): no keys or logins, fine for sharing or archiving
  - **导出完整备份** (full backup): all settings, keys and chat history, for moving to a new device; keep it private
- **New device**: upload the backup in its web admin to restore everything. To restore during the installation, see the [full installation guide](INSTALL_EN.md#offline-installer-and-moving-to-a-new-device)

## Optional: Mac companion

With an Apple silicon Mac you can run voice cloning and image understanding locally instead of in the cloud:

```bash
bash mac-companion/install-mac.sh
```

See [`mac-companion/`](../mac-companion/) for details. Everything else works without a Mac.
