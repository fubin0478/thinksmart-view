#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-11 Claude r32：世界时钟重做（大数字铺满屏、各地天气、昼夜条、昼夜地图、对准整点的换算滑块）以后不能再坏的地方。

1. 页面里的计算（JavaScriptCore 里跑，不开网页）：76 个城市都有坐标；离线算的日出日落和公布值差不超过 3 分钟；极昼极夜；
   本地卡片按主页天气里的日出日落平移，拖到明天不会跳；滑块停在整刻钟、上下个整点、最多前后 12 小时、5 分钟没动自己回到现在；
   「适合联系」几个钟点的边界；现在用实况、换算到后面用逐小时预报、过去的时间没有天气；
   地图上 16 个城市的标签不重叠、不出界；1～16 个城市各用哪种排法，空格补「添加城市」。
2. 服务端 /api/home/worldclock/weather：本地那张直接用主页的天气，不另外查；别的城市按坐标查中文天气；
   半小时内再来要不重新查；查不到的 5 分钟后才再试；世界时钟插件关掉就不查；删掉的城市不再留着。
3. 页面写法：表盘没有了；大字号只给时间和气温用；昼夜地图拖起来不卡。
只用假数据，不连天气服务，不碰 /var/lib/thinksmart-* 的真实数据。"""
import asyncio
import datetime as dt
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest

sys.dont_write_bytecode = True
DEV = pathlib.Path(__file__).resolve().parent.parent


def _first(env, live, repo):
    p = pathlib.Path(os.environ.get(env) or live)
    return p if p.exists() else DEV / repo


HOME_HTML = _first('HOME_HTML', '/usr/local/share/thinksmart-home/index.html', 'home/web/index.html')
HOME_PY = _first('HOME_PY', '/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py')
BIN = _first('TS_BIN', '/usr/local/bin/thinksmart_plugins.py', 'system/bin/thinksmart_plugins.py').parent
JS = (HOME_HTML.parent / 'study_tools.js').read_text('utf-8')
CSS = (HOME_HTML.parent / 'study_tools.css').read_text('utf-8')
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
    sys.stdout.write('NOENGINE')
    sys.exit(0)
ctx = JavaScriptCore.Context()
val = ctx.evaluate(open(sys.argv[1], encoding='utf-8').read() + '\\n__out', -1)
exc = ctx.get_exception()
sys.stdout.write('JSERROR ' + exc.get_message() if exc else val.to_string())
"""

# 页面的替身：假时钟（NOW）、工具箱状态、主页的几个函数
STUB = r"""
var R = { fails: [], n: 0 };
function check(ok, msg) { R.n++; if (!ok) R.fails.push(String(msg)); }
function near(a, b, tol, msg) { check(Math.abs(a - b) <= tol, msg + '：' + a + '，应该接近 ' + b); }
var RealDate = Date, NOW = Date.UTC(2026, 11, 10, 4, 0, 0);      // 北京 2026-12-10 12:00
Date = class extends RealDate { constructor(...a) { if (a.length) super(...a); else super(NOW); } static now() { return NOW; } };
var at = (s) => new RealDate(s).getTime();
var sunTimes = null, ICO_SUN = 'sun', ICO_TWI = 'twi', ICO_MOON = 'moon';
var esc = s => String(s), wIcon = c => 'icon' + c, $ = () => null;
var stTool = { wcCities: [], wcHour12: false, wcView: 'clocks', wcManage: false, wcAt: 0, wcAtSet: 0, wcWx: {}, wcWxAt: 0 };
"""


def run_js(body):
    """页面里从城市表到卡片这一段原样拿出来跑；没有 JS 引擎返回 None"""
    i, j = JS.index('  const WC_CITIES = ['), JS.index('  function wcLearnCityWords() {')
    src = STUB + JS[i:j] + '\n' + body + '\nvar __out = JSON.stringify(R);\n'
    env = {**os.environ, 'TZ': 'Asia/Shanghai'}
    with tempfile.TemporaryDirectory(prefix='wc-js-') as d:
        f = pathlib.Path(d) / 'run.js'
        f.write_text(src, 'utf-8')
        out = 'NOENGINE'
        for py in dict.fromkeys((sys.executable, '/usr/bin/python3')):
            if out == 'NOENGINE' and py and os.path.exists(py):
                r = subprocess.run([py, '-I', '-c', GI_EVAL, str(f)], capture_output=True, text=True, timeout=120, env=env)
                out = r.stdout.strip()
        if out == 'NOENGINE' and os.path.exists(JSC_MAC):
            f.write_text(src + 'print(__out);\n', 'utf-8')
            r = subprocess.run([JSC_MAC, str(f)], capture_output=True, text=True, timeout=120, env=env)
            out = (r.stdout.strip().splitlines() or [''])[-1]
        if out == 'NOENGINE':
            return None
        if not out.startswith('{'):
            raise AssertionError((out + '\n' + r.stderr)[-3000:])
        return json.loads(out)


class Logic(unittest.TestCase):
    def js(self, body, at_least):
        r = run_js(body)
        if r is None:
            self.skipTest('没有可用的 JavaScriptCore')
        self.assertEqual(r['fails'], [])
        self.assertGreaterEqual(r['n'], at_least)

    def test_01_sunrise_sunset(self):
        # 2026-12-10 和 2026-06-21 各地公布的日出日落（当地时间）
        self.js(r"""
check(WC_CITIES.length === 76 && WC_CITIES.every(c => Array.isArray(c.ll) && Math.abs(c.ll[0]) < 66 && Math.abs(c.ll[1]) <= 180), '每个城市都要有坐标');
const day = (y, m, d) => Math.floor(RealDate.UTC(y, m - 1, d) / 86400000), hm = s => { const [h, m] = s.split(':'); return h * 60 + +m; };
for (const [tz, off, d, rise, set] of [
  ['Asia/Tokyo', 540, day(2026, 12, 10), '06:39', '16:28'], ['Europe/London', 0, day(2026, 12, 10), '07:54', '15:52'],
  ['Europe/Paris', 60, day(2026, 12, 10), '08:32', '16:54'], ['America/Los_Angeles', -480, day(2026, 12, 10), '06:47', '16:44'],
  ['Australia/Sydney', 660, day(2026, 12, 10), '05:37', '19:58'], ['Asia/Shanghai', 480, day(2026, 12, 10), '07:23', '16:50'],
  ['Europe/London', 60, day(2026, 6, 21), '04:43', '21:21'], ['Asia/Shanghai', 480, day(2026, 6, 21), '04:46', '19:46'],
  ['Atlantic/Reykjavik', 0, day(2026, 12, 10), '11:06', '15:32']]) {
  const s = wcSky(tz, d, off);
  near(s.noon - s.half, hm(rise), 3, tz + ' 日出'); near(s.noon + s.half, hm(set), 3, tz + ' 日落');
}
const ll = WC_MAP.get('Asia/Tokyo').ll.slice();
WC_MAP.get('Asia/Tokyo').ll = [78, 15]; wcSkyCache.clear();
check(wcSky('Asia/Tokyo', day(2026, 12, 21), 60).half === 0, '北极圈里冬天是极夜');
check(wcSky('Asia/Tokyo', day(2026, 6, 21), 120).half === 720, '夏天是极昼');
check(wcBandCss([wcSky('Asia/Tokyo', day(2026, 6, 21), 120)]) === 'var(--wc-day)', '极昼整条都是白天');
WC_MAP.get('Asia/Tokyo').ll = ll; wcSkyCache.clear();
const none = wcSky('Etc/GMT+3', day(2026, 12, 10), -180);
check(!none.real && none.noon === 720 && none.half === 360, '没有坐标的时区按 6 点到 18 点');
near(wcSunPos(at('2026-12-21T20:50:00Z')).dec, -23.44, .05, '冬至'); near(wcSunPos(at('2026-06-21T08:24:00Z')).dec, 23.44, .05, '夏至');
near(wcSunPos(at('2026-11-03T12:00:00Z')).lon, -4.1, .3, '十一月初世界时正午，太阳在格林尼治西边 4 度');
""", 25)

    def test_02_home_card_follows_the_home_weather(self):
        self.js(r"""
const today = wcDayNum(new Date());
sunTimes = { rise: 466, set: 1025, next: 466 };      // 主页天气：07:46 / 17:05
const a = wcSky('Asia/Shanghai', today, 480), b = wcSky('Asia/Shanghai', today + 1, 480), t = wcSky('Asia/Tokyo', today, 540);
check(a.home && Math.round(a.noon - a.half) === 466 && Math.round(a.noon + a.half) === 1025, '本地今天和主页一样');
near(b.noon - b.half, 467, 1.5, '拖到明天只差一分钟左右，不会跳回北京的日出');
check(!t.home, '别的城市照算');
sunTimes = { rise: 120, set: 300, next: 120 };
check(!wcSky('Asia/Shanghai', today, 480).home, '差得离谱的日出日落不用');
sunTimes = null;
""", 4)

    def test_device_zone_is_used_for_scrubbing_and_dst_transitions(self):
        self.js(r"""
stTool.wcServerLocalTz = 'Asia/Kathmandu';
NOW = at('2026-12-10T18:11:20Z');  // 设备 23:56，浏览器已是次日
const show = () => new RealDate(stTool.wcAt).toISOString().slice(11, 16);
wcStepHour(1);
check(show() === '18:15', '下一整点按设备时区 ' + show());
check(wcScrubText()[0] === '本地明天 00:00', wcScrubText()[0]);
stTool.wcAt = 0;
wcStepHour(-1);
check(show() === '17:15', '上一整点按设备时区 ' + show());
stTool.wcServerLocalTz = 'America/New_York';
NOW = at('2026-03-08T06:40:00Z');
stTool.wcAt = 0;
wcStepHour(1);
check(wcScrubText()[0] === '本地今天 03:00', '春季跳过不存在的 02:00');
NOW = at('2026-11-01T05:40:00Z');
stTool.wcAt = 0;
wcStepHour(1);
check(show() === '06:00' && wcScrubText()[0] === '本地今天 01:00', '秋季出现第二个 01:00');
""", 5)

    def test_03_slider(self):
        self.js(r"""
NOW = at('2026-12-10T04:07:20Z');
const show = ms => new RealDate(ms + 28800000).toISOString().slice(5, 16);
wcStepHour(1); check(show(stTool.wcAt) === '12-10T13:00', '下个整点 ' + show(stTool.wcAt));
wcStepHour(1); check(show(stTool.wcAt) === '12-10T14:00', '再下一个');
stTool.wcAt = 0; wcStepHour(-1); check(show(stTool.wcAt) === '12-10T12:00', '上个整点');
wcStepHour(-1); check(show(stTool.wcAt) === '12-10T11:00', '再上一个');
for (let i = 0; i < 40; i++) wcStepHour(1);
check(stTool.wcAt - wcBase() <= 43200000 && show(stTool.wcAt) === '12-11T00:00', '往后最多 12 小时 ' + show(stTool.wcAt));
let [a, b] = wcScrubText(); check(a === '本地明天 00:00', a); check(b === '比现在晚 11 小时 53 分钟' || b === '比现在晚 11.9 小时' || /^比现在晚 /.test(b), b);
wcSetAt(wcBase() + 43200001); check(stTool.wcAt === 0, '超出范围就当作现在');
[a, b] = wcScrubText(); check(a === '现在' && b.length > 4, a + b);
check(wcBase() % 900000 === 0 && NOW - wcBase() < 900000, '滑块的中点是刚过去的整刻钟');
""", 9)

    def test_04_call_hint_and_phase(self):
        self.js(r"""
const want = { 0: 'off', 5: 'off', 6: 'mid', 7: 'mid', 8: 'ok', 20: 'ok', 21: 'mid', 22: 'mid', 23: 'off' };
for (const h in want) check(wcCallHint(+h)[0] === want[h], h + ' 点');
const s = { noon: 720, half: 300, twi: 330 };
check(wcPhase(720, s) === 'day' && wcPhase(421, s) === 'day' && wcPhase(400, s) === 'twi' && wcPhase(1040, s) === 'twi' && wcPhase(60, s) === 'night' && wcPhase(1380, s) === 'night', '白天 / 蒙蒙亮 / 黑夜');
check(wcHm(1445) === '00:05' && wcHm(-5) === '23:55' && wcHm(780, true) === '01:00' && wcHm(0, true) === '12:00', '钟点写法');
const stops = [...wcBandCss([{ noon: 720, half: 300, twi: 330 }, { noon: 2160, half: 300, twi: 330 }]).matchAll(/(-?[\d.]+)%/g)].map(m => +m[1]);
check(stops.length === 12 && stops.every((v, i) => !i || v >= stops[i - 1]), '昼夜条的分界从左到右 ' + stops);
""", 12)

    def test_05_weather_of_the_shown_moment(self):
        self.js(r"""
const h0 = Math.floor(NOW / 3600000) * 3600, w = { now: { temp: 6, icon: '151', text: '多云' }, hours: [1, 2, 3, 4].map(k => [h0 + k * 3600, 10 + k, '100', '晴']) };
check(wcWeatherAt(w, NOW, true).temp === 6, '现在用实况');
check(wcWeatherAt(w, NOW + 2 * 3600000, false).temp === 12, '两小时后用那个钟点的预报');
check(wcWeatherAt(w, NOW + 2.4 * 3600000, false).temp === 12 && wcWeatherAt(w, NOW + 2.6 * 3600000, false).temp === 13, '取最近的整点');
check(wcWeatherAt(w, NOW - 3 * 3600000, false) === null && wcWeatherAt(w, NOW + 9 * 3600000, false) === null, '没有预报的时间不瞎写');
check(wcWeatherAt({ hours: w.hours }, NOW, true).temp === 11, '没有实况就用最近一小时的预报');
check(wcWeatherAt(undefined, NOW, true) === null, '没数据');
check(wcWeatherAt({now:{...w.now, at:NOW/1000-7201}}, NOW, true) === null, '过期实况');
check(wcDayRange({ days: { d: [22, 29] } }, 'd', 19) === '29° / 19°' && wcDayRange({ days: { d: [22, 29] } }, 'd', 31) === '31° / 22°', '最高最低要包住眼前的气温');
check(wcDayRange({ days: { d: [-16, -6] } }, 'd', -14) === '-6° / -16°' && wcDayRange({ days: {} }, 'd', 3) === '' && wcDayRange({}, 'd', 3) === '', '没有那天的预报就不写');
""", 9)

    def test_08_what_a_card_says(self):
        self.js(r"""
const el = () => ({ k: {}, cls: {}, textContent: '', innerHTML: '', style: {}, firstElementChild: { style: {} }, classList: { toggle() {} },
  querySelector(s) { return this.k[s] || (this.k[s] = el()); } });
const card = tz => { const c = el(); c.dataset = { wctz: tz }; c.cls = {}; c.classList = { toggle: (n, on) => { c.cls[n] = on; } };
  const d = new Date(stTool.wcAt || NOW); wcFillCard(c, d, t => wcCompute(d, t, stTool.wcHour12, wcDayNum(d), -d.getTimezoneOffset())); return s => {
    const node = c.k[s] || c.k['.wc-wx'].k[s];
    return node ? node.textContent : (s === 'cls' ? c.cls : undefined);
  }; };
NOW = at('2026-12-10T16:28:00Z');      // 北京 12-11 00:28
stTool.wcWx = { 'Asia/Shanghai': { city: '某市', now: { temp: -14, icon: '150', text: '晴', feels: -17, humidity: 72 }, days: { '2026-12-11': [-16, -6] } },
  'Australia/Sydney': { now: { temp: 19, icon: '150', text: '晴', feels: 18, humidity: 84 }, days: { '2026-12-11': [22, 29] } } };
let c = card('Asia/Shanghai');
check(c('.wc-hm') === '00:28' && c('.wc-diff') === '本地 · 某市' && c('.wc-rel') === '今天' && c('.wc-md') === '12月11日 周五', '本地卡片 ' + [c('.wc-hm'), c('.wc-diff'), c('.wc-rel'), c('.wc-md')]);
c = card('Australia/Sydney');
check(c('.wc-hm') === '03:28' && c('.wc-diff') === '快 3 小时' && c('.wc-utc') === 'UTC+11 · 夏令时' && c('cls').night && !c('cls').day, '悉尼 ' + [c('.wc-hm'), c('.wc-diff'), c('.wc-utc')]);
check(/^日出 05:3\d$/.test(c('.wc-rise')) && /^日落 19:5\d$/.test(c('.wc-set')) && /^白天 14 小时/.test(c('.wc-len')), [c('.wc-rise'), c('.wc-set'), c('.wc-len')]);
c = card('America/Los_Angeles');
check(c('.wc-hm') === '08:28' && c('.wc-rel') === '昨天' && c('.wc-diff') === '慢 16 小时' && c('cls').day, '洛杉矶 ' + [c('.wc-hm'), c('.wc-rel'), c('.wc-diff')]);
stTool.wcWx['Australia/Sydney'].now = {temp:19, icon:'150', text:'晴', feels:18, source:'met_no'};
c = card('Australia/Sydney');
check(c('.wc-wx-d') === '预报 · 晴' && c('.wc-wx-x') === '体感 18°', '标明预报，缺失湿度时留空');
stTool.wcWx = {}; c = card('Asia/Shanghai');
check(c('.wc-diff') === '本地时间', '没有天气时照旧');
""", 6)

    def test_06_map_labels(self):
        self.js(r"""
const ids = ['Asia/Tokyo','America/Los_Angeles','Europe/London','Europe/Paris','Asia/Shanghai','Australia/Sydney','America/New_York','America/Argentina/Buenos_Aires','Asia/Kolkata','Africa/Johannesburg','Pacific/Honolulu','Asia/Dubai','Europe/Moscow','America/Sao_Paulo','Asia/Ho_Chi_Minh','Pacific/Auckland'];
const cross = (a, b) => a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
for (const [W, H, h, per, pad] of [[1152, 440, 36, 18, 92], [720, 275, 28, 15, 70]]) {
  const pts = ids.map(tz => ({ ...wcMapXy(WC_MAP.get(tz).ll, W), w: WC_MAP.get(tz).zh.split(' / ')[0].length * per + pad, h }));
  check(pts.every(p => p.x >= 0 && p.x < W && p.y > 0 && p.y < H), '城市都在图里');
  for (const n of [2, 6, 9, 16]) {
    const out = wcPlacePins(pts.slice(0, n), W, H);
    check(out.length === n && out.every(b => b.x >= 0 && b.y >= 0 && b.x + b.w <= W && b.y + b.h <= H), W + '/' + n + ' 出界');
    const bad = []; out.forEach((a, i) => out.forEach((b, j) => { if (i < j && cross(a, b)) bad.push(ids[i] + '+' + ids[j]); }));
    check(W === 720 && n === 16 ? bad.length <= 2 : !bad.length, W + '/' + n + ' 重叠 ' + bad);
  }
}
check(WC_LAND.rows.length === WC_LAND.w * WC_LAND.h / 4 && /^[0-9a-f]+$/i.test(WC_LAND.rows), '陆地点阵长度');
const land = ll => { const c = Math.floor((((ll[1] - WC_LAND.lon) % 360) + 360) % 360 / WC_LAND.step), r = Math.floor((WC_LAND.lat - ll[0]) / WC_LAND.step), i = r * WC_LAND.w + c; return parseInt(WC_LAND.rows[i >> 2], 16) >> (3 - (i & 3)) & 1; };
check(land([35, 100]) && land([-25, 135]) && land([40, -100]) && land([-10, -55]) && land([10, 20]), '五大洲中间是陆地');
check(!land([0, -150]) && !land([-30, 80]) && !land([30, -40]), '大洋中间是海');
check(/^正午在.+ · 半夜在.+ · 北半球昼短夜长$/.test(wcMapNote(NOW)), wcMapNote(NOW));
""", 14)

    def test_07_layout_by_count(self):
        self.js(r"""
const all = WC_CITIES.map(c => c.tz), want = { 1: 'wl-1 wp-1', 2: 'wl-2 wp-2', 3: 'wl-3 wp-3', 4: 'wl-4 wp-4', 5: 'wl-6 wp-6', 6: 'wl-6 wp-6', 7: 'wl-c wp-8', 8: 'wl-c wp-8', 9: 'wl-c wp-c', 10: 'wl-c wl-s wp-c', 11: 'wl-c wl-s wp-c wp-s', 16: 'wl-c wl-s wp-c wp-s' };
for (const n in want) {
  stTool.wcCities = all.slice(0, +n);
  const h = wcGridHtml();
  check(h.startsWith('<div class="wc-grid ' + want[n] + '" id="wcGrid">'), n + ' 个城市：' + h.slice(0, 60));
  check((h.match(/<article /g) || []).length === +n, '卡片数');
  const tile = h.match(/class="wc-addtile([ lp]*)"/), gl = +n > 4 && +n % 3 !== 0, gp = +n > 4 && +n % 2 !== 0;
  check(+n >= 16 ? !tile : (tile ? tile[1].includes(' l') === gl && tile[1].includes(' p') === gp : !gl && !gp), n + ' 个城市的空格');
}
stTool.wcCities = all.slice(0, 6); stTool.wcManage = true;
const mg = wcGridHtml();
check(/class="wc-grid mg"/.test(mg) && !/wc-addtile/.test(mg) && (mg.match(/data-wcdel=/g) || []).length === 6, '整理时只有卡片和按钮');
check((mg.match(/data-wcto="0" disabled/g) || []).length === 1 && (mg.match(/data-wcdir="1"[^>]* disabled/g) || []).length === 1, '第一个不能再往前，最后一个不能再往后');
""", 30)


class Page(unittest.TestCase):
    def test_01_weather_replaced_the_dial(self):
        self.assertNotIn('wc-dial', JS + CSS)
        self.assertIn("apiGetCached('/api/home/worldclock/weather')", JS)
        self.assertIn('wIcon(n.icon)', JS)      # 和主页天气同一套图标
        self.assertIn('const wIcon = code =>', HOME_HTML.read_text('utf-8'))

    def test_02_big_sizes_only_for_time_and_temperature(self):
        css = re.sub(r'/\*.*?\*/', '', CSS, flags=re.S)
        for sel, body in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
            for px in re.findall(r'font-size:\s*(\d+)px', body):
                if int(px) > 40:
                    for one in sel.split(','):
                        self.assertRegex(one.strip(), r'\.wc-(hm|wx-t)$', px)

    def test_03_refresh_stops_with_the_page(self):
        tick = JS[JS.index('  function startWcTimer() {'):JS.index('  function wcLocalRef(')]
        self.assertIn('wcLoadWeather();', tick)
        hidden = JS[JS.index('  window.stopStudyTools = () => {'):JS.index('  window.resumeStudyTools = () => {')]
        self.assertIn('stopWcTimer();', hidden)      # 屏保、熄屏时不再每分钟去要天气
        load = JS[JS.index('  async function wcLoadWeather('):JS.index('  function wcWeatherAt(')]
        self.assertIn('!wcSyncActivePage()', load)

    def test_04_dragging_stays_smooth(self):
        # 真屏上量过：一个个圆点重画要 380 毫秒一帧；现在两张底图先画好，拖动时只叠一次
        draw = JS[JS.index('  function wcDrawMap(ms) {'):JS.index('  function wcMapNote(')]
        self.assertIn('wcMapLayers(cell, light)', draw)
        self.assertNotIn('rows[', draw, '画图时不能再一格一格贴圆点')
        self.assertGreaterEqual(JS.count('wcMapImg = null'), 4, '不看地图、离开、屏保时把底图还回去')
        self.assertIn("if (box._pic !== pic) {", JS)      # 图标没变就不重新生成
        self.assertIn('requestAnimationFrame(() => { wcRaf = 0; updateWcTimes(); })', JS)


try:
    from aiohttp.test_utils import AioHTTPTestCase
except ImportError:
    AioHTTPTestCase = None


@unittest.skipUnless(AioHTTPTestCase, '这个 Python 没装 aiohttp')
class Server(AioHTTPTestCase or unittest.TestCase):
    HDR = {'Host': '127.0.0.1:8095'}
    URL = '/api/home/worldclock/weather'

    async def get_application(self):
        self._td = tempfile.TemporaryDirectory()
        tmp = self.tmp = pathlib.Path(self._td.name)
        self._old = os.environ.get('THINKSMART_PLUGINS_FILE')
        os.environ['THINKSMART_PLUGINS_FILE'] = str(tmp / 'plugins.json')
        sys.path.insert(0, str(BIN))
        import thinksmart_plugins
        self.plugins = thinksmart_plugins
        self._forget_plugins()
        spec = importlib.util.spec_from_file_location('ts_home_wcwx_test', str(HOME_PY))
        m = self.m = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = m
        spec.loader.exec_module(m)
        m.STATE, m.MSG_PATH, m.CONFIG_PATH = tmp, tmp / 'messages.json', tmp / 'home.json'
        # The home-weather fixture belongs to Shanghai regardless of the host clock.
        from zoneinfo import ZoneInfo
        m.LOCAL_TZ = ZoneInfo('Asia/Shanghai')
        m.weather_credentials = lambda *_a: ('weather.invalid', 'k')

        async def offline_fallback(*args, **kwargs):
            raise ConnectionError('weather fallback offline in fixture')

        m.Weather._om_get_json = offline_fallback
        self.calls, self.bad, self.home_calls, self.home_at = [], set(), 0, int(time.time())      # 「取到的时刻」固定住：两次请求正好跨秒时，内容也得一样
        case = self

        async def fake_get(_self, _sess, _host, _key, path, params=None):
            case.calls.append((path, dict(params or {})))
            if (params or {}).get('location') in case.bad:
                raise ConnectionError('down')
            await asyncio.sleep(0)
            h0 = int(time.time()) // 3600 * 3600
            iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone(dt.timedelta(hours=9))).isoformat(timespec='minutes')
            return {'forecast:current': {'now': {'temp': '6', 'feelsLike': '3', 'icon': '151', 'text': '多云', 'humidity': '97'}},
                    'forecast:hourly': {'hourly': [{'fxTime': iso(h0 + 3600 * (k + 1)), 'temp': str(7 + k), 'icon': '100', 'text': '晴'} for k in range(24)] + [{'fxTime': 'x'}]},
                    'forecast:daily3': {'daily': [{'fxDate': '2026-12-11', 'tempMin': '-9', 'tempMax': '14'}, {'fxDate': '2026-12-12', 'tempMin': '', 'tempMax': '1'}]}}[path]

        async def fake_home(_self, _sess, force=False, city=None):
            case.home_calls += 1
            at = case.home_at
            hm = dt.datetime.fromtimestamp(at // 3600 * 3600 + 3600, m.LOCAL_TZ).strftime('%H:%M')
            return {'ok': True, 'city': '某市', 'updated': at, 'now': {'temp': '-14', 'feels': '-17', 'icon': '150', 'text': '晴', 'humidity': '72'},
                    'hourly': [{'time': hm, 'temp': '-15', 'icon': '150', 'text': '晴'}, {'time': 'later', 'temp': '-16', 'icon': '150', 'text': '晴'}],
                    'daily': [{'date': '2026-12-11', 'min': '-17', 'max': '-6'}]}, 1
        m.Weather._get, m.Weather.get_detail_with_seq = fake_get, fake_home
        return m.make_app(m.Inbox(tmp / 'messages.json'), m.CountdownStore(tmp / 'countdowns.json'))

    def _forget_plugins(self):
        self.plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self._forget_plugins()
        if self._old is None:
            os.environ.pop('THINKSMART_PLUGINS_FILE', None)
        else:
            os.environ['THINKSMART_PLUGINS_FILE'] = self._old
        self._td.cleanup()

    async def set_cities(self, *cities):
        r = await self.client.post('/api/home/worldclock', headers=self.HDR, json={'action': 'set_cities', 'cities': list(cities)})
        self.assertEqual(r.status, 200)

    async def test_weather(self):
        await self.set_cities('Asia/Tokyo', 'Asia/Shanghai', 'Asia/Kolkata', 'Europe/London')
        self.calls.clear()
        r = await self.client.get(self.URL, headers=self.HDR)
        j, etag = await r.json(), r.headers.get('ETag')
        self.assertTrue(j['ok'] and j['on'])
        self.assertEqual(set(j['items']), {'Asia/Tokyo', 'Asia/Shanghai', 'Asia/Kolkata', 'Europe/London'})
        # 本地那张是主页的天气：不按坐标另外查
        home = j['items']['Asia/Shanghai']
        self.assertEqual((home['now']['temp'], home['now']['feels'], home['days']), (-14, -17, {'2026-12-11': [-17, -6]}))
        self.assertEqual([h[1] for h in home['hours']], [-15, -16])
        self.assertEqual(home['city'], '某市', '本地那张要写明是哪个城市的天气')
        self.assertFalse([tz for tz, it in j['items'].items() if tz != 'Asia/Shanghai' and 'city' in it])
        self.assertEqual(home['hours'][0][0] % 3600, 0)
        self.assertTrue(0 < home['hours'][0][0] - time.time() <= 3600)
        self.assertEqual(self.home_calls, 1)
        # 别的城市：经度在前，中文；三样一起查
        where = {p['location'] for _path, p in self.calls}
        self.assertEqual(len(where), 3)
        self.assertIn('77.21,28.61', where)      # 页面上写的是新德里，不是时区表里的加尔各答
        self.assertTrue(all(p['lang'] == 'zh' for _path, p in self.calls))
        self.assertEqual(len(self.calls), 9)
        tokyo = j['items']['Asia/Tokyo']
        self.assertEqual((tokyo['now']['temp'], tokyo['now']['text'], tokyo['now']['feels']), (6, '多云', 3))
        self.assertEqual((len(tokyo['hours']), tokyo['hours'][0][1:], tokyo['days']), (24, [7, '100', '晴'], {'2026-12-11': [-9, 14]}))
        # 马上再要：不重新查；内容没变给 304
        r = await self.client.get(self.URL, headers={**self.HDR, 'If-None-Match': etag})
        self.assertEqual((r.status, len(self.calls)), (304, 9))

    async def test_failures_and_plugin_switch(self):
        lat, lon = 35 + 39 / 60 + 0, 139 + 44 / 60
        self.bad.add(f'{lon:.2f},{lat:.2f}')
        await self.set_cities('Asia/Tokyo', 'Europe/Paris')
        for _ in range(3):
            j = await (await self.client.get(self.URL, headers=self.HDR)).json()
        self.assertEqual(set(j['items']), {'Europe/Paris'})
        self.assertEqual(len(self.calls), 6, '查不到的城市 5 分钟后才再试')
        self.assertEqual(self.home_calls, 0, '本地不在名单里就不用主页的天气')
        # 删掉的城市不再给
        await self.set_cities('Europe/London')
        j = await (await self.client.get(self.URL, headers=self.HDR)).json()
        self.assertEqual(set(j['items']), {'Europe/London'})
        # 世界时钟插件关掉：新加的城市也不查，什么都不给（天气是桌面常驻的，没有自己的开关）
        n = len(self.calls)
        await self.set_cities('Europe/London', 'Asia/Seoul')
        (self.tmp / 'plugins.json').write_text(json.dumps({'version': 2, 'plugins': {'worldclock': False}}), 'utf-8')
        self._forget_plugins()
        j = await (await self.client.get(self.URL, headers=self.HDR)).json()
        self.assertEqual((j, len(self.calls)), ({'ok': True, 'on': False, 'items': {}}, n))

    async def test_every_city_has_a_place(self):
        tzs = re.findall(r"\{ tz: '([^']+)'", JS)
        ll = {k: (float(a), float(b)) for k, a, b in re.findall(r"\{ tz: '([^']+)'[^\n]*?ll: \[([-\d.]+), ([-\d.]+)\]", JS)}
        self.assertEqual((len(tzs), len(ll)), (76, 76))
        for i in range(0, len(tzs), 16):
            self.calls.clear()
            await self.set_cities(*tzs[i:i + 16])
            j = await (await self.client.get(self.URL, headers=self.HDR)).json()
            self.assertEqual(set(j['items']), set(tzs[i:i + 16]))
            got = {tuple(map(float, reversed(p['location'].split(',')))) for path, p in self.calls if path == 'forecast:current'}
            for tz in tzs[i:i + 16]:
                if tz != 'Asia/Shanghai':
                    self.assertTrue(any(abs(a - ll[tz][0]) < .6 and abs(b - ll[tz][1]) < .7 for a, b in got), f'{tz} 查天气的地方和页面上的不是一处')


if __name__ == '__main__':
    unittest.main()
