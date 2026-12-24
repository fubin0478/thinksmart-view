#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-24 Claude（r121）：复查电子相框那批改动（r114）时修好的地方。

- 家里两个服务都会记照片的尺寸，谁先写谁后写都不丢；存地址时先查域名再上锁。
- Immich：从相册里拿走的照片，相框满了、新照片下不来也照样撤下；全被拿走又下不来时，旧的先留着，不会空屏。
  填错 Key、相框满了过一小时再试，网络断一下五分钟就再试；正在同步时换相册、点「放回」，新的那次照样会跑。
- NAS：一张照片没权限就跳过这一张，其余接着放；登录失败才停。连接断了自己重连一次。
- 刚同步完的结果不会被「没有在同步」盖掉；读不了的投递照片至少留着最新的一张。
- 语音和 Muse：相框没回应、相册读不到时说清楚，不当成「没有这个相册」。
- 画报主题的照片不会盖住时间和文字；从相册里删掉的照片最多再留三秒。
- 后台：恢复备份时，存着的 Immich Key 不会发给另一台服务器；大照片从外面慢慢传也传得完。
- 后台正在升级 Muse 时，语音通话照样能挂断。

全部用假数据，不碰设备、网络和真的照片。
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
import urllib.error

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
DEV = HERE.parent
IN_REPO = (DEV / 'home' / 'web' / 'index.html').is_file()
sys.path.insert(0, str(HERE))

import test_photo_immich as im  # noqa: E402
import test_r70_muse_linkage_claude_20261214 as r70  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from thinksmart_client import muse_api, muse_hook_handlers as mhh  # noqa: E402

photos = im.photos
HOME_WEB = DEV / 'home/web' if IN_REPO else Path('/usr/local/share/thinksmart-home')
ADMIN_PAGE = DEV / 'admin/web/index.html' if IN_REPO else Path('/usr/local/share/thinksmart-admin/index.html')
ADMIN_PY = DEV / 'admin/thinksmart-admin.py' if IN_REPO else Path('/usr/local/bin/thinksmart-admin.py')
A, B, C = 'a' * 12, 'b' * 12, 'c' * 12


def picture(color='navy'):
    out = io.BytesIO()
    im.Image.new('RGB', (64, 48), color=color).save(out, format='JPEG')
    return out.getvalue()


def load_admin(state, name):
    """The admin service with every folder of its own, so that nothing real is read or written."""
    env = {f'ADMIN_{n}': str(state / n.lower()) for n in (
        'STATE', 'HOME_STATE', 'STUDY_STATE', 'TUTOR_STATE', 'MONITOR_STATE', 'QQ_CFG_DIR', 'QW_CFG_DIR', 'HUB_DIR', 'UPDATE_STATE')}
    env['ADMIN_CLIENT_CFG'] = str(state / 'client' / 'config.json')
    for p in (*env.values(), str(state / 'client')):
        if not p.endswith('.json'):
            Path(p).mkdir(parents=True, exist_ok=True)
    with mock.patch.dict(os.environ, env):
        spec = importlib.util.spec_from_file_location(name, ADMIN_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


class Library(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = photos.photos_root(self.state)
        self.enterContext(mock.patch.object(photos, '_assert_safe_nas_host'))
        self.addCleanup(photos.clear_ram_cache)

    def test_sizes_the_other_service_found_are_not_forgotten(self):
        size = lambda w: {'w': w, 'h': 10, 'orientation': 'landscape'}      # noqa: E731
        file = self.root / 'meta_cache.json'
        photos._persist_meta_entries(self.root, {A: size(1)})
        self.assertEqual(photos._META_DISK_MTIME[str(self.root)][2], file.stat().st_size)      # nothing foreign: no second read
        both = json.loads(file.read_text()) | {B: size(2) | {'bg_color': '#123456', 'taken_at': ''}}
        file.write_text(json.dumps(both))                                   # the other service
        photos._persist_meta_entries(self.root, {C: size(3)})
        photos._sync_meta_cache_from_disk(self.root)
        self.assertEqual({k: photos._RAM_META[k]['w'] for k in (A, B, C)}, {A: 1, B: 2, C: 3})

    def test_a_number_that_is_too_big(self):
        self.assertEqual(photos._safe_int(float('inf'), 7), 7)
        big = float('inf')
        index = photos._normalize_index({'rev': big, 'photos': [{'id': A, 'w': big, 'size_bytes': big}], 'settings': {'interval': big},
                                         'nas': dict.fromkeys(('auto_sync_hours', 'max_sync', 'last_sync_at', 'last_sync_added'), big)})
        self.assertEqual((index['rev'], index['photos'][0]['w'], index['settings']['interval'], index['nas']['max_sync']), (1, 1, 15, 500))
        photos._ensure_dirs(self.root)
        (self.root / 'meta_cache.json').write_text('{"%s": {"w": 1e999, "h": "x"}, "%s": {"w": 9, "h": 8}}' % (A, B))
        photos._sync_meta_cache_from_disk(self.root)
        self.assertEqual((photos._RAM_META[A]['w'], photos._RAM_META[B]['w']), (0, 9))

    def test_a_result_written_a_moment_ago_stays(self):
        file = photos._sync_status_path(self.root)
        done = {'running': False, 'phase': 'done', 'ok': True, 'added': 5, 'message': '同步完成：新增 5 张'}
        photos._ensure_dirs(self.root)
        real = photos.fcntl.flock

        def finished_meanwhile(fd, how):
            if how & photos.fcntl.LOCK_SH:
                file.write_text(json.dumps(done))
            return real(fd, how)
        file.write_text(json.dumps({'running': True, 'phase': 'syncing', 'added': 4}))
        with mock.patch.object(photos.fcntl, 'flock', side_effect=finished_meanwhile):
            self.assertEqual(photos.get_sync_status(self.state)['added'], 5)
        self.assertEqual(json.loads(file.read_text()), done)
        file.write_text(json.dumps({'running': True, 'phase': 'syncing', 'message': '同步中'}))      # a run that died
        self.assertEqual((photos.get_sync_status(self.state)['running'], json.loads(file.read_text())['phase']), (False, 'idle'))

    def test_the_newest_unreadable_photo_is_kept(self):
        inbox = self.root / 'import'
        inbox.mkdir(parents=True)

        def put(name, mb, taken):
            with open(inbox / name, 'wb') as f:
                f.truncate(mb << 20)              # empty space, takes no room
            os.utime(inbox / name, (taken, taken))
            photos._quarantine_inbox_file(self.root, inbox / name)
            return sorted(p.name.split('_', 1)[1] for p in (inbox / '.failed').iterdir())
        with mock.patch.object(photos.time, 'time', side_effect=iter(range(1000, 2000)).__next__):
            self.assertEqual(put('new.jpg', 60, 2_000_000_000), ['new.jpg'])
            self.assertEqual(put('old.jpg', 60, 1_000_000_000), ['old.jpg'])       # an old photo, but the last one dropped in
            self.assertEqual(put('huge.jpg', 150, 1_000_000_000), ['huge.jpg'])
            for i in range(25):
                left = put(f'{i:02d}.jpg', 1, 1_000_000_000 - i)
        self.assertEqual(left, [f'{i:02d}.jpg' for i in range(5, 25)])


class Immich(im.ImmichCase):
    def names(self):
        return {f'p{n}.jpg' for n, a in enumerate(self.fake.assets) if a['inAlbum']}

    def take_out(self, n):
        self.fake.assets[n]['inAlbum'] = False

    def test_the_address_is_looked_up_once_and_not_under_the_lock(self):
        locked, seen, real = [False], [], photos._index_lock

        @contextlib.contextmanager
        def lock(root):
            with real(root):
                locked[0] = True
                yield
            locked[0] = False
        with mock.patch.object(photos, '_index_lock', lock), \
                mock.patch.object(photos, '_assert_safe_nas_host', side_effect=lambda *_a, **_k: seen.append(locked[0])):
            photos.save_immich_config({'server': 'http://192.168.1.10:2283', 'api_key': 'demo', 'album_id': im.ALBUM}, self.state)
        self.assertEqual(seen, [False])

    def test_how_long_a_failed_run_waits(self):
        source = Path(photos.__file__).read_text(encoding='utf-8')
        for part in photos._IMMICH_LASTING_ERRORS:
            self.assertGreaterEqual(source.count(part), 2, part)            # still the words of a real message
        now = time.time()
        due = lambda err, ago: photos._immich_is_due({'album_id': 'x', 'auto_sync': True, 'last_error': err, 'last_sync_at': now - ago})      # noqa: E731
        for err, wait in (
            ('Immich 不认这个 API Key，请检查有没有填错', 3600),
            ('相框存储已满（500 MB），先删掉一些照片才能继续放', 3600),
            ('设备剩余空间不多了，先停在这里。已放进 3 张，共 9 张，下次接着同步', 3600),
            ('连不上 Immich。已放进 404 张，共 507 张，下次接着同步', 300),      # numbers of photos, not of errors
            ('', 3600),
        ):
            self.assertEqual((due(err, wait - 20), due(err, wait + 20)), (False, True), err)

    def test_photos_taken_out_of_the_album_leave_the_screen(self):
        self.fake = self.follow('v3', in_album=4)
        self.assertTrue(photos.sync_immich(self.state))
        self.assertEqual(self.on_frame(), self.names())
        used = sum(p['size_bytes'] for p in photos._read_index_unlocked(photos.photos_root(self.state))['photos'])
        self.take_out(0)
        with mock.patch.object(photos, 'MAX_TOTAL_BYTES', used - 1):       # a frame that is fuller than it may be
            photos.sync_immich(self.state)
        self.assertEqual(self.on_frame(), self.names())

        self.take_out(1)
        self.fake.add('me', True)
        self.fake.down_after = 0                                           # and the new one cannot be fetched
        with mock.patch.object(photos, 'IMMICH_MAX_FAILS', 1):
            self.assertFalse(photos.sync_immich(self.state))
        self.assertEqual(self.on_frame(), {'p2.jpg', 'p3.jpg'})

        self.take_out(2)
        self.take_out(3)
        with mock.patch.object(photos, 'IMMICH_MAX_FAILS', 1):             # nothing would be left: the old ones wait
            self.assertFalse(photos.sync_immich(self.state))
        self.assertEqual(self.on_frame(), {'p2.jpg', 'p3.jpg'})
        self.fake.down_after = None
        self.assertTrue(photos.sync_immich(self.state))
        self.assertEqual(self.on_frame(), {'p4.jpg'})

    def test_a_new_choice_is_followed_while_a_sync_is_running(self):
        admin = load_admin(self.state / 'adm', 'ts_admin_r121_sync')
        self.enterContext(mock.patch.object(admin, 'HOME_STATE', self.state))
        self.enterContext(mock.patch.object(admin, '_photos_plugin_enabled', lambda: True))
        self.assertIs(admin._ts_photos, photos)

        def call(action, **fields):
            with mock.patch.object(admin, 'json_body', mock.AsyncMock(return_value={'action': action, **fields})):
                reply = im.asyncio.run(admin.Admin.immich_photos_ep(None, types.SimpleNamespace(method='POST')))
            return json.loads(reply.body)['immich']
        self.fake = self.follow('v3', in_album=3)
        other = im.FakeImmich('v3', in_album=5)
        self.addCleanup(other.server.server_close)
        self.addCleanup(other.server.shutdown)
        reached, go_on = threading.Event(), threading.Event()
        self.fake.gate = lambda _n: (reached.set(), go_on.wait(10))
        self.assertTrue(call('sync')['running'])
        self.assertTrue(reached.wait(10))
        call('save', server=other.url, api_key='demo', album_id=im.ALBUM)
        self.assertTrue(call('sync')['running'])
        go_on.set()
        until = time.monotonic() + 15
        while (st := photos.immich_status(self.state))['running'] or not st['last_sync_at']:
            self.assertLess(time.monotonic(), until, '新的相册没有同步')
            time.sleep(0.02)
        self.assertEqual((st['server'], st['count'], st['last_error']), (other.url, 5, ''))


class Nas(unittest.TestCase):
    SMB = {'enabled': True, 'protocol': 'smb', 'mode': 'cache', 'host': '192.168.1.10', 'share': 'photo', 'path': '/'}
    DAV = {'enabled': True, 'protocol': 'webdav', 'mode': 'cache', 'host': 'http://192.168.1.10:5005', 'path': '/photo'}

    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('_assert_safe_nas_host', '_wait_if_fg_active'):
            self.enterContext(mock.patch.object(photos, name))
        self.logins = 0
        self.addCleanup(photos.clear_ram_cache)

    def nt(self, status):
        return type('SMBResponseException', (Exception,), {'ntstatus': status})(hex(status))

    def smb(self, answers, login=lambda n: None):
        """One answer a photo: bytes, an error, or a list of them for the first and the second try."""
        def connect(_smb, _nas, _host, _port, _share, _timeout, cache):
            self.logins += 1
            if (err := login(self.logins)) is not None:
                raise err
            cache['session'] = 1

        def read(_smb, unc, _cache, **_kw):
            a = answers[unc]
            a = a.pop(0) if isinstance(a, list) else a
            if isinstance(a, Exception):
                raise a
            return a
        photos.save_nas_config(self.SMB, home_state=self.state)
        listed = [(unc, unc, unc, 1000) for unc in answers]
        with mock.patch.object(photos, '_import_smbclient', return_value=types.SimpleNamespace(reset_connection_cache=lambda **_k: None)), \
                mock.patch.object(photos, '_smb_connect', side_effect=connect), \
                mock.patch.object(photos, '_smb_scan_dir', return_value=(listed, 0)), \
                mock.patch.object(photos, '_smb_read_file', side_effect=read):
            return photos.sync_nas_blocking(self.state, prefetch_after=False)

    def test_one_photo_without_permission_does_not_stop_the_rest(self):
        st = self.smb({'1.jpg': picture('red'), '2.jpg': self.nt(0xC0000022), '3.jpg': self.nt(0xC0000043), '4.jpg': picture('green')})
        self.assertEqual((st['added'], st['failed'], self.logins), (2, 2, 1))
        self.assertIn('没有权限', ''.join(st['warnings']))
        self.assertNotIn('登录失败', json.dumps(st, ensure_ascii=False))

    def test_a_broken_connection_is_opened_again(self):
        st = self.smb({'1.jpg': [ConnectionResetError('gone'), picture('red')], '2.jpg': picture('green')})
        self.assertEqual((st['added'], st['failed'], self.logins), (2, 0, 2))

    def test_a_password_that_changed_meanwhile_stops_it(self):
        st = self.smb({f'{n}.jpg': ConnectionResetError('gone') for n in range(9)}, login=lambda n: self.nt(0xC000006D) if n > 1 else None)
        self.assertEqual((st['added'], st['failed'], self.logins), (0, 1, 2))
        self.assertIn('登录失败', json.dumps(st, ensure_ascii=False))

    def test_the_same_over_webdav(self):
        for status, want in ((403, (2, 1)), (401, (1, 1))):
            with self.subTest(status), tempfile.TemporaryDirectory() as td:
                answers = iter([picture('red'), photos.PhotoError('不行', status), picture('green')])

                def download(*_a, **_k):
                    if isinstance(a := next(answers), Exception):
                        raise a
                    return a
                photos.save_nas_config(self.DAV, home_state=Path(td))
                with mock.patch.object(photos, '_collect_webdav_images', return_value=[(f'http://192.168.1.10:5005/photo/{n}.jpg', f'{n}.jpg') for n in range(3)]), \
                        mock.patch.object(photos, '_webdav_download', side_effect=download):
                    st = photos.sync_nas_blocking(Path(td), prefetch_after=False)
                self.assertEqual((st['added'], st['failed']), want)

    def test_moving_several_to_the_device(self):
        photos.save_nas_config({**self.DAV, 'mode': 'stream'}, home_state=self.state)
        urls = [f'http://192.168.1.10:5005/photo/{n}.jpg' for n in range(3)]
        with mock.patch.object(photos, '_collect_webdav_images', return_value=[(u, u[-5:]) for u in urls]):
            photos.sync_nas_blocking(self.state, prefetch_after=False)
        ids = [p['id'] for p in photos.list_library(self.state)['photos']]
        with mock.patch.object(photos, '_webdav_download', side_effect=[photos.PhotoError('没有权限', 403), picture('red'), picture('green')]):
            got = photos.localize_photos(ids, self.state)
        self.assertEqual((got['localized'], got['failed'], got['failed_ids']), (2, 1, ids[:1]))

    def test_a_forbidden_photo_is_not_called_a_wrong_password(self):
        nas = photos._normalize_index({'nas': self.SMB})['nas']
        with mock.patch.object(photos, '_import_smbclient', return_value=types.SimpleNamespace(reset_connection_cache=lambda **_k: None)), \
                mock.patch.object(photos, '_clear_smb_pool_locked_io'), mock.patch.object(photos, '_schedule_smb_reaper_locked'):
            for login, read, status in ((None, self.nt(0xC0000022), 403), (self.nt(0xC0000022), None, 401)):
                with mock.patch.object(photos, '_smb_connect', side_effect=login), mock.patch.object(photos, '_smb_read_file', side_effect=read), \
                        self.assertRaises(photos.PhotoError) as no:
                    photos._smb_pool_read(r'\\192.168.1.10\photo\1.jpg', nas)
                self.assertEqual(no.exception.status, status)


class VoiceAndMuse(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        td = self.enterContext(tempfile.TemporaryDirectory())
        self.box = Path(td) / 'inbox.json'
        self.enterContext(mock.patch.dict(os.environ, {'THINKSMART_MUSE_INBOX': str(self.box)}))

    def test_a_refusal_is_read_out(self):
        reply = io.BytesIO(json.dumps({'ok': False, 'text': '相框里还没有照片'}).encode())
        no = urllib.error.HTTPError('http://127.0.0.1:8095/', 409, 'Conflict', {}, reply)
        with mock.patch.object(mhh._bridge, '_NO_PROXY_OPENER', types.SimpleNamespace(open=mock.Mock(side_effect=no))), \
                self.assertRaisesRegex(RuntimeError, '^相框里还没有照片$'):
            mhh._bridge._call_home_photos({'action': 'open'})

    async def test_the_sync_button_on_a_card(self):
        allow = lambda: types.SimpleNamespace(is_allowed=lambda _k: True)      # noqa: E731
        for answer, ok, words in (((200, {'ok': True}), True, ''), ((0, None), False, '相框没有回应')):
            with mock.patch.object(muse_api, 'push_report', return_value=(200, {'ok': True})), \
                    mock.patch.object(mhh, '_standalone_local_http', mock.AsyncMock(return_value=answer)) as ask:
                row = muse_api.append_inbox({'role': 'assistant', 'text': '相册', 'status': 'card', 'card': {
                    'title': '相册', 'body': '现在同步吗？', 'actions': [{'id': 'go', 'label': '同步', 'ops': {'kind': 'photo_sync'}}]}})
                _st, out = await mhh.execute_card_action(types.SimpleNamespace(), str(row['id']), 'go', get_policy=allow, inbox_path=self.box)
            ask.assert_awaited_once()
            self.assertEqual(bool(out.get('ok')), ok, out)
            self.assertIn(words, json.dumps(out, ensure_ascii=False))

    async def test_albums_that_cannot_be_read_are_not_missing(self):
        state = {'up': False}
        saved = []

        async def home(req):
            if not state['up']:
                return web.Response(status=500, text='')
            if req.path.endswith('/settings'):
                saved.append(await req.json())
                return web.json_response({'ok': True, 'settings': saved[-1]})
            return web.json_response({'ok': True, 'albums': [{'id': 'default', 'name': '家庭相册', 'count': 2}], 'photos': []})
        app, hooks = web.Application(), web.Application()
        app.router.add_route('*', '/{any:.*}', home)
        mhh.register_hook_routes(hooks, r70.FakeClient(), get_plugins=lambda: types.SimpleNamespace(is_plugin_enabled=lambda _x: True),
                                 get_policy=lambda: types.SimpleNamespace(is_allowed=lambda _k: True), create_alarm_fn=None)
        async with TestServer(app) as srv, TestClient(TestServer(hooks)) as cli:
            with mock.patch.dict(os.environ, {'THINKSMART_HOME_URL': f'http://127.0.0.1:{srv.port}'}):
                async def ask(**kw):
                    r = await cli.post('/photo/control', json={'action': 'settings', **kw})
                    return r.status, await r.json()
                st, out = await ask(album='家庭相册')
                self.assertEqual((st, '稍后再试' in out['error'], '没有找到' in out['error']), (502, True, False))
                state['up'] = True
                self.assertEqual((await ask(album='家庭相册'))[0], 200)
                self.assertEqual((await ask(album='', interval=20))[0], 200)       # an empty album is not 「全部照片」
                self.assertEqual(saved, [{'active_album': 'default'}, {'interval': 20}])


class MuseUpgrade(unittest.TestCase):
    def test_hanging_up_works_while_muse_is_upgraded(self):
        ctl = r70._load_mod('muse_ctl_r121', r70.SYS_SBIN / 'thinksmart-muse-ctl')
        run = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'run'
        with mock.patch.object(ctl, '_ctl_run_dir', return_value=run), mock.patch.object(ctl, '_read_install_state', return_value={'active': True}), \
                mock.patch.object(ctl, '_stop_voice_worker') as stop:
            self.assertEqual(ctl.cmd_voice_stop(), (0, {'ok': True, 'stopped': True}))
            stop.assert_called_once_with()
            code, out = ctl.cmd_clear_token()
        self.assertEqual((code, out['busy'], '清除' in out['error']), (1, True, True))


class Pages(unittest.TestCase):
    def rule(self, text, selector):
        got = re.findall(r'^\s*' + re.escape(selector) + r' ?\{([^}]*)\}', text, re.M)
        self.assertTrue(got, selector)
        return ';'.join(got)

    def test_gallery_photos_stay_behind_the_clock(self):
        js = (HOME_WEB / 'gallery.js').read_text(encoding='utf-8')
        self.assertRegex(self.rule(js, '.gal-layer.on'), r'z-index: \d')
        self.assertRegex(self.rule(js, '.gal-bg'), r'z-index: \d')          # otherwise the photo lies above time and weather
        for text, selector in ((js, '.gal-layer'), ((HOME_WEB / 'index.html').read_text(encoding='utf-8'), '.pf-layer')):
            self.assertRegex(self.rule(text, selector), r'background: #0\w{5};')   # no old photo in the gaps of the new one

    def test_a_deleted_photo_leaves_the_gallery(self):
        js = (HOME_WEB / 'gallery.js').read_text(encoding='utf-8')
        self.assertRegex(js, r'goneT = setTimeout\(\(\) => \{ goneT = 0; if \(photoShown && shownId === goneId\) clearPhotoLayers\(\); \}, 3000\);')

    def test_the_question_which_one_closes_by_itself(self):
        page = (HOME_WEB / 'index.html').read_text(encoding='utf-8')
        body = page[page.index('\nfunction pfShowControls('):]
        body = body[:body.index('\n}\n')]
        timer = next(line for line in body.splitlines() if line.lstrip().startswith('if (effOn'))
        self.assertNotIn('pfPick', timer)
        self.assertIn("['pfAlbumDrawer', 'pfPick']", body)

    def test_a_big_photo_has_time_to_arrive(self):
        page = ADMIN_PAGE.read_text(encoding='utf-8')
        self.assertIn('setTimeout(() => ctl.abort(), 90000 + Math.round((f.size || 0) / 60));', page)


class Restore(unittest.TestCase):
    def test_a_key_is_never_given_to_another_server(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        admin = load_admin(state, 'ts_admin_r121_restore')
        file = Path(admin.HOME_STATE) / 'photos' / 'immich.json'
        file.parent.mkdir(parents=True, exist_ok=True)
        write = lambda server, key: file.write_text(json.dumps({'server': server, 'api_key': key, 'album_id': im.ALBUM, 'auto_sync': True}))      # noqa: E731
        write('http://192.168.1.10:2283', 'key-of-ten')
        backup, _ = admin.build_backup_archive('sanitized')
        self.assertNotIn(b'key-of-ten', backup)
        for now, key, want in (('http://192.168.1.10:2283/', 'newer-key', 'newer-key'), ('http://192.168.1.20:2283', 'key-of-twenty', '')):
            write(now, key)
            admin.restore_backup_archive(backup, preserve_secrets=True)
            got = json.loads(file.read_text())
            self.assertEqual((got['server'], got['api_key']), ('http://192.168.1.10:2283', want))


if __name__ == '__main__':
    unittest.main(verbosity=2 if os.environ.get('V') else 1)
