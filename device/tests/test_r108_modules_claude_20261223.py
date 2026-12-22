#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-23 Claude（r108）：天气、专注计时、睡眠、闹铃、留言、倒数日、吃药提醒、计算器、词典、课程表、汇率、世界时钟、潮汐
逐个深度检查补上的漏洞（主页服务和小麦客户端这一半；语音在 test_r108_voice，页面在 test_r108_pages）。

天气 预警接口断一次不再让预警消失；最严重的排前面再截断；过期、解除的不再显示；昨天的那一格不再当今天
计时 再开一个计时、开始专注，正在走的倒计时交给闹钟接着走；有好几个时「停掉」先问是哪一个
吃药 打了勾就真的不响，撤销又会响；没人理 10 分钟后再响一次；改时间勾跟着走；停几天疗程顺延；「下次」说的是真的下一次
闹铃 同样的不加两遍；能改时间、重复、名字；没说改什么要说清楚
留言 提醒能定一年以内、每月几号；同样的不加两遍；满 20 条说明白；按人、按时间、全部取消；没转出文字的过一阵补转
倒数 满几年按日子算；「外婆的生日」找得到「外婆生日」；「下个月 3 号」听得懂；同样的不加两遍
课表 没填过的示例要标出来；放假、调休照节假日表；坏了的数据文件留一份 .bad
词典 没连上就说没连上；生词本满了说清楚让位的是哪个
汇率 没联上过网时用的是参考价，不写「刚刚更新」；小智来问只认半小时以内的
时钟 浏览器给的旧时区名换成正式名
潮汐 「今天」按站点当地算；日出日落直接算得出来

全部用假数据和拨出来的时间：不连网、不出声、不碰在跑的服务。
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest import mock
import zoneinfo
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parent.parent
IN_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()
HOME_PY = DEV / 'home/thinksmart-home.py' if IN_REPO else Path('/usr/local/bin/thinksmart-home.py')
CLIENT = DEV / 'xiaozhi-client' if IN_REPO else Path('/opt/thinksmart/client/current')
VENDOR = DEV / 'vendor' if IN_REPO else Path('/opt/thinksmart-addons/vendor')
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from yarl import URL  # noqa: E402
from test_r108_voice_claude_20261223 import Sandbox  # noqa: E402

_TMP = tempfile.TemporaryDirectory(prefix='ts-r108-')
TMP = Path(_TMP.name)
SH, TORONTO = ZoneInfo('Asia/Shanghai'), ZoneInfo('America/Toronto')
HDR = {'X-TS-Internal': '1', 'Host': '127.0.0.1:8095'}
BOX = Sandbox(r'thinksmart_|ts_home_r108')
H = C = F = None      # the home service, the client, the four names: there while the tests of this file run


# ------------------------------------------------------------------ the two services, loaded without a device
class _Any(types.ModuleType):
    __path__: list = []

    def __getattr__(self, k):
        if k.startswith('__'):
            raise AttributeError(k)
        return type(k, (Exception,), {})


class _Absent(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Hardware and sound packages the client imports: stand-ins where they are not installed."""
    stand_in = True
    names = ('websockets', 'sounddevice', 'onnxruntime', 'opuslib', 'evdev', 'gi', 'pulsectl', 'sherpa_onnx', 'dbus_next', 'dbus_fast')

    def find_spec(self, name, path=None, target=None):
        return importlib.machinery.ModuleSpec(name, self, is_package=True) if name.split('.')[0] in self.names else None

    def create_module(self, spec):
        return _Any(spec.name)

    def exec_module(self, module):
        pass


def load_home(name='ts_home_r108'):
    spec = importlib.util.spec_from_file_location(name, HOME_PY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    mod.LOCAL_TZ = SH      # the tests do not depend on where the machine is
    return mod


def load_client():
    sys.meta_path.append(_Absent())
    import thinksmart_client
    for n in ('opus', 'audio'):
        full = 'thinksmart_client.' + n
        if full not in sys.modules:
            m = _Any(full)
            m.OUT_RATE = 48000
            sys.modules[full] = m
            setattr(thinksmart_client, n, m)
    from thinksmart_client import alarms, app, bridge, mcp, web as cweb, workdays
    alarms.clock_synced = lambda: True
    alarms.LOCAL_TZ = SH
    workdays.is_workday.path = VENDOR / 'lunar_python/util/HolidayUtil.py'
    workdays.is_workday.next_look = 0.0
    return types.SimpleNamespace(A=alarms, app=app, web=cweb, bridge=bridge, mcp=mcp)


def setUpModule():
    global H, C, F
    BOX.open(VENDOR, CLIENT, DEV / 'system/bin' if IN_REPO else '/usr/local/bin')
    for k in ('HOME_CLIENT_URL', 'STATE_DIRECTORY'):
        os.environ.pop(k, None)
    os.environ['HOME_CLASH_PROXY'] = ''      # no look at a proxy on this machine either
    os.environ['THINKSMART_PLUGINS_FILE'] = str(TMP / 'plugins.json')
    (TMP / 'plugins.json').write_text(json.dumps({'version': 2, 'plugins': {'tide': True}}), 'utf-8')
    H, C = load_home(), load_client()
    F = H.FAMILY                   # used as they are, never written out here
    for n in ('skip_alarm', 'delete_alarm', 'update_alarm', 'stop_alarm', 'snooze_alarm', 'alarm_view', 'publish_alarms', 'create_alarm', 'clear_missed'):
        setattr(FakeClient, n, getattr(C.app.Client, n))


def tearDownModule():
    BOX.close()


class Clock:
    """A clock both services read (the home service through its module `dt`, the client through its store)."""

    def __init__(self, s):
        self.now = 0.0
        self.set(s)

    def set(self, s):
        self.now = dt.datetime.fromisoformat(s).replace(tzinfo=SH).timestamp()

    def __call__(self):
        return self.now

    def module(self):
        clock = self

        class Now(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return dt.datetime.fromtimestamp(clock.now, tz)
        m = types.ModuleType('datetime')
        m.__dict__.update(dt.__dict__)
        m.datetime = Now
        return m


class FakeClient:
    """The client around the real alarm store: its real methods for alarms, no sound."""
    cfg = {'port': 8090}
    clock_ok = True
    alarm_volume, alarm_tone, _alarm_wake = 60, 'coffee', None
    ring = muse_voice = _muse_proactive_task = _scene_restore_task = None

    def __init__(self, store, clock):
        self.alarms, self.clock = store, clock
        self.events = types.SimpleNamespace(publish=lambda *a, **k: None, queues=set())
        self.hub = types.SimpleNamespace(connected=False)
        self.clips = []

    async def _make_clip(self, item):
        self.clips.append(item['id'])

    async def set_alarm_volume(self, volume=None, change=None):
        self.alarm_volume = max(0, min(100, volume if volume is not None else self.alarm_volume + change))
        return self.alarm_volume

    def __getattr__(self, k):
        if k.startswith('__'):
            raise AttributeError(k)
        return mock.MagicMock()

    def take(self):
        items, notes = self.alarms.take_due(self.clock())
        if not items:
            return []
        r = self.ring = {'items': items, 'notes': notes, 'started': self.clock(), 'stop': asyncio.Event(), 'fired': {}, 'closing': False}

        async def end():
            await r['stop'].wait()
            self.alarms.finish(r['items'], r['started'], r.get('answered', True), now=self.clock())
            self.ring = None
        r['task'] = asyncio.get_running_loop().create_task(end())
        return [i['label'] for i in items]

    async def nobody_came(self):
        r = self.ring
        r['answered'] = False
        r['stop'].set()
        await r['task']


class Base(unittest.IsolatedAsyncioTestCase):
    maxDiff = None
    start = '2026-12-23 06:00'

    async def asyncSetUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.posted = []
        self.stack = contextlib.AsyncExitStack()
        self.addAsyncCleanup(self.stack.aclose)
        for name, new in (('_post_json', self.fake_post), ('_get_json', self.fake_get)):
            p = mock.patch.object(H, name, new)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(H, 'send_preview', lambda body: None)
        p.start()
        self.addCleanup(p.stop)
        real = aiohttp.ClientSession._request

        async def only_here(session, method, url, **k):
            """Nothing leaves the test: not to the internet and, on the device, not to the services in use."""
            u = URL(url)
            if u.host != '127.0.0.1' or (u.port or 0) < 32768:
                raise aiohttp.ClientConnectionError('offline')
            return await real(session, method, url, **k)
        p = mock.patch.object(aiohttp.ClientSession, '_request', only_here)
        p.start()
        self.addCleanup(p.stop)

    async def fake_post(self, session, url, body, timeout=5.0, headers=None, **k):
        self.posted.append((url, body))
        return 200, {'ok': True}

    async def fake_get(self, session, url, timeout=2.0, max_bytes=262144, etag_box=None):
        return None

    async def home(self, inbox=None):
        self.app = H.make_app(inbox or H.Inbox(self.dir / 'messages.json'))
        return await self.stack.enter_async_context(TestClient(TestServer(self.app)))

    async def post(self, c, path, **body):
        r = await c.post(path, json=body, headers=HDR)
        return r.status, await r.json()

    async def get(self, c, path):
        r = await c.get(path, headers=HDR)
        return r.status, await r.json()

    @contextlib.contextmanager
    def voice_reaches(self, c):
        """The client's blocking calls to the home service go to this test server."""
        url = str(c.make_url('/')).rstrip('/')
        with mock.patch.object(C.bridge, '_HOME_BASE', url), mock.patch.object(H, 'ALLOWED_HOSTS', set(H.ALLOWED_HOSTS) | {url.split('//', 1)[1]}):
            yield


# ------------------------------------------------------------------ 天气
def qw(name, color='', title='', cancel=False, expire=None, text=''):
    d = {'eventType': {'name': name}, 'headline': title or f'发布{name}预警', 'description': text}
    if color:
        d['color'] = {'code': color}
    if cancel:
        d['messageType'] = {'code': 'cancel'}
    if expire:
        d['expireTime'] = expire
    return d


class WeatherTests(unittest.TestCase):
    def test_the_worst_warning_comes_first_and_is_never_cut_off(self):
        raw = [qw('大风', 'blue')] * 5 + [qw('道路结冰', 'yellow'), qw('寒潮', 'red', cancel=True), qw('暴雪', 'red', text='停课')]
        out = H._clean_alerts(raw)
        self.assertEqual(len(out), H.ALERT_MAX)
        self.assertEqual([a['short'] for a in out[:2]], ['暴雪红色预警', '道路结冰黄色预警'])
        self.assertEqual(out[0]['text'], '停课')
        lifted = H._clean_alerts([qw('寒潮', 'red', title='解除寒潮红色预警'), qw('大风', 'blue')])
        self.assertEqual([(a['type'], a['lifted']) for a in lifted], [('大风', False), ('寒潮', True)])
        self.assertEqual(H._clean_alerts([None, 3, {}, {'eventType': {}}]), [])

    def test_a_warning_counts_until_it_ends_is_lifted_or_is_too_old(self):
        now = 1_800_000_000
        iso = lambda t: dt.datetime.fromtimestamp(t, SH).isoformat()
        det = {'ok': True, 'alerts_at': now - 60, 'alerts': H._clean_alerts([
            qw('暴雪', 'red', expire=iso(now - 1)), qw('大风', 'blue', expire=iso(now + 3600)), qw('寒潮', 'orange', cancel=True)])}
        self.assertEqual([a['type'] for a in H._live_alerts(det, now)], ['大风'])
        self.assertEqual(H._alert_brief(det, now)['short'], '大风蓝色预警')
        self.assertEqual(H._live_alerts({**det, 'alerts_at': now - H.ALERT_KEEP - 1}, now), [])
        self.assertIsNone(H._alert_brief({**det, 'ok': False}, now))

    def test_yesterday_is_dropped_from_the_days(self):
        now = dt.datetime(2026, 12, 23, 1, 0, tzinfo=SH).timestamp()
        w = {'ok': True, 'tz': 'Asia/Shanghai', 'daily': [{'date': '2026-12-22'}, {'date': '2026-12-23'}], 'alerts': [{'title': 'a', 'ends': int(now) - 5}, {'title': 'b', 'ends': 0}]}
        sig, view = H._weather_now_view(w, now)
        self.assertEqual([d['date'] for d in view['daily']], ['2026-12-23'])
        self.assertEqual([a['title'] for a in view['alerts']], ['b'])
        self.assertEqual(H._weather_now_view({**w, 'tz': 'America/Toronto', 'alerts': []}, now)[1], {})     # still the 22nd there
        self.assertEqual(H._weather_now_view({**w, 'daily': [{'date': '2026-12-20'}], 'alerts': []}, now)[1], {})   # a week offline: keep what there is

    def test_air_index_rounds_up_as_the_standard_says(self):
        bps = [(0, 35, 0, 50), (35, 75, 50, 100)]
        self.assertEqual(H._om_iaqi(35.1, bps), 51)
        self.assertEqual(H._om_iaqi(35, bps), 50)
        self.assertEqual(H._om_iaqi(0, bps), 0)

    def test_the_usual_cities_are_fetched_ahead_only_when_it_helps(self):
        ready = H._city_ready
        self.assertFalse(ready(None, 9000, 12))
        self.assertFalse(ready({'data': {'ok': True}, 'fetched': None}, 9000, 3))          # the key was changed
        self.assertTrue(ready({'data': {'ok': True}, 'fetched': 8000}, 9000, 12))
        self.assertFalse(ready({'data': {'ok': True}, 'fetched': 7000}, 9000, 12))
        self.assertTrue(ready({'data': {'ok': True}, 'fetched': 0}, 9000, 3))               # at night: when the page is opened


class WeatherServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_warning_call_keeps_the_earlier_warnings(self):
        w = H.Weather()
        city, now = '北京', int(time.time())
        good = {'ok': True, 'city': city, 'updated': now, 'hourly': [{'ts': now}], 'daily': [{'date': '2026-12-23'}], 'indices': [{'name': '穿衣'}],
                'alerts': H._clean_alerts([qw('暴雪', 'red')]), 'alerts_at': now, 'source': 'qweather'}
        answers = [(dict(good), dict(good)), ({**good}, {**good, 'indices': [], 'alerts': [], 'alerts_at': 0, '_missed': ['indices', 'alerts']}),
                   ({**good}, {**good, 'alerts': [], 'alerts_at': now})]

        async def one(*a, **k):
            return answers.pop(0)
        with mock.patch.object(w, '_fetch_detail', one):
            seen = []
            for _ in range(3):
                w.last_force = w._slot(city)['last_force'] = 0.0     # (a forced reading at most every 20 s)
                det, _seq = await w.get_detail_with_seq(None, force=True, city=city)
                seen.append(([a['short'] for a in det['alerts']], len(det['indices']), w.detail_map[city]['ttl'], '_missed' in det))
        self.assertEqual([s[0] for s in seen], [['暴雪红色预警'], ['暴雪红色预警'], []])
        self.assertEqual([s[1] for s in seen], [1, 1, 1])
        self.assertEqual(seen[1][2], H.WEATHER_H24_RETRY)       # asked again soon
        self.assertFalse(any(s[3] for s in seen))


# ------------------------------------------------------------------ 潮汐
class TideTests(Base):
    def test_sunrise_and_sunset_are_computed(self):
        def near(got, want):
            m = lambda s: int(s[:2]) * 60 + int(s[3:])
            self.assertLessEqual(abs(m(got) - m(want)), 3, (got, want))
        rise, sset = H._sun_hm(36.07, 120.38, dt.date(2026, 12, 22), 480)       # Qingdao
        near(rise, '07:03')
        near(sset, '16:46')
        rise, sset = H._sun_hm(21.48, 109.12, dt.date(2026, 6, 21), 480)        # Beihai
        near(rise, '06:02')
        near(sset, '19:28')
        self.assertEqual(H._sun_hm(78.0, 15.0, dt.date(2026, 12, 22), 60), ('', ''))

    async def test_today_is_the_stations_today(self):
        with mock.patch.object(H, 'LOCAL_TZ', TORONTO):
            c = await self.home()
            want = dt.datetime.now(SH).date()
            for q, day in (('', 0), ('&day=1', 1), ('&day=9', 9), ('&day=x', 0), (f'&date={want + dt.timedelta(days=2)}&day=5', 2)):
                st, j = await self.get(c, '/api/home/tide/data?station=P2951' + q)
                self.assertEqual((st, j.get('date')), (200, (want + dt.timedelta(days=day)).isoformat()), q)


# ------------------------------------------------------------------ 专注计时
class TimerTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.items, self.next = [], 1
        self.focus = {'phase': None}
        p = mock.patch.dict(os.environ, {'HOME_CLIENT_URL': 'http://127.0.0.1:8090'})
        p.start()
        self.addCleanup(p.stop)

    async def fake_post(self, session, url, body, timeout=5.0, headers=None, **k):
        self.posted.append((url, body))
        if url.endswith('/api/alarms/create'):
            if self.items is None:
                return 0, None
            it = {'id': self.next, 'kind': body['kind'], 'label': body['label'] or '倒计时', 'at': time.time() + body['seconds']}
            self.next += 1
            self.items.append(it)
            return 200, {'ok': True, 'item': it}
        if url.endswith('/api/alarms/delete'):
            self.items = [i for i in self.items if i['id'] != body['id']]
            return 200, {'ok': True}
        if url.endswith('/api/study/focus'):
            self.focus = {'phase': 'focus', 'remaining': 1500} if body['action'] == 'start' else {'phase': None}
            return 200, {'ok': True, 'message': '专注开始了'}
        return 200, {'ok': True}

    async def fake_get(self, session, url, timeout=2.0, max_bytes=262144, etag_box=None):
        if url.endswith('/api/alarms'):
            return None if self.items is None else {'ok': True, 'items': list(self.items), 'missed': []}
        if url.endswith('/api/study'):
            return {'enabled': False, 'focus': dict(self.focus), 'today': {}}
        return None

    def test_the_time_left_as_one_says_it(self):
        self.assertEqual([H._left_txt(s) for s in (0, 45, 60, 185, 600, 3600, 3900, None)],
                         ['0 秒', '45 秒', '1 分钟', '3 分 5 秒', '10 分钟', '1 小时', '1 小时 5 分钟', '0 秒'])

    async def test_a_running_countdown_goes_on_when_another_one_starts(self):
        c = await self.home()
        T = '/api/home/timer'
        await self.post(c, T, action='start', seconds=480, label='煮蛋')
        _, j = await self.post(c, T, action='start', seconds=180, label='面条')
        self.assertIn('原来的「煮蛋」还剩 8 分钟，到点照样响', j['note'])
        self.assertEqual([i['label'] for i in self.items], ['煮蛋'])
        _, j = await self.post(c, T, action='start', seconds=240, label='面条')      # the same one, started again
        self.assertNotIn('note', j)
        self.assertEqual(len(self.items), 1)
        _, j = await self.post(c, T, action='start', seconds=60)
        self.assertEqual([i['label'] for i in self.items], ['煮蛋', '面条'])
        _, j = await self.post(c, T, action='stop')
        self.assertIn('到点照样响', j['message'])
        _, j = await self.post(c, T, action='stop')                                  # two are left: which one?
        self.assertFalse(j['ok'])
        self.assertIn('有 2 个倒计时在走', j['error'])
        self.items.pop()
        _, j = await self.post(c, T, action='stop')
        self.assertEqual((j['message'], self.items), ('「煮蛋」已取消', []))
        _, j = await self.post(c, T, action='stop')
        self.assertEqual(j['message'], '现在没有在走的计时')

    async def test_focus_and_a_kitchen_timer_do_not_end_each_other(self):
        c = await self.home()
        await self.post(c, '/api/home/timer', action='start', seconds=1200, label='煮汤')
        _, j = await self.post(c, '/api/home/focus', action='start', minutes=25)
        self.assertIn('原来的「煮汤」还剩 20 分钟，到点照样响', j['message'])
        _, j = await self.post(c, '/api/home/timer', action='start', seconds=300, label='关火')
        self.assertEqual((j['ok'], self.focus['phase']), (True, 'focus'))
        self.assertIn('专注还在继续', j['message'])
        self.assertEqual([i['label'] for i in self.items], ['煮汤', '关火'])
        _, j = await self.post(c, '/api/home/timer', action='start', mode='stopwatch')
        self.assertIn('刚才的专注已经结束', j['note'])
        self.assertIsNone(self.focus['phase'])

    async def test_when_the_client_is_away_it_says_so(self):
        c = await self.home()
        await self.post(c, '/api/home/timer', action='start', seconds=480, label='煮蛋')
        self.items = None
        _, j = await self.post(c, '/api/home/timer', action='start', seconds=300, label='烤箱')
        self.assertIn('原来的「煮蛋」已经停了', j['note'])

    async def test_one_slow_answer_does_not_end_the_focus_page(self):
        c = await self.home()
        state = lambda: self.get(c, '/api/home/state?fresh=1')
        await self.post(c, '/api/home/focus', action='start', minutes=25)
        _, j = await state()
        self.assertEqual(j['study']['focus'].get('phase'), 'focus')
        real = self.focus

        async def away(session, url, timeout=2.0, max_bytes=262144, etag_box=None):
            return None
        with mock.patch.object(H, '_get_json', away):
            t = time.monotonic
            with mock.patch.object(H.time, 'monotonic', lambda: t() + 3):
                _, j = await state()
            self.assertEqual(j['study']['focus'].get('phase'), 'focus')
            self.assertLess(j['study']['focus']['remaining'], real['remaining'])
            with mock.patch.object(H.time, 'monotonic', lambda: t() + 40):
                _, j = await state()
            self.assertIsNone((j['study'].get('focus') or {}).get('phase'))


# ------------------------------------------------------------------ 吃药提醒：真的主页服务 + 真的闹钟仓库
class MedicineTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = Clock(self.start)
        self.store = C.A.Alarms(self.dir / 'alarms', clock=self.clock)
        self.client = FakeClient(self.store, self.clock)
        self.cl = await self.stack.enter_async_context(TestClient(TestServer(C.web.make_app(self.client))))
        for p in (mock.patch.object(H, 'dt', self.clock.module()), mock.patch.dict(os.environ, {'HOME_CLIENT_URL': 'http://127.0.0.1:8090'})):
            p.start()
            self.addCleanup(p.stop)
        self.h = await self.home()

    async def fake_post(self, session, url, body, timeout=5.0, headers=None, **k):
        self.posted.append((url, body))
        if '/api/alarms' in url:
            r = await self.cl.post(url.split('8090', 1)[1], json=body, headers={'Host': '127.0.0.1:8090'})
            return r.status, await r.json()
        return 200, {'ok': True}

    async def fake_get(self, session, url, timeout=2.0, max_bytes=262144, etag_box=None):
        if url.endswith('/api/alarms'):
            r = await self.cl.get('/api/alarms', headers={'Host': '127.0.0.1:8090'})
            return await r.json()
        return None

    async def med(self, **b):
        return (await self.post(self.h, '/api/home/checkins', **b))[1]

    async def add(self, title='维生素D', who='大宝', meal='饭后', cyc='daily', **k):
        j = await self.med(action='create', title=title, who=who, meal=meal, cyc=cyc, **k)
        return j, (j.get('items') or [{}])[-1].get('id')

    def bells(self):
        return [dt.datetime.fromtimestamp(C.A.due(i), SH).strftime('%m-%d %H:%M') + ('+' if i.get('again') else '') for i in self.store.active()]

    def missed(self):
        return [dt.datetime.fromtimestamp(m['at'], SH).strftime('%m-%d %H:%M') for m in self.store.missed]

    async def test_a_tick_ahead_of_time_silences_that_dose_and_undo_brings_it_back(self):
        _, a = await self.add(times=['08:00', '20:00'])
        self.assertEqual(self.bells(), ['12-23 08:00', '12-23 20:00'])
        self.clock.set('2026-12-23 07:30')
        j = await self.med(action='punch', id=a, slot='08:00')
        self.assertEqual((j['done'], j['total'], self.bells()), (1, 2, ['12-23 20:00', '12-24 08:00']))
        await self.med(action='unpunch', id=a, slot='08:00')
        self.assertEqual(self.bells(), ['12-23 08:00', '12-23 20:00'])
        await self.med(action='punch', id=a, slot='08:00')
        self.clock.set('2026-12-23 08:00:01')
        self.assertEqual(self.client.take(), [])
        self.clock.set('2026-12-23 08:30')                       # undone after its time: it does not ring late
        await self.med(action='unpunch', id=a, slot='08:00')
        self.assertEqual(self.bells(), ['12-23 20:00', '12-24 08:00'])

    async def test_nobody_came_so_it_rings_once_more_and_is_then_noted(self):
        _, a = await self.add(times=['20:00'])
        self.clock.set('2026-12-23 20:00:01')
        self.assertEqual(len(self.client.take()), 1)
        self.clock.set('2026-12-23 20:03')
        await self.client.nobody_came()
        self.assertEqual((self.bells(), self.missed()), (['12-23 20:13+'], []))
        self.clock.set('2026-12-23 20:13:01')
        self.assertEqual(len(self.client.take()), 1)
        self.clock.set('2026-12-23 20:16')
        await self.client.nobody_came()
        self.assertEqual((self.bells(), self.missed()), (['12-24 20:00'], ['12-23 20:00']))
        await self.med(action='punch', id=a, slot='20:00')       # taken after all: the note goes
        self.assertEqual(self.missed(), [])

    async def test_a_tick_while_waiting_for_the_second_ring(self):
        _, a = await self.add(times=['20:00'])
        self.clock.set('2026-12-23 20:00:01')
        self.client.take()
        self.clock.set('2026-12-23 20:03')
        await self.client.nobody_came()
        await self.med(action='punch', id=a, slot='20:00')
        self.assertEqual(self.bells(), ['12-24 20:00'])

    async def test_an_ordinary_alarm_still_rings_only_once(self):
        await self.client.create_alarm('alarm', '起床', time='08:00')
        self.clock.set('2026-12-23 08:00:01')
        self.client.take()
        self.clock.set('2026-12-23 08:03')
        await self.client.nobody_came()
        self.assertEqual((self.bells(), len(self.store.missed)), ([], 1))

    async def test_taken_on_the_ringing_screen(self):
        await self.add(times=['20:00'])
        await self.add(title='钙片', who='二宝', times=['20:00'])
        self.clock.set('2026-12-23 20:00:01')
        self.assertEqual(len(self.client.take()), 2)
        with self.voice_reaches(self.h):
            r = await self.cl.post('/api/alarms/taken', json={}, headers={'Host': '127.0.0.1:8090'})
            j = await r.json()
        self.assertEqual((r.status, sorted(j['punched'])), (200, ['二宝 钙片', '大宝 维生素D']))
        await asyncio.sleep(0.05)
        self.assertIsNone(self.client.ring)
        _, j = await self.get(self.h, '/api/home/checkins')
        self.assertEqual((j['done'], j['total']), (2, 2))

    async def test_moving_the_time_keeps_the_tick(self):
        _, a = await self.add(times=['08:00', '20:00'])
        self.clock.set('2026-12-23 08:30')
        await self.med(action='punch', id=a, slot='08:00')
        j = await self.med(action='update', id=a, title='维生素D', who='大宝', meal='饭后', cyc='daily', days=0, times=['08:15', '20:00'])
        self.assertEqual((j['done'], j['total']), (1, 2))
        self.assertIn(f'{a}|08:15', j['today_log'])

    async def test_a_course_goes_on_where_it_stopped(self):
        self.clock.set('2026-12-28 12:00')
        j, a = await self.add(title='消炎药', cyc='course', days=3, times=['08:00', '19:00'])
        self.assertIn('第1/3天', j['items'][0]['day_badge'])
        self.clock.set('2026-12-29 12:00')
        j = await self.med(action='update', id=a, title='消炎药', who='大宝', meal='饭后', cyc='course', days=5, times=['08:00', '18:30'])
        self.assertIn('第2/5天', j['items'][0]['day_badge'])      # a new time does not start it over
        await self.med(action='toggle', id=a)
        self.assertEqual(self.bells(), [])
        self.clock.set('2026-12-31 07:00')
        j = await self.med(action='toggle', id=a)
        self.assertIn('第2/5天', j['items'][0]['day_badge'])      # paused two days, two days later

    async def test_every_few_days_taken_early_and_undone(self):
        _, a = await self.add(title='驱虫药', cyc='every', days=3, times=['09:00'])
        self.assertEqual(self.bells(), ['12-23 09:00'])
        self.clock.set('2026-12-23 09:30')
        await self.med(action='punch', id=a, slot='09:00')
        self.assertEqual(self.bells(), ['12-26 09:00'])
        self.clock.set('2026-12-25 12:00')
        await self.med(action='punch', id=a, slot='09:00')        # one day early: counted from today
        self.assertEqual(self.bells(), ['12-28 09:00'])
        await self.med(action='unpunch', id=a, slot='09:00')
        self.assertEqual(self.bells(), ['12-26 09:00'])

    async def test_the_next_dose_is_the_real_next_one(self):
        self.clock.set('2026-12-23 21:00')
        j, a = await self.add(times=['08:00', '20:00'])
        self.assertEqual((j['total'], j['next_label'][:8], len(j['off_today'])), (0, '明日 08:00', 2))
        self.clock.set('2026-12-24 08:10')
        await self.med(action='punch', id=a, slot='08:00')
        j = await self.med(action='punch', id=a, slot='20:00')
        self.assertTrue(j['next_label'].startswith('明日 08:00'), j['next_label'])
        self.clock.set('2026-12-25 00:01')                       # past midnight, the medicine day still open
        _, j = await self.get(self.h, '/api/home/checkins')
        self.assertTrue(j['next_label'].startswith('今日 08:00'), j['next_label'])

    async def test_the_same_medicine_is_not_added_twice(self):
        await self.add(times=['08:00', '20:00'])
        st, j = await self.post(self.h, '/api/home/checkins', action='create', title='维生素D', who='大宝', cyc='daily', times=['20:00'])
        self.assertEqual(st, 409)
        self.assertIn('20:00 已经有提醒了', j['error'])
        j, _ = await self.add(who='二宝', times=['20:00'])
        self.assertEqual(len(j['items']), 2)

    async def test_days_before_it_was_set_up_are_not_missed_days(self):
        await self.add(times=['08:00'])
        self.clock.set('2026-12-25 12:00')
        _, j = await self.get(self.h, '/api/home/checkins')
        self.assertEqual([d['total'] for d in j['recent7']], [0, 0, 0, 0, 1, 1, 1])

    async def test_a_damaged_list_is_kept_and_the_bells_stay(self):
        await self.add(times=['08:00', '20:00'])
        n = len(self.bells())
        (self.dir / 'med_checkins.json').write_text('{"items": [')
        h2 = await self.home()
        _, j = await self.get(h2, '/api/home/checkins')
        self.assertEqual((j['items'], (self.dir / 'med_checkins.json.bad').is_file(), len(self.bells())), ([], True, n))

    async def test_by_voice(self):
        say = lambda **a: asyncio.to_thread(C.bridge._call_home_checkin, a)
        with self.voice_reaches(self.h):
            await self.add(times=['08:00', '20:00'])
            await self.add(title='钙片', who='二宝', times=['20:00'])
            self.assertIn('先不提醒了', await say(action='pause', keyword='维生素'))
            self.assertEqual(self.bells(), ['12-23 20:00'])
            self.assertIn('本来就没在提醒', await say(action='pause', keyword='维生素'))
            self.assertIn('接着提醒', await say(action='resume', keyword='维生素'))
            self.assertEqual(len(self.bells()), 3)
            self.assertIn('有 2 项', await say(action='pause'))
            self.clock.set('2026-12-23 08:30')
            self.assertIn('已经打勾', await say(action='done', keyword='维生素'))


# ------------------------------------------------------------------ 闹铃
class AlarmTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = Clock('2026-12-23 21:00')
        self.store = C.A.Alarms(Path(tempfile.mkdtemp(dir=TMP)) / 'alarms', clock=self.clock)
        self.client = FakeClient(self.store, self.clock)

    async def tool(self, name, **a):
        r = await C.mcp.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': a}}, self.client)
        r = r if isinstance(r, dict) else json.loads(r)
        res = r.get('result') or r
        text = (res.get('content') or [{}])[0].get('text') or json.dumps(r, ensure_ascii=False)
        try:
            return json.loads(text)
        except ValueError:
            return text

    def rows(self):
        return [(i['label'], dt.datetime.fromtimestamp(C.A.due(i), SH).strftime('%m-%d %H:%M'), C.A.describe_repeat(i['repeat'])[:3]) for i in self.store.active()]

    async def test_the_same_alarm_is_not_added_twice(self):
        a = await self.tool('self.alarm.create', kind='alarm', time='07:00', repeat='workdays', label='起床')
        b = await self.tool('self.alarm.create', kind='alarm', time='07:00', repeat='workdays', label='起床')
        self.assertEqual((a['id'], b['id'], len(self.store.active())), (1, 1, 1))
        self.assertIn('本来就有', b['note'])
        await self.tool('self.alarm.create', kind='alarm', time='07:00', repeat='daily', label='起床')
        self.assertEqual(len(self.store.active()), 2)

    async def test_changing_one_by_voice(self):
        await self.tool('self.alarm.create', kind='alarm', time='07:00', repeat='workdays', label='起床')
        await self.tool('self.alarm.create', kind='alarm', id=1, time='06:30')
        self.assertEqual(self.rows(), [('起床', '12-24 06:30', '工作日')])
        await self.tool('self.alarm.create', kind='alarm', id=1, repeat='daily', label='跑步')
        self.assertEqual(self.rows(), [('跑步', '12-24 06:30', '每天')])
        await self.tool('self.alarm.create', kind='alarm', time='09:00', days_from_today=1)
        await self.tool('self.alarm.create', kind='alarm', id=2, time='10:00')
        self.assertIn(('', '12-24 10:00', ''), self.rows())        # the day stays
        await self.tool('self.alarm.create', kind='alarm', id=2, days_from_today=2)
        self.assertIn(('', '12-25 10:00', ''), self.rows())
        self.assertIn('没有了', str(await self.tool('self.alarm.create', kind='alarm', id=77, time='06:30')))

    async def test_medicine_bells_are_changed_in_the_medicine_list(self):
        it = await self.client.create_alarm('alarm', C.A.MED_PREFIX + '大宝 维生素D（饭后）', repeat={'type': 'daily'}, time='08:00')
        r = await self.tool('self.alarm.cancel', id=it['id'])
        self.assertFalse(r['success'])
        self.assertIn('吃药提醒', r['reason'])
        await self.tool('self.alarm.create', kind='timer', minutes=5, label='面')
        await self.tool('self.alarm.cancel', all=True)
        self.assertEqual(len(self.store.active()), 1)
        with self.assertRaisesRegex(ValueError, '吃药提醒'):
            self.store.update(it['id'], time='09:00')

    async def test_which_countdown_is_meant(self):
        await self.tool('self.alarm.create', kind='timer', minutes=5, label='面')
        await self.tool('self.alarm.create', kind='timer', minutes=9, label='蛋')
        self.client.hub.connected = True                          # asked by voice
        with mock.patch.object(C.bridge, 'get_home_desk_timer', lambda **k: None):
            r = await self.tool('self.alarm.cancel', kind='timer')
            self.assertFalse(r.get('success'))
            self.assertEqual(sorted(i['label'] for i in r['items']), ['蛋', '面'])
            self.assertEqual(len(self.store.active()), 2)
            self.store.remove(1)
            r = await self.tool('self.alarm.cancel', kind='timer')
            self.assertTrue(r.get('success'))
            self.assertEqual(self.store.active(), [])

    async def test_moving_one_that_is_snoozed(self):
        await self.tool('self.alarm.create', kind='alarm', time='21:10', label='关火')
        self.clock.set('2026-12-23 21:10:01')
        self.client.take()
        await self.tool('self.alarm.snooze')
        self.assertEqual(self.rows()[0][1], '12-23 21:20')
        await self.tool('self.alarm.create', kind='alarm', id=1, time='22:00')
        self.assertEqual(self.rows()[0][1], '12-23 22:00')
        self.clock.set('2026-12-23 21:20:30')
        self.assertEqual(self.client.take(), [])
        self.clock.set('2026-12-23 22:00:01')
        self.assertEqual(self.client.take(), ['关火'])
        self.client.ring['stop'].set()
        await self.client.ring['task']

    async def test_the_page_can_change_and_skip(self):
        async with TestClient(TestServer(C.web.make_app(self.client))) as c:
            async def post(path, **b):
                r = await c.post(path, json=b, headers={'Host': '127.0.0.1:8090'})
                return r.status, await r.json()
            _, a = await post('/api/alarms/create', kind='alarm', time='07:00', repeat='workdays', label='起床')
            _, b = await post('/api/alarms/create', kind='alarm', time='07:00', repeat='workdays', label='起床')
            self.assertTrue(b['item']['existing'])
            st, j = await post('/api/alarms/update', id=a['item']['id'], time='07:20', repeat='')
            self.assertEqual((st, j['item'].get('repeat')), (200, ''))
            self.assertEqual((await post('/api/alarms/update', id=a['item']['id']))[0], 400)
            self.assertEqual((await post('/api/alarms/update', id=99, time='07:20'))[0], 400)
            r = await c.get('/api/alarms', headers={'Host': '127.0.0.1:8090'})
            row = (await r.json())['items'][0]
            self.assertEqual((row['time'], bool(row.get('rule'))), ('07:20', False))

    async def test_volume_zero_is_said(self):
        self.assertIn('note', await self.tool('self.alarm.set_volume', volume=0))
        self.assertNotIn('note', await self.tool('self.alarm.set_volume', volume=30))


# ------------------------------------------------------------------ 留言和提醒
class ReminderTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.box = H.Inbox(self.dir / 'messages.json')
        self.c = await self.home(self.box)
        self.today = dt.datetime.now(SH).date()

    async def tool(self, **kw):
        self.box.recent_adds.clear()
        return (await self.post(self.c, '/api/home/messages/tool', **kw))[1]

    def test_month_days(self):
        self.assertEqual([H._month_day(v) for v in (15, [15], '15', '15号', '每月15号', '二十五号', '三十一日', 32, True, [1, 2], '周三', '')],
                         [[15], [15], [15], [15], [15], [25], [31], [], [], [], [], []])
        self.assertEqual(H.parse_repeat('每月', '31号'), ('monthly', [31]))
        self.assertEqual(H.repeat_label({'repeat': 'monthly', 'days': [15]}), '每月15号')

    def test_the_31st_in_a_short_month_is_its_last_day(self):
        t = H._make_local_dt(dt.date(2027, 1, 31), 9, 0, SH).timestamp()
        got = []
        for _ in range(12):
            t = H.remind_next(t, 'monthly', [31])
            got.append(dt.datetime.fromtimestamp(t, SH).strftime('%m-%d'))
        self.assertEqual(got, ['02-28', '03-31', '04-30', '05-31', '06-30', '07-31', '08-31', '09-30', '10-31', '11-30', '12-31', '01-31'])

    async def test_up_to_a_year_ahead_and_every_month(self):
        far = self.today + dt.timedelta(days=200)
        j = await self.tool(action='remind', text='交学费', day=far.isoformat(), time='08:30')
        self.assertTrue(j['ok'], j)
        self.assertIn(f'{far.month}月{far.day}日 8:30', j['text'])
        self.assertIn('本来就有', (await self.tool(action='remind', text='交学费', day=far.isoformat(), time='08:30'))['text'])
        self.assertEqual(len(self.box.pending()), 1)
        j = await self.tool(action='remind', text='续保', day=(self.today + dt.timedelta(days=500)).isoformat(), time='08:30')
        self.assertFalse(j['ok'])
        self.assertIn('一年以内', j['text'])
        self.assertIn('每月25号 21:00', (await self.tool(action='remind', text='缴费', time='21:00', repeat='monthly', weekdays='二十五号'))['text'])

    async def test_taking_one_back_by_words_person_time_or_all(self):
        await self.tool(action='remind', text='带水杯', who=F[0], time='07:10', repeat='workdays')
        await self.tool(action='remind', text='带水杯', who=F[1], time='07:20', repeat='workdays')
        await self.tool(action='remind', text='还信用卡', time='09:00', repeat='monthly', weekdays=[15])
        await self.tool(action='remind', text='关火', in_minutes=20)
        j = await self.tool(action='cancel', keyword='带水杯')
        self.assertFalse(j['ok'])
        self.assertEqual(j['text'].count('带水杯'), 2)
        self.assertTrue((await self.tool(action='cancel', keyword=f'给{F[1]}的'))['ok'])
        self.assertIn('还信用卡', (await self.tool(action='cancel', keyword='9点'))['text'])
        self.assertIn('没有找到「不存在」', (await self.tool(action='cancel', keyword='不存在'))['text'])
        self.assertTrue((await self.tool(action='cancel', keyword='关火那个'))['ok'])
        self.assertTrue((await self.tool(action='cancel', keyword='全部'))['ok'])
        self.assertEqual(self.box.pending(), [])
        self.assertIn('没有待提醒', (await self.tool(action='cancel'))['text'])

    async def test_the_21st_is_refused_instead_of_pushing_one_out(self):
        for i in range(H.MAX_PENDING):
            self.box.recent_adds.clear()
            self.box.add(f'事{i}', 'phone', '', '', time.time() + 86400 + i * 600)
        j = await self.tool(action='remind', text='第21条', in_minutes=30)
        self.assertFalse(j['ok'])
        self.assertIn('最多 20 条', j['text'])
        self.assertEqual(len(self.box.pending()), 20)

    async def test_a_repeating_reminder_leaves_one_line_on_the_board(self):
        for i in range(18):
            self.box.recent_adds.clear()
            self.box.add(f'留言{i}', 'phone')
        t = self.box.add('喝水', 'phone', '', '', time.time() + 100, 'daily')['due']
        for _ in range(8):
            self.box.fire_due(t + 1)
            t = self.box.pending()[0]['due']
        self.assertEqual((sum(1 for m in self.box.items if not m.get('due')), sum(1 for m in self.box.items if m.get('fired')), len(self.box.pending())), (18, 1, 1))

    async def test_what_did_that_last_one_say(self):
        self.box.add('晚上早点回来', 'phone', F[1])
        self.assertIn('晚上早点回来', (await self.tool(action='read'))['text'])
        j = await self.tool(action='read')
        self.assertIn('没有新留言。最近一条是', j['text'])
        self.assertIn('晚上早点回来', j['text'])

    async def test_from_the_phone(self):
        def when(j):
            return dt.datetime.fromtimestamp(j['message']['due'], SH)
        P = '/api/home/messages'
        st, j = await self.post(self.c, P, text='第40天', due=1, clock='08:00', day=40)
        self.assertEqual((st, (when(j).date() - self.today).days), (200, 40))
        self.box.recent_adds.clear()
        st, j = await self.post(self.c, P, text='每月', due=1, clock='00:01', day=0, repeat='monthly', days=[self.today.day])
        self.assertEqual((st, j['message']['days']), (200, [self.today.day]))
        self.assertGreater((when(j).date() - self.today).days, 27)
        self.box.recent_adds.clear()
        self.assertEqual((await self.post(self.c, P, text='太远', due=1, clock='08:00', day=400))[0], 400)

    async def test_a_voice_message_without_words_is_tried_again_later(self):
        clip = b'ID3\x03\x00\x00\x00\x00\x00\x00' + b'\x00' * 128
        ids = [self.box.add_voice(clip, 5.0, 'phone', '')['id'] for _ in range(3)]
        by = {m['id']: m for m in self.box.items}
        now = time.time()
        by[ids[0]]['at'], by[ids[1]]['at'], by[ids[2]]['at'] = now - 600, now - 3 * 86400, now - 60
        step, started, real = self.app[H.RETRY_TRANSCRIPTS], [], asyncio.create_task

        async def nothing():
            return None

        def spy(coro, **k):
            started.append(1)
            coro.close()
            return real(nothing())
        with mock.patch.object(H, 'asr_endpoint', lambda *a, **k: None):
            step()
        self.assertEqual(started, [])                            # the home computer is off
        t = time.monotonic
        with mock.patch.object(H, 'asr_endpoint', lambda *a, **k: ('http://127.0.0.1:9/', 'k', 'm')), mock.patch.object(H.asyncio, 'create_task', spy):
            for n in range(9):
                with mock.patch.object(H.time, 'monotonic', lambda n=n: t() + n * 1801):
                    step()
                    for _ in range(4):
                        await asyncio.sleep(0)
                    step()                                      # at the same moment: not once more
        self.assertEqual(len(started), 6)                        # one message, every half hour, six times


# ------------------------------------------------------------------ 倒数日
class CountdownTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.c = await self.home()
        self.today = dt.datetime.now(SH).date()

    async def tool(self, **kw):
        return (await self.post(self.c, '/api/home/countdowns/tool', **kw))[1]

    def test_full_years_by_their_date(self):
        def at(start, now):
            e = H._enrich_cd({'id': 'x' * 12, 'title': 't', 'kind': 'countup', 'date': start}, dt.date.fromisoformat(now))
            return e['days'], e['anniv_label'], e['span_hint']
        self.assertEqual(at('2024-02-29', '2025-02-27'), (364, '', '距满 1 年还差 1 天'))
        self.assertEqual(at('2024-02-29', '2025-02-28'), (365, '满1年', '今天满 1 年'))
        self.assertEqual(at('2016-12-24', '2026-12-23')[1:], ('满9年', '距满 10 年还差 1 天'))
        self.assertEqual(at('2016-12-24', '2026-12-24')[1:], ('满10年', '今天满 10 年'))
        self.assertEqual(at('2026-09-14', '2026-12-23')[2], '已达成 100 天里程碑')
        self.assertEqual(at('2026-10-02', '2026-12-23')[2], '距 100 天还差 18 天')

    async def test_found_by_the_way_one_says_it(self):
        await self.tool(action='add', title='外婆生日', kind='yearly_lunar', lunar_date='十月十二')
        await self.tool(action='add', title='坚持跑步', kind='countup', date='2024-02-29')
        await self.tool(action='add', title='坚持阅读', kind='countup', date='2024-03-01')
        for kw in ('外婆的生日', '外婆生日', '那个生日'):
            self.assertIn('外婆生日', (await self.tool(action='query', keyword=kw))['text'], kw)
        j = await self.tool(action='delete', keyword='坚持')
        self.assertFalse(j['ok'])
        self.assertIn('相近的有', j['text'])
        self.assertTrue((await self.tool(action='delete', keyword='外婆的生日'))['ok'])
        self.assertIn('没有找到「没有的」', (await self.tool(action='delete', keyword='没有的'))['text'])

    async def test_spoken_days_of_the_month(self):
        y, m = divmod(self.today.year * 12 + self.today.month, 12)
        j = await self.tool(action='add', title='旅行', date='下个月3号')
        self.assertIn(f'{m + 1}月3日', j['text'])
        self.assertFalse((await self.tool(action='add', title='错', date='下个月32号'))['ok'])
        j = await self.tool(action='add', title='坚持', kind='countup', date=f'{self.today.day}号')
        self.assertIn('已累计 0 天', j['text'])
        self.assertNotRegex(j['text'], r'\d{4}-\d\d-\d\d')

    async def test_the_same_one_is_not_added_twice_and_unpin_needs_no_name(self):
        row = dict(title='开学', kind='once', date=(self.today + dt.timedelta(days=60)).isoformat(), category='exam')
        _, a = await self.post(self.c, '/api/home/countdowns', **row)
        _, b = await self.post(self.c, '/api/home/countdowns', **row)
        self.assertEqual((a['item'].get('existing'), b['item'].get('existing')), (None, True))
        await self.tool(action='pin', keyword='开学')
        self.assertIn('取消主页置顶', (await self.tool(action='unpin'))['text'])
        self.assertIn('没有置顶', (await self.tool(action='unpin'))['text'])


# ------------------------------------------------------------------ 课程表
class TimetableTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = Clock('2026-12-31 19:00')
        p = mock.patch.object(H, 'dt', self.clock.module())
        p.start()
        self.addCleanup(p.stop)
        self.c = await self.home()

    async def kids(self):
        return (await self.get(self.c, '/api/home/schedules'))[1]

    async def test_the_sample_is_marked_until_it_is_ones_own(self):
        j = await self.kids()
        self.assertEqual([k['sample'] for k in j['kids']], ['all', 'all'])
        for i, x in enumerate(('化学', '围棋', '地理')):
            await self.post(self.c, '/api/home/schedules', action='set_cell', kid='kid1', day='4', period=i, subject=x)
        self.assertEqual([k['sample'] for k in (await self.kids())['kids']], ['most', 'all'])
        grid = {str(d): ['语文', '化学', '围棋', '数学', '地理', '英语', '班会'] for d in range(1, 6)}
        _, j = await self.post(self.c, '/api/home/schedules', action='update_kid', kid='kid1', grid=grid)
        self.assertEqual([k['sample'] for k in j['kids']], ['', 'all'])
        stored = json.loads((self.dir / 'kid_schedules.json').read_text('utf-8'))
        self.assertNotIn('off', stored)
        self.assertNotIn('sample', stored['kids'][0])

    async def test_holidays_and_make_up_days_come_with_it(self):
        if H.HolidayUtil is None:
            self.skipTest('no holiday table')
        j = await self.kids()
        self.assertEqual(j['off'].get('2027-01-01'), '元旦')
        before = j['off']
        self.clock.set('2027-01-04 09:00')                       # a new day: worked out again
        self.assertNotEqual((await self.kids())['off'], before)

    async def test_damaged_files_are_kept(self):
        for name in ('kid_schedules.json', 'vocab_book.json', 'worldclock.json'):
            (self.dir / name).write_text('{"kids": [', 'utf-8')
        c = await self.home()
        for path in ('/api/home/schedules', '/api/home/vocab', '/api/home/worldclock'):
            self.assertEqual((await self.get(c, path))[0], 200, path)
        self.assertEqual(sorted(p.name for p in self.dir.glob('*.bad')), ['kid_schedules.json.bad', 'vocab_book.json.bad', 'worldclock.json.bad'])

    def test_a_damaged_board_keeps_its_recordings(self):
        d = self.dir / 'b'
        d.mkdir()
        box = H.Inbox(d / 'messages.json')
        m = box.add_voice(b'ID3\x03\x00\x00\x00\x00\x00\x00' + b'\x00' * 128, 5.0, 'phone', '')
        clips = lambda: [p for p in box.voice_dir.iterdir() if m['id'] in p.name]
        self.assertTrue(clips())
        (d / 'messages.json').write_text('[{"id":')
        again = H.Inbox(d / 'messages.json')
        self.assertEqual((again.items, (d / 'messages.json.bad').is_file(), bool(clips())), ([], True, True))


# ------------------------------------------------------------------ 英语词典、生词本
class DictionaryTests(Base):
    async def test_not_connected_is_not_an_unknown_word(self):
        mode = {'sug': True, 'det': True}

        class Resp:
            status = 200

            def __init__(self, obj):
                self.b = json.dumps(obj).encode()
                self.content = self

            async def iter_chunked(self, _n):
                yield self.b

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

        class Net:
            def __init__(self, real):
                self.real = real

            def __getattr__(self, k):
                return getattr(self.real, k)

            def get(self, url, **k):
                if not mode['sug']:
                    raise OSError('down')
                return Resp({'data': {'entries': [{'entry': 'serendipity', 'explain': 'n. 意外发现'}]}})

            def post(self, url, **k):
                if not mode['det']:
                    raise OSError('down')
                q = k['data']['q']
                return Resp({} if q == 'zzzz' else {'ec': {'word': {'return-phrase': q, 'trs': [{'pos': 'n.', 'tran': '意外发现'}]}}})
        c = await self.home()
        dict.__setitem__(self.app._state, H.SESSION, Net(self.app[H.SESSION]))

        async def look(q):
            r = await c.get('/api/home/dict', params={'q': q}, headers=HDR)
            j = await r.json()
            return bool(j['entry']), j['offline']
        self.assertEqual(await look('serendipity'), (True, False))
        self.assertEqual(await look('zzzz'), (False, False))      # really not in it
        mode['det'] = False
        self.assertEqual(await look('seren'), (False, True))      # suggestions came, the meaning did not
        mode['det'] = True
        t = time.monotonic
        with mock.patch.object(H.time, 'monotonic', lambda: t() + 6):
            self.assertEqual(await look('seren'), (True, False))  # and it is not remembered for minutes

    async def test_the_full_word_book_says_which_one_made_room(self):
        c = await self.home()
        book = [{'w': f'word{i}', 'm': '释义'} for i in range(300)]
        (self.dir / 'vocab_book.json').write_text(json.dumps(book), 'utf-8')
        _, j = await self.post(c, '/api/home/vocab', action='toggle', w='newest', m='最新')
        self.assertEqual((j['saved'], j['dropped'], len(j['items']), j['items'][0]['w']), (True, 'word299', 300, 'newest'))
        _, j = await self.post(c, '/api/home/vocab', action='toggle', w='newest')
        self.assertNotIn('dropped', j)


# ------------------------------------------------------------------ 汇率
class CurrencyTests(Base):
    async def rates(self, c, q=''):
        return (await self.get(c, '/api/home/fx' + q))[1]

    async def test_never_online_is_a_reference_price_not_just_updated(self):
        with mock.patch.object(H, 'SESSION', H.SESSION):
            c = await self.home()

            class Down:
                closed = False

                def get(self, *a, **k):
                    raise OSError('down')
                post = get

                async def close(self):
                    return None
            real = self.app[H.SESSION]
            dict.__setitem__(self.app._state, H.SESSION, Down())
            try:
                j = await self.rates(c)
                self.assertEqual((j['ok'], j['offline'], j['builtin'], j['updated_at']), (True, True, True, 0))
                self.assertGreater(j['rates']['USD'], 0)
                # with an earlier answer on disk: that one, and its own time
                at = int(time.time()) - 3 * 86400
                rates = {k: v for k, v in j['rates'].items()}
                rates['USD'] = 0.5
                (self.dir / 'fx_rates.json').write_text(json.dumps({'ok': True, 'base': 'CNY', 'rates': rates, 'updated_at': at, 'source': 'x', 'quote_time': 'y'}), 'utf-8')
                c2 = await self.home()
                dict.__setitem__(self.app._state, H.SESSION, Down())
                j = await self.rates(c2)
                self.assertEqual((j['offline'], j['builtin'], j['updated_at'], j['rates']['USD']), (True, False, at, 0.5))
            finally:
                await real.close()

    async def test_the_voice_only_takes_a_recent_answer(self):
        at = int(time.time()) - 3 * 3600
        c0 = await self.home()
        seed = (await self.rates(c0))['rates']
        (self.dir / 'fx_rates.json').write_text(json.dumps({'ok': True, 'base': 'CNY', 'rates': seed, 'updated_at': at, 'source': 'x', 'quote_time': 'y'}), 'utf-8')
        c = await self.home()
        asked = []

        class Down:
            def get(self, *a, **k):
                asked.append(1)
                raise OSError('down')
            post = get

            async def close(self):
                return None
        dict.__setitem__(self.app._state, H.SESSION, Down())
        await self.rates(c)                                      # the page: three hours old is good enough
        self.assertEqual(asked, [])
        await self.rates(c, '?max_age=1800')                     # the voice: asks the bank first
        self.assertTrue(asked)


# ------------------------------------------------------------------ 世界时钟
class WorldClockTests(Base):
    async def test_old_zone_names_become_the_real_ones(self):
        # as on the device (Ubuntu keeps the old names in a package of their own); the browser still gives them
        old_names = {'Asia/Calcutta': 'Asia/Kolkata', 'Europe/Kiev': 'Europe/Kyiv', 'Asia/Saigon': 'Asia/Ho_Chi_Minh'}
        known = frozenset(zoneinfo.available_timezones()) - set(old_names)
        with mock.patch.object(zoneinfo, 'available_timezones', lambda: known):
            c = await self.home()
        p = mock.patch.dict(H._tz_mod.ZONE_LINKS, old_names)
        p.start()
        self.addCleanup(p.stop)
        for old in ('Asia/Calcutta', 'Europe/Kiev', 'Asia/Saigon', 'Asia/Kolkata'):
            st, j = await self.post(c, '/api/home/worldclock', action='add', tz=old)
            self.assertEqual(st, 200, old)
        for old in ('Asia/Calcutta', 'Europe/Kiev', 'Asia/Saigon'):
            self.assertNotIn(old, j['cities'])
        for new in ('Asia/Kolkata', 'Europe/Kyiv', 'Asia/Ho_Chi_Minh'):
            self.assertEqual(j['cities'].count(new), 1, new)
        r = await c.post('/api/home/worldclock', json={'action': 'add', 'tz': 'Nowhere/City'}, headers=HDR)
        self.assertEqual(r.status, 400)


if __name__ == '__main__':
    unittest.main(verbosity=2)
