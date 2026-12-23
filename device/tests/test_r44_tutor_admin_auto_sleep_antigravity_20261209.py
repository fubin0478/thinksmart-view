#!/opt/thinksmart-addons/venv/bin/python
"""Regression tests for R44: Socket-activated auto-sleep for AI Tutor & Web Admin (2026-12-09)."""
from __future__ import annotations

import ast
import asyncio
import contextlib
import pathlib
import signal
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.dont_write_bytecode = True

HERE = pathlib.Path(__file__).resolve().parent
IS_REPO = (HERE.parent / "home" / "thinksmart-home.py").is_file()
DEV_DIR = HERE.parent if IS_REPO else None


def _resolve(installed: str, repo_rel: str) -> pathlib.Path:
    if IS_REPO and DEV_DIR is not None:
        p = DEV_DIR / repo_rel
        if p.exists():
            return p
    return pathlib.Path(installed)

def _compile_server(path, name):
    source = ast.parse(path.read_text(encoding="utf-8"))
    server = next(node for node in source.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
    return compile(ast.Module(body=[server], type_ignores=[]), str(path), "exec")


class TestTutorAdminAutoSleep(unittest.TestCase):
    def test_01_systemd_units_use_300s_idle_exit_and_socket_only_activation(self):
        tut_svc = _resolve(
            "/etc/systemd/system/thinksmart-tutor.service",
            "configs/systemd-system/thinksmart-tutor.service",
        ).read_text(encoding="utf-8")
        tut_sock = _resolve(
            "/etc/systemd/system/thinksmart-tutor.socket",
            "configs/systemd-system/thinksmart-tutor.socket",
        ).read_text(encoding="utf-8")
        adm_svc = _resolve(
            "/etc/systemd/system/thinksmart-admin.service",
            "configs/systemd-system/thinksmart-admin.service",
        ).read_text(encoding="utf-8")
        adm_sock = _resolve(
            "/etc/systemd/system/thinksmart-admin.socket",
            "configs/systemd-system/thinksmart-admin.socket",
        ).read_text(encoding="utf-8")

        self.assertIn("TUTOR_IDLE_EXIT_SEC=600", tut_svc)      # r109: with its page (was 1200)
        self.assertIn("Restart=on-failure", tut_svc)
        self.assertNotIn("WantedBy=multi-user.target", tut_svc)
        self.assertIn("ListenStream=127.0.0.1:8096", tut_sock)
        self.assertIn("WantedBy=sockets.target", tut_sock)

        self.assertIn("ADMIN_IDLE_EXIT_SEC=300", adm_svc)      # r109: waking takes 1.8 s now (was 600)
        self.assertIn("Restart=on-failure", adm_svc)
        self.assertNotIn("WantedBy=multi-user.target", adm_svc)
        self.assertIn("ListenStream=127.0.0.1:8097", adm_sock)
        self.assertIn("WantedBy=sockets.target", adm_sock)

    def test_02_overlay_skips_boot_tutor_prewarm_and_enables_10min_evict(self):
        ov_js = _resolve(
            "/usr/local/share/thinksmart-monitor/home_overlay.js",
            "monitor/web/home_overlay.js",
        ).read_text(encoding="utf-8")
        self.assertNotIn("prewarmSub('http://127.0.0.1:8096/'", ov_js)
        self.assertIn("if (!entry || entry.port !== '8096' || window.__tsAllowSubEvict === false) return;", ov_js)
        self.assertIn("}, 600000));", ov_js)

    def test_03_installer_enables_sockets_and_disables_resident_boot_services(self):
        if not IS_REPO or DEV_DIR is None:
            return
        inst = (DEV_DIR / "install.sh").read_text(encoding="utf-8")
        self.assertIn("thinksmart-admin.socket thinksmart-tutor.socket", inst)
        self.assertIn("systemctl disable thinksmart-admin.service thinksmart-tutor.service", inst)

    def test_04_daemons_implement_socket_activation_busy_guards_and_idle_exit(self):
        tut_src = _resolve("/usr/local/bin/thinksmart-tutor.py", "tutor/thinksmart-tutor.py").read_text(encoding="utf-8")
        adm_src = _resolve("/usr/local/bin/thinksmart-admin.py", "admin/thinksmart-admin.py").read_text(encoding="utf-8")

        # Keep test_r8 defaults intact while honoring systemd env overrides
        self.assertIn("os.environ.get('TUTOR_IDLE_EXIT_SEC', '420')", tut_src)
        self.assertIn("def _tutor_busy(eng: TutorEngine) -> bool:", tut_src)
        self.assertIn("eng.recorder.is_recording", tut_src)
        self.assertIn("eng.camera._stream_proc is not None", tut_src)
        self.assertIn("await asyncio.to_thread(_save_tutor_active_pref, eng)", tut_src)
        self.assertIn("LISTEN_FDS", tut_src)

        self.assertIn("os.environ.get('ADMIN_IDLE_EXIT_SEC', '300')", adm_src)
        self.assertIn("def _admin_busy(admin: Admin) -> bool:", adm_src)
        self.assertIn("bool(admin.open_ws)", adm_src)
        self.assertIn("bool(admin.open_clash_reqs)", adm_src)
        self.assertIn("await loop.run_in_executor(None, admin.auth.purge_expired)", adm_src)
        self.assertIn("LISTEN_FDS", adm_src)

    def test_tutor_idles_from_last_request_and_saves_active_lesson_once(self):
        path = _resolve("/usr/local/bin/thinksmart-tutor.py", "tutor/thinksmart-tutor.py")
        setup = _compile_server(path, "_serve_tutor")

        async def idle_with_busy_period(busy_until):
            now = 0.0
            eng = SimpleNamespace(last_active_mono=0.0)
            saves = []
            runner = SimpleNamespace(setup=AsyncMock(), cleanup=AsyncMock())
            site = SimpleNamespace(start=AsyncMock())
            loop = SimpleNamespace(add_signal_handler=Mock())

            async def advance(seconds):
                nonlocal now
                now += seconds
                await asyncio.sleep(0)

            scope = {
                "_systemd_listen_socket": object, "make_app": lambda: {"engine": eng},
                "_TUTOR_ENGINE_KEY": "engine",
                "web": SimpleNamespace(AppRunner=Mock(return_value=runner), SockSite=Mock(return_value=site)),
                "asyncio": SimpleNamespace(Event=asyncio.Event, get_running_loop=lambda: loop,
                                           create_task=asyncio.create_task, sleep=advance, to_thread=asyncio.to_thread,
                                           CancelledError=asyncio.CancelledError),
                "time": SimpleNamespace(monotonic=lambda: now), "signal": signal, "contextlib": contextlib,
                "os": SimpleNamespace(environ={"TUTOR_IDLE_EXIT_SEC": "1200"}),
                "logging": Mock(), "_tutor_busy": lambda _: now < busy_until,
                "_save_tutor_active_pref": lambda _: saves.append(now),
            }
            exec(setup, scope)
            await asyncio.wait_for(scope["_serve_tutor"](), 2)
            runner.cleanup.assert_awaited_once()
            return now, saves

        for busy_until, expected_exit in ((600.0, 1200.0), (1350.0, 1350.0)):
            with self.subTest(busy_until=busy_until):
                self.assertEqual(asyncio.run(idle_with_busy_period(busy_until)), (expected_exit, [expected_exit]))

    def test_admin_rechecks_activity_after_expiring_sessions(self):
        path = _resolve("/usr/local/bin/thinksmart-admin.py", "admin/thinksmart-admin.py")
        setup = _compile_server(path, "_serve_admin")

        async def serve():
            now = 0.0
            purges = []
            admin = SimpleNamespace(last_active_mono=0.0, auth=SimpleNamespace(purge_expired=Mock()))
            runner = SimpleNamespace(setup=AsyncMock(), cleanup=AsyncMock())
            site = SimpleNamespace(start=AsyncMock())

            async def advance(seconds):
                nonlocal now
                now += seconds
                await asyncio.sleep(0)

            async def purge(_executor, callback):
                callback()
                purges.append(now)
                if len(purges) == 1:
                    admin.last_active_mono = now  # a new request completes during the purge
                await asyncio.sleep(0)

            loop = SimpleNamespace(add_signal_handler=Mock(), run_in_executor=purge)
            scope = {
                "_systemd_listen_socket": object, "make_app": Mock(),
                "web": SimpleNamespace(AppRunner=Mock(return_value=runner), SockSite=Mock(return_value=site)),
                "asyncio": SimpleNamespace(Event=asyncio.Event, get_running_loop=lambda: loop,
                                           create_task=asyncio.create_task, sleep=advance,
                                           CancelledError=asyncio.CancelledError),
                "time": SimpleNamespace(monotonic=lambda: now), "signal": signal, "contextlib": contextlib,
                "os": SimpleNamespace(environ={"ADMIN_IDLE_EXIT_SEC": "600"}), "log": Mock(),
                "_admin_busy": lambda _: False, "Admin": type(admin),
            }
            exec(setup, scope)
            await asyncio.wait_for(scope["_serve_admin"](admin), 2)
            runner.cleanup.assert_awaited_once()
            return purges

        self.assertEqual(asyncio.run(serve()), [600.0, 1200.0])


if __name__ == "__main__":
    unittest.main()
