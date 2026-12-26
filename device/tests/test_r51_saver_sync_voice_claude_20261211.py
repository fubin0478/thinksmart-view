#!/opt/thinksmart-addons/venv/bin/python
"""屏保保持（专注计时、扫码登录、讲题伴写时不进屏保）、屏保预览、语音问闹钟和高低温，2026-12-11（Claude）。

Codex 12-10 写的 35e3fb1 装到设备几分钟后被另一次同步覆盖，12-11 装回来时补上这些测试：
1. 页面这边（真的执行 home_overlay.js 里屏保那一段）：告诉守护「先别进屏保」要等到回信才算数；失败、没人接、3.5 秒没回信
   都隔 1.5 秒再发，不会一阵乱发；客户端重启后自己补发；页面重开时，上一页留下的「保持」会放掉；中途改主意以最后一次为准。
2. 页面重开时正在预览：大时钟、翻页时钟、「纯黑」三种样式都接得上。
3. 客户端这边：写不进去要说没成功，也不能留到下一次改别的设置时突然冒出一个预览。
4. 「今天 / 明天有闹钟吗」：真的闹钟文件 → 真的接口 → 说出来的那句话，三段连起来对一遍。
5. 「今天最低多少度」：实际已经比预报更冷时，不能说出比现在还高的「最低」。

JS 引擎同 test_r46：设备上用系统 python3 的 gi JavaScriptCore，Mac 上用系统自带的 jsc；都没有就跳过 1、2。
4 要用客户端自己的 Python（/opt/thinksmart/client/current/.venv/bin/python）跑，别的 Python 会跳过。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_r46_screensaver_claude_20261210 as r46  # noqa: E402

# 和 test_r46 不同：await 的后半段要等脚本跑完才执行，所以脚本和结果分两次求值
GI_EVAL = r46.GI_EVAL.replace(
    "val = ctx.evaluate(open(sys.argv[1], encoding='utf-8').read() + '\\n__out', -1)",
    "ctx.evaluate(open(sys.argv[1], encoding='utf-8').read(), -1)\nval = ctx.evaluate('__out', -1)")


def run_js(src):
    """src 里的异步函数跑完后给 __out 赋一个 JSON 字符串。没有 JS 引擎返回 None。"""
    with tempfile.TemporaryDirectory(prefix='hold-js-') as d:
        f = pathlib.Path(d) / 'run.js'
        f.write_text(src, 'utf-8')
        for py in dict.fromkeys((sys.executable, '/usr/bin/python3')):
            if not py or not os.path.exists(py):
                continue
            r = subprocess.run([py, '-I', '-c', GI_EVAL, str(f)], capture_output=True, text=True, timeout=180)
            out = r.stdout.strip()
            if out == 'NOENGINE':
                continue
            if r.returncode != 0 or not out.startswith('{'):
                raise AssertionError((out + '\n' + r.stderr)[-3000:])
            return json.loads(out)
        if os.path.exists(r46.JSC_MAC):
            f.write_text(src + '\ndrainMicrotasks();\nprint(__out);\n', 'utf-8')
            r = subprocess.run([r46.JSC_MAC, str(f)], capture_output=True, text=True, timeout=180)
            out = r.stdout.strip()
            if r.returncode != 0 or not out.startswith('{'):
                raise AssertionError((out + '\n' + r.stderr)[-3000:])
            return json.loads(out.splitlines()[-1])
    return None


def harness():
    """test_r46 的替身，加上：自己定的回信（o.reply）、能取消的请求、页面打开时服务器已有的状态（o.status）。"""
    h = r46.HARNESS
    for a, b in (
        ("class AbortController { constructor() { this.signal = {}; } abort() {} }",
         "class AbortController { constructor() { this.signal = { on: [] }; } abort() { this.signal.on.forEach(f => f()); } }"),
        ("return Promise.resolve({ ok: true }); };",
         "if (u === '/api/screensaver' && o.swipes) { const answer = o.swipes.shift();\n"
         "      if (answer === 'later') return new Promise(yes => late.push(() => yes({ok:true})));\n"
         "      return Promise.resolve({ok:answer === 'ok'}); }\n"
         "    if (!o.reply || u !== '/api/screensaver/hold') return Promise.resolve({ ok: true });\n"
         "    sentAt.push(T - T0); const want = o.reply.length > 1 ? o.reply.shift() : o.reply[0];\n"
         "    if (want === 'none') return new Promise((_, no) => q.signal.on.push(() => no(new Error('aborted'))));\n"
         "    if (want === 'down') return Promise.reject(new Error('connection refused'));\n"
         "    if (want === 'later') return new Promise(yes => late.push(() => yes({ ok: true })));\n"
         "    return Promise.resolve({ ok: want === 'ok' }); };\n  const sentAt = [], late = [];"),
        ("{ status: { screen_phase: 'awake',", "{ status: Object.assign({ screen_phase: 'awake',"),
        ("night_skip: true }, o.cfg) }, alarms:", "night_skip: true }, o.cfg) }, o.status), alarms:"),
        ("layer, els, look,", "holds: () => posts.filter(p => p[0] === '/api/screensaver/hold').map(p => p[1].hold), sentAt, late,\n    layer, els, look,"),
    ):
        assert h.count(a) == 1, a
        h = h.replace(a, b)
    return h


SCENES = r"""
const tick = async () => { for (let i = 0; i < 20; i++) await 0; };           // 让 await 的后半段跑完
const go = async (s, ms, step = 100) => { for (let t = 0; t < ms; t += step) { s.run(step); await tick(); } };
const focus = (s, on) => s.window.__tsSaverHold({ focus: on });
var __out = '';
(async () => {
  const out = {};
  {
    const s = make({cfg:{scheduled:false}});
    s.window.__tsSaverHold({photo:true}); await tick();
    s.window.__tsSaverHold({photo:true}); await tick();
    s.window.__tsSaverHold({photo:false}); await tick();
    out.photo = s.posts.map(p => p[1]);
  }
  { // 正常：开始、结束各一次，中间别的事不重复发
    const s = make({ reply: ['ok'] }); focus(s, true); await tick(); s.phase('awake', 'ui'); s.data(); await go(s, 5000);
    const r = out.once = [s.holds()]; focus(s, false); await go(s, 5000); r.push(s.holds());
    s.set({ sub: { saverHold: true } }); s.window.__tsSyncScreensaver(); await tick(); r.push(s.holds());
  }
  { // 失败两次再成功：隔 1.5 秒，成功后不再发
    const s = make({ reply: ['bad', 'bad', 'ok'] }); focus(s, true); await tick();
    for (let i = 0; i < 30; i++) { s.window.__tsSyncScreensaver(); s.data(); }   // 页面这时候一直在刷新，也不能多发
    await go(s, 12000); out.retry = { holds: s.holds(), at: s.sentAt.slice() };
  }
  { // 客户端没开：一直隔 1.5 秒试，不越积越多；起来以后一次就够
    const o = { reply: ['down'] }, s = make(o); focus(s, true); await go(s, 30000);
    const r = out.down = { n: s.sentAt.length, gap: Math.min(...s.sentAt.slice(1).map((t, i) => t - s.sentAt[i])) };
    o.reply[0] = 'ok'; await go(s, 3000); const n = s.sentAt.length; await go(s, 20000); r.more = s.sentAt.length - n; r.last = s.holds().pop();
  }
  { // 3.5 秒没回信就当没收到
    const s = make({ reply: ['none', 'ok'] }); focus(s, true); await go(s, 3400); const a = s.holds().length;
    await go(s, 3000); out.silent = { before: a, holds: s.holds(), at: s.sentAt.slice() };
  }
  { // 等回信时改主意：以最后一次为准
    const s = make({ reply: ['later', 'ok'] }); focus(s, true); await tick(); focus(s, false); await tick();
    const a = s.holds(); s.late[0](); await go(s, 3000); out.change = [a, s.holds()];
  }
  { // 等重试时改主意：照样把「放开」送到（上一封可能其实已经生效）
    const s = make({ reply: ['bad', 'ok'] }); focus(s, true); await tick(); focus(s, false); await go(s, 5000); out.change2 = s.holds();
  }
  { // 客户端重启：快照说没有在保持，补发一次；快照说在保持，不用发
    const s = make({ reply: ['ok'] }); focus(s, true); await tick();
    s.window.__tsUi.status.screen_hold = true; s.phase('awake', 'snapshot'); await tick(); const a = s.holds();
    s.window.__tsUi.status.screen_hold = false; s.phase('awake', 'snapshot'); await tick(); out.restart = [a, s.holds()];
  }
  { // 页面重开：上一页留下的保持要放掉，不然屏幕再也不熄；没有留下就不发
    const s = make({ reply: ['ok'], status: { screen_hold: true } }); await tick();
    const t = make({ reply: ['ok'], status: { screen_hold: false } }); await tick(); out.reload = [s.holds(), t.holds()];
  }
  { // 页面重开时正在预览 / 正常屏保 / 黑屏
    const st = (phase, style, preview, cfg) => { const s = make({ cfg, status: { screen_phase: phase, screen_preview: preview, screen_style: style } }); return s.look(); };
    out.start = {
      previewClassic: st('saver', 'classic', true, { style: 'flip' }),
      previewBlack: st('blank', 'black', true, { style: 'flip', enabled: false }),
      normal: st('saver', 'classic', false, { style: 'flip' }),
      blank: st('blank', 'flip', false, { style: 'flip' }),
      off: st('blank', 'flip', false, { style: 'flip', enabled: false }),
      awake: st('awake', 'flip', false, { style: 'flip' }),
    };
  }
  {
    const right = s => { s.down(200,300); s.move(300,300); s.up(330,300); };
    const saved = s => s.posts.filter(r => r[0] === '/api/screensaver').map(r => r[1].style);
    const a = make({ swipes:['error'] }); a.phase('saver');
    right(a); await tick();
    out.failed = [a.look().style, a.look().shown, a.els.tsSvPill.textContent];
    const b = make({ swipes:['later','ok'] }); b.phase('saver');
    right(b); right(b); right(b);
    out.pending = [saved(b), b.look().style];
    b.late.shift()(); await tick();
    out.settled = [saved(b), b.look().style];
    const c = make({ swipes:['later','error'] }); c.phase('saver');
    right(c); right(c); c.late.shift()(); await tick();
    out.rollback = c.look().style;
    const d = make({ swipes:['error'] }); d.phase('saver');
    right(d); d.phase('blank'); await tick();
    out.late = d.look().shown && !d.look().dim;
    const e = make({ swipes:['ok','ok','ok','ok','ok'] }); e.phase('saver');
    for (let i = 0; i < 4; ++i) { right(e); await tick(); }
    e.down(330,300); e.up(200,300); await tick();
    out.separate = [saved(e), e.posts.filter(p => p[0] === '/api/screensaver/keep').length];
  }
  __out = JSON.stringify(out);
})().catch(e => { __out = 'JSERROR ' + e + '\n' + (e && e.stack); });
"""


class HoldPage(unittest.TestCase):
    """1、2：真的执行屏保脚本。"""

    @classmethod
    def setUpClass(cls):
        txt = r46.read('overlay')
        src = harness().replace('/*HELPERS*/', r46.notice_helpers(txt)).replace('/*BLOCK*/', r46.saver_block(txt)) + SCENES
        cls.r = run_js(src)
        if cls.r is None:
            raise unittest.SkipTest('这台机器没有 JavaScriptCore')

    def test_01_once_each(self):
        self.assertEqual(self.r['once'], [[True], [True, False], [True, False, True]])

    def test_swipes_keep_the_last_choice_and_rollback_failed_saves(self):
        self.assertEqual(self.r['failed'][:2], ['classic', True])
        self.assertIn('未保存', self.r['failed'][2])
        self.assertEqual(self.r['pending'], [['flip'], 'black'])
        self.assertEqual(self.r['settled'], [['flip', 'black'], 'black'])
        self.assertEqual(self.r['rollback'], 'flip')
        self.assertFalse(self.r['late'])
        self.assertEqual(self.r['separate'], [['flip', 'photo', 'black', 'classic', 'black'], 5])

    def test_photo_only_pauses_the_saver(self):
        self.assertEqual(self.r['photo'], [{'hold': False, 'why': 'photo'}, {'hold': False}])

    def test_02_failures_are_repeated_calmly(self):
        self.assertEqual(self.r['retry'], {'holds': [True, True, True], 'at': [0, 1500, 3000]})
        d = self.r['down']
        self.assertTrue(18 <= d['n'] <= 21, d)            # 30 秒 ÷ 1.5 秒
        self.assertGreaterEqual(d['gap'], 1500)
        self.assertEqual((d['more'], d['last']), (0, True))

    def test_03_no_answer_counts_as_a_failure(self):
        s = self.r['silent']
        self.assertEqual((s['before'], s['holds']), (1, [True, True]))
        self.assertTrue(4900 <= s['at'][1] <= 5200, s)      # 3.5 秒放弃 + 1.5 秒

    def test_04_last_wish_wins(self):
        self.assertEqual(self.r['change'], [[True], [True, False]])
        self.assertEqual(self.r['change2'], [True, False])

    def test_05_restart_and_reload(self):
        self.assertEqual(self.r['restart'], [[True], [True, True]])
        self.assertEqual(self.r['reload'], [[False], []])

    def test_06_page_opened_during_a_preview(self):
        s = self.r['start']
        self.assertEqual({k: (v['shown'], v['dim'], v['style']) for k, v in s.items() if v['shown']}, {
            'previewClassic': (True, False, 'classic'), 'previewBlack': (True, True, 'black'),
            'normal': (True, False, 'flip'), 'blank': (True, True, 'flip')})
        self.assertEqual((s['off']['shown'], s['off']['guard'], s['awake']['shown'], s['awake']['guard']), (False, True, False, False))


class HintFile(unittest.TestCase):
    """3：真的 device.Screen，提示文件写不进去的时候。"""

    def setUp(self):
        sys.path.insert(0, str(r46.path_of('client')))
        try:
            import thinksmart_client.device as dev
        except ImportError as e:
            self.skipTest(f'client deps unavailable here ({e})')
        self.dev = dev
        d = tempfile.TemporaryDirectory(prefix='hint-')
        self.addCleanup(d.cleanup)
        p = mock.patch.object(dev, 'HINT_PATH', pathlib.Path(d.name) / 'thinksmart-screen.json')
        p.start()
        self.addCleanup(p.stop)
        self.s = dev.Screen()

    def hint(self):
        return json.loads(self.dev.HINT_PATH.read_text('utf-8'))

    def test_01_a_failed_preview_does_not_start_later(self):
        s = self.s
        self.assertTrue(s.preview_screensaver('classic'))
        seq = self.hint()['saver_preview_seq']
        with mock.patch.object(pathlib.Path, 'replace', side_effect=OSError('disk full')), self.assertLogs(self.dev.log, 'WARNING'):
            self.assertIs(s.preview_screensaver('black'), False)
        s.brightness(40)
        h = self.hint()
        self.assertEqual((h['brightness'], h['saver_preview_seq'], h['saver_preview_style']), (40, seq, 'classic'))
        self.assertTrue(s.preview_screensaver('black'))
        h = self.hint()
        self.assertGreater(h['saver_preview_seq'], seq)
        self.assertEqual(h['saver_preview_style'], 'black')
        self.assertEqual([p.name for p in self.dev.HINT_PATH.parent.iterdir()], ['thinksmart-screen.json'])   # 没有留下半个文件

    def test_a_failed_one_shot_cannot_fire_during_a_passive_update(self):
        s = self.s
        s.poke()
        before = self.hint()
        with mock.patch.object(pathlib.Path, 'replace', side_effect=OSError('disk full')), self.assertLogs(self.dev.log, 'WARNING'):
            s.blank_now()
            s.poke()
            s.keep_screensaver()
        s.brightness(52)
        hint = self.hint()
        self.assertNotIn('blank_seq', hint)
        self.assertNotIn('saver_keep_seq', hint)
        self.assertEqual(hint['seq'], before['seq'])

    def test_release_failure_retries_only_the_current_hold_state(self):
        s = self.s
        for start, stop in ((s.hold, s.release), (lambda: s.alarm(True), lambda: s.alarm(False)),
                            (s.hold, s.blank_now)):
            start()
            old = self.hint()
            self.assertTrue(old['client_hold'])
            loop = mock.Mock()
            with mock.patch.object(asyncio, 'get_running_loop', return_value=loop), \
                    mock.patch.object(pathlib.Path, 'replace', side_effect=OSError('tmpfs busy')), \
                    self.assertLogs(self.dev.log, 'WARNING'):
                stop()
            self.assertTrue(s.sync_pending)
            loop.call_later.assert_called_once()
            loop.call_later.call_args.args[1]()
            current = self.hint()
            self.assertFalse(s.sync_pending)
            self.assertFalse(current['client_hold'])
            self.assertEqual(current['seq'], old['seq'])
            self.assertNotIn('blank_seq', current)

    def test_actions_are_ordered_across_clock_changes_and_restart(self):
        with mock.patch.object(self.dev.time, 'time_ns', side_effect=[100, 100, 33, 22]):
            self.s.blank_now()
            a = self.hint()['blank_seq']
            self.s.poke('page')
            b = self.hint()['seq']
            fresh = self.dev.Screen()
            fresh.preview_screensaver('classic')
            c = self.hint()['saver_preview_seq']
            fresh.blank_now()
            d = self.hint()['blank_seq']
        self.assertTrue(a < b < c < d, (a, b, c, d))
        fresh.brightness(80)
        self.assertEqual((self.hint()['seq'], self.hint()['blank_seq'], self.hint()['saver_preview_seq']), (b, d, c))

    def test_02_a_failed_hold_can_be_sent_again(self):
        s = self.s
        with mock.patch.object(pathlib.Path, 'replace', side_effect=OSError('disk full')), self.assertLogs(self.dev.log, 'WARNING'):
            self.assertIs(s.set_ui_hold(True), False)
        self.assertIs(s.ui_hold, False)
        self.assertIs(s.set_ui_hold(True), True)
        self.assertIs(self.hint()['ui_hold'], True)
        self.assertIs(s.set_ui_hold(True), True)
        self.assertIs(s.set_ui_hold(False), True)
        self.assertIs(self.hint()['ui_hold'], False)


HUB = (r46.DEV / 'xiaozhi-hub/main/xiaozhi-server' if r46.IN_REPO
       else pathlib.Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server'))
CN = dt.timezone(dt.timedelta(hours=8))


def fast_time():
    if str(HUB) not in sys.path:
        sys.path.insert(0, str(HUB))
    from core.agent import fast_time as ft
    return ft


def ask(text, now, replies):
    """问一句，接口的回答由 replies（网址 → JSON）给；返回 (分类, 说出来的话)。"""
    ft = fast_time()

    async def fetch(url, timeout=0.6):
        return replies.get(url)
    with mock.patch.object(ft, '_fetch_json', side_effect=fetch), mock.patch.object(ft.time, 'time', return_value=now.timestamp()):
        kind = ft.classify(text, now=now)
        return kind, asyncio.run(ft.resolve_reply(kind, now=now))


class AlarmsByDay(unittest.TestCase):
    """4：真的 Alarms + 真的网页服务 + 语音那句话。"""

    def setUp(self):
        sys.path.insert(0, str(r46.path_of('client')))
        try:
            from aiohttp.test_utils import TestClient, TestServer
            from thinksmart_client import alarms, web
        except ImportError as e:
            self.skipTest(f'client deps unavailable here ({e})')
        self.TestClient, self.TestServer, self.alarms, self.web = TestClient, TestServer, alarms, web

    def get(self, store, clock_ok=True, days=('all', 'today', 'tomorrow')):
        """三个日期各取一次：{网址: JSON}，状态码另外给。"""
        async def run():
            client = mock.MagicMock()
            client.muse_voice = None  # no active call to shut down in this fixture
            client.cfg = {'port': 8090}
            client.alarms, client.clock_ok = store, clock_ok
            app = self.web.make_app(client, display_ctl=types.SimpleNamespace(snapshot=lambda: {}, close=lambda: asyncio.sleep(0)))
            out, codes = {}, {}
            async with self.TestClient(self.TestServer(app)) as c:
                for d in days:
                    r = await c.get('/api/alarms', params={'day': d})
                    codes[d], out[f'http://127.0.0.1:8090/api/alarms?day={d}'] = r.status, await r.json()
            return codes, out
        return asyncio.run(run())

    def test_01_what_is_said(self):
        now = dt.datetime(2026, 12, 31, 6, 0, tzinfo=CN)                 # 周四；第二天元旦放假
        with tempfile.TemporaryDirectory(prefix='alarms-') as d:
            store = self.alarms.Alarms(d, clock=lambda: now.timestamp())
            store.create('alarm', '上班', repeat='workdays', time='07:00')
            store.create('alarm', '', repeat='daily', time='21:30')
            store.create('reminder', '吃药', repeat='daily', time='08:00')
            store.create('timer', '煮鸡蛋', minutes=5)
            codes, got = self.get(store)
            self.assertEqual(codes, {'all': 200, 'today': 200, 'tomorrow': 200})
            self.assertEqual(ask('今天有闹钟吗', now, got), ('alarm_today', '今天有2个待响的闹钟，最近一个是今天早上7点整，内容是上班'))
            self.assertEqual(ask('明天有没有闹钟', now, got), ('alarm_tomorrow', '明天有1个待响的闹钟，最近一个是明天晚上9点30分'))
            self.assertEqual(ask('我设了几个闹钟', now, got), ('next_alarm', '当前设置了2个闹钟，最近一个是今天早上7点整，内容是上班'))

    def test_02_nothing_certain_goes_to_the_model(self):
        now = dt.datetime(2026, 12, 31, 6, 0, tzinfo=CN)
        with tempfile.TemporaryDirectory(prefix='alarms-') as d:
            store = self.alarms.Alarms(d, clock=lambda: now.timestamp())
            self.assertEqual(ask('明天有闹钟吗', now, self.get(store)[1])[1], '明天没有待响的闹钟')
            codes, got = self.get(store, clock_ok=False)                     # 刚开机，时间还没对上
            self.assertEqual((codes['today'], ask('今天有闹钟吗', now, got)[1]), (200, None))
            with mock.patch.object(store, '_unreadable', True):
                codes, got = self.get(store)
            self.assertEqual((codes['today'], ask('今天有闹钟吗', now, got)[1]), (503, None))
            self.assertEqual(self.get(store, days=('后天',))[0], {'后天': 400})


class DayRange(unittest.TestCase):
    """5：高低温。"""
    URL = 'http://127.0.0.1:8095/api/home/weather'

    def said(self, text, temp, lo='-15', hi='-6'):
        now = dt.datetime(2026, 12, 11, 7, 2, tzinfo=CN)
        return ask(text, now, {self.URL: {'ok': True, 'city': '本地', 'updated': now.timestamp() - 60, 'now': {'temp': temp},
                                          'daily': [{'date': '2026-12-11', 'min': lo, 'max': hi}]}})[1]

    def test_01_now_can_be_outside_the_forecast(self):
        self.assertEqual(self.said('今天最低多少度', '-16'), '本地今天最低气温零下16度')
        self.assertEqual(self.said('今天最高气温多少度', '-16'), '本地今天最高气温零下6度')
        self.assertEqual(self.said('今天最高气温多少度', '2'), '本地今天最高气温2度')
        self.assertEqual(self.said('外面现在多少度', '-16'), '本地现在零下16度，今天零下16度到零下6度')
        self.assertEqual(self.said('今天最低多少度', '-9'), '本地今天最低气温零下15度')

    def test_02_missing_numbers(self):
        self.assertEqual(self.said('今天最低多少度', None), '本地今天最低气温零下15度')
        self.assertIsNone(self.said('今天最低多少度', '-16', lo=None))     # 没有预报就不拿现在的气温充数
        self.assertIsNone(self.said('今天最低多少度', '-16', lo='nan'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
