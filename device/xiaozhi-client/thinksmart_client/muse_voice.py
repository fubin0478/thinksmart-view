"""Realtime full-duplex VoiceCall bridge between thinksmart-client Audio/AEC and thinksmart-muse-voice."""
from __future__ import annotations

from array import array
import asyncio
from collections import deque
import contextlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import struct
import time

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]

try:
    import soxr
except ImportError:
    soxr = None  # type: ignore[assignment]

try:
    import aiohttp
except ImportError:
    aiohttp = None  # type: ignore[assignment]

from . import muse_api, plugins

log = logging.getLogger(__name__)

DEFAULT_VOICE_SOCK = '/run/user/1000/thinksmart-muse-voice.sock'
MIC_SAMPLE_RATE = 16000
VOICE_SAMPLE_RATE = 24000
OUT_SAMPLE_RATE = 48000
VOICE_FRAME_SAMPLES = 960       # 40 ms @ 24 kHz
VOICE_FRAME_BYTES = 1920        # 960 * 2 bytes (PCM16LE mono)
MIC_VOICE_RMS = 0.01            # mic block RMS above this counts as the child speaking

FRAME_HDR = struct.Struct('!BI')
FRAME_MIC = 0x01
FRAME_SPK = 0x02
FRAME_FLUSH = 0x03
FRAME_CTRL = 0x04
MAX_FRAME_BYTES = 262144
MAX_LIVE_TEXT_CHARS = 2000
WORKER_CONNECT_TIMEOUT_S = 15.0
# [Claude r141] a call that ended by itself used to just go quiet: say why
ENDED_TEXT = {
    'overall_timeout': '通话满 {minutes} 分钟，已自动挂断。想接着聊，再打一次',
    'idle_timeout': '一直没人说话，Muse 通话已挂断',
    'no_speech': '一直没人说话，Muse 通话已挂断',
    'remote_end': 'Muse 那边结束了通话',
    'remote_stop': 'Muse 那边结束了通话',
    'transport_closed': '通话断开了。想接着聊，再打一次',
}
AUTH_TIMEOUT_S = 5.0


_CJK_RE = re.compile(r'[\u4e00-\u9fff]')


def _zh_call_error(raw: object) -> str:
    """Claude r70: the worker maps known failures to Chinese; anything else it passes is technical text
    (e.g. an English exception) that must not reach the screen as is."""
    msg = str(raw or '').strip()[:200]
    if msg and _CJK_RE.search(msg):
        return msg
    low = msg.lower()
    if 'ready' in low or 'transport' in low or 'noise' in low or 'connect' in low or 'timeout' in low or 'timed out' in low:
        return muse_api.CLOUD_AWAY_TEXT
    return 'Muse 语音通话连接异常，请稍后再试'


def pack_frame(kind: int, payload: bytes = b'') -> bytes:
    if len(payload) > MAX_FRAME_BYTES:
        raise ValueError(f'frame payload too large: {len(payload)}')
    return FRAME_HDR.pack(kind & 0xFF, len(payload)) + payload


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
    try:
        hdr = await reader.readexactly(FRAME_HDR.size)
    except (asyncio.IncompleteReadError, EOFError, ConnectionResetError, BrokenPipeError, OSError):
        return None
    kind, length = FRAME_HDR.unpack(hdr)
    if length > MAX_FRAME_BYTES:
        raise ValueError(f'oversized frame: {length}')
    if length == 0:
        return kind, b''
    try:
        payload = await reader.readexactly(length)
    except (asyncio.IncompleteReadError, EOFError, ConnectionResetError, BrokenPipeError, OSError):
        return None
    return kind, payload


class _AudioConverter:
    """Bi-directional resampler: 16k f32 -> 24k pcm16le, and 24k pcm16le -> 48k f32 stereo."""

    @staticmethod
    def _make_soxr(in_rate: int, out_rate: int):
        try:
            return soxr.ResampleStream(in_rate, out_rate, 1, dtype='float32', quality='MQ')
        except TypeError:
            return soxr.ResampleStream(in_rate, out_rate, 1, dtype='float32')

    def __init__(self) -> None:
        self._use_soxr = bool(np is not None and soxr is not None)
        self._up = self._make_soxr(MIC_SAMPLE_RATE, VOICE_SAMPLE_RATE) if self._use_soxr else None
        self._down = self._make_soxr(VOICE_SAMPLE_RATE, OUT_SAMPLE_RATE) if self._use_soxr else None
        self._up_buf = bytearray()
        self._down_rem = b''

    def reset_uplink(self) -> None:
        self._up_buf.clear()
        if self._use_soxr:
            self._up = self._make_soxr(MIC_SAMPLE_RATE, VOICE_SAMPLE_RATE)

    def reset_downlink(self) -> None:
        self._down_rem = b''
        if self._use_soxr:
            self._down = self._make_soxr(VOICE_SAMPLE_RATE, OUT_SAMPLE_RATE)

    def feed_mic_16k(self, block) -> list[bytes]:
        if self._up is not None and np is not None:
            arr = np.asarray(block, dtype=np.float32).reshape(-1)
            if len(arr) == 0:
                return []
            resampled = self._up.resample_chunk(arr)
            if len(resampled) == 0:
                return []
            scaled = np.clip(resampled * 32767.0, -32768.0, 32767.0).astype('<i2')
            self._up_buf.extend(scaled.tobytes())
        else:
            # Lightweight fallback for environments without numpy/soxr (tests)
            samples = [float(x) for x in block]
            if not samples:
                return []
            out_n = max(1, (len(samples) * VOICE_SAMPLE_RATE) // MIC_SAMPLE_RATE)
            pcm_arr = array('h')
            last_i = len(samples) - 1
            for i in range(out_n):
                pos = (i * len(samples)) / out_n
                idx = min(last_i, int(pos))
                frac = pos - idx
                s0 = samples[idx]
                s1 = samples[min(last_i, idx + 1)]
                val = s0 + (s1 - s0) * frac
                iv = max(-32768, min(32767, int(round(val * 32767.0))))
                pcm_arr.append(iv)
            self._up_buf.extend(pcm_arr.tobytes())

        frames: list[bytes] = []
        while len(self._up_buf) >= VOICE_FRAME_BYTES:
            frames.append(bytes(self._up_buf[:VOICE_FRAME_BYTES]))
            del self._up_buf[:VOICE_FRAME_BYTES]
        return frames

    def decode_spk_24k_to_48k_stereo(self, pcm: bytes):
        buf = (self._down_rem + pcm) if self._down_rem else pcm
        usable = len(buf) - (len(buf) % 2)
        self._down_rem = bytes(buf[usable:]) if usable < len(buf) else b''
        if usable <= 0:
            return None
        view = buf[:usable]
        if self._down is not None and np is not None:
            f24 = np.frombuffer(view, dtype='<i2').astype(np.float32) * (1.0 / 32768.0)
            f48 = self._down.resample_chunk(f24)
            if len(f48) == 0:
                return None
            out = np.empty((len(f48), 2), dtype=np.float32)
            out[:, 0] = f48
            out[:, 1] = f48
            return out

        pcm_arr = array('h')
        pcm_arr.frombytes(view)
        if not pcm_arr:
            return None
        stereo = []
        for s in pcm_arr:
            v = s / 32768.0
            stereo.append((v, v))
            stereo.append((v, v))
        if np is not None:
            return np.asarray(stereo, dtype=np.float32)
        return stereo


class MuseVoiceManager:
    """Owns the active Muse VoiceCall session, Unix socket server, and audio routing."""

    def __init__(
        self,
        client,
        *,
        sock_path: str | Path | None = None,
        ctl_sock: str | None = None,
        allow_self_uid: bool = False,
    ) -> None:
        self.client = client
        self._sock_override = Path(sock_path) if sock_path else None
        self._ctl_override = str(ctl_sock) if ctl_sock else None
        self._allow_self_uid = bool(allow_self_uid)

        self._op_lock: asyncio.Lock | None = None
        self._op_lock_loop: asyncio.AbstractEventLoop | None = None
        self._write_lock: asyncio.Lock | None = None
        self._write_lock_loop: asyncio.AbstractEventLoop | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._state = 'idle'
        self._started_at = 0
        self._connected_at = 0
        self._live_text = ''
        self._user_live_text = ''
        self._active_user_item_id = ''
        self._error = ''
        self._error_at = 0.0
        self._reason = ''
        self._call_gen = 0

        self._token = ''
        self._muted = False
        self._uplink_paused = False
        self._working = False
        self._active_resp_id = ''
        self._last_spk_at = 0.0
        self._last_voice_at = 0.0
        self._interject_q: deque[str] = deque()
        self._interject_task: asyncio.Task | None = None
        self._interject_playing = False
        self._ctl_started = False
        self._stopping = False
        self._server: asyncio.AbstractServer | None = None
        self._worker_writer: asyncio.StreamWriter | None = None
        self._worker_connected: asyncio.Event | None = None
        self._connect_watch_task: asyncio.Task | None = None
        self._drain_task: asyncio.Task | None = None
        self._session_task: asyncio.Task | None = None
        self._mic_q: asyncio.Queue[bytes] | None = None
        self._conv: _AudioConverter | None = None
        self._committed_resps: dict[str, None] = {}
        self._committed_user_items: dict[str, str] = {}
        self._active_sock_path: Path | None = None
        self._auth_tasks: set[asyncio.Task] = set()
        self._inbox_tasks: set[asyncio.Task] = set()
        self._inbox_serial_lock: asyncio.Lock | None = None
        self._inbox_serial_loop: asyncio.AbstractEventLoop | None = None
        self._mute_blk_acc = 0
        self._barge_suppress_until = 0.0

    def _get_op_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._op_lock is None or self._op_lock_loop is not loop:
            self._op_lock = asyncio.Lock()
            self._op_lock_loop = loop
        return self._op_lock

    def _get_write_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._write_lock is None or self._write_lock_loop is not loop:
            self._write_lock = asyncio.Lock()
            self._write_lock_loop = loop
        return self._write_lock

    async def _write_frame(self, writer: asyncio.StreamWriter, data: bytes, timeout: float = 1.0) -> bool:
        async with self._get_write_lock():
            if writer.is_closing():
                return False
            try:
                writer.write(data)
                await asyncio.wait_for(writer.drain(), timeout=timeout)
                return True
            except (OSError, asyncio.TimeoutError, AssertionError, RuntimeError):
                return False

    def _get_inbox_serial_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._inbox_serial_lock is None or self._inbox_serial_loop is not loop:
            self._inbox_serial_lock = asyncio.Lock()
            self._inbox_serial_loop = loop
        return self._inbox_serial_lock

    def _enqueue_inbox_write(self, entry: dict, *, upsert_msg: bool = False) -> None:
        fn = muse_api.upsert_inbox_message if upsert_msg else muse_api.append_inbox
        lock = self._get_inbox_serial_lock()

        async def _write() -> None:
            async with lock:
                await asyncio.to_thread(fn, entry)

        itask = asyncio.create_task(_write())
        self._inbox_tasks.add(itask)
        itask.add_done_callback(lambda t: (self._inbox_tasks.discard(t), t.exception() if not t.cancelled() else None))

    def voice_sock_path(self) -> Path:
        if self._sock_override is not None:
            return self._sock_override
        raw = (os.environ.get('THINKSMART_MUSE_VOICE_SOCK') or DEFAULT_VOICE_SOCK).strip()
        return Path(raw or DEFAULT_VOICE_SOCK)

    def _ctl_sock_path(self) -> str:
        if self._ctl_override:
            return self._ctl_override
        return muse_api.ctl_sock_path()

    @property
    def active(self) -> bool:
        return self._state in ('connecting', 'listening', 'thinking', 'speaking')

    def is_stopping_or_inactive(self) -> bool:
        return bool(self._stopping or not self.active)

    def snapshot(self) -> dict[str, object]:
        now_m = time.monotonic()
        err = self._error
        if not self.active and err and self._error_at and (now_m - self._error_at > 15.0):
            err = ''
            self._error = ''
        dur = 0
        if self.active and self._connected_at > 0:
            dur = max(0, int(time.time()) - self._connected_at)
        return {
            'active': self.active,
            'state': self._state,
            'muted': bool(self._muted),
            'started_at': self._started_at,
            'connected_at': self._connected_at,
            'duration_s': dur,
            'live_text': self._live_text,
            'user_live_text': self._user_live_text,
            'error': err,
            'reason': self._reason,
            'interject_pending': len(self._interject_q),
            'interject_playing': bool(self._interject_playing),
        }

    def _cancel_drain(self) -> None:
        if self._drain_task is not None and not self._drain_task.done():
            self._drain_task.cancel()
        self._drain_task = None

    def _drain_mic_q(self) -> None:
        if self._mic_q is not None:
            while not self._mic_q.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    self._mic_q.get_nowait()

    @staticmethod
    def _mic_block_rms(block) -> float:
        try:
            if np is not None:
                arr = np.asarray(block, dtype=np.float32).reshape(-1)
                if arr.size == 0:
                    return 0.0
                return float(np.sqrt(np.mean(arr * arr)))
            vals = [float(x) for x in block]
            if not vals:
                return 0.0
            return math.sqrt(sum(v * v for v in vals) / len(vals))
        except Exception:
            return 0.0

    def on_mic_block(self, block) -> None:
        if (not self.active or self._stopping or self._state == 'connecting' or self._uplink_paused
                or self._interject_playing):
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        copied = block.copy() if hasattr(block, 'copy') else list(block)
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._enqueue_mic_block, copied)

    def _enqueue_mic_block(self, block) -> None:
        if (
            not self.active
            or self._stopping
            or self._state == 'connecting'
            or self._uplink_paused
            or self._interject_playing
            or self._conv is None
            or self._mic_q is None
        ):
            return
        try:
            if self._muted:
                self._mute_blk_acc += max(1, len(block))
                frames: list[bytes] = []
                silence = b'\x00' * VOICE_FRAME_BYTES
                while self._mute_blk_acc >= 640:
                    self._mute_blk_acc -= 640
                    frames.append(silence)
            else:
                self._mute_blk_acc = 0
                if self._mic_block_rms(block) >= MIC_VOICE_RMS:
                    self._last_voice_at = time.monotonic()
                frames = self._conv.feed_mic_16k(block)
        except Exception:
            log.debug('muse_voice mic resample failed', exc_info=True)
            return
        for frame in frames:
            if self._mic_q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    self._mic_q.get_nowait()
            self._mic_q.put_nowait(frame)

    async def _pause_qqmusic_if_playing(self) -> None:
        if aiohttp is None:
            return
        try:
            t_out = aiohttp.ClientTimeout(total=0.8)
            shared = getattr(self.client, '_get_http_sess', None)
            sess = shared() if callable(shared) else None
            own_sess = sess is None
            if own_sess:
                sess = aiohttp.ClientSession(timeout=t_out)
            try:
                async with sess.get('http://127.0.0.1:8091/api/music/status', timeout=t_out) as r:
                    if r.status != 200:
                        return
                    st = await r.json()
                if isinstance(st, dict) and st.get('playing'):
                    async with sess.post(
                        'http://127.0.0.1:8091/api/music/control',
                        json={'action': 'pause'},
                        timeout=t_out,
                    ) as r2:
                        await r2.read()
            finally:
                if own_sess:
                    await sess.close()
        except Exception:
            pass

    def _verify_peer_cred(self, writer: asyncio.StreamWriter) -> bool:
        sock = writer.get_extra_info('socket')
        if sock is None:
            return False
        if not hasattr(socket, 'SO_PEERCRED'):
            return self._allow_self_uid or (hasattr(os, 'geteuid') and os.geteuid() == 0)
        try:
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
            _pid, uid, _gid = struct.unpack('3i', creds)
        except OSError:
            return False
        if uid == 0:
            return True
        if self._allow_self_uid and uid == os.getuid():
            return True
        log.warning('muse_voice rejected unauthorized peer uid=%s', uid)
        return False

    def _prepare_sock_file(self, sock_p: Path) -> None:
        if sock_p.parent.is_symlink() or sock_p.is_symlink():
            raise OSError(f'refusing symlink voice socket path: {sock_p}')
        sock_p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if sock_p.parent.is_symlink() or sock_p.is_symlink():
            raise OSError(f'refusing symlink voice socket path: {sock_p}')
        with contextlib.suppress(FileNotFoundError):
            st = os.lstat(sock_p)
            if stat.S_ISLNK(st.st_mode):
                raise OSError(f'refusing symlink voice socket path: {sock_p}')
            os.unlink(sock_p)

    def _set_client_state(self, state: str, *, error: str = '', reason: str = '') -> None:
        self._state = state
        if error:
            self._error = str(error)[:200]
            self._error_at = time.monotonic()
        if reason:
            self._reason = str(reason)[:64]

        c = self.client
        if state == 'idle':
            c._active_route = 'default'
            if callable(getattr(c, 'set_state', None)):
                c.set_state('idle')
        else:
            c._active_route = 'muse'
            if callable(getattr(c, 'set_state', None)):
                c.set_state(state)
        bg = getattr(getattr(c, 'audio', None), 'background', None)
        if bg is not None and callable(getattr(c, 'background_target', None)):
            bg.target = c.background_target()
        if state == 'idle' and error and hasattr(c, 'events') and c.events is not None:
            c.events.publish('toast', {'kind': 'error', 'text': error})

    def _cleanup_transport(self, sock_p: Path | None = None) -> None:
        self._cancel_drain()
        cur_t = None
        with contextlib.suppress(RuntimeError):
            cur_t = asyncio.current_task()
        if self._connect_watch_task is not None and not self._connect_watch_task.done() and self._connect_watch_task is not cur_t:
            self._connect_watch_task.cancel()
        self._connect_watch_task = None
        for at in list(self._auth_tasks):
            if at is not cur_t and not at.done():
                at.cancel()
        self._auth_tasks.clear()
        if self._server is not None:
            with contextlib.suppress(Exception):
                self._server.close()
            self._server = None
        if self._worker_writer is not None:
            with contextlib.suppress(OSError):
                self._worker_writer.close()
            self._worker_writer = None
        target = sock_p or self._active_sock_path
        if target is not None:
            with contextlib.suppress(OSError):
                if not target.is_symlink():
                    target.unlink()
        self._active_sock_path = None
        audio = getattr(self.client, 'audio', None)
        player = getattr(audio, 'player', None)
        if player is not None and callable(getattr(player, 'trim', None)):
            player.trim(0)
        self._mic_q = None
        self._conv = None
        self._token = ''
        self._muted = False
        self._uplink_paused = False
        self._working = False
        self._active_resp_id = ''
        self._active_user_item_id = ''
        self._last_spk_at = 0.0
        self._barge_suppress_until = 0.0
        self._mute_blk_acc = 0

    async def start(self) -> tuple[int, dict]:
        async with self._get_op_lock():
            if not plugins.is_plugin_enabled('muse'):
                return 409, {'ok': False, 'error': 'Muse 插件未开启，请先在「设置 → 插件」中开启', 'disabled': True}
            c = self.client
            intercom_fn = getattr(c, '_intercom_active', None)
            if callable(intercom_fn) and intercom_fn():
                return 409, {'ok': False, 'error': '当前正在其他通话中，请挂断后再试', 'intercom': True}
            if getattr(c, 'ring', None):
                return 409, {'ok': False, 'error': '正在响铃中，请先关闭闹钟再发起语音通话'}
            if not bool(getattr(getattr(c, 'keys', None), 'mic_on', True)):
                if callable(getattr(c, 'mic_off_toast', None)):
                    c.mic_off_toast()
                return 409, {'ok': False, 'error': '麦克风已关，拨回机身上的麦克风开关再通话', 'mic_on': False}
            if self.active:
                return 200, {'ok': True, 'already_active': True, 'voice_call': self.snapshot()}

            if hasattr(c, '_cancel_wake_test'):
                c._cancel_wake_test('muse_voice_call')
            c.ptt_held = False
            c.backlog = None
            in_turn_fn = getattr(c, 'in_turn', None)
            if (callable(in_turn_fn) and in_turn_fn()) or getattr(c, 'uploading', False):
                if callable(getattr(c, 'abort', None)):
                    with contextlib.suppress(Exception):
                        await c.abort('muse_voice_call')
            hub = getattr(c, 'hub', None)
            if hub is not None and getattr(hub, 'connected', False) and callable(getattr(hub, 'close', None)):
                c._silent_close = True
                with contextlib.suppress(Exception):
                    await hub.close()
            if hasattr(c, '_reply_gen'):
                c._reply_gen = int(getattr(c, '_reply_gen', 0) or 0) + 1
            if hasattr(c, '_user_gen'):
                c._user_gen = int(getattr(c, '_user_gen', 0) or 0) + 1
            c.uploading = False
            c.vad_ended = c.recognising = c.awaiting_text = c.hub_pending = False
            c.deadline = None
            if getattr(c, 'preview', None) and callable(getattr(c, '_stop_preview', None)):
                with contextlib.suppress(Exception):
                    await c._stop_preview()
            if callable(getattr(c, '_stop_broadcast', None)):
                with contextlib.suppress(Exception):
                    await c._stop_broadcast()
            cancel_say = getattr(c, 'cancel_internal_say', None)
            if callable(cancel_say):
                for tag in muse_api.MUSE_TTS_TAGS:
                    with contextlib.suppress(Exception):
                        cancel_say(tag)
            audio = getattr(c, 'audio', None)
            player = getattr(audio, 'player', None)
            if player is not None and callable(getattr(player, 'trim', None)):
                player.trim(0)

            await self._pause_qqmusic_if_playing()

            # Re-verify guards after pre-call awaits in case state changed mid-setup.
            if not plugins.is_plugin_enabled('muse'):
                return 409, {'ok': False, 'error': 'Muse 插件未开启，请先在「设置 → 插件」中开启', 'disabled': True}
            if callable(intercom_fn) and intercom_fn():
                return 409, {'ok': False, 'error': '当前正在其他通话中，请挂断后再试', 'intercom': True}
            if getattr(c, 'ring', None):
                return 409, {'ok': False, 'error': '正在响铃中，请先关闭闹钟再发起语音通话'}
            if not bool(getattr(getattr(c, 'keys', None), 'mic_on', True)):
                if callable(getattr(c, 'mic_off_toast', None)):
                    c.mic_off_toast()
                return 409, {'ok': False, 'error': '麦克风已关，拨回机身上的麦克风开关再通话', 'mic_on': False}
            if self.active:
                return 200, {'ok': True, 'already_active': True, 'voice_call': self.snapshot()}

            sock_p = self.voice_sock_path()
            try:
                self._prepare_sock_file(sock_p)
            except OSError as exc:
                return 500, {'ok': False, 'error': f'准备语音通话通道失败: {exc}'}

            self._loop = asyncio.get_running_loop()
            self._call_gen += 1
            gen = self._call_gen
            self._stopping = False
            self._muted = False
            self._uplink_paused = False
            self._working = False
            self._active_resp_id = ''
            self._last_spk_at = 0.0
            self._barge_suppress_until = 0.0
            self._mute_blk_acc = 0
            self._cancel_drain()
            self._ctl_started = False
            self._token = secrets.token_hex(16)
            self._started_at = int(time.time())
            self._connected_at = 0
            self._live_text = ''
            self._user_live_text = ''
            self._active_user_item_id = ''
            self._error = ''
            self._error_at = 0.0
            self._reason = ''
            self._interject_playing = False
            self._interject_q.clear()
            self._interject_task = None
            self._committed_resps.clear()
            self._committed_user_items.clear()
            if hasattr(c, '_muse_live_stt'):
                c._muse_live_stt = ''
                c._muse_live_stt_at = 0.0
            self._conv = _AudioConverter()
            self._mic_q = asyncio.Queue(maxsize=32)
            self._worker_connected = asyncio.Event()
            self._active_sock_path = sock_p

            if not hasattr(asyncio, 'start_unix_server'):
                self._cleanup_transport(sock_p)
                self._set_client_state('idle')
                return 501, {'ok': False, 'error': '当前系统不支持 Unix Socket 语音通话'}

            def _on_conn(r, w):
                t = asyncio.create_task(self._handle_worker_conn(r, w, gen))
                self._auth_tasks.add(t)
                t.add_done_callback(lambda done_t: (self._auth_tasks.discard(done_t), done_t.exception() if not done_t.cancelled() else None))

            try:
                self._server = await asyncio.start_unix_server(
                    _on_conn,
                    path=str(sock_p),
                )
                with contextlib.suppress(OSError):
                    os.chmod(sock_p, 0o600)
            except OSError as exc:
                self._cleanup_transport(sock_p)
                self._set_client_state('idle')
                return 500, {'ok': False, 'error': f'启动语音接收通道失败: {exc}'}

            self._set_client_state('connecting')
            tw = getattr(c, '_ticker_wake', None)
            if tw is not None:
                tw.set()

            ctl_p = self._ctl_sock_path()
            try:
                resp = await asyncio.to_thread(
                    muse_api._unix_ndjson_request,
                    ctl_p,
                    {'cmd': 'voice-start', 'body': {'sock': str(sock_p), 'token': self._token}},
                    20.0,
                )
            except (OSError, ValueError, TimeoutError) as exc:
                self._call_gen += 1
                if self._session_task is not None and not self._session_task.done():
                    self._session_task.cancel()
                self._session_task = None
                self._cleanup_transport(sock_p)
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        muse_api._unix_ndjson_request,
                        ctl_p,
                        {'cmd': 'voice-stop', 'body': {}},
                        5.0,
                    )
                self._set_client_state('idle', error='无法连接 Muse 控制服务，请稍后重试')
                return 502, {'ok': False, 'error': f'启动 Muse 语音通话失败: {exc}', 'voice_call': self.snapshot()}

            if not isinstance(resp, dict) or not resp.get('ok'):
                err = str((resp or {}).get('error') or '启动 Muse 语音通话失败')[:180]
                status_code = 409 if (resp or {}).get('disabled') else (400 if (resp or {}).get('bad_request') else 502)
                self._call_gen += 1
                if self._session_task is not None and not self._session_task.done():
                    self._session_task.cancel()
                self._session_task = None
                self._cleanup_transport(sock_p)
                self._set_client_state('idle', error=err)
                return status_code, {'ok': False, 'error': err, 'voice_call': self.snapshot()}

            self._ctl_started = True
            self._connect_watch_task = asyncio.create_task(self._watch_connect(gen))
            return 200, {'ok': True, 'voice_call': self.snapshot()}

    async def set_muted(self, muted: bool) -> tuple[int, dict]:
        async with self._get_op_lock():
            if not self.active:
                return 409, {'ok': False, 'error': '当前不在 Muse 语音通话中', 'inactive': True}
            self._muted = bool(muted)
            if self._muted:
                if self._conv is not None:
                    self._conv.reset_uplink()
                self._drain_mic_q()
            c = self.client
            if hasattr(c, 'events') and c.events is not None and callable(getattr(c, 'status', None)):
                c.events.publish('state', c.status())
            return 200, {'ok': True, 'muted': self._muted, 'voice_call': self.snapshot()}

    async def barge_in(self) -> tuple[int, dict]:
        async with self._get_op_lock():
            if not self.active:
                return 409, {'ok': False, 'error': '当前不在 Muse 语音通话中', 'inactive': True}
            self._cancel_drain()
            if self._conv is not None:
                self._conv.reset_downlink()
            player = getattr(getattr(self.client, 'audio', None), 'player', None)
            if player is not None and callable(getattr(player, 'trim', None)):
                player.trim(0)
            self._live_text = ''
            self._barge_suppress_until = time.monotonic() + 1.5
            wr = self._worker_writer
            if wr is not None:
                await self._write_frame(wr, pack_frame(FRAME_CTRL, json.dumps({'type': 'barge_in'}).encode('utf-8')))
            if self._state in ('speaking', 'thinking'):
                self._set_client_state('listening')
            return 200, {'ok': True, 'voice_call': self.snapshot()}

    async def speak_interject(self, text: str) -> bool:
        """Speak a short line into the active call (card-action / report replies).

        Queued and spoken at the next natural pause: call in listening state, downlink drained and
        the child quiet for ~0.35 s. If Muse is mid-answer, that response is interrupted first
        (barge_in). The microphone is muted to Muse while the clip plays so our own voice is not
        taken as the child speaking.
        """
        if not self.active or self._stopping or self._state == 'connecting':
            return False
        spoken = muse_api.clean_for_tts(str(text or ''), max_chars=muse_api.MAX_SPEAK_CHARS)
        if not spoken:
            return False
        q = self._interject_q
        while len(q) >= 4:
            q.popleft()
        q.append(spoken)
        if self._interject_task is None or self._interject_task.done():
            self._interject_task = asyncio.create_task(self._interject_loop(self._call_gen))
        log.info('muse call interject queued (%d chars, pending=%d)', len(spoken), len(q))
        return True

    async def _wait_interject_slot(self, gen: int, *, max_wait: float = 20.0) -> bool:
        player = getattr(getattr(self.client, 'audio', None), 'player', None)
        buffered_fn = getattr(player, 'buffered', None)
        started = time.monotonic()
        interrupted = False
        while gen == self._call_gen and self.active and not self._stopping:
            now = time.monotonic()
            state = self._state
            buf = float(buffered_fn() or 0.0) if callable(buffered_fn) else 0.0
            quiet = now - self._last_voice_at
            if state == 'listening' and not self._working and buf <= 0.05 and quiet >= 0.35:
                return True
            if state in ('speaking', 'thinking') and not interrupted and now - started >= 0.6:
                with contextlib.suppress(Exception):
                    await self.barge_in()
                interrupted = True
                continue
            if now - started >= max_wait:
                return state == 'listening' and not self._working
            await asyncio.sleep(0.05)
        return False

    async def _interject_loop(self, gen: int) -> None:
        client = self.client
        player = getattr(getattr(client, 'audio', None), 'player', None)
        try:
            while gen == self._call_gen and self.active and not self._stopping and self._interject_q:
                if player is None or not callable(getattr(player, 'push', None)):
                    return
                if not await self._wait_interject_slot(gen):
                    return
                text = self._interject_q.popleft()
                speech_fn = getattr(client, '_speech', None)
                clip_fn = getattr(client, '_clip_sound', None)
                clips = []
                try:
                    raw = await speech_fn(text) if callable(speech_fn) else None
                    if raw and callable(clip_fn):
                        clips = await asyncio.to_thread(clip_fn, raw)
                except Exception as exc:
                    log.warning('muse call interject tts failed: %s', exc)
                    clips = []
                if not clips or np is None:
                    continue
                stereo = np.concatenate(clips)
                if len(stereo) == 0:
                    continue
                self._interject_playing = True
                self._drain_mic_q()
                self._last_voice_at = time.monotonic()
                self._last_spk_at = self._last_voice_at
                dur = len(stereo) / float(OUT_SAMPLE_RATE)
                try:
                    player.push(stereo)
                    end = time.monotonic() + max(0.4, dur) + 0.15
                    while time.monotonic() < end and gen == self._call_gen and self.active and not self._stopping:
                        self._last_voice_at = time.monotonic()
                        await asyncio.sleep(0.05)
                finally:
                    self._interject_playing = False
                log.info('muse call interject spoken (%.1fs, pending=%d)', dur, len(self._interject_q))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning('muse call interject failed: %s', exc)
        finally:
            self._interject_playing = False

    async def _watch_connect(self, gen: int) -> None:
        conn_ev = self._worker_connected
        if conn_ev is None:
            return
        try:
            await asyncio.wait_for(conn_ev.wait(), timeout=WORKER_CONNECT_TIMEOUT_S)
        except asyncio.TimeoutError:
            if gen == self._call_gen and self.active and not self._stopping:
                await self._abort_from_worker(gen, error='Muse 语音通话进程启动超时', reason='connect_timeout')
            return
        except asyncio.CancelledError:
            raise
        # Guard against hung cloud VM / Noise / realtime handshake after local socket authenticates
        cloud_deadline = time.monotonic() + 75.0
        try:
            while time.monotonic() < cloud_deadline:
                if gen != self._call_gen or not self.active or self._stopping or self._connected_at > 0:
                    return
                await asyncio.sleep(0.5)
            if gen == self._call_gen and self.active and not self._stopping and self._connected_at == 0:
                await self._abort_from_worker(gen, error='连接 Muse 云端语音超时，请检查网络或代理后重试', reason='cloud_timeout')
        except asyncio.CancelledError:
            raise

    async def _handle_worker_conn(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        gen: int,
    ) -> None:
        if gen != self._call_gen or not self.active:
            with contextlib.suppress(OSError):
                writer.close()
            return
        if not self._verify_peer_cred(writer):
            with contextlib.suppress(OSError):
                writer.close()
            return

        # Close listening socket once our legitimate worker connects (no second worker accepted).
        if self._worker_writer is not None:
            with contextlib.suppress(OSError):
                writer.close()
            return

        try:
            auth_frame = await asyncio.wait_for(read_frame(reader), timeout=AUTH_TIMEOUT_S)
        except (asyncio.TimeoutError, ValueError, OSError):
            with contextlib.suppress(OSError):
                writer.close()
            return

        if not auth_frame or auth_frame[0] != FRAME_CTRL:
            with contextlib.suppress(OSError):
                writer.close()
            return
        if gen != self._call_gen or self._stopping or not self.active or self._worker_writer is not None:
            with contextlib.suppress(OSError):
                writer.close()
            return
        try:
            auth_msg = json.loads(auth_frame[1].decode('utf-8', errors='replace'))
        except ValueError:
            with contextlib.suppress(OSError):
                writer.close()
            return
        tok = str(auth_msg.get('token') or '') if isinstance(auth_msg, dict) else ''
        if auth_msg.get('type') != 'auth' or not self._token or not hmac.compare_digest(tok, self._token):
            log.warning('muse_voice rejected invalid auth token')
            with contextlib.suppress(OSError):
                writer.close()
            return

        self._worker_writer = writer
        if self._server is not None:
            with contextlib.suppress(Exception):
                self._server.close()
            self._server = None
        if self._active_sock_path is not None:
            with contextlib.suppress(OSError):
                if not self._active_sock_path.is_symlink():
                    self._active_sock_path.unlink()
            self._active_sock_path = None
        if self._worker_connected is not None:
            self._worker_connected.set()

        uplink_task = asyncio.create_task(self._pump_uplink(writer, gen))
        downlink_task = asyncio.create_task(self._pump_downlink(reader, gen))

        async def _run_duplex() -> None:
            while not downlink_task.done():
                done, _pending = await asyncio.wait(
                    {uplink_task, downlink_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in done:
                    if not t.cancelled():
                        exc = t.exception()
                        if exc is not None:
                            log.debug('muse_voice duplex task ended: %s', exc)
                if uplink_task in done and not downlink_task.done():
                    if self._uplink_paused or self._stopping:
                        with contextlib.suppress(BaseException):
                            await downlink_task
                    else:
                        with contextlib.suppress(BaseException):
                            await asyncio.wait_for(asyncio.shield(downlink_task), timeout=0.8)
                break
            for t in (uplink_task, downlink_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(uplink_task, downlink_task, return_exceptions=True)

        self._session_task = asyncio.create_task(_run_duplex())
        try:
            await self._session_task
        except asyncio.CancelledError:
            for t in (uplink_task, downlink_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(uplink_task, downlink_task, return_exceptions=True)
            raise
        finally:
            if gen == self._call_gen and not self._stopping and self.active:
                await self._abort_from_worker(gen, error=self._error, reason=self._reason or 'ended')

    async def _pump_uplink(self, writer: asyncio.StreamWriter, gen: int) -> None:
        mic_q = self._mic_q
        if mic_q is None:
            return
        try:
            while gen == self._call_gen and self.active and not self._stopping and not self._uplink_paused:
                frame = await mic_q.get()
                if gen != self._call_gen or not self.active or self._stopping or self._uplink_paused:
                    break
                if not await self._write_frame(writer, pack_frame(FRAME_MIC, frame)):
                    break
        except asyncio.CancelledError:
            return

    async def _pump_downlink(self, reader: asyncio.StreamReader, gen: int) -> None:
        audio = getattr(self.client, 'audio', None)
        player = getattr(audio, 'player', None)
        try:
            while gen == self._call_gen and self.active:
                frame = await read_frame(reader)
                if frame is None:
                    break
                kind, payload = frame
                if kind == FRAME_SPK:
                    if time.monotonic() < getattr(self, '_barge_suppress_until', 0.0):
                        continue
                    self._cancel_drain()
                    self._last_spk_at = time.monotonic()
                    if self._conv is not None and player is not None and callable(getattr(player, 'push', None)):
                        stereo = self._conv.decode_spk_24k_to_48k_stereo(payload)
                        if stereo is not None and len(stereo) > 0:
                            player.push(stereo)
                    if not self._stopping and self._state in ('listening', 'thinking'):
                        self._set_client_state('speaking')
                elif kind == FRAME_FLUSH:
                    self._cancel_drain()
                    if self._conv is not None:
                        self._conv.reset_downlink()
                    self._live_text = ''
                    if player is not None and callable(getattr(player, 'trim', None)):
                        player.trim(0)
                    if not self._stopping and self._state == 'speaking':
                        self._set_client_state('listening')
                elif kind == FRAME_CTRL:
                    try:
                        msg = json.loads(payload.decode('utf-8', errors='replace'))
                    except ValueError:
                        continue
                    if isinstance(msg, dict):
                        await self._handle_ctrl_event(msg, gen)
                        if msg.get('type') == 'state' and msg.get('state') in ('ended', 'error'):
                            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug('muse_voice downlink ended: %s', exc)

    async def _drain_to_listening(self, gen: int, response_id: str) -> None:
        player = getattr(getattr(self.client, 'audio', None), 'player', None)
        buffered_fn = getattr(player, 'buffered', None)
        deadline = time.monotonic() + 12.0
        try:
            while time.monotonic() < deadline:
                if gen != self._call_gen or not self.active or self._stopping:
                    return
                buf_s = float(buffered_fn() or 0.0) if callable(buffered_fn) else 0.0
                quiet_s = time.monotonic() - self._last_spk_at
                if buf_s <= 0.05 and (self._state == 'thinking' or quiet_s >= 0.18):
                    break
                await asyncio.sleep(0.06)
        except asyncio.CancelledError:
            raise
        if (
            gen == self._call_gen
            and self.active
            and not self._stopping
            and self._state in ('speaking', 'thinking')
            and not self._working
            and (not self._active_resp_id or not response_id or response_id == self._active_resp_id)
        ):
            self._active_resp_id = ''
            self._set_client_state('listening')

    async def _handle_ctrl_event(self, msg: dict, gen: int) -> None:
        if gen != self._call_gen:
            return
        mtype = msg.get('type')
        if mtype == 'state':
            st = str(msg.get('state') or '')
            rid = str(msg.get('response_id') or '').strip()
            if rid:
                if rid != getattr(self, '_active_resp_id', ''):
                    self._barge_suppress_until = 0.0
                self._active_resp_id = rid
            if st in ('connecting', 'listening', 'thinking', 'speaking'):
                just_connected = (st != 'connecting' and self._connected_at == 0)
                if just_connected:
                    self._drain_mic_q()
                    self._connected_at = int(time.time())
                    if callable(getattr(self.client, 'play', None)):
                        self.client.play('wake_plain')
                if st == 'thinking':
                    self._cancel_drain()
                if not self._stopping:
                    self._set_client_state(st)
            elif st == 'ended':
                self._cancel_drain()
                self._reason = str(msg.get('reason') or 'ended')[:64]
            elif st == 'error':
                self._cancel_drain()
                self._error = _zh_call_error(msg.get('error'))
                self._error_at = time.monotonic()
                self._reason = 'error'
        elif mtype == 'playback_flushed':
            self._barge_suppress_until = 0.0
            self._cancel_drain()
            if self._conv is not None:
                self._conv.reset_downlink()
            player = getattr(getattr(self.client, 'audio', None), 'player', None)
            if player is not None and callable(getattr(player, 'trim', None)):
                player.trim(0)
        elif mtype == 'working':
            prev_working = self._working
            self._working = bool(msg.get('working'))
            if (
                prev_working
                and not self._working
                and not self._stopping
                and self._state in ('speaking', 'thinking')
                and (self._drain_task is None or self._drain_task.done())
            ):
                self._drain_task = asyncio.create_task(self._drain_to_listening(gen, self._active_resp_id))
        elif mtype == 'response_done':
            rid = str(msg.get('response_id') or '').strip()
            self._cancel_drain()
            self._drain_task = asyncio.create_task(self._drain_to_listening(gen, rid))
        elif mtype == 'user_transcript_delta':
            iid = str(msg.get('item_id') or '').strip()[:64]
            delta = msg.get('text')
            if isinstance(delta, str) and delta:
                if iid and self._active_user_item_id and iid != self._active_user_item_id:
                    self._user_live_text = ''
                if iid:
                    self._active_user_item_id = iid
                if len(self._user_live_text) < MAX_LIVE_TEXT_CHARS:
                    self._user_live_text = (self._user_live_text + delta)[:MAX_LIVE_TEXT_CHARS]
        elif mtype == 'user_transcript_clear':
            iid = str(msg.get('item_id') or '').strip()[:64]
            if not iid or not self._active_user_item_id or iid == self._active_user_item_id:
                self._user_live_text = ''
                self._active_user_item_id = ''
        elif mtype == 'user_transcript_done':
            iid = str(msg.get('item_id') or '').strip()[:64]
            txt = str(msg.get('text') or '').strip()
            if not txt and (not iid or not self._active_user_item_id or iid == self._active_user_item_id):
                txt = self._user_live_text.strip()
            if not iid or not self._active_user_item_id or iid == self._active_user_item_id:
                self._user_live_text = ''
                self._active_user_item_id = ''
            if txt and (not iid or self._committed_user_items.get(iid) != txt):
                if iid:
                    self._committed_user_items[iid] = txt
                    while len(self._committed_user_items) > 256:
                        self._committed_user_items.pop(next(iter(self._committed_user_items)))
                entry_u = {
                    'role': 'user',
                    'text': txt,
                    'source': 'voice_call',
                    'status': 'call',
                    **({'message_id': iid} if iid else {}),
                }
                self._enqueue_inbox_write(entry_u, upsert_msg=bool(iid))
        elif mtype == 'transcript_delta':
            delta = msg.get('text')
            if isinstance(delta, str) and delta and len(self._live_text) < MAX_LIVE_TEXT_CHARS:
                self._live_text = (self._live_text + delta)[:MAX_LIVE_TEXT_CHARS]
        elif mtype == 'transcript_done':
            msg_uid = str(msg.get('user_item_id') or '').strip()[:64]
            pending_u = self._user_live_text.strip()
            pending_u_id = self._active_user_item_id
            if pending_u and (not msg_uid or pending_u_id == msg_uid):
                self._user_live_text = ''
                self._active_user_item_id = ''
                if not pending_u_id or self._committed_user_items.get(pending_u_id) != pending_u:
                    if pending_u_id:
                        self._committed_user_items[pending_u_id] = pending_u
                        while len(self._committed_user_items) > 256:
                            self._committed_user_items.pop(next(iter(self._committed_user_items)))
                    self._enqueue_inbox_write(
                        {
                            'role': 'user',
                            'text': pending_u,
                            'source': 'voice_call',
                            'status': 'call',
                            **({'message_id': pending_u_id} if pending_u_id else {}),
                        },
                        upsert_msg=bool(pending_u_id),
                    )
            rid = str(msg.get('response_id') or '')
            txt = str(msg.get('text') or '').strip() or self._live_text.strip()
            self._live_text = ''
            if txt and (not rid or rid not in self._committed_resps):
                if rid:
                    self._committed_resps[rid] = None
                    while len(self._committed_resps) > 256:
                        self._committed_resps.pop(next(iter(self._committed_resps)))
                reply_u_id = msg_uid or pending_u_id or self._active_user_item_id
                entry_tr = {
                    'role': 'muse',
                    'text': txt,
                    'source': 'voice_call',
                    'status': 'call',
                    **({'message_id': rid[:64]} if rid else {}),
                    **({'reply_to': reply_u_id[:64]} if reply_u_id else {}),
                }
                self._enqueue_inbox_write(entry_tr, upsert_msg=False)

    def _say_why_it_ended(self, reason: str, connected_at: float) -> None:
        """The call ended by itself, nobody hung up: a line on the screen and the same tone as after hanging up."""
        text = ENDED_TEXT.get(reason)
        if not text or not connected_at:
            return
        c = self.client
        if getattr(c, 'events', None) is not None:
            minutes = max(1, round((time.time() - connected_at) / 60))
            c.events.publish('toast', {'kind': 'info', 'text': text.format(minutes=minutes)})
        if callable(getattr(c, 'play', None)):
            c.play('bye')

    async def _abort_from_worker(self, gen: int, *, error: str = '', reason: str = 'ended') -> None:
        async with self._get_op_lock():
            if gen != self._call_gen or not self.active:
                return
            connected_at = self._connected_at
            self._call_gen += 1
            self._stopping = True
            stask = self._session_task
            self._session_task = None
            if stask is not None and stask is not asyncio.current_task() and not stask.done():
                stask.cancel()
            pending_u = self._user_live_text.strip()
            pending_u_id = self._active_user_item_id
            self._user_live_text = ''
            self._active_user_item_id = ''
            pending_txt = self._live_text.strip()
            self._live_text = ''
            if self._inbox_tasks:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(asyncio.gather(*list(self._inbox_tasks), return_exceptions=True), timeout=2.0)
                self._inbox_tasks.clear()
            if pending_u and (not pending_u_id or self._committed_user_items.get(pending_u_id) != pending_u):
                if pending_u_id:
                    self._committed_user_items[pending_u_id] = pending_u
                with contextlib.suppress(Exception):
                    fn_u = muse_api.upsert_inbox_message if pending_u_id else muse_api.append_inbox
                    await asyncio.to_thread(
                        fn_u,
                        {
                            'role': 'user',
                            'text': pending_u,
                            'source': 'voice_call',
                            'status': 'call',
                            **({'message_id': pending_u_id} if pending_u_id else {}),
                        },
                    )
            if pending_txt:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        muse_api.append_inbox,
                        {'role': 'muse', 'text': pending_txt, 'source': 'voice_call', 'status': 'call'},
                    )
            if self._ctl_started:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        muse_api._unix_ndjson_request,
                        self._ctl_sock_path(),
                        {'cmd': 'voice-stop', 'body': {}},
                        10.0,
                    )
                self._ctl_started = False
            self._cleanup_transport()
            self._connected_at = 0
            self._started_at = 0
            self._set_client_state('idle', error=error, reason=reason)
            self._stopping = False
            if not error:
                self._say_why_it_ended(reason, connected_at)

    async def stop(self, reason: str = 'user') -> tuple[int, dict]:
        if self.active and not self._stopping:
            self._stopping = True
            self._uplink_paused = True
        async with self._get_op_lock():
            was_active = self.active
            self._cancel_drain()
            if not was_active and not self._ctl_started and self._server is None:
                self._live_text = ''
                self._user_live_text = ''
                self._active_user_item_id = ''
                self._muted = False
                self._uplink_paused = False
                self._stopping = False
                self._interject_playing = False
                self._interject_q.clear()
                self._interject_task = None
                return 200, {'ok': True, 'stopped': True, 'voice_call': self.snapshot()}

            self._stopping = True
            self._uplink_paused = True

            try:
                wr = self._worker_writer
                sess_task = self._session_task
                if wr is not None:
                    await self._write_frame(
                        wr,
                        pack_frame(FRAME_CTRL, json.dumps({'type': 'hangup', 'reason': reason}).encode('utf-8')),
                    )
                if sess_task is not None and not sess_task.done():
                    with contextlib.suppress(BaseException):
                        await asyncio.wait_for(asyncio.shield(sess_task), timeout=4.5)
                    if not sess_task.done():
                        sess_task.cancel()
                        with contextlib.suppress(BaseException):
                            await sess_task
                self._session_task = None

                self._call_gen += 1
                cur_it = asyncio.current_task()
                if self._interject_task is not None and not self._interject_task.done() and self._interject_task is not cur_it:
                    self._interject_task.cancel()
                self._interject_task = None
                self._interject_playing = False
                self._interject_q.clear()
                pending_u = self._user_live_text.strip()
                pending_u_id = self._active_user_item_id
                self._user_live_text = ''
                self._active_user_item_id = ''
                pending_txt = self._live_text.strip()
                self._live_text = ''
                if self._inbox_tasks:
                    with contextlib.suppress(BaseException):
                        await asyncio.wait_for(asyncio.gather(*list(self._inbox_tasks), return_exceptions=True), timeout=2.0)
                    self._inbox_tasks.clear()
                if pending_u and (not pending_u_id or self._committed_user_items.get(pending_u_id) != pending_u):
                    if pending_u_id:
                        self._committed_user_items[pending_u_id] = pending_u
                    with contextlib.suppress(Exception):
                        fn_u = muse_api.upsert_inbox_message if pending_u_id else muse_api.append_inbox
                        await asyncio.to_thread(
                            fn_u,
                            {
                                'role': 'user',
                                'text': pending_u,
                                'source': 'voice_call',
                                'status': 'call',
                                **({'message_id': pending_u_id} if pending_u_id else {}),
                            },
                        )
                if pending_txt:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            muse_api.append_inbox,
                            {'role': 'muse', 'text': pending_txt, 'source': 'voice_call', 'status': 'call'},
                        )
            finally:
                if self._ctl_started:
                    self._ctl_started = False
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            muse_api._unix_ndjson_request,
                            self._ctl_sock_path(),
                            {'cmd': 'voice-stop', 'body': {}},
                            10.0,
                        )
                self._cleanup_transport()
                self._connected_at = 0
                self._started_at = 0
                self._set_client_state('idle', reason=reason)
                self._stopping = False

            if was_active and reason == 'user' and callable(getattr(self.client, 'play', None)):
                self.client.play('bye')
            return 200, {'ok': True, 'stopped': True, 'voice_call': self.snapshot()}

    async def shutdown(self) -> None:
        with contextlib.suppress(Exception):
            await self.stop(reason='shutdown')
