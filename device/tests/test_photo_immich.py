import asyncio
import contextlib
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import TemporaryDirectory
import textwrap
import threading
from threading import Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
IN_REPO = (ROOT / 'system' / 'bin' / 'thinksmart_photos.py').is_file()
sys.path.insert(0, str(ROOT / 'system' / 'bin') if IN_REPO else '/usr/local/bin')
os.environ.setdefault('THINKSMART_PHOTOS_MIN_FREE_BYTES', str(32 << 20))      # /tmp is 128 MB on the 10-inch screen
import thinksmart_photos as photos

ALBUM = str(UUID(int=1))
OTHER_ALBUM = str(UUID(int=2))
FIRST = str(UUID(int=100))
SECOND = str(UUID(int=101))
API_KEY = 'fixture-album-key'


class ImmichFrameTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        jpeg = io.BytesIO()
        Image.new('RGB', (72, 96), color='navy').save(jpeg, format='JPEG')
        self.preview = jpeg.getvalue()
        self.ids = [FIRST]
        self.requests = []
        self.deny_search = False
        self.deny_previews = False
        self.redirect = False
        self.enterContext(patch.object(photos, '_assert_safe_nas_host'))
        self.enterContext(patch.object(photos, 'IMMICH_MIN_FREE_BYTES', 0))     # /tmp is small on the 10-inch screen
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send_body(self, body):
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                fixture.requests.append((self.path, self.headers.get('x-api-key')))
                if self.headers.get('x-api-key') != API_KEY:
                    self.send_error(401)
                elif self.path == '/api/albums':
                    self.send_body([{'id': ALBUM, 'albumName': '家庭相框'}, {'id': OTHER_ALBUM, 'albumName': '备用相册'}])
                elif self.path == f'/api/albums/{ALBUM}':
                    self.send_body({'id': ALBUM, 'assetCount': len(fixture.ids), 'updatedAt': 'same-version'})
                elif self.path in {f'/api/assets/{item}/thumbnail?size=preview' for item in fixture.ids}:
                    if fixture.redirect:
                        self.send_response(302)
                        self.send_header('Location', '/would-receive-a-key')
                        self.end_headers()
                    elif fixture.deny_previews:
                        self.send_error(403)
                    else:
                        self.send_body(fixture.preview)
                else:
                    self.send_error(404)

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fixture.requests.append((self.path, request))
                if self.headers.get('x-api-key') != API_KEY or fixture.deny_search:
                    self.send_error(403)
                    return
                if self.path != '/api/search/metadata' or request.get('albumIds') != [ALBUM]:
                    self.send_error(400)
                    return
                offset = (request['page'] - 1) * request['size']
                ids = fixture.ids[offset:offset + request['size']]
                self.send_body({'assets': {'items': [
                    {'id': aid, 'type': 'IMAGE', 'originalFileName': f'{aid}.jpg', 'localDateTime': '2025-04-03T09:00:00'}
                    for aid in ids
                ], 'nextPage': str(request['page'] + 1) if offset + len(ids) < len(fixture.ids) else None}})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server_thread = Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        server_thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.server_url = f'http://127.0.0.1:{self.server.server_port}'
        self.config = {'server': self.server_url, 'api_key': API_KEY, 'album_id': ALBUM}

    def test_sync_reuses_the_native_playlist_and_preserves_other_photos(self):
        local = photos.ingest_photo_bytes(self.preview, filename='local.jpg', home_state=self.state)
        photos.save_nas_config({'enabled': False, 'host': 'http://nas.example'}, self.state)
        albums = photos.list_immich_albums(self.config, self.state)
        self.assertEqual(albums[0], {'id': ALBUM, 'name': '家庭相框'})
        public = photos.save_immich_config(self.config, self.state)
        self.assertTrue(public['has_key'])
        self.assertNotIn(API_KEY, json.dumps(public))
        cfg_path = photos.photos_root(self.state) / 'immich.json'
        self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)

        self.assertTrue(photos.sync_immich(self.state))
        photos.update_settings({'active_album': 'immich'}, self.state)
        first = photos.list_playback(self.state)['photos'][0]
        self.assertEqual(first['taken_at'], '2025-04-03')
        preview, _etag, _meta, is_remote = photos.load_photo_media(first['id'], home_state=self.state)
        self.assertFalse(is_remote)
        self.assertEqual(preview[8:12], b'WEBP')
        self.assertTrue(photos.sync_immich(self.state))
        self.assertEqual(photos.list_playback(self.state)['photos'][0]['id'], first['id'])
        self.assertEqual(sum('/thumbnail?' in path for path, _ in self.requests), 1)

        self.ids = [SECOND]
        self.deny_previews = True
        self.assertFalse(photos.sync_immich(self.state))
        self.assertEqual(photos.list_playback(self.state)['photos'][0]['id'], first['id'])
        self.assertIn('权限不够', photos.immich_status(self.state)['last_error'])
        self.deny_previews = False
        self.assertTrue(photos.sync_immich(self.state))
        second = photos.list_playback(self.state)['photos'][0]
        self.assertNotEqual(second['id'], first['id'])
        self.assertIsNone(photos.resolve_photo_file(first['id'], home_state=self.state))

        self.deny_search = True
        self.assertFalse(photos.sync_immich(self.state))
        self.assertEqual(photos.list_playback(self.state)['photos'][0]['id'], second['id'])
        self.deny_search = False
        self.ids = []
        self.assertTrue(photos.sync_immich(self.state))
        self.assertEqual(photos.list_playback(self.state)['photos'], [])
        self.assertTrue(photos.resolve_photo_file(local['id'], home_state=self.state).is_file())
        self.assertEqual(photos.list_library(self.state)['nas']['host'], 'http://nas.example')

    def test_album_filter_is_enforced_on_every_page(self):
        self.ids = [str(UUID(int=n)) for n in range(100, 201)]
        result, _album, older_left = photos._immich_assets(photos._normalize_immich(self.config))
        self.assertEqual(set(result), set(self.ids))
        self.assertFalse(older_left)
        probe, *calls = [body for path, body in self.requests if path == '/api/search/metadata']
        self.assertNotEqual(probe['albumIds'], [ALBUM])
        self.assertEqual([body['page'] for body in calls], [1, 2])
        self.assertTrue(all(body['albumIds'] == [ALBUM] and body['type'] == 'IMAGE' for body in calls))

    def test_credentials_do_not_follow_redirect_or_server_changes(self):
        photos.save_immich_config(self.config, self.state)
        self.redirect = True
        self.assertFalse(photos.sync_immich(self.state))
        self.assertNotIn('/would-receive-a-key', [path for path, _ in self.requests])
        with self.assertRaises(photos.PhotoError):
            photos.list_immich_albums({'server': 'http://new.example'}, self.state)
        self.assertTrue(photos.immich_status(self.state)['has_key'])
        with self.assertRaises(photos.PhotoError):
            photos._immich_server('https://person:secret@server.example')


class FakeImmich:
    """Answers like Immich does, read from its source.

    'ancient' is before 1.135: the search does not know albumIds and ignores it. 'v2' adds the filter but only finds
    photos of the key owner, and lists shared albums only on request. 'v3' covers 3.0 to 4.0. 'later' is a version
    that has dropped the album filter, which Immich has announced.
    """

    def __init__(self, generation, *, album_owner='me', in_album=5, private=0):
        self.generation, self.album_owner = generation, album_owner
        self.assets = []
        self.previews, self.searches = [], []
        self.down_after, self.fail_once, self.gate = None, set(), None
        for _ in range(in_album):
            self.add(album_owner, True)
        for _ in range(private):
            self.add('me', False)
        jpeg = io.BytesIO()
        Image.new('RGB', (72, 96), color='navy').save(jpeg, format='JPEG')
        self.jpeg = jpeg.getvalue()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send_body(self, body, code=200):
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self.send_body(*fake.get(self.path))

            def do_POST(self):
                self.send_body(*fake.search(json.loads(self.rfile.read(int(self.headers['Content-Length'])))))

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def add(self, owner, in_album, kind='IMAGE'):
        n = len(self.assets)
        self.assets.append({
            'id': str(UUID(int=5000 + n)), 'type': kind, 'ownerId': owner, 'inAlbum': in_album,
            'originalFileName': f'p{n}.jpg', 'fileCreatedAt': f'2026-01-01T{n // 60:02d}:{n % 60:02d}:00.000Z',
            'localDateTime': '2026-01-01T09:00:00.000Z', 'exifInfo': {'make': 'x' * 40}, 'people': [],
        })
        return self.assets[-1]['id']

    def album_assets(self):
        return sorted((a for a in self.assets if a['inAlbum']), key=lambda a: a['fileCreatedAt'], reverse=True)

    def get(self, path):
        info = {'id': ALBUM, 'albumName': '家庭相框', 'assetCount': len(self.album_assets()), 'updatedAt': str(len(self.album_assets()))}
        old = self.generation in ('ancient', 'v2')
        if path.startswith('/api/albums?') or path == '/api/albums':
            hidden = old and self.album_owner != 'me' and 'shared=true' not in path
            return ([] if hidden else [{**info, 'assets': []} if old else info],)
        if path == f'/api/albums/{ALBUM}':
            return ({**info, 'assets': self.album_assets()} if old else info,)
        aid = path.removeprefix('/api/assets/').removesuffix('/thumbnail?size=preview')
        if not any(a['id'] == aid for a in self.assets):
            return {'message': 'Not found or no asset.view access'}, 400
        self.previews.append(aid)
        if self.gate is not None:
            self.gate(len(self.previews))
        if self.down_after is not None and len(self.previews) > self.down_after:
            return {'message': 'down'}, 503
        if aid in self.fail_once:
            self.fail_once.discard(aid)
            return {'message': 'busy'}, 503
        return (self.jpeg,)

    def search(self, body):
        self.searches.append(body['page'])
        if self.generation == 'v3' and body['albumIds'] != [ALBUM]:
            return {'message': 'Not found or no album.read access'}, 400
        found = sorted(self.assets, key=lambda a: a['fileCreatedAt'], reverse=True)
        if self.generation in ('v2', 'v3'):
            found = [a for a in found if a['inAlbum']]
        if self.generation != 'v3':
            found = [a for a in found if a['ownerId'] == 'me']
        found = [a for a in found if a['type'] == body['type']]
        start = (body['page'] - 1) * body['size']
        part = found[start:start + body['size']]
        more = start + len(part) < len(found)
        return ({'albums': {'items': []}, 'assets': {'items': part, 'nextPage': str(body['page'] + 1) if more else None}},)


class ImmichCase(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(photos, '_assert_safe_nas_host'))
        self.enterContext(patch.object(photos, 'IMMICH_MIN_FREE_BYTES', 0))
        # Converting is covered above and takes most of the time on the device.
        self.enterContext(patch.object(photos, '_transcode_photo_bytes', return_value=(
            b'display', b'thumb', 600, 800, 'portrait', '#102030', '')))

    def follow(self, generation, **kwargs):
        fake = FakeImmich(generation, **kwargs)
        self.addCleanup(fake.server.server_close)
        self.addCleanup(fake.server.shutdown)
        self.config = {'server': fake.url, 'api_key': API_KEY, 'album_id': ALBUM}
        photos.save_immich_config(self.config, self.state)
        return fake

    def local_photo(self):
        jpeg = io.BytesIO()
        Image.new('RGB', (64, 48), color='red').save(jpeg, format='JPEG')
        return photos.ingest_photo_bytes(jpeg.getvalue(), filename='local.jpg', home_state=self.state)['id']

    def on_frame(self):
        return {p['name'] for p in photos.list_library(self.state)['photos'] if p['source'] == 'immich'}

    def status(self):
        return photos.immich_status(self.state)


class ImmichAlbumTest(ImmichCase):
    def test_shared_album_on_every_generation(self):
        for generation in ('ancient', 'v2', 'v3'):
            with self.subTest(generation), TemporaryDirectory() as state:
                self.state = Path(state)
                fake = self.follow(generation, album_owner='mum', in_album=4, private=3)
                self.assertEqual(photos.list_immich_albums(self.config, self.state), [{'id': ALBUM, 'name': '家庭相框'}])
                self.assertTrue(photos.sync_immich(self.state))
                self.assertEqual(self.on_frame(), {'p0.jpg', 'p1.jpg', 'p2.jpg', 'p3.jpg'})
                self.assertEqual((self.status()['album_name'], self.status()['done'], self.status()['total']), ('家庭相框', 4, 4))
                if generation != 'v3':
                    self.assertEqual(fake.searches, [])

    def test_photos_outside_the_album_never_get_in(self):
        # A server that ignores the album filter answers with the whole library.
        # The last case is the hard one: somebody else's album, and a library smaller than the album.
        for owner, in_album, private in (('me', 5, 60), ('me', 230, 400), ('mum', 30, 3)):
            with self.subTest(in_album=in_album), TemporaryDirectory() as state:
                self.state = Path(state)
                fake = self.follow('later', album_owner=owner, in_album=in_album, private=private)
                self.assertFalse(photos.sync_immich(self.state))
                self.assertEqual((self.on_frame(), fake.previews), (set(), []))
                self.assertIn('不支持按相册', self.status()['last_error'])

    def test_interrupted_sync_keeps_what_it_has(self):
        fake = self.follow('v3', in_album=26)
        fake.down_after = 17
        self.assertFalse(photos.sync_immich(self.state))
        self.assertEqual(len(self.on_frame()), 17)
        self.assertEqual(len(fake.previews), 17 + photos.IMMICH_MAX_FAILS)
        self.assertIn('已放进 17 张，共 26 张', self.status()['last_error'])
        fake.down_after, fake.previews = None, []
        self.assertTrue(photos.sync_immich(self.state))
        self.assertEqual((len(self.on_frame()), len(fake.previews)), (26, 9))
        self.assertEqual(self.status()['message'], '同步完成：新增 9 张，共 26 张')
        self.assertTrue(photos.sync_immich(self.state))
        self.assertEqual(self.status()['message'], '已是最新，共 26 张')

    def test_one_failed_photo_does_not_stop_the_others(self):
        fake = self.follow('v3', in_album=5)
        fake.fail_once = {fake.assets[3]['id']}
        self.assertFalse(photos.sync_immich(self.state))
        self.assertEqual(len(self.on_frame()), 4)
        self.assertIn('有 1 张没下载成功', self.status()['last_error'])
        self.assertTrue(photos.sync_immich(self.state))
        self.assertEqual(len(self.on_frame()), 5)

    def test_big_album_keeps_the_newest(self):
        for generation in ('v2', 'v3'):
            with self.subTest(generation), TemporaryDirectory() as state, patch.object(photos, 'MAX_PHOTOS', 12):
                self.state = Path(state)
                for _ in range(3):
                    self.local_photo()
                fake = self.follow(generation, in_album=15)
                self.assertTrue(photos.sync_immich(self.state))
                self.assertEqual(self.on_frame(), {f'p{n}.jpg' for n in range(6, 15)})
                self.assertIn('更早的照片没放', self.status()['message'])
                fake.add('me', True)
                self.assertTrue(photos.sync_immich(self.state))
                self.assertEqual(self.on_frame(), {f'p{n}.jpg' for n in range(7, 16)})

    def test_videos_are_left_out(self):
        fake = self.follow('v2', in_album=0)
        fake.add('me', True, 'VIDEO')
        self.assertTrue(photos.sync_immich(self.state))
        self.assertIn('视频不会放到屏上', self.status()['message'])

    def test_stop_following_forgets_everything(self):
        local = self.local_photo()
        self.follow('v3', in_album=3)
        self.assertTrue(photos.sync_immich(self.state))
        photos.update_settings({'active_album': 'immich'}, self.state)
        status = photos.remove_immich(self.state)
        self.assertEqual((status['server'], status['has_key'], status['count']), ('', False, 0))
        library = photos.list_library(self.state)
        self.assertEqual([p['id'] for p in library['photos']], [local])
        self.assertNotIn('immich', [a['id'] for a in library['albums']])
        self.assertEqual(library['settings']['active_album'], '')
        root = photos.photos_root(self.state)
        self.assertEqual(len(list((root / 'display').iterdir())), 1)
        self.assertFalse([p for p in root.rglob('*') if p.is_file() and API_KEY.encode() in p.read_bytes()])
        self.assertFalse(photos.immich_due(self.state))

    def test_stopping_while_a_sync_is_running(self):
        fake = self.follow('v3', in_album=20)
        reached, go_on = Event(), Event()
        fake.gate = lambda n: (reached.set(), go_on.wait(10)) if n == 14 else None
        running = Thread(target=photos.sync_immich, args=(self.state,))
        running.start()
        self.assertTrue(reached.wait(10))
        self.assertTrue(photos.immich_active())
        self.assertTrue(self.status()['running'])
        self.assertEqual(len(self.on_frame()), photos.IMMICH_FIRST_BATCH)
        photos.remove_immich(self.state)
        go_on.set()
        running.join(10)
        self.assertFalse(running.is_alive() or photos.immich_active())
        self.assertEqual(self.on_frame(), set())
        self.assertFalse((photos.photos_root(self.state) / 'immich.json').exists())

    def test_photo_deleted_on_the_frame_stays_away(self):
        fake = self.follow('v3', in_album=4)
        self.assertTrue(photos.sync_immich(self.state))
        gone = next(p for p in photos.list_library(self.state)['photos'] if p['name'] == 'p2.jpg')
        photos.delete_photos([gone['id']], self.state)
        self.assertEqual(self.status()['removed'], 1)
        fake.add('me', True)
        self.assertTrue(photos.sync_immich(self.state))
        self.assertEqual(self.on_frame(), {'p0.jpg', 'p1.jpg', 'p3.jpg', 'p4.jpg'})
        photos.restore_immich_removed(self.state)
        self.assertTrue(photos.immich_due(self.state))
        self.assertTrue(photos.sync_immich(self.state))
        self.assertIn('p2.jpg', self.on_frame())

    def test_full_disk_is_reported_and_never_raised(self):
        self.follow('v3', in_album=3)

        def full(*_args, **_kwargs):
            raise OSError(errno.ENOSPC, 'No space left on device')

        with patch.object(photos, '_atomic_write_bytes', full):
            self.assertFalse(photos.sync_immich(self.state, automatic=True))
        with patch.object(photos, 'IMMICH_MIN_FREE_BYTES', 1 << 60):
            self.assertFalse(photos.sync_immich(self.state))
        self.assertIn('剩余空间不多', self.status()['last_error'])
        self.assertEqual(self.on_frame(), set())

    def test_switching_the_frame_off_stops_a_sync(self):
        self.follow('v3', in_album=15)
        left = iter([True] * 11 + [False] * 9)
        self.assertFalse(photos.sync_immich(self.state, keep_going=lambda: next(left)))
        self.assertEqual(len(self.on_frame()), photos.IMMICH_FIRST_BATCH)
        self.assertEqual(self.status()['last_error'], '')
        self.assertTrue(photos.immich_due(self.state))


@unittest.skipUnless(IN_REPO and importlib.util.find_spec('aiohttp'), 'needs the source tree and aiohttp')
class ImmichAdminTest(ImmichCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {f'ADMIN_{name}': str(self.state / name.lower()) for name in (
            'STATE', 'STUDY_STATE', 'TUTOR_STATE', 'MONITOR_STATE', 'QQ_CFG_DIR', 'QW_CFG_DIR', 'CLIENT_CFG', 'UPDATE_STATE')}))
        spec = importlib.util.spec_from_file_location('immich_test_admin', ROOT / 'admin' / 'thinksmart-admin.py')
        self.admin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.admin)
        self.admin.HOME_STATE = self.state
        self.plugin_on = True
        self.enterContext(patch.object(self.admin, '_photos_plugin_enabled', lambda: self.plugin_on))

    def call(self, action=None, **fields):
        body = AsyncMock(return_value={'action': action, **fields})
        with patch.object(self.admin, 'json_body', body):
            reply = asyncio.run(self.admin.Admin.immich_photos_ep(None, SimpleNamespace(method='POST' if action else 'GET')))
        return json.loads(reply.body)

    def wait_synced(self):
        deadline = time.monotonic() + 20
        while not self.status()['last_sync_at'] or self.status()['running']:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def test_follow_put_back_and_stop(self):
        fake = FakeImmich('v3', in_album=12)
        self.addCleanup(fake.server.server_close)
        self.addCleanup(fake.server.shutdown)
        login = {'server': fake.url, 'api_key': API_KEY}
        self.assertEqual(self.call('albums', **login)['albums'], [{'id': ALBUM, 'name': '家庭相框'}])
        saved = self.call('save', **login, album_id=ALBUM)['immich']
        self.assertTrue(saved['has_key'])
        self.assertNotIn(API_KEY, json.dumps(saved))

        idle = SimpleNamespace(open_ws=set(), open_clash_reqs=set(), active_reqs=0, inflight_bytes={}, job=None, limiter=self.admin.Limiter())
        self.assertFalse(self.admin._admin_busy(idle))
        reached, go_on = Event(), Event()
        fake.gate = lambda n: (reached.set(), go_on.wait(10)) if n == 3 else None
        self.call('sync')
        self.assertTrue(reached.wait(10))
        self.assertTrue(self.admin._admin_busy(idle))       # or the service would park itself half way
        go_on.set()
        self.wait_synced()
        self.assertEqual(self.call()['immich']['count'], 12)
        self.assertFalse(self.admin._admin_busy(idle))

        photos.delete_photos([photos.list_library(self.state)['photos'][0]['id']], self.state)
        self.assertEqual(self.call()['immich']['removed'], 1)
        self.call('restore')
        self.wait_synced()
        self.assertEqual((self.call()['immich']['count'], self.call()['immich']['removed']), (12, 0))

        gone = self.call('remove')['immich']
        self.assertEqual((gone['server'], gone['has_key'], gone['count']), ('', False, 0))
        for action in ('sync', 'restore', 'nonsense'):
            with self.assertRaises(self.admin.ApiError):
                self.call(action)
        self.plugin_on = False                 # the page hides the photo part itself, as it does for /api/photos
        self.assertFalse(self.call()['plugin_enabled'])
        with self.assertRaises(self.admin.ApiError):
            self.call('save', **login, album_id=ALBUM)


@unittest.skipUnless(IN_REPO, 'reads the source tree')
class ImmichServiceTest(unittest.TestCase):
    def source(self, name):
        return (ROOT / name).read_text(encoding='utf-8')

    def test_home_goes_on_after_a_failed_sync(self):
        home = self.source('home/thinksmart-home.py')
        nas = home[home.index('async def _nas_loop'):home.index("nas_auto_task['t'] = ")]
        self.assertNotIn('immich', nas.lower())             # a long first sync must not hold up the NAS
        own = home[home.index("    immich_auto_task = {'t': None}\n"):home.index('    app.on_startup.append(_boot_immich_sync)')]
        calls = []

        def full_disk(_state, *, automatic, keep_going):
            calls.append((threading.current_thread().daemon, automatic, keep_going()))
            raise OSError(errno.ENOSPC, 'No space left on device')

        async def run_now(fn):
            return fn()

        scope = {
            'asyncio': asyncio, 'contextlib': contextlib, 'threading': threading, 'Path': Path,
            'STATE': Path('/var/lib/thinksmart-home'), '_io': run_now, '_forget_state': lambda: None,
            '_plg_on': lambda name: name == 'photos',
            '_ts_photos': SimpleNamespace(immich_due=lambda _state: True, sync_immich=full_disk),
        }
        exec(textwrap.dedent(own), scope)
        sleep = asyncio.sleep

        async def drive():
            await scope['_boot_immich_sync'](None)
            while len(calls) < 3:
                await sleep(0.01)
            await scope['_stop_immich_sync'](None)

        async def limited():
            await asyncio.wait_for(drive(), 10)

        with patch.object(asyncio, 'sleep', lambda _seconds: sleep(0)):
            asyncio.run(limited())
        self.assertEqual(calls[:3], [(True, True, True)] * 3)

    def test_admin_page_can_stop_following(self):
        page = self.source('admin/web/index.html')
        for element in ('btnPfImmichRemove', 'btnPfImmichRestore', 'pfImmichPill', 'pfImmichBar'):
            self.assertEqual(len(re.findall(f'id="{element}"', page)), 1, element)


if __name__ == '__main__':
    unittest.main()
