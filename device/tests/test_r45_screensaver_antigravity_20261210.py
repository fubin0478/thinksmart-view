#!/opt/thinksmart-addons/venv/bin/python
"""Regression tests for R45: Two-stage pure-black clock screensavers (classic + flip) & blanker coordination (2026-12-10)."""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

HERE = pathlib.Path(__file__).resolve().parent
DEV_DIR = HERE.parent
REPO_ROOT = DEV_DIR.parent
IS_REPO = (DEV_DIR / 'kiosk' / 'idle-blanker.py').is_file()


def _resolve(installed: str, repo_rel: str) -> pathlib.Path:
    if IS_REPO:
        p = REPO_ROOT / repo_rel
        if p.exists():
            return p
    return pathlib.Path(installed)


def _load_mod(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


def _load_blanker():
    ib_path = _resolve('/usr/local/bin/idle-blanker.py', 'device/kiosk/idle-blanker.py')
    kiosk_dir = str(ib_path.parent)
    if kiosk_dir not in sys.path:
        sys.path.insert(0, kiosk_dir)
    return _load_mod(f'ts_r45_blanker_{id(ib_path)}', ib_path)


def _isolated_blanker(td: pathlib.Path, init_bl: int = 3000):
    m = _load_blanker()
    m.RUNTIME_DIR = td
    m.HINT_PATH = td / 'thinksmart-screen.json'
    m.PHASE_SOCKET = td / 'thinksmart-screen-phase.sock'
    m.MIRROR_FLAG_PATH = td / 'uxplay-mirroring-active'
    m.INTERCOM_FLAG_PATH = td / 'intercom-call-active'
    m.USER_BRIGHTNESS_PATH = td / 'user_brightness'
    m.LEGACY_USER_BRIGHTNESS_PATH = td / 'legacy_user_brightness'
    m.NIGHT_VIEW_PATH = td / 'thinksmart-night-view'
    m.SUNRISE_PATH = td / 'thinksmart-sunrise.json'
    m.ALS_RESULT = td / 'als.json'
    m.MODE_PATH = td / 'display.json'
    m.PROC_ROOT = td / 'proc'
    m.INPUT_DEVICES_PATH = td / 'input-devices'
    m.PROC_ROOT.mkdir(parents=True, exist_ok=True)
    m.USER_BRIGHTNESS_PATH.write_text('3000\n', encoding='utf-8')
    return m, [init_bl]


class _Done(BaseException):
    pass


def _drive(m, bl, init_wall, init_mono, step_specs, als_readings=None):
    pause_calls = []
    idx = [0]
    wall = [init_wall]
    mono = [init_mono]
    als_iter = [] if callable(als_readings) else list(als_readings or [])

    def fake_drain(fds, poll_wait, preview=None):
        i = idx[0]
        if i >= len(step_specs):
            raise _Done()
        idx[0] += 1
        w, mo, fn = step_specs[i]
        wall[0] = w
        mono[0] = mo
        fake_drain.dev_event = False
        fake_drain.touch_event = False
        fake_drain.non_touch_event = True
        fake_drain.fs_event = False
        return fn(m, bl)

    def fake_set_bl(val):
        bl[0] = val
        return True

    def fake_pause(paused, quiet=False):
        pause_calls.append((paused, quiet))

    als_fn = als_readings if callable(als_readings) else ((lambda: als_iter.pop(0) if als_iter else None) if als_readings is not None else (lambda: None))

    saved_extra = list(m._EXTRA_SELECT_FDS)
    try:
        m._EXTRA_SELECT_FDS[:] = []
        with mock.patch.object(m, 'open_input_devices', return_value=[]), \
                mock.patch.object(m, 'drain', fake_drain), \
                mock.patch.object(m, 'get_brightness', side_effect=lambda: bl[0]), \
                mock.patch.object(m, 'set_brightness', side_effect=fake_set_bl), \
                mock.patch.object(m, 'set_blank_render_paused', side_effect=fake_pause), \
                mock.patch.object(m, 'read_als', side_effect=als_fn), \
                mock.patch.object(m.signal, 'signal'), \
                mock.patch.object(m.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(m.time, 'time', side_effect=lambda: wall[0]):
            try:
                m._run()
            except _Done:
                pass
    finally:
        m._EXTRA_SELECT_FDS[:] = saved_extra
    return pause_calls


class TestBlankerScreensaver(unittest.TestCase):
    def _day_epoch(self, hour: int = 14, minute: int = 0) -> float:
        lt = list(sys.modules['time'].localtime(1796800000))
        lt[3] = hour
        lt[4] = minute
        lt[5] = 0
        return float(sys.modules['time'].mktime(tuple(lt)))

    def _open_dgram(self, path: pathlib.Path):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        s.bind(str(path))
        s.setblocking(False)
        return s

    def _recv_all(self, sock):
        out = []
        while True:
            try:
                out.append(json.loads(sock.recv(1024).decode('utf-8')))
            except BlockingIOError:
                break
        return out

    def test_01_two_stage_saver_then_blank_and_touch_wake(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 1000.0
                idle = lambda _m, _bl: False

                def write_hint(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                    }), encoding='utf-8')
                    return False

                touch_non_dev = lambda _m, _bl: True

                bl_hist = []

                def snap(fn):
                    def wrapped(_m, _bl):
                        r = fn(_m, _bl)
                        bl_hist.append(_bl[0])
                        return r
                    return wrapped

                steps = [
                    (day_wall + 1, base_mono + 1, snap(write_hint)),          # snap before write_hint -> 3200
                    (day_wall + 121, base_mono + 121, snap(idle)),            # snap after write_hint -> 3556
                    (day_wall + 150, base_mono + 150, snap(touch_non_dev)),   # snap after enter_saver(flip) -> MANUAL_MIN (1400, 0%)
                    (day_wall + 271, base_mono + 271, snap(idle)),            # snap after touch -> 3556
                    (day_wall + 572, base_mono + 572, snap(idle)),            # snap after enter_saver(flip) -> MANUAL_MIN (1400, 0%)
                    (day_wall + 573, base_mono + 573, snap(idle)),            # snap after enter_blank -> 10
                ]
                calls = _drive(m, bl, day_wall, base_mono, steps)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            phases = [x['phase'] for x in msgs]
            self.assertEqual(phases, ['saver', 'awake', 'saver', 'blank'])
            # Stage 1 fixes default flip clock saver at 0% (MANUAL_MIN=1400), well below manual 80% (3556)
            self.assertEqual(bl_hist[1], 3556)
            self.assertEqual(bl_hist[2], m.MANUAL_MIN)
            self.assertLess(bl_hist[2], bl_hist[1])
            self.assertEqual(bl_hist[4], m.MANUAL_MIN)
            # Touch restored full brightness cleanly
            self.assertEqual(bl_hist[3], bl_hist[1])
            # Stage 2 (auto screen-off) dims further from 0% (1400) down to BLANK_BRIGHTNESS=10 and pauses only after grace
            self.assertEqual(bl_hist[5], m.BLANK_BRIGHTNESS)
            self.assertEqual(calls[0], (False, False))   # startup awake
            self.assertIn((True, True), calls)           # delayed pause after paint grace

    def test_02_legacy_night_skip_and_dark_lux_cannot_switch_off(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                night_wall = self._day_epoch(23, 30)
                base_mono = 2000.0
                idle = lambda _m, _bl: False

                def write_night_hint(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                    }), encoding='utf-8')
                    return False

                def trigger_preview(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 2, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                        'saver_preview_seq': 10,
                    }), encoding='utf-8')
                    return False

                steps = [
                    (night_wall + 1, base_mono + 1, write_night_hint),
                    (night_wall + 122, base_mono + 122, idle),          # skips Stage 1 directly to blank(night=True)
                    (night_wall + 130, base_mono + 130, trigger_preview),
                    (night_wall + 132, base_mono + 132, idle),
                ]
                _drive(m, bl, night_wall, base_mono, steps)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['night'], x['reason']) for x in msgs], [
                ('saver', True, 'idle'),
                ('awake', False, 'Voice client'),
                ('saver', True, 'preview'),
            ])
            self.assertGreater(bl[0], m.BLANK_BRIGHTNESS)

        # A dark room may affect brightness, never power.
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 3000.0
                idle = lambda _m, _bl: False

                def write_hint(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 0, 'saver_after': 60, 'saver_night_skip': True,
                    }), encoding='utf-8')
                    return False

                # Disabled auto-off stays disabled even with an old night_skip hint.
                steps = [
                    (day_wall + 1, base_mono + 1, write_hint),      # read_als=10.0 -> bright room
                    (day_wall + 62, base_mono + 62, idle),          # read_als=10.0 -> enter_saver
                    (day_wall + 66, base_mono + 66, idle),
                    (day_wall + 157, base_mono + 157, idle),
                ]
                _drive(m, bl, day_wall, base_mono, steps, als_readings=[10.0, 10.0, 0.05, 0.05])
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['night'], x['reason']) for x in msgs], [
                ('saver', False, 'idle'),
            ])
            self.assertGreater(bl[0], m.BLANK_BRIGHTNESS)

    def test_03_touchscreen_defer_and_saver_keep_seq(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 4000.0
                idle = lambda _m, _bl: False

                def write_hint(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 420, 'saver_after': 60, 'saver_night_skip': False,
                    }), encoding='utf-8')
                    return False

                def touch_down_screen(_m, _bl):
                    # Simulate drain() seeing only touchscreen device
                    m.drain.touch_event = True
                    m.drain.non_touch_event = False
                    return True

                def keep_swipe(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 420, 'saver_after': 60, 'saver_night_skip': False,
                        'saver_keep_seq': 77,
                    }), encoding='utf-8')
                    return False

                steps = [
                    (day_wall + 1, base_mono + 1, write_hint),
                    (day_wall + 62, base_mono + 62, idle),                # -> saver
                    (day_wall + 63, base_mono + 63, touch_down_screen),   # swipe start: deferred 0.70s
                    (day_wall + 63.3, base_mono + 63.3, keep_swipe),      # swipe keep cancels wake
                    (day_wall + 65.0, base_mono + 65.0, idle),            # still in saver!
                    (day_wall + 66.0, base_mono + 66.0, touch_down_screen),  # stray touch without wake
                    (day_wall + 66.8, base_mono + 66.8, idle),            # +0.8s fallback exits saver!
                ]
                _drive(m, bl, day_wall, base_mono, steps)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [
                ('saver', 'idle'),
                ('awake', 'Touch detected'),
            ])

    def test_04_suppressions_and_sync_pause_without_socket(self):
        # 1) Without a live PHASE_SOCKET, blank transitions call set_blank_render_paused(True) synchronously
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3000)
            day_wall = self._day_epoch(14, 0)
            base_mono = 5000.0
            idle = lambda _m, _bl: False

            def write_hint(_m, _bl):
                _m.HINT_PATH.write_text(json.dumps({
                    'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                    'idle': 180, 'saver_after': 60, 'saver_night_skip': False,
                }), encoding='utf-8')
                return False

            def set_tutor_speak(_m, _bl):
                (td_p / 'thinksmart-tutor-speaking').write_text(str(day_wall + 500), encoding='utf-8')
                return False

            def clear_tutor_speak(_m, _bl):
                (td_p / 'thinksmart-tutor-speaking').unlink(missing_ok=True)
                return False

            def set_hold(_m, _bl):
                _m.HINT_PATH.write_text(json.dumps({
                    'hold': True, 'dim': False, 'seq': 2, 'brightness': 80,
                    'idle': 180, 'saver_after': 60, 'saver_night_skip': False,
                }), encoding='utf-8')
                return False

            def clear_hold(_m, _bl):
                _m.HINT_PATH.write_text(json.dumps({
                    'hold': False, 'dim': False, 'seq': 3, 'brightness': 80,
                    'idle': 180, 'saver_after': 60, 'saver_night_skip': False,
                }), encoding='utf-8')
                return False

            steps = [
                (day_wall + 1, base_mono + 1, write_hint),
                (day_wall + 50, base_mono + 50, set_tutor_speak),     # tutor speaking resets idle
                (day_wall + 120, base_mono + 120, clear_tutor_speak), # cannot enter saver while tutor spoke
                (day_wall + 185, base_mono + 185, idle),              # +65s since tutor stopped -> saver
                (day_wall + 190, base_mono + 190, set_hold),          # voice hold exits saver
                (day_wall + 195, base_mono + 195, clear_hold),
                (day_wall + 256, base_mono + 256, idle),              # -> saver again
                (day_wall + 380, base_mono + 380, idle),              # -> blank synchronously (no PHASE_SOCKET)
            ]
            calls = _drive(m, bl, day_wall, base_mono, steps)
            self.assertEqual(bl[0], m.BLANK_BRIGHTNESS)
            self.assertEqual(calls, [(False, False), (True, False)], calls)

    def test_05_refresh_touch_rdevs_lenovo_handlers_format(self):
        import stat as stat_mod
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, _bl = _isolated_blanker(td_p, init_bl=3000)
            m.INPUT_DEVICES_PATH.write_text(
                'I: Bus=0019 Vendor=0001 Product=0001 Version=0100\n'
                'N: Name="gpio-keys"\n'
                'H: Handlers=kbd event0 \n'
                'B: PROP=0\n'
                '\n'
                'I: Bus=0018 Vendor=0000 Product=0000 Version=0000\n'
                'N: Name="generic ft5x06 (09)"\n'
                'H: Handlers=event1 \n'
                'B: PROP=2\n'
                'B: KEY=400 0 0 0 0 0\n'
                '\n'
                'I: Bus=0000 Vendor=0000 Product=0000 Version=0000\n'
                'N: Name="pm8941_resin"\n'
                'H: Handlers=kbd event2 \n'
                'B: PROP=0\n'
                '\n'
                'I: Bus=0000 Vendor=0000 Product=0000 Version=0000\n'
                'N: Name="cd-18781y Headset Jack"\n'
                'H: Handlers=kbd event3 \n'
                'B: PROP=0\n',
                encoding='utf-8',
            )
            rdev_map = {
                '/dev/input/event0': 0x0D40,
                '/dev/input/event1': 0x0D41,
                '/dev/input/event2': 0x0D42,
                '/dev/input/event3': 0x0D43,
            }

            def fake_stat(p, *_a, **_kw):
                sp = str(p)
                if sp in rdev_map:
                    return types.SimpleNamespace(st_mode=stat_mod.S_IFCHR | 0o660, st_rdev=rdev_map[sp])
                raise FileNotFoundError(sp)

            with mock.patch.object(m.os, 'stat', side_effect=fake_stat):
                m._refresh_touch_rdevs()
                self.assertEqual(set(m._TOUCH_EVENT_RDEVS), {0x0D41})
            m._TOUCH_EVENT_RDEVS.clear()

    def test_06_preview_and_swipe_keep_touch_release_grace(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 6000.0
                idle = lambda _m, _bl: False

                def write_cfg(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                    }), encoding='utf-8')
                    return False

                def preview_same_tick_touch(_m, _bl):
                    # Button tap: saver_preview_seq written while finger-up arrives in same drain()
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                        'saver_preview_seq': 10,
                    }), encoding='utf-8')
                    _m.drain.touch_event = True
                    _m.drain.non_touch_event = False
                    return True

                def touch_only(_m, _bl):
                    _m.drain.touch_event = True
                    _m.drain.non_touch_event = False
                    return True

                def keep_with_swipe(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                        'saver_preview_seq': 10, 'saver_keep_seq': 20,
                    }), encoding='utf-8')
                    return False

                def explicit_wake_seq(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 2, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                        'saver_preview_seq': 10, 'saver_keep_seq': 20,
                    }), encoding='utf-8')
                    return False

                def preview_again(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 2, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                        'saver_preview_seq': 11, 'saver_keep_seq': 20,
                    }), encoding='utf-8')
                    return False

                steps = [
                    (day_wall + 1, base_mono + 1, write_cfg),
                    (day_wall + 2, base_mono + 2, preview_same_tick_touch),  # same-tick release must not cancel
                    (day_wall + 2.3, base_mono + 2.3, touch_only),           # +0.3s inside grace must not cancel
                    (day_wall + 3.2, base_mono + 3.2, idle),                 # past 0.7s defer -> STILL in preview!
                    (day_wall + 3.5, base_mono + 3.5, keep_with_swipe),      # swipe keep -> extends ignore grace
                    (day_wall + 3.7, base_mono + 3.7, touch_only),           # finger-up inside keep grace must not wake
                    (day_wall + 4.7, base_mono + 4.7, idle),                 # STILL in preview!
                    (day_wall + 4.8, base_mono + 4.8, explicit_wake_seq),    # explicit wake exits immediately
                    (day_wall + 5.0, base_mono + 5.0, preview_again),        # open preview again
                    (day_wall + 6.0, base_mono + 6.0, touch_only),           # stray touch AFTER grace -> arms 0.7s wake
                    (day_wall + 6.8, base_mono + 6.8, idle),                 # +0.8s -> Touch detected exits!
                ]
                _drive(m, bl, day_wall, base_mono, steps)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [
                ('saver', 'preview'),
                ('awake', 'Voice client'),
                ('saver', 'preview'),
                ('awake', 'Touch detected'),
            ])

    def test_07_als_filter_ignores_hand_shadow_on_preview_and_wake(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            m.MODE_PATH.write_text(json.dumps({'auto': True, 'anchor': 80}), encoding='utf-8')
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 7000.0
                cur_lux = [4.0]
                bright_expected = m.lux_to_brightness(4.0)
                preview_bl = []

                def write_auto_cfg(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                        'saver_style': 'photo',
                    }), encoding='utf-8')
                    return False

                def hand_shadow_preview(_m, _bl):
                    cur_lux[0] = 0.15
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                        'saver_style': 'photo', 'saver_preview_seq': 10,
                    }), encoding='utf-8')
                    return False

                def capture_preview_bl(_m, _bl):
                    preview_bl.append(_bl[0])
                    return False

                def hand_shadow_wake(_m, _bl):
                    cur_lux[0] = 0.15
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 2, 'brightness': 80,
                        'idle': 420, 'saver_after': 120, 'saver_night_skip': True,
                        'saver_style': 'photo', 'saver_preview_seq': 10,
                    }), encoding='utf-8')
                    return False

                def capture_wake_bl(_m, _bl):
                    preview_bl.append(_bl[0])
                    return False

                steps = [
                    (day_wall + 1, base_mono + 1, write_auto_cfg),
                    (day_wall + 2, base_mono + 2, hand_shadow_preview),
                    (day_wall + 2.2, base_mono + 2.2, capture_preview_bl),
                    (day_wall + 3, base_mono + 3, hand_shadow_wake),
                    (day_wall + 3.2, base_mono + 3.2, capture_wake_bl),
                ]
                _drive(m, bl, day_wall, base_mono, steps, als_readings=lambda: cur_lux[0])
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [('saver', 'preview'), ('awake', 'Voice client')])
            # Smoothed ALS prevents raw 0.15 lux hand shadow (~1630) from plunging photo preview/wake brightness
            self.assertEqual(preview_bl[0], bright_expected)
            self.assertEqual(preview_bl[1], bright_expected)

    def test_08_dark_room_does_not_override_idle_and_monotonic_seq(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 8000.0
                cur_lux = [10.0]
                idle = lambda _m, _bl: False

                def write_cfg(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 420, 'saver_after': 60, 'saver_night_skip': True,
                        'saver_preview_seq': 50,
                    }), encoding='utf-8')
                    return False

                def go_dark(_m, _bl):
                    cur_lux[0] = 0.05
                    return False

                def wake_lights_on(_m, _bl):
                    cur_lux[0] = 10.0
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 2, 'brightness': 80,
                        'idle': 420, 'saver_after': 60, 'saver_night_skip': True,
                        'saver_preview_seq': 40,
                    }), encoding='utf-8')
                    return True

                steps = [
                    (day_wall + 1, base_mono + 1, write_cfg),           # preview_seq=50 -> preview
                    (day_wall + 5, base_mono + 5, go_dark),
                    (day_wall + 96, base_mono + 96, idle),
                    (day_wall + 100, base_mono + 100, wake_lights_on),
                    (day_wall + 162, base_mono + 162, idle),            # -> saver (not blank!)
                    (day_wall + 166, base_mono + 166, go_dark),
                    (day_wall + 196, base_mono + 196, idle),
                    (day_wall + 258, base_mono + 258, idle),
                ]
                _drive(m, bl, day_wall, base_mono, steps, als_readings=lambda: cur_lux[0])
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [
                ('saver', 'preview'),
                ('awake', 'Voice client'),
                ('saver', 'idle'),
            ])

        # External blank notifies PHASE_SOCKET and honors BLANK_PAINT_GRACE_SEC before pausing WebKit
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3000)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 9000.0
                idle = lambda _m, _bl: False

                def ext_blank(_m, _bl):
                    _bl[0] = m.BLANK_BRIGHTNESS
                    return False

                steps = [
                    (day_wall + 1, base_mono + 1, idle),
                    (day_wall + 2, base_mono + 2, ext_blank),
                    (day_wall + 3, base_mono + 3, idle),
                ]
                calls = _drive(m, bl, day_wall, base_mono, steps)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [('blank', 'external')])
            self.assertEqual(calls, [(False, False), (True, True)], calls)

    def test_09_ui_hold_suppresses_idle_saver_and_exits_active_saver(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 10000.0
                idle = lambda _m, _bl: False

                def write_hold_on(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'ui_hold': True, 'dim': False, 'seq': 1,
                        'brightness': 80, 'idle': 180, 'saver_after': 60, 'saver_night_skip': False,
                    }), encoding='utf-8')
                    return False

                def write_hold_off(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'ui_hold': False, 'dim': False, 'seq': 1,
                        'brightness': 80, 'idle': 180, 'saver_after': 60, 'saver_night_skip': False,
                    }), encoding='utf-8')
                    return False

                def write_preview_while_held(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'ui_hold': True, 'dim': False, 'seq': 1,
                        'brightness': 80, 'idle': 180, 'saver_after': 60, 'saver_night_skip': False,
                        'saver_preview_seq': 7,
                    }), encoding='utf-8')
                    return False

                steps = [
                    (day_wall + 1, base_mono + 1, write_hold_on),
                    (day_wall + 250, base_mono + 250, idle),         # well past saver(60) & idle(180): stays awake!
                    (day_wall + 251, base_mono + 251, write_hold_off),
                    (day_wall + 312, base_mono + 312, idle),         # +61s after release -> enters saver
                    (day_wall + 315, base_mono + 315, write_hold_on),  # ui_hold re-asserted -> exits saver back to awake
                    (day_wall + 316, base_mono + 316, write_preview_while_held),  # explicit preview still works
                ]
                _drive(m, bl, day_wall, base_mono, steps)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [
                ('saver', 'idle'),
                ('awake', 'UI hold active'),
                ('saver', 'preview'),
            ])
            self.assertLess(bl[0], m.manual_brightness(80))

    def test_10_black_style_does_not_cut_power_on_idle_preview_or_swipe(self):

        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            self.assertEqual(m.PHYSICAL_BLANK_BRIGHTNESS, 0)
            self.assertEqual(m.BLANK_BRIGHTNESS, 10)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 11000.0
                idle = lambda _m, _bl: False

                def write_black(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 0, 'saver_after': 60, 'saver_night_skip': False,
                        'saver_style': 'black',
                    }), encoding='utf-8')
                    return False

                bl_snap = []

                def snap(fn):
                    def wrapped(_m, _bl):
                        r = fn(_m, _bl)
                        bl_snap.append(_bl[0])
                        return r
                    return wrapped

                steps = [
                    (day_wall + 1, base_mono + 1, snap(write_black)),
                    (day_wall + 62, base_mono + 62, snap(idle)),
                    (day_wall + 130, base_mono + 130, snap(idle)),
                    (day_wall + 200, base_mono + 200, snap(idle)),
                ]
                calls = _drive(m, bl, day_wall, base_mono, steps, als_readings=lambda: 10.0)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [('saver', 'idle')])
            self.assertEqual(bl_snap[2], m.MANUAL_MIN)
            self.assertEqual(bl[0], m.MANUAL_MIN)
            self.assertEqual(calls, [(False, False)], calls)

        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 12000.0
                idle = lambda _m, _bl: False

                def trigger_black_preview(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 300, 'saver_after': 60, 'saver_night_skip': False,
                        'saver_style': 'flip', 'saver_preview_style': 'black', 'saver_preview_seq': 11,
                    }), encoding='utf-8')
                    return False

                def touch_only(_m, _bl):
                    m.drain.touch_event = True
                    m.drain.non_touch_event = False
                    return True

                bl_snap = []

                def snap(fn):
                    def wrapped(_m, _bl):
                        r = fn(_m, _bl)
                        bl_snap.append(_bl[0])
                        return r
                    return wrapped

                steps = [
                    (day_wall + 1, base_mono + 1, snap(trigger_black_preview)),
                    (day_wall + 1.2, base_mono + 1.2, snap(touch_only)),
                    (day_wall + 1.8, base_mono + 1.8, snap(idle)),
                    (day_wall + 2.2, base_mono + 2.2, snap(touch_only)),
                    (day_wall + 3, base_mono + 3, snap(idle)),   # touch defer elapsed
                ]
                _drive(m, bl, day_wall, base_mono, steps)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [
                ('saver', 'preview'),
                ('awake', 'Touch detected'),
            ])
            self.assertEqual(bl_snap[1], m.MANUAL_MIN)
            self.assertEqual(bl_snap[2], m.MANUAL_MIN)
            self.assertEqual(bl[0], m.manual_brightness(80))

        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 13000.0
                idle = lambda _m, _bl: False

                def hint_with(style, keep_seq=None):
                    d = {
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': None,
                        'idle': 300, 'saver_after': 60, 'saver_night_skip': False,
                        'saver_style': style,
                    }
                    if keep_seq is not None:
                        d['saver_keep_seq'] = keep_seq
                    return lambda _m, _bl: (_m.HINT_PATH.write_text(json.dumps(d), encoding='utf-8'), False)[1]

                bl_snap = []

                def snap(fn):
                    def wrapped(_m, _bl):
                        r = fn(_m, _bl)
                        bl_snap.append(_bl[0])
                        return r
                    return wrapped

                steps = [
                    (day_wall + 1, base_mono + 1, snap(hint_with('flip'))),
                    (day_wall + 62, base_mono + 62, snap(idle)),
                    (day_wall + 65, base_mono + 65, snap(hint_with('black', 1))),
                    (day_wall + 66, base_mono + 66, snap(hint_with('photo', 2))),
                    (day_wall + 70, base_mono + 70, snap(idle)),
                    (day_wall + 71, base_mono + 71, snap(hint_with('black', 3))),
                    (day_wall + 73.5, base_mono + 73.5, snap(idle)),
                    (day_wall + 74, base_mono + 74, snap(idle)),
                ]
                _drive(m, bl, day_wall, base_mono, steps, als_readings=lambda: 10.0)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [
                ('saver', 'idle'),
            ])
            self.assertEqual(bl_snap[3], m.MANUAL_MIN)
            self.assertGreater(bl_snap[4], m.MANUAL_MIN)
            self.assertEqual(bl_snap[7], m.MANUAL_MIN)
            self.assertEqual(bl[0], m.MANUAL_MIN)

        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=2200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                night_wall = self._day_epoch(1, 30)
                base_mono = 14000.0
                idle = lambda _m, _bl: False

                def write_night_black(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 300, 'saver_after': 60, 'saver_night_skip': True,
                        'saver_style': 'black',
                    }), encoding='utf-8')
                    return False

                steps = [
                    (night_wall + 1, base_mono + 1, write_night_black),
                    (night_wall + 62, base_mono + 62, idle),
                ]
                _drive(m, bl, night_wall, base_mono, steps, als_readings=lambda: 0.05)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['night'], x['reason']) for x in msgs], [('saver', True, 'idle')])
            self.assertEqual(bl[0], m.MANUAL_MIN)

        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 15000.0
                idle = lambda _m, _bl: False

                def voice_blank_req(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 2, 'brightness': 80,
                        'idle': 300, 'saver_after': 60, 'saver_night_skip': False,
                        'saver_style': 'black', 'blank_seq': 7,
                    }), encoding='utf-8')
                    return False

                steps = [
                    (day_wall + 1, base_mono + 1, voice_blank_req),
                    (day_wall + 2, base_mono + 2, idle),
                ]
                _drive(m, bl, day_wall, base_mono, steps)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [('blank', 'voice')])
            self.assertEqual(bl[0], m.BLANK_BRIGHTNESS)

    def test_11_per_style_saver_brightness_rules(self):
        # 1) classic, flip & Muse are locked at 0% (MANUAL_MIN=1400) under both bright ALS auto and manual 80%,
        #    never overwrite user_brightness with 1400, and auto screen-off (idle > 0) dims further to 10.
        for clock_style in ('classic', 'flip', 'muse'):
            with tempfile.TemporaryDirectory(dir='/tmp') as td:
                td_p = pathlib.Path(td)
                m, bl = _isolated_blanker(td_p, init_bl=3556)
                m.MODE_PATH.write_text(json.dumps({'auto': True, 'anchor': 80}), encoding='utf-8')
                rx = self._open_dgram(m.PHASE_SOCKET)
                try:
                    day_wall = self._day_epoch(14, 0)
                    base_mono = 16000.0
                    idle = lambda _m, _bl: False

                    def write_auto(_m, _bl):
                        _m.HINT_PATH.write_text(json.dumps({
                            'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                            'idle': 180, 'saver_after': 60, 'saver_night_skip': False,
                            'saver_style': clock_style,
                        }), encoding='utf-8')
                        return False

                    bl_hist = []

                    def snap(fn):
                        def wrapped(_m, _bl):
                            r = fn(_m, _bl)
                            bl_hist.append(_bl[0])
                            return r
                        return wrapped

                    steps = [
                        (day_wall + 1, base_mono + 1, snap(write_auto)),
                        (day_wall + 62, base_mono + 62, snap(idle)),    # -> enters saver(clock_style) -> 1400
                        (day_wall + 70, base_mono + 70, snap(idle)),    # ALS tick at 15.0 lux must stay 1400!
                        (day_wall + 80, base_mono + 80, snap(idle)),    # another ALS tick -> still 1400!
                        (day_wall + 185, base_mono + 185, snap(idle)),  # Stage 2 auto screen-off -> 10
                        (day_wall + 186, base_mono + 186, snap(idle)),  # snap after blank -> 10
                    ]
                    _drive(m, bl, day_wall, base_mono, steps, als_readings=lambda: 15.0)
                    msgs = self._recv_all(rx)
                    ub_val = int(m.USER_BRIGHTNESS_PATH.read_text(encoding='utf-8').strip())
                finally:
                    rx.close()

                self.assertEqual([(x['phase'], x['reason']) for x in msgs], [('saver', 'idle'), ('blank', 'idle')], clock_style)
                self.assertEqual(bl_hist[2], m.MANUAL_MIN, clock_style)
                self.assertEqual(bl_hist[3], m.MANUAL_MIN, clock_style)
                self.assertEqual(bl_hist[4], m.MANUAL_MIN, clock_style)
                self.assertEqual(bl_hist[5], m.BLANK_BRIGHTNESS, clock_style)
                self.assertGreater(ub_val, m.MANUAL_MIN, f'{clock_style} must not overwrite user_brightness with 0%')

        # 2) photo follows system brightness 100% (manual level, live manual updates, and live ALS tracking)
        #    and swiping flip (1400) -> photo (system) -> classic (1400) switches brightness immediately.
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 17000.0
                idle = lambda _m, _bl: False

                def hint_manual(style, pct, keep_seq=None):
                    d = {
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': pct,
                        'idle': 0, 'saver_after': 60, 'saver_night_skip': False,
                        'saver_style': style,
                    }
                    if keep_seq is not None:
                        d['saver_keep_seq'] = keep_seq
                    return lambda _m, _bl: (_m.HINT_PATH.write_text(json.dumps(d), encoding='utf-8'), False)[1]

                bl_hist = []

                def snap(fn):
                    def wrapped(_m, _bl):
                        r = fn(_m, _bl)
                        bl_hist.append(_bl[0])
                        return r
                    return wrapped

                steps = [
                    (day_wall + 1, base_mono + 1, snap(hint_manual('photo', 80))),
                    (day_wall + 62, base_mono + 62, snap(idle)),                    # -> saver('photo') at 80% (3556)
                    (day_wall + 65, base_mono + 65, snap(hint_manual('photo', 50))),  # [2] saw 3556; change manual -> 50% (2748)
                    (day_wall + 66, base_mono + 66, snap(hint_manual('classic', 50, 1))),  # [3] saw 2748; swipe -> classic (1400)
                    (day_wall + 67, base_mono + 67, snap(hint_manual('flip', 50, 2))),     # [4] saw 1400; swipe -> flip (1400)
                    (day_wall + 68, base_mono + 68, snap(hint_manual('photo', 50, 3))),    # [5] saw 1400; swipe -> photo (2748)
                    (day_wall + 69, base_mono + 69, snap(idle)),                    # [6] saw 2748
                ]
                _drive(m, bl, day_wall, base_mono, steps)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [('saver', 'idle')])
            self.assertEqual(bl_hist[2], m.manual_brightness(80))
            self.assertEqual(bl_hist[3], m.manual_brightness(50))
            self.assertEqual(bl_hist[4], m.MANUAL_MIN)
            self.assertEqual(bl_hist[5], m.MANUAL_MIN)
            self.assertEqual(bl_hist[6], m.manual_brightness(50))

        # 3) photo in ALS auto mode dynamically tracks room light upward and downward (no 0.78x reduction)
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3000)
            m.MODE_PATH.write_text(json.dumps({'auto': True, 'anchor': 80}), encoding='utf-8')
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 18000.0
                cur_lux = [15.0]
                idle = lambda _m, _bl: False

                def write_photo_auto(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 0, 'saver_after': 60, 'saver_night_skip': False,
                        'saver_style': 'photo',
                    }), encoding='utf-8')
                    return False

                def dim_room(_m, _bl):
                    cur_lux[0] = 0.35
                    return False

                steps = [
                    (day_wall + 1, base_mono + 1, write_photo_auto),
                    (day_wall + 62, base_mono + 62, idle),     # enters photo saver at 15.0 lux -> MAX_BRIGHTNESS (4095)
                ]
                # Several ALS ticks at 15.0 lux to converge to 4095
                for k in range(1, 8):
                    steps.append((day_wall + 62 + 4 * k, base_mono + 62 + 4 * k, idle))
                bright_snap = []
                steps.append((day_wall + 95, base_mono + 95, lambda _m, _bl: (bright_snap.append(_bl[0]), dim_room(_m, _bl))[1]))
                # Several ALS ticks at 0.35 lux to dim down smoothly
                for k in range(1, 20):
                    steps.append((day_wall + 95 + 4 * k, base_mono + 95 + 4 * k, idle))
                _drive(m, bl, day_wall, base_mono, steps, als_readings=lambda: cur_lux[0])
                ub_after = int(m.USER_BRIGHTNESS_PATH.read_text(encoding='utf-8').strip())
            finally:
                rx.close()

            self.assertEqual(bright_snap[0], m.MAX_BRIGHTNESS)
            self.assertLess(bl[0], 2300)
            self.assertGreaterEqual(bl[0], m.lux_to_brightness(0.35) - 65)
            self.assertLess(ub_after, 2300)

    def test_12_audit_display_snapshot_preview_from_blank_and_black_grace(self):
        # 1) DisplayControl.snapshot() reports real system brightness (NOT 0%) while classic/flip holds MANUAL_MIN=1400
        disp_mod = _load_mod('ts_r45_disp_audit', _resolve('/usr/local/bin/thinksmart_display.py', 'device/kiosk/thinksmart_display.py'))
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            hint_p = td_p / 'thinksmart-screen.json'
            mode_p = td_p / 'display.json'
            als_p = td_p / 'als.json'
            bl_p = td_p / 'brightness'
            ub_p = td_p / 'user_brightness'
            ph_p = td_p / 'thinksmart-screen-phase.json'
            als_p.write_text(json.dumps({'lux': 8.0, 'at': sys.modules['time'].time()}), encoding='utf-8')
            bl_p.write_text('1400\n', encoding='utf-8')
            ub_p.write_text('3698\n', encoding='utf-8')  # ~85%
            ph_p.write_text(json.dumps({'phase': 'saver', 'style': 'flip', 'fixed_min': True}), encoding='utf-8')
            hint_p.write_text(json.dumps({'brightness': 60, 'dim': False, 'idle': 0}), encoding='utf-8')
            mode_p.write_text(json.dumps({'auto': True, 'anchor': 60}), encoding='utf-8')
            ctl = disp_mod.DisplayControl(mode=mode_p, hint=hint_p, als=als_p, backlight=bl_p)
            snap_auto = ctl.snapshot()
            self.assertTrue(snap_auto['auto'])
            self.assertEqual(snap_auto['level'], 85)
            # Manual mode returns manual fallback (60), not 0
            mode_p.write_text(json.dumps({'auto': False}), encoding='utf-8')
            snap_man = ctl.snapshot()
            self.assertFalse(snap_man['auto'])
            self.assertEqual(snap_man['level'], 60)
            # Self-heals if sysfs is raised externally despite stale phase file
            bl_p.write_text('3556\n', encoding='utf-8')
            self.assertEqual(ctl.snapshot()['level'], 80)
            # photo style (fixed_min=False) reads real sysfs even at 1400 (0%)
            ph_p.write_text(json.dumps({'phase': 'saver', 'style': 'photo', 'fixed_min': False}), encoding='utf-8')
            bl_p.write_text('1400\n', encoding='utf-8')
            self.assertEqual(ctl.snapshot()['level'], 0)

        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=10)
            m.HINT_PATH.write_text(json.dumps({
                'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                'idle': 300, 'saver_after': 60, 'saver_night_skip': False,
                'saver_style': 'flip',
            }), encoding='utf-8')
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 19000.0
                idle = lambda _m, _bl: False

                def preview_black(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 300, 'saver_after': 60, 'saver_night_skip': False,
                        'saver_style': 'flip', 'saver_preview_style': 'black', 'saver_preview_seq': 5,
                    }), encoding='utf-8')
                    return False

                def preview_classic(_m, _bl):
                    _m.HINT_PATH.write_text(json.dumps({
                        'hold': False, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 300, 'saver_after': 60, 'saver_night_skip': False,
                        'saver_style': 'flip', 'saver_preview_style': 'classic', 'saver_preview_seq': 6,
                    }), encoding='utf-8')
                    return False

                bl_hist = []

                def snap(fn):
                    def wrapped(_m, _bl):
                        r = fn(_m, _bl)
                        bl_hist.append(_bl[0])
                        return r
                    return wrapped

                steps = [
                    (day_wall + 1, base_mono + 1, snap(preview_black)),
                    (day_wall + 2, base_mono + 2, snap(preview_classic)),
                    (day_wall + 3, base_mono + 3, snap(idle)),
                ]
                _drive(m, bl, day_wall, base_mono, steps)
                msgs = self._recv_all(rx)
                ph_state = json.loads((td_p / 'thinksmart-screen-phase.json').read_text(encoding='utf-8'))
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [('saver', 'preview'), ('saver', 'preview')])
            self.assertEqual(bl_hist[1], m.MANUAL_MIN)
            self.assertEqual(bl_hist[2], m.MANUAL_MIN)
            self.assertEqual(ph_state, {'phase': 'saver', 'style': 'classic', 'fixed_min': True, 'preview': True})

        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            m, bl = _isolated_blanker(td_p, init_bl=3200)
            rx = self._open_dgram(m.PHASE_SOCKET)
            try:
                day_wall = self._day_epoch(14, 0)
                base_mono = 20000.0
                idle = lambda _m, _bl: False

                def hint_state(**kw):
                    d = {
                        'hold': False, 'ui_hold': True, 'dim': False, 'seq': 1, 'brightness': 80,
                        'idle': 300, 'saver_after': 60, 'saver_night_skip': True,
                        'saver_style': 'flip',
                    }
                    d.update(kw)
                    return lambda _m, _bl: (_m.HINT_PATH.write_text(json.dumps(d), encoding='utf-8'), False)[1]

                bl_hist = []

                def snap(fn):
                    def wrapped(_m, _bl):
                        r = fn(_m, _bl)
                        bl_hist.append(_bl[0])
                        return r
                    return wrapped

                steps = [
                    (day_wall + 1, base_mono + 1, snap(hint_state(saver_preview_style='flip', saver_preview_seq=10))),
                    (day_wall + 2, base_mono + 2, snap(hint_state(saver_style='black', saver_preview_style='', saver_preview_seq=10, saver_keep_seq=1))),
                    (day_wall + 3.6, base_mono + 3.6, snap(hint_state(saver_style='black', saver_preview_style='', saver_preview_seq=10, saver_keep_seq=2))),
                    (day_wall + 4.3, base_mono + 4.3, snap(idle)),
                    (day_wall + 5.8, base_mono + 5.8, snap(idle)),
                    (day_wall + 6.0, base_mono + 6.0, snap(idle)),
                ]
                _drive(m, bl, day_wall, base_mono, steps)
                msgs = self._recv_all(rx)
            finally:
                rx.close()

            self.assertEqual([(x['phase'], x['reason']) for x in msgs], [('saver', 'preview')])
            self.assertEqual(bl_hist[3], m.MANUAL_MIN)
            self.assertEqual(bl_hist[4], m.MANUAL_MIN)
            self.assertEqual(bl_hist[5], m.MANUAL_MIN)


class TestClientConfigAndWeb(unittest.IsolatedAsyncioTestCase):
    def test_01_device_normalize_and_screen_hint_serialization(self):
        dev_mod = _load_mod('ts_r45_dev', _resolve('/opt/thinksmart/client/current/thinksmart_client/device.py', 'device/xiaozhi-client/thinksmart_client/device.py'))
        cfg_mod = _load_mod('ts_r45_cfg', _resolve('/opt/thinksmart/client/current/thinksmart_client/config.py', 'device/xiaozhi-client/thinksmart_client/config.py'))

        self.assertEqual(cfg_mod.DEFAULTS['screensaver'], {'enabled': True, 'minutes': 2, 'style': 'flip'})
        defaults = dict(scheduled=False, start='06:30', end='23:00', brightness_mode='style', brightness=20)
        self.assertEqual(dev_mod.SCREENSAVER_STYLES, ('classic', 'flip', 'photo', 'market', 'muse', 'black'))
        s = dev_mod.normalize_screensaver(None, {'style': 'classic', 'minutes': 5, 'night_skip': False})
        self.assertEqual(s, {**defaults, 'enabled': True, 'minutes': 5, 'style': 'classic'})
        s_ph = dev_mod.normalize_screensaver(None, {'style': 'photo'})
        self.assertEqual(s_ph, {**defaults, 'enabled': True, 'minutes': 2, 'style': 'photo'})
        s_blk = dev_mod.normalize_screensaver(None, {'style': 'black'})
        self.assertEqual(s_blk, {**defaults, 'enabled': True, 'minutes': 2, 'style': 'black'})

        for bad in (
            {'enabled': 'yes'},
            {'night_skip': 1},
            {'minutes': True},
            {'minutes': 99},
            {'style': 'unknown'},
        ):
            with self.assertRaises(ValueError):
                dev_mod.normalize_screensaver(None, bad)

        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            old_hp = dev_mod.HINT_PATH
            dev_mod.HINT_PATH = td_p / 'thinksmart-screen.json'
            try:
                sc = dev_mod.Screen()
                sc.blank_after(420, {})
                sc.set_screensaver(120, s_blk, 'black')
                seq_before = sc._seq
                sc.set_ui_hold(True)
                sc.preview_screensaver('black')
                sc.keep_screensaver()
                data = json.loads(dev_mod.HINT_PATH.read_text('utf-8'))
                self.assertEqual(data['saver_after'], 120)
                self.assertNotIn('saver_night_skip', data)
                self.assertIsNone(data['saver_window'])
                self.assertEqual(data['saver_style'], 'black')
                self.assertEqual(data['saver_preview_style'], 'black')
                self.assertIs(data['ui_hold'], True)
                self.assertEqual(data['seq'], seq_before)
                self.assertEqual(data['idle'], 420)
                self.assertGreater(data['saver_preview_seq'], 0)
                self.assertGreater(data['saver_keep_seq'], 0)
            finally:
                dev_mod.HINT_PATH = old_hp

    async def test_02_client_web_screensaver_endpoints_and_sse(self):
        client_root = _resolve('/opt/thinksmart/client/current/thinksmart_client', 'device/xiaozhi-client/thinksmart_client').parent
        try:
            import aiohttp  # noqa: F401
            from aiohttp.test_utils import TestClient, TestServer
        except ImportError:
            self.skipTest('aiohttp not installed in this Python interpreter')

        sys.path.insert(0, str(client_root))
        try:
            import thinksmart_client.app as cli_app
            import thinksmart_client.config as cli_cfg
            import thinksmart_client.device as cli_dev
            import thinksmart_client.web as cli_web
        except ImportError as e:
            self.skipTest(f'client deps unavailable here ({e})')

        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            td_p = pathlib.Path(td)
            old_hint = cli_dev.HINT_PATH
            old_sock = cli_dev.PHASE_SOCKET
            old_cfg_path = cli_cfg.PATH
            cli_dev.HINT_PATH = td_p / 'thinksmart-screen.json'
            cli_dev.PHASE_SOCKET = td_p / 'thinksmart-screen-phase.sock'

            cli_cfg.PATH = td_p / 'config.json'

            class _FakeClient:
                _saver_after_seconds = cli_app.Client._saver_after_seconds
                _screen_off_seconds = cli_app.Client._screen_off_seconds
                set_screensaver = cli_app.Client.set_screensaver
                set_screen_off = cli_app.Client.set_screen_off
                _in_saver_night = staticmethod(lambda: False)
                preview_screensaver = cli_app.Client.preview_screensaver
                wake_screensaver = cli_app.Client.wake_screensaver
                keep_screensaver = cli_app.Client.keep_screensaver
                set_screensaver_hold = cli_app.Client.set_screensaver_hold
                _open_phase_socket = cli_app.Client._open_phase_socket
                _close_phase_socket = cli_app.Client._close_phase_socket
                _on_phase_dgram = cli_app.Client._on_phase_dgram
                def _invalidate_display_cache(self): pass

                def __init__(self):
                    self.loop = asyncio.get_running_loop()
                    self._idle_lock = asyncio.Lock()
                    self.cfg = dict(cli_cfg.DEFAULTS)
                    self.cfg['port'] = 8090
                    self.display = None
                    self.state = 'idle'
                    self.events = types.SimpleNamespace(queues=set(), no_level_queues=set(), published=[])
                    self.events.publish = lambda ev, data: self.events.published.append((ev, data))
                    self.screen = cli_dev.Screen()
                    self.screensaver = cli_dev.normalize_screensaver(None)
                    self.screen_off = cli_dev.normalize_screen_off(None)
                    self.screen_phase = 'awake'
                    self.screen_night = False
                    self._preview_style = None
                    self._screen_preview = False
                    self._phase_sock = None
                    self._phase_sock_path = cli_dev.PHASE_SOCKET
                    self.ring = None
                    self.volume = 50
                    self.alarms = types.SimpleNamespace(missed=[], items=[])
                    self.bt = types.SimpleNamespace(view=lambda: {'enabled': False, 'paired': [], 'connected': None})
                    self.hub = types.SimpleNamespace(connected=False)
                    self.models = {'current': None, 'options': []}
                    self.entry = 'default'
                    self.threads = {}
                    self.uploading = False
                    self.recognising = False
                    self.awaiting_text = False
                    self.keys = types.SimpleNamespace(mic_on=True)

                def set_state(self, state):
                    self.state = state

                async def _noop(self, *_a, **_kw):
                    return None
                wake = end = abort = ptt_start = ptt_stop = play_reports = _noop

                def view_entry(self):
                    return 'default'

                def alarm_view(self):
                    return {'synced': True, 'ringing': False, 'volume': 70, 'tone': 'coffee', 'tones': {}, 'missed': [], 'items': []}

                def brightness(self):
                    return {'level': 70, 'dimmed': False}

                def status(self):
                    return {
                        'state': self.state, 'connected': False, 'uploading': False,
                        'recognising': False, 'wake_busy': False, 'mic': True,
                        'brightness': self.brightness(), 'screen_off': self.screen_off,
                        'screensaver': self.screensaver, 'screen_phase': self.screen_phase,
                        'screen_night': self.screen_night,
                        'volume': self.volume,
                    }

            try:
                fc = _FakeClient()
                phase_file = fc._phase_sock_path.with_suffix('.json')
                phase_file.write_text('{"phase":"blank","scheduled":true}')
                fc._open_phase_socket()
                self.assertEqual(fc.screen_phase, 'blank')
                fc._close_phase_socket()
                phase_file.write_text('{"phase":"saver","style":"classic","preview":true}')
                fc._open_phase_socket()
                self.assertTrue(fc._screen_preview)
                self.assertEqual(fc._preview_style, 'classic')
                fc.screen.release(activity=False)
                self.assertEqual(json.loads(cli_dev.HINT_PATH.read_text())['saver_preview_style'], 'classic')
                fc._close_phase_socket()
                phase_file.unlink()
                fc._open_phase_socket()
                self.assertFalse(fc._screen_preview)
                self.assertEqual(fc.screen_phase, 'awake')
                st_sock = os.lstat(fc._phase_sock_path)
                self.assertEqual(st_sock.st_mode & 0o777, 0o600)

                app = cli_web.make_app(fc, display_ctl=types.SimpleNamespace(
                    snapshot=lambda: {'auto': False, 'level': 70, 'screen_on': True},
                    close=lambda: asyncio.sleep(0),
                ))
                async with TestClient(TestServer(app)) as cli:
                    r1 = await cli.post('/api/screensaver', json={'style': 'classic', 'minutes': 5, 'night_skip': False})
                    j1 = await r1.json()
                    self.assertEqual(r1.status, 200)
                    self.assertEqual(j1['screensaver'], cli_dev.normalize_screensaver({'minutes': 5, 'style': 'classic'}))
                    self.assertEqual(fc._screen_off_seconds(), 300)
                    r = await cli.post('/api/screen-off', json={'scheduled': True, 'start': '22:25', 'end': '06:40',
                                                                'wake_at_end': False, 'minutes': 3})
                    self.assertEqual(r.status, 200)
                    before = cli_dev.HINT_PATH.read_bytes()
                    self.assertEqual(json.loads(before)['idle_window'], [1345, 400])
                    for field in ({'enabled': 1}, {'start': '24:00'}, {'end': '22:25'}, {'minutes': False}, {'wake_at_end': 1}):
                        self.assertEqual((await cli.post('/api/screen-off', json=field)).status, 400)
                    self.assertEqual(cli_dev.HINT_PATH.read_bytes(), before)
                    r = await cli.post('/api/screensaver', json={'scheduled': True, 'start': '06:40', 'end': '22:25',
                                                                 'brightness_mode': 'custom', 'brightness': 0})
                    self.assertEqual(r.status, 200)
                    state = json.loads(cli_dev.HINT_PATH.read_text())
                    self.assertEqual((state['saver_window'], state['saver_level'], state['idle']), ([400, 1345], 0, 180))
                    self.assertFalse(state['wake_at_end'])
                    self.assertEqual(state['seq'], json.loads(before)['seq'])
                    self.assertEqual((await cli.post('/api/screen-off', json={'minutes': 5})).status, 200)
                    saved_cfg = json.loads(cli_cfg.PATH.read_text())
                    self.assertEqual(saved_cfg['screen_off']['start'], '22:25')
                    self.assertEqual(saved_cfg['screensaver']['brightness'], 0)

                    # Disk I/O errors must not report a successful change.
                    with mock.patch.object(cli_cfg, 'save', side_effect=OSError('disk full')):
                        self.assertEqual((await cli.post('/api/screen-off', json={'minutes': 30})).status, 503)
                        self.assertEqual((await cli.post('/api/screensaver', json={'minutes': 1})).status, 503)
                    self.assertEqual(fc.screen_off['minutes'], 5)
                    self.assertEqual(fc.screensaver['minutes'], 5)
                    with mock.patch.object(fc.screen, '_write', return_value=False):
                        ack = await cli.post('/api/screen-off', json={'minutes': 3})
                        self.assertTrue((await ack.json())['pending'])
                    await asyncio.sleep(1.15)
                    self.assertFalse(fc.screen.sync_pending)
                    self.assertEqual(json.loads(cli_dev.HINT_PATH.read_text())['idle'], 180)
                    # A web edit may have been persisted while the client
                    # could not answer. A partial edit must use the disk copy.
                    cfg = json.loads(cli_cfg.PATH.read_text())
                    cfg['screen_off'].update(end='07:10', wake_at_end=True)
                    cfg['screensaver'].update(brightness=41, end='22:40')
                    cfg['untouched'] = 'abc'
                    cli_cfg.PATH.write_text(json.dumps(cfg))
                    changed = await cli.post('/api/screen-off', json={'start':'23:10'})
                    self.assertEqual((await changed.json())['screen_off']['end'], '07:10')
                    changed = await cli.post('/api/screensaver', json={'minutes': 2})
                    self.assertEqual((await changed.json())['screensaver']['brightness'], 41)
                    self.assertEqual(json.loads(cli_cfg.PATH.read_text())['untouched'], 'abc')
                    hint = json.loads(cli_dev.HINT_PATH.read_text())
                    self.assertEqual((hint['idle_window'], hint['saver_window']), ([1390,430],[400,1360]))
                    self.assertEqual((hint['wake_at_end'], hint['saver_level']), (True,41))
                    self.assertEqual((await cli.post('/api/screen-off', json={'start':'07:10'})).status, 400)
                    healthy = cli_cfg.PATH.read_bytes()
                    for broken in (b'{"partial":', b'[]'):
                        cli_cfg.PATH.write_bytes(broken)
                        for endpoint in ('screen-off','screensaver'):
                            response = await cli.post('/api/' + endpoint, json={'enabled':False})
                            self.assertEqual(response.status, 503)
                            self.assertEqual(cli_cfg.PATH.read_bytes(), broken)
                            self.assertEqual(json.loads(cli_dev.HINT_PATH.read_text()), hint)
                    cli_cfg.PATH.write_bytes(healthy)
                    r_photo = await cli.post('/api/screensaver/hold', json={'hold': False, 'why': 'photo'})
                    self.assertEqual(r_photo.status, 200)
                    state = json.loads(cli_dev.HINT_PATH.read_text())
                    self.assertTrue(state['saver_suspended'])
                    self.assertFalse(state['ui_hold'])
                    await cli.post('/api/screensaver/hold', json={'hold': False})
                    self.assertFalse(json.loads(cli_dev.HINT_PATH.read_text())['saver_suspended'])
                    r_bad = await cli.post('/api/screensaver', json={'style': 'invalid'})
                    self.assertEqual(r_bad.status, 400)

                    # Origin check rejection
                    r_org = await cli.post('/api/screensaver', json={'style': 'flip'}, headers={'Origin': 'https://evil.example'})
                    self.assertEqual(r_org.status, 403)

                    for overlay in ('intercom-call-active', 'uxplay-mirroring-active'):
                        marker = td_p / overlay
                        marker.touch()
                        try:
                            before = cli_dev.HINT_PATH.read_bytes()
                            blocked = await cli.post('/api/screensaver/preview', json={'style': 'flip'})
                            self.assertEqual(blocked.status, 400)
                            self.assertEqual(fc.screen_phase, 'awake')
                            self.assertEqual(cli_dev.HINT_PATH.read_bytes(), before)
                        finally:
                            marker.unlink()

                    r_prev = await cli.post('/api/screensaver/preview', json={'style': 'flip'})
                    self.assertEqual(r_prev.status, 200)
                    self.assertEqual(fc.screen_phase, 'saver')
                    self.assertEqual(fc._preview_style, 'flip')
                    with mock.patch.object(fc.screen, '_write', return_value=False):
                        before = len(fc.events.published)
                        for action in ('wake', 'keep'):
                            reply = await cli.post('/api/screensaver/' + action)
                            self.assertEqual(reply.status, 503)
                        self.assertEqual(fc.screen_phase, 'saver')
                        self.assertEqual(fc.screen.saver_preview_style, 'flip')
                        self.assertEqual(len(fc.events.published), before)
                    await cli.post('/api/screensaver', json={'brightness': 35})
                    self.assertEqual(json.loads(cli_dev.HINT_PATH.read_text())['saver_preview_style'], 'flip')

                    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as tx:
                        tx.sendto(json.dumps({'phase': 'saver', 'night': False, 'reason': 'preview'}).encode('utf-8'), str(fc._phase_sock_path))
                    await asyncio.sleep(0.05)
                    self.assertEqual(fc.events.published[-1], ('screen', {
                        'phase': 'saver', 'night': False, 'reason': 'preview', 'style': 'flip', 'preview': True,
                    }))

                    # Swiping to change style during preview keeps preview & night flags intact
                    r_sw = await cli.post('/api/screensaver', json={'style': 'classic'})
                    self.assertEqual(r_sw.status, 200)
                    self.assertEqual(fc.events.published[-1], ('screen', {
                        'phase': 'saver', 'night': False, 'style': 'classic', 'reason': 'style', 'preview': True,
                    }))

                    # The response and screen event agree on night mode, including after swiping.
                    fc._in_saver_night = lambda: True
                    r_nprev = await cli.post('/api/screensaver/preview', json={'style': 'flip'})
                    j_nprev = await r_nprev.json()
                    self.assertEqual(r_nprev.status, 200)
                    self.assertEqual(j_nprev, {'ok': True, 'phase': 'saver', 'style': 'flip', 'night': True})
                    self.assertTrue(fc.screen_night)
                    self.assertEqual(fc.events.published[-1], ('screen', {
                        'phase': 'saver', 'night': True, 'style': 'flip', 'preview': True, 'reason': 'preview',
                    }))
                    r_nsw = await cli.post('/api/screensaver', json={'style': 'classic'})
                    self.assertEqual(r_nsw.status, 200)
                    self.assertEqual(fc.events.published[-1], ('screen', {
                        'phase': 'saver', 'night': True, 'style': 'classic', 'reason': 'style', 'preview': True,
                    }))

                    # Swiping style during preview while screensaver.enabled=False must NOT kill preview
                    await cli.post('/api/screensaver', json={'enabled': False})
                    self.assertEqual(fc.screen_phase, 'saver')
                    r_dis_sw = await cli.post('/api/screensaver', json={'style': 'black'})
                    self.assertEqual(r_dis_sw.status, 200)
                    self.assertEqual(fc.screen_phase, 'saver')
                    self.assertEqual(fc.events.published[-1], ('screen', {
                        'phase': 'saver', 'night': True, 'style': 'black', 'reason': 'style', 'preview': True,
                    }))
                    before_keep = fc.screen.saver_keep_seq
                    await cli.post('/api/screensaver', json={'enabled': True, 'style': 'classic'})
                    self.assertEqual(fc.screen.saver_keep_seq, before_keep)

                    r_hold = await cli.post('/api/screensaver/hold', json={'hold': True})
                    self.assertEqual(r_hold.status, 200)
                    self.assertEqual(await r_hold.json(), {'ok': True, 'hold': True})
                    self.assertTrue(fc.screen.ui_hold)
                    r_hold_bad = await cli.post('/api/screensaver/hold', json={'hold': 'yes'})
                    self.assertEqual(r_hold_bad.status, 400)
                    r_hold_org = await cli.post('/api/screensaver/hold', json={'hold': False}, headers={'Origin': 'https://evil.example'})
                    self.assertEqual(r_hold_org.status, 403)
                    with mock.patch.object(fc.screen, '_write', return_value=False):
                        r_hold_fail = await cli.post('/api/screensaver/hold', json={'hold': False})
                        self.assertEqual(r_hold_fail.status, 503)
                        self.assertTrue(fc.screen.ui_hold)
                        r_prev_fail = await cli.post('/api/screensaver/preview', json={'style': 'flip'})
                        self.assertEqual(r_prev_fail.status, 503)
                        self.assertEqual(fc._preview_style, 'classic')
                    r_unhold = await cli.post('/api/screensaver/hold', json={'hold': False})
                    self.assertEqual(r_unhold.status, 200)
                    self.assertFalse(fc.screen.ui_hold)

                    r_keep = await cli.post('/api/screensaver/keep', json={})
                    self.assertEqual(r_keep.status, 200)

                    r_wake = await cli.post('/api/screensaver/wake', json={})
                    self.assertEqual(r_wake.status, 200)
                    self.assertEqual(fc.screen_phase, 'awake')
                    self.assertFalse(fc.screen_night)
                    self.assertIsNone(fc._preview_style)

                    r_blk = await cli.post('/api/screensaver', json={'style': 'black'})
                    j_blk = await r_blk.json()
                    self.assertEqual(r_blk.status, 200)
                    self.assertEqual(j_blk['screensaver']['style'], 'black')
                    r_blk_prev = await cli.post('/api/screensaver/preview', json={'style': 'black'})
                    self.assertEqual(r_blk_prev.status, 200)
                    self.assertEqual(await r_blk_prev.json(), {'ok': True, 'phase': 'saver', 'style': 'black', 'night': True})
                    self.assertEqual(fc.events.published[-1], ('screen', {
                        'phase': 'saver', 'night': True, 'style': 'black', 'preview': True, 'reason': 'preview',
                    }))
                    await cli.post('/api/screensaver/wake', json={})
                    fc._in_saver_night = lambda: False
                    await cli.post('/api/screensaver', json={'style': 'classic'})

                    # Verify AF_UNIX datagram socket -> SSE 'screen' event path
                    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as tx:
                        tx.sendto(json.dumps({'phase': 'blank', 'night': True, 'reason': 'night_skip'}).encode('utf-8'), str(fc._phase_sock_path))
                    await asyncio.sleep(0.05)
                    self.assertEqual(fc.screen_phase, 'blank')
                    self.assertTrue(fc.screen_night)
                    self.assertEqual(fc.events.published[-1], ('screen', {
                        'phase': 'blank', 'night': True, 'reason': 'night_skip', 'style': 'classic',
                    }))
            finally:
                fc._close_phase_socket()
                cli_cfg.PATH = old_cfg_path
                cli_dev.HINT_PATH = old_hint
                cli_dev.PHASE_SOCKET = old_sock


class TestScreensaverFrontendInvariants(unittest.TestCase):
    def test_01_overlay_pure_black_both_styles_and_orientations(self):
        ov_path = _resolve('/usr/local/share/thinksmart-monitor/home_overlay.js', 'device/monitor/web/home_overlay.js')
        txt = ov_path.read_text('utf-8')
        self.assertIn(':not(#tsSaverLayer)', txt)
        self.assertIn('#tsSaverLayer{', txt)
        self.assertNotIn('html.ts-light #tsSaverLayer{', txt)
        self.assertIn('#tsSaverLayer.on{opacity:1;visibility:visible;pointer-events:auto', txt)
        self.assertIn('background:#000!important', txt)
        self.assertIn('html.ts-portrait #tsSaverLayer', txt)
        self.assertIn('html.ts-portrait.ts-rot270 #tsSaverLayer', txt)
        self.assertIn('[data-style="classic"]', txt)
        self.assertIn('[data-style="flip"]', txt)
        self.assertIn('#tsSaverLayer[data-style="black"] .ts-sv-stage{display:none!important}', txt)
        self.assertIn('#tsSaverLayer:not(.on)[data-style="photo"] .ts-sv-stage{display:none!important}', txt)
        self.assertIn('#tsSaverLayer.blank-dim .ts-svp-layer{transition:none}', txt)
        self.assertIn('tsSvFlipTop', txt)
        self.assertIn('tsSvFlipBot', txt)
        self.assertIn('.ts-sv-pin-l', txt)
        self.assertIn("addEventListener('ts-screen-phase'", txt)
        self.assertIn('/api/screensaver/wake', txt)
        self.assertIn('/api/screensaver/keep', txt)
        self.assertIn('/api/screensaver/hold', txt)
        self.assertIn('lastHomeSaver', txt)
        self.assertIn('svLastShiftKey', txt)
        self.assertIn('clearTimeout(c._ft); c._ft = 0;', txt)
        self.assertIn('html.ts-saver-on #tsVoiceCard,html.ts-saver-on #tsMsgCard,html.ts-saver-on #tsOrHint', txt)
        self.assertIn('html.ts-saver-on #tsRotCover{background:#000!important}', txt)
        self.assertIn('svLocalWakeUntil', txt)
        self.assertIn('isSaverOn', txt)
        self.assertIn("d.reason === 'Input detected' || d.reason === 'Touch detected'", txt)
        self.assertIn("const initSt = window.__tsUi?.status;", txt)

    def test_02_settings_ui_and_home_hooks(self):
        v2_html = _resolve('/opt/thinksmart/client/current/web/v2/index.html', 'device/xiaozhi-client/web/v2/index.html').read_text('utf-8')
        v2_css = _resolve('/opt/thinksmart/client/current/web/v2/app.css', 'device/xiaozhi-client/web/v2/app.css').read_text('utf-8')
        v2_js = _resolve('/opt/thinksmart/client/current/web/v2/app.js', 'device/xiaozhi-client/web/v2/app.js').read_text('utf-8')
        home_html = _resolve('/usr/local/share/thinksmart-home/index.html', 'device/home/web/index.html').read_text('utf-8')

        for must_id in ('svSwitch', 'svStyleSeg', 'svPreviewBtn', 'svMinutes', 'svSchedule', 'offSwitch', 'offMinutes', 'offSchedule', 'offWake', 'svLevel'):
            self.assertIn(f'id="{must_id}"', v2_html)
        self.assertIn('data-sv-style="classic"', v2_html)
        self.assertIn('data-sv-style="flip"', v2_html)
        self.assertIn('data-sv-style="black">纯黑</button>', v2_html)
        self.assertNotIn('svNightSwitch', v2_html + v2_js)
        self.assertIn('纯黑只显示黑色画面', v2_html)
        self.assertIn('html.ts-portrait #svStyleSeg', v2_css)      # 样式按两行排（r118），横竖屏各有列数
        self.assertIn('svStyleGrid()', v2_js)
        self.assertIn("'/api/screensaver'", v2_js)
        self.assertIn("'/api/screensaver/preview'", v2_js)
        self.assertIn('isSaverOrBlank()', v2_js)
        self.assertIn('svSaveQueue', v2_js)
        m_prev = re.search(r"\$\('svPreviewBtn'\)\.addEventListener\('click'.*?\n\}\);", v2_js, re.S)
        self.assertIsNotNone(m_prev)
        prev_block = m_prev.group(0)
        self.assertIn('handlers.screen(', prev_block)
        self.assertIn('blurSheetInput()', prev_block)
        self.assertNotIn('settingsClose', prev_block)
        self.assertIn('renderScreensaver()', v2_js)
        self.assertIn("new CustomEvent('ts-screen-phase'", v2_js)
        self.assertIn('screen_night', v2_js)
        self.assertIn('_syncXzClockOnWake()', v2_js)
        self.assertIn('syncSaverMeta(', home_html)
        self.assertIn('syncSaverHold()', home_html)

    def test_03_black_style_js_zero_ticks_and_three_way_swipe(self):
        r46_path = HERE / 'test_r46_screensaver_claude_20261210.py'
        if not r46_path.is_file():
            self.skipTest('test_r46 helper unavailable alongside test_r45')
        r46 = _load_mod('ts_r45_r46_js', r46_path)
        ov_txt = _resolve('/usr/local/share/thinksmart-monitor/home_overlay.js', 'device/monitor/web/home_overlay.js').read_text('utf-8')
        js_scenes = r"""
        { // black style: zero saverTick wakeups across 5 minutes; blank preview works even if saver disabled
          const s = make({ cfg: { style: 'black' } }); s.phase('saver');
          const initStyle = s.look().style;
          s.run(5 * 60000);
          out.blackTicks = { style: initStyle, ticks: s.homeMsgs.length };
          // left swipe black -> photo resumes clock & home ticks
          s.down(330, 300); s.move(200, 302); s.up(200, 302);
          const pillToPrev = s.els.tsSvPill.textContent;
          const styleAfterLeft = s.look().style;
          s.run(65000);
          out.resumeFromBlack = { pillToPrev, styleAfterLeft, ticksAfterResume: s.homeMsgs.filter(m => m.saverTick).length };
          const p = make({ cfg: { enabled: false, style: 'flip' } }); p.phase('blank', 'preview', { preview: true, style: 'black' });
          out.blankPreview = p.look();
        }
        { // 4-way right swipe: classic -> flip -> photo -> black -> classic; left from classic -> black
          const s = make({ cfg: { style: 'classic' } }); s.phase('saver');
          const rSwipe = (x0, x1) => {
            s.down(x0, 300); s.run(30); s.move((x0 + x1) / 2, 302); s.run(30); s.move(x1, 304); s.up(x1, 304);
            return [s.look().style, s.els.tsSvPill.textContent];
          };
          const a = rSwipe(200, 330);
          const b = rSwipe(200, 330);
          const c = rSwipe(200, 330);
          const d = rSwipe(200, 330);
          const e = rSwipe(330, 200);
          out.ring = { steps: [a, b, c, d, e], posts: s.posts.filter(p => p[0] === '/api/screensaver').map(p => p[1].style) };
        }
        { // Audit races: stale style SSE echo after rapid swipe or tap-to-wake must not revert or resurrect saver
          const s = make({ cfg: { style: 'classic' } }); s.phase('saver');
          s.down(200, 300); s.move(330, 302); s.up(330, 302);  // -> flip
          s.down(200, 300); s.move(330, 302); s.up(330, 302);  // -> photo
          s.phase('saver', 'style', { style: 'flip' });        // stale echo from swipe 1 ignored!
          const afterStaleSwipe = s.look().style;
          // Simulate photo active then tap-to-wake: has-photos persists during the .22s fade and is cleared after 420ms (a busy
          // main thread starts the fade late: clearing sooner would let the flip clock shine through); stale style SSE ignored!
          s.layer.classList.add('has-photos');
          s.down(300, 300); s.up(300, 300);
          const duringFadeHasPhotos = s.layer.classList.contains('has-photos');
          s.phase('saver', 'style', { style: 'photo' });       // delayed echo after tap-to-wake ignored!
          const afterStaleWakeEcho = s.look().on;
          s.run(440);
          const afterFadeHasPhotos = s.layer.classList.contains('has-photos');
          out.races = { afterStaleSwipe, duringFadeHasPhotos, afterStaleWakeEcho, afterFadeHasPhotos };
        }
        var __out = JSON.stringify(out);
        """
        src = r46.HARNESS.replace('/*HELPERS*/', r46.notice_helpers(ov_txt)).replace('/*BLOCK*/', r46.saver_block(ov_txt)) + js_scenes
        res = r46.run_js(src)
        if res is None:
            self.skipTest('no JavaScriptCore available')
        self.assertEqual(res['blackTicks'], {'style': 'black', 'ticks': 0})
        self.assertEqual((res['blankPreview']['on'], res['blankPreview']['dim'], res['blankPreview']['style']), (True, True, 'black'))
        self.assertEqual(res['resumeFromBlack']['pillToPrev'], '电子相框')
        self.assertEqual(res['resumeFromBlack']['styleAfterLeft'], 'photo')
        self.assertGreaterEqual(res['resumeFromBlack']['ticksAfterResume'], 1)
        self.assertEqual(res['ring']['steps'], [
            ['flip', '翻页时钟'],
            ['photo', '电子相框'],
            ['black', '纯黑'],
            ['classic', '大时钟'],
            ['black', '纯黑'],
        ])
        # All five gestures above run in one JS task, before the first
        # response. The async HoldPage tests also check the final commit.
        self.assertEqual(res['ring']['posts'], ['flip'])
        self.assertEqual(res['races'], {
            'afterStaleSwipe': 'photo',
            'duringFadeHasPhotos': True,
            'afterStaleWakeEcho': False,
            'afterFadeHasPhotos': False,
        })


if __name__ == '__main__':
    unittest.main()
