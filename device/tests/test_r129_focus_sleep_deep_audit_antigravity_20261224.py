#!/usr/bin/env python3
"""Regression & deep-audit tests for R129: Focus Timer & Sleep Aid full-stack fixes (2026-12-24)."""
from __future__ import annotations

import ast
import asyncio
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

REPO = pathlib.Path(__file__).resolve().parents[2]
QQ_PY = REPO / 'device/qqmusic/thinksmart-qqmusic.py'
HOME_PY = REPO / 'device/home/thinksmart-home.py'
STUDY_PY = REPO / 'device/study/thinksmart-study.py'
BLANKER_PY = REPO / 'device/kiosk/idle-blanker.py'
KIOSK_PY = REPO / 'device/kiosk/thinksmart-kiosk.py'
OVERLAY_JS = REPO / 'device/monitor/web/home_overlay.js'
HOME_HTML = REPO / 'device/home/web/index.html'
REMOTE_MIC_PY = REPO / 'device/xiaozhi-client/thinksmart_client/remote_mic.py'
BRIDGE_PY = REPO / 'device/xiaozhi-client/thinksmart_client/bridge.py'
MUSE_HOOK_PY = REPO / 'device/xiaozhi-client/thinksmart_client/muse_hook_handlers.py'
ADMIN_PY = REPO / 'device/admin/thinksmart-admin.py'
ADMIN_HTML = REPO / 'device/admin/web/index.html'


def _find_node() -> str | None:
    for cand in ('node', 'node.exe', '/mnt/c/Program Files/nodejs/node.exe'):
        p = shutil.which(cand) if not cand.startswith('/') else (cand if os.path.isfile(cand) else None)
        if p:
            return p
    return None


def _run_node(code: str) -> subprocess.CompletedProcess:
    node = _find_node()
    if not node:
        raise unittest.SkipTest('node not available')
    return subprocess.run(
        [node, '-'],
        input=code,
        text=True,
        encoding='utf-8',
        capture_output=True,
        timeout=20,
    )


def _ensure_stub_deps() -> dict[str, object]:
    """Install lightweight stubs for aiohttp/fcntl/yarl only if absent (e.g. Windows)."""
    saved: dict[str, object] = {}

    def _put(name: str, mod: object) -> None:
        if name not in sys.modules:
            saved[name] = None
            sys.modules[name] = mod

    try:
        import fcntl  # noqa: F401
    except ImportError:
        fc = types.ModuleType('fcntl')
        fc.LOCK_EX = 2
        fc.LOCK_SH = 1
        fc.LOCK_UN = 8
        fc.LOCK_NB = 4
        fc.flock = lambda *a, **k: None
        _put('fcntl', fc)

    try:
        import aiohttp  # noqa: F401
    except ImportError:
        aio = types.ModuleType('aiohttp')
        web = types.ModuleType('aiohttp.web')

        class _HTTPException(Exception):
            def __init__(self, text='', status=400):
                super().__init__(text)
                self.text = text
                self.status = status

        for ename, code in (
            ('HTTPBadRequest', 400),
            ('HTTPForbidden', 403),
            ('HTTPNotFound', 404),
            ('HTTPConflict', 409),
            ('HTTPUnsupportedMediaType', 415),
            ('HTTPTooManyRequests', 429),
            ('HTTPInternalServerError', 500),
            ('HTTPServiceUnavailable', 503),
        ):
            setattr(web, ename, type(ename, (_HTTPException,), {'status': code}))

        class _Resp:
            def __init__(self, body=b'', text='', status=200, headers=None, content_type='', charset=''):
                self.body = body
                self.text = text
                self.status = status
                self.headers = dict(headers or {})
                self.content_type = content_type

        def _json_response(data, status=200, headers=None, **kw):
            return _Resp(text=json.dumps(data, ensure_ascii=False), status=status, headers=headers)

        web.Response = _Resp
        web.json_response = _json_response
        web.middleware = lambda fn: fn
        web.Request = object
        web.Application = dict
        web.AppKey = lambda name, tp=object: name
        web.StreamResponse = _Resp
        web.WebSocketResponse = _Resp
        web.FileResponse = _Resp
        web.AppRunner = object
        web.TCPSite = object
        web.SockSite = object

        aio.web = web
        aio.ClientSession = object
        aio.ClientTimeout = lambda **kw: types.SimpleNamespace(**kw)
        aio.ClientError = OSError
        aio.FormData = dict
        aio.TCPConnector = object
        aio.WSMsgType = types.SimpleNamespace(TEXT=1, BINARY=2, CLOSE=8, ERROR=258)
        _put('aiohttp', aio)
        _put('aiohttp.web', web)

    try:
        import yarl  # noqa: F401
    except ImportError:
        ym = types.ModuleType('yarl')
        ym.URL = str
        _put('yarl', ym)

    return saved


def _restore_stubs(saved: dict[str, object]) -> None:
    for k in saved:
        sys.modules.pop(k, None)


def _load_file_module(mod_name: str, path: pathlib.Path, extra_sys_paths: list[pathlib.Path] | None = None):
    for p in (extra_sys_paths or []):
        s = str(p)
        if s not in sys.path:
            sys.path.insert(0, s)
    loader = importlib.machinery.SourceFileLoader(mod_name, str(path))
    spec = importlib.util.spec_from_loader(mod_name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    loader.exec_module(mod)
    return mod


class R129SyntaxAndContractTests(unittest.TestCase):
    def test_01_all_modified_python_and_js_compile(self):
        for p in (QQ_PY, HOME_PY, STUDY_PY, BLANKER_PY, KIOSK_PY, REMOTE_MIC_PY, BRIDGE_PY, MUSE_HOOK_PY, ADMIN_PY):
            py_compile.compile(str(p), doraise=True)

        overlay_src = json.dumps(OVERLAY_JS.read_text(encoding='utf-8'))
        home_html = json.dumps(HOME_HTML.read_text(encoding='utf-8'))
        admin_html = json.dumps(ADMIN_HTML.read_text(encoding='utf-8'))
        res = _run_node(f"""
const vm = require('vm');
new vm.Script({overlay_src}, {{ filename: 'home_overlay.js' }});
for (const [rel, html] of [['device/home/web/index.html', {home_html}], ['device/admin/web/index.html', {admin_html}]]) {{
  const scripts = [...html.matchAll(/<script(?![^>]*\\bsrc=)[^>]*>([\\s\\S]*?)<\\/script>/gi)];
  if (!scripts.length) throw new Error('no inline script in ' + rel);
  scripts.forEach((m, i) => new vm.Script(m[1], {{ filename: rel + '#' + i }}));
}}
console.log('SYNTAX_OK');
""")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('SYNTAX_OK', res.stdout)

    def test_02_r72_night_wake_and_r112_pins_preserved(self):
        html = HOME_HTML.read_text(encoding='utf-8')
        overlay = OVERLAY_JS.read_text(encoding='utf-8')
        self.assertIn('function ntOnScreenWake()', html)
        self.assertIn('if (d.screenWake) ntOnScreenWake();', html)
        self.assertIn('if (d.screenBlank) { ntBlanked = true; ntDisarm(); }', html)
        self.assertIn('ntWakeCtlUntil = monoNow() + 1800', html)
        self.assertIn('if (ntCtlOn && monoNow() < ntWakeCtlUntil)', html)
        self.assertIn('screenWake: true', overlay)
        self.assertIn('screenBlank: true', overlay)
        self.assertGreaterEqual(html.count('简易版'), 3)
        self.assertIn('if (ambNote) toast(ambNote', html)


class R129QQMusicSleepEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._stubs = _ensure_stub_deps()
        cls._td = tempfile.TemporaryDirectory()
        os.environ['QQMUSIC_CFG_DIR'] = cls._td.name
        cls.qq = _load_file_module(
            'ts_qqmusic_r129',
            QQ_PY,
            [REPO / 'device/system/bin', REPO / 'device/qqmusic'],
        )

    @classmethod
    def tearDownClass(cls):
        cls._td.cleanup()
        sys.modules.pop('ts_qqmusic_r129', None)
        _restore_stubs(cls._stubs)

    def _make_engine(self):
        e = self.qq.QQMusicEngine.__new__(self.qq.QQMusicEngine)
        e._lock = threading.RLock()
        e._sleep_disk_sig = None
        e._sleep_state = {'sleep_volume': 25, 'wake': True, 'wake_time': '06:30', 'last': None, 'restore': None}
        e.sleep_session = None
        e._sleep_starting = False
        e._sleep_active_start_seq = 0
        e._sleep_last_start_seq = 0
        e._sleep_op_seq = 0
        e._wake = None
        e.volume = 50
        e.playing = False
        e.paused = False
        e.alarm_ringing = False
        e._shutting_down = False
        e.ambient_preset = None
        e.ambient_layer = None
        e.ambient_layer_gain = 0.45
        e._amb_stop_fade = False
        e.sleep_mode = None
        e.sleep_deadline = 0.0
        e.sleep_end = 0.0
        e.sleep_tracks_left = 0
        e.sleep_fade = 0
        e.sleep_night = False
        e._sleep_night_dim_at = None
        e._sleep_night_dimmed = False
        e._sleep_fade_start = None
        e._sleep_fade_base = None
        e._sleep_fade_scale = 1.0
        e._sleep_preview = None
        e._preview = None
        e._sleep_idle_since = None
        e._radio_prog_saved_mono = time.monotonic()
        e._sleep_recovered = True
        e.bt_streaming = False
        e._vol_lock = threading.Lock()
        e._vol_seq = 0
        e._vol_sync_ev = threading.Event()
        e._vol_sync_thread = None
        e._amb_stop = threading.Event()
        e._amb_thread = None
        e._amb_gen = 0
        e._amb_note = ''
        e._amb_last_audio_at = 0.0
        e._amb_buf = None
        e._amb_pos = 0
        e.track = None
        e.queue = []
        e.q_idx = -1
        e._pw_vol = 50
        e._last_vol_set = 0.0
        e._duck_until = 0.0
        e._duck_sources = {}
        e._sync_volume = mock.MagicMock()
        e._sync_volume_once = mock.MagicMock(side_effect=lambda seq=0: e.volume)
        e._set_pw_volume = mock.MagicMock(return_value=True)
        e._notify_state = mock.MagicMock()
        e._abort_preview = mock.MagicMock()
        e._stop_ambient_locked = mock.MagicMock()
        e._stop_current_locked = mock.MagicMock()
        e._wake_clear_locked = mock.MagicMock()
        e._reload_config_if_changed_locked = mock.MagicMock(return_value=False)
        e._reload_session_if_changed_locked = mock.MagicMock(return_value=False)
        e._snap_sleep_state_locked = lambda: json.loads(json.dumps(e._sleep_state))
        return e

    def test_01_clean_sleep_sound_alias_dict_and_percent_gain(self):
        r_pl = self.qq._clean_sleep_sound('睡前音乐')
        self.assertIsNotNone(r_pl)
        self.assertEqual(r_pl['kind'], 'playlist')

        r_amb = self.qq._clean_sleep_sound({
            'kind': 'ambient', 'preset': 'rain', 'id': 'should_not_become_playlist',
            'layer': 'fireplace', 'layer_gain': 40,
        })
        self.assertEqual(r_amb['kind'], 'ambient')
        self.assertEqual(r_amb['preset'], 'rain')
        self.assertEqual(r_amb['layer'], 'fireplace')
        self.assertAlmostEqual(r_amb['layer_gain'], 0.4, places=2)

    def test_02_fallback_ambient_pcm_full_duration_without_numpy(self):
        with mock.patch.object(self.qq, '_get_np', return_value=None):
            buf = self.qq._fallback_ambient_pcm('rain', seconds=1)
        # 1s stereo float32 at OUT_RATE (48000): tail past sample 4800 must NOT be all zero
        self.assertEqual(len(buf), self.qq.OUT_RATE * 2 * 4)
        tail = buf[4800 * 8:]
        self.assertTrue(any(b != 0 for b in tail), 'fallback PCM went silent after sample 4800')

    def test_03_reload_sleep_state_does_not_swallow_disk_edit_during_session(self):
        e = self._make_engine()
        sp = pathlib.Path(self._td.name) / 'sleep.json'
        disk_patch = (
            mock.patch.object(
                self.qq,
                '_read_sleep_state',
                side_effect=lambda: json.loads(sp.read_text(encoding='utf-8')),
            )
            if not hasattr(os, 'getuid')
            else mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False)
        )
        with mock.patch.object(self.qq, 'SLEEP_STATE_PATH', sp), disk_patch:
            sp.write_text(json.dumps({'sleep_volume': 30, 'wake': True, 'wake_time': '07:00'}), encoding='utf-8')
            e.sleep_session = {'label': '细雨', 'kind': 'ambient', 'started': time.time()}
            self.assertFalse(e._reload_sleep_state_if_changed_locked())
            self.assertIsNone(e._sleep_disk_sig)
            # Once session stops, the external disk edit MUST be picked up
            e.sleep_session = None
            self.assertTrue(e._reload_sleep_state_if_changed_locked())
            self.assertEqual(e._sleep_state['sleep_volume'], 30)
            self.assertEqual(e._sleep_state['wake_time'], '07:00')

    def test_04_set_volume_syncs_sleep_session_and_set_sleep_clears_stopping(self):
        e = self._make_engine()
        e.sleep_session = {'label': '细雨', 'kind': 'ambient', 'volume': 25, 'night': False, 'fade': 300}
        with mock.patch.object(self.qq, 'SLEEP_STATE_PATH', pathlib.Path(self._td.name) / 'sleep_v.json'):
            e.set_volume(35)
            self.assertEqual(e.sleep_session['volume'], 35)
            e.sleep_session['stopping'] = True
            e._amb_stop_fade = True
            e.ambient_preset = 'rain'
            res = e.set_sleep(minutes=20, fade=180)
            self.assertTrue(res['ok'])
            self.assertFalse(e._amb_stop_fade)
            self.assertNotIn('stopping', e.sleep_session)
            self.assertEqual(e.sleep_session['fade'], 180)

    def test_05_set_ambient_validates_before_abort_and_off_preserves_playlist_sleep(self):
        e = self._make_engine()
        res_bad = e.set_ambient('totally_unknown_sound')
        self.assertFalse(res_bad['ok'])
        e._abort_preview.assert_not_called()

        # Sleep session running a playlist: calling set_ambient('off') must NOT kill the playlist sleep session!
        e.sleep_session = {'label': '助眠钢琴', 'sound': {'kind': 'playlist', 'id': '8401506970'}, 'volume': 25}
        e.ambient_preset = None
        e.playing = True
        with mock.patch.object(self.qq, '_write_sleep_state'):
            res_off = e.set_ambient('off')
        self.assertTrue(res_off['ok'])
        self.assertIsNotNone(e.sleep_session)

    def test_06_sleep_screen_off_blocked_during_sunrise_and_housekeeping_safe(self):
        e = self._make_engine()
        e.sleep_session = {'label': '细雨', 'kind': 'ambient'}
        e._wake = {'start': time.time(), 'ramp': 600, 'hold': 600}
        r = e.sleep_screen_off()
        self.assertFalse(r['ok'])

        # Housekeeping handles corrupt restore['at'], respects ambient/alarm_ringing/playing, clears sleep_mode
        e._wake = None
        e.sleep_session = None
        e.sleep_mode = None
        e.volume = 25
        e.ambient_preset = 'rain'
        e._sleep_state['restore'] = {'day_volume': 55, 'sleep_volume': 25, 'at': 'not-a-float'}
        with mock.patch.object(self.qq, '_write_sleep_state'), \
                mock.patch.object(self.qq, 'SLEEP_STATE_PATH', pathlib.Path(self._td.name) / 'sl_hk_missing.json'), \
                mock.patch.object(self.qq, 'NIGHT_VIEW_PATH', pathlib.Path(self._td.name) / 'nv_missing'):
            e.sleep_housekeeping()
        # Even with a valid due restore timestamp, active ambient_preset blocks restoring day_volume
        e._sleep_state['restore'] = {'day_volume': 55, 'sleep_volume': 25, 'at': time.time() - 60}
        with mock.patch.object(self.qq, '_write_sleep_state'), \
                mock.patch.object(self.qq, 'SLEEP_STATE_PATH', pathlib.Path(self._td.name) / 'sl_hk_missing.json'), \
                mock.patch.object(self.qq, 'NIGHT_VIEW_PATH', pathlib.Path(self._td.name) / 'nv_missing'):
            e.sleep_housekeeping()
        self.assertEqual(e.volume, 25)

        # Idle-session cleanup: session active with no sound playing -> clears sleep_session AND sleep_mode
        e.ambient_preset = None
        e.playing = False
        e.alarm_ringing = False
        e.sleep_mode = 'time'
        e.sleep_deadline = time.monotonic() + 600
        e.sleep_session = {'label': '细雨', 'kind': 'ambient', 'started': time.time() - 30}
        e._sleep_idle_since = time.monotonic() - 12.0
        e._sleep_state['restore'] = {'day_volume': 55, 'sleep_volume': 25, 'at': None}
        with mock.patch.object(self.qq, '_write_sleep_state'), \
                mock.patch.object(self.qq, 'SLEEP_STATE_PATH', pathlib.Path(self._td.name) / 'sl_hk_missing.json'), \
                mock.patch.object(self.qq, 'NIGHT_VIEW_PATH', pathlib.Path(self._td.name) / 'nv_missing'):
            e.sleep_housekeeping()
        self.assertIsNone(e.sleep_session)
        self.assertIsNone(e.sleep_mode)

        # When completely idle and restore is due, day_volume is restored
        e._sleep_state['restore'] = {'day_volume': 55, 'sleep_volume': 25, 'at': time.time() - 60}
        with mock.patch.object(self.qq, '_write_sleep_state'), \
                mock.patch.object(self.qq, 'SLEEP_STATE_PATH', pathlib.Path(self._td.name) / 'sl_hk_missing.json'), \
                mock.patch.object(self.qq, 'NIGHT_VIEW_PATH', pathlib.Path(self._td.name) / 'nv_missing'):
            e.sleep_housekeeping()
        self.assertEqual(e.volume, 55)
        self.assertIsNone(e._sleep_state['restore'])

    def test_07_sleep_session_stop_clamps_fade_and_start_monotonic_seq_source(self):
        e = self._make_engine()
        now_m = time.monotonic()
        e.sleep_session = {'label': '细雨', 'kind': 'ambient', 'night': False}
        e.ambient_preset = 'rain'
        e.sleep_mode = 'time'
        e.sleep_deadline = now_m + 0.8   # only 0.8s left in fade!
        with mock.patch.object(self.qq, '_write_sleep_state'), \
                mock.patch.object(self.qq, 'NIGHT_VIEW_PATH', pathlib.Path(self._td.name) / 'nv_stop'):
            res = e.sleep_session_stop()
        self.assertTrue(res['ok'])
        self.assertLessEqual(e.sleep_deadline - now_m, 1.0)
        self.assertGreaterEqual(e.sleep_deadline - now_m, 0.2)

        src = QQ_PY.read_text(encoding='utf-8')
        self.assertIn('_sleep_last_start_seq', src)
        self.assertIn("getattr(self, '_sleep_last_start_seq', 0) > op_seq", src)


class R129HomeAndStudyFocusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._stubs = _ensure_stub_deps()
        cls.home = _load_file_module(
            'ts_home_r129',
            HOME_PY,
            [REPO / 'device/system/bin', REPO / 'device/home'],
        )
        cls.study = _load_file_module(
            'ts_study_r129',
            STUDY_PY,
            [REPO / 'device/system/bin', REPO / 'device/study'],
        )

    @classmethod
    def tearDownClass(cls):
        sys.modules.pop('ts_home_r129', None)
        sys.modules.pop('ts_study_r129', None)
        _restore_stubs(cls._stubs)

    def test_01_desktimer_cross_boot_unsynced_drop_and_stopwatch_24h_cap(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / 'timer.json'
            # Simulate saved running countdown from a previous boot when wall clock is behind saved_wall (pre-NTP!)
            p.write_text(json.dumps({
                'mode': 'countdown', 'phase': 'running', 'label': '煮面',
                'total': 300.0, 'remaining': 180.0, 'saved_wall': 1800000000.0,
                'boot_id': 'old-boot-id',
            }), encoding='utf-8')

            async def _run_cases():
                harden_patch = (
                    mock.patch.object(
                        self.home,
                        '_write_private_bytes',
                        side_effect=lambda fp, data: pathlib.Path(fp).write_bytes(data),
                    )
                    if not hasattr(os, 'fchmod')
                    else mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False)
                )
                with harden_patch:
                    with mock.patch.object(self.home, '_read_boot_id', return_value='new-boot-id'), \
                            mock.patch.object(self.home.time, 'time', return_value=1700000000.0):
                        dt = self.home.DeskTimer(lambda: None, lambda *a: None, timer_path=p)
                        dt.restore_on_start()
                    self.assertIsNone(dt.public())
                    dt.shutdown()

                    # Stopwatch 24h cap & resume rejection at cap
                    dt2 = self.home.DeskTimer(lambda: None, lambda *a: None, timer_path=pathlib.Path(td) / 'sw.json')
                    dt2.start_stopwatch(label='自习')
                    dt2.pause()
                    dt2.elapsed_acc = 90000.0
                    pub = dt2.public()
                    self.assertLessEqual(pub['elapsed'], 86400.0)
                    res_r = dt2.resume()
                    self.assertIsInstance(res_r, dict)
                    self.assertFalse(res_r.get('ok'))
                    self.assertTrue(hasattr(dt2, '_pending_lock'))
                    dt2.shutdown()

            asyncio.run(_run_cases())

    def test_02_study_live_focus_yesterday_not_counted_and_cache_thread_safe(self):
        c = self.study.Companion.__new__(self.study.Companion)
        now_w = time.time()
        # Session that ended yesterday (25h ago) before focus_loop cleared it
        c.focus = {
            'phase': 'focus',
            'started_at': now_w - 86400 - 1500,
            'ends_at': now_w - 86400,
            'minutes': 25,
            'from_disk': True,
        }
        with mock.patch.object(self.study, '_boot_clock_unsynced', return_value=False), \
                mock.patch.object(c, '_focus_use_started_mono', return_value=False):
            self.assertEqual(c.live_focus_today_minutes(), 0)

        # Thread-safe _DAY_CACHE / _SUMMARY_CACHE under concurrent access
        with tempfile.TemporaryDirectory() as td:
            old_dir = self.study.LOG_DIR
            self.study.LOG_DIR = pathlib.Path(td)
            try:
                for i in range(10):
                    d = f'2026-12-{10 + i:02d}'
                    (pathlib.Path(td) / f'{d}.jsonl').write_text(
                        json.dumps({'t': '10:00:00', 'event': 'focus_done', 'minutes': 25}) + '\n',
                        encoding='utf-8',
                    )
                errs: list[Exception] = []

                def worker(offset: int):
                    try:
                        for _ in range(30):
                            for i in range(10):
                                d = f'2026-12-{10 + ((i + offset) % 10):02d}'
                                self.study.read_day_public(d)
                                self.study.summarize_day(d)
                    except Exception as exc:
                        errs.append(exc)

                read_patch = (
                    mock.patch.object(
                        self.study,
                        '_read_regular_text',
                        side_effect=lambda p, max_bytes=0, private=False: pathlib.Path(p).read_text(encoding='utf-8'),
                    )
                    if not hasattr(os, 'getuid')
                    else mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False)
                )
                with read_patch:
                    threads = [threading.Thread(target=worker, args=(k,)) for k in range(6)]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=10)
                self.assertEqual(errs, [])
            finally:
                self.study.LOG_DIR = old_dir

    def test_03_home_and_study_source_hardening_guards(self):
        h_src = HOME_PY.read_text(encoding='utf-8')
        self.assertIn("if not sleep_on and act not in ('stop', 'preview_stop', 'night_view'):", h_src)
        self.assertIn('sleep_now = await _sleep_on()', h_src)
        self.assertIn("if not _plg_on('focus'):", h_src)
        self.assertIn('my_gen = amb_op_gen[0]', h_src)

        s_src = STUDY_PY.read_text(encoding='utf-8')
        self.assertIn('_CACHE_LOCK = threading.Lock()', s_src)
        self.assertIn('focus_lock = asyncio.Lock()', s_src)
        self.assertIn('if isinstance(value, float) and not math.isfinite(value):', s_src)


class R129BlankerKioskAndOverlayTests(unittest.TestCase):
    def test_01_kiosk_night_recycle_respects_night_view(self):
        src = KIOSK_PY.read_text(encoding='utf-8')
        tree = ast.parse(src, filename=str(KIOSK_PY))
        fn_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_night_recycle_busy')
        ns = {'os': os, 'json': json, 'time': time}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), str(KIOSK_PY), 'exec'), ns)
        fn = ns['_night_recycle_busy']
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(fn(td))
            nv = pathlib.Path(td) / 'thinksmart-night-view'
            nv.write_text(json.dumps({'until': time.time() + 3600}), encoding='utf-8')
            self.assertTrue(fn(td))
            nv.write_text(json.dumps({'until': time.time() - 10}), encoding='utf-8')
            self.assertFalse(fn(td))

    def test_02_overlay_timer_done_wakes_saver_and_sends_screen_blank(self):
        js = OVERLAY_JS.read_text(encoding='utf-8')
        m = re.search(r"else if \(d\.cmd === 'timerDone'\) \{([\s\S]{0,360})\}", js)
        self.assertIsNotNone(m)
        self.assertIn('window.__tsWakeSaver()', m.group(1))
        self.assertIn("postMessage({ ts: 'home', screenBlank: true }, HOME)", js)

    def test_03_blanker_touch_defer_and_hold_backlight_restore(self):
        b_src = BLANKER_PY.read_text(encoding='utf-8')
        self.assertIn('elif saver_touch_wake_at is None:', b_src)
        self.assertIn('Restoring backlight while held/overlay active', b_src)
        self.assertIn('if not physical_blank:', b_src)     # the minute tick of a dark screen, whatever the screen saver

        if os.name == 'nt':
            return
        # Full runtime simulation on Linux/WSL
        ib = _load_file_module('ts_blanker_r129', BLANKER_PY, [REPO / 'device/kiosk'])
        try:
            with tempfile.TemporaryDirectory(dir='/tmp') as td:
                td_p = pathlib.Path(td)
                ib.RUNTIME_DIR = td_p
                ib.HINT_PATH = td_p / 'thinksmart-screen.json'
                ib.PHASE_SOCKET = td_p / 'thinksmart-screen-phase.sock'
                ib.MIRROR_FLAG_PATH = td_p / 'uxplay-mirroring-active'
                ib.INTERCOM_FLAG_PATH = td_p / 'intercom-call-active'
                ib.USER_BRIGHTNESS_PATH = td_p / 'user_brightness'
                ib.LEGACY_USER_BRIGHTNESS_PATH = td_p / 'legacy_user_brightness'
                ib.NIGHT_VIEW_PATH = td_p / 'thinksmart-night-view'
                ib.SUNRISE_PATH = td_p / 'thinksmart-sunrise.json'
                ib.ALS_RESULT = td_p / 'als.json'
                ib.MODE_PATH = td_p / 'display.json'
                ib.PROC_ROOT = td_p / 'proc'
                ib.INPUT_DEVICES_PATH = td_p / 'input-devices'
                ib.PROC_ROOT.mkdir(parents=True, exist_ok=True)
                ib.USER_BRIGHTNESS_PATH.write_text('3000\n', encoding='utf-8')

                bl = [3200]
                wall = [1796800000.0]
                mono = [1000.0]

                class _Stop(BaseException):
                    pass

                def write_hint(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 600, 'saver_after': 60, 'saver_night_skip': False,
                    }), encoding='utf-8')
                    return False

                def touch_only(_m, _bl):
                    fake_drain.touch_event = True
                    fake_drain.non_touch_event = False
                    return True

                def hold_and_drop_bl(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': True, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 600, 'saver_after': 60, 'saver_night_skip': False,
                    }), encoding='utf-8')
                    _bl[0] = 10   # simulate in-flight ntScreenOff right as hold becomes True
                    return False

                steps = [
                    (1796800001.0, 1001.0, write_hint),
                    (1796800062.0, 1062.0, lambda _m, _bl: False),   # enter saver
                    (1796800070.0, 1070.0, touch_only),              # touch #1 arms saver_touch_wake_at = 1070.7
                    (1796800070.4, 1070.4, touch_only),              # touch #2 MUST NOT push wake_at past 1070.7!
                    (1796800070.8, 1070.8, touch_only),              # >= 1070.7 -> MUST exit saver & restore bl!
                    (1796800072.0, 1072.0, hold_and_drop_bl),        # hold=True + bl=10 -> MUST restore awake bl!
                ]
                idx = [0]

                def fake_drain(fds, poll_wait, preview=None):
                    i = idx[0]
                    if i >= len(steps):
                        raise _Stop()
                    idx[0] += 1
                    w, mo, fn = steps[i]
                    wall[0], mono[0] = w, mo
                    fake_drain.dev_event = False
                    fake_drain.touch_event = False
                    fake_drain.non_touch_event = True
                    fake_drain.fs_event = False
                    return fn(ib, bl)

                bl_after_touch_wake = [None]

                def set_bl(v):
                    bl[0] = v
                    if idx[0] == 5:
                        bl_after_touch_wake[0] = v
                    return True

                saved_extra = list(ib._EXTRA_SELECT_FDS)
                try:
                    ib._EXTRA_SELECT_FDS[:] = []
                    with mock.patch.object(ib, 'open_input_devices', return_value=[]), \
                            mock.patch.object(ib, 'drain', fake_drain), \
                            mock.patch.object(ib, 'get_brightness', side_effect=lambda: bl[0]), \
                            mock.patch.object(ib, 'set_brightness', side_effect=set_bl), \
                            mock.patch.object(ib, 'set_blank_render_paused'), \
                            mock.patch.object(ib, 'read_als', return_value=None), \
                            mock.patch.object(ib.signal, 'signal'), \
                            mock.patch.object(ib.time, 'monotonic', side_effect=lambda: mono[0]), \
                            mock.patch.object(ib.time, 'time', side_effect=lambda: wall[0]):
                        try:
                            ib._run()
                        except _Stop:
                            pass
                finally:
                    ib._EXTRA_SELECT_FDS[:] = saved_extra

                self.assertGreater(bl_after_touch_wake[0] or 0, ib.MANUAL_MIN, 'continuous touch kept saver stuck')
                self.assertGreater(bl[0], ib.BLANK_BRIGHTNESS, 'hold=True failed to restore backlight from 10')
        finally:
            sys.modules.pop('ts_blanker_r129', None)


class R129HomeUiRuntimeTests(unittest.TestCase):
    def test_01_night_blank_wake_clock_tick_and_ntvol_and_timer_done_runtime(self):
        html_src = json.dumps(HOME_HTML.read_text(encoding='utf-8'))
        res = _run_node(f"""
const html = {html_src};

// Verify CSS isolation rules
for (const pin of [
  'body.no-sleep #mdSleep, body.no-sleep #spLive, body.no-sleep .tp-amb, body.no-sleep #trRowAmb',
  'body.no-study #tpStudyLiveBtn, body.no-study .tp-study, body.no-study #trRowStudy, body.no-study .tp-brk-row',
  '.tpage[data-mode="focus"] #spLive {{ display: none !important; }}',
]) {{
  if (!html.includes(pin)) throw new Error('missing CSS pin: ' + pin);
}}

// Extract key night-view functions from index.html and run behavioral state machine in vm
const vm = require('vm');
const startIdx = html.indexOf('let ntOffT = 0');
const endIdx = html.indexOf('async function stopSleepSession()');
if (startIdx < 0 || endIdx < 0) throw new Error('night-view block not found');
let slice = html.slice(startIdx, endIdx);
// Stop before DOM event bindings so we test pure logic cleanly
const evIdx = slice.indexOf("$('tpNight').addEventListener");
slice = slice.slice(0, evIdx);

let nowMs = 10000;
const apiCalls = [];
const timers = new Map();
let tid = 1;
const els = {{
  tpage: {{ dataset: {{ view: 'night', mode: 'sleep' }}, classList: {{ contains: () => true }} }},
  tpNight: {{ classList: {{ toggle: () => {{}} }} }},
  modal: {{ classList: {{ contains: () => false }} }},
  ntClock: {{}}, ntSub: {{}}, ntMore: {{}}, ntPick: {{}}, ntStop: {{}}, ntDn: {{}}, ntUp: {{}},
}};
const ctx = vm.createContext({{
  $: id => els[id] || {{}},
  monoNow: () => nowMs,
  elapsedSince: at => (nowMs - at) / 1000,
  pad: n => String(n).padStart(2, '0'),
  toggleCls: () => {{}},
  setText: () => {{}},
  setDisp: () => {{}},
  tpOpen: () => true,
  sleepEnabled: () => true,
  sleepNow: () => ctx.st.music.sleep_session,
  isNightNow: () => true,
  syncSaverHold: () => {{}},
  closeTimerPage: () => {{}},
  hhmmOf: () => '06:30',
  SP_MORNING: 390,
  slBase: null,
  visible: true,
  parentVisible: true,
  document: {{ hidden: false }},
  st: {{ music: {{ volume: 42, sleep_session: {{ label: '细雨', volume: 25, night: false }}, sunrise_wake: null }} }},
  api: async (u, b) => {{ apiCalls.push([u, b]); return {{ ok: true }}; }},
  setTimeout: (fn, ms) => {{ const id = tid++; timers.set(id, {{ fn, ms, interval: false }}); return id; }},
  clearTimeout: id => timers.delete(id),
  setInterval: (fn, ms) => {{ const id = tid++; timers.set(id, {{ fn, ms, interval: true }}); return id; }},
  clearInterval: id => timers.delete(id),
}});
vm.runInContext(slice + '; this.getState = () => ({{ ntBlanked, ntOffT, ntWatchT, ntCtlOn, ntWakeCtlUntil }}); this.setBlank = v => {{ ntBlanked = v; }};', ctx);

(async () => {{
  // The night view hides controls. Only the system's screenBlank event stops updates.
  ctx.syncNightWatch();
  if (!ctx.getState().ntWatchT) throw new Error('ntWatchT should be armed while awake');
  ctx.ntShowCtl(true);
  ctx.ntHideControls();
  let s = ctx.getState();
  if (s.ntBlanked || s.ntCtlOn || apiCalls.some(([, b])=>b.action==='screen_off')) throw new Error('power override');
  ctx.setBlank(true);
  ctx.ntDisarm();
  // 2. While blanked, syncNightWatch() MUST NOT re-arm ntWatchT (prevents clock_pulse re-blank!)
  ctx.syncNightWatch();
  if (ctx.getState().ntWatchT !== 0) throw new Error('ntWatchT re-armed while blanked!');
  // 3. On screenWake -> clears ntBlanked, reveals controls, arms 20s timeout
  ctx.ntOnScreenWake();
  s = ctx.getState();
  if (s.ntBlanked || !s.ntCtlOn || s.ntOffT === 0 || s.ntWakeCtlUntil !== nowMs + 1800) {{
    throw new Error('ntOnScreenWake state mismatch: ' + JSON.stringify(s));
  }}
  // 4. Calling ntHideControls() inside wake guard window MUST refuse to blank
  const beforeCalls = apiCalls.length;
  await ctx.ntHideControls();
  if (apiCalls.length !== beforeCalls) throw new Error('controls timer bypassed the wake guard');

  // 5. Verify timerLapOrAdd treats rem <= 0.2 as wasDone (300s, not 60s)
  if (!html.includes("const wasDone = x.t.phase === 'done' || (!x.isSw && x.t.phase === 'running' && x.rem <= 0.2);")) {{
    throw new Error('timerLapOrAdd missing rem <= 0.2 done parity');
  }}
  // 6. Verify ntVol prefers st.music.volume over ss.volume
  if (!html.includes("(st && st.music && typeof st.music.volume === 'number')")) {{
    throw new Error('ntVol missing live st.music.volume preference');
  }}
  console.log('UI_VM_OK');
}})().catch(e => {{ console.error(e); process.exit(1); }});
""")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('UI_VM_OK', res.stdout)


class R129VoiceRemoteMuseAdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._stubs = _ensure_stub_deps()
        cli_root = REPO / 'device/xiaozhi-client'
        if str(cli_root) not in sys.path:
            sys.path.insert(0, str(cli_root))
        sys_bin = REPO / 'device/system/bin'
        if str(sys_bin) not in sys.path:
            sys.path.insert(0, str(sys_bin))
        cls.bridge = _load_file_module('ts_bridge_r129', BRIDGE_PY)
        cls.remote_mic = _load_file_module('ts_remote_mic_r129', REMOTE_MIC_PY)

    @classmethod
    def tearDownClass(cls):
        for n in ('ts_bridge_r129', 'ts_remote_mic_r129'):
            sys.modules.pop(n, None)
        _restore_stubs(cls._stubs)

    def test_01_bridge_timer_and_sleep_fixes(self):
        b = self.bridge
        posted: list[dict] = []

        class _FakeResp:
            def __init__(self, body: dict):
                self._b = json.dumps(body, ensure_ascii=False).encode('utf-8')
            def read(self, n=-1):
                return self._b
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_open(req, timeout=8):
            posted.append(json.loads(req.data.decode('utf-8')))
            return _FakeResp({'ok': True})

        with mock.patch.object(b._NO_PROXY_OPENER, 'open', side_effect=fake_open):
            b._call_home_timer({'action': 'start', 'minutes': 1, 'seconds': 30})
            b._call_home_timer({'action': 'add', 'seconds': 0, 'minutes': 5})
            b._call_home_timer({'action': 'add', 'minutes': 1, 'seconds': 30})
            self.assertEqual([p['seconds'] for p in posted], [90, 300, 90])
            # (what the model said, seconds): the same length said twice must not double it
            for said, want in (
                ({'minutes': 5, 'seconds': 300}, 300), ({'minutes': 1, 'seconds': 90}, 90), ({'minutes': 0.5, 'seconds': 30}, 30),
                ({'seconds': 45}, 45), ({'minutes': 25}, 1500), ({'minutes': 25, 'seconds': 0}, 1500), ({'minutes': None, 'seconds': '40'}, 40),
                ({}, 900), ({'minutes': 'x', 'seconds': True}, 900), ({'minutes': -3}, 900), ({'minutes': 999}, 10800),
            ):
                b._call_home_timer({'action': 'start', **said})
                self.assertEqual(posted[-1]['seconds'], want, said)
            for said, want in (({'minutes': -2}, -120), ({'minutes': -1, 'seconds': -30}, -90), ({'minutes': 5, 'seconds': 300}, 300), ({}, 60), ({'seconds': 0}, 60)):
                b._call_home_timer({'action': 'add', **said})
                self.assertEqual(posted[-1]['seconds'], want, said)

        # sleep_minutes=None must fall back to minutes
        self.assertEqual(b._extract_inline_sleep_timer({'sleep_minutes': None, 'minutes': 25}), {'minutes': 25})

        # Punctuation-wrapped sleep sound routes with clean name
        calls: list[tuple[str, dict]] = []

        def fake_qq(path, body):
            calls.append((path, dict(body)))
            if path == '/api/music/sleep_session' and body.get('sound') == '周杰伦':
                return json.dumps({'ok': False, 'error': 'not sleep sound'})
            if path == '/api/music/play':
                return json.dumps({'ok': True, 'title': '晴天'})
            if path == '/api/music/sleep' and body.get('minutes') == 22:
                raise RuntimeError('sleep failed')
            return json.dumps({'ok': True})

        fake_plg = types.SimpleNamespace(is_plugin_enabled=lambda p: True)
        with mock.patch.object(b, '_call_qqmusic_api', side_effect=fake_qq), \
                mock.patch.object(b, '_plugins', fake_plg):
            b._call_music_play_unified({'query': '《助眠钢琴》。'})
            self.assertEqual(calls[-1][0], '/api/music/sleep_session')
            self.assertEqual(calls[-1][1]['sound'], '助眠钢琴')

            # Play OK + /api/music/sleep failure returns ok:True with sleep_error instead of raising
            res_str = b._call_music_play_unified({'query': '周杰伦', 'sleep_minutes': 22})
            res_obj = json.loads(res_str)
            self.assertTrue(res_obj['ok'])
            self.assertIn('sleep_error', res_obj)

            # extend=True with all_night=True calls /api/music/sleep {night: True}
            b._call_music_sleep_unified({'extend': True, 'all_night': True})
            self.assertEqual(calls[-1], ('/api/music/sleep', {'night': True}))

        # dispatch_ecosystem_tool strips ambient when sleep plugin is disabled
        sleep_off_plg = types.SimpleNamespace(is_plugin_enabled=lambda p: p != 'sleep')
        seen_f: list[dict] = []
        seen_t: list[dict] = []
        with mock.patch.object(b, '_plugins', sleep_off_plg), \
                mock.patch.object(b, '_call_study_focus', side_effect=lambda x: (seen_f.append(x), '{"ok":true}')[1]), \
                mock.patch.object(b, '_call_home_timer', side_effect=lambda x: (seen_t.append(x), '{"ok":true}')[1]):
            asyncio.run(b.dispatch_ecosystem_tool('self.study.focus', {'action': 'start', 'minutes': 25, 'ambient': 'rain'}))
            asyncio.run(b.dispatch_ecosystem_tool('self.home.timer', {'action': 'start', 'minutes': 10, 'ambient': 'rain'}))
        self.assertNotIn('ambient', seen_f[0])
        self.assertNotIn('ambient', seen_t[0])

    def test_02_remote_mic_play_stops_sleep_session_and_ambient(self):
        rm = self.remote_mic

        async def _run_case(status_payload: dict):
            posts: list[tuple[str, dict]] = []

            class _RespCM:
                def __init__(self, payload: dict):
                    self.status = 200
                    self._payload = payload
                async def json(self):
                    return self._payload
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *a):
                    return False

            class _FakeSession:
                def __init__(self, *a, **k):
                    pass
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *a):
                    return False
                def get(self, url):
                    return _RespCM(status_payload)
                def post(self, url, json=None):
                    posts.append((url, json))
                    return _RespCM({'ok': True})

            plug = rm.RemoteMic.__new__(rm.RemoteMic)
            plug.epoch = 1
            plug.enabled = True
            plug.client = types.SimpleNamespace(
                _intercom_active=lambda: False,
                _muse_call_active=lambda: False,
            )
            plug.actions = set()
            plug.tell = mock.MagicMock()

            with mock.patch.object(sys.modules['aiohttp'], 'ClientSession', _FakeSession):
                await plug.perform('play', False, 1)
            return posts

        p_sleep = asyncio.run(_run_case({'playing': False, 'paused': False, 'sleep_session': {'label': '细雨'}}))
        self.assertEqual(p_sleep, [('http://127.0.0.1:8091/api/music/sleep_session', {'action': 'stop'})])

        p_amb = asyncio.run(_run_case({'playing': False, 'paused': False, 'ambient': {'preset': 'rain'}}))
        self.assertEqual(p_amb, [('http://127.0.0.1:8091/api/music/ambient', {'preset': 'off'})])

        p_norm = asyncio.run(_run_case({'playing': False, 'paused': True}))
        self.assertEqual(p_norm, [('http://127.0.0.1:8091/api/music/control', {'action': 'resume'})])

    def test_03_muse_hooks_and_admin_fixes(self):
        m_src = MUSE_HOOK_PY.read_text(encoding='utf-8')
        self.assertIn("if raw_sound is not None and not isinstance(raw_sound, str):", m_src)
        self.assertIn("play_gn_args['volume'] = target_v", m_src)
        self.assertNotIn('if was_goodnight and await _stop_sleep_sound_if_active():', m_src)
        self.assertIn('include_done: bool = True, exclude_stopwatch: bool = False', m_src)
        self.assertIn("if not is_amb_off and not _plg_on('sleep'):", m_src)
        self.assertIn("body.get('minutes') if body.get('minutes') is not None else body.get('sleep_minutes')", m_src)
        self.assertIn("if (st_args.get('all_night') or st_args.get('extend')) and not _plg_on('sleep'):", m_src)

        a_src = ADMIN_PY.read_text(encoding='utf-8')
        self.assertIn("'elapsed': _int_or(tm_o.get('elapsed'), 0, 0, 86400)", a_src)
        self.assertIn("sleep_plg_on = _ts_plugins is None or bool(_ts_plugins.is_plugin_enabled('sleep'))", a_src)
        self.assertIn("if sleep_plg_on and (wake_on is not None or wake_t is not None):", a_src)
        self.assertIn("ext_m = _int_or(d.get('minutes'), 30, 5, 120)", a_src)
        self.assertIn("err_st = r.status if r.status in (400, 409)", a_src)
        self.assertIn("'study/config.json', 'qqmusic/sleep.json', 'qqmusic/config.json', 'client/config.json'", a_src)
        self.assertIn("for _ephem_k in ('restore', 'last_started', 'wake_done'):", a_src)
        self.assertIn("for _surl_k, _surl_lbl in (('vision_url',", a_src)
        self.assertIn("'engine', 'hybrid_vlm_every',", a_src)

        ah_src = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn("const isSw = dTimer.mode === 'stopwatch';", ah_src)
        self.assertIn('已计时约 ${swMins} 分钟', ah_src)


if __name__ == '__main__':
    unittest.main(verbosity=2)
