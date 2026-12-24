#!/opt/thinksmart/client/current/.venv/bin/python
"""r69 (Antigravity, 2026-12-14): Deep audit fixes & end-to-end hardening across Muse ecosystem."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

try:
    import aiohttp
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:
    aiohttp = None
    aiohttp_web = None
    TestClient = None
    TestServer = None

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
SYS_SBIN = (DEV_DIR / 'system' / 'sbin') if IS_REPO else Path('/usr/local/sbin')
KIOSK_DIR = (DEV_DIR / 'kiosk') if IS_REPO else Path('/usr/local/bin')
CLIENT_ROOT = (
    (DEV_DIR / 'xiaozhi-client')
    if IS_REPO
    else (
        Path('/opt/thinksmart/client/1.0.0-self')
        if Path('/opt/thinksmart/client/1.0.0-self').is_dir()
        else Path('/opt/thinksmart/client/current')
    )
)
HUB_ROOT = (
    (DEV_DIR / 'xiaozhi-hub' / 'main' / 'xiaozhi-server')
    if IS_REPO
    else Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server')
)
HOME_PY = (DEV_DIR / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
MONITOR_PY = (DEV_DIR / 'monitor' / 'thinksmart-monitor.py') if IS_REPO else Path('/usr/local/bin/thinksmart-monitor.py')
DISPLAY_PY = (DEV_DIR / 'kiosk' / 'thinksmart_display.py') if IS_REPO else Path('/usr/local/bin/thinksmart_display.py')
HOME_HTML = (DEV_DIR / 'home' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-home/index.html')
STUDY_JS = (DEV_DIR / 'home' / 'web' / 'study_tools.js') if IS_REPO else Path('/usr/local/share/thinksmart-home/study_tools.js')
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')
COMMANDS_D = (DEV_DIR / 'configs' / 'etc' / 'musegadget' / 'commands.d') if IS_REPO else Path('/etc/musegadget/commands.d')
GUIDE_MD = (DEV_DIR / 'configs' / 'etc' / 'musegadget' / 'device_guide.md') if IS_REPO else Path('/etc/musegadget/device_guide.md')
SYSTEMD_DIR = (DEV_DIR / 'configs' / 'systemd-system') if IS_REPO else Path('/etc/systemd/system')
VOICE_SBIN = (DEV_DIR / 'system' / 'sbin' / 'thinksmart-muse-voice') if IS_REPO else Path('/usr/local/sbin/thinksmart-muse-voice')
MUSE_RUN_SBIN = (DEV_DIR / 'system' / 'sbin' / 'thinksmart-muse-run') if IS_REPO else Path('/usr/local/sbin/thinksmart-muse-run')

for _p in (str(SYS_BIN), str(KIOSK_DIR), str(CLIENT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class PolicyDisplayMonitorHookTests(unittest.TestCase):
    def test_policy_float_lux_quiet_dnd_and_balanced_widgets(self):
        import thinksmart_muse_policy as mp

        with tempfile.TemporaryDirectory() as td:
            pol_p = Path(td) / 'policy.json'
            self.assertEqual(mp.DEFAULT_PROACTIVE_REPORTS['late_night_lux'], 1.5)
            saved = mp.save_policy({'proactive_reports': {'late_night_lux': 0.5}}, path=pol_p)
            self.assertEqual(saved['proactive_reports']['late_night_lux'], 0.5)
            for bad_lux in (0.1, 501.0, float('nan'), True, 'bad'):
                with self.assertRaises(ValueError):
                    mp.save_policy({'proactive_reports': {'late_night_lux': bad_lux}}, path=pol_p)

            class FakeQuietClient:
                screen_phase = 'blank'
                screen_night = True
                _active_scene = {'name': 'quiet'}
                _quiet_until = time.monotonic() + 180.0

            fc = FakeQuietClient()
            day_pol = {'permissions': {}, 'night_dnd': {'enabled': True, 'start_hour': 23, 'end_hour': 7, 'respect_screen_off': True, 'allow_urgent': True}, 'proactive_reports': {}}
            dt_day = datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc)
            res_ign = mp.evaluate_dnd(fc, policy=day_pol, now_dt=dt_day, ignore_screen=True)
            self.assertTrue(res_ign['active'])
            self.assertEqual(res_ign['reason'], 'quiet_scene')
            self.assertFalse(res_ign['screen_sleeping'])

            class FakeGoodnightClient:
                screen_phase = 'saver'
                screen_night = False
                _active_scene = {'name': 'goodnight'}
                _quiet_until = 0.0

            gn_c = FakeGoodnightClient()
            res_gn = mp.evaluate_dnd(gn_c, policy=day_pol, now_dt=dt_day, ignore_screen=False)
            self.assertTrue(res_gn['active'])
            self.assertTrue(res_gn['goodnight_scene'])
            self.assertTrue(res_gn['silent'])
            self.assertEqual(res_gn['reason'], 'goodnight_scene')
            res_gn_u = mp.evaluate_dnd(gn_c, urgent=True, policy=day_pol, now_dt=dt_day, ignore_screen=False)
            self.assertFalse(res_gn_u['silent'])
            self.assertEqual(res_gn_u['reason'], 'urgent_override')

            nested = '前缀 [[hatch_widget:{"a":[1,2,{"b":[3,4]}],"s":"escaped ] bracket"}]] 正文回复'
            cleaned_w, had_w = mp.strip_hatch_widgets(nested)
            self.assertTrue(had_w)
            self.assertIn('前缀', cleaned_w)
            self.assertIn('正文回复', cleaned_w)
            self.assertNotIn('hatch_widget', cleaned_w)

    def test_display_screen_on_fallback(self):
        td = _load_mod('thinksmart_display_r69', DISPLAY_PY)

        with tempfile.TemporaryDirectory() as tdir:
            tp = Path(tdir)
            hint_p = tp / 'hint.json'
            mode_p = tp / 'mode.json'
            als_p = tp / 'als'
            bl_p = tp / 'missing_bl'
            als_p.write_text('10.0', encoding='utf-8')
            mode_p.write_text(json.dumps({'auto': False}), encoding='utf-8')

            async def _mk():
                return td.DisplayControl(hint=hint_p, mode=mode_p, als=als_p, backlight=bl_p)

            ctl = asyncio.run(_mk())
            hint_p.write_text(json.dumps({'dim': True}), encoding='utf-8')
            snap_dim, _ = ctl._snapshot_with_hint()
            hint_p.write_text(json.dumps({'dim': False}), encoding='utf-8')
            snap_on, _ = ctl._snapshot_with_hint()
        self.assertFalse(snap_dim['screen_on'])
        self.assertTrue(snap_on['screen_on'])

    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_monitor_badge_inline_fields(self):
        mon_mod = _load_mod('thinksmart_monitor_r69', MONITOR_PY)
        with tempfile.TemporaryDirectory() as td:
            assets_p = Path(td)
            (assets_p / 'servers.json').write_text(json.dumps([{'id': 1, 'name': '东京VPS'}, {'id': 2, 'name': '家用NAS'}]), encoding='utf-8')
            (assets_p / 'traffic.json').write_text('{}', encoding='utf-8')

            async def _run_mon():
                mon = mon_mod.Monitor(assets_p, state_dir=assets_p, auto_discover=False)
                mon.servers = [{'id': 1, 'name': '东京VPS', 'alive': False}, {'id': 2, 'name': '家用NAS', 'alive': True}]
                mon.received_at = time.monotonic()
                return mon.compute_badge()

            badge = asyncio.run(_run_mon())
        self.assertTrue(badge['bad'])
        self.assertIn('东京VPS', badge['offline_names'])
        self.assertIn('alert_kind', badge)
        self.assertIn('probe_fresh', badge)

    def test_muse_hook_strict_json_fail_fast_fail_closed_and_descriptors(self):
        hook = _load_mod('thinksmart_muse_hook_r69', SYS_BIN / 'thinksmart-muse-hook')
        # Strict JSON rejects NaN/Infinity
        with mock.patch.object(sys, 'stdin', io.StringIO('{"volume": NaN}')):
            with self.assertRaises(ValueError):
                hook._read_stdin_json()

        # _post_local_json fails fast with st == 0 when hook.sock missing and THINKSMART_CLIENT_HTTP unset
        env_no_http = {k: v for k, v in os.environ.items() if k != 'THINKSMART_CLIENT_HTTP'}
        with mock.patch.object(hook, 'DEFAULT_HOOK_SOCK', '/nonexistent/hook_r69.sock'), \
                mock.patch.dict(os.environ, env_no_http, clear=True):
            st_off, out_off = hook._post_local_json('/api/voice/say', {'text': 'hi'})
            self.assertEqual(st_off, 0)
            self.assertIn('unavailable', out_off['error'])

        # _cmd_notify does NOT mark logged=True when client returns st == 0
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(hook, '_post_local_json', return_value=(0, {'ok': False, 'error': 'offline'})), \
                    mock.patch.object(hook, '_plugin_enabled', return_value=True), \
                    mock.patch.object(hook, '_append_inbox') as log_mock:
                rc, out = hook._cmd_notify({'text': '测试离线不落盘'})
                self.assertEqual(rc, 1)
                self.assertFalse(out['ok'])
                self.assertFalse(out['logged'])
                log_mock.assert_not_called()

            # _cmd_music forwards sleep_minutes/sleep_until & bounded _cmd_schedule rejects huge grid
            with mock.patch.object(hook, '_post_local_json', return_value=(200, {'ok': True})) as post_mock, \
                    mock.patch.object(hook, '_plugin_enabled', return_value=True):
                rc_m, _ = hook._SUBCMDS['device_music']({'action': 'play', 'query': '夜曲', 'sleep_minutes': 20, 'sleep_until': '23:00'})
                self.assertEqual(rc_m, 0)
                self.assertEqual(post_mock.call_args[0][1]['sleep_minutes'], 20)
                self.assertEqual(post_mock.call_args[0][1]['sleep_until'], '23:00')

                huge_grid = {'1': ['数学'] * 1200}
                rc_g, out_g = hook._SUBCMDS['home_schedule']({'action': 'import_grid', 'kid': 'kid1', 'grid': huge_grid})
                self.assertEqual(rc_g, 1)
                self.assertFalse(out_g['ok'])

                rc_c0, _ = hook._SUBCMDS['home_checkin']({'action': 'update', 'id': 'c1', 'cyc': 'daily', 'days': 0})
                self.assertEqual(rc_c0, 0)
                self.assertEqual(post_mock.call_args[0][1]['days'], 0)
                rc_cc, _ = hook._SUBCMDS['home_checkin']({'action': 'update', 'id': 'c1', 'cyc': 'course', 'days': 0})
                self.assertEqual(rc_cc, 1)
                rc_c1, _ = hook._SUBCMDS['home_checkin']({'action': 'update', 'id': 'c1', 'cyc': 'daily', 'days': 1})
                self.assertEqual(rc_c1, 1)

        # _cmd_time returns date & weekday_cn
        rc_t, out_t = hook._cmd_time({})
        self.assertEqual(rc_t, 0)
        self.assertIn('date', out_t)
        self.assertIn('weekday_cn', out_t)

        # Descriptors checks
        m_desc = json.loads((COMMANDS_D / 'thinksmart.device.music.json').read_text('utf-8'))
        s_desc = json.loads((COMMANDS_D / 'thinksmart.device.scene.json').read_text('utf-8'))
        n_desc = json.loads((COMMANDS_D / 'thinksmart.device.navigate.json').read_text('utf-8'))
        self.assertEqual(m_desc['timeout_ms'], 20000)
        self.assertEqual(s_desc['timeout_ms'], 20000)
        self.assertIn('schedule', n_desc['required']['page']['description'])
        self.assertIn('schedule', n_desc['optional']['query']['description'])


class ClientHooksVoiceProactiveTests(unittest.TestCase):
    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_music_display_schedule_checkin_scene_hooks_and_web_routes(self):
        try:
            from thinksmart_client import bridge as _bridge, web as client_web
        except (ImportError, OSError) as exc:
            self.skipTest(f'thinksmart_client runtime unavailable: {exc}')

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                pol_p = td_p / 'pol.json'
                pol = client_web.muse_api._muse_policy()
                assert pol is not None
                pol.save_policy({'permissions': {k: True for k in pol.PERMISSION_IDS}, 'night_dnd': {'enabled': False}}, path=pol_p)
                plg_state = {'muse': True, 'qqmusic': True, 'alarms': True, 'schedule': True, 'checkins': True}

                async def _mock_music_app():
                    app = aiohttp_web.Application()

                    async def st_ep(_req):
                        return aiohttp_web.json_response({'ok': True, 'playing': True, 'play_mode': 'single', 'sleep': {'remaining': 120}})

                    app.router.add_get('/api/music/status', st_ep)
                    app.router.add_post('/api/music/fav', lambda _r: aiohttp_web.json_response({'ok': False, 'error': '未登录QQ音乐'}, status=401))
                    return app

                sched_state = {
                    'kids': [
                        {'id': 'kid1', 'name': '小明', 'periods': 7, 'am_periods': 4, 'has_sat': False, 'grid': {**{str(d): [''] * 9 for d in range(1, 7)}, '1': ['语文', '数学'] + [''] * 7}},
                        {'id': 'kid2', 'name': '小红', 'periods': 6, 'am_periods': 4, 'has_sat': False, 'grid': {**{str(d): [''] * 9 for d in range(1, 7)}, '1': ['英语'] + [''] * 8}},
                    ]
                }
                checkins_state = {
                    'today': '2026-12-14',
                    'done': 0,
                    'total': 1,
                    'pending': 1,
                    'due_now': 1,
                    'items': [
                        {'id': 'c1', 'title': '维生素', 'who': '大宝', 'cat': 'med', 'enabled': True, 'active_today': True, 'times': ['08:30']},
                        {'id': 'c2', 'title': '停用钙片', 'who': '大宝', 'cat': 'med', 'enabled': False, 'active_today': True, 'times': ['08:00']},
                    ],
                    'today_log': {},
                    'due_map': {'c1|08:30': True},
                }

                async def _mock_home_app():
                    app = aiohttp_web.Application()

                    async def h_sched(req):
                        if req.method == 'GET':
                            return aiohttp_web.json_response({'ok': True, **sched_state})
                        body = await req.json()
                        act = body.get('action')
                        kd = sched_state['kids'][0 if body.get('kid', 'kid1') == 'kid1' else 1]
                        if act == 'set_cell':
                            kd['grid'].setdefault(str(body['day']), [''] * 9)[int(body['period'])] = body.get('subject', '')
                        elif act == 'update_kid':
                            for k in ('periods', 'am_periods', 'has_sat', 'grid', 'name'):
                                if k in body:
                                    kd[k] = body[k]
                        return aiohttp_web.json_response({'ok': True, **sched_state})

                    async def h_chk(req):
                        if req.method == 'GET':
                            return aiohttp_web.json_response({'ok': True, **checkins_state})
                        body = await req.json()
                        if body.get('action') == 'punch':
                            checkins_state['today_log'][f"{body['id']}|{body['slot']}"] = '08:35'
                            checkins_state['done'] = 1
                        return aiohttp_web.json_response({'ok': True, **checkins_state})

                    app.router.add_get('/api/home/schedules', h_sched)
                    app.router.add_post('/api/home/schedules', h_sched)
                    app.router.add_get('/api/home/checkins', h_chk)
                    app.router.add_post('/api/home/checkins', h_chk)
                    app.router.add_get('/api/home/weather', lambda _r: aiohttp_web.json_response({'ok': True, 'city': '呼和浩特', 'now': {'text': '晴', 'temp': '5'}}))
                    return app

                m_srv = TestServer(await _mock_music_app())
                h_srv = TestServer(await _mock_home_app())
                await m_srv.start_server()
                await h_srv.start_server()
                calls: list[tuple[str, object]] = []

                class FakeClient:
                    cfg = {'port': 8090}
                    state = 'idle'
                    screen_phase = 'blank'
                    screen_night = False
                    volume = 60
                    keys = types.SimpleNamespace(mic_on=True)
                    ptt_held = False
                    events = types.SimpleNamespace(queues=set(), publish=lambda *_a: None)
                    screen = types.SimpleNamespace(blank_now=lambda: calls.append(('blank_now', None)), poke=lambda: calls.append(('poke', None)))
                    voice = types.SimpleNamespace(status=lambda: {'ok': True})

                    async def control_display(self, **kw):
                        calls.append(('control_display', kw))
                        if kw.get('power') == 'on':
                            self.screen_phase = 'awake'
                        return {'power': self.screen_phase}

                    async def preview_screensaver(self, style='classic'):
                        calls.append(('preview_screensaver', (style, self.screen_phase)))
                        self.screen_phase = 'saver'
                        return {'phase': 'saver', 'style': style, 'night': False}

                    async def wake_screensaver(self):
                        calls.append(('wake_screensaver', None))

                    async def device_volume(self):
                        return self.volume

                    async def set_volume(self, v, src=''):
                        self.volume = v
                        calls.append(('set_volume', (v, src)))
                        return v

                    async def say_internal(self, text, tag='', from_duck=False):
                        calls.append(('say', (text, tag)))
                        return True

                    async def create_alarm(self, **kw):
                        calls.append(('create_alarm', kw))
                        return {'id': 1, **kw}

                    def cancel_internal_say(self, *args):
                        calls.append(('cancel_say', args))
                        return 0

                    async def end(self, *_a):
                        pass

                    async def abort(self, *_a):
                        pass

                    async def ptt_start(self, *_a):
                        pass

                    async def ptt_stop(self, *_a):
                        pass

                fc = FakeClient()
                def _fake_dispatch(name, args):
                    if name == 'self.music.control' and (args or {}).get('action') == 'fav':
                        return json.dumps({'ok': False, 'error': '未登录QQ音乐'})
                    return json.dumps({'ok': True, 'name': name, 'args': args})

                try:
                    with mock.patch.dict(os.environ, {
                        'THINKSMART_MUSE_POLICY_FILE': str(pol_p),
                        'THINKSMART_HOME_URL': f'http://127.0.0.1:{h_srv.port}',
                        'THINKSMART_QQMUSIC_URL': f'http://127.0.0.1:{m_srv.port}',
                    }), \
                            mock.patch.object(client_web._plugins, 'is_plugin_enabled', side_effect=lambda p: plg_state.get(p, True)), \
                            mock.patch.object(_bridge, 'dispatch_ecosystem_tool', side_effect=_fake_dispatch):
                        pol.invalidate_cache()
                        hk_app = client_web.make_muse_hook_app(fc)
                        async with TestClient(TestServer(hk_app)) as hk:
                            # 1. device.music status exposes mode & sleep; invalid ambient & sleep_timer 400; fav 400
                            ms = await hk.post('/device/music', json={'action': 'status'})
                            self.assertEqual(ms.status, 200)
                            msj = await ms.json()
                            self.assertEqual(msj['mode'], 'single')
                            self.assertEqual((await hk.post('/device/music', json={'action': 'ambient', 'ambient': 'thunder'})).status, 400)
                            self.assertEqual((await hk.post('/device/music', json={'action': 'sleep_timer'})).status, 400)
                            self.assertEqual((await hk.post('/device/music', json={'action': 'fav'})).status, 400)

                            # 2. device.display powers on before previewing classic saver when screen was blank
                            dd = await hk.post('/device/display', json={'screensaver': 'classic'})
                            self.assertEqual(dd.status, 200)
                            self.assertIn(('preview_screensaver', ('classic', 'awake')), calls)

                            # 3. home.schedule Sunday list 200, auto-expand periods & has_sat, ambiguous kid 409
                            s_sun = await hk.post('/home/schedule', json={'action': 'list', 'kid': '小明', 'day': '周日'})
                            self.assertEqual(s_sun.status, 200)
                            s_sun_j = await s_sun.json()
                            self.assertEqual(s_sun_j['summary'], '周日无课')
                            self.assertEqual(s_sun_j['kids'][0]['grid'], {'7': []})
                            self.assertEqual((await hk.post('/home/schedule', json={'action': 'list', 'kid': '小'})).status, 409)
                            s_sat = await hk.post('/home/schedule', json={'action': 'set_cell', 'kid': '小明', 'day': '周六', 'period': 8, 'subject': '奥数'})
                            self.assertEqual(s_sat.status, 200)
                            self.assertEqual(sched_state['kids'][0]['periods'], 8)
                            self.assertTrue(sched_state['kids'][0]['has_sat'])

                            # 4. home.checkin fuzzy slot '早' -> '08:30', disabled 400, bad update times 400, daily days=0 OK
                            cp = await hk.post('/home/checkin', json={'action': 'punch', 'keyword': '维生素', 'slot': '早'})
                            self.assertEqual(cp.status, 200)
                            self.assertEqual((await cp.json())['slot'], '08:30')
                            self.assertEqual((await hk.post('/home/checkin', json={'action': 'punch', 'id': 'c2'})).status, 400)
                            self.assertEqual((await hk.post('/home/checkin', json={'action': 'update', 'id': 'c1', 'times': ['25:99']})).status, 400)
                            self.assertEqual((await hk.post('/home/checkin', json={'action': 'update', 'id': 'c1', 'cyc': 'daily', 'days': 0})).status, 200)

                            # 5. device.scene validation before mutation & 3-mode scene parameter transitions
                            bad_sc = await hk.post('/device/scene', json={'scene': 'quiet', 'minutes': -5})
                            self.assertEqual(bad_sc.status, 400)
                            gn = await hk.post('/device/scene', json={'scene': 'goodnight', 'minutes': 15, 'sound': '雨声', 'volume': 28})
                            self.assertEqual(gn.status, 200)
                            self.assertEqual(fc.volume, 28)

                            qu = await hk.post('/device/scene', json={'scene': 'quiet', 'minutes': 5})
                            self.assertEqual(qu.status, 200)
                            self.assertEqual(fc.volume, 0)
                            self.assertIn(('cancel_say', ('muse-notify',)), calls)

                            gn2 = await hk.post('/device/scene', json={'scene': 'goodnight', 'minutes': 15, 'sound': '雨声'})
                            self.assertEqual(gn2.status, 200)
                            self.assertEqual(fc.volume, 25)

                            calls.clear()
                            nm = await hk.post('/device/scene', json={'scene': 'normal'})
                            self.assertEqual(nm.status, 200)
                            self.assertEqual(fc.volume, 60)
                            self.assertIn(('control_display', {'power': 'on', 'auto_brightness': True}), calls)

                            fc.volume = 0
                            fc._active_scene = {'name': 'normal', 'since': 0, 'prev_volume': None}
                            nm2 = await hk.post('/device/scene', json={'scene': '正常模式'})
                            self.assertEqual(nm2.status, 200)
                            self.assertEqual(fc.volume, 55)

                        # 6. client web POST /api/muse/scene & timer default label
                        with mock.patch.object(client_web, '_make_client_display', return_value=None):
                            w_app = client_web.make_app(fc, display_ctl=None)
                            async with TestClient(TestServer(w_app)) as wc:
                                hdr = {'Host': '127.0.0.1:8090', 'Origin': 'http://127.0.0.1:8090'}
                                rs = await wc.post('/api/muse/scene', json={'scene': 'normal'}, headers=hdr)
                                self.assertEqual(rs.status, 200)
                                self.assertEqual((await rs.json())['scene'], 'normal')
                                ra = await wc.post('/api/alarms/create', json={'kind': 'timer', 'minutes': 3}, headers=hdr)
                                self.assertEqual(ra.status, 200)
                                self.assertEqual((await ra.json())['item']['label'], '倒计时')
                finally:
                    await h_srv.close()
                    await m_srv.close()

        asyncio.run(_run())

    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_proactive_reporter_optimizations_and_persistence(self):
        from thinksmart_client import muse_api, muse_proactive

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                pol_p = td_p / 'pol.json'
                sent_p = td_p / 'proactive_sent.json'
                pol = muse_api._muse_policy()
                assert pol is not None
                pol.save_policy({
                    'proactive_reports': {
                        'enabled': True, 'missed_alarm': True, 'overdue_checkin': True,
                        'overdue_minutes': 20, 'server_offline': True,
                        'late_night_light': True, 'late_night_hour': 22, 'late_night_lux': 1.5,
                    },
                }, path=pol_p)

                pushes: list[tuple[str, str]] = []
                state_hits = [0]

                async def _mock_home():
                    app = aiohttp_web.Application()
                    app.router.add_get('/api/home/checkins', lambda _r: aiohttp_web.json_response({
                        'ok': True,
                        'today': '2026-12-14',
                        'items': [
                            {'id': 'c1', 'title': '益生菌', 'who': '大宝', 'enabled': True, 'active_today': True, 'times': ['08:00']},
                            {'id': 'c2', 'title': '跳绳', 'who': '二宝', 'enabled': True, 'active_today': True, 'times': ['08:10']},
                        ],
                        'today_log': {},
                        'due_map': {'c1|08:00': True, 'c2|08:10': True},
                    }))
                    return app

                async def _mock_mon():
                    app = aiohttp_web.Application()
                    app.router.add_get('/api/badge', lambda _r: aiohttp_web.json_response({
                        'ok': True, 'bad': True, 'text': '1离线', 'offline_names': ['美国节点'], 'alert_kind': 'offline', 'probe_fresh': True,
                    }))

                    async def _st(_r):
                        state_hits[0] += 1
                        return aiohttp_web.json_response({'servers': []})

                    app.router.add_get('/api/state', _st)
                    return app

                h_srv = TestServer(await _mock_home())
                m_srv = TestServer(await _mock_mon())
                await h_srv.start_server()
                await m_srv.start_server()
                try:
                    fc = types.SimpleNamespace(display=types.SimpleNamespace(snapshot=lambda: {'lux': 3.2}))

                    async def fake_push(_cli, txt: str, *, category: str = 'report', **_kw):
                        pushes.append((category, txt))
                        return 200, {'ok': True}

                    with mock.patch.dict(os.environ, {'THINKSMART_MUSE_POLICY_FILE': str(pol_p), 'THINKSMART_MUSE_PROACTIVE_SENT': str(sent_p)}), \
                            mock.patch.object(muse_proactive.plugins, 'is_plugin_enabled', return_value=True), \
                            mock.patch.object(muse_proactive.muse_api, 'push_report', side_effect=fake_push):
                        pol.invalidate_cache()
                        rep = muse_proactive.MuseProactiveReporter(fc, home_url=f'http://127.0.0.1:{h_srv.port}', monitor_url=f'http://127.0.0.1:{m_srv.port}')
                        # 1. timer label & started fallback persisted to proactive_sent.json
                        self.assertTrue(await rep.notify_missed_alarm([{'id': 9, 'kind': 'timer'}], 1797100123.0))
                        self.assertIn('倒计时', pushes[-1][1])
                        rep2 = muse_proactive.MuseProactiveReporter(fc, home_url=f'http://127.0.0.1:{h_srv.port}', monitor_url=f'http://127.0.0.1:{m_srv.port}')
                        self.assertFalse(await rep2.notify_missed_alarm([{'id': 9, 'kind': 'timer'}], 1797100123.0))

                        # 2. batched checkins + inline monitor offline_names (0 calls to /api/state)
                        rep._last_push_mono = 0.0
                        async with aiohttp.ClientSession() as sess:
                            self.assertEqual(await rep.check_overdue_checkins(sess, datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)), 2)
                            self.assertIn('共 2 项', pushes[-1][1])
                            self.assertEqual(await rep.check_monitor_alert(sess), 1)
                            self.assertEqual(state_hits[0], 0)
                            self.assertIn('美国节点', pushes[-1][1])

                        # 3. late_night_hour window (22 & 0) & lux 1-decimal formatting (< 10)
                        rep._last_push_mono = 0.0
                        rep._light_hits = 0
                        dt_night22 = datetime(2026, 12, 14, 22, 30, tzinfo=timezone.utc)
                        self.assertEqual(await rep.check_late_night_light(dt_night22), 0)
                        self.assertEqual(await rep.check_late_night_light(dt_night22), 1)
                        self.assertIn('3.2 lux', pushes[-1][1])
                        rep._last_push_mono = 0.0
                        rep._light_hits = 0
                        dt_mid = datetime(2026, 12, 14, 0, 30, tzinfo=timezone.utc)
                        with mock.patch.object(rep, '_policy_cfg', return_value={'enabled': True, 'late_night_light': True, 'late_night_hour': 0, 'late_night_lux': 1.5}):
                            self.assertEqual(await rep.check_late_night_light(dt_mid), 0)
                            self.assertEqual(await rep.check_late_night_light(dt_mid), 1)
                            self.assertIn('00:00', pushes[-1][1])
                        await rep.aclose()
                        await rep2.aclose()
                finally:
                    await m_srv.close()
                    await h_srv.close()

        asyncio.run(_run())

    def test_voice_and_hub_bridge_balanced_widget_strip(self):
        v_src = VOICE_SBIN.read_text('utf-8')
        for marker in ('cur_resp_id', 'attempt_conn_task', 'cur_state[0] = "listening"'):
            self.assertIn(marker, v_src)
        if str(HUB_ROOT) not in sys.path:
            sys.path.insert(0, str(HUB_ROOT))
        try:
            from core.agent import muse_bridge as mb
        except Exception:
            # Verify source directly if optional hub deps absent
            mb_src = (HUB_ROOT / 'core' / 'agent' / 'muse_bridge.py').read_text('utf-8')
            self.assertIn('def _strip_hatch_widgets', mb_src)
            return
        res = mb.clean_for_display('前缀 [[hatch_widget:{"nested":[[1,2]],"text":"]"}]]')
        self.assertEqual(res, '前缀')
        self.assertIn('手机 Muse App', mb.clean_for_display('[[hatch_widget:{"k":[1]}]]'))


class HomeAdminAndUiContractTests(unittest.TestCase):
    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_home_countdown_strict_id_checkin_cat_and_scene_proxy(self):
        hm = _load_mod('thinksmart_home_r69', HOME_PY)

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                plg_p = td_p / 'plugins.json'
                plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True, 'countdown': True, 'checkins': True, 'schedule': True}}), encoding='utf-8')
                fake_c = aiohttp_web.Application()
                reconn_state = {'busy': False}
                fake_c.router.add_post('/api/muse/scene', lambda _r: aiohttp_web.json_response({'ok': True, 'scene': 'normal'}))

                async def c_reconn(_r):
                    if reconn_state['busy']:
                        return aiohttp_web.json_response({'ok': False, 'busy': True, 'retry_after': 9, 'error': '刚发起重连'}, status=429)
                    return aiohttp_web.json_response({'ok': True, 'note': '已发起重新连接'})

                fake_c.router.add_post('/api/muse/reconnect', c_reconn)
                c_srv = TestServer(fake_c)
                await c_srv.start_server()
                try:
                    with mock.patch.dict(os.environ, {'THINKSMART_PLUGINS_FILE': str(plg_p), 'HOME_CLIENT_URL': f'http://127.0.0.1:{c_srv.port}'}), \
                            mock.patch.object(hm, 'CLIENT_API', f'http://127.0.0.1:{c_srv.port}'):
                        h_app = hm.make_app(hm.Inbox(td_p / 'msg.json'), hm.CountdownStore(td_p / 'cd.json'))
                        async with TestClient(TestServer(h_app)) as cli:
                            hdr = {'Host': '127.0.0.1:8095'}
                            tool_hdr = {'Host': '127.0.0.1:8095', 'X-TS-Internal': '1'}
                            # 1. Countdown bad explicit ID never falls back to title
                            await cli.post('/api/home/countdowns/tool', headers=tool_hdr, json={'action': 'add', 'title': '开学', 'date': '2027-09-01'})
                            bad_del = await cli.post('/api/home/countdowns/tool', headers=tool_hdr, json={'action': 'delete', 'id': 'bad999', 'title': '开学'})
                            self.assertFalse((await bad_del.json())['ok'])
                            cds = (await (await cli.get('/api/home/countdowns', headers=hdr)).json())['items']
                            cid = cds[0]['id']
                            upd = await cli.post('/api/home/countdowns/tool', headers=tool_hdr, json={'action': 'update', 'id': cid, 'date': '2027-09-02'})
                            self.assertTrue((await upd.json())['ok'])
                            # 2. Checkin update preserves existing 'vit' category when omitted (even on title without '维')
                            c_add = await (await cli.post('/api/home/checkins', headers=hdr, json={'action': 'create', 'title': '每日记录', 'cat': 'vit', 'times': ['18:00']})).json()
                            chk_id = c_add['items'][-1]['id']
                            c_upd = await (await cli.post('/api/home/checkins', headers=hdr, json={'action': 'update', 'id': chk_id, 'days': 14})).json()
                            upd_it = next(x for x in c_upd['items'] if x['id'] == chk_id)
                            self.assertEqual(upd_it['cat'], 'vit')
                            # 3. Schedules version & /api/home/muse/scene proxy
                            st1 = await (await cli.get('/api/home/state', headers=hdr)).json()
                            v1 = st1['schedules_ver']
                            await cli.post('/api/home/schedules', headers=hdr, json={'action': 'set_cell', 'kid': 'kid1', 'day': '1', 'period': 0, 'subject': '物理'})
                            st2 = await (await cli.get('/api/home/state', headers=hdr)).json()
                            self.assertGreater(st2['schedules_ver'], v1)
                            sc = await cli.post('/api/home/muse/scene', headers=hdr, json={'scene': 'normal'})
                            self.assertEqual(sc.status, 200)
                            # 4. /api/home/muse/reconnect proxy (200 & 429 cooldown propagation)
                            rc1 = await cli.post('/api/home/muse/reconnect', headers=hdr, json={})
                            self.assertEqual(rc1.status, 200)
                            self.assertTrue((await rc1.json())['ok'])
                            reconn_state['busy'] = True
                            rc2 = await cli.post('/api/home/muse/reconnect', headers=hdr, json={})
                            self.assertEqual(rc2.status, 429)
                            self.assertEqual((await rc2.json())['retry_after'], 9)
                finally:
                    await c_srv.close()

        asyncio.run(_run())

    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_admin_inbox_prefilter_atomic_config_and_routes(self):
        adm = _load_mod('thinksmart_admin_r69', ADMIN_PY)
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            inbox_p = td_p / 'inbox.json'
            entries = [{'id': 'real-1', 'at': 100, 'role': 'muse', 'status': 'done', 'text': '真回答 [[hatch_widget:{"a":[1]}]]'}]
            entries.extend({'id': f'ctrl-{i}', 'at': 200 + i, 'role': 'muse', 'status': 'control', 'text': '音乐控制: {}'} for i in range(25))
            inbox_p.write_text(json.dumps(entries), encoding='utf-8')
            with mock.patch.object(adm, 'MUSE_INBOX_FILE', inbox_p):
                got = adm._read_muse_inbox(limit=5)
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0]['id'], 'real-1')
            self.assertEqual(got[0]['text'], '真回答')

            specs = adm._backup_specs()
            self.assertTrue(any(s['arc'] == 'client/muse_policy.json' for s in specs))

        async def _run_adm():
            with tempfile.TemporaryDirectory() as td2:
                pol_p = Path(td2) / 'pol.json'
                cfg_p = Path(td2) / 'cfg.json'
                cfg_p.write_text(json.dumps({'muse_wake_enabled': False}), encoding='utf-8')
                seen = []
                fake_cli = aiohttp_web.Application()

                async def c_st(_r):
                    return aiohttp_web.json_response({'ok': True, 'night_dnd': {'active': False}, 'active_scene': {'name': 'quiet', 'quiet_remaining_s': 60}, 'voice_call': {'active': True, 'state': 'listening'}})

                async def c_relay(req):
                    seen.append(('relay', await req.json(), req.headers.get('Origin')))
                    return aiohttp_web.json_response({'ok': True, 'sent': True})

                async def c_scene(req):
                    seen.append(('scene', await req.json(), req.headers.get('Origin')))
                    return aiohttp_web.json_response({'ok': True, 'scene': 'normal'})

                fake_cli.router.add_get('/api/muse/status', c_st)
                fake_cli.router.add_post('/api/muse/quick-relay', c_relay)
                fake_cli.router.add_post('/api/muse/scene', c_scene)
                srv = TestServer(fake_cli)
                await srv.start_server()
                try:
                    base = f'http://127.0.0.1:{srv.port}'
                    async with aiohttp.ClientSession() as sess:
                        fake_adm = types.SimpleNamespace(sess=sess, cfg_lock=adm.threading.Lock())
                        fake_adm._run_muse_ctl = mock.AsyncMock(return_value={'installed': True, 'pairing': {'active': False}})
                        fake_adm._locked_write_client = lambda p: None
                        fake_adm._muse_snapshot = lambda ctl=None: adm._admin_muse_snapshot(fake_adm, ctl)

                        with mock.patch.object(adm, 'CLIENT_API', base), \
                                mock.patch.object(adm, '_muse_plugin_enabled', return_value=True), \
                                mock.patch.object(adm, 'CLIENT_CFG', cfg_p), \
                                mock.patch.dict(os.environ, {'THINKSMART_MUSE_POLICY_FILE': str(pol_p)}):
                            snap = await adm._admin_muse_snapshot(fake_adm)
                            self.assertEqual(snap['active_scene']['name'], 'quiet')
                            self.assertTrue(snap['voice_call']['active'])
                            fake_adm._run_muse_ctl.reset_mock()

                            fake_req_bad = types.SimpleNamespace(content=mock.MagicMock())
                            with mock.patch.object(adm, 'json_body', new=mock.AsyncMock(return_value={'proxy_url': 'http://127.0.0.1:7890', 'permissions': {'unknown_perm': False}})):
                                with self.assertRaises(adm.ApiError) as cm:
                                    await adm._admin_muse_config(fake_adm, fake_req_bad)
                                self.assertEqual(cm.exception.status, 400)
                            fake_adm._run_muse_ctl.assert_not_called()

                            with mock.patch.object(adm, 'json_body', new=mock.AsyncMock(return_value={'text': '自检测试'})):
                                r_pro = await adm._admin_muse_proactive_test(fake_adm, types.SimpleNamespace())
                                self.assertEqual(r_pro.status, 200)
                            with mock.patch.object(adm, 'json_body', new=mock.AsyncMock(return_value={'scene': 'normal'})):
                                r_sc = await adm._admin_muse_scene(fake_adm, types.SimpleNamespace())
                                self.assertEqual(r_sc.status, 200)
                            self.assertEqual(seen[0][0], 'relay')
                            self.assertEqual(seen[0][2], base)
                            self.assertEqual(seen[1][0], 'scene')
                            self.assertEqual(seen[1][2], base)
                finally:
                    await srv.close()

        asyncio.run(_run_adm())

    def test_ui_static_contracts(self):
        # Check UI contracts across Home HTML, study_tools.js, and Admin HTML
        home_html = HOME_HTML.read_text('utf-8')
        css = home_html[home_html.index('<style id="muse-page-css">'):home_html.index('</head>')]
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [])
        sizes = [int(x) for x in re.findall(r'font-size:\s*(\d+)px', css)]
        self.assertTrue(sizes and min(sizes) >= 15, sizes)
        for m in ('id="museGlobalCallPill"', 'id="museReconnBtn"', '.ms-reconn {', 'data-muse-scene="normal"', 'data-muse-scene="goodnight"', 'data-muse-scene="quiet"', 'function stripHatchWidgets(', '__refreshOpenCheckinPane', '__refreshOpenSchedPane'):
            self.assertIn(m, home_html)
        self.assertNotIn('data-muse-scene="morning"', home_html)
        self.assertIn('window.__refreshOpenSchedPane', STUDY_JS.read_text('utf-8'))

        adm_html = ADMIN_HTML.read_text('utf-8')
        for m in (
            'id="btnMuseReconnect"', 'id="museProLightHour"', 'id="museProLightLux"',
            'id="museDndEqualWarn"', 'id="btnMuseProactiveTest"', 'id="museScenePill"',
            'data-adm-muse-scene="normal"', 'data-adm-muse-scene="goodnight"', 'data-adm-muse-scene="quiet"',
            'id="museSubTabs"', 'id="museSec-overview"', 'id="museSec-policy"', 'id="museSec-inbox"', 'id="museSec-family"', 'id="museSec-ops"',
            'data-msub="overview"', 'data-msub="policy"', 'data-msub="inbox"', 'data-msub="family"', 'data-msub="ops"',
            'id="museSceneCard"', 'id="museSaveBar"', 'id="museInboxFilters"',
            'id="btnMusePermAll"', 'id="btnMusePermReadonly"', 'function switchMuseSub(',
            'id="cfgPage-model"', 'id="cfgPage-memory"', 'id="cfgPage-tutor"',
            'id="cfgPage-tts"', 'id="cfgPage-asr"', 'id="cfgPage-wake"', 'id="cfgPage-backup-line"',
            'id="cfgPage-weather"', 'id="cfgPage-search"',
        ):
            self.assertIn(m, adm_html)
        self.assertNotIn('data-adm-muse-scene="morning"', adm_html)
        self.assertNotIn('var(--ink)', adm_html)
        self.assertEqual(re.findall(r'\d+\.\d+px', adm_html), [])
        adm_css = '\n'.join(re.findall(r'<style[^>]*>(.*?)</style>', adm_html, re.S))
        self.assertLessEqual(set(re.findall(r'font-weight:\s*([^;}\s]+)', adm_css)), {'400', '700'})
        muse_view = adm_html[adm_html.index('<section class="view" data-view="muse"'):adm_html.index('<section class="view" data-view="cfg"')]
        self.assertIn('id="museProLightHour"', muse_view)
        self.assertIn('id="museProLightLux"', muse_view)


class ReconnectControlsTests(unittest.TestCase):
    def test_ctl_service_restart_reset_failed_and_cooldown(self):
        ctl = _load_mod('thinksmart_muse_ctl_r69', SYS_SBIN / 'thinksmart-muse-ctl')
        with tempfile.TemporaryDirectory() as td:
            run_d = Path(td)
            cmds: list[list[str]] = []

            def fake_run(argv, **_kw):
                cmds.append(list(argv))
                return types.SimpleNamespace(returncode=0, stdout='', stderr='')

            with mock.patch.object(ctl, '_ctl_run_dir', return_value=run_d), \
                    mock.patch.object(ctl, '_muse_plugin_enabled', return_value=True), \
                    mock.patch.object(ctl, '_read_token_status', return_value=(True, True, 'mgst_****ok')), \
                    mock.patch.object(ctl, '_read_pairing_summary', return_value=(True, '', 'node1')), \
                    mock.patch.object(ctl, '_stop_pair_worker'), \
                    mock.patch.object(ctl, '_run_cmd', side_effect=fake_run), \
                    mock.patch.object(ctl, 'cmd_status', return_value={'ok': True, 'paired': True, 'connected': False, 'service_active': True}), \
                    mock.patch.object(ctl.shutil, 'which', return_value='/bin/systemctl'), \
                    mock.patch.object(ctl.time, 'time', return_value=1800000000.0007):
                rc1, out1 = ctl.cmd_service_restart()
                self.assertEqual(rc1, 0)
                self.assertIn('重新连接', out1['note'])
                self.assertEqual([c[1] for c in cmds], ['reset-failed', 'enable', 'restart'])

                # Second immediate click trips cooldown without invoking systemctl again
                cmds.clear()
                rc2, out2 = ctl.cmd_service_restart()
                self.assertEqual(rc2, 1)
                self.assertTrue(out2['busy'])
                self.assertGreaterEqual(int(out2['retry_after']), 1)
                self.assertEqual(cmds, [])

                # Backdating timestamp allows restart again
                (run_d / 'last_restart.ts').write_text(str(time.time() - 15.0), encoding='utf-8')
                rc3, _out3 = ctl.cmd_service_restart()
                self.assertEqual(rc3, 0)
                self.assertEqual([c[1] for c in cmds], ['reset-failed', 'enable', 'restart'])

    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_muse_reconnect_api_and_client_route(self):
        try:
            from thinksmart_client import muse_api, plugins
        except (ImportError, OSError):
            self.skipTest('thinksmart_client runtime unavailable')

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                sock_p = Path(td) / 'ctl.sock'
                # Unit test socket missing -> 503
                fc = types.SimpleNamespace(muse_voice=None)
                with mock.patch.object(plugins, 'is_plugin_enabled', return_value=False):
                    st_d, d_out = await muse_api.reconnect(fc)
                    self.assertEqual(st_d, 409)
                    self.assertTrue(d_out['disabled'])

                fc_busy = types.SimpleNamespace(muse_voice=types.SimpleNamespace(active=True))
                with mock.patch.object(plugins, 'is_plugin_enabled', return_value=True):
                    st_v, _ = await muse_api.reconnect(fc_busy)
                    self.assertEqual(st_v, 409)

                with mock.patch.object(plugins, 'is_plugin_enabled', return_value=True), \
                        mock.patch.object(muse_api, 'ctl_sock_path', return_value=str(sock_p)), \
                        mock.patch.object(muse_api, '_is_sock_file', return_value=False):
                    st_m, _ = await muse_api.reconnect(fc)
                    self.assertEqual(st_m, 503)

                with mock.patch.object(plugins, 'is_plugin_enabled', return_value=True), \
                        mock.patch.object(muse_api, 'ctl_sock_path', return_value=str(sock_p)), \
                        mock.patch.object(muse_api, '_is_sock_file', return_value=True), \
                        mock.patch.object(muse_api, 'invalidate_probe_cache') as inv_mock, \
                        mock.patch.object(muse_api, '_unix_ndjson_request', side_effect=[
                            {'ok': True, 'note': '已发起重新连接', 'connected': False, 'paired': True, 'service_active': True},
                            {'ok': False, 'busy': True, 'retry_after': 10, 'error': '请稍后再试'},
                        ]) as req_mock:
                    st_ok, ok_out = await muse_api.reconnect(fc)
                    self.assertEqual(st_ok, 200)
                    self.assertTrue(ok_out['ok'])
                    self.assertEqual(req_mock.call_args_list[0][0][1], {'cmd': 'service-restart'})
                    inv_mock.assert_called_once()

                    st_cd, cd_out = await muse_api.reconnect(fc)
                    self.assertEqual(st_cd, 429)
                    self.assertEqual(cd_out['retry_after'], 10)

            try:
                from thinksmart_client import web as client_web
            except (ImportError, OSError):
                return
            w_fc = types.SimpleNamespace(
                cfg={'port': 8090},
                state='idle',
                screen_phase='awake',
                screen_night=False,
                volume=60,
                keys=types.SimpleNamespace(mic_on=True),
                ptt_held=False,
                events=types.SimpleNamespace(queues=set(), publish=lambda *_a: None),
                muse_voice=None,
                voice=types.SimpleNamespace(status=lambda: {'ok': True}),
                end=mock.AsyncMock(),
                abort=mock.AsyncMock(),
                ptt_start=mock.AsyncMock(),
                ptt_stop=mock.AsyncMock(),
            )
            with mock.patch.object(client_web, '_make_client_display', return_value=None), \
                    mock.patch.object(muse_api, 'reconnect', new=mock.AsyncMock(return_value=(200, {'ok': True, 'note': '重连中'}))):
                app = client_web.make_app(w_fc, display_ctl=None)
                async with TestClient(TestServer(app)) as wc:
                    r = await wc.post('/api/muse/reconnect', headers={'Host': '127.0.0.1:8090', 'Origin': 'http://127.0.0.1:8090'}, json={})
                    self.assertEqual(r.status, 200)
                    self.assertTrue((await r.json())['ok'])

        asyncio.run(_run())


class MuseStorageQuotaAndGuideTests(unittest.TestCase):
    def test_device_guide_within_sdk_limit_and_lightweight_contract(self):
        self.assertTrue(GUIDE_MD.is_file(), f'missing {GUIDE_MD}')
        raw = GUIDE_MD.read_bytes()
        self.assertGreater(len(raw), 100)
        self.assertLessEqual(len(raw), 4096, f'device_guide.md exceeds 4096 UTF-8 bytes ({len(raw)})')
        txt = raw.decode('utf-8')
        for marker in ('ThinkSmart View', '1 GiB', '/var/lib/thinksmart-muse', 'thinksmart.', 'system.run', 'Do NOT run', 'apt-get'):
            self.assertIn(marker, txt)

    def test_thinksmart_muse_run_wrapper_loads_guide_and_handles_errors(self):
        import ast
        self.assertTrue(MUSE_RUN_SBIN.is_file(), f'missing {MUSE_RUN_SBIN}')
        src = MUSE_RUN_SBIN.read_text(encoding='utf-8')
        ast.parse(src, filename=str(MUSE_RUN_SBIN))
        self.assertTrue(src.startswith('#!/opt/musegadget/venv/bin/python'))

        # Load wrapper with mocked musegadget SDK package
        fake_pkg = types.ModuleType('musegadget')
        fake_cfg = types.ModuleType('musegadget.config')
        fake_ident = types.ModuleType('musegadget.identity')
        fake_cmds = types.ModuleType('musegadget.commands')
        fake_exec = types.ModuleType('musegadget.executor')
        fake_dg = types.ModuleType('musegadget.device_guide')
        fake_svc = types.ModuleType('musegadget.service')
        fake_tls = types.ModuleType('musegadget.tls')

        class FakeTrustStoreError(Exception):
            pass

        def _fake_check(s: str) -> str:
            if not isinstance(s, str) or not s.strip():
                raise ValueError('empty')
            if len(s.encode('utf-8')) > 4096:
                raise ValueError('too long')
            return s

        created_guides: list[object] = []

        class FakeService:
            def __init__(self, **kwargs):
                created_guides.append(kwargs.get('guide'))

        fake_cfg.sdk_token = lambda: 'mgst_dummy'
        fake_cfg.commands_dir = lambda: Path('/etc/musegadget/commands.d')
        fake_cfg.state_dir = lambda: Path('/home/musegadget/.local/state/musegadget')
        fake_ident.load_or_create = lambda: 'ident'
        fake_cmds.load = lambda _p: []
        fake_exec.Account = types.SimpleNamespace(
            lookup=lambda name: types.SimpleNamespace(name=name),
            current=lambda: types.SimpleNamespace(name='musegadget'),
        )
        fake_exec.Executor = lambda acc, drops: ('exec', acc, drops)
        fake_dg.check = _fake_check
        fake_dg.default_guide = lambda: 'SDK_DEFAULT_GUIDE'
        fake_svc.Service = FakeService
        fake_svc.run_service = lambda _id, _ex, _tok, **kw: (kw['make_service'](dummy=True), 0)[1]
        fake_tls.TrustStoreError = FakeTrustStoreError
        fake_tls.client_context = lambda: None
        fake_pkg.config = fake_cfg
        fake_pkg.identity = fake_ident
        fake_pkg.commands = fake_cmds
        fake_pkg.executor = fake_exec
        fake_pkg.device_guide = fake_dg
        fake_pkg.service = fake_svc
        fake_pkg.tls = fake_tls

        with mock.patch.dict(sys.modules, {
            'musegadget': fake_pkg,
            'musegadget.config': fake_cfg,
            'musegadget.identity': fake_ident,
            'musegadget.commands': fake_cmds,
            'musegadget.executor': fake_exec,
            'musegadget.device_guide': fake_dg,
            'musegadget.service': fake_svc,
            'musegadget.tls': fake_tls,
        }):
            mod = _load_mod('thinksmart_muse_run_test', MUSE_RUN_SBIN)
            rc = mod.main(['--run-as', 'musegadget', '--guide', str(GUIDE_MD)])
            self.assertEqual(rc, 0)
            self.assertEqual(len(created_guides), 1)
            self.assertIn('ThinkSmart View', str(created_guides[0]))

            # Oversized / invalid guide gracefully falls back to SDK default instead of blocking startup
            with tempfile.NamedTemporaryFile('w', encoding='utf-8') as tf:
                tf.write('x' * 5000)
                tf.flush()
                self.assertEqual(mod.load_device_guide(Path(tf.name)), 'SDK_DEFAULT_GUIDE')

            # Exit code mapping matches musegadget CLI contract
            with mock.patch.object(fake_svc, 'run_service', side_effect=FakeTrustStoreError('missing')):
                self.assertEqual(mod.main(['--run-as', 'musegadget', '--guide', str(GUIDE_MD)]), 78)
            with mock.patch.object(fake_svc, 'run_service', side_effect=PermissionError('denied')):
                self.assertEqual(mod.main(['--run-as', 'musegadget', '--guide', str(GUIDE_MD)]), 1)

    def test_systemd_units_storage_quota_and_no_read_lockdown(self):
        st_unit = (SYSTEMD_DIR / 'thinksmart-muse-storage.service').read_text(encoding='utf-8')
        self.assertIn('Type=oneshot', st_unit)
        self.assertIn('RemainAfterExit=yes', st_unit)
        self.assertIn('ExecStart=/usr/local/sbin/thinksmart-muse-ctl _mount-storage', st_unit)
        self.assertIn('musegadget.service', st_unit)
        self.assertIn('thinksmart-client.service', st_unit)
        self.assertIn('thinksmart-admin.service', st_unit)

        mg_unit = (SYSTEMD_DIR / 'musegadget.service').read_text(encoding='utf-8')
        self.assertIn('Requires=thinksmart-muse-storage.service', mg_unit)
        self.assertIn('thinksmart-muse-storage.service', mg_unit)
        self.assertIn('ExecStart=/opt/musegadget/venv/bin/python -B /usr/local/sbin/thinksmart-muse-run --run-as musegadget', mg_unit)
        self.assertIn('BindPaths=/var/lib/musegadget-space/tmp:/tmp /var/lib/musegadget-space/tmp:/var/tmp', mg_unit)
        self.assertIn('TemporaryFileSystem=/dev/shm:size=64M,mode=1777', mg_unit)
        self.assertIn('LimitFSIZE=1073741824', mg_unit)
        # Preserve directory reads as explicitly requested by user
        self.assertNotIn('ProtectHome=', mg_unit)
        self.assertNotIn('InaccessiblePaths=', mg_unit)

        cl_unit = (SYSTEMD_DIR / 'thinksmart-client.service').read_text(encoding='utf-8')
        ad_unit = (SYSTEMD_DIR / 'thinksmart-admin.service').read_text(encoding='utf-8')
        self.assertIn('thinksmart-muse-storage.service', cl_unit)
        self.assertIn('thinksmart-muse-storage.service', ad_unit)
        self.assertIn('thinksmart-muse-ctl.socket', cl_unit)
        self.assertIn('thinksmart-muse-ctl.socket', ad_unit)

    def test_muse_ctl_storage_quota_and_prepare_fail_closed(self):
        ctl = _load_mod('thinksmart_muse_ctl_storage_test', SYS_SBIN / 'thinksmart-muse-ctl')
        self.assertEqual(ctl.MUSE_STORAGE_BYTES, 1024 * 1024 * 1024)
        self.assertEqual(ctl.MUSE_STORAGE_MOUNT, '/var/lib/musegadget-space')
        self.assertEqual(ctl.MUSE_SHARED_DIR, '/var/lib/thinksmart-muse')

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            img = td_p / 'storage.img'
            mnt = td_p / 'space'
            home = td_p / 'home_musegadget'
            shared = td_p / 'shared_ipc'
            shared.mkdir(parents=True)
            (shared / 'inbox.json').write_text('{"items": []}', encoding='utf-8')

            mounted: set[str] = set()
            cmds: list[list[str]] = []

            def fake_run(argv, **_kw):
                cmds.append(list(argv))
                prog = Path(argv[0]).name if argv else ''
                if prog == 'mkfs.ext4':
                    Path(argv[-1]).touch()
                elif prog == 'mount':
                    mounted.add(argv[-1])
                return types.SimpleNamespace(returncode=0, stdout='', stderr='')

            fake_pw = types.SimpleNamespace(pw_uid=999, pw_gid=987, pw_dir=str(home))
            fake_ubu = types.SimpleNamespace(pw_uid=1000, pw_gid=1000)

            with mock.patch.object(ctl, 'MUSE_STORAGE_IMG', str(img)), \
                    mock.patch.object(ctl, 'MUSE_STORAGE_MOUNT', str(mnt)), \
                    mock.patch.object(ctl, 'MUSE_SHARED_DIR', str(shared)), \
                    mock.patch.object(ctl, '_ctl_run_dir', return_value=td_p / 'run'), \
                    mock.patch.object(ctl, '_run_cmd', side_effect=fake_run), \
                    mock.patch.object(ctl, '_is_mountpoint', side_effect=lambda p: os.path.realpath(p) in {os.path.realpath(x) for x in mounted}), \
                    mock.patch.object(ctl.pwd, 'getpwnam', side_effect=lambda u: fake_ubu if u == 'ubuntu' else fake_pw), \
                    mock.patch.object(ctl.os, 'chown'), \
                    mock.patch.object(ctl.os, 'chmod'), \
                    mock.patch.object(ctl.shutil, 'which', side_effect=lambda c: f'/usr/sbin/{c}'):
                ok, info = ctl._ensure_storage_quota(fake_pw)
                self.assertTrue(ok, info)
                self.assertTrue(img.is_file())
                self.assertTrue((mnt / 'shared' / 'inbox.json').is_file())
                self.assertIn(str(mnt), mounted)
                self.assertIn(str(home), mounted)
                self.assertIn(str(shared), mounted)
                self.assertTrue(any('tune2fs' in c[0] for c in cmds))
                st_out = ctl._read_storage_status()
                is_m10 = ctl._ota is not None and ctl._ota.detect_hardware_model() == 'sd-x501f'
                self.assertEqual(st_out['quota_bytes'], 500 * 1024**2 if is_m10 else 1024**3)
                self.assertTrue(st_out['image_exists'])

            # Fail closed on prepare when root & quota mount fails
            import stat as _stat
            fake_pw_real = types.SimpleNamespace(pw_uid=999, pw_gid=987, pw_dir='/home/musegadget')
            fake_home_st = os.stat_result((_stat.S_IFDIR | 0o700, 0, 0, 2, 999, 987, 0, 0, 0, 0))
            real_lstat = os.lstat

            def _fake_lstat(p):
                return fake_home_st if str(p) == '/home/musegadget' else real_lstat(p)

            with mock.patch.dict(ctl.os.environ, {}, clear=True), \
                    mock.patch.object(ctl.os, 'geteuid', return_value=0), \
                    mock.patch.object(ctl.os, 'lstat', side_effect=_fake_lstat), \
                    mock.patch.object(ctl.pwd, 'getpwnam', return_value=fake_pw_real), \
                    mock.patch.object(ctl, '_ensure_storage_quota', return_value=(False, 'mount failed')), \
                    mock.patch.object(ctl, '_load_nft_guard', return_value=(True, 'ok')):
                ok_home, why_home = ctl._ensure_run_as_home(fake_pw_real)
                self.assertFalse(ok_home)
                self.assertIn('mount failed', why_home)
                self.assertEqual(ctl.cmd_prepare(), 1)

            # Non-root _read_storage_status must not crash when /var/lib/musegadget returns PermissionError
            with mock.patch.object(ctl, '_is_mountpoint', return_value=False), \
                    mock.patch.object(ctl.Path, 'is_file', side_effect=PermissionError('denied')):
                nonroot_st = ctl._read_storage_status()
                self.assertEqual(nonroot_st['quota_bytes'], st_out['quota_bytes'])
                self.assertFalse(nonroot_st['image_exists'])

    def test_sync_ota_and_install_storage_parity(self):
        import ast
        ota_mod = _load_mod('thinksmart_ota_storage_test', SYS_BIN / 'thinksmart_ota.py')
        self.assertIn('/var/lib/musegadget-space/', ota_mod._PROTECTED_PREFIXES)

        ota_ctl_p = SYS_SBIN / 'thinksmart-ota-ctl'
        ota_src = ota_ctl_p.read_text(encoding='utf-8')
        ast.parse(ota_src, filename=str(ota_ctl_p))
        for tok in ('thinksmart-muse-storage.service', 'thinksmart-muse-run', 'device_guide.md', '_MUSE_SHARED_FRESH_MNT'):
            self.assertIn(tok, ota_src)

        if IS_REPO:
            sync_p = DEV_DIR.parent / 'tools' / 'sync_device.py'
            sync_src = sync_p.read_text(encoding='utf-8')
            ast.parse(sync_src, filename=str(sync_p))
            for tok in ('thinksmart-muse-storage.service', 'thinksmart-muse-run', 'device_guide.md', '_muse_shared_fresh_mnt'):
                self.assertIn(tok, sync_src)

            inst_src = (DEV_DIR / 'install.sh').read_text(encoding='utf-8')
            self.assertIn('thinksmart-muse-run', inst_src)
            self.assertIn('thinksmart-muse-storage.service', inst_src)


class MuseSdkAutoInstallTests(unittest.TestCase):
    def test_disable_emudhra_ca_and_bluez_config_idempotent(self):
        ctl = _load_mod('thinksmart_muse_ctl_inst1', SYS_SBIN / 'thinksmart-muse-ctl')
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            ca_p = td_p / 'ca-certificates.conf'
            ca_p.write_text(
                'mozilla/DigiCert_Global_Root_CA.crt\n'
                'mozilla/emSign_ECC_Root_CA_-_G3.crt\n'
                'mozilla/emSign_Root_CA_-_C1.crt\n'
                'mozilla/emSign_ECC_Root_CA_-_C3.crt\n',
                encoding='utf-8',
            )
            upd_calls: list[list[str]] = []

            def fake_run(argv, **_kw):
                upd_calls.append(list(argv))
                return types.SimpleNamespace(returncode=0, stdout='', stderr='')

            with mock.patch.object(ctl, '_find_sbin_tool', return_value='/usr/sbin/update-ca-certificates'), \
                    mock.patch.object(ctl, '_run_cmd', side_effect=fake_run):
                self.assertTrue(ctl._disable_emudhra_ca(ca_p))
                txt = ca_p.read_text(encoding='utf-8')
                self.assertIn('!mozilla/emSign_ECC_Root_CA_-_G3.crt', txt)
                self.assertIn('!mozilla/emSign_Root_CA_-_C1.crt', txt)
                self.assertIn('!mozilla/emSign_ECC_Root_CA_-_C3.crt', txt)
                self.assertEqual(len(upd_calls), 1)
                self.assertFalse(ctl._disable_emudhra_ca(ca_p))
                self.assertEqual(len(upd_calls), 1)

            bt_main = td_p / 'main.conf'
            bt_main.write_text('[General]\nName = ThinkSmart\n', encoding='utf-8')
            drop_p = td_p / 'systemd-sys' / 'bluetooth.service.d' / 'no-sap.conf'
            drop_p.parent.parent.mkdir(parents=True)
            with mock.patch.object(ctl.os, 'geteuid', return_value=1000):
                self.assertTrue(ctl._configure_bluez_for_muse(bt_main, drop_p))
                self.assertIn('[GATT]\nExchangeMTU = 256', bt_main.read_text(encoding='utf-8'))
                self.assertIn('--noplugin=sap,network,bap,bass,mcp,vcp,micp,csip,battery', drop_p.read_text(encoding='utf-8'))
                self.assertFalse(ctl._configure_bluez_for_muse(bt_main, drop_p))

                # Stock Ubuntu 24.04 main.conf has [GATT] with commented #ExchangeMTU = 517
                bt_main.write_text(
                    '[General]\nAutoEnable=true\n[GATT]\n# Defaults to 517\n#ExchangeMTU = 517\n#Channels = 1\n[Policy]\n',
                    encoding='utf-8',
                )
                self.assertTrue(ctl._configure_bluez_for_muse(bt_main, drop_p))
                self.assertEqual(
                    bt_main.read_text(encoding='utf-8'),
                    '[General]\nAutoEnable=true\n[GATT]\n# Defaults to 517\nExchangeMTU = 256\n#Channels = 1\n[Policy]\n',
                )
                self.assertFalse(ctl._configure_bluez_for_muse(bt_main, drop_p))

                # Active ExchangeMTU > 256 must be lowered to 256
                bt_main.write_text('[GATT]\nExchangeMTU = 517\n', encoding='utf-8')
                self.assertTrue(ctl._configure_bluez_for_muse(bt_main, drop_p))
                self.assertEqual(bt_main.read_text(encoding='utf-8'), '[GATT]\nExchangeMTU = 256\n')
                self.assertFalse(ctl._configure_bluez_for_muse(bt_main, drop_p))

                # Valid custom ExchangeMTU <= 256 is preserved without rewriting
                bt_main.write_text('[GATT]\nExchangeMTU = 247\n', encoding='utf-8')
                self.assertFalse(ctl._configure_bluez_for_muse(bt_main, drop_p))
                self.assertEqual(bt_main.read_text(encoding='utf-8'), '[GATT]\nExchangeMTU = 247\n')

    def test_resolve_install_proxy_precedence(self):
        ctl = _load_mod('thinksmart_muse_ctl_inst2', SYS_SBIN / 'thinksmart-muse-ctl')
        with tempfile.TemporaryDirectory() as td:
            w_env = Path(td) / 'wifi.env'
            w_env.write_text(
                'TS_WIFI_PROXY_MODE=manual\nTS_WIFI_PROXY_SCHEME=http\nTS_WIFI_PROXY_URL=http://192.168.1.9:8888\n',
                encoding='utf-8',
            )
            with mock.patch.object(ctl, '_read_proxy_url', return_value='http://127.0.0.1:7899'), \
                    mock.patch.object(ctl, '_tcp_reachable', return_value=True):
                self.assertEqual(ctl._resolve_install_proxy('http://10.0.0.2:8080/', wifi_proxy_env=w_env), 'http://10.0.0.2:8080')
                self.assertEqual(ctl._resolve_install_proxy('', wifi_proxy_env=w_env), 'http://127.0.0.1:7899')
            with mock.patch.object(ctl, '_read_proxy_url', return_value=''), \
                    mock.patch.object(ctl, '_tcp_reachable', return_value=True):
                self.assertEqual(ctl._resolve_install_proxy('', wifi_proxy_env=w_env), 'http://192.168.1.9:8888')
            w_env.unlink()
            with mock.patch.object(ctl, '_read_proxy_url', return_value=''), \
                    mock.patch.object(ctl, '_tcp_reachable', side_effect=lambda h, p, **_kw: (h, p) == ('127.0.0.1', 7890)):
                self.assertEqual(ctl._resolve_install_proxy('', wifi_proxy_env=w_env), 'http://127.0.0.1:7890')
            with mock.patch.object(ctl, '_read_proxy_url', return_value=''), \
                    mock.patch.object(ctl, '_tcp_reachable', return_value=False):
                self.assertEqual(ctl._resolve_install_proxy('', wifi_proxy_env=w_env), '')

    def test_cmd_install_start_guards_and_launch(self):
        ctl = _load_mod('thinksmart_muse_ctl_inst3', SYS_SBIN / 'thinksmart-muse-ctl')
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            run_d = td_p / 'run'
            venv_p = td_p / 'venv'

            with mock.patch.object(ctl, '_ctl_run_dir', return_value=run_d), \
                    mock.patch.object(ctl, '_muse_plugin_enabled', return_value=False):
                rc, out = ctl.cmd_install_start({})
                self.assertEqual(rc, 1)
                self.assertTrue(out['disabled'])

            with mock.patch.object(ctl, '_ctl_run_dir', return_value=run_d), \
                    mock.patch.object(ctl, '_muse_plugin_enabled', return_value=True), \
                    mock.patch.object(ctl, '_read_pair_state', return_value={'active': True}):
                rc, out = ctl.cmd_install_start({})
                self.assertEqual(rc, 1)
                self.assertTrue(out['busy'])

            with mock.patch.object(ctl, '_ctl_run_dir', return_value=run_d), \
                    mock.patch.object(ctl, '_muse_plugin_enabled', return_value=True), \
                    mock.patch.object(ctl, '_read_pair_state', return_value={'active': False}):
                rc, out = ctl.cmd_install_start({'proxy_url': 'socks5://127.0.0.1:1080'})
                self.assertEqual(rc, 1)
                self.assertTrue(out['bad_request'])

            spawned: list[list[str]] = []

            def fake_popen(argv, **_kw):
                spawned.append(list(argv))
                return types.SimpleNamespace(pid=43210)

            with mock.patch.object(ctl, '_ctl_run_dir', return_value=run_d), \
                    mock.patch.object(ctl, '_venv_dir', return_value=venv_p), \
                    mock.patch.object(ctl, '_muse_plugin_enabled', return_value=True), \
                    mock.patch.object(ctl, '_read_pair_state', return_value={'active': False}), \
                    mock.patch.object(ctl, '_read_token_status', return_value=(False, False, '')), \
                    mock.patch.object(ctl, '_read_pairing_summary', return_value=(False, '', '')), \
                    mock.patch.object(ctl, '_service_state', return_value=(False, 'inactive')), \
                    mock.patch.object(ctl, '_read_storage_status', return_value={'quota_bytes': 1024**3}), \
                    mock.patch.object(ctl.os, 'geteuid', return_value=1000), \
                    mock.patch.object(ctl, '_pid_alive', return_value=True), \
                    mock.patch.object(ctl, '_is_install_worker_pid', return_value=True), \
                    mock.patch.object(ctl.subprocess, 'Popen', side_effect=fake_popen):
                rc, out = ctl.cmd_install_start({'proxy_url': 'http://127.0.0.1:7890'})
                self.assertEqual(rc, 0)
                self.assertTrue(out['installing']['active'])
                self.assertIn('_install-worker', spawned[0])
                self.assertIn('--proxy', spawned[0])

    def test_cmd_install_worker_uv_pip_archive_and_rollback(self):
        ctl = _load_mod('thinksmart_muse_ctl_inst4', SYS_SBIN / 'thinksmart-muse-ctl')
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            run_d = td_p / 'run'
            opt_dir = td_p / 'opt_muse'
            venv_dir = opt_dir / 'venv'
            fake_pw = types.SimpleNamespace(pw_uid=999, pw_gid=987, pw_dir='/home/musegadget')

            seen_cmds: list[tuple[list[str], dict[str, str]]] = []

            def fake_run_uv(argv, **kw):
                seen_cmds.append((list(argv), dict(kw.get('env') or {})))
                if len(argv) >= 2 and argv[1] == 'venv':
                    stg = Path(argv[-1])
                    (stg / 'bin').mkdir(parents=True, exist_ok=True)
                    (stg / 'bin' / 'python').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
                    os.chmod(stg / 'bin' / 'python', 0o755)
                return types.SimpleNamespace(returncode=0, stdout='ok', stderr='')

            with mock.patch.object(ctl, '_ctl_run_dir', return_value=run_d), \
                    mock.patch.object(ctl, '_venv_dir', return_value=venv_dir), \
                    mock.patch.object(ctl, '_disable_emudhra_ca', return_value=True), \
                    mock.patch.object(ctl, '_ensure_muse_account_and_dirs', return_value=(True, 'ok', fake_pw)), \
                    mock.patch.object(ctl, '_resolve_install_proxy', return_value='http://127.0.0.1:7890'), \
                    mock.patch.object(ctl, '_find_uv_bin', return_value='/usr/local/bin/uv'), \
                    mock.patch.object(ctl, '_configure_bluez_for_muse', return_value=True), \
                    mock.patch.object(ctl.shutil, 'which', return_value=None), \
                    mock.patch.object(ctl.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=1 << 30)), \
                    mock.patch.object(ctl, '_run_cmd', side_effect=fake_run_uv), \
                    mock.patch.object(ctl.os, 'geteuid', return_value=1000):
                rc = ctl.cmd_install_worker(proxy_url='http://127.0.0.1:7890')
                self.assertEqual(rc, 0)
                self.assertTrue((venv_dir / 'bin' / 'python').is_file())
                self.assertFalse((opt_dir / '.venv.installing').exists())
                st_done = ctl._read_install_state()
                self.assertFalse(st_done['active'])
                self.assertEqual(st_done['state'], 'done')
                self.assertEqual(st_done['progress'], 100)
                # git absent -> automatically uses archive tarball URL spec
                pip_cmds = [c for c, _ in seen_cmds if 'install' in c]
                self.assertEqual(pip_cmds[0][-1], ctl.DEFAULT_SDK_ARCHIVE_SPEC)

            # Existing venv preserved when install step fails (plus token redaction)
            marker = venv_dir / 'KEEP_ME'
            marker.write_text('keep', encoding='utf-8')

            def fake_run_fail(argv, **kw):
                if len(argv) >= 2 and argv[1] == 'venv':
                    stg = Path(argv[-1])
                    (stg / 'bin').mkdir(parents=True, exist_ok=True)
                    (stg / 'bin' / 'python').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
                    return types.SimpleNamespace(returncode=0, stdout='', stderr='')
                return types.SimpleNamespace(returncode=1, stdout='', stderr='failed https://user:secret@host mgst_abc123')

            with mock.patch.object(ctl, '_ctl_run_dir', return_value=run_d), \
                    mock.patch.object(ctl, '_venv_dir', return_value=venv_dir), \
                    mock.patch.object(ctl, '_disable_emudhra_ca', return_value=False), \
                    mock.patch.object(ctl, '_ensure_muse_account_and_dirs', return_value=(True, 'ok', fake_pw)), \
                    mock.patch.object(ctl, '_resolve_install_proxy', return_value=''), \
                    mock.patch.object(ctl, '_find_uv_bin', return_value='/usr/local/bin/uv'), \
                    mock.patch.object(ctl.shutil, 'which', return_value='/usr/bin/git'), \
                    mock.patch.object(ctl, '_tcp_reachable', return_value=False), \
                    mock.patch.object(ctl, '_run_cmd', side_effect=fake_run_fail), \
                    mock.patch.object(ctl.os, 'geteuid', return_value=1000):
                rc_err = ctl.cmd_install_worker()
                self.assertEqual(rc_err, 1)
                self.assertTrue(marker.is_file())
                self.assertFalse((opt_dir / '.venv.installing').exists())
                st_fail = ctl._read_install_state()
                self.assertEqual(st_fail['state'], 'failed')
                self.assertNotIn('secret', st_fail['error'])
                self.assertNotIn('mgst_abc123', st_fail['error'])

    def test_sock_routes_and_docs_install_contracts(self):
        ctl = _load_mod('thinksmart_muse_ctl_inst5', SYS_SBIN / 'thinksmart-muse-ctl')
        self.assertIn('install-start', ctl.ALLOWED_SOCK_CMDS)
        self.assertIn('install-status', ctl.ALLOWED_SOCK_CMDS)
        with mock.patch.object(ctl, 'cmd_install_start', return_value=(0, {'ok': True, 'note': 'started'})):
            res = ctl.handle_sock_request({'cmd': 'install-start', 'body': {'force': False}})
            self.assertTrue(res['ok'])
        with mock.patch.object(ctl, '_read_install_state', return_value={'active': True, 'progress': 62}):
            res_st = ctl.handle_sock_request({'cmd': 'install-status'})
            self.assertTrue(res_st['installing']['active'])

        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        for marker in ('id="museSdkInstallCard"', 'id="btnMuseInstallSdk"', 'id="btnMuseReinstallSdk"', 'id="museInstallPill"', 'id="museInstallBar"', 'api/muse/install'):
            self.assertIn(marker, adm_html)

        if IS_REPO:
            readme = (DEV_DIR.parent / 'README.md').read_text(encoding='utf-8')
            readme_en = (DEV_DIR.parent / 'README_EN.md').read_text(encoding='utf-8')
            self.assertIn('「设置 → 系统更新」，在「组件」里找到「Muse 云电脑」，点 **「安装」**', readme)
            self.assertIn('### 四步开启', readme)
            self.assertIn('find 「Muse 云电脑」 under **组件** (Components), tap **安装** (Install)', readme_en)

    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_admin_api_muse_install_route(self):
        adm = _load_mod('thinksmart_admin_inst_r69', ADMIN_PY)
        calls: list[tuple[str, object]] = []
        fake_adm = types.SimpleNamespace(
            _run_muse_ctl=mock.AsyncMock(side_effect=lambda sub, body=None, **_kw: calls.append((sub, body)) or {'ok': True, 'installed': False, 'pairing': {'active': False}, 'installing': {'active': True, 'progress': 5}, 'note': 'started'}),
            _muse_snapshot=mock.AsyncMock(side_effect=lambda snap: {**snap}),
        )

        async def _run():
            with mock.patch.object(adm, '_require_muse_plugin'), \
                    mock.patch.object(adm, 'json_body', new=mock.AsyncMock(return_value={'force': True, 'proxy_url': 'http://127.0.0.1:7890'})):
                resp = await adm._admin_muse_install(fake_adm, types.SimpleNamespace())
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.body.decode('utf-8'))
                self.assertTrue(payload['ok'])
                self.assertEqual(calls[0][0], 'install-start')
                self.assertEqual(calls[0][1], {'force': True, 'proxy_url': 'http://127.0.0.1:7890'})

        asyncio.run(_run())

    def test_round2_unpair_offline_and_storage_img_outside_state_dir(self):
        ctl = _load_mod('thinksmart_muse_ctl_r2', SYS_SBIN / 'thinksmart-muse-ctl')
        # 1. Default storage.img must live outside /var/lib/musegadget so upstream _forget_owner_locked() cannot unlink it
        self.assertFalse(ctl.MUSE_STORAGE_IMG.startswith(ctl.DEFAULT_STATE_DIR + '/'))
        self.assertEqual(ctl.MUSE_STORAGE_IMG, '/var/lib/musegadget-storage/storage.img')

        # 2. Offline unpair (rc=1 from SDK) must cleanly remove local pairing.json without NameError
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td) / 'state'
            rd = Path(td) / 'run'
            venv_dir = Path(td) / 'venv'
            sd.mkdir()
            rd.mkdir()
            (venv_dir / 'bin').mkdir(parents=True)
            vpy = venv_dir / 'bin' / 'python'
            vpy.write_text('#!/bin/sh\nexit 1\n', encoding='utf-8')
            vpy.chmod(0o755)
            pf = sd / 'pairing.json'
            pf.write_text(json.dumps({'access_token': 'a', 'refresh_token': 'b'}), encoding='utf-8')

            with mock.patch.object(ctl, '_state_dir', return_value=sd), \
                    mock.patch.object(ctl, '_ctl_run_dir', return_value=rd), \
                    mock.patch.object(ctl, '_venv_dir', return_value=venv_dir), \
                    mock.patch.object(ctl, '_stop_voice_worker'), \
                    mock.patch.object(ctl, '_stop_pair_worker'), \
                    mock.patch.object(ctl, '_clear_voice_lease_cache'), \
                    mock.patch.object(ctl.shutil, 'which', return_value=None), \
                    mock.patch.object(ctl, '_run_cmd', return_value=types.SimpleNamespace(returncode=1, stdout='', stderr='offline')), \
                    mock.patch.object(ctl, 'cmd_status', return_value={'ok': True, 'paired': False}):
                rc, res = ctl.cmd_unpair()
                self.assertEqual(rc, 0)
                self.assertTrue(res['ok'])
                self.assertFalse(pf.exists())


if __name__ == '__main__':
    unittest.main()
