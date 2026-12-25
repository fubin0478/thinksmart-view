#!/opt/thinksmart-addons/venv/bin/python
"""Round 6 full-stack regression tests (2026-11-30 Antigravity).

Hermetic, zero-audio, zero-display-wake, zero-live-state-mutation suite covering:
1. XiaoZhi Hub mac_failover barge-in generator cleanup, reverse fallback to primary when
   backup LLM fails before first token, abort_llm stream close, symlink-safe status write,
   /kiosk/asr (recognize_pcm) & /kiosk/tts (admin_handler) failover wiring, and IndexStreamTTS
   odd-byte PCM carry + single SentenceType.LAST + non-200 HTTP failover.
2. Home QWeather Ed25519 JWT pre-NTP skip, monotonic bad_until + NTP jump recovery, JWT-only
   mode, symlinked private key rejection, Admin full-vs-sanitized QWeather keypair backup &
   preserve_secrets failover retention, and thinksmart-set-failover-keys YAML comment safety.
3. Mac Companion public_gateway double-encoded (%252e%252e) traversal block + non-ASCII token
   UTF-8 compare_digest 404 safety, voice-server auto-language English speech_text expansion +
   study-vision pause during TTS wake, and vision_bridge HTTP 5xx fallback.
4. Voice Client Alarms OSError/schema hardening + external mtime sync + symlink guard, workdays
   'work' list support, WPA2 UTF-8 byte-length / 64-hex PSK validation, Study non-audio static
   poisoning guard, Tutor cold-start _collect_live_snap_names lazy load, system daemon guards,
   and Home/Monitor/Overlay/QQMusic/Tutor/Intercom frontend fixes.
"""
from __future__ import annotations

import asyncio
import collections
import importlib.util
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")


def _ensure_optional_web_stubs() -> None:
    try:
        import aiohttp  # noqa: F401
        return
    except ModuleNotFoundError:
        pass

    class _HTTPExc(Exception):
        status = 500

        def __init__(self, *args, **kwargs):
            super().__init__(*args)
            self.headers = kwargs.get("headers") or {}
            self.text = kwargs.get("text", "")

    class _HTTPNotFound(_HTTPExc):
        status = 404

    class _Response:
        def __init__(self, body=b"", status=200, headers=None, content_type=None, text=None, **kw):
            self.body = body if text is None else text.encode("utf-8")
            self.status = status
            self.headers = dict(headers or {})
            self.content_type = content_type

    web_mod = types.ModuleType("aiohttp.web")
    web_mod.middleware = lambda fn: fn
    web_mod.AppKey = lambda name, _tp=None: name
    web_mod.HTTPException = _HTTPExc
    web_mod.HTTPNotFound = _HTTPNotFound
    web_mod.Response = _Response
    web_mod.json_response = lambda data=None, status=200, headers=None, **kw: _Response(
        body=json.dumps(data or {}).encode("utf-8"), status=status, headers=headers, content_type="application/json"
    )
    for attr in ("Application", "StreamResponse", "FileResponse", "WebSocketResponse", "HTTPFound", "HTTPPermanentRedirect"):
        setattr(web_mod, attr, type(attr, (), {"__init__": lambda self, *a, **kw: None}))
    aio_mod = types.ModuleType("aiohttp")
    aio_mod.web = web_mod
    aio_mod.WSMsgType = types.SimpleNamespace(TEXT=1, BINARY=2, CLOSE=8, CLOSED=257, ERROR=258)
    for attr in ("ClientSession", "ClientTimeout", "ClientError", "ClientPayloadError", "TCPConnector"):
        setattr(aio_mod, attr, type(attr, (Exception if "Error" in attr else object,), {"__init__": lambda self, *a, **kw: None}))
    sys.modules["aiohttp"] = aio_mod
    sys.modules["aiohttp.web"] = web_mod
    yarl_mod = types.ModuleType("yarl")
    yarl_mod.URL = str
    sys.modules.setdefault("yarl", yarl_mod)


def _ensure_optional_extra_stubs() -> None:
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

        def _mini_yaml_dump(obj, **_kw):
            def _emit(d, ind):
                out = []
                for k, v in d.items():
                    pad = " " * ind
                    if isinstance(v, dict):
                        out.append(f"{pad}{k}:")
                        out.extend(_emit(v, ind + 2))
                    elif isinstance(v, bool):
                        out.append(f"{pad}{k}: {'true' if v else 'false'}")
                    else:
                        out.append(f"{pad}{k}: {v}")
                return out

            return "\n".join(_emit(obj, 0)) + "\n"

        yaml_mod.safe_load = _mini_yaml_load
        yaml_mod.load = lambda s, Loader=None: _mini_yaml_load(s)
        yaml_mod.safe_dump = _mini_yaml_dump
        yaml_mod.dump = lambda obj, stream=None, **kw: _mini_yaml_dump(obj, **kw)
        yaml_mod.SafeLoader = object
        yaml_mod.SafeDumper = object
        yaml_mod.YAMLError = ValueError
        sys.modules["yaml"] = yaml_mod

    try:
        import num2words  # noqa: F401
    except ModuleNotFoundError:
        n2w_mod = types.ModuleType("num2words")
        _SMALL = {0: "zero", 5: "five", 12: "twelve", 50: "fifty"}
        n2w_mod.num2words = lambda n, **_kw: _SMALL.get(int(float(n)), f"num-{n}")
        sys.modules["num2words"] = n2w_mod

    try:
        import numpy  # noqa: F401
    except ModuleNotFoundError:
        np_mod = types.ModuleType("numpy")
        np_mod.int16 = "int16"
        np_mod.float32 = "float32"
        np_mod.zeros = lambda n, dtype=None: [0] * (n if isinstance(n, int) else n[0])
        np_mod.linspace = lambda a, b, n, endpoint=True, dtype=None: [0.0] * int(n)
        sys.modules["numpy"] = np_mod


_ensure_optional_web_stubs()
_ensure_optional_extra_stubs()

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
    "mac_failover": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/utils/mac_failover.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/utils/mac_failover.py",
    ),
    "hub_llm_openai": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/providers/llm/openai/openai.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/providers/llm/openai/openai.py",
    ),
    "hub_abort": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/handle/abortHandle.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/handle/abortHandle.py",
    ),
    "hub_asr_openai": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/providers/asr/openai.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/providers/asr/openai.py",
    ),
    "hub_tts_index": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/providers/tts/index_stream.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/providers/tts/index_stream.py",
    ),
    "hub_admin_handler": _p(
        "device/xiaozhi-hub/main/xiaozhi-server/core/admin/admin_handler.py",
        "/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/admin/admin_handler.py",
    ),
    "home": _p("device/home/thinksmart-home.py", "/usr/local/bin/thinksmart-home.py"),
    "home_html": _p("device/home/web/index.html", "/usr/local/share/thinksmart-home/index.html"),
    "admin": _p("device/admin/thinksmart-admin.py", "/usr/local/bin/thinksmart-admin.py"),
    "admin_unit": _p("device/configs/systemd-system/thinksmart-admin.service", "/etc/systemd/system/thinksmart-admin.service"),
    "set_keys": _p("device/system/sbin/thinksmart-set-failover-keys", "/usr/local/sbin/thinksmart-set-failover-keys"),
    "backup_sbin": _p("device/system/sbin/thinksmart-backup", "/usr/local/sbin/thinksmart-backup"),
    "review_sbin": _p("device/system/sbin/thinksmart-review", "/usr/local/sbin/thinksmart-review"),
    "study": _p("device/study/thinksmart-study.py", "/usr/local/bin/thinksmart-study.py"),
    "tutor": _p("device/tutor/thinksmart-tutor.py", "/usr/local/bin/thinksmart-tutor.py"),
    "tutor_html": _p("device/tutor/web/index.html", "/usr/local/share/thinksmart-tutor/index.html"),
    "intercom": _p("device/intercom/thinksmart-intercom.py", "/usr/local/bin/thinksmart-intercom.py"),
    "qq_py": _p("device/qqmusic/thinksmart-qqmusic.py", "/usr/local/bin/thinksmart-qqmusic.py"),
    "qq_html": _p("device/qqmusic/web/index.html", "/usr/local/share/thinksmart-qqmusic/index.html"),
    "monitor_html": _p("device/monitor/web/index.html", "/usr/local/share/thinksmart-monitor/index.html"),
    "overlay_js": _p("device/monitor/web/home_overlay.js", "/usr/local/share/thinksmart-monitor/home_overlay.js"),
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
    "cli_net_ctl": _p(
        "device/xiaozhi-client/thinksmart_client/net_ctl.py",
        "/opt/thinksmart/client/1.0.0-self/thinksmart_client/net_ctl.py",
        "/opt/thinksmart/client/thinksmart_client/net_ctl.py",
    ),
    "cli_app": _p(
        "device/xiaozhi-client/thinksmart_client/app.py",
        "/opt/thinksmart/client/1.0.0-self/thinksmart_client/app.py",
        "/opt/thinksmart/client/thinksmart_client/app.py",
    ),
    "cli_v2_html": _p(
        "device/xiaozhi-client/web/v2/index.html",
        "/opt/thinksmart/client/1.0.0-self/web/v2/index.html",
        "/opt/thinksmart/client/web/v2/index.html",
    ),
    "cli_v2_app": _p(
        "device/xiaozhi-client/web/v2/app.js",
        "/opt/thinksmart/client/1.0.0-self/web/v2/app.js",
        "/opt/thinksmart/client/web/v2/app.js",
    ),
    "cli_v2_settings": _p(
        "device/xiaozhi-client/web/v2/settings.js",
        "/opt/thinksmart/client/1.0.0-self/web/v2/settings.js",
        "/opt/thinksmart/client/web/v2/settings.js",
    ),
    "vcnl": _p("device/system/bin/vcnl4200-proximity-daemon.py", "/usr/local/bin/vcnl4200-proximity-daemon.py"),
    "wake": _p("device/system/bin/screen-wake-daemon.py", "/usr/local/bin/screen-wake-daemon.py"),
    "diag_wake": _p("device/kiosk/diagnose-wake.sh", "/usr/local/bin/diagnose-wake.sh"),
    "mac_gw": REPO_ROOT / "mac-companion/voice-server/public_gateway.py",
    "mac_speech": REPO_ROOT / "mac-companion/voice-server/speech_text.py",
    "mac_srv": REPO_ROOT / "mac-companion/voice-server/server.py",
    "mac_vis": REPO_ROOT / "mac-companion/study-vision/vision_bridge.py",
    "mac_install": REPO_ROOT / "mac-companion/install-mac.sh",
    "mac_manage": REPO_ROOT / "mac-companion/voice-server/manage.sh",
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


class Round6FullCheckTests(unittest.TestCase):
    def test_1_hub_failover_barge_in_kiosk_and_tts_stream(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            cfg_p = tdp / ".config.yaml"
            status_p = tdp / "failover-status.json"
            cfg_p.write_text(
                "selected_module:\n"
                "  LLM: LocalLLM\n"
                "LLM:\n"
                "  LocalLLM:\n"
                "    base_url: http://100.64.0.1:18080/v1\n"
                "failover:\n"
                "  cooldown_seconds: 120\n"
                "  llm:\n"
                "    enabled: true\n"
                "    base_url: https://api.deepseek.com\n"
                "    api_key: test-ds-key-999\n"
                "    model_name: deepseek-chat\n",
                encoding="utf-8",
            )
            log_stub = types.ModuleType("config.logger")
            log_stub.setup_logging = lambda: types.SimpleNamespace(
                bind=lambda **_kw: types.SimpleNamespace(
                    info=lambda *a, **k: None,
                    warning=lambda *a, **k: None,
                    error=lambda *a, **k: None,
                )
            )
            old_cfg_pkg = sys.modules.get("config")
            old_cfg_log = sys.modules.get("config.logger")
            cfg_pkg = types.ModuleType("config")
            cfg_pkg.__path__ = []
            sys.modules["config"] = cfg_pkg
            sys.modules["config.logger"] = log_stub
            try:
                mf = _load_mod(
                    "ts_mf_r6",
                    PATHS["mac_failover"],
                    {
                        "THINKSMART_FAILOVER_CONFIG": str(cfg_p),
                        "THINKSMART_FAILOVER_STATUS": str(status_p),
                    },
                )
                mf.register_primary("llm", "http://100.64.0.1:18080/v1")

                # 1a. Consumer breaks early (barge-in) -> primary generator MUST be closed immediately
                closed_flags = {"g1": False, "g2": False}

                def _gen1():
                    try:
                        yield "第一句"
                        yield "第二句"
                    finally:
                        closed_flags["g1"] = True

                primary_llm = types.SimpleNamespace(base_url="http://100.64.0.1:18080/v1")
                conn = types.SimpleNamespace(
                    llm=primary_llm,
                    config={},
                )
                aborted = []
                fake_bak = types.SimpleNamespace(abort=lambda c: aborted.append(c))
                mf.backup_llm = lambda: fake_bak
                mf._llm_cache["inst"] = fake_bak

                wrapped = mf.wrap_llm(conn, primary_llm, _gen1(), lambda _llm: iter(()))
                self.assertEqual(next(wrapped), "第一句")
                wrapped.close()
                self.assertTrue(closed_flags["g1"])

                # 1b. Backup active, backup fails before 1st token -> reverse-fallback to primary & clear failed_at!
                mf.mark_failed("llm", "primary timeout")
                self.assertTrue(mf.use_backup("llm"))

                def _gen2():
                    try:
                        yield "主线路已恢复"
                    finally:
                        closed_flags["g2"] = True

                def _broken_backup(_llm):
                    raise ConnectionError("backup unreachable")
                    yield  # pragma: no cover

                out_tokens = list(mf.wrap_llm(conn, primary_llm, _gen2(), _broken_backup))
                self.assertEqual(out_tokens, ["主线路已恢复"])
                self.assertTrue(closed_flags["g2"])
                self.assertFalse(mf.use_backup("llm"))

                # 1c. Changing primary URL clears stale failed_at cooldown
                mf.mark_failed("llm", "transient error")
                self.assertTrue(mf.use_backup("llm"))
                mf.register_primary("llm", "https://api.openai.com/v1")
                self.assertFalse(mf.use_backup("llm"))

                # 1d. abort_llm delegates abort(conn) to cached backup instance safely
                mf.abort_llm(conn)
                self.assertEqual(aborted, [conn])

                # 1e. Symlink at STATUS_FILE is never overwritten
                victim = tdp / "victim.json"
                victim.write_text("KEEP", encoding="utf-8")
                status_p.unlink(missing_ok=True)
                status_p.symlink_to(victim)
                mf._write_status()
                self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP")
            finally:
                if old_cfg_pkg is None:
                    sys.modules.pop("config", None)
                else:
                    sys.modules["config"] = old_cfg_pkg
                if old_cfg_log is None:
                    sys.modules.pop("config.logger", None)
                else:
                    sys.modules["config.logger"] = old_cfg_log

        # Verify source contracts across Hub providers
        abort_src = PATHS["hub_abort"].read_text(encoding="utf-8")
        self.assertIn("mac_failover.abort_llm(conn)", abort_src)
        llm_src = PATHS["hub_llm_openai"].read_text(encoding="utf-8")
        self.assertIn("httpx.Timeout(300, connect=5.0)", llm_src)
        self.assertIn('trust_env=bool(config.get("use_proxy", True))', llm_src)
        asr_src = PATHS["hub_asr_openai"].read_text(encoding="utf-8")
        self.assertIn("mac_failover.backup_asr(artifacts.pcm_bytes)", asr_src)
        self.assertIn("tried_backup", asr_src)
        self.assertIn("mac_failover.backup_asr_sync(even_pcm)", asr_src)
        tts_src = PATHS["hub_tts_index"].read_text(encoding="utf-8")
        # 备用没念出来时不收尾，还要再试 Mac（r141 起 _speak_backup 自己从不收尾，由调用的地方做）
        self.assertNotIn("_process_before_stop_play_files", tts_src.split("async def _speak_backup(")[1].split("async def ")[0])
        self.assertIn("odd_rem", tts_src)
        self.assertIn('mac_failover.mark_failed("tts", f"HTTP_{response.status_code}")', tts_src)
        adm_h_src = PATHS["hub_admin_handler"].read_text(encoding="utf-8")
        self.assertIn("mac_failover.backup_tts_pcm_sync(text, KIOSK_TTS_RATE)", adm_h_src)

    def test_2_qweather_jwt_admin_backup_and_set_failover_keys(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            qw_dir = tdp / "qw"
            qw_dir.mkdir(parents=True)
            priv_pem = qw_dir / "ed25519-private.pem"
            priv_pem.write_text("-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIA==\n-----END PRIVATE KEY-----\n", encoding="utf-8")
            os.chmod(priv_pem, 0o600)
            (qw_dir / "jwt.json").write_text(
                json.dumps({"sub": "PRJ12345", "kid": "KID67890", "iss": "ISS12345"}),
                encoding="utf-8",
            )

            home = _load_mod(
                "ts_home_r6",
                PATHS["home"],
                {
                    "STATE_DIRECTORY": str(tdp / "home_state"),
                    "HOME_IIO_DIR": str(tdp / "iio"),
                    "HOME_QW_JWT_DIR": str(qw_dir),
                    "STUDY_STATE_DIR": str(tdp / "study_state"),
                },
            )
            try:
                # 2a. Pre-NTP clock (< 1700000000) skips JWT minting without poisoning bad_until_mono
                with mock.patch.object(home.time, "time", return_value=100_000.0):
                    hdrs_pre, used_pre = home.qweather_headers("key12345678")
                self.assertEqual(hdrs_pre, {"X-QW-Api-Key": "key12345678"})
                self.assertFalse(used_pre)
                self.assertEqual(home._QW_JWT["bad_until_mono"], 0.0)

                # 2b. JWT-only mode (empty API key) mints Bearer header; NTP jump clears bad_until_mono
                fake_proc = types.SimpleNamespace(returncode=0, stdout=b"S" * 64)
                with mock.patch.object(home.subprocess, "run", return_value=fake_proc):
                    with mock.patch.object(home.time, "time", return_value=1_764_500_000.0), mock.patch.object(
                        home.time, "monotonic", return_value=1000.0
                    ):
                        hdrs_jwt, used_jwt = home.qweather_headers("")
                        self.assertIn("Authorization", hdrs_jwt)
                        self.assertTrue(hdrs_jwt["Authorization"].startswith("Bearer "))
                        self.assertTrue(used_jwt)
                        home.qweather_jwt_rejected()
                        self.assertEqual(home.qweather_headers(""), ({}, False))

                    # Simulate NTP stepping wall clock forward by +3600s while monotonic only advanced +1s
                    with mock.patch.object(home.time, "time", return_value=1_764_503_601.0), mock.patch.object(
                        home.time, "monotonic", return_value=1001.0
                    ):
                        hdrs_after_ntp, used_after_ntp = home.qweather_headers("")
                        self.assertIn("Authorization", hdrs_after_ntp)
                        self.assertTrue(used_after_ntp)

                # 2c. Symlinked private key is rejected
                bak_pem = qw_dir / "real-key.pem"
                priv_pem.rename(bak_pem)
                priv_pem.symlink_to(bak_pem)
                self.assertIsNone(home._qw_jwt_cfg())
            finally:
                if hasattr(home, "_IO_POOL"):
                    home._IO_POOL.shutdown(wait=False)

            # 2d. Admin backup/restore: full includes QWeather keypair, sanitized omits both & preserves failover
            adm_env = {
                "ADMIN_STATE_DIR": str(tdp / "admin"),
                "ADMIN_STATE": str(tdp / "admin"),
                "ADMIN_RESTORE_BACKUP_DIR": str(tdp / "admin/restore-backups"),
                "ADMIN_UPDATE_STATE": str(tdp / "update"),
                "ADMIN_MUSIC_LOCAL": str(tdp / "music_local"),
                "ADMIN_MUSIC_HUB": str(tdp / "music_hub"),
                "ADMIN_MUSIC_USB": str(tdp / "music_usb"),
                "ADMIN_MIHOMO_CFG": str(tdp / "mihomo/config.yaml"),
                "ADMIN_HUB_DIR": str(tdp / "hub"),
                "ADMIN_HOME_STATE": str(tdp / "home_adm"),
                "ADMIN_STUDY_STATE": str(tdp / "study_adm"),
                "ADMIN_TUTOR_STATE": str(tdp / "tutor_adm"),
                "ADMIN_MONITOR_STATE": str(tdp / "monitor_adm"),
                "ADMIN_CLIENT_CFG": str(tdp / "client/config.json"),
                "ADMIN_CLIENT_ALARMS": str(tdp / "client/alarms.json"),
                "ADMIN_QQ_CFG_DIR": str(tdp / "qq_adm"),
                "ADMIN_QW_CFG_DIR": str(tdp / "qw_adm"),
            }
            adm = _load_mod("ts_adm_r6", PATHS["admin"], adm_env)
            qw_adm = tdp / "qw_adm"
            qw_adm.mkdir(parents=True)
            (qw_adm / "jwt.json").write_text('{"sub":"PRJ123","kid":"KID123","iss":"ISS123"}', encoding="utf-8")
            (qw_adm / "ed25519-private.pem").write_text(
                "-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIA==\n-----END PRIVATE KEY-----\n",
                encoding="utf-8",
            )
            self.assertTrue(adm._has_valid_qweather_jwt())
            (tdp / "hub" / "data").mkdir(parents=True)
            (tdp / "hub" / "data" / ".config.yaml").write_text(
                "LLM:\n  Chat:\n    base_url: http://127.0.0.1:8000/v1\n"
                "failover:\n  llm:\n    enabled: true\n    api_key: sk-keep-me-999999\n",
                encoding="utf-8",
            )

            san_blob, _ = adm.build_backup_archive("sanitized")
            with tarfile.open(fileobj=io.BytesIO(san_blob), mode="r:gz") as tf:
                san_names = set(tf.getnames())
                self.assertNotIn("home/qweather_jwt.json", san_names)
                self.assertNotIn("home/qweather_ed25519_private.pem", san_names)
                san_hub_txt = tf.extractfile("hub/config.sanitized.yaml").read().decode("utf-8")
                self.assertNotIn("sk-keep-me-999999", san_hub_txt)

            full_blob, _ = adm.build_backup_archive("full")
            with tarfile.open(fileobj=io.BytesIO(full_blob), mode="r:gz") as tf:
                full_names = set(tf.getnames())
                self.assertIn("home/qweather_jwt.json", full_names)
                self.assertIn("home/qweather_ed25519_private.pem", full_names)

            # Simulate restoring an older sanitized backup that had NO failover key at all -> must preserve live failover!
            import hashlib

            legacy_yaml = b"LLM:\n  Chat:\n    base_url: http://127.0.0.1:8000/v1\n"
            legacy_buf = io.BytesIO()
            with tarfile.open(fileobj=legacy_buf, mode="w:gz") as tf:
                manifest = json.dumps(
                    {
                        "format": "thinksmart-backup-v1",
                        "mode": "sanitized",
                        "created_at": 1764500000,
                        "file_count": 1,
                        "files": [
                            {
                                "arc": "hub/config.sanitized.yaml",
                                "module": "hub",
                                "label": "hub",
                                "size": len(legacy_yaml),
                                "sha256": hashlib.sha256(legacy_yaml).hexdigest(),
                            }
                        ],
                    }
                ).encode()
                ti_m = tarfile.TarInfo("BACKUP_MANIFEST.json")
                ti_m.size = len(manifest)
                tf.addfile(ti_m, io.BytesIO(manifest))
                ti_y = tarfile.TarInfo("hub/config.sanitized.yaml")
                ti_y.size = len(legacy_yaml)
                tf.addfile(ti_y, io.BytesIO(legacy_yaml))
            old_env = dict(os.environ)
            os.environ.update(adm_env)
            try:
                adm.restore_backup_archive(legacy_buf.getvalue(), preserve_secrets=True)
            finally:
                os.environ.clear()
                os.environ.update(old_env)
            after_yaml = adm._parse_yaml_bytes((tdp / "hub" / "data" / ".config.yaml").read_bytes())
            self.assertEqual(after_yaml["failover"]["llm"]["api_key"], "sk-keep-me-999999")

            # 2e. thinksmart-set-failover-keys YAML comment preservation & atomic write_failover
            sk = _load_mod("ts_setkeys_r6", PATHS["set_keys"])
            sk_cfg_p = tdp / "sk_cfg.yaml"
            sk.CFG = str(sk_cfg_p)
            sk.KEEP_DIR = str(tdp / "sk_keep")
            raw_yaml = (
                "server:\n  port: 8000\n"
                "failover:\n  enabled: true\n"
                "# keep this important trailing comment\n"
                "selected_module:\n  ASR: OpenAIASR\n"
            )
            sk_cfg_p.write_text(raw_yaml, encoding="utf-8")
            text0, obj0 = sk.load_cfg()
            sk.write_failover(text0, obj0, {"enabled": True, "asr": {"appid": "A1", "access_token": "T1"}})
            spliced = sk_cfg_p.read_text(encoding="utf-8")
            self.assertIn("# keep this important trailing comment", spliced)
            self.assertIn("selected_module:", spliced)

    def test_3_mac_companion_gateway_speech_and_vision_bridge(self):
        if not PATHS["mac_gw"].is_file():
            self.skipTest("mac-companion sources live in repo only (not deployed to ThinkSmart device)")

        gw_src = PATHS["mac_gw"].read_text(encoding="utf-8")
        self.assertIn('_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")', gw_src)
        self.assertIn('token.encode("utf-8", "surrogatepass")', gw_src)
        self.assertIn("norm_path = upstream.url.path.lstrip(\"/\")", gw_src)

        speech = _load_mod("ts_mac_speech_r6", PATHS["mac_speech"])
        expanded_en = speech.interpretation_speech_text("Total is $12.50 at 3:05.", "English")
        self.assertNotIn("$12.50", expanded_en)
        self.assertIn("twelve", expanded_en.lower())

        srv_src = PATHS["mac_srv"].read_text(encoding="utf-8")
        res_idx = srv_src.index("resolved_lang = _infer_tts_language(text, language)")
        norm_idx = srv_src.index("spoken_text = interpretation_speech_text(text, resolved_lang)")
        self.assertLess(res_idx, norm_idx)
        self.assertIn('_acquire_study_vision_pause("tts-wake"', srv_src)
        self.assertIn('detail="ASR is disabled on this worker"', srv_src)

        vis_src = PATHS["mac_vis"].read_text(encoding="utf-8")
        self.assertRegex(vis_src, r"if code >= 500 or code in \(408, 429\):[\s\S]{0,240}if i \+ 1 < len\(bases\):\n\s+continue")
        self.assertNotIn("\nSECRET = _get_secret()", vis_src)

        inst_src = PATHS["mac_install"].read_text(encoding="utf-8")
        self.assertIn("/opt/homebrew/bin/python3.12", inst_src)
        self.assertIn("Qwen3.5-9B-Q4_K_M.gguf", inst_src)

    def test_4_client_study_tutor_daemons_and_frontend_fixes(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)

            # 4a. Alarms schema normalization + external mtime sync + symlink refusal
            cli_pkg_dir = PATHS["cli_alarms"].parent
            saved_cli_mods = {
                k: sys.modules.get(k)
                for k in ("thinksmart_client", "thinksmart_client.opus", "thinksmart_client.audio", "thinksmart_client.workdays", "thinksmart_client.alarms")
            }
            try:
                pkg_stub = types.ModuleType("thinksmart_client")
                pkg_stub.__path__ = [str(cli_pkg_dir)]
                sys.modules["thinksmart_client"] = pkg_stub
                sys.modules["thinksmart_client.opus"] = types.ModuleType("thinksmart_client.opus")
                audio_stub = types.ModuleType("thinksmart_client.audio")
                audio_stub.OUT_RATE = 48000
                sys.modules["thinksmart_client.audio"] = audio_stub
                wd_mod = _load_mod("thinksmart_client.workdays", PATHS["cli_workdays"])
                alarms_mod = _load_mod("thinksmart_client.alarms", PATHS["cli_alarms"])
            finally:
                for k, prev_m in saved_cli_mods.items():
                    if prev_m is None:
                        sys.modules.pop(k, None)
                    else:
                        sys.modules[k] = prev_m
            al_file = tdp / "alarms" / "alarms.json"
            al_file.parent.mkdir(parents=True)
            al_file.write_text(
                json.dumps(
                    {
                        "next_id": "5",
                        "items": [
                            "bad-entry",
                            {"id": "bad", "at": "not-a-float"},
                            {"id": 4, "at": 1_950_000_000, "kind": "weird_kind"},
                            {"id": 3, "at": 1_950_000_000, "kind": "alarm", "repeat": {"type": "weekly", "days": [1, 3]}, "time": "07:30"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            alm = alarms_mod.Alarms(directory=al_file.parent, clock=lambda: 1_900_000_000.0)
            up1 = alm.active()
            self.assertEqual(len(up1), 1)
            self.assertEqual(up1[0]["id"], 3)
            self.assertEqual(up1[0]["kind"], "alarm")
            self.assertEqual(up1[0]["repeat"], {"type": "weekly", "days": [1, 3]})

            # External backup restore updates alarms.json -> active() reloads automatically
            bump_ns = os.stat(al_file).st_mtime_ns + 2_000_000
            al_file.write_text(json.dumps({"next_id": 9, "items": []}), encoding="utf-8")
            os.utime(al_file, ns=(bump_ns, bump_ns))
            self.assertEqual(alm.active(), [])

            # Symlinked alarms.json refuses save()
            victim = tdp / "victim_alarms.json"
            victim.write_text("SAFE", encoding="utf-8")
            al_file.unlink()
            al_file.symlink_to(victim)
            with self.assertRaises(OSError):
                alm.save()
            self.assertEqual(victim.read_text(encoding="utf-8"), "SAFE")

            # 4b. workdays 'work' makeup workday list support
            hol_file = tdp / "holidays_extra.json"
            hol_file.write_text(json.dumps({"work": ["2026-10-10"], "off": ["2026-10-08"]}), encoding="utf-8")
            wd = wd_mod.Workdays(path=tdp / "no_holiday_table.py", extra_path=hol_file)
            import datetime as dt

            self.assertTrue(wd(dt.date(2026, 10, 10)))   # Saturday makeup workday
            self.assertFalse(wd(dt.date(2026, 10, 8)))   # Thursday holiday

            # 4c. WPA2 UTF-8 byte length (8..63) & 64-hex PSK validation in wifi_connect_sync
            net_mod = _load_mod("ts_cli_net_r6", PATHS["cli_net_ctl"])
            net_mod._connection_uuids = lambda active=False: (_ for _ in ()).throw(RuntimeError("PAST_VALIDATION"))
            self.assertEqual(net_mod.wifi_connect_sync({"ssid": "HomeWiFi", "password": "1234567"})["reason"], "invalid")
            # 22 Chinese chars = 66 UTF-8 bytes (> 63 WPA2 limit) -> MUST be rejected before nmcli!
            self.assertEqual(net_mod.wifi_connect_sync({"ssid": "HomeWiFi", "password": "中" * 22})["reason"], "invalid")
            self.assertEqual(net_mod.wifi_connect_sync({"ssid": "HomeWiFi", "password": "g1B2" * 16})["reason"], "invalid")
            with self.assertRaisesRegex(RuntimeError, "PAST_VALIDATION"):
                net_mod.wifi_connect_sync({"ssid": "HomeWiFi", "password": "12345678"})
            with self.assertRaisesRegex(RuntimeError, "PAST_VALIDATION"):
                net_mod.wifi_connect_sync({"ssid": "HomeWiFi", "password": "a1B2" * 16})

            # 4d. Tutor _collect_live_snap_names lazy-loads history & mistakes on cold start before pruning
            tut = _load_mod(
                "ts_tut_r6",
                PATHS["tutor"],
                {
                    "TUTOR_STATE": str(tdp / "tutor"),
                    "TUTOR_STUDY_CONFIG": str(tdp / "study_cfg.json"),
                    "TUTOR_STUDY_SECRET": str(tdp / "study.secret"),
                    "TUTOR_OPEN_SIGNAL": str(tdp / "open.json"),
                    "TUTOR_DISPLAY_SOCK": str(tdp / "disp.sock"),
                    "TUTOR_IIO_DIR": str(tdp / "iio"),
                },
            )
            tut.SNAP_DIR.mkdir(parents=True, exist_ok=True)
            hist_snap = "1760000001_hist01.jpg"
            mist_snap = "1760000002_mist02.jpg"
            dead_snap = "1760000003_dead03.jpg"
            for sn in (hist_snap, mist_snap, dead_snap):
                (tut.SNAP_DIR / sn).write_bytes(b"\xff\xd8\xff\xd9")
            tut.HIST_PATH.write_text(
                json.dumps([{"id": "h1", "title": "T", "question": "Q", "image_url": f"/api/tutor/snap/{hist_snap}", "steps": []}]),
                encoding="utf-8",
            )
            tut._mistake_path().write_text(
                json.dumps([{"id": "m1", "title": "M", "question": "Q", "image_url": f"/api/tutor/snap/{mist_snap}"}]),
                encoding="utf-8",
            )
            eng = tut.TutorEngine.__new__(tut.TutorEngine)
            eng.sessions = collections.OrderedDict()
            eng.history = []
            eng.mistakes = []
            eng._hist_auto_sync = True
            eng._hist_loaded_path = None
            eng._hist_sig = None
            eng._mistakes_loaded_path = None
            eng._mistakes_sig = None
            eng.phone_studio = None
            eng.cowrite = None
            eng.dictation = None
            live_names = eng._collect_live_snap_names()
            self.assertIn(hist_snap, live_names)
            self.assertIn(mist_snap, live_names)
            self.assertNotIn(dead_snap, live_names)

        # 4e. Study audio container/JSON static-poisoning check + Frontend & System daemon invariants
        study_src = PATHS["study"].read_text(encoding="utf-8")
        self.assertIn("raw[4:8] == b'ftyp'", study_src)
        self.assertIn("b'\\x1a\\x45\\xdf\\xa3'", study_src)

        vcnl_src = PATHS["vcnl"].read_text(encoding="utf-8")
        self.assertIn("self.poll_als(10.0 if is_blanked else 2.4)", vcnl_src)
        wake_src = PATHS["wake"].read_text(encoding="utf-8")
        self.assertIn("touch-to-wake active, will retry accel probe", wake_src)
        diag_src = PATHS["diag_wake"].read_text(encoding="utf-8")
        self.assertIn("thinksmart-client.service", diag_src)
        self.assertIn("xiaozhi-hub.service", diag_src)

        home_html = PATHS["home_html"].read_text(encoding="utf-8")
        self.assertIn("if (!el.clientWidth || el.classList.contains('hint')", home_html)
        mon_html = PATHS["monitor_html"].read_text(encoding="utf-8")
        self.assertIn("data-always=", mon_html)
        self.assertIn("const evSig=innerWidth+':'+evHtml;", mon_html)
        ov_js = PATHS["overlay_js"].read_text(encoding="utf-8")
        self.assertIn('data-rc-id="${escHtml(f.id)}"', ov_js)
        self.assertIn("lastSrvBadgeSig = ''", ov_js)
        qq_html = PATHS["qq_html"].read_text(encoding="utf-8")
        self.assertIn(".rc-acts.has-ep .rc-fav::before { bottom: -2px; }", qq_html)
        self.assertIn("function jsAttr(v)", qq_html)
        tutor_html = PATHS["tutor_html"].read_text(encoding="utf-8")
        self.assertIn("function dropDeletedBoardSession(sid, clearAll = false)", tutor_html)
        self.assertIn("onclick=\"startDictPack(${jsAttrStr(p.id)})\"", tutor_html)
        ic_src = PATHS["intercom"].read_text(encoding="utf-8")
        self.assertIn("function jsAttr(s)", ic_src)


if __name__ == "__main__":
    unittest.main()
