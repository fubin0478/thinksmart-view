#!/opt/thinksmart/client/current/.venv/bin/python
"""2026-12-22 Claude（r106）：小智深度检查补上的漏洞。

唤醒
- 你好小智的复核不再要求识别模型正好写出「智」：整句「你好」后面紧跟「小」就算，除非后面叫的是别人、别的东西；
- 识别模型还没加载好时的备用规则，也认它最常写错的几个音。

连接
- 屏幕停止收音时告诉服务端（listen/cancel）。服务端不再以为还在听：连接会按时关，后台换了音色也能等空了重连；
- 「正在听」「正在回答」的标记没人清时，过了时限自己清；
- 聊完很久以后服务端关掉空闲连接，屏幕不再响结束音；
- 排着一分钟以上的声音也发完，不截断；
- 识别服务和备用都没连上时照实说，不再说「没听清」；
- 说「退出」就安静结束，不再弹「没收到回答」；「只喊名字不说事时，主动问好」关了以后，说出来的也不回答。

能问的事
- 「明天有什么课」「药吃了没有」「药吃过了，记一下」：self.home.schedule 和 self.home.checkin。

设置
- 「二次确认」开关管的是本机的确认（以前管的是送去服务端再听一遍，页面上看着没开、其实开着）；
- 去掉改了也没用的四项（结束时的告别语三项、没人说话多久结束）；热词对现在选的识别不起作用时照实说；
- 大屏的设置还没读到时，后台的设置页先不能改：以前空白的表单也能保存，会把没碰过的几项冲成空的。

全部用假数据，不碰麦克风、喇叭和在跑的服务。带 HUB_PY 时（设备上）再用服务端真正的模块跑一遍。
"""
from __future__ import annotations

import __future__
import ast
import asyncio
import collections
import functools
import contextlib
import datetime
import importlib.util
import json
import logging
import math
import os
from pathlib import Path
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
HOME_PY = (DEV / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
HOME_SHARE = (DEV / 'home' / 'web') if IS_REPO else Path('/usr/local/share/thinksmart-home')
SYS_BIN = (DEV / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
APP_PY = CLIENT / 'thinksmart_client' / 'app.py'
for _p in (str(Path(__file__).resolve().parent), str(SYS_BIN), str(CLIENT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    import numpy as np
except ImportError:
    np = None
try:
    from aiohttp import web as aioweb
except ImportError:
    aioweb = None


def one(path, name, cls=None, **ns):
    """One function out of a file, compiled on its own: the file around it needs the device's libraries."""
    body = ast.parse(Path(path).read_text('utf-8')).body
    if cls:
        body = next(n for n in body if isinstance(n, ast.ClassDef) and n.name == cls).body
    node = next(n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    node.decorator_list = []
    exec(compile(ast.Module([node], []), str(path), 'exec', __future__.annotations.compiler_flag), ns)
    return ns[name]


def calendar_here(china=True):
    """The alarm module needs the device's opus library; the timetable only asks it one question."""
    return mock.patch.dict(sys.modules, {'thinksmart_client.alarms': types.SimpleNamespace(_is_china_tz=lambda tz=None: china)})


def quiet_logger():
    log = types.SimpleNamespace(**{k: (lambda *_a, **_k: None) for k in ('info', 'debug', 'warning', 'error')})
    return types.SimpleNamespace(bind=lambda **_k: log)


@unittest.skipIf(np is None, 'numpy missing')
class XiaozhiSecondLook(unittest.TestCase):
    """What the on-device recogniser wrote for real calls (r87 test set), and what must stay out."""

    # each line was written for a clip that says 你好小智
    CALLS = (
        '你好小智', '你好，小智。', '您好小智', '你好小智今天天气怎么样', '你好呀小智', '小智',
        '你好小俊', '你好小 j', '你好小 g', '你好小雪', '你好小雪放一首歌', '你好小学今天', '你好小队', '你好小镇',
        '你好小治', '你好小吃防', '你好小旭', '你好小玉', '你好小郑', '你好小绿天', '你好小雨天', '你好小月放',
        '你好小子放一首歌', '你好小德', '你好晓军', '你好肖俊', '你好啊小俊今天', '你好小',
        # the greeting itself blurred, as this family's voices were heard on 12-14 and 12-15
        '你放小智', '你方小俊', '你发小俊', '你法小学今天', '你佛小智', '你否小镇',
    )
    NOT_CALLS = (
        '你好小姐', '你好小朋友', '你好小度', '你好小爱', '你好小艺', '你好小布', '你好小美', '你好小冰', '你好小白',
        '你好小明', '你好小红', '你好小王', '你好小李', '你好小张', '你好小刘', '你好小猪', '你好小狗', '你好小猫', '你好小兔',
        '你好小鱼', '你好小宝', '你好小子', '你好小死', '你好小师', '你好小可爱', '你好小气', '你好小心', '你好小声点',
        '你好小芝麻', '你好小知了', '你好小侄子', '你好小蜘蛛', '你好小学生', '你好小雪人', '你好小 bom', '你好小 you',
        '你好笑死', '你好笑', '你好老师', '你好', '你好吗', '你好我是快递', '你好有事吗', '你好世界', '您好请问',
        '你放小姐', '你把小俊叫来', '你放假小', '小俊', '小学今天放假', '我去小学接他', '今天小雪', '好小', '',
        '你要小心一点', '他好小啊', '你好像小时候', '不好小俊', '那你还小', '我说你好像小俊', '你好校长', '你好效率',
    )

    def setUp(self):
        from thinksmart_client import wake_asr, wake_verify
        self.w = wake_asr
        self.matcher = wake_verify.Matcher(['n ǐ h ǎo x iǎo zh ì @你好小智'])

    def test_calls_and_other_speech(self):
        for text in self.CALLS:
            ok, why = self.w.judge_xiaozhi(text, self.matcher)
            self.assertTrue(ok, f'{text!r} -> {why}')
            self.assertTrue(why.startswith('asr_'), why)
        for text in self.NOT_CALLS:
            ok, why = self.w.judge_xiaozhi(text, self.matcher)
            self.assertFalse(ok, f'{text!r} -> {why}')

    def test_the_verifier_uses_it_and_the_reason_is_one_word(self):
        av = self.w.AsrVerifier('/fake/asr-verify')
        for text, want in (('你好小俊', True), ('你好小芝麻', False), ('', False)):
            with mock.patch.object(av, 'transcribe', return_value=text):
                ok, why, heard = av.check('你好小智', np.zeros(16000, np.float32))
            self.assertEqual((ok, heard), (want, text), why)
            self.assertNotIn(' ', why)

    def test_the_other_word_is_judged_by_its_own_rule(self):
        av = self.w.AsrVerifier('/fake/asr-verify')
        with mock.patch.object(av, 'transcribe', return_value='你好小俊'):
            self.assertFalse(av.check('你好缪斯', np.zeros(16000, np.float32))[0])


@unittest.skipIf(np is None, 'numpy missing')
class XiaozhiFallback(unittest.TestCase):
    """The small model's own check, used until the recogniser is loaded or when it is missing."""

    @classmethod
    def setUpClass(cls):
        import test_r65_muse_hardening_claude_20261214 as r65      # its loader works without sherpa-onnx
        cls.rules, cls.toks = r65._load_kws_rules(), staticmethod(r65._toks)

    def check(self, pinyin):
        return self.rules.Kws.verify_local_tokens('你好小智', self.toks(pinyin), strict_level=2)

    def test_what_the_small_model_writes(self):
        for heard in ('nǐ hǎo xiǎo zhì', 'nǐ hǎo xiǎo jùn', 'nǐ hǎo xiǎo jùn jīn tiān', 'mí hǎo xiǎo jù', 'nǐ hǎo xiǎo xù',
                      'nǐ hǎo xiǎo duì', 'nǐ hǎo xiǎo lǜ', 'nǐ hǎo xiǎo jūn'):
            ok, why = self.check(heard)
            self.assertTrue(ok, f'{heard} -> {why}')
        for heard in ('nǐ hǎo xiǎo jiě', 'nǐ hǎo xiǎo jūn lǐ', 'nǐ hǎo xiǎo qù', 'hǎo xiǎo jùn', 'nǐ fàng xiǎo jùn', 'nǐ hǎo xiào jùn',
                      'nǐ hǎo xiǎng jù', 'nǐ hǎo xiǎo zi', 'nǐ hǎo xiǎo zhū', 'wǒ yào xiǎo jùn'):
            ok, why = self.check(heard)
            self.assertFalse(ok, f'{heard} -> {why}')


class ScreenSide(unittest.IsolatedAsyncioTestCase):
    """The screen client's own behaviour, with everything around the method faked."""

    def client(self, **kw):
        c = types.SimpleNamespace(
            sent=[], played=[], toasts=[], uploading=True, deadline=1.0, vad_ended=False, hub_pending=False, awaiting_text=False,
            recognising=False, heard=False, state='listening', cfg={}, _active_route='default', keys=types.SimpleNamespace(mic_on=True),
            question=None, ring=None, _verifying_wake=0, _reply_gen=0, _silent_close=False, abort_pending=None, screen=object(),
            threads={}, _idle_since=-math.inf)
        async def send(m):
            c.sent.append(m)
            return True
        c.hub = types.SimpleNamespace(connected=True, send=send)
        c.play = c.played.append
        c.events = types.SimpleNamespace(publish=lambda kind, d: c.toasts.append(d.get('text')) if kind == 'toast' else None)
        c.set_state = lambda st, **_k: setattr(c, 'state', st)
        c._stale = lambda _m: False
        c._muse_call_active = lambda: False
        c.view_entry = lambda: None

        async def nothing():
            return None
        c.load_history = nothing
        for k, v in kw.items():
            setattr(c, k, v)
        ns = {'time': time, 'math': math, 'asyncio': asyncio, 'log': logging.getLogger('r106'), 'BYE_WITHIN': 10,
              'has_default_route': lambda: True, 're': None,
              'assistant': types.SimpleNamespace(label_of=lambda w: w, MUSE_DEFAULT_WAKE_WORD='m', MUSE_DEFAULT_LABEL='m')}
        for name in ('stop_uploading', '_on_closed', '_on_json'):
            setattr(c, name, types.MethodType(one(APP_PY, name, 'Client', **ns), c))
        self.ns = ns
        return c

    async def test_stopping_to_listen_tells_the_server(self):
        c = self.client()
        await c.stop_uploading()
        self.assertEqual((c.state, c.uploading, c.sent), ('idle', False, [{'type': 'listen', 'state': 'cancel'}]))
        off = self.client()
        off.hub.connected = False
        await off.stop_uploading()
        self.assertEqual(off.sent, [])

    async def test_a_dead_recogniser_is_said_as_it_is(self):
        msg = {'type': 'vad', 'state': 'empty', 'reason': 'asr_failed'}
        c = self.client(recognising=True)
        await c._on_json(msg)
        self.assertEqual((c.played, c.toasts, c.state), (['error'], ['语音识别暂时连不上，稍后再试'], 'idle'))
        self.assertFalse(c.recognising)
        # during a reply nothing is being listened to: the late notice changes nothing
        c = self.client(uploading=False, state='speaking')
        await c._on_json(msg)
        self.assertEqual((c.played, c.toasts, c.state, c.sent), ([], [], 'speaking', []))
        # an ordinary "nothing recognised" keeps its own words
        c = self.client(uploading=False, awaiting_text=True, state='thinking')
        await c._on_json({'type': 'vad', 'state': 'empty'})
        self.assertEqual(c.played, ['miss'])
        self.assertIn('没听清', c.toasts[0])

    async def test_a_silent_end_is_not_reported_as_an_error(self):
        def turn(**kw):
            later = []

            async def again(_gen):
                later.append('listen')
            c = self.client(uploading=False, state='thinking', question={'text': 'x'}, bot_msg=None, mute_audio=False, listen_after_reply=True,
                            reply_packets=0, muted_packets=0, reply_samples=0, _reply_gen=4, _listen_after_reply=again, **kw)
            c.hub.features = {'vad_end': True}
            c.audio = types.SimpleNamespace(take_echo_levels=lambda: None, player=types.SimpleNamespace(
                buffered=lambda: 0.0, trim=lambda *_a: None, ran_out=[], late=[]))
            self.ns['OUT_RATE'] = 48000
            return c, later
        # 「退出」：安静地回到待命，不再接着听；接下来连接一断，响一声再见
        for reason, state, listens, toasts in (('exit', 'idle', [], 0), ('quiet', 'thinking', ['listen'], 0), (None, 'thinking', ['listen'], 1)):
            c, later = turn()
            c._on_json = types.MethodType(one(APP_PY, '_on_json', 'Client', **{**self.ns, 'OUT_RATE': 48000}), c)
            await c._on_json({'type': 'tts', 'state': 'stop', **({'reason': reason} if reason else {})})
            await asyncio.sleep(0)
            self.assertEqual((c.state, later, len(c.toasts)), (state, listens, toasts), reason)
            self.assertIsNone(c.question)
            if reason == 'exit':
                self.assertFalse(c.listen_after_reply or c._suppress_followup_once)

    async def test_no_chime_when_an_idle_connection_closes(self):
        for state, idle_for, chime in (('idle', 185, False), ('idle', 2, True), ('listening', 0, True), ('speaking', 0, True)):
            c = self.client(state=state, _idle_since=time.monotonic() - idle_for)
            await c._on_closed()
            self.assertEqual(c.played, ['bye'] if chime else [], (state, idle_for))
        never = self.client(state='idle')            # nothing was ever said on it
        await never._on_closed()
        self.assertEqual(never.played, [])

    async def test_words_that_cannot_be_spoken_are_not_tried_all_day(self):
        clock, tries = [0.0], []
        items = [{'id': 'a', 'kind': 'reminder'}, {'id': 'b', 'kind': 'reminder', 'clip': True}, {'id': 'c', 'kind': 'alarm'}]

        async def nap(seconds):
            clock[0] += seconds
            if clock[0] > 3600:
                raise asyncio.CancelledError

        async def yes():
            return True

        async def make(it):
            tries.append((it['id'], clock[0]))
        fake = types.SimpleNamespace(refresh_models=yes, history_loaded=True, alarms=types.SimpleNamespace(active=lambda: items), _make_clip=make)
        poll = one(APP_PY, '_model_poller', 'Client', asyncio=types.SimpleNamespace(CancelledError=asyncio.CancelledError, sleep=nap),
                   time=types.SimpleNamespace(monotonic=lambda: clock[0]), log=logging.getLogger('r106'), MODEL_POLL=25, MODEL_RETRY=3)
        with self.assertRaises(asyncio.CancelledError):
            await poll(fake)
        self.assertEqual({i for i, _ in tries}, {'a'})
        self.assertEqual([t for _, t in tries][:4], [0, 25, 75, 175])
        self.assertTrue(10 <= len(tries) <= 18, len(tries))      # an hour used to be 144 tries

    def test_the_idle_clock_is_kept(self):
        src = APP_PY.read_text('utf-8')
        idle = src[src.index("            if state == 'idle':\n                self._idle_since = time.monotonic()"):]
        self.assertIn('self.screen.release()', idle[:300])
        end = src[src.index('    async def end('):]
        end = end[:end.index('\n    async def ', 10)]
        self.assertLess(end.index('self._idle_since = time.monotonic()'), end.index('await self.hub.close()'))


@unittest.skipIf(np is None, 'numpy missing')
class WhoChecksAWake(unittest.IsolatedAsyncioTestCase):
    """What 你好小智 / 你好缪斯 heard is checked on the device and stays there, whatever 'wake_verify' says."""

    async def wake(self, label, here_ok=True, hub_ok=True, asr_loaded=True, small_model=True, **cfg):
        from thinksmart_client import assistant, wake_verify
        asked, out = [], []
        c = types.SimpleNamespace(
            cfg={'wake_verify': 'hub', 'wake_local_verify': True, 'muse_wake_enabled': True, **cfg}, backlog=None, ring=None, uploading=False,
            state='idle', ptt_held=False, vad_ended=False, _reply_gen=0, verifier=object() if cfg.get('wake_verify', 'hub') else None,
            keys=types.SimpleNamespace(mic_on=True), hub=types.SimpleNamespace(connected=True), screen=types.SimpleNamespace(poke=lambda: None),
            events=types.SimpleNamespace(publish=lambda *_a: None), chime=lambda *_a, **_k: None, play=lambda *_a: None,
            _intercom_active=lambda: False, _muse_call_active=lambda: False, in_turn=lambda: False, mic_off_toast=lambda: False,
            _asr_ready=lambda lb: asr_loaded and lb in assistant.LOCAL_CHECK_LABELS, _append_verify_tail=lambda a, _b, m, since=None: (a, m),
            kws=types.SimpleNamespace(has_local_verifier=lambda: small_model, last_local_heard='-', clear_refractory=lambda: None))
        c.set_state = lambda s, **_k: setattr(c, 'state', s)
        c._local_wake_check = lambda *_a: (asked.append('here'), (label if here_ok else '', 'x'))[1]
        look = one(APP_PY, '_second_look', 'Client', asyncio=asyncio, time=time, functools=functools, log=logging.getLogger('r106'))
        c._second_look, c._with_more_sound = functools.partial(look, c), lambda *a: (a[0], a[2])

        async def hub_check(*_a):
            asked.append('hub')
            return {'ok': hub_ok, 'why': label}

        async def woke(source='button', **_k):
            out.append(source)
        c._check_wake, c.wake = hub_check, woke
        f = one(APP_PY, 'voice_wake', 'Client', asyncio=asyncio, collections=collections, time=time, assistant=assistant, wake_verify=wake_verify, log=logging.getLogger('r106'))
        await f(c, label, [0.0] * 3200)
        return asked, bool(out)

    async def test_own_words_never_leave_the_device(self):
        for label in ('你好小智', '你好缪斯'):
            self.assertEqual(await self.wake(label), (['here'], True), label)
            self.assertEqual(await self.wake(label, here_ok=False), (['here'], False), label)

    async def test_other_words_still_ask_the_recogniser(self):
        self.assertEqual(await self.wake('小爱同学'), (['hub'], True))
        self.assertEqual(await self.wake('小爱同学', hub_ok=False), (['hub'], False))
        self.assertEqual(await self.wake('小爱同学', wake_verify=''), ([], True))

    async def test_without_the_recogniser_here_the_other_one_helps(self):
        self.assertEqual(await self.wake('你好小智', asr_loaded=False), (['here', 'hub'], True))
        self.assertEqual(await self.wake('你好小智', asr_loaded=False, small_model=False), (['hub'], True))
        self.assertEqual(await self.wake('你好小智', wake_local_verify=False, wake_verify=''), ([], True))

    def test_the_pages_show_the_switch_that_works(self):
        from thinksmart_client import assistant
        v = assistant.view({'wake_words': [assistant.PRESETS[0][0]], 'wake_local_verify': 'muse'})
        self.assertEqual(v['wake_local_words'], ['你好小智', '你好缪斯'])
        screen = (CLIENT / 'web' / 'v2' / 'settings.js').read_text('utf-8')
        self.assertRegex(screen, r"'唤醒二次确认', '[^']*本机[^']*', sw\('assistant', 'wake_local_verify'")
        self.assertNotIn("sw('assistant', 'wake_verify', a.wake_verify, '唤醒二次确认')", screen)


@unittest.skipUnless(IS_REPO, 'the page is read from the repository')
class OnlySettingsThatWork(unittest.TestCase):
    """A switch that changes nothing is worse than none."""

    def setUp(self):
        self.page = (DEV / 'admin' / 'web' / 'index.html').read_text('utf-8')

    def test_the_four_without_effect_are_gone(self):
        for gone in ('sessEndPromptEn', 'sessEndPromptReply', 'sessEndPromptAi', 'sessNoVoiceSec', 'end_prompt', 'no_voice_close_sec'):
            self.assertNotIn(gone, self.page)
        self.assertNotIn('no_voice_close_sec', (CLIENT / 'web' / 'v2' / 'settings.js').read_text('utf-8'))
        wake = self.page[self.page.index('id="cfgPage-wake"'):self.page.index('id="cfgPage-memory"')]
        for kept in ('sessExitCmds', 'sessSysErrReply', 'sessGreetingEn', 'wkFollowUp', 'vadSilenceMs'):
            self.assertEqual(wake.count(f'id="{kept}"'), 1, kept)
        self.assertNotIn('<details', wake[wake.index('id="wkFollowUp"'):])

    def test_nothing_can_be_edited_before_it_is_read(self):
        js = self.page[self.page.index('function syncCfgReady()'):]
        self.assertIn("p.inert = !cfgReady && !!(p.dataset.save || p.querySelector('[data-save]'))", js[:400])
        touch = self.page[self.page.index('function touchCfg(el)'):]
        self.assertIn('const g = cfgReady && cfgGroupOf(el);', touch[:120])
        render = self.page[self.page.index('function renderSettings(j, keep) {'):]
        render = render[:render.index('\n}\n')]
        self.assertTrue(render.rstrip().endswith("if (!cfgReady) { cfgReady = true; cfgWait = ''; syncCfgReady(); }"))     # last: only a filled form
        self.assertEqual(self.page.count('cfgReady = true'), 1)
        for once in ('_musePolicyDirty = true', '_pfDisplayDirty = true'):      # the Muse and photo frame pages had the same hole
            self.assertNotIn(once, self.page)

    def test_hot_words_say_where_they_work(self):
        # core.agent.asr_text.hotwords_supported：豆包，和离线里的 transducer
        src = (HUB / 'core' / 'agent' / 'asr_text.py').read_text('utf-8')
        self.assertIn('HOTWORD_TYPES = {"doubao_stream"}', src)
        self.assertRegex(src, r'HOTWORD_MODEL_TYPES = \{[^}]*"transducer"')
        js = self.page[self.page.index('function syncHotwordNote()'):]
        js = js[:js.index('\n}\n')]
        self.assertIn("cfgUi.asr === 'DoubaoStreamASRV2' || (cfgUi.asr === 'SherpaXASR' && !!sh && sh.type === 'transducer')", js)
        self.assertEqual(self.page.count('.no-hw [data-addhw] { display: none; }'), 1)


class ServerSide(unittest.IsolatedAsyncioTestCase):
    """The hub's timers and notices, taken out of their files one by one."""

    def conn(self, **kw):
        path = HUB / 'core' / 'connection.py'
        c = types.SimpleNamespace(
            sent=[], resets=[], closed=[], need_bind=False, stop_event=threading.Event(), timeout_seconds=170, first_activity_time=0.0,
            client_is_speaking=False, client_have_voice=False, _client_listening=False, _turn_processing=False, vad_last_voice_time=0.0,
            last_activity_time=0.0, _real_activity_at=0.0, _kept_alive_at=None, _reconnect_when_idle=False, logger=quiet_logger(),
            LISTEN_STALE_MS=90_000, TURN_STALE_MS=15 * 60_000)

        async def send(raw):
            c.sent.append(json.loads(raw))
        c.websocket = types.SimpleNamespace(send=send)

        def reset():
            c.resets.append(True)
            c.client_have_voice = c._client_listening = False
            c.vad_last_voice_time = 0.0
        c.reset_audio_states = reset

        async def close(_ws):
            c.closed.append(True)
        c.close = close
        for k, v in kw.items():
            setattr(c, k, v)
        for name in ('in_conversation', '_note_activity', 'reconnect_if_idle', '_check_timeout'):
            fn = one(path, name, 'ConnectionHandler', json=json, time=time, asyncio=asyncio, TAG='t')
            setattr(c, name, types.MethodType(fn, c))
        return c

    def run_clock(self, c, seconds, start=1_000_000.0, talk=None):
        """The ten-second check, on a clock of our own. talk(t_ms, c) plays the device."""
        t = start * 1000
        for _ in range(int(seconds / 10)):
            t += 10_000
            if talk:
                talk(t, c)
            c._note_activity(t)
            if t - c.last_activity_time > c.timeout_seconds * 1000:
                return (t - start * 1000) / 1000
        return None

    def test_the_limits_in_the_code(self):
        src = (HUB / 'core' / 'connection.py').read_text('utf-8')
        self.assertIn('LISTEN_STALE_MS = 90_000', src)
        self.assertIn('TURN_STALE_MS = 15 * 60_000', src)

    def test_a_voice_flag_nobody_ends(self):
        # the device closed its microphone in the middle of a word and never sent a stop
        t0 = 1_000_000_000.0
        c = self.conn(client_have_voice=True, _client_listening=True, last_activity_time=t0, vad_last_voice_time=t0)
        closed_at = self.run_clock(c, 3600)
        self.assertTrue(c.resets)
        self.assertIsNotNone(closed_at)
        self.assertLess(closed_at, 300)

    def test_somebody_still_talking_is_left_alone(self):
        c = self.conn(client_have_voice=True, _client_listening=True, last_activity_time=1e9, vad_last_voice_time=1e9)
        self.assertIsNone(self.run_clock(c, 1200, talk=lambda t, k: setattr(k, 'vad_last_voice_time', t - 500)))
        self.assertEqual(c.resets, [])

    def test_a_long_reply_and_a_broken_one(self):
        # speaking for twenty minutes, with something sent every few seconds: stays open
        c = self.conn(client_is_speaking=True, last_activity_time=1e9)
        self.assertIsNone(self.run_clock(c, 1200, talk=lambda t, k: setattr(k, 'last_activity_time', t - 3000)))
        # the flag was left behind by a turn that broke off: fifteen minutes, then the normal timeout
        c = self.conn(client_is_speaking=True, last_activity_time=1e9)
        closed_at = self.run_clock(c, 7200)
        self.assertIsNotNone(closed_at)
        self.assertTrue(15 * 60 <= closed_at <= 20 * 60, closed_at)

    async def test_a_changed_voice_waits_for_the_end_of_the_talk(self):
        c = self.conn(_reconnect_when_idle=True, _turn_processing=True)
        await c.reconnect_if_idle()
        self.assertEqual(c.sent, [])
        c._turn_processing = False
        await c.reconnect_if_idle()
        await c.reconnect_if_idle()
        self.assertEqual(c.sent, [{'type': 'server', 'action': 'reconnect_idle'}])

    async def test_long_speech_is_sent_to_the_end(self):
        class Rate:
            interval_ms = 60

            def __init__(self, steps):
                self.queue, self.play_position, self.queue_empty_event = [1] * steps, 0, asyncio.Event()

            async def pump(self, stall_at=None):
                while self.queue:
                    await asyncio.sleep(0.02)
                    if stall_at is not None and self.play_position >= stall_at:
                        await asyncio.sleep(30)
                    self.queue.pop()
                    self.play_position += 60
                self.queue_empty_event.set()

        wait = one(HUB / 'core/handle/sendAudioHandle.py', '_wait_for_audio_completion', asyncio=asyncio, time=time, TAG='t',
                   AUDIO_STALL_SECONDS=0.06)
        rate = Rate(20)                                    # far longer than one waiting period
        rate.pending_send_task = asyncio.create_task(rate.pump())
        conn = types.SimpleNamespace(audio_rate_controller=rate, audio_flow_control={'sentence_id': 's', 'play_end': 0}, config={},
                                     sentence_id='s', client_abort=False, client_ip='127.0.0.1', logger=quiet_logger())
        await asyncio.wait_for(wait(conn, 's'), 3)
        self.assertEqual(rate.queue, [])
        stuck = Rate(20)                                   # nothing goes out any more: give up, do not wait for ever
        stuck.pending_send_task = asyncio.create_task(stuck.pump(stall_at=120))
        conn.audio_rate_controller = stuck
        await asyncio.wait_for(wait(conn, 's'), 3)
        self.assertTrue(stuck.queue)
        stuck.pending_send_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stuck.pending_send_task

    async def test_the_reason_reaches_the_screen_only_when_asked_for(self):
        send_vad = one(HUB / 'core/providers/asr/base.py', 'send_vad_event', json=json)
        c = self.conn(features={'vad_end': True}, session_id='x')
        await send_vad(c, 'empty')
        await send_vad(c, 'empty', 'asr_failed')
        self.assertEqual([m.get('reason') for m in c.sent], [None, 'asr_failed'])
        c.features = {}
        await send_vad(c, 'empty', 'asr_failed')
        self.assertEqual(len(c.sent), 2)

    def test_the_status_file_after_a_restart(self):
        with tempfile.TemporaryDirectory() as td:
            path, wrote = os.path.join(td, 'failover.json'), []
            fn = one(HUB / 'core/utils/mac_failover.py', 'refresh_status', os=os, STATUS_PATH=path, _write_status=lambda: wrote.append(1))
            fn()
            self.assertEqual(wrote, [])                    # never switched: no file, none made
            Path(path).write_text('{}')
            fn()
            self.assertEqual(wrote, [1])

    def test_prompts(self):
        base = (HUB / 'hub-base-prompt.txt').read_text('utf-8')
        for word in ('self.home.schedule', 'self.home.checkin', '世界时钟', '吃药提醒', '电子相框'):
            self.assertIn(word, base)
        for name in ('config.yaml', 'core/handle/receiveAudioHandle.py'):
            src = (HUB / name).read_text('utf-8')
            self.assertNotIn('未来头', src)
            self.assertIn('来开头', src)


KID_A, KID_B = '小一', '小二'      # placeholders


def grid(**days):
    return {str(d): list(days.get(f'd{d}', ())) for d in range(1, 7)}


class Timetable(unittest.TestCase):
    def setUp(self):
        from thinksmart_client import bridge, muse_hook_handlers, workdays  # noqa: F401  (loaded before the stand-in below)
        self.b = bridge
        self.kids = [
            {'id': 'kid1', 'name': KID_A, 'periods': 3, 'am_periods': 2, 'has_sat': False,
             'grid': grid(d1=['语文', '数学', ''], d2=['体育', '', '英语'], d5=['美术'])},
            {'id': 'kid2', 'name': KID_B, 'periods': 2, 'am_periods': 2, 'has_sat': True, 'grid': grid(d1=['拼音'], d6=['围棋', ''])},
        ]
        self.enterContext(mock.patch.object(bridge, '_home_json', side_effect=lambda path, body=None: {'kids': self.kids}))
        self.enterContext(calendar_here())

    def ask(self, today='2026-12-21', **args):              # 2026-12-21 is a Monday
        day0 = datetime.date.fromisoformat(today)
        with mock.patch.object(self.b, '_local_day', side_effect=lambda off=0: day0 + datetime.timedelta(days=off)):
            return self.b._call_home_schedule(args)

    def test_days(self):
        self.assertEqual(self.ask(), f'今天周一，{KID_A}第1节语文、第2节数学；{KID_B}第1节拼音')
        self.assertEqual(self.ask(day='tomorrow'), f'明天周二，{KID_A}第1节体育、第3节英语；{KID_B}没有课')
        self.assertEqual(self.ask(day='周五', who=KID_A), f'周五，{KID_A}第1节美术')
        self.assertIn(f'{KID_B}第1节围棋', self.ask(day='下周六'))
        self.assertEqual(self.ask(day='周日', who='老二'), f'周日，{KID_B}没有课')
        self.assertIn('没听懂', self.ask(day='大后天的后天'))

    def test_whole_week_for_which_day_questions(self):
        week = self.ask(day='all', who='大宝')
        self.assertTrue(week.startswith(f'{KID_A}：周一 第1节语文'))
        self.assertIn('周二 第1节体育', week)
        self.assertNotIn(KID_B, week)

    def test_holidays_and_make_up_days(self):
        from thinksmart_client import workdays
        with mock.patch.object(workdays, 'is_workday', side_effect=lambda d: d.isoformat() == '2027-01-02'):
            said = self.ask(day='2027-01-01')              # a Friday, off
            self.assertTrue(said.startswith('1月1日周五放假，不上课'), said)
            self.assertIn('第1节美术', said)
            self.assertIn('以通知为准', self.ask(day='2027-01-02'))      # a Saturday worked instead
        # a bare weekday is not a date: nothing is claimed about holidays
        with mock.patch.object(workdays, 'is_workday', return_value=False):
            self.assertNotIn('放假', self.ask(day='周一'))

    def test_unknown_child_and_empty_table(self):
        self.assertIn(KID_A, self.ask(who='隔壁小孩'))
        for k in self.kids:
            k['grid'] = grid()
        self.assertIn('还没有填', self.ask())


class Medicine(unittest.TestCase):
    """A tick stops the reminder: never tick more than what was said."""

    def setUp(self):
        from thinksmart_client import bridge
        self.b, self.posts, self.log = bridge, [], {}
        self.items = [
            {'id': 'a', 'title': '钙片', 'who': '小一', 'times': ['08:00', '19:00'], 'enabled': True, 'active_today': True},
            {'id': 'b', 'title': '感冒药', 'who': '小二', 'times': ['08:00', '12:30', '19:00'], 'enabled': True, 'active_today': True},
        ]
        self.due = ['a|08:00', 'b|08:00']

        def home(path, body=None):
            if body:
                self.posts.append((body['action'], body['id'], body['slot']))
                key = f"{body['id']}|{body['slot']}"
                self.log.pop(key, None) if body['action'] == 'unpunch' else self.log.__setitem__(key, '08:0%d' % (len(self.log) + 1))
            return {'items': self.items, 'today_log': dict(self.log), 'due_map': {k: True for k in self.due if k not in self.log},
                    'total': 5, 'done': len(self.log)}
        self.enterContext(mock.patch.object(bridge, '_home_json', side_effect=home))

    def ask(self, **args):
        return self.b._call_home_checkin(args)

    def test_status(self):
        said = self.ask(action='status')
        self.assertIn('到点了还没打勾：小一的钙片（08:00）、小二的感冒药（08:00）', said)
        self.assertIn('还没到时间', said)
        self.assertEqual(self.posts, [])
        self.items.clear()
        self.assertIn('还没有设吃药提醒', self.ask(action='status'))

    def test_two_due_medicines_are_asked_about(self):
        said = self.ask(action='done')
        self.assertIn('问一下是哪一项', said)
        self.assertEqual(self.posts, [])
        self.assertIn('已经打勾：小一的钙片（08:00）', self.ask(action='done', keyword='钙片'))
        self.assertEqual(self.posts, [('punch', 'a', '08:00')])
        # now only one is left that rang: no name needed
        self.assertIn('小二的感冒药', self.ask(action='done'))
        self.assertEqual(self.posts[-1], ('punch', 'b', '08:00'))
        # nothing is due any more: an early tick has to be confirmed
        self.assertIn('现在没有到点没吃的药', self.ask(action='done'))
        self.assertEqual(len(self.posts), 2)

    def test_all_of_them(self):
        self.ask(action='done', all=True)
        self.assertEqual(sorted(self.posts), [('punch', 'a', '08:00'), ('punch', 'b', '08:00')])

    def test_only_the_dose_that_just_rang(self):
        self.due = ['b|08:00', 'b|12:30']
        said = self.ask(action='done')
        self.assertEqual(self.posts, [('punch', 'b', '12:30')])
        self.assertIn('到点没打勾的还有小二的感冒药（08:00）', said)

    def test_a_time_that_does_not_exist_is_not_called_done(self):
        said = self.ask(action='done', keyword='钙片', time='15:00')
        self.assertIn('没有这个时间的', said)
        self.assertEqual(self.posts, [])
        self.assertIn('没有找到这一项', self.ask(action='done', keyword='维生素'))
        self.assertIn('已经打勾：小一的钙片（19:00）', self.ask(action='done', keyword='钙片', time='晚上'))

    def test_undo_takes_back_the_last_tick(self):
        self.assertIn('没有可以撤销的', self.ask(action='undo'))
        self.ask(action='done', keyword='钙片')
        self.ask(action='done', keyword='感冒药')
        self.assertIn('已经撤销打勾：小二的感冒药（08:00）', self.ask(action='undo'))
        self.assertEqual(self.posts[-1], ('unpunch', 'b', '08:00'))

    def test_bad_action(self):
        with self.assertRaises(ValueError):
            self.ask(action='delete')


class ToolList(unittest.TestCase):
    def test_both_are_offered_and_follow_their_plugins(self):
        from thinksmart_client import bridge
        import thinksmart_plugins as pl
        names = [t['name'] for t in bridge.MUSIC_TOOLS]
        for tool, plugin in (('self.home.schedule', 'schedule'), ('self.home.checkin', 'checkins')):
            self.assertEqual(names.count(tool), 1)
            self.assertIn(tool, bridge._MY_TOOLS)
            spec = next(s for s in pl.PLUGIN_SPECS if s['id'] == plugin)
            self.assertIn(tool, spec['mcp_tools'])


@unittest.skipIf(aioweb is None, 'aiohttp missing')
class RealHomeService(unittest.TestCase):
    """The same two tools against the real home service, in a folder of its own."""

    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory(prefix='ts-r106-')
        cls.env = mock.patch.dict(os.environ, {'STATE_DIRECTORY': cls.td.name, 'HOME_SHARE': str(HOME_SHARE),
                                               'HOME_CLIENT_URL': 'http://127.0.0.1:9'})
        cls.env.start()
        spec = importlib.util.spec_from_file_location('ts_home_r106', str(HOME_PY))
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)
        started = threading.Event()

        def serve():
            cls.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(cls.loop)

            async def up():
                cls.runner = aioweb.AppRunner(cls.mod.make_app())
                await cls.runner.setup()
                site = aioweb.TCPSite(cls.runner, '127.0.0.1', 0)
                await site.start()
                cls.port = site._server.sockets[0].getsockname()[1]
                started.set()
            cls.loop.create_task(up())
            cls.loop.run_forever()
        cls.thread = threading.Thread(target=serve, daemon=True)
        cls.thread.start()
        if not started.wait(30):
            raise RuntimeError('the home service did not start')

    @classmethod
    def tearDownClass(cls):
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(cls.runner.cleanup(), cls.loop).result(15)
        cls.loop.call_soon_threadsafe(cls.loop.stop)
        cls.thread.join(10)
        cls.env.stop()
        cls.td.cleanup()

    def setUp(self):
        from thinksmart_client import bridge
        self.b = bridge
        self.enterContext(mock.patch.object(bridge, '_HOME_BASE', f'http://127.0.0.1:{self.port}'))
        opener = bridge._NO_PROXY_OPENER

        def with_host(req, timeout):              # the service answers only to its own address
            req.add_unredirected_header('Host', '127.0.0.1:8095')
            return opener.open(req, timeout=timeout)
        self.enterContext(mock.patch.object(bridge, '_NO_PROXY_OPENER', types.SimpleNamespace(open=with_host)))

    def test_timetable(self):
        from thinksmart_client import muse_hook_handlers, workdays  # noqa: F401
        self.enterContext(calendar_here())
        self.b._home_json('/api/home/schedules', {'action': 'set_cell', 'kid': 'kid1', 'day': '3', 'period': 0, 'subject': '科学'})
        self.assertIn('第1节科学', self.b._call_home_schedule({'day': '周三', 'who': 'kid1'}))

    def test_medicine(self):
        self.assertIn('还没有设吃药提醒', self.b._call_home_checkin({'action': 'status'}))
        hm = datetime.datetime.now(self.mod._local_tz()).strftime('%H:%M')
        for title in ('测试药一', '测试药二'):
            self.b._home_json('/api/home/checkins', {'action': 'create', 'title': title, 'who': '小一', 'times': [hm]})
        self.assertIn('到点了还没打勾', self.b._call_home_checkin({'action': 'status'}))
        self.assertIn('问一下是哪一项', self.b._call_home_checkin({'action': 'done'}))
        said = self.b._call_home_checkin({'action': 'done', 'keyword': '药一'})
        self.assertIn(f'已经打勾：小一的测试药一（{hm}）。今天 2 次，吃了 1 次', said)
        self.assertIn('已经吃了：小一的测试药一', self.b._call_home_checkin({'action': 'status'}))
        self.assertIn('已经撤销打勾', self.b._call_home_checkin({'action': 'undo'}))
        self.assertEqual(self.b._home_json('/api/home/checkins')['done'], 0)
        with self.assertRaisesRegex(RuntimeError, '请填写'):
            self.b._home_json('/api/home/checkins', {'action': 'create', 'title': ''})


HUB_SCRIPT = r'''
import asyncio, json, os, queue, sys, time
sys.path.insert(0, os.environ["HUB_DIR"])
from core.connection import ConnectionHandler
from core.handle.textHandler.listenMessageHandler import ListenTextMessageHandler
from core.utils import turn_gen
from core.admin.admin_handler import AdminHandler
from core.providers.asr import base as asr_base
from core.agent import muse_bridge

class WS:
    def __init__(self): self.sent = []
    async def send(self, raw): self.sent.append(json.loads(raw) if isinstance(raw, str) else raw)
    async def close(self, *a, **k): pass

def conn():
    cfg = {"close_connection_no_voice_time": 120, "exit_commands": [], "xiaozhi": {}, "delete_audio": True, "selected_module": {},
           "prompt": "x", "server": {}, "plugins": {}}
    c = ConnectionHandler(cfg, None, None, None, None, None)
    c.websocket = WS(); c.need_bind = False
    return c

async def main():
    c = conn()
    # stop listening: the flags go, the turn number stays, and the waiting reconnect goes out
    before = turn_gen.current(c)
    c._client_listening = c.client_have_voice = True
    c.asr_audio.append(b"\0" * 640)
    c._reconnect_when_idle = True
    await ListenTextMessageHandler().handle(c, {"type": "listen", "state": "cancel"})
    assert not c.in_conversation() and not c.asr_audio, "still listening"
    assert turn_gen.current(c) == before, "the turn was changed"
    assert c.websocket.sent == [{"type": "server", "action": "reconnect_idle"}], c.websocket.sent
    # a turn that is still being answered keeps its connection as it is
    c = conn(); c._turn_processing = True; c._reconnect_when_idle = True
    await ListenTextMessageHandler().handle(c, {"type": "listen", "state": "cancel"})
    assert c.websocket.sent == [] and c._reconnect_when_idle
    # the timeout: a voice flag nobody ends
    c = conn(); now = time.time() * 1000
    c.client_have_voice = c._client_listening = True; c.last_activity_time = now; c.vad_last_voice_time = now
    c._note_activity(now + 10_000); assert c.last_activity_time == now + 10_000 and c.client_have_voice
    c._note_activity(now + 100_000); assert not c.client_have_voice and c.last_activity_time == now + 10_000
    # an exit word and a name alone end without a word, and the screen is told why
    from core.handle.intentHandler import check_direct_exit
    from core.handle.helloHandle import checkWakeupWords
    from core.handle import sendAudioHandle
    def stops(c): return [m for m in c.websocket.sent if isinstance(m, dict) and m.get("type") == "tts" and m.get("state") == "stop"]
    c = conn(); c.cmd_exit = ["退出", "关闭"]
    assert await check_direct_exit(c, "退出。") and [m.get("reason") for m in stops(c)] == ["exit"], c.websocket.sent
    c = conn(); c.cmd_exit = ["退出"]
    assert not await check_direct_exit(c, "退出登录怎么弄") and not stops(c)
    for cache in (True, False):
        c = conn(); c.config.update(wakeup_words=["你好小智"], enable_greeting=False, enable_wakeup_words_response_cache=cache)
        assert await checkWakeupWords(c, "你好小智") and [m.get("reason") for m in stops(c)] == ["quiet"], (cache, c.websocket.sent)
        assert [m["text"] for m in c.websocket.sent if m.get("type") == "stt"] == ["你好小智"] and not c.client_is_speaking
        c = conn(); c.config.update(wakeup_words=["你好小智"], enable_greeting=False, enable_wakeup_words_response_cache=cache)
        assert not await checkWakeupWords(c, "你好小智今天几号") and not c.websocket.sent
    c = conn(); c.config.update(wakeup_words=["你好小智"], enable_greeting=True, enable_wakeup_words_response_cache=False)
    assert not await checkWakeupWords(c, "你好小智") and not c.websocket.sent      # the model answers, as before
    c = conn(); await sendAudioHandle.send_tts_message(c, "start", None)
    assert "reason" not in c.websocket.sent[0]
    # the plugin-off path of Muse finds the notice
    assert getattr(sys.modules["core.providers.asr.base"], "send_vad_event") is asr_base.send_vad_event
    # a dead recogniser and a silent one are told apart
    class P(asr_base.ASRProviderBase):
        def __init__(self, answer): super().__init__(); self.answer = answer; self.output_dir = "tmp"; self.delete_audio_file = True
        async def speech_to_text(self, *a, **k):
            if isinstance(self.answer, Exception): raise self.answer
            return self.answer
    for answer, want in ((("", None), None), ((None, None), "asr_failed"), (RuntimeError("down"), "asr_failed")):
        c = conn(); c.features = {"vad_end": True}; c.asr = P(answer)
        await c.asr.handle_voice_stop(c, [b"\0\1" * 16000])
        got = [m for m in c.websocket.sent if isinstance(m, dict) and m.get("state") == "empty"]
        assert len(got) == 1 and got[0].get("reason") == want, (answer, c.websocket.sent)

def broken_model():
    # the model fails before its first word: said out loud, then the turn ends
    class Mute:
        def __init__(self): self.tts_text_queue = queue.Queue()
        def store_tts_text(self, *a): pass
    class Down:
        def response(self, *a, **k): raise RuntimeError("down")
    c = ConnectionHandler({"exit_commands": [], "chat_history": {"enabled": False}, "prompt": "x", "plugins": {}, "LLM": {"M": {
                           "type": "openai", "model_name": "m", "api_key": "sk-test-valid-key", "base_url": "http://127.0.0.1:9/v1"}},
                           "selected_module": {"Intent": "nointent", "LLM": "M"}, "Intent": {"nointent": {"type": "nointent"}},
                           "system_error_response": "sorry-text"}, None, None, Down(), None, object())
    c.device_id = "unit-test-device"; c.tts = Mute(); c._initialize_intent()
    c.chat("hello")
    seen = []
    while not c.tts.tts_text_queue.empty():
        m = c.tts.tts_text_queue.get_nowait(); seen.append((m.sentence_type.name, m.content_detail))
    assert ("MIDDLE", "sorry-text") in seen and seen[-1][0] == "LAST" and seen.index(("MIDDLE", "sorry-text")) < len(seen) - 1, seen

broken_model()
asyncio.run(main())
print("HUB OK", flush=True)
os._exit(0)
'''


@unittest.skipUnless(os.access(HUB_PY, os.X_OK) and (HUB / 'data' / '.config.yaml').is_file(),
                     'the hub and its libraries are on the device')
class RealHubModules(unittest.TestCase):
    def test_with_the_real_modules(self):
        with tempfile.TemporaryDirectory(prefix='ts-r106-hub-') as td:
            for d in ('data', 'tmp'):
                os.mkdir(os.path.join(td, d), 0o700)
            r = subprocess.run([HUB_PY, '-B', '-c', HUB_SCRIPT], cwd=td, capture_output=True, text=True, timeout=120,
                               env={**os.environ, 'HUB_DIR': str(HUB), 'PYTHONDONTWRITEBYTECODE': '1'})
        self.assertIn('HUB OK', r.stdout, (r.stdout + r.stderr)[-3000:])


if __name__ == '__main__':
    unittest.main()
