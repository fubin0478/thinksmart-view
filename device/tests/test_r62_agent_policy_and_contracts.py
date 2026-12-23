#!/usr/bin/env python3
"""Regression & contract suite replacing verbose agent-doc rules with executable enforcement (r62)."""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import tempfile
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
REPO_ROOT = DEV_DIR.parent if IS_REPO else None
SYNC_TOOL = (REPO_ROOT / 'tools' / 'sync_device.py') if REPO_ROOT is not None else None
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else pathlib.Path('/usr/local/bin')

if str(SYS_BIN) not in sys.path:
    sys.path.insert(0, str(SYS_BIN))


def _load_sync_mod():
    assert SYNC_TOOL is not None
    spec = importlib.util.spec_from_file_location('ts_sync_device_r62', str(SYNC_TOOL))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestAgentPolicyLinterAndSchemas(unittest.TestCase):
    @unittest.skipUnless(SYNC_TOOL is not None and SYNC_TOOL.is_file(), 'tools/sync_device.py only exists in repo checkout')
    def test_01_pep604_future_annotations_rule(self):
        sd = _load_sync_mod()
        bad = "def f(x: str | None = None) -> int | None:\n    return 1 if x else None\n"
        errs = sd.lint_python_source(bad, filename='bad.py')
        self.assertTrue(any('from __future__ import annotations' in e for e in errs), errs)

        good = "from __future__ import annotations\n" + bad
        self.assertEqual(sd.lint_python_source(good, filename='good.py'), [])

    @unittest.skipUnless(SYNC_TOOL is not None and SYNC_TOOL.is_file(), 'tools/sync_device.py only exists in repo checkout')
    def test_02_policy_linter_catches_all_prohibited_patterns(self):
        sd = _load_sync_mod()
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / 'device' / 'system' / 'bin').mkdir(parents=True)
            (root / 'device' / 'configs' / 'systemd-system').mkdir(parents=True)
            (root / 'device' / 'home' / 'web').mkdir(parents=True)
            (root / 'device' / 'tests').mkdir(parents=True)
            (root / 'docs').mkdir(parents=True)

            # Build synthetic rule violations via string concatenation so this test file stays policy-clean.
            bad_privacy = '/' + 'Users/' + 'alice_dev/secret.txt'
            bad_pem = '-----BEGIN ' + 'PRIVATE KEY-----\nREALBASE64BODYHERE1234567890ABCDEF==\n-----END PRIVATE KEY-----\n'
            bad_unit = 'system' + 'ctl ' + 'restart thinksmart-mic\n'
            bad_usb = 'echo host > /sys/kernel/debug/' + 'usb/7000000.usb/mode\n'
            bad_apt = 'sudo ' + 'apt-get ' + 'upgrade -y\n'
            bad_pgrep = 'pgrep ' + '-f webkit | kill -STOP 1\n'
            bad_live_rm = 'shutil.' + 'rmtree("/var/' + 'tmp/thinksmart-test")\n'
            bad_ext_cdn = '<script src="https://' + 'cdn.example.invalid/app.js"></script>\n'
            bad_stale_md = '[ok](TARGET.md)\nThere are ' + '545 ' + 'managed files here.\n'
            bad_sys_mod = "import sys, types\nsys." + "modules['fake_pkg'] = types.ModuleType('fake_pkg')\n"

            (root / 'device' / 'system' / 'bin' / 'bad.sh').write_text(
                '#!/bin/sh\n'
                + bad_unit
                + bad_usb
                + bad_apt
                + bad_pgrep
                + '/usr/bin/python3 /tmp/demo.py\n',
                encoding='utf-8',
            )
            (root / 'device' / 'configs' / 'systemd-system' / 'bad.service').write_text(
                '[Service]\nExecStart=/usr/bin/python3 /usr/local/bin/demo.py\n',
                encoding='utf-8',
            )
            (root / 'device' / 'home' / 'web' / 'bad.html').write_text(
                '<html>' + bad_ext_cdn + '<script>const broken = (;</script></html>',
                encoding='utf-8',
            )
            (root / 'device' / 'tests' / 'test_bad.py').write_text(
                f'PATH_REF = "{bad_privacy}"\nPEM = """{bad_pem}"""\n{bad_live_rm}{bad_sys_mod}',
                encoding='utf-8',
            )
            (root / 'docs' / 'TARGET.md').write_text('# Target\n', encoding='utf-8')
            (root / 'docs' / 'INDEX.md').write_text(bad_stale_md + '[missing](does_not_exist.md)\n', encoding='utf-8')

            errs = sd.lint_repo_policies(root)
            joined = '\n'.join(errs)
            self.assertIn('personal host path', joined)
            self.assertIn('private key header', joined)
            self.assertIn('Forbidden restart/stop of hardware audio or tunnel unit', joined)
            self.assertIn('Forbidden debugfs USB mode write', joined)
            self.assertIn('Forbidden apt upgrade', joined)
            self.assertIn('Forbidden pgrep -f piped to kill -STOP', joined)
            self.assertIn('must pass -B or set PYTHONDONTWRITEBYTECODE=1', joined)
            self.assertIn('PYTHONDONTWRITEBYTECODE=1 or pass -B', joined)
            self.assertIn('External HTTP/HTTPS script or stylesheet link', joined)
            self.assertIn('Destructive access to live state or live-test scratch dir', joined)
            self.assertIn('Top-level sys.modules mutation in test module', joined)
            self.assertIn('Stale hardcoded managed-file count', joined)
            self.assertIn('Broken relative markdown link target', joined)

            # Fix all violations and verify clean pass
            (root / 'device' / 'system' / 'bin' / 'bad.sh').write_text(
                '#!/bin/sh\n/usr/bin/python3 -B /tmp/demo.py\n', encoding='utf-8'
            )
            (root / 'device' / 'configs' / 'systemd-system' / 'bad.service').write_text(
                '[Service]\nEnvironment=PYTHONDONTWRITEBYTECODE=1\nExecStart=/usr/bin/python3 -B /usr/local/bin/demo.py\n',
                encoding='utf-8',
            )
            (root / 'device' / 'home' / 'web' / 'bad.html').write_text(
                '<html><script>var ok = 1 + 2;</script></html>', encoding='utf-8'
            )
            (root / 'device' / 'tests' / 'test_bad.py').write_text('def test_ok():\n    assert True\n', encoding='utf-8')
            (root / 'docs' / 'INDEX.md').write_text('[ok](TARGET.md)\n', encoding='utf-8')
            self.assertEqual(sd.lint_repo_policies(root), [])

    @unittest.skipUnless(SYNC_TOOL is not None and SYNC_TOOL.is_file(), 'repo-only live policy check')
    def test_03_live_repo_passes_all_lint_and_policy_checks(self):
        sd = _load_sync_mod()
        items = sd.collect_module_files(None)
        py_paths = [it['local_path'] for it in items if it['local_path'].suffix == '.py']
        self.assertEqual(sd.lint_python_files(py_paths), [])
        self.assertEqual(sd.lint_repo_policies(REPO_ROOT), [])

    def test_04_typed_schemas_match_runtime_payloads(self):
        import thinksmart_wakeword as ww
        import thinksmart_tz as tz

        ww_ret = getattr(ww.analyze_wake_word, '__annotations__', {}).get('return')
        self.assertIn(ww_ret, (ww.WakeWordAnalysis, 'WakeWordAnalysis'))
        res = ww.analyze_wake_word('你好小智')
        self.assertTrue(res.get('ok'))
        for key in ('ok', 'label', 'raw', 'pinyin', 'chars', 'has_polyphone', 'warnings'):
            self.assertIn(key, ww.WakeWordAnalysis.__annotations__)
            self.assertIn(key, res)
        for ch_item in res['chars']:
            self.assertEqual(set(ch_item.keys()), set(ww.WakeCharInfo.__annotations__.keys()))

        info_ret = getattr(tz.format_tz_info, '__annotations__', {}).get('return')
        self.assertIn(info_ret, (tz.TimezoneInfo, 'TimezoneInfo'))
        tz_info = tz.format_tz_info('Asia/Shanghai', now_ts=1797120000.0)
        self.assertEqual(set(tz_info.keys()), set(tz.TimezoneInfo.__annotations__.keys()))

        search_res = tz.search_timezones('Toronto', limit=5, now_ts=1797120000.0)
        self.assertGreaterEqual(len(search_res), 1)
        self.assertEqual(set(search_res[0].keys()), set(tz.TimezoneEntry.__annotations__.keys()))

    def test_05_architecture_contracts_loopback_idle_and_update_lockout(self):
        if IS_REPO:
            tutor_unit = (DEV_DIR / 'configs' / 'systemd-system' / 'thinksmart-tutor.service').read_text(encoding='utf-8')
            admin_unit = (DEV_DIR / 'configs' / 'systemd-system' / 'thinksmart-admin.service').read_text(encoding='utf-8')
            client_upd = (DEV_DIR / 'xiaozhi-client' / 'thinksmart_client' / 'update.py').read_text(encoding='utf-8')
            hub_upd = (DEV_DIR / 'xiaozhi-hub' / 'main' / 'xiaozhi-server' / 'core' / 'admin' / 'updater.py').read_text(encoding='utf-8')
            client_main = (DEV_DIR / 'xiaozhi-client' / 'thinksmart_client' / '__main__.py').read_text(encoding='utf-8')
            qq_src = (DEV_DIR / 'qqmusic' / 'thinksmart-qqmusic.py').read_text(encoding='utf-8')
            mon_src = (DEV_DIR / 'monitor' / 'thinksmart-monitor.py').read_text(encoding='utf-8')
            home_src = (DEV_DIR / 'home' / 'thinksmart-home.py').read_text(encoding='utf-8')
            tutor_src = (DEV_DIR / 'tutor' / 'thinksmart-tutor.py').read_text(encoding='utf-8')
            admin_src = (DEV_DIR / 'admin' / 'thinksmart-admin.py').read_text(encoding='utf-8')
        else:
            tutor_unit = pathlib.Path('/etc/systemd/system/thinksmart-tutor.service').read_text(encoding='utf-8')
            admin_unit = pathlib.Path('/etc/systemd/system/thinksmart-admin.service').read_text(encoding='utf-8')
            client_upd = pathlib.Path('/opt/thinksmart/client/1.0.0-self/thinksmart_client/update.py').read_text(encoding='utf-8')
            hub_upd = pathlib.Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/admin/updater.py').read_text(encoding='utf-8')
            client_main = pathlib.Path('/opt/thinksmart/client/1.0.0-self/thinksmart_client/__main__.py').read_text(encoding='utf-8')
            qq_src = pathlib.Path('/usr/local/bin/thinksmart-qqmusic.py').read_text(encoding='utf-8')
            mon_src = pathlib.Path('/usr/local/bin/thinksmart-monitor.py').read_text(encoding='utf-8')
            home_src = pathlib.Path('/usr/local/bin/thinksmart-home.py').read_text(encoding='utf-8')
            tutor_src = pathlib.Path('/usr/local/bin/thinksmart-tutor.py').read_text(encoding='utf-8')
            admin_src = pathlib.Path('/usr/local/bin/thinksmart-admin.py').read_text(encoding='utf-8')

        self.assertIn('TUTOR_IDLE_EXIT_SEC=600', tutor_unit)      # r109
        self.assertIn('ADMIN_IDLE_EXIT_SEC=300', admin_unit)
        self.assertIn("web.TCPSite(runner, '127.0.0.1', cfg['port'])", client_main)
        self.assertIn("web.TCPSite(runner, '127.0.0.1', 8091)", qq_src)
        self.assertIn("host='127.0.0.1', port=args.port", mon_src)
        self.assertIn("host='127.0.0.1', port=PORT", home_src)
        self.assertIn("host='127.0.0.1', port=PORT", tutor_src)
        self.assertIn("BIND = os.environ.get('ADMIN_BIND', '127.0.0.1')", admin_src)
        self.assertIn("'enabled': False", client_upd)
        self.assertIn("'self_managed': True", client_upd)
        self.assertIn('self.self_managed = True', hub_upd)
        self.assertIn('raise UpdateError', hub_upd)

        import thinksmart_ota as ota
        self.assertTrue(ota.is_protected_user_path('/var/tmp/thinksmart-runs/a.json'))
        self.assertTrue(ota.is_protected_user_path('/var/tmp/codex-audit-2026/b.json'))


if __name__ == '__main__':
    unittest.main()
