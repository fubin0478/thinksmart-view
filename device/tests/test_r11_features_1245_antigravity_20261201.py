#!/usr/bin/env python3
"""Hermetic regression & integration tests for Round 11 features (Items 1, 2, 4, 5):
  1. Admin failover status & Doubao / DeepSeek / QWeather Ed25519 JWT management
  2. Hands-free voice MCP tools (self.tutor.dictation, self.study.summary, self.screen.display)
  4. 6.4 GB eMMC storage breakdown, low-space warning & backup quota rotation
  5. Apple Silicon Mac companion incremental sync & rollback tool (tools/sync_mac_companion.py)

Strictly isolated: uses TemporaryDirectory + ephemeral 127.0.0.1 ports only; never touches
live user state, hardware backlight, PipeWire audio, or network endpoints.
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
os.environ.setdefault('PYTHONDONTWRITEBYTECODE', '1')


def _find_repo_device_dir() -> Path:
    here = Path(__file__).resolve()
    if (here.parents[1] / 'admin' / 'thinksmart-admin.py').is_file():
        return here.parents[1]
    return Path('/usr/local')


DEV_DIR = _find_repo_device_dir()
IS_REPO = (DEV_DIR / 'admin' / 'thinksmart-admin.py').is_file()


def _pick_modern_python(*preferred: str) -> str:
    for p in preferred:
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    if sys.version_info >= (3, 10):
        return sys.executable
    for cand in ('/opt/homebrew/bin/python3', '/usr/local/bin/python3'):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return sys.executable


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _JsonHandler(BaseHTTPRequestHandler):
    routes_get: dict = {}
    routes_post: dict = {}

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        fn = self.routes_get.get(self.path) or self.routes_get.get(self.path.split('?', 1)[0])
        if fn is None:
            self.send_response(404)
            self.end_headers()
            return
        code, payload = fn(self)
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        ln = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(ln) if ln > 0 else b'{}'
        data = json.loads(raw.decode('utf-8')) if raw else {}
        fn = self.routes_post.get(self.path)
        if fn is None:
            self.send_response(404)
            self.end_headers()
            return
        code, payload = fn(self, data)
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _start_http_server(get_map=None, post_map=None):
    cls = type('DynamicHandler', (_JsonHandler,), {
        'routes_get': dict(get_map or {}),
        'routes_post': dict(post_map or {}),
    })
    srv = HTTPServer(('127.0.0.1', 0), cls)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f'http://127.0.0.1:{srv.server_address[1]}'


class R11FeaturesTests(unittest.TestCase):

    def test_01_failover_setkeys_json_stdin_and_ssrf_guard(self):
        setkeys_p = (DEV_DIR / 'system/sbin/thinksmart-set-failover-keys') if IS_REPO else Path('/usr/local/sbin/thinksmart-set-failover-keys')
        hub_dir = (DEV_DIR / 'xiaozhi-hub/main/xiaozhi-server') if IS_REPO else Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server')
        py_bin = _pick_modern_python('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/.venv/bin/python')
        chk_deps = subprocess.run([py_bin, '-B', '-c', 'import yaml'], capture_output=True)
        chk_ssl = subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519'], capture_output=True)
        if chk_deps.returncode != 0 or chk_ssl.returncode != 0:
            self.skipTest('Requires PyYAML + OpenSSL ED25519 (verified on ThinkSmart View device)')

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cfg_p = td_p / '.config.yaml'
            qw_dir = td_p / 'qweather'
            keep_dir = td_p / 'keep'
            cfg_p.write_text(
                'selected_module:\n  LLM: Main\nplugins:\n  get_weather:\n    api_host: test123.re.qweatherapi.com\n',
                encoding='utf-8',
            )
            base_env = {
                **os.environ,
                'PYTHONDONTWRITEBYTECODE': '1',
                'TS_FAILOVER_REEXEC': '1',
                'TS_HUB_DIR': str(hub_dir),
                'TS_HUB_CONFIG': str(cfg_p),
                'TS_QW_DIR': str(qw_dir),
                'TS_FAILOVER_KEEP': str(keep_dir),
            }

            # 1) Generate Ed25519 keypair via mode='pubkey'
            r_pub = subprocess.run(
                [py_bin, '-I', '-B', str(setkeys_p), '--json-stdin'],
                input=json.dumps({'mode': 'pubkey'}),
                env=base_env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r_pub.returncode, 0, r_pub.stderr)
            j_pub = json.loads(r_pub.stdout.strip())
            self.assertTrue(j_pub['ok'])
            self.assertIn('BEGIN PUBLIC KEY', j_pub['public_key'])
            self.assertNotIn('PRIVATE KEY', j_pub['public_key'])
            priv_p = qw_dir / 'ed25519-private.pem'
            self.assertTrue(priv_p.is_file())
            self.assertEqual(priv_p.stat().st_mode & 0o777, 0o600)

            # 2) SSRF guard must block private/loopback URLs when TS_ALLOW_LOCAL_FAILOVER_TEST is unset
            env_strict = dict(base_env)
            env_strict.pop('TS_ALLOW_LOCAL_FAILOVER_TEST', None)
            r_ssrf = subprocess.run(
                [py_bin, '-I', '-B', str(setkeys_p), '--json-stdin'],
                input=json.dumps({
                    'mode': 'save',
                    'probe': False,
                    'deepseek': {'api_key': 'sk-test123456', 'base_url': 'http://127.0.0.1:9999/v1', 'model_name': 'deepseek-chat'},
                }),
                env=env_strict, capture_output=True, text=True, timeout=15,
            )
            j_ssrf = json.loads(r_ssrf.stdout.strip())
            self.assertFalse(j_ssrf['ok'])
            self.assertFalse(j_ssrf['results']['deepseek']['ok'])

            # 3) Save Doubao + JWT without network probe, then clear Doubao while preserving JWT
            r_save = subprocess.run(
                [py_bin, '-I', '-B', str(setkeys_p), '--json-stdin'],
                input=json.dumps({
                    'mode': 'save',
                    'probe': False,
                    'enabled': True,
                    'doubao': {'auth_mode': 'token', 'appid': '12345678', 'access_token': 'tok_secret_abcdef1234', 'speaker': 'zh_female_xiaohe_uranus_bigtts'},
                    'qweather_jwt': {'sub': 'SUB12345', 'kid': 'KID67890', 'iss': 'Q123456789'},
                }),
                env=base_env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r_save.returncode, 0, r_save.stderr)
            j_save = json.loads(r_save.stdout.strip())
            self.assertTrue(j_save['ok'], j_save)
            self.assertTrue((qw_dir / 'jwt.json').is_file())
            self.assertIn('12345678', cfg_p.read_text(encoding='utf-8'))

            r_clr = subprocess.run(
                [py_bin, '-I', '-B', str(setkeys_p), '--json-stdin'],
                input=json.dumps({'mode': 'save', 'probe': False, 'doubao': {'clear': True}}),
                env=base_env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r_clr.returncode, 0, r_clr.stderr)
            self.assertNotIn('tok_secret_abcdef1234', cfg_p.read_text(encoding='utf-8'))
            self.assertTrue((qw_dir / 'jwt.json').is_file())

    def test_02_storage_maint_and_sync_quota_rotation(self):
        maint_p = (DEV_DIR / 'system/sbin/thinksmart-storage-maint') if IS_REPO else Path('/usr/local/sbin/thinksmart-storage-maint')
        if IS_REPO:
            sync_src = (DEV_DIR.parent / 'tools/sync_device.py').read_text(encoding='utf-8')
            self.assertIn('old_sync_bks[:-5]', sync_src)
            self.assertIn('.thinksmart-sync-stats.json', sync_src)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            bks = td_p / 'backups'
            tmp_d = td_p / 'tmp'
            jrn_d = td_p / 'journal'
            bks.mkdir()
            tmp_d.mkdir()
            jrn_d.mkdir()

            for i in range(6):
                d = bks / f'thinksmart-sync-20261201-0{i}0000'
                d.mkdir(mode=0o700)
                (d / 'dummy.bin').write_bytes(b'x' * 4096)

            stale_tmp = tmp_d / 'ts_sync_99999'
            stale_tmp.mkdir()
            old_t = time.time() - 7200
            os.utime(stale_tmp, (old_t, old_t))

            # Unrelated directory in tmp must NEVER be touched
            keep_other = tmp_d / 'thinksmart-keep-me'
            keep_other.mkdir()
            os.utime(keep_other, (old_t, old_t))

            env = {
                **os.environ,
                'PYTHONDONTWRITEBYTECODE': '1',
                'TS_BACKUPS_DIR': str(bks),
                'TS_SYNC_TMP_DIR': str(tmp_d),
                'TS_JOURNAL_DIR': str(jrn_d),
                'TS_SKIP_JOURNALCTL': '1',
            }
            r_st = subprocess.run([sys.executable, '-B', str(maint_p), 'status'], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            st_obj = json.loads(r_st.stdout.strip())
            self.assertEqual(st_obj['count'], 6)
            self.assertGreaterEqual(st_obj['bytes'], 6 * 4096)
            self.assertTrue((bks / '.thinksmart-sync-stats.json').is_file())

            r_pr = subprocess.run([sys.executable, '-B', str(maint_p), 'prune'], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(r_pr.returncode, 0, r_pr.stderr)
            pr_obj = json.loads(r_pr.stdout.strip())
            self.assertEqual(pr_obj['removed_backups'], 3)
            self.assertEqual(pr_obj['removed_tmp'], 1)
            self.assertEqual(pr_obj['status']['count'], 3)
            self.assertFalse(stale_tmp.exists())
            self.assertTrue(keep_other.exists())

    def test_03_admin_failover_masking_and_storage_breakdown(self):
        admin_py = (DEV_DIR / 'admin/thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
        addons_py = '/opt/thinksmart-addons/venv/bin/python'
        py_bin = addons_py if os.path.isfile(addons_py) else sys.executable
        if py_bin == sys.executable:
            try:
                import aiohttp  # noqa: F401
            except ImportError:
                self.skipTest('aiohttp not installed in local Mac system Python; verified on device addons-venv')

        probe = r'''
import json, os, pathlib, tempfile, time
td = pathlib.Path(tempfile.mkdtemp())
hub_d = td / "hub"
(hub_d / "data").mkdir(parents=True)
(hub_d / "data" / ".config.yaml").write_text(
    "failover:\n"
    "  enabled: true\n"
    "  asr:\n    appid: '99887766'\n    access_token: 'super_secret_token_value'\n"
    "  tts:\n    appid: '99887766'\n    access_token: 'super_secret_token_value'\n    speaker: zh_female_xiaohe_uranus_bigtts\n"
    "  llm:\n    base_url: https://api.deepseek.com\n    model_name: deepseek-chat\n    api_key: sk-real-secret-987654\n",
    encoding="utf-8",
)
qw_d = td / "qw"
qw_d.mkdir(mode=0o700)
(qw_d / "ed25519-private.pem").write_text("SECRET_PRIVATE_KEY_NEVER_LEAK", encoding="utf-8")
(qw_d / "ed25519-public.pem").write_text("-----BEGIN PUBLIC KEY-----\nPUB123\n-----END PUBLIC KEY-----", encoding="utf-8")
(qw_d / "jwt.json").write_text(json.dumps({"sub": "P12345", "kid": "K12345", "iss": "Q987654321", "set_at": 1700000000}), encoding="utf-8")
fo_st = td / "fo-status.json"
fo_st.write_text(json.dumps({
    "updated_at": time.time(),
    "asr": {"using": "backup", "reason": "Mac timeout", "since": int(time.time()) - 30},
    "tts": {"using": "primary"},
    "llm": {"using": "primary"},
}), encoding="utf-8")
sync_st = td / "sync-stats.json"
sync_st.write_text(json.dumps({"count": 4, "bytes": 41943040, "latest": "20261201-100000"}), encoding="utf-8")

os.environ["ADMIN_STATE"] = str(td / "adm_state")
os.environ["ADMIN_HOME_STATE"] = str(td / "home_state")
os.environ["ADMIN_STUDY_STATE"] = str(td / "study_state")
os.environ["ADMIN_TUTOR_STATE"] = str(td / "tutor_state")
os.environ["ADMIN_MONITOR_STATE"] = str(td / "mon_state")
os.environ["ADMIN_QQ_CFG_DIR"] = str(td / "qq_cfg")
os.environ["ADMIN_QW_CFG_DIR"] = str(qw_d)
os.environ["ADMIN_HUB_DIR"] = str(hub_d)
os.environ["ADMIN_FAILOVER_STATUS"] = str(fo_st)
os.environ["ADMIN_SYNC_STATS"] = str(sync_st)

import importlib.machinery, importlib.util
loader = importlib.machinery.SourceFileLoader("ts_adm_t", os.environ["TEST_ADMIN_PY"])
spec = importlib.util.spec_from_loader("ts_adm_t", loader)
adm = importlib.util.module_from_spec(spec)
loader.exec_module(adm)

merged, _ = adm.load_hub_configs()
fo_out = adm._read_failover_settings_sync(merged)
raw_dump = json.dumps(fo_out, ensure_ascii=False)
assert "super_secret_token_value" not in raw_dump, raw_dump
assert "sk-real-secret-987654" not in raw_dump, raw_dump
assert "SECRET_PRIVATE_KEY_NEVER_LEAK" not in raw_dump, raw_dump
assert fo_out["doubao"]["configured"] is True
assert fo_out["deepseek"]["configured"] is True
assert fo_out["live"]["asr"]["using"] == "backup"
assert fo_out["qweather_jwt"]["configured"] is True
assert "PUB123" in fo_out["qweather_jwt"]["public_key"]

stg = adm._read_storage_breakdown(6400000000, 5800000000, 600000000, force=True)
assert stg["low_space"] is True
assert stg["sync_backups_count"] == 4
assert stg["sync_backups_bytes"] == 41943040
print("ADMIN_MODEL_OK")
'''
        r = subprocess.run(
            [py_bin, '-B', '-c', probe],
            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'TEST_ADMIN_PY': str(admin_py)},
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stderr + '\n' + r.stdout)
        self.assertIn('ADMIN_MODEL_OK', r.stdout)

    def test_04_voice_mcp_study_summary_dictation_and_screen_display(self):
        cli_root = (DEV_DIR / 'xiaozhi-client') if IS_REPO else Path('/opt/thinksmart/client/current')
        py_bin = _pick_modern_python('/opt/thinksmart/client/current/.venv/bin/python')
        chk_ver = subprocess.run([py_bin, '-B', '-c', 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'], capture_output=True)
        if chk_ver.returncode != 0:
            self.skipTest('Requires Python >= 3.10 for thinksmart_client type syntax')

        tutor_calls = []

        def _get_study(_h):
            return 200, {
                'enabled': True,
                'focus': {'active': True, 'phase': 'focus', 'remaining': 720},
                'today': {'focus_minutes': 45, 'checks': 30, 'present': 28, 'reminders_count': 1},
            }

        def _get_days(_h):
            return 200, {
                'interval': 60,
                'days': [
                    {'date': '2026-12-01', 'present_seconds': 3000, 'focused_seconds': 2700, 'reminders': {'slouch': 1}},
                    {'date': '2026-11-30', 'present_seconds': 2400, 'focused_seconds': 2100, 'reminders': {}},
                    {'date': '2026-11-29', 'present_seconds': 1800, 'focused_seconds': 1500, 'reminders': {}},
                ],
            }

        def _get_mistakes(_h):
            return 200, {
                'ok': True,
                'summary': {'total_count': 5, 'active_count': 3, 'due_count': 2, 'graduated_count': 2},
                'mistakes': [
                    {'id': 'm1', 'graduated': False, 'subject': '数学', 'error_tag': '几何辅助线'},
                    {'id': 'm2', 'graduated': False, 'subject': '英语', 'error_tag': '听写·拼写'},
                    {'id': 'm3', 'graduated': False, 'subject': '数学', 'error_tag': '计算'},
                    {'id': 'm4', 'graduated': True, 'subject': '物理', 'error_tag': ''},
                ],
            }

        def _post_tutor_tool(_h, body):
            tutor_calls.append(body)
            cmd = body.get('command')
            return 200, {'ok': True, 'text': f'大屏已执行听写指令：{cmd}（第 2/8 个词，严禁说出原词）'}

        srv_study, u_study = _start_http_server({'/api/study': _get_study})
        srv_parent, u_parent = _start_http_server({'/api/parent/days': _get_days})
        srv_tutor, u_tutor = _start_http_server({'/api/tutor/mistakes': _get_mistakes}, {'/api/tutor/tool': _post_tutor_tool})
        try:
            probe = r'''
import asyncio, json, os, pathlib, sys, tempfile, types
sys.path.insert(0, os.environ["CLI_ROOT"])
td = pathlib.Path(tempfile.mkdtemp())
os.environ["XDG_RUNTIME_DIR"] = str(td)

from thinksmart_client import bridge, device, mcp

bridge._STUDY_BASE = os.environ["U_STUDY"]
bridge._STUDY_PARENT_BASE = os.environ["U_PARENT"]
bridge._TUTOR_BASE = os.environ["U_TUTOR"]

tool_names = {t["name"] for t in mcp.TOOLS}
for expected in ("self.tutor.dictation", "self.study.summary", "self.screen.display"):
    assert expected in tool_names, (expected, tool_names)

async def run():
    # 1) Study + Mistake summary
    r1 = await mcp.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "self.study.summary", "arguments": {"scope": "all"}},
    })
    txt1 = r1["result"]["content"][0]["text"]
    assert "番茄专注" in txt1 and "45 分钟" in txt1 and "3 道未毕业" in txt1 and "2 道已到艾宾浩斯" in txt1, txt1

    # 2) Hands-free dictation control + natural fallback via self.tutor.explain
    r2 = await mcp.handle({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "self.tutor.dictation", "arguments": {"command": "下一个词"}},
    })
    assert "next" in r2["result"]["content"][0]["text"], r2

    r2b = await mcp.handle({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "self.tutor.explain", "arguments": {"action": "dictation", "question": "没听清再读一遍"}},
    })
    assert "replay" in r2b["result"]["content"][0]["text"], r2b

    # 3) Screen theme + graceful post-speech blank_now
    if str(os.environ["CLI_ROOT"]).startswith("/opt/"):
        from thinksmart_client import app as app_mod
        events = []
        c = object.__new__(app_mod.Client)
        c.events = types.SimpleNamespace(publish=lambda k, v: events.append((k, v)))
        c.screen = device.Screen()
        c.screen.hold()
        c.state = "thinking"
        c.listen_after_reply = False
        c._blank_after_reply = False
        c._silent_close = False
        c._reply_gen = 1
        c.display = None
        c.audio = types.SimpleNamespace(player=types.SimpleNamespace(buffered=lambda: 0.0), aec_hold=True)
        ended = []
        async def _fake_end():
            ended.append(True)
            c.hub.connected = False
            c.set_state("idle")
        c.end = _fake_end
        c.hub = types.SimpleNamespace(connected=True)
        c.keys = types.SimpleNamespace(mic_on=True)
        c.cfg = {"follow_up_seconds": 10}
        c.uploading = False
        c.recognising = False
        c.awaiting_text = False
        c.screen_off = {"enabled": True, "minutes": 5}
        c.volume = 50
        c.brightness = lambda: {"level": 80, "dimmed": False}

        r_th = await mcp.handle({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "self.screen.display", "arguments": {"theme": "浅色", "power": "息屏"}},
        }, client=c)
        body_th = json.loads(r_th["result"]["content"][0]["text"])
        assert body_th["theme"] == "light" and body_th["power"] == "off", body_th
        assert ("theme", {"theme": "light"}) in events, events
        # Screen is still held while reply is being spoken!
        hint_during = json.loads(device.HINT_PATH.read_text())
        assert hint_during["hold"] is True and "blank_seq" not in hint_during, hint_during
        assert c._blank_after_reply is True and c.listen_after_reply is True

        # Once TTS reply finishes playing, _listen_after_reply closes silently and writes blank_seq!
        await c._listen_after_reply(c._reply_gen)
        hint_after = json.loads(device.HINT_PATH.read_text())
        assert ended == [True] and c._silent_close is True
        assert hint_after["hold"] is False and hint_after.get("blank_seq", 0) > 0, hint_after

    print("MCP_TOOLS_OK")

asyncio.run(run())
'''
            r = subprocess.run(
                [py_bin, '-B', '-c', probe],
                env={
                    **os.environ,
                    'PYTHONDONTWRITEBYTECODE': '1',
                    'CLI_ROOT': str(cli_root),
                    'U_STUDY': u_study,
                    'U_PARENT': u_parent,
                    'U_TUTOR': u_tutor,
                },
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r.returncode, 0, r.stderr + '\n' + r.stdout)
            self.assertIn('MCP_TOOLS_OK', r.stdout)
            self.assertEqual([c.get('command') for c in tutor_calls], ['next', 'replay'])
        finally:
            for s_close in (srv_study, srv_parent, srv_tutor):
                s_close.shutdown()
                s_close.server_close()

    def test_05_tutor_dictation_voice_cmd_zero_spoiler(self):
        tutor_py = (DEV_DIR / 'tutor/thinksmart-tutor.py') if IS_REPO else Path('/usr/local/bin/thinksmart-tutor.py')
        addons_py = '/opt/thinksmart-addons/venv/bin/python'
        py_bin = addons_py if os.path.isfile(addons_py) else sys.executable
        if py_bin == sys.executable:
            try:
                import aiohttp  # noqa: F401
            except ImportError:
                self.skipTest('aiohttp not installed in local Mac system Python; verified on device addons-venv')

        probe = r'''
import importlib.machinery, importlib.util, json, os, pathlib, tempfile
td = pathlib.Path(tempfile.mkdtemp())
os.environ["TUTOR_STATE_DIR"] = str(td / "state")
os.environ["TUTOR_OPEN_SIGNAL"] = str(td / "open.json")

loader = importlib.machinery.SourceFileLoader("ts_tut_t", os.environ["TEST_TUTOR_PY"])
spec = importlib.util.spec_from_loader("ts_tut_t", loader)
tut = importlib.util.module_from_spec(spec)
loader.exec_module(tut)

eng = tut.TutorEngine()
st0 = eng.dictation.start_from_text("environment, 锲而不舍, 沧海桑田")
assert st0["total_count"] == 3 and st0["current_idx"] == 0
# Unrevealed items MUST NOT leak target word
assert all(it["word"] == "" for it in st0["items"]), st0

st1 = eng.dictation.issue_voice_cmd("play", idx=0)
assert st1["voice_cmd"]["cmd"] == "play" and st1["voice_cmd"]["seq"] == 1
st2 = eng.dictation.issue_voice_cmd("next")
assert st2["current_idx"] == 1 and st2["voice_cmd"]["cmd"] == "next" and st2["voice_cmd"]["seq"] == 2
st3 = eng.dictation.issue_voice_cmd("replay")
assert st3["current_idx"] == 1 and st3["voice_cmd"]["cmd"] == "replay" and st3["voice_cmd"]["seq"] == 3
st4 = eng.dictation.issue_voice_cmd("reveal")
assert st4["revealed"] is True and st4["items"][0]["word"] == "environment"
print("TUTOR_DICT_VOICE_OK")
'''
        r = subprocess.run(
            [py_bin, '-B', '-c', probe],
            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'TEST_TUTOR_PY': str(tutor_py)},
            capture_output=True, text=True, timeout=25,
        )
        self.assertEqual(r.returncode, 0, r.stderr + '\n' + r.stdout)
        self.assertIn('TUTOR_DICT_VOICE_OK', r.stdout)

    def test_06_sync_mac_companion_hermetic_workflow(self):
        if not IS_REPO:
            self.skipTest('sync_mac_companion.py lives in host repository tools/')
        smc = _load_mod('ts_smc_test', DEV_DIR.parent / 'tools' / 'sync_mac_companion.py')

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            la_dir = td_p / 'LaunchAgents'
            voice_dir = td_p / 'live-voice'
            vision_dir = td_p / 'live-vision'
            la_dir.mkdir()
            voice_dir.mkdir()
            vision_dir.mkdir()

            # Protected user files that MUST survive untouched
            (voice_dir / 'asr_context.txt').write_text('USER_PRIVATE_ASR_CONTEXT', encoding='utf-8')
            (vision_dir / 'secret').write_text('a' * 64, encoding='utf-8')

            # Simulate pre-standardized legacy files with custom ports & custom inline homophone
            (voice_dir / 'server.py').write_text(
                '_STUDY_VISION_PORT = int(os.environ.get("STUDY_VISION_LLM_PORT", "19047"))\n'
                'ASR_HOMOPHONE_RULES = [\n'
                '    (re.compile(r"测试专属错音"), "测试专属正词"),\n'
                ']\n',
                encoding='utf-8',
            )
            (voice_dir / 'public_gateway.py').write_text(
                'STUDY_UPSTREAM = os.environ.get("GATEWAY_STUDY_UPSTREAM", "http://127.0.0.1:19048")\n',
                encoding='utf-8',
            )
            (vision_dir / 'vision_bridge.py').write_text(
                'PORT = int(os.environ.get("STUDY_VISION_PORT", "19048"))\n'
                '_LLM_PORT = _LLM_PARSED.port or 19047\n',
                encoding='utf-8',
            )

            with open(la_dir / 'com.example.xiaozhi-voice.plist', 'wb') as pf:
                plistlib.dump({
                    'Label': 'com.example.xiaozhi-voice',
                    'WorkingDirectory': str(voice_dir),
                    'ProgramArguments': ['/usr/bin/python3', 'server.py', '--port', '8010'],
                }, pf)
            with open(la_dir / 'com.example.study-vision.plist', 'wb') as pf:
                plistlib.dump({
                    'Label': 'com.example.study-vision',
                    'WorkingDirectory': str(vision_dir),
                    'ProgramArguments': ['/usr/bin/python3', 'vision_bridge.py'],
                }, pf)

            old_env = dict(os.environ)
            try:
                os.environ['THINKSMART_MAC_LAUNCHAGENTS_DIR'] = str(la_dir)
                os.environ['THINKSMART_MAC_CONFIG'] = str(td_p / 'nonexistent.json')
                os.environ['TS_MAC_SKIP_LAUNCHCTL'] = '1'
                os.environ.pop('THINKSMART_MAC_VOICE_DIR', None)
                os.environ.pop('THINKSMART_MAC_VISION_DIR', None)

                targets = smc.discover_targets()
                self.assertEqual(targets['voice']['target_dir'], voice_dir)
                self.assertEqual(targets['vision']['target_dir'], vision_dir)

                plan = smc.collect_plan(targets)
                res = smc.apply_plan(plan, targets, keep_backups=2, restart=False)
                self.assertEqual(res['applied'], 8)
                self.assertEqual((voice_dir / 'asr_speedups.py').read_bytes(),
                                 (DEV_DIR.parent / 'mac-companion/voice-server/asr_speedups.py').read_bytes())

                # Protected user files untouched
                self.assertEqual((voice_dir / 'asr_context.txt').read_text(encoding='utf-8'), 'USER_PRIVATE_ASR_CONTEXT')
                self.assertEqual((vision_dir / 'secret').read_text(encoding='utf-8'), 'a' * 64)

                # Legacy custom ports & homophones migrated cleanly to .env.json & homophones.json (0600)
                v_env = json.loads((voice_dir / '.env.json').read_text(encoding='utf-8'))
                self.assertEqual(v_env['STUDY_VISION_LLM_PORT'], '19047')
                self.assertEqual(v_env['GATEWAY_STUDY_UPSTREAM'], 'http://127.0.0.1:19048')
                hp_saved = json.loads((voice_dir / 'homophones.json').read_text(encoding='utf-8'))
                self.assertEqual(hp_saved, [{'pattern': '测试专属错音', 'replacement': '测试专属正词'}])

                vis_env = json.loads((vision_dir / '.env.json').read_text(encoding='utf-8'))
                self.assertEqual(vis_env['STUDY_VISION_PORT'], '19048')
                self.assertEqual(vis_env['STUDY_VISION_LLM'], 'http://127.0.0.1:19047')

                # Second plan has 0 changes
                plan2 = smc.collect_plan(targets)
                self.assertTrue(all(it['status'] == 'same' for it in plan2))

                # Rollback restores previous server.py
                rb = smc.rollback_latest(targets, restart=False)
                self.assertGreaterEqual(rb['restored'], 3)
                self.assertIn('测试专属错音', (voice_dir / 'server.py').read_text(encoding='utf-8'))
            finally:
                os.environ.clear()
                os.environ.update(old_env)

    def test_07_vision_bridge_multi_fallback_and_dead_cooldown(self):
        if not IS_REPO:
            self.skipTest('vision_bridge.py lives in host repository mac-companion/study-vision/')
        vb_py = DEV_DIR.parent / 'mac-companion' / 'study-vision' / 'vision_bridge.py'
        venv_py = DEV_DIR.parent / 'mac-companion' / 'voice-server' / '.venv' / 'bin' / 'python'
        py_bin = str(venv_py) if venv_py.is_file() else sys.executable
        probe = r'''
import importlib.machinery, importlib.util, json, os, socket, tempfile, threading
from http.server import BaseHTTPRequestHandler, HTTPServer

try:
    import httpx  # noqa: F401
except ImportError:
    print("SKIP_NO_HTTPX")
    raise SystemExit(0)

# Pick a closed port to simulate powered-off primary Mac
s_closed = socket.socket()
s_closed.bind(("127.0.0.1", 0))
closed_port = s_closed.getsockname()[1]
s_closed.close()

hits = []
class LocalVLHandler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(ln).decode())
        hits.append(body)
        resp = json.dumps({"choices": [{"message": {"content": '{"state":"good","say":""}'}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)

srv = HTTPServer(("127.0.0.1", 0), LocalVLHandler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
local_port = srv.server_address[1]

td = tempfile.mkdtemp()
sec_p = os.path.join(td, "secret")
with open(sec_p, "w") as f:
    f.write("ab" * 32)
os.chmod(sec_p, 0o600)

# Use 127.0.0.2 / non-local alias in _is_local_base test via explicit remote host check
os.environ["STUDY_VISION_SECRET_FILE"] = sec_p
os.environ["STUDY_VISION_LLM"] = f"http://198.51.100.1:{closed_port}"
os.environ["STUDY_VISION_LLM_FALLBACK"] = f"http://198.51.100.2:{closed_port},http://127.0.0.1:{local_port}"
os.environ["STUDY_VISION_VOICE_HEALTH_URLS"] = ""
os.environ["STUDY_VISION_DEAD_COOLDOWN"] = "120"

loader = importlib.machinery.SourceFileLoader("vb_test", os.environ["VB_PY"])
spec = importlib.util.spec_from_loader("vb_test", loader)
vb = importlib.util.module_from_spec(spec)
loader.exec_module(vb)

# Replace _HTTP_CLIENT transport for 198.51.100.* so test fails instantaneously without real WAN packets
real_req = vb._HTTP_CLIENT.request
remote_attempts = []
def fast_req(method, url, **kw):
    if "198.51.100." in url:
        remote_attempts.append(url)
        raise vb.httpx.ConnectError("simulated host asleep")
    return real_req(method, url, **kw)
vb._HTTP_CLIENT.request = fast_req

gpu_marks = []
vb._mark_inferring_start = lambda pid: (gpu_marks.append(pid) or 0)

out1 = vb.ask_model("check posture", ["dGVzdA=="], 128)
assert '{"state":"good"' in out1, out1
assert len(remote_attempts) == 2, remote_attempts
assert len(gpu_marks) == 1, gpu_marks

# Second call within cooldown skips BOTH dead remote bases immediately (0 new remote attempts!)
out2 = vb.ask_model("check posture 2", ["dGVzdA=="], 128)
assert '{"state":"good"' in out2, out2
assert len(remote_attempts) == 2, f"expected cooldown skip, got {remote_attempts}"
assert vb._ordered_llm_bases()[0] == f"http://127.0.0.1:{local_port}"
srv.shutdown()
print("VB_FALLBACK_OK")
'''
        r = subprocess.run(
            [py_bin, '-B', '-c', probe],
            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'VB_PY': str(vb_py)},
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stderr + '\n' + r.stdout)
        if 'SKIP_NO_HTTPX' in r.stdout:
            self.skipTest('httpx not available in test python')
        self.assertIn('VB_FALLBACK_OK', r.stdout)

    def test_08_tutor_home_vision_bridge_two_stage_fallback(self):
        tutor_py = (DEV_DIR / 'tutor/thinksmart-tutor.py') if IS_REPO else Path('/usr/local/bin/thinksmart-tutor.py')
        addons_py = '/opt/thinksmart-addons/venv/bin/python'
        py_bin = addons_py if os.path.isfile(addons_py) else sys.executable
        if py_bin == sys.executable:
            try:
                import aiohttp  # noqa: F401
            except ImportError:
                self.skipTest('aiohttp not installed in local Mac system Python; verified on device addons-venv')

        probe = r'''
import asyncio, base64, importlib.machinery, importlib.util, json, os, pathlib, socket, tempfile, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import aiohttp

td = pathlib.Path(tempfile.mkdtemp())
os.environ["TUTOR_STATE_DIR"] = str(td / "state")
os.environ["TUTOR_OPEN_SIGNAL"] = str(td / "open.json")
os.environ["TUTOR_HUB_CFG"] = str(td / "hub.json")
os.environ["TUTOR_STUDY_CONFIG"] = str(td / "study_cfg.json")
os.environ["TUTOR_STUDY_SECRET"] = str(td / "study_secret")

loader = importlib.machinery.SourceFileLoader("ts_tut_fb", os.environ["TEST_TUTOR_PY"])
spec = importlib.util.spec_from_loader("ts_tut_fb", loader)
tut = importlib.util.module_from_spec(spec)
loader.exec_module(tut)

# Closed port simulating asleep primary multimodal Mac route
s_cl = socket.socket()
s_cl.bind(("127.0.0.1", 0))
dead_mac_port = s_cl.getsockname()[1]
s_cl.close()

secret_bytes = bytes.fromhex("cd" * 32)
bridge_reqs = []
stage2_reqs = []

class FakeServers(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(ln)
        if self.path == "/study/v1":
            env = json.loads(raw.decode())
            req_obj, nonce = tut._study_unseal_for_test(env) if hasattr(tut, "_study_unseal_for_test") else (None, env["nonce"])
            # Verify payload is E2E sealed (no plaintext base64 image in raw wire JSON)
            assert b"image_url" not in raw and b"/9j/" not in raw
            bridge_reqs.append(env)
            rep = tut._study_seal(secret_bytes, "resp", {
                "ok": True,
                "re": env["nonce"],
                "text": "原题：已知 2x + 4 = 10，求 x。学生手写：2x = 6, x = 4（漏除错误）",
            })
            out = json.dumps(rep).encode()
        else:
            body = json.loads(raw.decode())
            stage2_reqs.append(body)
            out = json.dumps({"choices": [{"message": {"content": "第1步：2x=6 移项全对！再检查 6÷2 等于几？"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

srv_bridge = HTTPServer(("127.0.0.1", 0), FakeServers)
srv_text_backup = HTTPServer(("127.0.0.1", 0), FakeServers)
threading.Thread(target=srv_bridge.serve_forever, daemon=True).start()
threading.Thread(target=srv_text_backup.serve_forever, daemon=True).start()
bridge_port = srv_bridge.server_address[1]
backup_port = srv_text_backup.server_address[1]

try:
    hub = {
        "selected_module": {"LLM": "OpenAILLM"},
        "ASR": {"MacASR": {"base_url": f"http://home-mac.example.invalid:{dead_mac_port}/asr/v1"}},
        "TTS": {"IndexStreamTTS": {"api_url": f"http://home-mac.example.invalid:{dead_mac_port}/tts"}},
        "LLM": {
            "OpenAILLM": {"url": f"http://127.0.0.1:{dead_mac_port}/v1", "api_key": "k-pri", "model_name": "gpt-6.1-terra"},
        },
        "failover": {
            "enabled": True,
            "llm": {"url": f"http://127.0.0.1:{backup_port}/v1", "api_key": "k-bak", "model_name": "deepseek-chat"},
        },
    }
    pathlib.Path(os.environ["TUTOR_HUB_CFG"]).write_text(json.dumps(hub), encoding="utf-8")
    os.chmod(os.environ["TUTOR_HUB_CFG"], 0o600)
    pathlib.Path(os.environ["TUTOR_STUDY_CONFIG"]).write_text(
        json.dumps({"vision_url": f"http://127.0.0.1:{bridge_port}/study/v1"}), encoding="utf-8"
    )
    os.chmod(os.environ["TUTOR_STUDY_CONFIG"], 0o600)
    pathlib.Path(os.environ["TUTOR_STUDY_SECRET"]).write_text(secret_bytes.hex(), encoding="utf-8")
    os.chmod(os.environ["TUTOR_STUDY_SECRET"], 0o600)

    eng = tut.TutorEngine()
    # Patch _is_mac_route so backup_port acts like a remote cloud text backup (never allowed for raw photos!)
    orig_is_mac = eng._is_mac_route
    eng._is_mac_route = lambda u: (f":{backup_port}" not in str(u)) and orig_is_mac(u)

    txt_targets = [t[0] for t in eng._iter_llm_targets("fast", images=False)]
    img_targets = [t[0] for t in eng._iter_llm_targets("fast", images=True)]
    assert f"http://127.0.0.1:{backup_port}/v1" in txt_targets, txt_targets
    assert f"http://127.0.0.1:{backup_port}/v1" not in img_targets, img_targets

    fake_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    img_msgs = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "请帮孩子诊断这道方程草稿"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(fake_jpeg).decode()}},
        ],
    }]

    async def run_case():
        eng.http = aiohttp.ClientSession(trust_env=False)
        try:
            ans = await eng._post_chat_once("fast", img_msgs, timeout_s=15.0)
            assert "6÷2" in ans, ans
            assert len(bridge_reqs) == 1
            assert len(stage2_reqs) == 1
            # CRITICAL PRIVACY INVARIANT: Stage 2 backup LLM receives ONLY pure text transcript, NEVER image_url!
            raw_s2 = json.dumps(stage2_reqs[0], ensure_ascii=False)
            assert "image_url" not in raw_s2 and "data:image" not in raw_s2, raw_s2
            assert "2x + 4 = 10" in raw_s2 and "漏除错误" in raw_s2, raw_s2

            # Now shut down vision_bridge too -> BOTH home Macs offline -> must raise MacOfflineError!
            srv_bridge.shutdown()
            srv_bridge.server_close()
            eng._mac_online_cache = {}
            try:
                await eng._post_chat_once("fast", img_msgs, timeout_s=8.0)
                raise AssertionError("expected MacOfflineError when both Macs offline")
            except tut.MacOfflineError:
                pass
            # Stage 2 backup LLM received ZERO new calls when both Macs were offline!
            assert len(stage2_reqs) == 1
        finally:
            await eng.http.close()

    asyncio.run(run_case())
    print("TUTOR_TWO_STAGE_VISION_OK")
finally:
    with __import__("contextlib").suppress(Exception):
        srv_bridge.shutdown()
    srv_text_backup.shutdown()
'''
        r = subprocess.run(
            [py_bin, '-B', '-c', probe],
            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'TEST_TUTOR_PY': str(tutor_py)},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr + '\n' + r.stdout)
        self.assertIn('TUTOR_TWO_STAGE_VISION_OK', r.stdout)


if __name__ == '__main__':
    unittest.main()
