#!/opt/thinksmart/client/current/.venv/bin/python
"""2026-12-26 Claude（r141）：照读者的反馈和建议，我们自己改的几处。

声音连不上（建议 33）
- 平时用的声音念不出来：先用豆包，没填或者也不行就用内置声音，不再静悄悄；
- 一个都念不出来：回答的文字照样上屏，屏幕说清原因，卡片按字数多留一会儿；一轮里等久过一次，后面不再逐句干等。

换了默认模型又跳回旧的（建议 33）
- 大屏自己选的模型带着当时的默认模型：默认后来换过（在后台保存、直接改配置文件、恢复备份都算），旧的选择作废。

Muse 通话十分钟就断（PR 37）
- 最长改成一小时；通话自己结束时，屏幕上说一句为什么。

从 Mac 投屏四周有黑边（PR 38）
- 来投屏的是 Mac 就报 1280x800，手机照旧报 1280x1280；头一次换过来要重新连一次，屏幕上会说。

搜 Wi-Fi 只看到一个网络（建议 34）
- 服务也能真的去搜；同名的 2.4G 和 5G 都标出来；搜失败了就说失败。

半夜自己亮、忘了关的页面让屏幕一直亮（建议 34）
- 每次亮屏记一行是谁点亮的，后台能看；计时停着、字打了一半，人走开十分钟就照常熄屏；相框可以选夜里熄屏。

全部用假数据，不连外网，不碰麦克风、喇叭和在跑的服务。带 HUB_PY 时（设备上）再用服务端真正的模块跑一遍。
"""
from __future__ import annotations

import __future__
import ast
import asyncio
import contextlib
import importlib.machinery
import importlib.util
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parent.parent
IS_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()
CLIENT = (DEV / 'xiaozhi-client') if IS_REPO else Path('/opt/thinksmart/client/current')
HUB = Path(os.environ.get('HUB_DIR') or (
    DEV / 'xiaozhi-hub/main/xiaozhi-server' if IS_REPO else '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server'))
HUB_PY = os.environ.get('HUB_PY', '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/.venv/bin/python')
ADMIN_PY = (DEV / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
APP_PY = CLIENT / 'thinksmart_client' / 'app.py'
MF_PY = HUB / 'core/utils/mac_failover.py'
BASE_PY = HUB / 'core/providers/tts/base.py'
INDEX_PY = HUB / 'core/providers/tts/index_stream.py'
ROUTER_PY = HUB / 'core/agent/llm_router.py'


def installed(repo, device):
    return DEV / repo if IS_REPO else Path(device)


ADMIN_PAGE = installed('admin/web/index.html', '/usr/local/share/thinksmart-admin/web/index.html')
HOME_PAGE = installed('home/web/index.html', '/usr/local/share/thinksmart-home/index.html')
OVERLAY_JS = installed('monitor/web/home_overlay.js', '/usr/local/share/thinksmart-monitor/home_overlay.js')
KIOSK = installed('kiosk', '/usr/local/bin')
SYS_BIN = installed('system/bin', '/usr/local/bin')
SYS_SBIN = installed('system/sbin', '/usr/local/sbin')
try:
    import yaml
except ImportError:
    yaml = None


def one(path, name, cls=None, **ns):
    """One function out of a file, compiled on its own: the file around it needs the device's libraries."""
    body = ast.parse(Path(path).read_text('utf-8')).body
    if cls:
        body = next(n for n in body if isinstance(n, ast.ClassDef) and n.name == cls).body
    node = next(n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    node.decorator_list = []
    exec(compile(ast.Module([node], []), str(path), 'exec', __future__.annotations.compiler_flag), ns)
    return ns[name]


def by_path(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def script(path, name):
    """A program as a module, with or without .py at the end."""
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


def cut(path, start, end):
    """A piece of a page, from one text up to the next."""
    s = Path(path).read_text('utf-8')
    a = s.index(start)
    return s[a:s.index(end, a)]


def in_node(code):
    exe = shutil.which('node')
    if not exe:
        raise unittest.SkipTest('node missing')
    r = subprocess.run([exe, '-e', code], capture_output=True, text=True, timeout=20)
    if r.returncode:
        raise AssertionError(r.stderr[-1500:])
    return json.loads(r.stdout)


def client_module(name):
    if str(CLIENT) not in sys.path:
        sys.path.insert(0, str(CLIENT))
    try:
        return importlib.import_module('thinksmart_client.' + name)
    except (ImportError, OSError) as e:
        raise unittest.SkipTest(f'client libraries missing ({e})')


def hub_stubs(**mods):
    """`from core.utils import x` inside a function under test finds the stand-ins given here."""
    core, utils = types.ModuleType('core'), types.ModuleType('core.utils')
    core.__path__, utils.__path__ = [], []
    core.utils = utils
    out = {'core': core, 'core.utils': utils}
    for k, v in mods.items():
        setattr(utils, k, v)
        out['core.utils.' + k] = v
    return mock.patch.dict(sys.modules, out)


class Lines:
    """A logger that keeps what was written."""
    def __init__(self):
        self.said = []

    def bind(self, **_k):
        return self

    def _add(self, *a, **_k):
        self.said.append(str(a[0]) if a else '')
    info = debug = warning = error = _add


@unittest.skipIf(yaml is None, 'yaml missing')
class LastVoice(unittest.TestCase):
    """core/utils/mac_failover.py: the built-in voice as the last resort."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix='ts-r141-')
        self.addCleanup(self.td.cleanup)
        self.cfg = Path(self.td.name) / 'c.yaml'
        env = {'THINKSMART_FAILOVER_CONFIG': str(self.cfg), 'THINKSMART_FAILOVER_PROBE': '0',
               'THINKSMART_FAILOVER_STATUS': str(Path(self.td.name) / 'st.json')}
        with mock.patch.dict(os.environ, env):
            self.mf = by_path(MF_PY, 'ts_r141_mac_failover')
        self.lines = Lines()
        self.mf._logger = self.lines
        self.base = {'TTS': {'EdgeTTS': {'type': 'edge', 'voice': 'zh-CN-YunxiNeural', 'output_dir': 'tmp/'},
                             'IndexStreamTTS': {'type': 'index_stream', 'api_url': 'http://192.0.2.1:9/tts'}},
                     'selected_module': {'TTS': 'IndexStreamTTS'}}
        p = mock.patch.object(self.mf, '_load_base_cfg', lambda: self.base)
        p.start()
        self.addCleanup(p.stop)

    def write(self, **d):
        self.cfg.write_text(yaml.safe_dump(d, allow_unicode=True), encoding='utf-8')
        self.mf._cfg_cache['sig'] = None

    DOUBAO = {'tts': {'api_key': 'k-test-0001'}}

    def test_when_it_is_the_last_resort(self):
        mf = self.mf
        self.write(LLM={})
        self.assertEqual(mf.builtin_voice_cfg()['voice'], 'zh-CN-YunxiNeural')
        self.assertTrue(mf.has_backup('tts'))
        self.assertFalse(mf.has_backup('asr') or mf.has_backup('llm'))
        self.assertEqual(mf.backup_label('tts'), '内置声音')
        self.write(failover=dict(self.DOUBAO))
        self.assertEqual(mf.backup_label('tts'), '豆包合成')
        self.assertIsNotNone(mf.builtin_voice_cfg(), 'still there for when Doubao fails too')
        # the family's own voice settings win over the shipped ones
        self.write(TTS={'EdgeTTS': {'voice': 'zh-CN-XiaoyiNeural', 'volume': 0}})
        self.assertEqual((mf.builtin_voice_cfg()['voice'], mf.builtin_voice_cfg()['volume']), ('zh-CN-XiaoyiNeural', 0))

    def test_when_it_is_not(self):
        mf = self.mf
        for cfg in ({'selected_module': {'TTS': 'EdgeTTS'}},
                    {'selected_module': {'TTS': 'MyVoice'}, 'TTS': {'MyVoice': {'type': 'Edge'}}},
                    {'failover': {'enabled': False}}):
            self.write(**cfg)
            self.assertIsNone(mf.builtin_voice_cfg(), cfg)
            self.assertFalse(mf.has_backup('tts'), cfg)
        self.base = {}
        self.write(LLM={})
        self.assertIsNone(mf.builtin_voice_cfg(), 'nobody knows which voice is the normal one: keep out of it')

    def test_doubao_first_then_the_built_in_voice(self):
        mf, asked = self.mf, []

        async def doubao(_c, text, _sr):
            asked.append('doubao')
            return b'' if self.down else b'\1\0' * 10

        class Voice:
            async def text_to_speak(_s, text, _f):
                asked.append('builtin')
                if self.off:
                    raise OSError('no route')
                return b'mp3'
        self.down = self.off = False
        with mock.patch.object(mf, '_doubao_tts_pcm', doubao), mock.patch.object(mf, '_builtin_voice', lambda _c: Voice()), \
                mock.patch.object(mf, '_decode_builtin', lambda a, _i, _sr: b'\2\0' * 10):
            self.write(failover=dict(self.DOUBAO))
            self.assertEqual(mf.backup_tts_pcm_sync('你好'), b'\1\0' * 10)
            self.down = True
            self.assertEqual(mf.backup_tts_pcm_sync('你好'), b'\2\0' * 10)
            self.assertEqual(asked, ['doubao', 'doubao', 'builtin'])
            self.write(LLM={})
            self.assertEqual(mf.backup_tts_pcm_sync('你好'), b'\2\0' * 10)
            self.assertIsNone(mf.backup_tts_pcm_sync('……'), 'nothing to say')
            # it cannot be reached either: known for a minute, not asked for every sentence
            self.off, asked[:] = True, []
            self.assertIsNone(mf.backup_tts_pcm_sync('你好'))
            self.assertIsNone(mf.backup_tts_pcm_sync('你好'))
            self.assertEqual(asked, ['builtin'])
            mf._builtin['fail_until'], self.off = 0.0, False
            self.assertEqual(mf.backup_tts_pcm_sync('你好'), b'\2\0' * 10)

    def test_a_voice_that_is_not_the_mac_is_not_probed(self):
        mf = self.mf
        self.write(selected_module={'TTS': 'OpenAITTS'}, TTS={'OpenAITTS': {'type': 'openai', 'api_url': 'https://example.com/v1/audio/speech'}})
        mf.register_primary('tts', 'http://192.0.2.1:9/tts')
        mf.mark_failed('tts', 'x')
        self.assertTrue(mf.use_backup('tts'))
        mf.primary_is_cloud('tts')                    # the family chose another voice: the Mac's failure says nothing about it
        self.assertFalse(mf.use_backup('tts'))
        self.assertNotIn('tts', mf._targets)
        self.lines.said.clear()
        mf.mark_failed('tts', 'ConnectionError')
        self.assertTrue(mf.use_backup('tts'))
        self.assertTrue(any('平时用的语音合成' in s and '内置声音' in s for s in self.lines.said), self.lines.said)
        self.assertFalse(any('Mac' in s for s in self.lines.said))
        mf.note_ok('tts')
        self.assertFalse(mf.use_backup('tts'))


class Turn:
    """What the voice code needs to know about a conversation."""
    def __init__(self, sid='s1'):
        self.sentence_id = sid
        self.client_abort = False
        self.stop_event = threading.Event()
        self.sample_rate, self.audio_format = 24000, 'opus'


def failover_stub(**kw):
    seen = []
    m = types.SimpleNamespace(
        seen=seen, failing=False, spare=None, mac=None,
        primary_is_cloud=lambda k: None, register_primary=lambda k, u: None,
        use_backup=lambda k: m.failing, has_backup=lambda k: m.spare is not None,
        mark_failed=lambda k, why='': seen.append(('failed', why)), note_ok=lambda k: seen.append(('ok',)),
        backup_tts_pcm_sync=lambda text, sr: (seen.append(('spare', text)), m.spare)[1],
        backup_cfg=lambda k: None, builtin_voice_cfg=lambda: {'type': 'edge'} if m.spare is not None else None,
        tts_rate=lambda sr: sr)
    m.__dict__.update(kw)
    return m


class SentenceBySentence(unittest.TestCase):
    """core/providers/tts/base.py: every voice that makes one file per sentence (OpenAI-compatible, built-in)."""

    def provider(self, mf, synth):
        ns = dict(time=time, logger=Lines(), TAG='t', SentenceType=types.SimpleNamespace(FIRST='FIRST', LAST='LAST'),
                  tts_phrase_cache=types.SimpleNamespace(key=lambda *_a: 'k', get=lambda k: self.cached),
                  MarkdownCleaner=types.SimpleNamespace(clean_markdown=lambda t: t),
                  pcm_to_data_stream=lambda pcm, callback=None, **_k: callback(b'opus'))
        self.cached = None
        names = ('_is_stopped', '_voice_lost', '_show_text_only', '_backup_pcm', '_pcm_or_backup', 'to_tts_stream')
        P = type('P', (), {n: one(BASE_PY, n, 'TTSProviderBase', Callable=None, Optional=None, **ns) for n in names})
        P.SYNTH_TRIES, P.SYNTH_BUDGET = 3, 15.0
        p = P()
        p.conn, p.tts_audio_queue, p.current_sentence_id = Turn(), queue.Queue(), 's1'
        p.delete_audio_file, p.audio_file_type, p.opus_encoder = True, 'mp3', None
        p._correct_words_pattern, p._has_speakable_text = None, lambda t: True
        p._synthesize_pcm = lambda text, sr: synth(text)
        return p

    @staticmethod
    def queued(p):
        out = []
        while not p.tts_audio_queue.empty():
            out.append(p.tts_audio_queue.get())
        return out

    def run_one(self, p, mf, text='你好呀'):
        got = []
        with hub_stubs(mac_failover=mf), mock.patch('time.sleep', lambda _s: None):
            p.to_tts_stream(text, got.append)
        return got

    def test_the_normal_voice_is_left_alone(self):
        mf = failover_stub(spare=b'\2\0')
        p = self.provider(mf, lambda t: b'\1\0' * 100)
        self.assertEqual(self.run_one(p, mf), [b'opus'])
        self.assertEqual([q[2] for q in self.queued(p)], ['你好呀'])
        self.assertEqual(mf.seen, [('ok',)])

    def test_a_voice_out_of_reach_is_replaced_at_once(self):
        mf, tried = failover_stub(spare=b'\2\0' * 100), []

        def synth(text):
            tried.append(text)
            raise ConnectionError('refused')
        p = self.provider(mf, synth)
        self.assertEqual(self.run_one(p, mf), [b'opus'])
        self.assertEqual((len(tried), mf.seen), (3, [('failed', 'ConnectionError'), ('spare', '你好呀')]))
        self.assertIsNone(getattr(p.conn, 'voice_failed_sid', None), 'it was read out: nothing to tell the screen')
        mf.failing, tried[:], mf.seen[:] = True, [], []       # the next sentence does not wait for it again
        self.assertEqual(self.run_one(p, mf, '第二句'), [b'opus'])
        self.assertEqual((tried, mf.seen), ([], [('spare', '第二句')]))
        self.cached = b'\3\0' * 100                            # a phrase kept from before is in the normal voice
        self.run_one(p, mf, '我在')
        self.assertEqual(mf.seen, [('spare', '第二句')])

    def test_no_voice_at_all_still_shows_the_words(self):
        mf = failover_stub()
        p = self.provider(mf, lambda t: None)
        self.assertEqual(self.run_one(p, mf), [])
        self.assertEqual(self.queued(p), [('FIRST', [], '你好呀', 's1')])
        self.assertEqual((p.conn.voice_failed_sid, p.conn.voice_failed_slowly), ('s1', False))

    def test_a_long_wait_happens_once_per_answer(self):
        mf, tried, clock = failover_stub(), [], [100.0]

        def synth(text):
            tried.append(text)
            clock[0] += 10.0
            raise TimeoutError()
        p = self.provider(mf, synth)
        with mock.patch('time.monotonic', lambda: clock[0]):
            self.run_one(p, mf, '第一句')
            self.assertEqual(len(tried), 2, 'gives up after 15 seconds, not after a fixed number of long waits')
            self.run_one(p, mf, '第二句')
            self.run_one(p, mf, '第三句')
            self.assertEqual(len(tried), 2)
            self.assertEqual([q[2] for q in self.queued(p)], ['第一句', '第二句', '第三句'])
            p.conn.sentence_id = p.current_sentence_id = 's2'      # the next question: asked again
            self.run_one(p, mf, '新的一轮')
        self.assertGreater(len(tried), 2)

    def test_an_interrupted_answer_stays_quiet(self):
        mf = failover_stub()
        p = self.provider(mf, lambda t: None)
        p.conn.sentence_id = 's2'
        self.run_one(p, mf)
        self.assertEqual(self.queued(p), [])
        self.assertIsNone(getattr(p.conn, 'voice_failed_sid', None))


class ClonedVoice(unittest.IsolatedAsyncioTestCase):
    """core/providers/tts/index_stream.py: the voice that streams from the Mac."""

    class ClientConnectionError(Exception):
        pass

    def provider(self, mf, open_stream):
        self.log, self.opened = Lines(), []
        aio = types.SimpleNamespace(ClientTimeout=lambda **_k: None, ClientConnectionError=self.ClientConnectionError,
                                    ClientPayloadError=type('ClientPayloadError', (Exception,), {}))
        ns = dict(time=time, asyncio=asyncio, aiohttp=aio, logger=self.log, TAG='t',
                  SentenceType=types.SimpleNamespace(FIRST='FIRST', LAST='LAST'), opus_encoder_utils=None)
        base = {n: one(BASE_PY, n, 'TTSProviderBase', **ns) for n in ('_is_stopped', '_voice_lost', '_show_text_only')}
        own = {n: one(INDEX_PY, n, 'TTSProvider', **ns) for n in ('text_to_speak', '_speak_builtin', '_speak_backup')}

        class Enc:
            sample_rate, channels, frame_size_ms, buffer = 24000, 1, 60, b''

            def reset_state(self): pass

            def encode_pcm_to_opus_stream(self, frame, end_of_stream=False, callback=None):
                if frame:
                    callback(b'opus')

        class Session:
            def post(_s, url, json=None, timeout=None):
                self.opened.append(json['text'])
                return open_stream()

        async def session(_s):
            return Session()
        p = type('P', (), {**base, **own, '_thread_session': session})()
        p.conn, p.tts_audio_queue, p.current_sentence_id = Turn(), queue.Queue(), 's1'
        p.pcm_buffer = bytearray()
        p.opus_encoder, p.voice, p.api_url, p.tts_timeout = Enc(), 'v', 'http://192.0.2.1:9/tts', 15.0
        p._has_speakable_text, p._take_preview = lambda t: True, lambda *_a: None
        p.handle_opus = lambda b: p.tts_audio_queue.put(('MIDDLE', b, None, 's1'))
        p._process_before_stop_play_files = lambda: p.tts_audio_queue.put(('LAST', [], None, 's1'))

        async def builtin(text, sr):
            mf.seen.append(('builtin', text))
            return mf.spare or b''
        mf.builtin_tts_pcm = builtin
        return p

    def refused(self):
        outer = self

        class Ctx:
            async def __aenter__(_s): raise outer.ClientConnectionError('refused')

            async def __aexit__(_s, *a): return False
        return Ctx()

    async def say(self, p, mf, text, last):
        cache = types.SimpleNamespace(key=lambda *_a: None, get=lambda k: None, put=lambda *_a: None)
        real = asyncio.sleep
        with hub_stubs(mac_failover=mf, tts_phrase_cache=cache), mock.patch('asyncio.sleep', lambda _s: real(0)):
            return await p.text_to_speak(text, last)

    async def test_without_doubao_the_built_in_voice_speaks(self):
        mf = failover_stub(spare=b'\2\0' * 2000)
        p = self.provider(mf, self.refused)
        self.assertTrue(await self.say(p, mf, '你好', True))
        q = SentenceBySentence.queued(p)
        self.assertEqual((q[0][0], q[0][2], q[-1][0]), ('FIRST', '你好', 'LAST'))
        self.assertGreater(sum(1 for x in q if x[0] == 'MIDDLE'), 0)
        self.assertEqual(self.opened, ['你好'], 'a refused connection is not tried twice when a spare voice is there')
        self.assertIsNone(getattr(p.conn, 'voice_failed_sid', None))
        self.assertTrue(any('内置声音完成' in s for s in self.log.said))

    async def test_no_voice_at_all_still_shows_the_words_before_the_end(self):
        mf = failover_stub()
        p = self.provider(mf, self.refused)
        self.assertFalse(await self.say(p, mf, '第一句', False))
        self.assertFalse(await self.say(p, mf, '第二句', True))
        self.assertEqual(SentenceBySentence.queued(p), [
            ('FIRST', [], '第一句', 's1'), ('FIRST', [], '第二句', 's1'), ('LAST', [], None, 's1')])
        self.assertEqual(self.opened, ['第一句', '第一句', '第二句'], 'known to be down: the rest is asked for once')
        self.assertEqual(p.conn.voice_failed_sid, 's1')

    async def test_a_voice_lost_half_way(self):
        outer = self

        class Body:
            status, headers = 200, {}

            class content:
                @staticmethod
                async def iter_any():
                    yield b'\1\0' * 3000
                    raise outer.ClientConnectionError('reset')
                iter_chunked = staticmethod(lambda n: Body.content.iter_any())

        class Ctx:
            async def __aenter__(_s): return Body

            async def __aexit__(_s, *a): return False
        mf = failover_stub()
        p = self.provider(mf, Ctx)
        p._resample_s16le_mono = lambda b, *_a: b
        await self.say(p, mf, '说到一半', True)
        q = SentenceBySentence.queued(p)
        self.assertEqual([x[2] for x in q if x[0] == 'FIRST'], ['说到一半'], 'the words are not shown twice')
        self.assertEqual((q[-1][0], p.conn.voice_failed_sid), ('LAST', 's1'))


class TellTheScreen(unittest.IsolatedAsyncioTestCase):
    def outcome(self, conn, sid='s1'):
        return one(HUB / 'core/handle/sendAudioHandle.py', '_voice_outcome')(conn, sid)

    def test_nothing_heard_or_only_a_part(self):
        c = Turn()
        self.assertIsNone(self.outcome(c), 'everything was read out')
        c.voice_failed_sid = 's1'
        self.assertEqual(self.outcome(c), 'failed')
        self.assertIsNone(self.outcome(c), 'said once')
        for flow, left in (({'sentence_id': 's1', 'packet_count': 7}, ()), ({'sentence_id': 's1', 'packet_count': 0}, (1,))):
            c.voice_failed_sid, c.audio_flow_control = 's1', flow
            c.audio_rate_controller = types.SimpleNamespace(queue=list(left))
            self.assertEqual(self.outcome(c), 'partial')
        c.voice_failed_sid, c.audio_flow_control = 's1', {'sentence_id': 's0', 'packet_count': 7}
        self.assertEqual(self.outcome(c), 'failed', 'the packets belong to an earlier answer')
        c.voice_failed_sid = 's1'
        self.assertIsNone(self.outcome(c, 's2'), 'the next answer has its own voice')

    def screen(self, route=True):
        said, log = [], Lines()
        me = types.SimpleNamespace(events=types.SimpleNamespace(publish=lambda k, v: said.append((k, v))),
                                   bot_msg={'id': 7, 'role': 'bot', 'text': '答案', 'entry': 'M'})
        ns = dict(log=types.SimpleNamespace(warning=lambda *_a: None), has_default_route=lambda: route)
        for n in ('publish_message', '_answer_not_read_out'):
            setattr(me, n, types.MethodType(one(APP_PY, n, 'Client', **ns), me))
        return me, said

    def test_what_the_page_says(self):
        for args, route, want in (((False, False), True, '先看文字'), ((True, False), True, '后面的先看文字'),
                                  ((False, True), True, 'Muse 页面'), ((False, False), False, '网络断了')):
            me, said = self.screen(route)
            if args[1]:
                me.bot_msg = None                     # Muse answers are kept on its own page
            me._answer_not_read_out(*args)
            toast = [v for k, v in said if k == 'toast']
            self.assertEqual(len(toast), 1)
            self.assertIn(want, toast[0]['text'])
            self.assertEqual([v['unspoken'] for k, v in said if k == 'message'], [] if args[1] else [True])


class NewestModelWins(unittest.TestCase):
    """core/agent/llm_router.py: the screen's own choice and the default model."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix='ts-r141-')
        self.addCleanup(self.td.cleanup)
        self.store = by_path(HUB / 'core/agent/session_store.py', 'ts_r141_store').SessionStore(
            Path(self.td.name) / 'agent_sessions.json', 'last_model')
        ns = dict(store=lambda: self.store, _device_key=lambda c: 'dev1', default_name=lambda c: self.default, logger=Lines(), TAG='t',
                  Optional=None)
        self.choice_in = ns['choice_in'] = one(ROUTER_PY, 'choice_in', **ns)
        self.save = ns['save_choice'] = one(ROUTER_PY, 'save_choice', **ns)
        self.recall = one(ROUTER_PY, '_recall', **ns)
        self.default = 'GeminiAPI'

    def test_chosen_on_the_screen_and_kept(self):
        self.save('dev1', 'OpenAILLM', self.default)
        self.assertEqual(self.recall(None), 'OpenAILLM')
        self.assertEqual(self.recall(None), 'OpenAILLM', 'after every reconnect')

    def test_a_new_default_ends_it(self):
        self.save('dev1', 'GeminiAPI', self.default)
        self.default = 'DoubaoLLM'                    # in the admin, in the file by hand, or from a backup
        self.assertIsNone(self.recall(None))
        self.assertIsNone(self.store.get('dev1'), 'and it does not come back when the default returns')

    def test_records_written_before_this_version(self):
        self.store.put('dev1', {'model': 'GeminiAPI'})
        self.default = 'DoubaoLLM'
        self.assertEqual(self.recall(None), 'GeminiAPI', 'nobody knows what came first: as before')
        self.assertEqual(self.store.get('dev1')['default'], 'DoubaoLLM', 'known from now on')
        self.default = 'DeepSeekLLM'
        self.assertIsNone(self.recall(None))

    def test_the_admin_shows_the_same(self):
        pick = one(ADMIN_PY, '_screen_model_choice', next(
            n.name for n in ast.parse(ADMIN_PY.read_text('utf-8')).body
            if isinstance(n, ast.ClassDef) and any(getattr(f, 'name', '') == '_screen_model_choice' for f in n.body)))
        m = {'dev1': {'model': 'GeminiAPI', 'default': 'GeminiAPI', 'last_active': 5},
             'dev2': {'model': 'OpenAILLM', 'default': 'DoubaoLLM', 'last_active': 3}, 'dev3': {'model': 'X', 'last_active': 1}}
        self.assertEqual(pick(m, 'dev1', 'DoubaoLLM'), '')
        self.assertEqual(pick(m, 'dev1', 'GeminiAPI'), 'GeminiAPI')
        self.assertEqual(pick(m, 'dev2', 'DoubaoLLM'), 'OpenAILLM')
        self.assertEqual(pick(m, 'dev3', 'DoubaoLLM'), 'X')
        self.assertEqual(pick(m, 'another', 'DoubaoLLM'), '', "somebody else's choice is not this screen's")
        self.assertEqual(pick(m, '', 'DoubaoLLM'), 'OpenAILLM')


HUB_SCRIPT = r'''
import asyncio, io, json, math, os, struct, sys, time, wave
sys.path.insert(0, os.environ["HUB_DIR"])
from core.connection import ConnectionHandler
from core.agent import llm_router
from core.providers.tts import edge
from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO
from core.utils import mac_failover as mf, tts as tts_utils, tts_phrase_cache

class WS:
    def __init__(self): self.sent, self.packets = [], 0
    async def send(self, raw):
        if isinstance(raw, (bytes, bytearray)): self.packets += 1
        else: self.sent.append(json.loads(raw))
    async def close(self, *a, **k): pass

def spoken():
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
        w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(i / 9))) for i in range(24000 // 2)))
    return out.getvalue()

WAV = spoken()
plan = {"fail_after": 0, "asked": 0}
async def built_in(self, text, output_file):
    plan["asked"] += 1
    if plan["asked"] > plan["fail_after"]: raise OSError("no route to host")
    return WAV
edge.TTSProvider.text_to_speak = built_in

VOICES = {"IndexStreamTTS": {"type": "index_stream", "api_url": "http://127.0.0.1:9/tts", "audio_format": "pcm", "voice": "v", "output_dir": "tmp/"},
          "OpenAITTS": {"type": "openai", "api_url": "http://127.0.0.1:9/v1/audio/speech", "api_key": "sk-test-valid-key", "model": "m", "voice": "v",
                        "output_dir": "tmp/", "format": "wav"},
          "EdgeTTS": {"type": "edge", "voice": "zh-CN-XiaoxiaoNeural", "output_dir": "tmp/"}}

async def answer(name, fail_after, sentences):
    with open(mf.CONFIG_PATH, "w") as f: json.dump({"selected_module": {"TTS": name}, "TTS": VOICES}, f)
    mf._cfg_cache["sig"] = None; mf._builtin.update(fail_until=0.0, cfg=None, voice=None)
    for st in mf._state.values(): st.update(probe_fail=0, probe_down=False, fail_until=0.0, using=False)
    tts_phrase_cache.clear(); plan.update(fail_after=fail_after, asked=0)
    c = ConnectionHandler({"exit_commands": [], "xiaozhi": {}, "delete_audio": True, "selected_module": {"TTS": name}, "TTS": VOICES,
                           "prompt": "x", "server": {}, "plugins": {}}, None, None, None, None, None)
    c.websocket, c.need_bind, c.loop, c.sentence_id = WS(), False, asyncio.get_running_loop(), "turn-1"
    c.tts = tts_utils.create_instance(VOICES[name]["type"], dict(VOICES[name]), True)
    await c.tts.open_audio_channels(c)
    put = c.tts.tts_text_queue.put
    put(TTSMessageDTO("turn-1", SentenceType.FIRST, ContentType.ACTION))
    for s in sentences: put(TTSMessageDTO("turn-1", SentenceType.MIDDLE, ContentType.TEXT, s))
    put(TTSMessageDTO("turn-1", SentenceType.LAST, ContentType.ACTION))
    t0 = time.monotonic()
    while not any(m.get("state") == "stop" for m in c.websocket.sent):
        assert time.monotonic() - t0 < 20, (name, fail_after, c.websocket.sent)
        await asyncio.sleep(0.05)
    took = time.monotonic() - t0
    c.stop_event.set(); await c.tts.close()
    said = "".join(m.get("text") or "" for m in c.websocket.sent if m.get("state") == "sentence_start")
    stop = [m for m in c.websocket.sent if m.get("state") == "stop"]
    print(name, fail_after, c.websocket.packets, "packets", said, stop[0].get("voice"), "%.1f s" % took, flush=True)
    return c.websocket.packets, said, [m.get("voice") for m in stop], took

LINES = ["第一句话在这里。", "第二句话在这里。", "第三句话在这里。"]

async def main():
    for name in ("IndexStreamTTS", "OpenAITTS"):
        packets, said, voice, _ = await answer(name, 99, LINES)               # refused, the built-in voice reads it
        assert packets > 15 and voice == [None] and all(x[:-1] in said for x in LINES), (name, packets, said, voice)
    for name in VOICES:
        packets, said, voice, took = await answer(name, 0, LINES)             # nobody can read it
        assert packets == 0 and voice == ["failed"] and all(x[:-1] in said for x in LINES) and took < 8, (name, packets, said, voice, took)
    packets, said, voice, _ = await answer("EdgeTTS", 1, LINES)               # lost after the first sentence
    assert packets > 0 and voice == ["partial"] and all(x[:-1] in said for x in LINES), (packets, said, voice)
    assert mf.builtin_voice_cfg() is None

asyncio.run(main())
print("HUB OK", flush=True)
os._exit(0)
'''


@unittest.skipUnless(os.access(HUB_PY, os.X_OK) and (HUB / 'data' / '.config.yaml').is_file(),
                     'the hub and its libraries are on the device')
class RealHubModules(unittest.TestCase):
    def test_with_the_real_modules(self):
        with tempfile.TemporaryDirectory(prefix='ts-r141-hub-') as td:
            for d in ('data', 'tmp'):
                os.mkdir(os.path.join(td, d), 0o700)
            r = subprocess.run([HUB_PY, '-B', '-c', HUB_SCRIPT], cwd=td, capture_output=True, text=True, timeout=150,
                               env={**os.environ, 'HUB_DIR': str(HUB), 'PYTHONDONTWRITEBYTECODE': '1', 'THINKSMART_FAILOVER_PROBE': '0',
                                    'THINKSMART_FAILOVER_CONFIG': os.path.join(td, 'c.yaml'), 'THINKSMART_FAILOVER_STATUS': os.path.join(td, 'st.json')})
        self.assertIn('HUB OK', r.stdout, (r.stdout + r.stderr)[-3000:])


class MuseCallLength(unittest.IsolatedAsyncioTestCase):
    """PR 37: the ten minutes were our own limit, and nothing told the family why the voice was gone."""

    def test_an_hour_everywhere(self):
        ctl = (SYS_SBIN / 'thinksmart-muse-ctl').read_text('utf-8')
        worker = (SYS_SBIN / 'thinksmart-muse-voice').read_text('utf-8')
        self.assertEqual(re.findall(r'^VOICE_MAX_S = (\d+)$', ctl, re.M), ['3600'])
        self.assertIn('"--overall-timeout",\n            str(VOICE_MAX_S),', ctl)
        self.assertIn('f"--property=RuntimeMaxSec={VOICE_MAX_S + 120}"', ctl)        # the unit outlives the call, never the other way round
        self.assertIn('"--overall-timeout", type=float, default=3600.0', worker)
        self.assertIn('"--idle-timeout", type=float, default=75.0', worker)          # a call nobody hung up ends by itself

    async def ended(self, reason, minutes=60, error=''):
        mv = client_module('muse_voice')
        said, tones = [], []
        client = types.SimpleNamespace(events=types.SimpleNamespace(publish=lambda kind, d: said.append((kind, d))), play=tones.append)
        m = mv.MuseVoiceManager(client, sock_path='/tmp/none.sock', ctl_sock='/tmp/none-ctl.sock', allow_self_uid=True)
        m._set_client_state = lambda *a, **k: None
        m._state, m._call_gen = 'listening', 7
        m._connected_at = time.time() - minutes * 60 if minutes else 0
        await m._abort_from_worker(7, reason=reason, error=error)
        return [d['text'] for kind, d in said if kind == 'toast'], tones

    async def test_it_says_why(self):
        text, tones = await self.ended('overall_timeout')
        self.assertEqual((text, tones), (['通话满 60 分钟，已自动挂断。想接着聊，再打一次'], ['bye']))
        for reason, part in (('idle_timeout', '没人说话'), ('no_speech', '没人说话'), ('remote_end', 'Muse 那边'), ('transport_closed', '断开')):
            text, tones = await self.ended(reason, 3)
            self.assertEqual((len(text), tones), (1, ['bye']), reason)
            self.assertIn(part, text[0])

    async def test_it_stays_quiet_when_there_is_nothing_to_explain(self):
        for reason, minutes, error in (('ended', 3, ''), ('user', 3, ''), ('idle_timeout', 0, ''), ('overall_timeout', 3, '另有一条报错')):
            self.assertEqual(await self.ended(reason, minutes, error), ([], []), (reason, minutes, error))


class MacMirror(unittest.TestCase):
    """PR 38: a Mac makes itself a square display out of 1280x1280, so every edge is black on a 1280x800 panel."""

    def setUp(self):
        self.ap = script(SYS_BIN / 'thinksmart-airplay.py', 'ts_r141_airplay')
        td = tempfile.TemporaryDirectory(prefix='ts-r141-')
        self.addCleanup(td.cleanup)
        self.td = Path(td.name)
        self.ap.AIRPLAY_STATE_PATH = self.td / 'state' / 'thinksmart-airplay.json'
        self.ap.CLIENT_CFG_PATH = str(self.td / 'config.json')
        self.ap.MIRROR_FLAG_PATH, self.ap.INTERCOM_FLAG_PATH = self.td / 'mirror', self.td / 'call'
        self.ap._yield_flag_path = lambda: self.td / 'yield'
        self.ap.get_deterministic_mac = lambda: '02:00:00:00:00:01'
        self.ap.get_airplay_name = lambda: 'ThinkSmart'
        self.ap.log = lambda *_a, **_k: None

    @staticmethod
    def hello(name, model):
        return f'connection request from {name} ({model}) with deviceID = 02:00:00:00:00:02'

    def test_which_device_it_is(self):
        for model in ('MacBookPro18,3', 'MacBookAir10,1', 'Mac16,13', 'iMac21,1', 'Macmini9,1', 'VirtualMac2,1'):
            self.assertIs(self.ap.sender_is_mac(self.hello('书房的电脑', model)), True, model)
        for model in ('iPhone17,1', 'iPad14,5', 'iPod9,1'):
            self.assertIs(self.ap.sender_is_mac(self.hello('Mac 粉的手机 (Mac16,1)', model)), False, model)      # only the last bracket counts
        for line in (self.hello('电视', 'AppleTV14,1'), 'raop_rtp_mirror starting mirroring', ''):
            self.assertIsNone(self.ap.sender_is_mac(line), line)

    def test_what_is_remembered(self):
        self.ap._save_state(mac=True)
        self.assertTrue(self.ap.remember_h265())
        self.ap._save_state(mac=False)
        st = json.loads(self.ap.AIRPLAY_STATE_PATH.read_text())
        self.assertEqual((st['mac'], st['h265']), (False, True))
        self.assertIs(self.ap.h265_mode(), True)
        self.ap.AIRPLAY_STATE_PATH.write_text('[]')
        self.assertIs(self.ap.h265_mode(), False)

    def sizes(self, *runs):
        """main() with a pretend uxplay; every run is the lines it prints. Returns the size each start asked for."""
        ap, sizes, cut_off, asked, runs = self.ap, [], [], [], list(runs)

        class Over(BaseException):
            pass

        class Proc:
            pid = 4242

            def __init__(self, cmd, **_k):
                if not runs:
                    raise Over()
                sizes.append(cmd[cmd.index('-s') + 1])
                self.stdout = (x + '\n' for x in runs.pop(0))

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        quiet = ('set_audio_active', 'set_webkit_paused', 'request_hardware_turbo', 'flush_hardware_turbo', 'set_screen_hold', 'wait_for_wayland',
                 'apply_system_tuning', 'start_wayland_watchdog', 'ensure_discovery', 'boost_process_priority', 'pause_conflicting_media',
                 '_acquire_stdout_owner', '_release_stdout_owner')
        with contextlib.ExitStack() as st:
            for n in quiet:
                st.enter_context(mock.patch.object(ap, n, lambda *_a, **_k: None))
            st.enter_context(mock.patch.object(ap, 'wayland_inode', lambda: 1))
            st.enter_context(mock.patch.object(ap, 'uxplay_supported_options', lambda _b: None))
            st.enter_context(mock.patch.object(ap, 'stop_proc', lambda _p: cut_off.append(len(sizes))))
            st.enter_context(mock.patch.object(ap, 'ask_to_connect_again', lambda: asked.append(len(sizes))))
            st.enter_context(mock.patch.object(ap.signal, 'signal'))
            st.enter_context(mock.patch.object(ap.subprocess, 'Popen', Proc))
            st.enter_context(contextlib.redirect_stdout(st.enter_context(open(os.devnull, 'w'))))
            with contextlib.suppress(Over):
                ap.main()
        return sizes, asked

    def test_a_mac_connects_twice_once(self):
        ap, start, stop = self.ap, 'raop_rtp_mirror starting mirroring', 'Open connections: 0'
        mac, phone = self.hello('电脑', 'Mac16,13'), self.hello('手机', 'iPhone17,1')
        big, wide = ap.PHONE_SIZE, ap.MAC_SIZE
        self.assertEqual((big, wide), ('1280x1280@60', '1280x800@60'))
        #                       cut off    now it fits         and next time at once
        self.assertEqual(self.sizes([mac, start], [mac, start, stop], [mac, start, stop]), ([big, wide, wide], [1]))
        self.assertIs(ap._read_state()['mac'], True)
        # a phone is never interrupted: it plays at the Mac's size once, then everything is as before
        self.assertEqual(self.sizes([phone, start, stop], [phone, start, stop]), ([wide, big], []))
        self.assertIs(ap._read_state()['mac'], False)

    def test_music_from_a_mac_is_not_interrupted(self):
        mac = self.hello('电脑', 'Mac16,13')
        self.assertEqual(self.sizes([mac, 'raop_rtp starting audio', 'Open connections: 0'], [mac]), ([self.ap.PHONE_SIZE] * 2, []))
        self.assertFalse(self.ap.AIRPLAY_STATE_PATH.exists())

    def test_the_screen_asks_to_connect_again(self):
        web_py = (CLIENT / 'thinksmart_client' / 'web.py').read_text('utf-8')
        block = web_py[web_py.index('async def airplay_post'):][:2500]
        self.assertIn("body.get('reconnect') is True", block)
        self.assertIn('请在 Mac 上再选一次这块屏幕', block)


class WifiList(unittest.TestCase):
    """Advice 34: only one network in the list, and nothing said that the search had failed."""
    LINES = ('*:家里:70:WPA2:2412 MHz', ' :家里:82:WPA2:5180 MHz', ' :楼上:40:WPA2:5955 MHz', ' :咖啡:33::2462 MHz', ' :旧的:20:WPA1')

    def scan(self, module, func, nmcli, *args):
        profiles = '_wifi_profiles' if hasattr(module, '_wifi_profiles') else 'wifi_profiles'
        asked = []

        def run(*a, **_k):
            asked.append(a)
            return types.SimpleNamespace(stdout='\n'.join(self.LINES), returncode=self.code)
        with mock.patch.object(module, nmcli, run), mock.patch.object(module, profiles, return_value={'楼上': 'u'}):
            return getattr(module, func)(*args), asked

    def check(self, *how):
        self.code = 0
        res, asked = self.scan(*how)
        self.assertIn('IN-USE,SSID,SIGNAL,SECURITY,FREQ', asked[0])
        self.assertEqual([(n['ssid'], n['band'], n['active'], n['saved'], n['secure']) for n in res['networks']],
                         [('家里', '2.4G/5G', True, False, True), ('楼上', '6G', False, True, True),
                          ('咖啡', '2.4G', False, False, False), ('旧的', '', False, False, True)])
        self.code = 1      # NetworkManager said no: not an empty list, a failed search
        self.assertEqual(self.scan(*how)[0], {'ok': False})

    def test_the_service(self):
        self.check(client_module('net_ctl'), 'wifi_scan_sync', '_nmcli', True)

    def test_the_kiosk_shell(self):
        src = (KIOSK / 'thinksmart-kiosk.py').read_text('utf-8')
        names = ('nmcli_fields', 'wifi_band', 'wifi_scan')
        nodes = [n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name in names]
        self.assertEqual(len(nodes), 3)
        m = types.ModuleType('ts_r141_shell')
        m.__dict__.update(subprocess=subprocess, time=time, threading=threading, _WIFI_SCAN_MEMO={'at': 0.0, 'res': None},
                          nmcli=lambda *a, **k: None, wifi_profiles=lambda: {})
        for lock in re.findall(r'with (_WIFI\w*LOCK)', src):
            setattr(m, lock, threading.RLock())
        exec(compile(ast.Module(nodes, []), 'kiosk', 'exec'), m.__dict__)
        self.check(m, 'wifi_scan', 'nmcli', {}, None)

    def test_the_service_may_search(self):
        f = DEV / 'configs/etc/polkit-1/rules.d/50-thinksmart-wifi-scan.rules'
        if not f.is_file():
            self.skipTest('the rule itself is checked in the repository')
        s = f.read_text('utf-8')
        code = re.sub(r'//[^\n]*', '', s)
        self.assertEqual(re.findall(r'org\.freedesktop[\w.-]+', code), ['org.freedesktop.NetworkManager.wifi.scan'])      # searching, nothing else
        for who, action, want in (('ubuntu', 'org.freedesktop.NetworkManager.wifi.scan', 'YES'), ('nobody', 'org.freedesktop.NetworkManager.wifi.scan', None),
                                  ('ubuntu', 'org.freedesktop.NetworkManager.settings.modify.system', None)):
            got = in_node('let f; const polkit = { Result: { YES: "YES" }, addRule: g => { f = g; } };' + s
                          + f'; console.log(JSON.stringify(f({{ id: "{action}" }}, {{ user: "{who}" }}) ?? null));')
            self.assertEqual(got, want, (who, action))

    def test_the_list_on_the_screen(self):
        js = (CLIENT / 'web/v2/app.js').read_text('utf-8')
        block = js[js.index('function renderNets'):]
        block = block[:block.index('\nfunction ', 10)]
        self.assertIn('正在搜索附近的网络', block)
        self.assertIn('class="band"', js)
        first = (installed('kiosk/web', '/usr/local/share/thinksmart-kiosk') / 'welcome.html').read_text('utf-8')
        self.assertIn('class="band"', first)
        self.assertIn('repeat(2, minmax(0, 1fr))', first[first.index('\n.nets {'):first.index('\n.net {')])     # a long name squeezes no neighbour


class WhoLitTheScreen(unittest.TestCase):
    """Advice 34: the screen lights up at night and nobody knows why."""

    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix='ts-r141-')
        self.addCleanup(td.cleanup)
        self.td = Path(td.name)
        if str(KIOSK) not in sys.path:
            sys.path.insert(0, str(KIOSK))
        self.m = script(KIOSK / 'idle-blanker.py', 'ts_r141_blanker')
        self.addCleanup(setattr, self.m.logger, 'disabled', self.m.logger.disabled)
        self.m.logger.disabled = True
        names = {'HINT_PATH': 'thinksmart-screen.json', 'PHASE_SOCKET': 'phase.sock', 'MIRROR_FLAG_PATH': 'mirror', 'INTERCOM_FLAG_PATH': 'call',
                 'USER_BRIGHTNESS_PATH': 'ub', 'LEGACY_USER_BRIGHTNESS_PATH': 'ub0', 'NIGHT_VIEW_PATH': 'night', 'SUNRISE_PATH': 'sunrise.json',
                 'ALS_RESULT': 'als.json', 'MODE_PATH': 'display.json', 'PROC_ROOT': 'proc', 'INPUT_DEVICES_PATH': 'inputs'}
        self.m.RUNTIME_DIR = self.td
        for k, v in names.items():
            setattr(self.m, k, self.td / v)
        (self.td / 'proc').mkdir()
        (self.td / 'ub').write_text('3000\n')
        self.seq = 0
        self.hint()

    def hint(self, wake=False, **k):
        """What the voice client writes; two minutes until the screen goes dark."""
        self.seq += bool(wake) or not self.seq
        p = self.m.HINT_PATH
        p.write_text(json.dumps({'hold': False, 'dim': False, 'seq': self.seq, 'brightness': 80, 'idle': 120, 'saver_after': 0, **k}))
        os.utime(p, ns=(time.time_ns() + self.seq * 1000, time.time_ns() + self.seq * 1000 + int(1e6 * len(k))))

    def run_for(self, *steps, saver=False):
        """steps: (second, what happens): None, 'touch', 'key', the word a program sent, or something to do."""
        m, at, bl, todo = self.m, [0.0], [3000], list(steps)
        noon = time.mktime((2026, 12, 26, 14, 0, 5, 0, 0, -1))
        preview = types.SimpleNamespace(by='', channel=None, current=lambda: None)

        class Over(BaseException):
            pass

        def drain(_fds, _wait, preview=None):
            if not todo:
                raise Over()
            at[0], what = todo.pop(0)
            drain.touch_event = what == 'touch'
            drain.dev_event = what in ('touch', 'key')
            drain.non_touch_event = isinstance(what, str) and what != 'touch'
            drain.fs_event = callable(what)
            if callable(what):
                what()
                return False
            if isinstance(what, str) and not drain.dev_event:
                preview.by = what
            return what is not None

        with contextlib.ExitStack() as st:
            for where, name, new in ((m, 'open_input_devices', lambda *a, **k: []), (m, 'drain', drain), (m, 'get_brightness', lambda: bl[0]),
                                     (m, 'set_brightness', lambda v: (bl.__setitem__(0, v), True)[1]), (m, 'read_als', lambda *a: None),
                                     (m, 'set_blank_render_paused', lambda *a, **k: None), (m.signal, 'signal', lambda *a: None),
                                     (m.time, 'monotonic', lambda: 1000.0 + at[0]), (m.time, 'time', lambda: noon + at[0])):
                st.enter_context(mock.patch.object(where, name, new))
            with contextlib.suppress(Over):
                m._run(preview)
        return [(d['s'], d['by']) for d in map(json.loads, (self.td / 'screen-log.jsonl').read_text().splitlines())]

    def test_every_time_it_lights_up(self):
        got = self.run_for((1, None), (122, None), (200, 'near'), (330, None), (400, 'touch'), (530, None), (600, 'key'), (730, None),
                           (800, 'message'), (930, None), (1000, lambda: self.hint(True, why='alarm')), (1130, None),
                           (1200, (self.td / 'mirror').touch), (1201, None))
        self.assertEqual(got, [('on', 'start'), ('off', 'idle'), ('on', 'near'), ('off', 'idle'), ('on', 'touch'), ('off', 'idle'), ('on', 'key'),
                               ('off', 'idle'), ('on', 'message'), ('off', 'idle'), ('on', 'alarm'), ('off', 'idle'), ('on', 'airplay')])

    def test_a_page_that_keeps_it_lit(self):
        self.hint(ui_hold=True, ui_why='photo')
        got = self.run_for((1, None), (100, None), (125, None), (300, None), (3000, None), (3100, 'touch'), (3150, None), (3225, None),
                           (3230, lambda: self.hint()), (3360, None))
        self.assertEqual(got, [('on', 'start'), ('kept', 'photo'), ('kept', 'photo'), ('off', 'idle')])      # once per quiet stretch

    def test_a_conversation(self):
        got = self.run_for((1, None), (122, None), (200, lambda: self.hint(True, hold=True, why='talk')), (260, None), (330, None), (400, None),
                           (410, lambda: self.hint(True, why='talk')), (540, None))
        self.assertEqual(got, [('on', 'start'), ('off', 'idle'), ('on', 'talk'), ('kept', 'talk'), ('off', 'idle')])

    def test_through_the_screensaver(self):
        self.hint(saver_after=60, saver_night_skip=False, saver_style='flip')
        got = self.run_for((1, None), (62, None), (90, 'near'), (152, None), (290, None))
        self.assertEqual(got[:4], [('on', 'start'), ('saver', 'idle'), ('on', 'near'), ('saver', 'idle')])
        self.assertEqual(got[-1][0], 'off')

    def test_the_file_stays_small_and_harmless(self):
        m, log = self.m, self.td / 'screen-log.jsonl'
        for i in range(2000):
            m.note_screen('on', 'touch')
        lines = log.read_text().splitlines()
        self.assertLessEqual(log.stat().st_size, m.SCREEN_LOG_MAX + 100)
        self.assertGreater(len(lines), 400)
        self.assertTrue(all(json.loads(x)['by'] == 'touch' for x in lines))
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        log.unlink()
        log.symlink_to(self.td / 'elsewhere')
        m.note_screen('on', 'touch')
        self.assertFalse((self.td / 'elsewhere').exists())
        m.HINT_PATH = self.td / 'no-such-folder' / 'x.json'
        m.note_screen('on', 'touch')

    def test_what_a_program_may_send(self):
        dp = script(KIOSK / 'thinksmart_display.py', 'ts_r141_display')
        ch = dp.BrightnessPreview(self.td / 'd.sock').open()
        self.addCleanup(ch.close)
        for body, woke, by in (({'wake': True}, True, ''), ({'wake': True, 'by': 'near'}, True, 'near'), ({'level': 40}, True, 'slider'),
                               ({'wake': 1}, False, ''), ({'wake': True, 'level': 3}, False, ''), ({'by': 'x'}, False, ''), ([], False, '')):
            ch.by = ''
            dp.send_preview(body, self.td / 'd.sock')
            self.assertEqual((ch.receive(), ch.by), (woke, by), body)

    def test_everybody_says_who_they_are(self):
        if not IS_REPO:
            self.skipTest('reads the sources in the repository')
        nameless = []
        for f in DEV.rglob('*.py'):
            if 'tests' in f.parts or 'xiaozhi-hub' in f.parts:
                continue
            for i, line in enumerate(f.read_text('utf-8', 'replace').splitlines(), 1):
                if re.search(r'(sendto|send_\w*preview)\(.*["\']wake["\']: ?[tT]rue', line) and '"by"' not in line and "'by'" not in line:
                    nameless.append(f'{f.name}:{i}')
        self.assertEqual(nameless, [])

    def test_the_voice_client_too(self):
        dev = client_module('device')
        with mock.patch.object(dev, 'HINT_PATH', self.td / 'h.json'):
            s = dev.Screen()

            def why():
                h = json.loads((self.td / 'h.json').read_text())
                return h.get('why'), h.get('ui_why')
            s.poke('remote')
            self.assertEqual(why(), ('remote', None))
            s.alarm(True)
            self.assertEqual(why(), ('alarm', None))
            s.set_ui_hold(True, 'photo')
            self.assertEqual(why(), ('alarm', 'photo'))
            s.set_ui_hold(False)
            s.hold()
            self.assertEqual(why(), ('talk', None))

    def test_what_the_admin_shows(self):
        rows = [{'t': 100, 's': 'on', 'by': 'near'}, 'broken', {'t': 'x'}, {'t': 160, 's': 'off', 'by': 'idle'}]
        (self.td / 'screen-log.jsonl').write_text('\n'.join(r if isinstance(r, str) else json.dumps(r) for r in rows))
        get = one(ADMIN_PY, 'get_screen_log', 'Admin', asyncio=asyncio, contextlib=contextlib, json=json, MONITOR_STATE=self.td, jok=lambda **k: k)
        self.assertEqual(asyncio.run(get(None, None))['items'], [{'t': 160, 's': 'off', 'by': 'idle'}, {'t': 100, 's': 'on', 'by': 'near'}])
        (self.td / 'screen-log.jsonl').unlink()
        self.assertEqual(asyncio.run(get(None, None)), {'items': []})
        page = cut(ADMIN_PAGE, 'const LIT_BY = {', "$('devLitFold').addEventListener")
        html = in_node('const box = {}; const $ = () => box; const esc = s => s; const fmtChatTime = t => "@" + t;' + page + '''
          renderLit([{ t: 9000, s: 'on', by: 'near' }, { t: 7300, s: 'off', by: 'idle' }, { t: 5000, s: 'kept', by: 'photo' }, { t: 100, s: 'on', by: 'alarm' },
                     { t: 90, s: 'saver', by: 'idle' }, { t: 70, s: 'on', by: 'zzz' }]);
          const a = box.innerHTML; renderLit([]); console.log(JSON.stringify([a.split('<div class="lit">').slice(1), box.innerHTML]));''')
        first, second, third = html[0]
        self.assertTrue('@9000' in first and '有人走近' in first and '现在还亮着' in first, first)
        self.assertTrue('闹钟响了' in second and '亮了 2 小时，然后熄屏' in second and '因为电子相框开着' in second, second)
        self.assertTrue('没有说明' in third and '亮了 20 秒，然后进了屏保' in third, third)
        self.assertIn('还没有记录', html[1])

    def test_every_reason_has_words(self):
        known = set(re.findall(r'(\w+): \'', cut(ADMIN_PAGE, 'const LIT_BY = {', '};')))
        used = {'start', 'touch', 'key', 'slider', 'outside', 'talk'}
        if IS_REPO:
            for f in DEV.rglob('*.py'):
                if 'tests' not in f.parts and 'xiaozhi-hub' not in f.parts:
                    pat = r'poke\(|poke_home_display\(|self\.why = |"why"\] = |["\']wake["\']: ?[tT]rue, ?["\']by["\']: ' + (r'|by=|\blit\(' if f.name == 'idle-blanker.py' else '')
                    used |= set(re.findall(rf'(?:{pat})["\'](\w+)["\']', f.read_text('utf-8', 'replace')))
        self.assertLessEqual({'near', 'motion', 'timer', 'message', 'study', 'call', 'airplay', 'muse', 'remote', 'admin', 'order', 'page', 'sunrise', 'alarm'} | used, known)


class NothingForgottenKeepsItLit(unittest.TestCase):
    """The home page asks the screen to stay on; without a touch for ten minutes it lets go, unless something is really running."""

    def held(self, setup, minutes, night_at=None):
        js = cut(HOME_PAGE, 'let lastTouchAt = performance.now();', '// restart a one-shot CSS animation class')
        return in_node('''
          let now = 1000, sent = [], handlers = {}, open = '', view = 'run', timer = null, focusOn = null, call = false, lastSaverHoldSig = '', visible = true;
          const performance = { now: () => now };
          const inp = {}, document = { hidden: false, activeElement: null, addEventListener: (t, f) => { handlers[t] = f; } };
          const $ = id => id === 'tpage' ? { dataset: { view } } : id === 'museTextInp' ? inp : null;
          const tpOpen = () => open === 'timer', mpMuseOpen = () => open === 'muse', pfOpen = () => open === 'photo';
          const timerNow = () => timer && { t: { phase: timer } }, focusNow = () => focusOn, isMuseCallActive = () => call;
          let musePttActive = false, museSendBusy = false, museDictating = false, museQrOpen = false, marketFrame = null;
          let pfSettings = { night_off: false };
          const post = m => sent.push(m.saverHold);
          ''' + (f'''const RealDate = Date; globalThis.Date = class extends RealDate {{ constructor() {{ super(2026, 11, 26, {night_at}); }} }};''' if night_at else '')
          + js + setup + f'''
          syncSaverHold(); now += {minutes} * 60000; syncSaverHold();
          const last = sent[sent.length - 1]; const on = last.focus || last.muse || last.photo;
          handlers.pointerdown(); const l2 = sent[sent.length - 1];
          console.log(JSON.stringify([on, l2.focus || l2.muse || l2.photo]));''')

    def test_paused_and_forgotten(self):
        self.assertEqual(self.held("open = 'timer'; timer = 'paused';", 9), [True, True])
        self.assertEqual(self.held("open = 'timer'; timer = 'paused';", 11), [False, True])       # back as soon as somebody touches it
        self.assertEqual(self.held("open = 'timer'; timer = 'done';", 11), [False, True])
        self.assertEqual(self.held("open = 'muse'; document.activeElement = inp;", 11), [False, True])
        self.assertEqual(self.held("open = 'muse'; museQrOpen = true;", 11), [False, True])

    def test_really_running(self):
        for setup in ("open = 'timer'; timer = 'running';", "open = 'timer'; focusOn = {};", "open = 'muse'; call = true;", "open = 'photo';"):
            self.assertEqual(self.held(setup, 300), [True, True], setup)

    def test_the_photo_frame_at_night(self):
        off = "open = 'photo'; pfSettings.night_off = true;"
        for at in ('12, 0', '22, 59', '23, 0', '3, 0', '6, 29', '6, 30'):
            self.assertTrue(self.held(off, 1, at)[0], at)  # picture only, no hard hold
        overlay = OVERLAY_JS.read_text()
        self.assertNotIn('svHold.photo', re.search(r'const homeHold = (.*);', overlay)[1])
        self.assertIn('!!svHold.photo', re.search(r'const homeSoftHold = (.*)', overlay)[1])

    def test_the_setting(self):
        ph = script(SYS_BIN / 'thinksmart_photos.py', 'ts_r141_photos')
        self.assertIs(ph._normalize_settings({})['night_off'], False)
        self.assertIs(ph._normalize_settings({'night_off': True})['night_off'], True)
        with tempfile.TemporaryDirectory(prefix='ts-r141-') as td:
            self.assertIs(ph.update_settings({'night_off': True}, Path(td))['settings']['night_off'], True)
            self.assertIs(ph.update_settings({'interval': 30}, Path(td))['settings']['night_off'], True)
        page = ADMIN_PAGE.read_text('utf-8')
        self.assertNotIn('pfCfgNight', page)
        self.assertIn('devScreenOffSchedule', page)

    def test_the_page_says_which_one(self):
        s = OVERLAY_JS.read_text('utf-8')
        self.assertIn('hold ? { hold, why: svHoldWhy } : { hold }', s)
        web_py = (CLIENT / 'thinksmart_client' / 'web.py').read_text('utf-8')
        self.assertIn("client.set_screensaver_hold(raw_hold, str(body.get('why') or '')[:24])", web_py)


if __name__ == '__main__':
    unittest.main()
