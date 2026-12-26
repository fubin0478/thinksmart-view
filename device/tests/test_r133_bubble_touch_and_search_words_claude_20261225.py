#!/opt/thinksmart/client/current/.venv/bin/python
"""r133（Claude，2026-12-25）：消息弹窗和「搜设置」再查一遍。

弹窗
- 手指点弹窗，弹窗在抬手时就走了，WebKitGTK 过几毫秒才补来的那一组鼠标点击正好落在底下的按钮上：
  按下时 preventDefault（大屏由 tapguard.js 丢掉那一组），手机看 touchend 的；弹窗自己的按钮照常；
- 「抬起」丢了，弹窗不会一直留在屏幕上；没起名字的「正在……」只留最新一条；
- 「正在……」一直转到请求回来；响铃时弹窗让开「停止」和「再睡」。

搜设置
- 平常说法也搜得到：先按原话，再去掉问法和毛病，再去掉词头词尾的「换、看、用」；都对不上就给接近的，并且说明是接近的；
- 名字开头、结尾对上的排在夹在中间的前面（搜「行情」，「运行情况」不算数）；主题的名字和主题商店里的一样；
- 中文键盘打拼音时列表不跳；打英文（wifi、muse）时马上给结果；那一项已经收起来时圈它所在的那一块。
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from html.parser import HTMLParser
from pathlib import Path

sys.dont_write_bytecode = True
sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / 'system' / 'bin'), '/usr/local/bin']

from test_r131_bubbles_search_claude_20261224 import PAGES, V2, bubble_js, run_js, text  # noqa: E402
from test_r132_bubbles_search_deep_audit_antigravity_20261225 import RICH_DOM  # noqa: E402

# 一根手指在弹窗上碰一下：记下每一步有没有拦住浏览器补来的点击
TOUCH = r"""
const press = (el, target, id = 1, more = {}) => { let n = 0; el.fire('pointerdown', Object.assign({ pointerId: id, target, clientX: 10, clientY: 10, preventDefault() { n++; } }, more)); return n; };
const lift = (el, target, id = 1) => { let n = 0; el.fire('pointerup', { pointerId: id, target }); window.fire('pointerup', { pointerId: id }); el.fire('touchend', { target, preventDefault() { n++; } }); return n; };
const first = () => body.kids[0].kids[0];
const jobs = []; const job = () => { const j = { then(ok, no) { j.ok = ok; j.no = no; return j; } }; jobs.push(j); return j; };
"""


class TheBubble(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = RICH_DOM + bubble_js(text(PAGES['主页'])) + TOUCH

    def test_a_tap_on_it_never_reaches_the_button_below(self):
        out = run_js(self, self.js + """
            const r = globalThis.out = {};
            tsBubble('已保存'); let el = first();
            r.down = press(el, el); r.up = lift(el, el); r.left = show().length;
            r.again = [press(el, el, 2), lift(el, el, 2)];                       // 正在淡出、还看得见：再按一下也归它
            r.events = el.style.pointerEvents || '';
            tick(9999); r.hit = 0;
            tsBubble('已删除', { act: '撤销', fn: () => r.hit++ }); el = first(); const btn = el.kids[1];
            r.ownDown = press(el, btn); r.ownUp = lift(el, btn); btn.onclick(); r.after = show().length;""")
        self.assertEqual([out['down'], out['up'], out['left']], [1, 1, 0], '按下和抬起都要拦住，弹窗随手就走')
        self.assertEqual([out['again'], out['events']], [[1, 1], ''])
        self.assertEqual([out['ownDown'], out['ownUp'], out['hit'], out['after']], [0, 0, 1, 0], '自己的按钮照常按得动')

    def test_a_lost_lift_does_not_keep_it_for_ever(self):
        out = run_js(self, self.js + """
            const r = globalThis.out = {};
            tsBubble('已保存'); press(first(), first()); tick(19000); r.held = show().length; tick(5000); r.gone = show().length;
            tsBubble('已保存'); const el = first(); press(el, el, 5); press(el, el, 6, { isPrimary: false }); lift(el, el, 6); r.second = show().length;      // 第二根手指不算
            press(el, el, 7, { isPrimary: true }); lift(el, el, 7); r.fresh = show().length; tick(30000); r.timers = timers.length;""")
        self.assertEqual(out, {'held': 1, 'gone': 0, 'second': 1, 'fresh': 0, 'timers': 0})

    def test_one_thing_going_on_at_a_time(self):
        out = run_js(self, self.js + """
            const r = globalThis.out = {};
            tsBubble('正在识别…'); tsBubble('正在向老师追问…'); r.busy = show(); tsBubble('识别好了'); r.done = show();
            tsBubble('正在同步…', { id: 'sync' }); tsBubble('正在保存…'); r.named = show();""")
        self.assertEqual(out, {'busy': ['busy:正在向老师追问…'], 'done': ['ok:识别好了'], 'named': ['ok:识别好了', 'busy:正在同步…', 'busy:正在保存…']})

    def test_it_turns_until_the_answer_is_back(self):
        out = run_js(self, self.js + """
            const r = globalThis.out = {};
            const j = job(); tsBubble('正在保存…'); r.same = tsBubble.until(j) === j; tick(40000); r.long = show(); j.ok(); tick(1100); r.soon = show().length; tick(400); r.gone = show().length;
            const q = job(); tsBubble('正在读取…'); tsBubble.until(q); tick(100); q.ok(); tick(2200); r.least = show().length; tick(400); r.then = show().length;             // 一闪就没也看不清
            const a = job(), b = job(); tsBubble('正在识别…'); tsBubble.until(a); tsBubble('正在讲解…'); tsBubble.until(b); a.ok(); tick(30000); r.two = show(); b.no(); tick(3000); r.both = show().length;
            const c = job(); tsBubble('正在上传…'); tsBubble.until(c); tick(6000); tsBubble('上传好了'); c.ok(); tick(1500); r.result = show(); tick(1000); r.end = show().length;
            tsBubble('正在等…'); tsBubble.until(job()); tick(89000); r.cap = show().length; tick(1500); r.capped = show().length;
            const d = job(); r.none = tsBubble.until(d) === d && !d.ok;""")
        self.assertEqual(out, {'same': True, 'long': ['busy:正在保存…'], 'soon': 1, 'gone': 0, 'least': 1, 'then': 0, 'two': ['busy:正在讲解…'], 'both': 0,
                               'result': ['ok:上传好了'], 'end': 0, 'cap': 1, 'capped': 0, 'none': True})

    def test_pages_hand_their_requests_over(self):
        for name, times in {'音乐': 1, '讲题': 1, '手机拍题': 2, '后台': 1}.items():
            src = text(PAGES[name])
            src = src[:src.index('<!-- tsBubble 开始')] + src[src.index('<!-- tsBubble 结束 -->'):]
            self.assertEqual(len(re.findall(r'tsBubble\.until', src)), times, name)

    def test_a_ringing_alarm_keeps_its_buttons_free(self):
        css = text(V2 / 'app.css')
        for rule in ('.ringing .tsb { --tsb-bottom: 16px; }', 'html.ts-portrait body.ringing .tsb { --tsb-side: 16px; }', '.ringing .tsb-i:not(:last-child) { display: none; }'):
            self.assertIn(rule, css)


class Marked(HTMLParser):
    """页面里写了 data-find 的那些：（前面的字，补的词）。"""
    VOID = {'input', 'img', 'br', 'use', 'path', 'circle', 'rect', 'line', 'hr', 'meta', 'link', 'source'}

    def __init__(self, src: str):
        super().__init__()
        self.rows, self.open, self.depth, self.quiet = [], [], 0, 0
        self.feed(re.sub(r'<(script|style)\b.*?</\1>', '', src, flags=re.S))

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            return
        self.depth += 1
        a = dict(attrs)
        if tag in ('small', 'select', 'button', 'svg', 'i') and self.open or 'live-st' in (a.get('class') or ''):
            self.quiet = self.quiet or self.depth
        if a.get('data-find') and '${' not in a['data-find']:
            self.open.append([self.depth, '', a['data-find']])
            self.quiet = 0

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if self.open and self.open[-1][0] == self.depth:
            _, t, w = self.open.pop()
            self.rows.append([re.sub(r'（[^）]*）$', '', ' '.join(t.split())), w])
        if self.quiet == self.depth:
            self.quiet = 0
        self.depth -= 1

    def handle_data(self, data):
        if self.open and not self.quiet and len(self.open[-1][1].strip()) < 2:      # 只要最前面那几个字
            self.open[-1][1] += data


class EverydayWords(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = src = text(PAGES['后台'])
        lists = [re.search(rf'^const {n} = [\[{{].*?^[\]}}];$', src, re.S | re.M).group(0) for n in ('CFG_PAGES', 'VIEWS', 'FIND_WORDS', 'FIND_SCREEN')]
        lines = [re.search(rf'^const {n} = .*$', src, re.M).group(0) for n in ('findNorm', 'findWords', 'FIND_ASK', 'FIND_EDGE')]
        cls.funcs = [re.search(rf'^function {n}\(.*?^\}}$', src, re.S | re.M).group(0) for n in ('findSteps', 'findCovers', 'findRun', 'findClose', 'findMark')]
        cls.rows = Marked(src).rows
        cls.js = '\n'.join(lists + lines + cls.funcs + [f'const ROWS = {json.dumps(cls.rows, ensure_ascii=False)};', """
            const LIST = [];
            const add = (o, words, more) => LIST.push(Object.assign(o, { nt: findNorm(o.t), ns: '', np: findNorm(o.sub), nw: findWords(words), nf: findWords(more) }));
            for (const p of CFG_PAGES) add({ t: p.t, sub: '设置', go: 'cfg-' + p.id, page: 1, base: 60 }, FIND_WORDS['cfg-' + p.id]);
            for (const v of VIEWS) if (v.id !== 'cfg') add({ t: v.t, sub: '', go: v.id, page: 1, base: 40 }, '', FIND_WORDS[v.id]);
            for (const [t, w] of ROWS) add({ t, sub: '', go: 'row', base: 25 }, '', w);
            for (const [t, sec, w] of FIND_SCREEN) add({ t, sub: '在大屏上改：设置 → ' + sec, go: '', base: 45 }, w);
            const findIndex = () => LIST;"""])

    def ask(self, *qs):
        out = run_js(self, self.js + f'\nglobalThis.out = {json.dumps(qs, ensure_ascii=False)}.map(q => {{ const h = findRun(q); return [h.map(x => x.t), !!h.close]; }});')
        return dict(zip(qs, out))

    def test_every_marked_item_is_read(self):
        self.assertGreater(len(self.rows), 25)
        self.assertEqual([r for r in self.rows if len(r[0]) < 2], [], '写了 data-find 的地方前面都要有名字')

    def test_the_way_people_say_it(self):
        want = {
            '晚上太亮': '亮度', '多久熄屏': '自动息屏', '熄屏': '自动息屏', '一直亮着': '自动息屏', '不要黑屏': '自动息屏', '锁屏': '自动息屏', '屏保样式': '屏保', '半夜亮屏': '亮屏记录', '自动亮度': '按周围光线自动调亮度',
            '声音大一点': '音量', '把声音调小': '音量', '没声音': '音量', '闹铃': '闹钟铃声', '换个声音': '音色', '说话太快': '语速', '回答太长': '最长回答',
            '老是自己醒': '唤醒灵敏度', '怎么让它不要自己醒': '唤醒灵敏度', '换名字': '自己起一个', '接着聊': '答完后继续听', '聊天记录': '对话记录', '删除聊天记录': '全部清空', '忘掉': '清空家庭记忆',
            '没网': 'Wi-Fi', '怎么连wifi': 'Wi-Fi', '翻墙': '网络代理', '太卡': '运行情况', '空间不够': '存储空间', '忘记密码': '账号和密码', '导入备份': '从备份恢复', '回退': '退回旧版本',
            '下雨提醒': '天气', '天气不准': '天气', '在哪里换城市': '天气', '早上叫我': '闹钟留言', '夜里别吵': '夜里不打扰', '勿扰': '夜里不打扰', '早报': '每日简报', '想换个主题': '主题商店',
            '我想看家': '可视对讲', '我要看家': '可视对讲', '看孩子': '可视对讲', '屏幕倒了': '屏幕方向', '触摸没反应': '重启大屏', '家里网址': '在家里', '外面怎么打开': '在外面',
        }
        got = self.ask(*want)
        self.assertEqual({q: (got[q][0] or [''])[0] for q in want}, want)

    def test_the_subject_wins_over_the_complaint(self):
        """「蓝牙连不上」找的是蓝牙；写着「连不上」的备用线路不该抢在前面。"""
        got = self.ask('蓝牙连不上', '投屏连不上', '摄像头打不开', '会员过期', '闹钟太响')
        for q, (names, close) in got.items():
            self.assertTrue(names and not close, q)
            self.assertNotIn('备用线路', names, q)
        self.assertEqual([got['会员过期'][0][0], got['闹钟太响'][0][0]], ['音乐', '闹钟留言'])

    def test_the_end_of_a_name_counts_more_than_the_middle(self):
        names = self.ask('行情')['行情'][0]
        self.assertEqual(names[0], '金融行情')
        self.assertGreater(names.index('运行情况'), 0)

    def test_near_ones_say_so_and_nonsense_finds_nothing(self):
        got = self.ask('闹铃换首歌', '隐藏音乐按钮', '定时关机', '换个头像', '字体大小', '智能家居', '单位换算', '没有的东西')
        self.assertEqual([got['闹铃换首歌'], got['定时关机'][0][0], got['定时关机'][1]], [[['闹钟铃声'], True], '关机', True])
        self.assertEqual((got['隐藏音乐按钮'][0][0], got['隐藏音乐按钮'][1]), ('主题商店', True))
        self.assertEqual([got[q][0] for q in ('换个头像', '字体大小', '智能家居', '单位换算', '没有的东西')], [[]] * 5)
        self.assertIn("(rows && all.close ? '<p class=\"cfg-hit-tip\" role=\"status\">没有正好对上的，这几处比较接近：</p>' : '')", self.src)

    def test_theme_names_are_the_real_ones(self):
        import thinksmart_themes as themes
        find = self.src[self.src.index('const FIND_WORDS = {'):]
        words = re.search(r"\n  themes: '([^']+)'", find).group(1).split()
        self.assertEqual([t['name'] for t in themes.HOME_THEMES_CATALOG if t['name'] not in words], [])
        self.assertNotIn('极简', words)

    def test_typing_with_a_chinese_keyboard(self):
        """没选好字时（isComposing）框里是拼音：列表不动；是英文词就先给结果。"""
        code = self.src[self.src.index("$('cfgFind').addEventListener('compositionstart'"):]
        code = code[:code.index('\n', code.index("addEventListener('compositionend'"))]
        out = run_js(self, self.js + """
            const findUi = { was: '' }, on = {}, box = { value: '', addEventListener: (n, f) => { on[n] = f; } }, $ = () => box, drawn = [];
            const renderFind = (q = box.value.trim()) => drawn.push(q);
            """ + code + """
            const type = (before, ...steps) => { box.value = before; on.compositionstart({}); drawn.length = 0; for (const s of steps) { box.value = before + s; on.input({ isComposing: true }); } return drawn.slice(); };
            const r = globalThis.out = { yin: type('', 'y', 'yi', 'yin', 'yin l', 'yin liang'), wifi: type('', 'w', 'wi', 'wi f', 'wi fi'), muse: type('', 'muse'), more: type('音量', 'da'), lan: type('', 'lan ya') };
            box.value = '蓝牙'; drawn.length = 0; on.compositionend({}); box.value = '蓝牙音'; on.input({ isComposing: false }); r.end = drawn;""")
        self.assertEqual(out, {'yin': [''] * 5, 'wifi': ['', '', 'wif', 'wifi'], 'muse': ['muse'], 'more': ['音量'], 'lan': [''], 'end': ['蓝牙', '蓝牙音']})

    def test_an_item_that_is_put_away_rings_its_card(self):
        code = re.search(r'^function findReveal\(.*?^\}$', self.src, re.S | re.M).group(0)
        self.assertIn("return up === b ? b : up && up.closest('.card, details');", code)
        self.assertIn("for (let d = busy ? null : el.closest('details'); d;", code, '自己合上的折叠不再替他展开')

    def test_a_name_does_not_carry_the_state(self):
        """「逐项查看」后面跟着「检测中…」，不能当成名字的一部分。"""
        self.assertIn("!n.matches('.pill, .sub, .muted, .live-st, .rng-val, .f-h, [hidden]')", self.src)


if __name__ == '__main__':
    unittest.main(verbosity=1)
