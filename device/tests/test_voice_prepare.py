"""Silent latency regressions. Only use in-memory sessions, no live assistants."""
from __future__ import annotations

import ast
import asyncio
import contextlib
import json
from pathlib import Path
import re
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

DEVICE = Path(__file__).resolve().parents[1]
CORE = DEVICE / 'xiaozhi-hub/main/xiaozhi-server/core'
RUN = DEVICE / 'system/sbin/thinksmart-muse-run'
if not CORE.is_dir():
    CORE = Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core')
    RUN = Path('/usr/local/sbin/thinksmart-muse-run')
factory = runpy.run_path(str(RUN))['voice_service']


def isolated(module, names, **deps):
    path = CORE / module
    tree = ast.parse(path.read_text())
    body = [n for n in ast.walk(tree)
            if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names)
            or (isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
                and n.targets[0].id.startswith('_DA_'))]
    ns = dict(json=json, re=re, asyncio=asyncio, **deps)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), 'exec'), ns)
    return ns


class FirstDelta(unittest.TestCase):
    def test_local_import_never_completes_a_request(self):
        fn = isolated('providers/llm/openai/openai.py', ['prepare_voice_sdk'])['prepare_voice_sdk']
        client = Mock()
        fn(SimpleNamespace(_http_client=object(), client=client))
        client.chat.completions.create.assert_not_called()
        fn(SimpleNamespace(_http_client=None))

    def test_streamed_answer_matches_final_at_every_split(self):
        names = ['_extract_direct_answer_stream', '_extract_direct_answer_response', '_decode_da_esc']
        ns = isolated('connection.py', names)
        cls = type('ConnectionHandler', (), {k: v for k, v in ns.items()
                                            if k in names or k.startswith('_DA_')})
        ns['ConnectionHandler'] = cls
        obj = cls()
        for raw in ['月亮绕着地球运行，公转周期约为27天。', '引号"与反斜线\\不会丢失。\n{x}🌙', '路径\\\\和\\u1234。']:
            for ascii_only in (False, True):
                for sep in [':', ': ', ' \n:\t  ']:
                    full = '{"response"' + sep + json.dumps(raw, ensure_ascii=ascii_only) + ', "other":"private"}'
                    for step in (1, 2, 3, 4, 7, 15, len(full)):
                        state, prev = {}, ''
                        for end in range(step, len(full)+step, step):
                            state['arguments'] = full[:end]
                            got = obj._extract_direct_answer_stream(state)
                            self.assertTrue(got.startswith(prev) and raw.startswith(got), (got, prev, full))
                            prev = got
                        self.assertEqual(prev, raw)
                        self.assertEqual(obj._extract_direct_answer_response(full), raw)
        self.assertEqual(obj._extract_direct_answer_stream({'arguments': '{"response" :\n "这是完整的第一段，'}), '这是完整的第一段，')
        self.assertFalse(obj._extract_direct_answer_stream({'arguments': '{"extra":{"response":"nested"'}))

    def test_ack_formats(self):
        fn = isolated('agent/muse_bridge.py', ['_acknowledgement'])['_acknowledgement']
        ack = dict(message_id='u1', session_id='s')
        for obj in [ack, dict(result=ack), dict(response=ack), dict(response=dict(result=ack))]:
            self.assertEqual(fn(obj), ack)


class FakeLink:
    def __init__(self):
        self.active = 0
        self.starts = 0
        self.events = asyncio.Queue()
        self.ready = asyncio.Event()
        self.ready.set()

    async def subscribe_chat(self, session_id=None, *, opened):
        self.starts += 1
        self.active += 1
        try:
            await self.ready.wait()
            opened.set()
            while True:
                event = await self.events.get()
                if event is None:
                    return
                yield event
        finally:
            self.active -= 1


class FakeSDK:
    def __init__(self):
        self.session = FakeLink()
        self._reply_waits = {}
        self.sends = []

    def _routable(self):
        return self.session

    async def _handle_local(self, reader, writer):
        raise NotImplementedError      # the wrapper only looks whether the SDK has it

    async def _local_request(self, line):
        req = json.loads(line)
        if not req.get('message'):
            return dict(ok=False)

        async def send():
            self.sends.append(req)
            self.session.events.put_nowait('final')
        return await self._send_and_wait(self.session, send, req.get('session_id'), 1)

    async def _send_and_wait(self, session, send, session_id, wait_s):
        opened = asyncio.Event()
        async with contextlib.aclosing(session.subscribe_chat(session_id, opened=opened)) as stream:
            first = asyncio.create_task(stream.__anext__())
            await asyncio.wait_for(opened.wait(), wait_s)
            await send()
            return await asyncio.wait_for(first, wait_s)


class VoiceWait(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = factory(FakeSDK)()
        self.key = dict(thinksmart_voice='a'*32)

    async def request(self, **d):
        return await self.server._local_request(json.dumps(d).encode())

    async def prepare(self):
        self.assertEqual(await self.request(op='prepare_voice', **self.key), dict(ok=True))
        chat = self.server._voice_chat
        self.addCleanup(chat.close)
        await asyncio.wait_for(chat.opened.wait(), 1)
        return chat

    async def test_main_chat_only_once_and_no_old_events(self):
        chat = await self.prepare()
        self.assertFalse((await self.request(op='prepare_voice', **self.key))['ok'])
        self.assertFalse(self.server.sends)
        self.server.session.events.put_nowait('old')
        await asyncio.sleep(0)
        self.assertEqual(await self.request(message='question', **self.key), 'final')
        self.assertEqual(self.server.sends, [dict(message='question')])
        await asyncio.sleep(0)
        self.assertEqual(self.server.session.starts, 1)
        self.assertEqual(self.server.session.active, 0)
        self.assertTrue(chat.task.done())
        self.assertIsNone(self.server._voice_chat)

    async def test_expiry_and_lost_link_fall_back_before_send(self):
        for expire in (False, True):
            chat = await self.prepare()
            if expire:
                chat.close()
            else:
                self.server.session.events.put_nowait(None)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertIsNone(self.server._voice_chat)
            self.assertEqual(await self.request(message='question', **self.key), 'final')
        self.assertEqual(len(self.server.sends), 2)

    async def test_changed_pairing_and_busy_chat(self):
        self.server._reply_waits[''] = (object(), 1)
        self.assertFalse((await self.request(op='prepare_voice', **self.key))['ok'])
        self.server._reply_waits.clear()
        await self.prepare()
        old, self.server.session = self.server.session, FakeLink()
        self.assertEqual(await self.request(message='question', **self.key), 'final')
        self.assertFalse(old.active)
        self.assertEqual(self.server.session.starts, 1)

    def test_unrecognised_sdk_keeps_original(self):
        self.assertIs(factory(object), object)


class VoiceTicket(unittest.IsolatedAsyncioTestCase):
    async def test_one_shot_context_propagates_only_to_its_task(self):
        from contextvars import ContextVar
        import tempfile
        import uuid
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'chat.sock')
            packets = []
            prepared = asyncio.Event()

            async def serve(r, w):
                try:
                    obj = json.loads(await r.readline())
                    packets.append(obj)
                    w.write(b'{"ok":true}\n')
                    await w.drain()
                    if obj.get('op') == 'prepare_voice':
                        prepared.set()
                finally:
                    w.close()

            ns = isolated('agent/muse_bridge.py',
                          ['prepare_voice_turn', '_open_voice_subscription', 'send_chat_message_async'],
                          contextlib=contextlib, uuid=uuid, muse_allowed_for_conn=lambda conn: conn,
                          _voice_ticket=ContextVar('test', default=None), _preparing=set(), sock_path=lambda: path)
            async with await asyncio.start_unix_server(serve, path):
                send = ns['send_chat_message_async']
                with ns['prepare_voice_turn'](True):
                    await asyncio.wait_for(prepared.wait(), 1)
                    child = asyncio.create_task(send('first', 2))
                await child
                with ns['prepare_voice_turn'](False):
                    await send('second', 2)
            self.assertEqual(len(packets), 3)
            self.assertEqual(set(packets[0]), {'op', 'thinksmart_voice'})
            self.assertEqual(packets[0]['thinksmart_voice'], packets[1]['thinksmart_voice'])
            self.assertEqual(packets[2], {'message': 'second', 'wait': 2})


class PrefixGuard(unittest.IsolatedAsyncioTestCase):
    async def test_ack_bound_plain_prefix_at_most_once(self):
        server = factory(FakeSDK)()
        await server._local_request(json.dumps(dict(op='prepare_voice', thinksmart_voice='a'*32)).encode())
        chat = server._voice_chat
        self.addCleanup(chat.close)
        await asyncio.wait_for(chat.opened.wait(), 1)
        writer = Mock()
        writer.is_closing.return_value = False
        reply = SimpleNamespace(done=False, bound=False, streamed='土星是')
        turn = SimpleNamespace(acknowledged=True, session_id='s', replies={'id': reply})
        reader = SimpleNamespace(turn=turn, after_note=True)
        chat.reader, chat.output = reader, writer
        chat.offer_prefix()
        writer.write.assert_not_called()
        reply.streamed += '一颗行星，不能包含下一段。'
        chat.offer_prefix()
        writer.write.assert_called_once()
        self.assertEqual(json.loads(writer.write.call_args.args[0]), {'thinksmart_prefix': '土星是一颗行星，'})
        self.assertIsNone(chat.output)
        writer.reset_mock()
        for first in ['https://example.com', '这段含有123', '***code', '一'*40, '句子前半段']:
            reply.streamed = first
            chat.reader, chat.output = reader, writer
            chat.offer_prefix()
            writer.write.assert_not_called()
        for bad in ('unacknowledged', 'unrelated', 'done', 'nochat', 'multi'):
            reply.streamed = '这段不可以合成。'
            chat.reader, chat.output = reader, writer
            reader.after_note = bad != 'unrelated'
            turn.acknowledged = bad != 'unacknowledged'
            reply.done = bad == 'done'
            turn.session_id = '' if bad == 'nochat' else 's'
            if bad == 'multi':
                turn.replies['other'] = reply
            chat.offer_prefix()
            writer.write.assert_not_called()

    async def test_prefix_is_not_a_reply_even_if_final_never_comes(self):
        from contextvars import ContextVar
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'muse.sock')
            ns = isolated('agent/muse_bridge.py', ['send_chat_message_async'],
                          contextlib=contextlib, _voice_ticket=ContextVar('t', default='a'*32))
            final = dict(ok=True, reply='最后答复。')
            async def serve(r, w):
                try:
                    request = json.loads(await r.readline())
                    if request.get('thinksmart_preview'):
                        w.write(json.dumps(dict(thinksmart_prefix='一颗行星。')).encode()+b'\n')
                    if request['message'] != 'lost':
                        w.write(json.dumps(final).encode()+b'\n')
                    await w.drain()
                finally:
                    w.close()

            async with await asyncio.start_unix_server(serve, path):
                for which in ['ok','lost','callback-error']:
                    callback = Mock(side_effect=ValueError if which == 'callback-error' else None)
                    result = await ns['send_chat_message_async'](which, 1, path=path, on_prefix=callback)
                    callback.assert_called_once_with('一颗行星。')
                    if which == 'lost':
                        self.assertFalse(result['ok'])
                    else:
                        self.assertEqual(result, final)

    def test_preview_requires_same_turn_text_voice_url_and_live_stream(self):
        ns = isolated('providers/tts/index_stream.py', ['_take_preview'],
                      time=SimpleNamespace(monotonic=lambda: 1), logger=Mock(), TAG='test')
        for case in ('ok','turn','abort','text','voice','url','error','empty'):
            resp = Mock()
            resp.content.exception.return_value = case == 'error'
            resp.content.at_eof.return_value = case == 'empty'
            item = SimpleNamespace(sentence_id='a', created=0.8)
            tts = SimpleNamespace(_preview=(item, '土星是一颗行星，', 'url', 'v', resp),
                                  api_url='other' if case == 'url' else 'url',
                                  _preview_valid=lambda _: case != 'abort')
            payload = dict(text='最后的文字。' if case == 'text' else '土星是一颗行星，',
                           character='new' if case == 'voice' else 'v')
            got = ns['_take_preview'](tts, 'b' if case == 'turn' else 'a', payload)
            self.assertIs(got, resp if case == 'ok' else None, case)
            self.assertEqual(resp.close.call_count, int(case != 'ok'), case)
            self.assertIsNone(ns['_take_preview'](tts, 'a', payload))
