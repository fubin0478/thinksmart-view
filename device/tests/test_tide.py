#!/opt/thinksmart-addons/venv/bin/python
"""潮汐预报功能自动化测试：静态/样式红线校验、默认关闭插件开关、两行自适应工具栏、JWT/负潮位/离线安全门控。"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_DEVICE = pathlib.Path(__file__).resolve().parent.parent


def _asset(live: str, repo_rel: str) -> pathlib.Path:
    repo_p = REPO_DEVICE / repo_rel
    return repo_p if repo_p.exists() else pathlib.Path(live)


HOME_HTML = pathlib.Path(os.environ.get('HOME_HTML', str(_asset('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html'))))
HOME_SHARE = HOME_HTML.parent
HOME_PY = pathlib.Path(os.environ.get('HOME_PY', str(_asset('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py'))))
PLUGINS_PY = _asset('/usr/local/bin/thinksmart_plugins.py', 'system/bin/thinksmart_plugins.py')
OVERLAY_JS = _asset('/usr/local/share/thinksmart-monitor/home_overlay.js', 'monitor/web/home_overlay.js')
MCP_PY = _asset('/opt/thinksmart/client/1.0.0-self/thinksmart_client/mcp.py', 'xiaozhi-client/thinksmart_client/mcp.py')
APP_PY = _asset('/opt/thinksmart/client/1.0.0-self/thinksmart_client/app.py', 'xiaozhi-client/thinksmart_client/app.py')


def _load_mod(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TideStaticAndPluginTests(unittest.TestCase):
    def test_01_html_css_js_pins(self):
        html = HOME_HTML.read_text('utf-8')
        css = (HOME_SHARE / 'study_tools.css').read_text('utf-8')
        js = (HOME_SHARE / 'study_tools.js').read_text('utf-8')

        for needle in (
            'body.no-tide #tlTabs [data-tl="tide"] { display: none; }',
            'data-tl="tide"',
            'id="tlTidePane"',
            "DEFAULT_OFF_PLUGINS = new Set(['muse', 'tide', 'market'])",
            "['calc', 'dict', 'sched', 'fx', 'worldclock', 'tide']",
            "document.body.classList.toggle('no-tide', !pluginOn('tide'));",
            'function scrollToolTabIntoView(',
        ):
            self.assertIn(needle, html)
        self.assertNotIn('tl-head-2r', html)

        sizes = [int(x) for x in re.findall(r'font-size:\s*(\d+)px', css)]
        self.assertGreaterEqual(min(sizes), 15)
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [])
        self.assertLessEqual(set(re.findall(r'font-weight:\s*(\d+)', css)), {'400', '700'})
        self.assertNotIn('font:', css)
        for needle in (
            'overflow-x: auto; overflow-y: hidden; scrollbar-width: none;',
            '.tl-tabs .tp-md { flex: none; padding: 0 14px; }',
            '.tl-tabs .tp-md[data-tl="tide"].on',
            '.tool-page[data-tool="tide"] #tlTidePane',
            '.td-split',
            '.td-canvas-wrap',
            '.td-offline-warn',
            '.td-src-tag.offline',
            '.td-moon-svg',
            '.td-pick-grid',
            'html.tskb-open #tdPickWrap',
        ):
            self.assertIn(needle, css)
        self.assertNotIn('tl-head-2r', css)

        for needle in (
            'function tdEvalAt(',
            'function tdBuildChartSvg(',
            'function syncTideSvgAspect(',
            'function updateTideCursorDom(',
            'function renderTidePane(',
            'function startTideTimer(',
            "localStorage.setItem('ts.tideMode'",
            "apiGetCached('/api/home/tide/config')",
            "api('/api/home/tide/config', payload)",
            '/api/home/tide/stations?q=',
            '/api/home/tide/data?',
            'id="tdSvg"',
            'id="tdCrossLayer"',
            'translate3d(',
            'preserveAspectRatio="xMidYMid meet"',
            'id="tdModeSeg"',
            'data-tdmode="forage"',
            '切勿作为赶海安全依据',
        ):
            self.assertIn(needle, js)
        self.assertNotIn('<g id="tdCross">', js)
        self.assertNotIn('preserveAspectRatio="none"', js)
        self.assertNotIn('AudioContext', js)

        node_bin = shutil.which('node')
        if node_bin:
            r = subprocess.run([node_bin, '--check', str(HOME_SHARE / 'study_tools.js')], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_02_plugin_default_off_and_voice_navigation(self):
        tp = _load_mod('ts_plugins_tide_test', PLUGINS_PY)
        self.assertIn('tide', tp.PLUGIN_BY_ID)
        self.assertIn('tide', tp.GROUP_ALIASES['toolbox'])
        self.assertEqual(tp.PLUGIN_BY_ID['tide']['group'], 'toolbox')
        self.assertFalse(tp.PLUGIN_BY_ID['tide']['default'])
        self.assertFalse(tp.DEFAULT_FLAGS['tide'])
        for alias in ('tide', 'tides', '潮汐', '赶海', '涨潮', '退潮', '海钓'):
            self.assertEqual(tp.plugin_for_nav_page(alias), 'tide', alias)

        self.assertIn("else if (p === 'tide') window.__tsOpenHomeTools('tide');", OVERLAY_JS.read_text('utf-8'))
        self.assertIn("'tide'", MCP_PY.read_text('utf-8'))
        self.assertIn("'潮汐': 'tide'", APP_PY.read_text('utf-8'))


try:
    from aiohttp.test_utils import AioHTTPTestCase
    _HAS_AIOHTTP = True
except ImportError:
    AioHTTPTestCase = unittest.TestCase
    _HAS_AIOHTTP = False


@unittest.skipUnless(_HAS_AIOHTTP, 'aiohttp not installed in this python environment')
class TideApiTests(AioHTTPTestCase):
    async def get_application(self):
        self._td = tempfile.TemporaryDirectory()
        self._tpath = pathlib.Path(self._td.name)
        self._old_plg = os.environ.get('THINKSMART_PLUGINS_FILE')
        self._plg_cfg = self._tpath / 'plugins.json'
        os.environ['THINKSMART_PLUGINS_FILE'] = str(self._plg_cfg)

        if str(PLUGINS_PY.parent) not in sys.path:
            sys.path.insert(0, str(PLUGINS_PY.parent))
        self.home_mod = _load_mod('ts_home_tide_test', HOME_PY)
        self.home_mod.STATE = self._tpath
        self.home_mod.CONFIG_PATH = self._tpath / 'config.json'
        self.home_mod.MSG_PATH = self._tpath / 'messages.json'
        self.home_mod.COUNTDOWN_PATH = self._tpath / 'countdowns.json'
        self.home_mod.HUB_CONFIG = self._tpath / 'missing_hub.yaml'
        self._orig_wc = self.home_mod.weather_credentials
        self._orig_qh = self.home_mod.qweather_headers
        self._orig_qf = self.home_mod.qweather_jwt_fast
        self.home_mod.weather_credentials = lambda *a, **k: ('', '')
        self.inbox = self.home_mod.Inbox(self._tpath / 'messages.json')
        self.cd_store = self.home_mod.CountdownStore(self._tpath / 'countdowns.json')
        return self.home_mod.make_app(self.inbox, self.cd_store)

    async def asyncTearDown(self):
        self.home_mod.weather_credentials = self._orig_wc
        self.home_mod.qweather_headers = self._orig_qh
        self.home_mod.qweather_jwt_fast = self._orig_qf
        await super().asyncTearDown()
        if self._old_plg is None:
            os.environ.pop('THINKSMART_PLUGINS_FILE', None)
        else:
            os.environ['THINKSMART_PLUGINS_FILE'] = self._old_plg
        self._td.cleanup()

    def _set_tide_plugin(self, enabled: bool):
        self._plg_cfg.write_text(json.dumps({'version': 2, 'plugins': {'tide': enabled}}), encoding='utf-8')
        import thinksmart_plugins
        thinksmart_plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})

    async def test_01_default_disabled_gates_all_active_endpoints(self):
        h = {'Host': '127.0.0.1:8095'}
        import thinksmart_plugins
        thinksmart_plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})

        # Default OFF: stations / data / config POST all return 503
        self.assertEqual((await self.client.get('/api/home/tide/stations?q=大连', headers=h)).status, 503)
        self.assertEqual((await self.client.get('/api/home/tide/data?station=P2951', headers=h)).status, 503)
        self.assertEqual((await self.client.post('/api/home/tide/config', headers=h, json={'action': 'reset'})).status, 503)

    async def test_02_config_stations_offline_data_and_coord_sanitization(self):
        h = {'Host': '127.0.0.1:8095'}
        self._set_tide_plugin(True)

        # 1. Default config GET + ETag 304
        r = await self.client.get('/api/home/tide/config', headers=h)
        self.assertEqual(r.status, 200)
        et = r.headers.get('ETag')
        self.assertTrue(et)
        j = await r.json()
        self.assertTrue(j['ok'])
        self.assertEqual(j['active'], 'P2951')
        self.assertEqual(len(j['stations']), 3)

        r304 = await self.client.get('/api/home/tide/config', headers={**h, 'If-None-Match': et})
        self.assertEqual(r304.status, 304)

        # 2. Search built-in stations (genuine QWeather TSTA ID P2429 for 三亚)
        rs = await self.client.get('/api/home/tide/stations?q=三亚', headers=h)
        self.assertEqual(rs.status, 200)
        js = await rs.json()
        self.assertTrue(any(s['id'] == 'P2429' for s in js['stations']))

        # 3. Legacy wrong builtin ID auto-migration (old P2525 青岛 -> genuine P2717 青岛)
        rmig = await self.client.post('/api/home/tide/config', headers=h, json={
            'action': 'add',
            'station': {'id': 'P2525', 'name': '青岛', 'adm': '山东 · 青岛', 'lat': '36.06', 'lon': '120.31'},
        })
        self.assertEqual(rmig.status, 200)
        jmig = await rmig.json()
        self.assertEqual(jmig['active'], 'P2717')

        # 4. Add station with bogus lat/lon -> sanitized cleanly (never NaN)
        ra = await self.client.post('/api/home/tide/config', headers=h, json={
            'action': 'add',
            'station': {'id': 'P9999', 'name': '测试港', 'adm': '测试', 'lat': 'not-a-num', 'lon': '999'},
        })
        self.assertEqual(ra.status, 200)
        ja = await ra.json()
        added = next(s for s in ja['stations'] if s['id'] == 'P9999')
        self.assertEqual(added['lat'], '')
        self.assertEqual(added['lon'], '')

        # 5. Data endpoint falls back cleanly to offline astronomical model when no QWeather key
        rd = await self.client.get('/api/home/tide/data?station=P2429&date=2026-12-11', headers=h)
        self.assertEqual(rd.status, 200)
        jd = await rd.json()
        self.assertTrue(jd['ok'])
        self.assertTrue(jd['offline'])
        self.assertEqual(len(jd['hourly']), 24)
        self.assertGreaterEqual(len(jd['table']), 3)
        self.assertTrue(1 <= jd['tide_score'] <= 10)
        self.assertIn(jd['tide_kind'], ('大潮 (活汛)', '中潮', '小潮 (死汛)'))

        # 6. Disable again -> 503
        self._set_tide_plugin(False)
        roff = await self.client.get('/api/home/tide/data?station=P2429&date=2026-12-11', headers=h)
        self.assertEqual(roff.status, 503)

    async def test_03_jwt_only_qweather_negative_tide_and_table_fallback(self):
        h = {'Host': '127.0.0.1:8095'}
        self._set_tide_plugin(True)
        # 2026-12-26 Claude: 潮汐按潮汐站当地的日期算「今天」。GitHub 的机器用世界标准时间，北京时间 0～8 点时差一天
        today_iso = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat()

        # Simulate pure Ed25519 JWT user (host set, legacy api_key=None)
        self.home_mod.weather_credentials = lambda *a, **k: ('mock.re.qweatherapi.com', None)

        async def _noop_jwt_fast():
            return None

        self.home_mod.qweather_jwt_fast = _noop_jwt_fast
        self.home_mod.qweather_headers = lambda _k: ({'Authorization': 'Bearer mock.jwt.tok'}, True)

        # Find the Weather instance captured by make_app via closure on tide_data_api
        # Patch Weather._get on the class cleanly for this test
        orig_get = self.home_mod.Weather._get
        orig_public = self.home_mod.Weather._free_forecast
        calls = []

        async def _mock_get(_self, _sess, _host, _key, path, params=None):
            calls.append((path, dict(params or {})))
            if path == '/v7/ocean/tide':
                if (params or {}).get('location') == 'P2717':
                    # Table-only response (no tideHourly) with negative spring low tide
                    return {
                        'code': '200',
                        'tideHourly': [],
                        'tideTable': [
                            {'fxTime': f'{today_iso}T03:15+08:00', 'height': '-0.18', 'type': 'L'},
                            {'fxTime': f'{today_iso}T09:30+08:00', 'height': '3.42', 'type': 'H'},
                            {'fxTime': f'{today_iso}T15:45+08:00', 'height': '0.12', 'type': 'L'},
                            {'fxTime': f'{today_iso}T22:00+08:00', 'height': '3.10', 'type': 'H'},
                        ],
                    }
                if (params or {}).get('location') == 'P2462':
                    # Diurnal port (1 high + 1 low per day, e.g. 北海)
                    return {
                        'code': '200',
                        'tideHourly': [{'fxTime': f'{today_iso}T{hr:02d}:00+08:00', 'height': str(round(1.5 + 1.2 * (hr / 24.0), 2))} for hr in range(24)],
                        'tideTable': [
                            {'fxTime': f'{today_iso}T09:26+08:00', 'height': '4.20', 'type': 'H'},
                            {'fxTime': f'{today_iso}T19:24+08:00', 'height': '1.24', 'type': 'L'},
                        ],
                    }
                return {
                    'code': '200',
                    'tideHourly': [{'fxTime': f'{today_iso}T{hr:02d}:00+08:00', 'height': str(round(-0.2 + hr * 0.12, 2))} for hr in range(24)],
                    'tideTable': [
                        {'fxTime': f'{today_iso}T00:00+08:00', 'height': '-0.20', 'type': 'L'},
                        {'fxTime': f'{today_iso}T12:15+08:00', 'height': '3.20', 'type': 'H'},
                    ],
                }
            if path == '/v7/astronomy/sun':
                return {'code': '200', 'sunrise': f'{today_iso}T06:42+08:00', 'sunset': f'{today_iso}T16:58+08:00'}
            if path == '/v7/astronomy/moon':
                return {'code': '200', 'moonrise': f'{today_iso}T08:10+08:00', 'moonset': f'{today_iso}T20:25+08:00',
                        'moonPhase': [{'name': '满月', 'illumination': '98', 'value': '0.50'}]}
            if path == 'forecast:current':
                return {'code': '200', 'now': {'temp': '9', 'text': '晴', 'windDir': '西北风', 'windScale': '3', 'windSpeed': '16', 'pressure': '1021', 'humidity': '55'}}
            if path == '/geo/v2/poi/lookup':
                return {'code': '200', 'poi': [{'id': 'P2951', 'name': '大连老虎滩', 'adm1': '辽宁', 'adm2': '大连', 'lat': '38.87', 'lon': '121.68'}]}
            return {'code': '404'}

        self.home_mod.Weather._get = _mock_get
        try:
            # 1. Pure JWT station search works
            rs = await self.client.get('/api/home/tide/stations?q=老虎滩', headers=h)
            self.assertEqual(rs.status, 200)
            js = await rs.json()
            self.assertEqual(js['stations'][0]['name'], '大连老虎滩')

            # 2. Pure JWT live tide data works & preserves negative low-tide height (-0.20)
            rd = await self.client.get(f'/api/home/tide/data?station=P2951&date={today_iso}', headers=h)
            self.assertEqual(rd.status, 200)
            jd = await rd.json()
            self.assertFalse(jd['offline'])
            self.assertEqual(jd['source'], '和风海洋潮汐')
            self.assertAlmostEqual(jd['hourly'][0]['height'], -0.20, places=2)
            self.assertAlmostEqual(jd['table'][0]['height'], -0.20, places=2)
            self.assertEqual(jd['weather']['temp'], '9')

            # 3. Table-only QWeather response synthesizes 24 hourly points & preserves negative -0.18
            rt = await self.client.get(f'/api/home/tide/data?station=P2717&date={today_iso}', headers=h)
            self.assertEqual(rt.status, 200)
            jt = await rt.json()
            self.assertFalse(jt['offline'])
            self.assertEqual(len(jt['hourly']), 24)
            self.assertLess(min(x['height'] for x in jt['hourly']), 0.0)

            # 4. Diurnal port gets 24:50 interval & future date omits today's live weather
            tomorrow_iso = (dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date() + dt.timedelta(days=1)).isoformat()
            r_di = await self.client.get(f'/api/home/tide/data?station=P2462&date={tomorrow_iso}', headers=h)
            self.assertEqual(r_di.status, 200)
            j_di = await r_di.json()
            self.assertEqual(j_di['interval'], '24:50')
            self.assertIsNone(j_di['weather'])

            # 5. Moon API failure still falls back to astronomical moon phase (never empty)
            orig_mock = self.home_mod.Weather._get

            async def _mock_moon_fail(_self, _sess, _host, _key, path, params=None):
                if path == '/v7/astronomy/moon':
                    raise ConnectionError('moon timeout')
                return await orig_mock(_self, _sess, _host, _key, path, params)

            self.home_mod.Weather._get = _mock_moon_fail
            r_mf = await self.client.get(f'/api/home/tide/data?station=P2951&date={today_iso}&refresh=1', headers=h)
            self.assertEqual(r_mf.status, 200)
            j_mf = await r_mf.json()
            self.assertFalse(j_mf['offline'])
            self.assertTrue(bool(j_mf['moon_phase']))

            # Tide table and coastal weather can fail independently. A
            # usable current observation must survive a missing tide table.
            async def _missing_tide(_self, _sess, _host, _key, path, params=None):
                if path == '/v7/ocean/tide':
                    raise ConnectionError('no table')
                if path == 'forecast:current':
                    return {'now': {'temp': '16', 'text': '多云'}}
                return await orig_mock(_self, _sess, _host, _key, path, params)

            async def _offline(*args, **kwargs):
                raise ConnectionError('no public weather')

            self.home_mod.Weather._get = _missing_tide
            self.home_mod.Weather._free_forecast = _offline
            mixed = await self.client.get('/api/home/tide/data?station=P2951&day=0&refresh=1', headers=h)
            row = await mixed.json()
            self.assertFalse(row['offline'])
            self.assertEqual(row['weather']['temp'], '16')
            no_table = await self.client.get('/api/home/tide/data?station=P2462&day=0&refresh=1', headers=h)
            fallback = await no_table.json()
            self.assertTrue(fallback['offline'])
            self.assertEqual(fallback['weather']['temp'], '16')
        finally:
            self.home_mod.Weather._get = orig_get
            self.home_mod.Weather._free_forecast = orig_public


if __name__ == '__main__':
    unittest.main(verbosity=2)
