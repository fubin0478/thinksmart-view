"""Offline phone-card round trips using a private hook, workspace and home inbox."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

DEVICE = Path(__file__).resolve().parents[1]
REPO = (DEVICE / 'home/thinksmart-home.py').is_file()
BIN = DEVICE / 'system/bin' if REPO else Path('/usr/local/bin')
CLIENT = DEVICE / 'xiaozhi-client' if REPO else Path('/opt/thinksmart/client/current')
HOME = DEVICE / 'home/web' if REPO else Path('/usr/local/share/thinksmart-home')
sys.path[:0] = [str(BIN), str(CLIENT)]
import thinksmart_muse_storage as ws
import thinksmart_muse_policy as policy

try:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:
    web = None
try:
    from PIL import Image
except ImportError:
    Image = None


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


@unittest.skipUnless(web, 'requires aiohttp')
class PhoneCards(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from thinksmart_client import muse_api, muse_hook_handlers
        cls.handlers = muse_hook_handlers
        cls.api = muse_api
        cls.cmd = load('test_muse_phone_cmd', BIN / 'thinksmart-muse-hook')
        cls.home = load('test_muse_phone_home', (DEVICE / 'home' if REPO else BIN) / 'thinksmart-home.py')

    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.inbox = self.root / 'inbox.json'
        self.enterContext(mock.patch.dict(os.environ, THINKSMART_MUSE_INBOX=str(self.inbox),
                                          THINKSMART_CLIENT_HTTP='', HOME=str(self.root),
                                          THINKSMART_MUSE_SOCK=str(self.root/'muse.sock')))
        self.enterContext(mock.patch.multiple(ws, LOCAL_ROOT=self.root/'workspace', CONFIG=self.root/'config.json'))
        self.enterContext(mock.patch.object(self.cmd, 'DEFAULT_HOOK_SOCK', str(self.root/'hook.sock')))
        self.enterContext(mock.patch.object(self.api, '_POLICY_MOD', policy))
        self.perms = {'storage_read', 'storage_write', 'notify_card'}
        self.enterContext(mock.patch.object(policy, 'is_allowed', side_effect=self.perms.__contains__))
        self.evaluate_dnd = policy.evaluate_dnd
        self.dnd = self.enterContext(mock.patch.object(policy, 'evaluate_dnd', return_value={'silent': False}))
        self.enterContext(mock.patch.object(self.api.plugins, 'is_plugin_enabled', return_value=True))
        self.requests = []
        self.tasks = []
        self.enterContext(mock.patch.object(self.api, 'track_bg_task', side_effect=self.track_task))
        peer = await asyncio.start_unix_server(self.receive_report, self.api.sock_path())
        self.addAsyncCleanup(peer.wait_closed)
        self.addCleanup(peer.close)
        self.client = SimpleNamespace(screen=mock.Mock(), events=mock.Mock())
        self.plugins = mock.Mock()
        self.plugins.is_plugin_enabled.side_effect = lambda pid: pid == 'muse'
        self.enterContext(mock.patch.object(self.home, '_ts_plugins', self.plugins))
        app = web.Application(client_max_size=65536)
        import thinksmart_muse_family as family
        self.enterContext(mock.patch.object(family, 'ROOT', self.root/'family'))
        self.runtime = self.handlers.register_hook_routes(app, self.client, get_plugins=lambda: self.plugins,
                                           get_policy=lambda: policy, create_alarm_fn=None)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.UnixSite(runner, self.cmd.DEFAULT_HOOK_SOCK).start()
        home = self.home.make_app(self.home.Inbox(self.root/'messages.json'),
                                  self.home.CountdownStore(self.root/'countdowns.json'))
        # Do not start photo sync, alarms or other background tasks.
        home.on_startup.clear()
        self.ui = await self.enterAsyncContext(TestClient(TestServer(home)))

    def track_task(self, coro):
        self.tasks.append(asyncio.create_task(coro))

    async def receive_report(self, reader, writer):
        self.requests.append(json.loads(await reader.readline()))
        writer.write(b'{"ok":true,"result":{"message_id":"test"}}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def get(self, path):
        return await self.ui.get(path, headers={'Host': '127.0.0.1:8095', 'Origin': 'http://127.0.0.1:8090'})

    async def pending(self):
        resp = await self.get('/api/home/inbox')
        self.assertEqual(resp.status, 200)
        return (await resp.json())['muse_pending_cards']

    async def send(self, **args):
        return await asyncio.to_thread(self.cmd._cmd_card, dict(title='周日', body='一起去**野餐**？', **args))

    async def store(self, **args):
        rc, data = await asyncio.to_thread(self.cmd._cmd_storage, args)
        self.assertEqual(rc, 0, data.get('error'))
        return data

    async def test_muse_desktop(self):
        self.perms.update({'home_read', 'home_write', 'notify_card'})
        desk = dict(action='desktop')
        self.assertEqual((await self.runtime.handle(desk)).status, 403)
        async def overview():
            res = await self.runtime.handle(desk, screen=True)
            self.assertEqual(res.status, 200, res.text)
            return json.loads(res.text)
        self.assertFalse((await overview())['tasks'])
        req = dict(action='desk_note', note='晚饭等我回来', hours=2)
        self.perms.discard('home_write')
        self.assertEqual((await self.runtime.handle(req)).status, 403)
        self.perms.add('home_write')
        for bad in (dict(hours=0), dict(hours=True), dict(note='长'*49), dict(hours=169)):
            self.assertEqual((await self.runtime.handle(req | bad)).status, 400)
        code, result = await asyncio.to_thread(self.cmd._cmd_family, req)
        self.assertEqual(code, 0, result)
        self.assertEqual((await overview())['note'], req['note'])
        st = self.runtime.store
        with st.db() as db:
            st.put(db, 'desk_note', dict(text='已过期', expires=1))
            st.put(db, 'receipts', [dict(state='pending', excerpt='私有文件')])
        st.change(dict(action='create', request_id='test-desktop-001', title='出门', pinned=True, items=['带伞']))
        data = await overview()
        self.assertFalse(data['note'])
        self.assertEqual(data['tasks'][0]['todo'], ['带伞'])
        self.assertEqual(data['pending'], 1)
        self.assertNotIn('私有文件', str(data))
        self.perms.discard('storage_read')
        self.assertEqual((await overview())['pending'], 0)
        self.perms.discard('home_read')
        self.assertEqual((await self.runtime.handle(desk, screen=True)).status, 403)

    @unittest.skipUnless(Image, 'requires Pillow')
    async def test_smart_notice_to_confirmed_checklist(self):
        import thinksmart_muse_inbox as box
        from thinksmart_muse_library import binding
        self.perms.update({'home_read','home_write'})
        self.runtime.store.configure({'library':True},binding())
        ws.LOCAL_ROOT.mkdir(exist_ok=True)
        def worker(src,req):
            self.assertEqual(src, 'local')
            return box.archive(ws.Files(ws.LOCAL_ROOT),req)
        req=dict(title='研学通知',body='时间：明天 09:35\n地点：学校东门\n请携带：水壶、雨衣、学生证',inbox=True)
        self.dnd.return_value={'silent':True,'in_window':True}
        with mock.patch.object(box, 'process',side_effect=worker):
            code,reply=await asyncio.to_thread(self.cmd._cmd_card,req)
            self.assertEqual(code,0,reply)
            self.assertTrue(reply['logged'])
            self.assertFalse(reply['spoken'])
            self.assertNotIn('学生证',str(reply))
            self.assertTrue((ws.LOCAL_ROOT/reply['path']).is_file())
            row=self.api.find_inbox_card(reply['id'])['card']
            self.assertEqual([x['label'] for x in row['actions']],['加入任务','设置提醒','仅保存'])
            self.assertEqual(self.runtime.store.tasks(),[])
            self.assertTrue((await asyncio.to_thread(self.cmd._cmd_card,req))[1]['duplicate'])
            meta=box.listing(self.runtime.store)[0]
            self.assertEqual(meta['items'],['水壶','雨衣','学生证'])
            confirm=dict(action='confirm_file',id=meta['id'],mode='task',title='出门',items=['水壶','学生证'])
            denied=await self.runtime.handle(confirm)
            self.assertEqual(denied.status,403)
            for _ in range(2):
                res=await self.runtime.handle(confirm,screen=True)
                self.assertEqual(res.status,200,res.text)
            self.assertEqual(len(self.runtime.store.tasks()),1)
            self.assertEqual(len(self.runtime.store.tasks()[0]['items']),2)
            self.assertIn('action_taken',self.api.find_inbox_card(reply['id'])['card'])
            self.assertFalse(self.requests)
            self.perms.remove('storage_write')
            self.assertNotEqual((await asyncio.to_thread(self.cmd._cmd_card,req))[0],0)

    async def test_image_to_inbox_and_preview(self):
        original = (HOME/'muse-avatar.jpg').read_bytes()
        status = await self.store(action='status')
        self.assertEqual(status['location'], 'local')
        for i in range(0, len(original), 4096):
            await self.store(action='append' if i else 'write', path='temp.part', offset=i,
                             content=base64.b64encode(original[i:i+4096]).decode(), encoding='base64')
        await self.store(action='move', path='temp.part', destination='图片.jpg', expected_size=len(original))
        rc, data = await self.send(attachment='图片.jpg', location='local', revision=status['revision'])
        self.assertEqual(rc, 0, data.get('error'))
        self.assertFalse(data['spoken'])
        self.assertEqual((ws.LOCAL_ROOT/'图片.jpg').read_bytes(), original)
        self.assertNotIn('preview_jpeg', self.inbox.read_text())
        item, = await self.pending()
        self.client.events.publish.assert_called_once_with('muse_card', {'id': item['id']})
        a = item['card']['attachment']
        self.assertEqual(a['size'], len(original))
        self.assertRegex(a['preview'], r'^[0-9a-f]{32}$')
        prefix = '/api/home/muse/preview/'
        url = prefix + a['preview']
        resp = await self.get(url)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.content_type, 'image/jpeg')
        self.assertEqual(resp.headers['Cache-Control'], 'no-store')
        thumb = await resp.read()
        self.assertLessEqual(len(thumb), 30720)
        with Image.open(io.BytesIO(thumb)) as img:
            self.assertEqual(img.format, 'JPEG')
            self.assertFalse(img.getexif())
        self.assertEqual((await self.get(prefix + '0'*32)).status, 404)
        self.inbox.write_text('[]')
        self.assertEqual((await self.get(url)).status, 404)

    @unittest.skipUnless(Image, 'requires Pillow')
    async def test_direct_photo_default_nas_one_write_night_popup(self):
        import hashlib
        self.use_night_window()
        share = self.root/'share'
        share.mkdir()
        link = 'https://cdn.example.org/path?token=test-only-123'
        # Exercise a large image without requiring an optional theme pack.
        import random
        pixels = random.Random(7).randbytes(512 * 512 * 3)
        image = Image.frombytes('RGB', (512, 512), pixels)
        buf = io.BytesIO()
        image.save(buf, format='WEBP', lossless=True)
        raw = buf.getvalue()
        self.assertGreater(len(raw), 391 * 1024)
        cfg = dict(default='nas', revision='test-rev', target={})
        with mock.patch.object(ws, '_load', return_value=cfg), \
             mock.patch.object(ws, '_remote', side_effect=lambda _, req: ws.Files(share).run(req)) as remote, \
             mock.patch.object(ws, '_download_card', return_value=raw) as download:
            rc, data = await self.send(attachment_url=link, attachment_bytes=len(raw),
                                       attachment_sha256=hashlib.sha256(raw).hexdigest())
            self.assertEqual(rc, 0, data.get('error'))
            self.assertTrue(data['popup_queued'] and data['silent'] and data['logged'])
            self.assertFalse(data['spoken'])
            download.assert_called_once_with(link, len(raw))
            remote.assert_called_once()
        self.client.screen.poke.assert_not_called()
        self.assertFalse(ws.LOCAL_ROOT.exists())
        item, = await self.pending()
        self.client.events.publish.assert_called_once_with('muse_card', {'id': item['id']})
        a = item['card']['attachment']
        self.assertEqual((a['location'], a['size']), ('nas', len(raw)))
        self.assertEqual((share/a['path']).read_bytes(), raw)
        self.assertTrue(a['path'].endswith('.webp'))
        resp = await self.get('/api/home/muse/preview/' + a['preview'])
        self.assertEqual((resp.status, resp.content_type), (200, 'image/jpeg'))
        self.assertNotIn('test-only-123', self.inbox.read_text() + str(data))
        self.assertNotIn('preview_jpeg', self.inbox.read_text())

    async def test_direct_file_local_blank_permissions_and_conflicts(self):
        self.use_night_window()
        self.client.screen_phase = 'blank'
        link = 'https://cdn.example.org/a?sig=sensitive'
        with mock.patch.object(ws, '_download_card', return_value=b'phone note') as download:
            for perm in ('storage_read', 'storage_write', 'notify_card'):
                self.perms.remove(perm)
                rc, out = await self.send(attachment_url=link, attachment='note.txt')
                self.assertEqual((rc, out['permission']), (1, perm))
                self.perms.add(perm)
            for bad in (dict(url=link), dict(attachment='../secret'), dict(revision='old'),
                        dict(attachment_bytes=-1), dict(attachment_sha256='bad')):
                self.assertEqual((await self.send(attachment_url=link, **bad))[0], 1)
            download.assert_not_called()
            rc, out = await self.send(attachment_url=link, attachment='note.txt')
            self.assertEqual(rc, 0, out.get('error'))
            self.assertFalse(out['popup_queued'] or out['spoken'])
            self.assertTrue(out['logged'])
            self.assertEqual(out['card']['attachment']['excerpt'], 'phone note')
            self.assertEqual((await self.send(attachment_url=link, attachment='note.txt'))[0], 1)
            download.assert_called_once()
            self.assertEqual((ws.LOCAL_ROOT/'note.txt').read_bytes(), b'phone note')
            self.assertEqual(len(self.api.read_inbox()), 1)
            self.assertEqual(await self.pending(), [])
            self.client.screen.poke.assert_not_called()
            self.client.events.publish.assert_not_called()

    @unittest.skipUnless(Image, 'requires Pillow')
    async def test_direct_reject_invalid_file_and_offline_nas(self):
        link = 'https://cdn.example.org/a?token=test-private'
        jpg = (HOME/'muse-avatar.jpg').read_bytes()
        with mock.patch.object(ws, '_download_card', return_value=jpg) as download:
            for bad in (dict(attachment='pic.webp'), dict(attachment_sha256='0' * 64),
                        dict(attachment='doc.pdf')):
                self.assertEqual((await self.send(attachment_url=link, **bad))[0], 1)
            download.return_value = b'not an image'
            self.assertEqual((await self.send(attachment_url=link))[0], 1)
            download.reset_mock()
            cfg = dict(default='nas', revision='test-rev', target={})
            with mock.patch.object(ws, '_load', return_value=cfg), \
                 mock.patch.object(ws, '_remote', side_effect=ws.StorageError('offline')) as remote:
                self.assertEqual((await self.send(attachment_url=link, revision='old'))[0], 1)
                remote.assert_not_called()
                self.assertEqual((await self.send(attachment_url=link))[0], 1)
                remote.assert_called_once()
                download.assert_not_called()
        self.assertEqual(list(ws.LOCAL_ROOT.iterdir()), [])
        self.assertEqual(await self.pending(), [])


    async def test_choices_round_trip_once(self):
        rc, data = await self.send(popup=True, actions=[dict(id='yes', label='去', reply='我去野餐',
                                                              ops={'kind':'photo_sync'}),
                                                        dict(id='no', label='不去')])
        self.assertEqual(rc, 0, data.get('error'))
        self.assertFalse(data['spoken'])
        item, = await self.pending()
        self.assertEqual(item['card']['body'], '一起去**野餐**？')
        self.assertNotIn('ops', item['card']['actions'][0])
        tap = self.handlers.execute_card_action
        results = await asyncio.gather(*(tap(self.client, data['id'], 'yes') for _ in range(2)))
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(sum(bool(d.get('already_handled')) for _, d in results), 1)
        await asyncio.gather(*self.tasks)
        report, = self.requests
        self.assertIn('我去野餐', report['message'])
        inbox_txt = self.api.read_inbox()[-1]['text']
        self.assertIn('【卡片点选】', inbox_txt)
        self.assertIn(f"card_id={data['id']}", inbox_txt)
        self.assertIn('题目：周日', inbox_txt)
        self.assertIn('题干：一起去**野餐**？', inbox_txt)
        self.assertIn('所选：去（action_id=yes）', inbox_txt)
        self.assertIn('回传：我去野餐', inbox_txt)
        self.assertEqual(await self.pending(), [])

    async def test_files_and_quiet_hours(self):
        await self.store(action='write', path='课表.md', content='美术课\n'+'纸'*800)
        rc, data = await self.send(attachment='课表.md')
        self.assertEqual(rc, 0, data.get('error'))
        self.assertEqual(len(data['card']['attachment']['excerpt']), 600)
        await self.store(action='write', path='通知.pdf', content='%PDF-1.7')
        rc, data = await self.send(attachment='通知.pdf')
        self.assertEqual(rc, 0, data.get('error'))
        self.assertEqual(data['card']['attachment'], dict(path='通知.pdf', location='local', size=8))
        self.assertEqual(len(await self.pending()), 2)
        self.dnd.return_value = {'silent': True}
        rc, quiet = await self.send(popup=True, speak=True)
        self.assertEqual(rc, 0)
        self.assertTrue(quiet['logged'] and quiet['silent'])
        self.assertFalse(quiet['spoken'])
        self.assertEqual(self.client.screen.poke.call_count, 2)
        self.assertEqual(self.client.events.publish.call_count, 2)
        self.assertEqual(len(await self.pending()), 2)
        items = json.loads(self.inbox.read_text())
        for item in items:
            item['at'] -= 650
        self.inbox.write_text(json.dumps(items))
        self.assertEqual(await self.pending(), [])

    def use_night_window(self):
        self.client.screen_phase = 'awake'
        self.client.screen.dimmed = False
        self.client.display = mock.Mock()
        self.client.display.snapshot.return_value = {'screen_on': True}
        self.dnd.side_effect = lambda client, **kw: self.evaluate_dnd(
            client, **kw, now_dt=datetime(2026, 12, 19, 23, 36, tzinfo=timezone.utc),
            policy={'night_dnd': {'enabled': True, 'start_hour': 23, 'end_hour': 7,
                                  'respect_screen_off': True, 'allow_urgent': True}})

    async def test_night_popup_is_visible_without_sound_or_wake(self):
        self.use_night_window()
        with mock.patch.object(self.api, 'clean_for_tts') as tts:
            for phase in ('awake', 'saver'):
                self.client.screen_phase = phase
                self.client.screen_night = phase == 'saver'
                rc, data = await self.send(popup=True, speak=True, urgent=phase == 'saver',
                                           actions=[dict(label=s) for s in ('选一', '选二', '选三')])
                self.assertEqual(rc, 0)
                self.assertTrue(data['popup_queued'] and data['silent'] and data['logged'])
                self.assertFalse(data['spoken'])
                item = (await self.pending())[0]
                self.assertEqual(item['id'], data['id'])
                self.assertEqual(len(item['card']['actions']), 3)
                self.assertTrue(item['card']['silent_popup'] and item['card']['dnd_silent'])
            tts.assert_not_called()
        self.client.screen.poke.assert_not_called()
        self.assertEqual(self.client.events.publish.call_count, 2)

    async def test_blank_or_backlight_off_never_replays(self):
        self.use_night_window()
        for phase, light in [('blank', True), ('awake', False), ('saver', False)]:
            self.client.screen_phase = phase
            self.client.display.snapshot.return_value = {'screen_on': light}
            rc, data = await self.send(popup=True, speak=True, urgent=True)
            self.assertEqual(rc, 0)
            self.assertTrue(data['logged'] and data['silent'])
            self.assertFalse(data['spoken'] or data['popup_queued'])
            self.assertNotIn('silent_popup', data['card'])
        self.client.screen_phase = 'awake'
        self.client.display.snapshot.return_value = {'screen_on': True}
        self.assertEqual(len(self.api.read_inbox()), 3)
        self.assertEqual(await self.pending(), [])
        self.client.screen.poke.assert_not_called()
        self.client.events.publish.assert_not_called()

    async def test_manual_quiet_and_goodnight_still_take_priority(self):
        self.use_night_window()
        for reason in ('quiet_scene', 'goodnight_scene'):
            self.dnd.side_effect = None
            self.dnd.return_value = {'silent': True, 'in_window': True, reason: True}
            rc, data = await self.send(popup=True)
            self.assertEqual(rc, 0)
            self.assertFalse(data['popup_queued'])
        self.assertEqual(await self.pending(), [])
        self.client.screen.poke.assert_not_called()
        self.client.events.publish.assert_not_called()

    async def test_invalid_attachment_or_missing_permission(self):
        for path in ('../outside', '/tmp/file', 'https://example.org/photo', 'missing.png'):
            self.assertEqual((await self.send(attachment=path))[0], 1)
        await self.store(action='write', path='demo.txt', content='例子')
        self.perms.remove('storage_read')
        rc, data = await self.send(attachment='demo.txt')
        self.assertTrue(rc and data['permission'] == 'storage_read')
        self.assertEqual(await self.pending(), [])
        self.assertEqual((await self.send(popup=True))[0], 0)
        self.perms.remove('notify_card')
        self.assertEqual((await self.send(popup=True))[0], 1)

    async def test_nas_revision_no_fallback(self):
        share = self.root/'share'
        share.mkdir()
        (share/'周日.txt').write_text('NAS 专用')
        cfg = dict(default='nas', revision='test-rev', target={})
        with mock.patch.object(ws, '_load', return_value=cfg), \
             mock.patch.object(ws, '_remote', side_effect=lambda _, req: ws.Files(share).run(req)) as remote:
            self.assertEqual((await self.send(attachment='周日.txt', revision='stale'))[0], 1)
            remote.assert_not_called()
            rc, data = await self.send(attachment='周日.txt', revision='test-rev')
            self.assertEqual(rc, 0, data.get('error'))
            self.assertEqual(data['card']['attachment']['excerpt'], 'NAS 专用')
            self.assertEqual(data['card']['attachment']['location'], 'nas')
            remote.side_effect = ws.StorageError('offline')
            self.assertEqual((await self.send(attachment='周日.txt', revision='test-rev'))[0], 1)
            self.assertFalse(ws.LOCAL_ROOT.exists())


if __name__ == '__main__':
    unittest.main()
