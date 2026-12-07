"""Regression: plugin switches must work when a systemd unit is absent.

Online installs (plain ``git clone``) do not ship the offline ``runtime/``
payload, so optional services such as mihomo can have no unit file at all.
Before this fix ``systemctl disable --now mihomo.service`` returned
"not-found", the ctl rolled the flag back, the UI kept showing the plugin as
enabled and every attempt to turn it off raised a stop-failure toast.

These tests stub ``systemctl`` so they run off-device with no root/systemd.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEVICE = HERE.parent
CTL_PATH = DEVICE / 'system' / 'sbin' / 'thinksmart-plugin-ctl'
PLUGINS_PATH = DEVICE / 'system' / 'bin' / 'thinksmart_plugins.py'


def _load(path: Path, name: str):
    # The ctl script has no .py suffix, so spec_from_file_location cannot
    # infer a loader; supply an explicit SourceFileLoader.
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'cannot load {path}')
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


tp = _load(PLUGINS_PATH, 'thinksmart_plugins')
ctl = _load(CTL_PATH, 'thinksmart_plugin_ctl')

MIHOMO = next(s for s in tp.PLUGIN_SPECS if s['id'] == 'mihomo')


class _FakeSystemd(unittest.TestCase):
    """Stub systemd so this suite is hermetic (no device, no root, no systemctl)."""

    def setUp(self):
        self.present: set[str] = set()
        self.calls: list[tuple[str, list[str]]] = []
        self._orig = ctl._run_sys_cmd
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_env = os.environ.get(tp.PLUGINS_FILE_ENV)
        os.environ[tp.PLUGINS_FILE_ENV] = str(Path(self._tmp.name) / 'plugins.json')
        os.environ.pop('TS_PLUGIN_CTL_NO_SYSTEMCTL', None)
        ctl._run_sys_cmd = self._fake

    def tearDown(self):
        ctl._run_sys_cmd = self._orig
        if self._orig_env is None:
            os.environ.pop(tp.PLUGINS_FILE_ENV, None)
        else:
            os.environ[tp.PLUGINS_FILE_ENV] = self._orig_env
        self._tmp.cleanup()

    def _fake(self, scope, args, timeout=12):
        self.calls.append((scope, list(args)))
        verb = args[0] if args else ''
        units = [a for a in args[1:]
                 if a.endswith('.service') or a.endswith('.socket')]
        if verb == 'show':
            u = units[0] if units else ''
            if u in self.present:
                return 0, 'ActiveState=active\nUnitFileState=enabled\nMainPID=123\n', ''
            return 0, 'ActiveState=inactive\nUnitFileState=not-found\nMainPID=0\n', ''
        if verb in ('enable', 'disable', 'unmask', 'is-active', 'is-enabled'):
            if any(u not in self.present for u in units):
                return 1, '', 'Unit %s not found.' % (units[0] if units else '?')
            return 0, '', ''
        return 0, '', ''


class MissingUnitTests(_FakeSystemd):
    def test_units_missing_is_true_when_absent(self):
        self.assertTrue(ctl._units_missing('system', ('mihomo.service',)))

    def test_units_missing_is_false_when_present(self):
        self.present.add('mihomo.service')
        self.assertFalse(ctl._units_missing('system', ('mihomo.service',)))

    def test_turn_off_missing_unit_is_noop(self):
        self.assertIsNone(ctl._apply_unit_state(MIHOMO, False))
        self.assertFalse(any(c[1] and c[1][0] == 'disable' for c in self.calls),
                         'disable must not be attempted on a missing unit')

    def test_turn_on_missing_unit_reports_not_installed(self):
        err = ctl._apply_unit_state(MIHOMO, True)
        self.assertIsNotNone(err)
        self.assertIn('未安装', err)

    def test_status_reports_missing_service_as_disabled(self):
        st = ctl.collect_status()
        item = next(i for i in st['plugins'] if i['id'] == 'mihomo')
        self.assertFalse(item['enabled'])
        self.assertFalse(st['raw_flags']['mihomo'])

    def test_set_off_persists_and_returns_ok(self):
        res = ctl.handle_request({'action': 'set', 'plugins': {'mihomo': False}})
        self.assertTrue(res['ok'], res.get('error'))
        saved = json.loads(Path(os.environ[tp.PLUGINS_FILE_ENV]).read_text(encoding='utf-8'))
        self.assertFalse(saved['plugins']['mihomo'])

    def test_apply_skips_missing_units(self):
        res = ctl.handle_request({'action': 'apply'})
        self.assertTrue(res['ok'], res.get('error'))

    def test_present_unit_still_stops_normally(self):
        self.present.add('mihomo.service')
        self.assertIsNone(ctl._apply_unit_state(MIHOMO, False))
        self.assertTrue(any(c[1] and c[1][0] == 'disable' for c in self.calls))


if __name__ == '__main__':
    unittest.main(verbosity=2)
