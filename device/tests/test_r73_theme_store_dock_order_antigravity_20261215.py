"""Unit tests for Theme Store catalog, per-theme dock ordering, admin API, and home live sync."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import aiohttp  # type: ignore
except ImportError:
    aiohttp = None

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'system' / 'bin' / 'thinksmart_themes.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')
HOME_PY = (DEV_DIR / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
HOME_HTML = (DEV_DIR / 'home' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-home/index.html')
HOME_APPS = (DEV_DIR / 'home' / 'web' / 'apps.json') if IS_REPO else Path('/usr/local/share/thinksmart-home/apps.json')
STUDY_CSS = (DEV_DIR / 'home' / 'web' / 'study_tools.css') if IS_REPO else Path('/usr/local/share/thinksmart-home/study_tools.css')
if str(SYS_BIN) not in sys.path:
    sys.path.insert(0, str(SYS_BIN))


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class ThemeStoreCoreTests(unittest.TestCase):
    def setUp(self):
        self.themes = _load_mod('thinksmart_themes_r73', SYS_BIN / 'thinksmart_themes.py')

    def test_01_catalog_normalization_and_fallback_never_drops_buttons(self):
        defaults = self.themes.default_dock_order('classic')
        self.assertEqual(defaults[0], 'xiaozhi')
        self.assertIn('muse', defaults)
        self.assertIn('settings', defaults)

        # Partial order + duplicates + unknown IDs -> keeps valid order, drops junk, appends missing slots
        norm = self.themes.normalize_dock_order('classic', ['music', 'xiaozhi', 'music', 'unknown_btn', 123])
        self.assertEqual(norm[:2], ['music', 'xiaozhi'])
        self.assertEqual(len(norm), len(defaults))
        self.assertEqual(set(norm), set(defaults))

        # Corrupt raw config falls back safely to classic default
        payload = self.themes.active_home_theme_payload({'active_theme': 'nonexistent', 'themes': 'bad'})
        self.assertEqual(payload['active'], 'classic')
        self.assertEqual(payload['dock_order'], defaults)

    def test_02_apply_update_preserves_cities_and_validates_inputs(self):
        orig = {'city': '杭州', 'extra_cities': ['北京', '三亚'], 'city_ids': {'北京': '101010100'}}
        new_ord = ['settings', 'xiaozhi', 'music', 'photos', 'muse', 'focus', 'tools', 'messages', 'server', 'market', 'tutor']
        updated, err, msg = self.themes.apply_theme_update(orig, {'theme_id': 'classic', 'dock_order': new_ord})
        self.assertIsNone(err)
        self.assertIn('所有主题共用', msg)
        self.assertEqual(updated['city'], '杭州')
        self.assertEqual(updated['extra_cities'], ['北京', '三亚'])
        self.assertEqual(updated['city_ids'], {'北京': '101010100'})
        self.assertEqual(updated['active_theme'], 'classic')
        self.assertEqual(updated['themes']['classic']['dock_order'], new_ord)

        # Reset restores default order while keeping cities intact
        reset_cfg, err_r, _ = self.themes.apply_theme_update(updated, {'theme_id': 'classic', 'reset_dock_order': True})
        self.assertIsNone(err_r)
        self.assertEqual(reset_cfg['themes']['classic']['dock_order'], self.themes.default_dock_order('classic'))
        self.assertEqual(reset_cfg['city'], '杭州')

        # Reject unknown theme, unknown button ID, unknown field, conflicting reset+order
        for bad_patch in (
            {},
            {'active_theme': 'ghost'},
            {'theme_id': 'classic', 'dock_order': ['xiaozhi', 'hacked_id']},
            {'theme_id': 'classic', 'dock_order': ['xiaozhi'], 'reset_dock_order': True},
            {'evil_key': 1},
        ):
            res, e, _ = self.themes.apply_theme_update(orig, bad_patch)
            self.assertIsNone(res)
            self.assertIsNotNone(e, f'Should reject {bad_patch!r}')

    def test_03_plugin_visibility_flags_in_admin_response(self):
        resp = self.themes.build_admin_themes_response(
            {},
            plugin_flags={'muse': False, 'tutor': False, 'monitor': True, 'focus': False, 'sleep': True, 'photos': False},
        )
        self.assertTrue(resp['ok'])
        classic = resp['themes'][0]
        by_id = {s['id']: s for s in classic['dock_slots']}
        self.assertTrue(by_id['xiaozhi']['visible'])
        self.assertFalse(by_id['muse']['visible'])
        self.assertFalse(by_id['tutor']['visible'])
        self.assertFalse(by_id['photos']['visible'])
        self.assertTrue(by_id['server']['visible'])
        self.assertTrue(by_id['focus']['visible'])  # sleep=True keeps focus/sleep tile visible

    def test_04_ui_static_markers_in_admin_and_home(self):
        import re
        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        for marker in (
            "id: 'themes'",
            'data-view="themes"',
            'id="themeStoreListView"',
            'id="themeDetailView"',
            'id="themeCardGrid"',
            'id="themeDockList"',
            'id="themeDockPreview"',
            'id="btnThemeDockSave"',
            'id="btnThemeDockReset"',
            "api('api/themes'",
            'photos: \'frame\'',
            '_TS_PREVIEW_RENDERERS',
            '_themeHasUnsaved',
            # Claude 12-16：手画的 CSS 小模型（${sideHtml}${calHtml}）换成了设备上真实拍的截图，
            # 底栏按顺序从截图里一格一格摆回去；这些是新版的标记
            '_tsPaintClassic',
            '_TS_SHOT_ORDER',
            'id="themeVariantRow"',
            'id="themeDockLiveScr"',
            'ts-dock-grip',
        ):
            self.assertIn(marker, adm_html, f'Missing admin theme marker: {marker}')

        # Every classic dock slot must have an explicit icon entry in _TS_DOCK_ICONS and match apps.json
        m_ic = re.search(r'const _TS_DOCK_ICONS = \{(.*?)\};', adm_html, re.S)
        self.assertIsNotNone(m_ic, 'Missing _TS_DOCK_ICONS map')
        ic_keys = set(re.findall(r'([a-z_]+)\s*:', m_ic.group(1)))
        defaults = self.themes.default_dock_order('classic')
        self.assertTrue(set(defaults).issubset(ic_keys), f'Missing icon keys: {set(defaults) - ic_keys}')

        apps = json.loads(HOME_APPS.read_text(encoding='utf-8'))
        app_ids = [a['id'] for a in apps['apps'] if a.get('group') == 'app' and not a.get('hidden')]
        self.assertEqual(defaults, app_ids)

        adm_css = '\n'.join(re.findall(r'<style[^>]*>(.*?)</style>', adm_html, re.S))
        self.assertEqual(re.findall(r'\d+\.\d+px', adm_css), [])

        home_html = HOME_HTML.read_text(encoding='utf-8')
        for marker in ('homeThemeState', 'applyHomeTheme', 'st.home_theme', 'dock_order', 'html[data-theme="light"] .app[data-app="photos"]'):
            self.assertIn(marker, home_html, f'Missing home theme marker: {marker}')

        # Portrait dock-8 must never hide the music button
        study_css = STUDY_CSS.read_text(encoding='utf-8')
        self.assertNotIn('.dock-8 .app[data-app="music"] { display: none', study_css)

    def test_05_apply_update_preserves_unknown_theme_keys(self):
        orig = {
            'active_theme': 'classic',
            'themes': {
                'classic': {'dock_order': self.themes.default_dock_order('classic'), 'accent': '#ff9900'},
                'future_clock': {'density': 'compact'},
            },
        }
        updated, err, _ = self.themes.apply_theme_update(orig, {'theme_id': 'classic', 'reset_dock_order': True})
        self.assertIsNone(err)
        self.assertEqual(updated['themes']['classic'].get('accent'), '#ff9900')
        self.assertEqual(updated['themes']['future_clock'], {'density': 'compact'})


    def test_06_real_screenshot_previews_match_the_screen(self):
        """Claude 12-16：主题商店的效果图是设备上真实拍的经典桌面。底栏的格子、顺序或尺寸一改，
        这里就会失败，提醒重新拍图（rk36）并改 _TS_SHOT_VER。"""
        import re
        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        m = re.search(r"const _TS_SHOT_ORDER = \[(.*?)\];", adm_html, re.S)
        self.assertIsNotNone(m, 'Missing _TS_SHOT_ORDER')
        shot_order = re.findall(r"'([a-z_]+)'", m.group(1))
        # New, opt-in slots use generated icons instead of crops from the stock theme sheet.
        self.assertIn('market', self.themes.default_dock_order('classic'))
        self.assertIn('ts-vs-gen', adm_html)
        self.assertEqual(shot_order, [k for k in self.themes.default_dock_order('classic') if k != 'market'], '截图里的底栏顺序和主题默认顺序不一样了：重新拍图')
        self.assertIn("_TS_PREVIEW_RENDERERS = {\n  classic: _tsPaintClassic,", adm_html)
        web_dir = ADMIN_HTML.parent
        for o in ('land', 'port'):
            for t in ('dark', 'light'):
                f = web_dir / f'theme-classic-{o}-{t}.webp'
                self.assertTrue(f.is_file(), f'missing {f.name}')
                head = f.read_bytes()[:16]
                self.assertEqual((head[:4], head[8:12]), (b'RIFF', b'WEBP'), f.name)
                self.assertGreater(f.stat().st_size, 40_000, f.name)
        self.assertIn('src="remote-mi-2.webp"', adm_html)
        head = (web_dir / 'remote-mi-2.webp').read_bytes()[:16]
        self.assertEqual((head[:4], head[8:12]), (b'RIFF', b'WEBP'))
        # 主题预览只放行这一种图片名，别的（路径、别的后缀、别的方向）一律 404
        admin_src = ADMIN_PY.read_text(encoding='utf-8')
        m2 = re.search(r"^THEME_SHOT_RE = re\.compile\(r'([^']+)'\)", admin_src, re.M)
        self.assertIsNotNone(m2, 'Missing THEME_SHOT_RE in admin')
        rx = re.compile(m2.group(1))
        for ok in ('theme-classic-land-dark.webp', 'theme-classic-port-light.webp', 'theme-warm_wood-land-dark.webp'):
            self.assertTrue(rx.fullmatch(ok), ok)
        for bad in ('theme-classic-side-dark.webp', 'theme-classic-land-dark.webp.bak', 'theme-../x-land-dark.webp',
                    'theme--land-dark.webp', 'index.html', 'theme-classic-land-dark.png'):
            self.assertIsNone(rx.fullmatch(bad), bad)
        self.assertIn(r"r.add_get(r'/admin/{name:favicon\.svg|icon\.png|remote-mi-2\.webp|theme-[a-z0-9_-]+\.webp}', admin.asset)", admin_src)
        # 效果图里底栏的尺寸来自大屏的 CSS：这几条一变，截图和 _TS_SHOT_GEO 就过时了
        home_html = HOME_HTML.read_text(encoding='utf-8')
        for rule in ('.dock.dock-10 { gap: 6px; }',
                     '.dock.dock-10 .app { flex: 1 1 0; min-width: 0; border-radius: 20px; gap: 6px; padding: 10px 4px; overflow: hidden; }',
                     '.dock.dock-10 .app .ai { width: 48px; height: 48px; border-radius: 15px; }',
                     '.dock.dock-9 { gap: 8px; }',
                     '.dock.dock-9 .app .ai { width: 52px; height: 52px; border-radius: 16px; }',
                     'body.dock-one #dock.dock-row.dock-10 { gap: 4px; }',
                     'body.dock-one #dock.dock-row.dock-10 .app .ai { width: 42px; height: 42px; border-radius: 14px; }',
                     'body.dock-one #dock.dock-row.dock-9 { gap: 6px; }',
                     'body.dock-one #dock.dock-row.dock-9 .app .ai { width: 46px; height: 46px; border-radius: 15px; }',
                     'body.dock-one .wrap { grid-template-rows: 404px 352px 84px 228px minmax(0, 1fr); }'):
            self.assertIn(rule, home_html, f'大屏底栏样式变了，主题商店效果图要重拍：{rule}')


@unittest.skipIf(aiohttp is None, 'aiohttp not installed')
class ThemeStoreAdminApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_and_post_themes_end_to_end(self):
        from aiohttp.test_utils import TestClient, TestServer

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home_dir = root / 'home'
            home_dir.mkdir()
            cfg_p = home_dir / 'config.json'
            cfg_p.write_text(json.dumps({'city': '北京', 'extra_cities': ['上海']}, ensure_ascii=False), encoding='utf-8')
            env_ov = {
                'ADMIN_STATE': str(root / 'admin'),
                'ADMIN_HOME_STATE': str(home_dir),
                'ADMIN_MIHOMO_CFG': str(root / 'missing.yaml'),
            }
            with mock.patch.dict(os.environ, env_ov, clear=False):
                adm_mod = _load_mod('thinksmart_admin_r73', ADMIN_PY)
                app = adm_mod.make_app(adm_mod.Admin())
                hdr = {'X-TS-Peer': '127.0.0.1', 'X-TS-Admin': '1'}
                async with TestClient(TestServer(app)) as cl:
                    r1 = await cl.get('/admin/api/themes', headers=hdr)
                    self.assertEqual(r1.status, 200)
                    j1 = await r1.json()
                    self.assertEqual(j1['active_theme'], 'classic')
                    self.assertTrue(j1['themes'][0]['is_default_order'])

                    custom_ord = ['music', 'photos', 'xiaozhi', 'muse', 'focus', 'tools', 'messages', 'server', 'market', 'tutor', 'settings']
                    r2 = await cl.post('/admin/api/themes', json={'theme_id': 'classic', 'dock_order': custom_ord}, headers=hdr)
                    self.assertEqual(r2.status, 200)
                    j2 = await r2.json()
                    self.assertEqual(j2['themes'][0]['dock_order'], custom_ord)
                    self.assertFalse(j2['themes'][0]['is_default_order'])

                    # Verify disk persisted cleanly AND preserved city/extra_cities
                    saved = json.loads(cfg_p.read_text(encoding='utf-8'))
                    self.assertEqual(saved['city'], '北京')
                    self.assertEqual(saved['extra_cities'], ['上海'])
                    self.assertEqual(saved['themes']['classic']['dock_order'], custom_ord)

                    # Invalid button ID -> 400
                    r3 = await cl.post('/admin/api/themes', json={'theme_id': 'classic', 'dock_order': ['bad_id']}, headers=hdr)
                    self.assertEqual(r3.status, 400)

                    # Reset back to default
                    r4 = await cl.post('/admin/api/themes', json={'theme_id': 'classic', 'reset_dock_order': True}, headers=hdr)
                    self.assertEqual(r4.status, 200)
                    j4 = await r4.json()
                    self.assertTrue(j4['themes'][0]['is_default_order'])


if __name__ == '__main__':
    unittest.main()
