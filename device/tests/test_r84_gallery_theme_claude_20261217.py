#!/opt/thinksmart/client/current/.venv/bin/python
"""r84 (Claude, 2026-12-17): 第二套大屏主题「画报」(gallery)。

- 主题目录：画报和经典桌面共用底栏格子（各自存顺序），多一个「平时的背景」：相框照片 / 只用天气画报，
  默认相框照片；经典桌面不接受背景设置；改的不是大屏正在用的主题时，提示「换上这个主题后生效」；
- 主页服务：/gallery.js 有路由；home_theme 里带着 backdrop，状态签名也算上它（后台一改，大屏马上跟着变）；
- 主页：最后一个脚本之后加载 gallery.js 一次；render() 通知画报；画报停在桌面上（不是夜里）时屏保画面不盖上来，
  但只是「软暂停」（不发 /api/screensaver/hold）：屏保时间到了照常调暗、到熄屏时间照常熄屏，屏幕不会整天亮着；
- gallery.js 的样式守住大屏的规矩（整数 px、400/700 字重、字号不小于 15px、不用 backdrop-filter），
  html 上的状态类（gal-on / gal-ui / gal-night / gal-photo / gal-cov）只能写成 html.gal-xxx：
  夜里那一层原来也叫 .gal-night，<html class="gal-night"> 跟着被 display:none，整屏白了；
- 夜里 0:00–6:30 和熄屏程序的「夜里」一致；桌面上的照片最快 30 秒换一张，铺满只裁不到 7%（和相框一样）；
- 后台主题商店：画报有自己的效果图画法和四张真机效果图（三块整屏 + 一条底栏，尺寸核对），说明文字齐全。
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'system' / 'bin' / 'thinksmart_themes.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
HOME_PY = (DEV_DIR / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
HOME_WEB = (DEV_DIR / 'home' / 'web') if IS_REPO else Path('/usr/local/share/thinksmart-home')
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
ADMIN_WEB = (DEV_DIR / 'admin' / 'web') if IS_REPO else Path('/usr/local/share/thinksmart-admin')
BLANKER = (DEV_DIR / 'kiosk' / 'idle-blanker.py') if IS_REPO else Path('/usr/local/bin/idle-blanker.py')
OVERLAY_JS = (DEV_DIR / 'monitor' / 'web' / 'home_overlay.js') if IS_REPO else Path('/usr/local/share/thinksmart-monitor/home_overlay.js')

GALLERY_JS = HOME_WEB / 'gallery.js'
HTML_STATE = ('gal-on', 'gal-ui', 'gal-night', 'gal-photo', 'gal-cov')


def _load_themes():
    loader = importlib.machinery.SourceFileLoader('thinksmart_themes_r84', str(SYS_BIN / 'thinksmart_themes.py'))
    spec = importlib.util.spec_from_loader('thinksmart_themes_r84', loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _gallery_css() -> str:
    src = GALLERY_JS.read_text(encoding='utf-8')
    m = re.search(r'const CSS = `(.*?)`;', src, re.S)
    assert m, 'gallery.js: const CSS block missing'
    return re.sub(r'/\*.*?\*/', '', m.group(1), flags=re.S)


def _webp_size(path: Path) -> tuple[int, int]:
    b = path.read_bytes()[:40]
    four = b[12:16]
    if four == b'VP8X':
        return 1 + int.from_bytes(b[24:27], 'little'), 1 + int.from_bytes(b[27:30], 'little')
    if four == b'VP8 ':
        return struct.unpack('<H', b[26:28])[0] & 0x3FFF, struct.unpack('<H', b[28:30])[0] & 0x3FFF
    v = int.from_bytes(b[21:25], 'little')
    return (v & 0x3FFF) + 1, ((v >> 14) & 0x3FFF) + 1


class GalleryCatalogTests(unittest.TestCase):
    def setUp(self):
        self.t = _load_themes()

    def test_01_gallery_in_catalog_sharing_the_dock(self):
        resp = self.t.build_admin_themes_response({}, plugin_flags={})
        got = [x['id'] for x in resp['themes']]
        self.assertEqual(got, [x['id'] for x in self.t.HOME_THEMES_CATALOG])
        self.assertEqual(got[:2], ['classic', 'gallery'], '经典桌面要排第一（老测试按 themes[0] 取它）')
        self.assertEqual(self.t.default_dock_order('gallery'), self.t.default_dock_order('classic'))
        gal = next(x for x in resp['themes'] if x['id'] == 'gallery')
        self.assertEqual(gal['name'], '画报')
        self.assertTrue(gal['capabilities'].get('dock_order'))
        self.assertTrue(gal['capabilities'].get('backdrop'))
        self.assertEqual([b['id'] for b in gal['backdrops']], ['photos', 'weather'])
        self.assertEqual(gal['backdrop'], 'photos')
        classic = resp['themes'][0]
        self.assertNotIn('backdrops', classic)

    def test_02_backdrop_normalize_and_payload(self):
        t = self.t
        self.assertEqual(t.normalize_backdrop('gallery', 'weather'), 'weather')
        self.assertEqual(t.normalize_backdrop('gallery', 'bogus'), 'photos')
        self.assertEqual(t.normalize_backdrop('gallery', None), 'photos')
        p = t.active_home_theme_payload({'active_theme': 'gallery', 'themes': {'gallery': {'backdrop': 'weather'}}})
        self.assertEqual((p['active'], p['backdrop']), ('gallery', 'weather'))
        self.assertEqual(p['dock_order'], t.default_dock_order('gallery'))
        p2 = t.active_home_theme_payload({'active_theme': 'gallery', 'themes': {'gallery': {'backdrop': 'x'}}})
        self.assertEqual(p2['backdrop'], 'photos')
        self.assertNotIn('backdrop', t.active_home_theme_payload({}))

    def test_03_apply_backdrop_and_messages(self):
        t = self.t
        cfg = {'city': '演示城', 'themes': {'classic': {'dock_order': t.default_dock_order('classic'), 'accent': '#123456'}}}
        up, err, msg = t.apply_theme_update(cfg, {'theme_id': 'gallery', 'backdrop': 'weather'})
        self.assertIsNone(err)
        self.assertEqual(up['themes']['gallery']['backdrop'], 'weather')
        self.assertEqual(up['active_theme'], 'classic')
        self.assertEqual(up['themes']['classic'].get('accent'), '#123456')
        self.assertEqual(up['city'], '演示城')
        self.assertIn('换上这个主题后生效', msg)
        up2, err2, msg2 = t.apply_theme_update(up, {'active_theme': 'gallery'})
        self.assertIsNone(err2)
        self.assertEqual(t.active_home_theme_payload(up2)['backdrop'], 'weather', '换主题不能把背景选择丢掉')
        _, _, msg3 = t.apply_theme_update(up2, {'theme_id': 'gallery', 'backdrop': 'photos'})
        self.assertIn('大屏马上跟着变', msg3)
        _, _, msg4 = t.apply_theme_update(up2, {'theme_id': 'classic', 'dock_order': t.default_dock_order('classic')})
        self.assertIn('所有主题共用', msg4)
        self.assertIn('大屏即将自动刷新', msg4)
        for bad in ({'theme_id': 'classic', 'backdrop': 'photos'}, {'theme_id': 'gallery', 'backdrop': 'sky'},
                    {'theme_id': 'gallery', 'backdrop': 3}, {'theme_id': 'gallery', 'backdrop_x': 'photos'}):
            res, e, _ = t.apply_theme_update(cfg, bad)
            self.assertIsNone(res, bad)
            self.assertTrue(e, bad)


class GalleryHomeServerTests(unittest.TestCase):
    def setUp(self):
        self.src = HOME_PY.read_text(encoding='utf-8')

    def test_04_route_and_state_signature(self):
        self.assertIn("app.router.add_get('/gallery.js', static_file('gallery.js', 'application/javascript'))", self.src)
        self.assertRegex(self.src, r"theme_sig = \(.*h_theme\.get\('backdrop'\)")
        self.assertEqual(self.src.count("{'active': ht['active'], 'dock_order': list(ht['dock_order'])}"), 1,
                         '主页状态里的主题都要经过 _home_theme_copy（才带得上 backdrop）')

    def test_05_home_theme_copy_carries_backdrop(self):
        import ast
        tree = ast.parse(self.src)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_home_theme_copy')
        ns: dict = {}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), 'home', 'exec'), ns)
        src = {'active': 'gallery', 'dock_order': ['a', 'b'], 'backdrop': 'weather'}
        out = ns['_home_theme_copy'](src)
        self.assertEqual(out, src)
        out['dock_order'].append('c')
        self.assertEqual(src['dock_order'], ['a', 'b'], '要复制一份，不能改到缓存')
        self.assertNotIn('backdrop', ns['_home_theme_copy']({'active': 'classic', 'dock_order': []}))


class GalleryHomePageTests(unittest.TestCase):
    def setUp(self):
        self.html = (HOME_WEB / 'index.html').read_text(encoding='utf-8')
        self.js = GALLERY_JS.read_text(encoding='utf-8')

    def test_06_loaded_once_after_the_page_scripts(self):
        tag = '<script src="/gallery.js"></script>'
        self.assertEqual(self.html.count(tag), 1)
        # 2026-12-17 Claude r85：小伙伴主题（buddy.js）紧跟在画报后面加载，也是主页的最后
        self.assertRegex(self.html.rstrip(), re.escape(tag) + r'\n(?:<script src="/buddy\.js"></script>\n)?</body>\n</html>$',
                         '画报要在主页所有脚本之后加载')
        self.assertEqual(self.html.count('<script src="/study_tools.js"></script>'), 1)
        self.assertIn("if (typeof tsGalleryOnState === 'function') tsGalleryOnState();", self.html)
        self.assertIn("(typeof tsGalleryHoldsSaver === 'function' && tsGalleryHoldsSaver())", self.html)
        self.assertIn('post({ saverHold: { focus, night, muse, photo: photoHeld, museOpen, gallery } });', self.html)
        ov = OVERLAY_JS.read_text(encoding='utf-8')
        self.assertIn("const homeSoftHold = homeVisNow && !!svHold.gallery && svStyleNow() !== 'market';", ov)
        self.assertIn('busyOrBlocked || homeHold || homeSoftHold ||', ov)
        m = re.search(r'^\s*svHoldWanted = (.*);$', ov, re.M)
        self.assertIsNotNone(m)
        self.assertNotIn('SoftHold', m.group(1), '画报不能让屏幕整天亮着：软暂停不进 /api/screensaver/hold')
        self.assertIn('gallery: !!h.gallery', ov)
        for name in ('window.tsGalleryOnState = onState', 'window.tsGalleryHoldsSaver = holdsSaver', 'window.tsGallery = {'):
            self.assertIn(name, self.js)
        # 画报用到的主页函数都还在（改名了这里会红）
        for fn in ('musicAct', 'openWeatherPage', 'openMessages', 'openCountdownPage', 'syncSaverHold', 'upItems',
                   'pfBuildSlides', 'pfPreload', 'pfPhotoUrl', 'pfMakeBackdrop', 'pfMemoryYears', 'pfFmtTaken', 'safeCover', 'wKind'):
            self.assertRegex(self.html, rf'(function|const) {fn}\b', fn)
        for v in ('lastWeatherBase', 'sunTimes'):
            self.assertRegex(self.html, rf'let [^;\n]*\b{v}\b', v)

    def test_07_css_house_rules(self):
        css = _gallery_css()
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [], '只用整数 px')
        self.assertEqual(sorted(set(re.findall(r'font-weight:\s*(\d+)', css)) - {'400', '700'}), [])
        small = [int(x) for x in re.findall(r'font-size:\s*(\d+)px', css) if int(x) < 15]
        self.assertEqual(small, [], '字号不小于 15px')
        code = re.sub(r'/\*.*?\*/', '', self.js, flags=re.S)
        self.assertFalse('backdrop-filter' in code, '大屏上不用 backdrop-filter（模糊底用小画布放大）')
        # 会动的只有 transform / opacity
        for kf in re.findall(r'@keyframes \w+ \{(.*?)\}\s*\}', css, re.S):
            props = set(re.findall(r'([a-z-]+):', kf))
            self.assertTrue(props <= {'transform', 'opacity'}, props)

    def test_08_html_state_classes_never_style_elements(self):
        css = _gallery_css()
        selectors = re.findall(r'(?:^|\})\s*([^{}@]+?)\s*\{', css, re.S)
        for sel in selectors:
            for part in sel.split(','):
                for cls in HTML_STATE:
                    for m in re.finditer(rf'\.{cls}(?![\w-])', part):
                        before = part[:m.start()]
                        self.assertTrue(re.search(r'html(?:\[[^\]]*\]|[.:][\w-]+(?:\([^)]*\))?)*(?::not\()?$', before),
                                        f'「{part.strip()}」：{cls} 是 <html> 上的状态，只能写成 html.{cls}')
        marks = set(re.findall(r'class="([^"]+)"', re.sub(r'/\*.*?\*/', '', self.js, flags=re.S)))
        used = {c for m in marks for c in m.split()}
        self.assertEqual(sorted(used & set(HTML_STATE)), [], '页面元素不能用 <html> 状态类的名字')

    def test_09_night_window_and_photo_rules_match_the_device(self):
        m = re.search(r'const NIGHT_END = (\d+) \* 60 \+ (\d+);', self.js)
        self.assertIsNotNone(m)
        b = BLANKER.read_text(encoding='utf-8')
        mb = re.search(r'^NIGHT_FROM, NIGHT_TO = \((\d+), (\d+)\), \((\d+), (\d+)\)', b, re.M)
        self.assertIsNotNone(mb, 'idle-blanker NIGHT_FROM/NIGHT_TO')
        self.assertEqual((mb.group(1), mb.group(2)), ('0', '0'))
        self.assertEqual((m.group(1), m.group(2)), (mb.group(3), mb.group(4)), '画报的夜里要和熄屏程序一致')
        self.assertIn('const MIN_SEC = 30;', self.js)
        self.assertIn('const COVER_CROP = 0.07;', self.js)
        self.assertIn("kind = crop <= 0.07 ? 'cover' : 'fit';", self.html, '相框的铺满规则变了，画报要跟着改')
        self.assertIn('const UI_MS = 8000;', self.js)
        # 夜里的副标题只写真正的闹钟：提醒、倒计时、吃药提醒（家里服务用这个前缀）都不写
        self.assertIn("a.kind === 'alarm' && !String(a.label || '').startswith('吃药提醒')".replace('startswith', 'startsWith'), self.js)
        self.assertIn("MED_ALARM_PREFIX = '吃药提醒 · '", HOME_PY.read_text(encoding='utf-8'))

    def test_10_gallery_js_parses(self):
        jsc = shutil.which('jsc') or '/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc'
        node = shutil.which('node')
        if node:
            r = subprocess.run([node, '--check', str(GALLERY_JS)], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            return
        if not Path(jsc).is_file():
            self.skipTest('没有 node / jsc')
        with tempfile.TemporaryDirectory() as td:
            probe = Path(td) / 'probe.js'
            probe.write_text("try { new Function(read(arguments[0])); print('OK'); } catch (e) { print('ERR ' + e); }", encoding='utf-8')
            # 2026-12-17 Claude r85：Mac 的 jsc 打不开带中文的路径（仓库在「共享文件夹/联想view」下），先拷一份到临时目录
            src = Path(td) / 'gallery.js'
            shutil.copyfile(GALLERY_JS, src)
            r = subprocess.run([jsc, str(probe), '--', str(src)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), 'OK', r.stdout + r.stderr)


GAL_SCENE = r"""
{ // 画报停在桌面上：屏保画面不盖上来，但不发常亮；熄屏照常
  const s = make(); s.window.__tsSaverHold({ gallery: true }); s.phase('saver');
  const holds = q => q.posts.filter(x => /screensaver\/hold/.test(x[0])).map(x => x[1].hold);
  const r = out.gal = { saver: s.look().shown, holds: holds(s) };
  s.phase('blank'); r.blank = s.look().shown; r.dim = s.look().dim;
  s.phase('awake', 'ui'); s.window.__tsSaverHold({ gallery: false }); s.phase('saver'); r.after = s.look().shown;
  s.phase('awake', 'ui'); s.set({ sub: { saverHold: false } }); s.window.__tsSaverHold({ gallery: true }); s.phase('saver'); r.sub = s.look().shown;   // 开着别的页面时画报管不着
  const p = make(); p.window.__tsSaverHold({ photo: true }); p.phase('saver');
  r.photo = { saver: p.look().shown, holds: holds(p) };   // 对照：电子相框是真的常亮
}
var __out = JSON.stringify(out);
"""


def _load_r46():
    f = TESTS_DIR / 'test_r46_screensaver_claude_20261210.py'
    spec = importlib.util.spec_from_file_location('r46_for_r84', f)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class GallerySaverSimTests(unittest.TestCase):
    """真的执行大屏外壳里的屏保脚本（借 r46 的模拟屏）。"""

    def test_13_soft_hold(self):
        r46 = _load_r46()
        txt = OVERLAY_JS.read_text(encoding='utf-8')
        src = r46.HARNESS.replace('/*HELPERS*/', r46.notice_helpers(txt)).replace('/*BLOCK*/', r46.saver_block(txt)) + GAL_SCENE
        out = r46.run_js(src)
        if out is None:
            self.skipTest('没有可用的 JavaScriptCore')
        g = out['gal']
        self.assertFalse(g['saver'], '画报停在桌面上时屏保画面不盖上来')
        self.assertEqual(g['holds'], [], '画报只是软暂停：不能让屏幕整天亮着')
        self.assertTrue(g['blank'] and g['dim'], '到了熄屏时间照常熄屏')
        self.assertTrue(g['after'], '换回经典桌面 / 进了夜里，屏保照常')
        self.assertTrue(g['sub'], '开着别的页面时照常进屏保')
        self.assertEqual(g['photo'], {'saver': False, 'holds': [True]})


class GalleryAdminStoreTests(unittest.TestCase):
    def setUp(self):
        self.html = (ADMIN_WEB / 'index.html').read_text(encoding='utf-8')

    def test_11_store_renderer_and_texts(self):
        # 2026-12-17 Claude r85：后面又加了「小伙伴」，这里只看经典桌面排第一、画报自己那一项
        mr = re.search(r'const _TS_PREVIEW_RENDERERS = \{\n(.*?)\};', self.html, re.S)
        self.assertIsNotNone(mr)
        self.assertTrue(mr.group(1).startswith('  classic: _tsPaintClassic,\n'), mr.group(1)[:80])
        self.assertIn('  gallery: _tsPaintGallery,\n', mr.group(1))
        mb = re.search(r'const _TS_SHOT_BANDS = \{([^}]*)\};', self.html)
        self.assertIsNotNone(mb)
        self.assertRegex(mb.group(1), r'(?:^|[\s,])gallery: 3\b')
        self.assertRegex(self.html, r"\n  gallery: \['平时照片铺满屏幕")
        for marker in ('id="tsDetailViewSeg"', 'data-ts-gview="idle"', 'data-ts-gview="tap"', 'id="themeBackdropCard"',
                       'id="themeBackdropList"', 'data-ts-backdrop=', 'id="themeShotNote"', "saveThemePatch({ theme_id: item.id, backdrop:"):
            self.assertIn(marker, self.html, marker)
        t = _load_themes()
        styles = {x.get('preview_style') or x['id'] for x in t.build_admin_themes_response({}, plugin_flags={})['themes']}
        m = re.search(r'const _TS_PREVIEW_RENDERERS = \{(.*?)\};', self.html, re.S)
        self.assertEqual(styles, set(re.findall(r'(\w+): _tsPaint\w+', m.group(1))), '每套主题都要有效果图画法')

    def test_12_store_screenshots(self):
        m = re.search(r'^THEME_SHOT_RE = re\.compile\(r\'([^\']+)\'\)', ADMIN_PY.read_text(encoding='utf-8'), re.M)
        rx = re.compile(m.group(1))
        geo = {'land': (1280, 800), 'port': (800, 1280)}
        for o, (w, h) in geo.items():
            for tone in ('dark', 'light'):
                name = f'theme-gallery-{o}-{tone}.webp'
                self.assertTrue(rx.fullmatch(name), name)
                f = ADMIN_WEB / name
                self.assertTrue(f.is_file(), name)
                head = f.read_bytes()[:16]
                self.assertEqual((head[:4], head[8:12]), (b'RIFF', b'WEBP'), name)
                self.assertGreater(f.stat().st_size, 40_000, name)
                # 1.5 倍：三块整屏（平时·照片、点一下、平时·天气画报）+ 112 高的底栏一条
                self.assertEqual(_webp_size(f), (round(w * 1.5), round((3 * h + 112) * 1.5)), name)


if __name__ == '__main__':
    unittest.main()
