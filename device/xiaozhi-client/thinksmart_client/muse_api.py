"""Client-side Muse Cloud runtime helpers for thinksmart-home big-screen #musePage."""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import importlib.util
import json
import logging
import os
import re
import socket
import stat
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from . import assistant, plugins

log = logging.getLogger(__name__)
_POLICY_MOD = None


def _muse_policy():
    global _POLICY_MOD
    if _POLICY_MOD is not None:
        return _POLICY_MOD
    existing = sys.modules.get('thinksmart_muse_policy')
    if existing is not None:
        _POLICY_MOD = existing
        return existing
    for cand in (
        '/usr/local/bin/thinksmart_muse_policy.py',
        str(Path(__file__).resolve().parents[2] / 'system' / 'bin' / 'thinksmart_muse_policy.py'),
    ):
        if os.path.isfile(cand):
            try:
                spec = importlib.util.spec_from_file_location('thinksmart_muse_policy', cand)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules.setdefault('thinksmart_muse_policy', mod)
                    spec.loader.exec_module(mod)
                    _POLICY_MOD = mod
                    return mod
            except Exception:
                pass
    return None

DEFAULT_SOCK_PATH = '/run/musegadget/musegadget.sock'
DEFAULT_CTL_SOCK_PATH = '/run/thinksmart-muse-ctl.sock'
DEFAULT_INBOX_PATH = '/var/lib/thinksmart-muse/inbox.json'
DEFAULT_DEVICE_STATE_PATH = '/var/lib/musegadget/device_state.json'
MAX_INBOX_ITEMS = 50
MAX_WATCH_TASKS = 3
MAX_SPEAK_TASKS = 8
MAX_SPEAK_CHARS = 195
MAX_STREAM_CHARS = 32768
WATCH_TIMEOUT_S = 600.0
PROBE_TTL_S = 2.5
CTL_PROBE_TTL_S = 20.0
CTL_PROBE_TIMEOUT_S = 2.5
CLOUD_AWAY_TEXT = 'Muse 云端暂时连不上，可能在休眠。打开手机上的 Muse App 可以唤醒，稍后再试'
CLOUD_REFUSED_TEXT = 'Muse 云端没让这台设备接入，多半是在休眠。先打开手机上的 Muse App；还不行，再到管理后台重新配对'
# States of the cloud link: thinksmart-muse-run publishes them, thinksmart-muse-ctl adds the first two.
_LINK_STATES = frozenset({
    'unpaired', 'inactive', 'offline', 'unreachable', 'disconnected', 'refreshing',
    'wake_refused', 'wake_missing', 'wake_limited', 'wake_sent', 'wake_failed',
})
MUSE_TTS_TAGS: tuple[str, ...] = (
    'muse_replay',
    'muse_reply',
    'muse_done',
    'muse-done',
    'muse-notify',
    'muse-card',
    'muse-broadcast',
    'muse-converse',
    'muse-videocall',
)

_CODE_BLOCK_RE = re.compile(r'```[\s\S]*?```')
_UNCLOSED_CODE_RE = re.compile(r'```[\s\S]*$')
_WIDGET_RE = re.compile(r'\[\[hatch_widget:[\s\S]*?\]\]')
_MD_IMG_RE = re.compile(r'!\[([^\]]*)\]\([^)\s]+\)')
_MD_LINK_RE = re.compile(r'\[([^\]]+)\]\([^)\s]+\)')
_URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r'</?[A-Za-z][A-Za-z0-9-]*(?:\s[^>]*)?>')
_SECRET_BEARER_RE = re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*')
_SECRET_KV_RE = re.compile(r'(?i)\b(sdk_token|token|secret|password|apikey|api_key)\s*[:=]\s*[^\s,;]+')
_URL_CREDS_RE = re.compile(r'(https?://)([^/\s@:]+):([^/\s@]+)@', re.IGNORECASE)
_CJK_RE = re.compile(r'[\u4e00-\u9fff]')
_SESSION_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
_TERMINAL_STATUSES = frozenset({'completed', 'failed', 'errored', 'cancelled', 'canceled', 'error'})
_FAILED_STATUSES = frozenset({'failed', 'errored', 'cancelled', 'canceled', 'error'})

_INBOX_LOCK = threading.Lock()
_PROBE_LOCK = threading.Lock()
_PROBE_FLIGHT_LOCK = threading.Lock()
_PROBE_CACHE: dict[str, object] = {'at': 0.0, 'sock': '', 'state': '', 'val': None}
_CTL_CACHE: dict[str, object] = {'at': 0.0, 'sock': '', 'val': None}
_PROBE_GEN = 0
_SEND_LOCK: asyncio.Lock | None = None
_SEND_LOCK_LOOP: asyncio.AbstractEventLoop | None = None
_REPORT_LOCK: asyncio.Lock | None = None
_REPORT_LOCK_LOOP: asyncio.AbstractEventLoop | None = None
_SEND_INFLIGHT = False
_RECONNECT_INFLIGHT = False
_WATCH_TASKS: list[asyncio.Task] = []
_SPEAK_TASKS: list[asyncio.Task] = []
_BG_SEND_TASKS: set[asyncio.Task] = set()
_REPLAY_GEN = 0
_UX_MIRROR_STR = '/run/user/1000/uxplay-mirroring-active'
_UX_AUDIO_STR = '/run/user/1000/uxplay-audio-active'
_NOISE_PREFIX_RE = re.compile(r'^(?:音乐控制[:：]\s*\{|远程调节设备：|已将大屏切换到)')
_NOISE_JSON_RE = re.compile(r'^\s*\{[\s\S]*"(?:ok|track|media_mid|mid|cover)"\s*:')


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        val = int(str(raw).strip())
    except ValueError:
        return default
    return max(lo, min(hi, val))


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        val = float(str(raw).strip())
    except ValueError:
        return default
    return max(lo, min(hi, val))


def _send_lock() -> asyncio.Lock:
    global _SEND_LOCK, _SEND_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _SEND_LOCK is None or _SEND_LOCK_LOOP is not loop:
        _SEND_LOCK = asyncio.Lock()
        _SEND_LOCK_LOOP = loop
    return _SEND_LOCK


def _report_lock() -> asyncio.Lock:
    global _REPORT_LOCK, _REPORT_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _REPORT_LOCK is None or _REPORT_LOCK_LOOP is not loop:
        _REPORT_LOCK = asyncio.Lock()
        _REPORT_LOCK_LOOP = loop
    return _REPORT_LOCK


def _strip_widgets_safe(text: object) -> tuple[str, bool]:
    mp = _muse_policy()
    if mp is not None and callable(getattr(mp, 'strip_hatch_widgets', None)):
        return mp.strip_hatch_widgets(text)
    s = str(text or '')
    return _WIDGET_RE.sub('', s), bool(_WIDGET_RE.search(s))


def _redact_text(text: str) -> str:
    s = _SECRET_BEARER_RE.sub('Bearer ***', text)
    s = _SECRET_KV_RE.sub(r'\1=***', s)
    s = _URL_CREDS_RE.sub(r'\1***:***@', s)
    return s


def _friendly_muse_error(raw: object) -> str:
    msg = _redact_text(str(raw or '').strip())
    low = msg.lower()
    if not msg:
        return '发送给 Muse 失败，请稍后重试'
    if 'not paired' in low or 'pairing' in low:
        return 'Muse 尚未完成蓝牙配对，请先在管理后台配对'
    if 'sdk token' in low:
        return 'Muse SDK Token 无效或已过期，请在管理后台重新保存'
    if 'token' in low or 'unauthorized' in low or '401' in low or 'auth' in low:
        # A sleeping cloud refuses this device's sign-in as well, so that comes first.
        return CLOUD_REFUSED_TEXT
    if 'timeout' in low or 'timed out' in low:
        return 'Muse 云端响应超时，请稍后再试'
    if 'busy' in low or 'in_progress' in low or 'another request' in low:
        return 'Muse 上一条指令仍在处理中，请稍候'
    if 'did not acknowledge' in low:
        return 'Muse 没有确认收到这条消息，请稍后再试'
    if 'not connected' in low or 'disconnected' in low:
        # Claude r70: the daemon says this while its cloud link is down (Bluetooth is only for pairing)
        return CLOUD_AWAY_TEXT
    if any(k in low for k in ('connect', 'refused', 'reset', 'broken pipe', 'network', 'no such file')):
        return 'Muse 服务连接中断，请检查服务与网络配置'
    # What is left is technical English from the SDK, unless it was written for the screen already.
    return msg[:160] if _CJK_RE.search(msg) else 'Muse 暂时没能处理，请稍后再试'


def ctl_sock_path() -> str:
    return (os.environ.get('THINKSMART_MUSE_CTL_SOCK') or DEFAULT_CTL_SOCK_PATH).strip() or DEFAULT_CTL_SOCK_PATH


def clean_for_display(text: str) -> str:
    raw = str(text or '').strip()
    if not raw:
        return ''
    cleaned, had_widget = _strip_widgets_safe(raw)
    cleaned = cleaned.strip()
    if cleaned:
        return re.sub(r'\n{3,}', '\n\n', cleaned)
    return 'Muse 已生成图表或交互卡片，请在手机 Muse App 查看。' if had_widget else ''


def clean_for_tts(text: str, max_chars: int = MAX_SPEAK_CHARS) -> str:
    """Convert Muse markdown reply into natural concise speech within hub TTS limit."""
    limit = min(int(max_chars or MAX_SPEAK_CHARS), MAX_SPEAK_CHARS)
    s = str(text or '').strip()
    if not s:
        return ''
    s, _ = _strip_widgets_safe(s)
    s = _CODE_BLOCK_RE.sub(' 代码片段已跳过。', s)
    s = _UNCLOSED_CODE_RE.sub(' 代码片段已跳过。', s)
    s = _MD_IMG_RE.sub(lambda m: m.group(1) or '', s)
    s = _MD_LINK_RE.sub(r'\1', s)
    s = _URL_RE.sub('', s)
    s = _HTML_TAG_RE.sub(' ', s)
    s = re.sub(r'(?m)^#{1,6}\s*', '', s)
    s = re.sub(r'(?m)^\s*(?:[-*+•]|\d+[.)])\s+', '', s)
    s = re.sub(r'[`*_~>|]+', '', s)
    s = re.sub(r'(?<=[^。！？!?；;，,：:\s])\s*\n+\s*', '。', s)
    s = re.sub(r'\s+', ' ', s).strip()
    if len(s) > limit:
        tail = '……完整内容已同步到大屏页面'
        keep = max(24, limit - len(tail))
        s = s[:keep].rstrip('，,。.；;、 ') + tail
    return s[:limit]


def _open_inbox_lock(parent: Path) -> int | None:
    if os.path.islink(parent):
        return None
    lock_p = parent / '.inbox.lock'
    if os.path.islink(lock_p):
        return None
    no_follow = getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(str(lock_p), os.O_CREAT | os.O_RDWR | no_follow, 0o600)
        with contextlib.suppress(OSError):
            st = os.fstat(fd)
            if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
                os.fchmod(fd, 0o600)
        return fd
    except PermissionError:
        try:
            return os.open(str(lock_p), os.O_RDONLY | no_follow)
        except OSError:
            return None
    except OSError:
        return None


def _read_inbox_unlocked(p: Path, *, strict_os: bool = False) -> list[dict]:
    try:
        if os.path.islink(p.parent) or os.path.islink(p):
            if strict_os:
                raise OSError(f'refusing symlink inbox path {p}')
            return []
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(str(p), flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
                return []
            f = os.fdopen(fd, 'r', encoding='utf-8')
            fd = -1
            with f:
                loaded = json.load(f)
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
        if not isinstance(loaded, list):
            return []
        return [x for x in loaded if isinstance(x, dict)][-MAX_INBOX_ITEMS:]
    except FileNotFoundError:
        return []
    except ValueError:
        return []
    except OSError:
        if strict_os:
            raise
        return []


def _card_summary_text(card: dict) -> str:
    parts = [str(card.get('title') or '').strip()]
    metric = str(card.get('metric') or '').strip()
    delta = str(card.get('delta') or '').strip()
    if metric:
        parts[0] = f"{parts[0]} · {metric}" + (f" ({delta})" if delta else '')
    body = str(card.get('body') or '').strip()
    if body and body != card.get('title'):
        parts.append(body)
    url = str(card.get('url') or '').strip()
    if url:
        parts.append(url)
    return '\n'.join(p for p in parts if p)


def _normalize_inbox_entry(entry: dict) -> dict[str, object] | None:
    if not isinstance(entry, dict):
        return None
    card_obj = None
    raw_card = entry.get('card')
    if isinstance(raw_card, dict):
        mp = _muse_policy()
        if mp is not None and callable(getattr(mp, 'sanitize_card', None)):
            card_obj = mp.sanitize_card(raw_card)
    raw_text = str(entry.get('text') or '').strip()
    if not raw_text and card_obj is not None:
        raw_text = _card_summary_text(card_obj)
    msg = clean_for_display(raw_text)
    if not msg:
        return None
    item: dict[str, object] = {
        'id': str(entry.get('id') or f'sc-{uuid.uuid4().hex[:10]}')[:32],
        'at': int(entry.get('at') or time.time()),
        'role': str(entry.get('role') or 'muse')[:16],
        'status': str(entry.get('status') or 'done')[:24],
        'source': str(entry.get('source') or 'screen')[:24],
        'text': msg[:4000],
    }
    if entry.get('reply_to'):
        item['reply_to'] = str(entry['reply_to'])[:64]
    if entry.get('message_id'):
        item['message_id'] = str(entry['message_id'])[:64]
    if entry.get('silent') is True:
        item['silent'] = True
    if entry.get('urgent') is True:
        item['urgent'] = True
    if card_obj is not None:
        item['card'] = card_obj
    return item


def _write_inbox_items(items: list[dict], p: Path) -> None:
    payload = json.dumps(items[-MAX_INBOX_ITEMS:], ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix='.inbox.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as tf:
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, p)
        with _INBOX_CACHE_LOCK:
            _INBOX_CACHE.pop(str(p), None)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _commit_inbox_batch(
    entries: list[dict],
    *,
    replace_running_reply_to: str = '',
    replace_message_id: tuple[str, str] | None = None,
    path: Path | None = None,
) -> list[dict] | None:
    p = path or inbox_path()
    normalized = [it for it in (_normalize_inbox_entry(e) for e in entries) if it is not None]
    if not normalized:
        return None
    with _INBOX_LOCK:
        try:
            if os.path.islink(p.parent) or os.path.islink(p):
                log.warning('refusing symlink muse inbox path %s', p)
                return None
            p.parent.mkdir(mode=0o775, parents=True, exist_ok=True)
            if os.path.islink(p.parent) or os.path.islink(p):
                return None
            lfd = _open_inbox_lock(p.parent)
            if lfd is None:
                log.warning('unable to open muse inbox lock for %s', p)
                return None
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX)
                items = _read_inbox_unlocked(p, strict_os=True)
                for item in normalized:
                    rto = str(item.get('reply_to') or '')
                    mid = str(item.get('message_id') or '')
                    replaced = False
                    if replace_running_reply_to and rto == replace_running_reply_to:
                        for idx in range(len(items) - 1, -1, -1):
                            prev = items[idx]
                            if (
                                prev.get('role') == 'muse'
                                and prev.get('status') == 'running'
                                and str(prev.get('reply_to') or '') == rto
                            ):
                                items[idx] = item
                                replaced = True
                                break
                    if (
                        not replaced
                        and replace_message_id is not None
                        and replace_message_id[1]
                        and mid == replace_message_id[1]
                        and item.get('role') == replace_message_id[0]
                    ):
                        for idx in range(len(items) - 1, -1, -1):
                            prev = items[idx]
                            if (
                                prev.get('role') == replace_message_id[0]
                                and str(prev.get('message_id') or '') == replace_message_id[1]
                            ):
                                merged = dict(prev)
                                merged.update({
                                    'text': item['text'],
                                    'status': item['status'],
                                    'source': item['source'],
                                })
                                items[idx] = merged
                                replaced = True
                                break
                    if not replaced:
                        # If a late user ASR item arrives after its Muse reply (reply_to == mid), insert right before that reply
                        ins_at = None
                        if item.get('role') == 'user' and mid:
                            for idx, prev in enumerate(items):
                                if prev.get('role') == 'muse' and str(prev.get('reply_to') or '') == mid:
                                    ins_at = idx
                                    break
                        if ins_at is not None:
                            items.insert(ins_at, item)
                        else:
                            items.append(item)
                items = items[-MAX_INBOX_ITEMS:]
                _write_inbox_items(items, p)
                return normalized
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(lfd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(lfd)
        except OSError as exc:
            log.warning('unable to write muse inbox %s: %s', p, exc)
            return None


def append_inbox(entry: dict, path: Path | None = None) -> dict | None:
    """Atomically append one record to the shared Muse inbox log."""
    res = _commit_inbox_batch([entry], path=path)
    return res[0] if res else None


def upsert_inbox_message(entry: dict, path: Path | None = None) -> dict | None:
    """Update an existing inbox entry with matching (role, message_id) in-place, or append."""
    role = str(entry.get('role') or '')[:16] if isinstance(entry, dict) else ''
    mid = str(entry.get('message_id') or '')[:64] if isinstance(entry, dict) else ''
    match = (role, mid) if (role and mid) else None
    res = _commit_inbox_batch([entry], replace_message_id=match, path=path)
    return res[0] if res else None


def upsert_inbox_reply(entry: dict, path: Path | None = None) -> dict | None:
    """Replace a matching running Muse reply in-place, or append if none matches."""
    rto = str(entry.get('reply_to') or '') if isinstance(entry, dict) else ''
    res = _commit_inbox_batch([entry], replace_running_reply_to=rto, path=path)
    return res[0] if res else None


def find_inbox_card(card_id: str, path: Path | None = None) -> dict | None:
    cid = str(card_id or '').strip()
    if not cid:
        return None
    mp = _muse_policy()
    san = getattr(mp, 'sanitize_card', None) if mp is not None else None
    for it in reversed(read_inbox(path)):
        if str(it.get('id') or '') == cid and isinstance(it.get('card'), dict):
            if callable(san):
                clean_card = san(it['card'])
                if clean_card is None:
                    return None
                out = dict(it)
                out['card'] = clean_card
                return out
            return it
    return None


def mark_inbox_card_action(
    card_id: str,
    action_id: str,
    label: str,
    ok: bool,
    message: str = '',
    path: Path | None = None,
) -> dict | None:
    """Atomically record which interactive button the user clicked on a Muse intel card."""
    cid = str(card_id or '').strip()
    if not cid:
        return None
    p = path or inbox_path()
    with _INBOX_LOCK:
        try:
            if not p.parent.is_dir() or os.path.islink(p.parent) or os.path.islink(p):
                return None
            lfd = _open_inbox_lock(p.parent)
            if lfd is None:
                return None
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX)
                items = _read_inbox_unlocked(p, strict_os=True)
                updated_item = None
                for idx in range(len(items) - 1, -1, -1):
                    it = items[idx]
                    if str(it.get('id') or '') == cid and isinstance(it.get('card'), dict):
                        card = dict(it['card'])
                        card['action_taken'] = {
                            'id': str(action_id)[:32],
                            'label': str(label)[:24],
                            'ok': bool(ok),
                            'at': int(time.time()),
                            'message': str(message or '')[:160],
                        }
                        it2 = dict(it)
                        it2['card'] = card
                        items[idx] = it2
                        updated_item = it2
                        break
                if updated_item is not None:
                    _write_inbox_items(items, p)
                return updated_item
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(lfd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(lfd)
        except OSError as exc:
            log.warning('unable to update muse card action %s: %s', cid, exc)
            return None


def supersede_pending_cards(new_id: str, path: Path | None = None, *, window_s: int = 600) -> int:
    """Close older un-answered interactive cards when a new card is shown (one card on screen at a time)."""
    nid = str(new_id or '').strip()
    if not nid:
        return 0
    p = path or inbox_path()
    now = int(time.time())
    changed = 0
    with _INBOX_LOCK:
        try:
            if not p.parent.is_dir() or os.path.islink(p.parent) or os.path.islink(p):
                return 0
            lfd = _open_inbox_lock(p.parent)
            if lfd is None:
                return 0
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX)
                items = _read_inbox_unlocked(p, strict_os=True)
                for idx in range(len(items)):
                    it = items[idx]
                    if str(it.get('id') or '') == nid:
                        continue
                    card = it.get('card')
                    if not isinstance(card, dict) or card.get('action_taken'):
                        continue
                    acts = card.get('actions')
                    if not (isinstance(acts, list) and acts):
                        continue
                    at = it.get('at')
                    if isinstance(at, (int, float)) and now - int(at) > window_s:
                        continue
                    card2 = dict(card)
                    card2['action_taken'] = {
                        'id': '__superseded__',
                        'label': '已关闭',
                        'ok': True,
                        'at': now,
                        'message': '新卡片已替换',
                        'superseded': True,
                        'superseded_by': nid,
                    }
                    it2 = dict(it)
                    it2['card'] = card2
                    items[idx] = it2
                    changed += 1
                if changed:
                    _write_inbox_items(items, p)
                return changed
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(lfd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(lfd)
        except OSError as exc:
            log.warning('unable to supersede muse cards: %s', exc)
            return 0


def sock_path() -> str:
    return (os.environ.get('THINKSMART_MUSE_SOCK') or DEFAULT_SOCK_PATH).strip() or DEFAULT_SOCK_PATH


def inbox_path() -> Path:
    return Path((os.environ.get('THINKSMART_MUSE_INBOX') or DEFAULT_INBOX_PATH).strip() or DEFAULT_INBOX_PATH)


def device_state_path() -> Path:
    return Path((os.environ.get('THINKSMART_MUSE_STATE') or DEFAULT_DEVICE_STATE_PATH).strip() or DEFAULT_DEVICE_STATE_PATH)


def read_inbox(path: Path | None = None) -> list[dict]:
    p = path or inbox_path()
    with _INBOX_LOCK:
        try:
            if not p.parent.is_dir() or os.path.islink(p.parent) or os.path.islink(p):
                return []
            if not p.exists():
                return []
        except OSError:
            return []
        lfd = _open_inbox_lock(p.parent)
        if lfd is None:
            return _read_inbox_unlocked(p)
        try:
            with contextlib.suppress(OSError):
                fcntl.flock(lfd, fcntl.LOCK_SH)
            return _read_inbox_unlocked(p)
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(lfd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(lfd)


_ORIG_READ_INBOX = read_inbox


def _unix_ndjson_request(sock_p: str, payload: dict, timeout: float = 12.0) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(sock_p)
        s.sendall(json.dumps(payload, ensure_ascii=False).encode('utf-8') + b'\n')
        with s.makefile('rb') as fp:
            line = fp.readline(4 * 1024 * 1024)
    if not line:
        return {'ok': False, 'error': 'empty reply from musegadget'}
    data = json.loads(line.decode('utf-8', errors='replace'))
    return data if isinstance(data, dict) else {'ok': False, 'error': 'invalid reply from musegadget'}


def invalidate_probe_cache() -> None:
    global _PROBE_GEN
    with _PROBE_LOCK:
        _PROBE_GEN += 1
        _PROBE_CACHE.update({'at': 0.0, 'sock': '', 'state': '', 'val': None})
        _CTL_CACHE.update({'at': 0.0, 'sock': '', 'val': None})


def _is_reg_file(p: Path) -> bool:
    try:
        return p.is_file() and not p.is_symlink()
    except OSError:
        return False


def _is_sock_file(p: Path) -> bool:
    try:
        return p.is_socket()
    except OSError:
        return False


def _read_link_note(sock_p: str) -> dict:
    """What the running gadget service noted about its cloud link: kinds and times, never names or tokens."""
    fd = -1
    try:
        fd = os.open(str(Path(sock_p).with_name('connection.json')),
                     os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 8192:
            return {}
        data = json.loads(os.read(fd, 8192).decode('utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
    finally:
        if fd >= 0:
            os.close(fd)


def _link_view(raw: object) -> dict:
    """The fields the screen shows, from the service's note or from the control helper's answer."""
    data = raw if isinstance(raw, dict) else {}
    events = data.get('events')
    last = events[-1] if isinstance(events, list) and events and isinstance(events[-1], dict) else {}
    state = next((k for k in (data.get('state'), data.get('wake'), last.get('kind'))
                  if isinstance(k, str) and k in _LINK_STATES), 'connecting')

    def num(key: str) -> int:
        v = data.get(key)
        return v if type(v) is int and v > 0 else 0

    return {
        'state': state, 'last_online': num('last_online'), 'down_since': num('down_since'),
        'retry_in': num('retry_in') or max(0, num('retry_at') - int(time.time())),
    }


def _ask_ctl(ctl_p: str, force: bool) -> dict:
    """Pairing and link state from the root helper. Every request starts a process, so one answer serves a while."""
    with _PROBE_LOCK:
        known = _CTL_CACHE['val'] if _CTL_CACHE['sock'] == ctl_p else None
        if isinstance(known, dict) and not force and time.monotonic() - float(_CTL_CACHE['at']) < CTL_PROBE_TTL_S:
            return known
        gen = _PROBE_GEN
    try:
        rep = _unix_ndjson_request(ctl_p, {'cmd': 'status', 'body': {'brief': True}}, timeout=CTL_PROBE_TIMEOUT_S)
    except (OSError, ValueError):
        rep = {}
    if not isinstance(rep.get('paired'), bool):
        # Busy or restarting. An older answer is better than calling a paired screen unpaired.
        return known if isinstance(known, dict) else {}
    with _PROBE_LOCK:
        if gen == _PROBE_GEN:
            _CTL_CACHE.update({'at': time.monotonic(), 'sock': ctl_p, 'val': rep})
    return rep


def probe_muse(force: bool = False) -> dict:
    sock_p = sock_path()
    state_p = str(device_state_path())
    now = time.monotonic()
    with _PROBE_LOCK:
        cached = _PROBE_CACHE.get('val')
        if (
            not force
            and isinstance(cached, dict)
            and _PROBE_CACHE.get('sock') == sock_p
            and _PROBE_CACHE.get('state') == state_p
            and (now - float(_PROBE_CACHE.get('at') or 0.0)) < PROBE_TTL_S
        ):
            return dict(cached)

    with _PROBE_FLIGHT_LOCK:
        now = time.monotonic()
        with _PROBE_LOCK:
            cached = _PROBE_CACHE.get('val')
            if (
                not force
                and isinstance(cached, dict)
                and _PROBE_CACHE.get('sock') == sock_p
                and _PROBE_CACHE.get('state') == state_p
                and (now - float(_PROBE_CACHE.get('at') or 0.0)) < PROBE_TTL_S
            ):
                return dict(cached)
            start_gen = _PROBE_GEN

        connected = answered = False
        rep_paired: bool | None = None
        muse_name = ''
        link: dict = {}
        sock_exists = _is_sock_file(Path(sock_p))
        if sock_exists:
            try:
                rep = _unix_ndjson_request(sock_p, {'op': 'muse_name'}, timeout=1.2)
                if isinstance(rep, dict):
                    answered = True
                    if 'paired' in rep:
                        rep_paired = bool(rep.get('paired'))
                    if rep.get('ok'):
                        connected = bool(rep.get('connected', True))
                        muse_name = str(rep.get('muse_name') or '').strip()
            except (OSError, ValueError):
                connected = False
        if answered and not connected:
            # Running without its cloud, which sleeps when idle. The service itself knows whether it is paired.
            # A stopped service leaves its last note behind, so only a live one is believed.
            note = _read_link_note(sock_p)
            if note:
                link = _link_view(note)
                if rep_paired is None and isinstance(note.get('paired'), bool):
                    rep_paired = note['paired']
        if rep_paired is None and not connected:
            ctl_p = ctl_sock_path()
            ctl_override = bool(os.environ.get('THINKSMART_MUSE_CTL_SOCK'))
            if (ctl_override or (sock_p == DEFAULT_SOCK_PATH and state_p == DEFAULT_DEVICE_STATE_PATH)) and _is_sock_file(Path(ctl_p)):
                cre = _ask_ctl(ctl_p, force)
                if isinstance(cre.get('paired'), bool):
                    rep_paired = cre['paired']
                    link = link or _link_view(cre.get('connection'))
                    if not muse_name and cre.get('muse_name'):
                        muse_name = str(cre.get('muse_name') or '').strip()
        state_path = Path(state_p)
        pairing_path = state_path.parent / 'pairing.json'
        paired = bool(
            connected
            or (rep_paired is True)
            or (rep_paired is None and (_is_reg_file(state_path) or _is_reg_file(pairing_path)))
        )
        val = {'connected': connected, 'paired': paired, 'muse_name': muse_name}
        if not connected:
            val['connection'] = link or _link_view({})
        with _PROBE_LOCK:
            if start_gen == _PROBE_GEN:
                _PROBE_CACHE.update({'at': time.monotonic(), 'sock': sock_p, 'state': state_p, 'val': dict(val)})
        return val


def _extract_structured_transcript(value: object, message_id: str | None = None) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ''
    msgs = value.get('messages')
    if not isinstance(msgs, list):
        return ''
    assistants = [m for m in msgs if isinstance(m, dict) and m.get('role') == 'assistant']
    if message_id is not None:
        assistants = [m for m in assistants if m.get('id') == message_id]
    if not assistants:
        return ''
    content = assistants[-1].get('content')
    if not isinstance(content, list):
        return ''
    return '\n'.join(
        it['text']
        for it in content
        if isinstance(it, dict) and it.get('type') == 'text' and isinstance(it.get('text'), str)
    )


def _extract_assistant_text(payload: dict, msg_id: str | None, fallback: str = '') -> str:
    dt = payload.get('display_text')
    if isinstance(dt, str) and dt.strip():
        return dt.strip()
    tr = payload.get('transcript')
    if tr is not None:
        ext = _extract_structured_transcript(tr, msg_id)
        if ext.strip():
            return ext.strip()
    for k in ('content', 'text'):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return fallback.strip()


def _running_task_count(inbox: list[dict]) -> int:
    active_watches = sum(1 for t in list(_WATCH_TASKS) if not t.done())
    watch_ttl = _env_float('THINKSMART_MUSE_WATCH_SEC', WATCH_TIMEOUT_S, 5.0, 1800.0)
    now = int(time.time())
    pending = 0
    for i, it in enumerate(inbox):
        if it.get('role') != 'muse' or it.get('status') != 'running':
            continue
        try:
            item_at = int(it.get('at') or 0)
        except (TypeError, ValueError):
            item_at = 0
        if (now - item_at) > watch_ttl:
            continue
        reply_to = str(it.get('reply_to') or '')
        resolved = False
        for later in inbox[i + 1:]:
            if later.get('role') == 'muse' and later.get('status') in ('done', 'error'):
                lto = str(later.get('reply_to') or '')
                if (lto == reply_to) if reply_to else (not lto):
                    resolved = True
                    break
            elif later.get('role') == 'user' and not reply_to:
                break
        if not resolved:
            pending += 1
    return max(active_watches, pending)


def _is_noise_inbox_item(item: dict) -> bool:
    if not isinstance(item, dict) or isinstance(item.get('card'), dict):
        return False
    st = str(item.get('status') or '').strip().lower()
    if st == 'control':
        return True
    txt = str(item.get('text') or '').strip()
    if not txt:
        return False
    return bool(_NOISE_PREFIX_RE.search(txt) or _NOISE_JSON_RE.search(txt))


_INBOX_CACHE_LOCK = threading.Lock()
_INBOX_CACHE: dict[str, tuple[tuple[int, int, int], list[dict]]] = {}
_STT_PUNCT_RE = re.compile(r'[\s\.,!?;:，。！？；：、…~～]+')


def _norm_stt_cmp(text: str) -> str:
    return _STT_PUNCT_RE.sub('', str(text or '').strip()).lower()


def _filtered_inbox() -> list[dict]:
    if read_inbox is not _ORIG_READ_INBOX:
        return [it for it in read_inbox() if not _is_noise_inbox_item(it)]
    p = inbox_path()
    key = str(p)
    with _INBOX_LOCK:
        try:
            if not p.parent.is_dir() or os.path.islink(p.parent) or os.path.islink(p):
                return []
        except OSError:
            return []
        lfd = _open_inbox_lock(p.parent)
        fd = -1
        try:
            if lfd is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(lfd, fcntl.LOCK_SH)
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
            try:
                fd = os.open(str(p), flags)
            except FileNotFoundError:
                with _INBOX_CACHE_LOCK:
                    _INBOX_CACHE.pop(key, None)
                return []
            except OSError:
                return []
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
                return []
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
            with _INBOX_CACHE_LOCK:
                hit = _INBOX_CACHE.get(key)
                if hit is not None and hit[0] == sig:
                    return list(hit[1])
            try:
                f = os.fdopen(fd, 'r', encoding='utf-8')
                fd = -1
                with f:
                    loaded = json.load(f)
            except (OSError, ValueError):
                return []
            raw_items = [x for x in loaded if isinstance(x, dict)][-MAX_INBOX_ITEMS:] if isinstance(loaded, list) else []
            filtered = [it for it in raw_items if not _is_noise_inbox_item(it)]
            with _INBOX_CACHE_LOCK:
                if len(_INBOX_CACHE) > 8:
                    _INBOX_CACHE.clear()
                _INBOX_CACHE[key] = (sig, filtered)
            return list(filtered)
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
            if lfd is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(lfd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(lfd)


async def build_status(client, force_probe: bool = False) -> dict:
    plugin_enabled = bool(plugins.is_plugin_enabled('muse'))
    if plugin_enabled:
        probe = await asyncio.to_thread(probe_muse, force_probe)
        inbox = await asyncio.to_thread(_filtered_inbox)
    else:
        probe = {'connected': False, 'paired': False, 'muse_name': ''}
        inbox = []
    cfg = getattr(client, 'cfg', {}) or {}
    mp = _muse_policy()
    pol_snap = mp.load_policy() if (mp is not None and callable(getattr(mp, 'load_policy', None))) else {}
    if mp is not None:
        try:
            dnd_info = mp.evaluate_dnd(client, policy=pol_snap if isinstance(pol_snap, dict) and pol_snap else None)
        except TypeError:
            dnd_info = mp.evaluate_dnd(client)
    else:
        dnd_info = {'enabled': False, 'active': False, 'silent': False, 'reason': 'daytime'}
    pro_info = dict(pol_snap.get('proactive_reports') or {}) if isinstance(pol_snap, dict) else {}
    scene_fn = getattr(client, '_scene_snapshot', None)
    scene_info = {'name': 'normal', 'quiet_remaining_s': 0, 'since': 0}
    if callable(scene_fn) and not asyncio.iscoroutinefunction(scene_fn):
        cand = scene_fn()
        if asyncio.iscoroutine(cand):
            cand.close()
        elif isinstance(cand, dict):
            scene_info = cand
    mv = getattr(client, 'muse_voice', None)
    vc_info = mv.snapshot() if (mv is not None and callable(getattr(mv, 'snapshot', None))) else _idle_voice_call_snapshot()
    live_user_txt = ''
    if plugin_enabled and not vc_info.get('active'):
        raw_stt = str(getattr(client, '_muse_live_stt', '') or '').strip()
        stt_at = float(getattr(client, '_muse_live_stt_at', 0.0) or 0.0)
        if raw_stt and stt_at > 0.0 and (time.monotonic() - stt_at) <= 45.0:
            last_user = next((it for it in reversed(inbox) if it.get('role') == 'user'), None)
            recent_dup = bool(
                last_user
                and abs(time.time() - float(last_user.get('at') or 0)) <= 50.0
                and _norm_stt_cmp(last_user.get('text') or '') == _norm_stt_cmp(raw_stt)
            )
            if not recent_dup:
                live_user_txt = raw_stt[:400]
    return {
        'ok': True,
        'plugin_enabled': plugin_enabled,
        'connected': bool(probe['connected']),
        'paired': bool(probe['paired']),
        'muse_name': str(probe['muse_name'] or ''),
        'connection': probe.get('connection') or {'state': 'online' if probe['connected'] else 'connecting'},
        'voice_state': str(getattr(client, 'state', 'idle') or 'idle'),
        'active_route': str(getattr(client, '_active_route', 'default') or 'default'),
        'mic_on': bool(getattr(getattr(client, 'keys', None), 'mic_on', True)),
        'ptt_held': bool(getattr(client, 'ptt_held', False)),
        'running_tasks': _running_task_count(inbox) if plugin_enabled else 0,
        'muse_wake_enabled': bool(cfg.get('muse_wake_enabled')),
        'muse_wake_label': assistant.label_of(cfg.get('muse_wake_word') or assistant.MUSE_DEFAULT_WAKE_WORD),
        'night_dnd': dnd_info,
        'proactive_reports': pro_info,
        'active_scene': scene_info,
        'voice_call': vc_info,
        'live_user_text': live_user_txt,
        'inbox': inbox,
    }


def _idle_voice_call_snapshot() -> dict:
    return {
        'active': False,
        'state': 'idle',
        'muted': False,
        'started_at': 0,
        'connected_at': 0,
        'duration_s': 0,
        'live_text': '',
        'user_live_text': '',
        'error': '',
        'reason': '',
    }


def _prune_tasks(tasks: list[asyncio.Task]) -> None:
    tasks[:] = [t for t in tasks if not t.done()]


def _on_task_done(tasks: list[asyncio.Task], task: asyncio.Task) -> None:
    with contextlib.suppress(ValueError):
        tasks.remove(task)
    if not task.cancelled():
        exc = task.exception()
        if exc is not None:
            log.debug('muse background task failed: %s', exc)


def _track_speak_task(coro) -> asyncio.Task:
    _prune_tasks(_SPEAK_TASKS)
    while len(_SPEAK_TASKS) >= MAX_SPEAK_TASKS:
        oldest = _SPEAK_TASKS.pop(0)
        oldest.cancel()
    task = asyncio.create_task(coro)
    _SPEAK_TASKS.append(task)
    task.add_done_callback(lambda t: _on_task_done(_SPEAK_TASKS, t))
    return task


def track_bg_task(coro) -> asyncio.Task:
    """Create and register a fire-and-forget Muse background task so cancel_all_tasks cancels it."""
    task = asyncio.create_task(coro)
    _BG_SEND_TASKS.add(task)

    def _on_bg_done(t: asyncio.Task) -> None:
        _BG_SEND_TASKS.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                log.debug('muse background task failed: %s', exc)

    task.add_done_callback(_on_bg_done)
    return task


def _speak_nonblocking(client, text: str, tag: str, prefix: str = '') -> None:
    if not plugins.is_plugin_enabled('muse'):
        return
    allowed_body = max(24, MAX_SPEAK_CHARS - len(prefix))
    body = clean_for_tts(text, max_chars=allowed_body)
    spoken = f'{prefix}{body}'[:MAX_SPEAK_CHARS] if body else ''
    if not spoken:
        return
    mv = getattr(client, 'muse_voice', None)
    if mv is not None and bool(getattr(mv, 'active', False)) and callable(getattr(mv, 'speak_interject', None)):
        _track_speak_task(_invoke_interject(mv, spoken))
        return
    if callable(getattr(client, 'say_internal', None)):
        _track_speak_task(_invoke_say(client, spoken, tag))


async def _invoke_say(client, spoken: str, tag: str):
    res = await client.say_internal(spoken, tag=tag)
    return res


async def _invoke_interject(mv, spoken: str):
    res = await mv.speak_interject(spoken)
    return res


async def _interject_or_drop(client, text: str) -> None:
    """Speak text into the active Muse voice call (no-op when no call is active)."""
    mv = getattr(client, 'muse_voice', None)
    if mv is None or not bool(getattr(mv, 'active', False)) or not callable(getattr(mv, 'speak_interject', None)):
        return
    spoken = clean_for_tts(text, max_chars=MAX_SPEAK_CHARS)
    if not spoken:
        return
    with contextlib.suppress(Exception):
        await mv.speak_interject(spoken)


def _client_busy_for_speak(client) -> bool:
    intercom_fn = getattr(client, '_intercom_active', None)
    if callable(intercom_fn) and intercom_fn():
        return True
    muse_call_fn = getattr(client, '_muse_call_active', None)
    if callable(muse_call_fn) and muse_call_fn():
        return True
    in_turn_fn = getattr(client, 'in_turn', None)
    if callable(in_turn_fn) and in_turn_fn():
        return True
    prev = getattr(client, 'preview', None)
    if prev is not None and not prev.done():
        return True
    for attr in ('uploading', 'awaiting_text', 'ring', 'ptt_held'):
        if getattr(client, attr, False):
            return True
    st = str(getattr(client, 'state', 'idle') or 'idle').lower()
    if st in ('listening', 'thinking', 'speaking', 'connecting'):
        return True
    if os.path.exists(_UX_MIRROR_STR) or os.path.exists(_UX_AUDIO_STR):
        return True
    return False


async def _watch_async_completion(client, sock_p: str, baseline: dict) -> None:
    ack = baseline.get('result') if isinstance(baseline.get('result'), dict) else baseline
    session_id = ack.get('session_id') if isinstance(ack.get('session_id'), str) else None
    if session_id and not _SESSION_ID_RE.fullmatch(session_id):
        session_id = None
    user_ids = {
        str(ack[k])
        for k in ('message_id', 'reply_to_message_id')
        if isinstance(ack.get(k), str) and ack.get(k)
    }
    msg_ref = str(baseline.get('_msg_ref') or ack.get('message_id') or '')
    seed_reply = str(baseline.get('reply') or '').strip()
    interject_only = bool(baseline.get('_interject_only'))

    req: dict[str, object] = {'op': 'subscribe_chat'}
    if session_id:
        req['session_id'] = session_id

    replies: dict[str, str] = {}
    reply_order: list[str] = []
    done_msgs: set[str] = set()
    after_target = not bool(user_ids)
    seen_other_user = False
    timeout_s = _env_float('THINKSMART_MUSE_WATCH_SEC', WATCH_TIMEOUT_S, 5.0, 1800.0)
    deadline = time.monotonic() + timeout_s

    wr = None
    terminal_status = ''
    stream_error = False
    err_msg = ''
    reconnect_attempts = 0
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            rd, wr = await asyncio.wait_for(
                asyncio.open_unix_connection(sock_p, limit=4 * 1024 * 1024),
                timeout=5.0,
            )
            wr.write(json.dumps(req, ensure_ascii=False).encode('utf-8') + b'\n')
            await asyncio.wait_for(wr.drain(), timeout=min(5.0, max(1.0, deadline - time.monotonic())))
            stream_error = False
            got_eof = False
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                cur_txt = '\n\n'.join(replies[m] for m in reply_order if replies.get(m, '').strip()).strip()
                has_done = bool(cur_txt and done_msgs)
                step_to = min(rem, 8.0 if has_done else 15.0)
                try:
                    raw_line = await asyncio.wait_for(rd.readline(), timeout=step_to)
                except asyncio.TimeoutError:
                    if has_done:
                        break
                    continue
                if not raw_line:
                    got_eof = True
                    stream_error = True
                    break
                try:
                    rec = json.loads(raw_line.decode('utf-8', errors='replace'))
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                rtype = rec.get('type')
                if rtype == 'ready':
                    continue
                if rtype == 'error':
                    stream_error = True
                    err_msg = _friendly_muse_error(rec.get('error') or rec.get('message'))
                    break
                if rtype != 'chat_event':
                    continue
                ev = rec.get('event')
                if not isinstance(ev, dict) or ev.get('type') != 'event':
                    continue
                payload = ev.get('payload')
                if not isinstance(payload, dict):
                    continue
                ev_chat = payload.get('session_id') or ev.get('session_id')
                if session_id and isinstance(ev_chat, str) and ev_chat and ev_chat != session_id:
                    continue

                ev_name = str(ev.get('event') or '')
                msg_id = payload.get('message_id') or ev.get('message_id') or payload.get('id')
                msg_id = str(msg_id) if isinstance(msg_id, str) and msg_id else ''
                parent_id = payload.get('reply_to_message_id') or payload.get('parent_message_id')
                parent_id = str(parent_id) if isinstance(parent_id, str) and parent_id else ''

                if ev_name == 'task.status':
                    if parent_id and parent_id not in user_ids and parent_id not in replies:
                        continue
                    if not parent_id and seen_other_user and not after_target:
                        continue
                    st = str(payload.get('status') or '').lower()
                    if st in _TERMINAL_STATUSES:
                        terminal_status = st
                        if st in _FAILED_STATUSES:
                            raw_e = payload.get('error') or payload.get('message')
                            if raw_e:
                                err_msg = _friendly_muse_error(raw_e)
                        break
                    continue

                if ev_name == 'message.user':
                    if user_ids and msg_id:
                        seen_other_user = msg_id not in user_ids
                        after_target = msg_id in user_ids
                    elif not user_ids and (replies or done_msgs):
                        seen_other_user = True
                        after_target = False
                    continue

                if parent_id and parent_id not in user_ids and parent_id not in replies:
                    continue
                belongs = (
                    (parent_id and (parent_id in user_ids or parent_id in replies))
                    or (msg_id and msg_id in replies)
                    or after_target
                    or (not parent_id and not seen_other_user)
                )
                if not belongs:
                    continue

                if ev_name == 'delta.text_append':
                    delta = payload.get('text')
                    if isinstance(delta, str) and delta:
                        key = msg_id or '_stream'
                        if key not in replies:
                            if len(replies) >= 64:
                                continue
                            replies[key] = ''
                            reply_order.append(key)
                        if len(replies[key]) < MAX_STREAM_CHARS:
                            replies[key] = (replies[key] + delta)[:MAX_STREAM_CHARS]
                elif ev_name in ('delta.message_done', 'message.assistant'):
                    key = msg_id or '_stream'
                    use_stream_prev = key != '_stream' and '_stream' in replies and key not in replies
                    stream_prev = replies.get('_stream', '') if use_stream_prev else ''
                    prev = replies.get(key) or stream_prev
                    ext = _extract_assistant_text(payload, msg_id or None, fallback=prev)
                    if ext:
                        if use_stream_prev:
                            replies.pop('_stream', None)
                            reply_order[:] = [key if k == '_stream' else k for k in reply_order]
                            done_msgs.discard('_stream')
                        if key not in replies:
                            if len(replies) >= 64:
                                continue
                            reply_order.append(key)
                        replies[key] = ext[:MAX_STREAM_CHARS]
                        done_msgs.add(key)
            if got_eof and not done_msgs and reconnect_attempts < 3 and (deadline - time.monotonic()) > 5.0:
                reconnect_attempts += 1
                await asyncio.sleep(min(3.0, 1.0 * reconnect_attempts))
                continue
            break
        except asyncio.CancelledError:
            raise
        except OSError as exc:
            if not done_msgs and reconnect_attempts < 3 and (deadline - time.monotonic()) > 5.0:
                reconnect_attempts += 1
                log.debug('muse watch reconnecting (%d/3) after %s', reconnect_attempts, exc)
                await asyncio.sleep(min(3.0, 1.0 * reconnect_attempts))
                continue
            log.debug('muse watch ended: %s', exc)
            stream_error = True
            if not err_msg:
                err_msg = _friendly_muse_error(exc)
            break
        except (ValueError, asyncio.LimitOverrunError, asyncio.TimeoutError) as exc:
            log.debug('muse watch ended: %s', exc)
            stream_error = True
            if not err_msg:
                err_msg = _friendly_muse_error(exc)
            break
        finally:
            if wr is not None:
                with contextlib.suppress(OSError):
                    wr.close()
                with contextlib.suppress(OSError, asyncio.TimeoutError):
                    await asyncio.wait_for(wr.wait_closed(), timeout=1.0)
                wr = None

    cur_txt = '\n\n'.join(replies[m] for m in reply_order if replies.get(m, '').strip()).strip()
    is_failed = stream_error or terminal_status in _FAILED_STATUSES
    mp = _muse_policy()
    dnd = mp.evaluate_dnd(client) if (mp is not None and callable(getattr(mp, 'evaluate_dnd', None))) else {'silent': False}
    is_silent = bool(dnd.get('silent'))

    if is_failed and not cur_txt:
        if interject_only:
            return
        fail_txt = err_msg or ('Muse 后台任务已取消。' if terminal_status in ('cancelled', 'canceled') else 'Muse 后台任务执行失败，请稍后重试。')
        entry_err: dict[str, object] = {
            'role': 'muse',
            'text': fail_txt,
            'source': 'async',
            'status': 'error',
            'reply_to': msg_ref,
        }
        if is_silent:
            entry_err['silent'] = True
        await asyncio.to_thread(upsert_inbox_reply, entry_err)
        if not is_silent:
            _speak_nonblocking(client, fail_txt, 'muse_done')
        return

    if cur_txt or terminal_status == 'completed':
        done_txt = cur_txt or seed_reply or 'Muse 云端任务已完成。'
        failed_out = (terminal_status in _FAILED_STATUSES) or (stream_error and not done_msgs)
        if interject_only:
            if not failed_out:
                await _interject_or_drop(client, done_txt)
            return
        entry_ok: dict[str, object] = {
            'role': 'muse',
            'text': done_txt,
            'source': 'async',
            'status': 'error' if failed_out else 'done',
            'reply_to': msg_ref,
        }
        if is_silent:
            entry_ok['silent'] = True
        await asyncio.to_thread(upsert_inbox_reply, entry_ok)
        if not is_silent:
            prefix = 'Muse 任务异常：' if failed_out else 'Muse 已完成：'
            _speak_nonblocking(client, done_txt, 'muse_done', prefix=prefix)
        return

    if interject_only:
        return
    timeout_txt = 'Muse 云端任务等待超时，请稍后到手机 Muse App 查看结果。'
    await asyncio.to_thread(upsert_inbox_reply, {
        'role': 'muse',
        'text': timeout_txt,
        'source': 'async',
        'status': 'error',
        'reply_to': msg_ref,
    })


def _spawn_watcher(client, sock_p: str, baseline: dict) -> None:
    _prune_tasks(_WATCH_TASKS)
    while len(_WATCH_TASKS) >= MAX_WATCH_TASKS:
        oldest = _WATCH_TASKS.pop(0)
        oldest.cancel()
    task = asyncio.create_task(_watch_async_completion(client, sock_p, baseline))
    _WATCH_TASKS.append(task)
    task.add_done_callback(lambda t: _on_task_done(_WATCH_TASKS, t))


def cancel_watchers() -> None:
    for t in list(_WATCH_TASKS):
        t.cancel()


def cancel_all_tasks() -> None:
    for t in list(_WATCH_TASKS):
        t.cancel()
    for t in list(_SPEAK_TASKS):
        t.cancel()
    for t in list(_BG_SEND_TASKS):
        t.cancel()


async def shutdown_tasks(_app=None, *, client=None) -> None:
    mv = getattr(client, 'muse_voice', None) if client is not None else None
    if mv is not None and callable(getattr(mv, 'shutdown', None)):
        await mv.shutdown()
    tasks = list(_WATCH_TASKS) + list(_SPEAK_TASKS) + list(_BG_SEND_TASKS)
    if client is not None:
        for attr in ('_muse_proactive_task', '_scene_restore_task'):
            bg_t = getattr(client, attr, None)
            if bg_t is not None and isinstance(bg_t, asyncio.Task):
                tasks.append(bg_t)
                setattr(client, attr, None)
    _WATCH_TASKS.clear()
    _SPEAK_TASKS.clear()
    _BG_SEND_TASKS.clear()
    for t in tasks:
        if not t.done():
            t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def push_report(
    client,
    text: str,
    *,
    category: str = 'report',
    source: str = 'device',
    log_inbox: bool = True,
) -> tuple[int, dict]:
    """Push a proactive device notification or one-tap relay to the phone's Muse chat (fire-and-forget)."""
    if not plugins.is_plugin_enabled('muse'):
        return 409, {'ok': False, 'error': 'Muse 插件未开启，请先在「设置 → 插件」中开启', 'disabled': True}
    clean = str(text or '').strip()[:360]
    if not clean:
        return 400, {'ok': False, 'error': '发送内容不能为空'}
    sock_p = sock_path()
    if not _is_sock_file(Path(sock_p)):
        return 503, {'ok': False, 'error': 'Muse 服务未连接，请先在管理后台完成绑定与蓝牙配对'}

    lock = _report_lock()
    try:
        await asyncio.wait_for(lock.acquire(), timeout=2.0)
    except asyncio.TimeoutError:
        return 409, {'ok': False, 'error': 'Muse 通道忙碌，请稍后再试'}
    try:
        if not _is_sock_file(Path(sock_p)):
            return 503, {'ok': False, 'error': 'Muse 服务未连接，请先在管理后台完成绑定与蓝牙配对'}
        if category == 'quick_relay':
            wire = f'【家里大屏快捷传话】{clean}（请直接转告主人，无需调用设备播报）'
        else:
            wire = f'【联想设备主动汇报】{clean}（设备自动同步，仅转告主人即可，无需调用设备播报）'
        try:
            resp = await asyncio.to_thread(_unix_ndjson_request, sock_p, {'message': wire}, 8.0)
        except (FileNotFoundError, ConnectionRefusedError, BrokenPipeError):
            invalidate_probe_cache()
            return 503, {'ok': False, 'error': 'Muse 服务未连接，请先在管理后台完成绑定与蓝牙配对'}
        except (socket.timeout, TimeoutError):
            return 504, {'ok': False, 'error': 'Muse 响应超时，请稍后再试'}
        except (OSError, ValueError) as exc:
            invalidate_probe_cache()
            return 502, {'ok': False, 'error': _friendly_muse_error(exc)}

        if not resp.get('ok'):
            return 502, {'ok': False, 'error': _friendly_muse_error(resp.get('error'))}

        ack = resp.get('result') if isinstance(resp.get('result'), dict) else resp
        msg_id = str(ack.get('message_id') or '') or f'rp-{uuid.uuid4().hex[:10]}'
        out: dict[str, object] = {
            'ok': True,
            'message_id': msg_id,
            'text': clean,
            'category': category,
        }
        mv = getattr(client, 'muse_voice', None)
        if mv is not None and bool(getattr(mv, 'active', False)):
            # While a Muse voice call is live the side-chat reply is not spoken by itself:
            # watch it and speak it into the call as soon as it arrives.
            watch_base = dict(resp)
            watch_base['_msg_ref'] = msg_id
            watch_base['_interject_only'] = True
            _spawn_watcher(client, sock_p, watch_base)
            log.info('muse push_report call-interject watch category=%s', category)
        if log_inbox:
            await asyncio.to_thread(append_inbox, {
                'role': 'user',
                'text': clean,
                'source': str(source or 'device')[:24],
                'status': 'report',
                'message_id': msg_id,
            })
            out['inbox'] = await asyncio.to_thread(_filtered_inbox)
        return 200, out
    finally:
        lock.release()


async def send_message(client, text: str) -> tuple[int, dict]:
    global _SEND_INFLIGHT
    if not plugins.is_plugin_enabled('muse'):
        return 409, {'ok': False, 'error': 'Muse 插件未开启，请先在「设置 → 插件」中开启', 'disabled': True}
    clean = str(text or '').strip()
    if not clean:
        return 400, {'ok': False, 'error': '发送内容不能为空'}
    if len(clean) > 400:
        return 400, {'ok': False, 'error': '发送内容不能超过 400 字'}
    sock_p = sock_path()
    if not _is_sock_file(Path(sock_p)):
        return 503, {'ok': False, 'error': 'Muse 服务未连接，请先在管理后台完成绑定与蓝牙配对'}

    lock = _send_lock()
    if lock.locked() or _SEND_INFLIGHT:
        return 409, {'ok': False, 'error': '上一条指令正在发送中，请稍后再试'}
    _SEND_INFLIGHT = True

    async def _run_send_locked() -> tuple[int, dict]:
        global _SEND_INFLIGHT
        try:
            async with lock:
                if not _is_sock_file(Path(sock_p)):
                    return 503, {'ok': False, 'error': 'Muse 服务未连接，请先在管理后台完成绑定与蓝牙配对'}
                wait_s = _env_int('THINKSMART_MUSE_SCREEN_WAIT_SEC', 12, 1, 60)
                try:
                    resp = await asyncio.to_thread(
                        _unix_ndjson_request,
                        sock_p,
                        {'message': clean, 'wait': wait_s},
                        float(wait_s) + 6.0,
                    )
                except (FileNotFoundError, ConnectionRefusedError, BrokenPipeError):
                    invalidate_probe_cache()
                    return 503, {'ok': False, 'error': 'Muse 服务未连接，请先在管理后台完成绑定与蓝牙配对'}
                except (socket.timeout, TimeoutError):
                    return 504, {'ok': False, 'error': 'Muse 响应超时，请稍后再试'}
                except (OSError, ValueError) as exc:
                    invalidate_probe_cache()
                    return 502, {'ok': False, 'error': _friendly_muse_error(exc)}

                if not resp.get('ok'):
                    return 502, {'ok': False, 'error': _friendly_muse_error(resp.get('error'))}
                if not plugins.is_plugin_enabled('muse'):
                    return 409, {'ok': False, 'error': 'Muse 插件未开启，已中止后续播报与写入', 'disabled': True}

                ack = resp.get('result') if isinstance(resp.get('result'), dict) else resp
                msg_id = str(ack.get('message_id') or '') or f'mu-{uuid.uuid4().hex[:10]}'
                raw_reply = resp.get('reply')
                reply = raw_reply.strip() if isinstance(raw_reply, str) else ''
                partial = bool(resp.get('partial'))
                user_entry = {
                    'role': 'user',
                    'text': clean,
                    'source': 'screen',
                    'status': 'sent',
                    'message_id': msg_id,
                }
                if isinstance(raw_reply, str) and not partial:
                    done_txt = reply or 'Muse 任务已完成。'
                    await asyncio.to_thread(_commit_inbox_batch, [
                        user_entry,
                        {
                            'role': 'muse',
                            'text': done_txt,
                            'source': 'screen',
                            'status': 'done',
                            'reply_to': msg_id,
                        },
                    ])
                    _speak_nonblocking(client, done_txt, 'muse_reply')
                    return 200, {
                        'ok': True,
                        'status': 'done',
                        'message_id': msg_id,
                        'reply': done_txt,
                        'inbox': await asyncio.to_thread(_filtered_inbox),
                    }

                running_txt = reply or '任务已交给 Muse 云端执行，完成后会自动播报并更新结果。'
                await asyncio.to_thread(_commit_inbox_batch, [
                    user_entry,
                    {
                        'role': 'muse',
                        'text': running_txt,
                        'source': 'screen',
                        'status': 'running',
                        'reply_to': msg_id,
                    },
                ])
                watch_base = dict(resp)
                watch_base['_msg_ref'] = msg_id
                _spawn_watcher(client, sock_p, watch_base)
                return 200, {
                    'ok': True,
                    'status': 'running',
                    'message_id': msg_id,
                    'reply': running_txt,
                    'inbox': await asyncio.to_thread(_filtered_inbox),
                }
        finally:
            _SEND_INFLIGHT = False

    send_task = asyncio.create_task(_run_send_locked())
    _BG_SEND_TASKS.add(send_task)

    def _on_send_done(t: asyncio.Task) -> None:
        global _SEND_INFLIGHT
        _SEND_INFLIGHT = False
        _BG_SEND_TASKS.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                log.debug('muse background send failed: %s', exc)

    send_task.add_done_callback(_on_send_done)
    return await asyncio.shield(send_task)


async def replay_message(client, *, text: str = '', item_id: str = '') -> tuple[int, dict]:
    global _REPLAY_GEN
    if not plugins.is_plugin_enabled('muse'):
        return 409, {'ok': False, 'error': 'Muse 插件未开启', 'disabled': True}
    raw_txt = str(text or '').strip()[:4000]
    want_id = str(item_id or '').strip()
    if not raw_txt and want_id:
        for it in await asyncio.to_thread(read_inbox):
            if str(it.get('id') or '') == want_id:
                c = it.get('card') if isinstance(it.get('card'), dict) else None
                if c:
                    segs = [str(c.get('title') or '').strip()]
                    if c.get('metric'):
                        segs.append(str(c['metric']).strip())
                    if c.get('delta'):
                        segs.append(str(c['delta']).strip())
                    if c.get('body') and c['body'] != c.get('title'):
                        segs.append(str(c['body']).strip())
                    raw_txt = '，'.join(s for s in segs if s)[:4000]
                else:
                    raw_txt = str(it.get('text') or '').strip()[:4000]
                break
    spoken = clean_for_tts(raw_txt, max_chars=MAX_SPEAK_CHARS)
    if not spoken:
        return 400, {'ok': False, 'error': '该条消息没有可朗读的文字'}
    say_fn = getattr(client, 'say_internal', None)
    if not callable(say_fn):
        return 503, {'ok': False, 'error': '语音播报未就绪'}
    if _client_busy_for_speak(client):
        return 409, {'ok': False, 'error': '当前正在通话或对话中，稍后再播报'}

    _REPLAY_GEN += 1
    my_gen = _REPLAY_GEN
    cancel_fn = getattr(client, 'cancel_internal_say', None)
    if callable(cancel_fn):
        for mtag in MUSE_TTS_TAGS:
            with contextlib.suppress(Exception):
                cancel_fn(mtag)

    async def _run_replay():
        if my_gen != _REPLAY_GEN:
            return
        await say_fn(spoken, tag='muse_replay')

    _track_speak_task(_run_replay())
    return 200, {'ok': True, 'queued': True, 'spoken': spoken}


async def reconnect(client) -> tuple[int, dict]:
    """Restart the Muse gadget daemon via thinksmart-muse-ctl socket and invalidate probe cache."""
    global _RECONNECT_INFLIGHT
    if not plugins.is_plugin_enabled('muse'):
        return 409, {'ok': False, 'disabled': True, 'error': 'Muse 插件未开启，请先在插件中启用'}
    mv = getattr(client, 'muse_voice', None)
    call_fn = getattr(client, '_muse_call_active', None)
    if (mv is not None and bool(getattr(mv, 'active', False))) or (callable(call_fn) and bool(call_fn())):
        return 409, {'ok': False, 'error': '正在进行 Muse 语音通话，请先挂断后再重连'}
    if _RECONNECT_INFLIGHT:
        return 409, {'ok': False, 'busy': True, 'error': '正在重新连接中，请稍候'}
    _RECONNECT_INFLIGHT = True
    try:
        ctl_p = ctl_sock_path()
        if not _is_sock_file(Path(ctl_p)):
            return 503, {'ok': False, 'error': 'Muse 控制服务未启动，请稍后重试'}
        try:
            rep = await asyncio.to_thread(_unix_ndjson_request, ctl_p, {'cmd': 'service-restart'}, 25.0)
        except (OSError, ValueError):
            return 503, {'ok': False, 'error': 'Muse 控制服务通信失败，请稍后重试'}
        if not isinstance(rep, dict):
            return 502, {'ok': False, 'error': 'Muse 控制服务返回无效响应'}
        if not rep.get('ok'):
            st = (
                409 if rep.get('disabled')
                else (429 if rep.get('busy')
                      else (400 if rep.get('bad_request') else 502))
            )
            err_out: dict[str, object] = {'ok': False, 'error': str(rep.get('error') or 'Muse 重连失败')}
            for extra_k in ('disabled', 'busy', 'retry_after'):
                if extra_k in rep and rep[extra_k] is not None:
                    err_out[extra_k] = rep[extra_k]
            return st, err_out
        invalidate_probe_cache()
        return 200, {
            'ok': True,
            'note': str(rep.get('note') or '已发起重新连接，正在连接云端…'),
            'connected': bool(rep.get('connected')),
            'paired': bool(rep.get('paired')),
            'service_active': bool(rep.get('service_active')),
        }
    finally:
        _RECONNECT_INFLIGHT = False
