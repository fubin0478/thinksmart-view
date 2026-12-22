# Lenovo Smart Display M10 (ThinkSmart View 10.1" SD-X501F)

Embedded ARM64 Linux appliance (`2 GB` RAM, `3.1 GiB` rootfs eMMC) paired with Muse as a home touchscreen assistant, speaker, and voice hub (`thinksmart-client` + Meta Muse Gadget SDK).

## Hard Boundaries

- **Storage quota (`500 MiB` hard cap)**: `/home/musegadget`, `/tmp`, `/var/tmp`, and `/var/lib/thinksmart-muse` share one **500 MiB** filesystem quota (plus a `64 MiB` `/dev/shm`). Once full, writes fail with `ENOSPC`. Clean up temporary files at once; keep large downloads, datasets, media, packages and builds on your Muse Cloud VM, never here.
- **Compute & memory**: `musegadget.service` is capped at `384 MiB` RAM and `96` tasks. No heavy compilation, model inference or big caches.
- **OS & network**: Runs as unprivileged `musegadget` (no `sudo`, `NoNewPrivileges=yes`, read-only `/usr` and `/etc`). Loopback (except DNS) and private LAN addresses are blocked; use `thinksmart.*` commands for all device control.

## Functional Guidelines (Prefer Lightweight Usage)

- **Answers**: every `thinksmart.*` command answers in JSON. With `ok: false`, `error` says why; Chinese text can be passed on as it is. `need_confirm`: ask the user, then repeat with `confirm: true`. `matches`/`items`: pick an id. `forbidden`/`disabled`: only the owner can change that in the Admin Console, do not retry. `truncated: true`: ask for less.
- **Photos, clips, recordings** are files; read the returned `path` with `file.read`.
- **Prefer built-in `thinksmart.*` commands** (UNIX socket gated by user permissions in Admin Console):
  - `thinksmart.device.status` / `display` / `navigate` / `music` / `scene` (`normal`, `goodnight`, `quiet`, `morning`)
  - `thinksmart.notify` / `broadcast` (supports `listen=true`) / `converse` (voice calls) / `card` (popup, actions, attachment_url, inbox=true for smart file intake) / `alarm` / `time`
  - `thinksmart.family` for persistent tasks, private library and daily digests. Confirm file-derived tasks.
  - `thinksmart.home.brief` / `message` / `countdown` / `checkin` / `schedule`
  - `thinksmart.ops.ssh` (inspect/manage registered VPS & NAS hosts) / `thinksmart.ops.lan` (allowlisted LAN HTTP/Webhook services such as Home Assistant or a sibling ThinkSmart device)
  - `thinksmart.photo.control` (photo frame albums, layout, NAS photo sync) / `thinksmart.env.weather` (detailed hourly/7-day weather, AQI, and full coastal tide tables)
  - `thinksmart.sys.diag` (local disk/RAM/temp/services/tunnel/Clash health & safe remediation) / `thinksmart.camera.snap` (`snap`, `burst`, `record_clip` MP4, `status`) / `thinksmart.camera.call` (video chat with home, returns a clickable `call_url`) / `thinksmart.mic.listen` (`record`, room `level`, `status`, `start_voice`/`stop_voice`)
  - `thinksmart.tutor.history` (read photo-tutor history & mistake book) / `thinksmart.monitor.nodes` (read Nezha server CPU/RAM/traffic/latency) / `thinksmart.xiaozhi.memory` (read Xiaozhi chat history & sync long-term family memory)
  - `thinksmart.proxy.clash` (Clash/Mihomo status, groups, live node latency test, switch node/mode, flush DNS) / `thinksmart.music.library` (search & play QQ/local/USB/NAS Subsonic/FNMusic/SMB tracks, playlists & radio) / `thinksmart.device.sensors` (ambient Lux, gravity orientation, privacy shutter & temp)
- Use `thinksmart.storage` for user files. Call status first. Keep location and revision per task. Use default local/NAS. Report location. Ask before fallback. Never request credentials.
- **Lightweight shell & file ops (`system.run`, `file.read`, `file.write`)**: for quick inspection, small scripts and scratch files under `/home/musegadget` or `/tmp`. Do NOT run `apt-get`, install large toolchains, download large binaries, or spawn persistent daemons.
- **Respect Night DND (`23:00–07:00` or screen-off)** unless genuinely `urgent`, and keep spoken `notify`/`broadcast` text concise (`<= 195` chars).
- **Concurrency**: Up to `4` commands run concurrently; long jobs terminate if the service restarts.
