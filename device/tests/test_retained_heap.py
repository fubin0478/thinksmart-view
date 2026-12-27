import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[1] / "xiaozhi-hub/main/xiaozhi-server/core/utils/retained_heap.py"
spec = importlib.util.spec_from_file_location("retained_heap", path)
heap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(heap)


class TestIdleTrim(unittest.TestCase):
    def setUp(self):
        self.work = heap.IdleTrim()
        self.trim = Mock(return_value=False)
        self.timer = self.mock(heap.threading, "Timer")
        self.clock = self.mock(heap.time, "monotonic")
        self.clock.return_value = 100

    def mock(self, target, key):
        p = patch.object(target, key)
        self.addCleanup(p.stop)
        return p.start()

    def test_coalesce_and_stop(self):
        self.mock(heap, "_idle").return_value = True
        self.work.start(self.trim)
        with self.work.decoding():
            self.clock.return_value = 108
            self.work._check()
            self.trim.assert_not_called()
        self.clock.return_value = 112
        self.work._check()
        self.trim.assert_not_called()
        self.clock.return_value = 116
        self.work._check()
        with self.work.decoding():
            pass
        self.assertFalse(self.work.pending)
        self.trim.assert_called_once()

    def test_second_pass_and_cooldown(self):
        self.mock(heap, "_idle").return_value = True
        self.work.start(self.trim)
        self.clock.return_value = 108
        self.work._check()
        with self.work.decoding():
            pass
        self.clock.return_value = 118
        self.work._check()
        self.trim.assert_called_once()
        self.clock.return_value = 139
        self.work._check()
        self.assertEqual(self.trim.call_count, 2)

    def test_timeout_bounded(self):
        self.mock(heap, "_idle").side_effect = TimeoutError
        self.work.start(self.trim)
        self.work._check()
        self.assertTrue(self.work.pending)
        self.clock.return_value = 220
        self.work._check()
        self.assertFalse(self.work.pending)
        self.trim.assert_not_called()

    def test_disabled(self):
        with self.assertRaises(ValueError), self.work.decoding():
            raise ValueError
        self.assertEqual(self.work.active, 0)
        self.timer.assert_not_called()

    def test_failed_decode_does_not_consume_first_success(self):
        self.mock(heap, "_idle").return_value = True
        self.work.start(self.trim)
        self.clock.return_value = 108
        self.work._check()
        with self.assertRaises(ValueError), self.work.decoding():
            raise ValueError
        self.assertFalse(self.work.pending)
        with self.work.decoding():
            pass
        self.assertTrue(self.work.pending)

    def test_busy(self):
        connections = []
        registry = SimpleNamespace(all_connections=lambda: connections)
        event = {"status": {"state": "idle"}, "alarms": {}}
        music = {"playing": False}
        with patch.dict(sys.modules, {"core.admin.connections": registry}), patch.object(
            heap, "_local", side_effect=lambda port, *a, **kw: music if port == 8091 else event
        ), patch.object(Path, "exists", return_value=False) as marker:
            self.assertTrue(heap._idle())
            connections.append(SimpleNamespace(_client_listening=True))
            self.assertFalse(heap._idle())
            connections.clear()
            event["status"]["wake_busy"] = True
            self.assertFalse(heap._idle())
            event["status"]["wake_busy"] = False
            music["playing"] = True
            self.assertFalse(heap._idle())
            music["playing"] = False
            marker.return_value = True
            self.assertFalse(heap._idle())
