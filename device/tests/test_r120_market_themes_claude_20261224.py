#!/opt/thinksmart/client/current/.venv/bin/python
"""r120 (Claude, 2026-12-24): 行情页在每套桌面主题里都和旁边的页面是一套。

- 经典、画报、小伙伴三套主题共用一套页面：行情页的底色、卡片、线、字、选中颜色和主页自己的页面（天气、工具箱）一样，
  深色浅色都是。以前浅色是冷蓝白，别的页面是暖米色；
- 光谱主题有自己的一段样式，颜色取自 spectrum.css。以前没有，开着光谱时行情页还是深蓝色；
- 回主页的按钮和别的页面一样，是小房子；
- 光谱的「全部应用」有 13 个按钮（打开行情插件以后）也放得下，各行一样高；
- 浅色底栏里每个应用的图标都有自己的颜色。
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parents[1]
IS_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()
HOME = DEV / 'home' / 'web' if IS_REPO else Path('/usr/local/share/thinksmart-home')
sys.path.insert(0, str(DEV / 'system/bin' if IS_REPO else Path('/usr/local/bin')))
import thinksmart_themes as themes  # noqa: E402


def text(name: str) -> str:
    return (HOME / name).read_text(encoding='utf-8')


def values(css: str, selector: str) -> dict:
    """What the custom properties of every block of exactly this selector come to, in the order of the file."""
    found = {}
    for body in re.findall(r'(?m)^\s*' + re.escape(selector) + r'\s*\{([^}]*)\}', css):
        found.update((k, re.sub(r'\s+', ' ', v).strip()) for k, v in re.findall(r'--([\w-]+):\s*([^;]+)', body))
    return found


def rgba(value: str) -> list:
    value = value.lstrip('#')
    value = ''.join(c * 2 for c in value) if len(value) < 6 else value
    c = [int(value[i:i + 2], 16) for i in range(0, len(value), 2)]
    return c[:3] + [c[3] / 255 if len(c) > 3 else 1]


def over(top: str, base: str) -> list:
    a, b = rgba(top), rgba(base)
    return [a[i] * a[3] + b[i] * (1 - a[3]) for i in range(3)]


def contrast(a, b) -> float:
    def light(c):
        r, g, b = ((x / 255) / 12.92 if x <= 10 else ((x / 255 + .055) / 1.055) ** 2.4 for x in c[:3])
        return .2126 * r + .7152 * g + .0722 * b
    x, y = sorted((light(a), light(b)), reverse=True)
    return (x + .05) / (y + .05)


# market.html's names for the home page's colours
SAME = dict(bg='bg', card='card', edge='line', fg='t1', soft='t2', well='inset', accent='sv', fill='sv-soft', ink='sv-ink')


class MarketThemes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page, cls.home, cls.spectrum = text('market.html'), text('index.html'), text('spectrum.css')
        cls.dark = values(cls.page, ':root')
        cls.light = {**cls.dark, **values(cls.page, ':root.light')}
        cls.sp_dark = {**cls.dark, **values(cls.page, 'html.spectrum:root')}
        cls.sp_light = {**cls.light, **values(cls.page, 'html.spectrum:root'), **values(cls.page, 'html.spectrum.light:root')}

    def test_classic_gallery_and_buddy_share_the_colours_of_the_home_pages(self):
        dark = values(self.home, ':root')
        light = {**dark, **values(self.home, 'html[data-theme="light"]')}
        for name, mine, theirs in (('深色', self.dark, dark), ('浅色', self.light, light)):
            for a, b in SAME.items():
                self.assertEqual(mine[a].lower(), theirs[b].lower(), f'{name} --{a} 应和主页的 --{b} 一样')

    def test_spectrum_uses_the_colours_of_that_theme(self):
        dark = values(self.spectrum, "html[data-home-theme='spectrum']")
        light = {**dark, **values(self.spectrum, "html[data-home-theme='spectrum'][data-theme='light']")}
        names = {**SAME, 'rim': 'line', 'glass': 'sp-glass', 'back': 'sp-back', 'ribbon': 'sp-ribbon'}
        del names['card']       # cards are glass there, --card only stands in for its colour
        for name, mine, theirs in (('深色', self.sp_dark, dark), ('浅色', self.sp_light, light)):
            for a, b in names.items():
                self.assertEqual(mine[a].lower(), theirs[b].lower(), f'光谱{name} --{a} 应和 spectrum.css 的 --{b} 一样')
        block = self.page.split('/* >>> spectrum */', 1)[1].split('/* <<< spectrum */', 1)[0]
        for rule in re.sub(r'/\*.*?\*/|\{[^}]*\}', '\n', block, flags=re.S).splitlines():
            self.assertRegex(rule.strip() or 'html.spectrum', r'^html\.spectrum\b', '只在光谱开着时生效')
        self.assertNotIn('filter:', block)
        self.assertLess(self.page.index('/* <<< spectrum */'), self.page.index('/* >>> vista */'))

    def test_small_text_can_be_read_on_every_surface(self):
        for name, v in (('经典深色', self.dark), ('经典浅色', self.light), ('光谱深色', self.sp_dark), ('光谱浅色', self.sp_light)):
            grounds = {'卡片': rgba(v['card']), '选中行': rgba(v['well']), '读数框': rgba(v['pop'])}
            if 'glass' in v:    # the corners of the gradient below the glass
                del grounds['卡片']
                grounds.update((c, over(v['glass'], c)) for c in re.findall(r'#[0-9a-f]{6}\b', v['back']))
            for ground, colour in grounds.items():
                for ink in ('fg', 'soft', 'red', 'green'):
                    self.assertGreaterEqual(contrast(rgba(v[ink]), colour), 4.5, f'{name} --{ink} 在{ground}上')
            self.assertGreaterEqual(contrast(rgba(v['ink']), rgba(v['fill'])), 4.5, name + ' 选中的页签')
            for heat in ('mid', 'redheat', 'greenheat'):
                self.assertGreaterEqual(contrast(rgba(v['fg']), rgba(v[heat])), 4.5, f'{name} 热力图 --{heat}')

    def test_page_follows_the_theme_of_the_home_page(self):
        sync = self.page.split('const sync=()=>{', 1)[1].split('\n };', 1)[0]
        for name in ('vista', 'spectrum'):
            self.assertIn(name, [t['id'] for t in themes.HOME_THEMES_CATALOG])
            self.assertIn(f"{name}=homeTheme==='{name}'", sync)
        self.assertIn('want={light,vista,spectrum}', sync)
        self.assertIn("attributeFilter:['data-theme','data-home-theme']", self.page)

    def test_the_way_home_looks_like_on_the_other_pages(self):
        house = '<path d="M4 11l8-7 8 7v9H4z"/><path d="M10 20v-6h4v6"/></svg>主页'
        self.assertGreaterEqual(self.home.count(house), 5)
        self.assertRegex(self.page, r'<button id="back"[^>]*><svg[^>]*>' + re.escape(house))

    def test_spectrum_app_panel_holds_thirteen_buttons(self):
        grids = re.findall(r'(?m)^#tsSpectrum ([^{\n]*\.sp-grid[^{\n]*)\{([^}]*)\}', self.spectrum)
        rows = {sel.strip(): dict(re.findall(r'(grid-template-rows|grid-template-columns|grid-auto-rows|min-height):\s*([^;]+);', body)) for sel, body in grids}
        self.assertNotIn('%', ''.join(v for r in rows.values() for v in r.values()), '百分比加上行距会超出，WebKit 会把前几行压到一起')
        self.assertEqual(rows['.sp-grid']['min-height'], '0')
        many = '.sp-grid:has(.sp-tile:nth-child(13))'
        size = lambda sel, key: int(re.match(r'repeat\((\d+)', rows[sel][key])[1])
        self.assertEqual((size('.sp-grid', 'grid-template-columns') * size('.sp-grid', 'grid-template-rows'),
                          size(many, 'grid-template-columns') * size('.sp-grid', 'grid-template-rows')), (12, 15))
        self.assertEqual((size('.tall .sp-grid', 'grid-template-columns') * size('.tall .sp-grid', 'grid-template-rows'),
                          size('.tall ' + many, 'grid-template-columns') * size('.tall ' + many, 'grid-template-rows')), (12, 15))
        apps = [a for a in json.loads(text('apps.json'))['apps'] if a.get('group') == 'app' and not a.get('hidden')]
        self.assertLessEqual(len(apps) + 2, 15, '常用里还有天气和日历；再多就要重新排')

    def test_every_app_has_its_colour_in_the_light_dock(self):
        css = self.home + text('study_tools.css')
        for app in json.loads(text('apps.json'))['apps']:
            if app.get('group') == 'app':
                self.assertIn(f'html[data-theme="light"] .app[data-app="{app["id"]}"] .ai {{ background: ', css, app['title'])

    def test_spectrum_tabs_have_one_mark_only(self):
        """The outline of the toolbox tabs is stronger than a plain .on, so the theme has to name them."""
        self.assertIn("html[data-home-theme='spectrum'] body .tl-tabs button.tp-md[data-tl].on {", self.spectrum)


if __name__ == '__main__':
    unittest.main()
