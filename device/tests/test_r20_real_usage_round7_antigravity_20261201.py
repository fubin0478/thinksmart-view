#!/usr/bin/env python3
"""Permanent regression suite for Round 7 Real-World Usage Test (2026-12-01).

Covers:
1. Tutor Dictation Voice Resume, Image Safety/Alpha-White & CoWrite Stem (`thinksmart-tutor.py`):
   - `DictationManager.issue_voice_cmd('play')` resets `phase == 'graded'` to `'ready'` (and `current_idx = 0` when `idx is None`) and clears `revealed = False`, while keeping `replay`/`next`/`prev` in `'graded'` review mode untouched.
   - `_pil_to_rgb_white` composites RGBA/LA/transparent-P onto solid white `(255, 255, 255)` instead of black `(0, 0, 0)`; `PhoneStudioManager.normalize_to_jpeg` re-raises dimension-cap `ValueError`; `_prep_dictation_jpeg_sync` enforces `<= 8192px` / `<= 25MP` before `im.load()`.
   - `CoWriteMonitor.explain_item` replaces internal `伴写前置诊断锚点` prompt text in `raw_rec['question']` with `hit['ocr_stem']` when crop JPEG was pruned.
2. Admin Failover Subprocess Reaping (`thinksmart-admin.py`):
   - `_handle_failover_action` uses `_communicate_bounded` so client cancellation (`CancelledError`) kills & reaps `thinksmart-set-failover-keys` before releasing `_failover_op_lock`, while preserving `TimeoutError -> 504`.
3. Xiaozhi Hub Stock Index Search, Reconnect Persona & Summary Failover (`xiaozhi-hub/`):
   - `web_search._search_realtime_stock` preserves leading `.` on US indices (`.IXIC`, `.DJI`, `.INX`), pre-seeds US/Sci-Tech/CSI300 index tickers, and guards fast-return against unresolved non-default index queries.
   - `connection._initialize_components` restores `change_role.get_cached_device_role` and passes `language` into `prompt_manager.get_quick_prompt` so reconnects never briefly revert to default persona.
   - `mac_failover._default_llm_info` accepts raw `dict` configs passed by `chat_history.summarize_now`, and `summarize_now` calls `_mf.note_ok("llm")` on primary success.
4. Study Offline Voice Cache, Edge Tempfile Uniqueness & Parent Poll Sync (`thinksmart-study.py`, `parent.html`):
   - `_fixed_voice_names` and `prepare_voice` include `MAC_OFFLINE_SWITCH` & `MAC_OFFLINE_PAUSE`; `_synth_edge_builtin` adds `os.urandom(4).hex()` to `mp3_tmp`; `parent.html` `refresh()` calls `syncPollTimer()`.
5. Mac Companion TTS Inflight Guard & Mid-Stream HTTP Error Handling (`mac-companion/voice-server/server.py`):
   - `xiaozhi_index_stream_tts` and `openai_speech` (`pcm`) attach idempotent `BackgroundTask` decrements for `_tts_inflight`, and `_stream_overflow` / `_stream_chunks` catch `httpx.HTTPError`.
6. Overlay & `/v2/` Pre-Execution Hub Tool Hint Clearing (`home_overlay.js`, `xiaozhi-client/web/v2/app.js`):
   - `home_overlay.js` clears pending `source === 'hub'` placeholder on `source === 'mcp'` completion so nav-only close/blank commands and failed MCP tools never pop false rich cards; `app.js` ignores `source === 'hub'` `self.*`/`self_*` hints for `ui.lastTool`.
7. Xiaozhi Client Home `DeskTimer` Stopwatch Isolation, `all=True` & Chiming Stop (`bridge.py`, `mcp.py`):
   - `bridge.get_home_desk_timer(include_done=...)` supports `'done'` chiming phase; `self.alarm.list(kind='timer')` and `self.alarm.cancel(kind='timer')` ignore `mode == 'stopwatch'`; `self.alarm.cancel(all=True)` cancels Home `DeskTimer` alongside client alarms.
8. QQMusic QR Login Expiry Persistence, WeChat Reminder & Offline Watcher Backoff (`thinksmart-qqmusic.py`):
   - `_exchange_code_for_musickey` and `_refresh_musickey_from_cookies` persist `psrf_access_token_expiresAt` and record `_login_probe_record('ok')`; `_login_remind_text` uses `手机微信` for `wx` logins; `login_watcher` tracks `last_probed_sig` to respect 30m offline backoff.
9. Home Auto-Rotation 100ms TTL, Reminder Wake, Call/Timer Arbitration & Yearly Countdown Editor (`thinksmart-home.py`, `home/web/index.html`):
   - `get_orient` uses `< 0.10`s sample reuse so 150ms/200ms confirmation polls read fresh accelerometer samples; `_fire_reminders` calls `_poke_home_display()`; `post_message_play(stop=True)` sets `alarm_cancel_ev` + cancels timer voice say, and `_on_timer_alarm` re-checks `_media_busy()`; `CountdownStore.upsert` preserves `who` on edit; `home/web/index.html` preserves `三十`/`闰月`/`02-29` when stepping birth/start years.
10. Intercom `'current'` Sleep Resume, Upstream `503` Passthrough & Kiosk Numeric Keyboard (`thinksmart-intercom.py`, `keyboard.js`):
    - `_stop_call` resumes paused `'current'` bedtime sleep sessions; relay handlers pass through `503`/`409`/`413` instead of misreporting `502` and validate `handle_countdown_convert` status; `keyboard.js` opens `'num'` layout for numeric fields and normalizes `"+N"`, `".N"`, `"N."` before restoring `type="number"`.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
from unittest import mock

THIS_FILE = pathlib.Path(__file__).resolve()
IS_REPO = THIS_FILE.parent.name == "tests" and THIS_FILE.parent.parent.name == "device"
REPO_ROOT = THIS_FILE.parent.parent.parent if IS_REPO else None
DEVICE_ROOT = THIS_FILE.parent.parent if IS_REPO else None
HUB_ROOT = (
    DEVICE_ROOT / "xiaozhi-hub/main/xiaozhi-server"
    if IS_REPO
    else pathlib.Path("/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server")
)


def _resolve_file(installed_path: str, repo_rel: str) -> pathlib.Path:
    if IS_REPO and DEVICE_ROOT is not None:
        return DEVICE_ROOT / repo_rel
    p = pathlib.Path(installed_path)
    if p.is_file():
        return p
    raise FileNotFoundError(f"Missing {installed_path} / {repo_rel}")


def _load_mod(name: str, path: pathlib.Path):
    if sys.version_info < (3, 10):
        src = path.read_text(encoding="utf-8")
        if "from __future__ import annotations" not in src[:512]:
            mod = types.ModuleType(name)
            mod.__file__ = str(path)
            sys.modules[name] = mod
            exec(compile("from __future__ import annotations\n" + src, str(path), "exec"), mod.__dict__)
            return mod
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _install_lightweight_stubs() -> list[str]:
    added: list[str] = []
    if str(HUB_ROOT) not in sys.path:
        sys.path.insert(0, str(HUB_ROOT))
    kiosk_dir = (DEVICE_ROOT / "kiosk") if IS_REPO and DEVICE_ROOT is not None else pathlib.Path("/usr/local/bin")
    if str(kiosk_dir) not in sys.path:
        sys.path.insert(0, str(kiosk_dir))
    client_root = (
        (DEVICE_ROOT / "xiaozhi-client")
        if IS_REPO and DEVICE_ROOT is not None
        else pathlib.Path("/opt/thinksmart/client/1.0.0-self")
    )
    if client_root.is_dir() and str(client_root) not in sys.path:
        sys.path.insert(0, str(client_root))

    _web_ns = types.SimpleNamespace(
        Application=lambda *a, **k: types.SimpleNamespace(
            router=types.SimpleNamespace(
                add_get=lambda *x, **y: None,
                add_post=lambda *x, **y: None,
                add_route=lambda *x, **y: None,
            ),
            on_response_prepare=[],
            cleanup_ctx=[],
        ),
        Request=object,
        Response=lambda **kw: types.SimpleNamespace(**kw),
        StreamResponse=object,
        WebSocketResponse=object,
        FileResponse=object,
        AppKey=lambda name, t=None: name,
        middleware=lambda fn: fn,
        json_response=lambda data=None, status=200, headers=None: types.SimpleNamespace(
            data=data,
            status=status,
            headers=dict(headers or {}),
            body=json.dumps(data or {}, ensure_ascii=False).encode("utf-8"),
        ),
        HTTPException=Exception,
        HTTPForbidden=Exception,
        HTTPBadRequest=Exception,
        HTTPNotFound=Exception,
        HTTPServiceUnavailable=Exception,
        HTTPUnsupportedMediaType=Exception,
        HTTPRequestEntityTooLarge=Exception,
        HTTPBadGateway=Exception,
        HTTPPermanentRedirect=Exception,
        HTTPFound=Exception,
    )
    for mod_name, attrs in (
        (
            "yaml",
            {
                "SafeLoader": object,
                "SafeDumper": object,
                "YAMLError": Exception,
                "safe_load": lambda *_a, **_k: {},
                "safe_dump": lambda *_a, **_k: "",
                "load": lambda *_a, **_k: {},
                "dump": lambda *_a, **_k: "",
            },
        ),
        ("opuslib_next", {"Encoder": object, "Decoder": object, "APPLICATION_VOIP": 2048}),
        ("ruamel", {"__path__": []}),
        ("ruamel.yaml", {"__path__": [], "YAML": lambda *a, **k: types.SimpleNamespace(load=lambda *x, **y: {}, dump=lambda *x, **y: None)}),
        ("ruamel.yaml.comments", {"CommentedMap": dict, "CommentedSeq": list}),
        ("jinja2", {"Template": object}),
        ("requests", {}),
        (
            "httpx",
            {
                "AsyncClient": object,
                "Response": object,
                "Timeout": lambda *a, **k: None,
                "Limits": lambda *a, **k: None,
                "HTTPError": Exception,
            },
        ),
        ("numpy", {"ndarray": object, "int16": object, "float32": object}),
        (
            "aiohttp",
            {
                "ClientSession": object,
                "ClientTimeout": lambda *a, **k: None,
                "ClientError": Exception,
                "TCPConnector": lambda *a, **k: None,
                "FormData": object,
                "WSMsgType": types.SimpleNamespace(TEXT=1, BINARY=2, CLOSE=8, CLOSED=257, ERROR=258),
                "web": _web_ns,
            },
        ),
        ("aiohttp.web", _web_ns.__dict__),
        ("websockets", {"ConnectionClosed": Exception}),
        (
            "loguru",
            {
                "logger": types.SimpleNamespace(
                    bind=lambda **k: types.SimpleNamespace(
                        info=lambda *a, **kw: None,
                        debug=lambda *a, **kw: None,
                        warning=lambda *a, **kw: None,
                        error=lambda *a, **kw: None,
                    ),
                    add=lambda *a, **k: 1,
                    remove=lambda *a, **k: None,
                    configure=lambda *a, **k: None,
                )
            },
        ),
    ):
        try:
            __import__(mod_name)
        except Exception:
            m = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(m, k, v)
            sys.modules[mod_name] = m
            added.append(mod_name)
    if "config.logger" not in sys.modules:
        _dummy_log = types.SimpleNamespace(
            bind=lambda **k: types.SimpleNamespace(
                info=lambda *a, **kw: None,
                debug=lambda *a, **kw: None,
                warning=lambda *a, **kw: None,
                error=lambda *a, **kw: None,
            )
        )
        if "config" not in sys.modules:
            _cfg_pkg = types.ModuleType("config")
            setattr(_cfg_pkg, "__path__", [str(HUB_ROOT / "config")])
            sys.modules["config"] = _cfg_pkg
            added.append("config")
        _log_mod = types.ModuleType("config.logger")
        setattr(_log_mod, "setup_logging", lambda *a, **k: _dummy_log)
        setattr(_log_mod, "create_connection_logger", lambda *a, **k: _dummy_log)
        sys.modules["config.logger"] = _log_mod
        added.append("config.logger")
    return added


class Round7RealUsageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._stubbed = _install_lightweight_stubs()

    @classmethod
    def tearDownClass(cls):
        for name in reversed(getattr(cls, "_stubbed", [])):
            sys.modules.pop(name, None)

    def test_01_tutor_dictation_voice_play_image_safety_and_cowrite_stem(self):
        tutor_p = _resolve_file("/usr/local/bin/thinksmart-tutor.py", "tutor/thinksmart-tutor.py")
        tut = _load_mod("ts_r20_tutor", tutor_p)
        try:
            with tempfile.TemporaryDirectory() as td:
                tp = pathlib.Path(td)
                with mock.patch.object(tut, "STATE_DIR", tp), \
                     mock.patch.object(tut, "PREFS_PATH", tp / "prefs.json"):
                    eng = types.SimpleNamespace(
                        mistakes=[],
                        sessions={},
                        _collect_live_snap_names=lambda: set(),
                        _spawn=lambda coro, **kw: (coro.close() if hasattr(coro, "close") else None),
                    )
                    dm = tut.DictationManager(eng)
                    dm._schedule_prefetch = lambda *_a, **_k: None
                    dm.start_from_text("apple, banana, cherry")

                    # Simulate revealed=True -> voice 'play' hides answers and stays ready
                    dm.issue_voice_cmd("reveal")
                    self.assertTrue(dm.revealed)
                    st_after_rv = dm.issue_voice_cmd("play")
                    self.assertFalse(st_after_rv["revealed"])
                    self.assertEqual(st_after_rv["phase"], "ready")

                    # Simulate graded sheet (phase='graded', revealed=True, current_idx=2)
                    dm.phase = "graded"
                    dm.revealed = True
                    dm.current_idx = 2
                    dm._save_state()

                    # 'replay' in graded review keeps phase='graded' & revealed=True
                    st_rep = dm.issue_voice_cmd("replay")
                    self.assertEqual(st_rep["phase"], "graded")
                    self.assertTrue(st_rep["revealed"])
                    self.assertEqual(st_rep["current_idx"], 2)

                    # 'play' after graded resets phase='ready', revealed=False, current_idx=0
                    st_play = dm.issue_voice_cmd("play")
                    self.assertEqual(st_play["phase"], "ready")
                    self.assertFalse(st_play["revealed"])
                    self.assertEqual(st_play["current_idx"], 0)

                    # PIL alpha-to-white compositing & dimension safety guards
                    if tut._HAS_PIL:
                        rgba = tut._PILImage.new("RGBA", (64, 64), (0, 0, 0, 0))
                        rgb = tut._pil_to_rgb_white(rgba)
                        self.assertEqual(rgb.mode, "RGB")
                        self.assertEqual(rgb.getpixel((10, 10)), (255, 255, 255))

                        png_buf = io.BytesIO()
                        rgba.save(png_buf, format="PNG", compress_level=0)
                        norm_jpg = tut._prep_dictation_jpeg_sync(png_buf.getvalue(), pencil_boost=False)
                        with tut._PILImage.open(io.BytesIO(norm_jpg)) as chk_im:
                            r_px, g_px, b_px = chk_im.getpixel((10, 10))
                            self.assertGreater(min(r_px, g_px, b_px), 240)

                        # Oversized dimension (> 8192px) rejected by both normalize_to_jpeg and _prep_dictation_jpeg_sync
                        bomb_im = tut._PILImage.new("RGB", (8200, 64), (255, 255, 255))
                        bomb_buf = io.BytesIO()
                        bomb_im.save(bomb_buf, format="JPEG", quality=50)
                        bomb_bytes = bomb_buf.getvalue()
                        self.assertLess(len(bomb_bytes), 1850000)

                        with self.assertRaises(ValueError) as ctx_d:
                            tut._prep_dictation_jpeg_sync(bomb_bytes)
                        self.assertIn("分辨率超出安全上限", str(ctx_d.exception))

                        ps = tut.PhoneStudioManager()
                        with self.assertRaises(ValueError) as ctx_n:
                            asyncio.run(ps.normalize_to_jpeg(bomb_bytes))
                        self.assertIn("分辨率超出安全上限", str(ctx_n.exception))

                    # CoWrite pruned-snap explain_item strips internal prompt from raw_rec['question']
                    tut_src = tutor_p.read_text(encoding="utf-8")
                    self.assertIn("伴写前置诊断锚点", tut_src)
                    self.assertIn("or raw_rec.get('question') == q_prompt", tut_src)
        finally:
            if hasattr(tut, "_IO_POOL"):
                tut._IO_POOL.shutdown(wait=False)
            sys.modules.pop("ts_r20_tutor", None)

    def test_02_admin_failover_communicate_bounded_reaps_on_cancel(self):
        adm_p = _resolve_file("/usr/local/bin/thinksmart-admin.py", "admin/thinksmart-admin.py")
        adm_src = adm_p.read_text(encoding="utf-8")
        idx = adm_src.index("async def _handle_failover_action")
        win = adm_src[idx : idx + 6000]
        self.assertIn("await _communicate_bounded(", win)
        self.assertNotIn("await asyncio.wait_for(\n                    proc.communicate(", win)
        self.assertIn("raise ApiError('备用线路连通实测超时，请检查网络后重试', 504)", win)

    def test_03_hub_stock_indices_reconnect_persona_and_summary_failover(self):
        ws_p = HUB_ROOT / "plugins_func/functions/web_search.py"
        ws_mod = _load_mod("ts_r20_web_search", ws_p)
        try:
            class _FakeResp:
                def __init__(self, status_code: int, text: str = "", content: bytes = b""):
                    self.status_code = status_code
                    self.text = text
                    self.content = content or text.encode("gbk", errors="ignore")
                    self.charset_encoding = "gbk"

            seen_urls = []

            class _FakeHttpClient:
                async def get(self, url, params=None, timeout=None):
                    seen_urls.append((url, params))
                    if "smartbox.gtimg.cn" in url:
                        return _FakeResp(200, text='v_hint="us~.IXIC~纳斯达克~nsdk~INDEX"')
                    if "qt.gtimg.cn" in url:
                        # 48 tilde-separated fields
                        f_sh = ["v_sh000001", "上证指数", "000001", "3350.12", "3340.00", "3342.00"] + ["0"] * 24 + ["20261201150000", "+10.12", "0.30", "3355.00", "3338.00"] + ["0"] * 12
                        f_ix = ["v_us.IXIC", "纳斯达克", ".IXIC", "19450.25", "19300.00", "19320.00"] + ["0"] * 24 + ["20261201160000", "+150.25", "0.78", "19480.00", "19290.00"] + ["0"] * 12
                        body = ";".join(["~".join(f_sh), "~".join(f_ix)]) + ";"
                        return _FakeResp(200, content=body.encode("gbk"))
                    return _FakeResp(404)

            with mock.patch.object(ws_mod, "_get_shared_http_client", return_value=_FakeHttpClient()):
                out = asyncio.run(ws_mod._search_realtime_stock("纳斯达克指数多少"))
            self.assertIn("us.IXIC", ",".join(u for u, _ in seen_urls))
            self.assertNotIn(",us,", ",".join(u for u, _ in seen_urls))
            self.assertIn("纳斯达克(.IXIC)", out)
            self.assertIn("最新价:19450.25", out)
        finally:
            sys.modules.pop("ts_r20_web_search", None)

        # Reconnect persona cache in connection.py + language in prompt_manager.get_quick_prompt
        conn_src = (HUB_ROOT / "core/connection.py").read_text(encoding="utf-8")
        init_idx = conn_src.index("def _initialize_components(")
        init_win = conn_src[init_idx : init_idx + 2200]
        self.assertIn("get_cached_device_role(self.device_id)", init_win)
        self.assertIn('language=getattr(self, "_active_role_lang", "") or None', init_win)

        pm_src = (HUB_ROOT / "core/utils/prompt_manager.py").read_text(encoding="utf-8")
        self.assertIn("def get_quick_prompt(self, user_prompt: str, device_id: str = None, emoji_enabled: bool = True, language: str = None)", pm_src)

        # mac_failover._default_llm_info accepts dict config
        mf_mod = _load_mod("ts_r20_mac_failover", HUB_ROOT / "core/utils/mac_failover.py")
        try:
            with mock.patch.object(mf_mod, "_load", return_value={}), \
                 mock.patch.object(mf_mod, "_load_base_cfg", return_value={}):
                cfg_dict = {
                    "selected_module": {"LLM": "HomeMacLLM"},
                    "LLM": {"HomeMacLLM": {"base_url": "http://198.51.100.10:8010/local-llm/v1"}},
                }
                name, target = mf_mod._default_llm_info(cfg_dict)
                self.assertEqual(name, "HomeMacLLM")
                self.assertEqual(target, ("198.51.100.10", 8010))
        finally:
            sys.modules.pop("ts_r20_mac_failover", None)

        ch_src = (HUB_ROOT / "core/agent/chat_history.py").read_text(encoding="utf-8")
        self.assertIn("_mf._default_llm_info(config)", ch_src)
        self.assertIn('_mf.note_ok("llm")', ch_src)

    def test_04_study_offline_voices_edge_tmp_and_parent_poll_sync(self):
        st_p = _resolve_file("/usr/local/bin/thinksmart-study.py", "study/thinksmart-study.py")
        st_src = st_p.read_text(encoding="utf-8")
        self.assertIn("MAC_OFFLINE_SWITCH, MAC_OFFLINE_PAUSE", st_src)
        self.assertIn("[MAC_OFFLINE_SWITCH, MAC_OFFLINE_PAUSE]", st_src)
        self.assertIn("os.urandom(4).hex()", st_src)

        parent_p = _resolve_file("/usr/local/share/thinksmart-study/parent.html", "study/web/parent.html")
        parent_html = parent_p.read_text(encoding="utf-8")
        self.assertIn("state = fresh; today = state.today; useTz(state.tz);\n    syncPollTimer();", parent_html)
        self.assertIn("if (cw > 0 && wasZero) { refresh(false); syncPollTimer(); }", parent_html)

    def test_05_mac_companion_tts_inflight_background_and_stream_httperror(self):
        if not IS_REPO or REPO_ROOT is None:
            return
        srv_src = (REPO_ROOT / "mac-companion/voice-server/server.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(srv_src.count("async with contextlib.aclosing("), 3)
        self.assertIn("background=BackgroundTask(_dec_local_tts_inflight)", srv_src)
        self.assertIn("background=BackgroundTask(_dec_speech_inflight)", srv_src)
        self.assertIn('logger.warning("TTS overflow stream interrupted (%s)"', srv_src)
        self.assertIn('logger.warning("Upstream SSE stream interrupted (%s)"', srv_src)

    def test_06_overlay_and_client_hub_tool_placeholder_and_desktimer_mcp(self):
        ov_p = _resolve_file("/usr/local/share/thinksmart-monitor/home_overlay.js", "monitor/web/home_overlay.js")
        ov_src = ov_p.read_text(encoding="utf-8")
        self.assertIn("if (t && t.source === 'mcp' && vcTurnTool && vcTurnTool.source === 'hub') vcTurnTool = null;", ov_src)
        self.assertIn("if (!vcTurnTool || !detectRichSpec('', '', vcTurnTool))", ov_src)

        app_js_p = _resolve_file("/opt/thinksmart/client/1.0.0-self/web/v2/app.js", "xiaozhi-client/web/v2/app.js")
        app_js = app_js_p.read_text(encoding="utf-8")
        self.assertIn("if (!(t && t.source === 'hub' && /^(?:self\\.|self_)/.test(t.name || '')))", app_js)

        from thinksmart_client import bridge, mcp

        desk_state = {"timer": {"phase": "running", "mode": "stopwatch", "elapsed": 42, "label": "写数学"}}

        class _HomeHandler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_GET(self):
                raw = json.dumps({"ok": True, "timer": desk_state["timer"]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                desk_state["timer"] = None
                raw = json.dumps({"ok": True, "timer": {"phase": "idle"}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), _HomeHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        old_base = bridge._HOME_BASE
        bridge._HOME_BASE = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            class _FakeClient:
                hub = types.SimpleNamespace(connected=True)

                def alarm_view(self):
                    return {"synced": True, "items": [], "missed": [], "ringing": None}

                async def delete_alarm(self, _id):
                    return None

            fc = _FakeClient()

            async def _run():
                # 1) Stopwatch must NOT be returned or cancelled when kind='timer'
                r1 = await mcp.handle(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "self.alarm.list", "arguments": {"kind": "timer"}}},
                    client=fc,
                )
                self.assertEqual(json.loads(r1["result"]["content"][0]["text"])["items"], [])
                r2 = await mcp.handle(
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "self.alarm.cancel", "arguments": {"kind": "timer"}}},
                    client=fc,
                )
                self.assertFalse(json.loads(r2["result"]["content"][0]["text"])["success"])
                self.assertIsNotNone(desk_state["timer"])

                # 2) Chiming DeskTimer (phase='done') IS stopped by self.alarm.cancel(kind='timer') or all=True
                desk_state["timer"] = {"phase": "done", "mode": "countdown", "remaining": 0, "label": "敷面膜"}
                self.assertIsNotNone(bridge.get_home_desk_timer(include_done=True))
                self.assertIsNone(bridge.get_home_desk_timer(include_done=False))
                r3 = await mcp.handle(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "self.alarm.cancel", "arguments": {"all": True}}},
                    client=fc,
                )
                j3 = json.loads(r3["result"]["content"][0]["text"])
                self.assertTrue(j3["success"])
                self.assertEqual(j3["cancelled"][0]["label"], "敷面膜")
                self.assertIsNone(desk_state["timer"])

            asyncio.run(_run())
        finally:
            bridge._HOME_BASE = old_base
            srv.shutdown()
            srv.server_close()

    def test_07_qqmusic_login_expiry_persistence_wx_remind_and_backoff(self):
        qq_p = _resolve_file("/usr/local/bin/thinksmart-qqmusic.py", "qqmusic/thinksmart-qqmusic.py")
        qq = _load_mod("ts_r20_qqmusic", qq_p)
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg_path = pathlib.Path(td) / "config.json"
                cfg_path.write_text("{}", encoding="utf-8")

                class _FakeLoginResp:
                    class _Hdrs:
                        @staticmethod
                        def get_all(_k):
                            return []

                    headers = _Hdrs()

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False

                    def read(self, *_a):
                        return json.dumps({
                            "req": {
                                "code": 0,
                                "data": {
                                    "musickey": "W_X_TESTKEY_123456",
                                    "str_musicid": "888888",
                                    "nick": "测试歌迷",
                                    "access_token_expires_in": 5184000,
                                },
                            }
                        }).encode("utf-8")

                with mock.patch.object(qq, "CONFIG_PATH", cfg_path), \
                     mock.patch.object(qq, "_safe_urlopen", return_value=_FakeLoginResp()):
                    prof = qq._exchange_code_for_musickey("CODE123", appid="wx_app")
                    self.assertIsNotNone(prof)
                    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertIn("psrf_access_token_expiresAt=", saved["cookies_str"])
                    dl = qq._login_deadline(saved)
                    self.assertIsNotNone(dl)
                    lh = qq.login_health()
                    self.assertEqual(lh["probe"], "ok")
                    self.assertIsNotNone(lh["days_left"])
                    rem_txt = qq._login_remind_text({"state": "expired", "days_left": -1, "deadline_text": "12月1日"})
                    self.assertIn("手机微信", rem_txt)

            qq_src = qq_p.read_text(encoding="utf-8")
            self.assertIn("last_probed_sig = ''", qq_src)
        finally:
            sys.modules.pop("ts_r20_qqmusic", None)

    def test_08_home_orient_ttl_reminder_wake_countdown_who_and_yearly_ui(self):
        home_p = _resolve_file("/usr/local/bin/thinksmart-home.py", "home/thinksmart-home.py")
        hm = _load_mod("ts_r20_home", home_p)
        try:
            with tempfile.TemporaryDirectory() as td:
                cd_path = pathlib.Path(td) / "countdowns.json"
                store = hm.CountdownStore(cd_path)
                created = store.upsert({
                    "title": "结婚纪念日",
                    "kind": "yearly_solar",
                    "category": "anniv",
                    "month": 5,
                    "day": 20,
                    "who": "妈妈",
                })
                self.assertEqual(created["who"], "妈妈")
                # Editing from screen/phone without passing 'who' must preserve '妈妈'!
                edited = store.upsert({
                    "id": created["id"],
                    "title": "结婚纪念日",
                    "kind": "yearly_solar",
                    "category": "anniv",
                    "month": 5,
                    "day": 21,
                    "pinned": True,
                })
                self.assertEqual(edited["who"], "妈妈")
                self.assertTrue(edited["pinned"])

            hm_src = home_p.read_text(encoding="utf-8")
            self.assertIn("and (now_m - _ACCEL_CACHE.get('sample_at', 0.0)) < 0.10):", hm_src)
            self.assertIn("_poke_home_display('message')\n            if send_preview is not None:", hm_src)
            self.assertIn("if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq) or _media_busy():", hm_src)
            self.assertIn("alarm_cancel_ev.set()\n            clip_player.stop()\n            await _cancel_timer_voice_say()", hm_src)
        finally:
            if hasattr(hm, "_IO_POOL"):
                hm._IO_POOL.shutdown(wait=False)
            sys.modules.pop("ts_r20_home", None)

        home_html_p = _resolve_file("/usr/local/share/thinksmart-home/index.html", "home/web/index.html")
        home_html = home_html_p.read_text(encoding="utf-8")
        self.assertIn("const wantYearlyFlag = (isYearlyRule && !useStartYear) ? 1 : 0;", home_html)
        self.assertIn("const dispD = mode === 'yearly' ? res.lunar_d : (d = res.lunar_d);", home_html)
        self.assertIn("const dispLeap = mode === 'yearly' ? !!res.lunar_leap : (leap = !!res.lunar_leap);", home_html)
        self.assertIn("payload.lunar_day = syConv ? syConv.lunar_d : d;", home_html)

    def test_09_intercom_sleep_current_503_passthrough_and_kiosk_numeric_keyboard(self):
        ic_p = _resolve_file("/usr/local/bin/thinksmart-intercom.py", "intercom/thinksmart-intercom.py")
        ic = _load_mod("ts_r20_intercom", ic_p)
        try:
            ic_src = ic_p.read_text(encoding="utf-8")
            self.assertIn('cur_sl.get("kind") in ("playlist", "current") and ms_d.get("paused")', ic_src)
            self.assertIn("r.status in (200, 400, 404, 409, 413, 429, 503)", ic_src)
            self.assertIn("r.status not in (200, 400)", ic_src)

            # Behavioral check: _relay_small_post preserves upstream 503 status & friendly error JSON
            class _FakeUpResp:
                status = 503

                class _Content:
                    @staticmethod
                    async def read(_n):
                        return json.dumps({"ok": False, "error": "保存失败，请稍后重试"}).encode("utf-8")

                content = _Content()

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

            class _FakeSess:
                def post(self, *_a, **_k):
                    return _FakeUpResp()

            class _FakeReqContent:
                @staticmethod
                async def read(_n):
                    return b'{"title":"test"}'

            req = types.SimpleNamespace(
                headers={"X-Intercom-Msg": "1", "Host": "127.0.0.1:18091", "Origin": "http://127.0.0.1:18091"},
                remote="127.0.0.1",
                content_type="application/json",
                content=_FakeReqContent(),
                app={"study_session": _FakeSess()},
                get=lambda _k, default=False: default,
            )
            resp = asyncio.run(ic._relay_small_post(req, "/api/home/countdowns", 4096))
            self.assertEqual(resp.status, 503)
        finally:
            sys.modules.pop("ts_r20_intercom", None)

        kb_p = _resolve_file("/usr/local/share/thinksmart-kiosk/keyboard.js", "kiosk/web/keyboard.js")
        kb_js = kb_p.read_text(encoding="utf-8")
        self.assertIn("function restoreNumType(el)", kb_js)
        self.assertIn("setLayout(next)", kb_js)
        self.assertIn("if (wantNum) kb.setLayout('num'); else kb.reset();", kb_js)
        self.assertIn(".replace(/^\\+(?=\\d|\\.)/, '')", kb_js)
        self.assertIn(".replace(/^(-?)\\.(\\d)/, '$10.$2')", kb_js)


if __name__ == "__main__":
    unittest.main()
