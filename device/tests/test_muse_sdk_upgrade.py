"""Exercise the Muse SDK switch and diagnostic feed without a phone or network."""
from __future__ import annotations

from contextlib import ExitStack
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import logging
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SYSTEM = Path(__file__).resolve().parents[1] / 'system'
SBIN = SYSTEM / 'sbin' if SYSTEM.is_dir() else Path('/usr/local/sbin')
REV = 'abcde123' * 5


def load(name):
    loader = SourceFileLoader(name, str(SBIN / ('thinksmart-muse-' + name)))
    mod = module_from_spec(spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


ctl, runner = load('ctl'), load('run')
import thinksmart_deps as deps


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.live = self.root / 'venv'
        self.new = self.root / '.venv.installing'
        self.old = self.root / '.venv.old'
        for path in [self.live, self.new]:
            meta = path / 'lib/python3.12/site-packages/musegadget-0.1.0.dist-info'
            meta.mkdir(parents=True)
            (meta / 'METADATA').write_text('Version: 0.1.0\n')
            (path / 'bin').mkdir()
            (path / 'bin/python').touch()
        (self.live / 'original').touch()
        for name, val in {'_service_state': (True, 'active'), '_read_pairing_summary': (True, '', ''),
                          '_ctl_run_dir': self.root / 'run', '_voice_unit_is_active': False,
                          '_read_pair_state': {}, '_venv_dir': self.live,
                          '_probe_socket': (True, False, '', 'not connected to the Muse')}.items():
            stack.enter_context(patch.object(ctl, name, return_value=val))
        stack.enter_context(patch.object(ctl.time, 'sleep'))
        self.calls = []
        self.run = stack.enter_context(patch.object(ctl, '_run_cmd', side_effect=self.command))

    def command(self, argv, **kwargs):
        if argv[0] == 'systemctl':
            self.calls.append(argv[1])
        return subprocess.CompletedProcess(argv, 0)

    def switch(self):
        return ctl._activate_sdk(self.live, self.new, REV)

    def test_device_is_ready_while_cloud_sleeps(self):
        self.assertTrue(self.switch()[0])
        self.assertEqual(self.calls, ['stop', 'start'])
        self.assertEqual(ctl._read_installed_sdk_meta(), ('0.1.0', REV))
        self.assertFalse(self.old.exists())

    def test_socket_failure_restores_previous_environment_and_service(self):
        ctl._probe_socket.side_effect = [(True, False, '', 'invalid_reply')] * 10 + [(True, True, '', '')] * 2
        ok, msg = self.switch()
        self.assertFalse(ok)
        self.assertIn('已回滚', msg)
        self.assertEqual(self.calls, ['stop', 'start', 'stop', 'start'])
        self.assertTrue((self.live / 'original').exists())
        self.assertFalse(self.old.exists())
        self.assertEqual(ctl._read_installed_sdk_meta()[1], '')

    def test_failed_switch_and_failed_restore_keep_only_backup(self):
        replace = os.replace

        def fail(src, dst):
            if dst == self.live:
                raise OSError('rename failed')
            replace(src, dst)

        with patch.object(ctl.os, 'replace', side_effect=fail):
            self.assertFalse(self.switch()[0])
        self.assertTrue((self.old / 'original').exists())
        self.assertFalse(ctl._install_venv_atomic(self.live, '', revision=REV)[0])
        self.assertTrue((self.old / 'original').exists())

    def test_preflight_failure_preserves_service(self):
        self.run.side_effect = None
        self.run.return_value = subprocess.CompletedProcess([], 1)
        self.assertFalse(self.switch()[0])
        self.assertEqual(self.run.call_count, 1)
        self.assertTrue((self.live / 'original').exists())

    def test_concurrent_voice_blocks_cutover(self):
        ctl._voice_unit_is_active.return_value = True
        self.assertFalse(self.switch()[0])
        self.assertEqual(self.calls, [])
        self.assertTrue((self.live / 'original').exists())

    def test_idle_stays_idle(self):
        ctl._service_state.return_value = False, 'inactive'
        self.assertTrue(self.switch()[0])
        self.assertEqual(self.calls, [])

    def test_brief_status_leaves_out_the_slow_checks(self):
        slow = AssertionError('the screen asks every few seconds')
        with patch.object(ctl, '_run_dir', return_value=self.root), \
                patch.object(ctl, '_read_installed_sdk_meta', side_effect=slow), \
                patch.object(ctl, '_read_token_status', side_effect=slow):
            res = ctl.handle_sock_request({'cmd': 'status', 'body': {'brief': True}})
            self.assertEqual(set(res), {'ok', 'paired', 'service_active', 'connected', 'muse_name', 'connection'})
            self.assertEqual((res['paired'], res['connection']['state']), (True, 'connecting'))
            ctl._service_state.return_value = False, 'inactive'
            res = ctl.handle_sock_request({'cmd': 'status', 'body': {'brief': True}})
            self.assertEqual((res['paired'], res['connection']['state']), (True, 'inactive'))
        self.run.assert_not_called()

    def test_resolver_and_receipt_reject_invalid_commit(self):
        for sha in (REV, 'main', '0' * 7, None):
            with patch.object(deps, 'download_trusted_https', return_value=json.dumps({'sha': sha}).encode()), \
                    patch.object(deps, 'resolve_proxy_routes', return_value=['']):
                if sha == REV:
                    self.assertEqual(deps.latest_muse_sdk_commit(), REV)
                else:
                    with self.assertRaises(ValueError):
                        deps.latest_muse_sdk_commit()
                    (self.live / '.thinksmart-sdk.json').write_text(json.dumps({'commit': sha}))
                    self.assertEqual(ctl._read_installed_sdk_meta()[1], '')

    def test_upgrade_skips_system_and_storage_setup(self):
        with patch.object(deps, 'latest_muse_sdk_commit', return_value=REV), \
                patch.object(ctl, '_resolve_install_proxy', return_value=''), \
                patch.object(ctl, '_install_venv_atomic', return_value=(True, 'done')) as install, \
                patch.object(ctl, '_ensure_storage_quota') as quota, \
                patch.object(ctl, '_configure_bluez_for_muse') as bt, patch.object(ctl, '_disable_emudhra_ca') as ca:
            self.assertEqual(ctl.cmd_install_worker(force=True), 0)
            self.assertEqual(install.call_args.kwargs['revision'], REV)
            for fn in (quota, bt, ca):
                fn.assert_not_called()

    def test_archive_pinned_and_receipted(self):
        def install(argv, **kwargs):
            if argv[1] == 'venv':
                (self.new / 'bin').mkdir(parents=True)
                (self.new / 'bin/python').touch()
            elif 'install' in argv:
                self.assertIn('/archive/' + REV + '.tar.gz', argv[-1])
                meta = self.new / 'lib/python3.12/site-packages/musegadget-0.1.0.dist-info'
                meta.mkdir(parents=True)
                (meta / 'METADATA').write_text('Version: 0.1.0')
            return self.command(argv, **kwargs)

        self.run.side_effect = install
        with patch.object(ctl.shutil, 'which', return_value=None), patch.object(ctl, '_find_uv_bin', return_value='uv'), \
                patch.object(ctl, '_tcp_reachable', return_value=False), \
                patch.object(ctl.shutil, 'disk_usage', return_value=SimpleNamespace(free=1 << 30)):      # /tmp is 128 MB on the 10-inch screen
            self.assertTrue(ctl._install_venv_atomic(self.live, '', revision=REV)[0])
        self.assertEqual(ctl._read_installed_sdk_meta()[1], REV)


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'connection.json'
        self.handler = runner.ConnectionEvents(self.path)

    def emit(self, msg, *args):
        self.handler.emit(logging.LogRecord('musegadget.service', logging.INFO, '', 0, msg, args, None))

    def status(self, online=False):
        with patch.object(ctl, '_run_dir', return_value=self.path.parent):
            return ctl._connection_status(True, True, online)

    def test_refusal_survives_retries_and_clears_on_registration(self):
        self.emit('could not reach the VM: HTTP %d', 502)
        self.emit("the Muse API didn't let this device wake its Muse (HTTP %d)", 401)
        self.emit('reconnecting in %.0fs', 60.0)
        self.emit('could not reach the VM: HTTP %d', 503)
        self.emit('session ended: %s after %.0fs', 'unreachable', 5)
        self.assertEqual(self.status()['state'], 'wake_refused')
        self.assertGreater(self.status()['retry_in'], 0)
        self.assertEqual(self.status(True)['state'], 'online')
        self.emit('registered with the Muse')
        self.assertEqual(self.status(True)['retry_in'], 0)
        self.assertGreater(self.status()['last_online'], 0)
        self.assertEqual(self.status()['state'], 'connecting')

    def test_refusal_is_remembered_the_next_time_the_cloud_sleeps(self):
        # The SDK reports a refused wake once per process and stays silent about it from then on.
        self.emit('could not reach the VM: HTTP %d', 502)
        self.emit("the Muse API didn't let this device wake its Muse (HTTP %d)", 401)
        self.emit('registered with the Muse')
        self.assertEqual(self.status()['down_since'], 0)
        self.emit('session ended: %s after %.0fs', 'closed', 3300)
        self.assertEqual(self.status()['state'], 'disconnected')
        since = self.status()['down_since']
        self.assertGreater(since, 0)
        self.emit('could not reach the VM: HTTP %d', 502)
        self.assertEqual((self.status()['state'], self.status()['down_since']), ('wake_refused', since))
        self.emit('asked the Muse API to wake the VM (HTTP %d)', 202)
        self.emit('registered with the Muse')
        self.emit('could not reach the VM: HTTP %d', 502)
        self.assertEqual(self.status()['state'], 'unreachable')
        self.emit('asked the Muse API to wake the VM (HTTP %d)', 500)
        self.assertEqual(self.status()['state'], 'wake_failed')

    def test_dead_network_is_not_a_sleeping_cloud(self):
        self.emit("the Muse API didn't let this device wake its Muse (HTTP %d)", 403)
        self.emit('VM fetch failed: %s', 'private-host refused')
        self.assertEqual(self.status()['state'], 'offline')
        self.assertNotIn('private-host', self.path.read_text())
        self.emit('could not reach the VM: HTTP %d', 502)
        self.assertEqual(self.status()['state'], 'wake_refused')

    def test_pairing_is_shared_with_the_screen_only(self):
        for gid, mode in ((None, 0o600), (os.getgid(), 0o640)):
            self.handler = runner.ConnectionEvents(self.path, paired=True, gid=gid)
            self.assertEqual(self.path.stat().st_mode & 0o777, mode)
        for msg, paired in (
                ('not paired; run `musegadget pair` first', False), ('connecting to %s', True),
                ('pairing removed; stopping', False), ('registered with the Muse', True),
                ('pairing revoked; waiting', False)):
            self.emit(msg, 'private-id')
            self.assertIs(json.loads(self.path.read_text())['paired'], paired, msg)
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertNotIn('private-id', self.path.read_text())
        self.assertNotIn('paired', self.status())

    def test_saved_pairing_with_a_changed_sdk(self):
        def sdk(pairing, problem=None):
            return SimpleNamespace(PAIRING_FILE='pairing.json', load_json=lambda _p: pairing,
                                   pairing_problem=lambda _p: problem)
        self.assertIs(runner.saved_pairing(sdk({'node': 1})), True)
        self.assertIs(runner.saved_pairing(sdk({'node': 1}, 'expired')), False)
        self.assertIs(runner.saved_pairing(sdk(None)), False)
        self.assertIsNone(runner.saved_pairing(SimpleNamespace()))

    def test_bounded_private_output_and_bad_file_fallback(self):
        for _ in range(20):
            self.emit('VM wake failed: %s', 'private-data')
            self.emit('the Muse API limited VM wakes (HTTP %d)', 429)
        self.emit('the Muse API limited VM wakes (HTTP %d)', 429)
        events = self.status()['events']
        self.assertEqual(len(events), 12)
        self.assertEqual(events[-1]['count'], 2)
        self.assertNotIn('private-data', self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.path.write_text('{"events":[{"kind":"invalid","secret":"private-data"}]}')
        self.assertEqual(self.status()['events'], [])
        self.path.write_text('invalid')
        self.assertEqual(self.status()['state'], 'connecting')


if __name__ == '__main__':
    unittest.main()
