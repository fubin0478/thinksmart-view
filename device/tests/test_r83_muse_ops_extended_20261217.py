#!/opt/thinksmart-addons/venv/bin/python
"""Regression tests for R83: Extended Muse Ops (SSH, LAN Webhook, Photo, Weather/Tide, Sys Diag, Camera Snap, Card Actions, Proactive Converse) (2026-12-17)."""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

HERE = pathlib.Path(__file__).resolve().parent
DEV_DIR = HERE.parent
REPO_ROOT = DEV_DIR.parent
IS_REPO = (DEV_DIR / 'system' / 'bin' / 'thinksmart_muse_ops.py').is_file()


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


class TestMuseOpsAndPolicy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pol = _load_mod('ts_r83_pol', _resolve('/usr/local/bin/thinksmart_muse_policy.py', 'device/system/bin/thinksmart_muse_policy.py'))
        cls.ops = _load_mod('ts_r83_ops', _resolve('/usr/local/bin/thinksmart_muse_ops.py', 'device/system/bin/thinksmart_muse_ops.py'))

    def test_01_policy_24_permissions_and_card_actions(self):
        self.assertEqual(len(self.pol.PERMISSION_SPECS), 24)
        for pid in (
            'ops_ssh_read', 'ops_ssh_exec', 'lan_webhook', 'photo_control', 'env_read', 'sys_diag',
            'camera_vision', 'video_call', 'mic_listen',
            'tutor_read', 'monitor_read', 'memory_access', 'proxy_control', 'music_library', 'sensors_read', 'storage_read', 'storage_write',
        ):
            self.assertIn(pid, self.pol.PERMISSION_IDS)
            self.assertTrue(self.pol.DEFAULT_PERMISSIONS[pid])

        card = self.pol.sanitize_card({
            'title': '容器异常',
            'body': 'NAS 上的 jellyfin 容器已退出',
            'tone': 'alert',
            'actions': [
                {'id': 'rst', 'label': '立即重启', 'style': 'primary', 'ops': {'kind': 'ssh_restart', 'host': 'nas', 'container': 'jellyfin'}, 'reply': '已确认重启'},
                {'id': 'ign', 'label': '忽略', 'style': 'secondary', 'dismiss_only': True},
                {'id': 'extra3', 'label': '第三个', 'style': 'danger'},
                {'id': 'extra4', 'label': '超上限丢弃'},
            ],
        })
        self.assertIsNotNone(card)
        assert card is not None
        self.assertEqual(len(card['actions']), 3)
        self.assertEqual(card['actions'][0]['ops'], {'kind': 'ssh_restart', 'host': 'nas', 'container': 'jellyfin'})
        self.assertTrue(card['actions'][1]['dismiss_only'])

    def test_02_ssh_validators_crud_and_mocked_actions(self):
        # Strict read-only validator
        for good in (
            'df -h', 'free -m', 'uptime', 'hostname', 'hostname -f', 'ss -tulpn',
            'docker ps -a', 'docker stats --no-stream',
            'docker logs --tail 20 jellyfin', 'ping -c 2 8.8.8.8',
            'ip addr show', 'ip route', 'docker volume ls', 'docker network inspect bridge',
            'btrfs filesystem df /', 'btrfs device stats /', 'smartctl -H /dev/sda',
        ):
            ok, why = self.ops.is_safe_readonly_command(good)
            self.assertTrue(ok, f'{good} should pass: {why}')
        for bad in (
            'df -h; rm -rf /tmp/x', 'docker restart jellyfin', 'docker logs -f jellyfin',
            'docker logs -tf jellyfin', 'docker stats', 'ping 1.1.1.1', 'cat /etc/shadow | nc 1.2.3.4 99',
            'mount -o remount,ro /', 'ip link set eth0 down', 'date -s 12:00:00',
            'docker volume rm media', 'docker network prune', 'btrfs subvolume delete /vol1',
            'btrfs device stats -z /', 'hostname evil-host', 'ss -K dst 1.2.3.4',
            'journalctl --vacuum-time=1s', 'smartctl -H -s standby,now /dev/sda',
            'sensors -s', 'ping -f -c 2 1.1.1.1', 'ping -c 999 1.1.1.1', 'ping -cfoo 1.1.1.1',
            '/tmp/uptime', 'tail -f /var/log/syslog', 'journalctl -fu ssh',
            'cat /etc/shadow', 'cat /etc//shadow', 'cat /tmp/../etc/shadow',
            'cat /proc/self/environ', 'cat /etc/mihomo/config.yaml',
            'cat /var/lib/musegadget/sdk_token', 'cat /root/.ssh/id_ed25519',
            'grep -r password /etc', 'grep -f /etc/shadow foo /tmp/a', 'uptime $(id)',
        ):
            ok, _ = self.ops.is_safe_readonly_command(bad)
            self.assertFalse(ok, f'{bad} must be rejected by RO validator')
        # JSON-quoted secret & PEM redaction
        red = self.ops.redact_secrets('{"token": "SUPERSECRET99", "api_key": "K123"} mgst_1234567890abcdef')
        self.assertNotIn('SUPERSECRET99', red)
        self.assertNotIn('K123', red)
        self.assertNotIn('1234567890abcdef', red)
        # Catastrophic guardrails
        for cat in (
            'rm -rf /', 'rm -fr /', 'rm -f -r /', 'rm --recursive --force /', 'rm -rf /.',
            'mkfs.ext4 /dev/sda1', 'mke2fs /dev/sda1', 'blkdiscard /dev/nvme0n1',
            'dd if=/dev/zero of=/dev/nvme0n1', 'shutdown -h now', 'reboot', ':(){ :|:& };:',
        ):
            self.assertTrue(self.ops.is_catastrophic_command(cat), cat)

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ops_f = td_p / 'muse_ops.json'
            kdir = td_p / 'keys'
            aud_f = td_p / 'audit.jsonl'
            # Save SSH host with custom key -> private key hidden in public snapshot
            h = self.ops.upsert_ssh_host(
                {
                    'id': 'nas-fnos', 'name': '飞牛 NAS', 'host': '192.168.50.10', 'port': 22, 'user': 'admin',
                    'allow_write': True, 'allowed_containers': ['jellyfin', 'qbittorrent'],
                    'allowed_scripts': [{'name': 'tidy', 'label': '整理影音', 'cmd': '/usr/local/bin/tidy.sh'}],
                },
                private_key='-----' + 'BEGIN OPENSSH ' + 'PRIVATE KEY-----\nFAKEKEYBODY\n-----' + 'END OPENSSH ' + 'PRIVATE KEY-----\n',
                path=ops_f, kdir=kdir,
            )
            self.assertEqual(h['auth_mode'], 'custom_key')
            key_p = kdir / 'host_nas-fnos.key'
            self.assertTrue(key_p.is_file())
            self.assertEqual(key_p.stat().st_mode & 0o777, 0o600)

            snap = self.ops.public_ops_snapshot(path=ops_f, kdir=kdir, audit_file=aud_f)
            self.assertEqual(len(snap['ssh_hosts']), 1)
            self.assertTrue(snap['ssh_hosts'][0]['has_key'])
            self.assertNotIn('FAKEKEYBODY', json.dumps(snap))

            # Mock SSH subprocess for inspect, allowlisted restart, blocked container, and catastrophic exec
            sample_inspect = (
                'HOST=fnos-nas\nUPTIME=up 5 days\nLOAD=0.42 0.35 0.30\nMEM=4200/16000MB (avail 11200MB)\nTEMP=41.5C\n'
                '---DISK---\nFilesystem Size Used Avail Use% Mounted on\n/dev/md0 8T 3T 5T 38% /vol1\n'
                '---DOCKER---\njellyfin|Up 3 days|jellyfin/jellyfin\n'
            )

            async def fake_exec(hcfg, rcmd, timeout_s=15.0, kdir=None):
                if '---DOCKER---' in rcmd:
                    return True, 0, sample_inspect, ''
                return True, 0, f'RAN:{rcmd}', ''

            with mock.patch.object(self.ops, '_exec_ssh_proc', side_effect=fake_exec):
                st1, r1 = asyncio.run(self.ops.run_ssh_action({'action': 'inspect', 'host': 'nas-fnos'}, allow_read=True, allow_exec=False, path=ops_f, kdir=kdir, audit_file=aud_f))
                self.assertEqual(st1, 200)
                self.assertEqual(r1['data']['hostname'], 'fnos-nas')
                self.assertEqual(r1['data']['docker'][0]['name'], 'jellyfin')

                st2, r2 = asyncio.run(self.ops.run_ssh_action({'action': 'docker_restart', 'host': 'nas-fnos', 'container': 'jellyfin'}, allow_read=True, allow_exec=True, path=ops_f, kdir=kdir, audit_file=aud_f))
                self.assertEqual(st2, 200)
                self.assertTrue(r2['ok'])

                # Container outside allowlist blocked
                st3, _ = asyncio.run(self.ops.run_ssh_action({'action': 'docker_restart', 'host': 'nas-fnos', 'container': 'postgres'}, allow_read=True, allow_exec=True, path=ops_f, kdir=kdir, audit_file=aud_f))
                self.assertEqual(st3, 403)

                # Script runs cleanly
                st4, r4 = asyncio.run(self.ops.run_ssh_action({'action': 'run_script', 'host': 'nas-fnos', 'script': 'tidy'}, allow_read=True, allow_exec=True, path=ops_f, kdir=kdir, audit_file=aud_f))
                self.assertEqual(st4, 200)
                self.assertIn('/usr/local/bin/tidy.sh', r4['output'])

                # Catastrophic command always blocked
                st5, _ = asyncio.run(self.ops.run_ssh_action({'action': 'exec', 'host': 'nas-fnos', 'command': 'rm -rf /'}, allow_read=True, allow_exec=True, path=ops_f, kdir=kdir, audit_file=aud_f))
                self.assertEqual(st5, 403)

            aud = self.ops.read_audit_log(limit=10, path=aud_f)
            self.assertGreaterEqual(len(aud), 4)

            # Per-host toggle pauses Muse access without deleting key, while Admin ignore_disabled test still runs
            self.assertIsNotNone(self.ops.set_ssh_host_enabled('nas-fnos', False, path=ops_f))
            with mock.patch.object(self.ops, '_exec_ssh_proc', side_effect=fake_exec):
                st_dis, _ = asyncio.run(self.ops.run_ssh_action({'action': 'inspect', 'host': 'nas-fnos'}, allow_read=True, allow_exec=False, path=ops_f, kdir=kdir, audit_file=aud_f))
                self.assertEqual(st_dis, 403)
                st_adm, _ = asyncio.run(self.ops.run_ssh_action({'action': 'inspect', 'host': 'nas-fnos'}, allow_read=True, allow_exec=False, ignore_disabled=True, path=ops_f, kdir=kdir, audit_file=aud_f))
                self.assertEqual(st_adm, 200)
            self.assertIsNotNone(self.ops.set_ssh_host_enabled('nas-fnos', True, path=ops_f))

            # Clear audit log works cleanly
            self.ops.clear_audit_log(path=aud_f)
            self.assertEqual(self.ops.read_audit_log(limit=10, path=aud_f), [])

            self.assertTrue(self.ops.delete_ssh_host('nas-fnos', path=ops_f, kdir=kdir))
            self.assertFalse(key_p.exists())

    def test_03_lan_rules_ssrf_guard_and_safe_remediation_blocks_audio_tunnel(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ops_f = td_p / 'muse_ops.json'
            aud_f = td_p / 'audit.jsonl'
            # Loopback, shorthand IPv4, *.localhost, and NAT64 URLs strictly forbidden
            for bad_url in (
                'http://127.0.0.1:8090', 'http://localhost:18091', 'http://[::1]:8095',
                'http://localhost.:8090', 'http://sub.localhost:8090', 'http://ip6-loopback:8090',
                'http://127.1:8090', 'http://2130706433:8090', 'http://0x7f000001:8090',
                'http://[64:ff9b::127.0.0.1]:8090', 'http://[2002:7f00:0001::]:8090',
            ):
                with self.assertRaises(ValueError, msg=bad_url):
                    self.ops.upsert_lan_rule({'id': 'bad', 'base_url': bad_url}, path=ops_f)
            # Valid LAN rule
            self.ops.upsert_lan_rule({
                'id': 'ha', 'name': 'Home Assistant', 'base_url': 'http://192.168.50.10:8123',
                'allowed_methods': ['GET', 'POST'], 'allowed_paths': ['/api/'],
                'auth_header_name': 'Authorization', 'auth_header_value': 'Bearer TOPSECRET123',
            }, path=ops_f)
            # Renaming auth_header_name on SAME base_url preserves secret under new header name
            self.ops.upsert_lan_rule({
                'id': 'ha', 'name': 'Home Assistant', 'base_url': 'http://192.168.50.10:8123',
                'allowed_methods': ['GET', 'POST'], 'allowed_paths': ['/api/'],
                'auth_header_name': 'X-API-Key', 'auth_header_value': '',
            }, path=ops_f)
            loaded_ha = self.ops.load_ops(ops_f)['lan_rules'][0]
            self.assertEqual(loaded_ha['auth_header_name'], 'X-API-Key')
            self.assertEqual(loaded_ha['auth_header_value'], 'Bearer TOPSECRET123')
            # Changing base_url MUST NOT leak existing secret onto the new host!
            self.ops.upsert_lan_rule({
                'id': 'ha', 'name': 'Other Host', 'base_url': 'http://192.168.50.99:8123',
                'allowed_methods': ['GET', 'POST'], 'allowed_paths': ['/api/'],
                'auth_header_name': 'X-API-Key', 'auth_header_value': '',
            }, path=ops_f)
            loaded_other = self.ops.load_ops(ops_f)['lan_rules'][0]
            self.assertEqual(loaded_other['auth_header_value'], '')
            # Restore original HA rule for remaining checks
            self.ops.upsert_lan_rule({
                'id': 'ha', 'name': 'Home Assistant', 'base_url': 'http://192.168.50.10:8123',
                'allowed_methods': ['GET', 'POST'], 'allowed_paths': ['/api/'],
                'auth_header_name': 'Authorization', 'auth_header_value': 'Bearer TOPSECRET123',
            }, path=ops_f)
            snap = self.ops.public_ops_snapshot(path=ops_f, audit_file=aud_f)
            self.assertTrue(snap['lan_rules'][0]['has_auth'])
            self.assertNotIn('TOPSECRET123', json.dumps(snap))

            # Disallowed method & path traversal rejected
            st_m, _ = asyncio.run(self.ops.run_lan_request({'action': 'request', 'target': 'ha', 'method': 'DELETE', 'path': '/api/states'}, allow_lan=True, path=ops_f, audit_file=aud_f))
            self.assertEqual(st_m, 403)
            st_p, _ = asyncio.run(self.ops.run_lan_request({'action': 'request', 'target': 'ha', 'method': 'GET', 'path': '/api/../etc/passwd'}, allow_lan=True, path=ops_f, audit_file=aud_f))
            self.assertEqual(st_p, 403)
            st_p2, _ = asyncio.run(self.ops.run_lan_request({'action': 'request', 'target': 'ha', 'method': 'GET', 'path': '/admin/secret'}, allow_lan=True, path=ops_f, audit_file=aud_f))
            self.assertEqual(st_p2, 403)
            st_p3, _ = asyncio.run(self.ops.run_lan_request({'action': 'request', 'target': 'ha', 'method': 'GET', 'path': '/api/%2e%2e/admin'}, allow_lan=True, path=ops_f, audit_file=aud_f))
            self.assertEqual(st_p3, 403)

            # Per-rule LAN toggle pauses access cleanly
            self.assertIsNotNone(self.ops.set_lan_rule_enabled('ha', False, path=ops_f))
            st_ldis, _ = asyncio.run(self.ops.run_lan_request({'action': 'request', 'target': 'ha', 'method': 'GET', 'path': '/api/states'}, allow_lan=True, path=ops_f, audit_file=aud_f))
            self.assertEqual(st_ldis, 403)
            self.assertIsNotNone(self.ops.set_lan_rule_enabled('ha', True, path=ops_f))

            # Safe remediation strictly rejects forbidden audio/tunnel services
            for forbidden in ('thinksmart-mic', 'pipewire', 'wireplumber', 'tas5782m-preinit', 'thinksmart-intercom-tunnel'):
                st_r, _ = self.ops.run_safe_remediation('restart_service', forbidden, audit_file=aud_f)
                self.assertEqual(st_r, 403, f'{forbidden} must NEVER be restartable')

    def test_04_commands_d_and_ui_invariants(self):
        cmd_dir = _resolve('/etc/musegadget/commands.d', 'device/configs/etc/musegadget/commands.d')
        allowed_keys = {'description', 'exec', 'required', 'optional', 'timeout_ms'}
        param_types = {'string', 'integer', 'number', 'boolean', 'object', 'array'}
        for fname in (
            'thinksmart.ops.ssh.json', 'thinksmart.ops.lan.json', 'thinksmart.photo.control.json',
            'thinksmart.env.weather.json', 'thinksmart.sys.diag.json', 'thinksmart.camera.snap.json',
            'thinksmart.camera.call.json', 'thinksmart.mic.listen.json',
            'thinksmart.converse.json', 'thinksmart.card.json', 'thinksmart.broadcast.json',
            'thinksmart.tutor.history.json', 'thinksmart.monitor.nodes.json', 'thinksmart.xiaozhi.memory.json',
            'thinksmart.proxy.clash.json', 'thinksmart.music.library.json', 'thinksmart.device.sensors.json',
        ):
            p = cmd_dir / fname
            self.assertTrue(p.is_file(), f'missing {fname}')
            spec = json.loads(p.read_text(encoding='utf-8'))
            self.assertTrue(set(spec).issubset(allowed_keys), fname)
            self.assertIn('-B', spec['exec'])
            for sec in ('required', 'optional'):
                for k, v in (spec.get(sec) or {}).items():
                    self.assertEqual(set(v), {'type', 'description'}, f'{fname}:{k}')
                    self.assertIn(v['type'], param_types)

        adm_html = _resolve('/usr/local/share/thinksmart-admin/index.html', 'device/admin/web/index.html').read_text(encoding='utf-8')
        # Muse sits directly below themes and directly above cfg in VIEWS. The user asked for this order
        # again on 12-23, after two newer pages had come in between.
        v_idx = adm_html.index('const VIEWS = [')
        v_slice = adm_html[v_idx:adm_html.index('];', v_idx)]
        order = [part.split("'", 1)[0] for part in v_slice.split("{ id: '")[1:]]
        self.assertEqual(order[-3:], ['themes', 'muse', 'cfg'])
        # Habit-driven sub-tab order: overview -> inbox -> policy -> family -> ops（连接和配对并进第一页）
        st_idx = adm_html.index('id="museSubTabs"')
        st_end = adm_html.index('</div>', st_idx)
        st_slice = adm_html[st_idx:st_end]
        for a_sub, b_sub in (('overview', 'inbox'), ('inbox', 'policy'), ('policy', 'family'), ('family', 'ops')):
            self.assertLess(st_slice.index(f'data-msub="{a_sub}"'), st_slice.index(f'data-msub="{b_sub}"'))
        self.assertNotIn('var(--bad)', adm_html)
        for marker in (
            'data-view="muse"', 'id="museSec-ops"', 'data-msub="ops"', 'call-auto', 'tsRequestAutoCall',
            'museOpsCard', 'btnMuseOpsKeygen', 'btnMuseOpsCopyCmd', 'btnMuseOpsRotateKey',
            'btnMuseSshKeyFile', 'museSshList', 'museLanList', 'museLanTestBox', 'btnMuseResetPolicy',
            'museOpsKeyDetails',
            'musePerm_ops_ssh_read', 'musePerm_camera_vision', 'musePerm_video_call', 'musePerm_mic_listen',
            'musePerm_tutor_read', 'musePerm_monitor_read', 'musePerm_memory_access', 'musePerm_proxy_control',
            'musePerm_music_library', 'musePerm_sensors_read',
            'api/muse/ops/ssh/save', 'api/muse/ops/ssh/toggle',
            'api/muse/ops/lan/toggle', 'api/muse/ops/audit/clear',
        ):
            self.assertIn(marker, adm_html, f'missing marker {marker}')
        self.assertNotIn('data-mops-sw', adm_html)   # 12-22：权限开关只放在「权限」一页，不再两处都有
        home_html = _resolve('/usr/local/share/thinksmart-home/index.html', 'device/home/web/index.html').read_text(encoding='utf-8')
        self.assertIn('data-muse-card-act', home_html)
        self.assertIn('/api/home/muse/card/action', home_html)
        ov_js = _resolve('/usr/local/share/thinksmart-monitor/home_overlay.js', 'device/monitor/web/home_overlay.js').read_text(encoding='utf-8')
        self.assertIn('#tsMuseActCard', ov_js)
        self.assertIn('handleMusePendingCard', ov_js)

    def test_05_tutor_monitor_memory_sensors_and_clash_ctl(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            # 1. Tutor records
            tdir = td_p / 'tutor'
            tdir.mkdir()
            (tdir / 'history.json').write_text(json.dumps([
                {'id': 'h1', 'title': '一元一次方程', 'question': '解方程 2x+3=7', 'mode': 'solve', 'created_at': 1000, 'steps': [{'title': '移项', 'speech': '把3移到右边'}]},
            ], ensure_ascii=False), encoding='utf-8')
            (tdir / 'mistake_book.json').write_text(json.dumps([
                {'id': 'm1', 'title': '分数通分', 'question': '1/2+1/3', 'subject': '数学', 'weak_focus': '通分', 'graduated': False, 'created_at': 1100, 'next_review_at': 100},
            ], ensure_ascii=False), encoding='utf-8')
            st_t, r_t = self.ops.read_tutor_records({'action': 'summary'}, state_dir=tdir)
            self.assertEqual(st_t, 200)
            self.assertEqual(r_t['history_count'], 1)
            self.assertEqual(r_t['ungraduated_mistakes'], 1)
            self.assertEqual(r_t['due_review_mistakes'], 1)
            st_td, r_td = self.ops.read_tutor_records({'action': 'detail', 'id': 'h1'}, state_dir=tdir)
            self.assertEqual(st_td, 200)
            self.assertEqual(r_td['item']['steps'][0]['title'], '移项')

            # 2. Monitor node formatting & warnings
            st_m, r_m = self.ops.format_monitor_nodes({
                'connected': True, 'nezha_configured': True,
                'servers': [
                    {'id': 1, 'name': '美国优化', 'country': 'us', 'alive': True, 'cpu': 12.5, 'mem_used': 536870912, 'mem_total': 2147483648, 'disk_used': 10, 'disk_total': 100, 'net_out_transfer': 2147483648, 'traffic_limit': '1TB', 'uptime': 7200},
                    {'id': 2, 'name': '日本节点', 'country': 'jp', 'alive': False, 'cpu': 0},
                    {'id': 3, 'name': '同步中节点', 'country': 'sg', 'alive': None, 'cpu': 0},
                ],
            }, voice_summary='1/3 在线', action='summary')
            self.assertEqual(st_m, 200)
            self.assertEqual(r_m['online_count'], 1)
            self.assertTrue(any('日本节点' in w for w in r_m['warnings']))
            self.assertFalse(any('同步中节点' in w for w in r_m['warnings']))

            # 3. Xiaozhi SQLite memory append + duplicate guard + history read
            db_p = td_p / 'chat.db'
            aud_p = td_p / 'aud.jsonl'
            st_a1, r_a1 = self.ops.xiaozhi_memory_action({'action': 'append_memory', 'note': '周五开运动会'}, db_path=db_p, audit_file=aud_p)
            self.assertEqual(st_a1, 200)
            self.assertEqual(r_a1['version'], 1)
            st_a2, r_a2 = self.ops.xiaozhi_memory_action({'action': 'append_memory', 'note': '周五开运动会'}, db_path=db_p, audit_file=aud_p)
            self.assertEqual(st_a2, 200)
            self.assertTrue(r_a2['duplicate'])
            st_gm, r_gm = self.ops.xiaozhi_memory_action({'action': 'get_memory'}, db_path=db_p, audit_file=aud_p)
            self.assertEqual(st_gm, 200)
            self.assertIn('周五开运动会', r_gm['memory']['summary'])
            # set_memory without summary MUST NOT silently wipe long-term memory
            st_wipe, _ = self.ops.xiaozhi_memory_action({'action': 'set_memory', 'note': '写错字段名'}, db_path=db_p, audit_file=aud_p)
            self.assertEqual(st_wipe, 400)
            st_gm2, r_gm2 = self.ops.xiaozhi_memory_action({'action': 'get_memory'}, db_path=db_p, audit_file=aud_p)
            self.assertEqual(st_gm2, 200)
            self.assertIn('周五开运动会', r_gm2['memory']['summary'])

            # 4. Local sensors orientation & lux description
            iio_p = td_p / 'iio'
            dev0 = iio_p / 'iio:device0'
            dev0.mkdir(parents=True)
            (dev0 / 'in_accel_x_raw').write_text('5', encoding='utf-8')
            (dev0 / 'in_accel_y_raw').write_text('-490', encoding='utf-8')
            (dev0 / 'in_accel_z_raw').write_text('150', encoding='utf-8')
            sen = self.ops.read_local_sensors(
                display_snap={'lux': 18.4, 'level': 80, 'auto': True, 'screen_on': True, 'sensor_ok': True},
                ctl_switches={'shutter_closed': False, 'hw_mic_muted': False},
                iio_root=iio_p,
            )
            self.assertEqual(sen['orientation'], 'portrait')
            self.assertEqual(sen['rot_deg'], 90)
            self.assertEqual(sen['light_level'], '室内偏暗')
            self.assertFalse(sen['shutter_closed'])

            # 5. Clash ctl allowlist, slash-in-node support & restart-service allowlist/cooldown/plugin guard
            ctl = _load_mod('ts_r83_ctl', _resolve('/usr/local/sbin/thinksmart-muse-ctl', 'device/system/sbin/thinksmart-muse-ctl'))
            self.assertEqual(ctl._clean_clash_seg('HK / 香港 01'), 'HK / 香港 01')
            self.assertEqual(ctl._clean_clash_seg('../bad'), '')
            self.assertIn('restart-service', ctl.ALLOWED_SOCK_CMDS)
            rc_forb, out_forb = ctl.cmd_restart_service({'service': 'thinksmart-mic'})
            self.assertNotEqual(rc_forb, 0)
            self.assertTrue(out_forb.get('bad_request'))
            import subprocess
            ctl_run = td_p / 'ctl_run'
            ctl_run.mkdir()
            # The old .2f timestamp rounded .006 up. The second request then
            # appeared to predate the first, despite the clock not changing.
            with mock.patch.object(ctl.time, 'time', return_value=1800000000.006), \
                 mock.patch.object(ctl, '_ctl_run_dir', return_value=ctl_run), \
                 mock.patch.object(ctl, '_plugins', types.SimpleNamespace(is_plugin_enabled=lambda _p: True)), \
                 mock.patch.object(ctl, '_run_cmd', return_value=subprocess.CompletedProcess(['systemctl'], 0, '', '')):
                rc_rst, out_rst = ctl.cmd_restart_service({'service': 'thinksmart-home'})
                self.assertEqual(rc_rst, 0)
                self.assertTrue(out_rst.get('ok'))
                # Immediate second restart of same service hits cooldown (busy=True)
                rc_cd, out_cd = ctl.cmd_restart_service({'service': 'thinksmart-home'})
                self.assertNotEqual(rc_cd, 0)
                self.assertTrue(out_cd.get('busy'))
                with mock.patch.object(ctl.time, 'time', return_value=1800000012.006):
                    self.assertEqual(ctl.cmd_restart_service({'service': 'thinksmart-home'})[0], 0)
            with mock.patch.object(ctl, '_ctl_run_dir', return_value=ctl_run), \
                 mock.patch.object(ctl, '_plugins', types.SimpleNamespace(is_plugin_enabled=lambda _p: True)), \
                 mock.patch.object(ctl, '_run_cmd', return_value=subprocess.CompletedProcess(['systemctl'], 1, '', 'boom')):
                rc_rst2, out_rst2 = ctl.cmd_restart_service({'service': 'thinksmart-qqmusic'})
                self.assertNotEqual(rc_rst2, 0)
                self.assertFalse(out_rst2.get('ok'))
            with mock.patch.object(ctl, '_ctl_run_dir', return_value=ctl_run), \
                 mock.patch.object(ctl, '_plugins', types.SimpleNamespace(is_plugin_enabled=lambda _p: False)):
                rc_dis, out_dis = ctl.cmd_restart_service({'service': 'thinksmart-study'})
                self.assertNotEqual(rc_dis, 0)
                self.assertTrue(out_dis.get('disabled'))
            rc_bad, out_bad = ctl.cmd_clash_api({'action': 'mode', 'mode': 'hack'})
            self.assertNotEqual(rc_bad, 0)
            self.assertTrue(out_bad.get('bad_request'))
            with mock.patch.object(ctl, '_mihomo_http', return_value=(204, {}, '')):
                rc_ok, out_ok = ctl.cmd_clash_api({'action': 'mode', 'mode': 'rule'})
                self.assertEqual(rc_ok, 0)
                self.assertEqual(out_ok['mode'], 'Rule')

            # 6. resolve_intercom_urls reads wan_access.json; plain HTTP uses #call (not #call-auto), HTTPS uses #call-auto
            conf_f = td_p / 'local.conf'
            wan_f = td_p / 'wan_access.json'
            conf_f.write_text('Environment="ADMIN_WAN_URL=https://wan.example.com" "ADMIN_LAN_URL=http://192.168.50.229:18091/admin/"\n', encoding='utf-8')
            wan_f.write_text('{"enabled": false}\n', encoding='utf-8')
            u_off = self.ops.resolve_intercom_urls(conf_path=conf_f, wan_access_path=wan_f)
            self.assertFalse(u_off['wan_enabled'])
            self.assertEqual(u_off['call_url'], 'http://192.168.50.229:18091/admin/#call')
            wan_f.write_text('{"enabled": true}\n', encoding='utf-8')
            u_on = self.ops.resolve_intercom_urls(conf_path=conf_f, wan_access_path=wan_f)
            self.assertTrue(u_on['wan_enabled'])
            self.assertEqual(u_on['call_url'], 'https://wan.example.com/admin/#call-auto')

            # 7. Corrupt policy file fails CLOSED, refuses partial overwrite, and recovers cleanly when removed
            bad_pol = td_p / 'corrupt_policy.json'
            bad_pol.write_text('{bad json', encoding='utf-8')
            self.pol.invalidate_cache()
            self.assertFalse(self.pol.is_allowed('ops_ssh_exec', path=bad_pol))
            self.assertFalse(self.pol.is_allowed('camera_vision', path=bad_pol))
            with self.assertRaises(ValueError):
                self.pol.save_policy({'permissions': {'say': False}}, path=bad_pol)
            # Deleting corrupt file must NOT stay stuck fail-closed in cache
            bad_pol.unlink()
            self.assertTrue(self.pol.is_allowed('ops_ssh_exec', path=bad_pol))
            # Creating corrupt file after missing-cache must immediately fail CLOSED (no None==None cache hit!)
            bad_pol.write_text('{corrupt again', encoding='utf-8')
            self.assertFalse(self.pol.is_allowed('ops_ssh_exec', path=bad_pol))
            # Full 24-permission save recovers cleanly from corrupt file
            self.pol.save_policy({'permissions': {k: True for k in self.pol.PERMISSION_IDS}}, path=bad_pol)
            self.assertTrue(self.pol.is_allowed('ops_ssh_exec', path=bad_pol))

            # 8. Xiaozhi memory write discovers real device ID from messages table before device_memory exists
            import sqlite3
            db2 = td_p / 'chat_dev.db'
            con2 = sqlite3.connect(str(db2))
            con2.execute('CREATE TABLE messages (id INTEGER PRIMARY KEY, device TEXT, model TEXT, role TEXT, content TEXT, tool_calls TEXT, created REAL)')
            con2.execute("INSERT INTO messages(device, model, role, content, created) VALUES ('mac-aa-bb', 'ds', 'user', '你好', 100.0)")
            con2.commit()
            con2.close()
            st_w, r_w = self.ops.xiaozhi_memory_action({'action': 'append_memory', 'note': '孩子周三游泳'}, db_path=db2, audit_file=aud_p)
            self.assertEqual(st_w, 200)
            self.assertEqual(r_w['device'], 'mac-aa-bb')
            st_r, r_r = self.ops.xiaozhi_memory_action({'action': 'summary'}, db_path=db2, audit_file=aud_p)
            self.assertEqual(st_r, 200)
            self.assertEqual(r_r['device'], 'mac-aa-bb')
            self.assertIn('孩子周三游泳', r_r['memory']['summary'])

    def test_06_round3_security_hardening_and_parity(self):
        # 1. Strict RO exact-match allowlists block GNU prefix abbreviations, /dev readers, & secret paths
        for good in (
            'journalctl -u ssh -n 50 --no-pager',
            'smartctl -a /dev/sda',
            'smartctl --scan',
            'mdadm --detail /dev/md0',
            'docker ps --format table',
            'ps -ef',
            'systemctl status --no-pager sshd',
            'systemctl show -p ActiveState sshd',
            'ping -c 2 -W 1 8.8.8.8',
            'cat /dev/null',
            'grep -i error /var/log/syslog',
        ):
            ok, why = self.ops.is_safe_readonly_command(good)
            self.assertTrue(ok, f'R3 valid RO cmd rejected: {good} ({why})')

        for bad in (
            'mdadm -D --stop /dev/md0',
            'mdadm -D --zero-superblock /dev/sda1',
            'ss --ki dst 1.2.3.4',
            'ss -E',
            'sensors --se',
            'btrfs device stats --res /',
            'journalctl --rot',
            'journalctl --flu',
            'journalctl --syn',
            'journalctl --smart-relinquish-var',
            'smartctl -l scterc,70,70 /dev/sda',
            'cat /dev/watchdog',
            'head -n 1 /dev/sda',
            'wc --files0-from=/etc/shadow',
            'du --files0-from=/etc/shadow',
            'grep --rec root //etc',
            'ps aeww',
            'systemctl status -H root@10.0.0.1 sshd',
            'systemctl show sshd',
            'systemctl show -p Environment sshd',
            'ping -c 1 -ni 0.001 1.1.1.1',
            'docker stats --format --no-stream',
            'free -s 1',
            'netstat -c',
            'findmnt -p',
            'cat /etc/ssh/ssh_host_ed25519_key',
            'cat /proc/1/task/1/environ',
            'cat //etc/shadow',
            'stat /etc/shadow',
        ):
            ok, _ = self.ops.is_safe_readonly_command(bad)
            self.assertFalse(ok, f'R3 dangerous RO cmd must be blocked: {bad}')

        # 2. Partial PEM & Docker Env redaction
        red_pem = self.ops.redact_secrets('-----' + 'BEGIN RSA PRIVATE ' + 'KEY-----\nTRUNCATED_SECRET_BYTES')
        self.assertNotIn('TRUNCATED_SECRET_BYTES', red_pem)
        red_env = self.ops.redact_secrets('[{"Config": {"Env": ["MY_SECRET=xyz987", "PATH=/usr/bin"]}}]')
        self.assertNotIn('xyz987', red_env)

        # 3. LAN SSRF (0.0.0.0/8, % zone ID) & transport auth_header_name rejection
        with tempfile.TemporaryDirectory() as td:
            ops_f = pathlib.Path(td) / 'muse_ops.json'
            for bad_url in ('http://0.0.0.0:8080', 'http://0.1.2.3:8080', 'http://[fe80::1%25eth0]:8080'):
                with self.assertRaises(ValueError, msg=bad_url):
                    self.ops.upsert_lan_rule({'id': 'b1', 'base_url': bad_url}, path=ops_f)
            for bad_hdr in ('Host', 'Content-Length', 'Transfer-Encoding', 'Connection', 'Proxy-Authorization'):
                with self.assertRaises(ValueError, msg=bad_hdr):
                    self.ops.upsert_lan_rule({
                        'id': 'b2', 'base_url': 'http://192.168.50.10:8123',
                        'auth_header_name': bad_hdr, 'auth_header_value': 'x',
                    }, path=ops_f)

        # 4. Policy OverflowError & URL port validation
        self.assertEqual(self.pol.sanitize_http_url('http://192.168.1.1:99999'), '')
        self.assertIsNotNone(self.pol.sanitize_card({'title': '溢出测试', 'body': 'ok', 'expires_at': 1e309}))
        self.assertFalse(self.pol.goodnight_scene_expired(1e309))

        # 5. xiaozhi.memory schema & hook clear bool validation
        cmd_p = _resolve('/etc/musegadget/commands.d/thinksmart.xiaozhi.memory.json', 'device/configs/etc/musegadget/commands.d/thinksmart.xiaozhi.memory.json')
        cmd_spec = json.loads(cmd_p.read_text(encoding='utf-8'))
        self.assertEqual(cmd_spec['optional']['clear']['type'], 'boolean')
        hook_mod = _load_mod('ts_r83_hook_cli', _resolve('/usr/local/bin/thinksmart-muse-hook', 'device/system/bin/thinksmart-muse-hook'))
        rc_clr, out_clr = hook_mod._cmd_xiaozhi_memory({'action': 'set_memory', 'clear': 'yes'})
        self.assertNotEqual(rc_clr, 0)
        self.assertFalse(out_clr['ok'])

        # 6. Intercom _is_direct_loopback_internal rejects Forwarded / CF-Connecting-IP / Via
        ic_mod = _load_mod('ts_r83_intercom', _resolve('/usr/local/bin/thinksmart-intercom.py', 'device/intercom/thinksmart-intercom.py'))
        for hdr_k, hdr_v in (('Forwarded', 'for=1.2.3.4'), ('CF-Connecting-IP', '1.2.3.4'), ('Via', '1.1 proxy')):
            fake_req = types.SimpleNamespace(remote='127.0.0.1', headers={hdr_k: hdr_v})
            self.assertFalse(ic_mod._is_direct_loopback_internal(fake_req), f'{hdr_k} must fail loopback check')
        ok_req = types.SimpleNamespace(remote='127.0.0.1', headers={})
        self.assertTrue(ic_mod._is_direct_loopback_internal(ok_req))

        # 7. Admin backup restore: sanitized lan_rules missing id MUST NOT inherit existing auth_header_value
        adm_path = _resolve('/usr/local/bin/thinksmart-admin.py', 'device/admin/thinksmart-admin.py')
        adm_src = adm_path.read_text(encoding='utf-8')
        self.assertIn("arc in ('client/muse_policy.json', 'client/muse_ops.json') and not isinstance(parsed, dict)", adm_src)
        self.assertIn('has_explicit_raw_aval', adm_src)


class TestMuseHookEndpointsAsync(unittest.IsolatedAsyncioTestCase):
    async def test_01_converse_camera_diag_env_photo_and_card_action(self):
        client_root = _resolve('/opt/thinksmart/client/current/thinksmart_client', 'device/xiaozhi-client/thinksmart_client').parent
        try:
            import aiohttp  # noqa: F401
            from aiohttp import web
            from aiohttp.test_utils import TestClient, TestServer
        except ImportError:
            self.skipTest('aiohttp unavailable')
        sys.path.insert(0, str(client_root))
        try:
            from thinksmart_client import muse_api, muse_hook_handlers
        except ImportError as exc:
            self.skipTest(f'client deps unavailable: {exc}')

        pol = _load_mod('ts_r83_pol2', _resolve('/usr/local/bin/thinksmart_muse_policy.py', 'device/system/bin/thinksmart_muse_policy.py'))
        ops = _load_mod('ts_r83_ops2', _resolve('/usr/local/bin/thinksmart_muse_ops.py', 'device/system/bin/thinksmart_muse_ops.py'))

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            pol_p = td_p / 'muse_policy.json'
            inbox_p = td_p / 'inbox.json'
            pol.save_policy({'permissions': {k: True for k in pol.PERMISSION_IDS}, 'night_dnd': {'enabled': False}}, path=pol_p)
            old_inb = os.environ.get('THINKSMART_MUSE_INBOX')
            os.environ['THINKSMART_MUSE_INBOX'] = str(inbox_p)
            try:
                spoke = []
                navs = []
                voice_started = []

                async def fake_say(text, tag='muse'):
                    spoke.append((text, tag))

                async def fake_voice_start():
                    voice_started.append(True)
                    return 200, {'ok': True}

                fake_client = types.SimpleNamespace(
                    screen=types.SimpleNamespace(poke=lambda: None, dimmed=False),
                    screen_phase='awake',
                    screen_night=False,
                    ring=None,
                    keys=types.SimpleNamespace(mic_on=True),
                    events=types.SimpleNamespace(publish=lambda *_a, **_k: None),
                    navigate_screen=lambda **kw: (navs.append(kw), {'page': kw.get('page')})[1],
                    say_internal=fake_say,
                    muse_voice=types.SimpleNamespace(start=fake_voice_start),
                )

                app = web.Application()
                muse_hook_handlers.register_hook_routes(
                    app,
                    fake_client,
                    get_plugins=lambda: types.SimpleNamespace(is_plugin_enabled=lambda _n: True),
                    get_policy=lambda: types.SimpleNamespace(
                        is_allowed=lambda k: pol.is_allowed(k, path=pol_p),
                        permission_label=pol.permission_label,
                        evaluate_dnd=lambda *_a, **kw: {'silent': False, 'reason': 'daytime', 'urgent_override': False},
                        sanitize_card=pol.sanitize_card,
                    ),
                    create_alarm_fn=None,
                )

                async with TestClient(TestServer(app)) as cli:
                    # 1. Proactive converse: speaks opening, navigates to muse, auto-starts live voice call!
                    r_conv = await cli.post('/converse', json={'opening': '晚上想吃什么？', 'who': '妈妈', 'auto_listen': True})
                    self.assertEqual(r_conv.status, 200)
                    j_conv = await r_conv.json()
                    self.assertTrue(j_conv['started'])
                    await asyncio.sleep(0.4)
                    self.assertTrue(any('晚上想吃什么' in x[0] for x in spoke))
                    self.assertTrue(any(n.get('page') == 'muse' for n in navs))
                    self.assertEqual(len(voice_started), 1)

                    # 2. Sys diag read-only status works
                    r_diag = await cli.post('/sys/diag', json={'action': 'status'})
                    self.assertEqual(r_diag.status, 200)
                    j_diag = await r_diag.json()
                    self.assertTrue(j_diag['ok'])
                    self.assertIn('disks', j_diag['data'])

                    # 3. Camera snap shutter-closed handling
                    with mock.patch.object(ops, 'capture_camera_snapshot', return_value=(409, {'ok': False, 'shutter_closed': True, 'error': '物理镜头盖已合上'})):
                        muse_hook_handlers._OPS_MOD = ops
                        r_cam = await cli.post('/camera/snap', json={})
                        self.assertEqual(r_cam.status, 409)
                        self.assertTrue((await r_cam.json())['shutter_closed'])

                    # 4. Card with interactive actions + execute_card_action (single-shot + idempotent!)
                    r_card = await cli.post('/card', json={
                        'title': '清理确认',
                        'body': '发现 5 个临时缓存，是否清理？',
                        'speak': False,
                        'actions': [
                            {'id': 'clean', 'label': '立即清理', 'style': 'primary', 'ops': {'kind': 'sys_remediate', 'target': 'clean_cache'}},
                            {'id': 'skip', 'label': '忽略', 'style': 'secondary', 'dismiss_only': True},
                        ],
                    })
                    self.assertEqual(r_card.status, 200)
                    jc = await r_card.json()
                    cid = jc['id']
                    self.assertTrue(cid)
                    self.assertEqual(len(jc['card']['actions']), 2)

                    with mock.patch.object(ops, 'run_safe_remediation', return_value=(200, {'ok': True, 'message': '已清理缓存'})), \
                         mock.patch.object(muse_api, 'push_report', return_value=(200, {'ok': True})):
                        st_a, res_a = await muse_hook_handlers.execute_card_action(
                            fake_client, cid, 'clean',
                            get_policy=lambda: types.SimpleNamespace(is_allowed=lambda k: pol.is_allowed(k, path=pol_p)),
                            inbox_path=inbox_p,
                        )
                        self.assertEqual(st_a, 200)
                        self.assertTrue(res_a['ok'])
                        self.assertEqual(res_a['action_taken']['id'], 'clean')
                        # Second tap is idempotent (already_handled)
                        st_a2, res_a2 = await muse_hook_handlers.execute_card_action(
                            fake_client, cid, 'clean',
                            get_policy=lambda: types.SimpleNamespace(is_allowed=lambda k: pol.is_allowed(k, path=pol_p)),
                            inbox_path=inbox_p,
                        )
                        self.assertEqual(st_a2, 200)
                        self.assertTrue(res_a2['already_handled'])

                    # 5. New endpoints: sensors + permission gate on proxy_control when turned off
                    muse_hook_handlers._OPS_MOD = ops
                    with mock.patch.object(ops, 'call_muse_ctl_sock', return_value=(200, {'ok': True, 'shutter_closed': False, 'hw_mic_muted': False})):
                        r_sen = await cli.post('/device/sensors', json={})
                        self.assertEqual(r_sen.status, 200)
                        j_sen = await r_sen.json()
                        self.assertTrue(j_sen['ok'])
                        self.assertIn('orientation', j_sen['data'])

                    pol.save_policy({'permissions': {'proxy_control': False}}, path=pol_p)
                    r_px = await cli.post('/proxy/clash', json={'action': 'status'})
                    self.assertEqual(r_px.status, 403)

                    # 6. Video call invite & mic status endpoints + permission gating
                    r_vc = await cli.post('/camera/call', json={'action': 'status'})
                    self.assertEqual(r_vc.status, 200)
                    j_vc = await r_vc.json()
                    self.assertTrue(j_vc['ok'])
                    self.assertIn('call_url', j_vc)

                    r_mic = await cli.post('/mic/listen', json={'action': 'status'})
                    self.assertEqual(r_mic.status, 200)
                    j_mic = await r_mic.json()
                    self.assertTrue(j_mic['ok'])
                    self.assertIn('mic_on', j_mic)

                    pol.save_policy({'permissions': {'mic_listen': False, 'video_call': False}}, path=pol_p)
                    self.assertEqual((await cli.post('/mic/listen', json={'action': 'level'})).status, 403)
                    self.assertEqual((await cli.post('/camera/call', json={'action': 'start'})).status, 403)
                    # Recording a video clip with audio requires mic_listen too!
                    self.assertEqual((await cli.post('/camera/snap', json={'action': 'record_clip', 'with_audio': True})).status, 403)
                    # Proactive converse (auto_listen=True) and broadcast (listen=True) MUST also enforce mic_listen!
                    r_conv_deny = await cli.post('/converse', json={'opening': '在吗', 'auto_listen': True})
                    self.assertEqual(r_conv_deny.status, 403)
                    self.assertEqual((await r_conv_deny.json()).get('permission'), 'mic_listen')
                    r_bc_deny = await cli.post('/broadcast', json={'text': '开饭啦', 'listen': True})
                    self.assertEqual(r_bc_deny.status, 403)
                    self.assertEqual((await r_bc_deny.json()).get('permission'), 'mic_listen')
                    # Re-enable mic_listen for remaining checks
                    pol.save_policy({'permissions': {'mic_listen': True}}, path=pol_p)

                    # 7. Empty opening + auto_listen=False rejected; failed card ops stays retryable; 403 card ops is non-retryable & concurrent double-tap executes once
                    self.assertEqual((await cli.post('/converse', json={'auto_listen': False})).status, 400)
                    r_c2 = await cli.post('/card', json={
                        'title': '失败可重试测试', 'body': '测试重试', 'speak': False,
                        'actions': [{'id': 'go', 'label': '执行', 'ops': {'kind': 'sys_remediate', 'target': 'clean_cache'}}],
                    })
                    cid2 = (await r_c2.json())['id']
                    # Disabled sys_diag returns 403 non-retryable
                    pol.save_policy({'permissions': {'sys_diag': False}}, path=pol_p)
                    st_403, res_403 = await muse_hook_handlers.execute_card_action(
                        fake_client, cid2, 'go',
                        get_policy=lambda: types.SimpleNamespace(is_allowed=lambda k: pol.is_allowed(k, path=pol_p)),
                        inbox_path=inbox_p,
                    )
                    self.assertEqual(st_403, 403)
                    self.assertFalse(res_403.get('retryable'))
                    pol.save_policy({'permissions': {'sys_diag': True}}, path=pol_p)
                    with mock.patch.object(ops, 'run_safe_remediation', return_value=(502, {'ok': False, 'error': '临时失败'})):
                        st_f, res_f = await muse_hook_handlers.execute_card_action(
                            fake_client, cid2, 'go',
                            get_policy=lambda: types.SimpleNamespace(is_allowed=lambda k: pol.is_allowed(k, path=pol_p)),
                            inbox_path=inbox_p,
                        )
                        self.assertEqual(st_f, 502)
                        self.assertTrue(res_f.get('retryable'))
                    # Concurrent double-tap executes remediation ONLY ONCE
                    rem_calls = []

                    def _slow_remediate(*_a, **_k):
                        import time as _t
                        _t.sleep(0.08)
                        rem_calls.append(1)
                        return 200, {'ok': True, 'message': '重试成功'}

                    with mock.patch.object(ops, 'run_safe_remediation', side_effect=_slow_remediate), \
                         mock.patch.object(muse_api, 'push_report', return_value=(200, {'ok': True})):
                        res_pair = await asyncio.gather(
                            muse_hook_handlers.execute_card_action(
                                fake_client, cid2, 'go',
                                get_policy=lambda: types.SimpleNamespace(is_allowed=lambda k: pol.is_allowed(k, path=pol_p)),
                                inbox_path=inbox_p,
                            ),
                            muse_hook_handlers.execute_card_action(
                                fake_client, cid2, 'go',
                                get_policy=lambda: types.SimpleNamespace(is_allowed=lambda k: pol.is_allowed(k, path=pol_p)),
                                inbox_path=inbox_p,
                            ),
                        )
                        self.assertEqual(len(rem_calls), 1)
                        self.assertTrue(all(st == 200 and r['ok'] for st, r in res_pair))
                        self.assertEqual(sum(1 for _, r in res_pair if r.get('already_handled')), 1)

                    # 8. Round 3 async checks: card_missing on 404, MUSE_TTS_TAGS, cancel all confirm, converse display/say_false guards
                    st_404, res_404 = await muse_hook_handlers.execute_card_action(
                        fake_client, 'nonexistent-card', 'go',
                        get_policy=lambda: types.SimpleNamespace(is_allowed=lambda k: pol.is_allowed(k, path=pol_p)),
                        inbox_path=inbox_p,
                    )
                    self.assertEqual(st_404, 404)
                    self.assertTrue(res_404.get('card_missing'))
                    for req_tag in ('muse-broadcast', 'muse-converse', 'muse-videocall'):
                        self.assertIn(req_tag, muse_api.MUSE_TTS_TAGS)

                    # converse with device_display=False does not navigate; say_internal=False aborts mv.start()
                    navs.clear()
                    voice_started.clear()
                    pol.save_policy({'permissions': {'device_display': False, 'notify_card': True, 'mic_listen': True}}, path=pol_p)

                    async def fake_say_fail(_text, tag='muse'):
                        return False

                    fake_client.say_internal = fake_say_fail
                    r_conv2 = await cli.post('/converse', json={'opening': '测试中止', 'auto_listen': True, 'chime': False})
                    self.assertEqual(r_conv2.status, 200)
                    await asyncio.sleep(0.35)
                    self.assertEqual(navs, [])
                    self.assertEqual(voice_started, [])
                    fake_client.say_internal = fake_say
                    pol.save_policy({'permissions': {'device_display': True}}, path=pol_p)
            finally:
                if old_inb is None:
                    os.environ.pop('THINKSMART_MUSE_INBOX', None)
                else:
                    os.environ['THINKSMART_MUSE_INBOX'] = old_inb


if __name__ == '__main__':
    unittest.main()
