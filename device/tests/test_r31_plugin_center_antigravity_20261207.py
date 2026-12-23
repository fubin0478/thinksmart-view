#!/opt/thinksmart-addons/venv/bin/python
"""Regression tests for ThinkSmart View Plugin Switch Center (20 plugins / 5 groups, 2026-12-07)."""
from __future__ import annotations

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.dont_write_bytecode = True

HERE = pathlib.Path(__file__).resolve().parent
IS_REPO = (HERE.parent / 'home' / 'thinksmart-home.py').is_file()
DEV_DIR = HERE.parent if IS_REPO else None


def _resolve(installed: str, repo_rel: str) -> pathlib.Path:
    if IS_REPO and DEV_DIR is not None:
        p = DEV_DIR / repo_rel
        if p.exists():
            return p
    return pathlib.Path(installed)


def _load_mod(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


class PluginCenterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plugins_p = _resolve('/usr/local/bin/thinksmart_plugins.py', 'system/bin/thinksmart_plugins.py')
        cls.ctl_p = _resolve('/usr/local/sbin/thinksmart-plugin-ctl', 'system/sbin/thinksmart-plugin-ctl')
        cls.tp = _load_mod('thinksmart_plugins', cls.plugins_p)
        cls.ctl = _load_mod('thinksmart_plugin_ctl_mod', cls.ctl_p)

    def _with_tmp_cfg(self):
        td = tempfile.TemporaryDirectory()
        cfg = pathlib.Path(td.name) / 'plugins.json'
        old_env = os.environ.get('THINKSMART_PLUGINS_FILE')
        old_nosys = os.environ.get('TS_PLUGIN_CTL_NO_SYSTEMCTL')
        old_direct = os.environ.get('THINKSMART_PLUGIN_CTL_DIRECT')
        old_script = os.environ.get('THINKSMART_PLUGIN_CTL_SCRIPT')
        os.environ['THINKSMART_PLUGINS_FILE'] = str(cfg)
        os.environ['TS_PLUGIN_CTL_NO_SYSTEMCTL'] = '1'
        os.environ['THINKSMART_PLUGIN_CTL_DIRECT'] = '1'
        os.environ['THINKSMART_PLUGIN_CTL_SCRIPT'] = str(self.ctl_p)
        self.tp._CACHE.update({'path': '', 'sig': None, 'flags': None})

        def _cleanup():
            for k, v in (
                ('THINKSMART_PLUGINS_FILE', old_env),
                ('TS_PLUGIN_CTL_NO_SYSTEMCTL', old_nosys),
                ('THINKSMART_PLUGIN_CTL_DIRECT', old_direct),
                ('THINKSMART_PLUGIN_CTL_SCRIPT', old_script),
            ):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            self.tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
            td.cleanup()

        self.addCleanup(_cleanup)
        return cfg

    def test_01_catalog_presets_and_fail_open_defaults(self):
        cfg = self._with_tmp_cfg()
        self.assertEqual(len(self.tp.PLUGIN_SPECS), 20)
        self.assertEqual([g['id'] for g in self.tp.PLUGIN_GROUPS], ['services', 'toolbox', 'focus_sleep', 'family', 'accessories'])
        self.assertEqual(self.tp.PLUGIN_PRESETS, ())
        self.assertEqual(self.tp.PRESET_BY_ID, {})
        self.assertGreaterEqual(len(self.tp.CORE_LOCKED), 8)
        self.assertFalse(cfg.exists())

        all_ids = {s['id'] for s in self.tp.PLUGIN_SPECS}
        self.assertIn('muse', all_ids)
        self.assertIn('photos', all_ids)
        self.assertIn('tide', all_ids)
        self.assertNotIn('airplay', all_ids)
        self.assertEqual(self.tp.plugin_for_nav_page('photos'), 'photos')
        self.assertEqual(self.tp.plugin_for_nav_page('打开电子相框'), 'photos')
        for locked in ('qqmusic', 'messages', 'weather', 'calendar'):
            self.assertNotIn(locked, all_ids)
            self.assertTrue(self.tp.is_plugin_enabled(locked))

        # Fail-open for core plugins (muse, tide & remote_mic default OFF until explicitly enabled)
        flags = self.tp.effective_flags()
        self.assertEqual(set(flags.keys()), all_ids | set(self.tp.GROUP_ALIASES.keys()))
        self.assertFalse(flags['remote_mic'])
        self.assertFalse(flags['muse'])
        self.assertFalse(flags['tide'])
        self.assertFalse(flags['market'])
        self.assertTrue(all(v for k, v in flags.items() if k not in ('muse', 'tide', 'remote_mic', 'market')))
        self.assertEqual(self.tp.disabled_mcp_tools(), set())

        # Corrupt JSON preserves default flags cleanly
        cfg.write_text('{broken json', encoding='utf-8')
        self.tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
        bad_flags = self.tp.effective_flags()
        self.assertFalse(bad_flags['remote_mic'])
        self.assertFalse(bad_flags['muse'])
        self.assertFalse(bad_flags['tide'])
        self.assertFalse(bad_flags['market'])
        self.assertTrue(all(v for k, v in bad_flags.items() if k not in ('muse', 'tide', 'remote_mic', 'market')))

    def test_02_parent_cascade_group_aliases_and_redline_guard(self):
        cfg = self._with_tmp_cfg()

        # sleep works independently (qqmusic is permanently protected); toggling focus/sleep stays clean
        res = self.ctl.handle_request({'action': 'set', 'plugins': {'sleep': False, 'focus': True}})
        self.assertTrue(res['ok'])
        self.assertFalse(res['flags']['sleep'])
        self.assertTrue(res['flags']['focus'])
        self.assertTrue(res['flags']['focus_sleep'])

        # Always-on desktop/media features & presets are rejected cleanly
        for locked in ('qqmusic', 'messages', 'weather', 'calendar'):
            rej = self.ctl.handle_request({'action': 'set', 'plugins': {locked: False}})
            self.assertFalse(rej['ok'], f'{locked} must be locked & rejected')
            self.assertTrue(self.tp.is_plugin_enabled(locked))
        self.assertIn('thinksmart-qqmusic.service', self.tp.FORBIDDEN_UNITS)

        rej_pr = self.ctl.handle_request({'action': 'preset', 'preset': 'minimal'})
        self.assertFalse(rej_pr['ok'])
        self.assertEqual(res['presets'], [])

        # Group alias partial override: disable whole toolbox except calc
        res2 = self.ctl.handle_request({'action': 'set', 'plugins': {'toolbox': False, 'calc': True}})
        self.assertTrue(res2['ok'])
        self.assertTrue(res2['flags']['calc'])
        self.assertFalse(res2['flags']['dict'])
        self.assertFalse(res2['flags']['schedule'])
        self.assertFalse(res2['flags']['fx'])
        self.assertTrue(res2['flags']['toolbox'])

        # Disable remaining calc -> computed toolbox summary becomes False
        res3 = self.ctl.handle_request({'action': 'set', 'plugins': {'calc': False}})
        self.assertTrue(res3['ok'])
        self.assertFalse(res3['flags']['toolbox'])

        # Disable photos -> self.home.photos MCP tool disabled; re-enable restores it
        res_ph = self.ctl.handle_request({'action': 'set', 'plugins': {'photos': False}})
        self.assertTrue(res_ph['ok'])
        self.assertFalse(res_ph['flags']['photos'])
        self.assertIn('self.home.photos', self.tp.disabled_mcp_tools())
        res_ph_on = self.ctl.handle_request({'action': 'set', 'plugins': {'photos': True}})
        self.assertTrue(res_ph_on['ok'])
        self.assertNotIn('self.home.photos', self.tp.disabled_mcp_tools())

        # Legacy v1 disk migration: {"plugins": {"toolbox": false}} disables all 4 toolbox items
        cfg.write_text(json.dumps({'version': 1, 'plugins': {'toolbox': False}}), encoding='utf-8')
        self.tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
        migrated = self.tp.effective_flags()
        for k in ('calc', 'dict', 'schedule', 'fx', 'worldclock', 'tide', 'toolbox'):
            self.assertFalse(migrated[k], f'{k} must inherit legacy toolbox=False')
        # Legacy v1 {"plugins": {"toolbox": true}} keeps opt-in tide=False
        cfg.write_text(json.dumps({'version': 1, 'plugins': {'toolbox': True}}), encoding='utf-8')
        self.tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
        migrated_on = self.tp.effective_flags()
        self.assertTrue(migrated_on['calc'])
        self.assertFalse(migrated_on['tide'])

        # Unknown / core / forbidden names rejected cleanly
        for bad in ('thinksmart-mic', 'pipewire', 'wireplumber', 'weston', 'thinksmart-kiosk',
                    'thinksmart-client', 'xiaozhi-hub', 'thinksmart-home', 'thinksmart-admin',
                    'thinksmart-intercom-tunnel', 'home', 'display', 'voice', '__bogus__'):
            err = self.ctl.handle_request({'action': 'set', 'plugins': {bad: False}})
            self.assertFalse(err['ok'], f'{bad} must be rejected')

        # Every declared plugin unit must never overlap FORBIDDEN_UNITS
        for spec in self.tp.PLUGIN_SPECS:
            for u in spec['units']:
                self.assertNotIn(u, self.tp.FORBIDDEN_UNITS)

    def test_03_ctl_presets_persistence_and_serve_sock_cli(self):
        cfg = self._with_tmp_cfg()
        res = self.ctl.handle_request({
            'action': 'set',
            'plugins': {'tutor': False, 'monitor': False, 'study': False, 'toolbox': False, 'focus': False, 'sleep': True, 'checkins': False, 'countdown': False, 'intercom': False},
        })
        self.assertTrue(res['ok'])
        self.assertTrue(cfg.is_file())
        self.assertEqual([g['id'] for g in res['groups']], ['services', 'toolbox', 'focus_sleep', 'family', 'accessories'])
        self.assertEqual(res['presets'], [])
        self.assertTrue(all('group' in it for it in res['plugins']))
        for on_id in ('mihomo', 'sleep', 'alarms', 'focus_sleep'):
            self.assertTrue(res['flags'][on_id], f'{on_id} expected True')
        for off_id in ('tutor', 'monitor', 'study', 'calc', 'dict', 'schedule', 'fx', 'worldclock', 'tide', 'toolbox', 'focus', 'checkins', 'countdown', 'intercom'):
            self.assertFalse(res['flags'][off_id], f'{off_id} expected False')

        # Pipe JSON via serve-sock protocol (same wire protocol as systemd socket worker)
        proc = subprocess.run(
            [sys.executable, '-B', str(self.ctl_p), 'serve-sock'],
            input=b'{"action":"set","plugins":{"monitor":true,"toolbox":true}}\n',
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        out = json.loads(proc.stdout.decode('utf-8').strip())
        self.assertTrue(out['ok'])
        self.assertTrue(out['flags']['monitor'])
        self.assertTrue(out['flags']['calc'])
        self.assertTrue(out['flags']['fx'])

        # Oversized request rejected cleanly
        big = b'{"action":"status","pad":"' + (b'x' * 8500) + b'"}\n'
        proc_big = subprocess.run(
            [sys.executable, '-B', str(self.ctl_p), 'serve-sock'],
            input=big,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc_big.returncode, 0)
        self.assertFalse(json.loads(proc_big.stdout.decode('utf-8').strip())['ok'])

        # Direct async client wrapper
        st = asyncio.run(self.tp.call_plugin_ctl_async({'action': 'set', 'plugins': {'tutor': False, 'monitor': False, 'study': False, 'mihomo': False, 'sleep': False, 'focus': False}}))
        self.assertTrue(st['ok'])
        off = [s for s in self.tp.PLUGIN_SPECS if s['kind'] == 'service' and not st['raw_flags'][s['id']]]      # r109: 讲题不用时本来就不占，不算进省下的
        self.assertEqual(st['saved_est_mb'], sum(s['est_mb'] for s in off))
        self.assertGreater(st['saved_est_mb'], 90)
        self.assertFalse(self.tp.is_plugin_enabled('sleep'))
        self.assertFalse(self.tp.is_plugin_enabled('focus'))
        self.assertTrue(self.tp.is_plugin_enabled('alarms'))
        self.assertTrue(self.tp.is_plugin_enabled('qqmusic'))
        self.assertTrue(self.tp.is_plugin_enabled('messages'))
        self.assertTrue(self.tp.is_plugin_enabled('weather'))
        self.assertTrue(self.tp.is_plugin_enabled('calendar'))

        # Verify _query_unit_live handles arbitrary Key=Value line order from systemctl show
        from unittest import mock
        with mock.patch.dict(os.environ, {'TS_PLUGIN_CTL_NO_SYSTEMCTL': '0'}), \
             mock.patch.object(self.ctl, '_run_sys_cmd', return_value=(0, 'MainPID=0\nUnitFileState=enabled\nActiveState=active', '')), \
             mock.patch.object(self.ctl, '_proc_pss_mb', return_value=42.5):
            act, u_en, pss = self.ctl._query_unit_live('system', ('thinksmart-monitor.service',))
            self.assertTrue(act)
            self.assertTrue(u_en)
            self.assertIsNone(pss)

        with mock.patch.dict(os.environ, {'TS_PLUGIN_CTL_NO_SYSTEMCTL': '0'}), \
             mock.patch.object(self.ctl, '_run_sys_cmd', return_value=(0, 'MainPID=1234\nUnitFileState=enabled\nActiveState=active', '')), \
             mock.patch.object(self.ctl, '_proc_pss_mb', return_value=42.5):
            act, u_en, pss = self.ctl._query_unit_live('user', ('thinksmart-airplay.service',))
            self.assertTrue(act)
            self.assertTrue(u_en)
            self.assertEqual(pss, 42.5)

    def test_concurrent_plugin_changes_are_merged(self):
        self._with_tmp_cfg()
        if self.ctl.fcntl is None:
            self.skipTest('flock is used on the device')
        first_writing = threading.Event()
        second_started = threading.Event()
        second_finished = threading.Event()
        real_write = self.ctl._write_plugins_file

        def delayed_write(flags):
            if not first_writing.is_set():
                first_writing.set()
                self.assertTrue(second_started.wait(2))
                self.assertFalse(second_finished.wait(0.15))
            return real_write(flags)

        def turn_off_dictionary():
            second_started.set()
            try:
                return self.ctl.handle_request({'action': 'set', 'plugins': {'dict': False}})
            finally:
                second_finished.set()

        with mock.patch.object(self.ctl, '_write_plugins_file', side_effect=delayed_write), ThreadPoolExecutor(2) as pool:
            calc = pool.submit(self.ctl.handle_request, {'action': 'set', 'plugins': {'calc': False}})
            self.assertTrue(first_writing.wait(2))
            dictionary = pool.submit(turn_off_dictionary)
            self.assertTrue(calc.result(5)['ok'])
            self.assertTrue(dictionary.result(5)['ok'])
        self.assertFalse(self.tp.is_plugin_enabled('calc'))
        self.assertFalse(self.tp.is_plugin_enabled('dict'))

    def test_failed_service_change_restores_switches_and_services(self):
        self._with_tmp_cfg()
        operations = []

        def apply(spec, enabled):
            operations.append((spec['id'], enabled))
            if spec['id'] == 'monitor' and not enabled:
                return 'monitor stop failed'
            return None

        with mock.patch.object(self.ctl, '_apply_unit_state', side_effect=apply):
            state = self.ctl.handle_request({'action': 'set', 'plugins': {'tutor': False, 'monitor': False, 'calc': False}})
        self.assertFalse(state['ok'])
        self.assertEqual(operations, [('tutor', False), ('monitor', False), ('monitor', True), ('tutor', True)])
        self.assertTrue(state['flags']['calc'])
        self.assertTrue(state['flags']['monitor'])
        self.assertTrue(state['flags']['tutor'])

    def test_04_mcp_dynamic_tool_and_navigate_filtering(self):
        self._with_tmp_cfg()
        client_root = _resolve('/opt/thinksmart/client/current', 'xiaozhi-client')
        if str(client_root) not in sys.path:
            sys.path.insert(0, str(client_root))
        from thinksmart_client import bridge as bridge_mod, mcp as mcp_mod

        class _FakeClient:
            def __init__(self):
                self.nav_calls = []

            def navigate_screen(self, page='home', section=None, city=None, query=None):
                self.nav_calls.append(page)
                return {'success': True, 'page': page}

        fc = _FakeClient()

        # Default (all ON) -> full 25 tools
        r_all = asyncio.run(mcp_mod.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, fc))
        all_names = {t['name'] for t in r_all['result']['tools']}
        self.assertIn('self.server.status', all_names)
        self.assertIn('self.music.play', all_names)
        self.assertIn('self.study.focus', all_names)
        self.assertIn('self.alarm.create', all_names)
        self.assertEqual(len(all_names), len(mcp_mod.TOOLS))

        # Disable monitor, focus, sleep, alarms, fx
        self.ctl.handle_request({
            'action': 'set',
            'plugins': {'monitor': False, 'focus': False, 'sleep': False, 'alarms': False, 'fx': False},
        })
        r_flt = asyncio.run(mcp_mod.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, fc))
        flt_names = {t['name'] for t in r_flt['result']['tools']}
        for blocked in (
            'self.server.status',
            'self.study.focus', 'self.home.timer',
            'self.alarm.create', 'self.alarm.list', 'self.alarm.cancel',
            'self.alarm.snooze', 'self.alarm.set_volume', 'self.alarm.get_volume',
        ):
            self.assertNotIn(blocked, flt_names)
        self.assertIn('self.music.play', flt_names)
        self.assertEqual(len(flt_names), len(all_names) - 9)

        # Disabled pages blocked in navigate; locked always-on weather/music/messages navigate normally
        for pg in ('fx', 'timer', 'sleep', 'alarms'):
            r_nav = asyncio.run(mcp_mod.handle({
                'jsonrpc': '2.0', 'id': 10, 'method': 'tools/call',
                'params': {'name': 'self.screen.navigate', 'arguments': {'page': pg}},
            }, fc))
            self.assertIn('关闭', r_nav['result']['content'][0]['text'], f'{pg} should be blocked')
        self.assertEqual(fc.nav_calls, [])

        # Always-on pages + enabled calculator still navigate while toolbox is partially active
        for ok_pg in ('calculator', 'weather', 'music', 'messages'):
            r_ok = asyncio.run(mcp_mod.handle({
                'jsonrpc': '2.0', 'id': 11, 'method': 'tools/call',
                'params': {'name': 'self.screen.navigate', 'arguments': {'page': ok_pg}},
            }, fc))
            self.assertNotIn('关闭', r_ok['result']['content'][0]['text'])
        self.assertEqual(fc.nav_calls, ['calculator', 'weather', 'music', 'messages'])

        # study=False + focus=True degrades self.study.focus to /api/home/timer countdown
        self.ctl.handle_request({'action': 'set', 'plugins': {'study': False, 'focus': True}})
        from unittest import mock
        with mock.patch.object(bridge_mod, '_call_home_timer', return_value='{"ok":true}') as m_timer:
            out_foc = asyncio.run(bridge_mod.dispatch_ecosystem_tool('self.study.focus', {'action': 'start', 'minutes': 25}))
            self.assertEqual(out_foc, '{"ok":true}')
            m_timer.assert_called_once()
            self.assertEqual(m_timer.call_args[0][0]['action'], 'start')
            self.assertEqual(m_timer.call_args[0][0]['minutes'], 25)

    def test_05_syntax_and_regression_invariants(self):
        py_targets = [
            _resolve('/usr/local/bin/thinksmart_plugins.py', 'system/bin/thinksmart_plugins.py'),
            _resolve('/usr/local/sbin/thinksmart-plugin-ctl', 'system/sbin/thinksmart-plugin-ctl'),
            _resolve('/usr/local/bin/thinksmart-admin.py', 'admin/thinksmart-admin.py'),
            _resolve('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py'),
            _resolve('/usr/local/bin/thinksmart-intercom.py', 'intercom/thinksmart-intercom.py'),
            _resolve('/opt/thinksmart/client/current/thinksmart_client/plugins.py', 'xiaozhi-client/thinksmart_client/plugins.py'),
            _resolve('/opt/thinksmart/client/current/thinksmart_client/muse_api.py', 'xiaozhi-client/thinksmart_client/muse_api.py'),
            _resolve('/opt/thinksmart/client/current/thinksmart_client/app.py', 'xiaozhi-client/thinksmart_client/app.py'),
            _resolve('/opt/thinksmart/client/current/thinksmart_client/web.py', 'xiaozhi-client/thinksmart_client/web.py'),
            _resolve('/opt/thinksmart/client/current/thinksmart_client/mcp.py', 'xiaozhi-client/thinksmart_client/mcp.py'),
            _resolve('/opt/thinksmart/client/current/thinksmart_client/bridge.py', 'xiaozhi-client/thinksmart_client/bridge.py'),
        ]
        for p in py_targets:
            ast.parse(p.read_text(encoding='utf-8'), filename=str(p))

        apps = json.loads(_resolve('/usr/local/share/thinksmart-home/apps.json', 'home/web/apps.json').read_text(encoding='utf-8'))
        self.assertEqual(len(apps['apps']), 13)

        v2_html = _resolve('/opt/thinksmart/client/current/web/v2/index.html', 'xiaozhi-client/web/v2/index.html').read_text(encoding='utf-8')
        expected_secs = ['display', 'sound', 'net', 'voice', 'chat', 'weather', 'music', 'study', 'plugins', 'sys']
        self.assertEqual(re.findall(r'<button data-sec="(\w+)"', v2_html), expected_secs)
        self.assertEqual(re.findall(r'<section class="sec(?: on)?" data-sec="(\w+)"', v2_html), expected_secs)
        plg_sec = v2_html[v2_html.index('<section class="sec" data-sec="plugins">'):v2_html.index('<section class="sec" data-sec="sys">')]
        sys_sec = v2_html[v2_html.index('<section class="sec" data-sec="sys">'):]
        self.assertIn('id="pluginsBox"', plg_sec)
        self.assertNotIn('id="pluginsBox"', sys_sec)

        v2_css = _resolve('/opt/thinksmart/client/current/web/v2/app.css', 'xiaozhi-client/web/v2/app.css').read_text(encoding='utf-8')
        self.assertEqual(re.findall(r'\d+\.\d+px', v2_css), [])

        adm_html = _resolve('/usr/local/share/thinksmart-admin/index.html', 'admin/web/index.html').read_text(encoding='utf-8')
        self.assertIn('id="cfgPage-features"', adm_html)
        self.assertIn('data-plg-grp', adm_html)
        self.assertIn('applyAdminPluginViews', adm_html)
        self.assertNotIn('plgPresetGrid', adm_html)
        self.assertNotIn('data-plg-preset', adm_html)
        self.assertEqual(re.findall(r'\d+\.\d+px', adm_html), [])

        v2_set = _resolve('/opt/thinksmart/client/current/web/v2/settings.js', 'xiaozhi-client/web/v2/settings.js').read_text(encoding='utf-8')
        self.assertNotIn('plg-preset', v2_set)
        self.assertNotIn('快捷场景模板', v2_set)

        if IS_REPO and DEV_DIR is not None:
            adm_svc = (DEV_DIR / 'configs/systemd-system/thinksmart-admin.service').read_text(encoding='utf-8')
            self.assertIn('ADMIN_IDLE_EXIT_SEC=300', adm_svc)      # r109
            sock_txt = (DEV_DIR / 'configs/systemd-system/thinksmart-plugin-ctl.socket').read_text(encoding='utf-8')
            self.assertIn('/run/thinksmart-plugin-ctl.sock', sock_txt)
            self.assertTrue((DEV_DIR / 'configs/etc/sudoers.d/thinksmart-plugin-ctl').is_file())

        node_bin = shutil.which('node')
        if node_bin:
            js_targets = [
                _resolve('/opt/thinksmart/client/current/web/v2/settings.js', 'xiaozhi-client/web/v2/settings.js'),
                _resolve('/opt/thinksmart/client/current/web/v2/app.js', 'xiaozhi-client/web/v2/app.js'),
                _resolve('/usr/local/share/thinksmart-monitor/home_overlay.js', 'monitor/web/home_overlay.js'),
                _resolve('/usr/local/share/thinksmart-qqmusic/kiosk_overlay.js', 'qqmusic/web/kiosk_overlay.js'),
            ]
            for jp in js_targets:
                r = subprocess.run([node_bin, '--check', str(jp)], capture_output=True, text=True, timeout=15)
                self.assertEqual(r.returncode, 0, f'node --check failed for {jp}: {r.stderr}')

            for hp in (
                _resolve('/usr/local/share/thinksmart-admin/index.html', 'admin/web/index.html'),
                _resolve('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html'),
            ):
                src = hp.read_text(encoding='utf-8')
                for idx, body in enumerate(re.findall(r'<script[^>]*>([\s\S]*?)</script>', src)):
                    if not body.strip():
                        continue
                    with tempfile.NamedTemporaryFile('w', suffix='.js', encoding='utf-8', delete=False) as tf:
                        tf.write(body)
                        tmp_js = tf.name
                    try:
                        r = subprocess.run([node_bin, '--check', tmp_js], capture_output=True, text=True, timeout=15)
                        self.assertEqual(r.returncode, 0, f'inline JS {hp.name}#{idx} syntax err: {r.stderr}')
                    finally:
                        try:
                            os.unlink(tmp_js)
                        except OSError:
                            pass


if __name__ == '__main__':
    unittest.main(verbosity=2)
