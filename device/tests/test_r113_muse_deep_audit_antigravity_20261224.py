"""Regression tests for the r112 Muse deep audit (security, voice, daemon, storage, library, inbox, UI)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import types
import unittest
from unittest import mock

DEV_DIR = Path(__file__).resolve().parents[1]
IS_REPO = (DEV_DIR / 'system' / 'bin').is_dir()      # on a screen the tests lie flat in /opt/thinksmart-addons
SYS_BIN = DEV_DIR / 'system' / 'bin' if IS_REPO else Path('/usr/local/bin')
SYS_SBIN = DEV_DIR / 'system' / 'sbin' if IS_REPO else Path('/usr/local/sbin')
CLIENT_DIR = DEV_DIR / 'xiaozhi-client' if IS_REPO else Path('/opt/thinksmart/client/current')
HUB_DIR = DEV_DIR / 'xiaozhi-hub' / 'main' / 'xiaozhi-server' if IS_REPO else Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server')
SERVICE = DEV_DIR / 'configs' / 'systemd-system' / 'musegadget.service' if IS_REPO else Path('/etc/systemd/system/musegadget.service')

for _p in (str(SYS_BIN), str(CLIENT_DIR), str(HUB_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _load_script(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


class TestR112MuseDeepAudit(unittest.TestCase):
    def test_01_ops_readonly_hardening_and_redaction(self):
        import thinksmart_muse_ops as ops

        # S1: ss must block -D (dump overwrite), -F (filter read), -K (kill), -E, -N, allow -tlnp
        ok_ss, _ = ops.is_safe_readonly_command('ss -tlnp')
        self.assertTrue(ok_ss)
        for bad in ('ss -D /tmp/pwn', 'ss -F /etc/shadow', 'ss -K', 'ss -E', 'ss -N netns', 'ss --dump=/tmp/x'):
            ok_b, _ = ops.is_safe_readonly_command(bad)
            self.assertFalse(ok_b, f'ss should block {bad}')

        # S2: docker top must block BSD 'e' / 'env' args; systemctl show must block combined -p flags
        ok_top, _ = ops.is_safe_readonly_command('docker top nginx -eo pid,cmd')
        self.assertTrue(ok_top)
        for bad_top in ('docker top nginx auxww e', 'docker top nginx auxe', 'docker top nginx env'):
            ok_bt, _ = ops.is_safe_readonly_command(bad_top)
            self.assertFalse(ok_bt, f'docker top should block {bad_top}')
        ok_sc, _ = ops.is_safe_readonly_command('systemctl show nginx -p ActiveState')
        self.assertTrue(ok_sc)
        ok_sc_bad, _ = ops.is_safe_readonly_command('systemctl show nginx -ap Environment')
        self.assertFalse(ok_sc_bad)

        # S3: Authorization: Bearer redaction must scrub secret token, and truncated docker Env must scrub
        redacted_auth = ops.redact_secrets('Authorization: Bearer super_secret_tok_999\n')
        self.assertNotIn('super_secret_tok_999', redacted_auth)
        redacted_env = ops.redact_secrets('"Env": ["DB_PASS=mysecret123", "TRUNCATED')
        self.assertNotIn('mysecret123', redacted_env)

        # S5: list_hosts must not leak allowed_scripts[].cmd
        with tempfile.TemporaryDirectory() as td:
            op_file = Path(td) / 'ops.json'
            with mock.patch.dict(os.environ, {
                'THINKSMART_MUSE_OPS_FILE': str(op_file),
                'THINKSMART_MUSE_OPS_AUDIT_FILE': str(Path(td) / 'audit.jsonl'),
            }):
                ops.upsert_ssh_host({
                    'id': 'nas1',
                    'name': 'NAS',
                    'host': '192.168.1.50',
                    'user': 'admin',
                    'enabled': True,
                    'allowed_scripts': [{'name': 'reboot_app', 'label': '重启应用', 'cmd': 'sudo /secret/cmd --key=xyz'}],
                })
                code, body = asyncio.run(ops.run_ssh_action({'action': 'list_hosts'}, allow_read=True, allow_exec=False))
                self.assertEqual(code, 200)
                self.assertEqual(len(body['hosts']), 1)
                scripts = body['hosts'][0]['allowed_scripts']
                self.assertEqual(len(scripts), 1)
                self.assertNotIn('cmd', scripts[0])
                self.assertEqual(scripts[0]['name'], 'reboot_app')

                # B5/B8: run_lan_request 403 carries forbidden+permission, bad action returns 400
                c403, b403 = asyncio.run(ops.run_lan_request({'action': 'list'}, allow_lan=False))
                self.assertEqual(c403, 403)
                self.assertTrue(b403.get('forbidden'))
                self.assertEqual(b403.get('permission'), 'lan_webhook')
                c400, _ = asyncio.run(ops.run_lan_request({'action': 'bogus'}, allow_lan=True))
                self.assertEqual(c400, 400)

    def test_02_policy_fail_closed_and_storage_admin_share_guard(self):
        import thinksmart_muse_policy as mp
        import thinksmart_muse_storage as ws

        with tempfile.TemporaryDirectory() as td:
            pol_p = Path(td) / 'policy.json'
            # Corrupt non-dict permissions must fail-closed (not silently enable defaults)
            pol_p.write_text(json.dumps({'permissions': 'corrupt'}), encoding='utf-8')
            os.chmod(pol_p, 0o600)
            loaded = mp.load_policy(pol_p)
            self.assertFalse(loaded['permissions']['device_status'])
            self.assertFalse(loaded['permissions']['home_read'])

            # World-writable policy file must fail-closed
            pol_p.write_text(json.dumps({'permissions': {'device_status': True}}), encoding='utf-8')
            os.chmod(pol_p, 0o602)
            loaded_gw = mp.load_policy(pol_p)
            self.assertFalse(loaded_gw['permissions']['device_status'])

            # Owner-only valid policy succeeds
            os.chmod(pol_p, 0o600)
            loaded_ok = mp.load_policy(pol_p)
            self.assertTrue(loaded_ok['permissions']['device_status'])

        # Storage blocks admin shares like C$, D$, PRINT$
        for share in ('PRINT$', 'print$', 'C$', 'd$', 'ADMIN$', 'IPC$'):
            with self.assertRaises(ws.StorageError):
                ws._target({'host': '192.168.1.20', 'share': share, 'folder': 'docs', 'username': 'u', 'password': 'p'})

    def test_03_hook_whitespace_and_null_card_fields(self):
        hook = _load_script('thinksmart_muse_hook_r112', SYS_BIN / 'thinksmart-muse-hook')

        # B1: proxy_clash preserves leading/trailing whitespace in group/node
        captured = {}

        def _fake_post(path, body=None, timeout=10.0):
            captured['path'] = path
            captured['body'] = body
            return 0, {'ok': True}

        with mock.patch.object(hook, '_post_hook_endpoint', side_effect=_fake_post):
            rc, out = hook._cmd_proxy_clash({'action': 'select', 'group': ' Proxy ', 'node': ' HK 01 '})
        self.assertEqual(rc, 0)
        self.assertTrue(out.get('ok'))
        self.assertEqual(captured['body']['group'], ' Proxy ')
        self.assertEqual(captured['body']['node'], ' HK 01 ')

        # B6: _cmd_card omits JSON null optional fields instead of passing None
        with mock.patch.object(hook, '_post_hook_endpoint', side_effect=_fake_post):
            rc_c, out_c = hook._cmd_card({'title': '测试', 'body': '内容', 'inbox': None, 'popup': None, 'attachment_url': None})
        self.assertEqual(rc_c, 0)
        self.assertTrue(out_c.get('ok'))
        self.assertNotIn('inbox', captured['body'])
        self.assertNotIn('attachment_url', captured['body'])

        # C5: _fit_answer preserves string candidate when no list exists
        with mock.patch.object(hook, 'MAX_ANSWER_BYTES', 1200):
            fitted = hook._fit_answer({'ok': True, 'big_text': 'x' * 3000})
        self.assertTrue(fitted.get('truncated'))
        self.assertLessEqual(hook._answer_size(fitted), 1200)

    def test_04_library_and_inbox_improvements(self):
        import thinksmart_muse_family as fam
        import thinksmart_muse_inbox as inb
        import thinksmart_muse_library as lib
        import thinksmart_muse_storage as ws

        # Dense >600 line text file is packed instead of truncating at line 600
        raw = '\n'.join(f'row-{i}: item-{i}' for i in range(1, 900)).encode('utf-8')
        snips, note = lib.extract(raw, '.txt')
        self.assertEqual(note, '')
        self.assertTrue(any('row-899' in s[1] for s in snips))

        # suggested_time skips past timestamps and handles Dec->Jan year rollover
        now = datetime(2026, 12, 24, 10, 0, tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual(
            inb.suggested_time('2026年12月20日 09:00 发出通知，请于 12月28日 08:30 集合', now),
            '2026-12-28 08:30',
        )
        self.assertEqual(
            inb.suggested_time('元旦返校：1月4日 上午 08:15 报到', now),
            '2027-01-04 08:15',
        )

        # Multi-term filename search & 3-hits-per-doc cap
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_root = root / 'local'
            ws_root.mkdir()
            docs = ws_root / '知识库'
            docs.mkdir()
            (docs / '2026家庭体检报告.txt').write_text('\n'.join(f'指标正常 {i}' for i in range(20)), encoding='utf-8')
            (docs / '其他资料.txt').write_text('体检复查注意事项', encoding='utf-8')
            st = fam.Store(root / 'db')
            with mock.patch.object(ws, 'LOCAL_ROOT', ws_root), mock.patch.object(ws, 'CONFIG', root / 'no.json'):
                st.configure({'library': True, 'library_mode': 'local', 'folder': '知识库'}, ('local', 'local'))
                lib.refresh(st, reader=lambda cfg, tags: lib.scan_files(ws.Files(ws_root), cfg['folder'], tags))
                res_fn = lib.search(st, '体检 报告')
                self.assertTrue(any('2026家庭体检报告.txt' in h['file'] for h in res_fn))
                res_cap = lib.search(st, '指标正常')
                self.assertLessEqual(len(res_cap), 3)

    def test_05_voice_converter_odd_bytes_and_proactive_kuma_reset(self):
        from thinksmart_client import muse_voice
        try:
            from thinksmart_client import muse_proactive
        except ModuleNotFoundError:
            muse_proactive = None

        conv = muse_voice._AudioConverter()
        # Feed 15 bytes (odd) then 25 bytes: must carry remainder cleanly without dropping samples
        pcm = (b'\x00\x10' * 20)
        out1 = conv.decode_spk_24k_to_48k_stereo(pcm[:15])
        out2 = conv.decode_spk_24k_to_48k_stereo(pcm[15:])
        self.assertIsNotNone(out1)
        self.assertIsNotNone(out2)
        self.assertEqual(conv._down_rem, b'')

        if muse_proactive is None:
            return
        # Proactive monitor: empty kuma churn set resets _monitor_bad cleanly when bad becomes False
        fake_cli = types.SimpleNamespace()
        pm = muse_proactive.MuseProactiveReporter(fake_cli)
        pm._monitor_bad = True
        pm._monitor_last_txt = 'kuma:3'
        pm._kuma_alarm = ('inst1', set())

        async def _check_reset():
            with mock.patch.object(pm, '_policy_cfg', return_value={'enabled': True, 'server_offline': True}), \
                 mock.patch.object(muse_proactive.plugins, 'is_plugin_enabled', return_value=True), \
                 mock.patch.object(pm, '_fetch_json', new=mock.AsyncMock(return_value={'ok': True, 'bad': False, 'kuma_instance': 'inst1', 'kuma_status': {}})):
                res = await pm.check_monitor_alert(None)
                self.assertEqual(res, 0)
                self.assertFalse(pm._monitor_bad)
                self.assertIsNone(pm._kuma_alarm)

        asyncio.run(_check_reset())

    def test_06_ctl_and_run_imports_and_service_unit(self):
        # Verify thinksmart-muse-ctl & thinksmart-muse-run import cleanly with no missing stdlib names
        ctl = _load_script('thinksmart_muse_ctl_r112', SYS_SBIN / 'thinksmart-muse-ctl')
        self.assertTrue(hasattr(ctl, '_atomic_write_bytes'))
        self.assertTrue(hasattr(ctl, 'errno'))

        run_src = (SYS_SBIN / 'thinksmart-muse-run').read_text(encoding='utf-8')
        self.assertIn('import contextlib', run_src)

        svc_src = SERVICE.read_text(encoding='utf-8')
        self.assertIn('ExecStopPost=-/bin/rm -f /run/musegadget/musegadget.sock', svc_src)
        self.assertIn('RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6', svc_src)


if __name__ == '__main__':
    unittest.main()
