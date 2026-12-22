#!/opt/thinksmart/client/current/.venv/bin/python
"""r68 (Antigravity, 2026-12-14): Muse schedules, check-ins, family scenes, megaphone broadcast, and proactive reports."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import socketserver
import stat
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock
import wave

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

try:
    import numpy as np
except ImportError:
    np = None

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
CLIENT_ROOT = (
    (DEV_DIR / 'xiaozhi-client')
    if IS_REPO
    else (
        Path('/opt/thinksmart/client/1.0.0-self')
        if Path('/opt/thinksmart/client/1.0.0-self').is_dir()
        else Path('/opt/thinksmart/client/current')
    )
)
HOME_PY = (DEV_DIR / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
HOME_HTML = (DEV_DIR / 'home' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-home/index.html')
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')
COMMANDS_D = (DEV_DIR / 'configs' / 'etc' / 'musegadget' / 'commands.d') if IS_REPO else Path('/etc/musegadget/commands.d')

for _p in (str(SYS_BIN), str(CLIENT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _wav_bytes(sec: float = 0.06) -> bytes:
    buf = io.BytesIO()
    n = max(1, int(24000 * sec))
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b'\x10\x00' * n)
    return buf.getvalue()


class PolicyProactiveReportsTests(unittest.TestCase):
    def test_proactive_policy_defaults_validation_and_persistence(self):
        import thinksmart_muse_policy as mp

        with tempfile.TemporaryDirectory() as td:
            pol_p = Path(td) / 'muse_policy.json'
            mp.invalidate_cache()
            snap = mp.public_snapshot(path=pol_p)
            pro = snap['proactive_reports']
            self.assertTrue(pro['enabled'])
            self.assertTrue(pro['missed_alarm'])
            self.assertTrue(pro['overdue_checkin'])
            self.assertEqual(pro['overdue_minutes'], 30)
            self.assertTrue(pro['server_offline'])
            self.assertFalse(pro['late_night_light'])

            for bad_patch in (
                {'proactive_reports': 'bad'},
                {'proactive_reports': {'unknown_key': True}},
                {'proactive_reports': {'enabled': 'yes'}},
                {'proactive_reports': {'overdue_minutes': 2}},
                {'proactive_reports': {'overdue_minutes': True}},
                {'proactive_reports': {'late_night_hour': 12}},
                {'proactive_reports': {'late_night_lux': 9999}},
            ):
                with self.assertRaises(ValueError, msg=str(bad_patch)):
                    mp.save_policy(bad_patch, path=pol_p)

            saved = mp.save_policy({
                'proactive_reports': {
                    'overdue_minutes': 45,
                    'late_night_light': True,
                    'late_night_lux': 40,
                },
            }, path=pol_p)
            self.assertEqual(stat.S_IMODE(os.stat(pol_p).st_mode), 0o600)
            self.assertEqual(saved['proactive_reports']['overdue_minutes'], 45)
            self.assertTrue(saved['proactive_reports']['late_night_light'])
            self.assertEqual(saved['proactive_reports']['late_night_lux'], 40)


class HookSubcommandsAndDescriptorsTests(unittest.TestCase):
    def test_new_commands_descriptors_and_hook_socket_routing(self):
        allowed_keys = {'description', 'exec', 'required', 'optional', 'timeout_ms'}
        param_types = {'string', 'integer', 'number', 'boolean', 'object', 'array'}
        new_names = (
            'thinksmart.home.schedule.json',
            'thinksmart.home.checkin.json',
            'thinksmart.device.scene.json',
            'thinksmart.broadcast.json',
        )
        for fn in new_names:
            p = COMMANDS_D / fn
            self.assertTrue(p.is_file(), f'missing {p}')
            spec = json.loads(p.read_text(encoding='utf-8'))
            self.assertTrue(set(spec).issubset(allowed_keys), fn)
            self.assertTrue(os.path.isabs(spec['exec'][0]), fn)
            self.assertIn('-B', spec['exec'], fn)
            req = spec.get('required', {})
            opt = spec.get('optional', {})
            self.assertFalse(set(req) & set(opt), fn)
            for sec in (req, opt):
                for k, pv in sec.items():
                    self.assertEqual(set(pv), {'type', 'description'}, f'{fn}:{k}')
                    self.assertIn(pv['type'], param_types, f'{fn}:{k}')

        hook = _load_mod('thinksmart_muse_hook_r68', SYS_BIN / 'thinksmart-muse-hook')
        got: list[tuple[str, dict]] = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                ln = int(self.headers.get('Content-Length') or 0)
                payload = json.loads(self.rfile.read(ln).decode('utf-8'))
                got.append((self.path, payload))
                out = json.dumps({'ok': True, 'path': self.path}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *_args):
                pass

        class UnixHTTP(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

            def get_request(self):
                req, _ = super().get_request()
                return req, ('local', 0)

        with tempfile.TemporaryDirectory() as td:
            sock_p = os.path.join(td, 'hook.sock')
            srv = UnixHTTP(sock_p, H)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                env = {k: v for k, v in os.environ.items() if k != 'THINKSMART_CLIENT_HTTP'}
                with mock.patch.object(hook, 'DEFAULT_HOOK_SOCK', sock_p), \
                        mock.patch.object(hook, '_plugin_enabled', return_value=True), \
                        mock.patch.dict(os.environ, env, clear=True):
                    for sub, params, path in (
                        ('home_schedule', {'action': 'swap', 'kid': '大宝', 'from_day': '周三', 'from_subject': '数学', 'to_subject': '体育'}, '/home/schedule'),
                        ('home_schedule', {'action': 'import_grid', 'kid': 'kid2', 'grid': {'1': ['语文', '数学', '英语']}}, '/home/schedule'),
                        ('home_checkin', {'action': 'punch', 'keyword': '维生素', 'slot': '08:00'}, '/home/checkin'),
                        ('device_scene', {'scene': 'goodnight', 'minutes': 30, 'sound': '雨声'}, '/device/scene'),
                        ('broadcast', {'text': '快递放鞋柜了', 'volume': 85, 'repeat': 2, 'chime': True}, '/broadcast'),
                    ):
                        rc, out = hook._SUBCMDS[sub](params)
                        self.assertEqual(rc, 0, f'{sub} {params} -> {out}')
                        self.assertTrue(out['ok'])
                        self.assertEqual(got[-1][0], path)

                    for sub, bad in (
                        ('home_schedule', {'action': 'set_cell', 'period': True}),
                        ('home_schedule', {'action': 'set_day', 'subjects': ['数学', 123]}),
                        ('home_checkin', {'action': 'create', 'title': 'x', 'days': 999}),
                        ('home_checkin', {'action': 'create', 'title': 'x', 'times': [800]}),
                        ('device_scene', {'scene': 'quiet', 'minutes': -1}),
                        ('broadcast', {'text': '   '}),
                        ('broadcast', {'text': 'hi', 'volume': 20}),
                        ('broadcast', {'text': 'hi', 'repeat': 5}),
                    ):
                        rc_b, out_b = hook._SUBCMDS[sub](bad)
                        self.assertEqual(rc_b, 1, f'expected rejection for {sub} {bad}')
                        self.assertFalse(out_b.get('ok'))
            finally:
                srv.shutdown()
                srv.server_close()


class UiAndAdminPolicyContractsTests(unittest.TestCase):
    def test_home_relay_and_admin_proactive_ui_contracts(self):
        home_html = HOME_HTML.read_text(encoding='utf-8')
        css = home_html[home_html.index('<style id="muse-page-css">'):home_html.index('</head>')]
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [])
        sizes = [int(x) for x in re.findall(r'font-size:\s*(\d+)px', css)]
        self.assertTrue(sizes and min(sizes) >= 15, sizes)
        for marker in ('id="museRelayBar"', 'data-muse-relay=', '/api/home/muse/quick-relay', '.ms-badge.report'):
            self.assertIn(marker, home_html)

        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        pro_ids = ('museProEn', 'museProAlarm', 'museProCheckin', 'museProOverdueMin', 'museProMonitor', 'museProLight')
        for eid in pro_ids:
            self.assertIn(f'id="{eid}"', adm_html)
        policy = adm_html[adm_html.index('<section class="view" data-view="muse"'):adm_html.index('<section class="view" data-view="cfg"')]
        for eid in pro_ids:
            self.assertIn(f'id="{eid}"', policy)
        self.assertIn('proactive_reports', adm_html)


@unittest.skipIf(aiohttp is None, 'aiohttp required')
class ScheduleCheckinSceneBroadcastEndToEndTests(unittest.TestCase):
    def test_schedule_and_checkin_hooks_against_real_home_service(self):
        try:
            from thinksmart_client import web as client_web
        except (ImportError, OSError) as exc:
            self.skipTest(f'thinksmart_client runtime unavailable: {exc}')

        hm = _load_mod('test_thinksmart_home_r68', HOME_PY)

        class TinyClient:
            cfg = {'port': 8090}
            screen_phase = 'awake'
            screen_night = False
            state = 'idle'
            keys = types.SimpleNamespace(mic_on=True)

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                plg_p = td_p / 'plugins.json'
                plg_p.write_text(json.dumps({
                    'version': 1,
                    'plugins': {'muse': True, 'schedule': True, 'checkins': True, 'alarms': True},
                }), encoding='utf-8')
                pol_p = td_p / 'muse_policy.json'
                inbox_p = td_p / 'muse_inbox.json'
                pol = client_web._muse_policy
                assert pol is not None
                pol.save_policy({'permissions': {k: True for k in pol.PERMISSION_IDS}}, path=pol_p)

                home_env = {k: v for k, v in os.environ.items() if k != 'HOME_CLIENT_URL'}
                home_env['THINKSMART_PLUGINS_FILE'] = str(plg_p)
                with mock.patch.dict(os.environ, home_env, clear=True):
                    home_app = hm.make_app(hm.Inbox(td_p / 'messages.json'), hm.CountdownStore(td_p / 'countdowns.json'))
                    home_srv = TestServer(home_app)
                    await home_srv.start_server()
                    try:
                        env_patch = {
                            'THINKSMART_PLUGINS_FILE': str(plg_p),
                            'THINKSMART_MUSE_POLICY_FILE': str(pol_p),
                            'THINKSMART_MUSE_INBOX': str(inbox_p),
                            'THINKSMART_HOME_URL': f'http://127.0.0.1:{home_srv.port}',
                        }
                        hosts_ok = hm.ALLOWED_HOSTS | {f'127.0.0.1:{home_srv.port}', f'localhost:{home_srv.port}'}
                        with mock.patch.dict(os.environ, env_patch), \
                                mock.patch.object(hm, 'ALLOWED_HOSTS', hosts_ok), \
                                mock.patch.object(client_web._plugins, 'is_plugin_enabled', return_value=True):
                            pol.invalidate_cache()
                            hook_app = client_web.make_muse_hook_app(TinyClient())
                            async with TestClient(TestServer(hook_app)) as cli:
                                # 1. Schedule list, import_grid (photo OCR), swap by subject, set_cell, set_day, clear
                                r_list = await cli.post('/home/schedule', json={'action': 'list'})
                                self.assertEqual(r_list.status, 200)
                                jl = await r_list.json()
                                self.assertEqual(len(jl['kids']), 2)

                                imp_body = {
                                    'action': 'import_grid',
                                    'kid': '大宝',
                                    'periods': 6,
                                    'grid': {
                                        '1': ['语文', '数学', '英语', '物理', '历史', '美术'],
                                        '3': ['英语', '语文', '数学', '体育', '信息', '音乐'],
                                    },
                                }
                                # Claude r108: the example it comes with is nobody's timetable, the first import just goes in
                                self.assertEqual((await cli.post('/home/schedule', json=imp_body)).status, 200)
                                # Claude r70: replacing a timetable that already has classes waits for the user's yes
                                r_imp_nc = await cli.post('/home/schedule', json=imp_body)
                                self.assertEqual(r_imp_nc.status, 409)
                                self.assertTrue((await r_imp_nc.json())['need_confirm'])
                                r_imp = await cli.post('/home/schedule', json={**imp_body, 'confirm': True})
                                self.assertEqual(r_imp.status, 200)
                                ji = await r_imp.json()
                                self.assertEqual(ji['days_imported'], 2)

                                r_swap = await cli.post('/home/schedule', json={
                                    'action': 'swap',
                                    'kid': '大宝',
                                    'from_day': '周三',
                                    'from_subject': '数学',
                                    'to_subject': '体育',
                                })
                                self.assertEqual(r_swap.status, 200)
                                jsw = await r_swap.json()
                                self.assertEqual(jsw['from']['old'], '数学')
                                self.assertEqual(jsw['from']['new'], '体育')

                                r_verify = await cli.post('/home/schedule', json={'action': 'list', 'kid': '大宝', 'day': '3'})
                                jv = await r_verify.json()
                                self.assertEqual(jv['kids'][0]['grid']['3'][:4], ['英语', '语文', '体育', '数学'])

                                # Same subject twice on day 2 -> 409 disambiguation
                                await cli.post('/home/schedule', json={'action': 'set_day', 'kid': 'kid2', 'day': '2', 'subjects': ['数学', '数学', '语文', '体育', '音乐', '美术']})
                                r_amb = await cli.post('/home/schedule', json={'action': 'swap', 'kid': 'kid2', 'from_day': '2', 'from_subject': '数学', 'to_subject': '体育'})
                                self.assertEqual(r_amb.status, 409)

                                r_cell = await cli.post('/home/schedule', json={'action': 'set_cell', 'kid': '二宝', 'day': '1', 'period': 2, 'subject': '编程'})
                                self.assertEqual(r_cell.status, 200)
                                # Claude r70: clearing a timetable that has classes needs the user's yes first
                                r_clr_nc = await cli.post('/home/schedule', json={'action': 'clear', 'kid': '二宝'})
                                self.assertEqual(r_clr_nc.status, 409)
                                self.assertTrue((await r_clr_nc.json())['need_confirm'])
                                r_clr = await cli.post('/home/schedule', json={'action': 'clear', 'kid': '二宝', 'confirm': True})
                                self.assertEqual(r_clr.status, 200)

                                # 2. Check-ins: create, list with slot_status, auto-punch, unpunch, toggle, update, delete
                                r_cadd = await cli.post('/home/checkin', json={
                                    'action': 'create',
                                    'title': '滴眼药水',
                                    'who': '二宝',
                                    'times': ['08:00', '20:00'],
                                    'meal': '睡前',
                                })
                                self.assertEqual(r_cadd.status, 200)
                                jca = await r_cadd.json()
                                cid = jca['item']['id']

                                r_cl = await cli.post('/home/checkin', json={'action': 'list'})
                                jcl = await r_cl.json()
                                self.assertEqual(jcl['items'][0]['id'], cid)
                                self.assertEqual(len(jcl['items'][0]['slot_status']), 2)

                                r_punch = await cli.post('/home/checkin', json={'action': 'punch', 'keyword': '眼药水'})
                                self.assertEqual(r_punch.status, 200)
                                jp = await r_punch.json()
                                self.assertEqual(jp['slot'], '08:00')
                                self.assertGreaterEqual(jp['done'], 1)

                                r_unp = await cli.post('/home/checkin', json={'action': 'unpunch', 'id': cid})
                                self.assertEqual(r_unp.status, 200)
                                self.assertEqual((await r_unp.json())['slot'], '08:00')

                                r_tog = await cli.post('/home/checkin', json={'action': 'toggle', 'id': cid, 'enabled': False})
                                self.assertEqual(r_tog.status, 200)
                                self.assertFalse((await r_tog.json())['enabled'])

                                r_upd = await cli.post('/home/checkin', json={'action': 'update', 'id': cid, 'title': '低浓度阿托品', 'enabled': True})
                                self.assertEqual(r_upd.status, 200)

                                r_del = await cli.post('/home/checkin', json={'action': 'delete', 'keyword': '阿托品'})
                                self.assertEqual(r_del.status, 200)

                                # Permission gates: disabling home_write blocks edits with 403, list still works
                                pol.save_policy({'permissions': {'home_write': False, 'home_read': True}}, path=pol_p)
                                self.assertEqual((await cli.post('/home/schedule', json={'action': 'list'})).status, 200)
                                self.assertEqual((await cli.post('/home/schedule', json={'action': 'swap', 'from_day': '1', 'from_period': 1, 'to_period': 2})).status, 403)
                                self.assertEqual((await cli.post('/home/checkin', json={'action': 'list'})).status, 200)
                                self.assertEqual((await cli.post('/home/checkin', json={'action': 'punch', 'keyword': 'x'})).status, 403)
                    finally:
                        await home_srv.close()

        asyncio.run(_run())

    def test_scenes_and_broadcast_with_volume_restore(self):
        try:
            from thinksmart_client import web as client_web
        except (ImportError, OSError) as exc:
            self.skipTest(f'thinksmart_client runtime unavailable: {exc}')

        class FakeScreen:
            def __init__(self):
                self.blanked = 0
                self.poked = 0

            def blank_now(self):
                self.blanked += 1

            def poke(self):
                self.poked += 1

        class SceneClient:
            def __init__(self):
                self.cfg = {'port': 8090}
                self.volume = 65
                self.screen_phase = 'awake'
                self.screen_night = False
                self.state = 'idle'
                self.ring = None
                self.keys = types.SimpleNamespace(mic_on=True)
                self.screen = FakeScreen()
                self.events = types.SimpleNamespace(published=[], publish=lambda ev, d: None)
                self._quiet_until = 0.0
                self._active_scene = {'name': 'normal', 'since': 0, 'prev_volume': None}
                self._scene_restore_task = None
                self.said = []
                self.broadcasts = []
                self.wakes = 0

            def _scene_snapshot(self):
                return {'name': self._active_scene['name'], 'quiet_remaining_s': 0, 'since': self._active_scene['since']}

            def _say_internal_blocked(self):
                return False

            async def device_volume(self):
                return self.volume

            async def set_volume(self, v, source='page'):
                self.volume = int(v)
                return self.volume

            async def control_display(self, power=None, **_kw):
                if power == 'on':
                    self.screen_phase = 'awake'
                return {'success': True, 'power': power}

            async def wake_screensaver(self):
                self.wakes += 1
                self.screen_phase = 'awake'

            async def say_internal(self, text, tag='', from_duck=False):
                self.said.append((text, tag))
                return True

            async def broadcast_internal(self, text, *, volume=80, repeat=1, chime=True, tag='muse-broadcast'):
                self.broadcasts.append((text, volume, repeat, chime, tag))
                return True

        async def _mock_home_app():
            app = aiohttp_web.Application()

            async def h_weather(_req):
                return aiohttp_web.json_response({'ok': True, 'city': '北京', 'now': {'temp': '8', 'text': '晴'}})

            async def h_sched(_req):
                return aiohttp_web.json_response({'ok': True, 'kids': [{'name': '大宝', 'grid': {str(i): ['语文', '数学'] for i in range(1, 7)}}]})

            app.router.add_get('/api/home/weather', h_weather)
            app.router.add_get('/api/home/schedules', h_sched)
            return app

        async def _mock_music_app():
            app = aiohttp_web.Application()

            async def m_status(_req):
                return aiohttp_web.json_response({'ok': True, 'playing': True})

            app.router.add_get('/api/music/status', m_status)
            return app

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                pol_p = td_p / 'pol.json'
                inbox_p = td_p / 'inbox.json'
                pol = client_web._muse_policy
                assert pol is not None
                pol.save_policy({
                    'permissions': {k: True for k in pol.PERMISSION_IDS},
                    'night_dnd': {'enabled': False, 'start_hour': 23, 'end_hour': 7, 'respect_screen_off': True, 'allow_urgent': True},
                }, path=pol_p)
                h_srv = TestServer(await _mock_home_app())
                m_srv = TestServer(await _mock_music_app())
                await h_srv.start_server()
                await m_srv.start_server()
                try:
                    fc = SceneClient()
                    dispatch_mock = mock.AsyncMock(return_value='ok')
                    env_patch = {
                        'THINKSMART_MUSE_POLICY_FILE': str(pol_p),
                        'THINKSMART_MUSE_INBOX': str(inbox_p),
                        'THINKSMART_HOME_URL': f'http://127.0.0.1:{h_srv.port}',
                        'THINKSMART_QQMUSIC_URL': f'http://127.0.0.1:{m_srv.port}',
                    }
                    with mock.patch.dict(os.environ, env_patch), \
                            mock.patch.object(client_web._plugins, 'is_plugin_enabled', return_value=True), \
                            mock.patch.object(client_web.muse_hook_handlers._bridge, 'dispatch_ecosystem_tool', new=dispatch_mock):
                        pol.invalidate_cache()
                        app = client_web.make_muse_hook_app(fc)
                        async with TestClient(TestServer(app)) as cli:
                            # Goodnight macro: blanks screen, drops volume 65->35, starts rain sleep music
                            gn = await cli.post('/device/scene', json={'scene': '晚安', 'minutes': 30, 'sound': '雨声'})
                            self.assertEqual(gn.status, 200)
                            self.assertEqual(fc.volume, 35)
                            self.assertEqual(fc.screen.blanked, 1)
                            self.assertEqual(fc.screen_phase, 'blank')
                            dispatch_mock.assert_awaited_with('self.music.play', {'query': '雨声', 'sleep_minutes': 30})

                            # Morning macro: wakes screen, restores saved prev_volume 65, speaks brief
                            mo = await cli.post('/device/scene', json={'scene': 'morning'})
                            self.assertEqual(mo.status, 200)
                            self.assertEqual(fc.volume, 65)
                            self.assertEqual(fc.screen_phase, 'awake')
                            await asyncio.sleep(0.02)
                            self.assertEqual(len(fc.said), 1)
                            self.assertIn('北京', fc.said[0][0])

                            # Quiet macro: pauses playing music, sets volume=0, suppresses non-urgent broadcast/say
                            qu = await cli.post('/device/scene', json={'scene': 'quiet', 'minutes': 45})
                            self.assertEqual(qu.status, 200)
                            self.assertEqual(fc.volume, 0)
                            self.assertGreater(fc._quiet_until, 0.0)
                            dispatch_mock.assert_awaited_with('self.music.control', {'action': 'pause'})

                            b_sil = await (await cli.post('/broadcast', json={'text': '普通通知'})).json()
                            self.assertTrue(b_sil['silent'])
                            self.assertEqual(b_sil['reason'], 'quiet_scene')
                            self.assertEqual(fc.broadcasts, [])

                            # Urgent broadcast penetrates quiet scene
                            b_urg = await (await cli.post('/broadcast', json={'text': '快递放门口了', 'volume': 90, 'repeat': 2, 'urgent': True, 'who': '爸爸'})).json()
                            self.assertFalse(b_urg['silent'])
                            self.assertEqual(b_urg['volume'], 90)
                            await asyncio.sleep(0.02)
                            self.assertEqual(len(fc.broadcasts), 1)
                            self.assertIn('爸爸传话：快递放门口了', fc.broadcasts[0][0])

                            # Busy alarm blocks broadcast with 409
                            fc.ring = {'items': [{'id': 1}]}
                            self.assertEqual((await cli.post('/broadcast', json={'text': 'x', 'urgent': True})).status, 409)
                            fc.ring = None

                            # Normal macro clears quiet & restores volume 65
                            nm = await cli.post('/device/scene', json={'scene': 'normal'})
                            self.assertEqual(nm.status, 200)
                            self.assertEqual(fc._quiet_until, 0.0)
                            self.assertEqual(fc.volume, 65)
                finally:
                    if fc._scene_restore_task is not None and not fc._scene_restore_task.done():
                        fc._scene_restore_task.cancel()
                    await m_srv.close()
                    await h_srv.close()

        asyncio.run(_run())

    @unittest.skipIf(np is None, 'numpy required')
    def test_client_broadcast_internal_holds_and_always_restores_volume(self):
        try:
            from thinksmart_client import alarms as cl_alarms, app as cl_app
        except (ImportError, OSError) as exc:
            self.skipTest(f'thinksmart_client runtime unavailable: {exc}')

        async def _run():
            vol_box = {'v': 40}
            pushed_samples = []
            trimmed = []

            c = cl_app.Client.__new__(cl_app.Client)
            c.volume = 40
            c.held_volume = None
            c.volume_lock = asyncio.Lock()
            c.state = 'idle'
            c.ring = None
            c._internal_say_playing = False
            c._ticker_wake = asyncio.Event()
            c._ring_state_path = lambda: Path('/tmp/nonexistent-r68-ring-vol.json')
            c._say_internal_blocked = lambda: False

            async def _fake_speech(_text):
                return _wav_bytes(0.05)

            c._speech = _fake_speech
            c._clip_sound = cl_app.Client._clip_sound

            class FakePlayer:
                def __init__(self):
                    self.cnt = 0

                def push(self, arr):
                    pushed_samples.append(len(arr))
                    self.cnt += 1

                def buffered(self):
                    return 0.0

                def trim(self, _v):
                    trimmed.append(1)

            c.audio = types.SimpleNamespace(player=FakePlayer(), background=None)

            async def fake_get_vol():
                return vol_box['v']

            async def fake_set_vol(v):
                vol_box['v'] = int(v)

            with mock.patch.object(cl_app.mcp, 'get_volume', side_effect=fake_get_vol), \
                    mock.patch.object(cl_app.mcp, 'set_volume', side_effect=fake_set_vol), \
                    mock.patch.object(cl_app, 'fit_tts_text', side_effect=lambda s: s), \
                    mock.patch.object(cl_alarms, 'reminder_chime', return_value=np.zeros((2400, 2), np.float32)), \
                    mock.patch.object(c, '_write_ring_state', side_effect=lambda: None):
                ok = await c.broadcast_internal('准备吃饭啦', volume=88, repeat=2, chime=True)
                self.assertTrue(ok)
                self.assertTrue(pushed_samples and pushed_samples[0] > 4800)
                self.assertEqual(vol_box['v'], 40)
                self.assertIsNone(c.held_volume)

                # Even if player.push raises, volume MUST still restore to 40
                def _boom(_arr):
                    raise RuntimeError('audio write boom')

                c.audio.player.push = _boom
                ok_err = await c.broadcast_internal('异常测试', volume=92, repeat=1, chime=False)
                self.assertFalse(ok_err)
                self.assertEqual(vol_box['v'], 40)
                self.assertIsNone(c.held_volume)

        asyncio.run(_run())


@unittest.skipIf(aiohttp is None, 'aiohttp required')
class ProactiveReporterAndRelayTests(unittest.TestCase):
    def test_push_report_fire_and_forget_and_quick_relay_routes(self):
        try:
            from thinksmart_client import muse_api, web as client_web
        except (ImportError, OSError) as exc:
            self.skipTest(f'thinksmart_client runtime unavailable: {exc}')

        hm = _load_mod('test_thinksmart_home_relay_r68', HOME_PY)

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                sock_p = str(td_p / 'muse.sock')
                inbox_p = td_p / 'inbox.json'
                plg_p = td_p / 'plugins.json'
                plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True}}), encoding='utf-8')
                seen_wire: list[dict] = []

                async def _mock_muse(reader, writer):
                    try:
                        line = await reader.readline()
                        req = json.loads(line.decode('utf-8'))
                        seen_wire.append(req)
                        writer.write(json.dumps({'ok': True, 'result': {'message_id': 'rp-123456'}}).encode('utf-8') + b'\n')
                        await writer.drain()
                    finally:
                        writer.close()

                srv = await asyncio.start_unix_server(_mock_muse, path=sock_p)
                try:
                    class MinimalClient:
                        cfg = {'port': 8090}
                        state = 'idle'
                        keys = types.SimpleNamespace(mic_on=True)
                        ptt_held = False
                        voice = types.SimpleNamespace(status=lambda: {'ok': True})
                        events = types.SimpleNamespace(queues=set(), publish=lambda *_a: None)

                        async def end(self, *_a, **_kw):
                            pass

                        async def abort(self, *_a, **_kw):
                            pass

                        async def ptt_start(self, *_a, **_kw):
                            pass

                        async def ptt_stop(self, *_a, **_kw):
                            pass

                        def cancel_internal_say(self, *_a, **_kw):
                            return 0

                    fc = MinimalClient()
                    with mock.patch.dict(os.environ, {'THINKSMART_MUSE_SOCK': sock_p, 'THINKSMART_MUSE_INBOX': str(inbox_p), 'THINKSMART_PLUGINS_FILE': str(plg_p)}), \
                            mock.patch.object(client_web, '_make_client_display', return_value=None), \
                            mock.patch.object(muse_api.plugins, 'is_plugin_enabled', return_value=True), \
                            mock.patch.object(client_web._plugins, 'is_plugin_enabled', return_value=True):
                        c_app = client_web.make_app(fc, display_ctl=None)
                        c_srv = TestServer(c_app)
                        await c_srv.start_server()
                        try:
                            with mock.patch.object(hm, 'CLIENT_API', f'http://127.0.0.1:{c_srv.port}'):
                                h_app = hm.make_app(hm.Inbox(td_p / 'hm_msg.json'), hm.CountdownStore(td_p / 'hm_cd.json'))
                                async with TestClient(TestServer(h_app)) as h_cli:
                                    r = await h_cli.post(
                                        '/api/home/muse/quick-relay',
                                        headers={'Host': '127.0.0.1:8095'},
                                        json={'text': '我放学/回到家了'},
                                    )
                                    self.assertEqual(r.status, 200)
                                    rj = await r.json()
                                    self.assertTrue(rj['ok'])
                                    self.assertEqual(len(seen_wire), 1)
                                    self.assertNotIn('wait', seen_wire[0])
                                    self.assertIn('家里大屏快捷传话', seen_wire[0]['message'])
                                    saved = muse_api.read_inbox()
                                    self.assertEqual(saved[0]['status'], 'report')
                                    self.assertEqual(saved[0]['text'], '我放学/回到家了')
                        finally:
                            await c_srv.close()
                finally:
                    srv.close()
                    await srv.wait_closed()

        asyncio.run(_run())

    def test_proactive_reporter_triggers_dedup_and_thresholds(self):
        from thinksmart_client import muse_api, muse_proactive

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                pol_p = td_p / 'pol.json'
                pol = muse_api._muse_policy()
                assert pol is not None
                pol.save_policy({
                    'proactive_reports': {
                        'enabled': True,
                        'missed_alarm': True,
                        'overdue_checkin': True,
                        'overdue_minutes': 30,
                        'server_offline': True,
                        'late_night_light': True,
                        'late_night_hour': 23,
                        'late_night_lux': 25,
                    },
                }, path=pol_p)

                pushes: list[tuple[str, str]] = []
                badge_state = {'ok': True, 'bad': True, 'text': '1离线'}
                lux_val = {'lux': 35.0}

                async def _mock_home_app():
                    app = aiohttp_web.Application()

                    async def h_checkins(_req):
                        return aiohttp_web.json_response({
                            'ok': True,
                            'today': '2026-12-14',
                            'items': [{'id': 'c1', 'title': '阿莫西林', 'who': '大宝', 'enabled': True, 'active_today': True, 'times': ['08:00']}],
                            'today_log': {},
                            'due_map': {'c1|08:00': True},
                        })

                    app.router.add_get('/api/home/checkins', h_checkins)
                    return app

                async def _mock_mon_app():
                    app = aiohttp_web.Application()

                    async def m_badge(_req):
                        return aiohttp_web.json_response(dict(badge_state))

                    async def m_state(_req):
                        return aiohttp_web.json_response({'servers': [{'id': 1, 'name': '日本节点', 'alive': False}, {'id': 2, 'name': '香港', 'alive': True}]})

                    app.router.add_get('/api/badge', m_badge)
                    app.router.add_get('/api/state', m_state)
                    return app

                h_srv = TestServer(await _mock_home_app())
                m_srv = TestServer(await _mock_mon_app())
                await h_srv.start_server()
                await m_srv.start_server()
                try:
                    fake_client = types.SimpleNamespace(
                        display=types.SimpleNamespace(snapshot=lambda: {'lux': lux_val['lux']}),
                    )

                    async def fake_push(_cli, text: str, *, category: str = 'report', **_kw):
                        pushes.append((category, text))
                        return 200, {'ok': True}

                    rep = muse_proactive.MuseProactiveReporter(
                        fake_client,
                        home_url=f'http://127.0.0.1:{h_srv.port}',
                        monitor_url=f'http://127.0.0.1:{m_srv.port}',
                    )
                    with mock.patch.dict(os.environ, {'THINKSMART_MUSE_POLICY_FILE': str(pol_p)}), \
                            mock.patch.object(muse_proactive.plugins, 'is_plugin_enabled', return_value=True), \
                            mock.patch.object(muse_proactive.muse_api, 'push_report', side_effect=fake_push):
                        pol.invalidate_cache()
                        # 1. Missed alarm pushes once and deduplicates repeat
                        ok1 = await rep.notify_missed_alarm([{'id': 7, 'kind': 'alarm', 'label': '早起', 'when': '07:00'}], 1797100000.0)
                        ok2 = await rep.notify_missed_alarm([{'id': 7, 'kind': 'alarm', 'label': '早起', 'when': '07:00'}], 1797100000.0)
                        self.assertTrue(ok1)
                        self.assertFalse(ok2)
                        self.assertEqual(pushes[-1][0], 'missed_alarm')

                        # Reset cooldown timer for sequential unit assertions
                        rep._last_push_mono = 0.0
                        async with aiohttp.ClientSession() as sess:
                            # 2. Overdue checkin: 08:20 (only 20m < 30m) does NOT fire; 08:35 (35m >= 30m) fires ONCE
                            self.assertEqual(await rep.check_overdue_checkins(sess, datetime(2026, 12, 14, 8, 20, tzinfo=timezone.utc)), 0)
                            self.assertEqual(await rep.check_overdue_checkins(sess, datetime(2026, 12, 14, 8, 35, tzinfo=timezone.utc)), 1)
                            self.assertEqual(await rep.check_overdue_checkins(sess, datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)), 0)
                            self.assertIn('阿莫西林', pushes[-1][1])

                            # 3. Monitor alert: bad->offline alert with node name, deduplicated on repeat, recovery when bad=False
                            self.assertEqual(await rep.check_monitor_alert(sess), 1)
                            self.assertIn('日本节点', pushes[-1][1])
                            self.assertEqual(await rep.check_monitor_alert(sess), 0)
                            badge_state['bad'] = False
                            badge_state['text'] = ''
                            self.assertEqual(await rep.check_monitor_alert(sess), 1)
                            self.assertEqual(pushes[-1][0], 'monitor_recover')

                        # 4. Late-night light requires 2 consecutive hits at/after 23:00 and deduplicates same night
                        rep._last_push_mono = 0.0
                        dt_night = datetime(2026, 12, 14, 23, 15, tzinfo=timezone.utc)
                        self.assertEqual(await rep.check_late_night_light(dt_night), 0)  # 1st hit
                        self.assertEqual(await rep.check_late_night_light(dt_night), 1)  # 2nd hit triggers
                        rep._last_push_mono = 0.0
                        self.assertEqual(await rep.check_late_night_light(dt_night), 0)  # deduplicated
                finally:
                    await m_srv.close()
                    await h_srv.close()

        asyncio.run(_run())


if __name__ == '__main__':
    unittest.main()
