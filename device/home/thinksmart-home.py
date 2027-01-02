#!/opt/thinksmart-addons/venv/bin/python
"""ThinkSmart View home page service (http://127.0.0.1:8095/).

Serves the big-screen home shell (clock, weather, lunar calendar, music, tools, family
message board, photos, market, Home Assistant quick panel) behind home_overlay.js.
See docs/CODE_MAP.md for the full route & module index.
"""
from __future__ import annotations
import array
import asyncio
import atexit
import base64
import collections
import concurrent.futures
import contextlib
import contextvars
import datetime as dt
import fcntl
import functools
import gzip
from email.utils import parsedate_to_datetime
import hashlib
import html
import io
import json
import logging
import math
import os
import re
import secrets
import select
import socket
import stat
import struct
import subprocess
import sys
import threading
try:
    threading.stack_size(1048576)
except (RuntimeError, ValueError):
    pass
import time
import urllib.parse
import zoneinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
from aiohttp import web
from thinksmart_http import accepts_gzip, etag_matches

sys.path.insert(0, '/opt/thinksmart-addons/vendor')
import calendar as _pycal
try:
    from lunar_python import Solar, Lunar, LunarYear, LunarMonth
    from lunar_python.util import HolidayUtil
except Exception:  # pragma: no cover - the page then shows the solar calendar only
    Solar = Lunar = LunarYear = LunarMonth = None
    HolidayUtil = None
_ORIG_SOLAR = Solar
_ORIG_HOLIDAY_UTIL = HolidayUtil
try:
    from thinksmart_display import send_preview  # /usr/local/bin, next to this script
except Exception:  # pragma: no cover
    send_preview = None

for _plg_dir in ('/usr/local/bin', str(Path(__file__).resolve().parents[1] / 'system' / 'bin')):
    if os.path.isdir(_plg_dir) and _plg_dir not in sys.path:
        sys.path.append(_plg_dir)
import thinksmart_muse_rooms as _rooms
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
    import thinksmart_tz as _tz_mod
except Exception:
    _tz_mod = None
try:
    import thinksmart_ha as _ts_ha
except Exception:
    _ts_ha = None

_IO_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix='home-io')
atexit.register(_IO_POOL.shutdown, False)
_PHOTO_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix='home-photo')
atexit.register(_PHOTO_POOL.shutdown, False)
_PHOTO_BG_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='home-photo-bg')
atexit.register(_PHOTO_BG_POOL.shutdown, False)

LOG = logging.getLogger('home')
PORT = 8095
SHARE = Path(os.environ.get('HOME_SHARE', '/usr/local/share/thinksmart-home'))
STATE = Path(os.environ.get('STATE_DIRECTORY', '/var/lib/thinksmart-home'))
CONFIG_PATH = STATE / 'config.json'
MSG_PATH = STATE / 'messages.json'
COUNTDOWN_PATH = STATE / 'countdowns.json'
HUB_CONFIG = Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/data/.config.yaml')
MUSIC = 'http://127.0.0.1:8091/api/music'
STUDY = 'http://127.0.0.1:8093'
CLIENT_API = os.environ.get('HOME_CLIENT_URL', 'http://127.0.0.1:8090')
_INIT_LOCAL_TZ = _tz_mod.get_local_tz() if _tz_mod is not None else ZoneInfo('Asia/Shanghai')
LOCAL_TZ = _INIT_LOCAL_TZ


def _local_tz():
    if LOCAL_TZ is not _INIT_LOCAL_TZ:
        return LOCAL_TZ
    return _tz_mod.get_local_tz() if _tz_mod is not None else LOCAL_TZ


def _tz_key(tz=None) -> str:
    tz_obj = _local_tz() if tz is None else tz
    if _tz_mod is not None:
        return _tz_mod.tz_key(tz_obj)
    return getattr(tz_obj, 'key', None) or str(tz_obj)


def _is_china_tz(tz=None) -> bool:
    tz_obj = _local_tz() if tz is None else tz
    if _tz_mod is not None:
        return _tz_mod.is_china_timezone(tz_obj)
    return _tz_key(tz_obj) in ('Asia/Shanghai', 'Asia/Chongqing', 'Asia/Harbin', 'Asia/Urumqi', 'Asia/Kashgar', 'PRC')


def _make_local_dt(day: dt.date, h: int, m: int, tz, s: int = 0, us: int = 0) -> dt.datetime:
    cand = dt.datetime(day.year, day.month, day.day, h, m, s, us, fold=0, tzinfo=tz)
    try:
        return cand.astimezone(dt.timezone.utc).astimezone(tz)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return cand
DEFAULT_CITY = os.environ.get('WEATHER_DEFAULT_CITY', '北京')
EXTRA_WEATHER_CITIES = tuple(c.strip() for c in os.environ.get('WEATHER_EXTRA_CITIES', '上海,广州,深圳').split(',') if c.strip())
ALLOWED_HOSTS = {'127.0.0.1:8095', 'localhost:8095'}
ALLOWED_ORIGINS = {f'http://{h}:{p}' for h in ('127.0.0.1', 'localhost') for p in (8090, 8091, 8092, 8095)}
MAX_MSG_CHARS = 200
# 2026-11-20 Claude: 机身重力感应（BMA253，走 iio），外层页面每 0.45 秒问一次，判断该横版还是竖版。
# 按文件找加速度计，不写死 iio:device0；找不到时 30 秒内不再重找。HOME_IIO_DIR 给测试用。
_ACCEL_CACHE = {'dir': None, 'checked': 0.0, 'seen': False, 'sample': None, 'sample_dir': None, 'sample_at': 0.0}
_ACCEL_FDS = {'dir': None, 'fds': None}
_ACCEL_FD_LOCK = threading.RLock()


def _close_accel_fds():
    with _ACCEL_FD_LOCK:
        fds = _ACCEL_FDS.get('fds')
        _ACCEL_FDS['fds'] = None
        _ACCEL_FDS['dir'] = None
    if fds:
        for fd in fds:
            with contextlib.suppress(OSError):
                os.close(fd)


def _accel_dir():
    d = _ACCEL_CACHE.get('dir')
    if d is not None:
        return d
    now = time.monotonic()
    cooldown = 2.0 if _ACCEL_CACHE.get('seen') else 30.0
    if _ACCEL_CACHE.get('checked') and now - _ACCEL_CACHE['checked'] < cooldown:
        return None
    _ACCEL_CACHE['checked'] = now
    base = Path(os.environ.get('HOME_IIO_DIR', '/sys/bus/iio/devices'))
    try:
        for cand in sorted(base.iterdir()):
            if (cand / 'in_accel_x_raw').exists() and (cand / 'in_accel_y_raw').exists():
                _ACCEL_CACHE['dir'] = cand
                _ACCEL_CACHE['seen'] = True
                return cand
    except OSError:
        pass
    return None


MAX_MSGS = 20                    # 11-12: the latest 20 (reminders still to come are kept apart, see _trim_items)
MAX_PENDING = 20
MIN_VOICE_SEC = 1.0              # 11-12: shorter recordings are not sent
RECALL_SEC = 120                 # a message can be taken back within 2 minutes
WEEKDAY_CN = '一二三四五六日'
MSG_RATE = (20, 3600)            # at most 20 new messages per hour
MAX_VOICE_WAV = 2 * 1024 * 1024  # 2026-11-12: voice up to 60 s (16 kHz mono WAV is about 1.9 MB)
MAX_VOICE_MP3 = 384 * 1024
MAX_VOICE_SEC = 60.0
# 2026-11-12 (Claude): who a message is from (or, for a reminder, who it is for), the screen's quick replies,
# voice transcripts, timed reminders
# 没有自己改过名单时的默认称呼。每台屏幕自己的名单在「家庭成员」里改，存在 message_family.json（r114：
# 真实的名字只放在那里，不写进代码）；顺序是爸爸、妈妈、老大、老二，小麦和 Muse 听到「大宝」「二宝」时照这个顺序认人
FAMILY = ('爸爸', '妈妈', '姐姐', '弟弟')
QUICK_DEFAULT = ('👌 收到啦', '📚 正在学习', '🍚 马上来', '📞 有空打给我', '🍽️ 吃过饭了', '✍️ 作业写完了', '😴 准备睡觉了')
MAX_QUICK, MAX_QUICK_CHARS = 8, 14
MAX_TRANSCRIPT = 400
REMIND_AHEAD_MAX = 366 * 86400   # 2026-12-23: was 8 days; 「下个月 3 号提醒我」 was refused
CALL_FLAG = Path('/run/user/1000/intercom-call-active')
MIRROR_FLAG = Path('/run/user/1000/uxplay-mirroring-active')
AUDIO_MIRROR_FLAG = Path('/run/user/1000/uxplay-audio-active')
SUNRISE_RUNTIME_PATH = Path('/run/user/1000/thinksmart-sunrise.json')


def _media_busy() -> bool:
    return CALL_FLAG.exists() or MIRROR_FLAG.exists() or AUDIO_MIRROR_FLAG.exists()


def _read_boot_id() -> str:
    with contextlib.suppress(OSError):
        return Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()[:64]
    return ''
WEATHER_TTL = 900
# Each device owns its local request ledger, including retries and city searches.
QW_DAILY_LIMIT = 700
QW_RAIN_TTL = 600
QW_PREVIEW_TTL = 3600
QW_GEO_REUSE = 7 * 86400  # confirmed locations on restart only
_QW_HOME = contextvars.ContextVar('qw_home', default=False)
_QW_MANUAL = contextvars.ContextVar('qw_manual', default=False)
_QW_COMPONENTS = {
    'forecast:current': (WEATHER_TTL, 'now'),
    'forecast:daily3': (10800, 'daily'),
    'forecast:daily7': (10800, 'daily'),
    'forecast:hourly': (3600, 'hourly'),
    '/v7/indices/1d': (21600, 'daily'),
    '/geo/v2/city/lookup': (0, 'location'),  # successes already live in locs / locs_by_id
}
WEATHER_RETRY = 30
WEATHER_BOOT_CLOCK_LIMIT = 90  # seconds since boot, never since a home service restart
_WEATHER_TIME_SYNCED = Path('/run/systemd/timesync/synchronized')
WEATHER_H24_RETRY = 300        # 2026-12-03 Claude: a detail saved without the 24h list is refreshed after 5 min, not 15
WEATHER_FALLBACK_TTL = 300     # try the configured source again sooner after a fallback
QW_HOST_RE = re.compile(r'^(?:[a-z0-9-]+\.)*(?:qweatherapi\.com|qweather\.com)$')
OM_GEO_URL = os.environ.get('HOME_OPEN_METEO_GEO_URL', 'https://geocoding-api.open-meteo.com/v1/search')
OM_GEO_GET_URL = os.environ.get('HOME_OPEN_METEO_GEO_GET_URL', 'https://geocoding-api.open-meteo.com/v1/get')
OM_FORECAST_URL = os.environ.get('HOME_OPEN_METEO_FORECAST_URL', 'https://api.open-meteo.com/v1/forecast')
OM_AIR_URL = os.environ.get('HOME_OPEN_METEO_AIR_URL', 'https://air-quality-api.open-meteo.com/v1/air-quality')
MET_FORECAST_URL = 'https://api.met.no/weatherapi/locationforecast/2.0/compact'
CIVIL_FORECAST_URL = 'https://www.7timer.info/bin/api.pl'
WEATHER_AGENT = 'ThinkSmart-View/1.0 (+https://github.com/fubin0478/thinksmart-view)'
QW_PRIMARY_TIMEOUT = 4.0
QW_OPTIONAL_TIMEOUT = 2.5
FREE_FORECAST_TIMEOUT = 4.0
FREE_AIR_TIMEOUT = 3.0
_OM_CLASH_PROXY = os.environ.get('HOME_CLASH_PROXY', 'http://127.0.0.1:7890').strip()
_OM_PROXY_CACHE = {'at': -1e9, 'url': None}


def _om_local_proxy(target_url: str) -> str | None:
    """Return local Clash HTTP proxy if running, skipping loopback URLs (keeps offline tests direct)."""
    if not _OM_CLASH_PROXY:
        return None
    try:
        host = (urllib.parse.urlsplit(target_url).hostname or '').lower()
    except ValueError:
        return None
    if not host or host in ('127.0.0.1', 'localhost', '::1') or host.startswith('127.'):
        return None
    now_m = time.monotonic()
    if now_m - _OM_PROXY_CACHE['at'] < 5.0:
        return _OM_PROXY_CACHE['url']
    found = None
    try:
        sp = urllib.parse.urlsplit(_OM_CLASH_PROXY)
        p_host = sp.hostname or '127.0.0.1'
        p_port = sp.port or 7890
        with socket.create_connection((p_host, p_port), timeout=0.25):
            found = _OM_CLASH_PROXY
    except OSError:
        found = None
    _OM_PROXY_CACHE['at'] = now_m
    _OM_PROXY_CACHE['url'] = found
    return found


async def _om_local_proxy_async(target_url: str) -> str | None:
    """Non-blocking wrapper for _om_local_proxy so event loop is never stalled by Clash socket probe."""
    if not _OM_CLASH_PROXY:
        return None
    now_m = time.monotonic()
    if now_m - _OM_PROXY_CACHE['at'] < 5.0:
        try:
            host = (urllib.parse.urlsplit(target_url).hostname or '').lower()
        except ValueError:
            return None
        if not host or host in ('127.0.0.1', 'localhost', '::1') or host.startswith('127.'):
            return None
        return _OM_PROXY_CACHE['url']
    return await asyncio.get_running_loop().run_in_executor(_IO_POOL, _om_local_proxy, target_url)


def _qw_jwt_configured() -> bool:
    """True when Ed25519 JWT credentials exist on disk (even before NTP sync or during temporary lockout)."""
    hit, _ = _qw_jwt_prod_fast()
    if hit:
        with _QW_JWT_LOCK:
            return _QW_JWT.get('cfg') is not None
    with _QW_JWT_LOCK:
        return _qw_jwt_cfg() is not None
SOLAR_FEST_SKIP = {'万圣节', '万圣节前夜', '愚人节', '感恩节', '消费者权益日', '平安夜'}
FEST_SHORT = {'元旦节': '元旦', '国庆节': '国庆', '劳动节': '劳动节'}
WEEK_CN = '一二三四五六日'
SESSION = web.AppKey('session', aiohttp.ClientSession)
_ORIG_CLIENT_SESSION = aiohttp.ClientSession
_SHARED_SSL_CTX = None
_LAST_TRIM_MONO = 0.0


def _get_ssl_ctx():
    global _SHARED_SSL_CTX
    if _SHARED_SSL_CTX is None:
        import ssl
        _SHARED_SSL_CTX = ssl.create_default_context()
    return _SHARED_SSL_CTX


def _trim_idle_heap() -> bool:
    global _LAST_TRIM_MONO
    now_m = time.monotonic()
    if now_m - _LAST_TRIM_MONO < 30.0:
        return False
    _LAST_TRIM_MONO = now_m
    try:
        import ctypes
        import gc
        gc.collect()
        ctypes.CDLL('libc.so.6').malloc_trim(0)
        return True
    except Exception:
        return False


# ---- small file helpers ---------------------------------------------------------------
def _read_regular_bytes(path, max_bytes, private=False):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            raise OSError('not a bounded regular file')
        if private and (st.st_mode & 0o077) != 0 and st.st_uid == os.getuid():
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
        # Most config files fit in one read. Still probe for growth after fstat.
        first = os.read(fd, min(65536, max_bytes + 1))
        if len(first) > max_bytes:
            raise OSError('file too large')
        part = os.read(fd, min(65536, max_bytes + 1 - len(first)))
        if not part:
            return first
        with io.BytesIO() as buf:
            buf.write(first)
            while part:
                buf.write(part)
                if buf.tell() > max_bytes:
                    raise OSError('file too large')
                part = os.read(fd, min(65536, max_bytes + 1 - buf.tell()))
            return buf.getvalue()
    finally:
        os.close(fd)


def _harden_private_dir(d):
    with contextlib.suppress(OSError):
        st = os.lstat(d)
        # 带粘滞位的是公用目录（/tmp）：以 root 跑测试时也不能把它收成 0700（2026-11-25 真发生过）
        if stat.S_ISDIR(st.st_mode) and not st.st_mode & stat.S_ISVTX and (st.st_mode & 0o077) != 0 and st.st_uid == os.getuid():
            os.chmod(d, 0o700)


def _state_file_lock(path: Path):
    @contextlib.contextmanager
    def _cm():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lp = path.with_name(f'.{path.name}.lock')
        fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    return _cm()


def _set_aside_bad(path):
    """读不懂的数据文件改名成 .bad 留着：不然下一次保存就把家里的留言、提醒、课程表换成空的了。"""
    path = Path(path)
    with contextlib.suppress(OSError):
        if path.is_file() and not path.is_symlink():
            os.replace(path, path.with_name(path.name + '.bad'))
            LOG.error('%s is unreadable, starting empty (kept as %s.bad)', path.name, path.name)


def _stored_json(path, max_bytes, kind):
    """One of our own data files, its JSON being a `kind` (dict or list); None when there is none (yet),
    or when it is damaged: then it is kept as .bad. A read error is tried again first."""
    for attempt in range(3):
        try:
            raw = json.loads(_read_regular_bytes(path, max_bytes, private=True).decode('utf-8'))
            if isinstance(raw, kind):
                return raw
            break
        except FileNotFoundError:
            return None
        except OSError:
            if attempt < 2:
                time.sleep(0.05)
        except (ValueError, RecursionError):
            break
    _set_aside_bad(path)
    return None


def _write_private_json(path, obj):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _harden_private_dir(path.parent)
    tmp = path.parent / f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp'
    created = False
    try:
        if path.is_symlink():
            raise OSError('refusing symlink')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        created = True
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(json.dumps(obj, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())
        if path.is_symlink():
            raise OSError('refusing symlink')
        os.replace(tmp, path)
        created = False
    finally:
        if created:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)


_HOME_CFG_MEMO = {'key': None, 'val': None, 'checked_mono': 0.0}
_PROD_CONFIG_PATH = Path('/var/lib/thinksmart-home/config.json')
_CITY_NAME_MAX = 40
_CITY_ID_RE = re.compile(r'^[A-Za-z0-9]{1,32}$')


def _clean_city_ids(raw_ids, allowed_names=None) -> dict[str, str]:
    if not isinstance(raw_ids, dict):
        return {}
    allowed_set = set(allowed_names) if allowed_names is not None else None
    out = {}
    for k, v in raw_ids.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        ks = k.strip()
        vs = v.strip()
        if 0 < len(ks) <= _CITY_NAME_MAX and _CITY_ID_RE.fullmatch(vs):
            if allowed_set is None or ks in allowed_set:
                out[ks] = vs
    return out


def _default_home_theme_payload() -> dict:
    if _ts_themes is not None:
        return _ts_themes.active_home_theme_payload({})
    return {'active': 'classic', 'dock_order': []}


def _home_theme_copy(ht: dict) -> dict:
    """2026-12-17 Claude r84: a fresh copy of the screen's theme payload (画报 also carries its backdrop choice).
    r86: and the dock buttons switched off in the theme store (`dock_hidden`, only there when not empty)."""
    out = {'active': ht['active'], 'dock_order': list(ht['dock_order'])}
    if isinstance(ht.get('backdrop'), str):
        out['backdrop'] = ht['backdrop']
    if isinstance(ht.get('dock_hidden'), list) and ht['dock_hidden']:
        out['dock_hidden'] = list(ht['dock_hidden'])
    return out


def load_config():
    now_m = time.monotonic()
    if CONFIG_PATH == _PROD_CONFIG_PATH and _HOME_CFG_MEMO['val'] is not None and (now_m - _HOME_CFG_MEMO['checked_mono']) < 1.5:
        v = _HOME_CFG_MEMO['val']
        ht = v.get('home_theme') or _default_home_theme_payload()
        return {
            'city': v['city'],
            'extra_cities': list(v['extra_cities']),
            'city_ids': dict(v['city_ids']),
            'home_theme': _home_theme_copy(ht),
        }
    p_str = str(CONFIG_PATH)
    try:
        st = os.lstat(CONFIG_PATH)
        sig = (p_str, st.st_ino, st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else (p_str, 'bad')
    except OSError:
        sig = (p_str, None)
    _HOME_CFG_MEMO['checked_mono'] = now_m
    if _HOME_CFG_MEMO['key'] == sig and _HOME_CFG_MEMO['val'] is not None:
        v = _HOME_CFG_MEMO['val']
        ht = v.get('home_theme') or _default_home_theme_payload()
        return {
            'city': v['city'],
            'extra_cities': list(v['extra_cities']),
            'city_ids': dict(v['city_ids']),
            'home_theme': _home_theme_copy(ht),
        }
    cfg = {
        'city': DEFAULT_CITY,
        'extra_cities': list(EXTRA_WEATHER_CITIES),
        'city_ids': {},
        'home_theme': _default_home_theme_payload(),
    }
    if sig[1] not in (None, 'bad'):
        with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
            raw = json.loads(_read_regular_bytes(CONFIG_PATH, 65536, private=True).decode('utf-8'))
            if isinstance(raw, dict):
                if isinstance(raw.get('city'), str) and 0 < len(raw['city'].strip()) <= _CITY_NAME_MAX:
                    cfg['city'] = raw['city'].strip()
                if isinstance(raw.get('extra_cities'), list):
                    extras = []
                    for item in raw['extra_cities'][:8]:
                        if isinstance(item, str):
                            s = item.strip()
                            if 0 < len(s) <= _CITY_NAME_MAX and s != cfg['city'] and s not in extras:
                                extras.append(s)
                    cfg['extra_cities'] = extras
                cfg['city_ids'] = _clean_city_ids(raw.get('city_ids'), [cfg['city']] + cfg['extra_cities'])
                if _ts_themes is not None:
                    cfg['home_theme'] = _ts_themes.active_home_theme_payload(raw)
    _HOME_CFG_MEMO['key'] = sig
    ht_c = cfg['home_theme']
    _HOME_CFG_MEMO['val'] = {
        'city': cfg['city'],
        'extra_cities': list(cfg['extra_cities']),
        'city_ids': dict(cfg['city_ids']),
        'home_theme': _home_theme_copy(ht_c),
    }
    return cfg


def get_config_city() -> str:
    now_m = time.monotonic()
    if CONFIG_PATH == _PROD_CONFIG_PATH and _HOME_CFG_MEMO['val'] is not None and (now_m - _HOME_CFG_MEMO['checked_mono']) < 1.5:
        return _HOME_CFG_MEMO['val']['city']
    return load_config()['city']


def get_config_home_theme() -> dict:
    now_m = time.monotonic()
    if CONFIG_PATH == _PROD_CONFIG_PATH and _HOME_CFG_MEMO['val'] is not None and (now_m - _HOME_CFG_MEMO['checked_mono']) < 1.5:
        ht = _HOME_CFG_MEMO['val'].get('home_theme') or _default_home_theme_payload()
        return _home_theme_copy(ht)
    return load_config()['home_theme']


# ---- weather (QWeather, same key as the hub's get_weather plugin) -----------------------
_ASR_EP_CACHE: dict = {'key': None, 'val': None}


def asr_endpoint(path=HUB_CONFIG):
    """2026-11-12: the hub's MacASR entry (the Mac recognizer XiaoZhi uses): {url, model, language, prompt, key}."""
    try:
        p = Path(path)
        if p.parent.is_symlink() or p.is_symlink():
            return None
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode):
            return None
        ck = (str(p), st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if _ASR_EP_CACHE.get('key') == ck:
        cached_ep = _ASR_EP_CACHE.get('val')
        return dict(cached_ep) if isinstance(cached_ep, dict) else None
    try:
        text = _read_regular_bytes(p, 1024 * 1024).decode('utf-8')
    except (OSError, UnicodeDecodeError):
        return None
    out, base = {}, None
    if text.lstrip().startswith('{'):
        with contextlib.suppress(ValueError, TypeError):
            d = json.loads(text)
            if isinstance(d, dict):
                mac = (d.get('ASR') if isinstance(d.get('ASR'), dict) else {}).get('MacASR') or d.get('MacASR')
                if isinstance(mac, dict):
                    for k in ('base_url', 'model_name', 'language', 'prompt', 'api_key'):
                        if mac.get(k) is not None:
                            out[k] = str(mac[k]).strip()
    if not out:
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            indent = len(line) - len(line.lstrip(' '))
            if base is None:
                if re.match(r'^MacASR\s*:\s*(#.*)?$', stripped):
                    base = indent
                continue
            if indent <= base:
                break
            m = re.match(r'^(base_url|model_name|language|prompt|api_key)\s*:\s*(?:"([^"]*)"|\'([^\']*)\'|([^#\r\n]+?))\s*(?:#.*)?$', stripped)
            if m:
                out[m.group(1)] = next((g for g in m.groups()[1:] if g is not None), '').strip()
    url = out.get('base_url') or ''
    if not re.match(r'^https?://[^\s]+/audio/transcriptions$', url):
        _ASR_EP_CACHE['key'] = ck
        _ASR_EP_CACHE['val'] = None
        return None
    raw_key = (out.get('api_key') or '').strip()
    if not raw_key or any(p in raw_key for p in ('你的', '选填', 'YOUR_', 'placeholder')):
        raw_key = ''
    else:
        try:
            raw_key.encode('latin-1')
        except UnicodeEncodeError:
            raw_key = ''
    ep = {'url': url, 'model': out.get('model_name') or '', 'language': out.get('language') or '',
          'prompt': out.get('prompt') or '', 'key': raw_key}
    _ASR_EP_CACHE['key'] = ck
    _ASR_EP_CACHE['val'] = dict(ep)
    return ep


def _mp3_to_wav16k(mp3_path) -> bytes:
    proc = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-i', str(mp3_path),
                           '-ar', '16000', '-ac', '1', '-f', 'wav', 'pipe:1'],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    if proc.returncode != 0 or len(proc.stdout) < 1000:
        raise OSError('decode failed')
    return proc.stdout


def _wav_pieces(wav16k: bytes, max_sec=20.0):
    """A 16 kHz mono WAV in pieces of at most max_sec, each cut at the quietest 0.1 s of the 2 s before the limit
    (smaller uploads through the home gateway, and words are not cut in half)."""
    import io as _io
    import wave as _wave
    with _wave.open(_io.BytesIO(wav16k)) as w:
        if w.getframerate() != 16000 or w.getnchannels() != 1 or w.getsampwidth() != 2:
            return [wav16k]
        pcm = array.array('h')
        pcm.frombytes(w.readframes(w.getnframes()))
    step, out, start = int(16000 * max_sec), [], 0
    while len(pcm) - start > step:
        best, cut = None, start + step
        for p in range(start + step - 32000, start + step - 1600, 800):
            e = sum(abs(x) for x in pcm[p:p + 1600:4])
            if best is None or e < best:
                best, cut = e, p + 800
        out.append(pcm[start:cut])
        start = cut
    out.append(pcm[start:])
    pieces = []
    for part in out:
        if len(part) < 4800:   # under 0.3 s: nothing to recognise
            continue
        buf = _io.BytesIO()
        with _wave.open(buf, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(part.tobytes())
        pieces.append(buf.getvalue())
    return pieces


def _series(m):
    """What makes two reminders the same one: words, who for, and how it repeats."""
    return (m.get('text'), m.get('who') or '', m.get('repeat') or '', tuple(m.get('days') or ()))


def _trim_items(items):
    """The latest MAX_MSGS messages, plus the reminders still to come (up to MAX_PENDING), in their order."""
    pend = [m for m in items if m.get('due') and not m.get('fired')]
    rest = [m for m in items if not (m.get('due') and not m.get('fired'))]
    keep = {m['id'] for m in rest[-MAX_MSGS:]} | {m['id'] for m in pend[-MAX_PENDING:]}
    return [m for m in items if m['id'] in keep]


def parse_days(v):
    """Weekdays 1 (Monday) .. 7 (Sunday) from [1, 3, 5] / '1,3,5' / '一三五' / '周一到周五' style text."""
    out = set()
    if isinstance(v, (list, tuple)):
        for x in v:
            if type(x) is int and 1 <= x <= 7:
                out.add(x)
            elif isinstance(x, str):
                out |= set(parse_days(x))
    elif isinstance(v, str):
        t = v.replace('星期', '周').replace('礼拜', '周')
        m = re.search(r'周?([一二三四五六日天])\s*[到至~-]\s*周?([一二三四五六日天])', t)
        if m:
            a, b = ('一二三四五六日'.index(c) + 1 if c != '天' else 7 for c in m.groups())
            out |= set(range(a, b + 1)) if a <= b else set()
        for c in t:
            if c in '1234567':
                out.add(int(c))
            elif c in '一二三四五六':
                out.add('一二三四五六'.index(c) + 1)
            elif c in '日天':
                out.add(7)
    return sorted(out)


def _month_day(v):
    """[15] from 15 / [15] / '15' / '15号' / '每月15号': the day of a monthly reminder ([] if there is none)."""
    if isinstance(v, (list, tuple)):
        v = v[0] if len(v) == 1 else None
    if isinstance(v, str):
        m = re.fullmatch(r'(?:每个?月)?\s*(\d{1,2}|[一二三四五六七八九十廿卅初]{1,3})\s*[号日]?', v.strip())
        v = _parse_cn_num(m.group(1)) if m else None
    return [v] if type(v) is int and 1 <= v <= 31 else []


def parse_repeat(repeat, days=None):
    """('daily' | 'workdays' | 'weekly', [weekdays] | 'monthly', [day of the month]) or (None, None) for a
    one-off reminder."""
    r = str(repeat or '').strip().lower().replace('至', '到')
    norm = r[2:].strip() if r.startswith('每个') else (r[1:].strip() if r.startswith('每') else r)
    if r in ('daily', 'everyday', 'every_day', '每天', '天天', '每日'):
        return 'daily', None
    if r in ('workdays', 'workday', 'weekdays', '工作日', '法定工作日', '每个工作日', '每工作日', '周一到周五', '每周一到周五') or norm in ('workdays', 'workday', 'weekdays', '工作日', '法定工作日', '周一到周五', '周一到五'):
        return 'workdays', None
    if r in ('weekly', 'every_week', '每周', '每星期', '每礼拜'):
        return 'weekly', parse_days(days)
    if r in ('monthly', 'every_month', '每月', '每个月'):
        return 'monthly', _month_day(days)
    return None, None


def _is_workday(d):
    """2026-11-24 Claude：「工作日」按国家放假安排（lunar_python 节假日表）：法定假日不算，调休上班的周末算；
    表里没有的日子按周一到周五。非中国大陆时区默认按周一到周五（仍尊重手动 holidays_extra.json）。"""
    extra = _holidays_extra() if '_holidays_extra' in globals() else {}
    if extra:
        day_d = d.date() if isinstance(d, dt.datetime) else d
        if day_d in extra:
            return bool(extra[day_d])
    china_tz = _is_china_tz() if '_is_china_tz' in globals() else True
    if HolidayUtil is not None and china_tz:
        try:
            h = HolidayUtil.getHoliday(d.year, d.month, d.day)
        except Exception:   # noqa: BLE001
            h = None
        if h is not None:
            return bool(h.isWork())
    return d.isoweekday() <= 5


def _repeat_hits(d, repeat, days):
    wd = d.isoweekday()
    if repeat == 'monthly':   # a month without that day (the 31st, 29 February): its last day
        return bool(days) and d.day == min(days[0], _pycal.monthrange(d.year, d.month)[1])
    return repeat == 'daily' or (repeat == 'workdays' and _is_workday(d)) or (repeat == 'weekly' and wd in (days or ()))


def remind_next(due, repeat, days=None):
    """The next time a repeating reminder comes up after `due`, at the same clock time (None if it never does).
    Looks 31 days ahead: a 工作日 reminder skips whole holidays (春节 9 days + a weekend)."""
    tz = _local_tz()
    d0 = dt.datetime.fromtimestamp(due, tz)
    base_date = d0.date()
    for i in range(1, 35):
        nd = base_date + dt.timedelta(days=i)
        n = _make_local_dt(nd, d0.hour, d0.minute, tz, d0.second, d0.microsecond)
        if _repeat_hits(n, repeat, days):
            return n.timestamp()
    return None


_ZONE_NAME_RE = re.compile(r'[A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+){0,2}')


def _zone_named(name):
    """The zone a reminder was set in ('tz' on it), or None."""
    if not isinstance(name, str) or len(name) > 64 or not _ZONE_NAME_RE.fullmatch(name):
        return None
    try:
        return ZoneInfo(name)
    except Exception:
        return None


def _same_clock(ts, from_name, to_tz):
    """`ts` read on the clock of the zone it was set in, put at the same date and clock time on `to_tz`'s."""
    src = _zone_named(from_name)
    if src is None:
        return ts
    w = dt.datetime.fromtimestamp(ts, src)
    return _make_local_dt(w.date(), w.hour, w.minute, to_tz, w.second, w.microsecond).timestamp()


def reminder_due_after_switch(m, now, tz):
    """2026-12-12 (the user's call: 「国内设置 7 点，换成多伦多就是多伦多 7 点响」): a reminder set by clock
    time keeps its clock time on the new clock after a time-zone switch. A repeating one comes up the
    next time its rule does at that clock time; a one-off keeps its date too, or, if the switch took the
    clock past it, comes up the next time the clock shows that time. None: leave it as it is."""
    t = _same_clock(m['due'], m.get('tz'), tz)
    w = dt.datetime.fromtimestamp(t, tz)
    rp = m.get('repeat')
    if not rp and t > now:
        return t
    start = dt.datetime.fromtimestamp(now, tz).date()
    for i in range(33):
        n = _make_local_dt(start + dt.timedelta(days=i), w.hour, w.minute, tz, w.second, w.microsecond)
        if n.timestamp() > now and (not rp or _repeat_hits(n, rp, m.get('days'))):
            return n.timestamp()
    return None


def due_from_clock(day, clock, repeating, now=None):
    """The phone's 「今天/明天/后天 + 几点」 on the device's clock (the phone may be in another time zone):
    epoch seconds, or None. A repeating one whose time has passed today starts tomorrow (as the page did);
    a monthly one starts on the picked date, or a month later if that has passed."""
    m = re.fullmatch(r'([01]?\d|2[0-3]):([0-5]\d)', clock) if isinstance(clock, str) else None
    if not m or type(day) is not int or not 0 <= day <= 366:
        return None
    now = time.time() if now is None else now
    tz = _local_tz()
    base = dt.datetime.fromtimestamp(now, tz).date() + dt.timedelta(days=0 if repeating and repeating != 'monthly' else day)
    t = _make_local_dt(base, int(m.group(1)), int(m.group(2)), tz).timestamp()
    if repeating and t < now + 60:
        if repeating == 'monthly':
            return remind_next(t, 'monthly', [base.day])
        t = _make_local_dt(base + dt.timedelta(days=1), int(m.group(1)), int(m.group(2)), tz).timestamp()
    return t


def repeat_label(m):
    r = m.get('repeat') if isinstance(m, dict) else None
    if r == 'daily':
        return '每天'
    if r == 'workdays':
        return '工作日'
    if r == 'weekly':
        return '每周' + ''.join(WEEKDAY_CN[d - 1] for d in (m.get('days') or []) if type(d) is int and 1 <= d <= 7)
    if r == 'monthly' and m.get('days'):
        return f"每月{m['days'][0]}号"
    return ''


def remind_due(at=None, day=None, time_s=None, in_minutes=None, now=None, repeat=False):
    """When a reminder is due (epoch seconds) from 'YYYY-MM-DD HH:MM' / day ('today'|'tomorrow'|'后天'|YYYY-MM-DD)
    + 'HH:MM' / minutes from now. A bare HH:MM that has passed today means tomorrow. None if invalid."""
    now = time.time() if now is None else now
    if in_minutes is not None and not isinstance(in_minutes, bool):
        try:
            mins = float(in_minutes)
        except (TypeError, ValueError, OverflowError):
            return None
        return now + mins * 60 if math.isfinite(mins) and 1 <= mins <= REMIND_AHEAD_MAX / 60 else None
    if isinstance(at, str) and at.strip():
        m = re.match(r'^\s*(\d{4}-\d{1,2}-\d{1,2})[ T](\d{1,2})[:：](\d{2})', at)
        if not m:
            m2 = re.match(r'^\s*(\d{1,2})[:：](\d{2})\s*$', at)
            if not m2:
                return None
            time_s, day = f'{m2.group(1)}:{m2.group(2)}', day
        else:
            day, time_s = m.group(1), f'{m.group(2)}:{m.group(3)}'
    m = re.match(r'^\s*(\d{1,2})[:：点](\d{1,2})?\s*$', str(time_s or ''))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if h > 23 or mi > 59:
        return None
    tz = _local_tz()
    base = dt.datetime.fromtimestamp(now, tz)
    d = str(day or '').strip().lower()
    if d in ('', 'today', '今天'):
        tdate = base.date()
        target = _make_local_dt(tdate, h, mi, tz)
        if (not d or repeat) and target.timestamp() <= now + 30:
            target = _make_local_dt(tdate + dt.timedelta(days=1), h, mi, tz)
    elif d in ('tomorrow', '明天', '明早', '明晚'):
        target = _make_local_dt(base.date() + dt.timedelta(days=1), h, mi, tz)
    elif d in ('后天', '大后天'):
        target = _make_local_dt(base.date() + dt.timedelta(days=2 if d == '后天' else 3), h, mi, tz)
    else:
        try:
            y, mo, dd = (int(x) for x in d.split('-'))
            target = _make_local_dt(dt.date(y, mo, dd), h, mi, tz)
        except (TypeError, ValueError):
            return None
    t = target.timestamp()
    return t if now + 30 <= t <= now + REMIND_AHEAD_MAX else None


# ---- 2026-11-30 Claude：和风天气 JWT（和风从 2027 年起限制 API KEY 方式的每日请求量，推荐 JWT）----
# 设备上的 Ed25519 私钥 + 和风控制台给的「凭据ID」(kid)、「项目ID」(sub) 和「开发者ID」(iss，控制台-设置里 Q 开头的
# 10 位；11-30 晚核对官方文档补上，没有它和风一律 401) 写在 jwt.json 里。配好就用 JWT；
# 没配、签名失败或者和风拒绝（401/403）时照旧用 API KEY。签名用系统 openssl（这个 venv 没有 cryptography）。
QW_JWT_DIR = Path(os.environ.get('HOME_QW_JWT_DIR', '/home/ubuntu/.config/thinksmart-qweather'))
_PROD_QW_JWT_DIR = Path('/home/ubuntu/.config/thinksmart-qweather')
QW_JWT_TTL = 900
_QW_ID_RE = re.compile(r'[A-Za-z0-9_-]{4,64}')
_QW_JWT = {'sig': None, 'cfg': None, 'token': None, 'exp_mono': 0.0, 'bad_until_mono': 0.0, 'wall_offset': None, 'checked_mono': 0.0}
_QW_JWT_LOCK = threading.Lock()


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _qw_key_sig():
    if QW_JWT_DIR.is_symlink():
        return None
    kp = QW_JWT_DIR / 'ed25519-private.pem'
    try:
        st = os.lstat(kp)
        if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= 4096:
            return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        pass
    return None


def _qw_jwt_cfg():
    if QW_JWT_DIR.is_symlink():
        _QW_JWT.update(sig='absent', cfg=None, token=None)
        return None
    p = QW_JWT_DIR / 'jwt.json'
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode):
            raise OSError('not regular')
    except OSError:
        _QW_JWT.update(sig='absent', cfg=None, token=None)
        return None
    ksig = _qw_key_sig()
    if ksig is None:
        _QW_JWT.update(sig='absent', cfg=None, token=None)
        return None
    sig = (st.st_ino, st.st_mtime_ns, st.st_size, ksig)
    if _QW_JWT['sig'] != sig:
        cfg = None
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError, UnicodeDecodeError):
            d = json.loads(_read_regular_bytes(p, 4096).decode('utf-8'))
            kid, sub = str(d.get('kid') or '').strip(), str(d.get('sub') or '').strip()
            iss = str(d.get('iss') or '').strip()
            if _QW_ID_RE.fullmatch(kid) and _QW_ID_RE.fullmatch(sub) and _QW_ID_RE.fullmatch(iss):
                cfg = {'kid': kid, 'sub': sub, 'iss': iss}
        _QW_JWT.update(sig=sig, cfg=cfg, token=None, exp_mono=0.0, bad_until_mono=0.0, wall_offset=None)
    return _QW_JWT['cfg']


def _qw_jwt_prod_fast():
    if 'HOME_QW_JWT_DIR' in os.environ or QW_JWT_DIR != _PROD_QW_JWT_DIR:
        return False, None
    mono = time.monotonic()
    with _QW_JWT_LOCK:
        if (mono - _QW_JWT.get('checked_mono', 0.0)) >= 5.0 or _QW_JWT.get('sig') is None:
            return False, None
        if _QW_JWT['sig'] == 'absent' or not _QW_JWT.get('cfg'):
            return True, None
        if mono < _QW_JWT.get('bad_until_mono', 0.0):
            return True, None
        tok = _QW_JWT.get('token')
        if tok and mono < _QW_JWT.get('exp_mono', 0.0) - 120:
            return True, tok
    return False, None


async def qweather_jwt_fast():
    hit, tok = _qw_jwt_prod_fast()
    if hit:
        return tok
    return await asyncio.get_running_loop().run_in_executor(_IO_POOL, qweather_jwt)


def qweather_jwt():
    """A cached JWT for QWeather, or None (not configured / pre-NTP / signing failed / rejected in the last 10 min)."""
    with _QW_JWT_LOCK:
        cfg = _qw_jwt_cfg()
        now = time.time()
        mono = time.monotonic()
        _QW_JWT['checked_mono'] = mono
        if not cfg:
            return None
        # Cold boot before NTP sync: avoid minting expired 1970 tokens that trigger 401 lockout
        if now < 1700000000:
            return None
        cur_offset = now - mono
        prev_offset = _QW_JWT.get('wall_offset')
        if prev_offset is not None and abs(cur_offset - prev_offset) > 60.0:
            # NTP stepped the wall clock significantly; invalidate cached token & stale lockout
            _QW_JWT.update(token=None, exp_mono=0.0, bad_until_mono=0.0, wall_offset=cur_offset)
        if mono < _QW_JWT['bad_until_mono']:
            return None
        if _QW_JWT['token'] and mono < _QW_JWT['exp_mono'] - 120:
            return _QW_JWT['token']
        head = _b64url(json.dumps({'alg': 'EdDSA', 'kid': cfg['kid']}, separators=(',', ':')).encode())
        body = _b64url(json.dumps({'iss': cfg['iss'], 'sub': cfg['sub'], 'iat': int(now) - 30, 'exp': int(now) + QW_JWT_TTL},
                                  separators=(',', ':')).encode())
        signing = f'{head}.{body}'
        sig = b''
        try:
            import tempfile
            shm_dir = '/dev/shm' if os.path.isdir('/dev/shm') and not os.path.islink('/dev/shm') else None
            with tempfile.NamedTemporaryFile(prefix='qwjwt-', dir=shm_dir) as tf:
                tf.write(signing.encode('ascii'))
                tf.flush()
                r = subprocess.run(['openssl', 'pkeyutl', '-sign', '-rawin', '-inkey',
                                    str(QW_JWT_DIR / 'ed25519-private.pem'), '-in', tf.name],
                                   capture_output=True, timeout=5, check=False)
                sig = r.stdout if r.returncode == 0 else b''
        except (OSError, subprocess.SubprocessError):
            sig = b''
        if len(sig) != 64:
            _QW_JWT.update(bad_until_mono=mono + 600.0, wall_offset=cur_offset)
            LOG.warning('和风天气 JWT 签名失败，10 分钟内先用 API KEY')
            return None
        _QW_JWT.update(token=f'{signing}.{_b64url(sig)}', exp_mono=mono + QW_JWT_TTL, wall_offset=cur_offset)
        return _QW_JWT['token']


def qweather_jwt_rejected():
    now = time.time()
    mono = time.monotonic()
    with _QW_JWT_LOCK:
        _QW_JWT.update(token=None, exp_mono=0.0, bad_until_mono=mono + 600.0, wall_offset=now - mono)
    LOG.warning('和风天气拒绝了 JWT（401/403），10 分钟内先用 API KEY')


def qweather_headers(key):
    """(headers, used_jwt): JWT when configured, otherwise the API KEY header."""
    hit, fast_tok = _qw_jwt_prod_fast()
    tok = fast_tok if hit else qweather_jwt()
    if tok:
        return {'Authorization': f'Bearer {tok}'}, True
    return ({'X-QW-Api-Key': key} if key else {}), False


_WEATHER_CREDS_CACHE = {}


def weather_credentials(path=HUB_CONFIG):
    """api_host / api_key of plugins.get_weather in the hub's private YAML (no YAML lib needed)."""
    p = Path(path)
    sig = None
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
            return None, None
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        hit = _WEATHER_CREDS_CACHE.get(str(p))
        if hit and hit[0] == sig:
            return hit[1]
    except OSError:
        return None, None
    try:
        text = _read_regular_bytes(p, 1024 * 1024).decode('utf-8')
    except (OSError, UnicodeDecodeError):
        return None, None
    host = key = None
    if text.lstrip().startswith('{'):
        with contextlib.suppress(ValueError, TypeError):
            d = json.loads(text)
            if isinstance(d, dict):
                gw = (d.get('plugins') if isinstance(d.get('plugins'), dict) else {}).get('get_weather') or d.get('get_weather')
                if isinstance(gw, dict):
                    if gw.get('api_host') is not None:
                        host = str(gw['api_host']).strip()
                    if gw.get('api_key') is not None:
                        key = str(gw['api_key']).strip()
    if host is None and key is None:
        base = None
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            indent = len(line) - len(line.lstrip(' '))
            if base is None:
                if re.match(r'^get_weather\s*:\s*(#.*)?$', stripped):
                    base = indent
                continue
            if indent <= base:
                break
            m = re.match(r'^(api_host|api_key)\s*:\s*["\']?([^"\'#\s]+)', stripped)
            if m:
                if m.group(1) == 'api_host':
                    host = m.group(2)
                else:
                    key = m.group(2)
    if host:
        host = host.lower().removeprefix('https://').removeprefix('http://').strip('/')
        if not QW_HOST_RE.fullmatch(host):
            host = None
    if key and not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', key):
        key = None
    res = (host, key)
    if sig is not None:
        if len(_WEATHER_CREDS_CACHE) > 8:
            _WEATHER_CREDS_CACHE.clear()
        _WEATHER_CREDS_CACHE[str(p)] = (sig, res)
    return res


_WEATHER_UNAVAILABLE = {'ok': False, 'error': '天气暂时不可用'}
_WEATHER_STARTING = {'ok': False, 'starting': True, 'error': '正在连接天气服务'}


def _weather_boot_delay():
    """Wait for a local route and, on timesyncd devices, the first clock correction."""
    uptime = time.monotonic()
    if (uptime < WEATHER_BOOT_CLOCK_LIMIT and _WEATHER_TIME_SYNCED.parent.is_dir()
            and not _WEATHER_TIME_SYNCED.exists()):
        return min(2.0, WEATHER_BOOT_CLOCK_LIMIT - uptime)
    # UDP connect only asks the kernel to select a route. No packets, DNS
    # queries or forecast requests while Wi-Fi is still coming up.
    for family, addr in ((socket.AF_INET, '192.0.2.1'), (socket.AF_INET6, '2001:db8::1')):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.connect((addr, 443))
                return 0
        except OSError:
            pass
    return 2.0 if uptime < WEATHER_BOOT_CLOCK_LIMIT else 10.0


def _carry_hourly(old, now_ts):
    """2026-12-03 Claude：这次没取到逐小时预报时，沿用同一城市上次取到的那份（原始数据不超过 3 小时），
    去掉已经过去的整点。返回 (列表, 那份数据最初取到的时间)；用不上时返回 ([], 0)。"""
    if not isinstance(old, dict) or not old.get('ok'):
        return [], 0
    hourly = old.get('hourly')
    try:
        old_ts = int(old.get('updated') or 0)
        src_ts = int(old.get('hourly_at') or old_ts)
        now_i = int(now_ts)
    except (TypeError, ValueError):
        return [], 0
    if not isinstance(hourly, list) or not hourly or not old_ts or not 0 <= now_i - src_ts <= 3 * 3600:
        return [], 0
    if now_i < old_ts:
        return [], 0
    has_ts = all(isinstance(h, dict) and isinstance(h.get('ts'), (int, float)) and not isinstance(h.get('ts'), bool) for h in hourly)
    if has_ts:
        rest = [h for h in hourly if h['ts'] > now_i - 3600]
        return (rest, src_ts) if len(rest) >= 12 else ([], 0)
    # Positional fallback is for legacy data with no timestamps only.
    if any(not isinstance(h, dict) or 'ts' in h for h in hourly):
        return [], 0
    drop = now_i // 3600 - old_ts // 3600   # 中国时区整点和 UTC 整点对齐
    if drop < 0:
        return [], 0
    rest = hourly[drop:]
    return (rest, src_ts) if len(rest) >= 12 else ([], 0)


# 2026-12-23 Claude r108：气象预警。原来预警接口只要有一次没通，屏幕上的预警就消失 15 分钟；走免 Key 兜底时一直没有。
_ALERT_RANK = {'red': 4, 'orange': 3, 'yellow': 2, 'blue': 1, 'extreme': 4, 'severe': 3, 'moderate': 2, 'minor': 1}
_ALERT_CN = {'red': '红色', 'orange': '橙色', 'yellow': '黄色', 'blue': '蓝色'}
ALERT_KEEP = 6 * 3600          # 预警接口连不上时，上次取到的最多沿用这么久（到期的马上去掉）
ALERT_MAX = 6


def _clean_alerts(raw, *, as_of=None) -> list[dict]:
    """和风的预警列表 → 页面、语音、Muse 都用的这一份：解除的标出来放最后，最严重的排前面，再截断
    （原来先截前 4 条再排，预警多的时候红色的可能正好被截掉）。short 是「暴雪红色预警」这种短写法。"""
    s = lambda v, lim: str(v).strip()[:lim] if v is not None else ''
    # An update or cancellation can precede the original record in the
    # same response. Resolve the references before ranking or limiting.
    replaced, seen = set(), set()
    rows = [a for a in raw if isinstance(a, dict)] if isinstance(raw, list) else []
    for al in rows:
        mt = al.get('messageType')
        if isinstance(mt, dict) and s(mt.get('code'), 12).lower() in ('update', 'cancel'):
            refs = mt.get('supersedes')
            if isinstance(refs, list) and (al.get('headline') or al.get('title') or al.get('eventType')):
                replaced.update(str(r) for r in refs if isinstance(r, (str, int)) and r)
    out = []
    for al in rows:
        uid = str(al.get('id') or '')
        if uid and (uid in replaced or uid in seen):
            continue
        ev, col, mt = al.get('eventType'), al.get('color'), al.get('messageType')
        name = s(ev.get('name') if isinstance(ev, dict) else ev, 20)
        code = s(col.get('code') if isinstance(col, dict) else col, 12).lower()
        if code not in _ALERT_RANK:
            code = s(al.get('severity'), 12).lower()
        title = s(al.get('headline') or al.get('title') or name, 60)
        if not title:
            continue
        lifted = s(mt.get('code') if isinstance(mt, dict) else mt, 12).lower() == 'cancel' or '解除' in title
        ends = 0
        with contextlib.suppress(ValueError, TypeError, OverflowError, OSError):
            exp_raw = s(al.get('expireTime'), 40)
            if exp_raw:
                ends = int(dt.datetime.fromisoformat(exp_raw.replace('Z', '+00:00')).timestamp())
        if ends and as_of is not None and ends <= as_of:
            continue
        seen.add(uid)
        out.append({
            'title': title, 'type': name, 'color': code, 'text': s(al.get('description') or al.get('text'), 500),
            'short': f'{name}{_ALERT_CN[code]}预警' if name and code in _ALERT_CN else (f'{name}预警' if name else title[:16]),
            'lifted': lifted, 'ends': ends,
        })
    out.sort(key=lambda a: (a['lifted'], -_ALERT_RANK.get(a['color'], 0)))
    return out[:ALERT_MAX]


def _live_alerts(det, now_ts) -> list[dict]:
    """这份详情里现在还算数的预警：没解除、没过期、取到不超过 6 小时。"""
    if not isinstance(det, dict) or not det.get('ok'):
        return []
    try:
        age = int(now_ts) - int(det.get('alerts_at') or 0)
    except (TypeError, ValueError):
        return []
    if not -300 <= age <= ALERT_KEEP:
        return []
    return [a for a in det.get('alerts') or [] if isinstance(a, dict) and not a.get('lifted') and not (a.get('ends') and a['ends'] <= now_ts)]


def _weather_zone(loc):
    if loc.get('tz'):
        with contextlib.suppress(ValueError, ZoneInfoNotFoundError):
            return ZoneInfo(str(loc['tz']))
    return _local_tz()


def _weather_now_view(w, now_ts) -> tuple[tuple, dict]:
    """发出去的那一份：昨天的那一格去掉（按城市自己的时区认今天），过期的预警去掉。页面、语音、小智卡片、Muse 都从这里拿。
    预报全部过期时保留上次实况和时间，清空已过期的时段，不改动原始缓存。"""
    try:
        today = dt.datetime.fromtimestamp(now_ts, _weather_zone(w)).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return ('',), {}
    daily = w.get('daily') if isinstance(w.get('daily'), list) else []
    rest = [d for d in daily if not isinstance(d, dict) or not d.get('date') or str(d['date']) >= today]
    out = {'daily': rest} if len(rest) != len(daily) else {}
    hourly = w.get('hourly')
    if isinstance(hourly, list) and hourly and isinstance(hourly[-1], dict):
        last = hourly[-1]
        ts = _finite_float(last.get('ts'))
        if ts is not None and ts + (10800 if last.get('interval') == 10800 else 3600) <= now_ts:
            out.update(hourly=[], hourly_at=0)
    # An offline snapshot can still cover tomorrow, but the indices apply to one date only.
    if w.get('indices') and daily and isinstance(daily[0], dict) and daily[0].get('date') != today:
        out['indices'] = []
    al = w.get('alerts') if isinstance(w.get('alerts'), list) else []
    good = [a for a in al if not (isinstance(a, dict) and a.get('ends') and a['ends'] <= now_ts)]
    if good and 'alerts_at' in w:
        stamp = _finite_float(w.get('alerts_at'))
        if stamp is None or not -300 <= now_ts - stamp <= ALERT_KEEP:
            good = []
    if len(good) != len(al):
        out['alerts'] = good
    return (len(out.get('daily', daily)), len(good), 'indices' in out, 'hourly' in out), out


def _alert_brief(det, now_ts):
    """主页卡片和「接下来」用的一条：最严重的那个，和一共几条。"""
    live = _live_alerts(det, now_ts)
    if not live:
        return None
    a = live[0]
    until = int(det['alerts_at']) + ALERT_KEEP
    return {'type': a.get('type') or '', 'color': a.get('color') or '', 'short': a.get('short') or a.get('title') or '气象预警',
            'n': len(live), 'ends': min(until, a.get('ends') or until)}


_POLLUTANT_LABELS = {
    'pm2p5': 'PM2.5', 'pm25': 'PM2.5', 'pm10': 'PM10',
    'no2': 'NO₂', 'o3': 'O₃', 'so2': 'SO₂', 'co': 'CO',
}


def weather_cities():
    cfg = load_config()
    home = cfg['city']
    out = [home]
    for c in cfg.get('extra_cities', EXTRA_WEATHER_CITIES):
        if c and c not in out:
            out.append(c)
    return out


_BUILTIN_CITY_CATALOG = (
    ('呼和浩特', '呼和浩特', '内蒙古自治区', 'huhehaote hhht neimenggu'),
    ('包头', '包头', '内蒙古自治区', 'baotou bt'),
    ('鄂尔多斯', '鄂尔多斯', '内蒙古自治区', 'eerduosi eeds ordos'),
    ('临河', '巴彦淖尔', '内蒙古自治区', 'linhe lh bayannaoer byne'),
    ('巴彦淖尔', '巴彦淖尔', '内蒙古自治区', 'bayannaoer byne'),
    ('乌兰察布', '乌兰察布', '内蒙古自治区', 'wulanchabu wlcb jining'),
    ('赤峰', '赤峰', '内蒙古自治区', 'chifeng cf'),
    ('通辽', '通辽', '内蒙古自治区', 'tongliao tl'),
    ('呼伦贝尔', '呼伦贝尔', '内蒙古自治区', 'hulunbeier hlbe hailaer'),
    ('乌海', '乌海', '内蒙古自治区', 'wuhai wh'),
    ('北京', '北京', '北京市', 'beijing bj'),
    ('上海', '上海', '上海市', 'shanghai sh'),
    ('广州', '广州', '广东省', 'guangzhou gz'),
    ('深圳', '深圳', '广东省', 'shenzhen sz'),
    ('天津', '天津', '天津市', 'tianjin tj'),
    ('重庆', '重庆', '重庆市', 'chongqing cq'),
    ('杭州', '杭州', '浙江省', 'hangzhou hz'),
    ('南京', '南京', '江苏省', 'nanjing nj'),
    ('苏州', '苏州', '江苏省', 'suzhou sz'),
    ('成都', '成都', '四川省', 'chengdu cd'),
    ('武汉', '武汉', '湖北省', 'wuhan wh'),
    ('西安', '西安', '陕西省', 'xian xa'),
    ('郑州', '郑州', '河南省', 'zhengzhou zz'),
    ('长沙', '长沙', '湖南省', 'changsha cs'),
    ('青岛', '青岛', '山东省', 'qingdao qd'),
    ('济南', '济南', '山东省', 'jinan jn'),
    ('沈阳', '沈阳', '辽宁省', 'shenyang sy'),
    ('大连', '大连', '辽宁省', 'dalian dl'),
    ('长春', '长春', '吉林省', 'changchun cc'),
    ('哈尔滨', '哈尔滨', '黑龙江省', 'haerbin heb harbin'),
    ('石家庄', '石家庄', '河北省', 'shijiazhuang sjz'),
    ('太原', '太原', '山西省', 'taiyuan ty'),
    ('兰州', '兰州', '甘肃省', 'lanzhou lz'),
    ('银川', '银川', '宁夏回族自治区', 'yinchuan yc'),
    ('西宁', '西宁', '青海省', 'xining xn'),
    ('乌鲁木齐', '乌鲁木齐', '新疆维吾尔自治区', 'wulumuqi wlmq urumqi'),
    ('厦门', '厦门', '福建省', 'xiamen xm'),
    ('福州', '福州', '福建省', 'fuzhou fz'),
    ('合肥', '合肥', '安徽省', 'hefei hf'),
    ('南昌', '南昌', '江西省', 'nanchang nc'),
    ('昆明', '昆明', '云南省', 'kunming km'),
    ('贵阳', '贵阳', '贵州省', 'guiyang gy'),
    ('南宁', '南宁', '广西壮族自治区', 'nanning nn'),
    ('海口', '海口', '海南省', 'haikou hk'),
    ('三亚', '三亚', '海南省', 'sanya sy'),
    ('拉萨', '拉萨', '西藏自治区', 'lasa ls lhasa'),
    ('香港', '香港', '香港特别行政区', 'xianggang xg hongkong hk'),
    ('澳门', '澳门', '澳门特别行政区', 'aomen am macau'),
    ('台北', '台北', '台湾省', 'taibei tb taipei'),
)


def _clean_geo_tz(raw) -> str:
    """和风城市查询带回的时区（如 America/Toronto），不认识的不要。"""
    s = str(raw or '').strip()[:64]
    if not s:
        return ''
    if _tz_mod is not None:
        return s if _tz_mod.is_valid_timezone(s) else ''
    return s if re.fullmatch(r'[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+){0,2}', s) else ''


def city_tz_hint(cfg, w) -> dict | None:
    """2026-12-12 Claude：主页城市在别的时区（比如设备在国内、城市选了多伦多）时告诉设置页，
    让它提一句「要不要把系统时区也换过去」。只提示，不自动换：看别处的天气很正常。"""
    if _tz_mod is None or w is None:
        return None
    city = cfg['city']
    want_id = str((cfg.get('city_ids') or {}).get(city) or '')

    def _id_compatible(loc_obj) -> bool:
        if not loc_obj:
            return False
        if not want_id:
            return True
        lid = str(loc_obj.get('id') or '')
        if lid == want_id:
            return True
        # Cross-provider IDs (QWeather vs OM*) or built-in synthetic OMCN* IDs still describe the same city
        if want_id.startswith('OMCN') or lid.startswith('OMCN'):
            return True
        return want_id.startswith('OM') != lid.startswith('OM')

    loc = w.locs_by_id.get(want_id) if want_id else None
    if not loc and w.loc and w.loc.get('query') == city and _id_compatible(w.loc):
        loc = w.loc
    if not loc:
        cand = w.locs.get(city)
        loc = cand if cand and _id_compatible(cand) else None
    city_tz = str((loc or {}).get('tz') or '')
    if not city_tz:
        wd = getattr(w, 'data', None)
        if isinstance(wd, dict) and wd.get('ok') and (wd.get('city') == city or (w.loc and w.loc.get('query') == city)):
            city_tz = str(wd.get('tz') or '')
    if not city_tz or not _tz_mod.is_valid_timezone(city_tz):
        return None
    sys_tz = _tz_key(_local_tz())
    if city_tz == sys_tz or (_tz_mod.is_china_timezone(city_tz) and _tz_mod.is_china_timezone(sys_tz)):
        return None
    ci, si = _tz_mod.format_tz_info(city_tz), _tz_mod.format_tz_info(sys_tz)
    if ci['offset_minutes'] == si['offset_minutes']:
        return None
    return {'timezone': city_tz, 'label': ci['label'], 'offset': ci['offset'],
            'device': si['label'], 'device_offset': si['offset']}


def _format_city_sub(name: str, adm2: str, adm1: str, country: str = '') -> str:
    parts = []
    for p in (adm2, adm1):
        if p and p != name and p not in parts:
            parts.append(p)
    if not parts and adm1:
        parts.append(adm1)
    if country and country not in ('中国', '') and country not in parts:
        parts.append(country)
    return ' · '.join(parts)


_BUILTIN_CITY_COORDS = {
    '呼和浩特': (40.8426, 111.7492, 'Asia/Shanghai'),
    '包头': (40.6574, 109.8404, 'Asia/Shanghai'),
    '鄂尔多斯': (39.6083, 109.7813, 'Asia/Shanghai'),
    '临河': (40.7432, 107.3877, 'Asia/Shanghai'),
    '巴彦淖尔': (40.7432, 107.3877, 'Asia/Shanghai'),
    '乌兰察布': (40.9948, 113.1326, 'Asia/Shanghai'),
    '赤峰': (42.2578, 118.8869, 'Asia/Shanghai'),
    '通辽': (43.6525, 122.2435, 'Asia/Shanghai'),
    '呼伦贝尔': (49.2116, 119.7657, 'Asia/Shanghai'),
    '乌海': (39.6550, 106.7942, 'Asia/Shanghai'),
    '北京': (39.9042, 116.4074, 'Asia/Shanghai'),
    '上海': (31.2304, 121.4737, 'Asia/Shanghai'),
    '广州': (23.1291, 113.2644, 'Asia/Shanghai'),
    '深圳': (22.5431, 114.0579, 'Asia/Shanghai'),
    '天津': (39.0842, 117.2010, 'Asia/Shanghai'),
    '重庆': (29.5630, 106.5516, 'Asia/Shanghai'),
    '杭州': (30.2741, 120.1551, 'Asia/Shanghai'),
    '南京': (32.0603, 118.7969, 'Asia/Shanghai'),
    '苏州': (31.2990, 120.5853, 'Asia/Shanghai'),
    '成都': (30.5728, 104.0668, 'Asia/Shanghai'),
    '武汉': (30.5928, 114.3055, 'Asia/Shanghai'),
    '西安': (34.3416, 108.9398, 'Asia/Shanghai'),
    '郑州': (34.7466, 113.6253, 'Asia/Shanghai'),
    '长沙': (28.2282, 112.9388, 'Asia/Shanghai'),
    '青岛': (36.0671, 120.3826, 'Asia/Shanghai'),
    '济南': (36.6512, 117.1201, 'Asia/Shanghai'),
    '沈阳': (41.8057, 123.4315, 'Asia/Shanghai'),
    '大连': (38.9140, 121.6147, 'Asia/Shanghai'),
    '长春': (43.8171, 125.3235, 'Asia/Shanghai'),
    '哈尔滨': (45.8038, 126.5349, 'Asia/Shanghai'),
    '石家庄': (38.0428, 114.5149, 'Asia/Shanghai'),
    '太原': (37.8706, 112.5489, 'Asia/Shanghai'),
    '兰州': (36.0611, 103.8343, 'Asia/Shanghai'),
    '银川': (38.4872, 106.2309, 'Asia/Shanghai'),
    '西宁': (36.6171, 101.7782, 'Asia/Shanghai'),
    '乌鲁木齐': (43.8256, 87.6168, 'Asia/Shanghai'),
    '厦门': (24.4798, 118.0894, 'Asia/Shanghai'),
    '福州': (26.0745, 119.2965, 'Asia/Shanghai'),
    '合肥': (31.8206, 117.2272, 'Asia/Shanghai'),
    '南昌': (28.6820, 115.8579, 'Asia/Shanghai'),
    '昆明': (24.8801, 102.8329, 'Asia/Shanghai'),
    '贵阳': (26.6470, 106.6302, 'Asia/Shanghai'),
    '南宁': (22.8170, 108.3665, 'Asia/Shanghai'),
    '海口': (20.0440, 110.1999, 'Asia/Shanghai'),
    '三亚': (18.2528, 109.5119, 'Asia/Shanghai'),
    '拉萨': (29.6500, 91.1000, 'Asia/Shanghai'),
    '香港': (22.3193, 114.1694, 'Asia/Hong_Kong'),
    '澳门': (22.1987, 113.5439, 'Asia/Macau'),
    '台北': (25.0330, 121.5654, 'Asia/Taipei'),
    # Additional 45 popular Chinese cities from _CN_VOICE_CITIES (eliminates cold Open-Meteo geo roundtrips)
    '阿拉善': (38.8519, 105.7289, 'Asia/Shanghai'),
    '锡林浩特': (43.9334, 116.0482, 'Asia/Shanghai'),
    '唐山': (39.6305, 118.1802, 'Asia/Shanghai'),
    '秦皇岛': (39.9354, 119.6005, 'Asia/Shanghai'),
    '保定': (38.8740, 115.4646, 'Asia/Shanghai'),
    '张家口': (40.7676, 114.8875, 'Asia/Shanghai'),
    '承德': (40.9515, 117.9634, 'Asia/Shanghai'),
    '大同': (40.0768, 113.3001, 'Asia/Shanghai'),
    '吉林': (43.8379, 126.5496, 'Asia/Shanghai'),
    '齐齐哈尔': (47.3543, 123.9182, 'Asia/Shanghai'),
    '无锡': (31.4912, 120.3119, 'Asia/Shanghai'),
    '常州': (31.8112, 119.9741, 'Asia/Shanghai'),
    '扬州': (32.3942, 119.4129, 'Asia/Shanghai'),
    '徐州': (34.2044, 117.2859, 'Asia/Shanghai'),
    '宁波': (29.8683, 121.5440, 'Asia/Shanghai'),
    '温州': (27.9943, 120.6994, 'Asia/Shanghai'),
    '绍兴': (30.0298, 120.5802, 'Asia/Shanghai'),
    '黄山': (29.7147, 118.3375, 'Asia/Shanghai'),
    '泉州': (24.8741, 118.6757, 'Asia/Shanghai'),
    '景德镇': (29.2688, 117.1784, 'Asia/Shanghai'),
    '烟台': (37.4638, 121.4479, 'Asia/Shanghai'),
    '威海': (37.5131, 122.1204, 'Asia/Shanghai'),
    '洛阳': (34.6197, 112.4540, 'Asia/Shanghai'),
    '开封': (34.7971, 114.3076, 'Asia/Shanghai'),
    '宜昌': (30.6920, 111.2865, 'Asia/Shanghai'),
    '张家界': (29.1171, 110.4792, 'Asia/Shanghai'),
    '珠海': (22.2707, 113.5767, 'Asia/Shanghai'),
    '佛山': (23.0215, 113.1214, 'Asia/Shanghai'),
    '东莞': (23.0207, 113.7518, 'Asia/Shanghai'),
    '中山': (22.5176, 113.3928, 'Asia/Shanghai'),
    '惠州': (23.1118, 114.4162, 'Asia/Shanghai'),
    '桂林': (25.2740, 110.2993, 'Asia/Shanghai'),
    '北海': (21.4813, 109.1199, 'Asia/Shanghai'),
    '绵阳': (31.4675, 104.6791, 'Asia/Shanghai'),
    '九寨沟': (33.2600, 103.9186, 'Asia/Shanghai'),
    '遵义': (27.7257, 106.9273, 'Asia/Shanghai'),
    '大理': (25.6065, 100.2676, 'Asia/Shanghai'),
    '丽江': (26.8550, 100.2278, 'Asia/Shanghai'),
    '西双版纳': (22.0082, 100.7979, 'Asia/Shanghai'),
    '林芝': (29.6491, 94.3615, 'Asia/Shanghai'),
    '延安': (36.5853, 109.4898, 'Asia/Shanghai'),
    '咸阳': (34.3296, 108.7090, 'Asia/Shanghai'),
    '敦煌': (40.1421, 94.6620, 'Asia/Shanghai'),
    '喀什': (39.4677, 75.9897, 'Asia/Shanghai'),
    '伊犁': (43.9169, 81.3241, 'Asia/Shanghai'),
}
_BUILTIN_CITY_META = {
    name: (f'OMCN{idx + 1:02d}', adm2, adm1)
    for idx, (name, adm2, adm1, _py) in enumerate(_BUILTIN_CITY_CATALOG)
}
_OM_CITY_SUFFIXES = ('特别行政区', '自治州', '自治县', '新区', '市', '区', '县', '盟', '旗')
_OM_SKIP_FEATURE_CODES = frozenset({'AIRP', 'AIRF', 'AIRH', 'RSTN', 'HTL', 'MALL', 'PK'})
_OM_SETTLEMENT_RANK = {'PPLC': 4, 'PPLA': 3, 'PPLA2': 2, 'PPLA3': 1, 'PPL': 1, 'PPLG': 3}


def _sun_hm(lat: float, lon: float, day: dt.date, off_min: int) -> tuple[str, str]:
    """日出、日落的当地时刻（NOAA 近似公式，误差一两分钟）；极昼极夜返回空字符串。"""
    g = 2.0 * math.pi / 365.0 * (day.timetuple().tm_yday - 1)
    eq = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    dec = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
           - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    la = math.radians(lat)
    c = math.cos(math.radians(90.833)) / (math.cos(la) * math.cos(dec)) - math.tan(la) * math.tan(dec)
    if not -1.0 < c < 1.0:
        return '', ''
    half, noon = 4.0 * math.degrees(math.acos(c)), 720.0 - 4.0 * lon - eq + off_min
    hm = lambda v: '%02d:%02d' % divmod(int(round(v)) % 1440, 60)
    return hm(noon - half), hm(noon + half)


def _finite_float(val) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _om_strip_city_suffix(name: str) -> str:
    """Strip at most ONE Chinese administrative suffix when stem >= 2 chars (keeps 沙市区->沙市, 浦东新区->浦东)."""
    s = (name or '').strip()
    for suf in _OM_CITY_SUFFIXES:
        if s.endswith(suf) and len(s) - len(suf) >= 2:
            return s[:-len(suf)]
    return s


def _om_query_candidates(q: str) -> list[str]:
    """Generate clean geocoding fallback queries (exact, single-suffix stripped, trailing district stem)."""
    s = (q or '').strip()
    if not s:
        return []
    cands = [s]
    st = _om_strip_city_suffix(s)
    if st and st != s:
        cands.append(st)
    # Composite e.g. '北京海淀区' / '深圳南山区' / '杭州西湖区' -> also try trailing district stem ('海淀' / '南山' / '西湖')
    if len(s) >= 4 and s[-1] in ('区', '县') and st:
        for pref in _BUILTIN_CITY_COORDS:
            if len(pref) >= 2 and s.startswith(pref):
                rest = s[len(pref):]
                if rest.startswith('市'):
                    rest = rest[1:]
                rest_stem = _om_strip_city_suffix(rest)
                if len(rest_stem) >= 2 and rest_stem not in cands:
                    cands.append(rest_stem)
                break
    return cands

_OM_WMO_MAP = {
    0: ('晴', '100', '150'),
    1: ('晴间多云', '101', '151'),
    2: ('多云', '101', '151'),
    3: ('阴', '104', '104'),
    45: ('雾', '501', '501'),
    48: ('雾凇', '501', '501'),
    51: ('毛毛雨', '309', '309'),
    53: ('毛毛雨', '309', '309'),
    55: ('小雨', '305', '305'),
    56: ('冻雨', '313', '313'),
    57: ('冻雨', '313', '313'),
    61: ('小雨', '305', '305'),
    63: ('中雨', '306', '306'),
    65: ('大雨', '307', '307'),
    66: ('冻雨', '313', '313'),
    67: ('冻雨', '313', '313'),
    68: ('雨夹雪', '404', '404'),
    71: ('小雪', '400', '400'),
    73: ('中雪', '401', '401'),
    75: ('大雪', '402', '402'),
    77: ('米雪', '400', '400'),
    80: ('阵雨', '300', '350'),
    81: ('阵雨', '300', '350'),
    82: ('强阵雨', '301', '351'),
    85: ('阵雪', '407', '457'),
    86: ('大阵雪', '407', '457'),
    95: ('雷阵雨', '302', '302'),
    96: ('雷阵雨冰雹', '304', '304'),
    99: ('雷阵雨冰雹', '304', '304'),
}
_OM_WIND_DIRS = ('北风', '东北风', '东风', '东南风', '南风', '西南风', '西风', '西北风')
_OM_BEAUFORT = (1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118)
# China HJ 633-2012 IAQI breakpoints: (conc_low, conc_high, iaqi_low, iaqi_high)
_HJ633_BP = {
    'pm2p5': ((0, 35, 0, 50), (35, 75, 50, 100), (75, 115, 100, 150), (115, 150, 150, 200), (150, 250, 200, 300), (250, 350, 300, 400), (350, 500, 400, 500)),
    'pm10': ((0, 50, 0, 50), (50, 150, 50, 100), (150, 250, 100, 150), (250, 350, 150, 200), (350, 420, 200, 300), (420, 500, 300, 400), (500, 600, 400, 500)),
    'no2': ((0, 100, 0, 50), (100, 200, 50, 100), (200, 700, 100, 150), (700, 1200, 150, 200), (1200, 2340, 200, 300), (2340, 3090, 300, 400), (3090, 3840, 400, 500)),
    'o3': ((0, 160, 0, 50), (160, 200, 50, 100), (200, 300, 100, 150), (300, 400, 150, 200), (400, 800, 200, 300), (800, 1000, 300, 400), (1000, 1200, 400, 500)),
    'so2': ((0, 150, 0, 50), (150, 500, 50, 100), (500, 650, 100, 150), (650, 800, 150, 200), (800, 1600, 200, 300), (1600, 2100, 300, 400), (2100, 2620, 400, 500)),
    'co': ((0.0, 5.0, 0, 50), (5.0, 10.0, 50, 100), (10.0, 35.0, 100, 150), (35.0, 60.0, 150, 200), (60.0, 90.0, 200, 300), (90.0, 120.0, 300, 400), (120.0, 150.0, 400, 500)),
}


def _om_wmo_info(code, *, is_day: bool = True, precip_mm=None, is_daily: bool = False) -> tuple[str, str]:
    cf = _finite_float(code)
    if cf is None:
        return '多云', ('101' if is_day else '151')
    ci = int(cf)
    # Open-Meteo daily code reflects the most severe hour; avoid labeling 0.1 mm trace drizzle as rain.
    if is_daily and ci in (51, 53, 55, 61, 80) and precip_mm is not None:
        pm = _finite_float(precip_mm)
        if pm is not None:
            if pm < 0.3:
                return '多云', ('101' if is_day else '151')
            if pm < 1.0:
                return '零星小雨', '309'
    txt, d_ic, n_ic = _OM_WMO_MAP.get(ci, ('多云', '101', '151'))
    return txt, (d_ic if is_day else n_ic)


def _wx_metric(value, maximum=math.inf):
    # A missing or out-of-range measurement is distinct from an observed zero.
    v = _finite_float(value)
    return v if v is not None and 0 <= v <= maximum else None


def _om_wind_dir(deg) -> str:
    d = _wx_metric(deg, 360)
    if d is None:
        return ''
    return _OM_WIND_DIRS[round(d / 45.0) % 8]


def _om_wind_scale(kmh) -> str:
    v = _wx_metric(kmh)
    if v is None:
        return ''
    lvl = next((i for i, top in enumerate(_OM_BEAUFORT) if v < top), 12)
    return str(lvl)


def _om_wind_pair(deg, kmh, wind_class=0) -> tuple[str, str]:
    sc = _CIVIL_BEAUFORT[_civil_category(wind_class, _CIVIL_BEAUFORT)] if wind_class else _om_wind_scale(kmh)
    if sc == '0':
        return '无风', '0'
    return _om_wind_dir(deg), sc


def _om_num_str(val, digits: int = 0, lim: int = 6) -> str:
    if val is None or isinstance(val, bool):
        return ''
    f = _finite_float(val)
    if f is None:
        return ''
    if digits <= 0:
        iv = int(round(f))
        return str(0 if iv == 0 else iv)[:lim]
    rv = round(f, digits)
    if rv == 0:
        rv = 0.0
    return f'{rv:.{digits}f}'[:lim]


def _om_hhmm(iso_s) -> str:
    m = re.search(r'T(\d{2}:\d{2})', str(iso_s or ''))
    return m.group(1) if m else ''


def _om_iaqi(val: float, bps) -> int:
    if val <= 0:
        return 0
    for c_lo, c_hi, i_lo, i_hi in bps:
        if val <= c_hi:
            return math.ceil(((i_hi - i_lo) / (c_hi - c_lo)) * (val - c_lo) + i_lo - 1e-9)   # HJ 633：分指数一律进位取整
    return 500


def _om_air_from_current(cur: dict | None) -> tuple[dict | None, dict | None]:
    if not isinstance(cur, dict):
        return None, None
    specs = (
        ('pm2_5', 'pm2p5', 'PM2.5', 'μg/m³', 1.0, False),
        ('pm10', 'pm10', 'PM10', 'μg/m³', 1.0, False),
        ('nitrogen_dioxide', 'no2', 'NO₂', 'μg/m³', 1.0, False),
        ('ozone', 'o3', 'O₃', 'μg/m³', 1.0, False),
        ('sulphur_dioxide', 'so2', 'SO₂', 'μg/m³', 1.0, False),
        ('carbon_monoxide', 'co', 'CO', 'mg/m³', 0.001, True),
    )
    pols = []
    iaqis = []
    for om_k, code, lbl, unit, scale, is_co in specs:
        raw_v = _finite_float(cur.get(om_k))
        if raw_v is None or raw_v < 0:
            continue
        v = raw_v * scale
        v_str = f'{v:.1f}' if is_co else (str(int(round(v))) if abs(v - round(v)) < 0.05 else f'{v:.1f}')
        pols.append({'code': code, 'name': lbl, 'value': v_str[:8], 'unit': unit})
        bps = _HJ633_BP.get(code)
        if bps:
            iaqis.append((_om_iaqi(v, bps), lbl))
    if not iaqis:
        return None, None
    max_aqi, pri_lbl = max(iaqis, key=lambda x: x[0])
    if max_aqi <= 50:
        cat, adv = '优', '空气质量令人满意，基本无空气污染，各类人群可正常活动。'
    elif max_aqi <= 100:
        cat, adv = '良', '空气质量可接受，极少数异常敏感人群应减少户外活动。'
    elif max_aqi <= 150:
        cat, adv = '轻度污染', '儿童、老年人及呼吸系统敏感人群应减少长时间高强度户外锻炼。'
    elif max_aqi <= 200:
        cat, adv = '中度污染', '敏感人群避免长时间户外运动，一般人群适量减少户外活动。'
    elif max_aqi <= 300:
        cat, adv = '重度污染', '儿童、老年人和病人应停留在室内，一般人群减少户外活动。'
    else:
        cat, adv = '严重污染', '空气污染严重，建议尽量留在室内并关闭门窗。'
    aqi_s = str(max_aqi)
    air_short = {'aqi': aqi_s, 'category': cat}
    air_detail = {
        'aqi': aqi_s,
        'category': cat,
        'primary': pri_lbl if max_aqi > 50 else '',
        'effect': '',
        'advice': adv,
        'pollutants': pols,
    }
    return air_short, air_detail


def _om_build_indices(temp_c, tmax_c, tmin_c, hum, wind_sc, uv_v, precip_mm, aqi_v) -> list[dict]:
    """Derive concise daily life indices from Open-Meteo metrics so the detail page stays complete."""
    t, hi, lo = map(_finite_float, (temp_c, tmax_c, tmin_c))
    h, ws = _wx_metric(hum, 100), _wx_metric(wind_sc)
    uv, pr, aq = map(_wx_metric, (uv_v, precip_mm, aqi_v))
    if t is None:
        return []

    if t <= 0:
        dress = ('寒冷', '气温低于冰点，建议穿羽绒服、厚棉衣等防寒冬装并注意保暖。')
    elif t <= 10:
        dress = ('较冷', '天气偏凉，建议穿大衣、毛衣、防风外套等保暖衣物。')
    elif t <= 18:
        dress = ('较舒适', '早晚温差明显，建议穿长袖衬衫配薄外套或针织衫。')
    elif t <= 26:
        dress = ('舒适', '温度宜人，建议穿长袖 T 恤、薄款休闲装即可。')
    else:
        dress = ('炎热', '天气较热，建议穿短袖、短裙等轻薄透气衣物并注意防暑。')

    if None in (hi, lo, pr):
        cold = None
    elif hi - lo >= 12 or t <= 5 or (pr >= 2.0 and t <= 15):
        cold = ('较易发', '昼夜温差较大或气温偏低，请注意及时添衣防止着凉感冒。')
    elif hi - lo >= 8:
        cold = ('少发', '有一定温差，早晚外出可备一件薄外套。')
    else:
        cold = ('少发', '气温较平稳，各项气象条件不易诱发感冒。')

    if None in (pr, ws, aq):
        sport = None
    elif pr >= 3.0 or aq > 150 or ws >= 6 or t <= -5 or t >= 35:
        sport = ('较不宜', '受降水、风力、极端气温或空气质量影响，建议改在室内锻炼。')
    elif pr >= 0.5 or aq > 100 or ws >= 4 or t <= 5 or t >= 30:
        sport = ('较适宜', '可以适度进行户外锻炼，注意补充水分与防护。')
    else:
        sport = ('适宜', '天气和风力条件良好，非常适合户外散步、慢跑等运动。')

    if uv is None:
        uv_i = None
    elif uv < 3:
        uv_i = ('最弱', '紫外线辐射很弱，无需特别防晒措施。')
    elif uv < 5:
        uv_i = ('弱', '紫外线较弱，长时间在户外可涂抹基础防晒霜。')
    elif uv < 7:
        uv_i = ('中等', '紫外线中等，外出建议戴遮阳帽或涂抹 SPF15+ 防晒霜。')
    elif uv < 10:
        uv_i = ('强', '紫外线较强，正午前后尽量减少直晒并做好防晒。')
    else:
        uv_i = ('很强', '紫外线极强，请避免烈日曝晒并做好全方位防晒防护。')

    if h is None or pr is None:
        comf = None
    elif 16 <= t <= 26 and 30 <= h <= 70 and pr < 1.0:
        comf = ('舒适', '温度与湿度搭配宜人，体感清爽舒适。')
    elif 10 <= t <= 30 and pr < 3.0:
        comf = ('较舒适', '整体体感较为温和，适合日常起居出行。')
    else:
        comf = ('较不舒适', '体感偏冷、偏热或湿度偏高，外出注意调整着装。')

    if ws is None or pr is None:
        wash = None
    elif pr >= 1.0:
        wash = ('不宜', '预计有明显降水，洗车后容易再次弄脏，建议雨停后再洗。')
    elif pr >= 0.3 or ws >= 5:
        wash = ('较不宜', '可能有零星降水或较大风沙，洗车保持时间较短。')
    else:
        wash = ('适宜', '无明显降水且风力温和，适合洗车打蜡。')

    choices = (('3', '穿衣', dress), ('9', '感冒', cold), ('1', '运动', sport),
               ('5', '紫外线', uv_i), ('8', '舒适度', comf), ('2', '洗车', wash))
    return [{'type': code, 'name': name, 'category': pair[0], 'text': pair[1]}
            for code, name, pair in choices if pair is not None]


def _builtin_city_search(query: str, limit: int = 10) -> list[dict]:
    q_raw = (query or '').strip()
    q = q_raw.lower()
    if not q:
        return []
    q_stem = _om_strip_city_suffix(q_raw).lower()
    out = []
    for name, adm2, adm1, py in _BUILTIN_CITY_CATALOG:
        hay = f'{name} {adm2} {adm1} {py}'.lower()
        if q in hay or (q_stem and q_stem != q and q_stem in hay):
            meta = _BUILTIN_CITY_META.get(name)
            coord = _BUILTIN_CITY_COORDS.get(name)
            item = {
                'name': name,
                'adm2': adm2,
                'adm1': adm1,
                'sub': _format_city_sub(name, adm2, adm1, '中国'),
            }
            if meta:
                item['id'] = meta[0]
            if coord:
                item['tz'] = coord[2]
            out.append(item)
            if len(out) >= limit:
                break
    return out


_QW_V1_FORECASTS = {
    'forecast:current': ('current', {}),
    'forecast:daily3': ('daily', {'days': 3}),
    'forecast:daily7': ('daily', {'days': 7}),
    'forecast:hourly': ('hourly', {'hours': 24}),
}


def _qw_v1_target(path, params, locations):
    """Weather v1 takes latitude/longitude, legacy tools also pass 'lon,lat'."""
    value = str(params.get('location') or '')
    if ',' in value:
        lon, lat = value.split(',', 1)
    else:
        loc = locations.get(value) or {}
        lon, lat = loc.get('lon'), loc.get('lat')
    lat, lon = _finite_float(lat), _finite_float(lon)
    if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
        raise ValueError('missing weather coordinates')
    kind, period = _QW_V1_FORECASTS[path]
    return f'/weather/v1/{kind}/{lat:.2f}/{lon:.2f}', {
        'lang': params.get('lang') or 'zh', 'localTime': 'true', **period}


def _qw_v1_data(path, data, *, now=None):
    """Keep the home, voice, world clock and tide weather views on the same units."""
    def scaled(value, scale=1, digits=0):
        x = _finite_float(value)
        return '' if x is None else _om_num_str(x * scale, digits)

    def field(row, key):
        obj = row.get(key)
        return obj if isinstance(obj, dict) else {}

    def unit(row, name, scale=1, digits=0):
        value = field(row, name).get('value')
        if name in ('speed', 'visibility', 'amount', 'pressure'):
            value = _wx_metric(value)
        return scaled(value, scale, digits)

    def percent(value):
        return scaled(_wx_metric(value, 1), 100)

    def wind(row):
        w = field(row, 'wind')
        return _om_wind_dir(field(w, 'direction').get('degree')), scaled(_wx_metric(w.get('scale')))

    def condition(row):
        c = field(row, 'condition')
        return str(c.get('text') or ''), str(c.get('code') or '')

    def point(row):
        text, icon = condition(row)
        direction, scale = wind(row)
        value = _finite_float((row.get('temperature') or {}).get('value'))
        if value is None or not -100 <= value <= 70:
            raise ValueError('invalid forecast temperature')
        temp = scaled(value)
        return dict(temp=temp, text=text, icon=icon, windDir=direction, windScale=scale)

    kind, period = _QW_V1_FORECASTS[path]
    if kind == 'current':
        if now is not None and data.get('validTime'):
            observed = dt.datetime.fromisoformat(data['validTime'].replace('Z', '+00:00'))
            if observed.tzinfo is None or not -900 <= now - observed.timestamp() <= 7200:
                raise ValueError('stale or invalid current observation')
        rain = field(data, 'precipitation')
        return {'now': dict(point(data), obsTime=data.get('validTime'),
                            humidity=percent(data.get('humidity')),
                            feelsLike=unit(data, 'feelsLike'), pressure=unit(data, 'pressure'),
                            vis=unit(data, 'visibility', 0.001, 1),
                            cloud=percent(data.get('cloudCover')), uvIndex=scaled(_wx_metric(data.get('uvIndex'))),
                            windSpeed=unit(field(data, 'wind'), 'speed', 3.6),
                            precip=unit(rain, 'amount', 1, 1), dew=unit(data, 'dewPoint'))}
    if kind == 'hourly':
        hours = [dict(point(h), fxTime=h['forecastTime'],
                      pop=percent(field(h, 'precipitation').get('probability')))
                 for h in (data.get('hours') or [])[:24] if isinstance(h, dict) and h.get('forecastTime')]
        if len(hours) != period['hours']:
            raise ValueError('incomplete hourly forecast')
        stamps = [dt.datetime.fromisoformat(h['fxTime'].replace('Z', '+00:00')) for h in hours]
        if any(t.tzinfo is None for t in stamps) or any(
                b.timestamp() - a.timestamp() != 3600 for a, b in zip(stamps, stamps[1:])):
            raise ValueError('invalid hourly forecast times')
        if now is not None and not -7200 < stamps[0].timestamp() - now <= 7200:
            raise ValueError('hourly forecast outside current period')
        return {'hourly': hours}
    phases = {'new-moon': '新月', 'waxing-crescent': '蛾眉月', 'first-quarter': '上弦月',
              'waxing-gibbous': '盈凸月', 'full-moon': '满月', 'waning-gibbous': '亏凸月',
              'last-quarter': '下弦月', 'third-quarter': '下弦月', 'waning-crescent': '残月'}
    days = []
    for row in (data.get('days') or [])[:period['days']]:
        day, night = field(row, 'daytime'), field(row, 'nighttime')
        astro = field(row, 'astro')
        times = {k: str(astro.get(k) or '')[11:16] for k in ('sunrise', 'sunset', 'moonrise', 'moonset')}
        wd, ws = wind(day)
        nd, ns = wind(night)
        txt, icon = condition(day)
        ntxt, nicon = condition(night)
        rain = [_wx_metric(field(field(half, 'precipitation'), 'amount').get('value'))
                for half in (day, night)]
        low, high = unit(row, 'temperatureMin'), unit(row, 'temperatureMax')
        if low and high and not -100 <= int(low) <= int(high) <= 70:
            raise ValueError('invalid daily temperature range')
        if low and high and row.get('forecastStartTime'):
            days.append(dict(fxDate=row['forecastStartTime'][:10], tempMin=low, tempMax=high,
                             textDay=txt, iconDay=icon, textNight=ntxt, iconNight=nicon,
                             windDirDay=wd, windScaleDay=ws, windDirNight=nd, windScaleNight=ns,
                             humidity=percent(day.get('humidity')), uvIndex=scaled(_wx_metric(row.get('uvIndexMax'))),
                             moonPhase=phases.get(astro.get('moonPhase'), ''),
                             precip=scaled(sum(rain), 1, 1) if None not in rain else '', **times))
    if not days:
        raise ValueError('missing daily forecast')
    dates = [dt.datetime.fromisoformat(d['fxDate']).date() for d in days]
    if any((b - a).days != 1 for a, b in zip(dates, dates[1:])):
        raise ValueError('invalid daily forecast dates')
    return {'daily': days}


def _qw_rain(raw, city, now):
    # Use absolute instants, so a cached "rain in 10 minutes" never counts from page open.
    def timestamp(value):
        when = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if when.tzinfo is None:
            raise ValueError('missing forecast timezone')
        return int(when.timestamp())

    updated = timestamp(raw['updateTime'])
    if not -300 <= now - updated <= 1800:
        raise ValueError('stale precipitation')
    points = []
    for row in raw['minutely'][:24]:
        ts = timestamp(row['fxTime'])
        amount = _finite_float(row['precip'])
        if amount is None or amount < 0 or (points and ts - points[-1]['ts'] != 300):
            raise ValueError('invalid precipitation')
        points.append({'ts': ts, 'mm': amount, 'type': 'snow' if row.get('type') == 'snow' else 'rain'})
    if len(points) != 24 or abs(points[0]['ts'] - updated) > 600:
        raise ValueError('incomplete precipitation')
    return {'city': city, 'updated': updated, 'points': points}



def _saved_city_points():
    """Only selected cities, never search history, credentials or voice queries."""
    try:
        points = json.loads(_read_regular_bytes(STATE / 'weather-locations.json', 16384, private=True))
        if isinstance(points, dict):
            return points
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _city_point(entry):
    if not isinstance(entry, dict):
        return None
    lat, lon = _finite_float(entry.get('lat')), _finite_float(entry.get('lon'))
    if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
        return None
    return {'lat': lat, 'lon': lon, 'tz': _clean_geo_tz(entry.get('tz'))}


def _stored_city_point(entry):
    """Whitelist the location fields needed to restart without a fresh lookup."""
    point = _city_point(entry)
    if not point:
        return None
    gid = str(entry.get('id') or '')
    stamp = _finite_float(entry.get('geo_at'))
    if stamp and 0 <= time.time() - stamp < QW_GEO_REUSE and _CITY_ID_RE.fullmatch(gid) and not gid.startswith('OM'):
        point.update(id=gid, geo_at=int(stamp))
        for key in ('name', 'country', 'adm1', 'adm2'):
            if isinstance(entry.get(key), str) and entry[key]:
                point[key] = entry[key][:_CITY_NAME_MAX]
    return point


def _store_city_points(ids, entries):
    path = STATE / 'weather-locations.json'
    with _state_file_lock(path):
        old = _saved_city_points()
        points = {}
        for loc_id in ids:
            point = _stored_city_point(entries.get(loc_id)) or _stored_city_point(old.get(loc_id))
            if point:
                points[loc_id] = point
        if points != old:
            _write_private_json(path, points)


def _free_datetime(value, data, zone):
    # Open-Meteo ISO times are local to the response's UTC offset. Restore
    # instants first, then project into the city (including a DST change).
    t = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if t.tzinfo is None:
        offset = _finite_float(data.get('utc_offset_seconds'))
        tz = dt.timezone(dt.timedelta(seconds=offset)) if offset is not None and abs(offset) <= 50400 else zone
        t = t.replace(tzinfo=tz)
    return t.astimezone(zone)


def _om_code_ok(code):
    return isinstance(code, (int, float)) and not isinstance(code, bool) and code in _OM_WMO_MAP


def _check_free_periods(data, now, *, days=7, daily_codes=True):
    """Do not let a successful status with stale/partial data replace a usable forecast."""
    zone = _weather_zone({'tz': data.get('timezone')})
    today = dt.datetime.fromtimestamp(now, zone).date()
    cur = _free_datetime(data['current']['time'], data, zone)
    if not -1800 <= now - cur.timestamp() <= 7200 or not _om_code_ok(data['current']['weather_code']):
        raise ValueError('invalid weather observation')
    daily = data['daily']
    if not all(isinstance(daily.get(k), list) for k in ('time', 'temperature_2m_min', 'temperature_2m_max')) or (
            daily_codes and not isinstance(daily.get('weather_code'), list)):
        raise ValueError('invalid daily columns')
    for i in range(days):
        low = _finite_float(daily['temperature_2m_min'][i])
        high = _finite_float(daily['temperature_2m_max'][i])
        if (daily['time'][i] != (today + dt.timedelta(days=i)).isoformat()
                or low is None or high is None or not -100 <= low <= high <= 70
                or (daily_codes and not _om_code_ok(daily['weather_code'][i]))):
            raise ValueError('invalid daily periods')
    hourly = data['hourly']
    if not all(isinstance(hourly.get(k), list) for k in ('time', 'temperature_2m', 'weather_code')):
        raise ValueError('invalid hourly columns')
    start = _free_datetime(hourly['time'][0], data, zone).timestamp()
    if not -3600 < start - now <= 3600:
        raise ValueError('stale hourly forecast')
    for i in range(24):
        t = _free_datetime(hourly['time'][i], data, zone)
        temp = _finite_float(hourly['temperature_2m'][i])
        if (temp is None or not -100 <= temp <= 70 or t.timestamp() != start + i * 3600
                or not _om_code_ok(hourly['weather_code'][i])):
            raise ValueError('invalid hourly periods')


def _model_code(symbol):
    name = str(symbol or '').lower().split('_')[0].removesuffix('night').removesuffix('day')
    if 'thunder' in name or name in ('ts', 'tsrain'):
        return 95
    if 'sleet' in name or name == 'rainsnow':
        return 68
    if 'snow' in name:
        return 75 if 'heavy' in name else (71 if 'light' in name else 73)
    if 'shower' in name:
        return 82 if 'heavy' in name else 80
    if 'rain' in name or 'shower' in name:
        return 65 if 'heavy' in name else (61 if 'light' in name else 63)
    return {'clear': 0, 'clearsky': 0, 'fair': 1, 'pcloudy': 1, 'partlycloudy': 2,
            'mcloudy': 2, 'cloudy': 3, 'fog': 45, 'humid': 45}.get(name)


# 7Timer! CIVIL categories span several Beaufort levels. Never present
# the category number as measured km/h, or a midpoint as an observation.
_CIVIL_BEAUFORT = ('', '0', '1–2', '3–4', '5', '6–7', '8–9', '10–11', '≥12')
_CIVIL_CLOUD = ('', '0–6', '6–19', '19–31', '31–44', '44–56', '56–69', '69–81', '81–94', '94–100')


def _civil_category(value, labels):
    number = _finite_float(value)
    return int(number) if number is not None and 0 < number < len(labels) and number.is_integer() else 0


def _model_rows(source, payload):
    """Yield UTC timestamps, standard metric values and available period extrema."""
    if source == 'met_no':
        block = payload['properties']
        issued = dt.datetime.fromisoformat(block['meta']['updated_at'].replace('Z', '+00:00')).timestamp()
        for p in block['timeseries'][:300]:
            ts = dt.datetime.fromisoformat(p['time'].replace('Z', '+00:00')).timestamp()
            values = p['data']
            inst = values['instant']['details']
            period = values.get('next_1_hours') or values.get('next_6_hours') or {}
            limits = period.get('details') or {}
            wind = _finite_float(inst.get('wind_speed'))
            yield issued, int(ts), {
                'temperature_2m': inst.get('air_temperature'),
                'relative_humidity_2m': inst.get('relative_humidity'),
                'weather_code': _model_code((period.get('summary') or {}).get('symbol_code')),
                'cloud_cover': inst.get('cloud_area_fraction'),
                'wind_direction_10m': inst.get('wind_from_direction'),
                'wind_speed_10m': None if wind is None else wind * 3.6,
            }, limits.get('air_temperature_min'), limits.get('air_temperature_max')
    else:
        issued = dt.datetime.strptime(str(payload['init']), '%Y%m%d%H').replace(tzinfo=dt.timezone.utc).timestamp()
        dirs = ('N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW')
        for p in payload['dataseries'][:100]:
            ts = int(issued + int(p['timepoint']) * 3600)
            wind = p.get('wind10m') or {}
            direction = wind.get('direction')
            rh = _finite_float(str(p.get('rh2m', '')).rstrip('%'))
            # 7Timer! wind speed is a category, not a speed in km/h.
            yield issued, ts, {
                'temperature_2m': p.get('temp2m'),
                'relative_humidity_2m': rh if rh is not None and 0 <= rh <= 100 else None,
                'weather_code': _model_code(p.get('weather')),
                'cloud_range': _CIVIL_CLOUD[_civil_category(p.get('cloudcover'), _CIVIL_CLOUD)],
                'wind_class': _civil_category(wind.get('speed'), _CIVIL_BEAUFORT),
                'wind_direction_10m': dirs.index(direction) * 45 if direction in dirs else None,
            }, None, None


def _model_forecast(source, payload, loc, now):
    """Project the model to the city's current day, actual time steps and seven local dates."""
    zone = _weather_zone(loc)
    today = dt.datetime.fromtimestamp(now, zone).date()
    step = 3600 if source == 'met_no' else 10800
    lat, lon = float(loc['lat']), float(loc['lon'])
    hours, days = [], {}
    previous = first_ts = 0
    for issued, ts, values, low, high in _model_rows(source, payload):
        if not -3600 <= now - issued <= 24 * 3600 or ts <= previous:
            raise ValueError('outdated or unordered model response')
        previous = ts
        local = dt.datetime.fromtimestamp(ts, zone)
        # A three-hour period that starts at 23:00 still applies at 00:15.
        date = today if ts <= now < ts + step else local.date()
        temp = _finite_float(values.get('temperature_2m'))
        if temp is None or not -100 <= temp <= 70 or (date - today).days not in range(7):
            continue
        if date not in days:
            off_min = int(local.utcoffset().total_seconds() // 60)
            rise, sunset = _sun_hm(lat, lon, date, off_min)
            days[date] = {'time': date.isoformat(), 'sunrise': rise, 'sunset': sunset, 'weather_code': None,
                          'temperature_2m_min': temp, 'temperature_2m_max': temp,
                          'wind_speed_10m_max': None, 'wind_direction_10m_dominant': None, 'wind_class': 0}
        day = days[date]
        speed = _finite_float(values.get('wind_speed_10m'))
        if speed is not None and speed >= 0 and (day['wind_speed_10m_max'] is None or speed > day['wind_speed_10m_max']):
            day['wind_speed_10m_max'] = speed
            day['wind_direction_10m_dominant'] = values.get('wind_direction_10m')
        if values.get('wind_class', 0) > day['wind_class']:
            day['wind_class'] = values['wind_class']
            day['wind_direction_10m_dominant'] = values.get('wind_direction_10m')
        for v in (temp, _finite_float(low), _finite_float(high)):
            if v is not None and -100 <= v <= 70:
                day['temperature_2m_min'] = min(day['temperature_2m_min'], v)
                day['temperature_2m_max'] = max(day['temperature_2m_max'], v)
        code = values['weather_code']
        if code is not None and (day['weather_code'] is None or code > day['weather_code']):
            day['weather_code'] = code
        if now - step < ts <= now + 86400 and len(hours) < 86400 // step:
            hm = local.strftime('%H:%M')
            daylight = day['sunrise'] <= hm < day['sunset'] if day['sunrise'] and day['sunset'] else 6 <= local.hour < 19
            if code is None or (hours and ts != first_ts + len(hours) * step):
                raise ValueError('invalid forecast interval')
            if not hours:
                first_ts = ts
            hours.append(dict(values, time=local.isoformat(), is_day=int(daylight)))
    if (len(hours) != 86400 // step or first_ts > now + step or len(days) != 7
            or any(d['weather_code'] is None for d in days.values())):
        raise ValueError('incomplete model forecast')

    def columns(rows):
        return {key: [row.get(key) for row in rows] for key in rows[0]}
    for row in days.values():
        for field in ('sunrise', 'sunset'):
            if row[field]:
                row[field] = row['time'] + 'T' + row[field]
    return {'current': hours[0], 'hourly': columns(hours), 'daily': columns(list(days.values())),
            'timezone': str(loc.get('tz') or ''), 'interval': step, 'model_at': int(issued)}


def _weather_retry_seconds(value):
    delay = str(value or '').strip()
    if re.fullmatch(r'[0-9]{1,9}', delay):
        return min(86400, int(delay))
    if delay:
        with contextlib.suppress(TypeError, ValueError, OverflowError, OSError):
            until = parsedate_to_datetime(delay)
            if until.tzinfo is not None:
                return min(86400, max(0, math.ceil(until.timestamp() - time.time())))
    return 0


class _QWError(ConnectionError):
    def __init__(self, status, retry_after=0):
        self.status = str(status)
        self.retry_after = _weather_retry_seconds(retry_after)
        super().__init__(f'weather response {self.status}')


class _QWBudget(ConnectionError):
    """The local ledger denied a request, without contacting the provider."""


class _QWDeferred(ConnectionError):
    """This resource already failed and is waiting for its next attempt."""


def _qw_retry_delay(path, failures, exc):
    # Never retry permission / rate errors in the same batch. A temporary loss
    # of hourly data still gets one immediate second chance.
    status = getattr(exc, 'status', '')
    if status == '429':
        return max(getattr(exc, 'retry_after', 0), min(3600, 900 * 2 ** min(failures - 1, 2)))
    if status == '503' and getattr(exc, 'retry_after', 0):
        return max(WEATHER_H24_RETRY, exc.retry_after)
    if status == '401':
        return 600
    if status in ('400', '402', '403', '404', '204'):
        return 3600 if path.startswith('/weatheralert/') or path == 'forecast:current' else 21600
    if path == 'forecast:hourly' and not isinstance(exc, asyncio.TimeoutError):
        if failures == 1:
            return 0
        failures -= 1
    home_lookup = path == '/geo/v2/city/lookup' and _QW_HOME.get()
    maximum = 900 if home_lookup or path.startswith('/weatheralert/') or path == 'forecast:current' else 3600
    return min(maximum, WEATHER_H24_RETRY * 2 ** min(failures - 1, 4))


def _reserve_qw_request(kind, home):
    """Count before sending, including retries. A failed write must never unlock quota."""
    path = STATE / 'qweather-usage.json'
    with _state_file_lock(path):
        now = dt.datetime.now(_local_tz())
        today = now.date().isoformat()
        try:
            usage = json.loads(_read_regular_bytes(path, 4096, private=True))
        except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError):
            usage = {'day': today, 'total': 0, 'calls': {}}
        if (not isinstance(usage, dict) or not isinstance(usage.get('day'), str)
                or not isinstance(usage.get('total'), int) or isinstance(usage.get('total'), bool)
                or not isinstance(usage.get('calls'), dict)):
            usage = {'day': today, 'total': 0, 'calls': {}}
        try:
            if len(usage['day']) != 10:
                raise ValueError('bad date')
            usage_day = dt.datetime.strptime(usage['day'], '%Y-%m-%d').date()
        except ValueError:
            usage = {'day': today, 'total': 0, 'calls': {}}
            usage_day = now.date()
        if usage_day < now.date():
            usage = {'day': today, 'total': 0, 'calls': {}}
            usage_day = now.date()
        # Leave room for the main city's quarter-hour observations and alerts,
        # forecasts and air quality even if a secondary page is used heavily.
        reserve = 0 if home else math.ceil((1440 - now.hour * 60 - now.minute) * 17 / 60)
        # Allow a westward timezone switch (ledger 1 day ahead) without resetting the
        # counter or unlocking free quota; still block multi-day clock skew.
        day_diff = (usage_day - now.date()).days
        if day_diff not in (0, 1) or not 0 <= usage['total'] < QW_DAILY_LIMIT - reserve:
            raise _QWBudget('weather daily budget reserved')
        usage['total'] += 1
        calls = usage['calls']
        calls[kind] = calls.get(kind, 0) + 1
        _write_private_json(path, usage)


async def _qw_reserve(path, *, optional=False):
    # Keep only service names on disk, never coordinates or search terms.
    kind = path[:path.index('/', 1)] if path.startswith(('/airquality/', '/weatheralert/')) else path
    await asyncio.to_thread(_reserve_qw_request, kind, _QW_HOME.get() and not optional)


async def _shared_weather_request(pending, key, fetch):
    """Share one HTTP operation. One closed page must not cancel the other readers."""
    entry = pending.get(key)
    if entry is None:
        entry = pending[key] = [asyncio.create_task(fetch()), 0]
    task = entry[0]
    entry[1] += 1
    try:
        return await asyncio.shield(task)
    finally:
        entry[1] -= 1
        if not entry[1]:
            pending.pop(key, None)
            if not task.done():
                task.cancel()
            elif not task.cancelled():
                task.exception()  # also consume a failure racing the last cancellation


class Weather:
    def __init__(self):
        self.starting = False
        self.data = None
        self.fetched = None
        self.failed = None
        self.failed_city = None
        self.detail = None
        self.detail_fetched = None
        self.detail_failed = None
        self.loc = None
        self.locs = {}
        self.locs_by_id = {}
        self.detail_map = {}
        self.detail_locks = {}
        self.components = {}
        self.component_failures = {}
        self.free_cache = {}
        self.free_inflight = {}
        self.qw_inflight = {}
        self.free_failed = {}
        self.saved_points_sig = None
        self.free_cooldown = {}
        self.preview_slots = asyncio.Semaphore(2)
        self.search_lock = asyncio.Lock()
        self.search_cache = {}
        self.search_retry_at = 0
        self._reset_outlook()
        self.seq = 0
        self.detail_seq = 0
        self.ttl = WEATHER_TTL
        self.last_force = 0.0
        self.cred_sig = None
        self.cfg_sig = None
        self._invalidate_seq = 0
        self._wall_offset = time.time() - time.monotonic()
        self.lock = asyncio.Lock()

    def _request_key(self, city):
        # Distinguish places that share a display name and requests preceding an
        # explicit invalidation. An edit to another city need not discard this one.
        return self._invalidate_seq, dict(self.cfg_sig[1]).get(city) if self.cfg_sig else None

    def _cache_put_loc(self, key: str, entry: dict):
        if key not in self.locs and len(self.locs) >= 24:
            self.locs.pop(next(iter(self.locs)), None)
        self.locs[key] = entry

    def _cache_put_loc_id(self, loc_id: str, entry: dict):
        if not loc_id:
            return
        if loc_id not in self.locs_by_id and len(self.locs_by_id) >= 48:
            self.locs_by_id.pop(next(iter(self.locs_by_id)), None)
        self.locs_by_id[loc_id] = entry

    def _sync_creds(self):
        hit, _ = _qw_jwt_prod_fast()
        if hit:
            with _QW_JWT_LOCK:
                jwt_sig = None if _QW_JWT.get('sig') == 'absent' else _QW_JWT.get('sig')
                jwt_ready = _QW_JWT.get('cfg') is not None
                jwt_usable = bool(jwt_ready and time.time() >= 1700000000 and time.monotonic() >= float(_QW_JWT.get('bad_until_mono') or 0.0))
        else:
            with _QW_JWT_LOCK:
                jwt_ready = _qw_jwt_cfg() is not None
                jwt_sig = _QW_JWT.get('sig')
                jwt_usable = bool(jwt_ready and time.time() >= 1700000000 and time.monotonic() >= float(_QW_JWT.get('bad_until_mono') or 0.0))
        cur_off = time.time() - time.monotonic()
        if abs(cur_off - self._wall_offset) > 60.0:
            # Wall clock stepped (e.g. delayed NTP sync after boot): clear pre-sync
            # failure backoffs and cached wall-clock snapshots so live fetches recover.
            self._wall_offset = cur_off
            self.components = {}
            self.component_failures = {}
            self.free_failed.clear()
            self.free_cache.clear()
            self._reset_outlook()
            self.fetched = None
            self.failed = None
            self.failed_city = None
            self.detail_fetched = None
            self.detail_failed = None
            self.last_force = 0.0
            for slot in self.detail_map.values():
                slot['fetched'] = None
                slot['failed'] = None
                slot['last_force'] = 0.0
        cur = (*weather_credentials(), jwt_sig if jwt_ready else None, jwt_usable)
        if self.cred_sig is not None and cur != self.cred_sig:
            jwt_only = cur[:3] == self.cred_sig[:3]
            if jwt_only and cur[0] and cur[1]:
                # JWT entered/exited cooldown while an API key is configured.
                # Keep cached components and warm deadlines so a rejected JWT
                # does not wipe caches and burn daily quota every 5 minutes.
                self.component_failures = {}
                self.failed = None
                self.failed_city = None
                self.detail_failed = None
                for slot in self.detail_map.values():
                    slot['failed'] = None
            else:
                self.components = {}
                self.component_failures = {}
                self.search_cache = {}
                self.search_retry_at = 0
                self._reset_outlook()
                if not jwt_only:
                    self._invalidate_seq += 1
                if cur[0] != self.cred_sig[0]:
                    self.loc = None
                    self.locs.clear()
                    self.locs_by_id.clear()
                self.fetched = None
                self.failed = None
                self.failed_city = None
                self.detail_fetched = None
                self.detail_failed = None
                for slot in self.detail_map.values():
                    slot['fetched'] = None
                    slot['failed'] = None
                    slot['last_force'] = 0.0
                self.last_force = 0.0
        self.cred_sig = cur
        cfg_now = load_config()
        cities_now = tuple(weather_cities())
        ids_now = tuple(sorted((cfg_now.get('city_ids') or {}).items()))
        cfg_cur = (cities_now, ids_now)
        if self.cfg_sig is not None and cfg_cur != self.cfg_sig:
            prev_cities, prev_ids_t = self.cfg_sig
            prev_ids, new_ids = dict(prev_ids_t), dict(ids_now)
            self.outlook_generation = object()
            kept = {c for c in cities_now[1:] if c in prev_cities[1:] and prev_ids.get(c) == new_ids.get(c)}
            self.previews = {c: v for c, v in self.previews.items() if c in kept}
            self.preview_due = {c: v for c, v in self.preview_due.items() if c in kept}
            if cities_now[:1] != prev_cities[:1] or (cities_now and prev_ids.get(cities_now[0]) != new_ids.get(cities_now[0])):
                self.rain, self.rain_due = None, 0
            self.seq += 1
            self.last_force = 0.0
            for slot in self.detail_map.values():
                slot['last_force'] = 0.0
            if not cities_now or not prev_cities or cities_now[0] != prev_cities[0]:
                self.loc = self.data = self.detail = None
                self.fetched = self.detail_fetched = None
                self.failed = None
                self.failed_city = None
            if ids_now != prev_ids_t:
                for cname in set(prev_ids) | set(new_ids):
                    if prev_ids.get(cname) != new_ids.get(cname):
                        self.locs.pop(cname, None)
                        if self.loc and self.loc.get('query') == cname:
                            self.loc = None
                            self.fetched = None
                        # Neither stale data nor carried hourly rows can cross location IDs.
                        self.detail_map.pop(cname, None)
                        if cities_now and cities_now[0] == cname:
                            self.data = self.detail = None
                            self.fetched = self.failed = self.failed_city = None
                            self.detail_fetched = self.detail_failed = None
            # A favorite can already have fresh detail when it becomes home.
            # Promote the matching snapshot immediately, preserving its deadlines.
            if cities_now and cities_now[:1] != prev_cities[:1]:
                city = cities_now[0]
                slot = self.detail_map.get(city)
                if slot and slot.get('fetched') is not None:
                    if slot.get('base') and self.locs.get(city):
                        self.loc = self.locs[city]
                        self.data = dict(slot['base'], cities=list(cities_now))
                        self.detail = slot['data']
                        self.fetched = self.detail_fetched = slot['fetched']
                        self.ttl = slot['ttl']
                        self.detail_failed = slot['failed']
                    else:
                        slot['fetched'] = None
            # Prune stale unlocked city locks after config edits.
            live_cities = set(cities_now) | set(self.detail_map)
            for cname in list(self.detail_locks):
                if cname not in live_cities and not self.detail_locks[cname].locked():
                    self.detail_locks.pop(cname, None)
        self.cfg_sig = cfg_cur

    @staticmethod
    def _same_effective_creds(prev, cur):
        return prev == cur or (prev is not None and cur is not None and prev[:3] == cur[:3] and bool(cur[0] and cur[1]))

    def _reset_outlook(self):
        self.outlook_generation = object()
        self.rain = None
        self.rain_due = 0
        self.previews = {}
        self.preview_due = {}

    def outlook(self, city):
        now = time.time()
        rain = self.rain if city == get_config_city() and self.rain and self.rain['city'] == city else None
        if rain and (not -300 <= now - rain['updated'] <= 1800
                     or (self.data and self.data.get('source') != 'qweather')):
            rain = None
        extras = weather_cities()[1:]
        previews = {name: row for name, row in self.previews.items()
                    if name in extras and -300 <= now - row['updated'] < 7200}
        sig = (self.seq, bool(rain), tuple((name, row['updated'], row['temp']) for name, row in previews.items()))
        return sig, {'rain': rain, 'previews': previews}

    async def _refresh_rain(self, session, host, key, city):
        loc = self.locs.get(city) or {}
        country = loc.get('country')
        if not (country in ('中国', 'China', 'CN') or (not country and str(loc.get('id', '')).startswith('101'))):
            return
        if time.monotonic() < self.rain_due:
            return
        lon, lat = float(loc['lon']), float(loc['lat'])
        if not (-180 <= lon <= 180 and -90 <= lat <= 90):
            return
        self.rain_due = time.monotonic() + QW_RAIN_TTL
        generation = self.outlook_generation
        token = _QW_HOME.set(True)
        try:
            raw = await self._get(session, host, key, '/v7/minutely/5m',
                                  {'location': f'{lon:.2f},{lat:.2f}', 'lang': 'zh'})
            rain = _qw_rain(raw, city, time.time())
        finally:
            _QW_HOME.reset(token)
        self._sync_creds()
        if generation is self.outlook_generation and rain != self.rain:
            self.rain = rain
            self.seq += 1

    async def _preview_city(self, session, host, key, city, generation):
        # Tabs only need the current temperature. Details, alerts and indices stay on demand.
        async with self.detail_locks.setdefault(city, asyncio.Lock()):
            self._sync_creds()
            if generation is not self.outlook_generation:
                return
            now = time.monotonic()
            if city not in weather_cities()[1:] or now < self.preview_due.get(city, 0):
                return
            slot = self.detail_map.get(city) or {}
            det = slot.get('data') or {}
            if slot.get('fetched') is not None and det.get('ok'):
                age = time.time() - det.get('updated', 0)
                if 0 <= age < QW_PREVIEW_TTL and det.get('now'):
                    nxt = {'temp': det['now']['temp'], 'updated': det['updated']}
                    changed = self.previews.get(city) != nxt
                    self.previews[city] = nxt
                    self.preview_due[city] = now + QW_PREVIEW_TTL - age
                    return changed
            # A transient failure must not leave a newly added tab blank for a full hour.
            self.preview_due[city] = now + WEATHER_H24_RETRY
            data = None
            if host:
                try:
                    loc = await self._ensure_loc(session, host, key, city)
                    data = await self._get(session, host, key, 'forecast:current', {'location': loc['id']})
                except Exception:
                    if not self.data:
                        raise
            if data is None:
                loc = await asyncio.wait_for(self._om_ensure_loc(session, city), timeout=FREE_FORECAST_TIMEOUT)
                _, free = await self._free_forecast(session, loc, preview=True)
                data = {'now': {'temp': _om_num_str(free['current']['temperature_2m'], 0, 4)},
                        '_at': free.get('_at', int(time.time()))}
            self._sync_creds()
            if generation is self.outlook_generation:
                self.preview_due[city] = time.monotonic() + QW_PREVIEW_TTL
                nxt = {'temp': data['now']['temp'], 'updated': data.get('_at', int(time.time()))}
                changed = self.previews.get(city) != nxt
                self.previews[city] = nxt
                return changed
            return False

    async def _remember_locations(self):
        cfg = load_config()
        cities = weather_cities()[:9]
        pinned = _clean_city_ids(cfg.get('city_ids'), cities)
        entries = {}
        for city in cities:
            key = pinned.get(city)
            if key:
                entries[key] = _stored_city_point(self.locs_by_id.get(key))
                continue
            # Admin and older installations select by name. Save a location only
            # after serving that city, never from a list of search suggestions.
            active = self.loc if self.loc and self.loc.get('query') == city else None
            if city in self.previews:
                active = self.locs.get(city)
            entries['name:' + city] = _stored_city_point(active)
        ids = tuple(entries)
        if self.saved_points_sig == (ids, entries):
            return
        try:
            await asyncio.to_thread(_store_city_points, ids, entries)
            self.saved_points_sig = (ids, entries)
        except OSError:
            LOG.info('weather location cache unavailable')

    def _cold_backoff(self, city, now):
        return (not self.data and self.failed_city == city and self.failed is not None
                and now - self.failed < WEATHER_RETRY)

    async def refresh_outlook(self, session):
        if self.starting:
            return
        self._sync_creds()
        # A cold start with no usable forecast (including the fallback) should
        # not fan out to every saved location while the main request backs off.
        if self._cold_backoff(get_config_city(), time.monotonic()):
            return
        host, key = weather_credentials()
        if (not host or not (key or await qweather_jwt_fast())
                or (self.data and self.data.get('source') != 'qweather')):
            host = None
        generation = self.outlook_generation
        if host:
            with contextlib.suppress(Exception):
                await self._refresh_rain(session, host, key, get_config_city())

        async def preview(city):
            async with self.preview_slots:
                if generation is self.outlook_generation:
                    with contextlib.suppress(Exception):
                        return bool(await self._preview_city(session, host, key, city, generation))
            return False

        # Avoid serial waits on a bad city without launching eight requests at once.
        due = [c for c in weather_cities()[1:] if time.monotonic() >= self.preview_due.get(c, 0)]
        if due:
            changed = await asyncio.gather(*(preview(c) for c in due))
            if generation is self.outlook_generation and any(changed):
                self.seq += 1
        if generation is self.outlook_generation:
            await self._remember_locations()

    def next_warm_delay(self, checked_at=None):
        """Wake at the next cache expiry, even after a user changed the cadence."""
        now = time.monotonic()
        if checked_at is None:
            checked_at = now
        due = now + WEATHER_H24_RETRY
        home = get_config_city()
        slot = self.detail_map.get(home) or {}
        fail_at = max(
            (t for t in (self.failed if self.failed_city == home else None, slot.get('failed')) if t is not None),
            default=None,
        )
        if not self.data and fail_at is not None:
            due = min(due, fail_at + WEATHER_RETRY)
        if slot.get('fetched') is not None and slot.get('failed') is None:
            due = min(due, slot['fetched'] + slot['ttl'])
        # A deadline crossed during another request needs a prompt follow-up.
        # Ignore older, inactive deadlines (e.g. rain after switching providers).
        if self.rain_due > checked_at and (self.data or {}).get('source') == 'qweather':
            due = min(due, self.rain_due)
        for deadline in self.preview_due.values():
            if deadline > checked_at:
                due = min(due, deadline)
        return max(1.0, due - now)

    async def _get(self, session, host, key, path, params=None):
        # Reuse observations and successful empty alert lists even when a
        # different component is being retried. Keep each retry local to its city.
        policy = _QW_COMPONENTS.get(path)
        if path.startswith('/airquality/v1/current/'):
            policy = (3600, 'indexes')
        elif path.startswith('/weatheralert/v1/current/'):
            policy = (WEATHER_TTL, 'alerts')
        elif path == '/v7/minutely/5m':
            policy = (0, 'minutely')  # success cached by _refresh_rain
        if not policy:
            return await self._request_qw(session, host, key, path, params)
        ttl, field = policy
        args = tuple(sorted((params or {}).items()))
        if path in _QW_V1_FORECASTS and ',' in str((params or {}).get('location', '')):
            # World clock and tide manage their own success TTL. Still share
            # per-point retry deadlines across equivalent coordinate strings.
            endpoint, point_args = _qw_v1_target(path, params, self.locs_by_id)
            args = (('point', endpoint), ('lang', point_args['lang']))
            ttl, field = 0, 'point'
        bucket = None
        if field == 'daily':
            loc = self.locs_by_id.get((params or {}).get('location'), {})
            bucket = dt.datetime.now(_weather_zone(loc)).date()
        cache, failures = self.components, self.component_failures
        now = time.monotonic()
        paths = ('forecast:daily7', path) if path == 'forecast:daily3' else (path,)
        live = field in ('now', 'alerts')
        recent = None
        for candidate in paths:
            hit = cache.get((host, candidate, args))
            if hit and hit[0] > now and hit[1] == bucket:
                if not live:
                    return hit[2]
                recent = {**hit[2], '_until': hit[0]}
                if not _QW_MANUAL.get() or now - (hit[0] - ttl) < 20:
                    return recent
        ck = (host, path, args)
        retry_at, count, status = failures.get(ck, (0, 0, ''))
        if path in ('forecast:daily3', 'forecast:daily7'):
            # Both lengths hit the same endpoint. A 3-day fallback must not
            # bypass a Retry-After received on the 7-day request (or vice versa).
            other = 'forecast:daily3' if path == 'forecast:daily7' else 'forecast:daily7'
            until, _, code = failures.get((host, other, args), (0, 0, ''))
            if code in ('429', '503') and now < until:
                raise _QWDeferred('daily forecast cooling down')
        # A manual retry (rate-limited to 20s) can recover transient forecast
        # network errors or a lookup after credentials are repaired, while
        # preserving geocoding timeout backoff and HTTP rate/permission limits.
        retry_manual = _QW_MANUAL.get() and (
            (field != 'location' and status == '')
            or (field == 'location' and status in ('401', '403'))
        )
        if now < retry_at and not retry_manual:
            if recent:
                return recent
            if field == 'location' and status in ('204', '404'):
                raise RuntimeError('city not found')
            raise _QWDeferred('weather component cooling down')
        try:
            # A manual refresh of valid data may use spare calls only.
            # The cache object changes on credential edits. A later request must
            # never join a request authenticated before that edit.
            pending = _shared_weather_request(
                self.qw_inflight, (id(cache), ck, bool(recent)),
                lambda: self._request_qw(session, host, key, path, params, optional=bool(recent)))
            if field in ('hourly', 'indexes', 'alerts') or path == '/v7/indices/1d':
                # Leave room for the valid main observation even when an
                # optional service stops responding.
                data = await asyncio.wait_for(pending, timeout=QW_OPTIONAL_TIMEOUT)
            elif field in ('location', 'now', 'daily'):
                # Let the component record its retry time before the outer
                # forecast deadline cancels outstanding work.
                data = await asyncio.wait_for(pending, timeout=QW_PRIMARY_TIMEOUT * 0.9)
            else:
                data = await pending
            if field == 'location':
                places = data.get(field)
                if not places:
                    raise _QWError(204)
                if (not isinstance(places, list) or not isinstance(places[0], dict)
                        or not places[0].get('id') or not _city_point(places[0])):
                    raise ValueError('invalid weather location')
            elif field in ('alerts', 'indexes') or path == '/v7/indices/1d':
                rows = data.get(field)
                if not isinstance(rows, list):
                    raise ValueError('missing weather list')
                if field == 'indexes':
                    # A malformed optional index must not poison the forecast.
                    rows = [r for r in rows if isinstance(r, dict) and (v := _finite_float(r.get('aqi'))) is not None and v >= 0]
                    data = dict(data, indexes=rows)
                if field == 'alerts' and rows and not _clean_alerts(rows):
                    raise ValueError('unreadable weather alerts')
                if path == '/v7/indices/1d' and any(
                        not isinstance(row, dict) or (row.get('date') and row['date'] != bucket.isoformat())
                        for row in rows):
                    raise ValueError('invalid weather indices date')
            elif field == 'daily':
                # Around midnight the provider may still return yesterday as
                # row one. Use the remaining days, then refill the missing tail.
                days = [d for d in data['daily'] if d['fxDate'] >= bucket.isoformat()]
                if not days or days[0]['fxDate'] != bucket.isoformat():
                    raise ValueError('daily forecast missing today')
                if len(days) < _QW_V1_FORECASTS[path][1]['days']:
                    ttl = WEATHER_TTL
                data = {'daily': days}
            elif field != 'point' and not data.get(field):
                raise ValueError('empty weather component')
        except _QWBudget:
            # No upstream failure. Do not extend today's cutoff into tomorrow.
            if recent:
                return recent
            raise
        except Exception as exc:
            if field == 'point' and getattr(exc, 'status', '') not in ('429', '503'):
                raise  # caller handles ordinary transient errors
            delay = _qw_retry_delay(path, count + 1, exc)
            if len(failures) >= 96 and ck not in failures:
                failures.pop(next(iter(failures)))
            status = getattr(exc, 'status', '')
            failures[ck] = (time.monotonic() + delay, count + 1, status)
            if field == 'location' and status in ('204', '404'):
                # Missing stored IDs can still fall through to a lookup by name.
                raise RuntimeError('city not found') from exc
            if recent and recent['_until'] > time.monotonic():
                return recent
            if delay:
                raise _QWDeferred('weather component unavailable') from exc
            raise
        failures.pop(ck, None)
        if live:
            data = {**data, '_at': int(time.time())}
        if field == 'hourly':
            data = {**data, '_hourly_at': int(time.time())}
        if ttl:
            if len(cache) >= 96 and ck not in cache:
                cache.pop(next(iter(cache)))
            until = time.monotonic() + ttl
            cache[ck] = (until, bucket, data)
            if live:
                # The other components can finish seconds later. The first
                # reader must observe the same deadline as every cache hit.
                return {**data, '_until': until}
        return data

    async def _request_qw(self, session, host, key, path, params, *, optional=False):
        await qweather_jwt_fast()
        hdrs, used_jwt = qweather_headers(key)  # 2026-11-30 Claude：配了 JWT 就用 JWT
        if not hdrs:
            raise ConnectionError('weather credentials missing')
        forecast = path in _QW_V1_FORECASTS
        endpoint = path
        if forecast:
            endpoint, params = _qw_v1_target(path, params or {}, self.locs_by_id)
        core_path = path in ('/geo/v2/city/lookup', 'forecast:current', 'forecast:daily3')
        for attempt in (0, 1):
            if path != '/v7/ocean/tide':  # separately billed, user-opened tide tool
                # Ledger keys must not contain coordinates.
                await _qw_reserve(endpoint.rsplit('/', 2)[0] if forecast else path, optional=optional)
            async with session.get(f'https://{host}{endpoint}', params=params or {}, headers=hdrs,
                                   timeout=aiohttp.ClientTimeout(total=10, sock_connect=5), allow_redirects=False) as r:
                if used_jwt and attempt == 0 and r.status in (401, 403):
                    if r.status == 401 or (core_path and bool(key)):
                        qweather_jwt_rejected()
                    if not key:
                        raise _QWError(r.status, getattr(r, 'headers', {}).get('Retry-After'))
                    hdrs, used_jwt = {'X-QW-Api-Key': key}, False
                    continue
                if r.status != 200:
                    raise _QWError(r.status, getattr(r, 'headers', {}).get('Retry-After'))
                raw = await _read_bounded(r.content, 512 * 1024)
                if len(raw) > 512 * 1024:
                    raise ConnectionError('weather body too large')
                data = json.loads(raw.decode('utf-8'))
                code_s = str(data.get('code')) if isinstance(data, dict) and 'code' in data else ''
                if used_jwt and attempt == 0 and code_s in ('401', '403'):
                    if code_s == '401' or (core_path and bool(key)):
                        qweather_jwt_rejected()
                    if key:
                        hdrs, used_jwt = {'X-QW-Api-Key': key}, False
                        continue
                if not isinstance(data, dict) or (code_s and code_s != '200'):
                    raise _QWError(code_s or '?')
                return _qw_v1_data(path, data, now=time.time()) if forecast else data
        raise ConnectionError('weather HTTP auth')

    async def _ensure_loc(self, session, host, key, city, loc_id=None):
        wanted_id = (loc_id or '').strip() if isinstance(loc_id, str) else ''
        if not wanted_id:
            wanted_id = str((load_config().get('city_ids') or {}).get(city) or '').strip()
        selected_om = wanted_id if wanted_id.startswith('OM') and wanted_id[2:].isdigit() else ''
        if wanted_id.startswith('OM'):
            wanted_id = ''
        cached = self.locs_by_id.get(wanted_id) if wanted_id else None
        if cached and (str(cached.get('id') or '').startswith('OM') or (cached.get('name') != city and cached.get('query') != city)):
            cached = None
        if cached:
            cached = dict(cached, query=city)
            self._cache_put_loc(city, cached)
        if not cached:
            cand = self.locs.get(city)
            if (cand and cand.get('id') and not str(cand['id']).startswith('OM')
                    and (not selected_om or cand.get('selected_om') == selected_om)
                    and (not wanted_id or cand.get('id') == wanted_id)):
                cached = cand
        if (not cached and self.loc and self.loc.get('query') == city
                and self.loc.get('id') and not str(self.loc['id']).startswith('OM')):
            if ((not wanted_id or self.loc.get('id') == wanted_id)
                    and (not selected_om or self.loc.get('selected_om') == selected_om)):
                cached = self.loc
                self._cache_put_loc(city, cached)
        if not cached and not selected_om and city in weather_cities():
            # The key must still select this exact location. A free provider's
            # coordinates alone cannot serve as a QWeather ID.
            selected = (load_config().get('city_ids') or {}).get(city) or ''
            if selected == wanted_id:
                saved = await asyncio.to_thread(_saved_city_points)
                point = _stored_city_point(saved.get(wanted_id or 'name:' + city))
                if point and point.get('id') and (not wanted_id or point['id'] == wanted_id):
                    cached = dict(point, query=city, name=point.get('name') or city)
                    self._cache_put_loc(city, cached)
        if not cached:
            first = None
            if wanted_id:
                with contextlib.suppress(RuntimeError):
                    geo = await self._get(session, host, key, '/geo/v2/city/lookup', {'location': wanted_id, 'number': 1, 'lang': 'zh'})
                    first = (geo.get('location') or [None])[0]
                    if not isinstance(first, dict) or not first.get('id'):
                        first = None
            if first is None:
                # An exact Open-Meteo selection may have several namesakes.
                query = city
                if selected_om:
                    chosen = await self._om_ensure_loc(session, city, loc_id=selected_om)
                    query = f"{float(chosen['lon']):.2f},{float(chosen['lat']):.2f}"
                geo = await self._get(session, host, key, '/geo/v2/city/lookup', {'location': query, 'number': 1, 'lang': 'zh'})
                first = (geo.get('location') or [None])[0]
            if not isinstance(first, dict) or not first.get('id'):
                raise RuntimeError('city not found')
            resolved_id = str(first['id'])
            if wanted_id and resolved_id != wanted_id:
                # A text lookup after an ID miss can return a different namesake.
                # Leave the selected coordinates intact for the fallback.
                raise RuntimeError('selected city not found')
            cached = {
                'query': city,
                'id': resolved_id,
                'geo_at': int(time.time()),
                'name': str(first.get('name') or city)[:_CITY_NAME_MAX],
                'adm1': str(first.get('adm1') or '')[:_CITY_NAME_MAX],
                'adm2': str(first.get('adm2') or '')[:_CITY_NAME_MAX],
                'country': str(first.get('country') or '')[:30],
                'tz': _clean_geo_tz(first.get('tz')),
                'lat': first.get('lat'),
                'lon': first.get('lon'),
            }
            if selected_om:
                cached['selected_om'] = selected_om
                cached['name'] = city
            self._cache_put_loc(city, cached)
        # City search can evict an ID while its name is still in the name cache.
        self._cache_put_loc_id(cached['id'], cached)
        return cached

    async def _om_get_json(self, session, url: str, params: dict, *, max_bytes: int = 512 * 1024,
                           timeout_s: float = 10, cache_s: int = 0) -> dict:
        """Requests to public weather services never carry QWeather credentials."""
        if session is None:
            raise ConnectionError('weather session unavailable')
        key = (url, tuple(sorted(params.items())))
        def fetch():
            return self._om_download(session, url, params, key, max_bytes, timeout_s, cache_s)

        if cache_s:
            return await _shared_weather_request(self.free_inflight, key, fetch)
        return await fetch()

    async def _om_download(self, session, url, params, key, max_bytes, timeout_s, cache_s):
        now = time.monotonic()
        hit = self.free_cache.get(key) if cache_s else None
        if hit and now < hit[0]:
            return {**hit[1], '_until': hit[0], '_at': hit[2]}
        if now < self.free_cooldown.get(url, 0) or (not _QW_MANUAL.get() and now < self.free_failed.get(key, 0)):
            raise ConnectionError('weather service cooling down')
        headers = {'User-Agent': WEATHER_AGENT}
        if url == MET_FORECAST_URL and hit and hit[3]:
            headers['If-Modified-Since'] = hit[3]
        prx = await _om_local_proxy_async(url)
        routes = (None, prx) if prx else (None,)
        for idx, route in enumerate(routes):
            retry_route = idx + 1 < len(routes)
            try:
                remaining = max(0.1, timeout_s - (time.monotonic() - now))
                limit = min(2.5, remaining) if retry_route else remaining
                kw = {'params': params, 'headers': headers, 'allow_redirects': False,
                      'timeout': aiohttp.ClientTimeout(total=limit, sock_connect=min(4, limit))}
                if route:
                    kw['proxy'] = route
                async with session.get(url, **kw) as r:
                    hdr = getattr(r, 'headers', {})
                    if r.status == 304 and hit:
                        data = hit[1]
                    elif r.status in (200, 203):
                        raw = await _read_bounded(r.content, max_bytes)
                        if len(raw) > max_bytes:
                            raise ConnectionError('weather body too large')
                        data = json.loads(raw.decode('utf-8'))
                        if not isinstance(data, dict) or data.get('error') is True:
                            raise ConnectionError('invalid weather payload')
                    else:
                        if 400 <= r.status < 500:
                            retry_route = False
                        if r.status == 429 or (r.status == 503 and hdr.get('Retry-After')):
                            retry_route = False
                            delay = _weather_retry_seconds(hdr.get('Retry-After'))
                            self.free_cooldown[url] = time.monotonic() + max(300, delay)
                        raise ConnectionError(f'weather HTTP {r.status}')
                if cache_s:
                    # Retain the original validator across 304 responses. Never
                    # check MET again before its server-specified expiry.
                    if url == MET_FORECAST_URL:
                        with contextlib.suppress(TypeError, ValueError, OverflowError, OSError):
                            expiry = parsedate_to_datetime(hdr.get('Expires', '')).timestamp()
                            cache_s = max(cache_s, expiry - time.time())
                    if url == OM_FORECAST_URL and 'daily' in params:
                        local = dt.datetime.now(_weather_zone({'tz': data.get('timezone')}))
                        midnight = (local + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                        cache_s = min(cache_s, max(0, midnight.timestamp() - local.timestamp()))
                    modified = hdr.get('Last-Modified') or (hit[3] if hit else None)
                    if len(self.free_cache) >= 64 and key not in self.free_cache:
                        self.free_cache.pop(next(iter(self.free_cache)))
                    self.free_cache[key] = (time.monotonic() + cache_s, data, int(time.time()), modified)
                    self.free_failed.pop(key, None)
                return data
            except Exception:
                if not retry_route:
                    raise

    def _free_failure(self, url, args):
        # A home card, detail page and voice request may follow in quick
        # succession. Do not extend a cooldown just by reading it.
        key = (url, tuple(sorted(args.items())))
        now = time.monotonic()
        if now < self.free_cooldown.get(url, 0) or now < self.free_failed.get(key, 0):
            return
        if len(self.free_failed) >= 64 and key not in self.free_failed:
            self.free_failed.pop(next(iter(self.free_failed)))
        self.free_failed[key] = now + WEATHER_FALLBACK_TTL
        if url != MET_FORECAST_URL:
            self.free_cache.pop(key, None)

    async def _free_forecast(self, session, loc, *, preview=False, fields=None):
        lat, lon = float(loc['lat']), float(loc['lon'])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError('invalid weather coordinates')
        coords = {'latitude': f'{lat:.4f}', 'longitude': f'{lon:.4f}', 'timezone': 'auto'}
        params = dict(coords, current='temperature_2m')
        if fields is not None:
            params.update(fields)
        elif not preview:
            params.update(
                forecast_days=7, forecast_hours=24,
                current='temperature_2m,relative_humidity_2m,apparent_temperature,is_day,precipitation,weather_code,cloud_cover,surface_pressure,wind_speed_10m,wind_direction_10m,dew_point_2m,visibility',
                hourly='temperature_2m,weather_code,precipitation_probability,wind_speed_10m,wind_direction_10m,is_day',
                daily='weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,uv_index_max,precipitation_sum,wind_speed_10m_max,wind_direction_10m_dominant',
            )
        ll = {'lat': coords['latitude'], 'lon': coords['longitude']}
        sources = (
            ('open_meteo', OM_FORECAST_URL, params, WEATHER_TTL),
            ('met_no', MET_FORECAST_URL, ll, 3600),
            ('seven_timer', CIVIL_FORECAST_URL, dict(ll, product='civil', output='json'), 3600),
        )
        for source, url, args, ttl in sources:
            try:
                raw = await asyncio.wait_for(
                    self._om_get_json(session, url, args, timeout_s=FREE_FORECAST_TIMEOUT, cache_s=ttl),
                    timeout=FREE_FORECAST_TIMEOUT)
                if source != 'open_meteo':
                    model = _model_forecast(source, raw, loc, time.time())
                    model['_cached'] = '_at' in raw
                    # Reprojecting a cached model to the next period is not a
                    # new observation. Keep its original receipt time.
                    if '_at' in raw:
                        model['_at'] = raw['_at']
                    return source, model
                current = raw.get('current') or {}
                temp = _finite_float(current.get('temperature_2m'))
                if temp is None or not -100 <= temp <= 70:
                    raise ValueError('missing current temperature')
                if 'weather_code' in params['current'] and not _om_code_ok(current.get('weather_code')):
                    raise ValueError('missing weather condition')
                if 'daily' in params and 'hourly' in params:
                    _check_free_periods(raw, raw.get('_at', time.time()), days=params['forecast_days'],
                                        daily_codes='weather_code' in params['daily'])
                elif current.get('time'):
                    zone = _weather_zone({'tz': raw.get('timezone') or loc.get('tz')})
                    stamp = _free_datetime(current['time'], raw, zone).timestamp()
                    if not -1800 <= time.time() - stamp <= 7200:
                        raise ValueError('stale current temperature')
                return source, raw
            except Exception as exc:
                self._free_failure(url, args)
                if source == 'seven_timer':
                    raise ConnectionError('no usable public weather forecast') from exc
                LOG.info('weather %s unavailable (%s), trying next provider', source, type(exc).__name__)

    async def _free_air(self, session, lat, lon):
        args = {'latitude': f'{lat:.4f}', 'longitude': f'{lon:.4f}', 'timezone': 'auto',
                'current': 'pm2_5,pm10,nitrogen_dioxide,ozone,sulphur_dioxide,carbon_monoxide'}
        try:
            result = await asyncio.wait_for(
                self._om_get_json(session, OM_AIR_URL, args, timeout_s=FREE_AIR_TIMEOUT, cache_s=3600),
                timeout=FREE_AIR_TIMEOUT)
            current = result.get('current')
            if not isinstance(current, dict) or not any(_finite_float(current.get(k)) is not None
                                                       for k in args['current'].split(',')):
                raise ValueError('missing air quality')
            if current.get('time'):
                zone = _weather_zone({'tz': result.get('timezone')})
                stamp = _free_datetime(current['time'], result, zone).timestamp()
                if not -1800 <= time.time() - stamp <= 10800:
                    raise ValueError('stale air quality')
            return result
        except Exception:
            self._free_failure(OM_AIR_URL, args)
            return None

    def _om_entry_from_raw(self, loc: dict, query_name: str = '') -> tuple[dict, dict] | None:
        lat_f = _finite_float(loc.get('latitude'))
        lon_f = _finite_float(loc.get('longitude'))
        name = str(loc.get('name') or '').strip()[:_CITY_NAME_MAX]
        if not name or lat_f is None or lon_f is None or abs(lat_f) > 90 or abs(lon_f) > 180:
            return None
        raw_id = loc.get('id')
        loc_id = f'OM{raw_id}' if raw_id is not None and str(raw_id).isdigit() else ''
        adm1 = str(loc.get('admin1') or '').strip()[:_CITY_NAME_MAX]
        adm2 = str(loc.get('admin2') or '').strip()[:_CITY_NAME_MAX]
        country = str(loc.get('country') or '').strip()[:30]
        tz_s = _clean_geo_tz(loc.get('timezone'))
        loc_entry = {
            'query': query_name or name,
            'id': loc_id,
            'name': name,
            'adm1': adm1,
            'adm2': adm2,
            'country': country,
            'tz': tz_s,
            'lat': str(lat_f),
            'lon': str(lon_f),
        }
        item = {
            'id': loc_id,
            'name': name,
            'adm2': adm2,
            'adm1': adm1,
            'country': country,
            'tz': tz_s,
            'sub': _format_city_sub(name, adm2, adm1, country),
        }
        return item, loc_entry

    async def _om_search_raw(self, session, query: str, limit: int = 10) -> tuple[list[dict], list[dict]]:
        q = (query or '').strip()[:_CITY_NAME_MAX]
        if not q or session is None:
            return [], []
        results = []
        for cand_q in _om_query_candidates(q):
            data = await self._om_get_json(
                session,
                OM_GEO_URL,
                {'name': cand_q, 'count': 12, 'language': 'zh', 'format': 'json'},
                max_bytes=256 * 1024,
                timeout_s=7,
            )
            raw_res = [r for r in (data.get('results') or []) if isinstance(r, dict) and r.get('name') and _finite_float(r.get('latitude')) is not None and _finite_float(r.get('longitude')) is not None]
            if raw_res:
                results = raw_res
                break
        if not results:
            return [], []
        # Filter out airports/stations unless nothing else matched
        settlements = [r for r in results if str(r.get('feature_code') or '').upper() not in _OM_SKIP_FEATURE_CODES]
        if settlements:
            results = settlements
        has_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in q)
        q_stem = _om_strip_city_suffix(q)

        def _rank_key(r: dict):
            nm = str(r.get('name') or '').strip()
            exact = 1 if (nm == q or nm == q_stem) else 0
            cc = str(r.get('country_code') or '').upper()
            cn_pref = 1 if (has_cjk and cc in ('CN', 'HK', 'MO', 'TW')) else 0
            fc_rank = _OM_SETTLEMENT_RANK.get(str(r.get('feature_code') or '').upper(), 0)
            pop = int(_finite_float(r.get('population')) or 0)
            return (exact, cn_pref, fc_rank, pop)

        results.sort(key=_rank_key, reverse=True)
        seen = set()
        items = []
        entries = []
        for loc in results:
            parsed = self._om_entry_from_raw(loc)
            if parsed is None:
                continue
            item, loc_entry = parsed
            dedup_k = (item['name'], item['adm2'], item['adm1'], item['country'])
            if dedup_k in seen:
                continue
            seen.add(dedup_k)
            if loc_entry['id']:
                self._cache_put_loc_id(loc_entry['id'], loc_entry)
            if loc_entry['name'] not in self.locs and loc_entry['name'] not in weather_cities():
                self._cache_put_loc(loc_entry['name'], loc_entry)
            items.append(item)
            entries.append(loc_entry)
            if len(items) >= limit:
                break
        return items, entries

    async def _om_search_cities(self, session, query: str, limit: int = 10) -> list[dict]:
        items, _ = await asyncio.wait_for(self._om_search_raw(session, query, limit=limit),
                                          timeout=FREE_FORECAST_TIMEOUT)
        return items

    async def _om_ensure_loc(self, session, city: str, loc_id=None) -> dict:
        c = (city or '').strip()[:_CITY_NAME_MAX]
        if not c:
            raise RuntimeError('city not found')
        wanted_id = (loc_id or '').strip() if isinstance(loc_id, str) else ''
        if not wanted_id:
            wanted_id = str((load_config().get('city_ids') or {}).get(c) or '').strip()

        def _has_coords(obj) -> bool:
            return _city_point(obj) is not None

        # Reuse cached location carrying valid coordinates (either OM or QWeather)
        cached = self.locs_by_id.get(wanted_id) if wanted_id else None
        if _has_coords(cached) and (cached.get('name') == c or cached.get('query') == c):
            out_e = dict(cached, query=c)
            self._cache_put_loc(c, out_e)
            return out_e
        cand = self.locs.get(c)
        if _has_coords(cand) and (not wanted_id or cand.get('id') == wanted_id):
            return cand
        if _has_coords(self.loc) and self.loc.get('query') == c:
            if not wanted_id or self.loc.get('id') == wanted_id:
                return self.loc
        selected = (load_config().get('city_ids') or {}).get(c) or ''
        if c in weather_cities() and selected == wanted_id and not wanted_id.startswith('OMCN'):
            saved = await asyncio.to_thread(_saved_city_points)
            point = _city_point(saved.get(wanted_id or 'name:' + c))
            if point:
                entry = dict(point, query=c, name=c, id=wanted_id)
                self._cache_put_loc(c, entry)
                self._cache_put_loc_id(wanted_id, entry)
                return entry

        # Built-in 94 Chinese cities carry verified coordinates: zero-latency direct weather fetch!
        base_c = c if c in _BUILTIN_CITY_COORDS else _om_strip_city_suffix(c)
        if base_c in _BUILTIN_CITY_COORDS and (not wanted_id or wanted_id.startswith('OMCN') or not wanted_id.startswith('OM')):
            lat, lon, tz_s = _BUILTIN_CITY_COORDS[base_c]
            om_id, adm2, adm1 = _BUILTIN_CITY_META.get(base_c, ('', base_c, ''))
            entry = {
                'query': c,
                'id': om_id,
                'name': base_c,
                'adm1': adm1,
                'adm2': adm2,
                'country': '中国',
                'tz': tz_s,
                'lat': str(lat),
                'lon': str(lon),
            }
            self._cache_put_loc(c, entry)
            if om_id:
                self._cache_put_loc_id(om_id, entry)
            return entry

        # Direct Open-Meteo ID lookup (/v1/get?id=...) preserves exact homonymous city after reboot
        if wanted_id.startswith('OM') and wanted_id[2:].isdigit() and session is not None:
            with contextlib.suppress(Exception):
                raw_obj = await self._om_get_json(
                    session,
                    OM_GEO_GET_URL,
                    {'id': wanted_id[2:], 'language': 'zh'},
                    max_bytes=64 * 1024,
                    timeout_s=6,
                )
                parsed = self._om_entry_from_raw(raw_obj, query_name=c)
                if parsed is not None and parsed[1]['id'] == wanted_id:
                    _, entry = parsed
                    self._cache_put_loc(c, entry)
                    self._cache_put_loc_id(entry['id'], entry)
                    return entry

        items, entries = await self._om_search_raw(session, c, limit=10)
        if not entries:
            raise RuntimeError('city not found')
        pick_e = None
        if wanted_id and wanted_id.startswith('OM'):
            pick_e = next((e for e in entries if e.get('id') == wanted_id), None)
            if pick_e is None and wanted_id[2:].isdigit():
                raise RuntimeError('selected city not found')
        if pick_e is None:
            pick_e = next((e for e in entries if e.get('name') == c), entries[0])
        entry = dict(pick_e, query=c)
        self._cache_put_loc(c, entry)
        if entry.get('id'):
            self._cache_put_loc_id(entry['id'], entry)
        return entry

    async def _search_qw(self, session, host, key, query):
        # Search shares authentication and accounting with the forecast. Keep
        # typed queries in memory only. A search limit must not delay home weather.
        cache = self.search_cache
        async with self.search_lock:
            now = time.monotonic()
            hit = cache.get(query)
            if hit and hit[0] > now:
                return hit[1]
            if cache is not self.search_cache or now < self.search_retry_at:
                raise _QWDeferred('city search cooling down')
            path = '/geo/v2/city/lookup'
            args = {'location': query, 'number': 12, 'lang': 'zh'}
            try:
                result = await asyncio.wait_for(
                    self._request_qw(session, host, key, path, args), timeout=QW_PRIMARY_TIMEOUT)
            except _QWError as exc:
                if cache is self.search_cache and (exc.status == '429' or (exc.status == '503' and exc.retry_after)):
                    self.search_retry_at = time.monotonic() + _qw_retry_delay(path, 1, exc)
                raise
            if cache is not self.search_cache:
                raise _QWDeferred('weather settings changed')
            rows = result.get('location')
            if not isinstance(rows, list) or not rows:
                raise _QWError(204)
            if len(cache) >= 12 and query not in cache:
                cache.pop(next(iter(cache)))
            cache[query] = (time.monotonic() + 300, rows[:12])
            return cache[query][1]

    async def search_cities_ex(self, session, query: str) -> tuple[list[dict], str, str]:
        q = (query or '').strip()[:_CITY_NAME_MAX]
        if not q:
            return [], 'builtin', ''
        self._sync_creds()
        host, key = weather_credentials()
        if not host or not (key or await qweather_jwt_fast()):
            if session is None:
                return _builtin_city_search(q), 'builtin', 'unconfigured'
            bi_hits = _builtin_city_search(q, limit=10)
            try:
                om_items = await self._om_search_cities(session, q, limit=10)
                if bi_hits and om_items:
                    # Keep built-in Chinese/pinyin hits ahead of foreign Open-Meteo collisions (e.g. bj/sz/gz/hz)
                    seen_names = {it['name'] for it in bi_hits}
                    merged = list(bi_hits)
                    for it in om_items:
                        if it['name'] not in seen_names or it.get('country') not in ('中国', ''):
                            merged.append(it)
                            seen_names.add(it['name'])
                        if len(merged) >= 10:
                            break
                    return merged, 'open_meteo', ''
                if om_items:
                    return om_items, 'open_meteo', ''
                return (bi_hits, 'builtin', 'fallback') if bi_hits else ([], 'open_meteo', 'not_found')
            except Exception:
                return bi_hits, 'builtin', 'error'
        try:
            matches = await self._search_qw(session, host, key, q)
            seen = set()
            items = []
            for loc in matches:
                if not isinstance(loc, dict) or not loc.get('id') or not _city_point(loc):
                    continue
                loc_id = str(loc['id']).strip()[:32]
                name = str(loc.get('name') or '').strip()[:_CITY_NAME_MAX]
                adm2 = str(loc.get('adm2') or '').strip()[:_CITY_NAME_MAX]
                adm1 = str(loc.get('adm1') or '').strip()[:_CITY_NAME_MAX]
                country = str(loc.get('country') or '').strip()[:30]
                dedup_k = (name, adm2, adm1, country)
                if not name or not loc_id or dedup_k in seen:
                    continue
                seen.add(dedup_k)
                loc_entry = {
                    'query': name,
                    'id': loc_id,
                    'geo_at': int(time.time()),
                    'name': name,
                    'adm1': adm1,
                    'adm2': adm2,
                    'country': country,
                    'tz': _clean_geo_tz(loc.get('tz')),
                    'lat': loc.get('lat'),
                    'lon': loc.get('lon'),
                }
                self._cache_put_loc_id(loc_id, loc_entry)
                if name not in self.locs and name not in weather_cities():
                    self._cache_put_loc(name, loc_entry)
                items.append({
                    'id': loc_id,
                    'name': name,
                    'adm2': adm2,
                    'adm1': adm1,
                    'country': country,
                    'tz': loc_entry['tz'],
                    'sub': _format_city_sub(name, adm2, adm1, country),
                })
                if len(items) >= 10:
                    break
            if items:
                return items, 'qweather', ''
        except _QWError as exc:
            if exc.status in ('404', '204'):
                hits = _builtin_city_search(q)
                return (hits, 'builtin', 'fallback') if hits else ([], 'qweather', 'not_found')
        except Exception:
            pass
        if session is not None:
            with contextlib.suppress(Exception):
                om_items = await self._om_search_cities(session, q, limit=10)
                if om_items:
                    return om_items, 'open_meteo', 'fallback'
        return _builtin_city_search(q), 'builtin', 'error'

    async def search_cities(self, session, query: str) -> list[dict]:
        items, _, _ = await self.search_cities_ex(session, query)
        return items

    @staticmethod
    def _summary_ttl(base, now):
        # Reusing a 14-minute observation must not buy it another 15 minutes.
        ttl = WEATHER_FALLBACK_TTL if base.pop('_fallback', False) or base.get('source') == 'open_meteo_fallback' else WEATHER_TTL
        deadline = base.pop('_until', None)
        if base.get('source') in ('qweather', 'open_meteo', 'open_meteo_fallback', 'met_no', 'seven_timer'):
            # Rebuild the day-dependent fields at the city's midnight. Keep the
            # original deadlines of observations and alerts, including on DST days.
            local = dt.datetime.now(_weather_zone(base))
            midnight = (local + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            ttl = min(ttl, max(0, midnight.timestamp() - local.timestamp()))
        return ttl if deadline is None else min(ttl, max(0, deadline - now))

    async def get_with_seq(self, session, force=False):
        if self.starting:
            return _WEATHER_STARTING, -1  # separate memo key from an actual failure (0)
        self._sync_creds()
        now = time.monotonic()
        city = get_config_city()
        same_city = bool(self.loc and self.loc.get('query') == city)
        failed_same = self.failed_city == city
        allow_force = bool(force and (self.last_force == 0.0 or now - self.last_force >= 20.0))
        d, s = self.data, self.seq
        if not allow_force:
            if same_city and d and self.fetched is not None and now - self.fetched < self.ttl:
                return d, s
            if failed_same and self.failed is not None and now - self.failed < WEATHER_RETRY:
                return (d, s) if (d and same_city) else (_WEATHER_UNAVAILABLE, 0)
        async with self.lock:
            self._sync_creds()
            now = time.monotonic()
            city = load_config()['city']
            same_city = bool(self.loc and self.loc.get('query') == city)
            failed_same = self.failed_city == city
            allow_force = bool(force and (self.last_force == 0.0 or now - self.last_force >= 20.0))
            if not allow_force:
                if same_city and self.data and self.fetched is not None and now - self.fetched < self.ttl:
                    return self.data, self.seq
                if failed_same and self.failed is not None and now - self.failed < WEATHER_RETRY:
                    return (self.data, self.seq) if (self.data and same_city) else (_WEATHER_UNAVAILABLE, 0)
            else:
                self.last_force = now
            sig_before = self.cred_sig
            key = self._request_key(city)
            try:
                token = _QW_HOME.set(city == get_config_city())
                manual = _QW_MANUAL.set(allow_force)
                try:
                    fetched_data = await self._fetch(session, city=city)
                finally:
                    _QW_MANUAL.reset(manual)
                    _QW_HOME.reset(token)
                self._sync_creds()
                if self._request_key(city) != key or get_config_city() != city:
                    self.loc = None
                    return _WEATHER_UNAVAILABLE, 0
                self.data = fetched_data
                self.fetched = time.monotonic() if self._same_effective_creds(sig_before, self.cred_sig) else None
                self.ttl = self._summary_ttl(self.data, time.monotonic())
                self.failed = None
                self.failed_city = None
                self.seq += 1
                base_u = (self.data or {}).get('updated') or 0
                home_slot = (self.detail_map or {}).get(city)
                if isinstance(home_slot, dict) and home_slot.get('data') and (
                        (home_slot['data'].get('updated') or 0) < base_u
                        or home_slot['data'].get('source') != self.data.get('source')):
                    home_slot['fetched'] = None
            except Exception as exc:
                self._sync_creds()
                if self._request_key(city) != key or get_config_city() != city:
                    return _WEATHER_UNAVAILABLE, 0
                self.failed = time.monotonic()
                self.failed_city = city
                LOG.warning('weather refresh failed: %s', type(exc).__name__)
            return (self.data, self.seq) if (self.data and self.loc and self.loc.get('query') == city) else (_WEATHER_UNAVAILABLE, 0)

    async def get(self, session):
        d, _ = await self.get_with_seq(session)
        return d

    def _slot(self, city):
        slot = self.detail_map.get(city)
        if slot is None:
            if len(self.detail_map) >= 12:
                home_c = get_config_city()
                pinned = set(weather_cities())
                pinned.add(home_c)
                # Prefer evicting voice-only cities first; never evict home_city or locked slots
                order = [k for k in self.detail_map if k not in pinned] + [k for k in self.detail_map if k in pinned and k != home_c]
                for k in order:
                    lk = self.lock if k == home_c else self.detail_locks.get(k)
                    if lk is None or not lk.locked():
                        self.detail_map.pop(k, None)
                        self.detail_locks.pop(k, None)
                        if len(self.detail_map) < 12:
                            break
            slot = {'data': None, 'fetched': None, 'failed': None, 'seq': 0, 'last_force': 0.0}
            self.detail_map[city] = slot
        return slot

    def _latest_alerts(self, city, old):
        # A failed forecast must not discard a concurrent warning or undo
        # an explicit all-clear. Only use a result for the exact same point.
        now = time.time()
        host, _ = weather_credentials()
        point = _city_point(self.locs.get(city))
        if host and point:
            path = f"/weatheralert/v1/current/{point['lat']:.2f}/{point['lon']:.2f}"
            hit = self.components.get((host, path, ()))
            if hit:
                raw = hit[2]
                stamp = raw.get('_at', 0)
                if stamp >= (old.get('alerts_at') or 0) and 0 <= now - stamp <= ALERT_KEEP:
                    return _clean_alerts(raw['alerts'], as_of=now), stamp
        live = _live_alerts(old, now)
        return live, int(old.get('alerts_at') or 0) if live else 0

    async def get_detail_with_seq(self, session, force=False, city=None):
        if self.starting:
            return _WEATHER_STARTING, -1
        self._sync_creds()
        home_city = get_config_city()
        target = (city or home_city).strip() or home_city
        is_home = (target == home_city)
        now = time.monotonic()
        slot = self._slot(target)
        lf = self.last_force if is_home else slot['last_force']
        allow_force = bool(force and (lf == 0.0 or now - lf >= 20.0))
        if not allow_force:
            if slot['data'] and slot['fetched'] is not None and now - slot['fetched'] < slot.get('ttl', WEATHER_TTL):
                return slot['data'], slot['seq']
            if slot['failed'] is not None and now - slot['failed'] < WEATHER_RETRY:
                return (slot['data'], slot['seq']) if slot['data'] else (_WEATHER_UNAVAILABLE, 0)
        lk = self.lock if is_home else self.detail_locks.setdefault(target, asyncio.Lock())
        requested = self._request_key(target)
        async with lk:
            self._sync_creds()
            if requested != self._request_key(target) or is_home != (target == get_config_city()):
                return _WEATHER_UNAVAILABLE, 0
            now = time.monotonic()
            slot = self._slot(target)
            lf = self.last_force if is_home else slot['last_force']
            allow_force = bool(force and (lf == 0.0 or now - lf >= 20.0))
            if not allow_force:
                if slot['data'] and slot['fetched'] is not None and now - slot['fetched'] < slot.get('ttl', WEATHER_TTL):
                    return slot['data'], slot['seq']
                if slot['failed'] is not None and now - slot['failed'] < WEATHER_RETRY:
                    return (slot['data'], slot['seq']) if slot['data'] else (_WEATHER_UNAVAILABLE, 0)
                if self._cold_backoff(get_config_city(), now) and (is_home or not slot['data']):
                    return _WEATHER_UNAVAILABLE, 0
            else:
                slot['last_force'] = now
                if is_home:
                    self.last_force = now
            sig_before = self.cred_sig
            key = self._request_key(target)
            try:
                token = _QW_HOME.set(is_home)
                manual = _QW_MANUAL.set(allow_force)
                try:
                    base, det = await self._fetch_detail(session, city=target)
                finally:
                    _QW_MANUAL.reset(manual)
                    _QW_HOME.reset(token)
                self._sync_creds()
                if (self._request_key(target) != key or self.detail_map.get(target) is not slot
                        or is_home != (target == get_config_city())):
                    return _WEATHER_UNAVAILABLE, 0
                h24_missing = not det.get('hourly')
                if h24_missing:
                    # 2026-12-03 Claude：逐小时预报这次没取到：先沿用上次的，5 分钟后再取（原来空着缓存 15 分钟）
                    det['hourly'], det['hourly_at'] = _carry_hourly(slot['data'], time.time())
                missed = det.pop('_missed', None) or ()
                if missed:
                    # 2026-12-23 Claude r108：预警、生活指数这次没取到：先沿用上次的（预警要还没过期），5 分钟后再取
                    old_det = slot['data'] or {}
                    if 'alerts' in missed:
                        det['alerts'], det['alerts_at'] = self._latest_alerts(target, old_det)
                    if 'indices' in missed and [d.get('date') for d in (old_det.get('daily') or [])[:1]] == [d.get('date') for d in (det.get('daily') or [])[:1]]:
                        det['indices'] = old_det.get('indices') or []
                t_mono = time.monotonic()
                base_ttl = self._summary_ttl(base, t_mono)
                slot['base'] = base
                slot['data'] = det
                slot['fetched'] = t_mono if self._same_effective_creds(sig_before, self.cred_sig) else None
                slot['ttl'] = min(
                    WEATHER_H24_RETRY if h24_missing or missed else WEATHER_TTL,
                    WEATHER_FALLBACK_TTL if det.get('source') == 'open_meteo_fallback' else WEATHER_TTL,
                    base_ttl, max(0, det.pop('_alerts_until', t_mono + WEATHER_TTL) - t_mono),
                )
                slot['failed'] = None
                self.detail_seq += 1
                slot['seq'] = self.detail_seq
                if is_home and load_config()['city'] == target:
                    same_c = self._same_effective_creds(sig_before, self.cred_sig)
                    self.loc = self.locs.get(target)
                    self.data = base
                    self.fetched = t_mono if same_c else None
                    self.ttl = base_ttl
                    self.failed = None
                    self.failed_city = None
                    self.seq += 1
                    self.detail = det
                    self.detail_fetched = t_mono if same_c else None
                    self.detail_failed = None
                elif target in weather_cities()[1:] and det.get('now'):
                    self.previews[target] = {'temp': det['now']['temp'], 'updated': det['updated']}
                    age = max(0, time.time() - det['updated'])
                    self.preview_due[target] = t_mono + max(0, QW_PREVIEW_TTL - age)
            except Exception as exc:
                self._sync_creds()
                if (self._request_key(target) != key or self.detail_map.get(target) is not slot
                        or is_home != (target == get_config_city())):
                    return _WEATHER_UNAVAILABLE, 0
                slot['failed'] = time.monotonic()
                previous = slot.get('data')
                if previous:
                    alerts, stamp = self._latest_alerts(target, previous)
                    if (alerts, stamp) != (previous.get('alerts'), previous.get('alerts_at')):
                        self.detail_seq += 1
                        slot['data'] = dict(previous, alerts=alerts, alerts_at=stamp)
                        slot['seq'] = self.detail_seq
                        if is_home:
                            self.detail = slot['data']
                            self.seq += 1
                if is_home and load_config()['city'] == target:
                    self.detail_failed = slot['failed']
                    if not self.data:
                        self.failed = slot['failed']
                        self.failed_city = target
                LOG.warning('weather detail refresh failed (%s): %s', target, type(exc).__name__)
            return (slot['data'], slot['seq']) if slot['data'] else (_WEATHER_UNAVAILABLE, 0)

    async def _fetch_open_meteo(self, session, city=None, *, fallback: bool = False):
        city = (city or get_config_city()).strip()
        base, _ = await self._fetch_detail_open_meteo(session, city=city, fallback=fallback)
        self.loc = self.locs.get(city)
        return base

    async def _fetch_detail_open_meteo(self, session, city=None, *, fallback: bool = False):
        target = (city or get_config_city()).strip()
        loc = await asyncio.wait_for(self._om_ensure_loc(session, target), timeout=FREE_FORECAST_TIMEOUT)
        lat, lon = float(loc['lat']), float(loc['lon'])
        forecast, air_r = await asyncio.gather(
            self._free_forecast(session, loc), self._free_air(session, lat, lon),
            return_exceptions=True,
        )
        if isinstance(forecast, BaseException):
            raise forecast
        provider, fc_r = forecast
        tz_s = _clean_geo_tz(fc_r.get('timezone')) or loc.get('tz', '')
        if tz_s and not loc.get('tz'):
            loc = dict(loc, tz=tz_s)
        self._cache_put_loc(target, loc)
        if loc.get('id'):
            self._cache_put_loc_id(loc['id'], loc)
        city_zi = None
        if tz_s:
            with contextlib.suppress(Exception):
                city_zi = ZoneInfo(tz_s)
        if city_zi is None:
            off_s = _finite_float(fc_r.get('utc_offset_seconds'))
            if off_s is not None and -50400 <= off_s <= 50400:
                city_zi = dt.timezone(dt.timedelta(seconds=int(off_s)))

        cur = fc_r.get('current') or {}
        if not isinstance(cur, dict) or _finite_float(cur.get('temperature_2m')) is None:
            raise ConnectionError('open-meteo missing current')
        is_day = True if cur.get('is_day') is None else bool(cur.get('is_day'))
        now_txt, now_ic = _om_wmo_info(cur.get('weather_code'), is_day=is_day)
        now_w_dir, now_w_sc = _om_wind_pair(cur.get('wind_direction_10m'), cur.get('wind_speed_10m'), cur.get('wind_class'))
        vis_f = _wx_metric(cur.get('visibility'))
        vis_s = ''
        if vis_f is not None:
            v_km = max(0.0, vis_f / 1000.0)
            vis_s = f'{v_km:.1f}' if v_km < 10.0 else str(int(round(v_km)))

        # Ignore malformed optional columns without throwing away validated
        # temperatures, dates and conditions or switching to another provider.
        def columns(name):
            return {key: values for key, values in fc_r[name].items() if isinstance(values, list)}

        d_obj = columns('daily')
        d_dates = d_obj.get('time') or []
        d_codes = d_obj.get('weather_code') or []
        d_max = d_obj.get('temperature_2m_max') or []
        d_min = d_obj.get('temperature_2m_min') or []
        d_rise = d_obj.get('sunrise') or []
        d_set = d_obj.get('sunset') or []
        d_uv = d_obj.get('uv_index_max') or []
        d_pr = d_obj.get('precipitation_sum') or []
        d_ws = d_obj.get('wind_speed_10m_max') or []
        d_wd = d_obj.get('wind_direction_10m_dominant') or []
        d_class = d_obj.get('wind_class') or []
        daily7 = []
        for i in range(min(7, len(d_dates))):
            pm = _wx_metric(d_pr[i]) if i < len(d_pr) else None
            cd = d_codes[i] if i < len(d_codes) else None
            dt_txt, dt_ic = _om_wmo_info(cd, is_day=True, precip_mm=pm, is_daily=True)
            nt_txt, nt_ic = _om_wmo_info(cd, is_day=False, precip_mm=pm, is_daily=True)
            wd_s, ws_s = _om_wind_pair(d_wd[i] if i < len(d_wd) else None, d_ws[i] if i < len(d_ws) else None,
                                       d_class[i] if i < len(d_class) else 0)
            daily7.append({
                'date': str(d_dates[i])[:12],
                'max': _om_num_str(d_max[i] if i < len(d_max) else None, 0, 5),
                'min': _om_num_str(d_min[i] if i < len(d_min) else None, 0, 5),
                'text': dt_txt[:14],
                'icon': dt_ic,
                'text_night': nt_txt[:14],
                'icon_night': nt_ic,
                'sunrise': _om_hhmm(d_rise[i] if i < len(d_rise) else ''),
                'sunset': _om_hhmm(d_set[i] if i < len(d_set) else ''),
                'moonrise': '',
                'moonset': '',
                'moon_phase': '',
                'uv': _om_num_str(_wx_metric(d_uv[i]) if i < len(d_uv) else None, 0, 4),
                'humidity': _om_num_str(_wx_metric(cur.get('relative_humidity_2m'), 100), 0, 4) if i == 0 else '',
                'vis': vis_s if i == 0 else '',
                'precip': _om_num_str(pm, 1, 6),
                'wind_dir': wd_s,
                'wind_scale': ws_s,
                'wind_dir_night': wd_s,
                'wind_scale_night': ws_s,
            })

        h_obj = columns('hourly')
        h_times = h_obj.get('time') or []
        h_temps = h_obj.get('temperature_2m') or []
        h_codes = h_obj.get('weather_code') or []
        h_pops = h_obj.get('precipitation_probability') or []
        h_ws = h_obj.get('wind_speed_10m') or []
        h_wd = h_obj.get('wind_direction_10m') or []
        h_class = h_obj.get('wind_class') or []
        h_day = h_obj.get('is_day') or []
        cur_hour_key = str(cur.get('time') or '')[:13]
        start_i = 0
        if len(h_times) > 24 and cur_hour_key:
            for idx_h, ht in enumerate(h_times):
                if str(ht)[:13] >= cur_hour_key:
                    start_i = idx_h
                    break
        hourly = []
        for i in range(start_i, min(len(h_times), start_i + 24)):
            fxt = str(h_times[i] or '')
            parsed_dt = _free_datetime(fxt, fc_r, city_zi or _weather_zone(loc))
            hm = parsed_dt.strftime('%H:%M')
            h_is_day = bool(h_day[i]) if i < len(h_day) and h_day[i] is not None else (6 <= int(hm[:2] or '12') < 19)
            htxt, hic = _om_wmo_info(h_codes[i] if i < len(h_codes) else None, is_day=h_is_day)
            hw_dir, hw_sc = _om_wind_pair(h_wd[i] if i < len(h_wd) else None, h_ws[i] if i < len(h_ws) else None,
                                         h_class[i] if i < len(h_class) else 0)
            item_h = {
                'time': hm or fxt[:5],
                'temp': _om_num_str(h_temps[i] if i < len(h_temps) else None, 0, 5),
                'icon': hic,
                'text': htxt[:12],
                'pop': _om_num_str(_wx_metric(h_pops[i], 100) if i < len(h_pops) else None, 0, 4),
                'interval': fc_r.get('interval', 3600),
                'wind_dir': hw_dir,
                'wind_scale': hw_sc,
            }
            item_h['ts'] = int(parsed_dt.timestamp())
            hourly.append(item_h)

        air_cur = (air_r.get('current') if isinstance(air_r, dict) else None) if not isinstance(air_r, Exception) else None
        air_short, air_detail = _om_air_from_current(air_cur)
        indices = _om_build_indices(
            cur.get('temperature_2m'),
            d_max[0] if d_max else None,
            d_min[0] if d_min else None,
            cur.get('relative_humidity_2m'),
            now_w_sc,
            d_uv[0] if d_uv else None,
            d_pr[0] if d_pr else None,
            (air_short or {}).get('aqi'),
        )
        ts = fc_r.get('_at', int(time.time()))
        src_tag = 'open_meteo_fallback' if fallback and provider == 'open_meteo' else provider
        if provider != 'open_meteo':
            # No UV, precipitation or observation data in the backup model.
            indices = [x for x in indices if x['type'] == '3']
        obs_hm = _om_hhmm(cur.get('time'))
        base = {
            'ok': True,
            'source': src_tag,
            'city': loc['name'],
            'cities': weather_cities(),
            'tz': tz_s,
            'updated': ts,
            'now': {
                'temp': _om_num_str(cur.get('temperature_2m'), 0, 4),
                'feels': _om_num_str(cur.get('apparent_temperature'), 0, 4),
                'text': now_txt[:12],
                'icon': now_ic,
                'humidity': _om_num_str(_wx_metric(cur.get('relative_humidity_2m'), 100), 0, 4),
                'wind_dir': now_w_dir,
                'wind_scale': now_w_sc,
            },
            'daily': [
                {
                    'date': d['date'], 'max': d['max'][:4], 'min': d['min'][:4],
                    'text': d['text'][:12], 'icon': d['icon'],
                    'text_night': d['text_night'][:12], 'icon_night': d['icon_night'],
                    'sunrise': d['sunrise'], 'sunset': d['sunset'],
                } for d in daily7[:3]
            ],
            'air': air_short,
        }
        det = {
            'ok': True,
            'source': src_tag,
            'city': loc['name'],
            'cities': weather_cities(),
            'adm1': loc.get('adm1', ''),
            'adm2': loc.get('adm2', ''),
            'lat': f'{lat:.2f}',
            'lon': f'{lon:.2f}',
            'tz': tz_s,
            'updated': ts,
            'obs_hm': obs_hm,
            'now': {
                'temp': _om_num_str(cur.get('temperature_2m'), 0, 5),
                'feels': _om_num_str(cur.get('apparent_temperature'), 0, 5),
                'text': now_txt[:14],
                'icon': now_ic,
                'humidity': _om_num_str(_wx_metric(cur.get('relative_humidity_2m'), 100), 0, 4),
                'wind_dir': now_w_dir,
                'wind_scale': now_w_sc,
                'wind_speed': _om_num_str(_wx_metric(cur.get('wind_speed_10m')), 0, 6),
                'pressure': _om_num_str(_wx_metric(cur.get('surface_pressure')), 0, 6),
                'vis': vis_s,
                'precip': _om_num_str(_wx_metric(cur.get('precipitation')), 1, 6),
                'cloud': _om_num_str(_wx_metric(cur.get('cloud_cover'), 100), 0, 4),
                'dew': _om_num_str(cur.get('dew_point_2m'), 0, 5),
            },
            'hourly': hourly,
            'hourly_at': ts if hourly else 0,
            'daily': daily7,
            'air': air_detail,
            'indices': indices,
            'alerts': [],          # Open-Meteo 没有官方预警
            'alerts_at': 0,
        }
        if '_until' in fc_r:
            base['_until'] = fc_r['_until']
        if provider != 'open_meteo':
            base['model_at'] = det['model_at'] = fc_r['model_at']
            base['obs_hm'] = obs_hm
            if provider == 'seven_timer':
                det['now']['cloud_range'] = cur.get('cloud_range', '')
        if fallback:
            base['_fallback'] = True
            det['_missed'] = ['alerts']
        return base, det

    async def _fetch(self, session, city=None):
        host, key = weather_credentials()
        has_jwt = await qweather_jwt_fast()
        jwt_cfg = bool(has_jwt) or _qw_jwt_configured()
        if not host or (not key and not has_jwt):
            if session is not None:
                return await self._fetch_open_meteo(session, city=city, fallback=bool(host and jwt_cfg))
            raise RuntimeError('weather not configured')
        try:
            return await asyncio.wait_for(self._fetch_qweather(session, host, key, city=city),
                                          timeout=QW_PRIMARY_TIMEOUT)
        except Exception as exc:
            if session is not None:
                LOG.warning('qweather summary failed (%s), trying public forecasts', type(exc).__name__)
                return await self._fetch_open_meteo(session, city=city, fallback=True)
            raise

    async def _fetch_qweather(self, session, host, key, city=None):
        city = (city or get_config_city()).strip()
        loc = await self._ensure_loc(session, host, key, city)
        async def _safe_air_v1():
            with contextlib.suppress(Exception):
                lat, lon = float(loc['lat']), float(loc['lon'])
                return await self._get(session, host, key, f'/airquality/v1/current/{lat:.2f}/{lon:.2f}')
            return None

        async def _days():
            # The summary uses the first three days. The detail page and the
            # background refresh reuse the very same seven-day response.
            try:
                return await self._get(session, host, key, 'forecast:daily7', {'location': loc['id']})
            except ConnectionError:
                return await self._get(session, host, key, 'forecast:daily3', {'location': loc['id']})

        now_r, d3_r, aq_v1 = await asyncio.gather(
            self._get(session, host, key, 'forecast:current', {'location': loc['id']}),
            _days(),
            _safe_air_v1(),
        )
        n = now_r.get('now') or {}
        s = lambda v, lim=12: str(v)[:lim] if v is not None else ''
        daily = []
        for d in (d3_r.get('daily') or [])[:3]:
            if isinstance(d, dict):
                daily.append({'date': s(d.get('fxDate')), 'max': s(d.get('tempMax'), 4), 'min': s(d.get('tempMin'), 4),
                              'text': s(d.get('textDay')), 'icon': s(d.get('iconDay'), 4),
                              'text_night': s(d.get('textNight')), 'icon_night': s(d.get('iconNight'), 4),
                              # 2026-11-12 Claude: sunrise / sunset for the home page's sun path (light theme)
                              'sunrise': s(d.get('sunrise'), 5), 'sunset': s(d.get('sunset'), 5)})
        air = None
        if isinstance(aq_v1, dict):
            idx = [i for i in (aq_v1.get('indexes') or []) if isinstance(i, dict)]
            pick = next((i for i in idx if i.get('code') == 'cn-mee'), idx[0] if idx else None)
            if pick and pick.get('aqi') is not None:
                air = {'aqi': s(pick.get('aqiDisplay') or pick.get('aqi'), 5), 'category': s(pick.get('category'), 8)}
        self.loc = loc
        return {'ok': True, 'source': 'qweather', 'city': loc['name'], 'tz': loc.get('tz', ''), 'cities': weather_cities(),
                'updated': now_r.get('_at', int(time.time())), '_until': now_r.get('_until'),
                'now': {'temp': s(n.get('temp'), 4), 'feels': s(n.get('feelsLike'), 4), 'text': s(n.get('text')),
                        'icon': s(n.get('icon'), 4), 'humidity': s(n.get('humidity'), 4),
                        'wind_dir': s(n.get('windDir')), 'wind_scale': s(n.get('windScale'), 6)},
                'daily': daily, 'air': air}

    async def _fetch_detail(self, session, city=None):
        host, key = weather_credentials()
        has_jwt = await qweather_jwt_fast()
        jwt_cfg = bool(has_jwt) or _qw_jwt_configured()
        if not host or (not key and not has_jwt):
            if session is not None:
                return await self._fetch_detail_open_meteo(session, city=city, fallback=bool(host and jwt_cfg))
            raise RuntimeError('weather not configured')
        try:
            return await asyncio.wait_for(self._fetch_detail_qweather(session, host, key, city=city),
                                          timeout=QW_PRIMARY_TIMEOUT)
        except Exception as exc:
            if session is not None:
                LOG.warning('qweather detail failed (%s: %s), trying public forecasts', city or get_config_city(), type(exc).__name__)
                return await self._fetch_detail_open_meteo(session, city=city, fallback=True)
            raise

    async def _fetch_detail_qweather(self, session, host, key, city=None):
        city = (city or get_config_city()).strip()
        loc = await self._ensure_loc(session, host, key, city)
        self._cache_put_loc(city, loc)
        s = lambda v, lim=16: str(v)[:lim] if v is not None else ''
        tasks = [
            self._get(session, host, key, 'forecast:current', {'location': loc['id']}),
            self._get(session, host, key, 'forecast:daily7', {'location': loc['id']}),
            self._get(session, host, key, 'forecast:hourly', {'location': loc['id']}),
            self._get(session, host, key, '/v7/indices/1d', {'location': loc['id'], 'type': '1,2,3,5,8,9,15,16'}),
        ]
        has_coord = False
        lat = lon = 0.0
        with contextlib.suppress(Exception):
            lat, lon = float(loc['lat']), float(loc['lon'])
            has_coord = True
        if has_coord:
            tasks.append(self._get(session, host, key, f'/airquality/v1/current/{lat:.2f}/{lon:.2f}'))
            tasks.append(self._get(session, host, key, f'/weatheralert/v1/current/{lat:.2f}/{lon:.2f}'))
        res = await asyncio.gather(*tasks, return_exceptions=True)
        now_r = res[0]
        if isinstance(now_r, Exception) or not isinstance(now_r, dict):
            raise now_r if isinstance(now_r, Exception) else RuntimeError('weather now failed')
        d7_r = res[1] if not isinstance(res[1], Exception) and isinstance(res[1], dict) else None
        if d7_r is None:
            d7_r = await self._get(session, host, key, 'forecast:daily3', {'location': loc['id']})
        h24_r = res[2] if not isinstance(res[2], Exception) and isinstance(res[2], dict) else None
        if not (h24_r or {}).get('hourly') and not isinstance(res[2], (_QWDeferred, _QWBudget)):
            # 2026-12-03 Claude：逐小时预报偶尔一次取不到（12-03 14:00 就空了一次），马上再取一次
            LOG.warning('weather 24h missing (%s): %s, retrying once', city, type(res[2]).__name__)
            try:
                h24_r = await self._get(session, host, key, 'forecast:hourly', {'location': loc['id']})
            except Exception as exc:  # noqa: BLE001
                LOG.warning('weather 24h retry failed (%s): %s', city, type(exc).__name__)
                h24_r = {}
        if not isinstance(h24_r, dict):
            h24_r = {}
        idx_r = res[3] if not isinstance(res[3], Exception) and isinstance(res[3], dict) else {}
        aq_r = res[4] if has_coord and not isinstance(res[4], Exception) and isinstance(res[4], dict) else None
        al_r = res[5] if has_coord and not isinstance(res[5], Exception) and isinstance(res[5], dict) else {}
        missed = [k for k, r in (('indices', res[3]), ('alerts', res[5] if has_coord else {})) if not isinstance(r, dict)]

        n = now_r.get('now') or {}
        daily7 = []
        for d in (d7_r.get('daily') or [])[:7]:
            if isinstance(d, dict):
                daily7.append({
                    'date': s(d.get('fxDate'), 12),
                    'max': s(d.get('tempMax'), 5),
                    'min': s(d.get('tempMin'), 5),
                    'text': s(d.get('textDay'), 14),
                    'icon': s(d.get('iconDay'), 4),
                    'text_night': s(d.get('textNight'), 14),
                    'icon_night': s(d.get('iconNight'), 4),
                    'sunrise': s(d.get('sunrise'), 5),
                    'sunset': s(d.get('sunset'), 5),
                    'moonrise': s(d.get('moonrise'), 5),
                    'moonset': s(d.get('moonset'), 5),
                    'moon_phase': s(d.get('moonPhase'), 12),
                    'uv': s(d.get('uvIndex'), 4),
                    'humidity': s(d.get('humidity'), 4),
                    'vis': s(d.get('vis'), 6),
                    'precip': s(d.get('precip'), 6),
                    'wind_dir': s(d.get('windDirDay'), 10),
                    'wind_scale': s(d.get('windScaleDay'), 8),
                    'wind_dir_night': s(d.get('windDirNight'), 10),
                    'wind_scale_night': s(d.get('windScaleNight'), 8),
                })

        hourly = []
        for h in (h24_r.get('hourly') or [])[:24]:
            if isinstance(h, dict):
                fxt = s(h.get('fxTime'), 32)
                hm_m = re.search(r'T(\d{2}:\d{2})', fxt)
                item_h = {
                    'time': hm_m.group(1) if hm_m else fxt[:5],
                    'temp': s(h.get('temp'), 5),
                    'icon': s(h.get('icon'), 4),
                    'text': s(h.get('text'), 12),
                    'pop': s(h.get('pop'), 4),
                    'wind_dir': s(h.get('windDir'), 10),
                    'wind_scale': s(h.get('windScale'), 8),
                }
                with contextlib.suppress(ValueError, TypeError):
                    if fxt:
                        item_h['ts'] = int(dt.datetime.fromisoformat(fxt.replace('Z', '+00:00')).timestamp())
                hourly.append(item_h)

        air_short = None
        air_detail = None
        if aq_r:
            idx_list = [i for i in (aq_r.get('indexes') or []) if isinstance(i, dict)]
            pick = next((i for i in idx_list if i.get('code') == 'cn-mee'), idx_list[0] if idx_list else None)
            pols = []
            pollutants = aq_r.get('pollutants')
            for p_it in pollutants[:8] if isinstance(pollutants, list) else ():
                if not isinstance(p_it, dict):
                    continue
                code = str(p_it.get('code') or '').lower()
                conc = p_it.get('concentration') if isinstance(p_it.get('concentration'), dict) else {}
                val = _finite_float(conc.get('value'))
                if val is None or val < 0:
                    continue
                v_str = f'{val:.1f}' if code == 'co' else (str(int(round(val))) if abs(val - round(val)) < 0.05 else f'{val:.1f}')
                pols.append({
                    'code': code[:10],
                    'name': _POLLUTANT_LABELS.get(code, s(p_it.get('name'), 10)),
                    'value': v_str,
                    'unit': s(conc.get('unit'), 10),
                })
            if pick and pick.get('aqi') is not None:
                aqi_s = s(pick.get('aqiDisplay') or pick.get('aqi'), 5)
                cat_s = s(pick.get('category'), 8)
                air_short = {'aqi': aqi_s, 'category': cat_s}
                pri = pick.get('primaryPollutant') if isinstance(pick.get('primaryPollutant'), dict) else {}
                pri_code = str(pri.get('code') or '').lower()
                hlth = pick.get('health') if isinstance(pick.get('health'), dict) else {}
                adv = hlth.get('advice') if isinstance(hlth.get('advice'), dict) else {}
                advice = (s(adv.get('generalPopulation'), 80), s(adv.get('sensitivePopulation'), 80))
                adv_txt = ' '.join(dict.fromkeys(x for x in advice if x))
                air_detail = {
                    'aqi': aqi_s,
                    'category': cat_s,
                    'primary': _POLLUTANT_LABELS.get(pri_code, s(pri.get('name'), 12)),
                    'effect': s(hlth.get('effect'), 120),
                    'advice': adv_txt[:160],
                    'pollutants': pols,
                }
        indices = []
        want_order = {'3': 0, '9': 1, '1': 2, '5': 3, '8': 4, '2': 5, '16': 6, '15': 7}
        raw_idx = [x for x in (idx_r.get('daily') or []) if isinstance(x, dict)]
        raw_idx.sort(key=lambda x: want_order.get(str(x.get('type') or ''), 99))
        for x in raw_idx[:8]:
            nm = s(x.get('name'), 12).replace('指数', '')
            indices.append({
                'type': s(x.get('type'), 4),
                'name': nm or s(x.get('name'), 12),
                'category': s(x.get('category'), 12),
                'text': s(x.get('text'), 180),
            })

        alerts = _clean_alerts(al_r.get('alerts'), as_of=time.time())

        ts = int(time.time())
        obs_m = re.search(r'T(\d{2}:\d{2})', s(n.get('obsTime'), 28))
        base = {
            'ok': True,
            'source': 'qweather',
            'city': loc['name'],
            'cities': weather_cities(),
            'tz': loc.get('tz', ''),   # 城市自己的时区：语音按它说「今天」「明天」（多伦多的今天不是北京的今天）
            'updated': ts,
            'now': {
                'temp': s(n.get('temp'), 4),
                'feels': s(n.get('feelsLike'), 4),
                'text': s(n.get('text'), 12),
                'icon': s(n.get('icon'), 4),
                'humidity': s(n.get('humidity'), 4),
                'wind_dir': s(n.get('windDir'), 12),
                'wind_scale': s(n.get('windScale'), 6),
            },
            'daily': [
                {
                    'date': d['date'], 'max': d['max'][:4], 'min': d['min'][:4],
                    'text': d['text'][:12], 'icon': d['icon'],
                    'text_night': d['text_night'][:12], 'icon_night': d['icon_night'],
                    'sunrise': d['sunrise'], 'sunset': d['sunset'],
                } for d in daily7[:3]
            ],
            'air': air_short,
        }
        det = {
            'ok': True,
            'source': 'qweather',
            'city': loc['name'],
            'cities': weather_cities(),
            'adm1': loc.get('adm1', ''),
            'adm2': loc.get('adm2', ''),
            'lat': f"{float(loc['lat']):.2f}" if has_coord else '',
            'lon': f"{float(loc['lon']):.2f}" if has_coord else '',
            'tz': loc.get('tz', ''),
            'updated': ts,
            'obs_hm': obs_m.group(1) if obs_m else '',
            'now': {
                'temp': s(n.get('temp'), 5),
                'feels': s(n.get('feelsLike'), 5),
                'text': s(n.get('text'), 14),
                'icon': s(n.get('icon'), 4),
                'humidity': s(n.get('humidity'), 4),
                'wind_dir': s(n.get('windDir'), 12),
                'wind_scale': s(n.get('windScale'), 8),
                'wind_speed': s(n.get('windSpeed'), 6),
                'pressure': s(n.get('pressure'), 6),
                'vis': s(n.get('vis'), 6),
                'precip': s(n.get('precip'), 6),
                'uv': s(n.get('uvIndex'), 4),
                'cloud': s(n.get('cloud'), 4),
                'dew': s(n.get('dew'), 5),
            },
            'hourly': hourly,
            'hourly_at': h24_r.get('_hourly_at', ts) if hourly else 0,
            'daily': daily7,
            'air': air_detail,
            'indices': indices,
            'alerts': alerts,
            'alerts_at': 0 if 'alerts' in missed else al_r.get('_at', ts),
        }
        base['updated'] = det['updated'] = now_r.get('_at', ts)
        if '_until' in now_r:
            base['_until'] = now_r['_until']
        if '_until' in al_r:
            det['_alerts_until'] = al_r['_until']
        if missed:
            det['_missed'] = missed
        return base, det


# ---- calendar (lunar_python, MIT, vendored in /opt/thinksmart-addons/vendor) ------------
def _short(name):
    return FEST_SHORT.get(name, name)[:3]


_MONTH_CACHE = {}
_TODAY_CACHE = {}
_COMING_CACHE = {}
_CAL_LOCK = threading.Lock()
_HOLIDAYS_EXTRA_CACHE = {'stamp': None, 'days': {}, 'checked_mono': 0.0}


def _holidays_extra():
    now_m = time.monotonic()
    if CONFIG_PATH == _PROD_CONFIG_PATH:
        with _CAL_LOCK:
            if _HOLIDAYS_EXTRA_CACHE['stamp'] is not None and (now_m - _HOLIDAYS_EXTRA_CACHE.get('checked_mono', 0.0)) < 2.0:
                return _HOLIDAYS_EXTRA_CACHE['days']
    p = CONFIG_PATH.with_name('holidays_extra.json')
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
            raise OSError('non-regular')
        stamp = (str(p), st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = ('missing', str(p))
    with _CAL_LOCK:
        _HOLIDAYS_EXTRA_CACHE['checked_mono'] = now_m
        if _HOLIDAYS_EXTRA_CACHE['stamp'] == stamp:
            return _HOLIDAYS_EXTRA_CACHE['days']
    days = {}
    if stamp[0] != 'missing':
        try:
            raw = json.loads(_read_regular_bytes(p, 65536, private=True).decode('utf-8'))
            if isinstance(raw, dict):
                for k, val in (('workdays', True), ('worked', True), ('work', True), ('holidays', False), ('off', False)):
                    items = raw.get(k)
                    if isinstance(items, list):
                        for ds in items:
                            with contextlib.suppress(ValueError):
                                days[dt.date.fromisoformat(str(ds).strip()[:10])] = val
                for k, v in raw.items():
                    if len(k) == 10 and k[4] == '-' and k[7] == '-':
                        with contextlib.suppress(ValueError):
                            d = dt.date.fromisoformat(k)
                            if isinstance(v, bool):
                                days[d] = v
                            elif isinstance(v, str):
                                s = v.strip().lower()
                                if s in ('0', 'work', 'workday', 'true'):
                                    days[d] = True
                                elif s in ('1', 'off', 'holiday', 'false'):
                                    days[d] = False
                            elif isinstance(v, dict) and 'work' in v:
                                days[d] = bool(v['work'])
        except (OSError, ValueError, UnicodeDecodeError):
            days = {}
    with _CAL_LOCK:
        if _HOLIDAYS_EXTRA_CACHE['stamp'] != stamp:
            _MONTH_CACHE.clear()
            _TODAY_CACHE.clear()
            _COMING_CACHE.clear()
        _HOLIDAYS_EXTRA_CACHE['stamp'] = stamp
        _HOLIDAYS_EXTRA_CACHE['days'] = days
        _HOLIDAYS_EXTRA_CACHE['checked_mono'] = now_m
        return days


@functools.lru_cache(maxsize=512)
def _lunar_static_day(y: int, m: int, d: int):
    label, kind, hol, hol_name = '', '', None, None
    if _ORIG_SOLAR is not None:
        s = _ORIG_SOLAR.fromYmd(y, m, d)
        lu = s.getLunar()
        fest = list(lu.getFestivals()) + [f for f in s.getFestivals() if f not in SOLAR_FEST_SKIP]
        jq = lu.getJieQi()
        if fest:
            label, kind = _short(fest[0]), 'fest'
        elif jq:
            label, kind = jq, 'jq'
        elif lu.getDay() == 1:
            label, kind = lu.getMonthInChinese() + '月', 'm1'
        else:
            label = lu.getDayInChinese()
    if _ORIG_HOLIDAY_UTIL is not None:
        h = _ORIG_HOLIDAY_UTIL.getHoliday(y, m, d)
        if h is not None:
            hol = 'work' if h.isWork() else 'off'
            hol_name = h.getName()
    return label, kind, hol, hol_name


def day_info(day, extra=None):
    info = {'d': day.day, 'label': '', 'kind': '', 'hol': None}
    china_tz = _is_china_tz()
    if Solar is None:
        return info
    if Solar is _ORIG_SOLAR and HolidayUtil is _ORIG_HOLIDAY_UTIL:
        label, kind, st_hol, st_hol_name = _lunar_static_day(day.year, day.month, day.day)
        info.update(label=label, kind=kind)
        if extra is None:
            extra = _holidays_extra()
        if day in extra:
            info['hol'] = 'work' if extra[day] else 'off'
        elif china_tz and st_hol is not None:
            info['hol'] = st_hol
            info['hol_name'] = st_hol_name
        return info
    s = Solar.fromYmd(day.year, day.month, day.day)
    lu = s.getLunar()
    fest = list(lu.getFestivals()) + [f for f in s.getFestivals() if f not in SOLAR_FEST_SKIP]
    jq = lu.getJieQi()
    if fest:
        info.update(label=_short(fest[0]), kind='fest')
    elif jq:
        info.update(label=jq, kind='jq')
    elif lu.getDay() == 1:
        info.update(label=lu.getMonthInChinese() + '月', kind='m1')
    else:
        info['label'] = lu.getDayInChinese()
    if extra is None:
        extra = _holidays_extra()
    if day in extra:
        info['hol'] = 'work' if extra[day] else 'off'
    elif china_tz and HolidayUtil is not None:
        h = HolidayUtil.getHoliday(day.year, day.month, day.day)
        if h is not None:
            info['hol'] = 'work' if h.isWork() else 'off'
            info['hol_name'] = h.getName()
    return info


def month_grid(year, month):
    today = dt.datetime.now(_local_tz()).date()
    china_tz = _is_china_tz()
    key = (year, month, today.isoformat(), china_tz)
    with _CAL_LOCK:
        if key in _MONTH_CACHE:
            return _MONTH_CACHE[key]
    first = dt.date(year, month, 1)
    start = first - dt.timedelta(days=first.weekday())
    extra = _holidays_extra()
    days = []
    for i in range(42):
        d = start + dt.timedelta(days=i)
        info = day_info(d, extra=extra)
        info.update(inMonth=d.month == month, today=d == today, weekend=d.weekday() >= 5, date=d.isoformat())
        days.append(info)
    res = {'year': year, 'month': month, 'days': days}
    with _CAL_LOCK:
        if len(_MONTH_CACHE) > 24:
            _MONTH_CACHE.clear()
        _MONTH_CACHE[key] = res
    return res


HOL_SHORT = {'元旦节': '元旦', '劳动节': '五一', '国庆节': '国庆', '清明节': '清明', '端午节': '端午', '中秋节': '中秋'}


def _rest_day(d, extra=None):
    """这天放不放假：先看国务院的放假和调休（及本地补充 holidays_extra.json），非中国时区或无记录就看周末。"""
    if extra is None:
        extra = _holidays_extra() if '_holidays_extra' in globals() else {}
    if d in extra:
        return not extra[d]
    h = HolidayUtil.getHoliday(d.year, d.month, d.day) if (HolidayUtil is not None and _is_china_tz()) else None
    return (not h.isWork()) if h is not None else d.weekday() >= 5


def coming_days(today):
    """2026-11-25 Claude：主页竖版「接下来」一条要的日子——最近的周末、下两个节气、下两个假期（连放几天）。
    [{name, days, date, kind: rest|jq|off, len}]，按远近排；算不出来的就不给。"""
    extra = _holidays_extra() if '_holidays_extra' in globals() else {}
    china_tz = _is_china_tz()
    use_memo = ('_ORIG_SOLAR' in globals() and Solar is _ORIG_SOLAR and HolidayUtil is _ORIG_HOLIDAY_UTIL)
    ckey = (today.isoformat(), china_tz, tuple(sorted(extra.items()))) if use_memo else None
    if ckey is not None:
        with _CAL_LOCK:
            hit = _COMING_CACHE.get(ckey)
        if hit is not None:
            return [dict(x) for x in hit]
    out = []
    if not _rest_day(today, extra):
        for i in range(1, 12):
            d = today + dt.timedelta(days=i)
            if _rest_day(d, extra):
                h = HolidayUtil.getHoliday(d.year, d.month, d.day) if (HolidayUtil is not None and china_tz) else None
                if d.weekday() >= 5 and (h is None or d in extra):  # 放假的那几天下面单列
                    out.append({'name': '周末', 'days': i, 'date': d.isoformat(), 'kind': 'rest'})
                elif d.weekday() < 5 and d in extra:
                    n = 1
                    while _rest_day(d + dt.timedelta(days=n), extra) and n < 12:
                        n += 1
                    out.append({'name': '休假', 'days': i, 'date': d.isoformat(), 'kind': 'off', 'len': n})
                break
    if Solar is not None:
        with contextlib.suppress(Exception):
            cur, n = Solar.fromYmd(today.year, today.month, today.day).getLunar(), 0
            for _ in range(3):
                nxt = cur.getNextJieQi()
                ns = nxt.getSolar()
                d = dt.date(ns.getYear(), ns.getMonth(), ns.getDay())
                if d > today:
                    out.append({'name': nxt.getName(), 'days': (d - today).days, 'date': d.isoformat(), 'kind': 'jq'})
                    n += 1
                    if n == 2:
                        break
                after = max(d, today) + dt.timedelta(days=1)
                cur = Solar.fromYmd(after.year, after.month, after.day).getLunar()
    if HolidayUtil is not None and china_tz:
        with contextlib.suppress(Exception):
            here = HolidayUtil.getHoliday(today.year, today.month, today.day)
            seen = {here.getName()} if (here is not None and not here.isWork() and _rest_day(today, extra)) else set()
            i = 1
            while i < 300 and len([x for x in out if x['kind'] == 'off']) < 2:
                d = today + dt.timedelta(days=i)
                h = HolidayUtil.getHoliday(d.year, d.month, d.day)
                if h is not None and not h.isWork() and _rest_day(d, extra) and h.getName() not in seen:
                    seen.add(h.getName())
                    n = 1
                    while _rest_day(d + dt.timedelta(days=n), extra) and n < 12:
                        n += 1
                    out.append({'name': HOL_SHORT.get(h.getName(), h.getName()), 'days': i, 'date': d.isoformat(), 'kind': 'off', 'len': n})
                i += 1
    out.sort(key=lambda x: x['days'])
    if ckey is not None:
        with _CAL_LOCK:
            if len(_COMING_CACHE) >= 8:
                _COMING_CACHE.clear()
            _COMING_CACHE[ckey] = tuple(dict(x) for x in out)
    return out


def today_info():
    now = dt.datetime.now(_local_tz())
    today = now.date()
    china_tz = _is_china_tz()
    tkey = (today.isoformat(), china_tz)
    with _CAL_LOCK:
        if tkey in _TODAY_CACHE:
            return _TODAY_CACHE[tkey]
    res = {'date': today.isoformat(), 'weekday': '星期' + WEEK_CN[today.weekday()], 'lunar': '', 'year': '', 'tags': []}
    if Solar is None:
        return res
    s = Solar.fromYmd(today.year, today.month, today.day)
    lu = s.getLunar()
    res['lunar'] = f'农历{lu.getMonthInChinese()}月{lu.getDayInChinese()}'
    res['year'] = f'{lu.getYearInGanZhi()}{lu.getYearShengXiao()}年'
    tags = []
    for f in list(lu.getFestivals()) + [f for f in s.getFestivals() if f not in SOLAR_FEST_SKIP]:
        tags.append({'text': f, 'kind': 'fest'})
    jq = lu.getJieQi()
    if jq:
        tags.append({'text': f'今日{jq}', 'kind': 'jq'})
    else:
        with contextlib.suppress(Exception):
            nxt = lu.getNextJieQi()
            ns = nxt.getSolar()
            days = (dt.date(ns.getYear(), ns.getMonth(), ns.getDay()) - today).days
            if days > 0:
                tags.append({'text': f'{days}天后{nxt.getName()}', 'kind': 'jq-next'})
    extra = _holidays_extra()
    if today in extra:
        is_w = bool(extra[today])
        tags.append({'text': '调休上班' if is_w else '假期', 'kind': 'work' if is_w else 'off'})
    elif china_tz and HolidayUtil is not None:
        h = HolidayUtil.getHoliday(today.year, today.month, today.day)
        if h is not None:
            tags.append({'text': f'{h.getName()}调休上班' if h.isWork() else f'{h.getName()}假期', 'kind': 'work' if h.isWork() else 'off'})
    res['tags'] = tags[:3]
    with contextlib.suppress(Exception):
        res['coming'] = coming_days(today)
    with _CAL_LOCK:
        if len(_TODAY_CACHE) > 4:
            _TODAY_CACHE.clear()
        _TODAY_CACHE[tkey] = res
    return res


# ---- message board (two-way text & voice: phone <-> screen) --------------------------------
def _write_private_bytes(path, raw_bytes):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _harden_private_dir(path.parent)
    tmp = path.parent / f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp'
    created = False
    try:
        if path.is_symlink():
            raise OSError('refusing symlink')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        created = True
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(raw_bytes)
            f.flush()
            os.fsync(f.fileno())
        if path.is_symlink():
            raise OSError('refusing symlink')
        os.replace(tmp, path)
        created = False
    finally:
        if created:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)


def _transcode_to_voice_mp3(raw_bytes: bytes, is_raw_pcm16: bool = False) -> tuple[bytes, float]:
    """Convert 16kHz s16le raw PCM or browser WAV into normalized 24kHz 32kbps mono MP3."""
    if is_raw_pcm16:
        if len(raw_bytes) < int(32000 * MIN_VOICE_SEC):
            raise ValueError('说话时间太短，请再录一次')
        pcm_even = raw_bytes[:(len(raw_bytes) // 2) * 2]
        samples = array.array('h')
        samples.frombytes(pcm_even)
        if sys.byteorder != 'little':
            samples.byteswap()
        peak = max((abs(x) for x in samples), default=0)
        if peak < 35:
            raise ValueError('没有录到声音，请检查机身上的麦克风开关是否已打开')
        dur = min(MAX_VOICE_SEC, round(len(pcm_even) / 32000.0, 1))
        cmd = [
            'ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-filter_threads', '1',
            '-f', 's16le', '-ar', '16000', '-ac', '1', '-i', 'pipe:0',
            '-t', '60',
            '-af', 'highpass=f=90,volume=5.2,alimiter=limit=0.95',
            '-ar', '24000', '-ac', '1', '-c:a', 'libmp3lame', '-b:a', '32k', '-f', 'mp3', 'pipe:1',
        ]
    else:
        if len(raw_bytes) < 400 or len(raw_bytes) > MAX_VOICE_WAV or raw_bytes[:4] != b'RIFF' or raw_bytes[8:12] != b'WAVE':
            raise ValueError('语音格式无效')
        # Parse WAV header for accurate duration when PCM
        dur = 0.0
        try:
            pos = 12
            byte_rate = 32000
            data_sz = max(0, len(raw_bytes) - 44)
            chunks_seen = 0
            while chunks_seen < 32 and pos + 8 <= len(raw_bytes):
                chunks_seen += 1
                cid = raw_bytes[pos:pos + 4]
                csz = struct.unpack_from('<I', raw_bytes, pos + 4)[0]
                if cid == b'fmt ' and csz >= 16 and pos + 24 <= len(raw_bytes):
                    _, nch, srate, brate, _, bps = struct.unpack_from('<HHIIHH', raw_bytes, pos + 8)
                    if srate < 8000 or srate > 96000 or nch < 1 or nch > 2 or bps not in (8, 16, 24, 32):
                        raise ValueError('语音采样参数无效')
                    if brate > 0:
                        byte_rate = brate
                elif cid == b'data':
                    data_sz = min(csz, len(raw_bytes) - (pos + 8))
                    break
                step = 8 + csz + (csz & 1)
                if step <= 0:
                    break
                pos += step
            dur = round(data_sz / float(max(8000, byte_rate)), 1)
        except ValueError:
            raise
        except Exception:
            dur = 0.0
        if 0.0 < dur < MIN_VOICE_SEC:
            raise ValueError('说话时间太短，请再录一次')
        cmd = [
            'ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-filter_threads', '1',
            '-f', 'wav', '-i', 'pipe:0',
            '-t', '60',
            '-af', 'highpass=f=80,volume=1.8,alimiter=limit=0.95',
            '-ar', '24000', '-ac', '1', '-c:a', 'libmp3lame', '-b:a', '32k', '-f', 'mp3', 'pipe:1',
        ]
    try:
        proc = subprocess.run(cmd, input=raw_bytes, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25)
    except subprocess.TimeoutExpired:
        raise OSError('voice transcode timed out') from None
    mp3 = proc.stdout or b''
    if proc.returncode != 0 or len(mp3) < 200 or len(mp3) > MAX_VOICE_MP3:
        raise ValueError('语音编码失败，请重试')
    if dur <= 0.0:
        dur = max(1.0, min(MAX_VOICE_SEC, round(len(mp3) * 8.0 / 32000.0, 1)))
    return mp3, max(0.5, min(MAX_VOICE_SEC, dur))


def _reg_file_sig(path: Path):
    try:
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode):
            return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        pass
    return None


class Inbox:
    _PROD_MSG_PATH = Path('/var/lib/thinksmart-home/messages.json')

    def __init__(self, path=MSG_PATH):
        self.path = Path(path)
        self.voice_dir = self.path.parent / 'voice'
        self.lock = threading.Lock()
        self.recent_adds = collections.deque()
        self.version = 0
        self._sync_checked_mono = time.monotonic()
        self._path_sig = _reg_file_sig(self.path)
        self._stamped = False
        self.items = self._load()
        self.family_path = self.path.parent / 'message_family.json'
        self._family_sig = _reg_file_sig(self.family_path)
        self.family = self._load_family()
        self.quick_path = self.path.parent / 'quick_replies.json'
        self._quick_sig = _reg_file_sig(self.quick_path)
        self.quick = self._load_quick()
        with self.lock:
            self._save_stamped_locked()
            self._prune_voices_locked(self.items)

    def _sync_disk_locked(self, force: bool = False):
        now_m = time.monotonic()
        if not force and self.path == self._PROD_MSG_PATH and (now_m - self._sync_checked_mono) < 1.5:
            return
        self._sync_checked_mono = now_m
        cur_sig = _reg_file_sig(self.path)
        if cur_sig != self._path_sig:
            self._path_sig = cur_sig
            self.items = self._load()
            self._save_stamped_locked()
            self._prune_voices_locked(self.items)
            self.version += 1
        f_sig = _reg_file_sig(self.family_path)
        if f_sig != self._family_sig:
            self._family_sig = f_sig
            self.family = self._load_family()
            self.version += 1
        q_sig = _reg_file_sig(self.quick_path)
        if q_sig != self._quick_sig:
            self._quick_sig = q_sig
            self.quick = self._load_quick()
            self.version += 1
        self._follow_zone_locked()

    def _save_stamped_locked(self):
        """Repeating reminders saved before 2026-12-12 had no zone: _load gave them this one; keep it."""
        if self._stamped:
            self._stamped = False
            with contextlib.suppress(OSError):
                self._save()

    def _follow_zone_locked(self, now=None):
        """After a time-zone switch, reminders set by clock time move to the same clock time on the new
        clock (reminder_due_after_switch). One already due is left to fire_due."""
        tz = _local_tz()
        key = _tz_key(tz)
        if not any(m.get('tz') and m['tz'] != key and m.get('due') and not m.get('fired') for m in self.items):
            return False
        now = time.time() if now is None else now
        moved, out = False, []
        for m in self.items:
            if m.get('tz') and m['tz'] != key and m.get('due') and not m.get('fired') and m['due'] > now:
                nd = reminder_due_after_switch(m, now, tz)
                if nd is not None:
                    m = dict(m, due=float(nd), tz=key)
                    moved = True
            out.append(m)
        if moved:
            self.items = out
            with contextlib.suppress(OSError):
                self._save()
            self.version += 1
            LOG.info('reminders moved to the same clock time in %s', key)
        return moved

    def sync_disk(self):
        with self.lock:
            self._sync_disk_locked()

    def _load(self):
        _harden_private_dir(self.path.parent)
        raw = _stored_json(self.path, 512 * 1024, list)
        out = []
        for m in raw if isinstance(raw, list) else []:
            if (isinstance(m, dict) and isinstance(m.get('id'), str) and re.fullmatch(r'[0-9a-f]{12}', m['id'])
                    and isinstance(m.get('text'), str) and type(m.get('at')) in (int, float) and math.isfinite(m['at'])):
                read_at = m.get('read_at')
                src = m.get('source') if m.get('source') in ('phone', 'screen') else 'phone'
                kind = m.get('kind') if m.get('kind') in ('text', 'voice') else 'text'
                raw_dur = m.get('duration')
                dur = round(float(raw_dur), 1) if (kind == 'voice' and type(raw_dur) in (int, float) and math.isfinite(raw_dur) and 0.3 <= float(raw_dur) <= 60.0) else 0.0
                tag = m.get('tag') if m.get('tag') in ('home', 'remind') else ''
                due = m.get('due') if (tag == 'remind' and type(m.get('due')) in (int, float) and math.isfinite(m['due']) and 0 < m['due'] < 4102444800) else None
                tr = m.get('transcript') if (kind == 'voice' and isinstance(m.get('transcript'), str)) else ''
                item = {'id': m['id'], 'text': m['text'][:MAX_MSG_CHARS], 'at': m['at'],
                        'read_at': read_at if (type(read_at) in (int, float) and math.isfinite(read_at)) else None,
                        'source': src, 'kind': kind, 'duration': dur,
                        'who': _family_name(m.get('who')), 'transcript': tr[:MAX_TRANSCRIPT],
                        'tag': 'remind' if due else ('home' if tag == 'home' else ''), 'due': due,
                        'fired': bool(m.get('fired')) if due else False}
                rp, days = parse_repeat(m.get('repeat'), m.get('days')) if due else (None, None)
                if rp and (rp not in ('weekly', 'monthly') or days):
                    item['repeat'] = rp
                    if days:
                        item['days'] = days
                if due and _zone_named(m.get('tz')) is not None:   # set by clock time, in this zone
                    item['tz'] = m['tz']
                elif due and item.get('repeat') and not item['fired']:   # repeating ones always go by the clock
                    item['tz'] = _tz_key()
                    self._stamped = True
                if kind == 'voice' and m.get('no_speech') is True and not tr:
                    item['no_speech'] = True
                out.append(item)
        return _trim_items(out)

    def _prune_voices_locked(self, keep_items):
        if not self.voice_dir.exists() or self.voice_dir.is_symlink():
            return
        with contextlib.suppress(OSError):   # the list was damaged lately and set aside: keep the recordings it names
            if time.time() - self.path.with_name(self.path.name + '.bad').stat().st_ctime < 30 * 86400:
                return
        keep_ids = {m['id'] for m in keep_items if m.get('kind') == 'voice'}
        with contextlib.suppress(OSError):
            for entry in os.scandir(self.voice_dir):
                if entry.name.endswith('.mp3') and entry.name[:-4] not in keep_ids:
                    with contextlib.suppress(OSError):
                        os.unlink(entry.path)

    def _save(self):
        _write_private_json(self.path, self.items)
        self._path_sig = _reg_file_sig(self.path)

    def _check_rate_locked(self, mono):
        while self.recent_adds and mono - self.recent_adds[0] > MSG_RATE[1]:
            self.recent_adds.popleft()
        if len(self.recent_adds) >= MSG_RATE[0]:
            raise OverflowError('留言太频繁，请稍后再发')

    def check_rate(self):
        with self.lock:
            self._check_rate_locked(time.monotonic())

    def add(self, text, source='phone', who='', tag='', due=None, repeat=None, days=None, wall=None, *, strict_who=False):
        """wall: the reminder was set by clock time (keeps it across a time-zone switch), not 「N 分钟后」;
        None: repeating ones are, one-offs are not."""
        if source not in ('phone', 'screen'):
            source = 'phone'
        lines = [' '.join(part.split()) for part in str(text).splitlines()]
        text = '\n'.join(part for part in lines if part)[:MAX_MSG_CHARS + 1]
        if not text or len(text) > MAX_MSG_CHARS:
            raise ValueError(f'留言需为 1-{MAX_MSG_CHARS} 个字')
        now = time.time()
        rp, rdays = parse_repeat(repeat, days) if due is not None else (None, None)
        zone_key = None
        if due is not None:
            if isinstance(due, bool) or type(due) not in (int, float) or not (now + 20 <= due <= now + REMIND_AHEAD_MAX):
                raise ValueError('提醒时间要在一年以内的将来')
            if rp == 'monthly' and days and not rdays:
                raise ValueError('每月几号没听清')
            tag = 'remind'
            tz_in = _local_tz()
            if wall or (wall is None and rp):
                zone_key = _tz_key(tz_in)
            if rp in ('weekly', 'monthly') and not rdays:
                due_d = dt.datetime.fromtimestamp(due, tz_in)
                rdays = [due_d.isoweekday() if rp == 'weekly' else due_d.day]
            if rp and not _repeat_hits(dt.datetime.fromtimestamp(due, tz_in), rp, rdays):
                due = remind_next(due, rp, rdays)   # the first day that fits the rule, same time
                if due is None:
                    raise ValueError('没有找到符合重复规则的提醒日期')
        elif tag not in ('home',):
            tag = ''
        mono = time.monotonic()
        with self.lock:
            self._sync_disk_locked()
            if strict_who and who and who not in self.family:
                raise FamilyChanged('该成员已更改，未发送，请重新选择署名')
            if due is not None:
                coming = [m for m in self.items if m.get('due') and not m.get('fired')]
                want = _series({'text': text, 'who': who if who in self.family else '', 'repeat': rp, 'days': rdays})
                twin = next((m for m in coming if abs(m['due'] - due) < 60 and _series(m) == want), None)
                if twin is not None:   # said twice, or sent again after a timeout: one is enough
                    return dict(twin, existing=True)
                if len(coming) >= MAX_PENDING:   # the oldest one used to be dropped without a word
                    raise ValueError(f'还没到点的提醒最多 {MAX_PENDING} 条，先取消几条再加')
            self._check_rate_locked(mono)
            item = {'id': secrets.token_hex(6), 'text': text, 'at': now, 'read_at': None,
                    'source': source, 'kind': 'text', 'duration': 0.0,
                    'who': who if who in self.family else '', 'transcript': '', 'tag': tag,
                    'due': float(due) if due is not None else None, 'fired': False}
            if rp:
                item['repeat'] = rp
                if rdays:
                    item['days'] = rdays
            if zone_key:
                item['tz'] = zone_key
            next_items = _trim_items(self.items + [item])
            _write_private_json(self.path, next_items)
            self._path_sig = _reg_file_sig(self.path)
            self._prune_voices_locked(next_items)
            self.recent_adds.append(mono)
            self.items = next_items
            self.version += 1
            return dict(item)

    def add_voice(self, mp3_bytes: bytes, duration: float, source='phone', who='', *, strict_who=False):
        if source not in ('phone', 'screen'):
            source = 'phone'
        if not isinstance(mp3_bytes, (bytes, bytearray)) or not (100 <= len(mp3_bytes) <= MAX_VOICE_MP3):
            raise ValueError('语音数据大小无效')
        dur = max(0.5, min(MAX_VOICE_SEC, round(float(duration), 1)))
        sec_lbl = max(1, int(round(dur)))
        label = f'🎙️ {"语音留言" if source == "phone" else "屏幕语音回复"} ({sec_lbl}″)'
        now = time.time()
        mono = time.monotonic()
        msg_id = secrets.token_hex(6)
        with self.lock:
            self._sync_disk_locked()
            if strict_who and who and who not in self.family:
                raise FamilyChanged('该成员已更改，未发送，请重新选择署名')
            self._check_rate_locked(mono)
            vpath = self.voice_dir / f'{msg_id}.mp3'
            _write_private_bytes(vpath, bytes(mp3_bytes))
            item = {'id': msg_id, 'text': label, 'at': now, 'read_at': None,
                    'source': source, 'kind': 'voice', 'duration': dur,
                    'who': who if who in self.family else '', 'transcript': '', 'tag': '', 'due': None, 'fired': False}
            next_items = _trim_items(self.items + [item])
            try:
                _write_private_json(self.path, next_items)
                self._path_sig = _reg_file_sig(self.path)
            except BaseException:
                with contextlib.suppress(OSError):
                    vpath.unlink(missing_ok=True)
                raise
            self._prune_voices_locked(next_items)
            self.recent_adds.append(mono)
            self.items = next_items
            self.version += 1
            return dict(item)

    def read_voice_bytes(self, msg_id: str) -> bytes:
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise FileNotFoundError()
        with self.lock:
            self._sync_disk_locked()
            found = next((m for m in self.items if m['id'] == msg_id and m.get('kind') == 'voice'), None)
        if not found:
            raise FileNotFoundError()
        vpath = self.voice_dir / f'{msg_id}.mp3'
        try:
            return _read_regular_bytes(vpath, MAX_VOICE_MP3, private=True)
        except OSError:
            raise FileNotFoundError() from None

    def ack(self, msg_id, expected_source=None):
        with self.lock:
            self._sync_disk_locked()
            for idx, m in enumerate(self.items):
                if m['id'] == msg_id:
                    if expected_source is not None and m.get('source', 'phone') != expected_source:
                        return None, False
                    first = m['read_at'] is None
                    if first:
                        updated = dict(m, read_at=time.time())
                        next_items = list(self.items)
                        next_items[idx] = updated
                        _write_private_json(self.path, next_items)
                        self._path_sig = _reg_file_sig(self.path)
                        self.items = next_items
                        self.version += 1
                        return dict(updated), True
                    return dict(m), False
        return None, False

    def recent(self, n=10):
        """The latest n messages, plus every reminder still to come, newest first."""
        with self.lock:
            self._sync_disk_locked()
            rest = [m for m in self.items if not (m.get('due') and not m.get('fired'))]
            keep = {m['id'] for m in rest[-n:]} | {m['id'] for m in self.items if m.get('due') and not m.get('fired')}
            return [dict(m) for m in reversed(self.items) if m['id'] in keep]

    def remove(self, msg_id, source=None, max_age=None):
        """Take a message back / delete it (and its voice file). LookupError: not there; ValueError: not allowed."""
        with self.lock:
            self._sync_disk_locked()
            m = next((x for x in self.items if x['id'] == msg_id), None)
            if m is None:
                raise LookupError(msg_id)
            if source is not None and m.get('source', 'phone') != source:
                raise ValueError('只能撤回自己发的留言')
            if max_age is not None and time.time() - float(m['at']) > max_age:
                raise ValueError('超过 2 分钟了，不能撤回')
            keep = [x for x in self.items if x['id'] != msg_id]
            _write_private_json(self.path, keep)
            self._path_sig = _reg_file_sig(self.path)
            self.items = keep
            self.version += 1
            self._prune_voices_locked(keep)
            return dict(m)

    def unread(self):
        """What the screen shows until 「收到」: phone messages, and reminders once their time has come."""
        with self.lock:
            self._sync_disk_locked()
            return [dict(m) for m in self.items if m['read_at'] is None and (
                (m.get('due') and m.get('fired')) or (not m.get('due') and m.get('source', 'phone') == 'phone'))]

    def _replace_locked(self, idx, updated):
        next_items = list(self.items)
        next_items[idx] = updated
        _write_private_json(self.path, next_items)
        self._path_sig = _reg_file_sig(self.path)
        self.items = next_items
        self.version += 1

    def set_transcript(self, msg_id, text):
        """The words of a voice message; none recognised: no_speech (shown as 「没听清」)."""
        text = ' '.join(str(text or '').split())[:MAX_TRANSCRIPT]
        with self.lock:
            self._sync_disk_locked()
            for idx, m in enumerate(self.items):
                if m['id'] == msg_id and m.get('kind') == 'voice':
                    if text and m.get('transcript') != text:
                        upd = dict(m, transcript=text)
                        upd.pop('no_speech', None)
                        self._replace_locked(idx, upd)
                    elif not text and not m.get('transcript') and not m.get('no_speech'):
                        self._replace_locked(idx, dict(m, no_speech=True))
                    return True
        return False

    def pending(self):
        with self.lock:
            self._sync_disk_locked()
            return sorted((dict(m) for m in self.items if m.get('due') and not m.get('fired')), key=lambda m: m['due'])

    def fire_due(self, now=None):
        """Reminders whose time has come: shown (unread) from now on. Returns them."""
        now = time.time() if now is None else now
        fired = []
        with self.lock:
            self._sync_disk_locked()
            if not any(m.get('due') and not m.get('fired') and m['due'] <= now for m in self.items):
                return fired
            tz_in = _local_tz()
            zone_key = _tz_key(tz_in)
            next_items, just_fired, later = [], [], []
            for m in self.items:
                if m.get('due') and not m.get('fired') and m['due'] <= now:
                    m = dict(m, fired=True, read_at=None)
                    fired.append(dict(m))
                    just_fired.append(m)
                    if m.get('repeat'):   # the next one of a repeating reminder (skipping any missed while off)
                        if m.get('tz') and m['tz'] != zone_key:
                            # set in another time zone (due as the switch came): next at its clock time on this clock
                            nxt = reminder_due_after_switch(m, now, tz_in)
                        else:
                            seed_due = m['due']
                            if now - seed_due > 172800:
                                d0 = dt.datetime.fromtimestamp(seed_due, tz_in)
                                dn_date = dt.datetime.fromtimestamp(now, tz_in).date() - dt.timedelta(days=1)
                                seed_due = _make_local_dt(dn_date, d0.hour, d0.minute, tz_in, d0.second, d0.microsecond).timestamp()
                            nxt = remind_next(seed_due, m['repeat'], m.get('days'))
                            while nxt is not None and nxt <= now:
                                nxt = remind_next(nxt, m['repeat'], m.get('days'))
                        if nxt is not None:
                            nxt_m = dict(m, id=secrets.token_hex(6), at=now, due=nxt, fired=False, read_at=None)
                            if m.get('tz'):
                                nxt_m['tz'] = zone_key
                            later.append(nxt_m)
                else:
                    next_items.append(m)
            # a repeating reminder leaves one line on the board, not one a day: those pushed real messages
            # (and their recordings) out of the latest 20 within a week
            again = {_series(m) for m in just_fired if m.get('repeat')}
            next_items = [m for m in next_items if not (m.get('fired') and _series(m) in again)]
            next_items = _trim_items(next_items + later + just_fired)
            _write_private_json(self.path, next_items)
            self._path_sig = _reg_file_sig(self.path)
            self.items = next_items
            self.version += 1
            self._prune_voices_locked(next_items)
        return fired

    def cancel_reminder(self, msg_id):
        with self.lock:
            self._sync_disk_locked()
            keep = [m for m in self.items if not (m['id'] == msg_id and m.get('due') and not m.get('fired'))]
            if len(keep) == len(self.items):
                return False
            _write_private_json(self.path, keep)
            self._path_sig = _reg_file_sig(self.path)
            self.items = keep
            self.version += 1
            return True

    def _load_family(self):
        try:
            raw = _read_regular_bytes(self.family_path, 4096, private=True)
            return _clean_family(json.loads(raw.decode('utf-8')))
        except (OSError, ValueError, RecursionError):
            return FAMILY

    def set_family(self, items, previous=None):
        clean = _clean_family(items)
        with self.lock:
            self._sync_disk_locked(force=True)
            if clean != self.family:
                if previous is not None and previous != list(self.family):
                    raise FamilyChanged('成员已在别处修改，请重新载入后编辑')
                _write_private_json(self.family_path, clean)
                self._family_sig = _reg_file_sig(self.family_path)
                self.family = clean
                self.version += 1
            return list(clean)

    def _load_quick(self):
        try:
            raw = json.loads(_read_regular_bytes(self.quick_path, 16384, private=True).decode('utf-8'))
            if isinstance(raw, list):
                return _clean_quick(raw) or list(QUICK_DEFAULT)
        except (OSError, ValueError, UnicodeDecodeError):
            pass
        return list(QUICK_DEFAULT)

    def set_quick(self, items):
        clean = _clean_quick(items)
        if not clean:
            raise ValueError('至少留一条快捷回复')
        with self.lock:
            self._sync_disk_locked()
            _write_private_json(self.quick_path, clean)
            self._quick_sig = _reg_file_sig(self.quick_path)
            self.quick = clean
            self.version += 1
        return list(clean)


class FamilyChanged(ValueError):
    pass


def _family_name(value):
    # Old signatures belong to the message, even after a member is renamed or removed.
    if not isinstance(value, str) or re.search(r'[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff\ufeff]', value):
        return ''
    name = ' '.join(value.split())
    return name if 1 <= len(name) <= 8 else ''


def _clean_family(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 8:
        raise ValueError('请保留 1 到 8 位家庭成员')
    names = tuple(_family_name(item) for item in items)
    if not all(names):
        raise ValueError('每个称呼请填写 1 到 8 个可见字符')
    if len({n.casefold() for n in names}) != len(names):
        raise ValueError('家庭成员的称呼不能重复')
    return names


def _clean_quick(items):
    out = []
    for q in items if isinstance(items, list) else []:
        q = ' '.join(str(q).split()) if isinstance(q, str) else ''
        if q and len(q) <= MAX_QUICK_CHARS and q not in out:
            out.append(q)
    return out[:MAX_QUICK]


def _pulse_env():
    return {**os.environ, 'XDG_RUNTIME_DIR': '/run/user/1000', 'PULSE_SERVER': 'unix:/run/user/1000/pulse/native'}


class SpeakerClipPlayer:
    """Plays voice messages or gentle timer chimes on PipeWire without overlapping calls/AirPlay."""

    def __init__(self):
        self.lock = threading.Lock()
        self.procs = ()
        self.gen = 0
        self._active = False
        self._current_path = None

    @property
    def is_playing(self) -> bool:
        with self.lock:
            return self._active

    @property
    def current_path(self):
        with self.lock:
            return self._current_path

    def stop(self):
        with self.lock:
            self.gen += 1
            self._active = False
            self._current_path = None
            old = self.procs
            self.procs = ()
        for p in old:
            if p is not None:
                with contextlib.suppress(Exception):
                    p.kill()

        def _reap_old(procs=old):
            for pr in procs:
                if pr is not None:
                    with contextlib.suppress(Exception):
                        pr.wait(timeout=0.3)

        if old:
            try:
                _IO_POOL.submit(_reap_old)
            except Exception:
                _reap_old()

    def play_mp3_file(self, mp3_path: Path, on_done=None):
        if _media_busy():
            return False
        try:
            st = mp3_path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_VOICE_MP3:
                return False
        except OSError:
            return False
        self.stop()
        with self.lock:
            self.gen += 1
            my_gen = self.gen
            self._active = True
            self._current_path = mp3_path

        def _worker():
            p_dec = p_out = None
            try:
                env = _pulse_env()
                p_dec = subprocess.Popen(
                    ['ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-filter_threads', '1', '-i', str(mp3_path),
                     '-af', 'volume=1.85,alimiter=limit=0.96', '-f', 'f32le', '-ar', '48000', '-ac', '2', 'pipe:1'],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                )
                p_out = subprocess.Popen(
                    ['pacat', '--rate=48000', '--channels=2', '--format=float32le', '--latency-msec=60'],
                    stdin=p_dec.stdout, stderr=subprocess.DEVNULL, env=env,
                )
                if p_dec.stdout:
                    p_dec.stdout.close()
                with self.lock:
                    if self.gen != my_gen:
                        return
                    self.procs = (p_dec, p_out)
                deadline = time.monotonic() + 62.0
                while p_out.poll() is None and time.monotonic() < deadline:
                    if _media_busy():
                        break
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        p_out.wait(timeout=0.2)
                if not _media_busy():
                    p_dec.wait(timeout=2)
            except Exception:
                pass
            finally:
                if p_dec is not None and p_dec.stdout:
                    with contextlib.suppress(Exception):
                        p_dec.stdout.close()
                for p in (p_dec, p_out):
                    if p is not None:
                        with contextlib.suppress(Exception):
                            p.kill()
                        with contextlib.suppress(Exception):
                            p.wait(timeout=1.0)
                with self.lock:
                    if self.procs == (p_dec, p_out):
                        self.procs = ()
                    if self.gen == my_gen:
                        self._active = False
                        self._current_path = None
                if on_done is not None:
                    with contextlib.suppress(Exception):
                        on_done()

        threading.Thread(target=_worker, daemon=True).start()
        return True

    _chime_raw = None

    @classmethod
    def _get_chime_raw(cls) -> bytes:
        if cls._chime_raw is None:
            rate = 48000
            notes = ((523.25, 0.0, 0.45), (659.25, 0.16, 0.48), (783.99, 0.32, 0.55), (1046.50, 0.50, 0.85))
            total = int(rate * 1.45)
            buf = array.array('f', [0.0] * (total * 2))
            for hz, start_s, dur_s in notes:
                i0 = int(start_s * rate)
                ln = min(int(dur_s * rate), total - i0)
                w = 2.0 * math.pi * hz / rate
                for i in range(ln):
                    env_a = min(1.0, i / (0.008 * rate)) * math.exp(-3.8 * i / ln)
                    s = 0.22 * env_a * (math.sin(w * i) + 0.22 * math.sin(2.0 * w * i))
                    idx = (i0 + i) * 2
                    buf[idx] += s
                    buf[idx + 1] += s
            cls._chime_raw = buf.tobytes()
        return cls._chime_raw

    def play_timer_chime(self, on_done=None):
        if _media_busy():
            return False
        self.stop()
        with self.lock:
            self.gen += 1
            my_gen = self.gen
            self._active = True

        def _chime():
            p_out = None
            try:
                raw = self._get_chime_raw()
                with self.lock:
                    if self.gen != my_gen:
                        return
                p_out = subprocess.Popen(
                    ['pacat', '--rate=48000', '--channels=2', '--format=float32le', '--latency-msec=60'],
                    stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_pulse_env(),
                )
                with self.lock:
                    if self.gen != my_gen:
                        return
                    self.procs = (p_out,)
                deadline = time.monotonic() + 4.0
                if p_out.stdin:
                    mv = memoryview(raw)
                    off = 0
                    aborted = False
                    fileno_fn = getattr(p_out.stdin, 'fileno', None)
                    fd = None
                    if callable(fileno_fn):
                        try:
                            fd = fileno_fn()
                            os.set_blocking(fd, False)
                        except Exception:
                            fd = None
                    while off < len(mv):
                        if self.gen != my_gen or _media_busy() or time.monotonic() >= deadline:
                            aborted = True
                            break
                        if fd is not None:
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                aborted = True
                                break
                            _, w_ready, _ = select.select([], [fd], [], min(0.2, rem))
                            if not w_ready:
                                continue
                            try:
                                n = os.write(fd, mv[off:off + 16384])
                                if n <= 0:
                                    aborted = True
                                    break
                                off += n
                            except BlockingIOError:
                                continue
                        else:
                            p_out.stdin.write(mv[off:off + 16384])
                            off += 16384
                    if aborted:
                        return
                    p_out.stdin.close()
                while p_out.poll() is None and time.monotonic() < deadline:
                    if _media_busy():
                        break
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        p_out.wait(timeout=0.2)
            except Exception:
                pass
            finally:
                if p_out is not None:
                    with contextlib.suppress(Exception):
                        p_out.kill()
                    if p_out.stdin:
                        with contextlib.suppress(Exception):
                            p_out.stdin.close()
                    with contextlib.suppress(Exception):
                        p_out.wait(timeout=1.0)
                with self.lock:
                    if self.procs == (p_out,):
                        self.procs = ()
                    if self.gen == my_gen:
                        self._active = False
                        self._current_path = None
                if on_done is not None:
                    with contextlib.suppress(Exception):
                        on_done()

        threading.Thread(target=_chime, daemon=True).start()
        return True


class ScreenVoiceRecorder:
    """Captures up to 60.5 s (since 11-12; was 15.5 s) of 16kHz mono PCM from thinksmart_mic on screen demand (0% idle CPU)."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.proc = None
        self.buf = bytearray()
        self.reader_task = None
        self.started_mono = 0.0
        self.finished_mono = 0.0
        self.aborted_reason = ''
        self.gen = 0
        self._recording = False

    @property
    def is_recording(self) -> bool:
        return self._recording

    async def start(self, on_done=None):
        async with self.lock:
            if _media_busy():
                raise RuntimeError('当前正在视频通话或投屏，暂时无法录语音留言')
            await self._stop_locked()
            self.gen += 1
            my_gen = self.gen
            self.buf = bytearray()
            self.finished_mono = 0.0
            self.aborted_reason = ''
            loop = asyncio.get_running_loop()
            self.proc = await asyncio.create_subprocess_exec(
                '/usr/bin/parec',
                '--device=thinksmart_mic',
                '--format=s16le',
                '--rate=16000',
                '--channels=1',
                '--latency-msec=40',
                env=_pulse_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self.started_mono = time.monotonic()
            self._recording = True
            proc = self.proc

            async def _drain():
                max_bytes = int(60.6 * 32000)
                last_data = time.monotonic()
                try:
                    while proc.stdout and len(self.buf) < max_bytes:
                        if _media_busy():
                            self.aborted_reason = '通话或投屏中已自动取消录音'
                            break
                        if time.monotonic() - self.started_mono >= 62.0 or time.monotonic() - last_data >= 5.0:
                            break
                        try:
                            chunk = await asyncio.wait_for(proc.stdout.read(4096), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        if not chunk:
                            break
                        last_data = time.monotonic()
                        if _media_busy():
                            self.aborted_reason = '通话或投屏中已自动取消录音'
                            break
                        take = min(len(chunk), max_bytes - len(self.buf))
                        self.buf.extend(chunk[:take])
                        if len(self.buf) >= max_bytes:
                            break
                except Exception:
                    pass
                finally:
                    if proc.returncode is None:
                        with contextlib.suppress(Exception):
                            proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=1.0)
                        except BaseException as exc:
                            with contextlib.suppress(Exception):
                                proc.kill()
                            with contextlib.suppress(BaseException):
                                await asyncio.wait_for(proc.wait(), timeout=1.0)
                            if isinstance(exc, asyncio.CancelledError):
                                raise
                    if self.gen == my_gen:
                        self._recording = False
                        self.finished_mono = time.monotonic()

                        def _expire_stale_buf():
                            if self.gen == my_gen and not self._recording and (self.buf or self.aborted_reason):
                                self.buf = bytearray()
                                self.aborted_reason = ''

                        with contextlib.suppress(RuntimeError):
                            loop.call_later(15.0, _expire_stale_buf)
                        if on_done is not None:
                            with contextlib.suppress(Exception):
                                on_done()

            self.reader_task = asyncio.create_task(_drain())
            return {'ok': True, 'max_seconds': 60}

    async def _stop_locked(self) -> bytes:
        self.gen += 1
        self.finished_mono = 0.0
        proc, rtask = self.proc, self.reader_task
        self.proc, self.reader_task = None, None
        self._recording = False
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.2)
            except BaseException as exc:
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                if isinstance(exc, asyncio.CancelledError):
                    raise
        if rtask is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(rtask, timeout=1.0)
            if not rtask.done():
                rtask.cancel()
                await asyncio.gather(rtask, return_exceptions=True)
        raw = bytes(self.buf)
        self.buf = bytearray()
        return raw

    async def cancel(self):
        async with self.lock:
            self.aborted_reason = ''
            await self._stop_locked()
        return {'ok': True}

    async def finish_to_mp3(self) -> tuple[bytes, float]:
        async with self.lock:
            was_rec = self._recording
            fin_mono = self.finished_mono
            aborted = self.aborted_reason
            self.aborted_reason = ''
            raw = await self._stop_locked()
        if aborted:
            raise ValueError(aborted)
        if not was_rec and (fin_mono <= 0.0 or time.monotonic() - fin_mono > 15.0):
            raise ValueError('录音未开启或已超时，请重录')
        if not raw:
            raise ValueError('没有录到声音，请重试')
        return await asyncio.get_running_loop().run_in_executor(_IO_POOL, _transcode_to_voice_mp3, raw, True)


def _left_txt(sec) -> str:
    """说给人听的时长：45 秒、3 分钟、3 分 5 秒、1 小时 5 分钟。"""
    s = max(0, int(round(float(sec or 0))))
    if s < 60:
        return f'{s} 秒'
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    if h:
        return f'{h} 小时' + (f' {m} 分钟' if m else '')
    return f'{m} 分 {s} 秒' if s else f'{m} 分钟'


class DeskTimer:
    """Lightweight event-loop timer supporting both countdown (chimes on completion) and stopwatch (count-up + laps)."""

    def __init__(self, on_change, on_alarm, timer_path=None):
        self.mode = 'countdown'  # 'countdown' | 'stopwatch'
        self.phase = None        # None | 'running' | 'paused' | 'done'
        self.total = 0
        self.deadline = 0.0
        self.paused_rem = 0.0
        self.started_at = 0.0
        self.elapsed_acc = 0.0
        self.laps = []
        self.done_until = 0.0
        self.label = ''
        self.seq = 0
        self.timer_path = Path(timer_path) if timer_path is not None else None
        self._handle = None
        self._clear_handle = None
        self._alarm_tasks = set()
        self._on_change = on_change
        self._on_alarm = on_alarm
        self._io_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._save_gen = 0
        self._defer_io_depth = 0
        self._pending_io = None

    def _prepare_state_io(self):
        self._save_gen += 1
        gen = self._save_gen
        tp = self.timer_path
        if tp is None:
            return (gen, None, None)
        if self.phase not in ('running', 'paused'):
            return (gen, tp, None)
        now_m = time.monotonic()
        now_w = time.time()
        doc = {
            'mode': self.mode,
            'phase': self.phase,
            'total': int(self.total or 0),
            'label': self.label,
            'laps': list(self.laps[:20]),
            'boot_id': _read_boot_id(),
            'saved_mono': round(now_m, 3),
            'saved_wall': round(now_w, 3),
        }
        if self.mode == 'stopwatch':
            el = self.elapsed_acc + (max(0.0, now_m - self.started_at) if self.phase == 'running' else 0.0)
            doc['elapsed'] = round(min(86400.0, el), 3)
        else:
            rem = max(0.5, self.deadline - now_m) if self.phase == 'running' else max(0.5, self.paused_rem)
            doc['rem'] = round(min(10800.0, rem), 3)
        return (gen, tp, json.dumps(doc, ensure_ascii=False).encode('utf-8'))

    def _commit_state_io(self, gen: int, tp: Path | None, raw: bytes | None) -> None:
        if tp is None:
            return
        with self._io_lock:
            if gen != self._save_gen:
                return
            with contextlib.suppress(OSError):
                if raw is None:
                    if not tp.is_symlink():
                        tp.unlink(missing_ok=True)
                else:
                    _write_private_bytes(tp, raw)

    @contextlib.contextmanager
    def defer_io(self):
        self._defer_io_depth += 1
        try:
            yield
        finally:
            self._defer_io_depth = max(0, self._defer_io_depth - 1)

    def flush_pending_io(self) -> None:
        with self._pending_lock:
            job = self._pending_io
            self._pending_io = None
        if job is not None:
            self._commit_state_io(*job)

    def _save_state(self):
        if self.timer_path is None:
            return
        job = self._prepare_state_io()
        if self._defer_io_depth > 0:
            with self._pending_lock:
                self._pending_io = job
            return
        self._commit_state_io(*job)

    def restore_on_start(self):
        tp = self.timer_path
        if tp is None or not tp.exists() or self.phase is not None:
            return
        try:
            raw = json.loads(_read_regular_bytes(tp, 32768, private=True).decode('utf-8'))
            if not isinstance(raw, dict):
                return
            mode = raw.get('mode')
            phase = raw.get('phase')
            if mode not in ('countdown', 'stopwatch') or phase not in ('running', 'paused'):
                return
            now_m = time.monotonic()
            now_w = time.time()
            saved_mono = float(raw.get('saved_mono') or 0.0)
            saved_wall = float(raw.get('saved_wall') or 0.0)
            cur_boot = _read_boot_id()
            if cur_boot and raw.get('boot_id') == cur_boot and now_m >= saved_mono > 0.0:
                dt_sec = max(0.0, now_m - saved_mono)
            elif saved_wall > 1700000000.0 and now_w >= saved_wall:
                dt_sec = max(0.0, now_w - saved_wall)
            elif cur_boot and raw.get('boot_id') and raw.get('boot_id') != cur_boot and saved_wall > 1700000000.0 and now_w < saved_wall:
                # Cold boot before NTP sync: drop stale cross-boot running countdown instead of ringing days later
                if mode == 'countdown' and phase == 'running':
                    self.phase = None
                    self._save_state()
                    return
                dt_sec = 0.0
            else:
                dt_sec = 0.0
            self.mode = mode
            self.label = str(raw.get('label') or '').strip()[:20]
            laps_in = raw.get('laps') if isinstance(raw.get('laps'), list) else []
            clean_laps = []
            for lp in laps_in[:20]:
                if isinstance(lp, dict) and type(lp.get('idx')) is int and isinstance(lp.get('split'), (int, float)) and isinstance(lp.get('total'), (int, float)):
                    clean_laps.append({'idx': lp['idx'], 'split': round(float(lp['split']), 1), 'total': round(float(lp['total']), 1)})
            self.laps = clean_laps
            if mode == 'stopwatch':
                self.total = 0
                saved_el = max(0.0, float(raw.get('elapsed') or 0.0))
                if phase == 'paused':
                    self.elapsed_acc = min(86400.0, saved_el)
                    self.phase = 'paused'
                else:
                    cur_el = saved_el + dt_sec
                    if cur_el >= 86400.0:
                        self.elapsed_acc = 86400.0
                        self.phase = 'paused'
                    else:
                        self.elapsed_acc = cur_el
                        self.started_at = now_m
                        self.phase = 'running'
                        self._arm(max(1.0, 86400.0 - cur_el))
            else:
                self.total = max(5, min(10800, int(raw.get('total') or 900)))
                saved_rem = max(0.5, min(10800.0, float(raw.get('rem') or self.total)))
                if phase == 'paused':
                    self.paused_rem = saved_rem
                    self.phase = 'paused'
                else:
                    rem = saved_rem - dt_sec
                    if rem > 0.5:
                        self.paused_rem = rem
                        self.deadline = now_m + rem
                        self.phase = 'running'
                        self._arm(rem)
                    elif rem > -120.0:
                        self.paused_rem = 0.05
                        self.deadline = now_m + 0.05
                        self.phase = 'running'
                        self._arm(0.05)
                    else:
                        self.phase = None
                        self._save_state()
                        return
            self.seq += 1
            self._save_state()
            self._on_change()
        except Exception:
            with contextlib.suppress(OSError):
                if not tp.is_symlink():
                    tp.unlink(missing_ok=True)

    def shutdown(self):
        if self.phase in ('running', 'paused'):
            self._save_state()
        self._cancel_handles()
        for t in list(self._alarm_tasks):
            t.cancel()

    def _cancel_handles(self):
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if self._clear_handle is not None:
            self._clear_handle.cancel()
            self._clear_handle = None

    def _arm(self, delay: float):
        self._cancel_handles()
        loop = asyncio.get_running_loop()
        self._handle = loop.call_later(max(0.05, delay), self._finish)

    def _finish(self):
        self._handle = None
        if self.phase != 'running':
            return
        if self.mode == 'stopwatch':
            self.elapsed_acc = 86400.0
            self.phase = 'paused'
            self.seq += 1
            job = self._prepare_state_io()
            if job[1] is not None:
                _IO_POOL.submit(self._commit_state_io, *job)
            self._on_change()
            return
        self.phase = 'done'
        self.paused_rem = 0.0
        self.done_until = time.monotonic() + 90.0
        self.seq += 1
        alarm_seq = self.seq
        job = self._prepare_state_io()
        if job[1] is not None:
            _IO_POOL.submit(self._commit_state_io, *job)
        self._on_change()
        loop = asyncio.get_running_loop()
        self._clear_handle = loop.call_later(90.0, self._auto_clear_done)
        try:
            coro = self._on_alarm(self.label, self.total, alarm_seq)
        except TypeError:
            coro = self._on_alarm(self.label, self.total)
        t = asyncio.create_task(coro)
        self._alarm_tasks.add(t)
        t.add_done_callback(self._alarm_tasks.discard)

    def _auto_clear_done(self):
        self._clear_handle = None
        if self.phase == 'done':
            self.phase = None
            self.seq += 1
            self._on_change()

    def start(self, seconds: int, label: str = '') -> dict:
        sec = max(5, min(10800, int(seconds)))
        self.mode = 'countdown'
        self.total = sec
        self.label = str(label or '').strip()[:20]
        self.phase = 'running'
        self.deadline = time.monotonic() + sec
        self.paused_rem = float(sec)
        self.laps = []
        self.seq += 1
        self._arm(float(sec))
        self._save_state()
        self._on_change()
        dur_s = f'{sec} 秒' if sec < 60 else (f'{sec // 60} 分钟' if sec % 60 == 0 else f'{sec // 60} 分 {sec % 60} 秒')
        return {'ok': True, 'timer': self.public(), 'message': f'已开启 {dur_s}倒计时'}

    def start_stopwatch(self, label: str = '') -> dict:
        self._cancel_handles()
        self.mode = 'stopwatch'
        self.total = 0
        self.label = str(label or '').strip()[:20]
        self.phase = 'running'
        self.started_at = time.monotonic()
        self.elapsed_acc = 0.0
        self.laps = []
        self.seq += 1
        self._arm(86400.0)
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public(), 'message': '已开启正向计时'}

    def set_label(self, label: str) -> dict:
        if self.phase not in ('running', 'paused', 'done'):
            return {'ok': False, 'error': '当前未在计时'}
        self.label = str(label or '').strip()[:20]
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public()}

    def lap(self) -> dict:
        if self.mode != 'stopwatch' or self.phase not in ('running', 'paused'):
            return {'ok': False, 'error': '当前未在正向计时'}
        now = time.monotonic()
        cur = self.elapsed_acc + (max(0.0, now - self.started_at) if self.phase == 'running' else 0.0)
        tot = round(cur, 1)
        prev_tot = self.laps[0]['total'] if self.laps else 0.0
        if self.laps and tot - prev_tot < 0.08:
            return {'ok': True, 'timer': self.public()}
        split = round(max(0.1, tot - prev_tot), 1)
        idx = (self.laps[0]['idx'] + 1) if self.laps else 1
        self.laps = [{'idx': idx, 'split': split, 'total': tot}] + self.laps[:19]
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public()}

    def pause(self) -> dict:
        if self.phase != 'running':
            return {'ok': False, 'error': '计时器未在运行'}
        now = time.monotonic()
        if self.mode == 'stopwatch':
            self.elapsed_acc = min(86400.0, self.elapsed_acc + max(0.0, now - self.started_at))
        else:
            self.paused_rem = max(0.5, self.deadline - now)
        self.phase = 'paused'
        self._cancel_handles()
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public()}

    def resume(self) -> dict:
        if self.phase != 'paused':
            return {'ok': False, 'error': '计时器未处于暂停态'}
        if self.mode == 'stopwatch' and self.elapsed_acc >= 86400.0:
            return {'ok': False, 'error': '正向计时已达 24 小时上限'}
        now = time.monotonic()
        self.phase = 'running'
        if self.mode == 'stopwatch':
            self.started_at = now
            self._arm(max(1.0, 86400.0 - self.elapsed_acc))
        else:
            rem = max(0.5, self.paused_rem)
            self.deadline = now + rem
            self._arm(rem)
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public()}

    def add_seconds(self, delta: int) -> dict:
        if self.mode == 'stopwatch':
            return self.lap()
        if self.phase not in ('running', 'paused', 'done'):
            return {'ok': False, 'error': '当前没有倒计时'}
        d = max(-3600, min(3600, int(delta)))
        if self.phase == 'done':
            if d <= 0:
                return self.stop()
            return self.start(max(30, d), self.label)
        if self.phase == 'running':
            rem = max(5.0, min(10800.0, (self.deadline - time.monotonic()) + d))
            self.deadline = time.monotonic() + rem
            self.total = min(10800, max(int(math.ceil(rem)), self.total + max(0, d)))
            self._arm(rem)
        else:
            self.paused_rem = max(5.0, min(10800.0, self.paused_rem + d))
            self.total = min(10800, max(int(math.ceil(self.paused_rem)), self.total + max(0, d)))
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public()}

    def stop(self) -> dict:
        self._cancel_handles()
        self.phase = None
        self.total = 0
        self.paused_rem = 0.0
        self.elapsed_acc = 0.0
        self.laps = []
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': None, 'message': '已结束计时'}

    def public(self):
        if self.phase is None:
            return None
        now = time.monotonic()
        if self.mode == 'stopwatch':
            el = min(86400.0, self.elapsed_acc + (max(0.0, now - self.started_at) if self.phase == 'running' else 0.0))
            return {
                'mode': 'stopwatch',
                'phase': self.phase,
                'elapsed': round(el, 1),
                'laps': list(self.laps[:8]),
                'label': self.label,
                'seq': self.seq,
            }
        if self.phase == 'done' and now >= self.done_until:
            self._cancel_handles()
            self._auto_clear_done()
            return None
        if self.phase == 'running':
            rem = max(0.0, self.deadline - now)
        elif self.phase == 'paused':
            rem = max(0.0, self.paused_rem)
        else:
            rem = 0.0
        return {
            'mode': 'countdown',
            'phase': self.phase,
            'total': self.total,
            'remaining': round(rem, 1),
            'label': self.label,
            'seq': self.seq,
        }


# ---- HTTP ---------------------------------------------------------------------------------
DESK_TIMER = web.AppKey('desk_timer', DeskTimer)
FIRE_REMINDERS = web.AppKey('fire_reminders', object)   # 2026-11-12: the reminder step, for the tests
RETRY_TRANSCRIPTS = web.AppKey('retry_transcripts', object)


async def _read_bounded(stream, max_bytes: int) -> bytes:
    if hasattr(stream, 'iter_chunked'):
        first = b''
        buf = io.BytesIO()
        async for chunk in stream.iter_chunked(min(65536, max_bytes + 1)):
            if not first and not buf.tell() and type(chunk) is bytes and len(chunk) <= max_bytes:
                first = chunk
                continue
            if first:
                buf.write(first)
                first = b''
            remaining = max_bytes + 1 - buf.tell()
            buf.write(chunk[:remaining])
            if buf.tell() > max_bytes:
                break
        return first or buf.getvalue()
    return await stream.read(max_bytes + 1)


async def _get_json(session, url, timeout=2.0, max_bytes=262144, etag_box=None):
    hdrs = {'If-None-Match': etag_box['etag']} if etag_box and etag_box.get('etag') else None
    try:
        async with session.get(url, headers=hdrs, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            if r.status == 304 and etag_box and isinstance(etag_box.get('data'), dict):
                return etag_box['data']
            raw = await _read_bounded(r.content, max_bytes)
            if r.status != 200 or len(raw) > max_bytes:
                if etag_box is not None:
                    etag_box['etag'], etag_box['data'] = '', None
                return None
            data = json.loads(raw.decode('utf-8'))
            if not isinstance(data, dict):
                if etag_box is not None:
                    etag_box['etag'], etag_box['data'] = '', None
                return None
            if etag_box is not None:
                etag_box['etag'] = r.headers.get('ETag') or ''
                etag_box['data'] = data
            return data
    except Exception:
        if etag_box is not None:
            etag_box['etag'], etag_box['data'] = '', None
        return None


async def _post_json(session, url, body, timeout=5.0, headers=None, max_bytes=65536):
    try:
        async with session.post(url, json=body, headers=headers or {}, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            raw = await _read_bounded(r.content, max_bytes)
            try:
                data = json.loads(raw.decode('utf-8')) if raw and len(raw) <= max_bytes else None
            except ValueError:
                data = None
            return r.status, data if isinstance(data, dict) else None
    except asyncio.TimeoutError:
        return 504, None
    except Exception:
        return 0, None


def _amb_public(amb):
    if not amb:
        return None
    raw_lg = amb.get('layer_gain')
    lg = round(max(0.1, min(1.0, float(raw_lg))), 2) if (type(raw_lg) in (int, float) and math.isfinite(raw_lg)) else 0.45
    out = {k: str(amb.get(k) or '')[:80] for k in ('preset', 'name', 'primary_name', 'icon', 'desc', 'layer', 'layer_name', 'layer_icon')}
    out['layer_gain'] = lg
    if type(amb.get('seq')) is int:
        out['seq'] = amb['seq']
    if amb.get('note'):     # r112: still the generated stand-in (the recording is on its way, or why it is not)
        out['note'] = str(amb['note'])[:80]
    return out


_SUNRISE_MEMO = {'key': None, 'sr': None, 'checked_mono': 0.0}
_PROD_SUNRISE_PATH = Path('/run/user/1000/thinksmart-sunrise.json')


def _sunrise_wake_active(now_wall: float | None = None) -> bool:
    try:
        now_m = time.monotonic()
        if (
            SUNRISE_RUNTIME_PATH == _PROD_SUNRISE_PATH
            and _SUNRISE_MEMO['key'] is not None
            and (now_m - _SUNRISE_MEMO['checked_mono']) < 1.0
        ):
            sr = _SUNRISE_MEMO['sr']
        else:
            p_str = str(SUNRISE_RUNTIME_PATH)
            try:
                st = os.lstat(SUNRISE_RUNTIME_PATH)
                sig = (p_str, st.st_ino, st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else None
            except OSError:
                _SUNRISE_MEMO['key'] = (p_str, None)
                _SUNRISE_MEMO['sr'] = None
                _SUNRISE_MEMO['checked_mono'] = now_m
                return False
            _SUNRISE_MEMO['checked_mono'] = now_m
            if sig is None:
                _SUNRISE_MEMO['key'] = (p_str, 'bad')
                _SUNRISE_MEMO['sr'] = None
                return False
            if _SUNRISE_MEMO['key'] == sig:
                sr = _SUNRISE_MEMO['sr']
            else:
                sr = json.loads(_read_regular_bytes(SUNRISE_RUNTIME_PATH, 4096).decode('utf-8'))
                _SUNRISE_MEMO['key'] = sig
                _SUNRISE_MEMO['sr'] = sr
        if not isinstance(sr, dict) or 'stopped' in sr:
            return False
        st_w, ramp, shold = sr.get('start'), sr.get('ramp'), sr.get('hold')
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (st_w, ramp, shold)):
            return False
        ts_now = time.time() if now_wall is None else now_wall
        return 0 < ramp <= 3600 and 0 <= shold <= 7200 and st_w <= ts_now < st_w + ramp + shold
    except (OSError, ValueError):
        return False


def _music_problem(t: dict) -> str:
    """Why this song does not play, short enough for the card (2026-12-22 Claude r107)."""
    text = ' '.join(str(t.get('problem') or '').split())
    if len(text) > 22 and t.get('is_subsonic'):
        return f"连不上「{str(t.get('source') or 'NAS')[:12]}」，这首歌放不了"
    return text[:60]


_AIRPLAY_FLAG = Path('/run/user/1000/uxplay-audio-active')
_AIRPLAY_META = Path('/run/user/1000/airplay-meta.txt')


_AIRPLAY_COVER = Path('/run/user/1000/airplay-cover.jpg')
_AIRPLAY_COVER_CACHE = {'sig': None, 'uri': ''}


def _airplay_cover():
    """UxPlay 的 -ca 写出的封面 -> 400px JPEG data URI（按 mtime 缓存，失败返回空串）。

    显示区是 180px（.m-art），400px 给到 2x 余量；源图典型 449x600，几乎无损。
    """
    try:
        st = os.lstat(_AIRPLAY_COVER)
        sig = (st.st_mtime_ns, st.st_size)
        if _AIRPLAY_COVER_CACHE.get('sig') == sig:
            return _AIRPLAY_COVER_CACHE.get('uri') or ''
        if not (0 < st.st_size <= 4 * 1024 * 1024):
            return ''
        import base64
        import io
        from PIL import Image
        with Image.open(_AIRPLAY_COVER) as im:
            im = im.convert('RGB')
            im.thumbnail((400, 400))
            buf = io.BytesIO()
            im.save(buf, 'JPEG', quality=85)
        uri = 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')
        _AIRPLAY_COVER_CACHE.update(sig=sig, uri=uri)
        return uri
    except Exception:
        return ''


_AIRPLAY_NOW = Path('/run/user/1000/airplay-now.json')
_AIRPLAY_SESSION = Path('/run/user/1000/airplay-session.json')
_LOCAL_ACTIVE = Path('/run/user/1000/qqmusic-local-active')


def _local_audio_active():
    """本机音乐（含环境音）真正在出声；被 AirPlay 暂停时不算。"""
    try:
        import json as _json
        d = _json.loads(_LOCAL_ACTIVE.read_text(encoding='utf-8'))
        if not isinstance(d, dict):
            return False
        if time.time() - float(d.get('at') or 0) > 6.0:
            return False
        return bool(d.get('ambient')) or (bool(d.get('playing')) and not bool(d.get('paused')))
    except Exception:
        return False


def _airplay_session():
    try:
        import json as _json
        d = _json.loads(_AIRPLAY_SESSION.read_text(encoding='utf-8'))
        if not isinstance(d, dict):
            return {}
        if time.time() - float(d.get('at') or 0) > 6.0:
            return {}
        if not d.get('connected') or d.get('phase') != 'audio':
            return {}
        # 用户在本机点了歌/环境音、且手机已被 DACP 暂停 → 主页显示本机内容；
        # 本机状态文件偶发残留“在播”时，不能把正在放歌的 AirPlay 顶掉。
        if _local_audio_active() and not d.get('playing'):
            return {}
        return d
    except Exception:
        return {}


def _airplay_now():
    """AirPlay 音频会话期间，用会话快照 + airplay-now.json 充当「正在播放」。

    playing/paused/elapsed/duration 都以 thinksmart-airplay 的会话文件为准；
    手机只是暂停时显示「AirPlay 已暂停」，会话断开后立即让位给本地音乐。
    """
    sess = _airplay_session()
    if not sess:
        return None
    d = {}
    with contextlib.suppress(Exception):
        import json as _json
        with open(_AIRPLAY_NOW, 'r', encoding='utf-8') as fh:
            d = _json.load(fh)
    if not isinstance(d, dict):
        d = {}
    title = str(d.get('title') or '').strip()[:120]
    artist = str(d.get('artist') or '').strip()[:120]
    album = str(d.get('album') or '').strip()[:120]
    genre = str(d.get('genre') or '').strip()[:120]
    fmt = str(d.get('format') or '').strip()[:40]
    lyric = str(d.get('lyric') or '').strip()[:200]
    title_is_lyric = bool(d.get('title_is_lyric')) and bool(lyric)
    shown = title or artist or 'AirPlay 音频'
    # 标题已用歌手兜底时（抖音这类只发 Artist 的源），别在下面重复一遍歌手
    shown_artist = artist if (artist and artist != shown) else ''
    # 副行：专辑 > 曲风 > 中性文案；专辑与标题相同时不重复显示。
    if album and album.casefold() != shown.casefold():
        desc = album
    else:
        desc = genre or '来自手机的音乐'
    playing = bool(sess.get('playing'))
    paused = bool(sess.get('paused')) or not playing
    try:
        elapsed = max(0.0, float(sess.get('elapsed') or 0.0))
        duration = max(0.0, float(sess.get('duration') or 0.0))
    except (TypeError, ValueError):
        elapsed, duration = 0.0, 0.0
    if duration > 0:
        elapsed = min(elapsed, duration)
    raw_vol = sess.get('volume')
    try:
        volume = 100 if raw_vol is None or isinstance(raw_vol, bool) else int(round(float(raw_vol)))
    except (TypeError, ValueError):
        volume = 100
    volume = max(0, min(100, volume))
    return {
        'playing': playing, 'paused': paused, 'elapsed': elapsed, 'duration': duration,
        'volume': volume, 'play_mode': 'loop', 'lyrics_seq': 0, 'ambient': None,
        'sleep': None, 'sleep_session': None, 'sleep_preview': None,
        'sunrise_wake': False, 'boot_id': None,
        'open_ui_seq': 0, 'open_ui_fresh': False, 'open_ui_tab': '',
        'track': {
            'title': shown,
            'artist': shown_artist,
            'mid': 'airplay',
            'radio_id': '',
            'desc': desc,
            'cover': _airplay_cover(),
            # 稳定标题 + 动态歌词分开给前端：歌词刷新时标题行不再跟着闪。
            'lyric': lyric,
            'title_is_lyric': title_is_lyric,
            'format': fmt,
            # 仍标 live：前端据此隐藏进度条（设备端还没有 DACP seek）。
            'is_live': True,
            'missing': False,
            'live_on': 'AirPlay 播放中',
            'live_off': 'AirPlay 已暂停',
        },
    }


def _music_public(st):
    if not st:
        return None
    if st.get('disabled') is True:
        return {'disabled': True, 'playing': False, 'paused': False, 'track': None}
    t = st.get('track') if isinstance(st.get('track'), dict) else None
    vol = st.get('volume')
    pm = st.get('play_mode')
    lseq = st.get('lyrics_seq')
    amb = st.get('ambient') if isinstance(st.get('ambient'), dict) else None
    return {'playing': bool(st.get('playing')), 'paused': bool(st.get('paused')),
            'elapsed': st.get('elapsed') if type(st.get('elapsed')) in (int, float) else 0,
            'duration': st.get('duration') if type(st.get('duration')) in (int, float) else 0,
            'volume': int(vol) if type(vol) in (int, float) else 55,
            'play_mode': pm if pm in ('loop', 'shuffle', 'single') else 'loop',
            'lyrics_seq': int(lseq) if type(lseq) is int else 0,
            'ambient': _amb_public(amb),
            'sleep': st.get('sleep') if isinstance(st.get('sleep'), dict) else None,
            'sleep_session': st.get('sleep_session') if isinstance(st.get('sleep_session'), dict) else None,
            'sleep_preview': st.get('sleep_preview') if isinstance(st.get('sleep_preview'), dict) else None,
            'sunrise_wake': _sunrise_wake_active(),
            'boot_id': st.get('boot_id'),
            'open_ui_seq': int(st.get('open_ui_seq') or 0) if type(st.get('open_ui_seq')) in (int, float) else 0,
            'open_ui_fresh': bool(st.get('open_ui_fresh')),
            'open_ui_tab': str(st.get('open_ui_tab') or '')[:16],
            'track': ({
                **{k: str(t.get(k) or '')[:300] for k in ('title', 'artist', 'mid', 'radio_id', 'desc',
                                                        'source', 'nas_source', 'album', 'quality')},
                'is_local': bool(t.get('file') or t.get('is_local')),
                'is_subsonic': bool(t.get('is_subsonic')),
                'cover': str(t.get('cover') or '')[:1600],
                'is_live': bool(t.get('is_live')),
                'missing': t.get('missing') is True,
                'problem': _music_problem(t),
            } if t else None)}



# ---- family countdowns / birthdays / anniversaries / count-up (2026-11-13) ------------------
MAX_COUNTDOWNS = 60
CD_TITLE_MAX = 24
CD_KINDS = ('once', 'yearly_solar', 'yearly_lunar', 'countup')
CD_CATS = ('exam', 'birthday', 'anniv', 'life')
LUNAR_M_CN = ('', '正月', '二月', '三月', '四月', '五月', '六月', '七月', '八月', '九月', '十月', '冬月', '腊月')
LUNAR_D_CN = (
    '', '初一', '初二', '初三', '初四', '初五', '初六', '初七', '初八', '初九', '初十',
    '十一', '十二', '十三', '十四', '十五', '十六', '十七', '十八', '十九', '二十',
    '廿一', '廿二', '廿三', '廿四', '廿五', '廿六', '廿七', '廿八', '廿九', '三十',
)
_CN_DIG = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}


def _infer_cd_cat(title: str, kind: str) -> str:
    t = title or ''
    if any(k in t for k in ('生日', '生辰', '周岁', '寿', '诞辰')):
        return 'birthday'
    if any(k in t for k in ('考', '中考', '高考', '期末', '期中', '开学', '放假', '寒假', '暑假', '比赛', '竞赛', '报名', '答辩', '查分')):
        return 'exam'
    if any(k in t for k in ('纪念', '结婚', '领证', '相识', '恋爱', '在一起', '周年', '乔迁', '入职')):
        return 'anniv'
    return 'life'


def _solar_in_year(year: int, month: int, day: int) -> dt.date:
    if month == 2 and day == 29 and not _pycal.isleap(year):
        return dt.date(year, 2, 28)
    return dt.date(year, month, day)


def _lunar_occ_in_year(ly: int, lm: int, ld: int, is_leap: bool):
    if Lunar is None or LunarYear is None or LunarMonth is None:
        return None
    try:
        leap_m = LunarYear.fromYear(ly).getLeapMonth()
        eff_m = -lm if (is_leap and leap_m == lm) else lm
        m_obj = LunarMonth.fromYm(ly, eff_m)
        if m_obj is None:
            eff_m = lm
            m_obj = LunarMonth.fromYm(ly, eff_m)
        max_d = m_obj.getDayCount() if m_obj is not None else 29
        eff_d = min(max(1, ld), max_d)
        s = Lunar.fromYmd(ly, eff_m, eff_d).getSolar()
        return dt.date(s.getYear(), s.getMonth(), s.getDay())
    except Exception:
        return None


def _next_lunar_occ(today: dt.date, lm: int, ld: int, is_leap: bool):
    if Solar is None:
        return today, today.year
    base_ly = Solar.fromYmd(today.year, today.month, today.day).getLunar().getYear()
    best = None
    for ly in (base_ly - 1, base_ly, base_ly + 1, base_ly + 2):
        cand = _lunar_occ_in_year(ly, lm, ld, is_leap)
        if cand is not None and cand >= today:
            if best is None or cand < best[0]:
                best = (cand, ly)
    if best is not None:
        return best
    cand = _lunar_occ_in_year(base_ly, lm, ld, is_leap) or today
    return cand, base_ly


def _solar_lunar_str(d: dt.date) -> str:
    if Solar is None:
        return ''
    try:
        lu = Solar.fromYmd(d.year, d.month, d.day).getLunar()
        return f'农历{lu.getMonthInChinese()}月{lu.getDayInChinese()}'
    except Exception:
        return ''


def _parse_cn_num(s: str):
    s = (s or '').strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == '初十':
        return 10
    if s.startswith('初') and len(s) == 2 and s[1] in _CN_DIG:
        return _CN_DIG[s[1]]
    if s == '十':
        return 10
    if s == '二十' or s == '廿':
        return 20
    if s == '三十' or s == '卅':
        return 30
    if s.startswith('十') and len(s) == 2 and s[1] in _CN_DIG:
        return 10 + _CN_DIG[s[1]]
    if s.startswith('廿') and len(s) == 2 and s[1] in _CN_DIG:
        return 20 + _CN_DIG[s[1]]
    if s.startswith('卅') and len(s) == 2 and s[1] in _CN_DIG:
        return 30 + _CN_DIG[s[1]]
    if s.startswith('二') and len(s) >= 2 and '百' not in s:
        rest = s[2:] if s.startswith('二十') else s[1:]
        if len(rest) == 1 and rest in _CN_DIG:
            return 20 + _CN_DIG[rest]
    if all(ch in _CN_DIG for ch in s):
        val = 0
        for ch in s:
            val = val * 10 + _CN_DIG[ch]
        return val
    # Standard Chinese numerals 1..999 with 百 / 十 (e.g. 四十五, 九十, 一百, 一百零五, 一百二十, 两百)
    rem = s
    total = 0
    if '百' in rem:
        hp, rem = rem.split('百', 1)
        if len(hp) != 1 or hp not in _CN_DIG or _CN_DIG[hp] == 0:
            return None
        total += _CN_DIG[hp] * 100
        if not rem:
            return total
        if rem[0] in ('零', '〇'):
            rem = rem[1:]
            if not rem:
                return total
            if '十' not in rem:
                return (total + _CN_DIG[rem]) if (len(rem) == 1 and rem in _CN_DIG) else None
        elif len(rem) == 1 and rem in _CN_DIG:
            # Colloquial '一百五' -> 150
            return total + _CN_DIG[rem] * 10
    if '十' in rem:
        tp, up = rem.split('十', 1)
        if tp == '':
            tval = 1
        elif len(tp) == 1 and tp in _CN_DIG and _CN_DIG[tp] > 0:
            tval = _CN_DIG[tp]
        else:
            return None
        total += tval * 10
        if not up:
            return total
        if len(up) == 1 and up in _CN_DIG:
            return total + _CN_DIG[up]
        return None
    return None


def parse_lunar_spec(raw) -> tuple:
    """Parse Chinese/numeric lunar month-day text like '闰六月十五', '腊月廿八', '10-12', '十月12日' -> (m, d, leap)."""
    s = str(raw or '').strip()
    s = re.sub(r'^(?:(?:今年|明年|后年|每年|\d{4}\s*年?)\s*)*(?:农历|阴历|旧历)?\s*', '', s)
    s = s.replace('农历', '').replace('阴历', '').replace('旧历', '').strip()
    if not s:
        raise ValueError('农历日期不能为空')
    is_leap = False
    if s.startswith('闰'):
        is_leap = True
        s = s[1:].strip()
    m_num = re.fullmatch(r'(\d{1,2})[-/.月](\d{1,2})[日号]?', s)
    if m_num:
        lm, ld = int(m_num.group(1)), int(m_num.group(2))
        if 1 <= lm <= 12 and 1 <= ld <= 30:
            return lm, ld, is_leap
        raise ValueError('农历月日超出范围')
    m_map = {'正': 1, '一': 1, '元': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6,
             '七': 7, '八': 8, '九': 9, '十': 10, '十一': 11, '冬': 11, '十二': 12, '腊': 12}
    if '月' in s:
        mp, dp = s.split('月', 1)
        mp = mp.strip()
        dp = dp.strip().rstrip('日号')
        lm = int(mp) if mp.isdigit() else m_map.get(mp)
        ld = _parse_cn_num(dp)
        if lm and ld and 1 <= lm <= 12 and 1 <= ld <= 30:
            return lm, ld, is_leap
    raise ValueError('没听清农历几月几日，例如“农历十月十二”')


def convert_calendar_preview(cal: str, y: int, m: int, d: int, is_leap: bool = False, today: dt.date = None, yearly_rule: bool = False) -> dict:
    today = today or dt.datetime.now(_local_tz()).date()
    y = max(1920, min(2099, int(y)))
    m = max(1, min(12, int(m)))
    if cal == 'lunar':
        if Solar is None or Lunar is None or LunarYear is None or LunarMonth is None:
            raise ValueError('农历组件不可用')
        leap_in_year = LunarYear.fromYear(y).getLeapMonth()
        if yearly_rule:
            max_d = 30
            eff_d = max(1, min(int(d), 30))
            eff_leap = bool(is_leap)
            next_occ, next_occ_ly = _next_lunar_occ(today, m, eff_d, eff_leap)
            sd = next_occ
            occ_ly = next_occ_ly
        else:
            eff_leap = bool(is_leap and leap_in_year == m)
            eff_m = -m if eff_leap else m
            m_obj = LunarMonth.fromYm(y, eff_m)
            max_d = m_obj.getDayCount() if m_obj is not None else 29
            eff_d = max(1, min(int(d), max_d))
            lu = Lunar.fromYmd(y, eff_m, eff_d)
            so = lu.getSolar()
            sd = dt.date(so.getYear(), so.getMonth(), so.getDay())
            next_occ, next_occ_ly = _next_lunar_occ(today, m, eff_d, eff_leap)
            occ_ly = y
        base_lu_lbl = f'农历{"闰" if eff_leap else ""}{LUNAR_M_CN[m]}{LUNAR_D_CN[eff_d]}'
        if hasattr(Solar, 'fromYmd'):
            ny_lu = Solar.fromYmd(next_occ.year, next_occ.month, next_occ.day).getLunar()
            ny_rm = ny_lu.getMonth()
            ny_lbl = f'农历{"闰" if ny_rm < 0 else ""}{LUNAR_M_CN[abs(ny_rm)]}{LUNAR_D_CN[ny_lu.getDay()]}'
        else:
            ny_lbl = base_lu_lbl
        return {
            'ok': True, 'cal': 'lunar',
            'solar': sd.isoformat(), 'solar_y': sd.year, 'solar_m': sd.month, 'solar_d': sd.day,
            'weekday': '星期' + WEEK_CN[sd.weekday()],
            'lunar_y': occ_ly, 'lunar_m': m, 'lunar_d': eff_d, 'lunar_leap': eff_leap,
            'leap_month_in_year': leap_in_year, 'max_days': max_d,
            'lunar_label': base_lu_lbl,
            'days_from_today': (sd - today).days,
            'next_yearly_solar': next_occ.isoformat(),
            'next_yearly_days': (next_occ - today).days,
            'next_yearly_occ_year': next_occ_ly,
            'next_yearly_lunar_label': ny_lbl,
        }
    max_d = (29 if m == 2 else _pycal.monthrange(2024, m)[1]) if yearly_rule else _pycal.monthrange(y, m)[1]
    eff_d = max(1, min(int(d), max_d))
    cand_yr = _solar_in_year(today.year, m, eff_d)
    if cand_yr < today:
        cand_yr = _solar_in_year(today.year + 1, m, eff_d)
    sd = cand_yr if yearly_rule else dt.date(y, m, eff_d)
    lu_y, lu_m, lu_d, lu_leap, leap_in_y, lu_lbl, ny_lbl = sd.year, m, sd.day, False, 0, '', ''
    if Solar is not None and hasattr(Solar, 'fromYmd'):
        lu = Solar.fromYmd(sd.year, sd.month, sd.day).getLunar()
        raw_lm = lu.getMonth()
        lu_y, lu_m, lu_d, lu_leap = lu.getYear(), abs(raw_lm), lu.getDay(), (raw_lm < 0)
        leap_in_y = LunarYear.fromYear(lu_y).getLeapMonth() if LunarYear is not None else 0
        lu_lbl = f'农历{"闰" if lu_leap else ""}{LUNAR_M_CN[lu_m]}{LUNAR_D_CN[lu_d]}'
        if cand_yr == sd:
            ny_lbl = lu_lbl
        else:
            ny_lu = Solar.fromYmd(cand_yr.year, cand_yr.month, cand_yr.day).getLunar()
            ny_rm = ny_lu.getMonth()
            ny_lbl = f'农历{"闰" if ny_rm < 0 else ""}{LUNAR_M_CN[abs(ny_rm)]}{LUNAR_D_CN[ny_lu.getDay()]}'
    return {
        'ok': True, 'cal': 'solar',
        'solar': sd.isoformat(), 'solar_y': sd.year, 'solar_m': m, 'solar_d': eff_d if yearly_rule else sd.day,
        'weekday': '星期' + WEEK_CN[sd.weekday()],
        'lunar_y': lu_y, 'lunar_m': lu_m, 'lunar_d': lu_d, 'lunar_leap': lu_leap,
        'leap_month_in_year': leap_in_y, 'max_days': max_d,
        'lunar_label': lu_lbl,
        'days_from_today': (sd - today).days,
        'next_yearly_solar': cand_yr.isoformat(),
        'next_yearly_days': (cand_yr - today).days,
        'next_yearly_occ_year': cand_yr.year,
        'next_yearly_lunar_label': ny_lbl,
    }


_CD_MILESTONES = (7, 21, 30, 50, 100, 200, 500, 1000, 2000, 3000, 5000, 10000, 20000, 30000)


def _cd_marks(orig: dt.date, days: int) -> tuple:
    """(last mark, next mark) of a day count, each (days, name): round numbers of days and whole years by their date."""
    y = (orig + dt.timedelta(days=max(0, days))).year - orig.year
    marks = [(m, f'{m} 天') for m in _CD_MILESTONES]
    for n in range(max(1, y - 1), y + 3):
        if orig.year + n <= 9998:
            marks.append(((_solar_in_year(orig.year + n, orig.month, orig.day) - orig).days, f'满 {n} 年'))
    marks.sort()
    last = max((m for m in marks if m[0] <= days), default=(0, ''))
    return last, min((m for m in marks if m[0] > days), default=(days + 365, f'{days + 365} 天'))


def _cd_span_and_progress(kind: str, days: int, today: dt.date, target_iso: str, created_at: float) -> tuple:
    """Return (span_hint, progress_pct, progress_label) with 0..100 integer-friendly float."""
    if kind == 'countup':
        if days < 0:
            ad = abs(days)
            return (f'{ad} 天后开始', 0, f'将于 {target_iso} 开始累计')
        (prev, prev_name), (nxt, nxt_name) = _cd_marks(dt.date.fromisoformat(target_iso), days)
        rem = nxt - days
        if days and days == prev:
            hint = f'今天{prev_name}' if prev_name.startswith('满') else f'已达成 {days} 天里程碑'
            return (hint, 100, f'里程碑达成 · 下一目标 {nxt_name}')
        pct = max(4, min(100, round((days - prev) * 100 / max(1, nxt - prev))))
        return (f'距{"" if nxt_name.startswith("满") else " "}{nxt_name}还差 {rem} 天', pct, f'下一里程碑 {nxt_name} · 还差 {rem} 天')

    if days == 0:
        return ('就是今天', 100, '今天到期 · 重要日子')
    if days < 0:
        ad = abs(days)
        hint = '昨天' if ad == 1 else ('前天' if ad == 2 else f'已过去 {ad} 天')
        return (hint, 100, f'目标日已过去 {ad} 天')

    if days == 1:
        hint = '明天'
    elif days == 2:
        hint = '后天'
    elif days < 14:
        hint = f'{days} 天后'
    elif days < 60:
        w, r = divmod(days, 7)
        hint = f'约 {w} 周' + (f' {r} 天' if r else '')
    else:
        mo, r = divmod(days, 30)
        wk = round(days / 7)
        hint = f'约 {mo} 个月' + (f' {r} 天' if r >= 3 else '') + f' · {wk} 周'

    if kind.startswith('yearly_'):
        pct = max(4, min(99, round(max(0, 365 - min(365, days)) * 100 / 365)))
        plbl = f'年度周期进度 · 还有 {days} 天（{hint}）'
    else:
        created_d = today
        if created_at and created_at > 946684800:
            try:
                created_d = dt.datetime.fromtimestamp(created_at, _local_tz()).date()
            except (OSError, OverflowError, ValueError):
                created_d = today
        tgt_d = dt.date.fromisoformat(target_iso)
        total_d = (tgt_d - created_d).days
        if total_d > days and total_d >= 2:
            done_d = total_d - days
            pct = max(4, min(99, round(done_d * 100 / total_d)))
            plbl = f'自添加已走过 {done_d}/{total_d} 天 · 剩余 {hint}'
        else:
            pct = max(6, min(96, round(max(0, 100 - min(95, days)))))
            plbl = f'距离目标还有 {days} 天（{hint}）'
    return (hint, pct, plbl)


def _enrich_cd(item: dict, today: dt.date) -> dict:
    kind = item.get('kind') or 'once'
    cat = item.get('category') if item.get('category') in CD_CATS else _infer_cd_cat(item.get('title', ''), kind)
    start_year = item.get('start_year') if type(item.get('start_year')) is int else None
    created_at = float(item.get('created_at') or 0.0)
    anniv_num = None
    anniv_label = ''
    if kind == 'yearly_solar':
        m = int(item.get('month') or 1)
        d = int(item.get('day') or 1)
        cand = _solar_in_year(today.year, m, d)
        if cand < today:
            cand = _solar_in_year(today.year + 1, m, d)
        days = (cand - today).days
        target_iso = cand.isoformat()
        rule_lbl = f'每年公历 {m}月{d}日'
        lunar_s = _solar_lunar_str(cand)
        if start_year and cand.year > start_year:
            anniv_num = cand.year - start_year
            anniv_label = f'{anniv_num}{"周岁" if cat == "birthday" else "周年"}'
        wk = '星期' + WEEK_CN[cand.weekday()]
    elif kind == 'yearly_lunar':
        lm = int(item.get('lunar_month') or 1)
        ld = int(item.get('lunar_day') or 1)
        lp = bool(item.get('lunar_leap'))
        cand, occ_ly = _next_lunar_occ(today, lm, ld, lp)
        days = (cand - today).days
        target_iso = cand.isoformat()
        rule_lbl = f'每年农历{"闰" if lp else ""}{LUNAR_M_CN[lm]}{LUNAR_D_CN[ld]}'
        lunar_s = _solar_lunar_str(cand) or f'农历{"闰" if lp else ""}{LUNAR_M_CN[lm]}{LUNAR_D_CN[ld]}'
        if start_year and occ_ly > start_year:
            anniv_num = occ_ly - start_year
            anniv_label = f'{anniv_num}{"周岁" if cat == "birthday" else "周年"}'
        wk = '星期' + WEEK_CN[cand.weekday()]
    elif kind == 'countup':
        orig = dt.date.fromisoformat(item['date'])
        days = (today - orig).days
        target_iso = orig.isoformat()
        rule_lbl = f'起始日 {target_iso}'
        lunar_s = _solar_lunar_str(orig)
        yrs = today.year - orig.year - (today < _solar_in_year(today.year, orig.month, orig.day))   # by its date, not by 365 days
        if yrs >= 1:
            anniv_num = yrs
            anniv_label = f'满{yrs}年'
        wk = '星期' + WEEK_CN[orig.weekday()]
    else:
        tgt = dt.date.fromisoformat(item['date'])
        days = (tgt - today).days
        target_iso = tgt.isoformat()
        rule_lbl = '单次倒数'
        lunar_s = _solar_lunar_str(tgt)
        wk = '星期' + WEEK_CN[tgt.weekday()]
    span_hint, prog_pct, prog_lbl = _cd_span_and_progress(kind, days, today, target_iso, created_at)
    return {
        'id': item['id'],
        'title': item['title'],
        'kind': kind,
        'category': cat,
        'pinned': bool(item.get('pinned')),
        'who': item.get('who') or '',
        'date': item.get('date') or '',
        'month': int(item.get('month') or 0),
        'day': int(item.get('day') or 0),
        'lunar_month': int(item.get('lunar_month') or 0),
        'lunar_day': int(item.get('lunar_day') or 0),
        'lunar_leap': bool(item.get('lunar_leap')),
        'start_year': start_year,
        'created_at': created_at,
        'target_date': target_iso,
        'days': days,
        'weekday': wk,
        'lunar_str': lunar_s,
        'rule_label': rule_lbl,
        'anniv_num': anniv_num,
        'anniv_label': anniv_label,
        'span_hint': span_hint,
        'progress_pct': prog_pct,
        'progress_label': prog_lbl,
    }


def _cd_day_text(iso: str, weekday: str = '') -> str:
    """「2027年6月20日 星期日」 (this year's without the year): read out and shown, never an ISO date."""
    try:
        d = dt.date.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso or '')
    y = '' if d.year == dt.datetime.now(_local_tz()).year else f'{d.year}年'
    return f'{y}{d.month}月{d.day}日{" " + weekday if weekday else ""}'


def _cd_find(items: list, kw: str) -> list:
    """Countdowns meant by 「妈妈的生日」 (stored as 「妈妈生日」): the same name, else names holding it, else names it holds."""
    def bare(s):
        return re.sub(r"[\s的之那个「」“”'\"·,，。]|倒数日|倒计时|纪念日$", '', str(s or '')) or str(s or '')
    kw = ' '.join(str(kw or '').split())
    if not kw:
        return []
    k = bare(kw)
    return ([e for e in items if e['title'] == kw] or [e for e in items if bare(e['title']) == k]
            or [e for e in items if kw in e['title']] or [e for e in items if k in bare(e['title'])]
            or [e for e in items if len(bare(e['title'])) >= 2 and bare(e['title']) in k])


def _cd_sort_key(e: dict):
    active = (e['kind'] == 'countup' and e['days'] >= 0) or (e['kind'] != 'countup' and e['days'] >= 0)
    if e['pinned'] and active:
        return (0, 0 if e['kind'] != 'countup' else 1, e['days'] if e['kind'] != 'countup' else -e['days'], -e['created_at'])
    if e['kind'] != 'countup' and e['days'] >= 0:
        return (1, 0, e['days'], -e['created_at'])
    if e['kind'] == 'countup':
        return (2, 0 if e['days'] >= 0 else 1, -e['days'] if e['days'] >= 0 else abs(e['days']), -e['created_at'])
    return (3, 0, -e['days'], -e['created_at'])


class CountdownStore:
    _PROD_CD_PATH = Path('/var/lib/thinksmart-home/countdowns.json')

    def __init__(self, path=COUNTDOWN_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.items = []
        self.version = 1
        self.open_ui_seq = 0
        self._open_ui_mono = 0.0
        self.close_ui_seq = 0
        self._close_ui_mono = 0.0
        self._summary_memo = {'key': None, 'val': None}
        self._list_memo = {'key': None, 'val': None}
        self._sync_checked_mono = time.monotonic()
        self._path_sig = _reg_file_sig(self.path)
        self._load()

    def _sync_disk_locked(self, force: bool = False):
        now_m = time.monotonic()
        if not force and self.path == self._PROD_CD_PATH and (now_m - self._sync_checked_mono) < 1.5:
            return
        self._sync_checked_mono = now_m
        cur_sig = _reg_file_sig(self.path)
        if cur_sig != self._path_sig:
            self._path_sig = cur_sig
            self.items = []
            self._load()
            self.version += 1
            self._summary_memo = {'key': None, 'val': None}
            self._list_memo = {'key': None, 'val': None}

    def sync_disk(self):
        with self.lock:
            self._sync_disk_locked()

    def _sanitize_stored(self, raw):
        if not isinstance(raw, dict):
            return None
        cid = raw.get('id')
        title = ' '.join(str(raw.get('title') or '').split())[:CD_TITLE_MAX]
        kind = raw.get('kind')
        if not (isinstance(cid, str) and re.fullmatch(r'[0-9a-f]{12}', cid) and title and kind in CD_KINDS):
            return None
        cat = raw.get('category') if raw.get('category') in CD_CATS else _infer_cd_cat(title, kind)
        sy = raw.get('start_year')
        sy = int(sy) if type(sy) is int and 1920 <= sy <= 2099 else None
        out = {
            'id': cid, 'title': title, 'kind': kind, 'category': cat,
            'pinned': bool(raw.get('pinned')),
            'who': str(raw.get('who') or '').strip()[:8],
            'date': '', 'month': 0, 'day': 0,
            'lunar_month': 0, 'lunar_day': 0, 'lunar_leap': False,
            'start_year': sy,
            'created_at': float(raw['created_at']) if (type(raw.get('created_at')) in (int, float) and math.isfinite(raw['created_at'])) else 0.0,
        }
        try:
            if kind in ('once', 'countup'):
                d = dt.date.fromisoformat(str(raw.get('date') or ''))
                if not (1920 <= d.year <= 2099):
                    return None
                out['date'] = d.isoformat()
            elif kind == 'yearly_solar':
                m, d = int(raw.get('month') or 0), int(raw.get('day') or 0)
                dt.date(2024, m, d)
                out['month'], out['day'] = m, d
            elif kind == 'yearly_lunar':
                lm, ld = int(raw.get('lunar_month') or 0), int(raw.get('lunar_day') or 0)
                if not (1 <= lm <= 12 and 1 <= ld <= 30):
                    return None
                out['lunar_month'], out['lunar_day'], out['lunar_leap'] = lm, ld, bool(raw.get('lunar_leap'))
        except Exception:
            return None
        return out

    def _load(self):
        with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
            raw = _stored_json(self.path, 256 * 1024, list)
            if isinstance(raw, list):
                seen = set()
                loaded = []
                pinned_seen = False
                for x in raw[:MAX_COUNTDOWNS]:
                    clean = self._sanitize_stored(x)
                    if clean and clean['id'] not in seen:
                        seen.add(clean['id'])
                        if clean['pinned']:
                            if pinned_seen:
                                clean['pinned'] = False
                            else:
                                pinned_seen = True
                        loaded.append(clean)
                self.items = loaded

    def trigger_open_ui(self):
        with self.lock:
            self.open_ui_seq += 1
            self._open_ui_mono = time.monotonic()
            return self.open_ui_seq

    def is_open_ui_fresh(self) -> bool:
        return self.open_ui_seq > 0 and (time.monotonic() - self._open_ui_mono) < 18.0

    def trigger_close_ui(self):
        with self.lock:
            self.close_ui_seq += 1
            self._close_ui_mono = time.monotonic()
            return self.close_ui_seq

    def is_close_ui_fresh(self) -> bool:
        return self.close_ui_seq > 0 and (time.monotonic() - self._close_ui_mono) < 18.0

    def upsert(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError('参数格式错误')
        cid = payload.get('id')
        is_edit = bool(cid)
        if is_edit and (not isinstance(cid, str) or not re.fullmatch(r'[0-9a-f]{12}', cid)):
            raise ValueError('条目 ID 无效')
        title = ' '.join(str(payload.get('title') or '').split())
        if not title:
            raise ValueError('请填写倒数日名称')
        if len(title) > CD_TITLE_MAX:
            raise ValueError(f'名称最多 {CD_TITLE_MAX} 个字')
        kind = str(payload.get('kind') or 'once').strip()
        if kind not in CD_KINDS:
            raise ValueError('不支持的日期类型')
        raw_cat = str(payload.get('category') or '').strip()
        cat = raw_cat if raw_cat in CD_CATS else _infer_cd_cat(title, kind)
        who = str(payload.get('who') or '').strip()[:8]
        sy_raw = payload.get('start_year')
        start_year = None
        if sy_raw not in (None, '', 0, '0', False):
            if isinstance(sy_raw, bool):
                raise ValueError('起始年份需在 1920 到 2099 之间')
            try:
                sy_val = int(sy_raw)
                if not (1920 <= sy_val <= 2099):
                    raise ValueError()
                start_year = sy_val
            except (TypeError, ValueError, OverflowError):
                raise ValueError('起始年份需在 1920 到 2099 之间') from None

        rec = {
            'id': cid or secrets.token_hex(6),
            'title': title, 'kind': kind, 'category': cat,
            'pinned': False, 'who': who,
            'date': '', 'month': 0, 'day': 0,
            'lunar_month': 0, 'lunar_day': 0, 'lunar_leap': False,
            'start_year': start_year if kind in ('yearly_solar', 'yearly_lunar') else None,
            'created_at': time.time(),
        }
        if kind in ('once', 'countup'):
            d_str = str(payload.get('date') or '').strip()
            try:
                d_obj = dt.date.fromisoformat(d_str)
            except ValueError:
                raise ValueError('请选择有效的公历日期（YYYY-MM-DD）') from None
            min_y = 1920 if kind == 'countup' else 1950
            if not (min_y <= d_obj.year <= 2099):
                raise ValueError(f'年份需在 {min_y} 到 2099 之间')
            rec['date'] = d_obj.isoformat()
        elif kind == 'yearly_solar':
            m_val, d_val = payload.get('month'), payload.get('day')
            if (m_val is None or d_val is None) and payload.get('date'):
                ds = str(payload.get('date')).strip()
                m_iso = re.fullmatch(r'(?:(\d{4})-)?(\d{1,2})-(\d{1,2})', ds)
                if m_iso:
                    m_val, d_val = int(m_iso.group(2)), int(m_iso.group(3))
            if isinstance(m_val, bool) or isinstance(d_val, bool):
                raise ValueError('请选择有效的公历月和日')
            try:
                m_i, d_i = int(m_val), int(d_val)
                dt.date(2024, m_i, d_i)
            except (TypeError, ValueError, OverflowError):
                raise ValueError('请选择有效的公历月和日') from None
            rec['month'], rec['day'] = m_i, d_i
        elif kind == 'yearly_lunar':
            if Solar is None or Lunar is None:
                raise ValueError('农历组件暂不可用')
            lm_raw, ld_raw = payload.get('lunar_month'), payload.get('lunar_day')
            if isinstance(lm_raw, bool) or isinstance(ld_raw, bool):
                raise ValueError('请选择有效的农历月和日')
            try:
                lm_i, ld_i = int(lm_raw), int(ld_raw)
            except (TypeError, ValueError, OverflowError):
                raise ValueError('请选择有效的农历月和日') from None
            if not (1 <= lm_i <= 12 and 1 <= ld_i <= 30):
                raise ValueError('农历月份需在 1-12、日期需在 1-30 之间')
            rec['lunar_month'] = lm_i
            rec['lunar_day'] = ld_i
            rec['lunar_leap'] = bool(payload.get('lunar_leap'))

        today = dt.datetime.now(_local_tz()).date()
        with self.lock:
            self._sync_disk_locked()
            existing_idx = next((i for i, x in enumerate(self.items) if x['id'] == rec['id']), None)
            if is_edit and existing_idx is None:
                raise LookupError('要修改的倒数日不存在')
            same = ('title', 'kind', 'date', 'month', 'day', 'lunar_month', 'lunar_day', 'lunar_leap')
            twin = None if is_edit else next((x for x in self.items if all(x.get(k) == rec[k] for k in same)), None)
            if twin is not None:   # added again (a second tap, or sent again after a timeout)
                return dict(_enrich_cd(twin, today), existing=True)
            if existing_idx is None and len(self.items) >= MAX_COUNTDOWNS:
                raise OverflowError(f'倒数日最多保存 {MAX_COUNTDOWNS} 条，请先删除旧条目')
            if 'pinned' in payload and payload['pinned'] is not None:
                want_pin = bool(payload['pinned'])
            elif existing_idx is not None:
                want_pin = bool(self.items[existing_idx].get('pinned'))
            else:
                want_pin = False
            rec['pinned'] = want_pin
            if existing_idx is not None:
                rec['created_at'] = self.items[existing_idx].get('created_at') or rec['created_at']
                if 'who' not in payload:
                    rec['who'] = self.items[existing_idx].get('who') or ''
            next_items = []
            for i, x in enumerate(self.items):
                if i == existing_idx:
                    next_items.append(rec)
                else:
                    nx = dict(x)
                    if want_pin and nx.get('pinned'):
                        nx['pinned'] = False
                    next_items.append(nx)
            if existing_idx is None:
                next_items.append(rec)
            _write_private_json(self.path, next_items)
            self._path_sig = _reg_file_sig(self.path)
            self.items = next_items
            self.version += 1
            return _enrich_cd(rec, today)

    def set_pin(self, cid: str, pinned=None) -> dict:
        if not isinstance(cid, str) or not re.fullmatch(r'[0-9a-f]{12}', cid):
            raise ValueError('条目 ID 无效')
        today = dt.datetime.now(_local_tz()).date()
        with self.lock:
            self._sync_disk_locked()
            target = next((x for x in self.items if x['id'] == cid), None)
            if target is None:
                raise LookupError('这条倒数日不存在')
            want_pin = (not target.get('pinned')) if pinned is None else bool(pinned)
            next_items = []
            saved = None
            for x in self.items:
                nx = dict(x)
                if nx['id'] == cid:
                    nx['pinned'] = want_pin
                    saved = nx
                elif want_pin and nx.get('pinned'):
                    nx['pinned'] = False
                next_items.append(nx)
            _write_private_json(self.path, next_items)
            self._path_sig = _reg_file_sig(self.path)
            self.items = next_items
            self.version += 1
            return _enrich_cd(saved, today)

    def remove(self, cid: str) -> dict:
        if not isinstance(cid, str) or not re.fullmatch(r'[0-9a-f]{12}', cid):
            raise ValueError('条目 ID 无效')
        today = dt.datetime.now(_local_tz()).date()
        with self.lock:
            self._sync_disk_locked()
            target = next((x for x in self.items if x['id'] == cid), None)
            if target is None:
                raise LookupError('这条倒数日已经不在了')
            next_items = [x for x in self.items if x['id'] != cid]
            _write_private_json(self.path, next_items)
            self._path_sig = _reg_file_sig(self.path)
            self.items = next_items
            self.version += 1
            return _enrich_cd(target, today)

    def clear_expired(self, today: dt.date = None) -> int:
        today = today or dt.datetime.now(_local_tz()).date()
        today_iso = today.isoformat()
        with self.lock:
            self._sync_disk_locked()
            kept = [x for x in self.items if not (x.get('kind') == 'once' and str(x.get('date') or '') < today_iso)]
            removed_n = len(self.items) - len(kept)
            if removed_n > 0:
                _write_private_json(self.path, kept)
                self._path_sig = _reg_file_sig(self.path)
                self.items = kept
                self.version += 1
            return removed_n

    def list_enriched(self, today: dt.date = None) -> list:
        today = today or dt.datetime.now(_local_tz()).date()
        use_memo = (Solar is _ORIG_SOLAR and Lunar is not None) or Solar is None
        with self.lock:
            self._sync_disk_locked()
            key = (today.isoformat(), self.version)
            if use_memo and self._list_memo['key'] == key and self._list_memo['val'] is not None:
                return [dict(x) for x in self._list_memo['val']]
            snap = [dict(x) for x in self.items]
        out = [_enrich_cd(x, today) for x in snap]
        out.sort(key=_cd_sort_key)
        if use_memo:
            with self.lock:
                if key == (today.isoformat(), self.version):
                    self._list_memo = {'key': key, 'val': tuple(dict(x) for x in out)}
        return out

    def state_summary(self, today: dt.date = None) -> dict:
        today = today or dt.datetime.now(_local_tz()).date()
        with self.lock:
            self._sync_disk_locked()
            key = (today.isoformat(), self.version)
            if self._summary_memo['key'] == key and self._summary_memo['val'] is not None:
                return self._summary_memo['val']
        enriched = self.list_enriched(today)
        active = [e for e in enriched if e['kind'] == 'countup' or e['days'] >= 0]
        today_items = [e for e in active if e['kind'] != 'countup' and e['days'] == 0]
        top = active[0] if active else None
        nxt = active[1] if len(active) > 1 else None
        val = {
            'seq': self.version,
            'count': len(enriched),
            'active_count': len(active),
            'top': top,
            'next': nxt,
            'today_items': today_items,
        }
        with self.lock:
            if key == (today.isoformat(), self.version):
                self._summary_memo = {'key': key, 'val': val}
        return val

    def marks_for_dates(self, date_isos: list) -> dict:
        if not date_isos:
            return {}
        with self.lock:
            self._sync_disk_locked()
            if not self.items:
                return {}
            snap = [dict(x) for x in self.items]
        parsed_dates = []
        years = set()
        for iso in date_isos:
            try:
                d = dt.date.fromisoformat(iso)
                parsed_dates.append((iso, d))
                years.add(d.year)
            except ValueError:
                continue
        if not parsed_dates:
            return {}
        # Precompute lunar occurrence solar dates for candidate lunar years once per item (O(items) instead of O(42))
        lunar_by_iso = {}
        if Solar is not None:
            cand_lys = sorted({y + off for y in years for off in (-1, 0, 1)})
            for x in snap:
                if x['kind'] != 'yearly_lunar':
                    continue
                for ly in cand_lys:
                    if x.get('start_year') and ly < x['start_year']:
                        continue
                    occ = _lunar_occ_in_year(ly, x['lunar_month'], x['lunar_day'], x['lunar_leap'])
                    if occ is not None:
                        lunar_by_iso.setdefault(occ.isoformat(), []).append(x)
        marks = {}
        for iso, d in parsed_dates:
            hits = []
            for x in snap:
                k = x['kind']
                if k == 'once':
                    if x['date'] == iso:
                        hits.append(x)
                elif k == 'countup':
                    if x['date'] == iso:
                        hits.append(x)
                    else:
                        orig = dt.date.fromisoformat(x['date'])
                        if d > orig and d == _solar_in_year(d.year, orig.month, orig.day):
                            hits.append(x)
                elif k == 'yearly_solar':
                    if (not x.get('start_year') or d.year >= x['start_year']) and d == _solar_in_year(d.year, x['month'], x['day']):
                        hits.append(x)
            for lx in lunar_by_iso.get(iso, ()):
                if all(h['id'] != lx['id'] for h in hits):
                    hits.append(lx)
            if hits:
                hits.sort(key=lambda it: (0 if it.get('pinned') else 1, 0 if it.get('category') in ('birthday', 'exam') else 1))
                marks[iso] = [{'id': h['id'], 'title': h['title'], 'category': h['category'], 'kind': h['kind']} for h in hits[:3]]
        return marks


def make_app(inbox=None, countdowns=None):
    inbox = inbox or Inbox()
    if countdowns is None:
        cd_path = (inbox.path.parent / 'countdowns.json') if isinstance(getattr(inbox, 'path', None), Path) else COUNTDOWN_PATH
        countdowns = CountdownStore(cd_path)
    weather = Weather()
    clip_player = SpeakerClipPlayer()
    voice_recorder = ScreenVoiceRecorder()
    state_cache = {'at': 0.0, 'value': None}
    music_etag_box = {'etag': '', 'data': None}
    study_etag_box = {'etag': '', 'data': None}
    study_idle_memo = {'at': -1e9, 'dsig': None, 'data': None}
    study_good = {'at': -1e9, 'data': None}

    def _study_held(study):
        """学习服务偶尔慢一拍（1.5 秒没答上）：专注还在走，就按上一次的接着算 20 秒，不让屏幕以为专注没了（那会把专注页关掉）。"""
        now_m = time.monotonic()
        if isinstance(study, dict):
            study_good.update(at=now_m, data=study)
            return study
        old, gap = study_good['data'], now_m - study_good['at']
        foc = old.get('focus') if isinstance(old, dict) else None
        if isinstance(foc, dict) and foc.get('phase') and gap < 20.0 and type(foc.get('remaining')) in (int, float) and foc['remaining'] > gap:
            return {**old, 'focus': {**foc, 'remaining': int(foc['remaining'] - gap)}}
        return study
    lyrics_etag_box = {'etag': '', 'data': None}
    state_lock = asyncio.Lock()
    state_gen = 0

    def _etag_of(raw_bytes):
        return f'"{hashlib.blake2b(raw_bytes, digest_size=8).hexdigest()}"'

    def _json_etag_resp(request, payload, sem=None):
        body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        etag = _etag_of(body if sem is None else json.dumps(sem, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers={'ETag': etag})
        return web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag})

    def _memo_resp(request, memo, key, build_fn, max_len=8):
        hit = memo.get(key)
        if hit is None:
            body = json.dumps(build_fn(), ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            hit = (_etag_of(body), body)
            if len(memo) >= max_len:
                memo.clear()
            memo[key] = hit
        etag, body = hit
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers={'ETag': etag})
        return web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag})

    def _apply_common_headers(resp, origin, request):
        if getattr(resp, 'prepared', False):
            return resp
        if origin is not None:
            resp.headers['Access-Control-Allow-Origin'] = origin
            resp.headers['Vary'] = 'Origin'
            resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
            resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, If-None-Match'
            if request.path == '/api/home/muse/card/action':
                resp.headers['Access-Control-Allow-Headers'] += ', X-TS-Room-Revision, X-TS-Room-Key'
            resp.headers['Access-Control-Expose-Headers'] = 'ETag'
            resp.headers['Access-Control-Max-Age'] = '600'
        resp.headers.setdefault('Cache-Control', 'no-store')
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        return resp

    @web.middleware
    async def guard(request, handler):
        if request.remote not in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            raise web.HTTPForbidden()
        if (request.headers.get('Host') or '').lower() not in ALLOWED_HOSTS:
            raise web.HTTPForbidden()
        origin = request.headers.get('Origin')
        if origin is not None and origin not in ALLOWED_ORIGINS:
            raise web.HTTPForbidden()
        if request.headers.get('Sec-Fetch-Site') == 'cross-site':
            if not (
                (origin is not None and origin in ALLOWED_ORIGINS)
                or (origin is None and request.method in ('GET', 'HEAD') and request.headers.get('Sec-Fetch-Dest') == 'iframe')
            ):
                raise web.HTTPForbidden()
        try:
            if request.method != 'OPTIONS' and request.method == 'POST':
                if request.path == '/api/home/messages/voice':
                    if request.content_type not in ('audio/wav', 'audio/x-wav', 'application/octet-stream', 'application/json'):
                        raise web.HTTPUnsupportedMediaType()
                elif request.content_type != 'application/json':
                    raise web.HTTPUnsupportedMediaType()
            resp = await handler(request)
        except web.HTTPException as exc:
            if exc.status != 403:
                _apply_common_headers(exc, origin, request)
            raise
        return _apply_common_headers(resp, origin, request)

    app = web.Application(client_max_size=2100 * 1024, middlewares=[guard])

    def internal(request):
        if request.headers.get('X-TS-Internal') != '1' or any(request.headers.get(h) is not None for h in ('Origin', 'Referer', 'Sec-Fetch-Site', 'Sec-Fetch-Mode')):
            raise web.HTTPForbidden()

    async def body_of(request, max_bytes=16384):
        raw = await _read_bounded(request.content, max_bytes)
        if len(raw) > max_bytes:
            raise web.HTTPRequestEntityTooLarge(max_size=max_bytes, actual_size=len(raw))
        try:
            body = json.loads(
                raw.decode('utf-8'),
                parse_constant=lambda _c: (_ for _ in ()).throw(ValueError('non-finite constant')),
            ) if raw else None
        except (ValueError, UnicodeDecodeError):
            raise web.HTTPBadRequest()
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        return body

    static_cache = {}
    # Keep the shared shell hot. Load optional pages only on request.
    lazy_assets = {'vista.css', 'vista.js', 'spectrum.css', 'spectrum.js', 'buddy.js',
                   'didi.html', 'didi.js', 'didi.css', 'gallery.js', 'photo_frame.js', 'photo_frame.css', 'photo_core.js', 'ha_panel.js', 'ha_panel.css'}

    def _static_etag(st):
        return f'"{st.st_ino:x}-{st.st_mtime_ns:x}-{st.st_size:x}"'

    def _load_static_entry(name: str, compress: bool):
        path = SHARE / name
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_size > 1024 * 1024:
                raise OSError()
            buf, rem = io.BytesIO(), 1024 * 1024 + 1
            while rem > 0:
                b = os.read(fd, min(65536, rem))
                if not b:
                    break
                buf.write(b)
                rem -= len(b)
            if buf.tell() > 1024 * 1024:
                raise OSError()
            data = buf.getvalue()
            key = (fst.st_ino, fst.st_mtime_ns, fst.st_size)
            etag = _static_etag(fst)
        finally:
            os.close(fd)
        gz_data = gzip.compress(data, compresslevel=6, mtime=0) if compress and len(data) >= 1024 else None
        entry = (key, data, gz_data, etag, time.monotonic())
        if name not in lazy_assets:
            static_cache[name] = entry
        return data, gz_data, etag

    def static_file(name, ctype, extra=None):
        is_text = ctype.startswith('text/') or ctype in ('application/json', 'application/javascript')
        if name not in lazy_assets:
            with contextlib.suppress(OSError):
                _load_static_entry(name, is_text)

        def response_headers(etag, can_gzip, want_gz):
            if want_gz:
                etag = f'"{etag[1:-1]}-gz"'
            headers = {'Cache-Control': 'no-cache', 'ETag': etag}
            if can_gzip:
                headers['Vary'] = 'Accept-Encoding'
            if extra:
                headers.update(extra)
            return headers

        async def handler(request):
            path = SHARE / name
            now_m = time.monotonic()
            cached = static_cache.get(name)
            inm = request.headers.get('If-None-Match')
            gzip_ok = is_text and accepts_gzip(request.headers.get('Accept-Encoding'))
            try:
                if cached and SHARE == Path('/usr/local/share/thinksmart-home') and (now_m - cached[4]) < 2.0:
                    data, gz_data, etag = cached[1], cached[2], cached[3]
                else:
                    st = path.lstat()
                    if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
                        raise OSError()
                    key = (st.st_ino, st.st_mtime_ns, st.st_size)
                    if cached and cached[0] == key:
                        data, gz_data, etag = cached[1], cached[2], cached[3]
                        static_cache[name] = (key, data, gz_data, etag, now_m)
                    else:
                        # Returning to a theme usually needs only a 304. Validate the variant before I/O.
                        if inm:
                            can_gzip = is_text and st.st_size >= 1024
                            headers = response_headers(_static_etag(st), can_gzip, can_gzip and gzip_ok)
                            if etag_matches(inm, headers['ETag']):
                                return web.Response(status=304, headers=headers)
                        compress = is_text if name not in lazy_assets else gzip_ok
                        data, gz_data, etag = await asyncio.get_running_loop().run_in_executor(
                            _IO_POOL, _load_static_entry, name, compress)
            except OSError:
                raise web.HTTPNotFound()
            want_gz = gzip_ok and gz_data is not None
            headers = response_headers(etag, is_text and len(data) >= 1024, want_gz)
            if etag_matches(inm, headers['ETag']):
                return web.Response(status=304, headers=headers)
            if want_gz:
                headers['Content-Encoding'] = 'gzip'
                return web.Response(body=gz_data, content_type=ctype, charset='utf-8', headers=headers)
            if is_text:
                return web.Response(body=data, content_type=ctype, charset='utf-8', headers=headers)
            return web.Response(body=data, content_type=ctype, headers=headers)
        return handler

    # 2026-12-18 Claude r89：画报主题的天气照片 /wx/<天气>-<时段>.webp（SHARE/wx，Wikimedia Commons 精选风景照，出处在同目录
    # CREDITS.md）。只认这种名字、只给普通文件；浏览器缓存一周，gallery.js 换照片时改 ?v=。
    wx_photo_re = re.compile(r'[a-z]{3,8}-[a-z]{3,6}')

    async def get_wx_photo(request):
        name = request.match_info.get('name', '')
        if not wx_photo_re.fullmatch(name):
            raise web.HTTPNotFound()
        return await cached_asset(request, SHARE / 'wx' / f'{name}.webp', 'image/webp')

    # 2026-12-23 Claude r116：窗景主题的照片、磨砂版、整页底和数字字体（SHARE/vista，出处在同目录 CREDITS.md）
    vista_re = re.compile(r'(?:q-)?[a-z]{3,8}-[lp](?:-g)?\.webp|num(?:-t)?\.ttf')

    async def get_vista_asset(request):
        name = request.match_info.get('name', '')
        if not vista_re.fullmatch(name):
            raise web.HTTPNotFound()
        return await cached_asset(request, SHARE / 'vista' / name, 'font/ttf' if name.endswith('.ttf') else 'image/webp')

    async def cached_asset(request, path, ctype):
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
                raise OSError()
        except OSError:
            raise web.HTTPNotFound()
        etag = f'"{path.parent.name}-{st.st_mtime_ns:x}-{st.st_size:x}"'
        headers = {'ETag': etag, 'Cache-Control': 'public, max-age=604800', 'X-Content-Type-Options': 'nosniff'}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=headers)
        try:
            data = await asyncio.get_running_loop().run_in_executor(_IO_POOL, path.read_bytes)
        except OSError:
            raise web.HTTPNotFound()
        return web.Response(body=data, content_type=ctype, headers=headers)

    csp = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; media-src 'self'; "
           "img-src 'self' data: http://127.0.0.1:8091 http://localhost:8091 https://*.gtimg.cn http://*.gtimg.cn https://gtimg.cn https://*.qq.com http://*.qq.com https://qq.com https://*.qlogo.cn http://*.qlogo.cn https://*.qpic.cn http://*.qpic.cn https://*.music.126.net http://*.music.126.net https://*.126.net; connect-src 'self' http://127.0.0.1:8091 http://localhost:8091; "
           "frame-ancestors 'self' http://127.0.0.1:8090 http://localhost:8090")

    state_etag_memo = {'sem_key': None, 'etag': ''}
    inbox_state_memo = {'ver': -1, 'msgs': None}
    weather_memo = {}
    weather_detail_memo = {}
    cal_memo = {}
    inbox_memo = {}
    msgs_memo = {}

    VALID_AMBIENTS = frozenset({
        'rain', 'waves', 'forest', 'stream', 'night', 'sleep_piano',
        'fireplace', 'library', 'singing_bowl',
        'white_noise', 'pink_noise', 'brown_noise',
        'deep_study', 'cozy_read', 'deep_sleep',
    })
    ambient_owner = {'focus': False, 'timer': False}
    ambient_seen = [False]
    manual_amb_guard = [False]
    owned_amb_seq = [None]
    amb_op_gen = [0]
    play_op_gen = [0]
    focus_amb_handle = [None]
    focus_amb_retries = [0]
    focus_phase = [None]
    home_audio_ducked = [False]
    home_duck_hold = [0]
    timer_duck_count = [0]
    timer_say_sent = [False]
    voice_reply_lock = asyncio.Lock()
    app_loop = [None]
    bg_tasks = set()

    def _spawn_bg(coro):
        try:
            t = asyncio.create_task(coro)
        except RuntimeError:
            coro.close()
            return None
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)
        return t

    def _note_owned_amb(data):
        amb_d = data.get('ambient') if isinstance(data, dict) else None
        owned_amb_seq[0] = amb_d.get('seq') if (isinstance(amb_d, dict) and type(amb_d.get('seq')) is int) else None
        if isinstance(amb_d, dict):
            ambient_seen[0] = True

    duck_gen = [0]

    async def _duck_home_audio(seconds: float = 24.0):
        duck_gen[0] += 1
        sess = app.get(SESSION)
        if sess is not None and not sess.closed:
            st_code, _ = await _post_json(sess, f'{MUSIC}/control', {'action': 'duck', 'seconds': seconds, 'source': 'home'}, 1.5)
            if st_code == 200:
                home_audio_ducked[0] = True

    async def _unduck_home_audio_if_idle():
        if not home_audio_ducked[0]:
            return
        if home_duck_hold[0] > 0 or clip_player.is_playing or voice_recorder.is_recording:
            return
        g = duck_gen[0]
        sess = app.get(SESSION)
        if sess is None or sess.closed:
            home_audio_ducked[0] = False
            return
        st_code = 0
        with contextlib.suppress(Exception):
            st_code, _ = await _post_json(sess, f'{MUSIC}/control', {'action': 'unduck', 'source': 'home'}, 1.5)
        if st_code == 200 and duck_gen[0] == g and home_duck_hold[0] <= 0 and not clip_player.is_playing and not voice_recorder.is_recording:
            home_audio_ducked[0] = False

    async def _unduck_timer_study_if_idle():
        if timer_duck_count[0] > 0:
            return
        sess = app.get(SESSION)
        if sess is not None and not sess.closed:
            with contextlib.suppress(Exception):
                await _post_json(sess, f'{MUSIC}/control', {'action': 'unduck', 'source': 'study'}, 1.5)

    def _plg_on(pid: str) -> bool:
        if _ts_plugins is None:
            return pid not in ('muse', 'home_assistant', 'didi')
        return _ts_plugins.is_plugin_enabled(pid)

    def _plg_off_resp(msg: str):
        return web.json_response({'ok': False, 'error': msg}, status=503, headers={'Cache-Control': 'no-store'})

    async def _voice_say_internal(sess, payload: dict, timeout_s: float = 3.0):
        if sess is None or getattr(sess, 'closed', False):
            return 0, None
        hdrs = {'X-TS-Internal': '1'}
        if _plg_on('study'):
            st_c, data = await _post_json(sess, f'{STUDY}/api/voice/say', payload, timeout_s, hdrs)
            if st_c != 0:
                return st_c, data
        return await _post_json(sess, f'{CLIENT_API}/api/voice/say', payload, timeout_s, hdrs)

    async def _cancel_timer_voice_say():
        if not timer_say_sent[0]:
            return
        timer_say_sent[0] = False
        sess = app.get(SESSION)
        if sess is not None and not sess.closed:
            with contextlib.suppress(Exception):
                await _voice_say_internal(sess, {'cancel_tag': 'timer_alarm'}, 1.5)

    def _schedule_unduck_check():
        lp = app_loop[0]
        if lp is not None and not lp.is_closed():
            with contextlib.suppress(RuntimeError):
                lp.call_soon_threadsafe(lambda: _spawn_bg(_unduck_home_audio_if_idle()))

    def _clear_all_amb_owners():
        amb_op_gen[0] += 1
        ambient_seen[0] = False
        owned_amb_seq[0] = None
        ambient_owner['focus'] = False
        ambient_owner['timer'] = False
        _cancel_focus_amb()

    def _forget_state():
        nonlocal state_gen
        state_gen += 1
        state_cache['value'] = None
        music_etag_box['etag'] = ''
        study_etag_box['etag'] = ''
        study_idle_memo['data'] = None
        state_etag_memo['sem_key'] = None

    def _cancel_focus_amb():
        focus_amb_retries[0] = 0
        if focus_amb_handle[0] is not None:
            focus_amb_handle[0].cancel()
            focus_amb_handle[0] = None

    async def _stop_owned_ambient(kind: str) -> bool:
        was = ambient_owner.get(kind, False)
        ambient_owner[kind] = False
        if kind == 'focus':
            _cancel_focus_amb()
        sent_off = False
        if was and not any(ambient_owner.values()):
            amb_op_gen[0] += 1
            my_amb_gen = amb_op_gen[0]
            exp_seq = owned_amb_seq[0]
            owned_amb_seq[0] = None
            ambient_seen[0] = False
            sess = app.get(SESSION)
            if sess is not None and not sess.closed:
                should_stop = True
                if exp_seq is not None:
                    cur_st = await _get_json(sess, f'{MUSIC}/status?lite=1', 1.2)
                    if isinstance(cur_st, dict):
                        cur_amb = cur_st.get('ambient')
                        if not isinstance(cur_amb, dict) or (type(cur_amb.get('seq')) is int and cur_amb['seq'] != exp_seq):
                            should_stop = False
                if amb_op_gen[0] != my_amb_gen or any(ambient_owner.values()) or owned_amb_seq[0] is not None:
                    should_stop = False
                if should_stop:
                    await _post_json(sess, f'{MUSIC}/ambient', {'preset': 'off'}, 3.0)
                    sent_off = True
                _forget_state()
        return sent_off

    async def _ensure_ambient_off(sess):
        manual_amb_guard[0] = False
        _clear_all_amb_owners()
        if sess is not None and not sess.closed:
            cur_st = await _get_json(sess, f'{MUSIC}/status?lite=1', 1.2)
            if isinstance(cur_st, dict) and cur_st.get('ambient'):
                await _post_json(sess, f'{MUSIC}/ambient', {'preset': 'off'}, 3.0)
                _forget_state()

    def _arm_focus_amb_check(delay_sec: float):
        if focus_amb_handle[0] is not None:
            focus_amb_handle[0].cancel()
            focus_amb_handle[0] = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _check():
            if not ambient_owner['focus']:
                return
            my_gen = amb_op_gen[0]
            sess = app.get(SESSION)
            if sess is not None and not sess.closed:
                st = await _get_json(sess, f'{STUDY}/api/study', 1.5)
                if amb_op_gen[0] != my_gen or not ambient_owner['focus']:
                    return
                if st is None:
                    focus_amb_retries[0] += 1
                    if focus_amb_retries[0] <= 6:
                        _arm_focus_amb_check(5.0)
                        return
                else:
                    focus_amb_retries[0] = 0
                    foc = st.get('focus') if isinstance(st.get('focus'), dict) else {}
                    if foc.get('phase') == 'focus':
                        rem = max(2.0, float(foc.get('remaining') or 2.0) + 1.0)
                        _arm_focus_amb_check(rem)
                        return
            if amb_op_gen[0] != my_gen or not ambient_owner['focus']:
                return
            await _stop_owned_ambient('focus')

        focus_amb_handle[0] = loop.call_later(max(1.0, delay_sec), lambda: _spawn_bg(_check()))

    alarm_cancel_ev = asyncio.Event()

    def _alarm_stale(alarm_seq) -> bool:
        return desk_timer.phase != 'done' or (alarm_seq is not None and desk_timer.seq != alarm_seq)

    def _poke_home_display(by='timer'):
        if send_preview is None or inbox.path != Path('/var/lib/thinksmart-home/messages.json'):
            return
        if CALL_FLAG.exists() or MIRROR_FLAG.exists():
            return
        with contextlib.suppress(OSError):
            send_preview({'wake': True, 'by': by})

    async def _on_timer_alarm(label, total_sec, alarm_seq=None):
        if _alarm_stale(alarm_seq):
            return
        alarm_cancel_ev.clear()
        await _stop_owned_ambient('timer')
        if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq) or _media_busy():
            return
        _poke_home_display()
        sess = app.get(SESSION)
        ducked = False
        if sess is not None and not sess.closed:
            m_st = await _get_json(sess, f'{MUSIC}/status?lite=1', 1.2)
            if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq):
                return
            if isinstance(m_st, dict) and (m_st.get('playing') or m_st.get('ambient')):
                st_code, _ = await _post_json(sess, f'{MUSIC}/control', {'action': 'duck', 'source': 'study'}, 1.5)
                ducked = st_code == 200
        if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq):
            if ducked:
                await _unduck_timer_study_if_idle()
            return
        if ducked:
            timer_duck_count[0] += 1
        handed_to_study = False
        try:
            try:
                clip_player.play_timer_chime(on_done=_schedule_unduck_check)
            except TypeError:
                clip_player.play_timer_chime()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(alarm_cancel_ev.wait(), 1.15)
            if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq) or _media_busy():
                clip_player.stop()
                return
            if sess is not None and not sess.closed:
                dur_a = f'{total_sec}秒' if total_sec < 60 else (f'{total_sec // 60}分钟' if total_sec % 60 == 0 else f'{total_sec // 60}分{total_sec % 60}秒')
                txt = f'{label}倒计时时间到啦' if label else f'{dur_a}倒计时时间到啦'
                say_body = {'text': txt[:60], 'tag': 'timer_alarm'}
                if ducked:
                    say_body['from_duck'] = True
                timer_say_sent[0] = True
                st_code, _ = await _voice_say_internal(sess, say_body, 3.0)
                if st_code != 200:
                    timer_say_sent[0] = False
                else:
                    handed_to_study = ducked
                    if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq):
                        timer_say_sent[0] = False
                        await _voice_say_internal(sess, {'cancel_tag': 'timer_alarm'}, 1.5)
        finally:
            if ducked:
                timer_duck_count[0] = max(0, timer_duck_count[0] - 1)
                if not handed_to_study:
                    await _unduck_timer_study_if_idle()

    desk_timer = DeskTimer(_forget_state, _on_timer_alarm, timer_path=(inbox.path.parent / 'timer.json'))
    app[DESK_TIMER] = desk_timer
    eff_state = inbox.path.parent if (inbox is not None and getattr(inbox, 'path', None) is not None) else STATE

    usb_cam_cache = {'at': -1e9, 'tag': ''}
    usb_ino_memo = {}
    tutor_sig_cache = {'at': -1e9, 'ns': 0}
    study_dsig_memo = {'at': -1e9, 'val': ((0, 0), (0, 0))}
    music_pub_memo = {'source': None, 'sr': None, 'val': None}
    study_pub_memo = {'source': None, 'val': None}
    alarms_etag_box = {'etag': None, 'data': None}
    alarms_full_etag_box = {'etag': None, 'data': None}
    alarms_memo = {'at': -1e9, 'items': [], 'total': 0}

    def _take_alarms(al_raw):
        """小麦给的闹钟表：主页只要最先响的 4 条和总数（吃药提醒另有一栏）。没拿到就留着上次的。"""
        if not (isinstance(al_raw, dict) and isinstance(al_raw.get('items'), list)):
            return
        rows = [x for x in al_raw['items'] if isinstance(x, dict) and not str(x.get('label') or '').startswith(MED_ALARM_PREFIX)]
        items = [{k: x[k] for k in ('id', 'kind', 'type', 'label', 'at', 'when', 'in', 'repeat') if x.get(k) not in (None, '')} for x in rows[:4]]
        alarms_memo.update(items=items, total=len(rows),
                           sig=(len(rows), *((x.get('id'), x.get('at'), x.get('label'), x.get('repeat')) for x in items)))
    MED_ALARM_PREFIX = '吃药提醒 · '

    def _tutor_wake_token() -> str:
        now_m = time.monotonic()
        sig_env = os.environ.get('TUTOR_OPEN_SIGNAL')
        if not sig_env and (now_m - tutor_sig_cache['at'] < 0.8):
            sig_ns = tutor_sig_cache['ns']
        else:
            sig_ns = 0
            with contextlib.suppress(OSError):
                sig_p = Path(sig_env or '/run/user/1000/thinksmart-tutor-open.json')
                sig_ns = int(sig_p.stat().st_mtime_ns)
            if not sig_env:
                tutor_sig_cache['at'] = now_m
                tutor_sig_cache['ns'] = sig_ns
        v4l_env = os.environ.get('HOME_V4L2_DIR')
        if v4l_env or (now_m - usb_cam_cache['at'] >= 3.0):
            v4l_dir = Path(v4l_env or '/sys/class/video4linux')
            cams = []
            seen_inos = set()
            with contextlib.suppress(OSError):
                with os.scandir(v4l_dir) as it:
                    for entry in it:
                        if not entry.name.startswith('video'):
                            continue
                        if not v4l_env:
                            try:
                                st_e = entry.stat(follow_symlinks=False)
                                ikey = (entry.name, st_e.st_ino, st_e.st_ctime_ns)
                            except OSError:
                                continue
                            seen_inos.add(ikey)
                            is_usb = usb_ino_memo.get(ikey)
                            if is_usb is None:
                                is_usb = '.usb/' in os.path.realpath(entry.path)
                                usb_ino_memo[ikey] = is_usb
                        else:
                            is_usb = '.usb/' in os.path.realpath(entry.path)
                        if is_usb:
                            cams.append(entry.name)
            if not v4l_env and len(usb_ino_memo) > 16:
                for k_old in [k for k in usb_ino_memo if k not in seen_inos]:
                    usb_ino_memo.pop(k_old, None)
            usb_tag = ','.join(sorted(cams))
            if not v4l_env:
                usb_cam_cache['at'] = now_m
                usb_cam_cache['tag'] = usb_tag
        else:
            usb_tag = usb_cam_cache['tag']
        return f'{sig_ns}:{usb_tag}'

    async def _io(fn, *args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(_IO_POOL, functools.partial(fn, *args, **kwargs))

    async def _tutor_wake_token_async() -> str:
        now_m = time.monotonic()
        if (
            not os.environ.get('TUTOR_OPEN_SIGNAL')
            and (now_m - tutor_sig_cache['at'] < 0.8)
            and not os.environ.get('HOME_V4L2_DIR')
            and (now_m - usb_cam_cache['at'] < 3.0)
        ):
            return f"{tutor_sig_cache['ns']}:{usb_cam_cache['tag']}"
        return await _io(_tutor_wake_token)

    def _study_disk_sig():
        now_m = time.monotonic()
        has_env = 'STUDY_STATE_DIR' in os.environ
        if not has_env and (now_m - study_dsig_memo['at']) < 1.5:
            return study_dsig_memo['val']
        base = Path(os.environ.get('STUDY_STATE_DIR', '/var/lib/thinksmart-study'))
        out = []
        for fn in ('config.json', 'focus.json'):
            try:
                st_f = (base / fn).stat()
                out.append((int(st_f.st_mtime_ns), int(st_f.st_size)))
            except OSError:
                out.append((0, 0))
        res = tuple(out)
        if not has_env:
            study_dsig_memo['at'] = now_m
            study_dsig_memo['val'] = res
        return res

    async def get_state(request):
        session = request.app[SESSION]
        fresh_ok = True
        want_client_alarms = (inbox.path == Path('/var/lib/thinksmart-home/messages.json')) or bool(os.environ.get('HOME_CLIENT_URL'))
        async with state_lock:
            now_m = time.monotonic()
            pflags = _ts_plugins.effective_flags() if _ts_plugins is not None else {}
            pflags_sig = tuple(sorted(pflags.items()))
            qq_en = bool(pflags.get('qqmusic', True))
            st_en = bool(pflags.get('study', True))
            need_alarms = bool(want_client_alarms and (now_m - alarms_memo['at'] >= 4.0))
            airplay_now = _airplay_now()
            if airplay_now is None and state_cache['value'] is not None and now_m - state_cache['at'] < 0.8 and state_cache.get('pflags_sig') == pflags_sig:
                value = state_cache['value']
                if need_alarms:
                    local_al_box = dict(alarms_etag_box)
                    al_raw = await _get_json(session, f'{CLIENT_API}/api/alarms', 1.0, etag_box=local_al_box)
                    alarms_memo['at'] = time.monotonic()
                    alarms_etag_box.update(local_al_box)
                    _take_alarms(al_raw)
            else:
                g = state_gen
                local_study_box = dict(study_etag_box)
                use_idle_cache = (STUDY == 'http://127.0.0.1:8093') or bool(os.environ.get('STUDY_STATE_DIR'))
                cur_dsig = _study_disk_sig() if use_idle_cache else None
                prev_st = study_idle_memo['data']
                local_music_box = dict(music_etag_box)
                local_al_box = dict(alarms_etag_box) if need_alarms else None
                study_cached = (
                    not st_en
                    or (
                        use_idle_cache
                        and isinstance(prev_st, dict)
                        and not prev_st.get('enabled')
                        and not ((prev_st.get('focus') or {}).get('phase'))
                        and cur_dsig == study_idle_memo['dsig']
                        and (now_m - study_idle_memo['at']) < 15.0
                    )
                )
                coros = []
                if qq_en:
                    coros.append(_get_json(session, f'{MUSIC}/status?lite=1', 1.5, etag_box=local_music_box))
                if st_en and not study_cached:
                    coros.append(_get_json(session, f'{STUDY}/api/study', 1.5, etag_box=local_study_box))
                if need_alarms:
                    coros.append(_get_json(session, f'{CLIENT_API}/api/alarms', 1.0, etag_box=local_al_box))
                res_list = await asyncio.gather(*coros) if coros else []
                idx = 0
                if qq_en:
                    music = res_list[idx]; idx += 1
                else:
                    music = {'playing': False, 'paused': False, 'disabled': True}
                if not st_en:
                    study = {'enabled': False, 'disabled': True}
                elif study_cached:
                    study = prev_st
                else:
                    study = _study_held(res_list[idx]) if state_gen == g else res_list[idx]; idx += 1
                    if state_gen == g and use_idle_cache:
                        if isinstance(study, dict):
                            study_idle_memo.update(at=time.monotonic(), dsig=cur_dsig, data=study)
                        else:
                            study_idle_memo['data'] = None
                if need_alarms:
                    al_raw = res_list[idx]
                    alarms_memo['at'] = time.monotonic()
                    alarms_etag_box.update(local_al_box)
                    _take_alarms(al_raw)
                sr_now = _sunrise_wake_active()
                if airplay_now is not None:
                    m_val = airplay_now
                elif music is not None and music_pub_memo['source'] is music and music_pub_memo['sr'] == sr_now:
                    m_val = music_pub_memo['val']
                else:
                    m_val = _music_public(music)
                    music_pub_memo.update(source=music, sr=sr_now, val=m_val)
                if study is not None and study_pub_memo['source'] is study:
                    s_val = study_pub_memo['val']
                else:
                    today = (study or {}).get('today') if isinstance((study or {}).get('today'), dict) else {}
                    s_avail = (study is not None) and (not bool((study or {}).get('disabled')))
                    s_val = {'enabled': bool((study or {}).get('enabled')) if s_avail else False, 'available': s_avail,
                             'focus': (study or {}).get('focus') if isinstance((study or {}).get('focus'), dict) else {'phase': None},
                             'today_focus': today.get('focus') if isinstance(today.get('focus'), dict) else None}
                    study_pub_memo.update(source=study, val=s_val)
                value = {'now': int(time.time()), 'music': m_val, 'study': s_val}
                if state_gen == g:
                    music_etag_box.update(local_music_box)
                    study_etag_box.update(local_study_box)
                    if airplay_now is None:
                        state_cache.update(at=time.monotonic(), value=value, pflags_sig=pflags_sig)
                else:
                    fresh_ok = False
        if fresh_ok:
            if value['study']['available']:
                focus_phase[0] = (value['study']['focus'] or {}).get('phase')
                if ambient_owner['focus'] and focus_phase[0] != 'focus':
                    _spawn_bg(_stop_owned_ambient('focus'))
            if ambient_owner['timer'] and desk_timer.phase not in ('running', 'paused'):
                _spawn_bg(_stop_owned_ambient('timer'))
            m_pub = value.get('music')
            if m_pub is not None:
                amb_now = m_pub.get('ambient')
                if amb_now:
                    if owned_amb_seq[0] is not None and type(amb_now.get('seq')) is int and amb_now['seq'] != owned_amb_seq[0]:
                        _clear_all_amb_owners()
                        if desk_timer.phase not in ('running', 'paused') and focus_phase[0] != 'focus':
                            manual_amb_guard[0] = True
                    else:
                        ambient_seen[0] = True
                        if not any(ambient_owner.values()) and desk_timer.phase not in ('running', 'paused') and focus_phase[0] != 'focus':
                            manual_amb_guard[0] = True
                elif m_pub.get('playing') or ambient_seen[0]:
                    manual_amb_guard[0] = False
                    if any(ambient_owner.values()) or owned_amb_seq[0] is not None or ambient_seen[0]:
                        _clear_all_amb_owners()
        inbox.sync_disk()
        ver = inbox.version
        if inbox_state_memo['ver'] == ver and inbox_state_memo['msgs'] is not None:
            msgs = inbox_state_memo['msgs']
        else:
            rec_msgs = inbox.recent(3)
            unr_msgs = inbox.unread()
            if unr_msgs:
                unr_ids = {u['id'] for u in unr_msgs}
                if not any(m['id'] in unr_ids for m in rec_msgs):
                    rec_msgs.append(unr_msgs[-1])
            msgs = {'recent': rec_msgs, 'unread': len(unr_msgs), 'ver': ver}
            inbox_state_memo.update(ver=ver, msgs=msgs)
        tmr = desk_timer.public()
        amb_owned = any(ambient_owner.values())
        now_dt = dt.datetime.now(_local_tz())
        today_cd = now_dt.date()
        tz_key_cur = _tz_key(_local_tz())
        cds_sum = countdowns.state_summary(today_cd)
        cd_oseq, cd_cseq = countdowns.open_ui_seq, countdowns.close_ui_seq
        cd_ofresh, cd_cfresh = countdowns.is_open_ui_fresh(), countdowns.is_close_ui_fresh()
        tw = await _tutor_wake_token_async()
        al_items = alarms_memo['items'] if want_client_alarms else []
        al_sig = alarms_memo.get('sig') if want_client_alarms else ()
        w_cfg_s = load_config()
        w_city = w_cfg_s['city']
        w_extras = tuple(w_cfg_s.get('extra_cities') or ())
        w_cid = str((w_cfg_s.get('city_ids') or {}).get(w_city) or '')
        qw_h_s, qw_k_s = weather_credentials()
        w_qw_on = 1 if (qw_h_s and (qw_k_s or _qw_jwt_configured())) else 0
        extra_ids = ','.join(str((w_cfg_s.get('city_ids') or {}).get(c) or '') for c in w_extras)
        w_sig = f'{w_city}|{",".join(w_extras)}|{w_cid}|{extra_ids}|{w_qw_on}|{weather.seq}'
        h_theme = get_config_home_theme()
        theme_sig = (str(h_theme.get('active') or 'classic'), tuple(h_theme.get('dock_order') or ()), str(h_theme.get('backdrop') or ''), tuple(h_theme.get('dock_hidden') or ()))
        ph_on = _plg_on('photos')
        ph_sum = await _photos_summary_fast_async() if ph_on else {'count': 0, 'rev': 0, 'fit_mode': 'collage', 'interval': 15, 'active_album': ''}
        ph_cmd_fresh = bool(ph_on and photo_cmd_box['seq'] > 0 and (time.monotonic() - photo_cmd_box['at']) < 12.0)
        ph_out = {
            **ph_sum, 'enabled': ph_on,
            'cmd_seq': photo_cmd_box['seq'] if ph_on else 0,
            'cmd_action': photo_cmd_box['action'] if ph_cmd_fresh else '',
            'cmd_album': photo_cmd_box['album'] if ph_cmd_fresh else '',
            'cmd_fresh': ph_cmd_fresh,
        }
        ph_sig = (ph_on, ph_sum['count'], ph_sum['rev'], ph_sum['fit_mode'], ph_sum['interval'], ph_sum['active_album'], ph_out['cmd_seq'], ph_cmd_fresh)
        if checkin_memo['data'] is None:
            await _io(_load_checkins)
        chk_sum = _checkins_summary(now_dt)
        sched_ver = sched_ver_box['ver']
        ha_rev = _ts_ha.panel_revision(STATE) if _ts_ha and pflags.get('home_assistant') else ''
        sem_key = (ha_rev, tz_key_cur, value['music'], value['study'], tmr, ver, amb_owned, today_cd.isoformat(), countdowns.version, cd_oseq, cd_ofresh, cd_cseq, cd_cfresh, tw, al_sig, w_sig, chk_sum, sched_ver, pflags_sig, theme_sig, ph_sig)
        sem_bytes = state_etag_memo.get('sem_bytes')
        if sem_bytes and state_etag_memo['sem_key'] == sem_key:
            etag = state_etag_memo['etag']
        else:
            body = {'music': value['music'], 'study': value['study'], 'timer': tmr, 'messages': msgs,
                    'ambient_owned': amb_owned, 'countdowns': dict(cds_sum, open_seq=cd_oseq, open_fresh=cd_ofresh, close_seq=cd_cseq, close_fresh=cd_cfresh),
                    'tutor_wake': tw, 'alarms': al_items, 'alarms_total': alarms_memo['total'] if want_client_alarms else 0, 'weather_city': w_city,
                    'weather_cities': [w_city, *w_extras], 'weather_sig': w_sig, 'checkins': chk_sum,
                    'schedules_ver': sched_ver, 'plugins': pflags, 'ha_rev': ha_rev, 'home_theme': h_theme, 'photos': ph_out}
            sem_bytes = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            etag = _etag_of(sem_bytes)
            state_etag_memo.update(sem_key=sem_key, etag=etag, sem_bytes=sem_bytes)
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers={'ETag': etag})
        body = f'{{"now":{value["now"]},'.encode('ascii') + sem_bytes[1:]
        return web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag})

    # 2026-11-25 Claude：设置页改天气城市。城市要在和风里查得到才存；存的还是 STATE/config.json（管理后台改的也是它）。
    cfg_lock = asyncio.Lock()

    async def _qw_is_configured() -> bool:
        host, key = weather_credentials()
        if not host:
            return False
        if key or _qw_jwt_configured():
            return True
        return bool(await qweather_jwt_fast())

    async def get_home_config(request):
        cfg = load_config()
        qw_ok = await _qw_is_configured()
        return web.json_response({
            'ok': True,
            'city': cfg['city'],
            'extra_cities': cfg['extra_cities'],
            'city_ids': cfg.get('city_ids') or {},
            'qweather_configured': qw_ok,
            'city_tz_hint': city_tz_hint(cfg, weather),
        })

    async def get_cities_search(request):
        q = (request.query.get('q') or '').strip()[:_CITY_NAME_MAX]
        qw_ok = await _qw_is_configured()
        if not q:
            return web.json_response(
                {'ok': True, 'items': [], 'source': 'builtin' if not qw_ok else 'qweather', 'reason': '', 'qweather_configured': qw_ok},
                headers={'Cache-Control': 'no-store'},
            )
        custom_search = getattr(weather.search_cities, '__func__', None) is not Weather.search_cities or 'search_cities' in weather.__dict__
        if custom_search:
            items = await weather.search_cities(request.app[SESSION], q)
            src, reason = ('qweather' if qw_ok else 'builtin'), ''
        else:
            items, src, reason = await weather.search_cities_ex(request.app[SESSION], q)
        return web.json_response(
            {'ok': True, 'items': items, 'source': src, 'reason': reason, 'qweather_configured': qw_ok},
            headers={'Cache-Control': 'no-store'},
        )

    async def _weather_cities_changed(request, city):
        weather._sync_creds()
        await weather._remember_locations()
        weather_memo.clear()
        weather_detail_memo.clear()
        wc_wx.clear()
        _forget_state()
        if inbox.path == Path('/var/lib/thinksmart-home/messages.json'):
            async def _warm_cfg_cities(sess, c_main):
                with contextlib.suppress(Exception):
                    await weather.get_detail_with_seq(sess, city=c_main)
                    await weather.refresh_outlook(sess)
            _spawn_bg(_warm_cfg_cities(request.app[SESSION], city))

    async def post_home_config(request):
        body = await body_of(request)
        bad = set(body) - {'city', 'extra_cities', 'city_id', 'extra_city_ids'}
        if bad or not body:
            return web.json_response({'ok': False, 'error': '没有要保存的内容'}, status=400)
        async with cfg_lock:
            cur = load_config()
            city, extras = cur['city'], list(cur['extra_cities'])
            prev_ids = dict(cur.get('city_ids') or {})
            explicit_ids = _clean_city_ids(body.get('extra_city_ids'))
            if 'city' in body:
                if not isinstance(body['city'], str) or not 0 < len(body['city'].strip()) <= _CITY_NAME_MAX:
                    return web.json_response({'ok': False, 'error': '城市名不对'}, status=400)
                new = body['city'].strip()
                if new != city and 'extra_cities' not in body and extras:
                    extras = [city] + [c for c in extras if c != new]   # 换主城市：原来的主城市排到常看城市最前面
                city = new
                if isinstance(body.get('city_id'), str) and _CITY_ID_RE.fullmatch(body['city_id'].strip()):
                    explicit_ids[city] = body['city_id'].strip()
                elif new != cur['city'] and city not in explicit_ids and city not in cur['extra_cities']:
                    prev_ids.pop(city, None)
            if 'extra_cities' in body:
                raw = body['extra_cities']
                if not isinstance(raw, list) or any(not isinstance(c, str) or not 0 < len(c.strip()) <= _CITY_NAME_MAX for c in raw):
                    return web.json_response({'ok': False, 'error': '常看城市格式不对'}, status=400)
                extras = [c.strip() for c in raw]
            extras = [c for k, c in enumerate(extras) if c != city and c not in extras[:k]][:8]
            fresh = [
                c for c in [city] + extras
                if (c != cur['city'] and c not in cur['extra_cities'])
                or (c in explicit_ids and explicit_ids[c] != prev_ids.get(c))
            ]
            fresh_ids = {}
            if fresh:
                host, key = weather_credentials()
                has_jwt = await qweather_jwt_fast()
                qw_ok = bool(host and (key or has_jwt))
                for c in fresh:
                    loc = None
                    if qw_ok:
                        try:
                            loc = await weather._ensure_loc(request.app[SESSION], host, key, c, loc_id=explicit_ids.get(c))
                        except RuntimeError:
                            return web.json_response({'ok': False, 'error': f'没找到「{c}」这个城市'}, status=400)
                        except Exception:
                            # QWeather transiently unavailable -> fall back to Open-Meteo city lookup
                            loc = None
                    if loc is None:
                        try:
                            loc = await weather._om_ensure_loc(request.app[SESSION], c, loc_id=explicit_ids.get(c))
                        except RuntimeError:
                            return web.json_response({'ok': False, 'error': f'没找到「{c}」这个城市'}, status=400)
                        except Exception:
                            return web.json_response({'ok': False, 'error': '现在连不上天气服务，稍后再改'}, status=503)
                    if isinstance(loc, dict) and loc.get('id'):
                        fresh_ids[c] = str(loc.get('selected_om') or loc['id'])
            merged_ids = {}
            for cname in [city] + extras:
                cid = fresh_ids.get(cname) or explicit_ids.get(cname) or prev_ids.get(cname)
                if cid:
                    merged_ids[cname] = cid
            if city != cur['city'] or extras != cur['extra_cities'] or merged_ids != prev_ids:
                for ch_c in fresh:
                    if merged_ids.get(ch_c) != prev_ids.get(ch_c):
                        weather.locs.pop(ch_c, None)
                        if weather.loc and weather.loc.get('query') == ch_c:
                            weather.loc = None
                            weather.fetched = None
                            weather.data = None
                        weather.detail_map.pop(ch_c, None)
                        dlk = weather.detail_locks.get(ch_c)
                        if dlk is not None and not dlk.locked():
                            weather.detail_locks.pop(ch_c, None)
                def _save():
                    with _state_file_lock(CONFIG_PATH):
                        data = {}
                        with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
                            raw = json.loads(_read_regular_bytes(CONFIG_PATH, 65536, private=True).decode('utf-8'))
                            if isinstance(raw, dict):
                                data = raw
                        data.update(city=city, extra_cities=extras)
                        if merged_ids:
                            data['city_ids'] = merged_ids
                        else:
                            data.pop('city_ids', None)
                        _write_private_json(CONFIG_PATH, data)
                await asyncio.get_running_loop().run_in_executor(None, _save)
                _HOME_CFG_MEMO['checked_mono'] = 0.0
                await _weather_cities_changed(request, city)
            return web.json_response({'ok': True, 'city': city, 'extra_cities': extras, 'city_ids': merged_ids})

    async def get_weather(request):
        force = (request.query.get('force') == '1')
        if force:
            _HOME_CFG_MEMO['checked_mono'] = 0.0
        w, w_key = await weather.get_with_seq(request.app[SESSION], force=force)
        cities_tup = tuple(weather_cities())
        slot = weather.detail_map.get(get_config_city())
        now_ts = time.time()
        alert = _alert_brief(slot.get('data') if isinstance(slot, dict) else None, now_ts)   # 2026-12-23 Claude r108
        vsig, view = _weather_now_view(w, now_ts) if isinstance(w, dict) and w.get('ok') else ((), {})
        outlook_sig, outlook = weather.outlook(get_config_city())
        return _memo_resp(
            request,
            weather_memo,
            (w_key, cities_tup, tuple(alert.values()) if alert else None, vsig, outlook_sig),
            lambda: {**w, 'cities': list(cities_tup), 'alert': alert, **view, **outlook} if (isinstance(w, dict) and w.get('ok')) else w,
            4,
        )

    async def post_weather_free_test(request):
        # Use the same validation, request limits and public caches as the
        # display. Testing a draft city must not change the active location.
        internal(request)
        body = await body_of(request, 512)
        city = body.get('city')
        if set(body) != {'city'} or not isinstance(city, str) or not 0 < len(city.strip()) <= _CITY_NAME_MAX:
            raise web.HTTPBadRequest()
        probe = Weather()
        probe.locs_by_id.update(weather.locs_by_id)
        probe.free_cache = weather.free_cache
        probe.free_inflight = weather.free_inflight
        probe.free_failed = weather.free_failed
        probe.free_cooldown = weather.free_cooldown
        try:
            session = request.app[SESSION]
            loc = await asyncio.wait_for(probe._om_ensure_loc(session, city.strip()), timeout=FREE_FORECAST_TIMEOUT)
            source, data = await probe._free_forecast(session, loc)
            current = data['current']
            text, _ = _om_wmo_info(current.get('weather_code'), is_day=bool(current.get('is_day', 1)))
            return web.json_response({
                'ok': True, 'source': source, 'cached': bool(data.get('_cached') or '_at' in data),
                'city': loc['name'], 'adm1': loc.get('adm1', ''), 'text': text,
                'temp': _om_num_str(current['temperature_2m'], 1),
                'humidity': _om_num_str(current.get('relative_humidity_2m')),
            })
        except RuntimeError:
            return web.json_response({'ok': False, 'error': '找不到该城市，请检查城市名称'}, status=400)
        except Exception:
            return web.json_response({'ok': False, 'error': '免费天气源暂时不可用，请稍后重试'}, status=503)

    async def post_weather_invalidate(request):
        """Fast local-only cache invalidation called by Admin after saving weather APIs / JWT / cities."""
        _HOME_CFG_MEMO['checked_mono'] = 0.0
        if request.headers.get('X-TS-Weather-Change') == 'cities':
            city = get_config_city()
            await _weather_cities_changed(request, city)
            return web.json_response({'ok': True, 'city': city})
        _WEATHER_CREDS_CACHE.clear()
        with _QW_JWT_LOCK:
            _QW_JWT['checked_mono'] = 0.0
            _QW_JWT['bad_until_mono'] = 0.0
        weather_memo.clear()
        weather_detail_memo.clear()
        wc_wx.clear()
        weather.loc = None
        weather.locs.clear()
        weather.locs_by_id.clear()
        weather.fetched = None
        weather.failed = None
        weather.failed_city = None
        weather.detail_fetched = None
        weather.detail_failed = None
        weather.last_force = 0.0
        weather.cred_sig = None
        # Keep the previous city IDs for _sync_creds to detect same-name moves.
        weather.components = {}
        weather.component_failures = {}
        weather.free_cache.clear()
        weather.free_failed.clear()
        weather.free_cooldown.clear()
        weather.search_cache = {}
        weather.search_retry_at = 0
        weather._reset_outlook()
        weather._invalidate_seq += 1
        weather._sync_creds()
        for slot in weather.detail_map.values():
            slot['fetched'] = None
            slot['failed'] = None
            slot['last_force'] = 0.0
        weather.seq += 1
        _forget_state()
        cur_c = get_config_city()
        if inbox.path == Path('/var/lib/thinksmart-home/messages.json'):
            async def _bg_refresh(sess, c_main):
                with contextlib.suppress(Exception):
                    await weather.get_detail_with_seq(sess, force=True, city=c_main)
                    await weather.refresh_outlook(sess)
                    _forget_state()
            _spawn_bg(_bg_refresh(request.app[SESSION], cur_c))
        return web.json_response({'ok': True, 'city': cur_c})

    _CN_VOICE_CITIES = frozenset({
        '呼和浩特', '包头', '鄂尔多斯', '临河', '巴彦淖尔', '乌兰察布', '赤峰', '通辽', '呼伦贝尔', '乌海', '阿拉善', '锡林浩特',
        '北京', '天津', '上海', '重庆', '石家庄', '唐山', '秦皇岛', '保定', '张家口', '承德', '太原', '大同', '沈阳', '大连',
        '长春', '吉林', '哈尔滨', '齐齐哈尔', '南京', '苏州', '无锡', '常州', '扬州', '徐州', '杭州', '宁波', '温州', '绍兴',
        '合肥', '黄山', '福州', '厦门', '泉州', '南昌', '景德镇', '济南', '青岛', '烟台', '威海', '郑州', '洛阳', '开封',
        '武汉', '宜昌', '长沙', '张家界', '广州', '深圳', '珠海', '佛山', '东莞', '中山', '惠州', '南宁', '桂林', '北海',
        '海口', '三亚', '成都', '绵阳', '九寨沟', '贵阳', '遵义', '昆明', '大理', '丽江', '西双版纳', '拉萨', '林芝',
        '西安', '延安', '咸阳', '兰州', '敦煌', '西宁', '银川', '乌鲁木齐', '喀什', '伊犁', '香港', '澳门', '台北',
    })

    async def get_weather_detail(request):
        force = (request.query.get('force') == '1')
        if force:
            _HOME_CFG_MEMO['checked_mono'] = 0.0
        raw_city = (request.query.get('city') or '').strip()
        allowed = weather_cities()
        if raw_city and raw_city not in allowed and allowed:
            loc_name = str((weather.loc or {}).get('name') or '').strip()
            if loc_name and raw_city == loc_name:
                raw_city = allowed[0]
        norm_city = _om_strip_city_suffix(raw_city)
        if raw_city and raw_city not in allowed:
            matched_allowed = next((a for a in allowed if a == norm_city or _om_strip_city_suffix(a) == norm_city), '')
            if matched_allowed:
                raw_city = matched_allowed
            elif raw_city in _CN_VOICE_CITIES:
                pass
            elif norm_city in _CN_VOICE_CITIES:
                raw_city = norm_city
            else:
                raise web.HTTPBadRequest()
        target = raw_city or allowed[0]
        cities_tup = tuple(allowed)
        w, w_seq = await weather.get_detail_with_seq(request.app[SESSION], force=force, city=target)
        vsig, view = _weather_now_view(w, time.time()) if isinstance(w, dict) and w.get('ok') else ((), {})
        outlook_sig, outlook = weather.outlook(target)
        return _memo_resp(
            request,
            weather_detail_memo,
            (target, w_seq, cities_tup, vsig, outlook_sig),
            lambda: {**w, 'cities': list(cities_tup), **view, **outlook} if (isinstance(w, dict) and w.get('ok')) else w,
            12,
        )

    async def get_calendar(request):
        cur_tz = _local_tz()
        china_tz = _is_china_tz(cur_tz)
        ym = request.query.get('ym') or dt.datetime.now(cur_tz).strftime('%Y-%m')
        m = re.fullmatch(r'(\d{4})-(\d{2})', ym)
        if not m or not 1 <= int(m.group(2)) <= 12 or not 1950 <= int(m.group(1)) <= 2099:
            raise web.HTTPBadRequest()
        y, mo = int(m.group(1)), int(m.group(2))
        today_iso = dt.datetime.now(cur_tz).date().isoformat()
        if not (
            CONFIG_PATH == _PROD_CONFIG_PATH
            and _HOLIDAYS_EXTRA_CACHE.get('stamp') is not None
            and (time.monotonic() - _HOLIDAYS_EXTRA_CACHE.get('checked_mono', 0.0)) < 2.0
        ):
            await asyncio.get_running_loop().run_in_executor(_IO_POOL, _holidays_extra)
        with _CAL_LOCK:
            hol_stamp = _HOLIDAYS_EXTRA_CACHE.get('stamp')
            grid = _MONTH_CACHE.get((y, mo, today_iso, china_tz))
            today = _TODAY_CACHE.get((today_iso, china_tz))
        if grid is None or today is None:
            grid, today = await asyncio.get_running_loop().run_in_executor(_IO_POOL, lambda: (month_grid(y, mo), today_info()))
            with _CAL_LOCK:
                hol_stamp = _HOLIDAYS_EXTRA_CACHE.get('stamp')
        countdowns.sync_disk()
        cd_ver = countdowns.version
        def _build_cal():
            marks = countdowns.marks_for_dates([c['date'] for c in grid['days']])
            if not marks:
                return {'month': grid, 'today': today}
            days_out = [dict(c, cd=marks[c['date']]) if c['date'] in marks else c for c in grid['days']]
            return {'month': {'year': grid['year'], 'month': grid['month'], 'days': days_out}, 'today': today}
        return _memo_resp(request, cal_memo, (y, mo, today_iso, china_tz, cd_ver, hol_stamp), _build_cal, 12)

    async def get_music_lyrics(request):
        if _ts_plugins is not None and not _ts_plugins.is_plugin_enabled('qqmusic'):
            return web.json_response({'ok': False, 'disabled': True, 'seq': 0, 'lyrics': []}, status=409)
        data = await _get_json(request.app[SESSION], f'{MUSIC}/lyrics', 2.0, max_bytes=262144, etag_box=lyrics_etag_box)
        if not isinstance(data, dict):
            return web.json_response({'ok': False, 'seq': 0, 'lyrics': []})
        raw_lrc = data.get('lyrics') if isinstance(data.get('lyrics'), list) else []
        clean_lrc = []
        for row in raw_lrc[:300]:
            if isinstance(row, dict) and type(row.get('time')) in (int, float) and isinstance(row.get('text'), str):
                t_val = float(row['time'])
                if not math.isfinite(t_val):
                    continue
                txt = row['text'].strip()[:160]
                if txt:
                    clean_lrc.append([round(t_val, 2), txt])
        payload = {'ok': True, 'seq': int(data.get('seq') or 0), 'mid': str(data.get('mid') or '')[:64], 'lyrics': clean_lrc}
        return _json_etag_resp(request, payload, sem=(payload['seq'], payload['mid'], len(clean_lrc)))

    def _music_upstream_status(status: int) -> int:
        if status == 200:
            return 200
        if status == 0 or status >= 500:
            return 502
        if status == 409:
            return 409
        return 400

    async def post_music(request):
        body = await body_of(request)
        action = body.get('action')
        session = request.app[SESSION]
        if action == 'ambient':
            preset = body.get('preset')
            if not isinstance(preset, str) or not preset.strip() or len(preset) > 24:
                raise web.HTTPBadRequest()
            p_clean = preset.strip()
            p_low = p_clean.lower()
            is_off = p_low in ('off', 'none', 'stop', '0', '关闭', '停止', '静音')
            if not is_off and _ts_plugins is not None and not _ts_plugins.is_plugin_enabled('sleep'):
                return web.json_response({'ok': False, 'disabled': True, 'error': '助眠睡眠插件未开启'}, status=409)
        elif _ts_plugins is not None and not _ts_plugins.is_plugin_enabled('qqmusic'):
            return web.json_response({'ok': False, 'disabled': True, 'error': '音乐插件未开启'}, status=409)
        if action == 'seek':
            raw_sec = body.get('sec')
            if isinstance(raw_sec, bool) or not isinstance(raw_sec, (int, float)):
                raise web.HTTPBadRequest()
            sec_f = float(raw_sec)
            if not math.isfinite(sec_f) or sec_f < 0:
                raise web.HTTPBadRequest()
            status, data = await _post_json(session, f'{MUSIC}/seek', {'sec': round(min(sec_f, 86400.0), 2)}, 6.0)
            _forget_state()
            ok = status == 200 and bool(data and data.get('ok'))
            return web.json_response(
                {'ok': ok, 'elapsed': data.get('elapsed') if isinstance(data, dict) else None},
                status=200 if ok else _music_upstream_status(status),
            )
        if action == 'volume':
            raw_v = body.get('volume')
            if isinstance(raw_v, bool) or not isinstance(raw_v, (int, float)):
                raise web.HTTPBadRequest()
            vf = float(raw_v)
            if not math.isfinite(vf):
                raise web.HTTPBadRequest()
            v = max(0, min(100, int(round(vf))))
            status, data = await _post_json(session, f'{MUSIC}/volume', {'volume': v}, 4.0)
            _forget_state()
            ok = status == 200 and bool(data and data.get('ok'))
            return web.json_response(
                {'ok': ok, 'volume': data.get('volume', v) if isinstance(data, dict) else v},
                status=200 if ok else _music_upstream_status(status),
            )
        if action == 'ambient':
            rebind_owner = body.get('rebind_owner') is True
            if is_off:
                manual_amb_guard[0] = False
                _clear_all_amb_owners()
                await _unduck_home_audio_if_idle()
            else:
                _clear_all_amb_owners()
                play_op_gen[0] += 1
                clip_player.stop()
                await _unduck_home_audio_if_idle()
            my_amb_gen = amb_op_gen[0]
            fwd = {'preset': p_clean}
            if 'layer' in body and body.get('layer') is not None:
                rl = body.get('layer')
                if not isinstance(rl, str) or len(rl) > 24:
                    raise web.HTTPBadRequest()
                fwd['layer'] = rl.strip()
            if 'layer_gain' in body and body.get('layer_gain') is not None:
                rlg = body.get('layer_gain')
                if isinstance(rlg, bool) or not isinstance(rlg, (int, float)) or not math.isfinite(float(rlg)):
                    raise web.HTTPBadRequest()
                lg_val = float(rlg)
                if lg_val > 1.001:
                    lg_val = lg_val / 100.0
                fwd['layer_gain'] = round(max(0.10, min(1.00, lg_val)), 2)
            if 'volume' in body:
                rv = body.get('volume')
                if isinstance(rv, bool) or not isinstance(rv, (int, float)) or not math.isfinite(float(rv)):
                    raise web.HTTPBadRequest()
                fwd['volume'] = max(0, min(100, int(round(float(rv)))))
            status, data = await _post_json(session, f'{MUSIC}/ambient', fwd, 5.0)
            ok = status == 200 and bool(data and data.get('ok'))
            if ok and not is_off and amb_op_gen[0] == my_amb_gen and (p_low in VALID_AMBIENTS or (isinstance(data, dict) and data.get('ambient'))):
                ambient_seen[0] = False
                allow_bind = rebind_owner or not manual_amb_guard[0]
                has_owner = False
                if allow_bind and desk_timer.phase in ('running', 'paused'):
                    ambient_owner['timer'] = True
                    has_owner = True
                elif allow_bind and focus_phase[0] == 'focus':
                    ambient_owner['focus'] = True
                    has_owner = True
                    if focus_amb_handle[0] is None:
                        _arm_focus_amb_check(15.0)
                if has_owner:
                    manual_amb_guard[0] = False
                    _note_owned_amb(data)
                else:
                    manual_amb_guard[0] = True
                    ambient_seen[0] = True
            _forget_state()
            return web.json_response(data or {'ok': False}, status=200 if ok else _music_upstream_status(status))
        if action == 'toggle':
            st = await _get_json(session, f'{MUSIC}/status?lite=1', 1.5)
            if st is None:
                return web.json_response({'ok': False, 'error': '音乐服务暂不可用'}, status=502)
            if st.get('ambient'):
                manual_amb_guard[0] = False
                _clear_all_amb_owners()
                await _unduck_home_audio_if_idle()
                status, data = await _post_json(session, f'{MUSIC}/ambient', {'preset': 'off'}, 4.0)
                _forget_state()
                ok = status == 200 and bool(data and data.get('ok'))
                return web.json_response({'ok': ok}, status=200 if ok else _music_upstream_status(status))
            action = 'pause' if st.get('playing') else 'resume'
        if action not in ('pause', 'resume', 'next', 'prev', 'mode', 'loop', 'shuffle', 'single'):
            raise web.HTTPBadRequest()
        if action in ('pause', 'resume', 'next', 'prev'):
            manual_amb_guard[0] = False
            _clear_all_amb_owners()
            if action != 'pause':
                play_op_gen[0] += 1
                clip_player.stop()
            await _unduck_home_audio_if_idle()
        status, data = await _post_json(session, f'{MUSIC}/control', {'action': action}, 8.0)
        _forget_state()
        ok = status == 200 and bool(data and data.get('ok'))
        err_msg = (data.get('message') or data.get('error')) if isinstance(data, dict) else None
        empty_q = (not ok and action == 'resume' and status == 200
                   and isinstance(data, dict) and data.get('error') == '当前没有暂停的音乐')
        if status == 0 or status >= 500:
            return web.json_response({'ok': False, 'error': err_msg or '音乐服务暂不可用'}, status=502)
        return web.json_response({
            'ok': ok,
            'open': empty_q,
            'play_mode': data.get('play_mode') if isinstance(data, dict) else None,
            'message': err_msg,
            'airplay_hold': bool(data.get('airplay_hold')) if isinstance(data, dict) else False,
            'airplay_released': bool(data.get('airplay_released')) if isinstance(data, dict) else False,
        })

    async def post_sleep(request):
        if _ts_plugins is not None and not _ts_plugins.is_plugin_enabled('qqmusic'):
            return web.json_response({'ok': False, 'disabled': True, 'error': '音乐插件未开启'}, status=409)
        body = await body_of(request)
        act_s = str(body.get('action') or '').strip().lower()
        raw_min = body.get('minutes')
        if act_s in ('stop', 'cancel', 'off') or ('minutes' in body and not isinstance(raw_min, bool) and raw_min == 0):
            fwd = {'cancel': True}
        else:
            fwd = {k: body[k] for k in ('minutes', 'tracks', 'cancel') if k in body}
        if len(fwd) != 1:
            raise web.HTTPBadRequest()
        status, data = await _post_json(request.app[SESSION], f'{MUSIC}/sleep', fwd)
        _forget_state()
        return web.json_response(data or {'ok': False}, status=_music_upstream_status(status))

    async def sleepmode_api(request):
        # 2026-11-12 (Claude): sleep sessions live in the music service; this only forwards checked requests.
        sleep_on = (_ts_plugins is None) or _ts_plugins.is_plugin_enabled('sleep')
        session = request.app[SESSION]
        if request.method == 'GET':
            if not sleep_on:
                return web.json_response({'ok': False, 'disabled': True})
            data = await _get_json(session, f'{MUSIC}/sleep_session', 4.0)
            return web.json_response(data or {'ok': False}, status=200 if data else 502)
        body = await body_of(request)
        act = body.get('action')
        if act not in ('start', 'stop', 'extend', 'screen_off', 'preview', 'preview_stop', 'night_view', 'wake'):
            raise web.HTTPBadRequest()
        if not sleep_on and act not in ('stop', 'preview_stop', 'night_view'):
            return web.json_response({'ok': False, 'disabled': True, 'error': '助眠睡眠插件已关闭'}, status=503)
        if act == 'screen_off' and _sunrise_wake_active():
            return web.json_response({'ok': False, 'error': '晨间温柔叫醒进行中，暂不熄屏'}, status=400)
        if act in ('night_view', 'wake'):   # the night view is up / gone; the 温柔叫醒 switch and its time
            fwd = {'action': act}
            if 'on' in body and body['on'] is not None:
                if not isinstance(body['on'], bool):
                    raise web.HTTPBadRequest()
                fwd['on'] = body['on']
            if act == 'wake' and 'time' in body and body['time'] is not None:
                if not isinstance(body['time'], str) or len(body['time']) > 5:
                    raise web.HTTPBadRequest()
                fwd['time'] = body['time']
            if len(fwd) == 1 or (act == 'night_view' and 'on' not in fwd):
                raise web.HTTPBadRequest()
            status, data = await _post_json(session, f'{MUSIC}/sleep_session', fwd, 5.0)
            if act == 'wake':
                _forget_state()
            return web.json_response(data or {'ok': False}, status=_music_upstream_status(status))

        def num(v):
            try:
                vf = float(v)
            except (TypeError, ValueError, OverflowError):
                raise web.HTTPBadRequest()
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(vf):
                raise web.HTTPBadRequest()
            return v

        fwd = {'action': act}
        if act in ('start', 'preview'):
            snd = body.get('sound')
            if isinstance(snd, str):
                if len(snd) > 24:
                    raise web.HTTPBadRequest()
                fwd['sound'] = snd
            elif isinstance(snd, dict):
                clean = {}
                for k in ('kind', 'preset', 'name', 'id', 'layer'):
                    v = snd.get(k)
                    if v is not None:
                        if not isinstance(v, str) or len(v) > 24:
                            raise web.HTTPBadRequest()
                        clean[k] = v
                if snd.get('layer_gain') is not None:
                    clean['layer_gain'] = num(snd['layer_gain'])
                fwd['sound'] = clean
            elif snd is not None:
                raise web.HTTPBadRequest()
            for k in ('minutes', 'fade', 'volume', 'seconds'):
                if body.get(k) is not None:
                    fwd[k] = num(body[k])
            if body.get('until') is not None:
                if not isinstance(body['until'], str) or len(body['until']) > 8:
                    raise web.HTTPBadRequest()
                fwd['until'] = body['until']
            if body.get('night') is True:
                fwd['night'] = True
            # the sound belongs to the sleep session (or its preview) now, not to a focus or a desk timer
            manual_amb_guard[0] = False
            _clear_all_amb_owners()
            play_op_gen[0] += 1
            clip_player.stop()
            await _unduck_home_audio_if_idle()
        elif act == 'extend':
            fwd['minutes'] = num(body.get('minutes', 30))
        status, data = await _post_json(session, f'{MUSIC}/sleep_session', fwd, 20.0)
        _forget_state()
        return web.json_response(data or {'ok': False}, status=_music_upstream_status(status))

    async def post_study(request):
        body = await body_of(request)
        if type(body.get('enabled')) is not bool:
            raise web.HTTPBadRequest()
        status, data = await _post_json(request.app[SESSION], f'{STUDY}/api/study/toggle', {'enabled': body['enabled']})
        _forget_state()
        return web.json_response({'ok': status == 200 and bool(data and data.get('ok')),
                                  'enabled': bool(data and data.get('enabled'))})

    def _clean_amb_layer_args(src: dict) -> dict:
        extra = {}
        rl = src.get('layer')
        if isinstance(rl, str):
            rls = rl.strip().lower()
            if rls in VALID_AMBIENTS or rls in ('off', 'none', 'stop', 'cancel', '0', '关闭', '不叠加'):
                extra['layer'] = rls
        rlg = src.get('layer_gain')
        lg_val = _finite_float(rlg)
        if lg_val is not None:
            if lg_val > 1.001:
                lg_val = lg_val / 100.0
            extra['layer_gain'] = round(max(0.10, min(1.00, lg_val)), 2)
        return extra

    # 2026-12-23 Claude（r108）：主页只有一个计时圆环。以前再开一个计时、或者开始专注，正在走的倒计时就悄悄没了——
    # 灶上的锅没人提醒。现在交给小麦的闹钟接着走，到点照样响；交不过去就在回话里说明白，不再一声不吭。
    def _client_timers_on() -> bool:
        live = (inbox.path == Path('/var/lib/thinksmart-home/messages.json')) or bool(os.environ.get('HOME_CLIENT_URL'))
        return live and _plg_on('alarms')

    def _forget_client_alarms():
        alarms_memo['at'] = -1e9
        alarms_etag_box.update(etag=None, data=None)
        alarms_full_etag_box.update(etag=None, data=None)

    async def _client_timer_add(session, sec, label) -> dict | None:
        if not _client_timers_on():
            return None
        st_c, d = await _post_json(session, f'{CLIENT_API}/api/alarms/create',
                                   {'kind': 'timer', 'seconds': round(float(sec), 1), 'label': str(label or '').strip()[:20]}, 3.0)
        _forget_client_alarms()
        return (d.get('item') or {}) if st_c == 200 and isinstance(d, dict) and d.get('ok') else None

    async def _client_timers(session) -> list[dict]:
        """还在走的那些（闹钟仓库里的倒计时），快到的在前。"""
        if not _client_timers_on():
            return []
        d = await _get_json(session, f'{CLIENT_API}/api/alarms', 1.5)
        now = time.time()
        rows = [x for x in ((d or {}).get('items') or []) if isinstance(x, dict) and x.get('kind') == 'timer'
                and type(x.get('at')) in (int, float) and x['at'] > now]
        return sorted(rows, key=lambda x: x['at'])

    def _client_timer_txt(x) -> str:
        lbl = str(x.get('label') or '').strip()
        name = f'「{lbl}」' if lbl and lbl != '倒计时' else '一个倒计时'
        return f'{name}还有 {_left_txt(float(x["at"]) - time.time())}'

    async def _keep_countdown(session, new_label=None) -> str:
        """圆环要让给新的计时：正在走的倒计时交给闹钟。返回补在回话后面的一句（没有要说的是空串）。"""
        t = desk_timer.public()
        if not t or t['phase'] == 'done':
            return ''
        old = str(t.get('label') or '')
        if t['mode'] == 'stopwatch':
            return f'原来的秒表停在 {_left_txt(t["elapsed"])}' if t['elapsed'] >= 1 else ''
        if new_label is not None and old and old == str(new_label or '').strip()[:20]:
            return ''   # 同一个计时重新开始
        name, left = (f'「{old}」' if old else '倒计时'), float(t['remaining'])
        if t['phase'] == 'running' and left > 5 and await _client_timer_add(session, left, old) is not None:
            return f'原来的{name}还剩 {_left_txt(left)}，到点照样响'
        return f'原来的{name}已经停了'

    async def post_focus(request):
        body = await body_of(request)
        act = str(body.get('action') or '').strip().lower()
        if act == 'start':
            if not _plg_on('focus'):
                return _plg_off_resp('专注计时插件已关闭')
            if not _plg_on('study'):
                return _plg_off_resp('学习陪伴插件已关闭')
        amb = str(body.get('ambient') or '').strip().lower()
        fwd = {k: body[k] for k in ('minutes', 'break_minutes', 'with_study') if k in body}
        if act:
            fwd['action'] = act
        status, data = await _post_json(request.app[SESSION], f'{STUDY}/api/study/focus', fwd)
        study_good['data'] = None
        ok = status == 200 and bool(data and data.get('ok'))
        if ok and act == 'start':
            note = await _keep_countdown(request.app[SESSION])
            if note:
                data = {**data, 'note': note, 'message': f"{data.get('message') or '专注开始了'}，{note}"}
            alarm_cancel_ev.set()
            with desk_timer.defer_io():
                desk_timer.stop()
            await _io(desk_timer.flush_pending_io)
            focus_phase[0] = 'focus'
            _forget_state()
            await _cancel_timer_voice_say()
            if amb in VALID_AMBIENTS:
                manual_amb_guard[0] = False
                play_op_gen[0] += 1
                clip_player.stop()
                await _unduck_home_audio_if_idle()
                _clear_all_amb_owners()
                my_amb_gen = amb_op_gen[0]
                amb_fwd = {'preset': amb, **_clean_amb_layer_args(body)}
                amb_st, amb_data = await _post_json(request.app[SESSION], f'{MUSIC}/ambient', amb_fwd, 4.0)
                if amb_st == 200 and isinstance(amb_data, dict) and amb_data.get('ok'):
                    if amb_op_gen[0] == my_amb_gen and focus_phase[0] == 'focus':
                        ambient_owner['focus'] = True
                        _note_owned_amb(amb_data)
                        tot_sec = int(data.get('remaining') or (int(data.get('minutes') or body.get('minutes') or 25) * 60))
                        _arm_focus_amb_check(tot_sec + 1.5)
                    elif amb_op_gen[0] == my_amb_gen and focus_phase[0] != 'focus':
                        await _post_json(request.app[SESSION], f'{MUSIC}/ambient', {'preset': 'off'}, 3.0)
            else:
                s_t = await _stop_owned_ambient('timer')
                s_f = await _stop_owned_ambient('focus')
                if amb in ('off', 'none', 'stop', '0', '关闭', '停止', '静音') and not (s_t or s_f):
                    await _ensure_ambient_off(request.app[SESSION])
                elif amb in ('off', 'none', 'stop', '0', '关闭', '停止', '静音'):
                    manual_amb_guard[0] = False
        elif act == 'stop' and ok:
            focus_phase[0] = None
            _forget_state()
            await _stop_owned_ambient('focus')
        _forget_state()
        out_st = 200 if status == 200 else (status if status in (400, 409, 502, 503, 504) else 502)
        return web.json_response(data or {'ok': False}, status=out_st)

    async def timer_api(request):
        if request.method == 'GET':
            return web.json_response({'ok': True, 'timer': desk_timer.public()})
        body = await body_of(request)
        act = str(body.get('action') or '').strip().lower()
        if act == 'start':
            if not _plg_on('focus'):
                return _plg_off_resp('专注计时插件已关闭')
            lbl = body.get('label', '')
            if not isinstance(lbl, str):
                raise web.HTTPBadRequest()
            amb = str(body.get('ambient') or '').strip().lower()
            is_sw = str(body.get('mode') or '').strip().lower() == 'stopwatch'
            sec = 0
            if not is_sw:
                raw_s = body.get('seconds')
                sec_f = _finite_float(raw_s)
                if sec_f is None or not isinstance(raw_s, (int, float)) or isinstance(raw_s, bool):
                    raise web.HTTPBadRequest()
                sec = int(round(sec_f))
                if not (5 <= sec <= 10800):
                    raise web.HTTPBadRequest()
            session = request.app[SESSION]
            cached_foc = ((state_cache.get('value') or {}).get('study') or {}).get('focus', {}).get('phase')
            study_on = (_ts_plugins is None) or _ts_plugins.is_plugin_enabled('study')
            foc_note = ''
            probed_foc_phase = None
            probed_foc = False
            if study_on and _client_timers_on() and ('focus' in (focus_phase[0], cached_foc) or state_cache.get('value') is None):
                foc_now = await _get_json(session, f'{STUDY}/api/study', 1.2)   # 记着的可能是旧的：黑屏时没人刷新
                if foc_now is not None:
                    probed_foc = True
                    probed_foc_phase = ((foc_now or {}).get('focus') or {}).get('phase')
                if probed_foc_phase == 'focus':
                    if not is_sw and amb not in VALID_AMBIENTS:
                        item = await _client_timer_add(session, sec, lbl)
                        if item is not None:
                            _forget_state()
                            return web.json_response({'ok': True, 'timer': desk_timer.public(), 'alarm': item,
                                                      'message': f'专注还在继续，另外开了 {_left_txt(sec)}的倒计时，到点会响'})
                    foc_note = '刚才的专注已经结束'
            note = '，'.join(x for x in (foc_note, await _keep_countdown(session, lbl)) if x)
            alarm_cancel_ev.set()
            with desk_timer.defer_io():
                res = desk_timer.start_stopwatch(lbl) if is_sw else desk_timer.start(sec, lbl)
            if note:
                res = {**res, 'note': note, 'message': f"{res['message']}，{note}"}
            await _io(desk_timer.flush_pending_io)
            _poke_home_display()
            await _cancel_timer_voice_say()
            if probed_foc:
                need_stop_foc = bool(probed_foc_phase)
            else:
                need_stop_foc = bool(focus_phase[0] or cached_foc)
                if not need_stop_foc and study_on and state_cache.get('value') is None and (STUDY != 'http://127.0.0.1:8093' or inbox.path == Path('/var/lib/thinksmart-home/messages.json')):
                    cold_st = await _get_json(request.app[SESSION], f'{STUDY}/api/study', 1.2)
                    need_stop_foc = bool(((cold_st or {}).get('focus') or {}).get('phase'))
            if need_stop_foc and study_on:
                focus_phase[0] = None
                study_good['data'] = None
                await _post_json(request.app[SESSION], f'{STUDY}/api/study/focus', {'action': 'stop'}, 2.0)
            if amb in VALID_AMBIENTS:
                manual_amb_guard[0] = False
                play_op_gen[0] += 1
                clip_player.stop()
                await _unduck_home_audio_if_idle()
                _clear_all_amb_owners()
                my_amb_gen = amb_op_gen[0]
                amb_fwd = {'preset': amb, **_clean_amb_layer_args(body)}
                amb_st, amb_data = await _post_json(request.app[SESSION], f'{MUSIC}/ambient', amb_fwd, 4.0)
                if amb_st == 200 and isinstance(amb_data, dict) and amb_data.get('ok'):
                    if amb_op_gen[0] == my_amb_gen and desk_timer.phase in ('running', 'paused'):
                        ambient_owner['timer'] = True
                        _note_owned_amb(amb_data)
                    elif amb_op_gen[0] == my_amb_gen and desk_timer.phase not in ('running', 'paused'):
                        await _post_json(request.app[SESSION], f'{MUSIC}/ambient', {'preset': 'off'}, 3.0)
            else:
                s_f = await _stop_owned_ambient('focus')
                s_t = await _stop_owned_ambient('timer')
                if amb in ('off', 'none', 'stop', '0', '关闭', '停止', '静音') and not (s_f or s_t):
                    await _ensure_ambient_off(request.app[SESSION])
                elif amb in ('off', 'none', 'stop', '0', '关闭', '停止', '静音'):
                    manual_amb_guard[0] = False
            _forget_state()
            return web.json_response(res)
        if act == 'lap':
            with desk_timer.defer_io():
                res = desk_timer.lap()
            await _io(desk_timer.flush_pending_io)
            return web.json_response(res, status=200 if res.get('ok') else 400)
        if act == 'label':
            lbl = body.get('label', '')
            if not isinstance(lbl, str):
                raise web.HTTPBadRequest()
            with desk_timer.defer_io():
                res = desk_timer.set_label(lbl)
            await _io(desk_timer.flush_pending_io)
            return web.json_response(res, status=200 if res.get('ok') else 400)
        if act == 'pause':
            with desk_timer.defer_io():
                res = desk_timer.pause()
            await _io(desk_timer.flush_pending_io)
            return web.json_response(res, status=200 if res.get('ok') else 400)
        if act == 'resume':
            with desk_timer.defer_io():
                res = desk_timer.resume()
            await _io(desk_timer.flush_pending_io)
            if res.get('ok'):
                _poke_home_display()
            return web.json_response(res, status=200 if res.get('ok') else 400)
        if act == 'add':
            raw_d = body.get('seconds', 60)
            d_f = _finite_float(raw_d)
            if d_f is None or not isinstance(raw_d, (int, float)) or isinstance(raw_d, bool):
                raise web.HTTPBadRequest()
            was_done = desk_timer.phase == 'done'
            if was_done:
                alarm_cancel_ev.set()
                play_op_gen[0] += 1
                clip_player.stop()
            with desk_timer.defer_io():
                res = desk_timer.add_seconds(int(round(d_f)))
            await _io(desk_timer.flush_pending_io)
            if was_done:
                await _cancel_timer_voice_say()
            return web.json_response(res, status=200 if res.get('ok') else 400)
        if act in ('stop', 'cancel', 'ack'):
            had_desk = desk_timer.phase is not None
            if had_desk:
                # Stop active/ringing desk timer immediately before any client HTTP query
                alarm_cancel_ev.set()
                play_op_gen[0] += 1
                clip_player.stop()
                with desk_timer.defer_io():
                    res = desk_timer.stop()
                await _io(desk_timer.flush_pending_io)
                await _cancel_timer_voice_say()
                await _stop_owned_ambient('timer')
                others = await _client_timers(request.app[SESSION]) if act != 'ack' else []
                if others:
                    res = {**res, 'message': f"{res['message']}，{_client_timer_txt(others[0])}，到点照样响"}
                return web.json_response(res)
            others = await _client_timers(request.app[SESSION]) if act != 'ack' else []
            if others:
                if len(others) > 1:
                    return web.json_response({'ok': False, 'items': [{'id': x.get('id'), 'label': x.get('label') or '倒计时'} for x in others[:6]],
                                              'error': f'有 {len(others)} 个倒计时在走：' + '，'.join(_client_timer_txt(x) for x in others[:4]) + '。要取消哪一个？'})
                st_c, d = await _post_json(request.app[SESSION], f'{CLIENT_API}/api/alarms/delete', {'id': others[0].get('id')}, 4.0)
                _forget_client_alarms()
                _forget_state()
                if st_c == 200 and isinstance(d, dict) and d.get('ok'):
                    lbl_o = str(others[0].get('label') or '').strip()
                    return web.json_response({'ok': True, 'timer': None, 'message': f'「{lbl_o}」已取消' if lbl_o and lbl_o != '倒计时' else '倒计时已取消'})
                return web.json_response({'ok': False, 'error': '倒计时没有取消成功，请再试一次'})
            await _stop_owned_ambient('timer')
            return web.json_response({'ok': True, 'timer': None, 'message': '现在没有在走的计时'})
        raise web.HTTPBadRequest()

    async def alarms_api(request):
        session = request.app[SESSION]
        if request.method == 'GET':
            data = await _get_json(session, f'{CLIENT_API}/api/alarms', 2.5, etag_box=alarms_full_etag_box)
            if not isinstance(data, dict):
                return web.json_response({'ok': False, 'error': '闹钟服务暂时不可用'}, status=502)
            if isinstance(data.get('items'), list):
                data = dict(data)
                data['items'] = [
                    x for x in data['items']
                    if isinstance(x, dict) and not str(x.get('label') or '').startswith(MED_ALARM_PREFIX)
                ]
            return _json_etag_resp(request, data)
        body = await body_of(request)
        act = str(body.get('action') or '').strip().lower()
        if act not in ('stop', 'snooze', 'clear_missed') and not _plg_on('alarms'):
            return _plg_off_resp('桌面闹钟管理插件已关闭')
        route_map = {
            'create': ('/api/alarms/create', {
                k: body[k] for k in ('kind', 'time', 'days_from_today', 'date', 'hours', 'minutes', 'seconds',
                                     'repeat', 'weekdays', 'month_day', 'label', 'say')
                if k in body and body[k] is not None
            }),
            'update': ('/api/alarms/update', {
                k: body[k] for k in ('id', 'time', 'days_from_today', 'date', 'repeat', 'weekdays', 'month_day', 'label')
                if k in body and body[k] is not None
            }),
            'delete': ('/api/alarms/delete', {'id': body.get('id')}),
            'snooze': ('/api/alarms/snooze', {}),
            'stop': ('/api/alarms/stop', {}),
            'clear_missed': ('/api/alarms/missed/clear', {}),
            'volume': ('/api/alarm-volume', {'volume': body.get('volume')}),
            'tone': ('/api/alarm-tone', {'tone': body.get('tone')}),
            'preview_tone': ('/api/alarm-tone', {'preview': True, 'tone': body.get('tone')}),
            'stop_preview': ('/api/alarm-tone', {'stop': True}),
        }
        spec = route_map.get(act)
        if spec is None:
            raise web.HTTPBadRequest()
        path_u, fwd = spec
        if act in ('create', 'update') and isinstance(fwd.get('label'), str):
            lbl_s = fwd['label'].lstrip()
            while lbl_s.startswith(MED_ALARM_PREFIX):
                lbl_s = lbl_s[len(MED_ALARM_PREFIX):].lstrip()
            fwd['label'] = lbl_s
        status, data = await _post_json(session, f'{CLIENT_API}{path_u}', fwd, 4.0)
        alarms_memo['at'] = -1e9
        alarms_etag_box.update(etag=None, data=None)
        alarms_full_etag_box.update(etag=None, data=None)
        _forget_state()
        if not isinstance(data, dict):
            return web.json_response({'ok': False, 'error': '闹钟操作未响应，请稍后重试'}, status=502)
        return web.json_response(data, status=200 if status == 200 else 400, headers={'Cache-Control': 'no-store'})

    def _muse_disabled_resp():
        return web.json_response({'ok': False, 'error': 'Muse 云电脑插件已关闭', 'disabled': True}, status=409, headers={'Cache-Control': 'no-store'})

    _qr_cache_lock = threading.Lock()
    _qr_cache: dict[str, object] = {'path': '', 'mtime_ns': -1, 'size': -1, 'raw': b'', 'gz': b'', 'etag': ''}

    def _load_qr_cached():
        for cand in (Path('/usr/local/share/thinksmart-kiosk/qrcode.js'), Path(__file__).resolve().parents[1] / 'kiosk' / 'web' / 'qrcode.js'):
            try:
                st = cand.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > 1024 * 1024:
                continue
            key = str(cand)
            with _qr_cache_lock:
                if (
                    _qr_cache['path'] == key
                    and _qr_cache['mtime_ns'] == st.st_mtime_ns
                    and _qr_cache['size'] == st.st_size
                    and _qr_cache['raw']
                ):
                    return dict(_qr_cache)
            raw = cand.read_bytes()
            if len(raw) > 1024 * 1024:
                continue
            gz = gzip.compress(raw, compresslevel=6)
            etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
            snap = {'path': key, 'mtime_ns': st.st_mtime_ns, 'size': st.st_size, 'raw': raw, 'gz': gz, 'etag': etag}
            with _qr_cache_lock:
                _qr_cache.clear()
                _qr_cache.update(snap)
            return dict(snap)
        return None

    async def get_qrcode_js(request):
        cached = await asyncio.to_thread(_load_qr_cached)
        if not cached:
            raise web.HTTPNotFound()
        etag = str(cached['etag'])
        inm = request.headers.get('If-None-Match', '')
        inm_match = inm.strip() == '*' or any(t.strip().removeprefix('W/') == etag for t in inm.split(',') if t.strip())
        base_headers = {
            'Cache-Control': 'public, max-age=86400',
            'ETag': etag,
            'Vary': 'Accept-Encoding',
        }
        if inm_match:
            return web.Response(status=304, headers=base_headers)
        if accepts_gzip(request.headers.get('Accept-Encoding', '')) and cached['gz']:
            return web.Response(
                body=cached['gz'],
                content_type='application/javascript',
                charset='utf-8',
                headers={**base_headers, 'Content-Encoding': 'gzip'},
            )
        return web.Response(body=cached['raw'], content_type='application/javascript', charset='utf-8', headers=base_headers)

    def _muse_send_timeout_s() -> float:
        try:
            wait_s = int(os.environ.get('THINKSMART_MUSE_SCREEN_WAIT_SEC') or 12)
        except ValueError:
            wait_s = 12
        wait_s = max(1, min(wait_s, 60))
        return min(75.0, max(20.0, float(wait_s + 12)))

    async def _read_json_body_resp(request, *, allow_empty: bool = False):
        if allow_empty:
            raw = await _read_bounded(request.content, 16384)
            if len(raw) > 16384:
                return None, web.json_response({'ok': False, 'error': '请求内容过大'}, status=413, headers={'Cache-Control': 'no-store'})
            if not raw or not raw.strip():
                return {}, None
            try:
                body = json.loads(
                    raw.decode('utf-8'),
                    parse_constant=lambda _c: (_ for _ in ()).throw(ValueError('non-finite constant')),
                )
            except (ValueError, UnicodeDecodeError):
                return None, web.json_response({'ok': False, 'error': '请求内容无法解析'}, status=400, headers={'Cache-Control': 'no-store'})
            if not isinstance(body, dict):
                return None, web.json_response({'ok': False, 'error': '请求体必须是 JSON 对象'}, status=400, headers={'Cache-Control': 'no-store'})
            return body, None
        try:
            return await body_of(request), None
        except web.HTTPRequestEntityTooLarge:
            return None, web.json_response({'ok': False, 'error': '请求内容过大'}, status=413, headers={'Cache-Control': 'no-store'})
        except web.HTTPException:
            return None, web.json_response({'ok': False, 'error': '请求体必须是 JSON 对象'}, status=400, headers={'Cache-Control': 'no-store'})

    async def _extract_muse_ptt_fwd(request) -> tuple[dict | None, web.Response | None]:
        body, err = await _read_json_body_resp(request, allow_empty=True)
        if err is not None:
            return None, err
        fwd = {}
        if type(body.get('seq')) is int:
            fwd['seq'] = body['seq']
        pid = body.get('press_id')
        if isinstance(pid, str) and pid.strip():
            fwd['press_id'] = pid.strip()[:80]
        return fwd, None

    async def muse_status_api(request):
        if not _plg_on('muse'):
            return web.json_response({
                'ok': True,
                'plugin_enabled': False,
                'muse_wake_enabled': False,
                'muse_wake_label': '你好缪斯',
                'connected': False,
                'paired': False,
                'muse_name': '',
                'voice_state': 'idle',
                'active_route': 'default',
                'mic_on': True,
                'ptt_held': False,
                'running_tasks': 0,
                'active_scene': {'name': 'normal', 'quiet_remaining_s': 0, 'since': 0},
                'voice_call': {'active': False, 'state': 'idle', 'muted': False, 'started_at': 0, 'connected_at': 0, 'duration_s': 0, 'live_text': '', 'error': '', 'reason': ''},
                'inbox': [],
            }, headers={'Cache-Control': 'no-store'})
        session = request.app[SESSION]
        qs = '?fresh=1' if request.query.get('fresh') == '1' else ''
        data = await _get_json(session, f'{CLIENT_API}/api/muse/status{qs}', 4.0, max_bytes=1048576)
        if not isinstance(data, dict):
            return web.json_response({'ok': False, 'error': '语音主服务暂时不可用'}, status=502, headers={'Cache-Control': 'no-store'})
        return web.json_response(data, headers={'Cache-Control': 'no-store'})

    async def _muse_fwd_post(request, client_path: str, payload: dict, timeout_s: float):
        session = request.app[SESSION]
        status, data = await _post_json(
            session, f'{CLIENT_API}{client_path}', payload, timeout_s,
            headers={'X-TS-Internal': '1', 'X-TS-Room-Revision': request.headers.get('X-TS-Room-Revision', ''),
                     'X-TS-Room-Key': request.headers.get('X-TS-Room-Key', '')},
            max_bytes=1048576,
        )
        if status == 504:
            return web.json_response({'ok': False, 'error': 'Muse 响应超时，请稍后再试'}, status=504, headers={'Cache-Control': 'no-store'})
        if status == 0 or not isinstance(data, dict):
            return web.json_response({'ok': False, 'error': '语音主服务暂时不可用'}, status=502, headers={'Cache-Control': 'no-store'})
        return web.json_response(data, status=status, headers={'Cache-Control': 'no-store'})

    async def muse_room_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        body, err = await _read_json_body_resp(request)
        if err is not None:
            return err
        return await _muse_fwd_post(request, '/api/muse/room', body, 16.0)

    async def muse_send_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        body, err = await _read_json_body_resp(request)
        if err is not None:
            return err
        return await _muse_fwd_post(request, '/api/muse/send', {'text': body.get('text')}, _muse_send_timeout_s())

    async def muse_replay_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        body, err = await _read_json_body_resp(request)
        if err is not None:
            return err
        fwd = {}
        if body.get('text') is not None:
            fwd['text'] = body.get('text')
        if body.get('id') is not None:
            fwd['id'] = body.get('id')
        return await _muse_fwd_post(request, '/api/muse/replay', fwd, 4.0)

    async def muse_ptt_start_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        fwd, err = await _extract_muse_ptt_fwd(request)
        if err is not None:
            return err
        return await _muse_fwd_post(request, '/api/muse/ptt/start', fwd, 4.0)

    async def muse_ptt_stop_api(request):
        fwd, err = await _extract_muse_ptt_fwd(request)
        if err is not None:
            return err
        return await _muse_fwd_post(request, '/api/muse/ptt/stop', fwd, 4.0)

    async def muse_call_start_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        return await _muse_fwd_post(request, '/api/muse/call/start', {}, 20.0)

    async def muse_call_stop_api(request):
        return await _muse_fwd_post(request, '/api/muse/call/stop', {}, 18.0)

    async def muse_call_mute_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        body, err = await _read_json_body_resp(request)
        if err is not None:
            return err
        return await _muse_fwd_post(request, '/api/muse/call/mute', {'muted': body.get('muted')}, 4.0)

    async def muse_call_barge_in_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        return await _muse_fwd_post(request, '/api/muse/call/barge-in', {}, 4.0)

    async def muse_quick_relay_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        body, err = await _read_json_body_resp(request)
        if err is not None:
            return err
        raw_text = body.get('text')
        if not isinstance(raw_text, str) or not raw_text.strip():
            return web.json_response({'ok': False, 'error': '传话内容不能为空'}, status=400, headers={'Cache-Control': 'no-store'})
        return await _muse_fwd_post(request, '/api/muse/quick-relay', {'text': raw_text}, 12.0)

    async def muse_scene_api(request):
        body, err = await _read_json_body_resp(request)
        if err is not None:
            return err
        resp = await _muse_fwd_post(request, '/api/muse/scene', body, 20.0)
        if resp.status == 200:
            _forget_state()
        return resp

    async def muse_reconnect_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        return await _muse_fwd_post(request, '/api/muse/reconnect', {}, 28.0)

    async def muse_family_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        body, err = await _read_json_body_resp(request)
        if err is not None:
            return err
        return await _muse_fwd_post(request, '/api/muse/family', body, 55.0)

    async def muse_card_action_api(request):
        if not _plg_on('muse'):
            return _muse_disabled_resp()
        body, err = await _read_json_body_resp(request)
        if err is not None:
            return err
        return await _muse_fwd_post(request, '/api/muse/card/action', body, 30.0)

    _muse_card_memo = (None, [])

    def _muse_card_items():
        nonlocal _muse_card_memo
        if not _plg_on('muse') or _rooms.current().problem:
            return []
        try:
            inb_env = (os.environ.get('THINKSMART_MUSE_INBOX') or '').strip()
            p = _rooms.inbox(Path(inb_env or '/var/lib/thinksmart-muse/inbox.json'))
            if p.parent.is_symlink() or p.is_symlink() or not p.is_file():
                return []
            st = p.lstat()
            sig = (p, st.st_ino, st.st_mtime_ns, st.st_size)
            # Snapshot both together. The preview and inbox workers can overlap.
            cached, rows = _muse_card_memo
            if sig != cached:
                raw = json.loads(p.read_text(encoding='utf-8'))
                rows = raw.get('items') if isinstance(raw, dict) else raw
                rows = rows if isinstance(rows, list) else []
                _muse_card_memo = sig, rows
            return rows
        except (ValueError, OSError):
            return []

    def _pending_muse_cards():
        with _rooms.pin() as route:
            cards = _pending_in_room()
            if cards and not _rooms.live():
                return []
            for row in cards:
                row.update(room_revision=route.revision, room_key=route.scope)
            return cards

    def _pending_in_room():
        result = []
        now_s = int(time.time())
        for it in reversed(_muse_card_items()):
            if not isinstance(it, dict) or it.get('role') != 'muse':
                continue
            card = it.get('card')
            if not isinstance(card, dict) or card.get('action_taken') or card.get('replaced'):
                continue
            # Only a card explicitly approved while the display was lit can
            # appear during DND. Old silent cards stay in the inbox.
            if (it.get('silent') or card.get('dnd_silent')) and card.get('silent_popup') is not True:
                continue
            if not card.get('actions') and not card.get('popup'):
                continue
            at = it.get('at')
            if type(at) is not int or not 0 <= now_s - at <= 600 or not it.get('id'):
                continue
            result.append({'id': str(it['id']), 'at': at, 'card': card})
            if len(result) == 8:
                break
        return result

    def _read_muse_preview(key):
        # Only a current inbox card can reference a private JPEG. No workspace path is served.
        for item in _muse_card_items():
            if not isinstance(item, dict) or item.get('role') != 'muse':
                continue
            card = item.get('card')
            attachment = card.get('attachment') if isinstance(card, dict) else None
            if isinstance(attachment, dict) and attachment.get('preview') == key:
                break
        else:
            raise FileNotFoundError
        folder = Path((os.environ.get('THINKSMART_MUSE_INBOX') or '').strip()
                      or '/var/lib/thinksmart-muse/inbox.json').parent
        folder = _rooms.preview_dir(folder)
        if folder.is_symlink() or folder.stat().st_uid != os.geteuid():
            raise FileNotFoundError
        fd = os.open(folder / (key + '.jpg'), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1 or st.st_size > 30720:
                raise FileNotFoundError
            return f.read(30720)

    async def get_muse_preview(request):
        key = request.match_info['key']
        if not _plg_on('muse') or not re.fullmatch('[a-f0-9]{32}', key):
            raise web.HTTPNotFound()
        try:
            jpeg = await asyncio.to_thread(_read_muse_preview, key)
        except OSError:
            raise web.HTTPNotFound() from None
        return web.Response(body=jpeg, content_type='image/jpeg',
                            headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})

    async def get_inbox(request):
        inbox.sync_disk()
        cd_seq = countdowns.open_ui_seq
        cd_fresh = countdowns.is_open_ui_fresh()
        cd_cseq = countdowns.close_ui_seq
        cd_cfresh = countdowns.is_close_ui_fresh()
        ph_on = _plg_on('photos')
        ph_seq = int(photo_cmd_box['seq']) if ph_on else 0
        ph_act = str(photo_cmd_box['action']) if ph_on else ''
        ph_fresh = bool(ph_on and ph_seq > 0 and (time.monotonic() - photo_cmd_box['at']) < 15.0)
        ph_alb = str(photo_cmd_box['album']) if ph_fresh else ''
        ph_rev = int((await _photos_summary_fast_async()).get('rev') or 0) if ph_on else 0
        tw = await _tutor_wake_token_async()
        cards = await asyncio.to_thread(_pending_muse_cards)
        mc = cards[0] if cards else None
        mc_sig = tuple((c['id'], c['at'], c['room_revision'], c['room_key']) for c in cards)
        return _memo_resp(request, inbox_memo, (inbox.version, cd_seq, cd_fresh, cd_cseq, cd_cfresh, ph_seq, ph_act, ph_fresh, ph_alb, ph_rev, tw, mc_sig),
                          lambda: (lambda u: {'count': len(u), 'unread': u[:5], 'cd_open_seq': cd_seq, 'cd_open_fresh': cd_fresh, 'cd_close_seq': cd_cseq, 'cd_close_fresh': cd_cfresh, 'photo_cmd_seq': ph_seq, 'photo_cmd_action': ph_act, 'photo_cmd_fresh': ph_fresh, 'photo_cmd_album': ph_alb, 'photo_rev': ph_rev, 'tutor_wake': tw, 'muse_pending_card': mc, 'muse_pending_cards': cards})(inbox.unread()), 4)

    async def post_ack(request):
        body = await body_of(request)
        msg_id = body.get('id')
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        with inbox.lock:
            inbox._sync_disk_locked()
            cur_m = next((m for m in inbox.items if m['id'] == msg_id
                          and (m.get('source', 'phone') == 'phone' or (m.get('due') and m.get('fired')))), None)
        if cur_m is None:
            raise web.HTTPNotFound()
        if cur_m.get('kind') == 'voice':
            if voice_recorder.is_recording:
                return web.json_response({'ok': False, 'error': '正在录音，请先发送或取消'}, status=409)
            if _media_busy():
                return web.json_response({'ok': False, 'error': '当前正在视频通话或投屏，暂时无法播放语音'}, status=400)

        async def _play_voice_item(m_obj):
            duck_sec = max(24.0, min(65.0, float(m_obj.get('duration') or 20.0) + 4.0))
            home_duck_hold[0] += 1
            played_ok = False
            try:
                play_op_gen[0] += 1
                my_play_gen = play_op_gen[0]
                clip_player.stop()
                await _duck_home_audio(duck_sec)
                if play_op_gen[0] == my_play_gen and not voice_recorder.is_recording and not _media_busy():
                    played_ok = clip_player.play_mp3_file(inbox.voice_dir / f'{msg_id}.mp3', on_done=_schedule_unduck_check)
            finally:
                home_duck_hold[0] = max(0, home_duck_hold[0] - 1)
            if not played_ok:
                await _unduck_home_audio_if_idle()
            return played_ok

        preplay_voice = bool(
            cur_m.get('kind') == 'voice'
            and cur_m.get('read_at') is None
            and (inbox.voice_dir / f'{msg_id}.mp3').is_file()
        )
        if preplay_voice:
            if not await _play_voice_item(cur_m):
                with inbox.lock:
                    still_exists = any(m['id'] == msg_id for m in inbox.items) and (inbox.voice_dir / f'{msg_id}.mp3').is_file()
                if not still_exists:
                    raise web.HTTPNotFound()
                return web.json_response({'ok': False, 'error': '语音暂时无法播放，请重试'}, status=409)
        try:
            item, first = await _io(inbox.ack, msg_id, expected_source=None if cur_m.get('due') else 'phone')
        except OSError:
            if preplay_voice:
                clip_player.stop()
                await _unduck_home_audio_if_idle()
            return web.json_response({'ok': False, 'error': '留言状态保存失败，请稍后重试'}, status=503)
        if item is None:
            if preplay_voice:
                clip_player.stop()
                await _unduck_home_audio_if_idle()
            raise web.HTTPNotFound()
        if not voice_recorder.is_recording:
            if item.get('kind') == 'voice':
                if not preplay_voice:
                    await _play_voice_item(item)
            elif first and not item.get('due'):  # a reminder was already read out when it came up
                play_op_gen[0] += 1
                clip_player.stop()
                await _unduck_home_audio_if_idle()
                # read the message out once (shared voice channel: never over XiaoZhi / a call / AirPlay)
                status, _ = await _voice_say_internal(request.app[SESSION],
                                                        {'text': f'{item.get("who") or ""}留言：{item["text"]}'[:240]}, 3.0)
                if status != 200:
                    LOG.warning('message read-out not queued (HTTP %s)', status)
        _forget_state()
        return web.json_response({'ok': True, 'message': item})

    async def get_messages(request):
        try:
            n = max(1, min(MAX_MSGS, int(request.query.get('limit', 20))))
        except ValueError:
            raise web.HTTPBadRequest()
        inbox.sync_disk()
        return _memo_resp(request, msgs_memo, (inbox.version, n),
                          lambda: {'messages': inbox.recent(n), 'quick': list(inbox.quick),
                                   'family': list(inbox.family), 'custom_family': inbox.family != FAMILY}, 6)

    def _who_of(v):
        if not isinstance(v, str):
            return ''
        s = v.strip()
        if not s:
            return ''
        with inbox.lock:
            inbox._sync_disk_locked()
            return s if s in inbox.family else ''

    def _clean_strict_who(v):
        if v is None:
            return ''
        if not isinstance(v, str):
            raise web.HTTPBadRequest()
        return v.strip()

    async def _sleep_on():
        sess = app.get(SESSION)
        if sess is None or sess.closed:
            return False
        st = await _get_json(sess, f'{MUSIC}/status?lite=1', 1.2)
        return isinstance(st, dict) and isinstance(st.get('sleep_session'), dict)

    async def _wake_for_message():
        """A new phone message lights the screen, except while a sleep session is on (11-12)."""
        if send_preview is None:
            return
        if await _sleep_on():
            LOG.info('new message during sleep mode: the screen stays dark')
            return
        _poke_home_display('message')
        with contextlib.suppress(OSError):
            send_preview({'clear': True})   # wake the screen (same channel as the brightness panel)

    async def post_message(request):
        internal(request)
        body = await body_of(request)
        text = body.get('text')
        if not isinstance(text, str):
            raise web.HTTPBadRequest()
        who_s = _clean_strict_who(body.get('who'))
        due = body.get('due')
        if due is not None and (isinstance(due, bool) or not isinstance(due, (int, float)) or not math.isfinite(due)):
            raise web.HTTPBadRequest()
        rp = body.get('repeat')
        if rp is not None and (not isinstance(rp, str) or len(rp) > 12):
            raise web.HTTPBadRequest()
        days = body.get('days')
        if days is not None and not (isinstance(days, list) and len(days) <= 7):
            raise web.HTTPBadRequest()
        clock = body.get('clock')
        if clock is not None:
            # 2026-12-12: the phone sends 「今天/明天/后天 + 几点」 and the time is worked out on the device's
            # clock (the phone may be in another time zone, and the device may have moved)
            if not isinstance(clock, str) or len(clock) > 5:
                raise web.HTTPBadRequest()
            due = due_from_clock(body.get('day', 0), clock, parse_repeat(rp, days)[0] if rp else None)
            if due is None:
                return web.json_response({'ok': False, 'error': '提醒时间没选好'}, status=400)
            wall = True
        else:   # an older page: its own number; whole minutes are a picked clock time, not 「N 分钟后」
            wall = due is not None and float(due).is_integer() and int(due) % 60 == 0
        try:
            item = await _io(inbox.add, text, 'phone', who_s, '', due, rp, days, wall, strict_who=True)
        except FamilyChanged as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=409)
        except OverflowError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=429)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '留言保存失败，请稍后重试'}, status=503)
        _forget_state()
        LOG.info('new message (%d chars%s)', len(item['text']), (', reminder ' + (item.get('repeat') or 'once')) if item.get('due') else '')
        if not item.get('due') and not body.get('quiet'):
            await _wake_for_message()
        return web.json_response({'ok': True, 'message': item})

    voice_tx_sem = asyncio.Semaphore(1)

    async def post_message_voice(request):
        internal(request)
        json_who = ''
        if request.content_type == 'application/json':
            max_b64_len = int(MAX_VOICE_WAV * 4 / 3) + 4096
            body = await body_of(request, max_b64_len + 8192)
            b64 = body.get('wav_b64')
            if not isinstance(b64, str) or len(b64) > max_b64_len:
                raise web.HTTPBadRequest()
            json_who = _clean_strict_who(body.get('who'))
            try:
                raw_wav = base64.b64decode(b64, validate=True)
            except Exception:
                raise web.HTTPBadRequest()
            del b64, body
        else:
            raw_wav = await _read_bounded(request.content, MAX_VOICE_WAV)
        if len(raw_wav) > MAX_VOICE_WAV:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_VOICE_WAV, actual_size=len(raw_wav))
        try:
            async with voice_tx_sem:
                inbox.check_rate()
                mp3_bytes, dur = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _transcode_to_voice_mp3, raw_wav, False)
                del raw_wav
                item = await _io(inbox.add_voice, mp3_bytes, dur, 'phone', (request.query.get('who') or '').strip() or json_who, strict_who=True)
        except FamilyChanged as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=409)
        except OverflowError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=429)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '语音保存失败，请稍后重试'}, status=503)
        _forget_state()
        LOG.info('new phone voice message (%.1fs, %dB)', dur, len(mp3_bytes))
        del mp3_bytes
        _start_transcript(item['id'])
        await _wake_for_message()
        return web.json_response({'ok': True, 'message': item})

    async def get_message_audio(request):
        msg_id = request.match_info.get('id', '')
        if not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPNotFound()
        etag = f'"v-{msg_id}"'
        if etag_matches(request.headers.get('If-None-Match'), etag):
            with inbox.lock:
                inbox._sync_disk_locked()
                has_msg = (
                    any(m.get('id') == msg_id and m.get('kind') == 'voice' for m in inbox.items)
                    and not inbox.voice_dir.is_symlink()
                    and _reg_file_sig(inbox.voice_dir / f'{msg_id}.mp3') is not None
                )
            if not has_msg:
                raise web.HTTPNotFound()
            return web.Response(status=304, headers={'ETag': etag, 'Cache-Control': 'private, max-age=3600'})
        try:
            mp3 = await asyncio.get_running_loop().run_in_executor(_IO_POOL, inbox.read_voice_bytes, msg_id)
        except FileNotFoundError:
            raise web.HTTPNotFound()
        return web.Response(
            body=mp3,
            content_type='audio/mpeg',
            headers={'ETag': etag, 'Cache-Control': 'private, max-age=3600', 'Content-Disposition': 'inline'},
        )

    async def post_message_play(request):
        body = await body_of(request)
        msg_id = body.get('id')
        if body.get('stop') is True:
            play_op_gen[0] += 1
            alarm_cancel_ev.set()
            clip_player.stop()
            await _cancel_timer_voice_say()
            await _unduck_home_audio_if_idle()
            return web.json_response({'ok': True, 'playing': False})
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        if voice_recorder.is_recording:
            return web.json_response({'ok': False, 'error': '正在录音，请先发送或取消'}, status=409)
        if _media_busy():
            return web.json_response({'ok': False, 'error': '当前正在视频通话或投屏，暂时无法播放语音'}, status=400)
        try:
            _ = await asyncio.get_running_loop().run_in_executor(_IO_POOL, inbox.read_voice_bytes, msg_id)
        except FileNotFoundError:
            raise web.HTTPNotFound()
        cur = None
        with inbox.lock:
            inbox._sync_disk_locked()
            cur = next((m for m in inbox.items if m['id'] == msg_id), None)
        duck_sec = max(24.0, min(65.0, float((cur or {}).get('duration') or 20.0) + 4.0))
        home_duck_hold[0] += 1
        ok = False
        try:
            play_op_gen[0] += 1
            my_play_gen = play_op_gen[0]
            clip_player.stop()
            await _duck_home_audio(duck_sec)
            if play_op_gen[0] == my_play_gen and not voice_recorder.is_recording and not _media_busy():
                ok = clip_player.play_mp3_file(inbox.voice_dir / f'{msg_id}.mp3', on_done=_schedule_unduck_check)
        finally:
            home_duck_hold[0] = max(0, home_duck_hold[0] - 1)
        item = None
        if ok and cur and cur.get('source', 'phone') == 'phone' and cur.get('read_at') is None:
            with contextlib.suppress(OSError):
                item, _ = await _io(inbox.ack, msg_id, expected_source='phone')
                _forget_state()
        if not ok:
            await _unduck_home_audio_if_idle()
            with inbox.lock:
                still_exists = any(m['id'] == msg_id for m in inbox.items) and (inbox.voice_dir / f'{msg_id}.mp3').is_file()
            if not still_exists:
                raise web.HTTPNotFound()
        return web.json_response({'ok': ok, 'message': item})

    async def post_message_ack_phone(request):
        internal(request)
        body = await body_of(request)
        msg_id = body.get('id')
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        try:
            item, _ = await _io(inbox.ack, msg_id, expected_source='screen')
        except OSError:
            return web.json_response({'ok': False, 'error': '状态保存失败'}, status=503)
        if item is None:
            raise web.HTTPNotFound()
        _forget_state()
        return web.json_response({'ok': True, 'message': item})

    async def post_screen_reply(request):
        body = await body_of(request)
        text = body.get('text')
        if not isinstance(text, str):
            raise web.HTTPBadRequest()
        who_s = _clean_strict_who(body.get('who'))
        try:
            item = await _io(inbox.add, text, 'screen', who_s, 'home' if body.get('tag') == 'home' else '', strict_who=True)
        except FamilyChanged as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=409)
        except OverflowError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=429)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '回复保存失败，请稍后重试'}, status=503)
        _forget_state()
        LOG.info('new screen text reply (%d chars)', len(item['text']))
        return web.json_response({'ok': True, 'message': item})

    async def post_voice_reply(request):
        body = await body_of(request)
        act = str(body.get('action') or '').strip().lower()
        if act not in ('start', 'cancel', 'stop'):
            raise web.HTTPBadRequest()
        async with voice_reply_lock:
            if act == 'start':
                if _media_busy():
                    return web.json_response({'ok': False, 'error': '当前正在视频通话或投屏，暂时无法录语音留言'}, status=400)
                try:
                    inbox.check_rate()
                except OverflowError as exc:
                    return web.json_response({'ok': False, 'error': str(exc)}, status=429)
                home_duck_hold[0] += 1
                started_ok = False
                try:
                    play_op_gen[0] += 1
                    clip_player.stop()
                    await _duck_home_audio(66.0)
                    res = await voice_recorder.start(on_done=_schedule_unduck_check)
                    started_ok = True
                    return web.json_response(res)
                except Exception as exc:
                    return web.json_response({'ok': False, 'error': str(exc) or '麦克风暂时不可用'}, status=400)
                finally:
                    home_duck_hold[0] = max(0, home_duck_hold[0] - 1)
                    if not started_ok:
                        if voice_recorder.is_recording:
                            with contextlib.suppress(Exception):
                                await asyncio.shield(voice_recorder.cancel())
                        with contextlib.suppress(Exception):
                            await asyncio.shield(_unduck_home_audio_if_idle())
            if act == 'cancel':
                res = await voice_recorder.cancel()
                await _unduck_home_audio_if_idle()
                return web.json_response(res)
            who_s = _clean_strict_who(body.get('who'))
            try:
                mp3_bytes, dur = await voice_recorder.finish_to_mp3()
                item = await _io(inbox.add_voice, mp3_bytes, dur, 'screen', who_s, strict_who=True)
            except FamilyChanged as exc:
                return web.json_response({'ok': False, 'error': str(exc)}, status=409)
            except OverflowError as exc:
                return web.json_response({'ok': False, 'error': str(exc)}, status=429)
            except ValueError as exc:
                return web.json_response({'ok': False, 'error': str(exc)}, status=400)
            except OSError:
                return web.json_response({'ok': False, 'error': '语音回复保存失败'}, status=503)
            finally:
                with contextlib.suppress(Exception):
                    await asyncio.shield(_unduck_home_audio_if_idle())
            _forget_state()
            LOG.info('new screen voice reply (%.1fs, %dB)', dur, len(mp3_bytes))
            _start_transcript(item['id'])
            return web.json_response({'ok': True, 'message': item})

    # ---- 2026-11-12 (Claude): transcripts, quick replies, reminders, 小麦's tool ----
    transcribe_tasks = set()
    transcribe_sem = asyncio.Semaphore(1)

    async def _transcribe(msg_id):
        cfg = asr_endpoint()
        if not cfg:
            return
        for attempt in range(2):
            with inbox.lock:
                still_present = any(m.get('id') == msg_id and m.get('kind') == 'voice' for m in inbox.items)
            if not still_present:
                return
            try:
                async with transcribe_sem:
                    with inbox.lock:
                        still_present = any(m.get('id') == msg_id and m.get('kind') == 'voice' for m in inbox.items)
                    if not still_present:
                        return
                    loop = asyncio.get_running_loop()
                    wav = await loop.run_in_executor(_IO_POOL, _mp3_to_wav16k, inbox.voice_dir / f'{msg_id}.mp3')
                    pieces = await loop.run_in_executor(_IO_POOL, _wav_pieces, wav)
                    wav = None
                    texts = []
                    for piece in pieces:
                        form = aiohttp.FormData()
                        form.add_field('file', piece, filename='audio.wav', content_type='audio/wav')
                        for k, v in (('model', cfg['model']), ('language', cfg['language']), ('prompt', cfg['prompt'])):
                            if v:
                                form.add_field(k, v)
                        hdrs = {'Authorization': f'Bearer {cfg["key"]}'} if cfg['key'] else {}
                        async with app[SESSION].post(cfg['url'], data=form, headers=hdrs, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=40, sock_connect=5)) as r:
                            raw = await _read_bounded(r.content, 65536)
                            if r.status != 200 or len(raw) > 65536:
                                raise OSError(f'HTTP {r.status}')
                        payload = json.loads(raw.decode('utf-8'))
                        texts.append(str(payload.get('text') or '').strip() if isinstance(payload, dict) else '')
                    # each piece ends in 。 even when it was cut mid-sentence: join inner pieces with ，
                    text = ''.join((t[:-1] + '，') if (i < len(texts) - 1 and t.endswith('。')) else t for i, t in enumerate(texts)).strip()
                    if await _io(inbox.set_transcript, msg_id, text):
                        _forget_state()
                        LOG.info('voice message transcribed (%d chars)' if text else 'voice message: no words recognised (%d)', len(text))
                    _trim_idle_heap()
                    return
            except Exception as exc:
                LOG.warning('voice transcript failed (%s)%s', type(exc).__name__, '; retrying' if attempt == 0 else '')
                if attempt == 0:
                    await asyncio.sleep(20)

    transcript_later = {}   # 识别服务（家里的电脑）当时不在：过一阵再转，一条最多 6 次

    def _retry_transcripts():
        """两天内还没转出文字的语音留言，每半小时补转一次。"""
        if any(not t.done() for t in transcribe_tasks) or not asr_endpoint():
            return
        now_m, now_w = time.monotonic(), time.time()
        with inbox.lock:
            todo = [m['id'] for m in inbox.items if m.get('kind') == 'voice' and not m.get('transcript') and not m.get('no_speech')
                    and 120 < now_w - m['at'] < 2 * 86400]
        for k in [k for k in transcript_later if k not in todo]:
            transcript_later.pop(k)
        for msg_id in todo:
            n, at = transcript_later.get(msg_id, (0, -1e9))
            if n < 6 and now_m - at >= 1800:
                transcript_later[msg_id] = (n + 1, now_m)
                _start_transcript(msg_id)
                return   # one at a time

    app[RETRY_TRANSCRIPTS] = _retry_transcripts

    def _start_transcript(msg_id):
        t = asyncio.create_task(_transcribe(msg_id))
        transcribe_tasks.add(t)
        t.add_done_callback(transcribe_tasks.discard)

    async def _fire_reminders():
        if not _plg_on('messages'):
            return
        due_items = await _io(inbox.fire_due)
        if not due_items:
            return
        sleep_now = await _sleep_on()
        for m in due_items:
            _forget_state()
            if sleep_now:   # 11-12: sleep mode is on: it waits on the screen, dark and silent
                LOG.info('reminder shown quietly (sleep mode, %d chars)', len(m['text']))
                continue
            _poke_home_display('message')
            if send_preview is not None:
                with contextlib.suppress(OSError):
                    send_preview({'clear': True})
            if time.time() - (m.get('due') or 0) <= 3600:   # read it out once (not when it is hours late)
                who = m.get('who') or ''
                say = f'{who}，提醒你：{m["text"]}' if who else f'提醒：{m["text"]}'
                status, _ = await _voice_say_internal(app[SESSION], {'text': say[:240]}, 3.0)
                if status != 200:
                    LOG.warning('reminder read-out not queued (HTTP %s)', status)
            LOG.info('reminder shown (%d chars)', len(m['text']))

    app[FIRE_REMINDERS] = _fire_reminders

    async def post_message_family(request):
        body = await body_of(request)
        prev = body.get('previous')
        if prev is not None and not isinstance(prev, list):
            raise web.HTTPBadRequest()
        try:
            family = await _io(inbox.set_family, body.get('family'), prev)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=409 if isinstance(exc, FamilyChanged) else 400)
        except OSError:
            return web.json_response({'ok': False, 'error': '成员保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': True, 'family': family})

    async def post_message_quick(request):
        internal(request)
        body = await body_of(request)
        try:
            quick = await _io(inbox.set_quick, body.get('quick'))
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': True, 'quick': quick})

    async def post_message_recall(request):
        """Take a message back within 2 minutes: screen replies from the screen, phone messages from the phone."""
        body = await body_of(request)
        msg_id = body.get('id')
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        with inbox.lock:
            inbox._sync_disk_locked()
            cur = next((m for m in inbox.items if m['id'] == msg_id), None)
        if cur is None:
            return web.json_response({'ok': False, 'error': '这条留言已经不在了'}, status=404)
        if cur.get('due'):
            return web.json_response({'ok': False, 'error': '提醒请点「取消」'}, status=400)
        if cur.get('source') == 'phone':
            internal(request)   # the phone (through the intercom relay) takes back its own
        try:
            await _io(inbox.remove, msg_id, source=cur.get('source'), max_age=RECALL_SEC)
        except LookupError:
            return web.json_response({'ok': False, 'error': '这条留言已经不在了'}, status=404)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        if clip_player.current_path == inbox.voice_dir / f'{msg_id}.mp3':
            clip_player.stop()
            await _unduck_home_audio_if_idle()
        _forget_state()
        LOG.info('message taken back (%s)', cur.get('source'))
        return web.json_response({'ok': True})

    async def post_message_delete(request):
        """The phone deletes a message (any age; a reminder still to come is cancelled with it)."""
        internal(request)
        body = await body_of(request)
        msg_id = body.get('id')
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        try:
            await _io(inbox.remove, msg_id)
        except LookupError:
            return web.json_response({'ok': False, 'error': '这条留言已经不在了'}, status=404)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        if clip_player.current_path == inbox.voice_dir / f'{msg_id}.mp3':
            clip_player.stop()
            await _unduck_home_audio_if_idle()
        _forget_state()
        LOG.info('message deleted from the phone')
        return web.json_response({'ok': True})

    async def post_message_cancel(request):
        body = await body_of(request)
        msg_id = body.get('id')
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        try:
            ok = await _io(inbox.cancel_reminder, msg_id)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': ok}, status=200 if ok else 404)

    def _when_txt(t, m=None):
        tz = _local_tz()
        d, now = dt.datetime.fromtimestamp(t, tz), dt.datetime.now(tz)
        if m is not None and repeat_label(m):
            return f'{repeat_label(m)} {d.hour}:{d.minute:02d}'
        day = {0: '今天', 1: '明天', -1: '昨天'}.get((d.date() - now.date()).days) or f'{d.month}月{d.day}日'
        return f'{day} {d.hour}:{d.minute:02d}'

    def _pend_txt(m):
        return _when_txt(m['due'], m) + (f'提醒{m["who"]}' if m.get('who') else '') + f'：{m["text"]}'

    def _pend_hits(pend, kw):
        """「取消吃药的 / 给妈妈的 / 八点那个」: by its words, else by who it is for or its time."""
        hits = [m for m in pend if kw in m['text']]
        if hits:
            return hits
        hits = [m for m in pend if (m.get('who') and m['who'] in kw) or m['text'] in kw]
        clock = re.search(r'(\d{1,2})(?:[:：点](\d{2})?)', kw)
        if hits or not clock:
            return hits
        tz, h, mi = _local_tz(), int(clock.group(1)), clock.group(2)
        at = [(m, dt.datetime.fromtimestamp(m['due'], tz)) for m in pend]
        at = [(m, d.hour) for m, d in at if mi is None or d.minute == int(mi)]
        return [m for m, x in at if x == h] or [m for m, x in at if h < 12 and x == h + 12]   # 「9点」：先当上午，没有再当晚上

    async def post_message_tool(request):
        """小麦 (voice bridge): send a message to the phones, read unread ones (no extra read-out), reminders."""
        internal(request)
        body = await body_of(request)
        act = body.get('action')
        try:
            if act == 'send':
                raw_t = body.get('text')
                if raw_t is not None and not isinstance(raw_t, str):
                    raise ValueError('留言内容需为文字')
                item = await _io(inbox.add, raw_t or '', 'screen', _who_of(body.get('from')))
                _forget_state()
                return web.json_response({'ok': True, 'text': '好的，已经留言到手机上了'})
            if act == 'read':
                unread = inbox.unread()
                if not unread:   # 「刚才那条说的什么」: it was marked as read on the screen
                    last = next((m for m in inbox.recent(MAX_MSGS) if m.get('source') == 'phone' and not m.get('due')
                                 and time.time() - m['at'] < 3 * 86400), None)
                    said = (last.get('transcript') if last.get('kind') == 'voice' else last['text']) if last else ''
                    return web.json_response({'ok': True, 'text': '没有新留言' + (
                        f'。最近一条是{last.get("who") or "手机"}发的（{_when_txt(last["at"])}，已经看过）：{said}' if said else '')})
                parts = []
                for m in unread[:5]:
                    who = m.get('who') or ('提醒' if m.get('due') else '手机')
                    if m.get('kind') == 'voice':
                        body_t = m.get('transcript') or f'一段 {int(round(m.get("duration") or 0))} 秒的语音，内容还没转出来，可以在屏幕上点播放'
                    else:
                        body_t = m['text']
                    parts.append(f'{who}（{_when_txt(m["at"] if not m.get("due") else m["due"])}）：{body_t}')
                    if m.get('kind') != 'voice':   # voice ones stay unread until someone plays them
                        with contextlib.suppress(OSError):
                            await _io(inbox.ack, m['id'])
                _forget_state()
                more = f'；还有 {len(unread) - 5} 条在屏幕上' if len(unread) > 5 else ''
                return web.json_response({'ok': True, 'text': f'有 {len(unread)} 条新留言：' + '；'.join(parts) + more})
            if act == 'remind':
                raw_t = body.get('text')
                if raw_t is not None and not isinstance(raw_t, str):
                    raise ValueError('提醒内容需为文字')
                due = remind_due(
                    body.get('at'), body.get('day'), body.get('time'), body.get('in_minutes'),
                    repeat=bool(parse_repeat(body.get('repeat'), body.get('weekdays'))[0]),
                )
                if due is None:
                    return web.json_response({'ok': False, 'text': '这个时间不行：要说清楚几点，要是将来的、一年以内的'})
                rp = None if body.get('in_minutes') is not None else body.get('repeat')
                item = await _io(inbox.add, raw_t or '', 'screen', _who_of(body.get('who')), '', due,
                                 rp if isinstance(rp, str) else None, body.get('weekdays'),
                                 body.get('in_minutes') is None)   # by clock time, not 「N 分钟后」
                _forget_state()
                who = item.get('who')
                return web.json_response({'ok': True, 'text': ('这个提醒本来就有：' if item.get('existing') else '好的，')
                                          + _when_txt(item['due'], item) + (f'提醒{who}' if who else '提醒') + f'：{item["text"]}'})
            if act == 'reminders':
                pend = inbox.pending()
                if not pend:
                    return web.json_response({'ok': True, 'text': '现在没有待提醒的事'})
                return web.json_response({'ok': True, 'text': '；'.join(_pend_txt(m) for m in pend[:8]) + (f'；一共 {len(pend)} 条' if len(pend) > 8 else '')})
            if act == 'cancel':
                kw = ' '.join(str(body.get('keyword') or '').split())
                pend = inbox.pending()
                if not pend:
                    return web.json_response({'ok': False, 'text': '现在没有待提醒的事'})
                every = kw in ('全部', '所有', '都', '全部提醒', '所有提醒')
                hits = _pend_hits(pend, kw) if kw and not every else pend if (every or len(pend) == 1) else []
                if not hits or (len(hits) > 1 and not every):
                    ask = f'没有找到「{kw}」。现在有：' if kw and not hits else '要取消哪一个？'
                    return web.json_response({'ok': False, 'text': ask + '；'.join(_pend_txt(m) for m in (hits or pend)[:8])})
                for m in hits:
                    await _io(inbox.cancel_reminder, m['id'])
                _forget_state()
                return web.json_response({'ok': True, 'text': f'已取消全部 {len(hits)} 条提醒' if every and len(hits) > 1
                                          else f'已取消提醒：{_pend_txt(hits[0])}'})
        except OverflowError as exc:
            return web.json_response({'ok': False, 'text': str(exc)})
        except ValueError as exc:
            return web.json_response({'ok': False, 'text': str(exc)})
        except OSError:
            return web.json_response({'ok': False, 'text': '留言保存失败，请稍后再试'})
        raise web.HTTPBadRequest()

    # ---- 2026-11-13: family countdowns / birthdays / anniversaries / count-up routes ----
    cd_memo = {}
    cd_conv_memo = {}

    def _cd_spoken_desc(e: dict) -> str:
        t = f'「{e["title"]}」'
        extra = f'（{e["anniv_label"]}）' if e.get('anniv_label') else ''
        day_s = _cd_day_text(e['target_date'], '' if e['kind'] == 'countup' else e['weekday'])
        if e['kind'] == 'countup':
            return f'{t}（{day_s}开始）已累计 {e["days"]} 天' if e['days'] >= 0 else f'{t}（{day_s}开始）还有 {-e["days"]} 天开始'
        when_s = f'{e["rule_label"]}，下一次 {day_s}' if e['kind'].startswith('yearly_') else day_s
        if e['days'] == 0:
            return f'{t}{extra}就是今天（{day_s}）'
        if e['days'] > 0:
            return f'{t}{extra}（{when_s}）还有 {e["days"]} 天'
        return f'{t}（{day_s}）已过去 {-e["days"]} 天'

    def _parse_voice_solar(raw_date, today: dt.date, prefer_past: bool = False):
        s = str(raw_date or '').strip().replace(' ', '')
        if not s:
            return None
        rel_fixed = {'今天': 0, '今日': 0, '明天': 1, '明日': 1, '后天': 2, '大后天': 3, '昨天': -1, '前天': -2}
        if s in rel_fixed:
            return today + dt.timedelta(days=rel_fixed[s])
        m_rel_after = re.fullmatch(r'(?:过)?(\d+|[一二两三四五六七八九十百]+)[天日]后', s)
        if m_rel_after:
            n = _parse_cn_num(m_rel_after.group(1))
            if n is not None and 0 <= n <= 36500:
                return today + dt.timedelta(days=n)
        m_rel_before = re.fullmatch(r'(\d+|[一二两三四五六七八九十百]+)[天日]前', s)
        if m_rel_before:
            n = _parse_cn_num(m_rel_before.group(1))
            if n is not None and 0 <= n <= 36500:
                return today - dt.timedelta(days=n)
        m_wk = re.fullmatch(r'(下周|下星期|本周|这周|这星期)([一二三四五六日天])', s)
        if m_wk:
            wk_idx = {'一': 0, '二': 1, '三': 2, '四': 3, '五': 4, '六': 5, '日': 6, '天': 6}[m_wk.group(2)]
            base = today - dt.timedelta(days=today.weekday())
            if m_wk.group(1).startswith('下'):
                base += dt.timedelta(days=7)
            return base + dt.timedelta(days=wk_idx)
        m_mon = re.fullmatch(r'(下下个?月|下个?月|这个?月|本月)?(\d{1,2}|[一二三四五六七八九十廿卅]{1,3})[日号]', s)
        if m_mon:   # 「下个月 3 号」「28 号」（过了就是下个月）
            dd, w = _parse_cn_num(m_mon.group(2)), m_mon.group(1) or ''
            k = 2 if w.startswith('下下') else 1 if w.startswith('下') else 0
            for add in ((k,) if w else (0, 1, 2) if not prefer_past else (0, -1, -2)):
                y_m, m_m = divmod(today.year * 12 + today.month - 1 + add, 12)
                if dd and dd <= _pycal.monthrange(y_m, m_m + 1)[1]:
                    cand = dt.date(y_m, m_m + 1, dd)
                    if w or (cand <= today if prefer_past else cand >= today):
                        return cand
            return None
        m_full = re.search(r'(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})', s)
        if m_full:
            try:
                d_full = dt.date(int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3)))
                return d_full if 1920 <= d_full.year <= 2099 else None
            except ValueError:
                return None
        yr_prefix = None
        rest = s
        if rest.startswith('明年'):
            yr_prefix, rest = today.year + 1, rest[2:]
        elif rest.startswith('后年'):
            yr_prefix, rest = today.year + 2, rest[2:]
        elif rest.startswith('今年'):
            yr_prefix, rest = today.year, rest[2:]
        elif rest.startswith('去年'):
            yr_prefix, rest = today.year - 1, rest[2:]
        m_md = re.fullmatch(r'(\d{1,2})[-/.月](\d{1,2})[日号]?', rest)
        if m_md:
            mm, dd = int(m_md.group(1)), int(m_md.group(2))
        else:
            mm = dd = None
            if '月' in rest:
                mp, dp = rest.split('月', 1)
                mm = _parse_cn_num(mp)
                dd = _parse_cn_num(dp.rstrip('日号'))
        if mm and dd and 1 <= mm <= 12 and 1 <= dd <= 31:
            try:
                if yr_prefix is not None:
                    return _solar_in_year(yr_prefix, mm, dd)
                cand = _solar_in_year(today.year, mm, dd)
                if prefer_past:
                    if cand > today:
                        cand = _solar_in_year(today.year - 1, mm, dd)
                elif cand < today:
                    cand = _solar_in_year(today.year + 1, mm, dd)
                return cand
            except ValueError:
                return None
        return None

    async def get_countdowns(request):
        today = dt.datetime.now(_local_tz()).date()
        countdowns.sync_disk()
        return _memo_resp(request, cd_memo, (today.isoformat(), countdowns.version, inbox.family),
                          lambda: {'ok': True, 'today': today.isoformat(), 'family': list(inbox.family),
                                   'seq': countdowns.version, 'items': countdowns.list_enriched(today)}, 4)

    async def get_countdown_convert(request):
        raw_cal = (request.query.get('cal') or request.query.get('calendar') or '').strip().lower()
        cal = 'lunar' if raw_cal == 'lunar' else 'solar'
        today = dt.datetime.now(_local_tz()).date()
        raw_y = request.query.get('y') if 'y' in request.query else request.query.get('year')
        raw_m = request.query.get('m') if 'm' in request.query else request.query.get('month')
        raw_d = request.query.get('d') if 'd' in request.query else request.query.get('day')
        default_y, default_m, default_d = today.year, today.month, today.day
        if cal == 'lunar' and Solar is not None and hasattr(Solar, 'fromYmd'):
            with contextlib.suppress(Exception):
                lu_today = Solar.fromYmd(today.year, today.month, today.day).getLunar()
                default_y = lu_today.getYear()
                if not raw_m:
                    default_m = abs(lu_today.getMonth())
                if not raw_d:
                    default_d = lu_today.getDay()
        try:
            y = int(raw_y) if raw_y not in (None, '') else default_y
            m = int(raw_m) if raw_m not in (None, '') else default_m
            d = int(raw_d) if raw_d not in (None, '') else default_d
        except (TypeError, ValueError, OverflowError):
            return web.json_response({'ok': False, 'error': '日期参数无效'}, status=400)
        raw_lp = request.query.get('leap') if 'leap' in request.query else request.query.get('lunar_leap')
        raw_yr = request.query.get('yearly')
        raw_rep = (request.query.get('repeat') or '').strip().lower()
        lp = str(raw_lp or '').strip().lower() in ('1', 'true', 'yes')
        yr = str(raw_yr or '').strip().lower() in ('1', 'true', 'yes') or raw_rep in ('1', 'true', 'yearly')
        try:
            conv_key = (cal, y, m, d, lp, yr, today.isoformat())
            if Solar is _ORIG_SOLAR and conv_key in cd_conv_memo:
                return _memo_resp(request, cd_conv_memo, conv_key, lambda: None, 32)
            res = convert_calendar_preview(cal, y, m, d, lp, today, yearly_rule=yr)
        except (TypeError, ValueError) as exc:
            return web.json_response({'ok': False, 'error': str(exc) or '日期参数无效'}, status=400)
        if Solar is _ORIG_SOLAR:
            return _memo_resp(request, cd_conv_memo, conv_key, lambda: res, 32)
        return web.json_response(res)

    async def post_countdown(request):
        if not _plg_on('countdown'):
            return _plg_off_resp('家庭倒数日插件已关闭')
        body = await body_of(request)
        try:
            item = await _io(countdowns.upsert, body)
        except LookupError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=404)
        except (ValueError, OverflowError) as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': True, 'item': item, 'seq': countdowns.version})

    async def post_countdown_pin(request):
        if not _plg_on('countdown'):
            return _plg_off_resp('家庭倒数日插件已关闭')
        body = await body_of(request)
        try:
            item = await _io(countdowns.set_pin, body.get('id'), body.get('pinned'))
        except LookupError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': True, 'item': item, 'seq': countdowns.version})

    async def post_countdown_delete(request):
        if not _plg_on('countdown'):
            return _plg_off_resp('家庭倒数日插件已关闭')
        body = await body_of(request)
        if body.get('clear_expired') is True:
            try:
                removed_count = await _io(countdowns.clear_expired, dt.datetime.now(_local_tz()).date())
            except OSError:
                return web.json_response({'ok': False, 'error': '清理失败，请稍后重试'}, status=503)
            _forget_state()
            return web.json_response({'ok': True, 'cleared': removed_count, 'seq': countdowns.version})
        try:
            removed = await _io(countdowns.remove, body.get('id'))
        except LookupError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': True, 'removed': removed, 'seq': countdowns.version})

    async def post_countdown_tool(request):
        """小麦语音桥接：增删查置顶与打开倒数日页面（不含法定节假日，只管家里自己的日子）。"""
        internal(request)
        if not _plg_on('countdown'):
            return _plg_off_resp('家庭倒数日插件已关闭')
        body = await body_of(request)
        act = str(body.get('action') or 'list').strip().lower()
        want_open = bool(body.get('open_ui')) or act in ('open', 'open_ui', 'show')
        today = dt.datetime.now(_local_tz()).date()
        try:
            if act in ('close', 'hide', 'back', 'exit'):
                countdowns.trigger_close_ui()
                _forget_state()
                return web.json_response({'ok': True, 'close_ui': True, 'text': '好的，已关闭倒数日页面回到主页。'})

            if act in ('open', 'open_ui', 'show'):
                countdowns.trigger_open_ui()
                _forget_state()
                top = countdowns.state_summary(today).get('top')
                tail = f'最近一条是{_cd_spoken_desc(top)}。' if top else '目前还没有添加倒数日，可以在屏幕上点击新建。'
                return web.json_response({'ok': True, 'open_ui': True, 'text': f'好的，已在屏幕上打开倒数日页面。{tail}'})

            def _cd_which(ask, kw, hits, items):
                pool = hits or items
                names = '、'.join(f'「{e["title"]}」' + (f'（{_cd_day_text(e["target_date"])}）' if hits else '') for e in pool[:6])
                miss = f'没有找到「{kw}」。' if kw and not hits else ''
                return f'{miss}{ask}？{"相近的有" if hits else "目前有"}：{names}'

            def _cd_brief(e: dict) -> dict:
                return {
                    k: e.get(k)
                    for k in ('id', 'title', 'date', 'target_date', 'days', 'kind', 'pinned', 'who')
                    if e.get(k) not in (None, '')
                }

            if act in ('list', 'query', 'check', 'get'):
                if want_open:
                    countdowns.trigger_open_ui()
                    _forget_state()
                items = countdowns.list_enriched(today)
                kw = ' '.join(str(body.get('keyword') or body.get('title') or '').split())
                if not items:
                    return web.json_response({'ok': True, 'items': [], 'text': '家里目前还没有添加倒数日或纪念日，可以对我说“帮我记个倒数日”'})
                if kw:
                    cat_alias = {'生日': 'birthday', '考试': 'exam', '纪念日': 'anniv', '正数日': 'countup'}
                    hits = [e for e in items if kw in e['title'] or (e['who'] and kw in e['who'])
                            or (cat_alias.get(kw) and (e['category'] == cat_alias[kw] or e['kind'] == cat_alias[kw]))] or _cd_find(items, kw)
                    if hits:
                        return web.json_response({'ok': True, 'items': [_cd_brief(e) for e in hits[:12]], 'text': '；'.join(_cd_spoken_desc(e) for e in hits[:5])})
                    names = '、'.join(f'「{e["title"]}」' for e in items[:5])
                    return web.json_response({'ok': True, 'items': [_cd_brief(e) for e in items[:12]], 'text': f'家里还没有记「{kw}」；目前记着的有：{names}'})
                active = [e for e in items if e['kind'] == 'countup' or e['days'] >= 0] or items
                desc = '；'.join(_cd_spoken_desc(e) for e in active[:5])
                more = f'；一共 {len(items)} 条，可以在屏幕倒数日页面查看全部' if len(items) > 5 else ''
                return web.json_response({'ok': True, 'items': [_cd_brief(e) for e in active[:12]], 'text': f'家里记着的日子：{desc}{more}'})

            if act in ('add', 'create', 'set', 'update', 'edit', 'modify'):
                existing_items = countdowns.list_enriched(today)
                cid_in = str(body.get('id') or '').strip()
                title_raw = ' '.join(str(body.get('title') or '').split())
                kw_match = ' '.join(str(body.get('keyword') or '').split())
                matched_existing = None
                if cid_in:
                    matched_existing = next((e for e in existing_items if e['id'] == cid_in), None)
                    if matched_existing is None:
                        return web.json_response({'ok': False, 'text': f'未找到 ID 为 {cid_in} 的倒数日'})
                title = title_raw or (matched_existing['title'] if matched_existing is not None else kw_match)
                if not title:
                    return web.json_response({'ok': False, 'text': '要记什么日子呢？请告诉我名称和日期'})
                if matched_existing is None:
                    matched_existing = next((e for e in existing_items if e['title'] == title), None)
                if matched_existing is None and act in ('update', 'edit', 'modify'):
                    probe_kw = kw_match or title
                    sub_hits = _cd_find(existing_items, probe_kw)
                    if len(sub_hits) == 1:
                        matched_existing = sub_hits[0]
                        if not title_raw or title_raw == probe_kw:
                            title = matched_existing['title']
                    elif len(sub_hits) > 1:
                        names = '、'.join(f"「{e['title']}」" for e in sub_hits[:4])
                        return web.json_response({'ok': False, 'text': f'找到多个相近的倒数日：{names}，请说清楚要改哪一个'})
                raw_kind = str(body.get('kind') or '').strip().lower()
                cal_hint = str(body.get('calendar') or '').strip().lower()
                lunar_txt = str(body.get('lunar_date') or body.get('lunar') or '').strip()
                date_str_raw = str(body.get('date') or '').strip()
                if not lunar_txt and date_str_raw and re.search(r'(?:农历|阴历|旧历|正月|冬月|腊月|闰.{1,2}月|[初廿卅])', date_str_raw):
                    lunar_txt = date_str_raw
                lm, ld, lp = body.get('lunar_month'), body.get('lunar_day'), bool(body.get('lunar_leap'))
                if isinstance(lm, str) and lm.strip().startswith('闰'):
                    lp = True
                    lm = lm.strip()[1:].strip()
                is_lunar = (
                    raw_kind == 'yearly_lunar'
                    or cal_hint == 'lunar'
                    or bool(lunar_txt)
                    or (lm is not None and ld is not None)
                    or bool(re.search(r'(?:农历|阴历|旧历)', title))
                )
                cat_guess = _infer_cd_cat(title, raw_kind or (matched_existing['kind'] if matched_existing else 'once'))
                if not raw_kind or raw_kind not in CD_KINDS:
                    if is_lunar:
                        raw_kind = 'yearly_lunar'
                    elif matched_existing is not None and body.get('repeat') is None and cal_hint != 'solar':
                        raw_kind = matched_existing['kind']
                    elif body.get('repeat') or (cat_guess in ('birthday', 'anniv') and not re.search(r'\d{4}', str(body.get('date') or ''))):
                        raw_kind = 'yearly_solar'
                    else:
                        raw_kind = 'once'
                payload = {
                    'title': title,
                    'kind': raw_kind,
                    'category': body.get('category') or (matched_existing['category'] if matched_existing else cat_guess),
                    'who': _who_of(body.get('who')) or str(body.get('who') or '').strip()[:8] or (matched_existing['who'] if matched_existing else ''),
                    'pinned': bool(body['pinned']) if 'pinned' in body and body['pinned'] is not None else (matched_existing['pinned'] if matched_existing else False),
                    'start_year': body.get('start_year') if body.get('start_year') is not None else (matched_existing['start_year'] if matched_existing else None),
                }
                if matched_existing is not None:
                    payload['id'] = matched_existing['id']
                def _cd_int(val, is_lunar_month=False):
                    if isinstance(val, bool):
                        raise ValueError('没听清具体月日数字，请再说一遍')
                    if type(val) is int:
                        return val
                    if isinstance(val, float):
                        if math.isfinite(val) and val.is_integer():
                            return int(val)
                        raise ValueError('没听清具体月日数字，请再说一遍')
                    s_v = str(val or '').strip().rstrip('月日号')
                    if is_lunar_month and s_v in ('正', '元'):
                        return 1
                    if is_lunar_month and s_v == '冬':
                        return 11
                    if is_lunar_month and s_v == '腊':
                        return 12
                    n_v = _parse_cn_num(s_v)
                    if n_v is not None:
                        return n_v
                    raise ValueError('没听清具体月日数字，请再说一遍')

                if raw_kind == 'yearly_lunar':
                    if lm is None or ld is None:
                        if not (lunar_txt or date_str_raw) and matched_existing is not None and matched_existing.get('kind') == 'yearly_lunar':
                            lm, ld = matched_existing.get('lunar_month'), matched_existing.get('lunar_day')
                            if 'lunar_leap' not in body:
                                lp = bool(matched_existing.get('lunar_leap'))
                        else:
                            lm, ld, lp = parse_lunar_spec(lunar_txt or body.get('date') or '')
                    payload.update(lunar_month=_cd_int(lm, is_lunar_month=True), lunar_day=_cd_int(ld), lunar_leap=bool(lp))
                elif raw_kind == 'yearly_solar':
                    m_v, d_v = body.get('month'), body.get('day')
                    if (m_v is None or d_v is None) and not date_str_raw and matched_existing is not None and matched_existing.get('kind') == 'yearly_solar':
                        m_v, d_v = matched_existing.get('month'), matched_existing.get('day')
                    if m_v is None or d_v is None:
                        raw_dt_s = re.sub(r'\s+', '', str(body.get('date') or '').strip())
                        m_yr = re.search(r'(\d{4})', raw_dt_s)
                        rest_s = re.sub(r'^(?:今年|明年|后年|去年|\d{4}[-/.年])', '', raw_dt_s)
                        mm_s = dd_s = None
                        m_md_s = re.fullmatch(r'(\d{1,2})[-/.月](\d{1,2})[日号]?', rest_s)
                        if m_md_s:
                            mm_s, dd_s = int(m_md_s.group(1)), int(m_md_s.group(2))
                        elif '月' in rest_s:
                            mp_s, dp_s = rest_s.split('月', 1)
                            mm_s = _parse_cn_num(mp_s)
                            dd_s = _parse_cn_num(dp_s.rstrip('日号'))
                        if mm_s and dd_s:
                            try:
                                dt.date(2024, mm_s, dd_s)
                                m_v, d_v = mm_s, dd_s
                            except ValueError:
                                m_v = d_v = None
                        if m_v is None or d_v is None:
                            sd = _parse_voice_solar(body.get('date'), today)
                            if sd is None:
                                return web.json_response({'ok': False, 'text': '没听清公历几月几日，请再说一下日期'})
                            m_v, d_v = sd.month, sd.day
                        if m_yr and not payload.get('start_year') and 1920 <= int(m_yr.group(1)) < today.year:
                            payload['start_year'] = int(m_yr.group(1))
                    payload.update(month=_cd_int(m_v), day=_cd_int(d_v))
                else:
                    raw_d = str(body.get('date') or '').strip()
                    if not raw_d and not lunar_txt and matched_existing is not None and matched_existing.get('kind') in ('once', 'countup') and matched_existing.get('date'):
                        sd = dt.date.fromisoformat(matched_existing['date'])
                    elif is_lunar and not re.fullmatch(r'\d{4}-\d{1,2}-\d{1,2}', raw_d):
                        if lm is None or ld is None:
                            lm, ld, lp = parse_lunar_spec(lunar_txt or raw_d)
                        sd, _ = _next_lunar_occ(today, _cd_int(lm, is_lunar_month=True), _cd_int(ld), bool(lp))
                    else:
                        sd = _parse_voice_solar(body.get('date') or ('今天' if raw_kind == 'countup' else ''), today, prefer_past=(raw_kind == 'countup'))
                    if sd is None:
                        return web.json_response({'ok': False, 'text': '没听清具体哪一天，请说清楚年月日'})
                    payload['date'] = sd.isoformat()
                saved = await _io(countdowns.upsert, payload)
                if want_open:
                    countdowns.trigger_open_ui()
                _forget_state()
                pin_s = '，并已置顶到主页' if saved.get('pinned') else ''
                verb = '更新' if matched_existing is not None else '记下'
                return web.json_response({'ok': True, 'item': saved, 'updated': matched_existing is not None, 'text': f'好的，已{verb}{_cd_spoken_desc(saved)}{pin_s}'})

            if act in ('delete', 'remove', 'cancel'):
                items = countdowns.list_enriched(today)
                if body.get('all') is True:
                    removed_list = []
                    for e in items:
                        rem = await _io(countdowns.remove, e['id'])
                        if rem:
                            removed_list.append({'id': rem['id'], 'title': rem['title']})
                    if removed_list:
                        _forget_state()
                    return web.json_response({
                        'ok': True,
                        'deleted': removed_list,
                        'count': len(removed_list),
                        'text': f'已删除全部 {len(removed_list)} 条倒数日' if removed_list else '家里现在没有倒数日记录',
                    })
                if not items:
                    return web.json_response({'ok': False, 'text': '家里现在没有倒数日记录'})
                cid = str(body.get('id') or '').strip()
                kw = ' '.join(str(body.get('keyword') or body.get('title') or '').split())
                if cid:
                    hits = [e for e in items if e['id'] == cid] if re.fullmatch(r'[0-9a-f]{12}', cid) else []
                    if not hits:
                        return web.json_response({
                            'ok': False,
                            'items': [_cd_brief(e) for e in items[:12]],
                            'text': f'未找到 ID 为 {cid} 的倒数日',
                        })
                elif kw:
                    hits = _cd_find(items, kw)
                else:
                    hits = items if len(items) == 1 else []
                if len(hits) != 1:
                    return web.json_response({
                        'ok': False,
                        'items': [_cd_brief(e) for e in (hits or items)[:12]],
                        'text': _cd_which('要删除哪一条倒数日', kw, hits, items),
                    })
                removed = await _io(countdowns.remove, hits[0]['id'])
                _forget_state()
                return web.json_response({
                    'ok': True,
                    'removed': {'id': removed['id'], 'title': removed['title']},
                    'text': f'已删除倒数日「{removed["title"]}」',
                })

            if act in ('pin', 'unpin'):
                items = countdowns.list_enriched(today)
                if not items:
                    return web.json_response({'ok': False, 'text': '家里现在没有倒数日记录'})
                cid = str(body.get('id') or '').strip()
                kw = ' '.join(str(body.get('keyword') or body.get('title') or '').split())
                if cid:
                    hits = [e for e in items if e['id'] == cid] if re.fullmatch(r'[0-9a-f]{12}', cid) else []
                    if not hits:
                        return web.json_response({
                            'ok': False,
                            'items': [_cd_brief(e) for e in items[:12]],
                            'text': f'未找到 ID 为 {cid} 的倒数日',
                        })
                else:
                    if act == 'unpin' and not kw:
                        hits = [e for e in items if e['pinned']]   # there is only ever one
                        if not hits:
                            return web.json_response({'ok': True, 'text': '现在没有置顶的倒数日'})
                    else:
                        hits = _cd_find(items, kw) if kw else (items if len(items) == 1 else [])
                if len(hits) != 1:
                    prompt = '要取消哪一条的主页置顶' if act == 'unpin' else '要把哪一条置顶到主页'
                    return web.json_response({'ok': False, 'items': [_cd_brief(e) for e in (hits or items)[:12]],
                                              'text': _cd_which(prompt, kw, hits, items)})
                want_pin = (act == 'pin') and (body.get('pinned') is not False)
                updated = await _io(countdowns.set_pin, hits[0]['id'], want_pin)
                if want_open:
                    countdowns.trigger_open_ui()
                _forget_state()
                return web.json_response({'ok': True, 'item': updated, 'text': f'已将「{updated["title"]}」{"置顶到屏幕主页" if want_pin else "取消主页置顶"}'})
        except (ValueError, OverflowError, LookupError) as exc:
            return web.json_response({'ok': False, 'text': str(exc)})
        except OSError:
            return web.json_response({'ok': False, 'text': '倒数日保存失败，请稍后再试'})
        return web.json_response({'ok': False, 'text': '不支持的倒数日操作'}, status=400)


    async def _keepalive_304(_req, resp):
        if resp.status == 304:
            resp.headers['Content-Length'] = '0'

    toolbox_reapers = []
    toolbox_inflight_dicts: list[dict] = []

    async def lifecycle(app_):
        app_loop[0] = asyncio.get_running_loop()
        _ckw = ({'connector': aiohttp.TCPConnector(ssl=_get_ssl_ctx(), limit=16, ttl_dns_cache=300, keepalive_timeout=75.0)}
                if aiohttp.ClientSession is _ORIG_CLIENT_SESSION else {})
        app_[SESSION] = aiohttp.ClientSession(trust_env=False, **_ckw)
        desk_timer.restore_on_start()

        def _sweep_stale_home_tmp():
            now_w = time.time()
            for base_d in (eff_state, eff_state / 'voice'):
                if not base_d.is_dir() or base_d.is_symlink():
                    continue
                with contextlib.suppress(OSError):
                    for fp in base_d.iterdir():
                        if not (fp.name.startswith('.') and '.tmp' in fp.name):
                            continue
                        with contextlib.suppress(OSError):
                            st = fp.lstat()
                            if stat.S_ISREG(st.st_mode) and (now_w - st.st_mtime) > 3600.0:
                                fp.unlink(missing_ok=True)

        with contextlib.suppress(Exception):
            app_loop[0].run_in_executor(_IO_POOL, _sweep_stale_home_tmp)
        keepalive_task = None
        if inbox.path == Path('/var/lib/thinksmart-home/messages.json'):
            async def _timer_screen_keepalive():
                prev_phase = desk_timer.phase
                while True:
                    await asyncio.sleep(15.0)
                    cur_phase = desk_timer.phase
                    if cur_phase == 'done' and prev_phase != 'done':
                        _poke_home_display()
                    prev_phase = cur_phase
            keepalive_task = asyncio.create_task(_timer_screen_keepalive())
        remind_task = None
        weather_warm_task = None
        if inbox.path == Path('/var/lib/thinksmart-home/messages.json'):
            async def _reminder_loop():
                while True:
                    with contextlib.suppress(Exception):
                        await _fire_reminders()
                    await asyncio.sleep(10.0)
            remind_task = asyncio.create_task(_reminder_loop())

            # Set before serving requests. Neither the kiosk nor a detail page
            # should trip the five-minute provider cooldown before the warm-up.
            weather.starting = bool(_weather_boot_delay())

            async def _weather_warm_loop():
                await asyncio.sleep(0.4)
                maintenance_at = 0
                while True:
                    if time.monotonic() >= maintenance_at:
                        maintenance_at = time.monotonic() + 600.0
                        with contextlib.suppress(Exception):
                            _retry_transcripts()
                        with contextlib.suppress(Exception):
                            for _reap_fn in toolbox_reapers:
                                _reap_fn()
                            if app_loop[0] is not None:
                                app_loop[0].run_in_executor(_IO_POOL, _sweep_stale_home_tmp)
                    if weather.starting:
                        delay = _weather_boot_delay()
                        if delay:
                            await asyncio.sleep(delay)
                            continue
                        weather.starting = False
                        LOG.info('weather startup ready at uptime %.1fs', time.monotonic())
                    delay = WEATHER_H24_RETRY
                    with contextlib.suppress(Exception):
                        if _ts_plugins is None or _ts_plugins.is_plugin_enabled('weather'):
                            cfg_w = load_config()
                            # Full details for home only. Other tabs get hourly temperatures.
                            await weather.get_detail_with_seq(app_[SESSION], city=cfg_w['city'])
                            checked_at = time.monotonic()
                            await weather.refresh_outlook(app_[SESSION])
                            delay = weather.next_warm_delay(checked_at)
                    await asyncio.sleep(min(delay, max(1.0, maintenance_at - time.monotonic())))
            weather_warm_task = asyncio.create_task(_weather_warm_loop())
        try:
            yield
        finally:
            app_loop[0] = None
            _cancel_focus_amb()
            tasks = (
                [x for x in (keepalive_task, remind_task, weather_warm_task) if x is not None]
                + list(transcribe_tasks)
                + list(bg_tasks)
                + list(desk_timer._alarm_tasks)
                + [t for d in toolbox_inflight_dicts for t in list(d.values())]
            )
            for t in tasks:
                t.cancel()
            if tasks:
                with contextlib.suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.5)
            desk_timer.shutdown()
            clip_player.stop()
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(voice_recorder.cancel(), timeout=1.5)
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(_unduck_home_audio_if_idle(), timeout=1.5)
            _close_accel_fds()
            await _stop_market(app_)
            await app_[SESSION].close()

    app.on_response_prepare.append(_keepalive_304)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get('/', static_file('index.html', 'text/html', {'Content-Security-Policy': csp}))
    app.router.add_get('/apps.json', static_file('apps.json', 'application/json'))
    # Market lives in a separate frame. Settings (including optional credentials) are admin-only.
    market_board = None
    market_board_lock = asyncio.Lock()

    def _init_market_board():
        from thinksmart_market import Board
        return Board(app[SESSION], eff_state, _write_private_json, _local_tz, _om_local_proxy, run_io=_io)

    async def get_board():
        nonlocal market_board
        if market_board is not None:
            return market_board
        async with market_board_lock:
            if market_board is None:
                if 'thinksmart_market' in sys.modules and not (eff_state / 'market.json').exists():
                    market_board = _init_market_board()
                else:
                    market_board = await _io(_init_market_board)
        return market_board

    async def market_evenings():
        """Keep the result of each trading day, so that the market page is not empty on the next morning."""
        await asyncio.sleep(90)
        while True:
            clock = int(time.time()/60 + 480) % 1440      # minutes of the day in China
            enabled_now = _ts_plugins is not None and _plg_on('market')
            if not enabled_now:
                if market_board is not None and (market_board.quotes or market_board.series or market_board.parts):
                    market_board.purge_caches()
            elif not 540 <= clock < 906:      # not from 9:00 to 15:06
                with contextlib.suppress(Exception):
                    await (await get_board()).evening()
            wait = (906 - clock) % 1440 or 1440
            await asyncio.sleep(wait*60 + secrets.randbelow(150))
    market_task = []

    async def _boot_market(_app):
        market_task.append(asyncio.create_task(market_evenings()))

    async def _stop_market(_app):
        tasks = list(market_task)
        market_task.clear()
        for t in tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if market_board is not None:
            with contextlib.suppress(Exception):
                await market_board.close()
    app.on_startup.append(_boot_market)
    app.on_cleanup.append(_stop_market)

    async def market_api(request):
        what = request.path.rpartition('/')[2]
        admin = what in ('settings', 'search')
        if admin:
            internal(request)
        enabled = _ts_plugins is not None and _plg_on('market')
        if not enabled and market_board is not None and (market_board.quotes or market_board.series or market_board.parts):
            market_board.purge_caches()
        if not admin and not enabled:
            return _plg_off_resp('金融行情插件已关闭')
        board = await get_board()
        from thinksmart_market import Conflict, SOURCES
        query = request.query

        def answer(**data):
            raw = json.dumps(dict(ok=True, **data), ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
            hdrs = {'Cache-Control': 'no-store'}
            if len(raw) >= 4096 and accepts_gzip(request.headers.get('Accept-Encoding', '')):
                raw = gzip.compress(raw, compresslevel=5)
                hdrs['Content-Encoding'] = 'gzip'
                hdrs['Vary'] = 'Accept-Encoding'
            return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=hdrs)
        try:
            if what == 'search':
                return answer(**await board.search(query.get('q')))
            if admin:
                did_test = False
                if request.method == 'POST':
                    data = await body_of(request, 8192)
                    if data.get('action') == 'test':
                        if not enabled:
                            raise ValueError('请先启用金融行情')
                        await board.check()
                        did_test = True
                    else:
                        await board.save(data)
                if enabled and not did_test:
                    await board.refresh(patience=1.2)   # the list in the settings shows prices, too
                return answer(enabled=enabled, **board.admin(query.get('brief') == '1'))
            if what == 'watch':
                data = await body_of(request, 1024)
                await board.star(data.get('code'), data.get('on'))
                return answer(rev=board.rev, turn=board.turn, config=board.public(), items=board.items())
            rev, turn = board.rev, board.turn
            if what == 'chart':
                return answer(rev=rev, turn=turn, chart=await board.chart(query.get('code'), query.get('period')))
            # A page that has just been opened shows the last known prices at once and asks again for the new ones.
            quick = query.get('quick') == '1'
            if what == 'overview':
                data = await board.overview(query.get('tab', 'main'), query.get('rank', 'sectors'), .4 if quick else 1.2)
                return answer(rev=rev, turn=turn, sources=SOURCES, config=board.public(), **data)
            if what == 'futures':
                data = await board.futures(query.get('tab', '常看'), .4 if quick else 1.2)
                return answer(rev=rev, turn=turn, sources=SOURCES, config=board.public(), **data)
            wait = (0 if board.quotes else .4) if quick else 1.2
            # Opening a single instrument of the market view should not keep every block of it polling.
            focus = query.get('focus')
            watch = board.public()['watch']
            extra = [focus] if focus and focus not in watch and board.known(focus) else []
            if 'USDCNY' not in watch and any(c in ('XAU', 'XAG') for c in watch + extra) and 'USDCNY' not in extra:
                extra.append('USDCNY')
            codes = watch + extra
            done, states = await asyncio.gather(board.refresh(codes, patience=wait), board.part('states', 60, wait))
            return answer(rev=board.rev, turn=board.turn, config=board.public(), items=board.items(), related=board.items(extra) if extra else [],
                          states=states, sources=SOURCES, pending=not done, next=board.next_look(done, codes))
        except Conflict as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=409)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc) or '无效的行情请求'}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '行情设置写入失败'}, status=500)

    app.router.add_get('/market', static_file('market.html', 'text/html', {'Content-Security-Policy': csp}))
    app.router.add_get('/api/home/market', market_api)
    app.router.add_get('/api/home/market/chart', market_api)
    app.router.add_get('/api/home/market/overview', market_api)
    app.router.add_get('/api/home/market/futures', market_api)
    app.router.add_get('/api/home/market/settings', market_api)
    app.router.add_post('/api/home/market/settings', market_api)
    app.router.add_get('/api/home/market/search', market_api)
    app.router.add_post('/api/home/market/watch', market_api)
    for name in ('study_tools.js', 'muse-family.js', 'muse-room.js', 'photo_frame.js', 'photo_core.js',
                 'study_tools.css', 'photo_frame.css'):
        app.router.add_get('/'+name, static_file(name, 'text/css' if name.endswith('.css') else 'application/javascript'))
    app.router.add_post('/api/home/muse/family', muse_family_api)
    import thinksmart_didi
    thinksmart_didi.register_home(app, STATE, static_file, body_of)
    app.router.add_get('/gallery.js', static_file('gallery.js', 'application/javascript'))   # 2026-12-17 Claude r84: 画报主题
    app.router.add_get('/spectrum.js', static_file('spectrum.js', 'application/javascript'))
    app.router.add_get('/spectrum.css', static_file('spectrum.css', 'text/css'))
    app.router.add_get('/buddy.js', static_file('buddy.js', 'application/javascript'))   # 2026-12-17 Claude r85: 小伙伴主题
    app.router.add_get('/wx/{name}.webp', get_wx_photo)   # 2026-12-18 Claude r89: 画报主题的天气照片
    app.router.add_get('/vista.js', static_file('vista.js', 'application/javascript'))   # 2026-12-23 Claude r116: 窗景主题
    app.router.add_get('/vista.css', static_file('vista.css', 'text/css'))
    app.router.add_get('/vista/{name}', get_vista_asset)
    app.router.add_get('/qrcode.js', get_qrcode_js)
    app.router.add_get('/muse-avatar.jpg', static_file('muse-avatar.jpg', 'image/jpeg'))
    app.router.add_get('/study_data.json', static_file('study_data.json', 'application/json'))
    app.router.add_get('/api/home/state', get_state)
    app.router.add_get('/api/home/config', get_home_config)
    app.router.add_post('/api/home/config', post_home_config)
    app.router.add_get('/api/home/cities/search', get_cities_search)
    app.router.add_get('/api/home/weather', get_weather)
    app.router.add_get('/api/home/weather/detail', get_weather_detail)
    app.router.add_post('/api/home/weather/invalidate', post_weather_invalidate)
    app.router.add_post('/api/home/weather/free-test', post_weather_free_test)
    app.router.add_get('/api/home/calendar', get_calendar)
    app.router.add_get('/api/home/music/lyrics', get_music_lyrics)
    app.router.add_post('/api/home/music', post_music)
    app.router.add_post('/api/home/sleep', post_sleep)
    app.router.add_get('/api/home/sleepmode', sleepmode_api)
    app.router.add_post('/api/home/sleepmode', sleepmode_api)
    app.router.add_post('/api/home/study', post_study)
    app.router.add_post('/api/home/focus', post_focus)
    app.router.add_get('/api/home/timer', timer_api)
    app.router.add_post('/api/home/timer', timer_api)
    app.router.add_get('/api/home/alarms', alarms_api)
    app.router.add_post('/api/home/alarms', alarms_api)
    app.router.add_get('/api/home/muse/status', muse_status_api)
    app.router.add_post('/api/home/muse/room', muse_room_api)
    app.router.add_post('/api/home/muse/send', muse_send_api)
    app.router.add_post('/api/home/muse/replay', muse_replay_api)
    app.router.add_post('/api/home/muse/ptt/start', muse_ptt_start_api)
    app.router.add_post('/api/home/muse/ptt/stop', muse_ptt_stop_api)
    app.router.add_post('/api/home/muse/call/start', muse_call_start_api)
    app.router.add_post('/api/home/muse/call/stop', muse_call_stop_api)
    app.router.add_post('/api/home/muse/call/mute', muse_call_mute_api)
    app.router.add_post('/api/home/muse/call/barge-in', muse_call_barge_in_api)
    app.router.add_post('/api/home/muse/quick-relay', muse_quick_relay_api)
    app.router.add_post('/api/home/muse/scene', muse_scene_api)
    app.router.add_post('/api/home/muse/reconnect', muse_reconnect_api)
    app.router.add_post('/api/home/muse/card/action', muse_card_action_api)
    app.router.add_get('/api/home/muse/preview/{key}', get_muse_preview)
    app.router.add_get('/api/home/inbox', get_inbox)
    app.router.add_post('/api/home/inbox/ack', post_ack)
    app.router.add_get('/api/home/messages', get_messages)
    app.router.add_post('/api/home/messages', post_message)
    app.router.add_post('/api/home/messages/voice', post_message_voice)
    app.router.add_get('/api/home/messages/audio/{id}', get_message_audio)
    app.router.add_post('/api/home/messages/play', post_message_play)
    app.router.add_post('/api/home/messages/ack_phone', post_message_ack_phone)
    app.router.add_post('/api/home/messages/reply', post_screen_reply)
    app.router.add_post('/api/home/messages/family', post_message_family)
    app.router.add_post('/api/home/messages/quick', post_message_quick)
    app.router.add_post('/api/home/messages/cancel', post_message_cancel)
    app.router.add_post('/api/home/messages/recall', post_message_recall)
    app.router.add_post('/api/home/messages/delete', post_message_delete)
    app.router.add_post('/api/home/messages/tool', post_message_tool)
    app.router.add_post('/api/home/voice_reply', post_voice_reply)
    # 2026-11-20 Claude: 重力感应原始读数（x/y/z，1g ≈ 512），读不到回 sensor:false
    accel_inflight = [None]

    def _read_accel_sync():
        acc = _accel_dir()
        if acc is None:
            return None
        now_m = time.monotonic()
        use_ttl = not os.environ.get('HOME_IIO_DIR')
        if use_ttl and _ACCEL_CACHE.get('sample_dir') == acc and _ACCEL_CACHE.get('sample') is not None and (now_m - _ACCEL_CACHE.get('sample_at', 0.0)) < 0.10:
            return _ACCEL_CACHE['sample']
        try:
            if use_ttl:
                with _ACCEL_FD_LOCK:
                    fds = _ACCEL_FDS.get('fds') if _ACCEL_FDS.get('dir') == acc else None
                    if fds is None:
                        _close_accel_fds()
                        flags = os.O_RDONLY | getattr(os, 'O_CLOEXEC', 0)
                        opened = []
                        try:
                            for a in ('x', 'y', 'z'):
                                opened.append(os.open(str(acc / f'in_accel_{a}_raw'), flags))
                        except BaseException:
                            for fd_c in opened:
                                with contextlib.suppress(OSError):
                                    os.close(fd_c)
                            raise
                        fds = tuple(opened)
                        _ACCEL_FDS['dir'] = acc
                        _ACCEL_FDS['fds'] = fds
                    xyz = tuple(int(os.pread(fd, 32, 0).strip()) for fd in fds)
            else:
                xyz = tuple(int((acc / f'in_accel_{a}_raw').read_text().strip()) for a in ('x', 'y', 'z'))
            _ACCEL_CACHE['sample'] = xyz
            _ACCEL_CACHE['sample_dir'] = acc
            _ACCEL_CACHE['sample_at'] = time.monotonic()
            return xyz
        except (OSError, ValueError):
            _close_accel_fds()
            _ACCEL_CACHE['dir'] = None
            _ACCEL_CACHE['checked'] = 0.0
            _ACCEL_CACHE['sample'] = None
            _ACCEL_CACHE['sample_dir'] = None
            return None

    async def get_orient(request):
        acc = _ACCEL_CACHE.get('dir')
        now_m = time.monotonic()
        if (not os.environ.get('HOME_IIO_DIR') and acc is not None
                and _ACCEL_CACHE.get('sample_dir') == acc
                and _ACCEL_CACHE.get('sample') is not None
                and (now_m - _ACCEL_CACHE.get('sample_at', 0.0)) < 0.10):
            xyz = _ACCEL_CACHE['sample']
        elif not os.environ.get('HOME_IIO_DIR'):
            fut = accel_inflight[0]
            if fut is None:
                fut = asyncio.get_running_loop().run_in_executor(_IO_POOL, _read_accel_sync)
                accel_inflight[0] = fut
                try:
                    xyz = await asyncio.shield(fut)
                finally:
                    if accel_inflight[0] is fut:
                        accel_inflight[0] = None
            else:
                xyz = await asyncio.shield(fut)
        else:
            xyz = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _read_accel_sync)
        if xyz is not None:
            x, y, z = xyz
            etag = f'"{(x + 8) >> 4}:{(y + 8) >> 4}:{(z + 8) >> 4}"'
            if etag_matches(request.headers.get('If-None-Match'), etag):
                return web.Response(status=304, headers={'ETag': etag, 'Cache-Control': 'no-store'})
            raw_b = f'{{"ok":true,"sensor":true,"x":{x},"y":{y},"z":{z}}}'.encode('ascii')
            return web.Response(
                body=raw_b,
                content_type='application/json',
                charset='utf-8',
                headers={'ETag': etag, 'Cache-Control': 'no-store'},
            )
        return web.json_response({'ok': True, 'sensor': False})
    app.router.add_get('/api/home/orient', get_orient)
    app.router.add_get('/api/home/countdowns', get_countdowns)
    app.router.add_post('/api/home/countdowns', post_countdown)
    app.router.add_get('/api/home/countdowns/convert', get_countdown_convert)
    app.router.add_post('/api/home/countdowns/pin', post_countdown_pin)
    app.router.add_post('/api/home/countdowns/delete', post_countdown_delete)
    app.router.add_post('/api/home/countdowns/tool', post_countdown_tool)

    # ---------- 学习工具箱：英语快查词典 / 发音代理 / 生词本持久化 ----------
    dict_memo = {}
    dict_inflight: dict[str, asyncio.Future] = {}
    YOUDAO_DICTS_FILTER = '{"count":99,"dicts":[["ec","ce","rel_word","syno","discriminate","phrs","blng_sents_part","typos"]]}'
    tts_memo = {}
    tts_memo_bytes = 0
    tts_inflight: dict[str, asyncio.Future] = {}
    toolbox_inflight_dicts.extend((dict_inflight, tts_inflight))
    toolbox_last_mono = [time.monotonic()]
    toolbox_dirty = [False]
    tts_sem = asyncio.Semaphore(1)
    vocab_path = eff_state / 'vocab_book.json'
    _PROD_VOCAB_PATH = Path('/var/lib/thinksmart-home/vocab_book.json')
    VOCAB_MAX = 300
    vocab_lock = asyncio.Lock()
    vocab_memo = {'items': None, 'sig': None, 'checked_mono': -1e9, 'etag': None, 'body': None}
    vocab_memo_lock = threading.Lock()
    _RE_HTML_TAG = re.compile(r'<[^>]+>')
    _RE_DICT_LATIN40 = re.compile(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ\s'.-]{0,40}")
    _RE_DICT_LATIN34 = re.compile(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ\s'.-]{0,34}")

    def _clean_dict_text(s) -> str:
        raw = str(s or '')
        if '<' in raw:
            raw = _RE_HTML_TAG.sub('', raw)
        if '&' in raw:
            raw = html.unescape(raw)
        return ' '.join(raw.split())

    def _load_vocab_items(force: bool = False) -> list[dict]:
        with vocab_memo_lock:
            now_m = time.monotonic()
            if not force and vocab_path == _PROD_VOCAB_PATH and vocab_memo['items'] is not None and (now_m - vocab_memo['checked_mono']) < 1.5:
                return vocab_memo['items']
            cur_sig = _reg_file_sig(vocab_path)
            vocab_memo['checked_mono'] = now_m
            if vocab_memo['items'] is not None and vocab_memo['sig'] == cur_sig:
                return vocab_memo['items']
            try:
                raw = _stored_json(vocab_path, 262144, list)
                items = [x for x in raw if isinstance(x, dict) and isinstance(x.get('w'), str) and x['w'].strip()][:VOCAB_MAX] if isinstance(raw, list) else []
            except Exception:
                items = []
            vocab_memo['items'] = items
            vocab_memo['sig'] = cur_sig
            vocab_memo['etag'] = None
            vocab_memo['body'] = None
            return items

    def _vocab_fast_cached() -> list[dict] | None:
        if vocab_path != _PROD_VOCAB_PATH:
            return None
        with vocab_memo_lock:
            if vocab_memo['items'] is not None and (time.monotonic() - vocab_memo['checked_mono']) < 1.5:
                return vocab_memo['items']
        return None

    async def _save_vocab_items(items: list[dict]):
        bounded = items[:VOCAB_MAX]
        def _write_and_sig():
            _write_private_json(vocab_path, bounded)
            return _reg_file_sig(vocab_path)
        new_sig = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _write_and_sig)
        with vocab_memo_lock:
            vocab_memo['items'] = bounded
            vocab_memo['sig'] = new_sig
            vocab_memo['checked_mono'] = time.monotonic()
            vocab_memo['etag'] = None
            vocab_memo['body'] = None

    def _dict_http_resp(request, body_b: bytes, etag: str):
        hdrs = {'ETag': etag, 'Cache-Control': 'no-store'}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=body_b, content_type='application/json', charset='utf-8', headers=hdrs)

    async def _read_stream_bounded(resp, limit: int = 524288) -> bytes:
        buf = bytearray()
        async for chunk in resp.content.iter_chunked(32768):
            if not chunk:
                continue
            rem = limit - len(buf)
            if rem <= 0:
                break
            buf.extend(chunk[:rem])
            if len(buf) >= limit:
                break
        return bytes(buf)

    def _consume_fut_exc(fut_obj: asyncio.Future):
        with contextlib.suppress(BaseException):
            if not fut_obj.cancelled():
                fut_obj.exception()

    def _launch_inflight(inflight_map: dict, key, coro):
        task = asyncio.create_task(coro)
        inflight_map[key] = task

        def _cleanup(t, m=inflight_map, k=key):
            _consume_fut_exc(t)
            if m.get(k) is t:
                m.pop(k, None)

        task.add_done_callback(_cleanup)
        return task

    async def get_dict_lookup(request):
        if not _plg_on('dict'):
            return _plg_off_resp('英语词典与生词本插件已关闭')
        toolbox_last_mono[0] = time.monotonic()
        toolbox_dirty[0] = True
        q = ' '.join(str(request.query.get('q') or '').strip().split())[:60]
        if not q:
            return web.json_response({'ok': True, 'q': '', 'entry': None, 'suggest': []})
        ck = q.lower()
        now_m = time.monotonic()
        hit = dict_memo.get(ck)
        if hit and now_m - hit[0] < hit[1]:
            dict_memo[ck] = dict_memo.pop(ck)
            return _dict_http_resp(request, hit[2], hit[3])
        inflight = dict_inflight.get(ck)
        if inflight is not None:
            body_b, etag = await asyncio.shield(inflight)
            return _dict_http_resp(request, body_b, etag)
        sess = request.app[SESSION]
        to = aiohttp.ClientTimeout(total=3.6, sock_connect=2.0)
        headers = {'User-Agent': 'Mozilla/5.0'}

        async def _fetch_sug():
            out = []
            async with sess.get(
                'https://dict.youdao.com/suggest',
                params={'num': '10', 'ver': '3.0', 'doctype': 'json', 'cache': 'false', 'le': 'en', 'q': q},
                headers=headers, timeout=to, allow_redirects=False,
            ) as r_s:
                if r_s.status != 200:
                    raise RuntimeError(f'suggest http {r_s.status}')
                js = json.loads((await _read_stream_bounded(r_s, 524288)).decode('utf-8', 'replace'))
                for it in ((js.get('data') or {}).get('entries') or [])[:10]:
                    if isinstance(it, dict) and it.get('entry'):
                        ew = _clean_dict_text(it['entry'])[:48]
                        em = _clean_dict_text(it.get('explain') or '')[:90]
                        if ew:
                            out.append({'w': ew, 'm': em})
            return out

        async def _fetch_detail():
            ent = None
            tps = []
            api_url = 'https://dict.youdao.com/jsonapi_s?doctype=json&jsonversion=4'
            form = {'q': q, 'le': 'en', 't': '1', 'client': 'web', 'keyfrom': 'webdict', 'dicts': YOUDAO_DICTS_FILTER}
            async with sess.post(api_url, data=form, headers=headers, timeout=to, allow_redirects=False) as r_d:
                if r_d.status != 200:
                    raise RuntimeError(f'detail http {r_d.status}')
                else:
                    jd = json.loads((await _read_stream_bounded(r_d, 524288)).decode('utf-8', 'replace'))
                    ec_top = jd.get('ec') if isinstance(jd.get('ec'), dict) else {}
                    exams = [str(x) for x in (ec_top.get('exam_type') or []) if str(x) in ('初中', '高中', '高考', 'CET4', 'CET6', '考研', '雅思', '托福')][:5]
                    ec = ec_top.get('word') or {}
                    if isinstance(ec, list):
                        ec = ec[0] if ec else {}
                    if not isinstance(ec, dict):
                        ec = {}
                    trs = []
                    for tr in (ec.get('trs') or [])[:8]:
                        if isinstance(tr, dict):
                            pos = _clean_dict_text(tr.get('pos') or '')
                            tran = _clean_dict_text(tr.get('tran') or '')
                            if tran:
                                trs.append({'pos': pos, 'tran': tran})
                    ce_raw = (jd.get('ce') or {}).get('word') if isinstance(jd.get('ce'), dict) else None
                    ce_blocks = ce_raw if isinstance(ce_raw, list) else ([ce_raw] if isinstance(ce_raw, dict) else [])
                    ce_trs = []
                    ce_words = []
                    for w_blk in ce_blocks[:2]:
                        if not isinstance(w_blk, dict):
                            continue
                        for tr in (w_blk.get('trs') or [])[:8]:
                            if not isinstance(tr, dict):
                                continue
                            txt = _clean_dict_text(tr.get('#text') or '')
                            tran = _clean_dict_text(tr.get('#tran') or '')
                            if txt:
                                ce_trs.append({'pos': '汉译英', 'tran': f'{txt}  {tran}'.strip()})
                                if _RE_DICT_LATIN40.fullmatch(txt):
                                    ce_words.append({'w': txt[:42], 'm': tran[:70]})
                    if not trs and ce_trs:
                        trs = ce_trs
                    wfs = []
                    for wf in (ec.get('wfs') or [])[:7]:
                        wfo = wf.get('wf') if isinstance(wf, dict) else None
                        if isinstance(wfo, dict) and wfo.get('name') and wfo.get('value'):
                            wfs.append({'k': _clean_dict_text(wfo['name']), 'v': _clean_dict_text(wfo['value'])})
                    rels = []
                    rel_raw = (jd.get('rel_word') or {}).get('rels') if isinstance(jd.get('rel_word'), dict) else []
                    for rb in (rel_raw or [])[:5]:
                        ro = rb.get('rel') if isinstance(rb, dict) else None
                        if not isinstance(ro, dict):
                            continue
                        rpos = _clean_dict_text(ro.get('pos') or '')
                        for rw in (ro.get('words') or [])[:3]:
                            if isinstance(rw, dict) and rw.get('word'):
                                rw_w = _clean_dict_text(rw['word'])[:40]
                                if rw_w:
                                    rels.append({'pos': rpos, 'w': rw_w, 'm': _clean_dict_text(rw.get('tran') or '')[:70]})
                                if len(rels) >= 8:
                                    break
                        if len(rels) >= 8:
                            break
                    synos = []
                    syno_raw = (jd.get('syno') or {}).get('synos') if isinstance(jd.get('syno'), dict) else []
                    for sb in (syno_raw or [])[:3]:
                        if not isinstance(sb, dict):
                            continue
                        ws = [
                            wc for wc in (_clean_dict_text(w)[:36] for w in (sb.get('ws') or []))
                            if wc and _RE_DICT_LATIN34.fullmatch(wc)
                        ][:5]
                        if ws:
                            synos.append({'pos': _clean_dict_text(sb.get('pos') or ''), 'm': _clean_dict_text(sb.get('tran') or '')[:60], 'ws': ws})
                    discrim = []
                    disc_data = (jd.get('discriminate') or {}).get('data') if isinstance(jd.get('discriminate'), dict) else []
                    if disc_data and isinstance(disc_data[0], dict):
                        for ug in (disc_data[0].get('usages') or [])[:5]:
                            if isinstance(ug, dict) and ug.get('headword') and ug.get('usage'):
                                dw = _clean_dict_text(ug['headword'])[:36]
                                du = _clean_dict_text(ug['usage'])[:120]
                                if dw and du:
                                    discrim.append({'w': dw, 'u': du})
                    phrases = []
                    for ph in (((jd.get('phrs') or {}).get('phrs')) or [])[:6]:
                        if not isinstance(ph, dict):
                            continue
                        p_hw = _clean_dict_text(ph.get('headword') or '')
                        p_tr = ', '.join(pt for pt in (_clean_dict_text(x) for x in (ph.get('translations') or [])) if pt)
                        if p_hw and p_tr:
                            phrases.append({'p': p_hw[:60], 'm': p_tr[:80]})
                    sents = []
                    for sp in (((jd.get('blng_sents_part') or {}).get('sentence-pair')) or [])[:4]:
                        if not isinstance(sp, dict):
                            continue
                        en_s = _clean_dict_text(sp.get('sentence') or '')
                        zh_s = _clean_dict_text(sp.get('sentence-translation') or '')
                        if en_s and zh_s:
                            sents.append({'en': en_s[:170], 'zh': zh_s[:130]})
                    typo_raw = (jd.get('typos') or {}).get('typo') if isinstance(jd.get('typos'), dict) else []
                    for tp_it in (typo_raw or [])[:5]:
                        if isinstance(tp_it, dict) and tp_it.get('word'):
                            tw = _clean_dict_text(tp_it['word'])[:42]
                            if tw:
                                tps.append({'w': tw, 'm': _clean_dict_text(tp_it.get('trans') or '')[:80]})
                    uk = _clean_dict_text(ec.get('ukphone') or '')
                    us = _clean_dict_text(ec.get('usphone') or '')
                    if trs or phrases or sents or ce_words:
                        ent = {
                            'w': (_clean_dict_text(ec.get('return-phrase') or '') or q)[:48],
                            'uk': f'/{uk}/' if uk and not uk.startswith('/') else uk,
                            'us': f'/{us}/' if us and not us.startswith('/') else us,
                            'exams': exams,
                            'trs': trs,
                            'ce_words': ce_words,
                            'wfs': wfs,
                            'rels': rels,
                            'synos': synos,
                            'discrim': discrim,
                            'phrases': phrases,
                            'sents': sents,
                        }
            return ent, tps

        async def _run_lookup():
            sug_res, det_res = await asyncio.gather(_fetch_sug(), _fetch_detail(), return_exceptions=True)
            sug_err = isinstance(sug_res, Exception)
            det_err = isinstance(det_res, Exception)
            suggest = [] if sug_err else sug_res
            entry, typos = (None, []) if det_err else det_res
            # [Claude r108] 释义没取到就是没连上（哪怕联想词取到了）：以前会说「未查到该词」，还把它记 3 分钟
            offline = det_err
            res = {'ok': True, 'q': q, 'entry': entry, 'suggest': suggest, 'typos': typos, 'offline': offline}
            body_b = json.dumps(res, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            etag = _etag_of(body_b)
            ttl = 5.0 if offline else (86400.0 if entry else 180.0)
            if ck in dict_memo:
                dict_memo.pop(ck, None)
            elif len(dict_memo) >= 256:
                dict_memo.pop(next(iter(dict_memo)))
            dict_memo[ck] = (time.monotonic(), ttl, body_b, etag)
            return body_b, etag

        task = _launch_inflight(dict_inflight, ck, _run_lookup())
        body_b, etag = await asyncio.shield(task)
        return _dict_http_resp(request, body_b, etag)

    def _is_valid_mp3(b: bytes) -> bool:
        return len(b) >= 256 and (b[:3] == b'ID3' or (b[0] == 0xFF and (b[1] & 0xE0) == 0xE0))

    async def _mp3_to_wav48(mp3_bytes: bytes) -> bytes:
        """转码为 48kHz 单声道 16-bit 标准 RIFF WAV 并补 180ms 静音尾帧，自动兼容 ADTS AAC 与 MP3，匹配 PipeWire 48kHz 零重采样播放。"""
        proc = None
        if len(mp3_bytes) < 128:
            return b''
        if mp3_bytes[:2] in (b'\xff\xf1', b'\xff\xf9'):
            fmt_args = ('-f', 'aac')
        elif _is_valid_mp3(mp3_bytes):
            fmt_args = ('-f', 'mp3')
        else:
            fmt_args = ()
        try:
            proc = await asyncio.create_subprocess_exec(
                'ffmpeg', '-nostdin', '-v', 'error', '-threads', '1',
                *fmt_args, '-i', 'pipe:0', '-ar', '48000', '-ac', '1', '-f', 's16le', 'pipe:1',
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            pcm, _ = await asyncio.wait_for(proc.communicate(mp3_bytes), timeout=5.0)
            if proc.returncode != 0 or len(pcm) < 1024:
                return b''
            pcm_padded = pcm + (b'\x00' * (48000 * 2 * 180 // 1000))
            data_len = len(pcm_padded)
            hdr = struct.pack('<4sI4s4sIHHIIHH4sI', b'RIFF', 36 + data_len, b'WAVE', b'fmt ', 16, 1, 1, 48000, 96000, 2, 16, b'data', data_len)
            return hdr + pcm_padded
        except Exception:
            if proc and proc.returncode is None:
                with contextlib.suppress(Exception):
                    proc.kill()
                    await proc.wait()
            return b''

    def _audio_range_response(request, data: bytes, ctype: str = 'audio/wav', etag: str = ''):
        total = len(data)
        rng = request.headers.get('Range') or ''
        et = etag or f'"{hashlib.blake2b(data, digest_size=8).hexdigest()}"'
        base_headers = {
            'Accept-Ranges': 'bytes',
            'Cache-Control': 'private, max-age=3600',
            'ETag': et,
        }
        if not rng and etag_matches(request.headers.get('If-None-Match'), et):
            return web.Response(status=304, headers=base_headers)
        m = re.match(r'^bytes=(\d*)-(\d*)$', rng.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else (total - 1)
            else:
                suffix = int(m.group(2))
                start = max(0, total - suffix)
                end = total - 1
            if start >= total or end < start:
                return web.Response(status=416, headers={'Content-Range': f'bytes */{total}'})
            end = min(end, total - 1)
            hdrs = dict(base_headers)
            hdrs['Content-Range'] = f'bytes {start}-{end}/{total}'
            return web.Response(status=206, body=data[start:end + 1], content_type=ctype, headers=hdrs)
        return web.Response(body=data, content_type=ctype, headers=base_headers)

    async def get_dict_tts(request):
        nonlocal tts_memo_bytes
        if not _plg_on('dict'):
            return _plg_off_resp('英语词典与生词本插件已关闭')
        toolbox_last_mono[0] = time.monotonic()
        toolbox_dirty[0] = True
        w = ' '.join(str(request.query.get('word') or '').strip().split())[:220]
        tp_raw = str(request.query.get('type') or '2').strip()
        is_sent = tp_raw == '3' or len(w) > 40 or bool(re.search(r'[,.;:?!"–—…]', w))
        if is_sent:
            if not w or not re.search(r'[A-Za-zÀ-ÿ]', w) or re.search(r'[\x00-\x1f\x7f<>\\`]', w):
                raise web.HTTPBadRequest()
            tk = f's:{w.lower()}'
            yd_params = {'audio': w, 'le': 'eng'}
        else:
            w = w.replace('’', "'").replace('‘', "'")
            tp = '1' if tp_raw == '1' else '2'
            if not w or not re.fullmatch(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ\s'.-]{0,49}", w):
                raise web.HTTPBadRequest()
            tk = f'{tp}:{w.lower()}'
            yd_params = {'audio': w, 'type': tp}
        cached_item = tts_memo.get(tk)
        if cached_item:
            tts_memo[tk] = tts_memo.pop(tk)
            return _audio_range_response(request, cached_item[1], cached_item[0], cached_item[2])

        inflight = tts_inflight.get(tk)
        if inflight is not None:
            item = await asyncio.shield(inflight)
            if not item:
                raise web.HTTPBadGateway()
            return _audio_range_response(request, item[1], item[0], item[2])

        sess = request.app[SESSION]

        async def _run_tts():
            nonlocal tts_memo_bytes
            item = None
            raw_mp3 = b''
            # 1) Youdao dictvoice (read full stream cleanly via iter_chunked)
            try:
                async with sess.get(
                    'https://dict.youdao.com/dictvoice',
                    params=yd_params,
                    headers={'User-Agent': 'Mozilla/5.0'},
                    timeout=aiohttp.ClientTimeout(total=6.0, sock_connect=2.5),
                    allow_redirects=False,
                ) as resp:
                    if resp.status == 200:
                        cand = await _read_stream_bounded(resp, 524288)
                        if _is_valid_mp3(cand):
                            raw_mp3 = cand
            except Exception:
                raw_mp3 = b''
            # 2) Fallback: Baidu TTS (normalize typographic dashes/quotes before calling gettts)
            if not raw_mp3:
                bd_lan = 'uk' if tp_raw == '1' else 'en'
                bd_text = (
                    w.replace('–', ', ')
                     .replace('—', ', ')
                     .replace('’', "'")
                     .replace('‘', "'")
                     .replace('“', '"')
                     .replace('”', '"')
                     .replace('…', '...')
                )
                try:
                    async with sess.get(
                        'https://fanyi.baidu.com/gettts',
                        params={'lan': bd_lan, 'text': bd_text, 'spd': '3', 'source': 'web'},
                        headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://fanyi.baidu.com/'},
                        timeout=aiohttp.ClientTimeout(total=6.0, sock_connect=2.5),
                        allow_redirects=False,
                    ) as resp:
                        if resp.status == 200:
                            cand = await _read_stream_bounded(resp, 524288)
                            if _is_valid_mp3(cand):
                                raw_mp3 = cand
                except Exception:
                    raw_mp3 = b''
            if raw_mp3:
                async with tts_sem:
                    wav = await _mp3_to_wav48(raw_mp3)
                ab = wav if wav else raw_mp3
                act = 'audio/wav' if wav else 'audio/mpeg'
                aet = f'"{hashlib.blake2b(ab, digest_size=8).hexdigest()}"'
                item = (act, ab, aet)
                if tk in tts_memo:
                    tts_memo_bytes -= len(tts_memo.pop(tk)[1])
                tts_memo[tk] = item
                tts_memo_bytes += len(ab)
                while len(tts_memo) > 32 or (tts_memo_bytes > 6 * 1024 * 1024 and len(tts_memo) > 1):
                    _, ev, _ = tts_memo.pop(next(iter(tts_memo)))
                    tts_memo_bytes -= len(ev)
            return item

        task = _launch_inflight(tts_inflight, tk, _run_tts())
        item = await asyncio.shield(task)
        if not item:
            raise web.HTTPBadGateway()
        return _audio_range_response(request, item[1], item[0], item[2])

    # ---------- 学习工具箱：全球主要货币实时汇率（新浪实时直连 + 多源兜底 + 本地持久化） ----------
    FX_TTL = 12 * 3600
    FX_SEED_RATES = {
        'CNY': 1.0, 'USD': 0.1502, 'EUR': 0.1388, 'JPY': 24.11, 'HKD': 1.176,
        'GBP': 0.1158, 'AUD': 0.2267, 'CAD': 0.2143, 'SGD': 0.1944, 'KRW': 198.5,
        'TWD': 4.95, 'THB': 5.09, 'CHF': 0.1276, 'NZD': 0.278, 'MYR': 0.626,
        'MOP': 1.212, 'RUB': 12.43, 'VND': 3946.0, 'PHP': 9.64, 'IDR': 2764.0,
        'INR': 13.97, 'AED': 0.5516, 'SAR': 0.5636, 'BRL': 0.840, 'MXN': 2.941,
        'TRY': 7.64, 'ZAR': 2.608, 'SEK': 1.556, 'NOK': 1.480, 'DKK': 1.037,
        'PLN': 0.616,
    }
    FX_CODES = tuple(FX_SEED_RATES.keys())
    fx_path = eff_state / 'fx_rates.json'
    fx_memo = {'ts': 0.0, 'fail_until': 0.0, 'data': None, 'body': None, 'etag': None}
    fx_lock = asyncio.Lock()

    def _set_fx_memo(payload: dict, ts_val: float | None = None, fail_until: float = 0.0):
        raw_b = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        if ts_val is not None:
            fx_memo['ts'] = ts_val
        fx_memo['fail_until'] = fail_until
        fx_memo['data'] = payload
        fx_memo['body'] = raw_b
        fx_memo['etag'] = _etag_of(raw_b)

    def _fx_http_resp(request, allow_304: bool = True):
        et = fx_memo['etag']
        hdrs = {'ETag': et, 'Cache-Control': 'no-store'}
        if allow_304 and etag_matches(request.headers.get('If-None-Match'), et):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=fx_memo['body'], content_type='application/json', charset='utf-8', headers=hdrs)

    def _load_fx_cache():
        try:
            d = json.loads(_read_regular_bytes(fx_path, 131072, private=True).decode('utf-8'))
            if isinstance(d, dict) and isinstance(d.get('rates'), dict):
                return d
        except Exception:
            pass
        return None

    async def _save_fx_cache(payload: dict):
        await asyncio.get_running_loop().run_in_executor(_IO_POOL, _write_private_json, fx_path, payload)

    def _fx_sane(code: str, v) -> bool:
        seed = FX_SEED_RATES.get(code)
        vf = _finite_float(v)
        return bool(seed and vf is not None and vf > 0 and 0.08 <= (vf / seed) <= 12.0)

    async def _fx_get_bytes(sess, url: str, headers: dict, max_bytes: int, try_proxy: bool = False) -> bytes | None:
        tmo = aiohttp.ClientTimeout(total=2.3, sock_connect=1.5)
        try:
            async with sess.get(url, headers=headers, timeout=tmo, allow_redirects=False) as resp:
                if resp.status == 200:
                    return await _read_stream_bounded(resp, max_bytes)
        except Exception:
            pass
        if try_proxy:
            proxy_url = await _om_local_proxy_async(url)
            if proxy_url:
                try:
                    async with sess.get(url, headers=headers, timeout=tmo, allow_redirects=False, proxy=proxy_url) as resp:
                        if resp.status == 200:
                            return await _read_stream_bounded(resp, max_bytes)
                except Exception:
                    pass
        return None

    async def _fetch_live_fx(sess):
        rates = {}
        sources = []
        quote_time = ''
        non_cny = [c for c in FX_CODES if c != 'CNY']
        # 1) Primary: Sina Finance real-time FX feed (~130ms, intraday ticks)
        try:
            syms = ','.join(f'fx_s{c.lower()}cny' for c in non_cny)
            url = f'https://hq.sinajs.cn/list={syms}'
            raw_b = await _fx_get_bytes(
                sess, url,
                {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn'},
                131072, try_proxy=False,
            )
            if raw_b:
                txt = raw_b.decode('gbk', 'replace')
                for line in txt.splitlines():
                    if 'hq_str_fx_s' not in line or '="' not in line:
                        continue
                    code = line.split('hq_str_fx_s', 1)[1].split('cny=', 1)[0].upper()
                    if code not in FX_SEED_RATES or code == 'CNY':
                        continue
                    val = line.split('="', 1)[1].rstrip('";')
                    if not val:
                        continue
                    parts = val.split(',')
                    px = _finite_float(parts[1]) if len(parts) > 1 else None
                    if px is not None and px > 0 and _fx_sane(code, 1.0 / px):
                        rates[code] = 1.0 / px
                        if parts[0] and ':' in parts[0] and parts[0] > quote_time:
                            quote_time = parts[0][:8]
                if rates:
                    sources.append('新浪财经实时')
        except Exception:
            pass

        # 2) Secondary: open.er-api.com (fill any missing or full fallback; retries via local proxy if direct fails)
        if len(rates) < len(non_cny):
            try:
                raw_b = await _fx_get_bytes(
                    sess, 'https://open.er-api.com/v6/latest/CNY',
                    {'User-Agent': 'Mozilla/5.0'},
                    524288, try_proxy=True,
                )
                if raw_b:
                    jd = json.loads(raw_b.decode('utf-8', 'replace'))
                    rm = jd.get('rates') if isinstance(jd, dict) else None
                    if isinstance(rm, dict) and rm:
                        filled = 0
                        for c in non_cny:
                            if c not in rates and c in rm:
                                v = _finite_float(rm.get(c))
                                if v is not None and _fx_sane(c, v):
                                    rates[c] = v
                                    filled += 1
                        if filled:
                            sources.append('ExchangeRate')
                            if not quote_time:
                                quote_time = str(jd.get('time_last_update_utc') or '')[:22]
            except Exception:
                pass

        # 3) Tertiary: jsDelivr currency-api fallback (retries via local proxy if direct fails)
        if len(rates) < len(non_cny):
            try:
                raw_b = await _fx_get_bytes(
                    sess, 'https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/cny.json',
                    {'User-Agent': 'Mozilla/5.0'},
                    524288, try_proxy=True,
                )
                if raw_b:
                    jd = json.loads(raw_b.decode('utf-8', 'replace'))
                    rm = jd.get('cny') if isinstance(jd, dict) else None
                    if isinstance(rm, dict) and rm:
                        filled = 0
                        for c in non_cny:
                            cl = c.lower()
                            if c not in rates and cl in rm:
                                v = _finite_float(rm.get(cl))
                                if v is not None and _fx_sane(c, v):
                                    rates[c] = v
                                    filled += 1
                        if filled:
                            sources.append('CurrencyAPI')
                            if not quote_time:
                                quote_time = str(jd.get('date') or '')[:16]
            except Exception:
                pass

        return rates, ' + '.join(sources), quote_time

    def _fx_memo_ok(max_age: float) -> bool:
        d = fx_memo['data']
        if not d or not fx_memo['body']:
            return False
        now_m = time.monotonic()
        return now_m < fx_memo['fail_until'] if d.get('offline') else now_m - fx_memo['ts'] < max_age

    async def get_fx_rates(request):
        if not _plg_on('fx'):
            return _plg_off_resp('实时汇率换算插件已关闭')
        force = str(request.query.get('refresh') or '').strip().lower() in ('1', 'true', 'yes')
        max_age = FX_TTL     # 小智问汇率时带 max_age：半小时以内的才算数
        with contextlib.suppress(TypeError, ValueError):
            max_age = max(60, min(FX_TTL, int(request.query.get('max_age') or FX_TTL)))
        if not force and _fx_memo_ok(max_age):
            return _fx_http_resp(request, allow_304=True)

        async with fx_lock:
            now_m = time.monotonic()
            now_ts = int(time.time())
            if not force and _fx_memo_ok(max_age):
                return _fx_http_resp(request, allow_304=True)

            disk = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_fx_cache)
            disk_updated = 0
            if disk:
                _du = _finite_float(disk.get('updated_at'))
                if _du is not None and _du > 0:
                    disk_updated = int(_du)
            if not force and disk and not disk.get('offline'):
                age = now_ts - disk_updated
                if 0 <= age < max_age:
                    _set_fx_memo(disk, ts_val=now_m - age, fail_until=0.0)
                    return _fx_http_resp(request, allow_304=True)

            sess = request.app[SESSION]
            live_rates, src, qtime = await _fetch_live_fx(sess)
            raw_disk_rates = (disk.get('rates') if disk else None) or {}
            disk_rates = {}
            for c in FX_CODES:
                if c == 'CNY':
                    continue
                _dv = _finite_float(raw_disk_rates.get(c))
                if _dv is not None and _dv > 0:
                    disk_rates[c] = _dv

            if len(live_rates) >= 20:
                merged = {'CNY': 1.0}
                for c in FX_CODES:
                    if c == 'CNY':
                        continue
                    v = live_rates.get(c) or disk_rates.get(c) or FX_SEED_RATES[c]
                    merged[c] = round(float(v), 8)
                payload = {
                    'ok': True,
                    'base': 'CNY',
                    'rates': merged,
                    'source': src or '新浪财经实时',
                    'quote_time': qtime or time.strftime('%H:%M:%S'),
                    'updated_at': now_ts,
                    'offline': False,
                }
                _set_fx_memo(payload, ts_val=now_m, fail_until=0.0)
                with contextlib.suppress(Exception):
                    await _save_fx_cache(payload)
                return _fx_http_resp(request, allow_304=not force)

            # Offline fallback: prefer saved disk cache, else seed rates (brief negative cache avoids 7s stalls)
            fallback_rates = {'CNY': 1.0}
            for c in FX_CODES:
                if c == 'CNY':
                    continue
                fallback_rates[c] = round(float(live_rates.get(c) or disk_rates.get(c) or FX_SEED_RATES[c]), 8)
            # 2026-12-23 Claude r108：从来没联上过网时用的是程序里写死的参考价，不能写成「刚刚更新」
            has_disk = bool(disk and disk_rates)
            payload = {
                'ok': True,
                'base': 'CNY',
                'rates': fallback_rates,
                'source': f"{disk.get('source') or '上次汇率'}（离线缓存）" if has_disk else '内置参考汇率（离线）',
                'quote_time': (disk.get('quote_time') if has_disk else '') or '离线参考',
                'updated_at': disk_updated if has_disk else 0,
                'offline': True,
                'builtin': not has_disk,
            }
            _set_fx_memo(payload, ts_val=None, fail_until=now_m + 20.0)
            return _fx_http_resp(request, allow_304=not force)

    async def vocab_api(request):
        if request.method == 'GET':
            items = _vocab_fast_cached()
            if items is None:
                items = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_vocab_items)
            with vocab_memo_lock:
                if vocab_memo['body'] is None:
                    raw_b = json.dumps({'ok': True, 'items': items}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                    vocab_memo['body'] = raw_b
                    vocab_memo['etag'] = f'"{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
                et, body_b = vocab_memo['etag'], vocab_memo['body']
            hdrs = {'ETag': et, 'Cache-Control': 'no-store'}
            if etag_matches(request.headers.get('If-None-Match'), et):
                return web.Response(status=304, headers=hdrs)
            return web.Response(body=body_b, content_type='application/json', charset='utf-8', headers=hdrs)
        if not _plg_on('dict'):
            return _plg_off_resp('英语词典与生词本插件已关闭')
        body = await body_of(request)
        act = str(body.get('action') or 'toggle').strip()
        if act not in ('toggle', 'add', 'remove', 'clear'):
            return web.json_response({'ok': False, 'error': '不支持的操作'}, status=400)
        raw_w = body.get('w')
        if act != 'clear' and not isinstance(raw_w, str):
            return web.json_response({'ok': False, 'error': '缺少单词'}, status=400)
        w = raw_w.strip()[:48] if isinstance(raw_w, str) else ''
        async with vocab_lock:
            items = list(await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_vocab_items, True))
            if act == 'clear':
                await _save_vocab_items([])
                return web.json_response({'ok': True, 'items': []})
            if not w:
                return web.json_response({'ok': False, 'error': '缺少单词'}, status=400)
            wl = w.lower()
            existed = any(str(x.get('w') or '').lower() == wl for x in items)
            if act == 'remove' or (act == 'toggle' and existed):
                items = [x for x in items if str(x.get('w') or '').lower() != wl]
                saved = False
            else:
                items = [x for x in items if str(x.get('w') or '').lower() != wl]
                items.insert(0, {
                    'w': w,
                    'ph': str(body.get('ph') or '')[:40],
                    'm': str(body.get('m') or '')[:120],
                    'at': int(time.time()),
                })
                saved = True
            dropped = str(items[VOCAB_MAX].get('w') or '') if len(items) > VOCAB_MAX else ''   # 满了，最早收的那个让位
            await _save_vocab_items(items)
            return web.json_response({'ok': True, 'saved': saved, 'items': items[:VOCAB_MAX], **({'dropped': dropped} if dropped else {})})

    # ---------- 学习工具箱：48 国际音标本地真人录音（转 48kHz WAV 内存缓存，零联网零卡顿） ----------
    ipa_wav_memo: dict[int, tuple[str, bytes, str]] = {}
    ipa_inflight: dict[int, asyncio.Future] = {}
    toolbox_inflight_dicts.append(ipa_inflight)

    async def get_dict_ipa(request):
        if not _plg_on('dict'):
            return _plg_off_resp('英语词典与生词本插件已关闭')
        toolbox_last_mono[0] = time.monotonic()
        toolbox_dirty[0] = True
        raw_id = str(request.match_info.get('id') or '').strip().lower()
        m_id = re.fullmatch(r'(?:ipa_)?0*([1-9]|[1-3][0-9]|4[0-8])(?:\.mp3|\.wav)?', raw_id)
        if not m_id:
            raise web.HTTPBadRequest()
        idx = int(m_id.group(1))
        cached = ipa_wav_memo.get(idx)
        if cached:
            ipa_wav_memo[idx] = ipa_wav_memo.pop(idx)
            return _audio_range_response(request, cached[1], cached[0], cached[2])
        inflight = ipa_inflight.get(idx)
        if inflight is not None:
            item = await asyncio.shield(inflight)
            if not item:
                raise web.HTTPNotFound()
            return _audio_range_response(request, item[1], item[0], item[2])
        mp3_file = SHARE / 'ipa' / f'ipa_{idx:02d}.mp3'
        if not mp3_file.is_file():
            raise web.HTTPNotFound()
        loop = asyncio.get_running_loop()

        async def _run_ipa():
            raw_mp3 = await loop.run_in_executor(_IO_POOL, lambda: _read_regular_bytes(mp3_file, 2097152, private=False))
            async with tts_sem:
                wav = await _mp3_to_wav48(raw_mp3)
            ab = wav if wav else raw_mp3
            act = 'audio/wav' if wav else 'audio/mpeg'
            aet = f'"{hashlib.blake2b(ab, digest_size=8).hexdigest()}"'
            item = (act, ab, aet)
            if idx in ipa_wav_memo:
                ipa_wav_memo.pop(idx, None)
            ipa_wav_memo[idx] = item
            while len(ipa_wav_memo) > 24:
                ipa_wav_memo.pop(next(iter(ipa_wav_memo)))
            return item

        task = _launch_inflight(ipa_inflight, idx, _run_ipa())
        item = await asyncio.shield(task)
        if not item:
            raise web.HTTPNotFound()
        return _audio_range_response(request, item[1], item[0], item[2])

    def _reap_toolbox_caches():
        nonlocal tts_memo_bytes
        if not toolbox_dirty[0]:
            return
        if (time.monotonic() - toolbox_last_mono[0]) < 1800.0:
            return
        if clip_player.is_playing or voice_recorder.is_recording:
            return
        toolbox_dirty[0] = False
        now_m = time.monotonic()
        tts_memo.clear()
        tts_memo_bytes = 0
        ipa_wav_memo.clear()
        cd_conv_memo.clear()
        for dk in [k for k, v in list(dict_memo.items()) if not (v and (now_m - v[0]) < v[1])]:
            dict_memo.pop(dk, None)
        _trim_idle_heap()

    toolbox_reapers.append(_reap_toolbox_caches)

    # ---------- 学习工具箱：双孩全屏大字课程表持久化 ----------
    sched_path = eff_state / 'kid_schedules.json'
    _PROD_SCHED_PATH = Path('/var/lib/thinksmart-home/kid_schedules.json')
    sched_lock = asyncio.Lock()
    sched_memo = {'data': None, 'sig': None, 'checked_mono': -1e9, 'etag': None, 'body': None, 'day': None}
    sched_ver_box = {'ver': 1}

    def _default_schedules() -> dict:
        return {
            'version': 2,
            'kids': [
                {
                    'id': 'kid1',
                    'name': '大宝',
                    'periods': 7,
                    'am_periods': 4,
                    'has_sat': False,
                    'grid': {
                        '1': ['语文', '数学', '英语', '物理', '历史', '体育', '自习'],
                        '2': ['数学', '英语', '语文', '道法', '地理', '美术', '阅读'],
                        '3': ['英语', '语文', '数学', '物理', '生物', '体育', '信息'],
                        '4': ['语文', '数学', '英语', '历史', '音乐', '地理', '自习'],
                        '5': ['数学', '英语', '语文', '物理', '体育', '班会', '阅读'],
                        '6': ['', '', '', '', '', '', ''],
                    },
                },
                {
                    'id': 'kid2',
                    'name': '二宝',
                    'periods': 6,
                    'am_periods': 4,
                    'has_sat': False,
                    'grid': {
                        '1': ['语文', '数学', '英语', '体育', '美术', '阅读', ''],
                        '2': ['数学', '语文', '科学', '音乐', '道法', '写字', ''],
                        '3': ['英语', '数学', '语文', '体育', '信息', '阅读', ''],
                        '4': ['语文', '英语', '数学', '科学', '美术', '手工', ''],
                        '5': ['数学', '语文', '英语', '体育', '音乐', '班会', ''],
                        '6': ['', '', '', '', '', '', ''],
                    },
                },
            ],
        }

    def _norm_kid_obj(raw_k: dict, idx: int) -> dict:
        def_k = _default_schedules()['kids'][idx]
        if not isinstance(raw_k, dict):
            raw_k = def_k  # also pad a missing child's grid to all nine writable periods
        name = str(raw_k.get('name') or def_k['name']).strip()[:12] or def_k['name']
        raw_p = raw_k.get('periods')
        try:
            periods = def_k['periods'] if isinstance(raw_p, bool) or raw_p is None else max(5, min(9, int(raw_p)))
        except (TypeError, ValueError):
            periods = def_k['periods']
        raw_am = raw_k.get('am_periods')
        try:
            am_periods = def_k.get('am_periods', 4) if isinstance(raw_am, bool) or raw_am is None else max(3, min(5, int(raw_am)))
        except (TypeError, ValueError):
            am_periods = 4
        am_periods = min(am_periods, periods - 1)
        has_sat = bool(raw_k.get('has_sat', False))
        raw_grid = raw_k.get('grid') if isinstance(raw_k.get('grid'), dict) else def_k['grid']
        grid = {}
        for d in ('1', '2', '3', '4', '5', '6'):
            col = raw_grid.get(d) if isinstance(raw_grid.get(d), list) else []
            clean_col = [str(x or '').strip()[:8] for x in col[:9]]
            while len(clean_col) < 9:
                clean_col.append('')
            grid[d] = clean_col
        return {
            'id': f'kid{idx + 1}',
            'name': name,
            'periods': periods,
            'am_periods': am_periods,
            'has_sat': has_sat,
            'grid': grid,
        }

    sched_memo_lock = threading.Lock()

    def _load_schedules(force: bool = False) -> dict:
        with sched_memo_lock:
            now_m = time.monotonic()
            if not force and sched_path == _PROD_SCHED_PATH and sched_memo['data'] is not None and (now_m - sched_memo['checked_mono']) < 1.5:
                return sched_memo['data']
            cur_sig = _reg_file_sig(sched_path)
            sched_memo['checked_mono'] = now_m
            if sched_memo['data'] is not None and sched_memo['sig'] == cur_sig:
                return sched_memo['data']
            try:
                raw = _stored_json(sched_path, 131072, dict)
                if raw is None:
                    raise ValueError('no timetable yet')
                raw_kids = raw.get('kids') if isinstance(raw, dict) and isinstance(raw.get('kids'), list) else []
                data = {
                    'version': 2,
                    'kids': [
                        _norm_kid_obj(raw_kids[0] if len(raw_kids) > 0 else None, 0),
                        _norm_kid_obj(raw_kids[1] if len(raw_kids) > 1 else None, 1),
                    ],
                }
            except Exception:
                data = _default_schedules()
                for i in (0, 1):
                    data['kids'][i] = _norm_kid_obj(data['kids'][i], i)
            sched_memo['data'] = data
            sched_memo['sig'] = cur_sig
            sched_memo['etag'] = None
            sched_memo['body'] = None
            return data

    def _sched_fast_cached() -> dict | None:
        if sched_path != _PROD_SCHED_PATH:
            return None
        with sched_memo_lock:
            if sched_memo['data'] is not None and (time.monotonic() - sched_memo['checked_mono']) < 1.5:
                return sched_memo['data']
        return None

    async def _save_schedules(data: dict):
        def _write_and_sig():
            _write_private_json(sched_path, data)
            return _reg_file_sig(sched_path)
        new_sig = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _write_and_sig)
        with sched_memo_lock:
            sched_memo['data'] = data
            sched_memo['sig'] = new_sig
            sched_memo['checked_mono'] = time.monotonic()
            sched_memo['etag'] = None
            sched_memo['body'] = None
            sched_ver_box['ver'] += 1
        _forget_state()

    def _sched_sample(kid: dict, idx: int) -> str:
        """[Claude r108] 没填过的课表显示的是出厂示例，页面、小智和缪斯都得知道，别当成真课表去报。
        'all'：一格没动过；'most'：改过几格，七成以上还是示例；''：自己的课表。"""
        demo = _default_schedules()['kids'][idx]['grid']
        cells = [(d, i, v) for d, col in demo.items() for i, v in enumerate(col) if v]
        same = sum(1 for d, i, v in cells if kid['grid'][d][i] == v)
        filled = sum(1 for col in kid['grid'].values() for v in col if v)
        if same == len(cells) == filled:
            return 'all'
        return 'most' if same * 10 >= len(cells) * 7 else ''

    def _sched_day_key():
        extra = _holidays_extra()
        return dt.datetime.now(_local_tz()).date(), _is_china_tz(), tuple(sorted(extra.items()))

    def _sched_public(data: dict) -> dict:
        """[Claude r108] 给页面的样子：课表 + 每张是不是示例 + 接下来一个月哪几个工作日放假、哪几个周末调休上班。
        课表只写了周几，不带这个，放假前一天还会说「明日共 7 节课」。"""
        today, _, extra_items = _sched_day_key()
        extra, off, work = dict(extra_items), {}, []
        for i in range(32):
            d = today + dt.timedelta(days=i)
            rest = _rest_day(d, extra)
            if rest == (d.weekday() >= 5):
                continue
            if rest:
                h = HolidayUtil.getHoliday(d.year, d.month, d.day) if (HolidayUtil is not None and _is_china_tz()) else None
                nm = h.getName() if h is not None and not h.isWork() else ''
                off[d.isoformat()] = HOL_SHORT.get(nm, nm)
            else:
                work.append(d.isoformat())
        return {
            'version': 2,
            'kids': [{**k, 'sample': _sched_sample(k, i)} for i, k in enumerate(data['kids'])],
            'off': off,
            'work': work,
        }

    def _clone_schedules(src: dict) -> dict:
        return {
            'version': 2,
            'kids': [
                {
                    **k,
                    'grid': {d: list(cols) for d, cols in k['grid'].items()},
                }
                for k in src['kids']
            ],
        }

    async def schedules_api(request):
        if request.method == 'GET':
            d = _sched_fast_cached()
            if d is None:
                d = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_schedules)
            dkey = _sched_day_key()
            with sched_memo_lock:
                if sched_memo['body'] is None or sched_memo.get('day') != dkey:
                    raw_b = json.dumps({'ok': True, **_sched_public(d)}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                    sched_memo['day'] = dkey
                    sched_memo['body'] = raw_b
                    sched_memo['etag'] = f'"{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
                et, body_b = sched_memo['etag'], sched_memo['body']
            hdrs = {'ETag': et, 'Cache-Control': 'no-store'}
            if etag_matches(request.headers.get('If-None-Match'), et):
                return web.Response(status=304, headers=hdrs)
            return web.Response(body=body_b, content_type='application/json', charset='utf-8', headers=hdrs)
        if not _plg_on('schedule'):
            return _plg_off_resp('孩子双周课表插件已关闭')
        body = await body_of(request)
        act = str(body.get('action') or '').strip()
        kid_id = body.get('kid')
        if kid_id not in ('kid1', 'kid2'):
            raise web.HTTPBadRequest()
        k_idx = 1 if kid_id == 'kid2' else 0
        async with sched_lock:
            cur = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_schedules, True)
            data = _clone_schedules(cur)
            kid = data['kids'][k_idx]
            if act == 'set_cell':
                d = str(body.get('day') or '').strip()
                if d not in ('1', '2', '3', '4', '5', '6'):
                    raise web.HTTPBadRequest()
                period = body.get('period')
                if not re.fullmatch(r'[0-8]', str(period)):
                    raise web.HTTPBadRequest()
                p = int(period)
                if not isinstance(body.get('subject'), str):
                    raise web.HTTPBadRequest()
                subj = body['subject'].strip()[:8]
                kid['grid'][d][p] = subj
            elif act == 'update_kid':
                if 'name' in body:
                    if not isinstance(body['name'], str) or not body['name'].strip():
                        raise web.HTTPBadRequest()
                    kid['name'] = body['name'].strip()[:12]
                if 'periods' in body:
                    pv = body.get('periods')
                    if isinstance(pv, bool):
                        raise web.HTTPBadRequest()
                    try:
                        kid['periods'] = max(5, min(9, int(pv)))
                    except (TypeError, ValueError):
                        pass
                if 'am_periods' in body:
                    av = body.get('am_periods')
                    if isinstance(av, bool):
                        raise web.HTTPBadRequest()
                    try:
                        kid['am_periods'] = max(3, min(5, int(av)))
                    except (TypeError, ValueError):
                        pass
                kid['am_periods'] = min(int(kid.get('am_periods') or 4), kid['periods'] - 1)
                if 'has_sat' in body:
                    if not isinstance(body.get('has_sat'), bool):
                        raise web.HTTPBadRequest()
                    kid['has_sat'] = body['has_sat']
                if isinstance(body.get('grid'), dict):
                    kid = _norm_kid_obj({**kid, 'grid': body['grid']}, k_idx)
                    data['kids'][k_idx] = kid
            elif act == 'clear_grid':
                for d in ('1', '2', '3', '4', '5', '6'):
                    kid['grid'][d] = [''] * 9
            else:
                raise web.HTTPBadRequest()
            await _save_schedules(data)
            return web.json_response({'ok': True, **_sched_public(data)})

    # ---------- 学习工具箱：世界时钟（多城市时区列表 + 12/24小时制持久化） ----------
    wc_path = eff_state / 'worldclock.json'
    _PROD_WC_PATH = Path('/var/lib/thinksmart-home/worldclock.json')
    wc_lock = asyncio.Lock()
    wc_memo = {'data': None, 'etag': None, 'body': None, 'sig': None, 'checked_mono': 0.0}
    wc_memo_lock = threading.Lock()
    _RE_IANA_TZ = re.compile(r'^[A-Za-z][A-Za-z0-9_+-]{0,20}(?:/[A-Za-z0-9_+-]{1,32}){1,2}$')
    try:
        _VALID_IANA_TZS = frozenset(zoneinfo.available_timezones())
    except Exception:
        _VALID_IANA_TZS = frozenset()
    _DEFAULT_WC_CITIES = [
        'Asia/Shanghai',
        'Asia/Tokyo',
        'America/New_York',
        'America/Los_Angeles',
        'Europe/London',
        'Europe/Paris',
    ]

    def _norm_wc_tz(v) -> str:
        if not isinstance(v, str):
            return ''
        s = v.strip()
        if not s or len(s) > 64 or not _RE_IANA_TZ.match(s):
            return ''
        if s not in _VALID_IANA_TZS and _tz_mod is not None:
            s = _tz_mod.canonical_timezone(s)      # 浏览器给的旧名（Asia/Calcutta、Europe/Kiev）系统里没有，换成正式名
        if _VALID_IANA_TZS:
            return s if s in _VALID_IANA_TZS else ''
        try:
            ZoneInfo(s)
            return s
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            return ''

    def _norm_wc_data(raw) -> dict:
        if not isinstance(raw, dict):
            return {'version': 1, 'hour12': False, 'cities': list(_DEFAULT_WC_CITIES)}
        hour12 = bool(raw.get('hour12', False))
        raw_cities = raw.get('cities')
        if isinstance(raw_cities, list):
            seen = set()
            cities = []
            for item in raw_cities:
                tz = _norm_wc_tz(item)
                if tz and tz not in seen:
                    seen.add(tz)
                    cities.append(tz)
                    if len(cities) >= 16:
                        break
        else:
            cities = list(_DEFAULT_WC_CITIES)
        return {'version': 1, 'hour12': hour12, 'cities': cities}

    def _load_worldclock(force: bool = False) -> dict:
        with wc_memo_lock:
            now_m = time.monotonic()
            if not force and wc_path == _PROD_WC_PATH and wc_memo['data'] is not None and (now_m - wc_memo['checked_mono']) < 1.5:
                return wc_memo['data']
            cur_sig = _reg_file_sig(wc_path)
            wc_memo['checked_mono'] = now_m
            if wc_memo['data'] is not None and wc_memo['sig'] == cur_sig:
                return wc_memo['data']
            try:
                raw = _stored_json(wc_path, 32768, dict)
                data = _norm_wc_data(raw)
            except Exception:
                data = _norm_wc_data(None)
            wc_memo['data'] = data
            wc_memo['sig'] = cur_sig
            wc_memo['etag'] = None
            wc_memo['body'] = None
            return data

    def _wc_fast_cached() -> dict | None:
        if wc_path != _PROD_WC_PATH:
            return None
        with wc_memo_lock:
            if wc_memo['data'] is not None and (time.monotonic() - wc_memo['checked_mono']) < 1.5:
                return wc_memo['data']
        return None

    async def _save_worldclock(data: dict):
        norm = _norm_wc_data(data)
        def _write_and_sig():
            _write_private_json(wc_path, norm)
            return _reg_file_sig(wc_path)
        new_sig = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _write_and_sig)
        with wc_memo_lock:
            wc_memo['data'] = norm
            wc_memo['sig'] = new_sig
            wc_memo['checked_mono'] = time.monotonic()
            wc_memo['etag'] = None
            wc_memo['body'] = None

    async def worldclock_api(request):
        cur_local_tz = _tz_key(_local_tz())
        if request.method == 'GET':
            fast = _wc_fast_cached()
            d = fast if fast is not None else await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_worldclock, False)
            with wc_memo_lock:
                cur_d = wc_memo['data'] if wc_memo['data'] is not None else d
                if wc_memo['body'] is None or wc_memo.get('local_tz') != cur_local_tz:
                    raw_b = json.dumps({'ok': True, 'local_tz': cur_local_tz, **cur_d}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                    wc_memo['body'] = raw_b
                    wc_memo['etag'] = f'"{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
                    wc_memo['local_tz'] = cur_local_tz
                et = wc_memo['etag']
                body_b = wc_memo['body']
            hdrs = {'ETag': et, 'Cache-Control': 'no-store'}
            if etag_matches(request.headers.get('If-None-Match'), et):
                return web.Response(status=304, headers=hdrs)
            return web.Response(body=body_b, content_type='application/json', charset='utf-8', headers=hdrs)
        if not _plg_on('worldclock'):
            return _plg_off_resp('世界时钟插件已关闭')
        body = await body_of(request)
        act = str(body.get('action') or '').strip()
        async with wc_lock:
            cur = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_worldclock, True)
            data = {'version': 1, 'hour12': bool(cur.get('hour12', False)), 'cities': list(cur.get('cities') or [])}
            if act == 'add':
                tz = _norm_wc_tz(body.get('tz'))
                if not tz:
                    raise web.HTTPBadRequest()
                if tz not in data['cities']:
                    if len(data['cities']) >= 16:
                        return web.json_response({'ok': False, 'error': '最多添加 16 个城市'}, status=400)
                    data['cities'].append(tz)
            elif act == 'remove':
                tz = _norm_wc_tz(body.get('tz'))
                if not tz:
                    raise web.HTTPBadRequest()
                data['cities'] = [c for c in data['cities'] if c != tz]
            elif act == 'move':
                tz = _norm_wc_tz(body.get('tz'))
                if not tz or tz not in data['cities']:
                    raise web.HTTPBadRequest()
                idx = data['cities'].index(tz)
                if 'to' in body:
                    raw_to = body.get('to')
                    if isinstance(raw_to, bool) or not isinstance(raw_to, int):
                        raise web.HTTPBadRequest()
                    dst = max(0, min(len(data['cities']) - 1, raw_to))
                else:
                    raw_dir = body.get('dir', 0)
                    if isinstance(raw_dir, bool) or not isinstance(raw_dir, int):
                        raise web.HTTPBadRequest()
                    dst = max(0, min(len(data['cities']) - 1, idx + (-1 if raw_dir < 0 else (1 if raw_dir > 0 else 0))))
                if dst != idx:
                    data['cities'].pop(idx)
                    data['cities'].insert(dst, tz)
            elif act == 'set_hour12':
                raw_h12 = body.get('hour12')
                if not isinstance(raw_h12, bool):
                    raise web.HTTPBadRequest()
                data['hour12'] = raw_h12
            elif act == 'set_cities':
                raw_cities = body.get('cities')
                if not isinstance(raw_cities, list):
                    raise web.HTTPBadRequest()
                seen = set()
                cleaned = []
                for item in raw_cities:
                    tz = _norm_wc_tz(item)
                    if not tz:
                        raise web.HTTPBadRequest()
                    if tz not in seen:
                        seen.add(tz)
                        cleaned.append(tz)
                if len(cleaned) > 16:
                    return web.json_response({'ok': False, 'error': '最多添加 16 个城市'}, status=400)
                data['cities'] = cleaned
            elif act == 'reset':
                data['cities'] = list(_DEFAULT_WC_CITIES)
            else:
                raise web.HTTPBadRequest()
            with wc_memo_lock:
                has_file = bool(wc_memo.get('sig') and wc_memo['sig'][1] not in (None, 'bad'))
            if data != cur or not has_file:
                await _save_worldclock(data)
            return web.json_response({'ok': True, 'local_tz': cur_local_tz, **data})

    # ---------- 世界时钟各城市的天气（2026-12-10 Claude：用户要求卡片上的表盘换成天气，接现有的天气插件） ----------
    # 页面开着才会来要，只查「我的时钟」里的城市：实况 30 分钟查一次，逐小时和三天预报 3 小时查一次；
    # 本地那张直接用主页的天气，不另外查。查不到就不给，页面改显示太阳 / 月亮。
    WC_WX_NOW_TTL, WC_WX_FC_TTL, WC_WX_RETRY = 1800.0, 10800.0, 300.0
    # 时区表里写的是加尔各答、埃德蒙顿，页面上显示的是新德里、卡尔加里
    _WC_LL_FIX = {'Asia/Kolkata': (28.61, 77.21), 'America/Edmonton': (51.05, -114.07)}
    _WC_LL_RE = re.compile(r'([+-])(\d{2})(\d{2})(?:\d{2})?([+-])(\d{3})(\d{2})(?:\d{2})?')
    wc_ll = {}         # 时区 -> (纬度, 经度)，来自系统的时区表
    wc_wx = {}         # 时区 -> {now, now_at, hours, days, fc_at, fail_at}
    wc_wx_busy = {}    # 时区 -> 正在查的任务（几个页面同时来要只查一次）
    wc_wx_sem = asyncio.Semaphore(4)

    def _wc_latlon(tz):
        if not wc_ll:
            for tab_p in ('/usr/share/zoneinfo/zone1970.tab', '/usr/share/zoneinfo/zone.tab'):
                with contextlib.suppress(OSError, UnicodeDecodeError):
                    for line in Path(tab_p).read_text('utf-8').splitlines():
                        f = line.split('\t')
                        m = _WC_LL_RE.fullmatch(f[1]) if len(f) > 2 and not line.startswith('#') else None
                        if m:
                            lat, lon = int(m[2]) + int(m[3]) / 60, int(m[5]) + int(m[6]) / 60
                            wc_ll[f[2].strip()] = (-lat if m[1] == '-' else lat, -lon if m[4] == '-' else lon)
            wc_ll.update(_WC_LL_FIX)
        return wc_ll.get(tz)

    def _wc_num(v):
        if isinstance(v, bool):
            return None
        try:
            f = float(v)
            return int(round(f)) if math.isfinite(f) else None
        except (TypeError, ValueError, OverflowError):
            return None

    def _wc_wx_now(n, at):
        t = _wc_num((n or {}).get('temp'))
        return None if t is None else {
            'temp': t, 'icon': str(n.get('icon') or '')[:4], 'text': str(n.get('text') or '')[:12],
            'feels': _wc_num(n.get('feels', n.get('feelsLike'))), 'humidity': _wc_num(n.get('humidity')), 'at': int(at),
        }

    async def _wc_wx_pull(sess, tz, lat, lon):
        slot = wc_wx.setdefault(tz, {})
        host, key = weather_credentials()
        has_jwt = bool(await qweather_jwt_fast()) if host else False
        want_fc = (time.monotonic() - slot.get('fc_at', -1e9)) >= WC_WX_FC_TTL
        cur, hours, days = None, [], {}
        mono, wall = time.monotonic(), time.time()
        qw_tried = bool(host and (key or has_jwt))
        if qw_tried:
            loc = {'location': f'{lon:.2f},{lat:.2f}', 'lang': 'zh'}
            paths = ['forecast:current']
            if want_fc:
                paths += ['forecast:hourly', 'forecast:daily3']
            async with wc_wx_sem:
                res = await asyncio.gather(*(weather._get(sess, host, key, p, loc) for p in paths), return_exceptions=True)
            got = {p: r for p, r in zip(paths, res) if isinstance(r, dict)}
            mono, wall = time.monotonic(), time.time()
            cur = _wc_wx_now(got.get('forecast:current', {}).get('now'), wall)
            for h in (got.get('forecast:hourly', {}).get('hourly') or [])[:24]:
                with contextlib.suppress(AttributeError, TypeError, ValueError):
                    t = _wc_num(h.get('temp'))
                    if t is not None:
                        hours.append([int(dt.datetime.fromisoformat(str(h.get('fxTime')).replace('Z', '+00:00')).timestamp()), t,
                                      str(h.get('icon') or '')[:4], str(h.get('text') or '')[:12]])
            for d in (got.get('forecast:daily3', {}).get('daily') or [])[:3]:
                with contextlib.suppress(AttributeError):
                    lo, hi = _wc_num(d.get('tempMin')), _wc_num(d.get('tempMax'))
                    if lo is not None and hi is not None:
                        days[str(d.get('fxDate') or '')[:10]] = [lo, hi]
        # World Clock reuses the same public fallback chain, without fetching air or indices.
        if (not cur or (want_fc and not (hours and days))) and sess is not None:
            try:
                om_p = {
                    'timezone': tz,
                    'current': 'temperature_2m,relative_humidity_2m,apparent_temperature,is_day,weather_code',
                }
                if want_fc:
                    om_p.update(
                        forecast_days=3, forecast_hours=24,
                        hourly='temperature_2m,weather_code,is_day',
                        daily='temperature_2m_max,temperature_2m_min',
                    )
                async with wc_wx_sem:
                    source, om_r = await weather._free_forecast(
                        sess, {'lat': lat, 'lon': lon, 'tz': tz}, fields=om_p)
                mono, wall = time.monotonic(), time.time()
                oc = om_r.get('current') or {}
                if not cur and isinstance(oc, dict) and _finite_float(oc.get('temperature_2m')) is not None:
                    is_d = True if oc.get('is_day') is None else bool(oc.get('is_day'))
                    otxt, oic = _om_wmo_info(oc.get('weather_code'), is_day=is_d)
                    cur = _wc_wx_now({
                        'temp': _om_num_str(oc.get('temperature_2m'), 0, 5),
                        'feels': _om_num_str(oc.get('apparent_temperature'), 0, 5),
                        'humidity': _om_num_str(oc.get('relative_humidity_2m'), 0, 4),
                        'icon': oic, 'text': otxt,
                    }, om_r.get('_at', wall))
                    cur['source'] = source
                if want_fc and not hours:
                    tz_zi = None
                    with contextlib.suppress(Exception):
                        tz_zi = ZoneInfo(tz)
                    oh = om_r.get('hourly') or {}
                    hts, htm, hcd, hdy = oh.get('time') or [], oh.get('temperature_2m') or [], oh.get('weather_code') or [], oh.get('is_day') or []
                    for i in range(min(24, len(hts))):
                        with contextlib.suppress(ValueError, TypeError):
                            tv = _wc_num(htm[i] if i < len(htm) else None)
                            if tv is None:
                                continue
                            pdt = _free_datetime(hts[i], om_r, tz_zi or _local_tz())
                            hd_f = True if (i >= len(hdy) or hdy[i] is None) else bool(hdy[i])
                            htx, hic = _om_wmo_info(hcd[i] if i < len(hcd) else None, is_day=hd_f)
                            hours.append([int(pdt.timestamp()), tv, hic, htx[:12]])
                if want_fc and not days:
                    od = om_r.get('daily') or {}
                    dds, dmx, dmn = od.get('time') or [], od.get('temperature_2m_max') or [], od.get('temperature_2m_min') or []
                    for i in range(min(3, len(dds))):
                        lo = _wc_num(dmn[i] if i < len(dmn) else None)
                        hi = _wc_num(dmx[i] if i < len(dmx) else None)
                        if lo is not None and hi is not None:
                            days[str(dds[i])[:10]] = [lo, hi]
            except Exception:
                pass
        if cur:
            slot['now'], slot['now_at'] = cur, mono
        if hours:
            slot['hours'] = hours
            slot['interval'] = 10800 if len(hours) > 1 and hours[1][0] - hours[0][0] == 10800 else 3600
        if days:
            slot['days'] = days
        if hours and days:
            slot['fc_at'] = mono
        was_bad = slot.pop('fail_at', None)
        if not cur or (want_fc and not (hours and days)):
            slot['fail_at'] = mono      # 哪样没查到：5 分钟后再试，别一直打
            if was_bad is None:
                LOG.warning('worldclock weather %s: cur=%s fc=%s', tz, bool(cur), bool(hours and days))

    def _wc_wx_item(slot):
        now_m, wall = time.monotonic(), time.time()
        out = {}
        current = slot.get('now')
        if (current and now_m - slot.get('now_at', -1e9) < 7200
                and -300 <= wall - current.get('at', wall) < 7200):
            out['now'] = current
        hours = [h for h in slot.get('hours') or [] if h[0] > wall - slot.get('interval', 3600)]
        if hours:
            out['hours'] = hours
            if slot.get('interval') == 10800:
                out['interval'] = 10800
        if out and slot.get('days'):
            out['days'] = slot['days']
        return out

    def _wc_wx_home(det):
        """本地那张：主页的天气换成同样的格式。逐小时列表只写了几点，从取到的那一刻往后数。"""
        if not isinstance(det, dict) or not det.get('ok'):
            return {}
        at = int(det.get('updated') or 0)
        h_at = int(det.get('hourly_at') or at)
        out = {}
        if -300 <= time.time() - at < 7200:
            out['now'] = _wc_wx_now(det.get('now'), at)
            if out['now'] and det.get('source'):
                out['now']['source'] = det['source']
        if det.get('source') == 'seven_timer':
            out['interval'] = 10800
        now_cut = time.time() - out.get('interval', 3600)
        rows = [h for h in det.get('hourly') or [] if isinstance(h, dict)]
        if rows and all(isinstance(h.get('ts'), (int, float)) and not isinstance(h.get('ts'), bool) for h in rows):
            hours = [[int(h['ts']), _wc_num(h.get('temp')), str(h.get('icon') or ''), str(h.get('text') or '')] for h in rows]
            out['hours'] = [h for h in hours if h[1] is not None and h[0] > now_cut]
        else:
            tz_home = _local_tz()
            for k in (0, 1, -1, 2):
                t0 = (h_at // 3600 + k) * 3600
                if rows and dt.datetime.fromtimestamp(t0, tz_home).strftime('%H:%M') == rows[0].get('time'):
                    hours = [[t0 + i * 3600, _wc_num(h.get('temp')), str(h.get('icon') or ''), str(h.get('text') or '')] for i, h in enumerate(rows)]
                    out['hours'] = [h for h in hours if h[1] is not None and h[0] > now_cut]
                    break
        days = {str(d.get('date') or ''): [_wc_num(d.get('min')), _wc_num(d.get('max'))] for d in det.get('daily') or [] if isinstance(d, dict)}
        out['days'] = {k: v for k, v in days.items() if None not in v}
        out = {k: v for k, v in out.items() if v}
        return {**out, 'city': str(det.get('city') or '')[:12]} if out else {}

    async def worldclock_weather_api(request):
        items, on = {}, _plg_on('worldclock') and _plg_on('weather')
        if on and weather.starting:
            # Foreign clocks use their own coordinate queries, bypassing the
            # home detail cache. Do not start their failure timers during boot.
            return web.json_response({'ok': True, 'on': True, 'starting': True, 'items': {}},
                                     headers={'Cache-Control': 'no-store'})
        if on:
            sess, home_tz = request.app[SESSION], _tz_key(_local_tz())
            data = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_worldclock, False)
            cities, now_m, jobs, home_job = data['cities'], time.monotonic(), [], None
            cold_back = weather._cold_backoff(get_config_city(), now_m)
            skipped_foreign = False
            for tz in cities:
                if tz == home_tz:
                    home_job = _spawn_bg(weather.get_detail_with_seq(sess))
                    continue
                slot, ll = wc_wx.get(tz) or {}, _wc_latlon(tz)
                due = now_m - slot.get('now_at', -1e9) >= WC_WX_NOW_TTL or now_m - slot.get('fc_at', -1e9) >= WC_WX_FC_TTL
                if cold_back:
                    if ll and due:
                        skipped_foreign = True
                    continue
                if ll and due and now_m - slot.get('fail_at', -1e9) >= WC_WX_RETRY:
                    if tz not in wc_wx_busy:
                        wc_wx_busy[tz] = _spawn_bg(_wc_wx_pull(sess, tz, *ll))
                        wc_wx_busy[tz].add_done_callback(lambda _t, tz=tz: wc_wx_busy.pop(tz, None))
                    jobs.append(wc_wx_busy[tz])
            jobs += [home_job] if home_job else []
            if jobs:
                await asyncio.wait(jobs, timeout=7.0)      # 页面 9 秒超时；没等到的在后台查完，下次就有
            for tz in [t for t in wc_wx if t not in cities and t not in wc_wx_busy]:
                wc_wx.pop(tz, None)
            for tz in cities:
                it = _wc_wx_item(wc_wx.get(tz) or {})
                if tz == home_tz:
                    if home_job and home_job.done() and not home_job.cancelled() and not home_job.exception():
                        it = _wc_wx_home(home_job.result()[0])
                    else:
                        cached_home = (weather.detail_map.get(get_config_city()) or {}).get('data')
                        it = _wc_wx_home(cached_home) if cached_home else {}
                if it:
                    items[tz] = it
            if cold_back and (skipped_foreign or not items):
                return web.json_response({'ok': True, 'on': True, 'starting': True, 'items': items},
                                         headers={'Cache-Control': 'no-store'})
        raw = json.dumps({'ok': True, 'on': on, 'items': items}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        hdrs = {'ETag': _etag_of(raw), 'Cache-Control': 'no-store'}
        if etag_matches(request.headers.get('If-None-Match'), hdrs['ETag']):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=hdrs)

    # ---------- 闹钟留言：吃药提醒（和闹铃一样按 HH:MM 到点响铃语音播报 + 饭前饭后次数管理） ----------
    checkin_path = eff_state / 'med_checkins.json'
    checkin_lock = asyncio.Lock()
    med_alarm_retry = asyncio.Event()
    checkin_memo = {'data': None}
    LEGACY_SLOT_TIMES = {
        '早晨': '08:00', '早间': '08:00', '每日1次': '08:00',
        '中午': '12:30', '午间': '12:30',
        '晚上': '19:00', '晚间': '19:00',
        '睡前': '21:00',
    }
    VALID_MEALS = ('饭后', '饭前', '空腹', '睡前', '不限')
    HM_RE = re.compile(r'^([01]?\d|2[0-3]):([0-5]\d)$')

    def _checkin_day_str(now_dt: dt.datetime | None = None) -> str:
        # 凌晨 04:00 作为跨日分界，确保半夜睡前用药仍归入当天不串日
        cur = now_dt or dt.datetime.now(_local_tz())
        return (cur - dt.timedelta(hours=4)).date().isoformat()

    def _hm_eff_min(hm: str) -> int:
        m = HM_RE.match(str(hm or '').strip())
        if not m:
            return 8 * 60
        h, mi = int(m.group(1)), int(m.group(2))
        if h < 4:
            h += 24
        return h * 60 + mi

    def _now_eff_min(now_dt: dt.datetime) -> int:
        h = now_dt.hour + (24 if now_dt.hour < 4 else 0)
        return h * 60 + now_dt.minute

    def _infer_med_cat(title: str, raw_cat: str = '') -> str:
        c = str(raw_cat or '').strip()[:8]
        if c in ('med', 'eye', 'vit'):
            return c
        if any(k in title for k in ('眼', '阿托品', 'OK镜', '泪液', '鼻', '药膏', '外用')):
            return 'eye'
        if any(k in title for k in ('维', '钙', '叶黄素', '益生菌', 'DHA', '铁', '锌')):
            return 'vit'
        return 'med'

    def _norm_med_times(raw_times, raw_slots=None) -> list[str]:
        src = raw_times if isinstance(raw_times, list) and raw_times else (raw_slots if isinstance(raw_slots, list) else [])
        seen = []
        for x in src:
            s = str(x or '').strip()
            if s in LEGACY_SLOT_TIMES:
                s = LEGACY_SLOT_TIMES[s]
            m = HM_RE.match(s)
            if m:
                norm_hm = f'{int(m.group(1)):02d}:{int(m.group(2)):02d}'
                if norm_hm not in seen:
                    seen.append(norm_hm)
        seen.sort(key=_hm_eff_min)
        return seen[:4] or ['08:00', '19:00']

    def _norm_meal(raw_meal, legacy_note: str = '') -> str:
        meal = str(raw_meal or '').strip()[:8]
        if not meal and legacy_note:
            if '空腹' in legacy_note:
                meal = '空腹'
            elif '饭前' in legacy_note:
                meal = '饭前'
            elif '饭后' in legacy_note:
                meal = '饭后'
            elif '睡前' in legacy_note:
                meal = '睡前'
        return meal if meal in VALID_MEALS else '饭后'

    def _norm_cyc_and_days(raw_cyc, raw_days) -> tuple[str, int]:
        cyc = str(raw_cyc or '').strip()[:10]
        d = 0
        if not isinstance(raw_days, bool):
            with contextlib.suppress(TypeError, ValueError):
                d = int(str(raw_days or '0').replace('天', '').strip())
        if cyc == 'every':
            return 'every', max(2, min(90, d or 15))
        if cyc == 'course':
            return 'course', max(2, min(90, d or 3))
        if cyc == 'daily':
            return 'daily', 0
        if d >= 2:
            return 'course', min(90, d)
        return 'daily', 0

    def _pick_course_start_day(cyc: str, today_s: str, now_min: int, times: list[str]) -> str:
        if cyc == 'course' and times and all(_hm_eff_min(hm) < now_min - 20 for hm in times):
            return (dt.date.fromisoformat(today_s) + dt.timedelta(days=1)).isoformat()
        return today_s

    def _next_every_occurrence(start_day: str, days: int, hm: str, now_dt: dt.datetime) -> dt.date:
        eff_today = (now_dt - dt.timedelta(hours=4)).date()
        try:
            anchor = dt.date.fromisoformat(str(start_day or ''))
        except ValueError:
            anchor = eff_today
        step = max(2, min(90, int(days or 15)))
        m = HM_RE.match(str(hm or '08:00').strip())
        h, mi = (int(m.group(1)), int(m.group(2))) if m else (8, 0)
        day_off = dt.timedelta(days=1 if h < 4 else 0)
        cand_day = max(anchor, eff_today)
        rem = (cand_day - anchor).days % step
        if rem != 0:
            cand_day += dt.timedelta(days=(step - rem))
        tz = _local_tz()
        fire_dt = _make_local_dt(cand_day + day_off, h, mi, tz)
        if fire_dt <= now_dt:
            cand_day += dt.timedelta(days=step)
            fire_dt = _make_local_dt(cand_day + day_off, h, mi, tz)
        return fire_dt.date()

    # 2026-12-23 Claude（r108）：打了勾就真的不再响。以前提前吃了、打了勾，到点照样播「该吃药啦」，换个人听见就可能再给一次。
    def _med_day_end(today_s: str) -> dt.datetime:
        """这个吃药日到什么时候结束：第二天 04:00。"""
        return _make_local_dt(dt.date.fromisoformat(today_s) + dt.timedelta(days=1), 4, 0, _local_tz())

    def _every_next_day(it: dict, hm: str, now_dt: dt.datetime, logs: dict) -> dt.date:
        """几天 1 次的下一次响铃日；今天这一次已经打了勾，就往后算。"""
        today_s = _checkin_day_str(now_dt)
        if (logs.get(today_s) or {}).get(f"{it.get('id')}|{hm}"):
            now_dt = max(now_dt, _med_day_end(today_s))
        return _next_every_occurrence(it.get('start_day') or today_s, int(it.get('days') or 0), hm, now_dt)

    def _med_next_date(it: dict, hm: str, today_s: str, now_dt: dt.datetime, logs: dict) -> dt.date | None:
        """今天这一次吃过了，或者设的时候就已经过点：下一次是日历上的哪天。疗程到头了是 None。"""
        cyc, days = it.get('cyc') or 'daily', int(it.get('days') or 0)
        if cyc == 'every' and days >= 2:
            return _every_next_day(it, hm, now_dt, logs)
        day = dt.date.fromisoformat(today_s) + dt.timedelta(days=1)
        if cyc == 'course' and days >= 2:
            try:
                sd = dt.date.fromisoformat(str(it.get('start_day') or today_s))
            except ValueError:
                sd = day
            day = max(day, sd)
            if (day - sd).days >= days:
                return None
        return day + dt.timedelta(days=1 if _hm_eff_min(hm) >= 1440 else 0)

    def _med_times_moved(old: list[str], new: list[str]) -> dict:
        """改了时间：原来的哪一次对应现在的哪一次（记录跟着走，不丢已经打的勾）。"""
        gone, added = [t for t in old if t not in new], [t for t in new if t not in old]
        if len(gone) == len(added):
            return dict(zip(gone, added))
        out = {}
        for t in gone:
            near = min((x for x in added if x not in out.values()), key=lambda x: abs(_hm_eff_min(x) - _hm_eff_min(t)), default=None)
            if near is not None and abs(_hm_eff_min(near) - _hm_eff_min(t)) <= 180:
                out[t] = near
        return out

    def _med_resume(it: dict, today_s: str, now_dt: dt.datetime, logs: dict):
        """停过的疗程重新打开：停了几天就顺延几天，接着数（停的那天已经吃全了，那天照样算数）；吃满了的从头再来一轮。
        几天 1 次的保持原来的日子。"""
        paused = str(it.pop('paused_day', '') or '')
        if it.get('cyc') == 'course':
            if it.get('course_done') or not paused:
                it['start_day'] = _pick_course_start_day('course', today_s, _now_eff_min(now_dt), it['times'])
            else:
                had_all = all((logs.get(paused) or {}).get(f"{it['id']}|{hm}") for hm in it['times'])
                gap = max(0, (dt.date.fromisoformat(today_s) - dt.date.fromisoformat(paused)).days - (1 if had_all else 0))
                it['start_day'] = (dt.date.fromisoformat(it.get('start_day') or today_s) + dt.timedelta(days=gap)).isoformat()
        it['course_done'] = False

    def _item_schedule_state(it: dict, today_s: str, now_dt: dt.datetime, logs: dict | None = None) -> tuple[bool, bool, str, str]:
        cyc = it.get('cyc') or 'daily'
        days = int(it.get('days') or 0)
        td = dt.date.fromisoformat(today_s)
        cal_today = now_dt.date()
        try:
            sd = dt.date.fromisoformat(str(it.get('start_day') or today_s))
        except ValueError:
            sd = td
        times = it.get('times') or ['08:00']
        if cyc == 'course' and days >= 2:
            idx = (td - sd).days + 1
            if idx < 1:
                diff_cal = (sd - cal_today).days
                s_tag = '今日开始' if diff_cal <= 0 else ('明日开始' if diff_cal == 1 else f'{sd.isoformat()[5:]}开始')
                r_tag = '今日响铃' if diff_cal <= 0 else ('明日响铃' if diff_cal == 1 else f'{sd.isoformat()[5:]} 响铃')
                return False, False, f'连吃{days}天·{s_tag}', r_tag
            if idx <= days:
                return True, False, f'连吃{days}天·第{idx}/{days}天', ''
            return False, True, f'已满{days}天', ''
        if cyc == 'every' and days >= 2:
            diff = (td - sd).days
            is_today = diff >= 0 and (diff % days == 0)
            nd = min(_every_next_day({**it, 'start_day': sd.isoformat()}, hm, now_dt, logs or {}) for hm in times)
            d_left = (nd - cal_today).days
            nd_mmdd = nd.isoformat()[5:]
            if is_today:
                return True, False, f'{days}天1次·今日', f'{nd_mmdd} 响铃'
            w_txt = '今天' if d_left <= 0 else ('明天' if d_left == 1 else ('后天' if d_left == 2 else f'下次{nd_mmdd}'))
            return False, False, f'{days}天1次·{w_txt}', f'{nd_mmdd} 响铃'
        return True, False, '每天', ''

    def _med_alarm_texts(it: dict) -> tuple[str, str]:
        who = it.get('who') or '家人'
        title = it.get('title') or '吃药'
        meal = it.get('meal') or ''
        cyc = it.get('cyc') or 'daily'
        days = int(it.get('days') or 0)
        cyc_s = f'{days}天1次' if (cyc == 'every' and days >= 2) else (f'连吃{days}天' if (cyc == 'course' and days >= 2) else '')
        extra = '·'.join(x for x in (meal if meal and meal != '不限' else '', cyc_s) if x)
        label = f"{MED_ALARM_PREFIX}{who} {title}" + (f"（{extra}）" if extra else "")
        verb = '用' if it.get('cat') == 'eye' else '吃'
        say_parts = [f"吃药提醒，该给{who}{verb}{title}啦"]
        if meal and meal != '不限':
            say_parts.append(f"{meal}{'使用' if verb == '用' else '服用'}")
        return label[:60], '，'.join(say_parts)[:180]

    def _default_checkins() -> dict:
        return {
            'version': 4,
            'items': [],
            'logs': {},
        }

    AID_KEY_RE = re.compile(r'^(?:\d{4}-\d{2}-\d{2}\|)?([01]?\d|2[0-3]):([0-5]\d)$')

    def _norm_med_item(it: dict, idx: int) -> dict | None:
        if not isinstance(it, dict):
            return None
        cid = re.sub(r'[^a-zA-Z0-9_-]', '', str(it.get('id') or f'c{idx + 1}'))[:16] or f'c{idx + 1}'
        title = str(it.get('title') or '').strip()[:20]
        if not title:
            return None
        who = str(it.get('who') or '大宝').strip()[:8] or '大宝'
        cat = _infer_med_cat(title, str(it.get('cat') or ''))
        times = _norm_med_times(it.get('times'), it.get('slots'))
        meal = _norm_meal(it.get('meal'), str(it.get('note') or '').strip())
        cyc, days = _norm_cyc_and_days(it.get('cyc'), it.get('days'))
        enabled = bool(it.get('enabled', True))
        course_done = bool(it.get('course_done', False))
        raw_sd = str(it.get('start_day') or it.get('created_day') or '').strip()
        start_day = raw_sd if re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw_sd) else _checkin_day_str()
        raw_aids = it.get('alarm_ids') if isinstance(it.get('alarm_ids'), dict) else {}
        alarm_ids = {}
        for k, v in raw_aids.items():
            if isinstance(k, str) and AID_KEY_RE.match(k) and isinstance(v, int) and not isinstance(v, bool):
                alarm_ids[k] = v
        out = {
            'id': cid, 'title': title, 'who': who, 'cat': cat,
            'meal': meal, 'cyc': cyc, 'days': days, 'start_day': start_day,
            'course_done': course_done,
            'times': times, 'slots': times,
            'enabled': enabled, 'alarm_ids': alarm_ids,
        }
        for k in ('paused_day', 'prev_start'):
            if re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(it.get(k) or '')):
                out[k] = it[k]
        if isinstance(it.get('alarm_say'), str):
            out['alarm_say'] = it['alarm_say'][:180]
        if isinstance(it.get('created_day'), str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', it['created_day']):
            out['created_day'] = it['created_day']
            with contextlib.suppress(TypeError, ValueError):
                out['created_min'] = int(it.get('created_min') or 0)
        return out

    checkin_ver_box = {'ver': 1}
    checkin_sum_memo = {'key': None, 'val': None}
    checkin_pub_memo = {'key': None, 'etag': None, 'body': None}
    checkin_memo_lock = threading.Lock()

    def _load_checkins() -> dict:
        with checkin_memo_lock:
            if checkin_memo['data'] is not None:
                return checkin_memo['data']
            try:
                raw = _stored_json(checkin_path, 262144, dict)
                if raw is None or not isinstance(raw.get('items'), list):
                    if raw is not None:
                        _set_aside_bad(checkin_path)
                    raise ValueError('no medicine list')
                items = []
                for idx, it in enumerate(raw['items'][:16]):
                    ni = _norm_med_item(it, idx)
                    if ni is not None:
                        items.append(ni)
                raw_logs = raw.get('logs') if isinstance(raw.get('logs'), dict) else {}
                logs = {}
                for d_k in sorted(raw_logs.keys())[-14:]:
                    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(d_k)) and isinstance(raw_logs[d_k], dict):
                        logs[str(d_k)] = {
                            str(k)[:28]: str(v)[:8]
                            for k, v in list(raw_logs[d_k].items())[:64]
                            if isinstance(k, str) and isinstance(v, str)
                        }
                data = {'version': 4, 'items': items, 'logs': logs}
            except Exception:
                def_d = _default_checkins()
                data = {'version': 4, 'items': [_norm_med_item(x, i) for i, x in enumerate(def_d['items'])], 'logs': {}}
            checkin_memo['data'] = data
            checkin_ver_box['ver'] += 1
            return data

    def _clone_checkins(src: dict) -> dict:
        return {
            'version': 4,
            'items': [
                {
                    **it,
                    'times': list(it.get('times') or ()),
                    'slots': list(it.get('slots') or ()),
                    'alarm_ids': dict(it.get('alarm_ids') or {}),
                }
                for it in src.get('items', [])
            ],
            'logs': {d: dict(m) for d, m in (src.get('logs') or {}).items()},
        }

    async def _save_checkins(data: dict):
        if isinstance(data.get('logs'), dict) and len(data['logs']) > 14:
            keep = sorted(data['logs'].keys())[-14:]
            data['logs'] = {k: data['logs'][k] for k in keep}
        await asyncio.get_running_loop().run_in_executor(_IO_POOL, _write_private_json, checkin_path, data)
        with checkin_memo_lock:
            checkin_memo['data'] = data
            checkin_ver_box['ver'] += 1

    def _want_live_med_alarms() -> bool:
        return (inbox.path == Path('/var/lib/thinksmart-home/messages.json')) or (CLIENT_API != 'http://127.0.0.1:8090') or bool(os.environ.get('HOME_CLIENT_URL'))

    def _expire_courses_in_data(data: dict, today_s: str, now_dt: dt.datetime) -> bool:
        changed = False
        for it in data.get('items', []):
            if it.get('enabled', True) and it.get('cyc') == 'course' and int(it.get('days') or 0) >= 2:
                _, expired, _, _ = _item_schedule_state(it, today_s, now_dt)
                if expired:
                    it['enabled'] = False
                    it['course_done'] = True
                    changed = True
        return changed

    async def _sync_med_client_alarms(session, data: dict) -> bool:
        if not _want_live_med_alarms():
            return False
        if session is None or session.closed:
            med_alarm_retry.set()
            return False
        al_raw = await _get_json(session, f'{CLIENT_API}/api/alarms', 2.5)
        if not isinstance(al_raw, dict) or not isinstance(al_raw.get('items'), list):
            med_alarm_retry.set()
            return False
        existing_by_id = {}
        for x in al_raw['items']:
            if isinstance(x, dict) and isinstance(x.get('id'), int):
                existing_by_id[x['id']] = x
        keep_ids = set()
        changed = False
        incomplete = False
        now_dt = dt.datetime.now(_local_tz())
        today_s = _checkin_day_str(now_dt)
        if _expire_courses_in_data(data, today_s, now_dt):
            changed = True
        day_end, now_ts = _med_day_end(today_s).timestamp(), now_dt.timestamp()
        logs = data.get('logs') or {}
        tlog = logs.get(today_s) or {}

        def was_missed(label, hm):
            """屏幕上还挂着「错过 08:00 …」这一条（后来补吃、打了勾，就该拿掉）"""
            return any(isinstance(m, dict) and m.get('label') == label and type(m.get('at')) in (int, float) and day_end - 86400 <= m['at'] < day_end
                       and dt.datetime.fromtimestamp(m['at'], _local_tz()).strftime('%H:%M') == hm for m in al_raw.get('missed') or [])

        async def settle(it, hm, aid, at):
            """每天响的那种：今天打了勾就别响了；没打勾而今天这次还没到，就得照常响。"""
            nonlocal incomplete
            taken, ahead = bool(tlog.get(f"{it['id']}|{hm}")), _hm_eff_min(hm) > _now_eff_min(now_dt)
            if type(at) not in (int, float) or not (at < day_end or was_missed(_med_alarm_texts(it)[0], hm) if taken else (ahead and at >= day_end)):
                return
            st_s, d_s = await _post_json(session, f'{CLIENT_API}/api/alarms/skip', {'id': aid, **({'until': day_end} if taken else {})}, 3.0)
            if st_s != 200 or not isinstance(d_s, dict):
                incomplete = True
        for it in data.get('items', []):
            old_map = dict(it.get('alarm_ids') or {})
            new_map = {}
            if it.get('enabled', True):
                want_label, want_say = _med_alarm_texts(it)
                same_say = (it.get('alarm_say') or want_say) == want_say
                cyc = it.get('cyc') or 'daily'
                days = int(it.get('days') or 0)
                if cyc == 'every' and days >= 2:
                    for old_key, old_aid in old_map.items():   # 这会儿正在响的、说了「再睡 10 分钟」的：等它过去再换下一次
                        ex = existing_by_id.get(old_aid)
                        if (ex is not None and ex.get('label') == want_label and not tlog.get(f"{it['id']}|{old_key.split('|')[-1]}")
                                and (ex.get('snoozed') or (type(ex.get('at')) in (int, float) and ex['at'] <= now_ts))):
                            new_map[old_key] = old_aid
                            keep_ids.add(old_aid)
                    for hm in it.get('times', []):
                        nd = _every_next_day(it, hm, now_dt, logs)
                        mkey = f'{nd.isoformat()}|{hm}'
                        aid = old_map.get(mkey)
                        ex = existing_by_id.get(aid) if aid is not None else None
                        if ex is not None and ex.get('label') == want_label and same_say:
                            new_map[mkey] = aid
                            keep_ids.add(aid)
                            if tlog.get(f"{it['id']}|{hm}") and was_missed(want_label, hm):
                                await settle(it, hm, aid, ex.get('at'))
                        else:
                            st_c, res_c = await _post_json(session, f'{CLIENT_API}/api/alarms/create', {
                                'kind': 'reminder',
                                'date': nd.isoformat(),
                                'time': hm,
                                'label': want_label,
                                'say': want_say,
                            }, 4.0)
                            created_id = (res_c.get('item') or {}).get('id') if (st_c == 200 and isinstance(res_c, dict)) else None
                            if isinstance(created_id, int):
                                new_map[mkey] = created_id
                                keep_ids.add(created_id)
                                changed = True
                            else:
                                incomplete = True
                else:
                    for hm in it.get('times', []):
                        aid = old_map.get(hm)
                        ex = existing_by_id.get(aid) if aid is not None else None
                        if ex is not None and ex.get('label') == want_label and same_say:
                            new_map[hm] = aid
                            keep_ids.add(aid)
                            await settle(it, hm, aid, ex.get('at'))
                        else:
                            st_c, res_c = await _post_json(session, f'{CLIENT_API}/api/alarms/create', {
                                'kind': 'reminder',
                                'time': hm,
                                'repeat': 'daily',
                                'label': want_label,
                                'say': want_say,
                            }, 4.0)
                            created_id = (res_c.get('item') or {}).get('id') if (st_c == 200 and isinstance(res_c, dict)) else None
                            if isinstance(created_id, int):
                                new_map[hm] = created_id
                                keep_ids.add(created_id)
                                changed = True
                                await settle(it, hm, created_id, (res_c.get('item') or {}).get('at'))
                            else:
                                incomplete = True
                if it.get('alarm_say') != want_say:
                    it['alarm_say'] = want_say
                    changed = True
            if new_map != old_map:
                it['alarm_ids'] = new_map
                changed = True
        for eid, ex in existing_by_id.items():
            if str(ex.get('label') or '').startswith(MED_ALARM_PREFIX) and eid not in keep_ids:
                status, reply = await _post_json(session, f'{CLIENT_API}/api/alarms/delete', {'id': eid}, 3.0)
                if status == 200 and isinstance(reply, dict):
                    changed |= reply.get('ok') is True
                else:
                    incomplete = True
        if incomplete:
            med_alarm_retry.set()
        else:
            med_alarm_retry.clear()
        if changed:
            alarms_memo['at'] = -1e9
            alarms_etag_box.update(etag=None, data=None)
            alarms_full_etag_box.update(etag=None, data=None)
        return changed

    def _fmt_med_slot_label(it: dict, hm: str, prefix_date: str = '') -> str:
        who = it.get('who') or ''
        who_p = f'{who} ' if who and who not in ('全家', '孩子') else ''
        meal = it.get('meal') or ''
        meal_s = f'（{meal}）' if meal and meal != '不限' else ''
        dp = f'{prefix_date} ' if prefix_date else ''
        return f"{dp}{hm} {who_p}{it['title']}{meal_s}"

    def _checkins_public(include_recent7: bool = True, now_dt=None) -> dict:
        data = _load_checkins()
        if now_dt is None:
            now_dt = dt.datetime.now(_local_tz())
        today_s = _checkin_day_str(now_dt)
        now_min = _now_eff_min(now_dt)
        today_log = data['logs'].get(today_s) or {}
        total_slots = 0
        done_slots = 0
        due_now = 0
        due_candidates = []
        upcoming_candidates = []
        future_day_candidates = []
        due_slots_map = {}
        off_today = []   # 今天才设、设的时候已经过点的：今天不响，也不算今天的

        def add_next(it, hm):
            nd = _med_next_date(it, hm, today_s, now_dt, data['logs'])
            if nd is not None:
                left = (nd - now_dt.date()).days
                future_day_candidates.append((nd.isoformat(), hm, _fmt_med_slot_label(it, hm, '今日' if left <= 0 else ('明日' if left == 1 else f'{nd.month}月{nd.day}日'))))

        pub_items = []
        for it in data['items']:
            en = bool(it.get('enabled', True))
            c_day = it.get('created_day')
            c_min = int(it.get('created_min') or 0)
            times = it.get('times') or ['08:00']
            cyc = it.get('cyc') or 'daily'
            days = int(it.get('days') or 0)
            active_today, expired, day_badge, next_short = _item_schedule_state(it, today_s, now_dt, data['logs'])
            if expired:
                en = False
            pub_items.append({
                'id': it['id'], 'title': it['title'], 'who': it['who'], 'cat': it['cat'],
                'meal': it.get('meal') or '饭后',
                'cyc': cyc, 'days': days, 'start_day': it.get('start_day') or today_s,
                'day_badge': day_badge, 'next_short': next_short,
                'active_today': active_today, 'course_done': bool(it.get('course_done') or expired),
                'times': times, 'slots': times, 'enabled': en,
            })
            if not en:
                continue
            if not active_today:
                for hm in times:
                    k = f"{it['id']}|{hm}"
                    due_slots_map[k] = False
                    if today_log.get(k):
                        total_slots += 1
                        done_slots += 1
                    add_next(it, hm)
                continue
            for hm in times:
                k = f"{it['id']}|{hm}"
                slot_min = _hm_eff_min(hm)
                if c_day == today_s and slot_min < c_min - 20 and not today_log.get(k):
                    due_slots_map[k] = False
                    off_today.append(k)
                    add_next(it, hm)
                    continue
                total_slots += 1
                is_due = now_min >= slot_min
                due_slots_map[k] = is_due
                if today_log.get(k):
                    done_slots += 1
                    add_next(it, hm)
                else:
                    lbl = _fmt_med_slot_label(it, hm)
                    if is_due:
                        due_now += 1
                        due_candidates.append((slot_min, lbl))
                    else:
                        upcoming_candidates.append((slot_min, lbl))
        due_candidates.sort(key=lambda x: x[0])
        upcoming_candidates.sort(key=lambda x: x[0])
        future_day_candidates.sort(key=lambda x: (x[0], x[1]))
        due_label = due_candidates[0][1] if due_candidates else ''
        next_label = due_label or (upcoming_candidates[0][1] if upcoming_candidates else (future_day_candidates[0][2] if future_day_candidates else ''))
        # 摘要什么时候要重算：下一次到点，或者过了零点（「明日」变「今日」）
        next_slot_min = min(upcoming_candidates[0][0] if upcoming_candidates else 9999, 1440 if now_min < 1440 else 9999)
        recent7 = []
        if include_recent7:
            base_date = dt.date.fromisoformat(today_s)
            hist_items = [it for it in pub_items if it.get('enabled', True) or it.get('course_done')]
            born = {it['id']: (it.get('created_day') or '', int(it.get('created_min') or 0)) for it in data['items']}
            for delta in range(6, -1, -1):
                ds = (base_date - dt.timedelta(days=delta)).isoformat()
                dlog = data['logs'].get(ds) or {}
                day_tot = 0
                day_cnt = 0
                for it in hist_items:
                    if ds == today_s and not it.get('enabled', True):
                        act_d, exp_d = False, True
                    else:
                        act_d, exp_d, _, _ = _item_schedule_state(it, ds, now_dt)
                    b_day, b_min = born.get(it['id'], ('', 0))
                    if act_d and not exp_d and ds >= b_day:   # 设这个药以前的日子不算漏吃
                        day_tot += sum(1 for hm in (it.get('times') or ()) if ds > b_day or _hm_eff_min(hm) >= b_min - 20 or dlog.get(f"{it['id']}|{hm}"))
                    for hm in (it.get('times') or ()):
                        if dlog.get(f"{it['id']}|{hm}"):
                            day_cnt += 1
                recent7.append({'day': ds[5:], 'done': day_cnt, 'total': max(day_tot, day_cnt)})
        return {
            'ok': True,
            'today': today_s,
            'total': total_slots,
            'done': done_slots,
            'pending': max(0, total_slots - done_slots),
            'due_now': due_now,
            'due_label': due_label,
            'next_label': next_label,
            'due_map': due_slots_map,
            'off_today': off_today,
            'items': pub_items,
            'today_log': today_log,
            'recent7': recent7,
            '_next_slot_min': next_slot_min,
        }

    def _checkins_summary(now_dt=None) -> dict:
        data = _load_checkins()
        if now_dt is None:
            now_dt = dt.datetime.now(_local_tz())
        today_s = _checkin_day_str(now_dt)
        tz_k = _tz_key(now_dt.tzinfo or _local_tz())
        if not _plg_on('checkins'):
            return {'day': today_s, 'total': 0, 'done': 0, 'pending': 0, 'due_now': 0, 'due_label': '', 'next_label': '', 'item_count': 0}
        now_min = _now_eff_min(now_dt)
        prev_k = checkin_sum_memo['key']
        if (
            prev_k is not None
            and checkin_sum_memo['val'] is not None
            and prev_k[0] == checkin_ver_box['ver']
            and prev_k[1] == today_s
            and prev_k[2] <= now_min < prev_k[3]
            and (len(prev_k) <= 4 or prev_k[4] == tz_k)
        ):
            return checkin_sum_memo['val']
        if not data['items']:
            res = {'ver': checkin_ver_box['ver'], 'day': today_s, 'total': 0, 'done': 0, 'pending': 0, 'due_now': 0, 'due_label': '', 'next_label': '', 'item_count': 0}
            checkin_sum_memo['key'] = (checkin_ver_box['ver'], today_s, now_min, 9999, tz_k)
            checkin_sum_memo['val'] = res
            return res
        pub = _checkins_public(include_recent7=False, now_dt=now_dt)
        res = {
            'ver': checkin_ver_box['ver'],
            'day': pub['today'],
            'total': pub['total'],
            'done': pub['done'],
            'pending': pub['pending'],
            'due_now': pub['due_now'],
            'due_label': pub['due_label'],
            'next_label': pub['next_label'],
            'item_count': len(pub['items']),
        }
        checkin_sum_memo['key'] = (checkin_ver_box['ver'], today_s, now_min, pub['_next_slot_min'], tz_k)
        checkin_sum_memo['val'] = res
        return res

    async def checkins_api(request):
        if request.method == 'GET':
            if checkin_memo['data'] is None:
                await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_checkins)
            now_dt = dt.datetime.now(_local_tz())
            today_s = _checkin_day_str(now_dt)
            tz_k = _tz_key(now_dt.tzinfo or _local_tz())
            now_min = _now_eff_min(now_dt)
            prev_pk = checkin_pub_memo['key']
            if not (
                prev_pk is not None
                and checkin_pub_memo['body'] is not None
                and prev_pk[0] == checkin_ver_box['ver']
                and prev_pk[1] == today_s
                and prev_pk[2] <= now_min < prev_pk[3]
                and (len(prev_pk) <= 4 or prev_pk[4] == tz_k)
            ):
                pub = dict(_checkins_public(include_recent7=True, now_dt=now_dt))
                nxt_min = pub.pop('_next_slot_min', 9999)
                raw_b = json.dumps(pub, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                checkin_pub_memo['key'] = (checkin_ver_box['ver'], today_s, now_min, nxt_min, tz_k)
                checkin_pub_memo['body'] = raw_b
                checkin_pub_memo['etag'] = f'"{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
            et = checkin_pub_memo['etag']
            hdrs = {'ETag': et, 'Cache-Control': 'no-store'}
            if etag_matches(request.headers.get('If-None-Match'), et):
                return web.Response(status=304, headers=hdrs)
            return web.Response(body=checkin_pub_memo['body'], content_type='application/json', charset='utf-8', headers=hdrs)
        if not _plg_on('checkins'):
            return _plg_off_resp('吃药打卡提醒插件已关闭')
        body = await body_of(request)
        act = str(body.get('action') or '').strip()
        need_alarm_sync = False
        punched = []
        async with checkin_lock:
            cur = _load_checkins() if checkin_memo['data'] is not None else await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_checkins)
            data = _clone_checkins(cur)
            now_dt = dt.datetime.now(_local_tz())
            today_s = _checkin_day_str(now_dt)
            tlog = data['logs'].setdefault(today_s, {})
            if _expire_courses_in_data(data, today_s, now_dt):
                need_alarm_sync = True
            if act in ('punch', 'unpunch'):
                cid = str(body.get('id') or '').strip()[:16]
                slot = str(body.get('slot') or '').strip()
                if slot in LEGACY_SLOT_TIMES:
                    slot = LEGACY_SLOT_TIMES[slot]
                it = next((x for x in data['items'] if x['id'] == cid), None)
                if not it or slot not in (it.get('times') or ()):
                    raise web.HTTPBadRequest()
                key = f'{cid}|{slot}'
                if act == 'punch':
                    tlog[key] = now_dt.strftime('%H:%M')
                    if it.get('cyc') == 'every' and int(it.get('days') or 0) >= 2:
                        act_td, _, _, _ = _item_schedule_state(it, today_s, now_dt)
                        if not act_td:
                            it['prev_start'] = it.get('start_day') or today_s
                            it['start_day'] = today_s
                else:
                    tlog.pop(key, None)
                    if it.get('prev_start') and it.get('start_day') == today_s and not any(tlog.get(f'{cid}|{t}') for t in it.get('times') or ()):
                        it['start_day'] = it.pop('prev_start')   # 提前打的勾撤销了，周期也回到原来的
                need_alarm_sync = True
            elif act == 'punch_alarms':   # 响铃画面上点了「已吃」：小麦说是哪几条在响
                want_ids = {x for x in (body.get('alarm_ids') if isinstance(body.get('alarm_ids'), list) else [])[:32] if type(x) is int}
                for it in data['items']:
                    for k_a, aid in (it.get('alarm_ids') or {}).items():
                        hm_a = k_a.split('|')[-1]
                        if aid in want_ids and hm_a in (it.get('times') or ()):
                            tlog.setdefault(f"{it['id']}|{hm_a}", now_dt.strftime('%H:%M'))
                            punched.append(f"{it.get('who') or ''} {it['title']}".strip())
                need_alarm_sync = bool(punched)
            elif act == 'create':
                title = str(body.get('title') or '').strip()[:20]
                if not title:
                    return web.json_response({'ok': False, 'error': '请填写或选择药品名称'}, status=400)
                if len(data['items']) >= 16:
                    return web.json_response({'ok': False, 'error': '吃药提醒最多 16 项'}, status=400)
                who = str(body.get('who') or '大宝').strip()[:8] or '大宝'
                cat = _infer_med_cat(title, str(body.get('cat') or ''))
                times = _norm_med_times(body.get('times'), body.get('slots'))
                meal = _norm_meal(body.get('meal'), str(body.get('note') or '').strip())
                cyc, days = _norm_cyc_and_days(body.get('cyc'), body.get('days'))
                now_m = _now_eff_min(now_dt)
                twin = next((x for x in data['items'] if x.get('enabled', True) and x['title'] == title and x['who'] == who
                             and set(x['times']) & set(times)), None)
                if twin:
                    same = '、'.join(t for t in twin['times'] if t in times)
                    return web.json_response({'ok': False, 'error': f'{who}的「{title}」{same} 已经有提醒了，改原来那一条就行'}, status=409)
                start_day = _pick_course_start_day(cyc, today_s, now_m, times)
                cid = 'c' + secrets.token_hex(3)
                data['items'].append({
                    'id': cid, 'title': title, 'who': who, 'cat': cat,
                    'meal': meal, 'cyc': cyc, 'days': days,
                    'start_day': start_day, 'course_done': False,
                    'times': times, 'slots': times,
                    'enabled': True, 'alarm_ids': {},
                    'created_day': today_s, 'created_min': now_m,
                })
                need_alarm_sync = True
            elif act == 'update':
                cid = str(body.get('id') or '').strip()[:16]
                it = next((x for x in data['items'] if x['id'] == cid), None)
                if not it:
                    return web.json_response({'ok': False, 'error': '未找到该吃药提醒'}, status=404)
                title = str(body.get('title') or it['title']).strip()[:20]
                if not title:
                    return web.json_response({'ok': False, 'error': '请填写药品名称'}, status=400)
                renamed = title != it['title']
                it['title'] = title
                if 'who' in body:
                    it['who'] = str(body.get('who') or '大宝').strip()[:8] or '大宝'
                # Renames without a category infer it from the new title. A time-only
                # edit must preserve the previously chosen category.
                cat_in = body.get('cat') or ('' if renamed else it.get('cat', ''))
                it['cat'] = _infer_med_cat(title, str(cat_in or ''))
                if 'times' in body or 'slots' in body:
                    new_times = _norm_med_times(body.get('times'), body.get('slots'))
                    moved = _med_times_moved(list(it.get('times') or ()), new_times)
                    it['times'] = new_times
                    it['slots'] = new_times
                    for d_map in data['logs'].values():
                        was = {k.split('|', 1)[1]: d_map.pop(k) for k in [k for k in d_map if k.startswith(f'{cid}|')]}
                        for hm_o, at_o in was.items():
                            hm_n = hm_o if hm_o in new_times else moved.get(hm_o)
                            if hm_n:
                                d_map.setdefault(f'{cid}|{hm_n}', at_o)
                if 'meal' in body or 'note' in body:
                    it['meal'] = _norm_meal(body.get('meal', it.get('meal')), str(body.get('note') or '').strip())
                if 'cyc' in body or 'days' in body:
                    cyc, days = _norm_cyc_and_days(body.get('cyc', it.get('cyc')), body.get('days', it.get('days')))
                    # 页面保存时总是带着周期一起送来。只改了时间、名字或者加了几天：接着原来的数，不从第 1 天重来
                    if cyc != (it.get('cyc') or 'daily') or it.get('course_done') or str(it.get('start_day') or '') > today_s:
                        it['start_day'] = _pick_course_start_day(cyc, today_s, _now_eff_min(now_dt), it['times'])
                        it.pop('prev_start', None)
                        it.pop('paused_day', None)
                        it['course_done'] = False
                    it['cyc'] = cyc
                    it['days'] = days
                    if 'enabled' not in body:
                        if not it.get('enabled', True) and it.get('paused_day'):
                            _med_resume(it, today_s, now_dt, data['logs'])
                        it['enabled'] = True
                if 'enabled' in body:
                    new_en = bool(body.get('enabled'))
                    if new_en and it.get('paused_day'):
                        _med_resume(it, today_s, now_dt, data['logs'])
                    elif not new_en and it.get('enabled', True):
                        it['paused_day'] = today_s
                    it['enabled'] = new_en
                need_alarm_sync = True
            elif act == 'toggle':
                cid = str(body.get('id') or '').strip()[:16]
                it = next((x for x in data['items'] if x['id'] == cid), None)
                if not it:
                    raise web.HTTPBadRequest()
                new_en = bool(body['enabled']) if 'enabled' in body else (not bool(it.get('enabled', True)))
                if new_en and not it.get('enabled', True):
                    _med_resume(it, today_s, now_dt, data['logs'])
                elif not new_en and it.get('enabled', True):
                    it['paused_day'] = today_s
                it['enabled'] = new_en
                need_alarm_sync = True
            elif act == 'delete':
                cid = str(body.get('id') or '').strip()[:16]
                data['items'] = [x for x in data['items'] if x['id'] != cid]
                for d_map in data['logs'].values():
                    for k in [k for k in d_map if k.startswith(f'{cid}|')]:
                        d_map.pop(k, None)
                need_alarm_sync = True
            elif act == 'reset_today':
                data['logs'][today_s] = {}
                need_alarm_sync = True
            else:
                raise web.HTTPBadRequest()
            if need_alarm_sync:
                with contextlib.suppress(Exception):
                    await _sync_med_client_alarms(request.app[SESSION], data)
            await _save_checkins(data)
            _forget_state()
            pub_c = _checkins_public()
            return web.json_response({**pub_c, 'punched': punched} if act == 'punch_alarms' else pub_c)

    med_reconcile_task = {'t': None}

    async def _boot_med_alarm_reconcile(app_inst):
        if not _want_live_med_alarms():
            return
        async def _loop():
            first = True
            tick = 0
            while True:
                if first:
                    await asyncio.sleep(2.5)
                else:
                    now_local = dt.datetime.now(_local_tz())
                    next_0400 = now_local.replace(hour=4, minute=0, second=0, microsecond=0)
                    if next_0400 <= now_local:
                        next_0400 += dt.timedelta(days=1)
                    wait_s = min(180.0, max(0.5, (next_0400 - now_local).total_seconds()))
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(med_alarm_retry.wait(), timeout=wait_s)
                    if med_alarm_retry.is_set():
                        await asyncio.sleep(15.0)
                if first:
                    _trim_idle_heap()
                tick += 1
                if checkin_memo['data'] is None:
                    with contextlib.suppress(Exception):
                        await _io(_load_checkins)
                if not checkin_path.is_file():   # 还没设过；或者记录坏了、挪成了 .bad：已经设好的铃别动，照常响
                    med_alarm_retry.clear()
                    first = False
                    continue
                with contextlib.suppress(Exception):
                    now_dt = dt.datetime.now(_local_tz())
                    today_s = _checkin_day_str(now_dt)
                    cur_mem = _load_checkins() if checkin_memo['data'] is not None else await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_checkins)
                    has_enabled = any(x.get('enabled', True) for x in cur_mem.get('items', []))
                    need_run = first or med_alarm_retry.is_set() or (has_enabled and tick % 20 == 0)
                    if not need_run:
                        for x in cur_mem.get('items', []):
                            if not x.get('enabled', True):
                                continue
                            if x.get('cyc') == 'course' and int(x.get('days') or 0) >= 2:
                                _, exp, _, _ = _item_schedule_state(x, today_s, now_dt)
                                if exp:
                                    need_run = True
                                    break
                            elif x.get('cyc') == 'every' and int(x.get('days') or 0) >= 2:
                                amap = x.get('alarm_ids') or {}
                                for hm in x.get('times', []):
                                    nd = _every_next_day(x, hm, now_dt, cur_mem.get('logs') or {})
                                    if f'{nd.isoformat()}|{hm}' not in amap:
                                        need_run = True
                                        break
                                if need_run:
                                    break
                    first = False
                    if need_run:
                        async with checkin_lock:
                            # A foreground edit can finish while the reconciler waits for the lock.
                            data = _clone_checkins(await _io(_load_checkins))
                            if await _sync_med_client_alarms(app_inst.get(SESSION), data):
                                await _save_checkins(data)
                                _forget_state()
        med_reconcile_task['t'] = asyncio.create_task(_loop())

    async def _stop_med_alarm_reconcile(_app_inst):
        t = med_reconcile_task.get('t')
        if t is not None:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    async def _trim_home_boot_heap(_app_inst):
        def _trim():
            with contextlib.suppress(Exception):
                import ctypes, gc
                gc.collect()
                ctypes.CDLL('libc.so.6').malloc_trim(0)
        asyncio.get_running_loop().call_later(2.0, _trim)

    app.on_startup.append(_boot_med_alarm_reconcile)
    app.on_startup.append(_trim_home_boot_heap)
    app.on_cleanup.append(_stop_med_alarm_reconcile)

    app.router.add_get('/api/home/dict', get_dict_lookup)
    app.router.add_get('/api/home/dict/tts', get_dict_tts)
    app.router.add_get('/api/home/dict/ipa/{id}', get_dict_ipa)
    app.router.add_get('/api/home/fx', get_fx_rates)
    app.router.add_get('/api/home/vocab', vocab_api)
    app.router.add_post('/api/home/vocab', vocab_api)
    app.router.add_get('/api/home/schedules', schedules_api)
    app.router.add_post('/api/home/schedules', schedules_api)
    app.router.add_get('/api/home/worldclock', worldclock_api)
    app.router.add_post('/api/home/worldclock', worldclock_api)
    app.router.add_get('/api/home/worldclock/weather', worldclock_weather_api)

    # ---------- 学习工具箱：潮汐预报（和风海洋潮汐 + 日月天象 + 实时气象 + 离线天文兜底） ----------
    tide_path = eff_state / 'tide.json'
    _PROD_TIDE_PATH = Path('/var/lib/thinksmart-home/tide.json')
    tide_lock = asyncio.Lock()
    tide_memo = {'data': None, 'sig': None, 'checked_mono': -1e9, 'etag': None, 'body': None}
    tide_memo_lock = threading.Lock()
    # (sid, date_iso, has_qw) -> (cached_mono, ttl_sec, payload_dict)
    tide_data_cache: dict[tuple[str, str, bool], tuple[float, float, dict]] = {}
    tide_wx_cache: dict[str, tuple[float, dict]] = {}
    tide_wx_fail: dict[str, float] = {}
    tide_station_cache: dict[tuple[str, bool], tuple[float, list[dict]]] = {}
    tide_inflight: dict[tuple[str, str, bool], asyncio.Task] = {}
    _RE_TIDE_SID = re.compile(r'^[A-Za-z0-9_-]{2,32}$')
    _RE_TIDE_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
    _TIDE_LIVE_TTL = 21600.0        # 6 hours: daily tide tables rarely change, saves QWeather quota
    _TIDE_OFFLINE_ERR_TTL = 60.0    # 60s when QWeather is configured but transiently failed
    _TIDE_OFFLINE_NOCRED_TTL = 600.0
    _TIDE_KEEP_TTL = 600.0
    _TIDE_WX_TTL = 900.0            # 15 min coastal weather cache
    _TIDE_STATION_TTL = 600.0       # 10 min station search cache
    # 18 live-verified official QWeather TSTA station IDs (verified against /geo/v2/poi/lookup & /v7/ocean/tide)
    _BUILTIN_TIDE_STATIONS = [
        {'id': 'P2951', 'name': '大连', 'adm': '辽宁 · 大连', 'lat': '38.87167', 'lon': '121.67833'},
        {'id': 'P2717', 'name': '青岛', 'adm': '山东 · 青岛', 'lat': '36.08333', 'lon': '120.3'},
        {'id': 'P2929', 'name': '厦门', 'adm': '福建 · 厦门', 'lat': '24.44833', 'lon': '118.07'},
        {'id': 'P2429', 'name': '三亚', 'adm': '海南 · 三亚', 'lat': '18.24517', 'lon': '109.4975'},
        {'id': 'P2236', 'name': '深圳蛇口', 'adm': '广东 · 深圳', 'lat': '22.45', 'lon': '113.88333'},
        {'id': 'P2411', 'name': '舟山定海', 'adm': '浙江 · 舟山', 'lat': '29.99333', 'lon': '122.03333'},
        {'id': 'P2743', 'name': '烟台', 'adm': '山东 · 烟台', 'lat': '37.555', 'lon': '121.39167'},
        {'id': 'P2205', 'name': '威海', 'adm': '山东 · 威海', 'lat': '37.51333', 'lon': '122.13333'},
        {'id': 'P2454', 'name': '秦皇岛', 'adm': '河北 · 秦皇岛', 'lat': '39.90667', 'lon': '119.60333'},
        {'id': 'P2862', 'name': '连云港', 'adm': '江苏 · 连云港', 'lat': '34.78333', 'lon': '119.43333'},
        {'id': 'P2462', 'name': '北海', 'adm': '广西 · 北海', 'lat': '21.46667', 'lon': '109.05'},
        {'id': 'P2944', 'name': '海口', 'adm': '海南 · 海口', 'lat': '20.025', 'lon': '110.27667'},
        {'id': 'P2244', 'name': '宁波北仑', 'adm': '浙江 · 宁波', 'lat': '29.93442', 'lon': '121.84833'},
        {'id': 'P2288', 'name': '日照港', 'adm': '山东 · 日照', 'lat': '35.36667', 'lon': '119.56667'},
        {'id': 'P2304', 'name': '珠海香洲', 'adm': '广东 · 珠海', 'lat': '22.28333', 'lon': '113.58333'},
        {'id': 'P2289', 'name': '福州马尾', 'adm': '福建 · 福州', 'lat': '25.96283', 'lon': '119.46638'},
        {'id': 'P2761', 'name': '上海吴淞', 'adm': '上海 · 上海', 'lat': '31.38333', 'lon': '121.5'},
        {'id': 'P2643', 'name': '天津塘沽', 'adm': '天津 · 天津', 'lat': '38.98333', 'lon': '117.78333'},
    ]
    _BUILTIN_TIDE_BY_ID = {s['id']: s for s in _BUILTIN_TIDE_STATIONS}
    # Auto-migrate broken/mismatched builtin station IDs from earlier tide.json files
    _LEGACY_TIDE_ID_MAP = {
        ('P2525', '青岛'): 'P2717',
        ('P2313', '厦门'): 'P2929',
        ('P2356', '三亚'): 'P2429',
        ('P2381', '深圳赤湾'): 'P2236',
        ('P2451', '舟山定海'): 'P2411',
        ('P2532', '烟台'): 'P2743',
        ('P2530', '威海'): 'P2205',
        ('P2558', '秦皇岛'): 'P2454',
        ('P2514', '连云港'): 'P2862',
        ('P2347', '北海'): 'P2462',
        ('P2351', '海口'): 'P2944',
        ('P2450', '宁波北仑'): 'P2244',
        ('P2517', '日照'): 'P2288',
        ('P2374', '珠海'): 'P2304',
        ('P2322', '福州'): 'P2289',
    }
    _DEFAULT_TIDE_CFG = {
        'version': 1,
        'active': 'P2951',
        'stations': [dict(_BUILTIN_TIDE_STATIONS[0]), dict(_BUILTIN_TIDE_STATIONS[1]), dict(_BUILTIN_TIDE_STATIONS[2])],
    }

    def _tide_off_min(st: dict) -> int:
        """站点当地比 UTC 早多少分钟。潮汐表按站点当地写：国内沿海都是北京时间，大屏切到别的时区（比如多伦多）后，
        「今天」「现在」仍要按站点算（2026-12-23 Claude r108：原来按大屏的日期去查，差一天就查不到，变成离线估算）。"""
        lat, lon = _finite_float(st.get('lat')), _finite_float(st.get('lon'))
        if lat is None or lon is None or (3.0 <= lat <= 54.0 and 73.0 <= lon <= 136.0):
            return 480
        off = dt.datetime.now(_local_tz()).utcoffset()
        return int(off.total_seconds() // 60) if off is not None else 480

    def _norm_tide_coord(raw, lo: float, hi: float) -> str:
        s = str(raw or '').strip()[:16]
        if not s:
            return ''
        try:
            v = float(s)
        except (TypeError, ValueError):
            return ''
        if not math.isfinite(v) or v < lo or v > hi:
            return ''
        return f'{v:.5f}'.rstrip('0').rstrip('.') if '.' in f'{v:.5f}' else f'{v:.5f}'

    def _norm_tide_station(raw) -> dict | None:
        if not isinstance(raw, dict):
            return None
        sid = str(raw.get('id') or '').strip()
        if not sid or not _RE_TIDE_SID.match(sid):
            return None
        raw_name = str(raw.get('name') or '').strip()[:24]
        migrated_id = _LEGACY_TIDE_ID_MAP.get((sid, raw_name))
        if migrated_id and migrated_id in _BUILTIN_TIDE_BY_ID:
            return dict(_BUILTIN_TIDE_BY_ID[migrated_id])
        fb = _BUILTIN_TIDE_BY_ID.get(sid) or {}
        name = raw_name or str(fb.get('name') or sid).strip()[:24]
        adm = str(raw.get('adm') or fb.get('adm') or '').strip()[:36]
        lat = _norm_tide_coord(raw.get('lat'), -90.0, 90.0) or _norm_tide_coord(fb.get('lat'), -90.0, 90.0)
        lon = _norm_tide_coord(raw.get('lon'), -180.0, 180.0) or _norm_tide_coord(fb.get('lon'), -180.0, 180.0)
        return {'id': sid, 'name': name, 'adm': adm, 'lat': lat, 'lon': lon}

    def _norm_tide_cfg(raw) -> dict:
        if not isinstance(raw, dict):
            return {'version': 1, 'active': _DEFAULT_TIDE_CFG['active'], 'stations': [dict(s) for s in _DEFAULT_TIDE_CFG['stations']]}
        stations = []
        seen = set()
        remapped_active: dict[str, str] = {}
        for item in (raw.get('stations') if isinstance(raw.get('stations'), list) else []):
            old_sid = str(item.get('id') or '').strip() if isinstance(item, dict) else ''
            st = _norm_tide_station(item)
            if st:
                if old_sid and old_sid != st['id']:
                    remapped_active[old_sid] = st['id']
                if st['id'] not in seen:
                    seen.add(st['id'])
                    stations.append(st)
                    if len(stations) >= 12:
                        break
        if not stations:
            stations = [dict(s) for s in _DEFAULT_TIDE_CFG['stations']]
        act = str(raw.get('active') or '').strip()
        act = remapped_active.get(act, act)
        if act not in {s['id'] for s in stations}:
            act = stations[0]['id']
        return {'version': 1, 'active': act, 'stations': stations}

    def _load_tide_cfg(force: bool = False) -> dict:
        with tide_memo_lock:
            now_m = time.monotonic()
            if not force and tide_path == _PROD_TIDE_PATH and tide_memo['data'] is not None and (now_m - tide_memo['checked_mono']) < 1.5:
                return tide_memo['data']
            cur_sig = _reg_file_sig(tide_path)
            tide_memo['checked_mono'] = now_m
            if tide_memo['data'] is not None and tide_memo['sig'] == cur_sig:
                return tide_memo['data']
            try:
                raw = _stored_json(tide_path, 32768, dict)
                data = _norm_tide_cfg(raw)
            except Exception:
                data = _norm_tide_cfg(None)
            tide_memo['data'] = data
            tide_memo['sig'] = cur_sig
            tide_memo['etag'] = None
            tide_memo['body'] = None
            return data

    def _tide_fast_cached() -> dict | None:
        if tide_path != _PROD_TIDE_PATH:
            return None
        with tide_memo_lock:
            if tide_memo['data'] is not None and (time.monotonic() - tide_memo['checked_mono']) < 1.5:
                return tide_memo['data']
        return None

    async def _save_tide_cfg(data: dict):
        norm = _norm_tide_cfg(data)
        def _write_and_sig():
            _write_private_json(tide_path, norm)
            return _reg_file_sig(tide_path)
        new_sig = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _write_and_sig)
        with tide_memo_lock:
            tide_memo['data'] = norm
            tide_memo['sig'] = new_sig
            tide_memo['checked_mono'] = time.monotonic()
            tide_memo['etag'] = None
            tide_memo['body'] = None

    async def _tide_qw_creds() -> tuple[str | None, str | None]:
        """Return (host, key) when QWeather is usable via EITHER Ed25519 JWT or API Key."""
        host, key = weather_credentials()
        if not host:
            return None, None
        await qweather_jwt_fast()
        hdrs, _ = qweather_headers(key)
        if not hdrs:
            return None, None
        return host, key

    def _tide_lunar_info(day_obj: dt.date) -> dict:
        lunar_day = 1
        lunar_str = ''
        if Solar is not None and hasattr(Solar, 'fromYmd'):
            with contextlib.suppress(Exception):
                lu = Solar.fromYmd(day_obj.year, day_obj.month, day_obj.day).getLunar()
                lunar_day = int(lu.getDay() or 1)
                lunar_str = f'{lu.getMonthInChinese()}月{lu.getDayInChinese()}'
        if lunar_day in (1, 2, 3, 4, 15, 16, 17, 18):
            tide_kind = '大潮 (活汛)'
        elif lunar_day in (7, 8, 9, 10, 11, 22, 23, 24, 25, 26):
            tide_kind = '小潮 (死汛)'
        else:
            tide_kind = '中潮'
        return {'lunar_day': lunar_day, 'lunar_str': lunar_str, 'tide_kind': tide_kind}

    def _tide_astro_moon_fallback(ld: int) -> tuple[str, int, float]:
        phase_val = round(((ld - 1) % 29.53) / 29.53, 2)
        illum = int(round((1.0 - math.cos(2.0 * math.pi * phase_val)) * 50.0))
        phase_names = [(0.03, '新月'), (0.22, '蛾眉月'), (0.28, '上弦月'), (0.47, '盈凸月'), (0.53, '满月'), (0.72, '亏凸月'), (0.78, '下弦月'), (0.97, '残月'), (1.01, '新月')]
        pname = next((n for thr, n in phase_names if phase_val <= thr), '蛾眉月')
        return pname, illum, phase_val

    def _offline_tide_payload(st: dict, day_obj: dt.date, lu_info: dict) -> dict:
        ld = lu_info['lunar_day']
        phase_shift = ((ld - 1) * 0.805) % 12.42
        spring_factor = 0.72 + 0.28 * math.cos(2.0 * math.pi * (ld - 2) / 14.765)
        amp = round(1.35 * spring_factor, 2)
        base = 1.95
        hourly = []
        for hr in range(24):
            val = base + amp * math.cos(2.0 * math.pi * (hr - phase_shift) / 12.42)
            hourly.append({'time': f'{hr:02d}:00', 'hour': hr, 'height': round(max(0.1, val), 2)})
        table = []
        for k in range(-1, 4):
            h_hi = phase_shift + k * 12.42
            if 0.0 <= h_hi < 24.0:
                hh = int(h_hi)
                mm = int(round((h_hi - hh) * 60))
                if mm == 60:
                    hh, mm = min(23, hh + 1), 0
                table.append({'time': f'{hh:02d}:{mm:02d}', 'height': round(base + amp, 2), 'type': 'H'})
            h_lo = phase_shift + (k + 0.5) * 12.42
            if 0.0 <= h_lo < 24.0:
                hh = int(h_lo)
                mm = int(round((h_lo - hh) * 60))
                if mm == 60:
                    hh, mm = min(23, hh + 1), 0
                table.append({'time': f'{hh:02d}:{mm:02d}', 'height': round(max(0.1, base - amp), 2), 'type': 'L'})
        table.sort(key=lambda x: x['time'])
        pname, illum, phase_val = _tide_astro_moon_fallback(ld)
        rise = sset = ''       # 日出日落按站点坐标算得出来，不再写死 06:30 / 17:30
        lat, lon = _finite_float(st.get('lat')), _finite_float(st.get('lon'))
        if lat is not None and lon is not None:
            rise, sset = _sun_hm(lat, lon, day_obj, _tide_off_min(st))
        return {
            'hourly': hourly,
            'table': table,
            'sunrise': rise,
            'sunset': sset,
            'moonrise': '',
            'moonset': '',
            'moon_phase': pname,
            'moon_illum': illum,
            'moon_value': phase_val,
            'weather': None,
            'offline': True,
            'source': '离线天文估算',
        }

    def _synth_hourly_from_table(table: list[dict]) -> list[dict]:
        """Fallback cosine interpolation when QWeather returns tideTable without tideHourly."""
        pts = []
        for x in table:
            t_s = str(x.get('time') or '')
            if ':' not in t_s:
                continue
            with contextlib.suppress(Exception):
                hh, mm = map(int, t_s.split(':')[:2])
                pts.append((hh * 60 + mm, float(x['height'])))
        if len(pts) < 2:
            return []
        pts.sort(key=lambda p: p[0])
        out = []
        for hr in range(24):
            m = hr * 60
            if m <= pts[0][0]:
                h = pts[0][1]
            elif m >= pts[-1][0]:
                h = pts[-1][1]
            else:
                h = pts[0][1]
                for idx in range(len(pts) - 1):
                    m1, h1 = pts[idx]
                    m2, h2 = pts[idx + 1]
                    if m1 <= m <= m2:
                        u = (m - m1) / max(1, m2 - m1)
                        h = h1 + (h2 - h1) * 0.5 * (1.0 - math.cos(math.pi * u))
                        break
            out.append({'time': f'{hr:02d}:00', 'hour': hr, 'height': round(h, 2)})
        return out

    def _hhmm_from_iso(s) -> str:
        raw = str(s or '').strip()
        m = re.search(r'T(\d{2}:\d{2})', raw)
        return m.group(1) if m else (raw[:5] if re.match(r'^\d{2}:\d{2}', raw) else '')

    def _enrich_tide_metrics(payload: dict, lunar_day: int = 1) -> dict:
        hourly = payload.get('hourly') or []
        table = payload.get('table') or []
        heights = [float(x['height']) for x in hourly] + [float(x['height']) for x in table]
        h_max = max(heights) if heights else 3.0
        h_min = min(heights) if heights else 0.0
        rng = max(0.0, h_max - h_min)
        # Blend lunar spring/neap cycle (lag ~2.5d after syzygy) with actual range so score matches 大潮/中潮/小潮 across all China seas
        spring_phase = 0.5 * (1.0 + math.cos(2.0 * math.pi * (lunar_day - 2.5) / 14.765))
        base_score = 2.0 + 7.5 * spring_phase
        rng_adj = -1.0 if rng < 0.6 else (0.5 if rng >= 2.5 else 0.0)
        score = max(1, min(10, int(round(base_score + rng_adj))))
        fish_stars = 3 if score >= 7 else (2 if score >= 4 else 1)
        hi_mins, lo_mins = [], []
        for x in table:
            if ':' in str(x.get('time')):
                with contextlib.suppress(Exception):
                    p = str(x['time']).split(':')
                    mins = int(p[0]) * 60 + int(p[1])
                    if x.get('type') == 'H':
                        hi_mins.append(mins)
                    else:
                        lo_mins.append(mins)
        hi_mins.sort()
        lo_mins.sort()
        interval = ''
        if len(hi_mins) >= 2 and hi_mins[1] > hi_mins[0]:
            diff = hi_mins[1] - hi_mins[0]
            interval = f'{diff // 60:02d}:{diff % 60:02d}'
        elif len(lo_mins) >= 2 and lo_mins[1] > lo_mins[0]:
            diff = lo_mins[1] - lo_mins[0]
            interval = f'{diff // 60:02d}:{diff % 60:02d}'
        elif table and len(table) <= 2:
            interval = '24:50'  # Diurnal tide port (e.g. 北海/海口/三亚/秦皇岛)
        payload['range_m'] = round(rng, 2)
        payload['tide_score'] = score
        payload['fish_stars'] = fish_stars
        payload['interval'] = interval or '12:25'
        return payload

    async def tide_config_api(request):
        if request.method == 'GET':
            d = _tide_fast_cached()
            if d is None:
                d = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_tide_cfg)
            with tide_memo_lock:
                if tide_memo['body'] is None:
                    raw_b = json.dumps({'ok': True, **d}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                    tide_memo['body'] = raw_b
                    tide_memo['etag'] = f'"{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
                et, body_b = tide_memo['etag'], tide_memo['body']
            hdrs = {'ETag': et, 'Cache-Control': 'no-store'}
            if etag_matches(request.headers.get('If-None-Match'), et):
                return web.Response(status=304, headers=hdrs)
            return web.Response(body=body_b, content_type='application/json', charset='utf-8', headers=hdrs)
        if not _plg_on('tide'):
            return _plg_off_resp('潮汐预报插件已关闭')
        body = await body_of(request)
        act = str(body.get('action') or '').strip()
        async with tide_lock:
            cur = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_tide_cfg, True)
            data = {'version': 1, 'active': cur['active'], 'stations': [dict(s) for s in cur['stations']]}
            if act == 'select':
                sid = str(body.get('id') or '').strip()
                if sid not in {s['id'] for s in data['stations']}:
                    raise web.HTTPBadRequest()
                data['active'] = sid
            elif act == 'add':
                st = _norm_tide_station(body.get('station') or body)
                if not st:
                    raise web.HTTPBadRequest()
                if st['id'] not in {s['id'] for s in data['stations']}:
                    if len(data['stations']) >= 12:
                        return web.json_response({'ok': False, 'error': '最多收藏 12 个潮汐站点'}, status=400)
                    data['stations'].append(st)
                data['active'] = st['id']
            elif act == 'remove':
                sid = str(body.get('id') or '').strip()
                if not sid:
                    raise web.HTTPBadRequest()
                data['stations'] = [s for s in data['stations'] if s['id'] != sid]
                if not data['stations']:
                    data['stations'] = [dict(_DEFAULT_TIDE_CFG['stations'][0])]
                if data['active'] == sid:
                    data['active'] = data['stations'][0]['id']
            elif act == 'reset':
                data = _norm_tide_cfg(None)
            else:
                raise web.HTTPBadRequest()
            await _save_tide_cfg(data)
            return web.json_response({'ok': True, **data})

    async def tide_stations_api(request):
        if not _plg_on('tide'):
            return _plg_off_resp('潮汐预报插件已关闭')
        q = str(request.query.get('q') or '').strip()[:32]
        ql = q.lower()
        host, key = await _tide_qw_creds()
        now_m = time.monotonic()
        sc_key = (ql, bool(host))
        sc_hit = tide_station_cache.get(sc_key)
        if sc_hit and (now_m - sc_hit[0]) < _TIDE_STATION_TTL:
            return web.json_response({'ok': True, 'stations': sc_hit[1]}, headers={'Cache-Control': 'no-store'})
        out: list[dict] = []
        seen: set[str] = set()
        qw_ok = not (q and host)
        if q and host:
            try:
                sess = request.app.get(SESSION)
                if sess is not None:
                    j = await weather._get(sess, host, key, '/geo/v2/poi/lookup', {'location': q, 'type': 'TSTA', 'lang': 'zh'})
                else:
                    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=_get_ssl_ctx()), trust_env=False) as tmp_sess:
                        j = await weather._get(tmp_sess, host, key, '/geo/v2/poi/lookup', {'location': q, 'type': 'TSTA', 'lang': 'zh'})
                qw_ok = True
                for p in (j.get('poi') if isinstance(j, dict) else []) or []:
                    if not isinstance(p, dict):
                        continue
                    sid = str(p.get('id') or '').strip()
                    if not sid or sid in seen or not _RE_TIDE_SID.match(sid):
                        continue
                    seen.add(sid)
                    adm = ' · '.join(x for x in (str(p.get('adm1') or '').strip(), str(p.get('adm2') or '').strip()) if x)
                    out.append({
                        'id': sid,
                        'name': str(p.get('name') or sid).strip()[:24],
                        'adm': adm[:36],
                        'lat': _norm_tide_coord(p.get('lat'), -90.0, 90.0),
                        'lon': _norm_tide_coord(p.get('lon'), -180.0, 180.0),
                    })
            except Exception:
                qw_ok = False
        for s in _BUILTIN_TIDE_STATIONS:
            if s['id'] in seen:
                continue
            if not ql or ql in s['name'].lower() or ql in s['adm'].lower() or ql in s['id'].lower():
                seen.add(s['id'])
                out.append(dict(s))
        res_list = out[:24]
        if qw_ok:
            if len(tide_station_cache) >= 48 and sc_key not in tide_station_cache:
                tide_station_cache.pop(next(iter(tide_station_cache)), None)
            tide_station_cache[sc_key] = (now_m, res_list)
        return web.json_response({'ok': True, 'stations': res_list}, headers={'Cache-Control': 'no-store'})

    async def _tide_fetch_wx_now(app_sess, host: str, key: str | None, sid: str, loc_ll: str, now_m: float, force: bool = False) -> dict | None:
        if not _plg_on('weather'):
            return None
        wx_hit = tide_wx_cache.get(sid)
        fresh = wx_hit[1] if wx_hit and now_m - wx_hit[0] < _TIDE_WX_TTL else None
        if not force and (fresh or now_m - tide_wx_fail.get(sid, -1e9) < 60.0 or weather._cold_backoff(get_config_city(), now_m)):
            return fresh
        wx_now = None
        if host:
            with contextlib.suppress(Exception):
                if app_sess is not None:
                    res = await weather._get(app_sess, host, key, 'forecast:current', {'location': loc_ll, 'lang': 'zh'})
                else:
                    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=_get_ssl_ctx()), trust_env=False) as tmp_sess:
                        res = await weather._get(tmp_sess, host, key, 'forecast:current', {'location': loc_ll, 'lang': 'zh'})
                if isinstance(res, dict) and isinstance(res.get('now'), dict):
                    n = res['now']
                    wx_now = {
                        'temp': str(n.get('temp') or ''),
                        'text': str(n.get('text') or ''),
                        'wind_dir': str(n.get('windDir') or ''),
                        'wind_scale': str(n.get('windScale') or ''),
                        'wind_speed': str(n.get('windSpeed') or ''),
                        'pressure': str(n.get('pressure') or ''),
                        'humidity': str(n.get('humidity') or ''),
                    }
        if wx_now is None and app_sess is not None and ',' in loc_ll:
            with contextlib.suppress(Exception):
                lon_s, lat_s = loc_ll.split(',', 1)
                lat_f, lon_f = _finite_float(lat_s), _finite_float(lon_s)
                if lat_f is not None and lon_f is not None:
                    source, om_r = await weather._free_forecast(app_sess, {'lat': lat_f, 'lon': lon_f}, fields={
                        'current': 'temperature_2m,relative_humidity_2m,is_day,weather_code,surface_pressure,wind_speed_10m,wind_direction_10m',
                    })
                    oc = om_r.get('current') or {}
                    if isinstance(oc, dict) and _finite_float(oc.get('temperature_2m')) is not None:
                        is_d = True if oc.get('is_day') is None else bool(oc.get('is_day'))
                        otxt, _oic = _om_wmo_info(oc.get('weather_code'), is_day=is_d)
                        owd, ows = _om_wind_pair(oc.get('wind_direction_10m'), oc.get('wind_speed_10m'), oc.get('wind_class'))
                        wx_now = {
                            'source': source,
                            'temp': _om_num_str(oc.get('temperature_2m'), 0, 5),
                            'text': otxt,
                            'wind_dir': owd,
                            'wind_scale': ows,
                            'wind_speed': _om_num_str(oc.get('wind_speed_10m'), 0, 6),
                            'pressure': _om_num_str(oc.get('surface_pressure'), 0, 6),
                            'humidity': _om_num_str(oc.get('relative_humidity_2m'), 0, 4),
                        }
        if wx_now is not None:
            if len(tide_wx_cache) >= 32:
                tide_wx_cache.pop(next(iter(tide_wx_cache)), None)
            tide_wx_cache[sid] = (now_m, wx_now)
            tide_wx_fail.pop(sid, None)
            return wx_now
        if len(tide_wx_fail) >= 32:
            tide_wx_fail.pop(next(iter(tide_wx_fail)), None)
        tide_wx_fail[sid] = now_m
        return fresh

    async def tide_data_api(request):
        if not _plg_on('tide'):
            return _plg_off_resp('潮汐预报插件已关闭')
        cfg = _tide_fast_cached()
        if cfg is None:
            cfg = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _load_tide_cfg)
        sid = str(request.query.get('station') or cfg['active']).strip()
        if not _RE_TIDE_SID.match(sid):
            raise web.HTTPBadRequest()
        st = next((s for s in cfg['stations'] if s['id'] == sid), None) or _BUILTIN_TIDE_BY_ID.get(sid) or {'id': sid, 'name': sid, 'adm': '', 'lat': '', 'lon': ''}
        date_s = str(request.query.get('date') or '').strip()
        day_n = str(request.query.get('day') or '').strip()   # 0–9：从站点当地的今天数第几天（不用问的人自己算日期）
        off_min = _tide_off_min(st)
        now_dt = dt.datetime.now(dt.timezone(dt.timedelta(minutes=off_min)))
        today = now_dt.date()
        if date_s and _RE_TIDE_DATE.match(date_s):
            try:
                day_obj = dt.date.fromisoformat(date_s)
            except ValueError:
                day_obj = today
        else:
            day_obj = today + dt.timedelta(days=int(day_n)) if re.fullmatch(r'[0-9]', day_n) else today
        date_iso = day_obj.isoformat()
        date_ymd = day_obj.strftime('%Y%m%d')
        lu_info = _tide_lunar_info(day_obj)

        host, key = await _tide_qw_creds()
        has_qw = bool(host)
        ckey = (sid, date_iso, has_qw)
        now_m = time.monotonic()
        force = request.query.get('refresh') == '1'
        cached = None if force else tide_data_cache.get(ckey)
        loc_ll = f"{st['lon']},{st['lat']}" if (st.get('lon') and st.get('lat')) else ''
        if cached and (now_m - cached[0]) < cached[1]:
            res_body = dict(cached[2])
            if day_obj == today and loc_ll:
                # Refresh coastal live weather independently every 15 min (QWeather or public forecast fallback)
                res_body['weather'] = await _tide_fetch_wx_now(request.app.get(SESSION), host if has_qw else '', key if has_qw else None, sid, loc_ll, now_m, force=False)
            elif day_obj != today:
                res_body['weather'] = None
            return web.json_response({'ok': True, **res_body}, headers={'Cache-Control': 'no-store'})

        async def _compute_tide() -> dict:
            payload = wx_now = None
            delta_days = (day_obj - today).days
            # QWeather /v7/ocean/tide serves today through +9 days (past dates always error)
            if has_qw and 0 <= delta_days <= 9:
                try:
                    async def _pull_qw(sess):
                        tasks = [weather._get(sess, host, key, '/v7/ocean/tide', {'location': sid, 'date': date_ymd})]
                        if loc_ll:
                            tasks.append(weather._get(sess, host, key, '/v7/astronomy/sun', {'location': loc_ll, 'date': date_ymd}))
                            tasks.append(weather._get(sess, host, key, '/v7/astronomy/moon', {'location': loc_ll, 'date': date_ymd}))
                            if day_obj == today:
                                tasks.append(_tide_fetch_wx_now(sess, host, key, sid, loc_ll, now_m, force=force))
                        return await asyncio.gather(*tasks, return_exceptions=True)

                    app_sess = request.app.get(SESSION)
                    if app_sess is not None:
                        results = await _pull_qw(app_sess)
                    else:
                        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=_get_ssl_ctx()), trust_env=False) as tmp_sess:
                            results = await _pull_qw(tmp_sess)
                    # A missing tide table must not discard valid weather.
                    if len(results) > 3 and isinstance(results[3], dict):
                        wx_now = results[3]
                    jt = results[0] if isinstance(results[0], dict) else {}
                    raw_h = jt.get('tideHourly') if isinstance(jt.get('tideHourly'), list) else []
                    raw_t = jt.get('tideTable') if isinstance(jt.get('tideTable'), list) else []
                    if raw_h or raw_t:
                        hourly = []
                        seen_hrs = set()
                        for i, h_it in enumerate(raw_h[:24]):
                            with contextlib.suppress(Exception):
                                hhmm = _hhmm_from_iso(h_it.get('fxTime')) or f'{i:02d}:00'
                                hr = int(hhmm.split(':')[0])
                                hv = float(h_it.get('height'))
                                if 0 <= hr <= 23 and hr not in seen_hrs and math.isfinite(hv):
                                    seen_hrs.add(hr)
                                    hourly.append({'time': hhmm, 'hour': hr, 'height': round(hv, 2)})
                        hourly.sort(key=lambda x: x['hour'])
                        table = []
                        for t_it in raw_t[:6]:
                            with contextlib.suppress(Exception):
                                ttype = 'H' if str(t_it.get('type') or '').upper() == 'H' else 'L'
                                tm = _hhmm_from_iso(t_it.get('fxTime'))
                                tv = float(t_it.get('height'))
                                if tm and math.isfinite(tv):
                                    table.append({'time': tm, 'height': round(tv, 2), 'type': ttype})
                        table.sort(key=lambda x: x['time'])
                        if not hourly and table:
                            hourly = _synth_hourly_from_table(table)
                        jsun = results[1] if len(results) > 1 and isinstance(results[1], dict) else {}
                        jmoon = results[2] if len(results) > 2 and isinstance(results[2], dict) else {}
                        mp_list = jmoon.get('moonPhase') if isinstance(jmoon.get('moonPhase'), list) else []
                        mp_idx = min(now_dt.hour if day_obj == today else 12, len(mp_list) - 1) if mp_list else 0
                        mp0 = mp_list[mp_idx] if mp_list and isinstance(mp_list[mp_idx], dict) else {}
                        fb_pname, fb_illum, fb_pval = _tide_astro_moon_fallback(lu_info['lunar_day'])
                        sr_hm = _hhmm_from_iso(jsun.get('sunrise'))
                        ss_hm = _hhmm_from_iso(jsun.get('sunset'))
                        if (not sr_hm or not ss_hm) and st.get('lat') and st.get('lon'):
                            _lat_s, _lon_s = _finite_float(st.get('lat')), _finite_float(st.get('lon'))
                            if _lat_s is not None and _lon_s is not None:
                                fb_sr, fb_ss = _sun_hm(_lat_s, _lon_s, day_obj, off_min)
                                sr_hm = sr_hm or fb_sr
                                ss_hm = ss_hm or fb_ss
                        raw_mi = _finite_float(mp0.get('illumination'))
                        raw_mv = _finite_float(mp0.get('value'))
                        payload = {
                            'hourly': hourly,
                            'table': table,
                            'sunrise': sr_hm,
                            'sunset': ss_hm,
                            'moonrise': _hhmm_from_iso(jmoon.get('moonrise')),
                            'moonset': _hhmm_from_iso(jmoon.get('moonset')),
                            'moon_phase': str(mp0.get('name') or '') or fb_pname,
                            'moon_illum': max(0, min(100, int(round(raw_mi)))) if raw_mi is not None else fb_illum,
                            'moon_value': max(0.0, min(1.0, round(raw_mv, 3))) if raw_mv is not None else fb_pval,
                            'weather': wx_now,
                            'offline': False,
                            'source': '和风海洋潮汐',
                        }
                except Exception:
                    payload = None

            old = tide_data_cache.get(ckey) if payload is None else None
            if old and not old[2].get('offline'):
                # 2026-12-23 Claude r108：潮汐表是提前算好的，几小时前取到的同一天照样准。这次没刷新成功就接着用，10 分钟后再试
                # （原来满 6 小时那次没连上，准的表就被离线估算顶掉）
                kept = dict(old[2])
                kept['weather'] = wx_now
                tide_data_cache[ckey] = (time.monotonic(), _TIDE_KEEP_TTL, kept)
                return kept
            if payload is None:
                payload = _offline_tide_payload(st, day_obj, lu_info)
                if day_obj == today and loc_ll:
                    if not has_qw:
                        wx_now = await _tide_fetch_wx_now(request.app.get(SESSION), '', None, sid, loc_ll, now_m, force=force)
                    payload['weather'] = wx_now
            _enrich_tide_metrics(payload, lu_info['lunar_day'])
            body_out = {
                'station': st,
                'utc_off': off_min,
                'date': date_iso,
                'weekday': ['周一', '周二', '周三', '周四', '周五', '周六', '周日'][day_obj.weekday()],
                'lunar': lu_info['lunar_str'],
                'lunar_day': lu_info['lunar_day'],
                'tide_kind': lu_info['tide_kind'],
                **payload,
            }
            ttl = _TIDE_LIVE_TTL if not payload.get('offline') else (_TIDE_OFFLINE_ERR_TTL if has_qw else _TIDE_OFFLINE_NOCRED_TTL)
            if len(tide_data_cache) >= 48 and ckey not in tide_data_cache:
                tide_data_cache.pop(next(iter(tide_data_cache)), None)
            tide_data_cache[ckey] = (time.monotonic(), ttl, body_out)
            return body_out

        # Coalesce concurrent requests for the same (station, date) to avoid duplicate QWeather bursts
        inflight = tide_inflight.get(ckey)
        if inflight is None or inflight.done():
            inflight = asyncio.create_task(_compute_tide())
            tide_inflight[ckey] = inflight
            inflight.add_done_callback(lambda _t, k=ckey, task=inflight: tide_inflight.pop(k, None) if tide_inflight.get(k) is task else None)
        res_body = await asyncio.shield(inflight)
        return web.json_response({'ok': True, **res_body}, headers={'Cache-Control': 'no-store'})

    app.router.add_get('/api/home/tide/config', tide_config_api)
    app.router.add_post('/api/home/tide/config', tide_config_api)
    app.router.add_get('/api/home/tide/stations', tide_stations_api)
    app.router.add_get('/api/home/tide/data', tide_data_api)
    app.router.add_get('/api/home/checkins', checkins_api)
    app.router.add_post('/api/home/checkins', checkins_api)

    # ---- Digital Photo Frame APIs (shared storage via thinksmart_photos) ----
    photo_sum_memo = {'sig': None, 'val': {'count': 0, 'rev': 1, 'fit_mode': 'collage', 'interval': 15, 'active_album': ''}}
    # The sequence starts at the clock: when it began at 0 after a restart of this service, the pages on the
    # screen (which remember the last number they obeyed) ignored the next commands.
    photo_cmd_box = {'seq': int(time.time()), 'action': '', 'album': '', 'at': float('-inf')}

    async def _photos_summary_fast_async():
        if _ts_photos is None:
            return dict(photo_sum_memo['val'])
        idx_p = _ts_photos.photos_root(STATE) / 'index.json'
        try:
            st = idx_p.stat()
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if sig == photo_sum_memo['sig'] and photo_sum_memo['val'] is not None:
            return dict(photo_sum_memo['val'])
        val = await _io(lambda: _ts_photos.state_summary(STATE))
        photo_sum_memo['sig'] = sig
        photo_sum_memo['val'] = val
        return dict(val)

    async def get_photos_playback(request):
        if not _plg_on('photos'):
            return _plg_off_resp('电子相框插件已关闭')
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装', 'photos': [], 'albums': []}, status=503)
        alb = (request.query.get('album') or '').strip()[:32]
        res = await _io(lambda: _ts_photos.list_playback(STATE, album_override=alb))
        return web.json_response(res, headers={'Cache-Control': 'no-cache'})

    async def _photo_io(fn):
        return await asyncio.get_running_loop().run_in_executor(_PHOTO_POOL, fn)

    async def _photo_bg_io(fn):
        return await asyncio.get_running_loop().run_in_executor(_PHOTO_BG_POOL, fn)

    async def get_photo_file(request):
        if not _plg_on('photos') or _ts_photos is None:
            raise web.HTTPNotFound()
        pid = request.match_info.get('id', '')
        thumb = request.query.get('thumb') == '1' or request.query.get('size') == 'thumb'
        local_fp = _ts_photos.resolve_photo_file(pid, thumb=thumb, home_state=STATE)
        inm = request.headers.get('If-None-Match')
        if local_fp is not None and inm:
            try:
                st = local_fp.stat()
                loc_etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
                if etag_matches(inm, loc_etag):
                    return web.Response(status=304, headers={'ETag': loc_etag, 'Cache-Control': 'public, max-age=86400, immutable'})
            except OSError:
                pass
        runner = _io if local_fp is not None else _photo_io
        try:
            loaded = await runner(lambda: _ts_photos.load_photo_media(pid, thumb=thumb, home_state=STATE))
        except _ts_photos.PhotoError as e:
            return web.Response(status=e.status, text=e.message)
        except Exception:
            return web.Response(status=502, text='NAS 照片暂时无法读取')
        if loaded is None:
            raise web.HTTPNotFound()
        raw, etag, meta, is_remote = loaded
        cc = 'public, max-age=600' if is_remote else 'public, max-age=86400, immutable'
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers={'ETag': etag, 'Cache-Control': cc})
        hdrs = {
            'ETag': etag,
            'Cache-Control': cc,
            'X-Content-Type-Options': 'nosniff',
        }
        if meta:
            if meta.get('w'):
                hdrs['X-Photo-W'] = str(meta['w'])
            if meta.get('h'):
                hdrs['X-Photo-H'] = str(meta['h'])
            if meta.get('orientation'):
                hdrs['X-Photo-Ori'] = str(meta['orientation'])
            if meta.get('bg_color'):
                hdrs['X-Photo-Bg'] = str(meta['bg_color'])
            if meta.get('taken_at'):
                hdrs['X-Photo-Taken'] = str(meta['taken_at'])
        return web.Response(body=raw, content_type='image/webp', headers=hdrs)

    async def post_photo_prefetch(request):
        if not _plg_on('photos'):
            return _plg_off_resp('电子相框插件已关闭')
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装'}, status=503)
        body = await body_of(request, 8192)
        raw_ids = body.get('ids') if isinstance(body.get('ids'), list) else []
        wait_first = bool(body.get('wait_first', False))
        runner = _photo_io if wait_first else _io
        try:
            res = await runner(lambda: _ts_photos.prefetch_photos(raw_ids, home_state=STATE, wait_first=wait_first))
        except _ts_photos.PhotoError as e:
            return web.json_response({'ok': False, 'error': e.message}, status=e.status)
        except Exception as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=500)
        return web.json_response(res, headers={'Cache-Control': 'no-cache'})

    async def post_photo_favorite(request):
        if not _plg_on('photos'):
            return _plg_off_resp('电子相框插件已关闭')
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装'}, status=503)
        body = await body_of(request, 2048)
        pid = str(body.get('id') or '').strip().lower()
        fav = bool(body.get('favorite', True))
        try:
            res = await _io(lambda: _ts_photos.update_photos([pid], {'favorite': fav}, home_state=STATE))
        except _ts_photos.PhotoError as e:
            return web.json_response({'ok': False, 'error': e.message}, status=e.status)
        if int(res.get('updated') or 0) == 0:
            return web.json_response({'ok': False, 'error': '照片不存在或已删除'}, status=404)
        _forget_state()
        return web.json_response({'ok': True, 'id': pid, 'favorite': fav, 'rev': res.get('rev')})

    async def post_photo_hide(request):
        if not _plg_on('photos'):
            return _plg_off_resp('电子相框插件已关闭')
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装'}, status=503)
        body = await body_of(request, 2048)
        pid = str(body.get('id') or '').strip().lower()
        hid = bool(body.get('hidden', True))
        try:
            res = await _io(lambda: _ts_photos.update_photos([pid], {'hidden': hid}, home_state=STATE))
        except _ts_photos.PhotoError as e:
            return web.json_response({'ok': False, 'error': e.message}, status=e.status)
        if int(res.get('updated') or 0) == 0:
            return web.json_response({'ok': False, 'error': '照片不存在或已删除'}, status=404)
        _forget_state()
        return web.json_response({'ok': True, 'id': pid, 'hidden': hid, 'rev': res.get('rev')})

    async def post_photo_settings(request):
        if not _plg_on('photos'):
            return _plg_off_resp('电子相框插件已关闭')
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装'}, status=503)
        body = await body_of(request, 4096)
        try:
            res = await _io(lambda: _ts_photos.update_settings(body, home_state=STATE))
        except _ts_photos.PhotoError as e:
            return web.json_response({'ok': False, 'error': e.message}, status=e.status)
        _forget_state()
        return web.json_response({'ok': True, 'settings': res.get('settings'), 'rev': res.get('rev')})

    async def post_photo_tool(request):
        internal(request)
        if not _plg_on('photos'):
            return web.json_response({'ok': False, 'disabled': True, 'text': '电子相框插件已在「设置 → 插件中心」关闭，如需使用请先在设置或管理后台重新开启。'})
        if _ts_photos is None:
            return web.json_response({'ok': False, 'text': '电子相框模块还没有安装'})
        body = await body_of(request, 4096)
        raw_act = str(body.get('action') or 'open').strip().lower()
        act_map = {
            '打开': 'open', '开始': 'open', '播放': 'open', '看照片': 'open', '电子相框': 'open', '相框': 'open',
            '关闭': 'close', '退出': 'close', '返回': 'close', '关掉': 'close',
            '下一张': 'next', '换一张': 'next', '切换': 'next', '下张': 'next',
            '上一张': 'prev', '上张': 'prev', '前一张': 'prev',
            '暂停': 'pause', '停一下': 'pause', '定格': 'pause',
            '继续': 'resume', '继续播放': 'resume', '恢复': 'resume',
            '切换相册': 'album', '相册': 'album',
            '状态': 'status', '查询': 'status', '有几张': 'status',
        }
        act = act_map.get(raw_act, raw_act)
        alb_q = str(body.get('album') or '').strip()[:32]
        lib = await _io(lambda: _ts_photos.list_playback(STATE))
        vis_cnt = int(lib.get('total_visible') or 0)
        albums = lib.get('albums') or []

        if act == 'status':
            if vis_cnt <= 0:
                return web.json_response({'ok': True, 'text': '相框里还没有照片，可以在手机管理后台的电子相框页面上传照片。'})
            alb_names = '、'.join(a['name'] for a in albums if a.get('count', 0) > 0) or '家庭相册'
            return web.json_response({'ok': True, 'text': f'电子相框里共有 {vis_cnt} 张照片，包含相册：{alb_names}。'})

        chosen_album = str((lib.get('settings') or {}).get('active_album') or '') if act == 'open' else ''
        chosen_label = ''
        if act == 'album' or (act == 'open' and alb_q):
            alb_low = alb_q.lower()
            if alb_low in ('全部', '所有', 'all', ''):
                chosen_album = ''
                chosen_label = '全部照片'
            elif alb_low in ('收藏', '精选', '喜欢', '我的收藏', '__fav__', 'fav'):
                chosen_album = '__fav__'
                chosen_label = '精选收藏'
            else:
                match = next((a for a in albums if str(a['id']).lower() == alb_low or str(a['name']).lower() == alb_low), None)
                if match is None:
                    match = next((a for a in albums if alb_low in str(a['name']).lower()), None)
                if match is None:
                    avail = '、'.join(a['name'] for a in albums) or '家庭相册'
                    return web.json_response({'ok': False, 'text': f'没有找到叫「{alb_q}」的相册，目前有：{avail}。'})
                chosen_album = match['id']
                chosen_label = match['name']
            # Do not switch to an empty album: the choice is saved, the frame and the screensaver would stay without photos.
            if chosen_album:
                n_in = int(lib.get('favorite_count') or 0) if chosen_album == '__fav__' else int(match.get('count') or 0)
                if n_in <= 0:
                    return web.json_response({'ok': False, 'text': '还没有收藏的照片。看照片时点一下屏幕，再点收藏就有了。' if chosen_album == '__fav__'
                                              else f'「{chosen_label}」里还没有照片，先不切换。'})
            try:
                await _io(lambda: _ts_photos.update_settings({'active_album': chosen_album}, home_state=STATE))
            except _ts_photos.PhotoError as e:
                return web.json_response({'ok': False, 'text': e.message}, status=e.status)

        if act not in ('open', 'close', 'next', 'prev', 'pause', 'resume', 'album'):
            return web.json_response({'ok': False, 'text': f'不支持的相框操作：{raw_act}'}, status=400)
        if act in ('next', 'prev') and len(lib.get('photos') or []) < 2:
            return web.json_response({'ok': False, 'text': '现在放的相册里只有一张照片，没有可以换的。' if lib.get('photos') else '现在放的相册里还没有照片。'})

        photo_cmd_box['seq'] += 1
        photo_cmd_box['action'] = 'open' if act == 'album' else act
        photo_cmd_box['album'] = chosen_album
        photo_cmd_box['at'] = time.monotonic()
        _forget_state()

        if act == 'open':
            if vis_cnt <= 0:
                return web.json_response({'ok': True, 'text': '已打开电子相框，不过里面还没有照片，可以在管理后台上传。'})
            extra = f'，当前播放{chosen_label}' if chosen_label else ''
            return web.json_response({'ok': True, 'text': f'好的，已打开电子相框{extra}。'})
        if act == 'album':
            return web.json_response({'ok': True, 'text': f'好的，已切换到「{chosen_label}」并打开相框。'})
        if act == 'close':
            return web.json_response({'ok': True, 'text': '好的，已退出电子相框。'})
        if act == 'next':
            return web.json_response({'ok': True, 'text': '好的，已切换到下一张照片。'})
        if act == 'prev':
            return web.json_response({'ok': True, 'text': '好的，已切回上一张照片。'})
        if act == 'pause':
            return web.json_response({'ok': True, 'text': '好的，已暂停照片轮播。'})
        return web.json_response({'ok': True, 'text': '好的，继续轮播照片。'})

    nas_auto_task = {'t': None}

    async def _boot_nas_photo_sync(_app_inst):
        if _ts_photos is None or STATE != Path('/var/lib/thinksmart-home'):
            return
        async def _nas_loop():
            await asyncio.sleep(10.0)
            did_boot_opt = False
            last_nas_check = -600.0
            while True:
                if _plg_on('photos'):
                    if not did_boot_opt:
                        did_boot_opt = True
                        # 1. Boot maintenance: re-optimize any oversized local photos once
                        with contextlib.suppress(Exception):
                            opt = await _photo_bg_io(lambda: _ts_photos.optimize_existing_local_photos(STATE))
                            if opt.get('optimized'):
                                _forget_state()
                    # 2. Ultra-lightweight 30s watcher: any raw image copied to photos/import/ or photos/ is auto-oriented & compressed to native WebP
                    with contextlib.suppress(Exception):
                        if await _photo_bg_io(lambda: _ts_photos.has_local_inbox_files(STATE)):
                            imp = await _photo_bg_io(lambda: _ts_photos.ingest_local_inbox(STATE))
                            if imp.get('imported'):
                                _forget_state()
                    # 3. Scheduled NAS auto-sync check every 10 minutes
                    now_m = time.monotonic()
                    if (now_m - last_nas_check) >= 600.0:
                        last_nas_check = now_m
                        with contextlib.suppress(Exception):
                            snap = await _photo_bg_io(lambda: _ts_photos.get_nas_poll_state(STATE))
                            nas = snap.get('nas') or {}
                            hrs = int(nas.get('auto_sync_hours') or 0)
                            if nas.get('enabled') and nas.get('host') and hrs > 0:
                                last_at = int(nas.get('last_sync_at') or 0)
                                interval_s = 1800 if nas.get('last_sync_ok') is False else (hrs * 3600)
                                if (time.time() - last_at) >= interval_s:
                                    await _photo_bg_io(lambda: _ts_photos.sync_nas_blocking(STATE))
                                    _forget_state()
                await asyncio.sleep(30.0)
        nas_auto_task['t'] = asyncio.create_task(_nas_loop())

    async def _stop_nas_photo_sync(_app_inst):
        t = nas_auto_task.get('t')
        if t is not None:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    app.on_startup.append(_boot_nas_photo_sync)
    app.on_cleanup.append(_stop_nas_photo_sync)

    immich_auto_task = {'t': None}

    async def _boot_immich_sync(_app_inst):
        if _ts_photos is None or STATE != Path('/var/lib/thinksmart-home'):
            return

        def _run(loop, finished):
            with contextlib.suppress(Exception):
                _ts_photos.sync_immich(STATE, automatic=True, keep_going=lambda: _plg_on('photos'))
            with contextlib.suppress(RuntimeError):     # the loop is closed when the service is stopping
                loop.call_soon_threadsafe(finished.set)

        async def _immich_loop():
            # Apart from the NAS loop: the first sync of a big album takes half an hour. The thread is a daemon so
            # that it cannot hold up a restart; what it has saved by then stays, the next run fetches the rest.
            await asyncio.sleep(20.0)
            while True:
                with contextlib.suppress(Exception):
                    if _plg_on('photos') and await _io(lambda: _ts_photos.immich_due(STATE)):
                        finished = asyncio.Event()
                        threading.Thread(target=_run, args=(asyncio.get_running_loop(), finished), name='home-immich', daemon=True).start()
                        await finished.wait()
                        _forget_state()
                await asyncio.sleep(30.0)
        immich_auto_task['t'] = asyncio.create_task(_immich_loop())

    async def _stop_immich_sync(_app_inst):
        t = immich_auto_task.get('t')
        if t is not None:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    app.on_startup.append(_boot_immich_sync)
    app.on_cleanup.append(_stop_immich_sync)

    async def post_photo_sync(request):
        internal(request)
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装'}, status=503)
        if not _plg_on('photos'):
            return web.json_response({'ok': False, 'plugin_disabled': 'photos', 'error': '电子相框插件未开启'}, status=409)
        cur_st = await _io(lambda: _ts_photos.get_sync_status(STATE))
        if isinstance(cur_st, dict) and cur_st.get('running'):
            return web.json_response({'ok': False, 'busy': True, 'error': 'NAS 正在同步中，请稍候'}, status=409)
        try:
            # Run on _PHOTO_POOL (not single-worker _PHOTO_BG_POOL) so background tasks never head-of-line block
            # incoming sync calls; sync_nas_blocking() enforces cross-process mutual exclusion via non-blocking flock.
            res = await _photo_io(lambda: _ts_photos.sync_nas_blocking(STATE, prefetch_after=False))
            _forget_state()
            ok_sync = bool(res.get('ok', True)) if isinstance(res, dict) else True
            msg_sync = str((res or {}).get('message') or ('NAS 照片同步完成' if ok_sync else 'NAS 照片同步未完全成功')) if isinstance(res, dict) else 'NAS 照片同步完成'
            payload: dict[str, object] = {
                'ok': ok_sync,
                'added': int((res or {}).get('added', 0)) if isinstance(res, dict) else 0,
                'removed': int((res or {}).get('pruned', (res or {}).get('removed', 0))) if isinstance(res, dict) else 0,
                'total': int((res or {}).get('total', 0)) if isinstance(res, dict) else 0,
                'message': msg_sync,
            }
            if not ok_sync:
                payload['error'] = msg_sync
                st_fail = 507 if ('上限' in msg_sync or '空间' in msg_sync) else 502
                return web.json_response(payload, status=st_fail)
            return web.json_response(payload)
        except Exception as exc:
            st_err = int(getattr(exc, 'status', 502) or 502)
            if not (400 <= st_err < 600):
                st_err = 502
            err_txt = str(exc or '').strip()
            msg = err_txt if err_txt.startswith('NAS ') else f'NAS 同步失败：{err_txt}'
            out_err: dict[str, object] = {'ok': False, 'error': msg}
            if st_err == 409 and '正在同步' in err_txt:
                out_err['busy'] = True
            return web.json_response(out_err, status=st_err)

    app.router.add_get('/api/home/photos', get_photos_playback)
    app.router.add_get('/api/home/photos/file/{id}', get_photo_file)
    app.router.add_post('/api/home/photos/prefetch', post_photo_prefetch)
    app.router.add_post('/api/home/photos/favorite', post_photo_favorite)
    app.router.add_post('/api/home/photos/hide', post_photo_hide)
    app.router.add_post('/api/home/photos/settings', post_photo_settings)
    app.router.add_post('/api/home/photos/tool', post_photo_tool)
    app.router.add_post('/api/home/photos/sync', post_photo_sync)
    async def preflight(_request):
        return web.Response(status=204)

    for path in (
        '/api/home/inbox', '/api/home/inbox/ack', '/api/home/orient', '/api/home/messages/play',
        '/api/home/config', '/api/home/cities/search', '/api/home/state', '/api/home/weather', '/api/home/weather/detail', '/api/home/alarms',
        '/api/home/countdowns', '/api/home/countdowns/convert', '/api/home/dict', '/api/home/fx', '/api/home/vocab', '/api/home/schedules', '/api/home/worldclock', '/api/home/tide/config', '/api/home/tide/stations', '/api/home/tide/data', '/api/home/checkins',
        '/api/home/photos', '/api/home/photos/prefetch', '/api/home/photos/favorite', '/api/home/photos/hide', '/api/home/photos/settings',
        '/api/home/muse/card/action', '/api/home/muse/family',
    ):
        app.router.add_route('OPTIONS', path, preflight)
    if _ts_ha is not None:
        _ts_ha.register_home_routes(app, state_dir=STATE, plg_on=_plg_on, internal_check=internal, body_of=body_of, io_runner=_io, static_file=static_file)
    return app


if __name__ == '__main__':
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s home: %(message)s')
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    web.run_app(make_app(), host='127.0.0.1', port=PORT, access_log=None, print=None, shutdown_timeout=4.0)
