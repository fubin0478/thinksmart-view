"""Unit tests for system dependency auto-install/repair, nftables/pip parity, and Clash one-click install."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import tarfile
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

try:
    import aiohttp  # type: ignore
except ImportError:
    aiohttp = None

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
REPO_ROOT = DEV_DIR.parent
IS_REPO = (DEV_DIR / 'system' / 'bin' / 'thinksmart_deps.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
SYS_SBIN = (DEV_DIR / 'system' / 'sbin') if IS_REPO else Path('/usr/local/sbin')
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _make_tgz(files: dict[str, bytes], *, symlink_member: str | None = None, traversal_member: str | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        for rel, data in files.items():
            ti = tarfile.TarInfo(name=rel)
            ti.size = len(data)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))
        if symlink_member:
            ti_s = tarfile.TarInfo(name=symlink_member)
            ti_s.type = tarfile.SYMTYPE
            ti_s.linkname = '/etc/passwd'
            tf.addfile(ti_s)
        if traversal_member:
            ti_t = tarfile.TarInfo(name=traversal_member)
            ti_t.size = 4
            tf.addfile(ti_t, io.BytesIO(b'evil'))
    return buf.getvalue()


class MuseDepsAndInstallParityTests(unittest.TestCase):
    def test_muse_system_deps_installs_nftables_and_pip_with_proxy_fallback(self):
        ctl = _load_mod('thinksmart_muse_ctl_r71', SYS_SBIN / 'thinksmart-muse-ctl')

        # Non-root or test-state-dir skips apt modifications cleanly
        with mock.patch.object(ctl.os, 'geteuid', return_value=1000):
            ok, msg = ctl._ensure_muse_system_deps()
            self.assertTrue(ok)
            self.assertEqual(msg, 'skipped')

        # Root missing nft + pip/venv + dbus/gi/crypto -> direct update/install fails, proxy succeeds
        seen_cmds: list[list[str]] = []
        nft_present = {'on': False}
        pip_present = {'on': False}

        def fake_run(argv, **_kw):
            seen_cmds.append(list(argv))
            s = ' '.join(argv)
            if 'Acquire::http::Proxy=http://127.0.0.1:7890' in s and 'install' in argv:
                nft_present['on'] = True
                pip_present['on'] = True
                return types.SimpleNamespace(returncode=0, stdout='ok', stderr='')
            if 'install' in argv:
                return types.SimpleNamespace(returncode=1, stdout='', stderr='direct failed')
            return types.SimpleNamespace(returncode=0, stdout='', stderr='')

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('THINKSMART_MUSE_STATE_DIR', None)
            with mock.patch.object(ctl.os, 'geteuid', return_value=0), \
                    mock.patch.object(ctl, '_nft_bin', side_effect=lambda: '/usr/sbin/nft' if nft_present['on'] else None), \
                    mock.patch.object(ctl, '_dpkg_installed', return_value=False), \
                    mock.patch.object(ctl, '_find_uv_bin', return_value=''), \
                    mock.patch.object(ctl, '_find_pip_python', side_effect=lambda: ['/usr/bin/python3', '-m', 'pip'] if pip_present['on'] else []), \
                    mock.patch.object(ctl, '_find_sbin_tool', return_value='/usr/bin/apt-get'), \
                    mock.patch.object(ctl, '_run_cmd', side_effect=fake_run):
                ok, why = ctl._ensure_muse_system_deps('http://127.0.0.1:7890')
                self.assertTrue(ok, why)
                ins_cmds = [c for c in seen_cmds if 'install' in c]
                self.assertEqual(len(ins_cmds), 2)
                for req_pkg in ('nftables', 'python3-venv', 'python3-dbus', 'python3-gi', 'python3-cryptography'):
                    self.assertIn(req_pkg, ins_cmds[0])
                self.assertNotIn('python3-pip', ins_cmds[0])

        # Fail closed when nft remains missing after apt
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('THINKSMART_MUSE_STATE_DIR', None)
            with mock.patch.object(ctl.os, 'geteuid', return_value=0), \
                    mock.patch.object(ctl, '_nft_bin', return_value=None), \
                    mock.patch.object(ctl, '_dpkg_installed', return_value=False), \
                    mock.patch.object(ctl, '_find_uv_bin', return_value='/usr/bin/uv'), \
                    mock.patch.object(ctl, '_find_pip_python', return_value=[]), \
                    mock.patch.object(ctl, '_find_sbin_tool', return_value='/usr/bin/apt-get'), \
                    mock.patch.object(ctl, '_run_cmd', return_value=types.SimpleNamespace(returncode=1, stdout='', stderr='offline')):
                ok_f, why_f = ctl._ensure_muse_system_deps()
                self.assertFalse(ok_f)
                self.assertIn('nftables', why_f)

    @unittest.skipUnless(IS_REPO, 'repo-only parity check')
    def test_install_sh_ota_and_sync_device_parity(self):
        inst_src = (DEV_DIR / 'install.sh').read_text(encoding='utf-8')
        m_off = re.search(r'for pkg in ([^;]+); do', inst_src)
        self.assertIsNotNone(m_off)
        assert m_off is not None
        for p in ('nftables', 'python3-venv', 'python3-cryptography'):
            self.assertIn(p, m_off.group(1))
        self.assertNotIn('python3-pip', m_off.group(1))
        self.assertNotIn('python3-pip', inst_src)
        self.assertIn('python3-cryptography nftables', inst_src)
        self.assertIn('thinksmart_deps.py', inst_src)

        ota_mod = _load_mod('thinksmart_ota_parity_r71', SYS_BIN / 'thinksmart_ota.py')
        items = ota_mod.collect_device_manifest(DEV_DIR)
        rpaths = {it['remote_path']: it for it in items}
        self.assertIn('/usr/local/bin/thinksmart_deps.py', rpaths)
        self.assertEqual(rpaths['/usr/local/bin/thinksmart_deps.py']['mode'], 0o644)

        sync_src = (REPO_ROOT / 'tools' / 'sync_device.py').read_text(encoding='utf-8')
        self.assertIn('"thinksmart_deps.py"', sync_src)

    def test_dpkg_hold_status_recognized_as_installed(self):
        deps = _load_mod('thinksmart_deps_hold_r71', SYS_BIN / 'thinksmart_deps.py')
        ctl = _load_mod('thinksmart_muse_ctl_hold_r71', SYS_SBIN / 'thinksmart-muse-ctl')

        fake_out = (
            'weston\thold ok installed\n'
            'nftables\tinstall ok installed\n'
            'exfatprogs\tunknown ok not-installed\n'
            'python3-pip\tdeinstall ok config-files\n'
        )
        with mock.patch.object(deps, '_find_tool', return_value='/usr/bin/dpkg-query'), \
                mock.patch.object(deps, '_run_cmd', return_value=(0, fake_out, '')):
            res = deps._default_dpkg_statuses(('weston', 'nftables', 'exfatprogs', 'python3-pip'))
        self.assertEqual(res, {'weston': True, 'nftables': True, 'exfatprogs': False, 'python3-pip': False})

        with mock.patch.object(ctl.shutil, 'which', return_value='/usr/bin/dpkg-query'), \
                mock.patch.object(ctl, '_run_cmd', side_effect=[
            types.SimpleNamespace(returncode=0, stdout='hold ok installed\n', stderr=''),
            types.SimpleNamespace(returncode=0, stdout='install ok installed\n', stderr=''),
            types.SimpleNamespace(returncode=0, stdout='deinstall ok config-files\n', stderr=''),
            types.SimpleNamespace(returncode=1, stdout='', stderr='no pkg'),
        ]):
            self.assertTrue(ctl._dpkg_installed('weston'))
            self.assertTrue(ctl._dpkg_installed('nftables'))
            self.assertFalse(ctl._dpkg_installed('exfatprogs'))
            self.assertFalse(ctl._dpkg_installed('missing'))

    def test_install_venv_atomic_rewrites_staging_shebangs(self):
        ctl = _load_mod('thinksmart_muse_ctl_shebang_r71', SYS_SBIN / 'thinksmart-muse-ctl')
        with tempfile.TemporaryDirectory() as td:
            venv_dir = Path(td) / 'opt' / 'musegadget' / 'venv'
            staging_dir = venv_dir.parent / '.venv.installing'

            def fake_run(cmd, **_kw):
                cmd_s = ' '.join(str(x) for x in cmd)
                if 'venv' in cmd and str(staging_dir) in cmd_s:
                    bdir = staging_dir / 'bin'
                    bdir.mkdir(parents=True, exist_ok=True)
                    py = bdir / 'python'
                    py.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
                    os.chmod(py, 0o755)
                    cli = bdir / 'musegadget'
                    cli.write_text(f'#!{staging_dir}/bin/python\nprint("hi")\n', encoding='utf-8')
                    os.chmod(cli, 0o755)
                    act = bdir / 'activate'
                    act.write_text(f"VIRTUAL_ENV='{staging_dir}'\n", encoding='utf-8')
                    os.chmod(act, 0o644)
                return types.SimpleNamespace(returncode=0, stdout='', stderr='')

            with mock.patch.object(ctl, '_find_uv_bin', return_value='/usr/bin/uv'), \
                    mock.patch.object(ctl, '_sdk_spec', return_value='musegadget'), \
                    mock.patch.object(ctl, '_ctl_run_dir', return_value=Path(td) / 'run'), \
                    mock.patch.object(ctl.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=1 << 30)), \
                    mock.patch.object(ctl, '_run_cmd', side_effect=fake_run):      # its own lock, not the one in /run
                ok, msg = ctl._install_venv_atomic(venv_dir, '')
            self.assertTrue(ok, msg)
            cli_txt = (venv_dir / 'bin' / 'musegadget').read_text(encoding='utf-8')
            self.assertTrue(cli_txt.startswith(f'#!{venv_dir}/bin/python\n'))
            self.assertNotIn('.venv.installing', cli_txt)
            act_txt = (venv_dir / 'bin' / 'activate').read_text(encoding='utf-8')
            self.assertIn(f"VIRTUAL_ENV='{venv_dir}'", act_txt)
            self.assertNotIn('.venv.installing', act_txt)


class SystemDepsCheckAndRepairTests(unittest.TestCase):
    def test_security_validators_reject_unsafe_proxies_and_hosts(self):
        deps = _load_mod('thinksmart_deps_sec_r71', SYS_BIN / 'thinksmart_deps.py')
        self.assertEqual(deps.validate_proxy_url(''), ('', None))
        self.assertEqual(deps.validate_proxy_url('http://127.0.0.1:7890/'), ('http://127.0.0.1:7890', None))
        for bad in ('socks5://127.0.0.1:1080', 'file:///etc/passwd', 'http://u:p@127.0.0.1:7890', 'http://127.0.0.1:7890 bad'):
            px, err = deps.validate_proxy_url(bad)
            self.assertEqual(px, '')
            self.assertTrue(err)

        self.assertTrue(deps.is_trusted_download_url('https://github.com/MetaCubeX/metacubexd/releases/latest/download/compressed-dist.tgz'))
        self.assertTrue(deps.is_trusted_download_url('https://raw.githubusercontent.com/fubin0478/thinksmart-view/main/device/prebuilt/arm64/SHA256SUMS'))
        for bad_u in (
            'http://github.com/MetaCubeX/mihomo',
            'https://evil.example.com/payload.deb',
            'https://user:pass@github.com/x',
            'https://github.com:8443/x',
        ):
            self.assertFalse(deps.is_trusted_download_url(bad_u))

    def test_oneshot_activating_job_does_not_false_unlock_stale_state(self):
        deps = _load_mod('thinksmart_deps_oneshot_r71', SYS_BIN / 'thinksmart_deps.py')
        with mock.patch.object(deps, '_find_tool', return_value='/usr/bin/systemctl'):
            for st_val in ('active', 'activating', 'deactivating', 'reloading'):
                with mock.patch.object(deps, '_run_cmd', return_value=(0, st_val, '')):
                    self.assertTrue(deps._default_job_unit_active('thinksmart-deps-job.service'))
            for st_val in ('inactive', 'failed', ''):
                with mock.patch.object(deps, '_run_cmd', return_value=(0, st_val, '')):
                    self.assertFalse(deps._default_job_unit_active('thinksmart-deps-job.service'))

        with tempfile.TemporaryDirectory() as td:
            root_p = Path(td) / 'root'
            st_p = Path(td) / 'state'
            root_p.mkdir()
            st_p.mkdir()
            st_file = st_p / 'deps-repair-state.json'
            deps.write_task_state(st_file, active=True, state='running', step='apt', progress=20, message='installing')
            raw = json.loads(st_file.read_text(encoding='utf-8'))
            raw['updated_at'] = int(raw['updated_at']) - 45
            st_file.write_text(json.dumps(raw), encoding='utf-8')

            snap_running = deps.collect_deps_check(
                state_dir=st_p,
                root_prefix=str(root_p),
                dpkg_query_fn=lambda pkgs: {p: True for p in pkgs},
                unit_active_fn=lambda _u: False,
                job_active_fn=lambda u: u == 'thinksmart-deps-job.service',
                machine='aarch64',
                ubuntu_groups_fn=lambda: (set(), set()),
            )
            self.assertTrue(snap_running['repair']['active'])
            self.assertEqual(snap_running['repair']['state'], 'running')

            snap_dead = deps.collect_deps_check(
                state_dir=st_p,
                root_prefix=str(root_p),
                dpkg_query_fn=lambda pkgs: {p: True for p in pkgs},
                unit_active_fn=lambda _u: False,
                job_active_fn=lambda _u: False,
                machine='aarch64',
                ubuntu_groups_fn=lambda: (set(), set()),
            )
            self.assertFalse(snap_dead['repair']['active'])
            self.assertEqual(snap_dead['repair']['state'], 'failed')

    def test_collect_deps_check_and_run_deps_repair_with_sha256_verification(self):
        deps = _load_mod('thinksmart_deps_rep_r71', SYS_BIN / 'thinksmart_deps.py')
        with tempfile.TemporaryDirectory() as td:
            root_p = Path(td) / 'root'
            st_p = Path(td) / 'state'
            root_p.mkdir()
            st_p.mkdir()

            # Pre-create 1 of 4 ARM64 binaries and addons venv with false flag
            (root_p / 'opt' / 'thinksmart-addons' / 'venv' / 'bin').mkdir(parents=True)
            vpy = root_p / 'opt' / 'thinksmart-addons' / 'venv' / 'bin' / 'python'
            vpy.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            os.chmod(vpy, 0o755)
            (root_p / 'opt' / 'thinksmart-addons' / 'venv' / 'pyvenv.cfg').write_text('include-system-site-packages = false\n', encoding='utf-8')

            (root_p / 'home' / 'ubuntu' / 'xiaozhi-hub-server' / 'main' / 'xiaozhi-server').mkdir(parents=True)
            (root_p / 'home' / 'ubuntu' / 'xiaozhi-hub-server' / 'main' / 'xiaozhi-server' / 'requirements.txt').write_text('aiohttp\n', encoding='utf-8')
            (root_p / 'usr' / 'local' / 'bin').mkdir(parents=True)
            (root_p / 'usr' / 'local' / 'bin' / 's5kc505a_cam_helper').write_bytes(b'ok')

            installed_pkgs = {p for p, _ in deps.REQUIRED_APT_SPECS if p not in ('nftables', 'python3-venv')}

            def fake_dpkg(pkgs):
                return {p: (p in installed_pkgs) for p in pkgs}

            def fake_groups():
                return {'audio', 'video', 'i2c'}, {'audio', 'video'}

            snap = deps.collect_deps_check(
                state_dir=st_p,
                root_prefix=str(root_p),
                dpkg_query_fn=fake_dpkg,
                unit_active_fn=lambda _u: True,
                machine='aarch64',
                ubuntu_groups_fn=fake_groups,
            )
            self.assertEqual(snap['missing_apt'], ['nftables', 'python3-venv'])
            self.assertFalse(snap['summary']['healthy'])
            self.assertGreater(snap['summary']['repairable_count'], 4)

            blobs = {
                'uxplay': b'\x7fELF-uxplay-bin',
                'libuxplay_autorotate.so': b'\x7fELF-autorotate-so',
                'libspa-codec-bluez5-aac.so': b'\x7fELF-aac-so',
            }
            sums_txt = '\n'.join(f'{hashlib.sha256(b).hexdigest()}  {k}' for k, b in blobs.items()) + '\n'

            def fake_dl(url, **_kw):
                name = url.rsplit('/', 1)[-1]
                if name == 'SHA256SUMS':
                    return sums_txt.encode('utf-8')
                return blobs[name]

            def fake_run(cmd, **_kw):
                s = ' '.join(cmd)
                if 'apt-get' in s and 'install' in cmd:
                    if 'Acquire::http::Proxy=http://127.0.0.1:7890' not in s:
                        return 1, '', 'direct timeout'
                    installed_pkgs.update({'nftables', 'python3-venv'})
                elif '-m' in cmd and 'venv' in cmd:
                    vp = Path(cmd[-1]) / 'bin'
                    vp.mkdir(parents=True, exist_ok=True)
                    for tool in ('python', 'pip'):
                        tp = vp / tool
                        tp.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
                        os.chmod(tp, 0o755)
                return 0, '', ''

            with mock.patch.object(deps, '_find_tool', side_effect=lambda n: f'/usr/bin/{n}'):
                rc = deps.run_deps_repair(
                    proxy_url='http://127.0.0.1:7890',
                    state_dir=st_p,
                    root_prefix=str(root_p),
                    dpkg_query_fn=fake_dpkg,
                    unit_active_fn=lambda _u: True,
                    run_cmd_fn=fake_run,
                    download_fn=fake_dl,
                    machine='aarch64',
                    ubuntu_groups_fn=fake_groups,
                    euid=0,
                )
            self.assertEqual(rc, 0, deps.read_task_state(st_p / 'deps-repair-state.json'))
            self.assertIn('include-system-site-packages = true', (root_p / 'opt' / 'thinksmart-addons' / 'venv' / 'pyvenv.cfg').read_text(encoding='utf-8'))
            self.assertTrue((root_p / 'etc' / 'modules-load.d' / 'thinksmart-i2c.conf').is_file())
            self.assertTrue((root_p / 'usr' / 'local' / 'bin' / 'uxplay').is_file())
            self.assertTrue((root_p / 'usr' / 'local' / 'lib' / 'libuxplay_autorotate.so').is_file())
            self.assertTrue((root_p / 'home' / 'ubuntu' / 'xiaozhi-hub-server' / 'main' / 'xiaozhi-server' / '.venv' / 'bin' / 'python').is_file())

            snap_after = deps.collect_deps_check(
                state_dir=st_p,
                root_prefix=str(root_p),
                dpkg_query_fn=fake_dpkg,
                unit_active_fn=lambda _u: True,
                machine='aarch64',
                ubuntu_groups_fn=lambda: ({'audio', 'video', 'i2c'}, {'audio', 'video', 'i2c'}),
            )
            self.assertEqual(snap_after['missing_apt'], [])
            self.assertTrue(snap_after['summary']['healthy'])

            # SHA256 mismatch must refuse writing tampered binary
            aac_p = root_p / 'usr' / 'lib' / 'aarch64-linux-gnu' / 'spa-0.2' / 'bluez5' / 'libspa-codec-bluez5-aac.so'
            aac_p.unlink()
            bad_rc = deps.run_deps_repair(
                state_dir=st_p,
                root_prefix=str(root_p),
                dpkg_query_fn=fake_dpkg,
                unit_active_fn=lambda _u: True,
                run_cmd_fn=fake_run,
                download_fn=lambda url, **_kw: sums_txt.encode('utf-8') if url.endswith('SHA256SUMS') else b'TAMPERED',
                machine='aarch64',
                ubuntu_groups_fn=lambda: ({'audio', 'video', 'i2c'}, {'audio', 'video', 'i2c'}),
                euid=0,
            )
            self.assertEqual(bad_rc, 1)
            self.assertFalse(aac_p.exists())
            st_fail = deps.read_task_state(st_p / 'deps-repair-state.json')
            self.assertIn('SHA256', st_fail['error'])

    def test_wake_asr_verify_model_download_sha256_and_cleanup(self):
        import io
        import tarfile

        deps = _load_mod('thinksmart_deps_wa_r71', SYS_BIN / 'thinksmart_deps.py')
        fake_model = b'ONNX-PARAFORMER-INT8-FAKE-BYTES' * 16
        fake_tokens = b'<blank> 0\n<unk> 1\n'
        sha_m = hashlib.sha256(fake_model).hexdigest()
        sha_t = hashlib.sha256(fake_tokens).hexdigest()

        def _make_bz2(model_b: bytes, tokens_b: bytes) -> bytes:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode='w:bz2') as tf:
                for name, data in (
                    ('sherpa-onnx-paraformer-zh-small-2024-03-09/model.int8.onnx', model_b),
                    ('sherpa-onnx-paraformer-zh-small-2024-03-09/tokens.txt', tokens_b),
                ):
                    ti = tarfile.TarInfo(name=name)
                    ti.size = len(data)
                    tf.addfile(ti, io.BytesIO(data))
            return buf.getvalue()

        good_tar = _make_bz2(fake_model, fake_tokens)
        bad_tar = _make_bz2(b'TAMPERED-MODEL', fake_tokens)

        with tempfile.TemporaryDirectory() as td:
            root_p = Path(td) / 'root'
            code_p = root_p / 'opt' / 'thinksmart' / 'client' / '1.0.0-self' / 'thinksmart_client' / 'wake_asr.py'
            code_p.parent.mkdir(parents=True)
            code_p.write_text('# stub\n', encoding='utf-8')
            dst_dir = root_p / 'opt' / 'thinksmart' / 'client' / '1.0.0-self' / 'models' / 'asr-verify'

            # 1. Tampered SHA256 must be rejected cleanly with nothing written
            ok_bad, inst_bad, msg_bad = deps.ensure_wake_asr_verify_model(
                proxy_routes=[''],
                root_prefix=str(root_p),
                download_fn=lambda _u, **_kw: bad_tar,
                euid=0,
                restart_client=False,
                min_free_bytes=1024,
                expected_model_sha256=sha_m,
                expected_tokens_sha256=sha_t,
            )
            self.assertFalse(ok_bad)
            self.assertFalse(inst_bad)
            self.assertIn('SHA256', msg_bad)
            self.assertFalse((dst_dir / 'model.int8.onnx').exists())

            # 2. Valid SHA256 installs model, tokens, README and leaves zero temp archives
            ok_good, inst_good, _msg_good = deps.ensure_wake_asr_verify_model(
                proxy_routes=[''],
                root_prefix=str(root_p),
                download_fn=lambda _u, **_kw: good_tar,
                euid=0,
                restart_client=False,
                min_free_bytes=1024,
                expected_model_sha256=sha_m,
                expected_tokens_sha256=sha_t,
            )
            self.assertTrue(ok_good)
            self.assertTrue(inst_good)
            self.assertEqual((dst_dir / 'model.int8.onnx').read_bytes(), fake_model)
            self.assertEqual((dst_dir / 'tokens.txt').read_bytes(), fake_tokens)
            self.assertTrue((dst_dir / 'README.md').is_file())
            self.assertEqual(list(dst_dir.parent.glob('.ts-wake-asr-*')), [])

            # 3. Second call is idempotent (already present)
            ok_again, inst_again, _ = deps.ensure_wake_asr_verify_model(
                proxy_routes=[''],
                root_prefix=str(root_p),
                download_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('should not download again')),
                euid=0,
                restart_client=False,
                min_free_bytes=1024,
                expected_model_sha256=sha_m,
                expected_tokens_sha256=sha_t,
            )
            self.assertTrue(ok_again)
            self.assertFalse(inst_again)

            # 4. Low disk space skips gracefully
            (dst_dir / 'model.int8.onnx').unlink()
            ok_low, inst_low, msg_low = deps.ensure_wake_asr_verify_model(
                proxy_routes=[''],
                root_prefix=str(root_p),
                download_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('should not download on low disk')),
                euid=0,
                restart_client=False,
                min_free_bytes=10**18,
                expected_model_sha256=sha_m,
                expected_tokens_sha256=sha_t,
            )
            self.assertFalse(ok_low)
            self.assertFalse(inst_low)
            self.assertIn('可用磁盘空间不足', msg_low)


class ClashInstallAndTarSafetyTests(unittest.TestCase):
    def test_clash_install_deb_gz_inode_preservation_and_config_protection(self):
        deps = _load_mod('thinksmart_deps_clash_r71', SYS_BIN / 'thinksmart_deps.py')
        with tempfile.TemporaryDirectory() as td:
            root_p = Path(td) / 'root'
            st_p = Path(td) / 'state'
            root_p.mkdir()
            st_p.mkdir()
            etc_m = root_p / 'etc' / 'mihomo'
            ui_dir = etc_m / 'ui'
            ui_dir.mkdir(parents=True)
            (ui_dir / 'old.js').write_text('stale', encoding='utf-8')
            orig_ui_ino = ui_dir.stat().st_ino

            # Pre-seed user config with real proxies -> must NOT be overwritten
            user_cfg = 'mixed-port: 7890\nexternal-controller: 127.0.0.1:9090\nproxies:\n  - name: MyNode\n'
            (etc_m / 'config.yaml').write_text(user_cfg, encoding='utf-8')

            release_meta = {
                'assets': [
                    {'name': 'mihomo-linux-arm64-v1.19.33.deb', 'browser_download_url': 'https://github.com/MetaCubeX/mihomo/releases/download/v1.19.33/mihomo-linux-arm64-v1.19.33.deb'},
                    {'name': 'mihomo-linux-arm64-compatible-v1.19.33.deb', 'browser_download_url': 'https://github.com/MetaCubeX/mihomo/releases/download/v1.19.33/mihomo-linux-arm64-compatible-v1.19.33.deb'},
                ]
            }
            ui_tgz = _make_tgz({'./index.html': b'<html>new-ui</html>', './_nuxt/app.js': b'console.log(1);'})

            def fake_dl(url, *, dest_file=None, **_kw):
                if url == deps.MIHOMO_RELEASES_API:
                    return json.dumps(release_meta).encode('utf-8')
                if url.endswith('.deb'):
                    assert dest_file is not None
                    dest_file.write_bytes(b'!<arch>\ndeb-stub')
                    return b''
                if 'metacubexd' in url:
                    return ui_tgz
                if 'country.mmdb' in url:
                    return b'MMDB-DATA'
                if 'geosite.dat' in url:
                    return b'GEOSITE-DATA'
                raise AssertionError(f'Unexpected URL {url}')

            dp_cmds: list[list[str]] = []

            def fake_run(cmd, **_kw):
                dp_cmds.append(list(cmd))
                if '-i' in cmd:
                    (root_p / 'usr' / 'bin').mkdir(parents=True, exist_ok=True)
                    bp = root_p / 'usr' / 'bin' / 'mihomo'
                    bp.write_bytes(b'\x7fELFmihomo')
                    os.chmod(bp, 0o755)
                return 0, '', ''

            with mock.patch.object(deps, '_find_tool', side_effect=lambda n: f'/usr/bin/{n}'):
                rc = deps.run_clash_install(
                    proxy_url='http://127.0.0.1:7890',
                    state_dir=st_p,
                    root_prefix=str(root_p),
                    download_fn=fake_dl,
                    run_cmd_fn=fake_run,
                    unit_active_fn=lambda _u: True,
                    plugin_enabled_fn=lambda: True,
                )
            self.assertEqual(rc, 0, deps.read_task_state(st_p / 'clash-install-state.json'))
            self.assertEqual(ui_dir.stat().st_ino, orig_ui_ino)
            self.assertFalse((ui_dir / 'old.js').exists())
            self.assertTrue((ui_dir / 'index.html').is_file())
            self.assertTrue((etc_m / 'country.mmdb').is_file())
            self.assertTrue((etc_m / 'geosite.dat').is_file())
            self.assertEqual((etc_m / 'config.yaml').read_text(encoding='utf-8'), user_cfg)
            self.assertTrue((root_p / 'etc' / 'systemd' / 'system' / 'mihomo.service').is_file())
            self.assertTrue(any('mihomo-linux-arm64-v1.19.33.deb' in ' '.join(c) for c in dp_cmds))
            deb_cmd = next(c for c in dp_cmds if '-i' in c)
            self.assertIn('--force-confdef', deb_cmd)
            self.assertIn('--force-confold', deb_cmd)

            snap = deps.collect_clash_status(
                state_dir=st_p,
                root_prefix=str(root_p),
                unit_active_fn=lambda _u: True,
                unit_enabled_fn=lambda _u: True,
                plugin_enabled_fn=lambda: True,
            )
            self.assertTrue(snap['installed'])
            self.assertTrue(snap['ui_ok'])
            self.assertTrue(snap['mmdb_ok'])
            self.assertTrue(snap['geosite_ok'])
            self.assertTrue(snap['config_has_controller'])
            self.assertTrue(snap['config_has_proxies'])
            self.assertNotIn('MyNode', json.dumps(snap))

            # Fallback .gz install when deb absent, plus placeholder config gets upgraded to controller template
            (etc_m / 'config.yaml').write_text('mixed-port: 7890\nmode: rule\n', encoding='utf-8')
            gz_meta = {'assets': [{'name': 'mihomo-linux-arm64-v1.19.34.gz', 'browser_download_url': 'https://github.com/MetaCubeX/mihomo/releases/download/v1.19.34/mihomo-linux-arm64-v1.19.34.gz'}]}
            gz_bytes = gzip.compress(b'\x7fELF-new-mihomo')
            rc_gz = deps.run_clash_install(
                state_dir=st_p,
                root_prefix=str(root_p),
                download_fn=lambda url, *, dest_file=None, **_kw: (
                    json.dumps(gz_meta).encode('utf-8') if url == deps.MIHOMO_RELEASES_API
                    else (dest_file.write_bytes(gz_bytes) or b'') if url.endswith('.gz')
                    else ui_tgz if 'metacubexd' in url
                    else b'DAT'
                ),
                run_cmd_fn=fake_run,
                unit_active_fn=lambda _u: False,
                plugin_enabled_fn=lambda: False,
            )
            self.assertEqual(rc_gz, 0)
            self.assertEqual((root_p / 'usr' / 'bin' / 'mihomo').read_bytes(), b'\x7fELF-new-mihomo')
            self.assertIn('external-controller: 127.0.0.1:9090', (etc_m / 'config.yaml').read_text(encoding='utf-8'))

            # Unsafe MetaCubeXD tarballs rejected
            bad_sym = _make_tgz({'index.html': b'ok'}, symlink_member='evil_link')
            with self.assertRaises(RuntimeError):
                deps._safe_extract_ui_tar(bad_sym, ui_dir)
            bad_trav = _make_tgz({'index.html': b'ok'}, traversal_member='../escape.txt')
            with self.assertRaises(RuntimeError):
                deps._safe_extract_ui_tar(bad_trav, ui_dir)


class OtaSocketAndAdminRoutesTests(unittest.TestCase):
    def test_ota_payload_validation_and_ctl_dispatch(self):
        ota = _load_mod('thinksmart_ota_r71', SYS_BIN / 'thinksmart_ota.py')
        ctl = _load_mod('thinksmart_ota_ctl_r71', SYS_SBIN / 'thinksmart-ota-ctl')

        for act in ('deps-check', 'clash-status'):
            p, err = ota.validate_ota_payload({'action': act})
            self.assertIsNone(err)
            self.assertEqual(p, {'action': act})

        p_rep, err_rep = ota.validate_ota_payload({'action': 'deps-repair', 'proxy_url': 'http://127.0.0.1:7890/'})
        self.assertIsNone(err_rep)
        self.assertEqual(p_rep, {'action': 'deps-repair', 'proxy_url': 'http://127.0.0.1:7890'})

        p_bad, err_bad = ota.validate_ota_payload({'action': 'clash-install', 'proxy_url': 'socks5://127.0.0.1:1080'})
        self.assertIsNone(p_bad)
        self.assertTrue(err_bad)

        with tempfile.TemporaryDirectory() as td:
            st_d = Path(td) / 'ota-state'
            st_d.mkdir()
            root_d = Path(td) / 'root'
            root_d.mkdir()
            with mock.patch.dict(os.environ, {'THINKSMART_OTA_STATE_DIR': str(st_d), 'THINKSMART_OTA_ROOT': str(root_d)}, clear=False):
                # OTA busy blocks starting aux jobs
                with mock.patch.object(ctl.ota, 'load_ota_state', return_value={'busy': True, 'updated_at': int(time.time())}), \
                        mock.patch.object(ctl, '_is_job_unit_active', return_value=True), \
                        mock.patch.object(ctl, '_run_cmd', side_effect=AssertionError('must not launch systemd-run when OTA busy')), \
                        mock.patch.object(ctl, '_no_systemd', return_value=False):
                    r_busy = ctl.handle_request({'action': 'clash-install', 'force': False})
                    self.assertFalse(r_busy['ok'])
                    self.assertIn('OTA', r_busy['error'])

                # Direct handle_request status queries
                with mock.patch.object(ctl.deps, 'collect_deps_check', return_value={'ok': True, 'summary': {'healthy': True}}):
                    self.assertTrue(ctl.handle_request({'action': 'deps-check'})['summary']['healthy'])
                with mock.patch.object(ctl.deps, 'collect_clash_status', return_value={'ok': True, 'installed': False}):
                    self.assertFalse(ctl.handle_request({'action': 'clash-status'})['installed'])

                # Detached systemd-run launch for deps-repair
                spawned: list[list[str]] = []

                def fake_run(cmd, **_kw):
                    spawned.append(list(cmd))
                    return 0, '', ''

                with mock.patch.object(ctl.ota, 'load_ota_state', return_value={'busy': False}), \
                        mock.patch.object(ctl, '_no_systemd', return_value=False), \
                        mock.patch.object(ctl, '_is_job_unit_active', return_value=False), \
                        mock.patch.object(ctl, '_is_unit_active', return_value=False), \
                        mock.patch.object(ctl, '_run_cmd', side_effect=fake_run):
                    r_go = ctl.handle_request({'action': 'deps-repair', 'proxy_url': 'http://127.0.0.1:7890'})
                    self.assertTrue(r_go['ok'])
                    self.assertTrue(r_go['started'])
                    self.assertTrue(any('systemd-run' in c and 'run-deps-repair' in c for c in spawned))

    def test_admin_ui_static_contracts_and_readme_links(self):
        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        for marker in (
            'id="cfgDepsCard"',
            'id="icModDeps"',
            'id="btnDepsRepair"',
            'id="btnDepsCheck"',
            'id="depsRepairBar"',
            'id="clashInstallCard"',
            'id="btnClashInstall"',
            'id="btnClashReinstall"',
            'id="clashUpdHint"',
            'id="clashInstallBar"',
            'id="clashInstallProxyInp"',
            'id="museSdkInstallCard"',
            'id="btnMuseInstallSdk"',
            'id="btnMuseReinstallSdk"',
            'id="museUpdHint"',
            'id="museInstallBar"',
            'id="clashGoInstallCard"',
            'id="btnClashGoInstallCenter"',
            'id="museGoInstallCard"',
            'id="btnMuseGoInstallCenter"',
            '更新 / 重装</button>',
            'api/deps/status',
            'api/deps/repair',
            'api/clash-setup/status',
            'api/clash-setup/install',
            'api/components/check',
            'api/muse/install',
        ):
            self.assertIn(marker, adm_html)

        # Verify all 3 installers & their 3 install buttons live inside 「系统更新」
        sys_start = adm_html.index('id="cfgPage-update"')
        sys_end = adm_html.index('id="cfgPage-maintain"', sys_start)
        sys_sec = adm_html[sys_start:sys_end]
        for sys_marker in (
            'id="cfgDepsCard"',
            'id="icModDeps"',
            'id="btnDepsRepair"',
            'id="clashInstallCard"',
            'id="btnClashInstall"',
            'id="museSdkInstallCard"',
            'id="btnMuseInstallSdk"',
            'id="clashInstallProxyInp"',
        ):
            self.assertIn(sys_marker, sys_sec, f'Expected {sys_marker} inside #cfgPage-update')

        # Verify original Clash & Muse tabs use lightweight jump cards instead of duplicate full install cards
        clash_pane_start = adm_html.index('id="cfgPage-clash"')
        clash_pane = adm_html[clash_pane_start:clash_pane_start + 3000]
        self.assertIn('id="clashGoInstallCard"', clash_pane)
        self.assertNotIn('id="clashInstallCard"', clash_pane)
        muse_conn_start = adm_html.index('id="museSec-overview"')
        muse_conn_end = adm_html.index('id="museSec-inbox"', muse_conn_start)
        muse_conn_top = adm_html[muse_conn_start:muse_conn_end]
        self.assertIn('id="museGoInstallCard"', muse_conn_top)
        self.assertNotIn('id="museSdkInstallCard"', muse_conn_top)

        # 装组件时用的代理地址只在这次安装里用，不算设置，填了不该冒出保存条
        self.assertNotIn('data-save', adm_html[adm_html.index('id="cfgPage-update"'):][:60])
        self.assertNotIn('var(--ink)', adm_html)
        self.assertIsNone(re.search(r'\d+\.\d+px', adm_html))

        if IS_REPO:
            readme = (REPO_ROOT / 'README.md').read_text(encoding='utf-8')
            readme_en = (REPO_ROOT / 'README_EN.md').read_text(encoding='utf-8')
            self.assertIn('Clash', readme)
            self.assertIn('「设置 → 系统更新」看「组件」：系统依赖缺了点「补齐」', readme)
            self.assertIn('Clash', readme_en)

    @unittest.skipIf(aiohttp is None, 'aiohttp required')
    def test_admin_http_handlers_deps_and_clash_setup(self):
        adm_mod = _load_mod('thinksmart_admin_r71', ADMIN_PY)
        calls: list[dict] = []

        async def fake_ota_ctl(payload, timeout=20.0):
            del timeout
            calls.append(dict(payload))
            if payload['action'] == 'clash-status':
                return {'ok': True, 'installed': False, 'ui_ok': False, 'installing': {'state': 'done'}}
            return {'ok': True, 'action': payload['action']}

        fake_adm = adm_mod.Admin.__new__(adm_mod.Admin)
        fake_adm._clash_ui_cache = {'stale': True}

        async def _run():
            with mock.patch.object(adm_mod._ts_ota, 'call_ota_ctl_async', side_effect=fake_ota_ctl):
                r1 = await adm_mod.Admin.get_deps_status(fake_adm, types.SimpleNamespace())
                self.assertEqual(r1.status, 200)
                with mock.patch.object(adm_mod, 'json_body', new=mock.AsyncMock(return_value={'proxy_url': 'http://127.0.0.1:7890'})):
                    r2 = await adm_mod.Admin.post_deps_repair(fake_adm, types.SimpleNamespace())
                    self.assertEqual(r2.status, 200)
                r3 = await adm_mod.Admin.get_clash_setup_status(fake_adm, types.SimpleNamespace())
                self.assertEqual(r3.status, 200)
                with mock.patch.object(adm_mod, 'json_body', new=mock.AsyncMock(return_value={'force': True, 'proxy_url': 'http://127.0.0.1:7890'})):
                    r4 = await adm_mod.Admin.post_clash_setup_install(fake_adm, types.SimpleNamespace())
                    self.assertEqual(r4.status, 200)
                    self.assertEqual(fake_adm._clash_ui_cache, {})
                with mock.patch.object(adm_mod, 'json_body', new=mock.AsyncMock(return_value={'proxy_url': 'http://127.0.0.1:7890'})):
                    r5 = await adm_mod.Admin.post_components_check(fake_adm, types.SimpleNamespace())
                    self.assertEqual(r5.status, 200)
            self.assertEqual(
                [c['action'] for c in calls],
                ['deps-check', 'deps-repair', 'clash-status', 'clash-install', 'components-check'],
            )

        asyncio.run(_run())

    def test_components_update_check_and_blank_clock_tick_hardening(self):
        deps = _load_mod('thinksmart_deps_upd_r71', SYS_BIN / 'thinksmart_deps.py')
        ota = _load_mod('thinksmart_ota_upd_r71', SYS_BIN / 'thinksmart_ota.py')

        p_ok, err_ok = ota.validate_ota_payload({'action': 'components-check', 'proxy_url': 'http://127.0.0.1:7890/'})
        self.assertIsNone(err_ok)
        self.assertEqual(p_ok, {'action': 'components-check', 'proxy_url': 'http://127.0.0.1:7890'})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'root'
            st_d = Path(td) / 'state'
            st_d.mkdir()
            # Fake installed Clash (v1.19.35) + Muse SDK (0.1.0, old commit)
            bin_p = root / 'usr' / 'bin' / 'mihomo'
            bin_p.parent.mkdir(parents=True)
            bin_p.write_text('#!/bin/sh\n', encoding='utf-8')
            bin_p.chmod(0o755)
            unit_p = root / 'etc' / 'systemd' / 'system' / 'mihomo.service'
            unit_p.parent.mkdir(parents=True)
            unit_p.write_text('[Unit]\n', encoding='utf-8')
            ui_p = root / 'etc' / 'mihomo' / 'ui' / 'index.html'
            ui_p.parent.mkdir(parents=True)
            ui_p.write_text('<html></html>', encoding='utf-8')

            muse_py = root / 'opt' / 'musegadget' / 'venv' / 'bin' / 'python'
            muse_py.parent.mkdir(parents=True)
            muse_py.write_text('#!/bin/sh\n', encoding='utf-8')
            muse_py.chmod(0o755)
            di = root / 'opt' / 'musegadget' / 'venv' / 'lib' / 'python3.12' / 'site-packages' / 'musegadget-0.1.0.dist-info'
            di.mkdir(parents=True)
            (di / 'METADATA').write_text('Metadata-Version: 2.4\nName: musegadget\nVersion: 0.1.0\n', encoding='utf-8')
            (di / 'direct_url.json').write_text(
                json.dumps({'vcs_info': {'vcs': 'git', 'commit_id': 'aaaaaaa111111111111111111111111111111111'}}),
                encoding='utf-8',
            )

            ver, sha = deps.read_muse_sdk_meta(root_prefix=str(root))
            self.assertEqual(ver, '0.1.0')
            self.assertEqual(sha, 'aaaaaaa111111111111111111111111111111111')

            def fake_dl(
                url,
                *,
                max_bytes,
                dest_file=None,
                proxy_routes=None,
                headers=None,
                timeout=25,
                total_timeout=180,
            ):
                del max_bytes, dest_file, proxy_routes, headers, timeout, total_timeout
                if 'MetaCubeX/mihomo' in url:
                    return json.dumps({'tag_name': 'v1.19.36', 'published_at': '2026-12-16T00:00:00Z'}).encode('utf-8')
                if 'muse-gadget-sdk/commits/main' in url:
                    return json.dumps({'sha': 'bbbbbbb222222222222222222222222222222222', 'commit': {'committer': {'date': '2026-12-16T00:00:00Z'}}}).encode('utf-8')
                raise AssertionError(f'unexpected url {url}')

            with mock.patch.object(deps, 'collect_clash_status', return_value={'ok': True, 'installed': True, 'version': 'v1.19.35'}):
                res = deps.check_components_updates(state_dir=st_d, root_prefix=str(root), download_fn=fake_dl)
            self.assertTrue(res['ok'])
            self.assertEqual(res['updates_count'], 2)
            self.assertTrue(res['clash']['update_available'])
            self.assertEqual(res['clash']['latest_version'], 'v1.19.36')
            self.assertTrue(res['muse']['update_available'])
            self.assertEqual(res['muse']['latest_commit'], 'bbbbbbb222222222222222222222222222222222')

            # Up-to-date case
            with mock.patch.object(deps, 'collect_clash_status', return_value={'ok': True, 'installed': True, 'version': 'v1.19.36'}):
                res2 = deps.check_components_updates(state_dir=st_d, root_prefix=str(root), download_fn=fake_dl)
            self.assertFalse(res2['clash']['update_available'])
            self.assertEqual(res2['updates_count'], 1)

        # Verify screen-off clock_tick active push + flip settle + timer finally guards
        ib_path = (DEV_DIR / 'kiosk' / 'idle-blanker.py') if IS_REPO else Path('/usr/local/bin/idle-blanker.py')
        ov_path = (DEV_DIR / 'monitor' / 'web' / 'home_overlay.js') if IS_REPO else Path('/usr/local/share/thinksmart-monitor/home_overlay.js')
        hm_path = (DEV_DIR / 'home' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-home/index.html')
        self.assertIn('reason="clock_tick"', ib_path.read_text(encoding='utf-8'))
        ov_src = ov_path.read_text(encoding='utf-8')
        self.assertIn("d.reason === 'clock_tick'", ov_src)
        self.assertIn('if (blankDim) svSettleCards();', ov_src)
        self.assertIn('clockTick: true', ov_src)
        hm_src = hm_path.read_text(encoding='utf-8')
        self.assertIn('if (d.clockTick) tickClock();', hm_src)

    def test_mihomo_plugin_flag_and_muse_pip_option_order(self):
        deps = _load_mod('thinksmart_deps_plg_r71', SYS_BIN / 'thinksmart_deps.py')
        tp = _load_mod('thinksmart_plugins_r71', SYS_BIN / 'thinksmart_plugins.py')
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'plugins.json'
            cfg.write_text(json.dumps({'version': 2, 'plugins': {'mihomo': False}}), encoding='utf-8')
            with mock.patch.dict(os.environ, {'THINKSMART_PLUGINS_FILE': str(cfg)}):
                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                with mock.patch.dict('sys.modules', {'thinksmart_plugins': tp}):
                    self.assertFalse(deps._mihomo_plugin_enabled())
            cfg.write_text(json.dumps({'version': 2, 'plugins': {'mihomo': True}}), encoding='utf-8')
            with mock.patch.dict(os.environ, {'THINKSMART_PLUGINS_FILE': str(cfg)}):
                tp._CACHE.update({'path': '', 'sig': None, 'flags': None})
                with mock.patch.dict('sys.modules', {'thinksmart_plugins': tp}):
                    self.assertTrue(deps._mihomo_plugin_enabled())

        ctl_src = (SYS_SBIN / 'thinksmart-muse-ctl').read_text(encoding='utf-8')
        # Global --python must precede pip subcommand `install` (uv uses `uv pip install --python`)
        self.assertIn('[*pip_cmd, "--python", str(stg_py), "install",', ctl_src)
        self.assertNotIn('[*pip_cmd, "install", "--python"', ctl_src)


if __name__ == '__main__':
    unittest.main()
