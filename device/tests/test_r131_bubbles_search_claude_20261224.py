#!/opt/thinksmart/client/current/.venv/bin/python
"""r131 (Claude, 2026-12-24): 统一的消息弹窗、后台「搜设置」、睡眠夜间页、黑屏时重启网页壳。

- 消息弹窗：七个页面用同一段代码（一字不差），按文字认出成了、没成、说明；没成的那条路上写 'error'，绝不会打勾；
  同一件事只留一条，最多三条，「正在……」原地变成结果；
- 搜设置：找的是页面上写着的字；真正那一项排在前面，只是同一页的不跟着出来；只带过去，不替人改；
- 睡眠夜间页：r25 把类名加在 body 上，正好撞上 .tp-night { display: none }，夜里整页是黑的；类名改成 night-on，
  以后加在 body 上的类名也不许和「藏起来」的元素重名；
- 夜里更新会在黑屏时重启网页壳，两秒后网页进程就被暂停，主页开到一半：启动时先要 45 秒。

JS 引擎：有 node 用 node，Mac 用系统自带的 jsc，设备上用系统 python3 的 JavaScriptCore；都没有就跳过那几条。
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parents[1]
IS_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()


def share(name: str) -> Path:
    return DEV / name / 'web' if IS_REPO else Path(f'/usr/local/share/thinksmart-{name}')


V2 = DEV / 'xiaozhi-client/web/v2' if IS_REPO else Path('/opt/thinksmart/client/current/web/v2')
BIN = DEV / 'kiosk' if IS_REPO else Path('/usr/local/bin')
PAGES = {
    '主页': share('home') / 'index.html', '外壳': V2 / 'index.html', '音乐': share('qqmusic') / 'index.html', '讲题': share('tutor') / 'index.html',
    '手机拍题': share('tutor') / 'mobile.html', '家长页': share('study') / 'parent.html', '后台': share('admin') / 'index.html',
}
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


def block(src: str) -> str:
    m = re.findall(r'<!-- tsBubble 开始.*?<!-- tsBubble 结束 -->', src, re.S)
    assert len(m) == 1, len(m)
    return m[0]


def bubble_js(src: str) -> str:
    return re.search(r'<script>(.*?)</script>', block(src), re.S).group(1)


# 只有弹窗用得到的几样 DOM，加一只能拨的钟
FAKE_DOM = r"""
let T = 0; const timers = [];
const setTimeout = (f, ms = 0, ...a) => { const t = { at: T + ms, f, a }; timers.push(t); return t; };
const clearTimeout = t => { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); };
const performance = { now: () => T };
const tick = ms => { const end = T + ms; for (;;) { const t = timers.filter(x => x.at <= end).sort((a, b) => a.at - b.at)[0]; if (!t) break; clearTimeout(t); T = Math.max(T, t.at); t.f(...t.a); } T = end; };
const mk = tag => {
  const cls = new Set();
  const el = { tag, kids: [], dataset: {}, style: {}, on: {}, up: null, textContent: '',
    set className(v) { cls.clear(); String(v).split(' ').forEach(c => c && cls.add(c)); }, classList: { add: c => cls.add(c), remove: c => cls.delete(c), contains: c => cls.has(c) },
    get isConnected() { return el === body || !!el.up && el.up.isConnected; }, get parentElement() { return el.up; }, get offsetHeight() { return tag === 'body' ? 800 : el.kids.length * 64 || 54; }, get offsetTop() { return el.up ? el.up.kids.indexOf(el) * 64 : 0; },
    set innerHTML(v) { el.kids = []; el.html = v; if (/<span><\/span>$/.test(v)) el.append(mk('span')); }, get lastChild() { return el.kids[el.kids.length - 1]; },
    append(c) { c.up = el; el.kids.push(c); }, appendChild(c) { el.append(c); return c; }, remove() { if (el.up) { el.up.kids.splice(el.up.kids.indexOf(el), 1); el.up = null; } },
    addEventListener(n, f) { (el.on[n] = el.on[n] || []).push(f); }, setAttribute(k, v) { el[k] = v; }, querySelector: () => null };
  return el;
};
const body = mk('body');
const document = { body, createElement: mk, querySelector: () => null };
const show = () => { const h = body.kids[0]; return h ? h.kids.filter(b => b.classList.contains('on')).map(b => b.dataset.kind + ':' + b.kids.map(k => k.textContent).join('|')) : []; };
"""


class OneBubbleForAllPages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = {k: text(p) for k, p in PAGES.items()}
        cls.js = bubble_js(cls.src['主页'])

    def test_every_page_carries_the_same_block(self):
        first = block(self.src['主页'])
        for name, src in self.src.items():
            self.assertEqual(block(src), first, f'{name}：弹窗这一段要和别的页面一字不差：改主页那一段，再跑 tools/sync_bubble.py')

    def test_older_phones_can_read_it(self):
        """(?<!…) 和 (?<=…) 要 iOS 16.4 才认，写了整段脚本都不跑。"""
        self.assertNotRegex(self.js, r'\(\?<[!=]')
        for name in ('后台', '手机拍题', '家长页'):
            code = '\n'.join(re.findall(r'<script>(.*?)</script>', self.src[name], re.S))
            self.assertNotRegex(code, r'\(\?<[!=]', name)

    def test_the_old_bubbles_are_gone(self):
        for name, src in self.src.items():
            rest = src.replace(block(src), '')
            self.assertNotRegex(rest, r'id="toast"|class="toast"|\.toast\s*[{,.]|#toast\b|--toast-bg', name)
        self.assertNotRegex(text(V2 / 'app.css') + text(V2 / 'app.js'), r'id="toast"|\.toast\s*[{,.]|#toast\b')

    def test_every_page_says_its_messages_with_it(self):
        want = {'主页': "tsBubble(msg, typeof opt === 'number' ? { ms: opt } : { kind: opt })", '讲题': 'tsBubble(msg, { kind })', '手机拍题': 'tsBubble(msg, { kind })', '家长页': 'tsBubble(msg, { kind })',
                '后台': 'tsBubble(msg, fn ? { act, fn, ms } : { kind: act, ms })'}
        for name, call in want.items():
            self.assertEqual(self.src[name].count(call), 1, name)
        self.assertIn('function toast(text, kind) { tsBubble(text, { kind }); }', text(V2 / 'app.js'))
        self.assertRegex(self.src['音乐'], r'function favHud\(txt, on = true, ms = 1800, heart = true\) \{[^}]*tsBubble\(')

    def test_what_kind_a_message_is(self):
        table = {
            'ok': ['已保存', '已删除「甲」', '✅ 已同步 12 张照片', '答对了！', '🎉 今天的任务都完成了', '学习陪伴已开启', '保存成功', '连接正常', '城市加好了'],
            'bad': ['没能保存，请再试一次', '保存失败', '连不上大屏', '⚠️ 摄像头没有回应', '读取超时', '密码不正确', '没有权限', '歌曲没放出来，稍后再试', '网络断开了', '网络异常，请确认手机已开启 VPN 连接'],
            'busy': ['正在保存…', '正在连接 NAS，请稍等…'],
            'info': ['请先选一个城市', '先打开镜头盖', '最多选 12 张', '音量 45%', '「讲题」插件已关闭', '至少留一个按钮', '再点一次就删除'],
        }
        out = run_js(self, FAKE_DOM + self.js + f'\nconst t = {json.dumps(table, ensure_ascii=False)}; globalThis.out = Object.fromEntries(Object.entries(t).map(([k, l]) => [k, l.map(x => [x, tsBubble.kindOf(x)])]));')
        for kind, rows in out.items():
            for say, got in rows:
                self.assertEqual(got, kind, say)

    def test_a_failed_path_never_gets_a_tick(self):
        out = run_js(self, FAKE_DOM + self.js + """
            for (const t of ['已停止同步', '好了', '服务器返回 502', '请先登录']) tsBubble(t, { kind: 'error' });
            globalThis.out = show();""")
        self.assertEqual(out, ['bad:好了', 'bad:服务器返回 502', 'info:请先登录'])      # 最多三条，最早的那条先走

    def test_one_matter_one_bubble(self):
        out = run_js(self, FAKE_DOM + self.js + """
            const r = globalThis.out = {};
            tsBubble('音量 30%'); tsBubble('音量 45%'); r.number = show();
            tsBubble('学习陪伴已开启'); tsBubble('学习陪伴已关闭'); r.toggle = show();
            tick(9999); r.gone = show();
            tsBubble('正在保存…'); const el = body.kids[0].kids[0]; tick(1000); tsBubble('已保存'); r.result = show(); r.same = body.kids[0].kids[0] === el;
            tick(2300); r.still = show(); tick(400); r.after = show();""")
        self.assertEqual(out['number'], ['info:音量 45%'])
        self.assertEqual(out['toggle'], ['info:音量 45%', 'ok:学习陪伴已关闭'])
        self.assertEqual([out['gone'], out['after']], [[], []])
        self.assertEqual([out['result'], out['same'], out['still']], [['ok:已保存'], True, ['ok:已保存']])

    def test_a_button_waits_longer_and_works_once(self):
        out = run_js(self, FAKE_DOM + self.js + """
            const r = globalThis.out = { hit: 0 };
            tsBubble('已删除', { act: '撤销', fn: () => r.hit++ }); r.say = show();
            tick(7000); r.late = show().length; body.kids[0].kids[0].kids[1].onclick(); tick(200); r.left = show().length;
            tsBubble(''); tsBubble(null); r.empty = show().length;
            r.stay = ['已保存', '没有保存成', '正在连接…', '一'.repeat(40), '一'.repeat(200)].map(x => tsBubble.stay(x, tsBubble.kindOf(x)));""")
        self.assertEqual(out, {'hit': 1, 'say': ['ok:已删除|撤销'], 'late': 1, 'left': 0, 'empty': 0, 'stay': [2400, 4500, 5000, 7500, 9000]})

    def test_admin_messages_with_a_kind_have_no_button(self):
        """以前第二个参数总当成按钮上的字：保存唤醒词后，提示后面多出一个写着「ok」的按钮。"""
        m = re.search(r'^function toast\(msg, act, fn, ms\).*?^\}$', self.src['后台'], re.S | re.M)
        out = run_js(self, """
            const got = []; const tsBubble = (t, o) => got.push([t, o.act || '', o.kind || '', typeof o.fn]);
            const innerHeight = 800, document = { querySelectorAll: () => [], documentElement: { style: { setProperty() {} } } };
            """ + m.group(0) + """
            toast('已保存', 'ok'); toast('没能保存', 'error'); toast('已删除', '撤销', () => 1); globalThis.out = got;""")
        self.assertEqual(out, [['已保存', '', 'ok', 'undefined'], ['没能保存', '', 'error', 'undefined'], ['已删除', '撤销', '', 'function']])


class NightPageIsVisible(unittest.TestCase):
    def test_no_class_on_body_hides_the_page(self):
        """加在 body 上的类名，不能和页面里某个「平时藏着」的元素重名。"""
        for name, p in PAGES.items():
            src = text(p) + (text(V2 / 'app.css') + text(V2 / 'app.js') if name == '外壳' else '')
            css = '\n'.join(re.findall(r'<style[^>]*>(.*?)</style>', src, re.S)) + (text(V2 / 'app.css') if name == '外壳' else '')
            css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
            names = set(re.findall(r"document\.body\.classList\.(?:add|toggle)\('([\w-]+)'", src))
            for sel, rule in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
                for one in sel.split(','):
                    hit = re.fullmatch(r'\s*(?:body)?\.([\w-]+)\s*', one)
                    if hit and hit.group(1) in names:
                        self.assertNotRegex(rule, r'display:\s*none|visibility:\s*hidden', f'{name}：.{hit.group(1)} 会把整页藏掉')

    def test_the_sleep_page_uses_its_own_name(self):
        src = text(PAGES['主页'])
        self.assertIn("document.body.classList.toggle('night-on'", src)
        self.assertNotRegex(src, r"body\.classList\.\w+\('tp-night'")
        self.assertRegex(src, r'body\.night-on \.tsb \{')


class FindASetting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = text(PAGES['后台'])
        cls.words = re.search(r'^const FIND_WORDS = \{.*?^\};$', cls.src, re.S | re.M).group(0)
        cls.norm = '\n'.join(re.search(rf'^const {n} = .*$', cls.src, re.M).group(0) for n in ('findNorm', 'findWords', 'FIND_ASK', 'FIND_EDGE'))
        cls.funcs = '\n'.join(re.search(rf'^function {n}\(.*?^\}}$', cls.src, re.S | re.M).group(0) for n in ('findSteps', 'findCovers', 'findRun', 'findClose'))

    def ask(self, *qs):
        items = [  # 名字、所在的位置、去哪里、说明、别的叫法、底分
            ['说话的声音', '设置', 'cfg-tts', '', '', 60], ['音量', '说话的声音 · 用哪种声音', 'cfg-tts', '', '', 25], ['音色', '说话的声音 · 用哪种声音', 'cfg-tts', '', '', 25],
            ['唤醒与对话', '设置', 'cfg-wake', '', '', 60], ['唤醒灵敏度', '唤醒与对话 · 唤醒词', 'cfg-wake', '', '误唤醒 叫不醒', 25],
            ['屏幕与声音', '设置', 'cfg-screen', '', '', 60], ['亮度', '屏幕与声音 · 屏幕', 'cfg-screen', '', '太亮 太暗', 25], ['音量', '屏幕与声音 · 声音', 'cfg-screen', '', '太吵', 25], ['闹钟音量', '屏幕与声音 · 声音', 'cfg-screen', '', '', 25],
            ['账号与外网', '设置', 'cfg-account', '', '', 60], ['账号和密码', '账号与外网', 'cfg-account', '', '', 55], ['新密码', '账号与外网 · 账号和密码', 'cfg-account', '', '', 25],
            ['重启与备份', '设置', 'cfg-maintain', '', '', 60], ['存储空间', '重启与备份', 'cfg-maintain', '', '磁盘', 55], ['重启大屏', '重启与备份 · 运行情况', 'cfg-maintain', '', '死机', 25],
            ['密码', '相框 · NAS 同步 · 放 NAS 里的照片', 'photos', '', '', 0], ['NAS音乐', '本地歌曲 · NAS、飞牛', 'songs', '', '', 30], ['Wi-Fi', '在大屏上改：设置 → 网络', '', '', '', 45],
        ]
        out = run_js(self, '\n'.join([self.words, self.norm, self.funcs, f'const ITEMS = {json.dumps(items, ensure_ascii=False)};', """
            function findIndex() { return ITEMS.map(([t, sub, go, s, f, base]) => ({ t, sub, go, base, page: sub === '设置' ? 1 : 0, nt: findNorm(t), ns: findNorm(s), np: findNorm(sub), nw: findNorm(sub === '设置' ? FIND_WORDS[go] : ''), nf: findNorm(f) })); }
            globalThis.out = """ + json.dumps(qs, ensure_ascii=False) + ".map(q => findRun(q).map(h => h.t + '@' + h.sub));"]))
        return dict(zip(qs, out))

    def test_the_setting_itself_comes_first(self):
        r = self.ask('音量', '密码', '误唤醒', '太暗', '死机', 'wifi', 'nas 密码', '磁盘')
        self.assertEqual(r['音量'][0], '音量@屏幕与声音 · 声音')
        self.assertEqual(r['密码'][:2], ['账号和密码@账号与外网', '新密码@账号与外网 · 账号和密码'])
        self.assertEqual([r[q][0].split('@')[0] for q in ('误唤醒', '太暗', '死机', 'wifi', 'nas 密码', '磁盘')], ['唤醒灵敏度', '亮度', '重启大屏', 'Wi-Fi', '密码', '存储空间'])

    def test_the_rest_of_the_page_does_not_come_along(self):
        r = self.ask('重启')['重启']
        self.assertEqual(r, ['重启与备份@设置', '重启大屏@重启与备份 · 运行情况'])      # 「存储空间」只是在同一页

    def test_the_way_people_ask(self):
        r = self.ask('怎么换音色', '修改密码', '屏幕亮度', '闹钟声音', '没有的东西', '  ', '「」')
        self.assertEqual([r[q][0].split('@')[0] for q in ('怎么换音色', '修改密码', '屏幕亮度', '闹钟声音')], ['音色', '账号和密码', '亮度', '闹钟音量'])
        self.assertEqual([r['没有的东西'], r['  '], r['「」']], [[], [], []])

    def test_words_and_hints_point_to_real_places(self):
        pages = {'cfg-' + i for i in re.findall(r"^  \{ id: '([\w-]+)', t: '[^']+', i: '", self.src.split('const CFG_PAGES = [')[1].split('];')[0], re.M)}
        views = set(re.findall(r"^  \{ id: '([\w-]+)', t: '", self.src.split('const VIEWS = [')[1].split('];')[0], re.M))
        self.assertEqual((len(pages), len(views)), (18, 12), '搜索不添新页')
        keys = {a or b for a, b in re.findall(r"(?:'([\w-]+)'|\b([a-z]+)): '", self.words)}
        self.assertEqual(keys - pages - views, set())
        self.assertEqual(pages - keys, set(), '每一页都要有几个常用的叫法')
        shell = text(V2 / 'index.html')
        nav = {t: s for s, t in re.findall(r'<button data-sec="(\w+)"[^>]*>.*?</i>([^<]+)</button>', shell)}
        there = re.search(r'^const FIND_SCREEN = \[.*?^\];$', self.src, re.S | re.M).group(0)
        for name, sec, mark in re.findall(r"\['([^']+)', '([^']+)', '(?:([^' ]+))", there):
            box = re.search(rf'<section class="sec[^>]*data-sec="{nav[sec]}".*?</section>', shell, re.S).group(0)
            look = {'Wi-Fi': 'Wi-Fi', '屏保样式': '屏保样式', '屏幕方向': '屏幕方向', '深色和浅色': '深浅色', '关机': '关机'}[name]
            self.assertIn(look, box, f'大屏「设置 → {sec}」里要真的有「{look}」')

    def test_every_save_bar_stays_in_view(self):
        """设置那条以前停在页面最底下，改了上面的东西看不到还没保存。"""
        bars = re.findall(r'<div class="(save-bar[^"]*)" id="(\w+)"', self.src)
        self.assertEqual({i for _, i in bars}, {'cfgSaveBar', 'museSaveBar', 'mfaSaveBar', 'pfSaveBar'})
        self.assertEqual({c for c, _ in bars}, {'save-bar dirty'})
        self.assertRegex(self.src, r'\.save-bar\.dirty \{\s*position: sticky;')

    def test_it_only_leads_there(self):
        """点结果只换页、展开、圈出来：不按按钮、不写值、不发请求。"""
        code = self.src[self.src.index('function openFind(i)'):self.src.index("$('cfgFind').addEventListener('focus'")]
        self.assertNotRegex(code, r'\bapi\(|\.value\s*=|\.checked\s*=|setCfgDirty|touchCfg|dispatchEvent')
        self.assertEqual(re.findall(r'(\w+)\.click\(\)', code), ['b'])                  # 只有相框的分页是点过去的
        self.assertIn("$('pfSubTabs').querySelector(`[data-pftab=\"${h.pane}\"]`)", code)
        side = re.search(r'<div class="cfg-side" id="cfgSide">.*?</div>\s*</div>', self.src, re.S).group(0)
        self.assertNotIn('data-save', side)
        self.assertIn("if (b.dataset.go === 'cfg') clearFind();", self.src)


class KioskStartsInTheDark(unittest.TestCase):
    def test_it_asks_for_time_before_the_page_loads(self):
        src = text(BIN / 'thinksmart-kiosk.py')
        tree = ast.parse(src)
        main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
        calls = [(n.value.func.id if isinstance(n.value.func, ast.Name) else n.value.func.attr) for n in main.body if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)]
        self.assertIn('_write_recycle_flag', calls)
        self.assertLess(calls.index('_write_recycle_flag'), calls.index('reload'))
        keep = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_write_recycle_flag']
        ns = {'os': os, 'json': json, 'time': time}
        exec(compile(ast.Module(body=keep, type_ignores=[]), 'kiosk', 'exec'), ns)
        seconds = next(k.value.value for n in main.body if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and getattr(n.value.func, 'id', '') == '_write_recycle_flag' for k in n.value.keywords if k.arg == 'seconds')
        for d in (str(BIN), str(DEV / 'system' / 'bin')):
            if d not in sys.path:
                sys.path.insert(0, d)
        spec = importlib.util.spec_from_file_location('r131_idle', BIN / 'idle-blanker.py')
        idle = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(idle)
        with tempfile.TemporaryDirectory() as td:
            flag = Path(td) / 'thinksmart-kiosk-recycle'
            now = time.time()
            self.assertTrue(ns['_write_recycle_flag'](td, 0, 0, seconds=seconds))
            self.assertTrue(idle.kiosk_recycle_active(now=now + 30, flag_path=flag), '30 秒后网页还不能被暂停')
            self.assertFalse(idle.kiosk_recycle_active(now=now + 50, flag_path=flag), '开完就照常暂停')


if __name__ == '__main__':
    unittest.main(verbosity=1)
