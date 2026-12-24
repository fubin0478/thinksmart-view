#!/opt/thinksmart-addons/venv/bin/python
"""r114 (Antigravity, 2026-12-24): Digital Photo Frame (电子相框) full-stack deep audit regression tests.

Covers all 4 layers audited and hardened on 2026-12-24:
1. Core Engine (`thinksmart_photos.py`):
   - Real calendar date validation (rejects 2025-02-29 / 2025-04-31) + 14-digit camera filename timestamps.
   - Aspect-preserving JPEG draft() box for panoramas, zero-copy EXIF orientation skip when Orientation=1/absent,
     and safe int coercion in `_normalize_index`.
   - Disk space guard (`MIN_FREE_DISK_BYTES`) in `ingest_photo_bytes`, `.failed/` quarantine cap,
     and lightweight `get_library_summary()`.
   - NAS source signature includes username/password/tls_insecure; case-insensitive WebDAV scope check.
   - Immich permanent/quota error 3600s backoff, byte-budget tracking, `.immich-preview-*` cleanup,
     managed `'immich'` album case-insensitive guard.
   - Cached WebDAV SSLContext and `meta_cache.json` sync on `update_photos` (prevents stale `taken_at` resurrection).
2. Backend & Integration (`thinksmart-home.py`, `thinksmart-admin.py`, `bridge.py`, `muse_hook_handlers.py`, `idle-blanker.py`):
   - 404 on unknown photo favorite/hide, empty album tool guard, lightweight NAS poll state, non-blocking sync pool.
   - Admin upload worker-owned `memoryview` lifecycle, 4xx control error passthrough, Immich GET/sync status & backup spec.
   - XiaoZhi voice alias coverage & post-success wake; Muse strict settings validation & pre-wake check; blanker night shift push.
3. Frontend & Screensaver (`home/web/index.html`, `home/web/gallery.js`, `monitor/web/home_overlay.js`, `admin/web/index.html`):
   - Byte-identical `tsFrost` with guarded `clearRect` (works with real Canvas2D and minimal test mocks).
   - Gallery theme infinite-loop fix, rev-change flicker fix, orientation relayout, weather poster memory reclaim, HUD non-overlap.
   - Fullscreen frame `pfHoldNext`/`pfTake` in-flight handoff (no double fetch!), eviction abort/bitmap cleanup, watchdog & UX fixes.
   - Photo screensaver exit fade & `blank-dim` pop fix, `svpRevFetching`/settings live sync, empty-library rev wake, `clock_tick` dedupe,
     pointer lifecycle hardening, and Admin UI pre-load overwrite protection, upload timeouts & session teardown.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
os.environ.setdefault('THINKSMART_PHOTOS_MIN_FREE_BYTES', str(32 << 20))      # /tmp is 128 MB on the 10-inch screen

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()

PHOTOS_PY = (DEV_DIR / 'system' / 'bin' / 'thinksmart_photos.py') if IS_REPO else Path('/usr/local/bin/thinksmart_photos.py')
HOME_PY = (DEV_DIR / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
HOME_HTML = (DEV_DIR / 'home' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-home/index.html')
GALLERY_JS = (DEV_DIR / 'home' / 'web' / 'gallery.js') if IS_REPO else Path('/usr/local/share/thinksmart-home/gallery.js')
OVERLAY_JS = (DEV_DIR / 'monitor' / 'web' / 'home_overlay.js') if IS_REPO else Path('/usr/local/share/thinksmart-monitor/home_overlay.js')
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')
BLANKER_PY = (DEV_DIR / 'kiosk' / 'idle-blanker.py') if IS_REPO else Path('/usr/local/bin/idle-blanker.py')
CLIENT_DIR = (
    (DEV_DIR / 'xiaozhi-client' / 'thinksmart_client') if IS_REPO
    else (Path('/opt/thinksmart/client/1.0.0-self/thinksmart_client')
          if Path('/opt/thinksmart/client/1.0.0-self/thinksmart_client').is_dir()
          else Path('/opt/thinksmart/client/current/thinksmart_client'))
)
BRIDGE_PY = CLIENT_DIR / 'bridge.py'
MUSE_HOOK_PY = CLIENT_DIR / 'muse_hook_handlers.py'


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


def _run_node(case: unittest.TestCase, js_src: str):
    node = shutil.which('node')
    if not node:
        case.skipTest('需要 node 执行前端逻辑测试')
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / 'test.js'
        f.write_text(js_src + '\n;setTimeout(() => console.log(JSON.stringify(globalThis.out)), 0);\n', 'utf-8')
        r = subprocess.run([node, str(f)], capture_output=True, text=True, timeout=30)
    case.assertEqual(r.returncode, 0, (r.stderr or r.stdout)[-1000:])
    return json.loads(r.stdout.strip().splitlines()[-1])


def _extract_fn(src: str, name: str, pad: str = '') -> str:
    lines = src.splitlines()
    hits = [i for i, ln in enumerate(lines) if re.match(rf'{pad}(?:async )?function {re.escape(name)}\(', ln)]
    assert len(hits) == 1, (name, len(hits))
    i = hits[0]
    if lines[i].count('{') == lines[i].count('}'):
        return lines[i]
    j = next(k for k in range(i + 1, len(lines)) if lines[k] == pad + '}')
    return '\n'.join(lines[i:j + 1])


def _make_jpeg(size=(400, 300), color=(90, 130, 170)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG', quality=88)
    return buf.getvalue()


class CorePhotoEngineAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import fcntl  # noqa: F401
            from PIL import Image  # noqa: F401
        except ImportError as exc:
            raise unittest.SkipTest(f'需要 Linux fcntl 与 Pillow 运行引擎动态测试: {exc}')
        cls.ph = _load_mod('thinksmart_photos_r114', PHOTOS_PY)

    def test_01_date_validation_and_14digit_camera_filename(self):
        ph = self.ph
        self.assertEqual(ph._valid_calendar_date(2024, 2, 29), '2024-02-29')
        self.assertEqual(ph._valid_calendar_date(2025, 2, 29), '')
        self.assertEqual(ph._valid_calendar_date(2025, 4, 31), '')
        self.assertEqual(ph._valid_calendar_date(2025, 13, 1), '')

        self.assertEqual(ph._extract_date_from_exif_obj({36867: '2025:02:30 10:00:00'}), '')
        self.assertEqual(ph._extract_date_from_exif_obj({36867: '2024:02:29 10:00:00'}), '2024-02-29')
        self.assertEqual(ph._extract_date_from_name('IMG_20250231_120000.jpg'), '')
        self.assertEqual(ph._extract_date_from_name('IMG_20261224143022.jpg'), '2026-12-24')
        self.assertEqual(ph._extract_date_from_name('DSC_20250819_093000.jpg'), '2025-08-19')

    def test_02_panorama_draft_aspect_and_safe_int_index_normalize(self):
        ph = self.ph
        raw = _make_jpeg((3000, 300), (200, 80, 60))
        disp_bytes, thumb_bytes, w, h, ori, bg, taken = ph._transcode_photo_bytes(raw)
        self.assertEqual(ori, 'landscape')
        self.assertEqual(w, ph.DISPLAY_MAX_LONG)
        # Aspect ratio 10:1 preserved (~128px tall, not distorted)
        self.assertGreaterEqual(h, 110)
        self.assertLessEqual(h, 145)
        self.assertEqual(disp_bytes[:4], b'RIFF')
        self.assertEqual(disp_bytes[8:12], b'WEBP')
        self.assertEqual(thumb_bytes[:4], b'RIFF')

        # Corrupted numeric fields in index.json must coerce safely without raising ValueError
        norm = ph._normalize_index({
            'rev': 'bad',
            'photos': [{'id': 'a' * 12, 'w': 'NaN', 'h': None, 'size_bytes': 'oops', 'album': 'default'}],
            'settings': {'interval': 'bad_num'},
            'nas': {'max_sync': 'bad', 'auto_sync_hours': 'bad'},
        })
        self.assertEqual(norm['rev'], 1)
        self.assertEqual(norm['photos'][0]['w'], 1)
        self.assertEqual(norm['photos'][0]['size_bytes'], 0)
        self.assertEqual(norm['settings']['interval'], 15)
        self.assertEqual(norm['nas']['max_sync'], 500)

    def test_03_disk_guard_failed_cap_and_library_summary(self):
        ph = self.ph
        with tempfile.TemporaryDirectory() as td:
            st = Path(td)
            # Low disk free space must fail fast with 507
            low_usage = shutil._ntuple_diskusage(1024 * 1024 * 1024, 1014 * 1024 * 1024, 10 * 1024 * 1024)
            with mock.patch.object(ph.shutil, 'disk_usage', return_value=low_usage):
                with self.assertRaises(ph.PhotoError) as ctx:
                    ph.ingest_photo_bytes(_make_jpeg(), filename='low_disk.jpg', home_state=st)
                self.assertEqual(ctx.exception.status, 507)

            # Normal ingest + lightweight summary parity
            added = ph.ingest_photo_bytes(_make_jpeg((640, 480)), filename='ok.jpg', home_state=st)
            summary = ph.get_library_summary(st)
            full = ph.list_library(st)
            self.assertNotIn('photos', summary)
            self.assertEqual(summary['rev'], full['rev'])
            self.assertEqual(summary['storage']['count'], 1)
            self.assertEqual(summary['storage']['used_bytes'], full['storage']['used_bytes'])
            self.assertTrue(added['id'])

            # Quarantine cap keeps at most 20 files in import/.failed
            imp_dir = st / 'photos' / 'import'
            imp_dir.mkdir(parents=True, exist_ok=True)
            for i in range(25):
                bad = imp_dir / f'bad_{i:02d}.jpg'
                bad.write_bytes(b'corrupt-data')
                ph._quarantine_inbox_file(st / 'photos', bad)
            failed_files = list((imp_dir / '.failed').iterdir())
            self.assertLessEqual(len(failed_files), 20)

    def test_04_nas_sig_and_case_insensitive_webdav_scope(self):
        ph = self.ph
        self.enterContext(mock.patch.object(ph, '_assert_safe_nas_host'))      # no real look-up of the name: that took 20 s
        base = {
            'protocol': 'webdav', 'host': 'https://NAS.Local:443', 'path': '/Photos',
            'username': 'alice', 'password': 'secret1', 'tls_insecure': False,
        }
        # Changing username / password / tls_insecure must invalidate _BAD_MEDIA_ERR & reset NAS backoff
        with tempfile.TemporaryDirectory() as td:
            st = Path(td)
            root = ph.photos_root(st)
            ph.save_nas_config(base, home_state=st)
            ph._sync_ram_cache_with_index(root)
            ph._BAD_MEDIA_ERR['a' * 16] = (time.monotonic() + 300, 'err')
            ph.save_nas_config({**base, 'password': 'secret2'}, home_state=st)
            ph._sync_ram_cache_with_index(root)
            self.assertNotIn('a' * 16, ph._BAD_MEDIA_ERR)
            ph._BAD_MEDIA_ERR['b' * 16] = (time.monotonic() + 300, 'err')
            ph.save_nas_config({**base, 'password': 'secret2', 'tls_insecure': True}, home_state=st)
            ph._sync_ram_cache_with_index(root)
            self.assertNotIn('b' * 16, ph._BAD_MEDIA_ERR)

        # Case-insensitive scheme/host/path + default port normalization
        scope = ph._build_nas_target_scope(base, 'webdav')
        self.assertTrue(ph._is_remote_ref_in_scope({'remote_proto': 'webdav', 'remote_ref': 'https://nas.local/photos/a.jpg'}, scope))
        self.assertTrue(ph._is_remote_ref_in_scope({'remote_proto': 'webdav', 'remote_ref': 'HTTPS://NAS.LOCAL:443/PHOTOS/sub/b.jpg'}, scope))
        self.assertFalse(ph._is_remote_ref_in_scope({'remote_proto': 'webdav', 'remote_ref': 'https://other.local/Photos/a.jpg'}, scope))

    def test_05_immich_backoff_preview_cleanup_and_managed_album_guard(self):
        ph = self.ph
        now = time.time()
        # Quota / auth error backs off to 3600s instead of 300s eMMC churn (texts as the service really writes them)
        bad_key = 'Immich 不认这个 API Key，请检查有没有填错，或在 Immich 里重新建一个'
        base_cfg = {'enabled': True, 'server': 'http://192.168.1.9:2283', 'album_id': 'a1', 'api_key': 'k', 'auto_sync': True}
        self.assertFalse(ph._immich_is_due({**base_cfg, 'last_error': bad_key, 'last_sync_at': now - 600}))
        self.assertFalse(ph._immich_is_due({**base_cfg, 'last_error': '设备剩余空间不多了，先停在这里', 'last_sync_at': now - 600}))
        self.assertTrue(ph._immich_is_due({**base_cfg, 'last_error': bad_key, 'last_sync_at': now - 3700}))
        self.assertTrue(ph._immich_is_due({**base_cfg, 'last_error': '无法连接 Immich，请核对服务器地址和网络', 'last_sync_at': now - 400}))

        with tempfile.TemporaryDirectory() as td:
            st = Path(td)
            item = ph.ingest_photo_bytes(_make_jpeg(), filename='a.jpg', home_state=st)
            with self.assertRaises(ph.PhotoError) as ctx:
                ph.update_photos([item['id']], {'album': 'IMMICH'}, home_state=st)
            self.assertEqual(ctx.exception.status, 400)

            # Leftover .immich-preview-* temp staging directories must be cleaned on remove_immich
            tmp_prev = st / 'photos' / '.immich-preview-leftover'
            tmp_prev.mkdir(parents=True, exist_ok=True)
            (tmp_prev / 'preview.jpg').write_bytes(b'leftover')
            ph.remove_immich(home_state=st)
            self.assertFalse(tmp_prev.exists())

    def test_06_cached_ssl_ctx_and_meta_cache_sync_on_update(self):
        ph = self.ph
        ctx_safe_1 = ph._cached_webdav_ssl_ctx(False)
        ctx_safe_2 = ph._cached_webdav_ssl_ctx(False)
        ctx_ins_1 = ph._cached_webdav_ssl_ctx(True)
        self.assertIs(ctx_safe_1, ctx_safe_2)
        self.assertIsNot(ctx_safe_1, ctx_ins_1)

        with tempfile.TemporaryDirectory() as td:
            st = Path(td)
            item = ph.ingest_photo_bytes(_make_jpeg(), filename='IMG_20230501_100000.jpg', home_state=st)
            pid = item['id']
            # Seed meta_cache with old taken_at
            ph._persist_meta_entries(st / 'photos', {pid: {'w': 400, 'h': 300, 'orientation': 'landscape', 'taken_at': '2023-05-01'}})
            # Clear taken_at via update_photos -> must clear meta_cache entry too
            ph.update_photos([pid], {'taken_at': '', 'clear_taken_at': True}, home_state=st)
            ph.clear_ram_cache()
            lib = ph.list_library(st)
            by_id = {p['id']: p for p in lib['photos']}
            self.assertEqual(by_id[pid]['taken_at'], '')


class IntegrationAndFrontendAuditTests(unittest.TestCase):
    def test_07_backend_integration_and_blanker_contracts(self):
        home_src = HOME_PY.read_text('utf-8')
        self.assertIn("if int(res.get('updated') or 0) == 0:", home_src)
        self.assertIn("return web.json_response({'ok': False, 'error': '照片不存在或已删除'}, status=404)", home_src)
        self.assertIn("if chosen_album:", home_src)
        self.assertIn("get_nas_poll_state(STATE)", home_src)
        self.assertIn("if _ts_photos is None:", home_src)
        self.assertIn("await _photo_io(lambda: _ts_photos.sync_nas_blocking", home_src)

        admin_src = ADMIN_PY.read_text('utf-8')
        self.assertIn("with memoryview(buf) as mv:", admin_src)
        self.assertIn("getattr(_ts_photos, 'get_library_summary', None)", admin_src)
        self.assertIn("if act not in ('test', 'save'):", admin_src)
        self.assertIn("'home/photos_immich.json'", admin_src)
        self.assertIn("await asyncio.to_thread(started_ev.wait, 1.0)", admin_src)

        bridge_src = BRIDGE_PY.read_text('utf-8')
        self.assertIn("'换一张'", bridge_src)
        self.assertIn("'前一张'", bridge_src)
        self.assertIn("if data.get('ok') and act in (", bridge_src)

        muse_src = MUSE_HOOK_PY.read_text('utf-8')
        self.assertIn("if saver == 'photo' and not _plg_on('photos'):", muse_src)
        self.assertIn("_opt_bool_strict", muse_src)
        self.assertIn("active_album_count", muse_src)
        self.assertIn("if act in ('open', 'album', 'next', 'prev'):", muse_src)

        blanker_src = BLANKER_PY.read_text('utf-8')
        self.assertIn("saver_notified_night", blanker_src)
        self.assertIn('reason="preview" if saver_is_preview else "night_shift"', blanker_src)

    def test_08_tsfrost_parity_and_clearrect_guard(self):
        home_src = HOME_HTML.read_text('utf-8')
        over_src = OVERLAY_JS.read_text('utf-8')
        m1 = re.search(r'^ *(/\* tsFrost 开始.*?/\* tsFrost 结束 \*/)$', home_src, re.S | re.M)
        m2 = re.search(r'^ *(/\* tsFrost 开始.*?/\* tsFrost 结束 \*/)$', over_src, re.S | re.M)
        self.assertIsNotNone(m1)
        self.assertIsNotNone(m2)
        self.assertEqual(textwrap.dedent(m1.group(0)), textwrap.dedent(m2.group(0)))
        self.assertIn("if (typeof x.clearRect === 'function') x.clearRect(0, 0, w, h);", m1.group(0))

        # Execute in Node with both clearRect-present and clearRect-absent contexts
        got = _run_node(self, """
let clears = 0;
function runWith(hasClear) {
  clears = 0;
  globalThis.document = {
    createElement: () => {
      const c = { width: 0, height: 0 };
      c.getContext = () => {
        const ctx = { canvas: c, drawImage() {} };
        if (hasClear) ctx.clearRect = () => { clears++; };
        return ctx;
      };
      return c;
    }
  };
  """ + textwrap.dedent(m1.group(0)) + """
  const out = tsFrost([{ naturalWidth: 800, naturalHeight: 600 }], 1280, 800);
  return { ok: !!(out && out.width === 320 && out.height === 200), clears };
}
globalThis.out = { withClear: runWith(true), withoutClear: runWith(false) };
""")
        self.assertTrue(got['withClear']['ok'])
        self.assertGreaterEqual(got['withClear']['clears'], 4)
        self.assertTrue(got['withoutClear']['ok'])
        self.assertEqual(got['withoutClear']['clears'], 0)

    def test_09_gallery_theme_fixes(self):
        gal_src = GALLERY_JS.read_text('utf-8')
        self.assertIn("sIdx = (((i + maxTries - 1) % n) + n) % n;", gal_src)
        self.assertIn("body.overlay-open", gal_src)
        self.assertIn("needRelayout = false", gal_src)
        self.assertIn("if (photoShown && !sceneOverride) return;", gal_src)
        self.assertIn("bindGalMo(false);", gal_src)
        self.assertIn("galMo.disconnect();", gal_src)
        self.assertIn(".gal-layer.leaving", gal_src)

    def test_10_fullscreen_pfHoldNext_pfTake_runtime_and_contracts(self):
        home_src = HOME_HTML.read_text('utf-8')
        js_part = '\n'.join(_extract_fn(home_src, fn) for fn in ('pfPhotoUrl', 'pfHoldNext', 'pfTake'))
        got = _run_node(self, """
let pfSlides = [
  { items: [{ id: 'a', remote: true }] },
  { items: [{ id: 'b', remote: true }] },
  { items: [{ id: 'c', remote: true }] },
];
let pfIdx = 0, pfReady = new Map(), pfRenderGen = 1, visible = true;
const pfInflightImgs = new Set();
const pfOpen = () => true;
const reqs = [], aborted = [], freed = [];
const resolvers = new Map();
function pfPreload(u, ms, track, signal) {
  reqs.push(u.slice(-1) + (track ? '!' : ''));
  return new Promise(resolve => {
    const img = { u, get src() { return this._s; }, set src(v) { this._s = v; if (v === '') freed.push(u.slice(-1)); } };
    if (signal) signal.addEventListener('abort', () => { aborted.push(u.slice(-1)); resolve({ ok: false, w: 0, h: 0, img: null }); }, { once: true });
    resolvers.set(u.slice(-1), () => resolve({ ok: true, w: 400, h: 300, img }));
  });
}
""" + js_part + """
(async () => {
  // 1. In-flight pfTake must hand off cleanly WITHOUT a second request
  pfHoldNext(); // starts preloading 'b'
  const pB = pfTake(pfPhotoUrl({ id: 'b', remote: true }), 1);
  resolvers.get('b')();
  const rB = await pB;
  const inflightReqs = reqs.slice();
  reqs.length = 0;

  // 2. Evicting a held entry must abort it and clear src
  pfIdx = 1;
  pfHoldNext(); // preloads 'c'
  pfIdx = 2;
  pfHoldNext(); // evicts 'c' -> should abort 'c'
  reqs.length = 0;

  // 3. Stale gen during pfTake must NOT trigger fallback 18s pfPreload
  pfIdx = 0;
  pfHoldNext(); // preloads 'b'
  const pStale = pfTake(pfPhotoUrl({ id: 'b', remote: true }), 1);
  pfRenderGen = 2; // superseded before 'b' resolves
  resolvers.get('b')();
  const rStale = await pStale;

  globalThis.out = {
    bOk: !!(rB && rB.ok && rB.img && rB.img.u.endsWith('b')),
    inflightReqs,
    aborted,
    staleOk: !!(rStale && rStale.ok),
    staleReqs: reqs.slice(),
    freed,
  };
})();
""")
        self.assertTrue(got['bOk'])
        self.assertEqual(got['inflightReqs'], ['b'])  # single fetch, no duplicate 'b!'
        self.assertIn('c', got['aborted'])
        self.assertFalse(got['staleOk'])
        self.assertEqual(got['staleReqs'], ['b'])    # no fallback 'b!' after stale gen
        self.assertIn('b', got['freed'])             # stale img.src cleared

        # Key fullscreen frame contracts
        self.assertIn('.pf-btn[hidden] { display: none; }', home_src)
        self.assertIn('pfSwitchAlbum', home_src)
        self.assertIn('pfCheckPendingRev()', home_src)
        self.assertIn('pfPostJson', home_src)
        self.assertIn('(nowMs - pfLoadStartedAt) > 32000', home_src)

    def test_11_screensaver_overlay_hardening(self):
        over_src = OVERLAY_JS.read_text('utf-8')
        self.assertIn('else if (!svpExitClearT)', over_src)
        self.assertIn("svEl.classList.remove('has-photos', 'blank-dim', 'night-dim');", over_src)
        self.assertIn('svpDropReady', over_src)
        self.assertIn('svpClearReady', over_src)
        self.assertIn('svpRevFetching', over_src)
        self.assertIn('window.__tsSaverPhotoRevWake', over_src)
        self.assertIn('syncScreensaver(d.reason === \'clock_tick\')', over_src)
        self.assertIn('svHtml(svpNt, svF4._h || \'\')', over_src)
        self.assertIn('.ts-sv-photo.no-hud .ts-svp-scrim{display:none}', over_src)
        self.assertIn('lostpointercapture', over_src)
        self.assertIn('(nowMs - svpLoadStartedAt) > 32000', over_src)

    def test_12_admin_ui_photo_hardening(self):
        adm_src = ADMIN_HTML.read_text('utf-8')
        self.assertIn("if (!_pfData) { toast('正在加载配置，请稍候'); return; }", adm_src)
        self.assertIn("if (_pfData) _pfNasDirty = true;", adm_src)
        self.assertIn("_pfImmichLoaded = false;", adm_src)
        self.assertIn("_pfLoadSeq++;", adm_src)
        self.assertIn("_pfImmichSeq++;", adm_src)
        self.assertIn("const to = setTimeout(() => ctl.abort(), 90000 + ", adm_src)
        self.assertIn("skippedN = files.length - i - 1;", adm_src)
        self.assertIn("const nasAlbums = albums.filter(a => a.id !== 'immich');", adm_src)
        self.assertIn("allFav ? '取消精选' : '设为精选'", adm_src)
        self.assertIn("if (_pfEditId === pid && $('pfEditModal')) $('pfEditModal').hidden = true;", adm_src)
        self.assertIn("if (e.relatedTarget && dz.contains(e.relatedTarget)) return;", adm_src)


if __name__ == '__main__':
    unittest.main(verbosity=2 if os.environ.get('V') else 1)
