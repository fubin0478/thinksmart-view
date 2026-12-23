#!/opt/thinksmart/client/current/.venv/bin/python
"""r117 (Claude, 2026-12-24): 窗景，第五套桌面主题。换的是整台大屏的样子，不只是主页。

- 主题目录：排在最后；page_look() 给收不到主题广播的页面用（开机页），只认 spectrum / vista；
- 底图：24 种风景 × 横竖屏，照片和玻璃各一份，内页另有整页底。无损 WebP（有损的在暗处有一格一格的方块），
  没有多余的文件，出处表每种都有，作者和许可跟画报主题那 18 张对得上；
- 7 种天气 × 清晨/白天/傍晚/夜里 × 深浅色，每一格都有照片；
- 主页服务 /vista/{name} 只认这几种名字，只给普通文件；
- 样式只在这套主题开着时生效：整数像素，字重 400/700，字不小于 15，不在大屏上现算模糊；
- 单独的页面和小智那一层：收到广播就换，并记下来，下次打开第一眼就是对的；
- 主题商店里图标的位置和大屏的底栏一样，四张效果图的尺寸对得上。
"""
from __future__ import annotations

import json
import os
import re
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parents[1]
IS_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()


def share(name: str) -> Path:
    return DEV / name / 'web' if IS_REPO else Path(f'/usr/local/share/thinksmart-{name}')


HOME, ADMIN = share('home'), share('admin')
HOME_PY = DEV / 'home/thinksmart-home.py' if IS_REPO else Path('/usr/local/bin/thinksmart-home.py')
VISTA = HOME / 'vista'
OVERLAY = share('monitor') / 'home_overlay.js'
WELCOME = share('kiosk') / 'welcome.html'
PAGES = {'music': share('qqmusic') / 'index.html', 'monitor': share('monitor') / 'index.html', 'tutor': share('tutor') / 'index.html',
         'market': HOME / 'market.html', 'welcome': WELCOME}
KINDS = ('clear', 'partly', 'cloudy', 'rain', 'storm', 'snow', 'fog')
sys.path.insert(0, str(DEV / 'system/bin' if IS_REPO else Path('/usr/local/bin')))
import thinksmart_themes as themes  # noqa: E402


def text(p: Path) -> str:
    return p.read_text(encoding='utf-8')


def webp(p: Path) -> tuple[int, int, bool]:
    """(宽, 高, 是不是无损)"""
    b = p.read_bytes()
    assert b[:4] == b'RIFF' and b[8:12] == b'WEBP', p
    at = 12
    while b[at:at + 4] not in (b'VP8 ', b'VP8L'):
        at += 8 + (int.from_bytes(b[at + 4:at + 8], 'little') + 1) // 2 * 2
    if b[at:at + 4] == b'VP8L':
        v = int.from_bytes(b[at + 9:at + 13], 'little')
        return 1 + (v & 0x3FFF), 1 + ((v >> 14) & 0x3FFF), True
    w, h = struct.unpack('<HH', b[at + 14:at + 18])
    return w & 0x3FFF, h & 0x3FFF, False


def block(p: Path) -> str:
    """一个页面里窗景自己的那段样式"""
    t = text(p)
    assert t.count('/* >>> vista */') == t.count('/* <<< vista */') + (p == OVERLAY and t.count("split('/* >>> vista */')") - t.count("split('/* <<< vista */')")), p
    return t.split('/* >>> vista */', 1)[1].split('/* <<< vista */', 1)[0]


def rules(css: str):
    """逐条给出 (选择器, 内容)；@media 拆开，@font-face 单独算"""
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    css = re.sub(r'url\((?:"[^"]*"|[^)]*)\)', 'url()', css)
    assert css.count('{') == css.count('}'), '大括号要成对'
    for m in re.finditer(r'([^{}]+)\{([^{}]*)\}', css):
        yield m.group(1).split('{')[-1].strip(), m.group(2)


class Catalogue(unittest.TestCase):
    def test_vista_is_the_fifth_theme(self):
        self.assertEqual(themes.list_theme_ids(), ('classic', 'gallery', 'buddy', 'spectrum', 'vista'))
        t = {x['id']: x for x in themes.HOME_THEMES_CATALOG}
        self.assertEqual((t['vista']['name'], t['vista']['en_name'], t['vista']['badge'], t['vista']['preview_style']), ('窗景', 'Vista', '新主题', 'vista'))
        self.assertEqual([x['id'] for x in themes.HOME_THEMES_CATALOG if x['badge'] == '新主题'], ['vista'], '只有最新的一套挂「新主题」')
        self.assertEqual(themes.default_dock_order('vista'), themes.default_dock_order('classic'))
        cfg, err, _ = themes.apply_theme_update({'active_theme': 'gallery'}, {'active_theme': 'vista'})
        self.assertFalse(err)
        self.assertEqual(themes.active_home_theme_payload(cfg)['active'], 'vista')

    def test_page_look_reads_the_saved_theme(self):
        real = os.open
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'config.json'
            for saved, want in (('vista', 'vista'), ('spectrum', 'spectrum'), ('classic', ''), ('gallery', ''), (7, ''), (None, '')):
                f.write_text(json.dumps({'active_theme': saved}))
                with mock.patch.object(themes, '_look_cache', (0.0, '')), mock.patch.object(themes.os, 'open', lambda p, flags: real(f, flags)):
                    self.assertEqual(themes.page_look(), want, saved)
                    self.assertIs(themes.spectrum_active(), want == 'spectrum')
            for bad in ('[]', '{', ''):
                f.write_text(bad)
                with mock.patch.object(themes, '_look_cache', (0.0, '')), mock.patch.object(themes.os, 'open', lambda p, flags: real(f, flags)):
                    self.assertEqual(themes.page_look(), '', bad)
            f.unlink()
            with mock.patch.object(themes, '_look_cache', (0.0, '')), mock.patch.object(themes.os, 'open', lambda p, flags: real(f, flags)):
                self.assertEqual(themes.page_look(), '')


class Pictures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = text(HOME / 'vista.js')
        cls.src = dict(re.findall(r"(\w+): '([\w-]+)'", cls.js.split('const SRC = {', 1)[1].split('};', 1)[0]))
        cls.origin = {k: (by, lic) for k, by, lic in re.findall(r"'([\w-]+)': \['[^']+', '([^']+)', '([^']+)'\]", cls.js.split('const FROM = {', 1)[1].split('};', 1)[0])}
        body = cls.js.split('const PICK = {', 1)[1].split('\n  };', 1)[0]
        cls.pick = {tone: {k: re.findall(r"'(\w+)'", v) for k, v in re.findall(r'(\w+): \[([^\]]+)\]', part)}
                    for tone, part in zip(('dark', 'light'), body.split('light: {'))}

    def test_every_weather_and_time_has_a_photo(self):
        for tone, table in self.pick.items():
            self.assertEqual(sorted(table), sorted(KINDS), tone)
            for kind, row in table.items():
                self.assertEqual(len(row), 4, f'{tone} {kind}：清晨、白天、傍晚、夜里')
                for name in row:
                    self.assertIn(name, self.src, f'{tone} {kind}')
                    self.assertEqual(name.startswith('l'), tone == 'light', '浅色用提亮的那份（l 开头），深色用压暗的')
        for name, photo in self.src.items():
            self.assertIn(photo, self.origin, f'{name} 要有作者和许可')

    def test_files_are_complete_and_nothing_is_left_over(self):
        pages = ''.join(text(p) for p in (HOME / 'vista.css', OVERLAY, HOME / 'market.html'))
        by_address = set(re.findall(r'/vista/([\w-]+)\.webp', pages))
        home = {f'{n}-{o}{g}' for n in self.src for o in 'lp' for g in ('', '-g')}
        want = home | by_address
        self.assertEqual({p.stem for p in VISTA.glob('*.webp')}, want, '缺图，或者有用不到的图')
        self.assertEqual({p.name for p in VISTA.iterdir() if p.suffix != '.webp' and not p.name.startswith('.')}, {'CREDITS.md', 'num.ttf', 'num-t.ttf'})
        total = 0
        for p in sorted(VISTA.glob('*.webp')):
            size = (1280, 800) if '-l' in p.stem[2:] else (800, 1280)
            self.assertEqual(webp(p), (*size, True), f'{p.name}：和屏幕一样大，无损')
            self.assertLess(p.stat().st_size, 320_000, p.name)
            total += p.stat().st_size
        self.assertLess(total, 9_000_000, '更新包每次都要整个下载，别让它再变大')

    def test_credits_name_every_picture(self):
        md = text(VISTA / 'CREDITS.md')
        rows = {}
        for ln in md.splitlines():
            m = re.match(r'\| `(\w+)` \| (?:深色|浅色)：(.+?) \| .+? \| \[.+\]\(https://commons\.wikimedia\.org/wiki/File:\S+\) \| (.+?) \| \[(CC BY[^\]]*)\]\(https://creativecommons\.org/licenses/\S+\) \|$', ln)
            if m:
                rows[m.group(1)] = (m.group(2), m.group(3), m.group(4))
        self.assertEqual(set(rows), set(self.src))
        for name, (use, by, lic) in rows.items():
            self.assertEqual((by, lic), self.origin[self.src[name]], name)
            used = any(name in row for table in self.pick.values() for row in table.values())
            self.assertEqual(use != '只用在内页', used, name)
        old = text(HOME / 'gallery.js')
        for photo, (by, lic) in self.origin.items():
            self.assertRegex(old, rf"'{photo}':\s*\{{ place: '[^']+', by: '{re.escape(by)}', lic: '{re.escape(lic)}'", '作者和许可跟原来那 18 张一致')

    def test_route_only_serves_these_names(self):
        src = text(HOME_PY)
        rx = re.compile(re.search(r"vista_re = re\.compile\(r'([^']+)'\)", src).group(1))
        for p in VISTA.iterdir():
            if p.suffix in ('.webp', '.ttf'):
                self.assertTrue(rx.fullmatch(p.name), p.name)
        for bad in ('../config.json', 'CREDITS.md', 'dawn.webp', 'dawn-l.png', 'dawn-l-g-g.webp', '.dawn-l.webp', 'num.ttf/x', 'q-q-dawn-l.webp', 'DAWN-l.webp'):
            self.assertIsNone(rx.fullmatch(bad), bad)
        handler = src.split('async def get_vista_asset(request):', 1)[1].split('\n    csp = (', 1)[0]
        for must in ('vista_re.fullmatch(name)', "SHARE / 'vista' / name", 'path.lstat()', 'stat.S_ISREG', "'X-Content-Type-Options': 'nosniff'"):
            self.assertIn(must, handler)
        self.assertIn("app.router.add_get('/vista/{name}', get_vista_asset)", src)


class Styles(unittest.TestCase):
    def test_only_active_with_this_theme(self):
        sheets = {'home': (text(HOME / 'vista.css'), r'html\[data-home-theme="vista"\]|#tsVista|\.vs-')}
        for name, p in PAGES.items():
            sheets[name] = (block(p), r'html\.vista\b' if name == 'market' else r'html\[data-vista\]')
        sheets['overlay'] = (block(OVERLAY), r'html\[data-vista\]')
        for name, (css, own) in sheets.items():
            n = 0
            for sel, body in rules(css):
                if sel.startswith('@font-face'):
                    continue
                n += 1
                depth = part = ''
                parts = []
                level = 0
                for ch in sel:   # 顶层逗号才分开，:is(a, b) 里面的不算
                    level += (ch == '(') - (ch == ')')
                    if ch == ',' and not level:
                        parts.append(part)
                        part = ''
                    else:
                        part += ch
                for one in parts + [part]:
                    self.assertRegex(one.strip(), rf'^(?:{own})', f'{name}: {one.strip()[:90]}')
            self.assertGreater(n, 20, name)

    def test_house_rules(self):
        for name, css in [('home', text(HOME / 'vista.css')), ('overlay', block(OVERLAY))] + [(n, block(p)) for n, p in PAGES.items()]:
            for sel, body in rules(css):
                if sel.startswith('@font-face'):
                    continue
                where = f'{name}: {sel[:80]}'
                self.assertNotIn('backdrop-filter', body, where)
                self.assertNotRegex(body, r'(?<![-\w])filter:\s*(?!none)', where)
                self.assertNotRegex(re.sub(r'letter-spacing:[^;]*', '', body), r'\d*\.\d+px', where)
                for w in re.findall(r'font-weight:\s*(\w+)', body) + re.findall(r'(?<!-)font:\s*(\d+)\s', body):
                    self.assertIn(w, ('400', '700', 'inherit'), where)
                for px in re.findall(r'font-size:\s*(\d+)px', body) + re.findall(r'(?<!-)font:\s*\d+\s+(\d+)px', body):
                    self.assertTrue(px == '0' or int(px) >= 15, f'{where} {px}px')

    def test_pages_follow_the_theme_and_remember_it(self):
        home = text(HOME / 'index.html')
        self.assertIn('<link rel="stylesheet" href="/vista.css">', home)
        self.assertLess(home.index('<script src="/vista.js"></script>'), home.index('<script src="/gallery.js"></script>'))
        self.assertIn("post({ cmd:'homeTheme', spectrum:active === 'spectrum', vista:active === 'vista' });", home)
        ov = text(OVERLAY)
        self.assertIn('theme: uiTheme, mode: themeMode, spectrum, vista }', ov)
        self.assertIn("if (!isXZ) style.textContent = style.textContent.split('/* >>> vista */')[0] + style.textContent.split('/* <<< vista */')[1];", ov, '单独打开的音乐页、服务器页有自己的一份')
        for name in ('music', 'monitor', 'tutor'):
            t = text(PAGES[name])
            self.assertRegex(t[:t.index('<style')], r"localStorage\.getItem\('ts\.look'\) ?=== ?'vista'", f'{name}：画出来之前就知道是哪套')
            self.assertRegex(t, r"toggleAttribute\('data-vista', ?!!(?:e\.data|d)\.vista\)", name)
            self.assertRegex(t, r"localStorage\.setItem\('ts\.look', ?(?:e\.data|d)\.vista ?\? ?'vista' ?: ?''\)", name)
        self.assertIn("vista=homeTheme==='vista'", text(PAGES['market']))
        self.assertIn("q.get('vista')==='1'", text(WELCOME))

    def test_background_pictures_are_the_agreed_ones(self):
        """每个页面只有一张安静的整页底（q- 开头，已经虚化）；清楚的照片只留给字少的几页"""
        css = text(HOME / 'vista.css')
        got = {}
        for name, f in re.findall(r'--pg-(\w+): url\("/vista/([\w-]+)\.webp', css):
            got.setdefault(name, set()).add(f)
        soft = {'msg', 'time', 'tool', 'muse'}
        self.assertEqual({k for k, v in got.items() if all(x.startswith('q-') for x in v)}, soft)
        self.assertEqual({k for k, v in got.items() if not any(x.startswith('q-') for x in v)} - {k for k in got if k.endswith('g')}, {'days', 'run'} - {k for k in got if k.endswith('g')})
        for name, files in got.items():
            self.assertEqual(len(files), 4, f'{name}：横竖 × 深浅各一张')


    def test_small_text_and_states_stay_readable(self):
        """几处文件用的是同一套文字颜色；玻璃最亮（深色）、最暗（浅色）的地方小字也看得清；出了异常，计数还是红的。"""
        def lum(c):
            v = [int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            v = [x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4 for x in v]
            return .2126 * v[0] + .7152 * v[1] + .0722 * v[2]

        def ratio(a, b):
            a, b = sorted((lum(a), lum(b)), reverse=True)
            return (a + .05) / (b + .05)

        full = lambda c: '#' + ''.join(x * 2 for x in c[1:]) if len(c) == 4 else c
        sets = {'home': re.findall(r'--t1: (#\w+); --t2: (#\w+); --t3: (#\w+);', text(HOME / 'vista.css'))[:2],
                'overlay': [tuple(map(full, m)) for m in re.findall(r'\n  --t1:(#\w+);--t2:(#\w+);--t3:(#\w+);\n', text(OVERLAY))[:2]]}
        for name, page in PAGES.items():
            sets[name] = re.findall(r'--vs-1: (#\w+); --vs-2: (#\w+); --vs-3: (#\w+);', text(page))[:2]
        for name, got in sets.items():
            self.assertEqual(got, sets['home'][:1] if name == 'welcome' else sets['home'], name)   # 开机页只有深色
        for ink, glass in zip(sets['home'], ('#4a5878', '#bcc6d0')):
            for c in ink:
                self.assertGreaterEqual(ratio(c, glass), 4.5, (c, glass))
        self.assertIn('#kmCounts:not(.km-red) { color: var(--vs-ok); }', text(PAGES['monitor']))

    def test_weather_icons_stand_out_in_light(self):
        """浅色：云雨雪的颜色原来按纯白卡片调，落在玻璃上几乎看不见。主页文档和小智那一层用同一组颜色。"""
        home, layer = text(HOME / 'vista.css'), text(OVERLAY)

        def lum(h: str) -> float:
            v = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            r, g, b = [x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4 for x in v]
            return .2126 * r + .7152 * g + .0722 * b

        for name, n in (('cloud', 3), ('cloud-back', 2), ('cloud-dark', 2), ('rain', 2), ('sun', 3), ('ray', 2), ('moon', 2)):
            a = re.findall(rf'html\[data-home-theme="vista"\]\[data-theme="light"\] #wg-{name} stop:nth-child\(\d\) \{{ stop-color: (#\w{{6}}); \}}', home)
            b = re.findall(rf'html\[data-vista\]\.ts-light #vg-{name} stop:nth-child\(\d\)\{{stop-color:(#\w{{6}})\}}', layer)
            self.assertEqual(len(a), n, name)
            self.assertEqual(a, b, f'{name}：两处要一起改')
            self.assertGreater((lum('#dde4ea') + .05) / (min(map(lum, a)) + .05), 2, name)
        self.assertNotRegex(layer, r'html\[data-vista\][^{}\n]*\.wx-d div\.on\{[^}]*--vs-on', '问的那一天只用淡底色：图标的颜色是共用的，反色那格会看不清')

    def test_market_opens_on_the_current_tone(self):
        self.assertIn("border:0;background:var(--bg);z-index:62'", text(HOME / 'index.html'), '浅色时打开行情不能先闪一下黑')

    def test_things_that_only_show_up_sometimes(self):
        """计时进行中、通话中、再点撤销、计算记录：平时看不到，也不能是半透明压在照片或别的字上；竖屏两列的字不挨着。"""
        css = text(HOME / 'vista.css')

        def one(selector_end: str, body: str):
            hit = [b for s, b in rules(css) if any(x.strip().endswith(selector_end) for x in s.split(',')) and body in b]
            self.assertTrue(hit, (selector_end, body))
            return hit[-1]

        for sel in ('.tr-btn', '.tr-btn.stop:not(.sure)', '.tp-live'):
            one(sel, 'background: var(--card)')
        gap = int(re.search(r'gap: 0 (\d+)px', one('.tr-info', 'gap:')).group(1))
        self.assertGreaterEqual(gap, 32)
        one('.ck-punch.done.undo span', 'background: var(--vs-on); color: var(--vs-onk)')
        one('.calc-tape', '--c-tape-bg: var(--vs-solid)')
        pill = one('.ms-global-call', 'background: var(--bad); color: var(--vs-onk)')
        self.assertIn('right: auto', pill)
        left, top = (int(re.search(k + r': (\d+)px', pill).group(1)) for k in ('left', 'top'))
        col = int(re.search(r'#upNext \{ --x: (\d+)px', css).group(1))
        self.assertLess(left + 260, col)                         # 「Muse 通话中 · 1:02:05」约 220 宽，不碰右边一列
        self.assertLessEqual(top + 42, 66)                       # 在大时钟上面
        page = text(HOME / 'index.html')
        self.assertIn('#tpLive[style*="inline-flex"] ~ #tpClock, #spLive[style*="inline-flex"] ~ #tpClock { margin-left: auto; }', page)


class Store(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = text(ADMIN / 'index.html')
        m = re.search(r"const _TS_VISTA = \{\n  order: \[(.*?)\], cell: \[(\d+), (\d+)\],\n  land: \{ w: 1280, h: 800, bands: 1, cols: (\d+), dock: \[([\d, ]+)\] \},\n"
                      r"  port: \{ w: 800, h: 1280, bands: 2, cols: (\d+), dock: \[([\d, ]+)\], one: \[([\d, ]+)\] \},\n\};", cls.html)
        assert m, '_TS_VISTA 的写法变了，测试要一起改'
        cls.order = re.findall(r"'(\w+)'", m.group(1))
        cls.cell = (int(m.group(2)), int(m.group(3)))
        cls.cols = (int(m.group(4)), int(m.group(6)))
        cls.dock = {k: [int(x) for x in m.group(i).split(',')] for k, i in (('land', 5), ('port', 7), ('one', 8))}

    def test_icons_sit_where_the_screen_has_them(self):
        css = text(HOME / 'vista.css')
        land = re.search(r'#dock \{ --x: (\d+)px; --y: (\d+)px; width: (\d+)px; height: (\d+)px; padding: 0 (\d+)px;', css)
        x, y, w, h, p = map(int, land.groups())
        self.assertEqual(self.dock['land'], [x + p, y, w - 2 * p, h])
        port = re.search(r'#dock#dock \{ --x: (\d+)px; --y: (\d+)px; width: (\d+)px; height: (\d+)px; padding: (\d+)px (\d+)px;', css)
        x, y, w, h, py, px = map(int, port.groups())
        self.assertEqual(self.dock['port'], [x + px, y + py, w - 2 * px, h - 2 * py])
        y1, h1 = map(int, re.search(r'\[data-vs-dock="1"\] #dock#dock \{ --y: (\d+)px; height: (\d+)px; \}', css).groups())
        self.assertEqual(self.dock['one'], [x + px, y1 + py, w - 2 * px, h1 - 2 * py])
        self.assertEqual(sorted(self.order), sorted(s['id'] for s in themes._SHARED_DOCK_SLOTS), '每个图标都有截图')

    def test_pictures_fit_the_geometry(self):
        rows = -(-len(self.order) // self.cols[0]), -(-len(self.order) // self.cols[1])
        want = {'land': (1280, 800 + rows[0] * self.cell[1]), 'port': (800, 2 * 1280 + rows[1] * self.cell[1])}
        for o, (w, h) in want.items():
            for tone in ('dark', 'light'):
                f = ADMIN / f'theme-vista-{o}-{tone}.webp'
                self.assertEqual(webp(f)[:2], (w * 3 // 2, h * 3 // 2), f.name)
                self.assertGreater(f.stat().st_size, 40_000, f.name)

    def test_store_knows_the_theme(self):
        self.assertIn('  vista: _tsPaintVista,\n', self.html)
        self.assertRegex(self.html, r"\n  vista: \['整块屏幕是一张安静的风景照")
        self.assertIn("const rank = t => t.active ? 0 : t.badge === '新主题' ? 1 : 2;", self.html, '正在用的排第一，新主题排第二')
        self.assertIn('Wikimedia Commons', self.html, '效果图里有照片，要写出处')


if __name__ == '__main__':
    unittest.main()
