#!/opt/thinksmart-addons/venv/bin/python
"""联想 View 管理后台 — thinksmart-admin（2026-11-20，Mac 上的 Claude）。

一个页面管全部：可视对讲、留言板、倒数日、学习陪伴、拍照讲题这几页本来就由 thinksmart-intercom 提供，
后台页面把它们嵌进来。本服务只补上它们原来没有的两样：
  * 本地歌曲：列出本机（/home/ubuntu/Music 和小智的音乐文件夹）和 U 盘里的歌；上传、下载、试听、改名、
    移动、删除（7 天内可在「最近删除」里恢复）；在家里大屏上播放。
  * Clash（mihomo）：模式、节点选择和测速、连接、规则集；完整面板 MetaCubeXD 也从这里打开。
    mihomo 的密钥只在本服务里，由本服务代为加到请求上，浏览器拿不到。

只监听 127.0.0.1:8097，入口是 thinksmart-intercom 的 /admin/ 转发（和对讲页同一个网址）。访问控制规则：
和远程可视一样只有两种进法——连上指定的 VPS 节点（https://203.0.113.10:18443/admin/，VPS 只对节点开放），
或者家里局域网（http://<设备局域网 IP>:18091/admin/）；intercom 只放行隧道和私网来源，本服务再按 X-TS-Peer 核一遍。
密码可选：默认不设（和远程可视一样）；用 /usr/local/sbin/thinksmart-set-admin-password 设了以后才要登录，
只存 scrypt 哈希（输入不回显，不进日志）；输入空行就取消密码。
"""
from __future__ import annotations
import argparse
import asyncio
import atexit
import base64
import concurrent.futures
import contextlib
import copy
import errno
import fcntl
import gzip
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
try:
    threading.stack_size(1048576)
except (RuntimeError, ValueError):
    pass
import time
import unicodedata
import urllib.parse
import urllib.request
import wave
from pathlib import Path

try:
    import yaml as _yaml
except ImportError:
    if '/usr/lib/python3/dist-packages' not in sys.path:
        sys.path.append('/usr/lib/python3/dist-packages')
    try:
        import yaml as _yaml
    except ImportError:
        _yaml = None

import aiohttp
from aiohttp import web, WSMsgType
from thinksmart_chat import prepare_chat
from thinksmart_http import accepts_gzip, etag_matches
from yarl import URL

for _plg_dir in ('/usr/local/bin', str(Path(__file__).resolve().parents[1] / 'system' / 'bin')):
    if os.path.isdir(_plg_dir) and _plg_dir not in sys.path:
        sys.path.insert(0, _plg_dir)
try:
    import thinksmart_plugins as _ts_plugins
except Exception:
    _ts_plugins = None
try:
    import thinksmart_themes as _ts_themes
except Exception:
    _ts_themes = None
try:
    import thinksmart_photos as _ts_photos
except Exception:
    _ts_photos = None
try:
    import thinksmart_ota as _ts_ota
except Exception:
    _ts_ota = None
try:
    import thinksmart_wakeword as _ts_wk
except Exception:
    _ts_wk = None
try:
    import thinksmart_tz as _ts_tz
except Exception:
    _ts_tz = None
try:
    import thinksmart_muse_policy as _ts_muse_policy
except Exception:
    _ts_muse_policy = None
try:
    import thinksmart_muse_ops as _ts_muse_ops
except Exception:
    _ts_muse_ops = None
try:
    import thinksmart_muse_storage as _ts_muse_storage
except ImportError:
    _ts_muse_storage = None

logging.basicConfig(level=logging.INFO, format='%(levelname)s admin: %(message)s')
log = logging.getLogger('admin')

_URL_SECRET_RE = re.compile(r'((?:https?|wss?)://)(?:[^/\s@]+@)?([^\s/\'"<>)\]]+)(?:/[^\s\'"<>)\]]*)?', re.I)
_AUTH_TOKEN_RE = re.compile(r'(Bearer\s+)[A-Za-z0-9._~+/=-]+|\bsk-[A-Za-z0-9.*_-]{6,}|\bmgst_[A-Za-z0-9_-]{6,}', re.I)


def _redact_err(text: object, *secrets: str) -> str:
    s = str(text or '')
    for sec in secrets:
        if sec and len(sec) >= 6 and sec not in ('none', 'local'):
            s = s.replace(sec, '***')
    s = _URL_SECRET_RE.sub(r'\1\2/...', s)
    s = _AUTH_TOKEN_RE.sub(lambda m: (m.group(1) + '***') if m.group(1) else ('mgst_***' if m.group(0).lower().startswith('mgst_') else 'sk-***'), s)
    return s


def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default))


PORT = int(os.environ.get('ADMIN_PORT', '8097'))
BIND = os.environ.get('ADMIN_BIND', '127.0.0.1')
STATE_DIR = _env_path('ADMIN_STATE', '/var/lib/thinksmart-admin')
UI_DIR = _env_path('ADMIN_UI_DIR', '/usr/local/share/thinksmart-admin')
MUSIC_LOCAL = _env_path('ADMIN_MUSIC_LOCAL', '/home/ubuntu/Music')
MUSIC_HUB = _env_path('ADMIN_MUSIC_HUB', '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/music')
MUSIC_USB = _env_path('ADMIN_MUSIC_USB', '/mnt/usb')
USB_ASSUME_MOUNTED = os.environ.get('ADMIN_USB_ASSUME_MOUNTED') == '1'     # tests only
MIHOMO_API = os.environ.get('ADMIN_MIHOMO_API', 'http://127.0.0.1:9090').rstrip('/')
MIHOMO_CFG = _env_path('ADMIN_MIHOMO_CFG', '/etc/mihomo/config.yaml')
# /etc/mihomo 只有 root 能进，systemd 把里面的 ui 只读挂到这里给本服务（见 thinksmart-admin.service）
MIHOMO_UI = _env_path('ADMIN_MIHOMO_UI', '/run/thinksmart-admin/clash-ui')
QQ_API = os.environ.get('ADMIN_QQ_API', 'http://127.0.0.1:8091').rstrip('/')
HUB_DIR = _env_path('ADMIN_HUB_DIR', '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server')
HUB_PY = _env_path('ADMIN_HUB_PY', '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/.venv/bin/python')
HUB_API = os.environ.get('ADMIN_HUB_API', 'http://127.0.0.1:16688').rstrip('/')
HOME_STATE = _env_path('ADMIN_HOME_STATE', '/var/lib/thinksmart-home')
HOME_API = os.environ.get('ADMIN_HOME_API', 'http://127.0.0.1:8095').rstrip('/')
STUDY_STATE = _env_path('ADMIN_STUDY_STATE', '/var/lib/thinksmart-study')
STUDY_API = os.environ.get('ADMIN_STUDY_API', 'http://127.0.0.1:8093').rstrip('/')
TUTOR_STATE = _env_path('ADMIN_TUTOR_STATE', '/var/lib/thinksmart-tutor')
TUTOR_API = os.environ.get('ADMIN_TUTOR_API', 'http://127.0.0.1:8096').rstrip('/')
MONITOR_STATE = _env_path('ADMIN_MONITOR_STATE', '/var/lib/thinksmart-monitor')
MONITOR_API = os.environ.get('ADMIN_MONITOR_API', 'http://127.0.0.1:8092').rstrip('/')
CLIENT_API = os.environ.get('ADMIN_CLIENT_API', 'http://127.0.0.1:8090').rstrip('/')


def _read_ota_version_summary(sys_upd: dict | None = None) -> tuple[str, str]:
    """Return (system_current, system_available), falling back to GitHub OTA state."""
    su = sys_upd if isinstance(sys_upd, dict) else {}
    ota_ver = ''
    ota_avail = ''
    with contextlib.suppress(Exception):
        ota_dir = _ts_ota.ota_state_dir() if _ts_ota is not None else _env_path('THINKSMART_OTA_STATE_DIR', '/var/lib/thinksmart-ota')
        if (ota_dir / 'installed.json').is_file():
            ota_inst = _ts_ota.load_installed_version(ota_dir) if _ts_ota is not None else read_json(ota_dir / 'installed.json', {})
            ota_st = _ts_ota.load_ota_state(ota_dir) if _ts_ota is not None else read_json(ota_dir / 'state.json', {})
            if isinstance(ota_inst, dict):
                ota_ver = str(ota_inst.get('version') or '').strip()
                raw_chk = ota_st.get('check') if isinstance(ota_st, dict) else None
                if isinstance(raw_chk, dict) and (
                    str(raw_chk.get('local_commit') or '').lower(),
                    str(raw_chk.get('local_version') or ''),
                ) == (
                    str(ota_inst.get('commit') or '').lower(),
                    ota_ver,
                ) and raw_chk.get('available'):
                    ota_avail = str(raw_chk.get('version') or raw_chk.get('short') or 'new').strip()
    sys_cur = str(su.get('current') or '').strip() or ota_ver
    sys_avail = (str(su.get('available') or '').strip() if su.get('available') else '') or ota_avail
    return sys_cur, sys_avail


def _display_api_base() -> str:
    if _ts_plugins is not None:
        with contextlib.suppress(Exception):
            if not _ts_plugins.is_plugin_enabled('monitor'):
                return CLIENT_API
    return MONITOR_API


def _photos_plugin_enabled() -> bool:
    if _ts_plugins is None:
        return True
    try:
        return bool(_ts_plugins.is_plugin_enabled('photos'))
    except Exception:
        return True


def _require_photos_plugin() -> None:
    if not _photos_plugin_enabled():
        raise ApiError('「电子相框」还关着，先到「设置 → 功能开关」里打开', 409)
INTERCOM_API = os.environ.get('ADMIN_INTERCOM_API', 'http://127.0.0.1:18091').rstrip('/')
CLIENT_CFG = _env_path('ADMIN_CLIENT_CFG', '/home/ubuntu/.config/thinksmart-client/config.json')
CLIENT_ALARMS_PATH = _env_path(
    'ADMIN_CLIENT_ALARMS',
    '/home/ubuntu/.local/share/thinksmart-client/alarms/alarms.json'
    if 'ADMIN_CLIENT_CFG' not in os.environ
    else str(CLIENT_CFG.parent / 'alarms.json'),
)
CLIENT_SOUNDS_DIR = _env_path('ADMIN_CLIENT_SOUNDS_DIR', '/opt/thinksmart/client/current/web/sounds')
QQ_CFG_DIR = _env_path('ADMIN_QQ_CFG_DIR', '/home/ubuntu/.config/thinksmart-qqmusic')
QW_CFG_DIR = _env_path(
    'ADMIN_QW_CFG_DIR',
    '/home/ubuntu/.config/thinksmart-qweather'
    if not any(k in os.environ for k in ('ADMIN_HOME_STATE', 'ADMIN_QQ_CFG_DIR', 'ADMIN_STATE'))
    else str(HOME_STATE.parent / 'qweather'),
)
UPDATE_STATE = _env_path('ADMIN_UPDATE_STATE', '/var/lib/thinksmart-update')
RESTORE_BACKUP_DIR = _env_path('ADMIN_RESTORE_BACKUP_DIR', str(STATE_DIR / 'restore-backups'))
FAILOVER_STATUS_PATH = _env_path('ADMIN_FAILOVER_STATUS', f'/run/user/{os.getuid()}/thinksmart-failover.json')
FAILOVER_SET_SCRIPT = _env_path('ADMIN_FAILOVER_SCRIPT', '/usr/local/sbin/thinksmart-set-failover-keys')
MUSE_CTL = os.environ.get('ADMIN_MUSE_CTL', '/usr/local/sbin/thinksmart-muse-ctl')
MUSE_CTL_SOCK = os.environ.get('ADMIN_MUSE_CTL_SOCK', '/run/thinksmart-muse-ctl.sock')
MUSE_INBOX_FILE = _env_path('ADMIN_MUSE_INBOX', '/var/lib/thinksmart-muse/inbox.json')
MUSE_SOCK_PATH = os.environ.get('ADMIN_MUSE_SOCK', '/run/musegadget/musegadget.sock')
MUSE_DEFAULT_WAKE_WORD = 'n ǐ h ǎo m iù s ī @你好缪斯'
MUSE_SDK_TOKEN_RE = re.compile(r'^mgst_[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$')
MUSE_SDK_TOKEN_EXTRACT_RE = re.compile(r"(?:^|[\s='\"`])(mgst_[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048])(?:$|[\s'\"`])")
MUSE_MGST_FRAG_RE = re.compile(r"mgst_[^\s'\"`=;]+")
STORAGE_MAINT_SCRIPT = _env_path('ADMIN_STORAGE_MAINT', '/usr/local/sbin/thinksmart-storage-maint')
SYNC_STATS_PATH = _env_path('ADMIN_SYNC_STATS', '/var/backups/.thinksmart-sync-stats.json')
STORAGE_WARN_BYTES = int(os.environ.get('ADMIN_STORAGE_WARN_BYTES', str(800 * 1024 * 1024)))
METASO_TEST_URL = os.environ.get('ADMIN_METASO_URL', 'https://metaso.cn/api/v1/search')
AMAP_TEST_URL = os.environ.get('ADMIN_AMAP_URL', 'https://restapi.amap.com/v3/geocode/geo')
SILICONFLOW_TTS_URL = os.environ.get('ADMIN_SILICONFLOW_TTS_URL', 'https://api.siliconflow.cn/v1/audio/speech')
NEWSNOW_API_URL = os.environ.get('ADMIN_NEWSNOW_URL', 'https://newsnow.busiyi.world/api/s?id=')
OPEN_METEO_GEO_URL = os.environ.get('ADMIN_OPEN_METEO_GEO_URL', 'https://geocoding-api.open-meteo.com/v1/search')
OPEN_METEO_FORECAST_URL = os.environ.get('ADMIN_OPEN_METEO_FORECAST_URL', 'https://api.open-meteo.com/v1/forecast')
QWEATHER_PROTO = 'https'
RESERVE_SYSTEM = int(os.environ.get('ADMIN_RESERVE_BYTES', str(1024 ** 3)))   # 系统盘至少留 1 GB
RESERVE_USB = 32 * 1024 ** 2
MAX_UPLOAD = 1024 ** 3
TRASH_DIR = '.thinksmart-trash'          # 放在各自的歌曲文件夹里（同一个挂载点才能直接改名移过去）
INCOMING_DIR = '.incoming'               # 正在上传、导入的临时文件放这里：歌曲文件夹本身只在歌真正进来或删掉时才变（大屏据此刷新歌单）
TRASH_DAYS = 7
# 和 thinksmart-qqmusic 的 AUDIO_EXTS 一致：传上来的歌大屏都能播
AUDIO_EXTS = ('.mp3', '.flac', '.wav', '.m4a', '.aac', '.ogg', '.opus', '.wma')
MIME = {'.mp3': 'audio/mpeg', '.flac': 'audio/flac', '.wav': 'audio/wav', '.m4a': 'audio/mp4',
        '.aac': 'audio/aac', '.ogg': 'audio/ogg', '.opus': 'audio/ogg', '.wma': 'audio/x-ms-wma'}
ROOT_LABEL = {'local': '本机', 'hub': '本机', 'usb': 'U盘'}
COOKIE = 'ts_admin'
COOKIE_WAN = 'ts_wan'
WAN_PUBLIC_URL = os.environ.get('ADMIN_WAN_URL', '').strip()


def _wan_public_url() -> str:
    return os.environ.get('ADMIN_WAN_URL', '').strip()
DEFAULT_NEZHA_HOST = os.environ.get('ADMIN_DEFAULT_NEZHA_HOST', 'https://nezha.example.com')
DEFAULT_HOME_CITY = os.environ.get('WEATHER_DEFAULT_CITY', '北京')
DEFAULT_EXTRA_CITIES = ('上海', '广州', '深圳')
LONG_SESSION = 90 * 86400
SHORT_SESSION = 12 * 3600
MIN_PASSWORD = 4
NO_STORE = {'Cache-Control': 'no-store'}

THEME_SHOT_RE = re.compile(r'theme-[a-z0-9_]{1,24}-(?:land|port)-(?:dark|light)\.webp')
PAGE_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; media-src 'self' blob: data:; connect-src 'self' ws: wss:; frame-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
# 完整面板（MetaCubeXD）：分组图标是外部图片；别的外部请求一律不放行
CLASH_UI_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob: https:; font-src 'self' data:; connect-src 'self' ws: wss:; "
                "frame-ancestors 'self'; base-uri 'self'; form-action 'self'; worker-src 'self' blob:")


class ApiError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.msg = msg
        self.status = status


_COMPACT_JSON_ENC = json.JSONEncoder(ensure_ascii=False, separators=(',', ':')).encode


def jok(**kw):
    raw = _COMPACT_JSON_ENC({'ok': True, **kw}).encode('utf-8')
    return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode('ascii').rstrip('=')


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))


def fmt_size(n: float) -> str:
    n = float(max(0, n))
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit in ('B', 'KB') else f'{n:.1f} {unit}'
        n /= 1024
    return f'{n:.1f} GB'


def write_private_json(path: Path, data) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise OSError(f'Refusing symlink path: {path}')
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{secrets.token_hex(4)}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        if path.is_symlink():
            raise OSError(f'Refusing symlink target: {path}')
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def state_file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_p = path.with_name(f'.{path.name}.lock')
    fd = os.open(lock_p, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_json(path: Path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# ============================== 登录 ==============================
SCRYPT_N, SCRYPT_R, SCRYPT_P = 1 << 14, 8, 1


def clean_username(raw) -> str:
    u = str(raw or '').strip()
    if not u or len(u) > 64 or any(ord(c) < 32 or c.isspace() or c in ':/\\' for c in u):
        raise ApiError('管理账号应为 1～64 位可见字符（不能含空格、冒号或斜杠）')
    return u


def hash_password(pw: str, username: str = 'admin') -> dict:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode('utf-8'), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                        maxmem=64 * 1024 * 1024, dklen=32)
    return {'v': 1, 'algo': 'scrypt', 'n': SCRYPT_N, 'r': SCRYPT_R, 'p': SCRYPT_P,
            'username': clean_username(username),
            'salt': _b64e(salt), 'hash': _b64e(dk), 'set_at': int(time.time())}


def verify_password(pw: str, rec) -> bool:
    try:
        if not isinstance(rec, dict) or rec.get('algo') != 'scrypt':
            return False
        n, r, p = int(rec['n']), int(rec['r']), int(rec['p'])
        if not (1 << 10 <= n <= 1 << 17 and 1 <= r <= 16 and 1 <= p <= 4):
            return False
        want = _b64d(rec['hash'])
        got = hashlib.scrypt(pw.encode('utf-8'), salt=_b64d(rec['salt']), n=n, r=r, p=p,
                             maxmem=64 * 1024 * 1024, dklen=len(want))
        return hmac.compare_digest(got, want)
    except (KeyError, ValueError, TypeError):
        return False


def _file_sig(p: Path):
    try:
        st = p.stat()
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _mark_auth_initialized(state_dir: Path):
    marker = state_dir / '.auth_initialized'
    with contextlib.suppress(OSError):
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not marker.is_symlink():
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            os.close(fd)


class Auth:
    """auth.json = 账号与密码哈希；sessions.json = 已登录设备（只存 token 的 sha256）。两份都可能被设置密码的命令改掉，用时按 mtime 重读。"""

    def __init__(self, state_dir: Path):
        self.auth_path = state_dir / 'auth.json'
        self.sess_path = state_dir / 'sessions.json'
        self._lock = threading.RLock()
        self._sess = {}
        self._sig = 'unset'
        self._rec = (None, None)

    def record(self):
        """密码是可选的：没设时和远程可视一样只靠网络限制（VPS 节点或局域网）；设了就要登录。"""
        with self._lock:
            sig = _file_sig(self.auth_path)
            if sig != self._rec[0]:
                rec = read_json(self.auth_path, None) if sig else None
                self._rec = (sig, rec if isinstance(rec, dict) and rec.get('hash') else None)
            return self._rec[1]

    def username(self) -> str:
        rec = self.record()
        u = str((rec or {}).get('username') or '').strip()
        return u or 'admin'

    def _load(self):
        with self._lock:
            sig = _file_sig(self.sess_path)
            if sig != self._sig:
                data = read_json(self.sess_path, {})
                self._sess = data if isinstance(data, dict) else {}
                self._sig = sig

    def _save(self):
        with self._lock:
            write_private_json(self.sess_path, self._sess)
            self._sig = _file_sig(self.sess_path)

    def create(self, remember: bool, ua: str):
        with self._lock:
            self._load()
            now = int(time.time())
            token = secrets.token_urlsafe(32)
            ttl = LONG_SESSION if remember else SHORT_SESSION
            self._sess[hashlib.sha256(token.encode()).hexdigest()] = {
                'created': now, 'seen': now, 'ttl': ttl, 'ua': (ua or '')[:160]}
            if len(self._sess) > 30:
                for k, _v in sorted(self._sess.items(), key=lambda kv: kv[1].get('seen', 0))[:len(self._sess) - 30]:
                    self._sess.pop(k, None)
            self._save()
            return token, ttl

    def check(self, token):
        if not token or not isinstance(token, str) or len(token) > 200:
            return None
        with self._lock:
            self._load()
            key = hashlib.sha256(token.encode()).hexdigest()
            s = self._sess.get(key)
            if not isinstance(s, dict):
                return None
            now = int(time.time())
            try:
                seen, ttl = int(s.get('seen', 0)), int(s.get('ttl', SHORT_SESSION))
            except (TypeError, ValueError):
                return None
            if now - seen > ttl:
                self._sess.pop(key, None)
                with contextlib.suppress(OSError):
                    self._save()
                return None
            if now - seen > 600:
                s['seen'] = now
                with contextlib.suppress(OSError):
                    self._save()
            return dict(s)

    def revoke(self, token):
        with self._lock:
            self._load()
            if token and self._sess.pop(hashlib.sha256(token.encode()).hexdigest(), None) is not None:
                self._save()

    def purge_expired(self, now: int | None = None) -> int:
        cur = int(time.time()) if now is None else int(now)
        with self._lock:
            self._load()
            if not self._sess:
                return 0
            expired = []
            for k, s in self._sess.items():
                if not isinstance(s, dict):
                    expired.append(k)
                    continue
                try:
                    seen, ttl = int(s.get('seen', 0)), int(s.get('ttl', SHORT_SESSION))
                except (TypeError, ValueError):
                    expired.append(k)
                    continue
                if cur - seen > ttl:
                    expired.append(k)
            if not expired:
                return 0
            for k in expired:
                self._sess.pop(k, None)
            with contextlib.suppress(OSError):
                self._save()
            return len(expired)

    def revoke_all(self, keep_token=None):
        with self._lock:
            self._load()
            keep = hashlib.sha256(keep_token.encode()).hexdigest() if keep_token else None
            self._sess = {k: v for k, v in self._sess.items() if k == keep}
            self._save()

    def clear_all(self):
        with self._lock:
            for p in (self.sess_path, self.auth_path):
                with contextlib.suppress(FileNotFoundError):
                    p.unlink()
            _mark_auth_initialized(self.auth_path.parent)
            self._sess = {}
            self._sig = 'unset'
            self._rec = (None, None)

    def enable_password(self, rec: dict, ua: str):
        with self._lock:
            write_private_json(self.sess_path, {})
            self._sess = {}
            self._sig = _file_sig(self.sess_path)
            write_private_json(self.auth_path, rec)
            _mark_auth_initialized(self.auth_path.parent)
            self._rec = (_file_sig(self.auth_path), rec)
            return self.create(True, ua)

    def set_password_record(self, rec: dict, keep_token=None):
        with self._lock:
            self.revoke_all(keep_token=keep_token)
            write_private_json(self.auth_path, rec)
            _mark_auth_initialized(self.auth_path.parent)
            self._rec = (_file_sig(self.auth_path), rec)

    def count(self) -> int:
        with self._lock:
            self._load()
            return len(self._sess)


class Limiter:
    """输错密码的限速：同一来源 10 分钟内错 5 次先停一停；所有来源合计错 30 次也停。"""
    WINDOW = 600
    PER_KEY = 5
    GLOBAL = 30

    def __init__(self):
        self.keys = {}
        self.glob = []

    def wait(self, key: str) -> int:
        now = time.time()
        self.glob = [t for t in self.glob if now - t < self.WINDOW]
        lst = [t for t in self.keys.get(key, []) if now - t < self.WINDOW]
        if lst:
            self.keys[key] = lst
        else:
            self.keys.pop(key, None)
        w = 0.0
        if len(lst) >= self.PER_KEY:
            w = max(w, lst[-self.PER_KEY] + self.WINDOW - now)
        if len(self.glob) >= self.GLOBAL:
            w = max(w, self.glob[-self.GLOBAL] + self.WINDOW - now)
        return int(w) + 1 if w > 0 else 0

    def fail(self, key: str):
        now = time.time()
        self.keys.setdefault(key, []).append(now)
        self.glob.append(now)
        if len(self.keys) > 500:
            self.keys = dict(list(self.keys.items())[-200:])

    def holding(self) -> bool:
        """10 分钟内有人输错过密码：这时不能休眠，一睡就忘了错过几次，限速等于提前解除（r109）。"""
        return bool(self.glob) and time.time() - self.glob[-1] < self.WINDOW

    def ok(self, key: str):
        self.keys.pop(key, None)

    def clear_prefix(self, prefix: str):
        for k in [x for x in self.keys if x.startswith(prefix)]:
            self.keys.pop(k, None)


class WanGate:
    """wan_access.json = 公网外网访问开关（默认关闭，仅在后台按钮开启后放行）。"""

    def __init__(self, state_dir: Path):
        self.path = state_dir / 'wan_access.json'
        self._lock = threading.RLock()
        self._sig = 'unset'
        self._enabled = False

    def enabled(self) -> bool:
        with self._lock:
            sig = _file_sig(self.path)
            if sig != self._sig:
                data = read_json(self.path, {}) if sig else {}
                self._enabled = bool(data.get('enabled')) if isinstance(data, dict) else False
                self._sig = sig
            return self._enabled

    def set_enabled(self, on: bool) -> dict:
        with self._lock:
            rec = {'enabled': bool(on), 'updated_at': int(time.time())}
            write_private_json(self.path, rec)
            self._sig = _file_sig(self.path)
            self._enabled = bool(on)
            return rec


_PROXY_SECRET_CACHE = {'path': '', 'sig': None, 'val': ''}


def _get_proxy_secret() -> str:
    cd = os.environ.get('CREDENTIALS_DIRECTORY')
    if not cd:
        return ''
    p = Path(cd) / 'proxy.secret'
    ps = str(p)
    try:
        st = p.stat()
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return ''
    if _PROXY_SECRET_CACHE['path'] != ps or _PROXY_SECRET_CACHE['sig'] != sig:
        val = ''
        with contextlib.suppress(OSError, ValueError):
            if stat.S_ISREG(st.st_mode) and st.st_size <= 512:
                val = p.read_text(encoding='utf-8', errors='ignore').strip()
        _PROXY_SECRET_CACHE['path'] = ps
        _PROXY_SECRET_CACHE['sig'] = sig
        _PROXY_SECRET_CACHE['val'] = val
    return _PROXY_SECRET_CACHE['val']


def _trusted_proxy(request) -> bool:
    sec = _get_proxy_secret()
    if not sec:
        return True
    got = (request.headers.get('X-TS-Proxy-Secret') or '').strip()
    return bool(got and hmac.compare_digest(got, sec))


def client_key(request) -> str:
    """限速按访问者算：隧道来的用 nginx 给的 IP（intercom 只对隧道来的保留这两个头），局域网直连的用连接地址。"""
    h = request.headers
    if not _trusted_proxy(request):
        return 'wan:direct' if is_wan_request(request) else 'direct'
    ip = ((h.get('X-Real-IP') or '').strip() or (h.get('X-Forwarded-For') or '').split(',')[-1].strip()
          or (h.get('X-TS-Peer') or '').strip())
    prefix = 'wan:' if is_wan_request(request) else ''
    return f'{prefix}{ip or "direct"}'[:64]


# 访问控制规则：默认仅限局域网并强制账号密码登录；仅当管理员私密配置了 ADMIN_VPN_TUNNEL_NETS 时才允许对应 :18443 隧道节点免密
_LAN_NETS = ('127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '::1/128', 'fe80::/10', 'fc00::/7')
_DEFAULT_VPN_TUNNEL_NETS = ()


def _vpn_tunnel_nets() -> tuple[str, ...]:
    extra = tuple(
        n.strip() for n in os.environ.get('ADMIN_VPN_TUNNEL_NETS', '').split(',')
        if n.strip()
    )
    return _DEFAULT_VPN_TUNNEL_NETS + extra


def _vpn_tunnel_ports() -> frozenset[int]:
    ports = {18443}
    for tok in os.environ.get('ADMIN_VPN_TUNNEL_PORTS', '').split(','):
        tok = tok.strip()
        if tok.isdigit():
            p = int(tok)
            if 1024 <= p <= 65535:
                ports.add(p)
    vps_u = os.environ.get('ADMIN_VPS_URL', '').strip()
    if vps_u:
        try:
            pu = urllib.parse.urlsplit(vps_u)
            if pu.scheme == 'https' and pu.port and 1024 <= pu.port <= 65535:
                ports.add(pu.port)
        except ValueError:
            pass
    return frozenset(ports)


_VPN_TUNNEL_NETS = _vpn_tunnel_nets()
_LAN_URL_CACHE = {'ts': 0.0, 'val': ''}


def _detect_lan_admin_url() -> str:
    env_u = os.environ.get('ADMIN_LAN_URL', '').strip()
    if env_u:
        return env_u
    now_m = time.monotonic()
    if _LAN_URL_CACHE['ts'] > 0 and (now_m - _LAN_URL_CACHE['ts']) < 15.0:
        return _LAN_URL_CACHE['val']
    ip_found = ''
    skip_ips: set[str] = set()
    skip_pfx = (
        'lo', 'tun', 'tap', 'utun', 'meta', 'mihomo', 'clash', 'singbox',
        'zt', 'cni', 'wg', 'tailscale', 'docker', 'veth', 'br-', 'virbr', 'usb',
    )
    try:
        out = subprocess.check_output(['ip', '-4', '-o', 'addr', 'show', 'up'], text=True, timeout=1.5, stderr=subprocess.DEVNULL)
        cands = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4 or parts[2] != 'inet':
                continue
            iface = parts[1].rstrip(':').split('@', 1)[0].lower()
            ip_s = parts[3].split('/', 1)[0]
            ip_o = _parse_ip(ip_s)
            if iface.startswith(skip_pfx):
                if ip_o is not None:
                    skip_ips.add(str(ip_o))
                continue
            if ip_o is None or ip_o.is_loopback or ip_o.is_link_local or not ip_o.is_private:
                continue
            if _ip_in_nets(str(ip_o), ('100.64.0.0/10', '198.18.0.0/15')):
                skip_ips.add(str(ip_o))
                continue
            prio = 0 if iface.startswith(('wlan', 'wlp', 'eth', 'enp', 'end')) else 1
            cands.append((prio, str(ip_o)))
        if cands:
            cands.sort(key=lambda x: x[0])
            ip_found = cands[0][1]
    except Exception:
        pass
    if not ip_found:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.5)
            try:
                s.connect(('223.5.5.5', 80))
                cand = s.getsockname()[0]
            finally:
                s.close()
            ip_o = _parse_ip(cand)
            if (
                ip_o is not None
                and ip_o.is_private
                and not ip_o.is_loopback
                and not ip_o.is_link_local
                and str(ip_o) not in skip_ips
                and not _ip_in_nets(str(ip_o), ('100.64.0.0/10', '198.18.0.0/15'))
            ):
                ip_found = str(ip_o)
        except OSError:
            pass
    val = f'http://{ip_found}:18091/admin/' if ip_found else ''
    _LAN_URL_CACHE['ts'] = now_m
    _LAN_URL_CACHE['val'] = val
    return val


def _gemini_enabled() -> bool:
    return os.environ.get('THINKSMART_ENABLE_GEMINI', '0') == '1'


def _parse_ip(raw: str):
    try:
        ip = ipaddress.ip_address(str(raw or '').split('%', 1)[0].strip())
    except ValueError:
        return None
    return ip.ipv4_mapped if getattr(ip, 'ipv4_mapped', None) is not None else ip


def _ip_in_nets(raw: str, nets) -> bool:
    ip = _parse_ip(raw)
    return bool(ip is not None and any(ip in ipaddress.ip_network(n) for n in nets))


def _is_loopback(raw: str) -> bool:
    ip = _parse_ip(raw)
    return bool(ip is not None and ip.is_loopback)


def peer_ok(peer: str) -> bool:
    return _ip_in_nets(peer, _LAN_NETS)


def _has_wan_header(h) -> bool:
    vals = h.getall('X-TS-WAN', ()) if hasattr(h, 'getall') else (
        (h.get('X-TS-WAN'),) if h.get('X-TS-WAN') is not None else ()
    )
    return any(part.strip() not in ('', '0') for raw in vals for part in str(raw).split(','))


def is_wan_request(request) -> bool:
    h = request.headers
    if not _trusted_proxy(request):
        return _has_wan_header(h)
    peer = h.get('X-TS-Peer')
    if peer is not None and not peer_ok(peer):
        return True
    return _has_wan_header(h)


def _hdr_values(h, name: str) -> list[str]:
    if hasattr(h, 'getall'):
        return [str(v) for v in h.getall(name, ()) if v is not None]
    v = h.get(name)
    return [str(v)] if v is not None else []


def _parse_fwd_ip(raw: str):
    s = str(raw or '').strip().strip('"').strip("'")
    if not s:
        return None
    if s.startswith('['):
        end = s.find(']')
        if end <= 1:
            return None
        s = s[1:end]
    elif s.count(':') == 1:
        host_p, port_p = s.rsplit(':', 1)
        if port_p.isdigit():
            s = host_p
    return _parse_ip(s)


def is_vpn_tunnel(request) -> bool:
    nets = _vpn_tunnel_nets()
    if not nets:
        return False
    if not _trusted_proxy(request) or is_wan_request(request):
        return False
    h = request.headers
    peer = h.get('X-TS-Peer')
    if peer is None or not _is_loopback(peer):
        return False
    if (h.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower() != 'https':
        return False
    host, proto = entry_host_proto(request)
    if proto != 'https':
        return False
    try:
        port = urllib.parse.urlsplit(f'//{host}').port
    except ValueError:
        return False
    if port not in _vpn_tunnel_ports():
        return False
    x_real_vals = [v.strip() for v in _hdr_values(h, 'X-Real-IP') if v.strip()]
    if len(x_real_vals) > 1:
        return False
    xff_vals = [v.strip() for v in _hdr_values(h, 'X-Forwarded-For') if v.strip()]
    cands = []
    if x_real_vals:
        ip_r = _parse_fwd_ip(x_real_vals[0])
        if ip_r is None:
            return False
        cands.append(ip_r)
    if xff_vals:
        last_part = xff_vals[-1].split(',')[-1].strip()
        ip_f = _parse_fwd_ip(last_part)
        if ip_f is None:
            return False
        cands.append(ip_f)
    if not cands:
        return False
    net_objs = tuple(ipaddress.ip_network(n) for n in nets)
    return all(any(ip in net for net in net_objs) for ip in cands)


def entry_host_proto(request):
    """浏览器眼里的网址（经 nginx → intercom 转发过来时，Host 已经变成了本机地址）。"""
    h = request.headers
    if not _trusted_proxy(request):
        return (h.get('Host') or '127.0.0.1:8097').strip(), 'http'
    raw_xfp = (h.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower()
    proto = raw_xfp if raw_xfp in ('http', 'https') else 'http'
    host = (h.get('X-TS-Orig-Host') or h.get('Host') or '').strip()
    xfh = (h.get('X-Forwarded-Host') or '').split(',')[0].strip()
    if xfh and _hostname(host) in ('127.0.0.1', 'localhost', '::1', ''):
        host = xfh
    if raw_xfp not in ('http', 'https') and h.get('X-TS-Orig-Host') and _hostname(host) not in ('127.0.0.1', 'localhost', '::1', ''):
        origin = h.get('Origin')
        if origin:
            try:
                sp = urllib.parse.urlsplit(origin)
                o_host = (sp.hostname or '').lower().rstrip('.')
                e_port = urllib.parse.urlsplit(f'//{host}').port
            except ValueError:
                sp = None
                o_host = ''
                e_port = None
            if sp is not None and sp.scheme == 'https' and o_host and o_host == _hostname(host):
                if (sp.port is None and e_port in (None, 443)) or (sp.port is not None and e_port == sp.port):
                    proto = 'https'
    return host, proto


def _hostname(host: str) -> str:
    if not host:
        return ''
    try:
        return (urllib.parse.urlsplit(f'//{host}').hostname or '').lower().rstrip('.')
    except ValueError:
        return ''


async def _communicate_bounded(proc, input_bytes: bytes | None = None, timeout: float = 10.0) -> tuple[bytes, bytes]:
    try:
        return await asyncio.wait_for(proc.communicate(input_bytes), timeout)
    except BaseException:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        raise


def same_origin_ok(request) -> bool:
    sfs = (request.headers.get('Sec-Fetch-Site') or '').strip().lower()
    if sfs and sfs not in ('same-origin', 'none'):
        return False
    origin = request.headers.get('Origin')
    if origin is None:
        return request.headers.get('X-TS-Admin') == '1' or sfs == 'same-origin'
    try:
        sp = urllib.parse.urlsplit(origin)
        o_host = (sp.hostname or '').lower().rstrip('.')
    except ValueError:
        return False
    if sp.scheme not in ('http', 'https') or not o_host:
        return False
    host, proto = entry_host_proto(request)
    if sp.scheme != proto and not (sp.scheme == 'http' and o_host == '127.0.0.1' and sp.port is None):
        return False
    try:
        e_port = urllib.parse.urlsplit(f'//{host}').port
    except ValueError:
        e_port = None
    default_loopback = (sp.scheme == 'http' and o_host == '127.0.0.1' and sp.port is None)
    eff_o_port = sp.port if sp.port is not None else (443 if sp.scheme == 'https' else 80)
    eff_e_port = e_port if e_port is not None else (443 if proto == 'https' else 80)
    if not default_loopback and eff_o_port != eff_e_port:
        return False
    return bool(o_host) and o_host == _hostname(host)


# ============================== 本地歌曲 ==============================
def usb_mounted() -> bool:
    if USB_ASSUME_MOUNTED:
        return MUSIC_USB.is_dir()
    try:
        return MUSIC_USB.stat().st_dev != MUSIC_USB.parent.stat().st_dev
    except OSError:
        return False


def root_base(key: str):
    if key == 'local':
        return MUSIC_LOCAL if MUSIC_LOCAL.is_dir() else None
    if key == 'hub':
        return MUSIC_HUB if MUSIC_HUB.is_dir() else None
    if key == 'usb':
        return MUSIC_USB if usb_mounted() else None
    return None


def root_writable(base) -> bool:
    if base is None:
        return False
    try:
        sv = os.statvfs(base)
        return not (sv.f_flag & os.ST_RDONLY) and os.access(base, os.W_OK)
    except OSError:
        return False


def root_space(key: str, base) -> dict:
    try:
        du = shutil.disk_usage(base)
    except OSError:
        return {'total': 0, 'used': 0, 'free': 0, 'usable': 0}
    reserve = RESERVE_USB if key == 'usb' else RESERVE_SYSTEM
    return {'total': du.total, 'used': du.used, 'free': du.free, 'usable': max(0, du.free - reserve)}


def _skip_name(name: str) -> bool:
    return (name.startswith('.') or name.startswith('$') or name == 'System Volume Information'
            or name.endswith('.part'))


def scan_root(key: str, base, limit: int = 4000):
    """不跟符号链接（本机音乐里的 usb → /mnt/usb 单独算 U 盘）；跳过隐藏文件夹（回收站、正在上传的临时文件）。"""
    files, folders = [], []
    if base is None:
        return files, folders
    stack = [(str(base), '', 0)]
    seen = 0
    while stack:
        d, rel, depth = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except OSError:
            continue
        for e in entries:
            seen += 1
            if seen > 30000:
                return files, sorted(folders)
            if _skip_name(e.name):
                continue
            try:
                if e.is_symlink():
                    continue
                rp = f'{rel}/{e.name}' if rel else e.name
                if e.is_dir(follow_symlinks=False):
                    if depth < 5:
                        folders.append(rp)
                        stack.append((e.path, rp, depth + 1))
                    continue
                ext = os.path.splitext(e.name)[1].lower()
                if ext not in AUDIO_EXTS or not e.is_file(follow_symlinks=False):
                    continue
                st = e.stat(follow_symlinks=False)
                files.append({'root': key, 'path': rp, 'name': e.name, 'folder': rel,
                              'size': st.st_size, 'mtime': int(st.st_mtime), 'ext': ext[1:]})
                if len(files) >= limit:
                    return files, sorted(folders)
            except OSError:
                continue
    return files, sorted(folders)


def _check_rel(rel, allow_empty=False) -> list:
    if rel is None or not isinstance(rel, str):
        raise ApiError('路径不对')
    rel = rel.strip('/')
    if not rel:
        if allow_empty:
            return []
        raise ApiError('路径不对')
    if len(rel) > 1024 or '\x00' in rel or '\\' in rel:
        raise ApiError('路径不对')
    parts = rel.split('/')
    if any(p in ('', '.', '..') or _skip_name(p) for p in parts):
        raise ApiError('路径不对')
    return parts


def _walk_no_links(base: Path, parts: list) -> Path:
    cur = base
    for part in parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            raise ApiError('找不到这首歌（可能刚被改过），请刷新', 404)
        except OSError:
            raise ApiError('读不到这个文件', 409)
        if stat.S_ISLNK(st.st_mode):
            raise ApiError('路径不对')
    return cur


def need_base(key: str) -> Path:
    if key not in ('local', 'hub', 'usb'):
        raise ApiError('位置不对')
    base = root_base(key)
    if base is None:
        raise ApiError('U 盘没有插好' if key == 'usb' else '找不到歌曲文件夹', 409)
    return base


def resolve_file(key: str, rel: str) -> Path:
    base = need_base(key)
    parts = _check_rel(rel)
    p = _walk_no_links(base, parts)
    if not p.is_file() or p.suffix.lower() not in AUDIO_EXTS:
        raise ApiError('找不到这首歌（可能刚被改过），请刷新', 404)
    return p


def resolve_dir(key: str, rel: str) -> Path:
    base = need_base(key)
    parts = _check_rel(rel or '', allow_empty=True)
    p = _walk_no_links(base, parts) if parts else base
    if not p.is_dir():
        raise ApiError('找不到这个文件夹，请刷新', 404)
    return p


def rel_of(key: str, p: Path) -> str:
    return p.relative_to(need_base(key)).as_posix()


_BAD_CHARS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|‪-‮⁦-⁩]')
_WIN_RESERVED = re.compile(r'^(con|prn|aux|nul|com[1-9]|lpt[1-9])$', re.I)


def _clean_part(raw: str, what: str) -> str:
    name = unicodedata.normalize('NFC', raw if isinstance(raw, str) else '').strip()
    name = _BAD_CHARS.sub('_', name).strip(' .')
    if not name:
        raise ApiError(f'{what}不能为空')
    return name


def _trim_bytes(s: str, limit: int) -> str:
    while len(s.encode('utf-8')) > limit:
        s = s[:-1]
    return s


def clean_song_name(raw: str, keep_ext: str = None) -> str:
    name = _clean_part(raw, '文件名')
    stem, ext = os.path.splitext(name)
    if keep_ext and ext.lower() != keep_ext.lower():
        if ext.lower() in AUDIO_EXTS:
            raise ApiError('不能改扩展名（文件格式）')
        stem, ext = name, keep_ext
    if ext.lower() not in AUDIO_EXTS:
        raise ApiError('只能放 MP3、FLAC、WAV、M4A、AAC、OGG、OPUS、WMA 音乐文件', 415)
    stem = _trim_bytes(stem.rstrip(' .').lstrip(' .$'), 180)      # 开头是 . 或 $ 的，列表里看不到
    if not stem:
        raise ApiError('文件名不能为空')
    if _WIN_RESERVED.match(stem):
        stem = '_' + stem
    return stem + ext


def clean_folder_name(raw: str) -> str:
    name = _trim_bytes(_clean_part(raw, '文件夹名'), 120).strip(' .')
    if not name or _skip_name(name) or name.lower() == 'system volume information' or _WIN_RESERVED.match(name):
        raise ApiError('换个文件夹名')
    return name


def unique_path(dirpath: Path, name: str) -> Path:
    p = dirpath / name
    if not os.path.lexists(p):
        return p
    stem, ext = os.path.splitext(name)
    for i in range(2, 1000):
        cand = dirpath / f'{stem}（{i}）{ext}'
        if not os.path.lexists(cand):
            return cand
    raise ApiError('同名的文件太多了')


def _has_mpeg_sync(buf: bytes) -> bool:
    trimmed = buf.lstrip(b'\x00 \t\r\n')
    if len(trimmed) < 2:
        return False
    b0, b1 = trimmed[0], trimmed[1]
    return b0 == 0xFF and (b1 & 0xE0) == 0xE0 and (b1 & 0x18) != 0x08 and (b1 & 0x06) != 0x00


def sniff_ok(ext: str, head: bytes) -> bool:
    if ext == '.mp3':
        return (head[:3] == b'ID3' or (head[:4] == b'RIFF' and head[8:12] == b'WAVE') or _has_mpeg_sync(head))
    if ext == '.flac':
        return head[:4] == b'fLaC' or head[:3] == b'ID3'
    if ext == '.wav':
        return head[:4] in (b'RIFF', b'RF64') and head[8:12] == b'WAVE'
    if ext == '.m4a':
        return head[4:8] == b'ftyp' or head[:3] == b'ID3'
    if ext == '.aac':
        return head[:3] == b'ID3' or head[4:8] == b'ftyp' or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xF6) == 0xF0)
    if ext in ('.ogg', '.opus'):
        return head[:4] == b'OggS'
    if ext == '.wma':
        return head[:16] == bytes.fromhex('3026b2758e66cf11a6d900aa0062ce6c')
    return False


def _write_all(fd: int, data: bytes) -> None:
    mv = memoryview(data)
    while mv:
        n = os.write(fd, mv)
        mv = mv[n:]


def _safe_meta_dir(base: Path, sub: str, create: bool = False):
    try:
        if os.path.islink(base):
            return None
        d = base / sub
        if os.path.islink(d):
            return None
        if create and not d.exists():
            d.mkdir(mode=0o755, exist_ok=True)
        st = os.lstat(d)
        return d if stat.S_ISDIR(st.st_mode) else None
    except OSError:
        return None


_OWN_PARTS: set = set()         # 这次开机以来自己建的临时文件，正在传，cleanup_partials 不能碰


def _incoming(base: Path, name: str) -> Path:
    d = _safe_meta_dir(base, INCOMING_DIR, create=True)
    if d is None:
        raise ApiError('路径不对', 400)
    _OWN_PARTS.add(name)
    return d / name


def _touch_local_sig(key: str, base: Path) -> None:
    if key in ('local', 'hub', 'usb') and base is not None:
        with contextlib.suppress(OSError):
            os.utime(base, None)


def _sync_and_drop_cache(fd: int) -> None:
    os.fsync(fd)
    with contextlib.suppress(AttributeError, OSError):
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)     # 写完就放掉页缓存，免得挤占服务的内存上限


def content_disposition(name: str) -> str:
    ascii_name = re.sub(r'[^A-Za-z0-9._ -]', '_', name) or 'song'
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(name, safe='')}"


TRASH_RE = re.compile(r'(\d{9,11})-([0-9a-f]{8})\.deleted')


class Trash:
    """删除 = 改名挪进同一文件夹下的 .thinksmart-trash/<id>.deleted（扩展名不是音乐，大屏和小麦都不会再扫到）。"""

    def __init__(self, state_dir: Path):
        self.path = state_dir / 'trash.json'

    def load(self) -> dict:
        d = read_json(self.path, {})
        return d if isinstance(d, dict) else {}

    def save(self, d: dict):
        write_private_json(self.path, d)

    @staticmethod
    def file_of(base: Path, tid: str) -> Path:
        return base / TRASH_DIR / f'{tid}.deleted'

    def put_many(self, entries):
        """entries = [(root, base, path)]；索引只读写一次（一次删几百首也快）。返回 (删掉的, 失败的)。"""
        d = self.load()
        done, failed = [], []
        now = int(time.time())
        for key, base, p in entries:
            try:
                tdir = _safe_meta_dir(base, TRASH_DIR, create=True)
                if tdir is None:
                    raise OSError('symlink trash dir')
                tid = f'{now}-{secrets.token_hex(4)}'
                size = os.lstat(p).st_size
                rel = p.relative_to(base).as_posix()
                os.rename(p, tdir / f'{tid}.deleted')
                d[tid] = {'root': key, 'path': rel, 'name': p.name, 'size': size, 'at': now}
                done.append({'id': tid, **d[tid]})
            except OSError:
                failed.append({'path': p.name, 'error': '删不掉（U 盘可能是只读的或刚拔掉）'})
        if done:
            self.save(d)
            for k_touched in {x['root'] for x in done}:
                _touch_local_sig(k_touched, root_base(k_touched))
        return done, failed

    def put(self, key: str, base: Path, p: Path) -> dict:
        done, failed = self.put_many([(key, base, p)])
        if not done:
            raise ApiError(failed[0]['error'], 409)
        return done[0]

    def listing(self) -> list:
        d = self.load()
        out = []
        now = time.time()
        for tid, ent in d.items():
            if not isinstance(ent, dict) or not TRASH_RE.fullmatch(f'{tid}.deleted'):
                continue
            base = root_base(ent.get('root', ''))
            tdir = _safe_meta_dir(base, TRASH_DIR) if base is not None else None
            if tdir is None:
                continue
            src = tdir / f'{tid}.deleted'
            if src.is_symlink() or not src.is_file():
                continue
            left = TRASH_DAYS * 86400 - (now - int(ent.get('at', 0)))
            out.append({'id': tid, 'root': ent.get('root'), 'path': ent.get('path', ''), 'name': ent.get('name', ''),
                        'size': ent.get('size', 0), 'at': ent.get('at', 0), 'days_left': max(0, int(left // 86400) + 1)})
        out.sort(key=lambda x: -x['at'])
        return out

    def _restore_one(self, d: dict, tid: str) -> dict:
        ent = d.get(tid)
        if not isinstance(ent, dict):
            raise ApiError('这首歌已经不在最近删除里了', 404)
        key = ent.get('root', '')
        base = root_base(key)
        if base is None:
            raise ApiError('U 盘没插，暂时恢复不了', 409)
        tdir = _safe_meta_dir(base, TRASH_DIR)
        if tdir is None:
            raise ApiError('回收站路径异常，不能恢复', 400)
        src = tdir / f'{tid}.deleted'
        if src.is_symlink() or not src.is_file():
            d.pop(tid, None)
            raise ApiError('这首歌的文件已经找不到了', 404)
        parent = base
        with contextlib.suppress(ApiError):
            folder = ent.get('path', '').rpartition('/')[0]
            if folder:
                parent = resolve_dir(key, folder)
        name = ent.get('name') or 'song.mp3'
        final = unique_path(parent, name)
        os.rename(src, final)
        d.pop(tid, None)
        return {'root': key, 'path': final.relative_to(base).as_posix(), 'name': final.name}

    def restore_many(self, ids):
        d = self.load()
        done, failed = [], []
        for tid in ids:
            try:
                done.append(self._restore_one(d, tid))
            except (ApiError, OSError) as e:
                failed.append({'id': tid, 'error': e.msg if isinstance(e, ApiError) else '恢复不了'})
        self.save(d)
        for k_touched in {x['root'] for x in done}:
            _touch_local_sig(k_touched, root_base(k_touched))
        return done, failed

    def restore(self, tid: str) -> dict:
        done, failed = self.restore_many([tid])
        if not done:
            raise ApiError(failed[0]['error'], 404)
        return done[0]

    def purge(self, ids=None, everything=False, older_than=TRASH_DAYS * 86400) -> int:
        d = self.load()
        now = time.time()
        removed = 0
        changed = False
        for key in ('local', 'hub', 'usb'):
            base = root_base(key)
            if base is None:
                continue
            tdir = _safe_meta_dir(base, TRASH_DIR)
            if tdir is None:
                continue
            try:
                names = os.listdir(tdir)
            except OSError:
                continue
            for n in names:
                m = TRASH_RE.fullmatch(n)
                if not m:
                    continue
                tid = f'{m.group(1)}-{m.group(2)}'
                ent = d.get(tid)
                if ent is not None and ent.get('root') != key:
                    continue
                if everything or (ids and tid in ids) or now - int(m.group(1)) > older_than:
                    unlinked = False
                    try:
                        os.unlink(tdir / n)
                        unlinked = True
                        removed += 1
                        changed = True
                    except FileNotFoundError:
                        unlinked = True
                    except OSError:
                        pass
                    if unlinked and tid in d:
                        d.pop(tid, None)
                        changed = True
            with contextlib.suppress(OSError):
                os.rmdir(tdir)          # 空了就把回收站文件夹也收掉
        for tid in list(d):
            ent = d[tid]
            if not isinstance(ent, dict) or now - int(ent.get('at', 0)) > older_than:
                d.pop(tid, None)
                changed = True
        if changed:
            self.save(d)
        return removed


def cleanup_partials(max_age: int = 3600) -> None:
    """服务重启时清掉没传完的临时文件（仅非递归扫描 .incoming 目录，避免启动遍历大曲库）。"""
    now = time.time()
    for key in ('local', 'hub', 'usb'):
        base = root_base(key)
        if base is None or not root_writable(base) or os.path.islink(base):
            continue
        inc = base / INCOMING_DIR
        if inc.is_symlink() or not inc.is_dir():
            continue
        with contextlib.suppress(OSError):
            with os.scandir(inc) as it:
                for entry in it:
                    name = entry.name
                    if name in _OWN_PARTS or not (name.startswith(('.upload-', '.import-')) and name.endswith('.part')):
                        continue
                    with contextlib.suppress(OSError):
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(st.st_mode) and now - st.st_mtime > max_age:
                            os.unlink(entry.path)


class _Stop(Exception):
    pass


_NAT_SPLIT_RE = re.compile(r'(\d+)')


def _natural_key(s: str):
    # every second piece is a number; '①'.isdigit() is true as well, but int('①') raises (2026-12-22 Claude r107)
    return [int(x) if i % 2 else x for i, x in enumerate(_NAT_SPLIT_RE.split(s.lower()))]


def _same_file_there(p: Path, size: int) -> bool:
    try:
        st = os.lstat(p)
        return stat.S_ISREG(st.st_mode) and st.st_size == size
    except OSError:
        return False


def _already_in_dir(dirpath: Path, name: str, size: int) -> bool:
    p = dirpath / name
    if _same_file_there(p, size):
        return True
    if not os.path.lexists(p):
        return False
    stem, ext = os.path.splitext(name)
    for i in range(2, 60):
        cand = dirpath / f'{stem}（{i}）{ext}'
        if not os.path.lexists(cand):
            break
        if _same_file_there(cand, size):
            return True
    return False


class ImportJob:
    """U 盘 → 本机音乐文件夹（固定一个文件夹）。在后台线程里一首一首复制：先写 .import-*.part，写完改名，
    中途拔 U 盘或点停止都不会留下半截文件；本机已有同名同大小的直接跳过，同名不同大小的存成「（2）」。"""

    def __init__(self, items, fs_lock, inflight_box=None, need_bytes=None, reserved_keys=None):
        self.id = secrets.token_hex(6)
        self.items = items                  # [(源文件, 名字, 大小)]
        self.fs_lock = fs_lock
        self.inflight_box = inflight_box
        self.total = len(items)
        self.total_bytes = sum(s for _p, _n, s in items)
        self._reserved_left = set(reserved_keys) if reserved_keys is not None else None
        self.inflight_remaining = self.total_bytes if need_bytes is None else max(0, int(need_bytes))
        self.done = 0
        self.bytes = 0
        self.imported, self.skipped, self.failed = [], [], []
        self._imported_n, self._skipped_n, self._failed_n = 0, 0, 0
        self._done_released = False
        self.current = ''
        self.state = 'running'
        self.cancel = False
        self.started = time.time()
        self.finished = None

    def public(self) -> dict:
        imp_n = self._imported_n if self._done_released else len(self.imported)
        skp_n = self._skipped_n if self._done_released else len(self.skipped)
        fail_n = self._failed_n if self._done_released else len(self.failed)
        return {'id': self.id, 'state': self.state, 'total': self.total, 'done': self.done,
                'total_bytes': self.total_bytes, 'bytes': min(self.bytes, self.total_bytes), 'current': self.current,
                'imported': imp_n, 'skipped': skp_n, 'failed': self.failed[-20:],
                'failed_count': fail_n, 'started': int(self.started),
                'finished': int(self.finished) if self.finished else None}

    def run(self):
        dest = MUSIC_LOCAL
        try:
            for src, name, size in self.items:
                if self.cancel:
                    break
                self.current = name
                tmp = None
                start_bytes = self.bytes
                if self._reserved_left is not None:
                    _rk = (name.lower(), size)
                    _was_reserved = _rk in self._reserved_left
                    self._reserved_left.discard(_rk)
                    rem_item = min(size, self.inflight_remaining) if _was_reserved else 0
                else:
                    _was_reserved = False
                    rem_item = min(size, self.inflight_remaining)
                try:
                    other_inf = (self.inflight_box.get('local', 0) if isinstance(self.inflight_box, dict) else 0)
                    if _already_in_dir(dest, name, size):
                        if self._reserved_left is None:
                            rem_item = 0
                        self.skipped.append(name)
                    elif size > max(0, root_space('local', dest)['usable'] - other_inf):
                        self.failed.append({'name': name, 'error': '本机空间不够了'})
                    else:
                        tmp = _incoming(dest, f'.import-{secrets.token_hex(6)}.part')
                        with open(src, 'rb') as fi, open(tmp, 'xb') as fo:
                            while True:
                                if self.cancel:
                                    raise _Stop()
                                buf = fi.read(1 << 20)
                                if not buf:
                                    break
                                fo.write(buf)
                                self.bytes += len(buf)
                                step = min(rem_item, len(buf))
                                rem_item -= step
                                self.inflight_remaining = max(0, self.inflight_remaining - step)
                            fo.flush()
                            os.fsync(fo.fileno())
                            with contextlib.suppress(AttributeError, OSError):
                                os.posix_fadvise(fo.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                        with self.fs_lock:
                            final = unique_path(dest, name)
                            os.rename(tmp, final)
                        tmp = None
                        self.imported.append(final.name)
                except _Stop:
                    self.bytes = start_bytes
                    break
                except (OSError, ApiError) as e:
                    self.bytes = start_bytes
                    self.failed.append({'name': name, 'error': e.msg if isinstance(e, ApiError) else '复制失败（U 盘可能拔掉了）'})
                finally:
                    if tmp is not None:
                        with contextlib.suppress(OSError):
                            os.unlink(tmp)
                    if rem_item > 0:
                        self.inflight_remaining = max(0, self.inflight_remaining - rem_item)
                if not self.cancel:
                    self.done += 1
                    self.bytes = start_bytes + size
            self.state = 'cancelled' if self.cancel else 'done'
        except Exception:
            log.exception('import job failed')
            self.state = 'error'
        finally:
            self.inflight_remaining = 0
            self.current = ''
            self.finished = time.time()
            imp_n = len(self.imported)
            skp_n = len(self.skipped)
            fail_n = len(self.failed)
            if self.imported:
                with contextlib.suppress(Exception):
                    _touch_local_sig('local', dest)
            self._imported_n = imp_n
            self._skipped_n = skp_n
            self._failed_n = fail_n
            self._done_released = True
            self.items = ()
            self.imported.clear()
            self.skipped.clear()
            self.failed = self.failed[-20:]
            self._reserved_left = None
            log.info('import %s: %d imported, %d skipped, %d failed', self.state, imp_n, skp_n, fail_n)


# ============================== Clash（mihomo）==============================
def mihomo_secret() -> str:
    cands = []
    cd = os.environ.get('CREDENTIALS_DIRECTORY')
    if cd:
        cands.append(Path(cd) / 'mihomo.yaml')
    cands.append(MIHOMO_CFG)
    for p in cands:
        try:
            with open(p, encoding='utf-8') as f:
                for line in f:
                    m = re.match(r'^secret:[ \t]*(.*?)[ \t]*$', line.rstrip('\r\n'))
                    if not m:
                        continue
                    v = m.group(1)
                    if v[:1] in ('"', "'"):
                        q = v[0]
                        end = v.find(q, 1)
                        v = v[1:end] if end > 0 else v[1:]
                    else:
                        v = re.split(r'\s+#', v, maxsplit=1)[0].strip()
                    return v
            return ''
        except OSError:
            continue
    return ''


_SEG = r'[^/]+'
CLASH_ALLOW = {
    'GET': re.compile(rf'^(|version|configs|proxies|proxies/{_SEG}|proxies/{_SEG}/delay|group|group/{_SEG}|group/{_SEG}/delay|'
                      rf'providers/proxies|providers/proxies/{_SEG}|providers/proxies/{_SEG}/healthcheck|'
                      rf'providers/proxies/{_SEG}/{_SEG}/healthcheck|providers/rules|rules|connections|traffic|memory|logs|dns/query)$'),
    'PUT': re.compile(rf'^(proxies/{_SEG}|providers/proxies/{_SEG}|providers/rules/{_SEG}|configs)$'),
    'PATCH': re.compile(r'^(configs|rules/disable)$'),
    'DELETE': re.compile(rf'^(connections|connections/{_SEG}|proxies/{_SEG})$'),
    'POST': re.compile(r'^(cache/fakeip/flush|cache/dns/flush|upgrade/geo|configs/geo)$'),
}
CLASH_WS = re.compile(r'^(traffic|memory|logs|connections)$')
CLASH_PATCH_KEYS = {'mode', 'log-level', 'ipv6', 'tcp-concurrent', 'unified-delay', 'sniffing', 'find-process-mode'}
CLASH_MODES = {'rule', 'global', 'direct', 'Rule', 'Global', 'Direct'}


def clash_tail(request) -> str:
    raw = request.raw_path.split('?', 1)[0]
    if raw == '/admin/api/clash' and request.method == 'GET':
        return ''
    prefix = '/admin/api/clash/'
    if not raw.startswith(prefix):
        raise ApiError('不支持的请求', 404)
    tail = raw[len(prefix):]
    if tail == '' and request.method == 'GET':
        return ''                       # mihomo 根地址（{"hello":"mihomo"}），完整面板连接时先探这个
    if not tail or any(c in tail for c in ('\\', '\x00', ' ', '#', '\r', '\n')):
        raise ApiError('不支持的请求', 404)
    for s in tail.split('/'):
        if not s:
            raise ApiError('不支持的请求', 404)
        u = urllib.parse.unquote(s)
        if any(c in u for c in ('\\', '\x00', '\r', '\n')) or any(p in ('.', '..') for p in u.split('/')):
            raise ApiError('不支持的请求', 404)
    return tail


def clash_url(tail: str, query, ws: bool = False):
    """原样拼回 mihomo 的地址（yarl 不再改动编码）；浏览器带来的 token 参数丢掉，由本服务加密钥。"""
    base = MIHOMO_API.replace('http://', 'ws://', 1) if ws else MIHOMO_API
    qs = urllib.parse.urlencode([(k, v) for k, v in query.items() if k != 'token'])
    return URL(f'{base}/{tail}' + (f'?{qs}' if qs else ''), encoded=True)


def clash_body_ok(method: str, tail: str, body: bytes) -> bool:
    if method == 'PATCH' and tail == 'rules/disable':
        try:
            d = json.loads(body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            return False
        return isinstance(d, dict) and bool(d) and len(d) <= 500 and all(
            isinstance(k, str) and k.isdigit() and isinstance(v, bool) for k, v in d.items())
    if method == 'PATCH':
        try:
            d = json.loads(body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            return False
        if not isinstance(d, dict) or not d or not set(d) <= CLASH_PATCH_KEYS:
            return False
        if 'mode' in d and d['mode'] not in CLASH_MODES:
            return False
        if 'log-level' in d and d['log-level'] not in ('debug', 'info', 'warning', 'error', 'silent'):
            return False
        if 'find-process-mode' in d and d['find-process-mode'] not in ('always', 'strict', 'off'):
            return False
        for bk in ('ipv6', 'tcp-concurrent', 'unified-delay', 'sniffing'):
            if bk in d and not isinstance(d[bk], bool):
                return False
        return True
    if method == 'PUT' and tail == 'configs':
        # 只允许「按原文件重新加载」，不允许从别的路径或内容加载配置
        try:
            d = json.loads(body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            return False
        return isinstance(d, dict) and all(
            isinstance(k, str) and k in ('path', 'payload') and v == ''
            for k, v in d.items()
        )
    return True


# ============================== 接口与模型配置辅助 ==============================
# 各家常用的模型，点一下就填上；接口里到底有哪些，点「拉取可用模型」现查
LLM_VENDORS = (
    {'id': 'deepseek', 'label': 'DeepSeek', 'entry': 'DeepSeekLLM', 'base_url': 'https://api.deepseek.com',
     'models': ['deepseek-v4.1-flash-sg', 'deepseek-flash', 'deepseek-v4-flash', 'deepseek-chat', 'deepseek-reasoner']},
    {'id': 'openai', 'label': 'OpenAI 或兼容接口', 'entry': 'OpenAILLM', 'base_url': 'https://api.openai.com/v1',
     'models': ['gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-6.1-terra', 'gpt-6.1-sol', 'gpt-6-luna']},
    {'id': 'claude', 'label': 'Claude', 'entry': 'ClaudeAPI', 'base_url': 'https://api.anthropic.com/v1/',
     'models': ['claude-sonnet-5-5', 'claude-haiku-5-5', 'claude-opus-5-5', 'claude-fable-5-2']},
    {'id': 'gemini', 'label': 'Gemini', 'entry': 'GeminiAPI', 'base_url': 'https://generativelanguage.googleapis.com/v1beta/openai/',
     'models': ['gemini-4-hydrogen-sonar', 'gemini-4-hydrogen', 'gemini-4-neon', 'gemini-4-carbon', 'gemini-3.8-flash', 'gemini-3.5-flash-lite']},
    {'id': 'qwen', 'label': '通义千问', 'entry': 'AliLLM', 'base_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
     'models': ['qwen4-max', 'qwen3.5-plus', 'qwen-flash', 'qwen-plus']},
    {'id': 'doubao', 'label': '字节豆包', 'entry': 'DoubaoLLM', 'base_url': 'https://ark.cn-beijing.volces.com/api/v3',
     'models': ['doubao-seed-2.1-pro', 'doubao-seed-2.1-lite', 'doubao-seed-2-0-lite-260215']},
    {'id': 'glm', 'label': '智谱 GLM', 'entry': 'ChatGLMLLM', 'base_url': 'https://open.bigmodel.cn/api/paas/v4/',
     'models': ['glm-5', 'glm-5-flash', 'glm-4.5-flash', 'glm-4-flash']},
    {'id': 'kimi', 'label': 'Kimi', 'entry': 'KimiLLM', 'base_url': 'https://api.moonshot.cn/v1',
     'models': ['kimi-k3.1-pro', 'kimi-k3', 'kimi-latest']},
    {'id': 'grok', 'label': 'xAI Grok', 'entry': 'GrokLLM', 'base_url': 'https://api.x.ai/v1',
     'models': ['grok-4.20', 'grok-4-fast', 'grok-4', 'grok-3-mini']},
    {'id': 'custom', 'label': '自定义接口', 'entry': 'CustomOpenAILLM', 'base_url': '',
     'models': [], 'hint': '填任意 OpenAI 格式的接口，比如中转站，或家里电脑上的 Ollama（http://192.168.x.x:11434/v1）'},
)
VENDOR_BY_ID = {v['id']: v for v in LLM_VENDORS}
VENDOR_BY_ENTRY = {v['entry']: v for v in LLM_VENDORS}


def _finite_float(val) -> float:
    if isinstance(val, bool):
        raise ValueError('bool is not float')
    f = float(val)
    if not math.isfinite(f):
        raise ValueError('non-finite float')
    return f


def _int_or(val, default: int, lo: int, hi: int) -> int:
    if val is None or isinstance(val, bool) or str(val).strip() == '':
        return default
    try:
        return max(lo, min(hi, int(_finite_float(val))))
    except (TypeError, ValueError, OverflowError):
        return default


def _op_if_sent(src: dict, key: str) -> str:
    """页面发了这一项就照着写（set）；没发就是「不改」，只在从来没设过时补默认值（init）。"""
    return 'set' if src.get(key) is not None else 'init'


def _resolve_init_ops(ops: list[dict], merged: dict) -> list[dict]:
    """把 init 变成 set 或去掉：小智的配置里已经有值就不动它。"""
    out = []
    for item in ops:
        if item.get('op') == 'init':
            cur = merged
            for seg in item['path']:
                cur = cur.get(seg) if isinstance(cur, dict) else None
            if cur is not None:
                continue
            item = {**item, 'op': 'set'}
        out.append(item)
    return out


TUTOR_MODEL_PRESETS = (
    'gpt-6.1-terra', 'gpt-6.2-sol', 'gpt-6.1-sol', 'gpt-6.2-astra',
    'deepseek-v4.1-flash-sg',
)
WAKE_PRESETS = (
    {'raw': 'n ǐ h ǎo x iǎo zh ì @你好小智', 'label': '你好小智（默认推荐）'},
    {'raw': 'x iǎo ài t óng x ué @小爱同学', 'label': '小爱同学'},
    {'raw': 'n ǐ h ǎo d òu b āo @你好豆包', 'label': '你好豆包'},
)
WAKE_PRESET_MAP = {w['raw']: w['label'] for w in WAKE_PRESETS}
WAKE_LOCAL_WORDS = ('你好小智', '你好缪斯')   # 大屏自己能再确认一遍的词，和客户端 assistant.LOCAL_CHECK_LABELS 一致
WAKE_SOUND_IDS = ('zai', 'chime', 'off')
INTENT_PLUGINS = (
    {'id': 'get_weather', 'label': '查天气'},
    {'id': 'web_search', 'label': '联网搜索'},
    {'id': 'play_music', 'label': '放音乐、电台和助眠声'},
    {'id': 'get_news_from_newsnow', 'label': '说新闻'},
    {'id': 'change_role', 'label': '换角色'},
)
INTENT_PLUGIN_IDS = {p['id'] for p in INTENT_PLUGINS}
# Offline settings, backup restore and the live client use the same wall-clock rules.
_kiosk_dir = str(Path(__file__).resolve().parents[1] / 'kiosk')
if os.path.isdir(_kiosk_dir) and _kiosk_dir not in sys.path:
    sys.path.append(_kiosk_dir)
from thinksmart_display import SCREENSAVER_STYLES, normalize_screen_off, normalize_screensaver, stored_rule

_IDLE_RULES = {'screen_off': (normalize_screen_off, '/api/screen-off'),
               'screensaver': (normalize_screensaver, '/api/screensaver')}
ALARM_TONES = (
    {'id': 'coffee', 'label': '咖啡时光'},
    {'id': 'morning', 'label': '晨曦'},
    {'id': 'bright', 'label': '元气早晨'},
    {'id': 'hop', 'label': '阳光小跳跃'},
    {'id': 'marimba', 'label': '清晨木琴'},
)
ALARM_TONE_IDS = {t['id'] for t in ALARM_TONES}
ALARM_TONE_FILES = {
    'coffee': 'alarm-coffee.ogg',
    'morning': 'alarm-morning-light.ogg',
    'bright': 'alarm-bright-start.ogg',
    'hop': 'alarm-sunny-hop.ogg',
}
SHERPA_LOCAL_MODELS = (
    {'dir': 'models/sherpa-onnx-x-asr-zipformer-transducer-zh-en-punct-int8-2026-06-03', 'type': 'transducer', 'label': 'Zipformer 中英带标点（2026-06 推荐）'},
    {'dir': 'models/SenseVoiceSmall', 'type': 'sense_voice', 'label': 'SenseVoiceSmall 多语种（中英日韩粤）'},
)
SHERPA_MODEL_BY_DIR = {m['dir']: m for m in SHERPA_LOCAL_MODELS}
SHERPA_MODEL_FILES = {   # 和小智 sherpa_onnx_local.py 要找的文件一致
    'transducer': ('encoder*.onnx', 'decoder*.onnx', 'joiner*.onnx', 'tokens.txt'),
    'sense_voice': ('model.int8.onnx', 'tokens.txt'),
    'paraformer': ('model.int8.onnx', 'tokens.txt'),
}

EDGE_VOICES = (
    {'value': 'zh-CN-XiaoxiaoNeural', 'name': '晓晓 · 温暖女声（普通话）'},
    {'value': 'zh-CN-XiaoyiNeural', 'name': '晓伊 · 活泼女声（普通话）'},
    {'value': 'zh-CN-YunxiNeural', 'name': '云希 · 阳光男声（普通话）'},
    {'value': 'zh-CN-YunxiaNeural', 'name': '云夏 · 童声男声（普通话）'},
    {'value': 'zh-CN-YunjianNeural', 'name': '云健 · 激情解说（普通话）'},
    {'value': 'zh-CN-YunyangNeural', 'name': '云扬 · 稳重播报（普通话）'},
    {'value': 'zh-CN-liaoning-XiaobeiNeural', 'name': '晓北 · 东北话女声'},
    {'value': 'zh-CN-shaanxi-XiaoniNeural', 'name': '晓妮 · 陕西话女声'},
    {'value': 'zh-HK-HiuGaaiNeural', 'name': '曉佳 · 粤语女声'},
    {'value': 'zh-HK-HiuMaanNeural', 'name': '曉曼 · 粤语女声'},
    {'value': 'zh-HK-WanLungNeural', 'name': '雲龍 · 粤语男声'},
    {'value': 'zh-TW-HsiaoChenNeural', 'name': '曉臻 · 台湾女声'},
    {'value': 'zh-TW-HsiaoYuNeural', 'name': '曉雨 · 台湾女声'},
    {'value': 'zh-TW-YunJheNeural', 'name': '雲哲 · 台湾男声'},
)
EDGE_VOICE_SET = {v['value'] for v in EDGE_VOICES}
_EDGE_VOICE_RE = re.compile(r'[a-z]{2,3}-[A-Z]{2}(?:-[A-Za-z]{2,20})?-[A-Za-z]{2,40}Neural')


def edge_voice_ok(v: str) -> bool:
    """列表里的中文声音，或自己在配置文件里填的别的语言（如 en-US-JennyNeural）"""
    return v in EDGE_VOICE_SET or bool(_EDGE_VOICE_RE.fullmatch(v))


DOUBAO_ASR_RESOURCES = (
    {'value': 'volc.seedasr.sauc.duration', 'label': '豆包 2.0 小时版（推荐）'},
    {'value': 'volc.seedasr.sauc.concurrent', 'label': '豆包 2.0 并发版'},
    {'value': 'volc.bigasr.sauc.duration', 'label': '豆包 1.0 小时版'},
    {'value': 'volc.bigasr.sauc.concurrent', 'label': '豆包 1.0 并发版'},
)

NEWSNOW_CHANNEL_MAP = {
    '财联社': 'cls-telegraph', '华尔街见闻': 'wallstreetcn-quick', '格隆汇': 'gelonghui',
    '金十数据': 'jin10', 'MKTNews': 'mktnews-flash', '法布财经': 'fastbull-express',
    '雪球': 'xueqiu-hotstock', '澎湃新闻': 'thepaper', '联合早报': 'zaobao',
    'IT之家': 'ithome', '36氪': '36kr-quick', '百度热搜': 'baidu',
    '微博': 'weibo', '知乎': 'zhihu', '今日头条': 'toutiao',
    '凤凰网': 'ifeng', '参考消息': 'cankaoxiaoxi', '靠谱新闻': 'kaopu',
    '卫星通讯社': 'sputniknewscn', '哔哩哔哩': 'bilibili-hot-search', '抖音': 'douyin',
    '快手': 'kuaishou', '虎扑': 'hupu', '百度贴吧': 'tieba',
    '酷安': 'coolapk', '少数派': 'sspai', '稀土掘金': 'juejin',
    'V2EX': 'v2ex-share', 'Solidot': 'solidot', 'Hacker News': 'hackernews',
    'Product Hunt': 'producthunt', 'Github': 'github-trending-today',
    '牛客': 'nowcoder', '远景论坛': 'pcbeta-windows11', '虫部落': 'chongbuluo-latest',
}
NEWSNOW_FEATURED = (
    '财联社', '华尔街见闻', '格隆汇', '金十数据', 'MKTNews', '雪球', '法布财经',
    '澎湃新闻', '联合早报', 'IT之家', '36氪', '百度热搜', '微博', '知乎', '今日头条', '凤凰网',
)

CALL_NAME_PRESETS = (
    ('DeepSeekLLM', ['deepseek', '深度求索']),
    ('OpenAILLM', ['gpt', '小g']),
    ('GeminiAPI', ['gemini', '双子星']),
    ('ClaudeAPI', ['claude', 'cloud', '克劳德']),
    ('AliLLM', ['千问', '通义']),
    ('DoubaoLLM', ['豆包']),
    ('ChatGLMLLM', ['智谱', 'glm']),
    ('KimiLLM', ['kimi']),
    ('GrokLLM', ['grok', '格罗克']),
)
VALID_CALL_ENTRIES = {v['entry'] for v in LLM_VENDORS}
_CALL_ENTRY_LOOKUP = {e.lower(): e for e in VALID_CALL_ENTRIES}
for _v in LLM_VENDORS:
    _CALL_ENTRY_LOOKUP[_v['id'].lower()] = _v['entry']
    _CALL_ENTRY_LOOKUP[_v['label'].lower()] = _v['entry']
_CALL_ALIAS_BAD = re.compile(r'[\s,，.。!！?？、~～;；:："\'“”‘’]+')

_PROTECTED_LOOPBACK_PORTS = {
    22, 7890, 8000, 8003, 8090, 8091, 8092, 8093, 8094, 8095, 8096, 8097, 8098,
    9090, 16688, 16689, 18022, 18090, 18091, 18092,
}
_QW_HOST_RE = re.compile(r'^[a-z0-9][a-z0-9.-]{2,80}\.[a-z]{2,16}$')
_OVERSEAS_PROXY_SUFFIXES = ('googleapis.com', 'openai.com', 'anthropic.com', 'x.ai', 'openrouter.ai', 'busiyi.world')
_clash_probe_cache = [0.0, False]


def _clash_local_proxy(url: str = '') -> str | None:
    if url:
        try:
            h = (urllib.parse.urlsplit(str(url)).hostname or '').strip().lower().rstrip('.')
            if h == 'localhost' or h.endswith(('.localhost', '.local', '.lan')):
                return None
            if h:
                try:
                    ip = ipaddress.ip_address(h.split('%', 1)[0])
                    if getattr(ip, 'ipv4_mapped', None) is not None:
                        ip = ip.ipv4_mapped
                    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified:
                        return None
                except ValueError:
                    pass
        except ValueError:
            return None
    now = time.monotonic()
    if now - _clash_probe_cache[0] > 5.0:
        ok = False
        try:
            with socket.create_connection(('127.0.0.1', 7890), timeout=0.15):
                ok = True
        except OSError:
            ok = False
        _clash_probe_cache[0], _clash_probe_cache[1] = now, ok
    return 'http://127.0.0.1:7890' if _clash_probe_cache[1] else None


_LAST_ADMIN_HEAP_TRIM = 0.0
_ADMIN_HEAP_TRIM_LOCK = threading.Lock()


def _trim_admin_heap_now(force: bool = False) -> bool:
    global _LAST_ADMIN_HEAP_TRIM
    now_m = time.monotonic()
    with _ADMIN_HEAP_TRIM_LOCK:
        if not force and (now_m - _LAST_ADMIN_HEAP_TRIM) < 10.0:
            return False
        _LAST_ADMIN_HEAP_TRIM = now_m
    with contextlib.suppress(Exception):
        import ctypes, gc
        gc.collect()
        ctypes.CDLL('libc.so.6').malloc_trim(0)
        return True
    return False


def _clash_proxy_for_url(url: str, is_local: bool = False) -> str | None:
    if is_local:
        return None
    try:
        host = (urllib.parse.urlsplit(str(url or '')).hostname or '').strip().lower().rstrip('.')
    except ValueError:
        return None
    if not host or not any(host == s or host.endswith('.' + s) for s in _OVERSEAS_PROXY_SUFFIXES):
        return None
    return _clash_local_proxy(url)


_STORAGE_CACHE = {'at': 0.0, 'data': None}


def _quick_dir_bytes(root: Path, max_files: int = 800) -> int:
    total = 0
    seen = 0
    try:
        if not root.exists() or root.is_symlink():
            return 0
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for fn in filenames:
                seen += 1
                if seen > max_files:
                    return total
                fp = os.path.join(dirpath, fn)
                try:
                    if not os.path.islink(fp):
                        total += os.lstat(fp).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _read_storage_breakdown(disk_total: int, disk_used: int, disk_free: int, force: bool = False) -> dict:
    now_m = time.monotonic()
    cached = _STORAGE_CACHE.get('data')
    if not force and isinstance(cached, dict) and (now_m - float(_STORAGE_CACHE.get('at') or 0.0)) < 60.0:
        out_c = dict(cached)
        out_c['low_space'] = bool(0 < disk_free < STORAGE_WARN_BYTES)
        out_c['warn_bytes'] = STORAGE_WARN_BYTES
        return out_c

    sync_cnt = 0
    sync_bytes = 0
    sync_latest = ''
    journal_bytes = 0
    try:
        if SYNC_STATS_PATH.is_file() and not SYNC_STATS_PATH.is_symlink():
            st_j = json.loads(SYNC_STATS_PATH.read_text(encoding='utf-8'))
            if isinstance(st_j, dict):
                sync_cnt = max(0, int(st_j.get('count') or 0))
                sync_bytes = max(0, int(st_j.get('bytes') or 0))
                sync_latest = str(st_j.get('latest') or '')[:24]
                journal_bytes = max(0, int(st_j.get('journal_bytes') or 0))
        elif SYNC_STATS_PATH.parent.is_dir():
            bks = sorted(
                p.name for p in SYNC_STATS_PATH.parent.iterdir()
                if p.name.startswith('thinksmart-sync-20') and p.is_dir() and not p.is_symlink()
            )
            sync_cnt = len(bks)
            if bks:
                sync_latest = bks[-1].replace('thinksmart-sync-', '', 1)[:24]
    except (OSError, ValueError, TypeError):
        pass

    media_dirs = [
        QQ_CFG_DIR / 'cache',
        Path.home() / '.cache' / 'thinksmart-qqmusic',
        Path('/var/lib/thinksmart-qqmusic/cache'),
        HUB_DIR / 'tmp',
    ]
    seen_real = set()
    media_bytes = 0
    for md in media_dirs:
        with contextlib.suppress(OSError):
            if md.exists() and not md.is_symlink():
                rp = str(md.resolve())
                if rp not in seen_real:
                    seen_real.add(rp)
                    media_bytes += _quick_dir_bytes(md, max_files=600)

    data_dirs = [TUTOR_STATE, STUDY_STATE, HOME_STATE, STATE_DIR]
    data_bytes = 0
    for dd in data_dirs:
        with contextlib.suppress(OSError):
            if dd.exists() and not dd.is_symlink():
                rp = str(dd.resolve())
                if rp not in seen_real:
                    seen_real.add(rp)
                    data_bytes += _quick_dir_bytes(dd, max_files=600)

    logs_bytes = max(journal_bytes, _quick_dir_bytes(Path('/var/log'), max_files=400))
    sys_runtime_bytes = max(0, int(disk_used) - sync_bytes - media_bytes - data_bytes - logs_bytes)
    res = {
        'low_space': bool(0 < disk_free < STORAGE_WARN_BYTES),
        'warn_bytes': STORAGE_WARN_BYTES,
        'sync_backups_count': sync_cnt,
        'sync_backups_bytes': sync_bytes,
        'sync_backups_latest': sync_latest,
        'media_cache_bytes': media_bytes,
        'study_tutor_bytes': data_bytes,
        'logs_bytes': logs_bytes,
        'system_runtime_bytes': sys_runtime_bytes,
    }
    _STORAGE_CACHE['at'] = now_m
    _STORAGE_CACHE['data'] = dict(res)
    return res


def _read_failover_settings_sync(merged_cfg: dict) -> dict:
    fo = merged_cfg.get('failover') if isinstance(merged_cfg, dict) and isinstance(merged_cfg.get('failover'), dict) else {}
    enabled = fo.get('enabled') is not False
    asr_cfg = fo.get('asr') if isinstance(fo.get('asr'), dict) else {}
    tts_cfg = fo.get('tts') if isinstance(fo.get('tts'), dict) else {}
    llm_cfg = fo.get('llm') if isinstance(fo.get('llm'), dict) else {}

    db_api_key = clean_text_val(tts_cfg.get('api_key') or asr_cfg.get('api_key'))
    db_appid = clean_text_val(tts_cfg.get('appid') or asr_cfg.get('appid'))
    db_token = clean_text_val(tts_cfg.get('access_token') or asr_cfg.get('access_token'))
    tok_set, tok_hint = mask_secret(db_token)
    ak_set, ak_hint = mask_secret(db_api_key)
    auth_mode = 'apikey' if (ak_set and not tok_set) else 'token'
    db_configured = bool(ak_set or (db_appid and tok_set))
    db_speaker = clean_text_val(tts_cfg.get('speaker')) or 'zh_female_xiaohe_uranus_bigtts'
    # [r141] 平时用的不是内置声音时，内置声音就是最后的备用（小智服务端 mac_failover.builtin_voice_cfg 同一条规则）
    sel_mod = merged_cfg.get('selected_module') if isinstance(merged_cfg, dict) else None
    sel_tts = clean_text_val(sel_mod.get('TTS')) if isinstance(sel_mod, dict) else ''
    tts_map = merged_cfg.get('TTS') if isinstance(merged_cfg, dict) and isinstance(merged_cfg.get('TTS'), dict) else {}
    sel_entry = tts_map.get(sel_tts) if isinstance(tts_map.get(sel_tts), dict) else {}
    builtin_voice = bool(enabled and sel_tts and sel_tts != 'EdgeTTS' and str(sel_entry.get('type') or '').strip().lower() != 'edge')

    ds_url = clean_text_val(llm_cfg.get('base_url')) or 'https://api.deepseek.com'
    ds_mod = clean_text_val(llm_cfg.get('model_name')) or 'deepseek-chat'
    ds_set, ds_hint = mask_secret(llm_cfg.get('api_key'))

    live_raw = {}
    for cand_p in (FAILOVER_STATUS_PATH, Path('/run/user/1000/thinksmart-failover.json')):
        try:
            if cand_p.is_file() and not cand_p.is_symlink():
                loaded = json.loads(cand_p.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    live_raw = loaded
                    break
        except (OSError, ValueError):
            continue
    upd_at = 0
    with contextlib.suppress(TypeError, ValueError):
        upd_at = max(0, int(float(live_raw.get('updated_at') or 0)))
    live_out = {'updated_at': upd_at}
    for k in ('asr', 'tts', 'llm'):
        it = live_raw.get(k) if isinstance(live_raw.get(k), dict) else {}
        using = 'backup' if it.get('using') == 'backup' else 'primary'
        since_v = 0
        with contextlib.suppress(TypeError, ValueError):
            since_v = max(0, int(float(it.get('since') or 0)))
        live_out[k] = {
            'using': using,
            'reason': str(it.get('reason') or '')[:80],
            'since': since_v,
        }

    jwt_sub = jwt_kid = jwt_iss = ''
    jwt_set_at = 0
    pub_pem = ''
    has_priv = False
    try:
        if not QW_CFG_DIR.is_symlink():
            jp = QW_CFG_DIR / 'jwt.json'
            kp = QW_CFG_DIR / 'ed25519-private.pem'
            pp = QW_CFG_DIR / 'ed25519-public.pem'
            has_priv = bool(kp.is_file() and not kp.is_symlink())
            if pp.is_file() and not pp.is_symlink():
                pub_pem = pp.read_text(encoding='utf-8')[:1024].strip()
            if jp.is_file() and not jp.is_symlink():
                jd = json.loads(jp.read_text(encoding='utf-8'))
                if isinstance(jd, dict):
                    jwt_sub = str(jd.get('sub') or '').strip()[:64]
                    jwt_kid = str(jd.get('kid') or '').strip()[:64]
                    jwt_iss = str(jd.get('iss') or '').strip()[:64]
                    with contextlib.suppress(TypeError, ValueError):
                        jwt_set_at = max(0, int(jd.get('set_at') or 0))
    except (OSError, ValueError):
        pass
    jwt_ok = bool(
        has_priv
        and re.fullmatch(r'[A-Za-z0-9_-]{4,64}', jwt_sub)
        and re.fullmatch(r'[A-Za-z0-9_-]{4,64}', jwt_kid)
        and re.fullmatch(r'[A-Za-z0-9_-]{4,64}', jwt_iss)
    )
    return {
        'enabled': enabled,
        'builtin_voice': builtin_voice,
        'doubao': {
            'configured': db_configured,
            'auth_mode': auth_mode,
            'appid': db_appid,
            'token_set': tok_set,
            'token_hint': tok_hint,
            'key_set': ak_set,
            'key_hint': ak_hint,
            'speaker': db_speaker,
        },
        'deepseek': {
            'configured': ds_set,
            'base_url': ds_url,
            'model_name': ds_mod,
            'key_set': ds_set,
            'key_hint': ds_hint,
        },
        'live': live_out,
        'qweather_jwt': {
            'configured': jwt_ok,
            'has_keypair': bool(has_priv or pub_pem),
            'sub': jwt_sub,
            'kid': jwt_kid,
            'iss': jwt_iss,
            'set_at': jwt_set_at,
            'public_key': pub_pem,
        },
    }


def _read_sys_stats() -> dict:
    out = {
        'disk_total': 0, 'disk_used': 0, 'disk_free': 0, 'disk_pct': 0,
        'mem_total': 0, 'mem_avail': 0, 'mem_pct': 0,
        'cpu_temp_c': None, 'uptime_sec': 0,
        'storage': {},
    }
    with contextlib.suppress(OSError):
        du = shutil.disk_usage('/')
        if du.total > 0:
            out['disk_total'] = int(du.total)
            out['disk_used'] = int(du.used)
            out['disk_free'] = int(du.free)
            out['disk_pct'] = max(0, min(100, round(du.used * 100 / du.total)))
            out['storage'] = _read_storage_breakdown(out['disk_total'], out['disk_used'], out['disk_free'])
    with contextlib.suppress(OSError, ValueError):
        mt, ma = 0, 0
        with open('/proc/meminfo', encoding='utf-8') as fm:
            for ln in fm:
                if ln.startswith('MemTotal:'):
                    mt = int(ln.split()[1]) * 1024
                elif ln.startswith('MemAvailable:'):
                    ma = int(ln.split()[1]) * 1024
                if mt and ma:
                    break
        if mt > 0:
            out['mem_total'] = mt
            out['mem_avail'] = max(0, min(mt, ma))
            out['mem_pct'] = max(0, min(100, round((mt - out['mem_avail']) * 100 / mt)))
    with contextlib.suppress(OSError, ValueError):
        temps = []
        tbase = Path('/sys/class/thermal')
        if tbase.is_dir():
            for tz in tbase.glob('thermal_zone*/temp'):
                v = int(tz.read_text(encoding='utf-8').strip())
                if 10000 <= v <= 115000:
                    temps.append(v / 1000.0)
        if temps:
            out['cpu_temp_c'] = round(max(temps), 1)
    with contextlib.suppress(OSError, ValueError):
        up_raw = Path('/proc/uptime').read_text(encoding='utf-8').split()[0]
        out['uptime_sec'] = max(0, int(float(up_raw)))
    return out


_WMO_WEATHER_ZH = {
    0: '晴', 1: '大部晴朗', 2: '多云', 3: '阴',
    45: '雾', 48: '雾凇', 51: '毛毛雨', 53: '细雨', 55: '密毛毛雨',
    61: '小雨', 63: '中雨', 65: '大雨', 66: '冻雨', 67: '强冻雨',
    71: '小雪', 73: '中雪', 75: '大雪', 77: '雪粒',
    80: '阵雨', 81: '中阵雨', 82: '强阵雨', 85: '阵雪', 86: '强阵雪',
    95: '雷阵雨', 96: '雷雨伴冰雹', 99: '强雷暴冰雹',
}


def is_placeholder_secret(val) -> bool:
    if val is None:
        return True
    s = str(val).strip()
    if not s:
        return True
    low = s.lower()
    return (
        ('你的' in s)
        or ('请填' in s)
        or ('填入' in s)
        or ('替换' in s)
        or ('your_' in low)
        or ('your-' in low)
        or (low in ('none', 'null', 'xxx', 'changeme'))
    )


def clean_text_val(val) -> str:
    return '' if is_placeholder_secret(val) else str(val).strip()


def mask_secret(val) -> tuple[bool, str]:
    if is_placeholder_secret(val):
        return False, ''
    s = str(val).strip()
    if len(s) <= 4:
        return True, '••••'
    if len(s) <= 8:
        return True, f'{s[:2]}••••{s[-2:]}'
    return True, f'{s[:4]}••••{s[-4:]}'


def _is_masked_or_placeholder_secret(val) -> bool:
    s = str(val or '').strip()
    if not s:
        return False
    return bool('••••' in s or re.fullmatch(r'(?:sk-)?\*{3,}', s) or is_placeholder_secret(s))


def check_no_ws_secret(val: str, label: str = 'API Key') -> str:
    s = str(val or '').strip()
    if _is_masked_or_placeholder_secret(s):
        return ''
    if any(ch.isspace() or ord(ch) < 32 for ch in s):
        raise ApiError(f'{label} 里不能有空格或换行')
    if len(s) > 512:
        raise ApiError(f'{label} 太长了')
    return s


_LOCAL_IF_IPS_CACHE = [0.0, frozenset()]
_LOCAL_IF_IPS_LOCK = threading.Lock()


def _local_interface_ips() -> frozenset:
    now_m = time.monotonic()
    with _LOCAL_IF_IPS_LOCK:
        if _LOCAL_IF_IPS_CACHE[0] > 0.0 and (now_m - _LOCAL_IF_IPS_CACHE[0]) < 30.0:
            return _LOCAL_IF_IPS_CACHE[1]
        ips = set()
        with contextlib.suppress(Exception):
            r = subprocess.run(['ip', '-o', 'addr', 'show'], capture_output=True, text=True, timeout=1.5)
            if r.returncode == 0:
                tokens = r.stdout.split()
                for idx_t, tok in enumerate(tokens):
                    if tok in ('inet', 'inet6') and idx_t + 1 < len(tokens):
                        addr_s = tokens[idx_t + 1].split('/', 1)[0].split('%', 1)[0]
                        with contextlib.suppress(ValueError):
                            ip_o = ipaddress.ip_address(addr_s)
                            if getattr(ip_o, 'ipv4_mapped', None) is not None:
                                ip_o = ip_o.ipv4_mapped
                            ips.add(ip_o)
        res = frozenset(ips)
        _LOCAL_IF_IPS_CACHE[0] = now_m
        _LOCAL_IF_IPS_CACHE[1] = res
        return res


def _check_ip_target(ip, eff_port: int, label: str = '接口地址', allow_local_proxy: bool = False):
    if getattr(ip, 'ipv4_mapped', None) is not None:
        ip = ip.ipv4_mapped
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local:
        raise ApiError(f'{label}不允许指向保留地址')
    blocked = (_PROTECTED_LOOPBACK_PORTS - {7890}) if allow_local_proxy else _PROTECTED_LOOPBACK_PORTS
    if (ip.is_loopback or ip in _local_interface_ips()) and eff_port in blocked:
        raise ApiError(f'{label}不能指向设备内部管理端口（:{eff_port}）')
    return ip


def _monitor_config_for_write():
    # Keep existing, possibly user-managed Nezha fields on a failed read.
    try:
        path = MONITOR_STATE / 'config.json'
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError()
        with path.open('rb') as fh:
            raw = fh.read(16385)
        if len(raw) > 16384:
            raise ValueError()
        cfg = json.loads(raw)
        if not isinstance(cfg, dict):
            raise ValueError()
        return cfg
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        raise ApiError('无法读取已有监控配置，已保留原文件，请先检查配置', 409) from None


def _nezha_origin(raw) -> str:
    """大屏只用面板网址最前面那一段（https://网址:端口），从浏览器粘进来的整条地址也能用。"""
    s = str(raw or '').strip()
    if s and '://' not in s:
        s = 'https://' + s
    s = check_safe_url(s, '哪吒面板地址', allow_empty=True)
    if not s:
        return ''
    sp = urllib.parse.urlsplit(s)
    return f'{sp.scheme.lower()}://{sp.netloc}'


def _is_example_panel(origin: str) -> bool:
    host = (urllib.parse.urlsplit(origin).hostname or '') if origin else ''
    return host in ('', 'nezha.example.com', 'example.com')


def _nezha_state(h) -> tuple[str, str]:
    """(状态, 原因)：off 监控没有回应（disabled 是插件里关着）/ unset 没填面板 / down 连不上 / empty 面板里没有服务器 / wait 正在连 / ok。"""
    if not isinstance(h, dict) or 'servers' not in h:
        return 'off', ''
    if h.get('configured') is False:
        return 'unset', ''
    if h.get('reason') and not h.get('connected'):
        return 'down', str(h['reason'])[:80]
    if _int_or(h.get('servers'), 0, 0, 9999):
        return 'ok', ''
    return ('empty' if h.get('connected') else 'wait'), ''


def _monitor_public_settings(cfg):
    out = {}
    if isinstance(cfg, dict) and cfg.get('monitor_source') in ('nezha', 'kuma', 'both'):
        out['monitor_source'] = cfg['monitor_source']
    kuma = cfg.get('kuma') if isinstance(cfg, dict) else None
    if isinstance(kuma, dict):
        out.update({
            'monitor_source': cfg.get('monitor_source', 'nezha'),
            'kuma_url': kuma.get('url', ''),
            'kuma_kind': kuma.get('kind', 'public'),
            'kuma_key_saved': bool(kuma.get('key')),
        })
    return out


def _kuma_settings(data, cfg):
    from thinksmart_kuma import configure, KumaError
    try:
        return configure({'kind': data.get('kuma_kind'), 'url': data.get('kuma_url'),
                          'key': data.get('kuma_key')}, cfg.get('kuma'))
    except KumaError as exc:
        raise ApiError(str(exc)) from None


def check_safe_url(
    raw: str,
    label: str = '接口地址',
    allow_empty: bool = False,
    schemes=('http', 'https'),
    allow_local_proxy: bool = False,
) -> str:
    s = str(raw or '').strip()
    if not s:
        if allow_empty:
            return ''
        raise ApiError(f'请填写{label}')
    if len(s) > 320 or any(ch.isspace() or ord(ch) < 32 for ch in s):
        raise ApiError(f'{label}格式不对')
    try:
        sp = urllib.parse.urlsplit(s)
    except ValueError:
        raise ApiError(f'{label}格式不对')
    if sp.scheme.lower() not in schemes or not sp.hostname:
        raise ApiError(f'{label}需要以 {" / ".join(x + "://" for x in schemes)} 开头')
    if sp.username or sp.password:
        raise ApiError(f'{label}里不能包含账号密码')
    host = sp.hostname.lower().rstrip('.')
    if '%' in host:
        raise ApiError(f'{label}不支持带网卡作用域的 IPv6 地址')
    try:
        port = sp.port
    except ValueError:
        raise ApiError(f'{label}端口格式不对')
    eff_port = port or ({'http': 80, 'https': 443, 'ws': 80, 'wss': 443}.get(sp.scheme.lower(), 80))
    ok_proxy = bool(allow_local_proxy and (sp.path or '') in ('', '/') and not sp.query)
    blocked = (_PROTECTED_LOOPBACK_PORTS - {7890}) if ok_proxy else _PROTECTED_LOOPBACK_PORTS
    is_loop = (host == 'localhost' or host.endswith('.localhost'))
    try:
        ip = _check_ip_target(ipaddress.ip_address(host), eff_port, label, allow_local_proxy=ok_proxy)
        if ip.is_loopback:
            is_loop = True
    except ValueError:
        if re.fullmatch(r'(?:0x[0-9a-f]+|\d+)', host.rsplit('.', 1)[-1]):
            raise ApiError(f'{label}不支持非标准数字 IP 地址')
    if is_loop and eff_port in blocked:
        raise ApiError(f'{label}不能指向设备内部管理端口（:{eff_port}）')
    return s


async def _verify_outbound_url(url: str, label: str = '接口地址', allow_local_proxy: bool = False) -> dict:
    s = str(url or '').strip()
    try:
        sp = urllib.parse.urlsplit(s)
        port = sp.port
    except ValueError:
        raise ApiError(f'{label}格式不对')
    host = (sp.hostname or '').lower().rstrip('.')
    if not host:
        raise ApiError(f'{label}格式不对')
    eff_port = port or ({'http': 80, 'https': 443, 'ws': 80, 'wss': 443}.get(sp.scheme.lower(), 80))
    ok_proxy = bool(allow_local_proxy and (sp.path or '') in ('', '/') and not sp.query)
    try:
        ip = _check_ip_target(ipaddress.ip_address(host.split('%', 1)[0]), eff_port, label, allow_local_proxy=ok_proxy)
        return {'local': bool(ip.is_loopback or ip.is_private or ip.is_link_local)}
    except ValueError:
        pass
    _is_internal_host = (
        ('.' not in host)
        or host == 'localhost'
        or host.endswith(('.localhost', '.local', '.lan', '.internal', '.home', '.arpa'))
    )
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.run_in_executor(None, socket.getaddrinfo, host, eff_port, 0, socket.SOCK_STREAM),
            timeout=4.0,
        )
    except (socket.gaierror, asyncio.TimeoutError, OSError):
        return {'local': _is_internal_host}
    any_local = _is_internal_host
    for info in infos:
        sa = info[4]
        if not sa:
            continue
        addr = sa[0].split('%', 1)[0]
        try:
            ip = _check_ip_target(ipaddress.ip_address(addr), eff_port, label, allow_local_proxy=ok_proxy)
        except ValueError:
            continue
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            any_local = True
    return {'local': any_local}


def normalize_qweather_host(raw: str) -> str:
    s = str(raw or '').strip().lower()
    if not s:
        return ''
    for pfx in ('https://', 'http://'):
        if s.startswith(pfx):
            s = s[len(pfx):]
    s = s.split('/', 1)[0].strip()
    # Allow host:port ONLY in offline unit tests when QWEATHER_PROTO == 'http'
    if QWEATHER_PROTO == 'http' and re.fullmatch(r'127\.0\.0\.1:\d{4,5}', s):
        p = int(s.split(':', 1)[1])
        if p not in _PROTECTED_LOOPBACK_PORTS:
            return s
    if not _QW_HOST_RE.fullmatch(s):
        raise ApiError('和风天气 API Host 格式不对（例如 nn3p3y773n.re.qweatherapi.com，不带 https://）')
    try:
        ipaddress.ip_address(s)
        raise ApiError('和风天气 API Host 请填写域名，不要填纯 IP')
    except ValueError:
        pass
    return s


def normalize_mac_asr_url(raw: str) -> str:
    s = check_safe_url(raw, '语音识别接口地址', allow_empty=False)
    base = s.rstrip('/')
    if base.endswith('/audio/transcriptions'):
        return base
    if base.endswith('/v1'):
        return base + '/audio/transcriptions'
    return base + '/v1/audio/transcriptions'


def strip_chat_completions_suffix(raw: str) -> str:
    s = str(raw or '').strip()
    if s.rstrip('/').endswith('/chat/completions'):
        return s.rstrip('/')[:-len('/chat/completions')]
    return s


def anthropic_messages_url(base_url: str) -> str:
    u = str(base_url or '').strip().rstrip('/')
    if u.endswith('/messages'):
        return u
    if u.endswith('/v1'):
        return u + '/messages'
    return u + '/v1/messages'


async def _read_admin_stream(content, limit: int, step: int, error: str, status: int) -> bytes:
    """Consume to EOF. Reuse a single bytes chunk, otherwise keep one bounded buffer."""
    first = b''
    total = 0
    with io.BytesIO() as buf:
        async for chunk in content.iter_chunked(step):
            if total + len(chunk) > limit:
                raise ApiError(error, status)
            if not total and type(chunk) is bytes:
                first = chunk
                total = len(chunk)
                continue
            if first:
                buf.write(first)
                first = b''
            buf.write(chunk)
            total += len(chunk)
        return first or buf.getvalue()


async def read_resp_bounded(r, limit: int = 262144) -> bytes:
    """读取完整 HTTP 响应直到 EOF（避免 aiohttp StreamReader.read(n) 在首个分块后提前截断流式音频）。"""
    return await _read_admin_stream(r.content, limit, 65536, '上游返回数据超出大小限制', 502)


def fmt_net_err(e: Exception, label: str = '目标接口') -> str:
    if isinstance(e, asyncio.TimeoutError):
        return f'{label}响应超时，请检查服务是否繁忙或网络是否畅通'
    if isinstance(e, aiohttp.ClientConnectorSSLError):
        return f'{label}安全证书校验失败（SSL 错误）'
    if isinstance(e, aiohttp.ClientConnectorError):
        return f'连不上{label}，看看地址对不对、那边开着没有'
    return f'{label}请求失败（{type(e).__name__}）'


def _deep_merge_dict(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = v
    return out


_RUAMEL_MUTATE_SCRIPT = r"""
import json, os, secrets, sys
from pathlib import Path
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

def _to_ruamel(v):
    if isinstance(v, dict):
        cm = CommentedMap()
        for kk, vv in v.items():
            cm[kk] = _to_ruamel(vv)
        return cm
    if isinstance(v, list):
        cs = CommentedSeq()
        for item in v:
            cs.append(_to_ruamel(item))
        return cs
    return v

custom_path = Path(sys.argv[1])
if custom_path.is_symlink() or custom_path.parent.is_symlink():
    raise OSError(f'Refusing symlink path: {custom_path}')
ops = json.loads(sys.stdin.read())
yml = YAML()
yml.preserve_quotes = True
yml.width = 4096

if custom_path.is_file():
    with open(custom_path, 'r', encoding='utf-8') as f:
        data = yml.load(f)
else:
    data = None
if not isinstance(data, dict):
    data = CommentedMap()

for item in ops:
    op = item.get('op')
    path = item.get('path') or []
    if not path:
        continue
    if op == 'set':
        cur = data
        for seg in path[:-1]:
            nxt = cur.get(seg)
            if not isinstance(nxt, dict):
                nxt = CommentedMap()
                cur[seg] = nxt
            cur = nxt
        cur[path[-1]] = _to_ruamel(item.get('value'))
    elif op == 'del':
        cur = data
        for seg in path[:-1]:
            cur = cur.get(seg) if isinstance(cur, dict) else None
            if cur is None:
                break
        if isinstance(cur, dict):
            cur.pop(path[-1], None)

custom_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
tmp = custom_path.with_name(f'.config.{secrets.token_hex(4)}.tmp')
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
try:
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        os.fchmod(f.fileno(), 0o600)
        yml.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    if custom_path.is_symlink():
        raise OSError(f'Refusing symlink target: {custom_path}')
    os.replace(tmp, custom_path)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
"""


_YAML_CACHE_LOCK = threading.Lock()
_YAML_FILE_CACHE: dict[str, tuple[tuple[int, int, int], dict]] = {}


def _load_yaml_file(p: Path) -> dict:
    try:
        st = p.stat()
        if not stat.S_ISREG(st.st_mode):
            return {}
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    key = str(p)
    with _YAML_CACHE_LOCK:
        hit = _YAML_FILE_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return copy.deepcopy(hit[1])
    raw = p.read_text(encoding='utf-8')
    if not raw.strip():
        return {}
    d: object = None
    if raw.lstrip().startswith('{'):
        d = json.loads(raw)
    elif _yaml is not None:
        d = _yaml.load(raw, Loader=getattr(_yaml, 'CSafeLoader', _yaml.SafeLoader))
    if d is not None:
        out = d if isinstance(d, dict) else {}
        with _YAML_CACHE_LOCK:
            if len(_YAML_FILE_CACHE) >= 16 and key not in _YAML_FILE_CACHE:
                _YAML_FILE_CACHE.pop(next(iter(_YAML_FILE_CACHE)), None)
            _YAML_FILE_CACHE[key] = (sig, copy.deepcopy(out))
        return out
    if os.path.isfile(HUB_PY):
        try:
            proc = subprocess.run(
                [str(HUB_PY), '-B', '-c',
                 'import json, sys; from ruamel.yaml import YAML; y=YAML(typ="safe"); '
                 'd=y.load(open(sys.argv[1], encoding="utf-8")) or {}; print(json.dumps(d, ensure_ascii=False))',
                 str(p)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=False)
            if proc.returncode == 0:
                d = json.loads(proc.stdout.decode('utf-8'))
                return d if isinstance(d, dict) else {}
        except (subprocess.TimeoutExpired, OSError, ValueError):
            return {}
    return {}


def load_hub_configs() -> tuple[dict, dict]:
    base_cfg = _load_yaml_file(HUB_DIR / 'config.yaml')
    custom_cfg = _load_yaml_file(HUB_DIR / 'data' / '.config.yaml')
    return _deep_merge_dict(base_cfg, custom_cfg), custom_cfg


def mutate_hub_yaml(ops: list[dict], lock: threading.RLock) -> None:
    if not ops:
        return
    custom_path = HUB_DIR / 'data' / '.config.yaml'
    with lock:
        if custom_path.is_symlink() or custom_path.parent.is_symlink():
            raise ApiError('拒绝写入符号链接配置文件', 409)
        custom_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if custom_path.is_symlink():
            raise ApiError('拒绝写入符号链接配置文件', 409)
        if os.path.isfile(HUB_PY):
            try:
                proc = subprocess.run(
                    [str(HUB_PY), '-B', '-c', _RUAMEL_MUTATE_SCRIPT, str(custom_path)],
                    input=json.dumps(ops, ensure_ascii=False).encode('utf-8'),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, check=False)
            except (subprocess.TimeoutExpired, OSError) as e:
                log.error('ruamel mutate failed: %s', _redact_err(e))
                raise ApiError('保存小智配置文件超时或失败', 500)
            if proc.returncode != 0:
                err_s = _redact_err(proc.stderr.decode('utf-8', errors='replace').strip())[:160]
                log.error('ruamel mutate failed: %s', err_s)
                raise ApiError('保存小智配置文件失败', 500)
            with _YAML_CACHE_LOCK:
                _YAML_FILE_CACHE.pop(str(custom_path), None)
            return
        # Fallback for environments without HUB_PY (e.g. standalone tests)
        data = _load_yaml_file(custom_path)
        for item in ops:
            op = item.get('op')
            path = item.get('path') or []
            if not path:
                continue
            if op == 'set':
                cur = data
                for seg in path[:-1]:
                    nxt = cur.get(seg)
                    if not isinstance(nxt, dict):
                        nxt = {}
                        cur[seg] = nxt
                    cur = nxt
                cur[path[-1]] = item.get('value')
            elif op == 'del':
                cur = data
                for seg in path[:-1]:
                    cur = cur.get(seg) if isinstance(cur, dict) else None
                    if cur is None:
                        break
                if isinstance(cur, dict):
                    cur.pop(path[-1], None)
        tmp = custom_path.with_name(f'.config.{secrets.token_hex(4)}.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                os.fchmod(f.fileno(), 0o600)
                if _yaml is not None:
                    _yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False, width=4096)
                else:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            if custom_path.is_symlink():
                raise ApiError('拒绝写入符号链接配置文件', 409)
            os.replace(tmp, custom_path)
            with _YAML_CACHE_LOCK:
                _YAML_FILE_CACHE.pop(str(custom_path), None)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


def write_private_text(path: Path, text: str) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise ApiError('拒绝写入符号链接', 409)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ApiError('拒绝写入符号链接', 409)
    tmp = path.with_name(f'.{path.name}.{secrets.token_hex(4)}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if path.is_symlink():
            raise ApiError('拒绝写入符号链接', 409)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _wav_wrap_pcm16(pcm: bytes, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def write_client_cfg_patch(patch: dict) -> None:
    """原子更新 ~/.config/thinksmart-client/config.json（保留原有字段与 0644 权限）。"""
    if not patch:
        return
    if CLIENT_CFG.is_symlink() or CLIENT_CFG.parent.is_symlink():
        raise ApiError('拒绝写入符号链接配置文件', 409)
    CLIENT_CFG.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if CLIENT_CFG.is_symlink():
        raise ApiError('拒绝写入符号链接配置文件', 409)
    lock_path = CLIENT_CFG.with_name('.config.lock')
    if lock_path.is_symlink():
        raise ApiError('拒绝写入符号链接配置文件', 409)
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if any(k in _IDLE_RULES for k in patch):
            try:
                data = json.loads(CLIENT_CFG.read_text(encoding='utf-8'))
                if not isinstance(data, dict):
                    raise ValueError('expected settings object')
            except FileNotFoundError:
                data = {}
            except (ValueError, OSError) as exc:
                raise ApiError('设备配置无法读取，已保留原文件，屏幕设置未保存', 503) from exc
        else:
            data = read_json(CLIENT_CFG, {})
            if not isinstance(data, dict):
                data = {}
        # Fallback when the local client was offline. A different page could
        # have edited the same rule between the HTTP attempt and the lock.
        for key, edit in patch.items():
            if key not in _IDLE_RULES:
                data[key] = edit
                continue
            normalize = _IDLE_RULES[key][0]
            current = data.get(key)
            try:
                base = normalize(current)
            except ValueError:
                current = base = stored_rule(normalize, current)
            try:
                merged = normalize(base, edit)
            except ValueError as exc:
                raise ApiError(str(exc)) from exc
            data[key] = {**current, **edit} if isinstance(current, dict) else merged
        tmp = CLIENT_CFG.with_name(f'.config.{secrets.token_hex(4)}.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o644)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                os.fchmod(f.fileno(), 0o644)
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write('\n')
                f.flush()
                os.fsync(f.fileno())
            if CLIENT_CFG.is_symlink():
                raise ApiError('拒绝写入符号链接配置文件', 409)
            os.replace(tmp, CLIENT_CFG)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(lock_fd)


def _split_alias_tokens(raw_val) -> list[str]:
    if isinstance(raw_val, list):
        items = [str(x) for x in raw_val]
    elif isinstance(raw_val, str):
        items = re.split(r'[,，;；|]+', raw_val)
    else:
        return []
    out = []
    for it in items:
        s = re.sub(r'\s+', ' ', it).strip()
        if 2 <= len(s) <= 40 and s not in out:
            out.append(s)
    return out[:30]


def _normalize_corrections_dict(raw_map) -> dict[str, list[str]]:
    """读取小智 asr_corrections（标准结构为 {正确写法: [错词1, 错词2]}，同时兼容旧的字符串值）。"""
    if not isinstance(raw_map, dict):
        return {}
    out = {}
    taken = set()
    for k, v in list(raw_map.items())[:200]:
        target = re.sub(r'\s+', ' ', str(k or '')).strip()
        if not target or len(target) > 40:
            continue
        aliases = []
        for a in _split_alias_tokens(v):
            al = a.lower()
            if al != target.lower() and al not in taken:
                taken.add(al)
                aliases.append(a)
        if aliases:
            out[target] = aliases
    return out


def _format_corrections_text(corr_map: dict[str, list[str]]) -> str:
    return '\n'.join(f'{target} = {", ".join(aliases)}' for target, aliases in corr_map.items() if aliases)


def _parse_corrections_input(raw_c) -> dict[str, list[str]]:
    """解析同音字纠错词典：支持「正确写法 = 错词1, 错词2」与「错词1, 错词2 -> 正确写法」两种直观写法。"""
    if isinstance(raw_c, dict):
        return _normalize_corrections_dict(raw_c)
    if not isinstance(raw_c, str):
        return {}
    merged_pairs = []
    for ln in raw_c.splitlines()[:200]:
        ln = ln.strip()
        if not ln or ln.startswith('#'):
            continue
        arrow_hit = None
        for sep in ('->', '→'):
            if sep in ln:
                left, right = ln.split(sep, 1)
                arrow_hit = (right, left)   # 错词 -> 正确写法
                break
        if arrow_hit is not None:
            merged_pairs.append(arrow_hit)
            continue
        for sep in ('=', ':', '：'):
            if sep in ln:
                left, right = ln.split(sep, 1)
                merged_pairs.append((left, right))   # 正确写法 = 错词1, 错词2
                break
    out = {}
    taken = set()
    for raw_t, raw_a in merged_pairs:
        target = re.sub(r'\s+', ' ', str(raw_t or '')).strip()
        if not target or len(target) > 40:
            continue
        bucket = out.setdefault(target, [])
        for a in _split_alias_tokens(raw_a):
            al = a.lower()
            if al != target.lower() and al not in taken:
                taken.add(al)
                bucket.append(a)
        if not bucket:
            out.pop(target, None)
    return out


def _parse_hotwords_input(raw_h) -> list[str]:
    if isinstance(raw_h, list):
        tokens = [str(x) for x in raw_h]
    elif isinstance(raw_h, str):
        tokens = re.split(r'[\r\n,，;；]+', raw_h)
    else:
        return []
    out, seen = [], set()
    for t in tokens:
        w = re.sub(r'\s+', ' ', t).strip()
        if not w or len(w) > 40:
            continue
        wl = w.lower()
        if wl not in seen:
            seen.add(wl)
            out.append(w)
            if len(out) >= 200:
                break
    return out


_TINY_STUDY_JPG_B64 = (
    '/9j/4AAQSkZJRgABAQAASABIAAD/4QBMRXhpZgAATU0AKgAAAAgAAYdpAAQAAAABAAAAGgAAAAAA'
    'A6ABAAMAAAABAAEAAKACAAQAAAABAAAAEKADAAQAAAABAAAAEAAAAAD/7QA4UGhvdG9zaG9wIDMu'
    'MAA4QklNBAQAAAAAAAA4QklNBCUAAAAAABDUHYzZjwCyBOmACZjs+EJ+/8AAEQgAEAAQAwEiAAIR'
    'AQMRAf/EAB8AAAEFAQEBAQEBAAAAAAAAAAABAgMEBQYHCAkKC//EALUQAAIBAwMCBAMFBQQEAAAB'
    'fQECAwAEEQUSITFBBhNRYQcicRQygZGhCCNCscEVUtHwJDNicoIJChYXGBkaJSYnKCkqNDU2Nzg5'
    'OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6g4SFhoeIiYqSk5SVlpeYmZqio6Slpqeo'
    'qaqys7S1tre4ubrCw8TFxsfIycrS09TV1tfY2drh4uPk5ebn6Onq8fLz9PX29/j5+v/EAB8BAAMB'
    'AQEBAQEBAQEAAAAAAAABAgMEBQYHCAkKC//EALURAAIBAgQEAwQHBQQEAAECdwABAgMRBAUhMQYS'
    'QVEHYXETIjKBCBRCkaGxwQkjM1LwFWJy0QoWJDThJfEXGBkaJicoKSo1Njc4OTpDREVGR0hJSlNU'
    'VVZXWFlaY2RlZmdoaWpzdHV2d3h5eoKDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5'
    'usLDxMXGx8jJytLT1NXW19jZ2uLj5OXm5+jp6vLz9PX29/j5+v/bAEMAAgICAgICAwICAwUDAwMF'
    'BgUFBQUGCAYGBgYGCAoICAgICAgKCgoKCgoKCgwMDAwMDA4ODg4ODw8PDw8PDw8PD//bAEMBAgIC'
    'BAQEBwQEBxALCQsQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQ'
    'EBAQEP/dAAQAAf/aAAwDAQACEQMRAD8A/cCiiigD/9k='
)


def _seal_study_envelope(secret_bytes: bytes, obj: dict) -> dict:
    """与 thinksmart-study.py 完全一致的 SHAKE256 + HMAC-SHA256 端到端密封信封，用于实测密钥匹配。"""
    enc = hmac.new(secret_bytes, b'study-vision enc req', hashlib.sha256).digest()
    mac = hmac.new(secret_bytes, b'study-vision mac req', hashlib.sha256).digest()
    nonce, ts = os.urandom(16), int(time.time())
    plain = json.dumps(obj, ensure_ascii=False).encode('utf-8')
    if plain:
        ks = hashlib.shake_256(enc + nonce).digest(len(plain))
        ct = (int.from_bytes(plain, 'big') ^ int.from_bytes(ks, 'big')).to_bytes(len(plain), 'big')
    else:
        ct = b''
    tag = hmac.new(mac, b'v1|%d|' % ts + nonce + ct, hashlib.sha256).digest()
    return {
        'v': 1,
        'ts': ts,
        'nonce': base64.b64encode(nonce).decode('ascii'),
        'ct': base64.b64encode(ct).decode('ascii'),
        'tag': base64.b64encode(tag).decode('ascii'),
    }


def _unseal_study_envelope(secret_bytes: bytes, env: dict, req_nonce: str) -> dict:
    """解封并校验 study-vision 响应信封（双向验证密钥、时效与请求随机数回显）。"""
    if not isinstance(env, dict) or env.get('v') != 1:
        raise ValueError('bad version')
    ts = env.get('ts')
    if type(ts) is not int or abs(int(time.time()) - ts) > 300:
        raise ValueError('timestamp skew')
    nonce = base64.b64decode(env['nonce'], validate=True)
    ct = base64.b64decode(env['ct'], validate=True)
    tag = base64.b64decode(env['tag'], validate=True)
    if len(nonce) != 16 or len(tag) != 32:
        raise ValueError('bad nonce/tag')
    enc = hmac.new(secret_bytes, b'study-vision enc resp', hashlib.sha256).digest()
    mac = hmac.new(secret_bytes, b'study-vision mac resp', hashlib.sha256).digest()
    expect = hmac.new(mac, b'v1|%d|' % ts + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expect):
        raise ValueError('bad hmac')
    if ct:
        ks = hashlib.shake_256(enc + nonce).digest(len(ct))
        plain = (int.from_bytes(ct, 'big') ^ int.from_bytes(ks, 'big')).to_bytes(len(ct), 'big')
    else:
        plain = b''
    obj = json.loads(plain.decode('utf-8'))
    if not isinstance(obj, dict) or obj.get('re') != req_nonce:
        raise ValueError('nonce mismatch')
    return obj


def _clear_study_voice_cache() -> None:
    """当学习陪伴提醒 TTS 地址或音色变更时，清理旧的已缓存语音片段，使新音色立即生效。"""
    vdir = STUDY_STATE / 'voice'
    if not vdir.is_dir() or vdir.is_symlink():
        return
    with contextlib.suppress(OSError):
        for p in vdir.glob('*.pcm'):
            if p.is_file() and not p.is_symlink():
                with contextlib.suppress(OSError):
                    p.unlink()


def _resolve_call_entry(raw_k: str) -> str:
    s = str(raw_k or '').strip()
    if not s:
        return ''
    hit = _CALL_ENTRY_LOOKUP.get(s.lower())
    if hit:
        return hit
    if re.fullmatch(r'GrokBot_[\w\u4e00-\u9fff]{1,48}', s):
        return s
    return ''


def _normalize_call_learning(ln: dict) -> dict:
    if not isinstance(ln, dict):
        return {'active': False, 'target': None, 'left': 0, 'need': 3, 'got': [], 'samples': [], 'remaining': 0, 'seconds_left': 0}
    raw_samples = ln.get('samples') if isinstance(ln.get('samples'), list) else (ln.get('got') if isinstance(ln.get('got'), list) else [])
    samples = []
    for s in raw_samples[:10]:
        if isinstance(s, dict):
            samples.append({'text': str(s.get('text') or '')[:80], 'alias': str(s.get('alias') or '')[:40]})
    need = int(ln.get('count') or ln.get('need') or 3)
    rem = int(ln['seconds_left']) if isinstance(ln.get('seconds_left'), (int, float)) else int(ln.get('remaining') or 0)
    left = int(ln['left']) if isinstance(ln.get('left'), (int, float)) else max(0, need - len(samples))
    return {
        'active': bool(ln.get('active')),
        'target': ln.get('target'),
        'left': max(0, left),
        'need': max(1, need),
        'got': samples,
        'samples': samples,
        'remaining': max(0, rem),
        'seconds_left': max(0, rem),
    }


def _synth_marimba_wav() -> bytes:
    """合成与机身 alarms.py 清晨木琴完全一致的 8 音符木琴旋律（24kHz PCM16 WAV，仅浏览器试听，机身扬声器零出声）。"""
    sr = 24000
    n_tot = int(sr * 1.6)
    acc = [0.0] * n_tot
    notes = (1046.5, 1318.5, 1568.0, 2093.0, 1568.0, 1318.5, 1046.5, 1568.0)
    n_bar = int(sr * 0.6)
    two_pi = 2.0 * math.pi
    for idx, freq in enumerate(notes):
        st = int(sr * 0.13 * idx)
        for i in range(min(n_bar, n_tot - st)):
            t = i / sr
            att = min(1.0, t / 0.0015)
            v = att * (
                math.sin(two_pi * freq * t) * math.exp(-6.0 * t)
                + 0.35 * math.sin(two_pi * 4.0 * freq * t) * math.exp(-26.0 * t)
                + 0.10 * math.sin(two_pi * 9.9 * freq * t) * math.exp(-40.0 * t)
            )
            acc[st + i] += v
    pk = max((abs(x) for x in acc), default=1.0) or 1.0
    scale = 0.6 * 32767.0 / pk
    pcm = struct.pack(f'<{n_tot}h', *(max(-32767, min(32767, int(x * scale))) for x in acc))
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return buf.getvalue()


_CALL_PREFIXES = frozenset({'嗨', '嘿', 'hi', 'hey'})


def _clamp_burst_gap(val, default=2.5):
    try:
        if isinstance(val, bool) or val is None or val == '':
            return default
        f = round(max(1.0, min(8.0, _finite_float(val))), 1)
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError, OverflowError):
        return default


def _normalize_call_models(raw_m) -> dict[str, list[str]]:
    if not isinstance(raw_m, dict):
        return {}
    out, taken = {}, set()
    for raw_k, raw_v in list(raw_m.items())[:25]:
        ent = _resolve_call_entry(raw_k)
        if not ent:
            continue
        vals = raw_v if isinstance(raw_v, list) else [str(raw_v or '')]
        bucket = out.setdefault(ent, [])
        for it in vals:
            for tok in re.split(r'[,，;；|]+', str(it or '')):
                a = _CALL_ALIAS_BAD.sub('', tok.strip()).lower()
                if 2 <= len(a) <= 24 and a not in _CALL_PREFIXES and a not in taken:
                    taken.add(a)
                    bucket.append(a)
        if not bucket:
            out.pop(ent, None)
    return out


def _format_call_models_text(m_map: dict[str, list[str]]) -> str:
    return '\n'.join(f'{ent} = {", ".join(als)}' for ent, als in m_map.items() if als)


def _parse_call_models_input(raw_c) -> dict[str, list[str]]:
    if isinstance(raw_c, dict):
        return _normalize_call_models(raw_c)
    if not isinstance(raw_c, str):
        return {}
    raw_dict = {}
    for ln in raw_c.splitlines()[:30]:
        ln = ln.strip()
        if not ln or ln.startswith('#'):
            continue
        for sep in ('=', ':', '：', '->', '→'):
            if sep in ln:
                left, right = ln.split(sep, 1)
                ent = _resolve_call_entry(left.strip())
                if not ent:
                    raise ApiError(f'未知的模型标识「{left.strip()[:30]}」，请使用如 DeepSeekLLM / OpenAILLM / GeminiAPI / ClaudeAPI / GrokBot_*')
                raw_dict.setdefault(ent, []).extend(re.split(r'[,，;；|]+', right))
                break
    return _normalize_call_models(raw_dict)


def _parse_news_sources(raw_s) -> str:
    parts = [x.strip() for x in re.split(r'[;；,，、\r\n]+', str(raw_s or '')) if x.strip()]
    if not parts:
        return '澎湃新闻;百度热搜;财联社'
    out = []
    for p in parts[:20]:
        if p not in NEWSNOW_CHANNEL_MAP:
            raise ApiError(f'没有「{p[:24]}」这个新闻来源，点输入框下面的名字来选')
        if p not in out:
            out.append(p)
    return ';'.join(out)


def _model_entry_label(entry: str) -> str:
    s = str(entry or '').strip()
    if not s:
        return '未知模型'
    if s in VENDOR_BY_ENTRY:
        return VENDOR_BY_ENTRY[s]['label']
    return s


def _chat_display_text(content) -> str:
    text = str(content or '')
    if text.startswith('{') and text.endswith('}'):
        with contextlib.suppress(ValueError):
            data = json.loads(text)
            if isinstance(data, dict) and 'content' in data:
                return str(data['content'] or '')
    return text


def _sqlite_read_chat_history(db_path: Path, pref_dev: str = '', limit: int = 80) -> dict:
    empty = {'device': pref_dev or 'default', 'devices': [], 'models': {}}
    if db_path.parent.is_symlink() or not db_path.is_file() or db_path.is_symlink():
        return empty
    lim = max(1, min(200, int(limit or 80)))
    try:
        con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=2.0)
        try:
            devs = []
            seen_d = set()
            for row in con.execute('SELECT device FROM messages GROUP BY device ORDER BY MAX(created) DESC').fetchall():
                d = str(row[0] or '').strip()
                if d and d not in seen_d:
                    seen_d.add(d)
                    devs.append(d)
            for row in con.execute('SELECT device FROM device_memory ORDER BY updated DESC').fetchall():
                d = str(row[0] or '').strip()
                if d and d not in seen_d:
                    seen_d.add(d)
                    devs.append(d)
            chosen = pref_dev.strip()
            if not chosen or (devs and chosen not in seen_d):
                chosen = next((d for d in devs if 'selftest' not in d), None) or (devs[0] if devs else (chosen or 'default'))
            m_rows = con.execute('SELECT model FROM messages WHERE device=? GROUP BY model ORDER BY MAX(id) DESC', (chosen,)).fetchall()
            models_out = {}
            for (m_name,) in m_rows:
                m_str = str(m_name or '').strip()
                if not m_str:
                    continue
                rows = con.execute(
                    'SELECT id, role, content, tool_calls, created FROM messages WHERE device=? AND model=? ORDER BY id DESC LIMIT ?',
                    (chosen, m_str, lim * 3),
                ).fetchall()
                items = []
                for mid, role, content, tool_calls, created in reversed(rows):
                    if role not in ('user', 'assistant') or tool_calls:
                        continue
                    txt = _chat_display_text(content).strip()
                    if not txt or txt.startswith('[系统提示]'):
                        continue
                    interrupted = (role == 'assistant' and txt.endswith('……'))
                    if interrupted and txt != '……':
                        txt = txt[:-2]
                    items.append({
                        'id': int(mid),
                        'role': 'user' if role == 'user' else 'bot',
                        'text': txt,
                        'time': float(created or 0),
                        'interrupted': interrupted,
                    })
                if items:
                    models_out[m_str] = items[-lim:]
            return {'device': chosen, 'devices': devs, 'models': models_out}
        finally:
            con.close()
    except Exception:
        return empty


def _sqlite_delete_chat(db_path: Path, device: str, model: str = '', memory_only: bool = False) -> int:
    if db_path.parent.is_symlink() or not db_path.is_file() or db_path.is_symlink():
        return 0
    con = sqlite3.connect(str(db_path), timeout=3.0, isolation_level=None)
    try:
        con.execute('BEGIN IMMEDIATE')
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if model:
                deleted = int(con.execute('DELETE FROM messages WHERE device=? AND model=?', (device, model)).rowcount or 0) if 'messages' in tables else 0
                if 'memory_progress' in tables:
                    con.execute('DELETE FROM memory_progress WHERE device=? AND model=?', (device, model))
            elif memory_only:
                if 'device_memory' in tables:
                    con.execute('DELETE FROM device_memory WHERE device=?', (device,))
                if 'memory_progress' in tables:
                    con.execute('DELETE FROM memory_progress WHERE device=?', (device,))
                deleted = 0
            else:
                deleted = int(con.execute('DELETE FROM messages WHERE device=?', (device,)).rowcount or 0) if 'messages' in tables else 0
                if 'device_memory' in tables:
                    con.execute('DELETE FROM device_memory WHERE device=?', (device,))
                if 'memory_progress' in tables:
                    con.execute('DELETE FROM memory_progress WHERE device=?', (device,))
            con.execute('COMMIT')
            if deleted > 0:
                with contextlib.suppress(sqlite3.Error):
                    fl = con.execute('PRAGMA freelist_count').fetchone()
                    if fl and int(fl[0] or 0) > 64:
                        con.execute('VACUUM')
                        con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            return deleted
        except BaseException:
            with contextlib.suppress(Exception):
                con.execute('ROLLBACK')
            raise
    finally:
        con.close()


_SQLITE_MEM_CACHE_LOCK = threading.Lock()
_SQLITE_MEM_CACHE = {'sig': None, 'rows': None}


def _sqlite_read_memory(db_path: Path, pref_dev: str = '') -> dict:
    if not db_path.is_file() or db_path.is_symlink():
        return {'device': pref_dev or 'default', 'summary': '', 'version': 0, 'updated': None, 'source': ''}
    try:
        st_m = os.lstat(db_path)
        wal_p = Path(str(db_path) + '-wal')
        try:
            st_w = os.lstat(wal_p)
            wal_sig = (st_w.st_ino, st_w.st_mtime_ns, st_w.st_size)
        except OSError:
            wal_sig = None
        db_sig = (str(db_path), st_m.st_ino, st_m.st_mtime_ns, st_m.st_size, wal_sig)
        with _SQLITE_MEM_CACHE_LOCK:
            rows = _SQLITE_MEM_CACHE['rows'] if _SQLITE_MEM_CACHE['sig'] == db_sig else None
        if rows is None:
            con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=2.0)
            try:
                rows = con.execute('SELECT device, summary, version, source, updated FROM device_memory ORDER BY updated DESC').fetchall()
            finally:
                con.close()
            with _SQLITE_MEM_CACHE_LOCK:
                _SQLITE_MEM_CACHE['sig'] = db_sig
                _SQLITE_MEM_CACHE['rows'] = rows
        chosen = None
        if pref_dev:
            chosen = next((r for r in rows if r[0] == pref_dev), None)
        if chosen is None:
            chosen = next((r for r in rows if 'selftest' not in str(r[0])), None) or (rows[0] if rows else None)
        if chosen:
            return {'device': str(chosen[0]), 'summary': str(chosen[1] or ''), 'version': int(chosen[2] or 0),
                    'source': str(chosen[3] or ''), 'updated': chosen[4]}
    except Exception:
        pass
    return {'device': pref_dev or 'default', 'summary': '', 'version': 0, 'updated': None, 'source': ''}


def _sqlite_write_memory(db_path: Path, device: str, summary: str, expect_version: int | None) -> tuple[bool, dict]:
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if db_path.is_symlink():
        raise ApiError('拒绝写入符号链接数据库', 409)
    db_path.touch(mode=0o600, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=3.0, isolation_level=None)
    try:
        con.execute('PRAGMA journal_mode=WAL')
        con.execute(
            'CREATE TABLE IF NOT EXISTS device_memory ('
            'device TEXT PRIMARY KEY, summary TEXT NOT NULL DEFAULT "", '
            'version INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT "", updated REAL NOT NULL)'
        )
        con.execute('BEGIN IMMEDIATE')
        try:
            row = con.execute('SELECT summary, version, source, updated FROM device_memory WHERE device=?', (device,)).fetchone()
            cur_ver = int(row[1]) if row else 0
            if expect_version is not None and cur_ver != expect_version:
                con.execute('ROLLBACK')
                return False, {'summary': row[0] if row else '', 'version': cur_ver, 'source': row[2] if row else '', 'updated': row[3] if row else None}
            new_ver = cur_ver + 1
            now_ts = time.time()
            src = 'manual' if summary.strip() else 'cleared'
            con.execute(
                'INSERT INTO device_memory(device, summary, version, source, updated) VALUES (?, ?, ?, ?, ?) '
                'ON CONFLICT(device) DO UPDATE SET summary=excluded.summary, version=excluded.version, source=excluded.source, updated=excluded.updated',
                (device, summary, new_ver, src, now_ts),
            )
            con.execute('COMMIT')
            return True, {'summary': summary, 'version': new_ver, 'source': src, 'updated': now_ts}
        except BaseException:
            with contextlib.suppress(Exception):
                con.execute('ROLLBACK')
            raise
    finally:
        con.close()


# ============================== 应用 ==============================
class _TrackedFileResponse(web.FileResponse):
    def __init__(self, admin, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._admin = admin

    async def prepare(self, request):
        self._admin.active_reqs += 1
        try:
            return await super().prepare(request)
        finally:
            self._admin.active_reqs = max(0, self._admin.active_reqs - 1)
            self._admin.last_active_mono = time.monotonic()


class Admin:
    def __init__(self):
        self.auth = Auth(STATE_DIR)
        self.wan_gate = WanGate(STATE_DIR)
        self.limiter = Limiter()
        self.trash = Trash(STATE_DIR)
        self.secret = mihomo_secret()
        self.sess = None
        self.auth_sem = asyncio.Semaphore(2)
        self.upload_sem = asyncio.Semaphore(3)
        self.inflight_bytes = {'local': 0, 'usb': 0}
        self.space_lock = threading.Lock()
        self.fs_lock = threading.Lock()     # 挑名字 + 改名：上传、导入、删除、恢复共用（只在线程里拿，不跨 await）
        self.cfg_lock = threading.RLock()   # 串行读写 .config.yaml 与各服务 JSON 配置
        self.job = None
        self.job_thread = None
        self.ws_count = 0
        self.active_reqs = 0
        self.open_ws = set()
        self._qq_lh_cache = None
        self.open_clash_reqs = set()
        self.page_cache = {}
        self._probe_etag_memo = {}
        self.last_active_mono = time.monotonic()
        for _ui_fn in ('index.html', 'favicon.svg', 'icon.png'):
            with contextlib.suppress(OSError):
                self._read_ui(_ui_fn)
        with contextlib.suppress(Exception):
            self.auth.record()

    def wan_enabled(self) -> bool:
        return self.wan_gate.enabled()

    def set_wan_enabled(self, on: bool) -> dict:
        rec = self.wan_gate.set_enabled(on)
        if on:
            self.limiter.clear_prefix('wan:')
        return rec

    # ---------- 页面 ----------
    def _read_ui(self, name: str):
        now_m = time.monotonic()
        hit = self.page_cache.get(name)
        if UI_DIR == Path('/usr/local/share/thinksmart-admin') and hit and len(hit) >= 5 and (now_m - hit[4]) < 2.0:
            return hit[1], hit[2]
        p = UI_DIR / name
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode):
            raise FileNotFoundError(name)
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        if hit and hit[0] == sig:
            if len(hit) >= 5:
                self.page_cache[name] = (hit[0], hit[1], hit[2], hit[3], now_m)
            return hit[1], hit[2]
        data = p.read_bytes()
        etag = '"' + hashlib.sha1(data).hexdigest()[:16] + '"'
        gz = None
        if name == 'index.html' and len(data) >= 1024:
            import gzip as _gzip
            gz = (_gzip.compress(data, compresslevel=6), '"' + etag.strip('"') + '-gz"')
        self.page_cache[name] = (sig, data, etag, gz, now_m)
        return data, etag

    async def page(self, request):
        try:
            data, etag = self._read_ui('index.html')
        except OSError:
            return web.Response(status=503, text='管理后台页面文件缺失', content_type='text/plain')
        hit = self.page_cache.get('index.html')
        gz_pair = hit[3] if (hit and len(hit) > 3) else None
        want_gz = bool(gz_pair and accepts_gzip(request.headers.get('Accept-Encoding')))
        use_etag = gz_pair[1] if want_gz else etag
        hdrs = {'Cache-Control': 'no-cache', 'ETag': use_etag, 'Vary': 'Accept-Encoding',
                'X-Frame-Options': 'DENY', 'Referrer-Policy': 'no-referrer',
                'X-Content-Type-Options': 'nosniff', 'Content-Security-Policy': PAGE_CSP,
                'Permissions-Policy': 'camera=(self), microphone=(self), fullscreen=(self)'}
        if etag_matches(request.headers.get('If-None-Match'), use_etag):
            return web.Response(status=304, headers=hdrs)
        if want_gz:
            hdrs['Content-Encoding'] = 'gzip'
            return web.Response(body=gz_pair[0], content_type='text/html', charset='utf-8', headers=hdrs)
        return web.Response(body=data, content_type='text/html', charset='utf-8', headers=hdrs)

    async def asset(self, request):
        name = request.match_info['name']
        types = {'favicon.svg': 'image/svg+xml', 'icon.png': 'image/png', 'remote-mi-2.webp': 'image/webp'}
        # Claude 12-16：主题商店的预览图（设备上真实拍的桌面截图，演示数据），只认这一种文件名
        ctype = types.get(name) or ('image/webp' if THEME_SHOT_RE.fullmatch(name) else '')
        if not ctype:
            raise web.HTTPNotFound()
        try:
            data, etag = self._read_ui(name)
        except OSError:
            raise web.HTTPNotFound()
        hdrs = {'Cache-Control': 'max-age=86400', 'ETag': etag, 'X-Content-Type-Options': 'nosniff'}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=data, content_type=ctype, headers=hdrs)

    async def redirect_slash(self, _request):
        raise web.HTTPPermanentRedirect('/admin/')

    # ---------- 登录 ----------
    def _cookie(self, resp, request, token, ttl, remember):
        _host, proto = entry_host_proto(request)
        sec = (proto == 'https')
        resp.set_cookie(COOKIE, token, path='/admin', httponly=True, samesite='Strict',
                        secure=sec, max_age=ttl if remember else None)
        resp.set_cookie(COOKIE_WAN, token, path='/', httponly=True, samesite='Strict',
                        secure=sec, max_age=ttl if remember else None)

    def _clear_cookies(self, resp, request):
        _host, proto = entry_host_proto(request)
        sec = (proto == 'https')
        resp.set_cookie(COOKIE, '', path='/admin', httponly=True, samesite='Strict', secure=sec, max_age=0)
        resp.set_cookie(COOKIE_WAN, '', path='/', httponly=True, samesite='Strict', secure=sec, max_age=0)

    def _sync_wan_cookie(self, resp, request):
        tok = request.cookies.get(COOKIE)
        s = self.auth.check(tok) if tok else None
        if not s:
            return resp
        _host, proto = entry_host_proto(request)
        sec = (proto == 'https')
        now_i = int(time.time())
        ttl = int(s.get('ttl') or SHORT_SESSION)
        seen = int(s.get('seen') or now_i)
        rem = max(60, ttl - max(0, now_i - seen))
        remember = ttl > SHORT_SESSION
        resp.set_cookie(COOKIE_WAN, tok, path='/', httponly=True, samesite='Strict',
                        secure=sec, max_age=rem if remember else None)
        return resp

    async def session(self, request):
        rec = self.auth.record()
        on = rec is not None
        vpn = is_vpn_tunnel(request)
        wan_req = is_wan_request(request)
        s = self.auth.check(request.cookies.get(COOKIE)) if on else None
        _host, proto = entry_host_proto(request)
        entry = 'vps' if vpn else ('wan' if wan_req else 'lan')
        logged_in = True if vpn else ((not on and not wan_req) or bool(s))
        resp = jok(
            logged_in=logged_in,
            spectrum=bool(_ts_themes and _ts_themes.spectrum_active()),
            password_on=on,
            username=self.auth.username() if logged_in else '',
            wan_enabled=self.wan_enabled(),
            wan_url=_wan_public_url() if logged_in else '',
            vps_url=os.environ.get('ADMIN_VPS_URL', '').strip() if logged_in else '',
            lan_url=_detect_lan_admin_url() if logged_in else '',
            vpn_configured=bool(_vpn_tunnel_nets()) if logged_in else False,
            sessions=self.auth.count() if logged_in else 0,
            need_setup=False,
            entry=entry,
            plugins=_ts_plugins.effective_flags() if (_ts_plugins is not None and logged_in) else {},
        )
        if s is not None and request.cookies.get(COOKIE_WAN) != request.cookies.get(COOKIE):
            return self._sync_wan_cookie(resp, request)
        return resp

    async def login(self, request):
        data = await json_body(request, 4096)
        uname = data.get('username')
        pw = data.get('password')
        remember = data.get('remember', True) is not False
        key = client_key(request)
        rec = self.auth.record()
        if rec is None:
            raise ApiError('没有设置密码，不用登录', 409)
        if not isinstance(uname, str) or not uname.strip() or not isinstance(pw, str) or not pw or len(pw) > 256:
            raise ApiError('请输入账号和密码')
        exp_user = str(rec.get('username') or 'admin').strip() or 'admin'
        async with self.auth_sem:
            wait = self.limiter.wait(key)
            if wait:
                raise ApiError(f'输错次数太多，请 {max(1, (wait + 59) // 60)} 分钟后再试', 429)
            pw_ok = await asyncio.get_running_loop().run_in_executor(None, verify_password, pw, rec)
            user_ok = hmac.compare_digest(uname.strip().encode('utf-8'), exp_user.encode('utf-8'))
            if not (pw_ok and user_ok):
                self.limiter.fail(key)
                log.info('login failed (%s)', 'proxied' if key != 'direct' else 'direct')
                await asyncio.sleep(0.6)
                raise ApiError('账号或密码不对', 403)
            self.limiter.ok(key)
        token, ttl = self.auth.create(remember, request.headers.get('User-Agent', ''))
        wan_req = is_wan_request(request)
        resp = jok(
            username=exp_user,
            wan_enabled=self.wan_enabled(),
            wan_url=_wan_public_url(),
            vps_url=os.environ.get('ADMIN_VPS_URL', '').strip(),
            lan_url=_detect_lan_admin_url(),
            vpn_configured=bool(_vpn_tunnel_nets()),
            sessions=self.auth.count(),
            entry='wan' if wan_req else 'lan',
            plugins=_ts_plugins.effective_flags() if _ts_plugins is not None else {},
        )
        self._cookie(resp, request, token, ttl, remember)
        log.info('login ok')
        asyncio.get_running_loop().call_later(0.2, _trim_admin_heap_now)
        return resp

    async def logout(self, request):
        data = await json_body(request, 1024)
        tok = request.cookies.get(COOKIE)
        if data.get('all'):
            self.auth.revoke_all()
        else:
            self.auth.revoke(tok)
        resp = jok()
        self._clear_cookies(resp, request)
        return resp

    async def change_password(self, request):
        data = await json_body(request, 4096)
        old, new = data.get('old'), data.get('new')
        remove = bool(data.get('remove'))
        key = client_key(request)
        wait = self.limiter.wait(key)
        if wait:
            raise ApiError(f'输错次数太多，请 {max(1, (wait + 59) // 60)} 分钟后再试', 429)
        rec = self.auth.record()
        if remove:
            raise ApiError('为保障设备安全，管理后台必须保留账号与密码，支持修改但不支持取消', 400)
        if rec is None:
            if not isinstance(new, str) or len(new) < MIN_PASSWORD or len(new) > 128:
                raise ApiError(f'新密码至少 {MIN_PASSWORD} 位')
            new_user = clean_username(data['username']) if (isinstance(data.get('username'), str) and data['username'].strip()) else 'admin'
            async with self.auth_sem:
                if self.auth.record() is not None:
                    raise ApiError('密码刚刚已经设置过了，请刷新页面', 409)
                new_rec = await asyncio.get_running_loop().run_in_executor(None, hash_password, new, new_user)
            token, ttl = self.auth.enable_password(new_rec, request.headers.get('User-Agent', ''))
            resp = jok(password_on=True, username=new_user)
            self._cookie(resp, request, token, ttl, True)
            log.info('password enabled from the page')
            return resp
        cur_user = self.auth.username()
        new_user = clean_username(data['username']) if (isinstance(data.get('username'), str) and data['username'].strip()) else cur_user
        want_pw = isinstance(new, str) and new != ''
        if want_pw and (len(new) < MIN_PASSWORD or len(new) > 128):
            raise ApiError(f'新密码至少 {MIN_PASSWORD} 位')
        if not want_pw and new_user == cur_user:
            raise ApiError(f'新密码至少 {MIN_PASSWORD} 位')
        async with self.auth_sem:
            wait2 = self.limiter.wait(key)
            if wait2:
                raise ApiError(f'输错次数太多，请 {max(1, (wait2 + 59) // 60)} 分钟后再试', 429)
            ok = isinstance(old, str) and await asyncio.get_running_loop().run_in_executor(None, verify_password, old, rec)
            if not ok:
                self.limiter.fail(key)
                raise ApiError('原密码不对', 403)
            self.limiter.ok(key)
            if want_pw:
                new_rec = await asyncio.get_running_loop().run_in_executor(None, hash_password, new, new_user)
            else:
                new_rec = dict(rec)
                new_rec['username'] = new_user
                new_rec['set_at'] = int(time.time())
        self.auth.set_password_record(new_rec, keep_token=request.cookies.get(COOKIE))    # 其他设备要重新登录
        log.info('password updated from the page')
        asyncio.get_running_loop().call_later(0.2, _trim_admin_heap_now)
        return self._sync_wan_cookie(jok(password_on=True, username=new_user), request)

    async def set_wan_access(self, request):
        data = await json_body(request, 1024)
        enabled = bool(data.get('enabled'))
        if enabled and self.auth.record() is None:
            raise ApiError('开启外网访问前请先设置后台登录账号与密码', 400)
        self.set_wan_enabled(enabled)
        log.info('wan_access changed: enabled=%s', enabled)
        resp = jok(wan_enabled=enabled, wan_url=_wan_public_url())
        return self._sync_wan_cookie(resp, request) if enabled else resp

    async def market(self, request):
        body = await json_body(request, 4096) if request.method == 'POST' else None
        if body and body.get('key') and self.auth.record() is None:
            raise ApiError('保存同花顺密钥前，请先设置后台登录密码', 400)
        seeking = request.path.endswith('/search')
        url = HOME_API + '/api/home/market/' + ('search' if seeking else 'settings')
        params = {k: request.query[k][:900] for k in ('q', 'brief') if k in request.query}
        headers = {'X-TS-Internal': '1'}
        if body and body.get('action') == 'saver':
            if body.get('style') not in ('market', 'flip') or type(body.get('enabled')) is not bool:
                raise ApiError('请选择有效的屏保', 400)
            url, params = CLIENT_API + '/api/screensaver', None
            body = {'style': body['style'], 'enabled': body['enabled']}
            headers = {'Host': '127.0.0.1:8090'}
        elif body and body.get('action') == 'preview_saver':
            if _ts_plugins is not None and not _ts_plugins.is_plugin_enabled('market'):
                raise ApiError('请先启用金融行情', 409)
            url, params = CLIENT_API + '/api/screensaver/preview', None
            body = {'style': 'market'}
            headers = {'Host': '127.0.0.1:8090'}
        try:
            async with self.sess.request(
                'POST' if body is not None else 'GET', url, headers=headers, json=body, params=params,
                allow_redirects=False, timeout=aiohttp.ClientTimeout(total=18, sock_connect=2),
            ) as resp:
                raw_txt = await resp.text()
                try:
                    data = json.loads(raw_txt) if raw_txt else {}
                except ValueError:
                    data = {}
                if not isinstance(data, dict):
                    data = {}
                if resp.status != 200 or not data.get('ok'):
                    # Preserve upstream status codes (409 conflict, 500/503 transient errors, 413 payload limit)
                    # so the Admin UI retry queue never silently drops edits on transient 5xx failures.
                    err_status = (
                        resp.status if resp.status in (400, 403, 404, 409, 413, 500, 502, 503, 504)
                        else (502 if resp.status >= 500 else 400)
                    )
                    raise ApiError(data.get('error') or '行情操作失败', err_status)
            if 'screensaver' not in data and not seeking and not (params or {}).get('brief'):
                data['screensaver'] = await self._fetch_client_screensaver()
        except ApiError:
            raise
        except asyncio.TimeoutError:
            raise ApiError('行情服务响应超时，请稍后重试', 504)
        except (aiohttp.ClientError, ValueError, AttributeError):
            raise ApiError('行情服务暂时不可用，请稍后重试', 502)
        return web.json_response(data, headers=NO_STORE)

    async def remote_mic(self, request):
        body = await json_body(request, 4096) if request.method == 'POST' else None
        try:
            async with self.sess.request(
                'POST' if body is not None else 'GET', CLIENT_API + '/api/remote-mic',
                headers={'X-ThinkSmart-Admin': 'remote-mic'}, json=body, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=10, sock_connect=2),
            ) as resp:
                data = await resp.json()
                if not isinstance(data, dict):
                    raise ValueError('invalid json')
                if resp.status != 200 or not data.get('ok'):
                    # 401 留给后台自己的登录：网页看到它会退回登录页
                    st = resp.status if 400 <= resp.status < 500 and resp.status != 401 else 400
                    raise ApiError(data.get('error') or '无线麦操作失败', st)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, AttributeError):
            raise ApiError('无线麦暂时不可用，请稍后重试', 502)
        return web.json_response(data, headers=NO_STORE)

    async def get_plugins(self, _request):
        if _ts_plugins is None:
            raise ApiError('插件管理模块未安装', 500)
        res = await _ts_plugins.call_plugin_ctl_async({'action': 'status'})
        raw = _COMPACT_JSON_ENC(res).encode('utf-8')
        return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def set_plugins(self, request):
        if _ts_plugins is None:
            raise ApiError('插件管理模块未安装', 500)
        data = await json_body(request, 8192)
        if 'preset' in data and data['preset'] is not None:
            raise ApiError('已取消快捷场景模板，请手动逐项开关插件', 400)
        elif isinstance(data.get('plugins'), dict) and data['plugins']:
            plg, err = _ts_plugins.expand_plugin_updates(data['plugins'])
            if err or plg is None:
                raise ApiError(err or '请求包含无效插件开关', 400)
            payload = {'action': 'set', 'plugins': plg}
        else:
            raise ApiError('请求需包含 plugins 开关字典', 400)
        res = await _ts_plugins.call_plugin_ctl_async(payload, timeout=35.0)
        status_code = 200 if res.get('ok') else 502
        raw = _COMPACT_JSON_ENC(res).encode('utf-8')
        return web.Response(status=status_code, body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def get_ota(self, _request):
        if _ts_ota is None:
            raise ApiError('OTA 更新模块未安装', 500)
        res = await _ts_ota.call_ota_ctl_async({'action': 'status'}, timeout=15.0)
        raw = _COMPACT_JSON_ENC(res).encode('utf-8')
        return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def post_ota(self, request):
        if _ts_ota is None:
            raise ApiError('OTA 更新模块未安装', 500)
        data = await json_body(request, 8192)
        act_raw = str(data.get('action') or '').strip().lower()
        if act_raw not in ('status', 'config', 'check', 'apply', 'rollback'):
            raise ApiError(f'不支持的 OTA 操作: {act_raw or "empty"}', 400)
        payload, err = _ts_ota.validate_ota_payload(data)
        if err or payload is None:
            raise ApiError(err or '无效更新请求', 400)
        timeout_s = 60.0 if payload.get('action') == 'check' else 40.0
        res = await _ts_ota.call_ota_ctl_async(payload, timeout=timeout_s)
        err_s = str(res.get('error') or '')
        if res.get('ok'):
            status_code = 200
        elif any(k in err_s for k in ('正在执行', '正在运行', '已有正在进行', '请完成后再试')):
            status_code = 409
        else:
            status_code = 502
        raw = _COMPACT_JSON_ENC(res).encode('utf-8')
        return web.Response(status=status_code, body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def _ota_aux_call(self, payload: dict[str, object], timeout: float = 20.0) -> tuple[dict, web.Response]:
        if _ts_ota is None:
            raise ApiError('系统运维模块未安装', 500)
        res = await _ts_ota.call_ota_ctl_async(payload, timeout=timeout)
        err_s = str(res.get('error') or '')
        if res.get('ok'):
            status_code = 200
        elif err_s.startswith('OTA 更新控制响应超时'):
            status_code = 504
        elif any(k in err_s for k in ('已有正在进行', '正在执行', '正在运行', '正在处理', '正在安装', '进行中', '请完成后再试', '请完成后再卸载')):
            status_code = 409
        else:
            status_code = 502
        raw = _COMPACT_JSON_ENC(res).encode('utf-8')
        return res, web.Response(status=status_code, body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def get_deps_status(self, _request):
        _res, resp = await self._ota_aux_call({'action': 'deps-check'}, timeout=20.0)
        return resp

    async def post_deps_repair(self, request):
        if _ts_ota is None:
            raise ApiError('系统运维模块未安装', 500)
        data = await json_body(request, 4096)
        raw_req: dict[str, object] = {'action': 'deps-repair'}
        if isinstance(data.get('proxy_url'), str) and data['proxy_url'].strip():
            raw_req['proxy_url'] = data['proxy_url'].strip()
        payload, err = _ts_ota.validate_ota_payload(raw_req)
        if err or payload is None:
            raise ApiError(err or '无效依赖修复请求', 400)
        _res, resp = await self._ota_aux_call(payload, timeout=25.0)
        return resp

    async def get_clash_setup_status(self, _request):
        res, resp = await self._ota_aux_call({'action': 'clash-status'}, timeout=15.0)
        if res.get('ui_ok'):
            st_inst = res.get('installing') if isinstance(res.get('installing'), dict) else {}
            if st_inst.get('state') == 'done':
                c_ui = getattr(self, '_clash_ui_cache', None)
                if isinstance(c_ui, dict):
                    c_ui.clear()
        return resp

    async def post_clash_setup_install(self, request):
        if _ts_ota is None:
            raise ApiError('系统运维模块未安装', 500)
        data = await json_body(request, 4096)
        raw_req: dict[str, object] = {
            'action': 'clash-install',
            'force': bool(data.get('force')),
        }
        if isinstance(data.get('proxy_url'), str) and data['proxy_url'].strip():
            raw_req['proxy_url'] = data['proxy_url'].strip()
        payload, err = _ts_ota.validate_ota_payload(raw_req)
        if err or payload is None:
            raise ApiError(err or '无效 Clash 安装请求', 400)
        c_ui = getattr(self, '_clash_ui_cache', None)
        if isinstance(c_ui, dict):
            c_ui.clear()
        _res, resp = await self._ota_aux_call(payload, timeout=25.0)
        return resp

    async def post_clash_setup_uninstall(self, _request):
        if _ts_ota is None:
            raise ApiError('系统运维模块未安装', 500)
        res, resp = await self._ota_aux_call({'action': 'clash-uninstall'}, timeout=90.0)
        c_ui = getattr(self, '_clash_ui_cache', None)
        if isinstance(c_ui, dict):
            c_ui.clear()
        if res.get('ok'):
            _STORAGE_CACHE['at'] = 0.0
            _STORAGE_CACHE['data'] = None
        return resp

    async def get_study_local_status(self, _request):
        res, resp = await self._ota_aux_call({'action': 'study-local-status'}, timeout=15.0)
        st_inst = res.get('installing') if isinstance(res.get('installing'), dict) else {}
        if res.get('installed') and st_inst.get('state') == 'done':
            memo_map = getattr(self, '_probe_etag_memo', None)
            if isinstance(memo_map, dict):
                memo_map.pop(STUDY_API + '/api/study', None)
        return resp

    async def post_study_local_install(self, request):
        if _ts_ota is None:
            raise ApiError('系统运维模块未安装', 500)
        data = await json_body(request, 4096)
        raw_req: dict[str, object] = {
            'action': 'study-local-install',
            'force': bool(data.get('force')),
        }
        if isinstance(data.get('proxy_url'), str) and data['proxy_url'].strip():
            raw_req['proxy_url'] = data['proxy_url'].strip()
        payload, err = _ts_ota.validate_ota_payload(raw_req)
        if err or payload is None:
            raise ApiError(err or '安装离线看图的请求不对', 400)
        _res, resp = await self._ota_aux_call(payload, timeout=25.0)
        return resp

    async def post_study_local_uninstall(self, _request):
        if _ts_ota is None:
            raise ApiError('系统运维模块未安装', 500)
        res, resp = await self._ota_aux_call({'action': 'study-local-uninstall'}, timeout=35.0)
        if res.get('ok'):
            _STORAGE_CACHE['at'] = 0.0
            _STORAGE_CACHE['data'] = None
            memo_map = getattr(self, '_probe_etag_memo', None)
            if isinstance(memo_map, dict):
                memo_map.pop(STUDY_API + '/api/study', None)
        return resp

    async def get_clash_sub_status(self, _request):
        _res, resp = await self._ota_aux_call({'action': 'clash-sub-status'}, timeout=15.0)
        return resp

    async def post_clash_sub_import(self, request):
        if _ts_ota is None:
            raise ApiError('系统运维模块未安装', 500)
        data = await json_body(request, 3 * 1024 * 1024)
        mode = str(data.get('mode') or '').strip().lower()
        raw_req: dict[str, object] = {'action': 'clash-sub-import', 'mode': mode}
        if mode == 'url':
            if 'use_saved' in data:
                raw_req['use_saved'] = data.get('use_saved')
            if isinstance(data.get('url'), str) and data['url'].strip():
                raw_req['url'] = data['url'].strip()
            if isinstance(data.get('proxy_url'), str) and data['proxy_url'].strip():
                raw_req['proxy_url'] = data['proxy_url'].strip()
        elif mode == 'yaml':
            raw_req['yaml_text'] = data.get('yaml_text')
        payload, err = _ts_ota.validate_ota_payload(raw_req)
        if err or payload is None:
            raise ApiError(err or '无效 Clash 订阅导入请求', 400)
        res = await _ts_ota.call_ota_ctl_async(payload, timeout=80.0)
        err_s = str(res.get('error') or '')
        if res.get('ok'):
            status_code = 200
        elif err_s.startswith('OTA 更新控制响应超时'):
            status_code = 504
        elif err_s.startswith(('OTA 更新控制连接中断', '无法连接 OTA', 'OTA 控制 Socket', 'OTA 更新服务意外中断')):
            status_code = 502
        elif any(k in err_s for k in ('正在处理', '正在安装')):
            status_code = 409
        else:
            status_code = 400
        raw = _COMPACT_JSON_ENC(res).encode('utf-8')
        return web.Response(status=status_code, body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def post_clash_sub_rollback(self, _request):
        if _ts_ota is None:
            raise ApiError('系统运维模块未安装', 500)
        res = await _ts_ota.call_ota_ctl_async({'action': 'clash-sub-rollback'}, timeout=50.0)
        err_s = str(res.get('error') or '')
        if res.get('ok'):
            status_code = 200
        elif err_s.startswith('OTA 更新控制响应超时'):
            status_code = 504
        elif err_s.startswith(('OTA 更新控制连接中断', '无法连接 OTA', 'OTA 控制 Socket', 'OTA 更新服务意外中断')):
            status_code = 502
        elif any(k in err_s for k in ('正在处理', '正在安装')):
            status_code = 409
        else:
            status_code = 400
        raw = _COMPACT_JSON_ENC(res).encode('utf-8')
        return web.Response(status=status_code, body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)

    # ---------- 主题商店 ----------
    async def get_themes(self, _request):
        if _ts_themes is None:
            raise ApiError('主题商店模块未安装', 500)
        hcfg = read_json(HOME_STATE / 'config.json', {})
        pflags = _ts_plugins.effective_flags() if _ts_plugins is not None else {}
        res = _ts_themes.build_admin_themes_response(hcfg, pflags)
        raw = _COMPACT_JSON_ENC(res).encode('utf-8')
        return web.Response(status=200, body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def post_themes(self, request):
        if _ts_themes is None:
            raise ApiError('主题商店模块未安装', 500)
        patch = await json_body(request, 16384)
        cfg_path = HOME_STATE / 'config.json'
        def _save_theme():
            with state_file_lock(cfg_path):
                hcfg = read_json(cfg_path, {})
                updated, err, msg = _ts_themes.apply_theme_update(hcfg, patch)
                if err or updated is None:
                    return None, err or '主题设置无效', ''
                write_private_json(cfg_path, updated)
                return updated, None, msg
        loop = asyncio.get_running_loop()
        updated, err, msg = await loop.run_in_executor(None, _save_theme)
        if err or updated is None:
            raise ApiError(err or '主题设置无效', 400)
        pflags = _ts_plugins.effective_flags() if _ts_plugins is not None else {}
        res = _ts_themes.build_admin_themes_response(updated, pflags)
        res['message'] = msg
        raw = _COMPACT_JSON_ENC(res).encode('utf-8')
        return web.Response(status=200, body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)

    # ---------- 电子相框 ----------
    async def _fetch_client_screensaver(self) -> dict:
        try:
            async with self.sess.get(
                f'{CLIENT_API}/api/screensaver',
                headers={'Host': '127.0.0.1:8090'},
                timeout=aiohttp.ClientTimeout(total=2.5),
            ) as r:
                if r.status == 200:
                    d = await r.json()
                    sv = d.get('screensaver') if isinstance(d, dict) else None
                    if isinstance(sv, dict):
                        sv_out = dict(sv)
                        eff_st = d.get('effective_style')
                        if isinstance(eff_st, str) and eff_st.strip():
                            sv_out['style'] = eff_st.strip()
                        return sv_out
        except Exception:
            pass
        cc = read_json(CLIENT_CFG, {})
        sv_cfg = cc.get('screensaver') if isinstance(cc, dict) else None
        if isinstance(sv_cfg, dict):
            style = str(sv_cfg.get('style') or 'flip')
            if style == 'photo' and not _photos_plugin_enabled():
                style = 'flip'
            elif style in ('market', 'muse') and _ts_plugins is not None:
                try:
                    if not _ts_plugins.is_plugin_enabled(style):
                        style = 'flip'
                except Exception:
                    pass
            return {**stored_rule(normalize_screensaver, sv_cfg), 'style': style}
        return {}

    async def get_photos(self, _request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        plg_on = _photos_plugin_enabled()
        loop = asyncio.get_running_loop()
        if plg_on and await loop.run_in_executor(None, lambda: _ts_photos.has_local_inbox_files(HOME_STATE)):
            _schedule_adm_inbox_bg()
        res = await loop.run_in_executor(None, lambda: _ts_photos.list_library(HOME_STATE, redact_nas=True))
        res['plugin_enabled'] = plg_on
        res['screensaver'] = await self._fetch_client_screensaver()
        raw = _COMPACT_JSON_ENC(res).encode('utf-8')
        return web.Response(status=200, body=raw, content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def upload_photo(self, request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        _require_photos_plugin()
        q = request.query
        hdr_name = request.headers.get('X-Photo-Name')
        raw_name = urllib.parse.unquote(hdr_name) if hdr_name else (q.get('name') or 'photo.jpg')
        album = (q.get('album') or 'default').strip().lower()[:32] or 'default'
        hdr_cap = request.headers.get('X-Photo-Caption')
        caption = (urllib.parse.unquote(hdr_cap) if hdr_cap else (q.get('caption') or '')).strip()[:80]
        max_b = _ts_photos.MAX_RAW_UPLOAD_BYTES
        cl = request.content_length
        if cl is not None and cl > max_b:
            raise ApiError(f'单张图片不能超过 {max_b // (1024 * 1024)} MB', 413)
        loop = asyncio.get_running_loop()
        sem = getattr(self, '_photo_upload_sem', None)
        if sem is None or getattr(self, '_photo_upload_sem_loop', None) is not loop:
            sem = asyncio.Semaphore(1)
            self._photo_upload_sem = sem
            self._photo_upload_sem_loop = loop
        # Cancellation of a request cannot stop Pillow once a worker has started.
        # Hold this slot until the worker really stops, without delaying cancellation.
        job = None
        buf = io.BytesIO()
        await sem.acquire()
        try:
            # Hand immutable bytes to Pillow so its BytesIO reader shares the upload on CPython.
            try:
                async for chunk in request.content.iter_chunked(256 * 1024):
                    if not chunk:
                        continue
                    if buf.tell() + len(chunk) > max_b:
                        raise ApiError(f'单张图片不能超过 {max_b // (1024 * 1024)} MB', 413)
                    buf.write(chunk)
            except (aiohttp.ClientPayloadError, ConnectionError):
                raise ApiError('图片没有上传完，请重试', 400)

            def _ingest_and_clear():
                # A running worker owns the stream, even if the request is cancelled.
                with buf:
                    return _ts_photos.ingest_photo_bytes(
                        buf.getvalue(),
                        filename=raw_name,
                        album=album,
                        caption=caption,
                        source='upload',
                        home_state=HOME_STATE,
                    )

            try:
                job = _ADM_PHOTO_POOL.submit(_ingest_and_clear)
                entry = await asyncio.wrap_future(job)
            except _ts_photos.PhotoError as e:
                raise ApiError(e.message, 400 if e.status == 401 else e.status)
            summary_fn = getattr(_ts_photos, 'get_library_summary', None)
            if callable(summary_fn):
                lib = await loop.run_in_executor(None, lambda: summary_fn(HOME_STATE))
            else:
                lib = await loop.run_in_executor(None, lambda: _ts_photos.list_library(HOME_STATE, redact_nas=True))
        finally:
            if job is None or job.done() or job.cancel():
                # A cancelled job can still be in the executor queue, referencing this buffer.
                buf.close()
                sem.release()
            else:
                def release_when_done(_):
                    with contextlib.suppress(RuntimeError):  # event loop already closed on shutdown
                        loop.call_soon_threadsafe(sem.release)
                job.add_done_callback(release_when_done)
        pub_entry = _ts_photos._public_photo_dict(entry) if hasattr(_ts_photos, '_public_photo_dict') else entry
        return jok(photo=pub_entry, storage=lib['storage'], albums=lib['albums'], rev=lib['rev'])

    async def get_photo_file(self, request):
        if _ts_photos is None or not _photos_plugin_enabled():
            raise web.HTTPNotFound()
        pid = request.match_info.get('id', '')
        thumb = request.query.get('thumb') == '1' or request.query.get('size') == 'thumb'
        local_fp = _ts_photos.resolve_photo_file(pid, thumb=thumb, home_state=HOME_STATE)
        inm = request.headers.get('If-None-Match')
        if local_fp is not None and inm:
            try:
                st = local_fp.stat()
                loc_etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
                if etag_matches(inm, loc_etag):
                    return web.Response(status=304, headers={'ETag': loc_etag, 'Cache-Control': 'private, max-age=86400, immutable'})
            except OSError:
                pass
        loop = asyncio.get_running_loop()
        pool = None if local_fp is not None else _ADM_PHOTO_POOL
        try:
            loaded = await loop.run_in_executor(pool, lambda: _ts_photos.load_photo_media(pid, thumb=thumb, home_state=HOME_STATE))
        except _ts_photos.PhotoError as e:
            # Never emit HTTP 401 for upstream NAS auth errors — Admin frontend treats 401 as session expiry
            return web.Response(status=502 if e.status == 401 else e.status, text=e.message)
        except Exception:
            return web.Response(status=502, text='NAS 照片暂时无法读取')
        if loaded is None:
            raise web.HTTPNotFound()
        raw, etag, _meta, is_remote = loaded
        cc = 'private, max-age=600' if is_remote else 'private, max-age=86400, immutable'
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers={'ETag': etag, 'Cache-Control': cc})
        return web.Response(
            body=raw,
            content_type='image/webp',
            headers={'ETag': etag, 'Cache-Control': cc, 'X-Content-Type-Options': 'nosniff'},
        )

    async def update_photos_ep(self, request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        _require_photos_plugin()
        body = await json_body(request, 32768)
        ids = body.get('ids') if isinstance(body.get('ids'), list) else ([body.get('id')] if body.get('id') else [])
        patch = {k: body[k] for k in ('caption', 'album', 'favorite', 'hidden', 'taken_at', 'clear_taken_at') if k in body}
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(None, lambda: _ts_photos.update_photos(ids, patch, home_state=HOME_STATE))
        except _ts_photos.PhotoError as e:
            raise ApiError(e.message, e.status)
        res['screensaver'] = await self._fetch_client_screensaver()
        return web.Response(status=200, body=_COMPACT_JSON_ENC(res).encode('utf-8'), content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def delete_photos_ep(self, request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        _require_photos_plugin()
        body = await json_body(request, 32768)
        ids = body.get('ids') if isinstance(body.get('ids'), list) else ([body.get('id')] if body.get('id') else [])
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(None, lambda: _ts_photos.delete_photos(ids, home_state=HOME_STATE))
        except _ts_photos.PhotoError as e:
            raise ApiError(e.message, e.status)
        res['screensaver'] = await self._fetch_client_screensaver()
        return web.Response(status=200, body=_COMPACT_JSON_ENC(res).encode('utf-8'), content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def localize_photos_ep(self, request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        _require_photos_plugin()
        body = await json_body(request, 32768)
        ids = body.get('ids') if isinstance(body.get('ids'), list) else ([body.get('id')] if body.get('id') else [])
        loop = asyncio.get_running_loop()

        def _do_localize():
            global _ADM_LOCALIZE_ACTIVE
            with _ADM_INBOX_BG_LOCK:
                _ADM_LOCALIZE_ACTIVE += 1
            try:
                return _ts_photos.localize_photos(ids, home_state=HOME_STATE)
            finally:
                with _ADM_INBOX_BG_LOCK:
                    _ADM_LOCALIZE_ACTIVE = max(0, _ADM_LOCALIZE_ACTIVE - 1)

        try:
            res = await loop.run_in_executor(_ADM_PHOTO_BG_POOL, _do_localize)
        except _ts_photos.PhotoError as e:
            raise ApiError(e.message, 502 if e.status == 401 else e.status)
        res['screensaver'] = await self._fetch_client_screensaver()
        return web.Response(status=200, body=_COMPACT_JSON_ENC(res).encode('utf-8'), content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def albums_photos_ep(self, request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        _require_photos_plugin()
        body = await json_body(request, 8192)
        act = str(body.get('action') or '').strip().lower()
        aid = str(body.get('album_id') or body.get('id') or '').strip()
        name = str(body.get('name') or '').strip()
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(None, lambda: _ts_photos.mutate_album(act, album_id=aid, name=name, home_state=HOME_STATE))
        except _ts_photos.PhotoError as e:
            raise ApiError(e.message, e.status)
        res['screensaver'] = await self._fetch_client_screensaver()
        return web.Response(status=200, body=_COMPACT_JSON_ENC(res).encode('utf-8'), content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def settings_photos_ep(self, request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        _require_photos_plugin()
        body = await json_body(request, 8192)
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(None, lambda: _ts_photos.update_settings(body, home_state=HOME_STATE))
        except _ts_photos.PhotoError as e:
            raise ApiError(e.message, e.status)
        res['screensaver'] = await self._fetch_client_screensaver()
        return web.Response(status=200, body=_COMPACT_JSON_ENC(res).encode('utf-8'), content_type='application/json', charset='utf-8', headers=NO_STORE)

    async def control_photos_ep(self, request):
        body = await json_body(request, 4096)
        act = str(body.get('action') or '').strip().lower()
        if act == 'set_screensaver':
            style = str(body.get('style') or 'photo').strip().lower()
            if style not in ('classic', 'flip', 'photo', 'black'):
                raise ApiError('屏保样式无效', 400)
            if style == 'photo':
                _require_photos_plugin()
            payload = {'style': style, **{k: body[k] for k in ('enabled', 'minutes') if k in body}}
            try:
                normalize_screensaver(None, payload)
            except ValueError as exc:
                raise ApiError(str(exc), 400) from exc
            try:
                async with self.sess.post(
                    f'{CLIENT_API}/api/screensaver',
                    json=payload,
                    headers={'Host': '127.0.0.1:8090'},
                    timeout=aiohttp.ClientTimeout(total=5.0),
                ) as r:
                    data = await r.json()
                    if r.status != 200 or data.get('ok') is False:
                        raise ApiError(str(data.get('error') or '设置屏保失败'), r.status if r.status >= 400 else 502)
                    return jok(screensaver=data.get('screensaver') or {}, message='屏保换成电子相框了' if style == 'photo' else '屏保换好了')
            except ApiError:
                raise
            except Exception as exc:
                raise ApiError(f'无法连接设备客户端：{exc}', 502)
        if act == 'preview_screensaver':
            style = str(body.get('style') or 'photo').strip().lower()
            if style not in SCREENSAVER_STYLES:
                raise ApiError('屏保样式无效', 400)
            if style == 'photo':
                _require_photos_plugin()
            try:
                # Preview can light the panel directly at the saver level.
                # A separate wake would flash the home screen before validation.
                async with self.sess.post(
                    f'{CLIENT_API}/api/screensaver/preview',
                    json={'style': style},
                    headers={'Host': '127.0.0.1:8090'},
                    timeout=aiohttp.ClientTimeout(total=5.0),
                ) as r:
                    data = await r.json()
                    if r.status != 200 or data.get('ok') is False:
                        raise ApiError(str(data.get('error') or '预览屏保失败'), r.status if r.status >= 400 else 502)
                    return jok(message='大屏上已经放出来了，碰一下屏幕就退出')
            except ApiError:
                raise
            except Exception as exc:
                raise ApiError(f'无法连接设备客户端：{exc}', 502)
        _require_photos_plugin()
        if act not in ('open', 'close', 'next', 'prev', 'pause', 'resume', 'album'):
            raise ApiError('不支持的相框控制动作', 400)
        if act in ('open', 'album', 'next', 'prev'):
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    f'{CLIENT_API}/api/screensaver/wake',
                    headers={'Host': '127.0.0.1:8090'},
                    timeout=aiohttp.ClientTimeout(total=2.0),
                ):
                    pass
        tool_body = {'action': act}
        if isinstance(body.get('album'), str) and body['album'].strip():
            tool_body['album'] = body['album'].strip()[:32]
        try:
            async with self.sess.post(
                f'{HOME_API}/api/home/photos/tool',
                json=tool_body,
                headers={'Host': '127.0.0.1:8095', 'X-TS-Internal': '1'},
                timeout=aiohttp.ClientTimeout(total=5.0),
            ) as r:
                data = await r.json()
                if r.status != 200 or data.get('ok') is False:
                    err_st = r.status if 400 <= r.status < 500 else (400 if r.status == 200 else 502)
                    raise ApiError(str(data.get('text') or data.get('error') or '大屏未响应'), err_st)
                return jok(message=str(data.get('text') or '已发送指令到大屏'))
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError(f'无法连接主页服务：{exc}', 502)

    async def nas_photos_ep(self, request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        _require_photos_plugin()
        body = await json_body(request, 16384)
        act = str(body.get('action') or 'save').strip().lower()
        if act not in ('test', 'save'):
            raise ApiError('不支持的 NAS 操作', 400)
        loop = asyncio.get_running_loop()
        try:
            if act == 'test':
                res = await loop.run_in_executor(None, lambda: _ts_photos.test_nas_connection(body, home_state=HOME_STATE))
                return web.Response(status=200, body=_COMPACT_JSON_ENC(res).encode('utf-8'), content_type='application/json', charset='utf-8', headers=NO_STORE)
            res = await loop.run_in_executor(None, lambda: _ts_photos.save_nas_config(body, home_state=HOME_STATE))
            return web.Response(status=200, body=_COMPACT_JSON_ENC(res).encode('utf-8'), content_type='application/json', charset='utf-8', headers=NO_STORE)
        except _ts_photos.PhotoError as e:
            # Never emit HTTP 401 for upstream NAS auth failure — Admin api() logs out on 401
            raise ApiError(e.message, 400 if e.status == 401 else e.status)

    async def nas_sync_photos_ep(self, _request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        _require_photos_plugin()
        loop = asyncio.get_running_loop()
        if hasattr(_ts_photos, 'get_nas_poll_state'):
            lib_chk = await loop.run_in_executor(None, lambda: _ts_photos.get_nas_poll_state(HOME_STATE))
        else:
            lib_chk = await loop.run_in_executor(None, lambda: _ts_photos.list_library(HOME_STATE, redact_nas=True))
        if not str((lib_chk.get('nas') or {}).get('host') or '').strip():
            raise ApiError('请先配置 NAS 地址再同步', 400)
        st = lib_chk.get('sync_status') or _ts_photos.get_sync_status(HOME_STATE)
        if st.get('running'):
            return jok(sync_status=st, message='NAS 正在同步中')
        started_ev = threading.Event()
        early_err: list[tuple[str, int]] = []

        def _run():
            try:
                res = _ts_photos.sync_nas_blocking(HOME_STATE, prefetch_after=False, started_event=started_ev)
                if res.get('ok'):
                    max_probe = getattr(_ts_photos, 'META_PROBE_MAX_BATCH', 60)
                    pb = _ts_photos.list_playback(HOME_STATE)
                    rem_ids = [p['id'] for p in (pb.get('photos') or []) if p.get('remote')][:max_probe]
                    if len(rem_ids) < max_probe:
                        lib_all = _ts_photos.list_library(HOME_STATE, redact_nas=True)
                        seen_r = set(rem_ids)
                        for p in (lib_all.get('photos') or []):
                            if p.get('remote') and not p.get('hidden') and p['id'] not in seen_r:
                                seen_r.add(p['id'])
                                rem_ids.append(p['id'])
                                if len(rem_ids) >= max_probe:
                                    break
                    if rem_ids:
                        req = urllib.request.Request(
                            f'{HOME_API}/api/home/photos/prefetch',
                            data=json.dumps({'ids': rem_ids, 'wait_first': False}).encode('utf-8'),
                            headers={'Content-Type': 'application/json', 'Host': '127.0.0.1:8095'},
                            method='POST',
                        )
                        with contextlib.suppress(Exception):
                            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=3.0).close()
            except _ts_photos.PhotoError as pe:
                early_err.append((pe.message, pe.status))
            except Exception as exc:
                early_err.append((str(exc) or 'NAS 同步启动失败', 502))
            finally:
                started_ev.set()

        threading.Thread(target=_run, name='adm-nas-photo-sync', daemon=True).start()
        await loop.run_in_executor(None, lambda: started_ev.wait(2.0))
        st_now = _ts_photos.get_sync_status(HOME_STATE)
        if early_err and not st_now.get('running'):
            msg_e, code_e = early_err[0]
            if code_e == 409:
                return jok(sync_status=st_now, message='NAS 正在同步中')
            if code_e == 401:
                code_e = 400
            raise ApiError(msg_e, code_e if 400 <= code_e < 600 else 400)
        if st_now.get('ok') is False and not st_now.get('running'):
            raise ApiError(str(st_now.get('message') or 'NAS 同步启动失败'), 400)
        return jok(sync_status=st_now, message='已开始同步 NAS 照片')

    async def nas_status_photos_ep(self, _request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        loop = asyncio.get_running_loop()
        if hasattr(_ts_photos, 'get_nas_poll_state'):
            snap = await loop.run_in_executor(None, lambda: _ts_photos.get_nas_poll_state(HOME_STATE))
        else:
            snap = await loop.run_in_executor(None, lambda: _ts_photos.list_library(HOME_STATE, redact_nas=True))
        return jok(plugin_enabled=_photos_plugin_enabled(), sync_status=snap['sync_status'], nas=snap['nas'], storage=snap['storage'], rev=snap['rev'])

    async def immich_photos_ep(self, request):
        if _ts_photos is None:
            raise ApiError('电子相框模块未安装', 500)
        try:
            if request.method == 'GET':
                return jok(
                    plugin_enabled=_photos_plugin_enabled(),
                    immich=await asyncio.to_thread(_ts_photos.immich_status, HOME_STATE),
                )
            _require_photos_plugin()
            body = await json_body(request, 4096)
            action = body.get('action')
            if action == 'albums':
                albums = await asyncio.to_thread(_ts_photos.list_immich_albums, body, HOME_STATE)
                return jok(albums=albums)
            if action == 'save':
                saved = await asyncio.to_thread(_ts_photos.save_immich_config, body, HOME_STATE)
                return jok(immich=saved)
            if action == 'remove':
                return jok(immich=await asyncio.to_thread(_ts_photos.remove_immich, HOME_STATE))
            if action in ('sync', 'restore'):
                if action == 'restore':
                    await asyncio.to_thread(_ts_photos.restore_immich_removed, HOME_STATE)
                status = await asyncio.to_thread(_ts_photos.immich_status, HOME_STATE)
                if not status['album_id'] or not status['has_key']:
                    raise ApiError('请先保存要跟随的 Immich 相册', 400)
                started_ev = threading.Event()

                def sync():
                    # A sync for the previous settings needs a moment to notice the change and let go of the lock, and the
                    # photos put back are not on its list: so this one always runs, after the other.
                    # Signal once sync_immich has entered and raised _IMMICH_ACTIVE so Admin's immediate GET sees running=True.
                    with contextlib.suppress(_ts_photos.PhotoError):
                        started_ev.set()
                        _ts_photos.sync_immich(HOME_STATE, wait=30.0, keep_going=_photos_plugin_enabled)

                threading.Thread(target=sync, name='adm-immich-sync', daemon=True).start()
                await asyncio.to_thread(started_ev.wait, 1.0)
                await asyncio.sleep(0.05)
                st_now = await asyncio.to_thread(_ts_photos.immich_status, HOME_STATE)
                return jok(immich=st_now, message='正在同步 Immich 相册')
            raise ApiError('不支持的 Immich 操作', 400)
        except _ts_photos.PhotoError as exc:
            raise ApiError(exc.message, exc.status)

    async def post_components_check(self, request):
        if _ts_ota is None:
            raise ApiError('系统运维模块未安装', 500)
        data = await json_body(request, 4096)
        raw_req: dict[str, object] = {'action': 'components-check'}
        if isinstance(data.get('proxy_url'), str) and data['proxy_url'].strip():
            raw_req['proxy_url'] = data['proxy_url'].strip()
        payload, err = _ts_ota.validate_ota_payload(raw_req)
        if err or payload is None:
            raise ApiError(err or '无效组件更新检查请求', 400)
        _res, resp = await self._ota_aux_call(payload, timeout=35.0)
        return resp

    # ---------- 歌曲 ----------
    def _invalidate_songs_cache(self):
        self._songs_scan_cache = None
        self._songs_http_memo = None

    async def songs(self, request):
        def _dir_sig(cached_folders=None):
            sigs = []
            for key in ('local', 'hub', 'usb'):
                base = root_base(key)
                if base is None:
                    sigs.append((key, None))
                    continue
                try:
                    st_b = os.stat(base)
                    sigs.append((key, st_b.st_ino, st_b.st_mtime_ns))
                except OSError:
                    sigs.append((key, None))
                if isinstance(cached_folders, dict):
                    sub_cnt = 0
                    for rel_dir in (cached_folders.get(key) or ()):
                        if not rel_dir or sub_cnt >= 32:
                            continue
                        sub_cnt += 1
                        try:
                            st_s = os.stat(base / rel_dir)
                            sigs.append((key, rel_dir, st_s.st_ino, st_s.st_mtime_ns))
                        except OSError:
                            sigs.append((key, rel_dir, None))
            t_path = getattr(self.trash, 'path', None)
            if t_path is not None:
                try:
                    st_t = os.stat(t_path)
                    sigs.append(('trash', st_t.st_ino, st_t.st_mtime_ns, st_t.st_size))
                except OSError:
                    sigs.append(('trash', None))
            return tuple(sigs)

        def _collect_songs():
            now_m = time.monotonic()
            job_running = bool(self.job and (getattr(self.job, 'state', '') == 'running' or getattr(self.job, 'running', False)))
            job_sig = (getattr(self.job, 'id', ''), getattr(self.job, 'done', 0), getattr(self.job, 'state', '')) if self.job else None
            sc = getattr(self, '_songs_scan_cache', None)
            if (
                not job_running
                and sc is not None
                and getattr(self, '_songs_scan_job_sig', 'unset') == job_sig
                and (now_m - sc[0]) < 3.0
                and _dir_sig(sc[3]) == sc[1]
            ):
                return sc[2], sc[3], sc[4], sc[5]
            sig_now = _dir_sig()
            roots = {}
            files, folders = [], {}
            for key in ('local', 'hub', 'usb'):
                base = root_base(key)
                if base is None:
                    continue
                fs, fd = scan_root(key, base)
                files.extend(fs)
                folders[key] = fd
            sig_now = _dir_sig(folders)
            local_base = root_base('local') or root_base('hub')
            sys_space = root_space('local', local_base) if local_base else None
            roots['local'] = {'ok': local_base is not None, 'writable': root_writable(root_base('local')),
                              'space': sys_space, 'reserve': RESERVE_SYSTEM}
            roots['hub'] = {'ok': root_base('hub') is not None, 'writable': root_writable(root_base('hub'))}
            ub = root_base('usb')
            roots['usb'] = {'ok': ub is not None, 'writable': root_writable(ub),
                            'space': root_space('usb', ub) if ub else None}
            trash = self.trash.listing()
            self._songs_scan_cache = (time.monotonic(), sig_now, files, folders, roots, trash)
            self._songs_scan_job_sig = job_sig
            return files, folders, roots, trash

        files, folders, roots, trash = await asyncio.get_running_loop().run_in_executor(None, _collect_songs)
        payload = dict(ok=True, files=files, folders=folders, roots=roots, trash=trash, max_upload=MAX_UPLOAD,
                       exts=[e[1:] for e in AUDIO_EXTS], local_dir=str(MUSIC_LOCAL),
                       job=self.job.public() if self.job else None)
        memo = getattr(self, '_songs_http_memo', None)
        if memo is not None and memo[0] == payload:
            raw_b, etag = memo[1], memo[2]
        else:
            raw_b = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            etag = f'"sg-{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
            self._songs_http_memo = (payload, raw_b, etag)
        hdrs = {'Cache-Control': 'no-store', 'ETag': etag}
        if request is not None and hasattr(request, 'headers') and etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw_b, content_type='application/json', charset='utf-8', headers=hdrs)

    async def upload(self, request):
        q = request.query
        key = q.get('root', 'local')
        if key not in ('local', 'usb'):
            raise ApiError('只能传到本机或 U 盘')
        base = need_base(key)
        if not root_writable(base):
            raise ApiError('U 盘是只读的，传不进去' if key == 'usb' else '本机音乐文件夹不能写入', 409)
        tdir = resolve_dir(key, q.get('dir', ''))
        name = clean_song_name(q.get('name', ''))
        ext = os.path.splitext(name)[1].lower()
        try:
            size = int(q.get('size') or request.content_length or 0)
        except ValueError:
            size = 0
        if size <= 0:
            raise ApiError('文件是空的')
        if size > MAX_UPLOAD:
            raise ApiError('单个文件最大 1 GB', 413)
        where = 'U 盘' if key == 'usb' else '本机'
        job_inf = lambda: (self.job.inflight_remaining if (key == 'local' and self.job and self.job.state == 'running') else 0)
        space = root_space(key, base)
        avail_pre = max(0, space['usable'] - self.inflight_bytes.get(key, 0) - job_inf())
        if size > avail_pre:
            raise ApiError(f'{where}空间不够：还能放 {fmt_size(avail_pre)}，这首 {fmt_size(size)}', 507)
        loop = asyncio.get_running_loop()
        async with self.upload_sem:
            def _reserve_upload_space():
                before = self.inflight_bytes.get(key, 0)
                sp = root_space(key, base)          # 不在锁里量：U 盘不答话时，别的上传和网页不跟着停
                with self.space_lock:
                    avail_now = max(0, sp['usable'] - max(before, self.inflight_bytes.get(key, 0)) - job_inf())
                    if size > avail_now:
                        raise ApiError(f'{where}空间不够：还能放 {fmt_size(avail_now)}，这首 {fmt_size(size)}', 507)
                    self.inflight_bytes[key] = self.inflight_bytes.get(key, 0) + size

            await loop.run_in_executor(None, _reserve_upload_space)
            reserved = size
            tmp = None
            fd_lock = threading.Lock()
            fd_box = [-1]
            aborted = [False]
            got, head, checked, done = 0, b'', False, False
            final = None
            sniff_need = min(size, 4096)

            def _open_part(tmp_path: Path) -> None:
                with fd_lock:
                    if aborted[0]:
                        raise OSError(errno.ECANCELED, 'upload cancelled')
                    fd_box[0] = os.open(
                        tmp_path,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0),
                        0o644,
                    )

            def _write_part(data: bytes) -> None:
                with fd_lock:
                    if aborted[0] or fd_box[0] < 0:
                        raise OSError(errno.ECANCELED, 'upload cancelled')
                    _write_all(fd_box[0], data)

            def _finish_part() -> None:
                with fd_lock:
                    if aborted[0] or fd_box[0] < 0:
                        raise OSError(errno.ECANCELED, 'upload cancelled')
                    _sync_and_drop_cache(fd_box[0])
                    os.close(fd_box[0])
                    fd_box[0] = -1

            def _cleanup_upload_part(unlink_tmp: bool, tmp_path: Path | None) -> None:
                with fd_lock:
                    aborted[0] = True
                    if fd_box[0] >= 0:
                        with contextlib.suppress(OSError):
                            os.close(fd_box[0])
                        fd_box[0] = -1
                    if unlink_tmp and tmp_path is not None:
                        with contextlib.suppress(OSError):
                            os.unlink(tmp_path)

            try:
                tmp = await loop.run_in_executor(None, _incoming, base, f'.upload-{secrets.token_hex(6)}.part')
                await loop.run_in_executor(None, _open_part, tmp)
                async for chunk in request.content.iter_chunked(256 * 1024):
                    if not chunk:
                        continue
                    got += len(chunk)
                    if got > size:
                        raise ApiError('文件比说好的大，已停止')
                    if not checked:
                        head += chunk[:sniff_need - len(head)]
                        if len(head) >= sniff_need:
                            checked = True
                            if not sniff_ok(ext, head):
                                raise ApiError('这不像音乐文件（内容和扩展名对不上）', 415)
                    await loop.run_in_executor(None, _write_part, chunk)
                    step = min(reserved, len(chunk))
                    if step:
                        reserved -= step
                        with self.space_lock:
                            self.inflight_bytes[key] = max(0, self.inflight_bytes.get(key, 0) - step)
                if got != size:
                    raise ApiError('没有传完，请重试')
                if not checked and not sniff_ok(ext, head):
                    raise ApiError('这不像音乐文件（内容和扩展名对不上）', 415)
                await loop.run_in_executor(None, _finish_part)
                final = await loop.run_in_executor(None, self._place, tmp, tdir, name)
                done = True
            except (aiohttp.ClientPayloadError, ConnectionError):
                raise ApiError('没有传完，请重试', 400)
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    raise ApiError(f'{where}空间不够了，已停止写入', 507)
                raise ApiError(f'{where}写入失败，请检查存储设备是否正常', 409)
            finally:
                if fd_box[0] >= 0 or not done:
                    await asyncio.shield(loop.run_in_executor(None, _cleanup_upload_part, not done, tmp))
                if reserved > 0:
                    with self.space_lock:
                        self.inflight_bytes[key] = max(0, self.inflight_bytes.get(key, 0) - reserved)
        _touch_local_sig(key, base)
        self._invalidate_songs_cache()
        log.info('upload ok: %s (%s, %s)', final.name, key, fmt_size(got))
        return jok(root=key, path=rel_of(key, final), name=final.name, renamed=final.name != name, size=got)

    async def song_file(self, request):
        q = request.query
        p = resolve_file(q.get('root', ''), q.get('path', ''))
        hdrs = {'Cache-Control': 'private, no-cache', 'X-Content-Type-Options': 'nosniff',
                'Content-Type': MIME.get(p.suffix.lower(), 'application/octet-stream')}
        if q.get('dl') == '1':
            hdrs['Content-Disposition'] = content_disposition(p.name)
        return _TrackedFileResponse(self, p, headers=hdrs)

    def _place(self, tmp: Path, tdir: Path, name: str) -> Path:
        with self.fs_lock:
            final = unique_path(tdir, name)
            os.rename(tmp, final)
        return final

    def _locked(self, fn, *args):
        with self.fs_lock:
            return fn(*args)

    def _need_writable(self, key):
        base = need_base(key)
        if not root_writable(base):
            raise ApiError('U 盘是只读的，改不了' if key == 'usb' else '这个文件夹不能写入', 409)
        return base

    async def delete(self, request):
        """删一首（root + path）或一批（items: [{root, path}]）：都挪进「最近删除」，7 天内能恢复。"""
        d = await json_body(request, 1024 * 1024)
        raw = d.get('items')
        if raw is None:
            raw = [{'root': d.get('root', ''), 'path': d.get('path')}]
        if not isinstance(raw, list) or not raw or len(raw) > 5000:
            raise ApiError('没有要删的歌')
        def _do_delete():
            entries, failed_v, seen_del = [], [], set()
            for it in raw:
                if not isinstance(it, dict):
                    continue
                key = it.get('root', '')
                try:
                    base = self._need_writable(key)
                    pf = resolve_file(key, it.get('path'))
                    dk = (key, str(pf))
                    if dk in seen_del:
                        continue
                    seen_del.add(dk)
                    entries.append((key, base, pf))
                except ApiError as e:
                    failed_v.append({'path': str(it.get('path', ''))[:200], 'error': e.msg})
            with self.fs_lock:
                done_v, more_v = self.trash.put_many(entries)
            return done_v, failed_v + more_v

        done, failed = await asyncio.get_running_loop().run_in_executor(None, _do_delete)
        if not done:
            raise ApiError(failed[0]['error'] if failed else '没有要删的歌', 409)
        self._invalidate_songs_cache()
        log.info('deleted to trash: %d song(s)%s', len(done), f', {len(failed)} failed' if failed else '')
        return jok(ids=[x['id'] for x in done], id=done[0]['id'], name=done[0]['name'], deleted=len(done), failed=failed)

    async def restore(self, request):
        d = await json_body(request, 512 * 1024)
        ids = d.get('ids')
        if ids is None:
            ids = [d.get('id')]
        if (not isinstance(ids, list) or not ids or len(ids) > 5000
                or not all(isinstance(x, str) and TRASH_RE.fullmatch(f'{x}.deleted') for x in ids)):
            raise ApiError('找不到这首歌')
        done, failed = await asyncio.get_running_loop().run_in_executor(None, self._locked, self.trash.restore_many, ids)
        if not done:
            raise ApiError(failed[0]['error'] if failed else '找不到这首歌', 404)
        self._invalidate_songs_cache()
        return jok(restored=len(done), failed=failed, items=done, **done[0])

    async def purge(self, request):
        d = await json_body(request)
        ids = d.get('ids')
        everything = d.get('all') is True
        if not everything:
            if not isinstance(ids, list) or not ids or not all(isinstance(x, str) and TRASH_RE.fullmatch(f'{x}.deleted') for x in ids):
                raise ApiError('没有要清掉的歌')
        n = await asyncio.get_running_loop().run_in_executor(None, lambda: self._locked(self.trash.purge, set(ids or []), everything))
        self._invalidate_songs_cache()
        return jok(removed=n)

    async def rename(self, request):
        d = await json_body(request)
        key = d.get('root', '')
        self._need_writable(key)
        p = resolve_file(key, d.get('path'))
        new = clean_song_name(d.get('name', ''), keep_ext=p.suffix)
        if new == p.name:
            return jok(path=rel_of(key, p), name=p.name)
        target = p.parent / new

        def _do():
            with self.fs_lock:
                if os.path.lexists(target):
                    same = False
                    with contextlib.suppress(OSError):
                        same = os.path.samefile(target, p)          # 只改大小写（U 盘不分大小写）
                    if not same:
                        raise ApiError('这个文件夹里已经有同名的歌了', 409)
                os.rename(p, target)
        try:
            await asyncio.get_running_loop().run_in_executor(None, _do)
        except OSError:
            raise ApiError('改名失败，请检查存储设备是否只读', 409)
        _touch_local_sig(key, root_base(key))
        self._invalidate_songs_cache()
        return jok(path=rel_of(key, target), name=target.name)

    async def move(self, request):
        d = await json_body(request)
        key = d.get('root', '')
        self._need_writable(key)
        p = resolve_file(key, d.get('path'))
        tdir = resolve_dir(key, d.get('dir', ''))
        if tdir == p.parent:
            return jok(path=rel_of(key, p), name=p.name)
        try:
            final = await asyncio.get_running_loop().run_in_executor(None, self._place, p, tdir, p.name)
        except OSError:
            raise ApiError('移动失败，请检查存储设备是否正常', 409)
        _touch_local_sig(key, root_base(key))
        self._invalidate_songs_cache()
        return jok(path=rel_of(key, final), name=final.name, renamed=final.name != p.name)

    async def mkdir(self, request):
        d = await json_body(request)
        key = d.get('root', '')
        if key not in ('local', 'usb'):
            raise ApiError('只能在本机或 U 盘里建文件夹')
        parent_arg = d.get('parent', '')
        name = clean_folder_name(d.get('name', ''))

        def _do_mkdir():
            self._need_writable(key)
            parent = resolve_dir(key, parent_arg)
            if len(parent.relative_to(need_base(key)).parts) >= 3:
                raise ApiError('文件夹层数太多了')
            p = parent / name
            with self.fs_lock:
                if os.path.lexists(p):
                    raise ApiError('已经有这个文件夹了', 409)
                try:
                    os.mkdir(p, 0o755)
                except OSError:
                    raise ApiError('新建文件夹失败，请检查存储空间或权限', 409)
            _touch_local_sig(key, root_base(key))
            return rel_of(key, p)

        rel_p = await asyncio.get_running_loop().run_in_executor(None, _do_mkdir)
        self._invalidate_songs_cache()
        return jok(dir=rel_p)

    async def rmdir(self, request):
        d = await json_body(request)
        key = d.get('root', '')
        dir_arg = d.get('dir', '')

        def _do_rmdir():
            self._need_writable(key)
            parts = _check_rel(dir_arg)
            p = _walk_no_links(need_base(key), parts)
            with self.fs_lock:
                if not p.is_dir():
                    raise ApiError('找不到这个文件夹', 404)
                try:
                    os.rmdir(p)
                except OSError:
                    raise ApiError('文件夹里还有东西，先把歌删掉或移走', 409)
            _touch_local_sig(key, root_base(key))

        await asyncio.get_running_loop().run_in_executor(None, _do_rmdir)
        self._invalidate_songs_cache()
        return jok()

    @staticmethod
    def _split_name(stem: str, key: str) -> tuple[str, str]:
        raw = str(stem or '').strip()
        parts = [pt.strip() for pt in re.split(r'\s+[-–—]\s+', raw) if pt.strip()]
        if len(parts) >= 2:
            artist = re.sub(r'^\d{1,3}[.\s、]+(?=\S)', '', parts[0]).strip() or parts[0]
            return ' - '.join(parts[1:]), artist
        return raw, ('U盘' if key == 'usb' else '本地音乐')

    @classmethod
    def _track(cls, key: str, p: Path, base: Path) -> dict:
        folder = p.parent
        title, artist = cls._split_name(p.stem, key)
        if folder == base:
            album = 'U盘' if key == 'usb' else '本地音乐'
        else:
            try:
                album = folder.relative_to(base).as_posix()
            except ValueError:
                album = folder.name
        return {'title': title, 'artist': artist,
                'album': album,
                'source': 'U盘无损/本地' if key == 'usb' else '本地音乐', 'quality': p.suffix[1:].upper(),
                'url': str(p), 'is_local': True, 'duration': 0, 'cover': ''}

    async def play(self, request):
        d = await json_body(request, 512 * 1024)
        items = d.get('items')
        if isinstance(items, list) and items:
            tracks = []
            for it in items[:200]:
                if isinstance(it, dict):
                    with contextlib.suppress(ApiError):
                        k = it.get('root', '')
                        tracks.append(self._track(k, resolve_file(k, it.get('path')), need_base(k)))
            if not tracks:
                raise ApiError('选中的歌都找不到了，请刷新', 404)
            res = await self.qq('POST', '/api/music/play_tracks', {'tracks': tracks, 'index': 0, 'open_ui': False})
            if not res.get('ok', True) and res.get('error'):
                raise ApiError(str(res.get('error'))[:80], 409)
            return jok(title=tracks[0]['title'], count=len(tracks))
        key = d.get('root', '')
        p = resolve_file(key, d.get('path'))
        base = need_base(key)
        folder = p.parent

        def _queue():
            names = []
            with os.scandir(folder) as it:
                for e in it:
                    if _skip_name(e.name) or e.is_symlink():
                        continue
                    if os.path.splitext(e.name)[1].lower() in AUDIO_EXTS and e.is_file(follow_symlinks=False):
                        names.append(e.name)
            return sorted(names, key=_natural_key)

        names = await asyncio.get_running_loop().run_in_executor(None, _queue)
        if p.name not in names:
            names.append(p.name)
        idx = names.index(p.name)
        tracks = [self._track(key, folder / n, base) for n in names]
        if len(tracks) > 200:
            start = max(0, min(idx - 100, len(tracks) - 200))
            tracks, idx = tracks[start:start + 200], idx - start
        res = await self.qq('POST', '/api/music/play_tracks', {'tracks': tracks, 'index': idx, 'open_ui': False})
        if not res.get('ok', True) and res.get('error'):
            raise ApiError(str(res.get('error'))[:80], 409)
        return jok(title=os.path.splitext(p.name)[0])

    async def qq(self, method, path, body=None):
        is_lite = (method == 'GET' and path == '/api/music/status?lite=1' and body is None)
        lite_memo = getattr(self, '_qq_lite_memo', None) if is_lite else None
        req_hdrs = {'If-None-Match': lite_memo[0]} if (lite_memo and lite_memo[0]) else None
        try:
            async with self.sess.request(method, QQ_API + path, json=body, headers=req_hdrs, timeout=aiohttp.ClientTimeout(total=12)) as r:
                if r.status == 304 and lite_memo is not None:
                    return dict(lite_memo[1])
                raw = await read_resp_bounded(r, 1024 * 1024)
                try:
                    j = json.loads(raw.decode('utf-8'))
                except (ValueError, UnicodeDecodeError):
                    j = {}
                if r.status >= 400:
                    raise ApiError((j.get('error') if isinstance(j, dict) else '') or '大屏音乐服务没有响应', 502)
                out = j if isinstance(j, dict) else {}
                if is_lite:
                    et = r.headers.get('ETag') if hasattr(r, 'headers') else None
                    if et:
                        self._qq_lite_memo = (et, dict(out))
                return out
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise ApiError('大屏音乐服务暂时连不上', 502)

    async def _qq_login_health(self):
        now_m = time.monotonic()
        cached = getattr(self, '_qq_lh_cache', None)
        if cached is not None and now_m - cached[0] < 60.0:
            return dict(cached[1]) if isinstance(cached[1], dict) else None
        if self.sess is None:
            return None
        val = None
        try:
            async with self.sess.get(QQ_API + '/api/music/login_health', timeout=aiohttp.ClientTimeout(total=3)) as r:
                if r.status == 200:
                    raw = await read_resp_bounded(r, 65536)
                    parsed = json.loads(raw.decode('utf-8'))
                    if isinstance(parsed, dict) and 'state' in parsed:
                        val = {k: parsed.get(k) for k in ('logged_in', 'state', 'deadline', 'deadline_text', 'days_left', 'probe')}
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, UnicodeDecodeError):
            return None
        self._qq_lh_cache = (now_m, dict(val) if isinstance(val, dict) else None)
        return val

    async def qq_subsonic(self, request):
        if request.method == 'GET':
            try:
                async with self.sess.get(
                    QQ_API + '/api/music/subsonic/config',
                    timeout=aiohttp.ClientTimeout(total=4, sock_connect=2),
                ) as r:
                    rj = json.loads((await read_resp_bounded(r, 32768)).decode('utf-8'))
                    if r.status != 200 or not rj.get('ok'):
                        raise ApiError(str(rj.get('error') or '读取私有曲库配置失败'), 502)
                    return web.json_response(rj, headers=NO_STORE)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '大屏音乐服务'), 502)
        d = await json_body(request, 8192)
        act = str(d.get('action') or 'save').strip().lower()
        if act not in ('save', 'test'):
            raise ApiError('不支持的操作类型', 400)
        payload = {k: v for k, v in d.items() if k != 'action'}
        endpoint = '/api/music/subsonic/test' if act == 'test' else '/api/music/subsonic/config'
        try:
            async with self.sess.post(
                QQ_API + endpoint,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=14, sock_connect=2),
            ) as r:
                rj = json.loads((await read_resp_bounded(r, 32768)).decode('utf-8'))
                if r.status >= 400 or not rj.get('ok'):
                    raise ApiError(str(rj.get('error') or '私有曲库操作失败'), 400 if 400 <= r.status < 500 else 502)
        except ApiError:
            raise
        except Exception as e:
            raise ApiError(fmt_net_err(e, '大屏音乐服务'), 502)
        if act == 'test':
            return web.json_response(rj, headers=NO_STORE)
        src_disp = str((rj.get('config') or rj.get('subsonic') or {}).get('name') or '私有曲库').strip()
        note = f'{src_disp}已保存'
        t_res = rj.get('test') if isinstance(rj.get('test'), dict) else None
        if t_res and not t_res.get('ok'):
            note = f"已保存，但没连上：{t_res.get('error') or '检查一下地址和密码'}"
        elif t_res and t_res.get('ok'):
            note = f"{src_disp}已保存，也连上了（{t_res.get('server_type') or 'OpenSubsonic'} {t_res.get('server_version') or ''}）".strip()
        return jok(
            note=note,
            source=rj.get('source'),
            config=rj.get('config'),
            subsonic=rj.get('subsonic'),
            nas_sources=rj.get('nas_sources'),
            test=t_res,
        )

    async def music_status(self, _request):
        j, lh = await asyncio.gather(
            self.qq('GET', '/api/music/status?lite=1'),
            self._qq_login_health(),
        )
        t = j.get('track') if isinstance(j.get('track'), dict) else {}
        amb = j.get('ambient') if isinstance(j.get('ambient'), dict) else {}
        amb_lbl = amb.get('name') or amb.get('primary_name') or amb.get('label') or ''
        if (not j.get('playing')) and amb_lbl:
            payload = dict(ok=True, playing=True, paused=False, title=amb_lbl,
                           artist='助眠声景', local=False, live=True,
                           elapsed=0, duration=0, volume=j.get('volume'))
        else:
            payload = dict(ok=True, playing=bool(j.get('playing')), paused=bool(j.get('paused')), title=t.get('title', ''),
                           artist=t.get('artist', ''), local=bool(t.get('file') or t.get('is_local')), live=bool(t.get('is_live')),
                           elapsed=j.get('elapsed') or 0, duration=j.get('duration') or 0, volume=j.get('volume'))
            if t.get('problem'):
                payload['problem'] = str(t['problem'])[:80]
        if isinstance(lh, dict):
            payload['login_health'] = lh
        if _request is None or not hasattr(_request, 'headers'):
            return jok(**{k: v for k, v in payload.items() if k != 'ok'})
        memo = getattr(self, '_ms_http_memo', None)
        if memo is not None and memo[0] == payload:
            raw_b, etag = memo[1], memo[2]
        else:
            raw_b = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            etag = f'"ms-{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
            self._ms_http_memo = (payload, raw_b, etag)
        hdrs = {'Cache-Control': 'no-store', 'ETag': etag}
        if etag_matches(_request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw_b, content_type='application/json', charset='utf-8', headers=hdrs)

    async def music_control(self, request):
        d = await json_body(request, 1024)
        action = d.get('action')
        if action not in ('pause', 'resume', 'next', 'prev', 'stop'):
            raise ApiError('不支持的操作')
        await self.qq('POST', '/api/music/control', {'action': action, 'source': 'admin'})
        return jok()

    # ---------- U 盘导入本机 ----------
    async def import_start(self, request):
        d = await json_body(request, 1024 * 1024)
        if self.job and self.job.state == 'running':
            raise ApiError('正在导入上一批，等它导完再来', 409)
        ubase = need_base('usb')
        if not root_writable(MUSIC_LOCAL):
            raise ApiError('本机音乐文件夹不能写入', 409)
        loop = asyncio.get_running_loop()
        if d.get('all') is True:
            files, _ = await loop.run_in_executor(None, scan_root, 'usb', ubase, 20000)
            rels = [f['path'] for f in files]
        else:
            rels = d.get('paths')
            if not isinstance(rels, list) or not rels or len(rels) > 20000:
                raise ApiError('没有要导入的歌')

        def _collect_and_check():
            items = []
            seen_need = set()
            reserved_keys = []
            need = 0
            for rel in rels:
                if not isinstance(rel, str):
                    continue
                with contextlib.suppress(ApiError, OSError):
                    p = resolve_file('usb', rel)
                    sz = p.stat().st_size
                    if sz <= 0:
                        continue
                    nm = clean_song_name(p.name)
                    items.append((p, nm, sz))
            items.sort(key=lambda x: _natural_key(str(x[0])))
            for _p, nm, sz in items:
                key = (nm.lower(), sz)
                if key not in seen_need and not _already_in_dir(MUSIC_LOCAL, nm, sz):
                    seen_need.add(key)
                    reserved_keys.append(key)
                    need += sz
            with self.space_lock:
                if self.job and self.job.state == 'running':
                    raise ApiError('正在导入上一批，等它导完再来', 409)
                usable = root_space('local', MUSIC_LOCAL)['usable']
                usable_eff = max(0, usable - self.inflight_bytes.get('local', 0))
                if not items:
                    raise ApiError('选中的歌在 U 盘上找不到了，请刷新', 404)
                if need > usable_eff:
                    raise ApiError(f'本机空间不够：还能放 {fmt_size(usable_eff)}，这些歌一共 {fmt_size(need)}，请少选一些', 507)
                job_v = ImportJob(items, self.fs_lock, self.inflight_bytes, need_bytes=need, reserved_keys=reserved_keys)
                self.job = job_v
            return job_v

        job = await loop.run_in_executor(None, _collect_and_check)
        self._invalidate_songs_cache()
        th = threading.Thread(target=job.run, name='usb-import', daemon=True)
        self.job_thread = th
        th.start()
        log.info('import started: %d song(s), %s', job.total, fmt_size(job.total_bytes))
        return jok(job=job.public())

    async def import_status(self, _request):
        return jok(job=self.job.public() if self.job else None)

    async def import_cancel(self, request):
        await json_body(request, 1024)
        if self.job and self.job.state == 'running':
            self.job.cancel = True
        return jok(job=self.job.public() if self.job else None)

    # ---------- Clash ----------
    def _auth_stream_alive(self, request) -> bool:
        if is_vpn_tunnel(request):
            return True
        wan = is_wan_request(request)
        if wan and not self.wan_enabled():
            return False
        if (wan or self.auth.record() is not None) and not self.auth.check(request.cookies.get(COOKIE)):
            return False
        return True

    def _clash_headers(self):
        return {'Authorization': f'Bearer {self.secret}'} if self.secret else {}

    async def clash(self, request):
        if request.headers.get('Upgrade', '').lower() == 'websocket':
            return await self.clash_ws(request)
        tail = clash_tail(request)
        method = request.method
        rx = CLASH_ALLOW.get(method)
        # 按原样（节点名保持百分号编码）对照白名单：名字里的 / 是 %2F，不会被当成路径分隔
        if rx is None or not rx.fullmatch(tail):
            raise ApiError('管理后台不允许这个操作', 403)
        body = b''
        if method in ('PUT', 'PATCH', 'POST', 'DELETE'):
            body = await read_limited(request, 65536)
            if not clash_body_ok(method, tail, body):
                raise ApiError('管理后台不允许改这一项', 403)
        hdrs = self._clash_headers()
        if body:
            hdrs['Content-Type'] = 'application/json'
        is_stream = tail in ('traffic', 'memory', 'logs')
        if is_stream:
            if self.ws_count >= 8:
                raise ApiError('连接太多了', 429)
            self.ws_count += 1
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=4, sock_read=None if is_stream else 40)
        try:
            r = await self.sess.request(method, clash_url(tail, request.query), data=body or None, headers=hdrs,
                                        timeout=timeout, allow_redirects=False)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            if is_stream:
                self.ws_count = max(0, self.ws_count - 1)
            raise ApiError('Clash 没有在运行', 502)
        except BaseException:
            if is_stream:
                self.ws_count = max(0, self.ws_count - 1)
            raise
        resp = None
        eof_ok = False
        watch_disc = None
        self.open_clash_reqs.add(r)
        try:
            if r.status == 401:
                self.secret = mihomo_secret()
                raise ApiError('Clash 的密钥对不上，请重启管理后台服务', 502)
            base_hdrs = {
                'Content-Type': r.headers.get('Content-Type', 'application/json'),
                'Cache-Control': 'no-store',
                'X-Content-Type-Options': 'nosniff',
            }
            if not is_stream:
                raw_c = await read_resp_bounded(r, 2 * 1024 * 1024)
                eof_ok = True
                return web.Response(status=r.status, body=raw_c, headers=base_hdrs)
            resp = web.StreamResponse(status=r.status, headers=base_hdrs)
            await resp.prepare(request)
            if is_stream:
                async def _watch_client_close():
                    last_auth_chk = time.monotonic()
                    while not r.closed:
                        await asyncio.sleep(4.0)
                        tr = request.transport
                        now_chk = time.monotonic()
                        revoked = False
                        if (now_chk - last_auth_chk) >= 8.0:
                            last_auth_chk = now_chk
                            revoked = not self._auth_stream_alive(request)
                        if tr is None or tr.is_closing() or revoked:
                            r.close()
                            break
                watch_disc = asyncio.create_task(_watch_client_close())
            async for chunk in r.content.iter_any():
                await asyncio.wait_for(resp.write(chunk), timeout=15.0)
            await asyncio.wait_for(resp.write_eof(), timeout=15.0)
            eof_ok = True
            return resp
        except (aiohttp.ClientError, ConnectionError, asyncio.TimeoutError):
            if resp is not None and resp.prepared:
                if request.transport is not None:
                    request.transport.close()
                return resp
            return web.Response(status=502)
        finally:
            if watch_disc is not None and not watch_disc.done():
                watch_disc.cancel()
                with contextlib.suppress(BaseException):
                    await watch_disc
            if is_stream:
                self.ws_count = max(0, self.ws_count - 1)
            self.open_clash_reqs.discard(r)
            if eof_ok:
                r.release()
            else:
                r.close()

    async def clash_ws(self, request):
        tail = clash_tail(request)
        if not CLASH_WS.fullmatch(tail):
            raise ApiError('不支持的请求', 404)
        if self.ws_count >= 8:
            raise ApiError('连接太多了', 429)
        self.ws_count += 1
        up = None
        try:
            try:
                up = await self.sess.ws_connect(clash_url(tail, request.query, ws=True), headers=self._clash_headers(),
                                                heartbeat=30, max_msg_size=4 * 1024 * 1024)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                raise ApiError('Clash 没有在运行', 502)
            ws = web.WebSocketResponse(heartbeat=30, max_msg_size=4 * 1024 * 1024)
            try:
                await ws.prepare(request)
            except (ConnectionError, OSError, RuntimeError):
                self.ws_count = max(0, self.ws_count - 1)
                if up is not None:
                    with contextlib.suppress(Exception):
                        await up.close()
                return ws
        except BaseException:
            self.ws_count = max(0, self.ws_count - 1)
            if up is not None:
                with contextlib.suppress(Exception):
                    await up.close()
            raise
        pair = (ws, up)
        self.open_ws.add(pair)
        async def _watch_ws_auth():
            with contextlib.suppress(asyncio.CancelledError):
                while not ws.closed and not up.closed:
                    await asyncio.sleep(8.0)
                    if not self._auth_stream_alive(request):
                        with contextlib.suppress(Exception):
                            await ws.close(code=4401, message=b'revoked')
                        with contextlib.suppress(Exception):
                            await up.close()
                        break
        auth_watch = asyncio.create_task(_watch_ws_auth())
        try:
            await bridge_ws(ws, up)
        finally:
            auth_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await auth_watch
            self.open_ws.discard(pair)
            self.ws_count -= 1
            with contextlib.suppress(Exception):
                await up.close()
            with contextlib.suppress(Exception):
                await ws.close()
        return ws

    async def clash_ui(self, request):
        rel = request.match_info.get('path', '')
        if rel in ('', 'index.html'):
            rel = 'index.html'
        if rel == 'config.js':
            js = ("(function(){\n"
                  "  var u = location.origin + location.pathname.replace(/\\/clash-ui(\\/.*)?$/, '/api/clash');\n"
                  "  var eid = 'local-mihomo';\n"
                  "  var LIGHT = 'cmyk', DARK = 'night';\n"
                  "  window.__METACUBEXD_CONFIG__ = { defaultBackendURL: u, githubToken: '' };\n"
                  "  window.metacubexd = Object.assign({}, window.metacubexd || {}, { endpoint: { url: u, secret: '' } });\n"
                  "  try {\n"
                  "    var raw = localStorage.getItem('endpointList');\n"
                  "    var hit = null;\n"
                  "    if (raw) {\n"
                  "      var lst = JSON.parse(raw);\n"
                  "      if (Array.isArray(lst)) hit = lst.find(function(x){ return x && x.url === u && !x.secret && x.id; }) || null;\n"
                  "    }\n"
                  "    if (!hit) {\n"
                  "      localStorage.removeItem('endpointList');\n"
                  "      localStorage.removeItem('selectedEndpoint');\n"
                  "      localStorage.setItem('endpointList', JSON.stringify([{ id: eid, url: u, secret: '', label: '联想 View' }]));\n"
                  "      localStorage.setItem('selectedEndpoint', eid);\n"
                  "    } else {\n"
                  "      localStorage.setItem('selectedEndpoint', String(hit.id));\n"
                  "    }\n"
                  "    if (localStorage.getItem('sidebarExpanded') === null) {\n"
                  "      localStorage.setItem('sidebarExpanded', 'true');\n"
                  "    }\n"
                  "    if (location.hash === '#/setup' || location.hash === '#/' || location.hash === '#') {\n"
                  "      var dp = (localStorage.getItem('defaultPage') || 'overview').replace(/^\\/+/, '') || 'overview';\n"
                  "      history.replaceState(null, '', location.pathname + location.search + '#/' + dp);\n"
                  "    }\n"
                  "  } catch (e) {}\n"
                  "  var darkMq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;\n"
                  "  function resolveTheme(pref) {\n"
                  "    var p = (pref === 'light' || pref === 'dark' || pref === 'auto') ? pref : '';\n"
                  "    if (!p) { try { p = localStorage.getItem('ts-theme') || ''; } catch (e) {} }\n"
                  "    var dark = (p === 'dark') || (p !== 'light' && !!(darkMq && darkMq.matches));\n"
                  "    return dark ? DARK : LIGHT;\n"
                  "  }\n"
                  "  function applyMetaTheme(pref, emit) {\n"
                  "    var next = resolveTheme(pref);\n"
                  "    try {\n"
                  "      var prev = localStorage.getItem('theme');\n"
                  "      var prevAuto = localStorage.getItem('autoSwitchTheme');\n"
                  "      localStorage.setItem('autoSwitchTheme', 'false');\n"
                  "      localStorage.setItem('favDayTheme', LIGHT);\n"
                  "      localStorage.setItem('favNightTheme', DARK);\n"
                  "      localStorage.setItem('theme', next);\n"
                  "      document.documentElement.setAttribute('data-theme', next);\n"
                  "      document.documentElement.style.colorScheme = (next === DARK ? 'dark' : 'light');\n"
                  "      if (emit && typeof StorageEvent === 'function') {\n"
                  "        if (prevAuto !== 'false') {\n"
                  "          window.dispatchEvent(new StorageEvent('storage', { key: 'autoSwitchTheme', oldValue: prevAuto, newValue: 'false', storageArea: localStorage }));\n"
                  "        }\n"
                  "        window.dispatchEvent(new StorageEvent('storage', { key: 'theme', oldValue: prev, newValue: next, storageArea: localStorage }));\n"
                  "      }\n"
                  "    } catch (e) {}\n"
                  "  }\n"
                  "  applyMetaTheme(null, false);\n"
                  "  window.tsSetTheme = function(pref) { applyMetaTheme(pref, true); };\n"
                  "  window.addEventListener('storage', function(ev) {\n"
                  "    if (ev && ev.key === 'ts-theme') applyMetaTheme(ev.newValue, true);\n"
                  "  });\n"
                  "  if (darkMq) {\n"
                  "    var onMq = function() {\n"
                  "      var p = '';\n"
                  "      try { p = localStorage.getItem('ts-theme') || ''; } catch (e) {}\n"
                  "      if (p !== 'light' && p !== 'dark') applyMetaTheme('auto', true);\n"
                  "    };\n"
                  "    if (darkMq.addEventListener) darkMq.addEventListener('change', onMq);\n"
                  "    else if (darkMq.addListener) darkMq.addListener(onMq);\n"
                  "  }\n"
                  "})();\n")
            return web.Response(text=js, content_type='application/javascript', headers=NO_STORE)
        if rel == 'sw.js' or rel.startswith('workbox-'):
            raise web.HTTPNotFound()            # 不装 service worker，免得缓存住旧页面
        parts = rel.split('/')
        if any(p in ('', '.', '..') for p in parts) or '\\' in rel or '\x00' in rel:
            raise web.HTTPNotFound()
        p = MIHOMO_UI.joinpath(*parts)
        try:
            rp = p.resolve()
            ui_root = getattr(self, '_mihomo_ui_root', None)
            if ui_root is None:
                ui_root = MIHOMO_UI.resolve()
                self._mihomo_ui_root = ui_root
            ok = rp.is_relative_to(ui_root) and rp.is_file()
        except OSError:
            ok = False
        if not ok:
            if '.' in parts[-1]:
                raise web.HTTPNotFound()
            rp = MIHOMO_UI / '200.html' if (MIHOMO_UI / '200.html').is_file() else MIHOMO_UI / 'index.html'
            if not rp.is_file():
                raise web.HTTPNotFound()
        hdrs = {'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'}
        if rp.suffix == '.html':
            hdrs.update({'Content-Security-Policy': CLASH_UI_CSP, 'Cache-Control': 'no-cache', 'X-Frame-Options': 'SAMEORIGIN'})
        elif '_nuxt' in rp.parts:
            hdrs['Cache-Control'] = 'private, max-age=604800, immutable'
        else:
            hdrs['Cache-Control'] = 'private, max-age=3600'
        sfx = rp.suffix.lower()
        ctype_map = {
            '.html': 'text/html',
            '.js': 'application/javascript',
            '.css': 'text/css',
            '.json': 'application/json',
            '.svg': 'image/svg+xml',
        }
        ctype = ctype_map.get(sfx)
        if ctype is not None:
            cache = getattr(self, '_clash_ui_cache', None)
            if cache is None:
                cache = {}
                self._clash_ui_cache = cache
            now_m = time.monotonic()
            cached = cache.get(rp)
            if cached is not None and (now_m - cached[1]) < 2.0:
                _, _, raw_b, gz_b, etag, gz_etag = cached
            else:
                try:
                    st = rp.lstat()
                    if not stat.S_ISREG(st.st_mode) or st.st_size > 1048576:
                        cached = None
                        raise OSError()
                    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
                    if cached is not None and cached[0] == sig:
                        _, _, raw_b, gz_b, etag, gz_etag = cached
                        cache[rp] = (sig, now_m, raw_b, gz_b, etag, gz_etag)
                    else:
                        raw_b = rp.read_bytes()
                        etag = f'"{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
                        comp = gzip.compress(raw_b, compresslevel=6, mtime=0) if len(raw_b) >= 512 else None
                        gz_b = comp if (comp is not None and len(comp) < len(raw_b)) else None
                        gz_etag = f'"{etag[1:-1]}-gz"' if gz_b is not None else etag
                        if len(cache) >= 64 and rp not in cache:
                            cache.pop(next(iter(cache)), None)
                        cache[rp] = (sig, now_m, raw_b, gz_b, etag, gz_etag)
                except OSError:
                    return web.FileResponse(rp, headers=hdrs)
            want_gz = gz_b is not None and accepts_gzip(request.headers.get('Accept-Encoding'))
            out_etag = gz_etag if want_gz else etag
            hdrs['ETag'] = out_etag
            if gz_b is not None:
                hdrs['Vary'] = 'Accept-Encoding'
            inm = request.headers.get('If-None-Match')
            if etag_matches(inm, out_etag):
                return web.Response(status=304, headers=hdrs)
            charset = 'utf-8' if ctype != 'image/svg+xml' else None
            if want_gz:
                hdrs['Content-Encoding'] = 'gzip'
                return web.Response(body=gz_b, content_type=ctype, charset=charset, headers=hdrs)
            return web.Response(body=raw_b, content_type=ctype, charset=charset, headers=hdrs)
        return web.FileResponse(rp, headers=hdrs)

    # ---------- 接口与模型（统一配置中心） ----------
    def _hub_reload_url(self, merged: dict) -> str:
        if HUB_API != 'http://127.0.0.1:16688':
            return f'{HUB_API}/kiosk/internal/reload'
        hp = (merged.get('server') or {}).get('http_port') or 16688
        try:
            hp_i = int(hp)
        except (TypeError, ValueError):
            hp_i = 16688
        return f'http://127.0.0.1:{hp_i}/kiosk/internal/reload'

    @staticmethod
    def _screen_model_choice(lm_map: dict, dev_id: str, default: str) -> str:
        """大屏上自己选的、现在还算数的模型（条目名），没有就是空。

        [r141] 记录里带着当时的默认模型：默认后来换过的不算数，跟小智服务端的 llm_router.choice_in 同一条规则。
        不知道大屏的编号时，看最近用过的那一台。"""
        ok = {k: v for k, v in lm_map.items()
              if isinstance(v, dict) and v.get('model') and v.get('default') in (None, '', default)}
        rec = ok.get(dev_id)
        if rec is None and not dev_id and ok:
            rec = max(ok.values(), key=lambda r: float(r.get('last_active') or 0))
        return str((rec or {}).get('model') or '').strip()

    async def _notify_hub_reload(self, sections: list[str], reset_device_llm: bool = False) -> str:
        merged, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)
        url = self._hub_reload_url(merged)
        try:
            async with self.sess.post(
                url,
                json={'sections': sections, 'reset_device_llm': reset_device_llm},
                headers={'X-TS-Internal-Reload': '1'},
                timeout=aiohttp.ClientTimeout(total=12, sock_connect=2),
                allow_redirects=False,
            ) as r:
                raw = await read_resp_bounded(r, 65536)
                j = json.loads(raw.decode('utf-8')) if raw else {}
                if r.status == 200 and isinstance(j, dict) and j.get('ok'):
                    res = j.get('results') or {}
                    failed = [f"{k}: {v.get('error')}" for k, v in res.items() if isinstance(v, dict) and v.get('failed')]
                    if failed:
                        return '已保存，但小智没用上新设置：' + '；'.join(failed)
                    return '已保存，马上生效'
        except Exception:
            pass
        return '已保存，小智下次启动时生效'

    def _hub_diag_url(self, merged: dict) -> str:
        return self._hub_reload_url(merged).replace('/kiosk/internal/reload', '/kiosk/internal/diag')

    @staticmethod
    def _clear_hub_tts_cache_local():
        hub_data = HUB_DIR / 'data'
        if not HUB_DIR.is_symlink() and not hub_data.is_symlink():
            with contextlib.suppress(OSError):
                ww_y = hub_data / '.wakeup_words.yaml'
                if ww_y.exists() and not ww_y.is_symlink() and ww_y.is_file():
                    ww_y.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                cdir = hub_data / 'call_reply_audio'
                if cdir.is_dir() and not cdir.is_symlink():
                    for fp in cdir.glob('*.opus'):
                        if not fp.is_symlink():
                            fp.unlink(missing_ok=True)
        hub_cfg = HUB_DIR / 'config'
        adir = hub_cfg / 'assets' / 'wakeup_words'
        if not HUB_DIR.is_symlink() and not hub_cfg.is_symlink() and not (hub_cfg / 'assets').is_symlink():
            with contextlib.suppress(OSError):
                if adir.is_dir() and not adir.is_symlink():
                    for fp in adir.glob('*.wav'):
                        if not fp.is_symlink():
                            fp.unlink(missing_ok=True)

    async def _clear_hub_tts_cache(self):
        await asyncio.get_running_loop().run_in_executor(None, self._clear_hub_tts_cache_local)
        with contextlib.suppress(Exception):
            merged, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)
            async with self.sess.post(
                self._hub_diag_url(merged),
                json={'action': 'clear_tts_cache'},
                headers={'X-TS-Internal-Reload': '1'},
                timeout=aiohttp.ClientTimeout(total=3, sock_connect=1.5),
            ) as r:
                await r.read()

    @staticmethod
    def _resolve_sherpa_dir(shp_a: dict) -> tuple[str, Path]:
        """小智用的是哪个模型文件夹：写了就是它（没装也照实说，不拿别的顶替）；没写才找装好的"""
        at = lambda rel: Path(rel) if os.path.isabs(rel) else (HUB_DIR / rel)
        rel = str(shp_a.get('model_dir') or '').strip()
        if not rel:
            cands = ([m['dir'] for m in SHERPA_LOCAL_MODELS]
                     + ['models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17'])
            rel = next((c for c in cands if Admin._sherpa_ready(at(c))), cands[0])
        return rel, at(rel)

    def _sherpa_missing(self, shc: dict) -> bool:
        """正要换成本机离线识别，可模型没装：换过去小智就听不见了。本来就在用的不拦（可能正在补装）"""
        merged, _custom = load_hub_configs()
        sel = merged.get('selected_module') if isinstance(merged.get('selected_module'), dict) else {}
        if str(sel.get('ASR') or 'SherpaXASR') == 'SherpaXASR':
            return False
        shp = (merged.get('ASR') or {}).get('SherpaXASR')
        shp = shp if isinstance(shp, dict) else {}
        known = SHERPA_MODEL_BY_DIR.get(str(shc.get('model_dir') or '').strip())
        if known:
            shp = {'model_dir': known['dir'], 'model_type': known['type']}
        return not self._sherpa_ready(self._resolve_sherpa_dir(shp)[1], str(shp.get('model_type') or ''))

    @staticmethod
    def _sherpa_ready(p: Path, mtype: str = '') -> bool:
        """模型装好了没有：光有文件夹不算（小智自带一个空壳 SenseVoiceSmall），要用的文件都在才算"""
        if not mtype:
            low = p.name.lower()
            mtype = 'transducer' if 'transducer' in low or 'zipformer' in low else 'sense_voice'
        try:
            return p.is_dir() and all(any(p.glob(n)) for n in SHERPA_MODEL_FILES.get(mtype, ('*.onnx',)))
        except OSError:
            return False

    @staticmethod
    def _tutor_follow_models(merged: dict) -> dict:
        """讲题没单独填模型时用的（和 thinksmart-tutor 的规则一致）：跟着小智现在的模型走"""
        llms = merged.get('LLM') if isinstance(merged.get('LLM'), dict) else {}
        sel = merged.get('selected_module') if isinstance(merged.get('selected_module'), dict) else {}

        def name(entry):
            m = clean_text_val((llms.get(entry) or {}).get('model_name')) if isinstance(llms.get(entry), dict) else ''
            return '' if 'gemini' in m.lower() else m
        cur, ds = name(str(sel.get('LLM') or 'DeepSeekLLM')), name('DeepSeekLLM')
        return {'fast': cur or 'gpt-6.1-terra', 'deep': cur or 'gpt-6.1-sol', 'backup': ds or cur or 'deepseek-v4.1-flash-sg'}

    def _read_settings_sync(self) -> dict:
        with self.cfg_lock:
            merged, _custom = load_hub_configs()
            self._last_settings_merged = merged
            sel = merged.get('selected_module') if isinstance(merged.get('selected_module'), dict) else {}
            llms = merged.get('LLM') if isinstance(merged.get('LLM'), dict) else {}
            ttss = merged.get('TTS') if isinstance(merged.get('TTS'), dict) else {}
            asrs = merged.get('ASR') if isinstance(merged.get('ASR'), dict) else {}
            plugins = merged.get('plugins') if isinstance(merged.get('plugins'), dict) else {}
            ccfg = read_json(CLIENT_CFG, {})
            if not isinstance(ccfg, dict):
                ccfg = {}

            # 1) LLM + Chat History + Call Names + Tutor
            sel_llm = str(sel.get('LLM') or 'DeepSeekLLM')
            cur_v = VENDOR_BY_ENTRY.get(sel_llm)
            vendor_list = []
            for v in LLM_VENDORS:
                ent = llms.get(v['entry']) if isinstance(llms.get(v['entry']), dict) else {}
                uf = 'url' if ('url' in ent and 'base_url' not in ent) else 'base_url'
                b_url = clean_text_val(ent.get(uf)) or v['base_url']
                mod = clean_text_val(ent.get('model_name')) or (v['models'][0] if v['models'] else '')
                cands = list(v['models'])
                if mod and mod not in cands:
                    cands.insert(0, mod)
                k_set, k_hint = mask_secret(ent.get('api_key'))
                v_temp = ''
                if ent.get('temperature') not in (None, ''):
                    with contextlib.suppress(TypeError, ValueError):
                        v_temp = round(max(0.0, min(2.0, float(ent.get('temperature')))), 2)
                v_max_tok = ''
                if ent.get('max_tokens') not in (None, ''):
                    with contextlib.suppress(TypeError, ValueError):
                        v_max_tok = max(64, min(32768, int(ent.get('max_tokens'))))
                vendor_list.append({
                    'id': v['id'],
                    'label': v['label'],
                    'entry': v['entry'],
                    'base_url': b_url,
                    'model': mod,
                    'models': cands,
                    'hint': v.get('hint', ''),
                    'temperature': v_temp,
                    'max_tokens': v_max_tok,
                    'key_set': k_set,
                    'key_hint': k_hint,
                    'configured': bool(b_url and mod and (k_set or v['id'] == 'custom')),
                })

            ch_cfg = merged.get('chat_history') if isinstance(merged.get('chat_history'), dict) else {}
            ch_max = _int_or(ch_cfg.get('max_messages'), 30, 2, 100)
            ch_max_tok = _int_or(ch_cfg.get('max_tokens'), 8000, 1000, 64000)
            ch_disp_lim = _int_or(ch_cfg.get('display_limit'), 100, 20, 500)
            ch_smin = _int_or(ch_cfg.get('summary_min'), 6, 4, 40)
            ch_schars = _int_or(ch_cfg.get('summary_chars'), 500, 200, 3000)
            ch_sllm = _resolve_call_entry(ch_cfg.get('summary_llm'))
            chat_history_out = {
                'enabled': bool(ch_cfg.get('enabled', True)),
                'max_messages': ch_max,
                'max_tokens': ch_max_tok,
                'display_limit': ch_disp_lim,
                'summary': bool(ch_cfg.get('summary', True)),
                'summary_min': ch_smin,
                'summary_chars': ch_schars,
                'summary_llm': ch_sllm,
            }

            cn_cfg = merged.get('call_names') if isinstance(merged.get('call_names'), dict) else {}
            cn_models = _normalize_call_models(cn_cfg.get('models'))
            call_names_out = {
                'enabled': bool(cn_cfg.get('enabled', True)),
                'reply': str(cn_cfg.get('reply') or '我在')[:40],
                'models': cn_models,
                'models_text': _format_call_models_text(cn_models),
                'preset_text': _format_call_models_text(dict(CALL_NAME_PRESETS)),
                'learning': _normalize_call_learning(None),
            }
            pref_dev_id = str(ccfg.get('device_id') or '').strip()
            dev_override = None
            ag_sess = read_json(HUB_DIR / 'data' / 'agent_sessions.json', {})
            lm_map = ag_sess.get('last_model') if isinstance(ag_sess, dict) and isinstance(ag_sess.get('last_model'), dict) else {}
            if lm_map:
                ov_ent = self._screen_model_choice(lm_map, pref_dev_id, sel_llm)
                if ov_ent and ov_ent != sel_llm:
                    ov_v = next((vx for vx in vendor_list if vx['entry'] == ov_ent), None)
                    if ov_v:
                        dev_override = {'entry': ov_ent, 'model': ov_ent, 'label': f"{ov_v['label']} · {ov_v['model']}"}

            tutor_prefs = read_json(TUTOR_STATE / 'prefs.json', {})
            if not isinstance(tutor_prefs, dict):
                tutor_prefs = {}
            tm = tutor_prefs.get('tutor_models') if isinstance(tutor_prefs.get('tutor_models'), dict) else {}
            tut_follow = self._tutor_follow_models(merged)
            tut_own = {k: str(tm.get(k) or '').strip() for k in ('fast', 'deep', 'backup')}
            try:
                t_rot = int(tutor_prefs.get('cam_rotate') or 0)
            except (TypeError, ValueError):
                t_rot = 0
            if t_rot not in (0, 90, 180, 270):
                t_rot = 0
            try:
                t_zoom = round(float(tutor_prefs.get('cam_zoom') or 1.0), 1)
            except (TypeError, ValueError):
                t_zoom = 1.0
            if t_zoom not in (1.0, 1.5, 2.0):
                t_zoom = 1.0
            def _cached_id_count(path: Path) -> int:
                cache = getattr(self, '_id_cnt_cache', None)
                if cache is None:
                    cache = {}
                    self._id_cnt_cache = cache
                p_str = str(path)
                try:
                    st = path.stat()
                    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
                except OSError:
                    cache.pop(p_str, None)
                    return 0
                hit = cache.get(p_str)
                if hit and hit[0] == sig:
                    return hit[1]
                arr = read_json(path, [])
                cnt = sum(1 for x in arr if isinstance(x, dict) and x.get('id')) if isinstance(arr, list) else 0
                cache[p_str] = (sig, cnt)
                return cnt

            tut_hist_cnt = _cached_id_count(TUTOR_STATE / 'history.json')
            tut_mist_cnt = _cached_id_count(TUTOR_STATE / 'mistake_book.json')
            t_lt = tutor_prefs.get('llm_timeouts') if isinstance(tutor_prefs.get('llm_timeouts'), dict) else {}
            t_lt_img = t_lt.get('image') if isinstance(t_lt.get('image'), dict) else {}

            def _tmo_int(val, default_v, lo_v, hi_v):
                if isinstance(val, bool) or val is None:
                    return default_v
                try:
                    return max(lo_v, min(hi_v, int(float(val))))
                except (TypeError, ValueError, OverflowError):
                    return default_v

            tut_img_first_s = _tmo_int(t_lt_img.get('first_content_s', t_lt.get('first_content_s')), 110, 20, 420)
            tut_img_total_s = max(tut_img_first_s + 10, _tmo_int(t_lt_img.get('http_total_s', t_lt.get('http_total_s')), 240, 30, 600))
            tut_chunk_idle_s = _tmo_int(t_lt_img.get('chunk_idle_s', t_lt.get('chunk_idle_s')), 60, 10, 300)

            llm_out = {
                'selected_entry': sel_llm,
                'device_override': dev_override,
                'mode': 'api',
                'vendor': (cur_v['id'] if cur_v else ''),
                'vendors': vendor_list,
                'chat_history': chat_history_out,
                'long_memory': _sqlite_read_memory(HUB_DIR / 'data' / 'chat.db', pref_dev_id),
                'call_names': call_names_out,
                'prompt': str(merged.get('prompt') or ''),
                'tutor': {
                    'fast_model': tut_own['fast'] or tut_follow['fast'],
                    'deep_model': tut_own['deep'] or tut_follow['deep'],
                    'backup_model': tut_own['backup'] or tut_follow['backup'],
                    'own_models': tut_own,
                    'follow_models': tut_follow,
                    'mobile_entry_url': str(tutor_prefs.get('mobile_entry_url') or ''),
                    'cam_rotate': t_rot,
                    'cam_zoom': t_zoom,
                    'cam_bright': bool(tutor_prefs.get('cam_bright', False)),
                    'llm_timeouts': {
                        'image_first_content_s': tut_img_first_s,
                        'image_http_total_s': tut_img_total_s,
                        'chunk_idle_s': tut_chunk_idle_s,
                    },
                    'history_count': tut_hist_cnt,
                    'mistake_count': tut_mist_cnt,
                    'presets': list(TUTOR_MODEL_PRESETS),
                },
            }

            # 2) Voice (TTS, ASR, VAD, Hotwords, Corrections & Device Wakeup)
            sel_tts = str(sel.get('TTS') or 'EdgeTTS')
            idx_t = ttss.get('IndexStreamTTS') if isinstance(ttss.get('IndexStreamTTS'), dict) else {}
            edg_t = ttss.get('EdgeTTS') if isinstance(ttss.get('EdgeTTS'), dict) else {}
            hs_t = ttss.get('HuoshanDoubleStreamTTSV2') if isinstance(ttss.get('HuoshanDoubleStreamTTSV2'), dict) else {}
            cs_t = ttss.get('CosyVoiceSiliconflow') if isinstance(ttss.get('CosyVoiceSiliconflow'), dict) else {}
            oa_t = ttss.get('OpenAITTS') if isinstance(ttss.get('OpenAITTS'), dict) else {}
            hs_set, hs_hint = mask_secret(hs_t.get('access_token'))
            cs_set, cs_hint = mask_secret(cs_t.get('access_token'))
            oa_set, oa_hint = mask_secret(oa_t.get('api_key'))
            try:
                oa_spd = round(max(0.5, min(2.0, float(oa_t.get('speed') if oa_t.get('speed') is not None else 1.0))), 2)
            except (TypeError, ValueError):
                oa_spd = 1.0
            oa_fmt = clean_text_val(oa_t.get('format')).lower()
            if oa_fmt not in ('pcm', 'wav', 'mp3'):
                oa_fmt = 'mp3'
            try:
                prebuf = max(0, min(60, int(merged.get('tts_audio_prebuffer_count') if merged.get('tts_audio_prebuffer_count') is not None else 30)))
            except (TypeError, ValueError):
                prebuf = 30
            send_delay_ms = _int_or(merged.get('tts_audio_send_delay'), 0, 0, 120)

            sel_asr = str(sel.get('ASR') or 'SherpaXASR')
            mac_a = asrs.get('MacASR') if isinstance(asrs.get('MacASR'), dict) else {}
            shp_a = asrs.get('SherpaXASR') if isinstance(asrs.get('SherpaXASR'), dict) else {}
            db_a = asrs.get('DoubaoStreamASRV2') if isinstance(asrs.get('DoubaoStreamASRV2'), dict) else {}
            mac_k_set, mac_k_hint = mask_secret(mac_a.get('api_key'))
            db_t_set, db_t_hint = mask_secret(db_a.get('access_token'))
            db_k_set, db_k_hint = mask_secret(db_a.get('api_key'))
            db_appid = clean_text_val(db_a.get('appid'))
            shp_dir_rel, shp_dir_p = self._resolve_sherpa_dir(shp_a)

            corr_clean = _normalize_corrections_dict(merged.get('asr_corrections'))
            hotwords = _parse_hotwords_input(merged.get('asr_hotwords'))
            svad = ((merged.get('VAD') or {}).get('SileroVAD')) if isinstance(merged.get('VAD'), dict) else {}
            if not isinstance(svad, dict):
                svad = {}
            try:
                vad_ms = max(200, min(5000, int(svad.get('min_silence_duration_ms') or 800)))
            except (TypeError, ValueError):
                vad_ms = 800
            try:
                vad_thr = round(max(0.10, min(0.90, float(svad.get('threshold') if svad.get('threshold') is not None else 0.50))), 2)
            except (TypeError, ValueError):
                vad_thr = 0.50
            try:
                vad_thr_low = round(max(0.05, min(0.80, float(svad.get('threshold_low') if svad.get('threshold_low') is not None else 0.30))), 2)
            except (TypeError, ValueError):
                vad_thr_low = 0.30
            try:
                tts_tout = max(5, min(60, int(merged.get('tts_timeout') or 15)))
            except (TypeError, ValueError):
                tts_tout = 15

            raw_ww = ccfg.get('wake_words') if isinstance(ccfg.get('wake_words'), list) else [WAKE_PRESETS[0]['raw']]
            wake_words = [str(w).strip() for w in raw_ww if str(w).strip()] or [WAKE_PRESETS[0]['raw']]
            raw_cww = ccfg.get('custom_wake_words') if isinstance(ccfg.get('custom_wake_words'), list) else []
            custom_wake_words = []
            for cw in raw_cww:
                cs = str(cw or '').strip()
                if cs and cs not in WAKE_PRESET_MAP and cs not in custom_wake_words:
                    custom_wake_words.append(cs)
            for cw in wake_words:
                if cw not in WAKE_PRESET_MAP and cw not in custom_wake_words:
                    custom_wake_words.append(cw)
            try:
                kws_thr = round(max(0.10, min(0.60, float(ccfg.get('kws_threshold', 0.25)))), 2)
            except (TypeError, ValueError):
                kws_thr = 0.25
            try:
                kws_score = round(max(1.0, min(4.0, float(ccfg.get('kws_score', 2.0)))), 1)
            except (TypeError, ValueError):
                kws_score = 2.0
            try:
                kws_gain = max(0, min(24, int(ccfg.get('kws_gain_db', 10))))
            except (TypeError, ValueError):
                kws_gain = 10
            try:
                fup_sec = max(0, min(30, int(ccfg.get('follow_up_seconds', 10))))
            except (TypeError, ValueError):
                fup_sec = 10
            wk_verify = 'hub' if str(ccfg.get('wake_verify') or '').strip() == 'hub' else ''
            wk_local = _wake_local_on(ccfg)
            raw_wk_snd = str(ccfg.get('wake_sound') or 'zai').strip()
            wk_sound = raw_wk_snd if raw_wk_snd in WAKE_SOUND_IDS else 'zai'

            try:
                mac_tout = max(2, min(30, int(float(mac_a.get('timeout') or 8))))
            except (TypeError, ValueError):
                mac_tout = 8
            try:
                mac_ctout = round(max(0.5, min(10.0, float(mac_a.get('connect_timeout') if mac_a.get('connect_timeout') is not None else 1.5))), 1)
            except (TypeError, ValueError):
                mac_ctout = 1.5
            try:
                mac_ret = max(0, min(3, int(mac_a.get('retries') if mac_a.get('retries') is not None and not isinstance(mac_a.get('retries'), bool) else 1)))
            except (TypeError, ValueError):
                mac_ret = 1
            mac_uproxy = bool(mac_a.get('use_proxy', False))
            try:
                nv_sec = max(30, min(600, int(merged.get('close_connection_no_voice_time') or 120)))
            except (TypeError, ValueError):
                nv_sec = 120
            ep_cfg = merged.get('end_prompt') if isinstance(merged.get('end_prompt'), dict) else {}
            ep_rep = str(ep_cfg.get('reply') if ep_cfg.get('reply') is not None else '好一会儿没听到你说话，我先休息啦，有事再叫我。')[:120]
            ep_prm = str(ep_cfg.get('prompt') if ep_cfg.get('prompt') is not None else '请你以“时间过得真快”为开头，用富有感情、依依不舍的话来结束这场对话吧！').strip()[:200]
            raw_exit = merged.get('exit_commands') if isinstance(merged.get('exit_commands'), list) else ['退出', '关闭']
            exit_cmds = [str(x).strip()[:20] for x in raw_exit[:20] if str(x).strip()] or ['退出', '关闭']
            en_greet = bool(merged.get('enable_greeting', True))
            wk_cache = bool(merged.get('enable_wakeup_words_response_cache', True))
            stop_tts_notify = bool(merged.get('enable_stop_tts_notify', False))
            sys_err_rep = str(merged.get('system_error_response') if merged.get('system_error_response') is not None else '现在有点忙，我们稍后再试吧。')[:120]
            ww_labels = [re.sub(r'[^\w\u4e00-\u9fff]+', '', w.split('@', 1)[1]) for w in wake_words if '@' in w]
            ww_labels = [x for x in ww_labels if x]
            hub_ww_raw = merged.get('wakeup_words') if isinstance(merged.get('wakeup_words'), list) else []
            hub_ww_set = {re.sub(r'[^\w\u4e00-\u9fff]+', '', str(x)) for x in hub_ww_raw if isinstance(x, str)}
            hub_ww_synced = bool(ww_labels and all(lb in hub_ww_set for lb in ww_labels))

            edg_rate = _int_or(edg_t.get('rate'), 0, -50, 50)
            edg_pitch = _int_or(edg_t.get('pitch'), 0, -50, 50)
            edg_vol = _int_or(edg_t.get('volume'), 50, -50, 100)
            hs_ap = hs_t.get('audio_params') if isinstance(hs_t.get('audio_params'), dict) else {}
            hs_rate = _int_or(hs_ap.get('speech_rate'), 0, -50, 100)
            hs_loud = _int_or(hs_ap.get('loudness_rate'), 0, -50, 100)
            shp_seg_ms = _int_or(shp_a.get('segment_pause_ms'), 0, 0, 3000)
            try:
                shp_hw_score = round(max(1.0, min(5.0, float(shp_a.get('hotwords_score') if shp_a.get('hotwords_score') is not None else 1.5))), 1)
            except (TypeError, ValueError):
                shp_hw_score = 1.5
            shp_mtype = str(shp_a.get('model_type') or ('transducer' if 'transducer' in shp_dir_rel.lower() or 'zipformer' in shp_dir_rel.lower() else 'sense_voice'))
            shp_models_out = [
                {**m, 'installed': self._sherpa_ready(HUB_DIR / m['dir'], m['type'])}
                for m in SHERPA_LOCAL_MODELS
            ]
            kws_paths = _int_or(ccfg.get('kws_paths'), 8, 4, 16)

            voice_out = {
                'tts': {
                    'selected': sel_tts,
                    'prebuffer_count': prebuf,
                    'send_delay_ms': send_delay_ms,
                    'timeout': tts_tout,
                    'edge_voices': list(EDGE_VOICES),
                    'index_stream': {
                        'api_url': clean_text_val(idx_t.get('api_url')),
                        'voice': clean_text_val(idx_t.get('voice')) or 'xiaohe',
                        'audio_format': clean_text_val(idx_t.get('audio_format')) or 'pcm',
                    },
                    'edge': {
                        'voice': clean_text_val(edg_t.get('voice')) or 'zh-CN-XiaoxiaoNeural',
                        'rate': edg_rate,
                        'pitch': edg_pitch,
                        'volume': edg_vol,
                    },
                    'huoshan': {
                        'ws_url': clean_text_val(hs_t.get('ws_url')) or 'wss://openspeech.bytedance.com/api/v3/tts/bidirection',
                        'appid': clean_text_val(hs_t.get('appid')),
                        'speaker': clean_text_val(hs_t.get('speaker')) or 'zh_female_wanwanxiaohe_moon_bigtts',
                        'resource_id': clean_text_val(hs_t.get('resource_id')) or 'seed-tts-2.0',
                        'speech_rate': hs_rate,
                        'loudness_rate': hs_loud,
                        'token_set': hs_set,
                        'token_hint': hs_hint,
                    },
                    'siliconflow': {
                        'model': clean_text_val(cs_t.get('model')) or 'FunAudioLLM/CosyVoice2-0.5B',
                        'voice': clean_text_val(cs_t.get('voice')) or 'FunAudioLLM/CosyVoice2-0.5B:alex',
                        'token_set': cs_set,
                        'token_hint': cs_hint,
                    },
                    'openai_tts': {
                        'api_url': clean_text_val(oa_t.get('api_url')) or 'https://api.openai.com/v1/audio/speech',
                        'model': clean_text_val(oa_t.get('model')) or 'tts-1',
                        'voice': clean_text_val(oa_t.get('voice')) or 'alloy',
                        'format': oa_fmt,
                        'speed': oa_spd,
                        'key_set': oa_set,
                        'key_hint': oa_hint,
                        'models': ['Qwen3-TTS-12Hz-1.7B-Base-bf16', 'tts-1', 'tts-1-hd', 'gpt-4o-mini-tts'],
                        'voices': ['xiaohe', 'alloy', 'nova', 'shimmer', 'echo', 'onyx'],
                    },
                },
                'asr': {
                    'selected': sel_asr,
                    'sherpa_ready': self._sherpa_ready(shp_dir_p, shp_mtype),
                    'doubao_resources': list(DOUBAO_ASR_RESOURCES),
                    'mac': {
                        'base_url': clean_text_val(mac_a.get('base_url')),
                        'model_name': clean_text_val(mac_a.get('model_name')) or 'Qwen3-ASR-1.7B',
                        'language': clean_text_val(mac_a.get('language')) or 'zh',
                        'prompt': str(mac_a.get('prompt') or ''),
                        'timeout': mac_tout,
                        'connect_timeout': mac_ctout,
                        'retries': mac_ret,
                        'use_proxy': mac_uproxy,
                        'key_set': mac_k_set,
                        'key_hint': mac_k_hint,
                    },
                    'sherpa': {
                        'model_dir': shp_dir_rel,
                        'model_type': shp_mtype,
                        'num_threads': int(shp_a.get('num_threads') or 2),
                        'segment_pause_ms': shp_seg_ms,
                        'hotwords_score': shp_hw_score,
                        'models': shp_models_out,
                    },
                    'doubao': {
                        'auth_mode': 'api_key' if db_k_set else 'appid',
                        'appid': db_appid,
                        'resource_id': clean_text_val(db_a.get('resource_id')) or 'volc.seedasr.sauc.duration',
                        'enable_multilingual': bool(db_a.get('enable_multilingual', False)),
                        'token_set': db_t_set,
                        'token_hint': db_t_hint,
                        'key_set': db_k_set,
                        'key_hint': db_k_hint,
                    },
                    'hotwords': hotwords,
                    'corrections': corr_clean,
                    'corrections_text': _format_corrections_text(corr_clean),
                    'recent': [],
                },
                'vad': {
                    'silence_ms': vad_ms,
                    'threshold': vad_thr,
                    'threshold_low': vad_thr_low,
                },
                'session': {
                    'no_voice_close_sec': nv_sec,
                    'end_prompt_enabled': bool(ep_cfg.get('enable', True)),
                    'end_prompt_reply': ep_rep,
                    'end_prompt_prompt': ep_prm,
                    'exit_commands': exit_cmds,
                    'exit_commands_text': '，'.join(exit_cmds),
                    'enable_greeting': en_greet,
                    'wakeup_cache': wk_cache,
                    'stop_tts_notify': stop_tts_notify,
                    'websocket_ping': bool(merged.get('enable_websocket_ping', False)),
                    'delete_audio': bool(merged.get('delete_audio', True)),
                    'system_error_response': sys_err_rep,
                },
                'wakeup': {
                    'presets': [
                        {
                            'raw': p['raw'],
                            'label': p['label'],
                            'pinyin': _ts_wk.format_raw_pinyin(p['raw']) if _ts_wk is not None else '',
                        }
                        for p in WAKE_PRESETS
                    ],
                    'wake_words': wake_words,
                    'custom_wake_words': [
                        {
                            'raw': cw,
                            'label': _ts_wk.label_of(cw) if _ts_wk is not None else (cw.split('@', 1)[1] if '@' in cw else cw),
                            'pinyin': _ts_wk.format_raw_pinyin(cw) if _ts_wk is not None else '',
                        }
                        for cw in custom_wake_words
                    ],
                    'max_active': _ts_wk.MAX_ACTIVE_WAKE_WORDS if _ts_wk is not None else 2,
                    'max_custom': _ts_wk.MAX_CUSTOM_WAKE_WORDS if _ts_wk is not None else 5,
                    'kws_threshold': kws_thr,
                    'kws_score': kws_score,
                    'kws_paths': kws_paths,
                    'kws_gain_db': kws_gain,
                    'wake_levels': list(getattr(_ts_wk, 'WAKE_LEVELS', ())),   # 灵敏度三档，和大屏设置同一份
                    'follow_up_seconds': fup_sec,
                    'wake_verify': wk_verify,
                    'wake_local_verify': wk_local,
                    'wake_local_words': list(WAKE_LOCAL_WORDS),
                    'wake_sound': wk_sound,
                    'hub_wakeup_synced': hub_ww_synced,
                    'muse_wake_enabled': bool(ccfg.get('muse_wake_enabled', False)),
                    'muse_wake_label': (
                        str(ccfg.get('muse_wake_word') or MUSE_DEFAULT_WAKE_WORD).split('@', 1)[1].strip()
                        if '@' in str(ccfg.get('muse_wake_word') or MUSE_DEFAULT_WAKE_WORD)
                        else '你好缪斯'
                    ),
                },
            }

            # 3) Weather, Web Search, News & Intent Plugins
            gw = plugins.get('get_weather') if isinstance(plugins.get('get_weather'), dict) else {}
            ws = plugins.get('web_search') if isinstance(plugins.get('web_search'), dict) else {}
            nn = plugins.get('get_news_from_newsnow') if isinstance(plugins.get('get_news_from_newsnow'), dict) else {}
            home_cfg = read_json(HOME_STATE / 'config.json', {})
            if not isinstance(home_cfg, dict):
                home_cfg = {}
            qw_host = clean_text_val(gw.get('api_host')).removeprefix('https://').removeprefix('http://').strip('/')
            qw_set, qw_hint = mask_secret(gw.get('api_key'))
            home_city = str(home_cfg.get('city') or clean_text_val(gw.get('default_location')) or clean_text_val(gw.get('location')) or DEFAULT_HOME_CITY).strip()
            ex_cities = home_cfg.get('extra_cities')
            if isinstance(ex_cities, list):
                extra_cities = [str(x).strip() for x in ex_cities[:8] if isinstance(x, str) and 0 < len(x.strip()) <= 40]
            else:
                extra_cities = list(DEFAULT_EXTRA_CITIES)

            intent_fc = ((merged.get('Intent') or {}).get('function_call') or {})
            fc_funcs = [str(x).strip() for x in (intent_fc.get('functions') or []) if str(x).strip()] if isinstance(intent_fc.get('functions'), list) else []
            eff_funcs = [f for f in (fc_funcs if ('functions' in intent_fc and isinstance(intent_fc.get('functions'), list)) else [
                'get_weather', 'get_news_from_newsnow', 'play_music', 'web_search', 'change_role'
            ]) if f in INTENT_PLUGIN_IDS]
            ws_k_set, ws_k_hint = mask_secret(ws.get('api_key'))
            mt_set, mt_hint = mask_secret(ws.get('metaso_key'))
            am_set, am_hint = mask_secret(ws.get('amap_key'))
            try:
                tool_tout = max(10, min(120, int(merged.get('tool_call_timeout') or 30)))
            except (TypeError, ValueError):
                tool_tout = 30
            apis_out = {
                'tool_call_timeout': tool_tout,
                'plugins': {
                    'available': list(INTENT_PLUGINS),
                    'enabled': eff_funcs,
                },
                'qweather': {
                    'api_host': qw_host,
                    'key_set': qw_set,
                    'key_hint': qw_hint,
                    'city': home_city,
                    'extra_cities': extra_cities,
                    'configured': bool(qw_host and (qw_set or _has_valid_qweather_jwt())),
                    'free_fallback': True,
                },
                'web_search': {
                    'enabled': 'web_search' in eff_funcs,
                    'base_url': clean_text_val(ws.get('base_url')) or 'https://api.deepseek.com/anthropic/v1',
                    'model': clean_text_val(ws.get('model')) or 'deepseek-v4-flash',
                    'models': ['deepseek-v4-flash', 'deepseek-flash', 'claude-haiku-5-5', 'claude-sonnet-5-5'],
                    'max_uses': _int_or(ws.get('max_uses'), 5, 1, 10),
                    'key_set': ws_k_set,
                    'key_hint': ws_k_hint,
                    'metaso_set': mt_set,
                    'metaso_hint': mt_hint,
                    'amap_set': am_set,
                    'amap_hint': am_hint,
                },
                'news': {
                    'news_sources': str(nn.get('news_sources') or '澎湃新闻;百度热搜;财联社'),
                    'url': '' if str(nn.get('url') or '').strip() == 'https://newsnow.busiyi.world/api/s?id=' else str(nn.get('url') or ''),
                    'featured_channels': list(NEWSNOW_FEATURED),
                    'pool_size': _int_or(nn.get('pool_size'), 20, 6, 40),
                    'batch_size': _int_or(nn.get('batch_size'), 3, 1, 8),
                    'seen_days': _int_or(nn.get('seen_days'), 3, 1, 30),
                    'detail_chars': _int_or(nn.get('detail_chars'), 2000, 300, 8000),
                    'focus_keywords': ', '.join(str(x).strip() for x in nn['focus_keywords'] if str(x).strip()) if isinstance(nn.get('focus_keywords'), list) else str(nn.get('focus_keywords') or ''),
                },
            }

            # 4) Study Vision & Voice
            study_cfg = read_json(STUDY_STATE / 'config.json', {})
            if not isinstance(study_cfg, dict):
                study_cfg = {}
            sec_raw = ''
            with contextlib.suppress(OSError, UnicodeDecodeError):
                sec_p = STUDY_STATE / 'secret'
                if sec_p.is_file() and not sec_p.is_symlink():
                    sec_raw = sec_p.read_text(encoding='utf-8').strip()
            sec_set, sec_hint = mask_secret(sec_raw)
            study_out = {
                'enabled': bool(study_cfg.get('enabled', False)),
                'engine': str(study_cfg.get('engine') or 'mac') if str(study_cfg.get('engine') or '') in ('mac', 'local', 'hybrid', 'cloud_hybrid') else 'mac',
                'hybrid_vlm_every': _int_or(study_cfg.get('hybrid_vlm_every'), 4, 0, 20),
                'local_emotion': bool(study_cfg.get('local_emotion', True)),
                'cloud_llm_entry': str(study_cfg.get('cloud_llm_entry') or '')[:64],
                'cloud_llm': {'ready': False, 'active_entry': '', 'active_model': '', 'options': [], 'calls_today': 0},
                'local_engine': {'ready': False},
                'baseline': None,
                'lux': None,
                'vision_url': str(study_cfg.get('vision_url') or ''),
                'tts_url': str(study_cfg.get('tts_url') or ''),
                'voice': str(study_cfg.get('voice') or 'xiaohe'),
                'auto_off_hours': _int_or(study_cfg.get('auto_off_hours'), 3, 0, 12),
                'interval': _int_or(study_cfg.get('interval'), 90, 30, 600),
                'cooldown': _int_or(study_cfg.get('cooldown'), 300, 60, 3600),
                'min_gap': _int_or(study_cfg.get('min_gap'), 75, 30, 1800),
                'burst_frames': _int_or(study_cfg.get('burst_frames'), 3, 1, 4),
                'burst_gap': _clamp_burst_gap(study_cfg.get('burst_gap', 2.5)),
                'secret_set': sec_set,
                'secret_hint': sec_hint,
                'auto_off_at': None,
                'last': None,
                'today': {'checks': 0, 'present': 0, 'reminders_count': 0, 'focus_sessions': 0, 'focus_minutes': 0},
                'focus': {'active': False, 'phase': '', 'remaining': 0, 'minutes': 25, 'break_minutes': 5},
            }

            # 5) Extra (Nezha, Password) + Device fallback defaults
            mon_cfg = read_json(MONITOR_STATE / 'config.json', {})
            if not isinstance(mon_cfg, dict):
                mon_cfg = {}
            extra_out = {
                'nezha_host': str(mon_cfg.get('nezha_host') or DEFAULT_NEZHA_HOST),
                'nezha_proxy': str(mon_cfg['nezha_proxy']) if 'nezha_proxy' in mon_cfg and isinstance(mon_cfg.get('nezha_proxy'), str) else 'http://127.0.0.1:7890',
                'nezha_servers': 0, 'nezha_state': 'off', 'nezha_reason': '',
                **_monitor_public_settings(mon_cfg),
                'password_on': self.auth.record() is not None,
                'username': self.auth.username(),
                'wan_enabled': self.wan_enabled(),
                'wan_url': _wan_public_url(),
                'lan_url': _detect_lan_admin_url(),
                'vps_url': os.environ.get('ADMIN_VPS_URL', '').strip(),
                'vpn_configured': bool(_vpn_tunnel_nets()),
                'sessions': self.auth.count(),
            }

            slp_raw = ccfg.get('sleep') if isinstance(ccfg.get('sleep'), dict) else {}
            atone = str(ccfg.get('alarm_tone') or 'coffee')
            if atone not in ALARM_TONE_IDS:
                atone = 'coffee'
            upd_raw = read_json(UPDATE_STATE / 'status.json', {})
            if not isinstance(upd_raw, dict):
                upd_raw = {}
            sys_upd = upd_raw.get('system') if isinstance(upd_raw.get('system'), dict) else {}
            upd_job = upd_raw.get('job') if isinstance(upd_raw.get('job'), dict) else {}
            sys_cur, sys_avail = _read_ota_version_summary(sys_upd)
            hub_ovr_st = read_json(Path('/run/user/1000/xiaozhi-hub-overrides.json'), {})
            br_st = read_json(Path('/run/user/1000/qqmusic-bridge.json'), {})
            update_out = {
                'enabled': (bool(upd_raw) or os.path.isdir(UPDATE_STATE / 'requests')) and not bool(upd_raw.get('self_managed')),
                'self_managed': bool(upd_raw.get('self_managed')),
                'native_hub_modules': len((hub_ovr_st.get('modules') or {})) if isinstance(hub_ovr_st, dict) else 0,
                'native_bridge_ok': bool(isinstance(br_st, dict) and br_st.get('audio_hook') and br_st.get('voice_tools')),
                'client_current': str(upd_raw.get('current') or ''),
                'client_available': str(upd_raw.get('available') or '') if upd_raw.get('available') else '',
                'system_current': sys_cur,
                'system_available': sys_avail,
                'checked': int(upd_raw.get('checked') or 0) if isinstance(upd_raw.get('checked'), (int, float)) else 0,
                'check_error': str(upd_raw.get('check_error') or ''),
                'job_state': str(upd_job.get('state') or ''),
                'job_message': str(upd_job.get('message') or ''),
            }
            device_out = {
                'online': False,
                'auto_brightness': True,
                'brightness': _int_or(ccfg.get('brightness'), 100, 0, 100),
                'lux': None,
                'sensor_ok': False,
                'screen_on': None,
                'dimmed': False,
                'volume': 60,
                'alarm_volume': _int_or(ccfg.get('alarm_volume'), 70, 0, 100),
                'alarm_tone': atone,
                'alarm_tones': list(ALARM_TONES),
                **{key: stored_rule(normalize, ccfg.get(key)) for key, (normalize, _) in _IDLE_RULES.items()},
                'sleep': {
                    'enabled': bool(slp_raw.get('enabled', False)),
                    'start': str(slp_raw.get('start') or '22:00'),
                    'end': str(slp_raw.get('end') or '07:00'),
                },
                'bluetooth': bool(ccfg.get('bluetooth', True)),
                'bluetooth_detail': {
                    'powered': False,
                    'window': 0,
                    'name': 'ThinkSmart',
                    'devices': [],
                },
                'airplay': bool(ccfg.get('airplay', True)),
                'airplay_detail': {
                    'available': True,
                    'enabled': bool(ccfg.get('airplay', True)),
                    'mirroring': False,
                    'streaming': False,
                    'name': 'ThinkSmart',
                },
                'alarms_detail': {
                    'items': [],
                    'missed_count': 0,
                    'ringing': None,
                },
                'health': {'audio': None, 'hub': None, 'ip': ''},
                'mic_on': None,
                'shutter_closed': None,
                'airplay_mirroring': False,
                'intercom_in_call': False,
                'intercom_viewers': 0,
                'intercom_listeners': 0,
                'voice_state': 'idle',
                'desk_timer': None,
                'timezone': _ts_tz.format_tz_info() if _ts_tz is not None else {
                    'timezone': 'Asia/Shanghai', 'label': '北京 / 上海', 'country': '中国',
                    'offset': 'UTC+08:00', 'dst': False, 'china_holiday': True, 'local_time': '',
                },
                'sys_stats': _read_sys_stats(),
                'update': update_out,
                'hub_version': {'current': {}, 'check': None, 'update': None, 'checks': [], 'active_sessions': 0},
            }

            # Summary
            act_v = next((v for v in vendor_list if v['entry'] == sel_llm), None)
            llm_lbl = f"{act_v['label']} · {act_v['model'] or '未填模型'}" if act_v else sel_llm
            llm_ok = bool(act_v and act_v['configured'])
            edge_v = voice_out['tts']['edge']['voice']
            edge_n = next((v['name'].split(' · ')[0] for v in EDGE_VOICES if v['value'] == edge_v), edge_v.replace('Neural', ''))
            tts_map = {        # 和页面上卡片的名字一样
                'IndexStreamTTS': '克隆的声音',
                'EdgeTTS': f'内置声音 · {edge_n}',
                'HuoshanDoubleStreamTTSV2': '火山引擎',
                'CosyVoiceSiliconflow': '硅基流动',
                'OpenAITTS': 'OpenAI 兼容接口',
            }
            asr_map = {
                'MacASR': f"自己的电脑 · {voice_out['asr']['mac']['model_name']}",
                'SherpaXASR': '本机离线',
                'DoubaoStreamASRV2': '豆包',
            }
            failover_out = _read_failover_settings_sync(merged)
            apis_out['qweather']['jwt'] = failover_out['qweather_jwt']
            summary = {
                'llm_label': llm_lbl,
                'llm_ok': llm_ok,
                'tts_label': tts_map.get(sel_tts, sel_tts),
                'asr_label': asr_map.get(sel_asr, sel_asr),
                'weather_ok': bool(apis_out['qweather']['configured'] or apis_out['qweather'].get('free_fallback')),
                'qweather_configured': apis_out['qweather']['configured'],
                'weather_city': home_city,
                'search_count': sum(1 for x in (ws_k_set, mt_set, am_set) if x),
                'failover_ok': bool(failover_out['doubao']['configured'] or failover_out['deepseek']['configured']),
            }
            return {
                'llm': llm_out,
                'voice': voice_out,
                'apis': apis_out,
                'study': study_out,
                'extra': extra_out,
                'device': device_out,
                'failover': failover_out,
                'summary': summary,
            }

    async def _full_settings(self) -> dict:
        loop = asyncio.get_running_loop()
        snap, qq_cfg_disk = await asyncio.gather(
            loop.run_in_executor(None, self._read_settings_sync),
            loop.run_in_executor(None, read_json, QQ_CFG_DIR / 'config.json', {}),
        )
        disk_rmode = str((qq_cfg_disk.get('radio_audio_mode') if isinstance(qq_cfg_disk, dict) else '') or 'hifi')
        if disk_rmode not in ('hifi', 'voice', 'raw'):
            disk_rmode = 'hifi'
        disk_pmode = str((qq_cfg_disk.get('play_mode') if isinstance(qq_cfg_disk, dict) else '') or 'loop')
        if disk_pmode not in ('loop', 'shuffle', 'single'):
            disk_pmode = 'loop'
        default_sleep_sounds = [
            {'id': 'last', 'name': '沿用上次助眠声'},
            {'id': 'deep_sleep', 'name': '混响配方 · 深度入眠（慢浪+颂钵）'},
            {'id': 'cozy_read', 'name': '混响配方 · 围炉夜读（柴火+轻琴）'},
            {'id': 'deep_study', 'name': '混响配方 · 深度自习（细雨+书房）'},
            {'id': 'rain', 'name': '窗外细雨'},
            {'id': 'waves', 'name': '海岸慢浪'},
            {'id': 'sleep_piano', 'name': '雨夜轻琴'},
            {'id': 'night', 'name': '夏夜虫鸣'},
            {'id': 'forest', 'name': '林间微风'},
            {'id': 'stream', 'name': '山涧溪流'},
            {'id': 'fireplace', 'name': '壁炉柴火'},
            {'id': 'singing_bowl', 'name': '禅意颂钵'},
            {'id': 'white_noise', 'name': '柔和白噪音'},
            {'id': 'pink_noise', 'name': '粉红噪音'},
            {'id': 'brown_noise', 'name': '低沉褐噪音'},
        ]
        _def_nas_names = {'subsonic': 'NAS音乐', 'fnmusic': '飞牛音乐', 'smb': 'SMB共享'}

        def _disk_src_entry(sk: str) -> dict:
            raw_d = qq_cfg_disk.get(sk) if isinstance(qq_cfg_disk, dict) and isinstance(qq_cfg_disk.get(sk), dict) else None
            leg_d = qq_cfg_disk.get('subsonic') if isinstance(qq_cfg_disk, dict) and isinstance(qq_cfg_disk.get('subsonic'), dict) else None
            if raw_d is not None:
                if sk == 'subsonic' and str(raw_d.get('protocol') or 'subsonic').strip().lower() != 'subsonic':
                    raw_d = {}
            elif sk in ('fnmusic', 'smb') and leg_d and str(leg_d.get('protocol') or 'subsonic').strip().lower() == sk:
                raw_d = leg_d
            else:
                raw_d = {}
            cfg_ok = bool(raw_d.get('url')) if sk == 'smb' else bool(raw_d.get('url') and raw_d.get('username') and raw_d.get('subsonic_password'))
            def_nm = _def_nas_names[sk]
            return {
                'enabled': bool(raw_d.get('enabled')),
                'protocol': sk,
                'configured': cfg_ok,
                'active': bool(raw_d.get('enabled') and cfg_ok),
                'name': str(raw_d.get('name') or def_nm)[:32] or def_nm,
                'url': str(raw_d.get('url') or '')[:512],
                'username': str(raw_d.get('username') or '')[:128],
                'has_password': bool(raw_d.get('subsonic_password')),
                'raw_stream': raw_d.get('raw_stream') is not False,
            }

        nas_sources_disk = {sk: _disk_src_entry(sk) for sk in ('subsonic', 'fnmusic', 'smb')}
        sub_disk = nas_sources_disk['subsonic']
        qq_info = {
            'online': False, 'logged_in': False, 'nickname': '', 'vip': False,
            'quality': 'lossless', 'max_cache_mb': 200,
            'radio_audio_mode': disk_rmode, 'play_mode': disk_pmode,
            'wake': True, 'wake_time': '06:30',
            'sleep_volume': 25, 'sleep_session': None, 'sleep_sounds': default_sleep_sounds,
            'subsonic': sub_disk,
            'nas_sources': nas_sources_disk,
        }

        async def _get_etag_json(url: str, max_b: int, total_s: float, extra_hdrs: dict | None = None):
            memo_map = getattr(self, '_probe_etag_memo', None)
            if memo_map is None:
                memo_map = self._probe_etag_memo = {}
            hit_p = memo_map.get(url)
            hdrs_p = dict(extra_hdrs or {})
            if hit_p and hit_p[0]:
                hdrs_p['If-None-Match'] = hit_p[0]
            async with self.sess.get(url, headers=hdrs_p, timeout=aiohttp.ClientTimeout(total=total_s)) as rp:
                if rp.status == 304 and hit_p:
                    return hit_p[1]
                if rp.status == 200:
                    pj = json.loads((await read_resp_bounded(rp, max_b)).decode('utf-8'))
                    et_p = rp.headers.get('ETag') if hasattr(rp, 'headers') else None
                    if et_p and isinstance(pj, dict):
                        if len(memo_map) >= 24 and url not in memo_map:
                            memo_map.clear()
                        memo_map[url] = (et_p, pj)
                    return pj
            return None

        async def _probe_qq():
            async def _p_q_st():
                with contextlib.suppress(Exception):
                    qj = await _get_etag_json(QQ_API + '/api/music/status?omit_heavy=1', 262144, 1.5)
                    if isinstance(qj, dict):
                        if True:
                            up = qj.get('user_profile') if isinstance(qj.get('user_profile'), dict) else {}
                            health = qj.get('login_health')
                            state = health.get('state') if isinstance(health, dict) else None
                            profile_present = bool(up.get('userId') or up.get('nickname'))
                            logged = profile_present and state not in ('expired', 'none')
                            try:
                                q_mb = max(10, min(500, int(qj.get('max_cache_mb') or 200)))
                            except (TypeError, ValueError):
                                q_mb = 200
                            rm_val = str(qj.get('radio_audio_mode') or disk_rmode)
                            if rm_val not in ('hifi', 'voice', 'raw'):
                                rm_val = disk_rmode
                            pm_val = str(qj.get('play_mode') or disk_pmode)
                            if pm_val not in ('loop', 'shuffle', 'single'):
                                pm_val = disk_pmode
                            qq_info.update({
                                'online': True,
                                'logged_in': logged,
                                'login_expired': state == 'expired',
                                'public_only': profile_present and state == 'none',
                                'nickname': str(up.get('nickname') or '')[:32],
                                'vip': logged and bool(up.get('isVip')),
                                'quality': str(qj.get('quality_level') or 'lossless'),
                                'max_cache_mb': q_mb,
                                'radio_audio_mode': rm_val,
                                'play_mode': pm_val,
                                **({'subsonic': qj['subsonic']} if isinstance(qj.get('subsonic'), dict) else {}),
                                **({'nas_sources': qj['nas_sources']} if isinstance(qj.get('nas_sources'), dict) else {}),
                            })

            async def _p_q_sl():
                with contextlib.suppress(Exception):
                    async with self.sess.get(QQ_API + '/api/music/sleep_session', timeout=aiohttp.ClientTimeout(total=1.2)) as rs:
                        if rs.status == 200:
                            sj = json.loads((await read_resp_bounded(rs, 65536)).decode('utf-8'))
                            if isinstance(sj, dict) and sj.get('ok'):
                                qq_info['wake'] = sj.get('wake') is not False
                                wt = str(sj.get('wake_time') or '06:30').strip()[:8]
                                if re.match(r'^\d{2}:\d{2}$', wt):
                                    qq_info['wake_time'] = wt
                                qq_info['sleep_volume'] = _int_or(sj.get('sleep_volume'), 25, 5, 60)
                                if isinstance(sj.get('session'), dict):
                                    s_pub = sj['session']
                                    qq_info['sleep_session'] = {
                                        'label': str(s_pub.get('label') or '助眠轻音')[:40],
                                        'night': bool(s_pub.get('night')),
                                        'volume': _int_or(s_pub.get('volume'), qq_info['sleep_volume'], 5, 100),
                                        'remaining': _int_or(s_pub.get('remaining'), 0, 0, 86400) if s_pub.get('remaining') is not None else None,
                                    }
                                snd_list = [{'id': 'last', 'name': '沿用上次助眠声'}]
                                seen_sids = {'last'}
                                for rc in (sj.get('recipes') or []):
                                    if isinstance(rc, dict) and rc.get('id') and rc['id'] not in seen_sids:
                                        seen_sids.add(rc['id'])
                                        snd_list.append({'id': str(rc['id'])[:32], 'name': f"混响配方 · {str(rc.get('name') or rc['id'])[:24]}"})
                                for pr in (sj.get('presets') or []):
                                    if isinstance(pr, dict) and pr.get('id') and pr['id'] not in seen_sids:
                                        seen_sids.add(pr['id'])
                                        snd_list.append({'id': str(pr['id'])[:32], 'name': str(pr.get('name') or pr['id'])[:24]})
                                if len(snd_list) > 1:
                                    qq_info['sleep_sounds'] = snd_list

            await asyncio.gather(_p_q_st(), _p_q_sl())

        async def _probe_memory():
            with contextlib.suppress(Exception):
                merged_m = getattr(self, '_last_settings_merged', None)
                if not isinstance(merged_m, dict):
                    merged_m, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)
                mem_u = self._hub_reload_url(merged_m).replace('/kiosk/internal/reload', '/kiosk/internal/memory')
                async with self.sess.get(mem_u, headers={'X-TS-Internal-Reload': '1'}, timeout=aiohttp.ClientTimeout(total=1.5)) as r:
                    if r.status == 200:
                        mj = json.loads((await read_resp_bounded(r, 131072)).decode('utf-8'))
                        devs = mj.get('devices') if isinstance(mj.get('devices'), list) else []
                        pref_d = snap['llm']['long_memory'].get('device') or ''
                        picked = None
                        if pref_d:
                            picked = next((x for x in devs if isinstance(x, dict) and x.get('device') == pref_d), None)
                        if picked is None:
                            picked = next((x for x in devs if isinstance(x, dict) and 'selftest' not in str(x.get('device', ''))), None) or (devs[0] if devs else None)
                        if isinstance(picked, dict) and isinstance(picked.get('memory'), dict):
                            mo = picked['memory']
                            snap['llm']['long_memory'] = {
                                'device': str(picked.get('device') or pref_d or 'default'),
                                'summary': str(mo.get('summary') or ''),
                                'version': int(mo.get('version') or 0),
                                'updated': mo.get('updated'),
                                'source': str(mo.get('source') or ''),
                            }

        async def _probe_display():
            disp_base = _display_api_base()
            bases = [disp_base, CLIENT_API] if disp_base != CLIENT_API else [CLIENT_API]
            for base_u in bases:
                hit_ok = False
                with contextlib.suppress(Exception):
                    async with self.sess.get(base_u + '/api/display', timeout=aiohttp.ClientTimeout(total=1.2)) as r:
                        if r.status == 200:
                            dj = json.loads((await read_resp_bounded(r, 32768)).decode('utf-8'))
                            if isinstance(dj, dict):
                                snap['device']['online'] = True
                                is_auto_d = bool(dj.get('auto', True))
                                snap['device']['auto_brightness'] = is_auto_d
                                if isinstance(dj.get('level'), (int, float)):
                                    if is_auto_d or (not dj.get('dimmed') and int(dj['level']) > 0):
                                        snap['device']['brightness'] = max(0, min(100, int(dj['level'])))
                                snap['device']['lux'] = dj.get('lux')
                                snap['device']['sensor_ok'] = bool(dj.get('sensor_ok'))
                                if 'screen_on' in dj and dj.get('screen_on') is not None:
                                    snap['device']['screen_on'] = bool(dj['screen_on'])
                                snap['device']['dimmed'] = bool(dj.get('dimmed'))
                                hit_ok = True
                if hit_ok:
                    break

        async def _probe_client():
            async def _p_ev():
                with contextlib.suppress(Exception):
                    async with self.sess.get(CLIENT_API + '/events?once=1&brief=1', timeout=aiohttp.ClientTimeout(total=1.2, sock_read=0.8)) as r:
                        if r.status == 200:
                            while True:
                                line = await r.content.readline()
                                if not line:
                                    break
                                s = line.decode('utf-8', errors='replace').strip()
                                if s.startswith('data:'):
                                    cj = json.loads(s[5:].strip())
                                    if isinstance(cj, dict):
                                        snap['device']['online'] = True
                                        st_obj = cj.get('status') if isinstance(cj.get('status'), dict) else cj
                                        al_obj = cj.get('alarms') if isinstance(cj.get('alarms'), dict) else {}
                                        if 'mic' in st_obj and st_obj.get('mic') is not None:
                                            snap['device']['mic_on'] = bool(st_obj['mic'])
                                        if isinstance(st_obj.get('state'), str) and st_obj['state']:
                                            snap['device']['voice_state'] = str(st_obj['state']).strip()[:24]
                                        v_raw = st_obj.get('volume', cj.get('volume'))
                                        if isinstance(v_raw, (int, float)):
                                            snap['device']['volume'] = max(0, min(100, int(v_raw)))
                                        av_raw = al_obj.get('volume', cj.get('alarm_volume'))
                                        if isinstance(av_raw, (int, float)):
                                            snap['device']['alarm_volume'] = max(0, min(100, int(av_raw)))
                                        at_raw = al_obj.get('tone') or cj.get('alarm_tone')
                                        if at_raw in ALARM_TONE_IDS:
                                            snap['device']['alarm_tone'] = at_raw
                                        if isinstance(al_obj, dict) and ('items' in al_obj or 'ringing' in al_obj or 'missed' in al_obj):
                                            al_items = []
                                            for it in (al_obj.get('items') or [])[:20]:
                                                if isinstance(it, dict) and it.get('id') is not None:
                                                    al_items.append({
                                                        'id': it.get('id'),
                                                        'kind': str(it.get('kind') or 'alarm')[:16],
                                                        'when': str(it.get('when') or it.get('time') or '')[:40],
                                                        'at': it.get('at'),
                                                        'label': str(it.get('label') or it.get('say') or '')[:60],
                                                        'repeat': str(it.get('repeat') or '')[:24],
                                                    })
                                            snap['device']['alarms_detail'] = {
                                                'items': al_items,
                                                'missed_count': len(al_obj.get('missed') or []) if isinstance(al_obj.get('missed'), list) else 0,
                                                'ringing': bool(al_obj.get('ringing')),
                                            }
                                        for key, (normalize, _) in _IDLE_RULES.items():
                                            rule = st_obj.get(key, cj.get(key))
                                            if isinstance(rule, dict):
                                                snap['device'][key] = stored_rule(normalize, rule)
                                        if isinstance(cj.get('bluetooth'), dict):
                                            bt_o = cj['bluetooth']
                                            snap['device']['bluetooth'] = bool(bt_o.get('enabled', True))
                                            bt_devs = []
                                            for bd in (bt_o.get('devices') or [])[:12]:
                                                if isinstance(bd, dict) and bd.get('address'):
                                                    bt_devs.append({
                                                        'address': str(bd.get('address') or '')[:32],
                                                        'name': str(bd.get('name') or bd.get('address') or '')[:60],
                                                        'connected': bool(bd.get('connected')),
                                                        'streaming': bool(bd.get('streaming')),
                                                    })
                                            snap['device']['bluetooth_detail'] = {
                                                'powered': bool(bt_o.get('powered')),
                                                'window': max(0, int(bt_o.get('window') or 0)) if isinstance(bt_o.get('window'), (int, float)) else 0,
                                                'name': str(bt_o.get('name') or 'ThinkSmart')[:40],
                                                'devices': bt_devs,
                                            }
                                        elif isinstance(cj.get('bluetooth'), bool):
                                            snap['device']['bluetooth'] = cj['bluetooth']
                                        if isinstance(cj.get('airplay'), dict):
                                            ap_o = cj['airplay']
                                            ap_en_live = bool(ap_o.get('enabled', True))
                                            snap['device']['airplay'] = ap_en_live
                                            snap['device']['airplay_detail'] = {
                                                'available': bool(ap_o.get('available', True)),
                                                'enabled': ap_en_live,
                                                'running': bool(ap_o.get('running', ap_en_live)),
                                                'mirroring': bool(ap_o.get('mirroring')),
                                                'streaming': bool(ap_o.get('streaming')),
                                                'speaker_only': bool(ap_o.get('speaker_only')),
                                                'speaker_available': bool(ap_o.get('speaker_available')),
                                                'name': str(ap_o.get('name') or 'ThinkSmart')[:40],
                                            }
                                            if ap_o.get('mirroring'):
                                                snap['device']['airplay_mirroring'] = True
                                        elif isinstance(cj.get('airplay'), bool):
                                            snap['device']['airplay'] = cj['airplay']
                                            snap['device']['airplay_detail']['enabled'] = cj['airplay']
                                        cu = cj.get('update')
                                        if isinstance(cu, dict) and cu.get('self_managed'):
                                            snap['device']['update']['self_managed'] = True
                                            snap['device']['update']['enabled'] = False
                                        if isinstance(cj.get('version'), str) and cj['version'] and not snap['device']['update']['client_current']:
                                            snap['device']['update']['client_current'] = cj['version'][:32]
                                        if isinstance(cu, dict):
                                            if cu.get('current'):
                                                snap['device']['update']['client_current'] = str(cu['current'])[:32]
                                            if 'available' in cu:
                                                snap['device']['update']['client_available'] = str(cu.get('available') or '')[:32]
                                    break

            async def _p_hlth():
                with contextlib.suppress(Exception):
                    async with self.sess.get(CLIENT_API + '/api/health', timeout=aiohttp.ClientTimeout(total=0.8)) as rh:
                        if rh.status == 200:
                            hj = json.loads((await read_resp_bounded(rh, 8192)).decode('utf-8'))
                            if isinstance(hj, dict):
                                snap['device']['health']['audio'] = bool(hj.get('audio')) if 'audio' in hj else None
                                snap['device']['health']['hub'] = bool(hj.get('hub')) if 'hub' in hj else None

            async def _p_net():
                with contextlib.suppress(Exception):
                    async with self.sess.get(CLIENT_API + '/api/network', timeout=aiohttp.ClientTimeout(total=0.8)) as rn:
                        if rn.status == 200:
                            nj = json.loads((await read_resp_bounded(rn, 8192)).decode('utf-8'))
                            if isinstance(nj, dict) and nj.get('ip'):
                                snap['device']['health']['ip'] = str(nj['ip'])[:48]

            await asyncio.gather(_p_ev(), _p_hlth(), _p_net())

        async def _probe_diag():
            with contextlib.suppress(Exception):
                merged_d = getattr(self, '_last_settings_merged', None)
                if not isinstance(merged_d, dict):
                    merged_d, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)
                diag_u = self._hub_diag_url(merged_d)
                async with self.sess.get(diag_u, headers={'X-TS-Internal-Reload': '1'}, timeout=aiohttp.ClientTimeout(total=1.5)) as rd:
                    if rd.status == 200:
                        dj = json.loads((await read_resp_bounded(rd, 131072)).decode('utf-8'))
                        if isinstance(dj, dict) and dj.get('ok'):
                            if isinstance(dj.get('asr_recent'), list):
                                snap['voice']['asr']['recent'] = dj['asr_recent'][:30]
                            if isinstance(dj.get('call_learning'), dict):
                                snap['llm']['call_names']['learning'] = _normalize_call_learning(dj['call_learning'])
                            raw_hu = dj.get('hub_update')
                            if isinstance(raw_hu, dict):
                                hu_st = str(raw_hu.get('state') or ('running' if raw_hu.get('running') else 'idle'))
                                hub_upd_norm = {
                                    'state': hu_st,
                                    'running': bool(raw_hu.get('running')) or hu_st == 'running',
                                    'step': str(raw_hu.get('step') or '')[:60],
                                    'error': _redact_err(raw_hu.get('error') or '')[:120] if raw_hu.get('error') else None,
                                    'restart_needed': bool(raw_hu.get('restart_needed')),
                                }
                            else:
                                hub_upd_norm = None
                            snap['device']['hub_version'] = {
                                'current': dj.get('hub_version') if isinstance(dj.get('hub_version'), dict) else {},
                                'check': dj.get('hub_check') if isinstance(dj.get('hub_check'), dict) else None,
                                'update': hub_upd_norm,
                                'checks': dj.get('hub_checks') if isinstance(dj.get('hub_checks'), list) else [],
                                'active_sessions': _int_or(dj.get('active_sessions'), 0, 0, 99),
                            }

        async def _probe_study():
            got_focus_inline = False
            probed_ok = False
            with contextlib.suppress(Exception):
                sj = await _get_etag_json(STUDY_API + '/api/study', 32768, 1.5)
                if isinstance(sj, dict):
                    probed_ok = True
                    if 'enabled' in sj:
                        snap['study']['enabled'] = bool(sj['enabled'])
                    if isinstance(sj.get('engine'), str) and sj['engine'] in ('mac', 'local', 'hybrid', 'cloud_hybrid'):
                        snap['study']['engine'] = sj['engine']
                    if type(sj.get('hybrid_vlm_every')) is int:
                        snap['study']['hybrid_vlm_every'] = max(0, min(20, sj['hybrid_vlm_every']))
                    if isinstance(sj.get('local_emotion'), bool):
                        snap['study']['local_emotion'] = sj['local_emotion']
                    if isinstance(sj.get('cloud_llm_entry'), str):
                        snap['study']['cloud_llm_entry'] = sj['cloud_llm_entry'][:64]
                    if isinstance(sj.get('cloud_llm'), dict):
                        snap['study']['cloud_llm'] = sj['cloud_llm']
                    if isinstance(sj.get('local_engine'), dict):
                        snap['study']['local_engine'] = sj['local_engine']
                    if 'baseline' in sj:
                        snap['study']['baseline'] = sj['baseline'] if isinstance(sj.get('baseline'), dict) else None
                    if type(sj.get('lux')) in (int, float):
                        snap['study']['lux'] = round(float(sj['lux']), 2)
                    ao = sj.get('auto_off_at')
                    snap['study']['auto_off_at'] = int(ao) if isinstance(ao, (int, float)) and ao > 0 else None
                    if isinstance(sj.get('focus'), dict):
                        fj_in = sj['focus']
                        snap['study']['focus'] = {
                            'active': bool(fj_in.get('active') or fj_in.get('running') or fj_in.get('phase') in ('focus', 'break')),
                            'phase': str(fj_in.get('phase') or ''),
                            'remaining': max(0, int(fj_in.get('remaining') or fj_in.get('seconds_left') or 0)) if isinstance(fj_in.get('remaining') or fj_in.get('seconds_left'), (int, float)) else 0,
                            'minutes': _int_or(fj_in.get('minutes'), 25, 1, 180),
                            'break_minutes': _int_or(fj_in.get('break_minutes'), 5, 0, 60),
                        }
                        got_focus_inline = True
                    if isinstance(sj.get('last'), dict):
                        lo = sj['last']
                        _iss_zh = {
                            'slouch': '弯腰驼背', 'lying': '趴在桌上', 'close': '离书太近', 'eyes': '离书太近',
                            'tilt': '歪头侧身', 'tilted': '歪头侧身', 'posture': '坐姿不正',
                            'sleep': '犯困打盹', 'sleeping': '犯困打盹',
                            'phone': '看手机', 'playing': '走神玩耍', 'focus': '东张西望',
                        }
                        def _fmt_iss_tok(v):
                            s = str(v or '').strip()
                            if not s or s.lower() in ('none', 'good', 'ok'):
                                return ''
                            return _iss_zh.get(s.lower(), s)
                        raw_iss = _fmt_iss_tok(lo.get('issue'))
                        if not raw_iss:
                            rem_v = lo.get('reminded')
                            if isinstance(rem_v, str) and rem_v.strip():
                                raw_iss = _fmt_iss_tok(rem_v)
                            elif isinstance(rem_v, list) and rem_v:
                                raw_iss = '、'.join(filter(None, (_fmt_iss_tok(x) for x in rem_v)))
                            elif isinstance(lo.get('issues'), list) and lo['issues']:
                                raw_iss = '、'.join(filter(None, (_fmt_iss_tok(x) for x in lo['issues'])))
                        raw_at = lo.get('ts') if isinstance(lo.get('ts'), (int, float)) else lo.get('at')
                        snap['study']['last'] = {
                            'ts': int(raw_at) if isinstance(raw_at, (int, float)) else 0,
                            'present': bool(lo['present']) if 'present' in lo and lo.get('present') is not None else None,
                            'posture': str(lo.get('posture') or '')[:24],
                            'issue': str(raw_iss or '')[:60],
                            'spoken': bool(lo.get('spoken') or lo.get('reminded')),
                            'error': str(lo.get('error') or lo.get('skip') or '')[:80],
                            'note': str(lo.get('note') or '')[:80],
                            'engine_used': str(lo.get('engine_used') or '')[:24],
                            'emotion_cn': str(lo.get('emotion_cn') or '')[:16],
                            'cloud_model': str(lo.get('cloud_model') or '')[:48],
                        }
                    if isinstance(sj.get('today'), dict):
                        td = sj['today']
                        rem_v = td.get('reminders')
                        if isinstance(rem_v, dict):
                            rem_cnt = sum(_int_or(v, 0, 0, 9999) for v in rem_v.values())
                        elif isinstance(rem_v, list):
                            rem_cnt = len(rem_v)
                        else:
                            rem_cnt = _int_or(td.get('reminders_count'), 0, 0, 9999)
                        foc = td.get('focus') if isinstance(td.get('focus'), dict) else {}
                        snap['study']['today'] = {
                            'checks': _int_or(td.get('checks'), 0, 0, 99999),
                            'present': _int_or(td.get('present'), 0, 0, 99999),
                            'reminders_count': rem_cnt,
                            'focus_sessions': _int_or(foc.get('sessions', td.get('focus_sessions')), 0, 0, 999),
                            'focus_minutes': _int_or(foc.get('minutes', td.get('focus_minutes')), 0, 0, 9999),
                        }
            if not probed_ok:
                # Fallback lightweight disk check aligned with thinksmart_study_local.py so transient study restart doesn't flash "未安装"
                with contextlib.suppress(OSError):
                    sl_root = Path(os.environ.get('STUDY_LOCAL_BASE_DIR', '/opt/thinksmart-study-local'))
                    site_d = sl_root / 'site-packages'
                    mdl_d = sl_root / 'models'
                    mp_ok = (site_d / 'mediapipe').is_dir()
                    ort_ok = (site_d / 'onnxruntime').is_dir()
                    face_ok = (mdl_d / 'face_landmarker.task').is_file()
                    pose_full = (mdl_d / 'pose_landmarker_full.task').is_file()
                    pose_ok = pose_full or (mdl_d / 'pose_landmarker_lite.task').is_file()
                    worker_ok = Path('/usr/local/bin/thinksmart_study_worker.py').is_file()
                    if mp_ok and face_ok and pose_ok and worker_ok:
                        nd_ok = (mdl_d / 'nanodet-plus-m_416.onnx').is_file()
                        enet_ok = (mdl_d / 'enet_b0_8_va_mtl.onnx').is_file()
                        mbf_ok = (mdl_d / 'mbf_va_mtl.onnx').is_file()
                        eff_ok = (mdl_d / 'efficientdet_lite0.tflite').is_file()
                        is_pro = bool(pose_full and nd_ok and enet_ok and ort_ok)
                        snap['study']['local_engine'] = {
                            'ready': True,
                            'profile': 'pro' if is_pro else 'standard',
                            'object_ready': bool((nd_ok and ort_ok) or (eff_ok and mp_ok)),
                            'emotion_ready': bool((enet_ok or mbf_ok) and ort_ok),
                        }
            if not got_focus_inline:
                with contextlib.suppress(Exception):
                    async with self.sess.get(STUDY_API + '/api/study/focus', timeout=aiohttp.ClientTimeout(total=0.9)) as rf:
                        if rf.status == 200:
                            fj = json.loads((await read_resp_bounded(rf, 16384)).decode('utf-8'))
                            if isinstance(fj, dict):
                                snap['study']['focus'] = {
                                    'active': bool(fj.get('active') or fj.get('running') or fj.get('phase') in ('focus', 'break')),
                                    'phase': str(fj.get('phase') or ''),
                                    'remaining': max(0, int(fj.get('remaining') or fj.get('seconds_left') or 0)) if isinstance(fj.get('remaining') or fj.get('seconds_left'), (int, float)) else 0,
                                    'minutes': _int_or(fj.get('minutes'), 25, 1, 180),
                                    'break_minutes': _int_or(fj.get('break_minutes'), 5, 0, 60),
                                }

        async def _probe_intercom_and_home():
            async def _p_ic():
                with contextlib.suppress(Exception):
                    ic_memo = getattr(self, '_ic_stat_memo', None)
                    hdrs_ic = {'X-Intercom-Msg': '1', 'Origin': INTERCOM_API}
                    if ic_memo and ic_memo[0]:
                        hdrs_ic['If-None-Match'] = ic_memo[0]
                    async with self.sess.get(
                        INTERCOM_API + '/api/intercom/status',
                        headers=hdrs_ic,
                        timeout=aiohttp.ClientTimeout(total=0.8),
                    ) as ri:
                        ij = None
                        if ri.status == 304 and ic_memo:
                            ij = ic_memo[1]
                        elif ri.status == 200:
                            ij = json.loads((await read_resp_bounded(ri, 8192)).decode('utf-8'))
                            et_ic = ri.headers.get('ETag') if hasattr(ri, 'headers') else None
                            if et_ic and isinstance(ij, dict):
                                self._ic_stat_memo = (et_ic, ij)
                        if isinstance(ij, dict) and ij.get('ok'):
                            if 'shutter_closed' in ij:
                                snap['device']['shutter_closed'] = bool(ij['shutter_closed'])
                            if snap['device']['mic_on'] is None and 'hw_mic_muted' in ij:
                                snap['device']['mic_on'] = not bool(ij['hw_mic_muted'])
                            if ij.get('mirroring'):
                                snap['device']['airplay_mirroring'] = True
                            snap['device']['intercom_in_call'] = bool(ij.get('in_call'))
                            snap['device']['intercom_viewers'] = _int_or(ij.get('viewers'), 0, 0, 99)
                            snap['device']['intercom_listeners'] = _int_or(ij.get('listeners'), 0, 0, 99)

            async def _p_hm():
                with contextlib.suppress(Exception):
                    tj = await _get_etag_json(HOME_API + '/api/home/timer', 16384, 0.8, {'Host': '127.0.0.1:8095'})
                    if isinstance(tj, dict):
                        if True:
                            tm_o = tj.get('timer') if isinstance(tj, dict) else None
                            if isinstance(tm_o, dict) and tm_o.get('phase') in ('running', 'paused', 'done'):
                                snap['device']['desk_timer'] = {
                                    'phase': str(tm_o.get('phase') or ''),
                                    'mode': str(tm_o.get('mode') or 'countdown')[:16],
                                    'label': str(tm_o.get('label') or '')[:40],
                                    'remaining': _int_or(tm_o.get('remaining'), 0, 0, 86400),
                                    'elapsed': _int_or(tm_o.get('elapsed'), 0, 0, 86400),
                                }

            await asyncio.gather(_p_ic(), _p_hm())

        async def _probe_monitor():
            if _display_api_base() != MONITOR_API:   # 插件里关着，8092 上没有东西，别去连
                snap['extra']['nezha_state'] = 'disabled'
                return
            with contextlib.suppress(Exception):
                async with self.sess.get(MONITOR_API + '/api/health', timeout=aiohttp.ClientTimeout(total=1.2)) as r:
                    if r.status == 200:
                        hj = json.loads((await read_resp_bounded(r, 8192)).decode('utf-8'))
                        st, why = _nezha_state(hj)
                        extra_patch = dict(
                            nezha_state=st,
                            nezha_reason=why,
                            nezha_servers=_int_or(hj.get('servers'), 0, 0, 9999),
                        )
                        if isinstance(hj, dict) and 'kuma_configured' in hj:
                            extra_patch.update(
                                kuma_configured=bool(hj.get('kuma_configured')),
                                kuma_total=_int_or(hj.get('kuma_total'), 0, 0, 9999),
                                kuma_down=_int_or(hj.get('kuma_down'), 0, 0, 9999),
                                kuma_stale=bool(hj.get('kuma_stale')),
                                kuma_error=str(hj.get('kuma_error') or '')[:80],
                            )
                        snap['extra'].update(extra_patch)

        await asyncio.gather(
            _probe_qq(), _probe_display(), _probe_client(), _probe_monitor(),
            _probe_memory(), _probe_diag(), _probe_study(), _probe_intercom_and_home(),
        )
        snap['extra']['qqmusic'] = qq_info
        return snap

    async def _need_client_idle(self):
        """重启之前：正在说话或响铃就先不动；程序没有回应是另一回事，分开说清楚。"""
        if await self._probe_client_idle():
            return
        try:
            async with self.sess.get(CLIENT_API + '/api/health', timeout=aiohttp.ClientTimeout(total=2.5, sock_connect=1.5)):
                pass
        except Exception:
            raise ApiError('大屏上的语音程序没有回应，它会自己恢复，过一分钟再试', 502)
        raise ApiError('小智正在说话或闹钟在响，等结束了再重启', 409)

    async def _restart_client_svc(self):
        """重启听唤醒词、放声音的那个程序（机身客户端）。"""
        try:
            async with self.sess.post(CLIENT_API + '/api/restart', json={}, timeout=aiohttp.ClientTimeout(total=5, sock_connect=2)) as r:
                rj = json.loads((await read_resp_bounded(r, 16384)).decode('utf-8'))
                if r.status == 409:
                    raise ApiError(str(rj.get('error') or '小智正在说话或闹钟在响，等结束了再重启'), 409)
                if r.status != 200 or not rj.get('ok'):
                    raise ApiError(str(rj.get('error') or f'语音没重启成（HTTP {r.status}）'), 502)
        except ApiError:
            raise
        except Exception as e:
            raise ApiError(fmt_net_err(e, '语音程序'), 502)

    async def _restart_hub_svc(self):
        """重启小智的主程序（中枢）。"""
        merged_rh, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)
        try:
            async with self.sess.post(
                self._hub_diag_url(merged_rh),
                json={'action': 'restart_hub'},
                headers={'X-TS-Internal-Reload': '1'},
                timeout=aiohttp.ClientTimeout(total=8, sock_connect=2),
            ) as r:
                rj = json.loads((await read_resp_bounded(r, 16384)).decode('utf-8'))
                if r.status == 409:
                    raise ApiError(_redact_err(rj.get('error') or '小智正在对话，等结束了再重启'), 409)
                if r.status != 200 or not rj.get('ok'):
                    raise ApiError(_redact_err(rj.get('error') or f'小智没重启成（HTTP {r.status}）'), 502)
        except ApiError:
            raise
        except Exception as e:
            raise ApiError(fmt_net_err(e, '小智'), 502)

    async def _probe_client_idle(self) -> bool:
        with contextlib.suppress(Exception):
            async with self.sess.get(
                CLIENT_API + '/events?once=1&brief=1',
                timeout=aiohttp.ClientTimeout(total=2.5, sock_connect=1.5, sock_read=2.0),
            ) as r:
                if r.status == 200:
                    while True:
                        line = await r.content.readline()
                        if not line:
                            break
                        s = line.decode('utf-8', errors='replace').strip()
                        if s.startswith('data:'):
                            cj = json.loads(s[5:].strip())
                            if isinstance(cj, dict):
                                st_obj = cj.get('status') if isinstance(cj.get('status'), dict) else cj
                                return str(st_obj.get('state') or 'idle') in ('idle', 'sleeping')
                            break
        return False

    async def get_settings(self, request):
        inf = getattr(self, '_settings_inflight_fut', None)
        if inf is not None and not inf.done():
            data = await asyncio.shield(inf)
        else:
            fut = asyncio.get_running_loop().create_future()
            self._settings_inflight_fut = fut
            try:
                data = await self._full_settings()
                fut.set_result(data)
            except BaseException as exc:
                fut.set_exception(exc)
                raise
            finally:
                if getattr(self, '_settings_inflight_fut', None) is fut:
                    self._settings_inflight_fut = None
        raw = _COMPACT_JSON_ENC({'ok': True, **data}).encode('utf-8')
        etag = f'"as-{hashlib.sha1(raw).hexdigest()[:16]}"'
        hdrs = {**NO_STORE, 'ETag': etag}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=hdrs)

    async def get_chat_history(self, request):
        req_dev = str(request.query.get('device') or '').strip()[:80]
        lim = _int_or(request.query.get('limit'), 80, 1, 200)
        loop = asyncio.get_running_loop()
        (merged, _), ccfg = await asyncio.gather(
            loop.run_in_executor(None, load_hub_configs),
            loop.run_in_executor(None, read_json, CLIENT_CFG, {}),
        )
        sel_llm = str((merged.get('selected_module') or {}).get('LLM') or 'DeepSeekLLM')
        def_dev = str((ccfg.get('device_id') if isinstance(ccfg, dict) else '') or '').strip()[:80]
        pref_dev = req_dev or def_dev

        hub_base = self._hub_reload_url(merged).replace('/kiosk/internal/reload', '')
        devs_info = []
        picked_dev = pref_dev
        hub_models = None
        with contextlib.suppress(Exception):
            async with self.sess.get(
                f'{hub_base}/kiosk/internal/memory',
                headers={'X-TS-Internal-Reload': '1'},
                timeout=aiohttp.ClientTimeout(total=2.0, sock_connect=1.2),
            ) as rm:
                if rm.status == 200:
                    mj = json.loads((await read_resp_bounded(rm, 131072)).decode('utf-8'))
                    if isinstance(mj, dict) and isinstance(mj.get('devices'), list):
                        devs_info = [d for d in mj['devices'] if isinstance(d, dict) and d.get('device')]
        dev_names = [str(d['device']) for d in devs_info]
        if not picked_dev or (dev_names and picked_dev not in dev_names):
            picked_dev = next((n for n in dev_names if 'selftest' not in n), None) or (dev_names[0] if dev_names else (picked_dev or 'default'))

        if picked_dev:
            with contextlib.suppress(Exception):
                qs = urllib.parse.urlencode({'device': picked_dev, 'limit': str(lim)})
                async with self.sess.get(
                    f'{hub_base}/kiosk/chat/history?{qs}',
                    timeout=aiohttp.ClientTimeout(total=2.5, sock_connect=1.2),
                ) as rh:
                    if rh.status == 200:
                        hj = json.loads((await read_resp_bounded(rh, 524288)).decode('utf-8'))
                        if isinstance(hj, dict) and hj.get('ok') and isinstance(hj.get('models'), dict):
                            hub_models = hj['models']

        if hub_models is None:
            sq = await loop.run_in_executor(None, _sqlite_read_chat_history, HUB_DIR / 'data' / 'chat.db', picked_dev, lim)
            if sq.get('device'):
                picked_dev = sq['device']
            if sq.get('devices') and not dev_names:
                dev_names = sq['devices']
            hub_models = sq.get('models') or {}

        counts_by_m = {}
        dev_entry = next((d for d in devs_info if d.get('device') == picked_dev), None)
        if isinstance(dev_entry, dict) and isinstance(dev_entry.get('models'), list):
            for dm in dev_entry['models']:
                if isinstance(dm, dict) and dm.get('entry'):
                    counts_by_m[str(dm['entry'])] = _int_or(dm.get('count'), 0, 0, 999999)

        seen_m = []
        if sel_llm in hub_models:
            seen_m.append(sel_llm)
        for m_k in hub_models:
            if m_k not in seen_m:
                seen_m.append(m_k)
        models_list = [
            {
                'entry': m_k,
                'label': _model_entry_label(m_k),
                'count': counts_by_m.get(m_k, len(hub_models.get(m_k) or [])),
                'messages': hub_models.get(m_k) or [],
            }
            for m_k in seen_m
        ]
        return jok(
            device=picked_dev or 'default',
            devices=dev_names or ([picked_dev] if picked_dev else []),
            active_model=sel_llm,
            models=models_list,
        )

    async def clear_chat_history(self, request):
        d = await json_body(request, 16384)
        model = str(d.get('model') or '').strip()[:80]
        mem_only = bool(d.get('memory_only', False))
        loop = asyncio.get_running_loop()
        ccfg_h = await loop.run_in_executor(None, read_json, CLIENT_CFG, {})
        def_dev = str(d.get('device') or (ccfg_h.get('device_id') if isinstance(ccfg_h, dict) else '') or '').strip()[:80]
        if not def_dev:
            sq = await loop.run_in_executor(None, _sqlite_read_chat_history, HUB_DIR / 'data' / 'chat.db', '', 10)
            def_dev = str(sq.get('device') or 'default').strip()[:80] or 'default'

        db_p = HUB_DIR / 'data' / 'chat.db'
        if model:
            def _del_model():
                with self.cfg_lock:
                    return _sqlite_delete_chat(db_p, def_dev, model=model)
            deleted = await loop.run_in_executor(None, _del_model)
            with contextlib.suppress(Exception):
                await self._notify_hub_reload([], reset_device_llm=False)
            lbl = _model_entry_label(model)
            log.info('chat/clear single model=%s device=%s deleted=%d', model, def_dev, deleted)
            return jok(deleted=deleted, model=model, note=f'已清空「{lbl}」的 {deleted} 条对话记录')

        cleared = False
        deleted = 0
        with contextlib.suppress(Exception):
            async with self.sess.post(
                CLIENT_API + '/api/history/clear',
                json={'memory_only': mem_only},
                timeout=aiohttp.ClientTimeout(total=5, sock_connect=2),
            ) as r:
                if r.status == 200:
                    cleared = True
        if not cleared:
            merged_c, _ = await loop.run_in_executor(None, load_hub_configs)
            clr_u = self._hub_reload_url(merged_c).replace('/kiosk/internal/reload', '/kiosk/chat/clear')
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    clr_u,
                    json={'device': def_dev, 'memory_only': mem_only},
                    timeout=aiohttp.ClientTimeout(total=4, sock_connect=1.5),
                ) as rh:
                    rh_j = json.loads((await read_resp_bounded(rh, 32768)).decode('utf-8'))
                    if rh.status == 200 and isinstance(rh_j, dict) and rh_j.get('ok'):
                        cleared = True
                        deleted = int(rh_j.get('deleted') or 0)
        if not cleared:
            if db_p.is_file() and not db_p.is_symlink():
                def _del_all():
                    with self.cfg_lock:
                        return _sqlite_delete_chat(db_p, def_dev, memory_only=mem_only)
                deleted = await loop.run_in_executor(None, _del_all)
                cleared = True
        if not cleared:
            raise ApiError('连不上小智，过一会儿再试', 502)
        note_s = '长期记忆清空了，聊天记录还在' if mem_only else '聊天记录和长期记忆都清空了'
        log.info('chat/clear all device=%s memory_only=%s deleted=%d', def_dev, mem_only, deleted)
        return jok(deleted=deleted, note=note_s)

    async def save_settings_memory(self, request):
        d = await json_body(request, 32768)
        summary = d.get('summary')
        if not isinstance(summary, str):
            raise ApiError('记忆内容格式不对')
        if len(summary) > 5000:
            raise ApiError('长期记忆最多 5000 字')
        ccfg = await asyncio.get_running_loop().run_in_executor(None, read_json, CLIENT_CFG, {})
        def_dev = str((ccfg.get('device_id') if isinstance(ccfg, dict) else '') or 'default').strip() or 'default'
        device = str(d.get('device') or def_dev).strip()[:64] or def_dev
        raw_ver = d.get('version')
        expect_ver = int(raw_ver) if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else None

        merged, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)
        mem_u = self._hub_reload_url(merged).replace('/kiosk/internal/reload', '/kiosk/internal/memory')
        hub_handled = False
        try:
            async with self.sess.post(
                mem_u,
                json={'device': device, 'summary': summary, 'version': expect_ver},
                headers={'X-TS-Internal-Reload': '1'},
                timeout=aiohttp.ClientTimeout(total=4, sock_connect=1.5),
            ) as r:
                rj = json.loads((await read_resp_bounded(r, 65536)).decode('utf-8'))
                if r.status == 200 and rj.get('ok'):
                    hub_handled = True
                    mem_out = rj.get('memory') or {}
                elif r.status == 409:
                    raise ApiError(str(rj.get('error') or '编辑期间小智自动更新了记忆，请刷新后再修改'), 409)
                elif r.status >= 400:
                    raise ApiError(str(rj.get('error') or f'保存长期记忆失败（HTTP {r.status}）'), r.status)
        except ApiError:
            raise
        except Exception:
            hub_handled = False

        if not hub_handled:
            ok, mem_out = await asyncio.get_running_loop().run_in_executor(
                None, _sqlite_write_memory, HUB_DIR / 'data' / 'chat.db', device, summary, expect_ver
            )
            if not ok:
                raise ApiError('编辑期间记忆已被更新，请刷新查看最新内容后再改', 409)

        note_s = '长期记忆清空了' if not summary.strip() else '已保存，下次聊天就用上'
        log.info('settings/memory updated: device=%s len=%d', device, len(summary))
        return jok(note=note_s, memory={'device': device, **(mem_out if isinstance(mem_out, dict) else {})})

    async def save_settings_llm(self, request):
        d = await json_body(request, 65536)
        action = str(d.get('action') or '').strip()
        if action in ('call_learn_start', 'call_learn_stop'):
            raw_tgt = str(d.get('target') or '').strip()[:64]
            target = _resolve_call_entry(raw_tgt) if raw_tgt else ''
            if action == 'call_learn_start' and raw_tgt and not target:
                raise ApiError('不支持这个呼名目标模型')
            merged_l, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)
            try:
                async with self.sess.post(
                    self._hub_diag_url(merged_l),
                    json={'action': 'learn_start' if action == 'call_learn_start' else 'learn_stop', 'target': target or None},
                    headers={'X-TS-Internal-Reload': '1'},
                    timeout=aiohttp.ClientTimeout(total=4, sock_connect=1.5),
                ) as r:
                    rj = json.loads((await read_resp_bounded(r, 32768)).decode('utf-8'))
                    if r.status != 200 or not rj.get('ok'):
                        raise ApiError(str(rj.get('error') or f'呼名录入请求返回 HTTP {r.status}'), 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '小智'), 502)
            l_note = (
                '已开启 90 秒呼名语音试录：请直接唤醒大屏并说出你想用的模型别称（最多录 3 次，不会触发聊天回复）'
                if action == 'call_learn_start'
                else '已停止呼名语音试录'
            )
            return jok(note=l_note, call_learning=_normalize_call_learning(rj.get('call_learning')))


        if action == 'preview_prompt':
            merged_p, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)
            p_in = d.get('prompt')
            p_str = str(p_in if isinstance(p_in, str) else (merged_p.get('prompt') or ''))[:8000]
            try:
                async with self.sess.post(
                    self._hub_diag_url(merged_p),
                    json={'action': 'preview_prompt', 'prompt': p_str},
                    headers={'X-TS-Internal-Reload': '1'},
                    timeout=aiohttp.ClientTimeout(total=5, sock_connect=1.5),
                ) as r:
                    rj = json.loads((await read_resp_bounded(r, 131072)).decode('utf-8'))
                    if r.status == 200 and rj.get('ok'):
                        return jok(template=rj.get('template') or 'hub-base-prompt.txt',
                                   rendered=rj.get('rendered') or p_str,
                                   tools=rj.get('tools') or '')
            except Exception:
                pass
            return jok(template=str(merged_p.get('prompt_template') or 'hub-base-prompt.txt'), rendered=p_str, tools='')

        vid = str(d.get('vendor') or '').strip()
        keep_default = bool(d.get('keep_default', False))

        def _parse_opt_gen_params(obj: dict):
            p_temp = None
            if 'temperature' in obj:
                rt = str(obj.get('temperature') if obj.get('temperature') is not None else '').strip()
                if rt == '':
                    p_temp = ''
                else:
                    try:
                        p_temp = round(max(0.0, min(2.0, _finite_float(rt))), 2)
                    except (TypeError, ValueError, OverflowError):
                        raise ApiError('回复随机度 temperature 请填 0~2 之间的数字（或留空）')
            p_max = None
            if 'max_tokens' in obj:
                rm = str(obj.get('max_tokens') if obj.get('max_tokens') is not None else '').strip()
                if rm == '':
                    p_max = ''
                else:
                    try:
                        p_max = max(64, min(32768, int(_finite_float(rm))))
                    except (TypeError, ValueError, OverflowError):
                        raise ApiError('最大回复长度 max_tokens 请填 64~32768 之间的整数（或留空）')
            return p_temp, p_max

        vendor = VENDOR_BY_ID.get(vid)
        if vendor is None:
            raise ApiError('不支持这个大模型厂商')
        if vid == 'gemini' and not keep_default and not _gemini_enabled():
            raise ApiError('当前已按策略停用 Gemini 模型，请选用 DeepSeek 或 OpenAI / GPT 系列模型')
        base_url = check_safe_url(strip_chat_completions_suffix(d.get('base_url', '')), '大模型接口地址', allow_empty=False)
        model = str(d.get('model') or '').strip()
        if not model or len(model) > 120 or any(ch.isspace() for ch in model):
            raise ApiError('请填写正确的模型名称（不能含空格）')
        raw_key = check_no_ws_secret(d.get('api_key', ''), '大模型 API Key')
        opt_temp, opt_max_tok = _parse_opt_gen_params(d)

        extra_drafts = []
        raw_drafts = d.get('vendor_drafts')
        if isinstance(raw_drafts, dict):
            for d_vid, d_obj in list(raw_drafts.items())[:12]:
                if not isinstance(d_obj, dict) or d_vid == vid:
                    continue
                dv = VENDOR_BY_ID.get(str(d_vid).strip())
                if dv is None:
                    continue
                d_url_raw = strip_chat_completions_suffix(d_obj.get('base_url', ''))
                d_mod = str(d_obj.get('model') or '').strip()
                d_key = check_no_ws_secret(d_obj.get('api_key', ''), f'{dv["label"]} API Key')
                d_clr = bool(d_obj.get('clear_api_key', False))
                d_temp, d_max = _parse_opt_gen_params(d_obj)
                if not d_url_raw and not d_key and not d_clr and d_temp is None and d_max is None:
                    continue
                d_url = check_safe_url(d_url_raw, f'{dv["label"]} 接口地址', allow_empty=False)
                if not d_mod or len(d_mod) > 120 or any(ch.isspace() for ch in d_mod):
                    raise ApiError(f'请填写正确的 {dv["label"]} 模型名称（不能含空格）')
                extra_drafts.append((dv, d_url, d_mod, d_key, d_clr, d_temp, d_max))

        prompt = d.get('prompt')
        if prompt is not None:
            if not isinstance(prompt, str) or len(prompt) > 8000:
                raise ApiError('角色提示词最多 8000 字')

        ch_patch = None
        if isinstance(d.get('chat_history'), dict):
            ch_in = d['chat_history']
            ch_max = (_op_if_sent(ch_in, 'max_messages'), _int_or(ch_in.get('max_messages'), 30, 2, 100))
            ch_max_tok = _int_or(ch_in.get('max_tokens'), 8000, 1000, 64000) if 'max_tokens' in ch_in else None
            ch_disp_lim = _int_or(ch_in.get('display_limit'), 100, 20, 500) if 'display_limit' in ch_in else None
            ch_smin = _int_or(ch_in.get('summary_min'), 6, 4, 40) if 'summary_min' in ch_in else None
            ch_schars = _int_or(ch_in.get('summary_chars'), 500, 200, 3000) if 'summary_chars' in ch_in else None
            ch_sllm = None
            if 'summary_llm' in ch_in:
                raw_sl = str(ch_in.get('summary_llm') or '').strip()
                ch_sllm = _resolve_call_entry(raw_sl) if raw_sl else ''
                if ch_sllm == 'GeminiAPI' and not _gemini_enabled():
                    raise ApiError('当前已停用 Gemini 模型，记忆浓缩模型请留空或选用 GPT / DeepSeek')
            ch_patch = (bool(ch_in.get('enabled', True)), ch_max, bool(ch_in.get('summary', True)), ch_smin, ch_schars, ch_sllm, ch_max_tok, ch_disp_lim)

        cn_patch = None
        if isinstance(d.get('call_names'), dict):
            cn_in = d['call_names']
            cn_rep = str(cn_in.get('reply') or '').strip()[:40] or '我在'
            cn_models = _parse_call_models_input(cn_in['models']) if 'models' in cn_in else None
            cn_patch = (bool(cn_in.get('enabled', True)), cn_rep, cn_models)

        tut = d.get('tutor') if isinstance(d.get('tutor'), dict) else None
        tut_vals = None
        tut_cam_push = None
        if tut is not None:
            t_models = {k: str(tut.get(f) or '').strip()[:120]
                        for k, f in (('fast', 'fast_model'), ('deep', 'deep_model'), ('backup', 'backup_model')) if f in tut}
            if any(ch.isspace() for mv in t_models.values() for ch in mv):
                raise ApiError('讲题用的模型名称里不能有空格')
            mob_url = str(tut.get('mobile_entry_url') or '').strip()
            if mob_url:
                check_safe_url(mob_url, '手机拍题二维码入口网址', allow_empty=False)
            c_rot = None
            if 'cam_rotate' in tut and tut.get('cam_rotate') is not None:
                raw_rot = tut.get('cam_rotate')
                if isinstance(raw_rot, bool):
                    raise ApiError('摄像头旋转角度必须是 0 / 90 / 180 / 270')
                try:
                    rv = int(raw_rot) % 360
                except (TypeError, ValueError, OverflowError):
                    raise ApiError('摄像头旋转角度必须是 0 / 90 / 180 / 270')
                if rv not in (0, 90, 180, 270):
                    raise ApiError('摄像头旋转角度必须是 0 / 90 / 180 / 270')
                c_rot = rv
            c_zoom = None
            if 'cam_zoom' in tut and tut.get('cam_zoom') is not None:
                try:
                    zv = round(_finite_float(tut.get('cam_zoom')), 1)
                except (TypeError, ValueError, OverflowError):
                    raise ApiError('摄像头画面倍率必须是 1.0 / 1.5 / 2.0')
                if zv not in (1.0, 1.5, 2.0):
                    raise ApiError('摄像头画面倍率必须是 1.0 / 1.5 / 2.0')
                c_zoom = zv
            c_bri = bool(tut['cam_bright']) if 'cam_bright' in tut else None
            t_tmo = None
            raw_tmo = tut.get('llm_timeouts')
            if isinstance(raw_tmo, dict):
                t_img_fc = _int_or(raw_tmo.get('image_first_content_s'), 110, 20, 420)
                t_img_tot = max(t_img_fc + 10, _int_or(raw_tmo.get('image_http_total_s'), 240, 30, 600))
                t_chk_idle = _int_or(raw_tmo.get('chunk_idle_s'), 60, 10, 300)
                t_tmo = (t_img_fc, min(600, t_img_tot), t_chk_idle)
            tut_vals = (t_models, mob_url, c_rot, c_zoom, c_bri, t_tmo)

        reload_secs = ['LLM']
        cn_reply_changed = False

        def _write():
            nonlocal tut_cam_push, cn_reply_changed
            with self.cfg_lock:
                merged, _ = load_hub_configs()
                base_cfg = _load_yaml_file(HUB_DIR / 'config.yaml')
                base_llms = base_cfg.get('LLM') if isinstance(base_cfg, dict) and isinstance(base_cfg.get('LLM'), dict) else {}

                def _clear_llm_opt(entry_name: str, field: str) -> dict:
                    b_ent = base_llms.get(entry_name)
                    if isinstance(b_ent, dict) and b_ent.get(field) not in (None, ''):
                        return {'op': 'set', 'path': ['LLM', entry_name, field], 'value': ''}
                    return {'op': 'del', 'path': ['LLM', entry_name, field]}

                llms = merged.get('LLM') if isinstance(merged.get('LLM'), dict) else {}
                sel_m = merged.get('selected_module') if isinstance(merged.get('selected_module'), dict) else {}
                cur_intent = str(sel_m.get('Intent') or 'function_call')
                ops = []

                ent = llms.get(vendor['entry']) if isinstance(llms.get(vendor['entry']), dict) else {}
                existing_key = '' if is_placeholder_secret(ent.get('api_key')) else str(ent.get('api_key')).strip()
                final_key = '' if d.get('clear_api_key') else (raw_key or existing_key)
                if not final_key and vendor['id'] != 'custom' and not d.get('clear_api_key'):
                    raise ApiError(f'请先填写 {vendor["label"]} 的 API Key')
                if d.get('clear_api_key') and not keep_default and vendor['id'] != 'custom':
                    raise ApiError(f'当前默认模型 {vendor["label"]} 需要保留有效的 API Key')
                uf = 'url' if ('url' in ent and 'base_url' not in ent) else 'base_url'
                ops.extend([
                    {'op': 'set', 'path': ['LLM', vendor['entry'], 'type'], 'value': 'openai'},
                    {'op': 'set', 'path': ['LLM', vendor['entry'], uf], 'value': base_url},
                    {'op': 'set', 'path': ['LLM', vendor['entry'], 'model_name'], 'value': model},
                ])
                if opt_temp is not None:
                    ops.append(_clear_llm_opt(vendor['entry'], 'temperature') if opt_temp == '' else {'op': 'set', 'path': ['LLM', vendor['entry'], 'temperature'], 'value': opt_temp})
                if opt_max_tok is not None:
                    ops.append(_clear_llm_opt(vendor['entry'], 'max_tokens') if opt_max_tok == '' else {'op': 'set', 'path': ['LLM', vendor['entry'], 'max_tokens'], 'value': opt_max_tok})
                if raw_key or d.get('clear_api_key') or not ent:
                    ops.append({'op': 'set', 'path': ['LLM', vendor['entry'], 'api_key'], 'value': final_key})
                if not keep_default:
                    ops.append({'op': 'set', 'path': ['selected_module', 'LLM'], 'value': vendor['entry']})
                    if cur_intent == 'nointent':
                        saved_intent = str(((merged.get('admin') or {}).get('api_intent')) or 'function_call')
                        ops.append({'op': 'set', 'path': ['selected_module', 'Intent'], 'value': saved_intent})
                        reload_secs.append('Intent')

                for dv, d_url, d_mod, d_key, d_clr, d_temp, d_max in extra_drafts:
                    dent = llms.get(dv['entry']) if isinstance(llms.get(dv['entry']), dict) else {}
                    ex_k = '' if is_placeholder_secret(dent.get('api_key')) else str(dent.get('api_key')).strip()
                    fin_k = '' if d_clr else (d_key or ex_k)
                    duf = 'url' if ('url' in dent and 'base_url' not in dent) else 'base_url'
                    ops.extend([
                        {'op': 'set', 'path': ['LLM', dv['entry'], 'type'], 'value': 'openai'},
                        {'op': 'set', 'path': ['LLM', dv['entry'], duf], 'value': d_url},
                        {'op': 'set', 'path': ['LLM', dv['entry'], 'model_name'], 'value': d_mod},
                    ])
                    if d_temp is not None:
                        ops.append(_clear_llm_opt(dv['entry'], 'temperature') if d_temp == '' else {'op': 'set', 'path': ['LLM', dv['entry'], 'temperature'], 'value': d_temp})
                    if d_max is not None:
                        ops.append(_clear_llm_opt(dv['entry'], 'max_tokens') if d_max == '' else {'op': 'set', 'path': ['LLM', dv['entry'], 'max_tokens'], 'value': d_max})
                    if d_key or d_clr or not dent:
                        ops.append({'op': 'set', 'path': ['LLM', dv['entry'], 'api_key'], 'value': fin_k})

                if prompt is not None:
                    if prompt.strip():
                        ops.append({'op': 'set', 'path': ['prompt'], 'value': prompt})
                    else:
                        ops.append({'op': 'del', 'path': ['prompt']})
                if ch_patch is not None:
                    ops.extend([
                        {'op': 'set', 'path': ['chat_history', 'enabled'], 'value': ch_patch[0]},
                        {'op': ch_patch[1][0], 'path': ['chat_history', 'max_messages'], 'value': ch_patch[1][1]},
                        {'op': 'set', 'path': ['chat_history', 'summary'], 'value': ch_patch[2]},
                    ])
                    if ch_patch[3] is not None:
                        ops.append({'op': 'set', 'path': ['chat_history', 'summary_min'], 'value': ch_patch[3]})
                    if ch_patch[4] is not None:
                        ops.append({'op': 'set', 'path': ['chat_history', 'summary_chars'], 'value': ch_patch[4]})
                    if ch_patch[5] is not None:
                        if ch_patch[5]:
                            ops.append({'op': 'set', 'path': ['chat_history', 'summary_llm'], 'value': ch_patch[5]})
                        else:
                            ops.append({'op': 'del', 'path': ['chat_history', 'summary_llm']})
                    if ch_patch[6] is not None:
                        ops.append({'op': 'set', 'path': ['chat_history', 'max_tokens'], 'value': ch_patch[6]})
                    if ch_patch[7] is not None:
                        ops.append({'op': 'set', 'path': ['chat_history', 'display_limit'], 'value': ch_patch[7]})
                    reload_secs.append('chat_history')
                if cn_patch is not None:
                    prev_cn_rep = str(((merged.get('call_names') or {}).get('reply')) or '').strip()
                    if cn_patch[1] != prev_cn_rep:
                        cn_reply_changed = True
                    ops.extend([
                        {'op': 'set', 'path': ['call_names', 'enabled'], 'value': cn_patch[0]},
                        {'op': 'set', 'path': ['call_names', 'reply'], 'value': cn_patch[1]},
                    ])
                    if cn_patch[2] is not None:
                        if cn_patch[2]:
                            ops.append({'op': 'set', 'path': ['call_names', 'models'], 'value': cn_patch[2]})
                        else:
                            ops.append({'op': 'del', 'path': ['call_names', 'models']})
                    reload_secs.append('call_names')
                mutate_hub_yaml(_resolve_init_ops(ops, merged), self.cfg_lock)

                if not keep_default:
                    ag_p = HUB_DIR / 'data' / 'agent_sessions.json'
                    if ag_p.is_file():
                        ag_d = read_json(ag_p, {})
                        if isinstance(ag_d, dict) and ag_d.get('last_model'):
                            ag_d['last_model'] = {}
                            write_private_json(ag_p, ag_d)

                if tut_vals is not None:
                    t_models, mob_url, c_rot, c_zoom, c_bri, t_tmo = tut_vals
                    with state_file_lock(TUTOR_STATE / 'prefs.json'):
                        prefs = read_json(TUTOR_STATE / 'prefs.json', {})
                        if not isinstance(prefs, dict):
                            prefs = {}
                        tm = {k: str(v).strip() for k, v in prefs['tutor_models'].items() if v} if isinstance(prefs.get('tutor_models'), dict) else {}
                        follow = self._tutor_follow_models(merged)
                        for k, v in t_models.items():           # 没单独填过、也没动的不写，换小智的模型时讲题才会跟着换
                            if v != (tm.get(k) or follow[k]):
                                tm[k] = v
                        tm = {k: v for k, v in tm.items() if v}
                        if tm:
                            prefs['tutor_models'] = tm
                        else:
                            prefs.pop('tutor_models', None)
                        if mob_url:
                            prefs['mobile_entry_url'] = mob_url
                        elif 'mobile_entry_url' in tut:
                            prefs.pop('mobile_entry_url', None)
                        prev_cam = (prefs.get('cam_rotate'), prefs.get('cam_zoom'), prefs.get('cam_bright'))
                        if c_rot is not None:
                            prefs['cam_rotate'] = c_rot
                        if c_zoom is not None:
                            prefs['cam_zoom'] = c_zoom
                        if c_bri is not None:
                            prefs['cam_bright'] = c_bri
                        if t_tmo is not None:
                            t_img_fc, t_img_tot, t_chk_idle = t_tmo
                            lt = prefs.get('llm_timeouts')
                            if not isinstance(lt, dict):
                                lt = {}
                            lt['chunk_idle_s'] = t_chk_idle
                            lt_img = lt.get('image')
                            if not isinstance(lt_img, dict):
                                lt_img = {}
                            lt_img['first_content_s'] = t_img_fc
                            lt_img['first_token_s'] = min(300, t_img_fc)
                            lt_img['http_total_s'] = t_img_tot
                            lt_img['chunk_idle_s'] = t_chk_idle
                            lt_img['vision_bridge_s'] = t_img_fc
                            lt_img['ocr_fallback_s'] = max(t_img_fc, min(420, t_img_tot))
                            lt_img['chat_once_s'] = min(300, t_img_fc)
                            lt['image'] = lt_img
                            prefs['llm_timeouts'] = lt
                        next_cam = (prefs.get('cam_rotate'), prefs.get('cam_zoom'), prefs.get('cam_bright'))
                        if next_cam != prev_cam:
                            tut_cam_push = (c_rot, c_zoom, c_bri)
                        write_private_json(TUTOR_STATE / 'prefs.json', prefs)

        await asyncio.get_running_loop().run_in_executor(None, _write)
        if tut_cam_push is not None:
            tutor_live = (TUTOR_API != 'http://127.0.0.1:8096')
            if not tutor_live:
                with contextlib.suppress(Exception):
                    proc_t = await asyncio.create_subprocess_exec(
                        'systemctl', 'is-active', '--quiet', 'thinksmart-tutor.service',
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    tutor_live = (await asyncio.wait_for(proc_t.wait(), timeout=2.0)) == 0
            if tutor_live:
                p_rot, p_zoom, p_bri = tut_cam_push
                if p_rot is not None:
                    with contextlib.suppress(Exception):
                        async with self.sess.post(
                            TUTOR_API + '/api/tutor/camera/rotate',
                            json={'rotate': p_rot},
                            headers={'Origin': TUTOR_API},
                            timeout=aiohttp.ClientTimeout(total=1.5),
                        ) as cr:
                            await cr.read()
                ctrl_b = {}
                if p_zoom is not None:
                    ctrl_b['zoom'] = p_zoom
                if p_bri is not None:
                    ctrl_b['bright_boost'] = p_bri
                if ctrl_b:
                    with contextlib.suppress(Exception):
                        async with self.sess.post(
                            TUTOR_API + '/api/tutor/camera/ctrl',
                            json=ctrl_b,
                            headers={'Origin': TUTOR_API},
                            timeout=aiohttp.ClientTimeout(total=1.5),
                        ) as cr2:
                            await cr2.read()
        note = await self._notify_hub_reload(reload_secs, reset_device_llm=not keep_default)
        if cn_reply_changed:
            await self._clear_hub_tts_cache()
        if keep_default and vendor is not None:
            note = f'已保存「{vendor["label"]}」，小智用的模型没换'
        if await self._probe_client_idle():
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    CLIENT_API + '/api/model',
                    json={'kind': 'sync' if keep_default else 'default'},
                    timeout=aiohttp.ClientTimeout(total=2.5),
                ) as resp:
                    await resp.read()
        log.info('settings/llm updated: vendor=%s keep_default=%s', vendor['id'], keep_default)
        return jok(note=note, **(await self._full_settings()))

    async def save_settings_voice(self, request):
        d = await json_body(request, 65536)
        if str(d.get('action') or '').strip() == 'clear_tts_cache':
            await self._clear_hub_tts_cache()
            log.info('settings/voice clear_tts_cache')
            return jok(note='已清理唤醒词问候与呼名切换的旧语音缓存（下次唤醒将按当前音色重新生成）', **(await self._full_settings()))

        tts_in = d.get('tts') if isinstance(d.get('tts'), dict) else {}
        asr_in = d.get('asr') if isinstance(d.get('asr'), dict) else {}
        vad_in = d.get('vad') if isinstance(d.get('vad'), dict) else None
        wk_in = d.get('wakeup') if isinstance(d.get('wakeup'), dict) else None
        tts_sel = str(tts_in.get('selected') or 'EdgeTTS').strip()
        if tts_sel not in ('IndexStreamTTS', 'EdgeTTS', 'HuoshanDoubleStreamTTSV2', 'CosyVoiceSiliconflow', 'OpenAITTS'):
            raise ApiError('不支持这个语音合成方案')
        asr_sel = str(asr_in.get('selected') or 'SherpaXASR').strip()
        if asr_sel not in ('MacASR', 'SherpaXASR', 'DoubaoStreamASRV2'):
            raise ApiError('不支持这个语音识别方案')
        if asr_sel == 'SherpaXASR' and await asyncio.to_thread(self._sherpa_missing, asr_in.get('sherpa') if isinstance(asr_in.get('sherpa'), dict) else {}):
            raise ApiError('这台大屏上还没有离线识别模型，先用另外两种识别方式')
        # 后台页面上已经没有火山、硅基的卡片：本来就在用它们的设备存别的设置时，原来的参数一样不动
        tts_kept = {'HuoshanDoubleStreamTTSV2': 'huoshan', 'CosyVoiceSiliconflow': 'siliconflow'}.get(tts_sel, '')
        if tts_kept and isinstance(tts_in.get(tts_kept), dict):
            tts_kept = ''

        ops = [
            {'op': 'set', 'path': ['selected_module', 'TTS'], 'value': tts_sel},
            {'op': 'set', 'path': ['selected_module', 'ASR'], 'value': asr_sel},
        ]
        reload_secs = ['TTS', 'ASR']

        if 'prebuffer_count' in tts_in:
            try:
                prebuf = max(0, min(60, int(tts_in.get('prebuffer_count') if tts_in.get('prebuffer_count') is not None else 30)))
            except (TypeError, ValueError):
                prebuf = 30
            ops.append({'op': 'set', 'path': ['tts_audio_prebuffer_count'], 'value': prebuf})
            reload_secs.append('tts_audio_prebuffer_count')
        if 'send_delay_ms' in tts_in and tts_in.get('send_delay_ms') is not None:
            s_dly = _int_or(tts_in.get('send_delay_ms'), 0, 0, 120)
            ops.append({'op': 'set', 'path': ['tts_audio_send_delay'], 'value': s_dly})
            reload_secs.append('tts_audio_send_delay')
        if 'timeout' in tts_in:
            try:
                t_tout = max(5, min(60, int(tts_in.get('timeout') or 15)))
            except (TypeError, ValueError):
                t_tout = 15
            ops.append({'op': 'set', 'path': ['tts_timeout'], 'value': t_tout})

        # Validate TTS inputs (active mode required; other filled modes also saved so multi-tab edits never drop)
        sync_study_tts = None
        ic = tts_in.get('index_stream') if isinstance(tts_in.get('index_stream'), dict) else {}
        if tts_sel == 'IndexStreamTTS' or str(ic.get('api_url') or '').strip():
            api_url = check_safe_url(ic.get('api_url', ''), '流式克隆 TTS 地址', allow_empty=False)
            voice = str(ic.get('voice') or 'xiaohe').strip()[:64] or 'xiaohe'
            ops.extend([
                {'op': 'set', 'path': ['TTS', 'IndexStreamTTS', 'type'], 'value': 'index_stream'},
                {'op': 'set', 'path': ['TTS', 'IndexStreamTTS', 'api_url'], 'value': api_url},
                {'op': 'set', 'path': ['TTS', 'IndexStreamTTS', 'voice'], 'value': voice},
                {'op': 'set', 'path': ['TTS', 'IndexStreamTTS', 'audio_format'], 'value': 'pcm'},
                {'op': 'set', 'path': ['TTS', 'IndexStreamTTS', 'output_dir'], 'value': 'tmp/'},
            ])
            if tts_sel == 'IndexStreamTTS' and d.get('sync_tts_to_study'):
                sync_study_tts = (api_url, voice)

        ec = tts_in.get('edge') if isinstance(tts_in.get('edge'), dict) else {}
        if tts_sel == 'EdgeTTS' or str(ec.get('voice') or '').strip() or 'rate' in ec or 'pitch' in ec or 'volume' in ec:
            ev = str(ec.get('voice') or 'zh-CN-XiaoxiaoNeural').strip()
            if not edge_voice_ok(ev):
                if tts_sel == 'EdgeTTS':
                    raise ApiError('请选择支持的 EdgeTTS 音色')
            else:
                ops.extend([
                    {'op': 'set', 'path': ['TTS', 'EdgeTTS', 'type'], 'value': 'edge'},
                    {'op': 'set', 'path': ['TTS', 'EdgeTTS', 'voice'], 'value': ev},
                    {'op': 'set', 'path': ['TTS', 'EdgeTTS', 'output_dir'], 'value': 'tmp/'},
                ])
                if 'rate' in ec:
                    ops.append({'op': 'set', 'path': ['TTS', 'EdgeTTS', 'rate'], 'value': _int_or(ec.get('rate'), 0, -50, 50)})
                if 'pitch' in ec:
                    ops.append({'op': 'set', 'path': ['TTS', 'EdgeTTS', 'pitch'], 'value': _int_or(ec.get('pitch'), 0, -50, 50)})
                if 'volume' in ec:
                    ops.append({'op': 'set', 'path': ['TTS', 'EdgeTTS', 'volume'], 'value': f"{_int_or(ec.get('volume'), 50, -50, 100):+d}"})
                if tts_sel == 'EdgeTTS' and d.get('sync_tts_to_study'):
                    sync_study_tts = ('', ev)

        hc = tts_in.get('huoshan') if isinstance(tts_in.get('huoshan'), dict) else {}
        if (tts_sel == 'HuoshanDoubleStreamTTSV2' and not tts_kept) or str(hc.get('appid') or '').strip() or str(hc.get('access_token') or '').strip() or hc.get('clear_access_token'):
            ws_url = check_safe_url(hc.get('ws_url') or 'wss://openspeech.bytedance.com/api/v3/tts/bidirection',
                                    '火山 WebSocket 地址', allow_empty=False, schemes=('ws', 'wss'))
            appid = str(hc.get('appid') or '').strip()[:64]
            speaker = str(hc.get('speaker') or 'zh_female_wanwanxiaohe_moon_bigtts').strip()[:96]
            res_id = str(hc.get('resource_id') or 'seed-tts-2.0').strip()[:64]
            tok = check_no_ws_secret(hc.get('access_token', ''), '火山 Access Token')
            if tts_sel == 'HuoshanDoubleStreamTTSV2' and not appid:
                raise ApiError('请填写火山 TTS 的 AppID')
            if appid or tok or hc.get('clear_access_token'):
                ops.extend([
                    {'op': 'set', 'path': ['TTS', 'HuoshanDoubleStreamTTSV2', 'type'], 'value': 'huoshan_double_stream'},
                    {'op': 'set', 'path': ['TTS', 'HuoshanDoubleStreamTTSV2', 'ws_url'], 'value': ws_url},
                    {'op': 'set', 'path': ['TTS', 'HuoshanDoubleStreamTTSV2', 'appid'], 'value': appid},
                    {'op': 'set', 'path': ['TTS', 'HuoshanDoubleStreamTTSV2', 'speaker'], 'value': speaker},
                    {'op': 'set', 'path': ['TTS', 'HuoshanDoubleStreamTTSV2', 'resource_id'], 'value': res_id},
                ])
                if 'speech_rate' in hc:
                    ops.append({'op': 'set', 'path': ['TTS', 'HuoshanDoubleStreamTTSV2', 'audio_params', 'speech_rate'], 'value': _int_or(hc.get('speech_rate'), 0, -50, 100)})
                if 'loudness_rate' in hc:
                    ops.append({'op': 'set', 'path': ['TTS', 'HuoshanDoubleStreamTTSV2', 'audio_params', 'loudness_rate'], 'value': _int_or(hc.get('loudness_rate'), 0, -50, 100)})
                if tok or hc.get('clear_access_token'):
                    ops.append({'op': 'set', 'path': ['TTS', 'HuoshanDoubleStreamTTSV2', 'access_token'], 'value': '' if hc.get('clear_access_token') else tok})

        sc = tts_in.get('siliconflow') if isinstance(tts_in.get('siliconflow'), dict) else {}
        if (tts_sel == 'CosyVoiceSiliconflow' and not tts_kept) or str(sc.get('access_token') or '').strip() or sc.get('clear_access_token'):
            mod = str(sc.get('model') or 'FunAudioLLM/CosyVoice2-0.5B').strip()[:120]
            voi = str(sc.get('voice') or 'FunAudioLLM/CosyVoice2-0.5B:alex').strip()[:120]
            tok = check_no_ws_secret(sc.get('access_token', ''), '硅基流动 API Key')
            ops.extend([
                {'op': 'set', 'path': ['TTS', 'CosyVoiceSiliconflow', 'type'], 'value': 'siliconflow'},
                {'op': 'set', 'path': ['TTS', 'CosyVoiceSiliconflow', 'model'], 'value': mod},
                {'op': 'set', 'path': ['TTS', 'CosyVoiceSiliconflow', 'voice'], 'value': voi},
            ])
            if tok or sc.get('clear_access_token'):
                ops.append({'op': 'set', 'path': ['TTS', 'CosyVoiceSiliconflow', 'access_token'], 'value': '' if sc.get('clear_access_token') else tok})

        oc = tts_in.get('openai_tts') if isinstance(tts_in.get('openai_tts'), dict) else {}
        oa_url_raw = str(oc.get('api_url') or '').strip()
        oa_ak_raw = str(oc.get('api_key') or '').strip()
        if tts_sel == 'OpenAITTS' or oa_ak_raw or oc.get('clear_api_key') or (oa_url_raw and oa_url_raw != 'https://api.openai.com/v1/audio/speech'):
            a_url = check_safe_url(oa_url_raw or 'https://api.openai.com/v1/audio/speech', 'OpenAI TTS 地址')
            mod = str(oc.get('model') or 'tts-1').strip()[:80]
            voi = str(oc.get('voice') or 'alloy').strip()[:80]
            fmt = str(oc.get('format') or '').strip().lower()
            try:
                spd = round(max(0.5, min(2.0, _finite_float(oc.get('speed') if oc.get('speed') is not None else 1.0))), 2)
            except (TypeError, ValueError, OverflowError):
                spd = 1.0
            ak = check_no_ws_secret(oa_ak_raw, 'OpenAI TTS API Key')
            ops.extend([
                {'op': 'set', 'path': ['TTS', 'OpenAITTS', 'type'], 'value': 'openai'},
                {'op': 'set', 'path': ['TTS', 'OpenAITTS', 'api_url'], 'value': a_url},
                {'op': 'set', 'path': ['TTS', 'OpenAITTS', 'model'], 'value': mod},
                {'op': 'set', 'path': ['TTS', 'OpenAITTS', 'voice'], 'value': voi},
                {'op': 'set', 'path': ['TTS', 'OpenAITTS', 'speed'], 'value': spd},
                {'op': 'set', 'path': ['TTS', 'OpenAITTS', 'output_dir'], 'value': 'tmp/'},
            ])
            if fmt in ('pcm', 'wav', 'mp3'):
                ops.append({'op': 'set', 'path': ['TTS', 'OpenAITTS', 'format'], 'value': fmt})
            if ak or oc.get('clear_api_key'):
                ops.append({'op': 'set', 'path': ['TTS', 'OpenAITTS', 'api_key'], 'value': '' if oc.get('clear_api_key') else ak})

        # Validate ASR inputs
        mc = asr_in.get('mac') if isinstance(asr_in.get('mac'), dict) else {}
        if asr_sel == 'MacASR' or str(mc.get('base_url') or '').strip():
            b_url = normalize_mac_asr_url(mc.get('base_url', ''))
            m_name = str(mc.get('model_name') or 'Qwen3-ASR-1.7B').strip()[:80]
            lang = str(mc.get('language') or 'zh').strip()[:16]
            prm = str(mc.get('prompt') or '')[:500]
            try:
                m_tout = max(2, min(30, int(_finite_float(mc.get('timeout') if mc.get('timeout') is not None else 8))))
            except (TypeError, ValueError, OverflowError):
                m_tout = 8
            try:
                m_ctout = round(max(0.5, min(10.0, _finite_float(mc.get('connect_timeout') if mc.get('connect_timeout') is not None else 1.5))), 1)
            except (TypeError, ValueError, OverflowError):
                m_ctout = 1.5
            try:
                m_ret = max(0, min(3, int(mc.get('retries') if mc.get('retries') is not None and not isinstance(mc.get('retries'), bool) else 1)))
            except (TypeError, ValueError, OverflowError):
                m_ret = 1
            ak = check_no_ws_secret(mc.get('api_key', ''), '语音识别 API Key')
            ops.extend([
                {'op': 'set', 'path': ['ASR', 'MacASR', 'type'], 'value': 'openai'},
                {'op': 'set', 'path': ['ASR', 'MacASR', 'base_url'], 'value': b_url},
                {'op': 'set', 'path': ['ASR', 'MacASR', 'model_name'], 'value': m_name},
                {'op': 'set', 'path': ['ASR', 'MacASR', 'language'], 'value': lang},
                {'op': 'set', 'path': ['ASR', 'MacASR', 'prompt'], 'value': prm},
                {'op': _op_if_sent(mc, 'timeout'), 'path': ['ASR', 'MacASR', 'timeout'], 'value': m_tout},
                {'op': _op_if_sent(mc, 'connect_timeout'), 'path': ['ASR', 'MacASR', 'connect_timeout'], 'value': m_ctout},
                {'op': _op_if_sent(mc, 'retries'), 'path': ['ASR', 'MacASR', 'retries'], 'value': m_ret},
                {'op': 'set', 'path': ['ASR', 'MacASR', 'output_dir'], 'value': 'tmp/'},
            ])
            if 'use_proxy' in mc:
                ops.append({'op': 'set', 'path': ['ASR', 'MacASR', 'use_proxy'], 'value': bool(mc.get('use_proxy'))})
            if ak or mc.get('clear_api_key'):
                ops.append({'op': 'set', 'path': ['ASR', 'MacASR', 'api_key'], 'value': '' if mc.get('clear_api_key') else ak})

        shc = asr_in.get('sherpa') if isinstance(asr_in.get('sherpa'), dict) else {}
        if asr_sel == 'SherpaXASR' or 'num_threads' in shc or 'model_dir' in shc or 'segment_pause_ms' in shc or 'hotwords_score' in shc:
            nth = _int_or(shc.get('num_threads'), 2, 1, 4)
            ops.extend([
                {'op': 'set', 'path': ['ASR', 'SherpaXASR', 'type'], 'value': 'sherpa_onnx_local'},
                {'op': _op_if_sent(shc, 'num_threads'), 'path': ['ASR', 'SherpaXASR', 'num_threads'], 'value': nth},
                {'op': 'set', 'path': ['ASR', 'SherpaXASR', 'output_dir'], 'value': 'tmp/'},
            ])
            if 'segment_pause_ms' in shc:
                ops.append({'op': 'set', 'path': ['ASR', 'SherpaXASR', 'segment_pause_ms'], 'value': _int_or(shc.get('segment_pause_ms'), 0, 0, 3000)})
            if 'hotwords_score' in shc and shc.get('hotwords_score') not in (None, ''):
                try:
                    hws = round(max(1.0, min(5.0, _finite_float(shc['hotwords_score']))), 1)
                except (TypeError, ValueError, OverflowError):
                    hws = 1.5
                ops.append({'op': 'set', 'path': ['ASR', 'SherpaXASR', 'hotwords_score'], 'value': hws})
            if shc.get('model_dir'):
                mdir = str(shc.get('model_dir') or '').strip()
                mmeta = SHERPA_MODEL_BY_DIR.get(mdir)
                if mmeta:
                    ops.extend([
                        {'op': 'set', 'path': ['ASR', 'SherpaXASR', 'model_dir'], 'value': mdir},
                        {'op': 'set', 'path': ['ASR', 'SherpaXASR', 'model_type'], 'value': mmeta['type']},
                    ])

        dc = asr_in.get('doubao') if isinstance(asr_in.get('doubao'), dict) else {}
        if asr_sel == 'DoubaoStreamASRV2' or str(dc.get('appid') or '').strip() or str(dc.get('api_key') or '').strip() or str(dc.get('access_token') or '').strip() or dc.get('clear_api_key') or dc.get('clear_access_token'):
            auth_mode = str(dc.get('auth_mode') or 'appid').strip()
            appid = str(dc.get('appid') or '').strip()[:64]
            res_id = str(dc.get('resource_id') or 'volc.seedasr.sauc.duration').strip()[:64]
            tok = check_no_ws_secret(dc.get('access_token', ''), '豆包 ASR Access Token')
            ak = check_no_ws_secret(dc.get('api_key', ''), '豆包 ASR API Key')
            ops.extend([
                {'op': 'set', 'path': ['ASR', 'DoubaoStreamASRV2', 'type'], 'value': 'doubao_stream'},
                {'op': 'set', 'path': ['ASR', 'DoubaoStreamASRV2', 'resource_id'], 'value': res_id},
            ])
            if 'enable_multilingual' in dc:
                ops.append({'op': 'set', 'path': ['ASR', 'DoubaoStreamASRV2', 'enable_multilingual'], 'value': bool(dc.get('enable_multilingual'))})
            if auth_mode == 'api_key':
                ops.append({'op': 'set', 'path': ['ASR', 'DoubaoStreamASRV2', 'appid'], 'value': ''})
                if ak or dc.get('clear_api_key'):
                    ops.append({'op': 'set', 'path': ['ASR', 'DoubaoStreamASRV2', 'api_key'], 'value': '' if dc.get('clear_api_key') else ak})
                if dc.get('clear_access_token'):
                    ops.append({'op': 'set', 'path': ['ASR', 'DoubaoStreamASRV2', 'access_token'], 'value': ''})
            else:
                if asr_sel == 'DoubaoStreamASRV2' and not appid:
                    raise ApiError('先填豆包的 AppID，或者改用 API Key 方式')
                if appid:
                    ops.append({'op': 'set', 'path': ['ASR', 'DoubaoStreamASRV2', 'appid'], 'value': appid})
                if tok or dc.get('clear_access_token'):
                    ops.append({'op': 'set', 'path': ['ASR', 'DoubaoStreamASRV2', 'access_token'], 'value': '' if dc.get('clear_access_token') else tok})
                ops.append({'op': 'set', 'path': ['ASR', 'DoubaoStreamASRV2', 'api_key'], 'value': ''})

        sess_in = d.get('session') if isinstance(d.get('session'), dict) else None
        if sess_in is not None:
            if 'no_voice_close_sec' in sess_in:
                nv_s = _int_or(sess_in.get('no_voice_close_sec'), 120, 30, 600)
                ops.append({'op': 'set', 'path': ['close_connection_no_voice_time'], 'value': nv_s})
            if 'end_prompt_enabled' in sess_in or 'end_prompt_reply' in sess_in or 'end_prompt_prompt' in sess_in:
                ep_en = bool(sess_in.get('end_prompt_enabled', True))
                ep_rp = str(sess_in.get('end_prompt_reply') if sess_in.get('end_prompt_reply') is not None else '好一会儿没听到你说话，我先休息啦，有事再叫我。').strip()[:120]
                ops.extend([
                    {'op': 'set', 'path': ['end_prompt', 'enable'], 'value': ep_en},
                    {'op': 'set', 'path': ['end_prompt', 'reply'], 'value': ep_rp},
                ])
                if 'end_prompt_prompt' in sess_in:
                    ep_pr = str(sess_in.get('end_prompt_prompt') or '').strip()[:200] or '请你以“时间过得真快”为开头，用富有感情、依依不舍的话来结束这场对话吧！'
                    ops.append({'op': 'set', 'path': ['end_prompt', 'prompt'], 'value': ep_pr})
            if 'exit_commands' in sess_in:
                raw_ex_c = sess_in.get('exit_commands')
                if isinstance(raw_ex_c, list):
                    ex_list = [str(x).strip()[:20] for x in raw_ex_c[:20] if str(x).strip()]
                else:
                    ex_list = [x.strip()[:20] for x in re.split(r'[;；,，、\r\n]+', str(raw_ex_c or '')) if x.strip()][:20]
                ops.append({'op': 'set', 'path': ['exit_commands'], 'value': ex_list or ['退出', '关闭']})
            if 'enable_greeting' in sess_in:
                ops.append({'op': 'set', 'path': ['enable_greeting'], 'value': bool(sess_in.get('enable_greeting', True))})
            if 'wakeup_cache' in sess_in:
                ops.append({'op': 'set', 'path': ['enable_wakeup_words_response_cache'], 'value': bool(sess_in.get('wakeup_cache', True))})
            if 'stop_tts_notify' in sess_in:
                ops.append({'op': 'set', 'path': ['enable_stop_tts_notify'], 'value': bool(sess_in.get('stop_tts_notify', False))})
            if 'websocket_ping' in sess_in:
                ops.append({'op': 'set', 'path': ['enable_websocket_ping'], 'value': bool(sess_in.get('websocket_ping', False))})
            if 'delete_audio' in sess_in:
                ops.append({'op': 'set', 'path': ['delete_audio'], 'value': bool(sess_in.get('delete_audio', True))})
            if 'system_error_response' in sess_in:
                err_rp = str(sess_in.get('system_error_response') or '').strip()[:120] or '现在有点忙，我们稍后再试吧。'
                ops.append({'op': 'set', 'path': ['system_error_response'], 'value': err_rp})

        if 'hotwords' in asr_in:
            hw_list = _parse_hotwords_input(asr_in.get('hotwords'))
            ops.append({'op': 'set', 'path': ['asr_hotwords'], 'value': hw_list})
            reload_secs.append('asr_hotwords')

        if 'corrections' in asr_in:
            corr_map = _parse_corrections_input(asr_in.get('corrections'))
            ops.append({'op': 'set', 'path': ['asr_corrections'], 'value': corr_map})

        if vad_in is not None:
            ops.append({'op': 'set', 'path': ['VAD', 'SileroVAD', 'type'], 'value': 'silero'})
            if 'silence_ms' in vad_in:
                raw_sil = vad_in.get('silence_ms')
                if isinstance(raw_sil, bool):
                    raise ApiError('停顿断句时长必须是 200~5000 毫秒之间的整数')
                try:
                    vms = max(200, min(5000, int(raw_sil if raw_sil not in (None, '') else 800)))
                except (TypeError, ValueError, OverflowError):
                    raise ApiError('停顿断句时长必须是 200~5000 毫秒之间的整数')
                ops.append({'op': 'set', 'path': ['VAD', 'SileroVAD', 'min_silence_duration_ms'], 'value': vms})
            if 'threshold' in vad_in and vad_in.get('threshold') not in (None, ''):
                try:
                    vthr = round(max(0.10, min(0.90, _finite_float(vad_in.get('threshold')))), 2)
                except (TypeError, ValueError, OverflowError):
                    vthr = 0.50
                ops.append({'op': 'set', 'path': ['VAD', 'SileroVAD', 'threshold'], 'value': vthr})
            if 'threshold_low' in vad_in and vad_in.get('threshold_low') not in (None, ''):
                try:
                    vlow = round(max(0.05, min(0.80, _finite_float(vad_in.get('threshold_low')))), 2)
                except (TypeError, ValueError, OverflowError):
                    vlow = 0.30
                ops.append({'op': 'set', 'path': ['VAD', 'SileroVAD', 'threshold_low'], 'value': vlow})
            reload_secs.append('VAD')

        wk_patch = None
        if wk_in is not None:
            raw_ww = wk_in.get('wake_words')
            if isinstance(raw_ww, list):
                existing_cc = read_json(CLIENT_CFG, {})
                existing_ww = set(existing_cc.get('wake_words') or []) if isinstance(existing_cc, dict) else set()
                existing_cw = set(existing_cc.get('custom_wake_words') or []) if isinstance(existing_cc, dict) else set()
                mw_raw, mw_lbl = _muse_reserved_label(existing_cc if isinstance(existing_cc, dict) else {})
                clean_ww = []
                for item in raw_ww[:10]:
                    s = item.strip() if isinstance(item, str) else ''
                    valid_custom = _ts_wk is not None and _ts_wk.is_valid_raw_keyword(s)[0]
                    lbl_s = _ts_wk.label_of(s) if _ts_wk is not None else (s.split('@', 1)[1].strip() if '@' in s else s)
                    if s == mw_raw or (lbl_s and lbl_s == mw_lbl):
                        raise ApiError(f'「{mw_lbl}」是 Muse 专属第二唤醒词，请直接在「Muse 云电脑」中启用', 400)
                    if not s or (s not in WAKE_PRESET_MAP and s not in existing_ww and s not in existing_cw and not valid_custom):
                        raise ApiError('唤醒词格式无效或不在列表中')
                    if s not in clean_ww:
                        clean_ww.append(s)
                if not clean_ww:
                    raise ApiError('请至少保留一个唤醒词')
                max_act = _ts_wk.MAX_ACTIVE_WAKE_WORDS if _ts_wk is not None else 2
                if len(clean_ww) > max_act:
                    raise ApiError(f'最多同时启用 {max_act} 个唤醒词，请先取消一个')
            else:
                clean_ww = None
            raw_kg, raw_fs = wk_in.get('kws_gain_db'), wk_in.get('follow_up_seconds')
            if isinstance(raw_kg, bool) or isinstance(raw_fs, bool):
                raise ApiError('唤醒灵敏度或免唤醒续听时长格式不对')
            wk_patch = {}
            try:
                if wk_in.get('kws_threshold') is not None:
                    wk_patch['kws_threshold'] = round(max(0.10, min(0.60, _finite_float(wk_in['kws_threshold']))), 2)
                if raw_kg is not None:
                    wk_patch['kws_gain_db'] = max(0, min(24, int(raw_kg)))
                if raw_fs is not None:
                    wk_patch['follow_up_seconds'] = max(0, min(30, int(raw_fs)))
            except (TypeError, ValueError, OverflowError):
                raise ApiError('唤醒灵敏度或免唤醒续听时长格式不对')
            if 'kws_score' in wk_in and wk_in.get('kws_score') not in (None, ''):
                try:
                    wk_patch['kws_score'] = round(max(1.0, min(4.0, _finite_float(wk_in.get('kws_score')))), 1)
                except (TypeError, ValueError, OverflowError):
                    raise ApiError('唤醒词得分加权格式不对')
            if 'kws_paths' in wk_in and wk_in.get('kws_paths') not in (None, ''):
                wk_patch['kws_paths'] = _int_or(wk_in.get('kws_paths'), 8, 4, 16)
            if 'wake_verify' in wk_in:
                wk_patch['wake_verify'] = 'hub' if (wk_in.get('wake_verify') in ('hub', True, 1, '1')) else ''
            if isinstance(wk_in.get('wake_local_verify'), bool):
                wk_patch['wake_local_verify'] = wk_in['wake_local_verify']
            if 'wake_sound' in wk_in and wk_in.get('wake_sound') not in (None, ''):
                ws_val = str(wk_in.get('wake_sound')).strip()
                if ws_val not in WAKE_SOUND_IDS:
                    raise ApiError('不支持这个唤醒提示音')
                wk_patch['wake_sound'] = ws_val
            if clean_ww is not None:
                wk_patch['wake_words'] = clean_ww
                # 同步机身唤醒词中文词面到小智 wakeup_words，使静默唤醒与秒级预缓存应答对「小爱同学」「你好豆包」等真正生效
                ww_sync = []
                for w_item in clean_ww:
                    lbl = re.sub(r'[^\w\u4e00-\u9fff]+', '', w_item.split('@', 1)[1]) if '@' in w_item else ''
                    if lbl and lbl not in ww_sync:
                        ww_sync.append(lbl)
                for keep_w in ('你好小智', '小爱同学', '你好豆包', '小麦小麦', '小麦同学', '嘿你好呀'):
                    if keep_w not in ww_sync:
                        ww_sync.append(keep_w)
                ops.append({'op': 'set', 'path': ['wakeup_words'], 'value': ww_sync[:12]})

        study_num_payload = None
        wk_changed = False
        tts_cache_stale = False

        def _write():
            nonlocal study_num_payload, wk_changed, tts_cache_stale
            with self.cfg_lock:
                merged, _ = load_hub_configs()
                ttss = merged.get('TTS') if isinstance(merged.get('TTS'), dict) else {}
                asrs = merged.get('ASR') if isinstance(merged.get('ASR'), dict) else {}
                prev_tts_sel = str((merged.get('selected_module') or {}).get('TTS') or '')
                prev_tts_ent = json.dumps(ttss.get(prev_tts_sel) or {}, sort_keys=True, ensure_ascii=False)
                if tts_kept:
                    if prev_tts_sel != tts_sel:
                        raise ApiError('换成这种声音要先填它的密钥')
                elif tts_sel == 'HuoshanDoubleStreamTTSV2':
                    cur_tok = (ttss.get('HuoshanDoubleStreamTTSV2') or {}).get('access_token')
                    if ((tts_in.get('huoshan') or {}).get('clear_access_token') or is_placeholder_secret(cur_tok)) and not (tts_in.get('huoshan') or {}).get('access_token'):
                        raise ApiError('请填写火山 TTS 的 Access Token')
                elif tts_sel == 'CosyVoiceSiliconflow':
                    cur_tok = (ttss.get('CosyVoiceSiliconflow') or {}).get('access_token')
                    if ((tts_in.get('siliconflow') or {}).get('clear_access_token') or is_placeholder_secret(cur_tok)) and not (tts_in.get('siliconflow') or {}).get('access_token'):
                        raise ApiError('请填写硅基流动的 API Key')
                oa_in_d = tts_in.get('openai_tts') if isinstance(tts_in.get('openai_tts'), dict) else {}
                oa_u_eff = str(oa_in_d.get('api_url') or clean_text_val((ttss.get('OpenAITTS') or {}).get('api_url')) or 'https://api.openai.com/v1/audio/speech')
                cur_oa_tok = (ttss.get('OpenAITTS') or {}).get('api_key')
                if tts_sel == 'OpenAITTS' and 'api.openai.com' in oa_u_eff.lower():
                    if (oa_in_d.get('clear_api_key') or is_placeholder_secret(cur_oa_tok)) and not oa_in_d.get('api_key'):
                        raise ApiError('使用 OpenAI 官方 TTS 接口时请填写 API Key')
                elif (tts_sel == 'OpenAITTS' or oa_url_raw) and 'api.openai.com' not in oa_u_eff.lower():
                    if is_placeholder_secret(cur_oa_tok) and not oa_in_d.get('api_key') and not oa_in_d.get('clear_api_key'):
                        ops.append({'op': 'set', 'path': ['TTS', 'OpenAITTS', 'api_key'], 'value': 'local'})
                if asr_sel == 'DoubaoStreamASRV2':
                    dc = asr_in.get('doubao') if isinstance(asr_in.get('doubao'), dict) else {}
                    db_cur = asrs.get('DoubaoStreamASRV2') if isinstance(asrs.get('DoubaoStreamASRV2'), dict) else {}
                    if str(dc.get('auth_mode') or 'appid').strip() == 'api_key':
                        if (dc.get('clear_api_key') or is_placeholder_secret(db_cur.get('api_key'))) and not dc.get('api_key'):
                            raise ApiError('请填写豆包语音识别的 API Key')
                    else:
                        if (dc.get('clear_access_token') or is_placeholder_secret(db_cur.get('access_token'))) and not dc.get('access_token'):
                            raise ApiError('请填写豆包语音识别的 Access Token')
                mutate_hub_yaml(_resolve_init_ops(ops, merged), self.cfg_lock)
                merged_after, _ = load_hub_configs()
                next_tts_ent = json.dumps(((merged_after.get('TTS') or {}).get(tts_sel)) or {}, sort_keys=True, ensure_ascii=False)
                if tts_sel != prev_tts_sel or next_tts_ent != prev_tts_ent:
                    tts_cache_stale = True
                if sync_study_tts is not None:
                    with state_file_lock(STUDY_STATE / 'config.json'):
                        scfg = read_json(STUDY_STATE / 'config.json', {})
                        if not isinstance(scfg, dict):
                            scfg = {}
                        prev_st_tts = (str(scfg.get('tts_url') or ''), str(scfg.get('voice') or 'xiaohe'))
                        scfg['tts_url'], scfg['voice'] = sync_study_tts
                        write_private_json(STUDY_STATE / 'config.json', scfg)
                    if prev_st_tts != sync_study_tts:
                        _clear_study_voice_cache()
                    study_num_payload = {
                        'auto_off_hours': max(0, min(12, int(scfg.get('auto_off_hours') if scfg.get('auto_off_hours') is not None else 3))),
                        'interval': max(30, min(600, int(scfg.get('interval') or 90))),
                        'cooldown': max(60, min(3600, int(scfg.get('cooldown') or 300))),
                        'min_gap': max(30, min(1800, int(scfg.get('min_gap') or 75))),
                        'burst_frames': max(1, min(4, int(scfg.get('burst_frames') or 3))),
                        'burst_gap': _clamp_burst_gap(scfg.get('burst_gap'), 2.5),
                    }
                if wk_patch is not None:
                    cur_cc = read_json(CLIENT_CFG, {})
                    if not isinstance(cur_cc, dict):
                        cur_cc = {}
                    def_ww = [WAKE_PRESETS[0]['raw']]
                    cur_ww = cur_cc.get('wake_words') if isinstance(cur_cc.get('wake_words'), list) else def_ww
                    cur_wv = 'hub' if str(cur_cc.get('wake_verify') or '').strip() == 'hub' else ''
                    raw_cur_ws = str(cur_cc.get('wake_sound') or 'zai').strip()
                    cur_ws = raw_cur_ws if raw_cur_ws in WAKE_SOUND_IDS else 'zai'
                    try:
                        cur_thr = round(float(cur_cc.get('kws_threshold', 0.25)), 2)
                        cur_sc = round(float(cur_cc.get('kws_score', 2.0)), 1)
                        cur_gain = int(cur_cc.get('kws_gain_db', 10))
                        cur_fsec = int(cur_cc.get('follow_up_seconds', 10))
                    except (TypeError, ValueError):
                        cur_thr, cur_sc, cur_gain, cur_fsec = 0.25, 2.0, 10, 10
                    cur_paths = _int_or(cur_cc.get('kws_paths'), 8, 4, 16)
                    if wk_patch.get('wake_local_verify') is _wake_local_on(cur_cc):
                        wk_patch.pop('wake_local_verify')   # 没改就不写（旧值可能是 'muse'：只确认你好缪斯）
                    diff_wk = (
                        ('wake_words' in wk_patch and wk_patch['wake_words'] != cur_ww)
                        or ('wake_verify' in wk_patch and wk_patch['wake_verify'] != cur_wv)
                        or 'wake_local_verify' in wk_patch
                        or ('wake_sound' in wk_patch and wk_patch['wake_sound'] != cur_ws)
                        or ('kws_score' in wk_patch and wk_patch['kws_score'] != cur_sc)
                        or ('kws_paths' in wk_patch and wk_patch['kws_paths'] != cur_paths)
                        or ('kws_threshold' in wk_patch and wk_patch['kws_threshold'] != cur_thr)
                        or ('kws_gain_db' in wk_patch and wk_patch['kws_gain_db'] != cur_gain)
                        or ('follow_up_seconds' in wk_patch and wk_patch['follow_up_seconds'] != cur_fsec)
                    )
                    if wk_patch and (not CLIENT_CFG.is_file() or diff_wk):
                        wk_changed = True if not CLIENT_CFG.is_file() else diff_wk
                        write_client_cfg_patch(wk_patch)

        await asyncio.get_running_loop().run_in_executor(None, _write)
        if study_num_payload is not None:
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    STUDY_API + '/api/study/config',
                    json=study_num_payload,
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as resp:
                    await resp.read()
        note = await self._notify_hub_reload(reload_secs)
        if tts_cache_stale:
            await self._clear_hub_tts_cache()
        if wk_changed and wk_patch:
            hot_vals = {
                k: (v == 'hub' if k == 'wake_verify' else v)
                for k, v in wk_patch.items()
                if k in ('wake_words', 'wake_verify', 'wake_local_verify', 'wake_sound', 'kws_threshold', 'kws_score', 'kws_gain_db', 'kws_paths', 'follow_up_seconds')
            }
            hot_ok = False
            if hot_vals:
                with contextlib.suppress(Exception):
                    async with self.sess.post(
                        CLIENT_API + '/api/settings',
                        json={'part': 'assistant', 'values': hot_vals},
                        headers={'Origin': CLIENT_API, 'X-TS-Skip-Hub-Sync': '1'},
                        timeout=aiohttp.ClientTimeout(total=12),
                    ) as resp:
                        rj = json.loads((await read_resp_bounded(resp, 32768)).decode('utf-8'))
                        hot_ok = (resp.status == 200 and isinstance(rj, dict) and rj.get('ok') is True)
            if not hot_ok:
                note += '；唤醒词要等大屏重启后才生效'
        log.info('settings/voice updated: tts=%s asr=%s wk_changed=%s', tts_sel, asr_sel, wk_changed)
        return jok(note=note, **(await self._full_settings()))

    async def preview_wake_word(self, request):
        if _ts_wk is None:
            raise ApiError('自定义唤醒词模块未安装', 500)
        d = await json_body(request, 8192)
        res = _ts_wk.analyze_wake_word(d.get('text', ''), d.get('readings'))
        return web.json_response(res, headers=NO_STORE)

    async def mutate_wake_word(self, request):
        if _ts_wk is None:
            raise ApiError('自定义唤醒词模块未安装', 500)
        d = await json_body(request, 8192)
        act = str(d.get('action') or '').strip().lower()
        text = str(d.get('text') or '').strip()
        readings = d.get('readings')
        raw_target = str(d.get('raw') or '').strip()
        want_activate = d.get('activate', True) is not False

        note = ''
        hot_vals = {}
        def _apply_custom():
            nonlocal note, hot_vals
            with self.cfg_lock:
                cur_cc = read_json(CLIENT_CFG, {})
                if not isinstance(cur_cc, dict):
                    cur_cc = {}
                cur_active = [str(w).strip() for w in (cur_cc.get('wake_words') or [WAKE_PRESETS[0]['raw']]) if str(w).strip()]
                cur_custom = []
                for cw in (cur_cc.get('custom_wake_words') or []):
                    cs = str(cw or '').strip()
                    if cs and cs not in WAKE_PRESET_MAP and cs not in cur_custom:
                        cur_custom.append(cs)
                for cw in cur_active:
                    if cw not in WAKE_PRESET_MAP and cw not in cur_custom:
                        cur_custom.append(cw)

                if act == 'add':
                    info = _ts_wk.analyze_wake_word(text, readings)
                    if not info.get('ok'):
                        raise ApiError(str(info.get('error') or '自定义唤醒词不符合规则'), 400)
                    new_raw = str(info['raw'])
                    new_lbl = str(info['label'])
                    mw_raw, mw_lbl = _muse_reserved_label(cur_cc)
                    if new_raw == mw_raw or new_lbl == mw_lbl:
                        raise ApiError(f'「{mw_lbl}」是 Muse 专属第二唤醒词，请直接在「Muse 云电脑」中启用', 400)
                    known_lbls = {_ts_wk.label_of(x) for x in (*WAKE_PRESET_MAP.keys(), *cur_custom, *cur_active)}
                    if new_raw in WAKE_PRESET_MAP or new_raw in cur_custom or new_lbl in known_lbls:
                        raise ApiError(f'列表中已有「{new_lbl}」，无需重复添加', 400)
                    if len(cur_custom) >= _ts_wk.MAX_CUSTOM_WAKE_WORDS:
                        raise ApiError(f'自定义唤醒词最多保存 {_ts_wk.MAX_CUSTOM_WAKE_WORDS} 个，请先删除不用的', 400)
                    next_custom = cur_custom + [new_raw]
                    next_active = list(cur_active)
                    if want_activate and len(next_active) < _ts_wk.MAX_ACTIVE_WAKE_WORDS:
                        next_active.append(new_raw)
                        note = f'「{new_lbl}」加好了，现在就能喊'
                    elif want_activate:
                        note = f'「{new_lbl}」已保存。最多同时用 {_ts_wk.MAX_ACTIVE_WAKE_WORDS} 个，去掉一个再勾它'
                    else:
                        note = f'「{new_lbl}」已保存'
                elif act == 'delete':
                    if not raw_target:
                        raise ApiError('缺少要删除的唤醒词', 400)
                    if raw_target in WAKE_PRESET_MAP:
                        raise ApiError('官方预设唤醒词不能删除', 400)
                    if raw_target not in cur_custom and raw_target not in cur_active:
                        raise ApiError('未找到该自定义唤醒词', 400)
                    lbl = _ts_wk.label_of(raw_target)
                    next_custom = [x for x in cur_custom if x != raw_target]
                    next_active = [x for x in cur_active if x != raw_target] or [WAKE_PRESETS[0]['raw']]
                    note = f'「{lbl}」删掉了'
                else:
                    raise ApiError('不支持的唤醒词操作', 400)

                patch = {'custom_wake_words': next_custom, 'wake_words': next_active}
                write_client_cfg_patch(patch)
                hot_vals = dict(patch)
                ww_sync = []
                for w_item in next_active:
                    lbl_w = re.sub(r'[^\w\u4e00-\u9fff]+', '', _ts_wk.label_of(w_item))
                    if lbl_w and lbl_w not in ww_sync:
                        ww_sync.append(lbl_w)
                for keep_w in ('你好小智', '小爱同学', '你好豆包', '小麦小麦', '小麦同学', '嘿你好呀'):
                    if keep_w not in ww_sync:
                        ww_sync.append(keep_w)
                mutate_hub_yaml([{'op': 'set', 'path': ['wakeup_words'], 'value': ww_sync[:12]}], self.cfg_lock)

        await asyncio.get_running_loop().run_in_executor(None, _apply_custom)
        reload_note = await self._notify_hub_reload([])
        hot_ok = False
        if hot_vals:
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    CLIENT_API + '/api/settings',
                    json={'part': 'assistant', 'values': hot_vals},
                    headers={'Origin': CLIENT_API, 'X-TS-Skip-Hub-Sync': '1'},
                    timeout=aiohttp.ClientTimeout(total=12),
                ) as resp:
                    rj = json.loads((await read_resp_bounded(resp, 32768)).decode('utf-8'))
                    hot_ok = (resp.status == 200 and isinstance(rj, dict) and rj.get('ok') is True)
        if not hot_ok:
            note += '；' + reload_note
        return jok(note=note, **(await self._full_settings()))

    async def save_settings_apis(self, request):
        d = await json_body(request, 65536)
        if d.get('action') == 'clear_news_seen':
            seen_p = HUB_DIR / 'data' / 'newsnow_seen.json'
            await asyncio.get_running_loop().run_in_executor(None, write_private_json, seen_p, {})
            log.info('settings/apis clear_news_seen')
            return jok(note='好了，播过的新闻也会再播')

        qw = d.get('qweather') if isinstance(d.get('qweather'), dict) else {}
        ws = d.get('web_search') if isinstance(d.get('web_search'), dict) else {}
        nw = d.get('news') if isinstance(d.get('news'), dict) else {}
        raw_plugs = d.get('plugins_enabled') if isinstance(d.get('plugins_enabled'), list) else None
        tool_tout = None
        if 'tool_call_timeout' in d and d.get('tool_call_timeout') is not None:
            try:
                tool_tout = max(10, min(120, int(d.get('tool_call_timeout') or 30)))
            except (TypeError, ValueError):
                tool_tout = 30

        qw_host = normalize_qweather_host(qw.get('api_host', ''))
        qw_key = check_no_ws_secret(qw.get('api_key', ''), '和风天气 API Key')
        if qw_key and not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', qw_key):
            raise ApiError('和风天气 API Key 格式不对（8~128 位字母数字）')
        city = str(qw.get('city') or '').strip()
        if 'city' in qw and not (1 <= len(city) <= 40):
            raise ApiError('主城市名请在 1~40 个字符以内')
        raw_ex = qw.get('extra_cities')
        has_extra = isinstance(raw_ex, list)
        extra_cities = []
        if has_extra:
            for x in raw_ex[:8]:
                xs = str(x).strip()
                if 0 < len(xs) <= 40 and xs != city and xs not in extra_cities:
                    extra_cities.append(xs)

        ws_enabled = bool(ws.get('enabled', True))
        ws_url = check_safe_url(ws.get('base_url') or 'https://api.deepseek.com/anthropic/v1', '联网搜索地址', allow_empty=True)
        ws_mod = str(ws.get('model') or 'deepseek-v4-flash').strip()[:80]
        try:
            ws_max = max(1, min(10, int(ws.get('max_uses') or 5)))
        except (TypeError, ValueError):
            ws_max = 5
        ws_key = check_no_ws_secret(ws.get('api_key', ''), '联网搜索 API Key')
        mt_key = check_no_ws_secret(ws.get('metaso_key', ''), '秘塔搜索 Key')
        am_key = check_no_ws_secret(ws.get('amap_key', ''), '高德地图 Key')

        news_src = _parse_news_sources(nw.get('news_sources') or '澎湃新闻;百度热搜;财联社')
        try:
            pool_sz = max(6, min(40, int(nw.get('pool_size') or 20)))
        except (TypeError, ValueError):
            pool_sz = 20
        try:
            batch_sz = max(1, min(8, int(nw.get('batch_size') or 3)))
        except (TypeError, ValueError):
            batch_sz = 3
        try:
            seen_d = max(1, min(30, int(nw.get('seen_days') or 3)))
        except (TypeError, ValueError):
            seen_d = 3
        try:
            det_ch = max(300, min(8000, int(nw.get('detail_chars') or 2000)))
        except (TypeError, ValueError):
            det_ch = 2000
        focus_kw = str(nw.get('focus_keywords') or '').strip()[:1000] if 'focus_keywords' in nw else None
        news_url = None
        if 'url' in nw:
            raw_nu = str(nw.get('url') or '').strip()
            news_url = check_safe_url(raw_nu, '自建热榜镜像地址', allow_empty=True) if raw_nu else ''

        def _write():
            with self.cfg_lock:
                merged, _ = load_hub_configs()
                old_gw = (merged.get('plugins') or {}).get('get_weather') or {}
                previous_host = clean_text_val(old_gw.get('api_host')).removeprefix('https://').removeprefix('http://').strip('/').lower()
                previous_key = str(old_gw.get('api_key') or '').strip()
                auth_change = ('api_host' in qw and qw_host != previous_host) or (
                    (bool(qw_key) or bool(qw.get('clear_api_key')))
                    and ('' if qw.get('clear_api_key') else qw_key) != previous_key)
                fc = ((merged.get('Intent') or {}).get('function_call') or {})
                all_funcs = [str(f).strip() for f in (fc.get('functions') or ['get_weather', 'get_news_from_newsnow', 'play_music', 'web_search', 'change_role'])]
                cur_funcs = [f for f in all_funcs if f in INTENT_PLUGIN_IDS]
                own_funcs = [f for f in dict.fromkeys(all_funcs) if f not in INTENT_PLUGIN_IDS and re.fullmatch(r'[A-Za-z_]\w{0,63}', f)
                             and (HUB_DIR / 'plugins_func' / 'functions' / f'{f}.py').is_file()]
                if raw_plugs is not None:
                    chosen = [str(p).strip() for p in raw_plugs if str(p).strip() in INTENT_PLUGIN_IDS]
                    if 'enabled' in ws:
                        if ws_enabled and 'web_search' not in chosen:
                            chosen.append('web_search')
                        elif not ws_enabled and 'web_search' in chosen:
                            chosen = [f for f in chosen if f != 'web_search']
                    cur_funcs = list(dict.fromkeys(chosen))
                elif 'enabled' in ws:
                    if ws_enabled and 'web_search' not in cur_funcs:
                        cur_funcs.append('web_search')
                    elif not ws_enabled and 'web_search' in cur_funcs:
                        cur_funcs = [f for f in cur_funcs if f != 'web_search']

                ops = [
                    {'op': 'set', 'path': ['Intent', 'function_call', 'type'], 'value': 'function_call'},
                    {'op': 'set', 'path': ['Intent', 'function_call', 'functions'], 'value': cur_funcs + own_funcs},
                    {'op': 'del', 'path': ['plugins', 'web_search', 'provider']},
                    {'op': 'del', 'path': ['plugins', 'web_search', 'max_results']},
                    {'op': 'set', 'path': ['plugins', 'web_search', 'base_url'], 'value': ws_url},
                    {'op': 'set', 'path': ['plugins', 'web_search', 'model'], 'value': ws_mod},
                    {'op': _op_if_sent(ws, 'max_uses'), 'path': ['plugins', 'web_search', 'max_uses'], 'value': ws_max},
                    {'op': 'set', 'path': ['plugins', 'get_news_from_newsnow', 'news_sources'], 'value': news_src},
                    {'op': _op_if_sent(nw, 'pool_size'), 'path': ['plugins', 'get_news_from_newsnow', 'pool_size'], 'value': pool_sz},
                    {'op': _op_if_sent(nw, 'batch_size'), 'path': ['plugins', 'get_news_from_newsnow', 'batch_size'], 'value': batch_sz},
                    {'op': _op_if_sent(nw, 'seen_days'), 'path': ['plugins', 'get_news_from_newsnow', 'seen_days'], 'value': seen_d},
                    {'op': _op_if_sent(nw, 'detail_chars'), 'path': ['plugins', 'get_news_from_newsnow', 'detail_chars'], 'value': det_ch},
                ]
                if tool_tout is not None:
                    ops.append({'op': 'set', 'path': ['tool_call_timeout'], 'value': tool_tout})
                if focus_kw is not None:
                    if focus_kw:
                        ops.append({'op': 'set', 'path': ['plugins', 'get_news_from_newsnow', 'focus_keywords'], 'value': focus_kw})
                    else:
                        ops.append({'op': 'del', 'path': ['plugins', 'get_news_from_newsnow', 'focus_keywords']})
                if news_url is not None:
                    if news_url:
                        ops.append({'op': 'set', 'path': ['plugins', 'get_news_from_newsnow', 'url'], 'value': news_url})
                    else:
                        ops.append({'op': 'del', 'path': ['plugins', 'get_news_from_newsnow', 'url']})
                # Sections share a save endpoint. A partial request must not
                # erase the other sections' settings or rotate the weather cache.
                if raw_plugs is None and 'enabled' not in ws:
                    ops = [op for op in ops if op['path'][0] != 'Intent']
                if not ws:
                    ops = [op for op in ops if op['path'][:2] != ['plugins', 'web_search']]
                if not nw:
                    ops = [op for op in ops if op['path'][:2] != ['plugins', 'get_news_from_newsnow']]
                if 'api_host' in qw:
                    ops.append({'op': 'set', 'path': ['plugins', 'get_weather', 'api_host'], 'value': qw_host})
                if 'city' in qw:
                    for field in ('location', 'default_location'):
                        ops.append({'op': 'set', 'path': ['plugins', 'get_weather', field], 'value': city})
                if qw_key or qw.get('clear_api_key'):
                    ops.append({'op': 'set', 'path': ['plugins', 'get_weather', 'api_key'], 'value': '' if qw.get('clear_api_key') else qw_key})
                if ws_key or ws.get('clear_api_key'):
                    ops.append({'op': 'set', 'path': ['plugins', 'web_search', 'api_key'], 'value': '' if ws.get('clear_api_key') else ws_key})
                if mt_key or ws.get('clear_metaso_key'):
                    ops.append({'op': 'set', 'path': ['plugins', 'web_search', 'metaso_key'], 'value': '' if ws.get('clear_metaso_key') else mt_key})
                if am_key or ws.get('clear_amap_key'):
                    ops.append({'op': 'set', 'path': ['plugins', 'web_search', 'amap_key'], 'value': '' if ws.get('clear_amap_key') else am_key})
                mutate_hub_yaml(_resolve_init_ops(ops, merged), self.cfg_lock)

                if 'city' not in qw and not has_extra:
                    return 'credentials' if auth_change else None
                with state_file_lock(HOME_STATE / 'config.json'):
                    hcfg = read_json(HOME_STATE / 'config.json', {})
                    if not isinstance(hcfg, dict):
                        hcfg = {}
                    prev_city = str(hcfg.get('city') or '').strip()
                    prev_extras = [str(x).strip() for x in (hcfg.get('extra_cities') or []) if isinstance(x, str) and x.strip()]
                    selected = city or prev_city or clean_text_val(old_gw.get('default_location')) or DEFAULT_HOME_CITY
                    hcfg['city'] = selected
                    if has_extra:
                        hcfg['extra_cities'] = [c for c in extra_cities if c != selected]
                    elif isinstance(hcfg.get('extra_cities'), list):
                        hcfg['extra_cities'] = [str(x).strip() for x in hcfg['extra_cities'][:8] if isinstance(x, str) and 0 < len(x.strip()) <= 40 and x.strip() != selected]
                    else:
                        hcfg['extra_cities'] = [x for x in DEFAULT_EXTRA_CITIES if x != selected]
                    old_ids = hcfg.get('city_ids') if isinstance(hcfg.get('city_ids'), dict) else {}
                    kept_names = {selected, *hcfg['extra_cities']}
                    prev_names = {prev_city, *prev_extras}
                    # Both providers can resolve saved selections by coordinates.
                    # Keep their IDs until the city itself is removed.
                    if old_ids:
                        cleaned_ids = {
                            k: v for k, v in old_ids.items()
                            if k in kept_names and k in prev_names
                            and isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9]{1,32}', v)
                        }
                        if cleaned_ids:
                            hcfg['city_ids'] = cleaned_ids
                        else:
                            hcfg.pop('city_ids', None)
                    old_tzs = hcfg.get('city_timezones') if isinstance(hcfg.get('city_timezones'), dict) else {}
                    if old_tzs:
                        cleaned_tzs = {
                            k: v for k, v in old_tzs.items()
                            if k in kept_names and k in prev_names
                        }
                        if cleaned_tzs:
                            hcfg['city_timezones'] = cleaned_tzs
                        else:
                            hcfg.pop('city_timezones', None)
                    city_change = prev_city != selected or prev_extras != hcfg['extra_cities']
                    if city_change:
                        write_private_json(HOME_STATE / 'config.json', hcfg)
                    return 'credentials' if auth_change else ('cities' if city_change else None)

        change = await asyncio.get_running_loop().run_in_executor(None, _write)
        if change:
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    HOME_API + '/api/home/weather/invalidate',
                    json={},
                    headers={'Host': urllib.parse.urlsplit(HOME_API).netloc or '127.0.0.1:8095',
                             'X-TS-Weather-Change': change},
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as resp:
                    await resp.read()
        note = await self._notify_hub_reload(['Intent'])
        log.info('settings/apis updated: city=%s ws_enabled=%s', city, ws_enabled)
        return jok(note=note, **(await self._full_settings()))

    async def save_settings_study(self, request):
        d = await json_body(request, 16384)
        if d.get('action') == 'toggle_study':
            en = bool(d.get('enabled', False))
            try:
                async with self.sess.post(
                    STUDY_API + '/api/study/toggle',
                    json={'enabled': en},
                    timeout=aiohttp.ClientTimeout(total=4, sock_connect=2),
                ) as r:
                    rj = json.loads((await read_resp_bounded(r, 16384)).decode('utf-8'))
                    if r.status != 200 or (isinstance(rj, dict) and rj.get('ok') is False):
                        raise ApiError(str((rj or {}).get('error') or f'学习陪伴返回 HTTP {r.status}'), 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '学习陪伴服务'), 502)
            return jok(note='已开启学习陪伴' if en else '已关闭学习陪伴', **(await self._full_settings()))

        if d.get('action') == 'check_now':
            speak_b = bool(d.get('speak', False))
            try:
                async with self.sess.post(
                    STUDY_API + '/api/study/check-now',
                    json={'speak': speak_b},
                    timeout=aiohttp.ClientTimeout(total=115, sock_connect=2),
                ) as r:
                    raw_c = await read_resp_bounded(r, 65536)
                    if r.status == 409:
                        raise ApiError('大屏已有一次检测正在进行中，请稍候几秒再试', 409)
                    try:
                        rj = json.loads(raw_c.decode('utf-8', errors='replace')) if raw_c else {}
                    except ValueError:
                        rj = {}
                    if r.status != 200 or not isinstance(rj, dict) or rj.get('ok') is False:
                        raise ApiError(str((rj if isinstance(rj, dict) else {}).get('error') or f'立即检测返回 HTTP {r.status}'), 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '学习陪伴服务'), 502)
            _iss_zh_c = {
                'good': '坐姿端正', 'ok': '坐姿端正', 'slouch': '弯腰驼背', 'lying': '趴在桌上',
                'close': '离书太近', 'eyes': '离书太近', 'tilt': '歪头侧身', 'tilted': '歪头侧身',
                'posture': '坐姿不正', 'sleep': '犯困打盹', 'sleeping': '犯困打盹',
                'phone': '看手机', 'playing': '走神玩耍', 'focus': '东张西望', 'unknown': '画面不清',
            }
            raw_post = str(rj.get('posture') or '').strip()
            st_lbl = str(
                rj.get('skip')
                or ('未检测到在座' if rj.get('present') is False else (_iss_zh_c.get(raw_post.lower(), raw_post) or rj.get('status') or rj.get('state') or '完成'))
            )
            raw_rem = rj.get('reminded') or rj.get('issues') or rj.get('note') or rj.get('remind') or rj.get('message') or rj.get('summary') or ''
            if isinstance(raw_rem, list):
                rem_s = '、'.join(_iss_zh_c.get(str(x).strip().lower(), str(x).strip()) for x in raw_rem if str(x or '').strip() and str(x).strip().lower() not in ('none', 'good', 'ok'))[:60]
            else:
                rem_s = _iss_zh_c.get(str(raw_rem).strip().lower(), str(raw_rem).strip())[:60]
            _eng_zh_c = {
                'local': '本机', 'hybrid': '本机 + Mac', 'cloud_hybrid': '本机 + 云端模型',
                'cloud_llm': '云端模型', 'local_fallback': '本机', 'mac': 'Mac',
            }
            eng_tag = _eng_zh_c.get(str(rj.get('engine_used') or '').strip(), '')
            mdl_tag = str(rj.get('cloud_model') or '').strip()
            emo_tag = str(rj.get('emotion_cn') or '').strip()
            fat_tag = '略显疲惫' if rj.get('fatigue') else ''
            ms_val = rj.get('ms')
            extra_bits = [b for b in (
                f'{eng_tag} {mdl_tag}' if (eng_tag and mdl_tag) else eng_tag,
                fat_tag or emo_tag,
                f'{int(ms_val)}ms' if isinstance(ms_val, (int, float)) and ms_val > 0 else '',
            ) if b]
            return jok(
                check_res=rj,
                note=f"看过了：{st_lbl}"
                + (f" · {rem_s}" if rem_s and rem_s != st_lbl else '')
                + (f"（{' · '.join(extra_bits)}）" if extra_bits else ''),
            )

        if d.get('action') in ('calibrate_study', 'clear_baseline'):
            is_clr = d.get('action') == 'clear_baseline'
            try:
                async with self.sess.post(
                    STUDY_API + '/api/study/calibrate',
                    json={'clear': True} if is_clr else {},
                    timeout=aiohttp.ClientTimeout(total=55, sock_connect=2),
                ) as r:
                    raw_cal = await read_resp_bounded(r, 32768)
                    if r.status == 409:
                        raise ApiError('大屏已有检测正在进行，请稍候几秒再试', 409)
                    try:
                        rj = json.loads(raw_cal.decode('utf-8', errors='replace')) if raw_cal else {}
                    except ValueError:
                        rj = {}
                    if r.status != 200 or not isinstance(rj, dict) or rj.get('ok') is False:
                        raise ApiError(str((rj if isinstance(rj, dict) else {}).get('error') or f'坐姿校准返回 HTTP {r.status}'), 400 if r.status == 400 else 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '学习陪伴服务'), 502)
            b = rj.get('baseline') if isinstance(rj.get('baseline'), dict) else None
            if is_clr:
                note_c = '已清除，改用通用标准'
            else:
                cm = b.get('dist_cm') if b else None
                note_c = '记住标准坐姿了' + (f'（眼睛离桌面约 {round(cm)} 厘米）' if isinstance(cm, (int, float)) and not isinstance(cm, bool) else '')
            return jok(baseline=b, note=note_c, **(await self._full_settings()))

        if d.get('action') in ('focus_start', 'focus_stop'):
            is_st = d.get('action') == 'focus_start'
            f_body = {'action': 'start' if is_st else 'stop'}
            if is_st:
                f_body['minutes'] = _int_or(d.get('minutes'), 25, 1, 180)
                f_body['break_minutes'] = _int_or(d.get('break_minutes'), 5, 0, 60)
                f_body['with_study'] = bool(d.get('with_study', True))
            try:
                async with self.sess.post(
                    STUDY_API + '/api/study/focus',
                    json=f_body,
                    timeout=aiohttp.ClientTimeout(total=5, sock_connect=2),
                ) as r:
                    rj = json.loads((await read_resp_bounded(r, 16384)).decode('utf-8'))
                    if r.status != 200 or (isinstance(rj, dict) and rj.get('ok') is False):
                        raise ApiError(str((rj or {}).get('error') or f'番茄钟服务返回 HTTP {r.status}'), 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '学习陪伴番茄钟'), 502)
            f_note = f"已开启大屏番茄专注（{f_body['minutes']} 分钟专注 + {f_body['break_minutes']} 分钟休息）" if is_st else '已结束大屏番茄专注计时'
            return jok(note=f_note, **(await self._full_settings()))

        # 只收页面发来的项：没发的（提醒冷却、连拍张数这些）留着学习陪伴自己现在的值
        study_num_patch = {}
        try:
            for k, lo, hi in (('auto_off_hours', 0, 12), ('interval', 30, 600), ('cooldown', 60, 3600),
                              ('min_gap', 30, 1800), ('burst_frames', 1, 4), ('hybrid_vlm_every', 0, 20)):
                if d.get(k) is not None:
                    study_num_patch[k] = max(lo, min(hi, int(d[k])))
        except (TypeError, ValueError, OverflowError):
            raise ApiError('时间间隔与连拍参数必须是数字')
        if d.get('burst_gap') is not None:
            study_num_patch['burst_gap'] = _clamp_burst_gap(d['burst_gap'])
        if 'local_emotion' in d:
            study_num_patch['local_emotion'] = bool(d['local_emotion'])
        if 'cloud_llm_entry' in d:
            raw_cl = str(d.get('cloud_llm_entry') or '').strip()[:64]
            if any(ord(ch) < 32 for ch in raw_cl):
                raise ApiError('云端模型条目名称包含非法控制字符')
            study_num_patch['cloud_llm_entry'] = raw_cl
        eng_raw = str(d.get('engine') or '').strip().lower()
        if eng_raw in ('mac', 'local', 'hybrid', 'cloud_hybrid'):
            study_num_patch['engine'] = eng_raw
        study_patch = dict(study_num_patch)
        if 'vision_url' in d:
            study_patch['vision_url'] = check_safe_url(d.get('vision_url', ''), 'Mac 看图服务地址', allow_empty=True)
        if 'tts_url' in d:
            study_patch['tts_url'] = check_safe_url(d.get('tts_url', ''), '学习陪伴语音地址', allow_empty=True)
        if 'voice' in d:
            study_patch['voice'] = str(d.get('voice') or 'xiaohe').strip()[:64] or 'xiaohe'
        sec_raw = str(d.get('secret') or '').strip()
        sec_in = '' if _is_masked_or_placeholder_secret(sec_raw) else sec_raw
        if sec_in and not re.fullmatch(r'[0-9a-fA-F]{64}', sec_in):
            raise ApiError('端到端加密密钥必须是 64 位十六进制字符（可点「随机生成」一键生成）')

        def _write():
            with self.cfg_lock:
                with state_file_lock(STUDY_STATE / 'config.json'):
                    scfg = read_json(STUDY_STATE / 'config.json', {})
                    if not isinstance(scfg, dict):
                        scfg = {}
                    prev_tts = (str(scfg.get('tts_url') or ''), str(scfg.get('voice') or 'xiaohe'))
                    scfg.update(study_patch)
                    write_private_json(STUDY_STATE / 'config.json', scfg)
                    if prev_tts != (str(scfg.get('tts_url') or ''), str(scfg.get('voice') or 'xiaohe')):
                        _clear_study_voice_cache()
                    if sec_in:
                        write_private_text(STUDY_STATE / 'secret', sec_in.lower() + '\n')
                    elif d.get('clear_secret'):
                        with contextlib.suppress(FileNotFoundError):
                            (STUDY_STATE / 'secret').unlink()

        await asyncio.get_running_loop().run_in_executor(None, _write)
        applied = not study_num_patch
        if study_num_patch:
            try:
                async with self.sess.post(
                    STUDY_API + '/api/study/config',
                    json=study_num_patch,
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as resp:
                    if resp.status == 200:
                        result = await resp.json()
                        applied = isinstance(result, dict) and result.get('ok') is True
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
                pass
        log.info('settings/study updated, live confirmation=%s', applied)
        note = '已保存，马上生效' if applied else '已保存，但学习陪伴没有回应，过一会儿再看看'
        return jok(note=note, **(await self._full_settings()))

    def _resolve_failover_script(self) -> Path:
        if FAILOVER_SET_SCRIPT.is_file():
            return FAILOVER_SET_SCRIPT
        alt = Path(__file__).resolve().parents[1] / 'system' / 'sbin' / 'thinksmart-set-failover-keys'
        if alt.is_file():
            return alt
        raise ApiError('备用线路的程序没装好，到「系统更新」里更新一次', 500)

    def _resolve_storage_maint_script(self) -> Path | None:
        if STORAGE_MAINT_SCRIPT.is_file():
            return STORAGE_MAINT_SCRIPT
        alt = Path(__file__).resolve().parents[1] / 'system' / 'sbin' / 'thinksmart-storage-maint'
        return alt if alt.is_file() else None

    async def save_settings_failover(self, request):
        d = await json_body(request, 16384)
        return await self._handle_failover_action(d)

    async def _handle_failover_action(self, d: dict):
        if not hasattr(self, '_failover_op_lock'):
            self._failover_op_lock = asyncio.Lock()
        script_p = self._resolve_failover_script()
        mode = str(d.get('mode') or ('pubkey' if d.get('action') == 'failover_pubkey' else 'save')).strip()
        if mode not in ('save', 'pubkey'):
            raise ApiError('不支持的容灾配置操作')

        payload: dict = {'mode': mode}
        if mode == 'save':
            payload['probe'] = bool(d.get('probe', True))
            if 'enabled' in d and isinstance(d.get('enabled'), bool):
                payload['enabled'] = d['enabled']

            if isinstance(d.get('doubao'), dict):
                db_in = d['doubao']
                if db_in.get('clear'):
                    payload['doubao'] = {'clear': True}
                else:
                    raw_tok = str(db_in.get('access_token') or '').strip()
                    if _is_masked_or_placeholder_secret(raw_tok):
                        raw_tok = ''
                    elif raw_tok:
                        raw_tok = check_no_ws_secret(raw_tok, '豆包 Access Token')
                    raw_ak = str(db_in.get('api_key') or '').strip()
                    if _is_masked_or_placeholder_secret(raw_ak):
                        raw_ak = ''
                    elif raw_ak:
                        raw_ak = check_no_ws_secret(raw_ak, '豆包 API Key')
                    raw_app = str(db_in.get('appid') or '').strip()[:64]
                    if is_placeholder_secret(raw_app):
                        raw_app = ''
                    elif raw_app and not re.fullmatch(r'[A-Za-z0-9._-]{4,64}', raw_app):
                        raise ApiError('豆包 AppID 格式不正确（仅限字母数字）')
                    raw_spk = str(db_in.get('speaker') or '').strip()[:96]
                    payload['doubao'] = {
                        'auth_mode': 'apikey' if db_in.get('auth_mode') == 'apikey' else 'token',
                        'appid': raw_app,
                        'access_token': raw_tok,
                        'api_key': raw_ak,
                        'speaker': raw_spk,
                        'probe_existing': bool(db_in.get('probe_existing')),
                    }

            if isinstance(d.get('deepseek'), dict):
                ds_in = d['deepseek']
                if ds_in.get('clear'):
                    payload['deepseek'] = {'clear': True}
                else:
                    raw_dsk = str(ds_in.get('api_key') or '').strip()
                    if _is_masked_or_placeholder_secret(raw_dsk):
                        raw_dsk = ''
                    elif raw_dsk:
                        raw_dsk = check_no_ws_secret(raw_dsk, '备用大模型 API Key')
                    raw_dsu = str(ds_in.get('base_url') or '').strip().rstrip('/')
                    if raw_dsu and os.environ.get('TS_ALLOW_LOCAL_FAILOVER_TEST') != '1':
                        raw_dsu = check_safe_url(raw_dsu, '备用大模型接口地址', allow_empty=True, schemes=('https',))
                    raw_dsm = str(ds_in.get('model_name') or '').strip()[:64]
                    payload['deepseek'] = {
                        'api_key': raw_dsk,
                        'base_url': raw_dsu,
                        'model_name': raw_dsm,
                        'probe_existing': bool(ds_in.get('probe_existing')),
                    }

            if isinstance(d.get('qweather_jwt'), dict):
                qw_in = d['qweather_jwt']
                if qw_in.get('clear'):
                    payload['qweather_jwt'] = {'clear': True}
                else:
                    payload['qweather_jwt'] = {
                        'sub': str(qw_in.get('sub') or '').strip()[:64],
                        'kid': str(qw_in.get('kid') or '').strip()[:64],
                        'iss': str(qw_in.get('iss') or '').strip()[:64],
                        'host': str(qw_in.get('host') or '').strip().lower().removeprefix('https://').removeprefix('http://').strip('/')[:96],
                        'probe_existing': bool(qw_in.get('probe_existing')),
                    }

        py_bin = str(HUB_PY) if (os.path.isfile(HUB_PY) and os.access(HUB_PY, os.X_OK)) else sys.executable
        sub_env = {
            **os.environ,
            'PYTHONDONTWRITEBYTECODE': '1',
            'THINKSMART_FAILOVER_PROBE': '0',
            'TS_FAILOVER_REEXEC': '1',
            'TS_HUB_DIR': str(HUB_DIR),
            'TS_HUB_CONFIG': str(HUB_DIR / 'data' / '.config.yaml'),
            'TS_QW_DIR': str(QW_CFG_DIR),
            'TS_FAILOVER_KEEP': str(QW_CFG_DIR.parent / 'thinksmart-failover'),
        }
        tout = 42.0 if (mode == 'save' and payload.get('probe')) else 10.0
        async with self._failover_op_lock:
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    py_bin, '-I', '-B', str(script_p), '--json-stdin',
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=sub_env,
                )
                out_b, err_b = await _communicate_bounded(
                    proc,
                    json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                    tout,
                )
            except asyncio.TimeoutError:
                raise ApiError('备用线路连通实测超时，请检查网络后重试', 504)
            except OSError as e:
                raise ApiError(f'调用备用线路工具失败：{e}', 500)

        out_txt = out_b.decode('utf-8', errors='replace').strip()
        last_ln = out_txt.splitlines()[-1] if out_txt else ''
        try:
            rj = json.loads(last_ln) if last_ln else {}
        except ValueError:
            err_s = _redact_err(err_b.decode('utf-8', errors='replace'))[:180]
            raise ApiError(f'备用线路返回异常：{err_s or "未知错误"}', 500)

        if mode == 'pubkey':
            if not rj.get('ok'):
                raise ApiError(str(rj.get('error') or '生成 Ed25519 公钥失败'), 500)
            return jok(
                note='公钥好了，复制到和风天气网站上',
                public_key=str(rj.get('public_key') or ''),
                **(await self._full_settings()),
            )

        if isinstance(d.get('qweather_jwt'), dict):
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    HOME_API + '/api/home/weather/invalidate',
                    json={},
                    headers={'Host': urllib.parse.urlsplit(HOME_API).netloc or '127.0.0.1:8095'},
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as resp:
                    await resp.read()
        snap = await self._full_settings()
        ok_flag = bool(rj.get('ok'))
        note_s = str(rj.get('note') or ('已保存' if ok_flag else '已保存，但有的线路没连上'))[:140]
        return jok(
            probe_ok=ok_flag,
            failover_result={
                'ok': ok_flag,
                'results': rj.get('results') if isinstance(rj.get('results'), dict) else {},
                'errors': [str(x)[:160] for x in (rj.get('errors') or [])[:5]],
            },
            note=note_s,
            **snap,
        )

    async def save_settings_extra(self, request):
        d = await json_body(request, 16384)
        act = str(d.get('action') or '').strip()
        if act in ('failover_save', 'failover_pubkey'):
            return await self._handle_failover_action(d)
        if act == 'qq_bind':
            raw_bind = str(d.get('input') or '').strip()
            if not raw_bind or len(raw_bind) > 4096:
                raise ApiError('请输入有效的 QQ 号或包含 qm_keyst 的 y.qq.com Cookie')
            try:
                async with self.sess.post(
                    QQ_API + '/api/music/bind',
                    json={'input': raw_bind},
                    timeout=aiohttp.ClientTimeout(total=6, sock_connect=2),
                ) as r:
                    rj = json.loads((await read_resp_bounded(r, 16384)).decode('utf-8'))
                    if r.status != 200 or not rj.get('ok'):
                        raise ApiError(str(rj.get('error') or '绑定 QQ 音乐账号失败'), 400)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '大屏 QQ 音乐服务'), 502)
            prof = rj.get('profile') if isinstance(rj.get('profile'), dict) else {}
            nick_s = str(prof.get('nickname') or 'QQ 音乐用户')[:32]
            self._qq_lh_cache = None
            self._qq_lite_memo = None
            self._ms_http_memo = None
            log.info('settings/extra qq_bind ok (vip=%s)', bool(prof.get('isVip')))
            return jok(note=f'已登录 QQ 音乐：{nick_s}', **(await self._full_settings()))

        if act in ('qq_qr_create', 'qq_qr_check', 'qq_logout'):
            try:
                if act == 'qq_qr_create':
                    q_mode = 'wx' if d.get('mode') == 'wx' else 'qq'
                    async with self.sess.post(QQ_API + '/api/music/qr/create', json={'mode': q_mode}, timeout=aiohttp.ClientTimeout(total=10, sock_connect=2)) as r:
                        rj = json.loads((await read_resp_bounded(r, 262144)).decode('utf-8'))
                        if r.status != 200 or not rj.get('ok'):
                            raise ApiError(str(rj.get('error') or '生成登录二维码失败'), 502)
                        return jok(mode=rj.get('mode') or q_mode, qrsig=rj.get('qrsig') or '', qr_img=rj.get('qr_img') or '')
                if act == 'qq_qr_check':
                    q_mode = 'wx' if d.get('mode') == 'wx' else 'qq'
                    q_sig = str(d.get('qrsig') or '').strip()[:512]
                    if not q_sig:
                        raise ApiError('缺少二维码凭证 qrsig')
                    async with self.sess.post(QQ_API + '/api/music/qr/check', json={'qrsig': q_sig, 'mode': q_mode}, timeout=aiohttp.ClientTimeout(total=8, sock_connect=2)) as r:
                        rj = json.loads((await read_resp_bounded(r, 65536)).decode('utf-8'))
                        done_ok = bool(rj.get('logged_in') or rj.get('status') == 'done' or rj.get('code') == 0 or rj.get('user_profile'))
                        if done_ok:
                            self._qq_lh_cache = None
                            self._qq_lite_memo = None
                            self._ms_http_memo = None
                        extra_snap = (await self._full_settings()) if done_ok else {}
                        return jok(qr_res=rj, done=done_ok, **extra_snap)
                async with self.sess.post(QQ_API + '/api/music/logout', json={}, timeout=aiohttp.ClientTimeout(total=5, sock_connect=2)) as r:
                    rj = json.loads((await read_resp_bounded(r, 16384)).decode('utf-8'))
                    if r.status != 200 or not rj.get('ok'):
                        raise ApiError(str(rj.get('error') or '退出登录失败'), 502)
                self._qq_lh_cache = None
                self._qq_lite_memo = None
                self._ms_http_memo = None
                return jok(note='已退出 QQ 音乐', **(await self._full_settings()))
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '大屏 QQ 音乐服务'), 502)

        if act == 'qq_sleep':
            s_act = str(d.get('sleep_action') or 'start').strip()
            if s_act not in ('start', 'stop', 'extend', 'screen_off'):
                raise ApiError('不支持的睡前助眠操作')
            if s_act == 'start':
                snd_id = str(d.get('sound') or 'last').strip()[:48]
                dur_raw = str(d.get('duration') or '45').strip()
                s_body = {'action': 'start', 'sound': snd_id}
                if 'volume' in d and d.get('volume') is not None and str(d.get('volume')).strip() != '':
                    s_body['volume'] = _int_or(d.get('volume'), 25, 5, 60)
                if dur_raw == 'night':
                    s_body['night'] = True
                else:
                    s_body['minutes'] = _int_or(dur_raw, 45, 5, 480)
                s_note = '已在大屏启动睡前助眠轻音'
            elif s_act == 'extend':
                ext_m = _int_or(d.get('minutes'), 30, 5, 120)
                s_body = {'action': 'extend', 'minutes': ext_m}
                s_note = f'已将助眠播放延长 {ext_m} 分钟'
            elif s_act == 'screen_off':
                s_body = {'action': 'screen_off'}
                s_note = '已调暗关闭大屏助眠背光'
            else:
                s_body = {'action': 'stop'}
                s_note = '已结束大屏助眠会话并恢复音量'
            try:
                async with self.sess.post(
                    QQ_API + '/api/music/sleep_session',
                    json=s_body,
                    timeout=aiohttp.ClientTimeout(total=6, sock_connect=2),
                ) as r:
                    rj = json.loads((await read_resp_bounded(r, 16384)).decode('utf-8'))
                    if r.status != 200 or not rj.get('ok'):
                        err_st = r.status if r.status in (400, 409) else (400 if 400 <= r.status < 500 else 502)
                        raise ApiError(str(rj.get('error') or '助眠控制失败'), err_st)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '大屏助眠服务'), 502)
            return jok(note=str(rj.get('message') or s_note)[:80], **(await self._full_settings()))

        if act in ('subsonic_save', 'subsonic_test'):
            endpoint = '/api/music/subsonic/test' if act == 'subsonic_test' else '/api/music/subsonic/config'
            payload = {k: v for k, v in d.items() if k != 'action'}
            try:
                async with self.sess.post(
                    QQ_API + endpoint,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=14, sock_connect=2),
                ) as r:
                    rj = json.loads((await read_resp_bounded(r, 32768)).decode('utf-8'))
                    if r.status >= 400 or not rj.get('ok'):
                        raise ApiError(str(rj.get('error') or '私有曲库操作失败'), 400 if 400 <= r.status < 500 else 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '大屏音乐服务'), 502)
            if act == 'subsonic_test':
                return web.json_response(rj, headers=NO_STORE)
            src_disp = str((rj.get('config') or rj.get('subsonic') or {}).get('name') or '私有曲库').strip()
            return jok(
                note=f'{src_disp}已保存',
                source=rj.get('source'),
                config=rj.get('config'),
                subsonic=rj.get('subsonic'),
                nas_sources=rj.get('nas_sources'),
                test=rj.get('test'),
                **(await self._full_settings()),
            )

        if act == 'qq_quality':
            q_lvl = str(d.get('quality_level') or 'lossless').strip()
            if q_lvl not in ('lossless', 'hq', 'standard'):
                raise ApiError('请选择支持的在线播放音质档位')
            q_body = {'quality_level': q_lvl}
            if d.get('max_cache_mb') is not None:   # 没发就让音乐服务留着现在的大小
                q_body['max_cache_mb'] = _int_or(d.get('max_cache_mb'), 200, 10, 500)
            r_mode = str(d.get('radio_audio_mode') or '').strip()
            if r_mode and r_mode not in ('hifi', 'voice', 'raw'):
                raise ApiError('请选择支持的电台与听书音效模式')
            p_mode = str(d.get('play_mode') or '').strip()
            if p_mode and p_mode not in ('loop', 'shuffle', 'single'):
                raise ApiError('请选择支持的默认循环播放模式')
            wake_on = bool(d['wake']) if 'wake' in d else None
            wake_t = None
            if 'wake_time' in d and d.get('wake_time'):
                wt_s = str(d['wake_time']).strip()
                if re.match(r'^\d:\d\d$', wt_s):
                    wt_s = '0' + wt_s
                m_wt = re.match(r'^(\d{2}):(\d{2})$', wt_s)
                hm = (int(m_wt.group(1)), int(m_wt.group(2))) if m_wt else None
                if not hm or hm[1] > 59 or not ((4, 30) <= hm <= (10, 0)):
                    raise ApiError('晨间温柔叫醒时间请在 04:30 ~ 10:00 之间')
                wake_t = wt_s
            sleep_vol = None
            if 'sleep_volume' in d and d.get('sleep_volume') is not None:
                raw_sv = d.get('sleep_volume')
                if isinstance(raw_sv, bool):
                    raise ApiError('睡前助眠音量请在 5%~60% 之间')
                try:
                    sv_int = int(_finite_float(raw_sv))
                except (TypeError, ValueError, OverflowError):
                    raise ApiError('睡前助眠音量请在 5%~60% 之间')
                if not 5 <= sv_int <= 60:
                    raise ApiError('睡前助眠音量请在 5%~60% 之间')
                sleep_vol = sv_int
            try:
                async with self.sess.post(
                    QQ_API + '/api/music/quality',
                    json=q_body,
                    timeout=aiohttp.ClientTimeout(total=4, sock_connect=2),
                ) as r:
                    if r.status != 200:
                        raise ApiError(f'QQ 音乐服务返回 HTTP {r.status}', 502)
                if r_mode:
                    async with self.sess.post(
                        QQ_API + '/api/music/radio/audio_mode',
                        json={'mode': r_mode},
                        timeout=aiohttp.ClientTimeout(total=4, sock_connect=2),
                    ) as rr:
                        if rr.status != 200:
                            raise ApiError('切换电台音效模式失败', 502)
                if p_mode:
                    async with self.sess.post(
                        QQ_API + '/api/music/control',
                        json={'action': p_mode, 'source': 'admin'},
                        timeout=aiohttp.ClientTimeout(total=4, sock_connect=2),
                    ) as rp:
                        if rp.status != 200:
                            raise ApiError('切换默认播放模式失败', 502)
                sleep_plg_on = _ts_plugins is None or bool(_ts_plugins.is_plugin_enabled('sleep'))
                if sleep_plg_on and (wake_on is not None or wake_t is not None):
                    wb = {'action': 'wake'}
                    if wake_on is not None:
                        wb['on'] = wake_on
                    if wake_t is not None:
                        wb['time'] = wake_t
                    async with self.sess.post(
                        QQ_API + '/api/music/sleep_session',
                        json=wb,
                        timeout=aiohttp.ClientTimeout(total=4, sock_connect=2),
                    ) as rw:
                        if rw.status != 200:
                            try:
                                rj_w = json.loads((await read_resp_bounded(rw, 16384)).decode('utf-8'))
                            except (ValueError, UnicodeDecodeError):
                                rj_w = {}
                            raise ApiError(str((rj_w if isinstance(rj_w, dict) else {}).get('error') or '保存晨间温柔叫醒设置失败'), 400 if rw.status < 500 else 502)
                if sleep_plg_on and sleep_vol is not None:
                    async with self.sess.post(
                        QQ_API + '/api/music/sleep_session',
                        json={'action': 'default_volume', 'volume': sleep_vol},
                        timeout=aiohttp.ClientTimeout(total=4, sock_connect=2),
                    ) as rs:
                        if rs.status != 200:
                            try:
                                rj_s = json.loads((await read_resp_bounded(rs, 16384)).decode('utf-8'))
                            except (ValueError, UnicodeDecodeError):
                                rj_s = {}
                            raise ApiError(str((rj_s if isinstance(rj_s, dict) else {}).get('error') or '保存助眠音量失败'), 400 if rs.status < 500 else 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '大屏 QQ 音乐服务'), 502)
            log.info('settings/extra qq_quality: quality=%s radio=%s', q_lvl, r_mode or '-')
            return jok(note='已保存，马上生效', **(await self._full_settings()))

        source = d.get('monitor_source')
        if source is not None and source not in ('nezha', 'kuma', 'both'):
            raise ApiError('请选择监控数据源')
        edit_host = source != 'kuma' and 'nezha_host' in d
        edit_proxy = source != 'kuma' and 'nezha_proxy' in d
        if source is None and not (edit_host or edit_proxy):
            raise ApiError('请指定要修改的监控设置')
        nz_host = _nezha_origin(d.get('nezha_host')) if edit_host else ''
        nz_name = (urllib.parse.urlsplit(nz_host).hostname or '').rstrip('.')
        with contextlib.suppress(ValueError):
            _nz_ip = ipaddress.ip_address(nz_name.split('%', 1)[0])
            _nz_ip = getattr(_nz_ip, 'ipv4_mapped', None) or _nz_ip
            if _nz_ip.is_loopback or _nz_ip.is_reserved:
                nz_name = 'localhost'
        if nz_name == 'localhost' or nz_name.endswith('.localhost'):   # 监控程序不收这种地址，存了也不会生效
            raise ApiError('面板地址要填别的机器能打开的那个，不能填 127.0.0.1')
        nz_prx = str(d.get('nezha_proxy') or '').strip() if edit_proxy else ''
        if nz_prx.lower().startswith(('socks5://', 'socks5h://')):
            # thinksmart-monitor 使用原生 aiohttp（仅支持 HTTP 代理协议；Clash 7890 为 HTTP+SOCKS 混合端口）
            nz_prx = 'http://' + nz_prx.split('://', 1)[1]
        if nz_prx:
            check_safe_url(nz_prx, '哪吒 HTTP 代理地址', allow_empty=False, schemes=('http', 'https'), allow_local_proxy=True)

        def _write():
            with self.cfg_lock:
                mcfg = _monitor_config_for_write()
                if source is not None:
                    if source in ('kuma', 'both'):
                        mcfg['kuma'] = _kuma_settings(d, mcfg)
                    elif d.get('forget_kuma') is True:
                        mcfg.pop('kuma', None)
                    mcfg['monitor_source'] = source
                if edit_host and nz_host:
                    mcfg['nezha_host'] = nz_host
                elif edit_host:
                    mcfg.pop('nezha_host', None)   # 清空就是不指定，别把示例网址当成真的存进去
                if edit_proxy:
                    mcfg['nezha_proxy'] = nz_prx
                if len(json.dumps(mcfg, ensure_ascii=False).encode()) > 16384:
                    raise ApiError('监控配置过大，已保留原配置')
                write_private_json(MONITOR_STATE / 'config.json', mcfg)

        await asyncio.get_running_loop().run_in_executor(None, _write)
        log.info('settings/extra updated: monitor source=%s', source or 'unchanged')
        if _display_api_base() == MONITOR_API:
            with contextlib.suppress(Exception):   # 叫监控程序现在就去连新地址，不用等有人打开那一页
                async with self.sess.get(MONITOR_API + '/api/state', timeout=aiohttp.ClientTimeout(total=2)) as r:
                    await read_resp_bounded(r, 1048576)
        return jok(note='已保存，马上生效', **(await self._full_settings()))

    async def get_timezones(self, request):
        q = (request.query.get('q') or '').strip()[:64]
        if _ts_tz is None:
            cur = {'timezone': 'Asia/Shanghai', 'label': '北京 / 上海', 'country': '中国', 'offset': 'UTC+08:00', 'dst': False, 'china_holiday': True, 'local_time': ''}
            return jok(current=cur, items=[])
        items = _ts_tz.search_timezones(q, limit=30) if q else _ts_tz.list_major_timezones()
        return jok(current=_ts_tz.format_tz_info(), items=items)

    async def get_screen_log(self, _request):
        """亮屏记录，新的在前：屏幕什么时候亮、什么时候灭、是谁弄的（管屏幕的 idle-blanker 记的）。"""
        def _read():
            rows = []
            with contextlib.suppress(OSError):
                for line in (MONITOR_STATE / 'screen-log.jsonl').read_text('utf-8', 'replace').splitlines():
                    with contextlib.suppress(ValueError, TypeError, KeyError):
                        d = json.loads(line)
                        rows.append({'t': int(d['t']), 's': str(d['s'])[:8], 'by': str(d.get('by') or '')[:24]})
            return rows[-600:][::-1]
        return jok(items=await asyncio.get_running_loop().run_in_executor(None, _read))

    async def _push_display(self, auto_b: bool, b_lvl: int | None):
        """推送亮度或环境光自动感光开关到大屏显示控制接口（失败时回落至客户端直接设亮度）。"""
        disp_body = {'auto': True} if auto_b else {'level': b_lvl}
        disp_ok = False
        ack_disp = None
        disp_warn = ''
        disp_base = _display_api_base()
        for base_u in ([disp_base, CLIENT_API] if disp_base != CLIENT_API else [CLIENT_API]):
            if disp_ok:
                break
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    base_u + '/api/display',
                    json=disp_body,
                    headers={'Origin': base_u},
                    timeout=aiohttp.ClientTimeout(total=2.5),
                ) as r:
                    raw_d = await read_resp_bounded(r, 16384)
                    dj = {}
                    with contextlib.suppress(Exception):
                        dj = json.loads(raw_d.decode('utf-8'))
                    if r.status == 200 and isinstance(dj, dict):
                        disp_ok = True
                        ack_disp = dj
                    elif r.status == 400 and isinstance(dj, dict):
                        disp_ok = True
                        disp_warn = str(dj.get('error') or '当前暂无环境光读数，请先手动调节亮度')[:80]
        if not disp_ok and not auto_b and b_lvl is not None:
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    CLIENT_API + '/api/brightness',
                    json={'level': b_lvl},
                    timeout=aiohttp.ClientTimeout(total=2.5),
                ) as resp:
                    await resp.read()
        return disp_ok, ack_disp, disp_warn

    async def save_settings_device(self, request):
        d = await json_body(request, 16384)
        action = str(d.get('action') or '').strip()
        if action == 'live_adjust':
            has_auto = 'auto_brightness' in d
            has_bri = 'brightness' in d
            has_vol = 'volume' in d
            has_avol = 'alarm_volume' in d
            if not (has_auto or has_bri or has_vol or has_avol):
                raise ApiError('没有需要实时调节的项目')

            def _parse_pct(raw):
                if isinstance(raw, bool):
                    raise ApiError('亮度与音量必须是 0~100 的整数')
                try:
                    return max(0, min(100, int(raw)))
                except (TypeError, ValueError):
                    raise ApiError('亮度与音量必须是 0~100 的整数')

            applied = {}
            patch = {}
            disp_warn = ''
            if has_auto or has_bri:
                if has_auto and bool(d.get('auto_brightness')) and not (has_bri and d.get('auto_brightness') is False):
                    want_auto, b_lvl = True, None
                elif has_bri:
                    want_auto, b_lvl = False, _parse_pct(d['brightness'])
                else:
                    prev_cc = await asyncio.get_running_loop().run_in_executor(None, read_json, CLIENT_CFG, {})
                    want_auto = False
                    raw_prev_b = _int_or(prev_cc.get('brightness') if isinstance(prev_cc, dict) else None, 80, 0, 100)
                    b_lvl = 50 if raw_prev_b <= 0 else raw_prev_b
                _disp_ok, ack_disp, disp_warn = await self._push_display(want_auto, b_lvl)
                if isinstance(ack_disp, dict):
                    eff_auto = bool(ack_disp.get('auto', want_auto))
                elif disp_warn and want_auto:
                    eff_auto = False
                else:
                    eff_auto = want_auto
                applied['auto_brightness'] = eff_auto
                if not eff_auto:
                    eff_lvl = (
                        max(0, min(100, int(ack_disp['level'])))
                        if isinstance(ack_disp, dict) and isinstance(ack_disp.get('level'), (int, float))
                        else (None if (disp_warn and want_auto) else b_lvl)
                    )
                    if eff_lvl is not None:
                        applied['brightness'] = eff_lvl
                        if isinstance(ack_disp, dict) or not disp_warn:
                            patch['brightness'] = eff_lvl
                elif isinstance(ack_disp, dict) and isinstance(ack_disp.get('level'), (int, float)):
                    applied['brightness'] = max(0, min(100, int(ack_disp['level'])))
            if has_vol:
                vol = _parse_pct(d['volume'])
                with contextlib.suppress(Exception):
                    async with self.sess.post(
                        CLIENT_API + '/api/volume',
                        json={'volume': vol},
                        timeout=aiohttp.ClientTimeout(total=2.5),
                    ) as resp:
                        await resp.read()
                applied['volume'] = vol
                patch['volume'] = vol
            if has_avol:
                avol = _parse_pct(d['alarm_volume'])
                with contextlib.suppress(Exception):
                    async with self.sess.post(
                        CLIENT_API + '/api/alarm-volume',
                        json={'volume': avol},
                        timeout=aiohttp.ClientTimeout(total=2.5),
                    ) as resp:
                        await resp.read()
                applied['alarm_volume'] = avol
                patch['alarm_volume'] = avol
            if patch:
                def _write_live():
                    with self.cfg_lock:
                        write_client_cfg_patch(patch)
                await asyncio.get_running_loop().run_in_executor(None, _write_live)
            log.info('settings/device live_adjust: %s', applied)
            return jok(applied=applied, warn=disp_warn)
        if action == 'set_timezone':
            tz = str(d.get('timezone') or '').strip()
            if _ts_tz is None or not _ts_tz.is_valid_timezone(tz):
                raise ApiError('无效的时区名称')
            script = os.environ.get('TS_NET_CTL_BIN', '/usr/local/sbin/thinksmart-net-ctl')
            direct = os.geteuid() == 0 or os.environ.get('TS_NET_CTL_DIRECT') == '1'
            if not direct:
                try:
                    async with self.sess.post(
                        CLIENT_API + '/api/settings',
                        json={'part': 'system', 'values': {'action': 'set_timezone', 'timezone': tz}},
                        headers={'Origin': CLIENT_API},
                        timeout=aiohttp.ClientTimeout(total=18, sock_connect=2.0),
                    ) as rc_resp:
                        raw_b = await read_resp_bounded(rc_resp, 65536)
                        rc_json = json.loads(raw_b.decode('utf-8', errors='replace')) if raw_b else {}
                except ApiError:
                    raise
                except Exception as e:
                    raise ApiError(fmt_net_err(e, '系统时区设置助手'), 502)
                if not isinstance(rc_json, dict) or rc_resp.status != 200 or not rc_json.get('ok'):
                    err_s = str((rc_json.get('error') if isinstance(rc_json, dict) else '') or '').strip()
                    st_code = rc_resp.status if rc_resp.status in (400, 409) else 502
                    raise ApiError(err_s[:140] or '设置系统时区失败', st_code)
                if _ts_tz is not None:
                    _ts_tz.invalidate_cache()
                tz_info = ((rc_json.get('system') or {}).get('timezone') if isinstance(rc_json.get('system'), dict) else None) or _ts_tz.format_tz_info(tz)
                note_tz = str(rc_json.get('note') or f'已切换系统时区为 ({tz})')
                log.info('settings/device set_timezone (via client): tz=%s', tz)
                return jok(note=note_tz, timezone=tz_info, **(await self._full_settings()))
            cmd = [script, 'set-timezone']
            raw_in = json.dumps({'timezone': tz}, ensure_ascii=False).encode('utf-8')
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out_b, err_b = await _communicate_bounded(proc, raw_in, 15.0)
            except Exception as e:
                raise ApiError(fmt_net_err(e, '系统时区设置助手'), 502)
            res = None
            out_txt = (out_b or b'').decode('utf-8', errors='replace').strip()
            if out_txt:
                with contextlib.suppress(ValueError):
                    res = json.loads(out_txt.splitlines()[-1])
            if not isinstance(res, dict) or not res.get('ok'):
                err_s = (res.get('error') if isinstance(res, dict) else '') or (err_b or b'').decode('utf-8', errors='replace').strip()
                raise ApiError(err_s[:140] or '设置系统时区失败', 502)
            if _ts_tz is not None:
                _ts_tz.invalidate_cache()
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    CLIENT_API + '/api/alarms/refresh',
                    json={},
                    headers={'Origin': CLIENT_API},
                    timeout=aiohttp.ClientTimeout(total=3, sock_connect=1.5),
                ) as ra:
                    await ra.read()
            label = str(res.get('label') or tz)
            if not res.get('changed'):
                note_tz = f'当前系统时区已经是「{label}」({tz})'
            elif res.get('deferred_reload'):
                note_tz = f'已切换系统时区为「{label}」({tz})，闹钟已重算；通话或投屏结束后大屏将自动刷新'
            else:
                note_tz = f'已切换系统时区为「{label}」({tz})，大屏时钟、日历与闹钟已同步'
            log.info('settings/device set_timezone: tz=%s changed=%s', tz, res.get('changed'))
            return jok(note=note_tz, timezone=res, **(await self._full_settings()))
        if action == 'clear_history':
            mem_only = bool(d.get('memory_only', False))
            cleared = False
            cli_err = None
            try:
                async with self.sess.post(
                    CLIENT_API + '/api/history/clear',
                    json={'memory_only': mem_only},
                    timeout=aiohttp.ClientTimeout(total=5, sock_connect=2),
                ) as r:
                    if r.status == 200:
                        cleared = True
                    else:
                        cli_err = ApiError(f'清除对话历史返回 HTTP {r.status}', 502)
            except Exception as e:
                cli_err = e
            if not cleared:
                ccfg_h = await asyncio.get_running_loop().run_in_executor(None, read_json, CLIENT_CFG, {})
                def_dev = str(d.get('device') or (ccfg_h.get('device_id') if isinstance(ccfg_h, dict) else '') or '').strip()[:64]
                if not def_dev:
                    mem_sq = await asyncio.get_running_loop().run_in_executor(None, _sqlite_read_memory, HUB_DIR / 'data' / 'chat.db', '')
                    def_dev = str(mem_sq.get('device') or 'default').strip()[:64] or 'default'
                merged_c, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)
                clr_u = self._hub_reload_url(merged_c).replace('/kiosk/internal/reload', '/kiosk/chat/clear')
                with contextlib.suppress(Exception):
                    async with self.sess.post(
                        clr_u,
                        json={'device': def_dev, 'memory_only': mem_only},
                        timeout=aiohttp.ClientTimeout(total=4, sock_connect=1.5),
                    ) as rh:
                        rh_j = json.loads((await read_resp_bounded(rh, 32768)).decode('utf-8'))
                        if rh.status == 200 and isinstance(rh_j, dict) and rh_j.get('ok'):
                            cleared = True
                if not cleared:
                    if isinstance(cli_err, ApiError):
                        raise cli_err
                    raise ApiError(fmt_net_err(cli_err or RuntimeError('unreachable'), '机身语音客户端'), 502)
            msg = '已清除大屏长期记忆摘要（保留近期聊天记录）' if mem_only else '已清空大屏全部对话记录与长期记忆'
            log.info('settings/device clear_history: memory_only=%s', mem_only)
            return jok(note=msg, **(await self._full_settings()))

        if action == 'storage_cleanup':
            _HUB_KEEP = {'server.log', 'update-state.json', 'update.exit', 'update.log'}
            _HUB_GZ_RE = re.compile(r'^server\..+\.log\.gz$')

            def _walk_user_tmp():
                freed_u = 0
                removed_u = 0
                now_ts = time.time()
                hub_tmp_dir = HUB_DIR / 'tmp'
                safe_user_dirs = [
                    hub_tmp_dir,
                    Path.home() / '.cache' / 'pip',
                ]
                for ud in safe_user_dirs:
                    try:
                        if not ud.is_dir() or ud.is_symlink():
                            continue
                        gz_keep = set()
                        if ud == hub_tmp_dir:
                            gz_list = []
                            for entry in ud.iterdir():
                                if _HUB_GZ_RE.match(entry.name) and not entry.is_symlink():
                                    with contextlib.suppress(OSError):
                                        st_g = entry.lstat()
                                        if stat.S_ISREG(st_g.st_mode):
                                            gz_list.append((st_g.st_mtime, entry.name, str(entry)))
                            if gz_list:
                                gz_list.sort(key=lambda it: (it[0], it[1]))
                                gz_keep = {it[2] for it in gz_list[-3:]}
                        for dirpath, _dirnames, filenames in os.walk(ud, topdown=False, followlinks=False):
                            for fn in filenames:
                                fp = Path(dirpath) / fn
                                if ud == hub_tmp_dir and (
                                    fn in _HUB_KEEP
                                    or fn.startswith('hotwords-')
                                    or str(fp) in gz_keep
                                ):
                                    continue
                                try:
                                    st = fp.lstat()
                                    if fp.is_symlink() or (ud.name == 'tmp' and now_ts - st.st_mtime < 3600):
                                        continue
                                    sz = st.st_size
                                    fp.unlink(missing_ok=True)
                                    freed_u += sz
                                    removed_u += 1
                                except OSError:
                                    pass
                    except OSError:
                        pass
                return freed_u, removed_u

            freed_user, removed_files = await asyncio.get_running_loop().run_in_executor(None, _walk_user_tmp)

            maint_res = {}
            sock_path = os.environ.get('THINKSMART_STORAGE_MAINT_SOCK', '/run/thinksmart-storage-maint.sock')
            if sock_path and os.environ.get('ADMIN_STORAGE_DIRECT') != '1' and os.path.exists(sock_path):
                with contextlib.suppress(Exception):
                    _rd, _wr = await asyncio.wait_for(asyncio.open_unix_connection(sock_path), timeout=2.0)
                    try:
                        with contextlib.suppress(OSError):
                            _wr.write_eof()
                        _sock_buf = bytearray()
                        while len(_sock_buf) < 65536:
                            _ch = await asyncio.wait_for(_rd.read(8192), timeout=40.0)
                            if not _ch:
                                break
                            _sock_buf.extend(_ch[:65536 - len(_sock_buf)])
                        if _sock_buf:
                            _parsed_s = json.loads(_sock_buf.decode('utf-8', errors='replace').strip().splitlines()[-1])
                            if isinstance(_parsed_s, dict) and _parsed_s.get('ok'):
                                maint_res = _parsed_s
                    finally:
                        with contextlib.suppress(OSError):
                            _wr.close()
            maint_p = self._resolve_storage_maint_script()
            if not maint_res and maint_p is not None:
                cmd_args = (
                    [sys.executable, '-B', str(maint_p), 'prune']
                    if os.environ.get('ADMIN_STORAGE_DIRECT') == '1'
                    else ['sudo', '-n', '/usr/local/sbin/thinksmart-storage-maint', 'prune']
                )
                with contextlib.suppress(Exception):
                    proc = await asyncio.create_subprocess_exec(
                        *cmd_args,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    out_b, _ = await _communicate_bounded(proc, None, 12.0)
                    if proc.returncode == 0 and out_b:
                        parsed_m = json.loads(out_b.decode('utf-8', errors='replace').strip().splitlines()[-1])
                        if isinstance(parsed_m, dict):
                            maint_res = parsed_m

            _STORAGE_CACHE['at'] = 0.0
            _STORAGE_CACHE['data'] = None
            rm_bks = int(maint_res.get('removed_backups') or 0)
            total_freed = freed_user + int(maint_res.get('freed_bytes') or 0)
            freed_mb = round(total_freed / (1024 * 1024), 1)
            parts_n = []
            if rm_bks > 0:
                parts_n.append(f'清理旧同步备份 {rm_bks} 份')
            if removed_files > 0:
                parts_n.append(f'过期临时文件 {removed_files} 个')
            if int(maint_res.get('removed_apt_cache') or 0) > 0:
                parts_n.append('清理 apt 安装与索引缓存')
            if maint_res.get('journal_vacuumed'):
                parts_n.append('压缩系统日志')
            if total_freed > 0:
                parts_n.append(f'共释放约 {freed_mb} MB')
            note_msg = '已' + '、'.join(parts_n) if parts_n else '存储状态良好，暂无可清理的冗余同步备份或过期缓存'
            log.info('settings/device storage_cleanup: rm_bks=%d rm_files=%d freed=%d', rm_bks, removed_files, total_freed)
            return jok(
                note=note_msg,
                cleanup={'removed_backups': rm_bks, 'removed_files': removed_files, 'freed_bytes': total_freed},
                **(await self._full_settings()),
            )

        if action == 'wake_screen':
            lvl = max(15, min(100, _int_or(d.get('level'), 60, 15, 100)))
            disp_base = _display_api_base()
            bases = [disp_base, CLIENT_API] if disp_base != CLIENT_API else [CLIENT_API]
            last_err = None
            woke_ok = False
            for base_u in bases:
                try:
                    async with self.sess.post(
                        base_u + '/api/display/preview',
                        json={'level': lvl},
                        headers={'Origin': base_u},
                        timeout=aiohttp.ClientTimeout(total=3, sock_connect=1.5),
                    ) as r:
                        if r.status == 200:
                            woke_ok = True
                            break
                        last_err = ApiError(f'点亮屏幕背光返回 HTTP {r.status}', 502)
                except Exception as e:
                    last_err = e
            if not woke_ok:
                if isinstance(last_err, ApiError):
                    raise last_err
                raise ApiError(fmt_net_err(last_err, '大屏显示服务'), 502)
            await asyncio.sleep(0.1)
            return jok(note='大屏亮了', **(await self._full_settings()))

        if action == 'reset_device_llm':
            def _clr_ag():
                with self.cfg_lock:
                    ag_p = HUB_DIR / 'data' / 'agent_sessions.json'
                    if ag_p.is_file():
                        ag_d = read_json(ag_p, {})
                        if isinstance(ag_d, dict) and ag_d.get('last_model'):
                            ag_d['last_model'] = {}
                            write_private_json(ag_p, ag_d)

            await asyncio.get_running_loop().run_in_executor(None, _clr_ag)
            await self._notify_hub_reload([], reset_device_llm=True)
            with contextlib.suppress(Exception):
                async with self.sess.post(CLIENT_API + '/api/model', json={'kind': 'default'}, timeout=aiohttp.ClientTimeout(total=2.5)) as r:
                    await r.read()
            log.info('settings/device reset_device_llm')
            return jok(note='已换回默认模型', **(await self._full_settings()))

        if action == 'bt_ctl':
            bt_body = {}
            if 'window' in d:
                bt_body['window'] = bool(d['window'])
            for k in ('disconnect', 'remove'):
                if d.get(k):
                    addr = str(d[k]).strip()[:32]
                    if not re.fullmatch(r'[0-9A-Fa-f:]{11,24}', addr):
                        raise ApiError('蓝牙设备地址格式不对')
                    bt_body[k] = addr
            if not bt_body:
                raise ApiError('缺少蓝牙操作参数')
            try:
                async with self.sess.post(CLIENT_API + '/api/bluetooth', json=bt_body, timeout=aiohttp.ClientTimeout(total=5, sock_connect=2)) as r:
                    rj = json.loads((await read_resp_bounded(r, 16384)).decode('utf-8'))
                    if r.status != 200 or not rj.get('ok'):
                        raise ApiError(str(rj.get('error') or f'蓝牙控制返回 HTTP {r.status}'), 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '机身蓝牙服务'), 502)
            await asyncio.sleep(0.25)
            bt_msg = '已开放蓝牙搜索配对（手机蓝牙里找 ThinkSmart 连接）' if bt_body.get('window') else ('已移除该蓝牙设备' if 'remove' in bt_body else '已断开该蓝牙设备')
            return jok(note=bt_msg, **(await self._full_settings()))

        if action == 'alarm_ctl':
            if d.get('stop_ringing'):
                ep_a, body_a, note_a = '/api/alarms/stop', {}, '已停止大屏响铃'
            elif d.get('snooze'):
                ep_a, body_a, note_a = '/api/alarms/snooze', {}, '已设置贪睡，10 分钟后再响'
            elif d.get('clear_missed'):
                ep_a, body_a, note_a = '/api/alarms/missed/clear', {}, '已清除漏响闹钟提示'
            elif 'delete_id' in d:
                raw_aid = d.get('delete_id')
                if isinstance(raw_aid, bool):
                    raise ApiError('闹钟编号格式不对')
                try:
                    aid = int(raw_aid)
                except (TypeError, ValueError, OverflowError):
                    raise ApiError('闹钟编号格式不对')
                ep_a, body_a, note_a = '/api/alarms/delete', {'id': aid}, '已删除该闹钟 / 提醒'
            else:
                raise ApiError('缺少闹钟操作参数')
            try:
                async with self.sess.post(CLIENT_API + ep_a, json=body_a, timeout=aiohttp.ClientTimeout(total=4, sock_connect=2)) as r:
                    rj = json.loads((await read_resp_bounded(r, 16384)).decode('utf-8'))
                    if r.status != 200 or not rj.get('ok'):
                        raise ApiError(str(rj.get('error') or f'闹钟控制返回 HTTP {r.status}'), 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '机身闹钟服务'), 502)
            await asyncio.sleep(0.15)
            return jok(note=note_a, **(await self._full_settings()))

        if action == 'abort_voice':
            try:
                async with self.sess.post(CLIENT_API + '/api/abort', json={}, timeout=aiohttp.ClientTimeout(total=4, sock_connect=2)) as r:
                    if r.status != 200:
                        raise ApiError(f'打断语音播报返回 HTTP {r.status}', 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '机身语音客户端'), 502)
            await asyncio.sleep(0.15)
            return jok(note='已让小智停下', **(await self._full_settings()))

        if action == 'stop_desk_timer':
            try:
                async with self.sess.post(
                    HOME_API + '/api/home/timer',
                    json={'action': 'stop'},
                    headers={'Host': '127.0.0.1:8095'},
                    timeout=aiohttp.ClientTimeout(total=4, sock_connect=2),
                ) as r:
                    if r.status != 200:
                        raise ApiError(f'关闭桌面计时器返回 HTTP {r.status}', 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '大屏首页服务'), 502)
            await asyncio.sleep(0.1)
            return jok(note='已关闭大屏桌面计时器', **(await self._full_settings()))

        if action == 'reboot_device':
            await self._need_client_idle()
            ic_busy = False
            with contextlib.suppress(Exception):
                async with self.sess.get(
                    INTERCOM_API + '/api/intercom/status',
                    headers={'X-Intercom-Msg': '1'},
                    timeout=aiohttp.ClientTimeout(total=1.2, sock_connect=0.8),
                ) as ir:
                    if ir.status == 200:
                        ij = json.loads((await read_resp_bounded(ir, 16384)).decode('utf-8'))
                        if isinstance(ij, dict) and ij.get('in_call'):
                            ic_busy = True
            if ic_busy:
                raise ApiError('当前正在视频通话中，请挂断后再重启设备', 409)
            try:
                async with self.sess.post(
                    CLIENT_API + '/api/settings',
                    json={'part': 'system', 'values': {'action': 'reboot'}},
                    headers={'Origin': CLIENT_API},
                    timeout=aiohttp.ClientTimeout(total=6, sock_connect=2),
                ) as r:
                    rj = json.loads((await read_resp_bounded(r, 16384)).decode('utf-8'))
                    if r.status == 409:
                        raise ApiError(str(rj.get('error') or '大屏正在对话或响铃中，请稍后再试'), 409)
                    if r.status != 200 or not rj.get('ok'):
                        raise ApiError(str(rj.get('error') or f'整机重启返回 HTTP {r.status}'), 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '机身控制服务'), 502)
            log.info('settings/device reboot_device dispatched')
            return jok(note='大屏正在重启，大约 1 分钟后回来')


        if action == 'reload_hub':
            note_r = await self._notify_hub_reload(['LLM', 'TTS', 'ASR', 'VAD', 'Intent'])
            return jok(note=note_r or '已保存，马上生效', **(await self._full_settings()))

        if action in ('restart_client', 'restart_hub', 'restart_xiaozhi'):
            await self._need_client_idle()
            hub_err = None
            if action != 'restart_client':
                try:
                    await self._restart_hub_svc()
                except ApiError as e:
                    if action == 'restart_hub' or e.status == 409:
                        raise
                    hub_err = e      # 主程序没回应，语音这边照样重启
            if action != 'restart_hub':
                await self._restart_client_svc()
            await asyncio.sleep(0.4)
            note = '语音重启好了，但小智的主程序没有回应；还是不行就点「重启大屏」' if hub_err else '小智正在重启，大约 15 秒'
            return jok(note=note, **(await self._full_settings()))

        has_disp = 'auto_brightness' in d or 'brightness' in d
        auto_b = bool(d.get('auto_brightness', True))
        try:
            b_lvl = max(0, min(100, int(d.get('brightness', 100))))
            vol = max(0, min(100, int(d['volume']))) if d.get('volume') is not None else None
            avol = max(0, min(100, int(d['alarm_volume']))) if d.get('alarm_volume') is not None else None
        except (TypeError, ValueError):
            raise ApiError('亮度与音量必须是 0~100 的整数')
        atone = str(d.get('alarm_tone') or 'coffee').strip()
        if atone not in ALARM_TONE_IDS:
            raise ApiError('不支持这个闹钟铃声')
        prev_cc = await asyncio.get_running_loop().run_in_executor(None, read_json, CLIENT_CFG, {})
        if not isinstance(prev_cc, dict):
            prev_cc = {}
        rules, pending = {}, {}
        retrying_display = False
        for key, (normalize, path) in _IDLE_RULES.items():
            if key not in d:
                continue
            if not isinstance(d[key], dict):
                raise ApiError('屏幕设置格式不正确')
            base = stored_rule(normalize, prev_cc.get(key))
            changes = {k: v for k, v in d[key].items() if k in base}
            if not changes:
                continue
            try:
                normalize(base, changes)
            except ValueError as exc:
                raise ApiError(str(exc))
            if key == 'screensaver' and changes.get('style') == base['style']:
                changes.pop('style')
            if changes:
                rules[path] = (key, changes)
                # Fallback for an offline client. Preserve fields absent from an older page.
                pending[key] = changes

        bt_en = bool(d.get('bluetooth', True))
        has_ap = 'airplay' in d and isinstance(d.get('airplay'), bool)

        prev_bt = bool(prev_cc.get('bluetooth', True)) if isinstance(prev_cc, dict) else True
        prev_ap = prev_cc.get('airplay') if isinstance(prev_cc, dict) and isinstance(prev_cc.get('airplay'), bool) else None
        ap_en = bool(d['airplay']) if has_ap else (prev_ap if isinstance(prev_ap, bool) else True)
        prev_vol = prev_cc.get('volume') if isinstance(prev_cc, dict) and isinstance(prev_cc.get('volume'), int) and not isinstance(prev_cc.get('volume'), bool) else None

        # 1) Push display first (:8092 requires single-key body + Origin; if monitor plugin is disabled, target :8090 directly)
        ack_disp, disp_warn = None, ''
        if has_disp:
            _, ack_disp, disp_warn = await self._push_display(auto_b, None if auto_b else b_lvl)

        # 2) Push client endpoints sequentially on loopback (<10ms total, avoiding concurrent config.json writes)
        cli_steps = []
        if vol is not None and (prev_vol is None or prev_vol != vol or d.get('force_volume')):
            cli_steps.append(('/api/volume', {'volume': vol}, 2.5))
        if avol is not None:
            cli_steps.append(('/api/alarm-volume', {'volume': avol}, 2.5))
        if 'alarm_tone' in d:
            cli_steps.append(('/api/alarm-tone', {'tone': atone}, 2.5))
        cli_steps.extend((path, changes, 3.0) for path, (_, changes) in rules.items())
        if ('bluetooth' in d and bt_en != prev_bt) or d.get('force_bluetooth'):
            cli_steps.append(('/api/bluetooth', {'enabled': bt_en}, 5.0))

        for path_s, body_s, t_sec in cli_steps:
            try:
                async with self.sess.post(
                    CLIENT_API + path_s,
                    json=body_s,
                    timeout=aiohttp.ClientTimeout(total=t_sec),
                ) as resp:
                    raw = await read_resp_bounded(resp, 16384)
                    if path_s in rules:
                        key, _ = rules[path_s]
                        try:
                            result = json.loads(raw)
                        except (ValueError, UnicodeDecodeError) as exc:
                            raise ApiError('屏幕设置未确认，请刷新后重试') from exc
                        if not isinstance(result, dict):
                            raise ApiError('屏幕设置未确认，请刷新后重试')
                        if resp.status != 200 or result.get('ok') is False:
                            raise ApiError(result.get('error') or '屏幕设置未保存')
                        if isinstance(result.get(key), dict):
                            # Client has persisted the merge under its own lock. Do not
                            # overwrite a subsequent touch-screen edit from the browser.
                            pending.pop(key, None)
                            retrying_display |= result.get('pending') is True
            except ApiError:
                raise
            except (asyncio.TimeoutError, aiohttp.ClientError, OSError, ValueError):
                pass

        # 2026-12-19 Claude：以前只要配置里还没有 airplay（或和勾选不同）就照勾选去开关 AirPlay，
        # 而勾选框跟的是「此刻是否在运行」，改铃声、息屏时顺手一保存就可能把 AirPlay 关掉并写进配置。
        # 现在只有用户真的改了这个勾选（页面带 force_airplay）才去切换和保存。
        if 'speaker_only' in d:
            if type(d['speaker_only']) is not bool:
                raise ApiError('音箱模式参数无效')
            try:
                async with self.sess.post(CLIENT_API + '/api/airplay',
                                          json={'speaker_only': d['speaker_only']},
                                          timeout=aiohttp.ClientTimeout(total=25)) as resp:
                    result_ap = json.loads(await read_resp_bounded(resp, 8192))
                    if not isinstance(result_ap, dict):
                        raise ApiError('音箱模式未确认，请刷新后重试')
                    if resp.status != 200 or not result_ap.get('ok'):
                        raise ApiError(result_ap.get('error') or '音箱模式切换失败')
            except (asyncio.TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
                raise ApiError('音箱模式未确认，请刷新后重试') from exc
        ap_changed = has_ap and bool(d.get('force_airplay'))
        ap_persist = ap_changed
        ap_warn = ''
        if ap_changed:
            try:
                async with self.sess.post(
                    CLIENT_API + '/api/airplay',
                    json={'enabled': ap_en},
                    timeout=aiohttp.ClientTimeout(total=18.0),
                ) as resp:
                    raw_ap = await read_resp_bounded(resp, 8192)
                    aj = {}
                    with contextlib.suppress(Exception):
                        aj = json.loads(raw_ap.decode('utf-8'))
                    if resp.status != 200 or (isinstance(aj, dict) and aj.get('ok') is False):
                        ap_persist = False
                        ap_warn = str((aj.get('error') if isinstance(aj, dict) else '') or f'HTTP {resp.status}')[:80]
            except (asyncio.TimeoutError, TimeoutError):
                ap_persist = False
                ap_warn = '切换超时，请稍后重试'
            except Exception:
                # Offline local-config mode: allow persisting preference for next startup
                pass

        # 3) Persist after HTTP handlers finish so offline mode & mock tests stay consistent without file races
        def _write():
            with self.cfg_lock:
                patch = dict(pending)
                if 'alarm_tone' in d:
                    patch['alarm_tone'] = atone
                if 'bluetooth' in d:
                    patch['bluetooth'] = bt_en
                if ap_persist:
                    patch['airplay'] = ap_en
                    patch['airplay_pref_v'] = 2
                if avol is not None:
                    patch['alarm_volume'] = avol
                if has_disp and not auto_b:
                    patch['brightness'] = b_lvl
                write_client_cfg_patch(patch)

        await asyncio.get_running_loop().run_in_executor(None, _write)
        snap = await self._full_settings()
        if isinstance(ack_disp, dict):
            snap['device']['auto_brightness'] = bool(ack_disp.get('auto', auto_b))
            if not snap['device']['auto_brightness'] and isinstance(ack_disp.get('level'), (int, float)):
                snap['device']['brightness'] = max(0, min(100, int(ack_disp['level'])))
        warns = []
        if pending:
            warns.append('设备端未确认，屏幕设置将在客户端重启后生效')
        if retrying_display:
            warns.append('正在重试同步到屏幕')
        if disp_warn:
            warns.append(f'自动亮度：{disp_warn}')
        if ap_warn:
            warns.append(f'AirPlay：{ap_warn}')
        note_s = f'已保存（{"；".join(warns)}）' if warns else '已保存，马上生效'
        log.info('settings/device updated: display=%s vol=%s bt=%s', (auto_b, b_lvl) if has_disp else '-', vol, bt_en)
        return jok(note=note_s, **snap)

    async def _nezha_live_count(self, origin: str, proxy) -> int:
        """大屏上的数据从面板的 WebSocket 来：真的连一次，数一数第一帧里有几台服务器。"""
        ws = await self.sess.ws_connect('ws' + origin[4:] + '/api/v1/ws/server', origin=origin, proxy=proxy, max_msg_size=1048576)
        try:
            msg = await ws.receive()
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise ValueError('no frame')
            j = json.loads(msg.data)
            servers = j.get('servers') if isinstance(j, dict) else None
            return len(servers) if isinstance(servers, list) else 0
        finally:
            # 哪吒只管发，不回应「关闭」。默认要等它 10 秒，那时上面早就超时，好好的面板会被说成收不到
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(ws.close(), 0.2)

    async def _test_nezha(self, d, t0):
        mcfg = await asyncio.get_running_loop().run_in_executor(None, read_json, MONITOR_STATE / 'config.json', {})
        if not isinstance(mcfg, dict):
            mcfg = {}
        raw_h = d['nezha_host'] if 'nezha_host' in d else (mcfg.get('nezha_host') or DEFAULT_NEZHA_HOST)
        nz_h = _nezha_origin(raw_h)
        if _is_example_panel(nz_h):
            raise ApiError('先填上哪吒面板的地址')
        raw_p = str(d['nezha_proxy'] if 'nezha_proxy' in d else (mcfg['nezha_proxy'] if 'nezha_proxy' in mcfg else 'http://127.0.0.1:7890')).strip()
        if raw_p.lower().startswith(('socks5://', 'socks5h://')):
            raw_p = 'http://' + raw_p.split('://', 1)[1]
        nz_p = check_safe_url(raw_p, '哪吒代理地址', schemes=('http', 'https'), allow_local_proxy=True) if raw_p else None
        svc_url = nz_h + '/api/v1/service'
        nz_info = await _verify_outbound_url(svc_url, '哪吒面板地址')
        if nz_p:
            await _verify_outbound_url(nz_p, '哪吒代理地址', allow_local_proxy=True)
        order = [None] if not nz_p or nz_info.get('local') else [nz_p, None]
        svcs, last_err = None, None
        for cand in list(order):
            try:
                async with self.sess.get(svc_url, proxy=cand, allow_redirects=False,
                                         timeout=aiohttp.ClientTimeout(total=8, sock_connect=4)) as r:
                    raw = await read_resp_bounded(r, 1048576)
                    if r.status != 200:
                        if r.status in (301, 302, 303, 307, 308):
                            to = urllib.parse.urlsplit(str(r.headers.get('Location') or ''))
                            last_err = ApiError('面板会自动转到 https，把地址改成 https:// 开头就行' if to.scheme == 'https' and nz_h.startswith('http://')
                                                else '面板把这个网址转走了，请填浏览器最后停在的那个网址', 502)
                        elif r.status in (401, 403, 404):
                            last_err = ApiError(f'这里不是哪吒面板（要 V1 或更新的版本），或者要登录才能看（HTTP {r.status}）', 502)
                        else:
                            last_err = ApiError(f'哪吒面板返回 HTTP {r.status}', 502)
                        if cand and r.status >= 500:
                            continue
                        break
                    try:
                        j = json.loads(raw.decode('utf-8', errors='replace'))
                    except ValueError:
                        j = None
                    if not isinstance(j, dict):
                        last_err = ApiError('这个网址回的不是哪吒面板的数据，看看是不是填错了', 502)
                    elif j.get('success') is False:
                        last_err = ApiError('面板要登录才能看。请在哪吒面板里允许游客访问', 502)
                    else:
                        data = j.get('data') if isinstance(j.get('data'), dict) else {}
                        svcs = len(data.get('services') or {}) if isinstance(data.get('services'), dict) else 0
                        order.remove(cand)
                        order.insert(0, cand)   # 实时数据先走刚才通的那条路
                    break
            except ApiError as ae:
                last_err = ae
                break
            except Exception as e:
                last_err = e
        if svcs is None:
            raise last_err if isinstance(last_err, ApiError) else ApiError(fmt_net_err(last_err or Exception(), '哪吒面板'), 502)
        count, live_err = None, None
        for cand in order:
            try:
                count = await asyncio.wait_for(self._nezha_live_count(nz_h, cand), 6)
                break
            except Exception as e:
                live_err = live_err or e
        if count is None:
            code = getattr(live_err, 'status', None)
            raise ApiError('面板网页能打开，但收不到实时数据' + (f'（HTTP {code}）' if code else '')
                           + '。面板前面如果有反向代理，要让它放行 WebSocket', 502)
        if not count:
            raise ApiError('面板连上了，但没有看到服务器。到哪吒面板看一下，是不是都设成了「对游客隐藏」', 502)
        ms = round((time.monotonic() - t0) * 1000)
        return jok(ms=ms, message=f'能用：{count} 台服务器、{svcs} 个监控项（{"经代理" if cand else "直连"} · {ms} ms）')

    async def test_settings(self, request):
        d = await json_body(request, 32768)
        kind = str(d.get('kind') or '').strip()
        t0 = time.monotonic()
        if kind == 'kuma':
            from thinksmart_kuma import fetch, KumaError
            mcfg = await asyncio.get_running_loop().run_in_executor(None, read_json, MONITOR_STATE / 'config.json', {})
            cfg = _kuma_settings(d, mcfg if isinstance(mcfg, dict) else {})
            try:
                rows = await fetch(cfg)
            except KumaError as exc:
                raise ApiError(str(exc), 502) from None
            ms = round((time.monotonic() - t0) * 1000)
            up = sum(r['status'] == 1 for r in rows)
            return jok(ms=ms, message=f'连接成功，{len(rows)} 个服务中 {up} 个正常 · {ms} ms')
        if kind == 'nezha':
            return await self._test_nezha(d, t0)
        merged, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)

        def _same_origin_url(req_u: str, saved_u: str) -> bool:
            if not req_u or not saved_u:
                return False
            try:
                sa = urllib.parse.urlsplit(str(req_u).strip())
                sb = urllib.parse.urlsplit(str(saved_u).strip())
                pa = sa.port or (443 if sa.scheme.lower() == 'https' else 80)
                pb = sb.port or (443 if sb.scheme.lower() == 'https' else 80)
                return (
                    sa.scheme.lower() == sb.scheme.lower()
                    and (sa.hostname or '').lower() == (sb.hostname or '').lower()
                    and pa == pb
                )
            except ValueError:
                return False

        if kind == 'llm_models':
            vid = str(d.get('vendor') or 'deepseek').strip()
            v = VENDOR_BY_ID.get(vid)
            ent = ((merged.get('LLM') or {}).get(v['entry']) if v else None) or {}
            uf = 'url' if ('url' in ent and 'base_url' not in ent) else 'base_url'
            saved_b = strip_chat_completions_suffix(clean_text_val(ent.get(uf)) or (v['base_url'] if v else ''))
            raw_b = strip_chat_completions_suffix(d.get('base_url') or saved_b)
            b_url = check_safe_url(raw_b, '接口地址')
            ak = str(d.get('api_key') or '').strip()
            if not ak and not d.get('clear_api_key') and not is_placeholder_secret(ent.get('api_key')):
                if _same_origin_url(b_url, saved_b):
                    ak = str(ent.get('api_key')).strip()
                else:
                    raise ApiError('修改接口地址后请重新填写 API Key 再测试')
            b_clean = b_url.rstrip('/')
            if not b_clean.endswith(('/v1', '/v3', '/v4', '/openai')):
                b_clean += '/v1'
            models_url = b_clean + '/models'
            hdrs = {'Accept': 'application/json'}
            if ak:
                hdrs['Authorization'] = f'Bearer {ak}'
                if 'anthropic' in b_clean.lower():
                    hdrs['x-api-key'] = ak
                    hdrs['anthropic-version'] = '2023-06-01'
            _v_models = await _verify_outbound_url(models_url, '接口地址')
            try:
                async with self.sess.get(
                    models_url,
                    headers=hdrs,
                    proxy=_clash_proxy_for_url(models_url, is_local=bool((_v_models or {}).get('local'))),
                    timeout=aiohttp.ClientTimeout(total=12, sock_connect=5),
                    allow_redirects=False,
                ) as r:
                    raw = await read_resp_bounded(r, 4 << 20)      # 大的聚合网关有几百个模型，每个还带一段说明
                    ms = round((time.monotonic() - t0) * 1000)
                    if r.status != 200:
                        msg_s = _redact_err(raw.decode('utf-8', errors='replace'), ak)
                        raise ApiError(f'拉取模型列表返回 HTTP {r.status}：{msg_s[:120]}', 502)
                    j = json.loads(raw.decode('utf-8'))
                    items = j.get('data') if isinstance(j.get('data'), list) else (j.get('models') if isinstance(j.get('models'), list) else [])
                    out_models = {}
                    for it in items:
                        mid = str(it.get('id') or it.get('name') or '').strip() if isinstance(it, dict) else str(it or '').strip()
                        if mid.startswith('models/'):
                            mid = mid[7:]
                        if mid and len(mid) <= 120 and not any(ch.isspace() for ch in mid):
                            out_models[mid] = 1
                            if len(out_models) >= 1000:        # 页面能搜，多给一些，别让人搜不到
                                break
                    if not out_models:
                        raise ApiError('该接口未返回可用模型列表（可直接在上方手动输入模型名称）', 502)
                    return jok(ms=ms, models=list(out_models), message=f'找到 {len(out_models)} 个模型，点一个就选上')
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '大模型列表接口'), 502)

        if kind == 'llm':
            vid = str(d.get('vendor') or 'deepseek').strip()
            v = VENDOR_BY_ID.get(vid)
            ent = ((merged.get('LLM') or {}).get(v['entry']) if v else None) or {}
            uf = 'url' if ('url' in ent and 'base_url' not in ent) else 'base_url'
            saved_b = strip_chat_completions_suffix(clean_text_val(ent.get(uf)) or (v['base_url'] if v else ''))
            raw_b = strip_chat_completions_suffix(d.get('base_url') or saved_b)
            b_url = check_safe_url(raw_b, '接口地址')
            model = str(d.get('model') or clean_text_val(ent.get('model_name')) or '').strip()
            if not model:
                raise ApiError('请先填写模型名称')
            ak = str(d.get('api_key') or '').strip()
            if not ak and not d.get('clear_api_key') and not is_placeholder_secret(ent.get('api_key')):
                if _same_origin_url(b_url, saved_b):
                    ak = str(ent.get('api_key')).strip()
                elif not d.get('base_url'):
                    ak = str(ent.get('api_key')).strip()
                else:
                    raise ApiError('修改接口地址后请重新填写 API Key 再测试')
            if not ak and vid != 'custom':
                raise ApiError('请先填写 API Key')
            b_clean = b_url.rstrip('/')
            if not b_clean.endswith(('/v1', '/v3', '/v4', '/openai')):
                b_clean += '/v1'
            chat_url = b_clean + '/chat/completions'
            hdrs = {'Content-Type': 'application/json'}
            b_low = b_clean.lower()
            m_low = model.lower()
            if ak:
                hdrs['Authorization'] = f'Bearer {ak}'
                if 'anthropic' in b_low:
                    hdrs['x-api-key'] = ak
                    hdrs['anthropic-version'] = '2023-06-01'
            req_body = {
                'model': model,
                'messages': [{'role': 'user', 'content': '请只回复OK两个字母'}],
                'max_tokens': 128,
                'stream': False,
            }
            if 'reasoner' not in m_low:
                if any(dom in b_low for dom in ('anthropic.com', 'deepseek.com', 'bigmodel.cn', 'moonshot.cn', 'volces.com')):
                    req_body['thinking'] = {'type': 'disabled'}
                elif 'aliyuncs.com' in b_low:
                    req_body['enable_thinking'] = False
            _v_chat = await _verify_outbound_url(chat_url, '接口地址')
            try:
                async with self.sess.post(
                    chat_url,
                    json=prepare_chat(req_body),
                    headers=hdrs,
                    proxy=_clash_proxy_for_url(chat_url, is_local=bool((_v_chat or {}).get('local'))),
                    timeout=aiohttp.ClientTimeout(total=22, sock_connect=6),
                    allow_redirects=False,
                ) as r:
                    raw = await read_resp_bounded(r, 131072)
                    ms = round((time.monotonic() - t0) * 1000)
                    if r.status != 200:
                        msg_s = _redact_err(raw.decode('utf-8', errors='replace'), ak)
                        raise ApiError(f'连接返回 HTTP {r.status}：{msg_s[:120]}', 502)
                    j = json.loads(raw.decode('utf-8'))
                    msg_obj = ((j.get('choices') or [{}])[0].get('message') or {})
                    reply = str(msg_obj.get('content') or msg_obj.get('reasoning_content') or 'OK').strip()[:40]
                    return jok(ms=ms, message=f'能用（{ms} ms），它回答：{reply}')
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '大模型接口'), 502)

        if kind == 'tutor_llm':
            llms_t = merged.get('LLM') if isinstance(merged.get('LLM'), dict) else {}
            oa_e = dict(llms_t['OpenAILLM']) if isinstance(llms_t.get('OpenAILLM'), dict) else {}
            ds_e = dict(llms_t['DeepSeekLLM']) if isinstance(llms_t.get('DeepSeekLLM'), dict) else {}
            vd_in = d.get('vendor_drafts') if isinstance(d.get('vendor_drafts'), dict) else {}
            for vid_k, tgt_e in (('openai', oa_e), ('deepseek', ds_e)):
                dr = vd_in.get(vid_k)
                if isinstance(dr, dict):
                    orig_u = strip_chat_completions_suffix(clean_text_val(tgt_e.get('url') or tgt_e.get('base_url'))) or (VENDOR_BY_ID[vid_k]['base_url'] if vid_k in VENDOR_BY_ID else '')
                    if dr.get('base_url'):
                        new_u = str(dr['base_url']).strip()
                        if not _same_origin_url(strip_chat_completions_suffix(new_u), orig_u) and not dr.get('api_key'):
                            tgt_e['api_key'] = ''
                        tgt_e['base_url'] = new_u
                        tgt_e.pop('url', None)
                    if dr.get('model'):
                        tgt_e['model_name'] = str(dr['model']).strip()
                    if dr.get('clear_api_key'):
                        tgt_e['api_key'] = ''
                    elif dr.get('api_key'):
                        tgt_e['api_key'] = str(dr['api_key']).strip()

            def _ep_of(ent_d):
                raw_u = strip_chat_completions_suffix(clean_text_val(ent_d.get('url') or ent_d.get('base_url')))
                if not raw_u:
                    return '', ''
                u_ok = check_safe_url(raw_u, '讲题接口地址').rstrip('/')
                if not u_ok.endswith(('/v1', '/v3', '/v4', '/openai')):
                    u_ok += '/v1'
                k_ok = '' if is_placeholder_secret(ent_d.get('api_key')) else str(ent_d.get('api_key')).strip()
                return u_ok, k_ok

            sel_id = str(((merged.get('selected_module') or {}).get('LLM')) or '').strip()
            sel_e = dict(llms_t[sel_id]) if (sel_id and isinstance(llms_t.get(sel_id), dict)) else {}
            sel_v_obj = VENDOR_BY_ENTRY.get(sel_id)
            if sel_v_obj and isinstance(vd_in.get(sel_v_obj['id']), dict):
                dr_s = vd_in[sel_v_obj['id']]
                orig_su = strip_chat_completions_suffix(clean_text_val(sel_e.get('url') or sel_e.get('base_url'))) or sel_v_obj.get('base_url', '')
                if dr_s.get('base_url'):
                    new_su = str(dr_s['base_url']).strip()
                    if not _same_origin_url(strip_chat_completions_suffix(new_su), orig_su) and not dr_s.get('api_key'):
                        sel_e['api_key'] = ''
                    sel_e['base_url'] = new_su
                    sel_e.pop('url', None)
                if dr_s.get('model'):
                    sel_e['model_name'] = str(dr_s['model']).strip()
                if dr_s.get('clear_api_key'):
                    sel_e['api_key'] = ''
                elif dr_s.get('api_key'):
                    sel_e['api_key'] = str(dr_s['api_key']).strip()
            oa_v1, oa_k = _ep_of(oa_e)
            ds_v1, ds_k = _ep_of(ds_e)
            sel_v1, sel_k = _ep_of(sel_e)
            pri_v1, pri_k = (oa_v1, oa_k) if (oa_v1 and oa_k) else ((sel_v1, sel_k) if (sel_v1 and sel_k) else (ds_v1, ds_k))
            if not pri_v1 or not pri_k:
                raise ApiError('先在「大模型」里填好接口地址和密钥')

            t_prefs = read_json(TUTOR_STATE / 'prefs.json', {})
            tm_p = (t_prefs.get('tutor_models') or {}) if isinstance(t_prefs, dict) else {}
            xz_m = clean_text_val(sel_e.get('model_name'))
            ds_def = clean_text_val(ds_e.get('model_name')) or xz_m or 'deepseek-v4.1-flash-sg'
            typed = lambda f, k: d.get(f) if f in d else tm_p.get(k)
            m_fast = str(typed('fast_model', 'fast') or xz_m or 'gpt-6.1-terra').strip()[:120]
            m_deep = str(typed('deep_model', 'deep') or xz_m or 'gpt-6.1-sol').strip()[:120]
            m_bak = str(typed('backup_model', 'backup') or ds_def).strip()[:120]

            async def _probe_tier(lbl_t: str, mod_t: str):
                t_st = time.monotonic()
                is_ds = bool(mod_t == ds_def or mod_t.lower().startswith('deepseek'))
                u_t, k_t = (ds_v1, ds_k) if (is_ds and ds_v1 and ds_k) else (pri_v1, pri_k)
                cu = u_t + '/chat/completions'
                rb = {'model': mod_t, 'messages': [{'role': 'user', 'content': '只回复OK'}], 'max_tokens': 64, 'stream': False}
                if 'deepseek.com' in cu.lower() and 'reasoner' not in mod_t.lower():
                    rb['thinking'] = {'type': 'disabled'}
                _v_cu = await _verify_outbound_url(cu, '讲题接口地址')
                try:
                    async with self.sess.post(
                        cu, json=prepare_chat(rb), headers={'Authorization': f'Bearer {k_t}', 'Content-Type': 'application/json'},
                        proxy=_clash_proxy_for_url(cu, is_local=bool((_v_cu or {}).get('local'))), timeout=aiohttp.ClientTimeout(total=20, sock_connect=5), allow_redirects=False,
                    ) as rr:
                        raw_t = await read_resp_bounded(rr, 65536)
                        dt_ms = round((time.monotonic() - t_st) * 1000)
                        if rr.status != 200:
                            err_s = _redact_err(raw_t.decode('utf-8', errors='replace'), k_t)[:90]
                            return False, f'{lbl_t} {mod_t} 失败（HTTP {rr.status}：{err_s}）'
                        return True, f'{lbl_t} {mod_t}（{dt_ms}ms）'
                except Exception as ex_t:
                    return False, f'{lbl_t} {mod_t} 异常（{fmt_net_err(ex_t, "讲题接口")}）'

            tier_res = await asyncio.gather(
                _probe_tier('快讲', m_fast),
                _probe_tier('难题', m_deep),
                _probe_tier('备用', m_bak),
            )
            ms_all = round((time.monotonic() - t0) * 1000)
            bad_tiers = [msg for ok_t, msg in tier_res if not ok_t]
            if bad_tiers:
                raise ApiError('；'.join(bad_tiers), 502)
            return jok(ms=ms_all, message='三个模型都能用：' + '、'.join(msg for _, msg in tier_res))

        if kind == 'qweather':
            gw = (merged.get('plugins') or {}).get('get_weather') or {}
            saved_h = normalize_qweather_host(clean_text_val(gw.get('api_host')))
            raw_h = d['api_host'] if 'api_host' in d else saved_h
            host = normalize_qweather_host(raw_h)
            if not host:
                raise ApiError('请填写和风天气 API Host')
            typed_key = str(d.get('api_key') or '').strip()
            key = typed_key
            jwt_tok = ''
            if not typed_key and _has_valid_qweather_jwt():
                jwt_tok = await asyncio.get_running_loop().run_in_executor(None, _mint_admin_qweather_jwt)
            if not key and not d.get('clear_api_key') and not is_placeholder_secret(gw.get('api_key')):
                if saved_h and host.lower() == saved_h.lower():
                    key = str(gw.get('api_key')).strip()
                elif not jwt_tok:
                    raise ApiError('修改和风天气 API Host 后请重新填写 API Key')
            if not key and not jwt_tok:
                raise ApiError('请填写和风天气 API Key')
            city = str(d.get('city') or clean_text_val(gw.get('default_location')) or DEFAULT_HOME_CITY).strip()[:40]
            base_u = f'{QWEATHER_PROTO}://{host}'
            await _verify_outbound_url(base_u, '和风天气 API Host')
            auth_candidates: list[dict[str, str]] = []
            if typed_key:
                auth_candidates.append({'X-QW-Api-Key': typed_key})
            else:
                if jwt_tok:
                    auth_candidates.append({'Authorization': f'Bearer {jwt_tok}'})
                if key:
                    auth_candidates.append({'X-QW-Api-Key': key})
            try:
                loc_id = ''
                loc_nm = city
                last_status = 0
                last_code = ''
                nw = None
                ms = 0
                for idx, hdrs in enumerate(auth_candidates):
                    async with self.sess.get(
                        f'{base_u}/geo/v2/city/lookup',
                        params={'location': city, 'number': 1, 'lang': 'zh'},
                        headers=hdrs,
                        timeout=aiohttp.ClientTimeout(total=12, sock_connect=5),
                        allow_redirects=False,
                    ) as r1:
                        g_raw = json.loads((await read_resp_bounded(r1, 131072)).decode('utf-8'))
                        last_status, last_code = r1.status, str(g_raw.get('code'))
                        if r1.status == 200 and last_code == '200':
                            loc = (g_raw.get('location') or [{}])[0]
                            loc_id = str(loc.get('id') or '')
                            loc_nm = str(loc.get('name') or city)
                        elif idx + 1 < len(auth_candidates) and (r1.status in (401, 403) or last_code in ('401', '403')):
                            continue
                        else:
                            raise ApiError(f"城市查询失败（HTTP {r1.status} / code={g_raw.get('code')}），请检查 API Host 与凭据", 502)
                    if not loc_id:
                        raise ApiError(f"城市查询失败（HTTP {last_status} / code={last_code}），请检查 API Host 与凭据", 502)
                    try:
                        lat, lon = float(loc['lat']), float(loc['lon'])
                    except (KeyError, TypeError, ValueError):
                        raise ApiError('城市坐标不可用', 502) from None
                    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                        raise ApiError('城市坐标不可用', 502)
                    endpoint = f'/weather/v1/current/{lat:.2f}/{lon:.2f}'
                    params = {'lang': 'zh', 'localTime': 'true'}
                    async with self.sess.get(
                        f'{base_u}{endpoint}',
                        params=params,
                        headers=hdrs,
                        timeout=aiohttp.ClientTimeout(total=12, sock_connect=5),
                        allow_redirects=False,
                    ) as r2:
                        w_raw = json.loads((await read_resp_bounded(r2, 131072)).decode('utf-8'))
                        ms = round((time.monotonic() - t0) * 1000)
                        w_code = str(w_raw.get('code'))
                        if r2.status == 200 and isinstance(w_raw.get('temperature'), dict):
                            humidity = w_raw.get('humidity')
                            nw = {'temp': round(float(w_raw['temperature']['value'])),
                                  'text': (w_raw.get('condition') or {}).get('text', ''),
                                  'humidity': round(100 * humidity) if isinstance(humidity, (float, int)) else ''}
                            break
                        if idx + 1 < len(auth_candidates) and (r2.status in (401, 403) or w_code in ('401', '403')):
                            loc_id = ''
                            continue
                        raise ApiError(f"实况拉取失败（code={w_raw.get('code')}）", 502)
                if nw is None:
                    raise ApiError(f"城市查询失败（HTTP {last_status} / code={last_code}），请检查 API Host 与凭据", 502)
                return jok(ms=ms, message=f"{loc_nm}：{nw.get('text', '')} {nw.get('temp', '')}°C · 湿度 {nw.get('humidity', '')}%（{ms} ms）")
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '和风天气接口'), 502)

        if kind == 'voice_weather':
            gw = (merged.get('plugins') or {}).get('get_weather') or {}
            city = str(d.get('city') or clean_text_val(gw.get('location') or gw.get('default_location')) or DEFAULT_HOME_CITY).strip()[:40]
            if not city:
                city = DEFAULT_HOME_CITY
            # Prefer Home's no-key chain, including its built-in coordinates,
            # saved city IDs and upstream rate limits. Older Home builds may
            # not have this internal route yet.
            try:
                async with self.sess.post(
                    HOME_API + '/api/home/weather/free-test', json={'city': city},
                    headers={'Host': '127.0.0.1:8095', 'X-TS-Internal': '1'}, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=18, sock_connect=1),
                ) as resp:
                    if resp.status not in (404, 405):
                        body = json.loads((await read_resp_bounded(resp, 4096)).decode('utf-8'))
                        names = {'open_meteo': 'Open-Meteo', 'met_no': 'MET Norway', 'seven_timer': '7Timer!'}
                        if not isinstance(body, dict) or not body.get('ok') or body.get('source') not in names:
                            raise ApiError('没有找到该城市' if resp.status == 400 else '免费天气源暂时不可用，请稍后重试', 502)
                        label = names[body['source']]
                        if body.get('cached'):
                            label += ' · 缓存'
                        loc_nm = body.get('city') or city
                        if body.get('adm1') and body['adm1'] != loc_nm:
                            loc_nm += f"（{body['adm1']}）"
                        humid = f"，湿度 {body['humidity']}%" if body.get('humidity') else ''
                        ms = round((time.monotonic() - t0) * 1000)
                        return jok(ms=ms, message=f"免 Key 天气可用 · {label} · {loc_nm} {body['text']} {body['temp']}°C{humid}（{ms} ms）")
            except aiohttp.ClientConnectorError:
                pass
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '本机免费天气测试'), 502)
            q_cands = [city]
            for _suf in ('特别行政区', '自治州', '自治县', '新区', '市', '区', '县', '盟', '旗'):
                if city.endswith(_suf) and len(city) - len(_suf) >= 2:
                    q_cands.append(city[:-len(_suf)])
                    break
            prx_om = await asyncio.get_running_loop().run_in_executor(None, _clash_local_proxy, OPEN_METEO_GEO_URL)
            prx_list = (None, prx_om) if prx_om else (None,)
            loc_hit = None
            last_om_err = None
            _skip_fc = frozenset({'AIRP', 'AIRF', 'AIRH', 'RSTN', 'HTL', 'MALL', 'PK'})
            _has_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in city)
            _q_stem = q_cands[-1]
            for cand_p in prx_list:
                got_200 = False
                for qc in q_cands:
                    try:
                        async with self.sess.get(
                            OPEN_METEO_GEO_URL,
                            params={'name': qc, 'count': 8, 'language': 'zh', 'format': 'json'},
                            proxy=cand_p,
                            timeout=aiohttp.ClientTimeout(total=8, sock_connect=4),
                            allow_redirects=False,
                        ) as rg:
                            if rg.status != 200:
                                last_om_err = ApiError(f'地理编码返回 HTTP {rg.status}', 502)
                                continue
                            got_200 = True
                            last_om_err = None
                            gj = json.loads((await read_resp_bounded(rg, 131072)).decode('utf-8', errors='replace'))
                            res_l = [r for r in (gj.get('results') or []) if isinstance(r, dict) and r.get('name') and r.get('latitude') is not None and r.get('longitude') is not None] if isinstance(gj, dict) else []
                            if res_l:
                                settlements = [r for r in res_l if str(r.get('feature_code') or '').upper() not in _skip_fc]
                                pool = settlements or res_l
                                pool.sort(
                                    key=lambda r: (
                                        1 if str(r.get('name') or '').strip() in (city, _q_stem) else 0,
                                        1 if (_has_cjk and str(r.get('country_code') or '').upper() in ('CN', 'HK', 'MO', 'TW')) else 0,
                                        int(r.get('population') or 0) if isinstance(r.get('population'), (int, float)) else 0,
                                    ),
                                    reverse=True,
                                )
                                loc_hit = (pool[0], cand_p)
                                break
                    except Exception as ex_g:
                        last_om_err = ex_g
                if loc_hit or got_200:
                    break
            if not loc_hit:
                if isinstance(last_om_err, ApiError):
                    raise last_om_err
                if last_om_err:
                    raise ApiError(fmt_net_err(last_om_err, 'Open-Meteo 语音天气'), 502)
                raise ApiError(f'未识别到城市「{city}」，请换个常见城市或区县名称', 404)
            loc_obj, used_prx = loc_hit
            lat, lon = loc_obj.get('latitude'), loc_obj.get('longitude')
            loc_nm = str(loc_obj.get('name') or city)
            adm1 = str(loc_obj.get('admin1') or '')
            if adm1 and adm1 != loc_nm:
                loc_nm = f'{loc_nm}（{adm1}）'
            try:
                async with self.sess.get(
                    OPEN_METEO_FORECAST_URL,
                    params={
                        'latitude': lat, 'longitude': lon,
                        'current': 'temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m',
                        'timezone': 'auto',
                    },
                    proxy=used_prx,
                    timeout=aiohttp.ClientTimeout(total=8, sock_connect=4),
                    allow_redirects=False,
                ) as rf:
                    if rf.status != 200:
                        raise ApiError(f'Open-Meteo 预报返回 HTTP {rf.status}', 502)
                    fj = json.loads((await read_resp_bounded(rf, 131072)).decode('utf-8', errors='replace'))
                    if not isinstance(fj, dict) or fj.get('error') is True or not isinstance(fj.get('current'), dict):
                        raise ApiError('Open-Meteo 返回的数据无效', 502)
                    ms = round((time.monotonic() - t0) * 1000)
                    cur_w = fj.get('current') or {}
                    w_desc = _WMO_WEATHER_ZH.get(_int_or(cur_w.get('weather_code'), -1, -1, 99), '实时天气')
                    temp_v = cur_w.get('temperature_2m', '')
                    hum_v = cur_w.get('relative_humidity_2m', '')
                    prx_tag = ' · 经本机代理' if used_prx else ''
                    return jok(ms=ms, message=f"免 Key 天气可用{prx_tag}：{loc_nm} {w_desc} {temp_v}°C，湿度 {hum_v}%（{ms} ms）")
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, 'Open-Meteo 语音天气'), 502)

        if kind == 'web_search':
            ws = (merged.get('plugins') or {}).get('web_search') or {}
            saved_ws_b = clean_text_val(ws.get('base_url')) or 'https://api.deepseek.com/anthropic/v1'
            b_url = check_safe_url(d.get('base_url') or saved_ws_b, '联网搜索地址')
            mod = str(d.get('model') or clean_text_val(ws.get('model')) or 'deepseek-v4-flash').strip()[:80]
            wk = str(d.get('api_key') or '').strip()
            if not wk and not d.get('clear_api_key') and not is_placeholder_secret(ws.get('api_key')) and not ws.get('provider'):
                if _same_origin_url(b_url, saved_ws_b):
                    wk = str(ws.get('api_key')).strip()
                else:
                    raise ApiError('修改联网搜索地址后请重新填写 API Key')
            if not wk:
                raise ApiError('请先填写原生联网搜索 API Key')
            msg_url = anthropic_messages_url(b_url)
            _v_msg = await _verify_outbound_url(msg_url, '联网搜索地址')
            try:
                async with self.sess.post(
                    msg_url,
                    json={
                        'model': mod,
                        'max_tokens': 256,
                        'thinking': {'type': 'disabled'},
                        'tools': [{'type': 'web_search_20250305', 'name': 'web_search', 'max_uses': 1}],
                        'messages': [{'role': 'user', 'content': '用一句话告诉我今天中国北京天气或新闻简讯'}],
                    },
                    headers={'x-api-key': wk, 'anthropic-version': '2023-06-01', 'content-type': 'application/json'},
                    proxy=_clash_proxy_for_url(msg_url, is_local=bool((_v_msg or {}).get('local'))),
                    timeout=aiohttp.ClientTimeout(total=20, sock_connect=5),
                    allow_redirects=False,
                ) as r:
                    raw = await read_resp_bounded(r, 262144)
                    ms = round((time.monotonic() - t0) * 1000)
                    if r.status != 200:
                        txt_e = _redact_err(raw.decode('utf-8', errors='replace'), wk)[:120]
                        if r.status in (401, 403):
                            raise ApiError(f'联网搜索 API Key 无效或无权限（HTTP {r.status}）', 502)
                        if r.status == 402:
                            raise ApiError('联网搜索账户余额不足（HTTP 402）', 502)
                        if r.status == 404:
                            raise ApiError('接口地址不是 Anthropic 协议端点（HTTP 404）', 502)
                        raise ApiError(f'原生搜索接口返回 HTTP {r.status}：{txt_e}', 502)
                    j = json.loads(raw.decode('utf-8'))
                    blocks = j.get('content') if isinstance(j.get('content'), list) else []
                    searched = any(isinstance(b, dict) and b.get('type') in ('server_tool_use', 'web_search_tool_result') for b in blocks)
                    if not searched:
                        raise ApiError('接口未触发 web_search 工具，请确认该地址与模型支持原生联网搜索', 502)
                    return jok(ms=ms, message=f'能用（{mod} · {ms} ms）')
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '原生联网搜索接口'), 502)

        if kind == 'metaso':
            ws = (merged.get('plugins') or {}).get('web_search') or {}
            mk = str(d.get('metaso_key') or '').strip()
            if not mk and not d.get('clear_metaso_key') and not is_placeholder_secret(ws.get('metaso_key')):
                mk = str(ws.get('metaso_key')).strip()
            if not mk:
                raise ApiError('请先填写秘塔 Metaso Key')
            try:
                async with self.sess.post(
                    METASO_TEST_URL,
                    json={'q': '今日要闻', 'scope': 'webpage', 'size': 1},
                    headers={'Authorization': f'Bearer {mk}', 'Accept': 'application/json'},
                    timeout=aiohttp.ClientTimeout(total=15, sock_connect=5),
                    allow_redirects=False,
                ) as r:
                    raw = await read_resp_bounded(r, 131072)
                    ms = round((time.monotonic() - t0) * 1000)
                    if r.status != 200:
                        raise ApiError(f'秘塔接口返回 HTTP {r.status}，请检查 Key 或额度', 502)
                    j = json.loads(raw.decode('utf-8'))
                    cnt = len(j.get('webpages') or j.get('results') or [])
                    return jok(ms=ms, message=f'能用（搜到 {cnt} 条 · {ms} ms）')
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '秘塔接口'), 502)

        if kind == 'amap':
            ws = (merged.get('plugins') or {}).get('web_search') or {}
            ak = str(d.get('amap_key') or '').strip()
            if not ak and not d.get('clear_amap_key') and not is_placeholder_secret(ws.get('amap_key')):
                ak = str(ws.get('amap_key')).strip()
            if not ak:
                raise ApiError('请先填写高德地图 Web 服务 Key')
            city = str(d.get('city') or DEFAULT_HOME_CITY).strip()[:40]
            try:
                async with self.sess.get(
                    AMAP_TEST_URL,
                    params={'address': city, 'key': ak},
                    timeout=aiohttp.ClientTimeout(total=12, sock_connect=5),
                    allow_redirects=False,
                ) as r:
                    j = json.loads((await read_resp_bounded(r, 131072)).decode('utf-8'))
                    ms = round((time.monotonic() - t0) * 1000)
                    if r.status != 200 or str(j.get('status')) != '1':
                        raise ApiError(f"高德返回：{j.get('info') or r.status}（请确认为 Web 服务类型 Key）", 502)
                    geos = j.get('geocodes') or [{}]
                    loc_s = str(geos[0].get('formatted_address') or city)
                    return jok(ms=ms, message=f'能用（{loc_s} · {ms} ms）')
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '高德地图接口'), 502)

        if kind == 'news':
            nn = ((merged.get('plugins') or {}).get('get_news_from_newsnow')) or {}
            src_str = _parse_news_sources(d.get('news_sources') or nn.get('news_sources') or '财联社')
            first_ch = src_str.split(';')[0]
            cid = NEWSNOW_CHANNEL_MAP.get(first_ch, 'cls-telegraph')
            custom_u = str(d['url'] if 'url' in d else (nn.get('url') or '')).strip()
            if custom_u == 'https://newsnow.busiyi.world/api/s?id=':
                custom_u = ''
            _v_news = None
            if custom_u:
                api_base = check_safe_url(custom_u, '自建热榜镜像地址')
                _v_news = await _verify_outbound_url(api_base, '自建热榜镜像地址')
            else:
                api_base = NEWSNOW_API_URL
            agg_err = None
            try:
                async with self.sess.get(
                    api_base + urllib.parse.quote(cid),
                    headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'},
                    proxy=_clash_proxy_for_url(api_base, is_local=bool((_v_news or {}).get('local'))),
                    timeout=aiohttp.ClientTimeout(total=6 if custom_u else 4, sock_connect=3),
                    allow_redirects=False,
                ) as r:
                    raw = await read_resp_bounded(r, 262144)
                    ms = round((time.monotonic() - t0) * 1000)
                    if r.status == 200:
                        j = json.loads(raw.decode('utf-8'))
                        items = j.get('items') if isinstance(j, dict) and isinstance(j.get('items'), list) else []
                        if items:
                            top_t = str((items[0] or {}).get('title') or '').strip()[:30]
                            return jok(ms=ms, message=f'能用：{first_ch}有 {len(items)} 条，第一条「{top_t}」')
                        agg_err = f'「{first_ch}」暂未返回新闻条目'
                    else:
                        agg_err = f'热榜聚合站返回 HTTP {r.status}'
            except Exception as e:
                agg_err = fmt_net_err(e, '热榜聚合接口')
            if custom_u or not NEWSNOW_API_URL.startswith('https://newsnow.busiyi.world'):
                raise ApiError(agg_err or '热榜新闻接口拉取失败', 502)
            # 与小智 get_news_from_newsnow.py 完全一致：聚合站受阻时自动走华尔街见闻 / 新浪 7x24 直连兜底
            fb_targets = (
                [('华尔街见闻直连', 'https://api-one-wscn.awtmt.com/apiv1/content/lives?channel=global-channel&limit=5', 'wscn'),
                 ('新浪 7×24 直连', 'https://zhibo.sina.com.cn/api/zhibo/feed?page=1&page_size=5&zhibo_id=152', 'sina')]
                if cid in ('wallstreetcn-quick', 'gelonghui') else
                [('新浪 7×24 直连', 'https://zhibo.sina.com.cn/api/zhibo/feed?page=1&page_size=5&zhibo_id=152', 'sina'),
                 ('华尔街见闻直连', 'https://api-one-wscn.awtmt.com/apiv1/content/lives?channel=global-channel&limit=5', 'wscn')]
            )
            for fb_lbl, fb_url, fb_kind in fb_targets:
                with contextlib.suppress(Exception):
                    async with self.sess.get(
                        fb_url,
                        headers={'User-Agent': 'Mozilla/5.0'},
                        timeout=aiohttp.ClientTimeout(total=6, sock_connect=3),
                        allow_redirects=False,
                    ) as r2:
                        if r2.status != 200:
                            continue
                        fj = json.loads((await read_resp_bounded(r2, 1048576)).decode('utf-8', errors='replace'))
                        titles = []
                        if fb_kind == 'wscn':
                            for it in (((fj.get('data') or {}).get('items')) or []):
                                if isinstance(it, dict):
                                    t_s = re.sub(r'<[^>]+>', '', str(it.get('title') or it.get('content_text') or it.get('content') or '')).strip()
                                    if t_s:
                                        titles.append(t_s)
                        else:
                            for it in (((((fj.get('result') or {}).get('data') or {}).get('feed') or {}).get('list')) or []):
                                if isinstance(it, dict):
                                    t_s = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', str(it.get('rich_text') or ''))).strip()
                                    if t_s:
                                        titles.append(t_s)
                        if titles:
                            ms = round((time.monotonic() - t0) * 1000)
                            return jok(ms=ms, message=f'能用：{fb_lbl}有 {len(titles)} 条，第一条「{titles[0][:28]}」')
            raise ApiError(agg_err or '热榜与直连快讯均拉取失败，请检查网络', 502)


        if kind == 'asr':
            sel = str(d.get('selected') or 'SherpaXASR').strip()
            if sel == 'SherpaXASR':
                req_md = str(d.get('model_dir') or '').strip()
                shp_a = ((merged.get('ASR') or {}).get('SherpaXASR')) or {}
                if req_md:
                    if len(req_md) > 200 or '\\' in req_md or '\x00' in req_md or os.path.isabs(req_md) or '..' in Path(req_md).parts:
                        raise ApiError('本机离线模型路径格式不对')
                    p = HUB_DIR / req_md
                    try:
                        if not p.resolve().is_relative_to(HUB_DIR.resolve()):
                            raise ApiError('本机离线模型路径超出允许目录')
                    except OSError:
                        raise ApiError('本机离线模型路径不可访问')
                else:
                    req_md, p = self._resolve_sherpa_dir(shp_a)
                known = SHERPA_MODEL_BY_DIR.get(req_md)
                mtype = known['type'] if known else (str(shp_a.get('model_type') or '') if req_md == shp_a.get('model_dir') else '')
                if self._sherpa_ready(p, mtype):
                    return jok(ms=1, message=f'能用（{p.name}）')
                raise ApiError(f'这台大屏上还没有这个离线模型：{p.name}', 404)
            if sel == 'MacASR':
                mac_c = ((merged.get('ASR') or {}).get('MacASR')) or {}
                saved_u = normalize_mac_asr_url(clean_text_val(mac_c.get('base_url'))) if clean_text_val(mac_c.get('base_url')) else ''
                u = normalize_mac_asr_url(d.get('base_url') or clean_text_val(mac_c.get('base_url')))
                mod = str(d.get('model_name') or clean_text_val(mac_c.get('model_name')) or 'Qwen3-ASR-1.7B').strip()[:80]
                ak = str(d.get('api_key') or '').strip()
                if not ak and not d.get('clear_api_key') and not is_placeholder_secret(mac_c.get('api_key')):
                    if saved_u and _same_origin_url(u, saved_u):
                        ak = str(mac_c.get('api_key')).strip()
                    elif d.get('base_url'):
                        raise ApiError('修改语音识别地址后请重新填写 API Key')
                use_prx = bool(d['use_proxy']) if 'use_proxy' in d else bool(mac_c.get('use_proxy', False))
                wav_ping = _wav_wrap_pcm16(b'\x00\x00' * 6400, 16000)
                form = aiohttp.FormData()
                form.add_field('model', mod)
                form.add_field('file', wav_ping, filename='ping.wav', content_type='audio/wav')
                hdrs = {'Authorization': f'Bearer {ak}'} if ak else {}
                await _verify_outbound_url(u, '语音识别接口地址')
                try:
                    async with self.sess.post(
                        u, data=form, headers=hdrs,
                        proxy=(_clash_local_proxy(u) if use_prx else None),
                        timeout=aiohttp.ClientTimeout(total=12, sock_connect=5), allow_redirects=False,
                    ) as r:
                        raw = await read_resp_bounded(r, 65536)
                        ms = round((time.monotonic() - t0) * 1000)
                        if r.status == 200:
                            return jok(ms=ms, message=f'能用（{mod} · {ms} ms）')
                        if r.status in (401, 403):
                            raise ApiError(f'密钥不对（HTTP {r.status}），重新填一次 API Key', 502)
                        if r.status == 404:
                            raise ApiError('语音识别端点不存在（HTTP 404），请检查识别地址', 502)
                        err_s = _redact_err(raw.decode('utf-8', errors='replace'), ak)
                        raise ApiError(f'识别接口报错（HTTP {r.status}）：{err_s[:100]}', 502)
                except ApiError:
                    raise
                except Exception as e:
                    raise ApiError(fmt_net_err(e, '识别接口'), 502)
            if sel == 'DoubaoStreamASRV2':
                db_c = ((merged.get('ASR') or {}).get('DoubaoStreamASRV2')) or {}
                saved_ak = '' if (d.get('clear_api_key') or is_placeholder_secret(db_c.get('api_key'))) else str(db_c.get('api_key')).strip()
                saved_tok = '' if (d.get('clear_access_token') or is_placeholder_secret(db_c.get('access_token'))) else str(db_c.get('access_token')).strip()
                saved_app = clean_text_val(db_c.get('appid'))
                auth_mode = str(d.get('auth_mode') or ('api_key' if saved_ak else 'appid')).strip()
                res_id = str(d.get('resource_id') or clean_text_val(db_c.get('resource_id')) or 'volc.seedasr.sauc.duration').strip()[:64]
                if auth_mode == 'api_key':
                    ak = check_no_ws_secret(d.get('api_key', ''), '豆包 ASR API Key') or saved_ak
                    if not ak:
                        raise ApiError('请先填写豆包语音识别的 API Key')
                    probe_cfg = {'api_key': ak, 'resource_id': res_id}
                else:
                    appid = str(d.get('appid') or '').strip()[:64] or saved_app
                    tok = check_no_ws_secret(d.get('access_token', ''), '豆包 ASR Access Token') or saved_tok
                    if not appid or not tok:
                        raise ApiError('请先填写豆包语音识别的 AppID 与 Access Token')
                    probe_cfg = {'appid': appid, 'access_token': tok, 'resource_id': res_id}
                if os.path.isfile(HUB_PY) and os.path.isfile(HUB_DIR / 'core' / 'providers' / 'asr' / 'doubao_stream.py'):
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            str(HUB_PY), '-B', '-c',
                            'import asyncio, json, sys; '
                            'from core.providers.asr.doubao_stream import check_connection; '
                            'cfg = json.loads(sys.stdin.read()); '
                            'res = asyncio.run(check_connection(cfg)); '
                            'err = res if isinstance(res, str) else ((res.get("error") or res.get("msg") or res.get("message") or ("" if res.get("ok") else json.dumps(res, ensure_ascii=False))) if isinstance(res, dict) else ("" if not res else str(res))); '
                            'print(json.dumps({"err": err or ""}, ensure_ascii=False))',
                            cwd=str(HUB_DIR),
                            stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        out_b, _err_b = await _communicate_bounded(
                            proc, json.dumps(probe_cfg, ensure_ascii=False).encode('utf-8'), 14.0
                        )
                        ms = round((time.monotonic() - t0) * 1000)
                        if proc.returncode == 0 and out_b.strip():
                            res_j = json.loads(out_b.decode('utf-8', errors='replace').splitlines()[-1])
                            if res_j.get('err'):
                                err_db = _redact_err(res_j['err'], saved_ak, saved_tok, probe_cfg.get('api_key', ''), probe_cfg.get('access_token', ''))[:120]
                                raise ApiError(f"豆包识别握手失败：{err_db}", 502)
                            return jok(ms=ms, message=f'能用（{ms} ms）')
                        raise ApiError('豆包流式识别检测异常，请检查网络或配置', 502)
                    except ApiError:
                        raise
                    except asyncio.TimeoutError:
                        raise ApiError('豆包流式识别连接超时，请检查网络或代理设置', 502)
                    except Exception as e:
                        raise ApiError(f'豆包流式识别测试失败：{type(e).__name__}', 502)
                return jok(ms=1, message='密钥格式没问题，保存后对小智说句话试试')
            raise ApiError('不支持的语音识别方案')

        if kind == 'study_vision':
            scfg = read_json(STUDY_STATE / 'config.json', {})
            saved_v = scfg.get('vision_url') if isinstance(scfg, dict) else ''
            v_url = check_safe_url(d.get('vision_url') or saved_v, 'Mac 看图服务地址')
            sec_s = str(d.get('secret') or '').strip()
            if not sec_s and not d.get('clear_secret'):
                if d.get('vision_url') and not _same_origin_url(v_url, saved_v):
                    raise ApiError('换了看图服务地址，要重新填一次密钥再测试')
                sp = STUDY_STATE / 'secret'
                if sp.is_file() and not sp.is_symlink():
                    sec_s = sp.read_text(encoding='utf-8').strip()
            if not re.fullmatch(r'[0-9a-fA-F]{64}', sec_s):
                raise ApiError('请先填写或生成 64 位端到端加密密钥')
            sec_bytes = bytes.fromhex(sec_s)
            sealed = _seal_study_envelope(sec_bytes, {'prompt': '只回复OK', 'max_tokens': 8, 'images_b64': [_TINY_STUDY_JPG_B64]})
            await _verify_outbound_url(v_url, 'Mac 看图服务地址')
            try:
                async with self.sess.post(
                    v_url, json=sealed,
                    timeout=aiohttp.ClientTimeout(total=18, sock_connect=5), allow_redirects=False,
                ) as r:
                    raw = await read_resp_bounded(r, 65536)
                    ms = round((time.monotonic() - t0) * 1000)
                    if r.status == 200:
                        try:
                            rj = json.loads(raw.decode('utf-8'))
                        except Exception:
                            raise ApiError('这个地址不像看图接口，末尾一般是 /study/v1', 502)
                        if isinstance(rj, dict) and all(k in rj for k in ('v', 'ts', 'nonce', 'ct', 'tag')):
                            try:
                                reply = _unseal_study_envelope(sec_bytes, rj, sealed['nonce'])
                            except Exception:
                                raise ApiError('两边的密钥不匹配，把同一把 64 位密钥填到大屏和电脑上', 502)
                            if not reply.get('ok'):
                                raise ApiError(f"接口通了，但看图的模型用不了：{reply.get('error') or '原因不明'}", 502)
                            return jok(ms=ms, message=f'能用，密钥也对得上（{ms} ms）')
                        if isinstance(rj, dict) and rj.get('ok') is True:
                            return jok(ms=ms, message=f'能用，密钥也对得上（{ms} ms）')
                        raise ApiError('这个地址不像看图接口，末尾一般是 /study/v1', 502)
                    if r.status in (401, 403):
                        raise ApiError(f'两边的密钥不匹配（HTTP {r.status}），把同一把 64 位密钥填到大屏和电脑上', 502)
                    if r.status == 404:
                        raise ApiError('这个地址不像看图接口（HTTP 404），末尾一般是 /study/v1', 502)
                    raise ApiError(f'看图接口报错（HTTP {r.status}）：{_redact_err(raw.decode("utf-8", errors="replace"), sec_s)[:100]}', 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '看图接口'), 502)

        if kind == 'study_cloud_vision':
            entry_ov = str(d.get('cloud_llm_entry') or '').strip()[:64]
            if any(ord(ch) < 32 for ch in entry_ov):
                raise ApiError('云端模型条目名称包含非法控制字符')
            try:
                async with self.sess.post(
                    STUDY_API + '/api/study/test-cloud',
                    json={'cloud_llm_entry': entry_ov},
                    timeout=aiohttp.ClientTimeout(total=30, sock_connect=2),
                ) as r:
                    raw = await read_resp_bounded(r, 32768)
                    try:
                        rj = json.loads(raw.decode('utf-8', errors='replace')) if raw else {}
                    except ValueError:
                        rj = {}
                    if r.status == 409:
                        raise ApiError(str((rj if isinstance(rj, dict) else {}).get('error') or '云端看图测试正在进行中，请稍候'), 409)
                    if r.status != 200 or not isinstance(rj, dict) or not rj.get('ok'):
                        err_msg = str((rj if isinstance(rj, dict) else {}).get('error') or f'云端看图测试返回 HTTP {r.status}')
                        raise ApiError(err_msg, 400 if r.status == 400 else 502)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '学习陪伴服务'), 502)
            c_ms = int(rj.get('ms') or 0)
            c_mdl = str(rj.get('model') or '')[:48]
            c_tok = int(rj.get('tokens') or 0)
            c_rep = str(rj.get('reply') or '').strip()[:60]
            tok_part = f' · {c_tok} tok' if c_tok > 0 else ''
            rep_part = f'：{c_rep}' if c_rep else ''
            return jok(ms=c_ms, model=c_mdl, tokens=c_tok,
                       message=f'能用（{c_mdl} · {c_ms} ms{tok_part}）{rep_part}')

        if kind == 'tts_preview':
            txt = re.sub(r'\s+', ' ', str(d.get('text') or '你好，我是家里的小智语音助手，现在声音正常。')).strip()[:120]
            if not txt:
                txt = '你好，我是家里的小智语音助手，现在声音正常。'
            sel = str(d.get('selected') or 'EdgeTTS').strip()
            if sel == 'IndexStreamTTS':
                idx_c = ((merged.get('TTS') or {}).get('IndexStreamTTS')) or {}
                a_url = check_safe_url(d.get('api_url') or clean_text_val(idx_c.get('api_url')), '克隆 TTS 地址')
                voice = str(d.get('voice') or clean_text_val(idx_c.get('voice')) or 'xiaohe').strip()[:64]
                await _verify_outbound_url(a_url, '克隆 TTS 地址')
                try:
                    async with self.sess.post(
                        a_url, json={'text': txt, 'character': voice},
                        timeout=aiohttp.ClientTimeout(total=35, sock_connect=6, sock_read=20), allow_redirects=False,
                    ) as r:
                        pcm = await read_resp_bounded(r, 4 * 1024 * 1024)
                        ms = round((time.monotonic() - t0) * 1000)
                        ct_idx = (r.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                        if r.status != 200 or len(pcm) < 1000:
                            raise ApiError(f'克隆 TTS 返回 HTTP {r.status}（{len(pcm)} 字节）', 502)
                        if pcm[:4] == b'RIFF':
                            wav_b = pcm
                            pcm_bytes = max(0, len(wav_b) - 44)
                        else:
                            if ct_idx.startswith('text/') or any(t in ct_idx for t in ('json', 'html', 'xml')) or pcm.lstrip()[:1] in (b'{', b'[', b'<'):
                                raise ApiError('克隆 TTS 返回了非音频错误体，请检查服务地址与运行状态', 502)
                            if len(pcm) % 2 == 1:
                                pcm = pcm[:-1]
                            pcm_bytes = len(pcm)
                            wav_b = _wav_wrap_pcm16(pcm, 24000)
                        sec = round(max(0.1, pcm_bytes / 48000), 1)
                        return jok(ms=ms, duration=sec, mime='audio/wav',
                                   audio_b64=base64.b64encode(wav_b).decode('ascii'),
                                   message=f'好了（{sec} 秒的声音，用了 {ms} ms）')
                except ApiError:
                    raise
                except Exception as e:
                    raise ApiError(fmt_net_err(e, '克隆 TTS 服务'), 502)

            if sel == 'EdgeTTS':
                edg_c = ((merged.get('TTS') or {}).get('EdgeTTS')) or {}
                ev = str(d.get('voice') or clean_text_val(edg_c.get('voice')) or 'zh-CN-XiaoxiaoNeural').strip()
                if not edge_voice_ok(ev):
                    ev = 'zh-CN-XiaoxiaoNeural'
                e_rate = _int_or(d.get('rate') if 'rate' in d else edg_c.get('rate'), 0, -50, 50)
                e_pitch = _int_or(d.get('pitch') if 'pitch' in d else edg_c.get('pitch'), 0, -50, 50)
                e_vol = _int_or(d.get('volume') if 'volume' in d else edg_c.get('volume'), 50, -50, 100)
                edge_bin = HUB_DIR / '.venv' / 'bin' / 'edge-tts'
                if edge_bin.is_file():
                    tmp_mp3 = STATE_DIR / f'.pv-{secrets.token_hex(4)}.mp3'
                    try:
                        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
                        p = await asyncio.create_subprocess_exec(
                            str(edge_bin), '--voice', ev, f'--rate={e_rate:+}%', f'--pitch={e_pitch:+}Hz', f'--volume={e_vol:+}%',
                            f'--text={txt}', '--write-media', str(tmp_mp3),
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                        await _communicate_bounded(p, None, 20.0)
                        if p.returncode == 0 and tmp_mp3.is_file():
                            mp3_b = tmp_mp3.read_bytes()
                            ms = round((time.monotonic() - t0) * 1000)
                            if len(mp3_b) > 500:
                                return jok(ms=ms, mime='audio/mpeg', audio_b64=base64.b64encode(mp3_b).decode('ascii'),
                                           message=f'好了（{ms} ms）')
                    except (asyncio.TimeoutError, OSError):
                        raise ApiError('本机 EdgeTTS 试听合成超时或失败，请检查网络连通性', 502)
                    finally:
                        with contextlib.suppress(OSError):
                            tmp_mp3.unlink(missing_ok=True)
                if (merged.get('selected_module') or {}).get('TTS') != 'EdgeTTS' or edge_bin.is_file():
                    raise ApiError('本机 EdgeTTS 试听合成失败，请检查网络连通性', 502)

            if sel == 'CosyVoiceSiliconflow':
                cs_c = ((merged.get('TTS') or {}).get('CosyVoiceSiliconflow')) or {}
                mod = str(d.get('model') or clean_text_val(cs_c.get('model')) or 'FunAudioLLM/CosyVoice2-0.5B').strip()[:120]
                voi = str(d.get('voice') or clean_text_val(cs_c.get('voice')) or 'FunAudioLLM/CosyVoice2-0.5B:alex').strip()[:120]
                tok = str(d.get('access_token') or '').strip()
                if not tok and not d.get('clear_access_token') and not is_placeholder_secret(cs_c.get('access_token')):
                    tok = str(cs_c.get('access_token')).strip()
                if not tok:
                    raise ApiError('请先填写硅基流动 API Key 再试听')
                try:
                    async with self.sess.post(
                        SILICONFLOW_TTS_URL,
                        json={'model': mod, 'input': txt, 'voice': voi, 'response_format': 'mp3'},
                        headers={'Authorization': f'Bearer {tok}', 'Content-Type': 'application/json'},
                        timeout=aiohttp.ClientTimeout(total=25, sock_connect=6), allow_redirects=False,
                    ) as r:
                        raw = await read_resp_bounded(r, 4 * 1024 * 1024)
                        ms = round((time.monotonic() - t0) * 1000)
                        ct_cs = (r.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                        is_audio_cs = raw[:4] in (b'RIFF', b'OggS') or raw[:3] == b'ID3' or _has_mpeg_sync(raw[:16])
                        if (
                            r.status != 200
                            or len(raw) < 400
                            or (not is_audio_cs and (ct_cs.startswith('text/') or any(t in ct_cs for t in ('json', 'html', 'xml')) or raw.lstrip()[:1] in (b'{', b'[', b'<')) )
                        ):
                            err_t = _redact_err(raw.decode('utf-8', errors='replace'), tok)[:120]
                            raise ApiError(f'硅基流动 TTS 返回 HTTP {r.status}：{err_t}', 502)
                        mime = 'audio/wav' if raw[:4] == b'RIFF' else 'audio/mpeg'
                        return jok(ms=ms, mime=mime, audio_b64=base64.b64encode(raw).decode('ascii'),
                                   message=f'好了（{ms} ms）')
                except ApiError:
                    raise
                except Exception as e:
                    raise ApiError(fmt_net_err(e, '硅基流动 TTS'), 502)

            if sel == 'OpenAITTS':
                oa_c = ((merged.get('TTS') or {}).get('OpenAITTS')) or {}
                saved_oa_u = clean_text_val(oa_c.get('api_url')) or 'https://api.openai.com/v1/audio/speech'
                a_url = check_safe_url(d.get('api_url') or saved_oa_u, 'OpenAI TTS 地址')
                mod = str(d.get('model') or clean_text_val(oa_c.get('model')) or 'tts-1').strip()[:80]
                voi = str(d.get('voice') or clean_text_val(oa_c.get('voice')) or 'alloy').strip()[:80]
                fmt = str(d.get('format') or clean_text_val(oa_c.get('format')) or 'mp3').strip().lower()
                if fmt not in ('pcm', 'wav', 'mp3'):
                    fmt = 'mp3'
                try:
                    spd = round(max(0.5, min(2.0, _finite_float(d.get('speed') if d.get('speed') is not None else (oa_c.get('speed') if oa_c.get('speed') is not None else 1.0)))), 2)
                except (TypeError, ValueError, OverflowError):
                    spd = 1.0
                ak = str(d.get('api_key') or '').strip()
                if not ak and not d.get('clear_api_key') and not is_placeholder_secret(oa_c.get('api_key')):
                    if _same_origin_url(a_url, saved_oa_u):
                        ak = str(oa_c.get('api_key')).strip()
                    else:
                        raise ApiError('修改 OpenAI TTS 地址后请重新填写 API Key')
                if not ak:
                    if 'api.openai.com' in a_url.lower():
                        raise ApiError('请先填写 OpenAI TTS 的 API Key 再试听')
                    ak = 'local'
                _v_oa = await _verify_outbound_url(a_url, 'OpenAI TTS 地址')
                try:
                    async with self.sess.post(
                        a_url,
                        json={'model': mod, 'input': txt, 'voice': voi, 'response_format': fmt, 'speed': spd},
                        headers={'Authorization': f'Bearer {ak}', 'Content-Type': 'application/json'},
                        proxy=_clash_proxy_for_url(a_url, is_local=bool((_v_oa or {}).get('local'))),
                        timeout=aiohttp.ClientTimeout(total=25, sock_connect=6), allow_redirects=False,
                    ) as r:
                        raw = await read_resp_bounded(r, 4 * 1024 * 1024)
                        ms = round((time.monotonic() - t0) * 1000)
                        ct_oa = (r.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                        if r.status != 200 or len(raw) < 400:
                            err_t = _redact_err(raw.decode('utf-8', errors='replace'), ak)[:120]
                            raise ApiError(f'OpenAI TTS 返回 HTTP {r.status}：{err_t}', 502)
                        if raw[:4] == b'RIFF':
                            mime, out_b = 'audio/wav', raw
                        elif raw[:3] == b'ID3' or _has_mpeg_sync(raw[:16]):
                            mime, out_b = 'audio/mpeg', raw
                        elif raw[:4] == b'OggS':
                            mime, out_b = 'audio/ogg', raw
                        else:
                            if ct_oa.startswith('text/') or any(t in ct_oa for t in ('json', 'html', 'xml')) or raw.lstrip()[:1] in (b'{', b'[', b'<'):
                                err_t = _redact_err(raw.decode('utf-8', errors='replace'), ak)[:120]
                                raise ApiError(f'OpenAI TTS 返回了非音频数据：{err_t}', 502)
                            pcm_b = raw[:-1] if len(raw) % 2 == 1 else raw
                            mime, out_b = 'audio/wav', _wav_wrap_pcm16(pcm_b, 24000)
                        return jok(ms=ms, mime=mime, audio_b64=base64.b64encode(out_b).decode('ascii'),
                                   message=f'好了（{ms} ms）')
                except ApiError:
                    raise
                except Exception as e:
                    raise ApiError(fmt_net_err(e, 'OpenAI TTS'), 502)

            if sel == 'HuoshanDoubleStreamTTSV2' and ((merged.get('selected_module') or {}).get('TTS') != 'HuoshanDoubleStreamTTSV2'):
                raise ApiError('这种声音在网页上放不了，对大屏喊一声小智就能听到', 501)

            # Fallback to XiaoZhi /kiosk/tts when matching the active saved TTS
            kiosk_u = self._hub_reload_url(merged).replace('/kiosk/internal/reload', '/kiosk/tts')
            try:
                async with self.sess.post(
                    kiosk_u, json={'text': txt},
                    timeout=aiohttp.ClientTimeout(total=22, sock_connect=3), allow_redirects=False,
                ) as r:
                    wav_b = await read_resp_bounded(r, 4 * 1024 * 1024)
                    ms = round((time.monotonic() - t0) * 1000)
                    if r.status == 200 and len(wav_b) > 500:
                        return jok(ms=ms, mime='audio/wav', audio_b64=base64.b64encode(wav_b).decode('ascii'),
                                   message=f'好了（{ms} ms）')
                    err_j = {}
                    with contextlib.suppress(Exception):
                        err_j = json.loads(wav_b.decode('utf-8'))
                    raise ApiError(err_j.get('error') or f'当前语音合成暂不支持网页直接试听（HTTP {r.status}），请保存后唤醒设备体验', 501)
            except ApiError:
                raise
            except Exception as e:
                raise ApiError(fmt_net_err(e, '语音合成服务'), 502)

        if kind == 'alarm_tone_preview':
            atone = str(d.get('tone') or 'coffee').strip()
            if atone not in ALARM_TONE_IDS:
                raise ApiError('不支持这个闹钟铃声')
            t_lbl = next((x['label'] for x in ALARM_TONES if x['id'] == atone), atone)
            ogg_fn = ALARM_TONE_FILES.get(atone)
            if ogg_fn:
                ogg_p = CLIENT_SOUNDS_DIR / ogg_fn
                if ogg_p.is_file() and not ogg_p.is_symlink():
                    raw_o = ogg_p.read_bytes()
                    if raw_o:
                        return jok(ms=1, mime='audio/ogg', audio_b64=base64.b64encode(raw_o).decode('ascii'),
                                   message=f'正在放「{t_lbl}」，只在这里响')
            wav_m = await asyncio.get_running_loop().run_in_executor(None, _synth_marimba_wav)
            return jok(ms=2, mime='audio/wav', audio_b64=base64.b64encode(wav_m).decode('ascii'),
                       message=f'正在放「{t_lbl}」，只在这里响')

        raise ApiError('不支持的测试类型')


# ============================== 整机配置备份导出与恢复 ==============================
BACKUP_FORMAT = 'thinksmart-backup-v1'
MAX_BACKUP_IMPORT_BYTES = 32 * 1024 * 1024
MAX_BACKUP_UNPACK_BYTES = 64 * 1024 * 1024
MAX_BACKUP_MEMBERS = 96
MAX_BACKUP_DB_BYTES = 16 * 1024 * 1024
_SANITIZE_KEYS = frozenset({
    'api_key', 'access_token', 'refresh_token', 'secret_key', 'personal_access_token', 'token',
    'password_hash', 'auth_key', 'authorization', 'auth_header_value', 'qweather_key', 'jwt', 'secret',
    'metaso_key', 'amap_key', 'app_id', 'appid', 'api_secret',
    'cookie', 'cookies', 'cookies_str', 'uin', 'user_profile', 'userid', 'nickname', 'avatarurl',
    'musickey', 'pskey', 'p_skey', 'qm_keyst',
    'psrf_qqrefresh_token', 'psrf_qqopenid', 'x-api-key',
    'mobile_entry_url', 'vps_url', 'wan_url', 'nezha_host', 'kuma', 'monitor_source',
})
_BACKUP_MUSE_HOST_KEY_ARC_RE = re.compile(r'^client/muse_ops_keys/host_([a-zA-Z0-9][a-zA-Z0-9._-]{0,31})\.key$')
_BACKUP_URL_CREDS_RE = re.compile(r'((?:https?|wss?)://)[^/\s@]+@([^\s/\'"<>)\]]+)', re.I)


def _is_sensitive_backup_key(k: str) -> bool:
    kl = str(k).lower()
    return (
        kl in _SANITIZE_KEYS
        or kl.endswith(('_key', '_token', '_secret', '_cookie', '_cookies', '_password'))
    )


def _sanitize_obj(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if _is_sensitive_backup_key(kl):
                continue
            if kl == 'headers' and isinstance(v, dict):
                cleaned_h = {
                    hk: hv for hk, hv in v.items()
                    if str(hk).lower() not in ('authorization', 'x-api-key', 'api-key', 'cookie')
                }
                if cleaned_h:
                    out[k] = _sanitize_obj(cleaned_h)
                continue
            out[k] = _sanitize_obj(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_obj(x) for x in obj]
    if isinstance(obj, str):
        return _BACKUP_URL_CREDS_RE.sub(r'\1\2', obj)
    return obj


def _merge_keep_secrets(restored, existing):
    if not isinstance(restored, dict) or not isinstance(existing, dict):
        return restored
    out = copy.deepcopy(restored)
    for k, ev in existing.items():
        kl = str(k).lower()
        if kl == 'headers' and isinstance(ev, dict):
            dst_h = copy.deepcopy(out.get(k)) if isinstance(out.get(k), dict) else {}
            dst_low = {str(dk).lower(): dk for dk in dst_h}
            for hk, hv in ev.items():
                hkl = str(hk).lower()
                if hkl in ('authorization', 'x-api-key', 'api-key', 'cookie') and hv and not is_placeholder_secret(hv):
                    dk = dst_low.get(hkl, hk)
                    if dk not in dst_h or not dst_h[dk] or is_placeholder_secret(dst_h[dk]):
                        dst_h[dk] = copy.deepcopy(hv)
            if dst_h:
                out[k] = dst_h
        elif _is_sensitive_backup_key(k) and ev and not is_placeholder_secret(ev):
            if k not in out or not out[k] or is_placeholder_secret(out[k]):
                out[k] = copy.deepcopy(ev)
        elif (isinstance(ev, str) and isinstance(out.get(k), str)
              and _BACKUP_URL_CREDS_RE.search(ev) and not _BACKUP_URL_CREDS_RE.search(out[k])
              and _BACKUP_URL_CREDS_RE.sub(r'\1\2', ev) == out[k]):
            out[k] = ev
        elif isinstance(ev, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_keep_secrets(out[k], ev)
        elif isinstance(ev, dict) and (k not in out or out.get(k) is None):
            sub = _merge_keep_secrets({}, ev)
            if sub:
                out[k] = sub
        elif isinstance(ev, list) and isinstance(out.get(k), list):
            merged_list = []
            for i, rv in enumerate(out[k]):
                if isinstance(rv, dict):
                    match_ev = None
                    for id_k in ('id', 'name', 'entry', 'server_id'):
                        if rv.get(id_k) not in (None, ''):
                            match_ev = next((x for x in ev if isinstance(x, dict) and x.get(id_k) == rv.get(id_k)), None)
                            break
                    else:
                        if i < len(ev) and isinstance(ev[i], dict) and not any(ev[i].get(ik) not in (None, '') for ik in ('id', 'name', 'entry', 'server_id')):
                            match_ev = ev[i]
                    merged_list.append(_merge_keep_secrets(rv, match_ev) if isinstance(match_ev, dict) else rv)
                elif isinstance(rv, str) and not _BACKUP_URL_CREDS_RE.search(rv):
                    hit_s = next((x for x in ev if isinstance(x, str) and _BACKUP_URL_CREDS_RE.search(x) and _BACKUP_URL_CREDS_RE.sub(r'\1\2', x) == rv), None)
                    merged_list.append(hit_s if hit_s is not None else rv)
                else:
                    merged_list.append(rv)
            out[k] = merged_list
    return out


def _dump_yaml_bytes(data: dict) -> bytes:
    if _yaml is not None:
        txt = _yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=4096)
        return txt.encode('utf-8')
    if os.path.isfile(HUB_PY):
        with contextlib.suppress(Exception):
            proc = subprocess.run(
                [str(HUB_PY), '-B', '-c',
                 'import json, sys; from ruamel.yaml import YAML; y=YAML(typ="safe"); '
                 'y.default_flow_style=False; d=json.loads(sys.stdin.read()); y.dump(d, sys.stdout)'],
                input=json.dumps(data, ensure_ascii=False).encode('utf-8'),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
    return (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def _parse_yaml_bytes(raw: bytes) -> dict:
    txt = raw.decode('utf-8')
    if not txt.strip():
        return {}
    if txt.lstrip().startswith('{'):
        d = json.loads(txt)
        if not isinstance(d, dict):
            raise ValueError('YAML/JSON 顶层必须是字典')
        return d
    if _yaml is not None:
        d = _yaml.load(txt, Loader=getattr(_yaml, 'CSafeLoader', _yaml.SafeLoader))
        if d is None:
            return {}
        if not isinstance(d, dict):
            raise ValueError('YAML 顶层必须是字典')
        return d
    if os.path.isfile(HUB_PY):
        proc = subprocess.run(
            [str(HUB_PY), '-B', '-c',
             'import json, sys; from ruamel.yaml import YAML; y=YAML(typ="safe"); '
             'd=y.load(sys.stdin.read()) or {}; print(json.dumps(d, ensure_ascii=False))'],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=False,
        )
        if proc.returncode == 0:
            d = json.loads(proc.stdout.decode('utf-8'))
            if isinstance(d, dict):
                return d
    raise ValueError('无法解析 YAML 配置文件')


def _backup_specs() -> list[dict]:
    """Return all supported backup/restore entries for sanitized & full modes."""
    hub_data = HUB_DIR / 'data'
    specs = [
        # sanitized + full common config/non-credential state
        {'arc': 'client/config.json', 'module': 'client', 'label': '语音客户端设置',
         'src': CLIENT_CFG, 'target': CLIENT_CFG, 'mode': 0o644, 'kind': 'json_sanitized', 'scopes': ('sanitized',)},
        {'arc': 'client/config.json', 'module': 'client', 'label': '语音客户端设置',
         'src': CLIENT_CFG, 'target': CLIENT_CFG, 'mode': 0o644, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'client/alarms.json', 'module': 'client', 'label': '闹钟与提醒',
         'src': CLIENT_ALARMS_PATH, 'target': CLIENT_ALARMS_PATH, 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'client/muse_policy.json', 'module': 'client', 'label': 'Muse 权限与主动汇报策略',
         'src': CLIENT_CFG.parent / 'muse_policy.json', 'target': CLIENT_CFG.parent / 'muse_policy.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'client/muse_ops.json', 'module': 'client', 'label': 'Muse 运维 SSH 与局域网白名单',
         'src': CLIENT_CFG.parent / 'muse_ops.json', 'target': CLIENT_CFG.parent / 'muse_ops.json', 'mode': 0o600, 'kind': 'json_sanitized', 'scopes': ('sanitized',)},
        {'arc': 'client/muse_ops.json', 'module': 'client', 'label': 'Muse 运维 SSH 与局域网白名单',
         'src': CLIENT_CFG.parent / 'muse_ops.json', 'target': CLIENT_CFG.parent / 'muse_ops.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'client/muse_ops_keys/default_ed25519', 'module': 'client', 'label': 'Muse 本机专属 SSH 私钥',
         'src': CLIENT_CFG.parent / 'muse_ops_keys' / 'default_ed25519', 'target': CLIENT_CFG.parent / 'muse_ops_keys' / 'default_ed25519', 'mode': 0o600, 'kind': 'raw', 'scopes': ('full',)},
        {'arc': 'client/muse_ops_keys/default_ed25519.pub', 'module': 'client', 'label': 'Muse 本机专属 SSH 公钥',
         'src': CLIENT_CFG.parent / 'muse_ops_keys' / 'default_ed25519.pub', 'target': CLIENT_CFG.parent / 'muse_ops_keys' / 'default_ed25519.pub', 'mode': 0o644, 'kind': 'raw', 'scopes': ('full',)},
        {'arc': 'home/config.json', 'module': 'home', 'label': '主页与城市设置',
         'src': HOME_STATE / 'config.json', 'target': HOME_STATE / 'config.json', 'mode': 0o600, 'kind': 'json_sanitized', 'scopes': ('sanitized',)},
        {'arc': 'home/config.json', 'module': 'home', 'label': '主页与城市设置',
         'src': HOME_STATE / 'config.json', 'target': HOME_STATE / 'config.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'home/countdowns.json', 'module': 'home', 'label': '家庭倒数日',
         'src': HOME_STATE / 'countdowns.json', 'target': HOME_STATE / 'countdowns.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'home/kid_schedules.json', 'module': 'home', 'label': '双孩课程表',
         'src': HOME_STATE / 'kid_schedules.json', 'target': HOME_STATE / 'kid_schedules.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'home/vocab_book.json', 'module': 'home', 'label': '英语生词本',
         'src': HOME_STATE / 'vocab_book.json', 'target': HOME_STATE / 'vocab_book.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'home/worldclock.json', 'module': 'home', 'label': '世界时钟城市列表',
         'src': HOME_STATE / 'worldclock.json', 'target': HOME_STATE / 'worldclock.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'home/tide.json', 'module': 'home', 'label': '潮汐收藏站点',
         'src': HOME_STATE / 'tide.json', 'target': HOME_STATE / 'tide.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'home/holidays_extra.json', 'module': 'home', 'label': '自定义节假日调休表',
         'src': HOME_STATE / 'holidays_extra.json', 'target': HOME_STATE / 'holidays_extra.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'home/photos_immich.json', 'module': 'home', 'label': '电子相框 Immich 同步配置',
         'src': HOME_STATE / 'photos' / 'immich.json', 'target': HOME_STATE / 'photos' / 'immich.json', 'mode': 0o600, 'kind': 'json_sanitized', 'scopes': ('sanitized',)},
        {'arc': 'home/photos_immich.json', 'module': 'home', 'label': '电子相框 Immich 同步配置',
         'src': HOME_STATE / 'photos' / 'immich.json', 'target': HOME_STATE / 'photos' / 'immich.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'home/market.json', 'module': 'home', 'label': '金融行情自选与设置',
         'src': HOME_STATE / 'market.json', 'target': HOME_STATE / 'market.json', 'mode': 0o600, 'kind': 'json_sanitized', 'scopes': ('sanitized',)},
        {'arc': 'home/market.json', 'module': 'home', 'label': '金融行情自选与设置',
         'src': HOME_STATE / 'market.json', 'target': HOME_STATE / 'market.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'qqmusic/config.json', 'module': 'qqmusic', 'label': 'QQ 音乐偏好',
         'src': QQ_CFG_DIR / 'config.json', 'target': QQ_CFG_DIR / 'config.json', 'mode': 0o600, 'kind': 'json_sanitized', 'scopes': ('sanitized',)},
        {'arc': 'qqmusic/config.json', 'module': 'qqmusic', 'label': 'QQ 音乐偏好',
         'src': QQ_CFG_DIR / 'config.json', 'target': QQ_CFG_DIR / 'config.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'qqmusic/sleep.json', 'module': 'qqmusic', 'label': '助眠与叫醒配置',
         'src': QQ_CFG_DIR / 'sleep.json', 'target': QQ_CFG_DIR / 'sleep.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'study/config.json', 'module': 'study', 'label': '学习陪伴参数',
         'src': STUDY_STATE / 'config.json', 'target': STUDY_STATE / 'config.json', 'mode': 0o600, 'kind': 'json_sanitized', 'scopes': ('sanitized',)},
        {'arc': 'study/config.json', 'module': 'study', 'label': '学习陪伴参数',
         'src': STUDY_STATE / 'config.json', 'target': STUDY_STATE / 'config.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'tutor/prefs.json', 'module': 'tutor', 'label': 'AI 讲题设置',
         'src': TUTOR_STATE / 'prefs.json', 'target': TUTOR_STATE / 'prefs.json', 'mode': 0o600, 'kind': 'json_sanitized', 'scopes': ('sanitized',)},
        {'arc': 'tutor/prefs.json', 'module': 'tutor', 'label': 'AI 讲题设置',
         'src': TUTOR_STATE / 'prefs.json', 'target': TUTOR_STATE / 'prefs.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'tutor/mistake_book.json', 'module': 'tutor', 'label': '讲题错题本',
         'src': TUTOR_STATE / 'mistake_book.json', 'target': TUTOR_STATE / 'mistake_book.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'monitor/config.json', 'module': 'monitor', 'label': '流量阈值与监控设置',
         'src': MONITOR_STATE / 'config.json', 'target': MONITOR_STATE / 'config.json', 'mode': 0o600, 'kind': 'json_sanitized', 'scopes': ('sanitized',)},
        {'arc': 'monitor/config.json', 'module': 'monitor', 'label': '流量阈值与监控设置',
         'src': MONITOR_STATE / 'config.json', 'target': MONITOR_STATE / 'config.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'monitor/display.json', 'module': 'monitor', 'label': '亮度与显示配置',
         'src': MONITOR_STATE / 'display.json', 'target': MONITOR_STATE / 'display.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'admin/wan_access.json', 'module': 'admin', 'label': '外网访问开关',
         'src': STATE_DIR / 'wan_access.json', 'target': STATE_DIR / 'wan_access.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'hub/.wakeup_words.yaml', 'module': 'hub', 'label': '小智唤醒词覆盖',
         'src': hub_data / '.wakeup_words.yaml', 'target': hub_data / '.wakeup_words.yaml', 'mode': 0o600, 'kind': 'yaml_raw', 'scopes': ('sanitized', 'full')},
        {'arc': 'hub/.mcp_server_settings.json', 'module': 'hub', 'label': 'MCP 工具服务配置',
         'src': hub_data / '.mcp_server_settings.json', 'target': hub_data / '.mcp_server_settings.json', 'mode': 0o600, 'kind': 'json_sanitized', 'scopes': ('sanitized',)},
        {'arc': 'hub/.mcp_server_settings.json', 'module': 'hub', 'label': 'MCP 工具服务配置',
         'src': hub_data / '.mcp_server_settings.json', 'target': hub_data / '.mcp_server_settings.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        # sanitized hub config
        {'arc': 'hub/config.sanitized.yaml', 'module': 'hub', 'label': '小智网关脱敏配置',
         'src': hub_data / '.config.yaml', 'target': hub_data / '.config.yaml', 'mode': 0o600, 'kind': 'yaml_sanitized', 'scopes': ('sanitized',)},
        # full migration items (includes credentials + local chat history / records)
        {'arc': 'hub/.config.yaml', 'module': 'hub', 'label': '小智网关完整配置',
         'src': hub_data / '.config.yaml', 'target': hub_data / '.config.yaml', 'mode': 0o600, 'kind': 'yaml_raw', 'scopes': ('full',)},
        {'arc': 'hub/agent_sessions.json', 'module': 'hub', 'label': 'AI 会话映射',
         'src': hub_data / 'agent_sessions.json', 'target': hub_data / 'agent_sessions.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'admin/auth.json', 'module': 'admin', 'label': '管理后台口令哈希',
         'src': STATE_DIR / 'auth.json', 'target': STATE_DIR / 'auth.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'client/remote-mic.json', 'module': 'client', 'label': '无线麦遥控器配对与按键配置',
         'src': CLIENT_CFG.with_name('remote-mic.json'), 'target': CLIENT_CFG.with_name('remote-mic.json'), 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'hub/chat.db', 'module': 'hub', 'label': '对话记录与长期记忆库',
         'src': hub_data / 'chat.db', 'target': hub_data / 'chat.db', 'mode': 0o600, 'kind': 'sqlite_db', 'scopes': ('full',)},
        {'arc': 'home/message_family.json', 'module': 'home', 'label': '留言板家庭成员',
         'src': HOME_STATE / 'message_family.json', 'target': HOME_STATE / 'message_family.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'home/quick_replies.json', 'module': 'home', 'label': '留言板快捷回复',
         'src': HOME_STATE / 'quick_replies.json', 'target': HOME_STATE / 'quick_replies.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'home/messages.json', 'module': 'home', 'label': '家庭文字留言',
         'src': HOME_STATE / 'messages.json', 'target': HOME_STATE / 'messages.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'home/qweather_jwt.json', 'module': 'home', 'label': '和风天气 JWT 凭据配置',
         'src': QW_CFG_DIR / 'jwt.json', 'target': QW_CFG_DIR / 'jwt.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'home/qweather_ed25519_private.pem', 'module': 'home', 'label': '和风天气 Ed25519 私钥',
         'src': QW_CFG_DIR / 'ed25519-private.pem', 'target': QW_CFG_DIR / 'ed25519-private.pem', 'mode': 0o600, 'kind': 'raw', 'scopes': ('full',)},
        {'arc': 'qqmusic/session.json', 'module': 'qqmusic', 'label': 'QQ 音乐播放队列与进度',
         'src': QQ_CFG_DIR / 'session.json', 'target': QQ_CFG_DIR / 'session.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'study/secret', 'module': 'study', 'label': '学习伴学密封密钥',
         'src': STUDY_STATE / 'secret', 'target': STUDY_STATE / 'secret', 'mode': 0o600, 'kind': 'raw', 'scopes': ('full',)},
        {'arc': 'tutor/history.json', 'module': 'tutor', 'label': '讲题历史记录',
         'src': TUTOR_STATE / 'history.json', 'target': TUTOR_STATE / 'history.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
        {'arc': 'monitor/traffic_ledger.json', 'module': 'monitor', 'label': '月流量统计账本',
         'src': MONITOR_STATE / 'traffic_ledger.json', 'target': MONITOR_STATE / 'traffic_ledger.json', 'mode': 0o600, 'kind': 'json_raw', 'scopes': ('full',)},
    ]
    ops_kdir = CLIENT_CFG.parent / 'muse_ops_keys'
    if ops_kdir.is_dir() and not ops_kdir.is_symlink():
        with contextlib.suppress(OSError):
            for kp in sorted(ops_kdir.glob('host_*.key'))[:16]:
                arc_k = f'client/muse_ops_keys/{kp.name}'
                if _BACKUP_MUSE_HOST_KEY_ARC_RE.fullmatch(arc_k) and _safe_is_regular(kp):
                    specs.append({
                        'arc': arc_k, 'module': 'client', 'label': f'Muse SSH 主机独立私钥 ({kp.stem})',
                        'src': kp, 'target': kp, 'mode': 0o600, 'kind': 'raw', 'scopes': ('full',),
                    })
    return specs


def _has_valid_qweather_jwt() -> bool:
    if os.path.islink(QW_CFG_DIR):
        return False
    jp = QW_CFG_DIR / 'jwt.json'
    kp = QW_CFG_DIR / 'ed25519-private.pem'
    if not (_safe_is_regular(jp) and _safe_is_regular(kp)):
        return False
    d = read_json(jp, None)
    if not isinstance(d, dict):
        return False
    return all(bool(re.fullmatch(r'[A-Za-z0-9_-]{4,64}', str(d.get(f) or '').strip())) for f in ('kid', 'sub', 'iss'))


def _mint_admin_qweather_jwt() -> str:
    if not _has_valid_qweather_jwt():
        return ''
    jp = QW_CFG_DIR / 'jwt.json'
    kp = QW_CFG_DIR / 'ed25519-private.pem'
    d = read_json(jp, None)
    if not isinstance(d, dict):
        return ''
    kid = str(d.get('kid') or '').strip()
    sub = str(d.get('sub') or '').strip()
    iss = str(d.get('iss') or '').strip()
    b64u = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')
    now = int(time.time())
    signing = (
        b64u(json.dumps({'alg': 'EdDSA', 'kid': kid}, separators=(',', ':')).encode('utf-8'))
        + '.'
        + b64u(json.dumps({'iss': iss, 'sub': sub, 'iat': now - 30, 'exp': now + 600}, separators=(',', ':')).encode('utf-8'))
    )
    shm = '/dev/shm' if os.path.isdir('/dev/shm') and not os.path.islink('/dev/shm') else None
    try:
        with tempfile.NamedTemporaryFile(prefix='tsadm-qw-', dir=shm) as tf:
            tf.write(signing.encode('ascii'))
            tf.flush()
            r = subprocess.run(
                ['openssl', 'pkeyutl', '-sign', '-rawin', '-inkey', str(kp), '-in', tf.name],
                capture_output=True,
                timeout=5,
                check=False,
            )
    except (OSError, subprocess.SubprocessError):
        return ''
    if r.returncode != 0 or len(r.stdout) != 64:
        return ''
    return signing + '.' + b64u(r.stdout)


def _safe_is_regular(p: Path) -> bool:
    try:
        st = p.lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _read_spec_export_bytes(spec: dict) -> bytes | None:
    p: Path = spec['src']
    if not _safe_is_regular(p):
        return None
    kind = spec['kind']
    if kind == 'sqlite_db':
        if p.stat().st_size > MAX_BACKUP_DB_BYTES:
            raise ApiError(f'chat.db 超过 {MAX_BACKUP_DB_BYTES // (1024 * 1024)} MB 上限，无法完整导出，请先清理部分历史记录', 413)
        with tempfile.TemporaryDirectory() as td:
            tmp_db = Path(td) / 'chat.db'
            src = sqlite3.connect(f'file:{p}?mode=ro', uri=True, timeout=5.0)
            dst = sqlite3.connect(str(tmp_db))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            return tmp_db.read_bytes()
    if kind == 'yaml_sanitized':
        data = _load_yaml_file(p)
        if not data:
            return None
        return _dump_yaml_bytes(_sanitize_obj(data))
    if kind == 'json_sanitized':
        data = read_json(p, None)
        if data is None:
            return None
        clean = _sanitize_obj(data)
        if spec.get('arc') == 'home/market.json' and isinstance(clean, dict):
            clean = dict(clean)
            clean.pop('key', None)
        return (json.dumps(clean, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    raw = p.read_bytes()
    if spec['mode'] and kind in ('yaml_raw', 'json_raw') and not raw.strip():
        return None
    return raw


def backup_info() -> dict:
    by_mod: dict[str, dict] = {}
    total = 0
    count = 0
    for sp in _backup_specs():
        if 'full' not in sp['scopes']:
            continue
        p: Path = sp['src']
        exists = _safe_is_regular(p)
        sz = p.stat().st_size if exists else 0
        mod = sp['module']
        m = by_mod.setdefault(mod, {'module': mod, 'files': 0, 'bytes': 0, 'labels': []})
        if exists:
            m['files'] += 1
            m['bytes'] += sz
            m['labels'].append(sp['label'])
            total += sz
            count += 1
    return {
        'ok': True,
        'format': BACKUP_FORMAT,
        'total_files': count,
        'total_bytes': total,
        'sections': [by_mod[k] for k in ('hub', 'client', 'home', 'qqmusic', 'study', 'tutor', 'monitor', 'admin') if k in by_mod],
    }


def build_backup_archive(mode: str = 'sanitized') -> tuple[bytes, dict]:
    if mode not in ('sanitized', 'full'):
        raise ApiError('备份模式仅支持 sanitized（脱敏）或 full（完整迁移）')
    manifest_files = []
    blobs: list[tuple[str, bytes]] = []
    now_ts = int(time.time())
    for sp in _backup_specs():
        if mode not in sp['scopes']:
            continue
        data = _read_spec_export_bytes(sp)
        if data is None:
            continue
        arc = sp['arc']
        sha = hashlib.sha256(data).hexdigest()
        manifest_files.append({
            'arc': arc,
            'module': sp['module'],
            'label': sp['label'],
            'kind': sp['kind'],
            'size': len(data),
            'sha256': sha,
        })
        blobs.append((arc, data))
        del data

    manifest = {
        'format': BACKUP_FORMAT,
        'mode': mode,
        'created_at': now_ts,
        'file_count': len(manifest_files),
        'files': manifest_files,
    }
    man_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        def _add(name: str, payload: bytes):
            ti = tarfile.TarInfo(name=name)
            ti.size = len(payload)
            ti.mtime = now_ts
            ti.mode = 0o644
            ti.uid = 0
            ti.gid = 0
            tf.addfile(ti, io.BytesIO(payload))
        _add('BACKUP_MANIFEST.json', man_bytes)
        # Preserve manifest-first order while releasing each uncompressed member as we go.
        blobs.reverse()
        while blobs:
            _add(*blobs.pop())
    return buf.getvalue(), manifest


def _atomic_write_target(target: Path, data: bytes, mode: int) -> None:
    if target.is_symlink():
        raise ApiError(f'拒绝覆盖符号链接目标：{target.name}', 409)
    for anc in (target.parent, target.parent.parent):
        if anc.is_symlink():
            raise ApiError(f'拒绝写入符号链接目录：{anc.name}', 409)
    target.parent.mkdir(mode=0o700 if mode == 0o600 else 0o755, parents=True, exist_ok=True)
    ubuntu_ids: tuple[int, int] | None = None
    if hasattr(os, 'geteuid') and os.geteuid() == 0 and str(target).startswith('/home/ubuntu/'):
        with contextlib.suppress(ImportError, KeyError, OSError):
            import pwd
            _pw = pwd.getpwnam('ubuntu')
            ubuntu_ids = (_pw.pw_uid, _pw.pw_gid)
            if str(target.parent).startswith('/home/ubuntu/') and not target.parent.is_symlink():
                os.chown(target.parent, ubuntu_ids[0], ubuntu_ids[1], follow_symlinks=False)
    tmp = target.with_name(f'.{target.name}.{secrets.token_hex(4)}.restore.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), mode)
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), mode)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if ubuntu_ids is not None:
            with contextlib.suppress(OSError):
                os.chown(tmp, ubuntu_ids[0], ubuntu_ids[1], follow_symlinks=False)
        if target.is_symlink():
            raise ApiError(f'拒绝覆盖符号链接目标：{target.name}', 409)
        os.replace(tmp, target)
        if ubuntu_ids is not None:
            with contextlib.suppress(OSError):
                os.chown(target, ubuntu_ids[0], ubuntu_ids[1], follow_symlinks=False)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class _BoundedStream:
    def __init__(self, raw, limit: int):
        self._raw = raw
        self._limit = limit
        self._read = 0

    def read(self, size: int = -1) -> bytes:
        rem = self._limit - self._read + 1
        chunk = self._raw.read(rem if (size is None or size < 0 or size > rem) else size)
        self._read += len(chunk)
        if self._read > self._limit:
            raise ApiError('备份包解压总大小超出限制', 413)
        return chunk


def inspect_backup_archive(raw_bytes: bytes) -> tuple[dict, dict[str, bytes]]:
    if not raw_bytes:
        raise ApiError('备份文件是空的')
    if len(raw_bytes) > MAX_BACKUP_IMPORT_BYTES:
        raise ApiError('备份文件超过 32 MB 上限', 413)
    extracted: dict[str, bytes] = {}
    total_unpack = 0
    member_count = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode='rb') as gz:
            bounded = _BoundedStream(gz, MAX_BACKUP_UNPACK_BYTES + 2 * 1024 * 1024)
            with tarfile.open(fileobj=bounded, mode='r|') as tf:
                for m in tf:
                    member_count += 1
                    if member_count > MAX_BACKUP_MEMBERS:
                        raise ApiError('备份包内文件数量过多', 400)
                    if m.isdir() and m.name in ('.', './'):
                        continue
                    name = m.name[2:] if m.name.startswith('./') else m.name
                    if (not name or name.startswith('/') or '\\' in name or '\x00' in name
                            or '..' in name.split('/')):
                        raise ApiError(f'备份包包含非法路径：{m.name[:80]}', 400)
                    if m.isdir():
                        continue
                    if not m.isreg() or m.issym() or m.islnk() or m.size < 0:
                        raise ApiError(f'备份包包含不允许的文件类型：{m.name[:80]}', 400)
                    total_unpack += m.size
                    if total_unpack > MAX_BACKUP_UNPACK_BYTES:
                        raise ApiError('备份包解压总大小超出限制', 413)
                    fobj = tf.extractfile(m)
                    if fobj is None:
                        raise ApiError(f'无法读取备份成员：{m.name[:80]}', 400)
                    with fobj, io.BytesIO() as member:
                        # Limit temporary tar/decompression buffers even for a full-size chat database.
                        while member.tell() <= m.size:
                            block = fobj.read(min(128 * 1024, m.size + 1 - member.tell()))
                            if not block:
                                break
                            member.write(block)
                        data = member.getvalue()
                    if len(data) != m.size:
                        raise ApiError(f'备份成员大小不匹配：{m.name[:80]}', 400)
                    if name in extracted:
                        raise ApiError(f'备份包含重复路径：{name}', 400)
                    extracted[name] = data
    except ApiError:
        raise
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, OSError, ValueError):
        raise ApiError('不是有效的 ThinkSmart 备份压缩包（.tar.gz）', 400)

    man_raw = extracted.get('BACKUP_MANIFEST.json')
    if man_raw is None:
        raise ApiError('备份包缺少 BACKUP_MANIFEST.json 清单', 400)
    try:
        manifest = json.loads(man_raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise ApiError('备份清单 JSON 格式损坏', 400)
    if not isinstance(manifest, dict) or manifest.get('format') != BACKUP_FORMAT:
        raise ApiError('不支持的备份包版本或格式', 400)
    mode = manifest.get('mode')
    if mode not in ('sanitized', 'full'):
        raise ApiError('备份包模式无效', 400)
    files = manifest.get('files')
    if not isinstance(files, list) or not files:
        raise ApiError('备份清单内没有可恢复文件', 400)

    allow = {sp['arc']: sp for sp in _backup_specs() if mode in sp['scopes']}
    listed_arcs = set()
    host_key_cnt = 0
    for ent in files:
        if not isinstance(ent, dict):
            raise ApiError('备份清单条目格式错误', 400)
        arc = str(ent.get('arc') or '')
        is_host_key = bool(mode == 'full' and _BACKUP_MUSE_HOST_KEY_ARC_RE.fullmatch(arc))
        if is_host_key:
            host_key_cnt += 1
            if host_key_cnt > 16:
                raise ApiError('备份包含的独立 SSH 私钥数量超过上限（16 个）', 400)
        if arc not in allow and not is_host_key:
            raise ApiError(f'备份包含未授权的目标路径：{arc[:80]}', 400)
        if arc in listed_arcs:
            raise ApiError(f'备份清单条目重复：{arc}', 400)
        listed_arcs.add(arc)
        data = extracted.get(arc)
        if data is None:
            raise ApiError(f'备份包缺少文件：{arc}', 400)
        if len(data) != ent.get('size'):
            raise ApiError(f'文件大小校验失败：{arc}', 400)
        if hashlib.sha256(data).hexdigest() != ent.get('sha256'):
            raise ApiError(f'文件 SHA256 校验失败：{arc}', 400)

    extra = set(extracted) - listed_arcs - {'BACKUP_MANIFEST.json'}
    if extra:
        raise ApiError(f'备份包包含未在清单登记的多余文件：{sorted(extra)[0][:80]}', 400)
    return manifest, extracted


def restore_backup_archive(raw_bytes: bytes, preserve_secrets: bool = True, lock=None, keep_token: str | None = None) -> dict:
    manifest, extracted = inspect_backup_archive(raw_bytes)
    mode = manifest['mode']
    allow = {sp['arc']: sp for sp in _backup_specs() if mode in sp['scopes']}

    # Parse & validate every payload BEFORE mutating disk
    valid_llm_entries = {v['entry'] for v in LLM_VENDORS}
    def _is_valid_auth_rec(obj) -> bool:
        if not isinstance(obj, dict):
            return False
        h_raw = obj.get('hash')
        if not isinstance(h_raw, str) or len(h_raw.strip()) < 6:
            return False
        if any(k in obj for k in ('algo', 'n', 'r', 'p', 'salt')):
            if obj.get('algo') != 'scrypt':
                return False
            try:
                n_val, r_val, p_val = int(obj['n']), int(obj['r']), int(obj['p'])
                if not (1 << 10 <= n_val <= 1 << 17 and 1 <= r_val <= 16 and 1 <= p_val <= 4):
                    return False
                salt_b = _b64d(str(obj['salt']))
                hash_b = _b64d(h_raw)
                return len(salt_b) >= 8 and len(hash_b) >= 16
            except (KeyError, ValueError, TypeError):
                return False
        return True

    has_archive_auth = any(e.get('arc') == 'admin/auth.json' for e in manifest['files'])
    archive_auth_active = False
    if has_archive_auth and 'admin/auth.json' in extracted:
        with contextlib.suppress(UnicodeDecodeError, ValueError):
            _aobj = json.loads(extracted['admin/auth.json'].decode('utf-8'))
            archive_auth_active = _is_valid_auth_rec(_aobj)
    eff_auth_active = archive_auth_active if has_archive_auth else (Auth(STATE_DIR).record() is not None)
    auth_restored = False
    prepared: list[tuple[dict, bytes]] = []
    for ent in manifest['files']:
        arc = ent['arc']
        sp = allow.get(arc)
        if sp is None and mode == 'full':
            m_hk = _BACKUP_MUSE_HOST_KEY_ARC_RE.fullmatch(arc)
            if m_hk:
                dst_hk = CLIENT_CFG.parent / 'muse_ops_keys' / f'host_{m_hk.group(1)}.key'
                sp = {
                    'arc': arc, 'module': 'client', 'label': f'Muse SSH 主机独立私钥 (host_{m_hk.group(1)})',
                    'src': dst_hk, 'target': dst_hk, 'mode': 0o600, 'kind': 'raw', 'scopes': ('full',),
                }
        if sp is None:
            raise ApiError(f'备份包含未授权的目标路径：{arc[:80]}', 400)
        data = extracted[arc]
        kind = sp['kind']
        target: Path = sp['target']
        if kind in ('json_raw', 'json_sanitized'):
            try:
                parsed = json.loads(data.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                raise ApiError(f'JSON 内容损坏：{arc}', 400)
            if arc in ('client/muse_policy.json', 'client/muse_ops.json') and not isinstance(parsed, dict):
                raise ApiError(f'JSON 顶层格式无效（需为对象）：{arc}', 400)
            if arc in ('home/market.json', 'home/config.json', 'home/qweather_jwt.json', 'home/kid_schedules.json', 'home/worldclock.json', 'home/tide.json', 'monitor/config.json', 'monitor/display.json', 'monitor/traffic_ledger.json', 'study/config.json', 'qqmusic/sleep.json', 'qqmusic/config.json', 'client/config.json', 'client/remote-mic.json') and not isinstance(parsed, dict):
                raise ApiError(f'JSON 顶层格式无效（需为对象）：{arc}', 400)
            if arc in ('home/messages.json', 'home/message_family.json', 'home/quick_replies.json', 'home/vocab_book.json') and not isinstance(parsed, list):
                raise ApiError(f'JSON 顶层格式无效（需为列表）：{arc}', 400)
            if arc == 'home/qweather_jwt.json':
                if len(data) > 4096:
                    raise ApiError('备份中的和风天气 JWT 配置过大', 400)
                for _jk in ('kid', 'sub', 'iss'):
                    _jv = str(parsed.get(_jk) or '').strip()
                    if not re.fullmatch(r'[A-Za-z0-9_-]{4,64}', _jv):
                        raise ApiError(f'备份中的和风天气 JWT 字段无效：{_jk}', 400)
            if arc == 'client/muse_ops.json' and parsed.get('lan_rules') is not None and not isinstance(parsed.get('lan_rules'), list):
                raise ApiError('client/muse_ops.json 的 lan_rules 格式无效（需为列表）', 400)
            json_dirty = False
            if preserve_secrets and kind == 'json_sanitized' and _safe_is_regular(target):
                old_obj = read_json(target, None)
                if isinstance(parsed, dict) and isinstance(old_obj, dict):
                    raw_parsed_copy = json.loads(data.decode('utf-8')) if arc == 'client/muse_ops.json' else None
                    parsed = _merge_keep_secrets(parsed, old_obj)
                    if arc == 'qqmusic/config.json':
                        for _sk in ('subsonic', 'fnmusic', 'smb'):
                            p_sub = parsed.get(_sk)
                            o_sub = old_obj.get(_sk)
                            if isinstance(p_sub, dict) and isinstance(o_sub, dict):
                                p_key = (str(p_sub.get('protocol') or _sk), str(p_sub.get('url') or ''), str(p_sub.get('username') or ''))
                                o_key = (str(o_sub.get('protocol') or _sk), str(o_sub.get('url') or ''), str(o_sub.get('username') or ''))
                                if p_key != o_key:
                                    p_sub['subsonic_password'] = ''
                                    if p_key[0] != 'smb':
                                        p_sub['enabled'] = False
                    elif arc == 'home/photos_immich.json':
                        # The key was given out by the server it was entered for: never send it to another address.
                        if str(parsed.get('server') or '').rstrip('/').lower() != str(old_obj.get('server') or '').rstrip('/').lower():
                            parsed['api_key'] = ''
                    elif arc == 'home/market.json':
                        old_key = str(old_obj.get('key') or '').strip()
                        if old_key and not str(parsed.get('key') or '').strip():
                            parsed['key'] = old_key
                    elif arc == 'client/muse_ops.json':
                        old_rules = {
                            str(r.get('id') or ''): r
                            for r in (old_obj.get('lan_rules') or [])
                            if isinstance(r, dict) and r.get('id')
                        }
                        raw_lan = (raw_parsed_copy or {}).get('lan_rules')
                        raw_lan = raw_lan if isinstance(raw_lan, list) else []
                        parsed_lan = parsed.get('lan_rules')
                        if isinstance(parsed_lan, list):
                            for idx, p_rule in enumerate(parsed_lan):
                                if not isinstance(p_rule, dict):
                                    continue
                                r_rule = raw_lan[idx] if (idx < len(raw_lan) and isinstance(raw_lan[idx], dict)) else {}
                                raw_aval = str(r_rule.get('auth_header_value') or '').strip()
                                has_explicit_raw_aval = bool(raw_aval) and not is_placeholder_secret(raw_aval)
                                rid_k = str(p_rule.get('id') or '')
                                o_rule = old_rules.get(rid_k) if rid_k else None
                                if o_rule is None:
                                    if not has_explicit_raw_aval:
                                        p_rule['auth_header_value'] = ''
                                    continue
                                p_url = str(p_rule.get('base_url') or '').strip().rstrip('/').lower()
                                o_url = str(o_rule.get('base_url') or '').strip().rstrip('/').lower()
                                r_aname = str(r_rule.get('auth_header_name') or '').strip().lower()
                                o_aname = str(o_rule.get('auth_header_name') or '').strip().lower()
                                if not p_url or p_url != o_url or not r_aname or r_aname != o_aname:
                                    if not has_explicit_raw_aval:
                                        p_rule['auth_header_value'] = ''
                    json_dirty = True
            if arc == 'home/market.json' and isinstance(parsed, dict):
                if parsed.get('source') == 'ths' and not str(parsed.get('key') or '').strip():
                    parsed['source'] = 'auto'
                    json_dirty = True
            if arc == 'monitor/config.json' and isinstance(parsed, dict):
                if len(json.dumps(parsed, ensure_ascii=False).encode('utf-8')) > 16384:
                    raise ApiError('备份中的监控配置过大（超过 16 KB）', 400)
                if 'monitor_source' in parsed and parsed['monitor_source'] not in ('nezha', 'kuma', 'both'):
                    raise ApiError('备份中的 monitor_source 无效', 400)
                if 'nezha_host' in parsed and parsed['nezha_host'] is not None:
                    nz_h = _nezha_origin(parsed['nezha_host'])
                    nz_hn = (urllib.parse.urlsplit(nz_h).hostname or '').rstrip('.')
                    with contextlib.suppress(ValueError):
                        _ip = ipaddress.ip_address(nz_hn.split('%', 1)[0])
                        _ip = getattr(_ip, 'ipv4_mapped', None) or _ip
                        if _ip.is_loopback or _ip.is_reserved:
                            nz_hn = 'localhost'
                    if nz_hn == 'localhost' or nz_hn.endswith('.localhost'):
                        raise ApiError('备份中的哪吒面板地址指向本机回环地址，已拒绝恢复', 400)
                    if nz_h:
                        parsed['nezha_host'] = nz_h
                    else:
                        parsed.pop('nezha_host', None)
                    json_dirty = True
                if 'nezha_proxy' in parsed and parsed['nezha_proxy'] is not None:
                    if not isinstance(parsed['nezha_proxy'], str):
                        raise ApiError('备份中的哪吒代理地址格式无效', 400)
                    nz_p = parsed['nezha_proxy'].strip()
                    if nz_p.lower().startswith(('socks5://', 'socks5h://')):
                        nz_p = 'http://' + nz_p.split('://', 1)[1]
                    if nz_p:
                        check_safe_url(nz_p, '哪吒 HTTP 代理地址', allow_empty=False, schemes=('http', 'https'), allow_local_proxy=True)
                    parsed['nezha_proxy'] = nz_p
                    json_dirty = True
                if 'kuma' in parsed and parsed['kuma'] is not None:
                    if not isinstance(parsed['kuma'], dict):
                        raise ApiError('备份中的 Uptime Kuma 配置格式无效', 400)
                    from thinksmart_kuma import configure as _cfg_kuma, KumaError as _KumaErr
                    try:
                        parsed['kuma'] = _cfg_kuma(parsed['kuma'], None)
                    except _KumaErr as exc:
                        raise ApiError(f'备份中的 Uptime Kuma 配置无效：{exc}', 400) from None
                    json_dirty = True
                elif parsed.get('monitor_source') in ('kuma', 'both'):
                    parsed['monitor_source'] = 'nezha'
                    json_dirty = True
            if arc == 'admin/wan_access.json' and isinstance(parsed, dict) and parsed.get('enabled'):
                if not eff_auth_active:
                    parsed['enabled'] = False
                    json_dirty = True
            if arc == 'study/config.json' and isinstance(parsed, dict):
                for _surl_k, _surl_lbl in (('vision_url', '学习陪伴视觉服务地址'), ('tts_url', '学习陪伴 TTS 服务地址')):
                    _sv = parsed.get(_surl_k)
                    if _sv is not None:
                        if not isinstance(_sv, str):
                            raise ApiError(f'备份中的{_surl_lbl}格式无效', 400)
                        if _sv.strip():
                            check_safe_url(_sv.strip(), _surl_lbl, allow_empty=False, schemes=('http', 'https'))
                if parsed.get('enabled') or parsed.get('enabled_at'):
                    parsed['enabled'] = False
                    parsed['enabled_at'] = 0
                    json_dirty = True
            if arc == 'qqmusic/sleep.json' and isinstance(parsed, dict):
                for _ephem_k in ('restore', 'last_started', 'wake_done'):
                    if _ephem_k in parsed:
                        parsed.pop(_ephem_k, None)
                        json_dirty = True
                if 'wake_time' in parsed and parsed['wake_time'] is not None:
                    wt_r = str(parsed['wake_time']).strip()
                    if re.match(r'^\d:\d\d$', wt_r):
                        wt_r = '0' + wt_r
                    m_wtr = re.match(r'^(\d{2}):(\d{2})$', wt_r)
                    hm_r = (int(m_wtr.group(1)), int(m_wtr.group(2))) if m_wtr else None
                    if not hm_r or hm_r[1] > 59 or not ((4, 30) <= hm_r <= (10, 0)):
                        raise ApiError('备份中的晨间叫醒时间 wake_time 无效（需在 04:30~10:00 之间）', 400)
                    if parsed['wake_time'] != wt_r:
                        parsed['wake_time'] = wt_r
                        json_dirty = True
                if 'sleep_volume' in parsed and parsed['sleep_volume'] is not None:
                    sv_r = parsed['sleep_volume']
                    if isinstance(sv_r, bool) or not isinstance(sv_r, (int, float)) or not math.isfinite(sv_r) or not 5 <= int(sv_r) <= 60:
                        raise ApiError('备份中的助眠音量 sleep_volume 无效（需在 5~60 之间）', 400)
                    if parsed['sleep_volume'] != int(sv_r):
                        parsed['sleep_volume'] = int(sv_r)
                        json_dirty = True
            if arc == 'hub/.mcp_server_settings.json' and isinstance(parsed, dict):
                mcp_srvs = parsed.get('mcpServers')
                if isinstance(mcp_srvs, dict):
                    for srv_nm, srv_cfg in mcp_srvs.items():
                        if not isinstance(srv_cfg, dict):
                            continue
                        if 'command' in srv_cfg or 'args' in srv_cfg:
                            raise ApiError(f'备份包包含本地命令型 MCP 服务（{srv_nm}），出于安全保护禁止通过网页导入执行，仅允许导入 HTTP/SSE 远程 URL 服务', 400)
                        if isinstance(srv_cfg.get('url'), str) and srv_cfg['url'].strip():
                            check_safe_url(srv_cfg['url'], f'MCP 服务（{srv_nm}）地址')
            if arc == 'hub/agent_sessions.json' and isinstance(parsed, dict) and isinstance(parsed.get('last_model'), dict):
                lm_map = parsed['last_model']
                stale_devs = [dk for dk, dv in lm_map.items() if isinstance(dv, dict) and dv.get('model') and dv.get('model') not in valid_llm_entries]
                for dk in stale_devs:
                    lm_map.pop(dk, None)
                if stale_devs:
                    json_dirty = True
            if json_dirty:
                data = (json.dumps(parsed, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
            if arc == 'admin/auth.json':
                if isinstance(parsed, dict) and parsed and not _is_valid_auth_rec(parsed):
                    raise ApiError('备份包中的登录凭据格式损坏，拒绝导入以免锁死后台', 400)
                if not isinstance(parsed, dict):
                    raise ApiError('备份包中的登录凭据格式损坏，拒绝导入以免锁死后台', 400)
                auth_restored = True
        elif kind in ('yaml_raw', 'yaml_sanitized'):
            try:
                parsed_y = _parse_yaml_bytes(data)
            except ValueError as e:
                raise ApiError(f'YAML 内容损坏（{arc}）：{e}', 400)
            ymap = parsed_y
            yaml_dirty = False
            if preserve_secrets and kind == 'yaml_sanitized' and _safe_is_regular(target):
                old_y = _load_yaml_file(target)
                if old_y:
                    had_failover = isinstance(parsed_y, dict) and 'failover' in parsed_y
                    ymap = _merge_keep_secrets(parsed_y, old_y)
                    if arc == 'hub/config.sanitized.yaml' and isinstance(ymap, dict) and not had_failover and isinstance(old_y.get('failover'), dict):
                        ymap['failover'] = copy.deepcopy(old_y['failover'])
                    yaml_dirty = True
            if arc in ('hub/.config.yaml', 'hub/config.sanitized.yaml') and isinstance(ymap, dict):
                if 'VLLM' in ymap:
                    ymap.pop('VLLM', None)
                    yaml_dirty = True
                srv_m = ymap.get('server')
                if isinstance(srv_m, dict) and 'http_port' in srv_m and srv_m.get('http_port') != 16688:
                    srv_m['http_port'] = 16688
                    yaml_dirty = True
                sel_m = ymap.get('selected_module')
                if isinstance(sel_m, dict):
                    if 'VLLM' in sel_m:
                        sel_m.pop('VLLM', None)
                        yaml_dirty = True
                    cur_sel_llm = str(sel_m.get('LLM') or '').strip()
                    if cur_sel_llm and cur_sel_llm not in valid_llm_entries:
                        sel_m['LLM'] = 'DeepSeekLLM'
                        adm_cfg = ymap.get('admin') if isinstance(ymap.get('admin'), dict) else {}
                        if sel_m.get('Intent') == 'nointent':
                            sel_m['Intent'] = str(adm_cfg.get('api_intent') or 'function_call')
                        yaml_dirty = True
                llm_map = ymap.get('LLM')
                if isinstance(llm_map, dict):
                    for k_llm in [k for k in llm_map if k not in valid_llm_entries]:
                        llm_map.pop(k_llm, None)
                        yaml_dirty = True
                plg_m = ymap.get('plugins')
                if isinstance(plg_m, dict) and isinstance(plg_m.get('get_weather'), dict):
                    gw_raw_h = clean_text_val(plg_m['get_weather'].get('api_host'))
                    if gw_raw_h:
                        norm_gw_h = normalize_qweather_host(gw_raw_h)
                        if norm_gw_h != gw_raw_h:
                            plg_m['get_weather']['api_host'] = norm_gw_h
                            yaml_dirty = True
            if yaml_dirty:
                data = _dump_yaml_bytes(ymap)
        elif kind == 'sqlite_db':
            if not data.startswith(b'SQLite format 3\x00'):
                raise ApiError(f'无效的 SQLite 数据库文件：{arc}', 400)
            with tempfile.TemporaryDirectory() as td:
                chk_p = Path(td) / 'chk.db'
                chk_p.write_bytes(data)
                try:
                    c = sqlite3.connect(str(chk_p))
                    row = c.execute('PRAGMA quick_check').fetchone()
                    c.close()
                    if not row or row[0] != 'ok':
                        raise ValueError('integrity')
                except Exception:
                    raise ApiError(f'SQLite 数据库完整性检查失败：{arc}', 400)
        elif kind == 'raw':
            if arc == 'home/qweather_ed25519_private.pem':
                if len(data) > 4096 or b'PRIVATE KEY-----' not in data:
                    raise ApiError(f'无效的 Ed25519 私钥文件：{arc}', 400)
            elif arc == 'client/muse_ops_keys/default_ed25519' or _BACKUP_MUSE_HOST_KEY_ARC_RE.fullmatch(arc):
                if len(data) > 16384 or b'PRIVATE KEY-----' not in data:
                    raise ApiError(f'无效的 SSH 私钥文件：{arc}', 400)
            elif arc == 'client/muse_ops_keys/default_ed25519.pub':
                if len(data) > 4096 or not data.strip().startswith((b'ssh-', b'ecdsa-')):
                    raise ApiError(f'无效的 SSH 公钥文件：{arc}', 400)
        prepared.append((sp, data))

    ctx = lock if lock is not None else contextlib.nullcontext()
    with ctx:
        for sp, _ in prepared:
            t_chk: Path = sp['target']
            if t_chk.is_symlink():
                raise ApiError(f'拒绝覆盖符号链接目标：{t_chk.name}', 409)
            for anc in (t_chk.parent, t_chk.parent.parent):
                if anc.is_symlink():
                    raise ApiError(f'拒绝写入符号链接目录：{anc.name}', 409)
        ts = time.strftime('%Y%m%d-%H%M%S') + f'-{secrets.token_hex(2)}'
        bk_dir = RESTORE_BACKUP_DIR / f'thinksmart-restore-{ts}'
        bk_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(bk_dir, 0o700)
        man_lines = []
        existed_arcs = set()
        for sp, _ in prepared:
            t: Path = sp['target']
            if _safe_is_regular(t):
                existed_arcs.add(sp['arc'])
                dst = bk_dir / sp['arc']
                dst.parent.mkdir(parents=True, exist_ok=True)
                if sp['kind'] == 'sqlite_db':
                    try:
                        src_db = sqlite3.connect(f'file:{t}?mode=ro', uri=True, timeout=5.0)
                        dst_db = sqlite3.connect(str(dst))
                        try:
                            src_db.backup(dst_db)
                        finally:
                            dst_db.close()
                            src_db.close()
                        raw_old = dst.read_bytes()
                    except sqlite3.Error:
                        dst.unlink(missing_ok=True)
                        raw_old = t.read_bytes()
                        dst.write_bytes(raw_old)
                else:
                    raw_old = t.read_bytes()
                    dst.write_bytes(raw_old)
                with contextlib.suppress(OSError):
                    os.chmod(dst, 0o600)
                man_lines.append(f"{hashlib.sha256(raw_old).hexdigest()}  {t}")
        man_sha = bk_dir / 'MANIFEST.sha256'
        man_sha.write_text('\n'.join(man_lines) + ('\n' if man_lines else ''), encoding='utf-8')
        with contextlib.suppress(OSError):
            os.chmod(man_sha, 0o600)
        with contextlib.suppress(OSError):
            snaps = []
            for p_bk in RESTORE_BACKUP_DIR.glob('thinksmart-restore-*'):
                if p_bk.is_dir() and not p_bk.is_symlink():
                    with contextlib.suppress(OSError):
                        snaps.append((p_bk.lstat().st_mtime_ns, p_bk.name, p_bk))
            snaps.sort(reverse=True)
            for _mt, _nm, old_bk in snaps[10:]:
                if old_bk != bk_dir and not old_bk.is_symlink():
                    shutil.rmtree(old_bk, ignore_errors=True)

        modules = []
        written_sps = []
        try:
            for sp, data in prepared:
                target = sp['target']
                written_sps.append(sp)
                if sp['kind'] == 'sqlite_db' and _safe_is_regular(target):
                    restored_online = False
                    with tempfile.TemporaryDirectory() as td:
                        tmp_src = Path(td) / 'restore.db'
                        tmp_src.write_bytes(data)
                        try:
                            src_db = sqlite3.connect(str(tmp_src))
                            dst_db = sqlite3.connect(str(target), timeout=5.0)
                            try:
                                src_db.backup(dst_db)
                                restored_online = True
                            finally:
                                dst_db.close()
                                src_db.close()
                        except sqlite3.Error:
                            restored_online = False
                    if restored_online:
                        with contextlib.suppress(OSError):
                            os.chmod(target, sp['mode'])
                    else:
                        for suf in ('-wal', '-shm'):
                            wp = Path(f'{target}{suf}')
                            if not wp.is_symlink():
                                with contextlib.suppress(OSError):
                                    wp.unlink(missing_ok=True)
                        _atomic_write_target(target, data, sp['mode'])
                else:
                    if sp['kind'] == 'sqlite_db':
                        for suf in ('-wal', '-shm'):
                            wp = Path(f'{target}{suf}')
                            if not wp.is_symlink():
                                with contextlib.suppress(OSError):
                                    wp.unlink(missing_ok=True)
                    _atomic_write_target(target, data, sp['mode'])
                if sp['arc'].startswith('client/muse_ops_keys/'):
                    with contextlib.suppress(OSError):
                        os.chmod(target.parent, 0o700)
                if sp['arc'] == 'home/qweather_ed25519_private.pem':
                    pub_p = target.parent / 'ed25519-public.pem'
                    if not pub_p.is_symlink():
                        with contextlib.suppress(OSError, subprocess.SubprocessError):
                            rp = subprocess.run(
                                ['openssl', 'pkey', '-in', str(target), '-pubout'],
                                capture_output=True, timeout=5, check=False,
                            )
                            if rp.returncode == 0 and b'PUBLIC KEY' in rp.stdout:
                                _atomic_write_target(pub_p, rp.stdout, 0o644)
                if sp['module'] not in modules:
                    modules.append(sp['module'])
        except BaseException:
            for rb_sp in reversed(written_sps):
                rb_t: Path = rb_sp['target']
                with contextlib.suppress(Exception):
                    if rb_sp['kind'] == 'sqlite_db':
                        for suf in ('-wal', '-shm'):
                            wp = Path(f'{rb_t}{suf}')
                            if not wp.is_symlink():
                                wp.unlink(missing_ok=True)
                    if rb_sp['arc'] in existed_arcs and _safe_is_regular(bk_dir / rb_sp['arc']):
                        _atomic_write_target(rb_t, (bk_dir / rb_sp['arc']).read_bytes(), rb_sp['mode'])
                    elif not rb_t.is_symlink():
                        rb_t.unlink(missing_ok=True)
            with _YAML_CACHE_LOCK:
                _YAML_FILE_CACHE.clear()
            raise
        if auth_restored:
            kept_sess = {}
            if archive_auth_active and keep_token and isinstance(keep_token, str) and len(keep_token) <= 200:
                old_sess = read_json(STATE_DIR / 'sessions.json', {})
                kh = hashlib.sha256(keep_token.encode()).hexdigest()
                if isinstance(old_sess, dict) and isinstance(old_sess.get(kh), dict):
                    kept_sess = {kh: old_sess[kh]}
            with contextlib.suppress(OSError):
                write_private_json(STATE_DIR / 'sessions.json', kept_sess)
            if not archive_auth_active:
                with contextlib.suppress(OSError):
                    WanGate(STATE_DIR).set_enabled(False)
        with _YAML_CACHE_LOCK:
            _YAML_FILE_CACHE.clear()

    return {
        'ok': True,
        'format': BACKUP_FORMAT,
        'mode': mode,
        'restored_count': len(prepared),
        'modules': modules,
        'auth_restored': auth_restored,
        'backup_dir': str(bk_dir),
    }


async def _backup_info_ep(self, _request):
    return web.json_response(await asyncio.get_running_loop().run_in_executor(None, backup_info), headers=NO_STORE)


_BACKUP_OP_LOCK = asyncio.Lock()


async def _backup_export_ep(self, request):
    mode = str(request.query.get('mode') or 'sanitized').strip().lower()
    if mode not in ('sanitized', 'full'):
        raise ApiError('mode 仅支持 sanitized 或 full')
    async with _BACKUP_OP_LOCK:
        archive_bytes, _manifest = await asyncio.get_running_loop().run_in_executor(None, build_backup_archive, mode)
    fname = f"thinksmart-backup-{mode}-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"
    asyncio.get_running_loop().call_later(0.2, _trim_admin_heap_now)
    return web.Response(
        body=archive_bytes,
        headers={
            **NO_STORE,
            'Content-Type': 'application/gzip',
            'Content-Disposition': f'attachment; filename="{fname}"',
            'X-Content-Type-Options': 'nosniff',
        },
    )


async def _backup_import_ep(self, request):
    if _BACKUP_OP_LOCK.locked():
        raise ApiError('已有备份或恢复任务正在进行，请稍候再试', 429)
    async with _BACKUP_OP_LOCK:
        try:
            raw_archive = await _read_admin_stream(
                request.content, MAX_BACKUP_IMPORT_BYTES, 65536, '备份包超过 32 MB 上限', 413)
        except (aiohttp.ClientPayloadError, ConnectionError):
            raise ApiError('上传未完成，请重试', 400)
        preserve = str(request.query.get('preserve_secrets') or '1') != '0'
        cur_tok = request.cookies.get(COOKIE)
        res = await asyncio.get_running_loop().run_in_executor(
            None, restore_backup_archive, raw_archive, preserve, self.cfg_lock, cur_tok
        )
        del raw_archive
    if res.get('auth_restored'):
        has_pw = self.auth.record() is not None
        self.auth.revoke_all(keep_token=cur_tok if has_pw else None)
        if not has_pw and self.wan_enabled():
            with contextlib.suppress(OSError):
                self.set_wan_enabled(False)
    if 'hub' in (res.get('modules') or ()):
        with contextlib.suppress(Exception):
            await self._notify_hub_reload([
                'LLM', 'TTS', 'ASR', 'VAD', 'Intent',
                'chat_history', 'call_names', 'asr_hotwords',
                'tts_audio_prebuffer_count', 'tts_audio_send_delay',
            ])
        with contextlib.suppress(Exception):
            merged_h, _ = await asyncio.get_running_loop().run_in_executor(None, load_hub_configs)
            async with self.sess.post(
                self._hub_diag_url(merged_h),
                json={'action': 'clear_tts_cache', 'keep_wakeup_yaml': True},
                headers={'X-TS-Internal-Reload': '1'},
                timeout=aiohttp.ClientTimeout(total=3, sock_connect=1.5),
            ) as r:
                await r.read()
    if 'study' in (res.get('modules') or ()):
        with contextlib.suppress(Exception):
            await asyncio.get_running_loop().run_in_executor(None, _clear_study_voice_cache)
            scfg = read_json(STUDY_STATE / 'config.json', {})
            if isinstance(scfg, dict):
                st_patch = {
                    k: scfg[k]
                    for k in (
                        'auto_off_hours', 'interval', 'cooldown', 'min_gap',
                        'burst_frames', 'burst_gap', 'engine', 'hybrid_vlm_every',
                        'local_emotion', 'cloud_llm_entry',
                    )
                    if k in scfg
                }
                if st_patch:
                    async with self.sess.post(
                        STUDY_API + '/api/study/config',
                        json=st_patch,
                        timeout=aiohttp.ClientTimeout(total=3),
                    ) as sr:
                        await sr.read()
    if 'home' in (res.get('modules') or ()) or 'hub' in (res.get('modules') or ()):
        with contextlib.suppress(Exception):
            async with self.sess.post(
                HOME_API + '/api/home/weather/invalidate',
                json={},
                headers={'Host': urllib.parse.urlsplit(HOME_API).netloc or '127.0.0.1:8095'},
                timeout=aiohttp.ClientTimeout(total=2.5),
            ) as wr:
                await wr.read()
    restored_auto_bright = False
    if 'monitor' in (res.get('modules') or ()):
        with contextlib.suppress(Exception):
            mdisp = read_json(MONITOR_STATE / 'display.json', {})
            if isinstance(mdisp, dict):
                d_body = None
                if mdisp.get('auto') is True:
                    d_body = {'auto': True}
                    restored_auto_bright = True
                elif mdisp.get('auto') is False and isinstance(mdisp.get('level'), (int, float)) and not isinstance(mdisp.get('level'), bool):
                    d_body = {'level': max(0, min(100, int(mdisp['level'])))}
                if d_body is not None:
                    disp_base = _display_api_base()
                    async with self.sess.post(
                        disp_base + '/api/display',
                        json=d_body,
                        headers={'Origin': disp_base},
                        timeout=aiohttp.ClientTimeout(total=2.0),
                    ) as mr:
                        await mr.read()
        if _display_api_base() == MONITOR_API:
            with contextlib.suppress(Exception):
                async with self.sess.get(MONITOR_API + '/api/state', timeout=aiohttp.ClientTimeout(total=2.0)) as mr2:
                    await read_resp_bounded(mr2, 1048576)
    if 'client' in (res.get('modules') or ()):
        with contextlib.suppress(Exception):
            cc = read_json(CLIENT_CFG, {})
            if isinstance(cc, dict):
                hot_vals = {}
                for k in ('custom_wake_words', 'wake_words', 'wake_sound', 'kws_threshold', 'kws_score', 'kws_gain_db', 'kws_paths', 'follow_up_seconds'):
                    if k in cc:
                        hot_vals[k] = list(cc[k])[:2] if (k == 'wake_words' and isinstance(cc[k], list)) else cc[k]
                if isinstance(cc.get('muse_wake_enabled'), bool):
                    hot_vals['muse_wake_enabled'] = cc['muse_wake_enabled']
                if isinstance(cc.get('muse_wake_word'), str) and cc['muse_wake_word'].strip():
                    hot_vals['muse_wake_word'] = cc['muse_wake_word'].strip()
                if 'wake_verify' in cc:
                    hot_vals['wake_verify'] = str(cc.get('wake_verify') or '').strip() == 'hub'
                if 'wake_local_verify' in cc:
                    hot_vals['wake_local_verify'] = 'muse' if cc['wake_local_verify'] == 'muse' else _wake_local_on(cc)
                if hot_vals:
                    async with self.sess.post(
                        CLIENT_API + '/api/settings',
                        json={'part': 'assistant', 'values': hot_vals},
                        headers={'Origin': CLIENT_API, 'X-TS-Skip-Hub-Sync': '1'},
                        timeout=aiohttp.ClientTimeout(total=12),
                    ) as resp:
                        await resp.read()
                cli_sync = []
                if isinstance(cc.get('alarm_volume'), (int, float)) and not isinstance(cc.get('alarm_volume'), bool):
                    cli_sync.append(('/api/alarm-volume', {'volume': max(0, min(100, int(cc['alarm_volume'])))}, 2.0))
                if isinstance(cc.get('alarm_tone'), str) and cc['alarm_tone'].strip() in ALARM_TONE_IDS:
                    cli_sync.append(('/api/alarm-tone', {'tone': cc['alarm_tone'].strip()}, 2.0))
                for key, (normalize, path) in _IDLE_RULES.items():
                    if isinstance(cc.get(key), dict):
                        cli_sync.append((path, stored_rule(normalize, cc[key]), 2.0))
                if isinstance(cc.get('bluetooth'), bool):
                    cli_sync.append(('/api/bluetooth', {'enabled': cc['bluetooth']}, 4.0))
                if isinstance(cc.get('airplay'), bool) and cc.get('airplay_pref_v') == 2:
                    # 只同步新开关写下的选择；旧备份里不带标记的 airplay 交给客户端启动时按规则迁移
                    cli_sync.append(('/api/airplay', {'enabled': cc['airplay']}, 18.0))
                if (
                    not restored_auto_bright
                    and 'monitor' not in (res.get('modules') or ())
                    and isinstance(cc.get('brightness'), (int, float))
                    and not isinstance(cc.get('brightness'), bool)
                ):
                    cli_sync.append(('/api/brightness', {'level': max(0, min(100, int(cc['brightness'])))}, 2.0))
                for path_c, body_c, t_sec in cli_sync:
                    with contextlib.suppress(Exception):
                        async with self.sess.post(
                            CLIENT_API + path_c,
                            json=body_c,
                            headers={'Origin': CLIENT_API},
                            timeout=aiohttp.ClientTimeout(total=t_sec),
                        ) as cr:
                            await cr.read()
    if 'qqmusic' in (res.get('modules') or ()):
        with contextlib.suppress(Exception):
            qcfg = read_json(QQ_CFG_DIR / 'config.json', {})
            if isinstance(qcfg, dict):
                q_lvl = str(qcfg.get('quality_level') or 'lossless').strip()
                if q_lvl not in ('lossless', 'hq', 'standard'):
                    q_lvl = 'lossless'
                q_mb = int(qcfg.get('max_cache_mb') or 200) if isinstance(qcfg.get('max_cache_mb'), (int, float)) and not isinstance(qcfg.get('max_cache_mb'), bool) else 200
                async with self.sess.post(
                    QQ_API + '/api/music/quality',
                    json={'quality_level': q_lvl, 'max_cache_mb': max(10, min(500, q_mb))},
                    timeout=aiohttp.ClientTimeout(total=2.0),
                ) as qr:
                    await qr.read()
                r_mode = str(qcfg.get('radio_audio_mode') or '').strip()
                if r_mode in ('hifi', 'voice', 'raw'):
                    async with self.sess.post(
                        QQ_API + '/api/music/radio/audio_mode',
                        json={'mode': r_mode},
                        timeout=aiohttp.ClientTimeout(total=2.0),
                    ) as rr:
                        await rr.read()
            qslp = read_json(QQ_CFG_DIR / 'sleep.json', {})
            if isinstance(qslp, dict):
                if 'wake' in qslp or 'wake_time' in qslp:
                    wb = {'action': 'wake'}
                    if 'wake' in qslp:
                        wb['on'] = bool(qslp['wake'])
                    if isinstance(qslp.get('wake_time'), str) and qslp['wake_time'].strip():
                        wb['time'] = qslp['wake_time'].strip()
                    async with self.sess.post(
                        QQ_API + '/api/music/sleep_session',
                        json=wb,
                        timeout=aiohttp.ClientTimeout(total=2.0),
                    ) as swr:
                        await swr.read()
                if isinstance(qslp.get('sleep_volume'), (int, float)) and not isinstance(qslp.get('sleep_volume'), bool):
                    sv_i = max(5, min(60, int(qslp['sleep_volume'])))
                    async with self.sess.post(
                        QQ_API + '/api/music/sleep_session',
                        json={'action': 'default_volume', 'volume': sv_i},
                        timeout=aiohttp.ClientTimeout(total=2.0),
                    ) as svr:
                        await svr.read()
    restart_needed = bool(set(res.get('modules') or ()) & {'home', 'client', 'monitor', 'tutor', 'hub', 'study', 'qqmusic'})
    log.info('backup restored: mode=%s count=%d modules=%s', res['mode'], res['restored_count'], ','.join(res['modules']))
    note = f"恢复了 {res['restored_count']} 项，原来的设置也留了一份"
    if restart_needed:
        note += '；最好再重启一次大屏'
    resp = jok(**res, restart_recommended=restart_needed, note=note)
    asyncio.get_running_loop().call_later(0.2, _trim_admin_heap_now)
    if res.get('auth_restored'):
        if self.auth.record() is not None and not self.auth.check(cur_tok):
            new_tok, new_ttl = self.auth.create(True, request.headers.get('User-Agent', ''))
            self._cookie(resp, request, new_tok, new_ttl, True)
        elif self.auth.record() is None:
            self._clear_cookies(resp, request)
        return self._sync_wan_cookie(resp, request)
    return resp


Admin.backup_info_ep = _backup_info_ep
Admin.backup_export_ep = _backup_export_ep
Admin.backup_import_ep = _backup_import_ep


def _muse_plugin_enabled() -> bool:
    if _ts_plugins is None:
        return False
    try:
        return bool(_ts_plugins.is_plugin_enabled('muse'))
    except Exception:
        return False


def _require_muse_plugin() -> None:
    if not _muse_plugin_enabled():
        raise ApiError('「Muse 云电脑」还关着，先到「设置 → 功能开关」里打开', 409)


_MUSE_WIDGET_RE = re.compile(r'\[\[hatch_widget:[\s\S]*?\]\]')
_MUSE_CTRL_TXT_RE = re.compile(r'^(?:音乐控制[:：]\s*\{|远程调节设备：|已将大屏切换到)')
_MUSE_JSON_NOISE_RE = re.compile(r'^\s*\{[\s\S]*"(?:ok|track|media_mid|mid|cover|play_mode|sleep_session)"\s*:')


def _strip_muse_widgets(raw_txt: str) -> str:
    if _ts_muse_policy is not None and callable(getattr(_ts_muse_policy, 'strip_hatch_widgets', None)):
        clean_txt, had_widget = _ts_muse_policy.strip_hatch_widgets(raw_txt)
        clean_txt = re.sub(r'\n{3,}', '\n\n', str(clean_txt or '')).strip()
    else:
        had_widget = bool(_MUSE_WIDGET_RE.search(raw_txt))
        clean_txt = re.sub(r'\n{3,}', '\n\n', _MUSE_WIDGET_RE.sub('', raw_txt)).strip()
    if clean_txt:
        return clean_txt
    return 'Muse 已生成图表或交互卡片，请在手机 Muse App 查看。' if had_widget else raw_txt.strip()


def _wake_local_on(cc: dict) -> bool:
    """大屏自己的二次确认开没开；没写过这一项就是开着，写法和客户端 config.load 一致"""
    v = (cc or {}).get('wake_local_verify', True)
    return v.strip().lower() not in ('false', '0', 'off', 'no', '') if isinstance(v, str) else bool(v)


def _muse_reserved_label(cc: dict) -> tuple[str, str]:
    mw_raw = str((cc or {}).get('muse_wake_word') or MUSE_DEFAULT_WAKE_WORD).strip() or MUSE_DEFAULT_WAKE_WORD
    mw_lbl = _ts_wk.label_of(mw_raw) if _ts_wk is not None else (mw_raw.split('@', 1)[1].strip() if '@' in mw_raw else '你好缪斯')
    return mw_raw, (mw_lbl or '你好缪斯')


def _read_muse_inbox(limit: int = 20) -> list[dict]:
    if os.path.islink(MUSE_INBOX_FILE.parent) or not os.path.isfile(MUSE_INBOX_FILE) or os.path.islink(MUSE_INBOX_FILE):
        return []
    try:
        rfd = os.open(MUSE_INBOX_FILE, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        with os.fdopen(rfd, 'r', encoding='utf-8') as rf:
            raw = json.loads(rf.read())
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    terminal_ids = {
        str(it.get('reply_to') or '')
        for it in raw
        if isinstance(it, dict) and it.get('reply_to') and str(it.get('status') or '') in ('done', 'error')
    }
    now_s = int(time.time())
    filtered: list[dict] = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        st_s = str(it.get('status') or 'done')
        rto = str(it.get('reply_to') or '')
        if st_s == 'running':
            if rto and rto in terminal_ids:
                continue
            item_at = int(it.get('at') or 0) if isinstance(it.get('at'), (int, float)) else 0
            if item_at and (now_s - item_at) > 600:
                continue
        has_card = isinstance(it.get('card'), dict)
        if not has_card and st_s.lower() == 'control':
            continue
        raw_txt = str(it.get('text') or '')[:2000]
        if not has_card and (_MUSE_CTRL_TXT_RE.match(raw_txt.strip()) or _MUSE_JSON_NOISE_RE.match(raw_txt.strip())):
            continue
        filtered.append(it)
    out = []
    for it in filtered[-max(1, limit):]:
        raw_txt = str(it.get('text') or '')[:2000]
        clean_txt = _strip_muse_widgets(raw_txt)
        item_out = {
            'id': str(it.get('id') or '')[:32],
            'at': int(it.get('at') or 0) if isinstance(it.get('at'), (int, float)) else 0,
            'role': str(it.get('role') or 'muse')[:16],
            'status': str(it.get('status') or 'done')[:24],
            'source': str(it.get('source') or 'voice')[:24],
            'text': clean_txt,
        }
        if isinstance(it.get('message_id'), str) and it['message_id']:
            item_out['message_id'] = it['message_id'][:64]
        if isinstance(it.get('reply_to'), str) and it['reply_to']:
            item_out['reply_to'] = it['reply_to'][:64]
        if it.get('silent') is True:
            item_out['silent'] = True
        if it.get('urgent') is True:
            item_out['urgent'] = True
        if isinstance(it.get('card'), dict):
            c_san = _ts_muse_policy.sanitize_card(it['card']) if _ts_muse_policy is not None else it['card']
            if c_san:
                item_out['card'] = c_san
        out.append(item_out)
    out.reverse()
    return out


def _clear_muse_inbox() -> None:
    parent = MUSE_INBOX_FILE.parent
    if os.path.islink(parent):
        raise ApiError('拒绝访问符号链接收件箱目录', 409)
    parent.mkdir(mode=0o775, parents=True, exist_ok=True)
    if os.path.islink(parent) or os.path.islink(MUSE_INBOX_FILE):
        raise ApiError('拒绝写入符号链接收件箱文件', 409)
    lock_p = parent / '.inbox.lock'
    if os.path.islink(lock_p):
        raise ApiError('拒绝使用符号链接锁文件', 409)
    o_nofollow = getattr(os, 'O_NOFOLLOW', 0)
    try:
        lfd = os.open(lock_p, os.O_CREAT | os.O_RDWR | o_nofollow, 0o600)
        with contextlib.suppress(OSError):
            if (os.fstat(lfd).st_mode & 0o077) != 0:
                os.fchmod(lfd, 0o600)
    except PermissionError:
        lfd = os.open(lock_p, os.O_RDONLY | o_nofollow)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        fd, tmp_name = tempfile.mkstemp(dir=str(parent), prefix='.inbox.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as tf:
                tf.write('[]\n')
                tf.flush()
                os.fsync(tf.fileno())
            with contextlib.suppress(OSError):
                os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, MUSE_INBOX_FILE)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
        previews_dir = parent / 'card-previews'
        with contextlib.suppress(OSError):
            if previews_dir.is_dir() and not previews_dir.is_symlink():
                for jpg in previews_dir.iterdir():
                    if jpg.suffix == '.jpg' and not jpg.is_symlink():
                        with contextlib.suppress(OSError):
                            jpg.unlink()
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lfd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(lfd)


def _muse_client_wake_info() -> dict:
    cc = read_json(CLIENT_CFG, {})
    if not isinstance(cc, dict):
        cc = {}
    mw_raw = str(cc.get('muse_wake_word') or MUSE_DEFAULT_WAKE_WORD).strip() or MUSE_DEFAULT_WAKE_WORD
    lbl = mw_raw.split('@', 1)[1].strip() if '@' in mw_raw else '你好缪斯'
    return {
        'muse_wake_enabled': bool(cc.get('muse_wake_enabled', False)),
        'muse_wake_word': mw_raw,
        'muse_wake_label': lbl or '你好缪斯',
    }


def _muse_default_ctl_status() -> dict:
    return {
        'ok': True,
        'installed': False,
        'token_set': False,
        'token_valid': False,
        'token_hint': '',
        'token_in_use': None,
        'paired': False,
        'ble_name': '',
        'node_id': '',
        'proxy_url': '',
        'service_active': False,
        'service_state': 'not-installed',
        'socket_ready': False,
        'connected': False,
        'muse_name': '',
        'pairing': {
            'active': False,
            'state': 'idle',
            'ble_name': '',
            'remaining_s': 0,
            'message': '',
        },
        'installing': {
            'active': False,
            'state': 'idle',
            'step': '',
            'progress': 0,
            'message': '',
            'error': '',
        },
        'commands_count': 0,
    }


def _extract_muse_sdk_token(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    t = raw.strip()
    if not t:
        return None
    if MUSE_SDK_TOKEN_RE.fullmatch(t):
        return t
    stripped = t.strip("'\"`")
    if MUSE_SDK_TOKEN_RE.fullmatch(stripped):
        return stripped
    matches = MUSE_SDK_TOKEN_EXTRACT_RE.findall(t)
    frags = MUSE_MGST_FRAG_RE.findall(t)
    if len(matches) == 1 and len(frags) == 1 and MUSE_SDK_TOKEN_RE.fullmatch(matches[0]):
        return matches[0]
    return None


async def _admin_run_muse_ctl(self, subcmd: str, stdin_obj: dict | None = None, timeout: float = 25.0) -> dict:
    ctl = str(MUSE_CTL or '').strip()
    sock_path = str(MUSE_CTL_SOCK or '').strip()
    custom_ctl = bool(ctl and ctl != '/usr/local/sbin/thinksmart-muse-ctl' and os.path.isfile(ctl))
    if not custom_ctl and sock_path and os.path.exists(sock_path):
        deadline = time.monotonic() + float(timeout)
        try:
            rd, wr = await asyncio.wait_for(asyncio.open_unix_connection(sock_path), timeout=min(2.5, max(0.5, float(timeout))))
        except (asyncio.TimeoutError, OSError) as exc:
            raise ApiError(_redact_err(f'无法连接 Muse 控制服务: {exc}'), 502)
        try:
            payload = {'cmd': subcmd, 'body': stdin_obj or {}}
            msg = (json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
            wr.write(msg)
            await asyncio.wait_for(wr.drain(), timeout=max(0.5, deadline - time.monotonic()))
            with contextlib.suppress(OSError):
                wr.write_eof()
            buf = bytearray()
            while len(buf) < 65536:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise asyncio.TimeoutError()
                chunk = await asyncio.wait_for(rd.read(8192), timeout=rem)
                if not chunk:
                    break
                buf.extend(chunk[:65536 - len(buf)])
        except asyncio.TimeoutError:
            raise ApiError('Muse 控制命令执行超时，请稍后再试', 504)
        except OSError as exc:
            raise ApiError(_redact_err(f'Muse 控制通信异常: {exc}'), 502)
        finally:
            with contextlib.suppress(OSError):
                wr.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(wr.wait_closed(), timeout=1.0)
        lines = [ln.strip() for ln in buf.decode('utf-8', errors='replace').splitlines() if ln.strip()]
        parsed = None
        if lines:
            with contextlib.suppress(ValueError):
                obj = json.loads(lines[-1])
                if isinstance(obj, dict):
                    parsed = obj
        if not isinstance(parsed, dict):
            raise ApiError('Muse 控制服务返回无效响应', 502)
        if not parsed.get('ok'):
            err = _redact_err(parsed.get('error') or 'Muse 操作失败')[:240]
            status_code = 503 if parsed.get('busy') else (409 if parsed.get('disabled') else (400 if parsed.get('bad_request') else 502))
            raise ApiError(err, status_code)
        return parsed

    if not custom_ctl and not (os.geteuid() == 0 and ctl and os.path.isfile(ctl)):
        if subcmd == 'status':
            return {**_muse_default_ctl_status(), 'ctl_error': 'Muse 控制服务未启动（请检查 thinksmart-muse-ctl.socket）'}
        raise ApiError('Muse 控制服务尚未启动（请检查 thinksmart-muse-ctl.socket）', 503)

    argv = [ctl, subcmd]
    in_text = json.dumps(stdin_obj, ensure_ascii=False) if stdin_obj is not None else None
    loop = asyncio.get_running_loop()

    def _exec():
        run_kw = {
            'capture_output': True,
            'text': True,
            'errors': 'replace',
            'timeout': timeout,
            'check': False,
        }
        if in_text is not None:
            run_kw['input'] = in_text
        else:
            run_kw['stdin'] = subprocess.DEVNULL
        return subprocess.run(argv, **run_kw)

    try:
        r = await loop.run_in_executor(None, _exec)
    except subprocess.TimeoutExpired:
        raise ApiError('Muse 控制命令执行超时，请稍后再试', 504)
    lines = [ln.strip() for ln in (r.stdout or '').splitlines() if ln.strip()]
    parsed = None
    if lines:
        with contextlib.suppress(ValueError):
            obj = json.loads(lines[-1])
            if isinstance(obj, dict):
                parsed = obj
    if r.returncode != 0:
        err = _redact_err((parsed or {}).get('error') or (r.stderr or '').strip() or f'Muse 命令失败 (exit {r.returncode})')
        status_code = 503 if (parsed and parsed.get('busy')) else (409 if (parsed and parsed.get('disabled')) else (400 if (parsed and (parsed.get('bad_request') or 'error' in parsed)) else 502))
        raise ApiError(str(err)[:240], status_code)
    return parsed if isinstance(parsed, dict) else {'ok': True}


async def _admin_muse_snapshot(self, ctl_snap: dict | None = None) -> dict:
    plg_on = _muse_plugin_enabled()
    if not plg_on:
        if isinstance(ctl_snap, dict) and 'installed' in ctl_snap:
            snap = {**{k: v for k, v in ctl_snap.items() if k != 'note'}, 'plugin_enabled': False}
        else:
            try:
                snap = {**(await self._run_muse_ctl('status', timeout=6.0)), 'plugin_enabled': False}
            except ApiError:
                snap = {**_muse_default_ctl_status(), 'plugin_enabled': False}
    elif isinstance(ctl_snap, dict) and 'installed' in ctl_snap and 'pairing' in ctl_snap:
        snap = {**{k: v for k, v in ctl_snap.items() if k != 'note'}, 'plugin_enabled': True}
    else:
        try:
            snap = {**(await self._run_muse_ctl('status', timeout=10.0)), 'plugin_enabled': True}
        except ApiError as exc:
            snap = {**_muse_default_ctl_status(), 'plugin_enabled': True, 'ctl_error': _redact_err(exc)}
    wake_info = await asyncio.get_running_loop().run_in_executor(None, _muse_client_wake_info)
    inbox = await asyncio.get_running_loop().run_in_executor(None, _read_muse_inbox, 20) if plg_on else []
    policy_info = (
        await asyncio.get_running_loop().run_in_executor(None, _ts_muse_policy.public_snapshot)
        if _ts_muse_policy is not None
        else {}
    )
    dnd_state = None
    active_scene = {'name': 'normal', 'quiet_remaining_s': 0, 'since': 0}
    voice_call = {'active': False, 'state': 'idle'}
    if plg_on and str(CLIENT_API or '').startswith('http://127.0.0.1:'):
        with contextlib.suppress(Exception):
            async with self.sess.get(
                CLIENT_API + '/api/muse/status',
                timeout=aiohttp.ClientTimeout(total=0.8),
            ) as resp:
                if resp.status == 200:
                    cj = await resp.json(content_type=None)
                    if isinstance(cj, dict):
                        if isinstance(cj.get('night_dnd'), dict):
                            dnd_state = cj['night_dnd']
                        if isinstance(cj.get('active_scene'), dict):
                            active_scene = cj['active_scene']
                        if isinstance(cj.get('voice_call'), dict):
                            voice_call = cj['voice_call']
    if dnd_state is None:
        dnd_state = (
            _ts_muse_policy.evaluate_dnd(policy=policy_info)
            if (_ts_muse_policy is not None and policy_info)
            else {}
        )
    ops_info = (
        await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
        if (plg_on and _ts_muse_ops is not None)
        else {'ssh_hosts': [], 'lan_rules': [], 'default_ssh_key': {'exists': False, 'public_key': ''}, 'audit': [], 'safe_restart_services': []}
    )
    return {
        **snap,
        **wake_info,
        'inbox': inbox,
        'policy': policy_info,
        'dnd_state': dnd_state,
        'active_scene': active_scene,
        'voice_call': voice_call,
        'ops': ops_info,
    }


async def _admin_muse_status(self, _request):
    return jok(**(await self._muse_snapshot()))


async def _admin_muse_token(self, request):
    _require_muse_plugin()
    d = await json_body(request, 4096)
    if d.get('clear') is True:
        res = await self._run_muse_ctl('clear-token', timeout=25.0)
        snap = await self._muse_snapshot(res)
        snap['note'] = '已清除 SDK Token'
        return jok(**snap)
    tok = _extract_muse_sdk_token(d.get('token'))
    if not tok:
        raise ApiError('SDK Token 格式无效：请从 gadgets.muse.ai 复制完整的 mgst_... 密钥（48 位）')
    res = await self._run_muse_ctl('set-token', {'token': tok}, timeout=25.0)
    snap = await self._muse_snapshot(res)
    svc_err = str(res.get('service_error') or '').strip()
    if res.get('note'):
        snap['note'] = str(res['note'])
    elif svc_err:
        snap['note'] = f'SDK Token 已保存，但 Muse 服务重启失败：{svc_err}'
    else:
        snap['note'] = 'SDK Token 已保存（权限 600，仅 root 可读）'
    return jok(**snap)


async def _admin_muse_pair(self, request):
    _require_muse_plugin()
    d = await json_body(request, 4096)
    act = str(d.get('action') or '').strip().lower()
    sub_map = {
        'start': 'pair-start',
        'stop': 'pair-stop',
        'unpair': 'unpair',
        'restart': 'service-restart',
    }
    if act not in sub_map:
        raise ApiError('不支持的 Muse 配对操作')
    res = await self._run_muse_ctl(sub_map[act], timeout=45.0 if act == 'unpair' else 30.0)
    note = str(res.get('note') or (
        '开始配对了，10 分钟内在手机 Muse App 里添加这台设备' if act == 'start' else '好了'
    ))
    snap = await self._muse_snapshot(res)
    snap['note'] = note
    return jok(**snap)


async def _admin_muse_install(self, request):
    _require_muse_plugin()
    d = await json_body(request, 4096)
    payload: dict[str, object] = {}
    if isinstance(d.get('force'), bool):
        payload['force'] = d['force']
    if isinstance(d.get('proxy_url'), str) and d['proxy_url'].strip():
        payload['proxy_url'] = d['proxy_url'].strip()
    res = await self._run_muse_ctl('install-start', payload, timeout=25.0)
    note = str(res.get('note') or '开始装 Muse 组件了')
    snap = await self._muse_snapshot(res)
    snap['note'] = note
    return jok(**snap)


async def _admin_muse_uninstall(self, _request):
    # Allow uninstalling Muse SDK even when Muse plugin toggle is off so users can always reclaim disk space.
    res = await self._run_muse_ctl('uninstall', timeout=60.0)
    with contextlib.suppress(Exception):
        from thinksmart_muse_family import Store
        await asyncio.to_thread(Store().revoke)
    if _ts_muse_storage is not None and _ts_muse_storage.CONFIG.exists():
        try:
            snap = await asyncio.to_thread(_ts_muse_storage.manage, {'action': 'status'})
            await asyncio.to_thread(_ts_muse_storage.manage, {'action': 'revoke', 'revision': snap['revision']})
        except (_ts_muse_storage.StorageError, OSError):
            raise ApiError('Muse 已卸载，请在存储空间中手动解除 NAS 授权', 409) from None
    _STORAGE_CACHE['at'] = 0.0
    _STORAGE_CACHE['data'] = None
    note = str(res.get('note') or 'Muse 组件卸载好了')
    snap = await self._muse_snapshot(res)
    snap['note'] = note
    snap['freed_bytes'] = int(res.get('freed_bytes') or 0)
    snap['deferred_reclaim'] = bool(res.get('deferred_reclaim'))
    return jok(**snap)


async def _admin_muse_config(self, request):
    _require_muse_plugin()
    d = await json_body(request, 4096)
    has_wake = 'muse_wake_enabled' in d
    if has_wake and not isinstance(d.get('muse_wake_enabled'), bool):
        raise ApiError('muse_wake_enabled 必须是布尔值')
    has_pol = any(k in d for k in ('permissions', 'night_dnd', 'proactive_reports'))
    pol_patch = {k: d[k] for k in ('permissions', 'night_dnd', 'proactive_reports') if k in d} if has_pol else {}
    if has_pol:
        if _ts_muse_policy is None:
            raise ApiError('Muse 权限策略模块未就绪', 503)
        val_fn = getattr(_ts_muse_policy, '_validate_patch', None)
        if callable(val_fn):
            try:
                val_fn(pol_patch)
            except ValueError as exc:
                raise ApiError(str(exc), 400)
    if not (has_wake or 'proxy_url' in d or has_pol):
        raise ApiError('没有可保存的 Muse 配置项')

    notes = []
    ctl_res = None
    if has_pol:
        try:
            await asyncio.get_running_loop().run_in_executor(None, _ts_muse_policy.save_policy, pol_patch)
            if (pol_patch.get('permissions') or {}).get('storage_read') is False:
                from thinksmart_muse_family import Store
                await asyncio.to_thread(Store().revoke)
        except ValueError as exc:
            raise ApiError(str(exc), 400)
        except OSError as exc:
            raise ApiError(_redact_err(f'保存 Muse 策略失败: {exc}'), 500)
        notes.append('Muse 权限、夜间勿扰与主动汇报设置已保存（实时生效）')
    if has_wake:
        val = d.get('muse_wake_enabled')
        pushed = False
        try:
            async with self.sess.post(
                CLIENT_API + '/api/settings',
                json={'part': 'assistant', 'values': {'muse_wake_enabled': val}},
                headers={'Origin': CLIENT_API, 'X-TS-Skip-Hub-Sync': '1'},
                timeout=aiohttp.ClientTimeout(total=12.0),
            ) as resp:
                if resp.status == 200:
                    j = await resp.json(content_type=None)
                    if isinstance(j, dict) and j.get('ok'):
                        pushed = True
                elif resp.status in (400, 409):
                    j = await resp.json(content_type=None)
                    raise ApiError(str((j or {}).get('error') or '大屏拒绝切换 Muse 唤醒词'), resp.status)
        except ApiError:
            raise
        except Exception:
            pushed = False
        if not pushed:
            await asyncio.get_running_loop().run_in_executor(
                None, lambda: self._locked_write_client({'muse_wake_enabled': val})
            )
            notes.append(('已开启「你好缪斯」Muse 专属第二唤醒' if val else '已关闭「你好缪斯」Muse 专属唤醒') + '（已写入配置，等待客户端重载生效）')
        else:
            notes.append('已开启「你好缪斯」Muse 专属第二唤醒' if val else '已关闭「你好缪斯」Muse 专属唤醒')
    if 'proxy_url' in d:
        res_p = await self._run_muse_ctl('set-proxy', {'proxy_url': str(d.get('proxy_url') or '').strip()}, timeout=25.0)
        ctl_res = res_p
        notes.append(str(res_p.get('note') or 'Muse 代理配置已更新'))
    snap = await self._muse_snapshot(ctl_res)
    snap['note'] = '；'.join(notes)
    return jok(**snap)


async def _admin_muse_inbox_clear(self, _request):
    _require_muse_plugin()
    await asyncio.get_running_loop().run_in_executor(None, _clear_muse_inbox)
    snap = await self._muse_snapshot()
    snap['note'] = '已清空 Muse 收件箱记录'
    return jok(**snap)


async def _admin_muse_test(self, request):
    _require_muse_plugin()
    sem = getattr(self, '_muse_test_sem', None)
    if sem is None:
        sem = asyncio.Semaphore(2)
        self._muse_test_sem = sem
    d = await json_body(request, 4096)
    msg = str(d.get('message') or '').strip()[:300]
    req_obj = {'message': msg, 'wait': 20} if msg else {'op': 'muse_name'}
    timeout_s = 25.0 if msg else 3.0

    async with sem:
        wr = None
        try:
            deadline = time.monotonic() + timeout_s
            rd, wr = await asyncio.wait_for(
                asyncio.open_unix_connection(str(MUSE_SOCK_PATH), limit=1024 * 1024),
                timeout=min(2.5, timeout_s),
            )
            wr.write(json.dumps(req_obj, ensure_ascii=False).encode('utf-8') + b'\n')
            await asyncio.wait_for(wr.drain(), timeout=max(0.5, deadline - time.monotonic()))
            line = await asyncio.wait_for(rd.readline(), timeout=max(0.5, deadline - time.monotonic()))
            rep = json.loads(line.decode('utf-8', errors='replace')) if line else {}
        except asyncio.TimeoutError:
            raise ApiError('连 Muse 超时了，过一会儿再试', 504)
        except (FileNotFoundError, ConnectionRefusedError, OSError):
            raise ApiError('Muse 后台服务未运行或 Socket 尚未就绪，请先检查 Token 与配对状态', 502)
        except (ValueError, asyncio.LimitOverrunError):
            raise ApiError('Muse 后台返回了无效响应', 502)
        finally:
            if wr is not None:
                with contextlib.suppress(OSError):
                    wr.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(wr.wait_closed(), timeout=1.0)
    if not isinstance(rep, dict) or not rep.get('ok'):
        raise ApiError(_redact_err((rep or {}).get('error') or 'Muse 尚未连上云端')[:240], 502)
    name = str(rep.get('muse_name') or '').strip()[:80]
    reply = rep.get('reply')
    if isinstance(reply, str):
        reply = _redact_err(reply)[:4000]
    return jok(
        connected=True,
        muse_name=name,
        reply=reply,
        message=f'连接正常（{name or "Muse 云电脑"}）',
    )


def _admin_locked_write_client(self, patch: dict) -> None:
    with self.cfg_lock:
        write_client_cfg_patch(patch)


async def _admin_muse_proactive_test(self, request):
    _require_muse_plugin()
    d = await json_body(request, 4096)
    txt = str(d.get('text') or '').strip()[:200] or '【管理后台测试】设备 -> 手机 Muse 主动汇报链路正常。'
    try:
        async with self.sess.post(
            CLIENT_API + '/api/muse/quick-relay',
            json={'text': txt},
            headers={'Origin': CLIENT_API, 'X-TS-Internal': '1'},
            timeout=aiohttp.ClientTimeout(total=12.0),
        ) as resp:
            j = await resp.json(content_type=None)
            if resp.status == 200 and isinstance(j, dict) and j.get('ok'):
                out_j = dict(j)
                out_j['note'] = '测试汇报已发送至手机 Muse'
                return jok(**out_j)
            err_m = _redact_err((j or {}).get('error') if isinstance(j, dict) else '发送测试汇报失败')
            raise ApiError(err_m or '发送测试汇报失败', resp.status if 400 <= resp.status < 500 else 502)
    except ApiError:
        raise
    except asyncio.TimeoutError:
        raise ApiError('发送测试汇报超时，请检查 Muse 云端连接', 504)
    except Exception as exc:
        raise ApiError(_redact_err(f'语音主服务不可用: {exc}'), 502)


async def _admin_muse_scene(self, request):
    _require_muse_plugin()
    d = await json_body(request, 4096)
    sc = str(d.get('scene') or '').strip()
    if not sc:
        raise ApiError('请指定场景模式 scene')
    try:
        async with self.sess.post(
            CLIENT_API + '/api/muse/scene',
            json=d,
            headers={'Origin': CLIENT_API, 'X-TS-Internal': '1'},
            timeout=aiohttp.ClientTimeout(total=20.0),
        ) as resp:
            j = await resp.json(content_type=None)
            if resp.status == 200 and isinstance(j, dict) and j.get('ok'):
                snap = await self._muse_snapshot()
                out_j = dict(j)
                out_j['active_scene'] = snap.get('active_scene')
                return jok(**out_j)
            err_m = _redact_err((j or {}).get('error') if isinstance(j, dict) else '切换场景模式失败')
            raise ApiError(err_m or '切换场景模式失败', resp.status if 400 <= resp.status < 500 else 502)
    except ApiError:
        raise
    except asyncio.TimeoutError:
        raise ApiError('切换场景模式超时', 504)
    except Exception as exc:
        raise ApiError(_redact_err(f'语音主服务不可用: {exc}'), 502)


async def _admin_muse_family(self, request):
    if _ts_muse_storage is None:
        raise ApiError('Muse 存储模块未就绪', 503)
    from thinksmart_muse_family import Store, FamilyError, source_key
    from thinksmart_muse_library import resolve, reconcile, check_binding
    _require_muse_plugin()
    data = {'action': 'status'} if request.method == 'GET' else await json_body(request, 8192)
    wake_scan = [False]

    def apply():
        store = Store()
        action = data.get('action')
        try:
            nas_revision = _ts_muse_storage._load().get('revision', '')
        except _ts_muse_storage.StorageError:
            nas_revision = ''
        try:
            cfg = reconcile(store)
        except _ts_muse_storage.StorageError:
            cfg = store.settings()
        if action == 'save':
            patch = data.get('settings')
            if not isinstance(patch, dict):
                raise FamilyError('请检查设置')
            old_cfg = dict(cfg)
            location = resolve(patch.get('library_mode', cfg['library_mode']), nas_revision)
            if patch.get('library', cfg['library']) and any(k in patch for k in ('library', 'folder', 'library_mode', 'cloud')):
                if not location[1]:
                    raise FamilyError('请先在存储空间授权 NAS 文件夹')
                if (data.get('source'), data.get('revision')) != location:
                    raise FamilyError('知识库位置已变化，请重新读取并确认')
                if not (_ts_muse_policy and _ts_muse_policy.is_allowed('storage_read')):
                    raise FamilyError('先在「权限」里允许「看文件」')
            cfg = store.configure(patch, location)
            if cfg['library'] and (
                not old_cfg.get('library')
                or source_key(old_cfg) != source_key(cfg)
                or not store.library_info().get('at')
            ):
                store.request_scan()
                wake_scan[0] = True
        elif action in ('refresh', 'make_folder'):
            check_binding(store, cfg)
            store.request_scan(make_folder=action == 'make_folder')
            wake_scan[0] = True
        elif action != 'status':
            raise FamilyError('未知设置操作')
        location = resolve(cfg['library_mode'], nas_revision)
        return dict(
            settings={k: v for k, v in cfg.items() if k not in ('source', 'revision')},
            source=location[0],
            revision=location[1],
            nas_revision=nas_revision,
            index=store.library_info(),
        )

    try:
        out = await asyncio.to_thread(apply)
    except (FamilyError, _ts_muse_storage.StorageError) as exc:
        raise ApiError(str(exc), 400) from None
    except (OSError, ValueError):
        raise ApiError('无法读取家庭助手设置', 503) from None

    if wake_scan[0]:
        async def _wake_client_scan():
            with contextlib.suppress(Exception):
                async with self.sess.post(
                    CLIENT_API + '/api/muse/family',
                    json={'action': 'refresh'},
                    headers={'Origin': CLIENT_API, 'X-TS-Internal': '1'},
                    timeout=aiohttp.ClientTimeout(total=4.0),
                ) as resp:
                    await resp.read()
        t = asyncio.create_task(_wake_client_scan())
        t.add_done_callback(lambda done_t: done_t.exception() if not done_t.cancelled() else None)

    return jok(**out)


async def _admin_muse_storage(self, request):
    if _ts_muse_storage is None:
        raise ApiError('Muse 存储模块未就绪', 503)
    data = {'action': 'status'} if request.method == 'GET' else await json_body(request, 8192)
    if data.get('action') not in ('status', 'revoke'):
        _require_muse_plugin()

    def _run_manage():
        def _on_change(act, prev_rev):
            from thinksmart_muse_family import Store
            from thinksmart_muse_library import reconcile
            previous = prev_rev if act == 'default' else None
            reconcile(Store(), previous_default_revision=previous)

        return _ts_muse_storage.manage(
            data,
            on_change=_on_change if data.get('action') in ('grant', 'revoke', 'default') else None,
        )

    try:
        result = await asyncio.to_thread(_run_manage)
        return jok(**result)
    except _ts_muse_storage.StorageError as exc:
        raise ApiError(str(exc), 400) from None
    except (OSError, ValueError):
        raise ApiError('无法读写本机存储设置', 503) from None


async def _admin_muse_ops_get(self, _request):
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    if not _muse_plugin_enabled():
        return jok(
            plugin_enabled=False,
            ssh_hosts=[],
            lan_rules=[],
            default_ssh_key={'exists': False, 'public_key': ''},
            safe_restart_services=[],
            audit=[],
        )
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    return jok(**snap)


async def _admin_muse_ops_keygen(self, request):
    _require_muse_plugin()
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    d = await json_body(request, 1024)
    rotate = bool(d.get('rotate') is True)
    try:
        info = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _ts_muse_ops.ensure_default_ssh_key(create=True, rotate=rotate)
        )
    except Exception as exc:
        raise ApiError(_redact_err(f'生成 SSH 公钥失败: {exc}'), 500)
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    snap['default_ssh_key'] = info
    snap['note'] = (
        '已轮换生成全新设备专属 SSH 公钥，请同步更新各服务器 ~/.ssh/authorized_keys'
        if rotate
        else '设备专属 SSH 公钥已就绪，复制到目标服务器 ~/.ssh/authorized_keys 即可'
    )
    return jok(**snap)


async def _admin_muse_ops_ssh_save(self, request):
    _require_muse_plugin()
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    d = await json_body(request, 32768)
    priv_key = d.get('private_key') if isinstance(d.get('private_key'), str) else None
    clear_key = bool(d.get('clear_key') is True)
    try:
        saved = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _ts_muse_ops.upsert_ssh_host(d, private_key=priv_key, clear_key=clear_key)
        )
    except ValueError as exc:
        raise ApiError(str(exc), 400)
    except OSError as exc:
        raise ApiError(_redact_err(f'保存 SSH 主机失败: {exc}'), 500)
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    return jok(**snap, saved=saved, note=f'「{saved["name"]}」存好了')


async def _admin_muse_ops_ssh_delete(self, request):
    _require_muse_plugin()
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    d = await json_body(request, 4096)
    hid = str(d.get('id') or '').strip()
    if not hid:
        raise ApiError('缺少主机 id', 400)
    try:
        removed = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.delete_ssh_host, hid)
    except OSError as exc:
        raise ApiError(_redact_err(f'删除 SSH 主机失败: {exc}'), 500)
    if not removed:
        raise ApiError('未找到该 SSH 主机', 404)
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    return jok(**snap, note='删掉了')


async def _admin_muse_ops_ssh_toggle(self, request):
    _require_muse_plugin()
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    d = await json_body(request, 2048)
    hid = str(d.get('id') or '').strip()
    if not hid or not isinstance(d.get('enabled'), bool):
        raise ApiError('参数无效（需提供主机 id 与布尔值 enabled）', 400)
    try:
        updated = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _ts_muse_ops.set_ssh_host_enabled(hid, bool(d['enabled']))
        )
    except OSError as exc:
        raise ApiError(_redact_err(f'切换 SSH 主机状态失败: {exc}'), 500)
    if updated is None:
        raise ApiError('未找到该 SSH 主机', 404)
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    state_lbl = '打开了' if updated.get('enabled') else '关上了'
    return jok(**snap, note=f'「{updated["name"]}」{state_lbl}')


async def _admin_muse_ops_ssh_test(self, request):
    _require_muse_plugin()
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    d = await json_body(request, 4096)
    hid = str(d.get('id') or d.get('host') or '').strip()
    if not hid:
        raise ApiError('缺少主机 id', 400)
    sem = getattr(self, '_muse_ops_test_sem', None)
    if sem is None:
        sem = asyncio.Semaphore(2)
        self._muse_ops_test_sem = sem
    async with sem:
        st_c, res = await _ts_muse_ops.run_ssh_action({'action': 'inspect', 'host': hid, 'timeout': 12}, allow_read=True, allow_exec=False, ignore_disabled=True)
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    if st_c != 200 or not res.get('ok'):
        err_s = _redact_err(str(res.get('error') or 'SSH 连通测试失败'))[:240]
        return web.json_response({'ok': False, 'error': err_s, 'ops': snap}, status=200, headers=NO_STORE)
    out_r = dict(res)
    out_r['ops'] = snap
    return jok(**out_r)


async def _admin_muse_ops_lan_save(self, request):
    _require_muse_plugin()
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    d = await json_body(request, 16384)
    try:
        saved = await asyncio.get_running_loop().run_in_executor(None, lambda: _ts_muse_ops.upsert_lan_rule(d))
    except ValueError as exc:
        raise ApiError(str(exc), 400)
    except OSError as exc:
        raise ApiError(_redact_err(f'保存局域网规则失败: {exc}'), 500)
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    return jok(**snap, note=f'「{saved["name"]}」存好了')


async def _admin_muse_ops_lan_delete(self, request):
    _require_muse_plugin()
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    d = await json_body(request, 4096)
    rid = str(d.get('id') or '').strip()
    if not rid:
        raise ApiError('缺少规则 id', 400)
    try:
        removed = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.delete_lan_rule, rid)
    except OSError as exc:
        raise ApiError(_redact_err(f'删除局域网规则失败: {exc}'), 500)
    if not removed:
        raise ApiError('未找到该局域网规则', 404)
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    return jok(**snap, note='删掉了')


async def _admin_muse_ops_lan_toggle(self, request):
    _require_muse_plugin()
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    d = await json_body(request, 2048)
    rid = str(d.get('id') or '').strip()
    if not rid or not isinstance(d.get('enabled'), bool):
        raise ApiError('参数无效（需提供规则 id 与布尔值 enabled）', 400)
    try:
        updated = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _ts_muse_ops.set_lan_rule_enabled(rid, bool(d['enabled']))
        )
    except OSError as exc:
        raise ApiError(_redact_err(f'切换局域网规则状态失败: {exc}'), 500)
    if updated is None:
        raise ApiError('未找到该局域网规则', 404)
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    state_lbl = '打开了' if updated.get('enabled') else '关上了'
    return jok(**snap, note=f'「{updated["name"]}」{state_lbl}')


async def _admin_muse_ops_lan_test(self, request):
    _require_muse_plugin()
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    d = await json_body(request, 4096)
    rid = str(d.get('id') or d.get('target') or '').strip()
    if not rid:
        raise ApiError('缺少规则 id', 400)
    test_path = str(d.get('path') or '').strip()
    ops = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.load_ops)
    rule = next((r for r in (ops.get('lan_rules') or []) if r.get('id') == rid), None)
    if rule is None:
        raise ApiError('未找到该局域网规则', 404)
    if not test_path:
        test_path = (rule.get('allowed_paths') or ['/'])[0]
    allowed_m = [str(m).upper() for m in (rule.get('allowed_methods') or ['GET'])]
    req_m = str(d.get('method') or '').strip().upper()
    confirm_mut = d.get('confirm_mutating') is True
    use_tcp_probe = False
    if req_m:
        if req_m not in allowed_m:
            raise ApiError(f'该规则未授权方法 {req_m}', 403)
        if req_m != 'GET' and not confirm_mut:
            raise ApiError(f'为避免触发真实写入副作用，请勿在连通测试中直接发送 {req_m} 请求', 400)
        test_method = req_m
    elif 'GET' in allowed_m:
        test_method = 'GET'
    else:
        test_method = 'TCP'
        use_tcp_probe = True
    sem = getattr(self, '_muse_ops_test_sem', None)
    if sem is None:
        sem = asyncio.Semaphore(2)
        self._muse_ops_test_sem = sem
    async with sem:
        if use_tcp_probe:
            st_c, res = await _ts_muse_ops.probe_lan_tcp(rid, timeout=6.0)
        else:
            st_c, res = await _ts_muse_ops.run_lan_request(
                {'action': 'request', 'target': rid, 'method': test_method, 'path': test_path, 'timeout': 8},
                allow_lan=True,
                ignore_disabled=True,
            )
    if isinstance(res, dict) and res.get('error'):
        res = {**res, 'error': _redact_err(str(res['error']))[:240]}
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    return jok(test_ok=(st_c == 200), method=test_method, path=test_path, result=res, ops=snap)


async def _admin_muse_ops_audit_clear(self, _request):
    _require_muse_plugin()
    if _ts_muse_ops is None:
        raise ApiError('这部分没装好，到「系统更新」里更新一次', 503)
    await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.clear_audit_log)
    snap = await asyncio.get_running_loop().run_in_executor(None, _ts_muse_ops.public_ops_snapshot)
    return jok(**snap, note='操作记录清空了')


Admin._run_muse_ctl = _admin_run_muse_ctl
Admin._muse_snapshot = _admin_muse_snapshot
Admin._locked_write_client = _admin_locked_write_client
Admin.muse_status = _admin_muse_status
Admin.muse_token = _admin_muse_token
Admin.muse_install = _admin_muse_install
Admin.muse_uninstall = _admin_muse_uninstall
Admin.muse_pair = _admin_muse_pair
Admin.muse_config = _admin_muse_config
Admin.muse_family = _admin_muse_family
Admin.muse_storage = _admin_muse_storage
Admin.muse_inbox_clear = _admin_muse_inbox_clear
Admin.muse_test = _admin_muse_test
Admin.muse_proactive_test = _admin_muse_proactive_test
Admin.muse_scene = _admin_muse_scene
Admin.muse_ops_get = _admin_muse_ops_get
Admin.muse_ops_keygen = _admin_muse_ops_keygen
Admin.muse_ops_ssh_save = _admin_muse_ops_ssh_save
Admin.muse_ops_ssh_delete = _admin_muse_ops_ssh_delete
Admin.muse_ops_ssh_toggle = _admin_muse_ops_ssh_toggle
Admin.muse_ops_ssh_test = _admin_muse_ops_ssh_test
Admin.muse_ops_lan_save = _admin_muse_ops_lan_save
Admin.muse_ops_lan_delete = _admin_muse_ops_lan_delete
Admin.muse_ops_lan_toggle = _admin_muse_ops_lan_toggle
Admin.muse_ops_lan_test = _admin_muse_ops_lan_test
Admin.muse_ops_audit_clear = _admin_muse_ops_audit_clear


async def bridge_ws(a, b):
    async def pump(src, dst):
        with contextlib.suppress(ConnectionError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError):
            async for msg in src:
                if msg.type == WSMsgType.TEXT:
                    await asyncio.wait_for(dst.send_str(msg.data), timeout=15.0)
                elif msg.type == WSMsgType.BINARY:
                    await asyncio.wait_for(dst.send_bytes(msg.data), timeout=15.0)
                else:
                    break
    t1 = asyncio.ensure_future(pump(a, b))
    t2 = asyncio.ensure_future(pump(b, a))
    try:
        await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (t1, t2):
            t.cancel()
        await asyncio.gather(t1, t2, return_exceptions=True)


async def read_limited(request, limit: int) -> bytes:
    try:
        return await _read_admin_stream(request.content, limit, 8192, '请求太大', 413)
    except (aiohttp.ClientPayloadError, ConnectionError):
        raise ApiError('没有传完，请重试', 400)


async def json_body(request, limit: int = 16384) -> dict:
    raw = await read_limited(request, limit)
    if not raw.strip():
        return {}
    try:
        d = json.loads(
            raw.decode('utf-8'),
            parse_constant=lambda _c: (_ for _ in ()).throw(ValueError('non-finite')),
        )
    except (ValueError, UnicodeDecodeError):
        raise ApiError('请求格式不对')
    if not isinstance(d, dict):
        raise ApiError('请求格式不对')
    return d


PUBLIC_API = {'/admin/api/login', '/admin/api/session'}
PURGE_TASK_KEY = web.AppKey('purge_task', asyncio.Task)


def make_app(admin: Admin) -> web.Application:
    seen_fwd = {'done': False}

    @web.middleware
    async def guard(request, handler):
        admin.last_active_mono = time.monotonic()
        path = request.path
        if not seen_fwd['done'] and request.headers.get('X-TS-Orig-Host'):
            seen_fwd['done'] = True     # 只记一次：经 intercom 转发进来的请求带了哪些转发头（只记名字，不记内容）
            log.info('forwarded headers present: %s', ','.join(
                k for k in ('X-Real-IP', 'X-Forwarded-For', 'X-Forwarded-Proto', 'X-Forwarded-Host') if k in request.headers) or 'none')
        try:
            if request.remote and not _is_loopback(request.remote):
                raise ApiError('禁止非本机直连管理后台端口', 403)
            peer = request.headers.get('X-TS-Peer')
            wan_req = is_wan_request(request)
            if peer is None and not request.headers.get('X-TS-Orig-Host') and not wan_req:
                host_hn = _hostname(request.headers.get('Host') or '')
                if not host_hn or host_hn not in ('127.0.0.1', 'localhost', '::1'):
                    raise ApiError('来源 Host 不合法', 403)
            if wan_req:
                if not admin.wan_enabled():
                    if path == '/admin/':
                        return web.Response(
                            status=403, content_type='text/html', charset='utf-8', headers=NO_STORE,
                            text="<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>外网访问未开启</title><body style='font-family:system-ui;background:#0b0f17;color:#eef2f8;display:grid;place-items:center;min-height:90vh;margin:0;padding:24px;text-align:center'><div style='max-width:360px;background:#141a26;border:1px solid rgba(255,255,255,.1);border-radius:20px;padding:24px'><h3 style='margin:0 0 10px'>外网访问未开启</h3><p style='margin:0;color:#8a93a6;font-size:14px;line-height:1.6'>当前管理后台默认仅限局域网访问。如需通过公网域名、IPv6 或反向代理远程访问，请先在局域网登录管理后台，开启「外网访问」开关。</p></div></body>",
                        )
                    raise ApiError('外网访问未开启，请先在后台开启外网访问', 403)
            elif peer is not None and not peer_ok(peer):
                raise ApiError('只能连上指定的 VPS 节点或在家里局域网打开', 403)
            if request.method not in ('GET', 'HEAD', 'OPTIONS') and not same_origin_ok(request):
                raise ApiError('来源不对，请从管理后台页面操作', 403)
            if request.method == 'GET' and request.headers.get('Upgrade', '').lower() == 'websocket' and not same_origin_ok(request):
                raise ApiError('来源不对', 403)
            needs_login = (path.startswith('/admin/api/') and path not in PUBLIC_API) or path.startswith('/admin/clash-ui')
            if needs_login and not is_vpn_tunnel(request):
                if (wan_req or admin.auth.record() is not None) and not admin.auth.check(request.cookies.get(COOKIE)):
                    if path.startswith('/admin/clash-ui'):
                        raise web.HTTPFound('/admin/#clash')
                    return web.json_response({'ok': False, 'error': '请先登录', 'login': True}, status=401, headers=NO_STORE)
            admin.active_reqs += 1
            try:
                return await handler(request)
            finally:
                admin.active_reqs = max(0, admin.active_reqs - 1)
                admin.last_active_mono = time.monotonic()
        except ApiError as e:
            return web.json_response({'ok': False, 'error': e.msg}, status=e.status, headers=NO_STORE)

    app = web.Application(middlewares=[guard], client_max_size=64 * 1024)
    r = app.router
    r.add_get('/admin', admin.redirect_slash)
    r.add_get('/admin/', admin.page)
    r.add_get(r'/admin/{name:favicon\.svg|icon\.png|remote-mi-2\.webp|theme-[a-z0-9_-]+\.webp}', admin.asset)
    r.add_get('/admin/api/session', admin.session)
    r.add_post('/admin/api/login', admin.login)
    r.add_post('/admin/api/logout', admin.logout)
    r.add_post('/admin/api/password', admin.change_password)
    r.add_post('/admin/api/wan_access', admin.set_wan_access)
    r.add_get('/admin/api/plugins', admin.get_plugins)
    r.add_get('/admin/api/market', admin.market)
    r.add_get('/admin/api/market/search', admin.market)
    r.add_post('/admin/api/market', admin.market)
    r.add_get('/admin/api/remote-mic', admin.remote_mic)
    r.add_post('/admin/api/remote-mic', admin.remote_mic)
    r.add_post('/admin/api/plugins', admin.set_plugins)
    r.add_get('/admin/api/themes', admin.get_themes)
    r.add_post('/admin/api/themes', admin.post_themes)
    r.add_get('/admin/api/photos', admin.get_photos)
    r.add_post('/admin/api/photos/upload', admin.upload_photo)
    r.add_get('/admin/api/photos/file/{id}', admin.get_photo_file)
    r.add_post('/admin/api/photos/update', admin.update_photos_ep)
    r.add_post('/admin/api/photos/delete', admin.delete_photos_ep)
    r.add_post('/admin/api/photos/localize', admin.localize_photos_ep)
    r.add_post('/admin/api/photos/albums', admin.albums_photos_ep)
    r.add_post('/admin/api/photos/settings', admin.settings_photos_ep)
    r.add_post('/admin/api/photos/control', admin.control_photos_ep)
    r.add_post('/admin/api/photos/nas', admin.nas_photos_ep)
    r.add_post('/admin/api/photos/nas/sync', admin.nas_sync_photos_ep)
    r.add_get('/admin/api/photos/nas/status', admin.nas_status_photos_ep)
    r.add_get('/admin/api/photos/immich', admin.immich_photos_ep)
    r.add_post('/admin/api/photos/immich', admin.immich_photos_ep)
    r.add_get('/admin/api/ota', admin.get_ota)
    r.add_post('/admin/api/ota', admin.post_ota)
    r.add_get('/admin/api/deps/status', admin.get_deps_status)
    r.add_post('/admin/api/deps/repair', admin.post_deps_repair)
    r.add_get('/admin/api/clash-setup/status', admin.get_clash_setup_status)
    r.add_post('/admin/api/clash-setup/install', admin.post_clash_setup_install)
    r.add_post('/admin/api/clash-setup/uninstall', admin.post_clash_setup_uninstall)
    r.add_get('/admin/api/study-local/status', admin.get_study_local_status)
    r.add_post('/admin/api/study-local/install', admin.post_study_local_install)
    r.add_post('/admin/api/study-local/uninstall', admin.post_study_local_uninstall)
    r.add_get('/admin/api/clash-sub/status', admin.get_clash_sub_status)
    r.add_post('/admin/api/clash-sub/import', admin.post_clash_sub_import)
    r.add_post('/admin/api/clash-sub/rollback', admin.post_clash_sub_rollback)
    r.add_post('/admin/api/components/check', admin.post_components_check)
    r.add_get('/admin/api/songs', admin.songs)
    r.add_post('/admin/api/songs/upload', admin.upload)
    r.add_get('/admin/api/songs/file', admin.song_file)
    r.add_post('/admin/api/songs/delete', admin.delete)
    r.add_post('/admin/api/songs/restore', admin.restore)
    r.add_post('/admin/api/songs/purge', admin.purge)
    r.add_post('/admin/api/songs/rename', admin.rename)
    r.add_post('/admin/api/songs/move', admin.move)
    r.add_post('/admin/api/songs/mkdir', admin.mkdir)
    r.add_post('/admin/api/songs/rmdir', admin.rmdir)
    r.add_post('/admin/api/songs/play', admin.play)
    r.add_get('/admin/api/songs/import', admin.import_status)
    r.add_post('/admin/api/songs/import', admin.import_start)
    r.add_post('/admin/api/songs/import/cancel', admin.import_cancel)
    r.add_get('/admin/api/music/status', admin.music_status)
    r.add_post('/admin/api/music/control', admin.music_control)
    r.add_get('/admin/api/qqmusic/subsonic', admin.qq_subsonic)
    r.add_post('/admin/api/qqmusic/subsonic', admin.qq_subsonic)
    r.add_get('/admin/api/settings', admin.get_settings)
    r.add_post('/admin/api/settings/llm', admin.save_settings_llm)
    r.add_post('/admin/api/settings/memory', admin.save_settings_memory)
    r.add_post('/admin/api/settings/voice', admin.save_settings_voice)
    r.add_post('/admin/api/wake/preview', admin.preview_wake_word)
    r.add_post('/admin/api/wake/custom', admin.mutate_wake_word)
    r.add_get('/admin/api/muse/status', admin.muse_status)
    r.add_post('/admin/api/muse/token', admin.muse_token)
    r.add_post('/admin/api/muse/install', admin.muse_install)
    r.add_post('/admin/api/muse/uninstall', admin.muse_uninstall)
    r.add_post('/admin/api/muse/pair', admin.muse_pair)
    r.add_post('/admin/api/muse/config', admin.muse_config)
    r.add_get('/admin/api/muse/family', admin.muse_family)
    r.add_post('/admin/api/muse/family', admin.muse_family)
    r.add_get('/admin/api/muse/storage', admin.muse_storage)
    r.add_post('/admin/api/muse/storage', admin.muse_storage)
    r.add_post('/admin/api/muse/inbox/clear', admin.muse_inbox_clear)
    r.add_post('/admin/api/muse/test', admin.muse_test)
    r.add_post('/admin/api/muse/proactive/test', admin.muse_proactive_test)
    r.add_post('/admin/api/muse/scene', admin.muse_scene)
    r.add_get('/admin/api/muse/ops', admin.muse_ops_get)
    r.add_post('/admin/api/muse/ops/keygen', admin.muse_ops_keygen)
    r.add_post('/admin/api/muse/ops/ssh/save', admin.muse_ops_ssh_save)
    r.add_post('/admin/api/muse/ops/ssh/delete', admin.muse_ops_ssh_delete)
    r.add_post('/admin/api/muse/ops/ssh/toggle', admin.muse_ops_ssh_toggle)
    r.add_post('/admin/api/muse/ops/ssh/test', admin.muse_ops_ssh_test)
    r.add_post('/admin/api/muse/ops/lan/save', admin.muse_ops_lan_save)
    r.add_post('/admin/api/muse/ops/lan/delete', admin.muse_ops_lan_delete)
    r.add_post('/admin/api/muse/ops/lan/toggle', admin.muse_ops_lan_toggle)
    r.add_post('/admin/api/muse/ops/lan/test', admin.muse_ops_lan_test)
    r.add_post('/admin/api/muse/ops/audit/clear', admin.muse_ops_audit_clear)
    r.add_post('/admin/api/settings/apis', admin.save_settings_apis)
    r.add_post('/admin/api/settings/study', admin.save_settings_study)
    r.add_post('/admin/api/settings/extra', admin.save_settings_extra)
    r.add_post('/admin/api/settings/failover', admin.save_settings_failover)
    r.add_get('/admin/api/timezones', admin.get_timezones)
    r.add_get('/admin/api/screen-log', admin.get_screen_log)
    r.add_post('/admin/api/settings/device', admin.save_settings_device)
    r.add_post('/admin/api/settings/test', admin.test_settings)
    r.add_get('/admin/api/backup/info', admin.backup_info_ep)
    r.add_get('/admin/api/backup/export', admin.backup_export_ep)
    r.add_post('/admin/api/backup/import', admin.backup_import_ep)
    r.add_get('/admin/api/chat/history', admin.get_chat_history)
    r.add_post('/admin/api/chat/clear', admin.clear_chat_history)
    r.add_get('/admin/api/clash', admin.clash)
    r.add_route('*', '/admin/api/clash/{tail:.*}', admin.clash)
    async def _clash_ui_slash(_request):
        raise web.HTTPPermanentRedirect('/admin/clash-ui/')

    r.add_get('/admin/clash-ui', _clash_ui_slash)
    r.add_get('/admin/clash-ui/{path:.*}', admin.clash_ui)

    async def _startup(app_):
        is_real_cs = isinstance(aiohttp.ClientSession, type) and getattr(aiohttp.ClientSession, '__module__', '').startswith('aiohttp')
        admin.sess = (
            aiohttp.ClientSession(
                trust_env=False,
                connector=aiohttp.TCPConnector(limit=24, keepalive_timeout=65.0, ttl_dns_cache=300),
            )
            if is_real_cs else aiohttp.ClientSession(trust_env=False)
        )
        loop = asyncio.get_running_loop()
        # 上次没传完的，在后台清：U 盘反应慢的时候，后台也照样先开起来
        app_['_partials_handle'] = loop.call_later(2.0, lambda: loop.run_in_executor(None, cleanup_partials, 0))

        def _trim_admin_heap():
            _trim_admin_heap_now(force=True)
        heap_handle = loop.call_later(1.5, _trim_admin_heap)
        app_['_heap_handle'] = heap_handle

        async def _purge_loop():
            ticks = 0
            last_deep_trim = 0.0
            while True:
                if ticks % 60 == 0:
                    with contextlib.suppress(Exception):
                        await loop.run_in_executor(None, admin._locked, admin.trash.purge)
                await asyncio.sleep(60)
                ticks += 1
                with contextlib.suppress(Exception):
                    now_m = time.monotonic()
                    idle_elapsed = now_m - admin.last_active_mono
                    if admin.active_reqs == 0 and admin.ws_count == 0 and idle_elapsed >= 180.0:
                        admin._invalidate_songs_cache()
                        admin._ms_http_memo = None
                        _STORAGE_CACHE['data'] = None
                        _STORAGE_CACHE['at'] = 0.0
                        c_ui = getattr(admin, '_clash_ui_cache', None)
                        if isinstance(c_ui, dict):
                            c_ui.clear()
                        deep_idle = (
                            idle_elapsed >= 900.0
                            and not (admin.job and admin.job.state == 'running')
                        )
                        if deep_idle and (now_m - last_deep_trim) >= 600.0:
                            last_deep_trim = now_m
                            await loop.run_in_executor(None, admin.auth.purge_expired)
                            _trim_admin_heap_now(force=True)
                        else:
                            _trim_admin_heap_now()
        app_[PURGE_TASK_KEY] = asyncio.ensure_future(_purge_loop())

    async def _shutdown(_app):
        for r_up in list(admin.open_clash_reqs):
            with contextlib.suppress(Exception):
                r_up.close()
        close_coros = []
        for ws_d, ws_u in list(admin.open_ws):
            close_coros.append(ws_u.close())
            close_coros.append(ws_d.close())
        if close_coros:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.gather(*close_coros, return_exceptions=True), timeout=1.5)

    async def _cleanup(app_):
        for hk in ('_partials_handle', '_heap_handle'):
            hd = app_.pop(hk, None)
            if hd is not None:
                hd.cancel()
        if admin.job and admin.job.state == 'running':
            admin.job.cancel = True
            if admin.job_thread and admin.job_thread.is_alive():
                await asyncio.get_running_loop().run_in_executor(None, admin.job_thread.join, 1.5)
        t = app_.get(PURGE_TASK_KEY)
        if t:
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
        if admin.sess:
            await admin.sess.close()

    app.on_startup.append(_startup)
    app.on_shutdown.append(_shutdown)
    app.on_cleanup.append(_cleanup)
    return app


def cli_set_password() -> int:
    raw = sys.stdin.readline().rstrip('\r\n')
    if STATE_DIR.is_symlink():
        print('拒绝操作符号链接状态目录', file=sys.stderr)
        return 2
    if raw == '':
        for name in ('sessions.json', 'auth.json'):
            fp = STATE_DIR / name
            if fp.is_symlink():
                continue
            with contextlib.suppress(FileNotFoundError):
                fp.unlink()
        _mark_auth_initialized(STATE_DIR)
        WanGate(STATE_DIR).set_enabled(False)
        print('已取消管理后台密码：现在和远程可视一样，只有连上指定的 VPS 节点或在家里局域网才能打开。')
        return 0
    if ':' in raw:
        u_part, pw = raw.split(':', 1)
        if u_part == '':
            uname = Auth(STATE_DIR).username()
        else:
            try:
                uname = clean_username(u_part)
            except ApiError as e:
                print(e.msg, file=sys.stderr)
                return 2
    else:
        uname = Auth(STATE_DIR).username()
        pw = raw
    if len(pw) < MIN_PASSWORD:
        print(f'密码至少 {MIN_PASSWORD} 位，没有修改。', file=sys.stderr)
        return 2
    if len(pw) > 128:
        print('密码太长了，没有修改。', file=sys.stderr)
        return 2
    write_private_json(STATE_DIR / 'sessions.json', {})          # 所有设备都要用新密码重新登录
    write_private_json(STATE_DIR / 'auth.json', hash_password(pw, uname))
    _mark_auth_initialized(STATE_DIR)
    print(f'管理后台账号（{uname}）与密码已设置，所有设备需要用新凭据重新登录。')
    return 0


def _systemd_listen_socket():
    """Return non-blocking listening socket passed by systemd socket activation (fd=3), else None."""
    try:
        pid_ok = os.environ.get('LISTEN_PID') == str(os.getpid())
        fds = int(os.environ.get('LISTEN_FDS', '0') or '0')
    except ValueError:
        return None
    if not pid_ok or fds < 1:
        return None
    os.environ.pop('LISTEN_PID', None)
    os.environ.pop('LISTEN_FDS', None)
    os.environ.pop('LISTEN_FDNAMES', None)
    sock = socket.socket(family=socket.AF_INET, type=socket.SOCK_STREAM, fileno=3)
    sock.setblocking(False)
    return sock


_ADM_PHOTO_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix='adm-photo')
atexit.register(_ADM_PHOTO_POOL.shutdown, False)
_ADM_PHOTO_BG_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='adm-photo-bg')
atexit.register(_ADM_PHOTO_BG_POOL.shutdown, False)
_ADM_INBOX_BG_LOCK = threading.Lock()
_ADM_INBOX_BG_ACTIVE = False
_ADM_LOCALIZE_ACTIVE = 0


def _schedule_adm_inbox_bg() -> None:
    global _ADM_INBOX_BG_ACTIVE
    with _ADM_INBOX_BG_LOCK:
        if _ADM_INBOX_BG_ACTIVE:
            return
        _ADM_INBOX_BG_ACTIVE = True

    def _run_inbox() -> None:
        global _ADM_INBOX_BG_ACTIVE
        try:
            if _ts_photos is not None:
                _ts_photos.ingest_local_inbox(HOME_STATE)
        except Exception:
            pass
        finally:
            with _ADM_INBOX_BG_LOCK:
                _ADM_INBOX_BG_ACTIVE = False

    try:
        _ADM_PHOTO_BG_POOL.submit(_run_inbox)
    except Exception:
        with _ADM_INBOX_BG_LOCK:
            _ADM_INBOX_BG_ACTIVE = False


def _admin_busy(admin: Admin) -> bool:
    return (
        bool(admin.open_ws)
        or bool(admin.open_clash_reqs)
        or getattr(admin, 'active_reqs', 0) > 0
        or sum(admin.inflight_bytes.values()) > 0
        or bool(admin.job and admin.job.state == 'running')
        or admin.limiter.holding()
        or bool(_ADM_INBOX_BG_ACTIVE)
        or _ADM_LOCALIZE_ACTIVE > 0
        or bool(_ts_photos is not None and (_ts_photos.immich_active() or _ts_photos.get_sync_status(HOME_STATE).get('running')))
    )


async def _serve_admin(admin: Admin):
    sd_sock = _systemd_listen_socket()
    runner = web.AppRunner(make_app(admin), access_log=None, handle_signals=False)
    await runner.setup()
    stop_ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_ev.set)

    idle_task = None
    try:
        if sd_sock is not None:
            site = web.SockSite(runner, sd_sock, shutdown_timeout=5.0)
            await site.start()
            idle_sec = max(0, int(os.environ.get('ADMIN_IDLE_EXIT_SEC', '300') or '300'))
            log.info('socket-activated mode (idle auto-exit=%ds)', idle_sec)
            if idle_sec > 0:
                async def _idle_watch():
                    while not stop_ev.is_set():
                        await asyncio.sleep(min(15.0, max(0.5, idle_sec / 3.0)))
                        if _admin_busy(admin):
                            admin.last_active_mono = time.monotonic()
                            continue
                        if time.monotonic() - admin.last_active_mono >= idle_sec:
                            with contextlib.suppress(Exception):
                                await loop.run_in_executor(None, admin.auth.purge_expired)
                            if _admin_busy(admin) or time.monotonic() - admin.last_active_mono < idle_sec:
                                continue
                            log.info('idle for %ds, parking cleanly until next request', idle_sec)
                            stop_ev.set()
                            return
                idle_task = asyncio.create_task(_idle_watch())
        else:
            site = web.TCPSite(runner, host=BIND, port=PORT, reuse_address=True, shutdown_timeout=5.0)
            await site.start()
        await stop_ev.wait()
    finally:
        if idle_task is not None:
            idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await idle_task
        await runner.cleanup()


def _ensure_production_default_auth(admin: Admin) -> bool:
    if (STATE_DIR / '.auth_initialized').exists() or admin.auth.record() is not None:
        return False
    admin.auth.set_password_record(hash_password('admin', 'admin'))
    log.info('initialized default admin credentials (admin/admin)')
    return True


def main():
    ap = argparse.ArgumentParser(description='联想 View 管理后台')
    ap.add_argument('--set-password', action='store_true', help='从标准输入读一行作为新密码')
    args = ap.parse_args()
    if args.set_password:
        sys.exit(cli_set_password())
    os.umask(0o022)
    admin = Admin()
    _ensure_production_default_auth(admin)
    if not admin.secret:
        log.warning('mihomo secret not found; Clash calls go without a key')
    asyncio.run(_serve_admin(admin))


if __name__ == '__main__':
    main()
