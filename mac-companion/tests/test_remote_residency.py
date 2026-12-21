"""Run without a GPU, model weights, recordings, or a live server."""
from __future__ import annotations

import ast
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock, call


SOURCE = Path(__file__).resolve().parents[1] / 'voice-server/server.py'


class RemoteResidency(unittest.TestCase):
    def setUp(self):
        method = next(n for n in ast.parse(SOURCE.read_text()).body
                      if isinstance(n, ast.FunctionDef) and n.name == '_prefetch_remote_stage')
        self.clock = 0.
        self.mx = Mock()
        self.mx.device_info.return_value = dict(memory_size=32 << 30, max_recommended_working_set_size=20 << 30)
        self.mx.set_wired_limit.return_value = 0
        self.lock = threading.Lock()
        self.ns = dict(mx=self.mx, time=Mock(monotonic=lambda: self.clock, sleep=Mock(side_effect=self.advance)),
                       _memory_pressure_level=Mock(return_value=2), _active_asr_count=0,
                       _active_translation_count=0, _tts_session_lock=threading.Lock(),
                       _gpu_lock=self.lock, _last_asr_activity_time=1,
                       _touch_mlx_weights_once=Mock(return_value=125.), logger=Mock())
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(SOURCE), 'exec'), self.ns)
        self.prepare = self.ns['_prefetch_remote_stage']

    def advance(self, secs):
        self.assertFalse(self.lock.locked())
        self.clock += secs

    def tearDown(self):
        self.assertFalse(self.lock.locked())

    def test_idle_press_expires(self):
        self.assertEqual(self.prepare('asr'), 125.)
        self.assertTrue(3 <= self.clock < 3.21)
        self.assertEqual(self.mx.set_wired_limit.call_args_list, [call(2496 << 20), call(0)])

    def test_recognition_or_critical_pressure_releases_early(self):
        def arrive(elapsed):
            self.advance(elapsed)
            self.ns['_last_asr_activity_time'] += 1
        self.ns['time'].sleep.side_effect = arrive
        self.prepare('asr')
        self.ns['time'].sleep.side_effect = self.advance
        self.ns['_memory_pressure_level'].side_effect = [2, 4]
        self.prepare('asr')
        self.assertLess(self.clock, .5)
        self.assertEqual(self.mx.set_wired_limit.call_args_list, [call(2496 << 20), call(0)] * 2)

    def test_existing_limit_and_failure_restore(self):
        self.mx.set_wired_limit.return_value = 123
        self.prepare('asr')
        self.mx.set_wired_limit.assert_called_with(123)
        self.mx.set_wired_limit.return_value = 0
        self.ns['_touch_mlx_weights_once'].side_effect = ValueError
        with self.assertRaises(ValueError):
            self.prepare('asr')
        self.mx.set_wired_limit.assert_called_with(0)

    def test_unrelated_or_busy_paths_never_request_residency(self):
        for stage, level in [('tts', 2), ('asr', 1), ('asr', 4), ('asr', 0)]:
            self.ns['_memory_pressure_level'].return_value = level
            self.prepare(stage)
        self.ns['_memory_pressure_level'].return_value = 2
        with self.lock:
            self.assertEqual(self.prepare('asr'), -1)
        self.ns['_active_asr_count'] = 1
        self.assertEqual(self.prepare('asr'), -1)
        self.ns['_active_asr_count'] = 0
        self.mx.device_info.return_value['memory_size'] = 16 << 30
        self.prepare('asr')
        self.mx.set_wired_limit.assert_not_called()

    def test_unsupported_metal_falls_back(self):
        self.mx.set_wired_limit.side_effect = RuntimeError
        self.assertEqual(self.prepare('asr'), 125.)
        self.ns['_touch_mlx_weights_once'].assert_called_once_with('asr')
