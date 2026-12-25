#!/opt/thinksmart/client/current/.venv/bin/python
"""r86 (Claude, 2026-12-17): 主题商店里每个底栏按钮加一个显示开关（用户：「所有主题里面的按钮增加一个隐藏的开关，
像音乐在桌面直接可以点完全可以隐藏」）。

- 主题目录：每个主题和顺序一样各存一份 dock_hidden（只在不为空时写），只认这个主题有的按钮、按默认顺序排；
  不能把按钮全关掉；「恢复默认」= 默认顺序 + 全部显示；
- 主页服务：主页状态里的主题带上 dock_hidden（_home_theme_copy 复制一份），状态签名里也有它，改了大屏马上刷新；
- 大屏主页：renderDock 跳过关掉的按钮（不占位置）；万一剩下的全被插件关掉，留下「设置」（在 JavaScriptCore 里真的跑）；
- 后台：每行一个开关（只改草稿，「保存到大屏」一起存顺序和开关），至少留一个看得到的按钮；预览、四张小图、主题卡上的个数
  都不算关掉的；效果图底栏补上大屏 .dock-8 那一档尺寸。
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

try:
    import aiohttp  # type: ignore
except ImportError:
    aiohttp = None

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'system' / 'bin' / 'thinksmart_themes.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
HOME_PY = (DEV_DIR / 'home' / 'thinksmart-home.py') if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
HOME_WEB = (DEV_DIR / 'home' / 'web') if IS_REPO else Path('/usr/local/share/thinksmart-home')
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')
if str(SYS_BIN) not in sys.path:
    sys.path.insert(0, str(SYS_BIN))   # thinksmart-admin.py imports thinksmart_http / thinksmart_themes from here, as installed


def _load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _themes():
    return _load('thinksmart_themes_r86', SYS_BIN / 'thinksmart_themes.py')


def _run_js(src: str):
    """Runs src in JavaScriptCore (gi on the device, jsc on the Mac); src sets __out to a JSON string. None = no engine."""
    spec = importlib.util.spec_from_file_location('r46_for_r86', TESTS_DIR / 'test_r46_screensaver_claude_20261210.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.run_js(src)


def _js_function(src: str, head: str) -> str:
    """The whole `function name(...) { ... }` that starts with head (braces counted, strings and templates skipped)."""
    a = src.index(head)
    i = src.index('{', a)
    depth, q, k = 0, None, i
    while k < len(src):
        c = src[k]
        if q:
            if c == '\\':
                k += 2
                continue
            if c == q:
                q = None
        elif c in '\'"`':
            q = c
        elif c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return src[a:k + 1]
        k += 1
    raise AssertionError(f'unterminated function {head!r}')


class DockHiddenCatalogTests(unittest.TestCase):
    def setUp(self):
        self.t = _themes()

    def test_01_normalize(self):
        t = self.t
        self.assertEqual(t.normalize_dock_hidden('classic', ['settings', 'music', 'bogus', 'music', 3, ' tools ']),
                         ['music', 'tools', 'settings'], '只认这个主题有的按钮、去重、按默认顺序排')
        self.assertEqual(t.normalize_dock_hidden('gallery', 'music'), [])
        self.assertEqual(t.normalize_dock_hidden('buddy', None), [])
        self.assertEqual(t.normalize_dock_hidden('classic', t.default_dock_order('classic')), [], '全关掉的坏配置当作没关')

    def test_02_save_payload_and_per_theme(self):
        t = self.t
        cfg = {'city': '演示城', 'themes': {'classic': {'dock_order': t.default_dock_order('classic'), 'accent': '#123456'}}}
        up, err, msg = t.apply_theme_update(cfg, {'theme_id': 'classic', 'dock_order': t.default_dock_order('classic'),
                                                  'dock_hidden': ['tools', 'music']})
        self.assertIsNone(err)
        self.assertIn('所有主题共用', msg)
        self.assertIn('2 个按钮不显示', msg)
        self.assertIn('大屏即将自动刷新', msg)
        self.assertEqual(up['dock_hidden'], ['music', 'tools'])
        self.assertEqual(up['themes']['classic']['dock_hidden'], ['music', 'tools'])
        self.assertEqual(up['themes']['gallery']['dock_hidden'], ['music', 'tools'])
        self.assertEqual(up['themes']['classic']['accent'], '#123456', '别的设置不能丢')
        self.assertEqual(up['city'], '演示城')
        p = t.active_home_theme_payload(up)
        self.assertEqual(p['dock_hidden'], ['music', 'tools'])
        self.assertEqual(p['dock_order'], t.default_dock_order('classic'))
        # 所有主题共用一套底栏：在任意主题里改开关，全局同步生效，换主题也保持一致
        up2, err2, msg2 = t.apply_theme_update(up, {'theme_id': 'buddy', 'dock_hidden': ['settings']})
        self.assertIsNone(err2)
        self.assertIn('所有主题共用', msg2)
        self.assertIn('大屏即将自动刷新', msg2)
        self.assertEqual(t.active_home_theme_payload(up2)['dock_hidden'], ['settings'])
        up3, _, _ = t.apply_theme_update(up2, {'active_theme': 'buddy'})
        self.assertEqual(t.active_home_theme_payload(up3)['dock_hidden'], ['settings'], '换主题保持同一套底栏开关')
        self.assertEqual(up3['themes']['classic']['dock_hidden'], ['settings'])
        up4, _, _ = t.apply_theme_update(up3, {'active_theme': 'gallery'})
        self.assertEqual(t.active_home_theme_payload(up4)['dock_hidden'], ['settings'])
        # 只改开关也行；全部打开就把字段去掉
        up5, err5, msg5 = t.apply_theme_update(up, {'theme_id': 'classic', 'dock_hidden': []})
        self.assertIsNone(err5)
        self.assertIn('按钮全部显示', msg5)
        self.assertNotIn('dock_hidden', up5)
        self.assertNotIn('dock_hidden', up5['themes']['classic'])
        self.assertNotIn('dock_hidden', up5['themes']['gallery'])
        self.assertNotIn('dock_hidden', t.active_home_theme_payload(up5))

    def test_03_rejects(self):
        t = self.t
        cfg = {'city': '演示城'}
        all_ids = t.default_dock_order('classic')
        for bad, why in (
            ({'theme_id': 'classic', 'dock_hidden': all_ids}, '底栏至少要留一个按钮'),
            ({'theme_id': 'classic', 'dock_hidden': ['music', 'hacked']}, 'hacked'),
            ({'theme_id': 'classic', 'dock_hidden': 'music'}, '格式无效'),
            ({'theme_id': 'classic', 'dock_hidden': ['music', 7]}, '格式无效'),
            ({'theme_id': 'classic', 'dock_hidden': ['music', '  ']}, '格式无效'),
            ({'theme_id': 'classic', 'dock_hidden': ['music'], 'reset_dock_order': True}, 'reset_dock_order'),
            ({'theme_id': 'ghost', 'dock_hidden': ['music']}, '不存在'),
        ):
            res, e, _ = t.apply_theme_update(cfg, bad)
            self.assertIsNone(res, bad)
            self.assertIn(why, e or '', bad)

    def test_04_reset_shows_everything_again(self):
        t = self.t
        up, _, _ = t.apply_theme_update({}, {'theme_id': 'gallery', 'dock_order': list(reversed(t.default_dock_order('gallery'))),
                                             'dock_hidden': ['photos']})
        self.assertEqual(up['themes']['gallery']['dock_hidden'], ['photos'])
        r, err, msg = t.apply_theme_update(up, {'theme_id': 'gallery', 'reset_dock_order': True})
        self.assertIsNone(err)
        self.assertEqual(r['themes']['gallery']['dock_order'], t.default_dock_order('gallery'))
        self.assertNotIn('dock_hidden', r['themes']['gallery'])
        self.assertIn('隐藏的按钮也都放回来了', msg)
        _, _, msg2 = t.apply_theme_update(r, {'theme_id': 'gallery', 'reset_dock_order': True})
        self.assertNotIn('放回来', msg2)

    def test_05_admin_response(self):
        t = self.t
        up, _, _ = t.apply_theme_update({}, {'theme_id': 'classic', 'dock_hidden': ['music']})
        resp = t.build_admin_themes_response(up, plugin_flags={'monitor': False})
        by = {x['id']: x for x in resp['themes']}
        self.assertEqual(by['classic']['dock_hidden'], ['music'])
        self.assertEqual(by['gallery']['dock_hidden'], ['music'])
        self.assertEqual(by['buddy']['dock_hidden'], ['music'])
        slots = {s['id']: s for s in by['classic']['dock_slots']}
        self.assertTrue(slots['music']['hidden'])
        self.assertTrue(slots['music']['visible'], 'visible 仍只表示插件开没开')
        self.assertFalse(slots['xiaozhi']['hidden'])
        self.assertFalse(slots['server']['visible'])
        self.assertFalse(slots['server']['hidden'])
        self.assertTrue(next(s for s in by['gallery']['dock_slots'] if s['id'] == 'music')['hidden'])
        # 配置里写坏了的开关读出来是干净的
        resp2 = t.build_admin_themes_response({'themes': {'classic': {'dock_hidden': ['music', 'x', 'music']}}}, plugin_flags={})
        self.assertEqual(resp2['themes'][0]['dock_hidden'], ['music'])


class DockHiddenHomeServerTests(unittest.TestCase):
    def test_06_state_copy_and_signature(self):
        import ast
        src = HOME_PY.read_text(encoding='utf-8')
        tree = ast.parse(src)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_home_theme_copy')
        ns: dict = {}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), 'home', 'exec'), ns)
        ht = {'active': 'buddy', 'dock_order': ['a', 'b', 'c'], 'dock_hidden': ['b']}
        out = ns['_home_theme_copy'](ht)
        self.assertEqual(out, ht)
        out['dock_hidden'].append('c')
        self.assertEqual(ht['dock_hidden'], ['b'], '要复制一份，不能改到缓存')
        self.assertNotIn('dock_hidden', ns['_home_theme_copy']({'active': 'classic', 'dock_order': [], 'dock_hidden': []}))
        self.assertRegex(src, r"theme_sig = \(.*tuple\(h_theme\.get\('dock_hidden'\) or \(\)\)\)",
                         '状态签名里没有 dock_hidden：后台改了开关，大屏要等别的东西变了才刷新')


HOME_STUBS = r"""
var apps = __APPS__;
var QUICK_IDS = [], QUICK_SUB = {}, PLUG = {};
function pluginOn(p) { return PLUG[p] !== false; }
function enabledToolTabs() { return PLUG.tools === false ? [] : ['calc']; }
function focusEnabled() { return PLUG.focus !== false; }
function sleepEnabled() { return PLUG.sleep !== false; }
function enabledMsgTabs() { return ['messages']; }
var homeThemeState = { active: 'classic', dock_order: [], dock_hidden: [] };
function mkCls() { var s = {}; return { s: s, toggle: function (c, on) { s[c] = !!on; }, contains: function (c) { return !!s[c]; }, add: function (c) { s[c] = true; }, remove: function (c) { delete s[c]; } }; }
var document = { body: { classList: mkCls() } };
var dockEl = { classList: mkCls(), innerHTML: '', querySelectorAll: function () { return []; } };
function $(id) { return id === 'dock' ? dockEl : null; }
function tileColor() { return '#000'; }
function svg() { return ''; }
function esc(s) { return String(s); }
function dockTileTitle(a) { return a.title; }
var dockTiles = new Map();
function post() {}
function runApp() {}
function applySrvBadge() {}
"""

HOME_RUN = r"""
function ids() { return (dockEl.innerHTML.match(/data-app="[a-z_]+"/g) || []).map(function (x) { return x.slice(10, -1); }); }
function shot(plug, ht) { PLUG = plug; homeThemeState = ht; renderDock(); return { ids: ids(), one: !!document.body.classList.s['dock-one'], d8: !!dockEl.classList.s['dock-8'] }; }
var r = {};
r.none = shot({}, { active: 'classic', dock_order: [], dock_hidden: [] });
r.hid = shot({market:false}, { active: 'classic', dock_order: [], dock_hidden: ['music', 'tools'] });
r.ord = shot({}, { active: 'buddy', dock_order: ['settings', 'music', 'xiaozhi'], dock_hidden: ['music'] });
r.fallback = shot({ market: false, muse: false, photos: false, monitor: false, tutor: false, tools: false, focus: false, sleep: false },
                  { active: 'gallery', dock_order: [], dock_hidden: ['xiaozhi', 'music', 'messages', 'settings'] });
r.kept = shot({ market: false, muse: false, photos: false, monitor: false, tutor: false, tools: false, focus: false, sleep: false },
              { active: 'gallery', dock_order: [], dock_hidden: ['xiaozhi', 'messages', 'settings'] });
__out = JSON.stringify(r);
"""


class DockHiddenHomePageTests(unittest.TestCase):
    def setUp(self):
        self.html = (HOME_WEB / 'index.html').read_text(encoding='utf-8')

    def test_07_theme_state_carries_hidden(self):
        h = self.html
        self.assertIn("let homeThemeState = { active: 'classic', dock_order: [], dock_hidden: [] };", h)
        self.assertIn("const sig = active + '|' + dockOrder.join(',') + '|' + dockHidden.join(',');", h,
                      '只改开关时签名不变，大屏就不重画底栏')
        self.assertIn('homeThemeState = { active, dock_order: dockOrder, dock_hidden: dockHidden };', h)

    def test_08_render_dock_skips_hidden_in_jsc(self):
        apps = json.loads((HOME_WEB / 'apps.json').read_text(encoding='utf-8'))['apps']
        js = HOME_STUBS.replace('__APPS__', json.dumps(apps, ensure_ascii=False)) + _js_function(self.html, 'function renderDock() {') + HOME_RUN
        out = _run_js(js)
        if out is None:
            self.skipTest('no JavaScriptCore here')
        every = [a['id'] for a in apps if a.get('group') == 'app' and not a.get('hidden')]
        self.assertEqual(out['none']['ids'], every)
        self.assertEqual(out['hid']['ids'], [x for x in every if x not in ('music', 'tools', 'market')], '关掉的按钮不出现，也不占位置')
        self.assertTrue(out['hid']['one'])
        self.assertTrue(out['hid']['d8'], '行情插件关着，10 个关掉 2 个 = 8 个，用大屏 8 格那一档')
        self.assertEqual(out['ord']['ids'][:2], ['settings', 'xiaozhi'], '顺序照旧，关掉的跳过')
        self.assertNotIn('music', out['ord']['ids'])
        self.assertEqual(out['fallback']['ids'], ['settings'], '剩下的全被插件关掉时留下「设置」')
        self.assertTrue(out['fallback']['one'], '底栏不能空：空了竖屏会换成两行的布局')
        self.assertEqual(out['kept']['ids'], ['music'], '还有看得到的按钮时，关掉的「设置」不会自己回来')


ADMIN_RUN = r"""
var _themeDraftOrder = [], _themeDraftHidden = [];
__FNS__
var item = { dock_order: ['xiaozhi', 'music', 'server', 'settings'], dock_hidden: ['music'],
  dock_slots: [{ id: 'xiaozhi', visible: true }, { id: 'music', visible: true }, { id: 'server', visible: false }, { id: 'settings', visible: true }] };
var r = {};
r.saved = _tsShown(_tsSlots(item), _tsHidSet(item, false)).map(function (s) { return s.id; });
_themeDraftOrder = item.dock_order.slice(); _themeDraftHidden = ['music'];
r.clean = _themeDraftDirty(item);
_themeDraftHidden = ['music', 'settings'];
r.dirty = _themeDraftDirty(item);
r.draft = _tsShown(_tsSlots(item, _themeDraftOrder), _tsHidSet(item, true)).map(function (s) { return s.id; });
_themeDraftHidden = ['music']; _themeDraftOrder = ['music', 'xiaozhi', 'server', 'settings'];
r.moved = _themeDraftDirty(item);
__out = JSON.stringify(r);
"""


class DockHiddenAdminPageTests(unittest.TestCase):
    def setUp(self):
        self.html = ADMIN_HTML.read_text(encoding='utf-8')

    def test_09_switch_rows_save_and_reset(self):
        h = self.html
        for marker in (
            'let _themeDraftHidden = [];',
            'class="plg-sw ts-dock-sw',
            'role="switch" aria-checked="${on}"',
            'data-dock-hide="${esc(s.id)}"',
            "e.target.closest('[data-dock-hide]')",
            "toast('底栏至少要留一个按钮')",
            'saveThemePatch({ theme_id: _themeSelectedId, dock_order: _themeDraftOrder, dock_hidden: _themeDraftHidden });',
            '<h2>底栏图标</h2>',
            '恢复默认</button>',
            '.ts-dock-row.off .ts-dock-ic, .ts-dock-row.off .ts-dock-info { opacity: .45; }',
        ):
            self.assertIn(marker, h, marker)
        reset = _js_function(h, "$('btnThemeDockReset')?.addEventListener('click', () => {")
        self.assertIn('_themeDraftHidden = [];', reset, '「恢复默认」要把关掉的按钮也放回来')
        # 打开、读到新数据、保存成功后，草稿开关都跟着已保存的
        self.assertIn('_themeDraftHidden = Array.isArray(item.dock_hidden) ? [...item.dock_hidden] : [];', h)
        self.assertEqual(h.count('_themeDraftHidden = [...(curItem.dock_hidden || [])]'), 2)
        # 预览、四张小图、主题卡都不算关掉的
        self.assertEqual(h.count('.filter(s => s.visible)'), 0, '还有地方只按插件过滤底栏格子')
        self.assertGreaterEqual(h.count('_tsShown('), 4)

    def test_10_draft_logic_in_jsc(self):
        h = self.html
        fns = '\n'.join(_js_function(h, head) for head in ('function _tsSlots(', 'function _tsHidSet(', 'function _tsShown(',
                                                         'function _themeDraftDirty('))
        out = _run_js(ADMIN_RUN.replace('__FNS__', fns))
        if out is None:
            self.skipTest('no JavaScriptCore here')
        self.assertEqual(out['saved'], ['xiaozhi', 'settings'], '已保存：关掉的和插件没开的都不在底栏')
        self.assertFalse(out['clean'])
        self.assertTrue(out['dirty'], '只改开关也算没保存')
        self.assertEqual(out['draft'], ['xiaozhi'])
        self.assertTrue(out['moved'])

    def test_11_preview_tiers_follow_the_screen_css(self):
        css = (HOME_WEB / 'study_tools.css').read_text(encoding='utf-8')
        land = re.search(r'@media \(orientation: landscape\) \{(.*?)\n\}', css, re.S).group(1)
        port = re.search(r'@media \(orientation: portrait\) \{(.*?)\n\}', css, re.S).group(1)

        def px(block, sel, prop):
            m = re.search(re.escape(sel) + r' \{[^}]*?\b' + prop + r': (\d+)px', block)
            self.assertIsNotNone(m, f'{sel} {prop}')
            return int(m.group(1))

        want_land = [8, px(land, '.dock.dock-8', 'gap'), px(land, '.dock.dock-8 .app', 'border-radius'), px(land, '.dock.dock-8 .app .ai', 'width')]
        want_port = [8, px(port, '#dock.dock-row.dock-8', 'gap'), px(port, '#dock.dock-row.dock-8 .app', 'border-radius'),
                     px(port, '#dock.dock-row.dock-8 .app .ai', 'width')]
        geo = re.search(r'const _TS_SHOT_GEO = \{(.*?)\n\};', self.html, re.S).group(1)
        tiers = {o: json.loads(re.search(o + r': \{.*?tiers: (\[\[.*?\]\])', geo).group(1)) for o in ('land', 'port')}
        self.assertIn(want_land, tiers['land'], '效果图里 8 个按钮的尺寸要和大屏 .dock-8 一样')
        self.assertIn(want_port, tiers['port'])
        for o in ('land', 'port'):
            self.assertEqual([x[0] for x in tiers[o]], sorted((x[0] for x in tiers[o]), reverse=True), 'tiers 要从多到少排')

    def test_12_admin_css_rules(self):
        css = '\n'.join(re.findall(r'<style[^>]*>(.*?)</style>', self.html, re.S))
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [])
        block = css[css.index('.ts-dock-hid {'):css.index('.ts-dock-sw {')]
        self.assertEqual(sorted(set(re.findall(r'font-weight: (\d+)', block))), ['700'])


@unittest.skipIf(aiohttp is None, 'aiohttp not installed')
class DockHiddenAdminApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_13_post_and_get_end_to_end(self):
        from aiohttp.test_utils import TestClient, TestServer
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home_dir = root / 'home'
            home_dir.mkdir()
            cfg_p = home_dir / 'config.json'
            cfg_p.write_text(json.dumps({'city': '演示城'}, ensure_ascii=False), encoding='utf-8')
            env = {'ADMIN_STATE': str(root / 'admin'), 'ADMIN_HOME_STATE': str(home_dir), 'ADMIN_MIHOMO_CFG': str(root / 'missing.yaml')}
            with mock.patch.dict(os.environ, env, clear=False):
                adm = _load('thinksmart_admin_r86', ADMIN_PY)
                app = adm.make_app(adm.Admin())
                hdr = {'X-TS-Peer': '127.0.0.1', 'X-TS-Admin': '1'}
                async with TestClient(TestServer(app)) as cl:
                    t = _themes()
                    r1 = await cl.post('/admin/api/themes', json={'theme_id': 'classic', 'dock_order': t.default_dock_order('classic'),
                                                                  'dock_hidden': ['music']}, headers=hdr)
                    self.assertEqual(r1.status, 200)
                    j1 = await r1.json()
                    self.assertIn('1 个按钮不显示', j1['message'])
                    self.assertEqual(j1['themes'][0]['dock_hidden'], ['music'])
                    saved = json.loads(cfg_p.read_text(encoding='utf-8'))
                    self.assertEqual(saved['themes']['classic']['dock_hidden'], ['music'])
                    self.assertEqual(saved['city'], '演示城')
                    r2 = await cl.get('/admin/api/themes', headers=hdr)
                    j2 = await r2.json()
                    self.assertTrue(next(s for s in j2['themes'][0]['dock_slots'] if s['id'] == 'music')['hidden'])
                    r3 = await cl.post('/admin/api/themes', json={'theme_id': 'classic', 'dock_hidden': t.default_dock_order('classic')}, headers=hdr)
                    self.assertEqual(r3.status, 400)
                    self.assertEqual(json.loads(cfg_p.read_text(encoding='utf-8'))['themes']['classic']['dock_hidden'], ['music'],
                                     '被拒绝的请求不能改到配置')


if __name__ == '__main__':
    unittest.main()
