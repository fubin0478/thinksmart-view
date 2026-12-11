#!/opt/thinksmart-addons/venv/bin/python
"""潮汐预报功能自动化测试：静态/样式红线校验、插件开关与语音导航、/api/home/tide/* API 集成测试。"""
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
    p = pathlib.Path(live)
    return p if p.exists() else (REPO_DEVICE / repo_rel)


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
            "['calc', 'dict', 'sched', 'fx', 'worldclock', 'tide']",
            "document.body.classList.toggle('no-tide', !pluginOn('tide'));",
        ):
            self.assertIn(needle, html)

        sizes = [int(x) for x in re.findall(r'font-size:\s*(\d+)px', css)]
        self.assertGreaterEqual(min(sizes), 15)
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [])
        self.assertLessEqual(set(re.findall(r'font-weight:\s*(\d+)', css)), {'400', '700'})
        self.assertNotIn('font:', css)
        for needle in (
            '.tl-tabs .tp-md[data-tl="tide"].on',
            '.tool-page[data-tool="tide"] #tlTidePane',
            '.td-split',
            '.td-canvas-wrap',
            '.td-moon-svg',
            '.td-pick-grid',
        ):
            self.assertIn(needle, css)

        for needle in (
            'function tdEvalAt(',
            'function tdBuildChartSvg(',
            'function updateTideCursorDom(',
            'function renderTidePane(',
            "apiGetCached('/api/home/tide/config')",
            "api('/api/home/tide/config', payload)",
            '/api/home/tide/stations?q=',
            '/api/home/tide/data?',
            'id="tdSvg"',
            'id="tdModeSeg"',
            'data-tdmode="forage"',
        ):
            self.assertIn(needle, js)
        self.assertNotIn('AudioContext', js)

        node_bin = shutil.which('node')
        if node_bin:
            r = subprocess.run([node_bin, '--check', str(HOME_SHARE / 'study_tools.js')], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_02_plugin_and_voice_navigation(self):
        tp = _load_mod('ts_plugins_tide_test', PLUGINS_PY)
        self.assertIn('tide', tp.PLUGIN_BY_ID)
        self.assertIn('tide', tp.GROUP_ALIASES['toolbox'])
        self.assertEqual(tp.PLUGIN_BY_ID['tide']['group'], 'toolbox')
        for alias in ('tide', 'tides', '潮汐', '赶海', '涨潮', '退潮', '海钓'):
            self.assertEqual(tp.plugin_for_nav_page(alias), 'tide', alias)

        self.assertIn("else if (p === 'tide') window.__tsOpenHomeTools('tide');", OVERLAY_JS.read_text('utf-8'))
        self.assertIn("'tide'", MCP_PY.read_text('utf-8'))
        self.assertIn("'潮汐': 'tide'", APP_PY.read_text('utf-8'))


try:
    from aiohttp.test_utils import AioHTTPTestCase
    _HAS_AIOHTTP = True
except ImportError:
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
        self.home_mod.weather_credentials = lambda *a, **k: ('', '')
        self.inbox = self.home_mod.Inbox(self._tpath / 'messages.json')
        self.cd_store = self.home_mod.CountdownStore(self._tpath / 'countdowns.json')
        return self.home_mod.make_app(self.inbox, self.cd_store)

    async def asyncTearDown(self):
        self.home_mod.weather_credentials = self._orig_wc
        await super().asyncTearDown()
        if self._old_plg is None:
            os.environ.pop('THINKSMART_PLUGINS_FILE', None)
        else:
            os.environ['THINKSMART_PLUGINS_FILE'] = self._old_plg
        self._td.cleanup()

    async def test_tide_config_stations_offline_data_and_plugin_gate(self):
        h = {'Host': '127.0.0.1:8095'}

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

        # 2. Search built-in stations
        rs = await self.client.get('/api/home/tide/stations?q=三亚', headers=h)
        self.assertEqual(rs.status, 200)
        js = await rs.json()
        self.assertTrue(any(s['id'] == 'P2356' for s in js['stations']))

        # 3. Add, select, remove station
        ra = await self.client.post('/api/home/tide/config', headers=h, json={
            'action': 'add',
            'station': {'id': 'P2356', 'name': '三亚', 'adm': '海南 · 三亚', 'lat': '18.23', 'lon': '109.50'},
        })
        self.assertEqual(ra.status, 200)
        ja = await ra.json()
        self.assertEqual(ja['active'], 'P2356')
        self.assertEqual(len(ja['stations']), 4)

        # 4. Data endpoint falls back cleanly to offline astronomical model when no QWeather key
        rd = await self.client.get('/api/home/tide/data?station=P2356&date=2026-12-11', headers=h)
        self.assertEqual(rd.status, 200)
        jd = await rd.json()
        self.assertTrue(jd['ok'])
        self.assertTrue(jd['offline'])
        self.assertEqual(len(jd['hourly']), 24)
        self.assertGreaterEqual(len(jd['table']), 3)
        self.assertTrue(1 <= jd['tide_score'] <= 10)
        self.assertIn(jd['tide_kind'], ('大潮 (活汛)', '中潮', '小潮 (死汛)'))

        # 5. Plugin disabled gate -> 503
        self._plg_cfg.write_text(json.dumps({'version': 2, 'plugins': {'tide': False}}), encoding='utf-8')
        import thinksmart_plugins
        thinksmart_plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})
        roff = await self.client.get('/api/home/tide/data?station=P2356&date=2026-12-11', headers=h)
        self.assertEqual(roff.status, 503)


if __name__ == '__main__':
    unittest.main(verbosity=2)
