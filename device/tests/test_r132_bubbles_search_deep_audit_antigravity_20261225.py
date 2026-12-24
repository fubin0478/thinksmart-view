#!/opt/thinksmart/client/current/.venv/bin/python
"""r132 (Antigravity, 2026-12-25): 统一消息弹窗（tsBubble）与后台「搜设置」+ 吸底保存栏深度审计回归测试。

覆盖内容：
1. tsBubble：
   - 否定语义「已失效/已中断/已拒绝/已超出/已下架/已过期/已超时/已存在」不再误判为绿色对勾 ok；
   - 动作按钮一次性防重入（连点/回车不触发两次），同主题更新去掉 act 时移除旧按钮、换 fn 时绑定新回调；
   - busy 不被第二个 busy 或带显式 id 的气泡抢占，无 id 普通结果仍原地变身；
   - 按住动作按钮/按住正文暂停自动消失（更新文案期间也不误重启计时），松手/窗外松手/lostpointercapture 正常恢复，
     按住期间被关闭不会复活计时器，满 3 条优先淘汰未按住的气泡；
   - 旋转逆矩阵仅在 pointerdown 计算一次（pointermove 期间不重复 getComputedStyle），且 DOMMatrix 缺失/奇异时安全降级；
   - z-index 覆盖关系（后台 > 相框弹窗 .pf-modal-bg 95；外壳 > 响铃 .ring 35 & 音量 .hud 36 且 < 关机 .power-off 40）；
   - prefers-reduced-motion / body.motion-paused 与自动浅色配色不破坏 spectrum/vista；
   - 遗漏的失败路径显式传 'error'。
2. 后台「搜设置」与吸底保存栏：
   - body 使用 overflow-x: clip 避免破坏四条 .save-bar.dirty 与侧栏 position: sticky；
   - --save-bar 在四条保存栏显隐与切页时同步更新，.find-hit 底部 scroll-margin 避让保存栏，findReveal 动态检查全部 .save-bar 且等待上限 2600ms；
   - findMark 支持规范化（wifi→Wi-Fi）、去问法（怎么换音色→音色）、复合词（屏幕亮度→亮度）高亮且严格 HTML 转义；
   - FIND_WORDS 同义词补全与去问法（「我想看聊天记录」「怎么查温度」「怎么看家」不误删「看家」）；
   - 清空按钮 #cfgFindClr、findIndex 缓存与失效钩子、goThen 旧 hashchange 清理、findTarget/findIndex 空安全与 ⌘K 页守卫。
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import test_r131_bubbles_search_claude_20261224 as r131  # noqa: E402

DEV = r131.DEV
IS_REPO = r131.IS_REPO
PAGES = r131.PAGES
V2 = r131.V2
text = r131.text
run_js = r131.run_js
block = r131.block
bubble_js = r131.bubble_js
FAKE_DOM = r131.FAKE_DOM


RICH_DOM = r"""
let T = 0; const timers = [];
const setTimeout = (f, ms = 0, ...a) => { const t = { at: T + ms, f, a }; timers.push(t); return t; };
const clearTimeout = t => { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); };
const performance = { now: () => T };
const tick = ms => { const end = T + ms; for (;;) { const t = timers.filter(x => x.at <= end).sort((a, b) => a.at - b.at)[0]; if (!t) break; clearTimeout(t); T = Math.max(T, t.at); t.f(...t.a); } T = end; };
const winOn = {};
const window = {
  addEventListener(n, f) { (winOn[n] = winOn[n] || []).push(f); },
  removeEventListener(n, f) { if (!winOn[n]) return; const i = winOn[n].indexOf(f); if (i >= 0) winOn[n].splice(i, 1); },
  fire(n, e) { for (const f of (winOn[n] || []).slice()) f(Object.assign({ type: n }, e)); },
};
let styleCalls = 0;
const getComputedStyle = () => { styleCalls++; return { transform: 'none' }; };
class DOMMatrix {
  constructor() { this.a = 1; this.b = 0; this.c = 0; this.d = 1; }
  multiply() { return this; }
  inverse() { return this; }
}
const mk = tag => {
  const cls = new Set();
  const el = { tag, kids: [], dataset: {}, style: {}, on: {}, up: null, textContent: '',
    set className(v) { cls.clear(); String(v).split(' ').forEach(c => c && cls.add(c)); },
    classList: { add: c => cls.add(c), remove: c => cls.delete(c), contains: c => cls.has(c) },
    get isConnected() { return el === body || !!el.up && el.up.isConnected; },
    get parentElement() { return el.up; },
    get offsetHeight() { return tag === 'body' ? 800 : el.kids.length * 64 || 54; },
    get offsetTop() { return el.up ? el.up.kids.indexOf(el) * 64 : 0; },
    set innerHTML(v) { el.kids = []; el.html = v; if (/<span><\/span>$/.test(v)) el.append(mk('span')); },
    get lastChild() { return el.kids[el.kids.length - 1]; },
    append(c) { c.up = el; el.kids.push(c); },
    appendChild(c) { el.append(c); return c; },
    remove() { if (el.up) { el.up.kids.splice(el.up.kids.indexOf(el), 1); el.up = null; } },
    addEventListener(n, f) { (el.on[n] = el.on[n] || []).push(f); },
    fire(n, e) { const ev = Object.assign({ type: n, target: el, preventDefault() {}, stopPropagation() {} }, e); for (const f of (el.on[n] || []).slice()) f(ev); },
    closest(sel) { for (let x = el; x; x = x.up) if (x.tag === sel) return x; return null; },
    setPointerCapture() {},
    setAttribute(k, v) { el[k] = v; },
    querySelector: () => null,
  };
  return el;
};
const body = mk('body');
const document = { body, createElement: mk, querySelector: () => null };
const show = () => { const h = body.kids[0]; return h ? h.kids.filter(b => b.classList.contains('on')).map(b => b.dataset.kind + ':' + b.kids.map(k => k.textContent).join('|')) : []; };
"""


class BubbleDeepAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = text(PAGES['主页'])
        cls.admin = text(PAGES['后台'])
        cls.parent = text(PAGES['家长页'])
        cls.v2_css = text(V2 / 'app.css')
        cls.block = block(cls.home)
        cls.js = bubble_js(cls.home)

    def test_negative_yi_phrases_never_get_ok(self):
        table = {
            'bad': ['已失效', '已中断', '已拒绝', '已超出', '已下架', '已过期', '已超时', '二维码已失效，点重试'],
            'info': ['已存在'],
            'ok': ['已下载', '已存好', '已保存', '已删除', '已开启', '已同步'],
        }
        out = run_js(
            self,
            FAKE_DOM + self.js + f'\nconst t = {json.dumps(table, ensure_ascii=False)};'
            'globalThis.out = Object.fromEntries(Object.entries(t).map(([k, l]) => [k, l.map(x => [x, tsBubble.kindOf(x)])]));',
        )
        for want, rows in out.items():
            for say, got in rows:
                self.assertEqual(got, want, f'"{say}" 期望 {want}，实际 {got}')

    def test_action_button_fires_once_and_updates_in_place(self):
        out = run_js(self, FAKE_DOM + self.js + r"""
            const r = globalThis.out = { a: 0, b: 0 };
            tsBubble('已删除', { act: '撤销', fn: () => r.a++ });
            const btn = body.kids[0].kids[0].kids[1];
            btn.onclick(); btn.onclick();
            tick(200);
            tsBubble('已删除', { act: '撤销', fn: () => r.a++ });
            tsBubble('已删除', { act: '撤回', fn: () => r.b++ });
            r.updatedBtn = show();
            tsBubble('已删除');
            r.clearedBtn = show();
            tsBubble('已删除', { act: '重来', fn: () => r.b++ });
            body.kids[0].kids[0].kids[1].onclick();
            tick(200);
        """)
        self.assertEqual(out['a'], 1, '动作按钮连点两次不应执行两次')
        self.assertEqual(out['b'], 1, '更新回调后应执行新 fn')
        self.assertEqual(out['updatedBtn'], ['ok:已删除|撤回'])
        self.assertEqual(out['clearedBtn'], ['ok:已删除'], '同主题更新不带 act 时必须移除旧按钮')

    def test_busy_bubble_not_hijacked_by_second_busy_or_explicit_id(self):
        out = run_js(self, FAKE_DOM + self.js + r"""
            const r = globalThis.out = {};
            tsBubble('正在连接 NAS…');
            tsBubble('正在同步照片…');
            r.twoBusy = show();
            tsBubble('已收藏', { kind: 'love', id: 'fav' });
            r.withFav = show();
            tick(9999);
            tsBubble('正在保存…');
            const el = body.kids[0].kids[0];
            tick(500);
            tsBubble('已保存');
            r.morphed = show();
            r.sameNode = body.kids[0].kids[0] === el;
        """)
        # r133（Claude）：两条「正在……」并排时，结果只替掉其中一条，另一条会一直转到自己消失（屏幕上看是「好了」旁边还在转）；
        # 所以没起名字的「正在……」只留最新一条，起了名字的（收藏）照旧各走各的。
        self.assertEqual(out['twoBusy'], ['busy:正在同步照片…'])
        self.assertEqual(out['withFav'], ['busy:正在同步照片…', 'love:已收藏'])
        self.assertEqual(out['morphed'], ['ok:已保存'])
        self.assertTrue(out['sameNode'])

    def test_pointer_hold_button_and_lostpointercapture_and_closed_while_held(self):
        out = run_js(self, RICH_DOM + self.js + r"""
            const r = globalThis.out = { fired: 0 };
            // 1) 剩余 500ms 时按住动作按钮超过 9s 不自动消失；在窗口外松手后按 1200ms 宽限期自动消失
            tsBubble('已删除', { act: '撤销', fn: () => r.fired++ });
            const el1 = body.kids[0].kids[0], btn1 = el1.kids[1];
            tick(7500);
            el1.fire('pointerdown', { pointerId: 1, target: btn1, clientX: 10, clientY: 10 });
            tick(9500);
            r.btnHeldStillOn = show().length;
            window.fire('pointerup', { pointerId: 1 });
            tick(1100);
            r.btnAfterRelease1100 = show().length;
            tick(300);
            r.btnAfterRelease1400 = show().length;
            r.winListenersLeft = (winOn.pointerup || []).length + (winOn.pointercancel || []).length;

            // 2) 按住正文期间发生原地更新，不误重启计时；lostpointercapture 安全恢复
            tsBubble('音量 20%');
            const el2 = body.kids[0].kids[0];
            styleCalls = 0;
            el2.fire('pointerdown', { pointerId: 2, target: el2, clientX: 50, clientY: 50 });
            for (let k = 1; k <= 10; k++) el2.fire('pointermove', { pointerId: 2, clientX: 50 + k * 2, clientY: 50 });
            r.styleCallsDuring10Moves = styleCalls;
            tsBubble('音量 30%');
            tick(5000);
            r.heldDuringUpdate = show();
            el2.fire('lostpointercapture', { pointerId: 2 });
            r.afterLostStillVisible = show().length;
            r.transformCleared = el2.style.transform;
            tick(4000);
            r.afterLostGone = show().length;

            // 3) 按住期间被外部 hide() 关闭，松手后不再复活计时器
            tsBubble('网络已连接');
            const el3 = body.kids[0].kids[0];
            el3.fire('pointerdown', { pointerId: 3, target: el3, clientX: 10, clientY: 10 });
            tsBubble.hide();
            tick(200);
            el3.fire('pointerup', { pointerId: 3 });
            r.timersAfterClosedHold = timers.length;

            // 4) 满 3 条再弹第 4 条，优先淘汰未按住的气泡
            tsBubble('消息甲'); tsBubble('消息乙'); tsBubble('消息丙');
            const first = body.kids[0].kids[0];
            first.fire('pointerdown', { pointerId: 4, target: first, clientX: 10, clientY: 10 });
            tsBubble('消息丁');
            r.keptHeldOnOverflow = show();
            first.fire('pointercancel', { pointerId: 4 });
            tick(9999);
        """)
        self.assertEqual(out['btnHeldStillOn'], 1)
        self.assertEqual(out['btnAfterRelease1100'], 1)
        self.assertEqual(out['btnAfterRelease1400'], 0)
        self.assertEqual(out['winListenersLeft'], 0)
        self.assertLessEqual(out['styleCallsDuring10Moves'], 2, 'pointermove 期间不应每帧调用 getComputedStyle')
        self.assertEqual(out['heldDuringUpdate'], ['info:音量 30%'])
        self.assertEqual(out['afterLostStillVisible'], 1)
        self.assertEqual(out['transformCleared'], '')
        self.assertEqual(out['afterLostGone'], 0)
        self.assertEqual(out['timersAfterClosedHold'], 0)
        self.assertEqual(out['keptHeldOnOverflow'], ['info:消息甲', 'info:消息丙', 'info:消息丁'])

    def test_z_index_layering_and_motion_and_autolight_css(self):
        # 后台弹窗层级必须高于相框编辑弹窗 .pf-modal-bg
        z_admin = int(re.search(r'\.tsb\s*\{[^}]*--tsb-z:\s*(\d+)', self.admin).group(1))
        z_pf = int(re.search(r'\.pf-modal-bg\s*\{[^}]*z-index:\s*(\d+)', self.admin).group(1))
        self.assertGreater(z_admin, z_pf)
        # 大屏外壳层级必须高于响铃 .ring 与音量 .hud，低于关机遮罩 .power-off
        z_v2 = int(re.search(r'\.tsb\s*\{[^}]*--tsb-z:\s*(\d+)', self.v2_css).group(1))
        z_ring = int(re.search(r'\.ring\s*\{[^}]*z-index:\s*(\d+)', self.v2_css).group(1))
        z_hud = int(re.search(r'\.hud\s*\{[^}]*z-index:\s*(\d+)', self.v2_css).group(1))
        z_pwr = int(re.search(r'\.power-off\s*\{[^}]*z-index:\s*(\d+)', self.v2_css).group(1))
        self.assertGreater(z_v2, z_ring)
        self.assertGreater(z_v2, z_hud)
        self.assertLess(z_v2, z_pwr)
        # 动效节流、减弱动态与 170ms 对齐
        self.assertIn('transform .17s ease-out', self.block)
        self.assertIn('body.motion-paused .tsb-i > svg', self.block)
        self.assertIn('@media (prefers-reduced-motion: reduce)', self.block)
        # 自动浅色下保持与手动浅色一致且不覆盖 spectrum/vista
        self.assertIn(':root:not([data-theme="dark"]):not([data-spectrum]):not([data-vista]) .tsb', self.admin)
        self.assertIn(':root:not([data-theme="dark"]):not([data-spectrum]):not([data-vista]) .tsb', self.parent)
        self.assertIn(':root:not([data-theme="light"]):not([data-spectrum]):not([data-vista]) .tsb', self.parent)

    def test_missed_error_callers_pass_explicit_error_kind(self):
        overlay_path = DEV / 'monitor' / 'web' / 'home_overlay.js' if IS_REPO else Path('/usr/local/share/thinksmart-monitor/home_overlay.js')
        overlay = text(overlay_path)
        self.assertIn("window.toast('执行失败，请重试', 'error')", overlay)
        self.assertIn("toast(j && (j.message || j.error) || '已设置', j && j.ok === false ? 'error' : undefined)", self.home)
        self.assertIn("toast('音乐服务暂时不可用', 'error')", self.home)
        for needle in (
            "toast('Clash 没装成：' + (inst.error || '看看卡片里的提示'), 'error')",
            "if (!silent) toast('没读到节点状态：' + e.message, 'error')",
            "toast('没导入成：' + (err.message || '检查一下链接'), 'error')",
            "toast('恢复失败：' + (err.message || '请重试'), 'error')",
            "toast('没能开始安装：' + err.message, 'error')",
            "toast('没卸载成：' + err.message, 'error')",
            "if (action==='save') toast('没存上：'+(e.message||'操作失败'), 'error')",
        ):
            self.assertIn(needle, self.admin, needle)


class AdminSearchAndStickyDeepAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = text(PAGES['后台'])
        cls.words = re.search(r'^const FIND_WORDS = \{.*?^\};$', cls.src, re.S | re.M).group(0)
        cls.norm = '\n'.join(re.search(rf'^const {n} = .*$', cls.src, re.M).group(0) for n in ('findNorm', 'findWords', 'FIND_ASK', 'FIND_EDGE'))
        cls.funcs = '\n'.join(re.search(rf'^function {n}\(.*?^\}}$', cls.src, re.S | re.M).group(0) for n in ('findSteps', 'findCovers', 'findRun', 'findClose', 'findMark'))

    def test_body_uses_overflow_x_clip_for_sticky_bars(self):
        body_css = re.search(r'^body\s*\{[^}]*\}', self.src, re.S | re.M).group(0)
        self.assertIn('overflow-x: clip;', body_css)
        self.assertIn('scroll-margin: calc(var(--tb) + 18px) 0 max(24px, var(--save-bar, 0px));', self.src)

    def test_save_bar_offset_synced_and_find_reveal_checks_all_bars(self):
        self.assertIn('function syncSaveBarOffset()', self.src)
        for fn_name in ('syncCfgDirty', 'mfaSync', 'syncMuseDirty', 'pfRenderCfg', 'teardownBg', 'switchMuseSub', 'openCfgPage', 'show'):
            m = re.search(rf'^function {fn_name}\([^)]*\)\s*\{{.*?(?=^function |\Z)', self.src, re.S | re.M)
            self.assertIsNotNone(m, fn_name)
            self.assertIn('syncSaveBarOffset()', m.group(0), f'{fn_name} 应同步 --save-bar')
        reveal = re.search(r'^function findReveal\(.*?^\}$', self.src, re.S | re.M).group(0)
        self.assertIn("document.querySelectorAll('.save-bar')", reveal)
        self.assertNotIn("$('cfgSaveBar')", reveal)
        self.assertIn('d.parentElement && d.parentElement.closest', reveal)
        self.assertIn('box ? 1600 : 2600', reveal)

    def test_find_mark_highlights_normalized_question_and_escapes_html(self):
        out = run_js(self, '\n'.join([
            "const esc = s => String(s == null ? '' : s).replace(/[&<>\"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '\"': '&quot;', \"'\": '&#39;' }[c]));",
            self.norm,
            self.funcs,
            """globalThis.out = {
                wifi: findMark('Wi-Fi', 'wifi'),
                voice: findMark('音色', '怎么换音色'),
                bright: findMark('亮度', '屏幕亮度'),
                alarm: findMark('闹钟音量', '闹钟声音'),
                xss: findMark('<img onerror=1>', 'img'),
                none: findMark('音量', '太吵'),
            };""",
        ]))
        self.assertEqual(out['wifi'], '<mark>Wi-Fi</mark>')
        self.assertEqual(out['voice'], '<mark>音色</mark>')
        self.assertEqual(out['bright'], '<mark>亮度</mark>')
        self.assertEqual(out['alarm'], '<mark>闹钟</mark>音量')
        self.assertEqual(out['xss'], '&lt;<mark>img</mark> onerror=1&gt;')
        self.assertEqual(out['none'], '音量')

    def test_enriched_find_words_and_question_stripping(self):
        items = [
            ['大模型', '设置', 'cfg-model', '', '', 60],
            ['唤醒与对话', '设置', 'cfg-wake', '', '', 60],
            ['记忆与上下文', '设置', 'cfg-memory', '', '', 60],
            ['屏幕与声音', '设置', 'cfg-screen', '', '', 60],
            ['网络代理', '设置', 'cfg-clash', '', '', 60],
            ['重启与备份', '设置', 'cfg-maintain', '', '', 60],
            ['账号与外网', '设置', 'cfg-account', '', '', 60],
            ['看家', '实时视频通话', 'call', '', '', 40],
            ['相框', '照片和轮播设置', 'photos', '', '', 40],
            ['主题商店', '外观和底栏', 'themes', '', '', 40],
            ['Muse', '远程助手和简报', 'muse', '', '', 40],
        ]
        qs = ['我想看聊天记录', '怎么查温度', '怎么看家', '静音', '你好缪斯', '窗景', 'Immich', '梯子', '豆包', '公网']
        out = run_js(self, '\n'.join([
            self.words,
            self.norm,
            self.funcs,
            f'const ITEMS = {json.dumps(items, ensure_ascii=False)};',
            """function findIndex() {
                return ITEMS.map(([t, sub, go, s, f, base]) => ({
                    t, sub, go, base, page: sub === '设置' ? 1 : 0,
                    nt: findNorm(t), ns: findNorm(s), np: findNorm(sub),
                    nw: findNorm(FIND_WORDS[go] || ''), nf: findNorm(f),
                }));
            }
            globalThis.out = """ + json.dumps(qs, ensure_ascii=False) + '.map(q => findRun(q).map(h => h.go));',
        ]))
        got = dict(zip(qs, out))
        self.assertEqual(got['我想看聊天记录'][0], 'cfg-memory')
        self.assertEqual(got['怎么查温度'][0], 'cfg-maintain')
        self.assertEqual(got['怎么看家'][0], 'call')
        self.assertEqual(got['静音'][0], 'cfg-screen')
        self.assertIn('cfg-wake', got['你好缪斯'])
        self.assertEqual(got['窗景'][0], 'themes')
        self.assertEqual(got['Immich'][0], 'photos')
        self.assertEqual(got['梯子'][0], 'cfg-clash')
        self.assertEqual(got['豆包'][0], 'cfg-model')
        self.assertEqual(got['公网'][0], 'cfg-account')

    def test_clear_button_and_cache_and_go_then_cleanup(self):
        self.assertIn('id="cfgFindClr"', self.src)
        self.assertIn('#cfgFind::-webkit-search-cancel-button', self.src)
        self.assertIn('function invalidateFindCache()', self.src)
        self.assertIn('if (_findCache && nowTs - _findCacheAt < 1500) return _findCache;', self.src)
        self.assertIn('window.removeEventListener(\'hashchange\', _goThenFn)', self.src)
        self.assertIn('if (h.el && h.el.isConnected) return h.el;', self.src)
        self.assertIn('if (!root) return null;', self.src)
        self.assertIn("const ready = () => { if (cur === 'cfg') { $('cfgFind').focus(); $('cfgFind').select(); } };", self.src)


if __name__ == '__main__':
    unittest.main(verbosity=1)
