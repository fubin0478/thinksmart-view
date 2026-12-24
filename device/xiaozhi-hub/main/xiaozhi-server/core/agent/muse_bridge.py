"""Muse Cloud bridge for dedicated dual-wake word routing (e.g. 「你好缪斯」).

Routes speech woken by the dedicated Muse wake word directly to Meta's local
musegadget Unix socket (`/run/musegadget/musegadget.sock`), bypassing normal
XiaoZhi LLMs/call_names/fast_time and keeping Muse's main chat synced with
the user's mobile/desktop Muse App.
"""

from __future__ import annotations

import asyncio
import contextlib
from contextvars import ContextVar
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import socket
import stat
import sys
import tempfile
import threading
import time
from typing import TYPE_CHECKING
import urllib.request
import uuid

from core.utils import turn_gen

for _bin_dir in ("/usr/local/bin", str(Path(__file__).resolve().parents[5] / "system" / "bin")):
    if os.path.isdir(_bin_dir) and _bin_dir not in sys.path:
        sys.path.append(_bin_dir)
try:
    import thinksmart_plugins as _plugins_mod
except Exception:
    _plugins_mod = None

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
log = logging.getLogger(__name__)

DEFAULT_SOCK_PATH = "/run/musegadget/musegadget.sock"
DEFAULT_INBOX_PATH = "/var/lib/thinksmart-muse/inbox.json"
DEFAULT_CLIENT_HTTP = "http://127.0.0.1:8090"
DEFAULT_WAIT_SEC = 28
DEFAULT_WATCH_SEC = 600
TTS_WAIT_SECONDS = 3.0
MAX_INBOX_ITEMS = 50
MAX_WATCH_TASKS = 3
MAX_PROMPT_CHARS = 4000
MAX_SPEAK_CHARS = 195

_LOOPBACK_IPS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"})
_INBOX_THREAD_LOCK = threading.Lock()

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_WAKE_PREFIX_RE = re.compile(
    r"^\s*(?:你好[，,\s]*(?:缪斯|谬斯|缪丝|妙斯|妙思|缪思|谋斯|谋思|muse(?![A-Za-z0-9_]))|muse(?![A-Za-z0-9_]))[，,。！!？?\s:：]*",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'*+,;=%]+", re.IGNORECASE)
_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\([^)\s]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_UNCLOSED_CODE_RE = re.compile(r"```[\s\S]*$")
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9:-]*(?:\s+[^<>]*)?>")
_MGST_FRAG_RE = re.compile(r"mgst_[^\s'\"`=;]+")
_REDACT_BEARER_RE = re.compile(r"(Bearer\s+)[^\s'\"]+", re.I)
_REDACT_URL_CRED_RE = re.compile(r"(https?://)[^/\s@]+@")
_REDACT_JSON_TOK_RE = re.compile(r'("(?:access_token|refresh_token|sdk_token)"\s*:\s*")[^"]+(")', re.I)
_ERROR_TASK_STATUSES = frozenset({"failed", "errored", "cancelled", "canceled"})
_TERMINAL_TASK_STATUSES = frozenset({"completed"}) | _ERROR_TASK_STATUSES

_WATCH_TASKS: list[asyncio.Task] = []


def _strip_hatch_widgets(raw: object) -> tuple[str, bool]:
    s = str(raw or "")
    marker = "[[hatch_widget:"
    if marker not in s:
        return s, False
    out: list[str] = []
    idx = 0
    n = len(s)
    found = False
    while idx < n:
        pos = s.find(marker, idx)
        if pos < 0:
            out.append(s[idx:])
            break
        found = True
        out.append(s[idx:pos])
        j = pos + 2
        depth = 2
        in_str = False
        esc = False
        while j < n and depth > 0:
            ch = s[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
            j += 1
        idx = j if depth == 0 else n
    return "".join(out), found


def _redact_secrets(text: object) -> str:
    s = str(text or "")
    s = _MGST_FRAG_RE.sub("mgst_****", s)
    s = _REDACT_BEARER_RE.sub(r"\1***", s)
    s = _REDACT_URL_CRED_RE.sub(r"\1***@", s)
    s = _REDACT_JSON_TOK_RE.sub(r"\1***\2", s)
    return s


def clean_for_display(text: str) -> str:
    """Strip internal widget directives for readable inbox display."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    cleaned, had_widget = _strip_hatch_widgets(raw)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if cleaned:
        return cleaned
    return "Muse 已生成图表或交互卡片，请在手机 Muse App 查看。" if had_widget else ""


def is_muse_plugin_enabled() -> bool:
    if _plugins_mod is None:
        return False
    try:
        return bool(_plugins_mod.is_plugin_enabled("muse"))
    except Exception:
        return False


def is_loopback_conn(conn: object) -> bool:
    checked = False
    ws = getattr(conn, "websocket", None)
    ra = getattr(ws, "remote_address", None)
    if isinstance(ra, (tuple, list)) and ra:
        checked = True
        peer = str(ra[0] or "").strip().lower().split("%", 1)[0]
        if peer not in _LOOPBACK_IPS:
            return False
    cip = getattr(conn, "client_ip", None)
    if isinstance(cip, str):
        checked = True
        stripped = cip.strip().lower()
        if not stripped or stripped.split("%", 1)[0] not in _LOOPBACK_IPS:
            return False
    return checked


def muse_allowed_for_conn(conn: object) -> bool:
    return is_muse_plugin_enabled() and is_loopback_conn(conn)


def sock_path() -> str:
    return (os.environ.get("THINKSMART_MUSE_SOCK") or DEFAULT_SOCK_PATH).strip() or DEFAULT_SOCK_PATH


def inbox_path() -> Path:
    return Path((os.environ.get("THINKSMART_MUSE_INBOX") or DEFAULT_INBOX_PATH).strip() or DEFAULT_INBOX_PATH)


def client_http_base() -> str:
    return (os.environ.get("THINKSMART_CLIENT_HTTP") or DEFAULT_CLIENT_HTTP).strip().rstrip("/") or DEFAULT_CLIENT_HTTP


def wait_seconds() -> int:
    try:
        return max(1, min(600, int(os.environ.get("THINKSMART_MUSE_WAIT_SEC") or DEFAULT_WAIT_SEC)))
    except (TypeError, ValueError):
        return DEFAULT_WAIT_SEC


def watch_seconds() -> int:
    try:
        return max(10, min(1800, int(os.environ.get("THINKSMART_MUSE_WATCH_SEC") or DEFAULT_WATCH_SEC)))
    except (TypeError, ValueError):
        return DEFAULT_WATCH_SEC


def _unwrap_speaker_content(text: str) -> str:
    raw = str(text or "")
    stripped = raw.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and isinstance(obj.get("content"), str):
                return obj["content"]
        except (ValueError, TypeError):
            pass
    return raw


def strip_muse_prefix(text: str) -> str:
    """Remove leading Muse wake phrase (including common ASR homophones)."""
    cleaned = str(text or "").strip()
    while cleaned:
        updated = _WAKE_PREFIX_RE.sub("", cleaned, count=1).strip()
        if updated == cleaned:
            break
        cleaned = updated
    if re.fullmatch(r"在[。！？!?.，,\s]*", cleaned):
        return ""
    return cleaned


def clean_for_tts(text: str, max_chars: int = 360) -> str:
    """Convert Muse markdown output into concise natural text for voice playback."""
    s = str(text or "").strip()
    if not s:
        return ""
    s, _ = _strip_hatch_widgets(s)
    s = _CODE_BLOCK_RE.sub(" 代码片段已跳过 ", s)
    s = _UNCLOSED_CODE_RE.sub(" 代码片段已跳过 ", s)
    s = _MD_IMG_RE.sub(lambda m: m.group(1) or "", s)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _URL_RE.sub("", s)
    s = _HTML_TAG_RE.sub("", s)
    s = re.sub(r"(?m)^#{1,6}\s*", "", s)
    s = re.sub(r"(?m)^\s*[-*+•]\s+", "", s)
    s = re.sub(r"[`*_~>|]+", "", s)
    s = re.sub(r"(?<![。！？!?.；;：:，,])\s*\n+\s*", "。", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_chars:
        tail = "……完整内容已同步到你的手机 Muse 和管理后台收件箱"
        keep = max(40, max_chars - len(tail))
        s = s[:keep].rstrip("，,。.；;、 ") + tail
    return s


@contextlib.contextmanager
def _inbox_file_lock(parent: Path):
    if parent.is_symlink():
        raise OSError(f"refusing symlink inbox parent: {parent}")
    parent.mkdir(mode=0o775, parents=True, exist_ok=True)
    if parent.is_symlink():
        raise OSError(f"refusing symlink inbox parent: {parent}")
    lock_p = parent / ".inbox.lock"
    if lock_p.is_symlink():
        raise OSError(f"refusing symlink inbox lock: {lock_p}")
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        lfd = os.open(lock_p, os.O_CREAT | os.O_RDWR | o_nofollow, 0o600)
        with contextlib.suppress(OSError):
            if (os.fstat(lfd).st_mode & 0o077) != 0:
                os.fchmod(lfd, 0o600)
    except PermissionError:
        lfd = os.open(lock_p, os.O_RDONLY | o_nofollow)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lfd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(lfd)


def _read_inbox_unlocked(p: Path, *, strict_os: bool = False) -> list[dict]:
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return []
    except OSError:
        if strict_os:
            raise
        return []
    if not stat.S_ISREG(st.st_mode):
        return []
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as rf:
            loaded = json.loads(rf.read())
        if not isinstance(loaded, list):
            return []
        return [x for x in loaded if isinstance(x, dict)]
    except FileNotFoundError:
        return []
    except OSError:
        if strict_os:
            raise
        return []
    except ValueError:
        return []


def _write_inbox_unlocked(p: Path, items: list[dict]) -> None:
    payload = json.dumps(items[-MAX_INBOX_ITEMS:], ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=".inbox.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tf:
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, p)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _inbox_entry(
    role: str,
    text: str,
    status: str = "done",
    source: str = "voice",
    *,
    message_id: str = "",
    reply_to: str = "",
) -> dict | None:
    msg = clean_for_display(text)
    if not msg and status in ("running", "error"):
        msg = str(text or "").strip()
    if not msg:
        return None
    entry: dict[str, object] = {
        "id": uuid.uuid4().hex[:12],
        "at": int(time.time()),
        "role": str(role)[:16],
        "status": str(status)[:24],
        "source": str(source)[:24],
        "text": msg[:4000],
    }
    if message_id:
        entry["message_id"] = str(message_id)[:64]
    if reply_to:
        entry["reply_to"] = str(reply_to)[:64]
    return entry


def _append_entries(*entries: dict | None) -> dict | None:
    batch = [item for item in entries if item]
    if not batch:
        return None
    p = inbox_path()
    with _INBOX_THREAD_LOCK:
        try:
            with _inbox_file_lock(p.parent):
                items = _read_inbox_unlocked(p, strict_os=True)
                items.extend(batch)
                _write_inbox_unlocked(p, items)
            return batch[0]
        except OSError as exc:
            log.warning("unable to write muse inbox %s: %s", p, exc)
            return None


def append_inbox(role: str, text: str, status: str = "done", source: str = "voice", *,
                 message_id: str = "", reply_to: str = "") -> dict | None:
    """Atomically append a message under the cross-process inbox lock."""
    return _append_entries(_inbox_entry(role, text, status, source, message_id=message_id, reply_to=reply_to))


def _append_voice_turn(prompt: str, reply: str, status: str, msg_id: str) -> None:
    # Once the SDK returns, both halves are available. Commit the pair with
    # one read, atomic replace and fsync, without interleaving another turn.
    _append_entries(_inbox_entry("user", prompt, "sent", message_id=msg_id),
                    _inbox_entry("muse", reply, status, reply_to=msg_id))


def upsert_inbox_reply(
    text: str,
    status: str = "done",
    source: str = "async",
    *,
    reply_to: str = "",
) -> dict | None:
    """Replace a matching in-progress Muse bubble in-place, or append if none found."""
    msg = clean_for_display(text)
    if not msg and status in ("running", "error"):
        msg = str(text or "").strip()
    if not msg:
        return None
    p = inbox_path()
    rto = str(reply_to or "")[:64]
    now = int(time.time())
    with _INBOX_THREAD_LOCK:
        try:
            with _inbox_file_lock(p.parent):
                items = _read_inbox_unlocked(p, strict_os=True)
                if rto:
                    for idx in range(len(items) - 1, -1, -1):
                        it = items[idx]
                        if (
                            it.get("role") == "muse"
                            and it.get("status") == "running"
                            and str(it.get("reply_to") or "") == rto
                        ):
                            updated = {
                                **it,
                                "at": now,
                                "status": str(status)[:24],
                                "source": str(source)[:24],
                                "text": msg[:4000],
                            }
                            items[idx] = updated
                            _write_inbox_unlocked(p, items)
                            return updated
                entry: dict[str, object] = {
                    "id": uuid.uuid4().hex[:12],
                    "at": now,
                    "role": "muse",
                    "status": str(status)[:24],
                    "source": str(source)[:24],
                    "text": msg[:4000],
                }
                if rto:
                    entry["reply_to"] = rto
                items.append(entry)
                _write_inbox_unlocked(p, items)
                return entry
        except OSError as exc:
            log.warning("unable to upsert muse inbox %s: %s", p, exc)
            return None


def _unix_ndjson_request(payload: dict, timeout: float, path: str | None = None) -> dict:
    target = path or sock_path()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(target)
        s.sendall(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        with s.makefile("rb") as rf:
            line = rf.readline(4 * 1024 * 1024)
    if not line:
        return {"ok": False, "error": "empty reply from musegadget"}
    data = json.loads(line.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {"ok": False, "error": "invalid reply from musegadget"}


def query_muse_name(path: str | None = None, timeout: float = 3.0) -> dict:
    try:
        return _unix_ndjson_request({"op": "muse_name"}, timeout=timeout, path=path)
    except (FileNotFoundError, ConnectionRefusedError):
        return {"ok": False, "error": "service_not_running", "missing": True}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}


def send_chat_message(
    text: str,
    wait_s: int | None = None,
    session_id: str | None = None,
    path: str | None = None,
) -> dict:
    w = wait_seconds() if wait_s is None else max(1, min(600, int(wait_s)))
    req: dict[str, object] = {"message": text, "wait": w}
    if session_id and _SESSION_ID_RE.fullmatch(session_id):
        req["session_id"] = session_id
    try:
        return _unix_ndjson_request(req, timeout=float(w) + 12.0, path=path)
    except (FileNotFoundError, ConnectionRefusedError):
        return {"ok": False, "error": "service_not_running", "missing": True}
    except socket.timeout:
        return {"ok": False, "error": "timeout"}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}


_ORIG_SEND_CHAT_MESSAGE = send_chat_message


# The websocket reader creates a separate task for each Muse answer. A context
# variable carries this turn's one-use ticket into that task even when the
# reader immediately accepts a new press on the same connection.
_voice_ticket = ContextVar("muse_voice_ticket", default=None)
_preparing = set()


async def _open_voice_subscription(key):
    async def request():
        reader, writer = await asyncio.open_unix_connection(sock_path(), limit=4096)
        try:
            writer.write(json.dumps({"op": "prepare_voice", "thinksmart_voice": key}).encode() + b"\n")
            await writer.drain()
            await reader.readline()
        finally:
            writer.close()

    try:
        # The deployed Hub runs on 3.10 even when the client uses 3.12.
        await asyncio.wait_for(request(), timeout=0.4)
    except (OSError, asyncio.TimeoutError, ValueError):
        pass  # Older or offline daemons use the ordinary wait path.
    except Exception as exc:
        log.warning("Muse subscription preparation skipped (%s)", type(exc).__name__)


@contextlib.contextmanager
def prepare_voice_turn(conn):
    if not muse_allowed_for_conn(conn) or _preparing:
        yield
        return
    key = uuid.uuid4().hex
    task = asyncio.create_task(_open_voice_subscription(key))
    _preparing.add(task)
    task.add_done_callback(_preparing.discard)
    token = _voice_ticket.set(key)
    try:
        yield
    finally:
        _voice_ticket.reset(token)


async def send_chat_message_async(
    text: str,
    wait_s: int | None = None,
    session_id: str | None = None,
    path: str | None = None,
    *, on_prefix=None,
) -> dict:
    """Non-blocking async Unix socket request to musegadget."""
    w = wait_seconds() if wait_s is None else max(1, min(600, int(wait_s)))
    req: dict[str, object] = {"message": text, "wait": w}
    if session_id and _SESSION_ID_RE.fullmatch(session_id):
        req["session_id"] = session_id
    key = _voice_ticket.get()
    if key and session_id is None:
        req["thinksmart_voice"] = key
        if on_prefix is not None:
            req["thinksmart_preview"] = True
    target = path or sock_path()
    timeout_s = float(w) + 12.0
    wr = None
    try:
        rd, wr = await asyncio.wait_for(
            asyncio.open_unix_connection(target, limit=4 * 1024 * 1024),
            timeout=min(10.0, timeout_s),
        )
        wr.write(json.dumps(req, ensure_ascii=False).encode("utf-8") + b"\n")
        await asyncio.wait_for(wr.drain(), timeout=min(5.0, timeout_s))
        # At most one opt-in prefetch frame followed by the original SDK
        # response. A prefix never counts as acceptance, speech or history.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        for _ in range(2):
            line = await asyncio.wait_for(rd.readline(), timeout=max(0, deadline - loop.time()))
            if not line:
                return {"ok": False, "error": "empty reply from musegadget"}
            data = json.loads(line.decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                break
            if set(data) != {"thinksmart_prefix"}:
                return data
            prefix = data["thinksmart_prefix"]
            if req.get("thinksmart_preview") and isinstance(prefix, str) and re.fullmatch(r"[一-鿿]{4,36}[，。！？]", prefix):
                with contextlib.suppress(Exception):
                    on_prefix(prefix)
            on_prefix = None
        return {"ok": False, "error": "invalid reply from musegadget"}
    except asyncio.CancelledError:
        raise
    except (FileNotFoundError, ConnectionRefusedError):
        return {"ok": False, "error": "service_not_running", "missing": True}
    except asyncio.TimeoutError:
        return {"ok": False, "error": "timeout"}
    except (OSError, ValueError, asyncio.LimitOverrunError) as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        if wr is not None:
            with contextlib.suppress(OSError, asyncio.TimeoutError):
                wr.close()
                await asyncio.wait_for(wr.wait_closed(), timeout=1.0)


def _extract_structured_transcript(value: object, message_id: str | None = None) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    msgs = value.get("messages")
    if not isinstance(msgs, list):
        return ""
    assistants = [m for m in msgs if isinstance(m, dict) and m.get("role") == "assistant"]
    if message_id is not None:
        assistants = [m for m in assistants if m.get("id") == message_id]
    if not assistants:
        return ""
    content = assistants[-1].get("content")
    if not isinstance(content, list):
        return ""
    return "\n".join(
        it["text"]
        for it in content
        if isinstance(it, dict) and it.get("type") == "text" and isinstance(it.get("text"), str)
    )


def _extract_assistant_text(payload: dict, msg_id: str | None, fallback: str = "") -> str:
    dt = payload.get("display_text")
    if isinstance(dt, str) and dt.strip():
        return dt.strip()
    tr = payload.get("transcript")
    if tr is not None:
        ext = _extract_structured_transcript(tr, msg_id)
        if ext.strip():
            return ext.strip()
    ct = payload.get("content")
    if isinstance(ct, str) and ct.strip():
        return ct.strip()
    tx = payload.get("text")
    if isinstance(tx, str) and tx.strip():
        return tx.strip()
    return fallback.strip()


def _acknowledgement(reply: dict) -> dict:
    # Current SDKs nest the acknowledgement under response.result. Both
    # older envelopes and synthetic messages may put it at the top level.
    body = reply.get("response")
    if not isinstance(body, dict):
        body = reply
    return body["result"] if isinstance(body.get("result"), dict) else body


class _ChatStreamState:
    """Shared NDJSON event reducer for sync and async Muse completion watchers."""

    def __init__(self, baseline: dict | None):
        base = baseline if isinstance(baseline, dict) else {}
        ack = _acknowledgement(base)
        session_id = ack.get("session_id") if isinstance(ack.get("session_id"), str) else None
        if session_id and not _SESSION_ID_RE.fullmatch(session_id):
            session_id = None
        self.session_id = session_id
        self.user_ids = {
            str(ack[k])
            for k in ("message_id", "reply_to_message_id")
            if isinstance(ack.get(k), str) and ack.get(k)
        }
        self.msg_ref = str(ack.get("message_id") or "")
        self.seed_reply = str(base.get("reply") or "").strip()
        self.replies: dict[str, str] = {}
        self.reply_order: list[str] = []
        self.done_msgs: set[str] = set()
        self.after_target = not bool(self.user_ids)
        self.seen_other_user = False
        self._stream_promoted = False

    def subscribe_request(self) -> dict[str, object]:
        req: dict[str, object] = {"op": "subscribe_chat"}
        if self.session_id:
            req["session_id"] = self.session_id
        return req

    def cur_text(self) -> str:
        return "\n\n".join(self.replies[m] for m in self.reply_order if self.replies.get(m, "").strip()).strip()

    def has_done_text(self) -> bool:
        return bool(self.cur_text() and self.done_msgs)

    def feed(self, rec: dict) -> tuple[bool, str | None, str]:
        """Process one decoded NDJSON frame -> (finished, text_or_err, outcome)."""
        rtype = rec.get("type")
        if rtype == "ready":
            return False, None, ""
        if rtype == "error":
            err = _redact_secrets(rec.get("error") or rec.get("message") or "").strip()
            return True, self.cur_text() or err or None, "error"
        if rtype != "chat_event":
            return False, None, ""
        ev = rec.get("event")
        if not isinstance(ev, dict) or ev.get("type") != "event":
            return False, None, ""
        payload = ev.get("payload")
        if not isinstance(payload, dict):
            return False, None, ""
        ev_chat = payload.get("session_id") or ev.get("session_id")
        ev_chat_str = str(ev_chat) if isinstance(ev_chat, str) else ""
        if self.session_id and ev_chat_str and ev_chat_str != self.session_id:
            return False, None, ""

        ev_name = str(ev.get("event") or "")
        msg_id = payload.get("message_id") or ev.get("message_id") or payload.get("id")
        msg_id = str(msg_id) if isinstance(msg_id, str) and msg_id else ""
        parent_id = payload.get("reply_to_message_id") or payload.get("parent_message_id")
        parent_id = str(parent_id) if isinstance(parent_id, str) and parent_id else ""

        if ev_name == "message.user":
            if self.user_ids and msg_id:
                self.seen_other_user = msg_id not in self.user_ids
                self.after_target = msg_id in self.user_ids
            elif not self.user_ids and (self.replies or self.done_msgs):
                self.seen_other_user = True
                self.after_target = False
            return False, None, ""

        if ev_name == "task.status":
            if (
                (parent_id and parent_id not in self.user_ids and parent_id not in self.replies)
                or (not parent_id and self.seen_other_user and not self.after_target)
            ):
                return False, None, ""
            st = str(payload.get("status") or "").lower()
            if st in _ERROR_TASK_STATUSES:
                err_msg = _redact_secrets(payload.get("error") or payload.get("message") or "").strip()
                return True, self.cur_text() or err_msg or None, "error"
            if st == "completed":
                return True, self.cur_text() or (self.seed_reply or None), "done"
            return False, None, ""

        if parent_id and parent_id not in self.user_ids and parent_id not in self.replies:
            return False, None, ""

        belongs = (
            (parent_id and (parent_id in self.user_ids or parent_id in self.replies))
            or (msg_id and msg_id in self.replies)
            or self.after_target
            or (not parent_id and not self.seen_other_user)
            or (not parent_id and bool(self.session_id) and ev_chat_str == self.session_id and not self.seen_other_user)
        )
        if not belongs:
            return False, None, ""

        if ev_name == "delta.text_append":
            delta = payload.get("text")
            if isinstance(delta, str) and delta:
                key = msg_id or "_stream"
                if key not in self.replies:
                    if len(self.replies) >= 64:
                        return False, None, ""
                    self.replies[key] = ""
                    self.reply_order.append(key)
                cur_len = len(self.replies[key])
                if cur_len < 32768:
                    self.replies[key] += delta[:32768 - cur_len]
        elif ev_name in ("delta.message_done", "message.assistant"):
            key = msg_id or "_stream"
            if msg_id and "_stream" in self.replies and msg_id not in self.replies and not self._stream_promoted:
                stream_prev = self.replies.pop("_stream")
                idx = self.reply_order.index("_stream")
                self.reply_order[idx] = msg_id
                self.replies[msg_id] = stream_prev
                self._stream_promoted = True
            prev = self.replies.get(key, "")
            full_txt = _extract_assistant_text(payload, msg_id or None, fallback=prev)
            if full_txt:
                if key not in self.replies:
                    if len(self.replies) >= 64:
                        return False, None, ""
                    self.reply_order.append(key)
                self.replies[key] = full_txt[:32768]
                self.done_msgs.add(key)
        return False, None, ""

    def finish_incomplete(self) -> tuple[str | None, str]:
        cur = self.cur_text()
        if cur and self.done_msgs:
            return cur, "done"
        return cur or None, "error"


def watch_completion_sync(
    baseline: dict | None = None,
    timeout_s: float | None = None,
    path: str | None = None,
) -> str | None:
    """Subscribe to Muse chat NDJSON events until the active turn finishes or timeout."""
    state = _ChatStreamState(baseline)
    target = path or sock_path()
    limit = float(watch_seconds() if timeout_s is None else max(1.0, float(timeout_s)))
    deadline = time.monotonic() + limit
    idle_quiet_s = 2.5

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(min(10.0, limit))
            s.connect(target)
            s.sendall(json.dumps(state.subscribe_request(), ensure_ascii=False).encode("utf-8") + b"\n")
            with s.makefile("rb") as f:
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    has_done = state.has_done_text()
                    s.settimeout(min(rem, idle_quiet_s if has_done else 15.0))
                    try:
                        raw_line = f.readline(4 * 1024 * 1024)
                    except socket.timeout:
                        if has_done:
                            return state.cur_text()
                        continue
                    if not raw_line:
                        break
                    try:
                        rec = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    finished, res_txt, outcome = state.feed(rec)
                    if finished:
                        return res_txt if outcome == "done" else None
    except (OSError, ValueError):
        pass

    final_txt, outcome = state.finish_incomplete()
    return final_txt if outcome == "done" else None


async def _watch_completion_async(
    baseline: dict | None = None,
    timeout_s: float | None = None,
    path: str | None = None,
) -> tuple[str | None, str]:
    state = _ChatStreamState(baseline)
    target = path or sock_path()
    limit = float(watch_seconds() if timeout_s is None else max(1.0, float(timeout_s)))
    deadline = time.monotonic() + limit
    idle_quiet_s = 6.0
    eof_retries = 0
    while deadline - time.monotonic() > 0:
        wr = None
        eof_hit = False
        try:
            rd, wr = await asyncio.wait_for(
                asyncio.open_unix_connection(target, limit=4 * 1024 * 1024),
                timeout=min(10.0, max(1.0, deadline - time.monotonic())),
            )
            wr.write(json.dumps(state.subscribe_request(), ensure_ascii=False).encode("utf-8") + b"\n")
            await asyncio.wait_for(wr.drain(), timeout=min(5.0, max(1.0, deadline - time.monotonic())))
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                has_done = state.has_done_text()
                step_to = min(rem, idle_quiet_s if has_done else 15.0)
                try:
                    raw_line = await asyncio.wait_for(rd.readline(), timeout=step_to)
                except asyncio.TimeoutError:
                    if has_done:
                        return state.cur_text(), "done"
                    continue
                if not raw_line:
                    eof_hit = True
                    break
                try:
                    rec = json.loads(raw_line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                finished, res_txt, outcome = state.feed(rec)
                if finished:
                    return res_txt, outcome
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError, asyncio.TimeoutError, asyncio.LimitOverrunError) as exc:
            log.debug("muse async watcher ended: %s", exc)
            eof_hit = True
        finally:
            if wr is not None:
                with contextlib.suppress(OSError, asyncio.TimeoutError):
                    wr.close()
                    await asyncio.wait_for(wr.wait_closed(), timeout=1.0)
        if state.has_done_text() or not eof_hit:
            break
        rem_after = deadline - time.monotonic()
        if eof_retries >= 3 or rem_after <= 3.0:
            break
        eof_retries += 1
        backoff = (1.5, 3.0, 6.0)[min(eof_retries - 1, 2)]
        await asyncio.sleep(min(backoff, rem_after - 1.0))
    return state.finish_incomplete()


def announce_sync(text: str, tag: str = "muse-done") -> bool:
    """Proactively announce completion via thinksmart-client /api/voice/say (loopback, no proxy)."""
    msg = clean_for_tts(text, max_chars=MAX_SPEAK_CHARS)
    if not msg:
        return False
    url = client_http_base() + "/api/voice/say"
    body = json.dumps({"text": msg, "tag": tag}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-TS-Internal": "1",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=3.0) as resp:
            return 200 <= getattr(resp, "status", 0) < 300
    except Exception as exc:
        log.warning("announce_sync failed: %s", exc)
        return False


def _friendly_error(err: str) -> str:
    low = str(err or "").lower()
    if "service_not_running" in low or "no such file" in low or "refused" in low:
        return "Muse 云电脑服务还没启动，请先在管理后台完成绑定后再试。"
    if "not paired" in low:
        return "Muse 还没有配对，请先在管理后台完成配对。"
    if "not connected" in low:
        # The service runs and is paired. Its cloud sleeps when idle, and only the phone app can always wake it.
        return "Muse 云端现在连不上，可能在休眠。请在手机上打开 Muse App 唤醒它，稍后再试。"
    if "timeout" in low:
        return "连接 Muse 云电脑超时了，请稍后再试。"
    if "another request" in low:
        return "Muse 正在回复上一条消息，请等一会再试。"
    return "Muse 云电脑暂时没法响应，请到管理后台查看状态。"


async def _speak_reply(
    conn: "ConnectionHandler",
    reply: str,
    gen: int,
    *,
    reserved_sid=None,
    tts_warm_task: asyncio.Task | None = None,
):
    from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO

    is_closing = getattr(conn, "_is_closing", None)
    deadline = asyncio.get_running_loop().time() + TTS_WAIT_SECONDS
    if turn_gen.stale(conn, gen) or (callable(is_closing) and is_closing()):
        return "aborted"
    if tts_warm_task is not None and not tts_warm_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(tts_warm_task), TTS_WAIT_SECONDS)
        except Exception as exc:
            log.warning("Muse prewarmed speech wait failed (%s)", type(exc).__name__)
    ensure_tts = getattr(conn, "_ensure_tts_ready", None)
    tts = getattr(conn, "tts", None)
    worker = getattr(tts, "tts_priority_thread", None)
    if callable(ensure_tts) and (tts is None or worker is None or not worker.is_alive()):
        # ConnectionHandler opens channels on the main loop and waits on a
        # worker thread. Its synchronous method has no timeout argument.
        try:
            await asyncio.wait_for(asyncio.to_thread(ensure_tts), TTS_WAIT_SECONDS)
        except Exception as exc:
            log.warning("Muse speech preparation failed (%s)", type(exc).__name__)
    while not getattr(conn, "tts", None) and asyncio.get_running_loop().time() < deadline:
        if turn_gen.stale(conn, gen) or (callable(is_closing) and is_closing()):
            return "aborted"
        await asyncio.sleep(0.1)
    if turn_gen.stale(conn, gen) or (callable(is_closing) and is_closing()):
        return "aborted"
    tts = getattr(conn, "tts", None)
    worker = getattr(tts, "tts_priority_thread", None)
    if tts is None or (worker is not None and not worker.is_alive()):
        return False

    sid = reserved_sid or uuid.uuid4().hex
    conn.sentence_id = sid
    turn_gen.bind(conn, sid, gen)
    conn.client_abort = False

    conn.tts.store_tts_text(sid, reply)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=sid,
            sentence_type=SentenceType.FIRST,
            content_type=ContentType.ACTION,
        )
    )
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=reply, sentence_id=sid)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=sid,
            sentence_type=SentenceType.LAST,
            content_type=ContentType.ACTION,
        )
    )
    return True


async def _finish_tts_fallback(conn: "ConnectionHandler", gen: int) -> None:
    if getattr(conn, "client_abort", False) or turn_gen.stale(conn, gen):
        return
    if callable(getattr(conn, "clearSpeakStatus", None)):
        conn.clearSpeakStatus()
    from core.handle.sendAudioHandle import send_tts_message
    await send_tts_message(conn, "stop", None)


def _spawn_watch_task(baseline: dict) -> None:
    _WATCH_TASKS[:] = [t for t in _WATCH_TASKS if not t.done()]
    while len(_WATCH_TASKS) >= MAX_WATCH_TASKS:
        oldest = _WATCH_TASKS.pop(0)
        oldest.cancel()

    base_copy = dict(baseline)
    ack = _acknowledgement(base_copy)
    reply_to = str(base_copy.get("_msg_ref") or ack.get("message_id") or "")
    target_sock = sock_path()
    limit_s = watch_seconds()

    async def _watch() -> None:
        final_text, outcome = await _watch_completion_async(base_copy, limit_s, target_sock)
        if not is_muse_plugin_enabled():
            return
        if outcome == "done":
            recorded = (final_text or "").strip() or "Muse 云电脑任务已完成。"
            await asyncio.to_thread(
                upsert_inbox_reply, recorded, "done", "async", reply_to=reply_to
            )
            spoken_src = clean_for_tts(f"Muse 任务完成了：{recorded}", max_chars=MAX_SPEAK_CHARS) or "Muse 云电脑任务已完成，请在大屏或手机 Muse 查看。"
            await asyncio.to_thread(announce_sync, spoken_src, "muse-done")
        else:
            err_body = _redact_secrets(final_text or "").strip()
            if not re.search(r"[\u4e00-\u9fff]", err_body):   # nothing, or technical English
                err_body = "Muse 云电脑任务未能完成或连接中断，请打开手机 Muse App 查看。"
            await asyncio.to_thread(
                upsert_inbox_reply, err_body, "error", "async", reply_to=reply_to
            )
            spoken_err = clean_for_tts(f"Muse 任务没有完成：{err_body}", max_chars=MAX_SPEAK_CHARS) or "Muse 任务没有完成，请打开手机 Muse 查看。"
            await asyncio.to_thread(announce_sync, spoken_err, "muse-done")

    task = asyncio.create_task(_watch())
    _WATCH_TASKS.append(task)

    def _on_done(done_t: asyncio.Task) -> None:
        if done_t in _WATCH_TASKS:
            _WATCH_TASKS.remove(done_t)
        if done_t.cancelled():
            return
        exc = done_t.exception()
        if exc is not None:
            log.warning("muse watch task failed: %s", exc)

    task.add_done_callback(_on_done)


async def handle(conn: "ConnectionHandler", text: str, *, gen: int | None = None) -> None:
    """Handle one voice turn routed to Meta Muse Cloud."""
    from core.handle.intentHandler import check_direct_exit
    from core.handle.sendAudioHandle import send_stt_message
    from core.utils.util import remove_punctuation_and_length

    # [ThinkSmart r106] 它在 asr.base 里：以前只到 sendAudioHandle 里找，一直是 None，插件关着时屏幕要干等 15 秒
    send_vad_event = (getattr(sys.modules.get("core.handle.sendAudioHandle"), "send_vad_event", None)
                      or getattr(sys.modules.get("core.providers.asr.base"), "send_vad_event", None))

    gen = turn_gen.current(conn) if gen is None else gen
    try:
        if not muse_allowed_for_conn(conn):
            conn.logger.bind(tag=TAG).warning("muse route rejected (plugin disabled or non-loopback peer)")
            if not turn_gen.stale(conn, gen) and callable(send_vad_event):
                await send_vad_event(conn, "empty")
            return

        if turn_gen.stale(conn, gen):
            return
        conn.client_abort = False

        plain = _unwrap_speaker_content(text).strip()
        _, filtered = remove_punctuation_and_length(plain)
        if filtered and await check_direct_exit(conn, filtered):
            return

        if turn_gen.stale(conn, gen):
            return

        try:
            await send_stt_message(conn, plain, gen=gen, route="muse")
        except TypeError:
            await send_stt_message(conn, plain, gen=gen)
        if getattr(conn, "client_abort", False) or turn_gen.stale(conn, gen):
            if not turn_gen.stale(conn, gen) and callable(getattr(conn, "clearSpeakStatus", None)):
                conn.clearSpeakStatus()
            return

        try:
            prompt = strip_muse_prefix(plain)
            prompt_len, _ = remove_punctuation_and_length(prompt)
            if not prompt or prompt_len == 0:
                res = await _speak_reply(conn, "Muse 在，请说出要交给云电脑处理的任务。", gen)
                if res is False:
                    await _finish_tts_fallback(conn, gen)
                return
            if len(prompt) > MAX_PROMPT_CHARS:
                prompt = prompt[:MAX_PROMPT_CHARS]

            request_started = time.monotonic()
            reserved_sid = None
            tts_warm_task = None
            ensure_tts = getattr(conn, "_ensure_tts_ready", None)
            tts_cur = getattr(conn, "tts", None)
            tts_worker = getattr(tts_cur, "tts_priority_thread", None)
            if callable(ensure_tts) and (tts_cur is None or tts_worker is None or not tts_worker.is_alive()):
                tts_warm_task = asyncio.create_task(asyncio.to_thread(ensure_tts))
                tts_warm_task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            prepare = getattr(getattr(conn, "tts", None), "prepare_muse_prefix", None)

            def offer(prefix):
                nonlocal reserved_sid
                if turn_gen.stale(conn, gen) or getattr(conn, "client_abort", False):
                    return
                prep_now = getattr(getattr(conn, "tts", None), "prepare_muse_prefix", None)
                if not callable(prep_now):
                    return
                reserved_sid = uuid.uuid4().hex
                prep_now(reserved_sid, prefix, gen)

            if send_chat_message is _ORIG_SEND_CHAT_MESSAGE:
                kwargs = {"on_prefix": offer} if _voice_ticket.get() and (callable(prepare) or tts_warm_task is not None) else {}
                resp = await send_chat_message_async(prompt, wait_seconds(), None, sock_path(), **kwargs)
            else:
                resp = await asyncio.to_thread(send_chat_message, prompt, wait_seconds(), None, sock_path())

            response_ms = round((time.monotonic() - request_started) * 1000)
            conn.logger.bind(tag=TAG).info(f"Voice timing assistant=muse response_ms={response_ms}")
            stale_after = turn_gen.stale(conn, gen) or getattr(conn, "client_abort", False)
            if not isinstance(resp, dict):
                resp = {"ok": False, "error": "invalid response"}

            if not resp.get("ok"):
                if stale_after:
                    return
                reply_tts = _friendly_error(str(resp.get("error") or ""))
                res = await _speak_reply(conn, reply_tts, gen, tts_warm_task=tts_warm_task)
                if res is False:
                    await _finish_tts_fallback(conn, gen)
                return

            ack = _acknowledgement(resp)
            msg_id = str(ack.get("message_id") or "") or f"mu-{uuid.uuid4().hex[:10]}"

            raw_reply = resp.get("reply")
            partial = bool(resp.get("partial"))

            if isinstance(raw_reply, str) and not partial:
                final_body = raw_reply.strip() or "Muse 任务已完成，但没有返回文本内容。"
                # Keep the durable inbox write, but let speech preparation
                # overlap the file lock and fsync on the device's eMMC.
                saving = asyncio.create_task(asyncio.to_thread(
                    _append_voice_turn, prompt, final_body, "done", msg_id))
                saving.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                try:
                    if stale_after or turn_gen.stale(conn, gen) or getattr(conn, "client_abort", False):
                        return
                    spoken = clean_for_tts(final_body) or "Muse 已返回结果，请在大屏或手机 Muse 查看。"
                    extra = {"reserved_sid": reserved_sid} if reserved_sid else {}
                    res = await _speak_reply(conn, spoken, gen, tts_warm_task=tts_warm_task, **extra)
                finally:
                    with contextlib.suppress(Exception):
                        await asyncio.shield(saving)
                if res is False:
                    await _finish_tts_fallback(conn, gen)
                return

            # Still answering or timed out waiting for final reply: acknowledge now & watch in background
            partial_note = raw_reply.strip() if isinstance(raw_reply, str) and raw_reply.strip() else "任务已送达 Muse 云电脑，后台处理中…"
            await asyncio.to_thread(_append_voice_turn, prompt, partial_note, "running", msg_id)
            _spawn_watch_task({**resp, "_msg_ref": msg_id})
            if stale_after:
                return
            ack_tts = "收到，Muse 云电脑正在后台帮你处理，完成后我会自动语音播报给你，手机 Muse 也能同步看到进度。"
            res = await _speak_reply(conn, ack_tts, gen, tts_warm_task=tts_warm_task)
            if res is False:
                await _finish_tts_fallback(conn, gen)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            conn.logger.bind(tag=TAG).error(f"muse_bridge handle error: {exc}")
            await _finish_tts_fallback(conn, gen)
    finally:
        if not turn_gen.stale(conn, gen) and not getattr(conn, "_client_listening", False):
            conn._wake_route = "default"
