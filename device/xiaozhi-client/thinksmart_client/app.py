"""The voice client: wake word → listen → hub replies → follow-up window → idle.

States shown to the page: idle, connecting, listening, thinking, speaking.
- Wake (voice or button): chime, connect if needed, stream the microphone ("realtime": the
  hub cuts sentences with its VAD).
- Once the hub has recognised what was said, the microphone stops uploading until the reply has
  been played: talking during a reply (to someone else, "嗯", a cough) never interrupts it. Only
  the wake word (still listened for meanwhile) or the button does: the reply stops, the hub is told
  how much of it was heard (it keeps only that in the context), and what is said next is a new turn.
  The same while the hub is still recognising what was said (the wake word is listened for again
  once its VAD says the user stopped) or thinking: the question is dropped, whatever of that turn
  still arrives (its text, its reply) is ignored, and the mic opens for a new one at once.
- After a reply the microphone stays open for follow_up_seconds, then stops uploading.
  The connection itself stays until the hub closes it (no speech for ~2 minutes, an exit
  word, the end button), so waking again within that time keeps the conversation.
- The hub keeps every model's conversation on disk (data/chat.db) and gives the next connection
  its recent part, so the page's threads survive a closed connection and a restart: they are loaded
  from the hub (/kiosk/chat/history) when not connected. Clearing them (settings, or saying
  "清除聊天记录") clears the hub's copy too.
- The screen stays on while not idle and blanks after the user's screen-off (device.Screen); the volume
  keys and the mic-mute switch are handled here too (device.Keys).
- Reports (long tasks finishing later) are polled from the hub: when idle the client chimes and
  connects so the hub reads them.
- Countdowns, alarms and reminders (alarms.py) are kept and rung here; the model only sets them
  through device tools. A ring lights the screen, switches the speaker to the alarm volume until it
  stops (the wake word, 停止 or 再睡 on the page; given up on after 10 minutes, a reminder (its chime and words over and over) after 3) and stops whatever
  the conversation was doing. The volume keys then change only that ring's volume.
- Bluetooth speaker (bt.py): a phone's music is mixed under the replies, lowered from the wake to the
  end of the reply, muted while an alarm rings (the phone is asked to pause then and is not resumed).
"""
from __future__ import annotations
import asyncio
import collections
import contextlib
import functools
import io
import json
import logging
import math
import os
import re
import socket
import stat
import threading
import time
import urllib.parse
from pathlib import Path

import aiohttp
import numpy as np

from . import alarms, assistant, bridge, bt, config, mcp, muse_api, muse_proactive, muse_voice, wake_asr, wake_verify
from .audio import OUT_RATE, Audio, load_wav
from .device import Keys, PHASE_SOCKET, SCREENSAVER_STYLES, Screen, current_screen_phase, normalize_screen_off, normalize_screensaver, stored_rule
from .hub import Hub
from .kws import Kws, model_supports_en_phones
from .opus import Decoder, Encoder

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent


def _resolve_kws_dir() -> str:
    """Prefer Mandarin-specialized kws-zh as primary spotter (best Chinese/far-field recall), falling back to kws-zh-en."""
    zh = ROOT / 'models' / 'kws-zh'
    if all((zh / fn).is_file() for fn in ('encoder.onnx', 'decoder.onnx', 'joiner.onnx', 'tokens.txt')):
        return str(zh)
    zh_en = ROOT / 'models' / 'kws-zh-en'
    if all((zh_en / fn).is_file() for fn in ('encoder.onnx', 'decoder.onnx', 'joiner.onnx', 'tokens.txt')):
        return str(zh_en)
    return str(zh)
CALL_FLAG = Path(os.environ.get('XDG_RUNTIME_DIR', '/run/user/1000')) / 'intercom-call-active'
AUDIO_STALL_STATE_PATH = Path(os.environ.get('XDG_RUNTIME_DIR', '/run/user/1000')) / 'thinksmart-audio-stall.json'
AUDIO_STALL_WINDOW_S = 300.0
AUDIO_STALL_MAX_RESTARTS = 2
AUDIO_HEALTHY_CLEAR_S = 60.0
AUDIO_RECOVER_BACKOFF_S = (30.0, 60.0, 120.0, 300.0)
# [Claude r110] a dead stream is opened again in place before anything is restarted
AUDIO_LOOK_AGAIN_S = 0.6     # a program that was held up for a moment needs no repair: look twice
AUDIO_REVIVE_S = 12.0        # for all tries together (the audio DSP once hung for about 10 s and came back)
AUDIO_REVIVE_TRY_S = 2.5     # so soon after opening the callbacks have to run
AUDIO_REVIVE_PAUSE_S = 0.5   # before the next try
AUDIO_REVIVE_MAX = 3         # within AUDIO_STALL_WINDOW_S: a stream that keeps dying gets a fresh process
_DEFAULT_CALL_FLAG = CALL_FLAG
_DEFAULT_CALL_FLAG_STR = str(_DEFAULT_CALL_FLAG)
_UX_MIRROR_STR = str(_DEFAULT_CALL_FLAG.with_name('uxplay-mirroring-active'))
_UX_AUDIO_STR = str(_DEFAULT_CALL_FLAG.with_name('uxplay-audio-active'))
_TUTOR_SPEAK_STR = str(_DEFAULT_CALL_FLAG.with_name('thinksmart-tutor-speaking'))
_CALL_FLAG_MEMO = [0.0, False]
_BG_FLAGS_MEMO = [0.0, False, False]
_ORIG_SOCKET = socket.socket
_LOCAL_IP_MEMO = [0.0, None]
_SCALE_32768 = np.float32(32768.0) if callable(getattr(np, 'float32', None)) else 32768.0
# after echo cancellation, above this the user is probably still talking (keeps the mic open).
# Was 0.012 (-38 dBFS): speech from across the room (~-42 dBFS in the wake word evaluation) fell
# under it, the mic closed after 10 s while the user was mid-sentence and the hub never got the
# end of it. Room noise here is ~-57 dBFS.
SPEECH_RMS = 0.005
# halt, not poweroff: with the power cable in, the board powers straight back on after a poweroff;
# halted it stays dark with the file systems unmounted, so the cable can be pulled safely
HALT = ('sudo', '-n', 'systemctl', 'halt')
WAKE_LISTEN = 8   # seconds to start talking after the wake word, whatever follow_up_seconds is
REBOOT = ('sudo', '-n', 'systemctl', 'reboot')
HALT_AFTER = 3           # seconds to read "正在关机 … 等 10 秒再拔" before the screen goes dark
MAX_LISTEN = 60          # seconds: one wake never keeps the mic open longer (a TV could otherwise)
RECOGNITION_WAIT = 15    # seconds to wait for the hub's text after the user stops (long sentences)
BYE_WITHIN = 10          # seconds: a connection closed longer after the last word than this closes without the chime
NORMAL_STOP_TAIL = 0.6   # a normal "tts stop" leaves less than this queued; more means aborted
PUNCT = set('，。！？；：、,.!?;:…')
HISTORY_LIMIT = 50       # messages per model shown from the hub's saved conversations
MODEL_POLL = 25          # seconds between asking the hub for its models (also refreshes hub_seen health)
MODEL_RETRY = 3          # until the hub answers (it takes over a minute to start after a boot)
ALARM_VOLUME = 70        # the alarms' own volume until the user sets one
TTS_TIMEOUT = 30         # seconds for the hub to synthesise a reminder's words
KIOSK_TTS_MAX_CHARS = 200   # the hub's /kiosk/tts answers 400 above this: say nothing at all
_TTS_STOPS = '。！？!?；;'
PREVIEW_SECONDS = 8      # the settings' 试听 plays at most this much of a tone
CLIP_GAP = 0.8           # seconds of silence after each spoken reminder in a ring
BACKGROUND_DUCKED = 0.2  # a phone's music (Bluetooth speaker) under a conversation

# Hub vendor id -> (logo file, company). Unknown vendors are guessed from the model name.
VENDORS = {
    'claude': ('claude-color', 'Anthropic'), 'openai': ('openai', 'OpenAI'),
    'deepseek': ('deepseek-color', 'DeepSeek'),
    'qwen': ('qwen-color', '阿里通义'), 'doubao': ('doubao-color', '字节豆包'),
    'glm': ('zhipu-color', '智谱'), 'kimi': ('kimi-color', '月之暗面'),
    'grok': ('', 'xAI'),
}
BY_MODEL = [
    (('claude',), 'claude'), (('deepseek',), 'deepseek'),
    (('qwen', 'qwq'), 'qwen'), (('doubao',), 'doubao'), (('glm',), 'glm'),
    (('kimi', 'moonshot'), 'kimi'), (('grok',), 'grok'), (('gpt', 'o1-', 'o3', 'o4-'), 'openai'),
]


def fit_tts_text(text, limit=KIOSK_TTS_MAX_CHARS):
    """At most `limit` characters for /kiosk/tts, cut after a sentence when one ends in the
    second half (a 230-character Muse summary was silently not spoken, 2026-12-13)."""
    s = str(text or '').strip()
    if len(s) <= limit:
        return s
    cut = s[:limit]
    end = max(cut.rfind(ch) for ch in _TTS_STOPS)
    return cut[:end + 1] if end >= limit // 2 else cut


def describe(option):
    vendor = option['vendor']
    if vendor not in VENDORS:
        low = (option.get('model') or '').lower()
        vendor = next((v for keys, v in BY_MODEL if any(k in low for k in keys)), vendor)
    logo, company = VENDORS.get(vendor, ('', option.get('label', '')))
    return {'kind': option['kind'], 'vendor': option['vendor'], 'label': option['label'],
            'entry': option['entry'], 'model': option.get('model', ''), 'logo': logo, 'company': company}


def marimba(notes, gap=0.1, peak=0.2):
    """Soft marimba notes as 48 kHz stereo: every prompt sound (wake, goodbye, didn't catch that,
    no hub, a new report) is from this one family. notes: Hz, one every `gap` seconds."""
    dur = 0.45
    t = np.arange(int(OUT_RATE * dur)) / OUT_RATE
    out = np.zeros(int(OUT_RATE * (gap * (len(notes) - 1) + dur)))
    for i, f in enumerate(notes):
        # a struck bar: the fundamental rings, the 4th and ~10th partials only for the strike
        x = (np.sin(2 * np.pi * f * t) * np.exp(-9 * t)
             + 0.35 * np.sin(2 * np.pi * 4 * f * t) * np.exp(-28 * t)
             + 0.12 * np.sin(2 * np.pi * 9.9 * f * t) * np.exp(-45 * t)) * np.minimum(1, t / 0.0015)
        start = int(OUT_RATE * gap * i)
        out[start:start + len(x)] += x
    out[-int(OUT_RATE * 0.015):] *= np.linspace(1, 0, int(OUT_RATE * 0.015))
    x = (out * peak / np.max(np.abs(out))).astype(np.float32)
    return np.repeat(x[:, None], 2, axis=1)


def overlay(base, extra, at):
    """`extra` mixed into `base` starting `at` seconds in (both 48 kHz stereo)."""
    start = int(OUT_RATE * at)
    out = np.zeros((max(len(base), start + len(extra)), 2), np.float32)
    out[:len(base)] += base
    out[start:start + len(extra)] += extra
    return np.clip(out, -1, 1)


ZAI_AT = 0.15   # seconds into the wake chime: just after its second note (0.09 s)
C5, E5, G5, A5, B5, C6, D6, E6 = 523.25, 659.25, 783.99, 880.0, 987.77, 1046.5, 1174.66, 1318.5


def has_default_route():
    """An IPv4 default route (/proc/net/route: destination 00000000), as a hint whether the device is online."""
    try:
        with open('/proc/net/route') as f:
            return any(line.split()[1] == '00000000' for line in f.readlines()[1:] if len(line.split()) > 1)
    except OSError:
        return True   # can't tell: don't claim it is offline


def local_ip():
    """The LAN address the device reaches the network from (the one to type into a computer's browser), or None offline.
    connect() on a UDP socket only picks the route and source address; nothing is sent."""
    use_memo = (socket.socket is _ORIG_SOCKET)
    now_m = time.monotonic()
    if use_memo and _LOCAL_IP_MEMO[0] > 0.0 and (now_m - _LOCAL_IP_MEMO[0]) < 2.0:
        return _LOCAL_IP_MEMO[1]
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('1.1.1.1', 53))   # a unicast address: a broadcast one is refused without SO_BROADCAST
            ip = s.getsockname()[0]
    except OSError:
        res = None
    else:
        res = None if ip.startswith('127.') or ip == '0.0.0.0' else ip
    if use_memo:
        _LOCAL_IP_MEMO[0] = now_m
        _LOCAL_IP_MEMO[1] = res
    return res

class Events:
    """Fan-out to the page's Server-Sent Events streams."""

    def __init__(self):
        self.queues = set()
        self.no_level_queues = set()

    def publish(self, event, data):
        if not self.queues:
            return
        no_lvl = self.no_level_queues
        for q in list(self.queues):
            if event == 'level' and q in no_lvl:
                continue
            if event == 'level' and q.qsize() >= 4:
                continue
            if q.qsize() >= 500:
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait((event, data))


# 2026-12-19 Claude：1.2.1 起 AirPlay 开关只看 config.json 的 airplay，不再看插件中心；可旧版本留下的 airplay=false
# 不一定是用户的意思（插件中心重新打开时不会改它、后台表单在服务没跑时一保存就写 false），升级后每次开机都被关掉，
# 插件中心里也找不到了。现在由新开关（设置→声音、后台设备页）写下的选择会带 airplay_pref_v=2，只认这种；
# 没有这个标记的旧值按下面的规则迁移一次。
AIRPLAY_PREF_V = 2


def legacy_airplay_want(legacy_pref, plugins_path=None) -> bool:
    """One-time reading of an AirPlay choice saved without the marker: off only if the old plugin center said off too."""
    if legacy_pref is True:
        return True
    try:
        p = Path(plugins_path) if plugins_path else Path(os.environ.get('THINKSMART_PLUGINS_FILE') or '/etc/thinksmart-plugins.json')
        with open(p, 'r', encoding='utf-8') as fh:
            raw = json.load(fh)
        flags = raw.get('plugins') if isinstance(raw, dict) else None
        if isinstance(flags, dict) and flags.get('airplay') is False:
            return False
    except (OSError, ValueError):
        pass
    return True


async def remember_airplay_pref(cli, en_now: bool) -> None:
    """Persist an AirPlay choice made by the new switch (or the one-time migration) with the marker."""
    cli._airplay_pref = en_now
    cli._airplay_pref_explicit = True
    if isinstance(getattr(cli, 'cfg', None), dict):
        cli.cfg['airplay'] = en_now
        cli.cfg['airplay_pref_v'] = AIRPLAY_PREF_V
    await asyncio.to_thread(lambda: config.save(airplay=en_now, airplay_pref_v=AIRPLAY_PREF_V))


def _build_kws(cfg, kws_dir, lines, paths, keep_recent):
    """The wake word model for these settings (takes a second or two)."""
    return Kws(kws_dir, lines, cfg['kws_score'], cfg['kws_threshold'], paths, cfg['kws_gain_db'], keep_recent=keep_recent,
               local_verify=assistant.local_verify_labels(cfg), twin=assistant.wake_level(cfg) == 'high')


def _blocks_after(backlog, since):
    """The microphone blocks behind one of them; all of them when it is None or no longer there."""
    blocks = list(backlog)
    for i, block in enumerate(blocks):
        if block is since:
            return blocks[i + 1:]
    return blocks


def _interrupt_internal_clip(client):
    """Release the shared player once, before another source queues its audio."""
    if getattr(client, '_internal_say_playing', False):
        client._internal_say_playing = False
        client._internal_say_tag = ''
        client.audio.player.trim(0)


async def _drain_internal_clip(client, deadline, tag, tags, generation):
    # The internal speech lock serialises reminders and broadcasts, but a wake,
    # alarm or reply can take the player during any await below.
    try:
        while client._internal_say_playing:
            if getattr(client, 'ring', None):
                return False
            blocked = client._say_internal_blocked()
            if blocked or (tag and tags.get(tag, 0) > generation):
                if not blocked or not client.in_turn():
                    _interrupt_internal_clip(client)
                return False
            if client.audio.player.buffered() <= 0.05:
                return True
            if time.monotonic() >= deadline:
                _interrupt_internal_clip(client)
                return False
            await asyncio.sleep(0.08)
        return False
    except asyncio.CancelledError:
        if client._internal_say_playing and not getattr(client, 'ring', None):
            _interrupt_internal_clip(client)
        raise


def _persist_idle_rule(key, normalize, cached, changes):
    # Admin can write while the local API is offline. Validate the effective
    # pair of times against that latest copy, not a stale in-memory snapshot.
    def merge(data):
        base = stored_rule(normalize, data[key]) if key in data else cached
        return {key: normalize(base, changes)}

    return config.save(_merge=merge)[key]


class Client:
    _NATIVE_SPEAKER_HOLD = True
    screen_off = {'enabled': False, 'minutes': 5}
    screen_phase = 'awake'
    screen_night = False
    screensaver = {'enabled': False, 'minutes': 2, 'style': 'flip'}
    _preview_style = None
    _screen_preview = False
    _silent_close = False

    def __init__(self, cfg):
        self.cfg = cfg
        self.events = Events()
        self.loop = None
        self.state = 'idle'
        self._idle_since = -math.inf  # monotonic: when the last conversation ended (none yet)
        self.uploading = False
        self.deadline = None          # monotonic: stop listening if nothing is said by then
        self.listen_since = 0.0       # monotonic: when this wake started listening
        self.listen_mode = None       # 'realtime' (the hub's VAD ends it) or 'manual' (push-to-talk)
        self.ptt_held = False         # the mic button is held down (push-to-talk)
        self._ptt_cancelled_seq = 0   # highest legacy int PTT press seq already released/cancelled
        self._ptt_cancelled_ids = collections.deque(maxlen=64)
        self._ptt_active_press_id = None
        self.powering_off = False     # 关机 was confirmed: the halt is on its way
        self.awaiting_text = False    # the user spoke, the mic is closed, the hub is still recognising
        self.recognising = False      # the hub heard the user stop (its VAD) and is recognising, mic still open
        self.hub_pending = False      # the hub said "vad end" and hasn't answered it yet (text or "empty")
        self.vad_ended = False        # the hub is recognising, kept while the user talks on: the wake word is listened for
        self.aborted_at = None        # monotonic: the last abort, until listening starts again (logged)
        self.abort_pending = None     # monotonic: abort sent, the hub hasn't confirmed it yet (its "tts stop")
        self.question = None          # the user's message of this turn, until its reply starts
        self.heard = False            # anything recognised since this wake (so a listening window that
                                      # times out after it is a follow-up: it ends quietly)
        self.mute_audio = False       # after an abort, drop the old reply's frames
        self.listen_after_reply = False   # the mic was closed for this reply: reopen it when played
        self.reply_samples = 0        # reply audio received since "tts start" (to tell what was heard)
        self.reply_packets = 0
        self.muted_packets = 0
        self.recognised = 0           # count of "stt" messages
        self._reply_gen = 0
        self._verifying_wake = 0
        self._wake_more = None        # further wake word hits while one is being checked (_second_look)
        self._brightness_set_at = 0.0
        self.threads = {}             # model entry -> messages (the hub's saved ones, then this connection's)
        self.history_loaded = False
        self.entry = None             # the model this connection talks to
        self.models = {'current': None, 'options': []}
        self.bot_msg = None
        self.decoder = None
        self._seq = 0
        self._send_q = None
        self.encoder = Encoder(16000, 1)
        self._active_route = 'default'
        self._muse_live_stt = ''
        self._muse_live_stt_at = 0.0
        self._silent_verifying = False
        self._screen_held = False
        self._internal_say_playing = False
        self._internal_say_tag = ''
        self._quiet_until = 0.0
        self._active_scene = {'name': 'normal', 'since': 0, 'prev_volume': None}
        self._scene_restore_task = None
        self._speaker_owner = None
        self._broadcast_task = None
        self._proactive_tasks = set()
        self._muse_proactive = None
        self._muse_proactive_task = None
        muse_ok = self._muse_plugin_enabled()
        self._muse_plugin_on = muse_ok
        kws_dir = _resolve_kws_dir()
        en_phones = model_supports_en_phones(kws_dir)
        eff_words = assistant.effective_wake_words(cfg, muse_allowed=muse_ok)
        keep_rec = self._need_keep_recent(cfg, eff_words, kws_dir)
        kws_lines = assistant.kws_keyword_lines(cfg, muse_allowed=muse_ok, en_phones=en_phones)
        kws_paths = assistant.kws_effective_paths(cfg, muse_allowed=muse_ok, en_phones=en_phones)
        try:
            self.kws = _build_kws(cfg, kws_dir, kws_lines, kws_paths, keep_rec)
        except ValueError as e:
            log.warning('invalid configured wake_words %r (%s); sanitizing fallback', cfg.get('wake_words'), e)
            valid_words = []
            for w in (cfg.get('wake_words') or []):
                try:
                    Kws._validate_keywords(kws_dir, [w])
                except ValueError:
                    continue
                if w not in valid_words:
                    valid_words.append(w)
            if not valid_words:
                valid_words = [assistant.PRESETS[0][0]]
            cfg['wake_words'] = valid_words[:assistant.MAX_ACTIVE_WAKE_WORDS]
            mw_raw = str(cfg.get('muse_wake_word') or assistant.MUSE_DEFAULT_WAKE_WORD).strip()
            try:
                Kws._validate_keywords(kws_dir, [mw_raw])
            except ValueError:
                cfg['muse_wake_word'] = assistant.MUSE_DEFAULT_WAKE_WORD
            eff_words = assistant.effective_wake_words(cfg, muse_allowed=muse_ok)
            keep_rec = self._need_keep_recent(cfg, eff_words, kws_dir)
            kws_lines = assistant.kws_keyword_lines(cfg, muse_allowed=muse_ok, en_phones=en_phones)
            kws_paths = assistant.kws_effective_paths(cfg, muse_allowed=muse_ok, en_phones=en_phones)
            self.kws = _build_kws(cfg, kws_dir, kws_lines, kws_paths, keep_rec)
        log.info(
            'kws model=%s en_phones=%s en_veto=%s lines=%d',
            Path(kws_dir).name, en_phones, bool(getattr(self.kws, '_en_veto_dir', '')), len(kws_lines),
        )
        self.verifier = wake_verify.make(cfg['wake_verify'], eff_words, cfg['hub_http'])
        # r87: the second look at 你好缪斯 is done by a small offline recogniser on this device (wake_asr)
        asr_dir = wake_asr.model_dir(ROOT)
        self.asr_verify = wake_asr.AsrVerifier(asr_dir) if asr_dir is not None else None
        if self.asr_verify is not None:
            self.asr_verify.on_ready = self._asr_took_over
        self._maybe_start_asr(cfg, eff_words)
        self._kws_spec = assistant.kws_spec_key(cfg, muse_allowed=muse_ok, en_phones=en_phones)
        self._kws_en_phones = en_phones
        self._rebuild_task = None
        self.backlog = None           # mic blocks since a wake word hit, uploaded once listening starts
        self.audio = Audio(self._on_block)
        self.audio.want_mic_level = False
        self._alarm_wake = None
        self._kws_obj = None
        self._kws_is_native = False
        self._kws_paused = False
        self._user_gen = 0
        self._wake_test_seq = 0
        self._wake_cfg_seq = 0
        self.hub = Hub(cfg['hub_ws'], cfg['device_id'], cfg['client_id'], cfg['token'],
                       self._on_json, self._on_audio, self._on_closed)
        sounds = ROOT / 'web' / 'sounds'
        # Wake: two rising marimba notes; goodbye is the same two falling
        self.sounds = {'wake': marimba([G5, D6], 0.09), 'bye': marimba([D6, G5], 0.12, 0.16),
                       'miss': marimba([E6, C6], 0.12, 0.16), 'error': marimba([A5, E5, C5], 0.14)}
        self.sounds['wake_plain'] = self.sounds['wake']
        if (sounds / 'zai.wav').exists():
            # the one-character "在" comes in as the second note rings, over its tail: played after
            # the whole chime it came ~0.4 s later
            self.sounds['wake'] = overlay(self.sounds['wake'], load_wav(sounds / 'zai.wav'), ZAI_AT)
        self.speech_end = 0.0         # monotonic: last time the user was heard talking
        self._wake_test_until = 0.0   # monotonic: > now when settings live wake-test is listening
        self._wake_test_session = None
        self._wake_test_canceled = collections.deque(maxlen=32)
        self.tools_listed = asyncio.Event()   # the hub asked for our device tools on this connection
        self.assistant_lock = asyncio.Lock()  # one change of the wake word settings at a time
        self.connecting = asyncio.Lock()      # one connection: a second wake while connecting waits for it
        self.preview_lock = asyncio.Lock()
        self.display = None
        self._silent_close = False
        self._blank_after_reply = False
        self.screen = Screen()
        self.screen_phase = 'awake'
        self.screen_night = False
        self._preview_style = None
        self._screen_preview = False
        self._phase_sock = None
        self._phase_sock_path = PHASE_SOCKET
        level = cfg.get('brightness')
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            log.warning('invalid brightness %r, using 100', level)
            level = 100
        self.screen.level = max(0, min(100, int(level)))
        self._idle_lock = asyncio.Lock()
        self.screen_off = stored_rule(normalize_screen_off, cfg.get('screen_off'))
        self.screensaver = stored_rule(normalize_screensaver, cfg.get('screensaver'))
        self.screen.set_screensaver(self._saver_after_seconds(), self.screensaver,
                                    Client._effective_saver_style(self.screensaver['style']), publish=False)
        self.screen.blank_after(self._screen_off_seconds(), self.screen_off, publish=False)
        self.hub_seen = 0.0           # monotonic: last answer from the hub's HTTP side (health check)
        self.keys = Keys(on_step=self.volume_step, on_mic=self._on_mic)
        self.volume = None            # the device volume 0-100 (keys, voice, the page), as last read or set
        self.volume_lock = asyncio.Lock()   # one change of the speaker's volume at a time
        self.held_volume = None       # a ring or a tone preview has the speaker: the device volume to put back
        self.alarms = alarms.Alarms()
        self.clock_ok = False         # the system clock is synchronised: alarms are judged
        self.ring = None              # the ring going on: {'items', 'notes', 'started', 'volume', 'stop', 'task'}
        self.preview = None           # task playing a ring tone from the settings
        level = cfg.get('alarm_volume', ALARM_VOLUME)
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            log.warning('invalid alarm_volume %r, using %d', level, ALARM_VOLUME)
            level = ALARM_VOLUME
        self.alarm_volume = max(0, min(100, int(level)))
        self.alarm_tone = cfg.get('alarm_tone') if cfg.get('alarm_tone') in alarms.TONES else alarms.DEFAULT_TONE
        self.bt = bt.Bluetooth(self.audio.background, self.events.publish, cfg.get('bluetooth') is not False)
        from . import plugins
        from .remote_mic import RemoteMic
        self.remote_mic = self.bt.remote = RemoteMic(
            self, config.PATH.with_name('remote-mic.json'), plugins.is_plugin_enabled('remote_mic'))
        self._airplay_pref = cfg.get('airplay') if isinstance(cfg.get('airplay'), bool) else None
        self._airplay_pref_explicit = cfg.get('airplay_pref_v') == AIRPLAY_PREF_V and isinstance(cfg.get('airplay'), bool)
        self.airplay_state = None
        self.airplay_lock = asyncio.Lock()
        self._plugins_watch_sig = None
        self._plugins_watch_at = 0.0
        self._internal_say_gen = 0
        self._internal_say_tags: dict[str, int] = {}
        self._internal_say_lock = asyncio.Lock()
        self._suppress_followup_once = False
        self._audio_degraded = False
        self._audio_error = ''
        self._audio_healthy_cleared = False
        self._audio_reviving = False   # a dead stream is being opened again
        self._audio_revived = []       # when that worked (monotonic)
        self._audio_stall_state_path = AUDIO_STALL_STATE_PATH
        self.muse_voice = muse_voice.MuseVoiceManager(self)
        bridge.register_client(self)

    @property
    def mic_on(self):
        return bool(self.keys.mic_on)

    # ---- startup ----

    async def start(self):
        self.loop = asyncio.get_running_loop()
        if self._send_q is None:
            self._send_q = asyncio.Queue(maxsize=200)
        self._ticker_wake = asyncio.Event()
        self._alarm_wake = asyncio.Event()
        try:
            await asyncio.to_thread(self.audio.start)
        except Exception as exc:
            self._handle_audio_stall(f'audio start failed: {exc}')
        self.keys.start()
        self._open_phase_socket()
        self.screen.ui_hold = False
        self.screen.release(activity=False)   # a hold left by a previous run must not keep the screen on or wake/reset blanker
        asyncio.create_task(self._sender())
        asyncio.create_task(self._ticker())
        def _trim_cli_heap_sync():
            try:
                import gc
                gc.collect()
                from .bridge import _get_client_malloc_trim
                trim_fn = _get_client_malloc_trim()
                if trim_fn is not None:
                    trim_fn(0)
            except Exception:
                pass
        def _sched_trim_cli():
            if self.loop is not None and not self.loop.is_closed():
                self.loop.create_task(asyncio.to_thread(_trim_cli_heap_sync))
        self.loop.call_later(2.5, _sched_trim_cli)
        asyncio.create_task(self._model_poller())
        asyncio.create_task(self._alarm_loop())
        asyncio.create_task(self._init_airplay())
        self._muse_proactive = muse_proactive.MuseProactiveReporter(self)
        self._muse_proactive_task = asyncio.create_task(self._muse_proactive.run_loop())
        await self.bt.start()

    def _scene_snapshot(self) -> dict[str, object]:
        sc = getattr(self, '_active_scene', None)
        if not isinstance(sc, dict):
            return {'name': 'normal', 'quiet_remaining_s': 0, 'since': 0}
        q_until = float(getattr(self, '_quiet_until', 0.0) or 0.0)
        rem = max(0, int(round(q_until - time.monotonic()))) if q_until > 0 else 0
        name = str(sc.get('name') or 'normal')
        since = int(sc.get('since') or 0)
        if name == 'quiet' and q_until > 0 and rem == 0:
            name = 'normal'
            since = 0
            self._quiet_until = 0.0
            self._active_scene = {'name': 'normal', 'since': 0, 'prev_volume': None}
        elif name == 'goodnight' and since > 0:
            mp = muse_api._muse_policy()
            exp_fn = getattr(mp, 'goodnight_scene_expired', None) if mp is not None else None
            expired = bool(exp_fn(since)) if callable(exp_fn) else ((time.time() - since) >= 14 * 3600)
            if expired:
                name = 'normal'
                since = 0
                self._active_scene = {'name': 'normal', 'since': 0, 'prev_volume': None}
        return {
            'name': name,
            'quiet_remaining_s': rem,
            'since': since,
        }

    # ---- microphone (worker thread) ----

    @staticmethod
    def _intercom_active():
        if CALL_FLAG is _DEFAULT_CALL_FLAG:
            now_m = time.monotonic()
            if now_m - _CALL_FLAG_MEMO[0] < 0.25:
                return _CALL_FLAG_MEMO[1]
            try:
                val = os.path.exists(_DEFAULT_CALL_FLAG_STR)
            except OSError:
                val = False
            _CALL_FLAG_MEMO[0] = now_m
            _CALL_FLAG_MEMO[1] = val
            return val
        try:
            return CALL_FLAG.exists()
        except OSError:
            try:
                return Path(f'/run/user/{os.getuid()}/intercom-call-active').exists()
            except OSError:
                return False

    def _muse_call_active(self) -> bool:
        mv = getattr(self, 'muse_voice', None)
        return bool(mv is not None and mv.active)

    def _on_block(self, block, wake_block, wake_energy_sq=None):
        # While streaming to the hub the wake word isn't needed (speech already reaches it), and
        # the CPU it would take is better left to the hub's speech recognition. wake_block: what the
        # wake word hears (during a reply, echo-cancelled without suppressing the voice; audio.py)
        # (after the hub's VAD said the user stopped, the wake word interrupts the recognition)
        if self._intercom_active() or (self.keys and not getattr(self.keys, 'mic_on', True)):
            if (
                self._intercom_active()
                and self._muse_call_active()
                and not getattr(self.muse_voice, 'is_stopping_or_inactive', lambda: getattr(self.muse_voice, '_stopping', False))()
                and not getattr(self, '_muse_intercom_stop_sched', False)
            ):
                mv_loop = getattr(self.muse_voice, '_loop', None)
                if mv_loop is not None and not mv_loop.is_closed():
                    self._muse_intercom_stop_sched = True
                    def _sched_muse_stop():
                        t = mv_loop.create_task(self.muse_voice.stop(reason='intercom'))
                        def _done_cb(done_t):
                            self._muse_intercom_stop_sched = False
                            if not done_t.cancelled():
                                done_t.exception()
                        t.add_done_callback(_done_cb)
                    try:
                        mv_loop.call_soon_threadsafe(_sched_muse_stop)
                    except RuntimeError:
                        self._muse_intercom_stop_sched = False
            if self.audio.want_mic_level:
                self.audio.want_mic_level = False
            self._kws_paused = True
            self.backlog = None
            return
        if self._muse_call_active():
            if not self.audio.want_mic_level:
                self.audio.want_mic_level = True
            self._kws_paused = True
            self.backlog = None
            self.muse_voice.on_mic_block(block)
            return
        if getattr(self, 'remote_mic', None) and self.remote_mic.capturing:
            self.audio.want_mic_level = False
            self._kws_paused = True
            self.backlog = None
            return
        want_lvl = bool(self.uploading or self.state != 'idle')
        if self.audio.want_mic_level != want_lvl:
            self.audio.want_mic_level = want_lvl
        kws = self.kws
        if kws is None:
            self._kws_paused = True
            self.backlog = None
            return
        if kws is not self._kws_obj:
            self._kws_obj = kws
            self._kws_is_native = isinstance(kws, Kws)
        more = getattr(self, '_wake_more', None)      # r111: set while _second_look runs: the spotter goes on listening
        if ((self.uploading and not self.vad_ended)
                or (more is None and (getattr(self, '_verifying_wake', 0) > 0 or self.state == 'connecting'))):
            self._kws_paused = True
            hit = None
        else:
            test_seq = getattr(self, '_wake_test_seq', 0)
            user_gen = getattr(self, '_user_gen', 0)
            cfg_seq = getattr(self, '_wake_cfg_seq', 0)
            test_until = getattr(self, '_wake_test_until', 0.0)
            testing = bool(test_until and time.monotonic() < test_until)
            test_changed = test_seq != getattr(self, '_kws_test_seq', 0)
            cfg_changed = cfg_seq != getattr(self, '_kws_cfg_seq', 0)
            mode_changed = testing != getattr(self, '_kws_testing', False)
            if getattr(self, '_kws_paused', False) or test_changed or cfg_changed or mode_changed:
                # Expiry can end a trial without a settings request or a new generation.
                # Keep audio on its original side of that boundary.
                self._kws_paused = False
                self._kws_test_seq = test_seq
                self._kws_cfg_seq = cfg_seq
                self._kws_testing = testing
                if cfg_changed and self._kws_is_native:
                    muse_ok_cb = self._muse_plugin_enabled() if hasattr(self, '_muse_plugin_enabled') else bool(getattr(self, '_muse_plugin_on', False))
                    eff_w_cb = assistant.effective_wake_words(self.cfg, muse_allowed=muse_ok_cb)
                    lv_labels_cb = assistant.local_verify_labels(self.cfg)
                    need_rec_cb = bool(self.cfg.get('wake_verify')) or (
                        bool(lv_labels_cb)
                        and any(assistant.label_of(w) in lv_labels_cb for w in eff_w_cb)
                        and (
                            any(self._asr_ready(assistant.label_of(w)) for w in eff_w_cb)
                            or (hasattr(kws, 'has_local_verifier') and kws.has_local_verifier())
                        )
                    )
                    kws.set_keep_recent(need_rec_cb)
                    kws.set_gain(self.cfg['kws_gain_db'])
                if hasattr(kws, 'reset'):
                    kws.reset()
                if test_changed and testing and hasattr(kws, 'clear_refractory'):
                    kws.clear_refractory()
            if self._kws_is_native:
                hit = kws.feed(wake_block, energy_sq=wake_energy_sq)
            else:
                hit = kws.feed(wake_block)
            if hit and more is not None:
                log.info('wake word: %s (during the second look)', hit)
                more.append((hit, kws.recent(), kws.last_hit_meta() if hasattr(kws, 'last_hit_meta') else None, block))
                if hasattr(kws, 'clear_refractory'):
                    kws.clear_refractory()
                hit = None
        backlog = self.backlog
        if hit:
            if (kws is not self.kws or test_seq != getattr(self, '_wake_test_seq', 0)
                    or user_gen != getattr(self, '_user_gen', 0) or cfg_seq != getattr(self, '_wake_cfg_seq', 0)):
                return
            log.info('wake word: %s', hit)
            if not testing and self.vad_ended:
                self.uploading = False   # keep what follows for the new question, not the old one
            # Preserve a question spoken immediately after the wake word (and the end of the word for the second look).
            self.backlog = collections.deque(maxlen=199)
            capture = (kws, test_seq, user_gen, cfg_seq, testing, self.backlog)
            hit_meta = kws.last_hit_meta() if hasattr(kws, 'last_hit_meta') else None
            need_rec = bool(
                self.verifier is not None
                or (
                    hit in assistant.local_verify_labels(self.cfg)
                    and (
                        self._asr_ready(hit)
                        or (hasattr(kws, 'has_local_verifier') and kws.has_local_verifier())
                    )
                )
            )
            audio = kws.recent() if need_rec else None
            self.loop.call_soon_threadsafe(
                lambda: asyncio.create_task(self.voice_wake(hit, audio, capture=capture, hit_meta=hit_meta))
            )
        elif backlog is not None and not self.uploading:
            backlog.append(block)
            if isinstance(backlog, list) and len(backlog) > 199:
                del backlog[:-199]   # compat if tests seed list backlog
        elif self.uploading and not getattr(self, '_verifying_wake', 0):
            self.backlog = None
            pkts = []
            frames = (list(backlog) + [block]) if backlog else (block,)
            for b in frames:
                tmp = b * _SCALE_32768
                np.clip(tmp, -32768.0, 32767.0, out=tmp)
                pkts.append(self.encoder.encode(tmp.astype(np.int16)))
            if len(pkts) == 1:
                self.loop.call_soon_threadsafe(self._queue_packet, pkts[0])
            elif pkts:
                self.loop.call_soon_threadsafe(self._queue_packets, pkts)

    _on_block._accepts_energy_sq = True

    def _queue_packet(self, packet):
        if not self._send_q.full():
            self._send_q.put_nowait(packet)

    def _queue_packets(self, packets):
        q = self._send_q
        for p in packets:
            if q.full():
                break
            q.put_nowait(p)

    async def _sender(self):
        while True:
            packet = await self._send_q.get()
            if self.uploading and not (getattr(self, 'remote_mic', None) and self.remote_mic.capturing):
                try:
                    await self.hub.send_audio(packet)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception('sender error')

    # ---- state ----

    def set_state(self, state, *, wake_screen=True):
        prev_state = self.state
        if state in ('idle', 'listening', 'connecting'):
            self._remote_reply = None
        if state == 'idle':
            self._active_route = 'default'
        if state != 'connecting':
            self._silent_verifying = False
        if state != prev_state:
            self.state = state
            self.recognising = False
            log.info('state: %s', state)
            # only on a real change: set_state(self.state) just refreshes the page
            if state == 'idle':
                self._idle_since = time.monotonic()
                if getattr(self, '_screen_held', True):
                    self.screen.release()
                    self._screen_held = False
                if getattr(self, '_reconnect_when_idle', False):
                    self._reconnect_when_idle = False
                    if getattr(getattr(self, 'hub', None), 'connected', False) and callable(getattr(self.hub, 'close', None)):
                        try:
                            asyncio.get_running_loop()
                            self._silent_close = True
                            asyncio.create_task(self.hub.close())
                        except RuntimeError:
                            pass
            else:
                if wake_screen:
                    self.screen.hold()
                    self._invalidate_display_cache()
                    self._screen_held = True
                    if self.screen_phase != 'awake':
                        self.screen_phase = 'awake'
                        self.screen_night = False
                        self._preview_style = None
                        self._screen_preview = False
                        self.events.publish('screen', {'phase': 'awake', 'reason': 'voice'})
                elif not hasattr(self, '_screen_held'):
                    self._screen_held = False
                tw = getattr(self, '_ticker_wake', None)
                if tw is not None:
                    tw.set()
        elif wake_screen and state != 'idle' and not getattr(self, '_screen_held', True):
            self.screen.hold()
            self._invalidate_display_cache()
            self._screen_held = True
            if self.screen_phase != 'awake':
                self.screen_phase = 'awake'
                self.screen_night = False
                self._preview_style = None
                self._screen_preview = False
                self.events.publish('screen', {'phase': 'awake', 'reason': 'voice'})
        muse_call = bool(callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active())
        self.audio.aec_hold = self.state != 'idle' or muse_call
        self.audio.want_mic_level = bool(self.state != 'idle' or self.uploading or muse_call)
        self.events.publish('state', self.status())

    def status(self):
        return {'state': self.state, 'connected': self.hub.connected, 'uploading': self.uploading,
                'recognising': self.recognising or self.awaiting_text,
                'wake_busy': (bool(getattr(self, '_verifying_wake', 0))
                              or time.monotonic() < getattr(self, '_wake_test_until', 0.0)),
                'active_route': str(getattr(self, '_active_route', 'default') or 'default'),
                'muse_call': self._muse_call_active(),
                'muse_call_muted': bool(getattr(getattr(self, 'muse_voice', None), '_muted', False)) if self._muse_call_active() else False,
                'wake_silent': bool(getattr(self, '_silent_verifying', False)),
                'mic': self.keys.mic_on,
                'brightness': self.brightness(), 'screen_off': self.screen_off,
                'screensaver': self.screensaver, 'screen_phase': self.screen_phase,
                'screen_night': self.screen_night,
                'screen_preview': self._screen_preview,
                'screen_style': getattr(self, '_effective_saver_style', Client._effective_saver_style)(self._preview_style or self.screensaver['style']),
                'screen_hold': bool(getattr(self.screen, 'ui_hold', False)),
                'screen_saver_suspended': bool(getattr(self.screen, 'saver_suspended', False)),
                'volume': self.volume}

    def mic_off_toast(self):
        if self.keys.mic_on:
            return False
        self.play('miss')
        self.events.publish('toast', {'kind': 'info', 'text': '麦克风已关，拨回机身上的麦克风开关就能说话'})
        return True

    def _on_mic(self, on):
        log.info('mic switch: %s', 'on' if on else 'off')
        if not on:
            if getattr(self, 'remote_mic', None) and self.remote_mic.session:
                self.remote_mic.session.cancel()
            self.ptt_held = False
            self._user_gen = getattr(self, '_user_gen', 0) + 1
            if hasattr(self, '_cancel_wake_test'):
                self._cancel_wake_test('mic_off')
            else:
                self._wake_test_until = 0.0
                self._wake_test_seq = getattr(self, '_wake_test_seq', 0) + 1
            self.backlog = None
        self.events.publish('toast', {'kind': 'info', 'text': '麦克风已打开' if on else '麦克风已关'})
        if not on and self._muse_call_active():
            try:
                asyncio.get_running_loop()
                asyncio.create_task(self.muse_voice.stop(reason='mic_off'))
                self.events.publish('toast', {'kind': 'info', 'text': '麦克风已关，已挂断 Muse 语音通话'})
            except RuntimeError:
                pass
        if not on and (self.uploading or self.vad_ended or self.awaiting_text):
            self._reply_gen += 1
            self.vad_ended = self.recognising = self.awaiting_text = self.hub_pending = False
            if self.uploading:
                asyncio.create_task(self.stop_uploading())
            else:
                self.set_state('idle')
            if getattr(self.hub, 'connected', False):
                try:
                    asyncio.get_running_loop()
                    self.abort_pending = time.monotonic()
                    asyncio.create_task(self.hub.send({'type': 'abort', 'reason': 'mic_muted'}))
                except RuntimeError:
                    pass
        elif not on and self.state == 'connecting' and not self.in_turn() and not self._muse_call_active():
            self._reply_gen += 1
            self.set_state('idle')
        else:
            self.set_state(self.state)

    def _audio_stall_path(self) -> Path:
        p = getattr(self, '_audio_stall_state_path', AUDIO_STALL_STATE_PATH)
        return Path(p) if not isinstance(p, Path) else p

    def _read_stall_restarts(self, now_m: float) -> list[float]:
        p = self._audio_stall_path()
        try:
            if not p.is_file() or p.is_symlink():
                return []
            raw = json.loads(p.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return []
        stamps = raw.get('restarts') if isinstance(raw, dict) else None
        if not isinstance(stamps, list):
            return []
        out: list[float] = []
        for item in stamps:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                val = float(item)
                if math.isfinite(val) and 0.0 <= (now_m - val) < AUDIO_STALL_WINDOW_S:
                    out.append(val)
        return out

    def _write_stall_restarts(self, stamps: list[float]) -> None:
        p = self._audio_stall_path()
        if not stamps:
            self._clear_stall_state()
            return
        tmp = p.with_name(f'.{p.name}.{os.getpid()}.{time.monotonic_ns()}.tmp')
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                json.dump({'restarts': stamps}, fh)
            os.replace(tmp, p)
        except OSError as exc:
            with contextlib.suppress(OSError):
                tmp.unlink()
            log.debug('audio stall state not written: %s', exc)

    def _clear_stall_state(self) -> None:
        p = self._audio_stall_path()
        with contextlib.suppress(OSError):
            if not p.is_symlink():
                p.unlink()

    def _handle_audio_stall(self, reason: str, *, now: float | None = None, exit_fn=None) -> bool:
        """Circuit-break repeated audio stalls (max 2 auto-restarts / 300s) to preserve :8090 UI and screen blanking."""
        reason_s = str(reason or 'audio stalled').strip()[:200]
        if getattr(self, '_audio_degraded', False):
            self._audio_error = reason_s
            return True
        now_m = time.monotonic() if now is None else float(now)
        recent = self._read_stall_restarts(now_m)
        if len(recent) < AUDIO_STALL_MAX_RESTARTS:
            recent.append(now_m)
            self._write_stall_restarts(recent)
            log.error(
                'audio is dead (%s): exiting to be restarted (%d/%d in %ds)',
                reason_s, len(recent), AUDIO_STALL_MAX_RESTARTS, int(AUDIO_STALL_WINDOW_S),
            )
            (exit_fn or os._exit)(1)
            return False
        self._audio_degraded = True
        self._audio_error = reason_s
        self._audio_healthy_cleared = False
        self._audio_healthy_since = 0.0
        self._audio_recover_attempt = 0
        self._audio_recover_next_at = now_m + AUDIO_RECOVER_BACKOFF_S[0]
        log.error(
            'audio is dead (%s): circuit breaker tripped (%d restarts in %ds), staying in degraded mode',
            reason_s, len(recent), int(AUDIO_STALL_WINDOW_S),
        )
        return True

    def _watch_audio(self, now: float) -> None:
        """Called by the ticker: the sound has to go on. A lost wake-up is mended by the streams themselves within half a
        second (audio.py); what is dead for longer (PipeWire restarted, the DSP hung) is opened again here."""
        stalled = self.audio.stalled()
        healthy_fn = getattr(self.audio, 'callbacks_healthy', None)
        if not stalled and callable(healthy_fn) and healthy_fn():
            self._on_audio_healthy(now=now)
        elif getattr(self, '_audio_degraded', False):
            # restarting did not help either: the page and the screen stay alive, and the sound is tried again now and then
            if stalled:
                self._audio_error = stalled
            if now >= getattr(self, '_audio_recover_next_at', 0.0) and not getattr(self, '_audio_recovering', False):
                self._audio_task = asyncio.create_task(self._try_recover_audio())
        elif stalled and not getattr(self, '_audio_reviving', False):
            self._audio_reviving = True
            self._audio_task = asyncio.create_task(self._revive_audio())

    async def _open_audio(self, open_fn, limit: float | None = None) -> None:
        """Run open_fn (it opens streams, and blocks as long as PipeWire does not answer) and wait until the callbacks run."""
        async with asyncio.timeout(limit):
            await asyncio.to_thread(open_fn)
        end = time.monotonic() + AUDIO_REVIVE_TRY_S
        while not self.audio.callbacks_healthy():
            if time.monotonic() > end:
                raise RuntimeError('opened, but no callback')
            await asyncio.sleep(0.05)

    async def _revive_audio(self) -> None:
        """Open the dead stream again while the other one goes on: with the speaker's gone the wake word still hears, and
        nothing has to be loaded again (a restart is 16-30 s without a wake word). If that does not help: restart."""
        audio, began, tries, error = self.audio, time.monotonic(), 0, ''
        try:
            await asyncio.sleep(AUDIO_LOOK_AGAIN_S)
            dead = audio.dead()
            if not dead:
                return
            why = ', '.join(f'{text} (its thread: {audio.waiting_in(which)})' for which, text in dead.items())
            self._audio_revived = [at for at in self._audio_revived if began - at < AUDIO_STALL_WINDOW_S]
            if len(self._audio_revived) >= AUDIO_REVIVE_MAX:
                error = f'already opened again {len(self._audio_revived)} times'
            while not error or (tries and time.monotonic() - began < AUDIO_REVIVE_S):
                tries += 1
                try:
                    await self._open_audio(lambda: audio.reopen(tuple(dead)), began + AUDIO_REVIVE_S - time.monotonic())
                except TimeoutError:
                    error = 'PipeWire does not answer'
                    break
                except Exception as exc:
                    error = str(exc)[:120] or type(exc).__name__
                    await asyncio.sleep(AUDIO_REVIVE_PAUSE_S)
                    dead = {**dead, **audio.dead()}
                    if not audio.callbacks_healthy():
                        continue
                self._audio_revived.append(time.monotonic())
                log.warning('audio: %s; opened again in place after %.1f s (try %d)', why, time.monotonic() - began, tries)
                return
            self._handle_audio_stall(f'{why}; opening it again did not help: {error}')
        except Exception as exc:
            log.exception('audio: reviving failed')
            self._handle_audio_stall(f'reviving failed: {exc}')
        finally:
            self._audio_reviving = False

    async def _try_recover_audio(self) -> None:
        if getattr(self, '_audio_recovering', False):
            return
        self._audio_recovering = True
        try:
            await self._open_audio(getattr(self.audio, 'restart', None) or self.audio.start)
            log.info('audio in-process recovery succeeded: streams reopened')
            self._audio_degraded = False
            self._audio_error = ''
            self._audio_recover_attempt = 0
            self._audio_healthy_since = time.monotonic()
            self._audio_healthy_cleared = False
        except Exception as exc:
            attempt = getattr(self, '_audio_recover_attempt', 0) + 1
            self._audio_recover_attempt = attempt
            idx = min(attempt, len(AUDIO_RECOVER_BACKOFF_S) - 1)
            delay = AUDIO_RECOVER_BACKOFF_S[idx]
            self._audio_recover_next_at = time.monotonic() + delay
            self._audio_error = f'audio recovery failed: {str(exc)[:160]}'
            log.warning('audio in-process recovery attempt %d failed (%s); next retry in %ds', attempt, exc, int(delay))
        finally:
            self._audio_recovering = False

    def _on_audio_healthy(self, *, now: float | None = None) -> None:
        now_m = time.monotonic() if now is None else float(now)
        since = getattr(self, '_audio_healthy_since', 0.0)
        if since <= 0.0:
            since = self._audio_healthy_since = now_m
        if getattr(self, '_audio_degraded', False) or getattr(self, '_audio_error', ''):
            log.info('audio callbacks recovered: leaving degraded mode (%s)', self._audio_error)
            self._audio_degraded = False
            self._audio_error = ''
            self._audio_recover_attempt = 0
        if not getattr(self, '_audio_healthy_cleared', False):
            sustained_fn = getattr(self.audio, 'sustained_healthy', None)
            if callable(sustained_fn):
                is_sustained = bool(sustained_fn(min_seconds=AUDIO_HEALTHY_CLEAR_S))
            else:
                is_sustained = (
                    (now_m - since) >= AUDIO_HEALTHY_CLEAR_S
                    and getattr(self.audio, '_in_ticks', 0) >= 5
                    and getattr(self.audio, '_out_ticks', 0) >= 5
                )
            if is_sustained:
                self._clear_stall_state()
                self._audio_healthy_cleared = True

    def health(self):
        """For the updater's self-test after installing a version (thinksmart-update)."""
        stalled = self.audio.stalled()
        try:
            streams_ok = bool(self.audio._streams) and all(s.active for s in self.audio._streams)
        except Exception:
            streams_ok = False
        degraded = bool(getattr(self, '_audio_degraded', False))
        audio_ok = streams_ok and not degraded and not stalled
        err = ''
        if not audio_ok:
            err = str(getattr(self, '_audio_error', '') or stalled or ('' if streams_ok else 'audio streams not running'))
        return {
            'audio': audio_ok,
            'audio_error': err or None,
            'hub': self.hub_seen > 0 and time.monotonic() - self.hub_seen < 30,
        }

    def snapshot(self, brief=False):
        out = {'status': self.status(), 'alarms': self.alarm_view(), 'bluetooth': self.bt.view()}
        if not brief:
            out['models'] = self.models
            out['thread'] = {'entry': self.view_entry(), 'messages': self.threads.get(self.view_entry(), [])}
        if getattr(self, 'airplay_state', None) is not None:
            out['airplay'] = self.airplay_state
        return out

    def view_entry(self):
        cur = self.models.get('current')
        return self.entry or (cur['entry'] if cur else None)

    def play(self, name):
        sound = self.sounds.get(name)
        if sound is not None:
            self.audio.player.push(sound)
            bg = getattr(self.audio, 'background', None)
            if bg is not None:
                bg.target = self.background_target()
            tw = getattr(self, '_ticker_wake', None)
            if tw is not None:
                tw.set()

    # ---- actions (from the wake word and the page) ----

    async def ensure_connected(self, quiet=False):
        async with self.connecting:
            return await self._connect(quiet=quiet)

    async def _connect(self, quiet=False):
        if getattr(self.hub, '_closing', False):
            await self.hub.close()
        if self.hub.connected:
            return True
        if not quiet:
            self.set_state('connecting')
        self.tools_listed.clear()
        try:
            await self.hub.connect()
        except Exception as e:
            log.warning('cannot reach the hub: %s', e)
            if not quiet:
                self.play('error')
                self.events.publish('toast', {'kind': 'error', 'text': '连不上小智网关，请检查网关是否在运行'})
                self.set_state('idle')
            return False
        self.decoder = None
        # a new connection has no old reply to drop: the hub's own announcements (reports) send no
        # "tts start", so a mute left over from the last abort/end would silence them
        self.mute_audio = False
        self._silent_close = False
        if quiet and self.state == 'idle':
            self.events.publish('state', self.status())
        return True

    @staticmethod
    def _need_keep_recent(cfg, eff_words, kws_dir: str) -> bool:
        if bool(cfg.get('wake_verify')):
            return True
        lv_labels = assistant.local_verify_labels(cfg)
        if not lv_labels:
            return False
        if not any(assistant.label_of(w) in lv_labels for w in (eff_words or ())):
            return False
        kp = Path(kws_dir)
        return (kp / 'encoder.onnx').is_file() and (kp / 'tokens.txt').is_file()

    @staticmethod
    def _append_verify_tail(audio, my_backlog, hit_meta, max_extra_s: float = 0.18, since=None):
        """The sound of a hit with what the microphone has brought since (since: the last block before the hit,
        when it is not the one the backlog began with)."""
        if audio is None or my_backlog is None:
            return audio, hit_meta
        try:
            blocks = _blocks_after(my_backlog, since)
        except Exception:
            return audio, hit_meta
        if not blocks:
            return audio, hit_meta
        max_n = int(16000 * max_extra_s)
        parts = []
        acc = 0
        for b in blocks:
            if b is None or len(b) == 0:
                continue
            parts.append(b)
            acc += len(b)
            if acc >= max_n:
                break
        if not parts:
            return audio, hit_meta
        extra = parts[0] if len(parts) == 1 else np.concatenate(parts)
        if len(extra) > max_n:
            extra = extra[:max_n]
        out_audio = np.concatenate([audio, extra]) if len(audio) else extra
        if hit_meta and len(hit_meta) == 2:
            adj_meta = (hit_meta[0], float(hit_meta[1]) + len(extra) / 16000.0)
        else:
            adj_meta = hit_meta
        return out_audio, adj_meta

    def _with_more_sound(self, audio, my_backlog, hit_meta, since, by):
        """For the second try of a second look: the hit with 0.45 s of what followed. Measured with a television
        running, that is worth 8 of 100 calls. The first try has taken most of the time; waits for the rest
        (in the worker thread), not longer than `by`."""
        while (my_backlog is not None and time.monotonic() < by
               and sum(len(b) for b in _blocks_after(my_backlog, since)) < 0.45 * 16000):
            time.sleep(0.02)
        return self._append_verify_tail(audio, my_backlog, hit_meta, 0.45, since)

    def _maybe_start_asr(self, cfg=None, eff_words=None):
        """r87: load the local recogniser (in the background) once a locally checked wake word is on."""
        av = getattr(self, 'asr_verify', None)
        if av is None:
            return
        cfg = cfg if cfg is not None else (getattr(self, 'cfg', None) or {})
        if eff_words is None:
            eff_words = assistant.effective_wake_words(cfg, muse_allowed=bool(getattr(self, '_muse_plugin_on', True)))
        lv = assistant.local_verify_labels(cfg)
        if lv and any(assistant.label_of(w) in lv for w in (eff_words or ())):
            av.start()

    @staticmethod
    def _asr_took_over():
        """r109: the second look is wake_asr's from now on. The wake word model's own recognisers leave memory
        (they come back if wake_asr ever fails), and so does what loading its 80 MB model left behind."""
        from .bridge import _get_client_malloc_trim
        from .kws import rest_local_recognizers
        rest_local_recognizers()
        trim_fn = _get_client_malloc_trim()
        if trim_fn is not None:
            trim_fn(0)

    def _asr_ready(self, label) -> bool:
        av = getattr(self, 'asr_verify', None)
        return bool(av is not None and av.ready() and av.supports(label))

    def _local_wake_check(self, kws_obj, audio, label, meta, later=None):
        """r87: second look on this device -> (the wake word that was said, or ''; why). The local recogniser
        (wake_asr) once it is loaded; before that, or if it fails, the wake word model's own check
        (kws.Kws.verify_local_hit). later: () -> (audio, meta) with the sound that has come in since."""
        if self._asr_ready(label):
            av = self.asr_verify
            try:
                word, why, text = av.look(label, audio, meta, strict=self._local_strict_level(),
                                          words=self._words_on(), later=later)
                self._wake_heard = wake_asr.short(text)
                kws_obj.last_local_heard = f'"{self._wake_heard}" {av.last_ms} ms'
                return word, why
            except Exception as exc:
                log.warning('wake asr check failed, using the wake word model: %s', exc)
        ok, why = kws_obj.verify_local_hit(audio, label, meta, self._local_strict_level())
        self._wake_heard = ''
        return (label if ok else ''), why

    def _words_on(self) -> frozenset:
        """The wake words that are switched on, by name."""
        words = assistant.effective_wake_words(self.cfg, muse_allowed=bool(getattr(self, '_muse_plugin_on', True)))
        return frozenset(assistant.label_of(w) for w in words)

    def _local_strict_level(self) -> int:
        """How sure the second look has to be: 2 防误醒, 1 默认, 0 高灵敏.

        config.json `wake_local_strict` (0-2) overrides the sensitivity preset when set."""
        cfg = getattr(self, 'cfg', None) or {}
        raw = cfg.get('wake_local_strict')
        if raw is not None:
            try:
                lv = int(raw)
            except (TypeError, ValueError):
                lv = None
            if lv is not None:
                return 0 if lv < 0 else (2 if lv > 2 else lv)
        return assistant.wake_strictness(cfg)

    async def _second_look(self, kws_obj, label, audio, hit_meta, backlog):
        """r111: check a wake word hit on this device -> (the word that was said, or ''; why; the sound).

        The spotter goes on listening meanwhile (_on_block, _wake_more). What it catches is looked at next: a call
        right behind a false alarm, or into the talk of a television, is not lost. The question then starts behind
        the hit that counted, so the backlog before it goes."""
        more = getattr(self, '_wake_more', None)
        since = None
        if hasattr(kws_obj, 'clear_refractory'):
            kws_obj.clear_refractory()
        while True:
            await asyncio.sleep(0.05)
            sound, meta = self._append_verify_tail(audio, backlog, hit_meta, since=since)
            later = functools.partial(self._with_more_sound, audio, backlog, hit_meta, since, time.monotonic() + 0.6)
            word, why = await asyncio.to_thread(self._local_wake_check, kws_obj, sound, label, meta, later)
            log.info('local wake check %s -> %s (%s, heard %s)', label,
                     ('accepted' if word == label else f'accepted as {word}') if word else 'ignored', why,
                     getattr(kws_obj, 'last_local_heard', '') or '-')
            if word or not more:
                break
            label, audio, hit_meta, since = more.popleft()
        if word:
            self._wake_more = None            # nothing after the call may wake again
            if hasattr(kws_obj, 'hold_refractory'):
                kws_obj.hold_refractory()
            if since is not None and backlog is not None:
                for _ in range(len(backlog) - len(_blocks_after(backlog, since))):
                    backlog.popleft()
        return word, why, sound

    async def voice_wake(self, label, audio, *, capture=None, hit_meta=None):
        """The wake word model fired. Local Stage-1.5 verification and optional hub verification
        filter false positives silently before waking the screen or playing chimes; meanwhile
        backlog keeps preserving any question spoken right after the wake word."""
        my_backlog = self.backlog if capture is None else capture[-1]
        cfg_seq = getattr(self, '_wake_cfg_seq', 0)
        testing = time.monotonic() < getattr(self, '_wake_test_until', 0.0)
        route = self._route_for_label(label) if hasattr(self, '_route_for_label') else 'default'
        wake_kw = {'route': route, 'wake_label': label} if route == 'muse' else {}
        chime_kw = {'route': route, 'label': label} if route == 'muse' else {}
        kws_obj = getattr(self, 'kws', None)
        lv_labels = assistant.local_verify_labels(getattr(self, 'cfg', None))
        has_local_v = bool(
            audio is not None
            and label in lv_labels
            and kws_obj is not None
            and (
                (hasattr(kws_obj, 'has_local_verifier') and kws_obj.has_local_verifier())
                or self._asr_ready(label)
            )
        )
        # [Claude r106] 'wake_verify': 'hub' sends the recording to the hub's recogniser: only for the words
        # this device cannot check itself. What 你好小智 / 你好缪斯 heard stays here (the user, 12-18)
        ask_hub = getattr(self, 'verifier', None) is not None and not (has_local_v and self._asr_ready(label))
        more = None
        try:
            if capture is not None:
                kws, test_seq, user_gen, captured_cfg, was_testing, _ = capture
                if (kws is not self.kws or test_seq != getattr(self, '_wake_test_seq', 0)
                        or user_gen != getattr(self, '_user_gen', 0)
                        or captured_cfg != cfg_seq or was_testing != testing):
                    return
            if getattr(getattr(self, 'keys', None), 'mic_on', True) is False:
                return
            if has_local_v and not self.ring:
                self._wake_more = more = collections.deque(maxlen=3)
            if self._intercom_active() or (callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active()):
                log.info('voice_wake suppressed: call active')
            elif testing:
                if self.ring:
                    return
                wt_seq = getattr(self, '_wake_test_seq', 0)
                session = getattr(self, '_wake_test_session', None)
                self._wake_test_until = 0.0
                v_ok, v_text = True, ''
                verification_unavailable = False
                local_why = 'skipped'
                verify_audio = audio
                if has_local_v or ask_hub:
                    self._verifying_wake = getattr(self, '_verifying_wake', 0) + 1
                    try:
                        if has_local_v:
                            word, local_why, verify_audio = await self._second_look(
                                kws_obj, label, audio, hit_meta, my_backlog)
                            v_ok = bool(word)
                            if wt_seq != getattr(self, '_wake_test_seq', 0) or cfg_seq != getattr(self, '_wake_cfg_seq', 0):
                                return
                            label = word or label
                        if v_ok and ask_hub:
                            res_chk = await self._check_wake(label, verify_audio)
                            verification_unavailable = bool(res_chk.get('error')) or res_chk.get('why') == 'empty'
                            label_ok = wake_verify.label_matches(label, res_chk.get('why'))
                            v_ok = bool(res_chk.get('ok')) and not verification_unavailable and label_ok
                            v_text = str(res_chk.get('text') or '')
                        elif not v_ok:
                            v_text = getattr(self, '_wake_heard', '').strip('-') or '没听清'
                    finally:
                        self._verifying_wake = max(0, getattr(self, '_verifying_wake', 1) - 1)
                if wt_seq != getattr(self, '_wake_test_seq', 0):
                    return
                self._wake_test_session = None
                if (cfg_seq == getattr(self, '_wake_cfg_seq', 0) and not self.ring
                        and not self._intercom_active()
                        and not (callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active())
                        and getattr(getattr(self, 'keys', None), 'mic_on', True)):
                    scr = getattr(self, 'screen', None)
                    if scr is not None:
                        scr.poke('admin')
                    if hasattr(self, 'play'):
                        self.play('wake_plain' if v_ok else 'miss')
                    if hasattr(self, 'events') and self.events is not None:
                        self.events.publish('wake_test', {
                            'ok': v_ok,
                            'test_id': session[1] if session is not None else None,
                            'label': label,
                            'text': v_text,
                            'verified': bool(ask_hub or has_local_v) and not verification_unavailable,
                            **({'verification_unavailable': True} if verification_unavailable else {}),
                            'at': int(time.time()),
                        })
            elif self.ring or (not ask_hub and not has_local_v):
                await self.wake('voice', **wake_kw)
            elif self.in_turn():
                # don't cut a reply off for what may not be the wake word
                u_gen = getattr(self, '_user_gen', 0)
                was_vad_ended = bool(self.vad_ended)
                self._verifying_wake = getattr(self, '_verifying_wake', 0) + 1
                chk_res = None
                ok = False
                try:
                    verify_audio = audio
                    ok_loc = True
                    if has_local_v:
                        word, why_loc, verify_audio = await self._second_look(
                            kws_obj, label, audio, hit_meta, my_backlog)
                        ok_loc = bool(word)
                        if not ok_loc:
                            chk_res = {'ok': False, 'text': None, 'why': why_loc}
                        elif word != label:      # the wake word model took one word for the other: go by what was said
                            label, route = word, self._route_for_label(word)
                    if ok_loc and ask_hub:
                        chk_res = await self._check_wake(label, verify_audio)
                        ok = bool(chk_res['ok'])
                    elif ok_loc:
                        ok = True
                        chk_res = {'ok': True, 'text': None, 'why': 'local_ok'}
                finally:
                    self._verifying_wake = max(0, getattr(self, '_verifying_wake', 1) - 1)
                    self._silent_verifying = False
                if not ok:
                    if hasattr(kws_obj, 'clear_refractory'):
                        kws_obj.clear_refractory()
                if not self.ptt_held and u_gen == getattr(self, '_user_gen', 0) and cfg_seq == getattr(self, '_wake_cfg_seq', 0):
                    if ok and (self.in_turn() or self.state in ('idle', 'listening')):
                        eff_route, eff_label = (
                            self._route_for_verified(label, chk_res, route)
                            if hasattr(self, '_route_for_verified') else (route, label)
                        )
                        eff_wake_kw = {'route': eff_route, 'wake_label': eff_label} if eff_route == 'muse' else {}
                        await self.wake('voice', **eff_wake_kw)
                    elif (not ok and was_vad_ended and self.state == 'listening'
                          and not self.uploading and not self.vad_ended and not self.recognising
                          and not self.awaiting_text and self.hub.connected and self.keys.mic_on):
                        now_m = time.monotonic()
                        self.uploading = True
                        self.listen_since = now_m
                        self.deadline = now_m + max(3, self.cfg['follow_up_seconds'])
            elif not self.mic_off_toast():
                disp = getattr(self, 'display', None)
                try:
                    was_blank = bool(disp is not None and not disp.snapshot().get('screen_on', True))
                except Exception:
                    was_blank = False
                not_awake = was_blank or (getattr(self, 'screen_phase', 'awake') != 'awake')
                # Hold off chime & screen wake while local/hub verification checks the trigger
                deferred_chime = not_awake or has_local_v
                if not deferred_chime:
                    self.chime('voice', **chime_kw, defer_muse_toast=ask_hub)
                    self.screen.poke()
                self._silent_verifying = bool(deferred_chime)
                self.set_state('connecting', wake_screen=not deferred_chime)
                self._reply_gen += 1
                gen = self._reply_gen
                was_connected = bool(self.hub.connected)
                conn_task = None
                if not was_connected and hasattr(self, 'ensure_connected') and callable(getattr(self.hub, 'connect', None)):
                    conn_task = asyncio.create_task(self.ensure_connected(quiet=True))
                self._verifying_wake = getattr(self, '_verifying_wake', 0) + 1
                chk_res = None
                ok = False
                try:
                    verify_audio = audio
                    ok_loc = True
                    if has_local_v:
                        word, why_loc, verify_audio = await self._second_look(
                            kws_obj, label, audio, hit_meta, my_backlog)
                        ok_loc = bool(word)
                        if not ok_loc:
                            chk_res = {'ok': False, 'text': None, 'why': why_loc}
                        elif word != label:      # the wake word model took one word for the other: go by what was said
                            label, route = word, self._route_for_label(word)
                    if ok_loc and ask_hub:
                        chk_res = await self._check_wake(label, verify_audio)
                        ok = bool(chk_res['ok'])
                    elif ok_loc:
                        ok = True
                        chk_res = {'ok': True, 'text': None, 'why': 'local_ok'}
                finally:
                    self._verifying_wake = max(0, getattr(self, '_verifying_wake', 1) - 1)
                    self._silent_verifying = False
                if not ok:
                    if hasattr(kws_obj, 'clear_refractory'):
                        kws_obj.clear_refractory()
                def _cleanup_unused_prewarm():
                    if was_connected or not callable(getattr(self.hub, 'close', None)):
                        return
                    async def _close_prewarmed_ws():
                        if conn_task is not None:
                            try:
                                await conn_task
                            except Exception:
                                pass
                        if (
                            self.state == 'idle'
                            and not self.ptt_held
                            and self._reply_gen == gen
                            and getattr(self.hub, 'connected', False)
                        ):
                            self._silent_close = True
                            try:
                                await self.hub.close()
                            except Exception:
                                self._silent_close = False
                    asyncio.create_task(_close_prewarmed_ws())

                conn_failed = (
                    conn_task is not None and conn_task.done() and not conn_task.cancelled()
                    and not conn_task.exception() and conn_task.result() is False
                )
                if self.ptt_held or gen != self._reply_gen or cfg_seq != getattr(self, '_wake_cfg_seq', 0):
                    if not self.ptt_held and self.state == 'idle':
                        if conn_task is not None and not conn_task.done():
                            conn_task.cancel()
                        elif not was_connected and getattr(self.hub, 'connected', False) and callable(getattr(self.hub, 'close', None)):
                            self._silent_close = True
                            try:
                                await self.hub.close()
                            except Exception:
                                self._silent_close = False
                    elif (not self.ptt_held and self.state == 'connecting' and cfg_seq != getattr(self, '_wake_cfg_seq', 0)
                          and not (callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active())):
                        self.set_state('idle')
                        _cleanup_unused_prewarm()
                    elif not self.ptt_held and callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active():
                        _cleanup_unused_prewarm()
                elif ok and (self._intercom_active() or (callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active())):
                    log.info('voice_wake suppressed after verification: call active')
                    if self.state == 'connecting' and not (callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active()):
                        self.set_state('idle')
                    _cleanup_unused_prewarm()
                elif ok and self.state == 'connecting':
                    if conn_failed:
                        if deferred_chime:
                            self.screen.poke()
                        self.play('error')
                        self.events.publish('toast', {'kind': 'error', 'text': '连不上小智网关，请检查网关是否在运行'})
                        self.set_state('idle')
                    else:
                        eff_route, eff_label = (
                            self._route_for_verified(label, chk_res, route)
                            if hasattr(self, '_route_for_verified') else (route, label)
                        )
                        eff_wake_kw = {'route': eff_route, 'wake_label': eff_label} if eff_route == 'muse' else {}
                        if not deferred_chime and eff_route == 'muse':
                            self.events.publish('toast', {'kind': 'info', 'text': '已唤醒 Muse 云电脑'})
                        if not deferred_chime and eff_route != route:
                            self.events.publish('woke', {'source': 'voice', 'route': eff_route, 'label': eff_label})
                        await self.wake('voice', chimed=not deferred_chime, **eff_wake_kw)
                elif self.state == 'connecting':
                    if not (callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active()):
                        log.info('not the wake word after all: back to idle')
                        self.set_state('idle')
                        _cleanup_unused_prewarm()
                elif self.state == 'idle' and not self.ptt_held:
                    _cleanup_unused_prewarm()
        finally:
            if more is not None and getattr(self, '_wake_more', None) is more:
                self._wake_more = None
            if not self.uploading and self.backlog is my_backlog:
                self.backlog = None

    async def _check_wake(self, label, audio):
        v = self.verifier
        if v is None:
            return {'ok': True, 'text': None, 'why': 'disabled'}
        revision = getattr(self, '_wake_cfg_seq', 0)
        try:
            result = await asyncio.get_running_loop().run_in_executor(None, v.check, audio, label)
        finally:
            if self.verifier is not v and getattr(self, '_verifying_wake', 0) <= 1:
                old_chk = getattr(v, 'checker', None)
                if callable(getattr(old_chk, 'close', None)):
                    try:
                        old_chk.close()
                    except Exception:
                        pass
        if revision != getattr(self, '_wake_cfg_seq', 0) or self.verifier is not v:
            return {'ok': False, 'text': None, 'why': 'settings_changed'}
        return result

    def _muse_plugin_enabled(self) -> bool:
        from . import plugins
        return bool(plugins.is_plugin_enabled('muse'))

    def _route_for_label(self, label):
        if not self._muse_plugin_enabled() or not bool(self.cfg.get('muse_wake_enabled')):
            return 'default'
        muse_lbl = assistant.label_of(self.cfg.get('muse_wake_word') or assistant.MUSE_DEFAULT_WAKE_WORD)
        return 'muse' if muse_lbl and (label or '').strip() == muse_lbl else 'default'

    def _route_for_verified(self, kws_label, chk_res, fallback_route):
        muse_on = bool(self._muse_plugin_enabled() and bool(self.cfg.get('muse_wake_enabled')))
        safe_fallback = fallback_route if (fallback_route != 'muse' or muse_on) else 'default'
        why = str((chk_res or {}).get('why') or '').strip()
        if not why or why in ('unclear', 'unclear non-primary', 'disabled', 'empty', 'settings_changed', 'local_ok'):
            return safe_fallback, kws_label
        if muse_on:
            muse_lbl = assistant.label_of(self.cfg.get('muse_wake_word') or assistant.MUSE_DEFAULT_WAKE_WORD)
            if muse_lbl and wake_verify.label_matches(muse_lbl, why):
                return 'muse', muse_lbl
        for w in (self.cfg.get('wake_words') or ()):
            if isinstance(w, str) and w.strip():
                lbl = assistant.label_of(w)
                if lbl and wake_verify.label_matches(lbl, why):
                    return 'default', lbl
        return safe_fallback, kws_label

    def chime(self, source, route='default', label=None, defer_muse_toast=False):
        _interrupt_internal_clip(self)
        kind = self.cfg.get('wake_sound', 'zai')
        if kind != 'off':
            self.play('wake_plain' if kind == 'chime' else 'wake')
        payload = {'source': source, 'route': route}
        if label:
            payload['label'] = label
        self.events.publish('woke', payload)
        if route == 'muse' and not defer_muse_toast:
            self.events.publish('toast', {'kind': 'info', 'text': '已唤醒 Muse 云电脑'})

    def in_turn(self):
        """The hub is recognising, thinking or speaking: the wake word interrupts it."""
        return (self.state in ('thinking', 'speaking') or self.vad_ended) and self.hub.connected

    async def wake(self, source='button', chimed=False, route='default', wake_label=None):
        self._silent_verifying = False
        self._user_gen = getattr(self, '_user_gen', 0) + 1
        if hasattr(self, '_cancel_wake_test'):
            self._cancel_wake_test(f'wake_{source}')
        else:
            self._wake_test_until = 0.0
            self._wake_test_seq = getattr(self, '_wake_test_seq', 0) + 1
        if source != 'voice':
            self.backlog = None
        if self._intercom_active() or self._muse_call_active():
            log.info('wake (%s) suppressed: call active', source)
            self.backlog = None
            if not self._muse_call_active():
                self._active_route = 'default'
                if self.state == 'connecting' and not self.in_turn():
                    self.set_state('idle')
            return
        was_ring = bool(self.ring)
        if was_ring:
            await self.stop_alarm()   # the wake word stops a ring (no snooze: "再睡 10 分钟" is said next)
            self.backlog = None
            route = 'default'
        if self.preview:
            await self._stop_preview()
            await self._stop_broadcast()   # a tone being tried: the answer must not queue behind it
        if self.mic_off_toast():
            self.backlog = None
            self._active_route = 'default'
            if self.state == 'connecting' and not self.in_turn():
                self.set_state('idle')
            return
        if self.in_turn():
            await self.abort('wake_word_detected', keep_backlog=(source == 'voice'))
        _interrupt_internal_clip(self)
        eff_route = 'muse' if (route == 'muse' and self._muse_plugin_enabled()) else 'default'
        self._active_route = eff_route
        self._reply_gen += 1
        gen = self._reply_gen
        if not chimed:
            self.chime(source, route=eff_route, label=wake_label)
        self.screen.poke()
        reused = bool(self.hub.connected)
        if not reused and self.state == 'connecting':
            self.set_state('connecting')
        if not await self.ensure_connected():
            if gen == getattr(self, '_reply_gen', gen):
                self._active_route = 'default'
            return
        if gen != self._reply_gen:
            return
        if self.ring or self._intercom_active() or self._muse_call_active() or not self.keys.mic_on:
            if gen == self._reply_gen and not self._muse_call_active():
                self._active_route = 'default'
                if self.state == 'connecting':
                    self.set_state('idle')
            return
        started = await self.start_listening('realtime')
        if (
            not started
            and reused
            and gen == self._reply_gen
            and not self.ring
            and not self._intercom_active()
            and not self._muse_call_active()
            and self.keys.mic_on
            and callable(getattr(self.hub, 'close', None))
        ):
            self._silent_close = True
            await self.hub.close()
            if (
                await self.ensure_connected()
                and gen == self._reply_gen
                and not self.ring
                and not self._intercom_active()
                and not self._muse_call_active()
                and self.keys.mic_on
            ):
                started = await self.start_listening('realtime')
        if not started:
            if gen == self._reply_gen:
                self._active_route = 'default'
                if self.state == 'connecting':
                    self.set_state('idle')
            return
        self.heard = False
        try:
            wl = float(self.cfg.get('wake_listen_seconds', WAKE_LISTEN))
        except (TypeError, ValueError):
            wl = float(WAKE_LISTEN)
        self.deadline = time.monotonic() + max(3.0, min(30.0, wl))

    async def start_listening(self, mode):
        self._blank_after_reply = False
        eff_route = 'muse' if (getattr(self, '_active_route', 'default') == 'muse' and self._muse_plugin_enabled()) else 'default'
        self._active_route = eff_route
        msg_start = {'type': 'listen', 'state': 'start', 'mode': mode, 'route': eff_route}
        press = getattr(getattr(self, 'remote_mic', None), 'session', None)
        if mode == 'manual' and press is not None and press.pid == self._ptt_active_press_id:
            press.prepare_input(self.hub, msg_start)
        if not await self.hub.send(msg_start) or not self.hub.connected:
            return False
        if self._send_q is not None:
            while not self._send_q.empty():
                try:
                    self._send_q.get_nowait()
                except asyncio.QueueEmpty:
                    break
        self.uploading = True
        self.listen_mode = mode
        self.vad_ended = False
        self.listen_since = time.monotonic()
        self.awaiting_text = False
        self.hub_pending = False
        if self.aborted_at is not None:
            log.info('listening again %.0f ms after the abort', (self.listen_since - self.aborted_at) * 1000)
            self.aborted_at = None
        self.set_state('listening')
        return True

    async def stop_uploading(self, missed=False):
        self.uploading = False
        self.deadline = None
        self.vad_ended = self.hub_pending = self.awaiting_text = self.recognising = False
        if missed:
            self.play('miss')
            if getattr(self, '_active_route', 'default') == 'muse':
                ww0 = assistant.label_of(self.cfg.get('muse_wake_word') or assistant.MUSE_DEFAULT_WAKE_WORD) or assistant.MUSE_DEFAULT_LABEL
            else:
                ww0 = assistant.label_of((self.cfg.get('wake_words') or ['你好小智'])[0]) or '你好小智'
            self.events.publish('toast', {'kind': 'info', 'text': f'没听清，可以再说一次「{ww0}」'})
        self._muse_live_stt = ''
        self._muse_live_stt_at = 0.0
        self.set_state('idle')
        # [Claude r106] 说一声不听了。以前只是不再发声音，服务端一直以为还在听：连接不超时（最长挂过两小时，
        # 里面的日期、音色都是旧的），后台换了音色也不让这条连接重连，下一次唤醒还是旧的
        if getattr(self.hub, 'connected', False):
            await self.hub.send({'type': 'listen', 'state': 'cancel'})

    async def finish_follow_up(self):
        """Silently end an idle follow-up listening window without closing the hub session.
        Refuses if the user is actively/recently speaking or recognition is in flight."""
        now = time.monotonic()
        recently_spoke = (
            self.speech_end > self.listen_since + 0.4
            and (now - self.speech_end) < 1.8
        )
        if (
            self.state != 'listening'
            or not self.uploading
            or not self.heard
            or self.recognising
            or self.vad_ended
            or self.hub_pending
            or recently_spoke
        ):
            return False
        await self.stop_uploading(missed=False)
        return True

    async def abort(self, reason=None, *, keep_backlog=False):
        self._remote_reply = None
        if callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active():
            if reason in ('alarm_ringing', 'intercom', 'mic_muted', 'shutdown', 'plugin_disabled'):
                await self.muse_voice.stop(reason=reason)
            else:
                await self.muse_voice.barge_in()
            return
        self._silent_verifying = False
        self._reply_gen += 1
        self._user_gen = getattr(self, '_user_gen', 0) + 1
        if not keep_backlog:
            self.backlog = None
        now = time.monotonic()
        phase = 'recognising' if self.vad_ended or self.awaiting_text else self.state
        # how much of this reply was actually heard: the hub keeps only that in the context
        played = max(self.reply_samples / OUT_RATE - self.audio.player.buffered(), 0)
        msg = {'type': 'abort', 'played_ms': int(played * 1000)}
        if reason:
            msg['reason'] = reason
        self.audio.player.trim(0)
        self.mute_audio = True
        self.listen_after_reply = False
        self._suppress_followup_once = False
        self._blank_after_reply = False
        self.uploading = False
        self.deadline = None
        self.vad_ended = self.recognising = self.awaiting_text = self.hub_pending = False
        self.aborted_at = self.abort_pending = now
        log.info('abort while %s (%s)', phase, reason or 'button')
        await self.hub.send(msg)
        if self.bot_msg:
            self.bot_msg['interrupted'] = True
            self.publish_message(self.bot_msg)
            self.bot_msg = None
        elif self.question:
            # interrupted before any answer: the hub leaves the question out of the context
            self.question['interrupted'] = True
            self.publish_message(self.question)
        self.question = None
        self._active_route = 'default'
        self._muse_live_stt = ''
        self._muse_live_stt_at = 0.0
        self.set_state('idle')

    async def end(self, reason='button'):
        """End the conversation: stop everything and close the channel, which clears the hub's context."""
        log.info('end session (%s)', reason)
        self._silent_verifying = False
        if callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active():
            await self.muse_voice.stop(reason=reason or 'button')
            return
        self._reply_gen += 1
        self._user_gen = getattr(self, '_user_gen', 0) + 1
        if hasattr(self, '_cancel_wake_test'):
            self._cancel_wake_test('ended')
        else:
            self._wake_test_until = 0.0
            self._wake_test_seq = getattr(self, '_wake_test_seq', 0) + 1
        self.backlog = None
        self.ptt_held = False
        if self.in_turn():
            await self.abort()
        self.uploading = self.listen_after_reply = False
        self._suppress_followup_once = False
        self._blank_after_reply = False
        self.vad_ended = self.recognising = self.awaiting_text = self.hub_pending = False
        self.deadline = None
        self._idle_since = time.monotonic()   # somebody ends it now, however long it was quiet: the chime is theirs
        await self.hub.close()
        self._active_route = 'default'
        self._muse_live_stt = ''
        self._muse_live_stt_at = 0.0
        self.set_state('idle')

    async def say(self, text):
        """Ask in text instead of voice (the hub answers it like recognised speech)."""
        if not isinstance(text, str):
            text = '' if text is None else str(text)
        text = text.strip()
        if not text:
            return
        if (hasattr(self, '_intercom_active') and self._intercom_active()) or (hasattr(self, '_muse_call_active') and self._muse_call_active()):
            log.info('say suppressed: call active')
            return
        self._active_route = 'default'
        self._user_gen = getattr(self, '_user_gen', 0) + 1
        if hasattr(self, '_cancel_wake_test'):
            self._cancel_wake_test('text_turn')
        else:
            self._wake_test_until = 0.0
            self._wake_test_seq = getattr(self, '_wake_test_seq', 0) + 1
        self.backlog = None
        if getattr(self, 'preview', None):
            await self._stop_preview()
            await self._stop_broadcast()
        if self.in_turn():
            await self.abort()
        else:
            self._reply_gen += 1
            self.uploading = self.listen_after_reply = False
            self._suppress_followup_once = False
            self._blank_after_reply = False
            self.vad_ended = self.recognising = self.awaiting_text = self.hub_pending = False
        self.deadline = None
        gen = self._reply_gen
        reused = bool(self.hub.connected)
        if not await self.ensure_connected():
            return
        try:
            # a question sent right after connecting reaches the model before our tool list does,
            # and then "关掉睡眠模式" can't call anything; speech takes longer than this anyway
            await asyncio.wait_for(self.tools_listed.wait(), 2)
        except asyncio.TimeoutError:
            pass
        if gen != self._reply_gen:
            return
        if getattr(self, 'ring', None) or (hasattr(self, '_intercom_active') and self._intercom_active()) or (hasattr(self, '_muse_call_active') and self._muse_call_active()):
            if self.state == 'connecting' and not (hasattr(self, '_muse_call_active') and self._muse_call_active()):
                self.set_state('idle')
            return   # ended, superseded, or dropped while we waited: stay out of the newer turn's way
        sent = await self.hub.send({'type': 'listen', 'state': 'detect', 'text': text, 'route': 'default'}) if self.hub.connected else False
        if (
            (sent is False or not getattr(self.hub, 'connected', True))
            and reused
            and gen == self._reply_gen
            and not getattr(self, 'ring', None)
            and not (hasattr(self, '_intercom_active') and self._intercom_active())
            and not (hasattr(self, '_muse_call_active') and self._muse_call_active())
            and callable(getattr(self.hub, 'close', None))
        ):
            self._silent_close = True
            await self.hub.close()
            if await self.ensure_connected() and gen == self._reply_gen:
                try:
                    await asyncio.wait_for(self.tools_listed.wait(), 2)
                except asyncio.TimeoutError:
                    pass
                if (
                    gen == self._reply_gen
                    and self.hub.connected
                    and not getattr(self, 'ring', None)
                    and not (hasattr(self, '_intercom_active') and self._intercom_active())
                    and not (hasattr(self, '_muse_call_active') and self._muse_call_active())
                ):
                    sent = await self.hub.send({'type': 'listen', 'state': 'detect', 'text': text, 'route': 'default'})
        if sent is False or not getattr(self.hub, 'connected', True):
            if gen == self._reply_gen and self.state == 'connecting':
                self.set_state('idle')
            return
        if gen != self._reply_gen:
            return
        self.set_state('thinking')

    def _ptt_is_cancelled(self, seq_i, pid):
        if pid is not None:
            return pid in getattr(self, '_ptt_cancelled_ids', ())
        return seq_i is not None and seq_i <= getattr(self, '_ptt_cancelled_seq', 0)

    async def ptt_start(self, seq=None, route='default', press_id=None):
        active = getattr(getattr(self, 'remote_mic', None), 'session', None)
        if active and press_id != active.pid:
            return
        seq_i = seq if type(seq) is int and seq > 0 else None
        pid = press_id.strip()[:64] if isinstance(press_id, str) and press_id.strip() else None
        if self._ptt_is_cancelled(seq_i, pid):
            return
        want_route = 'muse' if route == 'muse' else 'default'
        if want_route == 'muse' and not self._muse_plugin_enabled():
            log.info('ptt_start(route=muse) suppressed: muse plugin disabled')
            self.events.publish('toast', {'kind': 'info', 'text': 'Muse 插件未开启，请先在设置中打开'})
            return
        if self._intercom_active() or self._muse_call_active():
            log.info('ptt_start suppressed: call active')
            return
        if self.mic_off_toast():
            return
        if getattr(self, 'ring', None):
            await self.stop_alarm()
        if getattr(self, 'preview', None):
            await self._stop_preview()
            await self._stop_broadcast()
        self._user_gen = getattr(self, '_user_gen', 0) + 1
        if hasattr(self, '_cancel_wake_test'):
            self._cancel_wake_test('ptt')
        else:
            self._wake_test_until = 0.0
            self._wake_test_seq = getattr(self, '_wake_test_seq', 0) + 1
        self.backlog = None
        _interrupt_internal_clip(self)
        self.ptt_held = True
        self._ptt_active_press_id = pid
        if self.in_turn():
            await self.abort()
        else:
            self._reply_gen += 1
            self.uploading = self.listen_after_reply = False
            self._suppress_followup_once = False
            self._blank_after_reply = False
            self.vad_ended = self.recognising = self.awaiting_text = self.hub_pending = False
        self._active_route = want_route
        self.deadline = None
        gen = self._reply_gen
        reused = bool(self.hub.connected)
        if not await self.ensure_connected():
            if gen == getattr(self, '_reply_gen', gen):
                self._active_route = 'default'
            if getattr(self, '_ptt_active_press_id', None) == pid or (pid is None and gen == getattr(self, '_reply_gen', gen)):
                self.ptt_held = False
                self._ptt_active_press_id = None
            return
        if gen != self._reply_gen:
            if getattr(self, '_ptt_active_press_id', None) == pid:
                self.ptt_held = False
                self._ptt_active_press_id = None
            return
        if (
            getattr(self, 'ring', None)
            or (hasattr(self, '_intercom_active') and self._intercom_active())
            or (hasattr(self, '_muse_call_active') and self._muse_call_active())
            or not self.keys.mic_on
        ):
            if getattr(self, '_ptt_active_press_id', None) == pid or pid is None:
                self.ptt_held = False
                self._ptt_active_press_id = None
            if not (hasattr(self, '_muse_call_active') and self._muse_call_active()):
                self._active_route = 'default'
                if self.state == 'connecting':
                    self.set_state('idle')
            return
        if not self.ptt_held or self._ptt_is_cancelled(seq_i, pid):
            if getattr(self, '_ptt_active_press_id', None) == pid or pid is None:
                self.ptt_held = False
                self._ptt_active_press_id = None
            # For explicit press_id / Muse PTT, a cancelled press during connect must NOT ghost-wake VAD mic
            if want_route == 'muse' or pid is not None:
                self._active_route = 'default'
                if self.state == 'connecting':
                    self.set_state('idle')
                return
            await self.wake('button', route=want_route)
            return
        started = await self.start_listening('manual') if self.hub.connected else False
        if (
            not started
            and reused
            and gen == self._reply_gen
            and self.ptt_held
            and not self._ptt_is_cancelled(seq_i, pid)
            and not getattr(self, 'ring', None)
            and not (hasattr(self, '_intercom_active') and self._intercom_active())
            and not (hasattr(self, '_muse_call_active') and self._muse_call_active())
            and self.keys.mic_on
            and callable(getattr(self.hub, 'close', None))
        ):
            self._silent_close = True
            await self.hub.close()
            if (
                await self.ensure_connected()
                and gen == self._reply_gen
                and self.ptt_held
                and not self._ptt_is_cancelled(seq_i, pid)
                and not getattr(self, 'ring', None)
                and not (hasattr(self, '_intercom_active') and self._intercom_active())
                and not (hasattr(self, '_muse_call_active') and self._muse_call_active())
                and self.keys.mic_on
            ):
                started = await self.start_listening('manual')
        if not started:
            if gen == getattr(self, '_reply_gen', gen):
                self._active_route = 'default'
                if self.state == 'connecting':
                    self.set_state('idle')
            if getattr(self, '_ptt_active_press_id', None) == pid or (pid is None and gen == getattr(self, '_reply_gen', gen)):
                self.ptt_held = False
                self._ptt_active_press_id = None
            return
        if gen != self._reply_gen:
            return
        self.heard = False
        self.deadline = None
        if not self.ptt_held or self._ptt_is_cancelled(seq_i, pid):
            await self.ptt_stop(seq_i, press_id=pid)

    async def ptt_stop(self, seq=None, press_id=None):
        active = getattr(getattr(self, 'remote_mic', None), 'session', None)
        if active and press_id != active.pid:
            return
        pid = press_id.strip()[:64] if isinstance(press_id, str) and press_id.strip() else None
        if pid is not None:
            cids = getattr(self, '_ptt_cancelled_ids', None)
            if cids is None:
                cids = collections.deque(maxlen=64)
                self._ptt_cancelled_ids = cids
            if pid not in cids:
                cids.append(pid)
            active_pid = getattr(self, '_ptt_active_press_id', None)
            if active_pid is not None and active_pid != pid:
                return
        elif type(seq) is int and seq > 0:
            self._ptt_cancelled_seq = max(getattr(self, '_ptt_cancelled_seq', 0), seq)
        self._ptt_active_press_id = None
        self.ptt_held = False
        if self.uploading and self.listen_mode == 'manual':
            sent = await self.hub.send({'type': 'listen', 'state': 'stop'})
            self.uploading = False
            if sent is False or not getattr(self.hub, 'connected', True):
                if self.state == 'listening':
                    self.set_state('idle')
                return
            self.awaiting_text = True   # the hub's "nothing recognised" ends it at once
            self.set_state('thinking')
            self.deadline = time.monotonic() + 8   # back to idle if nothing comes back

    # ---- from the hub ----

    def _stale(self, msg):
        """Sent by the hub before it handled our abort (it confirms with "tts stop"): the old turn's
        question or the start of its reply, arriving late. 3 s in case the confirmation got lost."""
        if self.abort_pending is None:
            return False
        if time.monotonic() - self.abort_pending > 3:
            self.abort_pending = None
            return False
        kind, state = msg.get('type'), msg.get('state')
        if kind == 'tts' and state == 'stop' and msg.get('interrupted'):
            log.info('the hub confirmed the abort after %.0f ms', (time.monotonic() - self.abort_pending) * 1000)
            self.abort_pending = None
            return True   # our own abort: what comes next was already decided
        if kind == 'stt' or (kind == 'tts' and state in ('start', 'sentence_start')):
            log.info('dropped from the interrupted turn: %s %s', kind, state or msg.get('text'))
            return True
        return False

    async def _on_json(self, msg):
        kind = msg.get('type')
        if self._stale(msg):
            return
        if (getattr(self, 'ring', None) or (callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active())) and kind in ('stt', 'vad', 'tts'):
            return
        if kind == 'stt':
            text = (msg.get('text') or '').strip()
            if text.startswith('% '):
                # not speech: the hub's note that the model calls a tool (for the screens of ESP32 boards)
                raw_tool = text[2:].strip()
                log.info('the model calls %s', raw_tool)
                self.events.publish('tool', {
                    'name': (raw_tool.split()[0] if raw_tool else ''),
                    'raw': raw_tool[:240],
                    'source': 'hub',
                    'time': time.time(),
                })
            elif text:
                if self.speech_end > self.listen_since:
                    log.info('recognised %.1f s after the user stopped talking: %s',
                             time.monotonic() - self.speech_end, text)
                else:
                    # said before this listening began (right after the wake word, in its backlog):
                    # the last time we heard talking belongs to an earlier turn
                    log.info('recognised: %s', text)
                # a long sentence the client's deadline closed the mic on is still a spoken question:
                # listen again after its reply too (not after push-to-talk, which never does)
                late = self.awaiting_text and self.listen_mode == 'realtime'
                self.heard = True
                self.awaiting_text = False
                self.recognising = self.vad_ended = False
                self.hub_pending = False
                self.deadline = None
                self.recognised += 1
                timing = getattr(self, '_remote_reply', None)
                if timing is not None:
                    if (timing.recognised is None and timing.route == msg.get('route', 'default')
                            and time.monotonic() - timing.released < 30):
                        timing.recognised = time.monotonic()
                    else:
                        self._remote_reply = None
                self.reply_samples = 0    # an abort before this turn's audio has heard nothing of it
                if late:
                    self.listen_after_reply = True
                if self.uploading:
                    # nothing said during the reply counts; the wake word is listened for instead
                    self.uploading = False
                    self.listen_after_reply = True
                # on the page right away: asking the hub for its models first took 0.7-2 s
                stt_route = str(msg.get('route') or '').strip().lower()
                if stt_route == 'muse':
                    self._cur_turn_route = 'muse'
                    self._cur_turn_had_stt = True
                    self._cur_turn_had_reply = False
                    self.question = None
                    clean_muse_stt = re.sub(
                        r'^\s*(?:你好[，,\s]*(?:缪斯|谬斯|缪丝|妙斯|妙思|缪思|谋斯|谋思|muse(?![A-Za-z0-9_]))|muse(?![A-Za-z0-9_]))[，,。！!？?\s:：]*',
                        '',
                        text,
                        flags=re.IGNORECASE,
                    ).strip()
                    if clean_muse_stt and not re.fullmatch(r'在[。！？!?.，,\s]*', clean_muse_stt):
                        self._muse_live_stt = clean_muse_stt[:400]
                        self._muse_live_stt_at = time.monotonic()
                    self.set_state('thinking')
                else:
                    self._cur_turn_route = 'default'
                    self._cur_turn_had_stt = False
                    self._cur_turn_had_reply = False
                    m = self.question = self.add_message('user', text)
                    self.set_state('thinking')
                    stt_model = msg.get('model')
                    if not (isinstance(stt_model, str) and stt_model and stt_model == self.entry):
                        asyncio.create_task(self._refresh_after_question(m))
        elif kind == 'vad':
            # VAD events, a feature asked for in our hello. end: the hub decided the user finished and
            # is recognising; empty: it recognised nothing (a cough, too short, only echo)
            state = msg.get('state')
            if state == 'end':
                self.hub_pending = True
                if self.uploading and not self.recognising:
                    self.recognising = self.vad_ended = True
                    self.set_state(self.state)
            elif (state == 'empty' and msg.get('reason') == 'asr_failed'
                    and (self.uploading or self.awaiting_text or self.recognising)):
                # [Claude r106] 不是没听清：识别服务（连同备用线路）没连上。再说一遍也一样，照实说，不接着听
                log.warning('speech recognition is unreachable')
                await self.stop_uploading()
                self.play('error')
                self.events.publish('toast', {'kind': 'error', 'text': '网络还没连上，稍后再试' if not has_default_route()
                                              else '语音识别暂时连不上，稍后再试'})
            elif state == 'empty':
                self.hub_pending = self.vad_ended = False
                log.info('the hub recognised nothing')
                if self.awaiting_text:
                    # the mic is closed and this was all we were waiting for ("didn't catch that"
                    # after a wake; a follow-up window ends quietly, as when nobody talks in it)
                    self.awaiting_text = False
                    await self.stop_uploading(missed=not self.heard)
                elif self.recognising:
                    # the mic is still open: back to listening
                    self.recognising = False
                    if (self.state == 'listening' and not self.uploading
                            and not getattr(self, '_verifying_wake', 0)
                            and self.keys.mic_on and self.hub.connected):
                        now_m = time.monotonic()
                        self.uploading = True
                        self.listen_since = now_m
                        self.deadline = now_m + max(3, self.cfg['follow_up_seconds'])
                    self.set_state(self.state)
        elif kind == 'tts':
            state = msg.get('state')
            if state != 'sentence_start':
                log.info('reply %s (%.1f s queued)', state, self.audio.player.buffered())
            if state == 'stop':
                self._remote_reply = None
                player = self.audio.player
                log.info('reply audio: %d packets (%d dropped muted), %.2f s; buffer ran dry %d times (last sample %s); '
                         'speaker callback flags %s', self.reply_packets, self.muted_packets, self.reply_samples / OUT_RATE,
                         len(player.ran_out), ' '.join(f'{v:.3f}' for v in player.ran_out[-8:]),
                         player.late[-8:])
                levels = self.audio.take_echo_levels()
                if levels:
                    log.info('echo while it played: mic %s dBFS, cancelled %s, for the wake word %s', *levels)
            if state == 'start':
                # The hub says "start" as soon as it has the question; the model is still
                # thinking until the first sentence arrives
                _interrupt_internal_clip(self)
                self._reply_gen += 1
                self.mute_audio = False
                self.decoder = None
                self.bot_msg = None
                self.reply_samples = self.reply_packets = self.muted_packets = 0
                self.audio.player.ran_out.clear()
                self.audio.player.late.clear()
                self.deadline = None
                self.set_state('thinking')
            elif state == 'sentence_start':
                text = (msg.get('text') or '').strip()
                if self.mute_audio and self.abort_pending is None:
                    # the hub confirmed our abort, so this is something new it says on its own: a
                    # report (e.g. the interrupted Grok Bot turn finished) sends no "tts start" to unmute
                    self.mute_audio = False
                if self.uploading and self.listen_mode == 'realtime' and not self.mute_audio:
                    # the hub speaks on its own while we listen (a pending report: no stt, no
                    # "tts start" before it). Like any reply, only the wake word interrupts it,
                    # and the follow-up window opens after it
                    self.uploading = False
                    self.listen_after_reply = True
                    self.recognising = self.vad_ended = self.hub_pending = False
                    self.deadline = None
                if not self.mute_audio:
                    if text:
                        self._cur_turn_had_reply = True
                    if getattr(self, '_active_route', 'default') == 'muse' and text.startswith(
                        ('收到，Muse 云电脑正在后台', 'Muse 云电脑', 'Muse 还没有', 'Muse 尚未', 'Muse 服务', 'Muse 云端', 'Muse 插件', '连接 Muse', 'Muse 正在', '没有听清')
                    ):
                        self._suppress_followup_once = True
                    if self.state != 'speaking':
                        self._reply_gen += 1
                    self.set_state('speaking')
                if getattr(self, '_cur_turn_route', 'default') == 'muse' or msg.get('route') == 'muse':
                    self._muse_live_stt = ''
                    self._muse_live_stt_at = 0.0
                if text and not self.mute_audio and getattr(self, '_cur_turn_route', 'default') != 'muse' and msg.get('route') != 'muse':
                    if self.bot_msg is None:
                        self.bot_msg = self.add_message('bot', text)
                        self.question = None
                    else:
                        # the hub sends sentences with their trailing punctuation stripped
                        prev = self.bot_msg['text']
                        self.bot_msg['text'] = prev + ('' if prev[-1:] in PUNCT else '，') + text
                        self.publish_message(self.bot_msg)
            elif state == 'stop':
                was_muse_turn = getattr(self, '_cur_turn_route', 'default') == 'muse'
                had_muse_stt = bool(getattr(self, '_cur_turn_had_stt', False))
                had_turn_reply = bool(getattr(self, '_cur_turn_had_reply', False))
                self._cur_turn_route = 'default'
                self._cur_turn_had_stt = False
                self._cur_turn_had_reply = False
                self._muse_live_stt = ''
                self._muse_live_stt_at = 0.0
                # the hub cut the reply off (a newer question); an older hub without vad_end doesn't say so,
                # whereas xiaozhi-hub always sets 'interrupted': True on aborts and omits it on normal completion
                interrupted = (
                    bool(msg['interrupted'])
                    if 'interrupted' in msg
                    else (not self.hub.features.get('vad_end') and self.audio.player.buffered() > NORMAL_STOP_TAIL)
                )
                if interrupted:
                    self.audio.player.trim(0)
                    if self.bot_msg:
                        self.bot_msg['interrupted'] = True
                        self.publish_message(self.bot_msg)
                elif (was_muse_turn and had_muse_stt and not had_turn_reply and not self.mute_audio
                        and msg.get('reason') not in ('exit', 'quiet')):
                    log.warning('the muse turn ended without a reply')
                    self._suppress_followup_once = True
                    self.events.publish('toast', {'kind': 'error', 'text': '网络还没连上，稍后再试' if not has_default_route()
                                                  else 'Muse 暂时没有回复，请稍后再试'})
                elif (self.question is not None and self.bot_msg is None and not self.mute_audio
                        and msg.get('reason') not in ('exit', 'quiet')):   # [Claude r106] meant to be silent
                    # over without a word: the model and the hub's spoken apology both failed to reach
                    # their servers (no network yet after a boot, an outage); say so on the page
                    log.warning('the turn ended without a reply')
                    self.events.publish('toast', {'kind': 'error', 'text': '网络还没连上，稍后再试' if not has_default_route()
                                                  else '没收到回答，可能是网络或模型服务连不上，稍后再试'})
                elif msg.get('voice') in ('failed', 'partial') and not self.mute_audio:
                    self._answer_not_read_out(msg['voice'] == 'partial', was_muse_turn)
                self.bot_msg = self.question = None
                if msg.get('reason') == 'exit':
                    # 「退出」: the hub closes the connection next (_on_closed plays the goodbye); not listening again
                    self.listen_after_reply = self._suppress_followup_once = False
                    self.set_state('idle')
                elif self.listen_after_reply or getattr(self, '_suppress_followup_once', False):
                    asyncio.create_task(self._listen_after_reply(self._reply_gen))
                elif self.uploading:
                    self.heard = True
                    self.deadline = time.monotonic() + max(3, self.cfg['follow_up_seconds'])
                    self.set_state('listening')
                else:
                    self.set_state('idle')
        elif kind == 'mcp':
            raw_payload = msg.get('payload')
            payload = raw_payload if isinstance(raw_payload, dict) else {}
            if not payload:
                return
            reply = await mcp.handle(payload, client=self)
            if reply:
                await self.hub.send({'type': 'mcp', 'payload': reply})
                if payload.get('method') == 'tools/call':
                    raw_params = payload.get('params')
                    params = raw_params if isinstance(raw_params, dict) else {}
                    t_name = str(params.get('name') or '')
                    raw_args = params.get('arguments')
                    if isinstance(raw_args, str):
                        try:
                            raw_args = json.loads(raw_args)
                        except Exception:
                            raw_args = {}
                    res_obj = (reply.get('result') or {}) if isinstance(reply, dict) else {}
                    err_obj = reply.get('error') if isinstance(reply, dict) else None
                    c_list = res_obj.get('content') if isinstance(res_obj, dict) else None
                    t_txt = str((c_list[0] or {}).get('text') or '')[:600] if isinstance(c_list, list) and c_list else ''
                    if not t_txt and isinstance(err_obj, dict):
                        t_txt = str(err_obj.get('message') or '')[:600]
                    is_err = bool(err_obj) or (bool(res_obj.get('isError')) if isinstance(res_obj, dict) else False)
                    self.events.publish('tool', {
                        'name': t_name,
                        'args': raw_args if isinstance(raw_args, dict) else {},
                        'result': t_txt,
                        'error': is_err,
                        'source': 'mcp',
                        'time': time.time(),
                    })
            if payload.get('method') == 'tools/list':
                self.tools_listed.set()
        elif kind == 'chat_history' and msg.get('state') == 'cleared':
            # said "清除聊天记录" and confirmed: the hub has forgotten everything
            self.threads = {}
            self.bot_msg = self.question = None
            self.events.publish('thread', {'entry': self.view_entry(), 'messages': [], 'reset': True})
        elif kind == 'server':
            log.info('server message: %s', msg)
            if msg.get('action') == 'reconnect_idle':
                buf_s = self.audio.player.buffered() if getattr(getattr(self, 'audio', None), 'player', None) else 0.0
                if self.state == 'idle' and not self.in_turn() and not getattr(self, 'ptt_held', False) and buf_s <= 0.02:
                    self._reconnect_when_idle = False
                    self._silent_close = True
                    asyncio.create_task(self.hub.close())
                else:
                    self._reconnect_when_idle = True

    async def _refresh_after_question(self, m):
        """The hub may have switched models for this question (called one by name, or changed in its
        admin page): move the question, and anything said after it, to that model's thread."""
        old = m['entry']
        await self.refresh_models()
        thread = self.threads.get(old, [])
        if self.entry == old or m not in thread:
            return
        moved = thread[thread.index(m):]
        del thread[thread.index(m):]
        for x in moved:
            x['entry'] = self.entry
        self.threads.setdefault(self.entry, []).extend(moved)
        self.events.publish('thread', {
            'entry': self.entry,
            'messages': [dict(x) for x in self.threads[self.entry]],
            'evict_from': old,
            'evict_ids': [x['id'] for x in moved if 'id' in x],
        })

    async def _listen_after_reply(self, gen=None):
        """Reopen the mic for a follow-up once the last of the reply has been played (uploading
        earlier would send the hub its tail)."""
        give_up = time.monotonic() + min(30.0, max(3.0, self.audio.player.buffered() + 0.5))
        while self.audio.player.buffered() > 0.02 and time.monotonic() < give_up:
            if gen is not None and gen != self._reply_gen:
                return
            await asyncio.sleep(0.02)
        u_gen_at_entry = getattr(self, '_user_gen', 0)
        verify_wait_until = time.monotonic() + 5.0
        while getattr(self, '_verifying_wake', 0) > 0 and time.monotonic() < verify_wait_until:
            if gen is not None and gen != self._reply_gen:
                return
            await asyncio.sleep(0.05)
        if getattr(self, '_user_gen', 0) != u_gen_at_entry:
            return
        if getattr(self, '_blank_after_reply', False) and (gen is None or gen == self._reply_gen):
            self._blank_after_reply = False
            self._suppress_followup_once = False
            self.listen_after_reply = False
            if getattr(self, 'hub', None) is not None and self.hub.connected:
                self._silent_close = True
                await self.end('blank_after_reply')
            else:
                self.set_state('idle')
            if hasattr(self.screen, 'blank_now'):
                self.screen.blank_now()
            return
        if getattr(self, '_suppress_followup_once', False) and (gen is None or gen == self._reply_gen):
            self._suppress_followup_once = False
            self.listen_after_reply = False
            self.set_state('idle')
            return
        if (
            not self.listen_after_reply
            or not self.hub.connected
            or getattr(self, 'ring', None)
            or (gen is not None and gen != self._reply_gen)
        ):
            return   # woken, aborted or ended meanwhile: that already decided what comes next
        self.listen_after_reply = False
        if not self.keys.mic_on or self.cfg['follow_up_seconds'] <= 0:
            # switched off during the reply: nothing would be heard, don't show "listening"
            # (or the user doesn't want it to listen on: 设置 → 小麦 → 回答完继续听 = 不听)
            self.set_state('idle')
            return
        recognised = self.recognised
        if not await self.start_listening('realtime'):
            return
        if (gen is not None and gen != self._reply_gen) or getattr(self, 'ring', None) or not self.keys.mic_on:
            return
        if self.recognised != recognised:
            # the hub cut this reply off for a newer question that arrived while we reopened
            self.uploading, self.listen_after_reply = False, True
            self.set_state('thinking')
            return
        self.heard = True
        self.deadline = time.monotonic() + self.cfg['follow_up_seconds']

    def _on_audio(self, packet):
        if self.mute_audio or getattr(self, 'ring', None) or (callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active()):
            self.muted_packets += 1
            return
        if self.decoder is None:
            # Opus decodes to any rate whatever it was encoded at: straight to the output rate
            self.decoder = Decoder(OUT_RATE, 1)
        try:
            mono = self.decoder.decode(packet)
            self.reply_samples += len(mono)
            self.reply_packets += 1
            stereo = np.empty((len(mono), 2), dtype=mono.dtype)
            stereo[:, 0] = mono
            stereo[:, 1] = mono
            _interrupt_internal_clip(self)
            timing = getattr(self, '_remote_reply', None)
            marker = timing.marker(mono, OUT_RATE) if timing else None
            if marker is not None:
                self._remote_reply = None
                self.audio.player.push(stereo, marker=marker)
            else:
                self.audio.player.push(stereo)
        except Exception:
            log.exception('cannot decode reply audio')

    async def _on_closed(self):
        # the conversation is over (the hub's idle timeout, an exit word, the end button)
        verifying = getattr(self, '_verifying_wake', 0) > 0 and self.state == 'connecting' and not self.uploading
        muse_call = bool(callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active())
        if not verifying:
            self._reply_gen += 1
        silent, self._silent_close = self._silent_close, False
        self._reconnect_when_idle = False
        # [Claude r106] 聊完三分钟后服务端关掉空闲的连接，以前这时也响一声结束音，人早走开了，夜里也响。
        # 只有对话还在进行、或者刚停下就断开的（说了再见、按了结束），才响
        idle_for = time.monotonic() - getattr(self, '_idle_since', math.inf) if self.state == 'idle' else 0
        if not silent and not verifying and not muse_call and idle_for < BYE_WITHIN:
            self.play('bye')
        self.uploading = False
        self.vad_ended = False
        self.abort_pending = self.question = None
        self.listen_after_reply = False
        if not verifying:
            self.deadline = None
        self.awaiting_text = False
        self.mute_audio = False
        self.bot_msg = None
        self.entry = None
        self._muse_live_stt = ''
        self._muse_live_stt_at = 0.0
        want_blank = bool(getattr(self, '_blank_after_reply', False)) and not verifying and not muse_call
        if not verifying and not muse_call:
            self._active_route = 'default'
            self._suppress_followup_once = False
            self._blank_after_reply = False
            self.set_state('idle')
            if want_blank and hasattr(self.screen, 'blank_now'):
                self.screen.blank_now()
        self.events.publish('thread', {'entry': self.view_entry(), 'messages': [dict(x) for x in self.threads.get(self.view_entry(), [])]})
        # the hub's copy has interrupted replies cut to what was heard: show that one
        asyncio.create_task(self.load_history())

    # ---- conversation threads (one per model, like the hub keeps them) ----

    def add_message(self, role, text):
        entry = self.view_entry()
        if entry != self.entry:
            self.entry = entry
            self.events.publish('thread', {'entry': entry, 'messages': [dict(x) for x in self.threads.get(entry, [])]})
        self._seq += 1
        m = {'id': self._seq, 'role': role, 'text': text, 'time': time.time(), 'entry': entry}
        self.threads.setdefault(entry, []).append(m)
        del self.threads[entry][:-200]
        if len(self.threads) > 24:
            for k in list(self.threads):
                if k != entry:
                    self.threads.pop(k, None)
                    if len(self.threads) <= 24:
                        break
        self.publish_message(m)
        return m

    def publish_message(self, m):
        self.events.publish('message', dict(m))

    def _answer_not_read_out(self, partly, muse):
        """[Claude r141] The hub had the answer but no voice for it (or lost the voice on the way): the words are on
        the screen. Say why it is quiet, and mark the message so the card stays until it can be read."""
        log.warning('the answer was %s read out: no speech service answered', 'only partly' if partly else 'not')
        if self.bot_msg is not None:
            self.bot_msg['unspoken'] = True
            self.publish_message(self.bot_msg)
        if not has_default_route():
            text = '网络断了，先看文字'
        elif partly:
            text = '声音断了，后面的先看文字'
        else:
            text = '声音合成连不上，' + ('回答在 Muse 页面里' if muse else '先看文字。在后台「说话的声音」里检查')
        self.events.publish('toast', {'kind': 'error', 'text': text})

    async def load_history(self):
        """Show the recent part of the conversations the hub saved. Not while connected: this
        connection's messages are being added then (it reloads once the connection closes)."""
        if self.hub.connected:
            return
        try:
            data = await self._hub_http('/kiosk/chat/history?' + urllib.parse.urlencode(
                {'device': self.cfg['device_id'], 'limit': HISTORY_LIMIT}))
        except Exception:
            return   # the hub is down or too old to keep conversations
        if not isinstance(data, dict) or not data.get('ok') or self.hub.connected:
            return
        models_raw = data.get('models')
        if not isinstance(models_raw, dict):
            return
        threads_clean = {}
        for entry, items in models_raw.items():
            if not isinstance(items, list):
                continue
            threads_clean[entry] = [
                {'id': f"h{m['id']}", 'role': m['role'], 'text': m['text'], 'time': m.get('time', 0),
                 'entry': entry, **({'interrupted': True} if m.get('interrupted') else {})}
                for m in items
                if isinstance(m, dict) and 'id' in m and isinstance(m.get('role'), str) and isinstance(m.get('text'), str)
            ]
        self.threads = threads_clean
        self.history_loaded = True
        self.events.publish('thread', {'entry': self.view_entry(), 'messages': self.threads.get(self.view_entry(), []),
                                       'reset': True})

    async def power_off(self):
        """The settings' 关机: end any conversation and halt, so the power can be unplugged without
        leaving /boot (ext2, mounted read-write) to be repaired on the next boot."""
        if self.powering_off:
            return {'ok': True}   # a second tap while the first one is still on its way
        self.powering_off = True
        self.events.publish('power', {'state': 'off'})   # cover the page before ending a conversation (up to 3 s)
        if self.ring:
            await self.stop_alarm()
        if self.hub.connected:
            await self.end('power_off')
        asyncio.create_task(self._halt())
        return {'ok': True}

    async def reboot(self):
        """The settings' 重启设备: as 关机, then the system comes back by itself."""
        if self.powering_off:
            return {'ok': True}
        self.powering_off = True
        self.events.publish('power', {'state': 'reboot'})
        if self.ring:
            await self.stop_alarm()
        if self.hub.connected:
            await self.end('reboot')
        asyncio.create_task(self._halt(REBOOT))
        return {'ok': True}

    async def _halt(self, command=HALT):
        await asyncio.sleep(HALT_AFTER)
        log.info('%s the system (asked in the settings)', 'rebooting' if command is REBOOT else 'halting')
        try:
            p = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.DEVNULL,
                                                     stderr=asyncio.subprocess.PIPE)
            _, err = await p.communicate()
            failed = p.returncode != 0 and (err.decode(errors='replace').strip() or f'exit {p.returncode}')
        except OSError as e:
            failed = str(e)
        if failed:
            log.error('cannot halt or reboot: %s', failed)
            self.powering_off = False
            self.events.publish('power', {'state': 'failed'})
            self.events.publish('toast', {'kind': 'error', 'text': '没能重启，请稍后再试' if command is REBOOT else '没能关机，请稍后再试'})

    # ---- wake word and listening settings (the settings page; assistant.py) ----

    def start_wake_test(self, seconds: float = 18.0, *, test_id: str | None = None) -> float:
        if test_id is not None and test_id in self._wake_test_canceled:
            return 0.0
        dur = max(3.0, min(60.0, float(seconds or 18.0)))
        self._wake_test_seq = getattr(self, '_wake_test_seq', 0) + 1
        self._wake_test_session = (self._wake_test_seq, test_id)
        self._wake_test_until = time.monotonic() + dur
        scr = getattr(self, 'screen', None)
        if scr is not None:
            scr.poke('admin')
        return dur

    def _cancel_wake_test(self, reason: str = '') -> None:
        self._wake_test_until = 0.0
        self._wake_test_seq = getattr(self, '_wake_test_seq', 0) + 1
        session = getattr(self, '_wake_test_session', None)
        self._wake_test_session = None
        tid = session[1] if isinstance(session, tuple) and len(session) >= 2 else None
        ev = getattr(self, 'events', None)
        if tid and ev is not None:
            ev.publish('wake_test', {
                'ok': False,
                'cancelled': True,
                'reason': reason or 'cancelled',
                'test_id': tid,
                'at': int(time.time()),
            })

    def stop_wake_test(self, *, test_id: str | None = None) -> bool:
        seq = getattr(self, '_wake_test_seq', 0)
        if test_id is not None:
            # Navigation can send the stop request before the start request reaches us.
            if test_id not in self._wake_test_canceled:
                self._wake_test_canceled.append(test_id)
            if (self._wake_test_session != (seq, test_id)
                    or getattr(self, '_verifying_wake', 0) > 0
                    or 0 < self._wake_test_until <= time.monotonic()):
                return False
        self._wake_test_session = None
        self._wake_test_seq = seq + 1
        self._wake_test_until = 0.0
        return True

    async def set_assistant(self, changes):
        """Change them now, without a restart; raises ValueError. The keyword spotter reads its
        keywords and scores only when built: build the new one in a worker thread (1-2 s of CPU), then
        swap it in; the microphone thread uses whichever is there."""
        async with self.assistant_lock:
            disk_words = []
            try:
                if config.PATH.exists() and not config.PATH.is_symlink():
                    disk_cfg = json.loads(config.PATH.read_text(encoding='utf-8'))
                    if isinstance(disk_cfg, dict):
                        for k_w in ('wake_words', 'custom_wake_words'):
                            if isinstance(disk_cfg.get(k_w), list):
                                disk_words.extend(w for w in disk_cfg[k_w] if isinstance(w, str))
            except (OSError, ValueError):
                pass
            patch = assistant.normalize(self.cfg, changes, extra_known=disk_words)
            if not patch:
                return assistant.view(self.cfg)
            cfg = {**self.cfg, **patch}
            muse_ok = self._muse_plugin_enabled()
            eff_words = assistant.effective_wake_words(cfg, muse_allowed=muse_ok)
            kws_dir = _resolve_kws_dir()
            en_phones = model_supports_en_phones(kws_dir)
            keep_rec = self._need_keep_recent(cfg, eff_words, kws_dir)
            kws_lines = assistant.kws_keyword_lines(cfg, muse_allowed=muse_ok, en_phones=en_phones)
            kws_paths = assistant.kws_effective_paths(cfg, muse_allowed=muse_ok, en_phones=en_phones)
            new_spec = assistant.kws_spec_key(cfg, muse_allowed=muse_ok, en_phones=en_phones)
            cur_spec = getattr(self, '_kws_spec', None)
            need_kws = (
                new_spec[:4] != cur_spec[:4]
                if isinstance(cur_spec, tuple) and len(cur_spec) >= 4
                else any(k in patch for k in assistant.REBUILD)
            )
            need_verifier = (
                (new_spec[5], new_spec[6], new_spec[7]) != (cur_spec[5], cur_spec[6], cur_spec[7])
                if isinstance(cur_spec, tuple) and len(cur_spec) >= 8
                else any(k in patch for k in ('wake_verify', 'wake_words', 'muse_wake_enabled', 'muse_wake_word'))
            )
            kws = None
            if need_kws:
                kws = await asyncio.get_running_loop().run_in_executor(
                    None, _build_kws, cfg, kws_dir, kws_lines, kws_paths, keep_rec)
            verifier = None
            old_v = None
            if need_verifier:
                old_v = self.verifier
                verifier = wake_verify.make(cfg['wake_verify'], eff_words, cfg['hub_http'])
            await asyncio.to_thread(lambda: config.save(**patch))
            self.cfg.update(patch)
            self._muse_plugin_on = muse_ok
            if need_verifier:
                self.verifier = verifier
            if kws is not None:
                self.kws = kws
                self._kws_en_phones = en_phones
                log.info(
                    'kws model=%s en_phones=%s en_veto=%s lines=%d',
                    Path(kws_dir).name, en_phones, bool(getattr(self.kws, '_en_veto_dir', '')), len(kws_lines),
                )
            elif 'wake_local_verify' in patch and getattr(self, 'kws', None) is not None and hasattr(self.kws, 'set_local_verify'):
                self.kws.set_local_verify(assistant.local_verify_labels(cfg))
            self._kws_spec = new_spec
            self._maybe_start_asr(cfg, eff_words)
            if kws is not None or need_verifier or 'wake_verify' in patch or 'wake_local_verify' in patch or 'kws_gain_db' in patch:
                # The microphone thread applies mutable spotter options together with its next reset.
                self._wake_cfg_seq = getattr(self, '_wake_cfg_seq', 0) + 1
            old_chk = getattr(old_v, 'checker', None)
            if callable(getattr(old_chk, 'close', None)) and getattr(self, '_verifying_wake', 0) == 0:
                old_chk.close()
            if 'wake_sound' in patch and cfg['wake_sound'] != 'off' and self.state == 'idle' and not self.ring:
                self.play('wake_plain' if cfg['wake_sound'] == 'chime' else 'wake')   # let it be heard
            view_res = assistant.view(self.cfg)
            if hasattr(self, 'events') and self.events is not None:
                self.events.publish('assistant', view_res)
            log.info('assistant settings: %s', patch)
            return view_res

    async def clear_history(self, memory_only=False):
        """Clear every model's conversation on the hub (and the page). memory_only: just the summary
        the hub made of the older part, the messages stay."""
        try:
            result = await self._hub_http('/kiosk/chat/clear', {'device': self.cfg['device_id'],
                                                                'memory_only': bool(memory_only)})
        except Exception as e:
            log.warning('cannot clear the chat history: %s', e)
            return {'ok': False, 'error': '连不上小智网关'}
        if result.get('ok') and not memory_only:
            self.threads = {}
            self.bot_msg = self.question = None
            self.events.publish('thread', {'entry': self.view_entry(), 'messages': [], 'reset': True})
        return result

    # ---- screen brightness (the blanker sets the backlight: device.Screen, idle-blanker.py) ----

    def brightness(self):
        if self.display is not None and (time.monotonic() - getattr(self, '_brightness_set_at', 0.0)) >= 2.0:
            try:
                snap = self.display.snapshot()
                if isinstance(snap, dict) and snap.get('level') is not None:
                    return {'level': int(snap['level']), 'dimmed': bool(snap.get('dimmed'))}
            except Exception:
                pass
        return {'level': self.screen.level, 'dimmed': False}

    async def set_brightness(self, level=None, change=None):
        """Page or voice: level (0-100) or change (relative, from the level now)."""
        if level is None:
            if change is None:
                raise ValueError('level or change is needed')
            if isinstance(change, bool):
                raise ValueError('change must be a number')
            f_val = float(change)
            if not math.isfinite(f_val):
                raise ValueError('change must be finite')
            level = self.brightness()['level'] + int(f_val)
        else:
            if isinstance(level, bool):
                raise ValueError('level must be a number')
            f_val = float(level)
            if not math.isfinite(f_val):
                raise ValueError('level must be finite')
            level = int(f_val)
        clamped = max(0, min(100, level))
        self._brightness_set_at = time.monotonic()
        self.screen.brightness(clamped, force=True)
        self.screen.dim(False)
        await asyncio.to_thread(lambda: config.save(brightness=self.screen.level))
        if self.display is not None:
            try:
                await asyncio.to_thread(self.display.save, {'auto': False})
                self.display.clear_preview()
                if callable(getattr(self.display, 'snapshot', None)) and hasattr(self, 'events'):
                    snap = dict(self.display.snapshot())
                    snap.update(level=clamped, auto=False)
                    self.events.publish('display', snap)
            except Exception:
                pass
        log.info('brightness: %s', self.screen.level)
        self.set_state(self.state)
        return self.brightness()

    async def control_display(self, power=None, auto_brightness=None, theme=None, level=None, change=None):
        """Voice / MCP unified display control: screen off/on, ALS auto-brightness, and dark/light/auto theme."""
        out = {'success': True}
        notes = []

        if theme is not None and str(theme).strip():
            raw_t = str(theme).strip().lower()
            theme_map = {
                'dark': 'dark', 'night': 'dark', '深色': 'dark', '深色模式': 'dark', '夜间': 'dark', '夜间模式': 'dark', '暗色': 'dark', '黑夜': 'dark',
                'light': 'light', 'day': 'light', '浅色': 'light', '浅色模式': 'light', '日间': 'light', '日间模式': 'light', '亮色': 'light', '白天': 'light',
                'auto': 'auto', '自动': 'auto', '自动模式': 'auto', '自动主题': 'auto', '跟随系统': 'auto', '跟随日出日落': 'auto',
            }
            norm_t = theme_map.get(raw_t)
            if not norm_t:
                for kw, val in (('深色', 'dark'), ('夜间', 'dark'), ('暗色', 'dark'), ('浅色', 'light'), ('亮色', 'light'), ('日间', 'light'), ('自动', 'auto')):
                    if kw in raw_t:
                        norm_t = val
                        break
            if not norm_t:
                raise ValueError(f'不支持的主题名称: {theme}')
            self.events.publish('theme', {'theme': norm_t})
            out['theme'] = norm_t
            t_lbl = {'dark': '深色主题', 'light': '浅色主题', 'auto': '自动主题（日出浅色 / 日落深色）'}[norm_t]
            notes.append(f'界面已切换为{t_lbl}')

        bri_changed = bool(level is not None or change is not None)
        if bri_changed:
            bri_res = await self.set_brightness(level=level, change=change)
            out.update(bri_res)
            notes.append(f"屏幕亮度已调至 {bri_res.get('level')}%")

        if isinstance(auto_brightness, bool):
            if self.display is not None and not (bri_changed and not auto_brightness):
                if callable(getattr(self.display, 'change', None)):
                    snap_ab = await self.display.change({'auto': auto_brightness})
                    self.events.publish('display', snap_ab)
                else:
                    anchor_lvl = getattr(self.screen, 'level', 100)
                    self.display.save({'auto': True, 'anchor': anchor_lvl} if auto_brightness else {'auto': False})
                    if callable(getattr(self.display, 'clear_preview', None)):
                        self.display.clear_preview()
            if hasattr(self.screen, 'poke') and power != 'off':
                self.screen.poke('order')
            out['auto_brightness'] = auto_brightness
            notes.append('已开启自动感光调节亮度' if auto_brightness else '已切换为手动固定亮度')

        if power is not None and str(power).strip():
            raw_p = str(power).strip().lower()
            p_map = {
                'off': 'off', 'blank': 'off', 'sleep': 'off', 'close': 'off',
                '关屏': 'off', '息屏': 'off', '熄屏': 'off', '黑屏': 'off', '关闭屏幕': 'off', '关掉屏幕': 'off',
                'on': 'on', 'wake': 'on', 'open': 'on',
                '亮屏': 'on', '开屏': 'on', '点亮': 'on', '点亮屏幕': 'on', '打开屏幕': 'on',
            }
            norm_p = p_map.get(raw_p)
            if not norm_p:
                if any(k in raw_p for k in ('关', '息', '熄', '黑', 'off', 'blank')):
                    norm_p = 'off'
                elif any(k in raw_p for k in ('亮', '开', '醒', 'on', 'wake')):
                    norm_p = 'on'
            if not norm_p:
                raise ValueError(f'不支持的屏幕电源指令: {power}')
            out['power'] = norm_p
            if norm_p == 'off':
                hub_conn = bool(getattr(getattr(self, 'hub', None), 'connected', False))
                if hub_conn:
                    self._blank_after_reply = True
                    self.listen_after_reply = True
                else:
                    self._blank_after_reply = False
                    if getattr(self, 'state', 'idle') != 'idle':
                        self.set_state('idle')
                    if hasattr(self.screen, 'blank_now'):
                        self.screen.blank_now()
                    self._invalidate_display_cache()
                notes.append('说完这句后立即关闭屏幕背光进入休眠（随时喊唤醒词或轻触屏幕即可唤醒）')
            else:
                self._blank_after_reply = False
                self.screen.dim(False)
                if hasattr(self.screen, 'poke'):
                    self.screen.poke('order')
                self._invalidate_display_cache()
                if self.screen_phase != 'awake':
                    self.screen_phase = 'awake'
                    self.screen_night = False
                    self._preview_style = None
                    self._screen_preview = False
                    self.events.publish('screen', {'phase': 'awake', 'reason': 'voice'})
                notes.append('已点亮屏幕')

        if not notes:
            out.update(self.brightness())
            notes.append(f"当前屏幕亮度 {out.get('level')}%")
        out['message'] = '；'.join(notes)
        return out

    # ---- screen page navigation (home / sub-pages / settings via SSE to 127.0.0.1:8090) ----

    def _invalidate_display_cache(self):
        disp = getattr(self, 'display', None)
        memo = getattr(disp, '_snap_memo', None)
        if isinstance(memo, list) and len(memo) >= 1:
            memo[0] = 0.0

    @staticmethod
    def resolve_nav_target(page='home', section=None):
        raw = str(page or 'home').strip().lower()
        sec = str(section or '').strip().lower()
        page_aliases = {
            'home': 'home', 'main': 'home', 'index': 'home', 'desktop': 'home', 'dashboard': 'home',
            'back': 'home', 'close': 'home', 'exit': 'home', 'close_ui': 'home',
            '主页': 'home', '主界面': 'home', '我们主页': 'home', '我们的主页': 'home', '主屏幕': 'home',
            '主屏': 'home', '首页': 'home', '桌面': 'home', '返回': 'home', '退出': 'home', '关闭': 'home',
            'music': 'music', 'qqmusic': 'music', '音乐': 'music', 'qq音乐': 'music',
            'radio': 'radio', 'fm': 'radio', '电台': 'radio', '广播': 'radio',
            'server': 'server', 'servers': 'server', 'monitor': 'server', '服务器': 'server', '服务器监控': 'server', '监控': 'server',
            'tutor': 'tutor', 'blackboard': 'tutor', '讲题': 'tutor', 'ai讲题': 'tutor', '黑板': 'tutor',
            'tools': 'tools', 'toolbox': 'tools', '工具': 'tools', '工具箱': 'tools', '学习工具': 'tools', '学习工具箱': 'tools',
            'calculator': 'calculator', 'calc': 'calculator', '计算器': 'calculator', '科学计算器': 'calculator', '科学计算': 'calculator', '算草': 'calculator',
            'dictionary': 'dictionary', 'dict': 'dictionary', '词典': 'dictionary', '英语词典': 'dictionary', '查单词': 'dictionary', '不规则动词': 'dictionary', '生词本': 'dictionary', '我的生词本': 'dictionary', '背单词': 'dictionary', '音标': 'dictionary', '国际音标': 'dictionary', '音标点读': 'dictionary',
            'schedule': 'schedule', 'sched': 'schedule', 'timetable': 'schedule', '课表': 'schedule', '课程表': 'schedule', '明日课表': 'schedule', '明天的课': 'schedule', '大宝课表': 'schedule', '二宝课表': 'schedule',
            'fx': 'fx', 'currency': 'fx', 'exchange': 'fx', '汇率': 'fx', '汇率换算': 'fx', '换汇率': 'fx', '货币换算': 'fx', '外币换算': 'fx', '美元换算': 'fx', '日元换算': 'fx',
            'worldclock': 'worldclock', 'wc': 'worldclock', 'world_clock': 'worldclock', 'world-clock': 'worldclock', 'timezone': 'worldclock',
            '世界时钟': 'worldclock', '世界时间': 'worldclock', '全球时间': 'worldclock', '全球时钟': 'worldclock', '时区': 'worldclock', '时区换算': 'worldclock', '查时差': 'worldclock', '时差': 'worldclock',
            'tide': 'tide', 'tides': 'tide', '潮汐': 'tide', '潮汐预报': 'tide', '潮水': 'tide', '赶海': 'tide', '涨潮': 'tide', '退潮': 'tide', '海钓': 'tide',
            'weather': 'weather', '天气': 'weather', '天气详情': 'weather',
            'alarms': 'alarms', 'alarm': 'alarms', '闹钟': 'alarms',
            'messages': 'messages', 'message': 'messages', 'inbox': 'messages', '留言': 'messages', '留言板': 'messages',
            'checkins': 'checkins', 'checkin': 'checkins', '吃药提醒': 'checkins', '用药提醒': 'checkins', '吃药打卡': 'checkins', '用药打卡': 'checkins', '防漏打卡': 'checkins', '吃药': 'checkins', '滴眼药水': 'checkins', '维生素': 'checkins',
            'countdown': 'countdown', 'countdowns': 'countdown', '倒数日': 'countdown',
            'timer': 'timer', 'focus': 'timer', '计时': 'timer', '计时器': 'timer', '专注': 'timer', '番茄钟': 'timer',
            'sleep': 'sleep', '睡眠': 'sleep', '助眠': 'sleep',
            'muse': 'muse', '缪斯': 'muse', 'muse云电脑': 'muse', '缪斯云电脑': 'muse',
            'photos': 'photos', 'photo': 'photos', 'gallery': 'photos', '相框': 'photos', '电子相框': 'photos', '相册': 'photos', '家庭相册': 'photos',
            'market': 'market', 'markets': 'market', 'stock': 'market', 'stocks': 'market', 'finance': 'market', 'quote': 'market', 'quotes': 'market',
            '行情': 'market', '金融行情': 'market', '行情看板': 'market', '股票': 'market', '股市': 'market', '大盘': 'market', '期货': 'market', '自选股': 'market',
            'settings': 'settings', 'setting': 'settings', 'config': 'settings', '设置': 'settings', '系统设置': 'settings',
        }
        sec_shortcuts = {
            'chat': 'chat', 'history': 'chat', '对话': 'chat', '对话记录': 'chat', '聊天记录': 'chat',
            'wifi': 'net', 'network': 'net', 'net': 'net', '网络': 'net',
        }
        if raw in sec_shortcuts:
            target = 'settings'
            sec = sec or sec_shortcuts[raw]
        else:
            target = page_aliases.get(raw)
            if not target:
                for kw, mapped in (
                    ('设置', 'settings'),
                    ('主页', 'home'), ('主界面', 'home'), ('主屏', 'home'), ('桌面', 'home'), ('首页', 'home'),
                    ('音乐', 'music'), ('电台', 'radio'), ('服务器', 'server'), ('讲题', 'tutor'),
                    ('词典', 'dictionary'), ('单词', 'dictionary'), ('动词', 'dictionary'), ('生词', 'dictionary'), ('音标', 'dictionary'),
                    ('课表', 'schedule'), ('课程表', 'schedule'), ('明天的课', 'schedule'),
                    ('汇率', 'fx'), ('货币', 'fx'), ('外币', 'fx'), ('美元', 'fx'), ('美金', 'fx'), ('日元', 'fx'), ('欧元', 'fx'), ('港币', 'fx'), ('英镑', 'fx'), ('韩元', 'fx'),
                    ('世界时钟', 'worldclock'), ('世界时间', 'worldclock'), ('全球时间', 'worldclock'), ('全球时钟', 'worldclock'), ('时区', 'worldclock'), ('时差', 'worldclock'),
                    ('潮汐', 'tide'), ('潮水', 'tide'), ('赶海', 'tide'), ('涨潮', 'tide'), ('退潮', 'tide'), ('海钓', 'tide'),
                    ('计算器', 'calculator'), ('科学计算', 'calculator'), ('工具', 'tools'),
                    ('打卡', 'checkins'), ('吃药', 'checkins'), ('眼药水', 'checkins'), ('维生素', 'checkins'),
                    ('天气', 'weather'), ('闹钟', 'alarms'), ('留言', 'messages'), ('倒数日', 'countdown'),
                    ('计时', 'timer'), ('专注', 'timer'), ('睡眠', 'sleep'), ('muse', 'muse'), ('缪斯', 'muse'),
                    ('相框', 'photos'), ('相册', 'photos'), ('照片', 'photos'),
                    ('行情', 'market'), ('股票', 'market'), ('股市', 'market'), ('大盘', 'market'), ('期货', 'market'), ('自选股', 'market'),
                ):
                    if kw in raw:
                        target = mapped
                        break
            if not target:
                raise ValueError(f'不支持的页面名称: {page}')
        sec_aliases = {
            '显示': 'display', '亮度': 'display',
            '声音': 'sound', '音量': 'sound', '蓝牙': 'sound', 'airplay': 'sound', '投屏': 'sound',
            '网络': 'net', 'wifi': 'net', '小智': 'voice', '小麦': 'voice', '语音': 'voice',
            '对话': 'chat', '聊天': 'chat',
            'home': 'weather', '天气音乐': 'weather', '天气': 'weather',
            '音乐': 'music', 'qq音乐': 'music',
            '学习': 'study',
            '插件': 'plugins', '插件中心': 'plugins', '功能开关': 'plugins', '功能插件': 'plugins',
            '系统': 'sys',
        }
        sec = sec_aliases.get(sec, sec)
        if target == 'settings' and (sec in ('sleep', '睡眠', '助眠') or (not sec and ('睡眠' in raw or '助眠' in raw))):
            target = 'sleep'
            sec = ''
        return target, sec, raw

    def navigate_screen(self, page='home', section=None, city=None, query=None):
        target, sec, raw = self.resolve_nav_target(page=page, section=section)
        valid_secs = {'display', 'sound', 'net', 'voice', 'chat', 'weather', 'music', 'study', 'plugins', 'sys'}
        if target == 'settings' and not sec:
            for kw, s_id in (
                ('显示', 'display'), ('亮度', 'display'),
                ('声音', 'sound'), ('音量', 'sound'), ('蓝牙', 'sound'), ('投屏', 'sound'), ('airplay', 'sound'),
                ('网络', 'net'), ('wifi', 'net'), ('小智', 'voice'), ('小麦', 'voice'), ('语音', 'voice'),
                ('对话', 'chat'), ('聊天', 'chat'), ('学习', 'study'),
                ('音乐', 'music'), ('天气', 'weather'),
                ('插件中心', 'plugins'), ('功能开关', 'plugins'), ('功能插件', 'plugins'), ('插件', 'plugins'),
                ('系统', 'sys'),
            ):
                if kw in raw:
                    sec = s_id
                    break
        clean_sec = sec if (target == 'settings' and sec in valid_secs) else ''
        clean_city = str(city or '').strip()[:24] if target == 'weather' else ''
        clean_query = str(query or '').strip()[:48] if target in ('dictionary', 'schedule') else ''
        if target == 'dictionary':
            if clean_query in ('生词本', '我的生词本') or (not clean_query and '生词' in raw):
                clean_query = '__vocab__'
            elif clean_query in ('不规则动词', '不规则动词表') or (not clean_query and '动词' in raw):
                clean_query = '__verbs__'
            elif clean_query in ('音标', '国际音标', '48音标', '音标点读') or (not clean_query and '音标' in raw):
                clean_query = '__ipa__'
        elif target == 'schedule':
            if '二宝' in raw or '二宝' in clean_query or '弟弟' in raw or '妹妹' in raw:
                clean_query = '__kid2__'
            elif '大宝' in raw or '大宝' in clean_query or '哥哥' in raw or '姐姐' in raw:
                clean_query = '__kid1__'
        labels = {
            'home': '设备主页（主界面）', 'music': 'QQ音乐界面', 'radio': '广播电台界面',
            'server': '服务器监控界面', 'tutor': 'AI讲题界面', 'tools': '学习工具箱',
            'calculator': '科学计算器', 'dictionary': '英语快查词典与音标', 'schedule': '双孩课程表', 'fx': '全球实时汇率换算', 'worldclock': '世界时钟', 'tide': '潮汐预报',
            'weather': '天气详情页',
            'alarms': '闹钟页面', 'messages': '家庭留言板', 'checkins': '吃药提醒', 'countdown': '倒数日页面',
            'timer': '计时专注页面', 'sleep': '助眠睡眠页面', 'muse': 'Muse 云电脑', 'photos': '电子相框', 'market': '金融行情看板', 'settings': '系统设置页面',
        }
        try:
            self.screen.dim(False)
            if hasattr(self.screen, 'poke'):
                self.screen.poke('order')
            self._invalidate_display_cache()
        except Exception:
            pass
        if self.screen_phase != 'awake':
            self.screen_phase = 'awake'
            self.screen_night = False
            self._preview_style = None
            self._screen_preview = False
            self.events.publish('screen', {'phase': 'awake', 'reason': 'voice'})
        payload = {'page': target, 'label': labels[target]}
        if clean_sec:
            payload['section'] = clean_sec
        if clean_city:
            payload['city'] = clean_city
        if clean_query:
            payload['query'] = clean_query
        log.info('screen navigate: %s', payload)
        self.events.publish('navigate', payload)
        return {
            'success': True,
            **payload,
            'message': '已回到设备主页（显示时钟、天气、日历与音乐主界面）' if target == 'home' else f"已打开{labels[target]}",
        }

    # ---- auto screen-off & screensaver (the blanker owns the screen: device.Screen, idle-blanker.py) ----

    def _saver_after_seconds(self):
        return self.screensaver['minutes'] * 60 if self.screensaver['enabled'] else 0

    def _screen_off_seconds(self):
        return self.screen_off['minutes'] * 60 if self.screen_off['enabled'] else 0

    async def set_screen_off(self, **changes):
        async with self._idle_lock:
            rule = await asyncio.to_thread(_persist_idle_rule, 'screen_off', normalize_screen_off,
                                           self.screen_off, changes)
            self.screen_off = rule
            self.screen.blank_after(self._screen_off_seconds(), rule)
            self.set_state(self.state)
            return rule

    @staticmethod
    def _effective_saver_style(style: str) -> str:
        if style in ('muse', 'market'):
            from . import plugins
            return style if plugins.is_plugin_enabled(style) else 'flip'
        if style == 'photo':
            try:
                from . import plugins
                if not plugins.is_plugin_enabled('photos'):
                    return 'flip'
            except Exception:
                pass
        return style

    async def set_screensaver(self, **changes):
        async with self._idle_lock:
            return await Client._save_screensaver(self, changes)

    async def _save_screensaver(self, changes):
        if changes.get('style') == 'market' and Client._effective_saver_style('market') != 'market':
            raise ValueError('请先启用金融行情插件')
        if changes.get('style') == 'muse' and Client._effective_saver_style('muse') != 'muse':
            raise ValueError('请先启用 Muse 插件')
        if changes.get('style') == 'photo':
            try:
                from . import plugins
                if not plugins.is_plugin_enabled('photos'):
                    raise ValueError('电子相框插件已关闭，请先在插件中心启用后再设为相框屏保')
            except ValueError:
                raise
            except Exception:
                pass
        rule = await asyncio.to_thread(_persist_idle_rule, 'screensaver', normalize_screensaver,
                                       self.screensaver, changes)
        self.screensaver = rule
        eff_style = Client._effective_saver_style(rule['style'])
        if self._screen_preview and 'style' not in changes:
            self.screen.set_screensaver(self._saver_after_seconds(), rule, eff_style, preview_style=self._preview_style)
        else:
            self.screen.set_screensaver(self._saver_after_seconds(), rule, eff_style)
        if not self.screensaver['enabled'] and self.screen_phase == 'saver' and not getattr(self, '_screen_preview', False):
            self.screen_phase = 'awake'
            self.screen_night = False
            self._preview_style = None
            self._screen_preview = False
            self.set_state(self.state)
            self.events.publish('screen', {'phase': 'awake', 'reason': 'disabled'})
        elif self.screen_phase == 'saver' and 'style' in changes:
            self._preview_style = eff_style
            # A swipe has its own /keep signal. An edit from the web is not activity.
            self.set_state(self.state)
            ev_payload = {'phase': 'saver', 'night': bool(self.screen_night), 'style': eff_style, 'reason': 'style'}
            if getattr(self, '_screen_preview', False):
                ev_payload['preview'] = True
            self.events.publish('screen', ev_payload)
        else:
            self.set_state(self.state)
        log.info('screensaver: %s', self.screensaver)
        return self.screensaver

    @staticmethod
    def _in_saver_night():
        lt = time.localtime()
        hm = (lt.tm_hour, lt.tm_min)
        return hm >= (23, 0) or hm < (6, 30)

    async def preview_screensaver(self, style=None):
        if getattr(self, 'ring', None):
            raise ValueError('正在响铃，暂时无法预览')
        if getattr(self, 'state', 'idle') != 'idle':
            # the blanker ignores the request while a conversation holds the screen; without this the saver
            # jumped up by itself once the conversation was over
            raise ValueError('正在和小智对话，说完再预览')
        if getattr(self.screen, 'overlay_active', False) is True:
            raise ValueError('通话或投屏中，结束后再预览屏保')
        if style is not None:
            if not isinstance(style, str) or style not in SCREENSAVER_STYLES:
                raise ValueError(f'style must be one of {SCREENSAVER_STYLES}, got {style!r}')
            if style == 'market' and Client._effective_saver_style(style) != style:
                raise ValueError('请先启用金融行情插件')
            if style == 'muse' and Client._effective_saver_style(style) != style:
                raise ValueError('请先启用 Muse 插件')
            if style == 'photo':
                try:
                    from . import plugins
                    if not plugins.is_plugin_enabled('photos'):
                        raise ValueError('电子相框插件已关闭，无法预览相框屏保')
                except ValueError:
                    raise
                except Exception:
                    pass
            eff_style = style
        else:
            eff_style = getattr(self, '_effective_saver_style', Client._effective_saver_style)(self.screensaver['style'])
        in_night_fn = getattr(self, '_in_saver_night', Client._in_saver_night)
        is_night = bool(getattr(getattr(self, 'screen', None), 'dimmed', False) or in_night_fn())
        if not self.screen.preview_screensaver(eff_style):
            raise OSError('暂时无法与屏保服务同步')
        self.screen_phase = 'saver'
        self.screen_night = is_night
        self._preview_style = eff_style
        self._screen_preview = True
        payload = {'phase': 'saver', 'style': eff_style, 'night': is_night}
        self.events.publish('screen', {**payload, 'preview': True, 'reason': 'preview'})
        return payload

    async def wake_screensaver(self):
        if self.screen.poke('page') is False:
            raise OSError('暂时无法唤醒屏幕，请重试')
        self.screen_phase = 'awake'
        self.screen_night = False
        self._preview_style = None
        self._screen_preview = False
        self._invalidate_display_cache()
        self.events.publish('screen', {'phase': 'awake', 'reason': 'ui'})
        return {'phase': 'awake'}

    async def keep_screensaver(self):
        if self.screen.keep_screensaver() is False:
            raise OSError('暂时无法保持屏保，请重试')
        return {'phase': self.screen_phase}

    async def set_screensaver_hold(self, hold, why=''):
        if not isinstance(hold, bool):
            raise ValueError('hold must be a bool')
        if not self.screen.set_ui_hold(hold, why):
            raise OSError('暂时无法与屏保服务同步')
        if hold and self.screen_phase == 'saver' and not getattr(self, '_screen_preview', False):
            self.screen_phase = 'awake'
            self.screen_night = False
            self._preview_style = None
            self._screen_preview = False
            self.events.publish('screen', {'phase': 'awake', 'reason': 'hold'})
        return {'hold': hold}

    def _open_phase_socket(self):
        if self._phase_sock is not None:
            return
        sock_path = Path(self._phase_sock_path)
        try:
            sock_path.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(sock_path):
                info = sock_path.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise OSError('Unexpected phase socket owner/type')
                sock_path.unlink()
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            try:
                old_umask = os.umask(0o177)
                try:
                    sock.bind(str(sock_path))
                finally:
                    os.umask(old_umask)
                sock_path.chmod(0o600)
                sock.setblocking(False)
            except BaseException:
                sock.close()
                raise
            self._phase_sock = sock
            self.loop.add_reader(sock.fileno(), self._on_phase_dgram)
            # No periodic clock ticks while the backlight is fully off. Read once
            # after binding so we cannot miss a transition on client restart.
            self.screen_phase, self._preview_style = current_screen_phase(sock_path)
            self._screen_preview = self._preview_style is not None
            self.screen.saver_preview_style = self._preview_style or ''
            self.screen_night = self.screen_phase != 'awake' and self._in_saver_night()
        except OSError as e:
            log.warning('screen phase socket unavailable: %s', e)

    def _close_phase_socket(self):
        sock = getattr(self, '_phase_sock', None)
        if sock is None:
            return
        self._phase_sock = None
        loop = getattr(self, 'loop', None)
        if loop is not None:
            try:
                loop.remove_reader(sock.fileno())
            except Exception:
                pass
        try:
            sock.close()
        except OSError:
            pass
        try:
            sock_path = Path(self._phase_sock_path)
            if os.path.lexists(sock_path):
                info = sock_path.lstat()
                if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid():
                    sock_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _on_phase_dgram(self):
        sock = self._phase_sock
        if sock is None:
            return
        latest = None
        for _ in range(32):
            try:
                raw = sock.recv(1024)
            except BlockingIOError:
                break
            except OSError:
                return
            try:
                data = json.loads(raw.decode('utf-8'))
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(data, dict) and data.get('phase') in ('awake', 'saver', 'blank'):
                latest = data
        if latest is None:
            return
        phase = latest['phase']
        night = bool(latest.get('night'))
        reason = str(latest.get('reason') or '')[:32]
        self.screen_phase = phase
        self.screen_night = night if phase != 'awake' else False
        is_preview = (reason == 'preview' and phase in ('saver', 'blank'))
        if phase == 'awake' or (phase == 'blank' and not is_preview):
            self._preview_style = None
            self._screen_preview = False
        elif is_preview:
            self._screen_preview = True
        else:
            self._screen_preview = False
        raw_style = (getattr(self, '_preview_style', None) or self.screensaver['style']) if is_preview else self.screensaver['style']
        eff_style = getattr(self, '_effective_saver_style', Client._effective_saver_style)(raw_style)
        payload = {
            'phase': phase,
            'night': night,
            'reason': reason,
            'style': eff_style,
        }
        if is_preview:
            payload['preview'] = True
        self.events.publish('screen', payload)

    # ---- volume: the device's (keys, voice, the page) and the alarms' own ----

    async def device_volume(self):
        """The device volume, also while a ring has the speaker at the alarm volume."""
        if self.held_volume is not None:
            return self.held_volume
        volume = await mcp.get_volume()
        if volume is not None:
            self.volume = volume
        return volume

    async def set_volume(self, volume, source='page'):
        """The device volume (page, voice, keys). While a ring or a preview has the speaker, it is what
        comes back afterwards."""
        async with self.volume_lock:
            volume = await self._apply_volume(volume)
        self.events.publish('volume', {'volume': volume, 'source': source})
        return volume

    async def _apply_volume(self, volume):
        """set_volume under volume_lock."""
        if isinstance(volume, bool):
            raise ValueError('volume must be a number')
        f_vol = float(volume)
        if not math.isfinite(f_vol):
            raise ValueError('volume must be finite')
        volume = max(0, min(100, int(f_vol)))
        if self.held_volume is not None:
            self.held_volume = volume
            await asyncio.to_thread(self._write_ring_state)
        else:
            await mcp.set_volume(volume)
        self.volume = volume
        self._write_volume_state(volume)
        return volume

    async def volume_step(self, delta, repeat=False):
        """A volume key. Key repeat fires every ~33-100 ms: drop autorepeat events while a step is in
        flight so holding Vol+/Vol- never overshoots after release or triggers an fsync storm.
        While an alarm rings only that ring is louder or quieter: the alarm volume setting and
        the device volume (put back when it stops) stay."""
        if repeat and getattr(self, '_vol_stepping', False):
            return
        self._vol_stepping = True
        try:
            if self.ring:
                async with self.volume_lock:
                    if not self.ring:
                        return
                    self.ring['volume'] = max(0, min(100, self.ring['volume'] + delta))
                    if self.held_volume is not None:
                        await mcp.set_volume(self.ring['volume'])
                    # else the ring hasn't switched the speaker yet: it will, to this volume (_hold_speaker)
                self.events.publish('volume', {'volume': self.ring['volume'], 'source': 'key', 'ring': True})
                return
            async with self.volume_lock:   # read and write as one step, or two quick presses make one
                current = self.held_volume if self.held_volume is not None else await mcp.get_volume()
                if current is None:
                    return
                volume = await self._apply_volume(current + delta)
            self.events.publish('volume', {'volume': volume, 'source': 'key'})
        finally:
            self._vol_stepping = False

    def _ring_state_path(self):
        return self.alarms.dir / 'ring.json'

    def _volume_state_path(self):
        return self.alarms.dir / 'volume.json'

    def _flush_volume_state_sync(self):
        lk = getattr(self, '_vol_io_lock', None)
        if lk is None:
            lk = self._vol_io_lock = threading.Lock()
        with lk:
            vol = getattr(self, '_pending_vol_save', None)
            if vol is None:
                return
            self._pending_vol_save = None
            try:
                alarms.write_atomic(self._volume_state_path(), json.dumps({'volume': int(vol)}).encode())
            except OSError as e:
                log.warning('cannot save persistent volume: %s', e)

    def _write_volume_state(self, volume):
        if getattr(self.alarms, 'dir', None) == alarms.DIR:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._pending_vol_save = int(volume)
                th = getattr(self, '_vol_save_handle', None)
                if th is not None:
                    th.cancel()
                self._vol_save_handle = loop.call_later(
                    0.25, lambda: loop.run_in_executor(None, self._flush_volume_state_sync)
                )
                return
        try:
            alarms.write_atomic(self._volume_state_path(), json.dumps({'volume': int(volume)}).encode())
        except OSError as e:
            log.warning('cannot save persistent volume: %s', e)

    def _write_ring_state(self):
        try:
            alarms.write_atomic(self._ring_state_path(), json.dumps({'volume': self.held_volume}).encode())
        except OSError as e:
            log.warning('cannot save the volume to put back: %s', e)

    async def _hold_speaker(self, level, *, owner=None):
        """Switch the speaker to `level` (or level() read under the lock: a ring's volume the keys may
        have changed meanwhile) for a ring or a preview; the device volume is saved first, so that a
        crash or a power cut in between still gets it back (_restore_volume)."""
        bridge.notify_speaker_hold_enter(self)
        try:
            async with self.volume_lock:
                level = level() if callable(level) else level
                if self.held_volume is None:
                    before = await mcp.get_volume()
                    if before is not None:
                        self.held_volume = before
                    elif self.volume is not None:
                        self.held_volume = self.volume
                    else:
                        self.held_volume = 50
                    await asyncio.to_thread(self._write_ring_state)
                if owner is not None:
                    self._speaker_owner = owner
                await mcp.set_volume(level)
            bridge.notify_speaker_hold_settled(self)
        except BaseException:
            bridge.notify_speaker_hold_abort(self)
            raise
        finally:
            bridge.notify_speaker_hold_exit()

    async def _release_speaker(self, *, owner=None):
        try:
            async with self.volume_lock:
                cur_owner = getattr(self, '_speaker_owner', None)
                if owner is not None and cur_owner not in (None, owner):
                    return
                # Free first: a release cut short with the volume still "held" would leave the volume keys
                # and the music waiting for the next ring. ring.json puts the volume back at the next start.
                self._speaker_owner = None
                if self.held_volume is None:
                    return
                volume, self.held_volume = self.held_volume, None
                await mcp.set_volume(volume)
                self.volume = volume
                try:
                    self._ring_state_path().unlink()
                except FileNotFoundError:
                    pass
            bridge.notify_speaker_release(self)
        except BaseException:
            if owner is None or getattr(self, '_speaker_owner', None) in (None, owner):
                bridge.notify_speaker_release(self)
            raise

    async def _restore_volume(self):
        """At start: wait briefly on cold boot if PipeWire is still on auto_null, then restore either
        interrupted alarm ring volume (ring.json) or the user's persisted speaker volume (volume.json)."""
        if (
            getattr(mcp.get_volume, '__module__', '') == 'thinksmart_client.mcp'
            and callable(getattr(mcp, 'sink_ready', None))
        ):
            for _ in range(12):
                if await mcp.sink_ready():
                    break
                await asyncio.sleep(0.5)
        path = self._ring_state_path()
        vol_path = self._volume_state_path()
        async with self.volume_lock:
            try:
                before = json.loads(path.read_text())['volume']
            except FileNotFoundError:
                before = None
            except (OSError, ValueError, KeyError, TypeError):
                log.warning('%s is unreadable', path)
                before = None
            saved_user_vol = None
            if before is None:
                try:
                    saved_user_vol = json.loads(vol_path.read_text())['volume']
                except FileNotFoundError:
                    saved_user_vol = None
                except (OSError, ValueError, KeyError, TypeError):
                    saved_user_vol = None
            if isinstance(before, (int, float)) and not isinstance(before, bool) and math.isfinite(before) and self.held_volume is None:
                v_put = max(0, min(100, int(round(before))))
                log.info('the last ring did not end: volume back to %d', v_put)
                await mcp.set_volume(v_put)
                self._write_volume_state(v_put)
            elif isinstance(saved_user_vol, (int, float)) and not isinstance(saved_user_vol, bool) and math.isfinite(saved_user_vol) and self.held_volume is None:
                v_put = max(0, min(100, int(round(saved_user_vol))))
                await mcp.set_volume(v_put)
            try:
                path.unlink()
            except OSError:
                pass
        await self.device_volume()

    async def set_alarm_volume(self, volume=None, change=None):
        """Page or voice: volume (0-100) or change (from the alarm volume now)."""
        if volume is None:
            if change is None:
                raise ValueError('volume or change is needed')
            if isinstance(change, bool):
                raise ValueError('change must be a number')
            f_ch = float(change)
            if not math.isfinite(f_ch):
                raise ValueError('change must be finite')
            volume = self.alarm_volume + int(f_ch)
        else:
            if isinstance(volume, bool):
                raise ValueError('volume must be a number')
            f_v = float(volume)
            if not math.isfinite(f_v):
                raise ValueError('volume must be finite')
            volume = int(f_v)
        self.alarm_volume = max(0, min(100, int(volume)))
        await asyncio.to_thread(lambda: config.save(alarm_volume=self.alarm_volume))
        log.info('alarm volume: %d', self.alarm_volume)
        self.publish_alarms()
        return self.alarm_volume

    def set_alarm_tone(self, name):
        if name not in alarms.TONES:
            raise ValueError(f'tone must be one of {list(alarms.TONES)}')
        self.alarm_tone = name
        config.save(alarm_tone=name)
        self.publish_alarms()
        return name

    async def preview_tone(self, name):
        """The settings' 试听: one phrase of the tone at the alarm volume."""
        if name not in alarms.TONES:
            raise ValueError(f'tone must be one of {list(alarms.TONES)}')
        if self.ring:
            return
        # cancel the old one now (a task cancelled before it first runs never would) and let the new
        # one wait for it to put the volume back
        async with self.preview_lock:
            if self.ring:
                return
            previous = self.preview
            if previous:
                previous.cancel()
            self.preview = asyncio.create_task(self._play_preview(name, previous))
            tw = getattr(self, '_ticker_wake', None)
            if tw is not None:
                tw.set()

    async def _play_preview(self, name, previous=None):
        if previous and not previous.done():
            await asyncio.wait([previous])   # not `await previous`: a cancel of this one must still stop it
        rels = getattr(self, '_preview_releases', None)
        if rels:
            pending_rels = [t for t in list(rels) if not t.done()]
            if pending_rels:
                await asyncio.wait(pending_rels)
        sound = await asyncio.to_thread(alarms.tone, name)
        n = min(len(sound) - int(OUT_RATE * alarms.TONE_GAP), int(OUT_RATE * PREVIEW_SECONDS))
        sound = sound[:n].copy()                       # a piece: only its first seconds, faded out
        fade = min(n, int(OUT_RATE * 0.6))
        sound[n - fade:] *= np.linspace(1, 0, fade, dtype=np.float32)[:, None]
        try:
            await self._hold_speaker(self.alarm_volume, owner='preview')
            _interrupt_internal_clip(self)
            self.audio.player.push(sound)
            await asyncio.sleep(n / OUT_RATE + 0.1)
        finally:
            self.audio.player.trim(0)
            # cancelled (another tap, the settings closed, a ring) halfway through putting the volume
            # back would leave the speaker at the alarm volume: let it finish and track it across chains
            rels = getattr(self, '_preview_releases', None)
            if rels is None:
                rels = self._preview_releases = set()
            rel_task = asyncio.create_task(self._release_speaker(owner='preview'))
            rels.add(rel_task)
            rel_task.add_done_callback(rels.discard)
            await asyncio.shield(rel_task)

    async def _stop_preview(self):
        async with self.preview_lock:
            task, self.preview = self.preview, None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        rels = getattr(self, '_preview_releases', None)
        if rels:
            pending_rels = [t for t in list(rels) if not t.done()]
            if pending_rels:
                await asyncio.wait(pending_rels)
        async with self.volume_lock:
            pass   # all shielded _release_speaker tasks have put the volume back

    # ---- countdowns, alarms and reminders (alarms.py) ----

    # ---- Bluetooth speaker (bt.py) ----

    def background_target(self):
        """How loud a phone's music plays: muted while an alarm rings, a tone is tried, an intercom call
        or AirPlay session is active; lowered while talking, Tutor speaks, or a local sound plays, else full."""
        # a preview that played to its end stays in self.preview (finished) until the next one:
        # only one still playing mutes the phone
        if CALL_FLAG is _DEFAULT_CALL_FLAG:
            now_m = time.monotonic()
            if now_m - _BG_FLAGS_MEMO[0] >= 0.18:
                _BG_FLAGS_MEMO[0] = now_m
                _BG_FLAGS_MEMO[1] = os.path.exists(_UX_MIRROR_STR) or os.path.exists(_UX_AUDIO_STR)
                _BG_FLAGS_MEMO[2] = os.path.exists(_TUTOR_SPEAK_STR)
            ux_active = _BG_FLAGS_MEMO[1]
            tutor_active = _BG_FLAGS_MEMO[2]
        else:
            ux_active = (
                CALL_FLAG.with_name('uxplay-mirroring-active').exists()
                or CALL_FLAG.with_name('uxplay-audio-active').exists()
            )
            tutor_active = CALL_FLAG.with_name('thinksmart-tutor-speaking').exists()
        if (
            self.ring
            or (self.preview and not self.preview.done())
            or self.held_volume is not None
            or bool(getattr(self, '_broadcast_task', None) and not self._broadcast_task.done())
            or self._intercom_active()
            or self._muse_call_active()
            or ux_active
        ):
            return 0.0
        if (
            (self.state != 'idle' and not getattr(self, '_silent_verifying', False))
            or self.audio.player.buffered() > 0
            or tutor_active
        ):
            return BACKGROUND_DUCKED
        return 1.0

    async def bluetooth(self, enabled=None, window=None, remove=None, disconnect=None):
        """The page's Bluetooth controls: the switch (stored), the "add a phone" window, forgetting a phone."""
        ok = True
        if enabled is not None:
            ok = await self.bt.set_enabled(bool(enabled))
            await asyncio.to_thread(lambda: config.save(bluetooth=bool(enabled)))
        if window is not None:
            was_enabled = self.bt.enabled
            ok = await self.bt.open_window(bool(window))
            if bool(window) and not was_enabled and self.bt.enabled:
                if isinstance(getattr(self, 'cfg', None), dict):
                    self.cfg['bluetooth'] = True
                await asyncio.to_thread(lambda: config.save(bluetooth=True))
        if remove:
            ok = await self.bt.remove(remove)
        if disconnect:
            ok = await self.bt.disconnect(disconnect)
        return ok

    async def _init_airplay(self):
        from . import net_ctl
        lock = getattr(self, 'airplay_lock', None)
        if lock is None:
            lock = self.airplay_lock = asyncio.Lock()
        async with lock:
            st = await asyncio.get_running_loop().run_in_executor(None, net_ctl.airplay_status_sync, True)
            prev = getattr(self, 'airplay_state', None)
            self.airplay_state = st
            if st != prev:
                self.events.publish('airplay', st)
            if not (st.get('ok') and st.get('available')):
                return
            pref = getattr(self, '_airplay_pref', None)
            explicit = bool(getattr(self, '_airplay_pref_explicit', False)) and isinstance(pref, bool)
            want = pref if explicit else legacy_airplay_want(pref)
            # 开关是开、服务却停着（被 stop 过）也拉起来；running 缺省（旧测试替身）当作在跑
            if bool(st.get('enabled')) != want or (want and st.get('running') is False):
                self._airplay_gen = getattr(self, '_airplay_gen', 0) + 1
                st2 = await asyncio.get_running_loop().run_in_executor(None, net_ctl.set_airplay_sync, want)
                self._airplay_gen = getattr(self, '_airplay_gen', 0) + 1
                self.airplay_state = st2
                if st2.get('ok'):
                    await remember_airplay_pref(self, bool(st2.get('enabled')))
                self.events.publish('airplay', st2)
            elif not explicit:
                await remember_airplay_pref(self, want)

    async def refresh_airplay(self, force=False):
        from . import net_ctl
        gen = getattr(self, '_airplay_gen', 0)
        args = (True,) if force else ()
        st = await asyncio.get_running_loop().run_in_executor(None, net_ctl.airplay_status_sync, *args)
        if getattr(self, '_airplay_gen', 0) != gen:
            return getattr(self, 'airplay_state', None) or st
        prev = getattr(self, 'airplay_state', None)
        self.airplay_state = st
        if st != prev:
            self.events.publish('airplay', st)
        return st

    async def set_airplay(self, enabled: bool):
        from . import net_ctl
        lock = getattr(self, 'airplay_lock', None)
        if lock is None:
            lock = self.airplay_lock = asyncio.Lock()
        async with lock:
            self._airplay_gen = getattr(self, '_airplay_gen', 0) + 1
            st = await asyncio.get_running_loop().run_in_executor(None, net_ctl.set_airplay_sync, bool(enabled))
            self._airplay_gen = getattr(self, '_airplay_gen', 0) + 1
            self.airplay_state = st
            if st.get('ok'):
                await remember_airplay_pref(self, bool(st.get('enabled')))
            self.events.publish('airplay', st)
            return st

    def alarm_view(self):
        now = time.time()
        ring = self.ring
        missed = self.alarms.missed_snapshot() if hasattr(self.alarms, 'missed_snapshot') else list(self.alarms.missed)
        return {'synced': self.clock_ok, 'items': [self.alarms.view(i, now) for i in self.alarms.active()],
                'missed': missed[::-1],
                'ringing': ring and {'items': [self.alarms.view(i, now) for i in ring['items']],
                                     'notes': ring['notes'], 'started': ring['started']},
                'volume': self.alarm_volume, 'tone': self.alarm_tone, 'tones': alarms.TONES}

    def publish_alarms(self):
        self.events.publish('alarms', self.alarm_view())
        aw = getattr(self, '_alarm_wake', None)
        if aw is not None:
            aw.set()

    async def create_alarm(self, kind, label='', say='', repeat=None, **when):
        """From the model (mcp.py). Raises ValueError with a sentence for it."""
        if not alarms.clock_synced():
            raise ValueError('设备时间还没和网络对上（刚开机或没联网），现在设不准，请过一会儿再试')
        if isinstance(self.alarms, alarms.Alarms):
            item = await asyncio.to_thread(self.alarms.create, kind, label, say, repeat, **when)
        else:
            item = self.alarms.create(kind, label, say, repeat, **when)
        if item.get('existing'):   # the very same one is set already
            return {**self.alarms.view(item), 'existing': True}
        if kind == 'reminder':
            asyncio.create_task(self._make_clip(item))
        self.publish_alarms()
        return self.alarms.view(item)

    async def update_alarm(self, item_id, **change):
        """改时间、重复或名字（主页「编辑」和小麦都走这里）。没提到的照旧。Raises ValueError with a sentence."""
        if not alarms.clock_synced():
            raise ValueError('设备时间还没和网络对上（刚开机或没联网），现在改不准，请过一会儿再试')
        item = await asyncio.to_thread(self.alarms.update, item_id, **change)
        if item['kind'] == 'reminder' and item.get('clip') is None:
            asyncio.create_task(self._make_clip(item))
        self.publish_alarms()
        return self.alarms.view(item)

    async def delete_alarm(self, item_id):
        """Page or voice. A ringing entry stops ringing first."""
        if self.ring and any(i['id'] == item_id for i in self.ring['items']):
            if len(self.ring['items']) == 1:
                await self.stop_alarm()
            else:
                self.ring['items'] = [i for i in self.ring['items'] if i['id'] != item_id]
        if isinstance(self.alarms, alarms.Alarms):
            item = await asyncio.to_thread(self.alarms.remove, item_id)
        else:
            item = self.alarms.remove(item_id)
        self.publish_alarms()
        return item and self.alarms.view(item)

    async def skip_alarm(self, item_id, until=None):
        """吃药打了勾：正在响的停下，`until` 之前不再响（提前打的勾、稍后再响的都算）；None 是撤销打勾，到点照常响。"""
        if until is not None and self.ring and any(i['id'] == item_id for i in self.ring['items']):
            if len(self.ring['items']) == 1:
                await self.stop_alarm()
            else:
                self.ring['items'] = [i for i in self.ring['items'] if i['id'] != item_id]
        if isinstance(self.alarms, alarms.Alarms):
            item = await asyncio.to_thread(self.alarms.skip, item_id, until)
        else:
            item = self.alarms.skip(item_id, until)
        self.publish_alarms()
        return item

    async def snooze_alarm(self, minutes=alarms.SNOOZE_MINUTES):
        """再睡: the entry ringing now, or rung in the last 15 minutes, rings again in `minutes`
        (hung on that entry: its repeat and words stay). [] when there is none."""
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= 60:
            raise ValueError('延后时间要在 1 到 60 分钟之间')
        ringing = list(self.ring['items']) if self.ring else []
        await self.stop_alarm()
        if isinstance(self.alarms, alarms.Alarms):
            found = await asyncio.to_thread(self.alarms.snooze, minutes, ringing=ringing)
        else:
            found = self.alarms.snooze(minutes, ringing=ringing)
        self.publish_alarms()
        return [self.alarms.view(i) for i in found]

    def clear_missed(self):
        self.alarms.clear_missed()
        self.publish_alarms()

    async def _make_clip(self, item):
        """A reminder's words, synthesised by the hub now and kept with it: when it is due it is
        played without the hub. If that fails it only rings, and the screen shows the words."""
        text = item['say'] or (f"提醒你，{item['label']}" if item['label'] else '提醒时间到了')
        memo = getattr(self, '_clip_tts_memo', None)
        if memo is None:
            memo = {}
            self._clip_tts_memo = memo
        wav = memo.get(text)
        if wav is None:
            inflight = getattr(self, '_clip_inflight', None)
            if inflight is None:
                inflight = {}
                self._clip_inflight = inflight
            loop = asyncio.get_running_loop()
            fut = inflight.get(text)
            if fut is not None and not fut.done():
                wav = await asyncio.shield(fut)
            else:
                fut = loop.create_future()
                inflight[text] = fut
                sem = getattr(self, '_clip_sem', None)
                if sem is None or getattr(self, '_clip_sem_loop', None) is not loop:
                    sem = asyncio.Semaphore(1)
                    self._clip_sem = sem
                    self._clip_sem_loop = loop
                try:
                    async with sem:
                        wav = memo.get(text)
                        if wav is None:
                            wav = await self._speech(text)
                            if wav and len(wav) <= 524288:
                                memo[text] = wav
                                while len(memo) > 8 or sum(len(v) for v in memo.values()) > 2 * 1024 * 1024:
                                    memo.pop(next(iter(memo)), None)
                    if not fut.done():
                        fut.set_result(wav)
                except BaseException as exc:
                    if not fut.done():
                        fut.set_result(None)
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                finally:
                    if inflight.get(text) is fut:
                        inflight.pop(text, None)
        clip_saved = (
            await asyncio.to_thread(self.alarms.set_clip, item['id'], wav)
            if isinstance(self.alarms, alarms.Alarms)
            else self.alarms.set_clip(item['id'], wav)
        )
        if clip_saved:
            self.publish_alarms()

    def _get_http_sess(self):
        orig = getattr(self, '_orig_aiohttp_cls', None)
        if orig is None:
            orig = aiohttp.ClientSession
            self._orig_aiohttp_cls = orig
        if aiohttp.ClientSession is not orig:
            return None
        loop = asyncio.get_running_loop()
        sess = getattr(self, '_http_sess', None)
        if sess is None or sess.closed or getattr(self, '_http_loop', None) is not loop:
            sess = aiohttp.ClientSession(trust_env=False)
            self._http_sess = sess
            self._http_loop = loop
        return sess

    async def _speech(self, text):
        text = fit_tts_text(text)   # the hub refuses longer text outright
        max_bytes = 8 * 1024 * 1024
        try:
            shared = self._get_http_sess()
            t_out = aiohttp.ClientTimeout(total=TTS_TIMEOUT)

            async def _do_tts(s):
                async with s.post(self.cfg['hub_http'] + '/kiosk/tts', json={'text': text}, timeout=t_out) as r:
                    if r.status == 200:
                        if r.content_length and r.content_length > max_bytes:
                            log.warning('tts clip too large: %s', r.content_length)
                            return None
                        chunks, total = [], 0
                        while True:
                            chunk = await r.content.read(65536)
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > max_bytes:
                                log.warning('tts stream too large (>%d)', max_bytes)
                                return None
                            chunks.append(chunk)
                        return b''.join(chunks)
                    # never the words themselves in the journal (Muse replies, family reminders)
                    log.warning('the hub did not synthesise %d characters: %s %s', len(text), r.status,
                                (await r.text())[:120])
                    return None

            if shared is not None:
                return await _do_tts(shared)
            async with aiohttp.ClientSession(timeout=t_out, trust_env=False) as s:
                return await _do_tts(s)
        except Exception as e:
            log.warning('the hub did not synthesise %d characters: %s', len(text), e)
        return None

    async def _alarm_loop(self):
        try:
            await self._restore_volume()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('restore_volume failed')
        try:
            # Claude r70: a Muse quiet scene mutes the speaker; if the client restarted meanwhile, finish
            # the scene now (volume back) or keep counting down - never stay muted for good.
            from . import muse_hook_handlers
            await muse_hook_handlers.restore_scene_state(self)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('restoring the Muse scene failed')
        last_tidy = 0.0
        while True:
            try:
                now = time.time()
                if self.clock_ok and now - last_tidy > 60:   # by a clock that is right
                    last_tidy = now
                    before = self.alarms.counts() if hasattr(self.alarms, 'counts') else (len(self.alarms.items), len(self.alarms.missed))
                    self.alarms.tidy(now)
                    after = self.alarms.counts() if hasattr(self.alarms, 'counts') else (len(self.alarms.items), len(self.alarms.missed))
                    if self.alarms.refresh(now) or after != before:
                        self.publish_alarms()
                await self._alarm_tick(now)
            except Exception:
                log.exception('alarm scheduler')
            aw = getattr(self, '_alarm_wake', None)
            if self.ring or not self.clock_ok:
                wait_s = 1.0
            else:
                dues = self.alarms.due_times() if hasattr(self.alarms, 'due_times') else [d for item in self.alarms.items if (d := alarms.due(item)) is not None]
                wait_s = min(5.0, max(0.25, min(dues) - time.time())) if dues else 5.0
            if aw is not None:
                aw.clear()
                try:
                    await asyncio.wait_for(aw.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(wait_s)

    async def _alarm_tick(self, now):
        synced = alarms.clock_synced()
        if synced != self.clock_ok:
            self.clock_ok = synced
            log.info('system clock %s', 'synchronised: alarms on' if synced else 'not synchronised: alarms paused')
            if synced and callable(getattr(self.alarms, 'recompute_for_timezone', None)):
                if isinstance(self.alarms, alarms.Alarms):
                    await asyncio.to_thread(self.alarms.recompute_for_timezone, now)
                else:
                    self.alarms.recompute_for_timezone(now)
            self.publish_alarms()
        if not synced or self._intercom_active():
            return
        if self.ring and (self.ring['closing'] or self.ring['stop'].is_set()):
            return   # the ring is ending: what is due now rings on its own once it has
        before = len(self.alarms.missed_snapshot()) if hasattr(self.alarms, 'missed_snapshot') else len(self.alarms.missed)
        items, notes = self.alarms.take_due(now, self.ring['items'] if self.ring else ())
        if items and self.ring:
            # due while another rings: they ring together, and the ring lasts its full time from now
            self.ring['items'] += items
            self.ring['notes'] += notes
            self.ring['fired'].update((i['id'], now) for i in items)
            self.ring['joined'].append((time.monotonic(), all(i['kind'] == 'reminder' for i in items)))
            log.info('joined the ring: %s', [(i['id'], i['kind'], i['label']) for i in items])
            self.publish_alarms()
        elif items:
            _interrupt_internal_clip(self)
            self.ring = {'items': items, 'notes': notes, 'started': now, 'volume': self.alarm_volume,
                         'stop': asyncio.Event(), 'joined': [], 'fired': {}, 'closing': False}
            self.ring['task'] = asyncio.create_task(self._ringing(self.ring))
            tw = getattr(self, '_ticker_wake', None)
            if tw is not None:
                tw.set()
        elif (len(self.alarms.missed_snapshot()) if hasattr(self.alarms, 'missed_snapshot') else len(self.alarms.missed)) != before:
            self.publish_alarms()

    async def _stop_broadcast(self):
        task, self._broadcast_task = getattr(self, '_broadcast_task', None), None
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task

    async def _ringing(self, ring):
        self._user_gen = getattr(self, '_user_gen', 0) + 1
        if hasattr(self, '_cancel_wake_test'):
            self._cancel_wake_test('ringing')
        else:
            self._wake_test_until = 0.0
            self._wake_test_seq = getattr(self, '_wake_test_seq', 0) + 1
        self.backlog = None
        answered = False
        note = None
        log.info('ringing: %s%s', [(i['id'], i['kind'], i['label']) for i in ring['items']],
                 f" ({'；'.join(ring['notes'])})" if ring['notes'] else '')
        try:
            if self._muse_call_active():
                await self.muse_voice.stop(reason='alarm_ringing')
            self.ptt_held = False
            await self._stop_preview()
            await self._stop_broadcast()
            if (self.in_turn() or self.uploading or self.awaiting_text) and self.hub.connected:
                await self.abort('alarm_ringing')
            else:
                self._reply_gen += 1
            self.uploading = self.listen_after_reply = False
            self.vad_ended = self.recognising = self.awaiting_text = self.hub_pending = False
            self.deadline = None
            self.set_state('idle')
            self.screen.alarm(True)
            if self.screen_phase != 'awake':
                self.screen_phase = 'awake'
                self.screen_night = False
                self._preview_style = None
                self._screen_preview = False
                self.events.publish('screen', {'phase': 'awake', 'reason': 'alarm'})
            self.publish_alarms()
            await self._hold_speaker(lambda: ring['volume'], owner='alarm')
            note = asyncio.create_task(self._speech('，'.join(ring['notes'])[:190])) if ring['notes'] else None
            clips, phrase, chime = {}, None, None
            start = time.monotonic()
            end, reminder_end, round_over = start + alarms.RING_SECONDS, start + alarms.REMINDER_SECONDS, 0.0
            while True:
                if ring['stop'].is_set():
                    answered = True
                    break
                now = time.monotonic()
                for at, only_reminders in ring['joined']:   # each one that joined rings its full time too
                    end = max(end, at + (alarms.REMINDER_SECONDS if only_reminders else alarms.RING_SECONDS))
                    if only_reminders:
                        reminder_end = max(reminder_end, at + alarms.REMINDER_SECONDS)
                # only reminders: the chime and their words a few times; an alarm or countdown among
                # them: the tone over and over, up to RING_SECONDS
                reminders = all(i['kind'] == 'reminder' for i in ring['items'])
                if reminders and now >= reminder_end and now >= round_over:   # its words finished, not cut off
                    break
                if not reminders and now >= end:
                    break
                if self.audio.player.buffered() < 0.3 and not (reminders and now >= reminder_end):
                    words = []
                    if note and note.done():
                        words += await asyncio.to_thread(self._clip_sound, note.result())   # once, in the first round it is ready for
                        note = None
                    for item in ring['items']:
                        if item['kind'] == 'reminder' and item.get('clip'):
                            if item['id'] not in clips:
                                clips[item['id']] = await asyncio.to_thread(self._clip_sound, self.alarms.clip_path(item))
                            words += clips[item['id']]
                    if reminders:
                        chime = await asyncio.to_thread(alarms.reminder_chime) if chime is None else chime
                        sound = overlay(chime, np.concatenate(words), alarms.CHIME_SPEECH_AT) if words else chime
                        round_over = now + self.audio.player.buffered() + len(sound) / OUT_RATE
                        sound = np.concatenate([sound, np.zeros((int(OUT_RATE * alarms.REMINDER_PAUSE), 2), np.float32)])
                    else:
                        phrase = await asyncio.to_thread(alarms.tone, self.alarm_tone) if phrase is None else phrase
                        sound = np.concatenate([phrase] + words)
                    self.audio.player.push(sound)
                try:
                    await asyncio.wait_for(ring['stop'].wait(), 0.1)
                    answered = True
                    break
                except asyncio.TimeoutError:
                    pass
            if not answered:
                log.info('nobody stopped the ring in %.0f s: noted as missed', time.monotonic() - start)
                missed_items = [dict(x) for x in ring['items'] if not alarms.rings_again(x)]   # 吃药提醒十分钟后还会再响一次
                if missed_items and getattr(self, '_muse_proactive', None) is not None:
                    ring_started = float(ring['started'])
                    ptask = asyncio.create_task(self._muse_proactive.notify_missed_alarm(missed_items, ring_started))
                    ptasks = getattr(self, '_proactive_tasks', None)
                    if ptasks is None:
                        ptasks = self._proactive_tasks = set()
                    ptasks.add(ptask)

                    def _on_pro_done(done_t: asyncio.Task) -> None:
                        ptasks.discard(done_t)
                        if not done_t.cancelled():
                            exc = done_t.exception()
                            if exc is not None:
                                log.debug('proactive missed_alarm notify failed: %s', exc)

                    ptask.add_done_callback(_on_pro_done)
        except Exception:
            # whoever awaits this (stop_alarm from the wake word) must not fail with it
            log.exception('the ring failed')
        finally:
            ring['closing'] = True   # nothing joins any more: it would be finished without having rung
            if note is not None and not note.done():
                note.cancel()
            try:
                self.audio.player.trim(0)
            except Exception:
                log.exception('alarm player trim failed')
            try:
                self.screen.alarm(False)
            except Exception:
                log.exception('alarm screen reset failed')
            try:
                await self._release_speaker(owner='alarm')
            except Exception:
                log.exception('alarm release_speaker failed')
            try:
                self.alarms.finish(ring['items'], ring['started'], answered, fired=ring['fired'])
            except Exception:
                log.exception('alarm finish failed')
            self.ring = None
            self.publish_alarms()
            self.set_state(self.state)
            def _trim_after_alarm():
                try:
                    from .bridge import _get_client_malloc_trim
                    trim_fn = _get_client_malloc_trim()
                    if trim_fn is not None:
                        trim_fn(0)
                except Exception:
                    pass
            asyncio.create_task(asyncio.to_thread(_trim_after_alarm))

    @staticmethod
    def _clip_sound(source):
        """A spoken clip (a wav file, or the hub's wav bytes) and a pause after it, as a list to concatenate."""
        if not source:
            return []
        try:
            x = load_wav(io.BytesIO(source) if isinstance(source, bytes) else source)
        except Exception as e:
            log.warning('cannot play a reminder clip: %s', e)
            return []
        return [x, np.zeros((int(OUT_RATE * CLIP_GAP), 2), np.float32)]

    async def stop_alarm(self):
        """停止 on the page, or the wake word: the ring ends (a one-off is done, a repeating one waits
        for its next time)."""
        ring = self.ring
        if not ring:
            return False
        ring['stop'].set()
        await asyncio.shield(ring['task'])
        return True

    def cancel_internal_say(self, tag: str) -> int:
        t = str(tag or '').strip()
        if not t:
            return 0
        self._internal_say_gen += 1
        self._internal_say_tags[t] = self._internal_say_gen
        if t == 'muse-broadcast':
            bt = getattr(self, '_broadcast_task', None)
            if bt is not None and not bt.done():
                bt.cancel()
        return 1

    def _say_internal_blocked(self, *, check_playback: bool = True) -> bool:
        prev = getattr(self, 'preview', None)
        aud = getattr(self, 'audio', None)
        audio_bad = bool(getattr(self, '_audio_degraded', False))
        if not audio_bad and aud is not None:
            if hasattr(aud, '_streams') and not aud._streams:
                audio_bad = True
            elif callable(getattr(aud, 'stalled', None)) and aud.stalled():
                audio_bad = True
        return (
            audio_bad
            or self.state != 'idle'
            or self.in_turn()
            or self.uploading
            or self.awaiting_text
            or bool(getattr(self, 'ptt_held', False))
            or getattr(self, '_verifying_wake', 0) > 0
            or (time.monotonic() < getattr(self, '_wake_test_until', 0.0))
            or bool(self.ring)
            or bool(prev is not None and not prev.done())
            or self._intercom_active()
            or self._muse_call_active()
            or (
                check_playback
                and (
                    os.path.exists(_UX_MIRROR_STR)
                    or os.path.exists(_UX_AUDIO_STR)
                )
            )
        )

    async def say_internal(self, text: str, tag: str = '', from_duck: bool = False):
        tag_s = str(tag or '').strip()
        start_gen = self._internal_say_gen
        say_lock = getattr(self, '_internal_say_lock', None)
        if say_lock is None:
            say_lock = self._internal_say_lock = asyncio.Lock()
        try:
            async with say_lock:
                if self._say_internal_blocked():
                    return False
                raw = await self._speech(fit_tts_text(text))
                if not raw:
                    return False
                if tag_s and self._internal_say_tags.get(tag_s, 0) > start_gen:
                    return False
                if self._say_internal_blocked():
                    return False
                clips = await asyncio.to_thread(self._clip_sound, raw)
                if not clips:
                    return False
                stereo = np.concatenate(clips)
                if len(stereo) == 0:
                    return False
                if tag_s and self._internal_say_tags.get(tag_s, 0) > start_gen:
                    return False
                if self._say_internal_blocked():
                    return False
                clip_sec = len(stereo) / float(OUT_RATE)
                self._internal_say_playing = True
                self._internal_say_tag = tag_s
                try:
                    self.audio.player.push(stereo)
                    bg = getattr(self.audio, 'background', None)
                    if bg is not None and hasattr(self, 'background_target'):
                        bg.target = self.background_target()
                    tw = getattr(self, '_ticker_wake', None)
                    if tw is not None:
                        tw.set()
                    deadline = time.monotonic() + max(0.3, clip_sec) + 1.5
                    return await _drain_internal_clip(self, deadline, tag_s, self._internal_say_tags, start_gen)
                finally:
                    self._internal_say_playing = False
                    self._internal_say_tag = ''
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug('say_internal failed', exc_info=True)
            return False
        finally:
            if from_duck:
                await self._unduck_music_study()

    async def broadcast_internal(
        self,
        text: str,
        *,
        volume: int = 80,
        repeat: int = 1,
        chime: bool = True,
        tag: str = 'muse-broadcast',
    ) -> bool:
        """Speak a loud announcement with crash-safe temporary speaker volume elevation."""
        tag_s = str(tag or '').strip()
        start_gen = getattr(self, '_internal_say_gen', 0)
        say_tags = getattr(self, '_internal_say_tags', None)
        if not isinstance(say_tags, dict):
            say_tags = {}
        say_lock = getattr(self, '_internal_say_lock', None)
        if say_lock is None:
            say_lock = self._internal_say_lock = asyncio.Lock()
        try:
            async with say_lock:
                self._broadcast_task = asyncio.current_task()
                if self._say_internal_blocked() or getattr(self, 'ring', None):
                    return False
                if tag_s and say_tags.get(tag_s, 0) > start_gen:
                    return False
                if callable(getattr(self, '_muse_plugin_enabled', None)) and not self._muse_plugin_enabled():
                    return False
                raw = await self._speech(fit_tts_text(text))
                if not raw:
                    return False
                if tag_s and say_tags.get(tag_s, 0) > start_gen:
                    return False
                clips = await asyncio.to_thread(self._clip_sound, raw)
                if not clips:
                    return False
                speech = np.concatenate(clips)
                if len(speech) == 0:
                    return False
                parts = [speech]
                if int(repeat) >= 2:
                    parts.extend([np.zeros((int(OUT_RATE * 0.6), 2), np.float32), speech])
                if chime:
                    chime_arr = None
                    with contextlib.suppress(Exception):
                        chime_arr = await asyncio.to_thread(alarms.reminder_chime)
                    if chime_arr is not None and len(chime_arr) > 0:
                        parts.insert(0, chime_arr)
                stereo = np.concatenate(parts)
                if len(stereo) == 0:
                    return False
                if self._say_internal_blocked() or getattr(self, 'ring', None):
                    return False
                target_vol = max(40, min(100, int(volume)))
                try:
                    await self._hold_speaker(target_vol, owner='broadcast')
                    if self._say_internal_blocked() or getattr(self, 'ring', None):
                        return False
                    if tag_s and say_tags.get(tag_s, 0) > start_gen:
                        return False
                    clip_sec = len(stereo) / float(OUT_RATE)
                    self._internal_say_playing = True
                    self._internal_say_tag = tag_s
                    self.audio.player.push(stereo)
                    bg = getattr(self.audio, 'background', None)
                    if bg is not None and hasattr(self, 'background_target'):
                        bg.target = self.background_target()
                    tw = getattr(self, '_ticker_wake', None)
                    if tw is not None:
                        tw.set()
                    deadline = time.monotonic() + max(0.3, clip_sec) + 2.0
                    return await _drain_internal_clip(self, deadline, tag_s, say_tags, start_gen)
                finally:
                    self._internal_say_playing = False
                    self._internal_say_tag = ''
                    await asyncio.shield(asyncio.create_task(self._release_speaker(owner='broadcast')))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug('broadcast_internal (%s) failed', tag, exc_info=True)
            return False
        finally:
            if getattr(self, '_broadcast_task', None) is asyncio.current_task():
                self._broadcast_task = None

    async def _unduck_music_study(self):
        try:
            shared = self._get_http_sess()
            t_out = aiohttp.ClientTimeout(total=1.5)
            body = {'action': 'unduck', 'source': 'study'}
            if shared is not None:
                async with shared.post('http://127.0.0.1:8091/api/music/control', json=body, timeout=t_out) as r:
                    await r.read()
            else:
                async with aiohttp.ClientSession(timeout=t_out, trust_env=False) as s:
                    async with s.post('http://127.0.0.1:8091/api/music/control', json=body, timeout=t_out) as r:
                        await r.read()
        except Exception:
            pass

    def sync_plugins_now(self, flags: dict | None = None, *, sync_airplay: bool = False):
        del sync_airplay
        from . import plugins
        p = plugins.plugins_file_path()
        profile_present = False
        if p is not None:
            try:
                st = p.stat()
                self._plugins_watch_sig = (st.st_ino, st.st_mtime_ns, st.st_size)
                profile_present = True
            except OSError:
                self._plugins_watch_sig = (0, 0, 0)
            self._plugins_watch_at = time.monotonic()
        eff = plugins.effective_flags() if profile_present or not isinstance(flags, dict) or not flags else flags
        if getattr(self, 'remote_mic', None):
            self.remote_mic.sync(eff.get('remote_mic') is True)
        self.events.publish('plugins', {'flags': eff})
        new_muse = bool(eff.get('muse', False))
        prev_muse = getattr(self, '_muse_plugin_on', None)
        if not new_muse:
            if callable(getattr(self, '_muse_call_active', None)) and self._muse_call_active():
                try:
                    asyncio.get_running_loop()
                    asyncio.create_task(self.muse_voice.stop(reason='plugin_disabled'))
                except RuntimeError:
                    pass
            self._active_route = 'default'
            try:
                from . import muse_api as _ma_tags
                _muse_tags = _ma_tags.MUSE_TTS_TAGS
            except Exception:
                _muse_tags = ('muse_replay', 'muse_reply', 'muse_done', 'muse-done', 'muse-notify', 'muse-card', 'muse-broadcast', 'muse-converse', 'muse-videocall')
            for mtag in _muse_tags:
                self.cancel_internal_say(mtag)
            if getattr(self, '_internal_say_tag', '') in _muse_tags:
                _interrupt_internal_clip(self)
            try:
                from . import muse_api
                if hasattr(muse_api, 'cancel_all_tasks'):
                    muse_api.cancel_all_tasks()
                else:
                    muse_api.cancel_watchers()
            except Exception:
                pass
        spec_mismatch = (
            getattr(self, '_kws_spec', None) is not None
            and assistant.kws_spec_key(
                self.cfg,
                muse_allowed=new_muse,
                en_phones=bool(getattr(self, '_kws_en_phones', False)),
            ) != self._kws_spec
        )
        need_rebuild = (prev_muse is not None and new_muse != prev_muse and bool(self.cfg.get('muse_wake_enabled'))) or spec_mismatch
        if need_rebuild:
            try:
                asyncio.get_running_loop()
                prev_rt = getattr(self, '_rebuild_task', None)
                if prev_rt is not None and not prev_rt.done():
                    prev_rt.cancel()
                self._rebuild_task = asyncio.create_task(self._rebuild_kws_for_plugins(new_muse))
            except RuntimeError:
                self._muse_plugin_on = new_muse
        else:
            self._muse_plugin_on = new_muse
        # Fall back photo screensaver to flip when photos plugin is turned off (or restore when turned back on)
        if hasattr(self, 'screensaver') and hasattr(self, 'screen'):
            configured = self.screensaver.get('style', 'flip')
            muse_off = not eff.get('muse', True)
            want_sty = 'flip' if (configured == 'photo' and not eff.get('photos', True)) or (configured == 'muse' and muse_off) else configured
            market_off = not eff.get('market', False)
            if configured == 'market' and market_off:
                want_sty = 'flip'
            stale_market = market_off and getattr(self.screen, 'saver_preview_style', '') == 'market'
            stale_muse = muse_off and getattr(self.screen, 'saver_preview_style', '') == 'muse'
            stale_photo_preview = (not eff.get('photos', True)) and getattr(self.screen, 'saver_preview_style', '') == 'photo'
            if getattr(self.screen, 'saver_style', None) != want_sty or stale_photo_preview or stale_muse or stale_market:
                self.screen.set_screensaver(self._saver_after_seconds(), self.screensaver, want_sty)
            current_style = getattr(self, '_preview_style', None) or configured
            hidden = (current_style == 'muse' and muse_off) or (current_style == 'photo' and not eff.get('photos', True))
            hidden = hidden or (current_style == 'market' and market_off)
            if hidden and getattr(self, 'screen_phase', 'awake') == 'saver':
                self._preview_style = None
                self.set_state(self.state)
                self.events.publish('screen', {'phase': 'saver', 'night': bool(getattr(self, 'screen_night', False)), 'style': 'flip', 'reason': 'style'})
        ring = getattr(self, 'ring', None)
        if ring and not ring.get('closing') and not ring['stop'].is_set():
            items = ring.get('items') or ()
            if items and all(
                not eff.get('checkins' if str(it.get('label') or '').startswith(('吃药提醒 · ', '[吃药提醒]')) else 'alarms', True)
                for it in items
            ):
                ring['stop'].set()

    async def _sync_external_plugins(self, now: float):
        if now - getattr(self, '_plugins_watch_at', 0.0) < 2.0:
            return
        self._plugins_watch_at = now
        from . import plugins
        p = plugins.plugins_file_path()
        if p is None:
            return
        try:
            st = p.stat()
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = (0, 0, 0)
        if sig == self._plugins_watch_sig:
            return
        self.sync_plugins_now()

    async def _rebuild_kws_for_plugins(self, _muse_ok: bool | None = None):
        try:
            async with self.assistant_lock:
                cfg = dict(self.cfg)
                eff_ok = self._muse_plugin_enabled()
                kws_dir = _resolve_kws_dir()
                en_phones = model_supports_en_phones(kws_dir)
                spec = assistant.kws_spec_key(cfg, muse_allowed=eff_ok, en_phones=en_phones)
                if spec == getattr(self, '_kws_spec', None):
                    self._muse_plugin_on = eff_ok
                    return
                mw_raw = str(cfg.get('muse_wake_word') or assistant.MUSE_DEFAULT_WAKE_WORD).strip()
                if eff_ok and cfg.get('muse_wake_enabled'):
                    try:
                        Kws._validate_keywords(kws_dir, [mw_raw])
                    except ValueError:
                        log.warning('invalid configured muse_wake_word %r; falling back to default', mw_raw)
                        cfg['muse_wake_word'] = assistant.MUSE_DEFAULT_WAKE_WORD
                        self.cfg['muse_wake_word'] = assistant.MUSE_DEFAULT_WAKE_WORD
                        spec = assistant.kws_spec_key(cfg, muse_allowed=eff_ok, en_phones=en_phones)
                eff_words = assistant.effective_wake_words(cfg, muse_allowed=eff_ok)
                keep_rec = self._need_keep_recent(cfg, eff_words, kws_dir)
                kws_lines = assistant.kws_keyword_lines(cfg, muse_allowed=eff_ok, en_phones=en_phones)
                kws_paths = assistant.kws_effective_paths(cfg, muse_allowed=eff_ok, en_phones=en_phones)
                kws = await asyncio.get_running_loop().run_in_executor(
                    None, _build_kws, cfg, kws_dir, kws_lines, kws_paths, keep_rec)
                old_v = self.verifier
                verifier = wake_verify.make(cfg['wake_verify'], eff_words, cfg['hub_http'])
                self.verifier = verifier
                self.kws = kws
                self._muse_plugin_on = eff_ok
                self._kws_spec = spec
                self._kws_en_phones = en_phones
                self._maybe_start_asr(cfg, eff_words)
                self._wake_cfg_seq = getattr(self, '_wake_cfg_seq', 0) + 1
                old_chk = getattr(old_v, 'checker', None)
                if callable(getattr(old_chk, 'close', None)) and getattr(self, '_verifying_wake', 0) == 0:
                    old_chk.close()
                log.info(
                    'rebuilt kws for muse plugin=%s model=%s en_phones=%s en_veto=%s lines=%d',
                    eff_ok, Path(kws_dir).name, en_phones, bool(getattr(self.kws, '_en_veto_dir', '')), len(kws_lines),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('failed to rebuild kws after muse plugin toggle')

    # ---- models (the hub's local-only /kiosk/llm endpoints) ----

    async def _hub_http(self, path, body=None):
        shared = self._get_http_sess()
        t_out = aiohttp.ClientTimeout(total=15)

        async def _do_req(s):
            if body is None:
                async with s.get(self.cfg['hub_http'] + path, timeout=t_out) as r:
                    if r.status != 200:
                        raise RuntimeError(f'hub HTTP {r.status} on GET {path}')
                    return await r.json(content_type=None)
            async with s.post(self.cfg['hub_http'] + path, json=body, timeout=t_out) as r:
                if r.status != 200:
                    raise RuntimeError(f'hub HTTP {r.status} on POST {path}')
                return await r.json(content_type=None)

        if shared is not None:
            return await _do_req(shared)
        async with aiohttp.ClientSession(timeout=t_out, trust_env=False) as s:
            return await _do_req(s)

    async def refresh_models(self):
        """Ask the hub for its models; False when it didn't answer (down, or still starting)."""
        try:
            data = await self._hub_http('/kiosk/llm?' + urllib.parse.urlencode({'device': self.cfg['device_id']}))
        except Exception:
            return False
        if not isinstance(data, dict):
            return False
        self.hub_seen = time.monotonic()
        try:
            self._apply_models(data)
        except Exception:
            log.exception('apply_models failed')
            return False
        return True

    def _apply_models(self, data):
        options = [describe(o) for o in data.get('options', [])]
        models = {'current': next((o for o in options if o['entry'] == data.get('selected')), None),
                  'options': options}
        if models != self.models:
            self.models = models
            self.events.publish('model', models)
            if self.hub.connected and self.entry and models['current'] and models['current']['entry'] != self.entry:
                self.entry = models['current']['entry']
                self.events.publish('thread', {'entry': self.entry, 'messages': self.threads.get(self.entry, [])})
            elif not self.entry:
                # also while connected with nothing said yet (e.g. just after an interrupt reconnected)
                self.events.publish('thread', {'entry': self.view_entry(), 'messages': [dict(x) for x in self.threads.get(self.view_entry(), [])]})

    async def set_model(self, kind, vendor, entry=None):
        # entry names the model on the hub
        if self.in_turn():
            # the answer in flight belongs to the old model: stop it rather than file it under the new one
            await self.abort()
        try:
            result = await self._hub_http('/kiosk/llm/use', {'kind': kind, 'vendor': vendor, 'entry': entry,
                                                             'device': self.cfg['device_id']})
        except Exception as e:
            result = {'ok': False, 'error': str(e)}
        if result.get('ok') and 'options' in result:
            self._apply_models(result)   # the hub answers with the new list (an older hub doesn't)
        else:
            await self.refresh_models()
        return {k: v for k, v in result.items() if k not in ('options', 'selected', 'default', 'kind', 'vendor')}

    async def _model_poller(self):
        # often while the hub is down (after a boot the page would show no models for over a minute),
        # then only to notice changes made in the hub's admin page
        clip_waits = {}   # reminder id -> (not before, the wait after that)
        while True:
            up = False
            try:
                up = await self.refresh_models()
                if up and not self.history_loaded:
                    await self.load_history()   # at start, or once the hub is up
                if up:
                    missing_clips = [
                        it for it in self.alarms.active()
                        if it.get('kind') == 'reminder' and not it.get('clip')
                    ]
                    # [Claude r106] words that cannot be synthesised now (the Mac is off, no backup line) were
                    # tried again on every round, day and night: wait longer each time, five minutes at most
                    now = time.monotonic()
                    clip_waits = {it['id']: clip_waits.get(it['id'], (0, MODEL_POLL)) for it in missing_clips}
                    for it in [i for i in missing_clips if now >= clip_waits[i['id']][0]][:2]:
                        wait = clip_waits[it['id']][1]
                        clip_waits[it['id']] = (now + wait, min(wait * 2, 300))
                        await self._make_clip(it)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception('model_poller error')
            await asyncio.sleep(MODEL_POLL if up else MODEL_RETRY)

    # ---- timers ----

    async def _ticker(self):
        last_level = 0.0
        paused_for = None
        while True:
            tw = getattr(self, '_ticker_wake', None)
            if (
                tw is not None
                and self.state == 'idle'
                and not self._muse_call_active()
                and not self.uploading
                and self.deadline is None
                and not self.ring
                and not (self.preview and not self.preview.done())
                and not getattr(self.bt, 'capture', None)
                and self.audio.player.buffered() == 0
            ):
                tw.clear()
                try:
                    async with asyncio.timeout(2.0):
                        await tw.wait()
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(0.1)
            try:
                if self._intercom_active() and self._muse_call_active() and not getattr(self.muse_voice, 'is_stopping_or_inactive', lambda: getattr(self.muse_voice, '_stopping', False))():
                    asyncio.create_task(self.muse_voice.stop(reason='intercom'))
                if (
                    getattr(self.bt, 'capture', None)
                    or self.audio.background._primed
                    or len(self.audio.background._q)
                    or self.state != 'idle'
                    or self._muse_call_active()
                    or self.ring
                ):
                    self.audio.background.target = self.background_target()
                elif self.audio.background.target != 1.0:
                    self.audio.background.target = 1.0
                if self.ring and self.ring is not paused_for:
                    paused_for = self.ring
                    if self.bt.streaming():
                        log.info('alarm: asking the phone to pause')
                        await self.bt.pause()
                now = time.monotonic()
                await self._sync_external_plugins(now)
                self._watch_audio(now)
                if self.uploading and self.audio.mic_level > SPEECH_RMS:
                    self.speech_end = now
                    if self.recognising:   # talking again: the hub listens on
                        self.recognising = False
                        self.set_state(self.state)
                    if self.deadline:   # still talking
                        self.deadline = min(max(self.deadline, now + 2.5), self.listen_since + MAX_LISTEN)
                if self.uploading and self.listen_mode == 'manual' and now > self.listen_since + MAX_LISTEN:
                    # push-to-talk held (or a release lost) for too long: the hub buffers all of it
                    log.info('push-to-talk open for %d s: stopping it', MAX_LISTEN)
                    await self.ptt_stop()
                if self.deadline and now > self.deadline:
                    if self.state == 'listening' and self.uploading:
                        # a hub that sends VAD events has answered everything it heard unless one is pending.
                        # In a follow-up window (heard) only that counts: an older hub would make any noise
                        # after a reply wait 15 s
                        waiting = self.hub_pending or (not self.heard and not self.hub.features.get('vad_end'))
                        if self.speech_end > self.listen_since and waiting:
                            # they did talk; a long sentence takes the hub a while to recognise, so
                            # close the mic but wait for its text before saying "didn't catch that"
                            # (or, in a follow-up window, before going idle: its answer would be lost)
                            self.uploading = False
                            self.awaiting_text = True
                            self.deadline = now + RECOGNITION_WAIT
                            self.set_state('thinking')
                        else:
                            await self.stop_uploading(missed=not self.heard)
                    elif self.state == 'thinking' and not self.uploading:
                        missed, self.awaiting_text = self.awaiting_text and not self.heard, False
                        await self.stop_uploading(missed=missed)
                elif (self.state == 'listening' and not self.uploading and not self.recognising
                      and not self.vad_ended and not self.awaiting_text and not self.ptt_held
                      and not getattr(self, '_verifying_wake', 0)
                      and not self._muse_call_active()):
                    if self.deadline is None:
                        self.deadline = now + 2.0
                    elif now > self.deadline:
                        await self.stop_uploading(missed=not self.heard)
                if (self.state in ('listening', 'speaking') or self._muse_call_active()) and now - last_level >= 0.1:
                    last_level = now
                    self.events.publish('level', {'mic': round(self.audio.mic_level, 4),
                                                  'out': round(self.audio.player.level, 4)})
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception('ticker error')


def dumps(data):
    return json.dumps(data, ensure_ascii=False)
