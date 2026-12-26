#!/usr/bin/env python3
"""2026-12-24 Antigravity r127 深度审计回归测试：汇率 / 世界时间 / 潮汐全栈修复验证。

覆盖：
1. 语法与静态契约校验（Python AST + Node vm.Script + 既有测试锚点）。
2. 语音汇率 fx_quote.py：中文带百千万小数（两百点五/一千五点五）、0/超大数边界、bool/NaN/Inf 汇率防护。
3. 语音世界时间 world_time.py：跨国际日期变更线 ±2 天（后天/前天）播报。
4. 后台备份恢复 thinksmart-admin.py：home/worldclock.json 与 home/tide.json 顶层 dict 类型校验。
5. 后端 thinksmart-home.py & muse_hook_handlers.py：
   - 汇率：单币种脏值容错、境外备用源 Clash 代理兜底、fx_rates.json 坏字段防护；
   - 世界时间：zone1970.tab + zone.tab 坐标兜底、_wc_num/_wc_wx_home bool/NaN 防护；
   - 潮汐：tide.json 外部覆盖热重载与 ETag 刷新、和风日出日落/气象单接口失败兜底、月相限幅、单条淘汰、trust_env=False；
   - Muse 潮汐 hook：station 类型与 days bool 防护。
6. 大屏 study_tools.js（Node vm 真执行）：
   - 汇率：后台刷新进行中点手动刷新排队补刷，不再静默吞掉点击；
   - 世界时间：resumeStudyTools 同步 wcServerLocalTz 并触发重绘、stopStudyTools 取消 wcRaf/wcResetArmTimer、添加页防连点；
   - 潮汐：postTideConfig 序号防乱序回写、tdNextDayFirst 失败后允许重试且手动刷新立即清锁、tdOffMin 0 坐标识别、添加页防连点。
"""
from __future__ import annotations

import ast
import datetime as dt
import importlib.util
import io
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True

REPO_DEVICE = pathlib.Path(__file__).resolve().parent.parent
HOME_PY = REPO_DEVICE / 'home/thinksmart-home.py'
STUDY_JS = REPO_DEVICE / 'home/web/study_tools.js'
ADMIN_PY = REPO_DEVICE / 'admin/thinksmart-admin.py'
FX_QUOTE_PY = REPO_DEVICE / 'xiaozhi-hub/main/xiaozhi-server/core/utils/fx_quote.py'
WORLD_TIME_PY = REPO_DEVICE / 'xiaozhi-hub/main/xiaozhi-server/core/agent/world_time.py'
MUSE_HOOKS_PY = REPO_DEVICE / 'xiaozhi-client/thinksmart_client/muse_hook_handlers.py'
PLUGINS_PY = REPO_DEVICE / 'system/bin/thinksmart_plugins.py'


def _load_mod(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _find_node() -> str | None:
    for cand in (shutil.which('node'), '/mnt/c/Program Files/nodejs/node.exe', r'C:\Program Files\nodejs\node.exe'):
        if cand and os.path.exists(cand):
            return cand
    return None


def _run_node_stdin(code: str) -> str:
    node = _find_node()
    if not node:
        raise unittest.SkipTest('node not available')
    # the scripts compare with China time, so they must not depend on the time zone of the machine that runs them
    r = subprocess.run([node, '-'], input=code, capture_output=True, text=True, encoding='utf-8', timeout=20,
                       env={**os.environ, 'TZ': 'Asia/Shanghai'})
    if r.returncode != 0:
        raise AssertionError(f'node failed ({r.returncode}):\n{r.stderr}\n{r.stdout}')
    return r.stdout


def _extract_js_fn(src: str, name: str) -> str:
    m = re.search(rf'(?:async\s+)?function\s+{re.escape(name)}\s*\(', src)
    if not m:
        raise AssertionError(f'JS function not found: {name}')
    i = src.index('{', m.start())
    depth = 0
    in_s = ''
    esc = False
    for j in range(i, len(src)):
        ch = src[j]
        if in_s:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == in_s:
                in_s = ''
            continue
        if ch in ("'", '"', '`'):
            in_s = ch
        elif ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                return src[m.start():j + 1]
    raise AssertionError(f'Unclosed JS function: {name}')


class R127FxWorldClockTideDeepAuditTests(unittest.TestCase):
    def test_01_syntax_and_anchor_pins(self):
        for p in (HOME_PY, ADMIN_PY, FX_QUOTE_PY, WORLD_TIME_PY, MUSE_HOOKS_PY):
            ast.parse(p.read_text('utf-8'), filename=str(p))

        js_src = STUDY_JS.read_text('utf-8')
        # Verify JS parses cleanly via vm.Script (cross-platform stdin, works on Windows & WSL)
        _run_node_stdin(
            'const vm = require("vm");\n'
            f'new vm.Script({json.dumps(js_src)});\n'
            'process.stdout.write("VM_OK");\n'
        )
        # Existing test anchors must remain intact
        for anchor in (
            '  const WC_CITIES = [',
            '  const WC_LOCAL_TZ =',
            '\n  async function ensureWorldClock(',
            '  function startWcTimer() {',
            '  function wcLocalRef(',
            '  async function wcLoadWeather(',
            '  function wcWeatherAt(',
            '  function wcDrawMap(ms) {',
            '  function wcMapNote(',
            '  function wcLearnCityWords() {',
            '  window.stopStudyTools = () => {',
            '  window.resumeStudyTools = () => {',
        ):
            self.assertIn(anchor, js_src, f'missing anchor: {anchor!r}')

    def test_02_fx_quote_voice_fixes(self):
        fx = _load_mod('ts_r127_fx_quote', FX_QUOTE_PY)
        # Chinese decimals with 百/千/万 before 点
        self.assertAlmostEqual(fx.number('两百点五'), 200.5)
        self.assertAlmostEqual(fx.number('一百零五点五'), 105.5)
        self.assertAlmostEqual(fx.number('一千五点五'), 1500.5)
        self.assertAlmostEqual(fx.number('一点五万'), 15000.0)
        self.assertAlmostEqual(fx.number('两千五'), 2500.0)

        # Parse handles 百/千 decimals and ignores zero / absurd >1e12 amount
        p_ok = fx.parse('两百点五美元是多少人民币')
        self.assertIsNotNone(p_ok)
        self.assertAlmostEqual(p_ok['amount'], 200.5)
        self.assertEqual(p_ok['pairs'], [('USD', 'CNY')])

        p_zero = fx.parse('0美元等于多少人民币')
        self.assertIsNotNone(p_zero)
        self.assertIsNone(p_zero['amount'])

        p_huge = fx.parse('100000000000000美元等于多少人民币')
        self.assertIsNotNone(p_huge)
        self.assertIsNone(p_huge['amount'])

        # Render rejects bool, NaN, Inf, non-positive rates/amounts safely
        ask = {'amount': 100.0, 'pairs': [('USD', 'CNY')]}
        for bad_usd in (True, False, float('nan'), float('inf'), -1.0, 0.0, 'bad'):
            out = fx.render(ask, {'ok': True, 'rates': {'CNY': 1.0, 'USD': bad_usd}, 'updated_at': 1700000000})
            self.assertEqual(out, '', f'bad USD rate {bad_usd!r} should be skipped')

        bad_amt = fx.render({'amount': True, 'pairs': [('USD', 'CNY')]}, {'ok': True, 'rates': {'CNY': 1.0, 'USD': 0.14}, 'updated_at': 1700000000})
        self.assertEqual(bad_amt, '')
        good = fx.render({'amount': 200.5, 'pairs': [('USD', 'CNY')]}, {'ok': True, 'rates': {'CNY': 1.0, 'USD': 0.14}, 'updated_at': 1700000000})
        self.assertIn('200.5 美元', good)

    def test_03_world_time_dateline_two_days(self):
        # Load world_time with minimal stub for core.agent.fast_time
        saved = {k: sys.modules.get(k) for k in ('core', 'core.agent', 'core.agent.fast_time')}
        core_pkg = type(sys)('core')
        core_pkg.__path__ = []
        agent_pkg = type(sys)('core.agent')
        agent_pkg.__path__ = []
        ft_mod = type(sys)('core.agent.fast_time')
        ft_mod._WEEKDAYS = ['星期一', '星期二', '星期三', '星期四', '星期五', '星期六', '星期日']
        ft_mod.format_spoken_time = lambda d: f'{d.hour}点{d.minute:02d}分'
        sys.modules['core'] = core_pkg
        sys.modules['core.agent'] = agent_pkg
        sys.modules['core.agent.fast_time'] = ft_mod
        try:
            wt = _load_mod('ts_r127_world_time', WORLD_TIME_PY)
            with mock.patch.object(wt, '_places', return_value={
                '圣诞岛': [('圣诞岛', 'Pacific/Kiritimati')],
                '美属萨摩亚': [('美属萨摩亚', 'Pacific/Pago_Pago')],
            }):
                # 2026-12-23 23:30 UTC-11 == 2026-12-25 00:30 UTC+14 (+25h -> +2 calendar days!)
                now_west = dt.datetime(2026, 12, 23, 23, 30, tzinfo=ZoneInfo('Pacific/Pago_Pago'))
                r_ahead = wt.reply('world_time:圣诞岛', now_west)
                self.assertIn('后天', r_ahead, r_ahead)

                now_east = dt.datetime(2026, 12, 25, 0, 30, tzinfo=ZoneInfo('Pacific/Kiritimati'))
                r_behind = wt.reply('world_time:美属萨摩亚', now_east)
                self.assertIn('前天', r_behind, r_behind)
        finally:
            for k, old in saved.items():
                if old is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old

    def test_04_admin_backup_validates_wc_and_tide_top_level_dict(self):
        adm_src = ADMIN_PY.read_text('utf-8')
        m = re.search(r"if arc in \(([^)]+)\) and not isinstance\(parsed, dict\):", adm_src)
        self.assertIsNotNone(m)
        # Check second dict check line contains both home/worldclock.json and home/tide.json
        self.assertIn("'home/worldclock.json'", adm_src)
        self.assertIn("'home/tide.json'", adm_src)
        self.assertRegex(
            adm_src,
            r"if arc in \([^)]*'home/worldclock\.json'[^)]*'home/tide\.json'[^)]*\) and not isinstance\(parsed, dict\):",
        )

    def test_05_backend_source_and_muse_hook_hardening(self):
        home_src = HOME_PY.read_text('utf-8')
        # FX hardening
        self.assertIn('async def _fx_get_bytes(', home_src)
        self.assertIn('proxy_url = await _om_local_proxy_async(url)', home_src)
        self.assertIn('try_proxy=True', home_src)
        self.assertIn('has_disk = bool(disk and disk_rates)', home_src)
        self.assertIn("vf = _finite_float(v)", home_src)
        # World clock hardening
        self.assertIn("for tab_p in ('/usr/share/zoneinfo/zone1970.tab', '/usr/share/zoneinfo/zone.tab'):", home_src)
        self.assertIn('if isinstance(v, bool):\n            return None', home_src)
        self.assertIn("all(isinstance(h.get('ts'), (int, float)) and not isinstance(h.get('ts'), bool) for h in rows)", home_src)
        # Tide hardening
        self.assertIn("_PROD_TIDE_PATH = Path('/var/lib/thinksmart-home/tide.json')", home_src)
        self.assertIn("cur_sig = _reg_file_sig(tide_path)", home_src)
        self.assertIn("def _tide_fast_cached()", home_src)
        self.assertIn("fb_sr, fb_ss = _sun_hm(_lat_s, _lon_s, day_obj, off_min)", home_src)
        self.assertIn('tasks.append(_tide_fetch_wx_now(sess, host, key, sid, loc_ll, now_m, force=force))', home_src)
        self.assertIn("max(0, min(100, int(round(raw_mi))))", home_src)
        self.assertIn("max(0.0, min(1.0, round(raw_mv, 3)))", home_src)
        self.assertNotIn("tide_data_cache.clear()", home_src)
        self.assertNotIn("tide_station_cache.clear()", home_src)
        self.assertNotIn("tide_wx_cache.clear()", home_src)
        self.assertNotIn("aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=_get_ssl_ctx()))", home_src)

        # Muse hook hardening
        mh_src = MUSE_HOOKS_PY.read_text('utf-8')
        self.assertIn("raw_st = b.get('station').strip()[:32] if isinstance(b.get('station'), str) else ''", mh_src)
        self.assertIn("if b.get('days') is not None and not isinstance(b.get('days'), bool):", mh_src)

    def test_06_study_tools_js_runtime_behaviors(self):
        js_src = STUDY_JS.read_text('utf-8')
        # Static guard checks for UI click debounce / raf cancel / timer clear
        self.assertIn('let wcPickBusy = false;', js_src)
        self.assertIn('let tdPickBusy = false;', js_src)
        self.assertIn('if (wcRaf) { cancelAnimationFrame(wcRaf); wcRaf = 0; }', js_src)
        self.assertIn('clearTimeout(wcResetArmTimer);', js_src)
        self.assertIn("if (force && refBtn) { refBtn.textContent = '刷新中…'; refBtn.disabled = true; }", js_src)

        fn_load_fx = _extract_js_fn(js_src, 'loadFxRates')
        fn_post_td = _extract_js_fn(js_src, 'postTideConfig')
        fn_td_off = _extract_js_fn(js_src, 'tdOffMin')
        fn_td_peek = _extract_js_fn(js_src, 'tdNextDayFirst')
        i_res = js_src.index('  window.resumeStudyTools = () => {')
        i_res_end = js_src.index('\n  /* ---------- 潮汐预报', i_res)
        resume_src = js_src[i_res:i_res_end]

        script = f"""
const assert = require('assert');
const tlGetEtags = new Map();
const tdClientCache = new Map();
const toasts = [];
const toast = m => toasts.push(m);
let openTool = 'fx', renderedWc = 0, updatedTide = 0;
const tlOpen = () => true;
const btns = {{
  toolPage: {{ dataset: {{ get tool() {{ return openTool; }} }} }},
  fxRefreshBtn: {{ textContent: '立即刷新', disabled: false }},
  tdRefBtn: {{ textContent: '刷新', disabled: false }},
}};
const $ = id => btns[id] || null;
const fxUpdate = () => {{}};
const fxTimeShort = () => '10:00';
const startFxTimer = () => {{}};
const startWcTimer = () => {{}};
const updateWcTimes = () => {{}};
const wcLoadWeather = () => {{}};
const wcSyncActivePage = () => openTool === 'worldclock';
const renderWcPane = () => {{ renderedWc++; }};
const startTideTimer = () => {{}};
const tdRollDay = () => false;
const loadTideData = () => {{}};
const ensureTideConfig = async () => {{}};
const updateTideCursorDom = () => {{ updatedTide++; }};
const ensureSchedules = () => {{}};
const tdIsoDate = () => '2026-12-24';
const tdParseHm = s => {{ const p = String(s || '').split(':'); return p.length === 2 ? (+p[0])*60 + (+p[1]) : null; }};
const document = {{ activeElement: null }};

const stTool = {{
  fxMeta: {{ loading: false, updated_at: 0, offline: false }},
  fxRates: null, fxCny: null,
  wcCities: ['Asia/Shanghai'], wcHour12: false, wcServerLocalTz: 'Asia/Shanghai', wcView: 'clocks', wcLoaded: true,
  tdStations: [{{ id: 'P2951', lat: '38.87', lon: '121.68' }}, {{ id: 'EQ0', lat: 0, lon: 0 }}],
  tdActive: 'P2951', tdData: null, tdView: 'chart', tdLoaded: true, tdScrubMin: null,
}};
let wcSaveSeq = 0, tideCfgSeq = 0, fxRefreshPending = false, tdPeekKey = '', tdPeekFailAt = 0;

// 1. FX queued manual refresh while background load in flight
let releaseBg;
const apiCalls = [];
async function apiGetCached(url) {{
  apiCalls.push(['cached', url]);
  if (url === '/api/home/fx') {{
    await new Promise(r => {{ releaseBg = r; }});
    return {{ ok: true, rates: {{ CNY: 1, USD: 0.14 }}, updated_at: 100 }};
  }}
  if (url === '/api/home/worldclock') {{
    return {{ ok: true, cities: ['Asia/Shanghai'], hour12: false, local_tz: 'America/New_York' }};
  }}
  return {{ ok: true }};
}}
let apiHandler = async (url, body) => {{
  apiCalls.push(['api', url, body]);
  return {{ ok: true, rates: {{ CNY: 1, USD: 0.15 }}, updated_at: 200 }};
}};
async function api(url, body) {{ return apiHandler(url, body); }}

{fn_load_fx}
{fn_post_td}
{fn_td_off}
{fn_td_peek}
const window = {{}};
{resume_src}

(async () => {{
  // Test A: manual refresh pressed while auto-refresh is loading -> runs forced refresh right after
  const pBg = loadFxRates(false);
  await Promise.resolve();
  assert.strictEqual(stTool.fxMeta.loading, true);
  assert.strictEqual(btns.fxRefreshBtn.disabled, true);
  loadFxRates(true); // user clicks manual refresh
  releaseBg();
  await pBg;
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(stTool.fxRates.USD, 0.15, 'forced refresh should run after background load');
  assert.strictEqual(btns.fxRefreshBtn.disabled, false);
  assert.strictEqual(btns.fxRefreshBtn.textContent, '立即刷新');

  // Test B: resumeStudyTools(worldclock) updates wcServerLocalTz and triggers re-render
  openTool = 'worldclock';
  window.resumeStudyTools();
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(stTool.wcServerLocalTz, 'America/New_York');
  assert.strictEqual(renderedWc, 1, 'local_tz change should trigger renderWcPane');

  // Test C: postTideConfig out-of-order responses do not clobber latest station selection
  let resA, resB;
  apiHandler = (url, body) => new Promise(r => {{
    if (body.id === 'A') resA = () => r({{ ok: true, active: 'A', stations: [{{ id: 'A' }}, {{ id: 'B' }}] }});
    else resB = () => r({{ ok: true, active: 'B', stations: [{{ id: 'A' }}, {{ id: 'B' }}] }});
  }});
  const pA = postTideConfig({{ action: 'select', id: 'A' }});
  const pB = postTideConfig({{ action: 'select', id: 'B' }});
  resB();
  await pB;
  assert.strictEqual(stTool.tdActive, 'B');
  resA();
  const rA = await pA;
  assert.strictEqual(rA, null, 'stale select response must be discarded');
  assert.strictEqual(stTool.tdActive, 'B', 'tdActive must stay on latest selection B');

  // Test D: tdOffMin recognizes numeric 0 lat/lon as known (outside China box)
  stTool.tdActive = 'P2951';
  assert.strictEqual(tdOffMin(), 480);
  stTool.tdActive = 'EQ0';
  assert.strictEqual(tdOffMin(), -new Date().getTimezoneOffset());

  // Test E: tdNextDayFirst resets tdPeekKey on failure and succeeds on retry
  openTool = 'tide';
  stTool.tdData = {{ date: '2026-12-24', offline: false, station: {{ id: 'P2951' }}, table: [] }};
  let peekCalls = 0;
  apiHandler = async () => {{
    peekCalls++;
    if (peekCalls === 1) throw new Error('network down');
    return {{ ok: true, offline: false, table: [{{ time: '02:15', type: 'H', height: 3.1 }}] }};
  }};
  assert.strictEqual(tdNextDayFirst(), null);
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(tdPeekKey, '', 'tdPeekKey must clear on failure so it can retry');
  assert.ok(tdPeekFailAt > 0);
  // Immediately within 60s backoff: does not spam
  tdNextDayFirst();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(peekCalls, 1);
  // Simulate cooldown elapsed -> retries and populates cache
  tdPeekFailAt = 0;
  tdNextDayFirst();
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(peekCalls, 2);
  const nxt = tdNextDayFirst();
  assert.ok(nxt && nxt.tm === '02:15' && nxt.t === 'H', 'tomorrow first tide populated after retry');
  assert.ok(updatedTide >= 1);

  process.stdout.write('JS_RUNTIME_OK');
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
        out = _run_node_stdin(script)
        self.assertEqual(out.strip(), 'JS_RUNTIME_OK')

    def test_07_wc_latlon_zone1970_and_wc_num_runtime(self):
        # Extract _WC_LL_FIX, _WC_LL_RE, _wc_latlon, _wc_num from thinksmart-home.py and run directly (no aiohttp needed)
        home_src = HOME_PY.read_text('utf-8')
        i0 = home_src.index("    _WC_LL_FIX = ")
        i1 = home_src.index("    def _wc_wx_now(", i0)
        snippet = '\n'.join(ln[4:] if ln.startswith('    ') else ln for ln in home_src[i0:i1].splitlines())
        ns = {'re': re, 'math': math, 'contextlib': __import__('contextlib'), 'Path': pathlib.Path, 'asyncio': __import__('asyncio')}
        exec(snippet, ns)
        _wc_num = ns['_wc_num']
        _wc_latlon = ns['_wc_latlon']

        # _wc_num rejects bool and non-finite floats
        self.assertIsNone(_wc_num(True))
        self.assertIsNone(_wc_num(False))
        self.assertIsNone(_wc_num(float('nan')))
        self.assertIsNone(_wc_num(float('inf')))
        self.assertEqual(_wc_num('-12.6'), -13)
        self.assertEqual(_wc_num(0), 0)

        # On Linux/WSL with system tzdata: all 76 WC_CITIES in study_tools.js resolve coordinates within 0.6/0.7 deg
        if pathlib.Path('/usr/share/zoneinfo/zone.tab').is_file():
            js_src = STUDY_JS.read_text('utf-8')
            cities = re.findall(r"\{ tz: '([^']+)'[^\n]*?ll: \[([-\d.]+), ([-\d.]+)\]", js_src)
            self.assertEqual(len(cities), 76)
            for tz, lat_s, lon_s in cities:
                ll = _wc_latlon(tz)
                self.assertIsNotNone(ll, f'_wc_latlon returned None for {tz}')
                if tz != 'Asia/Shanghai':
                    self.assertLess(abs(ll[0] - float(lat_s)), 0.6, f'{tz} lat mismatch: {ll[0]} vs {lat_s}')
                    self.assertLess(abs(ll[1] - float(lon_s)), 0.7, f'{tz} lon mismatch: {ll[1]} vs {lon_s}')
            # Override points preserved
            self.assertEqual(_wc_latlon('Asia/Kolkata'), (28.61, 77.21))
            self.assertEqual(_wc_latlon('America/Edmonton'), (51.05, -114.07))


try:
    from aiohttp.test_utils import AioHTTPTestCase
    _HAS_AIOHTTP = True
except ImportError:
    AioHTTPTestCase = unittest.TestCase
    _HAS_AIOHTTP = False


@unittest.skipUnless(_HAS_AIOHTTP, 'aiohttp not installed in this python environment')
class R127HomeServerIntegrationTests(AioHTTPTestCase):
    HDR = {'Host': '127.0.0.1:8095'}

    async def get_application(self):
        self._td = tempfile.TemporaryDirectory()
        self._tpath = pathlib.Path(self._td.name)
        self._old_plg = os.environ.get('THINKSMART_PLUGINS_FILE')
        self._plg_cfg = self._tpath / 'plugins.json'
        self._plg_cfg.write_text(json.dumps({'version': 2, 'plugins': {'fx': True, 'worldclock': True, 'tide': True}}), 'utf-8')
        os.environ['THINKSMART_PLUGINS_FILE'] = str(self._plg_cfg)
        if str(PLUGINS_PY.parent) not in sys.path:
            sys.path.insert(0, str(PLUGINS_PY.parent))
        import thinksmart_plugins
        thinksmart_plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})
        self.home_mod = _load_mod('ts_home_r127_test', HOME_PY)
        self.home_mod.STATE = self._tpath
        self.home_mod.CONFIG_PATH = self._tpath / 'config.json'
        self.home_mod.MSG_PATH = self._tpath / 'messages.json'
        self.home_mod.COUNTDOWN_PATH = self._tpath / 'countdowns.json'
        self.home_mod.HUB_CONFIG = self._tpath / 'missing_hub.yaml'
        return self.home_mod.make_app(
            self.home_mod.Inbox(self._tpath / 'messages.json'),
            self.home_mod.CountdownStore(self._tpath / 'countdowns.json'),
        )

    async def asyncTearDown(self):
        await super().asyncTearDown()
        import thinksmart_plugins
        thinksmart_plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})
        if self._old_plg is None:
            os.environ.pop('THINKSMART_PLUGINS_FILE', None)
        else:
            os.environ['THINKSMART_PLUGINS_FILE'] = self._old_plg
        self._td.cleanup()

    async def test_01_tide_cfg_external_replace_reloads_and_updates_etag(self):
        r1 = await self.client.get('/api/home/tide/config', headers=self.HDR)
        self.assertEqual(r1.status, 200)
        et1 = r1.headers.get('ETag')
        self.assertTrue(et1)
        j1 = await r1.json()
        self.assertEqual(j1['active'], 'P2951')

        # Simulate Admin backup restore replacing tide.json on disk
        tide_file = self._tpath / 'tide.json'
        tide_file.write_text(json.dumps({
            'version': 1,
            'active': 'P2429',
            'stations': [{'id': 'P2429', 'name': '三亚', 'adm': '海南 · 三亚', 'lat': '18.24517', 'lon': '109.4975'}],
        }), encoding='utf-8')

        r2 = await self.client.get('/api/home/tide/config', headers={**self.HDR, 'If-None-Match': et1})
        self.assertEqual(r2.status, 200)
        self.assertNotEqual(r2.headers.get('ETag'), et1)
        j2 = await r2.json()
        self.assertEqual(j2['active'], 'P2429')
        self.assertEqual([s['id'] for s in j2['stations']], ['P2429'])

    async def test_02_tide_live_sun_and_wx_partial_failure_fallbacks(self):
        today_iso = dt.datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()  # the station's own date, also on a machine in UTC
        orig_wc = self.home_mod.weather_credentials
        orig_qh = self.home_mod.qweather_headers
        orig_qf = self.home_mod.qweather_jwt_fast
        orig_get = self.home_mod.Weather._get
        orig_om = self.home_mod.Weather._om_get_json
        try:
            self.home_mod.weather_credentials = lambda *a, **k: ('mock.re.qweatherapi.com', 'k')
            async def _noop_jwt():
                return None
            self.home_mod.qweather_jwt_fast = _noop_jwt
            self.home_mod.qweather_headers = lambda _k: ({'X-QW-Api-Key': 'k'}, False)

            async def _mock_get(_self, _sess, _host, _key, path, params=None):
                if path == '/v7/ocean/tide':
                    return {
                        'code': '200',
                        'tideHourly': [{'fxTime': f'{today_iso}T{h:02d}:00+08:00', 'height': str(round(1.5 + math.sin(h / 2.0), 2))} for h in range(24)],
                        'tideTable': [{'fxTime': f'{today_iso}T03:00+08:00', 'height': '2.50', 'type': 'H'}, {'fxTime': f'{today_iso}T09:00+08:00', 'height': '0.50', 'type': 'L'}],
                    }
                if path == '/v7/astronomy/sun':
                    raise ConnectionError('sun down')
                if path == 'forecast:current':
                    raise ConnectionError('wx down')
                if path == '/v7/astronomy/moon':
                    return {'code': '200', 'moonPhase': [{'name': '满月', 'illumination': '150', 'value': '1.8'}]}
                return {'code': '404'}

            async def _mock_om(_self, _sess, _url, _params, timeout_s=6, cache_s=0):
                return {'current': {
                    'temperature_2m': 14.2, 'relative_humidity_2m': 68, 'is_day': 1,
                    'weather_code': 0, 'surface_pressure': 1018.4, 'wind_speed_10m': 12.0, 'wind_direction_10m': 180,
                }}

            self.home_mod.Weather._get = _mock_get
            self.home_mod.Weather._om_get_json = _mock_om
            r = await self.client.get(f'/api/home/tide/data?station=P2951&date={today_iso}&refresh=1', headers=self.HDR)
            self.assertEqual(r.status, 200)
            j = await r.json()
            self.assertFalse(j['offline'])
            # Astronomical sunrise/sunset fallback filled even though /v7/astronomy/sun failed
            self.assertRegex(j['sunrise'], r'^\d\d:\d\d$')
            self.assertRegex(j['sunset'], r'^\d\d:\d\d$')
            # Open-Meteo coastal weather fallback filled even though forecast:current failed
            self.assertIsNotNone(j['weather'])
            self.assertEqual(j['weather']['temp'], '14')
            self.assertEqual(j['weather']['source'], 'open_meteo')
            # Moon illumination/value clamped to [0..100] and [0..1]
            self.assertEqual(j['moon_illum'], 100)
            self.assertEqual(j['moon_value'], 1.0)
        finally:
            self.home_mod.weather_credentials = orig_wc
            self.home_mod.qweather_headers = orig_qh
            self.home_mod.qweather_jwt_fast = orig_qf
            self.home_mod.Weather._get = orig_get
            self.home_mod.Weather._om_get_json = orig_om

    async def test_03_fx_malformed_entry_and_corrupt_disk_resilience(self):
        # Write fx_rates.json with corrupted non-numeric values
        (self._tpath / 'fx_rates.json').write_text(json.dumps({
            'ok': True, 'base': 'CNY', 'updated_at': 'not-a-ts',
            'rates': {'USD': 'bad', 'EUR': None, 'JPY': -5, 'GBP': 0.11},
        }), encoding='utf-8')

        class _Resp:
            def __init__(self, status, body):
                self.status = status
                self._b = body
                self.content = self
            async def iter_chunked(self, _n):
                yield self._b
            async def __aenter__(self):
                return self
            async def __aexit__(self, *_a):
                return False

        class _Sess:
            def get(self, url, **_kw):
                if 'sinajs.cn' in url:
                    raise OSError('sina down')
                if 'open.er-api.com' in url:
                    # Include malformed USD="N/A" and valid rates for 25 other currencies
                    rates = {k: v for k, v in self.seed.items() if k != 'CNY'}
                    rates['USD'] = 'N/A'
                    rates['EUR'] = None
                    return _Resp(200, json.dumps({'rates': rates, 'time_last_update_utc': '2026-12-24'}).encode('utf-8'))
                if 'jsdelivr' in url:
                    return _Resp(200, json.dumps({'cny': {'usd': self.seed['USD'], 'eur': self.seed['EUR']}, 'date': '2026-12-24'}).encode('utf-8'))
                raise OSError('unexpected')

        s = _Sess()
        table = re.search(r'FX_SEED_RATES = (\{.*?\})', HOME_PY.read_text('utf-8'), re.S)      # kept inside make_app
        s.seed = ast.literal_eval(table[1])
        orig_sess = self.app[self.home_mod.SESSION]
        dict.__setitem__(self.app._state, self.home_mod.SESSION, s)
        try:
            r = await self.client.get('/api/home/fx?refresh=1', headers=self.HDR)
            self.assertEqual(r.status, 200)
            j = await r.json()
            self.assertTrue(j['ok'])
            self.assertFalse(j['offline'])
            self.assertIn('ExchangeRate', j['source'])
            self.assertIn('CurrencyAPI', j['source'])
            self.assertGreater(j['rates']['USD'], 0)
            self.assertGreater(j['rates']['JPY'], 0)
        finally:
            dict.__setitem__(self.app._state, self.home_mod.SESSION, orig_sess)


if __name__ == '__main__':
    unittest.main(verbosity=2)
