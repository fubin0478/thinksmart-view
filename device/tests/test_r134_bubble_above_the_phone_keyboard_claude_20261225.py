#!/opt/thinksmart/client/current/.venv/bin/python
"""r134（Claude，2026-12-25）：在 iPhone 模拟器（iOS 26.2 的 Safari）里把弹窗和「搜设置」真点了一遍以后补的。

- 手机的键盘盖在页面上、页面自己不变矮，弹窗原来整个压在键盘后面：现在停在键盘上面，收了键盘落回原处；
  「拍题」「学习」两页嵌在后台里，要问外面那一层；iPhone 把页面往上推的时候 innerHeight 会跟着变小，所以两个高度取大的；
- 大屏上没有手机键盘，算出来总是 0，位置和原来一样；
- 拼音没选好字时按回车，不许把半截字母发出去（给大屏递的锦囊、拍题的说明、天气里加城市、NAS 的账号）；
- 「×」点过以后，手机上不留着底色。
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / 'system' / 'bin'), '/usr/local/bin']

from test_r131_bubbles_search_claude_20261224 import PAGES, bubble_js, run_js, text  # noqa: E402
from test_r132_bubbles_search_deep_audit_antigravity_20261225 import RICH_DOM  # noqa: E402

VIEW = r"""
const view = (ih, ch, vh, vt, scale = 1) => {          // 一个窗口：innerHeight、clientHeight、看得见的高度、往上推了多少
  const on = [], v = { height: vh, offsetTop: vt, scale, on, addEventListener(n, f) { if (!on.some(x => x[0] === n && x[1] === f)) on.push([n, f]); },
    removeEventListener(n, f) { const i = on.findIndex(x => x[0] === n && x[1] === f); if (i >= 0) on.splice(i, 1); },
    fire(n) { for (const x of on.slice()) if (x[0] === n) x[1]({ type: n, currentTarget: v }); } };
  return { innerHeight: ih, visualViewport: v, document: { documentElement: { clientHeight: ch } } };
};
const kb = () => body.kids[0].style['--tsb-kb'];
tsBubble('先有一条'); body.kids[0].style.setProperty = (k, x) => { body.kids[0].style[k] = x; }; tsBubble.hide(); tick(9999);
const see = (...a) => { Object.assign(window, view(...a)); tsBubble('已保存'); const x = kb(); tsBubble.hide(); tick(9999); return x; };
"""


class AboveTheKeyboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = RICH_DOM + bubble_js(text(PAGES['主页'])) + VIEW

    def test_the_heights_an_iphone_really_reports(self):
        out = run_js(self, self.js + """
            globalThis.out = { shut: see(714, 714, 714, 0), open: see(714, 714, 376, 0), dragged: see(714, 714, 376, 90), pushedUp: see(376, 714, 376, 338), half: see(601, 714, 376, 113), more: see(461, 714, 376, 253),
              android: see(770, 714, 470, 0), pinched: see(714, 714, 440, 60, 1.6), screen: see(800, 800, 800, 0) };""")
        self.assertEqual(out, {'shut': '0px', 'open': '350px', 'dragged': '260px', 'pushedUp': '0px', 'half': '237px', 'more': '97px', 'android': '312px', 'pinched': '0px', 'screen': '0px'},
                         '弹窗的底边要正好在看得见的那一截上面 12 点')

    def test_it_follows_the_keyboard_and_lets_go(self):
        out = run_js(self, self.js + """
            const r = globalThis.out = {}; Object.assign(window, view(714, 714, 714, 0)); const v = window.visualViewport;
            tsBubble('没有保存成，请再试一次'); r.before = kb(); r.heard = v.on.length;
            v.height = 376; v.fire('resize'); r.opened = kb(); tsBubble('又一条'); r.once = v.on.length;
            v.height = 714; v.fire('resize'); r.closed = kb();
            tick(60000); r.gone = show().length; v.fire('resize'); v.fire('scroll'); r.left = v.on.length;""")
        self.assertEqual(out, {'before': '0px', 'heard': 2, 'opened': '350px', 'once': 2, 'closed': '0px', 'gone': 0, 'left': 0})

    def test_a_page_inside_the_admin_asks_the_outer_window(self):
        out = run_js(self, self.js + """
            const r = globalThis.out = {}; Object.assign(window, view(588, 588, 588, 0)); window.frameElement = {}; window.parent = view(601, 714, 376, 113); const v = window.parent.visualViewport;
            tsBubble('已投送到大屏'); r.kb = kb(); r.own = window.visualViewport.on.length; r.outer = v.on.length;
            window.closed = true; window.frameElement = null; v.fire('resize'); v.fire('scroll'); r.left = v.on.length;      // 后台把这一页关掉了：不许一直挂在外面那一层上""")
        self.assertEqual(out, {'kb': '237px', 'own': 0, 'outer': 2, 'left': 0})

    def test_without_a_visual_viewport_nothing_happens(self):
        out = run_js(self, self.js + "globalThis.out = {}; tsBubble('已保存'); out.kb = kb() || ''; out.shown = show().length;")
        self.assertEqual(out, {'kb': '', 'shown': 1})

    def test_the_place_is_the_higher_of_the_two(self):
        for name, path in PAGES.items():
            css = text(path)
            i = css.find('bottom: max(var(--tsb-bottom, 132px), var(--tsb-kb, 0px));')
            self.assertGreater(i, 0, name)
            self.assertGreater(css.find('html.tskb-open .tsb { bottom:'), i, name + '：大屏自己的键盘那一条要写在后面才算数')


class ThePhonePages(unittest.TestCase):
    def test_enter_while_choosing_a_word_sends_nothing(self):
        # iPhone 上选字时的回车 isComposing 是真的；电脑 Safari 先说「选好了」再来这一下回车，isComposing 已经是假的，只有 keyCode 还是 229，两样都要看
        admin, photo = text(PAGES['后台']), text(PAGES['手机拍题'])
        for page, start in ((photo, 'id="inpNote"'), (photo, 'id="inpNudge"'), (admin, "$('qwAddCityInp').addEventListener('keydown'"), (admin, "$('cfgFind').addEventListener('keydown'"),
                            (admin, "$('wkCustomInp').addEventListener('keydown'"), (admin, "$('mkSearch').onkeydown"), (admin, 'const miss = nasForm(k).miss')):
            i = page.index(start)
            near = page[max(0, i - 240):i] if start.startswith('const miss') else page[i:i + 260]
            self.assertIn('isComposing', near, start)
            self.assertRegex(near, r'keyCode\s*[!=]==\s*229', start)

    def test_the_clear_button_keeps_no_shade_on_a_phone(self):
        css = text(PAGES['后台'])
        self.assertIn('@media (hover: hover) { .cfg-find-clr:hover {', css)
        self.assertEqual(css.count('.cfg-find-clr:hover'), 1)


if __name__ == '__main__':
    unittest.main()
