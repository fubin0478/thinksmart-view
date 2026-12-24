"""Regression suite r126: Deep audit of Wireless Mic (Bluetooth Voice Remote) module.

Covers:
  1. bt_helper.py: 1 MiB thread stack, BrokenPipeError-safe out(), monotonic remote configure
     epoch guard, adapter auto-setup + clear error when unavailable, disconnecting known_path
     on disable, filtering bound/uppercase-UUID remotes out of speaker phone list, and skipping
     A2DP ensure_audio probes for remote paths.
  2. remote_ble.py: module-level audioop import (not per-packet), StartDiscovery InProgress
     tolerance, case-insensitive ATVV/GATT UUID matching, double-close FD protection in
     input_ready(), and resilient detach() cleanup.
  3. remote_mic.py: _pcm_peak_s16le fallback, symlink-rejecting 0o600 UTF-8 save(),
     sync() no-loop safety + _cfg_lock serialized configure(), dark-screen (screen_phase=='blank')
     zero-latency 'direct' bypass in ask_screen(), trust_env=False on loopback ClientSession calls
     (music control & /kiosk/asr), mute-at-zero unmute to 35, and 502 error message in dictate().
  4. admin/thinksmart-admin.py & admin/web/index.html: client/remote-mic.json full backup/restore
     + dict validation, 10s backend / 12s frontend timeout & 4xx status propagation, confirmSheet
     re-entry guards, and JS vm.Script syntax validation.
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

REPO = Path(__file__).resolve().parents[2]
DEV = REPO / 'device'
CLIENT_PKG = DEV / 'xiaozhi-client'
if str(CLIENT_PKG) not in sys.path:
    sys.path.insert(0, str(CLIENT_PKG))

BT_HELPER_PY = CLIENT_PKG / 'thinksmart_client' / 'bt_helper.py'
REMOTE_BLE_PY = CLIENT_PKG / 'thinksmart_client' / 'remote_ble.py'
REMOTE_MIC_PY = CLIENT_PKG / 'thinksmart_client' / 'remote_mic.py'
ADMIN_PY = DEV / 'admin' / 'thinksmart-admin.py'
ADMIN_HTML = DEV / 'admin' / 'web' / 'index.html'

from thinksmart_client import remote_mic as mic  # noqa: E402

ADDR = 'AA:BB:CC:DD:EE:FF'


def _find_node() -> str | None:
    p = shutil.which('node')
    if p:
        return p
    wsl_node = '/mnt/c/Program Files/nodejs/node.exe'
    return wsl_node if os.path.isfile(wsl_node) else None


def _fake_aiohttp_module(session_cls):
    mod = types.ModuleType('aiohttp')
    mod.ClientSession = session_cls
    mod.ClientTimeout = lambda **kw: types.SimpleNamespace(**kw)
    return mod


class RemoteMicRuntimeAuditTests(unittest.IsolatedAsyncioTestCase):
    def _make_plugin(self, tmp_dir: Path, *, screen_phase='awake'):
        sent = []
        client = types.SimpleNamespace(
            bt=types.SimpleNamespace(_send=AsyncMock(side_effect=lambda m: (sent.append(m), True)[1]),
                                     enabled=True, state={}),
            events=Mock(),
            screen=Mock(),
            screen_phase=screen_phase,
            _intercom_active=lambda: False,
            _muse_call_active=lambda: False,
            _muse_plugin_enabled=lambda: True,
            keys=types.SimpleNamespace(mic_on=True),
            hub=types.SimpleNamespace(connected=True, features={}, ws=object(), send_audio=AsyncMock(return_value=True)),
            ptt_held=False,
            uploading=False,
            _ptt_active_press_id=None,
            listen_mode='manual',
            volume_lock=asyncio.Lock(),
            ring=None,
            device_volume=AsyncMock(return_value=0),
            _apply_volume=AsyncMock(side_effect=lambda v: v),
            volume_step=AsyncMock(),
            ptt_start=AsyncMock(),
            ptt_stop=AsyncMock(),
            end=AsyncMock(),
        )
        p = mic.RemoteMic(client, tmp_dir / 'remote-mic.json', enabled=True)
        p.address = ADDR
        p.status = {'ready': True}
        return p, client, sent

    def test_pcm_peak_helper_and_save_symlink_guard(self):
        pcm = struct.pack('<4h', 0, -12000, 3000, 15000)
        self.assertEqual(mic._pcm_peak_s16le(pcm), 15000)
        with patch.object(mic, '_audioop', None):
            self.assertEqual(mic._pcm_peak_s16le(pcm), 15000)
            self.assertEqual(mic._pcm_peak_s16le(b''), 0)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cfg = td_p / 'remote-mic.json'
            mic.save(cfg, ADDR, mic.DEFAULTS)
            self.assertTrue(cfg.is_file())
            if os.name == 'posix':
                self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)
                target = td_p / 'other.json'
                target.write_text('{}', encoding='utf-8')
                link = td_p / 'link.json'
                link.symlink_to(target)
                with self.assertRaises(OSError):
                    mic.save(link, ADDR, mic.DEFAULTS)

    def test_sync_without_running_event_loop_does_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            c = types.SimpleNamespace(
                bt=types.SimpleNamespace(_send=AsyncMock(return_value=True), enabled=True, state={}),
                events=Mock(), screen=Mock(),
                _intercom_active=lambda: False, _muse_call_active=lambda: False, _muse_plugin_enabled=lambda: True,
                keys=types.SimpleNamespace(mic_on=True),
            )
            p = mic.RemoteMic(c, Path(td) / 'remote-mic.json', enabled=False)
            # Called synchronously outside any running loop (e.g., startup/sync_plugins_now)
            p.sync(True)
            self.assertTrue(p.enabled)
            p.sync(False)
            self.assertFalse(p.enabled)

    async def test_configure_serializes_ascending_epochs(self):
        with tempfile.TemporaryDirectory() as td:
            p, client, sent = self._make_plugin(Path(td))
            order = []

            async def slow_send(msg):
                order.append(('start', msg['epoch'], msg['enabled']))
                await asyncio.sleep(0.02 if msg['epoch'] == 1 else 0.001)
                order.append(('done', msg['epoch'], msg['enabled']))
                sent.append(msg)
                return True

            client.bt._send = slow_send
            p.enabled = True
            t1 = asyncio.create_task(p.configure())
            await asyncio.sleep(0.002)
            p.enabled = False
            t2 = asyncio.create_task(p.configure())
            await asyncio.gather(t1, t2)
            # Strict serialized order: epoch 1 finishes before epoch 2 starts!
            self.assertEqual([m['epoch'] for m in sent], [1, 2])
            self.assertEqual([m['enabled'] for m in sent], [True, False])
            self.assertEqual(order[0][0], 'start')
            self.assertEqual(order[1][0], 'done')
            self.assertEqual(order[2][0], 'start')

    async def test_blank_screen_bypasses_ask_screen_timeout_for_music_and_muse(self):
        with tempfile.TemporaryDirectory() as td:
            p, client, _ = self._make_plugin(Path(td), screen_phase='blank')
            mode = await p.ask_screen('confirm')
            self.assertEqual(mode, 'direct')
            client.events.publish.assert_not_called()

            # Awake screen MUST still query the kiosk page via remote_input event
            client.screen_phase = 'awake'
            task = asyncio.create_task(p.ask_screen('confirm'))
            await asyncio.sleep(0.01)
            self.assertEqual(client.events.publish.call_count, 1)
            ev_name, payload = client.events.publish.call_args.args
            self.assertEqual((ev_name, payload['key']), ('remote_input', 'confirm'))
            await p.screen_reply(payload['token'], 'direct')
            self.assertEqual(await task, 'direct')

    async def test_mute_at_zero_unmutes_to_35_and_loopback_trust_env_false(self):
        with tempfile.TemporaryDirectory() as td:
            p, client, _ = self._make_plugin(Path(td))
            client.device_volume = AsyncMock(return_value=0)
            p.unmute = None
            await p.perform('mute', False, p.epoch)
            client._apply_volume.assert_awaited_once_with(35)

            # Music control passes trust_env=False to ClientSession
            created_kwargs = []
            sess = MagicMock()
            sess.__aenter__ = AsyncMock(return_value=sess)
            sess.__aexit__ = AsyncMock(return_value=False)
            post_cm = MagicMock()
            post_resp = MagicMock(status=200, json=AsyncMock(return_value={'ok': True}))
            post_cm.__aenter__ = AsyncMock(return_value=post_resp)
            post_cm.__aexit__ = AsyncMock(return_value=False)
            sess.post = MagicMock(return_value=post_cm)

            def _mk_sess(**kw):
                created_kwargs.append(kw)
                return sess

            with patch.dict(sys.modules, {'aiohttp': _fake_aiohttp_module(_mk_sess)}):
                await p.perform('next', False, p.epoch)
            self.assertEqual(len(created_kwargs), 1)
            self.assertIs(created_kwargs[0].get('trust_env'), False)

    async def test_dictate_502_error_and_trust_env_false(self):
        with tempfile.TemporaryDirectory() as td:
            p, client, _ = self._make_plugin(Path(td))
            p.ask_screen = AsyncMock(return_value='draft')
            p.keys['voice'] = 'muse'
            created_kwargs = []
            sess = MagicMock()
            sess.__aenter__ = AsyncMock(return_value=sess)
            sess.__aexit__ = AsyncMock(return_value=False)
            post_cm = MagicMock()
            post_resp = MagicMock(status=502, json=AsyncMock(return_value={}))
            post_cm.__aenter__ = AsyncMock(return_value=post_resp)
            post_cm.__aexit__ = AsyncMock(return_value=False)
            sess.post = MagicMock(return_value=post_cm)

            def _mk_sess(**kw):
                created_kwargs.append(kw)
                return sess

            with patch.dict(sys.modules, {'aiohttp': _fake_aiohttp_module(_mk_sess)}):
                p.receive({'event': 'key', 'epoch': p.epoch, 'serial': 1, 'key': 'voice'})
                press = p.session
                for _ in range(10):
                    p.receive({'event': 'audio', 'epoch': p.epoch, 'serial': 1,
                               'pcm': base64.b64encode(b'\x10\x01' * 240).decode()})
                p.receive({'event': 'end', 'epoch': p.epoch, 'serial': 1, 'submit': True})
                await press.task

            self.assertEqual(len(created_kwargs), 1)
            self.assertIs(created_kwargs[0].get('trust_env'), False)
            self.assertEqual(p.error, '语音识别服务暂时不可用，请重试')
            self.assertFalse(press.result.result()['ok'])


class BtHelperAndBleAuditTests(unittest.TestCase):
    def test_bt_helper_fixes_and_runtime_guards(self):
        src = BT_HELPER_PY.read_text(encoding='utf-8')
        self.assertIn('threading.stack_size(1048576)', src)
        self.assertIn('except BrokenPipeError:', src)
        self.assertIn('if isinstance(epoch, int) and isinstance(prev_ep, int) and epoch < prev_ep:', src)
        self.assertIn('path = self.remote.path or self.remote.known_path', src)
        self.assertIn("if action in ('scan', 'pair', 'forget') and not self.adapter:", src)
        self.assertIn("any(str(u).lower() == 'ab5e0001-5a21-4f05-bc7d-af01f617b664'", src)
        self.assertIn('(self.remote.address and dev_addr == self.remote.address.upper())', src)
        self.assertIn('if not (self.remote and path in (self.remote.pairing, self.remote.path, self.remote.known_path)):', src)

    def test_remote_ble_fixes(self):
        src = REMOTE_BLE_PY.read_text(encoding='utf-8')
        self.assertIn('import audioop as _audioop', src)
        self.assertIn("if 'InProgress' not in err_name:", src)
        self.assertIn('has_atvv = any(str(u).lower() == ATVV for u in dev.get(\'UUIDs\', ()))', src)
        self.assertIn("str(obj.get(SERVICE, {}).get('UUID', '')).lower() == ATVV", src)
        self.assertIn("chars = {str(c['UUID']).lower(): str(p)", src)
        self.assertIn('if removed and removed[0] == fd:', src)
        self.assertIn('for fd, watch in list(self.watches.values()):', src)

    @unittest.skipUnless(os.name == 'posix', 'remote_ble imports fcntl on POSIX')
    def test_remote_ble_runtime_inprogress_and_uppercase_uuids(self):
        from thinksmart_client import remote_ble as ble

        class FakeDBusErr(Exception):
            def __init__(self, name):
                self._n = name
                super().__init__(name)

            def get_dbus_name(self):
                return self._n

        fake_dbus = types.SimpleNamespace(
            DBusException=FakeDBusErr,
            String=lambda v, variant_level=0: v,
            UInt32=lambda v: v,
            Boolean=lambda v: v,
            ByteArray=bytes,
            ObjectPath=str,
            Interface=lambda obj, name: obj,
        )
        fake_glib = types.SimpleNamespace(
            timeout_add=lambda ms, fn: 1,
            source_remove=lambda sid: None,
            io_add_watch=lambda fd, mask, fn, dev: 2,
            IO_IN=1, IO_HUP=2, IO_ERR=4,
        )
        adapter_obj = Mock()
        adapter_obj.StartDiscovery.side_effect = FakeDBusErr('org.bluez.Error.InProgress')
        helper = Mock(adapter='/org/bluez/hci0', desired_power=True)
        helper.window_open.return_value = False
        helper.bus.get_object.return_value = adapter_obj
        helper.props.return_value = {'Address': ADDR, 'UUIDs': [ble.ATVV.upper()]}
        helper.device_path.return_value = '/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF'

        with patch.dict(sys.modules, {'dbus': fake_dbus, 'gi': types.SimpleNamespace(repository=types.SimpleNamespace(GLib=fake_glib)),
                                      'gi.repository': types.SimpleNamespace(GLib=fake_glib)}):
            events = []
            link = ble.RemoteLink(helper, lambda ev, **kw: events.append((ev, kw)))
            # InProgress on StartDiscovery succeeds instead of raising
            link.command({'action': 'scan'})
            self.assertGreater(link.scan_until, 0)
            link.stop_scan()

            # Uppercase ATVV UUID accepted during forget
            link.address = ADDR
            link.command({'action': 'forget'})
            self.assertEqual(link.address, '')
            self.assertIn(('bound', {'address': ''}), events)

            # input_ready does NOT double-close fd when watch was already removed by detach()
            with patch('os.read', side_effect=OSError('gone')), patch('os.close') as m_close:
                link.watches.clear()
                self.assertFalse(link.input_ready(99, 0, '/dev/input/event99'))
                m_close.assert_not_called()


class AdminRemoteMicAuditTests(unittest.TestCase):
    def test_admin_backup_timeout_and_ui_guards(self):
        src = ADMIN_PY.read_text(encoding='utf-8')
        self.assertIn("'arc': 'client/remote-mic.json'", src)
        self.assertIn("CLIENT_CFG.with_name('remote-mic.json')", src)
        self.assertIn("'client/remote-mic.json') and not isinstance(parsed, dict):", src)
        self.assertIn('timeout=aiohttp.ClientTimeout(total=10, sock_connect=2)', src)
        self.assertIn('st = resp.status if 400 <= resp.status < 500 and resp.status != 401 else 400', src)

        html = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn("api('api/remote-mic', {method:'POST', json:body, timeout:12000})", html)
        self.assertIn("api('api/remote-mic', {noEtag:true, timeout:7000})", html)
        self.assertIn('if (busy || !data || !data.profiles?.[id]) return;', html)

        node_bin = _find_node()
        if node_bin:
            scripts = [s for s in re.findall(r'<script(?:\s[^>]*)?>(.*?)</script>', html, re.S | re.I) if s.strip()]
            for idx, sc in enumerate(scripts):
                res = subprocess.run(
                    [node_bin, '-e', 'const vm=require("vm"), fs=require("fs"); new vm.Script(fs.readFileSync(0,"utf8"));'],
                    input=sc, capture_output=True, text=True, encoding='utf-8', timeout=15,
                )
                self.assertEqual(res.returncode, 0, f'admin/web/index.html script #{idx} failed: {res.stderr}')


if __name__ == '__main__':
    unittest.main()
