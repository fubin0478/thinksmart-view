#!/opt/thinksmart/client/current/.venv/bin/python
"""r71 (Antigravity, 2026-12-16): Resilience against wedged Qualcomm MSM8953 ADSP / audio stalls.

Live diagnosis on a ThinkSmart View with wedged qcom-q6afe / pcm0p showed four compounding software
bugs that turned an ADSP audio freeze into a ~20s white-screen desktop reload loop, impossible
screen-off, pipewire-pulse SIGSEGV crashes, and ~1.5 GB/day journal writes:

1. Client.start() called Screen.release() with activity=True, bumping seq in thinksmart-screen.json
   every restart and resetting idle-blanker so the screen could never enter screensaver or turn off.
2. web._current_build() prefixed the process-start timestamp BUILD onto the v2 asset hash, forcing
   app.js to call location.reload() (white flash + desktop teardown) on every backend restart even
   when frontend files were unchanged.
3. Client._ticker() unconditionally called os._exit(1) on audio.stalled(), creating an infinite 20s
   crash-loop when ADSP is wedged until reboot.
4. thinksmart-mic exited after 5 fast arecord failures, causing systemd RestartSec=1 to repeatedly
   unload/reload PipeWire module-pipe-source (triggering pipewire-pulse SIGSEGV and flooding logs).
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
CLIENT_ROOT = (
    (DEV_DIR / 'xiaozhi-client') if IS_REPO
    else (Path('/opt/thinksmart/client/1.0.0-self') if Path('/opt/thinksmart/client/1.0.0-self').is_dir()
          else Path('/opt/thinksmart/client/current'))
)

for _p in (str(SYS_BIN), str(CLIENT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _install_client_stubs_if_needed() -> None:
    """Allow importing thinksmart_client.{app,web,device} on minimal host Pythons (e.g. macOS)."""
    if 'numpy' not in sys.modules:
        try:
            import numpy  # noqa: F401
        except ImportError:
            np_mod = types.ModuleType('numpy')
            np_mod.float32 = float
            np_mod.int16 = int
            np_mod.int32 = int
            np_mod.ndarray = tuple
            np_mod.zeros = lambda *a, **k: [0.0] * (a[0] if a and isinstance(a[0], int) else 4)
            np_mod.frombuffer = lambda *a, **k: []
            sys.modules['numpy'] = np_mod
    if 'aiohttp' not in sys.modules:
        try:
            import aiohttp  # noqa: F401
        except ImportError:
            aio_mod = types.ModuleType('aiohttp')
            web_mod = types.ModuleType('aiohttp.web')
            web_mod.Response = object
            web_mod.StreamResponse = object
            web_mod.Application = object
            web_mod.HTTPNotFound = RuntimeError
            web_mod.json_response = lambda data, **kw: (data, kw)
            aio_mod.web = web_mod
            sys.modules['aiohttp'] = aio_mod
            sys.modules['aiohttp.web'] = web_mod
    for dep in ('sounddevice', 'soxr', 'sherpa_onnx', 'opuslib'):
        if dep not in sys.modules:
            try:
                __import__(dep)
            except ImportError:
                sys.modules[dep] = types.ModuleType(dep)
    if 'websockets.asyncio.client' not in sys.modules:
        try:
            from websockets.asyncio.client import connect as _ws_connect  # noqa: F401
        except ImportError:
            ws_mod = types.ModuleType('websockets')
            ws_mod.__path__ = []
            ws_async = types.ModuleType('websockets.asyncio')
            ws_async.__path__ = []
            ws_cli = types.ModuleType('websockets.asyncio.client')
            ws_cli.connect = lambda *a, **k: None
            ws_exc = types.ModuleType('websockets.exceptions')
            ws_exc.ConnectionClosed = type('ConnectionClosed', (Exception,), {})
            ws_mod.asyncio = ws_async
            ws_mod.exceptions = ws_exc
            ws_async.client = ws_cli
            sys.modules['websockets'] = ws_mod
            sys.modules['websockets.asyncio'] = ws_async
            sys.modules['websockets.asyncio.client'] = ws_cli
            sys.modules['websockets.exceptions'] = ws_exc
    if 'thinksmart_client.aec' not in sys.modules:
        try:
            import thinksmart_client.aec  # noqa: F401
        except Exception:
            aec_mod = types.ModuleType('thinksmart_client.aec')
            aec_mod.Aec = type('Aec', (), {'__init__': lambda self, *a, **k: None})
            sys.modules['thinksmart_client.aec'] = aec_mod
    if 'thinksmart_client.opus' not in sys.modules:
        try:
            import thinksmart_client.opus  # noqa: F401
        except Exception:
            opus_mod = types.ModuleType('thinksmart_client.opus')
            opus_mod.Decoder = type('Decoder', (), {'__init__': lambda self, *a, **k: None})
            opus_mod.Encoder = type('Encoder', (), {'__init__': lambda self, *a, **k: None})
            sys.modules['thinksmart_client.opus'] = opus_mod


def _load_mic_module(runtime_dir: str):
    mic_path = SYS_BIN / 'thinksmart-mic'
    saved_audioop = sys.modules.get('audioop')
    added_stub = False
    if saved_audioop is None:
        try:
            import audioop  # noqa: F401
        except ImportError:
            stub = types.ModuleType('audioop')
            stub.tomono = lambda data, width, lfactor, rfactor: data[:len(data) // 2]
            sys.modules['audioop'] = stub
            added_stub = True
    try:
        with mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': runtime_dir}):
            loader = importlib.machinery.SourceFileLoader('thinksmart_mic_r71', str(mic_path))
            spec = importlib.util.spec_from_loader('thinksmart_mic_r71', loader)
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            return mod
    finally:
        if added_stub:
            sys.modules.pop('audioop', None)


class TestAdspResilienceR71(unittest.TestCase):
    def test_01_screen_release_quiet_preserves_seq_and_clears_stale_hold(self):
        from thinksmart_client import device as dev

        with tempfile.TemporaryDirectory(prefix='r71-screen-') as td:
            hint_path = Path(td) / 'thinksmart-screen.json'
            hint_path.write_text(
                json.dumps({
                    'hold': True,
                    'ui_hold': True,
                    'dim': False,
                    'seq': 1234567890,
                    'brightness': 75,
                    'idle': 180,
                    'saver_after': 120,
                    'saver_night_skip': True,
                    'saver_style': 'flip',
                    'blank_seq': 77,
                }),
                encoding='utf-8',
            )
            with mock.patch.object(dev, 'HINT_PATH', hint_path):
                scr = dev.Screen()
                scr.level = 75
                scr.idle = 180
                scr.saver_after = 120
                scr.ui_hold = False
                scr.release(activity=False)

                after_startup = json.loads(hint_path.read_text(encoding='utf-8'))
                self.assertFalse(after_startup['hold'])
                self.assertFalse(after_startup['ui_hold'])
                self.assertEqual(after_startup['seq'], 1234567890)
                self.assertEqual(after_startup['blank_seq'], 77)

                # Real conversation hold -> release() still bumps seq as activity
                scr.hold()
                held_hint = json.loads(hint_path.read_text(encoding='utf-8'))
                self.assertTrue(held_hint['hold'])
                self.assertGreater(held_hint['seq'], 1234567890)

                scr.release()
                released_hint = json.loads(hint_path.read_text(encoding='utf-8'))
                self.assertFalse(released_hint['hold'])
                self.assertGreater(released_hint['seq'], held_hint['seq'])

        app_src = (CLIENT_ROOT / 'thinksmart_client' / 'app.py').read_text(encoding='utf-8')
        self.assertIn('self.screen.release(activity=False)', app_src)

    def test_02_current_build_stable_across_restarts_and_changes_on_asset_update(self):
        _install_client_stubs_if_needed()
        from thinksmart_client import web as web_mod

        orig_build = web_mod.BUILD
        orig_web = web_mod.WEB
        try:
            web_mod._BUILD_MEMO['at'] = 0.0
            web_mod._BUILD_MEMO['val'] = ''
            b1 = web_mod._current_build()

            # Simulate a process restart at a later timestamp with identical static files
            web_mod.BUILD = str(int(orig_build) + 9999)
            web_mod._BUILD_MEMO['at'] = 0.0
            web_mod._BUILD_MEMO['val'] = ''
            b2 = web_mod._current_build()
            self.assertEqual(b1, b2)

            # Modifying a v2 static asset must change the build token (real deploy/OTA)
            with tempfile.TemporaryDirectory(prefix='r71-web-') as td:
                v2_dir = Path(td) / 'v2'
                v2_dir.mkdir()
                for fn in ('index.html', 'app.css', 'app.js', 'settings.js'):
                    shutil.copy2(orig_web / 'v2' / fn, v2_dir / fn)
                web_mod.WEB = Path(td)
                web_mod._BUILD_MEMO['at'] = 0.0
                web_mod._BUILD_MEMO['val'] = ''
                b3 = web_mod._current_build()

                (v2_dir / 'app.js').write_text('// updated asset\n', encoding='utf-8')
                web_mod._BUILD_MEMO['at'] = 0.0
                web_mod._BUILD_MEMO['val'] = ''
                b4 = web_mod._current_build()
                self.assertNotEqual(b3, b4)

                # Missing assets fall back to BUILD
                empty_dir = Path(td) / 'empty'
                empty_dir.mkdir()
                web_mod.WEB = empty_dir
                web_mod._BUILD_MEMO['at'] = 0.0
                web_mod._BUILD_MEMO['val'] = ''
                self.assertEqual(web_mod._current_build(), web_mod.BUILD)
        finally:
            web_mod.BUILD = orig_build
            web_mod.WEB = orig_web
            web_mod._BUILD_MEMO['at'] = 0.0
            web_mod._BUILD_MEMO['val'] = ''

    def test_03_audio_stall_circuit_breaker_degrades_instead_of_20s_crash_loop(self):
        _install_client_stubs_if_needed()
        from thinksmart_client import app as app_mod

        class _FakeStream:
            def __init__(self, active=True):
                self.active = active

        class _FakeAudio:
            def __init__(self):
                self._streams = [_FakeStream(True), _FakeStream(True)]
                self._stalled = 'no speaker callback for 6 s'

            def stalled(self):
                return self._stalled

        with tempfile.TemporaryDirectory(prefix='r71-stall-') as td:
            stall_file = Path(td) / 'thinksmart-audio-stall.json'
            with mock.patch.object(app_mod, 'AUDIO_STALL_STATE', stall_file), \
                 mock.patch.object(app_mod.os, '_exit') as m_exit:
                cli = app_mod.Client.__new__(app_mod.Client)
                cli.audio = _FakeAudio()
                cli.hub_seen = time.monotonic()
                cli.state = 'listening'
                cli._audio_degraded = None
                cli._audio_degraded_log_at = 0.0
                cli._audio_ok_since = 0.0
                states_set = []
                cli.set_state = lambda s, **kw: (states_set.append(s), setattr(cli, 'state', s))
                cli._muse_call_active = lambda: False

                # First two stalls within window exit so transient PipeWire restarts still heal
                self.assertTrue(cli._handle_audio_stall('no speaker callback for 6 s', 100.0))
                self.assertEqual(m_exit.call_count, 1)
                self.assertTrue(cli._handle_audio_stall('no speaker callback for 6 s', 120.0))
                self.assertEqual(m_exit.call_count, 2)

                # Third stall within window stays alive in degraded mode (no os._exit loop!)
                self.assertFalse(cli._handle_audio_stall('no speaker callback for 6 s', 140.0))
                self.assertEqual(m_exit.call_count, 2)
                self.assertEqual(cli._audio_degraded, 'no speaker callback for 6 s')
                self.assertEqual(states_set, ['idle'])

                # Health reports audio=False with honest audio_error while degraded
                h_bad = cli.health()
                self.assertFalse(h_bad['audio'])
                self.assertEqual(h_bad['audio_error'], 'no speaker callback for 6 s')

                # Subsequent ticks stay alive without calling os._exit
                self.assertFalse(cli._handle_audio_stall('no speaker callback for 12 s', 146.0))
                self.assertEqual(m_exit.call_count, 2)

                # If audio callbacks resume, degraded mode clears and stall history is wiped
                cli.audio._stalled = None
                self.assertFalse(cli._handle_audio_stall(None, 200.0))
                self.assertIsNone(cli._audio_degraded)
                self.assertFalse(stall_file.exists())
                h_ok = cli.health()
                self.assertTrue(h_ok['audio'])
                self.assertNotIn('audio_error', h_ok)

                # Single transient exit cleared automatically after AUDIO_HEALTHY_CLEAR_SEC
                self.assertTrue(cli._handle_audio_stall('stream stopped', 300.0))
                self.assertTrue(stall_file.exists())
                cli._handle_audio_stall(None, 310.0)
                self.assertTrue(stall_file.exists())
                cli._handle_audio_stall(None, 310.0 + app_mod.AUDIO_HEALTHY_CLEAR_SEC + 1.0)
                self.assertFalse(stall_file.exists())

    def test_04_client_start_degrades_after_repeated_audio_start_errors(self):
        _install_client_stubs_if_needed()
        from thinksmart_client import app as app_mod

        with tempfile.TemporaryDirectory(prefix='r71-start-') as td:
            stall_file = Path(td) / 'thinksmart-audio-stall.json'
            now_m = time.monotonic()
            stall_file.write_text(json.dumps({'exits': [now_m - 30.0, now_m - 10.0]}), encoding='utf-8')

            cli = app_mod.Client.__new__(app_mod.Client)
            cli._send_q = None
            cli._audio_degraded = None
            cli._audio_degraded_log_at = 0.0
            cli._audio_ok_since = 0.0
            cli.audio = mock.MagicMock()
            cli.audio._streams = []
            cli.audio.stalled = lambda: None
            cli.audio.start.side_effect = RuntimeError('PortAudio host error')
            cli.keys = mock.MagicMock()
            cli._open_phase_socket = mock.MagicMock()
            release_calls = []
            cli.screen = mock.MagicMock()
            cli.screen.release.side_effect = lambda **kw: release_calls.append(kw)
            cli.bt = mock.MagicMock()
            cli.bt.start = mock.AsyncMock()
            cli._sender = mock.AsyncMock()
            cli._ticker = mock.AsyncMock()
            cli._model_poller = mock.AsyncMock()
            cli._alarm_loop = mock.AsyncMock()
            cli._init_airplay = mock.AsyncMock()

            class _FakeReporter:
                def __init__(self, _c):
                    pass

                async def run_loop(self):
                    return None

            async def run_start():
                with mock.patch.object(app_mod, 'AUDIO_STALL_STATE', stall_file), \
                     mock.patch.object(app_mod.muse_proactive, 'MuseProactiveReporter', _FakeReporter):
                    await cli.start()
                    await asyncio.sleep(0)

            asyncio.run(run_start())
            self.assertIn('PortAudio host error', cli._audio_degraded or '')
            self.assertEqual(release_calls, [{'activity': False}])
            cli.keys.start.assert_called_once()
            cli.bt.start.assert_awaited_once()

    def test_05_thinksmart_mic_backs_off_in_process_without_reloading_pipe_sources(self):
        with tempfile.TemporaryDirectory(prefix='r71-mic-') as td:
            mic = _load_mic_module(td)

            # Exponential backoff curve: fast retries 1..5, then 5s -> 10s -> 20s ... capped at 300s
            for i in range(1, mic.MAX_ARECORD_RESPAWNS + 1):
                self.assertEqual(mic.compute_arecord_backoff(i), mic.ARECORD_FAST_DELAY)
            self.assertEqual(mic.compute_arecord_backoff(6), 5.0)
            self.assertEqual(mic.compute_arecord_backoff(7), 10.0)
            self.assertEqual(mic.compute_arecord_backoff(8), 20.0)
            self.assertEqual(mic.compute_arecord_backoff(20), mic.ARECORD_BACKOFF_MAX)

            # Simulate 8 consecutive immediate arecord failures in main():
            # - must NEVER call sys.exit
            # - must NEVER repeat pactl('unload-module', 'module-pipe-source')
            # - must silence stderr on retries after initial attempt
            class _StopLoop(Exception):
                pass

            pactl_calls = []
            sleeps = []
            stderr_args = []

            class _FakeStdout(io.BytesIO):
                def fileno(self):
                    return 3

            class _FakeProc:
                def __init__(self):
                    self.stdout = _FakeStdout(b'')

                def poll(self):
                    return 1

                def wait(self, timeout=None):
                    return 1

                def terminate(self):
                    pass

                def kill(self):
                    pass

            def fake_popen(cmd, **kw):
                stderr_args.append(kw.get('stderr'))
                return _FakeProc()

            def fake_sleep(sec):
                sleeps.append(sec)
                if len(sleeps) >= 8:
                    raise _StopLoop()

            def fake_pactl(*args):
                pactl_calls.append(args)
                return 0

            with mock.patch.object(mic, 'pactl', side_effect=fake_pactl), \
                 mock.patch.object(mic, 'wait_for_speaker'), \
                 mock.patch.object(mic, 'set_mic_route'), \
                 mock.patch.object(mic, '_try_enlarge_pipe'), \
                 mock.patch.object(mic.subprocess, 'Popen', side_effect=fake_popen), \
                 mock.patch.object(mic.time, 'sleep', side_effect=fake_sleep), \
                 mock.patch.object(mic.signal, 'signal'), \
                 mock.patch.object(mic.sys, 'exit', side_effect=AssertionError('must not exit on arecord backoff')):
                with self.assertRaises(_StopLoop):
                    mic.main()

            self.assertEqual(sleeps, [0.15, 0.15, 0.15, 0.15, 0.15, 5.0, 10.0, 20.0])
            unloads = [c for c in pactl_calls if c[:2] == ('unload-module', 'module-pipe-source')]
            loads = [c for c in pactl_calls if c[:2] == ('load-module', 'module-pipe-source')]
            self.assertEqual(len(unloads), 1)
            self.assertEqual(len(loads), 2)
            # First attempt preserves stderr for diagnostics; retries suppress ALSA hw_params flood
            self.assertIsNone(stderr_args[0])
            self.assertTrue(all(x == subprocess.DEVNULL for x in stderr_args[1:]))


if __name__ == '__main__':
    unittest.main(verbosity=2)
