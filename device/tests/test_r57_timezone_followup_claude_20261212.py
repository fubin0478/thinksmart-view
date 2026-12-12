#!/usr/bin/env python3
"""r57（2026-12-12 Claude）：反重力 r56 时区/全球城市搜索的复查补全。

1. 时区搜索认时差（UTC+8 / 东八区 / GMT-5 / utc+5:30），旧名（Asia/Calcutta）换成正式名，结果不重复；
   posix/…、right/…、localtime 这类文件名不算时区。
2. 跟随系统时区：已经在跑的进程换时区后要 tzset() 才会变，follow_system_timezone() 起一个后台线程看
   /etc/localtime；各个后台服务启动时都调用它。
3. 系统助手（net-ctl）：旧名落成正式名；通话/投屏时切换，等结束后再刷新屏幕（transient unit）。
4. 语音网关：设备不在东八区时「北京时间几点」直接按北京时间回答；语音天气按城市自己的时区说今天明天。
5. 温柔叫醒：只在中国时区按国务院放假/调休，海外就是周一到周五。
6. 主页：城市搜索按（名字, 地级市, 省, 国家）去重，保留城市时区，主城市在别的时区时给设置页一个提示。
7. 设置页：换时区点两下确认、默认列表更短、城市时区提示；管理后台换时区先确认；家长页按设备时区显示。
"""
from __future__ import annotations

import ast
import datetime as dt
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

_CAND_DEV = Path(__file__).resolve().parent.parent
REPO_DEV = _CAND_DEV if (_CAND_DEV / 'home' / 'thinksmart-home.py').exists() else Path('/nonexistent')
IS_DEVICE = Path('/usr/local/bin/thinksmart-home.py').exists() and not REPO_DEV.exists()


def _resolve(device_path: str, repo_rel: str) -> Path:
    dp = Path(device_path)
    rp = REPO_DEV / repo_rel
    if IS_DEVICE:
        return dp
    return rp if rp.exists() else dp


TZ_PY = _resolve('/usr/local/bin/thinksmart_tz.py', 'system/bin/thinksmart_tz.py')
NET_CTL = _resolve('/usr/local/sbin/thinksmart-net-ctl', 'system/sbin/thinksmart-net-ctl')
HOME_PY = _resolve('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py')
QQ_PY = _resolve('/usr/local/bin/thinksmart-qqmusic.py', 'qqmusic/thinksmart-qqmusic.py')
STUDY_PY = _resolve('/usr/local/bin/thinksmart-study.py', 'study/thinksmart-study.py')
PARENT_HTML = _resolve('/usr/local/share/thinksmart-study/parent.html', 'study/web/parent.html')
CLIENT_ROOT = Path('/opt/thinksmart/client/1.0.0-self') if IS_DEVICE else (REPO_DEV / 'xiaozhi-client')
HUB_ROOT = _resolve('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server', 'xiaozhi-hub/main/xiaozhi-server')
ADMIN_HTML = _resolve('/usr/local/share/thinksmart-admin/index.html', 'admin/web/index.html')
V2 = CLIENT_ROOT / 'web' / 'v2'
SERVICE_MAINS = {
    'idle-blanker': _resolve('/usr/local/bin/idle-blanker.py', 'kiosk/idle-blanker.py'),
    'screen-wake': _resolve('/usr/local/bin/screen-wake-daemon.py', 'system/bin/screen-wake-daemon.py'),
    'vcnl4200': _resolve('/usr/local/bin/vcnl4200-proximity-daemon.py', 'system/bin/vcnl4200-proximity-daemon.py'),
    'airplay': _resolve('/usr/local/bin/thinksmart-airplay.py', 'system/bin/thinksmart-airplay.py'),
    'intercom': _resolve('/usr/local/bin/thinksmart-intercom.py', 'intercom/thinksmart-intercom.py'),
    'study': STUDY_PY,
    'qqmusic': QQ_PY,
    'client': CLIENT_ROOT / 'thinksmart_client' / '__main__.py',
    'hub': HUB_ROOT / 'app.py',
}
JSC = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc'
WINTER = dt.datetime(2026, 1, 15, 12, 0, tzinfo=dt.timezone.utc).timestamp()
SUMMER = dt.datetime(2026, 7, 15, 12, 0, tzinfo=dt.timezone.utc).timestamp()


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _js_ok(testcase, label: str, src: str) -> None:
    node = shutil.which('node')
    with tempfile.NamedTemporaryFile('w', suffix='.js', encoding='utf-8') as tf:
        tf.write(src)
        tf.flush()
        if node:
            r = subprocess.run([node, '--check', tf.name], capture_output=True, text=True)
            testcase.assertEqual(r.returncode, 0, f'{label}: {r.stderr}')
        elif os.path.exists(JSC):
            r = subprocess.run([JSC, '-e', f'new Function(read({tf.name!r}));'], capture_output=True, text=True)
            testcase.assertEqual(r.returncode, 0, f'{label}: {r.stdout} {r.stderr}')
            testcase.assertEqual(r.stdout.strip(), '', f'{label}: {r.stdout}')


class TestR57TimezoneFollowup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tz = _load('_r57_tz', TZ_PY)

    # ---- 1. search & validation -------------------------------------------------------------
    def test_01_offset_queries(self):
        p = self.tz.parse_offset_query
        cases = {
            'UTC+8': 480, 'utc+8': 480, '+8': 480, 'gmt+8': 480, '东八区': 480, '东8区': 480,
            'GMT-5': -300, 'utc-05:00': -300, '西五区': -300, 'utc+5:30': 330, '+05:45': 345,
            '零时区': 0, '中时区': 0, 'UTC+0': 0, '东十二区': 720, '西十区': -600,
        }
        for q, want in cases.items():
            self.assertEqual(p(q), want, q)
        for q in ('utc+15', '西十三区', 'abc', '8', 'utc+8:75', ''):
            self.assertIsNone(p(q), q)

    def test_02_offset_search_is_dst_aware_and_unique(self):
        s = self.tz.search_timezones
        first = [x['timezone'] for x in s('东八区', limit=6, now_ts=WINTER)]
        self.assertEqual(first[0], 'Asia/Shanghai', first)
        self.assertIn('Asia/Hong_Kong', first)
        winter5 = [x['timezone'] for x in s('UTC-5', limit=12, now_ts=WINTER)]
        self.assertIn('America/Toronto', winter5)
        summer4 = [x['timezone'] for x in s('UTC-4', limit=12, now_ts=SUMMER)]
        self.assertIn('America/Toronto', summer4)
        self.assertNotIn('America/Toronto', [x['timezone'] for x in s('UTC-5', limit=40, now_ts=SUMMER)])
        india = [x['timezone'] for x in s('utc+5:30', limit=6, now_ts=WINTER)]
        self.assertIn('Asia/Kolkata', india)
        for q in ('东八区', 'UTC-5', 'utc+0', '', '伦敦', 'toronto', 'america', 'asia'):
            got = [x['timezone'] for x in s(q, limit=12, now_ts=WINTER)]
            self.assertEqual(len(got), len(set(got)), (q, got))
            self.assertLessEqual(len(got), 12)
        # the misleading POSIX-sign zone only comes up when asked for by name
        self.assertNotIn('Etc/GMT+8', [x['timezone'] for x in s('gmt+8', limit=12, now_ts=WINTER)])
        self.assertIn('Etc/GMT+8', [x['timezone'] for x in s('etc/gmt+8', limit=12, now_ts=WINTER)])
        self.assertEqual(len(s('', limit=9, now_ts=WINTER)), 9)

    def test_03_strict_names_and_old_aliases(self):
        v = self.tz.is_valid_timezone
        for good in ('Asia/Shanghai', 'America/Toronto', 'America/Argentina/Buenos_Aires', 'UTC'):
            self.assertTrue(v(good), good)
        for bad in ('posix/Asia/Shanghai', 'right/UTC', 'localtime', '../etc/passwd', 'Asia/../../etc',
                    '', ' ', 'Nowhere/City', 'Asia/Shanghai; rm', None, 8):
            self.assertFalse(v(bad), bad)
        links = self.tz.ZONE_LINKS
        if links.get('Asia/Calcutta') != 'Asia/Kolkata':
            self.skipTest('tzdata.zi has no Asia/Calcutta link here')
        self.assertTrue(v('Asia/Calcutta'))
        self.assertEqual(self.tz.canonical_timezone('Asia/Calcutta'), 'Asia/Kolkata')
        hit = self.tz.search_timezones('calcutta', limit=5, now_ts=WINTER)
        self.assertEqual(hit[0]['timezone'], 'Asia/Kolkata', hit)
        # Ubuntu 24.04 without tzdata-legacy: the alias file is missing, the name must still work
        with mock.patch.object(self.tz, 'VALID_TIMEZONES',
                               frozenset(z for z in self.tz.VALID_TIMEZONES if z not in links)), \
             mock.patch.object(self.tz, '_SEARCH_NAMES', []):
            self.assertTrue(v('Asia/Calcutta'))
            info = self.tz.format_tz_info('Asia/Calcutta', now_ts=WINTER)
            self.assertEqual(info['timezone'], 'Asia/Kolkata')
            self.assertEqual(info['offset'], 'UTC+05:30')
            self.assertEqual(self.tz.search_timezones('calcutta', limit=5, now_ts=WINTER)[0]['timezone'], 'Asia/Kolkata')

    # ---- 2. following the system zone ------------------------------------------------------------
    def test_04_follow_step_tzsets_only_on_change(self):
        zi = Path('/usr/share/zoneinfo')
        if not (zi / 'Asia/Shanghai').exists() or not (zi / 'America/Toronto').exists():
            self.skipTest('no system zoneinfo')
        with tempfile.TemporaryDirectory() as td:
            lt = Path(td) / 'localtime'
            lt.symlink_to(zi / 'Asia/Shanghai')
            with mock.patch.object(self.tz, 'LOCALTIME_PATH', lt), \
                 mock.patch.object(self.tz, 'TIMEZONE_PATH', Path(td) / 'timezone'), \
                 mock.patch.object(self.tz.time, 'tzset') as tzset:
                sig = self.tz._follow_step(None)
                self.assertEqual(tzset.call_count, 1)
                sig = self.tz._follow_step(sig)
                sig = self.tz._follow_step(sig)
                self.assertEqual(tzset.call_count, 1)
                self.tz._SYS_CACHE['checked_mono'] = 123.0
                lt.unlink()
                lt.symlink_to(zi / 'America/Toronto')   # what timedatectl does: a new symlink
                sig = self.tz._follow_step(sig)
                self.assertEqual(tzset.call_count, 2)
                self.assertEqual(self.tz._SYS_CACHE['checked_mono'], 0.0)
                self.assertEqual(self.tz.read_system_timezone_name(), 'America/Toronto')

    def test_05_follow_thread_once_per_process_and_not_with_TZ(self):
        probe = r"""
import os, sys, threading, importlib.util
spec = importlib.util.spec_from_file_location('tzp', os.environ['R57_TZ_PY'])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
a = m.follow_system_timezone(interval=30); b = m.follow_system_timezone(interval=30)
n = sum(1 for t in threading.enumerate() if t.name == 'tz-follow')
print('R57', a, b, n, all(t.daemon for t in threading.enumerate() if t.name == 'tz-follow'))
"""
        env = {k: v for k, v in os.environ.items() if k != 'TZ'}
        env['R57_TZ_PY'] = str(TZ_PY)
        r = subprocess.run([sys.executable, '-B', '-c', probe], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('R57 True True 1 True', r.stdout)
        r = subprocess.run([sys.executable, '-B', '-c', probe], env={**env, 'TZ': 'Asia/Tokyo'},
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('R57 False False 0', r.stdout)

    def test_06_every_service_follows_at_startup(self):
        for name, path in SERVICE_MAINS.items():
            if not path.exists():
                continue
            src = path.read_text('utf-8')
            self.assertIn('follow_system_timezone(', src, name)
        study = STUDY_PY.read_text('utf-8')
        self.assertEqual(study.count('_send_display_preview = None'), 1, 'leftover duplicate except in study')
        ast.parse(study)

    # ---- 3. net-ctl ------------------------------------------------------------------------------
    def test_07_net_ctl_alias_and_deferred_reload(self):
        src = NET_CTL.read_text('utf-8')
        for marker in ('thinksmart-tz-kiosk-reload', 'intercom-call-active', 'uxplay-mirroring-active',
                       'systemd-run', 'canonical_timezone', 'invalidate_cache()'):
            self.assertIn(marker, src)
        env = {**os.environ, 'TS_NET_CTL_NO_SYSTEMCTL': '1'}
        for bad in ('posix/Asia/Tokyo', 'localtime', '../etc/passwd'):
            r = subprocess.run([sys.executable, '-B', str(NET_CTL), 'set-timezone'],
                               input=json.dumps({'timezone': bad}), env=env, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertFalse(json.loads(r.stdout.strip().splitlines()[-1])['ok'])
        if self.tz.ZONE_LINKS.get('Asia/Calcutta') == 'Asia/Kolkata':
            r = subprocess.run([sys.executable, '-B', str(NET_CTL), 'set-timezone'],
                               input=json.dumps({'timezone': 'Asia/Calcutta'}), env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            j = json.loads(r.stdout.strip().splitlines()[-1])
            self.assertTrue(j['ok'])
            self.assertEqual(j['timezone'], 'Asia/Kolkata')

    # ---- 4. hub --------------------------------------------------------------------------------
    def test_08_hub_beijing_time_overseas(self):
        ft = HUB_ROOT / 'core' / 'agent' / 'fast_time.py'
        if not ft.exists():
            self.skipTest('no hub')
        probe = r"""
import os, sys, datetime as dt
from zoneinfo import ZoneInfo
sys.path.insert(0, os.environ['R57_HUB']); sys.path.insert(0, os.environ['R57_SYS_BIN'])
from core.agent import fast_time as f
tor = dt.datetime(2026, 12, 11, 19, 58, tzinfo=ZoneInfo('America/Toronto'))
assert f.classify('现在北京时间几点', now=tor) == 'time_beijing'
assert f.classify('北京时间几点了', now=tor) == 'time_beijing'
assert f.classify('现在几点', now=tor) == 'time'
r = f.build_reply('time_beijing', now=tor)
assert r.startswith('北京时间现在是明天') and '8点58分' in r, r
tok = dt.datetime(2026, 12, 12, 9, 58, tzinfo=ZoneInfo('Asia/Tokyo'))
r2 = f.build_reply('time_beijing', now=tok)
assert r2.startswith('北京时间现在是') and '明天' not in r2 and '昨天' not in r2 and '8点58分' in r2, r2
akl = dt.datetime(2026, 12, 12, 2, 0, tzinfo=ZoneInfo('Pacific/Auckland'))
assert '昨天' in f.build_reply('time_beijing', now=akl)
sh = dt.datetime(2026, 12, 12, 8, 58, tzinfo=ZoneInfo('Asia/Shanghai'))
assert f.classify('现在北京时间几点', now=sh) == 'time'
print('R57_HUB_OK')
"""
        r = subprocess.run([sys.executable, '-B', '-c', probe],
                           env={**os.environ, 'R57_HUB': str(HUB_ROOT), 'R57_SYS_BIN': str(TZ_PY.parent)},
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr or r.stdout)
        self.assertIn('R57_HUB_OK', r.stdout)

    def test_09_voice_weather_uses_the_city_zone(self):
        gw = HUB_ROOT / 'plugins_func' / 'functions' / 'get_weather.py'
        src = gw.read_text('utf-8')
        self.assertIn('city_tz', src)
        self.assertIn('from zoneinfo import ZoneInfo', src)
        py = HUB_ROOT / '.venv' / 'bin' / 'python'
        if not py.exists():
            self.skipTest('hub venv not here')
        probe = r"""
import os, sys, types, importlib.util
hub = os.environ['R57_HUB']
sys.path.insert(0, hub)
os.chdir(os.environ['R57_TMP'])
# no data/.config.yaml and no hub log files for a test: stand-ins for the logger and the tool registry
class _Log:
    def bind(self, **_k): return self
    def __getattr__(self, _n): return lambda *a, **k: None
class _Any:
    def __getattr__(self, n): return n
    def __call__(self, *a, **k): return (a, k)
cl = types.ModuleType('config.logger'); cl.setup_logging = lambda *a, **k: _Log()
reg = types.ModuleType('plugins_func.register')
reg.register_function = lambda *a, **k: (lambda f: f)
reg.ToolType = reg.ActionResponse = reg.Action = _Any()
sys.modules['config.logger'] = cl
sys.modules['plugins_func.register'] = reg
spec = importlib.util.spec_from_file_location('r57_gw', os.path.join(hub, 'plugins_func', 'functions', 'get_weather.py'))
gw = importlib.util.module_from_spec(spec); spec.loader.exec_module(gw)
import datetime as dt
from zoneinfo import ZoneInfo
upd = dt.datetime(2026, 12, 11, 19, 58, tzinfo=ZoneInfo('America/Toronto')).timestamp()
data = {'city': '多伦多', 'tz': 'America/Toronto', 'updated': upd, 'now': {'text': '晴', 'temp': '-3'},
        'daily': [{'date': '2026-12-11', 'text': '晴', 'min': '-8', 'max': '-1'},
                  {'date': '2026-12-12', 'text': '多云', 'min': '-6', 'max': '0'}]}
out = gw._format_home_weather_report(data)
assert '现在（19:58）' in out, out
assert '今天12月11日' in out and '明天12月12日' in out, out
print('R57_WX_OK')
"""
        with tempfile.TemporaryDirectory() as td:
            r = subprocess.run([str(py), '-B', '-c', probe],
                               env={**os.environ, 'R57_HUB': str(HUB_ROOT), 'R57_TMP': td, 'PYTHONDONTWRITEBYTECODE': '1'},
                               capture_output=True, text=True, timeout=40)
        self.assertEqual(r.returncode, 0, (r.stderr or r.stdout)[-2000:])
        self.assertIn('R57_WX_OK', r.stdout)

    # ---- 5. 温柔叫醒 ------------------------------------------------------------------------------
    def test_10_wake_day_uses_china_holidays_only_in_china(self):
        src = QQ_PY.read_text('utf-8')
        tree = ast.parse(src)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_wake_day_info')
        code = compile(ast.Module(body=[fn], type_ignores=[]), str(QQ_PY), 'exec')

        class _Hol:
            def __init__(self, name, work):
                self._n, self._w = name, work

            def getName(self):
                return self._n

            def isWork(self):
                return self._w

        class _HU:
            @staticmethod
            def getHoliday(y, m, d):
                return {(2026, 10, 1): _Hol('国庆节', False), (2026, 10, 10): _Hol('国庆节', True)}.get((y, m, d))

        def run(china, extra=None):
            g = {'_load_holidays_extra': lambda: dict(extra or {}), '_HolidayUtil': _HU,
                 '_ts_tz': types.SimpleNamespace(is_china_timezone=lambda: china)}
            exec(code, g)
            return g['_wake_day_info']

        cn = run(True)
        self.assertEqual(cn(2026, 10, 1), (True, '国庆节假期'))
        self.assertEqual(cn(2026, 10, 10), (False, '国庆节调休上班'))   # a Saturday made a workday
        abroad = run(False)
        self.assertEqual(abroad(2026, 10, 1), (False, ''))        # a Thursday: just a workday abroad
        self.assertEqual(abroad(2026, 10, 10), (True, '周末'))     # a Saturday: weekend abroad
        self.assertEqual(run(False, {'2026-10-01': False})(2026, 10, 1), (True, '节假日休假'))   # own days still count
        self.assertIn('_ts_tz.follow_system_timezone()', src)

    # ---- 6. home ---------------------------------------------------------------------------------
    def test_11_home_city_zone_hint_and_dedup(self):
        if importlib.util.find_spec('aiohttp') is None:
            self.skipTest('no aiohttp for this Python (the home service needs it)')
        script = r"""
import asyncio, json, os, sys, types, importlib.util
from unittest import mock
from zoneinfo import ZoneInfo
sys.path.insert(0, os.environ['R57_SYS_BIN'])
spec = importlib.util.spec_from_file_location('ts_home_r57', os.environ['R57_HOME_PY'])
hm = importlib.util.module_from_spec(spec); spec.loader.exec_module(hm)
assert hm._clean_geo_tz('America/Toronto') == 'America/Toronto'
assert hm._clean_geo_tz('../etc/passwd') == '' and hm._clean_geo_tz('') == '' and hm._clean_geo_tz(None) == ''
w = types.SimpleNamespace(locs_by_id={'CA1': {'id': 'CA1', 'name': '多伦多', 'tz': 'America/Toronto'},
                                      'CN1': {'id': 'CN1', 'name': '上海', 'tz': 'Asia/Shanghai'}},
                          loc=None, locs={})
cfg = {'city': '多伦多', 'city_ids': {'多伦多': 'CA1'}, 'extra_cities': []}
with mock.patch.object(hm, '_local_tz', return_value=ZoneInfo('Asia/Shanghai')):
    h = hm.city_tz_hint(cfg, w)
    assert h and h['timezone'] == 'America/Toronto' and h['offset'].startswith('UTC-0'), h
    assert h['device_offset'] == 'UTC+08:00', h
    assert hm.city_tz_hint({'city': '上海', 'city_ids': {'上海': 'CN1'}}, w) is None
    assert hm.city_tz_hint({'city': '某地', 'city_ids': {}}, w) is None
with mock.patch.object(hm, '_local_tz', return_value=ZoneInfo('America/Toronto')):
    assert hm.city_tz_hint(cfg, w) is None
with mock.patch.object(hm, '_local_tz', return_value=ZoneInfo('Asia/Urumqi')):
    assert hm.city_tz_hint({'city': '上海', 'city_ids': {'上海': 'CN1'}}, w) is None   # both China zones

class _Resp:
    def __init__(self, payload):
        self.status = 200
        raw = json.dumps(payload).encode('utf-8')
        class _C:
            def __init__(s, b): s._b = b
            async def read(s, _n=-1):
                out, s._b = s._b, b''
                return out
        self.content = _C(raw)
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False

class _Sess:
    def get(self, url, **_kw):
        return _Resp({'code': '200', 'location': [
            {'id': 'A1', 'name': '鼓楼', 'adm2': '南京', 'adm1': '江苏', 'country': '中国', 'tz': 'Asia/Shanghai', 'lat': '32.06', 'lon': '118.77'},
            {'id': 'A2', 'name': '鼓楼', 'adm2': '徐州', 'adm1': '江苏', 'country': '中国', 'tz': 'Asia/Shanghai', 'lat': '34.28', 'lon': '117.18'},
            {'id': 'A3', 'name': '鼓楼', 'adm2': '南京', 'adm1': '江苏', 'country': '中国', 'tz': 'Asia/Shanghai', 'lat': '32.07', 'lon': '118.78'},
            {'id': 'B1', 'name': '多伦多', 'adm2': '多伦多', 'adm1': '安大略', 'country': '加拿大', 'tz': 'America/Toronto', 'lat': '43.65', 'lon': '-79.38'},
        ]})

async def go():
    w2 = hm.Weather()
    with mock.patch.object(hm, 'weather_credentials', return_value=('geo.example.com', 'testkey123')), \
         mock.patch.object(hm, 'qweather_jwt_fast', return_value=False):
        items, src, reason = await w2.search_cities_ex(_Sess(), '鼓楼')
    assert src == 'qweather', (src, reason)
    assert [it['id'] for it in items] == ['A1', 'A2', 'B1'], items
    assert items[2]['tz'] == 'America/Toronto' and w2.locs_by_id['B1']['tz'] == 'America/Toronto'
asyncio.run(go())
print('R57_HOME_OK')
"""
        r = subprocess.run([sys.executable, '-B', '-c', script],
                           env={**os.environ, 'R57_SYS_BIN': str(TZ_PY.parent), 'R57_HOME_PY': str(HOME_PY)},
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, (r.stderr or r.stdout)[-3000:])
        self.assertIn('R57_HOME_OK', r.stdout)

    # ---- 7. pages ------------------------------------------------------------------------------
    def test_12_pages_markers_and_syntax(self):
        html = (V2 / 'index.html').read_text('utf-8')
        js = (V2 / 'settings.js').read_text('utf-8')
        css = (V2 / 'app.css').read_text('utf-8')
        for m in ('id="wxTzHint"', 'data-c="tz-from-city"', '东八区', 'tzSearchInp'):
            self.assertIn(m, html)
        for m in ('tzArmed', "'tz-from-city'", 'city_tz_hint', "'&limit='", '再点一下'):
            self.assertIn(m, js)
        self.assertIn('.city-hit.armed', css)
        _js_ok(self, 'settings.js', js)

        adm = ADMIN_HTML.read_text('utf-8')
        self.assertIn('把系统时区换成', adm)
        self.assertRegex(adm, r"if \(!confirm\(`把系统时区换成")
        for i, sc in enumerate(re.findall(r'<script[^>]*>(.*?)</script>', adm, re.S)):
            if sc.strip():
                _js_ok(self, f'admin#{i}', sc)

        ph = PARENT_HTML.read_text('utf-8')
        self.assertNotIn("timeZone:'Asia/Taipei'", ph)
        self.assertIn('function useTz(', ph)
        self.assertIn('useTz(state.tz)', ph)
        for i, sc in enumerate(re.findall(r'<script[^>]*>(.*?)</script>', ph, re.S)):
            if sc.strip():
                _js_ok(self, f'parent#{i}', sc)
        self.assertIn("'tz': getattr(_local_tz(), 'key'", STUDY_PY.read_text('utf-8'))

    def test_13_client_fresh_zone_after_switch(self):
        pkg = CLIENT_ROOT / 'thinksmart_client'
        sa = (pkg / 'settings_api.py').read_text('utf-8')
        web = (pkg / 'web.py').read_text('utf-8')
        al = (pkg / 'alarms.py').read_text('utf-8')
        self.assertIn("request.query.get('limit')", sa)
        self.assertIn('thinksmart_tz.invalidate_cache()', sa)
        self.assertIn("'city_tz_hint'", sa)
        self.assertIn('alarms._tz_mod.invalidate_cache()', web)
        self.assertIn('sys.path.append(_tz_dir)', al)
        self.assertNotIn('sys.path.insert(0, _tz_dir)', al)
        for src in (sa, web, al):
            ast.parse(src)


if __name__ == '__main__':
    unittest.main(verbosity=2)
