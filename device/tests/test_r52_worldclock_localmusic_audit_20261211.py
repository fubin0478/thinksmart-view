#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-11 r52 深度审核回归测试：世界时钟 & 本地音乐修复与优化验证。

纯隔离运行（使用临时目录和 mock），不修改真实设备配置与曲库。
"""
import ast
import asyncio
import datetime as dt
import importlib.util
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

if os.path.isdir('/opt/thinksmart-addons/vendor'):
    sys.path.insert(0, '/opt/thinksmart-addons/vendor')
if '/usr/local/bin' not in sys.path:
    sys.path.insert(0, '/usr/local/bin')

import thinksmart_plugins
from aiohttp.test_utils import AioHTTPTestCase

HOME_PY = pathlib.Path('/usr/local/bin/thinksmart-home.py')
HOME_HTML = pathlib.Path('/usr/local/share/thinksmart-home/index.html')
STUDY_JS = pathlib.Path('/usr/local/share/thinksmart-home/study_tools.js')
STUDY_CSS = pathlib.Path('/usr/local/share/thinksmart-home/study_tools.css')
QQ_PY = pathlib.Path('/usr/local/bin/thinksmart-qqmusic.py')
QQ_HTML = pathlib.Path('/usr/local/share/thinksmart-qqmusic/index.html')
ADMIN_PY = pathlib.Path('/usr/local/bin/thinksmart-admin.py')


def _load_mod_clean(name: str, path: pathlib.Path, strip_names=()):
    src = path.read_text('utf-8')
    if strip_names:
        tree = ast.parse(src)
        tree.body = [
            n for n in tree.body
            if not (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in strip_names for t in n.targets))
            and not (isinstance(n, ast.If) and isinstance(n.test, ast.Compare) and getattr(n.test.left, 'id', '') == '__name__')
        ]
        mod = types.ModuleType(name)
        mod.__file__ = str(path)
        exec(compile(tree, str(path), 'exec'), mod.__dict__)
        return mod
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


GI_EVAL = """
import sys
try:
    import gi
    for v in ('4.1', '4.0', '6.0'):
        try:
            gi.require_version('JavaScriptCore', v)
            break
        except ValueError:
            pass
    from gi.repository import JavaScriptCore
except Exception:
    sys.stdout.write('NOENGINE')
    sys.exit(0)
ctx = JavaScriptCore.Context()
val = ctx.evaluate(open(sys.argv[1], encoding='utf-8').read() + '\\n__out', -1)
exc = ctx.get_exception()
sys.stdout.write('JSERROR ' + exc.get_message() if exc else val.to_string())
"""


def _run_wc_js(body: str):
    js = STUDY_JS.read_text('utf-8')
    i, j = js.index('  const WC_CITIES = ['), js.index('  function wcLearnCityWords() {')
    stub = r"""
var R = { fails: [], n: 0 };
function check(ok, msg) { R.n++; if (!ok) R.fails.push(String(msg)); }
var RealDate = Date, NOW = Date.UTC(2026, 5, 21, 12, 0, 0);
Date = class extends RealDate { constructor(...a) { if (a.length) super(...a); else super(NOW); } static now() { return NOW; } };
var sunTimes = null, ICO_SUN = 'sun', ICO_TWI = 'twi', ICO_MOON = 'moon';
var esc = s => String(s), wIcon = c => 'icon' + c, $ = () => null;
var pluginOn = () => true;
var stTool = { wcCities: [], wcHour12: false, wcView: 'clocks', wcManage: false, wcAt: 0, wcAtSet: 0, wcWx: {}, wcWxAt: 0 };
var apiGetCached = async () => ({ ok: true, on: true, items: {} });
var updateWcTimes = () => {};
"""
    src = stub + js[i:j] + '\n' + body + '\nvar __out = JSON.stringify(R);\n'
    env = {**os.environ, 'TZ': 'Asia/Shanghai'}
    with tempfile.TemporaryDirectory(prefix='wc-r52-') as d:
        f = pathlib.Path(d) / 'run.js'
        f.write_text(src, 'utf-8')
        for py in dict.fromkeys((sys.executable, '/usr/bin/python3')):
            if py and os.path.exists(py):
                r = subprocess.run([py, '-I', '-c', GI_EVAL, str(f)], capture_output=True, text=True, env=env, timeout=10)
                if r.stdout != 'NOENGINE':
                    if r.stdout.startswith('JSERROR '):
                        raise AssertionError(r.stdout)
                    return json.loads(r.stdout)
    return None


class WorldClockR52Tests(unittest.TestCase):
    def test_01_js_high_lat_band_and_weather_throttle(self):
        res = _run_wc_js(r"""
// 1. High-latitude white night (twi >= 720, half < 720) -> no false dark night band
const whiteNight = wcBandCss([{ noon: 780, half: 620, twi: 750 }]);
check(!whiteNight.includes('--wc-night'), '白夜不应画黑夜段: ' + whiteNight);
check(whiteNight.includes('--wc-twi') && whiteNight.includes('--wc-day'), '白夜保留暮光与白天');

// 2. Polar day
check(wcBandCss([{ noon: 720, half: 720, twi: 720 }]) === 'var(--wc-day)', '极昼整条白天');

// 3. Multi-day sequence monotonic stops
const multi = wcBandCss([-1, 0, 1].map(k => ({ noon: 780 + k * 1440, half: 620, twi: 750 })));
const pcts = [...multi.matchAll(/(-?\d+(?:\.\d+)?)%/g)].map(m => Number(m[1]));
check(pcts.length >= 4 && pcts.every((v, idx) => idx === 0 || v >= pcts[idx - 1]), '渐变停靠点应单调递增: ' + multi);
""")
        if res is not None:
            self.assertEqual(res['fails'], [], res['fails'])
            self.assertGreaterEqual(res['n'], 4)

        js_src = STUDY_JS.read_text('utf-8')
        self.assertIn('window.syncWorldClockTheme = () => {', js_src)
        self.assertIn("if (stTool.wcView !== 'add') {", js_src)
        self.assertIn("tlGetEtags.delete('/api/home/worldclock/weather');", js_src)
        self.assertIn('let wcManageBusy = false;', js_src)
        self.assertIn('const sx = W / cv.clientWidth', js_src)

        home_html = HOME_HTML.read_text('utf-8')
        self.assertIn("if (typeof window.syncWorldClockTheme === 'function') window.syncWorldClockTheme();", home_html)

    def test_02_css_constraints_and_layout_fixes(self):
        css = STUDY_CSS.read_text('utf-8')
        self.assertIn('.wc-diff { grid-area: diff; justify-self: end; min-width: 0; max-width: 100%; overflow: hidden; text-overflow: ellipsis;', css)
        self.assertIn('.wc-wx { grid-area: wx; align-self: center; justify-self: end; display: grid; grid-template-columns: auto auto; grid-template-areas: "i t" "l l"; align-items: center; justify-content: end; justify-items: end; column-gap: 4px; max-width: 116px;', css)
        self.assertIn('.rows .wc-name { max-width: 200px; } .rows .wc-country { display: none; }', css)
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [])
        sizes = [int(x) for x in re.findall(r'font-size:\s*(\d+)px', css)]
        self.assertGreaterEqual(min(sizes), 15)


class WorldClockServerR52Tests(AioHTTPTestCase):
    HDR = {'Host': '127.0.0.1:8095'}

    def _forget_plugins(self):
        thinksmart_plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})

    async def get_application(self):
        self._td = tempfile.TemporaryDirectory()
        tmp = self.tmp = pathlib.Path(self._td.name)
        self._old_plg = os.environ.get('THINKSMART_PLUGINS_FILE')
        plg = tmp / 'plugins.json'
        plg.write_text(json.dumps({'worldclock': True, 'weather': True}), 'utf-8')
        os.environ['THINKSMART_PLUGINS_FILE'] = str(plg)
        self._forget_plugins()
        self.home = _load_mod_clean('ts_home_r52', HOME_PY)
        self.home.STATE = tmp
        self.home.MSG_PATH = tmp / 'messages.json'
        self.home.CONFIG_PATH = tmp / 'home.json'
        self.home.CONFIG_PATH.write_text(json.dumps({'city': '呼和浩特'}), 'utf-8')
        self.weather_inst = None
        self.pulls = []
        case = self
        orig_wx_init = self.home.Weather.__init__

        def _wrap_wx_init(w_self, *a, **kw):
            orig_wx_init(w_self, *a, **kw)
            case.weather_inst = w_self

        async def _fake_get_cls(_w_self, _sess, host, _key, path, params=None):
            return await case._fake_wx_get(_sess, host, _key, path, params)

        self.home.Weather.__init__ = _wrap_wx_init
        self.home.Weather._get = _fake_get_cls
        return self.home.make_app(
            self.home.Inbox(tmp / 'messages.json'),
            self.home.CountdownStore(tmp / 'countdowns.json'),
        )

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self._forget_plugins()
        if self._old_plg is None:
            os.environ.pop('THINKSMART_PLUGINS_FILE', None)
        else:
            os.environ['THINKSMART_PLUGINS_FILE'] = self._old_plg
        self._td.cleanup()

    async def _fake_wx_get(self, _sess, host, _key, path, params=None):
        self.pulls.append((host, path, params))
        return {}

    async def test_01_wc_wx_pull_skips_when_host_missing(self):
        with mock.patch.object(self.home, 'weather_credentials', return_value=('', 'k')):
            r = await self.client.get('/api/home/worldclock/weather', headers=self.HDR)
            self.assertEqual(r.status, 200)
            self.assertEqual(self.pulls, [])

    async def test_02_wc_wx_home_uses_hourly_at_and_cached_fallback(self):
        base_hour = (int(dt.datetime.now().timestamp()) // 3600) * 3600
        t_prev = base_hour - 4 * 3600
        det = {
            'ok': True,
            'city': '呼和浩特',
            'updated': int(dt.datetime.now().timestamp()),
            'hourly_at': t_prev + 120,
            'now': {'temp': -12, 'icon': '100', 'text': '晴', 'feels': -15, 'humidity': 55},
            'hourly': [
                {'time': dt.datetime.fromtimestamp(t_prev + i * 3600, self.home.LOCAL_TZ).strftime('%H:%M'), 'temp': -10 + i, 'icon': '100', 'text': '晴'}
                for i in range(6)
            ],
            'daily': [{'date': '2026-12-11', 'min': -15, 'max': -5}],
        }
        # 1) _wc_wx_home aligns against hourly_at even when updated is 4h later
        slot = self.weather_inst._slot('呼和浩特')
        slot['data'] = det

        stop_ev = asyncio.Event()

        async def _slow_home(_sess, force=False, city=None):
            await stop_ev.wait()
            return det, 1

        orig_get_det = self.weather_inst.get_detail_with_seq
        self.weather_inst.get_detail_with_seq = _slow_home
        try:
            with mock.patch.object(self.home, 'weather_credentials', return_value=('', '')):
                # Wait up to 7s -> will timeout and use cached slot data; patch asyncio.wait timeout to 0.05s for fast test
                orig_wait = self.home.asyncio.wait

                async def _fast_wait(fs, timeout=None):
                    return await orig_wait(fs, timeout=0.05)

                with mock.patch.object(self.home.asyncio, 'wait', side_effect=_fast_wait):
                    r = await self.client.get('/api/home/worldclock/weather', headers=self.HDR)
                j = await r.json()
                home_item = j['items'].get(self.home.LOCAL_TZ.key)
                self.assertIsNotNone(home_item)
                self.assertEqual(home_item['now']['temp'], -12)
                self.assertTrue(home_item.get('hours'), '应使用 hourly_at 还原逐小时预报')
                self.assertEqual(home_item['hours'][0][0], base_hour)
                for delta in (-7201, 601):
                    det['updated'] = int(dt.datetime.now().timestamp()) + delta
                    with mock.patch.object(self.home.asyncio, 'wait', side_effect=_fast_wait):
                        r = await self.client.get('/api/home/worldclock/weather', headers=self.HDR)
                    item = (await r.json())['items'][self.home.LOCAL_TZ.key]
                    self.assertNotIn('now', item)
                    self.assertEqual(item['hours'], home_item['hours'])
        finally:
            stop_ev.set()
            await asyncio.sleep(0)
            self.weather_inst.get_detail_with_seq = orig_get_det


class LocalMusicR52Tests(AioHTTPTestCase):
    HDR = {'Host': '127.0.0.1:8091'}

    async def get_application(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._td.name)
        self.local_dir = self.tmp / 'Music'
        self.usb_dir = self.tmp / 'usb'
        self.local_dir.mkdir()
        self.usb_dir.mkdir()
        os.environ['QQMUSIC_CFG_DIR'] = str(self.tmp / 'cfg')
        self.qq = _load_mod_clean('ts_qq_r52', QQ_PY, strip_names=('engine',))
        self.orig_local_dirs = list(self.qq.LOCAL_DIRS)
        self.orig_usb_dir = self.qq.USB_MNT_DIR
        self.qq.USB_MNT_DIR = self.usb_dir
        self.qq.LOCAL_DIRS = [self.usb_dir, self.local_dir]

        # Sample tracks, cover, lrc
        (self.local_dir / '01_one.mp3').write_bytes(b'ID3\x03\x00\x00\x00\x00\x00\x00')
        (self.local_dir / '周杰伦 - 晴天.mp3').write_bytes(b'ID3\x03\x00\x00\x00\x00\x00\x00')
        (self.local_dir / '周杰伦 - 晴天.lrc').write_text('[00:01.00]故事的小黄花\n[00:05.00]从出生那年就飘着\n', 'utf-8')
        sub = self.local_dir / '儿歌'
        sub.mkdir()
        (sub / '两只老虎.mp3').write_bytes(b'ID3\x03\x00\x00\x00\x00\x00\x00')
        (sub / 'cover.png').write_bytes(
            b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde'
            b'\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82'
        )
        (self.usb_dir / 'U盘金曲.flac').write_bytes(b'fLaC')

        self.eng = self.qq.QQMusicEngine.__new__(self.qq.QQMusicEngine)
        self.eng._lock = threading.RLock()
        self.eng.queue = []
        self.eng.index = 0
        self.eng.playing = False
        self.eng.paused = False
        self.eng.ducked = False
        self.eng.alarm_ringing = False
        self.eng.boot_id = 1
        self.eng.open_ui_seq = 0
        self.eng._open_ui_mono = 0.0
        self.eng.queue_seq = 1
        self.eng._cached_q_seq = 0
        self.eng._cached_queue_pub = []
        self.eng.lyrics_seq = 1
        self.eng.lyrics = []
        self.eng.elapsed_base = 0.0
        self.eng.play_started_mono = 0.0
        self.eng.volume = 50
        self.eng.play_mode = 'loop'
        self.eng.ambient_preset = None
        self.eng.ambient_layer = None
        self.eng.sleep_mode = None
        self.eng.sleep_session = None
        self.eng._preview = None
        self.eng.study_duck_until = 0.0
        self.eng._ambient_public_locked = lambda: None
        self.eng._sleep_public_locked = lambda: None
        self.eng._sleep_session_public_locked = lambda: None
        self.eng._preview_public_locked = lambda: None
        self.eng._reload_config_if_changed_locked = lambda: None
        self.eng._reload_session_if_changed_locked = lambda: None
        self.eng.save_session = lambda *a, **k: None
        self._p_eng = mock.patch.object(self.qq, 'engine', self.eng, create=True)
        self._p_usb = mock.patch.object(self.qq, '_usb_mounted', return_value=True)
        self._p_eng.start()
        self._p_usb.start()
        app = self.qq.make_app()
        app.on_startup.clear()
        app.on_cleanup.clear()
        return app

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self._p_usb.stop()
        self._p_eng.stop()
        self.qq.LOCAL_DIRS = self.orig_local_dirs
        self.qq.USB_MNT_DIR = self.orig_usb_dir
        os.environ.pop('QQMUSIC_CFG_DIR', None)
        self._td.cleanup()

    async def test_01_search_local_metadata_covers_and_sig(self):
        tracks = self.qq.search_local('', 500)
        by_url = {pathlib.Path(t['url']).name: t for t in tracks}
        self.assertEqual(by_url['01_one.mp3']['title'], '01_one')
        self.assertEqual(by_url['01_one.mp3']['artist'], '本地音乐')
        self.assertEqual(by_url['01_one.mp3']['album'], '本地音乐')
        self.assertEqual(by_url['周杰伦 - 晴天.mp3']['title'], '晴天')
        self.assertEqual(by_url['周杰伦 - 晴天.mp3']['artist'], '周杰伦')
        self.assertEqual(by_url['两只老虎.mp3']['album'], '儿歌')
        cov_url = by_url['两只老虎.mp3']['cover']
        self.assertRegex(cov_url, r'^/api/music/local/cover/[0-9a-f]{16}$')

        # Subfolder modification updates local_lib_sig()
        sig1 = self.qq.local_lib_sig()
        (self.local_dir / '儿歌' / '新儿歌.mp3').write_bytes(b'ID3')
        sig2 = self.qq.local_lib_sig()
        self.assertNotEqual(sig1, sig2)

        # Cover endpoint serves image and blocks bad token
        rc = await self.client.get(cov_url, headers=self.HDR)
        self.assertEqual(rc.status, 200)
        self.assertTrue((await rc.read()).startswith(b'\x89PNG'))
        rb = await self.client.get('/api/music/local/cover/not_a_valid_tok', headers=self.HDR)
        self.assertEqual(rb.status, 404)

    async def test_02_local_lyrics_and_search_api_and_refresh(self):
        lrc = self.qq._load_local_lyrics(str(self.local_dir / '周杰伦 - 晴天.mp3'))
        self.assertEqual(len(lrc), 2)
        self.assertEqual(lrc[0]['text'], '故事的小黄花')

        # refresh_local=1 bypasses _LOCAL_ALL_CACHE
        r1 = await self.client.get('/api/music/playlists?qq=0&nas=0&refresh_local=1', headers=self.HDR)
        self.assertEqual(r1.status, 200)
        j1 = await r1.json()
        self.assertTrue(any(t['title'] == '晴天' for t in j1['usb_tracks']))

        # search source='local' and source='all'
        rs = await self.client.post('/api/music/search', headers=self.HDR, json={'query': '晴天', 'source': 'local'})
        self.assertEqual(rs.status, 200)
        js = await rs.json()
        self.assertEqual([t['title'] for t in js['tracks']], ['晴天'])

        with mock.patch.object(self.qq, 'qq_search', return_value=[]):
            ra = await self.client.post('/api/music/search', headers=self.HDR, json={'query': '晴天', 'source': 'all'})
            ja = await ra.json()
            self.assertEqual([t['title'] for t in ja['tracks']], ['晴天'])

    async def test_03_play_query_local_usb_and_fallback(self):
        played = []

        def fake_play_tracks(tr_list, idx=0, **_kw):
            played.append(tr_list)
            return {'ok': True, 'count': len(tr_list)}

        self.eng.play_tracks = fake_play_tracks
        with mock.patch.object(self.qq, 'qq_search', return_value=[]), \
             mock.patch.object(self.qq, 'qq_user_playlists', return_value=[]):
            r_loc = self.eng.play_query('播放本机音乐里的晴天')
            self.assertTrue(r_loc['ok'])
            self.assertTrue(all(not self.qq._is_usb_path(t['url']) for t in played[-1]))

            r_usb = self.eng.play_query('播放U盘里的歌')
            self.assertTrue(r_usb['ok'])
            self.assertTrue(all(self.qq._is_usb_path(t['url']) for t in played[-1]))

            # Generic query falls back to local when QQ + NAS miss
            r_fb = self.eng.play_query('播放两只老虎')
            self.assertTrue(r_fb['ok'])
            self.assertEqual(played[-1][0]['title'], '两只老虎')

    def test_04_frontend_whitelists_and_admin_usb_touch(self):
        qq_html = QQ_HTML.read_text('utf-8')
        home_html = HOME_HTML.read_text('utf-8')
        self.assertIn('/api/music/local/cover/', qq_html.replace('\\/', '/'))
        self.assertIn('refresh_local=1', qq_html)
        self.assertIn("['local', '只搜 本地/U盘']", qq_html)
        self.assertIn('local\\/cover\\/', home_html)
        self.assertIn('source=(?:subsonic|fnmusic|smb)', home_html)

        adm = _load_mod_clean('ts_adm_r52', ADMIN_PY, strip_names=())
        with tempfile.TemporaryDirectory() as td:
            u = pathlib.Path(td) / 'usb'
            u.mkdir()
            os.utime(u, (1000000, 1000000))
            adm._touch_local_sig('usb', u)
            self.assertGreater(u.stat().st_mtime, 1000000)
            self.assertEqual(adm.Admin._split_name('01. 周杰伦 - 七里香', 'local'), ('七里香', '周杰伦'))


if __name__ == '__main__':
    unittest.main(verbosity=1)

