#!/opt/thinksmart-addons/venv/bin/python
"""Regression tests for Long-Run Smoothness & Zero-Leak Hardening (2026-12-06)."""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

HERE = pathlib.Path(__file__).resolve().parent
IS_REPO = (HERE.parent / 'home' / 'thinksmart-home.py').is_file()
DEV_DIR = HERE.parent if IS_REPO else None
REPO_ROOT = DEV_DIR.parent if IS_REPO else None

try:
    import aiohttp  # noqa: F401
    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False


def _resolve(installed: str, repo_rel: str) -> pathlib.Path:
    if IS_REPO and DEV_DIR is not None:
        p = DEV_DIR / repo_rel
        if p.exists():
            return p
    return pathlib.Path(installed)


def _load_mod(name: str, path: pathlib.Path, extra_dirs: tuple[pathlib.Path, ...] = ()):
    for d in (*extra_dirs, _resolve('/usr/local/bin', 'system/bin'), _resolve('/usr/local/bin', 'kiosk'), path.parent):
        if str(d) not in sys.path:
            sys.path.insert(0, str(d))
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        loader = importlib.machinery.SourceFileLoader(name, str(path))
        spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestLongRunSmoothness(unittest.TestCase):
    def test_01_aec_split_brain_mutual_exclusion_and_single_client(self):
        bridge_p = _resolve('/usr/local/lib/thinksmart-aec-bridge/sitecustomize.py', 'xiaozhi-client/thinksmart_client/bridge.py')
        bridge_src = bridge_p.read_text('utf-8')
        self.assertIn("nb = sys.modules.get('thinksmart_client.bridge')", bridge_src)
        self.assertIn("sc = sys.modules.get('sitecustomize')", bridge_src)

        qq_src = _resolve('/usr/local/bin/thinksmart-qqmusic.py', 'qqmusic/thinksmart-qqmusic.py').read_text('utf-8')
        self.assertIn('while len(engine.aec_clients) >= 1:', qq_src)
        self.assertNotIn('while len(engine.aec_clients) >= 2:', qq_src)

        if IS_REPO and DEV_DIR is not None:
            inst_src = (DEV_DIR / 'install.sh').read_text('utf-8')
            self.assertIn('rm -f /etc/systemd/system/thinksmart-client.service.d/aec-bridge.conf', inst_src)

        # Runtime check: native install_native disables any separate sitecustomize instance
        fake_sc = types.SimpleNamespace(_disabled=threading.Event())
        m = _load_mod('r28_bridge_test', bridge_p)
        fake_audio = types.SimpleNamespace(Player=types.SimpleNamespace(_NATIVE_MUSIC_MIX=True))
        fake_mcp = types.SimpleNamespace(TOOLS=[], handle=lambda *_a, **_k: None)
        fake_app = types.SimpleNamespace(Client=types.SimpleNamespace(_hold_speaker=lambda *_a: None, _release_speaker=lambda *_a: None))
        with mock.patch.dict(sys.modules, {'sitecustomize': fake_sc}), \
             mock.patch.object(m.threading, 'Thread'), \
             mock.patch.object(m.threading, 'Timer'), \
             mock.patch.object(m, '_write_status'):
            m.install_native(fake_audio, fake_mcp, fake_app)
        self.assertTrue(fake_sc._disabled.is_set())

    def test_02_chat_db_unconditional_hard_cap_and_vacuum(self):
        ch_p = _resolve(
            '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/agent/chat_history.py',
            'xiaozhi-hub/main/xiaozhi-server/core/agent/chat_history.py',
        )
        ch_src = ch_p.read_text('utf-8')
        self.assertIn('limit=SUMMARY_BATCH + max(int(cfg["max_messages"]) * 2, 60)', ch_src)
        self.assertIn('hard_cap = max(int(cfg.get("retain_messages", 300)) * 4, int(cfg["display_limit"]) * 4, 1200)', ch_src)
        self.assertIn('db().prune_old(device, key[1], keep_recent=hard_cap, max_id=None)', ch_src)
        self.assertIn('c.execute("VACUUM")', ch_src)

        maint_p = _resolve('/usr/local/sbin/thinksmart-storage-maint', 'system/sbin/thinksmart-storage-maint')
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bks, tmp_d, jrn_d = root / 'b', root / 't', root / 'j'
            for d in (bks, tmp_d, jrn_d):
                d.mkdir()
            db_p = root / 'chat.db'
            con = sqlite3.connect(str(db_p))
            con.execute(
                'CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT NOT NULL, '
                'model TEXT NOT NULL, role TEXT NOT NULL, content TEXT, tool_calls TEXT, tool_call_id TEXT, created REAL NOT NULL)'
            )
            con.execute('PRAGMA journal_mode=WAL')
            con.executemany(
                'INSERT INTO messages (device, model, role, content, tool_calls, tool_call_id, created) VALUES (?,?,?,?,?,?,?)',
                [('d1', 'm1', 'user', 'Z' * 1500, None, None, float(i)) for i in range(600)],
            )
            con.commit()
            con.close()
            size_before = db_p.stat().st_size

            env = {
                **os.environ,
                'PYTHONDONTWRITEBYTECODE': '1',
                'TS_BACKUPS_DIR': str(bks),
                'TS_SYNC_TMP_DIR': str(tmp_d),
                'TS_JOURNAL_DIR': str(jrn_d),
                'TS_HUB_CHAT_DB': str(db_p),
                'TS_HUB_CHAT_DB_MAX_BYTES': '65536',
                'TS_HUB_CHAT_KEEP_ROWS': '100',
                'TS_SKIP_JOURNALCTL': '1',
            }
            r = subprocess.run([sys.executable, '-B', str(maint_p), 'prune'], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout.strip())
            self.assertTrue(out['trimmed_chat_db'])
            self.assertLess(db_p.stat().st_size, size_before * 0.5)

    def test_03_asyncio_offload_for_hub_chat_sync_and_client_brightness(self):
        conn_src = _resolve(
            '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/connection.py',
            'xiaozhi-hub/main/xiaozhi-server/core/connection.py',
        ).read_text('utf-8')
        self.assertIn('await asyncio.to_thread(chat_history.sync_all, self)', conn_src)

        cn_src = _resolve(
            '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/agent/call_names.py',
            'xiaozhi-hub/main/xiaozhi-server/core/agent/call_names.py',
        ).read_text('utf-8')
        self.assertGreaterEqual(cn_src.count('await asyncio.to_thread(chat_history.sync, conn)'), 2)

        app_src = _resolve(
            '/opt/thinksmart/client/1.0.0-self/thinksmart_client/app.py',
            'xiaozhi-client/thinksmart_client/app.py',
        ).read_text('utf-8')
        self.assertIn('await asyncio.to_thread(self.display.save', app_src)

        web_src = _resolve(
            '/opt/thinksmart/client/1.0.0-self/thinksmart_client/web.py',
            'xiaozhi-client/thinksmart_client/web.py',
        ).read_text('utf-8')
        self.assertIn("if getattr(client, 'display', None) is not display:", web_src)

        disp_src = _resolve('/usr/local/bin/thinksmart_display.py', 'kiosk/thinksmart_display.py').read_text('utf-8')
        self.assertIn("await asyncio.to_thread(self.save, {'auto': True, 'anchor': b})", disp_src)
        self.assertIn("await asyncio.to_thread(self.save, {'auto': False})", disp_src)

    def test_04_storage_maint_timeout_alignment_and_import_job_release(self):
        worker_unit = _resolve(
            '/etc/systemd/system/thinksmart-storage-maint@.service',
            'configs/systemd-system/thinksmart-storage-maint@.service',
        ).read_text('utf-8')
        self.assertIn('TimeoutStartSec=45', worker_unit)

        adm_p = _resolve('/usr/local/bin/thinksmart-admin.py', 'admin/thinksmart-admin.py')
        adm_src = adm_p.read_text('utf-8')
        self.assertIn('await asyncio.wait_for(_rd.read(8192), timeout=40.0)', adm_src)
        self.assertIn('out_b, _ = await _communicate_bounded(proc, None, 12.0)', adm_src)

        if HAS_AIOHTTP:
            adm = _load_mod('r28_adm', adm_p)
            with tempfile.TemporaryDirectory() as td:
                dest = pathlib.Path(td)
                src = dest / 'src_empty.mp3'
                job = adm.ImportJob([(src, 'missing.mp3', 100)] * 5, threading.Lock())
                with mock.patch.object(adm, 'MUSIC_LOCAL', dest):
                    job.run()
                self.assertEqual(job.items, ())
                self.assertEqual(job.imported, [])
                self.assertEqual(job.skipped, [])
                pub = job.public()
                self.assertEqual(pub['failed_count'], 5)

    def test_05_webkit_deferred_dom_and_fasttap_blur_cleanup(self):
        ov_js = _resolve(
            '/usr/local/share/thinksmart-monitor/home_overlay.js',
            'monitor/web/home_overlay.js',
        ).read_text('utf-8')
        self.assertIn('deferredBotDecs', ov_js)
        self.assertIn('if (!k || !k.isConnected) deferredBotDecs.delete(k);', ov_js)

        st_js = _resolve(
            '/usr/local/share/thinksmart-home/study_tools.js',
            'home/web/study_tools.js',
        ).read_text('utf-8')
        self.assertIn('let activeFastTapRel = null;', st_js)
        self.assertEqual(st_js.count("window.addEventListener('blur'"), 1)

    def test_06_kiosk_settings_watchdog_and_maint_live_network_proc_guard(self):
        ksrc = _resolve('/usr/local/bin/thinksmart-kiosk.py', 'kiosk/thinksmart-kiosk.py').read_text('utf-8')
        # 2026-12-09 Claude r29: the AppCache setter is a deprecated no-op in this WebKitGTK (a DeprecationWarning at
        # every kiosk start); it was taken out again, as test_round1_deep_audit_antigravity_20261206 test_02 expects.
        self.assertNotIn('set_enable_offline_web_application_cache', ksrc)
        self.assertIn('manager.clear(dt.DISK_CACHE, 0, None, None, None)', ksrc)
        self.assertIn('GLib.timeout_add_seconds(60, hung_watchdog_tick)', ksrc)
        self.assertIn('GLib.timeout_add_seconds(6, _ensure_old_web_gone)', ksrc)

        maint = _load_mod(
            'r28_maint',
            _resolve('/usr/local/sbin/thinksmart-storage-maint', 'system/sbin/thinksmart-storage-maint'),
        )
        with tempfile.TemporaryDirectory() as proc:
            pdir = pathlib.Path(proc) / '12345'
            pdir.mkdir()
            (pdir / 'comm').write_text('WebKitNetworkPr\n', encoding='utf-8')
            self.assertTrue(maint._webkit_network_process_running(proc=proc))
            self.assertFalse(maint._webkit_network_process_running(proc=str(pathlib.Path(proc) / 'missing')))

    def test_07_wake_daemons_write_backlight_before_resume_and_notify_preview(self):
        for tag, rel, inst in (
            ('px', 'system/bin/vcnl4200-proximity-daemon.py', '/usr/local/bin/vcnl4200-proximity-daemon.py'),
            ('sw', 'system/bin/screen-wake-daemon.py', '/usr/local/bin/screen-wake-daemon.py'),
        ):
            mod = _load_mod(f'r28_{tag}', _resolve(inst, rel))
            with tempfile.TemporaryDirectory() as td:
                root = pathlib.Path(td)
                bl = root / 'brightness'
                bl.write_text('10\n', encoding='utf-8')
                mod.HINT_PATH = root / 'thinksmart-screen.json'
                mod.MODE_PATH = root / 'display.json'
                mod.USER_BRIGHTNESS_PATH = root / 'ub'
                mod.LEGACY_USER_BRIGHTNESS_PATH = root / 'ub_old'
                mod.NIGHT_VIEW_PATH = root / 'nv'
                mod.SUNRISE_PATH = root / 'sr'
                mod.NIGHT_TEST = False
                order = []
                sock_msgs = []

                class FakeSock:
                    def __enter__(self): return self
                    def __exit__(self, *_a): return False
                    def setblocking(self, _v): pass
                    def sendto(self, data, addr): sock_msgs.append((data, addr))

                if tag == 'px':
                    mod.BACKLIGHT_PATH = str(bl)
                    px_obj = mod.ProximitySensor()
                    with mock.patch.object(mod, 'read_wake_brightness', return_value=2400), \
                         mock.patch.object(mod, 'resume_webkit_if_idle', side_effect=lambda: order.append(('resume', bl.read_text().strip()))), \
                         mock.patch.object(mod.socket, 'socket', return_value=FakeSock()):
                        self.assertTrue(px_obj.trigger_wake())
                else:
                    mod.last_wake = None
                    with mock.patch.object(mod, 'screen_is_off', return_value=True), \
                         mock.patch.object(mod, 'read_wake_brightness', return_value=2400), \
                         mock.patch.object(mod, 'write_brightness', side_effect=lambda v: (bl.write_text(f'{v}\n'), order.append(('bl', str(v))), True)[2]), \
                         mock.patch.object(mod, 'resume_webkit_if_idle', side_effect=lambda: order.append(('resume', bl.read_text().strip()))), \
                         mock.patch.object(mod, 'drm_state', return_value='On'), \
                         mock.patch.object(mod.socket, 'socket', return_value=FakeSock()):
                        self.assertTrue(mod.wake_display('test'))

                self.assertEqual(order[-1], ('resume', '2400'))
                self.assertEqual(len(sock_msgs), 1)
                self.assertEqual(json.loads(sock_msgs[0][0].decode()), {'wake': True, 'by': 'near' if tag == 'px' else 'motion'})

    def test_08_tutor_hidden_motion_pause_and_frozen_cam_release(self):
        tut_ui = _resolve('/usr/local/share/thinksmart-tutor/index.html', 'tutor/web/index.html').read_text('utf-8')
        self.assertIn('body.motion-paused *', tut_ui)
        self.assertIn("document.body.classList.toggle('motion-paused'", tut_ui)
        self.assertIn('scheduleFrozenCamBgRelease()', tut_ui)
        self.assertIn('restoreFrozenCamPreview()', tut_ui)
        self.assertIn('/api/tutor/camera/frame.jpg?raw=1&after=-1', tut_ui)


if __name__ == '__main__':
    unittest.main()
