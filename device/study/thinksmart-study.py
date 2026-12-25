#!/opt/thinksmart-addons/venv/bin/python
"""ThinkSmart View study companion: while switched on, glance at the child once a minute and
gently remind them (in XiaoZhi's voice) about posture, eye distance, phone/toys, dozing off or
drifting attention.

Pipeline (nothing is stored except text results):
  camera   a burst of 3 JPEGs 4 s apart (burst_frames / burst_gap) borrowed from thinksmart-intercom
           (ws://127.0.0.1:18091/ws; the camera helper runs ~10 s and stops again when we disconnect),
           so a one-moment action (picking up a pencil, glancing up) is not taken for a habit;
           lens cover closed -> skip
  judge    the picture is sealed end to end (SHAKE256 stream + HMAC-SHA256, shared secret) and sent
           through the owner's Mac gateway to a local Qwen3-VL-8B (study-vision/vision_bridge.py)
  decide   an issue must show up in N consecutive checks; per-issue cooldown and a minimum gap
  speak    phrases are synthesised once with the same TTS / voice as XiaoZhi and cached; never while
           XiaoZhi is in a conversation, during an intercom call or AirPlay mirroring; music pauses
           for the reminder and resumes afterwards
Switch: manual only (the 「学习陪伴」 button on the XiaoZhi home page), with a safety auto-off after
auto_off_hours (default 3) so the camera is never left sampling all night by accident.
State: /var/lib/thinksmart-study/{config.json,secret,voice/,log/YYYY-MM-DD.jsonl}
API (loopback; CORS only for the kiosk pages on :8090/:8092): GET /api/study, POST /api/study/toggle
{"enabled": bool}, POST /api/study/config, POST /api/study/check-now
Parent page (home LAN, http://<device>:8094/): /usr/local/share/thinksmart-study/parent.html with
GET /api/parent/state, /api/parent/day?date=YYYY-MM-DD, /api/parent/days?n=14 and
POST /api/parent/toggle (same-origin only: needs header X-Study-Parent: 1 + JSON, which a foreign
page cannot send without a CORS preflight we never grant). Text results only - no pictures exist.

Round 109 additions (loopback only):
  GET/POST /api/study/focus  pomodoro focus timer {"action": "start", "minutes": 25, "break_minutes": 5,
           "with_study": true} / {"action": "stop"}; switches the companion on for the focus period
           (and back off afterwards if it switched it on), reminds by voice when focus / break end;
           focus sessions are logged as focus_* events and summarised for the parent page.
  POST /api/voice/say        {"text": "..."} the one shared voice channel for other local services
           (message board read-out): needs header X-TS-Internal: 1 and no Origin, so no web page can
           use it; same rules as reminders (never over XiaoZhi / a call / AirPlay, music paused).
"""
import asyncio
import base64
import contextlib
import datetime as dt
import errno
import fcntl
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import math
import os
import re
import socket
import stat
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote as url_quote, urlsplit
from zoneinfo import ZoneInfo

if os.path.isdir('/usr/lib/python3/dist-packages') and '/usr/lib/python3/dist-packages' not in sys.path:
    sys.path.append('/usr/lib/python3/dist-packages')

import aiohttp
from aiohttp import web
from thinksmart_chat import prepare_chat
from thinksmart_http import accepts_gzip, etag_matches

try:
    from thinksmart_display import send_preview as _send_display_preview
except Exception:
    _send_display_preview = None
for _tz_dir in ('/usr/local/bin', str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / 'system' / 'bin')):
    if os.path.isdir(_tz_dir) and _tz_dir not in sys.path:
        sys.path.append(_tz_dir)
try:
    import thinksmart_tz as _tz_mod
except Exception:
    _tz_mod = None
try:
    import thinksmart_study_local as _study_local
except Exception:
    _study_local = None

STATE = Path(os.environ.get('STATE_DIRECTORY', '/var/lib/thinksmart-study'))
_ORIG_CLIENT_SESSION = aiohttp.ClientSession
_SHARED_SSL_CTX = None


def _get_ssl_ctx():
    global _SHARED_SSL_CTX
    if _SHARED_SSL_CTX is None:
        import ssl
        _SHARED_SSL_CTX = ssl.create_default_context()
    return _SHARED_SSL_CTX
CONFIG_PATH = STATE / 'config.json'
BASELINE_PATH = STATE / 'baseline.json'
SECRET_PATH = STATE / 'secret'
VOICE_DIR = STATE / 'voice'
LOG_DIR = STATE / 'log'
ALS_PATH = Path('/run/user/1000/thinksmart-als.json')
HUB_CFG_DEFAULT = Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/data/.config.yaml')
LOW_LIGHT_LUX = 1.2
LOW_LIGHT_COOLDOWN = 1800
LOW_LIGHT_PHRASE = '书桌光线有点暗啦，记得把台灯打开保护眼睛哦。'
RUN = Path('/run/user/1000')
_DEFAULT_RUN = RUN
_PLAY_ENV = dict(os.environ, XDG_RUNTIME_DIR=str(RUN), PULSE_SERVER=f'unix:{RUN}/pulse/native')
INTERCOM_WS = 'http://127.0.0.1:18091/ws'
CLIENT_EVENTS = 'http://127.0.0.1:8090/events'
MUSIC = 'http://127.0.0.1:8091/api/music'
PORT = 8093
PARENT_PORT = 8094                       # parent page on the home LAN
PARENT_PAGE = Path('/usr/local/share/thinksmart-study/parent.html')
PARENT_ICONS = {'favicon.svg': 'image/svg+xml', 'apple-touch-icon.png': 'image/png'}  # next to parent.html
FOCUS_PATH = STATE / 'focus.json'          # round 109: running pomodoro survives a service restart
FOCUS_STALE = 600                          # a focus/break that ended >10 min ago (service was down) ends silently
TIMESYNC_FLAG = Path('/run/systemd/timesync/synchronized')
UPTIME_PATH = Path('/proc/uptime')


def _boot_clock_unsynced() -> bool:
    if TIMESYNC_FLAG.exists():
        return False
    if TIMESYNC_FLAG.parent.exists() and STATE == Path('/var/lib/thinksmart-study'):
        return True
    try:
        up = float(UPTIME_PATH.read_text(encoding='ascii').split()[0])
        return 0.0 <= up < 90.0
    except (OSError, ValueError, IndexError):
        return False
VOICE_DYNAMIC_DAYS = 3                     # synthesized one-off texts (messages) are pruned after this
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
DISTRACTED = {'sleep', 'phone', 'playing', 'focus'}   # a present check with none of these = focused
LOG = logging.getLogger('study')

_LAST_TRIM_MONO = 0.0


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

_INIT_LOCAL_TZ = _tz_mod.get_local_tz() if _tz_mod is not None else ZoneInfo('Asia/Shanghai')
LOCAL_TZ = _INIT_LOCAL_TZ


def _local_tz():
    if LOCAL_TZ is not _INIT_LOCAL_TZ:
        return LOCAL_TZ
    return _tz_mod.get_local_tz() if _tz_mod is not None else LOCAL_TZ
ACTIVITIES = {'studying', 'reading', 'phone', 'playing', 'daydreaming', 'sleeping', 'absent', 'other'}
POSTURES = {'good', 'slouch', 'lying', 'tilted', 'unknown'}
ENGINES = ('mac', 'local', 'hybrid', 'cloud_hybrid')

DEFAULTS = {
    'enabled': False,                    # manual switch (home page button)
    'enabled_at': 0,                     # wall clock when switched on
    'auto_off_hours': 3,                 # safety: switch itself off after this long (0 = never)
    'interval': 90,                      # seconds between checks
    'burst_frames': 3,                   # frames per check (1-4), judged together in time order
    'burst_gap': 2.5,                    # seconds between the frames of one check
    'cooldown': 300,                     # same reminder at most once per this many seconds
    'min_gap': 75,                       # any two reminders at least this far apart
    'vision_url': '',                    # http://<gateway>/<token>/study/v1
    'tts_url': '',                       # http://<gateway>/<token>/tts  (same voice as XiaoZhi)
    'voice': 'xiaohe',
    'engine': 'mac',                     # 'local' | 'hybrid' (本机+Mac) | 'cloud_hybrid' (本机+复用云端大模型) | 'mac' (兼容)
    'hybrid_vlm_every': 4,               # 混合模式下每 N 次在座巡检触发 1 次大模型语义复核 (0=仅疑点触发)
    'local_emotion': True,               # 本机/混合模式下是否启用 HSEmotion 情绪与愉悦度识别
    'cloud_llm_entry': '',               # cloud_hybrid 模式下可选指定 xiaozhi-hub 的 LLM 节点名；留空=跟随小智当前大模型
}

PROMPT = """你是陪伴孩子学习的助手，正在通过书桌上正对孩子的摄像头查看孩子的学习状态。
只输出一个 JSON 对象，不要输出任何其他文字：
{{"present": 书桌前有没有孩子(true/false),
 "posture": "good"(坐姿端正) / "slouch"(明显驼背、弯腰) / "lying"(趴在桌上) / "tilted"(身体或头明显歪斜) / "unknown"(看不清),
 "too_close": 眼睛离书本或桌面明显过近(少于一拳到一尺)时为 true,
 "activity": "studying"(写作业) / "reading"(看书) / "phone"(看或玩手机、平板) / "playing"(玩玩具或其他东西) / "daydreaming"(发呆、东张西望) / "sleeping"(闭眼、睡着) / "absent"(人不在) / "other",
 "focused": 是否在专心学习(true/false),
 "note": 不超过 20 个字描述你看到的情况}}
判断要保守：不要把拿文具、正常低头写字、短暂抬头，或相机偏低、设备放在书桌左/右一侧造成的侧向透视当成问题。
只有能清楚辨认手机/玩具并持续使用时才判 phone/playing；不要猜测看不清的物体。
看不清或被裁切时用 posture=unknown、activity=other，不要假装确认了正在学习。
单目画面不能精确测量厘米；只有眼睛和书本都清楚且明显贴近时才判 too_close。
{frames}{extra}"""

FRAMES_ONE = '只根据这张图片判断。\n'
FRAMES_MANY = ('上面是按时间先后、每隔约 {gap} 秒连拍的 {n} 张照片。综合这几张判断孩子这段时间的状态：'
               '只有在大多数照片里都持续出现的情况才算（例如每张都在玩手机、每张都趴着）；'
               '只在一张里出现的一瞬间动作（拿起文具、抬头、伸手、转头）不算问题。\n')


def build_prompt(n, gap, extra=''):
    frames = FRAMES_MANY.format(n=n, gap=round(gap)) if n > 1 else FRAMES_ONE
    extra_s = f'{extra.strip()}\n' if isinstance(extra, str) and extra.strip() else ''
    return PROMPT.format(extra=extra_s, frames=frames)


# issue -> (consecutive checks needed, phrases)
ISSUES = {
    'sleep':   (2, ['是不是有点累了？站起来活动一下再继续吧。', '困了的话，先伸个懒腰、喝口水再学习哦。']),
    'phone':   (2, ['先把手机放一放，专心写完作业再玩吧。', '手机先休息一下，作业写完再看哦。']),
    'playing': (2, ['先专心学习，学完再玩哦。', '东西先放一边，我们专心写作业吧。']),
    'eyes':    (2, ['眼睛离桌面远一点，保护好视力哦。', '头抬高一点，眼睛离书本一尺远哦。']),
    'posture': (2, ['坐姿要端正哦，把背挺直一点。', '小提醒：坐直一点，身体会更舒服哦。']),
    'focus':   (3, ['注意力回来啦，加油继续学习！', '专心一点哦，你可以的，加油！']),
}
# 2026-12-01 Claude：看图只走家里的 Mac（孩子隐私，不走备用）。
# Mac 不在线就不开学习陪伴并说明原因；开着的时候断了，只说一次，Mac 回来后自动继续。
MAC_OFFLINE_SWITCH = 'Mac 现在不在线，学习陪伴要用 Mac 看图，暂时开不了。'
MAC_OFFLINE_PAUSE = 'Mac 现在连不上，学习陪伴先暂停看图，Mac 回来后会自动继续。'
LOCAL_UNAVAILABLE_SWITCH = '大屏上还没装离线看图，先在后台的系统更新里装上，或者改用家里的 Mac 看图。'
MAC_PROBE_TIMEOUT = float(os.environ.get('STUDY_MAC_PROBE_TIMEOUT', '3.0'))
SWITCH_PHRASES = {'on': '学习陪伴已开启，加油哦！', 'off': '学习陪伴已关闭，辛苦啦！',
                  'auto_off': '学习陪伴已经开了很久，先自动关闭啦，休息一下吧。'}
KIOSK_ORIGINS = ('http://127.0.0.1:8090', 'http://127.0.0.1:8092', 'http://127.0.0.1:18090', 'http://127.0.0.1:18092',
                 'http://localhost:8090', 'http://localhost:8092', 'http://localhost:18090', 'http://localhost:18092')
ISSUE_NAMES = {'sleep': '犯困', 'phone': '玩手机', 'playing': '玩东西', 'eyes': '离太近',
               'posture': '坐姿', 'focus': '走神'}
FOCUS_BREAK_OVER = '休息结束啦，准备好了就开始下一轮专注吧。'


def focus_start_phrase(minutes):
    return f'好的，开始专注{minutes}分钟，加油！'


def focus_done_phrase(break_minutes):
    return f'专注完成啦！站起来看看窗外，休息{break_minutes}分钟吧。' if break_minutes else '专注完成啦，辛苦啦！'


def _focus_minutes(value, hi=180):
    return value if type(value) is int and 0 <= value <= hi else 0


# ---- config / secret -------------------------------------------------------------------
_CONFIG_CACHE = (None, None)


def _harden_private_dir(d):
    with contextlib.suppress(OSError):
        pst = os.lstat(d)
        # 带粘滞位的是公用目录（/tmp），不收紧（2026-11-25 Claude）
        if stat.S_ISDIR(pst.st_mode) and not pst.st_mode & stat.S_ISVTX and (pst.st_mode & 0o077) != 0 and pst.st_uid == os.getuid():
            os.chmod(d, 0o700)


def _read_regular_bytes(path, max_bytes=4 * 1024 * 1024, private=False):
    if private:
        _harden_private_dir(path.parent)
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            raise OSError('Not a regular bounded file')
        if private and (st.st_mode & 0o077) != 0 and st.st_uid == os.getuid():
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
        chunks = []
        rem = max_bytes + 1
        while rem > 0:
            b = os.read(fd, min(65536, rem))
            if not b:
                break
            chunks.append(b)
            rem -= len(b)
        raw = b''.join(chunks)
        if len(raw) > max_bytes:
            raise OSError('File exceeds max_bytes')
        return (st.st_ino, st.st_mtime_ns, st.st_size), raw
    finally:
        os.close(fd)


def _read_regular_text(path, max_bytes=4 * 1024 * 1024, private=False):
    _, raw = _read_regular_bytes(path, max_bytes, private=private)
    return raw.decode('utf-8')


async def _bounded_json(r, max_bytes=262144):
    content = getattr(r, 'content', None)
    if content is not None and hasattr(content, 'iter_chunked') and not type(content).__module__.startswith('unittest.mock'):
        buf = bytearray()
        async for chunk in content.iter_chunked(min(65536, max_bytes + 1)):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError('JSON response exceeds maximum size')
        return json.loads(bytes(buf).decode('utf-8'))
    if content is not None and callable(getattr(content, 'read', None)):
        raw = await content.read(max_bytes + 1)
        if isinstance(raw, (bytes, bytearray)):
            if len(raw) > max_bytes:
                raise ValueError('JSON response exceeds maximum size')
            return json.loads(raw.decode('utf-8'))
    return await r.json()


_PRE_NTP_PENDING = False


def load_config():
    global _CONFIG_CACHE, _PRE_NTP_PENDING
    cfg = dict(DEFAULTS)
    try:
        st = os.lstat(CONFIG_PATH)
        if not stat.S_ISREG(st.st_mode):
            raise OSError('Refusing non-regular config')
        sig = (str(CONFIG_PATH), st.st_ino, st.st_mtime_ns, st.st_size)
        if _CONFIG_CACHE[0] == sig:
            raw = _CONFIG_CACHE[1]
        else:
            raw = json.loads(_read_regular_text(CONFIG_PATH, 262144, private=True))
            if isinstance(raw, dict):
                raw = {k: v for k, v in raw.items() if k in DEFAULTS}
            else:
                raw = {}
            _CONFIG_CACHE = (sig, raw)
        cfg.update(raw)
    except (OSError, ValueError):
        _CONFIG_CACHE = (None, None)
    for key, lo, hi in (('interval', 30, 600), ('cooldown', 60, 3600), ('min_gap', 30, 1800),
                        ('auto_off_hours', 0, 12), ('burst_frames', 1, 4), ('hybrid_vlm_every', 0, 20)):
        value = cfg[key]
        if type(value) is not int or not lo <= value <= hi:
            cfg[key] = DEFAULTS[key]
    if cfg.get('engine') not in ENGINES:
        cfg['engine'] = DEFAULTS['engine']
    if type(cfg.get('local_emotion')) is not bool:
        cfg['local_emotion'] = DEFAULTS['local_emotion']
    if type(cfg['burst_gap']) not in (int, float) or not math.isfinite(cfg['burst_gap']) or not 1 <= cfg['burst_gap'] <= 8:
        cfg['burst_gap'] = DEFAULTS['burst_gap']
    if type(cfg['enabled']) is not bool:
        cfg['enabled'] = False
    _PRE_NTP_PENDING = bool(
        cfg['enabled'] and type(cfg['enabled_at']) in (int, float)
        and math.isfinite(cfg['enabled_at']) and cfg['enabled_at'] > time.time() + 120
    )
    if (not cfg['enabled'] or type(cfg['enabled_at']) not in (int, float)
            or not math.isfinite(cfg['enabled_at'])
            or not 0 < cfg['enabled_at'] <= time.time() + 120):
        cfg['enabled_at'], cfg['enabled'] = 0, False
    for key in ('vision_url', 'tts_url', 'voice', 'cloud_llm_entry'):
        if not isinstance(cfg[key], str):
            cfg[key] = DEFAULTS[key]
    return cfg


def _config_lock_cm():
    @contextlib.contextmanager
    def _cm():
        CONFIG_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_p = CONFIG_PATH.with_name('.config.json.lock')
        fd = os.open(lock_p, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    return _cm()


def save_config(cfg):
    global _CONFIG_CACHE
    CONFIG_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = CONFIG_PATH.parent / f'.{CONFIG_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp'
    created = False
    try:
        if CONFIG_PATH.is_symlink():
            raise OSError('Refusing symlink config path')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        created = True
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(json.dumps(cfg, ensure_ascii=False, indent=1))
            f.flush()
            os.fsync(f.fileno())
        if CONFIG_PATH.is_symlink():
            raise OSError('Refusing symlink config path')
        os.replace(tmp, CONFIG_PATH)
        created = False
    finally:
        if created:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    try:
        st = CONFIG_PATH.stat()
        _CONFIG_CACHE = ((str(CONFIG_PATH), st.st_ino, st.st_mtime_ns, st.st_size),
                         {k: v for k, v in cfg.items() if k in DEFAULTS})
    except OSError:
        _CONFIG_CACHE = (None, None)


_BASELINE_CACHE = (None, None)


def load_baseline():
    global _BASELINE_CACHE
    try:
        st = os.lstat(BASELINE_PATH)
        if not stat.S_ISREG(st.st_mode):
            _BASELINE_CACHE = (None, None)
            return None
        sig = (str(BASELINE_PATH), st.st_ino, st.st_mtime_ns, st.st_size)
        if _BASELINE_CACHE[0] == sig and _BASELINE_CACHE[1] is not None:
            return dict(_BASELINE_CACHE[1])
        d = json.loads(_read_regular_text(BASELINE_PATH, 16384, private=True))
        if isinstance(d, dict) and d:
            _BASELINE_CACHE = (sig, dict(d))
            return d
        _BASELINE_CACHE = (None, None)
        return None
    except (OSError, ValueError):
        _BASELINE_CACHE = (None, None)
        return None


def save_baseline(data: dict) -> None:
    global _BASELINE_CACHE
    BASELINE_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = BASELINE_PATH.parent / f'.{BASELINE_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp'
    created = False
    try:
        if BASELINE_PATH.is_symlink():
            raise OSError('Refusing symlink baseline path')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        created = True
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(json.dumps(data, ensure_ascii=False, indent=1))
            f.flush()
            os.fsync(f.fileno())
        if BASELINE_PATH.is_symlink():
            raise OSError('Refusing symlink baseline path')
        os.replace(tmp, BASELINE_PATH)
        created = False
    finally:
        if created:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    try:
        st = os.lstat(BASELINE_PATH)
        _BASELINE_CACHE = ((str(BASELINE_PATH), st.st_ino, st.st_mtime_ns, st.st_size), dict(data))
    except OSError:
        _BASELINE_CACHE = (None, None)


def clear_baseline() -> bool:
    global _BASELINE_CACHE
    _BASELINE_CACHE = (None, None)
    try:
        if BASELINE_PATH.is_file() and not BASELINE_PATH.is_symlink():
            BASELINE_PATH.unlink()
            return True
    except OSError:
        pass
    return False


def read_ambient_lux():
    """Read fresh VCNL4200 ambient light sensor lux (0 CPU cost, None when unavailable/stale)."""
    if STATE != Path('/var/lib/thinksmart-study') and not os.environ.get('STUDY_ALS_PATH'):
        return None
    als_p = Path(os.environ.get('STUDY_ALS_PATH') or str(ALS_PATH))
    try:
        raw = json.loads(_read_regular_text(als_p, 4096))
        if not isinstance(raw, dict):
            return None
        lux = raw.get('lux')
        at = raw.get('at')
        if type(lux) not in (int, float) or type(at) not in (int, float):
            return None
        age = time.time() - float(at)
        if math.isfinite(lux) and 0.0 <= lux <= 2000.0 and -2.0 <= age < 15.0:
            return round(float(lux), 2)
    except (OSError, ValueError):
        pass
    return None


def maybe_auto_update_baseline(result: dict) -> bool:
    """Silently learn/refine desk baseline from high-confidence upright studying checks when not manually locked."""
    if (not isinstance(result, dict) or not result.get('present') or result.get('posture') != 'good'
            or result.get('activity') not in ('studying', 'reading') or not result.get('focused')
            or result.get('too_close')):
        return False
    m = result.get('metrics')
    if not isinstance(m, dict) or (m.get('face_frames') or 0) < 2 or (m.get('pose_frames') or 0) < 2:
        return False
    try:
        roll = float(m['roll']) if m.get('roll') is not None else None
        tilt = float(m['shoulder_tilt']) if m.get('shoulder_tilt') is not None else None
        yaw = float(m['yaw']) if m.get('yaw') is not None else None
        dist_v = float(m['dist_cm']) if m.get('dist_cm') is not None else None
        ns_v = float(m['nose_shoulder']) if m.get('nose_shoulder') is not None else None
    except (TypeError, ValueError):
        return False
    # Healthy upright quality bounds to prevent downward ratchet corruption
    if (roll is not None and (not math.isfinite(roll) or abs(roll) >= 15.0)) or (tilt is not None and (not math.isfinite(tilt) or tilt >= 12.0)):
        return False
    if yaw is not None and (not math.isfinite(yaw) or abs(yaw) > 35.0):
        return False
    if dist_v is not None and (not math.isfinite(dist_v) or dist_v < 38.0 or dist_v > 140.0):
        return False
    if ns_v is not None and (not math.isfinite(ns_v) or ns_v < 0.28 or ns_v > 1.50):
        return False
    if dist_v is None and ns_v is None:
        return False
    cur = load_baseline()
    if cur is not None and not cur.get('auto'):
        return False  # respect explicit manual calibration
    try:
        prev_samples = int(cur.get('samples') or 0) if cur else 0
    except (TypeError, ValueError):
        prev_samples = 0
    # Reset legacy v1 auto-baseline or orientation-switched auto-baseline so v2 metrics learn cleanly
    cur_ns_v = 1
    if cur is not None:
        raw_ns_v = cur.get('ns_v')
        if not isinstance(raw_ns_v, bool):
            try:
                cur_ns_v = int(raw_ns_v) if raw_ns_v is not None else 1
            except (TypeError, ValueError):
                cur_ns_v = 1
    orient_changed = False
    if cur is not None and type(result.get('rot')) is int and cur.get('rot') is not None and not isinstance(cur.get('rot'), bool):
        try:
            orient_changed = ((int(cur['rot']) % 360) % 180) != ((int(result['rot']) % 360) % 180)
        except (TypeError, ValueError):
            orient_changed = False
    if cur is not None and (cur_ns_v < 2 or orient_changed):
        cur = None
        prev_samples = 0
    alpha = max(0.05, 1.0 / (prev_samples + 1)) if cur else 1.0
    out = dict(cur) if cur else {}
    max_rel_delta = 0.0
    for k in ('dist_cm', 'face_h_ratio', 'yaw', 'roll', 'pitch', 'nose_shoulder', 'shoulder_tilt'):
        val = m.get(k)
        if type(val) in (int, float) and math.isfinite(val):
            prev = out.get(k)
            if type(prev) in (int, float) and math.isfinite(prev):
                nxt = round(float(prev) * (1.0 - alpha) + float(val) * alpha, 3)
                denom = max(1.0 if k in ('dist_cm', 'yaw', 'roll', 'pitch', 'shoulder_tilt') else 0.1, abs(float(prev)))
                max_rel_delta = max(max_rel_delta, abs(nxt - float(prev)) / denom)
                out[k] = nxt
            else:
                out[k] = round(float(val), 3)
                max_rel_delta = 1.0
    # Once converged (>= 12 samples), skip tiny delta writes to protect eMMC flash and ETag stability
    if cur is not None and prev_samples >= 12 and max_rel_delta < 0.03:
        return False
    out['calibrated_at'] = int(time.time())
    out['auto'] = True
    out['source'] = 'auto_verified_upright'
    out['samples'] = prev_samples + 1
    out['ns_v'] = 2
    if type(result.get('rot')) is int:
        out['rot'] = int(result['rot']) % 360
    with contextlib.suppress(OSError):
        save_baseline(out)
        return True
    return False


_HUB_LLM_CACHE = (None, None)


def _hub_cfg_paths():
    env_p = os.environ.get('STUDY_HUB_CONFIG', '').strip()
    if env_p:
        return [Path(env_p)]
    hub_root = HUB_CFG_DEFAULT.parents[1]
    base_p = hub_root / 'config.yaml'
    paths = []
    if base_p.is_file():
        paths.append(base_p)
    if HUB_CFG_DEFAULT.is_file():
        paths.append(HUB_CFG_DEFAULT)
    return paths


def _deep_merge_cfg(base, over):
    if not isinstance(base, dict) or not isinstance(over, dict):
        return over if over is not None else base
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_cfg(out[k], v)
        elif v is not None:
            out[k] = v
    return out


_INTERNAL_BLOCKED_PORTS = frozenset({7890, 8090, 8091, 8092, 8093, 8094, 8095, 8096, 8097, 9090, 16688, 18091})


def _parse_url_ip(host: str):
    """Parse canonical or non-canonical IPv4/IPv6 host literal; unwrap IPv4-mapped IPv6 addresses."""
    h = host.strip().lower().rstrip('.')
    if not h:
        return None
    if '%' in h:
        # Strip IPv6 zone ID for ipaddress parsing
        h = h.split('%', 1)[0]
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        # Catch glibc-accepted octal/hex/short IPv4 literals (127.1, 0x7f000001, 2130706433, 0177.0.0.1)
        if re.fullmatch(r'[0-9a-fx.]+', h) and any(c.isdigit() for c in h):
            try:
                ip = ipaddress.IPv4Address(socket.inet_aton(h))
            except OSError:
                return None
        else:
            return None
    mapped = getattr(ip, 'ipv4_mapped', None)
    return mapped if mapped is not None else ip


def _is_safe_cloud_llm_url(url: str) -> bool:
    if not url or len(url) > 512 or any(ord(ch) < 32 or ch.isspace() for ch in url):
        return False
    try:
        sp = urlsplit(url)
        port = sp.port
    except ValueError:
        return False
    if sp.scheme not in ('http', 'https') or not sp.hostname:
        return False
    if sp.username is not None or sp.password is not None or sp.query or sp.fragment:
        return False
    raw_host = sp.hostname.strip().lower()
    host = raw_host.rstrip('.')
    if not host:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    eff_port = port or (443 if sp.scheme == 'https' else 80)
    ip = _parse_url_ip(raw_host)
    if ip is not None:
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            return False
        if ip.is_loopback and eff_port in _INTERNAL_BLOCKED_PORTS:
            return False
    else:
        if '%' in raw_host:
            return False
        if (host in ('localhost', 'localhost.localdomain') or host.endswith('.localhost')) and eff_port in _INTERNAL_BLOCKED_PORTS:
            return False
    return True


def _is_loopback_or_private_url(url: str) -> bool:
    try:
        raw_host = (urlsplit(url).hostname or '').strip().lower()
    except ValueError:
        return True
    host = raw_host.rstrip('.')
    if not host or host in ('localhost', 'localhost.localdomain') or host.endswith(('.local', '.localhost')):
        return True
    ip = _parse_url_ip(raw_host)
    if ip is not None:
        return not ip.is_global
    return False


class _CloudHTTPError(ConnectionError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)


def _redact_cloud_err(text: str, api_key: str = '') -> str:
    s = str(text or '')[:2048]
    if api_key:
        s = s.replace(api_key, '***')
        enc_k = url_quote(api_key, safe='')
        if enc_k != api_key:
            s = s.replace(enc_k, '***')
        if len(api_key) >= 8:
            s = s.replace(api_key[:8], '***')
    s = re.sub(r'(?i)(Bearer\s+)[^\s"\',;]+', r'\1***', s)
    s = re.sub(r'(?i)([?&](?:api_?)?key=)[^\s&"\']+', r'\1***', s)
    s = re.sub(r'\bsk-[A-Za-z0-9_-]{6,}', 'sk-***', s)
    s = re.sub(r'\bAIza[A-Za-z0-9_-]{12,}', 'AIza***', s)
    return s[:220]


def load_hub_llm_catalog():
    """Read configured LLM entries from xiaozhi-hub base+data configs (cached by stat; never logs secrets)."""
    global _HUB_LLM_CACHE
    paths = _hub_cfg_paths()
    if not paths:
        return {'selected': '', 'entries': []}
    sigs = []
    try:
        for p in paths:
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
                return {'selected': '', 'entries': []}
            sigs.append((str(p), st.st_ino, st.st_mtime_ns, st.st_size))
        sig_key = tuple(sigs)
        if _HUB_LLM_CACHE[0] == sig_key and _HUB_LLM_CACHE[1] is not None:
            return _HUB_LLM_CACHE[1]
        import yaml as _yaml
        merged = {}
        for p in paths:
            part = _yaml.safe_load(_read_regular_text(p, 1024 * 1024)) or {}
            if isinstance(part, dict):
                merged = _deep_merge_cfg(merged, part)
    except Exception:
        return {'selected': '', 'entries': []}
    if not isinstance(merged, dict):
        return {'selected': '', 'entries': []}
    sel_mod = merged.get('selected_module')
    sel = str(sel_mod.get('LLM') or '').strip() if isinstance(sel_mod, dict) else ''
    llms = merged.get('LLM') or {}
    entries = []
    if isinstance(llms, dict):
        for name, item in llms.items():
            if not isinstance(item, dict):
                continue
            ltype = str(item.get('type') or '').strip().lower()
            if ltype in ('claude_cli', 'ollama_cli'):
                continue
            key = str(item.get('api_key') or '').strip()
            # Prefer base_url over url (matches thinksmart-admin.py override behavior on merged base+data configs)
            url = str(item.get('base_url') or item.get('url') or '').strip()
            mdl = str(item.get('model_name') or '').strip()
            if not url or not mdl or not _is_safe_cloud_llm_url(url):
                continue
            is_custom = (str(name) == 'CustomOpenAILLM')
            key_l = key.lower()
            is_placeholder = ('你的' in key or key_l.startswith(('your', 'sk-your')) or 'your_' in key_l or 'your ' in key_l)
            if is_placeholder:
                continue
            if not is_custom and (not key or len(key) < 8):
                continue
            entries.append({'entry': str(name), 'model': mdl, 'url': url, 'api_key': key})
    out = {'selected': sel, 'entries': entries}
    _HUB_LLM_CACHE = (sig_key, out)
    return out


def resolve_cloud_llm(cfg, entry_override=None):
    """Resolve active cloud LLM credentials from xiaozhi-hub config (returns dict or None)."""
    cat = load_hub_llm_catalog()
    entries = cat.get('entries') or []
    explicit = str(entry_override).strip() if entry_override is not None else str(cfg.get('cloud_llm_entry') or '').strip()
    want = explicit or str(cat.get('selected') or '').strip()
    hit = next((e for e in entries if e['entry'] == want), None)
    if hit is None and not explicit and entries:
        hit = entries[0]
    return dict(hit) if hit else None


def public_cloud_llm_info(cfg):
    """Secret-free summary of configured xiaozhi-hub LLMs for Admin UI."""
    cat = load_hub_llm_catalog()
    active = resolve_cloud_llm(cfg)
    return {
        'ready': bool(active),
        'selected_hub': cat.get('selected') or '',
        'active_entry': active['entry'] if active else '',
        'active_model': active['model'] if active else '',
        'options': [{'entry': e['entry'], 'model': e['model']} for e in (cat.get('entries') or [])],
    }


def _encode_cloud_frames_b64(frames, rot, max_side=1600, quality=92):
    """Turn burst frames upright at full native camera resolution (no downscale up to 1600px, JPEG Q92) for max VLM accuracy."""
    from PIL import Image
    out = []
    r = int(rot or 0) % 360
    for raw in frames:
        with Image.open(io.BytesIO(raw)) as im:
            w, h = im.size
            if r == 0 and max(w, h) <= max_side and raw[:3] == b'\xff\xd8\xff':
                out.append(base64.b64encode(raw).decode('ascii'))
                continue
            im = im.convert('RGB')
            if r == 90:
                im = im.transpose(Image.Transpose.ROTATE_270)
            elif r == 180:
                im = im.transpose(Image.Transpose.ROTATE_180)
            elif r == 270:
                im = im.transpose(Image.Transpose.ROTATE_90)
            w, h = im.size
            if max(w, h) > max_side:
                sc = max_side / float(max(w, h))
                im = im.resize((max(32, int(round(w * sc))), max(32, int(round(h * sc)))), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format='JPEG', quality=int(quality))
            out.append(base64.b64encode(buf.getvalue()).decode('ascii'))
    return out


def _cloud_sensor_hint(local_res, lux=None, consecutive_issues=None):
    """Build a concise, non-biasing physical-sensor hint for the cloud VLM (always subordinate to images)."""
    if not isinstance(local_res, dict):
        return ''
    m = local_res.get('metrics') if isinstance(local_res.get('metrics'), dict) else {}
    bits = []
    if consecutive_issues:
        zh_iss = '、'.join(ISSUE_NAMES.get(k, k) for k in consecutive_issues)
        bits.append(f'本机已连续多次检测到「{zh_iss}」异常，请结合这几张照片重点核实是否确实存在')
    base = load_baseline() if m.get('baseline_used') else None
    dist = m.get('dist_cm')
    if isinstance(dist, (int, float)):
        if isinstance(base, dict) and isinstance(base.get('dist_cm'), (int, float)):
            bits.append(f"测距约{dist:.0f}cm(校准端正基准{base['dist_cm']:.0f}cm)")
        else:
            bits.append(f"测距约{dist:.0f}cm")
    post_zh = {'lying': '趴桌', 'slouch': '弯腰驼背', 'tilted': '头肩歪斜'}
    if local_res.get('posture') in post_zh:
        bits.append(f"骨骼提示可能{post_zh[local_res['posture']]}")
    if float(m.get('phone_score') or 0.0) >= 0.30:
        bits.append('画面疑似出现手机轮廓，请重点查看手中与桌面')
    if isinstance(m.get('blink'), (int, float)) and float(m['blink']) >= 0.50:
        bits.append('眼睑闭合度偏高，请仔细辨认是正常低头写字还是闭眼打瞌睡')
    if isinstance(lux, (int, float)):
        bits.append(f'环境光约{lux:.1f}lux')
    if not bits:
        return ''
    return '本机传感器辅助参考（仅作提示，请严格以照片实际画面为准）：' + '；'.join(bits) + '。'


def auto_off_at(cfg):
    hours = cfg.get('auto_off_hours') or 0
    return cfg['enabled_at'] + hours * 3600 if cfg.get('enabled') and hours and cfg.get('enabled_at') else None


# ---- sealing (identical to study-vision/vision_bridge.py on the Mac) --------------------
_KEY_CACHE = {}


def _keys(secret, direction):
    k = (secret, direction)
    pair = _KEY_CACHE.get(k)
    if pair is None:
        enc = hmac.new(secret, b'study-vision enc ' + direction.encode(), hashlib.sha256).digest()
        mac = hmac.new(secret, b'study-vision mac ' + direction.encode(), hashlib.sha256).digest()
        pair = (enc, mac)
        if len(_KEY_CACHE) >= 16:
            _KEY_CACHE.pop(next(iter(_KEY_CACHE)))
        _KEY_CACHE[k] = pair
    return pair


def _xor(data, enc, nonce):
    if not data:
        return b''
    ks = hashlib.shake_256(enc + nonce).digest(len(data))
    return (int.from_bytes(data, 'big') ^ int.from_bytes(ks, 'big')).to_bytes(len(data), 'big')


def seal(secret, direction, obj):
    enc, mac = _keys(secret, direction)
    nonce, ts = os.urandom(16), int(time.time())
    ct = _xor(json.dumps(obj, ensure_ascii=False).encode(), enc, nonce)
    tag = hmac.new(mac, b'v1|%d|' % ts + nonce + ct, hashlib.sha256).digest()
    b64 = lambda b: base64.b64encode(b).decode()
    return {'v': 1, 'ts': ts, 'nonce': b64(nonce), 'ct': b64(ct), 'tag': b64(tag)}


def unseal(secret, direction, env, max_age=300):
    enc, mac = _keys(secret, direction)
    if not isinstance(env, dict) or type(env.get('v')) is not int or env['v'] != 1 or type(env.get('ts')) is not int:
        raise PermissionError('bad envelope')
    ts = env['ts']
    try:
        if not all(isinstance(env.get(k), str) for k in ('nonce', 'ct', 'tag')):
            raise PermissionError('bad envelope')
        nonce, ct, tag = (base64.b64decode(env[k], validate=True) for k in ('nonce', 'ct', 'tag'))
    except (KeyError, ValueError, TypeError) as exc:
        raise PermissionError('bad envelope') from exc
    if len(nonce) != 16 or len(tag) != 32:
        raise PermissionError('bad envelope')
    want = hmac.new(mac, b'v1|%d|' % ts + nonce + ct, hashlib.sha256).digest()
    if env.get('v') != 1 or not hmac.compare_digest(tag, want) or abs(time.time() - ts) > max_age:
        raise PermissionError('bad reply seal')
    try:
        reply = json.loads(_xor(ct, enc, nonce))
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        raise PermissionError('bad reply payload') from exc
    if not isinstance(reply, dict):
        raise PermissionError('bad reply payload')
    return reply


def local_now(timestamp=None):
    return dt.datetime.fromtimestamp(time.time() if timestamp is None else timestamp, _local_tz())


def parse_result(text):
    """Malformed/unclear output is an unknown check, never a successful focused one."""
    if isinstance(text, dict):
        result = text
    else:
        if not isinstance(text, str):
            raise ValueError('model output must be text')
        cleaned = re.sub(r'<think>(?:.*?</think>|.*)', '', text, flags=re.S)
        decoder = json.JSONDecoder()
        result = None
        pos = 0
        for _ in range(32):
            start = cleaned.find('{', pos)
            if start < 0:
                break
            try:
                cand, end = decoder.raw_decode(cleaned, start)
                if isinstance(cand, dict) and 'present' in cand:
                    result = cand
                    break
                pos = end
            except ValueError:
                pos = start + 1
        if result is None:
            raise ValueError('missing model object')
    if not isinstance(result, dict) or any(type(result.get(k)) is not bool for k in ('present', 'too_close', 'focused')):
        raise ValueError('invalid model booleans')
    if (not isinstance(result.get('posture'), str) or result['posture'] not in POSTURES
            or not isinstance(result.get('activity'), str) or result['activity'] not in ACTIVITIES
            or not isinstance(result.get('note'), str)):
        raise ValueError('invalid model fields')
    result = {k: result[k] for k in ('present', 'posture', 'too_close', 'activity', 'focused', 'note')}
    if not result['present'] or result['activity'] == 'absent':
        result.update(present=False, activity='absent', focused=False, posture='unknown', too_close=False)
    elif result['posture'] == 'unknown' and result['activity'] == 'other':
        raise ValueError('unclear frame')
    result['note'] = result['note'][:40]
    return result


# ---- the companion ---------------------------------------------------------------------
class Companion:
    def __init__(self):
        self._secret_sig = None
        try:
            sig, raw_b = _read_regular_bytes(SECRET_PATH, 4096, private=True)
            raw_sec = raw_b.decode('utf-8').strip()
            self.secret = bytes.fromhex(raw_sec) if raw_sec else None
            self._secret_sig = sig if self.secret else None
        except (OSError, ValueError, UnicodeDecodeError):
            self.secret = None
        self.session = None
        self.streak = {k: 0 for k in ISSUES}
        self._local_issue_streak = {k: 0 for k in ISSUES}
        self.last_said = {k: -math.inf for k in ISSUES}
        self.last_any = -math.inf
        self.phrase_turn = {k: 0 for k in ISSUES}
        self.last = None
        self.busy = asyncio.Lock()
        self.vision_down_logged = False
        self.wake = asyncio.Event()
        self.check_task = None
        self.runner_task = None
        self.announcements = set()
        self.focus_announcements = set()
        self.external_announcements = set()
        self.tagged_announcements = {}
        self._deferred_resume = None
        self.music_versions = (-1, -1)
        self.voice_lock = asyncio.Lock()
        self.synthesis_lock = asyncio.Lock()
        self.stopping = False
        self.generation = 0
        self.last_prune = None
        self.pruned_synced = False
        self.focus = self.load_focus()
        self.focus_wake = asyncio.Event()
        self.focus_task = None
        self._enabled_mono = None
        self._enabled_unsynced = False
        self.local_engine = _study_local.LocalStudyEngine() if _study_local is not None else None
        self._checks_since_vlm = 0
        self._mac_backoff_until = 0.0
        self._cloud_backoff_until = 0.0
        self._cloud_hard_backoff_until = 0.0
        self._cloud_prefer_proxy = {}
        self._cloud_test_lock = asyncio.Lock()
        self._cloud_calls_day = ''
        self._cloud_calls_today = 0
        self._manual_local_warm = False
        self._absent_streak = 0
        self._low_light_streak = 0
        self._last_low_light_said = -math.inf
        self._cur_lux = None
        self.last_day = local_now().date().isoformat()
        self.last = self._load_day_last(self.last_day)

    @staticmethod
    def _load_day_last(day_iso: str):
        return next((entry for entry in reversed(read_day_public(day_iso))
                     if 'event' not in entry and not entry.get('manual') and entry.get('skip') != 'disabled'), None)

    def last_today(self, today=None):
        is_live = today is None
        if is_live:
            today = local_now().date().isoformat()
        if self.last:
            at = self.last.get('at')
            if type(at) in (int, float) and math.isfinite(at) and local_now(at).date().isoformat() != today:
                if is_live:
                    self.last = None
            else:
                return self.last
        if getattr(self, 'last_day', None) != today:
            try:
                disk_last = self._load_day_last(today)
            except Exception:
                disk_last = None
            if is_live:
                self.last_day = today
                if disk_last is not None:
                    self.last = disk_last
                    return self.last
            elif disk_last is not None:
                return disk_last
        return None

    def reset_streak(self):
        self.streak = {k: 0 for k in ISSUES}
        self._local_issue_streak = {k: 0 for k in ISSUES}
        self._absent_streak = 0
        self._low_light_streak = 0

    @staticmethod
    def _focus_use_ends_mono(f: dict) -> bool:
        return 'ends_mono' in f and ('_mono_ends_at' not in f or f.get('ends_at') == f.get('_mono_ends_at'))

    @staticmethod
    def _focus_use_started_mono(f: dict) -> bool:
        return 'started_mono' in f and ('_mono_started_at' not in f or f.get('started_at') == f.get('_mono_started_at'))

    def _focus_holding_study(self) -> bool:
        f = self.focus
        if not (isinstance(f, dict) and f.get('phase') == 'focus' and f.get('with_study')):
            return False
        if self._focus_use_ends_mono(f):
            return float(f['ends_mono']) > time.monotonic()
        return float(f.get('ends_at') or 0) > time.time()

    @staticmethod
    def media_busy():
        return (
            (RUN / 'intercom-call-active').exists()
            or (RUN / 'uxplay-mirroring-active').exists()
            or (RUN / 'uxplay-audio-active').exists()
        )

    @staticmethod
    def _night_view_active() -> bool:
        if RUN != _DEFAULT_RUN:
            return False
        try:
            st = (RUN / 'thinksmart-night-view').lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > 1024:
                return False
            data = json.loads((RUN / 'thinksmart-night-view').read_text('utf-8'))
            return isinstance(data, dict) and float(data.get('until') or 0) > time.time()
        except Exception:
            return False

    @staticmethod
    def _in_quiet_night() -> bool:
        if STATE != Path('/var/lib/thinksmart-study'):
            return False
        lt = time.localtime()
        return (0, 0) <= (lt.tm_hour, lt.tm_min) < (6, 30)

    @classmethod
    def _poke_display(cls):
        if _send_display_preview is None or FOCUS_PATH != Path('/var/lib/thinksmart-study/focus.json'):
            return
        if cls._night_view_active() or (RUN / 'intercom-call-active').exists() or (RUN / 'uxplay-mirroring-active').exists():
            return
        with contextlib.suppress(Exception):
            _send_display_preview({'wake': True, 'by': 'study'})

    # -- camera
    @staticmethod
    def burst_of(cfg):
        n = max(1, min(4, int(cfg.get('burst_frames') or 3)))
        gap = max(1.0, min(8.0, float(cfg.get('burst_gap') or 2.5)))
        return n, gap

    _ORIG_SUBPROC_EXEC = asyncio.create_subprocess_exec

    @staticmethod
    def _pil_pitch_black_sync(jpg_bytes: bytes):
        if '/usr/lib/python3/dist-packages' not in sys.path:
            sys.path.append('/usr/lib/python3/dist-packages')
        from PIL import Image as _PILImage
        with _PILImage.open(io.BytesIO(jpg_bytes)) as im:
            im.draft('L', (64, 48))
            gray = im.convert('L').resize((16, 12), _PILImage.Resampling.BILINEAR)
            raw = gray.tobytes()
        if len(raw) != 192:
            return None
        vals = sorted(raw)
        return (sum(vals) / 192.0) < 13.5 and vals[172] < 24 and vals[182] < 32 and vals[-1] < 54

    @staticmethod
    async def _is_pitch_black_jpeg(jpg_bytes: bytes) -> bool:
        """Fast <25ms 16x12 grayscale luma check on real camera JPEGs so dark rooms / covered lenses skip 3-frame burst & Vision GPU."""
        if not jpg_bytes or len(jpg_bytes) < 1500 or jpg_bytes[:3] != b'\xff\xd8\xff':
            return False
        if asyncio.create_subprocess_exec is Companion._ORIG_SUBPROC_EXEC:
            try:
                pil_res = await asyncio.to_thread(Companion._pil_pitch_black_sync, jpg_bytes)
                if pil_res is not None:
                    return bool(pil_res)
            except Exception:
                pass
        if not Path('/usr/bin/ffmpeg').is_file():
            return False
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                '/usr/bin/ffmpeg', '-nostdin', '-loglevel', 'error', '-i', 'pipe:0',
                '-frames:v', '1', '-vf', 'scale=16:12', '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1',
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(input=jpg_bytes), timeout=1.2)
            if proc.returncode == 0 and len(out) == 192:
                vals = sorted(out)
                return (sum(vals) / 192.0) < 13.5 and vals[172] < 24 and vals[182] < 32 and vals[-1] < 54
        except Exception:
            return False
        finally:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
        return False

    async def snapshot(self, cfg):
        """A burst of well-exposed frames (time order) plus the intercom status (lens cover, orientation)."""
        def _rot(val):
            if isinstance(val, bool):
                return 0
            try:
                return int(val or 0) % 360
            except (TypeError, ValueError):
                return 0

        n, gap = self.burst_of(cfg)
        due = [0.4 + i * gap for i in range(n)]      # intercom camera stream is warm; 0.4s settles fresh frame
        status, frames, latest, started, first_rotation = {}, [], None, time.monotonic(), 0
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(due[-1] + 12) as cm, self.session.ws_connect(
                INTERCOM_WS, timeout=aiohttp.ClientWSTimeout(ws_close=2)) as ws:
            with contextlib.suppress(Exception):
                await ws.send_json({'type': 'saver', 'enable': True})
            while len(frames) < n and time.monotonic() - started < due[-1] + 6:
                msg = await ws.receive(timeout=4)
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except ValueError:
                        continue
                    if not isinstance(data, dict):
                        continue
                    if data.get('type') == 'status':
                        status = data
                        if status.get('in_call') or self.media_busy():
                            return [], dict(status, skip='call_or_mirroring')
                        if status.get('shutter_closed'):
                            return [], status
                        rotation = _rot(status.get('rot_deg'))
                        if frames and rotation != first_rotation:
                            return [], dict(status, skip='orientation_changed')
                    elif data.get('type') == 'orient':
                        status = dict(status, rot_deg=data.get('rot_deg', status.get('rot_deg', 0)))
                        rotation = _rot(status.get('rot_deg'))
                        if frames and rotation != first_rotation:
                            return [], dict(status, skip='orientation_changed')
                elif msg.type == aiohttp.WSMsgType.BINARY and msg.data[:1] == b'\x01':
                    if self.media_busy():
                        return [], dict(status, skip='call_or_mirroring')
                    latest = msg.data
                    elapsed = time.monotonic() - started
                    if elapsed >= due[len(frames)]:
                        first_frame = not frames
                        if first_frame:
                            first_rotation = _rot(status.get('rot_deg'))
                        frame_b = bytes(latest[1:])
                        if first_frame and await self._is_pitch_black_jpeg(frame_b):
                            return [], dict(status, skip='dark_room')
                        frames.append(frame_b)
                        for j in range(len(frames), n):
                            min_due = elapsed + (j - len(frames) + 1) * gap
                            if due[j] < min_due:
                                due[j] = min_due
                        new_dl = loop.time() + max(6.0, due[-1] - elapsed + 6.0)
                        if cm.when() is not None and new_dl > cm.when():
                            cm.reschedule(new_dl)
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                    break
        if not frames and latest and not status.get('shutter_closed') and not self.media_busy():
            cand = bytes(latest[1:])
            if await self._is_pitch_black_jpeg(cand):
                return [], dict(status, skip='dark_room')
            frames = [cand]
        return frames, status

    # -- vision
    def _ensure_secret(self):
        try:
            st = os.lstat(SECRET_PATH)
            if not stat.S_ISREG(st.st_mode):
                self.secret = None
                self._secret_sig = None
                raise PermissionError('missing study secret')
            cur_sig = (st.st_ino, st.st_mtime_ns, st.st_size)
            if not self.secret or cur_sig != getattr(self, '_secret_sig', None):
                sig, raw_b = _read_regular_bytes(SECRET_PATH, 4096, private=True)
                raw_sec = raw_b.decode('utf-8').strip()
                self.secret = bytes.fromhex(raw_sec) if raw_sec else None
                self._secret_sig = sig if self.secret else None
        except (FileNotFoundError, ValueError, UnicodeDecodeError) as exc:
            self.secret = None
            self._secret_sig = None
            raise PermissionError('missing study secret') from exc
        except OSError as exc:
            if exc.errno not in (errno.EMFILE, errno.ENFILE, errno.EINTR) or not self.secret:
                self.secret = None
                self._secret_sig = None
                raise PermissionError('missing study secret') from exc
        if not self.secret:
            raise PermissionError('missing study secret')
        return self.secret

    async def vision_reachable(self, cfg) -> bool:
        """Mac 看图这条线能不能连上：只试 TCP 连接，不发照片。没配地址时不拦（沿用原来的行为）。"""
        url = str(cfg.get('vision_url') or '').strip()
        if not url:
            return True
        try:
            sp = urlsplit(url)
            host, port = sp.hostname, sp.port or (443 if sp.scheme == 'https' else 80)
        except ValueError:
            return False
        if not host:
            return False
        try:
            _r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=MAC_PROBE_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception:
            return False
        w.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(w.wait_closed(), 1.0)
        return True

    def local_status(self) -> dict:
        if self.local_engine is not None:
            return self.local_engine.status()
        if _study_local is not None:
            return _study_local.local_engine_status()
        return {'ready': False, 'worker_ok': False, 'mediapipe_ok': False, 'onnxruntime_ok': False, 'models_ok': False, 'missing_models': []}

    def local_ready(self) -> bool:
        return bool(self.local_status().get('ready'))

    def has_vision_backend(self, cfg) -> bool:
        eng = cfg.get('engine') or 'mac'
        if eng == 'local':
            return self.local_ready()
        if eng == 'hybrid':
            return self.local_ready() or bool(cfg.get('vision_url'))
        if eng == 'cloud_hybrid':
            return self.local_ready() or bool(resolve_cloud_llm(cfg))
        return bool(cfg.get('vision_url'))

    def _mac_configured(self, cfg) -> bool:
        if not str(cfg.get('vision_url') or '').strip():
            return False
        try:
            self._ensure_secret()
            return True
        except Exception:
            return False

    def _cloud_configured(self, cfg) -> bool:
        return bool(resolve_cloud_llm(cfg))

    def _bump_cloud_call_count(self):
        today_s = local_now().date().isoformat()
        if self._cloud_calls_day != today_s:
            self._cloud_calls_day = today_s
            self._cloud_calls_today = 0
        self._cloud_calls_today += 1

    def cloud_calls_today(self) -> int:
        today_s = local_now().date().isoformat()
        return self._cloud_calls_today if self._cloud_calls_day == today_s else 0

    async def can_start_vision(self, cfg) -> tuple[bool, str, bool]:
        """Return (ok, error_message, is_mac_offline) for enabling study companion."""
        eng = cfg.get('engine') or 'mac'
        if eng == 'local':
            if self.local_ready():
                return True, '', False
            return False, LOCAL_UNAVAILABLE_SWITCH, False
        if eng == 'cloud_hybrid':
            if self.local_ready() or self._cloud_configured(cfg):
                return True, '', False
            return False, '本机离线引擎与已配云端大模型均未就绪，请先配置大模型或安装本机引擎。', False
        if eng == 'hybrid':
            if self.local_ready():
                return True, '', False
            if str(cfg.get('vision_url') or '').strip() and await self.vision_reachable(cfg):
                return True, '', False
            return False, MAC_OFFLINE_SWITCH, True
        if await self.vision_reachable(cfg):
            return True, '', False
        return False, MAC_OFFLINE_SWITCH, True

    async def _post_cloud_chat(self, llm: dict, payload: dict, timeout_s: float = 30.0) -> dict:
        ep = llm['url'].rstrip('/')
        if not ep.endswith('/chat/completions'):
            ep = ep + '/chat/completions'
        if not _is_safe_cloud_llm_url(ep):
            raise _CloudHTTPError(400, 'cloud LLM URL not allowed')
        api_key = str(llm.get('api_key') or '').strip()
        hdrs = {
            'Content-Type': 'application/json',
            'User-Agent': 'thinksmart-study/1.0',
        }
        if api_key:
            hdrs['Authorization'] = f'Bearer {api_key}'
        total_budget = max(4.0, float(timeout_s))
        deadline = time.monotonic() + total_budget
        allow_proxy = not _is_loopback_or_private_url(ep)
        host_key = (urlsplit(ep).hostname or '').strip().lower().rstrip('.')
        clash_up = False
        if allow_proxy:
            try:
                _r, w = await asyncio.wait_for(asyncio.open_connection('127.0.0.1', 7890), timeout=0.25)
                w.close()
                with contextlib.suppress(Exception):
                    await w.wait_closed()
                clash_up = True
            except Exception:
                clash_up = False
        prefer_map = getattr(self, '_cloud_prefer_proxy', None)
        if not isinstance(prefer_map, dict):
            prefer_map = {}
            self._cloud_prefer_proxy = prefer_map
        prefer_px = clash_up and bool(host_key and prefer_map.get(host_key, 0.0) > time.monotonic())
        if clash_up:
            proxies = ('http://127.0.0.1:7890', None) if prefer_px else (None, 'http://127.0.0.1:7890')
        else:
            proxies = (None,)
        last_exc = None
        for idx, proxy_url in enumerate(proxies):
            rem = deadline - time.monotonic()
            if rem <= 1.0:
                break
            has_next = (idx + 1) < len(proxies)
            # Reserve >= 60% of the budget for the fallback route so a GFW TLS/multi-IP blackhole never starves Clash
            if has_next and proxy_url is None:
                att_total = min(rem, max(5.0, min(10.0, total_budget * 0.40)))
                att_conn = min(3.5, att_total)
            elif has_next:
                att_total = min(rem, max(8.0, total_budget * 0.65))
                att_conn = min(5.0, att_total)
            else:
                att_total = rem
                att_conn = min(8.0, att_total)
            to = aiohttp.ClientTimeout(total=att_total, sock_connect=att_conn)
            try:
                async with self.session.post(ep, json=payload, headers=hdrs, proxy=proxy_url,
                                             allow_redirects=False, timeout=to) as r:
                    chunks = []
                    total = 0
                    async for chunk in r.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > 262144:
                            raise _CloudHTTPError(502, 'cloud LLM response too large (>256 KiB)')
                        chunks.append(chunk)
                    raw = b''.join(chunks)
                    if r.status != 200:
                        err_snip = _redact_cloud_err(raw.decode('utf-8', 'replace'), api_key)
                        raise _CloudHTTPError(r.status, f'cloud LLM HTTP {r.status}: {err_snip}')
                    data = json.loads(raw.decode('utf-8', 'replace'))
                    if not isinstance(data, dict):
                        raise ValueError('cloud LLM returned non-object JSON')
                    if host_key:
                        if proxy_url is not None and idx > 0:
                            prefer_map[host_key] = time.monotonic() + 300.0
                        elif proxy_url is None and host_key in prefer_map:
                            prefer_map.pop(host_key, None)
                    return data
            except (_CloudHTTPError, ValueError):
                raise
            except Exception as exc:
                last_exc = exc
                if proxy_url is not None and host_key in prefer_map:
                    prefer_map.pop(host_key, None)
                continue
        raise ConnectionError(f'cloud LLM unreachable: {type(last_exc).__name__}')

    @staticmethod
    def _extract_chat_text(j: dict) -> str:
        if not isinstance(j, dict):
            return ''
        choices = j.get('choices')
        if not isinstance(choices, list) or not choices:
            return ''
        first = choices[0]
        if not isinstance(first, dict):
            return ''
        msg = first.get('message')
        if not isinstance(msg, dict):
            return ''
        content = msg.get('content')
        if isinstance(content, list):
            parts = []
            for p in content:
                if isinstance(p, dict) and isinstance(p.get('text'), str):
                    parts.append(p['text'])
                elif isinstance(p, str):
                    parts.append(p)
            return '\n'.join(parts)
        return str(content or '')

    async def judge_cloud_llm(self, cfg, frames, rot, local_hint=None, consecutive_issues=None):
        llm = resolve_cloud_llm(cfg)
        if not llm:
            raise PermissionError('missing cloud LLM config')
        t0 = time.monotonic()
        imgs_b64 = await asyncio.to_thread(_encode_cloud_frames_b64, frames, rot, 1600, 92)
        hint_txt = _cloud_sensor_hint(local_hint, getattr(self, '_cur_lux', None), consecutive_issues=consecutive_issues)
        prompt = build_prompt(len(imgs_b64), self.burst_of(cfg)[1], extra=hint_txt)
        content = [{'type': 'text', 'text': prompt}]
        for b64 in imgs_b64:
            content.append({'type': 'image_url', 'image_url': {'url': f'data:image/jpeg;base64,{b64}'}})
        payload = {
            'model': llm['model'],
            'max_tokens': 512,
            'temperature': 0,
            'messages': [{'role': 'user', 'content': content}],
        }
        j = await self._post_cloud_chat(llm, prepare_chat(payload), timeout_s=35.0)
        if isinstance(j, dict) and j.get('error'):
            err_obj = j.get('error')
            msg = err_obj.get('message') if isinstance(err_obj, dict) else str(err_obj)
            raise _CloudHTTPError(502, f'cloud LLM API error: {_redact_cloud_err(msg, llm.get("api_key", ""))}')
        ms = int(round((time.monotonic() - t0) * 1000))
        txt = self._extract_chat_text(j)
        parsed = parse_result(txt)
        usage = j.get('usage') if isinstance(j.get('usage'), dict) else {}
        try:
            toks = int(usage.get('total_tokens') or 0)
        except (TypeError, ValueError):
            toks = 0
        self._bump_cloud_call_count()
        return dict(parsed, **{
            'rot': int(rot or 0) % 360,
            'ms': ms,
            'frames': len(imgs_b64),
            'engine_used': 'cloud_llm',
            'cloud_model': llm['model'],
            'cloud_tokens': toks,
        })

    async def test_cloud_vision(self, cfg, entry_override=None):
        llm = resolve_cloud_llm(cfg, entry_override=entry_override)
        if not llm:
            raise RuntimeError('小智主配置中尚未找到可用的云端大模型（请先在「大模型」页配置 API Key）')

        def _make_probe():
            from PIL import Image, ImageDraw
            im = Image.new('RGB', (256, 256), (30, 80, 180))
            dr = ImageDraw.Draw(im)
            dr.ellipse((40, 40, 140, 140), fill=(230, 40, 40))
            dr.rectangle((140, 140, 220, 220), fill=(245, 220, 40))
            buf = io.BytesIO()
            im.save(buf, format='JPEG', quality=85)
            return base64.b64encode(buf.getvalue()).decode('ascii')

        b64 = await asyncio.to_thread(_make_probe)
        payload = {
            'model': llm['model'],
            'max_tokens': 256,
            'temperature': 0,
            'messages': [{
                'role': 'user',
                'content': [
                    {'type': 'text', 'text': '请简短说出图片里的背景颜色和两个几何图形。'},
                    {'type': 'image_url', 'image_url': {'url': f'data:image/jpeg;base64,{b64}'}},
                ],
            }],
        }
        t0 = time.monotonic()
        j = await self._post_cloud_chat(llm, prepare_chat(payload), timeout_s=26.0)
        if isinstance(j, dict) and j.get('error'):
            err_obj = j.get('error')
            msg = err_obj.get('message') if isinstance(err_obj, dict) else str(err_obj)
            raise RuntimeError(f'模型返回错误：{_redact_cloud_err(msg, llm.get("api_key", ""))}')
        ms = int(round((time.monotonic() - t0) * 1000))
        txt = self._extract_chat_text(j).strip()[:120]
        if not txt:
            raise RuntimeError('模型返回空内容，该模型可能不支持图片理解（Vision）')
        usage = j.get('usage') if isinstance(j.get('usage'), dict) else {}
        try:
            toks = int(usage.get('total_tokens') or 0)
        except (TypeError, ValueError):
            toks = 0
        return {
            'ok': True,
            'entry': llm['entry'],
            'model': llm['model'],
            'ms': ms,
            'tokens': toks,
            'reply': txt,
        }

    async def judge_mac(self, cfg, frames, rot):
        # Landscape / portrait / upside down: the Mac turns the frame upright (clockwise by the
        # intercom's gravity-sensor rot_deg, same convention as its phone page) before the model sees it.
        secret = self._ensure_secret()
        prompt = build_prompt(len(frames), self.burst_of(cfg)[1])
        body = seal(secret, 'req', {'prompt': prompt, 'rotate': rot % 360, 'max_tokens': 120,
                                     'images_b64': [base64.b64encode(f).decode() for f in frames]})
        async with self.session.post(cfg['vision_url'], json=body, allow_redirects=False,
                                     timeout=aiohttp.ClientTimeout(total=90, sock_connect=10)) as r:
            if r.status != 200:
                raise ConnectionError(f'vision HTTP {r.status}')
            try:
                env = await _bounded_json(r, 262144)
            except (ValueError, TypeError, UnicodeDecodeError, aiohttp.ContentTypeError) as exc:
                raise ConnectionError('vision invalid JSON') from exc
            reply = unseal(secret, 'resp', env)
        if reply.get('re') != body['nonce']:
            raise PermissionError('reply for another request')
        if not reply.get('ok'):
            if reply.get('error') == 'ModelBusy':
                raise BufferError('model ModelBusy')
            raise ConnectionError(f"model {reply.get('error')}")
        return dict(parse_result(reply.get('text')), **{
            'rot': reply.get('rotated', 0),
            'ms': reply.get('ms'),
            'frames': len(frames),
            'engine_used': 'mac',
        })

    async def judge_local(self, cfg, frames, rot):
        if self.local_engine is None:
            raise RuntimeError(LOCAL_UNAVAILABLE_SWITCH)
        lux = getattr(self, '_cur_lux', None)
        low_light = bool(lux is not None and 0.0 < lux < 1.5)
        raw = await self.local_engine.analyze_burst(
            frames, rot,
            emotion=bool(cfg.get('local_emotion', True)),
            baseline=load_baseline(),
            low_light=low_light,
        )
        # Validate canonical fields while preserving rich local telemetry (emotion, fatigue, VA, metrics).
        clean = parse_result(raw) if not (raw.get('present') and raw.get('posture') == 'unknown' and raw.get('activity') == 'other') else {
            'present': True, 'posture': 'unknown', 'too_close': bool(raw.get('too_close')),
            'activity': 'other', 'focused': False, 'note': str(raw.get('note') or '局部遮挡待复核')[:40],
        }
        out = dict(clean)
        for k in ('rot', 'ms', 'frames', 'emotion', 'emotion_cn', 'valence', 'arousal', 'fatigue', 'needs_vlm', 'vlm_reason', 'metrics'):
            if k in raw and raw[k] is not None:
                out[k] = raw[k]
        out['engine_used'] = 'local'
        return out

    async def calibrate_posture(self, cfg) -> dict:
        if self.local_engine is None or not self.local_ready():
            raise RuntimeError(LOCAL_UNAVAILABLE_SWITCH)
        if self.media_busy():
            raise RuntimeError('当前正在视频对讲或投屏，请结束后再校准')
        cal_cfg = dict(cfg, burst_frames=3, burst_gap=1.8)
        try:
            frames, status = await self.snapshot(cal_cfg)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise RuntimeError('无法连接摄像头服务，请稍后重试') from exc
        if status.get('skip') == 'call_or_mirroring':
            raise RuntimeError('当前正在视频对讲或投屏，请结束后再校准')
        if status.get('skip') == 'orientation_changed':
            raise RuntimeError('校准过程中屏幕旋转了，请放稳设备后重试')
        if status.get('shutter_closed'):
            raise RuntimeError('物理隐私镜头盖已关闭，请先拨开镜头盖再校准')
        if status.get('skip') == 'dark_room':
            raise RuntimeError('当前房间过暗，请开灯后再校准标准坐姿')
        if not frames:
            raise RuntimeError('未采集到摄像头画面，请稍后重试')
        raw_rot = status.get('rot_deg')
        rot_deg = 0 if isinstance(raw_rot, bool) else int(raw_rot or 0)
        try:
            cal = await self.local_engine.calibrate_burst(frames, rot_deg)
            save_baseline(cal)
            return cal
        finally:
            if not load_config().get('enabled') and self.local_engine.is_running():
                self._manual_local_warm = True
                self.wake.set()

    def effective_interval(self, cfg) -> int:
        base = int(cfg.get('interval') or DEFAULTS['interval'])
        if (cfg.get('engine') or 'mac') in ('local', 'hybrid', 'cloud_hybrid') and self.local_ready():
            if any(0 < self.streak.get(k, 0) < ISSUES[k][0] for k in ISSUES):
                return min(base, 25)
            if getattr(self, '_absent_streak', 0) >= 3:
                return min(180, max(base, 150))
        return base

    async def judge(self, cfg, frames, rot):
        manual = bool(getattr(self, '_cur_manual_check', False))
        eng = cfg.get('engine') or 'mac'
        if eng == 'mac':
            return await self.judge_mac(cfg, frames, rot)
        if eng == 'local':
            res = await self.judge_local(cfg, frames, rot)
            if res.get('present') and res.get('posture') == 'unknown' and res.get('activity') == 'other':
                raise ValueError('unclear frame')
            return res
        if eng == 'cloud_hybrid':
            # Accuracy-first cloud hybrid: local CV filters empty desk & provides physical metrics/emotion/fatigue,
            # while every present check (and manual check) is verified by the configured cloud multimodal LLM at full clarity.
            # When local detects consecutive issues, bypass transient backoff and retry once so cloud always confirms.
            if not self.local_ready():
                return await self.judge_cloud_llm(cfg, frames, rot)
            local_res = await self.judge_local(cfg, frames, rot)
            if not local_res.get('present') and not manual:
                self._local_issue_streak = {k: 0 for k in ISSUES}
                return local_res
            local_issues = self.issues_of(local_res)
            consec_issues = sorted(
                k for k in local_issues
                if self.streak.get(k, 0) >= 1 or self._local_issue_streak.get(k, 0) >= 1
            )
            if not manual:
                for k in ISSUES:
                    self._local_issue_streak[k] = (self._local_issue_streak.get(k, 0) + 1) if k in local_issues else 0
            force_confirm = bool(consec_issues) and not manual
            now_m = time.monotonic()
            cloud_ok_cfg = self._cloud_configured(cfg) and (
                manual
                or (force_confirm and now_m >= getattr(self, '_cloud_hard_backoff_until', 0.0))
                or now_m >= self._cloud_backoff_until
            )
            reason = (
                'manual_verify' if manual
                else ('local_consecutive_confirm' if force_confirm else (str(local_res.get('vlm_reason') or '') or 'cloud_always'))
            )
            if cloud_ok_cfg:
                attempts = 2 if force_confirm else 1
                for attempt in range(attempts):
                    try:
                        cloud_res = await self.judge_cloud_llm(
                            cfg, frames, rot,
                            local_hint=local_res,
                            consecutive_issues=consec_issues if force_confirm else None,
                        )
                        self._checks_since_vlm = 0
                        self._cloud_backoff_until = 0.0
                        self._cloud_hard_backoff_until = 0.0
                        self.vision_down_logged = False
                        # Reset local consecutive counters for any issue overruled by cloud VLM
                        cloud_issues = self.issues_of(cloud_res)
                        if not manual:
                            for k in ISSUES:
                                if k not in cloud_issues:
                                    self._local_issue_streak[k] = 0
                        if _study_local is not None:
                            merged = _study_local.merge_local_and_vlm(local_res, cloud_res, reason)
                        else:
                            merged = dict(cloud_res, vlm_reason=reason)
                        merged['engine_used'] = 'cloud_hybrid'
                        return merged
                    except ValueError as exc:
                        if str(exc) == 'unclear frame':
                            raise
                        if attempt + 1 < attempts:
                            await asyncio.sleep(0.8)
                            continue
                        LOG.warning('cloud_hybrid fallback to local (%s: ValueError: %s)', reason, str(exc)[:60])
                        local_res['engine_used'] = 'local_fallback'
                        local_res['vlm_reason'] = f'{reason}:cloud_parse'
                    except Exception as exc:
                        non_retryable = isinstance(exc, _CloudHTTPError) and exc.status in (400, 401, 402, 403, 404)
                        if not non_retryable and attempt + 1 < attempts:
                            await asyncio.sleep(1.0)
                            continue
                        self._cloud_backoff_until = time.monotonic() + 60.0
                        if non_retryable:
                            self._cloud_hard_backoff_until = time.monotonic() + 60.0
                        LOG.warning('cloud_hybrid fallback to local (%s: %s)', reason, type(exc).__name__)
                        local_res['engine_used'] = 'local_fallback'
                        local_res['vlm_reason'] = f'{reason}:cloud_err'
                        break
            if local_res.get('present') and local_res.get('posture') == 'unknown' and local_res.get('activity') == 'other':
                raise ValueError('unclear frame')
            return local_res
        # Hybrid mode: local CV first, smart optional escalation to Mac VLM
        if not self.local_ready():
            return await self.judge_mac(cfg, frames, rot)
        local_res = await self.judge_local(cfg, frames, rot)
        mac_ok_cfg = self._mac_configured(cfg) and (manual or time.monotonic() >= self._mac_backoff_until)
        esc, reason = (_study_local.should_escalate_to_vlm(
            local_res,
            checks_since_vlm=self._checks_since_vlm,
            vlm_every=int(cfg.get('hybrid_vlm_every', 4)),
            manual=manual,
            mac_configured=mac_ok_cfg,
        ) if _study_local is not None else (False, ''))
        if esc:
            try:
                vlm_res = await self.judge_mac(cfg, frames, rot)
                self._checks_since_vlm = 0
                self._mac_backoff_until = 0.0
                self.vision_down_logged = False
                return _study_local.merge_local_and_vlm(local_res, vlm_res, reason)
            except ValueError as exc:
                if str(exc) == 'unclear frame':
                    raise
                LOG.info('hybrid Mac VLM parse fallback (%s: %s)', reason, str(exc)[:60])
                local_res['engine_used'] = 'local_fallback'
                local_res['vlm_reason'] = f'{reason}:mac_parse'
            except BufferError:
                LOG.info('hybrid Mac VLM busy, fallback to local (%s)', reason)
                local_res['engine_used'] = 'local_fallback'
                local_res['vlm_reason'] = f'{reason}:mac_busy'
            except Exception as exc:
                self._mac_backoff_until = time.monotonic() + 120.0
                LOG.info('hybrid Mac VLM fallback to local (%s: %s)', reason, type(exc).__name__)
                local_res['engine_used'] = 'local_fallback'
                local_res['vlm_reason'] = f'{reason}:mac_offline'
        else:
            if local_res.get('present') and not manual:
                self._checks_since_vlm += 1
        if local_res.get('present') and local_res.get('posture') == 'unknown' and local_res.get('activity') == 'other':
            raise ValueError('unclear frame')
        return local_res

    @staticmethod
    def issues_of(r):
        if not r['present'] or r['activity'] == 'absent':
            return set()
        found = set()
        if r['activity'] == 'sleeping':
            found.add('sleep')
        if r['activity'] == 'phone':
            found.add('phone')
        if r['activity'] == 'playing':
            found.add('playing')
        if r['too_close']:
            found.add('eyes')
        if r['posture'] in ('slouch', 'lying', 'tilted'):
            found.add('posture')
        if r['activity'] == 'daydreaming' or (
            not r['focused']
            and r['activity'] not in ('studying', 'reading', 'phone', 'playing', 'sleeping')
            and not (r['activity'] == 'other' and r['posture'] == 'unknown')
        ):
            found.add('focus')
        return found

    # -- voice
    _phrase_names = {}

    def phrase_file(self, text, voice=None):
        v = (voice if voice is not None else load_config().get('voice')) or DEFAULTS['voice']
        key = text if v == DEFAULTS['voice'] else f'{v}:{text}'
        fn = self._phrase_names.get(key)
        if fn is None:
            fn = hashlib.sha1(key.encode()).hexdigest()[:16] + '.pcm'
            if len(self._phrase_names) >= 256:
                self._phrase_names.pop(next(iter(self._phrase_names)))
            self._phrase_names[key] = fn
        return VOICE_DIR / fn

    def _fixed_voice_names(self):
        v = load_config().get('voice') or DEFAULTS['voice']
        fixed = {t for _, (_, ts) in ISSUES.items() for t in ts} | set(SWITCH_PHRASES.values())
        fixed |= {FOCUS_BREAK_OVER, MAC_OFFLINE_SWITCH, MAC_OFFLINE_PAUSE, LOW_LIGHT_PHRASE} | {focus_done_phrase(b) for b in (0, 5, 10)}
        fixed |= {focus_start_phrase(m) for m in (15, 25, 30, 45, 60)}
        return {self.phrase_file(t, v).name for t in fixed} | {self.phrase_file(t, DEFAULTS['voice']).name for t in fixed}

    def _cap_dynamic_voices(self, cutoff_ts=None):
        with contextlib.suppress(Exception):
            keep = self._fixed_voice_names()
            dyn = []
            for f in VOICE_DIR.glob('*.pcm'):
                st = f.lstat()
                if f.name in keep or not stat.S_ISREG(st.st_mode):
                    continue
                if cutoff_ts is not None and st.st_mtime < cutoff_ts:
                    f.unlink(missing_ok=True)
                else:
                    dyn.append((st.st_mtime, st.st_size, f))
            dyn.sort(key=lambda item: item[0])
            total_bytes = sum(item[1] for item in dyn)
            while len(dyn) > 64 or total_bytes > 16 * 1024 * 1024:
                _, sz, victim = dyn.pop(0)
                total_bytes -= sz
                victim.unlink(missing_ok=True)

    async def prepare_voice(self, cfg):
        VOICE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        v = cfg.get('voice') or DEFAULTS['voice']
        texts = [t for _, (_, ts) in ISSUES.items() for t in ts] + list(SWITCH_PHRASES.values()) + [MAC_OFFLINE_SWITCH, MAC_OFFLINE_PAUSE]
        missing = [t for t in texts if not self.phrase_file(t, v).exists()]
        for text in missing:
            if self.stopping or not await self.synthesize(cfg, text):
                return False
        return True

    async def synthesize(self, cfg, text):
        async with self.synthesis_lock:
            return await self._synthesize(cfg, text)

    def _write_voice_pcm(self, dst: Path, pcm: bytes) -> bool:
        if len(pcm) <= 4800 or len(pcm) % 2 != 0:
            return False
        tmp = dst.parent / f'.{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp'
        created = False
        try:
            if dst.is_symlink():
                raise OSError('Refusing symlink voice path')
            pfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            created = True
            with os.fdopen(pfd, 'wb') as pf:
                os.fchmod(pf.fileno(), 0o600)
                pf.write(pcm)
                pf.flush()
                os.fsync(pf.fileno())
            if dst.is_symlink():
                raise OSError('Refusing symlink voice path')
            tmp.replace(dst)
            created = False
        finally:
            if created:
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)
        self._cap_dynamic_voices()
        return True

    async def _audio_bytes_to_pcm24k(self, raw: bytes, content_type: str = ''):
        if not raw:
            return None
        ct = str(content_type or '').split(';', 1)[0].strip().lower()
        if ct.startswith('text/') or ct in ('application/json', 'application/problem+json', 'application/xml'):
            return None
        if raw[:4] == b'RIFF' and raw[8:12] == b'WAVE':
            import io as _io, wave as _wave
            with contextlib.suppress(Exception):
                with _wave.open(_io.BytesIO(raw), 'rb') as wf:
                    if wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == 24000:
                        return wf.readframes(wf.getnframes())
        is_container = (
            (raw[:4] in (b'RIFF', b'OggS', b'fLaC', b'\x1a\x45\xdf\xa3'))
            or raw[4:8] == b'ftyp'
            or raw[:3] == b'ID3'
            or (len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0)
            or ct in ('audio/mpeg', 'audio/mp3', 'audio/ogg', 'audio/flac', 'audio/aac', 'audio/mp4', 'audio/webm', 'audio/wav', 'audio/x-wav')
        )
        if not is_container:
            if raw.lstrip()[:1] in (b'{', b'[', b'<'):
                return None
            if ct and ct not in ('application/octet-stream', 'audio/pcm', 'audio/l16', 'audio/raw'):
                return None
            return raw[:len(raw) & ~1]
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                'ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-i', 'pipe:0',
                '-ar', '24000', '-ac', '1', '-f', 's16le', 'pipe:1',
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            pcm, _ = await asyncio.wait_for(proc.communicate(raw), 15)
            if proc.returncode == 0 and pcm and len(pcm) <= 4 * 1024 * 1024:
                return pcm
        except Exception:
            pass
        finally:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
        return None

    async def _synthesize_builtin_edge(self, cfg, text):
        if STATE != Path('/var/lib/thinksmart-study'):
            return False
        VOICE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        dst = self.phrase_file(text, cfg.get('voice'))
        with contextlib.suppress(Exception):
            async with self.session.post('http://127.0.0.1:16688/kiosk/tts', json={'text': text},
                                         allow_redirects=False, timeout=aiohttp.ClientTimeout(total=20, sock_connect=3)) as r:
                if r.status == 200:
                    ctype_k = r.headers.get('Content-Type', '')
                    buf = bytearray()
                    async for chunk in r.content.iter_chunked(65536):
                        buf.extend(chunk)
                        if len(buf) > 4 * 1024 * 1024 + 64:
                            return False
                    pcm = await self._audio_bytes_to_pcm24k(bytes(buf), ctype_k)
                    if pcm and await asyncio.to_thread(self._write_voice_pcm, dst, pcm):
                        self._heap_dirty = True
                        return True
        edge_bin = Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/.venv/bin/edge-tts')
        if not edge_bin.is_file():
            return False
        v_raw = str(cfg.get('voice') or '').strip()
        voice = v_raw if re.fullmatch(r'[A-Za-z]{2}-[A-Za-z]{2,10}-[A-Za-z0-9-]+Neural', v_raw) else 'zh-CN-XiaoxiaoNeural'
        mp3_tmp = VOICE_DIR / f'.edge-{os.getpid()}-{threading.get_ident()}-{os.urandom(4).hex()}.mp3'
        p1 = p2 = None
        try:
            p1 = await asyncio.create_subprocess_exec(
                str(edge_bin), '--voice', voice, f'--text={text}', '--write-media', str(mp3_tmp),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            if await asyncio.wait_for(p1.wait(), 20) != 0 or not mp3_tmp.is_file():
                return False
            p2 = await asyncio.create_subprocess_exec(
                'ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-i', str(mp3_tmp),
                '-ar', '24000', '-ac', '1', '-f', 's16le', 'pipe:1',
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            pcm, _ = await asyncio.wait_for(p2.communicate(), 15)
            if p2.returncode == 0 and len(pcm) <= 4 * 1024 * 1024:
                ok_w = await asyncio.to_thread(self._write_voice_pcm, dst, pcm)
                if ok_w:
                    self._heap_dirty = True
                return ok_w
        except Exception as e:
            LOG.warning('builtin edge voice synthesis unavailable (%s)', type(e).__name__)
        finally:
            for p in (p1, p2):
                if p is not None and p.returncode is None:
                    with contextlib.suppress(Exception):
                        p.kill()
                    with contextlib.suppress(Exception):
                        await p.wait()
            with contextlib.suppress(OSError):
                mp3_tmp.unlink(missing_ok=True)
        return False

    async def _synthesize(self, cfg, text):
        tts_url = (cfg.get('tts_url') or '').strip()
        if not tts_url:
            return await self._synthesize_builtin_edge(cfg, text)
        try:
            VOICE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            async with self.session.post(tts_url, json={'text': text, 'character': cfg['voice']},
                                         allow_redirects=False,
                                         timeout=aiohttp.ClientTimeout(total=30, sock_connect=8)) as r:
                raw_buf = bytearray()
                ctype = r.headers.get('Content-Type', '')
                if r.status == 200:
                    async for chunk in r.content.iter_chunked(65536):
                        raw_buf.extend(chunk)
                        if len(raw_buf) > 4 * 1024 * 1024 + 64:
                            return False
                status = r.status
            pcm = await self._audio_bytes_to_pcm24k(bytes(raw_buf), ctype) if status == 200 else None
            if pcm and len(pcm) <= 4 * 1024 * 1024 and await asyncio.to_thread(self._write_voice_pcm, self.phrase_file(text, cfg.get('voice')), pcm):
                self._heap_dirty = True
                return True
            LOG.warning('voice synthesis returned HTTP %s / %d bytes; will retry', status, len(raw_buf))
        except Exception as e:
            LOG.warning('voice synthesis unavailable (%s); will retry in a minute', type(e).__name__)
        return False

    async def client_idle(self):
        with contextlib.suppress(Exception):
            rt_dir = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
            sp_f = rt_dir / 'thinksmart-tutor-speaking'
            if sp_f.is_file() and not sp_f.is_symlink():
                until_ts = float(sp_f.read_text(encoding='utf-8').strip() or '0')
                if time.time() < until_ts:
                    return False
        try:
            sep = '&' if '?' in CLIENT_EVENTS else '?'
            async with self.session.get(f'{CLIENT_EVENTS}{sep}once=1&brief=1', timeout=aiohttp.ClientTimeout(total=4)) as r:
                if r.status != 200:
                    return False
                buf = bytearray()
                async for chunk in r.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > 4 * 1024 * 1024:
                        return False
                    while True:
                        nl = buf.find(b'\n')
                        if nl < 0:
                            break
                        line = bytes(buf[:nl]).strip()
                        del buf[:nl + 1]
                        if line.startswith(b'data:'):
                            try:
                                data = json.loads(line[5:])
                            except ValueError:
                                continue
                            if isinstance(data, dict) and isinstance(data.get('status'), dict):
                                if data['status'].get('state') != 'idle':
                                    return False
                                alarms = data.get('alarms')
                                if isinstance(alarms, dict) and alarms.get('ringing'):
                                    return False
                                bt = data.get('bluetooth')
                                if isinstance(bt, dict) and any(
                                    isinstance(d, dict) and d.get('streaming')
                                    for d in (bt.get('devices') or [])
                                ):
                                    return False
                                return True
        except Exception:
            return False
        return False

    async def music(self, action=None, seconds=28):
        try:
            if action is None:
                async with self.session.get(MUSIC + '/status', params=dict(qseq=self.music_versions[0], lseq=self.music_versions[1]),
                                            timeout=aiohttp.ClientTimeout(total=3)) as r:
                    value = await _bounded_json(r, 524288)
                    if r.status != 200 or not isinstance(value, dict):
                        return None
                    self.music_versions = tuple(value.get(k, -1) if type(value.get(k)) is int else -1
                                                for k in ('queue_seq', 'lyrics_seq'))
                    track = value.get('track')
                    if track is not None and not isinstance(track, dict):
                        return None
                    amb = value.get('ambient')
                    amb_p = amb.get('preset') if isinstance(amb, dict) and isinstance(amb.get('preset'), str) else None
                    return {**{k: value.get(k) for k in ('playing', 'paused', 'boot_id', 'index', 'alarm_ringing')},
                            'soft_duck_ok': value.get('soft_duck_ok') is True,
                            'sleep_session': isinstance(value.get('sleep_session'), dict),
                            'ambient': amb_p,
                            'track': {k: track.get(k) for k in ('mid', 'songmid', 'file', 'title', 'artist')} if track else None}
            if action == 'soft_duck':
                ctrl_payload = {'action': action, 'seconds': max(8, int(seconds))}
            elif action == 'duck':
                secs = max(28, int(seconds))
                ctrl_payload = {'action': action, 'seconds': 28} if secs <= 28 else {'action': action, 'seconds': secs}
            else:
                ctrl_payload = {'action': action}
            async with self.session.post(MUSIC + '/control', json=ctrl_payload,
                                         timeout=aiohttp.ClientTimeout(total=3)) as r:
                value = await _bounded_json(r, 65536)
                return r.status == 200 and isinstance(value, dict) and value.get('ok') is True
        except Exception:
            return None

    async def say(self, issue):
        texts = ISSUES[issue][1]
        text = texts[self.phrase_turn[issue] % len(texts)]
        ok = await self.play(text, soft_duck=True)
        if ok:
            self.phrase_turn[issue] += 1
        return ok

    @staticmethod
    def music_identity(status):
        track = status.get('track') or {}
        return (status.get('boot_id'), status.get('index'),
                track.get('songmid') or track.get('mid') or track.get('file'),
                track.get('title'), track.get('artist'))

    def _clear_deferred_resume(self):
        self._deferred_resume = None
        self._deferred_resume_at = 0.0
        dt = getattr(self, '_deferred_resume_task', None)
        self._deferred_resume_task = None
        if isinstance(dt, asyncio.Task) and not dt.done() and dt is not asyncio.current_task():
            dt.cancel()

    def _set_deferred_resume(self, before):
        self._clear_deferred_resume()
        self._deferred_resume = before
        self._deferred_resume_at = time.monotonic()
        with contextlib.suppress(RuntimeError):
            self._deferred_resume_task = asyncio.create_task(self._retry_deferred_resume(before))

    async def _retry_deferred_resume(self, expected_before):
        for _ in range(8):
            await asyncio.sleep(2.5)
            if self.stopping or getattr(self, '_deferred_resume', None) is not expected_before:
                return
            if time.monotonic() - getattr(self, '_deferred_resume_at', 0.0) > 20.0:
                break
            if self.voice_lock.locked() or self.media_busy() or not await self.client_idle():
                continue
            if getattr(self, '_deferred_resume', None) is not expected_before:
                return
            self._deferred_resume = None
            self._deferred_resume_at = 0.0
            self._deferred_resume_task = None
            after = await self.music()
            if (isinstance(after, dict) and after.get('paused') is not False and not after.get('playing')
                    and not after.get('ambient') and not after.get('alarm_ringing')
                    and self.music_identity(after) == self.music_identity(expected_before) and not self.media_busy()):
                await self.music('resume')
            return
        if getattr(self, '_deferred_resume', None) is expected_before:
            self._deferred_resume = None
            self._deferred_resume_at = 0.0
            self._deferred_resume_task = None

    async def play(self, text, from_duck=False, allow_sleep=False, soft_duck=False):
        need_from_duck = bool(from_duck)
        try:
            async with self.voice_lock:
                if self.stopping or self._night_view_active() or self.media_busy() or not await self.client_idle():
                    return False
                cfg_now = load_config()
                path = self.phrase_file(text, cfg_now.get('voice'))
                if not path.exists():
                    if from_duck:
                        await self.music('duck')
                    if not await self.synthesize(cfg_now, text):
                        fb_cfg = {**cfg_now, 'tts_url': '', 'voice': 'zh-CN-XiaoxiaoNeural'}
                        fb_path = self.phrase_file(text, fb_cfg['voice'])
                        if fb_path.exists() or await self.synthesize(fb_cfg, text):
                            path = fb_path
                        else:
                            return False
                    if self.stopping or self._night_view_active() or self.media_busy():
                        return False
                try:
                    pcm_secs = path.stat().st_size / 48000.0
                except OSError:
                    pcm_secs = 0.0
                before = await self.music()
                if isinstance(before, dict) and (before.get('alarm_ringing') or (before.get('sleep_session') and not (from_duck or allow_sleep))):
                    return False
                paused = False
                did_pause_rpc = False
                did_resume_rpc = False
                ducked_amb = False
                soft_ducked = False
                proc, waiter = None, None
                need_from_duck = False
                deferred = getattr(self, '_deferred_resume', None)
                if deferred is not None:
                    def_age = time.monotonic() - getattr(self, '_deferred_resume_at', 0.0)
                    if (def_age <= 20.0 and isinstance(before, dict) and not before.get('playing')
                            and before.get('paused') is not False and not before.get('ambient')
                            and self.music_identity(before) == self.music_identity(deferred)):
                        paused = True
                        before = deferred
                    self._clear_deferred_resume()
                try:
                    if (not paused and soft_duck and not from_duck and isinstance(before, dict)
                            and before.get('soft_duck_ok') is True and (before.get('playing') or before.get('ambient'))):
                        sduck_secs = max(10, int(math.ceil(pcm_secs)) + 6)
                        soft_ducked = bool(await self.music('soft_duck', seconds=sduck_secs))
                        if soft_ducked:
                            await asyncio.sleep(0.15)
                    if not paused and not soft_ducked and isinstance(before, dict) and before.get('playing'):
                        paused = bool(await self.music('pause'))
                        did_pause_rpc = paused
                        if not paused:
                            return False
                    elif not paused and not soft_ducked and isinstance(before, dict) and before.get('ambient'):
                        duck_secs = max(28, int(math.ceil(pcm_secs)) + 8)
                        ducked_amb = bool(await self.music('duck', seconds=duck_secs))
                    if self.stopping or self._night_view_active() or self.media_busy() or not await self.client_idle():
                        return False
                    env = _PLAY_ENV if RUN == _DEFAULT_RUN else dict(os.environ, XDG_RUNTIME_DIR=str(RUN), PULSE_SERVER=f'unix:{RUN}/pulse/native')
                    proc = await asyncio.create_subprocess_exec(
                        'pacat', '--playback', '--rate=24000', '--channels=1', '--format=s16le', str(path),
                        env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                    waiter = asyncio.create_task(proc.wait())
                    deadline = time.monotonic() + max(20.0, pcm_secs + 8.0)
                    while not waiter.done():
                        done, _ = await asyncio.wait((waiter,), timeout=0.4)
                        if not done and (time.monotonic() >= deadline or self.media_busy() or not await self.client_idle()):
                            return False
                    return waiter.result() == 0
                finally:
                    async def _cleanup():
                        nonlocal did_pause_rpc, did_resume_rpc
                        if proc is not None and proc.returncode is None:
                            with contextlib.suppress(ProcessLookupError):
                                proc.terminate()
                            try:
                                await asyncio.wait_for(proc.wait(), 1)
                            except asyncio.TimeoutError:
                                with contextlib.suppress(ProcessLookupError):
                                    proc.kill()
                                await proc.wait()
                        if waiter is not None:
                            await asyncio.gather(waiter, return_exceptions=True)
                        if soft_ducked:
                            await self.music('soft_unduck')
                        if paused:
                            if not self.stopping:
                                if not self.media_busy() and await self.client_idle():
                                    after = await self.music()
                                    if (isinstance(after, dict) and after.get('paused') is not False and not after.get('playing')
                                            and not after.get('ambient') and not after.get('alarm_ringing')
                                            and self.music_identity(after) == self.music_identity(before) and not self.media_busy()):
                                        if await self.music('resume'):
                                            did_pause_rpc = True
                                            did_resume_rpc = True
                                else:
                                    self._set_deferred_resume(before)
                            elif not self.media_busy():
                                with contextlib.suppress(Exception):
                                    async with asyncio.timeout(1.0):
                                        if await self.client_idle():
                                            after = await self.music()
                                            if (isinstance(after, dict) and after.get('paused') is not False and not after.get('playing')
                                                    and not after.get('ambient') and not after.get('alarm_ringing')
                                                    and self.music_identity(after) == self.music_identity(before) and not self.media_busy()):
                                                if await self.music('resume'):
                                                    did_pause_rpc = True
                                                    did_resume_rpc = True
                        if ducked_amb or (from_duck and not did_resume_rpc):
                            await self.music('unduck')
                    cleanup = asyncio.create_task(_cleanup())
                    cancelled = False
                    while not cleanup.done():
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            cancelled = True
                    if cancelled:
                        raise asyncio.CancelledError()
        finally:
            if need_from_duck and self.session is not None and not self.session.closed:
                unduck_t = asyncio.create_task(self.music('unduck'))
                cancelled_outer = False
                while not unduck_t.done():
                    try:
                        await asyncio.shield(unduck_t)
                    except asyncio.CancelledError:
                        cancelled_outer = True
                if cancelled_outer:
                    raise asyncio.CancelledError()

    # -- one check
    def start_check(self, cfg, allow_speak=True, manual=False):
        if self.busy.locked() or (self.check_task is not None and not self.check_task.done()):
            raise RuntimeError('check already running')
        gen = self.generation
        task = asyncio.create_task(self.check(cfg, allow_speak=allow_speak, manual=manual, _generation=gen))
        self.check_task = task
        return task

    async def check(self, cfg, allow_speak=True, manual=False, _generation=None):
        if self.busy.locked():
            raise RuntimeError('check already running')
        async with self.busy:
            task = asyncio.current_task()
            self.check_task = task
            generation = self.generation if _generation is None else _generation
            try:
                return await self._check(cfg, allow_speak, manual, generation)
            except asyncio.CancelledError:
                if not manual:
                    self.reset_streak()
                raise
            finally:
                if self.check_task is task:
                    self.check_task = None

    async def _check(self, cfg, allow_speak, manual, generation):
        entry = {'at': time.time(), 'interval': cfg['interval'], 'manual': manual}
        def active():
            return not self.stopping and self.generation == generation and (manual or load_config()['enabled'])
        def skipped(reason):
            return self.record(dict(entry, skip=reason))
        if not active():
            return skipped('disabled')
        if self.media_busy():
            return skipped('call_or_mirroring')
        if not manual and isinstance(self.focus, dict) and self.focus.get('phase') == 'break':
            return skipped('focus_break')
        try:
            frames, status = await self.snapshot(cfg)
        except Exception as e:
            return skipped(f'camera:{type(e).__name__}')
        if not active():
            return skipped('disabled')
        if status.get('skip'):
            return skipped(status['skip'])
        if not frames:
            return skipped('lens_cover' if status.get('shutter_closed') else 'no_frame')
        if len(frames) < self.burst_of(cfg)[0]:
            return skipped('incomplete_burst')
        entry['at'] = time.time()
        raw_rot = status.get('rot_deg')
        try:
            rot_deg = 0 if isinstance(raw_rot, bool) else int(raw_rot or 0)
        except (TypeError, ValueError):
            rot_deg = 0
        prev_manual_flag = getattr(self, '_cur_manual_check', False)
        self._cur_manual_check = bool(manual)
        cur_lux = read_ambient_lux()
        self._cur_lux = cur_lux
        try:
            r = await self.judge(cfg, frames, rot_deg)
            self.vision_down_logged = False
        except (ValueError, TypeError):
            return skipped('model_result')
        except BufferError:
            return skipped('vision_busy')
        except Exception as e:
            if not self.vision_down_logged:
                LOG.warning('vision unavailable (%s); skipping checks until it is back', type(e).__name__)
                self.vision_down_logged = True
                eng_now = cfg.get('engine') or 'mac'
                if (not manual and allow_speak and not isinstance(e, PermissionError) and active()
                        and not self._in_quiet_night()
                        and (eng_now == 'mac' or (eng_now == 'hybrid' and not self.local_ready()))):
                    self._announce(MAC_OFFLINE_PAUSE)
            return skipped(f'vision:{type(e).__name__}')
        finally:
            self._cur_manual_check = prev_manual_flag
            self._cur_lux = None
            del frames
        if not active():
            return skipped('disabled')
        if cur_lux is not None:
            r['lux'] = cur_lux
        entry.update(r)
        if not manual:
            maybe_auto_update_baseline(r)
        found = self.issues_of(r)
        entry['issues'] = sorted(found)
        if manual:
            if allow_speak and found:
                due_m = [k for k in ISSUES if k in found]
                if due_m and active() and not self.media_busy() and await self.client_idle():
                    if await self.say(due_m[0]):
                        entry['reminded'] = due_m[0]
            return self.record(entry)  # diagnostics don't create extra study minutes or streaks
        if not r.get('present') or r.get('activity') == 'absent':
            self._absent_streak = getattr(self, '_absent_streak', 0) + 1
            self._low_light_streak = 0
        else:
            self._absent_streak = 0
            if cur_lux is not None and 0.15 < cur_lux < LOW_LIGHT_LUX:
                self._low_light_streak = getattr(self, '_low_light_streak', 0) + 1
            else:
                self._low_light_streak = 0
        for k in ISSUES:
            self.streak[k] = self.streak[k] + 1 if k in found else 0
        now = time.monotonic()
        due = [k for k in ISSUES
               if self.streak[k] >= ISSUES[k][0] and now - self.last_said[k] >= cfg['cooldown']]
        if due and allow_speak and now - self.last_any >= cfg['min_gap']:
            if not active():
                return skipped('disabled')
            if not self.media_busy() and await self.client_idle():
                if await self.say(due[0]):
                    reminded_key = due[0]
                    self.last_said[reminded_key] = self.last_any = time.monotonic()
                    self.streak[reminded_key] = 0
                    self._local_issue_streak[reminded_key] = 0
                    if reminded_key in DISTRACTED:
                        for dk in DISTRACTED:
                            self.streak[dk] = 0
                            self._local_issue_streak[dk] = 0
                    entry['reminded'] = reminded_key
                    LOG.info('reminded: %s', reminded_key)
                elif active():
                    entry['deferred'] = due[0]
            elif active():
                entry['deferred'] = due[0]
        elif (not due and allow_speak and getattr(self, '_low_light_streak', 0) >= 2
              and now - getattr(self, '_last_low_light_said', -math.inf) >= LOW_LIGHT_COOLDOWN
              and now - self.last_any >= cfg['min_gap'] and active() and not self._in_quiet_night()):
            if not self.media_busy() and await self.client_idle():
                if await self.play(LOW_LIGHT_PHRASE, soft_duck=True):
                    self._last_low_light_said = self.last_any = time.monotonic()
                    self._low_light_streak = 0
                    entry['low_light_reminded'] = True
                    LOG.info('reminded: low_light (lux=%.2f)', cur_lux or 0.0)
        if not active():
            return skipped('disabled')
        return self.record(entry)

    def record(self, entry):
        if entry.get('skip') and not entry.get('manual'):
            if entry.get('skip') not in ('vision_busy', 'incomplete_burst', 'orientation_changed'):
                self.reset_streak()
        entry = self.append_log(entry)
        if not entry.get('manual') and entry.get('skip') != 'disabled':
            self.last = {k: entry[k] for k in _PUBLIC_KEEP if k in entry}
            self.last_day = local_now(entry['at']).date().isoformat()
        return entry

    @staticmethod
    def append_log(entry):
        entry = dict(entry)
        entry.setdefault('at', time.time())
        dt_now = local_now(entry['at'])
        entry.setdefault('t', dt_now.strftime('%H:%M:%S'))
        LOG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        log_path = LOG_DIR / f"{dt_now.date().isoformat()}.jsonl"
        line_bytes = (json.dumps(entry, ensure_ascii=False) + '\n').encode('utf-8')
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        lfd = os.open(log_path, flags, 0o600)
        try:
            st = os.fstat(lfd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError('Refusing non-regular log file')
            os.fchmod(lfd, 0o600)
            if st.st_size + len(line_bytes) <= 8 * 1024 * 1024:
                with os.fdopen(lfd, 'wb') as f:
                    lfd = -1
                    f.write(line_bytes)
            else:
                LOG.warning('daily study log reached 8 MiB cap; skipping append')
        finally:
            if lfd >= 0:
                os.close(lfd)
        return entry

    def today(self):
        date = local_now().date().isoformat()
        s = summarize_day(date)
        cached = getattr(self, '_today_cache', None)
        if cached and cached[0] is s:
            base = cached[1]
        else:
            base = {'checks': s['checks'], 'present': s['present'],
                    'reminders': {ISSUE_NAMES.get(k, k): v for k, v in s['reminders'].items()},
                    'issues': {ISSUE_NAMES.get(k, k): v for k, v in s['issues'].items()},
                    'focus': {'sessions': s.get('focus_sessions', 0), 'minutes': s.get('focus_minutes', 0)}}
            self._today_cache = (s, base)
        live_m = self.live_focus_today_minutes()
        if live_m > 0:
            return dict(base, focus={'sessions': base['focus']['sessions'], 'minutes': base['focus']['minutes'] + live_m})
        return base

    def live_focus_today_minutes(self) -> int:
        f = self.focus
        if isinstance(f, dict) and f.get('phase') == 'focus' and not (f.get('from_disk') and _boot_clock_unsynced()):
            use_sm = self._focus_use_started_mono(f)
            now_w = time.time()
            max_dur = max(0, int(f.get('minutes') or 0)) * 60.0
            stop_at = now_w if use_sm else min(now_w, float(f.get('ends_at') or now_w))
            elapsed_s = (time.monotonic() - float(f['started_mono'])) if use_sm else (stop_at - float(f.get('started_at') or stop_at))
            elapsed_s = max(0.0, min(elapsed_s, max_dur))
            st_wall = (stop_at - elapsed_s) if use_sm else float(f.get('started_at') or stop_at)
            dt_today = local_now(now_w).replace(hour=0, minute=0, second=0, microsecond=0)
            today_elapsed_s = max(0.0, stop_at - max(st_wall, dt_today.timestamp()))
            return min(max(0, int(today_elapsed_s // 60)), int(f.get('minutes') or 0))
        return 0

    # -- loops
    def _announce(self, text):
        task = asyncio.create_task(self.play(text))
        self.announcements.add(task)
        def finished(task):
            self.announcements.discard(task)
            if not task.cancelled():
                with contextlib.suppress(Exception):
                    task.result()
        task.add_done_callback(finished)
        return task

    def _track_focus_ann(self, task):
        if isinstance(task, asyncio.Task) and not task.done():
            fset = getattr(self, 'focus_announcements', None)
            if fset is not None:
                fset.add(task)
                task.add_done_callback(fset.discard)
        return task

    def _cancel_focus_announcements(self):
        fset = getattr(self, 'focus_announcements', None)
        if fset:
            for task in list(fset):
                task.cancel()
            fset.clear()

    def cancel_tagged_announcements(self, tag):
        tmap = getattr(self, 'tagged_announcements', None)
        if not tmap or not isinstance(tag, str) or not tag:
            return 0
        tset = tmap.pop(tag, None)
        if not tset:
            return 0
        n = 0
        for task in list(tset):
            if not task.done():
                task.cancel()
                n += 1
        tset.clear()
        return n

    def switch(self, on, reason='', announce=True):
        if reason != 'focus' and isinstance(self.focus, dict) and self.focus.get('study_auto'):
            self.focus['study_auto'] = False
            self.save_focus(self.focus)
        with _config_lock_cm():
            cfg = load_config()
            same = (bool(on) == cfg['enabled']) and not (not on and _PRE_NTP_PENDING)
            if not same:
                cfg['enabled'], cfg['enabled_at'] = bool(on), int(time.time()) if on else 0
                if on:
                    self._enabled_mono = time.monotonic()
                    self._enabled_unsynced = _boot_clock_unsynced()
                    self.vision_down_logged = False
                    self._checks_since_vlm = 0
                    self._mac_backoff_until = 0.0
                    self._cloud_backoff_until = 0.0
                    self._cloud_hard_backoff_until = 0.0
                    self._manual_local_warm = False
                else:
                    self._enabled_mono = None
                    self._enabled_unsynced = False
                    self._manual_local_warm = False
                save_config(cfg)
        if same:
            if not on and self.check_task is not None:
                self.check_task.cancel()  # even an idempotent off stops a manual diagnostic
        else:
            self.generation += 1
            self.reset_streak()
            if self.check_task is not None:
                self.check_task.cancel()
            ext = getattr(self, 'external_announcements', ())
            fset = getattr(self, 'focus_announcements', ())
            for task in list(self.announcements):
                if task not in ext and task not in fset:
                    task.cancel()
            self.wake.set()
            LOG.info('switched %s%s', 'on' if on else 'off', f' ({reason})' if reason else '')
            self.append_log({'event': 'on' if on else 'off', 'by': reason or 'home'})
            if announce and not (reason == 'auto_off' and (self._in_quiet_night() or self._night_view_active())):
                self._announce(SWITCH_PHRASES['auto_off' if reason == 'auto_off' else ('on' if on else 'off')])
            if not on:
                _trim_idle_heap()
        return cfg

    async def shutdown(self):
        self.stopping = True
        tasks = list(self.announcements)
        dt = getattr(self, '_deferred_resume_task', None)
        self._deferred_resume_task = None
        if isinstance(dt, asyncio.Task) and not dt.done() and dt is not asyncio.current_task():
            tasks.append(dt)
        if self.focus_task is not None and self.focus_task is not asyncio.current_task():
            tasks.append(self.focus_task)
        if self.runner_task is not None and self.runner_task is not asyncio.current_task():
            tasks.append(self.runner_task)
        if self.check_task is not None:
            tasks.append(self.check_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.local_engine is not None:
            with contextlib.suppress(Exception):
                await self.local_engine.close()
        def_res = getattr(self, '_deferred_resume', None)
        def_age = time.monotonic() - getattr(self, '_deferred_resume_at', 0.0)
        if def_res is not None and def_age <= 20.0 and not self.media_busy() and self.session and not self.session.closed:
            with contextlib.suppress(Exception):
                async def _finish_resume():
                    if await self.client_idle():
                        after = await self.music()
                        if (isinstance(after, dict) and after.get('paused') is not False and not after.get('playing')
                                and not after.get('ambient') and not after.get('alarm_ringing')
                                and self.music_identity(after) == self.music_identity(def_res) and not self.media_busy()):
                            await self.music('resume')
                await asyncio.wait_for(_finish_resume(), timeout=1.2)
            self._clear_deferred_resume()

    async def wait_wake(self, delay):
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.wake.wait(), max(0, delay))

    async def run(self):
        voice_ready, prepared_voice, tried_voice, last_voice_try = False, None, None, -60.0
        prepared_vdir_sig = None
        next_check, last_started, last_finished, generation = 0.0, 0.0, 0.0, self.generation
        while not self.stopping:
            # Clear BEFORE reading state, not after an awaited check: no lost off/on wakeup.
            self.wake.clear()
            cfg = load_config()
            if (self.last_prune is None or time.monotonic() - self.last_prune >= 86400
                    or (not getattr(self, 'pruned_synced', True) and not _boot_clock_unsynced())):
                self.prune()
            try:
                cur_vdir_sig = VOICE_DIR.lstat().st_mtime_ns
            except OSError:
                cur_vdir_sig = None
            v_key = (cfg['tts_url'], cfg['voice'])
            if v_key != prepared_voice or (voice_ready and cur_vdir_sig != prepared_vdir_sig):
                if voice_ready and v_key == prepared_voice:
                    tried_voice = None
                voice_ready = False
            can_prep_tts = bool(cfg['tts_url'] or STATE == Path('/var/lib/thinksmart-study'))
            if not voice_ready and (v_key != tried_voice or time.monotonic() - last_voice_try > 60) and can_prep_tts:
                last_voice_try = time.monotonic()
                tried_voice = v_key
                voice_ready = await self.prepare_voice(cfg)
                prepared_voice = v_key if voice_ready else None
                try:
                    prepared_vdir_sig = VOICE_DIR.lstat().st_mtime_ns if voice_ready else None
                except OSError:
                    prepared_vdir_sig = None
                cfg = load_config()  # switch may have changed while synthesis was in progress
                can_prep_tts = bool(cfg['tts_url'] or STATE == Path('/var/lib/thinksmart-study'))
            if generation != self.generation:
                next_check, last_started, last_finished, generation = 0.0, 0.0, 0.0, self.generation

            def _sync_enabled_clock(c):
                if not c['enabled'] and not _PRE_NTP_PENDING:
                    if getattr(self, '_enabled_mono', None) is not None or getattr(self, '_enabled_unsynced', False):
                        self._enabled_mono = None
                        self._enabled_unsynced = False
                    if isinstance(self.focus, dict) and self.focus.get('study_auto'):
                        self.focus['study_auto'] = False
                        self.save_focus(self.focus)
                    return
                if c['enabled'] and self._enabled_mono is not None and not _boot_clock_unsynced():
                    want_at = max(1, int(time.time() - max(0.0, time.monotonic() - self._enabled_mono)))
                    if getattr(self, '_enabled_unsynced', False) or abs(want_at - int(c.get('enabled_at') or 0)) > 30:
                        with _config_lock_cm():
                            fresh = load_config()
                            if fresh.get('enabled'):
                                fresh['enabled_at'] = want_at
                                save_config(fresh)
                            c.update(fresh)
                        self._enabled_unsynced = False

            _sync_enabled_clock(cfg)
            focus_hold = self._focus_holding_study()
            off_at = None if (focus_hold or getattr(self, '_enabled_unsynced', False)) else auto_off_at(cfg)
            if off_at and time.time() >= off_at:
                self.switch(False, 'auto_off')
                continue
            if not cfg['enabled'] or not self.has_vision_backend(cfg):
                self.reset_streak()
                next_check, last_started, last_finished = 0.0, 0.0, 0.0
                if self.local_engine is not None and not self.busy.locked():
                    with contextlib.suppress(Exception):
                        if self._manual_local_warm:
                            if not self.local_engine.is_running() or await self.local_engine.maybe_unload_idle(90.0):
                                self._manual_local_warm = False
                        else:
                            await self.local_engine.close()
                if not self.voice_lock.locked() and not self.announcements:
                    reap_parent = getattr(self, '_idle_parent_reaper', None)
                    cleared_p = bool(callable(reap_parent) and reap_parent())
                    if getattr(self, '_heap_dirty', False) or cleared_p:
                        self._heap_dirty = False
                        _trim_idle_heap()
                w_alive = bool(self.local_engine is not None and self.local_engine.is_running())
                idle_wait = 30 if w_alive else (15 if _PRE_NTP_PENDING else (60 if not voice_ready and can_prep_tts else 600))
                await self.wait_wake(idle_wait)
                continue
            if self.local_engine is not None and not self.busy.locked():
                with contextlib.suppress(Exception):
                    if (cfg.get('engine') or 'mac') == 'mac' and self.local_engine.is_running():
                        await self.local_engine.close()
                    else:
                        await self.local_engine.maybe_unload_idle()
            if last_started > 0.0:
                next_check = min(next_check, max(last_finished + 15.0, last_started + max(15, self.effective_interval(cfg))))
            delay = max(0, cfg['enabled_at'] + 10 - time.time(), next_check - time.monotonic())
            remaining = max(0, off_at - time.time()) if off_at else None
            if delay:
                wait_s = min(delay, remaining) if remaining is not None else delay
                await self.wait_wake(min(wait_s, 30.0))
                continue
            if self.busy.locked() or (self.check_task is not None and not self.check_task.done()):
                await self.wait_wake(min(1.0, remaining) if remaining is not None else 1.0)
                continue
            started = time.monotonic()
            check = self.start_check(cfg)
            wake = asyncio.create_task(self.wake.wait())
            try:
                while not check.done():
                    focus_hold = self._focus_holding_study()
                    rem = max(0, off_at - time.time()) if (off_at and not focus_hold) else None
                    step_t = min(rem, 30.0) if rem is not None else 30.0
                    done, _ = await asyncio.wait((check, wake), timeout=step_t, return_when=asyncio.FIRST_COMPLETED)
                    if check in done:
                        break
                    if wake not in done:
                        cur_hold = self._focus_holding_study()
                        if off_at and not cur_hold and time.time() >= off_at:
                            self.switch(False, 'auto_off')
                            check.cancel()
                            break
                        continue
                    self.wake.clear()
                    cur_cfg = load_config()
                    _sync_enabled_clock(cur_cfg)
                    cur_hold = self._focus_holding_study()
                    off_at = None if (cur_hold or getattr(self, '_enabled_unsynced', False)) else auto_off_at(cur_cfg)
                    if (not cur_cfg['enabled'] or not self.has_vision_backend(cur_cfg)
                            or self.generation != generation
                            or (off_at and time.time() >= off_at)):
                        if off_at and time.time() >= off_at and cur_cfg['enabled']:
                            self.switch(False, 'auto_off')
                        check.cancel()
                        break
                    wake = asyncio.create_task(self.wake.wait())
                try:
                    await check
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                except Exception as e:
                    self.reset_streak()
                    LOG.warning('check failed: %s', type(e).__name__)
            finally:
                check.cancel()
                wake.cancel()
                await asyncio.gather(check, wake, return_exceptions=True)
            if not check.cancelled():
                last_started = started
                last_finished = time.monotonic()
                next_check = last_finished + max(15, self.effective_interval(load_config()) - (last_finished - started))

    # -- round 109: retrying announcements, pomodoro focus timer
    def _announce_retry(self, text, tries=12, gap=10.0, from_duck=False):
        """Speak text once; if XiaoZhi / a call / AirPlay is busy, retry every gap seconds (tries times)."""
        duck_state = [bool(from_duck)]
        allow_sleep = bool(from_duck)
        async def attempt():
            try:
                for i in range(max(1, tries)):
                    if self.stopping:
                        return False
                    use_duck, duck_state[0] = duck_state[0], False
                    ok = await (self.play(text, from_duck=True, allow_sleep=True) if use_duck else (self.play(text, allow_sleep=True) if allow_sleep else self.play(text)))
                    if ok:
                        return True
                    if i + 1 < tries:
                        await asyncio.sleep(gap)
                LOG.info('announcement dropped after %d tries', tries)
                return False
            finally:
                if duck_state[0]:
                    duck_state[0] = False
                    await self.music('unduck')
                def_res = getattr(self, '_deferred_resume', None)
                def_age = time.monotonic() - getattr(self, '_deferred_resume_at', 0.0)
                if def_res is not None and def_age <= 20.0 and not self.stopping and not self.voice_lock.locked() and not self.media_busy() and await self.client_idle():
                    self._clear_deferred_resume()
                    after = await self.music()
                    if (isinstance(after, dict) and after.get('paused') is not False and not after.get('playing')
                            and not after.get('ambient') and not after.get('alarm_ringing')
                            and self.music_identity(after) == self.music_identity(def_res) and not self.media_busy()):
                        await self.music('resume')
                elif def_res is not None and def_age > 20.0:
                    self._clear_deferred_resume()
        task = asyncio.create_task(attempt())
        self.announcements.add(task)

        def finished(task):
            self.announcements.discard(task)
            if duck_state[0]:
                duck_state[0] = False
                if not self.stopping:
                    ut = asyncio.create_task(self.music('unduck'))
                    self.announcements.add(ut)
                    ut.add_done_callback(self.announcements.discard)
            if not task.cancelled():
                with contextlib.suppress(Exception):
                    task.result()
        task.add_done_callback(finished)
        return task

    @staticmethod
    def load_focus():
        try:
            raw = json.loads(_read_regular_text(FOCUS_PATH, 65536, private=True))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or raw.get('phase') not in ('focus', 'break'):
            return None
        try:
            started, ends = float(raw['started_at']), float(raw['ends_at'])
            minutes, brk = raw['minutes'], raw.get('break_minutes', 5)
        except (KeyError, TypeError, ValueError):
            return None
        if (not (math.isfinite(started) and math.isfinite(ends)) or type(minutes) is not int or not 1 <= minutes <= 180
                or type(brk) is not int or not 0 <= brk <= 60):
            return None
        return {'phase': raw['phase'], 'started_at': started, 'ends_at': ends, 'minutes': minutes,
                'break_minutes': brk, 'with_study': raw.get('with_study') is True,
                'study_auto': raw.get('study_auto') is True, 'from_disk': True}

    @staticmethod
    def save_focus(focus):
        if focus is None:
            with contextlib.suppress(OSError):
                if not FOCUS_PATH.is_symlink():
                    FOCUS_PATH.unlink(missing_ok=True)
            return
        clean_focus = {k: v for k, v in focus.items() if k not in ('from_disk', 'started_mono', 'ends_mono', '_mono_started_at', '_mono_ends_at', 'unsynced')}
        created = False
        tmp = FOCUS_PATH.parent / f'.{FOCUS_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp'
        try:
            FOCUS_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if FOCUS_PATH.is_symlink():
                raise OSError('Refusing symlink focus path')
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            created = True
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(json.dumps(clean_focus))
                f.flush()
                os.fsync(f.fileno())
            if FOCUS_PATH.is_symlink():
                raise OSError('Refusing symlink focus path')
            os.replace(tmp, FOCUS_PATH)
            created = False
        except OSError:
            LOG.warning('could not save the focus timer')
        finally:
            if created:
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)

    def focus_public(self):
        f = self.focus
        if not f:
            return {'phase': None}
        cap = (f['minutes'] if f['phase'] == 'focus' else max(1, f['break_minutes'])) * 60
        if self._focus_use_ends_mono(f):
            rem_s = float(f['ends_mono']) - time.monotonic()
            if not _boot_clock_unsynced():
                now_w = time.time()
                want_end = now_w + rem_s
                if abs(want_end - float(f.get('ends_at') or 0)) > 5.0:
                    f['ends_at'] = want_end
                    f['started_at'] = want_end - cap
                    f['_mono_ends_at'] = want_end
                    f['_mono_started_at'] = f['started_at']
                    f['unsynced'] = True
        else:
            rem_s = float(f['ends_at']) - time.time()
        return {'phase': f['phase'], 'minutes': f['minutes'], 'break_minutes': f['break_minutes'],
                'started_at': f['started_at'], 'ends_at': f['ends_at'],
                'remaining': min(cap, max(0, int(math.ceil(rem_s)))),
                'with_study': f['with_study']}

    def focus_start(self, minutes, break_minutes=5, with_study=True):
        prev = self.focus
        study_auto = bool(prev and prev['phase'] == 'focus' and prev.get('study_auto'))
        if prev and prev['phase'] == 'focus' and not (prev.get('from_disk') and _boot_clock_unsynced()):
            use_sm = self._focus_use_started_mono(prev)
            stop_at = time.time() if use_sm else min(time.time(), float(prev['ends_at']))
            elapsed_s = (time.monotonic() - float(prev['started_mono'])) if use_sm else (stop_at - float(prev['started_at']))
            done = max(0, int(elapsed_s // 60))
            st_prev = (stop_at - elapsed_s) if use_sm else float(prev.get('started_at') or stop_at)
            self._append_focus_end_log('focus_stop', st_prev, stop_at, prev['minutes'], min(done, prev['minutes']), reason='restart')
        cfg = load_config()
        was_enabled_on_disk = bool(cfg['enabled'] or _PRE_NTP_PENDING)
        if with_study and not was_enabled_on_disk:
            self.switch(True, 'focus', announce=False)
            study_auto = True
        elif not with_study and study_auto and was_enabled_on_disk:
            self.switch(False, 'focus', announce=False)
            study_auto = False
        self._cancel_focus_announcements()
        now = time.time()
        mono = time.monotonic()
        self.focus = {'phase': 'focus', 'started_at': now, 'ends_at': now + minutes * 60, 'minutes': minutes,
                      'break_minutes': break_minutes, 'with_study': bool(with_study), 'study_auto': study_auto,
                      'started_mono': mono, 'ends_mono': mono + minutes * 60,
                      '_mono_started_at': now, '_mono_ends_at': now + minutes * 60, 'unsynced': _boot_clock_unsynced()}
        self.save_focus(self.focus)
        self.append_log({'event': 'focus_start', 'minutes': minutes})
        LOG.info('focus started: %d min (+%d break, companion %s)', minutes, break_minutes, 'on' if with_study else 'off')
        self._poke_display()
        self.focus_wake.set()
        self._track_focus_ann(self._announce(focus_start_phrase(minutes)))
        return self.focus_public()

    def _append_focus_end_log(self, event_name: str, started_at: float, end_at: float, total_minutes: int, done_minutes: int, reason: str = ''):
        """Split cross-midnight focus sessions across Day 1 (23:59:59) and Day 2 so neither day gets distorted Pomodoro minutes."""
        try:
            st_f = float(started_at)
            en_f = float(end_at)
        except (TypeError, ValueError):
            st_f = en_f = time.time()
        dt_st = local_now(st_f)
        dt_en = local_now(en_f)
        if dt_st.date() != dt_en.date() and en_f > st_f and done_minutes > 0:
            midnight_dt = dt_en.replace(hour=0, minute=0, second=0, microsecond=0)
            pre_s = max(0.0, midnight_dt.timestamp() - st_f)
            pre_m = min(done_minutes, max(0, int(round(pre_s / 60.0))))
            post_m = max(0, done_minutes - pre_m)
            if pre_m > 0 and post_m <= 0:
                d1_ts = midnight_dt.timestamp() - 1.0
                if event_name == 'focus_done':
                    self.append_log({'event': 'focus_done', 'minutes': pre_m, 'at': d1_ts, 't': '23:59:59'})
                else:
                    self.append_log({'event': 'focus_stop', 'minutes': total_minutes, 'minutes_done': pre_m, 'by': reason, 'at': d1_ts, 't': '23:59:59'})
                return
            if pre_m > 0:
                self.append_log({
                    'event': 'focus_stop',
                    'minutes': total_minutes,
                    'minutes_done': pre_m,
                    'by': 'midnight',
                    'at': midnight_dt.timestamp() - 1.0,
                    't': '23:59:59',
                })
            if event_name == 'focus_done':
                self.append_log({'event': 'focus_done', 'minutes': post_m, 'at': en_f})
            else:
                self.append_log({'event': 'focus_stop', 'minutes': total_minutes, 'minutes_done': post_m, 'by': reason, 'at': en_f})
            return
        if event_name == 'focus_done':
            self.append_log({'event': 'focus_done', 'minutes': done_minutes, 'at': en_f})
        else:
            self.append_log({'event': 'focus_stop', 'minutes': total_minutes, 'minutes_done': done_minutes, 'by': reason, 'at': en_f})

    def focus_stop(self, reason='home'):
        self._cancel_focus_announcements()
        f = self.focus
        if not f:
            return self.focus_public()
        if f['phase'] == 'focus':
            if not (f.get('from_disk') and _boot_clock_unsynced()):
                use_sm = self._focus_use_started_mono(f)
                stop_at = time.time() if use_sm else min(time.time(), float(f['ends_at']))
                elapsed_s = (time.monotonic() - float(f['started_mono'])) if use_sm else (stop_at - float(f['started_at']))
                done = min(max(0, int(elapsed_s // 60)), f['minutes'])
                st_wall = (stop_at - elapsed_s) if use_sm else float(f.get('started_at') or stop_at)
                self._append_focus_end_log('focus_stop', st_wall, stop_at, f['minutes'], done, reason)
            if f.get('study_auto') and load_config()['enabled']:
                with contextlib.suppress(OSError):
                    self.switch(False, 'focus', announce=False)
        self.focus = None
        self.save_focus(None)
        LOG.info('focus stopped (%s)', reason)
        self.focus_wake.set()
        self.wake.set()
        return self.focus_public()

    async def focus_loop(self):
        while not self.stopping:
            try:
                self.focus_wake.clear()
                f = self.focus
                if not f:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self.focus_wake.wait(), 3600)
                    continue
                if f.get('from_disk'):
                    if _boot_clock_unsynced():
                        with contextlib.suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(self.focus_wake.wait(), 5.0)
                        continue
                    f.pop('from_disk', None)
                dur_s = (f['minutes'] if f['phase'] == 'focus' else max(1, f['break_minutes'])) * 60
                use_mono = self._focus_use_ends_mono(f)
                if use_mono and not _boot_clock_unsynced():
                    rem_m = float(f['ends_mono']) - time.monotonic()
                    want_end = time.time() + rem_m
                    if f.get('unsynced') or abs(want_end - float(f.get('ends_at') or 0)) > 5.0:
                        f['ends_at'] = want_end
                        f['started_at'] = want_end - dur_s
                        f['_mono_ends_at'] = want_end
                        f['_mono_started_at'] = f['started_at']
                        f.pop('unsynced', None)
                        self.save_focus(f)
                delay = (float(f['ends_mono']) - time.monotonic()) if use_mono else (float(f['ends_at']) - time.time())
                if delay > 0:
                    if f.get('phase') in ('focus', 'break'):
                        self._poke_display()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self.focus_wake.wait(), min(delay, 15.0))
                    continue
                fresh = (-delay < FOCUS_STALE) if use_mono else ((time.time() - f['ends_at']) < FOCUS_STALE)
                if fresh:
                    self._poke_display()
                if f['phase'] == 'focus':
                    done_at = (time.time() + max(-FOCUS_STALE, min(0.0, delay))) if use_mono else min(time.time(), f['ends_at'])
                    st_wall = (done_at - f['minutes'] * 60.0) if use_mono else float(f.get('started_at') or (done_at - f['minutes'] * 60.0))
                    self._append_focus_end_log('focus_done', st_wall, done_at, f['minutes'], f['minutes'])
                    if f.get('study_auto') and load_config()['enabled']:
                        with contextlib.suppress(OSError):
                            self.switch(False, 'focus', announce=False)
                    brk = f['break_minutes']
                    if brk and fresh:
                        now = time.time()
                        mono_b = time.monotonic()
                        self.focus = {'phase': 'break', 'started_at': now, 'ends_at': now + brk * 60,
                                      'minutes': f['minutes'], 'break_minutes': brk,
                                      'with_study': f['with_study'], 'study_auto': False,
                                      'started_mono': mono_b, 'ends_mono': mono_b + brk * 60,
                                      '_mono_started_at': now, '_mono_ends_at': now + brk * 60, 'unsynced': _boot_clock_unsynced()}
                    else:
                        self.focus = None
                    self.save_focus(self.focus)
                    self.wake.set()
                    LOG.info('focus done (%d min)', f['minutes'])
                    if fresh:
                        self._track_focus_ann(self._announce_retry(focus_done_phrase(brk)))
                else:
                    self.focus = None
                    self.save_focus(None)
                    self.wake.set()
                    if fresh:
                        self._track_focus_ann(self._announce_retry(FOCUS_BREAK_OVER))
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.exception('focus_loop error')
                await asyncio.sleep(2.0)

    def prune(self):
        self.last_prune = time.monotonic()
        self.pruned_synced = not _boot_clock_unsynced()
        synced_ok = self.pruned_synced or LOG_DIR != Path('/var/lib/thinksmart-study/log')
        # synthesized one-off texts (message read-outs) are not kept forever; fixed phrases stay
        self._cap_dynamic_voices(cutoff_ts=(time.time() - VOICE_DYNAMIC_DAYS * 86400) if synced_ok else None)
        if synced_ok:
            cutoff = local_now().date() - dt.timedelta(days=29)
            max_log_bytes = int(os.environ.get('TS_STUDY_LOG_MAX_BYTES', str(24 * 1024 * 1024)) or (24 * 1024 * 1024))
            kept_logs = []
            total_log_bytes = 0
            for f in LOG_DIR.glob('*.jsonl'):
                try:
                    st_l = f.lstat()
                    if not stat.S_ISREG(st_l.st_mode):
                        continue
                    f_dt = dt.date.fromisoformat(f.stem)
                    if f_dt < cutoff:
                        f.unlink(missing_ok=True)
                        key = str(f)
                        with _CACHE_LOCK:
                            _DAY_CACHE.pop(key, None)
                            _DAY_PUBLIC_CACHE.pop(key, None)
                            _SUMMARY_CACHE.pop(key, None)
                    else:
                        total_log_bytes += st_l.st_size
                        kept_logs.append((f_dt, st_l.st_size, f))
                except (OSError, ValueError):
                    LOG.warning('could not prune an old study log')
            if total_log_bytes > max_log_bytes:
                recent_floor = local_now().date() - dt.timedelta(days=7)
                target_log_bytes = int(max_log_bytes * 0.75)
                kept_logs.sort(key=lambda item: item[0])
                for f_dt, sz, f in kept_logs:
                    if total_log_bytes <= target_log_bytes:
                        break
                    if f_dt >= recent_floor:
                        continue
                    with contextlib.suppress(OSError):
                        f.unlink(missing_ok=True)
                        total_log_bytes -= sz
                        key = str(f)
                        with _CACHE_LOCK:
                            _DAY_CACHE.pop(key, None)
                            _DAY_PUBLIC_CACHE.pop(key, None)
                            _SUMMARY_CACHE.pop(key, None)
        if self.pruned_synced:
            now_wall = time.time()
            for base_dir in (STATE, VOICE_DIR, LOG_DIR):
                with contextlib.suppress(OSError):
                    for f in base_dir.iterdir():
                        if not (f.name.startswith('.') and (f.name.endswith('.tmp') or f.name.endswith('.mp3'))):
                            continue
                        with contextlib.suppress(OSError):
                            st = f.lstat()
                            if stat.S_ISREG(st.st_mode) and (now_wall - st.st_mtime) > 3600:
                                f.unlink(missing_ok=True)

    async def supervise(self):
        while not self.stopping:
            try:
                await self.run()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.reset_streak()
                LOG.error('study loop failed (%s); retry in 10s', type(exc).__name__)
                await asyncio.sleep(10)


# ---- parent page data -------------------------------------------------------------------
_CACHE_LOCK = threading.Lock()
_DAY_CACHE = {}
_DAY_PUBLIC_CACHE = {}
_SUMMARY_CACHE = {}
_STATIC_CACHE = {}
_PUBLIC_KEEP = ('t', 'skip', 'event', 'by', 'present', 'posture', 'too_close', 'activity', 'focused',
                'note', 'issues', 'reminded', 'deferred', 'frames', 'at', 'interval', 'manual',
                'minutes', 'minutes_done', 'engine_used', 'emotion', 'emotion_cn', 'valence', 'arousal',
                'fatigue', 'lux', 'vlm_reason', 'ms', 'local_ms', 'vlm_ms', 'cloud_model', 'cloud_tokens')


def _etag_of(raw_bytes):
    return f'"{hashlib.blake2b(raw_bytes, digest_size=8).hexdigest()}"'


def read_static(path, with_etag=False, with_gz=False):
    key = str(path)
    now_m = time.monotonic()
    is_prod_st = key.startswith('/usr/local/share/thinksmart-study/')
    cached = _STATIC_CACHE.get(key)
    if is_prod_st and cached and len(cached) >= 5 and (now_m - cached[4]) < 2.0:
        data, etag, gz_data = cached[1], cached[2], cached[3]
    else:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1048576:
            raise OSError('Not a regular static asset')
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        if cached and len(cached) >= 5 and cached[0] == sig:
            data, etag, gz_data = cached[1], cached[2], cached[3]
            _STATIC_CACHE[key] = (sig, data, etag, gz_data, now_m)
        else:
            import gzip as _gz
            sig, data = _read_regular_bytes(path, 1048576)
            etag = _etag_of(data)
            gz_data = _gz.compress(data, compresslevel=6) if (key.endswith('.html') and len(data) >= 1024) else None
            _STATIC_CACHE[key] = (sig, data, etag, gz_data, now_m)
    if with_gz:
        return data, etag, gz_data
    return (data, etag) if with_etag else data


def read_day(date, _sig=None):
    path = LOG_DIR / f'{date}.jsonl'
    key = str(path)
    try:
        if _sig is None:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                raise OSError('Not a regular log file')
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        else:
            sig = _sig
        with _CACHE_LOCK:
            cached = _DAY_CACHE.get(key)
            if cached and cached[0] == sig:
                return cached[1]
        lines = _read_regular_text(path, 8 * 1024 * 1024, private=True).splitlines()
    except (OSError, UnicodeDecodeError):
        with _CACHE_LOCK:
            _DAY_CACHE.pop(key, None)
            _DAY_PUBLIC_CACHE.pop(key, None)
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    res = sorted(out, key=lambda e: str(e.get('t', '')))
    with _CACHE_LOCK:
        if len(_DAY_CACHE) >= 4 and key not in _DAY_CACHE:
            _DAY_CACHE.pop(next(iter(_DAY_CACHE)), None)
        _DAY_CACHE[key] = (sig, res)
    return res


def read_day_public(date):
    path = LOG_DIR / f'{date}.jsonl'
    key = str(path)
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise OSError('Not a regular log file')
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        with _CACHE_LOCK:
            _DAY_CACHE.pop(key, None)
            _DAY_PUBLIC_CACHE.pop(key, None)
        return []
    with _CACHE_LOCK:
        cached = _DAY_PUBLIC_CACHE.get(key)
        if cached and cached[0] == sig:
            return cached[1]
    entries = read_day(date, sig)
    if not entries:
        return []
    res = [{k: e[k] for k in _PUBLIC_KEEP if k in e} for e in entries]
    with _CACHE_LOCK:
        if len(_DAY_PUBLIC_CACHE) >= 4 and key not in _DAY_PUBLIC_CACHE:
            _DAY_PUBLIC_CACHE.pop(next(iter(_DAY_PUBLIC_CACHE)), None)
        _DAY_PUBLIC_CACHE[key] = (sig, res)
    return res


def summarize(entries, pre_sorted=False):
    s = {'checks': 0, 'present': 0, 'focused': 0, 'issues': {}, 'reminders': {}, 'first': None, 'last': None,
         'present_seconds': 0.0, 'focused_seconds': 0.0, 'focus_sessions': 0, 'focus_minutes': 0}
    previous = None
    enabled = None  # old logs before switch events are still readable
    ordered = entries if pre_sorted else sorted(entries, key=lambda item: str(item.get('t', '')))
    for e in ordered:
        try:
            clock = dt.time.fromisoformat(e['t'])
            second = clock.hour * 3600 + clock.minute * 60 + clock.second
        except (KeyError, TypeError, ValueError):
            continue
        ev = e.get('event')
        if isinstance(ev, str) and ev.startswith('focus_'):
            # pomodoro events (round 109) do not interrupt the check timeline
            if ev == 'focus_done':
                s['focus_sessions'] += 1
                s['focus_minutes'] += _focus_minutes(e.get('minutes'))
            elif ev == 'focus_stop':
                s['focus_minutes'] += _focus_minutes(e.get('minutes_done'))
            continue
        if e.get('event') in ('on', 'off'):
            enabled = e['event'] == 'on'
            previous = second
            continue
        if e.get('manual'):
            continue
        if 'skip' in e:
            previous = second
            continue
        try:
            r = parse_result(e)
        except (TypeError, ValueError):
            previous = second
            continue
        interval = e.get('interval', 60)
        if type(interval) not in (int, float) or not math.isfinite(interval) or not 30 <= interval <= 600:
            interval = 60
        seconds = max(0, min(interval, second - previous if previous is not None else second))
        previous = second
        if enabled is False:
            continue
        s['checks'] += 1
        s['first'] = s['first'] or e['t']
        s['last'] = e['t']
        # Derive labels from validated observations, not arbitrary/missing log issue fields.
        issues = Companion.issues_of(r)
        if r['present']:
            s['present'] += 1
            s['present_seconds'] += seconds
            if not issues & DISTRACTED:
                s['focused'] += 1
                s['focused_seconds'] += seconds
        for key in issues:
            s['issues'][key] = s['issues'].get(key, 0) + 1
        if isinstance(e.get('reminded'), str) and e['reminded'] in ISSUES:
            key = e['reminded']
            s['reminders'][key] = s['reminders'].get(key, 0) + 1
    return s


_EMPTY_SUMMARY = summarize((), pre_sorted=True)


def summarize_day(date):
    path = LOG_DIR / f'{date}.jsonl'
    key = str(path)
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise OSError('Not a regular log file')
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        with _CACHE_LOCK:
            _SUMMARY_CACHE.pop(key, None)
        return _EMPTY_SUMMARY
    with _CACHE_LOCK:
        cached = _SUMMARY_CACHE.get(key)
        if cached and cached[0] == sig:
            return cached[1]
    res = summarize(read_day(date, sig), pre_sorted=True)
    with _CACHE_LOCK:
        if len(_SUMMARY_CACHE) >= 32 and key not in _SUMMARY_CACHE:
            _SUMMARY_CACHE.pop(next(iter(_SUMMARY_CACHE)), None)
        _SUMMARY_CACHE[key] = (sig, res)
    return res


def app_for(c):
    def _is_trusted_host(host_hdr) -> bool:
        if not host_hdr or not isinstance(host_hdr, str):
            return False
        raw = host_hdr.strip()
        if not raw or any(c in raw for c in ('/', '\\', '?', '#', '@', ' ', '\t', '\r', '\n')):
            return False
        try:
            sp = urlsplit(f'//{raw}')
            _ = sp.port
            hn = sp.hostname
        except ValueError:
            return False
        if not hn or sp.username is not None or sp.password is not None or sp.path or sp.query or sp.fragment:
            return False
        hn_ip = hn.split('%', 1)[0] if '%' in hn else hn
        try:
            ip = ipaddress.ip_address(hn_ip)
            if getattr(ip, 'ipv4_mapped', None) is not None:
                ip = ip.ipv4_mapped
            return not (ip.is_global or ip.is_multicast or ip.is_unspecified)
        except ValueError:
            pass
        if '%' in hn:
            return False
        hn_clean = hn[:-1].lower() if hn.endswith('.') else hn.lower()
        if not hn_clean or '..' in hn_clean:
            return False
        if hn_clean == 'localhost' or '.' not in hn_clean:
            return True
        return hn_clean.endswith(('.local', '.lan', '.home', '.internal', '.home.arpa'))

    def cors(request, resp):
        origin = request.headers.get('Origin')
        if origin in KIOSK_ORIGINS:
            resp.headers['Access-Control-Allow-Origin'] = origin
            resp.headers['Access-Control-Allow-Methods'] = 'GET, POST'
            resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, If-None-Match'
            resp.headers['Access-Control-Expose-Headers'] = 'ETag'
            resp.headers['Vary'] = 'Origin'
        return resp

    def _is_trusted_peer(peer) -> bool:
        if peer is None:
            return True
        try:
            ip = ipaddress.ip_address(str(peer).split('%', 1)[0])
            if getattr(ip, 'ipv4_mapped', None) is not None:
                ip = ip.ipv4_mapped
            return not (ip.is_global or ip.is_multicast or ip.is_unspecified)
        except ValueError:
            return False

    @web.middleware
    async def input_errors(request, handler):
        is_kiosk_api = request.remote in ('127.0.0.1', '::1') and request.path.startswith('/api/study')
        try:
            if not _is_trusted_peer(request.remote) or not _is_trusted_host(request.headers.get('Host')):
                raise web.HTTPForbidden()
            sfs = (request.headers.get('Sec-Fetch-Site') or '').strip().lower()
            if sfs == 'cross-site' and not (
                is_kiosk_api and request.headers.get('Origin') in KIOSK_ORIGINS
            ):
                raise web.HTTPForbidden()
            if request.path.startswith('/api/parent/') and sfs not in ('', 'same-origin', 'none'):
                raise web.HTTPForbidden()
            response = await handler(request)
        except (json.JSONDecodeError, UnicodeDecodeError):
            response = web.json_response({'ok': False, 'error': 'invalid JSON'}, status=400)
            if is_kiosk_api:
                cors(request, response)
        except OSError:
            response = web.json_response({'ok': False, 'error': 'storage unavailable'}, status=503)
            if is_kiosk_api:
                cors(request, response)
        except web.HTTPException as exc:
            exc.headers.setdefault('Cache-Control', 'no-store')
            if is_kiosk_api and exc.status != 403:
                cors(request, exc)
            raise
        response.headers.setdefault('Cache-Control', 'no-store')
        return response

    app = web.Application(client_max_size=4096, middlewares=[input_errors])

    def local(request):
        if request.remote not in ('127.0.0.1', '::1'):
            raise web.HTTPForbidden()
        try:
            hn = (urlsplit(f"//{request.headers.get('Host') or ''}").hostname or '').lower().rstrip('.')
        except ValueError:
            raise web.HTTPForbidden()
        if hn not in ('127.0.0.1', 'localhost', '::1'):
            raise web.HTTPForbidden()

    def local_json(request, optional=False):
        local(request)
        origin = request.headers.get('Origin')
        if origin is not None and origin not in KIOSK_ORIGINS:
            raise web.HTTPForbidden()
        if request.can_read_body and request.content_type != 'application/json':
            raise web.HTTPUnsupportedMediaType()
        if not optional and not request.can_read_body:
            raise web.HTTPBadRequest()

    _etag_memo = {}

    def _etag_of(raw_bytes):
        return f'"{hashlib.blake2b(raw_bytes, digest_size=8).hexdigest()}"'

    def _json_etag_resp(request, payload, sem=None, slot_extra=None):
        slot = request.path if slot_extra is None else (request.path, slot_extra)
        if sem is not None:
            hit = _etag_memo.get(slot)
            if hit and hit[0] == sem:
                body, etag = hit[1], hit[2]
            else:
                body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                sem_b = body if sem is payload else json.dumps(sem, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                etag = _etag_of(sem_b)
                if len(_etag_memo) >= 16 and slot not in _etag_memo:
                    _etag_memo.clear()
                _etag_memo[slot] = (sem, body, etag)
        else:
            body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            hit = _etag_memo.get(slot)
            if hit and hit[0] == body:
                etag = hit[2]
            else:
                etag = _etag_of(body)
                if len(_etag_memo) >= 16 and slot not in _etag_memo:
                    _etag_memo.clear()
                _etag_memo[slot] = (body, body, etag)
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers={'ETag': etag})
        return web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag})

    def _effective_auto_off(cfg):
        off = auto_off_at(cfg)
        f = c.focus
        if off and f and f.get('phase') == 'focus' and f.get('with_study') and type(f.get('ends_at')) in (int, float):
            return max(off, int(math.ceil(f['ends_at'])))
        return off

    def state(cfg):
        return {'enabled': cfg['enabled'], 'since': cfg['enabled_at'] or None,
                'auto_off_at': _effective_auto_off(cfg), 'auto_off_hours': cfg.get('auto_off_hours'),
                'engine': cfg.get('engine', 'mac'), 'hybrid_vlm_every': cfg.get('hybrid_vlm_every', 4),
                'local_emotion': bool(cfg.get('local_emotion', True)), 'local_engine': c.local_status(),
                'cloud_llm_entry': cfg.get('cloud_llm_entry', ''),
                'cloud_llm': dict(public_cloud_llm_info(cfg), calls_today=c.cloud_calls_today()),
                'baseline': load_baseline(), 'lux': read_ambient_lux(),
                'last': c.last_today(), 'today': c.today(), 'focus': c.focus_public(),
                'vision_down': bool(c.vision_down_logged)}

    async def status(request):
        local(request)
        st = state(load_config())
        sem = dict(st)
        if type(sem.get('lux')) in (int, float):
            sem['lux'] = int(round(float(sem['lux']) / 2.0) * 2)
        return cors(request, _json_etag_resp(request, st, sem))

    async def preflight(request):
        local(request)
        return cors(request, web.Response(status=204))

    async def toggle(request):
        local_json(request)
        body = await request.json()
        if not isinstance(body, dict) or type(body.get('enabled')) is not bool:
            return cors(request, web.json_response({'ok': False}, status=400))
        if body['enabled']:
            cfg_now = load_config()
            if not cfg_now['enabled']:
                ok_v, err_v, is_mac_off = await c.can_start_vision(cfg_now)
                if not ok_v:
                    LOG.warning('switch on refused: %s', err_v)
                    c._announce(err_v)
                    return cors(request, web.json_response(dict(ok=False, error=err_v, mac_offline=is_mac_off,
                                                                **state(cfg_now))))
        return cors(request, web.json_response(dict(ok=True, **state(c.switch(body['enabled'])))))

    async def config_get(request):
        """2026-11-25 Claude：设置页「学习」这一栏要显示的几个数（不含地址和密钥）。"""
        local(request)
        cfg = load_config()
        n, gap = c.burst_of(cfg)
        out_c = {'ok': True, 'enabled': bool(cfg['enabled']), 'interval': cfg['interval'],
                 'cooldown': cfg['cooldown'], 'min_gap': cfg['min_gap'], 'burst_frames': n,
                 'burst_gap': gap, 'auto_off_hours': cfg.get('auto_off_hours') or 0,
                 'engine': cfg.get('engine', 'mac'), 'hybrid_vlm_every': cfg.get('hybrid_vlm_every', 4),
                 'local_emotion': bool(cfg.get('local_emotion', True)), 'local_engine': c.local_status(),
                 'cloud_llm_entry': cfg.get('cloud_llm_entry', ''),
                 'cloud_llm': dict(public_cloud_llm_info(cfg), calls_today=c.cloud_calls_today())}
        return cors(request, _json_etag_resp(request, out_c, out_c))

    async def config(request):
        local_json(request)
        body = await request.json()
        if not isinstance(body, dict) or not body:
            raise web.HTTPBadRequest()
        limits = {'interval': (30, 600), 'cooldown': (60, 3600), 'min_gap': (30, 1800),
                  'auto_off_hours': (0, 12), 'burst_frames': (1, 4), 'burst_gap': (1, 8),
                  'hybrid_vlm_every': (0, 20)}
        updates = {}
        for key, value in body.items():
            if key == 'engine':
                if not isinstance(value, str) or value not in ENGINES:
                    raise web.HTTPBadRequest()
                updates[key] = value
                continue
            if key == 'local_emotion':
                if type(value) is not bool:
                    raise web.HTTPBadRequest()
                updates[key] = value
                continue
            if key == 'cloud_llm_entry':
                if not isinstance(value, str) or len(value) > 64 or any(ord(ch) < 32 for ch in value):
                    raise web.HTTPBadRequest()
                updates[key] = value.strip()
                continue
            valid_type = type(value) in (int, float) if key == 'burst_gap' else type(value) is int
            if key not in limits or not valid_type:
                raise web.HTTPBadRequest()
            if isinstance(value, float) and not math.isfinite(value):
                raise web.HTTPBadRequest()
            if not limits[key][0] <= value <= limits[key][1]:
                raise web.HTTPBadRequest()
            updates[key] = value
        with _config_lock_cm():
            cfg = load_config()
            old_eng = cfg.get('engine')
            old_entry = cfg.get('cloud_llm_entry', '')
            if _PRE_NTP_PENDING:
                with contextlib.suppress(OSError, ValueError):
                    raw_disk = json.loads(_read_regular_text(CONFIG_PATH, 262144, private=True))
                    if isinstance(raw_disk, dict) and type(raw_disk.get('enabled')) is bool and raw_disk['enabled']:
                        cfg['enabled'] = True
                        if type(raw_disk.get('enabled_at')) in (int, float) and math.isfinite(raw_disk['enabled_at']):
                            cfg['enabled_at'] = raw_disk['enabled_at']
            cfg.update(updates)
            save_config(cfg)
        if ('engine' in updates or 'cloud_llm_entry' in updates
                or cfg.get('engine') != old_eng or cfg.get('cloud_llm_entry', '') != old_entry):
            c._cloud_backoff_until = 0.0
            c._cloud_hard_backoff_until = 0.0
            c._mac_backoff_until = 0.0
            c.vision_down_logged = False
            c._local_issue_streak = {k: 0 for k in ISSUES}
        c.wake.set()
        return cors(request, web.json_response({'ok': True}))

    async def check_now(request):
        local_json(request, optional=True)
        body = await request.json() if request.can_read_body else {}
        if not isinstance(body, dict) or type(body.get('speak', False)) is not bool:
            raise web.HTTPBadRequest()
        if c.busy.locked() or (c.check_task is not None and not c.check_task.done()):
            raise web.HTTPConflict(text='已有检查正在进行')
        try:
            task = c.start_check(load_config(), allow_speak=body.get('speak', False), manual=True)
        except RuntimeError:
            raise web.HTTPConflict(text='已有检查正在进行')
        try:
            res_now = await task
            return cors(request, web.json_response(res_now))
        except RuntimeError:
            raise web.HTTPConflict(text='已有检查正在进行')
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            if cur is not None and cur.cancelling():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            return cors(request, web.json_response({'ok': False, 'skip': 'disabled'}, status=409))
        finally:
            if not load_config().get('enabled') and c.local_engine is not None and c.local_engine.is_running():
                c._manual_local_warm = True
                c.wake.set()

    async def calibrate(request):
        local_json(request, optional=True)
        body = await request.json() if request.can_read_body else {}
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        if 'clear' in body and type(body['clear']) is not bool:
            raise web.HTTPBadRequest()
        if body.get('clear') is True:
            if c.busy.locked() or (c.check_task is not None and not c.check_task.done()):
                raise web.HTTPConflict(text='已有检测正在进行，请稍后再清除校准')
            async with c.busy:
                cleared = clear_baseline()
            return cors(request, web.json_response({'ok': True, 'cleared': cleared, 'baseline': None}))
        if c.busy.locked() or (c.check_task is not None and not c.check_task.done()):
            raise web.HTTPConflict(text='已有检测正在进行，请稍后再校准')
        async with c.busy:
            try:
                cal = await c.calibrate_posture(load_config())
            except (ValueError, RuntimeError) as exc:
                return cors(request, web.json_response({'ok': False, 'error': str(exc)}, status=400))
            except OSError:
                return cors(request, web.json_response({'ok': False, 'error': '保存校准基线失败，请检查磁盘空间'}, status=500))
        return cors(request, web.json_response({'ok': True, 'baseline': cal}))

    async def test_cloud(request):
        local_json(request, optional=True)
        body = await request.json() if request.can_read_body else {}
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        entry_ov = None
        if 'cloud_llm_entry' in body:
            raw_ov = body['cloud_llm_entry']
            if not isinstance(raw_ov, str) or len(raw_ov) > 64 or any(ord(ch) < 32 for ch in raw_ov):
                raise web.HTTPBadRequest()
            entry_ov = raw_ov.strip()
        if c._cloud_test_lock.locked():
            return cors(request, web.json_response({'ok': False, 'error': '云端看图测试正在进行中，请稍候'}, status=409))
        async with c._cloud_test_lock:
            try:
                res = await c.test_cloud_vision(load_config(), entry_override=entry_ov)
            except Exception as exc:
                return cors(request, web.json_response({'ok': False, 'error': str(exc)}, status=400))
        return cors(request, web.json_response(res))

    async def focus_get(request):
        local(request)
        fp = c.focus_public()
        return cors(request, _json_etag_resp(request, fp, fp))

    focus_lock = asyncio.Lock()

    async def focus_post(request):
        local_json(request)
        body = await request.json()
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        action = body.get('action')
        if action == 'start':
            minutes, brk, with_study = body.get('minutes', 25), body.get('break_minutes', 5), body.get('with_study', True)
            if (type(minutes) is not int or not 1 <= minutes <= 180 or type(brk) is not int or not 0 <= brk <= 60
                    or type(with_study) is not bool):
                raise web.HTTPBadRequest()
            async with focus_lock:
                mac_off = False
                study_err = ''
                cfg_now = load_config()
                if with_study and not cfg_now.get('enabled'):
                    ok_v, err_v, is_mac_off = await c.can_start_vision(cfg_now)
                    if not ok_v:
                        with_study = False
                        mac_off = is_mac_off
                        study_err = err_v
                res_f = dict(ok=True, **c.focus_start(minutes, brk, with_study))
                if study_err:
                    if mac_off:
                        res_f['mac_offline'] = True
                    res_f['study_note'] = study_err
                return cors(request, web.json_response(res_f))
        if action == 'stop':
            async with focus_lock:
                return cors(request, web.json_response(dict(ok=True, **c.focus_stop())))
        raise web.HTTPBadRequest()

    async def voice_say(request):
        # Other local services only: a browser page always sends Origin on a POST and cannot add
        # the custom header without a CORS preflight, which this route never answers.
        local(request)
        if request.headers.get('Origin') is not None or request.headers.get('X-TS-Internal') != '1':
            raise web.HTTPForbidden()
        if request.content_type != 'application/json':
            raise web.HTTPUnsupportedMediaType()
        body = await request.json()
        if isinstance(body, dict) and body.get('clear_cache') is True:
            removed = 0
            if (load_config().get('tts_url') or '').strip() == '':
                ev = body.get('edge_voice')
                if isinstance(ev, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', ev.strip()):
                    ev_clean = ev.strip()
                    with _config_lock_cm():
                        cfg = load_config()
                        if _PRE_NTP_PENDING:
                            with contextlib.suppress(OSError, ValueError):
                                raw_disk = json.loads(_read_regular_text(CONFIG_PATH, 262144, private=True))
                                if isinstance(raw_disk, dict) and type(raw_disk.get('enabled')) is bool and raw_disk['enabled']:
                                    cfg['enabled'] = True
                                    if type(raw_disk.get('enabled_at')) in (int, float) and math.isfinite(raw_disk['enabled_at']):
                                        cfg['enabled_at'] = raw_disk['enabled_at']
                        if cfg.get('voice') != ev_clean:
                            cfg['voice'] = ev_clean
                            save_config(cfg)
                if VOICE_DIR.is_dir() and not VOICE_DIR.is_symlink():
                    for fp in list(VOICE_DIR.glob('*.pcm')):
                        with contextlib.suppress(OSError):
                            if not fp.is_symlink():
                                fp.unlink()
                                removed += 1
                c.wake.set()
            return web.json_response({'ok': True, 'cleared': removed})
        if isinstance(body, dict) and isinstance(body.get('cancel_tag'), str):
            ctag = body['cancel_tag'].strip()[:40]
            if not ctag:
                raise web.HTTPBadRequest()
            return web.json_response({'ok': True, 'cancelled': c.cancel_tagged_announcements(ctag)})
        text = body.get('text') if isinstance(body, dict) else None
        from_duck = isinstance(body, dict) and body.get('from_duck') is True
        tag = body.get('tag').strip()[:40] if isinstance(body, dict) and isinstance(body.get('tag'), str) else ''
        if not isinstance(text, str):
            if from_duck:
                await c.music('unduck')
            raise web.HTTPBadRequest()
        text = ' '.join(text.split())
        if not text or len(text) > 240:
            if from_duck:
                await c.music('unduck')
            raise web.HTTPBadRequest()
        if tag:
            c.cancel_tagged_announcements(tag)
        active_ann = sum(
            1 for x in c.announcements
            if not x.done() and not (hasattr(x, 'cancelling') and x.cancelling())
        )
        if active_ann >= 4:
            if from_duck:
                await c.music('unduck')
            raise web.HTTPTooManyRequests()
        t = c._announce_retry(text, tries=6, gap=5.0, from_duck=True) if from_duck else c._announce_retry(text, tries=6, gap=5.0)
        if isinstance(t, asyncio.Task) and not t.done():
            c.external_announcements.add(t)
            t.add_done_callback(c.external_announcements.discard)
            if tag:
                tmap = getattr(c, 'tagged_announcements', None)
                if tmap is None:
                    tmap = {}
                    c.tagged_announcements = tmap
                tset = tmap.setdefault(tag, set())
                tset.add(t)
                def _rm_tag(done_t, _tag=tag, _tset=tset):
                    _tset.discard(done_t)
                    if not _tset and tmap.get(_tag) is _tset:
                        tmap.pop(_tag, None)
                t.add_done_callback(_rm_tag)
        return web.json_response({'ok': True, 'queued': True})

    def no_store(resp):
        resp.headers['Cache-Control'] = 'no-store'
        resp.headers['Referrer-Policy'] = 'no-referrer'
        resp.headers['X-Frame-Options'] = 'DENY'
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        return resp

    def parent_state(cfg):
        n, gap = c.burst_of(cfg)
        now = time.time()
        today = local_now(now).date().isoformat()
        c_info = public_cloud_llm_info(cfg)
        return {'enabled': cfg['enabled'], 'since': cfg['enabled_at'] or None, 'auto_off_at': _effective_auto_off(cfg),
                'auto_off_hours': cfg.get('auto_off_hours'), 'interval': cfg['interval'],
                'engine': cfg.get('engine', 'mac'), 'local_ready': c.local_ready(),
                'cloud_llm_model': c_info.get('active_model') or '',
                'burst': [n, gap], 'last': c.last_today(today), 'focus': c.focus_public(), 'now': int(now),
                'today': today, 'tz': getattr(_local_tz(), 'key', None) or 'Asia/Shanghai'}

    with contextlib.suppress(OSError):
        for _w_name in (PARENT_PAGE, PARENT_PAGE.parent / 'favicon.svg', PARENT_PAGE.parent / 'apple-touch-icon.png'):
            if _w_name.is_file():
                read_static(_w_name, with_etag=True)

    async def parent_page(request):
        try:
            html, etag, gz_html = read_static(PARENT_PAGE, with_gz=True)
        except OSError:
            raise web.HTTPNotFound()
        want_gz = gz_html is not None and accepts_gzip(request.headers.get('Accept-Encoding'))
        out_etag = f'"{etag[1:-1]}-gz"' if want_gz else etag
        inm = request.headers.get('If-None-Match')
        if etag_matches(inm, out_etag):
            resp = no_store(web.Response(status=304, headers={'ETag': out_etag, 'Vary': 'Accept-Encoding'}))
        elif want_gz:
            resp = no_store(web.Response(body=gz_html, content_type='text/html', charset='utf-8',
                                         headers={'ETag': out_etag, 'Content-Encoding': 'gzip', 'Vary': 'Accept-Encoding'}))
        else:
            resp = no_store(web.Response(body=html, content_type='text/html', charset='utf-8',
                                         headers={'ETag': out_etag, 'Vary': 'Accept-Encoding'}))
        resp.headers['Cache-Control'] = 'no-cache'
        resp.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'"
        )
        return resp

    async def parent_icon(request):
        name = request.match_info['name']
        try:
            data, etag = read_static(PARENT_PAGE.parent / name, with_etag=True)
        except OSError:
            raise web.HTTPNotFound()
        hdrs = {'Cache-Control': 'max-age=86400', 'ETag': etag, 'X-Content-Type-Options': 'nosniff'}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=data, content_type=PARENT_ICONS[name], headers=hdrs)

    parent_state_memo = [None, b'', '']
    parent_days_memo = {}
    day_resp_memo = {}
    parent_last_mono = [0.0]

    def _reap_parent_caches() -> bool:
        if parent_last_mono[0] <= 0.0 or (time.monotonic() - parent_last_mono[0]) < 1800.0:
            return False
        parent_last_mono[0] = 0.0
        with _CACHE_LOCK:
            _DAY_CACHE.clear()
            _DAY_PUBLIC_CACHE.clear()
        day_resp_memo.clear()
        parent_days_memo.clear()
        return True

    c._idle_parent_reaper = _reap_parent_caches

    async def parent_get_state(request):
        parent_last_mono[0] = time.monotonic()
        st = parent_state(load_config())
        try:
            from thinksmart_themes import spectrum_active
            st['spectrum'] = spectrum_active()
        except ImportError:
            pass
        sem = {k: v for k, v in st.items() if k != 'now'}
        if parent_state_memo[0] == sem and parent_state_memo[2]:
            sem_b, etag = parent_state_memo[1], parent_state_memo[2]
        else:
            sem_b = json.dumps(sem, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            etag = _etag_of(sem_b)
            parent_state_memo[0] = sem
            parent_state_memo[1] = sem_b
            parent_state_memo[2] = etag
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return no_store(web.Response(status=304, headers={'ETag': etag}))
        body = b'{"now":' + str(st['now']).encode('ascii') + b',' + sem_b[1:]
        return no_store(web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag}))

    async def parent_day(request):
        parent_last_mono[0] = time.monotonic()
        today = local_now().date()
        date = request.query.get('date') or today.isoformat()
        try:
            parsed = dt.date.fromisoformat(date)
            if not DATE_RE.fullmatch(date) or not today - dt.timedelta(days=29) <= parsed <= today:
                raise ValueError()
        except ValueError:
            raise web.HTTPBadRequest()
        interval = load_config()['interval']
        log_path = LOG_DIR / f'{date}.jsonl'
        try:
            lst = os.lstat(log_path)
            log_sig = (lst.st_ino, lst.st_mtime_ns, lst.st_size) if stat.S_ISREG(lst.st_mode) else None
        except OSError:
            log_sig = None
        live_m = c.live_focus_today_minutes() if date == today.isoformat() else 0
        mkey = (date, interval, log_sig, live_m)
        hit = day_resp_memo.get(mkey)
        if hit is None:
            def _build_day_body():
                summary = summarize_day(date)
                if live_m > 0:
                    summary = dict(summary, focus_minutes=summary.get('focus_minutes', 0) + live_m)
                entries = read_day_public(date)
                return json.dumps({'date': date, 'interval': interval, 'summary': summary, 'entries': entries},
                                  ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            body = await asyncio.to_thread(_build_day_body)
            c._heap_dirty = True
            hit = (_etag_of(body), body)
            if len(body) <= 524288:
                if len(day_resp_memo) >= 4 and mkey not in day_resp_memo:
                    day_resp_memo.pop(next(iter(day_resp_memo)))
                day_resp_memo[mkey] = hit
        etag, body = hit
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return no_store(web.Response(status=304, headers={'ETag': etag}))
        return no_store(web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag}))

    async def parent_days(request):
        parent_last_mono[0] = time.monotonic()
        try:
            n = max(1, min(30, int(request.query.get('n', 14))))
        except ValueError:
            raise web.HTTPBadRequest()
        today = local_now().date()
        today_iso = today.isoformat()
        live_m = c.live_focus_today_minutes()
        interval = load_config()['interval']
        fast_dkey = None
        if LOG_DIR == Path('/var/lib/thinksmart-study/log'):
            try:
                dst = os.lstat(LOG_DIR)
                dir_sig = (dst.st_ino, dst.st_mtime_ns)
            except OSError:
                dir_sig = None
            try:
                tst = os.lstat(LOG_DIR / f'{today_iso}.jsonl')
                today_sig = (tst.st_ino, tst.st_mtime_ns, tst.st_size)
            except OSError:
                today_sig = None
            if n >= 2:
                try:
                    yst = os.lstat(LOG_DIR / f'{(today - dt.timedelta(days=1)).isoformat()}.jsonl')
                    yday_sig = (yst.st_ino, yst.st_mtime_ns, yst.st_size)
                except OSError:
                    yday_sig = None
            else:
                yday_sig = None
            fast_dkey = (n, today_iso, interval, live_m, dir_sig, today_sig, yday_sig)
            hit_d = parent_days_memo.get(n)
            if hit_d is not None and hit_d[0] == fast_dkey:
                etag, body = hit_d[1], hit_d[2]
                if etag_matches(request.headers.get('If-None-Match'), etag):
                    return no_store(web.Response(status=304, headers={'ETag': etag}))
                return no_store(web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag}))

        def _build_days_payload():
            days = []
            for i in range(n - 1, -1, -1):
                d = (today - dt.timedelta(days=i)).isoformat()
                s_day = summarize_day(d)
                if i == 0 and live_m > 0:
                    s_day = dict(s_day, focus_minutes=s_day.get('focus_minutes', 0) + live_m)
                days.append(dict(date=d, **s_day))
            return {'interval': interval, 'days': days}

        payload = await asyncio.to_thread(_build_days_payload)
        c._heap_dirty = True
        if fast_dkey is not None:
            body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            etag = _etag_of(body)
            if len(parent_days_memo) >= 8 and n not in parent_days_memo:
                parent_days_memo.clear()
            parent_days_memo[n] = (fast_dkey, etag, body)
            if etag_matches(request.headers.get('If-None-Match'), etag):
                return no_store(web.Response(status=304, headers={'ETag': etag}))
            return no_store(web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag}))
        return no_store(_json_etag_resp(request, payload, payload, slot_extra=n))

    async def parent_toggle(request):
        # Same-origin only: the custom header + JSON body force a CORS preflight for any other
        # site, and we never answer one, so a foreign page in a browser on the LAN cannot switch it.
        origin = request.headers.get('Origin')
        try:
            parsed = urlsplit(origin) if origin is not None else None
            _ = parsed.port if parsed is not None else None
            req_host = (request.host or '').lower() if parsed is not None else ''
            if req_host:
                _ = urlsplit(f'//{req_host}').port
        except ValueError:
            raise web.HTTPForbidden()
        if (request.headers.get('X-Study-Parent') != '1' or request.content_type != 'application/json'
                or (parsed is not None and (parsed.scheme not in ('http', 'https') or parsed.netloc.lower() != req_host
                    or parsed.path or parsed.query or parsed.fragment or parsed.username is not None))):
            raise web.HTTPForbidden()
        body = await request.json()
        if not isinstance(body, dict) or type(body.get('enabled')) is not bool:
            raise web.HTTPBadRequest()
        if body['enabled']:
            cfg_now = load_config()
            if not cfg_now['enabled']:
                ok_v, err_v, is_mac_off = await c.can_start_vision(cfg_now)
                if not ok_v:
                    LOG.warning('parent switch on refused: %s', err_v)
                    return no_store(web.json_response(dict(ok=False, error=err_v, mac_offline=is_mac_off, **parent_state(cfg_now))))
        return no_store(web.json_response(dict(ok=True, **parent_state(c.switch(body['enabled'], 'parent')))))

    async def lifecycle(_app):
        _ckw = ({'connector': aiohttp.TCPConnector(ssl=_get_ssl_ctx(), limit=16, ttl_dns_cache=300)}
                if aiohttp.ClientSession is _ORIG_CLIENT_SESSION else {})
        c.session = aiohttp.ClientSession(trust_env=False, **_ckw)
        c.prune()
        c.focus_task = asyncio.create_task(c.focus_loop())
        task = asyncio.create_task(c.supervise())
        c.runner_task = task
        try:
            yield
        finally:
            task.cancel()
            if c.focus_task is not None:
                c.focus_task.cancel()
            await asyncio.gather(task, *([c.focus_task] if c.focus_task is not None else []), return_exceptions=True)
            await c.shutdown()
            await c.session.close()

    async def _keepalive_304(_req, resp):
        if resp.status == 304:
            resp.headers['Content-Length'] = '0'

    app.on_response_prepare.append(_keepalive_304)
    app.cleanup_ctx.append(lifecycle)
    async def stop_companion(_app):
        await c.shutdown()
    app.on_shutdown.append(stop_companion)
    app.router.add_get('/api/study', status)
    app.router.add_get('/api/study/config', config_get)
    app.router.add_post('/api/study/config', config)
    app.router.add_post('/api/study/toggle', toggle)
    app.router.add_route('OPTIONS', '/api/study', preflight)
    app.router.add_route('OPTIONS', '/api/study/config', preflight)
    app.router.add_route('OPTIONS', '/api/study/toggle', preflight)
    app.router.add_route('OPTIONS', '/api/study/check-now', preflight)
    app.router.add_post('/api/study/check-now', check_now)
    app.router.add_route('OPTIONS', '/api/study/calibrate', preflight)
    app.router.add_post('/api/study/calibrate', calibrate)
    app.router.add_route('OPTIONS', '/api/study/test-cloud', preflight)
    app.router.add_post('/api/study/test-cloud', test_cloud)
    app.router.add_get('/api/study/focus', focus_get)
    app.router.add_post('/api/study/focus', focus_post)
    app.router.add_route('OPTIONS', '/api/study/focus', preflight)
    app.router.add_post('/api/voice/say', voice_say)
    app.router.add_get('/', parent_page)
    app.router.add_get(r'/{name:favicon\.svg|apple-touch-icon\.png}', parent_icon)
    app.router.add_get('/api/parent/state', parent_get_state)
    app.router.add_get('/api/parent/day', parent_day)
    app.router.add_get('/api/parent/days', parent_days)
    app.router.add_post('/api/parent/toggle', parent_toggle)

    async def _trim_study_on_start(_app):
        def _do_trim():
            with contextlib.suppress(Exception):
                import ctypes, gc
                gc.collect()
                ctypes.CDLL('libc.so.6').malloc_trim(0)
        asyncio.get_running_loop().call_later(1.5, _do_trim)

    app.on_startup.append(_trim_study_on_start)
    return app


if __name__ == '__main__':
    if _tz_mod is not None:   # 2026-12-12 Claude：换了时区，夜里安静时段（time.localtime）跟着变
        _tz_mod.follow_system_timezone()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s study: %(message)s')
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    for _d in (STATE, LOG_DIR, VOICE_DIR):
        _harden_private_dir(_d)
    if not CONFIG_PATH.exists():
        save_config(dict(DEFAULTS))
    # one app, two listeners: both loopback-only; the parent page is exposed strictly
    # through thinksmart-intercom (/study/*) under unified /admin/ authentication.
    lan = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    lan.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    lan.bind(('127.0.0.1', PARENT_PORT))
    try:
        web.run_app(app_for(Companion()), host='127.0.0.1', port=PORT, sock=lan, access_log=None, print=None, shutdown_timeout=5.0)
    finally:
        lan.close()
