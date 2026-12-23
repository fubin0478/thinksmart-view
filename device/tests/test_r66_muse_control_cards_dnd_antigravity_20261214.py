#!/opt/thinksmart/client/current/.venv/bin/python
"""r66 (Antigravity, 2026-12-14): Muse 4-pillar integration — device control, home brief, intel cards + QR, Night DND + Admin policy."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import http.server
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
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
CLIENT_ROOT = (
    (DEV_DIR / 'xiaozhi-client')
    if IS_REPO
    else (
        Path('/opt/thinksmart/client/1.0.0-self')
        if Path('/opt/thinksmart/client/1.0.0-self').is_dir()
        else Path('/opt/thinksmart/client/current')
    )
)
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
HOME_PY = (DEV_DIR / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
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


class PolicyAndNightDndTests(unittest.TestCase):
    def setUp(self):
        self.pol = _load_mod('thinksmart_muse_policy_r66', SYS_BIN / 'thinksmart_muse_policy.py')
        self.pol.invalidate_cache()

    def test_01_defaults_save_atomic_0600_and_validation(self):
        self.assertEqual(len(self.pol.PERMISSION_SPECS), 24)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'sub' / 'muse_policy.json'
            snap = self.pol.public_snapshot(p)
            self.assertEqual(snap['version'], 1)
            self.assertTrue(all(snap['permissions'][k] for k in self.pol.PERMISSION_IDS))
            self.assertEqual(snap['night_dnd']['start_hour'], 23)
            self.assertEqual(snap['night_dnd']['end_hour'], 7)

            saved = self.pol.save_policy(
                {
                    'permissions': {'device_display': False, 'home_write': False},
                    'night_dnd': {'start_hour': 22, 'end_hour': 6, 'allow_urgent': False},
                },
                path=p,
            )
            self.assertFalse(saved['permissions']['device_display'])
            self.assertFalse(saved['permissions']['home_write'])
            self.assertTrue(saved['permissions']['device_status'])
            self.assertEqual(saved['night_dnd']['start_hour'], 22)
            self.assertEqual(saved['night_dnd']['end_hour'], 6)
            self.assertFalse(saved['night_dnd']['allow_urgent'])
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            self.assertTrue(self.pol.is_allowed('device_status', path=p))
            self.assertFalse(self.pol.is_allowed('device_display', path=p))

            for bad in (
                {},
                {'permissions': {'nonexistent_perm': True}},
                {'permissions': {'device_display': 'yes'}},
                {'night_dnd': {'start_hour': True}},
                {'night_dnd': {'start_hour': 24}},
                {'night_dnd': {'end_hour': -1}},
                {'night_dnd': {'enabled': 1}},
            ):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    self.pol.save_policy(bad, path=p)

    def test_02_night_dnd_windows_screen_sleep_and_urgent_tiers(self):
        pol = self.pol.normalize_policy({
            'night_dnd': {
                'enabled': True,
                'start_hour': 23,
                'end_hour': 7,
                'respect_screen_off': True,
                'allow_urgent': True,
            }
        })
        day_dt = datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc)
        night_dt = datetime(2026, 12, 14, 23, 30, tzinfo=timezone.utc)
        early_dt = datetime(2026, 12, 14, 6, 59, tzinfo=timezone.utc)
        wake_dt = datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc)

        awake_cli = types.SimpleNamespace(screen_phase='awake', screen_night=False, screen=types.SimpleNamespace(dimmed=False))
        blank_cli = types.SimpleNamespace(screen_phase='blank', screen_night=False, screen=types.SimpleNamespace(dimmed=False))
        saver_day_cli = types.SimpleNamespace(screen_phase='saver', screen_night=False, screen=types.SimpleNamespace(dimmed=False))
        saver_night_cli = types.SimpleNamespace(screen_phase='saver', screen_night=True, screen=types.SimpleNamespace(dimmed=True))

        # Daytime awake & daytime non-dark screensaver -> not silent
        self.assertFalse(self.pol.evaluate_dnd(awake_cli, now_dt=day_dt, policy=pol)['silent'])
        self.assertFalse(self.pol.evaluate_dnd(saver_day_cli, now_dt=day_dt, policy=pol)['silent'])
        self.assertFalse(self.pol.evaluate_dnd(awake_cli, now_dt=wake_dt, policy=pol)['silent'])

        # Night window -> silent unless urgent=True & allow_urgent=True
        res_night = self.pol.evaluate_dnd(awake_cli, now_dt=night_dt, policy=pol)
        self.assertTrue(res_night['silent'])
        self.assertEqual(res_night['reason'], 'night_dnd_window')
        self.assertTrue(self.pol.evaluate_dnd(awake_cli, now_dt=early_dt, policy=pol)['silent'])

        res_urgent = self.pol.evaluate_dnd(awake_cli, urgent=True, now_dt=night_dt, policy=pol)
        self.assertFalse(res_urgent['silent'])
        self.assertTrue(res_urgent['urgent_override'])
        self.assertEqual(res_urgent['reason'], 'urgent_override')

        # Strict DND when allow_urgent=False blocks even urgent=True
        strict_pol = self.pol.normalize_policy({'night_dnd': {**pol['night_dnd'], 'allow_urgent': False}})
        res_strict = self.pol.evaluate_dnd(awake_cli, urgent=True, now_dt=night_dt, policy=strict_pol)
        self.assertTrue(res_strict['silent'])
        self.assertEqual(res_strict['reason'], 'night_dnd_strict')

        # Screen sleeping outside window triggers silent DND
        self.assertEqual(self.pol.evaluate_dnd(blank_cli, now_dt=day_dt, policy=pol)['reason'], 'night_dnd_screen')
        self.assertTrue(self.pol.evaluate_dnd(saver_night_cli, now_dt=day_dt, policy=pol)['silent'])

    def test_03_sanitize_card_and_url_safety(self):
        good = self.pol.sanitize_card({
            'title': '大阪特价机票',
            'metric': '¥680',
            'delta': '-28%',
            'badge': '降价提醒',
            'tone': 'good',
            'body': '春秋航空含税往返降至 680 元',
            'url': 'https://example.com/flight?id=1',
            'url_label': '扫码订票',
        })
        self.assertIsNotNone(good)
        self.assertEqual(good['url'], 'https://example.com/flight?id=1')
        self.assertEqual(good['tone'], 'good')

        bad_url = self.pol.sanitize_card({
            'title': '测试',
            'body': '详情',
            'url': 'javascript:alert(1)',
            'tone': 'invalid_tone',
        })
        self.assertIsNotNone(bad_url)
        self.assertNotIn('url', bad_url)
        self.assertEqual(bad_url['tone'], 'info')
        self.assertIsNone(self.pol.sanitize_card({'title': '  ', 'body': ''}))


class CommandsDescriptorContractTests(unittest.TestCase):
    def test_all_11_descriptors_match_meta_sdk_rules(self):
        name_re = re.compile(r'[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+')
        reserved = ('system.', 'file.', 'device.', 'link.')
        allowed_keys = {'description', 'exec', 'required', 'optional', 'timeout_ms'}
        param_types = {'string', 'integer', 'number', 'boolean', 'object', 'array'}

        files = sorted(COMMANDS_D.glob('*.json'))
        expected = {
            'thinksmart.alarm.json',
            'thinksmart.broadcast.json',
            'thinksmart.camera.call.json',
            'thinksmart.camera.snap.json',
            'thinksmart.card.json',
            'thinksmart.converse.json',
            'thinksmart.device.display.json',
            'thinksmart.device.music.json',
            'thinksmart.device.navigate.json',
            'thinksmart.device.scene.json',
            'thinksmart.device.sensors.json',
            'thinksmart.device.status.json',
            'thinksmart.env.weather.json',
            'thinksmart.home.brief.json',
            'thinksmart.home.checkin.json',
            'thinksmart.home.countdown.json',
            'thinksmart.home.message.json',
            'thinksmart.home.schedule.json',
            'thinksmart.mic.listen.json',
            'thinksmart.monitor.nodes.json',
            'thinksmart.music.library.json',
            'thinksmart.notify.json',
            'thinksmart.ops.lan.json',
            'thinksmart.ops.ssh.json',
            'thinksmart.photo.control.json',
            'thinksmart.proxy.clash.json',
            'thinksmart.family.json',
            'thinksmart.storage.json',
            'thinksmart.sys.diag.json',
            'thinksmart.time.json',
            'thinksmart.tutor.history.json',
            'thinksmart.xiaozhi.memory.json',
        }
        self.assertEqual({f.name for f in files}, expected)
        for p in files:
            cmd_name = p.stem
            self.assertLessEqual(len(cmd_name), 64)
            self.assertIsNotNone(name_re.fullmatch(cmd_name), cmd_name)
            self.assertFalse(cmd_name.startswith(reserved), cmd_name)
            data = json.loads(p.read_text(encoding='utf-8'))
            self.assertIsInstance(data, dict)
            self.assertTrue(set(data).issubset(allowed_keys), f'{p.name}: {set(data) - allowed_keys}')
            self.assertIsInstance(data.get('description'), str)
            self.assertTrue(data['description'].strip())
            argv = data.get('exec')
            self.assertIsInstance(argv, list)
            self.assertTrue(os.path.isabs(argv[0]))
            self.assertIn('-B', argv)
            tmo = data.get('timeout_ms', 30000)
            self.assertTrue(isinstance(tmo, int) and not isinstance(tmo, bool) and 1 <= tmo <= 600000)
            req = data.get('required', {})
            opt = data.get('optional', {})
            self.assertFalse(set(req) & set(opt), p.name)
            for sec_name, sec in (('required', req), ('optional', opt)):
                self.assertIsInstance(sec, dict)
                for k, pspec in sec.items():
                    self.assertEqual(set(pspec), {'type', 'description'}, f'{p.name} {sec_name}.{k}')
                    self.assertIn(pspec['type'], param_types, f'{p.name} {sec_name}.{k}')


class HookSubprocessOverUnixSocketTests(unittest.TestCase):
    def test_all_new_subcommands_route_exclusively_over_unix_socket(self):
        hook = _load_mod('thinksmart_muse_hook_r66', SYS_BIN / 'thinksmart-muse-hook')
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
            inbox_p = Path(td) / 'inbox.json'
            srv = UnixHTTP(sock_p, H)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                env = {k: v for k, v in os.environ.items() if k != 'THINKSMART_CLIENT_HTTP'}
                with mock.patch.object(hook, 'DEFAULT_HOOK_SOCK', sock_p), \
                        mock.patch.object(hook, '_plugin_enabled', return_value=True), \
                        mock.patch.dict(os.environ, {**env, 'THINKSMART_MUSE_INBOX': str(inbox_p)}, clear=True):
                    cases = [
                        ('notify', {'text': '快递到了', 'urgent': True}, '/say'),
                        ('card', {'title': '机票降价', 'body': '大阪 680 元', 'metric': '¥680', 'url': 'https://example.com'}, '/card'),
                        ('device_status', {}, '/device/status'),
                        ('device_display', {'brightness': 60, 'theme': 'dark'}, '/device/display'),
                        ('device_navigate', {'page': 'weather', 'city': '北京'}, '/device/navigate'),
                        ('device_music', {'action': 'pause'}, '/device/music'),
                        ('home_message', {'text': '今晚六点回家吃饭', 'who': '爸爸'}, '/home/message'),
                        ('home_message', {'action': 'list', 'limit': 5}, '/home/message'),
                        ('home_message', {'action': 'delete', 'id': '0123456789ab'}, '/home/message'),
                        ('home_message', {'action': 'delete', 'latest': True}, '/home/message'),
                        ('home_message', {'action': 'delete', 'all': True}, '/home/message'),
                        ('home_message', {'action': 'cancel', 'keyword': '喝水'}, '/home/message'),
                        ('home_countdown', {'action': 'add', 'title': '期中考试', 'date': '2026-12-28'}, '/home/countdown'),
                        ('home_countdown', {'action': 'delete', 'id': 'abcdef012345'}, '/home/countdown'),
                        ('home_countdown', {'action': 'delete', 'all': True}, '/home/countdown'),
                        ('alarm', {'action': 'list', 'kind': 'alarm'}, '/alarm'),
                        ('alarm', {'action': 'delete', 'id': 3}, '/alarm'),
                        ('alarm', {'action': 'delete', 'keyword': '晨练', 'time': '07:00:00'}, '/alarm'),
                        ('alarm', {'action': 'delete', 'all': True}, '/alarm'),
                        ('alarm', {'action': 'stop'}, '/alarm'),
                        ('alarm', {'action': 'snooze', 'minutes': 15}, '/alarm'),
                        ('home_brief', {'sections': ['schedules', 'checkins']}, '/home/brief'),
                    ]
                    for sub, params, expected_path in cases:
                        rc, out = hook._SUBCMDS[sub](params)
                        self.assertEqual(rc, 0, f'{sub} {params} -> {out}')
                        self.assertTrue(out['ok'], sub)
                        self.assertEqual(got[-1][0], expected_path)

                    # Invalid CRUD types/bounds fail before sending over socket
                    for sub, bad_params in (
                        ('alarm', {'action': 'delete', 'id': True}),
                        ('alarm', {'action': 'delete', 'all': 'yes'}),
                        ('alarm', {'action': 'snooze', 'minutes': 99}),
                        ('alarm', {'action': 'bogus'}),
                        ('home_message', {'action': 'list', 'limit': True}),
                        ('home_message', {'action': 'delete', 'all': 'yes'}),
                        ('home_message', {'action': 'bogus'}),
                        ('home_countdown', {'action': 'delete', 'all': 'yes'}),
                    ):
                        rc_bad, out_bad = hook._SUBCMDS[sub](bad_params)
                        self.assertEqual(rc_bad, 1, f'expected rc=1 for {sub} {bad_params}')
                        self.assertFalse(out_bad.get('ok'))

                # Verify 403 permission denial does not pollute inbox on notify and propagates forbidden on alarm
                with mock.patch.object(hook, '_post_local_json', return_value=(403, {'ok': False, 'forbidden': True, 'permission': 'notify_card', 'error': '未开启权限'})), \
                        mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': str(inbox_p)}):
                    before_cnt = len(json.loads(inbox_p.read_text(encoding='utf-8')))
                    rc_f, out_f = hook._cmd_notify({'text': '被拦截通知'})
                    self.assertEqual(rc_f, 1)
                    self.assertTrue(out_f.get('forbidden'))
                    after_cnt = len(json.loads(inbox_p.read_text(encoding='utf-8')))
                    self.assertEqual(before_cnt, after_cnt)

                    with mock.patch.object(hook, '_post_local_json', return_value=(403, {'ok': False, 'forbidden': True, 'permission': 'alarms', 'error': '未开启闹钟权限'})):
                        rc_a, out_a = hook._cmd_alarm({'label': '测试闹钟', 'time': '08:00'})
                        self.assertEqual(rc_a, 1)
                        self.assertTrue(out_a.get('forbidden'))
                        self.assertEqual(out_a.get('permission'), 'alarms')
            finally:
                srv.shutdown()
                srv.server_close()


class UiContractsTests(unittest.TestCase):
    def test_home_and_admin_ui_contracts(self):
        home_html = HOME_HTML.read_text(encoding='utf-8')
        css = home_html[home_html.index('<style id="muse-page-css">'):home_html.index('</head>')]
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [])
        sizes = [int(x) for x in re.findall(r'font-size:\s*(\d+)px', css)]
        self.assertTrue(sizes and min(sizes) >= 15, sizes)
        for marker in (
            '.ms-card-wrap', '.ms-card-metric', '.ms-card-qr', '.ms-dnd-pill',
            'function buildMuseQrSvg(', 'card-item', 'night_dnd',
        ):
            self.assertIn(marker, home_html)

        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        for marker in (
            'id="musePolicyPill"', 'id="btnMuseSavePolicy"', 'id="museDndEn"',
            'id="museDndStart"', 'id="museDndEnd"', 'id="museDndScreenOff"', 'id="museDndUrgent"',
            'musePerm_notify_card', 'musePerm_alarms', 'musePerm_device_status',
            'musePerm_device_display', 'musePerm_device_music', 'musePerm_home_read', 'musePerm_home_write',
        ):
            self.assertIn(marker, adm_html)
        # Muse 的权限有自己的保存条，不算进「设置」那条
        policy = adm_html[adm_html.index('<section class="view" data-view="muse"'):adm_html.index('<section class="view" data-view="cfg"')]
        for key in ('musePerm_notify_card', 'musePerm_device_display', 'musePerm_home_write', 'museDndEn', 'museDndUrgent', 'museSaveBar'):
            self.assertIn(f'id="{key}"', policy)
        self.assertIn("window.addEventListener('load', () => { if (mpMuseOpen()) renderMuseStatus(false); });", home_html)

    def test_ota_parity_includes_policy_and_commands_d_restart(self):
        ota_src = (SYS_BIN / 'thinksmart_ota.py').read_text(encoding='utf-8')
        ctl_src = (SYS_SBIN / 'thinksmart-ota-ctl').read_text(encoding='utf-8')
        self.assertIn("'thinksmart_muse_policy.py'", ota_src)
        self.assertIn("'/usr/local/bin/thinksmart_muse_policy.py': {'client', 'admin'}", ctl_src)
        self.assertIn("startswith('/etc/musegadget/commands.d/')", ctl_src)
        self.assertIn("'thinksmart-muse-pair.service'", ctl_src)


@unittest.skipIf(aiohttp is None, 'aiohttp required')
class HookAppAndAdminEndToEndTests(unittest.TestCase):
    def test_full_4_pillars_and_admin_policy(self):
        try:
            from thinksmart_client import muse_api, web as client_web
        except (ImportError, OSError) as exc:
            self.skipTest(f'thinksmart_client runtime unavailable: {exc}')

        class FakeScreen:
            def __init__(self):
                self.level = 70
                self.dimmed = False
                self.blanked = 0
                self.poked = 0

            def blank_now(self):
                self.blanked += 1

            def poke(self):
                self.poked += 1

            def dim(self, on):
                self.dimmed = bool(on)

        class FakeEvents:
            def __init__(self):
                self.published = []

            def publish(self, ev, data):
                self.published.append((ev, data))

        class FakeClient:
            def __init__(self):
                self.cfg = {'port': 8090, 'muse_wake_enabled': True}
                self.volume = 55
                self.alarm_volume = 70
                self.screen_phase = 'awake'
                self.screen_night = False
                self.screensaver = {'enabled': True, 'minutes': 3, 'style': 'black', 'night_skip': True}
                self.state = 'idle'
                self.keys = types.SimpleNamespace(mic_on=True)
                self.hub = types.SimpleNamespace(connected=True)
                self.screen = FakeScreen()
                self.events = FakeEvents()
                self.display = types.SimpleNamespace(snapshot=lambda: {'level': self.screen.level, 'auto': False, 'lux': 42, 'screen_on': self.screen_phase != 'blank', 'dimmed': False})
                self.said = []
                self.navs = []
                self.states = []
                self.preview_wake_calls = 0
                self.alarms = [{'id': 1, 'kind': 'alarm', 'type': '闹钟', 'label': '早起', 'when': '明天 07:00', 'in': '9小时', 'repeat': 'daily'}]
                self._blank_after_reply = False
                self._preview_style = 'black'
                self._screen_preview = True

            def set_state(self, st):
                self.states.append((st, self.screen_phase))

            async def say_internal(self, text, tag='', from_duck=False):
                self.said.append((text, tag))
                return True

            async def device_volume(self):
                return self.volume

            async def set_volume(self, v, source='page'):
                self.volume = int(v)
                return self.volume

            async def set_alarm_volume(self, volume=None, change=None):
                self.alarm_volume = int(volume)
                return self.alarm_volume

            async def control_display(self, power=None, auto_brightness=None, theme=None, level=None, change=None):
                notes = []
                out = {'success': True}
                if theme:
                    out['theme'] = theme
                    notes.append(f'主题:{theme}')
                if level is not None:
                    self.screen.level = int(level)
                    out['level'] = self.screen.level
                    notes.append(f'亮度:{self.screen.level}%')
                if isinstance(auto_brightness, bool):
                    out['auto_brightness'] = auto_brightness
                if power == 'on':
                    self.screen_phase = 'awake'
                    self.preview_wake_calls += 1
                    out['power'] = 'on'
                    notes.append('亮屏')
                out['message'] = '；'.join(notes)
                return out

            async def preview_screensaver(self, style=None):
                if self.screen_phase != 'awake':
                    raise AssertionError('flip/classic saver preview must wake blanked screen first')
                self.screen_phase = 'saver'
                return {'phase': 'saver', 'style': style or 'flip', 'night': False}

            async def wake_screensaver(self):
                self.screen_phase = 'awake'
                return {'phase': 'awake'}

            def navigate_screen(self, page='home', section=None, city=None, query=None):
                self.navs.append((page, section, city, query))
                return {'success': True, 'page': page, 'label': page}

            def alarm_view(self):
                return {'items': list(self.alarms), 'missed': [], 'synced': True}

            async def create_alarm(self, **kw):
                return {'id': 'al2', **kw}

        home_posts = []

        async def _mock_home_app():
            app = aiohttp_web.Application()

            async def h_weather(_req):
                return aiohttp_web.json_response({'ok': True, 'city': '北京', 'now': {'temp': '6', 'text': '晴'}, 'air': {'aqi': '35'}, 'daily': []})

            async def h_sched(_req):
                day_map = {str(i): ['语文', '数学'] for i in range(1, 7)}
                return aiohttp_web.json_response({'ok': True, 'version': 2, 'kids': [{'name': '大宝', 'grid': day_map}]})

            async def h_checkins(_req):
                return aiohttp_web.json_response({'ok': True, 'today': '2026-12-14', 'done': 1, 'total': 2, 'pending': 1, 'due_now': 1, 'due_label': '19:00 滴眼药水'})

            async def h_cds_get(_req):
                return aiohttp_web.json_response({'ok': True, 'items': [{'title': '期末考', 'days': 12, 'date': '2026-12-26', 'pinned': True}]})

            async def h_cds_tool(req):
                d = await req.json()
                home_posts.append(('countdown', d))
                return aiohttp_web.json_response({'ok': True, 'text': f"倒数日:{d.get('action')}:{d.get('title', 'ok')}"})

            async def h_state(_req):
                return aiohttp_web.json_response({
                    'timer': {'phase': 'idle'},
                    'messages': {'unread': 1, 'recent': [{'who': '妈妈', 'src': 'phone', 'text': '记得带伞', 'at': 1797120000}]},
                })

            async def h_msg_post(req):
                d = await req.json()
                home_posts.append(('message', d))
                return aiohttp_web.json_response({'ok': True, 'message': {'id': 'm1', 'text': d['text'], 'quiet': bool(d.get('quiet'))}})

            app.router.add_get('/api/home/weather', h_weather)
            app.router.add_get('/api/home/schedules', h_sched)
            app.router.add_get('/api/home/checkins', h_checkins)
            app.router.add_get('/api/home/countdowns', h_cds_get)
            app.router.add_post('/api/home/countdowns/tool', h_cds_tool)
            app.router.add_get('/api/home/state', h_state)
            app.router.add_post('/api/home/messages', h_msg_post)
            return app

        async def _mock_music_app():
            app = aiohttp_web.Application()

            async def m_status(_req):
                return aiohttp_web.json_response({'ok': True, 'playing': True, 'paused': False, 'track': {'title': '晴天', 'singer': '周杰伦'}, 'mode': 'list'})

            app.router.add_get('/api/music/status', m_status)
            return app

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                inbox_p = td_p / 'inbox.json'
                pol_p = td_p / 'muse_policy.json'
                pol = client_web._muse_policy
                assert pol is not None
                pol.save_policy({
                    'permissions': {k: True for k in pol.PERMISSION_IDS},
                    'night_dnd': {'enabled': False, 'start_hour': 23, 'end_hour': 7, 'respect_screen_off': True, 'allow_urgent': True},
                }, path=pol_p)

                home_srv = TestServer(await _mock_home_app())
                mus_srv = TestServer(await _mock_music_app())
                await home_srv.start_server()
                await mus_srv.start_server()
                try:
                    env_patch = {
                        'THINKSMART_MUSE_INBOX': str(inbox_p),
                        'THINKSMART_MUSE_POLICY_FILE': str(pol_p),
                        'THINKSMART_HOME_URL': f'http://127.0.0.1:{home_srv.port}',
                        'THINKSMART_QQMUSIC_URL': f'http://127.0.0.1:{mus_srv.port}',
                    }
                    fc = FakeClient()
                    flags = {'muse': True, 'alarms': True, 'qqmusic': True, 'schedule': True, 'checkins': True, 'countdown': True}
                    dispatch_mock = mock.AsyncMock(return_value='已暂停音乐')
                    with mock.patch.dict(os.environ, env_patch), \
                            mock.patch.object(client_web._plugins, 'is_plugin_enabled', side_effect=lambda pid: flags.get(pid, True)), \
                            mock.patch.object(client_web.muse_hook_handlers._bridge, 'dispatch_ecosystem_tool', new=dispatch_mock):
                        pol.invalidate_cache()
                        app = client_web.make_muse_hook_app(fc)
                        async with TestClient(TestServer(app)) as cli:
                            # Security regressions remain locked
                            self.assertEqual((await cli.post('/api/settings', json={})).status, 404)
                            self.assertEqual((await cli.post('/', json={})).status, 404)

                            # Pillar 1: status, display (remote off immediately blanks!), navigate, music
                            st_r = await cli.post('/device/status', json={})
                            self.assertEqual(st_r.status, 200)
                            st_j = await st_r.json()
                            self.assertEqual(st_j['volume'], 55)
                            self.assertEqual(st_j['music']['title'], '晴天')
                            self.assertEqual(st_j['weather']['city'], '北京')

                            dp_r = await cli.post('/device/display', json={'volume': 40, 'brightness': 65, 'theme': 'dark', 'power': 'off'})
                            self.assertEqual(dp_r.status, 200)
                            self.assertEqual(fc.volume, 40)
                            self.assertEqual(fc.screen.level, 65)
                            self.assertEqual(fc.screen.blanked, 1)
                            self.assertFalse(fc._blank_after_reply)
                            self.assertIsNone(fc._preview_style)
                            self.assertFalse(fc._screen_preview)
                            self.assertEqual(fc.screen_phase, 'blank')
                            self.assertIn(('idle', 'blank'), fc.states)

                            # Switching to flip screensaver while blank wakes screen before preview
                            sv_r = await cli.post('/device/display', json={'screensaver': 'flip'})
                            self.assertEqual(sv_r.status, 200)
                            self.assertGreaterEqual(fc.preview_wake_calls, 1)
                            self.assertEqual(fc.screen_phase, 'saver')

                            nv_r = await cli.post('/device/navigate', json={'page': 'weather', 'city': '北京'})
                            self.assertEqual(nv_r.status, 200)
                            self.assertEqual(fc.navs[-1][0], 'weather')

                            ms_r = await cli.post('/device/music', json={'action': 'status'})
                            self.assertEqual(ms_r.status, 200)
                            self.assertEqual((await ms_r.json())['track']['title'], '晴天')
                            mc_r = await cli.post('/device/music', json={'action': 'pause'})
                            self.assertEqual(mc_r.status, 200)

                            # action=play maps minutes->sleep_minutes & until->sleep_until and validates types
                            mp_r = await cli.post('/device/music', json={'action': 'play', 'query': '雨声', 'minutes': 30, 'until': '23:30'})
                            self.assertEqual(mp_r.status, 200)
                            self.assertEqual(
                                dispatch_mock.call_args.args,
                                ('self.music.play', {'query': '雨声', 'allow_open_ui': True, 'sleep_minutes': 30, 'sleep_until': '23:30'}),
                            )
                            self.assertEqual((await cli.post('/device/music', json={'action': 'play', 'query': '雨声', 'minutes': True})).status, 400)
                            self.assertEqual((await cli.post('/device/music', json={'action': 'ambient', 'preset': 'rain', 'layer_gain': 2.0})).status, 400)
                            self.assertEqual((await cli.post('/device/music', json={'action': 'sleep_timer', 'tracks': True})).status, 400)

                            # Pillar 2: home message, countdown, read-only brief
                            fc.screen_phase = 'awake'
                            hm_r = await cli.post('/home/message', json={'text': '早点休息', 'who': '爸爸', 'speak': False})
                            self.assertEqual(hm_r.status, 200)
                            self.assertFalse(home_posts[-1][1]['quiet'])

                            hc_bad = await cli.post('/home/countdown', json={'action': 'add', 'title': 'x', 'lunar_month': True})
                            self.assertEqual(hc_bad.status, 400)
                            hc_r = await cli.post('/home/countdown', json={'action': 'add', 'title': '旅游', 'date': '2026-12-30'})
                            self.assertEqual(hc_r.status, 200)

                            hb_r = await cli.post('/home/brief', json={})
                            self.assertEqual(hb_r.status, 200)
                            hb_j = await hb_r.json()
                            self.assertIn('大宝', hb_j['summary'])
                            self.assertEqual(hb_j['brief']['checkins']['done'], 1)
                            self.assertEqual(hb_j['brief']['messages']['unread'], 1)

                            # Pillar 3: Intel card + QR + inbox persistence
                            c_r = await cli.post('/card', json={
                                'title': '大阪机票降价',
                                'metric': '¥680',
                                'delta': '-28%',
                                'tone': 'good',
                                'body': '低于预算',
                                'url': 'https://example.com/deals/1',
                            })
                            self.assertEqual(c_r.status, 200)
                            c_j = await c_r.json()
                            self.assertTrue(c_j['spoken'])
                            self.assertFalse(c_j['silent'])
                            inbox_read = muse_api.read_inbox()
                            card_items = [x for x in inbox_read if x.get('status') == 'card']
                            self.assertEqual(len(card_items), 1)
                            self.assertEqual(card_items[0]['card']['metric'], '¥680')
                            self.assertEqual(card_items[0]['card']['url'], 'https://example.com/deals/1')

                            # Pillar 4A: Night DND quiet vs urgent override vs strict mode
                            pol.save_policy({'night_dnd': {'enabled': True, 'respect_screen_off': True, 'allow_urgent': True}}, path=pol_p)
                            fc.screen_phase = 'blank'
                            fc.said.clear()
                            dnd_card = await cli.post('/card', json={'title': '普通简报', 'body': '夜间不应响'})
                            dnd_j = await dnd_card.json()
                            self.assertTrue(dnd_j['silent'])
                            self.assertFalse(dnd_j['spoken'])
                            self.assertEqual(fc.said, [])

                            dnd_msg = await cli.post('/home/message', json={'text': '夜间静默留言', 'speak': True})
                            self.assertTrue((await dnd_msg.json())['silent'])
                            self.assertTrue(home_posts[-1][1]['quiet'])
                            self.assertEqual(fc.said, [])

                            urg_card = await cli.post('/card', json={'title': '重要提醒', 'body': '演出开票', 'urgent': True})
                            urg_j = await urg_card.json()
                            self.assertFalse(urg_j['silent'])
                            self.assertTrue(urg_j['spoken'])
                            self.assertEqual(len(fc.said), 1)

                            pol.save_policy({'night_dnd': {'allow_urgent': False}}, path=pol_p)
                            strict_say = await cli.post('/say', json={'text': '紧急消息也要静音', 'urgent': True})
                            self.assertTrue((await strict_say.json())['silent'])

                            # Pillar 4B: All 7 Admin permission switches enforce 403
                            pol.save_policy({'permissions': {k: False for k in pol.PERMISSION_IDS}}, path=pol_p)
                            for ep, payload in (
                                ('/say', {'text': 'x'}),
                                ('/card', {'title': 't', 'body': 'b'}),
                                ('/alarm', {'label': 'a', 'time': '20:00'}),
                                ('/device/status', {}),
                                ('/device/display', {'brightness': 50}),
                                ('/device/navigate', {'page': 'home'}),
                                ('/device/music', {'action': 'status'}),
                                ('/home/message', {'text': 'hi'}),
                                ('/home/countdown', {'action': 'list'}),
                                ('/home/countdown', {'action': 'add', 'title': 'x', 'date': '2026-12-30'}),
                                ('/home/brief', {}),
                            ):
                                fr = await cli.post(ep, json=payload)
                                self.assertEqual(fr.status, 403, f'{ep} expected 403')
                                self.assertTrue((await fr.json()).get('forbidden'))
                finally:
                    await mus_srv.close()
                    await home_srv.close()

        asyncio.run(_run())

        # Night DND silences async muse-done completions in both main /api/voice/say and _watch_async_completion
        async def _run_async_dnd():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                inbox_p = td_p / 'inbox.json'
                pol_p = td_p / 'muse_policy.json'
                sock_p = str(td_p / 'muse.sock')
                pol = client_web._muse_policy
                assert pol is not None
                pol.save_policy({
                    'permissions': {k: True for k in pol.PERMISSION_IDS},
                    'night_dnd': {'enabled': True, 'start_hour': 23, 'end_hour': 7, 'respect_screen_off': True, 'allow_urgent': True},
                }, path=pol_p)
                fc = FakeClient()
                fc.screen_phase = 'blank'
                fc.voice = types.SimpleNamespace(status=lambda: {'ok': True})
                fc.events = types.SimpleNamespace(queues=set(), publish=lambda *_a: None)

                async def _noop(*_a, **_kw):
                    return None

                fc.end = _noop
                fc.abort = _noop
                fc.ptt_start = _noop
                fc.ptt_stop = _noop
                fc.cancel_internal_say = lambda *_a, **_kw: 0
                fc.cfg['port'] = 8090

                async def _mock_muse_sock(reader, writer):
                    try:
                        await reader.readline()
                        ev = {
                            'type': 'chat_event',
                            'event': {
                                'type': 'event',
                                'event': 'delta.message_done',
                                'payload': {'message_id': 'm1', 'reply_to_message_id': 'u1', 'text': '已查好演唱会时间'},
                            },
                        }
                        done_ev = {
                            'type': 'chat_event',
                            'event': {'type': 'event', 'event': 'task.status', 'payload': {'status': 'completed', 'parent_message_id': 'u1'}},
                        }
                        writer.write(b'{"type":"ready"}\n')
                        writer.write(json.dumps(ev, ensure_ascii=False).encode('utf-8') + b'\n')
                        writer.write(json.dumps(done_ev, ensure_ascii=False).encode('utf-8') + b'\n')
                        await writer.drain()
                    finally:
                        writer.close()

                srv = await asyncio.start_unix_server(_mock_muse_sock, path=sock_p)
                try:
                    with mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': str(inbox_p), 'THINKSMART_MUSE_POLICY_FILE': str(pol_p), 'THINKSMART_MUSE_WATCH_SEC': '5'}), \
                            mock.patch.object(client_web, '_make_client_display', return_value=None), \
                            mock.patch.object(client_web._plugins, 'is_plugin_enabled', return_value=True):
                        pol.invalidate_cache()
                        main_app = client_web.make_app(fc, display_ctl=fc.display)
                        async with TestClient(TestServer(main_app)) as main_cli:
                            r_dnd = await main_cli.post('/api/voice/say', json={'text': '后台任务完成', 'tag': 'muse-done'}, headers={'X-TS-Internal': '1'})
                            self.assertEqual(r_dnd.status, 200)
                            j_dnd = await r_dnd.json()
                            self.assertTrue(j_dnd['silent'])
                            self.assertFalse(j_dnd['queued'])
                            self.assertEqual(fc.said, [])

                            # Non-muse tags still speak normally
                            r_oth = await main_cli.post('/api/voice/say', json={'text': '闹钟提醒', 'tag': 'alarm-note'}, headers={'X-TS-Internal': '1'})
                            self.assertEqual(r_oth.status, 200)
                            self.assertTrue((await r_oth.json())['queued'])
                            await asyncio.sleep(0.05)

                        fc.said.clear()
                        await muse_api._watch_async_completion(fc, sock_p, {'message_id': 'u1'})
                        self.assertEqual(fc.said, [])
                        saved_items = muse_api.read_inbox()
                        self.assertEqual(len(saved_items), 1)
                        self.assertTrue(saved_items[0].get('silent'))
                finally:
                    srv.close()
                    await srv.wait_closed()

        asyncio.run(_run_async_dnd())

        # Admin status & config endpoints manage permissions + night_dnd
        adm = _load_mod('test_thinksmart_admin_r66', ADMIN_PY)
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            state_dir = td_p / 'admin-state'
            plg_p = td_p / 'plugins.json'
            plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True}}), encoding='utf-8')
            pol_p = td_p / 'muse_policy.json'
            fake_ctl = td_p / 'fake-ctl'
            fake_ctl.write_text('#!/usr/bin/env python3\nimport json\nprint(json.dumps({"ok": True, "installed": True, "token_set": True, "token_valid": True, "paired": True, "service_active": True, "connected": True, "commands_count": 11, "pairing": {"active": False, "state": "idle"}}))\n', encoding='utf-8')
            os.chmod(fake_ctl, 0o755)

            async def _run_adm():
                saved_attrs = {k: getattr(adm, k) for k in ('STATE_DIR', 'MUSE_CTL', 'MUSE_INBOX_FILE', 'CLIENT_CFG')}
                adm.STATE_DIR = state_dir
                adm.MUSE_CTL = str(fake_ctl)
                adm.MUSE_INBOX_FILE = td_p / 'inbox.json'
                adm.CLIENT_CFG = td_p / 'client.json'
                adm.CLIENT_CFG.write_text('{}', encoding='utf-8')
                try:
                    with mock.patch.dict(os.environ, {'THINKSMART_PLUGINS_FILE': str(plg_p), 'THINKSMART_MUSE_POLICY_FILE': str(pol_p)}):
                        if getattr(adm, '_ts_muse_policy', None) is not None:
                            adm._ts_muse_policy.invalidate_cache()
                        app = adm.make_app(adm.Admin())
                        async with TestClient(TestServer(app)) as cli:
                            hdr = {'Origin': f'http://127.0.0.1:{cli.server.port}'}
                            st = await cli.get('/admin/api/muse/status')
                            self.assertEqual(st.status, 200)
                            sj = await st.json()
                            self.assertIn('policy', sj)
                            self.assertEqual(len(sj['policy']['permission_specs']), 24)

                            bad_cfg = await cli.post('/admin/api/muse/config', json={'night_dnd': {'start_hour': 99}}, headers=hdr)
                            self.assertEqual(bad_cfg.status, 400)

                            ok_cfg = await cli.post(
                                '/admin/api/muse/config',
                                json={'permissions': {'device_display': False, 'home_write': False}, 'night_dnd': {'start_hour': 22, 'allow_urgent': False}},
                                headers=hdr,
                            )
                            self.assertEqual(ok_cfg.status, 200)
                            oj = await ok_cfg.json()
                            self.assertFalse(oj['policy']['permissions']['device_display'])
                            self.assertFalse(oj['policy']['permissions']['home_write'])
                            self.assertEqual(oj['policy']['night_dnd']['start_hour'], 22)
                            self.assertFalse(oj['policy']['night_dnd']['allow_urgent'])
                finally:
                    for k, v in saved_attrs.items():
                        setattr(adm, k, v)

            asyncio.run(_run_adm())

    def test_alarm_message_countdown_crud_over_hook_app(self):
        try:
            from thinksmart_client import web as client_web
        except (ImportError, OSError) as exc:
            self.skipTest(f'thinksmart_client runtime unavailable: {exc}')

        class CrudClient:
            def __init__(self):
                self.cfg = {'port': 8090, 'muse_wake_enabled': True}
                self.screen_phase = 'awake'
                self.screen_night = False
                self.state = 'idle'
                self.keys = types.SimpleNamespace(mic_on=True)
                self.ring = None
                self.alarms = [
                    {'id': 1, 'kind': 'alarm', 'type': '闹钟', 'label': '早起', 'when': '明天 7:00', 'in': '9小时', 'repeat': '每天'},
                    {'id': 2, 'kind': 'reminder', 'type': '提醒', 'label': '吃药提醒 · 维生素', 'when': '明天 08:00', 'in': '10小时'},
                    {'id': 3, 'kind': 'alarm', 'type': '闹钟', 'label': '早起备份', 'when': '明天 07:00', 'in': '9小时'},
                    {'id': 4, 'kind': 'reminder', 'type': '提醒', 'label': '收快递', 'when': '今天 18:00', 'in': '2小时'},
                ]
                self.stopped_calls = 0
                self.snoozed_calls = []

            def alarm_view(self):
                return {'items': [dict(x) for x in self.alarms], 'missed': [], 'synced': True, 'ringing': self.ring}

            async def create_alarm(self, **kw):
                nxt = max([x['id'] for x in self.alarms] or [0]) + 1
                item = {'id': nxt, 'kind': kw.get('kind', 'alarm'), 'type': '闹钟', 'label': kw.get('label', ''), 'when': f"今天 {kw.get('time', '21:00')}", 'in': '3小时'}
                self.alarms.append(item)
                return item

            async def delete_alarm(self, item_id: int):
                for idx, it in enumerate(self.alarms):
                    if it['id'] == item_id:
                        return self.alarms.pop(idx)
                return None

            async def stop_alarm(self):
                self.stopped_calls += 1
                if self.ring:
                    self.ring = None
                    return True
                return False

            async def snooze_alarm(self, minutes: int = 10):
                self.snoozed_calls.append(minutes)
                return [{'id': 1, 'kind': 'alarm', 'type': '闹钟', 'label': '早起', 'snoozed': True}]

        msgs_store = [
            {'id': 'a1b2c3d4e501', 'text': '晚上吃饺子', 'who': '妈妈', 'source': 'phone', 'kind': 'text', 'at': 1797120020, 'read_at': None, 'due': None, 'fired': False},
            {'id': 'a1b2c3d4e502', 'text': '记得喝水', 'who': '爸爸', 'source': 'screen', 'kind': 'text', 'at': 1797120010, 'read_at': None, 'due': 1797123600, 'fired': False},
            {'id': 'a1b2c3d4e503', 'text': '今晚吃什么', 'who': '姐姐', 'source': 'phone', 'kind': 'text', 'at': 1797120000, 'read_at': 1797120005, 'due': None, 'fired': False},
        ]
        home_calls = []

        async def _mock_home_app():
            app = aiohttp_web.Application()

            async def h_state(_req):
                return aiohttp_web.json_response({
                    'timer': {'phase': 'running', 'mode': 'countdown', 'label': '敷面膜', 'remaining': 120},
                    'messages': {'unread': 1, 'recent': list(msgs_store)},
                })

            async def h_msgs_get(req):
                lim = int(req.query.get('limit', 20))
                return aiohttp_web.json_response({'messages': list(msgs_store[:lim])})

            async def h_msg_del(req):
                d = await req.json()
                mid = d.get('id')
                for idx, m in enumerate(msgs_store):
                    if m['id'] == mid:
                        msgs_store.pop(idx)
                        home_calls.append(('msg_del', mid))
                        return aiohttp_web.json_response({'ok': True})
                return aiohttp_web.json_response({'ok': False, 'error': '这条留言已经不在了'}, status=404)

            async def h_msg_cancel(req):
                d = await req.json()
                mid = d.get('id')
                for idx, m in enumerate(msgs_store):
                    if m['id'] == mid and m.get('due') and not m.get('fired'):
                        msgs_store.pop(idx)
                        home_calls.append(('msg_cancel', mid))
                        return aiohttp_web.json_response({'ok': True})
                return aiohttp_web.json_response({'ok': False}, status=404)

            async def h_cds_get(_req):
                return aiohttp_web.json_response({'ok': True, 'items': [{'id': 'fedcba987654', 'title': '期末考', 'days': 12, 'date': '2026-12-26', 'pinned': True}]})

            async def h_cds_tool(req):
                d = await req.json()
                home_calls.append(('cd_tool', d))
                if d.get('action') == 'list':
                    return aiohttp_web.json_response({'ok': True, 'items': [{'id': 'fedcba987654', 'title': '期末考', 'days': 12}], 'text': '期末考'})
                if d.get('action') == 'delete' and d.get('all') is True:
                    return aiohttp_web.json_response({'ok': True, 'deleted': [{'id': 'fedcba987654', 'title': '期末考'}], 'count': 1, 'text': '已删除全部 1 条倒数日'})
                return aiohttp_web.json_response({'ok': True, 'removed': {'id': d.get('id', ''), 'title': '期末考'}, 'text': '已删除倒数日「期末考」'})

            app.router.add_get('/api/home/state', h_state)
            app.router.add_get('/api/home/messages', h_msgs_get)
            app.router.add_post('/api/home/messages/delete', h_msg_del)
            app.router.add_post('/api/home/messages/cancel', h_msg_cancel)
            app.router.add_get('/api/home/countdowns', h_cds_get)
            app.router.add_post('/api/home/countdowns/tool', h_cds_tool)
            return app

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                inbox_p = td_p / 'inbox.json'
                pol_p = td_p / 'muse_policy.json'
                pol = client_web._muse_policy
                assert pol is not None
                pol.save_policy({'permissions': {k: True for k in pol.PERMISSION_IDS}}, path=pol_p)
                home_srv = TestServer(await _mock_home_app())
                await home_srv.start_server()
                try:
                    env_patch = {
                        'THINKSMART_MUSE_INBOX': str(inbox_p),
                        'THINKSMART_MUSE_POLICY_FILE': str(pol_p),
                        'THINKSMART_HOME_URL': f'http://127.0.0.1:{home_srv.port}',
                    }
                    fc = CrudClient()
                    dispatch_mock = mock.AsyncMock(return_value='已停止')
                    with mock.patch.dict(os.environ, env_patch), \
                            mock.patch.object(client_web._plugins, 'is_plugin_enabled', return_value=True), \
                            mock.patch.object(client_web.muse_hook_handlers._bridge, 'dispatch_ecosystem_tool', new=dispatch_mock):
                        pol.invalidate_cache()
                        app = client_web.make_muse_hook_app(fc)
                        async with TestClient(TestServer(app)) as cli:
                            # Alarms: list includes desk timer id=0 + normal items
                            al_list = await cli.post('/alarm', json={'action': 'list'})
                            self.assertEqual(al_list.status, 200)
                            alj = await al_list.json()
                            self.assertEqual(alj['count'], 5)
                            self.assertEqual(alj['items'][0]['id'], 0)

                            # Delete by normalized time 07:00 matches both 7:00 & 07:00 -> 409 disambiguation
                            amb_r = await cli.post('/alarm', json={'action': 'delete', 'time': '07:00'})
                            self.assertEqual(amb_r.status, 409)
                            self.assertEqual(len((await amb_r.json())['matches']), 2)

                            # Exact keyword '早起' resolves uniquely over '早起备份'
                            ex_r = await cli.post('/alarm', json={'action': 'delete', 'keyword': '早起'})
                            self.assertEqual(ex_r.status, 200)
                            self.assertEqual((await ex_r.json())['deleted'][0]['id'], 1)

                            # Delete by explicit id & missing id 404
                            id_r = await cli.post('/alarm', json={'action': 'delete', 'id': 4})
                            self.assertEqual(id_r.status, 200)
                            miss_r = await cli.post('/alarm', json={'action': 'delete', 'id': 999})
                            self.assertEqual(miss_r.status, 404)

                            # Claude r70: all=True first asks for the user's yes (nothing deleted), then runs with confirm
                            ids_before = [x['id'] for x in fc.alarms]
                            all_nc = await cli.post('/alarm', json={'action': 'delete', 'all': True})
                            self.assertEqual(all_nc.status, 409)
                            self.assertTrue((await all_nc.json())['need_confirm'])
                            self.assertEqual([x['id'] for x in fc.alarms], ids_before)
                            # Delete all=True skips check-in medication reminder (id=2) & stops desk timer (id=0)
                            all_r = await cli.post('/alarm', json={'action': 'delete', 'all': True, 'confirm': True})
                            self.assertEqual(all_r.status, 200)
                            all_j = await all_r.json()
                            self.assertEqual(all_j['count'], 2)
                            self.assertEqual([x['id'] for x in fc.alarms], [2])
                            dispatch_mock.assert_awaited_with('self.home.timer', {'action': 'stop'})

                            # Stop & snooze
                            fc.ring = {'items': [{'id': 2, 'kind': 'reminder', 'label': '吃药'}]}
                            stp_j = await (await cli.post('/alarm', json={'action': 'stop'})).json()
                            self.assertTrue(stp_j['stopped'])
                            snz_j = await (await cli.post('/alarm', json={'action': 'snooze', 'minutes': 15})).json()
                            self.assertEqual(snz_j['minutes'], 15)
                            self.assertEqual(fc.snoozed_calls, [15])

                            # Home messages: list, cancel pending reminder, delete by keyword/latest/all
                            ml_r = await cli.post('/home/message', json={'action': 'list', 'limit': 10})
                            self.assertEqual(ml_r.status, 200)
                            self.assertEqual((await ml_r.json())['count'], 3)

                            mc_r = await cli.post('/home/message', json={'action': 'cancel', 'keyword': '喝水'})
                            self.assertEqual(mc_r.status, 200)
                            self.assertIn(('msg_cancel', 'a1b2c3d4e502'), home_calls)

                            md_amb = await cli.post('/home/message', json={'action': 'delete', 'keyword': '吃'})
                            self.assertEqual(md_amb.status, 409)

                            md_lat = await cli.post('/home/message', json={'action': 'delete', 'latest': True})
                            self.assertEqual(md_lat.status, 200)
                            self.assertEqual((await md_lat.json())['deleted'][0]['id'], 'a1b2c3d4e501')

                            md_nc = await cli.post('/home/message', json={'action': 'delete', 'all': True})
                            self.assertEqual(md_nc.status, 409)
                            self.assertTrue((await md_nc.json())['need_confirm'])
                            self.assertEqual(len(msgs_store), 1)
                            md_all = await cli.post('/home/message', json={'action': 'delete', 'all': True, 'confirm': True})
                            self.assertEqual(md_all.status, 200)
                            self.assertEqual((await md_all.json())['count'], 1)
                            self.assertEqual(msgs_store, [])

                            # Home countdowns forward id & all and propagate items/deleted
                            cd_l = await (await cli.post('/home/countdown', json={'action': 'list'})).json()
                            self.assertEqual(cd_l['items'][0]['id'], 'fedcba987654')
                            cd_d = await (await cli.post('/home/countdown', json={'action': 'delete', 'id': 'fedcba987654'})).json()
                            self.assertEqual(cd_d['removed']['id'], 'fedcba987654')
                            cd_nc = await cli.post('/home/countdown', json={'action': 'delete', 'all': True})
                            self.assertEqual(cd_nc.status, 409)
                            self.assertEqual((await cd_nc.json())['items'][0]['id'], 'fedcba987654')
                            self.assertFalse(any(c[0] == 'cd_tool' and c[1].get('all') for c in home_calls))
                            cd_all = await (await cli.post('/home/countdown', json={'action': 'delete', 'all': True, 'confirm': True})).json()
                            self.assertEqual(cd_all['count'], 1)

                            # Home brief includes ids for alarms, countdowns, and messages
                            msgs_store.append({'id': 'a1b2c3d4e509', 'who': '爸爸', 'src': 'phone', 'text': '晚饭好了', 'at': 1797120099})
                            br_j = await (await cli.post('/home/brief', json={})).json()
                            self.assertEqual(br_j['brief']['alarms']['items'][0]['id'], 2)
                            self.assertEqual(br_j['brief']['countdowns']['items'][0]['id'], 'fedcba987654')
                            self.assertEqual(br_j['brief']['messages']['recent'][0]['id'], 'a1b2c3d4e509')

                            # Permissions block list (home_read) and delete (alarms, home_write)
                            pol.save_policy({'permissions': {'alarms': False, 'home_read': False, 'home_write': False}}, path=pol_p)
                            for ep, payload in (
                                ('/alarm', {'action': 'list'}),
                                ('/alarm', {'action': 'delete', 'id': 2}),
                                ('/home/message', {'action': 'list'}),
                                ('/home/message', {'action': 'delete', 'all': True}),
                                ('/home/countdown', {'action': 'delete', 'all': True}),
                            ):
                                self.assertEqual((await cli.post(ep, json=payload)).status, 403, f'{ep} {payload}')
                finally:
                    await home_srv.close()

        asyncio.run(_run())

    def test_home_py_countdown_and_message_crud_endpoints(self):
        hm = _load_mod('test_thinksmart_home_r66', HOME_PY)

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                plg_p = td_p / 'plugins.json'
                plg_p.write_text(json.dumps({'version': 1, 'plugins': {'countdown': True}}), encoding='utf-8')
                inbox = hm.Inbox(td_p / 'messages.json')
                cd_store = hm.CountdownStore(td_p / 'countdowns.json')
                with mock.patch.dict(os.environ, {'THINKSMART_PLUGINS_FILE': str(plg_p)}):
                    app = hm.make_app(inbox, cd_store)
                    hdr_int = {'Host': '127.0.0.1:8095', 'X-TS-Internal': '1'}
                    async with TestClient(TestServer(app)) as cli:
                        # Countdown tool list returns items with id; delete supports id and all=True
                        a1 = await (await cli.post('/api/home/countdowns/tool', headers=hdr_int, json={'action': 'add', 'title': '旅游', 'date': '2027-05-01'})).json()
                        a2 = await (await cli.post('/api/home/countdowns/tool', headers=hdr_int, json={'action': 'add', 'title': '开学', 'date': '2027-09-01'})).json()
                        self.assertTrue(a1['ok'] and a2['ok'])
                        lst = await (await cli.post('/api/home/countdowns/tool', headers=hdr_int, json={'action': 'list'})).json()
                        self.assertEqual(len(lst.get('items') or []), 2)
                        cid1 = a1['item']['id']

                        d1 = await (await cli.post('/api/home/countdowns/tool', headers=hdr_int, json={'action': 'delete', 'id': cid1})).json()
                        self.assertTrue(d1['ok'])
                        self.assertEqual(d1['removed']['id'], cid1)

                        dall = await (await cli.post('/api/home/countdowns/tool', headers=hdr_int, json={'action': 'delete', 'all': True})).json()
                        self.assertTrue(dall['ok'])
                        self.assertEqual(dall['count'], 1)
                        self.assertEqual(cd_store.list_enriched(), [])

                        # Home messages add + list + delete work seamlessly over internal headers
                        m1 = await (await cli.post('/api/home/messages', headers=hdr_int, json={'text': '记得关窗', 'who': '妈妈', 'quiet': True})).json()
                        self.assertTrue(m1['ok'])
                        mlst = await (await cli.get('/api/home/messages?limit=10', headers={'Host': '127.0.0.1:8095'})).json()
                        self.assertEqual(len(mlst['messages']), 1)
                        mdel = await (await cli.post('/api/home/messages/delete', headers=hdr_int, json={'id': m1['message']['id']})).json()
                        self.assertTrue(mdel['ok'])
                        mlst2 = await (await cli.get('/api/home/messages?limit=10', headers={'Host': '127.0.0.1:8095'})).json()
                        self.assertEqual(mlst2['messages'], [])

        asyncio.run(_run())


if __name__ == '__main__':
    unittest.main()
