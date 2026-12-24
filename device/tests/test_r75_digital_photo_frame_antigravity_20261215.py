#!/opt/thinksmart-addons/venv/bin/python
"""r75 (Antigravity, 2026-12-15): Digital Photo Frame (电子相框) end-to-end tests.

Covers:
1. Shared `thinksmart_photos` engine: EXIF orientation & date extraction, WebP transcoding,
   landscape/portrait detection, dominant backdrop color, album CRUD, batch edit/delete, quota guards.
2. NAS (WebDAV + SMB) security guards (loopback/link-local/SSRF rejection, credential redaction)
   and real local WebDAV PROPFIND + incremental sync against a mock HTTP WebDAV server.
3. `thinksmart-home` photo playback APIs, WebP serving, ETag/304, and XiaoZhi voice tool endpoint
   (`open`, `close`, `next`, `prev`, `pause`, `resume`, `album`, `status`).
4. `thinksmart-admin` photo upload/CRUD/control/NAS endpoints.
5. Screensaver `'photo'` style integration across `device.py`, `home_overlay.js`, `home/web/index.html`,
   `admin/web/index.html`, `apps.json`, `thinksmart_themes.py`, `mcp.py`, and `bridge.py`.
"""
from __future__ import annotations

import asyncio
import base64
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import socketserver
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.dont_write_bytecode = True

try:
    import aiohttp
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:
    aiohttp = None

try:
    from PIL import Image
except ImportError:
    Image = None

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
HOME_PY = (DEV_DIR / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
HOME_HTML = (DEV_DIR / 'home' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-home/index.html')
HOME_APPS = (DEV_DIR / 'home' / 'web' / 'apps.json') if IS_REPO else Path('/usr/local/share/thinksmart-home/apps.json')
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')
OVERLAY_JS = (DEV_DIR / 'monitor' / 'web' / 'home_overlay.js') if IS_REPO else Path('/usr/local/share/thinksmart-monitor/home_overlay.js')
CLIENT_ROOT = (
    (DEV_DIR / 'xiaozhi-client') if IS_REPO
    else (Path('/opt/thinksmart/client/1.0.0-self') if Path('/opt/thinksmart/client/1.0.0-self').is_dir()
          else Path('/opt/thinksmart/client/current'))
)

os.environ.setdefault('THINKSMART_PHOTOS_MIN_FREE_BYTES', str(32 << 20))      # /tmp is 128 MB on the 10-inch screen

for _p in (str(SYS_BIN), str(CLIENT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _make_jpeg_bytes(w: int, h: int, color=(60, 120, 200), exif_date: str = '', exif_ori: int = 0) -> bytes:
    im = Image.new('RGB', (w, h), color)
    buf = io.BytesIO()
    kw = {'format': 'JPEG', 'quality': 90}
    if exif_date or exif_ori:
        ex = im.getexif()
        if exif_date:
            ex[36867] = f'{exif_date} 14:30:00'
        if exif_ori:
            ex[274] = exif_ori
        kw['exif'] = ex.tobytes()
    im.save(buf, **kw)
    return buf.getvalue()


@unittest.skipIf(Image is None, 'Pillow required')
class PhotoEngineTests(unittest.TestCase):
    def setUp(self):
        self.ph = _load_mod('thinksmart_photos_r75', SYS_BIN / 'thinksmart_photos.py')

    def test_damaged_port_in_saved_photo_reference_does_not_abort_sync(self):
        for bad in ('https://photos.example:abc/a.jpg', 'http://photos.example:65537/a.jpg',
                    'https://photos.example:0/a.jpg'):
            with self.subTest(url=bad):
                self.assertIsNone(self.ph._remote_ref_key('webdav', bad))
        self.assertEqual(self.ph._remote_ref_key('webdav', 'https://PHOTOS.example:443/a.jpg'),
                         self.ph._remote_ref_key('webdav', 'https://photos.example/a.jpg'))

    def test_01_ingest_albums_edit_delete_and_exif(self):
        with tempfile.TemporaryDirectory() as td:
            st_dir = Path(td)
            land_raw = _make_jpeg_bytes(1800, 1000, (120, 180, 90), exif_date='2026:08:15')
            # Stored as landscape 4032x3024 with EXIF Orientation=6 (90° CW) -> must auto-rotate to upright portrait <= 800x1280!
            port_raw = _make_jpeg_bytes(2400, 1800, (200, 90, 140), exif_ori=6)

            p1 = self.ph.ingest_photo_bytes(land_raw, filename='beach.jpg', caption='三亚海边', home_state=st_dir)
            p2 = self.ph.ingest_photo_bytes(port_raw, filename='kid.jpg', home_state=st_dir)
            self.assertEqual(p1['orientation'], 'landscape')
            self.assertLessEqual(p1['w'], 1280)
            self.assertLessEqual(p1['h'], 800)
            self.assertEqual(p1['taken_at'], '2026-08-15')
            self.assertEqual(p2['orientation'], 'portrait')
            self.assertLessEqual(p2['w'], 800)
            self.assertLessEqual(p2['h'], 1280)
            self.assertGreater(p2['h'], p2['w'])
            self.assertTrue(self.ph.resolve_photo_file(p1['id'], home_state=st_dir).is_file())
            self.assertTrue(self.ph.resolve_photo_file(p1['id'], thumb=True, home_state=st_dir).is_file())
            # Path traversal must be rejected
            self.assertIsNone(self.ph.resolve_photo_file('../index.json', home_state=st_dir))

            # Local drop-box auto-ingest: raw EXIF-rotated photo dropped in photos/import/ is auto-fixed, resized, and original removed; corrupt files are quarantined!
            imp_dir = st_dir / 'photos' / 'import'
            imp_dir.mkdir(parents=True, exist_ok=True)
            drop_fp = imp_dir / 'dropped_sideways.jpg'
            drop_fp.write_bytes(_make_jpeg_bytes(2000, 1500, (80, 140, 220), exif_ori=6))
            corrupt_fp = imp_dir / 'bad_corrupt.jpg'
            corrupt_fp.write_bytes(b'not-a-valid-image-payload-1234567890')
            self.assertTrue(self.ph.has_local_inbox_files(st_dir))
            imp_res = self.ph.ingest_local_inbox(st_dir, min_age_sec=0.0)
            self.assertEqual(imp_res['imported'], 1)
            self.assertEqual(imp_res['failed'], 1)
            self.assertFalse(drop_fp.exists())
            self.assertFalse(corrupt_fp.exists())
            self.assertTrue(any(p.name.endswith('_bad_corrupt.jpg') for p in (imp_dir / '.failed').iterdir()))
            self.assertFalse(self.ph.has_local_inbox_files(st_dir))
            lib_imp = self.ph.list_library(st_dir)
            dropped_rec = next((x for x in lib_imp['photos'] if x['name'] == 'dropped_sideways.jpg'), None)
            self.assertIsNotNone(dropped_rec)
            self.assertEqual(dropped_rec['orientation'], 'portrait')
            self.assertLessEqual(dropped_rec['w'], 800)
            self.assertLessEqual(dropped_rec['h'], 1280)
            # optimize_existing_local_photos marks opt_v=1 so second pass is a clean 0-work no-op
            opt1 = self.ph.optimize_existing_local_photos(st_dir)
            self.assertTrue(opt1['ok'])
            opt2 = self.ph.optimize_existing_local_photos(st_dir)
            self.assertEqual(opt2['optimized'], 0)
            self.ph.delete_photos([dropped_rec['id']], home_state=st_dir)

            # Album CRUD
            c_res = self.ph.mutate_album('create', name='旅行记忆', home_state=st_dir)
            aid = c_res['album_id']
            self.ph.update_photos([p1['id']], {'album': aid, 'favorite': True}, home_state=st_dir)
            pb_fav = self.ph.list_playback(st_dir, album_override='__fav__')
            self.assertEqual([x['id'] for x in pb_fav['photos']], [p1['id']])

            # Deleting album moves its photos safely back to default
            self.ph.mutate_album('delete', album_id=aid, home_state=st_dir)
            lib = self.ph.list_library(st_dir)
            by_id = {x['id']: x for x in lib['photos']}
            self.assertEqual(by_id[p1['id']]['album'], 'default')

            # Hide, date validation & delete
            self.ph.update_photos([p2['id']], {'hidden': True, 'taken_at': '2026/09/01'}, home_state=st_dir)
            lib_d = {x['id']: x for x in self.ph.list_library(st_dir)['photos']}
            self.assertEqual(lib_d[p2['id']]['taken_at'], '2026-09-01')
            with self.assertRaises(self.ph.PhotoError):
                self.ph.update_photos([p2['id']], {'taken_at': '2026-13-99'}, home_state=st_dir)
            self.assertEqual(len(self.ph.list_playback(st_dir)['photos']), 1)
            self.ph.delete_photos([p1['id'], p2['id']], home_state=st_dir)
            self.assertEqual(self.ph.list_library(st_dir)['storage']['count'], 0)
            self.assertIsNone(self.ph.resolve_photo_file(p1['id'], home_state=st_dir))

    def test_02_nas_ssrf_guards_and_webdav_sync(self):
        with tempfile.TemporaryDirectory() as td:
            st_dir = Path(td)
            # Loopback & link-local SSRF must be rejected
            for bad in (
                {'protocol': 'webdav', 'host': 'http://127.0.0.1:8090'},
                {'protocol': 'webdav', 'host': 'http://169.254.169.254/latest'},
                {'protocol': 'webdav', 'host': 'http://localhost:5005'},
                {'protocol': 'smb', 'host': '127.0.0.1', 'share': 'photos'},
            ):
                with self.assertRaises(self.ph.PhotoError):
                    self.ph.save_nas_config(bad, home_state=st_dir)

            # SMB2/3 target parsing (including /volume1/<share> & UNC path handling)
            self.assertEqual(
                self.ph._parse_smb_target({'host': '192.168.1.20', 'share': 'photo', 'path': '/'}),
                ('192.168.1.20', 445, 'photo', []),
            )
            self.assertEqual(
                self.ph._parse_smb_target({'host': '192.168.1.20', 'share': '/volume1/photo', 'path': '/'}),
                ('192.168.1.20', 445, 'photo', []),
            )
            self.assertEqual(
                self.ph._parse_smb_target({'host': '192.168.1.20', 'share': 'photo', 'path': '/volume1/photo/2026'}),
                ('192.168.1.20', 445, 'photo', ['2026']),
            )
            self.assertEqual(
                self.ph._parse_smb_target({'host': r'\\192.168.1.20\photo\trip', 'share': '', 'path': '/'}),
                ('192.168.1.20', 445, 'photo', ['trip']),
            )

            # Password redaction & preservation
            self.ph.save_nas_config({
                'enabled': True, 'protocol': 'webdav', 'host': 'http://192.168.50.10:5005',
                'path': '/photos', 'username': 'fu', 'password': 'secret-nas-password',
            }, home_state=st_dir)
            lib_red = self.ph.list_library(st_dir, redact_nas=True)
            self.assertEqual(lib_red['nas']['password'], '')
            self.assertTrue(lib_red['nas']['has_password'])
            # Blank password update keeps existing password when host/username unchanged
            self.ph.save_nas_config({'path': '/family', 'password': ''}, home_state=st_dir)
            lib_raw = self.ph.list_library(st_dir, redact_nas=False)
            self.assertEqual(lib_raw['nas']['password'], 'secret-nas-password')
            # Changing host with blank password MUST NOT leak old credentials to new host
            self.ph.save_nas_config({'host': 'http://192.168.50.99:5005', 'password': ''}, home_state=st_dir)
            lib_chg = self.ph.list_library(st_dir, redact_nas=False)
            self.assertEqual(lib_chg['nas']['password'], '')

            # End-to-end WebDAV PROPFIND + incremental sync against local mock server (bypass host guard only for test)
            jpg_a = _make_jpeg_bytes(800, 600, (40, 160, 220))
            jpg_b = _make_jpeg_bytes(600, 900, (220, 120, 60))

            class FakeDav(http.server.BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_PROPFIND(self):
                    auth = self.headers.get('Authorization', '')
                    want = 'Basic ' + base64.b64encode(b'fu:pass123').decode('ascii')
                    if auth != want:
                        self.send_response(401)
                        self.end_headers()
                        return
                    xml = (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<d:multistatus xmlns:d="DAV:">'
                        '<d:response><d:href>/dav/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>'
                        '<d:response><d:href>/dav/one.jpg</d:href><d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>'
                        '<d:response><d:href>/dav/two.jpg</d:href><d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>'
                        '<d:response><d:href>/dav/readme.txt</d:href><d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>'
                        '</d:multistatus>'
                    ).encode('utf-8')
                    self.send_response(207)
                    self.send_header('Content-Type', 'application/xml')
                    self.send_header('Content-Length', str(len(xml)))
                    self.end_headers()
                    self.wfile.write(xml)

                def do_GET(self):
                    if self.path.startswith('/redir'):
                        self.send_response(302)
                        self.send_header('Location', 'http://127.0.0.1:8090/secret')
                        self.end_headers()
                        return
                    body = jpg_a if self.path.endswith('/one.jpg') else jpg_b
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/jpeg')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = socketserver.TCPServer(('127.0.0.1', 0), FakeDav)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                with mock.patch.object(self.ph, '_assert_safe_nas_host', lambda _h: None):
                    # 1) Default 'stream' mode: 0 local disk bytes, on-demand WebP + RAM rolling window prefetch
                    self.ph.save_nas_config({
                        'enabled': True, 'protocol': 'webdav', 'mode': 'stream', 'host': f'http://127.0.0.1:{port}',
                        'path': '/dav', 'username': 'fu', 'password': 'pass123', 'album': 'nas',
                    }, home_state=st_dir)
                    tst = self.ph.test_nas_connection(home_state=st_dir)
                    self.assertTrue(tst['ok'])
                    self.assertEqual(tst['image_count'], 2)
                    st1 = self.ph.sync_nas_blocking(home_state=st_dir)
                    self.assertTrue(st1['ok'])
                    self.assertEqual(st1['added'], 2)
                    lib_s = self.ph.list_library(st_dir)
                    self.assertEqual(lib_s['storage']['used_bytes'], 0)
                    self.assertEqual(lib_s['storage']['remote_count'], 2)
                    self.assertEqual(lib_s['storage']['local_count'], 0)
                    # remote_ref must never leak to public library JSON
                    self.assertTrue(all('remote_ref' not in p and p['remote'] is True for p in lib_s['photos']))

                    pids = [p['id'] for p in lib_s['photos']]
                    rev_before = lib_s['rev']
                    pf_res = self.ph.prefetch_photos(pids, home_state=st_dir, wait_first=True)
                    self.assertTrue(pf_res['ok'])
                    self.assertGreaterEqual(len(pf_res['cached']), 1)
                    raw_w, etag_w, meta_w, is_rem = self.ph.load_photo_media(pids[0], thumb=False, home_state=st_dir)
                    self.assertTrue(is_rem)
                    self.assertEqual(raw_w[:4], b'RIFF')
                    self.assertEqual(raw_w[8:12], b'WEBP')
                    self.assertIn(meta_w.get('orientation'), ('landscape', 'portrait', 'square'))
                    # Still 0 disk files created for stream photos!
                    self.assertEqual(list((st_dir / 'photos' / 'display').glob('*.webp')), [])
                    # Learned metadata persisted in meta_cache.json (survives fresh RAM / cross-process) WITHOUT bumping rev!
                    self.assertTrue((st_dir / 'photos' / 'meta_cache.json').is_file())
                    self.ph.clear_ram_cache()
                    lib_after = self.ph.list_library(st_dir)
                    self.assertEqual(lib_after['rev'], rev_before)
                    by_id_after = {p['id']: p for p in lib_after['photos']}
                    self.assertIn(by_id_after[pids[0]]['orientation'], ('landscape', 'portrait', 'square'))

                    # WebDAV 302 redirect must be blocked (SSRF / auth leak guard)
                    with self.assertRaises(self.ph.PhotoError):
                        self.ph._webdav_download(
                            f'http://127.0.0.1:{port}/redir',
                            {'protocol': 'webdav', 'host': f'http://127.0.0.1:{port}', 'username': 'fu', 'password': 'pass123'},
                        )

                    # Second stream refresh is incremental -> 0 added, 2 skipped
                    st2 = self.ph.sync_nas_blocking(home_state=st_dir)
                    self.assertEqual(st2['added'], 0)
                    self.assertEqual(st2['skipped'], 2)

                    # 1.5) Selectively localize one NAS-streamed photo in-place -> converts to native upright WebP on disk, keeps favorite!
                    self.ph.update_photos([pids[0]], {'favorite': True}, home_state=st_dir)
                    loc_res = self.ph.localize_photos([pids[0]], home_state=st_dir)
                    self.assertEqual(loc_res['localized'], 1)
                    by_loc = {p['id']: p for p in loc_res['photos']}
                    self.assertFalse(by_loc[pids[0]]['remote'])
                    self.assertTrue(by_loc[pids[0]]['favorite'])
                    self.assertTrue(by_loc[pids[1]]['remote'])
                    self.assertGreater(by_loc[pids[0]]['size_bytes'], 0)
                    self.assertTrue(self.ph.resolve_photo_file(pids[0], home_state=st_dir).is_file())

                    # 2) Switch to 'cache' mode -> downloads remaining local WebP in-place; switch back to 'stream' reclaims auto-cached photo while preserving pinned_local & favorite
                    self.ph.save_nas_config({'mode': 'cache'}, home_state=st_dir)
                    st3 = self.ph.sync_nas_blocking(home_state=st_dir)
                    self.assertEqual(st3['added'], 1)
                    self.assertEqual(st3['skipped'], 1)
                    lib_c = self.ph.list_library(st_dir)
                    self.assertGreater(lib_c['storage']['used_bytes'], 0)
                    self.assertEqual(lib_c['storage']['local_count'], 2)
                    self.ph.save_nas_config({'mode': 'stream'}, home_state=st_dir)
                    self.ph.sync_nas_blocking(home_state=st_dir)
                    lib_back = self.ph.list_library(st_dir)
                    by_back = {p['id']: p for p in lib_back['photos']}
                    self.assertFalse(by_back[pids[0]]['remote'])
                    self.assertTrue(by_back[pids[0]]['favorite'])
                    self.assertTrue(by_back[pids[1]]['remote'])
                    self.assertEqual(by_back[pids[1]]['size_bytes'], 0)
                    self.assertEqual(lib_back['storage']['local_count'], 1)
                    self.assertEqual(lib_back['storage']['remote_count'], 1)
            finally:
                srv.shutdown()
                srv.server_close()


class PhotoFrameIntegrationContracts(unittest.TestCase):
    def test_01_screensaver_and_voice_tool_contracts(self):
        dev = _load_mod('device_r75', CLIENT_ROOT / 'thinksmart_client' / 'device.py')
        self.assertIn('photo', dev.SCREENSAVER_STYLES)
        norm = dev.normalize_screensaver({'style': 'photo', 'minutes': 3, 'enabled': True, 'night_skip': False})
        self.assertEqual(norm['style'], 'photo')

        bridge = _load_mod('bridge_r75', CLIENT_ROOT / 'thinksmart_client' / 'bridge.py')
        self.assertIn('self.home.photos', bridge._MY_TOOLS)
        self.assertTrue(any(t['name'] == 'self.home.photos' for t in bridge.MUSIC_TOOLS))

        apps = json.loads(HOME_APPS.read_text(encoding='utf-8'))
        self.assertTrue(any(a['id'] == 'photos' and a['action']['type'] == 'photos' for a in apps['apps']))

        themes = _load_mod('themes_r75', SYS_BIN / 'thinksmart_themes.py')
        self.assertIn('photos', themes.default_dock_order('classic'))

        # Static UI markers + zero fractional px in admin CSS
        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        for mk in ("id: 'photos'", 'photos: \'photos\'', 'data-view="photos"', 'id="pfGrid"', 'id="pfNasProto"', 'id="pfNasMode"', 'id="pfSaverSel"', 'api/photos/upload', 'pfPumpThumbQueue', 'btnPfLoadMore'):
            self.assertIn(mk, adm_html)
        adm_css = '\n'.join(re.findall(r'<style[^>]*>(.*?)</style>', adm_html, re.S))
        self.assertEqual(re.findall(r'\d+\.\d+px', adm_css), [])

        home_html = HOME_HTML.read_text(encoding='utf-8')
        for mk in ('id="photoFramePage"', 'id="pfStage" data-own-drag="1"', 'function openPhotoFrame()', 'function handlePhotoStateSync(', '/api/home/photos', '/api/home/photos/prefetch', 'pfRebuildFutureSlides', 'lastTouchAt', "const photo = typeof pfOpen === 'function' && pfOpen();", 'body.no-photos .app[data-app="photos"]', "if (a.id === 'photos' && !pluginOn('photos')) return;"):
            self.assertIn(mk, home_html)
        pf_stage_idx = home_html.index("const page = $('photoFramePage'), stage = $('pfStage');")
        self.assertIn('if (e.cancelable) e.preventDefault();', home_html[pf_stage_idx:pf_stage_idx + 500])
        muse_css = home_html[home_html.index('<style id="muse-page-css">'):home_html.index('</head>')]
        self.assertEqual(re.findall(r'\d+\.\d+px', muse_css), [])

        ov_js = OVERLAY_JS.read_text(encoding='utf-8')
        for mk in ("'photo'", '电子相框', 'id="tsSvPhoto"', '__tsOpenHomePhotos', 'svpPrefetch', 'svpActive', 'photo_cmd_seq', '!!svHold.photo', "pluginOn('photos')", 'svAvailStyles'):
            self.assertIn(mk, ov_js)

        web_src = (CLIENT_ROOT / 'thinksmart_client' / 'web.py').read_text(encoding='utf-8')
        self.assertIn("app.router.add_get('/api/screensaver'", web_src)

    @unittest.skipIf(aiohttp is None or Image is None, 'aiohttp and Pillow required')
    def test_02_home_photo_http_and_voice_tool_endpoints(self):
        home_mod = _load_mod('thinksmart_home_r75', HOME_PY)

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                st_dir = Path(td)
                ph = _load_mod('thinksmart_photos_r75_http', SYS_BIN / 'thinksmart_photos.py')
                entry = ph.ingest_photo_bytes(_make_jpeg_bytes(1000, 800), filename='demo.jpg', caption='客厅测试', home_state=st_dir)
                with mock.patch.object(home_mod, 'STATE', st_dir), \
                        mock.patch.object(home_mod, 'CONFIG_PATH', st_dir / 'config.json'), \
                        mock.patch.object(home_mod, 'MSG_PATH', st_dir / 'messages.json'), \
                        mock.patch.object(home_mod, 'COUNTDOWN_PATH', st_dir / 'countdowns.json'):
                    app = home_mod.make_app()
                    async with TestClient(TestServer(app)) as cli:
                        hdr = {'Host': '127.0.0.1:8095'}
                        r_list = await cli.get('/api/home/photos', headers=hdr)
                        self.assertEqual(r_list.status, 200)
                        d_list = await r_list.json()
                        self.assertEqual(len(d_list['photos']), 1)
                        self.assertEqual(d_list['photos'][0]['caption'], '客厅测试')

                        r_img = await cli.get(f"/api/home/photos/file/{entry['id']}", headers=hdr)
                        self.assertEqual(r_img.status, 200)
                        self.assertEqual(r_img.content_type, 'image/webp')
                        etag = r_img.headers.get('ETag')
                        r_304 = await cli.get(f"/api/home/photos/file/{entry['id']}", headers={**hdr, 'If-None-Match': etag})
                        self.assertEqual(r_304.status, 304)

                        # Voice tool requires internal header
                        r_forb = await cli.post('/api/home/photos/tool', json={'action': 'open'}, headers=hdr)
                        self.assertEqual(r_forb.status, 403)
                        ihdr = {**hdr, 'X-TS-Internal': '1'}
                        r_st = await cli.post('/api/home/photos/tool', json={'action': 'status'}, headers=ihdr)
                        self.assertEqual(r_st.status, 200)
                        self.assertIn('1 张照片', (await r_st.json())['text'])
                        r_op = await cli.post('/api/home/photos/tool', json={'action': 'open'}, headers=ihdr)
                        self.assertEqual(r_op.status, 200)
                        self.assertIn('已打开电子相框', (await r_op.json())['text'])

                        # Inbox exposes photo_cmd_seq / action / fresh so subpages route back to Home
                        r_inb = await cli.get('/api/home/inbox', headers=hdr)
                        self.assertEqual(r_inb.status, 200)
                        d_inb = await r_inb.json()
                        self.assertGreaterEqual(d_inb.get('photo_cmd_seq', 0), 1)
                        self.assertEqual(d_inb.get('photo_cmd_action'), 'open')
                        self.assertTrue(d_inb.get('photo_cmd_fresh'))

                        # Prefetch endpoint accepts ids and responds cleanly
                        r_pf = await cli.post('/api/home/photos/prefetch', json={'ids': [entry['id']]}, headers=hdr)
                        self.assertEqual(r_pf.status, 200)
                        self.assertTrue((await r_pf.json()).get('ok'))

                        # When photos plugin is disabled, playback/tool/file endpoints gate cleanly
                        if home_mod._ts_plugins is not None:
                            with mock.patch.object(home_mod._ts_plugins, 'is_plugin_enabled', side_effect=lambda pid: pid != 'photos'):
                                r_off = await cli.get('/api/home/photos', headers=hdr)
                                self.assertEqual(r_off.status, 503)
                                r_file_off = await cli.get(f"/api/home/photos/file/{entry['id']}", headers=hdr)
                                self.assertEqual(r_file_off.status, 404)
                                r_tool_off = await cli.post('/api/home/photos/tool', json={'action': 'open'}, headers=ihdr)
                                self.assertEqual(r_tool_off.status, 200)
                                d_tool_off = await r_tool_off.json()
                                self.assertFalse(d_tool_off.get('ok'))
                                self.assertTrue(d_tool_off.get('disabled'))

        asyncio.run(_run())

    @unittest.skipIf(Image is None, 'Pillow required')
    def test_05_round2_ssrf_pinned_local_slim_size_and_meta_prune(self):
        ph = _load_mod('thinksmart_photos_r75_r2', SYS_BIN / 'thinksmart_photos.py')
        # 1. IPv4-mapped IPv6 SSRF blocked
        for bad_ip in ('::ffff:127.0.0.1', '::ffff:169.254.169.254', '::ffff:0.0.0.0'):
            with self.assertRaises(ph.PhotoError):
                ph._assert_safe_nas_host(bad_ip)

        with tempfile.TemporaryDirectory() as td:
            hs = Path(td)
            # 2. IPv6 SMB host accepted without split(':') corruption
            res_v6 = ph.save_nas_config(
                {'protocol': 'smb', 'host': '[fd00::10]', 'share': '', 'path': '/'},
                home_state=hs,
            )
            self.assertTrue(res_v6['ok'])

            # 3. list_playback (slim=True) emits non-zero size_bytes for local photos
            raw_img = _make_jpeg_bytes(900, 600)
            entry = ph.ingest_photo_bytes(
                raw_img,
                filename='pinned.jpg',
                album='nas',
                source='webdav',
                source_key='webdav:pinned-key',
                pinned_local=True,
                home_state=hs,
            )
            pb = ph.list_playback(hs)
            self.assertEqual(len(pb['photos']), 1)
            self.assertGreater(pb['photos'][0].get('size_bytes', 0), 0)

            # 4. pinned_local survives prune_missing in both stream and cache modes
            ph.save_nas_config(
                {'enabled': True, 'protocol': 'webdav', 'mode': 'stream', 'host': 'http://192.168.50.10:5005', 'path': '/photos', 'prune_missing': True},
                home_state=hs,
            )
            with mock.patch.object(ph, '_collect_webdav_images', return_value=[]):
                ph.sync_nas_blocking(hs, prefetch_after=False)
            lib1 = ph.list_library(hs)
            self.assertEqual(len(lib1['photos']), 1)
            self.assertEqual(lib1['photos'][0]['id'], entry['id'])

            ph.save_nas_config({'mode': 'cache', 'prune_missing': True}, home_state=hs)
            with mock.patch.object(ph, '_collect_webdav_images', return_value=[]):
                ph.sync_nas_blocking(hs, prefetch_after=False)
            lib2 = ph.list_library(hs)
            self.assertEqual(len(lib2['photos']), 1)
            self.assertEqual(lib2['photos'][0]['id'], entry['id'])

            # 5. Stale RAM/disk meta_cache never overrides local photo dimensions
            root = ph.photos_root(hs)
            ph._persist_meta_entry(root, entry['id'], {'w': 320, 'h': 200, 'orientation': 'landscape', 'bg_color': '#000000', 'taken_at': '2020-01-01'})
            lib3 = ph.list_library(hs)
            self.assertEqual(lib3['photos'][0]['w'], entry['w'])
            self.assertEqual(lib3['photos'][0]['h'], entry['h'])

    @unittest.skipIf(Image is None, 'Pillow required')
    def test_06_header_probe_collage_reliability_and_watchdog_contracts(self):
        ph = _load_mod('thinksmart_photos_r75_r6', SYS_BIN / 'thinksmart_photos.py')
        self.assertGreaterEqual(ph.RAM_DISPLAY_WINDOW, 12)
        self.assertGreaterEqual(ph.PREFETCH_BATCH_SIZE, 6)

        # 1. Fast header-only probe handles EXIF-rotated JPEG, truncated PNG, and square WebP without full pixel decode
        jpg_rot = _make_jpeg_bytes(2400, 1600, (90, 130, 200), exif_date='2025:05:20', exif_ori=6)
        m_jpg = ph._probe_image_header_meta(jpg_rot[:8192], fallback_name='IMG_001.jpg')
        self.assertIsNotNone(m_jpg)
        self.assertEqual(m_jpg['orientation'], 'portrait')
        self.assertGreater(m_jpg['h'], m_jpg['w'])
        self.assertEqual(m_jpg['taken_at'], '2025-05-20')

        png_buf = io.BytesIO()
        Image.new('RGB', (1600, 1000), (30, 140, 80)).save(png_buf, format='PNG')
        m_png = ph._probe_image_header_meta(png_buf.getvalue()[:512], fallback_name='20240901_trip.png')
        self.assertIsNotNone(m_png)
        self.assertEqual(m_png['orientation'], 'landscape')
        self.assertEqual(m_png['taken_at'], '2024-09-01')

        webp_buf = io.BytesIO()
        Image.new('RGB', (900, 900), (180, 90, 60)).save(webp_buf, format='WEBP')
        m_sq = ph._probe_image_header_meta(webp_buf.getvalue()[:512], fallback_name='sq.webp')
        self.assertIsNotNone(m_sq)
        self.assertEqual(m_sq['orientation'], 'square')

        # 2. _persist_meta_entry never wipes a real dominant bg_color with default fallback from a header probe
        with tempfile.TemporaryDirectory() as td:
            root = ph.photos_root(Path(td))
            pid = 'a1b2c3d4e5f6'
            ph._persist_meta_entry(root, pid, {'w': 800, 'h': 1067, 'orientation': 'portrait', 'bg_color': '#2b1f24', 'taken_at': '2025-05-20'})
            ph._persist_meta_entry(root, pid, {'w': 800, 'h': 1067, 'orientation': 'portrait', 'bg_color': '#12151f', 'taken_at': ''}, preserve_larger_dims=True)
            saved = json.loads((root / 'meta_cache.json').read_text(encoding='utf-8'))
            self.assertEqual(saved[pid]['bg_color'], '#2b1f24')
            self.assertEqual(saved[pid]['taken_at'], '2025-05-20')

        # 3. Frontend playback timeout, GC-rooted preload, canvas cleanup, watchdog, and CSS grid collage contracts
        home_html = HOME_HTML.read_text(encoding='utf-8')
        for mk in (
            'grid-template-columns: minmax(0, 1fr) minmax(0, 1fr)',
            'pfInflightImgs',
            'function pfClearLayer(',
            'tsFrostTmp',
            'pfPhotoOri',
            'pfLastAdvanceAt',
            'pfMetaPollT',
            'pfLoadRetryT',
            'unknown_count',
        ):
            self.assertIn(mk, home_html)

        ov_js = OVERLAY_JS.read_text(encoding='utf-8')
        for mk in (
            'grid-template-columns:minmax(0,1fr) minmax(0,1fr)',
            'svpInflightImgs',
            'svpClearLayer',
            'svpPairList',
            'svpLastAdvanceAt',
            'svpMetaT',
        ):
            self.assertIn(mk, ov_js)

    @unittest.skipIf(Image is None, 'Pillow required')
    def test_07_round2_deep_audit_regressions(self):
        ph = _load_mod('thinksmart_photos_r75_r7', SYS_BIN / 'thinksmart_photos.py')

        # 1. WebP VP8X with EXIF flag (bit 3 = 0x08) must defer to full decode (return None)
        vp8x_exif = b'RIFF' + (1000).to_bytes(4, 'little') + b'WEBP' + b'VP8X' + (10).to_bytes(4, 'little') + bytes([0x08, 0, 0, 0]) + (999).to_bytes(3, 'little') + (799).to_bytes(3, 'little')
        self.assertIsNone(ph._probe_webp_header_dims(vp8x_exif))
        vp8x_plain = b'RIFF' + (1000).to_bytes(4, 'little') + b'WEBP' + b'VP8X' + (10).to_bytes(4, 'little') + bytes([0x00, 0, 0, 0]) + (999).to_bytes(3, 'little') + (799).to_bytes(3, 'little')
        self.assertEqual(ph._probe_webp_header_dims(vp8x_plain), (1000, 800))

        # 2. Truncated PNG with pre-IDAT eXIf Orientation=6 probes as upright portrait
        png_im = Image.new('RGB', (1600, 1000), (40, 120, 180))
        ex = png_im.getexif()
        ex[274] = 6
        ex[36867] = '2025:11:11 10:00:00'
        pbuf = io.BytesIO()
        png_im.save(pbuf, format='PNG', exif=ex.tobytes())
        m_png_rot = ph._probe_image_header_meta(pbuf.getvalue()[:512], fallback_name='rot.png')
        self.assertIsNotNone(m_png_rot)
        self.assertEqual(m_png_rot['orientation'], 'portrait')
        self.assertGreater(m_png_rot['h'], m_png_rot['w'])
        self.assertEqual(m_png_rot['taken_at'], '2025-11-11')

        # 3. _persist_meta_entry never mixes mismatched orientation dims (e.g. stale landscape dims onto upright portrait)
        with tempfile.TemporaryDirectory() as td:
            hs = Path(td)
            root = ph.photos_root(hs)
            pid = '112233445566'
            ph._persist_meta_entry(root, pid, {'w': 1067, 'h': 800, 'orientation': 'landscape', 'bg_color': '#12151f', 'taken_at': ''})
            ph._persist_meta_entry(root, pid, {'w': 240, 'h': 320, 'orientation': 'portrait', 'bg_color': '#201824', 'taken_at': ''}, preserve_larger_dims=True)
            saved = json.loads((root / 'meta_cache.json').read_text(encoding='utf-8'))
            self.assertEqual(saved[pid]['orientation'], 'portrait')
            self.assertLess(saved[pid]['w'], saved[pid]['h'])

            # 4. Empty taken_at patch on an unprobed photo without prior date does NOT permanently suppress future EXIF
            p_raw = _make_jpeg_bytes(900, 600)
            rec = ph.ingest_photo_bytes(p_raw, filename='nodate.jpg', home_state=hs)
            ph.update_photos([rec['id']], {'caption': '新标题', 'taken_at': ''}, home_state=hs)
            idx_after = ph._read_index_unlocked(root)
            r_now = next(x for x in idx_after['photos'] if x['id'] == rec['id'])
            self.assertFalse(r_now['taken_at_cleared'])
            # Explicit clear of a non-empty date DOES set taken_at_cleared
            ph.update_photos([rec['id']], {'taken_at': '2025-07-07'}, home_state=hs)
            ph.update_photos([rec['id']], {'taken_at': ''}, home_state=hs)
            idx_after2 = ph._read_index_unlocked(root)
            r_now2 = next(x for x in idx_after2['photos'] if x['id'] == rec['id'])
            self.assertTrue(r_now2['taken_at_cleared'])

            # 5. localize_photos require_existing_id refuses to resurrect a concurrently deleted photo
            with self.assertRaises(ph.PhotoError) as ctx_res:
                ph.ingest_photo_bytes(p_raw, filename='gone.jpg', require_existing_id='deadbeefcafe', home_state=hs)
            self.assertEqual(ctx_res.exception.status, 404)

        # 6. Background NAS circuit breaker trips on 401/502 and resets cleanly
        ph._reset_bg_nas_backoff()
        self.assertFalse(ph._bg_nas_backoff_active())
        self.assertGreaterEqual(ph._trip_bg_nas_backoff(ph.PhotoError('auth', 401)), 60.0)
        self.assertTrue(ph._bg_nas_backoff_active())
        ph._reset_bg_nas_backoff()
        self.assertFalse(ph._bg_nas_backoff_active())

        # 7. Round-2 frontend/screensaver/admin reliability markers
        home_html = HOME_HTML.read_text(encoding='utf-8')
        for mk in (
            'pfAbortInflight',
            'pfFetching',
            'pfNeedRelayout',
            'pfShownItems',
            'pfMutating',
            'pfFlushFitSave',
            'pfResetStagePtr',
            'pf-empty-on',
            'd.photoCmd',
        ):
            self.assertIn(mk, home_html)
        ov_js = OVERLAY_JS.read_text(encoding='utf-8')
        for mk in (
            'svpFetching',
            'svpAbortInflight',
            'svpCheckRevRefresh',
            'svpNeedRelayout',
            '--svp-kb-d',
            'photoCmd:',
        ):
            self.assertIn(mk, ov_js)
        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        for mk in ('_pfThumbInflight', '_pfEditOrigDate', 'clear_taken_at', 'accept="image/*,.heic,.heif"', 'id="pfNasWarn"'):
            self.assertIn(mk, adm_html)

    @unittest.skipIf(Image is None, 'Pillow required')
    def test_08_deep_nas_scan_warnings_and_heic_support(self):
        ph = _load_mod('thinksmart_photos_r75_r8', SYS_BIN / 'thinksmart_photos.py')
        self.assertGreaterEqual(ph.NAS_SCAN_MAX_DEPTH, 4)
        self.assertGreaterEqual(ph.NAS_SCAN_MAX_DIRS, 500)
        self.assertIn('.heic', ph.VALID_IMAGE_EXTS)
        self.assertIn('.heif', ph.VALID_IMAGE_EXTS)

        # 1. HEIF magic detection (accept HEIC/HEIF brands, reject JPEG/MP4/MOV)
        self.assertTrue(ph._is_heif_bytes(b'\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic'))
        self.assertTrue(ph._is_heif_bytes(b'\x00\x00\x00\x1cftypmif1\x00\x00\x00\x00msf1heix'))
        self.assertFalse(ph._is_heif_bytes(b'\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41'))
        self.assertFalse(ph._is_heif_bytes(b'\x00\x00\x00\x14ftypqt  \x20\x05\x03\x00qt  '))
        self.assertFalse(ph._is_heif_bytes(_make_jpeg_bytes(64, 64)))

        # 2. ISO 23008-12 HEIF Exif block date extraction (4-byte offset + TIFF)
        ex = Image.new('RGB', (16, 16)).getexif()
        ex[36867] = '2026:05:18 09:20:00'
        tiff_raw = ex.tobytes()
        heif_exif_blk = (0).to_bytes(4, 'big') + tiff_raw
        self.assertEqual(ph._extract_heif_exif_date(heif_exif_blk), '2026-05-18')
        heif_exif_prefixed = (6).to_bytes(4, 'big') + b'Exif\x00\x00' + tiff_raw
        self.assertEqual(ph._extract_heif_exif_date(heif_exif_prefixed), '2026-05-18')

        # 3. Missing HEIC decoder produces actionable Chinese HTTP 415 error
        fake_heic = b'\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic' + b'\x00' * 32
        with mock.patch.object(ph, '_get_heif_backend', return_value=None):
            with self.assertRaises(ph.PhotoError) as ctx_heif:
                ph._transcode_photo_bytes(fake_heic)
            self.assertEqual(ctx_heif.exception.status, 415)
            self.assertIn('「设置 → 系统更新」，在「系统依赖」里点「补齐」', ctx_heif.exception.message)

        # 4. Active HEIC backend (mocked for cross-platform tests) probes & transcodes upright without double-rotation
        class _FakeHeifBackend:
            kind = 'fake_heif'
            def probe_header(self, _head):
                return 3024, 4032, '2026-06-01'
            def decode(self, _raw, *, thumb_only=False, resamp=None, max_threads=2):
                return Image.new('RGB', (300, 400) if thumb_only else (900, 1200), (80, 140, 210)), '2026-06-01'

        with mock.patch.object(ph, '_get_heif_backend', return_value=_FakeHeifBackend()):
            pm = ph._probe_image_header_meta(fake_heic, fallback_name='IMG_001.HEIC')
            self.assertIsNotNone(pm)
            self.assertEqual(pm['orientation'], 'portrait')
            self.assertEqual(pm['taken_at'], '2026-06-01')
            with tempfile.TemporaryDirectory() as td:
                rec_h = ph.ingest_photo_bytes(fake_heic, filename='IMG_001.HEIC', home_state=Path(td))
                self.assertEqual(rec_h['orientation'], 'portrait')
                self.assertGreater(rec_h['h'], rec_h['w'])
                self.assertEqual(rec_h['taken_at'], '2026-06-01')

        # 5. WebDAV 4-level deep scan (年/月/日 + 相册/年/月/日), newest-first order, depth-5 warning & HEIC skip hint
        dav_tree = {
            'http://192.168.50.10:5005/photos/': [
                ('http://192.168.50.10:5005/photos/2024/', True, '2024'),
                ('http://192.168.50.10:5005/photos/2026/', True, '2026'),
                ('http://192.168.50.10:5005/photos/album/', True, 'album'),
            ],
            'http://192.168.50.10:5005/photos/2024/': [
                ('http://192.168.50.10:5005/photos/2024/01/', True, '01'),
            ],
            'http://192.168.50.10:5005/photos/2024/01/': [
                ('http://192.168.50.10:5005/photos/2024/01/02/', True, '02'),
            ],
            'http://192.168.50.10:5005/photos/2024/01/02/': [
                ('http://192.168.50.10:5005/photos/2024/01/02/old.jpg', False, 'old.jpg'),
            ],
            'http://192.168.50.10:5005/photos/2026/': [
                ('http://192.168.50.10:5005/photos/2026/12/', True, '12'),
            ],
            'http://192.168.50.10:5005/photos/2026/12/': [
                ('http://192.168.50.10:5005/photos/2026/12/16/', True, '16'),
            ],
            'http://192.168.50.10:5005/photos/2026/12/16/': [
                ('http://192.168.50.10:5005/photos/2026/12/16/new.jpg', False, 'new.jpg'),
                ('http://192.168.50.10:5005/photos/2026/12/16/iphone.HEIC', False, 'iphone.HEIC'),
            ],
            'http://192.168.50.10:5005/photos/album/': [
                ('http://192.168.50.10:5005/photos/album/2026/', True, '2026'),
            ],
            'http://192.168.50.10:5005/photos/album/2026/': [
                ('http://192.168.50.10:5005/photos/album/2026/08/', True, '08'),
            ],
            'http://192.168.50.10:5005/photos/album/2026/08/': [
                ('http://192.168.50.10:5005/photos/album/2026/08/15/', True, '15'),
            ],
            'http://192.168.50.10:5005/photos/album/2026/08/15/': [
                ('http://192.168.50.10:5005/photos/album/2026/08/15/depth4.jpg', False, 'depth4.jpg'),
                ('http://192.168.50.10:5005/photos/album/2026/08/15/extra/', True, 'extra'),
            ],
        }
        nas_cfg = {'protocol': 'webdav', 'host': 'http://192.168.50.10:5005', 'path': '/photos'}
        with mock.patch.object(ph, '_webdav_propfind', side_effect=lambda u, _n, timeout=12.0: list(dav_tree.get(u, []))), \
                mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None):
            with mock.patch.object(ph, 'is_heif_supported', return_value=True):
                items_ok = ph._collect_webdav_images(nas_cfg, 100)
                names_ok = [nm for _, nm in items_ok]
                self.assertIn('depth4.jpg', names_ok)
                self.assertIn('new.jpg', names_ok)
                self.assertIn('iphone.HEIC', names_ok)
                self.assertIn('old.jpg', names_ok)
                self.assertLess(names_ok.index('new.jpg'), names_ok.index('old.jpg'))
                st_ok = ph._SCAN_STATS.value
                self.assertEqual(st_ok['depth_skipped_dirs'], 1)
                self.assertEqual(st_ok['heic_skipped'], 0)
                self.assertTrue(st_ok['truncated'])

            # Without HEIC support, .HEIC is skipped AND sync_nas_blocking surfaces BOTH depth & HEIC warnings
            with tempfile.TemporaryDirectory() as td, mock.patch.object(ph, 'is_heif_supported', return_value=False):
                hs = Path(td)
                ph.save_nas_config({'enabled': True, 'protocol': 'webdav', 'mode': 'stream', 'host': 'http://192.168.50.10:5005', 'path': '/photos'}, home_state=hs)
                st_sync = ph.sync_nas_blocking(hs, prefetch_after=False)
                self.assertEqual(st_sync['added'], 3)
                warns = st_sync.get('warnings') or []
                self.assertTrue(any('HEIC' in w for w in warns))
                self.assertTrue(any('4 层' in w for w in warns))
                lib_w = ph.list_library(hs)
                self.assertEqual(lib_w['nas']['last_sync_warnings'], warns)

        # 6. SMB 4-level deep scan (年/月/日 + 相册/年/月/日) + dir cap & depth-5 truncation warnings
        import stat as _stat

        class _FakeStat:
            def __init__(self, is_dir: bool, size: int = 1024):
                self.st_mode = (_stat.S_IFDIR if is_dir else _stat.S_IFREG) | 0o644
                self.st_size = size
                self.st_file_attributes = 0

        class _FakeEnt:
            def __init__(self, name: str, is_dir: bool, size: int = 1024):
                self.name = name
                self._st = _FakeStat(is_dir, size)
            def stat(self, follow_symlinks=False):
                return self._st

        smb_tree = {
            r'\\192.168.1.20\photo': [_FakeEnt('2024', True), _FakeEnt('2026', True), _FakeEnt('trip', True)],
            r'\\192.168.1.20\photo\2024': [_FakeEnt('01', True)],
            r'\\192.168.1.20\photo\2024\01': [_FakeEnt('01', True)],
            r'\\192.168.1.20\photo\2024\01\01': [_FakeEnt('old_smb.jpg', False)],
            r'\\192.168.1.20\photo\2026': [_FakeEnt('12', True)],
            r'\\192.168.1.20\photo\2026\12': [_FakeEnt('16', True)],
            r'\\192.168.1.20\photo\2026\12\16': [_FakeEnt('new_smb.heic', False)],
            r'\\192.168.1.20\photo\trip': [_FakeEnt('2026', True)],
            r'\\192.168.1.20\photo\trip\2026': [_FakeEnt('08', True)],
            r'\\192.168.1.20\photo\trip\2026\08': [_FakeEnt('15', True)],
            r'\\192.168.1.20\photo\trip\2026\08\15': [_FakeEnt('depth4_smb.jpg', False), _FakeEnt('deep5', True)],
        }

        class _FakeSmb:
            @staticmethod
            def scandir(unc, port=445, connection_cache=None):
                return list(smb_tree.get(unc, []))

        with mock.patch.object(ph, 'is_heif_supported', return_value=True):
            smb_res, top_d = ph._smb_scan_dir(_FakeSmb, r'\\192.168.1.20\photo', '', {}, max_items=100)
            self.assertEqual(top_d, 3)
            smb_names = [nm for _, _, nm, _ in smb_res]
            self.assertIn('depth4_smb.jpg', smb_names)
            self.assertIn('new_smb.heic', smb_names)
            self.assertIn('old_smb.jpg', smb_names)
            self.assertLess(smb_names.index('new_smb.heic'), smb_names.index('old_smb.jpg'))
            self.assertEqual(ph._SCAN_STATS.value['depth_skipped_dirs'], 1)

            # Tight max_dirs cap records dir_cap_hit cleanly
            ph._smb_scan_dir(_FakeSmb, r'\\192.168.1.20\photo', '', {}, max_items=100, max_dirs=3)
            self.assertTrue(ph._SCAN_STATS.value['dir_cap_hit'])
            self.assertTrue(ph._SCAN_STATS.value['truncated'])

        # 7. Dependency specs in thinksmart_deps.py and install.sh (both online & offline paths) include libheif1 + libheif-plugin-libde265
        deps_mod = _load_mod('thinksmart_deps_r75_r8', SYS_BIN / 'thinksmart_deps.py')
        apt_pkgs = {p for p, _ in deps_mod.REQUIRED_APT_SPECS}
        self.assertIn('libheif1', apt_pkgs)
        self.assertIn('libheif-plugin-libde265', apt_pkgs)
        if IS_REPO:
            inst_sh = (DEV_DIR / 'install.sh').read_text(encoding='utf-8')
            self.assertGreaterEqual(inst_sh.count('libheif1'), 2)
            self.assertGreaterEqual(inst_sh.count('libheif-plugin-libde265'), 2)

    @unittest.skipIf(Image is None, 'Pillow required')
    def test_09_audit_regressions_memoryview_smb_fastpath_natural_sort_and_pruning_safety(self):
        ph = _load_mod('thinksmart_photos_r75_r9', SYS_BIN / 'thinksmart_photos.py')

        # 1. memoryview(bytearray(heic)) works end-to-end (Admin upload_photo path!) + AVIF not misclassified as HEIC
        heic_mv = memoryview(bytearray(b'\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic' + b'\x00' * 32))
        self.assertTrue(ph._is_heif_bytes(heic_mv))
        ptr_arg, ptr_len, keep = ph._pin_ctypes_buffer(heic_mv)
        self.assertEqual(ptr_len, len(heic_mv))
        self.assertIsNotNone(ptr_arg)
        del keep
        avif_bytes = b'\x00\x00\x00\x1cftypavif\x00\x00\x00\x00avifmif1miaf'
        self.assertFalse(ph._is_heif_bytes(avif_bytes))

        class _FakeHeif4:
            kind = 'fake_heif4'
            def decode(self, raw, *, thumb_only=False, resamp=None, max_threads=2):
                # Returns 4-tuple with primary dims (4032x3024) even on thumb_only
                return Image.new('RGB', (320, 240) if thumb_only else (1200, 800), (40, 110, 190)), '2026-07-04', 4032, 3024

        with mock.patch.object(ph, '_get_heif_backend', return_value=_FakeHeif4()):
            with tempfile.TemporaryDirectory() as td:
                rec_mv = ph.ingest_photo_bytes(heic_mv, filename='iphone.HEIC', home_state=Path(td))
                self.assertEqual(rec_mv['orientation'], 'landscape')
                self.assertEqual(rec_mv['taken_at'], '2026-07-04')
                # thumb_only preserves primary display box dims (not tiny 320x240)
                _, th_b, pw, ph_v, ori, _, _ = ph._transcode_photo_bytes(heic_mv, thumb_only=True)
                self.assertGreater(len(th_b), 0)
                self.assertEqual(ori, 'landscape')
                self.assertGreater(pw, 800)

        # 2. _LibHeifBackend calls heif_deinit when HEVC plugin is missing (no refcount leak blocking hot-detect!)
        deinit_calls = []

        class _FakeErr:
            def __init__(self, code=0):
                self.code = code
                self.subcode = 0
                self.message = b'ok'

        class _FakeFn:
            def __init__(self, fn):
                self._fn = fn
                self.argtypes = None
                self.restype = None
            def __call__(self, *a):
                return self._fn(*a)

        class _FakeNoHevcLib:
            heif_init = _FakeFn(lambda _p: _FakeErr(0))
            heif_deinit = _FakeFn(lambda: deinit_calls.append(1))
            heif_have_decoder_for_format = _FakeFn(lambda _fmt: 0)

        with self.assertRaises(RuntimeError):
            ph._LibHeifBackend(_FakeNoHevcLib())
        self.assertEqual(len(deinit_calls), 1)

        # 3. SMB smb_info fast-path (ZERO entry.stat() calls!) + natural numeric order ('12' before '9') + trailing spaces
        stat_calls = []

        class _FakeSmbInfo:
            def __init__(self, is_dir: bool, size: int = 2048):
                self.file_attributes = 0x0010 if is_dir else 0x0020
                self.end_of_file = size

        class _FastSmbEnt:
            def __init__(self, name: str, is_dir: bool, size: int = 2048):
                self.name = name
                self.smb_info = _FakeSmbInfo(is_dir, size)
            def stat(self, follow_symlinks=False):
                stat_calls.append(self.name)
                raise AssertionError('stat() must NOT be called when smb_info is present!')

        smb_fast_tree = {
            r'\\192.168.1.20\photo': [
                _FastSmbEnt('9月', True),
                _FastSmbEnt('12月 ', True),
            ],
            r'\\192.168.1.20\photo\9月': [_FastSmbEnt('IMG_9.jpg', False)],
            r'\\192.168.1.20\photo\12月 ': [_FastSmbEnt('IMG_2.jpg', False), _FastSmbEnt('IMG_10.jpg', False)],
        }

        class _FastSmbMod:
            @staticmethod
            def scandir(unc, port=445, connection_cache=None):
                return list(smb_fast_tree.get(unc, []))

        with mock.patch.object(ph, 'is_heif_supported', return_value=True):
            res_fast, _ = ph._smb_scan_dir(_FastSmbMod, r'\\192.168.1.20\photo', '', {}, port=4445, max_items=20)
            self.assertEqual(stat_calls, [])
            names_fast = [nm for _, _, nm, _ in res_fast]
            self.assertEqual(names_fast, ['IMG_10.jpg', 'IMG_2.jpg', 'IMG_9.jpg'])

        # 4. heic_skipped > 0 sets truncated=True so existing indexed HEIC photos are NEVER wiped by stream sync!
        with tempfile.TemporaryDirectory() as td:
            hs = Path(td)
            ph.save_nas_config({'enabled': True, 'protocol': 'webdav', 'mode': 'stream', 'host': 'http://192.168.50.10:5005', 'path': '/photos'}, home_state=hs)
            dav_heic_only = {
                'http://192.168.50.10:5005/photos/': [
                    ('http://192.168.50.10:5005/photos/live.heic', False, 'live.heic', 4096),
                ],
            }
            with mock.patch.object(ph, '_webdav_propfind', side_effect=lambda u, _n, timeout=12.0: list(dav_heic_only.get(u, []))), \
                    mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None):
                with mock.patch.object(ph, 'is_heif_supported', return_value=True):
                    s1 = ph.sync_nas_blocking(hs, prefetch_after=False)
                    self.assertEqual(s1['added'], 1)
                with mock.patch.object(ph, 'is_heif_supported', return_value=False):
                    s2 = ph.sync_nas_blocking(hs, prefetch_after=False)
                    self.assertEqual(s2['pruned'], 0)
                    self.assertEqual(len(ph.list_library(hs)['photos']), 1)
                # Lightweight poll state omits full photos array
                poll = ph.get_nas_poll_state(hs)
                self.assertNotIn('photos', poll)
                self.assertIn('sync_status', poll)

        # 5. ingest_local_inbox does NOT quarantine HEIC-inside-.jpg when libheif is missing
        with tempfile.TemporaryDirectory() as td:
            hs = Path(td)
            imp = hs / 'photos' / 'import'
            imp.mkdir(parents=True)
            disguised = imp / 'wechat_photo.jpg'
            disguised.write_bytes(bytes(heic_mv))
            with mock.patch.object(ph, 'is_heif_supported', return_value=False):
                ir = ph.ingest_local_inbox(hs, min_age_sec=0.0)
                self.assertEqual(ir['imported'], 0)
                self.assertEqual(ir['failed'], 0)
                self.assertTrue(disguised.is_file())

        # 6. Admin CSS still has zero fractional px and uses real theme tokens for pf-nas-warn
        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn('.pf-nas-warn', adm_html)
        self.assertIn('var(--warn-soft)', adm_html)
        self.assertIn('pfNasBarWrap', adm_html)
        adm_css = '\n'.join(re.findall(r'<style[^>]*>(.*?)</style>', adm_html, re.S))
        self.assertEqual(re.findall(r'\d+\.\d+px', adm_css), [])

    @unittest.skipIf(Image is None, 'Pillow required')
    def test_10_round2_audit_regressions(self):
        ph = _load_mod('thinksmart_photos_r75_r10', SYS_BIN / 'thinksmart_photos.py')

        # 1. _natural_sort_key never crashes on Unicode superscripts / non-ASCII digits
        self.assertLess(ph._natural_sort_key('IMG_9.jpg'), ph._natural_sort_key('IMG_10.jpg'))
        k_sup = ph._natural_sort_key('12²34³.jpg')
        self.assertIsInstance(k_sup, tuple)
        self.assertTrue(any(p == (1, '²') for p in k_sup))

        # 2. _webdav_propfind handles Unicode .lower() length expansion (İ) + double slashes + separates 403 vs 401
        dav_xml = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<d:multistatus xmlns:d="DAV:">'
            b'<d:response><d:href>/\xc4\xb0stanbul/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>'
            b'<d:response><d:href>/\xc4\xb0stanbul//photo_1.jpg</d:href><d:propstat><d:prop><d:resourcetype/><d:getcontentlength>4096</d:getcontentlength></d:prop></d:propstat></d:response>'
            b'<d:response><d:href>/\xc4\xb0stanbul/sub/deep.jpg</d:href><d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>'
            b'</d:multistatus>'
        )
        nas_dav = {'protocol': 'webdav', 'host': 'http://192.168.50.10:5005', 'path': '/\u0130stanbul'}
        with mock.patch.object(ph, '_webdav_request', return_value=(207, dav_xml, False)):
            ents = ph._webdav_propfind('http://192.168.50.10:5005/%C4%B0stanbul/', nas_dav)
            self.assertEqual(len(ents), 1)
            self.assertEqual(ents[0][2], 'photo_1.jpg')
        with mock.patch.object(ph, '_webdav_request', return_value=(403, b'forbidden', False)):
            with self.assertRaises(ph.PhotoError) as ctx403:
                ph._webdav_propfind('http://192.168.50.10:5005/p/', nas_dav)
            self.assertEqual(ctx403.exception.status, 403)
        with mock.patch.object(ph, '_webdav_request', return_value=(401, b'unauth', False)):
            with self.assertRaises(ph.PhotoError) as ctx401:
                ph._webdav_propfind('http://192.168.50.10:5005/p/', nas_dav)
            self.assertEqual(ctx401.exception.status, 401)

        # 3. WebDAV subfolder 403 skips into dir_errors and continues (does NOT abort sync), while 401 aborts; 5 consecutive errors -> error_abort
        def _fake_pf_403(u, _n, timeout=12.0):
            if u.endswith('/photos/'):
                return [
                    ('http://192.168.50.10:5005/photos/2026_priv/', True, '2026_priv', 0),
                    ('http://192.168.50.10:5005/photos/2025_ok/', True, '2025_ok', 0),
                ]
            if u.endswith('/2026_priv/'):
                raise ph.PhotoError('forbidden', 403)
            return [('http://192.168.50.10:5005/photos/2025_ok/ok.jpg', False, 'ok.jpg', 2048)]

        nas_dav2 = {'protocol': 'webdav', 'host': 'http://192.168.50.10:5005', 'path': '/photos'}
        with mock.patch.object(ph, '_webdav_propfind', side_effect=_fake_pf_403), \
                mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None), \
                mock.patch.object(ph, 'is_heif_supported', return_value=True):
            got_403 = ph._collect_webdav_images(nas_dav2, 100)
            self.assertEqual([nm for _, nm in got_403], ['ok.jpg'])
            self.assertEqual(ph._SCAN_STATS.value['dir_errors'], 1)
            self.assertFalse(ph._SCAN_STATS.value['error_abort'])

        def _fake_pf_401(u, _n, timeout=12.0):
            if u.endswith('/photos/'):
                return [('http://192.168.50.10:5005/photos/sub/', True, 'sub', 0)]
            raise ph.PhotoError('auth', 401)

        with mock.patch.object(ph, '_webdav_propfind', side_effect=_fake_pf_401), \
                mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None):
            with self.assertRaises(ph.PhotoError) as ctx_sub401:
                ph._collect_webdav_images(nas_dav2, 100)
            self.assertEqual(ctx_sub401.exception.status, 401)

        # 4. _webdav_download_head handles 404 -> 404, 416 -> b'', TimeoutError -> 504 (never leaks raw exceptions)
        with mock.patch.object(ph, '_webdav_request', return_value=(404, b'', False)):
            with self.assertRaises(ph.PhotoError) as ctx_h404:
                ph._webdav_download_head('http://192.168.50.10:5005/a.jpg', nas_dav2)
            self.assertEqual(ctx_h404.exception.status, 404)
            # Single-file 404 must NOT trip global NAS backoff
            self.assertEqual(ph._trip_bg_nas_backoff(ctx_h404.exception), 0.0)
        with mock.patch.object(ph, '_webdav_request', return_value=(416, b'', False)):
            self.assertEqual(ph._webdav_download_head('http://192.168.50.10:5005/a.jpg', nas_dav2), b'')
        with mock.patch.object(ph, '_webdav_request', side_effect=TimeoutError('slow')):
            with self.assertRaises(ph.PhotoError) as ctx_hto:
                ph._webdav_download_head('http://192.168.50.10:5005/a.jpg', nas_dav2)
            self.assertEqual(ctx_hto.exception.status, 504)

        # 5. Pure-Python ISOBMFF parser: rejects missing pitm/ipma, composes clap + irot in ipma order, extracts iinf+iloc Exif date
        def _box(btype: bytes, payload: bytes) -> bytes:
            return (len(payload) + 8).to_bytes(4, 'big') + btype + payload

        ftyp = _box(b'ftyp', b'heic\x00\x00\x00\x00mif1heic')
        # 5a. Missing pitm/ipma with only tile ispe (512x512) MUST return None (never guess!)
        tile_ispe = _box(b'ispe', b'\x00\x00\x00\x00' + (512).to_bytes(4, 'big') + (512).to_bytes(4, 'big'))
        bad_meta = _box(b'meta', b'\x00\x00\x00\x00' + _box(b'iprp', _box(b'ipco', tile_ispe)))
        self.assertIsNone(ph._probe_heif_isobmff_meta(ftyp + bad_meta))

        # 5b. Full pitm + ipco(ispe 4032x3024, clap 3000x2000, irot 90deg) + ipma + iinf/iref/iloc raw-TIFF Exif (no Exif\0\0 prefix!)
        ex_obj = Image.Exif()
        ex_obj[36867] = '2026:12:16 18:30:00'
        tiff_raw = ex_obj.tobytes()
        if tiff_raw.startswith(b'Exif\x00\x00'):
            tiff_raw = tiff_raw[6:]
        exif_item_blob = (0).to_bytes(4, 'big') + tiff_raw  # ISO/IEC 23008-12 Exif item: 4-byte offset=0 + TIFF header

        ispe_prim = _box(b'ispe', b'\x00\x00\x00\x00' + (4032).to_bytes(4, 'big') + (3024).to_bytes(4, 'big'))
        clap_box = _box(
            b'clap',
            (3000).to_bytes(4, 'big') + (1).to_bytes(4, 'big')
            + (2000).to_bytes(4, 'big') + (1).to_bytes(4, 'big')
            + (0).to_bytes(4, 'big') + (1).to_bytes(4, 'big')
            + (0).to_bytes(4, 'big') + (1).to_bytes(4, 'big'),
        )
        irot_box = _box(b'irot', bytes([1]))  # 90 deg CCW -> swaps 3000x2000 to 2000x3000!
        pitm_box = _box(b'pitm', b'\x00\x00\x00\x00' + (1).to_bytes(2, 'big'))
        ipma_box = _box(
            b'ipma',
            b'\x00\x00\x00\x00' + (1).to_bytes(4, 'big')
            + (1).to_bytes(2, 'big') + bytes([3, 1, 2, 3]),  # item 1 -> props 1(ispe), 2(clap), 3(irot)
        )
        infe_exif = _box(b'infe', b'\x02\x00\x00\x00' + (2).to_bytes(2, 'big') + b'\x00\x00' + b'Exif' + b'Exif\x00')
        iinf_box = _box(b'iinf', b'\x00\x00\x00\x00' + (1).to_bytes(2, 'big') + infe_exif)
        iref_box = _box(b'iref', b'\x00\x00\x00\x00' + _box(b'cdsc', (2).to_bytes(2, 'big') + (1).to_bytes(2, 'big') + (1).to_bytes(2, 'big')))
        iprp_box = _box(b'iprp', _box(b'ipco', ispe_prim + clap_box + irot_box) + ipma_box)

        # Build once with placeholder iloc offset=0 to know exact file offset where exif_item_blob lands
        def _build_heic_with_iloc(exif_off: int) -> bytes:
            iloc_payload = (
                b'\x00\x00\x00\x00'  # ver=0 flags=0
                + bytes([(4 << 4) | 4, (0 << 4) | 0])  # off_sz=4, len_sz=4, base_sz=0, idx_sz=0
                + (1).to_bytes(2, 'big')  # item_count=1
                + (2).to_bytes(2, 'big')  # item_ID=2 (Exif)
                + (0).to_bytes(2, 'big')  # dref=0
                + (1).to_bytes(2, 'big')  # extent_count=1
                + exif_off.to_bytes(4, 'big')
                + len(exif_item_blob).to_bytes(4, 'big')
            )
            meta_box = _box(b'meta', b'\x00\x00\x00\x00' + pitm_box + iinf_box + iref_box + iprp_box + _box(b'iloc', iloc_payload))
            return ftyp + meta_box

        prefix_hdr = _build_heic_with_iloc(0)
        mdat_payload_off = len(prefix_hdr) + 8
        synth_heic = _build_heic_with_iloc(mdat_payload_off) + _box(b'mdat', exif_item_blob + b'\x00' * 1024)
        probed = ph._probe_heif_isobmff_meta(synth_heic[:len(prefix_hdr) + 8 + len(exif_item_blob) + 64])
        self.assertEqual(probed, (2000, 3000, '2026-12-16'))

        # 6. _BAD_MEDIA_ERR: does NOT cache missing-lib 415; DOES cache download 413; cross-process last_sync_at clears it
        with tempfile.TemporaryDirectory() as td:
            hs = Path(td)
            ph.clear_ram_cache()
            ph.save_nas_config({'enabled': True, 'protocol': 'webdav', 'mode': 'stream', 'host': 'http://192.168.50.10:5005', 'path': '/photos'}, home_state=hs)
            dav_items = {
                'http://192.168.50.10:5005/photos/': [
                    ('http://192.168.50.10:5005/photos/a.heic', False, 'a.heic', 4096),
                    ('http://192.168.50.10:5005/photos/big.jpg', False, 'big.jpg', 4096),
                ],
            }
            with mock.patch.object(ph, '_webdav_propfind', side_effect=lambda u, _n, timeout=12.0: list(dav_items.get(u, []))), \
                    mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None), \
                    mock.patch.object(ph, 'is_heif_supported', return_value=True):
                ph.sync_nas_blocking(hs, prefetch_after=False)
            lib = ph.list_library(hs)
            by_nm = {p['name']: p['id'] for p in lib['photos']}
            heic_id, big_id = by_nm['a.heic'], by_nm['big.jpg']

            # Missing HEIC decoder 415 MUST NOT be cached in _BAD_MEDIA_ERR
            with mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None), \
                    mock.patch.object(ph, '_webdav_download', return_value=b'\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic' + b'\x00' * 32), \
                    mock.patch.object(ph, '_get_heif_backend', return_value=None):
                with self.assertRaises(ph.PhotoError) as ctx_noheif:
                    ph.load_photo_media(heic_id, thumb=False, home_state=hs)
                self.assertEqual(ctx_noheif.exception.status, 415)
                self.assertFalse(ctx_noheif.exception.cache_negative)
            with ph._RAM_LOCK:
                self.assertNotIn(heic_id, ph._BAD_MEDIA_ERR)

            # Download 413 (>50MB) MUST be cached in _BAD_MEDIA_ERR and skipped by prefetch_photos
            with mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None), \
                    mock.patch.object(ph, '_webdav_download', side_effect=ph.PhotoError('远程图片过大，已跳过', 413)):
                with self.assertRaises(ph.PhotoError) as ctx_413:
                    ph.load_photo_media(big_id, thumb=False, home_state=hs)
                self.assertEqual(ctx_413.exception.status, 413)
            with ph._RAM_LOCK:
                self.assertIn(big_id, ph._BAD_MEDIA_ERR)
            pf_res = ph.prefetch_photos([big_id], home_state=hs, probe_unknown=False)
            self.assertEqual(pf_res['queued'], [])

            # Cross-process index last_sync_at bump clears _BAD_MEDIA_ERR automatically
            root = ph.photos_root(hs)
            with ph._index_lock(root):
                idx_d = ph._read_index_unlocked(root)
                idx_d['nas']['last_sync_at'] = int(idx_d['nas'].get('last_sync_at') or 0) + 10
                ph._write_index_unlocked(root, idx_d)
            ph._sync_ram_cache_with_index(root)
            with ph._RAM_LOCK:
                self.assertNotIn(big_id, ph._BAD_MEDIA_ERR)

            # 7. localize_photos: remote NAS 404 is failed (in failed_ids + last_error); mid-batch 507 returns partial quota_full=True
            img_buf = io.BytesIO()
            Image.new('RGB', (640, 480), (20, 120, 200)).save(img_buf, format='JPEG', quality=85)
            good_jpg = img_buf.getvalue()

            def _dl_one_404(u, _n, timeout=20.0):
                if u.endswith('big.jpg'):
                    raise ph.PhotoError('远程照片已不存在', 404)
                return good_jpg

            with mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None), \
                    mock.patch.object(ph, '_webdav_download', side_effect=_dl_one_404):
                loc_r = ph.localize_photos([heic_id, big_id], home_state=hs)
                self.assertEqual(loc_r['localized'], 1)
                self.assertEqual(loc_r['failed'], 1)
                self.assertEqual(loc_r['failed_ids'], [big_id])
                self.assertIn('不存在', loc_r['last_error'])
                self.assertFalse(loc_r['quota_full'])

            # Mid-batch 507 returns partial progress with quota_full=True
            with mock.patch.object(ph, '_webdav_propfind', side_effect=lambda u, _n, timeout=12.0: [
                ('http://192.168.50.10:5005/photos/q1.jpg', False, 'q1.jpg', 2048),
                ('http://192.168.50.10:5005/photos/q2.jpg', False, 'q2.jpg', 2048),
            ]), mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None):
                ph.sync_nas_blocking(hs, prefetch_after=False)
            lib2 = ph.list_library(hs)
            q_ids = [p['id'] for p in lib2['photos'] if p['name'] in ('q1.jpg', 'q2.jpg')]
            self.assertEqual(len(q_ids), 2)
            orig_ingest = ph.ingest_photo_bytes
            call_n = {'n': 0}

            def _ingest_quota(*a, **kw):
                call_n['n'] += 1
                if call_n['n'] == 2:
                    raise ph.PhotoError('相框存储空间已达上限', 507)
                return orig_ingest(*a, **kw)

            with mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None), \
                    mock.patch.object(ph, '_webdav_download', return_value=good_jpg), \
                    mock.patch.object(ph, 'ingest_photo_bytes', side_effect=_ingest_quota):
                loc_q = ph.localize_photos(q_ids, home_state=hs)
                self.assertEqual(loc_q['localized'], 1)
                self.assertTrue(loc_q['quota_full'])
                self.assertIn('上限', loc_q['last_error'])

        # 8. SMB skips >50 MB during scan without burning max_items slots + consec_errs>=5 sets error_abort
        class _SmbInf:
            def __init__(self, is_dir: bool, size: int):
                self.file_attributes = 0x0010 if is_dir else 0x0020
                self.end_of_file = size

        class _SmbEnt:
            def __init__(self, name: str, is_dir: bool, size: int = 1024):
                self.name = name
                self.smb_info = _SmbInf(is_dir, size)

        huge = ph.MAX_RAW_UPLOAD_BYTES + 1024
        smb_oversize_tree = {
            r'\\192.168.1.20\photo': [
                _SmbEnt('huge1.jpg', False, huge),
                _SmbEnt('huge2.jpg', False, huge),
                _SmbEnt('ok1.jpg', False, 4096),
                _SmbEnt('ok2.jpg', False, 4096),
            ],
        }

        class _SmbModOv:
            @staticmethod
            def scandir(unc, port=445, connection_cache=None):
                return list(smb_oversize_tree.get(unc, []))

        with mock.patch.object(ph, 'is_heif_supported', return_value=True):
            ov_res, _ = ph._smb_scan_dir(_SmbModOv, r'\\192.168.1.20\photo', '', {}, max_items=2)
            self.assertEqual(len(ov_res), 2)
            self.assertEqual(ph._SCAN_STATS.value['oversized_skipped'], 2)
            self.assertFalse(ph._SCAN_STATS.value['item_cap_hit'])

        class _SmbModErr5:
            @staticmethod
            def scandir(unc, port=445, connection_cache=None):
                if unc == r'\\192.168.1.20\photo':
                    return [_SmbEnt(f'bad_{i}', True) for i in range(6)]
                raise OSError('perm denied')

        with mock.patch.object(ph, 'is_heif_supported', return_value=True):
            ph._smb_scan_dir(_SmbModErr5, r'\\192.168.1.20\photo', '', {}, max_items=20)
            self.assertTrue(ph._SCAN_STATS.value['error_abort'])
            hints_e = ph._format_scan_hints(ph._SCAN_STATS.value, max_items=20, found_count=0)
            self.assertTrue(any('提前停止' in h for h in hints_e))

        # 9. Admin API never maps upstream NAS PhotoError(401) to HTTP 401 (prevents Admin auto-logout)
        if IS_REPO:
            adm_py = (DEV_DIR / 'admin' / 'thinksmart-admin.py').read_text(encoding='utf-8')
            self.assertIn('502 if e.status == 401 else e.status', adm_py)
            self.assertIn('400 if e.status == 401 else e.status', adm_py)
            self.assertIn('if code_e == 401:', adm_py)
            self.assertIn('asyncio.Semaphore(1)', adm_py)
            adm_html2 = ADMIN_HTML.read_text(encoding='utf-8')
            self.assertIn('stillRemote', adm_html2)
            self.assertIn('j.quota_full', adm_html2)

    def test_11_nas_target_scope_prune_on_truncated_scan(self):
        ph = _load_mod('thinksmart_photos_r75_r11', SYS_BIN / 'thinksmart_photos.py')

        class _Ent:
            def __init__(self, name: str, is_dir: bool, size: int = 2048):
                self.name = name
                self.smb_info = type('Inf', (), {
                    'file_attributes': 0x0010 if is_dir else 0x0020,
                    'end_of_file': size,
                })()

        phone_imgs = [f'IMG_{i:02d}.jpg' for i in range(1, 12)]
        smb_tree = {
            r'\\192.168.1.20\photo': [
                _Ent('证件', True),
                _Ent('phone 相册', True),
                _Ent('phone 相册2', True),
            ],
            r'\\192.168.1.20\photo\证件': [_Ent('id.jpg', False)],
            r'\\192.168.1.20\photo\phone 相册': [_Ent(nm, False) for nm in phone_imgs],
            r'\\192.168.1.20\photo\phone 相册2': [_Ent('sibling.jpg', False)],
        }

        class _SmbFake:
            @staticmethod
            def open_file(*_a, **_kw):
                raise AssertionError('stream scan should not open files')

            @staticmethod
            def scandir(unc, port=445, connection_cache=None):
                return list(smb_tree.get(unc, []))

            @staticmethod
            def reset_connection_cache(**_kw):
                pass

        # 1. SMB: sync '/' first (gets 证件 + phone 相册2 + first batch of phone 相册),
        # then switch to '/volume1/photo/phone 相册' with max_sync=10 (scan_truncated=True).
        with tempfile.TemporaryDirectory() as td:
            hs = Path(td)
            ph.save_nas_config(
                {'enabled': True, 'protocol': 'smb', 'mode': 'stream', 'host': '192.168.1.20', 'share': 'photo', 'path': '/', 'max_sync': 20},
                home_state=hs,
            )
            with mock.patch.object(ph, '_import_smbclient', return_value=_SmbFake), \
                    mock.patch.object(ph, '_smb_connect', lambda *a, **kw: None), \
                    mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None):
                s1 = ph.sync_nas_blocking(hs, prefetch_after=False)
                self.assertEqual(s1['added'], 13)
                lib1 = ph.list_library(hs)['photos']
                id_card = next(p for p in lib1 if p['name'] == 'id.jpg')
                phone_11 = next(p for p in lib1 if p['name'] == 'IMG_11.jpg')
                root = ph.photos_root(hs)
                ph._persist_meta_entry(root, id_card['id'], {'w': 800, 'h': 600, 'orientation': 'landscape', 'bg_color': '#111111', 'taken_at': ''})

                # Switch path to subfolder + cap max_sync=10 -> triggers item_cap_hit/scan_truncated
                ph.save_nas_config({'path': '/volume1/photo/phone 相册', 'max_sync': 10}, home_state=hs)
                s2 = ph.sync_nas_blocking(hs, prefetch_after=False)
                self.assertEqual(s2['pruned'], 2)
                self.assertTrue(s2['scan_stats']['item_cap_hit'])
                lib2_names = {p['name'] for p in ph.list_library(hs)['photos']}
                self.assertNotIn('id.jpg', lib2_names)
                self.assertNotIn('sibling.jpg', lib2_names)
                # In-scope item #11 from the active folder MUST survive truncation!
                self.assertIn(phone_11['name'], lib2_names)
                self.assertEqual(len(lib2_names), 11)
                meta_disk = json.loads((root / 'meta_cache.json').read_text(encoding='utf-8'))
                self.assertNotIn(id_card['id'], meta_disk)

                # Same-folder truncated re-sync prunes 0
                s3 = ph.sync_nas_blocking(hs, prefetch_after=False)
                self.assertEqual(s3['pruned'], 0)
                self.assertEqual(len(ph.list_library(hs)['photos']), 11)

                # Legacy '//' source_key in index.json is deduplicated/upgraded in-place via remote_ref
                with ph._index_lock(root):
                    d_mut = ph._read_index_unlocked(root)
                    d_mut['photos'][0]['source_key'] = 'smb:legacy_double_slash_key'
                    ph._write_index_unlocked(root, d_mut)
                s4 = ph.sync_nas_blocking(hs, prefetch_after=False)
                self.assertEqual(s4['added'], 0)
                self.assertEqual(s4['pruned'], 0)
                self.assertEqual(len(ph.list_library(hs)['photos']), 11)

        # 2. error_abort=True protects existing entries even outside scope
        with tempfile.TemporaryDirectory() as td:
            hs = Path(td)
            ph.save_nas_config(
                {'enabled': True, 'protocol': 'smb', 'mode': 'stream', 'host': '192.168.1.20', 'share': 'photo', 'path': '/证件'},
                home_state=hs,
            )
            with mock.patch.object(ph, '_import_smbclient', return_value=_SmbFake), \
                    mock.patch.object(ph, '_smb_connect', lambda *a, **kw: None), \
                    mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None):
                ph.sync_nas_blocking(hs, prefetch_after=False)
                ph.save_nas_config({'path': '/phone 相册'}, home_state=hs)
                with mock.patch.object(ph, '_smb_scan_dir', side_effect=lambda *a, **kw: (ph._SCAN_STATS.value.update({'error_abort': True}), ([], True))[1]):
                    s_err = ph.sync_nas_blocking(hs, prefetch_after=False)
                    self.assertEqual(s_err['pruned'], 0)

        # 3. WebDAV: switching from /photos to /photos/b prunes /photos/a & /photos/b2 even when truncated
        dav_tree = {
            'http://192.168.50.10:5005/photos/': [
                ('http://192.168.50.10:5005/photos/a/', True, 'a', 0),
                ('http://192.168.50.10:5005/photos/b/', True, 'b', 0),
                ('http://192.168.50.10:5005/photos/b2/', True, 'b2', 0),
            ],
            'http://192.168.50.10:5005/photos/a/': [
                ('http://192.168.50.10:5005/photos/a/old.jpg', False, 'old.jpg', 2048),
            ],
            'http://192.168.50.10:5005/photos/b2/': [
                ('http://192.168.50.10:5005/photos/b2/trap.jpg', False, 'trap.jpg', 2048),
            ],
            'http://192.168.50.10:5005/photos/b/': [
                (f'http://192.168.50.10:5005/photos/b/img_{i:02d}.jpg', False, f'img_{i:02d}.jpg', 2048)
                for i in range(1, 12)
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            hs = Path(td)
            ph.save_nas_config(
                {'enabled': True, 'protocol': 'webdav', 'mode': 'stream', 'host': 'http://192.168.50.10:5005', 'path': '/photos', 'max_sync': 20},
                home_state=hs,
            )
            with mock.patch.object(ph, '_webdav_propfind', side_effect=lambda u, _n, timeout=12.0: list(dav_tree.get(u, []))), \
                    mock.patch.object(ph, '_assert_safe_nas_host', lambda _h: None):
                d1 = ph.sync_nas_blocking(hs, prefetch_after=False)
                self.assertEqual(d1['added'], 13)
                ph.save_nas_config({'path': '/photos/b', 'max_sync': 10}, home_state=hs)
                d2 = ph.sync_nas_blocking(hs, prefetch_after=False)
                self.assertEqual(d2['pruned'], 2)
                names = {p['name'] for p in ph.list_library(hs)['photos']}
                self.assertNotIn('old.jpg', names)
                self.assertNotIn('trap.jpg', names)
                self.assertIn('img_11.jpg', names)
                self.assertEqual(len(names), 11)


if __name__ == '__main__':
    unittest.main()
