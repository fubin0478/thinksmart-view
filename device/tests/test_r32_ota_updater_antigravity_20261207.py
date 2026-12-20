#!/usr/bin/env python3
"""Regression & sandbox E2E tests for ThinkSmart View self-owned GitHub OTA auto-update (Scheme A)."""
from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
IS_REPO = (TESTS_DIR.parent / 'home' / 'thinksmart-home.py').is_file()
DEV_DIR = TESTS_DIR.parent if IS_REPO else None
REPO_ROOT = DEV_DIR.parent if DEV_DIR is not None else None
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
SYS_SBIN = (DEV_DIR / 'system' / 'sbin') if IS_REPO else Path('/usr/local/sbin')
V2_DIR = (DEV_DIR / 'xiaozhi-client' / 'web' / 'v2') if IS_REPO else Path('/opt/thinksmart/client/1.0.0-self/web/v2')
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')

if str(SYS_BIN) not in sys.path:
    sys.path.insert(0, str(SYS_BIN))
import thinksmart_ota as ota  # noqa: E402


def _load_ota_ctl():
    ctl_path = str(SYS_SBIN / 'thinksmart-ota-ctl')
    loader = importlib.machinery.SourceFileLoader('thinksmart_ota_ctl_mod', ctl_path)
    spec = importlib.util.spec_from_loader('thinksmart_ota_ctl_mod', loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _read_src_rel(rel: str) -> bytes:
    if IS_REPO and DEV_DIR is not None:
        return (DEV_DIR / rel).read_bytes()
    mapping = {
        'home/thinksmart-home.py': Path('/usr/local/bin/thinksmart-home.py'),
        'system/bin/thinksmart_plugins.py': Path('/usr/local/bin/thinksmart_plugins.py'),
        'system/bin/thinksmart_ota.py': Path('/usr/local/bin/thinksmart_ota.py'),
        'system/bin/thinksmart_http.py': Path('/usr/local/bin/thinksmart_http.py'),
        'system/sbin/thinksmart-ota-ctl': Path('/usr/local/sbin/thinksmart-ota-ctl'),
    }
    return mapping[rel].read_bytes()


def _make_dev_tarball(tar_path: Path, dev_override: dict[str, bytes] | None = None, extra_files: dict[str, bytes] | None = None) -> None:
    """Create a minimal GitHub-style tarball containing core repo files for sandbox OTA tests."""
    dev_override = dev_override or {}
    extra_files = extra_files or {}
    core_rel = [
        'home/thinksmart-home.py',
        'system/bin/thinksmart_plugins.py',
        'system/bin/thinksmart_ota.py',
        'system/bin/thinksmart_http.py',
        'system/sbin/thinksmart-ota-ctl',
    ]
    prefix = 'fubin0478-thinksmart-view-abc1234/device'
    with tarfile.open(tar_path, 'w:gz') as tf:
        for rel in core_rel:
            data = dev_override.get(rel)
            if data is None:
                data = _read_src_rel(rel)
            ti = tarfile.TarInfo(f'{prefix}/{rel}')
            ti.size = len(data)
            ti.mode = 0o755 if rel.endswith('ctl') else 0o644
            tf.addfile(ti, io.BytesIO(data))
        for rel, data in extra_files.items():
            ti = tarfile.TarInfo(f'{prefix}/{rel}')
            ti.size = len(data)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))


class TestR32OtaUpdater(unittest.TestCase):
    def test_scheme_a_defaults_and_ssrf_validation(self):
        self.assertEqual(ota.DEFAULT_CONFIG['repo'], 'fubin0478/thinksmart-view')
        self.assertEqual(ota.DEFAULT_CONFIG['channel'], 'release')
        self.assertNotIn('branch', ota.DEFAULT_CONFIG)
        self.assertFalse(ota.DEFAULT_CONFIG['auto_update'])
        self.assertTrue(ota.DEFAULT_CONFIG['use_local_proxy'])
        self.assertEqual(ota.DEFAULT_CONFIG['mirror'], '')

        valid, err = ota.validate_ota_config_patch({
            'channel': 'release',
            'auto_update': True,
            'mirror': '',
            'repo': 'fubin0478/thinksmart-view',
            'use_local_proxy': False,
        })
        self.assertIsNone(err)
        assert valid is not None
        self.assertEqual(valid['mirror'], '')
        self.assertEqual(valid['channel'], 'release')
        self.assertTrue(valid['auto_update'])

        bad_cases = [
            {},
            {'unknown_key': 1},
            {'repo': '../evil/repo'},
            {'repo': 'onlyone'},
            {'repo': 'upstream-example/another-project'},
            {'channel': 'main'},
            {'channel': 'nightly'},
            {'branch': 'main'},
            {'auto_update': 'yes'},
            {'use_local_proxy': 1},
            {'auto_window': '99:99'},
            {'mirror': 'http://mirror.example.com'},
            {'mirror': 'https://127.0.0.1/gh'},
            {'mirror': 'https://localhost:8080/gh'},
            {'mirror': 'https://192.168.50.1/gh'},
            {'mirror': 'https://10.0.0.5/gh'},
            {'mirror': 'https://nas.local/gh'},
            {'mirror': 'https://github.com/..'},
            {'mirror': 'https://user:pass@gh-proxy.org/'},
            {'mirror': 'https://gh-proxy.org:8443/'},
            {'mirror': 'https://gh-proxy.org/?x=1'},
        ]
        for patch in bad_cases:
            res, e = ota.validate_ota_config_patch(patch)
            self.assertIsNone(res, f'Should reject {patch}')
            self.assertTrue(e)

        # ghproxy-style https prefix is allowed, normalized with a trailing slash and reloaded from disk.
        for raw_m in ('https://gh-proxy.org', 'https://gh-proxy.org/', ' https://GH-PROXY.org '):
            m_ok, m_err = ota.validate_ota_config_patch({'mirror': raw_m})
            self.assertIsNone(m_err, raw_m)
            assert m_ok is not None
            self.assertEqual(m_ok['mirror'], 'https://gh-proxy.org/')
        with tempfile.TemporaryDirectory(prefix='ts_ota_conf_') as td:
            conf_p = Path(td) / 'ota.json'
            saved, save_err = ota.save_ota_config({'mirror': 'https://gh-proxy.org'}, conf_p)
            self.assertIsNone(save_err)
            self.assertEqual((saved or {}).get('mirror'), 'https://gh-proxy.org/')
            self.assertEqual(ota.load_ota_config(conf_p).get('mirror'), 'https://gh-proxy.org/')

        p_ok, p_err = ota.validate_ota_payload({'action': 'rollback', 'backup': 'thinksmart-ota-20261207-033000'})
        self.assertIsNone(p_err)
        self.assertEqual(p_ok['action'], 'rollback')

        p_bad, pe = ota.validate_ota_payload({'action': 'rollback', 'backup': '../../etc/passwd'})
        self.assertIsNone(p_bad)
        self.assertTrue(pe)

        ref_bad, re_err = ota.validate_ota_payload({'action': 'apply', 'ref': 'main'})
        self.assertIsNone(ref_bad)
        self.assertTrue(re_err)

    def test_mirror_prefix_routes_and_redirect_guard(self):
        ctl = _load_ota_ctl()
        cfg = {'mirror': 'https://gh-proxy.org/', 'use_local_proxy': False}
        tar_url = 'https://codeload.github.com/fubin0478/thinksmart-view/tar.gz/' + 'a' * 40
        routes = ctl._build_routes(tar_url, cfg)
        self.assertEqual(routes[0], (None, 'https://gh-proxy.org/' + tar_url))
        self.assertEqual(routes[-1], (None, tar_url))
        api_url = 'https://api.github.com/repos/fubin0478/thinksmart-view/releases/latest'
        self.assertEqual(ctl._build_routes(api_url, cfg), [(None, api_url)])
        self.assertEqual(ctl._build_routes(tar_url, {'use_local_proxy': False}), [(None, tar_url)])
        self.assertTrue(ctl._is_trusted_url('https://gh-proxy.org/' + tar_url, cfg))
        self.assertFalse(ctl._is_trusted_url('https://evil.example/' + tar_url, cfg))
        self.assertFalse(ctl._is_trusted_url('https://gh-proxy.org/https://evil.example/x', cfg))
        with self.assertRaises(urllib.error.URLError):
            ctl._GitHubRedirect(cfg).redirect_request(
                mock.Mock(), None, 302, 'Found', {}, 'https://evil.example/' + tar_url)

    def test_13_module_manifest_and_legacy_untouched(self):
        # Ensure forbidden restart list protects mic/audio/tunnel
        for u in ('thinksmart-mic.service', 'pipewire.service', 'wireplumber.service', 'thinksmart-intercom-tunnel.service'):
            self.assertIn(u, ota.FORBIDDEN_RESTART_UNITS)

        if IS_REPO and DEV_DIR is not None:
            items = ota.collect_device_manifest(DEV_DIR)
            mods = {it['module'] for it in items}
            for req_mod in ('client', 'hub', 'admin', 'tutor', 'home', 'qqmusic', 'monitor', 'intercom', 'study', 'kiosk', 'system'):
                self.assertIn(req_mod, mods, f'Missing module {req_mod}')
            rpaths = {it['remote_path'] for it in items}
            self.assertIn('/usr/local/bin/thinksmart_ota.py', rpaths)
            self.assertIn('/usr/local/sbin/thinksmart-ota-ctl', rpaths)
            self.assertIn('/etc/systemd/system/thinksmart-ota-ctl.socket', rpaths)
            self.assertIn('/etc/systemd/system/thinksmart-ota-auto.timer', rpaths)
            self.assertIn('/etc/sudoers.d/thinksmart-ota-ctl', rpaths)
            self.assertIn('/opt/thinksmart/client/1.0.0-self/thinksmart_client/ota.py', rpaths)
            self.assertNotIn('/usr/local/bin/thinksmart_ota.pyc', rpaths)
            self.assertNotIn('/etc/thinksmart-ota.json', rpaths)
            self.assertNotIn('/etc/thinksmart-plugins.json', rpaths)
            legacy_update = DEV_DIR / 'xiaozhi-client' / 'thinksmart_client' / 'update.py'
        else:
            for live_p in (
                SYS_BIN / 'thinksmart_ota.py',
                SYS_SBIN / 'thinksmart-ota-ctl',
                Path('/etc/systemd/system/thinksmart-ota-ctl.socket'),
                Path('/etc/systemd/system/thinksmart-ota-auto.timer'),
                Path('/etc/sudoers.d/thinksmart-ota-ctl'),
                Path('/opt/thinksmart/client/1.0.0-self/thinksmart_client/ota.py'),
            ):
                self.assertTrue(live_p.is_file(), f'Missing live OTA file {live_p}')
            legacy_update = Path('/opt/thinksmart/client/1.0.0-self/thinksmart_client/update.py')

        # Ensure Scheme-A did NOT hijack legacy upstream update stubs
        if legacy_update.is_file():
            self.assertNotIn('thinksmart_ota', legacy_update.read_text(encoding='utf-8'))

    def test_sandbox_check_apply_health_fail_rollback_and_preserve_user_state(self):
        ctl = _load_ota_ctl()
        with tempfile.TemporaryDirectory(prefix='ts_ota_sb_') as td:
            root = Path(td).resolve()
            conf_p = root / 'etc' / 'thinksmart-ota.json'
            state_d = root / 'var' / 'lib' / 'thinksmart-ota'
            bk_d = root / 'var' / 'backups'
            sb_root = root / 'sysroot'

            # Seed existing device files + user data that MUST be preserved
            home_py = sb_root / 'usr' / 'local' / 'bin' / 'thinksmart-home.py'
            home_py.parent.mkdir(parents=True, exist_ok=True)
            home_py.write_text('# v1 home\n', encoding='utf-8')

            ota_py_live = sb_root / 'usr' / 'local' / 'bin' / 'thinksmart_ota.py'
            ota_py_live.write_text((SYS_BIN / 'thinksmart_ota.py').read_text(encoding='utf-8'), encoding='utf-8')

            plg_py_live = sb_root / 'usr' / 'local' / 'bin' / 'thinksmart_plugins.py'
            plg_py_live.write_text((SYS_BIN / 'thinksmart_plugins.py').read_text(encoding='utf-8'), encoding='utf-8')

            http_py_live = sb_root / 'usr' / 'local' / 'bin' / 'thinksmart_http.py'
            http_py_live.write_text((SYS_BIN / 'thinksmart_http.py').read_text(encoding='utf-8'), encoding='utf-8')

            ctl_live = sb_root / 'usr' / 'local' / 'sbin' / 'thinksmart-ota-ctl'
            ctl_live.parent.mkdir(parents=True, exist_ok=True)
            ctl_live.write_text((SYS_SBIN / 'thinksmart-ota-ctl').read_text(encoding='utf-8'), encoding='utf-8')

            user_plg = sb_root / 'etc' / 'thinksmart-plugins.json'
            user_plg.parent.mkdir(parents=True, exist_ok=True)
            user_plg.write_text('{"qqmusic": false}\n', encoding='utf-8')

            hub_db = sb_root / 'home' / 'ubuntu' / 'xiaozhi-hub-server' / 'main' / 'xiaozhi-server' / 'data' / 'user.db'
            hub_db.parent.mkdir(parents=True, exist_ok=True)
            hub_db.write_bytes(b'USER_SQLITE_DATA')

            stale_client = sb_root / 'opt' / 'thinksmart' / 'client' / '1.0.0-self' / 'old_obsolete.py'
            stale_client.parent.mkdir(parents=True, exist_ok=True)
            stale_client.write_text('# obsolete\n', encoding='utf-8')

            env_patch = {
                ota.OTA_CONF_ENV: str(conf_p),
                ota.OTA_STATE_DIR_ENV: str(state_d),
                ota.OTA_BACKUPS_DIR_ENV: str(bk_d),
                'TS_OTA_NO_SYSTEMD': '1',
                'TS_OTA_ROOT': str(sb_root),
                'TS_OTA_SKIP_HEALTH': '1',
            }
            with mock.patch.dict(os.environ, env_patch):
                # 1) Release 404 -> no_release=True cleanly
                with mock.patch.object(ctl, '_fetch_github_json', side_effect=urllib.error.HTTPError('url', 404, 'Not Found', {}, None)):
                    chk_404 = ctl.handle_request({'action': 'check'})
                self.assertTrue(chk_404['ok'])
                self.assertTrue(chk_404['check']['no_release'])
                self.assertFalse(chk_404['check']['available'])

                # 1b) Default 1.0.0 installed matches v1.0.0 release cleanly (up-to-date)
                with mock.patch.object(ctl, '_fetch_github_json', return_value={'tag_name': 'v1.0.0', 'name': 'v1.0.0', 'body': ''}):
                    chk_same = ctl.handle_request({'action': 'check'})
                self.assertTrue(chk_same['ok'])
                self.assertFalse(chk_same['check']['available'])
                self.assertIn('当前已是最新稳定版 (v1.0.0)', chk_same['check']['message'])

                # 2) Release available -> checks tag & tarball_url
                rel_json = {
                    'tag_name': 'v2.1.0',
                    'name': 'OTA Auto Update Support',
                    'body': '- Added OTA updates',
                    'published_at': '2026-12-07T08:00:00Z',
                    'target_commitish': 'deadbeef1234',
                    'tarball_url': 'https://api.github.com/repos/fubin0478/thinksmart-view/tarball/v2.1.0',
                }
                with mock.patch.object(ctl, '_fetch_github_json', side_effect=[rel_json, {'sha': '2' * 40}]):
                    chk_ok = ctl.handle_request({'action': 'check'})
                self.assertTrue(chk_ok['ok'])
                self.assertTrue(chk_ok['check']['available'])
                self.assertEqual(chk_ok['check']['version'], 'v2.1.0')
                self.assertTrue(chk_ok['check']['download_url'].endswith('/' + '2' * 40))

                # 3) Legacy channel='main' on disk is coerced to 'release'; config rejects channel='main'
                ota.atomic_write_json(conf_p, {'repo': 'fubin0478/thinksmart-view', 'channel': 'main'})
                self.assertEqual(ota.load_ota_config()['channel'], 'release')
                rej_main = ctl.handle_request({'action': 'config', 'config': {'channel': 'main'}})
                self.assertFalse(rej_main['ok'])

                # 4) Apply from tarball via apply_from_dev_dir + _safe_extract_tar
                tar_v2 = root / 'release-v2.1.0.tar.gz'
                _make_dev_tarball(
                    tar_v2,
                    dev_override={'home/thinksmart-home.py': b'# v2.1.0 updated home\n'},
                )
                extract_v2 = root / 'extract_v2'
                extract_v2.mkdir()
                dev_dir_v2 = ctl._safe_extract_tar(tar_v2, extract_v2)
                st_apply = ctl.apply_from_dev_dir(
                    dev_dir_v2,
                    {'version': 'v2.1.0', 'commit': 'deadbeef1234', 'short': 'deadbee', 'channel': 'release', 'subject': 'Release v2.1.0'},
                    root_prefix=str(sb_root),
                )
                self.assertFalse(st_apply['busy'])
                self.assertFalse(st_apply['rolled_back'])
                self.assertEqual(st_apply['progress'], 100)
                self.assertEqual(home_py.read_text(encoding='utf-8'), '# v2.1.0 updated home\n')
                self.assertTrue(stale_client.exists(), 'Unmanaged local files must be preserved')
                self.assertEqual(user_plg.read_text(encoding='utf-8'), '{"qqmusic": false}\n')
                self.assertEqual(hub_db.read_bytes(), b'USER_SQLITE_DATA')
                self.assertEqual(ota.load_installed_version()['version'], 'v2.1.0')
                bks = ota.list_ota_backups()
                self.assertEqual(len(bks), 1)

                # 5) Simulate failed health check -> automatic rollback!
                tar_v3 = root / 'release-v3.0.0-bad.tar.gz'
                _make_dev_tarball(
                    tar_v3,
                    dev_override={'home/thinksmart-home.py': b'# v3 broken home\n'},
                )
                extract_v3 = root / 'extract_v3'
                extract_v3.mkdir()
                dev_dir_v3 = ctl._safe_extract_tar(tar_v3, extract_v3)
                with mock.patch.dict(os.environ, {'TS_OTA_FORCE_HEALTH_FAIL': '1', 'TS_OTA_SKIP_HEALTH': '0'}):
                    st_fail = ctl.apply_from_dev_dir(
                        dev_dir_v3,
                        {'version': 'v3.0.0', 'commit': 'bad0000', 'short': 'bad0000', 'channel': 'release', 'subject': 'Bad v3'},
                        root_prefix=str(sb_root),
                    )
                self.assertTrue(st_fail['rolled_back'])
                self.assertEqual(st_fail['state'], 'error')
                self.assertEqual(home_py.read_text(encoding='utf-8'), '# v2.1.0 updated home\n')
                self.assertEqual(ota.load_installed_version()['version'], 'v2.1.0')

                # 6) Manual rollback back to v1 using first backup snapshot
                bk1_name = bks[0]['name']
                rc_rb = ctl._run_rollback_job(bk1_name)
                self.assertEqual(rc_rb, 0)
                self.assertEqual(home_py.read_text(encoding='utf-8'), '# v1 home\n')
                self.assertTrue(stale_client.exists(), 'Rollback must also preserve unmanaged files')

    def test_release_preserves_local_changes_and_rejects_old_versions(self):
        ctl = _load_ota_ctl()
        release = {'tag_name': 'v1.0.1'}
        with mock.patch.object(ctl.ota, 'load_installed_version', return_value={'version': 'v1.0.2', 'commit': '1' * 40}), \
             mock.patch.object(ctl, '_fetch_github_json', return_value=release) as fetch:
            self.assertFalse(ctl._check_remote({})['available'])
            fetch.assert_called_once()
        local_build = {'version': '1.0.0', 'commit': '1' * 40}
        responses = [release, {'sha': '2' * 40}, {'status': 'behind'}]
        with mock.patch.object(ctl.ota, 'load_installed_version', return_value=local_build), \
             mock.patch.object(ctl, '_fetch_github_json', side_effect=responses):
            self.assertFalse(ctl._check_remote({})['available'])
        responses[-1] = {'status': 'ahead'}
        with mock.patch.object(ctl.ota, 'load_installed_version', return_value=local_build), \
             mock.patch.object(ctl, '_fetch_github_json', side_effect=responses):
            self.assertTrue(ctl._check_remote({})['available'])

    def test_partial_write_error_and_boot_recovery(self):
        ctl = _load_ota_ctl()
        for interruption in (OSError('mocked disk write failure'), KeyboardInterrupt()):
            with self.subTest(interruption=type(interruption).__name__), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                dev_dir = root / 'device'
                sb_root = root / 'sysroot'
                conf = {ota.OTA_STATE_DIR_ENV: str(root / 'state'), ota.OTA_BACKUPS_DIR_ENV: str(root / 'backups'),
                        'TS_OTA_ROOT': str(sb_root), 'TS_OTA_NO_SYSTEMD': '1'}
                first = sb_root / 'usr/local/bin/thinksmart-home.py'
                second = sb_root / 'usr/local/bin/thinksmart_http.py'
                for path in (first, second):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b'# original\n')
                    path.chmod(0o640)
                (dev_dir / 'home').mkdir(parents=True)
                (dev_dir / 'system/bin').mkdir(parents=True)
                (dev_dir / 'system/sbin').mkdir(parents=True)
                (dev_dir / 'home/thinksmart-home.py').write_bytes(b'# changed\n')
                (dev_dir / 'system/bin/thinksmart_http.py').write_bytes(b'# changed\n')
                (dev_dir / 'system/sbin/thinksmart-shell').write_bytes(b'#!/bin/bash\nset -eu\nprintf "%s\\n" OK\n')
                original_copy = ctl._atomic_copy_in
                def copy(src, dst, *args, **kw):
                    if dst == second.resolve() and src.is_relative_to(dev_dir):
                        raise interruption
                    return original_copy(src, dst, *args, **kw)
                with mock.patch.dict(os.environ, conf), mock.patch.object(ctl, '_atomic_copy_in', side_effect=copy):
                    if isinstance(interruption, KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            ctl.apply_from_dev_dir(dev_dir, {'version': 'v1.0.2'}, str(sb_root))
                        self.assertEqual(first.read_bytes(), b'# changed\n')
                        self.assertTrue(ctl._recover_pending(str(sb_root), restart=False))
                    else:
                        result = ctl.apply_from_dev_dir(dev_dir, {'version': 'v1.0.2'}, str(sb_root))
                        self.assertEqual(result['state'], 'error')
                        self.assertTrue(result['rolled_back'])
                    self.assertFalse(ctl._pending_path().exists())
                    self.assertEqual(first.read_bytes(), b'# original\n')
                    self.assertEqual(first.stat().st_mode & 0o777, 0o640)
                    self.assertEqual(second.read_bytes(), b'# original\n')

    def test_night_switch_preserves_setting_on_timer_failure(self):
        ctl = _load_ota_ctl()
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {
            ota.OTA_CONF_ENV: str(Path(td) / 'ota.json'),
            ota.OTA_STATE_DIR_ENV: str(Path(td) / 'state'),
            ota.OTA_BACKUPS_DIR_ENV: str(Path(td) / 'backups'),
            'TS_OTA_ROOT': td,
            'TS_OTA_NO_SYSTEMD': '1',
        }), mock.patch.object(ctl, '_sync_auto_timer', side_effect=RuntimeError('timer failure')):
            result = ctl.handle_request({'action': 'config', 'config': {'auto_update': True}})
            self.assertFalse(result['ok'])
            self.assertFalse(ota.load_ota_config()['auto_update'])

    def test_tar_security_and_auto_tick_idle_guard(self):
        ctl = _load_ota_ctl()
        with tempfile.TemporaryDirectory(prefix='ts_ota_sec_') as td:
            root = Path(td)
            # Traversal archive rejected
            bad_trav = root / 'bad_trav.tar.gz'
            with tarfile.open(bad_trav, 'w:gz') as tf:
                ti = tarfile.TarInfo('../evil.txt')
                ti.size = 3
                tf.addfile(ti, io.BytesIO(b'bad'))
            with self.assertRaises(RuntimeError):
                ctl._safe_extract_tar(bad_trav, root / 'out1')

            # Symlink archive rejected
            bad_sym = root / 'bad_sym.tar.gz'
            with tarfile.open(bad_sym, 'w:gz') as tf:
                ti = tarfile.TarInfo('repo/link')
                ti.type = tarfile.SYMTYPE
                ti.linkname = '/etc/shadow'
                tf.addfile(ti)
            with self.assertRaises(RuntimeError):
                ctl._safe_extract_tar(bad_sym, root / 'out2')

            env_patch = {
                ota.OTA_CONF_ENV: str(root / 'ota.json'),
                ota.OTA_STATE_DIR_ENV: str(root / 'state'),
                ota.OTA_BACKUPS_DIR_ENV: str(root / 'backups'),
                'TS_OTA_NO_SYSTEMD': '1',
                'TS_OTA_ROOT': str(root / 'sysroot'),
            }
            with mock.patch.dict(os.environ, env_patch):
                res_dis = ctl.handle_request({'action': 'auto-tick'})
                self.assertTrue(res_dis['ok'])
                self.assertTrue(res_dis['skipped'])
                self.assertEqual(res_dis['reason'], 'auto_update_disabled')

                ctl.handle_request({'action': 'config', 'config': {'auto_update': True}})
                with mock.patch.object(ctl, '_device_is_idle_for_auto', return_value=(False, '正在可视对讲通话中')):
                    res_busy = ctl.handle_request({'action': 'auto-tick'})
                self.assertTrue(res_busy['ok'])
                self.assertTrue(res_busy['skipped'])

                # Test serve-sock framing
                old_in, old_out = sys.stdin, sys.stdout
                fake_in = io.BytesIO(b'{"action":"status"}\n')
                fake_out = io.BytesIO()
                sys.stdin = type('StdinWrap', (), {'buffer': fake_in})()
                sys.stdout = type('StdoutWrap', (), {'buffer': fake_out})()
                try:
                    rc = ctl._serve_sock()
                finally:
                    sys.stdin, sys.stdout = old_in, old_out
                self.assertEqual(rc, 0)
                sock_resp = json.loads(fake_out.getvalue().decode('utf-8'))
                self.assertTrue(sock_resp['ok'])
                self.assertTrue(sock_resp['config']['auto_update'])

                # Test stale busy lock auto-recovery when systemd unit is no longer active
                ota.atomic_write_json(ota.ota_state_dir() / 'state.json', {
                    'busy': True,
                    'state': 'installing',
                    'progress': 68,
                    'message': 'stalled',
                    'logs': [],
                    'updated_at': 1,
                })
                with mock.patch.dict(os.environ, {'TS_OTA_NO_SYSTEMD': '0'}):
                    with mock.patch.object(ctl, '_is_job_unit_active', return_value=False):
                        recovered = ctl.handle_request({'action': 'status'})
                self.assertFalse(recovered['busy'])
                self.assertEqual(recovered['state'], 'error')
                self.assertIn('自动解锁', recovered['last_error'])

    def test_static_hygiene_ast_css_and_ids(self):
        py_files = [
            SYS_BIN / 'thinksmart_ota.py',
            SYS_SBIN / 'thinksmart-ota-ctl',
            Path('/opt/thinksmart/client/1.0.0-self/thinksmart_client/ota.py') if not IS_REPO else DEV_DIR / 'xiaozhi-client' / 'thinksmart_client' / 'ota.py',
            Path('/opt/thinksmart/client/1.0.0-self/thinksmart_client/web.py') if not IS_REPO else DEV_DIR / 'xiaozhi-client' / 'thinksmart_client' / 'web.py',
            Path('/usr/local/bin/thinksmart-admin.py') if not IS_REPO else DEV_DIR / 'admin' / 'thinksmart-admin.py',
        ]
        if IS_REPO and REPO_ROOT is not None:
            py_files.append(REPO_ROOT / 'tools' / 'sync_device.py')
        for p in py_files:
            ast.parse(p.read_text(encoding='utf-8'), filename=str(p))

        admin_txt = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn('id="cfgOtaCard"', admin_txt)
        self.assertIn('id="otaStatusPill"', admin_txt)
        self.assertNotIn('var(--ink)', admin_txt)
        self.assertIn("'api/ota'", admin_txt)
        self.assertIn('chk.version || chk.short', admin_txt)
        self.assertNotIn('chk.remote_version', admin_txt)
        self.assertNotIn('otaChannelSel', admin_txt)
        self.assertNotIn('开发版', admin_txt)
        self.assertNotIn('已停用第三方在线更新', admin_txt)
        self.assertNotIn('自主维护版', admin_txt)
        self.assertIn('#cfgOtaCard', admin_txt)

        v2_set_txt = (V2_DIR / 'settings.js').read_text(encoding='utf-8')
        self.assertNotIn("'ota-ch'", v2_set_txt)
        self.assertNotIn('data-c="ota-ch"', v2_set_txt)
        self.assertNotIn('开发版', v2_set_txt)
        v2_app_txt = (V2_DIR / 'app.js').read_text(encoding='utf-8')
        self.assertNotIn('已停用第三方在线更新', v2_app_txt)
        self.assertNotIn('自主维护版', v2_app_txt)
        for style_m in re.finditer(r'<style[^>]*>(.*?)</style>', admin_txt, flags=re.S):
            for px_m in re.finditer(r'(\d+\.\d+)\s*px', style_m.group(1)):
                self.fail(f'Decimal px found in admin HTML style: {px_m.group(0)}')

        css_txt = (V2_DIR / 'app.css').read_text(encoding='utf-8')
        for px_m in re.finditer(r'(\d+\.\d+)\s*px', css_txt):
            self.fail(f'Decimal px found in v2 app.css: {px_m.group(0)}')
        for fs_m in re.finditer(r'font-size\s*:\s*(\d+)px', css_txt):
            self.assertGreaterEqual(int(fs_m.group(1)), 15, f'v2 font-size < 15px: {fs_m.group(0)}')

        v2_html = (V2_DIR / 'index.html').read_text(encoding='utf-8')
        html_ids = set(re.findall(r'\bid="([^"]+)"', v2_html))
        self.assertIn('otaBox', html_ids)
        v2_ids = set(html_ids)
        js_used = set()
        for js_p in V2_DIR.glob('*.js'):
            js_txt = js_p.read_text(encoding='utf-8')
            v2_ids.update(re.findall(r'\bid="([^"]+)"', js_txt))
            js_used.update(re.findall(r"\$\('([A-Za-z0-9_-]+)'\)", js_txt))
        self.assertEqual(js_used - v2_ids, {'pending'})

        node_bin = shutil.which('node')
        if node_bin:
            for js_rel in ('settings.js', 'app.js'):
                p = V2_DIR / js_rel
                if p.is_file():
                    r = subprocess.run([node_bin, '--check', str(p)], capture_output=True, text=True)
                    self.assertEqual(r.returncode, 0, r.stderr)

    def test_protected_user_config_paths_never_overwritten_or_deleted(self):
        ctl = _load_ota_ctl()
        protected_samples = (
            '/etc/thinksmart-ota.json',
            '/etc/thinksmart-plugins.json',
            '/etc/thinksmart-admin-proxy.secret',
            '/etc/thinksmart-intercom/id_ed25519',
            '/etc/mihomo/config.yaml',
            '/etc/systemd/system/thinksmart-intercom-tunnel.service.d/local.conf',
            '/etc/systemd/system/thinksmart-admin.service.d/local.conf',
            '/etc/systemd/system/thinksmart-update-check.service.d/mihomo.conf',
            '/home/ubuntu/.config/systemd/user/xiaozhi-hub.service.d/proxy.conf',
            '/usr/local/share/thinksmart-monitor/servers.json',
            '/usr/local/share/thinksmart-monitor/traffic.json',
            '/home/ubuntu/.config/thinksmart-qqmusic/config.json',
            '/var/lib/thinksmart-home/config.json',
            '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/data/.config.yaml',
            '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/data/chat.db',
            '/etc/thinksmart-ota.json/../thinksmart-plugins.json',
        )
        for p in protected_samples:
            self.assertTrue(ota.is_protected_user_path(p), f'Should protect {p}')

        for ok_p in ('/etc/thinksmart-kiosk.conf', '/etc/thinksmart-update.conf', '/usr/local/bin/thinksmart-home.py'):
            self.assertFalse(ota.is_protected_user_path(ok_p), f'Should allow {ok_p}')

        if IS_REPO and DEV_DIR is not None:
            for item in ota.collect_device_manifest(DEV_DIR):
                self.assertFalse(
                    ota.is_protected_user_path(str(item['remote_path'])),
                    f'Repo manifest item marked protected: {item["remote_path"]}',
                )

        with tempfile.TemporaryDirectory(prefix='ts_ota_cfg_') as td:
            root = Path(td).resolve()
            sb = root / 'sysroot'
            seed_user_files = {
                'etc/thinksmart-ota.json': b'{"auto_update":true}\n',
                'etc/thinksmart-plugins.json': b'{"plugins":{"qqmusic":false}}\n',
                'etc/thinksmart-admin-proxy.secret': b'SECRET_TOKEN\n',
                'etc/systemd/system/thinksmart-admin.service.d/local.conf': b'[Service]\nEnvironment=USER_KEY=1\n',
                'home/ubuntu/.config/systemd/user/xiaozhi-hub.service.d/proxy.conf': b'[Service]\nEnvironment=HTTP_PROXY=1\n',
                'usr/local/share/thinksmart-monitor/servers.json': b'[{"name":"NAS"}]\n',
                'usr/local/share/thinksmart-monitor/traffic.json': b'{"limit_gb":100}\n',
                'home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/data/.config.yaml': b'user: keep\n',
                'home/ubuntu/.config/thinksmart-qqmusic/config.json': b'{"subsonic":{"url":"http://nas"}}\n',
            }
            for rel, raw in seed_user_files.items():
                p = sb / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(raw)

            home_live = sb / 'usr/local/bin/thinksmart-home.py'
            home_live.parent.mkdir(parents=True, exist_ok=True)
            home_live.write_bytes(b'# v1 home\n')

            dev = root / 'rel' / 'device'
            (dev / 'home').mkdir(parents=True)
            (dev / 'home/thinksmart-home.py').write_bytes(b'# v2 home\n')
            # Inject tampered config copies inside release tree
            tampered_rel = {
                'configs/etc/thinksmart-ota.json': b'{"auto_update":false}\n',
                'configs/etc/thinksmart-plugins.json': b'{}\n',
                'configs/systemd-system/thinksmart-admin.service.d/local.conf': b'WIPED\n',
                'configs/systemd-user/xiaozhi-hub.service.d/proxy.conf': b'WIPED\n',
                'monitor/web/servers.json': b'[]\n',
                'monitor/web/traffic.json': b'{}\n',
                'xiaozhi-hub/main/xiaozhi-server/data/.config.yaml': b'user: wiped\n',
            }
            for rel, raw in tampered_rel.items():
                tp = dev / rel
                tp.parent.mkdir(parents=True, exist_ok=True)
                tp.write_bytes(raw)

            env_patch = {
                ota.OTA_CONF_ENV: str(root / 'ota.json'),
                ota.OTA_STATE_DIR_ENV: str(root / 'state'),
                ota.OTA_BACKUPS_DIR_ENV: str(root / 'backups'),
                'TS_OTA_NO_SYSTEMD': '1',
                'TS_OTA_ROOT': str(sb),
                'TS_OTA_SKIP_HEALTH': '1',
            }
            with mock.patch.dict(os.environ, env_patch):
                st = ctl.apply_from_dev_dir(dev, {'version': 'v1.0.2', 'commit': 'a' * 40, 'channel': 'release'}, str(sb))
                self.assertEqual(st['state'], 'idle')
                self.assertEqual(home_live.read_bytes(), b'# v2 home\n')
                for rel, raw in seed_user_files.items():
                    self.assertEqual((sb / rel).read_bytes(), raw, f'Apply overwrote {rel}')

                self.assertEqual(ctl._run_rollback_job(''), 0)
                self.assertEqual(home_live.read_bytes(), b'# v1 home\n')
                for rel, raw in seed_user_files.items():
                    self.assertEqual((sb / rel).read_bytes(), raw, f'Rollback overwrote {rel}')

                # Even a tampered backup snapshot must be blocked by _restore_backup
                bad_bk = root / 'bad_bk'
                (bad_bk / 'files/etc').mkdir(parents=True)
                (bad_bk / 'files/etc/thinksmart-ota.json').write_bytes(b'{}')
                ota.atomic_write_json(bad_bk / 'meta.json', {
                    'installed_prev': {'version': '1.0.0'},
                    'target': {'version': 'v1.0.2'},
                    'items': [{'module': 'configs', 'remote_path': '/etc/thinksmart-ota.json', 'existed': True}],
                })
                with self.assertRaises(RuntimeError):
                    ctl._restore_backup(bad_bk, str(sb), restart=False)

    def test_emergency_manual_rollback_succeeds_when_services_down_and_nightly_stays_strict(self):
        ctl = _load_ota_ctl()
        real_exists = os.path.exists

        def no_call_flags(p):
            if str(p).startswith('/run/user/1000/'):
                return False
            return real_exists(p)

        with mock.patch.object(ctl, '_no_systemd', return_value=False), \
                mock.patch.object(ctl.os.path, 'exists', side_effect=no_call_flags), \
                mock.patch.object(ctl, '_voice_status', side_effect=ConnectionRefusedError('client crashed')):
            auto_ok, _ = ctl._device_is_idle_for_auto()
            self.assertFalse(auto_ok, 'Nightly auto-update must stay fail-closed when a service is unreachable')
            rb_ok, _ = ctl._device_can_manual_maintain(is_rollback=True)
            self.assertTrue(rb_ok, 'Emergency manual rollback must succeed even when services are crashed')
            man_ok, _ = ctl._device_can_manual_maintain(is_rollback=False)
            self.assertTrue(man_ok, 'Manual update must succeed even when services are down')

        with mock.patch.object(ctl, '_no_systemd', return_value=False), \
                mock.patch.object(ctl.os.path, 'exists', side_effect=lambda p: True if str(p) == '/run/user/1000/intercom-call-active' else False):
            rb_busy, _ = ctl._device_can_manual_maintain(is_rollback=True)
            self.assertFalse(rb_busy)
            man_busy, _ = ctl._device_can_manual_maintain(is_rollback=False)
            self.assertFalse(man_busy)

    def test_backup_prune_numeric_order_and_orphan_cleanup(self):
        ctl = _load_ota_ctl()
        with tempfile.TemporaryDirectory(prefix='ts_ota_prune_') as td:
            bdir = Path(td)
            for suffix in ('20261208-010000', '20261208-010000-1', '20261208-010000-2', '20261208-010000-10'):
                d = bdir / f'thinksmart-ota-{suffix}'
                d.mkdir()
                ota.atomic_write_json(d / 'meta.json', {'items': [], 'installed_prev': {'version': '1.0.0'}, 'target': {'version': '1.0.1'}})
            orphan = bdir / 'thinksmart-ota-20261208-010000-11'
            orphan.mkdir()

            ctl._prune_old_backups(bdir, keep=3)
            self.assertFalse(orphan.exists(), 'Orphan backup directory without meta.json must be removed')
            kept = sorted(p.name for p in bdir.iterdir() if p.is_dir())
            self.assertEqual(kept, [
                'thinksmart-ota-20261208-010000-1',
                'thinksmart-ota-20261208-010000-10',
                'thinksmart-ota-20261208-010000-2',
            ])

    def test_ui_reconnect_polling_markers(self):
        v2_set_txt = (V2_DIR / 'settings.js').read_text(encoding='utf-8')
        self.assertIn('otaPollFails', v2_set_txt)
        self.assertIn('scheduleOtaPoll(2500)', v2_set_txt)
        admin_txt = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn('_otaPollFails', admin_txt)
        self.assertIn('scheduleOtaPoll(2500)', admin_txt)


if __name__ == '__main__':
    unittest.main(verbosity=2)
