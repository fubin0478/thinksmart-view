#!/opt/thinksmart/client/current/.venv/bin/python
"""r65 (Claude, 2026-12-14): Muse hardening, spoken-text cap, hook socket, wake verifier, Muse page.

- the musegadget account gets its home before start (the SDK runs every command there; without
  it every Muse command failed with "could not start ... /home/musegadget");
- an nftables guard keeps that account off loopback TCP and the home LAN; the three device
  commands reach the client over a Unix socket offering only "speak" and "set a reminder";
- musegadget.service runs sandboxed with memory/task limits; proxy.conf is root-only;
- spoken text is cut to the hub's 200-character limit (a longer Muse summary was not spoken),
  and the words never go to the journal;
- the local wake verifier accepts the usual ways the small model hears 你好缪斯 / 你好小智 and
  still turns away the common look-alikes;
- the Muse page keeps its ids and gains the state panel and tap-to-fill suggestions.
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import http.server
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

try:
    import aiohttp
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:
    aiohttp = None

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
SYS_SBIN = (DEV_DIR / 'system' / 'sbin') if IS_REPO else Path('/usr/local/sbin')
CLIENT_ROOT = (
    (DEV_DIR / 'xiaozhi-client') if IS_REPO
    else (Path('/opt/thinksmart/client/1.0.0-self') if Path('/opt/thinksmart/client/1.0.0-self').is_dir()
          else Path('/opt/thinksmart/client/current'))
)
HOME_HTML = (DEV_DIR / 'home' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-home/index.html')
OVERLAY_JS = (DEV_DIR / 'monitor' / 'web' / 'home_overlay.js') if IS_REPO else Path('/usr/local/share/thinksmart-monitor/home_overlay.js')
MUSE_UNIT = (DEV_DIR / 'configs' / 'systemd-system' / 'musegadget.service') if IS_REPO else Path('/etc/systemd/system/musegadget.service')

for _p in (str(SYS_BIN), str(CLIENT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _load_kws_rules():
    """kws.py with stand-ins for numpy/sherpa-onnx: only the pure token rules are used."""
    fake = {'numpy': types.ModuleType('numpy'), 'sherpa_onnx': types.ModuleType('sherpa_onnx')}
    with mock.patch.dict(sys.modules, fake):
        return _load_mod('kws_rules_r65', CLIENT_ROOT / 'thinksmart_client' / 'kws.py')


def _toks(pinyin: str) -> list[str]:
    """'nǐ hǎo miù sī' -> model tokens ['n', 'ǐ', 'h', 'ǎo', 'm', 'iù', 's', 'ī']."""
    inits = ('zh', 'ch', 'sh', 'b', 'p', 'm', 'f', 'd', 't', 'n', 'l', 'g', 'k', 'h', 'j', 'q', 'x', 'r', 'z', 'c', 's', 'y', 'w')
    out = []
    for syl in pinyin.split():
        for i in inits:
            if syl.startswith(i) and len(syl) > len(i):
                out += [i, syl[len(i):]]
                break
        else:
            out.append(syl)
    return out


class SpokenTextCap(unittest.TestCase):
    def test_fit_tts_text_respects_hub_limit(self):
        try:
            from thinksmart_client import app
        except Exception as exc:  # numpy/sounddevice missing on a dev box
            self.skipTest(f'client app not importable: {exc}')
        self.assertEqual(app.KIOSK_TTS_MAX_CHARS, 200)
        self.assertEqual(app.fit_tts_text('  好的。 '), '好的。')
        long_txt = '第一句话说完了。' * 20 + '最后一句没有标点' * 10
        out = app.fit_tts_text(long_txt)
        self.assertLessEqual(len(out), 200)
        self.assertTrue(out.endswith('。'))
        no_stop = '没' * 260
        self.assertEqual(len(app.fit_tts_text(no_stop)), 200)
        src = (CLIENT_ROOT / 'thinksmart_client' / 'app.py').read_text(encoding='utf-8')
        self.assertNotIn("did not synthesise %r", src)   # never the words in the journal
        self.assertIn('text = fit_tts_text(text)', src)


class MuseCtlHardening(unittest.TestCase):
    def setUp(self):
        self.ctl = _load_mod('thinksmart_muse_ctl_r65', SYS_SBIN / 'thinksmart-muse-ctl')

    def test_egress_guard_ruleset(self):
        rs = self.ctl.nft_guard_ruleset(999)
        self.assertIn('table inet thinksmart_muse', rs)
        self.assertIn('delete table inet thinksmart_muse', rs)   # reload replaces, never stacks
        self.assertIn('type filter hook output priority 0; policy accept;', rs)
        self.assertIn('meta skuid 999 ip daddr { 127.0.0.53, 127.0.0.54 } meta l4proto { tcp, udp } th dport 53 accept', rs)
        self.assertIn('meta skuid 999 oifname "lo" counter reject', rs)
        for net in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16', '100.64.0.0/10', 'fc00::/7', 'fe80::/10'):
            self.assertIn(net, rs)
        # the DNS accept comes before the loopback reject
        self.assertLess(rs.index('dport 53 accept'), rs.index('oifname "lo"'))
        with self.assertRaises((TypeError, ValueError)):
            self.ctl.nft_guard_ruleset('999; flush ruleset')

    def test_run_as_home_rules(self):
        ok = self.ctl._RUN_AS_HOME_RE.fullmatch
        self.assertTrue(ok('/home/musegadget'))
        self.assertTrue(ok('/var/lib/musegadget'))
        for bad in ('/', '/root', '/home', '/home/../etc', '/etc/musegadget', '/home/a/b', '/tmp/x', 'home/musegadget'):
            self.assertIsNone(ok(bad), bad)
        with tempfile.TemporaryDirectory() as td:
            pw = types.SimpleNamespace(pw_dir=os.path.join(td, 'x'), pw_uid=os.getuid(), pw_gid=os.getgid())
            self.assertEqual(self.ctl._ensure_run_as_home(pw)[0], False)   # outside /home and /var/lib

    def test_prepare_is_wired_and_fails_closed(self):
        src = (SYS_SBIN / 'thinksmart-muse-ctl').read_text(encoding='utf-8')
        self.assertIn('if sub == "_prepare":', src)
        self.assertIn("_atomic_write_text(conf, body_ini, mode=0o600", src)
        with mock.patch.object(self.ctl.pwd, 'getpwnam', side_effect=KeyError('musegadget')):
            self.assertEqual(self.ctl.cmd_prepare(), 1)
        fake_pw = types.SimpleNamespace(pw_dir='/home/musegadget', pw_uid=999, pw_gid=987)
        with mock.patch.object(self.ctl.pwd, 'getpwnam', return_value=fake_pw), \
                mock.patch.object(self.ctl, '_ensure_run_as_home', return_value=(True, 'ok')), \
                mock.patch.object(self.ctl, '_proxy_conf_path', return_value=Path('/nonexistent/proxy.conf')), \
                mock.patch.object(self.ctl, '_load_nft_guard', return_value=(False, 'nft not installed')):
            self.assertEqual(self.ctl.cmd_prepare(), 1)   # no guard -> the service does not start
        with mock.patch.object(self.ctl.pwd, 'getpwnam', return_value=fake_pw), \
                mock.patch.object(self.ctl, '_ensure_run_as_home', return_value=(True, 'ok')), \
                mock.patch.object(self.ctl, '_proxy_conf_path', return_value=Path('/nonexistent/proxy.conf')), \
                mock.patch.object(self.ctl, '_load_nft_guard', return_value=(True, 'loaded')):
            self.assertEqual(self.ctl.cmd_prepare(), 0)

    def test_service_unit_sandbox(self):
        txt = MUSE_UNIT.read_text(encoding='utf-8')
        self.assertIn('ExecStartPre=+/usr/local/sbin/thinksmart-muse-ctl _prepare', txt)
        self.assertLess(txt.index('_prepare'), txt.index('ExecStart=/opt/musegadget'))
        for line in ('NoNewPrivileges=yes', 'PrivateTmp=yes', 'PrivateDevices=yes', 'ProtectSystem=full',
                     'ProtectKernelTunables=yes', 'ProtectControlGroups=yes', 'RestrictSUIDSGID=yes',
                     'MemoryMax=384M', 'TasksMax=96', 'OOMScoreAdjust=500', 'RestartPreventExitStatus=78'):
            self.assertIn(line, txt)
        # kept: the r64 contract
        self.assertIn('ExecStartPost=/usr/local/sbin/thinksmart-muse-ctl _fix-sock', txt)
        self.assertNotIn('ProtectHome=', txt)   # the SDK runs commands in /home/musegadget


class HookSocket(unittest.TestCase):
    def test_hook_prefers_unix_socket(self):
        hook = _load_mod('thinksmart_muse_hook_r65', SYS_BIN / 'thinksmart-muse-hook')
        got = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                got.append((self.path, json.loads(body.decode('utf-8'))))
                out = b'{"ok": true, "queued": true}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        class UnixHTTP(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

            def get_request(self):
                req, _ = super().get_request()
                return req, ('local', 0)

        with tempfile.TemporaryDirectory() as td:
            sock = os.path.join(td, 'hook.sock')
            srv = UnixHTTP(sock, H)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                env = {k: v for k, v in os.environ.items() if k != 'THINKSMART_CLIENT_HTTP'}
                with mock.patch.object(hook, 'DEFAULT_HOOK_SOCK', sock), mock.patch.dict(os.environ, env, clear=True):
                    code, data = hook._post_local_json('/api/voice/say', {'text': '测试'})
                    self.assertEqual((code, data.get('ok')), (200, True))
                    code2, _ = hook._post_local_json('/api/alarms/create', {'label': '收快递', 'time': '20:00'})
                    self.assertEqual(code2, 200)
                self.assertEqual([p for p, _ in got], ['/say', '/alarm'])
                self.assertEqual(got[0][1], {'text': '测试'})
                # tests (and only tests) can still point it at loopback HTTP
                with mock.patch.object(hook, 'DEFAULT_HOOK_SOCK', sock), \
                        mock.patch.dict(os.environ, {'THINKSMART_CLIENT_HTTP': 'http://127.0.0.1:9'}):
                    code3, _ = hook._post_local_json('/api/voice/say', {'text': 'x'}, timeout=1.0)
                    self.assertEqual(code3, 0)
                self.assertEqual(len(got), 2)
            finally:
                srv.shutdown()
                srv.server_close()


@unittest.skipIf(aiohttp is None, 'aiohttp required')
class HookApp(unittest.TestCase):
    def test_only_say_and_alarm(self):
        try:
            from thinksmart_client import web
        except Exception as exc:
            self.skipTest(f'client web not importable: {exc}')

        class FakeClient:
            def __init__(self):
                self.said, self.alarms = [], []

            async def say_internal(self, text, tag='', from_duck=False):
                self.said.append((text, tag))
                return True

            async def create_alarm(self, **kw):
                self.alarms.append(kw)
                return {'id': 'a1', **{k: kw[k] for k in ('kind', 'label')}}

        async def run():
            fc = FakeClient()
            flags = {'muse': True, 'alarms': True}
            with tempfile.TemporaryDirectory() as td_pol:
                pol_p = Path(td_pol) / 'policy.json'
                pol_p.write_text(json.dumps({
                    'version': 1,
                    'permissions': {'notify_card': True, 'alarms': True},
                    'night_dnd': {'enabled': False},
                }), encoding='utf-8')
                with mock.patch.dict(os.environ, {'THINKSMART_MUSE_POLICY_FILE': str(pol_p)}), \
                        mock.patch.object(web._plugins, 'is_plugin_enabled', side_effect=lambda pid: flags.get(pid, True)):
                    if web._muse_policy is not None:
                        web._muse_policy.invalidate_cache()
                    app = web.make_muse_hook_app(fc)
                    async with TestClient(TestServer(app)) as cli:
                        r = await cli.post('/say', json={'text': '  你好  '})
                        self.assertEqual(r.status, 200)
                        await asyncio.sleep(0.05)
                        self.assertEqual(fc.said, [('你好', 'muse-notify')])
                        r = await cli.post('/alarm', json={'label': '收快递', 'time': '20:00'})
                        self.assertEqual(r.status, 200)
                        self.assertEqual(fc.alarms[0]['label'], '收快递')
                        self.assertEqual((await cli.post('/say', json={'text': ''})).status, 400)
                        self.assertEqual((await cli.get('/say')).status, 405)
                        for path in ('/api/settings', '/api/plugins', '/api/voice/say', '/api/alarms/create', '/'):
                            self.assertEqual((await cli.post(path, json={})).status, 404, path)
                        big = await cli.post('/say', data=b'x' * 20000, headers={'Content-Type': 'application/json'})
                        self.assertIn(big.status, (400, 413))   # over client_max_size: refused, nothing said
                        flags['alarms'] = False
                        self.assertEqual((await cli.post('/alarm', json={'label': 'x', 'time': '20:00'})).status, 409)
                        flags['muse'] = False
                        self.assertEqual((await cli.post('/say', json={'text': 'x'})).status, 409)
                        self.assertEqual(len(fc.said), 1)
                    if web._muse_policy is not None:
                        web._muse_policy.invalidate_cache()

        asyncio.run(run())

    def test_socket_needs_muse_group_dir(self):
        try:
            from thinksmart_client import web
        except Exception as exc:
            self.skipTest(f'client web not importable: {exc}')

        async def run():
            with tempfile.TemporaryDirectory() as td:
                # no musegadget group here (or a dir that is not group musegadget): skipped, never world-open
                r = await web.start_muse_hook_site(object(), os.path.join(td, 'hook.sock'))
                self.assertIsNone(r)
                self.assertFalse(os.path.exists(os.path.join(td, 'hook.sock')))

        asyncio.run(run())


class WakeVerifierRules(unittest.TestCase):
    """The unbiased local pass hears through a 3 MB model; these are the shapes it really produces."""

    @classmethod
    def setUpClass(cls):
        cls.K = _load_kws_rules()

    def _ok(self, label, pinyin):
        return self.K.Kws.verify_local_tokens(label, _toks(pinyin), strict_level=2)

    def test_muse_accepts_common_hearings(self):
        for heard in ('nǐ hǎo miù sī', 'nǐ hǎo méi yǒu sī', 'nǐ hǎo mò sī', 'nǐ hǎo mǒu sī', 'nǐ hǎo miū sī kàn kàn',
                      'nǐ hǎo niǔ sī', 'nǐ hǎo miù shì', 'nǐ hǎo mù sī', 'nǐ hǎo miù zī', 'hǎo méi yǒu sī',
                      'nǐ hǎo mù shì', 'nǐ hǎo miào sī', 'nǐ hǎo yòu sī', 'nǐ hǎo méi yǒu shī',
                      'nǐ hǎo méi yǒu sǐ', 'nǐ hǎo miù zī', 'nǐ hǎo mǒu zi',
                      # Real human hearings from device logs (labial bridge, near-m miàn/mìng, /m/ swallowed -> yì)
                      'nǐ hǎo wǒ men yòu sǐ', 'nǐ hòu miàn sǐ', 'nǐ hǎo yì sī', 'nǐ hǎo yù sī',
                      'nǐ hǎo mìng sī', 'nǐ hǎo men yòu sī', 'nǐ hǎo yì sī bāng wǒ chá',
                      # English "Muse": the /z/ is often lost at the end of the window
                      'nǐ hǎo méi yǒu', 'nín hǎo méi yǒu', 'nǐ hǎo miù', 'nǐ hǎo mìng'):
            ok, why = self._ok('你好缪斯', heard)
            self.assertTrue(ok, f'{heard} -> {why}')

    def test_muse_rejects_look_alikes(self):
        for heard in ('nǐ hǎo lǎo shī', 'nǐ hǎo mì shū', 'nǐ hǎo měi shù', 'nǐ hǎo mǐ sū', 'nǐ hǎo mì wù',
                      'nǐ hǎo mì shù', 'nǐ hǎo míng zì', 'nǐ hǎo shī', 'nǐ hǎo xiǎo zhì', 'nǐ hǎo niú shì',
                      'nǐ hǎo méi yǒu shì', 'nǐ hǎo méi yǒu shí jiān', 'nǐ hǎo méi yǒu shuō', 'nǐ hǎo méi shì',
                      'nǐ hǎo méi yǒu bāng wǒ', 'nǐ hǎo gōng sī', 'nǐ hǎo lǜ shī', 'nǐ hǎo nǐ yǒu sì gè',
                      'nǐ hǎo yǒu shì ma', 'méi yǒu sì gè', 'nǐ hǎo mǔ dān sī', 'nǐ hǎo méi yǒu sì gè',
                      'nǐ hǎo méi yǒu shí', 'nǐ hǎo mù zǐ', 'nǐ hǎo mì wù', 'nǐ hǎo míng',
                      'nǐ hǎo mìng yùn', 'nǐ hǎo mì', 'nǐ hǎo nǐ',
                      'bù hǎo yì sī', 'bù hǎo yì si', 'nǐ hǎo yì sī ma', 'nǐ hǎo yì si',
                      'nǐ hǎo miàn shì', 'nǐ hǎo miàn zi', 'nǐ hǎo wǒ men yǒu sì gè',
                      'nǐ hǎo wǒ men yǒu shì', 'nǐ hǎo wǒ men yǒu'):
            ok, why = self._ok('你好缪斯', heard)
            self.assertFalse(ok, f'{heard} -> {why}')

    def test_xiaozhi_accepts_and_rejects(self):
        for heard in ('nǐ hǎo xiǎo zhì', 'nǐ hǎo xiào zhì', 'nǐ hǎo xiǎo zì', 'nǐ hǎo xiǎo zhī', 'nǐ hǎo xiǎo zhè',
                      'nǐ hǎo xiǎo zhì jīn tiān tiān qì', 'nǐ hǎo xiǎo shì', 'nǐ hǎo xiàng zhì'):
            ok, why = self._ok('你好小智', heard)
            self.assertTrue(ok, f'{heard} -> {why}')
        for heard in ('nǐ hǎo xiǎo jiě', 'nǐ hǎo xiǎo zhī ma', 'nǐ hǎo xiǎo zhī liǎo', 'nǐ hǎo xiǎo zhū',
                      # r106: nǐ hǎo xiǎo jùn moved to test_r106, it is how the small model writes a real 小智
                      'nǐ hǎo xiǎo míng', 'nǐ hǎo xiǎo zhōu', 'nǐ hǎo lǎo shī', 'nǐ hǎo xiǎo zi',
                      'nǐ hǎo xiǎo zhēn yáo', 'nǐ hǎo xū yào qù', 'xiǎo zhì tóng xué', 'nǐ hǎo xiào shì',
                      'nǐ hǎo xiào sǐ le'):
            ok, why = self._ok('你好小智', heard)
            self.assertFalse(ok, f'{heard} -> {why}')


class MusePage(unittest.TestCase):
    def test_layout_contract(self):
        html = HOME_HTML.read_text(encoding='utf-8')
        for marker in ('id="museSide"', 'data-state="off"', 'id="museStateTtl"', 'id="museStateSub"', 'id="museTasks"',
                       'class="ms-body"', 'class="ms-main"', 'function renderMuseStage(d)', 'data-muse-sug',
                       'html.tskb-open .mpage .ms-side { display: none; }', 'id="museLiveBar"', 'id="museChips"'):
            self.assertIn(marker, html)
        css = html[html.index('<style id="muse-page-css">'):html.index('</head>')]
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [])
        sizes = [int(x) for x in re.findall(r'font-size:\s*(\d+)px', css)]
        self.assertTrue(sizes and min(sizes) >= 15, sizes)
        # a suggestion only fills the box: a reminder is never set by a stray tap
        js = html[html.index("const sugBtn = e.target.closest('[data-muse-sug]');"):]
        js = js[:js.index('return;')]
        self.assertNotIn('sendMuseQuick', js)
        self.assertIn('inp.value', js)


class MuseWakeFeedbackAndProbe(unittest.TestCase):
    def test_silent_verification_and_muse_pill_contract(self):
        app_src = (CLIENT_ROOT / 'thinksmart_client' / 'app.py').read_text(encoding='utf-8')
        for marker in (
            "'active_route': str(getattr(self, '_active_route', 'default') or 'default')",
            "'wake_silent': bool(getattr(self, '_silent_verifying', False))",
            'self._silent_verifying = bool(deferred_chime)',
            "log.info('end session (%s)', reason)",
        ):
            self.assertIn(marker, app_src)
        self.assertLess(
            app_src.index('self._silent_verifying = bool(deferred_chime)'),
            app_src.index("self.set_state('connecting', wake_screen=not deferred_chime)"),
        )
        fin_block = app_src[app_src.index('self._silent_verifying = bool(deferred_chime)'):]
        fin_block = fin_block[fin_block.index('finally:'):fin_block.index('if not ok:')]
        self.assertIn('self._silent_verifying = False', fin_block)

        ov_src = OVERLAY_JS.read_text(encoding='utf-8')
        for marker in (
            'wake_silent',
            "if (st === 'connecting' && isWakeSilent()) return '';",
            'Muse 在听',
            'Muse 正在处理',
            'Muse 正在回答',
            "addEventListener('ts-ui-data', syncVoicePill);",
        ):
            self.assertIn(marker, ov_src)

    def test_probe_muse_skips_ctl_when_connected(self):
        try:
            from thinksmart_client import muse_api
        except Exception as exc:
            self.skipTest(f'muse_api not importable: {exc}')

        ctl_touched = []
        stop_ev = threading.Event()
        with tempfile.TemporaryDirectory() as td:
            muse_sock = os.path.join(td, 'musegadget.sock')
            ctl_sock = os.path.join(td, 'ctl.sock')
            state_path = os.path.join(td, 'device_state.json')

            s_muse = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s_muse.bind(muse_sock)
            s_muse.listen(4)
            s_muse.settimeout(0.2)

            s_ctl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s_ctl.bind(ctl_sock)
            s_ctl.listen(4)
            s_ctl.settimeout(0.2)

            def _serve_muse():
                while not stop_ev.is_set():
                    try:
                        conn, _ = s_muse.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    with conn:
                        conn.recv(1024)
                        conn.sendall(b'{"ok":true,"muse_name":"Muse"}\n')

            def _serve_ctl():
                while not stop_ev.is_set():
                    try:
                        conn, _ = s_ctl.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    with conn:
                        ctl_touched.append(conn.recv(1024))
                        conn.sendall(b'{"ok":true,"paired":true}\n')

            t1 = threading.Thread(target=_serve_muse, daemon=True)
            t2 = threading.Thread(target=_serve_ctl, daemon=True)
            t1.start()
            t2.start()
            try:
                with mock.patch.dict(os.environ, {
                    'THINKSMART_MUSE_SOCK': muse_sock,
                    'THINKSMART_MUSE_CTL_SOCK': ctl_sock,
                    'THINKSMART_MUSE_STATE': state_path,
                }):
                    muse_api.invalidate_probe_cache()
                    res = muse_api.probe_muse(force=True)
                self.assertEqual(res, {'connected': True, 'paired': True, 'muse_name': 'Muse'})
                self.assertEqual(ctl_touched, [])
            finally:
                muse_api.invalidate_probe_cache()
                stop_ev.set()
                s_muse.close()
                s_ctl.close()
                t1.join(timeout=2)
                t2.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
