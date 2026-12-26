#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-23 Claude（r108）：页面这一半——主页、学习工具箱、手机留言页、设置页、响铃画面。

天气 「今天」按日期认，断网过了零点不把昨天的预报当今天；预警在竖版「接下来」、画报和小伙伴主题里都能点开
闹铃 列表上的「还有多久」自己走；错过的说清楚是哪天哪一条
留言 一天之内的在前，接着是没到点的提醒；手机上提醒再多也挤不掉刚说的话
课表 「明日」跳过放假的日子；调休的周末提醒看学校通知
计算器 两份核心一样；接着算不丢位数；弧度的 sin(π) 是 0；大数不乱凑分数
汇率 几十万亿也写得全；内置的参考价要说明白
时钟 浏览器给的旧时区名换成正式名；默认名单两边一样
潮汐 大屏在多伦多，「今天」还是站点当地的今天；过了零点回到今天
设置 带 hidden 的行真的不显示；服务起来以后自己读回来；装更新时不关机不重启；在后台存的大数点一下只退一格

页面里的函数取出来用 JS 引擎跑，时间是拨出来的；不开浏览器，不碰在跑的服务。
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys
import types
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from test_r101_photo_frame_claude_20261222 import fn, run_js  # noqa: E402

DEV = HERE.parent
IN_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()
WEB2 = Path('/opt/thinksmart/client/current/web/v2')
PATHS = {
    'home': ('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html'),
    'tools': ('/usr/local/share/thinksmart-home/study_tools.js', 'home/web/study_tools.js'),
    'tools_css': ('/usr/local/share/thinksmart-home/study_tools.css', 'home/web/study_tools.css'),
    'gallery': ('/usr/local/share/thinksmart-home/gallery.js', 'home/web/gallery.js'),
    'buddy': ('/usr/local/share/thinksmart-home/buddy.js', 'home/web/buddy.js'),
    'tutor': ('/usr/local/share/thinksmart-tutor/index.html', 'tutor/web/index.html'),
    'service': ('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py'),
    'phone': ('/usr/local/bin/thinksmart-intercom.py', 'intercom/thinksmart-intercom.py'),
    'kiosk': ('/usr/local/bin/thinksmart-kiosk.py', 'kiosk/thinksmart-kiosk.py'),
    'net': ('/opt/thinksmart/client/current/thinksmart_client/net_ctl.py', 'xiaozhi-client/thinksmart_client/net_ctl.py'),
    'html': (str(WEB2 / 'index.html'), 'xiaozhi-client/web/v2/index.html'),
    'app': (str(WEB2 / 'app.js'), 'xiaozhi-client/web/v2/app.js'),
    'css': (str(WEB2 / 'app.css'), 'xiaozhi-client/web/v2/app.css'),
    'set': (str(WEB2 / 'settings.js'), 'xiaozhi-client/web/v2/settings.js'),
}


def read(key, _seen={}):
    if key not in _seen:
        live, repo = PATHS[key]
        _seen[key] = (DEV / repo if IN_REPO else Path(live)).read_text('utf-8')
    return _seen[key]


def line(src, start):
    """The one line that begins with start (any indentation)."""
    hit = [ln.strip() for ln in src.splitlines() if ln.strip().startswith(start)]
    assert len(hit) == 1, (start, len(hit))
    return hit[0]


def between(src, a, b):
    i = src.index(a)
    return src[i:src.index(b, i)]


# at('2026-12-24 00:10') sets the page's clock (the engine runs on the zone of self.zone)
CLOCK = """
const RealDate = Date; let NOW = 0;
globalThis.Date = class extends RealDate { constructor(...a) { if (a.length) super(...a); else super(NOW); } static now() { return NOW; } };
const at = s => { NOW = new RealDate(s.replace(' ', 'T') + ':00').getTime(); return NOW / 1000; };
const pad = n => String(n).padStart(2, '0'), esc = s => String(s == null ? '' : s);
globalThis.setTimeout = globalThis.setTimeout || (() => 0); globalThis.clearTimeout = globalThis.clearTimeout || (() => {});
"""


class Page(unittest.TestCase):
    zone = 'Asia/Shanghai'

    def js(self, src):
        with mock.patch.dict(os.environ, {'TZ': self.zone}):
            return run_js(self, CLOCK + src)


class WeatherTests(Page):
    def code(self):
        h = read('home')
        return ''.join(line(h, s) + '\n' for s in ("const DAYN = ", "const WEEK_S = ", 'const wxTzFmt = ', 'const wxOld = ')) \
            + '\n'.join(fn(h, n) for n in ('wxToday', 'wxDays', 'wxDayDiff', 'wxAtTxt', 'fmtDayLabel')) + '\n'

    def test_today_is_found_by_its_date(self):
        got = self.js(self.code() + """
          const w = { tz: 'Asia/Shanghai', daily: ['2026-12-23', '2026-12-24', '2026-12-25', '2026-12-26', '2026-12-27'].map(date => ({ date })) };
          const names = x => wxDays(x).map((d, i) => fmtDayLabel(d.date, i, x.tz)).join(' ');
          at('2026-12-23 23:50'); const a = names(w);
          at('2026-12-24 00:10'); const b = names(w), one = fmtDayLabel('2026-12-23', 0, w.tz);       // no new forecast since
          at('2026-12-24 08:00'); const c = names({ ...w, tz: 'America/New_York' });                    // it is still the 23rd there
          at('2027-01-09 08:00'); const d = wxDays(w).length;                                           // expired days cannot drive the sun band or the forecast
          globalThis.out = [a, b, one, c, d];
        """)
        self.assertEqual(got, ['今天 明天 后天 周六 周日', '今天 明天 后天 周日', '昨天', '今天 明天 后天 周六 周日', 0])

    def test_city_midnight_refreshes_once_and_preserves_the_other_timezone(self):
        h = read('home')
        got = self.js(self.code() + fn(h, 'wxNewDay') + fn(h, 'wpNeedsDetail') + """
          const lastWeatherBase={tz:'Asia/Shanghai'}, page={tz:'America/Toronto'}, wpCurCity='多伦多';
          const wpOpen=()=>true, curWpDetail=()=>page, setSunTimes=()=>{}, elapsedSince=()=>60;
          const paintWxDays=w=>wxHomeDay=wxToday(w.tz), renderWeatherPage=()=>wpLocalDay=wxToday(page.tz);
          const req=[], refreshWeather=f=>req.push(['主城', f]), loadWeatherDetail=(f,c)=>req.push([c,f]);
          const updated=at('2026-12-23 23:59');
          let wxHomeDay=wxToday(lastWeatherBase.tz), wpLocalDay=wxToday(page.tz);
          at('2026-12-24 00:00'); wxNewDay(); wxNewDay();
          const needs=tz=>wpNeedsDetail({data:{updated,tz}, at:1, day:'2026-12-23'},300);
          globalThis.out=[needs(lastWeatherBase.tz),needs(page.tz),req.slice()];
          at('2026-12-24 13:00'); wxNewDay(); wxNewDay();
          globalThis.out.push(req);
        """)
        self.assertEqual(got, [True, False, [['主城', False]], [['主城', False], ['多伦多', False]]])

    def test_summary_cannot_steal_a_voice_city_and_removed_tabs_return_home(self):
        h = read('home')
        code = between(h, 'const WP_EXTRA_CITIES = ', 'function renderWpCityTabs()')
        got = self.js(self.code() + code + fn(h, 'loadWeather') + """
          const $=()=>({classList:{toggle(){}}}), noop=()=>{}, wpOpen=()=>true;
          const paintWxAlert=noop, setSunTimes=noop, refreshHomeThemes=noop, setDisp=noop, setText=noop,
                renderWpCityTabs=noop, renderWeatherPage=noop, renderRain=noop, paintWxDays=noop,
                syncWeatherTimer=noop, closeModal=noop, selectWpCity=c=>wpCurCity=c;
          const w={ok:true,city:'北京',cities:['北京','上海'],updated:at('2026-12-24 10:00')};
          const apiCached=async()=>({data:w,unchanged:true}), weatherFailed=()=>{throw Error('failed')};
          wpCurCity='赤峰'; loadWeather._warmed=true; weatherDomSig='cached';
          loadWeather().then(()=>{
            globalThis.out=[wpCurCity];
            wpCurCity='上海'; resetWeatherView('北京',['北京','上海','天津']);
            globalThis.out.push(wpCurCity);
            resetWeatherView('北京',['北京','天津']);
            globalThis.out.push(wpCurCity, wpCities.slice());
          });
        """)
        self.assertEqual(got, ['赤峰', '上海', '北京', ['北京', '天津']])

    def test_open_page_reloads_detail_once_after_summary_switch(self):
        h = read('home')
        code = between(h, 'const WP_EXTRA_CITIES = ', 'function renderWpCityTabs()')
        got = self.js(self.code() + code + fn(h, 'loadWeather') + """
          const $=()=>({classList:{toggle(){}}}), noop=()=>{}, wpOpen=()=>true;
          const paintWxAlert=noop, setSunTimes=noop, refreshHomeThemes=noop, setDisp=noop, setText=noop,
                renderWpCityTabs=noop, renderWeatherPage=noop, renderRain=noop, paintWxDays=noop,
                syncWeatherTimer=noop, etagCache=new Map();
          const updated=at('2026-12-24 10:00');
          const w={ok:true, city:'北京', cities:['北京','上海'], updated, source:'met_no'};
          const apiCached=async()=>({data:w,unchanged:true}), weatherFailed=()=>{throw Error('failed')};
          const calls=[], loadWeatherDetail=(force, city)=>calls.push([force,city]);
          loadWeather._warmed=true; weatherDomSig='cached';
          const seed=()=>weatherCityMap.set('北京',{data:{...w,source:'qweather'}});
          seed();
          loadWeather().then(async()=>{
            seed(); weatherDetailBusy=true; await loadWeather();
            seed(); weatherDetailBusy=false; wpCurCity='上海'; await loadWeather();
            globalThis.out=calls;
          });
        """)
        self.assertEqual(got, [[False, '北京']])

    def test_model_conditions_are_labeled_on_the_home_screen(self):
        got = self.js(fn(read('home'), 'wxCondition') + """
          globalThis.out = ['qweather', 'open_meteo_fallback', 'met_no', 'seven_timer'].map(
            source => wxCondition({source, now: {text: '晴'}}));
        """)
        self.assertEqual(got, ['晴', '晴', '预报 · 晴', '预报 · 晴'])

    def test_an_old_reading_shows_its_day(self):
        got = self.js(self.code() + "at('2026-12-24 08:00'); globalThis.out = [wxAtTxt(at('2026-12-24 00:41')), 0, 0]; const t = at('2026-12-23 23:10');"
                      " at('2026-12-24 08:00'); globalThis.out[1] = wxAtTxt(t); globalThis.out[2] = [wxOld(t), wxOld(NOW / 1000 - 60), wxOld(NOW / 1000 + 600)];")
        self.assertEqual(got, ['00:41', '12/23 23:10', [True, False, True]])

    def test_cancel_without_a_chinese_headline_and_international_severity(self):
        h = read('home')
        start = h.index('const alLifted = a =>')
        code = h[start:h.index("const alBtn = $('wpAlertBtn');", start)]
        got = self.js("""
          const d = {alerts:[{color:'blue', title:'低'}, {color:'extreme', title:'高'},
                {color:'red', title:'大风预警', lifted:true}]};
        """ + code + 'globalThis.out = alerts.map(alShort);')
        self.assertEqual(got, ['高', '低', '已解除 · 大风预警'])

    def test_a_warning_can_be_opened_everywhere(self):
        h = read('home')
        self.assertIn("if (go === 'weather') return openWxAlert();", h)
        self.assertRegex(h, r'id="wAlert"')
        for theme in ('gallery', 'buddy'):
            self.assertIn('openWxAlert()', read(theme), theme)
        got = self.js("""
          let lastWeatherBase = { alert: { short: '暴雪红色预警', type: '暴雪', color: 'red', n: 1 } }, off = new Set(), homeThemeState = { active: 'classic' };
          const $ = () => ({ classList: { contains: () => false } });
          const st = { alarms: [{ kind: 'alarm', label: '起床', at: 0 }], messages: { recent: [] } }, upComing = [], upDays = n => `${n} 天后`, pluginOn = k => !off.has(k);
          const fmtAt = () => '', upWhen = () => '';
        """ + line(h, 'const wxAlert = ') + '\n' + self.calls(fn(h, 'upItems')) + """
          at('2026-12-24 06:00'); st.alarms[0].at = NOW / 1000 + 3600;
          const a = upItems().map(x => [x.k, x.go, x.title]); off.add('weather'); const b = upItems().map(x => x.k);
          off.clear(); homeThemeState.active = 'vista';
          globalThis.out = [a, b, upItems().map(x => x.k)];
        """)
        self.assertEqual(got[0][0], ['wxa', 'weather', '暴雪预警'])
        self.assertEqual([x[0] for x in got[0]], ['wxa', 'alarm'])
        self.assertEqual(got[1], ['alarm'])
        self.assertEqual(got[2], ['alarm'], '窗景把预警写在照片上的天气下面，「接下来」不再重复')

    @staticmethod
    def calls(src):
        """src with stand-ins in front for the helpers that it only uses to write a line of text."""
        known = {'upItems', 'wxAlert', 'pluginOn', 'upDays', 'Number', 'String', 'if', 'for', 'eod', 'esc', 'pad'}
        names = {n for n in re.findall(r'(?<![.\w$])([a-zA-Z_$][\w$]*)\(', src)} - known
        return ''.join(f"globalThis.{n} = globalThis.{n} || (() => '');\n" for n in sorted(names)) + src

    def test_rain_uses_now_not_time_when_page_first_opened(self):
        h = read('home')
        got = self.js(fn(h, 'rainWindow') + """
          let wpCurCity = '北京';
          const homeCityName = () => '北京', now = at('2026-12-24 23:50');
          const points = Array.from({length:24}, (_,i)=>({ts:now+i*300, mm:i===3 ? 0.2 : 0, type:'snow'}));
          const d = {tz:'Asia/Shanghai', rain:{city:wpCurCity, updated:now, points}};
          const label = t => rainWindow(d, now+t)?.label || null;
          globalThis.out = [label(0), label(900), label(1200), label(1801)];
          wpCurCity = '天津';
          globalThis.out.push(label(0));
        """)
        self.assertEqual(got, ['明天 00:05 起有降雪', '当前有降雪', '预计无降水', None, None])

    def test_two_digits_below_zero_fit_the_header(self):
        """-13° pushed its box under 「最高 / 最低」 on the landscape page; long names were cut although there was room."""
        h = read('home')
        for rule in ('.wp-now-l { display: flex; align-items: center; gap: 10px; flex: none; }', '.wp-temp.long { font-size: 76px; }',
                     'flex: 1 1 0; min-width: 0; text-align: right; }', 'flex-wrap: wrap; gap: 2px 10px; max-width: 100%; }'):
            self.assertIn(rule, h)
        self.assertRegex(h, r'\.wp-hpop \{[^}]*max-width: 76px; overflow: hidden; text-overflow: ellipsis; \}')
        part = between(h, "  const hiLo = [];", "  const idxs = ")
        got = self.js(line(h, 'const wxOld = ') + """
          const out = {}, $ = id => id, setText = (id, t) => { out[id] = t; };
          const run = (portrait, d0, n, active='classic', forecastOnly=false, age=0) => {
            const d = { updated: Date.now() / 1000 - age };
            const homeThemeState = { active }, orientPortraitMql = { matches: portrait };
        """ + part + """
            return out.wpHiLo; };
          globalThis.out = [run(false, { max: '-20', min: '-28' }, { feels: '-31' }), run(true, { max: '-20', min: '-28' }, { feels: '-31' }), run(false, {}, { feels: '-31' }), run(false, {}, {}),
            run(true, {max:'-13', min:'-22'}, {temp:'-20', feels:'-25'}, 'vista'), run(false, {}, {}, 'classic', true), run(false, {}, {}, 'classic', false, 7200)];
        """)
        self.assertEqual(got, ['最高 -20° · 最低 -28°', '最高 -20° · 最低 -28° · 体感 -31°', '体感 -31°', '实时天气', '最高 -13° · 最低 -22°', '天气预报', '上次天气'])


class SoundTests(Page):
    def test_the_badge_of_the_second_layer_leaves_the_icon_free(self):
        h = read('home')
        self.assertIn('.ta-sc.lay svg { transform: translateX(-23px); }', h)
        self.assertRegex(h, r'\.ta-sc\.lay::after \{ content: "叠加"; position: absolute; top: 15px; left: calc\(50% - 5px\);')
        self.assertNotIn('.tp-amb .ta-sc.lay::after { top: 5px; right: 6px;', h)


class AlarmTests(Page):
    def test_the_time_left_runs_by_itself(self):
        got = self.js(fn(read('home'), 'alInTxt') + """
          at('2026-12-23 08:00'); const n = NOW / 1000;
          globalThis.out = [alInTxt(n + 86400 + 3600 + 60, 'alarm'), alInTxt(n + 4 * 60 + 5, 'alarm'), alInTxt(n + 20 * 60 + 5, 'alarm'), alInTxt(n + 20 * 60 + 5, 'timer'), alInTxt(n + 9, 'timer'), alInTxt(n - 1, 'alarm')];
        """)
        self.assertEqual(got, ['1 天 1 小时 1 分钟后', '4 分钟 5 秒后', '20 分钟后', '20 分钟 5 秒后', '9 秒后', '到点了'])

    def test_what_was_missed(self):
        got = self.js(fn(read('home'), 'alMissedTxt') + """
          const y = at('2026-12-22 07:00'), t = at('2026-12-23 07:00'), o = at('2026-12-01 21:00'); at('2026-12-23 09:00');
          globalThis.out = [alMissedTxt([{ at: y, label: '起床' }, {}]), alMissedTxt([{ at: t, kind: 'alarm', why: 'off' }]), alMissedTxt([{ at: o, kind: 'timer' }])];
        """)
        self.assertEqual(got, ['错过 昨天 07:00 起床 等 2 条', '错过 07:00 闹钟（当时没开机）', '错过 12月1日 21:00 倒计时'])

    def test_the_ringing_screen_knows_a_medicine(self):
        a = read('app')
        got = self.js("""
          const E = {}, $ = id => E[id] = E[id] || { style: {}, cls: {}, classList: { toggle(c, on) { E[id].cls[c] = !!on; } } };
          const ui = { alarms: {} };
        """ + fn(a, 'renderRing') + """
          const show = items => { ui.alarms.ringing = { items }; renderRing(); return [E.ringKind.textContent, E.ringLabel.textContent, E.ringTaken.style.display, E.ringHint.textContent, E.ringSnooze.textContent]; };
          globalThis.out = [show([{ kind: 'alarm', type: '闹钟', label: '起床' }]), show([{ kind: 'alarm', type: '闹钟', label: '吃药提醒 · 甲 乙药' }, { kind: 'alarm', type: '闹钟', label: '吃药提醒 · 丙 丁药' }])];
        """)
        self.assertEqual(got[0], ['闹钟', '起床', 'none', '也可以喊「你好小智」停下', '再睡 10 分钟'])
        self.assertEqual(got[1], ['吃药提醒', '甲 乙药\n丙 丁药', '', '也可以说「你好小智，药吃过了」', '10 分钟后再响'])
        self.assertIn('id="ringTaken"', read('html'))

    def test_many_names_never_push_the_buttons_off_the_ringing_screen(self):
        got = self.js("""
          const E = {}, $ = id => E[id] = E[id] || { style: {}, cls: {}, classList: { toggle(c, on) { E[id].cls[c] = !!on; } } };
          const ui = { alarms: {} };
        """ + fn(read('app'), 'renderRing') + """
          const show = names => { ui.alarms.ringing = { items: names.map(label => ({ kind: 'reminder', type: '提醒', label })) }; renderRing(); return [E.ringLabel.textContent.split('\\n').length, !!E.ringLabel.cls.many, !!E.ring.cls.full]; };
          const long = '一'.repeat(60);
          globalThis.out = [show([long]), show(['起床', '喝水']), show([long, long, long]), show(Array(10).fill('记得喝水')), E.ringLabel.textContent.split('\\n').pop()];
        """)
        self.assertEqual(got, [[1, False, False], [1, False, False], [3, True, True], [8, True, True], '还有 3 条'])
        css = read('css')
        self.assertIn('.ring > * { flex: none; } .ring > .ring-label { flex: 0 1 auto; min-height: 0; overflow: hidden; }', css)
        self.assertIn('html:not(.ts-portrait) .ring.full .ring-bell { display: none; }', css)

    def test_long_names_and_repeats_are_shown_in_full(self):
        h = read('home')
        got = self.js("""
          let alDelArmed = null, alEditId = null; const alInTxt = () => '1 小时后', fmtAlRowHm = () => '07:00'; at('2026-12-23 06:00');
        """ + fn(h, 'renderAlarmListHtml') + """
          const html = renderAlarmListHtml({ items: [{ id: 1, kind: 'alarm', type: '闹钟', label: '起床', at: NOW / 1000 + 3600, repeat: '每周一、周二、周三、周四、周六、周日（下次明天）' }] });
          globalThis.out = html.match(/al-sub num">([^<]*)</)[1];
        """)
        self.assertEqual(got, '每周一、二、三、四、六、日 · ')
        self.assertRegex(h, r'\.al-lbl \{[^}]*-webkit-line-clamp: 3;')
        self.assertNotRegex(h, r'\.al-sub \{[^}]*nowrap')
        self.assertRegex(h, r'\.al-banner button \{[^}]*white-space: nowrap;')


class MedicineTests(Page):
    def test_a_time_that_was_over_when_it_was_set_does_not_wait_to_ring(self):
        h = read('home')
        got = self.js("""
          const ckFamilyMembers = () => ['甲'], ckWhoCls = () => '', ckCycText = () => '每天'; let ckFilterWho = '', ckDelArmed = null, ckUndoArmed = null, ckEditId = null, ckOrder = null;
          at('2026-12-23 09:00');
        """ + '\n'.join(fn(h, n) for n in ('ckMinOf', 'ckRankSort', 'ckOrderedItems', 'renderCheckinListHtml')) + """
          const it = (id, ...times) => ({ id, title: id, who: '甲', cyc: 'daily', day_badge: '每天', active_today: true, enabled: true, times });
          const d = { items: [it('tomorrow', '07:00', '08:00'), it('done', '08:50'), it('new', '08:00', '20:00'), it('due', '09:00')], today_log: { 'done|08:50': '08:51' },
            due_map: { 'due|09:00': true }, off_today: ['tomorrow|07:00', 'tomorrow|08:00', 'new|08:00'] };
          globalThis.out = [ckRankSort(d).map(x => x.id), [...renderCheckinListHtml({ ...d, items: d.items.slice(2) }).matchAll(/<b class="num">([0-9:]+)<\\/b><span>(.*?)<\\/span>/g)].map(m => m[1] + m[2])];
        """)
        self.assertEqual(got, [['due', 'new', 'done', 'tomorrow'], ['09:00到点待吃', '08:00今天已过', '20:00待响铃']])

    def test_the_whole_name_of_a_medicine_can_be_read(self):
        h = read('home')
        got = self.js("""
          const ckFamilyMembers = () => ['甲'], ckWhoCls = () => '', ckCycText = () => '每天'; let ckFilterWho = '', ckDelArmed = null, ckUndoArmed = null, ckEditId = null, ckOrder = null;
          at('2026-12-23 09:00');
        """ + '\n'.join(fn(h, n) for n in ('ckMinOf', 'ckRankSort', 'ckOrderedItems', 'renderCheckinListHtml')) + """
          const head = title => renderCheckinListHtml({ items: [{ id: title, title, who: '甲', cyc: 'daily', day_badge: '每天', active_today: true, enabled: true, times: ['20:00'] }], today_log: {} }).match(/class="(ck-hd[^"]*)"/)[1];
          globalThis.out = ['维生素', '甲乙丙丁戊己庚辛', '甲乙丙丁戊己庚辛壬癸', 'Vitamin D3'].map(head);
        """)
        self.assertEqual(got, ['ck-hd', 'ck-hd long', 'ck-hd long xlong', 'ck-hd'])
        self.assertIn('.ck-hd.xlong .ck-title { order: 1; flex: 1 0 100%; max-width: none; white-space: normal; }', h)


class MessageTests(Page):
    MS = """
      const now = at('2026-12-23 12:00'), H = 3600;
      const ms = [
        { id: 'week', at: now - 7 * 24 * H, read_at: 1, source: 'phone', text: 'x' }, { id: 'late', at: now - H, due: now + 5 * H, source: 'screen', text: 'x' },
        { id: 'soon', at: now - 9 * 24 * H, due: now + H, source: 'phone', text: 'x' }, { id: 'old-unread', at: now - 3 * 24 * H, source: 'phone', text: 'x' },
        { id: 'fresh', at: now - 60, read_at: 1, source: 'phone', text: 'x' }, { id: 'said', at: now - 30, source: 'screen', text: 'x' }];
    """

    def test_the_order_on_the_screen(self):
        h = read('home')
        got = self.js(self.MS + """
          const svg = () => '', msgWhoLbl = () => '', relTime = () => '刚刚', scrPlayId = null, MSG_RECALL_SEC = 120, msgRepeatLbl = () => '';
        """ + fn(h, 'renderMessagesHtml').replace('return ms.map(m => {', 'globalThis.out = ms.map(m => m.id); return ms.map(m => {', 1) + '\nrenderMessagesHtml(ms);')
        self.assertEqual(got, ['old-unread', 'fresh', 'said', 'soon', 'late', 'week'])
        # the card of the portrait home page: the next reminder has a line of its own
        self.assertIn("'st-pend', 'st-unread', 'st-cd'", h)
        self.assertIn('#side.st-pend .s-meta { display: block; }', h.replace('#side.st-unread .s-meta, #side.st-cd .s-meta, ', ''))

    def test_reminders_do_not_push_out_what_was_said(self):
        got = self.js("""
          let msgManage = false;
          const now = at('2026-12-23 12:00'), msgListCache = [];
          for (let i = 0; i < 9; i++) msgListCache.push({ id: 'r' + i, due: now + (9 - i) * 60 });
          for (let i = 0; i < 9; i++) msgListCache.push({ id: 'm' + i });
        """ + fn(read('phone'), 'msgShown') + "\nconst a = msgShown().map(m => m.id).join(' '); msgManage = true; globalThis.out = [a, msgShown().length];")
        self.assertEqual(got, ['m0 m1 m2 m3 m4 m5 r8 r7 r6 r5 r4 r3', 18])

    def test_a_picked_date_and_once_a_month(self):
        p = read('phone')
        got = self.js("""
          const E = { msgDay: { value: '0' }, msgDate: { value: '' }, msgRepeat: { value: '' } }, $ = id => E[id];
          const devParts = () => ({ y: 2026, mo: 11, d: 30, h: 9, mi: 0 });
        """ + fn(p, 'msgDayOff') + fn(p, 'msgRepeatPick') + """
          const out = [];
          E.msgDay.value = '2'; out.push(msgDayOff());
          E.msgDay.value = 'pick'; out.push(msgDayOff()); E.msgDate.value = '2027-03-01'; out.push(msgDayOff());
          E.msgRepeat.value = 'monthly'; out.push(msgRepeatPick()); E.msgRepeat.value = 'w3'; out.push(msgRepeatPick()); E.msgRepeat.value = ''; out.push(msgRepeatPick());
          globalThis.out = out;
        """)
        self.assertEqual(got, [2, None, 61, {'repeat': 'monthly', 'days': [1]}, {'repeat': 'weekly', 'days': [3]}, None])


class CountdownTests(Page):
    def test_the_lunar_template_starts_from_todays_lunar_date(self):
        h = read('home')
        self.assertIn("const fromToday = !!(item && item._preset && cal === 'lunar');", h)
        self.assertIn("if (fromToday) switchCalendar('lunar'); else refreshEditorUi();", h)
        self.assertIn("sub.length > 3 ? ' cd-n4' : ''", h)

    def test_the_list_shows_the_rule_of_a_lunar_day(self):
        """The 30th of the last month falls on the 29th in a short year: the list says what was set."""
        h = read('home')
        got = self.js('const it = { rule_label: \'农历腊月三十\' }, no = {};\nconst f = it => ' + re.search(r"\$\{(\(it\.rule_label \|\| '每年'\)\.replace\('农历', ''\))\} · ", h).group(1) + ';\nglobalThis.out = [f(it), f(no)];')
        self.assertEqual(got, ['腊月三十', '每年'])


class TimetableTests(Page):
    KID = "const kid = { has_sat: false, periods: 7, grid: { 6: [] } };"

    def days(self, now, data='{}', kid=''):
        return self.js('const stTool = { schedData: %s };\n%s\n%s\n' % (data, kid or self.KID, fn(read('tools'), 'computeSchedDays', '  ')) + f"at('{now}'); globalThis.out = computeSchedDays(kid);")

    def test_the_next_school_day(self):
        self.assertEqual(self.days('2026-12-23 08:00'), {'todayDow': 3, 'todayOff': False, 'tmrDow': 4, 'tmrLabel': '明日', 'note': ''})
        self.assertEqual(self.days('2026-12-25 08:00')['tmrLabel'], '下周一')                                       # a Friday
        sat = "const kid = { has_sat: true, periods: 2, grid: { 6: ['语文', ''] } };"
        self.assertEqual(self.days('2026-12-25 08:00', kid=sat)['tmrDow'], 6)

    def test_holidays_are_passed_over(self):
        off = "{ off: { '2027-01-01': '元旦', '2027-01-02': '元旦', '2027-01-03': '元旦' }, work: ['2027-01-10'] }"
        got = self.days('2026-12-31 08:00', off)
        self.assertEqual((got['tmrDow'], got['tmrLabel'], got['note'], got['todayOff']), (1, '1月4日', '明天元旦放假', False))
        self.assertTrue(self.days('2027-01-01 08:00', off)['todayOff'])
        got = self.days('2027-01-09 08:00', off)                                                                  # Sunday is worked instead
        self.assertEqual((got['tmrLabel'], got['note']), ('1月11日', '明天调休上课·看学校通知'))

    def test_timetable_writes_keep_tap_order_and_child(self):
        source = fn(read('tools'), 'saveSchedAction', '  ')
        got = self.js("""
          let schedWriting = null, schedLoading = null, schedReadSeq = 0, schedSaveSeq = 0;
          const stTool = {scKid:'kid1'}, tlGetEtags = new Map(), calls = [];
          const tlOpen = () => false, takeSchedules = () => true, toast = () => {};
          let release;
          const wait = new Promise(resolve => { release = resolve; });
          const api = async (url, body) => {
            calls.push([body.kid, body.subject]);
            if (calls.length === 1) await wait;
            return { ok:true, kids:[] };
          };
        """ + source + """
          (async () => {
            const first = saveSchedAction({subject:'数学'});
            const second = saveSchedAction({subject:'英语'});
            stTool.scKid = 'kid2';
            const third = saveSchedAction({subject:'书法'});
            await Promise.resolve();
            const inflight = calls.length;
            release();
            await Promise.all([first,second,third]);
            globalThis.out = [inflight,calls,schedWriting];
          })();
        """)
        self.assertEqual(got, [1, [['kid1','数学'],['kid1','英语'],['kid2','书法']], None])

    def test_a_failed_save_puts_the_old_table_back(self):
        t = read('tools')
        self.assertIn("toast('这一下没存上，课表没有改，请再试一次');", t)
        self.assertIn('ensureSchedules(true).then(', fn(t, 'patchSchedKid', '  '))


class DictionaryTests(Page):
    def test_all_forms_of_a_verb_are_read(self):
        got = self.js(line(read('tools'), 'const verbForms = ') + """
          const iv = { v: 'learn', pt: 'learned/learnt', pp: 'learned/learnt' }, rd = { v: 'read', pt: 'read', pp: 'read' };
          globalThis.out = [verbForms(iv, 'v'), verbForms(iv, 'pt'), verbForms(rd, 'v'), verbForms(rd, 'pp')];
        """)
        self.assertEqual(got, [['learn'], ['learned', 'learnt'], ['read'], ['red']])                                   # read, read: said like red

    def test_the_end_of_a_long_phrase_is_seen_while_typing(self):
        t = read('tools')
        got = self.js("const stTool = { q: 'look forward to doing' };\n" + fn(t, 'dictTail', '  ') + """
          const box = () => { const b = { tail: null, scrollLeft: 5, scrollWidth: 300, classList: { toggle(c, on) { b.tail = on; } } }; return b; };
          const a = box(), b = box(), c = box(); dictTail(a, true); dictTail(b, false); stTool.q = ''; dictTail(c, true);
          globalThis.out = [a, b, c].map(x => [x.tail, x.scrollLeft]);
        """)
        self.assertEqual(got, [[True, 300], [False, 0], [False, 0]])
        self.assertIn("qt.classList.toggle('ph', !stTool.q); dictTail(qt, true); }", fn(t, 'dictKeyCore', '  '))
        self.assertIn('.dc-qtxt.tail { text-overflow: clip; }', read('tools_css'))


class CalculatorTests(Page):
    @staticmethod
    def core(src, pad):
        return '\n'.join(ln[len(pad):] if ln.startswith(pad) else ln for ln in fn(src, 'tsSciCalcCore', pad).split('\n'))

    def test_one_core_in_both_pages(self):
        self.assertEqual(self.core(read('home'), ''), self.core(read('tutor'), '  '))

    def test_results(self):
        core = self.core(read('home'), '')
        got = self.js(core + """
          const C = tsSciCalcCore(), r = (e, deg = true) => { try { return C.fmt(C.evalExpr(e, deg, 0)); } catch (x) { return String(x.message); } };
          globalThis.out = [r('sin(π)', false), r('cos(π÷2)', false), r('tan(π)', false), r('tan(π÷2)', false), r('sin(30)'), r('1÷2π'), r('∛(−8)')];
        """)
        self.assertEqual(got[:6], ['0', '0', '0', 'tan(π÷2) 没有意义', '0.5', '1.57079632679'])
        self.assertEqual(got[6], '−2')

    def test_going_on_from_a_result(self):
        got = self.js(self.core(read('home'), '') + """
          const C = tsSciCalcCore();
          const go = keys => {
            const st = { expr: '', lastExpr: '', repeatTail: '', res: '0', numVal: 0, ans: 0, deg: true, sec2: false, sd: false, justEval: false, err: '', tape: [], tapeVer: 0 };
            for (const k of keys.split(' ')) C.press(st, k);
            return st.res;
          };
          globalThis.out = ['1 ÷ 3 = × 3 =', '2 ÷ 7 = × 7 =', 'sqrt 2 ) = sq =', '1 0 ÷ 4 = = =', '0 . 1 + 0 . 2 ='].map(go);
        """)
        self.assertEqual(got, ['1', '2', '2', '0.15625', '0.3'])

    def test_no_made_up_fractions(self):
        got = self.js(self.core(read('home'), '') + """
          const C = tsSciCalcCore(); globalThis.out = [1628894.62678, 0.75, 1 / 3, 123456.789].map(v => C.exactSym(v) || '');
        """)
        self.assertEqual(got[0], '')
        self.assertIn('3', got[1])
        self.assertIn('1', got[2])


class CurrencyTests(Page):
    def code(self):
        t = read('tools')
        return 'const stTool = { fxMeta: {}, fxRates: null };\n' + '\n'.join(fn(t, n, '  ') for n in ('fxNumToInput', 'fxFmtRatio', 'fxFmtAmount', 'fxTimeShort', 'fxStatusText')) + '\n'

    def test_very_large_and_very_small(self):
        got = self.js(self.code() + """
          globalThis.out = [fxFmtAmount(2.6e13), fxFmtAmount(12345678901), fxFmtAmount(185426.1), fxFmtAmount(0.0002574), fxFmtAmount(1e-9), fxFmtAmount(NaN), fxNumToInput(26000000000000), fxNumToInput(0.5)];
        """)
        self.assertEqual(got, ['26.00 万亿', '12,345,678,901', '185,426.10', '0.000257', '< 0.000001', '0', '26000000000000', '0.5'])

    def test_where_the_rates_are_from(self):
        got = self.js(self.code() + """
          at('2026-12-23 08:00'); const t = NOW / 1000 - 3600, out = [];
          stTool.fxRates = { CNY: 1 };
          for (const m of [{ updated_at: t, source: '甲' }, { updated_at: t, offline: true }, { builtin: true, offline: true, updated_at: 0 }]) { stTool.fxMeta = m; out.push(fxStatusText()); }
          globalThis.out = out;
        """)
        self.assertEqual(got[0], '更新 07:00 · 12h自动 · 甲')
        self.assertEqual(got[1], '没连上网 · 用的是 07:00 的汇率')
        self.assertIn('内置的参考价', got[2])


class WorldClockTests(Page):
    def test_old_zone_names(self):
        t = read('tools')
        old = dict(re.findall(r"'([\w/]+)': '([\w/]+)'", between(t, 'const WC_OLD_TZ = {', '};')))
        self.assertGreater(len(old), 12)
        for was, new in old.items():
            ZoneInfo(new)
            self.assertNotIn(new, old, was)
        cities = re.findall(r"\{ tz: '([\w/+-]+)'", between(t, 'const WC_CITIES = [', '];'))
        self.assertEqual(len(cities), len(set(cities)))
        self.assertFalse(set(cities) & set(old), 'the city list has an old name')

    def test_the_first_six_are_the_same_on_both_sides(self):
        page = ast.literal_eval(re.search(r'const WC_HOME6 = (\[.*?\]);', read('tools')).group(1))
        srv = ast.literal_eval(re.search(r'_DEFAULT_WC_CITIES = (\[.*?\])', read('service'), re.S).group(1))
        self.assertEqual(page, srv)

    def test_a_long_weather_name_stays_off_the_time(self):
        """「雷阵雨伴有冰雹 −20° / −28°」 lay on the big time with 7 cities and more; now the line breaks and the name stays whole."""
        css = read('tools_css')
        for w in ('wl', 'wp'):
            self.assertRegex(css, r'\.%s-c \.wc-wx-l \{ flex-flow: row wrap; justify-content: flex-end; height: 20px; overflow: hidden; \}' % w)
            self.assertRegex(css, r'\.h12 \.%s-c \.wc-wx \{ max-width: 1[24]\dpx; \}' % w)
        for w in ('wl-4', 'wp-2', 'wp-6'):
            self.assertRegex(css, r'\.%s \.wc-wx-l \{ flex-flow: row wrap;' % w)


class TideTests(Page):
    zone = 'America/Toronto'

    def test_today_is_the_stations_today(self):
        t = read('tools')
        got = self.js("""
          const stTool = { tdStations: [{ id: 'cn', lat: 21.5, lon: 109.1 }, { id: 'far', lat: 43.6, lon: -79.4 }], tdActive: 'cn', tdData: null, tdTodayIso: '', tdDate: '' };
          const tdClientCache = new Map([['x', 1]]);
          const tdIsoDate = n => { const d = tdNow(n); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
        """ + '\n'.join(fn(t, n, '  ') for n in ('tdOffMin', 'tdNow', 'tdRollDay')) + """
          at('2026-12-22 18:00');                      // the 23rd, 7 in the morning in China
          const a = [tdIsoDate(0), pad(tdNow().getHours())]; stTool.tdActive = 'far'; const b = tdIsoDate(0); stTool.tdActive = 'cn';
          tdRollDay(); stTool.tdDate = '2026-12-25'; stTool.tdData = { date: '2026-12-25' };
          const c = [tdRollDay(), stTool.tdDate];      // a later day was picked: it stays
          at('2026-12-23 11:30'); const d = [tdRollDay(), stTool.tdDate, stTool.tdData, tdClientCache.size];      // past midnight in China
          globalThis.out = [a, b, c, d];
        """)
        self.assertEqual(got, [['2026-12-23', '07'], '2026-12-22', [False, '2026-12-25'], [True, '2026-12-24', None, 0]])

    def test_the_right_column_fits_with_the_font_of_the_screens(self):
        """Noto on the screens draws lines 2 px taller: the last card of the landscape column was cut off."""
        css, t = read('tools_css'), read('tools')
        for name in ('.td-now-rate', '.td-ext-l', '.td-now-next', '.td-side .tl-hint', '.td-sec-hd', '.td-apill', '.td-moon-lbl', '.td-wx-row', '.td-wx-meta'):
            self.assertRegex(css, re.escape(name) + r'(, [^{}]*)? \{ line-height: 2[24]px; \}', name)
        self.assertIn('.td-now-line { display: flex; flex-wrap: wrap;', css)
        self.assertRegex(t, r'<div class="td-now-line">\s*<div class="td-now-rate num" id="tdNowRate">.*\s*<div class="td-now-next num" id="tdNowNext">')

    def test_all_seven_days_stay_in_sight_with_many_stations(self):
        self.assertRegex(read('tools_css'), r'\.td-days \{[^{}]*flex: none; max-width: 100%;')


class SettingsTests(Page):
    def test_rows_that_are_hidden_are_hidden(self):
        self.assertIn('.rw[hidden] { display: none; }', read('css'))
        self.assertIn('#admAddr[hidden] { display: none; }', read('css'))

    def test_the_address_of_the_admin_page(self):
        h, a, s = read('html'), read('app'), read('set')
        net = between(h, 'data-sec="net"', '</section>') if 'data-sec="net"' in h else h
        for i in ('admAddr', 'admCode', 'admUrl'):
            self.assertEqual(h.count(f'id="{i}"'), 1, i)
        self.assertTrue(net)
        self.assertIn("$('openNetSecBtn').addEventListener('click', showAdminAddr);", a)
        self.assertIn("$('openBackupHintBtn').addEventListener('click', showAdminAddr);", a)
        self.assertIn('现在没有联网，先在下面连上 Wi-Fi，就有地址了', fn(a, 'showAdminAddr'))
        self.assertIn("addEventListener('ts-admin-url'", s)
        self.assertIn("qrTag.src = '/qrcode.js';", s)

    def test_preview_uses_the_style_that_is_really_shown(self):
        a = read('app')
        got = self.js("""
          globalThis.window = globalThis; window.__tsPlugins = { photos: false, muse: true };
        """ + line(a, 'const svPhotosOn = ') + '\n' + line(a, 'const svStyleNow = ') + """
          const p = svStyleNow({ style: 'photo' }), m = svStyleNow({ style: 'muse' }); window.__tsPlugins = { muse: false };
          globalThis.out = [p, m, svStyleNow({ style: 'muse' }), svStyleNow({ style: 'photo' }), svStyleNow({ style: 'black' })];
        """)
        self.assertEqual(got, ['flip', 'muse', 'flip', 'photo', 'black'])
        self.assertIn('const style = svStyleNow(svSetting());', a)
        self.assertIn('const r = await renderVol.set(Number(b.dataset.vol));', a)

    def test_one_step_is_one_step(self):
        got = self.js("""
          let stored = 80; const sent = [], val = () => stored, change = (p, v) => { stored = v.n; sent.push(v.n); };
        """ + fn(read('set'), 'stepOnce', '  ') + """
          const b = d => ({ dataset: { p: 'x', k: 'n', now: 0, lo: 2, hi: 20, d } });       // the page goes to 20, the admin stored 80
          stepOnce(b(-2)); const up = stepOnce(b(2)); stored = 20; const top = stepOnce(b(2)); stepOnce(b(-2)); stored = 3; stepOnce(b(-2));
          globalThis.out = [sent, up, top];
        """)
        self.assertEqual(got, [[78, 18, 2], False, False])

    def test_a_service_that_was_away_comes_back_by_itself(self):
        s = read('set')
        got = self.js("""
          const D = {}, PART = { voice: 'assistant', music: 'music' }, later = globalThis.setTimeout; let cur = 'voice', on = true, timers = [], loads = [];
          const document = { hidden: false }, $ = () => ({ classList: { contains: () => on } });
          globalThis.setTimeout = f => { timers.push(f); return timers.length; }; globalThis.clearTimeout = () => { timers = []; };
          const load = (part, force) => { loads.push(part); retryPart(part); };
        """ + line(s, 'const partReady = ') + '\nlet retryT = 0, retryN = 0;\n' + fn(s, 'retryPart', '  ') + """
          const tick = () => { const t = timers; timers = []; t.forEach(f => f()); return loads.length; };
          D.assistant = {}; retryPart('assistant'); const a = tick();          // the voice half is still missing
          D.voice = {}; tick(); const b = [loads.length, timers.length, retryN]; tick();
          delete D.music; cur = 'music'; loads = []; retryPart('music'); for (let i = 0; i < 40; i++) tick(); const c = loads.length;
          retryN = 0; loads = []; on = false; retryPart('music'); tick();
          globalThis.out = [a, b, c, loads.length]; globalThis.setTimeout = later;
        """)
        self.assertEqual(got, [1, [2, 0, 0], 20, 0])
        self.assertEqual(s.count('恢复后会自动显示'), 3)

    def test_nothing_is_switched_off_during_an_update(self):
        self.assertIn("if (window.__tsOtaBusy) return toast('正在装更新，等它装完再关机', 'error');", read('app'))
        self.assertIn("if (window.__tsOtaBusy) return toast('正在装更新，等它装完再重启', 'error');", read('set'))
        self.assertIn('window.__tsOtaBusy = !!otaState.busy;', read('set'))

    def test_a_city_that_is_still_being_saved_is_kept(self):
        self.assertIn("Object.assign({}, curIds, val('home', 'extra_city_ids', {}), { [chosen]: chosenId })", read('set'))

    def test_the_day_headers_of_the_talk_follow_the_day(self):
        a = read('app')
        got = self.js("""
          const els = [], WEEK = '日一二三四五六', document = { createElement: () => { const e = { dataset: {} }; els.push(e); return e; } };
          const $ = () => ({ querySelectorAll: () => els });
        """ + fn(a, 'dayText') + fn(a, 'dayEl') + fn(a, 'refreshDays') + """
          dayEl(at('2026-12-21 09:00')); dayEl(at('2026-12-23 09:00')); at('2026-12-24 09:00'); dayEl(NOW / 1000); refreshDays();
          globalThis.out = els.map(e => e.textContent);
        """)
        self.assertEqual(got, ['12月21日 星期一', '昨天', '今天'])

    def test_both_ways_to_join_a_wifi_say_whether_they_go_back(self):
        for key in ('net', 'kiosk'):
            src = read(key)
            self.assertIn("'back': back}", src, key)
            self.assertRegex(src, r'back = bool\(previous and \(previous != saved or password or ', key)
        self.assertIn("(r.back ? '。正在连回原来的网络' : '')", read('app'))

    def test_one_name_for_the_switch_of_the_microphone(self):
        for key in ('home', 'service', 'app', 'set', 'html'):
            for old in ('麦克风物理开关', '麦克风硬件开关', '侧面的麦克风开关', '机身侧面的麦克风'):
                self.assertNotIn(old, read(key), key)


if __name__ == '__main__':
    unittest.main(verbosity=2)
