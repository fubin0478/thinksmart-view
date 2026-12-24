#!/opt/thinksmart/client/current/.venv/bin/python
"""Regression and integration tests for Muse Cloud SDK + Dual-Wake (r64)."""

from __future__ import annotations

import asyncio
import http.server
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

try:
    import aiohttp
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:
    aiohttp = None
    TestClient = None
    TestServer = None

try:
    import numpy as np
except ImportError:
    np = None

try:
    import sherpa_onnx
except ImportError:
    sherpa_onnx = None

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
HUB_SERVER_DIR = (
    (DEV_DIR / 'xiaozhi-hub' / 'main' / 'xiaozhi-server')
    if IS_REPO
    else Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server')
)
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')
HOME_PY = (DEV_DIR / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
HOME_HTML = (DEV_DIR / 'home' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-home/index.html')
HOME_APPS = (DEV_DIR / 'home' / 'web' / 'apps.json') if IS_REPO else Path('/usr/local/share/thinksmart-home/apps.json')
V2_SET_JS = CLIENT_ROOT / 'web' / 'v2' / 'settings.js'
COMMANDS_D = (DEV_DIR / 'configs' / 'etc' / 'musegadget' / 'commands.d') if IS_REPO else Path('/etc/musegadget/commands.d')
KWS_MODEL_DIR = (
    Path('/opt/thinksmart/client/1.0.0-self/models/kws-zh')
    if Path('/opt/thinksmart/client/1.0.0-self/models/kws-zh').is_dir()
    else Path('/opt/thinksmart/client/current/models/kws-zh')
)

for _p in (str(SYS_BIN), str(CLIENT_ROOT), str(HUB_SERVER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import thinksmart_ota as ota  # noqa: E402
import thinksmart_plugins as tp  # noqa: E402
import thinksmart_wakeword as wk  # noqa: E402
from thinksmart_client import assistant, config as client_config, muse_api, plugins as client_plugins  # noqa: E402


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _synthetic_sdk_token(char: str = 'a', tail: str = 'A') -> str:
    return 'mgst_' + (char * 42) + tail


class MuseDualWakeTests(unittest.TestCase):
    def test_01_client_config_and_assistant_dual_wake(self):
        self.assertIs(client_config.DEFAULTS['muse_wake_enabled'], False)
        self.assertEqual(client_config.DEFAULTS['muse_wake_word'], 'n ǐ h ǎo m iù s ī @你好缪斯')
        self.assertEqual([lbl for _, lbl in assistant.PRESETS], ['你好小智', '小爱同学', '你好豆包'])
        self.assertEqual(assistant.MAX_ACTIVE_WAKE_WORDS, 2)

        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / 'config.json'
            cfg_p.write_text(
                json.dumps({'muse_wake_enabled': True, 'muse_wake_word': 'invalid-no-at'}),
                encoding='utf-8',
            )
            with mock.patch.object(client_config, 'PATH', cfg_p):
                loaded = client_config.load()
            self.assertTrue(loaded['muse_wake_enabled'])
            self.assertEqual(loaded['muse_wake_word'], assistant.MUSE_DEFAULT_WAKE_WORD)

        base_cfg = {
            'wake_words': [wk.PRESETS[0][0], wk.PRESETS[1][0]],
            'custom_wake_words': [],
            'muse_wake_enabled': False,
            'muse_wake_word': assistant.MUSE_DEFAULT_WAKE_WORD,
            'kws_threshold': 0.25,
            'kws_score': 2.0,
            'kws_gain_db': 10,
            'kws_paths': 8,
            'follow_up_seconds': 10,
            'wake_sound': 'zai',
            'wake_verify': '',
        }
        self.assertEqual(assistant.effective_wake_words(base_cfg), base_cfg['wake_words'])
        self.assertEqual(
            assistant.kws_keyword_lines(base_cfg),
            ['n ǐ h ǎo x iǎo zh ì :2 #0.21 @你好小智', wk.PRESETS[1][0]],
        )
        self.assertEqual(assistant.kws_effective_paths(base_cfg), 8)
        enabled_cfg = {**base_cfg, 'muse_wake_enabled': True}
        self.assertEqual(
            assistant.effective_wake_words(enabled_cfg),
            [wk.PRESETS[0][0], wk.PRESETS[1][0], assistant.MUSE_DEFAULT_WAKE_WORD],
        )
        kw_lines = assistant.kws_keyword_lines(enabled_cfg)
        # 6 human-matched Muse variants (with méi yǒu sī, miù sǐ, mì sī; high-FP mò/mù/miào sī dropped)
        self.assertEqual(kw_lines[:2], ['n ǐ h ǎo x iǎo zh ì :2 #0.21 @你好小智', wk.PRESETS[1][0]])
        self.assertEqual(
            kw_lines[2:],
            [
                'n ǐ h ǎo m iù s ī :2.6 #0.17 @你好缪斯',
                'n ǐ h ǎo m iū s ī :2.4 #0.2 @你好缪斯',
                'n ǐ h ǎo m iù z ī :2.4 #0.2 @你好缪斯',
                'n ǐ h ǎo m iù s ǐ :2.4 #0.2 @你好缪斯',
                'n ǐ h ǎo m éi y ǒu s ī :2.5 #0.2 @你好缪斯',
                'n ǐ h ǎo m ì s ī :2.3 #0.21 @你好缪斯',
            ],
        )
        self.assertEqual(assistant.kws_effective_paths(enabled_cfg), 12)
        self.assertEqual(assistant.kws_effective_paths({**enabled_cfg, 'kws_paths': 14}), 14)
        scaled_cfg = {**enabled_cfg, 'kws_score': 2.5, 'kws_threshold': 0.22}
        self.assertEqual(assistant.kws_keyword_lines(scaled_cfg)[0], 'n ǐ h ǎo x iǎo zh ì :2.5 #0.18 @你好小智')
        self.assertEqual(
            assistant.kws_keyword_lines(scaled_cfg)[2:],
            [
                'n ǐ h ǎo m iù s ī :3.1 #0.16 @你好缪斯',
                'n ǐ h ǎo m iū s ī :2.9 #0.18 @你好缪斯',
                'n ǐ h ǎo m iù z ī :2.9 #0.18 @你好缪斯',
                'n ǐ h ǎo m iù s ǐ :2.9 #0.18 @你好缪斯',
                'n ǐ h ǎo m éi y ǒu s ī :3 #0.18 @你好缪斯',
                'n ǐ h ǎo m ì s ī :2.8 #0.19 @你好缪斯',
            ],
        )
        high_th_cfg = {**enabled_cfg, 'kws_score': 2.0, 'kws_threshold': 0.4}
        self.assertEqual(assistant.kws_keyword_lines(high_th_cfg)[0], 'n ǐ h ǎo x iǎo zh ì :2 #0.36 @你好小智')
        self.assertEqual(
            assistant.kws_keyword_lines(high_th_cfg)[2:],
            [
                'n ǐ h ǎo m iù s ī :2.6 #0.25 @你好缪斯',
                'n ǐ h ǎo m iū s ī :2.4 #0.27 @你好缪斯',
                'n ǐ h ǎo m iù z ī :2.4 #0.27 @你好缪斯',
                'n ǐ h ǎo m iù s ǐ :2.4 #0.27 @你好缪斯',
                'n ǐ h ǎo m éi y ǒu s ī :2.5 #0.27 @你好缪斯',
                'n ǐ h ǎo m ì s ī :2.3 #0.28 @你好缪斯',
            ],
        )

        v = assistant.view(enabled_cfg)
        self.assertTrue(v['muse_wake_enabled'])
        self.assertEqual(v['muse_wake_label'], '你好缪斯')
        self.assertIn('miù', v['muse_wake_pinyin'])
        self.assertIn('muse_wake_enabled', assistant.REBUILD)

        self.assertEqual(assistant.normalize(base_cfg, {'muse_wake_enabled': True}), {'muse_wake_enabled': True})
        with self.assertRaises(ValueError):
            assistant.normalize(base_cfg, {'muse_wake_enabled': 'yes'})
        with self.assertRaises(ValueError):
            assistant.normalize(
                {**base_cfg, 'wake_words': [wk.PRESETS[0][0]]},
                {'muse_wake_word': wk.PRESETS[0][0]},
            )

    @unittest.skipIf(np is None, 'numpy required for wake_verify')
    def test_02_wake_verify_matcher_handles_muse_and_normal(self):
        from thinksmart_client import wake_verify

        self.assertEqual(
            wake_verify._parse_raw_pinyin('n ǐ h ǎo m iù s ī :2.6 #0.2 @你好缪斯', '你好缪斯'),
            ['ni', 'hao', 'miu', 'si'],
        )
        matcher = wake_verify.Matcher([
            wk.PRESETS[0][0],
            assistant.MUSE_DEFAULT_WAKE_WORD,
        ])
        for phrase in ('你好缪斯', '你好谬斯', '你好缪丝', '你好，妙思。', '你好 Muse', '你好 Muses', '你好小智', '你好，小志', '小智'):
            ok, why = matcher.judge(phrase)
            self.assertTrue(ok, f'{phrase!r} should match ({why})')
        for noise in ('今天北京天气怎么样', '打开客厅音乐播放', '帮我定个闹钟吧', '大家你好，小纸条收好', '你好，这个小制作真不错'):
            ok, _why = matcher.judge(noise)
            self.assertFalse(ok, f'{noise!r} should be rejected')

    def test_03_client_route_propagation_and_reset(self):
        try:
            from thinksmart_client.app import Client
        except (ImportError, OSError):
            self.skipTest('thinksmart_client.app dependencies unavailable locally')

        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / 'config.json'
            cfg = {
                **client_config.DEFAULTS,
                'device_id': '001122334455',
                'client_id': 'test-client-id',
                'wake_words': [wk.PRESETS[0][0]],
                'muse_wake_enabled': True,
                'muse_wake_word': assistant.MUSE_DEFAULT_WAKE_WORD,
            }

            class _FakeHub:
                def __init__(self):
                    self.connected = True
                    self.sent = []
                    self.features = {'vad_end': True}

                async def connect(self):
                    self.connected = True

                async def close(self):
                    self.connected = False

                async def send(self, msg):
                    self.sent.append(msg)
                    return True

            class _FakeKeys:
                mic_on = True

            class _FakeScreen:
                def __init__(self):
                    self.level = 100
                    self.idle = 300
                    self.saver_after = 120
                    self.saver_night_skip = True
                    self.saver_style = 'flip'

                def poke(self):
                    pass

            class _FakePlayer:
                def push(self, _x):
                    pass

                def trim(self, _x):
                    pass

                def buffered(self):
                    return 0.0

            class _FakeAudio:
                def __init__(self):
                    self.player = _FakePlayer()
                    self.background = types.SimpleNamespace(target=1.0, _primed=False, _q=[])
                    self.mic_level = 0.0
                    self._streams = []

            class _FakeBt:
                def view(self):
                    return {'available': False, 'devices': []}

            fake_events = []

            async def _run():
                with mock.patch.object(client_config, 'PATH', cfg_p):
                    cli = object.__new__(Client)
                    cli.cfg = dict(cfg)
                    cli.events = types.SimpleNamespace(publish=lambda ev, d: fake_events.append((ev, d)))
                    cli.state = 'idle'
                    cli.uploading = False
                    cli.deadline = None
                    cli.listen_since = 0.0
                    cli.listen_mode = None
                    cli.ptt_held = False
                    cli._ptt_cancelled_seq = 0
                    cli.powering_off = False
                    cli.awaiting_text = False
                    cli.recognising = False
                    cli.hub_pending = False
                    cli.vad_ended = False
                    cli.aborted_at = None
                    cli.abort_pending = None
                    cli.question = None
                    cli.heard = False
                    cli.mute_audio = False
                    cli.listen_after_reply = False
                    cli.reply_samples = 0
                    cli.reply_packets = 0
                    cli.muted_packets = 0
                    cli.recognised = 0
                    cli._reply_gen = 0
                    cli._verifying_wake = 0
                    cli._user_gen = 0
                    cli._wake_test_seq = 0
                    cli._wake_test_until = 0.0
                    cli._active_route = 'default'
                    cli.ring = None
                    cli.preview = None
                    cli.tools_listed = asyncio.Event()
                    cli.tools_listed.set()
                    cli.connecting = asyncio.Lock()
                    cli.assistant_lock = asyncio.Lock()
                    cli.keys = _FakeKeys()
                    cli.screen = _FakeScreen()
                    cli.audio = _FakeAudio()
                    cli.bt = _FakeBt()
                    cli.hub = _FakeHub()
                    cli._send_q = None
                    cli.sounds = {}
                    cli.threads = {}
                    cli.models = {'current': None, 'options': []}
                    cli.entry = None
                    cli.bot_msg = None
                    cli.backlog = None
                    cli.history_loaded = False
                    cli.verifier = None
                    cli._intercom_active = lambda: False
                    cli.set_state = lambda s: setattr(cli, 'state', s)

                    with mock.patch.object(client_plugins, 'is_plugin_enabled', return_value=True):
                        self.assertEqual(cli._route_for_label('你好缪斯'), 'muse')
                        self.assertEqual(cli._route_for_label('你好小智'), 'default')

                        await cli.wake('voice', route='muse', wake_label='你好缪斯')
                        self.assertEqual(cli._active_route, 'muse')
                        self.assertEqual(cli.hub.sent[-1]['route'], 'muse')
                        self.assertTrue(
                            any(ev == 'woke' and d.get('route') == 'muse' and d.get('label') == '你好缪斯' for ev, d in fake_events),
                            fake_events,
                        )
                        self.assertTrue(
                            any(ev == 'toast' and 'Muse' in str(d.get('text')) for ev, d in fake_events),
                            fake_events,
                        )

                        await cli.start_listening('realtime')
                        self.assertEqual(cli.hub.sent[-1]['route'], 'muse')

                        await cli.ptt_start(seq=10, route='muse')
                        self.assertEqual(cli._active_route, 'muse')
                        self.assertEqual(cli.hub.sent[-1]['route'], 'muse')
                        self.assertEqual(cli.hub.sent[-1]['mode'], 'manual')
                        await cli.ptt_stop(seq=10)
                        self.assertFalse(cli.ptt_held)

                        await cli.wake('button')
                        self.assertEqual(cli._active_route, 'default')
                        self.assertEqual(cli.hub.sent[-1]['route'], 'default')

                        cli._active_route = 'muse'
                        await cli.say('查看北京天气')
                        self.assertEqual(cli._active_route, 'default')
                        self.assertEqual(cli.hub.sent[-1]['route'], 'default')
                        self.assertEqual(cli.hub.sent[-1]['state'], 'detect')

                    # When muse plugin is disabled: voice route, ptt(route=muse), and assistant lines are gated off
                    with mock.patch.object(client_plugins, 'is_plugin_enabled', return_value=False):
                        self.assertEqual(cli._route_for_label('你好缪斯'), 'default')
                        self.assertEqual(assistant.effective_wake_words(cfg, muse_allowed=False), cfg['wake_words'])
                        self.assertEqual(
                            assistant.kws_keyword_lines(cfg, muse_allowed=False),
                            ['n ǐ h ǎo x iǎo zh ì :2 #0.21 @你好小智'],
                        )
                        sent_before = len(cli.hub.sent)
                        await cli.ptt_start(seq=11, route='muse')
                        self.assertEqual(len(cli.hub.sent), sent_before)
                        self.assertFalse(cli.ptt_held)

            asyncio.run(_run())

    def test_04_muse_bridge_sync_async_exit_and_offline(self):
        from core.agent import muse_bridge

        self.assertEqual(muse_bridge.strip_muse_prefix('你好缪斯，帮我看明天机票'), '帮我看明天机票')
        self.assertEqual(muse_bridge.strip_muse_prefix('你好谬斯 查看演唱会门票'), '查看演唱会门票')
        self.assertEqual(muse_bridge.strip_muse_prefix('你好，妙思，帮我查机票'), '帮我查机票')
        self.assertEqual(muse_bridge.strip_muse_prefix('你好缪斯'), '')

        tts_cleaned = muse_bridge.clean_for_tts(
            '# 今日报告\n- [点击详情](https://example.com/a)\n**总价** `1200` 元\n```python\nprint(1)\n```\n请查收。\n[[hatch_widget:widget-123]]',
            max_chars=200,
        )
        self.assertNotIn('https://', tts_cleaned)
        self.assertNotIn('```', tts_cleaned)
        self.assertNotIn('hatch_widget', tts_cleaned)
        self.assertIn('点击详情', tts_cleaned)
        self.assertIn('总价 1200 元', tts_cleaned)
        # ASCII-only URL matcher preserves adjacent Chinese & word-boundary avoids matching 'Museum'
        self.assertIn('查看报告', muse_bridge.clean_for_tts('详见https://example.com/a查看报告'))
        self.assertEqual(muse_bridge.strip_muse_prefix('Museum有什么展品'), 'Museum有什么展品')

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            sock_p = td_p / 'muse.sock'
            inbox_p = td_p / 'inbox.json'
            plg_p = td_p / 'plugins.json'
            plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True}}), encoding='utf-8')

            server_behavior = {'mode': 'sync'}
            received_reqs = []

            def _serve_sock():
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_p))
                    srv.listen(8)
                    srv.settimeout(0.2)
                    while not stop_sock.is_set():
                        try:
                            conn_s, _ = srv.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        with conn_s:
                            raw = conn_s.makefile('rb').readline()
                            if not raw:
                                continue
                            req = json.loads(raw.decode('utf-8'))
                            received_reqs.append(req)
                            if req.get('op') == 'muse_name':
                                conn_s.sendall(b'{"ok":true,"muse_name":"MyMuse"}\n')
                            elif req.get('op') == 'subscribe_chat':
                                conn_s.sendall(b'{"type":"ready"}\n')
                                conn_s.sendall((json.dumps({
                                    'type': 'chat_event',
                                    'event': {
                                        'type': 'event',
                                        'event': 'delta.message_done',
                                        'payload': {
                                            'message_id': 'a-1',
                                            'reply_to_message_id': 'u-async-1',
                                            'display_text': '上海飞东京低价机票最低 980 元。',
                                        },
                                    },
                                }) + '\n').encode('utf-8'))
                                conn_s.sendall((json.dumps({
                                    'type': 'chat_event',
                                    'event': {
                                        'type': 'event',
                                        'event': 'task.status',
                                        'payload': {'status': 'completed'},
                                    },
                                }) + '\n').encode('utf-8'))
                            elif server_behavior['mode'] == 'sync':
                                conn_s.sendall(json.dumps({
                                    'ok': True,
                                    'message_id': 'u-sync-1',
                                    'reply': '已经帮你查好，周三最低票价 850 元。',
                                }).encode('utf-8') + b'\n')
                            else:
                                conn_s.sendall(json.dumps({
                                    'ok': True,
                                    'message_id': 'u-async-1',
                                    'reply': '正在搜索航司网站',
                                    'partial': True,
                                }).encode('utf-8') + b'\n')

            stop_sock = threading.Event()
            t_sock = threading.Thread(target=_serve_sock, daemon=True)
            t_sock.start()

            say_calls = []

            class _SayHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def do_POST(self):
                    ln = int(self.headers.get('Content-Length') or 0)
                    body = json.loads(self.rfile.read(ln).decode('utf-8'))
                    say_calls.append({'path': self.path, 'hdr': self.headers.get('X-TS-Internal'), 'body': body})
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(b'{"ok":true,"queued":true}')

            httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _SayHandler)
            t_http = threading.Thread(target=httpd.serve_forever, daemon=True)
            t_http.start()
            port = httpd.server_address[1]

            class _SentenceType:
                FIRST = 'FIRST'
                LAST = 'LAST'

            class _ContentType:
                ACTION = 'ACTION'
                TEXT = 'TEXT'

            class _DTO:
                def __init__(self, **kw):
                    self.kw = kw

            stt_sent = []
            tts_stops = []
            stt_sent = []
            stt_routes = []
            tts_stops = []
            vad_events = []
            exit_calls = []
            spoken_texts = []

            async def _fake_send_stt(conn, text, **kw):
                stt_sent.append(text)
                stt_routes.append(kw.get('route'))

            async def _fake_send_tts(conn, state, _text=None):
                tts_stops.append(state)

            async def _fake_send_vad(conn, state):
                vad_events.append(state)

            async def _fake_check_exit(conn, txt):
                if txt == '退出':
                    exit_calls.append(txt)
                    return True
                return False

            fake_intent = types.SimpleNamespace(check_direct_exit=_fake_check_exit)
            fake_send_audio = types.SimpleNamespace(
                send_stt_message=_fake_send_stt,
                send_tts_message=_fake_send_tts,
                send_vad_event=_fake_send_vad,
            )
            fake_util = types.SimpleNamespace(remove_punctuation_and_length=lambda s: (len(re.sub(r'\W+', '', s)), re.sub(r'[，。！？,.!? ]+', '', s)))
            fake_dto = types.SimpleNamespace(ContentType=_ContentType, SentenceType=_SentenceType, TTSMessageDTO=_DTO)

            class _FakeTTS:
                def __init__(self):
                    import queue as _q
                    self.tts_text_queue = _q.Queue()

                def store_tts_text(self, _sid, text):
                    spoken_texts.append(text)

                def tts_one_sentence(self, _conn, _ct, *, content_detail, sentence_id):
                    pass

            logger_warns = []

            class _FakeConn:
                def __init__(self):
                    self.turn_gen = 1
                    self.client_abort = False
                    self.sentence_id = None
                    self.websocket = types.SimpleNamespace(remote_address=('127.0.0.1', 54321))
                    self.tts = _FakeTTS()
                    self.logger = types.SimpleNamespace(
                        bind=lambda **_kw: types.SimpleNamespace(
                            info=lambda *a: None,
                            warning=lambda msg, *a: logger_warns.append(str(msg)),
                        )
                    )

                def clearSpeakStatus(self):
                    pass

                def _is_closing(self):
                    return False

            async def _run():
                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                env_patch = {
                    'THINKSMART_PLUGINS_FILE': str(plg_p),
                    'THINKSMART_MUSE_SOCK': str(sock_p),
                    'THINKSMART_MUSE_INBOX': str(inbox_p),
                    'THINKSMART_CLIENT_HTTP': f'http://127.0.0.1:{port}',
                    'THINKSMART_MUSE_WATCH_SEC': '15',
                }
                mods_patch = {
                    'core.handle.intentHandler': fake_intent,
                    'core.handle.sendAudioHandle': fake_send_audio,
                    'core.utils.util': fake_util,
                    'core.providers.tts.dto.dto': fake_dto,
                }
                with mock.patch.dict(os.environ, env_patch), mock.patch.dict(sys.modules, mods_patch):
                    conn = _FakeConn()
                    # 0. Plugin-OFF and non-loopback rejections log warning & skip socket without speaking, sending vad empty
                    plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': False}}), encoding='utf-8')
                    tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                    await muse_bridge.handle(conn, '你好缪斯 查天气', gen=1)
                    self.assertTrue(any('rejected' in w for w in logger_warns), logger_warns)
                    self.assertEqual(vad_events[-1:], ['empty'])
                    self.assertEqual(len(received_reqs), 0)

                    plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True}}), encoding='utf-8')
                    tp._CACHE.update({'path': '', 'sig': None, 'flags': None})

                    logger_warns.clear()
                    remote_conn = _FakeConn()
                    remote_conn.websocket = types.SimpleNamespace(remote_address=('8.8.8.8', 12345))
                    await muse_bridge.handle(remote_conn, '你好缪斯 查天气', gen=1)
                    self.assertTrue(any('rejected' in w for w in logger_warns), logger_warns)
                    self.assertEqual(len(vad_events), 2)
                    self.assertEqual(len(received_reqs), 0)

                    # Punctuation-only prompt speaks prompt guidance without hitting Muse socket
                    await muse_bridge.handle(conn, '你好缪斯 ！？。。', gen=1)
                    self.assertIn('请说出', spoken_texts[-1])
                    self.assertEqual(stt_routes[-1], 'muse')
                    self.assertEqual(len(received_reqs), 0)

                    # 1. Exit command short-circuits cleanly
                    await muse_bridge.handle(conn, '退出', gen=1)
                    self.assertEqual(exit_calls, ['退出'])
                    self.assertEqual(len(received_reqs), 0)

                    # 2. Fast sync reply speaks result and records inbox
                    await muse_bridge.handle(conn, '你好缪斯 查下周三机票', gen=1)
                    self.assertIn('周三最低票价', spoken_texts[-1])

                    # 3. Long running / partial ack + background completion watcher
                    server_behavior['mode'] = 'async'
                    await muse_bridge.handle(conn, '你好缪斯 监控下周机票降价', gen=1)
                    self.assertIn('正在后台帮你处理', spoken_texts[-1])
                    if muse_bridge._WATCH_TASKS:
                        await asyncio.gather(*list(muse_bridge._WATCH_TASKS), return_exceptions=True)
                    self.assertTrue(
                        any(c['path'] == '/api/voice/say' and c['hdr'] == '1' and '980' in c['body']['text'] for c in say_calls),
                        say_calls,
                    )

                    # 4. Offline missing socket speaks Chinese guidance
                    os.environ['THINKSMART_MUSE_SOCK'] = str(td_p / 'missing.sock')
                    await muse_bridge.handle(conn, '你好缪斯 在吗', gen=1)
                    self.assertIn('还没启动', spoken_texts[-1])

                inbox_items = json.loads(inbox_p.read_text(encoding='utf-8'))
                self.assertGreaterEqual(len(inbox_items), 3)
                self.assertTrue(any('980' in it.get('text', '') for it in inbox_items))

            try:
                asyncio.run(_run())
            finally:
                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                stop_sock.set()
                t_sock.join(timeout=2)
                httpd.shutdown()
                httpd.server_close()

    def test_05_muse_hook_subprocess_notify_alarm_time(self):
        hook_script = SYS_BIN / 'thinksmart-muse-hook'
        received = []

        class _ClientHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                ln = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(ln).decode('utf-8'))
                received.append({
                    'path': self.path,
                    'internal': self.headers.get('X-TS-Internal'),
                    'origin': self.headers.get('Origin'),
                    'body': body,
                })
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                if self.path == '/api/voice/say':
                    self.wfile.write(b'{"ok":true,"queued":true}')
                else:
                    self.wfile.write(json.dumps({'ok': True, 'item': {'id': 'al1', 'label': body.get('label'), 'at': '20:00'}}).encode('utf-8'))

        httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _ClientHandler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        port = httpd.server_address[1]
        try:
            with tempfile.TemporaryDirectory() as td:
                inbox_p = Path(td) / 'inbox.json'
                plg_p = Path(td) / 'plugins.json'
                plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True, 'alarms': True}}), encoding='utf-8')
                env = {
                    **os.environ,
                    'PYTHONDONTWRITEBYTECODE': '1',
                    'THINKSMART_PLUGINS_FILE': str(plg_p),
                    'THINKSMART_CLIENT_HTTP': f'http://127.0.0.1:{port}',
                    'THINKSMART_MUSE_INBOX': str(inbox_p),
                    'HTTP_PROXY': 'http://127.0.0.1:9',
                    'HTTPS_PROXY': 'http://127.0.0.1:9',
                }

                r1 = subprocess.run(
                    [sys.executable, '-B', str(hook_script), 'notify'],
                    input=json.dumps({'title': '票价降了', 'text': '飞大阪降到 780 元'}),
                    capture_output=True, text=True, env=env, timeout=10,
                )
                self.assertEqual(r1.returncode, 0, r1.stderr)
                self.assertTrue(json.loads(r1.stdout)['ok'])

                r2 = subprocess.run(
                    [sys.executable, '-B', str(hook_script), 'alarm'],
                    input=json.dumps({'label': '抢演唱会门票', 'kind': 'reminder', 'time': '20:00'}),
                    capture_output=True, text=True, env=env, timeout=10,
                )
                self.assertEqual(r2.returncode, 0, r2.stderr)
                self.assertTrue(json.loads(r2.stdout)['ok'])

                # HH:MM:SS normalized to HH:MM
                r2_ss = subprocess.run(
                    [sys.executable, '-B', str(hook_script), 'alarm'],
                    input=json.dumps({'label': '吃药', 'kind': 'alarm', 'time': '20:05:30'}),
                    capture_output=True, text=True, env=env, timeout=10,
                )
                self.assertEqual(r2_ss.returncode, 0, r2_ss.stderr)
                self.assertEqual(received[-1]['body']['time'], '20:05')

                r3 = subprocess.run(
                    [sys.executable, '-B', str(hook_script), 'time'],
                    input='{}',
                    capture_output=True, text=True, env=env, timeout=10,
                )
                self.assertEqual(r3.returncode, 0, r3.stderr)
                t_out = json.loads(r3.stdout)
                self.assertTrue(t_out['ok'])
                self.assertIn('iso', t_out)

                # Plugin disabled rejects hook invocation cleanly
                plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': False, 'alarms': True}}), encoding='utf-8')
                r_off = subprocess.run(
                    [sys.executable, '-B', str(hook_script), 'notify'],
                    input=json.dumps({'text': '测试禁用拦截'}),
                    capture_output=True, text=True, env=env, timeout=10,
                )
                # r104: a refusal is an answer too. With another exit code the SDK drops this text.
                self.assertEqual(r_off.returncode, 0, r_off.stderr)
                off = json.loads(r_off.stdout)
                self.assertEqual((off['ok'], off['disabled']), (False, True))

                self.assertEqual(len(received), 3)
                self.assertEqual(received[0]['path'], '/api/voice/say')
                self.assertEqual(received[0]['internal'], '1')
                self.assertIsNone(received[0]['origin'])
                self.assertEqual(received[1]['path'], '/api/alarms/create')
                self.assertEqual(received[1]['internal'], '1')

                inbox_data = json.loads(inbox_p.read_text(encoding='utf-8'))
                self.assertEqual(len(inbox_data), 3)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_06_muse_ctl_validators_token_proxy_and_commands_schema(self):
        ctl_path = SYS_SBIN / 'thinksmart-muse-ctl'
        ctl = _load_mod('test_thinksmart_muse_ctl', ctl_path)

        good_tok = _synthetic_sdk_token('b', 'E')
        self.assertEqual(ctl.validate_sdk_token(good_tok)[0], good_tok)
        self.assertEqual(ctl.validate_sdk_token(f'  "{good_tok}"  ')[0], good_tok)
        self.assertEqual(ctl.validate_sdk_token(f'bash install.sh --sdk-token {good_tok}')[0], good_tok)
        self.assertEqual(ctl.validate_sdk_token(f'MUSEGADGET_SDK_TOKEN="{good_tok}"')[0], good_tok)
        for bad_tok in (
            '', 'abc', _synthetic_sdk_token('b', 'B'), 'mgst_' + '!' * 43,
            f'{good_tok} mgst_invalidfrag',
        ):
            self.assertIsNone(ctl.validate_sdk_token(bad_tok)[0], f'Should reject {bad_tok!r}')

        self.assertEqual(ctl.validate_proxy_url('')[0], '')
        self.assertEqual(ctl.validate_proxy_url('http://127.0.0.1:7890')[0], 'http://127.0.0.1:7890')
        for bad_px in (
            'socks5://127.0.0.1:7890', 'https://127.0.0.1:7890', 'http://127.0.0.1',
            'http://127.0.0.1:7890"bad', 'http://u:p@127.0.0.1:7890', 'http://127.0.0.1:7890/sub',
        ):
            self.assertIsNone(ctl.validate_proxy_url(bad_px)[0], f'Should reject proxy {bad_px!r}')
        redacted = ctl._redact_secrets(f'Bearer topsecret {good_tok} http://user:pass@127.0.0.1:7890/')
        self.assertNotIn('topsecret', redacted)
        self.assertNotIn(good_tok, redacted)
        self.assertNotIn('user:pass', redacted)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            venv_py = td_p / 'venv' / 'bin' / 'python'
            venv_py.parent.mkdir(parents=True)
            venv_py.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            os.chmod(venv_py, 0o755)
            state_dir = td_p / 'state'
            run_dir = td_p / 'run'
            proxy_conf = td_p / 'proxy.conf'
            plg_p = td_p / 'plugins.json'
            plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': False}}), encoding='utf-8')
            env = {
                **os.environ,
                'PYTHONDONTWRITEBYTECODE': '1',
                'THINKSMART_PLUGINS_FILE': str(plg_p),
                'THINKSMART_MUSE_VENV': str(td_p / 'venv'),
                'THINKSMART_MUSE_STATE_DIR': str(state_dir),
                'THINKSMART_MUSE_RUN_DIR': str(run_dir),
                'THINKSMART_MUSE_COMMANDS_DIR': str(COMMANDS_D),
                'THINKSMART_MUSE_PROXY_CONF': str(proxy_conf),
                'THINKSMART_MUSE_SOCK': str(run_dir / 'musegadget.sock'),
                'THINKSMART_MUSE_SERVICE': 'nonexistent-test-musegadget.service',
            }

            r_tok = subprocess.run(
                [sys.executable, '-B', str(ctl_path), 'set-token'],
                input=json.dumps({'token': good_tok}),
                capture_output=True, text=True, env=env, timeout=10,
            )
            self.assertEqual(r_tok.returncode, 0, r_tok.stderr)
            self.assertNotIn(good_tok, r_tok.stdout)
            tok_st = json.loads(r_tok.stdout)
            self.assertTrue(tok_st['token_set'])
            self.assertTrue(tok_st['token_valid'])
            expected_cmds = sorted(p.name for p in COMMANDS_D.glob('*.json'))
            self.assertGreaterEqual(len(expected_cmds), 11)
            self.assertEqual(tok_st['commands_count'], len(expected_cmds))
            self.assertEqual(stat.S_IMODE(os.stat(state_dir / 'sdk_token').st_mode), 0o600)

            r_px = subprocess.run(
                [sys.executable, '-B', str(ctl_path), 'set-proxy'],
                input=json.dumps({'proxy_url': 'http://127.0.0.1:7890'}),
                capture_output=True, text=True, env=env, timeout=10,
            )
            self.assertEqual(r_px.returncode, 0, r_px.stderr)
            self.assertIn('HTTP_PROXY=http://127.0.0.1:7890', proxy_conf.read_text(encoding='utf-8'))

            r_px_clr = subprocess.run(
                [sys.executable, '-B', str(ctl_path), 'set-proxy'],
                input=json.dumps({'proxy_url': ''}),
                capture_output=True, text=True, env=env, timeout=10,
            )
            self.assertEqual(r_px_clr.returncode, 0, r_px_clr.stderr)
            self.assertFalse(proxy_conf.exists())

            # Test serve-sock protocol used by thinksmart-muse-ctl@.service (zero sudo)
            def _call_sock(req_obj):
                r = subprocess.run(
                    [sys.executable, '-B', str(ctl_path), 'serve-sock'],
                    input=json.dumps(req_obj),
                    capture_output=True, text=True, env=env, timeout=10,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                return json.loads(r.stdout)

            self.assertTrue(_call_sock({'cmd': 'status'})['ok'])
            bad_sock = _call_sock({'cmd': 'set-token', 'body': {'token': 'invalid'}})
            self.assertFalse(bad_sock['ok'])
            self.assertTrue(bad_sock.get('bad_request'))
            ok_sock = _call_sock({'cmd': 'set-token', 'body': {'token': f'--sdk-token {good_tok}'}})
            self.assertTrue(ok_sock['ok'])
            self.assertTrue(ok_sock['token_valid'])
            px_sock = _call_sock({'cmd': 'set-proxy', 'body': {'proxy_url': 'http://127.0.0.1:7890'}})
            self.assertEqual(px_sock['proxy_url'], 'http://127.0.0.1:7890')
            blk_sock = _call_sock({'cmd': '_pair-worker'})
            self.assertFalse(blk_sock['ok'])
            self.assertTrue(blk_sock.get('bad_request'))
            pair_off = _call_sock({'cmd': 'pair-start'})
            self.assertFalse(pair_off['ok'])

        if IS_REPO:
            sysd = DEV_DIR / 'configs' / 'systemd-system'
            sock_txt = (sysd / 'thinksmart-muse-ctl.socket').read_text(encoding='utf-8')
            self.assertIn('ListenStream=/run/thinksmart-muse-ctl.sock', sock_txt)
            self.assertIn('SocketUser=ubuntu', sock_txt)
            svc_ctl_txt = (sysd / 'thinksmart-muse-ctl@.service').read_text(encoding='utf-8')
            self.assertIn('/usr/local/sbin/thinksmart-muse-ctl serve-sock', svc_ctl_txt)
            muse_svc_txt = (sysd / 'musegadget.service').read_text(encoding='utf-8')
            self.assertIn('ConditionPathExists=/var/lib/musegadget/sdk_token', muse_svc_txt)
            self.assertIn('ConditionPathExists=/var/lib/musegadget/pairing.json', muse_svc_txt)
            self.assertIn('ExecStartPre=/bin/rm -f /run/musegadget/musegadget.sock', muse_svc_txt)
            self.assertIn('ExecStartPost=/usr/local/sbin/thinksmart-muse-ctl _fix-sock', muse_svc_txt)
            adm_svc_txt = (sysd / 'thinksmart-admin.service').read_text(encoding='utf-8')
            self.assertIn('-/var/lib/thinksmart-muse', adm_svc_txt)

        # Validate commands.d JSON specs strictly against musegadget commands.py schema
        allowed_keys = {'description', 'exec', 'required', 'optional', 'timeout_ms'}
        param_types = {'string', 'integer', 'number', 'boolean', 'object', 'array'}
        cmd_files = sorted(COMMANDS_D.glob('*.json'))
        expected_cmd_names = [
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
            'thinksmart.family.json',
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
            'thinksmart.storage.json',
            'thinksmart.sys.diag.json',
            'thinksmart.time.json',
            'thinksmart.tutor.history.json',
            'thinksmart.xiaozhi.memory.json',
        ]
        self.assertEqual([p.name for p in cmd_files], expected_cmd_names)
        for p in cmd_files:
            spec = json.loads(p.read_text(encoding='utf-8'))
            self.assertTrue(set(spec).issubset(allowed_keys), f'{p.name} extra keys: {set(spec) - allowed_keys}')
            self.assertTrue(os.path.isabs(spec['exec'][0]))
            self.assertIn('-B', spec['exec'])
            for section in ('required', 'optional'):
                if section in spec:
                    for k, pspec in spec[section].items():
                        self.assertEqual(set(pspec), {'type', 'description'}, f'{p.name} {k}')
                        self.assertIn(pspec['type'], param_types)

    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_07_admin_muse_api_and_ota_protection(self):
        self.assertTrue(ota.is_protected_user_path('/var/lib/musegadget/sdk_token'))
        self.assertTrue(ota.is_protected_user_path('/var/lib/musegadget/pairing.json'))
        self.assertTrue(ota.is_protected_user_path('/etc/systemd/system/musegadget.service.d/proxy.conf'))

        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn('cfgPane-muse', adm_html)
        self.assertIn('api/muse/status', adm_html)
        self.assertIn('api/muse/token', adm_html)
        self.assertIn('api/muse/pair', adm_html)
        self.assertIn('api/muse/config', adm_html)
        self.assertIn('api/muse/test', adm_html)
        self.assertIsNone(re.search(r"async function (saveMuseToken|saveMuseConfig|musePairAct|testMuseConn|clearMuseInbox)\b[\s\S]{0,800}toast\([^;\n]*'error'", adm_html))
        if IS_REPO:
            ota_ctl_txt = (SYS_SBIN / 'thinksmart-ota-ctl').read_text(encoding='utf-8')
            self.assertIn('thinksmart-muse-ctl.socket', ota_ctl_txt)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            state_dir = td_p / 'admin-state'
            plg_p = td_p / 'plugins.json'
            plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True}}), encoding='utf-8')
            client_cfg = td_p / 'client' / 'config.json'
            client_cfg.parent.mkdir(parents=True)
            client_cfg.write_text(json.dumps({'wake_words': [wk.PRESETS[0][0]], 'muse_wake_enabled': False}), encoding='utf-8')
            inbox_p = td_p / 'muse' / 'inbox.json'
            inbox_p.parent.mkdir(parents=True)
            inbox_p.write_text(json.dumps([{'id': '1', 'at': 1797100000, 'role': 'muse', 'status': 'done', 'text': '已记录'}]), encoding='utf-8')
            sock_p = td_p / 'muse.sock'
            fake_ctl = td_p / 'fake-muse-ctl'
            fake_ctl.write_text(
                '#!/usr/bin/env python3\n'
                'import json, sys\n'
                'sub = sys.argv[1]\n'
                'raw = sys.stdin.read() if sub in ("set-token", "set-proxy") else ""\n'
                'if sub == "status":\n'
                '    print(json.dumps({"ok": True, "installed": True, "token_set": True, "token_valid": True, '
                '"token_hint": "mgst_****E", "paired": False, "ble_name": "", "node_id": "", '
                '"proxy_url": "http://127.0.0.1:7890", "service_active": True, "service_state": "active", '
                '"socket_ready": True, "connected": True, "muse_name": "TestMuse", '
                '"pairing": {"active": False, "state": "idle", "ble_name": "", "remaining_s": 0, "message": ""}, "commands_count": 3}))\n'
                'else:\n'
                '    print(json.dumps({"ok": True, "note": f"mock-{sub}"}))\n',
                encoding='utf-8',
            )
            os.chmod(fake_ctl, 0o755)

            stop_sock = threading.Event()

            def _serve_sock():
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_p))
                    srv.listen(4)
                    srv.settimeout(0.2)
                    while not stop_sock.is_set():
                        try:
                            cs, _ = srv.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        with cs:
                            cs.makefile('rb').readline()
                            cs.sendall(b'{"ok":true,"muse_name":"TestMuse"}\n')

            t_sock = threading.Thread(target=_serve_sock, daemon=True)
            t_sock.start()

            prev_env = {k: os.environ.get(k) for k in ('ADMIN_STATE', 'ADMIN_CLIENT_CFG', 'THINKSMART_PLUGINS_FILE')}
            os.environ['ADMIN_STATE'] = str(state_dir)
            os.environ['ADMIN_CLIENT_CFG'] = str(client_cfg)
            os.environ['THINKSMART_PLUGINS_FILE'] = str(plg_p)
            tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
            adm = _load_mod('test_thinksmart_admin_r64', ADMIN_PY)
            saved = {k: getattr(adm, k) for k in ('STATE_DIR', 'CLIENT_CFG', 'MUSE_CTL', 'MUSE_CTL_SOCK', 'MUSE_INBOX_FILE', 'MUSE_SOCK_PATH', 'CLIENT_API')}
            adm.STATE_DIR = state_dir
            adm.CLIENT_CFG = client_cfg
            adm.MUSE_CTL = str(fake_ctl)
            adm.MUSE_INBOX_FILE = inbox_p
            adm.MUSE_SOCK_PATH = str(sock_p)
            adm.CLIENT_API = 'http://127.0.0.1:9'

            async def _run():
                app = adm.make_app(adm.Admin())
                async with TestClient(TestServer(app)) as cli:
                    orig_hdr = {'Origin': f'http://127.0.0.1:{cli.server.port}'}
                    r1 = await cli.get('/admin/api/muse/status')
                    self.assertEqual(r1.status, 200)
                    j1 = await r1.json()
                    self.assertTrue(j1['installed'])
                    self.assertEqual(j1['muse_name'], 'TestMuse')
                    self.assertEqual(len(j1['inbox']), 1)

                    r_csrf = await cli.post('/admin/api/muse/token', json={'token': 'bad'})
                    self.assertEqual(r_csrf.status, 403)

                    good_tok = _synthetic_sdk_token('c', 'I')
                    r_bad = await cli.post('/admin/api/muse/token', json={'token': 'bad'}, headers=orig_hdr)
                    self.assertEqual(r_bad.status, 400)
                    r_tok = await cli.post('/admin/api/muse/token', json={'token': good_tok}, headers=orig_hdr)
                    self.assertEqual(r_tok.status, 200)

                    r_pair = await cli.post('/admin/api/muse/pair', json={'action': 'start'}, headers=orig_hdr)
                    self.assertEqual(r_pair.status, 200)

                    r_cfg = await cli.post('/admin/api/muse/config', json={'muse_wake_enabled': True, 'proxy_url': 'http://127.0.0.1:7890'}, headers=orig_hdr)
                    self.assertEqual(r_cfg.status, 200)
                    j_cfg = await r_cfg.json()
                    self.assertTrue(j_cfg['muse_wake_enabled'])

                    r_tst = await cli.post('/admin/api/muse/test', json={}, headers=orig_hdr)
                    self.assertEqual(r_tst.status, 200)
                    self.assertEqual((await r_tst.json())['muse_name'], 'TestMuse')

                    r_clr = await cli.post('/admin/api/muse/inbox/clear', json={}, headers=orig_hdr)
                    self.assertEqual(r_clr.status, 200)
                    self.assertEqual((await r_clr.json())['inbox'], [])

                    # Also verify real Unix domain socket path with default MUSE_CTL (zero sudo!)
                    ctl_sock_p = td_p / 'ctl.sock'
                    ctl_state = td_p / 'ctl-state'
                    ctl_run = td_p / 'ctl-run'
                    ctl_px = td_p / 'ctl-proxy.conf'
                    ctl_venv_py = td_p / 'ctl-venv' / 'bin' / 'python'
                    ctl_venv_py.parent.mkdir(parents=True)
                    ctl_venv_py.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
                    os.chmod(ctl_venv_py, 0o755)
                    ctl_env = {
                        **os.environ,
                        'PYTHONDONTWRITEBYTECODE': '1',
                        'THINKSMART_MUSE_VENV': str(td_p / 'ctl-venv'),
                        'THINKSMART_MUSE_STATE_DIR': str(ctl_state),
                        'THINKSMART_MUSE_RUN_DIR': str(ctl_run),
                        'THINKSMART_MUSE_COMMANDS_DIR': str(COMMANDS_D),
                        'THINKSMART_MUSE_PROXY_CONF': str(ctl_px),
                        'THINKSMART_MUSE_SOCK': str(sock_p),
                        'THINKSMART_MUSE_SERVICE': 'nonexistent-test-musegadget.service',
                    }
                    stop_ctl = threading.Event()
                    ctl_bin = SYS_SBIN / 'thinksmart-muse-ctl'

                    def _serve_ctl():
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                            srv.bind(str(ctl_sock_p))
                            srv.listen(8)
                            srv.settimeout(0.2)
                            while not stop_ctl.is_set():
                                try:
                                    cs, _ = srv.accept()
                                except socket.timeout:
                                    continue
                                except OSError:
                                    break
                                with cs:
                                    raw = cs.makefile('rb').readline()
                                    if not raw:
                                        continue
                                    pr = subprocess.run(
                                        [sys.executable, '-B', str(ctl_bin), 'serve-sock'],
                                        input=raw.decode('utf-8', errors='replace'),
                                        capture_output=True, text=True, env=ctl_env, timeout=10,
                                    )
                                    cs.sendall((pr.stdout.strip() + '\n').encode('utf-8'))

                    t_ctl = threading.Thread(target=_serve_ctl, daemon=True)
                    t_ctl.start()
                    try:
                        adm.MUSE_CTL = '/usr/local/sbin/thinksmart-muse-ctl'
                        adm.MUSE_CTL_SOCK = str(ctl_sock_p)
                        rs1 = await cli.get('/admin/api/muse/status')
                        self.assertEqual(rs1.status, 200)
                        self.assertFalse((await rs1.json())['token_set'])
                        rs2 = await cli.post('/admin/api/muse/token', json={'token': f'--sdk-token {good_tok}'}, headers=orig_hdr)
                        self.assertEqual(rs2.status, 200)
                        js2 = await rs2.json()
                        self.assertTrue(js2['token_valid'])
                        rs3 = await cli.post('/admin/api/muse/config', json={'muse_wake_enabled': False}, headers=orig_hdr)
                        self.assertEqual(rs3.status, 200)
                        self.assertFalse((await rs3.json())['muse_wake_enabled'])
                        rs4 = await cli.post('/admin/api/muse/config', json={'muse_wake_enabled': True}, headers=orig_hdr)
                        self.assertEqual(rs4.status, 200)
                        self.assertTrue((await rs4.json())['muse_wake_enabled'])

                        # Plugin disabled -> mutations return 409
                        plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': False}}), encoding='utf-8')
                        tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                        r_dis = await cli.post('/admin/api/muse/token', json={'token': good_tok}, headers=orig_hdr)
                        self.assertEqual(r_dis.status, 409)
                    finally:
                        stop_ctl.set()
                        t_ctl.join(timeout=2)

            try:
                asyncio.run(_run())
            finally:
                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                for k, v in saved.items():
                    setattr(adm, k, v)
                for k, v in prev_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                stop_sock.set()
                t_sock.join(timeout=2)

    @unittest.skipIf(sherpa_onnx is None or not KWS_MODEL_DIR.is_dir(), 'sherpa_onnx + kws-zh required on device')
    def test_08_real_sherpa_onnx_builds_dual_wake_words(self):
        from thinksmart_client.kws import Kws

        cfg_on = {
            'wake_words': [wk.PRESETS[0][0]],
            'muse_wake_enabled': True,
            'kws_score': 2.0,
            'kws_threshold': 0.25,
            'kws_paths': 8,
        }
        kw_lines = assistant.kws_keyword_lines(cfg_on)
        kws = Kws(
            str(KWS_MODEL_DIR),
            kw_lines,
            score=2.0,
            threshold=0.25,
            paths=assistant.kws_effective_paths(cfg_on),
            gain_db=10,
        )
        self.assertIsNotNone(kws)

    def test_09_muse_plugin_catalog_and_ui_gating(self):
        muse_spec = tp.PLUGIN_BY_ID.get('muse')
        self.assertIsNotNone(muse_spec)
        self.assertFalse(muse_spec['default'])
        self.assertFalse(tp.DEFAULT_FLAGS['muse'])
        self.assertEqual(muse_spec['kind'], 'service')
        self.assertEqual(muse_spec['units'], ('musegadget.service',))
        self.assertEqual(muse_spec['home_tile'], 'muse')
        self.assertEqual(tp.plugin_for_nav_page('muse'), 'muse')
        self.assertEqual(tp.plugin_for_nav_page('你好缪斯'.replace('你好', '')), 'muse')

        apps = json.loads(HOME_APPS.read_text(encoding='utf-8'))['apps']
        muse_tile = next((a for a in apps if a.get('id') == 'muse'), None)
        self.assertIsNotNone(muse_tile)
        self.assertEqual(muse_tile['action']['type'], 'muse')
        self.assertEqual(muse_tile['title'], 'Muse')

        home_html = HOME_HTML.read_text(encoding='utf-8')
        for marker in (
            'id="musePage"',
            'id="museList"',
            'id="museInputForm"',
            'id="museTextInp"',
            'id="museSendBtn"',
            'data-kb-lang="zh"',
            'enterkeyhint="send"',
            '.ms-compose',
            'html.tskb-open .mpage',
            'id="musePttBtn"',
            'data-own-drag="1"',
            'id="museQrModal"',
            '/qrcode.js',
            'dock-9',
            "DEFAULT_OFF_PLUGINS = new Set(['muse', 'tide', 'market'])",
            'openMusePage',
            'closeMusePage',
            "if (a.id === 'muse' && !pluginOn('muse')) return;",
        ):
            self.assertIn(marker, home_html)
        muse_css = home_html[home_html.index('<style id="muse-page-css">'):home_html.index('</head>')]
        self.assertEqual(re.findall(r'\d+\.\d+px', muse_css), [])
        self.assertNotIn('font-weight: 800', muse_css)

        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn("muse: 'muse'", adm_html)
        self.assertIn('wkMuseNote.hidden = adminPluginFlags.muse !== true', adm_html)

        v2_set = V2_SET_JS.read_text(encoding='utf-8')
        self.assertIn('musePlgOn', v2_set)
        self.assertIn("pFlags.muse === true", v2_set)

        node_bin = shutil.which('node')
        if node_bin:
            for idx, body in enumerate(re.findall(r'<script[^>]*>([\s\S]*?)</script>', home_html)):
                if not body.strip():
                    continue
                with tempfile.NamedTemporaryFile('w', suffix='.js', encoding='utf-8', delete=False) as tf:
                    tf.write(body)
                    tmp_js = tf.name
                try:
                    r = subprocess.run([node_bin, '--check', tmp_js], capture_output=True, text=True, timeout=15)
                    self.assertEqual(r.returncode, 0, f'home JS#{idx} syntax err: {r.stderr}')
                finally:
                    try:
                        os.unlink(tmp_js)
                    except OSError:
                        pass

    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_10_muse_client_api_and_home_proxy(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            sock_p = td_p / 'muse.sock'
            inbox_p = td_p / 'inbox.json'
            state_p = td_p / 'device_state.json'
            plg_p = td_p / 'plugins.json'
            plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': False}}), encoding='utf-8')
            tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
            muse_api._PROBE_CACHE.update({'at': 0.0, 'sock': '', 'state': '', 'val': None})
            muse_api.cancel_watchers()

            mode_box = {'async': False}
            stop_sock = threading.Event()
            seen_sock_reqs = []

            def _serve_muse_sock():
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_p))
                    srv.listen(16)
                    srv.settimeout(0.2)
                    while not stop_sock.is_set():
                        try:
                            cs, _ = srv.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        with cs:
                            raw = cs.makefile('rb').readline()
                            if not raw:
                                continue
                            req = json.loads(raw.decode('utf-8'))
                            seen_sock_reqs.append(req)
                            if req.get('op') == 'muse_name':
                                cs.sendall(b'{"ok":true,"muse_name":"MyMuse"}\n')
                            elif req.get('op') == 'subscribe_chat':
                                cs.sendall(b'{"type":"ready"}\n')
                                cs.sendall((json.dumps({
                                    'type': 'chat_event',
                                    'event': {
                                        'type': 'event',
                                        'event': 'delta.message_done',
                                        'payload': {
                                            'message_id': 'a-2',
                                            'reply_to_message_id': 'u-async-2',
                                            'display_text': '任务已完成，详情请看 https://example.com/deals',
                                        },
                                    },
                                }) + '\n').encode('utf-8'))
                                cs.sendall((json.dumps({
                                    'type': 'chat_event',
                                    'event': {
                                        'type': 'event',
                                        'event': 'task.status',
                                        'payload': {'status': 'completed'},
                                    },
                                }) + '\n').encode('utf-8'))
                            elif mode_box.get('large'):
                                cs.sendall(json.dumps({
                                    'ok': True,
                                    'partial': False,
                                    'reply': 'L' * 80000,
                                    'result': {'message_id': 'u-large-1'},
                                }).encode('utf-8') + b'\n')
                            elif mode_box['async']:
                                cs.sendall(json.dumps({
                                    'ok': True,
                                    'partial': True,
                                    'reply': '正在查找',
                                    'result': {'message_id': 'u-async-2'},
                                }).encode('utf-8') + b'\n')
                            else:
                                cs.sendall(json.dumps({
                                    'ok': True,
                                    'partial': False,
                                    'reply': '已经帮你确认 https://muse.example.org/ok',
                                    'result': {'message_id': 'u-sync-2'},
                                }).encode('utf-8') + b'\n')

            t_sock = threading.Thread(target=_serve_muse_sock, daemon=True)
            t_sock.start()

            said = []
            ptt_calls = []

            class _FakeClient:
                cfg = {'muse_wake_enabled': True, 'muse_wake_word': assistant.MUSE_DEFAULT_WAKE_WORD}
                state = 'idle'
                _active_route = 'default'
                _http_sess = None
                keys = types.SimpleNamespace(mic_on=True)
                ptt_held = False
                events = types.SimpleNamespace(queues=set(), publish=lambda *_a: None)

                def mic_off_toast(self):
                    return False

                def _intercom_active(self):
                    return False

                def cancel_internal_say(self, tag=''):
                    return 0

                async def end(self):
                    pass

                async def abort(self, *_a):
                    pass

                async def say_internal(self, text, tag='', from_duck=False):
                    said.append({'text': text, 'tag': tag, 'from_duck': from_duck})
                    return True

                async def ptt_start(self, seq=None, route='default', press_id=None):
                    self._active_route = route
                    self.ptt_held = True
                    ptt_calls.append(('start', seq, route))

                async def ptt_stop(self, seq=None, press_id=None):
                    self.ptt_held = False
                    ptt_calls.append(('stop', seq))

            fake_cli = _FakeClient()

            # Build aiohttp client server using real thinksmart_client.web when deps exist, else direct muse_api routes
            try:
                from thinksmart_client import web as cli_web  # noqa: E402
                cli_web_mod = cli_web
            except (ImportError, OSError):
                cli_web_mod = None

            def _make_cli_app():
                if cli_web_mod is not None:
                    with mock.patch.object(cli_web_mod, '_make_client_display', return_value=None):
                        return cli_web_mod.make_app(fake_cli, display_ctl=object())
                from aiohttp import web as aweb
                app_c = aweb.Application()

                async def _st(req):
                    return aweb.json_response(await muse_api.build_status(fake_cli, force_probe=(req.query.get('fresh') == '1')))

                async def _sd(req):
                    b = await req.json()
                    st_c, dt = await muse_api.send_message(fake_cli, str(b.get('text') or ''))
                    return aweb.json_response(dt, status=st_c)

                async def _rp(req):
                    b = await req.json()
                    st_c, dt = await muse_api.replay_message(fake_cli, text=str(b.get('text') or ''), item_id=str(b.get('id') or ''))
                    return aweb.json_response(dt, status=st_c)

                async def _ps(req):
                    b = await req.json() if req.body_exists else {}
                    await fake_cli.ptt_start(seq=b.get('seq'), route='muse', press_id=b.get('press_id'))
                    return aweb.json_response({'ok': True, 'route': 'muse', 'seq': b.get('seq')})

                async def _pe(req):
                    b = await req.json() if req.body_exists else {}
                    await fake_cli.ptt_stop(seq=b.get('seq'), press_id=b.get('press_id'))
                    return aweb.json_response({'ok': True, 'seq': b.get('seq')})

                app_c.router.add_get('/api/muse/status', _st)
                app_c.router.add_post('/api/muse/send', _sd)
                app_c.router.add_post('/api/muse/replay', _rp)
                app_c.router.add_post('/api/muse/ptt/start', _ps)
                app_c.router.add_post('/api/muse/ptt/stop', _pe)
                return app_c

            hm = _load_mod('test_thinksmart_home_r64', HOME_PY)

            async def _run():
                pol_p = td_p / 'muse_policy.json'
                pol_p.write_text(json.dumps({
                    'version': 1,
                    'permissions': {'notify_card': True},
                    'night_dnd': {'enabled': False},
                }), encoding='utf-8')
                env_patch = {
                    'THINKSMART_PLUGINS_FILE': str(plg_p),
                    'THINKSMART_MUSE_SOCK': str(sock_p),
                    'THINKSMART_MUSE_INBOX': str(inbox_p),
                    'THINKSMART_MUSE_STATE': str(state_p),
                    'THINKSMART_MUSE_POLICY_FILE': str(pol_p),
                    'THINKSMART_MUSE_WATCH_SEC': '10',
                    'THINKSMART_MUSE_SCREEN_WAIT_SEC': '5',
                }
                with mock.patch.dict(os.environ, env_patch):
                    mp_mod = muse_api._muse_policy()
                    if mp_mod is not None:
                        mp_mod.invalidate_cache()
                    cli_app = _make_cli_app()
                    async with TestClient(TestServer(cli_app)) as c_tc:
                        c_url = f'http://127.0.0.1:{c_tc.server.port}'
                        with mock.patch.object(hm, 'CLIENT_API', c_url), \
                             mock.patch.object(hm, 'STATE', td_p), \
                             mock.patch.object(hm, 'MSG_PATH', td_p / 'home_messages.json'), \
                             mock.patch.object(hm, 'COUNTDOWN_PATH', td_p / 'home_cd.json'):
                            h_app = hm.make_app()
                            async with TestClient(TestServer(h_app)) as h_tc:
                                hdrs = {'Host': '127.0.0.1:8095', 'Origin': 'http://127.0.0.1:8095'}

                                # 1. /qrcode.js served same-origin with ETag & 304 support
                                r_qr = await h_tc.get('/qrcode.js', headers={'Host': '127.0.0.1:8095'})
                                self.assertEqual(r_qr.status, 200)
                                etag = r_qr.headers.get('ETag')
                                self.assertTrue(etag)
                                self.assertIn('var qrcode', await r_qr.text())
                                r_qr_304 = await h_tc.get('/qrcode.js', headers={'Host': '127.0.0.1:8095', 'If-None-Match': etag})
                                self.assertEqual(r_qr_304.status, 304)

                                # 2. Disabled plugin -> status reflects False & send returns 409
                                r_off = await h_tc.get('/api/home/muse/status', headers={'Host': '127.0.0.1:8095'})
                                self.assertEqual(r_off.status, 200)
                                self.assertFalse((await r_off.json())['plugin_enabled'])
                                r_off_send = await h_tc.post('/api/home/muse/send', json={'text': '继续'}, headers=hdrs)
                                self.assertEqual(r_off_send.status, 409)

                                # 3. Enable plugin -> live connected status
                                plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True}}), encoding='utf-8')
                                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                                muse_api._PROBE_CACHE.update({'at': 0.0, 'sock': '', 'state': '', 'val': None})

                                r_on = await h_tc.get('/api/home/muse/status?fresh=1', headers={'Host': '127.0.0.1:8095'})
                                self.assertEqual(r_on.status, 200)
                                j_on = await r_on.json()
                                self.assertTrue(j_on['plugin_enabled'])
                                self.assertTrue(j_on['connected'])
                                self.assertEqual(j_on['muse_name'], 'MyMuse')

                                # 4. Sync quick send -> uses {"message": ..., "wait": ...}, logs inbox, speaks reply
                                r_send = await h_tc.post('/api/home/muse/send', json={'text': '确认'}, headers=hdrs)
                                self.assertEqual(r_send.status, 200)
                                j_send = await r_send.json()
                                self.assertEqual(j_send['status'], 'done')
                                self.assertGreaterEqual(len(j_send['inbox']), 2)
                                self.assertTrue(any(r.get('message') == '确认' for r in seen_sock_reqs), seen_sock_reqs)
                                await asyncio.sleep(0.05)
                                self.assertTrue(any(s['tag'] == 'muse_reply' for s in said), said)

                                # 5. Replay message -> non-blocking queued=True, calls say_internal with cleaned TTS text
                                self.assertNotIn('hatch_widget', muse_api.clean_for_tts('已查询完毕 [[hatch_widget:widget-abc]]'))
                                msg_id = j_send['inbox'][-1]['id']
                                r_rep = await h_tc.post('/api/home/muse/replay', json={'id': msg_id}, headers=hdrs)
                                self.assertEqual(r_rep.status, 200)
                                j_rep = await r_rep.json()
                                self.assertTrue(j_rep.get('queued'))
                                self.assertEqual(j_rep['spoken'], '已经帮你确认')
                                await asyncio.sleep(0.05)
                                self.assertTrue(any(s['tag'] == 'muse_replay' for s in said), said)

                                # 6. Async partial task -> spawns watcher, updates inbox & speaks completion
                                mode_box['async'] = True
                                r_async = await h_tc.post('/api/home/muse/send', json={'text': '查看进度'}, headers=hdrs)
                                self.assertEqual(r_async.status, 200)
                                self.assertEqual((await r_async.json())['status'], 'running')
                                if muse_api._WATCH_TASKS:
                                    await asyncio.gather(*list(muse_api._WATCH_TASKS), return_exceptions=True)
                                r_after = await h_tc.get('/api/home/muse/status', headers={'Host': '127.0.0.1:8095'})
                                j_after = await r_after.json()
                                self.assertTrue(any('https://example.com/deals' in it.get('text', '') for it in j_after['inbox']))
                                self.assertTrue(any(s['tag'] == 'muse_done' for s in said), said)

                                # 7. PTT start & stop -> forwards seq & route='muse'
                                r_ps = await h_tc.post('/api/home/muse/ptt/start', json={'seq': 42}, headers=hdrs)
                                self.assertEqual(r_ps.status, 200)
                                r_pe = await h_tc.post('/api/home/muse/ptt/stop', json={'seq': 42}, headers=hdrs)
                                self.assertEqual(r_pe.status, 200)
                                await asyncio.sleep(0.05)
                                self.assertIn(('start', 42, 'muse'), ptt_calls)
                                self.assertIn(('stop', 42), ptt_calls)

                                # 8. Large >64 KiB response forwarded cleanly by thinksmart-home proxy
                                mode_box['large'] = True
                                r_big = await h_tc.post('/api/home/muse/send', json={'text': '大结果测试'}, headers=hdrs)
                                self.assertEqual(r_big.status, 200)
                                j_big = await r_big.json()
                                self.assertGreaterEqual(len(j_big['reply']), 80000)

            try:
                asyncio.run(_run())
            finally:
                asyncio.run(muse_api.shutdown_tasks())
                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                stop_sock.set()
                t_sock.join(timeout=2)

    def test_11_dual_wake_collision_and_verify_hardening(self):
        base_cfg = {
            'wake_words': [wk.PRESETS[0][0]],
            'custom_wake_words': [],
            'muse_wake_enabled': True,
            'muse_wake_word': assistant.MUSE_DEFAULT_WAKE_WORD,
        }
        with self.assertRaises(ValueError):
            assistant.build_custom_mutation(base_cfg, 'add', '你好缪斯')
        with self.assertRaises(ValueError):
            assistant.normalize(base_cfg, {'custom_wake_words': ['n ǐ h ǎo m iù s ī @你好缪斯']})
        with self.assertRaises(ValueError):
            assistant.normalize(base_cfg, {'muse_wake_word': 'a\nb@坏词'})
        if sherpa_onnx is not None:
            from thinksmart_client.kws import Kws
            with self.assertRaises(ValueError):
                Kws._validate_keywords('/nonexistent', ['n ǐ h ǎo\n@坏词'])
            # Continuous natural wake timestamps pass
            self.assertTrue(Kws._is_continuous_hit([0.32, 0.44, 0.68, 0.72, 0.88, 1.0, 1.16, 1.2], []))
            # Quiet comma pause passes (low energy inside gap)
            quiet_tl = [(t * 0.04, (t + 1) * 0.04, 0.001 if 19 <= t <= 34 else 0.08) for t in range(45)]
            self.assertTrue(Kws._is_continuous_hit([0.32, 0.40, 0.64, 0.70, 1.42, 1.50, 1.66, 1.74], quiet_tl))
            # Intervening speech inside large gap ("你好，这个小制作真不错") rejected
            speech_tl = [(t * 0.04, (t + 1) * 0.04, 0.07) for t in range(45)]
            self.assertFalse(Kws._is_continuous_hit([0.32, 0.40, 0.52, 0.68, 1.36, 1.44, 1.52, 1.56], speech_tl))
            # Huge hard gap (>0.85s) rejected even without timeline
            self.assertFalse(Kws._is_continuous_hit([0.32, 0.40, 0.52, 0.60, 1.52, 1.56, 1.68, 1.72], []))

        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / 'client.json'
            cfg_p.write_text(json.dumps({
                'custom_wake_words': ['x iǎo b ǎi @小白', 'b a d\n@坏词'],
                'wake_words': [wk.PRESETS[0][0]],
            }), encoding='utf-8')
            with mock.patch.object(client_config, 'PATH', cfg_p):
                loaded = client_config.load()
            self.assertEqual(loaded['custom_wake_words'], ['x iǎo b ǎi @小白'])

        if np is not None:
            from thinksmart_client import wake_verify
            matcher = wake_verify.Matcher([wk.PRESETS[0][0], assistant.MUSE_DEFAULT_WAKE_WORD])
            for ok_p in ('你好缪斯', '缪斯', '谬斯', '妙斯'):
                ok, why = matcher.judge(ok_p, expected_label='你好缪斯')
                self.assertTrue(ok, f'{ok_p!r} should pass ({why})')
            for bad_p in ('没死', '迷思', '美丝'):
                ok, why = matcher.judge(bad_p, expected_label='你好缪斯')
                self.assertFalse(ok, f'{bad_p!r} should be rejected ({why})')
            self.assertTrue(wake_verify.label_matches('你好缪斯', '缪斯'))
            self.assertTrue(wake_verify.label_matches('你好缪斯', '你好缪斯'))
            self.assertFalse(wake_verify.label_matches('你好缪斯', '小智'))

    def test_12_muse_bridge_streaming_flock_and_errors(self):
        from core.agent import muse_bridge

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            sock_p = td_p / 'muse.sock'
            inbox_p = td_p / 'inbox.json'
            plg_p = td_p / 'plugins.json'
            plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True}}), encoding='utf-8')

            # Concurrent multi-thread append_inbox must never lose records
            def _worker(tid: int):
                for idx in range(10):
                    muse_bridge.append_inbox('user', f't{tid}-{idx}', 'sent', 'voice')

            with mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': str(inbox_p)}):
                threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)
            items = muse_bridge._read_inbox_unlocked(inbox_p)
            self.assertEqual(len(items), 40)

            stream_mode = {'case': 'fail_status'}
            spoken = []

            def _serve_sock():
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_p))
                    srv.listen(8)
                    srv.settimeout(0.2)
                    while not stop_sock.is_set():
                        try:
                            cs, _ = srv.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        with cs:
                            raw = cs.makefile('rb').readline()
                            if not raw:
                                continue
                            req = json.loads(raw.decode('utf-8'))
                            if req.get('op') == 'subscribe_chat':
                                cs.sendall(b'{"type":"ready"}\n')
                                if stream_mode['case'] == 'fail_status':
                                    cs.sendall((json.dumps({
                                        'type': 'chat_event',
                                        'event': {'type': 'event', 'event': 'task.status', 'payload': {'status': 'failed', 'error': 'timeout'}},
                                    }) + '\n').encode('utf-8'))
                                else:
                                    cs.sendall((json.dumps({
                                        'type': 'chat_event',
                                        'event': {'type': 'event', 'event': 'delta.text_append', 'payload': {'text': '第一段'}},
                                    }) + '\n').encode('utf-8'))
                                    cs.sendall((json.dumps({
                                        'type': 'chat_event',
                                        'event': {'type': 'event', 'event': 'message.assistant', 'payload': {'message_id': 'a-1', 'display_text': '第一段完整汇总'}},
                                    }) + '\n').encode('utf-8'))
                                    cs.sendall((json.dumps({
                                        'type': 'chat_event',
                                        'event': {'type': 'event', 'event': 'task.status', 'payload': {'status': 'completed'}},
                                    }) + '\n').encode('utf-8'))

            stop_sock = threading.Event()
            t_sock = threading.Thread(target=_serve_sock, daemon=True)
            t_sock.start()

            async def _say_ok(_txt, tag=''):
                spoken.append(tag)

            class _FakeConn:
                client_abort = False

                def _is_closing(self):
                    return False

            async def _run():
                with mock.patch.dict(os.environ, {'THINKSMART_MUSE_WATCH_SEC': '10', 'THINKSMART_PLUGINS_FILE': str(plg_p)}), \
                     mock.patch.object(muse_bridge, 'announce_sync', side_effect=lambda text, tag='': spoken.append((text, tag)) or True):
                    fail_inbox = td_p / 'fail_inbox.json'
                    with mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': str(fail_inbox), 'THINKSMART_MUSE_SOCK': str(sock_p)}):
                        muse_bridge._spawn_watch_task(
                            {'reply': '临时种子提示不应作为失败正文', 'result': {'message_id': 'u-f1'}},
                        )
                        if muse_bridge._WATCH_TASKS:
                            await asyncio.gather(*list(muse_bridge._WATCH_TASKS), return_exceptions=True)
                        fail_rows = muse_bridge._read_inbox_unlocked(fail_inbox)
                        self.assertEqual(len(fail_rows), 1)
                        self.assertEqual(fail_rows[0]['status'], 'error')
                        self.assertNotIn('临时种子提示', fail_rows[0]['text'])

                        stream_mode['case'] = 'reconcile'
                        rec_inbox = td_p / 'rec_inbox.json'
                        with mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': str(rec_inbox)}):
                            muse_bridge._spawn_watch_task(
                                {'reply': '', 'result': {'message_id': 'u-r1'}},
                            )
                            if muse_bridge._WATCH_TASKS:
                                await asyncio.gather(*list(muse_bridge._WATCH_TASKS), return_exceptions=True)
                            rec_rows = muse_bridge._read_inbox_unlocked(rec_inbox)
                            self.assertEqual(len(rec_rows), 1)
                            self.assertEqual(rec_rows[0]['status'], 'done')
                            self.assertEqual(rec_rows[0]['text'], '第一段完整汇总')

            try:
                asyncio.run(_run())
            finally:
                stop_sock.set()
                t_sock.join(timeout=2)

    def test_13_muse_api_concurrency_watcher_and_probe(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            sock_p = td_p / 'muse.sock'
            inbox_p = td_p / 'inbox.json'
            state_dir = td_p / 'state'
            state_dir.mkdir(parents=True)
            state_p = state_dir / 'device_state.json'
            pairing_p = state_dir / 'pairing.json'
            plg_p = td_p / 'plugins.json'
            plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True}}), encoding='utf-8')

            # 1. Corrupt inbox JSON returns [] cleanly without leaking FDs
            inbox_p.write_text('{corrupt', encoding='utf-8')
            self.assertEqual(muse_api.read_inbox(inbox_p), [])

            # 2. _running_task_count ignores notify/alarm and scans past user when reply_to matches
            now = int(time.time())
            sample_inbox = [
                {'id': 'u1', 'at': now, 'role': 'user', 'status': 'sent', 'text': 'q1'},
                {'id': 'm1', 'at': now, 'role': 'muse', 'status': 'running', 'reply_to': 'u1', 'text': 'running'},
                {'id': 'n1', 'at': now, 'role': 'muse', 'status': 'notify', 'text': 'notif'},
                {'id': 'a1', 'at': now, 'role': 'muse', 'status': 'alarm', 'text': 'alarm'},
                {'id': 'u2', 'at': now, 'role': 'user', 'status': 'sent', 'text': 'q2'},
            ]
            self.assertEqual(muse_api._running_task_count(sample_inbox), 1)
            sample_inbox.append({'id': 'm1-done', 'at': now, 'role': 'muse', 'status': 'done', 'reply_to': 'u1', 'text': 'ok'})
            self.assertEqual(muse_api._running_task_count(sample_inbox), 0)

            # 3. probe_muse works without device_state.json (via pairing.json or connected socket)
            pairing_p.write_text('{}', encoding='utf-8')
            with mock.patch.dict(os.environ, {'THINKSMART_MUSE_SOCK': str(td_p / 'absent.sock'), 'THINKSMART_MUSE_STATE': str(state_p)}):
                muse_api.invalidate_probe_cache()
                pr = muse_api.probe_muse(force=True)
                self.assertFalse(pr['connected'])
                self.assertTrue(pr['paired'])

            hold_send = threading.Event()
            sock_ready = threading.Event()
            got_first = threading.Event()
            large_text = 'X' * 90000

            def _serve_sock():
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_p))
                    srv.listen(8)
                    sock_ready.set()
                    srv.settimeout(0.2)
                    while not stop_sock.is_set():
                        try:
                            cs, _ = srv.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        with cs:
                            raw = cs.makefile('rb').readline()
                            if not raw:
                                continue
                            req = json.loads(raw.decode('utf-8'))
                            if req.get('op') == 'subscribe_chat':
                                cs.sendall(b'{"type":"ready"}\n')
                                cs.sendall((json.dumps({
                                    'type': 'chat_event',
                                    'event': {'type': 'event', 'event': 'message.assistant', 'payload': {'message_id': 'a-big', 'display_text': large_text}},
                                }) + '\n').encode('utf-8'))
                                cs.sendall((json.dumps({
                                    'type': 'chat_event',
                                    'event': {'type': 'event', 'event': 'task.status', 'payload': {'status': 'completed'}},
                                }) + '\n').encode('utf-8'))
                            else:
                                got_first.set()
                                hold_send.wait(timeout=3.0)
                                cs.sendall(json.dumps({'ok': True, 'partial': True, 'reply': '', 'result': {'message_id': 'u-slow'}}).encode('utf-8') + b'\n')

            stop_sock = threading.Event()
            t_sock = threading.Thread(target=_serve_sock, daemon=True)
            t_sock.start()
            self.assertTrue(sock_ready.wait(timeout=2.0), 'mock muse socket did not bind in time')

            said_log = []

            class _SlowClient:
                state = 'idle'
                ptt_held = False
                in_call = False

                def _intercom_active(self):
                    return self.in_call

                def cancel_internal_say(self, _tag=''):
                    return 0

                async def say_internal(self, text, tag=''):
                    await asyncio.sleep(0.2)
                    said_log.append((text, tag))
                    return True

            cli = _SlowClient()

            async def _run():
                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                env_patch = {
                    'THINKSMART_PLUGINS_FILE': str(plg_p),
                    'THINKSMART_MUSE_SOCK': str(sock_p),
                    'THINKSMART_MUSE_INBOX': str(inbox_p),
                    'THINKSMART_MUSE_WATCH_SEC': '10',
                    'THINKSMART_MUSE_SCREEN_WAIT_SEC': '5',
                }
                with mock.patch.dict(os.environ, env_patch):
                    # 4. Concurrent send returns 409 immediately while first holds lock
                    t1 = asyncio.create_task(muse_api.send_message(cli, 'first'))
                    self.assertTrue(await asyncio.to_thread(got_first.wait, 2.0), 'first send did not reach mock socket')
                    st2, d2 = await muse_api.send_message(cli, 'second')
                    self.assertEqual(st2, 409)
                    self.assertFalse(d2['ok'])
                    hold_send.set()
                    st1, _d1 = await t1
                    self.assertEqual(st1, 200)

                    # 5. Async watcher reads >64 KiB frame without LimitOverrunError
                    if muse_api._WATCH_TASKS:
                        await asyncio.gather(*list(muse_api._WATCH_TASKS), return_exceptions=True)
                    rows = muse_api.read_inbox(inbox_p)
                    self.assertTrue(any(
                        r.get('status') == 'done'
                        and r.get('text', '').startswith('X' * 1000)
                        and len(r.get('text', '')) == 4000
                        for r in rows
                    ), rows)

                    # 6. Non-blocking replay returns immediately with queued=True, and busy intercom returns 409
                    t0 = time.monotonic()
                    st_r, d_r = await muse_api.replay_message(cli, text='简单播报一下')
                    self.assertLess(time.monotonic() - t0, 0.15)
                    self.assertEqual(st_r, 200)
                    self.assertTrue(d_r.get('queued'))
                    await asyncio.sleep(0.25)
                    self.assertTrue(any(tag == 'muse_replay' for _, tag in said_log))

                    cli.in_call = True
                    st_busy, _ = await muse_api.replay_message(cli, text='通话中测试')
                    self.assertEqual(st_busy, 409)

            try:
                asyncio.run(_run())
            finally:
                asyncio.run(muse_api.shutdown_tasks())
                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                stop_sock.set()
                t_sock.join(timeout=2)

    def test_14_kws_monotonic_curves_hpf_and_local_verifier(self):
        # 1. Strict monotonic curves across kws_threshold 0.15..0.55 and label collision dedup
        prev_xz = 0.0
        prev_mu = [0.0] * 6   # r65: six Muse variants
        for step in range(15, 56):
            th = step / 100.0
            lines = assistant.kws_keyword_lines({
                'wake_words': [wk.PRESETS[0][0]],
                'muse_wake_enabled': True,
                'muse_wake_word': assistant.MUSE_DEFAULT_WAKE_WORD,
                'kws_threshold': th,
                'kws_score': 2.0,
            })
            xz_v = float(lines[0].split('#')[1].split()[0])
            mu_vs = [float(ln.split('#')[1].split()[0]) for ln in lines[1:]]
            self.assertGreaterEqual(xz_v, prev_xz, f'non-monotonic xz at {th}: {xz_v} < {prev_xz}')
            for idx, mv in enumerate(mu_vs):
                self.assertGreaterEqual(mv, prev_mu[idx], f'non-monotonic mu[{idx}] at {th}: {mv} < {prev_mu[idx]}')
            prev_xz = xz_v
            prev_mu = mu_vs

        # Label collision between wake_words and muse_wake_word deduplicated
        dedup_ww = assistant.effective_wake_words({
            'wake_words': [wk.PRESETS[0][0], 'n i h ao m iu s i @你好缪斯'],
            'muse_wake_enabled': True,
            'muse_wake_word': assistant.MUSE_DEFAULT_WAKE_WORD,
        })
        self.assertEqual(dedup_ww.count(assistant.MUSE_DEFAULT_WAKE_WORD), 1)
        self.assertEqual(len(dedup_ww), 2)

        # 2. Local verifier token matching + span / gap / HPF filtering
        if np is not None:
            try:
                from thinksmart_client import kws as kws_mod
            except (ImportError, OSError):
                kws_mod = None
            if kws_mod is not None:
                Kws = kws_mod.Kws
                for toks in (
                    ['n', 'ǐ', 'h', 'ǎo', 'x', 'iǎo', 'zh', 'ì'],
                    ['l', 'ǐ', 'h', 'ǎo', 's', 'ǎo', 'z', 'ì'],
                ):
                    ok, why = Kws.verify_local_tokens('你好小智', toks, strict_level=1)
                    self.assertTrue(ok, f'{toks} should match ({why})')
                for bad_toks in (
                    ['n', 'ǐ', 'h', 'ǎo', 'x', 'iǎo', 'zh', 'ì', 'z', 'uò'],
                    ['n', 'ǐ', 'h', 'ǎo', 'x', 'iǎo', 'zh', 'ī', 'sh', 'í'],
                    ['n', 'ǐ', 'h', 'ǎo', 'b', 'ó', 'sh', 'ì'],
                    ['n', 'ǐ', 'h', 'ǎo', 'x', 'iǎo', 'l', 'ǐ'],
                ):
                    ok, why = Kws.verify_local_tokens('你好小智', bad_toks, strict_level=1)
                    self.assertFalse(ok, f'{bad_toks} should be rejected ({why})')

                for mu_ok in (
                    ['n', 'ǐ', 'h', 'ǎo', 'm', 'iù', 's', 'ī'],
                    ['n', 'ǐ', 'h', 'ǎo', 'y', 'òu', 's', 'ī'],
                    ['n', 'ǐ', 'h', 'ǎo', 'm', 'i', 'ou'],
                ):
                    ok, why = Kws.verify_local_tokens('你好缪斯', mu_ok, strict_level=1)
                    self.assertTrue(ok, f'{mu_ok} should match ({why})')
                for mu_bad in (
                    ['j', 'īn', 't', 'iān', 't', 'iān', 'q', 'ì'],
                    ['n', 'ǐ', 'h', 'ǎo', 'm', 'ěi', 'sh', 'í'],
                    ['n', 'ǐ', 'h', 'ǎo', 'm', 'ù', 'd', 'ān', 's', 'ī'],
                ):
                    ok, why = Kws.verify_local_tokens('你好缪斯', mu_bad, strict_level=1)
                    self.assertFalse(ok, f'{mu_bad} should reject ({why})')

                # Span > 1.45s and leading gap > 0.85s rejected
                self.assertFalse(Kws._is_continuous_hit([0.1, 0.2, 0.4, 0.5, 0.9, 1.0, 1.5, 1.7], []))
                tl_lead = [(t * 0.04, (t + 1) * 0.04, 0.06) for t in range(35)]
                self.assertFalse(Kws._is_continuous_hit([0.1, 0.15, 1.05, 1.10, 1.15, 1.20, 1.25, 1.30], tl_lead))

                # HPF suppresses DC + 10Hz rumble while passing 1kHz signal
                fake_self = types.SimpleNamespace(_hpf_prev_x=0.0, _hpf_prev_y=0.0)
                t_arr = np.arange(3200, dtype=np.float32) / 16000.0
                dc_rumble = (0.3 + 0.25 * np.sin(2 * np.pi * 10.0 * t_arr)).astype(np.float32)
                filtered_rumble = Kws._apply_hpf(fake_self, dc_rumble)
                self.assertLess(float(np.mean(np.abs(filtered_rumble[800:]))), 0.05)

                if sherpa_onnx is not None and KWS_MODEL_DIR.is_dir():
                    kws = Kws(
                        str(KWS_MODEL_DIR),
                        assistant.kws_keyword_lines({'wake_words': [wk.PRESETS[0][0]], 'muse_wake_enabled': True}),
                        score=2.0, threshold=0.25, paths=10, gain_db=10,
                    )
                    kws_mod._get_local_recognizer(str(KWS_MODEL_DIR))
                    self.assertTrue(kws.has_local_verifier())
                    t0 = time.monotonic()
                    ok_v, why_v = kws.verify_local_hit(np.zeros(28800, dtype=np.float32), '你好小智', strict_level=1)
                    self.assertLess(time.monotonic() - t0, 1.0)
                    self.assertIsInstance(ok_v, bool)
                    self.assertIsInstance(why_v, str)

    def test_15_client_round2_guards_and_muse_api_hardening(self):
        # 1. muse_api 195-char TTS cap, clean_for_display, upsert_inbox_reply, 0660 lock, hidden disabled inbox
        self.assertLessEqual(muse_api.MAX_SPEAK_CHARS, 200)
        long_md = '[点此](https://example.com) 第一行\n第二行 ```py\nprint(1) [[hatch_widget:{}]] ' + ('测试内容' * 70)
        tts_out = muse_api.clean_for_tts(long_md)
        self.assertLessEqual(len(tts_out), 195)
        self.assertNotIn('hatch_widget', tts_out)
        self.assertEqual(muse_api.clean_for_display('结果 [[hatch_widget:{"a":1}]] 完成'), '结果  完成')

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            inbox_p = td_p / 'inbox.json'
            plg_p = td_p / 'plugins.json'
            plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': False}}), encoding='utf-8')
            with mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': str(inbox_p), 'THINKSMART_PLUGINS_FILE': str(plg_p)}):
                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                muse_api.append_inbox({'role': 'user', 'text': '查进度', 'status': 'sent', 'source': 'screen', 'message_id': 'm-run-1'})
                muse_api.append_inbox({'role': 'muse', 'text': '执行中 [[hatch_widget:{"x":1}]]', 'status': 'running', 'source': 'screen', 'reply_to': 'm-run-1'})
                muse_api.upsert_inbox_reply({'role': 'muse', 'text': '全部完成了', 'status': 'done', 'source': 'async', 'reply_to': 'm-run-1'})
                rows = muse_api.read_inbox(inbox_p)
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[1]['status'], 'done')
                self.assertEqual(rows[1]['text'], '全部完成了')
                # Hardened r112: hook inbox writes moved server-side (ubuntu), so lock & inbox are 0600 owner-only.
                self.assertEqual(stat.S_IMODE(os.stat(td_p / '.inbox.lock').st_mode), 0o600)

                fake_cli = types.SimpleNamespace(ptt_held=False, _active_route='default')
                st_off = asyncio.run(muse_api.build_status(fake_cli, force_probe=False))
                self.assertFalse(st_off['plugin_enabled'])
                self.assertEqual(st_off['inbox'], [])

        # 2. Client app.py Stage-1.5 & route/race guards when deps available (on Lenovo / full env)
        try:
            from thinksmart_client.app import Client
        except (ImportError, OSError):
            Client = None
        if Client is not None:
            self.assertTrue(Client._need_keep_recent({'wake_verify': 'hub'}, [], '/nonexistent'))
            if KWS_MODEL_DIR.is_dir():
                self.assertTrue(Client._need_keep_recent({'wake_verify': ''}, [wk.PRESETS[0][0]], str(KWS_MODEL_DIR)))
                self.assertFalse(Client._need_keep_recent({'wake_verify': ''}, [wk.PRESETS[1][0]], str(KWS_MODEL_DIR)))
            added = []
            states = []
            fake_c = types.SimpleNamespace(
                cfg={'wake_verify': '', 'wake_words': [wk.PRESETS[0][0]], 'muse_wake_enabled': False},
                muse_wake_allowed=lambda: False,
                _active_route='muse',
                _cur_turn_route='default',
                _screen_held=False,
                _reply_gen=0,
                ring=None,
                _stale=lambda _m: False,
                mute_audio=False,
                abort_pending=None,
                uploading=False,
                listen_mode='realtime',
                speech_end=0.0,
                listen_since=0.0,
                awaiting_text=False,
                recognising=False,
                vad_ended=False,
                hub_pending=False,
                heard=False,
                deadline=None,
                recognised=0,
                reply_samples=0,
                listen_after_reply=False,
                question=None,
                bot_msg=None,
                entry='m1',
                state='listening',
                events=types.SimpleNamespace(publish=lambda *_a: None),
                display=None,
                set_state=lambda st, **_kw: states.append(st),
                add_message=lambda role, text: added.append((role, text)) or {'role': role, 'text': text},
            )

            async def _run_on_json():
                await Client._on_json(fake_c, {'type': 'stt', 'route': 'muse', 'text': '你好缪斯 查天气'})
                self.assertEqual(fake_c._cur_turn_route, 'muse')
                await Client._on_json(fake_c, {'type': 'tts', 'state': 'sentence_start', 'text': 'Muse 后台处理中'})
                self.assertEqual(added, [])
                await Client._on_json(fake_c, {'type': 'stt', 'model': 'm1', 'text': '你好小智'})
                self.assertEqual(fake_c._cur_turn_route, 'default')
                self.assertEqual(added, [('user', '你好小智')])

            asyncio.run(_run_on_json())

    def test_16_hub_bridge_ctl_hook_round2_hardening(self):
        from core.agent import muse_bridge

        self.assertLessEqual(muse_bridge.MAX_SPEAK_CHARS, 200)
        self.assertFalse(muse_bridge.is_loopback_conn(types.SimpleNamespace()))
        self.assertEqual(muse_bridge.strip_muse_prefix('你好缪斯 在。'), '')
        self.assertEqual(muse_bridge.strip_muse_prefix('你好缪斯 查明天天气'), '查明天天气')
        self.assertEqual(muse_bridge.clean_for_display('答复\n[[hatch_widget:{"a":1}]]'), '答复')

        # Foreign parent_id task.status must not close watcher prematurely
        st_m = muse_bridge._ChatStreamState({'message_id': 'u-mine', 'session_id': 's1'})
        fin, _, _ = st_m.feed({
            'type': 'chat_event',
            'event': {'type': 'event', 'event': 'task.status', 'payload': {'status': 'completed', 'reply_to_message_id': 'u-other'}},
        })
        self.assertFalse(fin)

        # Async unix send_chat_message_async round-trip
        with tempfile.TemporaryDirectory() as td:
            sock_p = Path(td) / 'muse.sock'
            inbox_p = Path(td) / 'inbox.json'
            stop_s = threading.Event()
            ready_s = threading.Event()

            def _srv():
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_p))
                    srv.listen(2)
                    ready_s.set()
                    srv.settimeout(0.2)
                    while not stop_s.is_set():
                        try:
                            cs, _ = srv.accept()
                        except socket.timeout:
                            continue
                        with cs:
                            raw = cs.makefile('rb').readline()
                            if raw:
                                cs.sendall((json.dumps({'ok': True, 'reply': 'async ok', 'result': {'message_id': 'm1'}}) + '\n').encode())

            th = threading.Thread(target=_srv, daemon=True)
            th.start()
            self.assertTrue(ready_s.wait(2.0))
            try:
                res = asyncio.run(muse_bridge.send_chat_message_async('hi', wait_s=5, path=str(sock_p)))
                self.assertTrue(res['ok'])
                self.assertEqual(res['reply'], 'async ok')
            finally:
                stop_s.set()
                th.join(timeout=2)

            with mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': str(inbox_p)}):
                muse_bridge.append_inbox('muse', '执行中', 'running', 'voice', reply_to='ref-1')
                muse_bridge.upsert_inbox_reply('完成报告 [[hatch_widget:{}]]', 'done', 'async', reply_to='ref-1')
                rows = muse_bridge._read_inbox_unlocked(inbox_p)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['status'], 'done')
                self.assertEqual(rows[0]['text'], '完成报告')

        # Privileged ctl & sudoers checks
        ctl_mod = _load_mod('test_thinksmart_muse_ctl_r64_2', SYS_SBIN / 'thinksmart-muse-ctl')
        with mock.patch.dict(os.environ, {'SUDO_UID': '1000'}, clear=False):
            self.assertFalse(ctl_mod._allow_env_overrides())
        with mock.patch.dict(os.environ, {'INVOCATION_ID': 'abc'}, clear=False), mock.patch.object(os, 'geteuid', return_value=0):
            self.assertFalse(ctl_mod._allow_env_overrides())
        self.assertEqual(ctl_mod._ctl_run_dir().as_posix(), '/run/thinksmart-muse-ctl' if not os.environ.get('THINKSMART_MUSE_RUN_DIR') else os.environ['THINKSMART_MUSE_RUN_DIR'])
        if IS_REPO:
            sud = (DEV_DIR / 'configs' / 'etc' / 'sudoers.d' / 'thinksmart-muse-ctl').read_text(encoding='utf-8')
            self.assertNotIn('set-token', sud)
            self.assertNotIn('set-proxy', sud)
            self.assertIn('thinksmart-muse-ctl status', sud)
            self.assertIn('thinksmart-muse-ctl pair-status', sud)

        # Hook notify strips widgets and caps TTS <= 195 chars
        hook_mod = _load_mod('test_thinksmart_muse_hook_r64_2', SYS_BIN / 'thinksmart-muse-hook')
        said = []
        with tempfile.TemporaryDirectory() as td:
            inbox_p = Path(td) / 'inbox.json'
            with mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': str(inbox_p)}), mock.patch.object(
                hook_mod, '_post_local_json', side_effect=lambda p, payload: said.append((p, payload)) or (200, {'ok': True})
            ):
                rc, _out = hook_mod._cmd_notify({'text': '【重要】[[hatch_widget:{"a":1}]] ' + ('正文' * 150)})
                self.assertEqual(rc, 0)
                self.assertEqual(len(said), 1)
                self.assertLessEqual(len(said[0][1]['text']), 195)
                self.assertNotIn('hatch_widget', said[0][1]['text'])

    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_17_admin_home_ota_sync_round2_contracts(self):
        from aiohttp.test_utils import TestClient, TestServer

        # 1. Admin rejects 你好缪斯 in wake/custom & settings/voice + hides inbox when disabled
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            state_dir = td_p / 'admin'
            state_dir.mkdir()
            client_cfg = td_p / 'client.json'
            client_cfg.write_text(json.dumps({'wake_words': [wk.PRESETS[0][0]], 'muse_wake_enabled': True}), encoding='utf-8')
            plg_p = td_p / 'plugins.json'
            plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': False}}), encoding='utf-8')
            inbox_p = td_p / 'inbox.json'
            inbox_p.write_text(json.dumps([{'id': 'x1', 'at': 1, 'role': 'muse', 'status': 'done', 'text': 'secret'}]), encoding='utf-8')
            tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
            with mock.patch.dict(os.environ, {
                'ADMIN_STATE': str(state_dir),
                'ADMIN_CLIENT_CFG': str(client_cfg),
                'THINKSMART_PLUGINS_FILE': str(plg_p),
            }):
                adm = _load_mod('test_thinksmart_admin_r64_2', ADMIN_PY)
                adm.STATE_DIR = state_dir
                adm.CLIENT_CFG = client_cfg
                adm.MUSE_INBOX_FILE = inbox_p

                async def _run():
                    app = adm.make_app(adm.Admin())
                    async with TestClient(TestServer(app)) as cli:
                        hdr = {'Origin': f'http://127.0.0.1:{cli.server.port}'}
                        st_r = await cli.get('/admin/api/muse/status')
                        self.assertEqual(st_r.status, 200)
                        st_j = await st_r.json()
                        self.assertFalse(st_j['plugin_enabled'])
                        self.assertEqual(st_j['inbox'], [])

                        rk = await cli.post('/admin/api/wake/custom', json={'action': 'add', 'text': '你好缪斯'}, headers=hdr)
                        self.assertEqual(rk.status, 400)
                        rv = await cli.post('/admin/api/settings/voice', json={
                            'tts': {'selected': 'EdgeTTS', 'edge': {'voice': 'zh-CN-XiaoxiaoNeural'}},
                            'asr': {'selected': 'SherpaXASR'},
                            'wakeup': {'wake_words': [assistant.MUSE_DEFAULT_WAKE_WORD]},
                        }, headers=hdr)
                        self.assertEqual(rv.status, 400)

                try:
                    asyncio.run(_run())
                finally:
                    tp._CACHE.update({'path': '', 'sig': None, 'flags': None})

        # 2. thinksmart-home fail-closed + 504 timeout forwarding + JSON 400 / 413
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            plg_p = td_p / 'plugins.json'
            plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': False}}), encoding='utf-8')
            tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
            hm = _load_mod('test_thinksmart_home_r64_2', HOME_PY)

            async def _fake_post_504(*_args, **_kwargs):
                return 504, None

            async def _run_home():
                with mock.patch.dict(os.environ, {'THINKSMART_PLUGINS_FILE': str(plg_p)}), \
                     mock.patch.object(hm, 'STATE', td_p), \
                     mock.patch.object(hm, 'MSG_PATH', td_p / 'msgs.json'), \
                     mock.patch.object(hm, 'COUNTDOWN_PATH', td_p / 'cd.json'):
                    h_app = hm.make_app()
                    async with TestClient(TestServer(h_app)) as h_tc:
                        hdrs = {'Host': '127.0.0.1:8095', 'Origin': 'http://127.0.0.1:8095'}
                        r_off = await h_tc.post('/api/home/muse/send', json={'text': 'hi'}, headers=hdrs)
                        self.assertEqual(r_off.status, 409)
                        self.assertTrue((await r_off.json()).get('disabled'))

                        plg_p.write_text(json.dumps({'version': 1, 'plugins': {'muse': True}}), encoding='utf-8')
                        tp._CACHE.update({'path': '', 'sig': None, 'flags': None})

                        r_bad = await h_tc.post('/api/home/muse/send', data=b'{bad', headers={**hdrs, 'Content-Type': 'application/json'})
                        self.assertEqual(r_bad.status, 400)
                        self.assertFalse((await r_bad.json()).get('ok'))

                        r_ptt_bad = await h_tc.post('/api/home/muse/ptt/start', data=b'[]', headers={**hdrs, 'Content-Type': 'application/json'})
                        self.assertEqual(r_ptt_bad.status, 400)
                        self.assertFalse((await r_ptt_bad.json()).get('ok'))

                        r_big = await h_tc.post('/api/home/muse/ptt/start', data=('{"a":"' + 'x' * 17000 + '"}').encode(), headers={**hdrs, 'Content-Type': 'application/json'})
                        self.assertEqual(r_big.status, 413)
                        self.assertFalse((await r_big.json()).get('ok'))

                        with mock.patch.object(hm, '_post_json', side_effect=_fake_post_504):
                            r_to = await h_tc.post('/api/home/muse/send', json={'text': 'hi'}, headers=hdrs)
                            self.assertEqual(r_to.status, 504)
                            self.assertFalse((await r_to.json()).get('ok'))

            try:
                asyncio.run(_run_home())
            finally:
                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})

        # 3. install.sh, thinksmart-ota-ctl and sync_device.py Round-2 checks
        ota_ctl_mod = _load_mod('test_thinksmart_ota_ctl_r64_2', SYS_SBIN / 'thinksmart-ota-ctl')
        self.assertIn('hub', ota_ctl_mod._SHARED_LIB_MODS.get('/usr/local/bin/thinksmart_plugins.py', set()))
        if IS_REPO:
            inst_txt = (DEV_DIR / 'install.sh').read_text(encoding='utf-8')
            self.assertIn('/var/lib/thinksmart-muse', inst_txt)
            self.assertIn('thinksmart-muse-ctl.socket', inst_txt)
            sync_txt = (DEV_DIR.parent / 'tools' / 'sync_device.py').read_text(encoding='utf-8')
            self.assertIn("'/usr/local/bin/thinksmart_plugins.py': {{'home', 'client', 'intercom', 'admin', 'tutor', 'hub'}}", sync_txt)
            self.assertIn("muse_dir = '/var/lib/thinksmart-muse'", sync_txt)


if __name__ == '__main__':
    unittest.main(verbosity=2)
