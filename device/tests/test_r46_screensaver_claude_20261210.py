#!/opt/thinksmart-addons/venv/bin/python
"""屏保 2026-12-10（Claude）：点一下只退出，不误触下面的页面；两种时钟 × 横竖屏四套钟面；屏保盖着时不丢东西。

1. 真的执行 home_overlay.js 里的屏保那一段（最小 DOM 替身 + 假时钟），走一遍：亮着点、按久一点、黑屏上点、连点两下、
   左右滑换样式、语音唤醒、关掉屏保只熄屏、助眠夜间页。看手指抬起以后那层透明挡板还在不在、什么时候撤。
2. 数字、底部那一行（留言、错过的闹钟、倒计时、下一个闹钟、天气、农历）和每分钟叫主页更新天气。
3. 熄屏守护：关掉屏保时也要先告诉页面「要黑屏了」；没人听时和原来一样立刻停画面。
4. 正在和小智对话时点「预览」要明说，不能等对话完了自己跳出屏保。
5. 主页、讲题、音乐这几页和屏保之间的约定。
6. 设置里的「屏保总开关」（原来叫「纯黑屏保」，容易当成打开纯黑样式）：只管开和关，不改样式；
   打开后该显示时钟的样式照样显示时钟，只有样式选了「纯黑」才直接熄屏。

JS 引擎：设备上用系统 python3 的 gi JavaScriptCore，Mac 上用系统自带的 jsc；都没有就跳过 1、2。
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

DEV = pathlib.Path(__file__).resolve().parent.parent
IN_REPO = (DEV / 'kiosk' / 'idle-blanker.py').is_file()
PATHS = {
    'overlay': ('/usr/local/share/thinksmart-monitor/home_overlay.js', 'monitor/web/home_overlay.js'),
    'home': ('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html'),
    'tutor': ('/usr/local/share/thinksmart-tutor/index.html', 'tutor/web/index.html'),
    'qq': ('/usr/local/share/thinksmart-qqmusic/index.html', 'qqmusic/web/index.html'),
    'v2js': ('/opt/thinksmart/client/current/web/v2/app.js', 'xiaozhi-client/web/v2/app.js'),
    'v2html': ('/opt/thinksmart/client/current/web/v2/index.html', 'xiaozhi-client/web/v2/index.html'),
    'blanker': ('/usr/local/bin/idle-blanker.py', 'kiosk/idle-blanker.py'),
    'client': ('/opt/thinksmart/client/current', 'xiaozhi-client'),
}
JSC_MAC = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc'


def path_of(key):
    live, repo = PATHS[key]
    return DEV / repo if IN_REPO else pathlib.Path(live)


def read(key):
    return path_of(key).read_text('utf-8')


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
    sys.stdout.write('NOENGINE')
    sys.exit(0)
ctx = JavaScriptCore.Context()
val = ctx.evaluate(open(sys.argv[1], encoding='utf-8').read() + '\\n__out', -1)
exc = ctx.get_exception()
sys.stdout.write('JSERROR ' + exc.get_message() if exc else val.to_string())
"""


def run_js(src):
    """src 最后给 __out 赋一个 JSON 字符串。没有 JS 引擎返回 None（跳过）；引擎在而脚本出错算失败。"""
    with tempfile.TemporaryDirectory(prefix='saver-js-') as d:
        f = pathlib.Path(d) / 'run.js'
        f.write_text(src, 'utf-8')
        for py in dict.fromkeys((sys.executable, '/usr/bin/python3')):
            if not py or not os.path.exists(py):
                continue
            r = subprocess.run([py, '-I', '-c', GI_EVAL, str(f)], capture_output=True, text=True, timeout=180)
            out = r.stdout.strip()
            if out == 'NOENGINE':
                continue
            if r.returncode != 0 or not out.startswith(('{', '[')):
                raise AssertionError((out + '\n' + r.stderr)[-3000:])
            return json.loads(out)
        if os.path.exists(JSC_MAC):
            g = pathlib.Path(d) / 'mac.js'
            g.write_text(src + '\nprint(__out);\n', 'utf-8')
            r = subprocess.run([JSC_MAC, str(g)], capture_output=True, text=True, timeout=180)
            out = r.stdout.strip()
            if r.returncode != 0 or not out.startswith(('{', '[')):
                raise AssertionError((out + '\n' + r.stderr)[-3000:])
            return json.loads(out.splitlines()[-1])
    return None


def saver_block(txt):
    a = txt.index('  /* ===== 纯黑时钟屏保（大时钟 / 翻页时钟 + 息屏同步时钟）===== */')
    e = "console.error('[screensaver]', e); }\n"
    return txt[a:txt.index(e, a) + len(e)].replace(
        "catch (e) { if (window.console && console.error) " + e.strip(), 'catch (e) { throw e; }')


def notice_helpers(txt):
    a = txt.index('  const NI = {')
    return txt[a:txt.index('  function noticeSpec() {', a)]


HARNESS = r"""
const RealDate = Date;
class CL {
  constructor() { this.s = new Set(); }
  add(...c) { c.forEach(x => this.s.add(x)); }
  remove(...c) { c.forEach(x => this.s.delete(x)); }
  toggle(c, f) { const w = f === undefined ? !this.s.has(c) : !!f; if (w) this.s.add(c); else this.s.delete(c); return w; }
  contains(c) { return this.s.has(c); }
}
class El {
  constructor(id = '') {
    this.id = id; this.classList = new CL(); this.dataset = {}; this.vars = {}; this.L = {}; this.innerHTML = ''; this.textContent = ''; this.offsetWidth = 1;
    this.style = { setProperty: (k, v) => { this.vars[k] = v; } };
  }
  setAttribute() {}
  addEventListener(t, f) { (this.L[t] = this.L[t] || []).push(f); }
  contains(x) { return x === this; }
  setPointerCapture() {} releasePointerCapture() {}
  querySelectorAll(q) { if (q !== '.ts-sv-d') throw new Error('query ' + q); return this.kids || (this.kids = [new El(), new El(), new El(), new El()]); }
  fire(t, p) {
    const e = Object.assign({ type: t, target: this, cancelable: true, button: 0, isPrimary: true, pointerId: 1, clientX: 300, clientY: 300, prevented: false,
      preventDefault() { this.prevented = true; }, stopPropagation() {}, stopImmediatePropagation() { this.stopped = true; } }, p);
    (this.L[t] || []).forEach(f => f(e));
    return e;
  }
}
// 一块新屏：o.cfg 屏保设置，o.at 现在几点 [时,分,秒]
function make(o = {}) {
  let T = new RealDate(2026, 11, 10, ...(o.at || [9, 41, 10])).getTime();
  const T0 = T;
  class FDate extends RealDate { constructor(...a) { if (a.length) super(...a); else super(T); } static now() { return T; } }
  const Date = FDate, performance = { now: () => T - T0 + 60000 };
  const timers = new Map(); let tid = 0;
  const setTimeout = (f, ms = 0) => { timers.set(++tid, { at: T + Math.max(0, ms), f }); return tid; };
  const clearTimeout = id => { timers.delete(id); };
  const run = ms => {
    const end = T + ms;
    for (let n = 0; ; n++) {
      if (n > 20000) throw new Error('timer storm');
      let k = 0, b = null;
      for (const [id, t] of timers) if (t.at <= end && (!b || t.at < b.at)) { k = id; b = t; }
      if (!b) break;
      timers.delete(k); T = Math.max(T, b.at); b.f();
    }
    T = end;
  };
  const els = {}, W = {}, posts = [], homeMsgs = [];
  const $ = id => els[id] || (els[id] = new El(id));
  const body = new El('body'); body.appendChild = e => { els[e.id] = e; };
  const document = { body, hidden: false, createElement: () => new El(), addEventListener() {} };
  const window = { __tsUi: { status: { screen_phase: 'awake', screensaver: Object.assign({ enabled: true, minutes: 1, style: 'classic', night_skip: true }, o.cfg) }, alarms: o.alarms || { items: [], missed: [] } },
    addEventListener: (t, f) => { (W[t] = W[t] || []).push(f); } };
  const addEventListener = window.addEventListener;
  const emit = (t, detail) => (W[t] || []).forEach(f => f({ type: t, detail }));
  class AbortController { constructor() { this.signal = {}; } abort() {} }
  const fetch = (u, q) => { posts.push([u, q && q.body ? JSON.parse(q.body) : null]); return Promise.resolve({ ok: true }); };
  const root = new El('html');
  const frame = { contentWindow: { postMessage: m => homeMsgs.push(m) } }, HOME = 'home';
  let saverShown = false, homeOk = true, subOpen = false, activeSub = null, applied = 0, busy = false, wxOn = true, unread = { n: 0, due: false };
  const isBusy = () => busy, apply = () => { applied++; }, pluginOn = () => wxOn;
  let inboxUnread = () => unread;
/*HELPERS*/
/*BLOCK*/
  const layer = els.tsSaverLayer;
  const look = () => ({ on: layer.classList.contains('on'), dim: layer.classList.contains('blank-dim'), guard: layer.classList.contains('guard'), shown: saverShown, style: layer.dataset.style });
  return {
    layer, els, look, run, posts, homeMsgs, root, window, body,
    phase: (phase, reason = 'idle', x = {}) => { window.__tsUi.status.screen_phase = phase; emit('ts-screen-phase', Object.assign({ phase, reason, night: false, style: window.__tsUi.status.screensaver.style }, x)); },
    down: (x = 300, y = 300, p = {}) => layer.fire('pointerdown', Object.assign({ clientX: x, clientY: y }, p)),
    move: (x, y, p = {}) => layer.fire('pointermove', Object.assign({ clientX: x, clientY: y }, p)),
    up: (x = 300, y = 300, p = {}) => layer.fire('pointerup', Object.assign({ clientX: x, clientY: y }, p)),
    click: target => { const e = { target, prevented: false, stopped: false, preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; } }; (W.click || []).forEach(f => f(e)); return e.prevented && e.stopped; },
    data: () => emit('ts-ui-data'),
    set: q => { if ('busy' in q) busy = q.busy; if ('unread' in q) unread = q.unread; if ('wxOn' in q) wxOn = q.wxOn; if ('sub' in q) { subOpen = !!q.sub; activeSub = q.sub; } },
    sec: () => T / 1000, applied: () => applied,
    // 这时候手指落下去会碰到谁：挡板（屏保层）还是下面的页面
    hits: () => (layer.classList.contains('on') || layer.classList.contains('guard') ? 'saver' : 'page'),
  };
}
const out = {};
"""

SCENES = r"""
{ // 1 亮着的屏保上点一下
  const s = make(); s.phase('saver');
  const r = out.tap = { before: s.look() };
  r.prevented = s.down().prevented; s.run(110); s.up();
  r.after = s.look(); r.posts = s.posts.slice();
  s.run(40); s.phase('awake', 'ui'); r.stillGuard = s.look().guard;
  r.lateClick = s.click({});                       // WebKit 抬手后补发的点击
  s.run(280); r.at320 = s.hits(); s.run(80); r.at400 = s.hits();
  s.run(200); r.clickLater = s.click({});          // 过后正常点击不受影响
}
{ // 2 按着 0.9 秒：守护 0.7 秒时先把屏保收了
  const s = make({ cfg: { style: 'flip' } }); s.phase('saver');
  s.down(); s.run(720); s.phase('awake', 'Touch detected');
  const r = out.hold = { mid: s.look() };
  s.run(180); r.held = s.hits(); s.up(); s.run(300); r.at300 = s.hits(); s.run(80); r.at380 = s.hits(); r.posts = s.posts.slice();
}
{ // 3 黑屏：守护先亮屏，页面后收到手指
  const s = make(); s.phase('blank');
  const r = out.blankA = { dim: s.look() };
  s.phase('awake', 'Input detected'); r.awake = s.look();
  s.run(30); r.prevented = s.down().prevented; s.run(90); s.up(); s.run(300); r.at300 = s.hits(); s.run(80); r.at380 = s.hits();
}
{ // 4 黑屏：页面先收到手指
  const s = make(); s.phase('blank');
  s.down(); s.run(20); s.phase('awake', 'Input detected'); s.run(2500);
  const r = out.blankB = { held: s.hits() }; s.up(); s.run(380); r.after = s.hits();
}
{ // 5 手指的动作没传到页面：0.7 秒后自己撤；抬手丢了：最多 4 秒
  const s = make(); s.phase('blank'); s.phase('awake', 'Input detected'); s.run(650);
  const r = out.lost = { at650: s.hits() }; s.run(100); r.at750 = s.hits();
  s.phase('saver'); s.down(); s.phase('awake', 'Touch detected'); s.run(3900); r.at3900 = s.hits(); s.run(200); r.at4100 = s.hits();
}
{ // 6 连点两下：第二下也挡住
  const s = make(); s.phase('saver'); s.down(); s.run(80); s.up(); s.run(180);
  const r = out.twice = { second: s.hits() }; r.prevented = s.down().prevented; s.run(80); s.up(); s.run(200); r.after2 = s.hits(); s.run(200); r.end = s.hits(); r.wakes = s.posts.length;
}
{ // 7 语音、闹钟、留言把屏保收掉：马上就能点
  out.voice = ['Voice client', 'Conversation active', 'voice', 'ui', 'snapshot'].map(why => { const s = make(); s.phase('saver'); s.phase('awake', why); return s.hits(); });
}
{ // 8 左右滑换样式，不退出
  const s = make(); s.phase('saver');
  s.down(200, 300); s.run(40); s.move(240, 302); s.run(40); s.move(330, 304); s.up(330, 304);
  const r = out.swipe = { look: s.look(), posts: s.posts.slice(), pill: s.els.tsSvPill.textContent };
  s.down(300, 300); s.move(300, 420); s.up(300, 430); r.vertical = s.look().shown;      // 上下划当点一下
}
{ // 9 关掉屏保，只熄屏：画面不变，但点亮的那一下不能漏下去
  const s = make({ cfg: { enabled: false } }); s.phase('blank');
  const r = out.off = { blank: s.look() };
  s.run(600000); r.later = s.hits(); r.prevented = s.down().prevented; s.run(60); s.up(); r.posts = s.posts.slice(); r.shown = s.look().shown;
  s.run(380); r.after = s.hits();
  const v = make({ cfg: { enabled: false } }); v.phase('blank'); v.phase('awake', 'Voice client'); r.voice = v.hits();
  const i = make({ cfg: { enabled: false } }); i.phase('blank'); i.phase('awake', 'Input detected'); r.input = i.hits(); i.run(720); r.input2 = i.hits();
  const n = make({ cfg: { enabled: false } }); n.window.__tsSaverHold({ night: true }); n.phase('blank'); r.nightView = n.hits(); n.phase('awake', 'Input detected'); r.nightView2 = n.hits();
  const b = make({ cfg: { enabled: false } }); b.set({ busy: true }); b.phase('blank'); r.busy = b.hits();
}
{ // 10 助眠夜间页：不盖屏保，黑屏上点一下照样到那一页（它自己会出按钮）
  const s = make(); s.window.__tsSaverHold({ night: true }); s.phase('blank');
  const r = out.night = { blank: s.hits() }; s.phase('awake', 'Input detected'); r.awake = s.hits();
}
{ // 11 讲题伴写、扫码登录先不进屏保；手动预览不受影响
  const s = make(); s.set({ sub: { saverHold: true } }); s.phase('saver');
  const r = out.hold2 = { idle: s.look().shown }; s.phase('awake', 'ui'); s.phase('saver', 'preview', { preview: true }); r.preview = s.look().shown;
  s.phase('awake', 'ui'); s.phase('saver'); s.set({ sub: { saverHold: false } }); s.window.__tsSyncScreensaver(); r.released = s.look().shown;
}
{ // 12 底部那一行
  const foot = (o, q, m) => { const s = make(o); s.set(q || {}); s.window.__tsSaverMeta(Object.assign({ lunar: '农历冬月初二', day: '2026-12-10', wxText: '晴', wxTemp: '-9', wxKind: 'sun', wxAt: s.sec() - 600 }, m ? m(s) : {})); s.phase('saver');
    const txt = id => s.els[id].innerHTML.replace(/<svg.*?<\/svg>/g, '').replace(/<i class="ts-sv-neg"><\/i>/g, '−').replace(/<\/span>(?=<span)/g, ' ').replace(/<[^>]+>/g, '');
    return { s, f: ['tsSvF1', 'tsSvF2', 'tsSvF3', 'tsSvF4'].map(txt), ico: (s.els.tsSvF3.innerHTML.match(/<svg/g) || []).length }; };
  const at = (dt, kind = 'alarm') => ({ id: dt, kind, at: new RealDate(2026, 11, 10, 9, 41, 10).getTime() / 1000 + dt, label: '' });
  const r = out.foot = {};
  r.plain = foot().f;
  r.ico = foot().ico;
  r.alarm = foot({ alarms: { items: [at(90000), at(7200), at(600, 'timer')], missed: [] } }).f[3];
  r.busy = foot({ alarms: { items: [at(7200), at(600, 'timer')], missed: [at(-3600)] } }, { unread: { n: 3, due: false } }).f[3];
  r.due = foot({}, { unread: { n: 1, due: true } }).f[3];
  r.missed2 = foot({ alarms: { items: [], missed: [at(-3600), at(-7200)] } }).f[3];
  r.far = foot({ alarms: { items: [at(90000)], missed: [] } }).f[3];
  r.oldLunar = foot({}, {}, () => ({ day: '2026-12-09' })).f[1];
  r.oldWx = foot({}, {}, s => ({ wxAt: s.sec() - 3 * 3600 - 60 })).f[2];
  r.wxOff = foot({}, { wxOn: false }).f[2];
  r.names = ['多云', '强沙尘暴', '小到中雨', '雷阵雨伴有冰雹', '暴雨到大暴雨', '大暴雨到特大暴雨'].map(n => foot({}, {}, () => ({ wxText: n })).f[2].split(' ')[0]);
  r.esc = foot({}, {}, () => ({ wxText: '<b>x', lunar: '<i>y' })).s.els.tsSvF3.innerHTML.includes('<b>x');
  const t = foot({ alarms: { items: [at(75, 'timer')], missed: [] } }); r.t0 = t.f[3]; t.s.run(3100); r.t3 = t.s.els.tsSvF4.innerHTML.replace(/<svg.*?<\/svg>/g, '').replace(/<[^>]+>/g, '');
  t.s.run(80000); r.tEnd = t.s.els.tsSvF4.innerHTML;
  const h = foot({}, {}, s => ({ timerAt: s.sec() + 1500 })); r.homeTimer = h.f[3];
}
{ // 13 数字：四套尺寸，0–9 都画得出来，没有跑出画布
  const s = make(), r = out.glyph = {};
  for (const [style, port] of [['classic', 0], ['classic', 1], ['flip', 0], ['flip', 1]]) {
    s.phase('awake', 'ui'); s.window.__tsUi.status.screensaver.style = style; s.root.classList.toggle('ts-portrait', !!port);
    s.phase('saver'); s.run(0);
    const seen = {};
    for (let m = 0; m < 70; m++) { const box = style === 'flip' ? s.els.tsSvCardM.kids[0] : s.els.tsSvCM; for (const g of box.innerHTML.split('<svg').slice(1)) seen[g] = 1; seen['sig' + box.dataset.sig] = 1; s.run(60000); }
    const svgs = Object.keys(seen).filter(k => !k.startsWith('sig'));
    let bad = 0, lo = 1e9, hi = -1e9, w = 0;
    for (const g of svgs) { const vb = /viewBox="([-\d.]+) 0 ([\d.]+) ([\d.]+)"/.exec(g); w = Math.max(w, +vb[2]);
      const d = [...g.matchAll(/ d="([^"]+)"/g)].map(q => q[1]).join(' '); if (/NaN|undefined|Infinity/.test(d) || !d) bad++;
      const ys = []; for (const q of d.matchAll(/C([-\d. ]+)/g)) { const n = q[1].trim().split(/\s+/).map(Number); for (let i = 1; i < n.length; i += 2) ys.push(n[i]); }
      for (const y of ys) { lo = Math.min(lo, y); hi = Math.max(hi, y - vb[3]); } }
    r[style + port] = { n: svgs.length, bad, lo, hi, w, sigs: [...new Set(Object.keys(seen).filter(k => k.startsWith('sig')).map(k => k.slice(3, 5)))] };
  }
}
{ // 14 翻页：只有变了的那张卡片翻；0.7 秒后下半张换好
  const s = make({ cfg: { style: 'flip' }, at: [9, 41, 50] }); s.phase('saver');
  const c = id => s.els[id], sig = (id, i) => c(id).kids[i].dataset.sig;
  const r = out.flip = { start: [sig('tsSvCardM', 0), sig('tsSvCardM', 1), c('tsSvCardM').classList.contains('flipping')] };
  s.run(10100); r.mid = [sig('tsSvCardM', 0), sig('tsSvCardM', 1), sig('tsSvCardM', 2), sig('tsSvCardM', 3), c('tsSvCardM').classList.contains('flipping'), c('tsSvCardH').classList.contains('flipping')];
  s.run(800); r.end = [sig('tsSvCardM', 1), c('tsSvCardM').classList.contains('flipping')];
  s.root.classList.add('ts-portrait'); s.window.__tsSaverTurn(); r.turned = sig('tsSvCardM', 0);
  const b = make({ cfg: { style: 'flip' }, at: [9, 41, 50] }); b.phase('blank'); b.run(10100); r.blank = [b.els.tsSvCardM.kids[1].dataset.sig, b.els.tsSvCardM.classList.contains('flipping')];
}
{ // 15 每分钟叫一次主页（只在亮着的屏保）；收掉以后定时器要停
  const s = make(); s.phase('saver'); s.run(5 * 60000);
  const n = s.homeMsgs.filter(m => m.saverTick).length;
  s.phase('awake', 'ui'); s.homeMsgs.length = 0; s.run(5 * 60000);
  const b = make(); b.phase('blank'); b.run(5 * 60000);
  out.tick = { n, after: s.homeMsgs.length, blank: b.homeMsgs.filter(m => m.saverTick || m.clockTick).length };   // that the screen went dark is told once
}
{ // 16 断线重连：快照说已经亮了就收掉屏保；快照说还在屏保就盖上
  const s = make(); s.phase('saver'); s.phase('awake', 'snapshot'); const a = s.look().shown;
  s.window.__tsUi.status.screen_phase = 'saver'; s.run(2000); s.data(); out.snap = [a, s.look().shown];
  const l = make(); l.phase('saver'); l.down(); l.up(); l.window.__tsUi.status.screen_phase = 'saver'; l.data(); out.snapLocal = l.look().shown;   // 刚点掉，旧状态不能把它又叫回来
}
var __out = JSON.stringify(out);
"""


class ScreensaverPage(unittest.TestCase):
    """1、2：真的执行屏保脚本。"""

    @classmethod
    def setUpClass(cls):
        txt = read('overlay')
        src = HARNESS.replace('/*HELPERS*/', notice_helpers(txt)).replace('/*BLOCK*/', saver_block(txt)) + SCENES
        cls.r = run_js(src)

    def setUp(self):
        if self.r is None:
            self.skipTest('没有可用的 JavaScriptCore')

    def test_01_tap_only_leaves_the_saver(self):
        t = self.r['tap']
        self.assertTrue(t['before']['on'])
        self.assertFalse(t['before']['guard'])
        self.assertTrue(t['prevented'], '按下时要取消，WebKitGTK 才不会补发点击')
        self.assertFalse(t['after']['shown'])
        self.assertTrue(t['after']['guard'])
        self.assertEqual(t['posts'], [['/api/screensaver/wake', None]])
        self.assertTrue(t['stillGuard'], '守护回报「亮了」时挡板不能提前撤')
        self.assertTrue(t['lateClick'])
        self.assertEqual((t['at320'], t['at400']), ('saver', 'page'))
        self.assertFalse(t['clickLater'])

    def test_02_long_press_and_dark_screen(self):
        h = self.r['hold']
        self.assertEqual((h['mid']['shown'], h['mid']['guard'], h['held'], h['at300'], h['at380']), (False, True, 'saver', 'saver', 'page'))
        self.assertEqual(h['posts'], [])
        a = self.r['blankA']
        self.assertTrue(a['dim']['on'] and a['dim']['dim'])
        self.assertEqual((a['awake']['on'], a['awake']['guard'], a['prevented'], a['at300'], a['at380']), (False, True, True, 'saver', 'page'))
        self.assertEqual(self.r['blankB'], {'held': 'saver', 'after': 'page'})

    def test_03_shield_never_gets_stuck(self):
        self.assertEqual(self.r['lost'], {'at650': 'saver', 'at750': 'page', 'at3900': 'saver', 'at4100': 'page'})
        t = self.r['twice']
        self.assertEqual((t['second'], t['prevented'], t['after2'], t['end'], t['wakes']), ('saver', True, 'saver', 'page', 1))
        self.assertEqual(self.r['voice'], ['page'] * 5)

    def test_04_swipe_changes_style(self):
        s = self.r['swipe']
        self.assertEqual((s['look']['shown'], s['look']['style'], s['look']['guard'], s['pill']), (True, 'flip', False, '翻页时钟'))
        self.assertEqual(s['posts'], [['/api/screensaver/keep', None], ['/api/screensaver', {'style': 'flip'}]])
        self.assertFalse(s['vertical'])

    def test_05_plain_screen_off_also_shields(self):
        o = self.r['off']
        self.assertEqual((o['blank']['on'], o['blank']['shown'], o['blank']['guard']), (False, False, True))
        self.assertEqual((o['later'], o['prevented'], o['shown'], o['after']), ('saver', True, False, 'page'))
        self.assertEqual(o['posts'], [['/api/screensaver/wake', None]])
        self.assertEqual((o['voice'], o['input'], o['input2'], o['busy']), ('page', 'saver', 'page', 'page'))
        self.assertEqual((o['nightView'], o['nightView2']), ('page', 'page'))
        self.assertEqual(self.r['night'], {'blank': 'page', 'awake': 'page'})

    def test_06_pages_that_hold_it_off(self):
        self.assertEqual(self.r['hold2'], {'idle': False, 'preview': True, 'released': True})

    def test_07_footer(self):
        f = self.r['foot']
        self.assertEqual(f['plain'], ['12月10日 星期四', '农历冬月初二', '晴 −9°', ''])
        self.assertEqual(f['ico'], 1)
        self.assertEqual(f['alarm'], '10:00 11:41')
        self.assertEqual(f['busy'], '3 条新留言 错过 08:41')
        self.assertEqual((f['due'], f['missed2'], f['far']), ('1 条提醒', '错过 2 个', ''))
        self.assertEqual((f['oldLunar'], f['oldWx'], f['wxOff'], f['esc']), ('', '', '', False))
        self.assertEqual((f['t0'], f['t3'], f['tEnd'], f['homeTimer']), ('01:15', '01:12', '', '25:00'))
        self.assertEqual(f['names'], ['多云', '强沙尘暴', '小到中雨', '雷雨冰雹', '大暴雨', '特大暴雨'])     # 长天气名取短的，竖屏才放得下

    def test_08_numerals(self):
        for k, sig in (('classic0', 'cl'), ('classic1', 'cp'), ('flip0', 'fl'), ('flip1', 'fp')):
            g = self.r['glyph'][k]
            self.assertEqual((g['n'], g['bad'], g['sigs']), (10, 0, [sig]), k)
            self.assertGreaterEqual(g['lo'], 0, k)
            self.assertLessEqual(g['hi'], 0, k)

    def test_09_flip(self):
        f = self.r['flip']
        self.assertEqual(f['start'], ['fl41', 'fl41', False])
        self.assertEqual(f['mid'], ['fl42', 'fl41', 'fl41', 'fl42', True, False])
        self.assertEqual(f['end'], ['fl42', False])
        self.assertEqual(f['turned'], 'fp42')
        self.assertEqual(f['blank'], ['fl42', False], '黑屏时直接换字，不做动画')

    def test_10_ticks_and_reconnect(self):
        t = self.r['tick']
        self.assertTrue(5 <= t['n'] <= 6, t)
        self.assertEqual((t['after'], t['blank']), (0, 0))
        self.assertEqual(self.r['snap'], [False, True])
        self.assertFalse(self.r['snapLocal'])


class ScreensaverStyle(unittest.TestCase):
    """钟面的尺寸要正好放进这块屏。"""

    def setUp(self):
        txt = read('overlay')
        a = txt.index('  /* ===== 纯黑时钟屏保（大时钟 / 翻页时钟，横屏、竖屏各一套尺寸')
        self.css = txt[a:txt.index('#tsSaverLayer.blank-dim .ts-sv-pill{display:none!important}', a)]

    def var(self, sel, name):
        m = re.search(re.escape(sel) + r'\{([^}]*)\}', self.css)
        self.assertIsNotNone(m, sel)
        v = re.search(r'--sv-' + name + r':(\d+)px', m.group(1))
        return int(v.group(1)) if v else None

    def test_01_four_faces_fit(self):
        base = '#tsSaverLayer'
        faces = {
            'classic-land': (1280, 800, {}, None),
            'flip-land': (1280, 800, {}, '#tsSaverLayer[data-style="flip"]'),
            'classic-port': (800, 1280, {}, 'html.ts-portrait #tsSaverLayer[data-style="classic"]'),
            'flip-port': (800, 1280, {}, 'html.ts-portrait #tsSaverLayer[data-style="flip"]'),
        }
        foot = 46 + 8 + 36
        num = lambda pat: int(re.search(pat, self.css).group(1))
        dot = num(r'\.ts-sv-col i\{display:block;width:(\d+)px')
        row = num(r'\[data-style="classic"\] \.ts-sv-classic\{flex-direction:column;gap:(\d+)px\}')
        gap = num(r'\.ts-sv-foot\{[^}]*margin-top:(\d+)px\}')
        for k, (w, h, _, sel) in faces.items():
            g = lambda n: (self.var(sel, n) if sel else None) or self.var(base, n)
            W, dw, dh, dg, cw, ch = (g(n) for n in ('w', 'dw', 'dh', 'dg', 'cw', 'ch'))
            self.assertLessEqual(W + 2 * 30, w, k)                      # 两边至少留 30，挪像素也不贴边
            if k == 'classic-land':
                self.assertLessEqual(4 * dw + 2 * dg + dot + 2 * 36, W, k)      # 冒号两边各留一点
                self.assertLessEqual(W, w * .68, k)                     # 12-10 用户定的大小：第一版的 75%，不要再放大
                self.assertLessEqual(dh, 300, k)
                tall = dh + gap + foot
            elif k == 'classic-port':
                self.assertEqual(2 * dw + dg, W, k)
                self.assertLessEqual(W, w * .61, k)
                self.assertLessEqual(dh, 350, k)
                tall = 2 * dh + row + gap + foot
            elif k == 'flip-land':
                self.assertLessEqual(2 * cw + 20, W, k)
                tall = ch + 42 + foot
            else:
                self.assertEqual(cw, W, k)
                tall = 2 * ch + 26 + 42 + foot
            if k.startswith('flip'):
                self.assertLessEqual(2 * dw + dg + 2 * 40, cw, k)
                self.assertLessEqual(dh + 2 * 50, ch, k)
            self.assertLessEqual(tall + 2 * 50, h, k)

    def test_01b_portrait_date_and_weather_do_not_touch(self):
        # 「12月30日 星期三」和图标 +「强沙尘暴 -12°」放一行，中间至少空 20
        f1, g1 = map(int, re.search(r'html\.ts-portrait #tsSaverLayer\[data-style="classic"\] \.ts-sv-f3\{font-size:(\d+)px;gap:(\d+)px\}', self.css).groups())
        ico = int(re.search(r'\[data-style="classic"\] \.ts-sv-f3 svg\{width:(\d+)px', self.css).group(1))
        big = int(re.search(r'\.ts-sv-f1,\.ts-sv-f3\{[^}]*font-size:(\d+)px', self.css).group(1))
        line = lambda f, i, g: (5 + 4 * .555 + .224) * f + i + 2 * g + (4 + .52 + 2 * .555 + .35) * f
        self.assertLessEqual(line(f1, ico, g1) + 20, self.var('html.ts-portrait #tsSaverLayer[data-style="classic"]', 'w'))
        self.assertLessEqual(line(big, 42, 13) + 20, self.var('html.ts-portrait #tsSaverLayer[data-style="flip"]', 'w') - 16)
        self.assertIn('.ts-sv-fl{flex:none;width:0}', self.css)         # 左列不占宽，第二行再长也不会把右列顶出去

    def test_01c_narrow_one(self):
        # 「1」瘦，格子也窄，10 点到 19 点中间才不会空一块；两位数的总宽固定，冒号不动
        self.assertIn('.ts-sv-d svg.n1{width:calc(var(--sv-dw) * .66)}', self.css)
        self.assertIn('#tsSaverLayer[data-style="classic"] .ts-sv-d{width:calc(var(--sv-dw) * 2 + var(--sv-dg))}', self.css)
        self.assertIn('.ts-sv-hh{justify-content:flex-end}', self.css)
        self.assertIn('html.ts-portrait #tsSaverLayer[data-style="classic"] .ts-sv-d{justify-content:center}', self.css)
        self.assertIn("one = ch === '1';", read('overlay'))

    def test_02_shield_is_on_top_and_pure_black(self):
        self.assertIn('#tsSaverLayer.guard{visibility:visible;pointer-events:auto;z-index:9995}', self.css)
        tops = [int(x) for x in re.findall(r'z-index:(\d+)', read('overlay'))]
        self.assertEqual(max(tops), 9995, '挡板要压在留言卡、提示胶囊上面')
        self.assertIn('background:#000!important', self.css)
        sizes = [int(x) for x in re.findall(r'font-size:(\d+)px', self.css)]
        self.assertGreaterEqual(min(sizes), 20)


class Blanker(unittest.TestCase):
    """3：熄屏守护。"""

    def load(self, td):
        p = path_of('blanker')
        if str(p.parent) not in sys.path:
            sys.path.insert(0, str(p.parent))
        loader = importlib.machinery.SourceFileLoader('ts_r46_blanker', str(p))
        m = importlib.util.module_from_spec(importlib.util.spec_from_loader('ts_r46_blanker', loader))
        loader.exec_module(m)
        for k, v in dict(RUNTIME_DIR=td, HINT_PATH=td / 'thinksmart-screen.json', PHASE_SOCKET=td / 'thinksmart-screen-phase.sock',
                         MIRROR_FLAG_PATH=td / 'mirror', INTERCOM_FLAG_PATH=td / 'call', USER_BRIGHTNESS_PATH=td / 'ub',
                         LEGACY_USER_BRIGHTNESS_PATH=td / 'ub0', NIGHT_VIEW_PATH=td / 'thinksmart-night-view', SUNRISE_PATH=td / 'sunrise.json',
                         ALS_RESULT=td / 'als.json', MODE_PATH=td / 'display.json', PROC_ROOT=td / 'proc', INPUT_DEVICES_PATH=td / 'inputs').items():
            setattr(m, k, v)
        (td / 'proc').mkdir()
        (td / 'ub').write_text('3000\n')
        return m

    def drive(self, m, wall0, steps):
        """steps: [(到第几秒, 有没有碰屏幕)]；返回 [(秒, 停没停画面)]"""
        wall, mono, bl, i, calls = [wall0], [1000.0], [3000], [0], []

        class Done(BaseException):
            pass

        def drain(_fds, _wait, preview=None):
            if i[0] >= len(steps):
                raise Done()
            t, touched = steps[i[0]]
            i[0] += 1
            wall[0], mono[0] = wall0 + t, 1000.0 + t
            drain.dev_event = drain.touch_event = bool(touched)
            drain.non_touch_event = drain.fs_event = False
            return bool(touched)

        with mock.patch.object(m, 'open_input_devices', return_value=[]), mock.patch.object(m, 'drain', drain), \
                mock.patch.object(m, 'get_brightness', side_effect=lambda: bl[0]), \
                mock.patch.object(m, 'set_brightness', side_effect=lambda v: (bl.__setitem__(0, v), True)[1]), \
                mock.patch.object(m, 'set_blank_render_paused', side_effect=lambda p, quiet=False: calls.append((round(mono[0] - 1000, 2), p))), \
                mock.patch.object(m, 'read_als', return_value=None), mock.patch.object(m.signal, 'signal'), \
                mock.patch.object(m.time, 'monotonic', side_effect=lambda: mono[0]), mock.patch.object(m.time, 'time', side_effect=lambda: wall[0]):
            try:
                m._run()
            except Done:
                pass
        return calls, bl[0]

    def run_case(self, listen=True, saver_after=0, style=None, steps=((1, 0), (121.5, 0), (121.8, 0), (122.3, 0), (130, 1), (130.2, 0))):
        noon = time.mktime((2026, 12, 10, 14, 0, 5, 0, 0, -1))
        with tempfile.TemporaryDirectory(dir='/tmp') as d:
            td = pathlib.Path(d)
            m = self.load(td)
            m.HINT_PATH.write_text(json.dumps({'hold': False, 'dim': False, 'seq': 1, 'brightness': 80, 'idle': 120,
                                               'saver_after': saver_after, 'saver_night_skip': False,
                                               **({'saver_style': style} if style else {})}))
            rx = None
            if listen:
                rx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                rx.bind(str(m.PHASE_SOCKET))
                rx.setblocking(False)
            try:
                calls, bl = self.drive(m, noon, list(steps))
                msgs = []
                while rx is not None:
                    try:
                        msgs.append(json.loads(rx.recv(1024)))
                    except BlockingIOError:
                        break
            finally:
                if rx is not None:
                    rx.close()
        return m, calls, bl, [(x['phase'], x['reason']) for x in msgs]

    def test_01_saver_off_still_tells_the_page(self):
        m, calls, bl, msgs = self.run_case()
        self.assertEqual(msgs, [('blank', 'idle'), ('awake', 'Input detected')])
        paused = [t for t, p in calls if p]
        self.assertTrue(paused and 121.5 + m.BLANK_PAINT_GRACE_SEC <= paused[0] <= 123, calls)   # 先让页面挂好挡板再停画面
        self.assertGreater(bl, m.BLANK_BRIGHTNESS)

    def test_02_nobody_listening_pauses_at_once(self):
        _m, calls, _bl, msgs = self.run_case(listen=False)
        self.assertEqual(msgs, [])
        self.assertEqual([t for t, p in calls if p][0], 121.5)

    def test_03_all_savers_keep_the_panel_on(self):
        steps = ((1, 0), (61.5, 0), (61.8, 0))
        for style in ('classic', 'flip'):
            m, _calls, bl, msgs = self.run_case(saver_after=60, style=style, steps=steps)
            self.assertEqual(msgs, [('saver', 'idle')], style)
            self.assertGreater(bl, m.BLANK_BRIGHTNESS, style)
        m, _calls, bl, msgs = self.run_case(saver_after=60, style='black', steps=steps)
        self.assertEqual(msgs, [('saver', 'idle')])
        self.assertEqual(bl, m.MANUAL_MIN)


class Client(unittest.TestCase):
    """4：对话时不给预览。6：总开关只管开和关。"""

    def test_01_preview_refused_while_talking(self):
        sys.path.insert(0, str(path_of('client')))
        try:
            import thinksmart_client.app as app
        except ImportError as e:
            self.skipTest(f'client deps unavailable here ({e})')
        sent = []
        asked = mock.Mock(return_value=True)
        me = types.SimpleNamespace(ring=None, state='speaking', screensaver={'style': 'flip'}, screen_phase='awake',
                                   events=types.SimpleNamespace(publish=lambda *a: sent.append(a)),
                                   screen=types.SimpleNamespace(preview_screensaver=asked))
        with self.assertRaisesRegex(ValueError, '正在和小智对话'):
            asyncio.run(app.Client.preview_screensaver(me))
        asked.assert_not_called()
        self.assertEqual((sent, me.screen_phase), ([], 'awake'))
        me.state = 'idle'
        me.screen.dimmed = True
        self.assertEqual(asyncio.run(app.Client.preview_screensaver(me)), {'phase': 'saver', 'style': 'flip', 'night': True})
        asked.assert_called_once_with('flip')
        self.assertEqual((len(sent), me.screen_phase), (1, 'saver'))

    def test_02_main_switch_keeps_the_style(self):
        sys.path.insert(0, str(path_of('client')))
        try:
            import thinksmart_client.app as app
        except ImportError as e:
            self.skipTest(f'client deps unavailable here ({e})')
        for style in ('classic', 'flip', 'black'):
            saved, told = [], []
            me = object.__new__(app.Client)
            me.screensaver = {'enabled': True, 'minutes': 3, 'style': style, 'night_skip': True}
            me.screen_off = {'enabled': True, 'minutes': 5}
            me._idle_lock = asyncio.Lock()
            me.screen_phase, me.screen_night, me.state = 'awake', False, 'idle'
            me.set_state = lambda *_a, **_k: None
            me.events = types.SimpleNamespace(publish=lambda *_a: None)
            me.screen = types.SimpleNamespace(set_screensaver=lambda after, rule, style: told.append((after, style)))
            with tempfile.TemporaryDirectory() as td, mock.patch.object(app.config, 'PATH', pathlib.Path(td) / 'config.json'):
                for on in (False, True):
                    got = asyncio.run(app.Client.set_screensaver(me, enabled=on))
                    saved.append(json.loads(app.config.PATH.read_text())['screensaver'])
                    self.assertEqual(got, app.normalize_screensaver({'enabled': on, 'minutes': 3, 'style': style}))
            self.assertEqual([x['style'] for x in saved], [style, style])
            self.assertEqual(told, [(0, style), (180, style)])


class Pages(unittest.TestCase):
    """5：各页面和屏保的约定。"""

    def test_01_home_keeps_dialogs_under_the_saver(self):
        h = read('home')
        self.assertIn('function setVisible(v, bySaver = false) {', h)
        self.assertIn('setVisible(parentVisible, !!d.saver)', h)
        self.assertIn("if (bySaver) syncSaverMeta({ timerAt: saverTimerAt() }); else { if ($('modal').classList.contains('show')) closeModal(); stopActiveScrClip(); }", h)
        self.assertIn('if (d.saverTick) saverTick();', h)
        ov = read('overlay')
        self.assertIn('visible: vis, saver: !vis && saverShown }', ov)
        self.assertIn('syncSubVis(matchedSub, !saverShown, true);', ov)

    def test_02_pages_that_ask_to_wait(self):
        self.assertIn("{ ts: 'sub', cmd: 'saverHold', on }", read('tutor'))
        self.assertIn('syncSaverHold();', read('tutor'))
        q = read('qq')
        self.assertIn("{ ts: 'sub', cmd: 'saverHold', on }", q)
        self.assertIn('holdSaverForQr();', q[q.index('async function startQr'):] if 'async function startQr' in q else q)
        self.assertIn("d?.ts === 'sub' && d.cmd === 'saverHold'", read('overlay'))

    def test_03_settings_names_and_snapshot(self):
        self.assertIn('data-sv-style="classic">大时钟</button>', read('v2html'))
        self.assertIn('data-sv-style="flip">翻页时钟</button>', read('v2html'))
        js = read('v2js')
        self.assertIn("if (s.status && s.status.screen_phase) {", js)
        self.assertIn("reason: 'snapshot',", js)

    def test_04_main_switch_is_called_that(self):
        h, js = read('v2html'), read('v2js')
        self.assertIn('<b>屏保总开关</b><span id="svNote"></span>', h)
        self.assertIn('id="svSwitch" role="switch" aria-checked="true" aria-label="屏保总开关"', h)
        self.assertNotIn('纯黑屏保', h)
        self.assertIn("$('svSwitch').addEventListener('click', () => sendScreensaver({ enabled: !svSetting().enabled }));", js)
        self.assertEqual(js.count('sendScreensaver({ style:'), 1, '样式只由「屏保样式」那一排改')
        self.assertNotIn('保持纯黑屏保', js)


if __name__ == '__main__':
    unittest.main()
