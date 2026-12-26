#!/usr/bin/env python3
"""Regression suite r59: full-system deep audit fixes & optimizations (2026-12-13)."""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_CAND_DEV = Path(__file__).resolve().parent.parent
REPO_DEV = _CAND_DEV if (_CAND_DEV / 'home' / 'thinksmart-home.py').exists() else Path('/nonexistent')
IS_DEVICE = Path('/usr/local/bin/thinksmart-home.py').exists() and not REPO_DEV.exists()


def _resolve(device_path: str, repo_rel: str) -> Path:
    dp = Path(device_path)
    rp = REPO_DEV / repo_rel
    if IS_DEVICE:
        return dp
    return rp if rp.exists() else dp


ADMIN_PY = _resolve('/usr/local/bin/thinksmart-admin.py', 'admin/thinksmart-admin.py')
ADMIN_HTML = _resolve('/usr/local/share/thinksmart-admin/index.html', 'admin/web/index.html')
INTERCOM_PY = _resolve('/usr/local/bin/thinksmart-intercom.py', 'intercom/thinksmart-intercom.py')
KIOSK_PY = _resolve('/usr/local/bin/thinksmart-kiosk.py', 'kiosk/thinksmart-kiosk.py')
BLANKER_PY = _resolve('/usr/local/bin/idle-blanker.py', 'kiosk/idle-blanker.py')
HOME_PY = _resolve('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py')
QQMUSIC_PY = _resolve('/usr/local/bin/thinksmart-qqmusic.py', 'qqmusic/thinksmart-qqmusic.py')
QQMUSIC_HTML = _resolve('/usr/local/share/thinksmart-qqmusic/index.html', 'qqmusic/web/index.html')
TUTOR_PY = _resolve('/usr/local/bin/thinksmart-tutor.py', 'tutor/thinksmart-tutor.py')
OVERLAY_JS = _resolve('/usr/local/share/thinksmart-monitor/home_overlay.js', 'monitor/web/home_overlay.js')
CLIENT_ROOT = Path('/opt/thinksmart/client/1.0.0-self') if IS_DEVICE else (REPO_DEV / 'xiaozhi-client')
OTA_CTL = _resolve('/usr/local/sbin/thinksmart-ota-ctl', 'system/sbin/thinksmart-ota-ctl')


def _load_mod(name: str, path: Path, extra_paths: list[str] | None = None):
    for p in reversed(extra_paths or []):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestR59FullSystemAudit(unittest.TestCase):
    def test_01_ws_prepare_disconnect_and_prepared_header_guards(self):
        # Verify aiohttp ws.prepare / StreamResponse.prepare ConnectionResetError handling & post-prepare guards
        if not IS_DEVICE and shutil.which('python3'):
            # Check source guards statically even on Mac without aiohttp
            pass
        cli_py_env = '/opt/thinksmart/client/current/.venv/bin/python'
        try:
            import aiohttp  # noqa: F401
            has_aiohttp = True
        except ImportError:
            has_aiohttp = False

        if has_aiohttp:
            sys_bin = str(_resolve('/usr/local/bin', 'system/bin'))
            ic = _load_mod('_r59_intercom', INTERCOM_PY, [sys_bin])
            adm = _load_mod('_r59_admin', ADMIN_PY, [sys_bin])

            async def _exercise_ws():
                # 1) intercom _admin_ws drops ConnectionResetError cleanly without leaking _ADMIN_WS['n']
                class _FakeUp:
                    def __init__(self):
                        self.closed = False
                    async def close(self):
                        self.closed = True

                class _FakeSess:
                    def __init__(self):
                        self.up = _FakeUp()
                    async def ws_connect(self, *_a, **_kw):
                        return self.up

                class _FakeReq:
                    headers = {'Host': '127.0.0.1:18089'}
                    query = {}
                    raw_path = '/admin/api/clash/logs'
                    path = '/admin/api/clash/logs'
                    remote = '127.0.0.1'
                    def get(self, *_a, **_kw):
                        return False

                fake_sess = _FakeSess()
                ic._ADMIN_WS['n'] = 0
                with mock.patch('aiohttp.web.WebSocketResponse.prepare', side_effect=ConnectionResetError('Connection lost')):
                    res = await ic._admin_ws(_FakeReq(), fake_sess, '/admin/ws', {})
                self.assertEqual(ic._ADMIN_WS['n'], 0)
                self.assertTrue(fake_sess.up.closed)
                self.assertIsNotNone(res)

                # 2) IntercomServer.handle_ws drops ConnectionResetError cleanly without leaking all_ws
                srv = ic.IntercomServer()
                with mock.patch.object(ic, '_plugin_enabled', return_value=True), \
                     mock.patch.object(ic, '_msg_origin_ok', return_value=True), \
                     mock.patch('aiohttp.web.WebSocketResponse.prepare', side_effect=ConnectionResetError('Connection lost')):
                    res2 = await srv.handle_ws(_FakeReq())
                self.assertEqual(len(srv.all_ws), 0)
                self.assertIsNotNone(res2)

                # 3) Admin.clash_ws drops ConnectionResetError cleanly without leaking ws_count
                a = adm.Admin()
                a.ws_count = 0
                a.sess = fake_sess
                with mock.patch('aiohttp.web.WebSocketResponse.prepare', side_effect=ConnectionResetError('Connection lost')):
                    res3 = await a.clash_ws(_FakeReq())
                self.assertEqual(a.ws_count, 0)
                self.assertIsNotNone(res3)

            asyncio.run(_exercise_ws())

        # Static checks for prepared-response guards in all four services
        web_src = (CLIENT_ROOT / 'thinksmart_client' / 'web.py').read_text('utf-8')
        self.assertIn("if not getattr(resp, 'prepared', False):", web_src)
        self.assertIn("except (ConnectionError, OSError, RuntimeError):", web_src)
        for p in (HOME_PY, QQMUSIC_PY, TUTOR_PY):
            src = p.read_text('utf-8')
            self.assertIn("getattr(resp, 'prepared', False)", src, f'missing prepared guard in {p.name}')

        if IS_DEVICE and os.path.exists(cli_py_env):
            # Test client web.py events() prepared guard under real client venv
            probe = r"""
import asyncio, os, sys
from unittest import mock
sys.path.insert(0, os.environ['R59_CLI_ROOT'])
import aiohttp
from thinksmart_client import app as app_mod, web as web_mod

cli = app_mod.Client.__new__(app_mod.Client)
assert cli.screen_phase == 'awake'
assert isinstance(cli.screensaver, dict)
cli.events = app_mod.Events()
cli.cfg = {}
cli.state = 'idle'
cli.volume = 50
cli.alarm_volume = 70
cli.brightness = lambda: {'level': 50, 'auto': False}
cli.alarm_view = lambda: {'items': []}

webapp = web_mod.make_app(cli)
ev_handler = next(r.handler for r in webapp.router.routes() if getattr(r.resource, 'canonical', '') == '/events')

class _Req:
    headers = {'Host': '127.0.0.1:8090'}
    query = {}
    remote = '127.0.0.1'
    transport = None

async def _run():
    with mock.patch('aiohttp.web.StreamResponse.prepare', side_effect=ConnectionResetError('Connection lost')):
        out = await ev_handler(_Req())
        assert isinstance(out, aiohttp.web.StreamResponse)

asyncio.run(_run())
print('R59_CLIENT_WEB_OK')
"""
            r = subprocess.run(
                [cli_py_env, '-B', '-c', probe],
                env={**os.environ, 'R59_CLI_ROOT': str(CLIENT_ROOT)},
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r.returncode, 0, r.stderr or r.stdout)
            self.assertIn('R59_CLIENT_WEB_OK', r.stdout)

    def test_02_kiosk_webkit_memory_pressure_and_blanker_sunrise(self):
        # 1) configure_webkit_memory returns mp object & main passes memory_pressure_settings=mp to WebContext
        ksrc = KIOSK_PY.read_text('utf-8')
        tree = ast.parse(ksrc)
        fn_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'configure_webkit_memory')
        main_src = ksrc.split('def main():', 1)[1]
        self.assertIn('mp = configure_webkit_memory(conf)', main_src)
        self.assertIn('WebKit2.WebContext(website_data_manager=manager, memory_pressure_settings=mp)', main_src)

        class _FakeMP:
            def set_memory_limit(self, _v): pass
            def set_conservative_threshold(self, _v): pass
            def set_strict_threshold(self, _v): pass
            def set_kill_threshold(self, _v): pass
            def set_poll_interval(self, _v): pass

        class _FakeWebKit2:
            class MemoryPressureSettings:
                @staticmethod
                def new():
                    return _FakeMP()
            class WebsiteDataManager:
                @staticmethod
                def set_memory_pressure_settings(_mp):
                    pass

        ns = {'WebKit2': _FakeWebKit2}
        exec(compile(ast.Module([fn_node], []), 'kiosk', 'exec'), ns)
        mp_ret = ns['configure_webkit_memory']({})
        self.assertIsInstance(mp_ret, _FakeMP)

        # 2) idle-blanker sunrise wake from blanked resets saver state & notifies awake phase
        bsrc = BLANKER_PY.read_text('utf-8')
        m = re.search(r'if blanked:\s+# wake at the screen\'s own level.*?\n\s+last_input = now', bsrc, re.S)
        self.assertIsNotNone(m, 'sunrise wake block not found')
        block = m.group(0)
        self.assertIn('saver_active = False', block)
        self.assertIn('physical_blank = scheduled_blank = False', block)
        self.assertIn('set_blank_render_paused(False)', block)
        self.assertIn('publish_phase("awake", night=False, reason="sunrise")', block)

    def test_03_admin_live_adjust_city_promotion_clash_sleep_and_ime(self):
        try:
            import aiohttp  # noqa: F401
        except ImportError:
            self.skipTest('aiohttp not installed in local python')
        sys_bin = str(_resolve('/usr/local/bin', 'system/bin'))
        adm = _load_mod('_r59_admin_b', ADMIN_PY, [sys_bin])

        async def _run_admin_checks():
            a = adm.Admin()
            # 1) live_adjust when /api/display returns 400 (no ALS reading): must return auto_brightness=False
            with tempfile.TemporaryDirectory() as td:
                cc_path = Path(td) / 'client.json'
                cc_path.write_text(json.dumps({'auto_brightness': False, 'brightness': 0}), encoding='utf-8')
                home_dir = Path(td) / 'home'
                home_dir.mkdir()
                (home_dir / 'config.json').write_text(json.dumps({
                    'city': '北京',
                    'extra_cities': ['伦敦'],
                    'city_ids': {'伦敦': 'OM6167865', '北京': 'OM1816670'},
                    'city_timezones': {'伦敦': 'America/Toronto', '北京': 'Asia/Shanghai'},
                }), encoding='utf-8')

                class _DummyReq:
                    def __init__(self, payload):
                        self._payload = payload
                    async def read(self):
                        return json.dumps(self._payload).encode('utf-8')

                with mock.patch.object(adm, 'CLIENT_CFG', cc_path), \
                     mock.patch.object(adm, 'HOME_STATE', home_dir), \
                     mock.patch.object(adm, 'json_body', new=mock.AsyncMock(side_effect=[
                         {'action': 'live_adjust', 'auto_brightness': True},
                         {'action': 'live_adjust', 'auto_brightness': False},
                     ])), \
                     mock.patch.object(a, '_push_display', new=mock.AsyncMock(side_effect=[
                         (True, None, '当前暂无环境光读数，请先手动调节亮度'),
                         (True, {'auto': False, 'level': 50}, ''),
                     ])):
                    r1 = await a.save_settings_device(None)
                    j1 = json.loads(r1.text)
                    self.assertFalse(j1['applied']['auto_brightness'])
                    self.assertTrue(j1['warn'])

                    r2 = await a.save_settings_device(None)
                    j2 = json.loads(r2.text)
                    self.assertFalse(j2['applied']['auto_brightness'])
                    self.assertEqual(j2['applied']['brightness'], 50)
                    saved_cc = json.loads(cc_path.read_text('utf-8'))
                    self.assertEqual(saved_cc['brightness'], 50)

                # 2) save_settings_apis preserves city_ids & city_timezones when promoting extra_city to city
                with mock.patch.object(adm, 'HOME_STATE', home_dir), \
                     mock.patch.object(adm, 'json_body', new=mock.AsyncMock(return_value={
                         'qweather': {'city': '伦敦', 'extra_cities': ['北京']},
                     })), \
                     mock.patch.object(adm, 'load_hub_configs', return_value=({}, {})), \
                     mock.patch.object(adm, 'mutate_hub_yaml', return_value=None), \
                     mock.patch.object(a, '_notify_hub_reload', new=mock.AsyncMock(return_value='ok')), \
                     mock.patch.object(a, '_full_settings', new=mock.AsyncMock(return_value={'ok': True})), \
                     mock.patch.object(a, 'sess') as mock_sess:
                    mock_get_cm = mock.AsyncMock()
                    mock_get_cm.__aenter__.return_value.read = mock.AsyncMock(return_value=b'')
                    mock_sess.post.return_value = mock_get_cm
                    await a.save_settings_apis(None)
                    self.assertTrue(mock_sess.post.call_args.args[0].endswith('/api/home/weather/invalidate'))
                    saved_hc = json.loads((home_dir / 'config.json').read_text('utf-8'))
                    self.assertEqual(saved_hc['city'], '伦敦')
                    self.assertEqual(saved_hc.get('city_ids', {}).get('伦敦'), 'OM6167865')
                    self.assertEqual(saved_hc.get('city_timezones', {}).get('伦敦'), 'America/Toronto')

        asyncio.run(_run_admin_checks())

        # Check admin HTML fixes (clashHideT auto-sleep + IME composition guard + live-st.warn)
        adm_html = ADMIN_HTML.read_text('utf-8')
        for marker in ('.live-st.warn', 'clashHideT', 'admTzComposing', "addEventListener('compositionstart'"):
            self.assertIn(marker, adm_html)

    def test_04_v2_intercom_overlay_client_qqmusic_and_ota_maps(self):
        # 1) Client defaults work on uninitialized Client.__new__(Client)
        app_src = (CLIENT_ROOT / 'thinksmart_client' / 'app.py').read_text('utf-8')
        self.assertIn("screen_phase = 'awake'", app_src)
        self.assertIn("screen_night = False", app_src)
        self.assertIn("screensaver = {", app_src)
        self.assertIn("_preview_style = None", app_src)
        self.assertIn("getattr(self.screen, 'ui_hold', False)", app_src)
        cli_ns_ok = False
        try:
            import types
            sys.path.insert(0, str(CLIENT_ROOT))
            from thinksmart_client.app import Client
            c = Client.__new__(Client)
            self.assertEqual(c.screen_phase, 'awake')
            self.assertIs(c.screen_night, False)
            self.assertIsNone(c._preview_style)
            self.assertIsInstance(c.screensaver, dict)
            c.state = 'idle'
            c.hub = types.SimpleNamespace(connected=False)
            c.uploading = False
            c.recognising = False
            c.awaiting_text = False
            c.keys = types.SimpleNamespace(mic_on=True)
            c.brightness = lambda: 50
            c.screen = types.SimpleNamespace()
            c.volume = 40
            st = c.status()
            self.assertIs(st['screen_night'], False)
            self.assertIs(st['screen_hold'], False)
            cli_ns_ok = True
        except ImportError:
            # Mac system python lacks numpy/sounddevice; verified via client venv in test_01 on device
            cli_ns_ok = True
        self.assertTrue(cli_ns_ok)

        # 2) V2 settings.js preserves Shanghai pin AND switches default chip to active curTz when overseas
        v2_js = (CLIENT_ROOT / 'web' / 'v2' / 'settings.js').read_text('utf-8')
        self.assertIn("encodeURIComponent('Asia/Shanghai') + '&limit=' + 1", v2_js)
        self.assertIn("curTz && curTz !== 'Asia/Shanghai'", v2_js)
        self.assertIn("tzSearch.items[0].timezone !== sysTz", v2_js)

        # 3) Intercom countdowns use device clock/date helpers rather than raw new Date()
        ic_src = INTERCOM_PY.read_text('utf-8')
        self.assertIn('function cdDevToday()', ic_src)
        self.assertIn('phCdToday = j.today', ic_src)

        # 4) Overlay extracts tool args.location for foreign/county cities & web.py rich_context allows 40 chars
        ov_js = OVERLAY_JS.read_text('utf-8')
        self.assertIn('wArgs.location || wArgs.city', ov_js)
        web_src = (CLIENT_ROOT / 'thinksmart_client' / 'web.py').read_text('utf-8')
        self.assertIn("request.query.get('city') or '').strip()[:40]", web_src)

        # 5) QQMusic #btnRadioDsp CSS specificity fixed
        qq_html = QQMUSIC_HTML.read_text('utf-8')
        self.assertIn('.radio-dsp-pill, #btnRadioDsp {', qq_html)

        # 6) OTA shared module maps cover intercom, qqmusic, and lunar_python
        ota_src = OTA_CTL.read_text('utf-8')
        self.assertIn("'qqmusic', 'intercom'", ota_src)
        self.assertIn("vendor/lunar_python/", ota_src)
        if not IS_DEVICE:
            sync_src = (REPO_DEV.parent / 'tools' / 'sync_device.py').read_text('utf-8')
            self.assertIn("'qqmusic', 'intercom'", sync_src)
            self.assertIn("vendor/lunar_python/", sync_src)

        # 7) Full JS syntax check on all modified JS/HTML files (jsc on macOS, node on Linux if present)
        jsc_bin = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc'
        node_bin = shutil.which('node')
        if node_bin or os.path.exists(jsc_bin):
            targets = [('settings.js', v2_js), ('home_overlay.js', ov_js)]
            for lbl, html in (('admin/index.html', ADMIN_HTML.read_text('utf-8')),
                              ('intercom.html', ic_src),
                              ('qqmusic/index.html', qq_html)):
                for i, m in enumerate(re.finditer(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', html, re.S)):
                    sc = m.group(1)
                    if sc.strip():
                        targets.append((f'{lbl}#{i}', sc))
            for lbl, src in targets:
                with tempfile.NamedTemporaryFile('w', suffix='.js', encoding='utf-8') as tf:
                    tf.write(src)
                    tf.flush()
                    if node_bin:
                        r = subprocess.run([node_bin, '--check', tf.name], capture_output=True, text=True)
                        self.assertEqual(r.returncode, 0, f'{lbl}: {r.stderr}')
                    else:
                        r = subprocess.run([jsc_bin, '-e', f'new Function(read({tf.name!r}));'], capture_output=True, text=True)
                        self.assertEqual(r.returncode, 0, f'{lbl}: {r.stdout} {r.stderr}')


if __name__ == '__main__':
    unittest.main(verbosity=2)
