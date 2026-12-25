"""Regression suite r125: Deep audit of Video Call (Intercom) & Message Board modules.

Covers:
  1. thinksmart-intercom-ui.py: 1 MiB thread stack + Bluetooth remote / keyboard hangup keys.
  2. thinksmart-intercom.py: 1 MiB thread stack, messages plugin guards across all 9 relay routes,
     mid-session intercom plugin guard in _ws_guard, who whitespace stripping, and HTML_PAGE JS fixes
     (month-end monthly reminder clamping, 60s WAV sample clamping, _unlockAudioFn cleanup,
      saveQuick/cancelRemind timeout & double-submit guards, audio buffer release, 40-item optimistic list,
      msgRecallT cleanup, and preservation of r40/r45/r114/ui_review4 contracts).
  3. thinksmart-home.py: remind_next month-end/leap-year behavior, strict who validation & stripping,
     non-finite due check, previous list check in post_message_family, _who_of disk sync under lock,
     non-string text validation in post_message_tool, and _plg_on('messages') gate in _fire_reminders.
  4. home/web/index.html: 40-item prependLocalSentMsg, msgRecallT cleanup on modal close,
     cancel-recording double-click guard, invalidateStateEtag on recall/cancel.
  5. monitor/web/home_overlay.js: voicePlaySeq replay race fix + instant hide on messages plugin disable.
  6. admin/thinksmart-admin.py: home/quick_replies.json full backup/restore + top-level list validation
     for home/messages.json, home/message_family.json, home/quick_replies.json.
  7. muse_hook_handlers.py: hook_home_message plugin guard & strict who validation; hook_camera_call
     already_in_call no-interruption guard & strict caller/message checks; zero leaked guards in sibling hooks.
"""
from __future__ import annotations

import ast
import calendar as _pycal
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DEV = REPO / 'device'
INTERCOM_PY = DEV / 'intercom' / 'thinksmart-intercom.py'
INTERCOM_UI_PY = DEV / 'intercom' / 'thinksmart-intercom-ui.py'
HOME_PY = DEV / 'home' / 'thinksmart-home.py'
HOME_HTML = DEV / 'home' / 'web' / 'index.html'
OVERLAY_JS = DEV / 'monitor' / 'web' / 'home_overlay.js'
ADMIN_PY = DEV / 'admin' / 'thinksmart-admin.py'
MUSE_HOOKS_PY = DEV / 'xiaozhi-client' / 'thinksmart_client' / 'muse_hook_handlers.py'


def _find_node() -> str | None:
    p = shutil.which('node')
    if p:
        return p
    wsl_node = '/mnt/c/Program Files/nodejs/node.exe'
    if os.path.isfile(wsl_node):
        return wsl_node
    return None


def _run_node(script: str, stdin_text: str | None = None) -> subprocess.CompletedProcess:
    node_bin = _find_node()
    if not node_bin:
        raise unittest.SkipTest('node runtime unavailable')
    return subprocess.run(
        [node_bin, '-e', script],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=15,
    )


def _extract_intercom_html() -> str:
    src = INTERCOM_PY.read_text(encoding='utf-8')
    m = re.search(r'HTML_PAGE\s*=\s*r?"""(.*?)"""', src, re.S)
    assert m, 'HTML_PAGE literal not found'
    return m.group(1)


class IntercomUiAuditTests(unittest.TestCase):
    def test_stack_size_and_remote_key_hangup(self):
        src = INTERCOM_UI_PY.read_text(encoding='utf-8')
        self.assertIn('threading.stack_size(1048576)', src)
        self.assertIn('self.connect("key-press-event", self._on_key_press)', src)

        # Extract _on_key_press and verify its runtime behavior with fake Gdk keys
        tree = ast.parse(src)
        cls_node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'IntercomWindow')
        fn_node = next(n for n in cls_node.body if isinstance(n, ast.FunctionDef) and n.name == '_on_key_press')
        mod_ast = ast.Module(body=[fn_node], type_ignores=[])
        fake_gdk = types.SimpleNamespace(
            KEY_Escape=0xFF1B,
            KEY_BackSpace=0xFF08,
            KEY_XF86Back=0x1008FF26,
            KEY_XF86HomePage=0x1008FF18,
            KEY_AudioStop=0x1008FF15,
        )
        ns = {'Gdk': fake_gdk}
        exec(compile(mod_ast, str(INTERCOM_UI_PY), 'exec'), ns)
        _on_key_press = ns['_on_key_press']

        hung = []
        fake_self = types.SimpleNamespace(on_hangup=lambda _arg: hung.append(True))
        for kv in (0xFF1B, 0xFF08, 0x1008FF26, 0x1008FF18, 0x1008FF15):
            hung.clear()
            ret = _on_key_press(fake_self, None, types.SimpleNamespace(keyval=kv))
            self.assertTrue(ret, f'keyval {hex(kv)} should trigger hangup')
            self.assertEqual(len(hung), 1)
        for kv in (0, 0x61, 0xFF0D):  # 0, 'a', Return
            hung.clear()
            ret = _on_key_press(fake_self, None, types.SimpleNamespace(keyval=kv))
            self.assertFalse(ret, f'keyval {hex(kv)} should NOT hang up')
            self.assertEqual(len(hung), 0)


class IntercomServerAndPhoneUiAuditTests(unittest.TestCase):
    def test_server_guards_stack_size_and_contracts(self):
        src = INTERCOM_PY.read_text(encoding='utf-8')
        self.assertIn('threading.stack_size(1048576)', src)

        # Preserve r45 & r114 & ui_review4 contracts
        self.assertIn("if (window.top === window.self) { location.replace('/admin/#", src)
        self.assertIn('is_priv_ws = bool(request.get("ts_is_privileged"))', src)
        self.assertIn('if not is_priv_ws:', src)
        self.assertIn('(now_g - call_started_mono) > 1800.0', src)
        self.assertIn('<details class="msg-quick" id="alarmSoundBox">', src)
        self.assertIn('<details class="msg-quick" id="msgQuickBox">', src)

        # All message relay entry points enforce _plugin_enabled("messages")
        for fn in ('handle_messages', 'handle_message_voice', 'handle_message_audio', 'handle_message_ack', '_relay_small_post'):
            m = re.search(rf'async def {fn}\(.*?\n(?:    .*\n){{1,8}}', src)
            self.assertIsNotNone(m, f'{fn} not found')
            self.assertIn('if not _plugin_enabled("messages"):', m.group(0), f'{fn} missing messages plugin guard')

        # Mid-session intercom plugin guard in _ws_guard
        m_g = re.search(r'async def _ws_guard\(\):.*?(?=\n            guard_task =)', src, re.S)
        self.assertIsNotNone(m_g)
        self.assertIn('if not _plugin_enabled("intercom"):', m_g.group(0))

        # who stripping in handle_messages and handle_message_voice
        self.assertIn('who_s = data["who"].strip()', src)
        self.assertIn('who = (request.query.get("who") or "").strip()', src)

    def test_phone_html_scripts_syntax_and_static_fixes(self):
        html = _extract_intercom_html()
        scripts = [s for s in re.findall(r'<script(?:\s[^>]*)?>(.*?)</script>', html, re.S | re.I) if s.strip()]
        self.assertGreaterEqual(len(scripts), 1)
        for idx, sc in enumerate(scripts):
            res = _run_node(
                'const vm=require("vm"), fs=require("fs"); new vm.Script(fs.readFileSync(0,"utf8"));',
                stdin_text=sc,
            )
            self.assertEqual(res.returncode, 0, f'HTML_PAGE script #{idx} failed: {res.stderr}')

        # Verify cleaned-up bugs & guards
        self.assertIn('id="quickSaveBtn"', html)
        self.assertIn('_unlockAudioFn', html)
        self.assertIn("msgAudioEl.removeAttribute('src'); msgAudioEl.load();", html)
        self.assertIn('const maxSamples = 16000 * 60;', html)
        self.assertIn('.slice(0, 40)', html)
        self.assertNotIn('${fromScr ? \'\' : \'\'}', html)
        self.assertIn('<span class="mtime">${msgEsc(timeLbl)}</span>', html)
        self.assertNotIn(
            'if (alPollTimer) { clearInterval(alPollTimer); alPollTimer = 0; }\n    if (alPollTimer)',
            html,
        )
        self.assertEqual(
            html.count("if (alPollTimer) { clearInterval(alPollTimer); alPollTimer = 0; }"),
            3,  # pagehide + syncAlarmPollTimer + visibilitychange (duplicate removed)
        )
        self.assertGreaterEqual(html.count('if (msgRecallT) { clearTimeout(msgRecallT); msgRecallT = 0; }'), 2)

    def test_phone_voice_rec_60s_wav_cap_runtime(self):
        """Node vm runtime test: 60s recording clamps final chunk to 960,000 samples (WAV <= 2 MiB)."""
        html = _extract_intercom_html()
        m_wav = re.search(r'function buildWav16k\(chunks, totalSamples\) \{.*?\n\}', html, re.S)
        self.assertIsNotNone(m_wav)
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const wavCode = fs.readFileSync(0, 'utf8');
const ctx = { ArrayBuffer, DataView, Int16Array, Blob };
vm.createContext(ctx);
vm.runInContext(wavCode + '\nthis.buildWav16k = buildWav16k;', ctx);

// Simulate streaming 683-sample chunks past 60s with the exact clamping logic from togglePhoneVoiceRec
const maxSamples = 16000 * 60;
const vRecChunks = [];
let vRecSamples = 0;
while (vRecSamples < maxSamples) {
  const out = new Array(683).fill(1024);
  const take = Math.min(out.length, Math.max(0, maxSamples - vRecSamples));
  if (take > 0) {
    const pcm = new Int16Array(take === out.length ? out : out.slice(0, take));
    vRecChunks.push(pcm);
    vRecSamples += take;
  }
}
if (vRecSamples !== 960000) throw new Error('expected 960000, got ' + vRecSamples);
const blob = ctx.buildWav16k(vRecChunks, vRecSamples);
if (blob.size !== 44 + 960000 * 2 || blob.size > 2 * 1024 * 1024) {
  throw new Error('unexpected WAV size: ' + blob.size);
}
console.log('OK');
"""
        res = _run_node(harness, stdin_text=m_wav.group(0))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('OK', res.stdout)

    def test_phone_msg_due_monthly_month_end_runtime(self):
        """Node vm runtime test: Jan 31 monthly repeat after time passed clamps to Feb 28 / Feb 29, never Mar 3."""
        html = _extract_intercom_html()
        m_dev = re.search(
            r'let devTz = \{[^;]*;\s*function devFmt\(\).*?function msgDue\(\) \{.*?\n\}',
            html,
            re.S,
        )
        self.assertIsNotNone(m_dev, 'devTz..msgDue block not found')
        m_pick = re.search(r'function msgRepeatPick\(\) \{.*?\n\}\nfunction msgDayOff\(\) \{.*?\n\}', html, re.S)
        self.assertIsNotNone(m_pick, 'msgRepeatPick/msgDayOff not found')

        snippet = m_pick.group(0) + '\n' + m_dev.group(0)
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(0, 'utf8');

function runCase(nowIso, clockStr, dayVal, dateVal, repeatVal) {
  const fixedNow = Date.parse(nowIso);
  const FakeDate = class extends Date {
    constructor(...args) { super(...(args.length ? args : [fixedNow])); }
    static now() { return fixedNow; }
  };
  const elems = {
    msgWhen: { classList: { contains: () => true } },
    msgClock: { value: clockStr },
    msgRepeat: { value: repeatVal },
    msgDay: { value: dayVal },
    msgDate: { value: dateVal || '' },
    msgTzHint: { hidden: true, textContent: '' },
  };
  const ctx = {
    Date: FakeDate,
    Intl,
    Math,
    Number,
    $: (id) => elems[id],
    msgPad: (n) => String(n).padStart(2, '0'),
  };
  vm.createContext(ctx);
  vm.runInContext(code + '\nthis.__out = msgDue(); this.__parts = devParts(this.__out * 1000);', ctx);
  return { due: ctx.__out, parts: ctx.__parts };
}

// 1. 2026-01-31 10:00 UTC+8, monthly 07:00 today (already passed) -> must clamp to 2026-02-28 07:00
const r1 = runCase('2026-01-31T02:00:00Z', '07:00', '0', '', 'monthly');
if (!(r1.parts.y === 2026 && r1.parts.mo === 1 && r1.parts.d === 28 && r1.parts.h === 7 && r1.parts.mi === 0)) {
  throw new Error('Case 1 failed: ' + JSON.stringify(r1));
}
// 2. 2028-01-31 10:00 UTC+8 (leap year), monthly 07:00 today -> must clamp to 2028-02-29 07:00
const r2 = runCase('2028-01-31T02:00:00Z', '07:00', '0', '', 'monthly');
if (!(r2.parts.y === 2028 && r2.parts.mo === 1 && r2.parts.d === 29 && r2.parts.h === 7 && r2.parts.mi === 0)) {
  throw new Error('Case 2 failed: ' + JSON.stringify(r2));
}
// 3. 2026-03-31 10:00 UTC+8, monthly 07:00 today -> must clamp to 2026-04-30 07:00
const r3 = runCase('2026-03-31T02:00:00Z', '07:00', '0', '', 'monthly');
if (!(r3.parts.y === 2026 && r3.parts.mo === 3 && r3.parts.d === 30 && r3.parts.h === 7 && r3.parts.mi === 0)) {
  throw new Error('Case 3 failed: ' + JSON.stringify(r3));
}
// 4. 2026-12-31 10:00 UTC+8, monthly 07:00 today -> 2027-01-31 07:00 (year rollover)
const r4 = runCase('2026-12-31T02:00:00Z', '07:00', '0', '', 'monthly');
if (!(r4.parts.y === 2027 && r4.parts.mo === 0 && r4.parts.d === 31 && r4.parts.h === 7 && r4.parts.mi === 0)) {
  throw new Error('Case 4 failed: ' + JSON.stringify(r4));
}
console.log('OK');
"""
        res = _run_node(harness, stdin_text=snippet)
        self.assertEqual(res.returncode, 0, f'msgDue runtime check failed: {res.stderr}')
        self.assertIn('OK', res.stdout)

    def test_phone_save_quick_and_cancel_remind_guards_runtime(self):
        """Node vm runtime test: saveQuick & cancelRemind prevent concurrent double-submit and re-enable on error."""
        html = _extract_intercom_html()
        m = re.search(
            r'async function msgPostSmall\(path, body\) \{.*?\n\}',
            html,
            re.S,
        )
        m2 = re.search(
            r'let quickSaving = false;\nasync function saveQuick\(\) \{.*?\n\}\nasync function cancelRemind\(id, btn\) \{.*?\n\}',
            html,
            re.S,
        )
        self.assertIsNotNone(m)
        self.assertIsNotNone(m2)
        code = m.group(0) + '\n' + m2.group(0)
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(0, 'utf8');

(async () => {
  let fetches = 0;
  let resolveFetch = null;
  const toasts = [];
  const ta = { value: '收到\n马上来\n', dataset: { dirty: '1' } };
  const btn = { disabled: false, isConnected: true };
  const cBtn = { disabled: false, isConnected: true };
  let reloaded = 0;
  const ctx = {
    AbortController, setTimeout, clearTimeout,
    $: (id) => id === 'quickEdit' ? ta : (id === 'quickSaveBtn' ? btn : null),
    toast: (t) => toasts.push(t),
    fillQuick: (q) => { ta.filled = q; },
    loadMsgs: () => { reloaded++; },
    msgEtag: 'e1', msgSig: 's1',
    fetch: () => {
      fetches++;
      return new Promise((res) => { resolveFetch = res; });
    },
  };
  vm.createContext(ctx);
  vm.runInContext(code + '\nthis.saveQuick = saveQuick; this.cancelRemind = cancelRemind;', ctx);

  // Double-click saveQuick -> only 1 fetch!
  const p1 = ctx.saveQuick();
  const p2 = ctx.saveQuick();
  if (fetches !== 1 || !btn.disabled) throw new Error('saveQuick double-click guard failed');
  resolveFetch({ ok: true, json: async () => ({ ok: true, quick: ['收到', '马上来'] }) });
  await Promise.all([p1, p2]);
  if (btn.disabled || ta.dataset.dirty !== '' || ctx.msgEtag !== '') throw new Error('saveQuick post-state invalid');

  // Double-click cancelRemind + failure re-enables button
  fetches = 0;
  const c1 = ctx.cancelRemind('aabbccddeeff', cBtn);
  const c2 = ctx.cancelRemind('aabbccddeeff', cBtn);
  if (fetches !== 1 || !cBtn.disabled) throw new Error('cancelRemind double-click guard failed');
  resolveFetch({ ok: false, json: async () => ({ ok: false, error: '已经提醒过了' }) });
  await Promise.all([c1, c2]);
  if (cBtn.disabled) throw new Error('cancelRemind failed to re-enable button');
  if (!toasts.some(t => t.includes('已经提醒过了'))) throw new Error('cancelRemind missed error toast');
  console.log('OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
        res = _run_node(harness, stdin_text=code)
        self.assertEqual(res.returncode, 0, f'saveQuick/cancelRemind test failed: {res.stderr}')
        self.assertIn('OK', res.stdout)


class HomeMessageBoardAuditTests(unittest.TestCase):
    def test_remind_next_monthly_year_cycle(self):
        """Verify remind_next handles 31st across Feb (non-leap & leap), Apr, and full 31-day span."""
        src = HOME_PY.read_text(encoding='utf-8')
        tree = ast.parse(src)
        wanted = {'_repeat_hits', 'remind_next'}
        fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
        self.assertEqual(len(fns), 2)
        utc8 = dt.timezone(dt.timedelta(hours=8))
        ns = {
            'dt': dt,
            '_pycal': _pycal,
            '_local_tz': lambda: utc8,
            '_make_local_dt': lambda d, h, m, tz, s=0, us=0: dt.datetime(d.year, d.month, d.day, h, m, s, us, tzinfo=tz),
            '_is_workday': lambda d: d.isoweekday() <= 5,
        }
        exec(compile(ast.Module(body=fns, type_ignores=[]), str(HOME_PY), 'exec'), ns)
        remind_next = ns['remind_next']

        # Non-leap 2026: Jan 31 -> Feb 28 -> Mar 31 -> Apr 30 -> May 31
        cur = dt.datetime(2026, 1, 31, 8, 30, tzinfo=utc8).timestamp()
        seq = []
        for _ in range(4):
            cur = remind_next(cur, 'monthly', [31])
            self.assertIsNotNone(cur)
            d = dt.datetime.fromtimestamp(cur, utc8)
            seq.append((d.year, d.month, d.day, d.hour, d.minute))
        self.assertEqual(seq, [
            (2026, 2, 28, 8, 30),
            (2026, 3, 31, 8, 30),
            (2026, 4, 30, 8, 30),
            (2026, 5, 31, 8, 30),
        ])

        # Leap year 2028: Jan 31 -> Feb 29 -> Mar 31
        cur2 = dt.datetime(2028, 1, 31, 9, 0, tzinfo=utc8).timestamp()
        n1 = dt.datetime.fromtimestamp(remind_next(cur2, 'monthly', [31]), utc8)
        n2 = dt.datetime.fromtimestamp(remind_next(n1.timestamp(), 'monthly', [31]), utc8)
        self.assertEqual((n1.year, n1.month, n1.day), (2028, 2, 29))
        self.assertEqual((n2.year, n2.month, n2.day), (2028, 3, 31))

    def test_home_backend_validation_and_guards(self):
        src = HOME_PY.read_text(encoding='utf-8')
        self.assertIn('for i in range(1, 35):', src)
        self.assertIn('def _clean_strict_who(v):', src)
        self.assertIn('not math.isfinite(due)', src)
        self.assertIn('if prev is not None and not isinstance(prev, list):', src)
        self.assertIn("if not _plg_on('messages'):", src)
        # _who_of syncs disk under inbox.lock
        m_who = re.search(r'def _who_of\(v\):.*?(?=\n    def )', src, re.S)
        self.assertIsNotNone(m_who)
        self.assertIn('with inbox.lock:', m_who.group(0))
        self.assertIn('inbox._sync_disk_locked()', m_who.group(0))
        # post_message_tool rejects non-string text
        self.assertIn("raise ValueError('留言内容需为文字')", src)
        self.assertIn("raise ValueError('提醒内容需为文字')", src)


class HomeWebAndOverlayAuditTests(unittest.TestCase):
    def test_home_web_message_board_fixes(self):
        html = HOME_HTML.read_text(encoding='utf-8')
        scripts = [s for s in re.findall(r'<script(?:\s[^>]*)?>(.*?)</script>', html, re.S | re.I) if s.strip()]
        for idx, sc in enumerate(scripts):
            res = _run_node(
                'const vm=require("vm"), fs=require("fs"); new vm.Script(fs.readFileSync(0,"utf8"));',
                stdin_text=sc,
            )
            self.assertEqual(res.returncode, 0, f'home/web/index.html script #{idx} failed: {res.stderr}')

        self.assertIn("msgCache = [item, ...(Array.isArray(msgCache) ? msgCache.filter(x => x.id !== item.id) : [])].slice(0, 40);", html)
        self.assertIn('clearTimeout(msgRecallT); msgRecallT = 0;', html)
        self.assertIn('if (!scrRecOn || cBtn.disabled) return;', html)
        self.assertIn("invalidateStateEtag(); etagCache.delete('/api/home/messages?limit=20'); refreshMsgCache(true);", html)

    def test_overlay_voice_replay_race_and_plugin_disable(self):
        js = OVERLAY_JS.read_text(encoding='utf-8')
        chk = _run_node(
            'const vm=require("vm"), fs=require("fs"); new vm.Script(fs.readFileSync(0,"utf8"));',
            stdin_text=js,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)

        self.assertIn('voicePlaySeq = 0', js)
        self.assertIn('const mySeq = ++voicePlaySeq;', js)
        self.assertIn('if (mySeq === voicePlaySeq && playingVoiceItem && playingVoiceItem.id === targetVoiceId', js)
        self.assertIn("if (!pluginOn('messages')) {", js)
        self.assertIn('stopOverlayClip();', js)

        # Runtime behavioral simulation of the replay race guard
        harness = r"""
let playingVoiceItem = { id: 'aaaaaaaaaaaa', duration: 5 };
let shownMsg = 'aaaaaaaaaaaa';
let msgBusy = false;
let voicePlaySeq = 0;
let dismissed = 0;
const finishVoiceHold = () => { ++voicePlaySeq; playingVoiceItem = null; dismissed++; };
let resolvers = [];
const inboxRequest = () => new Promise(res => resolvers.push(res));

async function onReplayClick() {
  if (!shownMsg || msgBusy) return;
  if (playingVoiceItem && playingVoiceItem.id === shownMsg) {
    const targetVoiceId = shownMsg;
    const mySeq = ++voicePlaySeq;
    msgBusy = true;
    try {
      const j = await inboxRequest();
      if (mySeq === voicePlaySeq && playingVoiceItem && playingVoiceItem.id === targetVoiceId && (!j || !j.ok)) finishVoiceHold();
    } catch (e) {
      if (mySeq === voicePlaySeq && playingVoiceItem && playingVoiceItem.id === targetVoiceId) finishVoiceHold();
    } finally {
      msgBusy = false;
    }
  }
}

(async () => {
  // Tap 1 starts replay, Tap 2 blocked while msgBusy
  const p1 = onReplayClick();
  const p2 = onReplayClick();
  if (resolvers.length !== 1) throw new Error('concurrent replay was not blocked');
  // User manually dismisses or switches to a new message before Tap 1 resolves
  const oldSeq = voicePlaySeq;
  ++voicePlaySeq;
  playingVoiceItem = { id: 'bbbbbbbbbbbb', duration: 3 };
  shownMsg = 'bbbbbbbbbbbb';
  // Stale Tap 1 resolves with {ok: false} -> MUST NOT dismiss new item!
  resolvers[0]({ ok: false });
  await Promise.all([p1, p2]);
  if (dismissed !== 0 || !playingVoiceItem || playingVoiceItem.id !== 'bbbbbbbbbbbb' || voicePlaySeq <= oldSeq) {
    throw new Error('stale replay dismissed active voice item!');
  }
  console.log('OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
        res = _run_node(harness)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('OK', res.stdout)


class AdminBackupMessagesAuditTests(unittest.TestCase):
    def test_quick_replies_in_backup_and_list_validation(self):
        src = ADMIN_PY.read_text(encoding='utf-8')
        self.assertIn("'arc': 'home/quick_replies.json'", src)
        self.assertIn("if arc in ('home/messages.json', 'home/message_family.json', 'home/quick_replies.json', 'home/vocab_book.json') and not isinstance(parsed, list):", src)

        # Runtime verification on WSL / when aiohttp + yaml are available, or direct check via ast/loader
        try:
            import aiohttp  # noqa: F401
        except ImportError:
            # Verify scopes via AST so this still runs on Windows without aiohttp
            m = re.search(r"\{'arc': 'home/quick_replies\.json'.*?\}", src, re.S)
            self.assertIsNotNone(m)
            self.assertIn("'scopes': ('full',)", m.group(0))
            return

        import importlib.util
        if str(DEV / 'system' / 'bin') not in sys.path:   # thinksmart_chat and the other shared modules, when this file runs alone
            sys.path.insert(0, str(DEV / 'system' / 'bin'))
        spec = importlib.util.spec_from_file_location('ts_admin_r125', str(ADMIN_PY))
        adm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adm)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            home_d = td_p / 'home'
            home_d.mkdir()
            (home_d / 'messages.json').write_text(json.dumps([{'id': 'a' * 12, 'text': 'hi', 'at': 1.0}]), encoding='utf-8')
            (home_d / 'message_family.json').write_text(json.dumps(['爸爸', '妈妈']), encoding='utf-8')
            (home_d / 'quick_replies.json').write_text(json.dumps(['收到啦', '马上来']), encoding='utf-8')

            with mock.patch.object(adm, 'HOME_STATE', home_d), \
                 mock.patch.object(adm, 'RESTORE_BACKUP_DIR', td_p / 'rbk'):
                specs = {s['arc']: s for s in adm._backup_specs()}
                self.assertIn('home/quick_replies.json', specs)
                self.assertEqual(specs['home/quick_replies.json']['scopes'], ('full',))

                # Build a corrupted full archive where quick_replies.json is a dict instead of list -> must fail 400!
                bad_payload = json.dumps({'oops': True}).encode('utf-8')
                man = {
                    'format': adm.BACKUP_FORMAT,
                    'mode': 'full',
                    'files': [{
                        'arc': 'home/quick_replies.json',
                        'size': len(bad_payload),
                        'sha256': hashlib.sha256(bad_payload).hexdigest(),
                    }],
                }
                man_b = json.dumps(man).encode('utf-8')
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode='w:gz') as tf:
                    for nm, blob in (('BACKUP_MANIFEST.json', man_b), ('home/quick_replies.json', bad_payload)):
                        ti = tarfile.TarInfo(nm)
                        ti.size = len(blob)
                        tf.addfile(ti, io.BytesIO(blob))
                with self.assertRaises(adm.ApiError) as cm:
                    adm.restore_backup_archive(buf.getvalue(), preserve_secrets=False)
                self.assertEqual(cm.exception.status, 400)
                self.assertIn('需为列表', str(cm.exception))


class MuseHookHandlersAuditTests(unittest.TestCase):
    def test_hook_home_message_and_camera_call_guards(self):
        src = MUSE_HOOKS_PY.read_text(encoding='utf-8')

        # Exactly ONE _plg_on('messages') guard, strictly inside hook_home_message (never leaked to countdown/schedule/checkins)
        self.assertEqual(src.count("if not _plg_on('messages'):"), 1)
        m_hm = re.search(r'async def hook_home_message\(request\):.*?(?=\n    async def hook_home_countdown)', src, re.S)
        self.assertIsNotNone(m_hm)
        self.assertIn("if not _plg_on('messages'):", m_hm.group(0))
        self.assertIn("if raw_who is not None and not isinstance(raw_who, str):", m_hm.group(0))

        # hook_camera_call already_in_call guard + caller/message type validation
        m_cc = re.search(r'async def hook_camera_call\(request\):.*?(?=\n    async def hook_mic_listen)', src, re.S)
        self.assertIsNotNone(m_cc)
        cc_body = m_cc.group(0)
        self.assertIn("if raw_caller is not None and not isinstance(raw_caller, str):", cc_body)
        self.assertIn("if raw_msg is not None and not isinstance(raw_msg, str):", cc_body)
        self.assertIn("'already_in_call': True", cc_body)
        # Ensure already_in_call check happens BEFORE ringing / TTS / card creation
        self.assertLess(cc_body.index('if in_call:'), cc_body.index('saved_call_card = await _log_inbox'))


if __name__ == '__main__':
    unittest.main()
