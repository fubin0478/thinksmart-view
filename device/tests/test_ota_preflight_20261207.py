"""Regression: OTA preflight must not AST-parse bash helpers in system/sbin/.

v1.0.1 appended every extensionless ``thinksmart-*`` file under system/sbin/
to the Python AST set. The bash helper ``thinksmart-airplay-tune`` contains
``echo 04 > ...``; ``ast.parse`` raises "leading zeros in decimal integer
literals are not permitted", so every online OTA update aborted at preflight.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEVICE = HERE.parent
CTL = DEVICE / 'system' / 'sbin' / 'thinksmart-ota-ctl'
BIN = DEVICE / 'system' / 'bin'

if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))
_loader = importlib.machinery.SourceFileLoader('thinksmart_ota_ctl_under_test', str(CTL))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
ctl = importlib.util.module_from_spec(_spec)
sys.modules[_loader.name] = ctl
_loader.exec_module(ctl)

BASH_HELPER = """#!/usr/bin/env bash
set -euo pipefail
echo 04 > /sys/class/net/wlan0/queues/rx-0/rps_cpus || true
echo 3 > /proc/irq/27/smp_affinity_list || true
"""

PY_HELPER = """#!/opt/thinksmart-addons/venv/bin/python -B
VALUE = 1
"""


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dev = Path(self.tmp.name) / 'device'
        (self.dev / 'system' / 'sbin').mkdir(parents=True)
        (self.dev / 'kiosk').mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, rel, text):
        p = self.dev / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding='utf-8')
        return p

    def test_bash_helper_is_not_ast_parsed(self):
        # Before the fix this raised SyntaxError on `echo 04 > ...`.
        self._write('system/sbin/thinksmart-airplay-tune', BASH_HELPER)
        self._write('system/sbin/thinksmart-py-helper', PY_HELPER)
        self._write('install.sh', '#!/usr/bin/env bash\necho ok\n')
        self._write('kiosk/diagnose-wake.sh', '#!/usr/bin/env bash\necho ok\n')
        ctl._preflight_validate_tree(self.dev)  # must not raise

    def test_broken_python_still_fails_preflight(self):
        self._write('system/sbin/thinksmart-airplay-tune', BASH_HELPER)
        self._write('broken.py', 'def f(:\n    pass\n')
        with self.assertRaises(SyntaxError):
            ctl._preflight_validate_tree(self.dev)

    @unittest.skipIf(os.name == 'nt', 'bash -n is unavailable on Windows')
    def test_broken_bash_helper_fails_preflight(self):
        self._write('system/sbin/thinksmart-airplay-tune', '#!/usr/bin/env bash\nif true; then\n')
        with self.assertRaises(RuntimeError):
            ctl._preflight_validate_tree(self.dev)


if __name__ == '__main__':
    unittest.main(verbosity=2)
