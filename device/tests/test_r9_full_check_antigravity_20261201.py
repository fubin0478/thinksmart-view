#!/opt/thinksmart-addons/venv/bin/python
"""Round 9 full-stack regression tests (2026-12-01 Antigravity).

Hermetic, zero-audio, zero-display-wake, zero-live-state-mutation suite covering:
1. XiaoZhi Hub ListenTextMessageHandler ('stop') VAD draining & multi-clause segmentation,
   and DoubaoStreamASR SAUC v3 0-length frame / non-JSON 0x0F error / bounded gunzip / recognize_pcm.
2. XiaoZhi Hub chat_history.sync() chronological SQLite ID ordering on cross-turn late tool insertion,
   and reply_progress.put(reply=True) consecutive assistant message coalescing.
3. XiaoZhi Hub AdminHandler._sync_optional_config preserving DEFAULT_HOTWORDS on reload,
   _rebind_conn_default_llm preventing split-brain when switch() returns False,
   mac_failover._close_llm_inst graceful shutdown, AudioRateController.stop_sending,
   and connection.py _components_ready / _speak_ok_fallback / receiveAudioHandle close_after_chat.
4. Client alarm-ring vs active listening / unsolicited TTS guards, AirPlay uxplay binary check,
   Kiosk settings -> Study voice PCM cache invalidation, Study pre-NTP _boot_clock_unsynced,
   Client Wi-Fi UI hidden-SSID/IP-refresh/64-hex PSK fixes, Intercom alarm AbortController & select guard,
   and tools/sync_device.py FORBIDDEN_RESTART_UNITS / systemd unit restart / symlink guards.
5. Admin _backup_import_ep set_wan_enabled fix, _merge_keep_secrets YAML None-mapping secret preservation,
   tts_preview HTTP 200 non-audio error rejection, and qweather forecast:current JWT->API-key fallback.
6. Tutor chunked /kiosk/tts (>200 chars) & HTTP 200 non-audio rejection, and chunked /kiosk/asr (>10s PCM).
7. Home QWeather HTTP 200 code 401/403 fallback & JWT-only optional-endpoint 403 non-lockout,
   and QQMusic seek / resume / jump / next / prev _sleep_op_seq advancement.
8. Monitor date-only expires parsing, Chinese/English billing cycle normalization, UTC 'Z' vs '+08:00'
   traffic ledger instant matching & rollover reboot proration, plus Mac-companion speech_text & manage.sh.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import queue
import sys
import tempfile
import threading
import time
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")


def _ensure_optional_stubs() -> None:
    try:
        import aiohttp  # noqa: F401
    except ModuleNotFoundError:
        class _HTTPExc(Exception):
            status = 500

            def __init__(self, *args, **kwargs):
                super().__init__(*args)
                self.headers = kwargs.get("headers") or {}
                self.text = kwargs.get("text", "")

        class _Response:
            def __init__(self, body=b"", status=200, headers=None, content_type=None, text=None, **_kw):
                self.body = body if text is None else text.encode("utf-8")
                self.status = status
                self.headers = dict(headers or {})
                self.content_type = content_type
                self.cookies = {}

            def set_cookie(self, k, v, **kw):
                self.cookies[k] = (v, kw)

            def del_cookie(self, k, **kw):
                self.cookies.pop(k, None)

        web_mod = types.ModuleType("aiohttp.web")
        web_mod.middleware = lambda fn: fn
        web_mod.AppKey = lambda name, _tp=None: name
        web_mod.HTTPException = _HTTPExc
        web_mod.HTTPBadRequest = type("HTTPBadRequest", (_HTTPExc,), {"status": 400})
        web_mod.HTTPForbidden = type("HTTPForbidden", (_HTTPExc,), {"status": 403})
        web_mod.HTTPNotFound = type("HTTPNotFound", (_HTTPExc,), {"status": 404})
        web_mod.HTTPUnsupportedMediaType = type("HTTPUnsupportedMediaType", (_HTTPExc,), {"status": 415})
        web_mod.Response = _Response
        web_mod.Request = object
        web_mod.get = lambda path, hdl, **kw: (path, hdl)
        web_mod.post = lambda path, hdl, **kw: (path, hdl)
        web_mod.delete = lambda path, hdl, **kw: (path, hdl)
        web_mod.json_response = lambda data=None, status=200, headers=None, **_kw: _Response(
            body=json.dumps(data or {}).encode("utf-8"), status=status, headers=headers, content_type="application/json"
        )
        for attr in ("Application", "StreamResponse", "FileResponse", "WebSocketResponse", "HTTPFound", "HTTPPermanentRedirect"):
            setattr(web_mod, attr, type(attr, (), {"__init__": lambda self, *a, **kw: None}))
        aio_mod = types.ModuleType("aiohttp")
        aio_mod.web = web_mod
        aio_mod.WSMsgType = types.SimpleNamespace(TEXT=1, BINARY=2, CLOSE=8, CLOSED=257, ERROR=258)
        aio_mod.ClientTimeout = lambda **kw: types.SimpleNamespace(**kw)
        for attr in ("ClientSession", "ClientError", "ClientPayloadError", "ClientConnectorError", "ClientConnectorSSLError", "TCPConnector", "FormData"):
            setattr(aio_mod, attr, type(attr, (Exception if "Error" in attr else object,), {"__init__": lambda self, *a, **kw: None}))
        sys.modules["aiohttp"] = aio_mod
        sys.modules["aiohttp.web"] = web_mod
        yarl_mod = types.ModuleType("yarl")
        yarl_mod.URL = str
        sys.modules.setdefault("yarl", yarl_mod)

    try:
        import yaml  # noqa: F401
    except ModuleNotFoundError:
        yaml_mod = types.ModuleType("yaml")
        yaml_mod.safe_load = lambda s: json.loads(s.read() if hasattr(s, "read") else str(s)) if str(s).strip().startswith("{") else {}
        yaml_mod.safe_dump = lambda d, **kw: json.dumps(d, ensure_ascii=False)
        yaml_mod.load = lambda s, Loader=None: yaml_mod.safe_load(s)
        yaml_mod.SafeLoader = object
        yaml_mod.YAMLError = ValueError
        sys.modules["yaml"] = yaml_mod

    try:
        import thinksmart_display  # noqa: F401
    except ModuleNotFoundError:
        disp_mod = types.ModuleType("thinksmart_display")
        disp_mod.DisplayControl = type("DisplayControl", (), {"__init__": lambda self, *a, **kw: None})
        disp_mod.wake_display = lambda *a, **kw: False
        disp_mod.is_display_blank = lambda *a, **kw: False
        sys.modules["thinksmart_display"] = disp_mod

    if not hasattr(hashlib, "scrypt"):
        hashlib.scrypt = lambda password, *, salt, n=16384, r=8, p=1, maxmem=0, dklen=32: hashlib.pbkdf2_hmac(
            "sha256", password, salt, 1000, dklen=dklen
        )


_ensure_optional_stubs()

REPO_ROOT = Path(__file__).resolve().parents[2]
ON_REPO = (REPO_ROOT / "device" / "install.sh").is_file()


def _p(repo_rel: str, dev_abs: str, dev_alt: str | None = None) -> Path:
    rp = REPO_ROOT / repo_rel
    if rp.exists():
        return rp
    dp = Path(dev_abs)
    if dp.exists() or not dev_alt:
        return dp
    return Path(dev_alt)


PATHS = {
    "hub_root": _p("device/xiaozhi-hub/main/xiaozhi-server", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server"),
    "listen_hdl": _p("device/xiaozhi-hub/main/xiaozhi-server/core/handle/textHandler/listenMessageHandler.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/handle/textHandler/listenMessageHandler.py"),
    "doubao_asr": _p("device/xiaozhi-hub/main/xiaozhi-server/core/providers/asr/doubao_stream.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/providers/asr/doubao_stream.py"),
    "chat_history": _p("device/xiaozhi-hub/main/xiaozhi-server/core/agent/chat_history.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/agent/chat_history.py"),
    "reply_progress": _p("device/xiaozhi-hub/main/xiaozhi-server/core/utils/reply_progress.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/utils/reply_progress.py"),
    "dialogue": _p("device/xiaozhi-hub/main/xiaozhi-server/core/utils/dialogue.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/utils/dialogue.py"),
    "admin_handler": _p("device/xiaozhi-hub/main/xiaozhi-server/core/admin/admin_handler.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/admin/admin_handler.py"),
    "mac_failover": _p("device/xiaozhi-hub/main/xiaozhi-server/core/utils/mac_failover.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/utils/mac_failover.py"),
    "audio_rate": _p("device/xiaozhi-hub/main/xiaozhi-server/core/utils/audioRateController.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/utils/audioRateController.py"),
    "send_audio": _p("device/xiaozhi-hub/main/xiaozhi-server/core/handle/sendAudioHandle.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/handle/sendAudioHandle.py"),
    "recv_audio": _p("device/xiaozhi-hub/main/xiaozhi-server/core/handle/receiveAudioHandle.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/handle/receiveAudioHandle.py"),
    "connection": _p("device/xiaozhi-hub/main/xiaozhi-server/core/connection.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/connection.py"),
    "asr_text": _p("device/xiaozhi-hub/main/xiaozhi-server/core/agent/asr_text.py", "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/agent/asr_text.py"),
    "client_app_py": _p("device/xiaozhi-client/thinksmart_client/app.py", "/opt/thinksmart/client/1.0.0-self/thinksmart_client/app.py"),
    "client_net_ctl": _p("device/xiaozhi-client/thinksmart_client/net_ctl.py", "/opt/thinksmart/client/1.0.0-self/thinksmart_client/net_ctl.py"),
    "client_settings_api": _p("device/xiaozhi-client/thinksmart_client/settings_api.py", "/opt/thinksmart/client/1.0.0-self/thinksmart_client/settings_api.py"),
    "client_app_js": _p("device/xiaozhi-client/web/v2/app.js", "/opt/thinksmart/client/1.0.0-self/web/v2/app.js"),
    "study_py": _p("device/study/thinksmart-study.py", "/usr/local/bin/thinksmart-study.py"),
    "intercom_py": _p("device/intercom/thinksmart-intercom.py", "/usr/local/bin/thinksmart-intercom.py"),
    "admin_py": _p("device/admin/thinksmart-admin.py", "/usr/local/bin/thinksmart-admin.py"),
    "tutor_py": _p("device/tutor/thinksmart-tutor.py", "/usr/local/bin/thinksmart-tutor.py"),
    "home_py": _p("device/home/thinksmart-home.py", "/usr/local/bin/thinksmart-home.py"),
    "qqmusic_py": _p("device/qqmusic/thinksmart-qqmusic.py", "/usr/local/bin/thinksmart-qqmusic.py"),
    "monitor_py": _p("device/monitor/thinksmart-monitor.py", "/usr/local/bin/thinksmart-monitor.py"),
    "monitor_html": _p("device/monitor/web/index.html", "/usr/local/share/thinksmart-monitor/index.html"),
    "sync_device": REPO_ROOT / "tools" / "sync_device.py",
    "speech_text": REPO_ROOT / "mac-companion" / "voice-server" / "speech_text.py",
    "manage_sh": REPO_ROOT / "mac-companion" / "voice-server" / "manage.sh",
}


def _load_file_mod(name: str, path: Path):
    src = path.read_text(encoding="utf-8")
    if sys.version_info < (3, 10) and "from __future__ import annotations" not in src[:512]:
        lines = src.splitlines(keepends=True)
        ins = 1 if (lines and lines[0].startswith("#!")) else 0
        while ins < len(lines) and (lines[ins].strip().startswith("#") or not lines[ins].strip()):
            ins += 1
        if ins < len(lines) and lines[ins].lstrip().startswith(('"""', "'''")):
            q = lines[ins].lstrip()[:3]
            if lines[ins].lstrip().count(q) < 2:
                ins += 1
                while ins < len(lines) and q not in lines[ins]:
                    ins += 1
            ins += 1
        lines.insert(ins, "from __future__ import annotations\n")
        src = "".join(lines)
    mod = types.ModuleType(name)
    mod.__file__ = str(path)
    mod.__package__ = name.rpartition(".")[0]
    sys.modules[name] = mod
    exec(compile(src, str(path), "exec"), mod.__dict__)
    return mod


class _HubImportEnv:
    def __enter__(self):
        self._orig_path = list(sys.path)
        self._orig_mods = dict(sys.modules)
        hub_str = str(PATHS["hub_root"])
        if hub_str not in sys.path:
            sys.path.insert(0, hub_str)
        py_ver_tag = f"python{sys.version_info.major}.{sys.version_info.minor}"
        hub_sp = Path("/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/.venv/lib") / py_ver_tag / "site-packages"
        if hub_sp.is_dir() and str(hub_sp) not in sys.path:
            sys.path.append(str(hub_sp))
        try:
            import numpy  # noqa: F401
        except ImportError:
            np_mod = types.ModuleType("numpy")
            np_mod.int16 = "int16"
            np_mod.float32 = "float32"
            np_mod.ndarray = list
            np_mod.frombuffer = lambda b, dtype=None: list(b)
            sys.modules["numpy"] = np_mod
        try:
            import loguru  # noqa: F401
        except ImportError:
            lg = types.SimpleNamespace(
                bind=lambda **kw: lg,
                info=lambda *a, **kw: None,
                warning=lambda *a, **kw: None,
                error=lambda *a, **kw: None,
                debug=lambda *a, **kw: None,
            )
            cfg_pkg = types.ModuleType("config")
            cfg_pkg.__path__ = [str(PATHS["hub_root"] / "config")]
            cfg_log = types.ModuleType("config.logger")
            cfg_log.setup_logging = lambda: lg
            cfg_log.create_connection_logger = lambda *a, **kw: lg
            cfg_log.build_module_string = lambda *a, **kw: ""
            sys.modules.setdefault("config", cfg_pkg)
            sys.modules["config.logger"] = cfg_log
        try:
            import websockets  # noqa: F401
        except ImportError:
            ws_mod = types.ModuleType("websockets")
            ws_mod.ConnectionClosed = Exception
            ws_mod.connect = lambda *a, **kw: None
            sys.modules["websockets"] = ws_mod
        try:
            import opuslib_next  # noqa: F401
        except ImportError:
            op_mod = types.ModuleType("opuslib_next")
            op_mod.Decoder = type("Decoder", (), {"__init__": lambda self, *a, **kw: None, "decode": lambda self, *a: b"\x00" * 1920})
            op_mod.Encoder = type("Encoder", (), {"__init__": lambda self, *a, **kw: None, "encode": lambda self, *a: b"\x00"})
            sys.modules["opuslib_next"] = op_mod
        try:
            import openai  # noqa: F401
        except ImportError:
            oa_mod = types.ModuleType("openai")
            oa_mod.OpenAI = type("OpenAI", (), {"__init__": lambda self, **kw: None})
            oa_types = types.ModuleType("openai.types")
            oa_types.CompletionUsage = object
            sys.modules["openai"] = oa_mod
            sys.modules["openai.types"] = oa_types
        try:
            import httpx  # noqa: F401
        except ImportError:
            hx = types.ModuleType("httpx")
            hx.Timeout = lambda *a, **kw: (a, kw)
            hx.Limits = lambda **kw: kw
            hx.Client = type("Client", (), {"__init__": lambda self, **kw: None, "close": lambda self: None})
            hx.AsyncClient = type("AsyncClient", (), {"__init__": lambda self, **kw: None})
            hx.Response = object
            sys.modules["httpx"] = hx
        try:
            import requests  # noqa: F401
        except ImportError:
            rq = types.ModuleType("requests")
            rq.RequestException = Exception
            rq.Session = type("Session", (), {"__init__": lambda self: None})
            sys.modules["requests"] = rq
        try:
            import portalocker  # noqa: F401
        except ImportError:
            pl_mod = types.ModuleType("portalocker")
            pl_mod.Lock = type("Lock", (), {"__init__": lambda self, *a, **kw: None, "__enter__": lambda self: self, "__exit__": lambda self, *a: False})
            sys.modules["portalocker"] = pl_mod
        try:
            import jinja2  # noqa: F401
        except ImportError:
            jj = types.ModuleType("jinja2")
            jj.Template = type("Template", (), {"__init__": lambda self, *a, **kw: None, "render": lambda self, **kw: ""})
            sys.modules["jinja2"] = jj
        try:
            import ruamel.yaml  # noqa: F401
        except ImportError:
            rm_pkg = types.ModuleType("ruamel")
            rm_yaml = types.ModuleType("ruamel.yaml")
            rm_yaml.YAML = type("YAML", (), {"__init__": lambda self, *a, **kw: None, "load": lambda self, s: {}, "dump": lambda self, d, s: None})
            rm_comments = types.ModuleType("ruamel.yaml.comments")
            rm_comments.CommentedMap = dict
            rm_comments.CommentedSeq = list
            sys.modules.setdefault("ruamel", rm_pkg)
            sys.modules["ruamel.yaml"] = rm_yaml
            sys.modules["ruamel.yaml.comments"] = rm_comments
        if sys.version_info < (3, 10) and "core.utils.util" not in sys.modules:
            ut_mod = types.ModuleType("core.utils.util")
            ut_mod.get_local_ip = lambda: "127.0.0.1"
            ut_mod.audio_to_data = lambda *a, **kw: []
            ut_mod.decode_audio_bytes = lambda *a, **kw: b""
            ut_mod.remove_punctuation_and_length = lambda s: (len(s), s)
            ut_mod.check_model_key = lambda *a, **kw: None
            sys.modules["core.utils.util"] = ut_mod
        return self

    def __exit__(self, exc_type, exc, tb):
        sys.path[:] = self._orig_path
        for k in list(sys.modules.keys()):
            if k not in self._orig_mods:
                sys.modules.pop(k, None)
        sys.modules.update(self._orig_mods)


class Round9FullCheckTests(unittest.TestCase):
    def test_01_hub_listen_stop_vad_and_doubao_frames(self):
        with _HubImportEnv():
            from core.providers.asr.dto.dto import InterfaceType

            # Mock heavy downstream imports before loading listenMessageHandler & doubao_stream cleanly
            fake_asr_base = types.ModuleType("core.providers.asr.base")
            fake_asr_base.ASRProviderBase = type(
                "ASRProviderBase",
                (),
                {"__init__": lambda self: None, "open_audio_channels": mock.AsyncMock(), "receive_audio": mock.AsyncMock()},
            )
            fake_asr_base.ASR_PREROLL_BYTES = 16000
            fake_asr_base.keep_last_bytes = lambda lst, n: None

            async def _fake_vad_ev(c, st):
                c.sent_ws.append(st)

            fake_asr_base.send_vad_event = _fake_vad_ev
            fake_rah = types.ModuleType("core.handle.receiveAudioHandle")
            fake_rah.handleAudioMessage = mock.AsyncMock()
            fake_rah.startToChat = mock.AsyncMock()
            fake_rah.mark_just_woken_up = lambda *a, **kw: None
            fake_rah.clear_just_woken_up = lambda *a, **kw: None
            fake_sah = types.ModuleType("core.handle.sendAudioHandle")
            fake_sah.send_stt_message = mock.AsyncMock()
            fake_sah.send_tts_message = mock.AsyncMock()
            with mock.patch.dict(
                sys.modules,
                {
                    "core.providers.asr.base": fake_asr_base,
                    "core.handle.receiveAudioHandle": fake_rah,
                    "core.handle.sendAudioHandle": fake_sah,
                },
            ):
                db_mod = _load_file_mod("ts_r9_doubao_asr", PATHS["doubao_asr"])
                DoubaoASR = db_mod.ASRProvider
                lm_mod = _load_file_mod("ts_r9_listen_hdl", PATHS["listen_hdl"])
                ListenTextMessageHandler = lm_mod.ListenTextMessageHandler

                class _FakeVAD:
                    def is_vad(self, c, pkt):
                        voiced = any(b != 0 for b in pkt)
                        if voiced:
                            c.client_have_voice = True
                            c.vad_last_voice_time = 123456.0
                        return voiced

                class _FakeASR:
                    interface_type = InterfaceType.NON_STREAM

                    def __init__(self):
                        self.calls = []

                    async def handle_voice_stop(self, c, frames, segments=None, segmented_bytes=0):
                        self.calls.append((list(frames), segments, segmented_bytes))

                class _FakeConn:
                    def __init__(self):
                        self.client_listen_mode = "auto"
                        self.last_activity_time = 0.0
                        self.asr = _FakeASR()
                        self.vad = _FakeVAD()
                        self.asr_audio_queue = queue.Queue()
                        self.asr_audio = []
                        self.client_have_voice = False
                        self.client_voice_stop = False
                        self.vad_last_voice_time = 0.0
                        self.asr_segments = []
                        self.asr_segment_start = 0
                        self.asr_voice_end = 0
                        self.features = {"vad_end": True}
                        self.session_id = "s-r9"
                        self.sent_ws = []

                    def reset_audio_states(self):
                        self.asr_audio = []
                        self.client_have_voice = False
                        self.client_voice_stop = False
                        self.asr_segments = []
                        self.asr_segment_start = 0
                        self.asr_voice_end = 0

                lh = ListenTextMessageHandler()
                c1 = _FakeConn()
                voiced_pkt = b"\x10\x02" * 320
                c1.asr_audio_queue.put_nowait(voiced_pkt)
                asyncio.run(lh.handle(c1, {"state": "stop"}))
                self.assertEqual(len(c1.asr.calls), 1)
                self.assertEqual(c1.asr.calls[0][0], [voiced_pkt])

                c2 = _FakeConn()
                pkt_c1 = b"\x11\x01" * 320
                pkt_c2 = b"\x22\x02" * 320
                c2.asr_audio = [pkt_c1]
                c2.client_have_voice = True
                c2.asr_segments = ["北京天气"]
                c2.asr_segment_start = 1
                c2.asr_voice_end = 1
                c2.asr_audio_queue.put_nowait(pkt_c2)
                asyncio.run(lh.handle(c2, {"state": "stop"}))
                self.assertEqual(len(c2.asr.calls), 1)
                frames_out, segs_out, done_b = c2.asr.calls[0]
                self.assertEqual(frames_out, [pkt_c1, pkt_c2])
                self.assertEqual(segs_out, ["北京天气"])
                self.assertEqual(done_b, len(pkt_c1))

            # Doubao SAUC v3 binary frame parser checks (including self=None contract)
            zero_seq_pkt = bytes([0x11, 0x91, 0x11, 0x00]) + (2).to_bytes(4, "big") + (0).to_bytes(4, "big")
            self.assertEqual(DoubaoASR.parse_response(None, zero_seq_pkt), {"payload_msg": {}})

            plain_err = b"upstream gateway timeout"
            err_pkt = bytes([0x11, 0xF0, 0x10, 0x00]) + (5001).to_bytes(4, "big") + len(plain_err).to_bytes(4, "big") + plain_err
            parsed_err = DoubaoASR.parse_response(None, err_pkt)
            self.assertEqual(parsed_err["code"], 5001)
            self.assertIn("upstream gateway timeout", parsed_err["payload_msg"]["error"])

            gz_ok = gzip.compress(json.dumps({"result": {"text": "你好世界"}}).encode("utf-8"))
            unseq_pkt = bytes([0x11, 0x90, 0x11, 0x00]) + len(gz_ok).to_bytes(4, "big") + gz_ok
            self.assertEqual(DoubaoASR.parse_response(None, unseq_pkt)["payload_msg"]["result"]["text"], "你好世界")
            legacy_12_pkt = bytes([0x11, 0x90, 0x11, 0x00]) + (1).to_bytes(4, "big") + len(gz_ok).to_bytes(4, "big") + gz_ok
            self.assertEqual(DoubaoASR.parse_response(None, legacy_12_pkt)["payload_msg"]["result"]["text"], "你好世界")

            from core.utils import mac_failover
            inst = DoubaoASR({"api_key": "db-secret-key", "resource_id": "volc.seedasr.sauc.duration"}, True)
            with mock.patch.object(mac_failover, "doubao_asr_once", new=mock.AsyncMock(return_value="测试识别成功")):
                self.assertEqual(inst.recognize_pcm(b"\x00\x01" * 1600), "测试识别成功")

    def test_02_hub_chat_history_cross_turn_order_and_consecutive_replies(self):
        with tempfile.TemporaryDirectory(prefix="ts_r9_hist_") as td, _HubImportEnv():
            from core.utils.dialogue import Dialogue, Message
            from core.utils import reply_progress, turn_gen
            from core.agent import chat_history

            db_path = Path(td) / "chat.db"
            store = chat_history.ChatDB(str(db_path))
            with mock.patch.object(chat_history, "db", return_value=store):
                dlg = Dialogue()
                dlg.put(Message(role="system", content="sys"))
                conn = types.SimpleNamespace(
                    device_id="AA:BB:CC:DD:EE:09",
                    config={"chat_history": {"enabled": True, "max_messages": 40, "max_tokens": 8000}},
                    dialogue=dlg,
                    reply_turns={},
                    sentence_id="sid1",
                )
                chat_history.load(conn, dlg, "OpenAILLM")

                # Turn 1 starts tool, then gets interrupted (cut)
                g1 = turn_gen.bump(conn)
                turn_gen.bind(conn, "sid1", g1)
                conn.sentence_id = "sid1"
                u1 = Message(role="user", content="查一下今天新闻")
                dlg.put(u1)
                reply_progress.note_turn(conn, "sid1", u1, dialogue=dlg)
                reply_progress.note_tool_start(conn, "sid1")
                reply_progress.cut(conn, 0, sentence_id="sid1")

                # Turn 2 runs quickly and syncs first
                g2 = turn_gen.bump(conn)
                turn_gen.bind(conn, "sid2", g2)
                conn.sentence_id = "sid2"
                u2 = Message(role="user", content="现在几点了")
                dlg.put(u2)
                reply_progress.note_turn(conn, "sid2", u2, dialogue=dlg)
                reply_progress.put(conn, "sid2", Message(role="assistant", content="现在是上午十点。"), reply=True)
                reply_progress.finish_turn(conn, "sid2")
                chat_history.sync(conn, dlg)

                # Turn 1's slow tool finishes late and inserts tool_calls + tool before Turn 1's cut mark & Turn 2
                tc_msg = Message(
                    role="assistant",
                    tool_calls=[{"id": "call_1", "type": "function", "function": {"name": "get_news", "arguments": "{}"}}],
                )
                tr_msg = Message(role="tool", content='{"items":[]}', tool_call_id="call_1")
                reply_progress.put(conn, "sid1", tc_msg, reply=False)
                reply_progress.put(conn, "sid1", tr_msg, reply=False)
                reply_progress.finish_turn(conn, "sid1")
                chat_history.sync(conn, dlg)

                rows = store.recent("AA:BB:CC:DD:EE:09", "OpenAILLM", 20)
                roles_and_txt = [(r["role"], bool(r["tool_calls"]), r["content"]) for r in rows]
                self.assertEqual(
                    roles_and_txt,
                    [
                        ("user", False, "查一下今天新闻"),
                        ("assistant", True, None),
                        ("tool", False, '{"items":[]}'),
                        ("assistant", False, chat_history.CUT_MARK),
                        ("user", False, "现在几点了"),
                        ("assistant", False, "现在是上午十点。"),
                    ],
                )

                # Consecutive assistant replies in one turn coalesce into one assistant message
                g3 = turn_gen.bump(conn)
                turn_gen.bind(conn, "sid3", g3)
                conn.sentence_id = "sid3"
                u3 = Message(role="user", content="播放周杰伦的晴天")
                dlg.put(u3)
                reply_progress.note_turn(conn, "sid3", u3, dialogue=dlg)
                reply_progress.put(conn, "sid3", Message(role="assistant", content="好的，马上播放。"), reply=True)
                reply_progress.put(conn, "sid3", Message(role="assistant", content="正在播放晴天。"), reply=True)
                reply_progress.finish_turn(conn, "sid3")
                non_sys = [m for m in dlg.dialogue if m.role != "system"]
                for i in range(1, len(non_sys)):
                    if non_sys[i].role == "assistant" and getattr(non_sys[i], "tool_calls", None) is None:
                        self.assertFalse(
                            non_sys[i - 1].role == "assistant" and getattr(non_sys[i - 1], "tool_calls", None) is None
                        )
                self.assertIn("好的，马上播放。", dlg.dialogue[-1].content)
                self.assertIn("正在播放晴天。", dlg.dialogue[-1].content)
            store._conn.close()

    def test_03_hub_kiosk_reload_hotwords_llm_rebind_failover_and_rate_ctl(self):
        with _HubImportEnv():
            from core.agent import asr_text
            from core.utils import mac_failover
            from core.utils.audioRateController import AudioRateController

            fake_mi = types.ModuleType("core.utils.modules_initialize")
            fake_mi.initialize_modules = lambda *a, **kw: {}
            fake_mi.initialize_tts = lambda *a, **kw: None
            fake_mi.initialize_asr = lambda *a, **kw: None
            with mock.patch.dict(sys.modules, {"core.utils.modules_initialize": fake_mi}):
                import core.admin.admin_handler as ah_mod
                AdminHandler = ah_mod.AdminHandler

            ah = object.__new__(AdminHandler)
            ah.config = {"asr_hotwords": ["旧热词"], "weather_city": "旧城市"}
            fake_c = types.SimpleNamespace(config={"asr_hotwords": ["旧热词"], "weather_city": "旧城市"})
            with mock.patch.object(ah_mod.connections, "snapshot", return_value=[{"session_id": "s1"}]), \
                 mock.patch.object(ah_mod.connections, "get", return_value=fake_c):
                ah._sync_optional_config("asr_hotwords", {})
                ah._sync_optional_config("weather_city", {})
            self.assertNotIn("asr_hotwords", ah.config)
            self.assertNotIn("asr_hotwords", fake_c.config)
            self.assertNotIn("weather_city", ah.config)
            self.assertTrue(len(asr_text.hotwords_of(ah.config)) >= 10)

            ws_placeholder = object()
            default_dlg = object()
            ah.ws_server = types.SimpleNamespace(_llm=ws_placeholder)
            ah.config = {"selected_module": {"LLM": "ChatGLMLLM"}, "LLM": {}}
            conn_split = types.SimpleNamespace(
                llm=object(),
                llm_model_name="OpenAILLM",
                dialogue=object(),
                hub_route={"current": "OpenAILLM", "dialogues": {}},
            )

            async def _run_rebind():
                with mock.patch.object(ah_mod.llm_router, "switch", return_value=False), \
                     mock.patch.object(ah_mod.llm_router, "_dialogue_for", return_value=default_dlg), \
                     mock.patch.object(ah_mod.llm_router, "_attach") as m_att:
                    await ah._rebind_conn_default_llm(conn_split, "ChatGLMLLM", {"LLM": {"ChatGLMLLM": {"api_key": "你的key"}}})
                    return m_att

            m_att = asyncio.run(_run_rebind())
            self.assertEqual(conn_split.llm_model_name, "ChatGLMLLM")
            self.assertEqual(conn_split.hub_route["current"], "ChatGLMLLM")
            self.assertIs(conn_split.dialogue, default_dlg)
            self.assertIs(conn_split.llm, ws_placeholder)
            m_att.assert_called_once_with(conn_split, ws_placeholder)

            closed_flags = {"shutdown": 0, "raw_close": 0}
            fake_llm = types.SimpleNamespace(
                shutdown=lambda: closed_flags.__setitem__("shutdown", closed_flags["shutdown"] + 1),
                _http_client=types.SimpleNamespace(close=lambda: closed_flags.__setitem__("raw_close", closed_flags["raw_close"] + 1)),
            )
            mac_failover._close_llm_inst(fake_llm)
            self.assertEqual(closed_flags["shutdown"], 1)
            self.assertEqual(closed_flags["raw_close"], 0)

            async def _run_arc():
                arc = AudioRateController(frame_duration=60)
                arc.queue_empty_event.clear()
                arc.start_sending(lambda _pkt: asyncio.sleep(0))
                self.assertIsNotNone(arc.pending_send_task)
                arc.stop_sending()
                self.assertIsNone(arc.pending_send_task)
                self.assertTrue(arc.queue_empty_event.is_set())

            asyncio.run(_run_arc())

            conn_src = PATHS["connection"].read_text(encoding="utf-8")
            self.assertIn("_components_ready", conn_src)
            self.assertIn("抱歉，暂时没查到结果，请稍后再试。", conn_src)
            rah_src = PATHS["recv_audio"].read_text(encoding="utf-8")
            self.assertLess(rah_src.index("conn.close_after_chat = False"), rah_src.index("await handle_call_name"))

    def test_04_client_alarm_ring_race_study_ntp_voice_cache_and_wifi_ui(self):
        with tempfile.TemporaryDirectory(prefix="ts_r9_study_") as td:
            td_p = Path(td)
            orig_env = {k: os.environ.get(k) for k in ("STUDY_STATE_DIR",)}
            os.environ["STUDY_STATE_DIR"] = str(td_p)
            try:
                study_mod = _load_file_mod("ts_r9_study_mod", PATHS["study_py"])
                study_mod.STATE = td_p
                study_mod.CONFIG_PATH = td_p / "config.json"
                study_mod.VOICE_DIR = td_p / "voice"
                study_mod.VOICE_DIR.mkdir(parents=True, exist_ok=True)
                (study_mod.VOICE_DIR / "cached1.pcm").write_bytes(b"\x00\x00" * 400)

                fake_ts_dir = td_p / "timesync"
                fake_ts_dir.mkdir()
                fake_flag = fake_ts_dir / "synchronized"
                fake_up = td_p / "uptime"
                fake_up.write_text("300.0 500.0\n", encoding="ascii")
                with mock.patch.object(study_mod, "TIMESYNC_FLAG", fake_flag), \
                     mock.patch.object(study_mod, "UPTIME_PATH", fake_up):
                    self.assertFalse(study_mod._boot_clock_unsynced())
                    with mock.patch.object(study_mod, "STATE", Path("/var/lib/thinksmart-study")):
                        self.assertTrue(study_mod._boot_clock_unsynced())
                        fake_flag.write_text("", encoding="ascii")
                        self.assertFalse(study_mod._boot_clock_unsynced())

                study_src = PATHS["study_py"].read_text(encoding="utf-8")
                self.assertIn("body.get('clear_cache') is True", study_src)

                c_app_src = PATHS["client_app_py"].read_text(encoding="utf-8")
                self.assertIn("if getattr(self, 'ring', None) and kind in ('stt', 'vad', 'tts'):", c_app_src)
                self.assertIn("if self.mute_audio or getattr(self, 'ring', None):", c_app_src)
                self.assertIn("await self.abort('alarm_ringing')", c_app_src)

                net_src = PATHS["client_net_ctl"].read_text(encoding="utf-8")
                self.assertIn("os.path.isfile('/usr/bin/uxplay')", net_src)
                self.assertNotIn("thinksmart-airplay.py", net_src.split("def airplay_status_sync")[1].split("def ")[0])

                s_api_src = PATHS["client_settings_api"].read_text(encoding="utf-8")
                self.assertIn("'clear_cache': True", s_api_src)

                app_js = PATHS["client_app_js"].read_text(encoding="utf-8")
                self.assertIn("t.ssid = targetSsid;", app_js)
                self.assertIn("const ssid = curTarget.ssid || wifi.ssid;", app_js)
                self.assertIn("{ saved: false, active: false }", app_js)
                self.assertGreaterEqual(app_js.count("renderIp();"), 3)

                ic_src = PATHS["intercom_py"].read_text(encoding="utf-8")
                self.assertIn("document.activeElement !== toneSel", ic_src)
                self.assertGreaterEqual(ic_src.split("async function alarmAct")[1].split("async function deletePhoneAlarm")[0].count("AbortController"), 2)

                if PATHS["sync_device"].is_file():
                    sd_mod = _load_file_mod("ts_r9_sync_dev", PATHS["sync_device"])
                    self.assertIn("thinksmart-intercom-tunnel-jp.service", sd_mod.FORBIDDEN_RESTART_UNITS)
                    self.assertIn("tas5782m-preinit.service", sd_mod.FORBIDDEN_RESTART_UNITS)
                    sd_src = PATHS["sync_device"].read_text(encoding="utf-8")
                    self.assertIn("Refusing to overwrite symlink target", sd_src)
                    self.assertIn("extra_unit_mods", sd_src)
            finally:
                for k, v in orig_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_05_admin_wan_attr_merge_none_tts_preview_and_qweather_fallback(self):
        with tempfile.TemporaryDirectory(prefix="ts_r9_admin_") as td:
            td_p = Path(td)
            orig_env = os.environ.get("ADMIN_STATE_DIR")
            os.environ["ADMIN_STATE_DIR"] = str(td_p)
            try:
                adm = _load_file_mod("ts_r9_admin_mod", PATHS["admin_py"])
                restored_yaml = {"failover": {"asr": None, "llm": {"base_url": "https://api.deepseek.com"}}}
                live_yaml = {
                    "failover": {
                        "asr": {"api_key": "live-doubao-key"},
                        "llm": {"base_url": "https://api.deepseek.com", "api_key": "live-ds-key"},
                    }
                }
                merged_y = adm._merge_keep_secrets(restored_yaml, live_yaml)
                self.assertEqual(merged_y["failover"]["asr"]["api_key"], "live-doubao-key")
                self.assertEqual(merged_y["failover"]["llm"]["api_key"], "live-ds-key")

                adm_src = PATHS["admin_py"].read_text(encoding="utf-8")
                self.assertNotIn("self.wan.", adm_src)
                self.assertIn("self.set_wan_enabled(False)", adm_src)
                self.assertEqual(adm_src.count("await _verify_outbound_url("), 12)
                self.assertIn("克隆 TTS 返回了非音频错误体", adm_src)
                self.assertIn("OpenAI TTS 返回了非音频数据", adm_src)

                class _FakeResp:
                    def __init__(self, status, payload, headers=None):
                        self.status = status
                        self._raw = json.dumps(payload).encode("utf-8") if isinstance(payload, dict) else payload
                        self.headers = headers or {"Content-Type": "application/json"}

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *a):
                        return False

                calls_seen = []

                class _FakeSess:
                    def get(self, url, params=None, headers=None, **kw):
                        calls_seen.append((url, dict(headers or {})))
                        is_jwt = "Authorization" in (headers or {})
                        if "/geo/v2/city/lookup" in url:
                            return _FakeResp(200, {"code": "200", "location": [{"id": "101010100", "name": "测试城", "lat": "39.9", "lon": "116.4"}]})
                        if is_jwt:
                            return _FakeResp(403, {"code": "403"})
                        return _FakeResp(200, {"temperature": {"value": 22}, "condition": {"text": "晴"}, "humidity": 0.45})

                fake_adm = object.__new__(adm.Admin)
                fake_adm.sess = _FakeSess()
                fake_merged = {"plugins": {"get_weather": {"api_host": "api.qweather.com", "api_key": "live-qw-key"}}}
                with mock.patch.object(adm, "json_body", new=mock.AsyncMock(return_value={"kind": "qweather", "city": "测试城"})), \
                     mock.patch.object(adm, "_has_valid_qweather_jwt", return_value=True), \
                     mock.patch.object(adm, "_mint_admin_qweather_jwt", return_value="fake.jwt.token"), \
                     mock.patch.object(adm, "load_hub_configs", return_value=(fake_merged, {})), \
                     mock.patch.object(adm, "_verify_outbound_url", new=mock.AsyncMock(return_value=None)), \
                     mock.patch.object(adm, "read_resp_bounded", new=mock.AsyncMock(side_effect=lambda r, _lim: r._raw)):
                    resp = asyncio.run(fake_adm.test_settings(object()))
                body_j = json.loads(resp.body.decode("utf-8"))
                self.assertTrue(body_j["ok"])
                self.assertIn("22°C", body_j["message"])
                self.assertEqual(len(calls_seen), 4)
            finally:
                if orig_env is None:
                    os.environ.pop("ADMIN_STATE_DIR", None)
                else:
                    os.environ["ADMIN_STATE_DIR"] = orig_env

    def test_06_tutor_chunked_kiosk_tts_and_long_kiosk_asr(self):
        with tempfile.TemporaryDirectory(prefix="ts_r9_tutor_") as td:
            td_p = Path(td)
            orig_s = os.environ.get("TUTOR_STATE_DIR")
            orig_n = os.environ.get("TUTOR_SNAP_DIR")
            os.environ["TUTOR_STATE_DIR"] = str(td_p / "state")
            os.environ["TUTOR_SNAP_DIR"] = str(td_p / "snaps")
            try:
                tut = _load_file_mod("ts_r9_tutor_mod", PATHS["tutor_py"])
                eng = object.__new__(tut.TutorEngine)
                eng.tts_cache = collections.OrderedDict()
                eng._tts_cache_bytes = 0
                eng._tts_inflight = {}
                eng._tts_down_until = 0.0
                eng._load_gateway_cfg = lambda: {"selected_module": {"TTS": "EdgeTTS", "ASR": "SherpaASR"}}

                @contextlib.asynccontextmanager
                async def _noop_slot(**_kw):
                    yield

                eng._acquire_tts_slot = _noop_slot

                def _make_wav(samples: int = 2400) -> bytes:
                    buf = io.BytesIO()
                    with wave.open(buf, "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(24000)
                        wf.writeframes(b"\x08\x00" * samples)
                    return buf.getvalue()

                tts_posts = []

                class _FakeHubResp:
                    def __init__(self, status, body, ctype="audio/wav"):
                        self.status = status
                        self._body = body
                        self.headers = {"Content-Type": ctype}

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *a):
                        return False

                class _FakeHubClient:
                    def post(self, url, json=None, data=None, headers=None, timeout=None):
                        if "/kiosk/tts" in url:
                            txt = (json or {}).get("text", "")
                            tts_posts.append(txt)
                            if len(txt) > 200:
                                return _FakeHubResp(400, b'{"ok":false,"error":"too long"}', "application/json")
                            if "TRIGGER_BAD_JSON" in txt:
                                return _FakeHubResp(200, b'{"error":"gateway html"}' * 30, "application/json")
                            return _FakeHubResp(200, _make_wav(2400), "audio/wav")
                        if "/kiosk/asr" in url:
                            if len(data) > 320000:
                                return _FakeHubResp(400, b'{"ok":false,"error":"too long"}', "application/json")
                            return _FakeHubResp(200, b'{"ok":true,"text":"\xe7\xac\xac\xe4\xb8\x80\xe6\xae\xb5"}', "application/json")
                        raise AssertionError(url)

                eng.http = _FakeHubClient()
                eng.tts_http = _FakeHubClient()
                long_math = ("第一步，我们先看已知条件，把三角形的面积公式列出来，底乘高除以二等于二十四平方厘米。" * 6)
                self.assertGreater(len(long_math), 240)
                with mock.patch.object(tut.TutorEngine, "_tts_endpoint", return_value=("", "xiaohe")), \
                     mock.patch.object(tut.TutorEngine, "_asr_endpoint", return_value=("", "local", "qwen3-asr")), \
                     mock.patch.object(tut, "_read_resp_bounded", new=mock.AsyncMock(side_effect=lambda r, _lim: r._body)):
                    wav_out = asyncio.run(eng.synthesize_wav(long_math))
                    self.assertNotEqual(wav_out, tut._FALLBACK_SILENT_WAV)
                    self.assertEqual(wav_out[:4], b"RIFF")
                    self.assertGreaterEqual(len(tts_posts), 2)
                    self.assertTrue(all(len(c) <= 200 for c in tts_posts))

                    bad_wav = asyncio.run(eng.synthesize_wav("TRIGGER_BAD_JSON 请测试异常回包"))
                    self.assertEqual(bad_wav, tut._FALLBACK_SILENT_WAV)
                    self.assertEqual(len(eng.tts_cache), 1)

                    long_pcm_buf = io.BytesIO()
                    with wave.open(long_pcm_buf, "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(16000)
                        wf.writeframes(b"\x02\x00" * (16000 * 18))
                    asr_txt = asyncio.run(eng.transcribe_voice_wav(long_pcm_buf.getvalue()))
                    self.assertEqual(asr_txt, "第一段第一段")
            finally:
                if orig_s is None:
                    os.environ.pop("TUTOR_STATE_DIR", None)
                else:
                    os.environ["TUTOR_STATE_DIR"] = orig_s
                if orig_n is None:
                    os.environ.pop("TUTOR_SNAP_DIR", None)
                else:
                    os.environ["TUTOR_SNAP_DIR"] = orig_n

    def test_07_home_qweather_jwt_and_qqmusic_sleep_seq(self):
        with tempfile.TemporaryDirectory(prefix="ts_r9_home_") as td:
            td_p = Path(td)
            orig_h = os.environ.get("HOME_STATE_DIR")
            orig_q = os.environ.get("QW_CFG_DIR")
            orig_m = os.environ.get("QQMUSIC_CFG_DIR")
            os.environ["HOME_STATE_DIR"] = str(td_p / "home")
            os.environ["QW_CFG_DIR"] = str(td_p / "qw")
            os.environ["QQMUSIC_CFG_DIR"] = str(td_p / "qqm")
            try:
                hm = _load_file_mod("ts_r9_home_mod", PATHS["home_py"])

                class _FakeContent:
                    def __init__(self, raw: bytes):
                        self._io = io.BytesIO(raw)

                    async def read(self, n=-1):
                        return self._io.read(n)

                class _FakeResp:
                    def __init__(self, status: int, data: dict):
                        self.status = status
                        self.content = _FakeContent(json.dumps(data).encode("utf-8"))

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *a):
                        return False

                seen_hdrs = []

                class _FakeSess:
                    def get(self, url, params=None, headers=None, **kw):
                        seen_hdrs.append((url, dict(headers or {})))
                        if "/airquality/" in url:
                            return _FakeResp(403, {"code": "403"})
                        if "Authorization" in (headers or {}):
                            return _FakeResp(200, {"code": "401"})
                        return _FakeResp(200, {"temperature": {"value": 20}})

                async def _run_weather():
                    w = hm.Weather()
                    hm._QW_JWT["bad_until_mono"] = 0.0
                    with mock.patch.object(hm, "qweather_jwt", return_value="jwt-tok"), \
                         mock.patch.object(hm, "qweather_headers", return_value=({"Authorization": "Bearer jwt-tok"}, True)):
                        with self.assertRaises(ConnectionError):
                            await w._get(_FakeSess(), "api.qweather.com", "", "/airquality/v1/current/39.9/116.4")
                    self.assertEqual(hm._QW_JWT["bad_until_mono"], 0.0)

                    seen_hdrs.clear()
                    with mock.patch.object(hm, "qweather_jwt", return_value="jwt-tok"), \
                         mock.patch.object(hm, "qweather_headers", return_value=({"Authorization": "Bearer jwt-tok"}, True)):
                        res_ok = await w._get(_FakeSess(), "api.qweather.com", "fallback-key", "forecast:current", {"location": "116.40,39.90"})
                    self.assertEqual(res_ok["now"]["temp"], "20")
                    self.assertEqual(len(seen_hdrs), 2)
                    self.assertIn("X-QW-Api-Key", seen_hdrs[1][1])

                asyncio.run(_run_weather())

                qm = _load_file_mod("ts_r9_qqm_mod", PATHS["qqmusic_py"])
                player = object.__new__(qm.QQMusicEngine)
                player._lock = threading.RLock()
                player._sleep_op_seq = 10
                player._sleep_replaced_seq = 10
                player.sleep_session = None
                player.sleep_mode = None
                player.ambient_preset = None
                player.ambient_layer = None
                player._ambient_buf = None
                player._ambient_layer_buf = None
                player._amb_stop_fade = False
                player._duck_leases = {}
                player.study_duck_until = 0.0
                player._preview = None
                player.play_mode = "loop"
                player.queue = [
                    {"mid": "m1", "title": "Song1", "artist": "A", "duration": 200, "url": "https://example.com/1.mp3"},
                    {"mid": "m2", "title": "Song2", "artist": "B", "duration": 200, "url": "https://example.com/2.mp3"},
                ]
                player.index = 0
                player.playing = True
                player.paused = True
                player.ducked = False
                player._just_started_until = 0.0
                player.just_started = False
                player._fail_streak = 0
                player.elapsed_base = 12.0
                player.play_started_mono = 0.0
                player.lyrics = []
                player.lyrics_seq = 0
                player._proc = None
                player._gen = 1
                player._starting_gen = 1
                player._clear_duck_except_home_locked = lambda: None
                player._stop_proc_locked = lambda: False
                player._snapshot_radio_progress_locked = lambda: None
                player._send_aec_flush = lambda: None
                player._pause_bluetooth_if_streaming = lambda: None
                player.save_session = lambda: None
                player._start_current_track = lambda *a, **kw: None
                player._public_track = lambda tr: dict(tr)
                with mock.patch.object(qm, "_yield_airplay_audio_if_active", return_value=None):
                    player.control("resume")
                    self.assertEqual(player._sleep_op_seq, 11)
                    player.control("next")
                    self.assertEqual(player._sleep_op_seq, 12)
                    player.control("prev")
                    self.assertEqual(player._sleep_op_seq, 13)
                    player.control("jump", index=1)
                    self.assertEqual(player._sleep_op_seq, 14)
            finally:
                for k, v in (("HOME_STATE_DIR", orig_h), ("QW_CFG_DIR", orig_q), ("QQMUSIC_CFG_DIR", orig_m)):
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_08_monitor_expiry_cycle_ledger_and_mac_companion(self):
        with tempfile.TemporaryDirectory(prefix="ts_r9_mon_") as td:
            td_p = Path(td)
            mon = _load_file_mod("ts_r9_mon_mod", PATHS["monitor_py"])
            soon_date = (dt.datetime.now(mon.SH_TZ) + dt.timedelta(days=2)).strftime("%Y-%m-%d")

            bill = mon.summarize_fleet_billing([
                {"name": "HK-Node", "price": "$5", "cycle": "monthly", "expires": soon_date},
                {"name": "JP-Node", "price": "¥100", "cycle": "季付", "expires": ""},
            ])
            self.assertEqual(bill["usd_year"], 60.0)
            self.assertEqual(bill["cny_year"], 400.0)
            self.assertIsNotNone(bill["nearest"])
            self.assertLessEqual(bill["nearest"][0], 3)

            m_inst = object.__new__(mon.Monitor)
            m_inst._lock = threading.Lock()
            m_inst.connected = True
            m_inst.auto_discover = True
            m_inst.seed = []
            m_inst._seed_fallback = []
            m_inst.received_at = time.monotonic()
            m_inst.servers = [{"id": 1, "name": "HK-Node", "alive": True, "expires": soon_date}]
            m_inst.traffic = {"available": False}
            m_inst.traffic_config = {"server_id": 3}
            m_inst.carriers = []
            m_inst._carriers_updated_mono = 0.0
            m_inst._badge_sig = None
            m_inst._badge_changed_at = 0
            m_inst.open_ui_seq = 0
            m_inst._open_ui_mono = 0.0
            m_inst._open_ui_cmd = ""
            m_inst._runtime_override = lambda: None
            m_inst._reload_traffic_config = lambda: None
            m_inst._reload_servers_config = lambda: False
            badge = m_inst.compute_badge()
            self.assertTrue(badge["bad"])
            self.assertIn("天", badge["text"])

            self.assertTrue(mon._same_iso_instant("2026-11-30T16:00:00Z", "2026-12-01T00:00:00+08:00"))
            ledger_file = td_p / "traffic_ledger.json"
            start_dt, end_dt = mon.compute_billing_cycle(1, dt.datetime(2026, 12, 5, 12, 0, tzinfo=mon.SH_TZ))
            utc_from = start_dt.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
            utc_to = end_dt.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
            ledger_file.write_text(
                json.dumps({"9": {"from": utc_from, "to": utc_to, "acc_in": 1000, "acc_out": 2000, "last_in": 100, "last_out": 200, "complete": True, "updated_at": start_dt.timestamp() + 60}}),
                encoding="utf-8",
            )
            m_inst._ledger_path = ledger_file
            m_inst._ledger_stat = None
            m_inst._traffic_ledger = {}
            m_inst._ledger_dirty = False
            m_inst._load_traffic_ledger()
            m_inst._effective_local_rules = lambda: {
                "9": {
                    "server_id": 9,
                    "reset_day": 1,
                    "limit_bytes": 100_000_000_000,
                    "mode": "both",
                    "complete_from": "2026-01-01T00:00:00+08:00",
                    "calibration": {"from": utc_from, "to": utc_to, "used_bytes": 50000, "observed_bytes": 1000, "extra_bytes": 0},
                }
            }
            m_inst._known_id_set = lambda: {9}
            extra = m_inst._build_local_extra_traffic(dt.datetime(2026, 12, 5, 12, 0, tzinfo=mon.SH_TZ).timestamp())
            self.assertTrue(extra["9"]["calibrated"])
            self.assertEqual(extra["9"]["used_bytes"], 50000 + 3000 - 1000)

            mon_html = PATHS["monitor_html"].read_text(encoding="utf-8")
            self.assertIn("function normCycle(raw)", mon_html)
            self.assertGreaterEqual(mon_html.count("normCycle(s.cycle)"), 3)

            if PATHS["speech_text"].is_file():
                fake_n2w = None
                try:
                    import num2words  # noqa: F401
                except ModuleNotFoundError:
                    _wmap = {0: "zero", 1: "one", 5: "five", 10: "ten", 12: "twelve", 14: "fourteen"}
                    fake_n2w = types.ModuleType("num2words")
                    fake_n2w.num2words = lambda n, lang="en": _wmap.get(int(n), str(n))
                    sys.modules["num2words"] = fake_n2w
                try:
                    st_mod = _load_file_mod("ts_r9_speech_text", PATHS["speech_text"])
                    out_24 = st_mod.for_speech("Flight departs at 14:10 p.m.", "en")
                    self.assertIn("fourteen ten", out_24)
                    self.assertNotIn(":", out_24)
                    self.assertNotIn("evening", out_24)
                    out_12 = st_mod.for_speech("Meet at 10:05 a.m.", "en")
                    self.assertIn("ten oh five in the morning", out_12)
                finally:
                    if fake_n2w is not None:
                        sys.modules.pop("num2words", None)

            if PATHS["manage_sh"].is_file():
                msh = PATHS["manage_sh"].read_text(encoding="utf-8")
                self.assertIn("bootout_and_wait()", msh)
                self.assertLess(msh.index('chosen="Qwen3.5-9B-Q8_0.gguf"'), msh.index('chosen="Qwen3.5-9B-Q4_K_M.gguf"'))


if __name__ == "__main__":
    unittest.main(verbosity=2)
