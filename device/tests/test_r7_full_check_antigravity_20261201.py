#!/opt/thinksmart-addons/venv/bin/python
"""Round 7 full-stack regression tests (2026-12-01 Antigravity).

Hermetic, zero-audio, zero-display-wake, zero-live-state-mutation suite covering:
1. XiaoZhi Hub mac_failover primary recovery reset (probe_down/probe_fail), routed-LLM
   isolation in wrap_llm, partial .config.yaml + server.config target resolution, and
   non-speakable backup_tts_pcm_sync guard.
2. XiaoZhi Hub Dialogue.getMessages + reply_progress.put streamed preamble folding into
   single assistant(content, tool_calls) message, ChatDB inode reopen + clear_model, and
   chat_history single-model clear + reconcile_online.
3. XiaoZhi Hub call_names ("Haiku" non-strip, empty-alias Learner guard, record_dialogue=False),
   IndexStreamTTS 11025Hz even-byte frame alignment + backup cache skip, connection.py
   hot-swapped LLM rebind, intentHandler check_direct_exit abort reset, ASR/weather/search
   guards, and admin_handler online config push + deferred old_ws_llm retirement.
4. Voice Client Alarms external alarms.json sync mid-ring: take_due / finish / snooze resolve
   items by id so externally reloaded alarms never cause infinite ring loops or lost snoozes.
5. Tutor delete_mistake live session eviction + immediate orphan snap unlink, prepare_print_sheet
   dict_word support, hintless dictation mistake clue synthesis, and clearGraduatedMistakes UI fix.
6. Home lunar preview non-leap month clamp, Home/Monitor touch & countdown UI fixes, and
   idle-blanker post-sunrise dim / no-ALS brightness transition.
7. Admin cli_set_password colon-in-password (:pw) support, QWeather Ed25519 JWT test_settings
   support, sbin partial QWeather JWT merge & hot-reload search keys, and mac-companion /health.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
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

        web_mod = types.ModuleType("aiohttp.web")
        web_mod.middleware = lambda fn: fn
        web_mod.AppKey = lambda name, _tp=None: name
        web_mod.HTTPException = _HTTPExc
        web_mod.HTTPNotFound = type("HTTPNotFound", (_HTTPExc,), {"status": 404})
        web_mod.Response = _Response
        web_mod.json_response = lambda data=None, status=200, headers=None, **_kw: _Response(
            body=json.dumps(data or {}).encode("utf-8"), status=status, headers=headers, content_type="application/json"
        )
        for attr in ("Application", "StreamResponse", "FileResponse", "WebSocketResponse", "HTTPFound", "HTTPPermanentRedirect"):
            setattr(web_mod, attr, type(attr, (), {"__init__": lambda self, *a, **kw: None}))
        aio_mod = types.ModuleType("aiohttp")
        aio_mod.web = web_mod
        aio_mod.WSMsgType = types.SimpleNamespace(TEXT=1, BINARY=2, CLOSE=8, CLOSED=257, ERROR=258)

        class _ClientTimeout:
            def __init__(self, **kw):
                self.kw = kw

        aio_mod.ClientTimeout = _ClientTimeout
        for attr in ("ClientSession", "ClientError", "ClientPayloadError", "TCPConnector"):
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

        def _mini_yaml_load(stream):
            raw = stream.read() if hasattr(stream, "read") else str(stream)
            root = {}
            stack = [(-1, root)]
            for ln in raw.splitlines():
                s = ln.split("#", 1)[0].rstrip()
                if not s.strip() or ":" not in s:
                    continue
                ind = len(s) - len(s.lstrip(" "))
                while len(stack) > 1 and stack[-1][0] >= ind:
                    stack.pop()
                k, v = [x.strip() for x in s.lstrip().split(":", 1)]
                if not v:
                    sub = {}
                    stack[-1][1][k] = sub
                    stack.append((ind, sub))
                else:
                    if v in ("true", "True"):
                        val = True
                    elif v in ("false", "False"):
                        val = False
                    elif v.isdigit():
                        val = int(v)
                    else:
                        val = v.strip("'\"")
                    stack[-1][1][k] = val
            return root

        yaml_mod.safe_load = _mini_yaml_load
        yaml_mod.load = lambda s, Loader=None: _mini_yaml_load(s)
        yaml_mod.SafeLoader = object
        yaml_mod.YAMLError = ValueError
        sys.modules["yaml"] = yaml_mod

    try:
        import numpy  # noqa: F401
    except ModuleNotFoundError:
        np_mod = types.ModuleType("numpy")
        np_mod.int16 = "int16"
        np_mod.float32 = "float32"
        np_mod.zeros = lambda n, dtype=None: [0] * (n if isinstance(n, int) else n[0])
        np_mod.linspace = lambda a, b, n, endpoint=True, dtype=None: [0.0] * int(n)
        sys.modules["numpy"] = np_mod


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
    "hub_root": _p(
        "device/xiaozhi-hub/main/xiaozhi-server",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server",
    ),
    "mac_failover": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/utils/mac_failover.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/utils/mac_failover.py",
    ),
    "dialogue": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/utils/dialogue.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/utils/dialogue.py",
    ),
    "reply_progress": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/utils/reply_progress.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/utils/reply_progress.py",
    ),
    "chat_history": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/agent/chat_history.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/agent/chat_history.py",
    ),
    "call_names": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/agent/call_names.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/agent/call_names.py",
    ),
    "connection": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/connection.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/connection.py",
    ),
    "admin_handler": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/admin/admin_handler.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/admin/admin_handler.py",
    ),
    "plugin_settings": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/admin/plugin_settings.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/admin/plugin_settings.py",
    ),
    "hello_handle": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/handle/helloHandle.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/handle/helloHandle.py",
    ),
    "intent_handler": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/handle/intentHandler.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/handle/intentHandler.py",
    ),
    "index_tts": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/providers/tts/index_stream.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/providers/tts/index_stream.py",
    ),
    "asr_openai": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/providers/asr/openai.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/providers/asr/openai.py",
    ),
    "asr_doubao": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/providers/asr/doubao_stream.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/providers/asr/doubao_stream.py",
    ),
    "llm_openai": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/providers/llm/openai/openai.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/providers/llm/openai/openai.py",
    ),
    "get_weather": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/plugins_func/functions/get_weather.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/plugins_func/functions/get_weather.py",
    ),
    "web_search": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/plugins_func/functions/web_search.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/plugins_func/functions/web_search.py",
    ),
    "cli_alarms": _p(
        "device/xiaozhi-client/thinksmart_client/alarms.py",
        "/opt/thinksmart/client/1.0.0-self/thinksmart_client/alarms.py",
        "/opt/thinksmart/client/thinksmart_client/alarms.py",
    ),
    "cli_workdays": _p(
        "device/xiaozhi-client/thinksmart_client/workdays.py",
        "/opt/thinksmart/client/1.0.0-self/thinksmart_client/workdays.py",
        "/opt/thinksmart/client/thinksmart_client/workdays.py",
    ),
    "tutor": _p("device/tutor/thinksmart-tutor.py", "/usr/local/bin/thinksmart-tutor.py"),
    "tutor_html": _p("device/tutor/web/index.html", "/usr/local/share/thinksmart-tutor/index.html"),
    "home": _p("device/home/thinksmart-home.py", "/usr/local/bin/thinksmart-home.py"),
    "home_html": _p("device/home/web/index.html", "/usr/local/share/thinksmart-home/index.html"),
    "monitor_html": _p("device/monitor/web/index.html", "/usr/local/share/thinksmart-monitor/index.html"),
    "idle_blanker": _p("device/kiosk/idle-blanker.py", "/usr/local/bin/idle-blanker.py"),
    "admin": _p("device/admin/thinksmart-admin.py", "/usr/local/bin/thinksmart-admin.py"),
    "set_pw_sbin": _p("device/system/sbin/thinksmart-set-admin-password", "/usr/local/sbin/thinksmart-set-admin-password"),
    "set_fo_sbin": _p("device/system/sbin/thinksmart-set-failover-keys", "/usr/local/sbin/thinksmart-set-failover-keys"),
    "set_sk_sbin": _p("device/system/sbin/thinksmart-set-search-keys", "/usr/local/sbin/thinksmart-set-search-keys"),
    "live_tests_sbin": _p("device/system/sbin/thinksmart-run-live-tests", "/usr/local/sbin/thinksmart-run-live-tests"),
    "install_sh": REPO_ROOT / "device" / "install.sh",
    "mac_voice_srv": REPO_ROOT / "mac-companion" / "voice-server" / "server.py",
}


def _load_mod(name: str, path: Path, env_overrides: dict[str, str] | None = None):
    old_env = {}
    if env_overrides:
        for k, v in env_overrides.items():
            old_env[k] = os.environ.get(k)
            os.environ[k] = v
    try:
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
    finally:
        for k, prev in old_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


class _SavedSysModules:
    def __enter__(self):
        self._keys = set(sys.modules.keys())
        self._snapshot = dict(sys.modules)
        self._path = list(sys.path)
        return self

    def __exit__(self, *exc):
        sys.path[:] = self._path
        for k in list(sys.modules.keys()):
            if k not in self._keys:
                sys.modules.pop(k, None)
        for k, v in self._snapshot.items():
            sys.modules[k] = v


def _install_hub_stubs() -> None:
    class _DummyLogger:
        def bind(self, **_kw):
            return self

        def info(self, *a, **kw):
            pass

        def warning(self, *a, **kw):
            pass

        def error(self, *a, **kw):
            pass

        def debug(self, *a, **kw):
            pass

    if "config" not in sys.modules:
        cfg_pkg = types.ModuleType("config")
        cfg_pkg.__path__ = []
        sys.modules["config"] = cfg_pkg
    if "config.logger" not in sys.modules:
        lg_mod = types.ModuleType("config.logger")
        lg_mod.setup_logging = lambda: _DummyLogger()
        sys.modules["config.logger"] = lg_mod
    if "config.config_loader" not in sys.modules:
        cl_mod = types.ModuleType("config.config_loader")
        cl_mod.get_project_dir = lambda: str(PATHS["hub_root"]) + "/"
        sys.modules["config.config_loader"] = cl_mod


class Round7FullStackRegressionTests(unittest.TestCase):
    def test_01_hub_failover_note_ok_recovery_and_routed_llm_isolation(self):
        with tempfile.TemporaryDirectory() as td, _SavedSysModules():
            tp = Path(td)
            cfg_p = tp / ".config.yaml"
            st_p = tp / "failover_status.json"
            cfg_p.write_text(
                "selected_module:\n"
                "  LLM: OpenAILLM\n"
                "failover:\n"
                "  enabled: true\n"
                "  tts:\n"
                "    api_key: db-test-key\n"
                "  llm:\n"
                "    api_key: sk-backup-test\n"
                "    base_url: https://api.deepseek.com\n"
                "    model_name: deepseek-chat\n",
                encoding="utf-8",
            )
            _install_hub_stubs()
            fo = _load_mod("r7_mac_failover", PATHS["mac_failover"], {
                "THINKSMART_FAILOVER_CONFIG": str(cfg_p),
                "THINKSMART_FAILOVER_STATUS": str(st_p),
                "THINKSMART_FAILOVER_PROBE": "0",
            })

            # 1) Simulate probe marking primary down, then real primary request succeeding:
            fo._state["llm"]["probe_down"] = True
            fo._state["llm"]["probe_fail"] = 2
            fo._state["llm"]["fail_until"] = time.monotonic() + 120.0
            fo._set_using("llm", True, "探测连不上")
            fo._write_status()
            self.assertTrue(fo.use_backup("llm"))
            self.assertEqual(json.loads(st_p.read_text("utf-8"))["llm"]["using"], "backup")

            fo.note_ok("llm")
            self.assertFalse(fo._state["llm"]["probe_down"])
            self.assertEqual(fo._state["llm"]["probe_fail"], 0)
            self.assertFalse(fo.use_backup("llm"))
            self.assertEqual(json.loads(st_p.read_text("utf-8"))["llm"]["using"], "mac")

            # 2) Non-speakable backup_tts_pcm_sync returns None with zero network I/O
            self.assertIsNone(fo.backup_tts_pcm_sync("✨🎉？！  ", 24000))

            # 3) Partial .config.yaml + conn.server.config resolves primary URL cleanly,
            #    AND wrap_llm skips routed non-default models sharing the same gateway!
            fake_bak = types.SimpleNamespace(abort=lambda _c: None)
            fo.backup_llm = lambda: fake_bak
            srv_cfg = {
                "selected_module": {"LLM": "OpenAILLM"},
                "LLM": {
                    "OpenAILLM": {"base_url": "http://198.51.100.8:8317/v1", "model_name": "gpt-default"},
                    "RoutedHaiku": {"base_url": "http://198.51.100.8:8317/v1", "model_name": "claude-haiku"},
                },
            }
            llm_def = types.SimpleNamespace(base_url="http://198.51.100.8:8317/v1", model_name="gpt-default")
            conn_default = types.SimpleNamespace(
                server=types.SimpleNamespace(config=srv_cfg),
                config=srv_cfg,
                hub_route={"current": "OpenAILLM"},
            )
            gen_def = iter(["ok"])
            wrapped_def = fo.wrap_llm(conn_default, llm_def, gen_def, lambda _b: iter(["bak"]))
            self.assertIsNot(wrapped_def, gen_def)
            self.assertEqual(list(wrapped_def), ["ok"])

            llm_routed = types.SimpleNamespace(base_url="http://198.51.100.8:8317/v1", model_name="claude-haiku")
            conn_routed = types.SimpleNamespace(
                server=types.SimpleNamespace(config=srv_cfg),
                config=srv_cfg,
                hub_route={"current": "RoutedHaiku"},
            )
            gen_routed = iter(["haiku_ok"])
            wrapped_routed = fo.wrap_llm(conn_routed, llm_routed, gen_routed, lambda _b: iter(["bak"]))
            self.assertIs(wrapped_routed, gen_routed)

    def test_02_hub_dialogue_preamble_fold_and_chat_history_reconcile(self):
        with tempfile.TemporaryDirectory() as td, _SavedSysModules():
            tp = Path(td)
            sys.path.insert(0, str(PATHS["hub_root"]))
            _install_hub_stubs()
            dlg_mod = _load_mod("core.utils.dialogue", PATHS["dialogue"])
            rp_mod = _load_mod("core.utils.reply_progress", PATHS["reply_progress"])

            # 1) Streamed assistant preamble before tool_calls must fold into a single assistant turn
            dlg = dlg_mod.Dialogue()
            u_msg = dlg_mod.Message(role="user", content="帮我查一下今天天气")
            dlg.put(u_msg)
            conn = types.SimpleNamespace(dialogue=dlg)
            rp_mod.note_turn(conn, "sid_r7", u_msg, dialogue=dlg)
            rp_mod.put(conn, "sid_r7", dlg_mod.Message(role="assistant", content="好的，我来查一下。"), reply=True)
            tool_calls = [{"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}]
            rp_mod.put(conn, "sid_r7", dlg_mod.Message(role="assistant", tool_calls=tool_calls), reply=False)
            rp_mod.put(conn, "sid_r7", dlg_mod.Message(role="tool", content='{"temp":"20"}', tool_call_id="call_1"), reply=False)
            msgs = dlg.get_llm_dialogue()
            roles = [m["role"] for m in msgs]
            self.assertEqual(roles, ["user", "assistant", "tool"])
            self.assertEqual(msgs[1]["content"], "好的，我来查一下。")
            self.assertEqual(msgs[1]["tool_calls"], tool_calls)

            # 2) ChatDB inode reopen + clear_model + reconcile_online
            llm_router_stub = types.ModuleType("core.agent.llm_router")
            llm_router_stub.model_label = lambda m: str(m)
            sys.modules["core.agent.llm_router"] = llm_router_stub
            ch_mod = _load_mod("core.agent.chat_history", PATHS["chat_history"])
            db_path = tp / "chat_history.sqlite3"
            ch_mod._db = ch_mod.ChatDB(db_path)
            ch_mod._db_auto = True
            try:
                id_a = ch_mod.db().insert("dev1", "ModelA", "user", "你好A")
                id_b = ch_mod.db().insert("dev1", "ModelB", "user", "你好B")

                # Single-model clear preserves ModelB both in SQLite and in online connections!
                dlg_a = dlg_mod.Dialogue()
                dlg_a.put(dlg_mod.Message(role="system", content="sys"))
                dlg_a.put(dlg_mod.Message(role="user", content="你好A"))
                dlg_a.chat_key = ("dev1", "ModelA")
                dlg_a.chat_ids = {id_a}

                dlg_b = dlg_mod.Dialogue()
                dlg_b.put(dlg_mod.Message(role="system", content="sys"))
                dlg_b.put(dlg_mod.Message(role="user", content="你好B"))
                dlg_b.chat_key = ("dev1", "ModelB")
                dlg_b.chat_ids = {id_b}

                cfg = {"chat_history": {"enabled": True}}
                online_conn = types.SimpleNamespace(
                    device_id="dev1",
                    config=cfg,
                    dialogue=dlg_a,
                    hub_route={"dialogues": {"ModelA": dlg_a, "ModelB": dlg_b}},
                )
                res_clr = ch_mod.clear("dev1", cfg, connections=[online_conn], model="ModelA")
                self.assertEqual(res_clr["deleted"], 1)
                self.assertEqual([m.content for m in dlg_a.dialogue if m.role != "system"], [])
                self.assertEqual([m.content for m in dlg_b.dialogue if m.role != "system"], ["你好B"])
                self.assertEqual([r["content"] for r in ch_mod.db().recent("dev1", "ModelB", 10)], ["你好B"])

                # Simulate Admin restore_backup_archive: unlink -wal/-shm & atomic os.replace -> db() auto-reopens!
                alt_db = tp / "restored.sqlite3"
                restored_store = ch_mod.ChatDB(alt_db)
                restored_store.insert("dev1", "ModelB", "user", "备份恢复后的消息")
                restored_store.close()
                for suf in ("-wal", "-shm"):
                    Path(f"{db_path}{suf}").unlink(missing_ok=True)
                os.replace(alt_db, db_path)

                rows_new = ch_mod.db().recent("dev1", "ModelB", 10)
                self.assertEqual([r["content"] for r in rows_new], ["备份恢复后的消息"])

                # Stale id in memory triggers reconcile_online reload from the newly restored DB!
                dlg_b.chat_ids = {999999}
                ch_mod.reconcile_online(online_conn, dlg_b, "ModelB")
                self.assertEqual([m.content for m in dlg_b.dialogue if m.role != "system"], ["备份恢复后的消息"])
            finally:
                if ch_mod._db is not None:
                    ch_mod._db.close()

    def test_03_hub_call_names_index_tts_and_source_invariants(self):
        with _SavedSysModules():
            sys.path.insert(0, str(PATHS["hub_root"]))
            _install_hub_stubs()
            cn_mod = _load_mod("r7_call_names", PATHS["call_names"])

            # 1) "Haiku" must NOT have "Hai" stripped into "ku", while "嗨小智" strips "嗨"
            self.assertEqual(cn_mod.extract_alias("Haiku"), "haiku")
            self.assertEqual(cn_mod.extract_alias("嗨小智"), "小智")

            # 2) Empty alias in Learner.capture returns (0, count) without consuming a sample slot
            learner = cn_mod.Learner()
            learner.start(session_id="sess_1", count=3, target="Haiku")
            self.assertEqual(learner.capture("sess_1", "嗨！"), (0, 3))
            self.assertEqual(learner.status()["samples"], [])
            self.assertEqual(learner.capture("sess_1", "Haiku"), (1, 3))
            self.assertEqual(learner.status()["samples"][0]["alias"], "haiku")

            # 3) Source-level verification of R7 Hub contracts
            cn_src = PATHS["call_names"].read_text("utf-8")
            self.assertIn("speak_txt(conn, reply, sentence_id=sid)", cn_src)
            self.assertIn("record_dialogue=False", cn_src)
            self.assertIn("last_to_tts_used_backup", cn_src)

            idx_src = PATHS["index_tts"].read_text("utf-8")
            self.assertIn("src_fb = max(2 * ch, int(src_sr * fms // 1000) * ch * 2)", idx_src)
            self.assertIn("_has_speakable_text(", idx_src)
            self.assertIn("def last_to_tts_used_backup(", idx_src)
            src_fb_11k = max(2 * 1, int(11025 * 60 // 1000) * 1 * 2)
            self.assertEqual(src_fb_11k, 1322)
            self.assertEqual(src_fb_11k % 2, 0)

            hh_src = PATHS["hello_handle"].read_text("utf-8")
            self.assertIn('getattr(conn.tts, "voice", "default") or "default"', hh_src)
            self.assertIn("last_to_tts_used_backup", hh_src)

            conn_src = PATHS["connection"].read_text("utf-8")
            self.assertIn("active_llm = self._active_turn_llm = self.llm", conn_src)
            self.assertIn('used_dlg = getattr(self, "_active_turn_dlg", None) or pinned_dlg', conn_src)

            ih_src = PATHS["intent_handler"].read_text("utf-8")
            self.assertIn("conn.client_abort = False", ih_src)

            ah_src = PATHS["admin_handler"].read_text("utf-8")
            self.assertIn('"selected_module"', ah_src)
            self.assertIn("reconcile_online", ah_src)
            self.assertIn("mac_failover.backup_tts_pcm_sync(text, KIOSK_TTS_RATE)", ah_src)

            self.assertIn("if not even_pcm:", PATHS["asr_openai"].read_text("utf-8"))
            self.assertIn('if not getattr(conn, "tts", None):', PATHS["asr_doubao"].read_text("utf-8"))
            self.assertIn("def shutdown(self)", PATHS["llm_openai"].read_text("utf-8"))
            self.assertIn("prob = probs[i] if i < len(probs) else 0", PATHS["get_weather"].read_text("utf-8"))
            self.assertIn("def _default_local_city(conn=None)", PATHS["web_search"].read_text("utf-8"))
            self.assertIn('saved.get("metaso_key")', PATHS["plugin_settings"].read_text("utf-8"))

    def test_04_client_alarms_external_reload_stop_and_snooze(self):
        with tempfile.TemporaryDirectory() as td, _SavedSysModules():
            tp = Path(td)
            cli_pkg_dir = PATHS["cli_alarms"].parent
            pkg_stub = types.ModuleType("thinksmart_client")
            pkg_stub.__path__ = [str(cli_pkg_dir)]
            sys.modules["thinksmart_client"] = pkg_stub
            sys.modules["thinksmart_client.opus"] = types.ModuleType("thinksmart_client.opus")
            audio_stub = types.ModuleType("thinksmart_client.audio")
            audio_stub.OUT_RATE = 48000
            sys.modules["thinksmart_client.audio"] = audio_stub
            _load_mod("thinksmart_client.workdays", PATHS["cli_workdays"])
            alarms_mod = _load_mod("thinksmart_client.alarms", PATHS["cli_alarms"])

            al_dir = tp / "alarms"
            t0 = dt.datetime(2026, 12, 1, 7, 29, 0).timestamp()
            store = alarms_mod.Alarms(al_dir, clock=lambda: t0)
            created = store.create("alarm", label="起床", repeat=None, time="07:30")
            aid = created["id"]

            t_ring = t0 + 65.0  # 07:30:05
            due, _notes = store.take_due(t_ring)
            self.assertEqual([x["id"] for x in due], [aid])
            detached_item = due[0]

            # Simulate Admin / Home modifying alarms.json externally while alarm is ringing!
            p = al_dir / "alarms.json"
            ext_data = json.loads(p.read_text("utf-8"))
            ext_data["items"][0]["label"] = "起床-外部同步"
            p.write_text(json.dumps(ext_data, ensure_ascii=False), encoding="utf-8")
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

            # Reloading creates brand-new dict instances in store.items
            store.refresh()
            self.assertIsNot(store.items[0], detached_item)
            # While ringing, take_due with detached ringing list must NOT double-trigger same id!
            self.assertEqual(store.take_due(t_ring + 2.0, ringing=[detached_item])[0], [])

            # Match Client.snooze_alarm(): stop_alarm -> finish(detached) -> snooze(minutes, ringing=detached)
            store.finish([detached_item], started=t_ring, answered=True, now=t_ring + 10.0)
            snoozed = store.snooze(5, now=t_ring + 10.0, ringing=[detached_item])
            self.assertEqual([x["id"] for x in snoozed], [aid])
            self.assertIsNone(store.items[0]["at"])
            self.assertIsNotNone(store.items[0]["snooze"])
            self.assertEqual(store.take_due(t_ring + 30.0)[0], [])

            # Snoozed alarm fires 5 min later; external touch again before user taps stop!
            t_snooze_fire = t_ring + 10.0 + 305.0
            due2, _ = store.take_due(t_snooze_fire)
            self.assertEqual([x["id"] for x in due2], [aid])
            ext_data2 = json.loads(p.read_text("utf-8"))
            ext_data2["items"][0]["label"] = "起床-二次外部同步"
            p.write_text(json.dumps(ext_data2, ensure_ascii=False), encoding="utf-8")
            st2 = p.stat()
            os.utime(p, ns=(st2.st_atime_ns, st2.st_mtime_ns + 5_000_000))

            store.finish([due2[0]], started=t_snooze_fire, answered=True, now=t_snooze_fire + 5.0)
            self.assertIsNone(store.items[0]["at"])
            self.assertIsNone(store.items[0]["snooze"])
            self.assertEqual(store.take_due(t_snooze_fire + 10.0)[0], [])

    def test_05_tutor_mistake_eviction_dict_word_and_frontend_clear_graduated(self):
        with tempfile.TemporaryDirectory() as td, _SavedSysModules():
            tp = Path(td)
            tut = _load_mod("r7_tutor", PATHS["tutor"], {
                "TUTOR_STATE": str(tp / "state"),
                "TUTOR_STUDY_CONFIG": str(tp / "study-cfg.json"),
                "TUTOR_STUDY_SECRET": str(tp / "study-secret"),
                "TUTOR_OPEN_SIGNAL": str(tp / "tutor-open.json"),
                "TUTOR_DISPLAY_SOCK": str(tp / "display.sock"),
                "TUTOR_IIO_DIR": str(tp / "iio"),
            })
            with mock.patch.object(tut.UVCCameraManager, "discover", return_value={"connected": False}):
                eng = tut.TutorEngine()

            # 1) Hintless dictation items enrolled into mistake book synthesize structural clues
            dm = eng.dictation
            dm.items = [
                {"word": "umbrella", "lang": "en", "hint": "", "grade_status": "wrong", "written": "umbrela"},
            ]
            res_en = dm.enroll_mistakes()
            self.assertEqual(res_en["enrolled_count"], 1)
            m_item = eng.mistakes[0]
            self.assertIn("u______a", m_item["question"])

            # 2) prepare_print_sheet extracts dict_word via _extract_check_key for dictation mistakes!
            mid = m_item["id"]
            ps = asyncio.run(eng.prepare_print_sheet(ids=[mid], sheet_mode="original"))
            self.assertEqual(ps["items"][0]["ans_check"], "umbrella")

            # 3) Deleting a mistake evicts live m:<id> session AND unlinks its snap immediately
            snap_name = "m_snap_r7.jpg"
            tut.SNAP_DIR.mkdir(parents=True, exist_ok=True)
            (tut.SNAP_DIR / snap_name).write_bytes(b"fake-jpeg")
            m_item["image_url"] = f"/api/tutor/snap/{snap_name}"
            sess = {"id": f"m:{mid}", "image_url": f"/api/tutor/snap/{snap_name}"}
            eng.sessions[sess["id"]] = sess
            eng.active_session_id = sess["id"]
            del_res = eng.delete_mistake(mid=mid)
            self.assertTrue(del_res["ok"])
            self.assertNotIn(f"m:{mid}", eng.sessions)
            self.assertTrue(sess.get("_deleted"))
            self.assertEqual(eng.active_session_id, "")
            self.assertFalse((tut.SNAP_DIR / snap_name).exists())

            # Bare __new__(TutorEngine) instances without .sessions / .active_session_id must not crash
            bare_eng = tut.TutorEngine.__new__(tut.TutorEngine)
            bare_eng.mistakes = [{"id": "mk_bare", "question": "q"}]
            bare_eng._mistakes_loaded_path = eng._mistakes_loaded_path
            bare_eng._mistakes_sig = None
            bare_res = bare_eng.delete_mistake(mid="mk_bare")
            self.assertTrue(bare_res["ok"])

            tutor_html = PATHS["tutor_html"].read_text("utf-8")
            i_cg = tutor_html.index("window.clearGraduatedMistakes")
            cg_block = tutor_html[i_cg:i_cg + 700]
            self.assertNotIn("'m:' + mid", cg_block)
            self.assertIn("!mistakeList.some(m => ('m:' + m.id) === String(session.id))", cg_block)

    def test_06_home_lunar_preview_idle_blanker_and_ui_contracts(self):
        with tempfile.TemporaryDirectory() as td, _SavedSysModules():
            tp = Path(td)
            home_mod = _load_mod("r7_home", PATHS["home"], {
                "STATE_DIRECTORY": str(tp / "home-state"),
                "HOME_IIO_DIR": str(tp / "iio"),
                "HOME_QW_JWT_DIR": str(tp / "qw-cfg"),
                "STUDY_STATE_DIR": str(tp / "study-state"),
            })
            try:
                if home_mod.LunarYear is None:
                    # Lightweight stub for Mac Python without lunar_python; real lunar_python runs on device
                    class _StubSolar:
                        def getYear(self):
                            return 2025

                        def getMonth(self):
                            return 5

                        def getDay(self):
                            return 7

                        def toYmd(self):
                            return "2025-05-07"

                    class _StubLunar:
                        @staticmethod
                        def fromYmd(y, m, d):
                            if m < 0:
                                raise ValueError("non-leap month passed as negative!")
                            return types.SimpleNamespace(
                                getSolar=lambda: _StubSolar(),
                                getYearInGanZhi=lambda: "乙巳",
                                getMonthInChinese=lambda: "四",
                                getDayInChinese=lambda: "初十",
                            )

                    class _StubLunarMonth:
                        @staticmethod
                        def fromYm(y, m):
                            if m < 0:
                                raise ValueError("2025 month 4 has no leap month!")
                            return types.SimpleNamespace(getDayCount=lambda: 29)

                    home_mod.Solar = _StubSolar
                    home_mod.LunarYear = types.SimpleNamespace(
                        fromYear=lambda _y: types.SimpleNamespace(getLeapMonth=lambda: 6)
                    )
                    home_mod.LunarMonth = _StubLunarMonth
                    home_mod.Lunar = _StubLunar
                    home_mod._next_lunar_occ = lambda today, m, eff_d, eff_leap: (
                        (_ for _ in ()).throw(ValueError("eff_leap not clamped!"))
                        if eff_leap
                        else (dt.date(2026, 5, 26), 2026)
                    )

                # 2025 lunar month 4 is NOT a leap month (leap month in 2025 is 6).
                # Passing is_leap=True in preview must clamp eff_leap=False instead of raising out-of-range!
                prev = home_mod.convert_calendar_preview("lunar", 2025, 4, 10, True)
                self.assertTrue(prev.get("ok"), prev)
                self.assertFalse(prev.get("is_leap"))
            finally:
                if hasattr(home_mod, "_IO_POOL"):
                    home_mod._IO_POOL.shutdown(wait=False)

            home_html = PATHS["home_html"].read_text("utf-8")
            self.assertIn("const wantYearlyFlag = (isYearlyRule && !useStartYear) ? 1 : 0;", home_html)

            mon_html = PATHS["monitor_html"].read_text("utf-8")
            self.assertIn("(evs.length?`历史 ${evs.length} 条 ▾`:`全部 ${liveOffPills.length} 条 ▾`)", mon_html)
            self.assertIn("evBox.innerHTML=evHtml;\n    requestAnimationFrame(fitFleetEvents);", mon_html)

            ib_src = PATHS["idle_blanker"].read_text("utf-8")
            self.assertIn("if (manual is not None or dim) and cur is not None", ib_src)

    def test_07_admin_password_colon_qweather_jwt_test_and_sbin_companion(self):
        with tempfile.TemporaryDirectory() as td, _SavedSysModules():
            tp = Path(td)
            adm_state = tp / "adm-state"
            qw_dir = tp / "qw-cfg"
            qw_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            adm = _load_mod("r7_admin", PATHS["admin"], {
                "ADMIN_STATE": str(adm_state),
                "ADMIN_STATE_DIR": str(adm_state),
                "ADMIN_HOME_STATE": str(tp / "home-state"),
                "ADMIN_STUDY_STATE": str(tp / "study-state"),
                "ADMIN_TUTOR_STATE": str(tp / "tutor-state"),
                "ADMIN_MONITOR_STATE": str(tp / "mon-state"),
                "ADMIN_QQ_CFG_DIR": str(tp / "qq-cfg"),
                "ADMIN_QW_CFG_DIR": str(qw_dir),
                "ADMIN_CLIENT_CFG": str(tp / "client-cfg" / "config.json"),
                "ADMIN_CLIENT_ALARMS": str(tp / "client-cfg" / "alarms.json"),
                "ADMIN_UPDATE_STATE": str(tp / "update-state"),
                "ADMIN_RESTORE_BACKUP_DIR": str(tp / "backups"),
            })

            # 1) cli_set_password(":my:colon:pass") keeps existing username ("admin") and hashes full password
            scrypt_ctx = (
                contextlib_null()
                if hasattr(hashlib, "scrypt")
                else mock.patch.object(
                    adm.hashlib,
                    "scrypt",
                    create=True,
                    side_effect=lambda pw, salt, n, r, p, maxmem=0, dklen=32: hashlib.pbkdf2_hmac("sha256", pw, salt, 1000, dklen),
                )
            )
            with scrypt_ctx:
                with mock.patch.object(sys, "stdin", io.StringIO(":my:colon:pass\n")), \
                     mock.patch("sys.stdout", new_callable=io.StringIO):
                    rc = adm.cli_set_password()
                self.assertEqual(rc, 0)
                auth = adm.Auth(adm.STATE_DIR)
                self.assertEqual(auth.username(), "admin")
                rec = auth.record()
                self.assertTrue(adm.verify_password("my:colon:pass", rec))
                self.assertFalse(adm.verify_password("colon:pass", rec))

            # 2) _mint_admin_qweather_jwt + QWeather JWT-only test_settings
            priv = qw_dir / "ed25519-private.pem"
            gen_r = subprocess.run(
                ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(priv)],
                capture_output=True, timeout=10, check=False,
            )
            need_sign_mock = gen_r.returncode != 0
            if need_sign_mock:
                priv.write_text(
                    "-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIA==\n-----END PRIVATE KEY-----\n",
                    encoding="utf-8",
                )
            os.chmod(priv, 0o600)
            (qw_dir / "jwt.json").write_text(
                json.dumps({"kid": "KID12345", "sub": "SUB12345", "iss": "ISS12345"}),
                encoding="utf-8",
            )
            os.chmod(qw_dir / "jwt.json", 0o600)

            sign_ctx = (
                mock.patch.object(
                    adm.subprocess,
                    "run",
                    return_value=types.SimpleNamespace(returncode=0, stdout=b"S" * 64),
                )
                if need_sign_mock
                else contextlib_null()
            )
            with sign_ctx:
                tok = adm._mint_admin_qweather_jwt()
                parts = tok.split(".")
                self.assertEqual(len(parts), 3)
                hdr_obj = json.loads(base64.urlsafe_b64decode(parts[0] + "===").decode("utf-8"))
                self.assertEqual(hdr_obj, {"alg": "EdDSA", "kid": "KID12345"})

                hub_dir = tp / "hub"
                (hub_dir / "data").mkdir(parents=True, exist_ok=True)
                (hub_dir / "config.yaml").write_text(
                    "plugins:\n  get_weather:\n    api_host: devapi.qweather.com\n    default_location: 北京\n",
                    encoding="utf-8",
                )
                adm.HUB_DIR = hub_dir

                seen_headers = []

                class _FakeResp:
                    def __init__(self, payload: dict):
                        self.status = 200
                        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

                        class _Content:
                            def __init__(self, raw: bytes):
                                self._raw = raw
                                self._io = io.BytesIO(raw)

                            async def read(self, n: int = -1):
                                return self._io.read(n)

                            async def iter_chunked(self, _n: int = 8192):
                                yield self._raw

                        self.content = _Content(self._raw)

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *exc):
                        return False

                class _FakeSess:
                    def get(self, url, params=None, headers=None, **_kw):
                        seen_headers.append(dict(headers or {}))
                        if "/geo/v2/city/lookup" in url:
                            return _FakeResp({"code": "200", "location": [{"id": "101010100", "name": "北京", "lat": "39.90", "lon": "116.40"}]})
                        if "/weather/v1/current/39.90/116.40" in url:
                            return _FakeResp({"temperature": {"value": 9.1}, "humidity": 0.52, "condition": {"text": "多云"}})
                        raise AssertionError("unexpected weather route")

                async def _noop_verify(_u, _lbl):
                    return None

                async def _run_qw_test():
                    admin_inst = adm.Admin()
                    admin_inst.sess = _FakeSess()
                    req = types.SimpleNamespace(
                        _json_body={"kind": "qweather"},
                        read=lambda: asyncio.sleep(0, result=b'{"kind":"qweather"}'),
                        headers={"Content-Length": "19"},
                    )
                    async def _fake_jb(_r, *_a, **_k):
                        return {"kind": "qweather"}

                    with mock.patch.object(adm, "_verify_outbound_url", new=_noop_verify), \
                         mock.patch.object(adm, "json_body", new=_fake_jb):
                        return await admin_inst.test_settings(req)

                resp = asyncio.run(_run_qw_test())
                body = json.loads(resp.body.decode("utf-8"))
                self.assertTrue(body.get("ok"), body)
                self.assertEqual(len(seen_headers), 2)
                self.assertTrue(seen_headers[0].get("Authorization", "").startswith("Bearer "))

                self.assertIn("多云 9°C · 湿度 52%", body["message"])

        # 3) sbin & repo-only script checks
        self.assertIn("prev_jwt = json.load(ef)", PATHS["set_fo_sbin"].read_text("utf-8"))
        self.assertIn("/kiosk/internal/reload", PATHS["set_sk_sbin"].read_text("utf-8"))
        self.assertIn('export QQMUSIC_CFG_DIR="$WORK/qqcfg"', PATHS["live_tests_sbin"].read_text("utf-8"))
        if ON_REPO:
            self.assertIn('root / "system/sbin/thinksmart-update"', PATHS["install_sh"].read_text("utf-8"))
            self.assertIn(
                '"translation_asr_model": None if (ASR_DISABLED or _translation_asr_model is None) else TRANSLATION_ASR_MODEL_DIR.name',
                PATHS["mac_voice_srv"].read_text("utf-8"),
            )


class contextlib_null:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


if __name__ == "__main__":
    unittest.main()
