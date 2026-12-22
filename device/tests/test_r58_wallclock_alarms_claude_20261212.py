#!/usr/bin/env python3
"""r58（2026-12-12 Claude）：换时区后闹钟、提醒按新时区的同一钟点响（用户定的）。

用户原话：「国内设置 7 点。改成多伦多以后这个闹铃就是多伦多 7 点响。」

1. 闹钟（客户端）：重复闹钟本来就按新时区的钟点重排；一次性闹钟按「几点」设的，记下日期和钟点（wall），
   换时区后还是那一天的那个钟点；换过去那个钟点已经过了，就下一次到那个钟点再响。「20 分钟后」和
   「再睡 10 分钟」不变。已经到点还没响的，留给 take_due（迟响一次或记成错过）。
2. 留言提醒（主页）：按钟点设的提醒记下设的时区（tz），换时区后按新时区的同一钟点；重复的按规则下一次；
   老的重复提醒（没有 tz）载入时补上当前时区。
3. 手机页（对讲）：原来写死按北京时间算、按北京时间显示；改成按设备的时区（随留言列表一起给），
   提醒的「明天 7 点」由主页按设备时钟算（手机可能在别的时区）。
"""
from __future__ import annotations

import ast
import datetime as dt
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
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
HOME_PY = _resolve('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py')
IC_PY = _resolve('/usr/local/bin/thinksmart-intercom.py', 'intercom/thinksmart-intercom.py')
CLIENT_ROOT = Path('/opt/thinksmart/client/1.0.0-self') if IS_DEVICE else (REPO_DEV / 'xiaozhi-client')
CLIENT_PY = Path('/opt/thinksmart/client/current/.venv/bin/python')
ADDONS_PY = Path('/opt/thinksmart-addons/venv/bin/python')
JSC = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc'


def _python_with(module: str, preferred: Path) -> str | None:
    """The device's venv for that service, else this Python if it has the module."""
    if IS_DEVICE and preferred.exists():
        return str(preferred)
    return sys.executable if importlib.util.find_spec(module) is not None else None


def _run(testcase, py: str, script: str, marker: str, **env):
    r = subprocess.run([py, '-B', '-c', script], env={**os.environ, **env}, capture_output=True, text=True, timeout=60)
    testcase.assertEqual(r.returncode, 0, (r.stderr or r.stdout)[-4000:])
    testcase.assertIn(marker, r.stdout)


def _js_func(src: str, name: str) -> str:
    """The source of `function name(...) {...}` in a page script (braces counted)."""
    i = src.index(f'function {name}(')
    j = src.index('{', i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == '{':
            depth += 1
        elif src[k] == '}':
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(f'unbalanced {name}')


class TestR58WallClock(unittest.TestCase):
    # ---- 1. alarms -------------------------------------------------------------------------------
    def test_01_alarms_keep_clock_time_across_a_switch(self):
        py = _python_with('numpy', CLIENT_PY)
        if py is None:
            self.skipTest('no numpy for this Python (the client needs it)')
        script = r"""
import datetime as dt, json, os, pathlib, sys, tempfile
from zoneinfo import ZoneInfo
sys.path.insert(0, os.environ['R58_SYS_BIN'])
sys.path.insert(0, os.environ['R58_CLI_ROOT'])
from thinksmart_client import alarms
SH, TOR = ZoneInfo('Asia/Shanghai'), ZoneInfo('America/Toronto')
def wall(ts, tz):
    d = dt.datetime.fromtimestamp(ts, tz)
    return (d.date().isoformat(), d.hour, d.minute)

with tempfile.TemporaryDirectory() as td:
    td = pathlib.Path(td)
    # 2026-12-12 08:30 in Shanghai == 2026-12-11 19:30 in Toronto
    clock = [dt.datetime(2026, 12, 12, 8, 30, tzinfo=SH).timestamp()]
    alarms.LOCAL_TZ = SH
    st = alarms.Alarms(directory=td / 'a', clock=lambda: clock[0])
    daily = st.create('alarm', '起床', repeat='daily', time='07:00')
    tomorrow = st.create('alarm', '早班', time='07:00', days_from_today=1)
    dated = st.create('reminder', '吃药', time='08:00', date='2026-12-14')
    tonight = st.create('alarm', '晚上', time='20:00', days_from_today=0)
    rel = st.create('timer', '煮蛋', minutes=20)
    assert tomorrow['wall'] == '2026-12-13T07:00' and dated['wall'] == '2026-12-14T08:00', (tomorrow, dated)
    assert daily['wall'] is None and rel['wall'] is None
    rel_at = rel['at']

    # the device moves to Toronto
    alarms.LOCAL_TZ = TOR
    assert st.recompute_for_timezone(clock[0]) is True
    by = {i['id']: i for i in st.items}
    assert wall(by[daily['id']]['at'], TOR) == ('2026-12-12', 7, 0), '国内 7 点的每天闹钟：多伦多 7 点'
    assert wall(by[tomorrow['id']]['at'], TOR) == ('2026-12-13', 7, 0)
    assert wall(by[dated['id']]['at'], TOR) == ('2026-12-14', 8, 0)
    assert wall(by[tonight['id']]['at'], TOR) == ('2026-12-12', 20, 0)
    assert by[rel['id']]['at'] == rel_at, '「20 分钟后」还是 20 分钟后'
    saved = json.loads((td / 'a' / 'alarms.json').read_text('utf-8'))
    assert saved['timezone'] == 'America/Toronto'
    assert {i['id']: i.get('wall') for i in saved['items']}[tomorrow['id']] == '2026-12-13T07:00'

    # and back: the same clock times in Shanghai again, nothing drifts
    alarms.LOCAL_TZ = SH
    st.recompute_for_timezone(clock[0])
    by = {i['id']: i for i in st.items}
    assert wall(by[daily['id']]['at'], SH) == ('2026-12-13', 7, 0)
    assert wall(by[tomorrow['id']]['at'], SH) == ('2026-12-13', 7, 0)
    assert wall(by[tonight['id']]['at'], SH) == ('2026-12-12', 20, 0)

    # east: 20:00 set in Toronto at 08:00 has gone by on the Shanghai clock (21:00 there): the next 20:00
    clock2 = [dt.datetime(2026, 12, 12, 8, 0, tzinfo=TOR).timestamp()]
    alarms.LOCAL_TZ = TOR
    st2 = alarms.Alarms(directory=td / 'b', clock=lambda: clock2[0])
    eve = st2.create('alarm', '晚上', time='20:00', days_from_today=0)
    soon = st2.create('alarm', '马上', time='08:01', days_from_today=0)
    clock2[0] += 90          # 08:01 is due, not taken yet
    alarms.LOCAL_TZ = SH
    st2.recompute_for_timezone(clock2[0])
    by2 = {i['id']: i for i in st2.items}
    assert wall(by2[eve['id']]['at'], SH) == ('2026-12-13', 20, 0)
    assert by2[eve['id']]['wall'] == '2026-12-12T20:00'
    assert by2[soon['id']]['at'] == soon['at'], '已经到点的留给 take_due'

    # snoozes stay that many minutes away
    alarms.LOCAL_TZ = SH
    clock3 = [dt.datetime(2026, 12, 12, 6, 59, tzinfo=SH).timestamp()]
    st3 = alarms.Alarms(directory=td / 'c', clock=lambda: clock3[0])
    one = st3.create('alarm', '小睡', time='07:00', days_from_today=0)
    clock3[0] = one['at'] + 5
    st3.finish([one], one['at'], True, now=clock3[0])
    st3.snooze(10, now=clock3[0])
    snz = st3.items[0]['snooze']
    alarms.LOCAL_TZ = TOR
    st3.recompute_for_timezone(clock3[0])
    assert st3.items[0]['snooze'] == snz and st3.items[0]['at'] is None

    # loading: only one-offs keep a wall, and only a real date
    alarms.LOCAL_TZ = SH
    at = dt.datetime(2026, 12, 13, 7, 0, tzinfo=SH).timestamp()
    (td / 'd').mkdir()
    (td / 'd' / 'alarms.json').write_text(json.dumps({'version': 1, 'timezone': 'Asia/Shanghai', 'next_id': 4, 'items': [
        {'id': 1, 'kind': 'alarm', 'label': 'a', 'repeat': {'type': 'daily'}, 'time': '07:00', 'wall': '2026-12-13T07:00', 'at': at, 'created': 1.0},
        {'id': 2, 'kind': 'alarm', 'label': 'b', 'repeat': None, 'time': None, 'wall': '2026-13-40T07:00', 'at': at, 'created': 1.0},
        {'id': 3, 'kind': 'alarm', 'label': 'c', 'repeat': None, 'time': None, 'wall': '2026-12-13T07:00', 'at': at, 'created': 1.0},
        {'id': 4, 'kind': 'alarm', 'label': 'd', 'repeat': None, 'time': None, 'wall': '2026-12-13T7:00', 'at': at, 'created': 1.0}]}),
        encoding='utf-8')
    st4 = alarms.Alarms(directory=td / 'd', clock=lambda: clock[0])
    assert {i['id']: i['wall'] for i in st4.items} == {1: None, 2: None, 3: '2026-12-13T07:00', 4: None}
    assert alarms.wall_at('2026-12-13T07:00', clock[0], TOR) == dt.datetime(2026, 12, 13, 7, 0, tzinfo=TOR).timestamp()
    assert alarms.wall_at('nonsense', clock[0]) is None
print('R58_ALARMS_OK')
"""
        _run(self, py, script, 'R58_ALARMS_OK', R58_SYS_BIN=str(TZ_PY.parent), R58_CLI_ROOT=str(CLIENT_ROOT))

    # ---- 2. message reminders ------------------------------------------------------------------
    def test_02_reminders_keep_clock_time_across_a_switch(self):
        py = _python_with('aiohttp', ADDONS_PY)
        if py is None:
            self.skipTest('no aiohttp for this Python (the home service needs it)')
        script = r"""
import asyncio, datetime as dt, json, os, pathlib, sys, tempfile, time
from unittest import mock
from zoneinfo import ZoneInfo
sys.path.insert(0, os.environ['R58_SYS_BIN'])
td = pathlib.Path(tempfile.mkdtemp())
os.environ['STATE_DIRECTORY'] = str(td / 'state')
import importlib.util
spec = importlib.util.spec_from_file_location('ts_home_r58', os.environ['R58_HOME_PY'])
hm = importlib.util.module_from_spec(spec); spec.loader.exec_module(hm)
SH, TOR = ZoneInfo('Asia/Shanghai'), ZoneInfo('America/Toronto')
def wall(ts, tz):
    d = dt.datetime.fromtimestamp(ts, tz)
    return (d.date().isoformat(), d.hour, d.minute)
zone = [SH]
now0 = dt.datetime(2026, 12, 12, 8, 30, tzinfo=SH).timestamp()   # == 12-11 19:30 in Toronto
clock = [now0]
with mock.patch.object(hm, '_local_tz', side_effect=lambda: zone[0]), \
     mock.patch.object(hm.time, 'time', side_effect=lambda: clock[0]):
    # the phone's 「今天/明天/后天 + 几点」 on the device's clock
    assert wall(hm.due_from_clock(1, '07:00', True), SH) == ('2026-12-13', 7, 0)   # repeating: 7:00 has passed today
    assert wall(hm.due_from_clock(2, '09:15', False), SH) == ('2026-12-14', 9, 15)
    zone[0] = TOR
    assert wall(hm.due_from_clock(1, '07:00', False), TOR) == ('2026-12-12', 7, 0)
    assert wall(hm.due_from_clock(0, '19:00', True), TOR) == ('2026-12-12', 19, 0)
    assert wall(hm.due_from_clock(40, '07:00', False), TOR) == ('2027-01-20', 7, 0)   # r108: any day within a year
    for bad in ((0, '24:00'), (367, '07:00'), (True, '07:00'), (0, 700), (0, '7点')):
        assert hm.due_from_clock(bad[0], bad[1], False) is None, bad
    zone[0] = SH

    ib = hm.Inbox(td / 'm' / 'messages.json')
    daily = ib.add('吃药', 'phone', '', '', hm.due_from_clock(0, '07:00', True), 'daily', None, True)
    once = ib.add('交表', 'phone', '', '', hm.due_from_clock(2, '09:15', False), None, None, True)
    rel = ib.add('关火', 'screen', '', '', now0 + 1200.5, None, None, False)
    assert daily['tz'] == 'Asia/Shanghai' and once['tz'] == 'Asia/Shanghai' and 'tz' not in rel
    rel_due = rel['due']
    zone[0] = TOR                     # the device moves to Toronto
    pend = {m['text']: m for m in ib.pending()}
    assert wall(pend['吃药']['due'], TOR) == ('2026-12-12', 7, 0) and pend['吃药']['tz'] == 'America/Toronto', pend['吃药']
    assert wall(pend['交表']['due'], TOR) == ('2026-12-14', 9, 15)
    assert pend['关火']['due'] == rel_due, '「20 分钟后」还是 20 分钟后'
    disk = {m['text']: m.get('tz') for m in json.loads(ib.path.read_text('utf-8'))}
    assert disk == {'吃药': 'America/Toronto', '交表': 'America/Toronto', '关火': None}, disk
    zone[0] = SH                      # and back
    pend = {m['text']: m for m in ib.pending()}
    assert wall(pend['吃药']['due'], SH) == ('2026-12-13', 7, 0) and wall(pend['交表']['due'], SH) == ('2026-12-14', 9, 15)

    # a repeating one due as the switch came: fired, the next one at its clock time on the new clock
    ib2 = hm.Inbox(td / 'm2' / 'messages.json')
    ib2.add('喝水', 'phone', '', '', now0 + 60, 'daily', None, True)    # 08:31 Shanghai, every day
    zone[0] = TOR
    clock[0] = now0 + 61
    assert [m['text'] for m in ib2.fire_due(clock[0])] == ['喝水']
    nxt = ib2.pending()
    assert len(nxt) == 1 and nxt[0]['tz'] == 'America/Toronto' and wall(nxt[0]['due'], TOR) == ('2026-12-12', 8, 31), nxt
    clock[0] = now0

    # repeating reminders saved before (no zone) get this one when loaded, kept on disk; one-offs do not
    zone[0] = SH
    (td / 'm3').mkdir(mode=0o700)
    lg = dt.datetime(2026, 12, 13, 7, 0, tzinfo=SH).timestamp()
    p3 = td / 'm3' / 'messages.json'
    p3.write_text(json.dumps([
        {'id': 'a1b2c3d4e5f6', 'text': '旧的每天提醒', 'at': now0 - 100, 'source': 'phone', 'tag': 'remind', 'due': lg, 'repeat': 'daily', 'fired': False},
        {'id': 'b1b2c3d4e5f6', 'text': '旧的一次提醒', 'at': now0 - 100, 'source': 'phone', 'tag': 'remind', 'due': lg, 'fired': False}]),
        encoding='utf-8')
    os.chmod(p3, 0o600)
    hm.Inbox(p3)
    disk = {m['text']: m.get('tz') for m in json.loads(p3.read_text('utf-8'))}
    assert disk == {'旧的每天提醒': 'Asia/Shanghai', '旧的一次提醒': None}, disk
    p3.write_text(json.dumps([{'id': 'c1b2c3d4e5f6', 'text': '坏时区', 'at': now0, 'source': 'phone', 'tag': 'remind',
                               'due': lg, 'fired': False, 'tz': '../../etc/passwd'}]), encoding='utf-8')
    assert 'tz' not in hm.Inbox(p3).items[0]

# the phone's POST: 「明天 7 点」 worked out on the device's clock (Toronto), not the phone's number
async def go():
    from aiohttp.test_utils import TestClient, TestServer
    async def fake_post(*_a, **_k):
        return 200, {'ok': True}
    ib4 = hm.Inbox(td / 'm4' / 'messages.json')
    with mock.patch.object(hm, '_local_tz', return_value=TOR), mock.patch.object(hm, '_post_json', fake_post), \
         mock.patch.object(hm, 'send_preview', None):
        client = TestClient(TestServer(hm.make_app(ib4)))
        await client.start_server()
        try:
            HI = {'Host': '127.0.0.1:8095', 'X-TS-Internal': '1'}
            wrong = time.time() + 3 * 3600
            r = await client.post('/api/home/messages', json={'text': '带作业', 'due': wrong, 'clock': '07:00', 'day': 1}, headers=HI)
            j = await r.json()
            assert r.status == 200 and j.get('ok'), j
            m = j['message']
            want = (dt.datetime.now(TOR).date() + dt.timedelta(days=1)).isoformat()
            assert m['tz'] == 'America/Toronto' and wall(m['due'], TOR) == (want, 7, 0), m
            r = await client.post('/api/home/messages', json={'text': 'x', 'due': wrong, 'clock': '7点', 'day': 1}, headers=HI)
            assert r.status == 400
            r = await client.post('/api/home/messages', json={'text': 'x', 'due': wrong, 'clock': '07:00', 'day': 400}, headers=HI)
            assert r.status == 400
            # an older page sends only its own number: whole minutes are a picked clock time
            whole = float((int(time.time()) // 60 + 90) * 60)
            r = await client.post('/api/home/messages', json={'text': '旧页面', 'due': whole}, headers=HI)
            assert (await r.json())['message'].get('tz') == 'America/Toronto'
            r = await client.post('/api/home/messages', json={'text': '几分钟后', 'due': whole + 0.25}, headers=HI)
            assert 'tz' not in (await r.json())['message']
        finally:
            await client.close()
asyncio.run(go())
print('R58_HOME_OK')
"""
        _run(self, py, script, 'R58_HOME_OK', R58_SYS_BIN=str(TZ_PY.parent), R58_HOME_PY=str(HOME_PY))

    # ---- 3. the phone page ---------------------------------------------------------------------
    def test_03_intercom_gives_the_device_zone_and_passes_the_clock(self):
        src = IC_PY.read_text('utf-8')
        self.assertNotIn('8 * 3600000', src, '手机页不再写死北京时间')
        for m in ('out["tz"] = tz_now', '_MSG_RELAY_CACHE.get("tz") == tz_now', 'body["clock"] = data["clock"]',
                  'payload.clock = ', 'id="msgTzHint"', 'function devWallMs(', '按屏幕那边的时间'):
            self.assertIn(m, src)
        tree = ast.parse(src)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_dev_tz_info')
        tor = ZoneInfo('America/Toronto')
        stub = types.SimpleNamespace(get_local_tz=lambda: tor, tz_key=lambda z: z.key)
        ns = {'_ts_tz': stub}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(IC_PY), 'exec'), ns)
        want = int(dt.datetime.now(tor).utcoffset().total_seconds() // 60)
        self.assertEqual(ns['_dev_tz_info'](), {'name': 'America/Toronto', 'offset': want})
        ns['_ts_tz'] = None
        own = int(dt.datetime.now().astimezone().utcoffset().total_seconds() // 60)
        self.assertEqual(ns['_dev_tz_info'](), {'name': '', 'offset': own})

    def test_04_phone_page_works_on_the_device_clock(self):
        node = shutil.which('node')
        if not node and not os.path.exists(JSC):
            self.skipTest('no JavaScript shell here (node or jsc)')
        src = IC_PY.read_text('utf-8')
        page = next(n.value for n in ast.walk(ast.parse(src))
                    if isinstance(n, ast.Constant) and isinstance(n.value, str) and 'function msgDue' in n.value)
        funcs = '\n'.join(_js_func(page, f) for f in ('msgPad', 'devFmt', 'devParts', 'devWallMs', 'msgDayOff', 'msgRepeatPick',
                                                       'msgDue', 'msgTime', 'syncMsgTzHint'))
        harness = r"""
var devTz = { name: 'America/Toronto', offset: -300 }, devFmtName = null, devFmtObj = null;
var els = { msgWhen: { classList: { contains: function () { return true; } } }, msgClock: { value: '07:00' },
            msgDay: { value: '1' }, msgRepeat: { value: '' }, msgTzHint: { textContent: '', hidden: true } };
function $(id) { return els[id]; }
function eq(a, b, what) { if (a !== b) throw new Error(what + ': ' + a + ' !== ' + b); }
""" + funcs + r"""
var U = Date.UTC;
Date.now = function () { return U(2026, 11, 12, 0, 30); };                 // 12-11 19:30 in Toronto
eq(msgDue(), U(2026, 11, 12, 12, 0) / 1000, '明天 7:00 = 多伦多 12-12 07:00');
Date.now = function () { return U(2026, 2, 8, 1, 0); };                    // 03-07 20:00 EST, the night summer time starts
eq(msgDue(), U(2026, 2, 8, 11, 0) / 1000, '夏令时那天的 7:00 是 EDT');
els.msgRepeat.value = 'daily'; els.msgClock.value = '19:00';
Date.now = function () { return U(2026, 11, 12, 0, 30); };
eq(msgDue(), U(2026, 11, 13, 0, 0) / 1000, '每天 19:00，今天已过：明天');
eq(msgTime(U(2026, 11, 12, 0, 0) / 1000), '今天 19:00', '按设备时钟的今天');
eq(msgTime(U(2026, 11, 12, 12, 0) / 1000), '12/12 07:00', '按设备时钟的日期');
devTz = { name: '', offset: 480 };                                           // no zone name: its offset
eq(msgTime(U(2026, 11, 12, 0, 0) / 1000), '今天 08:00', '只有时差也对');
devTz = { name: 'Not/AZone', offset: 60 };                                   // a name this browser does not know
eq(msgTime(U(2026, 11, 12, 0, 0) / 1000), '今天 01:00', '不认识的时区名退回时差');
print('R58_JS_OK');
"""
        with tempfile.NamedTemporaryFile('w', suffix='.js', encoding='utf-8', delete=False) as tf:
            tf.write(harness.replace("print('R58_JS_OK')", "(typeof print === 'function' ? print : console.log)('R58_JS_OK')"))
        try:
            cmd = [node, tf.name] if node else [JSC, tf.name]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        finally:
            os.unlink(tf.name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('R58_JS_OK', r.stdout, r.stdout + r.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
