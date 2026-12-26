#!/opt/thinksmart/client/current/.venv/bin/python
"""r118 (Claude, 2026-12-24): 窗景竖屏的底栏改成一排，屏保样式改成两行。

- 底栏：任何时候都是一排；竖屏 9 个以内平分，再多就左右滑，哪边还有就在哪边淡出，30 秒没人动自己回到开头；
  大屏（vista.js / vista.css）和主题商店的预览（admin 里的 _TS_VISTA）用同一套数字；
- 五天预报：天气概况只有 3 天，后两天从 7 天预报里补，概况更新以后不能掉回 3 天，取不到也不能一直催；
- 竖屏底图重新裁过：横竖屏的照片和玻璃都在，换了版本号，大屏不会拿旧的；
- 屏保样式：看得见几个都是两行（所有主题、横竖屏一样），以后再加样式也不会把名字挤在一起。

JS 引擎：有 node 用 node，Mac 用系统自带的 jsc，设备上用系统 python3 的 JavaScriptCore；都没有就跳过那几条。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parents[1]
IS_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()


def share(name: str) -> Path:
    return DEV / name / 'web' if IS_REPO else Path(f'/usr/local/share/thinksmart-{name}')


HOME, ADMIN = share('home'), share('admin')
OVERLAY = share('monitor') / 'home_overlay.js'
V2 = DEV / 'xiaozhi-client/web/v2' if IS_REPO else Path('/opt/thinksmart/client/current/web/v2')
JSC_MAC = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc'
GI_EVAL = """
import sys
try:
    import gi
    for v in ('4.1', '4.0', '6.0'):
        try:
            gi.require_version('JavaScriptCore', v)
            break
        except ValueError:
            pass
    from gi.repository import JavaScriptCore
except Exception:
    print('NOENGINE')
    sys.exit(0)
ctx = JavaScriptCore.Context()
ctx.evaluate(open(sys.argv[1], encoding='utf-8').read(), -1)
exc = ctx.get_exception()
if exc:
    print('JSERROR ' + exc.report())
    sys.exit(0)
print(ctx.evaluate('JSON.stringify(globalThis.out)', -1).to_string())
"""


def text(p: Path) -> str:
    return p.read_text(encoding='utf-8')


def run_js(case: unittest.TestCase, src: str):
    """跑一段页面里的代码，结果放在 globalThis.out。"""
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / 't.js'
        node, jsc = shutil.which('node'), shutil.which('jsc') or (JSC_MAC if Path(JSC_MAC).is_file() else '')
        f.write_text(src + ('\n;console.log(JSON.stringify(globalThis.out));\n' if node else '\n;print(JSON.stringify(globalThis.out));\n' if jsc else ''), 'utf-8')
        cmd = [node, str(f)] if node else [jsc, str(f)] if jsc else ['/usr/bin/python3', '-c', GI_EVAL, str(f)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    out = r.stdout.strip()
    if out == 'NOENGINE':
        case.skipTest('没有 JS 引擎')
    case.assertEqual(r.returncode, 0, (r.stderr or out)[-800:])
    case.assertFalse(out.startswith('JSERROR'), out[:800])
    return json.loads(out.splitlines()[-1])


def fn(src: str, name: str, pad: str = '') -> str:
    """源码里的一个函数（pad 是它在文件里的缩进）。"""
    m = re.search(rf'^{pad}function {re.escape(name)}\(.*?^{pad}\}}$', src, re.S | re.M)
    assert m, name
    return m.group(0)


class OneRowDock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js, cls.css, cls.admin = text(HOME / 'vista.js'), text(HOME / 'vista.css'), text(ADMIN / 'index.html')

    def test_the_dock_is_never_more_than_one_row(self):
        self.assertNotIn('data-vs-dock="1"', self.css)
        self.assertNotIn('data-vs-dock="2"', self.css)
        base = re.search(r'#dock#dock \{ display: grid; ([^}]*)\}', self.css).group(1)
        self.assertIn('grid-template-columns: repeat(var(--vs-cols, 10), minmax(0, 1fr));', base)
        slide = re.search(r'\[data-vs-dock="slide"\] #dock#dock \{([^}]*)\}', self.css).group(1)
        for want in ('grid-auto-flow: column;', 'overflow-x: auto;', 'overflow-y: hidden;'):
            self.assertIn(want, slide)

    def test_screen_and_theme_store_use_the_same_numbers(self):
        fit, step = map(int, re.search(r'fit: (\d+), step: (\d+) \},\n\};', self.admin).groups())
        self.assertEqual(int(re.search(r'const FIT = (\d+);', self.js).group(1)), fit)
        slide = re.search(r'\[data-vs-dock="slide"\] #dock#dock \{([^}]*)\}', self.css).group(1)
        self.assertEqual(int(re.search(r'grid-auto-columns: (\d+)px', slide).group(1)), step)
        dock = re.search(r'#dock#dock \{ --x: (\d+)px; --y: (\d+)px; width: (\d+)px; height: (\d+)px;', self.css).groups()
        glass = re.search(r'#tsVista \.vs-dockbg \{ --x: (\d+)px; --y: (\d+)px;[^}]*width: (\d+)px; height: (\d+)px;', self.css).groups()
        self.assertEqual(dock, glass, '滑动时底栏的玻璃单独一层，位置和底栏一样')
        w = int(dock[2])
        fade = re.search(r'\[data-vs-more="lr"\] #dock#dock \{ -webkit-mask-image: linear-gradient\(90deg, rgba\(0, 0, 0, \.16\) 0, #000 (\d+)px, #000 (\d+)px, rgba\(0, 0, 0, \.16\) (\d+)px\)', self.css)
        a, b, c = map(int, fade.groups())
        self.assertEqual((w - b, c), (a, w), '两边淡出一样宽')
        strip = re.search(r'\.ts-vs-dock\.l\.r \{ -webkit-mask-image: linear-gradient\(90deg, rgba\(0,0,0,\.16\), #000 ([\d.]+)%, #000 ([\d.]+)%, rgba\(0,0,0,\.16\)\)', self.admin)
        self.assertAlmostEqual(float(strip.group(1)), a * 100 / w, delta=.1)
        self.assertAlmostEqual(float(strip.group(2)), b * 100 / w, delta=.1)
        self.assertGreater((w - 20) % step, 20, '边上要露出半个按钮，看得出后面还有')

    def test_when_it_slides_and_where_it_fades(self):
        """真的跑 dockFit / dockEdge / dockMoved：几个按钮、滑到哪、标成什么样。"""
        body = '\n'.join(fn(self.js, n, '  ') for n in ('dockFit', 'dockEdge', 'dockMoved'))
        out = run_js(self, """
let n = 8, port = true, later = [], on = true;
const FIT = 9, de = { dataset: {} }, vars = {};
const d = { scrollLeft: 0, clientWidth: 744, get scrollWidth() { return Math.max(744, de.dataset.vsDock === 'slide' ? 20 + 85 * n : 744); },
  querySelectorAll: () => ({ length: n }), style: { setProperty: (k, v) => { vars[k] = v; } }, scrollTo: o => { d.scrollLeft = o.left; } };
const $ = () => d, tall = () => port;
globalThis.setTimeout = (f, ms) => { later.push([f, ms]); return later.length; }; globalThis.clearTimeout = i => { if (i) later[i - 1] = null; };
let backT = 0;
""" + body + """
const now = () => [de.dataset.vsDock, de.dataset.vsMore || '', vars['--vs-cols'], d.scrollLeft].join('|'), log = {};
for (n of [1, 6, 9, 10, 11]) { dockFit(); log[n] = now(); }
d.scrollLeft = 100; dockMoved(); log.mid = now();
d.scrollLeft = 211; dockMoved(); log.end = now();
log.waits = later.filter(Boolean).map(x => x[1]);
later.filter(Boolean)[0][0](); dockEdge(); log.back = now();
d.scrollLeft = 150; port = false; dockFit(); log.land = now();
port = true; dockFit(); d.scrollLeft = 80; n = 9; dockFit(); log.less = now();
globalThis.out = log;
""")
        self.assertEqual(out, {
            '1': 'fit||1|0', '6': 'fit||6|0', '9': 'fit||9|0', '10': 'slide|r|10|0', '11': 'slide|r|11|0',
            'mid': 'slide|lr|11|100', 'end': 'slide|l|11|211', 'waits': [30000], 'back': 'slide|r|11|0',
            'land': 'fit||11|0', 'less': 'fit||9|0'})

    def test_store_preview_shows_the_button_being_moved(self):
        paint = fn(self.admin, '_tsPaintVista')
        self.assertNotIn('bands', paint)
        self.assertIn("scr.firstElementChild.className = `ts-vs-dock${at > 2 ? ' l' : ''}${at < far - 2 ? ' r' : ''}`;", paint)
        self.assertIn('底栏一直是一排', self.admin)
        self.assertNotIn('.ts-strip.port.two', self.admin)


class FiveDays(unittest.TestCase):
    def test_forecast_stays_five_days(self):
        js = text(HOME / 'vista.js')
        body = re.search(r'^  let far = null, farTry = null;$', js, re.M).group(0) + '\n' + fn(js, 'days', '  ')
        out = run_js(self, """
let clock = 1000, city = '北京', calls = [], fail = true, on = true, painted = 0, weatherGeneration = 0;
const monoNow = () => clock * 1000, elapsedSince = t => (!t ? 0 : clock - t / 1000), homeCityName = () => city, weatherCityMap = new Map(), update = () => { painted++; };
const iso = i => `2026-12-${24 + i}`, mk = (from, k) => ({ daily: Array.from({ length: k }, (_, i) => ({ date: iso(from + i), icon: '100', max: 5, min: -5 })) });
const wxDays = w => w.daily, esc = x => String(x), fmtDayLabel = d => d, wxLine = () => '';
const fetchCityDetail = (c, f) => { calls.push([c, clock]); return { then: g => { if (!fail) g(); return { catch: () => {} }; } }; };
""" + body + """
const base = mk(0, 3), dates = html => (html.match(/<small>[^<]*/g) || []).map(x => x.slice(-2)).join(' '), log = {};
log.first = dates(days(base));                      // 什么都没有：先放 3 天，去取一次
clock += 60; days(base); log.once = calls.length;   // 没取到，15 分钟内不再催
clock += 900; days(base); log.again = calls.length;
weatherCityMap.set('北京', { data: mk(0, 7), at: clock * 1000 });
log.full = dates(days(base));
weatherCityMap.clear();                             // 概况更新，主页把 7 天那份丢掉
log.kept = dates(days(base)); log.quiet = calls.length;
clock += 10801; days(base); log.fresh = calls.length;
log.next = dates(days(mk(1, 2)));                   // 过了零点，概况只剩两天
weatherGeneration++; log.moved = dates(days(base)); log.afterMove = calls.length;
city = '上海'; log.other = dates(days(base)); log.asked = calls.at(-1)[0];
globalThis.out = log;
""")
        self.assertEqual(out, {'first': '24 25 26', 'once': 1, 'again': 2, 'full': '24 25 26 27 28', 'kept': '24 25 26 27 28', 'quiet': 2,
                               'fresh': 3, 'next': '25 26 27 28 29', 'moved': '24 25 26', 'afterMove': 4, 'other': '24 25 26', 'asked': '上海'})


class Photos(unittest.TestCase):
    def test_new_portrait_pictures_have_a_new_address(self):
        """大屏把照片存一年，换了图就要换版本号：三个地方写的是同一个。"""
        ver = re.search(r"const VER = '(\w+)';", text(HOME / 'vista.js')).group(1)
        self.assertNotIn(ver, ('1224', '1224a'), '重裁以前用的版本号')
        for f in (HOME / 'vista.css', OVERLAY):
            used = set(re.findall(r'/vista/[\w-]+\.webp\?v=(\w+)', text(f)))
            self.assertEqual(used, {ver}, f.name)
        shot = re.search(r"const _TS_SHOT_VER = '(\w+)';", text(ADMIN / 'index.html')).group(1)
        self.assertNotEqual(shot, '1224', '效果图也换过')


class SaverStyles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html, cls.css, cls.js = (text(V2 / n) for n in ('index.html', 'app.css', 'app.js'))

    def test_two_rows_for_any_number_of_styles(self):
        out = run_js(self, """
let box, log = {};
const $ = () => box;
""" + fn(self.js, 'svStyleGrid') + """
for (let n = 3; n <= 12; n++) {
  const v = {}; box = { children: [...Array(n + 1)].map((_, i) => ({ hidden: i === 1 })), style: { setProperty: (k, x) => { v[k] = x; } } };
  svStyleGrid(); log[n] = [Math.ceil(n / v['--np']), Math.ceil(n / v['--nl']), v['--np']];
}
globalThis.out = log;
""")
        for n, (port, land, cols) in ((int(k), v) for k, v in out.items()):
            self.assertEqual(land, 2, n)
            self.assertEqual(port, 2 if n <= 8 else 3, n)
            self.assertLessEqual(cols, 4, '竖屏一行最多 4 个，再多名字就挤在一起')

    def test_every_theme_gets_the_same_two_rows(self):
        self.assertRegex(self.css, r'#svStyleSeg \{ grid-template-columns: repeat\(var\(--nl, 3\), minmax\(0, 1fr\)\); \}')
        self.assertRegex(self.css, r'html\.ts-portrait #svStyleSeg \{ grid-template-columns: repeat\(var\(--np, 3\), minmax\(0, 1fr\)\); \}')
        for src in (self.css, self.js, text(OVERLAY)):
            self.assertNotIn('with-market', src)
            self.assertNotIn('sv-style-ctl', src)
        self.assertNotIn('#svStyleSeg {', text(OVERLAY), '主题只换颜色，不改排法')
        self.assertEqual(self.js.count('svStyleGrid();'), 2, '打开时排一次，开关插件以后再排一次')
        row = re.search(r'<div class="rw col" id="svStyleRow">.*?</div>\s*</div>', self.html, re.S).group(0)
        self.assertLess(row.index('id="svPreviewBtn"'), row.index('id="svStyleSeg"'), '「预览」和标题一行，样式占满下面')
        self.assertGreaterEqual(row.count('data-sv-style='), 6)


if __name__ == '__main__':
    unittest.main()
