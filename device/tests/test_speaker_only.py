import sys
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

with patch.object(sys, 'path', [str(Path(__file__).parents[1] / 'xiaozhi-client'), *sys.path]):
    from thinksmart_client import net_ctl, config


class SpeakerMode(unittest.TestCase):
    def setUp(self):
        self.status = dict(ok=True, streaming=False, mirroring=False,
                           running=True, speaker_available=True)
        self.saved = []
        def save(_merge):
            self.saved.append(_merge({})['airplay_speaker'])
        for p in (patch.object(net_ctl, 'airplay_status_sync', return_value=self.status),
                  patch.object(net_ctl, 'speaker_mode', return_value=False),
                  patch.object(config, 'save', side_effect=save),
                  patch.object(net_ctl.time, 'sleep'),
                  patch.object(net_ctl.os.path, 'exists', return_value=False)):
            p.start()
            self.addCleanup(p.stop)

    def test_busy_or_missing(self):
        for k in ('streaming', 'mirroring', 'speaker_available'):
            with patch.dict(self.status, {k: not self.status[k]}):
                self.assertFalse(net_ctl.switch_speaker_sync(True)['ok'])
        self.assertEqual(self.saved, [])

    def test_disabled_stays_off(self):
        self.status['running'] = False
        with patch.object(net_ctl.subprocess, 'run') as run:
            net_ctl.switch_speaker_sync(True)
            run.assert_not_called()
        self.assertEqual(self.saved, [True])

    def test_receiver_and_rollback(self):
        with patch.object(net_ctl.subprocess, 'run'), patch.object(
                net_ctl, '_receiver_running', side_effect=lambda speaker, env: not speaker):
            result = net_ctl.switch_speaker_sync(True)
            self.assertFalse(result['ok'])
            self.assertEqual(self.saved, [True, False])

    def test_recover_after_package_removed(self):
        self.status['speaker_available'] = False
        with patch.object(net_ctl, 'speaker_mode', return_value=True), patch.object(
                net_ctl.subprocess, 'run'), patch.object(net_ctl, '_receiver_running', return_value=True):
            self.assertTrue(net_ctl.switch_speaker_sync(False)['ok'])
            self.assertEqual(self.saved, [False])

    def test_call_and_noop(self):
        with patch.object(net_ctl.os.path, 'exists', return_value=True):
            self.assertFalse(net_ctl.switch_speaker_sync(True)['ok'])
            self.assertTrue(net_ctl.switch_speaker_sync(False)['ok'])
        self.assertEqual(self.saved, [])

    def test_unconfirmed_rollback(self):
        with patch.object(net_ctl.subprocess, 'run', side_effect=OSError):
            result = net_ctl.switch_speaker_sync(True)
            self.assertIn('恢复未确认', result['error'])
            self.assertEqual(self.saved, [True, False])

    def test_success_checks_receiver_twice(self):
        with patch.object(net_ctl.subprocess, 'run'), patch.object(
                net_ctl, '_receiver_running', return_value=True) as ready:
            self.assertTrue(net_ctl.switch_speaker_sync(True)['ok'])
            self.assertEqual(self.saved, [True])
            self.assertEqual(ready.call_count, 2)

    def test_match_only_supervisor_child(self):
        with patch.object(net_ctl.subprocess, 'run', return_value=MagicMock(
                stdout='1234', returncode=0)) as run:
            self.assertTrue(net_ctl._receiver_running(True, {}))
            self.assertEqual(run.call_args.args[0], ['pgrep', '-P', '1234', '-x', 'shairport-sync'])


class AirPlayTwo(unittest.TestCase):
    def test_backend_and_audio_only_entry(self):
        import tempfile
        from device.tests.test_airplay_single import BIN, load_module
        with patch.object(sys, 'path', [str(BIN.parents[1] / 'kiosk'), *sys.path]):
            ap = load_module(BIN / 'thinksmart-airplay.py')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.object(ap, 'SPEAKER_ROOT', root):
                self.assertFalse(ap.speaker_ready())
                for name in ('nqptp', 'shairport-sync'):
                    (root / name).touch(mode=0o755)
                with patch.object(ap.subprocess, 'run', return_value=MagicMock(returncode=1)):
                    self.assertFalse(ap.speaker_ready())
                with patch.object(ap.subprocess, 'run', return_value=MagicMock(returncode=0)):
                    self.assertTrue(ap.speaker_ready())
            with self.assertRaises(ValueError):
                ap.speaker_config(Path('/bad;hook'))
            cfg = ap.speaker_config(root / 'playing')
            self.assertIn('volume_range_db = 45;', cfg)
            self.assertIn('output_backend = "pulseaudio";', cfg)
            self.assertNotIn('ignore_volume_control', cfg)
            self.assertNotIn('volume_max_db', cfg)
            self.assertIn(f'/usr/bin/touch {root}/playing', cfg)
            with patch.object(ap, 'MIRROR_FLAG_PATH', root / 'mirror'), \
                    patch.object(ap, 'set_audio_active'), patch.object(ap, 'set_webkit_paused'), \
                    patch.object(ap, 'request_hardware_turbo'), \
                    patch.object(ap, '_read_client_cfg', return_value={'airplay_speaker': True}), \
                    patch.object(ap, 'run_speaker', return_value=0) as speaker, \
                    patch.object(ap, 'build_cmd') as video:
                self.assertEqual(ap.main(), 0)
                speaker.assert_called_once()
                video.assert_not_called()


@unittest.skipUnless((Path(__file__).resolve().parents[2] / 'tools/airplay2/build.py').is_file(),
                     'requires the source checkout')
class SpeakerPackage(unittest.TestCase):
    def test_corrupt_source_never_extracted(self):
        import tempfile
        from tools.airplay2 import build
        with tempfile.TemporaryDirectory() as temp, patch.object(build.subprocess, 'run') as run:
            root = Path(temp)
            work = root / 'build'
            work.mkdir()
            for name in build.SOURCES:
                (root / (name + '.tar.gz')).write_bytes(b'bad archive')
                with self.assertRaisesRegex(ValueError, 'SHA256 mismatch'):
                    build.unpack(name, work, root)
            run.assert_not_called()
