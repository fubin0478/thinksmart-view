#!/opt/thinksmart-addons/venv/bin/python
"""Regression tests for 6-Month Zero-Maintenance Hardening (2026-12-06)."""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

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


def _load_mod(name: str, path: pathlib.Path):
    for d in (_resolve('/usr/local/bin', 'system/bin'), _resolve('/usr/local/bin', 'kiosk'), path.parent):
        if str(d) not in sys.path:
            sys.path.insert(0, str(d))
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_kiosk_night_funcs():
    kiosk_p = _resolve('/usr/local/bin/thinksmart-kiosk.py', 'kiosk/thinksmart-kiosk.py')
    src = kiosk_p.read_text(encoding='utf-8')
    tree = ast.parse(src)
    wanted_names = {'webkit_web_process_rss_kb', 'night_recycle_verdict'}
    keep = [
        n for n in tree.body
        if (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id.startswith('NIGHT_RECYCLE_') for t in n.targets))
        or (isinstance(n, ast.FunctionDef) and n.name in wanted_names)
    ]
    ns = {'__name__': 'kiosk_night_test', 'os': os}
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(kiosk_p), 'exec'), ns)
    return ns, src


class TestSixMonthHardening(unittest.TestCase):
    def test_01_storage_maint_extended_prune_and_safety(self):
        maint_p = _resolve('/usr/local/sbin/thinksmart-storage-maint', 'system/sbin/thinksmart-storage-maint')
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bks = root / 'backups'
            tmp_d = root / 'tmp'
            jrn_d = root / 'journal'
            hub_tmp = root / 'hub_tmp'
            study_log = root / 'study_log'
            kiosk_cache = root / 'kiosk_cache'
            chat_db = root / 'chat.db'
            for d in (bks, tmp_d, jrn_d, hub_tmp, study_log, kiosk_cache):
                d.mkdir(parents=True)

            now = time.time()
            old_2d = now - 2 * 86400
            old_10d = now - 10 * 86400
            old_200d = now - 200 * 86400
            fresh_1h = now - 3600

            # /tmp targets: stale python tempdir removed; fresh tempdir, thinksmart-*, systemd-private-* kept
            py_stale = tmp_d / 'tmpa1b2c3d4'
            py_stale.mkdir()
            (py_stale / 'part.bin').write_bytes(b'x' * 2048)
            os.utime(py_stale / 'part.bin', (old_2d, old_2d))
            os.utime(py_stale, (old_2d, old_2d))

            py_fresh = tmp_d / 'tmpfresh123'
            py_fresh.mkdir()
            os.utime(py_fresh, (fresh_1h, fresh_1h))

            keep_ts = tmp_d / 'thinksmart-keep-me'
            keep_ts.mkdir()
            os.utime(keep_ts, (old_2d, old_2d))

            keep_sd = tmp_d / 'systemd-private-xyz'
            keep_sd.mkdir()
            os.utime(keep_sd, (old_2d, old_2d))

            # Hub tmp logs: keep latest 3 server.*.log.gz, keep server.log & hotwords-*, drop old misc
            for i in range(5):
                gz = hub_tmp / f'server.2026-12-0{i}_01-00-00.log.gz'
                gz.write_bytes(b'z' * 1024)
                t_gz = now - (10 - i) * 3600
                os.utime(gz, (t_gz, t_gz))
            (hub_tmp / 'server.log').write_text('active\n', encoding='utf-8')
            os.utime(hub_tmp / 'server.log', (old_10d, old_10d))
            (hub_tmp / 'hotwords-abc123.txt').write_text('hi\n', encoding='utf-8')
            os.utime(hub_tmp / 'hotwords-abc123.txt', (old_10d, old_10d))
            misc_old = hub_tmp / 'orphan.tmp'
            misc_old.write_bytes(b'm' * 512)
            os.utime(misc_old, (old_10d, old_10d))

            # Study daily logs: remove >180d, keep recent
            old_study = study_log / '2025-01-01.jsonl'
            old_study.write_text('{"x":1}\n', encoding='utf-8')
            os.utime(old_study, (old_200d, old_200d))
            new_study = study_log / '2026-12-05.jsonl'
            new_study.write_text('{"x":2}\n', encoding='utf-8')

            # Hub chat.db over custom threshold (64 KB)
            con = sqlite3.connect(str(chat_db))
            con.execute(
                'CREATE TABLE messages ('
                'id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT NOT NULL, model TEXT NOT NULL, '
                'role TEXT NOT NULL, content TEXT, tool_calls TEXT, tool_call_id TEXT, created REAL NOT NULL)'
            )
            con.execute('PRAGMA journal_mode=WAL')
            rows = [('dev1', 'm1', 'user', 'A' * 300, None, None, float(i)) for i in range(400)]
            con.executemany(
                'INSERT INTO messages (device, model, role, content, tool_calls, tool_call_id, created) VALUES (?,?,?,?,?,?,?)',
                rows,
            )
            con.commit()
            con.close()

            # WebKit cache over custom threshold (64 KB): keep hsts-storage.sqlite untouched
            wk = kiosk_cache / 'WebKitCache' / 'sub'
            cs = kiosk_cache / 'CacheStorage'
            wk.mkdir(parents=True)
            cs.mkdir(parents=True)
            hsts = kiosk_cache / 'hsts-storage.sqlite'
            hsts.write_bytes(b'H' * 4096)
            os.utime(hsts, (old_10d, old_10d))
            for idx in range(5):
                f1 = wk / f'obj_{idx}.bin'
                f1.write_bytes(b'W' * 16384)
                os.utime(f1, (old_10d, old_10d))
            f2 = cs / 'fresh.bin'
            f2.write_bytes(b'C' * 4096)

            env = {
                **os.environ,
                'PYTHONDONTWRITEBYTECODE': '1',
                'TS_BACKUPS_DIR': str(bks),
                'TS_SYNC_TMP_DIR': str(tmp_d),
                'TS_JOURNAL_DIR': str(jrn_d),
                'TS_HUB_TMP_DIR': str(hub_tmp),
                'TS_STUDY_LOG_DIR': str(study_log),
                'TS_HUB_CHAT_DB': str(chat_db),
                'TS_HUB_CHAT_DB_MAX_BYTES': '65536',
                'TS_HUB_CHAT_KEEP_ROWS': '120',
                'TS_KIOSK_CACHE_DIR': str(kiosk_cache),
                'TS_KIOSK_CACHE_MAX_BYTES': '65536',
                'TS_SKIP_JOURNALCTL': '1',
            }
            res = subprocess.run([sys.executable, '-B', str(maint_p), 'prune'], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout.strip())
            self.assertTrue(out['ok'])
            self.assertEqual(out['removed_tmp'], 1)
            self.assertFalse(py_stale.exists())
            self.assertTrue(py_fresh.exists())
            self.assertTrue(keep_ts.exists())
            self.assertTrue(keep_sd.exists())

            self.assertEqual(out['removed_hub_logs'], 3)  # 2 rotated gz + 1 orphan.tmp
            self.assertTrue((hub_tmp / 'server.log').is_file())
            self.assertTrue((hub_tmp / 'hotwords-abc123.txt').is_file())
            self.assertFalse(misc_old.exists())
            self.assertEqual(len(list(hub_tmp.glob('server.*.log.gz'))), 3)

            self.assertEqual(out['removed_study_logs'], 1)
            self.assertFalse(old_study.exists())
            self.assertTrue(new_study.exists())

            self.assertTrue(out['trimmed_chat_db'])
            con2 = sqlite3.connect(str(chat_db))
            cnt = con2.execute('SELECT COUNT(*) FROM messages').fetchone()[0]
            con2.close()
            self.assertEqual(cnt, 120)

            self.assertEqual(out['removed_kiosk_cache'], 5)
            self.assertTrue(hsts.is_file())
            self.assertTrue(f2.is_file())

    def test_02_weekly_storage_timer_units_and_deploy_wiring(self):
        svc = _resolve('/etc/systemd/system/thinksmart-storage-maint.service', 'configs/systemd-system/thinksmart-storage-maint.service').read_text('utf-8')
        tmr = _resolve('/etc/systemd/system/thinksmart-storage-maint.timer', 'configs/systemd-system/thinksmart-storage-maint.timer').read_text('utf-8')
        self.assertIn('ExecStart=/usr/local/sbin/thinksmart-storage-maint prune', svc)
        self.assertIn('PrivateTmp=no', svc)
        self.assertIn('Persistent=true', tmr)
        self.assertIn('WantedBy=timers.target', tmr)
        if IS_REPO and REPO_ROOT is not None:
            sync_src = (REPO_ROOT / 'tools/sync_device.py').read_text('utf-8')
            inst_src = (DEV_DIR / 'install.sh').read_text('utf-8')
            self.assertIn('thinksmart-storage-maint.timer', sync_src)
            self.assertIn('thinksmart-storage-maint.timer', inst_src)

    def test_03_kiosk_night_recycle_proc_scan_and_verdict(self):
        ns, kiosk_src = _load_kiosk_night_funcs()
        verdict = ns['night_recycle_verdict']
        rss_scan = ns['webkit_web_process_rss_kb']

        # Do not touch HomeSelfCheck constants or wiring invariants
        self.assertNotIn('HOME_NIGHT', kiosk_src)
        self.assertIn('GLib.timeout_add_seconds(NIGHT_RECYCLE_CHECK_SECONDS, night_recycle_tick)', kiosk_src)

        base = {
            'hm': (4, 15),
            'paused': True,
            'brightness': 10,
            'welcome': False,
            'busy_flags': False,
            'touch_idle': 2400.0,
            'recycle_gap': 90000.0,
            'pid': 1234,
            'rss_kb': 430 * 1024,
            'limit_kb': 420 * 1024,
        }
        self.assertTrue(verdict(base))
        self.assertFalse(verdict(dict(base, hm=(2, 55))))
        self.assertFalse(verdict(dict(base, hm=(5, 0))))
        self.assertFalse(verdict(dict(base, paused=False)))
        self.assertFalse(verdict(dict(base, brightness=1800)))
        self.assertFalse(verdict(dict(base, brightness=None)))
        self.assertFalse(verdict(dict(base, welcome=True)))
        self.assertFalse(verdict(dict(base, busy_flags=True)))
        self.assertFalse(verdict(dict(base, touch_idle=600.0)))
        self.assertFalse(verdict(dict(base, recycle_gap=3600.0)))
        self.assertFalse(verdict(dict(base, pid=0)))
        self.assertFalse(verdict(dict(base, rss_kb=300 * 1024)))

        with tempfile.TemporaryDirectory() as proc:
            def put(pid, comm, st, ppid, rss_kb=None):
                pdir = pathlib.Path(proc) / str(pid)
                pdir.mkdir(parents=True)
                (pdir / 'stat').write_text(f'{pid} ({comm}) {st} {ppid} 1 1 0 -1\n', encoding='utf-8')
                if rss_kb is not None:
                    (pdir / 'status').write_text(f'Name:\t{comm}\nVmRSS:\t{rss_kb:8d} kB\n', encoding='utf-8')

            put(42, 'thinksmart-kios', 'S', 1, 2000)
            put(101, 'WebKitWebProces', 'T', 42, 310000)
            put(102, 'WebKitWebProces', 'Z', 42, 999999)  # zombie ignored
            put(103, 'WebKitWebProces', 'T', 99, 888888)  # different parent ignored
            put(104, 'WebKitWebProces', 'T', 42, 460000)
            self.assertEqual(rss_scan(parent=42, proc=proc), (104, 460000))
            self.assertEqual(rss_scan(parent=7, proc=proc), (0, 0))

    def test_04_idle_blanker_recycle_window_flag(self):
        ib_path = _resolve('/usr/local/bin/idle-blanker.py', 'kiosk/idle-blanker.py')
        ib_src = ib_path.read_text('utf-8')
        self.assertIn('kiosk_recycle_active', ib_src)
        self.assertIn('set_blank_render_paused(not kiosk_recycle_active())', ib_src)
        ib = _load_mod('r27_ib', ib_path)
        with tempfile.TemporaryDirectory() as td:
            fp = pathlib.Path(td) / 'thinksmart-kiosk-recycle'
            now = 1796500000.0
            self.assertFalse(ib.kiosk_recycle_active(now=now, flag_path=fp))
            fp.write_text(json.dumps({'until': now + 20.0}), encoding='utf-8')
            self.assertTrue(ib.kiosk_recycle_active(now=now, flag_path=fp))
            self.assertFalse(ib.kiosk_recycle_active(now=now + 25.0, flag_path=fp))
            # Corrupt/unbounded future values beyond 60s must be rejected
            fp.write_text(json.dumps({'until': now + 3600.0}), encoding='utf-8')
            self.assertFalse(ib.kiosk_recycle_active(now=now, flag_path=fp))
            # Zero-arg default clock call matches current wall clock cleanly
            fp.write_text(json.dumps({'until': time.time() + 20.0}), encoding='utf-8')
            self.assertTrue(ib.kiosk_recycle_active(flag_path=fp))

    def test_05_admin_residency_and_idle_compaction(self):
        adm_path = _resolve('/usr/local/bin/thinksmart-admin.py', 'admin/thinksmart-admin.py')
        adm_src = adm_path.read_text('utf-8')
        adm_svc = _resolve('/etc/systemd/system/thinksmart-admin.service', 'configs/systemd-system/thinksmart-admin.service').read_text('utf-8')
        # Socket-activated idle auto-sleep (600s) with periodic deep trim while active
        self.assertIn('ADMIN_IDLE_EXIT_SEC=300', adm_svc)      # r109
        self.assertIn("_STORAGE_CACHE['data'] = None", adm_src)
        self.assertIn('idle_elapsed >= 900.0', adm_src)
        self.assertIn('admin.auth.purge_expired', adm_src)
        if HAS_AIOHTTP:
            adm = _load_mod('r27_adm', adm_path)
            with tempfile.TemporaryDirectory() as td:
                auth = adm.Auth(pathlib.Path(td))
                now = int(time.time())
                auth._sess = {
                    'expired': {'created': now - 90000, 'seen': now - 90000, 'ttl': 3600},
                    'active': {'created': now - 10, 'seen': now - 10, 'ttl': 3600},
                    'bad': 'corrupt',
                }
                auth._save()
                purged = auth.purge_expired(now=now)
                self.assertEqual(purged, 2)
                self.assertIsNone(auth.check('does-not-exist'))
                self.assertEqual(list(auth._sess.keys()), ['active'])


if __name__ == '__main__':
    unittest.main()
