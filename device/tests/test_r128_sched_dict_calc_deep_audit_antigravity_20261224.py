#!/usr/bin/env python3
"""2026-12-24 Antigravity r128 深度审计回归测试：课程表 / 英语词典 / 科学计算器全栈修复验证。

覆盖：
1. 语法与双端计算器核心一致校验（Python AST + Node vm.Script + home/tutor tsSciCalcCore 一字不差）。
2. 科学计算器核心（Node vm 真执行）：
   - 极小数科学计数（1E−14、1.6E−19、6.626E−34×1E15、1÷1E15、2^−50、1E−19+2E−19）不再被清零；
   - 加减相消误差（0.1+0.2−0.3、1E−20−1E−20、sin(π)、cos(π÷2)）仍准确归零；
   - 负指数按键流（5 ^ − 2 = 0.04，2 ^ − 3 = 0.125，5 ^ − + 2 = 7）；
   - 右括号/常量后按小数点（(2+3) . 5 → (2+3)×0.5 = 2.5）；
   - 主页与讲题悬浮计算器宿主防呆（长按退格失焦/切页自动停表、Enter 防双重触发、实时预览态点 sym 徽章不弹错误提示）。
3. 英语词典与生词本（study_tools.js Node vm 真执行 + thinksmart-home.py 契约）：
   - toggleVocabWord 防快速连点（不出现先加入再立即移出）；
   - selectDictWord 自动清空残留中文拼音缓冲区 dcIme.py；
   - stopStudyTools / 切走词典标签取消待发 dictTimer 并推进 lookupSeq、清理课表清空二次确认计时器；
   - ensureVocab(true) 支持重入标签/恢复页面热同步生词本；
   - 后端 vocab_book.json 外部覆盖签名热重载、GET 锁保护、严格校验 action 与 w 类型。
4. 双孩课程表（thinksmart-home.py + bridge.py + thinksmart-admin.py）：
   - 后台备份纳入 home/kid_schedules.json（顶层 dict 校验）与 home/vocab_book.json（顶层 list 校验）；
   - 后端 kid_schedules.json 外部覆盖签名热重载、GET 锁保护、periods/am_periods/has_sat 拒绝 bool/非法类型；
   - 语音查课表 bridge._call_home_schedule 优先采用主页服务下发的 off/work（含 holidays_extra.json 自定义假期），并保留 workdays.is_workday 兜底。
"""
from __future__ import annotations

import ast
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

REPO_DEVICE = pathlib.Path(__file__).resolve().parent.parent
HOME_PY = REPO_DEVICE / 'home/thinksmart-home.py'
HOME_HTML = REPO_DEVICE / 'home/web/index.html'
STUDY_JS = REPO_DEVICE / 'home/web/study_tools.js'
TUTOR_HTML = REPO_DEVICE / 'tutor/web/index.html'
ADMIN_PY = REPO_DEVICE / 'admin/thinksmart-admin.py'
BRIDGE_PY = REPO_DEVICE / 'xiaozhi-client/thinksmart_client/bridge.py'
CLIENT_ROOT = REPO_DEVICE / 'xiaozhi-client'
PLUGINS_PY = REPO_DEVICE / 'system/bin/thinksmart_plugins.py'


def _find_node() -> str | None:
    for cand in (shutil.which('node'), '/mnt/c/Program Files/nodejs/node.exe', r'C:\Program Files\nodejs\node.exe'):
        if cand and os.path.exists(cand):
            return cand
    return None


def _run_node_stdin(code: str) -> str:
    node = _find_node()
    if not node:
        raise unittest.SkipTest('node not available')
    r = subprocess.run([node, '-'], input=code, capture_output=True, text=True, encoding='utf-8', timeout=25)
    if r.returncode != 0:
        raise AssertionError(f'node failed ({r.returncode}):\n{r.stderr}\n{r.stdout}')
    return r.stdout


def _extract_calc_core(src: str, indent: str) -> str:
    head = indent + 'function tsSciCalcCore() {\n'
    i = src.index(head)
    j = src.index('\n' + indent + '}\n', i)
    body = src[i:j + len(indent) + 2]
    return '\n'.join(ln[len(indent):] if ln.startswith(indent) else ln for ln in body.split('\n'))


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


class R128SchedDictCalcDeepAuditTests(unittest.TestCase):
    def test_01_syntax_and_calc_core_parity(self):
        for p in (HOME_PY, ADMIN_PY, BRIDGE_PY):
            ast.parse(p.read_text('utf-8'), filename=str(p))

        home_html = HOME_HTML.read_text('utf-8')
        tutor_html = TUTOR_HTML.read_text('utf-8')
        study_js = STUDY_JS.read_text('utf-8')

        # 1. Exact byte-for-byte parity of tsSciCalcCore in home & tutor
        c_home = _extract_calc_core(home_html, '')
        c_tutor = _extract_calc_core(tutor_html, '  ')
        self.assertEqual(c_home, c_tutor, 'home and tutor tsSciCalcCore must stay 100% identical')

        # 2. Verify JS syntax of study_tools.js and inline scripts in home/tutor HTML via Node vm.Script
        scripts = [('study_tools.js', study_js)]
        for name, html in (('home/index.html', home_html), ('tutor/index.html', tutor_html)):
            for idx, m in enumerate(re.finditer(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', html, re.S)):
                body = m.group(1).strip()
                if body:
                    scripts.append((f'{name}#script{idx}', body))
        check_js = (
            'const vm = require("vm");\n'
            f'const items = {json.dumps(scripts)};\n'
            'for (const [name, src] of items) { new vm.Script(src, { filename: name }); }\n'
            'process.stdout.write("ALL_JS_VALID:" + items.length);\n'
        )
        out = _run_node_stdin(check_js)
        self.assertTrue(out.startswith('ALL_JS_VALID:'), out)

    def test_02_calculator_core_runtime_fixes(self):
        core_js = _extract_calc_core(HOME_HTML.read_text('utf-8'), '')
        script = f"""
const assert = require('assert');
{core_js}
const C = tsSciCalcCore();
const run = (seq, deg = true) => {{
  const st = {{ expr: '', lastExpr: '', repeatTail: '', res: '0', numVal: 0, ans: 0, deg, sec2: false, sd: false, justEval: false, err: '', tape: [], tapeVer: 0 }};
  for (const k of seq) C.press(st, k);
  return st;
}};

// 1. Physics / chemistry tiny constants no longer zeroed out!
assert.strictEqual(C.fmt(C.evalExpr('1E−14', true, 0)), '1×10^−14');
assert.strictEqual(C.fmt(C.evalExpr('1.6E−19', true, 0)), '1.6×10^−19');
assert.strictEqual(C.fmt(C.evalExpr('6.626E−34×1E15', true, 0)), '6.626×10^−19');
assert.strictEqual(C.fmt(C.evalExpr('1÷1E15', true, 0)), '1×10^−15');
assert.strictEqual(C.fmt(C.evalExpr('2^−50', true, 0)), '8.881784197×10^−16');
assert.strictEqual(C.fmt(C.evalExpr('1E−19+2E−19', true, 0)), '3×10^−19');
assert.strictEqual(C.exactSym(1.6e-19), '');

// 2. Floating-point cancellation still zeroes cleanly
assert.strictEqual(C.fmt(C.evalExpr('0.1+0.2−0.3', true, 0)), '0');
assert.strictEqual(C.fmt(C.evalExpr('1E−20−1E−20', true, 0)), '0');
assert.strictEqual(C.fmt(C.evalExpr('sin(π)', false, 0)), '0');
assert.strictEqual(C.fmt(C.evalExpr('cos(π÷2)', false, 0)), '0');
assert.strictEqual(C.fmt(C.evalExpr('0.1+0.2', true, 0)), '0.3');

// 3. Negative exponent key entry: 5 ^ − 2 = 0.04, 2 ^ − 3 = 0.125, and 5 ^ − + 2 = 7
const s1 = run(['5', '^', '−', '2', '=']);
assert.strictEqual(s1.res, '0.04', '5 ^ - 2 must evaluate to 0.04, got ' + s1.res);
const s2 = run(['2', '^', '−', '3', '=']);
assert.strictEqual(s2.res, '0.125');
const s3 = run(['5', '^', '−', '+', '2', '=']);
assert.strictEqual(s3.res, '7', '5 ^ - then + should replace with 5 +');

// 4. Decimal after closing paren or constant inserts implicit multiplication cleanly
const s4 = run(['(', '2', '+', '3', ')', '.', '5']);
assert.strictEqual(s4.expr, '(2+3)×0.5');
assert.strictEqual(C.preview(s4), '= 2.5');
assert.strictEqual(C.mainText(s4), '0.5');
const s5 = run(['π', '.', '5']);
assert.strictEqual(s5.expr, 'π×0.5');

process.stdout.write('CALC_CORE_OK');
"""
        out = _run_node_stdin(script)
        self.assertEqual(out.strip(), 'CALC_CORE_OK')

    def test_03_calculator_host_guards(self):
        home_html = HOME_HTML.read_text('utf-8')
        tutor_html = TUTOR_HTML.read_text('utf-8')
        # Home calculator host: blur/visibilitychange stop BS repeat + defaultPrevented keydown guard
        self.assertIn("if (!tlOpen() || $('toolPage').dataset.tool !== 'calc') { endPadPress(); return; }", home_html)
        self.assertIn("window.addEventListener('blur', endPadPress);", home_html)
        self.assertIn("if (e.defaultPrevented || !tlOpen() || $('toolPage').dataset.tool !== 'calc'", home_html)
        # Tutor calculator host: blur/visibilitychange stop BS repeat + justEval sym guard
        self.assertIn("if (!tcState.open) { endP(); return; }", tutor_html)
        self.assertIn("window.addEventListener('blur', endP);", tutor_html)
        self.assertIn("tcFastBtn(tcDom.sym, () => { if (tcState.justEval) tcPress('sd'); });", tutor_html)

    def test_04_study_tools_dict_vocab_sched_runtime(self):
        js_src = STUDY_JS.read_text('utf-8')
        # Static guards for schedules & vocab
        self.assertIn('let vocabDelBusy = false;', js_src)
        self.assertIn("if (!Array.isArray(liveKid.grid[dStr])) liveKid.grid[dStr] = Array(9).fill('');", js_src)
        self.assertIn("if (tab !== 'dict') { clearTimeout(dictTimer); dictTimer = 0; stTool.lookupSeq++; stopDictAudio(); }", js_src)

        fn_ensure_vocab = _extract_js_fn(js_src, 'ensureVocab')
        fn_toggle_vocab = _extract_js_fn(js_src, 'toggleVocabWord')
        fn_select_word = _extract_js_fn(js_src, 'selectDictWord')
        i_stop = js_src.index('  window.stopStudyTools = () => {')
        i_stop_end = js_src.index('\n  window.resumeStudyTools = () => {', i_stop)
        stop_src = js_src[i_stop:i_stop_end]

        script = f"""
const assert = require('assert');
const tlGetEtags = new Map();
const toasts = [];
const toast = m => toasts.push(m);
let syncCount = 0, pyCleared = 0, disarmed = 0, audioStopped = 0, timerCleared = 0;
const syncVocabUi = () => {{ syncCount++; }};
const dcIme = {{ py: 'nihao' }};
const setDictPy = v => {{ dcIme.py = v; if (!v) pyCleared++; }};
const cleanWordToken = w => String(w || '').trim();
const localEntry = () => null;
const renderDictBankBar = () => {{}};
const renderDictSugs = () => {{}};
const triggerOnlineLookup = () => {{}};
const syncInpClearBtn = () => {{}};
const dictTail = () => {{}};
const $ = () => null;
const disarmClear = () => {{ disarmed++; }};
const stopDictAudio = () => {{ audioStopped++; }};
const stopFxTimer = () => {{}};
const stopWcTimer = () => {{}};
const stopTideTimer = () => {{}};
const cancelAnimationFrame = () => {{}};
const stTool = {{ vocab: [], vocabLoaded: false, lookupSeq: 1, q: '' }};
let vocabLoading = null, vocabToggleBusy = false, dictTimer = 123, tideSearchTimer = 0, wcResetArmTimer = 0, wcRaf = 0, tideDragRaf = 0, wcMapImg = null;
const realClearTimeout = clearTimeout;
clearTimeout = id => {{ if (id === 123) timerCleared++; realClearTimeout(id); }};

let releaseToggle;
let postCalls = 0, getCalls = 0;
async function api(url, body) {{
  postCalls++;
  await new Promise(r => {{ releaseToggle = r; }});
  return {{ ok: true, saved: true, items: [{{ w: body.w }}] }};
}}
async function apiGetCached(url) {{
  getCalls++;
  return {{ ok: true, items: [{{ w: 'restored_' + getCalls }}] }};
}}

{fn_ensure_vocab}
{fn_toggle_vocab}
{fn_select_word}
const window = {{}};
{stop_src}

(async () => {{
  // 1. toggleVocabWord blocks rapid concurrent double-tap
  const p1 = toggleVocabWord({{ w: 'apple', trs: [{{ pos: 'n.', tran: '苹果' }}] }});
  const p2 = toggleVocabWord({{ w: 'apple', trs: [{{ pos: 'n.', tran: '苹果' }}] }});
  await Promise.resolve();
  assert.strictEqual(postCalls, 1, 'rapid double-tap must not send second toggle POST');
  releaseToggle();
  await Promise.all([p1, p2]);
  assert.strictEqual(vocabToggleBusy, false);
  assert.strictEqual(stTool.vocab[0].w, 'apple');
  assert.strictEqual(syncCount, 1);

  // 2. ensureVocab(true) re-syncs updated vocab book from server
  await ensureVocab(false);
  assert.strictEqual(stTool.vocabLoaded, true);
  assert.strictEqual(stTool.vocab[0].w, 'restored_1');
  await ensureVocab(false);
  assert.strictEqual(getCalls, 1, 'non-recheck uses loaded cache');
  await ensureVocab(true);
  assert.strictEqual(getCalls, 2, 'recheck=true syncs from server');
  assert.strictEqual(stTool.vocab[0].w, 'restored_2');

  // 3. selectDictWord clears active Chinese IME pinyin buffer
  selectDictWord('banana', false);
  assert.strictEqual(dcIme.py, '');
  assert.strictEqual(pyCleared, 1);

  // 4. stopStudyTools cancels pending dictTimer, bumps lookupSeq, and disarms schedule clearTimer
  const seqBefore = stTool.lookupSeq;
  window.stopStudyTools();
  assert.strictEqual(timerCleared, 1);
  assert.strictEqual(dictTimer, 0);
  assert.strictEqual(stTool.lookupSeq, seqBefore + 1);
  assert.strictEqual(disarmed, 1);
  assert.strictEqual(audioStopped, 1);

  process.stdout.write('STUDY_TOOLS_R128_OK');
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
        out = _run_node_stdin(script)
        self.assertEqual(out.strip(), 'STUDY_TOOLS_R128_OK')

    def test_05_admin_backup_and_home_backend_contracts(self):
        adm_src = ADMIN_PY.read_text('utf-8')
        # Both kid_schedules.json and vocab_book.json added to _backup_specs for sanitized + full
        self.assertIn("'arc': 'home/kid_schedules.json'", adm_src)
        self.assertIn("'arc': 'home/vocab_book.json'", adm_src)
        self.assertRegex(
            adm_src,
            r"if arc in \([^)]*'home/kid_schedules\.json'[^)]*\) and not isinstance\(parsed, dict\):",
        )
        self.assertRegex(
            adm_src,
            r"if arc in \([^)]*'home/vocab_book\.json'[^)]*\) and not isinstance\(parsed, list\):",
        )

        home_src = HOME_PY.read_text('utf-8')
        # Vocab & schedule file-signature hot-reload + lock protection + strict validation
        self.assertIn("_PROD_VOCAB_PATH = Path('/var/lib/thinksmart-home/vocab_book.json')", home_src)
        self.assertIn("def _vocab_fast_cached()", home_src)
        self.assertIn("if act not in ('toggle', 'add', 'remove', 'clear'):", home_src)
        self.assertIn("if act != 'clear' and not isinstance(raw_w, str):", home_src)
        self.assertIn("_PROD_SCHED_PATH = Path('/var/lib/thinksmart-home/kid_schedules.json')", home_src)
        self.assertIn("def _sched_fast_cached()", home_src)
        self.assertIn("with sched_memo_lock:\n                if sched_memo['body'] is None", home_src)
        self.assertIn("if not isinstance(body.get('has_sat'), bool):\n                        raise web.HTTPBadRequest()", home_src)

    def test_06_voice_schedule_honors_custom_holidays_extra(self):
        added = []
        for p in (str(CLIENT_ROOT), str(PLUGINS_PY.parent)):
            if p not in sys.path:
                sys.path.insert(0, p)
                added.append(p)
        fake_alarms = types.SimpleNamespace(_is_china_tz=lambda tz=None: True)
        stubs = {'thinksmart_client.alarms': fake_alarms}
        if 'aiohttp' not in sys.modules:
            try:
                import aiohttp  # noqa: F401
            except ImportError:
                fake_web = types.ModuleType('aiohttp.web')
                fake_web.Response = object
                fake_web.Request = object
                fake_web.Application = object
                fake_web.middleware = lambda f: f
                fake_web.json_response = lambda *a, **k: None
                fake_aiohttp = types.ModuleType('aiohttp')
                fake_aiohttp.web = fake_web
                fake_aiohttp.ClientTimeout = lambda *a, **k: None
                fake_aiohttp.ClientSession = object
                fake_aiohttp.ClientError = Exception
                stubs['aiohttp'] = fake_aiohttp
                stubs['aiohttp.web'] = fake_web
        if 'fcntl' not in sys.modules:
            try:
                import fcntl  # noqa: F401
            except ImportError:
                fake_fcntl = types.ModuleType('fcntl')
                fake_fcntl.LOCK_EX = 2
                fake_fcntl.LOCK_UN = 8
                fake_fcntl.flock = lambda *a, **k: None
                stubs['fcntl'] = fake_fcntl
        try:
            with mock.patch.dict(sys.modules, stubs):
                from thinksmart_client import bridge
                kids = [
                    {'id': 'kid1', 'name': '小一', 'periods': 3, 'am_periods': 2, 'has_sat': False,
                     'grid': {'1': ['语文', '数学', ''], '2': ['英语', '', ''], '3': [], '4': [], '5': ['美术'], '6': []}},
                ]
                # Server returns custom holiday in `off` (e.g. from holidays_extra.json) and custom workday in `work`
                payload = {
                    'kids': kids,
                    'off': {'2026-12-21': '春假'},
                    'work': ['2026-12-26'],
                }
                with mock.patch.object(bridge, '_home_json', return_value=payload):
                    # Monday 2026-12-21 marked as custom off -> says 春假放假
                    out_off = bridge._call_home_schedule({'day': '2026-12-21'})
                    self.assertIn('春假放假，不上课', out_off)
                    self.assertIn('第1节语文', out_off)
                    # Saturday 2026-12-26 marked in work -> says 调休上班
                    out_work = bridge._call_home_schedule({'day': '2026-12-26'})
                    self.assertIn('调休上班', out_work)
                # Without off/work, falls back cleanly to workdays.is_workday (preserves test_r106 contract)
                from thinksmart_client import workdays
                with mock.patch.object(bridge, '_home_json', return_value={'kids': kids}), \
                     mock.patch.object(workdays, 'is_workday', side_effect=lambda d: d.isoformat() == '2027-01-02'):
                    out_fb_off = bridge._call_home_schedule({'day': '2027-01-01'})
                    self.assertTrue(out_fb_off.startswith('1月1日周五放假，不上课'), out_fb_off)
                    out_fb_work = bridge._call_home_schedule({'day': '2027-01-02'})
                    self.assertIn('以通知为准', out_fb_work)
        finally:
            for p in added:
                if p in sys.path:
                    sys.path.remove(p)


try:
    from aiohttp.test_utils import AioHTTPTestCase
    _HAS_AIOHTTP = True
except ImportError:
    AioHTTPTestCase = unittest.TestCase
    _HAS_AIOHTTP = False


@unittest.skipUnless(_HAS_AIOHTTP, 'aiohttp not installed in this python environment')
class R128HomeServerIntegrationTests(AioHTTPTestCase):
    HDR = {'Host': '127.0.0.1:8095'}

    async def get_application(self):
        import importlib.util
        self._td = tempfile.TemporaryDirectory()
        self._tpath = pathlib.Path(self._td.name)
        self._old_plg = os.environ.get('THINKSMART_PLUGINS_FILE')
        plg = self._tpath / 'plugins.json'
        plg.write_text(json.dumps({'version': 2, 'plugins': {'dict': True, 'schedule': True}}), 'utf-8')
        os.environ['THINKSMART_PLUGINS_FILE'] = str(plg)
        if str(PLUGINS_PY.parent) not in sys.path:
            sys.path.insert(0, str(PLUGINS_PY.parent))
        import thinksmart_plugins
        thinksmart_plugins._CACHE.update({'path': '', 'sig': None, 'flags': None})
        spec = importlib.util.spec_from_file_location('ts_home_r128_test', str(HOME_PY))
        self.home_mod = importlib.util.module_from_spec(spec)
        sys.modules['ts_home_r128_test'] = self.home_mod
        spec.loader.exec_module(self.home_mod)
        self.home_mod.STATE = self._tpath
        self.home_mod.CONFIG_PATH = self._tpath / 'config.json'
        self.home_mod.MSG_PATH = self._tpath / 'messages.json'
        self.home_mod.COUNTDOWN_PATH = self._tpath / 'countdowns.json'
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

    async def test_01_vocab_hot_reload_and_strict_validation(self):
        r1 = await self.client.get('/api/home/vocab', headers=self.HDR)
        self.assertEqual(r1.status, 200)
        et1 = r1.headers.get('ETag')
        self.assertEqual((await r1.json())['items'], [])

        # External restore of vocab_book.json takes effect immediately
        (self._tpath / 'vocab_book.json').write_text(json.dumps([{'w': 'serendipity', 'm': '意外发现'}]), 'utf-8')
        r2 = await self.client.get('/api/home/vocab', headers={**self.HDR, 'If-None-Match': et1})
        self.assertEqual(r2.status, 200)
        self.assertNotEqual(r2.headers.get('ETag'), et1)
        self.assertEqual((await r2.json())['items'][0]['w'], 'serendipity')

        # Reject invalid action and non-string w
        for bad in (
            {'action': 'bogus', 'w': 'test'},
            {'action': 'toggle', 'w': ['apple']},
            {'action': 'toggle', 'w': True},
        ):
            rb = await self.client.post('/api/home/vocab', headers=self.HDR, json=bad)
            self.assertEqual(rb.status, 400, bad)

    async def test_02_schedules_hot_reload_and_bool_rejection(self):
        r1 = await self.client.get('/api/home/schedules', headers=self.HDR)
        self.assertEqual(r1.status, 200)
        et1 = r1.headers.get('ETag')

        # External restore of kid_schedules.json takes effect immediately
        (self._tpath / 'kid_schedules.json').write_text(json.dumps({
            'version': 2,
            'kids': [{'id': 'kid1', 'name': '糖糖', 'periods': 6, 'am_periods': 3, 'has_sat': False, 'grid': {'1': ['围棋']}}],
        }), 'utf-8')
        r2 = await self.client.get('/api/home/schedules', headers={**self.HDR, 'If-None-Match': et1})
        self.assertEqual(r2.status, 200)
        self.assertNotEqual(r2.headers.get('ETag'), et1)
        self.assertEqual((await r2.json())['kids'][0]['name'], '糖糖')

        # Reject bool for periods / am_periods and non-bool for has_sat
        for bad in (
            {'action': 'update_kid', 'kid': 'kid1', 'periods': True},
            {'action': 'update_kid', 'kid': 'kid1', 'am_periods': False},
            {'action': 'update_kid', 'kid': 'kid1', 'has_sat': 'false'},
        ):
            rb = await self.client.post('/api/home/schedules', headers=self.HDR, json=bad)
            self.assertEqual(rb.status, 400, bad)


if __name__ == '__main__':
    unittest.main(verbosity=2)
