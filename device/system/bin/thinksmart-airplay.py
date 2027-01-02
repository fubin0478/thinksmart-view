#!/usr/bin/env python3
"""
ThinkSmart View Unified AirPlay (Audio + High-FPS Screen Mirroring + Auto-Rotate) Supervisor.
- Runs custom-built UxPlay 1.74 ("ThinkSmart") with zero per-packet debug overhead,
  2 MB TCP SO_RCVBUF, 4-core multi-threaded avdec_h264 (slice+frame, output-corrupt=false),
  ARM64 NEON 8x8 I420 90r/90l accelerator + automatic rotation (libuxplay_autorotate.so),
  and Adreno 506 GPU hardware wp_viewporter scaling via waylandsink with VSync clock pacing.
- Uses a deterministic MAC derived from /etc/machine-id so AirPlay deviceid remains permanent
  across reboots and NetworkManager Wi-Fi MAC randomization.
- Automatically pauses local QQ Music & active XiaoZhi session when AirPlay audio or mirroring starts,
  and coordinates cleanly with Intercom calls (/run/user/1000/intercom-call-active) and idle-blanker.
"""

from __future__ import annotations
import contextlib
import hashlib
import http.client
import http.server
import json
import math
import os
import re
import selectors
import signal
import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from thinksmart_display import als_lux, hint_brightness, panel_backlight

MY_UID = os.getuid()
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{MY_UID}")
WAYLAND_SOCKET = RUNTIME_DIR / "wayland-1"
HINT_PATH = RUNTIME_DIR / "thinksmart-screen.json"
MIRROR_FLAG_PATH = RUNTIME_DIR / "uxplay-mirroring-active"
INTERCOM_FLAG_PATH = RUNTIME_DIR / "intercom-call-active"
BACKLIGHT_PATH = Path("/sys/class/backlight/backlight/brightness")
AUTOROTATE_SO = "/usr/local/lib/libuxplay_autorotate.so"
UXPLAY_BIN = "/usr/local/bin/uxplay" if Path("/usr/local/bin/uxplay").exists() else "/usr/bin/uxplay"


def log(msg: str) -> None:
    print(f"[thinksmart-airplay] {msg}", flush=True)


_AIRPLAY_NOW_PATH = RUNTIME_DIR / "airplay-now.json"
_AIRPLAY_META_PATH = RUNTIME_DIR / "airplay-meta.txt"
_AIRPLAY_COVER_PATH = RUNTIME_DIR / "airplay-cover.jpg"
_META_LOCK = threading.Lock()
_META_GEN = 0
_LRC_RE = re.compile(r"^\s*\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]")
# 有些源会把“作词：X / 作曲：X / 滚动歌词贡献者：X”也当成 Title 逐条发来，
# 这些不是歌名也不是歌词，只用来辅助识别歌手，不能占标题行。
_CREDIT_TITLE_RE = re.compile(
    r"^\s*(?:作词|作曲|编曲|词|曲|制作人|监制|出品|发行|录音|混音|母带|"
    r"和声|吉他|贝斯|鼓|弦乐|钢琴|滚动歌词贡献者|歌词贡献者|翻译|OP|SP)"
    r"\s*[:：]", re.I)
_CREDIT_NAME_RE = re.compile(
    r"^\s*(?:作词|作曲|编曲|词|曲|制作人|演唱)\s*[:：]\s*(.+)$", re.I)
_ARTIST_SPLIT_RE = re.compile(r"\s*[／/]\s*|\s+[·•・]\s+")
# UxPlay 只是原样转发 DMAP。QQ音乐/网易云会把歌词写进 Title，把“歌手/歌名”
# 写进 Artist；这里把稳定曲目信息和动态歌词分开，避免 UI 把每行歌词当换歌。
_AIRPLAY_MEDIA = {
    "title": "",
    "artist": "",
    "album": "",
    "genre": "",
    "format": "",
    "lyric": "",
    "title_is_lyric": False,
    "raw_title": "",
    "raw_artist": "",
    "artist_song": "",
    "artist_base": "",
    "first_title": "",
    "credit_names": [],
    "confirmed_title": False,
    "track_epoch": 0,
    "track_changed_at": 0.0,
    "title_times": [],
    "last_title_at": 0.0,
    "at": 0.0,
}

# 2026-01-02 Claude：元数据文件 / 进度换曲监控。
# UxPlay 的 -md 文件在新曲没有可用元数据时会变成空 / "no data"，进度行也会给出
# 新曲的总时长；靠这两处兜底清掉上一首残留的标题、歌手、歌词和封面。
_META_WATCH = {
    "file_raw": None,
    "blank_since": 0.0,
    "cleared_blank": False,
    "pending_meta_reset": False,
    "activity_seq": 0,
    "activity_at": 0.0,
    "boundary_pending_at": 0.0,
    "boundary_seq": 0,
    "last_elapsed": None,
    "last_duration": None,
    "last_progress_at": 0.0,
    "progress_identity": None,
}


def _meta_watch_reset_locked() -> None:
    _META_WATCH.update({
        "file_raw": None,
        "blank_since": 0.0,
        "cleared_blank": False,
        "pending_meta_reset": False,
        "activity_seq": 0,
        "activity_at": 0.0,
        "boundary_pending_at": 0.0,
        "boundary_seq": 0,
        "last_elapsed": None,
        "last_duration": None,
        "last_progress_at": 0.0,
        "progress_identity": None,
    })


def _media_reset_locked() -> None:
    global _META_GEN
    _META_GEN += 1
    _AIRPLAY_MEDIA.update({
        "title": "", "artist": "", "album": "", "genre": "",
        "format": "", "lyric": "", "title_is_lyric": False,
        "raw_title": "", "raw_artist": "", "artist_song": "",
        "artist_base": "", "first_title": "",
        "credit_names": [], "confirmed_title": False, "track_epoch": 0,
        "track_changed_at": 0.0, "title_times": [], "last_title_at": 0.0,
        "at": 0.0,
    })


def _reset_airplay_meta() -> None:
    with _META_LOCK:
        _media_reset_locked()
        _meta_watch_reset_locked()


def _artist_parts(raw: str, media: dict):
    """从 Artist 里拆出「歌手」和「歌名」。

    QQ音乐常用 `歌手/歌名`，另一些源用 `歌名 · 歌手`。分隔符本身不可靠，
    所以优先用专辑/标题/歌词/词曲作者名去比对；都比不上再按「歌手在前」猜，
    等 Title 到了会重新解析纠正。拆不出来就原样返回，避免 AC/DC 被截成 AC。
    """
    raw = raw.strip()
    parts = [p.strip() for p in _ARTIST_SPLIT_RE.split(raw) if p.strip()]
    if len(parts) < 2:
        return raw[:120], "", raw[:120]

    def key(x):
        return str(x or "").strip().casefold()

    known_song = {key(x) for x in (
        media.get("album"), media.get("title"),
        media.get("first_title"), media.get("lyric")) if x}
    known_credit = {key(x) for x in (media.get("credit_names") or [])
                    if str(x or "").strip()}
    song_idxs = [i for i, p in enumerate(parts) if key(p) in known_song]
    if len(song_idxs) == 1:
        song = parts[song_idxs[0]]
        artist = " / ".join(p for i, p in enumerate(parts) if i != song_idxs[0])
        return artist[:120], song[:120], artist[:120]
    credit_idxs = [i for i, p in enumerate(parts) if key(p) in known_credit]
    if len(credit_idxs) == 1:
        artist = parts[credit_idxs[0]]
        song = " / ".join(p for i, p in enumerate(parts) if i != credit_idxs[0])
        return artist[:120], song[:120], artist[:120]
    if len(parts) == 2 and re.search(r"\s+[·•・]\s+", raw):
        # 实测网易云这类源用「歌名 · 歌手」；斜杠源（QQ）是「歌手/歌名」，
        # 默认不猜，等专辑/标题到了再解析。
        return parts[1][:120], parts[0][:120], parts[1][:120]
    if len(parts) == 2:
        left, right = parts
        # QQ音乐 AirPlay 常见 `歌手/歌名 (电影《…》主题曲)`；去掉歌名后的括注。
        # 只有中文、带多词或带括注时才按斜杠拆，避免把 AC/DC 这类乐队名拆开。
        clean = re.sub(r"\s*[（(].*?[)）]\s*$", "", right).strip() or right
        has_cjk = bool(re.search(r"[㐀-鿿]", raw))
        multiword = bool(re.search(r"\S\s+\S", left) or re.search(r"\S\s+\S", right))
        if has_cjk or multiword or clean != right:
            return left[:120], clean[:120], left[:120]
    return raw[:120], "", parts[0][:120]


def _media_parse_artist_locked() -> None:
    media = _AIRPLAY_MEDIA
    display, song, base = _artist_parts(media["raw_artist"], media)
    media["artist"] = display
    media["artist_song"] = song
    media["artist_base"] = base
    if song:
        if not media["title"] or media["title_is_lyric"]:
            media["title"] = song
            media["confirmed_title"] = True


def _media_new_track_locked(now: float, reason: str, force: bool = False) -> bool:
    """换歌时清掉上一首的曲目信息。

    同一首歌的字段可能分几行接连到达（Album/Artist/Title），普通调用用 3 秒防抖
    避免重复重置；但 Artist 里的歌手/歌名或专辑换成了另一首时由调用方 force=True，
    即使两首歌切得很快（不到 3 秒）也必须清掉上一首残留的标题和歌词。
    """
    media = _AIRPLAY_MEDIA
    if (not force and media["track_epoch"] > 0
            and now - float(media["track_changed_at"] or 0.0) < 3.0):
        return False
    media["track_epoch"] += 1
    media["track_changed_at"] = now
    media["title"] = ""
    media["lyric"] = ""
    media["title_is_lyric"] = False
    media["first_title"] = ""
    media["credit_names"] = []
    media["confirmed_title"] = False
    media["title_times"] = []
    media["last_title_at"] = 0.0
    media["raw_title"] = ""
    media["raw_artist"] = ""
    media["artist"] = ""
    media["artist_song"] = ""
    media["artist_base"] = ""
    if reason == "artist":
        media["album"] = ""
        media["genre"] = ""
    return True


def _media_title_locked(value: str, now: float) -> None:
    media = _AIRPLAY_MEDIA
    value = value.strip()[:200]
    if not value:
        return
    media["raw_title"] = value
    credit = _CREDIT_NAME_RE.match(value)
    if _CREDIT_TITLE_RE.match(value):
        if credit:
            name = credit.group(1).strip()[:60]
            if name and name not in media["credit_names"]:
                media["credit_names"] = (media["credit_names"] + [name])[-8:]
        media["at"] = now
        return
    if value == media["lyric"]:
        return
    times = [t for t in media["title_times"] if now - t <= 20.0]
    rapid = len(times) >= 2          # 20 秒内第 3 次变化
    lrc = bool(_LRC_RE.match(value))
    if not media["title"] and not media["title_is_lyric"] and not lrc:
        media["first_title"] = value   # 换歌后第一条 Title 通常就是歌名
    # 歌手/歌名格式里，Title 正好等于歌名：这是稳定标题，不是歌词。
    if media["artist_song"] and value == media["artist_song"]:
        media["title"] = value
        media["lyric"] = ""
        media["title_is_lyric"] = False
        media["confirmed_title"] = True
    elif lrc or media["title_is_lyric"] or rapid or (
            media["artist_song"] and value != media["artist_song"]):
        media["lyric"] = value
        media["title_is_lyric"] = True
        # 歌词源也要有稳定标题：优先 Artist 里的歌名，其次换歌后第一条 Title。
        if media["artist_song"]:
            media["title"] = media["artist_song"]
        elif media["first_title"] and media["first_title"] != value:
            media["title"] = media["first_title"]
        elif media["album"] and media["album"] != value:
            media["title"] = media["album"]
        media["confirmed_title"] = True
    else:
        if not media["confirmed_title"]:
            media["first_title"] = value   # 只记本曲第一条稳定 Title
        media["title"] = value
        media["lyric"] = ""
        media["title_is_lyric"] = False
        media["confirmed_title"] = True
    times.append(now)
    media["title_times"] = times
    media["last_title_at"] = now


def _media_update_locked(field: str, value: str, now: float) -> None:
    media = _AIRPLAY_MEDIA
    value = str(value or "").strip()[:200]
    if not value:
        return
    if field == "format":
        media["format"] = value
        media["at"] = now
        return
    if field == "genre":
        media["genre"] = value
        _media_parse_artist_locked()
        media["at"] = now
        return
    if field == "album":
        old = media["album"]
        if old and value.casefold() != old.casefold():
            _media_new_track_locked(now, "album", force=True)
        media["album"] = value
        _media_parse_artist_locked()
        media["at"] = now
        return
    if field == "artist":
        _display, _song, base = _artist_parts(value, media)
        # 同专辑连播时 Album/Artist 可能不变，但 Artist 里的歌名部分
        # 会随歌曲变化（歌手/歌名、歌名·歌手都见过）；歌名变了就是换歌。
        if media["artist_song"] and _song and _song != media["artist_song"]:
            _media_new_track_locked(now, "song", force=True)
        elif media["artist_base"] and base and base != media["artist_base"]:
            _media_new_track_locked(now, "artist", force=True)
        media["raw_artist"] = value
        _media_parse_artist_locked()
        media["at"] = now
        return
    if field == "title":
        _media_title_locked(value, now)
        _media_parse_artist_locked()
        media["at"] = now
        return


def _write_airplay_now_locked(now: float) -> None:
    media = _AIRPLAY_MEDIA
    if not any(media[k] for k in
               ("title", "artist", "album", "genre", "format", "lyric")):
        return
    try:
        import json as _json
        payload = {
            "title": media["title"],
            "artist": media["artist"],
            "album": media["album"],
            "genre": media["genre"],
            "format": media["format"],
            "lyric": media["lyric"],
            "title_is_lyric": bool(media["title_is_lyric"]),
            "raw_title": media["raw_title"],
            "raw_artist": media["raw_artist"],
            "at": int(now),
        }
        tmp = _AIRPLAY_NOW_PATH.with_name(_AIRPLAY_NOW_PATH.name + ".tmp")
        tmp.write_text(_json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _AIRPLAY_NOW_PATH)
    except Exception:
        pass


def _flush_airplay_meta(value: str, field: str) -> None:
    now = time.time()
    with _META_LOCK:
        if field != "format" and str(value or "").strip():
            watch = _META_WATCH
            if watch["pending_meta_reset"] or watch["boundary_pending_at"]:
                # 新曲元数据刚到：先清掉上一首残留（保留音源格式），再写入这一首的字段。
                fmt = _AIRPLAY_MEDIA.get("format", "")
                _media_reset_locked()
                _AIRPLAY_MEDIA["format"] = fmt
                watch["pending_meta_reset"] = False
                watch["boundary_pending_at"] = 0.0
            watch["activity_seq"] += 1
            watch["activity_at"] = now
            watch["blank_since"] = 0.0
            watch["cleared_blank"] = False
        _media_update_locked(field, value, now)
        _write_airplay_now_locked(now)


def _airplay_meta_text_usable(text: str) -> bool:
    for line in text.replace("\x00", "").splitlines():
        s = line.strip()
        if not s or s == "no data":
            continue
        for mk in ("Title:", "Artist:", "Album:", "Genre:"):
            if s.startswith(mk) and s[len(mk):].strip():
                return True
    return False


def _read_airplay_meta_file():
    try:
        raw = _read_regular_file(_AIRPLAY_META_PATH, 16384)
    except Exception:
        return None, True
    return raw, not _airplay_meta_text_usable(raw)


def _clear_airplay_track_meta(reason: str = "") -> None:
    """当前曲目没有任何元数据：清掉上一首信息，三个页面一起回落到中性 AirPlay 状态。"""
    with _META_LOCK:
        _media_reset_locked()
        # 清空后若新曲只带部分字段（例如只有歌名），下一行元数据到达时先整体重置再写入。
        _META_WATCH["pending_meta_reset"] = True
    _safe_unlink(_AIRPLAY_NOW_PATH)
    _safe_unlink(_AIRPLAY_COVER_PATH)
    if reason:
        log(f"AirPlay track metadata cleared ({reason})")


def _drop_placeholder_cover() -> None:
    """UxPlay 在没有封面时写入 95 字节 1×1 PNG 占位图，不能当成封面显示。"""
    try:
        st = os.lstat(_AIRPLAY_COVER_PATH)
        if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= 256:
            _safe_unlink(_AIRPLAY_COVER_PATH)
    except OSError:
        pass


def _note_airplay_progress(elapsed: float, duration: float) -> None:
    """用进度里的曲目总时长/流式曲目回到开头判断换曲，给没有元数据的新曲兜底。"""
    now = time.time()
    with _META_LOCK:
        watch = _META_WATCH
        media = _AIRPLAY_MEDIA
        prev_d = watch["last_duration"]
        prev_e = watch["last_elapsed"]
        prev_identity = watch.get("progress_identity")
        boundary = False
        if prev_d is not None:
            if prev_d > 0 and abs(duration - prev_d) >= 1.5:
                boundary = True
            elif prev_d > 0 and duration <= 0:
                boundary = True
            elif duration <= 0 and prev_e is not None and prev_e >= 1.0 and elapsed + 1.0 <= prev_e:
                boundary = True
        identity = (
            media.get("raw_artist", ""),
            media.get("title", ""),
            media.get("artist", ""),
            media.get("album", ""),
            media.get("genre", ""),
        )
        watch["last_duration"] = duration
        watch["last_elapsed"] = elapsed
        watch["last_progress_at"] = now
        if boundary:
            # UxPlay 常先送元数据再送进度。只有上一轮进度之后元数据真的改变了
            # 曲目身份（新歌名/新歌手/新专辑），才算新曲信息已到，不能清掉；
            # 上一首旧元数据恰好在换曲前 1 秒内更新，也要照常清掉。
            meta_changed = prev_identity is not None and identity != prev_identity
            if meta_changed:
                watch["boundary_pending_at"] = 0.0
            elif not watch["boundary_pending_at"]:
                watch["boundary_pending_at"] = now
                watch["boundary_seq"] = int(watch["activity_seq"])
        watch["progress_identity"] = identity


def _poll_airplay_meta_watch(active: bool) -> None:
    if not active:
        return
    now = time.time()
    raw, blank = _read_airplay_meta_file()
    do_clear = ""
    with _META_LOCK:
        watch = _META_WATCH
        if raw != watch["file_raw"]:
            watch["file_raw"] = raw
            if blank:
                if not watch["blank_since"]:
                    watch["blank_since"] = now
                watch["cleared_blank"] = False
            else:
                watch["blank_since"] = 0.0
        elif blank and not watch["blank_since"]:
            # 刚收到过元数据行时先给 UxPlay 一点时间把 -md 文件写完，避免把旧文件内容当新空曲目。
            if now - float(watch["activity_at"] or 0.0) >= 0.8:
                watch["blank_since"] = now
        if blank and watch["blank_since"] and not watch["cleared_blank"]:
            if now - watch["blank_since"] >= 0.8:
                watch["cleared_blank"] = True
                watch["pending_meta_reset"] = True
                do_clear = "metadata-blank"
        if watch["boundary_pending_at"]:
            if (int(watch["activity_seq"]) != int(watch["boundary_seq"])
                    or float(watch["activity_at"] or 0.0) > float(watch["boundary_pending_at"])):
                watch["boundary_pending_at"] = 0.0
            elif now - float(watch["boundary_pending_at"]) >= 1.2:
                watch["boundary_pending_at"] = 0.0
                if not do_clear:
                    do_clear = "track-boundary"
    if do_clear:
        _clear_airplay_track_meta(do_clear)
    _drop_placeholder_cover()


def _should_log_uxplay_line(line: str, last_meta: dict) -> bool:
    s = line.strip()
    if not s:
        return False
    if s.startswith("audio progress (min:sec):") or ("Audio Metadata" in s and s.startswith("===")):
        return False
    # uxplay: "start audio connection, format ALAC 44100/16/2" -> "ALAC 44.1kHz"
    if s.startswith("start audio connection, format "):
        try:
            tail = s.split("format ", 1)[1].split()
            codec = tail[0]
            sr = int(tail[1].split("/")[0])
            _flush_airplay_meta(f"{codec} {sr / 1000:g}kHz", "format")
        except Exception:
            pass
        return True
    if last_meta.get("_gen") != _META_GEN:
        last_meta.clear()
        last_meta["_gen"] = _META_GEN
    for mk in ("Album:", "Artist:", "Title:", "Genre:"):
        if s.startswith(mk):
            if last_meta.get(mk) == s:
                return False
            last_meta[mk] = s
            _flush_airplay_meta(s[len(mk):].strip(), mk[:-1].lower())
            return True
    return True


def _read_regular_file(path: Path, max_bytes: int = 8192) -> str:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            raise OSError("Not a regular small file")
        return os.read(fd, max_bytes).decode("utf-8")
    finally:
        os.close(fd)


def get_deterministic_mac() -> str:
    """Derive a stable locally-administered unicast MAC from /etc/machine-id."""
    seed = "thinksmart-view"
    try:
        mid = Path("/etc/machine-id").read_text(encoding="utf-8").strip()
        if mid:
            seed = mid
    except Exception:
        pass
    digest = hashlib.sha256(f"thinksmart-airplay:{seed}".encode("utf-8")).digest()
    b0 = (digest[0] & 0xFE) | 0x02  # unicast + locally administered
    return f"{b0:02x}:{digest[1]:02x}:{digest[2]:02x}:{digest[3]:02x}:{digest[4]:02x}:{digest[5]:02x}"


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_last_pause_ts: float = 0.0
_screen_lock = threading.Lock()


def pause_bluetooth_media() -> None:
    """Pause any playing Bluetooth A2DP/AVRCP phone stream via BlueZ SystemBus."""
    try:
        import dbus
        bus = dbus.SystemBus(private=True)
        try:
            om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
            for path, ifaces in om.GetManagedObjects().items():
                mp = ifaces.get("org.bluez.MediaPlayer1")
                if mp and mp.get("Status") == "playing":
                    dbus.Interface(bus.get_object("org.bluez", path), "org.bluez.MediaPlayer1").Pause()
        finally:
            bus.close()
    except Exception:
        pass


AIRPLAY_SESSION_PATH = RUNTIME_DIR / "airplay-session.json"
AIRPLAY_PLAYING_FLAG = RUNTIME_DIR / "airplay-playing"
LOCAL_ACTIVE_FLAG = RUNTIME_DIR / "qqmusic-local-active"
ALARM_ACTIVE_FLAG = RUNTIME_DIR / "qqmusic-alarm-active"
DACP_PATH = RUNTIME_DIR / "uxplay.dacp"
CONTROL_PORT = 8098
AUDIO_PAUSE_SEC = 6.0
END_DEBOUNCE_SEC = 2.5

_focus_lock = threading.RLock()
_focus = {
    "phase": "idle",          # idle | audio | mirror
    "connected": False,
    "playing": False,
    "paused": False,
    "since": time.time(),
    "last_audio": 0.0,
    "progress_seen": False,
    "elapsed": 0.0,
    "duration": 0.0,
    "volume": 100,
    "volume_override": False,
    "dacp_id": "",
    "active_remote": "",
    "remote": "",
    "dacp_ready": False,
    "muted": False,
    "mute_reason": "",
    "ducked": False,
    "local_preempt": False,
    "local_takeover_until": 0.0,
    # 设备端刚发过 DACP pause/stop：手机侧约 1 秒缓冲尾音仍会推来进度行，
    # 这段时间内保持“已暂停”，避免 UI 闪回“播放中”。
    "command_hold_until": 0.0,
    "end_at": 0.0,
    "uxplay_pid": 0,
}
_ctl_server_started = False
_dacp_host = {"host": "", "port": 0, "at": 0.0, "ok": False}
_PROGRESS_RE = re.compile(
    r"audio progress \(min:sec\):\s*(\d+):(\d+);.*?track length\s*(\d+):(\d+)"
)
_VOLUME_RE = re.compile(r"AirPlay volume\b.*?\bslider\s+(\d+)%")


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            try:
                os.fchmod(fh.fileno(), 0o644)
            except OSError:
                pass
            if os.getuid() == 0:
                try:
                    os.fchown(fh.fileno(), 1000, 1000)
                except OSError:
                    pass
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(Exception):
            tmp.unlink()


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass


def _write_session() -> None:
    with _focus_lock:
        snap = dict(_focus)
        snap["at"] = time.time()
        phase = snap["phase"]
        connected = bool(snap["connected"])
        playing = bool(snap["playing"]) and phase == "audio"
        # 断线/复位有 2.5s 去抖：期间仍保持「AirPlay 占用音频」硬标志，
        # 防止本地音乐和可能马上重连的手机短暂双声。
        holding = bool(snap.get("end_at")) and phase == "audio"
        if phase in ("audio", "mirror") and connected:
            _atomic_write(_audio_flag_path(), b"1\n")
        else:
            _safe_unlink(_audio_flag_path())
        if playing or holding:
            _atomic_write(AIRPLAY_PLAYING_FLAG, b"1\n")
        else:
            _safe_unlink(AIRPLAY_PLAYING_FLAG)
        try:
            _atomic_write(
                AIRPLAY_SESSION_PATH,
                json.dumps(snap, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            )
        except Exception:
            pass


def _focus_set(**kw) -> None:
    with _focus_lock:
        _focus.update(kw)
    _write_session()


def _focus_snapshot() -> dict:
    with _focus_lock:
        return dict(_focus)


def _clear_airplay_media() -> None:
    """会话边界清掉上一首的标题/封面，避免主页残留「幽灵 AirPlay 卡片」。"""
    _reset_airplay_meta()
    for p in (_AIRPLAY_NOW_PATH, RUNTIME_DIR / "airplay-meta.txt",
              RUNTIME_DIR / "airplay-cover.jpg"):
        _safe_unlink(p)


def _local_state() -> dict:
    try:
        d = json.loads(LOCAL_ACTIVE_FLAG.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            return {}
        if time.time() - float(d.get("at") or 0) > 6.0:
            return {}
        return d
    except Exception:
        return {}


def _local_playing() -> bool:
    d = _local_state()
    playing = bool(d.get("playing")) and not bool(d.get("paused"))
    return (bool(d.get("ambient")) or playing) and not bool(d.get("alarm"))


def _alarm_active() -> bool:
    """qqmusic 心跳每 1.5s touch 一次；超过 10s 视为残留。"""
    try:
        return time.time() - ALARM_ACTIVE_FLAG.stat().st_mtime < 10.0
    except Exception:
        return False


QQ_CTL_URL = "http://127.0.0.1:8091/api/music/control"


def _qqmusic_control(action: str, source: str = "airplay",
                     timeout: float = 1.5, retries: int = 2) -> bool:
    body = json.dumps({"action": action, "source": source}).encode("utf-8")
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(
                QQ_CTL_URL, data=body,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as r:
                r.read(128)
            return True
        except Exception:
            if i < retries:
                time.sleep(0.15 + 0.15 * i)
    return False


def _read_dacp() -> bool:
    """UxPlay -dacp 写出的两行：DACP-ID / Active-Remote token。"""
    try:
        lines = DACP_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        dacp_id = lines[0].strip() if lines else ""
        token = lines[1].strip() if len(lines) > 1 else ""
        if dacp_id and token:
            with _focus_lock:
                changed = (_focus.get("dacp_id") != dacp_id
                           or _focus.get("active_remote") != token)
                _focus["dacp_id"] = dacp_id
                _focus["active_remote"] = token
                _focus["dacp_ready"] = True
            if changed:
                _dacp_host.update(host="", port=0, at=0.0, ok=False)
                threading.Thread(target=_prefetch_dacp, daemon=True,
                                 name="dacp-prefetch").start()
            return True
    except Exception:
        pass
    return False


def _dacp_avahi(dacp_id: str) -> tuple[str, int]:
    if not dacp_id:
        return "", 0
    try:
        out = subprocess.run(["avahi-browse", "-rtp", "_dacp._tcp"],
                             capture_output=True, text=True, timeout=2.5).stdout
        fallback = ("", 0)
        for line in out.splitlines():
            if not line.startswith("="):
                continue
            parts = line.split(";")
            if len(parts) < 9:
                continue
            proto, name, addr = parts[2], parts[3], parts[7]
            try:
                prt = int(parts[8])
            except Exception:
                prt = 3689
            if dacp_id.lower() in name.lower():
                # 同一服务常同时播 IPv4/IPv6；优先 IPv4，避免设备无 IPv6 路由。
                if proto == "IPv4":
                    return addr, prt
                if not fallback[0]:
                    fallback = (addr, prt)
        if fallback[0]:
            return fallback
    except Exception:
        pass
    return "", 0


def _prefetch_dacp() -> None:
    """会话一开始就在后台解析 DACP 服务，避免第一次按键先等 mDNS。"""
    with _focus_lock:
        dacp_id = _focus.get("dacp_id") or ""
    if not dacp_id:
        return
    host, port = _dacp_avahi(dacp_id)
    if not host:
        return
    with _focus_lock:
        if _focus.get("dacp_id") != dacp_id:
            return
    _dacp_host.update(host=host, port=port, at=time.monotonic(), ok=True)


def _dacp_resolve() -> tuple[str, int]:
    with _focus_lock:
        dacp_id = _focus.get("dacp_id") or ""
        remote = _focus.get("remote") or ""
    now = time.monotonic()
    # 只信「验证成功过的」缓存，避免把不可达的 3689 端口缓存 30 秒，
    # 导致之后每条 DACP 指令都先超时一次、设备按键迟迟不响应。
    if (_dacp_host.get("ok") and _dacp_host.get("host")
            and now - float(_dacp_host.get("at") or 0) < 30.0):
        return str(_dacp_host["host"]), int(_dacp_host.get("port") or 3689)
    host, port = "", 3689
    # 手机就是 AirPlay 的 Remote 地址，DACP 默认端口 3689；先试它，
    # 免去 avahi 解析的网络抖动（失败后再走 mDNS）。
    if remote:
        host = remote
    else:
        host, port = _dacp_avahi(dacp_id)
    return host, port


def _dacp_request(host: str, port: int, cmd: str, token: str,
                  dacp_id: str, timeout: float) -> bool:
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        hdr = {"Active-Remote": token}
        if dacp_id:
            hdr["DACP-ID"] = dacp_id
        host_hdr = f"[{host}]" if ":" in host and not host.startswith("[") else host
        hdr["Host"] = f"{host_hdr}:{port}"
        conn.request("GET", "/ctrl-int/1/" + cmd, headers=hdr)
        resp = conn.getresponse()
        resp.read()
        conn.close()
        return resp.status in (200, 204, 205)
    except Exception:
        return False


def _dacp_command(cmd: str, timeout: float = 1.8) -> bool:
    with _focus_lock:
        token = _focus.get("active_remote") or ""
        dacp_id = _focus.get("dacp_id") or ""
    if not token:
        if not _read_dacp():
            return False
        with _focus_lock:
            token = _focus.get("active_remote") or ""
            dacp_id = _focus.get("dacp_id") or ""
    if not token:
        return False
    host, port = _dacp_resolve()
    if host and _dacp_request(host, port, cmd, token, dacp_id, timeout):
        _dacp_host.update(host=host, port=port, at=time.monotonic(), ok=True)
        return True
    # Remote 地址失败时再走一次 mDNS（手机可能只把 DACP 服务播在另一个地址）。
    _dacp_host.update(host="", port=0, at=0.0, ok=False)
    alt_host, alt_port = _dacp_avahi(dacp_id)
    if alt_host and (alt_host, alt_port) != (host, port):
        if _dacp_request(alt_host, alt_port, cmd, token, dacp_id, timeout):
            _dacp_host.update(host=alt_host, port=alt_port,
                              at=time.monotonic(), ok=True)
            return True
    return False


def _set_local_preempt(on: bool = True) -> None:
    _focus_set(local_preempt=bool(on))


def _focus_airplay_start() -> None:
    snap = _focus_snapshot()
    fresh = not (snap["connected"] and snap["phase"] in ("audio", "mirror"))
    resuming = bool(snap["connected"] and snap["phase"] == "audio" and snap["playing"])
    now = time.monotonic()
    changes = {
        "phase": "audio", "connected": True, "playing": True, "paused": False,
        "last_audio": now, "end_at": 0.0, "command_hold_until": 0.0,
    }
    if fresh:
        master = _get_master_volume()
        changes.update(since=time.time(), progress_seen=False, elapsed=0.0,
                       duration=0.0,
                       volume=(master if master is not None else 100),
                       volume_override=False,
                       dacp_ready=False, muted=False,
                       mute_reason="", ducked=False, local_preempt=False,
                       local_takeover_until=0.0, command_hold_until=0.0)
        # 不能在这里清媒体：iOS 常先送 Title/Artist，再触发 "starting audio"，
        # 一清就把这一首的元数据抹掉了。进程启动/会话结束处已经清过。
        _safe_unlink(_yield_flag_path())
        _dacp_host.update(host="", port=0, at=0.0, ok=False)
    _focus_set(**changes)
    _read_dacp()
    if resuming:
        return
    # 新会话/手机从暂停恢复：清掉本地让位时可能留下的静音，并把音量还原
    if not MIRROR_FLAG_PATH.exists():
        _set_uxplay_mute(False)
        _set_uxplay_volume(100)
    # 闹钟优先级最高：不抢设备音频，直接暂停/静音手机
    if _alarm_active():
        if not _dacp_command("pause") and _set_uxplay_mute(True):
            _focus_set(playing=False, paused=True, muted=True, mute_reason="alarm")
        else:
            _focus_set(playing=False, paused=True)
        return
    if _local_playing():
        _set_local_preempt(True)
        threading.Thread(target=lambda: _qqmusic_control("pause", "airplay"),
                         daemon=True).start()
    pause_conflicting_media()


def _focus_airplay_progress(elapsed: float = None, duration: float = None) -> None:
    snap = _focus_snapshot()
    now = time.monotonic()
    if snap["phase"] != "audio" or not snap["connected"]:
        _focus_airplay_start()
        snap = _focus_snapshot()
    # 手机仍在推流、但设备端主动静音让给本地音乐（DACP 不可用时的兜底）：
    # 进度行会一直来，绝不能因此把焦点抢回来/取消静音。
    if snap.get("muted") and snap.get("mute_reason") in ("local", "alarm"):
        upd = {"last_audio": now, "progress_seen": True, "end_at": 0.0}
        if elapsed is not None:
            upd["elapsed"] = max(0.0, float(elapsed))
        if duration is not None:
            upd["duration"] = max(0.0, float(duration))
        _focus_set(**upd)
        return
    # 本地刚接管（DACP pause 刚发出）：给手机 3 秒安静下来，别被最后几条进度行抢回焦点。
    if now < float(snap.get("local_takeover_until") or 0.0):
        upd = {"last_audio": now, "end_at": 0.0}
        if elapsed is not None:
            upd["elapsed"] = max(0.0, float(elapsed))
        if duration is not None:
            upd["duration"] = max(0.0, float(duration))
        _focus_set(**upd)
        return
    # 闹钟中途响起：立刻让出音频（DACP 暂停手机，失败则静音流），绝不盖住闹钟。
    if _alarm_active():
        if not _dacp_command("pause") and _set_uxplay_mute(True):
            _focus_set(playing=False, paused=True, muted=True,
                       mute_reason="alarm", last_audio=now,
                       progress_seen=True, end_at=0.0)
        else:
            _focus_set(playing=False, paused=True, last_audio=now,
                       progress_seen=True, end_at=0.0)
        return
    # 设备端刚发 DACP pause/stop：手机侧约 1 秒的缓冲尾音还会推来进度行。
    # 保持“已暂停”，不要把状态闪回“播放中”；3 秒后若真的还在推流再恢复。
    if now < float(snap.get("command_hold_until") or 0.0):
        return
    changes = {"last_audio": now, "playing": True, "paused": False,
               "progress_seen": True, "end_at": 0.0}
    if elapsed is not None:
        changes["elapsed"] = max(0.0, float(elapsed))
    if duration is not None:
        changes["duration"] = max(0.0, float(duration))
    if not snap["playing"]:
        if not MIRROR_FLAG_PATH.exists():
            _set_uxplay_mute(False)
            _set_uxplay_volume(100)
        if _local_playing():
            _set_local_preempt(True)
            threading.Thread(target=lambda: _qqmusic_control("pause", "airplay"),
                             daemon=True).start()
    _focus_set(**changes)


def _focus_airplay_pause() -> None:
    snap = _focus_snapshot()
    if snap["phase"] != "audio" or not snap["playing"]:
        return
    _focus_set(playing=False, paused=True)
    # 手机只是暂停、连接还在：本地音乐保持暂停，不自动恢复。
    if _local_playing():
        threading.Thread(target=lambda: _qqmusic_control("pause", "airplay"),
                         daemon=True).start()
    log("AirPlay paused -> local playback stays paused")


def _focus_schedule_end(reason: str) -> None:
    snap = _focus_snapshot()
    if snap["phase"] == "idle":
        return
    if not snap.get("end_at"):
        log(f"AirPlay session ending candidate ({reason})")
    _focus_set(end_at=time.monotonic() + END_DEBOUNCE_SEC)


def _focus_disconnect(reason: str) -> None:
    snap = _focus_snapshot()
    if snap["phase"] == "idle":
        return
    _focus_set(connected=False, end_at=time.monotonic() + END_DEBOUNCE_SEC)
    if snap["phase"] == "audio":
        _focus_set(playing=False, paused=True)


def _focus_airplay_end(reason: str = "") -> None:
    snap = _focus_snapshot()
    if snap["phase"] == "idle" and not snap["connected"]:
        return
    preempt = bool(snap.get("local_preempt"))
    try:
        _set_uxplay_mute(False)
        _set_uxplay_volume(100)
    except Exception:
        pass
    _focus_set(phase="idle", connected=False, playing=False, paused=False,
               last_audio=0.0, progress_seen=False, elapsed=0.0, duration=0.0,
               volume=100, volume_override=False,
               end_at=0.0, muted=False, mute_reason="", ducked=False,
               local_preempt=False, local_takeover_until=0.0,
               command_hold_until=0.0,
               dacp_id="", active_remote="", remote="", dacp_ready=False)
    _clear_airplay_media()
    _dacp_host.update(host="", port=0, at=0.0, ok=False)
    _safe_unlink(_yield_flag_path())
    _safe_unlink(DACP_PATH)
    if preempt:
        log(f"AirPlay ended ({reason}) -> returning audio to local music")
        threading.Thread(target=lambda: _qqmusic_control("resume", "airplay"),
                         daemon=True).start()
    else:
        log(f"AirPlay ended ({reason})")


def _on_client_connected() -> None:
    snap = _focus_snapshot()
    if snap["phase"] == "idle" and not snap["connected"]:
        _clear_airplay_media()
    _focus_set(connected=True, end_at=0.0)
    _read_dacp()


def _uxplay_lines(stream):
    """逐字符切行，兼容 UxPlay 进度行只发 \\r 不发 \\n 的情况。

    `for line in proc.stdout` 只按 \\n 切分，音频进度（\\r 结尾）会一直
    攒在缓冲区里，导致 last_audio 长时间不更新、被误判为“已暂停”。
    """
    if not hasattr(stream, "read"):
        yield from stream
        return
    buf = []
    binary = False
    while True:
        ch = stream.read(1)
        if ch == "" or ch == b"":
            if buf:
                yield b"".join(buf).decode("utf-8", "replace") if binary else "".join(buf)
            return
        if ch in ("\r", "\n", b"\r", b"\n"):
            if buf:
                yield b"".join(buf).decode("utf-8", "replace") if binary else "".join(buf)
                buf = []
        else:
            binary = isinstance(ch, bytes)
            buf.append(ch)


def _handle_uxplay_line(line: str) -> None:
    s = line.strip()
    if not s:
        return
    if "AirPlay volume" in s:
        m = _VOLUME_RE.search(s)
        if m:
            try:
                pct = max(0, min(100, int(m.group(1))))
            except (TypeError, ValueError):
                return
            # 手机滑块与设备主音量统一成同一层：不再改 UxPlay 流增益。
            _apply_phone_volume(pct)
        return
    if "audio progress (min:sec)" in s:
        m = _PROGRESS_RE.search(s)
        if m:
            pos = int(m.group(1)) * 60 + int(m.group(2))
            dur = int(m.group(3)) * 60 + int(m.group(4))
            _note_airplay_progress(pos, dur)
            _focus_airplay_progress(pos, dur)
        return
    if s.startswith("Remote:"):
        addr = s.split(":", 1)[1].strip()
        if addr:
            _focus_set(remote=addr)
        return
    if "raop_rtp starting audio" in s or "Begin streaming to GStreamer audio pipeline" in s:
        _focus_airplay_start()
        return
    if s.startswith("Accepted IPv") or "Client identified" in s or "connection request" in s:
        _on_client_connected()
        return
    if s.startswith("Open connections:"):
        try:
            n = int(s.split(":", 1)[1].strip())
        except Exception:
            return
        if n == 0:
            _focus_disconnect("open-connections-0")
        elif n > 0:
            _on_client_connected()
        return
    if (
        "End streaming to GStreamer audio pipeline" in s
        or "raop_rtp exiting" in s
        or "lost connection with client" in s
        or "ntp timeout" in s
        or "Resetting" in s
        or "Connection closed on socket" in s
    ):
        _focus_schedule_end(s[:80])
        return
    if "raop_rtp_mirror starting mirroring" in s or "Begin streaming to GStreamer video pipeline" in s:
        _focus_set(phase="mirror", connected=True, playing=False, paused=False, end_at=0.0)
        return
    if "raop_rtp_mirror" in s and (
        "closed" in s or "exiting" in s or "no longer true" in s
    ):
        _focus_schedule_end("mirror-stopped")
        return
    if "End streaming to GStreamer video pipeline" in s:
        _focus_schedule_end("video-end")
        return


def _airplay_control(action: str, source: str = "", volume=None) -> dict:
    if action == "status":
        return {"ok": True, **_focus_snapshot()}
    snap = _focus_snapshot()
    if action == "takeover":
        if snap["phase"] not in ("audio", "mirror"):
            return {"ok": True, "airplay": False}
        if snap["phase"] == "mirror":
            if _set_uxplay_mute(True):
                _focus_set(muted=True, mute_reason="local", playing=False, paused=True)
                return {"ok": True, "airplay": True, "dacp": False, "fallback": "mute"}
            return {"ok": True, "airplay": False}
        if snap["playing"]:
            if _dacp_command("pause"):
                _focus_set(playing=False, paused=True, local_preempt=True,
                           local_takeover_until=time.monotonic() + 3.0)
                return {"ok": True, "airplay": True, "dacp": True}
            if _set_uxplay_mute(True):
                _focus_set(playing=False, paused=True, muted=True,
                           mute_reason="local", local_preempt=True,
                           local_takeover_until=time.monotonic() + 3.0)
                return {"ok": True, "airplay": True, "dacp": False,
                        "fallback": "mute",
                        "message": "已静音 AirPlay（手机可能仍显示在播放）"}
            return {"ok": False, "error": "mute", "message": "无法暂停 AirPlay"}
        return {"ok": True, "airplay": True}
    if action == "volume":
        if not (snap["connected"] and snap["phase"] in ("audio", "mirror")):
            return {"ok": False, "error": "no-session",
                    "message": "当前没有 AirPlay 会话"}
        if isinstance(volume, bool) or not isinstance(volume, (int, float)):
            return {"ok": False, "error": "bad-volume",
                    "message": "音量参数无效"}
        pct = max(0, min(100, int(round(float(volume)))))
        if not _set_master_volume(pct):
            return {"ok": False, "error": "volume", "airplay_hold": True,
                    "message": "无法调整音量"}
        _focus_set(volume=pct, volume_override=False)
        return {"ok": True, "airplay": True, "volume": pct}
    if action in ("pause", "playpause", "toggle", "play", "resume",
                  "next", "prev", "previous", "stop"):
        if not (snap["connected"] and snap["phase"] in ("audio", "mirror")):
            return {"ok": False, "error": "no-session",
                    "message": "当前没有 AirPlay 会话"}
        cmd_map = {
            "pause": "pause", "playpause": "playpause", "toggle": "playpause",
            "play": "play", "resume": "play", "next": "nextitem",
            "prev": "previtem", "previous": "previtem", "stop": "stop",
        }
        if not _dacp_command(cmd_map[action]):
            return {"ok": False, "error": "dacp", "airplay_hold": True,
                    "message": "无法控制 AirPlay，请在手机上操作"}
        if action in ("pause", "stop"):
            _focus_set(playing=False, paused=True,
                       command_hold_until=time.monotonic() + 3.0)
        else:
            _focus_set(playing=True, paused=False, last_audio=time.monotonic(),
                       progress_seen=True, command_hold_until=0.0)
        return {"ok": True, "airplay": True}
    if action in ("release", "unduck"):
        if snap.get("muted"):
            _set_uxplay_mute(False)
            _focus_set(muted=False, mute_reason="")
        _set_uxplay_volume(100)
        return {"ok": True}
    if action == "duck":
        _set_uxplay_volume(25)
        _focus_set(ducked=True)
        return {"ok": True}
    return {"ok": False, "error": "unknown-action"}


class _CtlHandler(http.server.BaseHTTPRequestHandler):
    server_version = "thinksmart-airplay-ctl/1"

    def log_message(self, *args):
        return

    def _send(self, obj: dict, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?", 1)[0] == "/status":
            self._send({"ok": True, **_focus_snapshot()})
        else:
            self._send({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/control":
            self._send({"ok": False, "error": "not found"}, 404)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 4096)).decode("utf-8") or "{}")
        except Exception:
            self._send({"ok": False, "error": "bad json"}, 400)
            return
        action = str(body.get("action") or "").lower().strip()
        self._send(_airplay_control(action, str(body.get("source") or ""),
                                    body.get("volume")))


def _start_control_server() -> None:
    global _ctl_server_started
    if _ctl_server_started:
        return
    try:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", CONTROL_PORT), _CtlHandler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True,
                         name="airplay-ctl").start()
        _ctl_server_started = True
        log(f"control server on 127.0.0.1:{CONTROL_PORT}")
    except Exception as exc:
        log(f"control server failed: {exc}")


def _focus_watchdog(stop_event: threading.Event) -> None:
    last_write = time.monotonic()
    while not stop_event.wait(0.5):
        snap = _focus_snapshot()
        now = time.monotonic()
        # 暂停时没有进度行，也要保持会话快照新鲜（客户端用 6s 过期判断）。
        if snap["phase"] != "idle" and now - last_write > 2.0:
            _write_session()
            last_write = now
        if snap["phase"] == "audio":
            # 设备音量键 / 语音 / 手工 wpctl 改了主音量：同步回 AirPlay 会话，
            # 音乐页和全屏页的进度条才会跟真实音量一致。
            master = _get_master_volume()
            if master is not None and master != snap.get("volume"):
                _focus_set(volume=master, volume_override=False)
                snap = _focus_snapshot()
            # 没有元数据的新曲（如部分抖音片段）：清掉上一首残留信息与封面。
            _poll_airplay_meta_watch(True)
        if (snap["connected"] and snap["phase"] == "audio"
                and snap["playing"] and snap.get("progress_seen")):
            last = float(snap.get("last_audio") or 0.0)
            if last and now - last > AUDIO_PAUSE_SEC:
                _focus_airplay_pause()
        end_at = float(snap.get("end_at") or 0.0)
        if end_at and now >= end_at:
            _focus_airplay_end("debounced")
        elif snap["connected"] and snap["phase"] == "audio" and not snap.get("dacp_ready"):
            _read_dacp()
        if (snap.get("muted") and snap.get("mute_reason") == "alarm"
                and not _alarm_active()):
            _set_uxplay_mute(False)
            _focus_set(muted=False, mute_reason="")


def pause_conflicting_media(force: bool = False) -> None:
    """AirPlay 接管时异步暂停本地音乐/蓝牙/小智语音，但绝不打断闹钟。

    闹钟由 _focus_airplay_start() 单独处理：只暂停/静音手机，不动本机闹钟。
    """
    global _last_pause_ts
    now = time.monotonic()
    if not force and _last_pause_ts > 0.0 and now - _last_pause_ts < 2.0:
        return
    _last_pause_ts = now

    def _worker():
        pause_bluetooth_media()
        targets = [
            ("http://127.0.0.1:8091/api/music/control", b'{"action":"pause","source":"airplay"}', {"Content-Type": "application/json"}),
            ("http://127.0.0.1:8095/api/home/messages/play", b'{"stop":true}', {"Content-Type": "application/json", "Host": "127.0.0.1:8095"}),
            ("http://127.0.0.1:8095/api/home/voice_reply", b'{"action":"cancel"}', {"Content-Type": "application/json", "Host": "127.0.0.1:8095"}),
            ("http://127.0.0.1:8090/api/end", b"{}", {"Content-Type": "application/json"}),
        ]
        if os.path.lexists("/run/systemd/units/invocation:thinksmart-tutor.service"):
            targets.insert(3, ("http://127.0.0.1:8096/api/tutor/voice_record", b'{"action":"cancel"}', {"Content-Type": "application/json", "Host": "127.0.0.1:8096"}))
        for url, payload, hdrs in targets:
            try:
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers=hdrs,
                    method="POST",
                )
                with _NO_PROXY_OPENER.open(req, timeout=1.2) as r:
                    r.read(64)
            except urllib.error.HTTPError as e:
                try:
                    e.close()
                except Exception:
                    pass
            except Exception:
                pass
        if MIRROR_FLAG_PATH.exists():
            set_screen_hold(True, require_mirror=True)

    threading.Thread(target=_worker, daemon=True).start()


AIRPLAY_TUNE_BIN = "/usr/local/sbin/thinksmart-airplay-tune"
YIELD_AIRPLAY_FLAG = RUNTIME_DIR / "qqmusic-yield-airplay"


def _audio_flag_path() -> Path:
    return MIRROR_FLAG_PATH.with_name("uxplay-audio-active")


def _yield_flag_path() -> Path:
    return MIRROR_FLAG_PATH.with_name("qqmusic-yield-airplay")


def _pulse_env() -> dict:
    env = dict(os.environ)
    env.setdefault('XDG_RUNTIME_DIR', str(RUNTIME_DIR))
    env.setdefault('PULSE_SERVER', f"unix:{RUNTIME_DIR}/pulse/native")
    return env


def _uxplay_sink_input():
    """找出 uxplay 那条 sink-input 的编号（靠 application.process.binary 精确匹配）。"""
    try:
        out = subprocess.run(['pactl', 'list', 'sink-inputs'], capture_output=True,
                             text=True, timeout=3, env=_pulse_env()).stdout
    except Exception:
        return None
    cur = None
    for line in out.splitlines():
        s = line.strip()
        if s.startswith('Sink Input #'):
            cur = s.split('#', 1)[1].split()[0].strip()
        elif s.startswith('application.process.binary = "uxplay"') and cur:
            return cur
    return None


def _set_uxplay_mute(on: bool) -> bool:
    """只静音/取消静音 uxplay 的音频流，不动连接 —— 这样手机随时能接管。"""
    idx = _uxplay_sink_input()
    if not idx:
        return False
    try:
        subprocess.run(['pactl', 'set-sink-input-mute', idx, '1' if on else '0'],
                       capture_output=True, timeout=3, env=_pulse_env())
        return True
    except Exception:
        return False


def _set_uxplay_volume(pct: int) -> bool:
    """调整 uxplay sink-input 音量（duck/unduck 用），不动连接和手机音量。"""
    idx = _uxplay_sink_input()
    if not idx:
        return False
    try:
        pct = max(0, min(100, int(pct)))
        subprocess.run(['pactl', 'set-sink-input-volume', idx, f'{pct}%'],
                       capture_output=True, timeout=3, env=_pulse_env())
        return True
    except Exception:
        return False


VOLUME_CTL_URL = "http://127.0.0.1:8090/api/volume"
_VOLUME_OUT_RE = re.compile(r"Volume:\s*([\d.]+)")


def _get_master_volume() -> int | None:
    """读默认输出（设备主音量）百分比；百分比是设备音量键、语音和 UI 共用的一层。"""
    try:
        env = _pulse_env()
        out = subprocess.run(['wpctl', 'get-volume', '@DEFAULT_AUDIO_SINK@'],
                             capture_output=True, text=True, timeout=2,
                             env=env).stdout
        m = _VOLUME_OUT_RE.search(out)
        if m:
            return max(0, min(100, int(round(float(m.group(1)) * 100))))
    except Exception:
        pass
    return None


def _set_master_volume(pct: int) -> bool:
    """设置默认输出主音量：优先走客户端音量接口（会和硬件音量状态同步），失败再直接 wpctl。"""
    pct = max(0, min(100, int(pct)))
    try:
        req = urllib.request.Request(
            VOLUME_CTL_URL,
            data=json.dumps({"volume": pct}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _NO_PROXY_OPENER.open(req, timeout=1.5) as r:
            res = json.loads(r.read(512).decode("utf-8", "replace"))
            if isinstance(res, dict) and res.get("ok") is True:
                return True
    except Exception:
        pass
    try:
        r = subprocess.run(
            ['wpctl', 'set-volume', '@DEFAULT_AUDIO_SINK@', f'{pct / 100:.2f}'],
            capture_output=True, timeout=2, env=_pulse_env(),
        )
        return r.returncode == 0
    except Exception:
        return False


def _apply_phone_volume(pct: int) -> None:
    """手机 AirPlay 滑块的音量落到设备主音量，保持单一音量层。"""
    if _alarm_active():
        return
    snap = _focus_snapshot()
    # 本机让位（本地音乐/闹钟占用出声）时手机滑块不应改到本地音乐的主音量。
    if (snap.get("muted") and snap.get("mute_reason") in ("local", "alarm")):
        return
    if snap.get("local_preempt") and snap.get("phase") == "audio" and not snap.get("playing"):
        return
    if _get_master_volume() != pct:
        _set_master_volume(pct)
    _focus_set(volume=pct, volume_override=False)


def set_audio_active(active: bool) -> None:
    """兼容旧标志文件的写入/清理；音频焦点状态由 _write_session() 维护。"""
    afp = _audio_flag_path()
    try:
        with _screen_lock:
            if not active:
                afp.unlink(missing_ok=True)
                return
            atmp = afp.with_name(f".{afp.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            created = False
            try:
                if afp.is_symlink():
                    raise OSError("Refusing symlink audio flag")
                afd = os.open(atmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644)
                created = True
                with os.fdopen(afd, "w", encoding="utf-8") as af:
                    os.fchmod(af.fileno(), 0o644)
                    if os.getuid() == 0:
                        try:
                            os.fchown(af.fileno(), 1000, 1000)
                        except OSError:
                            pass
                    af.write("1\n")
                if afp.is_symlink():
                    raise OSError("Refusing symlink audio flag")
                os.replace(atmp, afp)
            finally:
                if created:
                    try:
                        atmp.unlink(missing_ok=True)
                    except OSError:
                        pass
    except Exception:
        pass


def set_screen_hold(hold: bool, require_mirror: bool = False) -> None:
    tmp = HINT_PATH.with_name(f".{HINT_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    created = False
    try:
        with _screen_lock:
            if require_mirror and not MIRROR_FLAG_PATH.exists():
                return
            if hold:
                mtmp = MIRROR_FLAG_PATH.with_name(f".{MIRROR_FLAG_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                mcreated = False
                try:
                    if MIRROR_FLAG_PATH.is_symlink():
                        raise OSError("Refusing symlink mirror flag")
                    mfd = os.open(mtmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644)
                    mcreated = True
                    with os.fdopen(mfd, "w", encoding="utf-8") as mf:
                        os.fchmod(mf.fileno(), 0o644)
                        if os.getuid() == 0:
                            try:
                                os.fchown(mf.fileno(), 1000, 1000)
                            except OSError:
                                pass
                        mf.write("1\n")
                    if MIRROR_FLAG_PATH.is_symlink():
                        raise OSError("Refusing symlink mirror flag")
                    os.replace(mtmp, MIRROR_FLAG_PATH)
                finally:
                    if mcreated:
                        try:
                            mtmp.unlink(missing_ok=True)
                        except OSError:
                            pass
            else:
                MIRROR_FLAG_PATH.unlink(missing_ok=True)
                if INTERCOM_FLAG_PATH.exists():
                    log("intercom call active -> keeping screen hold")
                    return
            data = {}  # 2026-11-06: no invented brightness/idle defaults; idle-blanker applies its own
            if HINT_PATH.exists() and not HINT_PATH.is_symlink():
                try:
                    loaded = json.loads(_read_regular_file(HINT_PATH))
                    if isinstance(loaded, dict):
                        data.update(loaded)
                except Exception:
                    pass
            data["seq"] = time.time_ns()
            data["hold"] = bool(hold)
            data["why"] = "airplay"
            idle_val = data.get("idle")
            if not hold and type(idle_val) is int and idle_val > 0:
                data["after"] = idle_val
            else:
                data.pop("after", None)
            if HINT_PATH.is_symlink():
                raise OSError("Refusing symlink screen hint")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644)
            created = True
            with os.fdopen(fd, "w", encoding="utf-8") as tf:
                os.fchmod(tf.fileno(), 0o644)
                if os.getuid() == 0:
                    try:
                        os.fchown(tf.fileno(), 1000, 1000)
                    except OSError:
                        pass
                tf.write(json.dumps(data))
            if HINT_PATH.is_symlink():
                raise OSError("Refusing symlink screen hint")
            os.replace(tmp, HINT_PATH)
            if hold and BACKLIGHT_PATH.exists() and not BACKLIGHT_PATH.is_symlink():
                try:
                    cur_bl = int(BACKLIGHT_PATH.read_text(encoding="utf-8").strip())
                    if cur_bl <= 10:
                        ts_now = time.time()
                        sunrise_active = False
                        try:
                            sr = json.loads(_read_regular_file(RUNTIME_DIR / "thinksmart-sunrise.json"))
                            if isinstance(sr, dict) and "stopped" not in sr:
                                st, ramp, shold = sr.get("start"), sr.get("ramp"), sr.get("hold")
                                if (
                                    all(type(v) in (int, float) and math.isfinite(v) for v in (st, ramp, shold))
                                    and 0 < ramp <= 3600 and 0 <= shold <= 7200 and st <= ts_now < st + ramp + shold
                                ):
                                    sunrise_active = True
                        except Exception:
                            pass
                        night_low = False
                        if not sunrise_active:
                            try:
                                nv = json.loads(_read_regular_file(RUNTIME_DIR / "thinksmart-night-view"))
                                if isinstance(nv, dict) and type(nv.get("until")) in (int, float) and ts_now < nv["until"]:
                                    night_low = True
                            except Exception:
                                pass
                            if not night_low:
                                lt = time.localtime(ts_now)
                                night_low = (0, 0) <= (lt.tm_hour, lt.tm_min) < (6, 30)
                        if night_low:
                            target_bl = 1400
                        else:
                            mode_d = {}
                            try:
                                m = json.loads(_read_regular_file(Path("/var/lib/thinksmart-monitor/display.json")))
                                if isinstance(m, dict):
                                    mode_d = m
                            except Exception:
                                pass
                            b = hint_brightness(data)
                            valid_b = b is not None
                            anchor = mode_d.get("anchor")
                            anchor_b = b if valid_b else 100
                            is_auto = mode_d.get("auto") is True and type(anchor) in (int, float) and math.isfinite(anchor) and anchor == anchor_b
                            target_bl = None
                            if is_auto and mode_d and Path("/var/lib/thinksmart-monitor/display.json").is_file():
                                try:
                                    als_d = json.loads(_read_regular_file(RUNTIME_DIR / "thinksmart-als.json", 4096))
                                    lux = als_lux(als_d, wake=True)
                                    if lux is not None:
                                        curve = ((0.1, 0), (0.35, 25), (1.0, 45), (4.0, 70), (15.0, 100))
                                        pct = float(curve[-1][1])
                                        if lux <= curve[0][0]:
                                            pct = float(curve[0][1])
                                        else:
                                            for x0, x1 in zip(curve, curve[1:]):
                                                if x0[0] <= lux <= x1[0]:
                                                    t = (math.log10(lux) - math.log10(x0[0])) / (math.log10(x1[0]) - math.log10(x0[0]))
                                                    pct = x0[1] + (x1[1] - x0[1]) * t
                                                    break
                                        target_bl = panel_backlight(pct)
                                except Exception:
                                    pass
                            if not is_auto and valid_b:
                                target_bl = panel_backlight(b)
                            if target_bl is None:
                                target_bl = 1600 if is_auto else 2000
                                for ub_path in (RUNTIME_DIR / "user_brightness", Path("/tmp/user_brightness")):
                                    if ub_path.exists() and not ub_path.is_symlink():
                                        try:
                                            v = int(_read_regular_file(ub_path, 64).strip())
                                            if 10 < v <= 4095:
                                                target_bl = v
                                                break
                                        except Exception:
                                            pass
                            if data.get("dim"):
                                target_bl = min(1600, target_bl)
                        if require_mirror and not MIRROR_FLAG_PATH.exists():
                            return
                        bl_str = f"{target_bl}\n"
                        if BACKLIGHT_PATH.is_symlink():
                            raise OSError("Refusing symlink backlight path")
                        try:
                            BACKLIGHT_PATH.write_text(bl_str, encoding="utf-8")
                        except PermissionError:
                            subprocess.run(
                                ["/usr/bin/sudo", "-n", "/usr/bin/tee", str(BACKLIGHT_PATH)],
                                input=bl_str,
                                text=True,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=2,
                            )
                except Exception:
                    pass
        log(f"screen hold -> {hold} (seq={data['seq']})")
    except Exception as exc:
        log(f"failed to update screen hint: {exc}")
    finally:
        if created:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


def set_webkit_paused(paused: bool) -> None:
    if not paused and INTERCOM_FLAG_PATH.exists():
        log("intercom call active -> keeping Kiosk+WebKit paused")
        return
    screen_blanked = False
    if not paused and BACKLIGHT_PATH.exists() and not BACKLIGHT_PATH.is_symlink():
        try:
            screen_blanked = int(BACKLIGHT_PATH.read_text(encoding="utf-8").strip()) <= 10
        except Exception:
            screen_blanked = False

    sig = signal.SIGSTOP if paused else signal.SIGCONT
    my_pid = os.getpid()
    signaled = []
    try:
        entries = os.scandir("/proc")
    except Exception:
        entries = None
    if entries is not None:
        with entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                try:
                    pid = int(entry.name)
                    if pid == my_pid or entry.stat(follow_symlinks=False).st_uid != MY_UID:
                        continue
                    with open(os.path.join(entry.path, "cmdline"), "rb") as f:
                        parts = f.read(512).split(b"\x00")[:4]
                    raw0 = parts[0] if parts else b""
                    is_webproc = raw0 == b"WebKitWebProcess" or raw0.endswith(b"/WebKitWebProcess")
                    is_net_or_kiosk = (
                        raw0 == b"WebKitNetworkProcess"
                        or raw0.endswith(b"/WebKitNetworkProcess")
                        or any(
                            p == b"/usr/local/bin/thinksmart-kiosk.py" or p.endswith(b"/thinksmart-kiosk.py")
                            for p in parts[1:4]
                        )
                    )
                    if is_webproc and screen_blanked and not paused:
                        continue
                    if is_webproc or is_net_or_kiosk:
                        try:
                            with open(os.path.join(entry.path, "stat"), "r", encoding="utf-8", errors="ignore") as f:
                                stat_txt = f.read(256)
                            if ")" in stat_txt:
                                pstate = stat_txt.rsplit(")", 1)[1].split(None, 1)[0]
                                if paused and pstate in ("T", "t", "Z", "X"):
                                    continue
                                if not paused and pstate not in ("T", "t"):
                                    continue
                        except OSError:
                            pass
                        os.kill(pid, sig)
                        signaled.append(pid)
                except Exception:
                    pass
    if signaled:
        log(
            f"background Kiosk+WebKit ({signaled}) -> "
            f"{'PAUSED (SIGSTOP)' if paused else 'RESUMED (SIGCONT)'}"
        )


def ensure_discovery() -> None:
    """Check the system daemon only while starting this user-enabled receiver."""
    try:
        result = subprocess.run(
            ["/usr/bin/sudo", "-n", AIRPLAY_TUNE_BIN, "discovery"],
            capture_output=True, text=True, timeout=25, check=False,
        )
        if result.returncode:
            log(f"Avahi check failed ({result.returncode}): {result.stderr.strip()[:200]}")
        elif result.stdout.strip():
            log(result.stdout.strip()[:200])
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"Avahi check unavailable: {exc}")


def discovery_failed(line: str) -> bool:
    # UxPlay 1.74 exits with status 0 even on DNSServiceRegister failure.
    return ("dnssd_register_" in line and "failed" in line) or "No DNS-SD Server found" in line


def apply_system_tuning() -> None:
    try:
        r = subprocess.run(
            ["/usr/bin/sudo", "-n", AIRPLAY_TUNE_BIN, "init"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        if r.returncode == 0:
            log("applied IRQ isolation + RPS + schedutil 10ms + Weston/ir3q0 nice -15")
        else:
            log(f"system tuning helper returned {r.returncode}")
    except Exception as exc:
        log(f"system tuning warning: {exc}")


def set_hardware_turbo(active: bool, uxplay_pid: int = 0, timeout: float = 3) -> None:
    mode = "on" if active else "off"
    args = ["/usr/bin/sudo", "-n", AIRPLAY_TUNE_BIN, "turbo", mode]
    if active and uxplay_pid > 0:
        args.append(str(int(uxplay_pid)))
    try:
        r = subprocess.run(
            args,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        if r.returncode == 0:
            gov = "performance" if active else "schedutil"
            gpu_mhz = 650 if active else 19
            log(f"hardware turbo -> CPU={gov}, Adreno506_min={gpu_mhz}MHz, uxplay_pid={uxplay_pid}")
        else:
            log(f"hardware turbo helper ({mode}) returned {r.returncode}")
    except Exception as exc:
        log(f"failed to set hardware turbo ({active}): {exc}")


# 2026-12-19 Claude：turbo 助手要逐个扫 /proc，8 寸上关一次要 3 秒多。以前在读 uxplay 输出的线程里同步跑、
# 3 秒超时只杀掉 sudo，剩下的脚本在后台接着改优先级，开关前后两次还会交错，投屏结束后小智可能一直被压在 CPU7。
# 现在交给一个后台线程按顺序跑完，只执行最后一次请求，读输出的线程不再卡住。
_turbo_cv = threading.Condition()
_turbo_want: tuple[bool, int] | None = None
_turbo_busy = False
_turbo_thread: threading.Thread | None = None
TURBO_HELPER_TIMEOUT = 30.0


def _turbo_worker() -> None:
    global _turbo_want, _turbo_busy
    while True:
        with _turbo_cv:
            while _turbo_want is None:
                _turbo_cv.wait()
            want, _turbo_want = _turbo_want, None
            _turbo_busy = True
        try:
            set_hardware_turbo(want[0], want[1], timeout=TURBO_HELPER_TIMEOUT)
        finally:
            with _turbo_cv:
                _turbo_busy = False
                _turbo_cv.notify_all()


def request_hardware_turbo(active: bool, uxplay_pid: int = 0) -> None:
    global _turbo_want, _turbo_thread
    with _turbo_cv:
        _turbo_want = (bool(active), int(uxplay_pid or 0))
        if _turbo_thread is None or not _turbo_thread.is_alive():
            _turbo_thread = threading.Thread(target=_turbo_worker, daemon=True, name="hw-turbo")
            _turbo_thread.start()
        _turbo_cv.notify_all()


def flush_hardware_turbo(timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    with _turbo_cv:
        while _turbo_want is not None or _turbo_busy:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            _turbo_cv.wait(left)
    return True


def boost_process_priority(pid: int) -> None:
    try:
        subprocess.run(
            ["/usr/bin/sudo", "-n", AIRPLAY_TUNE_BIN, "boost", str(int(pid))],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except Exception:
        pass


def wait_for_wayland(timeout_sec: int = 60, stop_event: threading.Event | None = None) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return
        if WAYLAND_SOCKET.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(0.5)
                    s.connect(str(WAYLAND_SOCKET))
                return
            except Exception:
                pass
        if stop_event is not None:
            if stop_event.wait(0.3):
                return
        else:
            time.sleep(0.3)
    if stop_event is None or not stop_event.is_set():
        log(f"warning: {WAYLAND_SOCKET} not connectable after {timeout_sec}s; proceeding anyway")


def wayland_inode() -> int:
    try:
        return WAYLAND_SOCKET.stat().st_ino
    except Exception:
        return 0


def _proc_rss_mb(pid: int) -> int:
    try:
        raw = Path(f"/proc/{int(pid)}/statm").read_text(encoding="utf-8", errors="replace").split()
        if len(raw) >= 2:
            return (int(raw[1]) * os.sysconf("SC_PAGE_SIZE")) // (1024 * 1024)
    except (OSError, ValueError):
        pass
    return 0


def start_wayland_watchdog(get_proc, interval: float = 5.0, stop_event: threading.Event | None = None, on_stop=None) -> None:
    """uxplay keeps one Wayland connection for its whole life. When thinksmart-kiosk restarts,
    Weston is replaced and that connection dies, so the next mirror session would fail. While
    nobody is mirroring, restart uxplay as soon as the Wayland socket is replaced.
    Also yield any active silent AirPlay session promptly when an intercom call starts or QQ Music starts,
    and recycle strictly idle uxplay if its RSS drifts high or during overnight quiet hours."""
    def _run():
        interval_f = max(0.05, float(interval))
        last_wl = time.monotonic()
        tracked_pid = 0
        proc_since = 0.0
        idle_since = 0.0
        while True:
            is_busy = MIRROR_FLAG_PATH.exists() or _audio_flag_path().exists()
            step = min(interval_f, 0.2 if is_busy else 1.0)
            if stop_event is not None:
                if stop_event.wait(step):
                    return
            else:
                time.sleep(step)
            proc, launch_ino = get_proc()
            now_m = time.monotonic()
            if proc is None or proc.poll() is not None:
                last_wl = now_m
                tracked_pid = 0
                proc_since = 0.0
                idle_since = 0.0
                continue
            if proc.pid != tracked_pid:
                tracked_pid = proc.pid
                proc_since = now_m
                idle_since = 0.0
            _safe_unlink(_yield_flag_path())
            if INTERCOM_FLAG_PATH.exists() and (MIRROR_FLAG_PATH.exists() or _audio_flag_path().exists()):
                log("intercom call active -> yielding AirPlay session")
                if on_stop is not None:
                    on_stop()
                stop_proc(proc)
                last_wl = time.monotonic()
                idle_since = 0.0
                continue
            strictly_idle = not MIRROR_FLAG_PATH.exists() and not _audio_flag_path().exists() and not INTERCOM_FLAG_PATH.exists()
            if strictly_idle:
                if idle_since <= 0.0:
                    idle_since = now_m
            else:
                idle_since = 0.0
            if now_m - last_wl >= interval_f:
                last_wl = now_m
                ino = wayland_inode()
                if ino and ino != launch_ino and not MIRROR_FLAG_PATH.exists() and not _audio_flag_path().exists():
                    log("Weston was restarted (Wayland socket replaced) -> restarting idle uxplay")
                    if on_stop is not None:
                        on_stop()
                    stop_proc(proc)
                    idle_since = 0.0
                    continue
                if strictly_idle and idle_since > 0.0 and (now_m - idle_since) >= 120.0:
                    rss_mb = _proc_rss_mb(proc.pid)
                    lt = time.localtime()
                    in_quiet = (lt.tm_hour == 3 and lt.tm_min >= 30) or (lt.tm_hour == 4)
                    age_s = (now_m - proc_since) if proc_since > 0.0 else 0.0
                    if rss_mb >= 110 or (in_quiet and age_s >= 86400.0 and rss_mb >= 64):
                        reason = f"rss={rss_mb}MB" if rss_mb >= 110 else f"quiet-24h rss={rss_mb}MB"
                        log(f"recycling idle uxplay ({reason})")
                        if on_stop is not None:
                            on_stop()
                        stop_proc(proc)
                        idle_since = 0.0

    threading.Thread(target=_run, daemon=True, name="wayland-watchdog").start()


CLIENT_CFG_PATH = "/home/ubuntu/.config/thinksmart-client/config.json"
HARDWARE_CONF_PATH = "/etc/thinksmart-hardware.json"
COMPATIBLE_PATH = Path("/proc/device-tree/compatible")


def get_airplay_name() -> str:
    def _clean(raw: object) -> str:
        s = str(raw or "").strip()
        s = "".join(ch for ch in s if ord(ch) >= 32 and ch != "\x7f").strip()
        if not s or s.startswith("-"):
            return ""
        return s[:48]

    try:
        if os.path.isfile(CLIENT_CFG_PATH) and not os.path.islink(CLIENT_CFG_PATH):
            with open(CLIENT_CFG_PATH, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
            if isinstance(cfg, dict):
                nm = _clean(cfg.get("airplay_name"))
                if nm:
                    return nm
    except Exception:
        pass
    env_nm = _clean(os.environ.get("THINKSMART_AIRPLAY_NAME", ""))
    if env_nm:
        return env_nm
    try:
        if os.path.isfile(HARDWARE_CONF_PATH) and not os.path.islink(HARDWARE_CONF_PATH):
            with open(HARDWARE_CONF_PATH, "r", encoding="utf-8") as fh:
                hw = json.load(fh)
            if isinstance(hw, dict) and str(hw.get("model") or "").strip().lower() == "sd-x501f":
                return "ThinkSmart M10"
    except Exception:
        pass
    return "ThinkSmart"


# 2026-12-19 Claude：iOS 27 起有的 iPhone 要接收端在 AirPlay features 里声明 bit 42（SupportsScreenMultiCodec，
# 即 uxplay 的 -h265）才发画面；不声明时 uxplay 打出 "received type 0x01 packet with no payload … bit 42 …"，
# 屏幕一直不出图（上游 FDH2/UxPlay#535）。看到这句就记下来、改用 -h265 重启，手机上再点一次屏幕镜像即可。
# config.json 的 airplay_h265（true/false）可手动强制；没设时按自动记录。
AIRPLAY_STATE_PATH = Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")) / "thinksmart-airplay.json"
H265_HINTS = ("SupportsScreenMultiCodec", "received type 0x01 packet with no payload")


def _read_client_cfg() -> dict:
    try:
        if os.path.isfile(CLIENT_CFG_PATH) and not os.path.islink(CLIENT_CFG_PATH):
            with open(CLIENT_CFG_PATH, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
            if isinstance(cfg, dict):
                return cfg
    except Exception:
        pass
    return {}


def h265_mode() -> bool:
    forced = _read_client_cfg().get("airplay_h265")
    if isinstance(forced, bool):
        return forced
    return _read_state().get("h265") is True


def _read_state() -> dict:
    try:
        with open(AIRPLAY_STATE_PATH, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        return st if isinstance(st, dict) else {}
    except Exception:
        return {}


def _save_state(**changes: object) -> bool:
    try:
        AIRPLAY_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = AIRPLAY_STATE_PATH.with_name(AIRPLAY_STATE_PATH.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({**_read_state(), **changes}, fh)
        os.replace(tmp, AIRPLAY_STATE_PATH)
        return True
    except Exception as exc:
        log(f"could not save the AirPlay state: {exc}")
        return False


def remember_h265() -> bool:
    return _save_state(h265=True, since=int(time.time()))


def needs_h265(line: str) -> bool:
    return any(h in line for h in H265_HINTS)


# 单入口按当前会话的机型协商尺寸。无兼容组件时，沿用原来的分入口策略。
# 只有不支持独立高清入口的设备才根据上次连接的机型切换尺寸。
PHONE_SIZE, MAC_SIZE = "1280x1280@60", "1280x800@60"
_SENDER_RE = re.compile(r"connection request from .*\(([^()]*)\) with deviceID")


def sender_is_mac(line: str) -> bool | None:
    """True for a Mac, False for an iPhone or iPad, None for any other line or device."""
    m = _SENDER_RE.search(line)
    if not m:
        return None
    if "Mac" in m.group(1):          # MacBookPro18,3 · Mac16,13 · iMac21,1 · Macmini9,1 · VirtualMac2,1
        return True
    return False if m.group(1).startswith(("iPhone", "iPad", "iPod")) else None


def ask_to_connect_again() -> None:
    """A line on the screen: the Mac was just cut off on purpose."""
    def _worker() -> None:
        try:
            req = urllib.request.Request("http://127.0.0.1:8090/api/airplay", data=b'{"reconnect":true}',
                                         headers={"Content-Type": "application/json"}, method="POST")
            with _NO_PROXY_OPENER.open(req, timeout=2) as r:
                r.read(64)
        except Exception:
            pass
    threading.Thread(target=_worker, daemon=True).start()


# 2026-12-19 Claude：/usr/local/bin/uxplay（1.74）缺失时会退回 apt 装的 /usr/bin/uxplay 1.68，
# 它不认识 -srgb / -nofreeze，一启动就报未知参数退出，AirPlay 永远起不来。按 -h 列出的参数去掉不认识的。
OPTIONAL_UXPLAY_FLAGS = {"-srgb": 1, "-nofreeze": 0, "-h265": 0, "-reset": 1, "-nohold": 0, "-taper": 0, "-db": 1, "-md": 1, "-ca": 1, "-dacp": 1, "-p": 0}
_uxplay_opts_cache: dict[str, frozenset[str]] = {}


def parse_uxplay_help(text: str) -> frozenset[str]:
    out = set()
    for raw in text.splitlines():
        s = raw.strip()
        if s.startswith("-") and len(s) > 1 and s[1].isalnum():
            out.add(s.split()[0].split("[")[0])
    return frozenset(out)


def uxplay_supported_options(binary: str) -> frozenset[str] | None:
    try:
        st = os.stat(binary)
    except OSError:
        return None
    key = f"{binary}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}"
    hit = _uxplay_opts_cache.get(key)
    if hit is not None:
        return hit
    env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}
    try:
        r = subprocess.run([binary, "-h"], capture_output=True, text=True, errors="replace", timeout=5, env=env)
    except Exception:
        return None
    opts = parse_uxplay_help((r.stdout or "") + "\n" + (r.stderr or ""))
    if len(opts) < 15 or "-n" not in opts:
        return None
    _uxplay_opts_cache.clear()
    _uxplay_opts_cache[key] = opts
    return opts


def drop_unsupported_options(cmd: list[str], supported: frozenset[str] | None) -> list[str]:
    if not supported:
        return cmd
    out: list[str] = []
    i = 0
    while i < len(cmd):
        arg = cmd[i]
        n_vals = OPTIONAL_UXPLAY_FLAGS.get(arg)
        if n_vals is not None and arg not in supported:
            i += 1 + n_vals
            continue
        out.append(arg)
        i += 1
    return out


def mac_hd_hardware() -> bool:
    """Accept the two 1280x800 View profiles, including stock M8s without an overlay."""
    try:
        hardware = json.loads(_read_regular_file(Path(HARDWARE_CONF_PATH)))
    except FileNotFoundError:
        # The stock M8 has no /etc/thinksmart-hardware.json. Do not treat every
        # missing hardware descriptor as a View or override a malformed profile.
        return "lenovo,cd-18781y" in _read_regular_file(COMPATIBLE_PATH).split("\0")
    return isinstance(hardware, dict) and hardware.get("model") in ("sd-x501f", "cd-18781y")


def mac_hd_supported() -> bool:
    """Expose the wide receiver based on local capabilities, regardless of sender."""
    try:
        if not mac_hd_hardware():
            return False
    except (OSError, ValueError):
        return False
    required = {"-m", "-fps", "-s"}
    return required.issubset(uxplay_supported_options(UXPLAY_BIN) or ())


def build_cmd(h265: bool = False, for_mac: bool = False, *, mac_hd: bool = False) -> list[str]:
    mac = get_deterministic_mac()
    name = get_airplay_name()
    convert = ""
    sink = "waylandsink fullscreen=true"
    parser = "h264parse config-interval=-1"
    offset_ns = 40_000_000
    fps = 60 if mac_hd else 30
    if mac_hd:
        # UxPlay negotiates size and frame rate before the wrapper knows the model.
        # A separate device ID keeps the phone's first connection at its normal size.
        mac = f"{int(mac[:2], 16) ^ 0x80:02x}" + mac[2:]
        name = name.encode("utf-8")[:40].decode("utf-8", "ignore").rstrip() + " Mac HD"
        for_mac, h265 = True, False
        # With this Mac's H.264 stream slice workers leave one core saturated.
        # Supply the negotiated rate for libav's latency calculation only. Keep
        # the sender's timestamps, including pauses and variable frame intervals.
        frame_threads = 2
        threads = f"thread-type=frame max-threads={frame_threads}"
        parser += f" ! capssetter join=true replace=false caps=video/x-h264,framerate={fps}/1"
        # avdec_h264 reports one frame per worker to the live pipeline.
        # Account for that inside the existing 40 ms video offset.
        offset_ns -= frame_threads * 1_000_000_000 // fps
        # Convert after rotation. Passing full-range YUV directly to this panel's
        # Wayland path clips the first and last steps of the Mac's grayscale ramp.
        convert = " ! videoconvert n-threads=3 dither=none ! video/x-raw,format=BGRx,colorimetry=sRGB"
        # The kiosk shell already fills the screen. Forcing it before window creation fails.
        sink = "waylandsink"
    else:
        # 普通入口保持原策略。H.265 单切片视频用四线程按帧解码，H.264 优先低延迟。
        threads = "thread-type=frame max-threads=4" if h265 else "thread-type=slice max-threads=4"
    cmd = [
        "/usr/bin/stdbuf", "-oL", "-eL",
        UXPLAY_BIN,
        "-n", name,
        "-nh",
        "-m", mac,
        "-srgb", "no",
        "-s", MAC_SIZE if for_mac else PHONE_SIZE,
        "-fps", str(fps),
        "-vsync", "40",
        "-vp", parser,
        "-vd", f"avdec_h264 {threads} output-corrupt=false discard-corrupted-frames=true qos=false",
        "-vc", (
            # At 60 fps even 80 ms of A/V scheduling needs five slots. Leaking here
            # discards frames while the sink is still waiting for their presentation time.
            "queue max-size-buffers=6 max-size-bytes=0 max-size-time=0 ! "
            "videoflip name=autoflip ! "
            "videocrop name=autocrop ! "
            # Keep autocrop active, but rename off "autopar" so libuxplay_autorotate.so
            # leaves pixel-aspect-ratio at 1/1 instead of squishing landscape into 16:10.
            "capssetter name=fixpar join=true replace=false "
            "caps=video/x-raw,pixel-aspect-ratio=1/1" + convert
        ),
        "-vs", f"{sink} ts-offset={offset_ns} max-lateness=-1 qos=false enable-last-sample=false",
        "-as", "pulsesink",
        "-md", str(RUNTIME_DIR / "airplay-meta.txt"),
        "-ca", str(RUNTIME_DIR / "airplay-cover.jpg"),
        "-dacp", str(DACP_PATH),
        "-taper",
        # 把 UxPlay 内部 GStreamer 衰减压到约 0 dB（静音仍为 0），音量只由设备主音量控制，
        # 避免手机滑块、UxPlay 增益、主音量三层相乘导致滑块与实际响度不一致。
        "-db", "-0.001:0",
        *([] if mac_hd else ["-nohold"]),
        "-nofreeze",
        "-reset", "30",
        "-p",
    ]
    if h265:
        cmd.append("-h265")
    return drop_unsupported_options(cmd, uxplay_supported_options(UXPLAY_BIN))


def _acquire_stdout_owner(proc: subprocess.Popen) -> None:
    _stdout_owner_tid[id(proc)] = threading.get_ident()


def _release_stdout_owner(proc: subprocess.Popen) -> None:
    _stdout_owner_tid.pop(id(proc), None)


_stdout_owner_tid: dict[int, int] = {}


def stop_proc(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            except Exception:
                pass
    finally:
        out_p = getattr(proc, "stdout", None)
        owner_tid = _stdout_owner_tid.get(id(proc))
        if out_p is not None and (owner_tid is None or owner_tid == threading.get_ident()):
            try:
                out_p.close()
            except Exception:
                pass


def _audio_start(line: str) -> bool:
    return "raop_rtp starting audio" in line or "Begin streaming to GStreamer audio pipeline" in line


def _mirror_start(line: str) -> bool:
    return "raop_rtp_mirror starting mirroring" in line or "Begin streaming to GStreamer video pipeline" in line


def _session_end(line: str) -> bool:
    return any(s in line for s in ("ntp timeout", "Resetting", "Open connections: 0", "lost connection with client"))


def _audio_end(line: str) -> bool:
    return (_session_end(line) or "End streaming to GStreamer audio pipeline" in line
            or ("raop_rtp_audio" in line and any(s in line for s in ("exiting", "stopped", "closed"))))


def _peer_closed_video(line: str) -> bool:
    return ("raop_rtp_mirror tcp socket was closed by client" in line
            or "raop_rtp_mirror tcp socket is closed by client" in line)


def _mirror_end(line: str) -> bool:
    return _session_end(line) or any(s in line for s in (
        "raop_rtp_mirror tcp socket was closed", "raop_rtp_mirror tcp socket is closed",
        "raop_rtp_mirror exiting TCP thread", "raop_rtp_mirror->running is no longer true",
        "End streaming to GStreamer video pipeline", "xdg_wm_base", "Error communicating with wayland",
    ))


def receiver_lines(primary, env, mac_hd, primary_busy, enter_video, exit_video):
    """Feed the ordinary receiver unchanged and manage the second listener on supported panels.

    One event loop owns both pipes and all media flags. A normal stream always takes
    precedence. Closing the primary (including from the watchdog) also closes its peer.
    """
    if not mac_hd:
        yield from _uxplay_lines(primary.stdout)
        return
    hd_cmd = build_cmd(mac_hd=True)
    hd = None
    video = audio = False
    retry_at = 0.0
    pending = {primary: b""}
    with selectors.DefaultSelector() as mux:
        mux.register(primary.stdout, selectors.EVENT_READ, primary)

        def retire(delay=0.2):
            nonlocal hd, video, audio, retry_at
            if hd is not None:
                mux.unregister(hd.stdout)
                pending.pop(hd, None)
                stop_proc(hd)
                hd = None
            if audio:
                set_audio_active(False)
            if video:
                exit_video()
            video = audio = False
            retry_at = time.monotonic() + delay

        try:
            while primary.poll() is None:
                timeout = 1.0 if hd is None and not primary_busy() else None
                if hd is None and not primary_busy() and not INTERCOM_FLAG_PATH.exists():
                    timeout = max(0, retry_at - time.monotonic())
                    if not timeout:
                        try:
                            hd = subprocess.Popen(hd_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
                            mux.register(hd.stdout, selectors.EVENT_READ, hd)
                            pending[hd] = b""
                            boost_process_priority(hd.pid)
                            timeout = None
                        except OSError as exc:
                            log(f"Mac HD unavailable ({exc.errno}), keeping standard AirPlay")
                            if hd is not None:
                                stop_proc(hd)
                                hd = None
                            retry_at = time.monotonic() + 30
                            timeout = 30
                for key, _ in mux.select(timeout):
                    source = key.data
                    if source not in pending:
                        continue
                    data = os.read(key.fd, 65536)
                    if not data:
                        if source is primary:
                            return
                        log("Mac HD listener exited, keeping standard AirPlay")
                        retire(15)
                        continue
                    parts = re.split(rb"[\r\n]+", pending[source] + data)
                    pending[source] = parts.pop()[-65536:]
                    for part in parts:
                        line = part.decode("utf-8", "replace").rstrip()
                        if source is primary:
                            if hd is not None and (_audio_start(line) or _mirror_start(line)):
                                retire()
                            yield line
                            continue
                        if primary_busy() or INTERCOM_FLAG_PATH.exists():
                            retire()
                            break
                        if discovery_failed(line) or "Error communicating with wayland" in line:
                            log("Mac HD display or discovery failed, retrying separately")
                            retire(15)
                            break
                        if "Initialized server socket(s)" in line:
                            log(f"Mac HD listener ready, {MAC_SIZE}, H.264 up to 60 fps")
                        elif _mirror_start(line) and not video:
                            video = True
                            enter_video(hd.pid)
                        elif _audio_start(line) and not audio:
                            audio = True
                            set_audio_active(True)
                            if not video:
                                pause_conflicting_media()
                        elif (video and _mirror_end(line)) or (audio and _session_end(line)):
                            retire()
                            break
                        elif audio and _audio_end(line):
                            audio = False
                            set_audio_active(False)
                        if any(s in line for s in ("geometry is", "locked-viewport", "starting mirroring")):
                            log(f"Mac HD {line[:200]}")
        finally:
            retire()


# The validated ARM64 module negotiates the display for each SETUP. Keep
# the stock two-listener path as a fallback for unsupported receiver builds.
SINGLE_PROFILE_SHA256 = "7504d4d4398c83e3f55dab4b2039a5e9ac31fb3c08fb692db1a63f2e99d5841a"
SINGLE_PROFILE = "/usr/local/lib/libview_profile_7504d4d4398c83e3.so"


def single_supported() -> bool:
    # Only load this module on the combined receiver and rotation build
    # validated here. A replacement binary falls back to stock behavior.
    try:
        if not mac_hd_supported():
            return False
        st = Path(SINGLE_PROFILE).lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_mode & 0o022 or st.st_size > 160_000:
            return False
        for path, expected in (
            (UXPLAY_BIN, "111e62e9011adb0fe62e1e6bf6b312f86db7ba7f5507ec8c98a94ae95acf419a"),
            (AUTOROTATE_SO, "6b6c86281acb4efe1b586ff61377d27ed9c91d2c6dc6968bdcd49971c7952133"),
            (SINGLE_PROFILE, SINGLE_PROFILE_SHA256),
        ):
            if hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected:
                return False
        return True
    except OSError:
        return False


def single_cmd(standard: list[str], auto_hevc: bool) -> list[str]:
    # Use the original phone chain. The named elements are on the video path only.
    cmd = standard[standard.index(UXPLAY_BIN):]
    if auto_hevc and "-h265" not in cmd:
        cmd.append("-h265")
    cmd[cmd.index("-vp")+1] += " name=ts_parser"
    cmd[cmd.index("-vd")+1] += " name=ts_decoder"
    # The rotation plug-in assumes a letterboxed desktop when the output
    # is extra wide. A rotated 590x1280 mobile stream is already unpadded.
    # The profile applies independent iPhone portrait and iPad landscape
    # crops after rotation. Keep square pixels for every sender.
    i = cmd.index("-vc") + 1
    cmd[i] = cmd[i].replace("name=autocrop", "name=ts_crop")
    # A tall phone frame can be larger than the landscape surface. Keep
    # the original Wayland fullscreen option for the compositor viewport.
    return cmd


def main() -> int:
    # Startup failsafe & multi-core IRQ/RPS/Weston tuning
    if MIRROR_FLAG_PATH.exists() or MIRROR_FLAG_PATH.is_symlink():
        set_screen_hold(False)
    MIRROR_FLAG_PATH.unlink(missing_ok=True)
    set_audio_active(False)
    set_webkit_paused(False)
    request_hardware_turbo(False)
    _clear_airplay_media()
    _safe_unlink(AIRPLAY_PLAYING_FLAG)
    _safe_unlink(DACP_PATH)
    _focus_set(phase="idle", connected=False, playing=False, paused=False,
               last_audio=0.0, progress_seen=False, elapsed=0.0, duration=0.0,
               volume=100, volume_override=False,
               end_at=0.0, muted=False, mute_reason="", ducked=False,
               local_preempt=False, local_takeover_until=0.0,
               command_hold_until=0.0,
               dacp_id="", active_remote="", remote="", dacp_ready=False)

    env = os.environ.copy()
    env["XDG_RUNTIME_DIR"] = str(RUNTIME_DIR)
    env["WAYLAND_DISPLAY"] = "wayland-1"
    env["PULSE_SERVER"] = f"unix:{RUNTIME_DIR}/pulse/native"
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={RUNTIME_DIR}/bus"
    env.setdefault("GST_DEBUG", "*:2,vadisplay:0")
    if Path(AUTOROTATE_SO).exists():
        env["LD_PRELOAD"] = AUTOROTATE_SO

    shutting_down = False
    shutdown_event = threading.Event()
    _start_control_server()
    threading.Thread(target=_focus_watchdog, args=(shutdown_event,),
                     daemon=True, name="airplay-focus").start()
    current_proc = None
    launch_ino = 0
    turbo_active = False
    turbo_pid = 0
    short_failures = 0

    def enter_mirror_turbo(uxplay_pid: int = 0) -> None:
        nonlocal turbo_active, turbo_pid
        if turbo_active:
            if uxplay_pid > 0 and uxplay_pid != turbo_pid:
                turbo_pid = uxplay_pid
                request_hardware_turbo(True, uxplay_pid)
            return
        turbo_active = True
        turbo_pid = uxplay_pid
        # Start the worker before waking the UI and pausing local media so
        # the governor can ramp up while the first video buffers arrive.
        request_hardware_turbo(True, uxplay_pid)
        pause_conflicting_media(force=True)
        set_screen_hold(True)
        set_webkit_paused(True)

    def exit_mirror_turbo() -> None:
        nonlocal turbo_active, turbo_pid
        if not turbo_active:
            with _screen_lock:
                MIRROR_FLAG_PATH.unlink(missing_ok=True)
            return
        turbo_active = False
        turbo_pid = 0
        set_screen_hold(False)
        set_webkit_paused(False)
        request_hardware_turbo(False)

    def handle_sig(signum, _frame):
        nonlocal shutting_down
        shutting_down = True
        shutdown_event.set()
        proc = current_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)
    wait_for_wayland(60, shutdown_event)
    if shutting_down:
        return 0
    apply_system_tuning()
    tuned_ino = wayland_inode()

    expected_restart = False
    h265_runtime = False
    mac_hd = mac_hd_supported()
    single = single_supported()
    if single:
        env["LD_PRELOAD"] = AUTOROTATE_SO + ":" + SINGLE_PROFILE
        log("single-view ready, automatic video profile")
    elif mac_hd:
        log("single-view components missing or incompatible, using separate receivers")
    mac_size = not mac_hd and _read_state().get("mac") is True
    check_discovery = True
    next_discovery_check = 0.0

    def mark_expected_restart() -> None:
        nonlocal expected_restart
        expected_restart = True

    start_wayland_watchdog(lambda: (current_proc, launch_ino), stop_event=shutdown_event, on_stop=mark_expected_restart)
    try:
        while not shutting_down:
            while not shutting_down and INTERCOM_FLAG_PATH.exists():
                shutdown_event.wait(0.8)
            wait_for_wayland(30, shutdown_event)
            if shutting_down:
                break
            if INTERCOM_FLAG_PATH.exists():
                continue
            if check_discovery and time.monotonic() >= next_discovery_check:
                ensure_discovery()
                check_discovery = False
                next_discovery_check = time.monotonic() + 60
                if shutting_down or INTERCOM_FLAG_PATH.exists():
                    continue
            launch_ino = wayland_inode()
            if launch_ino and launch_ino != tuned_ino:
                apply_system_tuning()
                tuned_ino = launch_ino
            started_at = time.monotonic()
            expected_restart = False
            _yield_flag_path().unlink(missing_ok=True)
            cfg_h265 = _read_client_cfg().get("airplay_h265")
            h265_forced = isinstance(cfg_h265, bool)
            cmd = build_cmd(cfg_h265 if h265_forced else (h265_runtime or h265_mode()), mac_size)
            supported = uxplay_supported_options(UXPLAY_BIN)
            if single:
                auto_hevc = not h265_forced and "-h265" in (supported or ())
                cmd = single_cmd(cmd, auto_hevc)
            h265_on = "-h265" in cmd
            can_h265 = not h265_forced and (supported is None or "-h265" in supported)
            rate = "Mac 60 / mobile 30" if single else "30"
            log(f"launching {UXPLAY_BIN} (Adreno 506 GPU viewport + ARM64 NEON + VSync {rate}fps{', H.265 on' if h265_on else ''})")
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
            )
            _acquire_stdout_owner(proc)
            current_proc = proc
            if shutting_down:
                stop_proc(proc)
                break
            boost_process_priority(proc.pid)
            mirror_active = False
            audio_active = False
            peer_closed = False
            from_mac: bool | None = None
            last_meta = {}
            _safe_unlink(DACP_PATH)
            # 每次拉起 uxplay 都是全新的协议会话；上一个进程的残留状态不能带进来。
            _focus_airplay_end("uxplay-launch")
            _clear_airplay_media()

            assert proc.stdout is not None
            lines = receiver_lines(proc, env, mac_hd and not single, lambda: audio_active or mirror_active,
                                   enter_mirror_turbo, exit_mirror_turbo)
            try:
                for raw_line in lines:
                    line = raw_line.rstrip()
                    _handle_uxplay_line(line)
                    if "connection request from" not in line and _should_log_uxplay_line(line, last_meta):
                        print(line, flush=True)
                    if discovery_failed(line):
                        check_discovery = True

                    kind = sender_is_mac(line)
                    if kind is not None:
                        from_mac = kind

                    if not h265_on and can_h265 and needs_h265(line):
                        expected_restart = True
                        h265_runtime = True
                        saved = remember_h265()
                        log("client wants H.265 video (AirPlay features bit 42) -> restarting uxplay with -h265"
                            + ("; saved for next time" if saved else "; could not save, this run only"))
                        if audio_active:
                            audio_active = False
                            set_audio_active(False)
                        if mirror_active:
                            mirror_active = False
                            exit_mirror_turbo()
                        stop_proc(proc)
                        break

                    if INTERCOM_FLAG_PATH.exists() and (mirror_active or audio_active):
                        expected_restart = True
                        log("intercom call active -> yielding AirPlay session")
                        _focus_set(local_preempt=False)
                        _focus_airplay_end("intercom")
                        if audio_active:
                            audio_active = False
                        if mirror_active:
                            mirror_active = False
                            exit_mirror_turbo()
                        stop_proc(proc)
                        break

                    if "Error communicating with the wayland server" in line or "Error communicating with wayland" in line:
                        expected_restart = True
                        log("lost the Wayland connection -> restarting uxplay")
                        _focus_airplay_end("wayland-error")
                        if audio_active:
                            audio_active = False
                        if mirror_active:
                            mirror_active = False
                            exit_mirror_turbo()
                        stop_proc(proc)
                        break

                    if _audio_start(line):
                        if INTERCOM_FLAG_PATH.exists():
                            expected_restart = True
                            _focus_airplay_end("intercom")
                            stop_proc(proc)
                            break
                        audio_active = True

                    if audio_active and _audio_end(line):
                        audio_active = False
                        _focus_schedule_end(line[:80])

                    if _mirror_start(line):
                        if INTERCOM_FLAG_PATH.exists():
                            expected_restart = True
                            _focus_airplay_end("intercom")
                            stop_proc(proc)
                            break
                        if not mac_hd and from_mac is not None and from_mac != mac_size:
                            mac_size = from_mac
                            _save_state(mac=from_mac)
                            if from_mac:
                                expected_restart = True
                                log(f"a Mac is mirroring -> restarting uxplay with -s {MAC_SIZE}; it has to connect again")
                                if audio_active:
                                    audio_active = False
                                    set_audio_active(False)
                                stop_proc(proc)
                                ask_to_connect_again()
                                break
                            log(f"a phone is mirroring at the Mac's size -> {PHONE_SIZE} from the next connection on")
                        mirror_active = True
                        if _local_playing():
                            _set_local_preempt(True)
                        enter_mirror_turbo(proc.pid)
                        _focus_set(phase="mirror", connected=True, playing=False,
                                   paused=False, end_at=0.0)

                    elif mirror_active and _mirror_end(line):
                        peer_closed = single and _peer_closed_video(line)
                        log("mirroring stopped -> restoring UI & closing video window immediately")
                        expected_restart = True
                        mirror_active = False
                        audio_active = False
                        _focus_set(local_preempt=False)
                        _focus_airplay_end("mirror-stopped")
                        exit_mirror_turbo()
                        stop_proc(proc)
                        break
            except (ValueError, OSError):
                if not (shutting_down or expected_restart):
                    raise
            finally:
                lines.close()
                if proc.poll() is None:
                    stop_proc(proc)
                rc = proc.wait()
                _release_stdout_owner(proc)
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass
            current_proc = None
            _focus_airplay_end("uxplay-exited")
            set_audio_active(False)
            exit_mirror_turbo()
            if not shutting_down:
                cur_ino = wayland_inode()
                display_changed = bool(cur_ino and cur_ino != launch_ino)
                if expected_restart or display_changed or INTERCOM_FLAG_PATH.exists() or time.monotonic() - started_at >= 30:
                    short_failures = 0
                    # The old listener has already been reaped. On a clean
                    # disconnect, re-advertise without the fault retry delay.
                    delay = 0.0 if peer_closed and not display_changed else 0.12
                else:
                    short_failures = min(short_failures + 1, 5)
                    if single and short_failures >= 2:
                        single = False
                        env["LD_PRELOAD"] = AUTOROTATE_SO
                        log("single-view unavailable, restoring both receivers")
                    delay = min(2 ** (short_failures - 1), 15)
                    log(f"uxplay exited early (rc={rc}); retrying in {delay}s (failure {short_failures})")
                shutdown_event.wait(delay)
    finally:
        if current_proc is not None:
            stop_proc(current_proc)
        _focus_airplay_end("service-stop")
        # 进程即将退出，daemon 线程可能来不及发 resume；同步再补一次（无令牌会被忽略）。
        _qqmusic_control("resume", "airplay", timeout=1.0, retries=0)
        _clear_airplay_media()
        set_audio_active(False)
        exit_mirror_turbo()
        set_webkit_paused(False)
        flush_hardware_turbo(8.0)

    return 0


if __name__ == "__main__":
    try:   # 2026-12-12 Claude：设置里换了时区，按 time.localtime() 算的夜间时段跟着变，不用重启
        import thinksmart_tz
        thinksmart_tz.follow_system_timezone()
    except Exception:
        pass
    raise SystemExit(main())
