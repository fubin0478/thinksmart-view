from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import UUID

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'system' / 'bin'))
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
        server_thread = Thread(target=self.server.serve_forever, daemon=True)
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
        self.assertIn('拒绝访问', photos.immich_status(self.state)['last_error'])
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
        result = photos._immich_assets(self.config)
        self.assertEqual(set(result), set(self.ids))
        calls = [body for path, body in self.requests if path == '/api/search/metadata']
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


if __name__ == '__main__':
    unittest.main()
