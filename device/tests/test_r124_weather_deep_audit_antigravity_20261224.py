#!/usr/bin/env python3
"""Weather Module (QWeather + Open-Meteo + Admin + Big-Screen + Voice + Muse) deep audit regression suite (2026-12-24).

Covers fixes and optimizations across:
- device/home/thinksmart-home.py
- device/xiaozhi-hub/main/xiaozhi-server/plugins_func/functions/get_weather.py
- device/xiaozhi-client/thinksmart_client/web.py
- device/xiaozhi-client/thinksmart_client/muse_hook_handlers.py
- device/admin/thinksmart-admin.py
- device/admin/web/index.html
- device/home/web/index.html
- device/home/web/vista.js
- device/home/web/study_tools.js
- device/monitor/web/home_overlay.js
- device/xiaozhi-client/web/v2/settings.js
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.machinery
import importlib.util
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from urllib.parse import urlsplit, urlunsplit

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEV = ROOT / 'device'
SYS_BIN = DEV / 'system' / 'bin'
HOME_PY = DEV / 'home' / 'thinksmart-home.py'
HOME_HTML = DEV / 'home' / 'web' / 'index.html'
VISTA_JS = DEV / 'home' / 'web' / 'vista.js'
STUDY_TOOLS_JS = DEV / 'home' / 'web' / 'study_tools.js'
OVERLAY_JS = DEV / 'monitor' / 'web' / 'home_overlay.js'
ADMIN_PY = DEV / 'admin' / 'thinksmart-admin.py'
ADMIN_HTML = DEV / 'admin' / 'web' / 'index.html'
V2_SETTINGS_JS = DEV / 'xiaozhi-client' / 'web' / 'v2' / 'settings.js'
CLIENT_WEB_PY = DEV / 'xiaozhi-client' / 'thinksmart_client' / 'web.py'
HOOK_HANDLERS_PY = DEV / 'xiaozhi-client' / 'thinksmart_client' / 'muse_hook_handlers.py'
HUB_DIR = DEV / 'xiaozhi-hub' / 'main' / 'xiaozhi-server'
GET_WEATHER_PY = HUB_DIR / 'plugins_func' / 'functions' / 'get_weather.py'

for _p in (str(SYS_BIN), str(DEV / 'kiosk')):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _mk_stub_mod(name: str) -> types.ModuleType:
    m = types.ModuleType(name)
    m.__spec__ = importlib.machinery.ModuleSpec(name, None)
    return m


def _ensure_aiohttp_shim() -> None:
    try:
        import aiohttp  # noqa: F401
        import yarl  # noqa: F401
        return
    except ImportError:
        pass

    class _URL:
        def __init__(self, s):
            if isinstance(s, _URL):
                s = str(s)
            self._s = str(s)
            p = urlsplit(self._s)
            self._p = p
            self.scheme = p.scheme.lower()
            self.user = p.username
            self.password = p.password
            self.raw_host = p.hostname
            self.host = p.hostname
            self.port = p.port or (443 if self.scheme == 'https' else 80 if self.scheme == 'http' else None)
            self.raw_path = p.path or '/'
            self.path = p.path or '/'
            self.query_string = p.query
            self.fragment = p.fragment

        def with_path(self, path, encoded=False):
            return _URL(urlunsplit((self._p.scheme, self._p.netloc, path, self._p.query, self._p.fragment)))

        def with_query(self, q):
            return _URL(urlunsplit((self._p.scheme, self._p.netloc, self._p.path, '' if q is None else str(q), self._p.fragment)))

        def with_fragment(self, f):
            return _URL(urlunsplit((self._p.scheme, self._p.netloc, self._p.path, self._p.query, '' if f is None else str(f))))

        def __str__(self):
            return self._s

    class _Dummy:
        def __init__(self, *a, **kw):
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def close(self):
            self.closed = True

    aiohttp = _mk_stub_mod('aiohttp')
    for k in ('ClientSession', 'ClientTimeout', 'TCPConnector', 'DummyCookieJar', 'FormData', 'WSMessage'):
        setattr(aiohttp, k, _Dummy)
    aiohttp.ClientError = type('ClientError', (Exception,), {})
    aiohttp.WSMsgType = types.SimpleNamespace(TEXT=1, BINARY=2, CLOSE=8, CLOSED=257, ERROR=258)

    web = _mk_stub_mod('aiohttp.web')
    for k in ('Application', 'Request', 'Response', 'StreamResponse', 'FileResponse', 'WebSocketResponse', 'AppRunner', 'TCPSite', 'SockSite'):
        setattr(web, k, _Dummy)
    web.AppKey = lambda name, tp=object: name
    web.HTTPException = type('HTTPException', (Exception,), {})
    for k in ('HTTPFound', 'HTTPNotFound', 'HTTPForbidden', 'HTTPBadRequest'):
        setattr(web, k, type(k, (web.HTTPException,), {}))
    web.json_response = lambda data=None, **kw: types.SimpleNamespace(data=data, status=kw.get('status', 200), kwargs=kw)
    web.middleware = lambda f: f
    aiohttp.web = web

    yarl = _mk_stub_mod('yarl')
    yarl.URL = _URL

    sys.modules['aiohttp'] = aiohttp
    sys.modules['aiohttp.web'] = web
    sys.modules['yarl'] = yarl


def _ensure_hub_shims() -> None:
    if 'httpx' not in sys.modules:
        try:
            import httpx  # noqa: F401
        except ImportError:
            httpx = _mk_stub_mod('httpx')

            class _Dummy:
                def __init__(self, *a, **kw):
                    self.is_closed = False

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

            httpx.Timeout = _Dummy
            httpx.Limits = _Dummy
            httpx.AsyncClient = _Dummy
            httpx.Response = _Dummy
            httpx.HTTPError = type('HTTPError', (Exception,), {})
            sys.modules['httpx'] = httpx

    if 'config.logger' not in sys.modules:
        cfg_pkg = _mk_stub_mod('config')
        cfg_log = _mk_stub_mod('config.logger')

        class _L:
            def bind(self, **_kw):
                return self

            def warning(self, *_a, **_kw):
                pass

            def error(self, *_a, **_kw):
                pass

            def info(self, *_a, **_kw):
                pass

        cfg_log.setup_logging = lambda: _L()
        cfg_pkg.logger = cfg_log
        sys.modules['config'] = cfg_pkg
        sys.modules['config.logger'] = cfg_log

    if 'plugins_func.register' not in sys.modules:
        pf_pkg = _mk_stub_mod('plugins_func')
        pf_reg = _mk_stub_mod('plugins_func.register')
        pf_reg.register_function = lambda *_a, **_kw: (lambda fn: fn)
        pf_reg.ToolType = types.SimpleNamespace(SYSTEM_CTL='SYSTEM_CTL')
        pf_reg.Action = types.SimpleNamespace(REQLLM='REQLLM')
        pf_reg.ActionResponse = lambda action, result, response: (action, result, response)
        pf_pkg.register = pf_reg
        sys.modules['plugins_func'] = pf_pkg
        sys.modules['plugins_func.register'] = pf_reg


def _load_mod(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _find_node() -> str | None:
    exe = shutil.which('node')
    if not exe:
        return None
    try:
        r = subprocess.run([exe, '-v'], capture_output=True, text=True, timeout=5)
        return exe if r.returncode == 0 else None
    except Exception:
        return None


NODE_BIN = _find_node()


def _run_node_json(code: str):
    assert NODE_BIN, 'node binary not available'
    proc = subprocess.run([NODE_BIN, '-'], input=code, capture_output=True, text=True, encoding='utf-8', timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f'node failed ({proc.returncode}): {proc.stderr or proc.stdout}')
    return json.loads(proc.stdout.strip().splitlines()[-1])


@unittest.skipUnless(os.name == 'posix', 'thinksmart-home.py requires POSIX fcntl')
class HomeWeatherEngineDeepAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_aiohttp_shim()
        cls.hm = _load_mod('ts_home_wx_r124', HOME_PY)

    def test_clean_alerts_handles_z_suffix_and_live_alerts_filters_expired(self):
        hm = self.hm
        now_ts = time.time()
        past_z = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now_ts - 600))
        future_z = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now_ts + 3600))
        cleaned = hm._clean_alerts([
            {'eventType': {'name': '暴雪'}, 'color': {'code': 'red'}, 'headline': '暴雪红色预警', 'expireTime': past_z},
            {'eventType': {'name': '大风'}, 'color': {'code': 'yellow'}, 'headline': '大风黄色预警', 'expireTime': future_z},
        ])
        self.assertEqual(len(cleaned), 2)
        self.assertGreater(cleaned[0]['ends'], 0, 'Z-suffix expireTime must parse into epoch seconds')
        self.assertGreater(cleaned[1]['ends'], 0)
        live = hm._live_alerts({'ok': True, 'alerts': cleaned, 'alerts_at': int(now_ts)}, now_ts)
        self.assertEqual([a['type'] for a in live], ['大风'])

    def test_sync_creds_tracks_bad_until_mono_not_reject_until(self):
        hm = self.hm
        src = HOME_PY.read_text('utf-8')
        self.assertNotIn("get('reject_until')", src)
        self.assertIn("get('bad_until_mono')", src)

        w = hm.Weather()
        orig_creds = hm.weather_credentials
        orig_fast = hm._qw_jwt_prod_fast
        orig_cfg = hm._qw_jwt_cfg
        orig_load = hm.load_config
        orig_cities = hm.weather_cities
        orig_jwt_state = dict(hm._QW_JWT)
        try:
            hm.weather_credentials = lambda path=None: ('api.qweather.com', '')
            hm._qw_jwt_prod_fast = lambda: (True, None)
            hm._qw_jwt_cfg = lambda: {'kid': 'K1', 'sub': 'S1', 'iss': 'Q1'}
            hm.load_config = lambda: {'city': '北京', 'extra_cities': [], 'city_ids': {}}
            hm.weather_cities = lambda: ['北京']

            hm._QW_JWT.update(sig=('s', 1, 2, ('k', 1, 2)), cfg={'kid': 'K1', 'sub': 'S1', 'iss': 'Q1'}, bad_until_mono=0.0)
            w._sync_creds()
            self.assertTrue(w.cred_sig[-1], 'jwt_usable should be True when bad_until_mono=0')
            w.fetched = time.monotonic()

            # Simulate 401/403 JWT lockout -> bad_until_mono in future MUST flip jwt_usable to False and clear fetched!
            hm._QW_JWT['bad_until_mono'] = time.monotonic() + 600.0
            w._sync_creds()
            self.assertFalse(w.cred_sig[-1], 'jwt_usable must flip False during bad_until_mono lockout')
            self.assertIsNone(w.fetched, 'cache must invalidate when JWT usability changes')
        finally:
            hm.weather_credentials = orig_creds
            hm._qw_jwt_prod_fast = orig_fast
            hm._qw_jwt_cfg = orig_cfg
            hm.load_config = orig_load
            hm.weather_cities = orig_cities
            hm._QW_JWT.clear()
            hm._QW_JWT.update(orig_jwt_state)

    def test_load_config_deduplicates_extra_cities_against_home_city(self):
        hm = self.hm
        with tempfile.TemporaryDirectory() as td:
            cfg_p = pathlib.Path(td) / 'config.json'
            cfg_p.write_text(json.dumps({'city': '上海', 'extra_cities': ['上海', '北京', '广州', '北京']}), encoding='utf-8')
            orig_p = hm.CONFIG_PATH
            orig_memo = dict(hm._HOME_CFG_MEMO)
            hm.CONFIG_PATH = cfg_p
            hm._HOME_CFG_MEMO.update(key=None, val=None, checked_mono=0.0)
            try:
                cfg = hm.load_config()
                self.assertEqual(cfg['city'], '上海')
                self.assertEqual(cfg['extra_cities'], ['北京', '广州'])
            finally:
                hm.CONFIG_PATH = orig_p
                hm._HOME_CFG_MEMO.clear()
                hm._HOME_CFG_MEMO.update(orig_memo)

    def test_om_local_proxy_async_is_nonblocking_and_skips_loopback(self):
        hm = self.hm
        res = asyncio.run(hm._om_local_proxy_async('http://127.0.0.1:19999/v1/forecast'))
        self.assertIsNone(res)
        src = HOME_PY.read_text('utf-8')
        self.assertIn('prx = await _om_local_proxy_async(url)', src)
        self.assertIn('_WEATHER_CREDS_CACHE.clear()', src)
        self.assertIn('wc_wx.clear()', src)


class VoiceGetWeatherDeepAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_hub_shims()
        cls.gw = _load_mod('ts_get_weather_r124', GET_WEATHER_PY)

    def test_num_and_wind_guard_nan_inf_bool(self):
        gw = self.gw
        self.assertEqual(gw._num(float('nan')), '?')
        self.assertEqual(gw._num(float('inf')), '?')
        self.assertEqual(gw._num(True), '?')
        self.assertEqual(gw._num(-0.01, 1), '0.0')
        self.assertEqual(gw._num(-0.1), '0')
        self.assertEqual(gw._wind(float('nan'), 180), '')
        self.assertEqual(gw._wind(True, 180), '')
        self.assertEqual(gw._wind(0.2, 340), '无风')
        self.assertEqual(gw._wind(15.0, float('nan')), '风 3 级')

    def test_strip_cn_geo_suffix_and_empty_place_guard(self):
        gw = self.gw
        self.assertEqual(gw._strip_cn_geo_suffix('浦东新区'), '浦东')
        self.assertEqual(gw._strip_cn_geo_suffix('呼和浩特市'), '呼和浩特')
        self.assertEqual(gw._strip_cn_geo_suffix('海淀区'), '海淀')
        self.assertEqual(gw._strip_cn_geo_suffix('香港特别行政区'), '香港')
        self.assertEqual(gw._strip_cn_geo_suffix('沙市区'), '沙市')
        with self.assertRaises(gw.WeatherError):
            asyncio.run(gw.find_place('   '))

    def test_rain_next_hours_skips_malformed_and_parses_z_timestamps(self):
        gw = self.gw
        now = dt.datetime(2026, 12, 24, 10, 0, tzinfo=dt.timezone.utc)
        hourly = {
            'time': ['not-a-date', '2026-12-24T11:00Z', '2026-12-24T12:00Z'],
            'precipitation_probability': [90, 80, 10],
            'precipitation': [5.0, 1.2, 0.0],
            'weather_code': [63, 61, 2],
        }
        msg = gw._rain_next_hours(hourly, now, hours=12)
        self.assertIn('11 点', msg)
        self.assertIn('下雨', msg)

    def test_format_home_weather_report_filters_expired_alerts_and_stale_tsless_hourly(self):
        gw = self.gw
        now_ts = time.time()
        rep = gw._format_home_weather_report({
            'city': '北京',
            'tz': 'Asia/Shanghai',
            'updated': now_ts - 60,
            'now': {'temp': '2', 'text': '晴', 'humidity': '40', 'wind_dir': '无风', 'wind_scale': '0'},
            'alerts': [
                {'short': '暴雪红色预警', 'title': '暴雪红色预警', 'text': '已过期', 'lifted': False, 'ends': now_ts - 120},
                {'short': '大风黄色预警', 'title': '大风黄色预警', 'text': '注意防风', 'lifted': False, 'ends': now_ts + 3600},
            ],
            'daily': [],
            'hourly': [],
        })
        self.assertNotIn('暴雪红色预警', rep)
        self.assertIn('大风黄色预警', rep)
        self.assertIn('无风', rep)

        # Stale observation (>3h) with ts-less hourly should NOT report "接下来"
        rep_old = gw._format_home_weather_report({
            'city': '北京',
            'tz': 'Asia/Shanghai',
            'updated': now_ts - 5 * 3600,
            'now': {'temp': '2', 'text': '晴'},
            'daily': [],
            'hourly': [{'time': '10:00', 'pop': '0', 'text': '晴'}],
        })
        self.assertNotIn('接下来', rep_old)

    def test_open_meteo_geo_prefers_settlement_over_airport(self):
        gw = self.gw

        class _FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {
                    'results': [
                        {'name': '北京首都国际机场', 'feature_code': 'AIRP', 'population': 99999999, 'latitude': 40.08, 'longitude': 116.58, 'admin1': '北京市'},
                        {'name': '北京', 'feature_code': 'PPLC', 'population': 18000000, 'latitude': 39.90, 'longitude': 116.40, 'admin1': '北京市'},
                    ]
                }

        class _FakeCli:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, *_a, **_kw):
                return _FakeResp()

        orig_client = gw._client
        gw._client = lambda: _FakeCli()
        try:
            place = asyncio.run(gw._open_meteo_geo('北京市'))
            self.assertIsNotNone(place)
            self.assertEqual(place.name, '北京（北京市）')
            self.assertAlmostEqual(place.lat, 39.90, places=2)
        finally:
            gw._client = orig_client


class WeatherAdminFrontendAndIntegrationContractsTests(unittest.TestCase):
    def test_admin_backend_and_ui_weather_contracts(self):
        adm = ADMIN_PY.read_text('utf-8')
        self.assertIn('run_in_executor(None, _clash_local_proxy, OPEN_METEO_GEO_URL)', adm)
        self.assertIn("'特别行政区', '自治州', '自治县', '新区', '市', '区', '县', '盟', '旗'", adm)
        self.assertIn("if arc == 'home/qweather_jwt.json':", adm)
        self.assertIn("'home/config.json', 'home/qweather_jwt.json'", adm)
        self.assertIn("plg_m['get_weather']['api_host'] = norm_gw_h", adm)
        self.assertIn("if 'home' in (res.get('modules') or ()) or 'hub' in (res.get('modules') or ()):", adm)

        ah = ADMIN_HTML.read_text('utf-8')
        self.assertIn("'qwKey', 'qwHost', 'qwCity', 'qwAddCityInp', 'qwJwtSub', 'qwJwtKid', 'qwJwtIss', 'qwJwtPubKey']) $(id).value = '';", ah)
        self.assertIn("for (const _qwId of ['qwHost', 'qwKey', 'qwCity'])", ah)
        self.assertIn("if (filled > 0 && filled < 3)", ah)
        self.assertIn("setTestMsg('resTestQw', '', '');", ah)
        self.assertIn("setTestMsg('resQwJwt', '', '');", ah)

    def test_bigscreen_vista_study_overlay_v2_and_client_contracts(self):
        hh = HOME_HTML.read_text('utf-8')
        self.assertNotIn('weatherAt = Date.now() - 555000', hh)
        self.assertIn('weatherAt = (monoNow() - 555000) || -1;', hh)
        self.assertIn('wpRefSeq = 0', hh)
        self.assertIn('if (mySeq && mySeq === wpRefSeq)', hh)
        self.assertIn('alBtn.onclick = null;', hh)
        self.assertIn("$('wpIdxs').onclick = null;", hh)
        self.assertIn("if (!pluginOn('weather') && wpOpen()) closeWeatherPage();", hh)
        self.assertIn("e.key === 'Escape' || e.key === 'Backspace' || e.key === 'BrowserBack'", hh)
        self.assertIn("e.key === 'ArrowLeft' || e.key === 'ArrowRight'", hh)

        vj = VISTA_JS.read_text('utf-8')
        self.assertIn("(typeof visible === 'undefined' || visible)", vj)
        self.assertIn('e.target.nodeType === 3 ? e.target.parentElement : e.target', vj)

        stj = STUDY_TOOLS_JS.read_text('utf-8')
        self.assertIn('} finally {\n      wcWxBusy = false;\n    }', stj)

        ov = OVERLAY_JS.read_text('utf-8')
        self.assertIn("const windStr = (wsRaw === '0' || n.wind_dir === '无风') ? '无风'", ov)
        self.assertIn('syncSubVis(matchedSub, !saverShown, true);', ov)

        v2 = V2_SETTINGS_JS.read_text('utf-8')
        self.assertIn("opts.signal.addEventListener('abort', onExtAbort, { once: true })", v2)
        self.assertIn("api('/api/settings/cities?q=' + encodeURIComponent(q), null, { signal: ac.signal })", v2)

        cw = CLIENT_WEB_PY.read_text('utf-8')
        self.assertIn("h['ts'] <= now_ts - (10800 if h.get('interval') == 10800 else 3600)", cw)
        self.assertIn("a['ends'] <= now_ts", cw)

        mh = HOOK_HANDLERS_PY.read_text('utf-8')
        self.assertIn("h['ts'] <= now_ts - (10800 if h.get('interval') == 10800 else 3600)", mh)
        self.assertIn("if act == 'weather' and not _plg_on('weather'):", mh)
        self.assertIn("want_weather = act in ('both', 'weather') and _plg_on('weather')", mh)
        self.assertIn("a['ends'] <= now_ts", mh)
        self.assertIn("'indices': (rj.get('indices') or [])[:6]", mh)

    @unittest.skipUnless(NODE_BIN, 'node binary not available')
    def test_js_syntax_and_monotonic_retry_with_node(self):
        for js_path in (VISTA_JS, STUDY_TOOLS_JS, OVERLAY_JS, V2_SETTINGS_JS):
            r = subprocess.run([NODE_BIN, '--check', str(js_path)], capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, 0, f'{js_path.name}: {r.stderr}')

        for html_path in (HOME_HTML, ADMIN_HTML):
            html = html_path.read_text('utf-8')
            scripts = [m.group(1) for m in re.finditer(r'<script\b[^>]*>([\s\S]*?)</script>', html, re.I) if m.group(1).strip()]
            self.assertTrue(scripts)
            for idx, code in enumerate(scripts, 1):
                res = _run_node_json(
                    'const vm=require("vm");\n'
                    f'new vm.Script({json.dumps(code)}, {{filename: {json.dumps(f"{html_path.name}#script{idx}")}}});\n'
                    'console.log(JSON.stringify({ok:true}));\n'
                )
                self.assertTrue(res['ok'])

        # Verify monotonic weatherAt retry schedule right after cold boot (performance.now() = 5000ms)
        out = _run_node_json(r'''
let fakePerf = 5000;
const monoNow = () => fakePerf;
const elapsedSince = t => (!t ? 0 : Math.max(0, ((t > 1e11 ? Date.now() : monoNow()) - t) / 1000));
const weatherAt = (monoNow() - 555000) || -1;
const dueBoot = Math.max(5000, 600000 - (weatherAt ? elapsedSince(weatherAt) * 1000 : 0));
fakePerf = 50000;
const dueAfter45s = Math.max(5000, 600000 - (weatherAt ? elapsedSince(weatherAt) * 1000 : 0));
console.log(JSON.stringify({ weatherAt, dueBoot, dueAfter45s }));
''')
        self.assertEqual(out['dueBoot'], 45000)
        self.assertEqual(out['dueAfter45s'], 5000)


if __name__ == '__main__':
    unittest.main()
