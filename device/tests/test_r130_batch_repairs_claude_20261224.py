#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-24 Claude（r130）：复查 r122–r129 那批改动时修正的地方。

行情 切换太快时走势图不再空白；抢答输掉的数据源不算连接失败；亮屏先画旧图再等新价；多收到一次「显示」不多问一遍
音乐 网络电台的台标认得出来；歌曲服务器有几个地址就逐个试；网络闪一下多问一次，不直接换成别处的录音
计算器 很小的数照实写，大到存不准的整数不装成准的
服务器 刚开机就说「看服务状态」也会切过去；服务恢复后最多六秒页面就跟上
闹铃 响完放回音量时被打断，音量键和音乐不会一直等着
后台 登录过期不丢没保存的设置，自己退出才清；开机清理不碰正在传的歌；无线麦的 401 不把人踢回登录页

全部用假数据，不连网、不出声、不碰在跑的服务。
"""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path
import socket
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import test_r107_music_claude_20261222 as r107  # noqa: E402
from test_r101_photo_frame_claude_20261222 import fn, run_js  # noqa: E402
from test_r121_photo_batch_claude_20261224 import DEV, IN_REPO, load_admin  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request  # noqa: E402

PATHS = {
    'market': ('/usr/local/share/thinksmart-home/market.html', 'home/web/market.html'),
    'home': ('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html'),
    'tutor': ('/usr/local/share/thinksmart-tutor/index.html', 'tutor/web/index.html'),
    'music': ('/usr/local/share/thinksmart-qqmusic/index.html', 'qqmusic/web/index.html'),
    'monitor': ('/usr/local/share/thinksmart-monitor/index.html', 'monitor/web/index.html'),
    'admin': ('/usr/local/share/thinksmart-admin/index.html', 'admin/web/index.html'),
}


def read(key, _seen={}):
    if key not in _seen:
        live, repo = PATHS[key]
        _seen[key] = (DEV / repo if IN_REPO else Path(live)).read_text('utf-8')
    return _seen[key]


# the screens' own engine has no timers and no AbortController
BARE = """globalThis.clearTimeout ??= () => {};
globalThis.AbortController ??= class { constructor() { this.signal = { aborted: false }; } abort() { this.signal.aborted = true; } };
"""


class MarketPage(unittest.TestCase):
    def test_a_chart_that_was_called_off_is_asked_for_again(self):
        src = read('market')
        out = run_js(self, BARE + """
        const activeCtls = new Set(), pendingCharts = new Map(), asked = [], days = new Map(), feed = { turn: 1 };
        let chartCtl = null, updateCtl = null;
        const quoteOf = () => null, keep = () => {}, keepDays = (c, d) => days.set(c, d);
        const request = (path, body, ctl = new AbortController()) => { activeCtls.add(ctl); return new Promise((ok, no) => asked.push({ path, ok, no: () => no(Object.assign(Error(), { name: 'AbortError' })) })); };
        """ + '\n'.join(fn(src, n) for n in ('abortAllRequests', 'dropChart', 'requestKey', 'getChart', 'loadDays')) + """
        const quiet = job => job.catch(() => null);
        (async () => {
          const r = globalThis.out = {};
          chartCtl = new AbortController();
          const first = quiet(getChart('a', 'k', chartCtl)), facts = loadDays('a');
          r.shared = asked.length;                                    // the facts wait for the same answer
          const old = chartCtl; dropChart(); r.off = old.signal.aborted;
          chartCtl = new AbortController();
          const again = quiet(getChart('a', 'k', chartCtl));
          r.again = asked.length;
          asked[0].no(); await first; r.facts = [await facts, days.size];                 // nothing was learned about it
          r.kept = pendingCharts.size;                                // the end of the old one does not remove the new one
          asked[1].ok({ turn: 1, chart: { bars: [1] } }); r.answer = (await again).chart.bars;
          await null; r.left = pendingCharts.size;
          quiet(getChart('b', 'day')); quiet(getChart('c', 'k', chartCtl));
          dropChart(); r.small = [...pendingCharts.keys()].map(k => k.split('|')[1]);     // a small chart of the list goes on
          abortAllRequests(); r.none = pendingCharts.size;
        })();""")
        self.assertEqual(out, {'shared': 1, 'off': True, 'again': 2, 'facts': [None, 0], 'kept': 1, 'answer': [1], 'left': 0, 'small': ['b'], 'none': 0})

    def test_waking_up_draws_first_and_asks_once(self):
        src = read('market')
        self.assertIn("e.data?.ts==='marketVisible'&&shown!==!!e.data.on){shown=!shown;visibility()}", src)
        out = run_js(self, BARE + """
        const log = []; let generation = 0, chartSerial = 0, miniRun = 0, loadingChart = 0, held = false, pendingStreak = 0, picked = null, shown = false, disabled = true;
        let refreshTimer, rotationTimer, clockTimer, binTimer, feed = { items: [] }, drawn = [];
        const surface = {}, saver = false, active = () => shown, resetScroll = () => {}, uncross = () => {}, notify = () => {};
        const clock = () => log.push('clock'), graph = () => log.push('graph'), scheduleRotation = () => {}, update = () => log.push('update'), abortAllRequests = () => log.push('stop');
        """ + fn(src, 'visibility') + """
        shown = true; visibility(); shown = false; visibility();
        globalThis.out = log;""")
        self.assertEqual(out, ['clock', 'graph', 'update', 'stop'])


class Music(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = r107.load('music', 'ts_music_r130', {'QQMUSIC_CFG_DIR': tempfile.mkdtemp(prefix='r130-')})

    def test_every_checked_address_is_tried(self):
        m, asked = self.m, []

        def dial(address, *args):
            asked.append(address)
            if address[0] != '3.3.3.3':
                raise ConnectionRefusedError
            return 'socket'
        with mock.patch.object(m, '_resolve_global_ips', return_value=('1.1.1.1', '2.2.2.2', '3.3.3.3')), \
                mock.patch.object(socket, 'create_connection', dial):
            self.assertEqual(m._connect_checked(('music.test', 443), 5), 'socket')
        self.assertEqual(asked, [('1.1.1.1', 443), ('2.2.2.2', 443), ('3.3.3.3', 443)])
        with mock.patch.object(m, '_resolve_global_ips', return_value=()), mock.patch.object(socket, 'create_connection') as dial:
            with self.assertRaises(OSError):
                m._connect_checked(('inside.test', 80), 5)          # nothing public: not one attempt
            dial.assert_not_called()
        for scheme in ('http', 'https'):
            conn = m._checked_connection(scheme, 'music.test', 80, 5)
            self.assertIs(conn._create_connection, m._connect_checked)
            self.assertEqual(conn.host, 'music.test')               # the certificate is checked against the name

    def test_one_hiccup_is_asked_again(self):
        m = self.m
        for took, want in ((0.2, 2), (5.0, 1)):
            now = [100.0]

            def away(*a, **k):
                now[0] += took
                raise ConnectionResetError
            clock = types.SimpleNamespace(monotonic=lambda: now[0], time=time.time, sleep=lambda s: None)
            with self.subTest(took=took), mock.patch.object(m, '_safe_urlopen', side_effect=away) as net, \
                    mock.patch.object(m, 'time', clock), mock.patch.object(m, 'load_config', return_value={}):
                self.assertIsNone(m.resolve_qq_vkey('0039MnYb0qxYhV'))
                self.assertEqual(net.call_count, want)

    def test_emblems_of_the_stations_are_pictures(self):
        out = run_js(self, fn(read('music'), 'safeImg') + """
        globalThis.out = ['data:image/svg+xml;base64,PHN2Zz4=', 'data:image/png;base64,iVBORw0=', 'https://y.gtimg.cn/a.jpg',
          'data:text/html;base64,PHNjcmlwdD4=', 'data:image/svg+xml,<svg onload=x>', 'javascript:alert(1)', 'https://example.com/a.jpg'].map(u => !!safeImg(u));""")
        self.assertEqual(out, [True, True, True, False, False, False, False])
        service = r107.path_of('music').read_text('utf-8')
        self.assertIn('data:image/svg+xml;base64,', service)        # that is how the service sends them


class Calculator(unittest.TestCase):
    def test_small_and_very_large_numbers(self):
        for key, pad in (('home', ''), ('tutor', '  ')):
            with self.subTest(key):
                out = run_js(self, fn(read(key), 'tsSciCalcCore', pad) + """
                const C = tsSciCalcCore();
                globalThis.out = ['1.6E−19', '1E−15×3', '0.1+0.2−0.3', '√(2)²−2', '2^53', '10^15+0.5', '2^50', '9007199254740991'].map(e => C.fmt(C.evalExpr(e, true, 0)));""")
                self.assertEqual(out, ['1.6×10^−19', '3×10^−15', '0', '0', '9.007199255×10^15', '1×10^15', '1125899906842624', '9007199254740991'])


class MonitorPage(unittest.TestCase):
    def test_the_first_look_at_the_services(self):
        out = run_js(self, """
        const km = { mode: 'nezha', shown: false }, log = []; let pendingSubCmd = '', stateLoaded = false, lastData = null;
        const kmShow = on => { km.shown = on; log.push(on); }, closeModals = () => {}, openIspModal = () => {}, openFleet = () => {}, openDetail = () => {};
        """ + fn(read('monitor'), 'applySubCmd') + """
        applySubCmd('kuma'); const waits = pendingSubCmd;                    // nothing is known yet
        stateLoaded = true; km.mode = 'both'; applySubCmd(pendingSubCmd);
        const done = pendingSubCmd; km.mode = 'nezha'; applySubCmd('kuma');   // without services: nothing to show, and nothing left behind
        globalThis.out = [waits, done, pendingSubCmd, log];""")
        self.assertEqual(out, ['kuma', '', '', [True]])
        page = read('monitor')
        self.assertIn("if(km.mode==='kuma'){pendingSubCmd='';", page)
        self.assertIn('nextMs=POLL_MS*Math.pow(2,Math.min(++pollFails,2));', page)


class Client(unittest.IsolatedAsyncioTestCase):
    async def test_a_release_cut_short_leaves_nothing_waiting(self):
        # the one method, without the sound libraries the client needs
        tree = ast.parse((r107.CLIENT / 'thinksmart_client/app.py').read_text('utf-8'))
        method = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == '_release_speaker')
        bridge, mcp = mock.Mock(), mock.Mock()
        env = {'bridge': bridge, 'mcp': mcp}
        exec(compile(ast.Module([method], []), 'app.py', 'exec'), env)
        with tempfile.TemporaryDirectory() as td:
            ring = Path(td) / 'ring.json'
            for error in (OSError('wpctl'), asyncio.CancelledError(), None):
                ring.write_text('{"volume": 40}')
                bridge.reset_mock()
                mcp.set_volume = mock.AsyncMock(side_effect=error)
                me = types.SimpleNamespace(volume_lock=asyncio.Lock(), _speaker_owner='ring', held_volume=40, volume=70, _ring_state_path=lambda: ring)
                with self.subTest(error=error):
                    if error:
                        with self.assertRaises(type(error)):
                            await env['_release_speaker'](me)
                    else:
                        await env['_release_speaker'](me)
                    bridge.notify_speaker_release.assert_called_once()
                    self.assertEqual((me._speaker_owner, me.held_volume), (None, None))
                    self.assertEqual((ring.exists(), me.volume), (True, 70) if error else (False, 40))      # the next start puts the volume back


class Admin(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.adm = load_admin(self.state, 'ts_admin_r130')

    def test_edits_survive_an_expired_login(self):
        page = read('admin')
        stop, forget = fn(page, 'teardownBg'), fn(page, 'forgetEdits')
        for wipe in ('marketUI.reset()', 'cfgDirty.clear()', 'cfgState = null', 'queue.length = 0', "'kmKey'"):
            self.assertNotIn(wipe, stop)
            self.assertIn(wipe, forget)
        self.assertEqual(page.count('forgetEdits();'), 1)
        out = fn(page, 'logout')
        self.assertLess(out.index('showLogin()'), out.index('forgetEdits();'))

    def test_songs_on_their_way_are_not_swept_up(self):
        a = self.adm
        base = self.state / 'songs'
        inc = base / a.INCOMING_DIR
        inc.mkdir(parents=True)
        own = a._OWN_PARTS
        self.addCleanup(own.clear)
        for name in ('.upload-old.part', '.upload-mine.part', 'song.mp3'):
            (inc / name).write_bytes(b'x')
        own.add('.upload-mine.part')
        with mock.patch.object(a, 'root_base', side_effect=lambda k: base if k == 'local' else None), \
                mock.patch.object(a, 'root_writable', return_value=True), mock.patch.object(a.time, 'time', return_value=time.time() + 5):
            a.cleanup_partials(0)
        self.assertEqual(sorted(p.name for p in inc.iterdir()), ['.upload-mine.part', 'song.mp3'])

    def test_names_that_the_list_would_not_show(self):
        clean = self.adm.clean_song_name
        self.assertEqual([clean(n) for n in ('$dollar.mp3', '. .hidden.mp3', 'a$b.mp3', 'end. .mp3')], ['dollar.mp3', 'hidden.mp3', 'a$b.mp3', 'end.mp3'])
        with self.assertRaises(self.adm.ApiError):
            clean('$.mp3')

    async def test_a_401_from_the_client_is_not_the_end_of_this_login(self):
        a = self.adm
        answer = [401]

        async def client(request):
            return web.json_response({'ok': False, 'error': '不行'}, status=answer[0])
        app = web.Application()
        app.router.add_get('/api/remote-mic', client)
        async with TestClient(TestServer(app)) as cli:
            me = types.SimpleNamespace(sess=cli.session)
            for answer[0], want in ((401, 400), (409, 409), (503, 400)):
                with mock.patch.object(a, 'CLIENT_API', str(cli.make_url('')).rstrip('/')), self.assertRaises(a.ApiError) as e:
                    await a.Admin.remote_mic(me, make_mocked_request('GET', '/admin/api/remote-mic'))
                self.assertEqual(e.exception.status, want)


if __name__ == '__main__':
    unittest.main()
