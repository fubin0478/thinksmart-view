#!/opt/thinksmart/client/current/.venv/bin/python
"""2026-12-22 Claude（r104）：Muse 深度检查补上的漏洞。

- 手机 Muse 的每条指令都拿到完整的 JSON 回答。以前一被拒绝就只剩一句 "exited with 1"。
- 回答不超过 SDK 的 96 KB；照片、录音、线路延迟先缩小再放进去。
- 「家里的资料」没有那个文件夹时说清楚，后台可以直接新建。
- 只说一次的汇报（漏响闹钟、卡片按钮）在 Muse 连不上时先留着，连上再补。
- 重启后还记得没结束的服务器告警；监控自己没有新数据时不说「已恢复」。
- 打卡里的人用哪种叫法都认得；查聊天记录的关键词搜全部；关着的 NAS 不再拖慢搜歌。
- 配对失败、云端休眠都说中文；每条手机指令在日志里留一行，不写内容。

全部用假数据，不碰设备和网络。
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import test_muse_family as fam  # noqa: E402
import test_r70_muse_linkage_claude_20261214 as r70  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
import thinksmart_muse_ops as ops  # noqa: E402
import thinksmart_subsonic as sub  # noqa: E402
from thinksmart_client import muse_api, muse_family, muse_hook_handlers as mhh, muse_proactive  # noqa: E402

try:
    from PIL import Image
except ImportError:
    Image = None

lib, family = fam.lib, fam.f
SDK_LIMIT = 96 * 1024
HOUSE = ('爸爸', '妈妈', '小一', '小二')      # 留言板上的称呼，孩子的是假名
load = r70._load_mod


class Answers(unittest.TestCase):
    def setUp(self):
        self.hook = load('muse_hook_r104', r70.SYS_BIN / 'thinksmart-muse-hook')

    def run_cmd(self, handler):
        out = io.StringIO()
        with mock.patch.dict(self.hook._SUBCMDS, {'card': handler}), mock.patch.object(self.hook, '_plugin_enabled', return_value=True), \
                mock.patch.object(self.hook, '_read_stdin_json', return_value={}), contextlib.redirect_stdout(out):
            rc = self.hook.main(['card'])
        return rc, out.getvalue().strip()

    def test_a_refusal_reaches_muse_whole(self):
        no = {'ok': False, 'error': '找到 2 条，请选一条', 'need_confirm': True, 'matches': [{'id': 1}, {'id': 2}]}
        rc, text = self.run_cmd(lambda _p: (1, dict(no)))
        self.assertEqual((rc, json.loads(text)), (0, no))

        def broken(_p):
            raise RuntimeError('boom')
        rc, text = self.run_cmd(broken)
        self.assertEqual((rc, json.loads(text)['ok']), (0, False))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.hook.main(['no-such-command']), 2)

    def test_the_reason_is_not_filtered_out(self):
        reply = {'ok': False, 'error': '这台主机没有登记', 'host': 'nas', 'reason': 'unknown_host', 'secret_debug': 'x'}
        with mock.patch.object(self.hook, '_post_local_json', return_value=(404, dict(reply))):
            _, out = self.hook._post_hook_endpoint('/api/muse/hook/ops/ssh', {})
        self.assertEqual((out['host'], out['reason']), ('nas', 'unknown_host'))
        self.assertNotIn('secret_debug', out)

    def test_a_long_answer_stays_readable(self):
        small = {'ok': True, 'text': '好的'}
        self.assertEqual(json.loads(self.run_cmd(lambda _p: (0, dict(small)))[1]), small)
        for name, big in {
            'text': {'ok': True, 'text': '长' * 60_000},
            'picture': {'ok': True, 'path': '/snaps/a.jpg', 'image_base64': 'A' * 200_000},
            'list': {'ok': True, 'data': {'items': [{'title': '字' * 40}] * 3000}},
            'many keys': {'ok': True, **{f'k{i}': '字' * 30 for i in range(4000)}},
        }.items():
            with self.subTest(name):
                rc, text = self.run_cmd(lambda _p, big=big: (0, big))
                self.assertEqual(rc, 0)
                self.assertLessEqual(len(json.dumps(text)) - 2, SDK_LIMIT)   # SDK 就是这么量的
                got = json.loads(text)
                self.assertTrue(got['ok'] and got['truncated'])
                if name == 'picture':
                    self.assertEqual(got['path'], '/snaps/a.jpg')
                    self.assertNotIn('image_base64', got)

    @unittest.skipUnless(r70.IS_REPO, '说明书两份都在仓库里')
    def test_both_guides_explain_the_answers(self):
        for p in ('configs/etc/musegadget/device_guide.md', 'hardware/sd-x501f/etc/musegadget/device_guide.md'):
            text = (r70.DEV_DIR / p).read_text(encoding='utf-8')
            self.assertLessEqual(len(text.encode()), 4096, p)      # 超过一点，SDK 就整份不发
            for word in ('`ok: false`', '`need_confirm`', '`confirm: true`', '`matches`', '`file.read`', '`truncated: true`'):
                self.assertIn(word, text, p)

    def test_the_ssh_answer_can_arrive_before_muse_gives_up(self):
        waits = []
        with mock.patch.object(self.hook, '_post_hook_endpoint', side_effect=lambda _path, _p, timeout=10.0: waits.append(timeout) or (0, {'ok': True})):
            self.hook._SUBCMDS['ops_ssh']({'action': 'status', 'host': 'nas'})
        limit = json.loads((r70.COMMANDS_D / 'thinksmart.ops.ssh.json').read_text(encoding='utf-8'))['timeout_ms'] / 1000
        self.assertLess(waits[0], limit)
        self.assertGreater(waits[0], 34)


class Library(fam.Base, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.st.configure(dict(library=True), lib.binding())

        def ask(req):           # 真机上由 root 的小服务代读，这里直接读临时目录
            try:
                return lib.scan_files(lib.ws.Files(lib.ws.LOCAL_ROOT), req['folder'], req['known'], req.get('make') is True)
            except lib.FolderMissing:
                return dict(ok=False, missing=True)
        self.enterContext(mock.patch.object(lib, 'local_read', side_effect=ask))
        lib.ws.LOCAL_ROOT.mkdir(parents=True, exist_ok=True)

    def test_a_missing_folder_is_named_and_can_be_made(self):
        with self.assertRaisesRegex(family.FamilyError, '还没有「知识库」'):
            lib.refresh(self.st)
        info = self.st.library_info()
        self.assertTrue(info['missing'])
        with self.assertRaisesRegex(family.FamilyError, '还没有「知识库」'):    # 手机来问，也说真正的原因
            lib.search(self.st, '保修')
        self.st.request_scan(make_folder=True)
        self.assertEqual(lib.refresh(self.st)['count'], 0)
        self.assertTrue((lib.ws.LOCAL_ROOT / '知识库').is_dir())
        self.assertNotIn('missing', self.st.library_info())
        with mock.patch.object(lib, 'make_folder', side_effect=AssertionError):        # 只在点了按钮那一次新建
            lib.refresh(self.st)

    def test_other_reasons_are_kept_too(self):
        for exc, text in ((lib.ws.StorageError('NAS 拒绝访问'), 'NAS 拒绝访问'), (OSError('/private/path'), '资料源不可用，请检查目录或网络')):
            with self.assertRaises(family.FamilyError):
                lib.refresh(self.st, reader=mock.Mock(side_effect=exc))
            self.assertEqual(self.st.library_info()['error'], text)

    def runtime(self):
        return muse_family.FamilyRuntime(None, lambda: True, lambda _k: True, mock.AsyncMock(return_value=web.json_response({'brief': {}})),
                                         mock.AsyncMock(side_effect=OSError), mock.AsyncMock(return_value=''), store=self.st)

    def test_the_same_trouble_is_logged_once(self):
        rt, turns = self.runtime(), []

        async def tired():
            raise family.FamilyError('没有文件夹')

        async def nap(_s):
            turns.append(1)
            if len(turns) > 6:
                raise asyncio.CancelledError
        with mock.patch.object(muse_family.asyncio, 'sleep', nap), self.assertLogs(muse_family.log, 'WARNING') as logs:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(rt.loop(tired, 1))
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn('文件夹', logs.output[0])

    def test_a_brief_that_could_not_be_shown_comes_again(self):
        self.st.configure(dict(self.cfg, morning='08:00'), ('local', 'local'))
        rt = self.runtime()
        with mock.patch.object(muse_api, '_client_busy_for_speak', return_value=False):
            with self.assertRaises(OSError):
                asyncio.run(rt.tick(fam.NOW))
            self.assertEqual(self.st.scheduled(self.st.settings(), fam.NOW), 'morning')
            rt.publish = mock.AsyncMock(return_value=web.json_response({'logged': True, 'id': '1'}))
            asyncio.run(rt.tick(fam.NOW))
        self.assertEqual(self.st.scheduled(self.st.settings(), fam.NOW), '')


class Media(unittest.IsolatedAsyncioTestCase):
    @unittest.skipIf(Image is None, '需要 Pillow')
    async def test_a_picture_fits_into_the_answer(self):
        buf = io.BytesIO()
        Image.effect_noise((1280, 960), 60).convert('RGB').save(buf, 'JPEG', quality=80)
        big = buf.getvalue()
        self.assertGreater(len(big), ops.MAX_INLINE_BYTES)
        for room in (ops.MAX_INLINE_BYTES, ops.MAX_INLINE_BYTES // 3):
            entry = {'path': '/snaps/a.jpg'}
            await ops._inline_picture(entry, big, room)
            raw = base64.b64decode(entry['image_base64'])
            self.assertLessEqual(len(raw), room)
            self.assertLess(Image.open(io.BytesIO(raw)).width, 1280)
            self.assertIn('缩小版', entry['image_note'])
            self.assertIn('file.read', entry['image_note'])
        entry = {}
        await ops._inline_picture(entry, big, 300)
        self.assertNotIn('image_base64', entry)
        self.assertNotIn('path', entry['image_note'])          # 没存文件，就别叫人去读
        entry = {}
        await ops._inline_picture(entry, b'small', ops.MAX_INLINE_BYTES)
        self.assertEqual(entry, {'image_base64': base64.b64encode(b'small').decode(), 'mime': 'image/jpeg'})

    async def test_a_recording_fits_into_the_answer(self):
        async def mic(req):
            ws = web.WebSocketResponse()
            await ws.prepare(req)
            await ws.receive()
            for _ in range(8):
                await ws.send_bytes(b'\x02' + b'\x10\x01' * 8000)
            await asyncio.sleep(1.2)
            await ws.send_bytes(b'\x02' + b'\x10\x01' * 8000)
            return ws
        app = web.Application()
        app.router.add_get('/ws', mic)
        async with TestServer(app) as srv:
            url = f'http://127.0.0.1:{srv.port}/ws'
            for mp3, want in ((b'ID3 small', 'audio/mpeg'), (b'', None)):
                with mock.patch.object(ops, '_speech_mp3', mock.AsyncMock(return_value=mp3)):
                    st, out = await ops.capture_mic_audio(duration_s=1, save_file=False, include_base64=True, intercom_ws=url)
                self.assertEqual(st, 200, out)
                self.assertEqual(out.get('audio_mime'), want)
                if want:
                    self.assertEqual(base64.b64decode(out['audio_base64']), mp3)
                else:
                    self.assertTrue(out['audio_base64_omitted'])


class Lookups(unittest.TestCase):
    def test_line_delay_is_numbers_not_curves(self):
        curve = [[1, 40.0]] * 3000
        line = {'name': '电信', 'status': 'ok', 'latest_ms': 41, 'loss_pct': 0, 'points': curve, 'win': {'6h': {'avg': 42, 'max': 90, 'loss': 1, 'points': curve}}}
        _, out = ops.format_monitor_nodes({'servers': [{'id': 1, 'name': '一号机', 'alive': True}]}, latency_data={'1': {'carriers': [line], 'updated_at': 5}})
        got = out['latency']['1']
        self.assertEqual((got['node'], got['lines'][0]['latest_ms'], got['lines'][0]['6h']), ('一号机', 41, {'avg_ms': 42, 'max_ms': 90, 'loss_pct': 1}))
        self.assertLess(len(json.dumps(out)), 3000)

    def test_a_keyword_is_looked_for_in_everything_kept(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'chat.db'
            with contextlib.closing(sqlite3.connect(db)) as con, con:
                con.execute('CREATE TABLE messages (id INTEGER PRIMARY KEY, device TEXT, model TEXT, role TEXT, content TEXT, tool_calls TEXT, created REAL)')
                con.executemany('INSERT INTO messages (device, model, role, content, created) VALUES (?,?,?,?,?)',
                                [('d', 'm', 'user', f'第{i}句' + ('，说到游泳' if i in (3, 5, 900) else ''), float(i)) for i in range(1000)])

            def ask(**kw):
                st, out = ops.xiaozhi_memory_action({'action': 'history', **kw}, db_path=db, audit_file=Path(td) / 'a.log')
                self.assertEqual(st, 200, out)
                rows = next(v for v in out.values() if isinstance(v, list) and v and isinstance(v[0], dict) and 'text' in v[0])
                return [int(re.search(r'\d+', r['text'])[0]) for r in rows]
            self.assertEqual(ask(query='游泳', limit=10), [3, 5, 900])
            self.assertEqual(ask(query='游泳', limit=2), [5, 900])
            self.assertEqual(ask(limit=3), [997, 998, 999])


class Commands(unittest.IsolatedAsyncioTestCase):
    def setUp(self):         # 在大屏上跑这份测试时，也不碰真的收件箱
        td = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': f'{td}/inbox.json'}))

    def test_a_switched_off_server_is_waited_for_once(self):
        now, waits, up = [1000.0], [], [False]

        def server(_sub, _q, _limit=30, _offset=0, timeout=5.0, **_kw):
            waits.append(timeout)
            if up[0]:
                return [{'title': '歌'}], None
            now[0] += timeout
            return [], 'timed out'
        for proto, second in (('subsonic', 1.5), ('smb', 5.5)):
            cfg = {proto: {'enabled': True, 'url': 'smb://192.168.1.10/m' if proto == 'smb' else 'http://192.168.1.10:4533', 'username': 'demo', 'password': 'x', 'protocol': proto}}
            sub.clear_caches()
            waits.clear()
            up[0] = False
            with mock.patch.object(sub, 'search_songs_checked', side_effect=server), mock.patch.object(sub.time, 'monotonic', side_effect=lambda: now[0]):
                find = lambda: sub.search_songs(cfg, '歌', 8, 0, 5.5, source=proto)      # noqa: E731
                find()
                self.assertTrue(sub.is_away(cfg, source=proto))
                find()
                now[0] += 1900        # 半小时后再认真等一次
                find()
                up[0] = True
                self.assertEqual(len(find()), 1)
                self.assertFalse(sub.is_away(cfg, source=proto))
                find()
            self.assertEqual(waits, [5.5, second, 5.5, second, 5.5], proto)
        sub.clear_caches()

    async def hook_app(self, client=None, **kw):
        app = web.Application(**kw)
        mhh.register_hook_routes(app, client or r70.FakeClient(), get_plugins=lambda: types.SimpleNamespace(is_plugin_enabled=lambda _x: True),
                                 get_policy=lambda: types.SimpleNamespace(is_allowed=lambda _k: True), create_alarm_fn=None)
        cli = TestClient(TestServer(app))
        await cli.start_server()
        self.addAsyncCleanup(cli.close)
        return cli

    async def test_muse_hears_which_music_source_is_away(self):
        asked = []

        async def music(req):
            asked.append(req.path_qs)
            if req.path == '/api/music/search':
                return web.json_response({'ok': True, 'tracks': [{'title': '歌'}], 'away': ['客厅NAS']})
            nas = {'subsonic': {'active': True, 'ok': False, 'name': '客厅NAS', 'error': '连接超时', 'playlists': []},
                   'fnmusic': {'active': True, 'ok': True, 'name': '飞牛音乐', 'playlists': []}}
            return web.json_response({'ok': True, 'playlists': [], 'nas_sources': nas, 'albums': []})
        app = web.Application()
        app.router.add_route('*', '/{any:.*}', music)
        async with TestServer(app) as srv:
            with mock.patch.dict(os.environ, {'THINKSMART_QQMUSIC_URL': f'http://127.0.0.1:{srv.port}'}):
                cli = await self.hook_app()
                r = await (await cli.post('/music/library', json={'action': 'search', 'query': '歌'})).json()
                self.assertEqual((r['count'], '客厅NAS' in r['note']), (1, True))
                r = await (await cli.post('/music/library', json={'action': 'playlists'})).json()
        self.assertIn('客厅NAS」：连接超时', r['note'])
        # 没回应的那台不再问第二遍
        self.assertEqual([re.search(r'source=(\w+)', p)[1] for p in asked if '/albums?' in p], ['fnmusic'])

    async def test_checkins_know_people_by_every_name(self):
        store = {'messages': [], 'countdowns': [], 'kids': [], 'checkins': [
            {'id': 'c1', 'title': '维生素', 'who': '大宝', 'cat': 'vit', 'times': ['08:00'], 'enabled': True, 'active_today': True},
            {'id': 'c2', 'title': '钙片', 'who': '二宝', 'cat': 'vit', 'times': ['08:00'], 'enabled': True, 'active_today': True}]}
        fc = r70.FakeClient()
        async with TestServer(r70._mock_home(store, fc)) as home:
            with mock.patch.dict(os.environ, {'THINKSMART_HOME_URL': f'http://127.0.0.1:{home.port}'}), mock.patch.object(mhh._bridge, '_FAMILY', HOUSE):
                cli = await self.hook_app(fc)

                async def ask(**kw):
                    return await (await cli.post('/home/checkin', json=kw)).json()
                for who in ('小一', '大宝', '老大', 'kid1'):
                    r = await ask(action='list', who=who)
                    self.assertEqual([x['id'] for x in r['items']], ['c1'], who)
                self.assertTrue((await ask(action='create', title='跳绳', who='小二'))['ok'])
                self.assertEqual(store['calls'][-1][1]['who'], '二宝')         # 打卡页上就叫这个
                self.assertTrue((await ask(action='create', title='散步', who='奶奶'))['ok'])
                self.assertEqual(store['calls'][-1][1]['who'], '奶奶')
                r = await ask(action='punch', who='小一')
                self.assertTrue(r['ok'], r)
                self.assertEqual(store['calls'][-1][1]['id'], 'c1')

    async def test_a_command_leaves_one_line_without_its_content(self):
        self.assertIn('middlewares=[muse_hook_handlers.log_command]', (Path(mhh.__file__).parent / 'web.py').read_text(encoding='utf-8'))
        cli = await self.hook_app(middlewares=[mhh.log_command])
        with mock.patch.dict(os.environ, {'THINKSMART_HOME_URL': 'http://127.0.0.1:9'}), self.assertLogs(mhh.log, 'INFO') as logs:
            await cli.post('/home/message', json={'action': 'send', 'text': '家里的私事', 'who': '妈妈'})
            await cli.post('/home/message', json={'action': '私事 https://x.test'})
        lines = [x for x in logs.output if 'muse command' in x]
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r'/home/message send: \d{3}, \d+\.\d s')
        self.assertNotIn('私事', ''.join(lines))


class Reports(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.dir / 'sent.json'
        self.enterContext(mock.patch.dict(os.environ, {'THINKSMART_MUSE_PROACTIVE_SENT': str(self.file)}))
        self.enterContext(mock.patch.object(muse_proactive.plugins, 'is_plugin_enabled', return_value=True))
        self.enterContext(mock.patch.object(muse_api, 'probe_muse', return_value={'connected': True}))
        self.answer, self.said = (200, {'ok': True}), []

        async def push(_client, text, **kw):
            self.said.append(text)
            return self.answer
        self.enterContext(mock.patch.object(muse_api, 'push_report', side_effect=push))

    def reporter(self, **policy):
        rep = muse_proactive.MuseProactiveReporter(types.SimpleNamespace())
        rep._policy_cfg = lambda: {'enabled': False, 'missed_alarm': True, 'server_offline': True, **policy}
        return rep

    async def test_a_missed_alarm_waits_for_muse(self):
        self.answer = (503, {'ok': False})
        rep = self.reporter(enabled=True)
        self.assertFalse(await rep.notify_missed_alarm([{'id': 1, 'label': '出门', 'when': '07:20'}], time.time()))
        rep = self.reporter()                   # 期间客户端重启过
        self.answer = (200, {'ok': True})
        self.said.clear()
        await rep.poll_once()
        self.assertEqual(len(self.said), 1)
        self.assertRegex(self.said[0], r'现在补上：(昨天 )?\d\d:\d\d .*「07:20 出门」')
        self.assertNotIn('刚才', self.said[0])
        await rep.poll_once()
        self.assertEqual(len(self.said), 1)
        self.assertNotIn('_late', self.file.read_text())

    async def test_what_is_kept_and_what_is_not(self):
        rep = self.reporter()
        for answer, kept in (((409, {'disabled': True}), 0), ((400, {}), 0), ((409, {}), 1), ((502, {}), 2), ((504, {}), 3)):
            self.answer = answer
            self.assertFalse(await rep.push_or_keep('卡片回复', category='card_action'))
            self.assertEqual(len(rep._late), kept, answer)
        for i in range(20):
            await rep.push_or_keep(f'第{i}条' + '字' * 80, category='card_action')
        self.assertEqual([m['text'][:3] for m in (rep._late[0], rep._late[-1])], ['第12', '第19'])
        rep._late[0]['at'] = time.time() - 13 * 3600       # 太久的不再补
        self.said.clear()
        self.answer = (200, {})
        self.assertEqual(await rep.flush_late(), 7)
        self.assertEqual(rep._late, [])
        self.assertLess(len(self.said), 7)
        self.assertLessEqual(max(map(len, self.said)), 360)

    async def test_no_hammering_while_muse_does_not_take_it(self):
        self.answer = (502, {})
        rep = self.reporter()
        await rep.push_or_keep('卡片回复', category='card_action')
        self.said.clear()
        for _ in range(30):
            await rep.poll_once()
        self.assertLess(len(self.said), 6)
        self.assertEqual(len(rep._late), 1)

    async def test_an_open_server_alarm_survives_a_restart(self):
        badge = {'ok': True, 'bad': True, 'text': '1离线', 'offline_names': ['一号机'], 'alert_kind': 'offline', 'probe_fresh': True}

        async def poll():
            rep = self.reporter(enabled=True)
            rep._fetch_json = mock.AsyncMock(return_value=badge)
            for name in ('check_overdue_checkins', 'check_late_night_light'):
                setattr(rep, name, mock.AsyncMock(return_value=0))
            self.said.clear()
            await rep.poll_once()
            await rep.aclose()
            return self.said
        self.assertIn('一号机', (await poll())[0])
        self.assertEqual(await poll(), [])                      # 重启后不重复报
        badge.update(bad=False, text='', offline_names=[], alert_kind='none', probe_fresh=False)
        self.assertEqual(await poll(), [])                      # 监控自己还没有数据，不算恢复
        badge.update(probe_fresh=True)
        self.assertEqual(await poll(), ['服务器监控已恢复正常。'])
        self.assertEqual(await poll(), [])

    async def test_an_open_kuma_alarm_survives_a_restart_too(self):
        if not hasattr(self.reporter(), '_kuma_alarm'):
            self.skipTest('这一份没有 Kuma 监控')
        badge = {'ok': True, 'bad': True, 'text': '1异常', 'alert_kind': 'kuma', 'kuma_instance': '7', 'kuma_status': {'a': 0, 'b': 1}, 'offline_names': [], 'probe_fresh': True}

        async def poll():
            rep = self.reporter(enabled=True)
            rep._fetch_json = mock.AsyncMock(return_value=badge)
            self.said.clear()
            with mock.patch.object(muse_proactive.plugins, 'is_plugin_enabled', side_effect=lambda x: x in ('muse', 'monitor')):
                await rep.poll_once()
            await rep.aclose()
            return self.said
        self.assertIn('Kuma', (await poll())[0])
        badge.update(bad=False, text='', kuma_status={'a': 3, 'b': 1})
        self.assertEqual(await poll(), [])                      # 暂停不算恢复
        badge.update(kuma_status={'a': 1, 'b': 1})
        self.assertEqual(await poll(), ['此前异常的 Kuma 服务已恢复。'])

    async def test_a_tapped_card_button_is_not_lost(self):
        self.answer = (503, {})
        rep = self.reporter()
        client = types.SimpleNamespace(_muse_proactive=rep)
        box = self.dir / 'inbox.json'
        with mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': str(box)}):
            row = muse_api.append_inbox({'role': 'assistant', 'text': '买菜', 'status': 'card', 'card': {
                'title': '买菜', 'body': '现在去吗？', 'actions': [{'id': 'yes', 'label': '去'}]}})
            st, out = await mhh.execute_card_action(client, str(row['id']), 'yes', inbox_path=box)
            self.assertEqual(st, 200, out)
            for _ in range(50):
                if rep._late:
                    break
                await asyncio.sleep(0.01)
        self.assertIn('去', rep._late[0]['text'])


class Wording(unittest.TestCase):
    def test_a_sleeping_cloud_is_not_called_a_bad_token(self):
        voice = load('muse_voice_r104', r70.SYS_SBIN / 'thinksmart-muse-voice')
        for raw in ('HTTP 401 Unauthorized', 'device token refused', 'VM lookup failed: HTTP 401'):
            for text in (muse_api._friendly_muse_error(raw), voice._friendly_error(ConnectionError(raw))):
                self.assertIn('打开手机上的 Muse App', text, raw)
        self.assertIn('SDK Token', muse_api._friendly_muse_error('invalid SDK token'))
        self.assertIn('配对', voice._friendly_error(RuntimeError('not paired')))

    def test_pairing_trouble_in_plain_chinese(self):
        ctl = load('muse_ctl_r104', r70.SYS_SBIN / 'thinksmart-muse-ctl')
        for raw, word in {
            "Can't pair: the SDK token is not valid.": 'SDK Token',
            'No Bluetooth adapter found; pairing needs Bluetooth LE.': '蓝牙',
            'device token check failed (HTTP 403, 1 VMs)': '删掉这台设备',
            'provisioning failed: connection timed out': '网络',
            'exit 3': '再试一次',
        }.items():
            text = ctl._pair_failure(raw)
            self.assertIn(word, text, raw)
            self.assertNotRegex(text.replace('SDK Token', '').replace('Muse App', '').replace('gadgets.muse.ai', '').replace('Muse', ''), r'[A-Za-z]{3,}')
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {'THINKSMART_MUSE_STATE_DIR': td}):
            token, pair = Path(td) / 'sdk_token', Path(td) / 'pairing.json'
            self.assertIsNone(ctl._token_in_use(True))
            token.write_text('mgst_abcdefgh1234\n')
            for hint, want in (('mgst_abcdefg', True), ('mgst_zzzzzzz', False), ('none', False), (None, None)):
                pair.write_text(json.dumps({'sdk_token_hint': hint}))
                self.assertIs(ctl._token_in_use(True), want, hint)
            self.assertIsNone(ctl._token_in_use(False))


if __name__ == '__main__':
    unittest.main()
