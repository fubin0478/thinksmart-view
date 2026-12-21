"""Silent Xiaomi remote plugin regression tests. Never use a live microphone, Bluetooth or hub."""
from __future__ import annotations

import ast
import asyncio
import base64
import json
import math
import queue
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

repo = Path(__file__).resolve().parent.parent / 'xiaozhi-client'
if repo.is_dir():
    sys.path.insert(0, str(repo))
else:
    sys.path.append('/opt/thinksmart/client/current')
from thinksmart_client import remote_ble as ble
from thinksmart_client import remote_mic as mic

ADDR = '00:01:02:03:04:05'
CAPS = bytes.fromhex('0b0100020000780000')


def make_link():
    fake_gi = SimpleNamespace(repository=SimpleNamespace(GLib=Mock()))
    fake_dbus = SimpleNamespace(DBusException=RuntimeError, ByteArray=bytes, String=lambda s, **kw: s,
                                UInt32=int, Boolean=bool,
                                ObjectPath=str)
    h, events = Mock(), []
    h.window_open.return_value = False
    h.adapter = '/fake'
    with patch.dict(sys.modules, {'dbus': fake_dbus, 'gi.repository': fake_gi.repository}):
        link = ble.RemoteLink(h, lambda ev, **kw: events.append((ev, kw)))
    link.iface = Mock()
    link.add_inputs = Mock()
    return link, events


class Transport(unittest.TestCase):
    def test_discovery_before_voice_services_resolve(self):
        for name in ('MI RC', 'RC001-MS', 'RC003-MS', '小米蓝牙遥控器 2', '小米蓝牙语音遥控器 2 Pro',
                     'Xiaomi Bluetooth Remote 2', 'XIAOMI Bluetooth Remote 2 Pro'):
            with self.subTest(name=name):
                self.assertTrue(ble.supported({'Name': name}))
        for name in ('Mi Band 2', 'Xiaomi Bluetooth Remote 20', 'RC001 keyboard', 'Other'):
            self.assertFalse(ble.supported({'Name': name, 'Alias': 'MI RC'}))
        self.assertTrue(ble.supported({'Name': 'Mi Remote', 'UUIDs': [ble.ATVV.upper()]}))

    def test_adpcm_split_and_sync(self):
        s = ble.Stream(CAPS)
        self.assertFalse(s.feed(b'\x77' * 77))
        audio = s.feed(b'\x77' * 43)
        self.assertEqual(len(audio), 480)
        self.assertEqual(struct.unpack('<hh', audio[:4]), (11, 41))
        self.assertEqual(s.feed(b'\x77' * 240), audio[-2:] * 480)
        s.feed(b'\0')
        s.sync(bytes.fromhex('0a000000fff000'))
        self.assertEqual(s.state, (-16, 0))
        self.assertEqual(len(s.feed(b'\0' * 120)), 480)
        s.sync(bytes.fromhex('0a0000000000ff'))
        self.assertEqual(s.state, (-16, 0))
        for caps in (b'', bytes.fromhex('0b010001000078'), bytes.fromhex('0b010002000000')):
            with self.assertRaises(ValueError):
                ble.Stream(caps)

    def test_input_only_from_exact_bluetooth_device(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for n, bus, addr in [(0, '0003', ADDR), (1, '0005', ADDR.lower()), (2, '0005', 'other')]:
                dev = root / f'event{n}/device'
                (dev / 'id').mkdir(parents=True)
                (dev / 'id/bustype').write_text(bus)
                (dev / 'uniq').write_text(addr)
            self.assertEqual(list(ble.matching_inputs(ADDR, root)), ['/dev/input/event1'])
            self.assertFalse(list(ble.matching_inputs('', root)))

    def test_release_keeps_complete_samples_but_cancel_never_flushes(self):
        for submit in (True, False):
            link, events = make_link()
            link.path, link.chars = '/target', {ble.RX: '/rx'}
            link.stream, link.write = ble.Stream(CAPS), Mock()
            link.key('voice', 1)
            link.key('vol_down', 1)
            link.key('vol_down', 0)
            link.command({'action': 'open', 'serial': 1})
            self.assertEqual(link.open_key, 'voice')
            link.changed('/rx', ble.CHAR, {'Value': b'\x77' * 149})
            link.finish(submit)
            chunks = [base64.b64decode(e['pcm']) for k, e in events if k == 'audio']
            expected = ble.Stream(CAPS).feed(b'\x77' * 240)
            self.assertEqual(b''.join(chunks), expected[:596 if submit else 480])
            self.assertEqual([e['submit'] for k, e in events if k == 'end'], [submit])

    def test_pairing_requires_selected_remote_and_gatt(self):
        link, _events = make_link()
        path, service = '/fake/remote', '/fake/remote/service1'
        dev = {'Name': 'Xiaomi Bluetooth Remote 2', 'Address': ADDR, 'Adapter': '/fake'}
        objs = {path: {ble.DEVICE: dev}, '/fake/other': {ble.DEVICE: {**dev, 'Name': 'Keyboard'}}}
        link.h.objects.return_value = objs
        self.assertEqual(ble.KEYS[63], 'voice')
        link.h.props.side_effect = lambda p, i: dev if i == ble.DEVICE else {'PairableTimeout': 90}
        link.command({'action': 'scan'})
        link.tick()
        self.assertEqual(len(link.candidates), 1)
        with self.assertRaises(ValueError):
            link.command({'action': 'pair', 'id': ADDR})
        self.assertFalse(link.iface.return_value.Pair.called)
        link.command({'action': 'pair', 'id': next(iter(link.candidates))})
        self.assertEqual(link.pairing, path)
        self.assertTrue(link.iface.return_value.Pair.called)
        self.assertEqual(link.h.set_prop.call_args.args[-2:], ('Pairable', True))
        link.iface.return_value.Pair.call_args.kwargs['reply_handler']()
        self.assertEqual(link.h.set_prop.call_args_list[-2].args[-2:], ('Pairable', False))
        self.assertEqual(link.h.set_prop.call_args.args[-2:], ('PairableTimeout', 90))
        dev.update(Paired=True, Connected=True, ServicesResolved=True)
        link.tick()
        self.assertFalse(link.address)
        self.assertFalse(link.iface.return_value.StartNotify.called)
        objs[service] = {ble.SERVICE: {'UUID': ble.ATVV}}
        for uuid in (ble.TX, ble.CTL, ble.RX):
            objs[service + uuid] = {ble.CHAR: {'Service': service, 'UUID': uuid, 'Flags': ['write']}}
        link.next_attempt = 0
        link.tick()
        self.assertFalse(link.address)
        obj = link.iface.return_value
        self.assertEqual(obj.StartNotify.call_count, 2)
        self.assertEqual(obj.WriteValue.call_args.args[0], ble.QUERY)
        link.changed('/other', ble.CHAR, {'Value': CAPS})
        self.assertFalse(link.address)
        link.changed(service + ble.CTL, ble.CHAR, {'Value': CAPS})
        self.assertEqual(link.address, ADDR)
        self.assertTrue(link.old_status['ready'])
        self.assertNotIn(ADDR, json.dumps(link.old_status))
        link.close()
        self.assertEqual(obj.StopNotify.call_count, 2)
        self.assertFalse(obj.RemoveDevice.called)

    def test_expired_scan_and_phone_window(self):
        link, _ = make_link()
        link.h.window_open.return_value = True
        with self.assertRaises(ValueError):
            link.command({'action': 'scan'})
        self.assertFalse(link.iface.called)
        link.h.window_open.return_value = False
        link.command({'action': 'scan'})
        link.scan_until = time.monotonic() - 1
        self.assertFalse(link.tick())
        self.assertTrue(link.iface.return_value.StopDiscovery.called)

    def test_non_bonded_link_rejected_and_cancel_restores_adapter(self):
        link, _ = make_link()
        link.pairing = '/remote'
        link.h.props.return_value = {'PairableTimeout': 120}
        link.begin_bond()
        link.cancel_pair()
        self.assertEqual(link.h.set_prop.call_args_list[-2].args[-2:], ('Pairable', False))
        self.assertEqual(link.h.set_prop.call_args.args[-2:], ('PairableTimeout', 120))
        link.pairing = '/remote'
        link.connect({'/remote': {ble.DEVICE: {'Paired': True, 'Bonded': False}}}, time.monotonic())
        self.assertFalse(link.address or link.pairing or link.stream)
        self.assertFalse(link.h.trust.called)

    def test_gatt_session_gate_timeout_and_release(self):
        link, events = make_link()
        link.path = '/target'
        link.stream = ble.Stream(CAPS)
        link.write = Mock()
        link.chars = {ble.RX: '/rx'}
        audio = {'Value': b'\x77' * 120}
        link.changed('/rx', ble.CHAR, audio)
        self.assertFalse(any(e[0] == 'audio' for e in events))
        link.control(b'\x08')
        link.key('voice', 1)
        self.assertEqual(sum(e[0] == 'key' for e in events), 1)
        link.command({'action': 'open', 'serial': 55})
        self.assertFalse(link.write.called)
        link.command({'action': 'open', 'serial': 1})
        link.write.assert_called_once_with(b'\x0c\0')
        link.control(b'\x04\0\x02\x07')
        link.changed('/rx', ble.CHAR, audio)
        self.assertEqual(events[-1][0], 'audio')
        link.key('voice', 0)
        link.write.assert_called_with(b'\r\x07')
        self.assertLessEqual(next(v['released'] for k, v in events if k == 'end'), time.monotonic())
        link.control(b'\0')
        link.changed('/rx', ble.CHAR, audio)
        self.assertEqual([e[1]['submit'] for e in events if e[0] == 'end'], [True])
        link.key('tv', 1)
        link.command({'action': 'open', 'serial': 2})
        link.last_data -= 3
        link.tick()
        self.assertFalse(link.open_key)
        self.assertEqual([e[1]['submit'] for e in events if e[0] == 'end'], [True, False])

    def test_battery_and_early_release(self):
        link, events = make_link()
        link.stream = ble.Stream(CAPS)
        link.battery_path = '/battery'
        link.read_battery()
        reply = link.iface.return_value.ReadValue.call_args.kwargs['reply_handler']
        reply([88])
        self.assertEqual(link.old_status['battery'], 88)
        link.key('voice', 1)
        link.key('voice', 0)
        self.assertEqual([e[1] for e in events if e[0] == 'end'], [{'serial': 1, 'submit': False}])
        link.command({'action': 'open', 'serial': 1})
        self.assertFalse(link.open_key)
        link.detach()
        reply([55])
        self.assertIsNone(link.battery)

    def test_repeats_are_scoped_to_one_hardware_press(self):
        link, events = make_link()
        link.stream = ble.Stream(CAPS)
        with patch.object(ble.time, 'monotonic', side_effect=[10, 10.04, 10.2, 10.3, 10.5, 10.6]):
            for value in (1, 2, 2, 0, 2, 1):
                link.key('up', value)
        self.assertEqual([(v['serial'], v['repeat']) for k, v in events if k == 'key'],
                         [(1, False), (1, True), (2, False)])

    def test_boot_stagger_and_reconnect_only_for_the_bound_device(self):
        link, _ = make_link()
        link.address = ADDR
        now = time.monotonic()
        link.connect({}, now)
        self.assertFalse(link.error)
        link.connect({}, now + 21)
        self.assertTrue(link.error)
        link.changed('/fake', ble.ADAPTER, {'Powered': True})
        self.assertEqual(link.next_attempt, 0)
        path = '/fake/dev_' + ADDR.replace(':', '_')
        link.connect({path: {ble.DEVICE: {'Paired': True, 'Bonded': True, 'Address': ADDR}}}, now + 23)
        self.assertFalse(link.error)
        self.assertTrue(link.iface.return_value.Connect.called)
        self.assertEqual(link.retry, 4)
        delay = link.next_attempt
        self.assertGreater(delay, now + 23)
        link.changed('/fake/phone', ble.DEVICE, {'Connected': True})
        self.assertEqual(link.next_attempt, delay)
        link.changed(path, ble.DEVICE, {'ServicesResolved': True})
        self.assertEqual(link.next_attempt, 0)

    def test_input_loss_cancels_press_and_reopens_without_waiting_for_maintenance(self):
        link, events = make_link()
        link.stream = ble.Stream(CAPS)
        link.write = Mock()
        link.watches['test'] = 12, 15
        link.next_attempt = time.monotonic() + 20
        link.key('tv', 1)
        link.command({'action': 'open', 'serial': 1})
        with patch.object(ble.os, 'read', return_value=b''), patch.object(ble.os, 'close'):
            self.assertFalse(link.input_ready(12, 0, 'test'))
        self.assertFalse(link.held or link.watches or link.open_key)
        self.assertLessEqual(link.next_attempt, time.monotonic())
        self.assertIn(('end', {'serial': 1, 'submit': False}), events)

    def test_hid_dropped_release_never_submits_truncated_speech(self):
        link, events = make_link()
        link.stream = ble.Stream(CAPS)
        link.write = Mock()
        link.key('voice', 1)
        link.command({'action': 'open', 'serial': 1})
        raw = b''.join(ble.EVENT.pack(0, 0, *e) for e in (
            (0, 3, 0), (1, 63, 0), (1, 115, 1), (0, 0, 0), (1, 103, 1)))
        with patch.object(ble.os, 'read', return_value=raw):
            self.assertTrue(link.input_ready(12, 0, 'test'))
        self.assertIn(('end', {'serial': 1, 'submit': False}), events)
        self.assertEqual([v['key'] for k, v in events if k == 'key'], ['voice', 'up'])


class Turns(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'settings.json'
        self.sent = []

        async def start(route, press_id):
            await asyncio.sleep(.01)
            self.sent.append(('start', route))
            self.c.ptt_held, self.c.uploading, self.c._ptt_active_press_id = True, True, press_id

        async def stop(press_id):
            self.assertEqual(press_id, self.c._ptt_active_press_id)
            self.sent.append('stop')
            self.c.ptt_held, self.c.uploading, self.c._ptt_active_press_id = False, False, None

        async def send(packet, *, expected_ws=None):
            if expected_ws is not None and expected_ws is not self.c.hub.ws:
                return False
            self.sent.append(packet)
            return True

        self.c = SimpleNamespace(bt=SimpleNamespace(_send=AsyncMock(return_value=True), enabled=True, state={}),
            events=Mock(), screen=Mock(),
            _intercom_active=lambda: False, _muse_call_active=lambda: False, _muse_plugin_enabled=lambda: True,
            keys=SimpleNamespace(mic_on=True), hub=SimpleNamespace(connected=True, send_audio=send),
            ptt_held=False, uploading=False, _ptt_active_press_id=None, listen_mode='manual',
            volume_step=AsyncMock(), ptt_start=start, ptt_stop=stop, end=AsyncMock())
        self.p = mic.RemoteMic(self.c, self.path, True)
        self.p.ask_screen = AsyncMock(return_value='direct')
        self.p.address = ADDR
        self.p.status = {'ready': True}

    def event(self, event, serial=1, **kw):
        self.p.receive(dict(event=event, epoch=self.p.epoch, serial=serial, **kw))

    def audio(self, n, serial=1):
        for _ in range(n):
            self.event('audio', serial, pcm=base64.b64encode(b'\x10\x01' * 240).decode())

    async def test_save_restart_and_reject_invalid(self):
        await self.p.control({'action': 'save', 'keys': {'tv': 'muse', 'key_320': 'home'}})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        p = mic.RemoteMic(self.c, self.path)
        self.assertFalse(p.enabled)
        self.assertEqual(p.keys['tv'], 'muse')
        self.assertEqual(p.keys['key_320'], 'home')
        self.assertNotIn(ADDR, json.dumps(p.view()))
        for bad in (None, {'tv': 'shell'}, {'key_768': 'home'}, {'xx': 'play'}, {'up': []}):
            with self.assertRaises(ValueError):
                await self.p.control({'action': 'save', 'keys': bad})
        for bad in ('key', 'audio', 'open', 'end', 'pair'):
            with self.assertRaises(ValueError):
                await self.p.control({'action': bad, 'id': '/forged'})
        self.assertFalse(self.c.bt._send.called)
        self.path.write_text('{broken')
        self.assertEqual(mic.load(self.path), ('', mic.DEFAULTS))

    async def test_interlocks_and_learning(self):
        self.c.keys.mic_on = False
        self.event('key', key='voice')
        self.assertFalse(self.p.session)
        self.c.keys.mic_on = True
        self.c._muse_call_active = lambda: True
        self.event('key', key='voice')
        self.assertFalse(self.p.session)
        self.c._muse_call_active = lambda: False
        await self.p.control({'action': 'learn'})
        self.event('key', key='key_320')
        self.assertEqual(self.p.view()['key'], 'key_320')
        self.event('key', key='voice')
        self.event('key', key='vol_up', repeat=True)
        self.assertFalse(self.p.session)
        self.assertFalse(self.c.volume_step.called)
        await self.p.control({'action': 'cancel_learn'})
        self.event('key', key='vol_up')
        await asyncio.sleep(0)
        self.c.volume_step.assert_awaited_once_with(5, False)
        self.c._muse_plugin_enabled = lambda: False
        self.p.keys['tv'] = 'muse'
        self.event('key', key='tv')
        self.assertFalse(self.p.session)

    async def test_opus_short_press_buffer_and_tail(self):
        from thinksmart_client.opus import Decoder
        self.p.keys['tv'] = 'muse'
        self.event('key', key='tv', serial=41)
        self.assertEqual(self.p.view()['selected'], 'muse')
        self.assertFalse(self.p.capturing)
        self.c.bt._send.assert_not_awaited()
        self.event('end', serial=41, submit=False)
        self.event('key', key='voice')
        self.assertFalse(self.p.view()['selected'])
        task = self.p.session.task
        self.audio(6, serial=999)
        self.audio(9)
        self.event('end', submit=True)
        self.audio(4)
        await task
        self.assertEqual((self.sent[0], self.sent[-1]), (('start', 'muse'), 'stop'))
        packets = self.sent[1:-1]
        self.assertEqual(len(packets), 7)  # 135 ms -> 7 x 20 ms
        decoder = Decoder(16000, 1)
        self.assertTrue(all(len(decoder.decode(packet)) == 320 for packet in packets))
        self.assertFalse(self.p.session)
        self.assertTrue(self.c._suppress_followup_once)
        self.event('key', key='voice', serial=2)
        task = self.p.session.task
        self.audio(8, serial=2)
        self.event('end', serial=2, submit=True)
        await task
        self.assertEqual([item for item in self.sent if isinstance(item, tuple)],
                         [('start', 'muse'), ('start', 'default')])

    async def test_negotiated_pcm_is_exact_for_both_routes_and_ends_once(self):
        self.c.hub.ws, self.c.hub.features = object(), {'remote_pcm_v1': True}
        self.p.keys.update(voice='muse', power='xiaozhi')
        for i, route in enumerate(('muse', 'default'), 1):
            self.sent.clear()
            if i == 2:
                self.event('key', key='power', serial=9)
            self.event('key', key='voice', serial=i)
            press = self.p.session
            start = {}
            press.prepare_input(self.c.hub, start)
            self.assertEqual(start, {'input_format': 'remote_pcm_v1'})
            pcm = b''.join(struct.pack('<h', k) for k in range(3149))
            for pos in range(0, len(pcm), 480):
                press.feed(pcm[pos:pos + 480])
            self.assertGreater(self.p.level, 0)
            press.feed(None)
            press.feed(None)
            await press.task
            self.assertTrue(all(0 < len(p) <= 1920 for p in self.sent[1:-1]))
            self.assertEqual(b''.join(self.sent[1:-1]), pcm)
            self.assertEqual((self.sent[0], self.sent[-1]), (('start', route), 'stop'))
            self.assertFalse(self.p.level)

    async def test_reconnect_or_failed_write_cancels_the_whole_sentence(self):
        self.c.hub.ws, self.c.hub.features = object(), {'remote_pcm_v1': True}
        self.event('key', key='voice')
        press = self.p.session
        press.prepare_input(self.c.hub, {})

        async def drop(packet, *, expected_ws):
            self.assertIs(self.c.hub.ws, expected_ws)
            self.c.hub.ws = object()
            return False

        self.c.hub.send_audio = drop
        self.audio(12)
        press.feed(None)
        await press.task
        self.assertEqual(self.sent, [('start', 'default')])
        self.c.end.assert_awaited_once_with('remote_cancelled')
        self.assertFalse(self.c.ptt_held)

    async def test_malformed_frame_cancels_without_submission(self):
        self.event('key', key='voice')
        press = self.p.session
        self.audio(10)
        press.feed(b'\x01')
        press.feed(None)
        await press.task
        self.assertTrue(press.cancelled)
        self.assertFalse(self.sent)

    async def test_ordinary_key_never_opens_microphone_and_selection_guards(self):
        self.p.keys['down'] = 'none'
        self.p.keys['up'] = 'muse'
        self.event('key', key='up')
        self.assertIn('Muse', self.c.events.publish.call_args.args[1]['text'])
        self.assertGreater(self.p.view()['select_seconds'], 0)
        self.p.select_until = time.monotonic() - 1
        self.assertFalse(self.p.view()['selected'])
        self.event('key', key='up')
        self.event('key', key='down')
        self.assertFalse(self.p.view()['selected'])
        self.event('key', key='up')
        await self.p.control({'action': 'learn'})
        self.assertFalse(self.p.view()['selected'])
        await self.p.control({'action': 'cancel_learn'})
        self.event('key', key='up')
        self.event('status', state={'ready': False})
        self.assertFalse(self.p.view()['selected'])
        self.event('status', state={'ready': True})
        self.event('key', key='up')
        self.c._muse_plugin_enabled = lambda: False
        self.event('key', key='voice')
        self.assertFalse(self.p.session)
        self.assertIn('Muse', self.p.error)
        self.c._muse_plugin_enabled = lambda: True
        self.p.keys['voice'] = 'none'
        self.event('key', key='up')
        self.event('key', key='voice')
        self.assertFalse(self.p.session)
        self.assertFalse(self.p.view()['selected'])
        self.c.bt._send.assert_not_awaited()

    async def test_learning_and_remapping_require_fresh_press(self):
        await self.p.control({'action': 'learn'})
        self.event('key', key='vol_up')
        await self.p.control({'action': 'cancel_learn'})
        self.event('key', key='vol_up', repeat=True)
        await asyncio.sleep(0)
        self.c.volume_step.assert_not_called()
        self.event('key', key='vol_up', serial=2)
        await asyncio.sleep(0)
        self.event('key', key='vol_up', serial=2, repeat=True)
        await asyncio.sleep(0)
        self.assertEqual(self.c.volume_step.await_count, 2)
        await self.p.control({'action': 'save', 'keys': {'vol_up': 'quieter'}})
        self.event('key', key='vol_up', serial=2, repeat=True)
        await asyncio.sleep(0)
        self.assertEqual(self.c.volume_step.await_count, 2)
        self.event('key', key='vol_up', serial=3)
        await asyncio.sleep(0)
        self.c.volume_step.assert_awaited_with(-5, False)

    async def test_muse_becomes_unavailable_during_connect(self):
        async def downgrade(route, press_id):
            self.c._ptt_active_press_id = press_id
            self.c.ptt_held = self.c.uploading = True
            self.c._muse_plugin_enabled = lambda: False
            self.c._active_route = 'default'

        self.c.ptt_start = downgrade
        self.p.keys['voice'] = 'muse'
        self.event('key', key='voice')
        task = self.p.session.task
        self.audio(9)
        self.event('end', submit=True)
        await task
        self.assertFalse(self.sent, 'Muse audio must never go to the default route')
        self.c.end.assert_awaited_once()
        self.assertFalse(self.p.capturing)

    async def test_navigation_screen_end_and_call_guards(self):
        c = self.c
        c.screen = Mock()
        c.screen_phase = 'awake'
        c.display = Mock()
        c._invalidate_display_cache = Mock()
        c.navigate_screen = Mock()
        c.wake_screensaver = AsyncMock()
        c.in_turn = lambda: True
        for page in ('home', 'settings', 'music'):
            await self.p.control({'action': 'save', 'keys': {'key_321': page}})
            self.event('key', key='key_321')
            await asyncio.sleep(0)
            c.navigate_screen.assert_called_with(page)
        self.assertEqual(c.navigate_screen.call_count, 3)
        c.screen.poke.assert_not_called()  # Client.navigate_screen already wakes and undims
        c.display.snapshot.return_value = {'screen_on': True}
        self.event('key', key='power')
        await asyncio.sleep(0)
        c.screen.blank_now.assert_called_once()
        c.display.snapshot.return_value = {'screen_on': False}
        self.event('key', key='power')
        await asyncio.sleep(0)
        c.wake_screensaver.assert_awaited_once()
        c.screen.dim.assert_called_once_with(False)
        self.p.keys['back'] = 'end'
        self.event('key', key='back')
        await asyncio.sleep(0)
        c.end.assert_awaited_once_with('remote')
        c._intercom_active = lambda: True
        for k in ('power', 'back', 'home', 'vol_down'):
            self.event('key', key=k)
        await asyncio.sleep(0)
        c.volume_step.assert_awaited_once_with(-5, False)
        self.assertEqual(c.end.await_count, 1)
        self.assertEqual(c.navigate_screen.call_count, 3)
        self.assertEqual(c.wake_screensaver.await_count, 1)

    async def test_music_actions_mock_transport_never_start_audio(self):
        for key, playing, paused, expected in (
                ('ok', True, False, 'pause'), ('ok', True, True, 'resume'),
                ('ok', False, False, 'resume'), ('up', False, False, 'prev'),
                ('down', True, False, 'next'), ('left', True, False, 'rewind'),
                ('right', False, True, 'forward')):
            with self.subTest(action=expected), patch('aiohttp.ClientSession') as session:
                s = session.return_value.__aenter__.return_value
                s.get = MagicMock()
                s.get.return_value.__aenter__.return_value.json = AsyncMock(
                    return_value={'playing': playing, 'paused': paused})
                s.post = MagicMock()
                s.post.return_value.__aenter__.return_value.status = 200
                s.post.return_value.__aenter__.return_value.json = AsyncMock(return_value={'ok': True})
                self.event('key', key=key)
                await asyncio.sleep(0)
                s.post.assert_called_once_with('http://127.0.0.1:8091/api/music/control', json={'action': expected})
                self.assertFalse(self.p.error)

    async def test_muse_page_draft_uses_recognition_only(self):
        del self.p.ask_screen
        self.c.ptt_start = AsyncMock(wraps=self.c.ptt_start)
        self.p.keys.update(voice='muse', power='xiaozhi')
        with patch('aiohttp.ClientSession') as session:
            s = session.return_value.__aenter__.return_value
            s.post = MagicMock()
            response = s.post.return_value.__aenter__.return_value
            response.status = 200
            response.json = AsyncMock(return_value={'ok': True, 'text': ' 编辑文字 '})
            self.event('key', key='voice')
            task = self.p.session.task
            await asyncio.sleep(.015)
            event, request = self.c.events.publish.call_args.args
            self.assertEqual((event, request['key']), ('remote_input', 'voice'))
            self.audio(12)
            self.event('key', key='ok')
            self.event('end', submit=True)
            result = await asyncio.wait_for(self.p.screen_reply(request['token'], 'draft'), 2)
            await task
            self.assertEqual(result, {'ok': True, 'text': '编辑文字'})
            self.assertIsNone(await self.p.screen_reply(request['token'], 'direct'))
            self.assertEqual(s.post.call_count, 1)
            self.assertTrue(s.post.call_args.args[0].endswith('/kiosk/asr'))
            self.assertEqual(s.post.call_args.kwargs['headers']['X-Remote-Draft'], '1')
            self.assertEqual(len(s.post.call_args.kwargs['data']), 12 * 480)
            self.assertNotIn('编辑文字', repr(self.p.view()) + repr(self.c.events.publish.call_args_list))
            self.assertFalse(self.sent or self.p.capturing)
            self.c.ptt_start.assert_not_awaited()
            # A one-shot XiaoZhi selection bypasses Muse draft mode.
            self.event('key', key='power', serial=2)
            self.event('key', key='voice', serial=3)
            task = self.p.session.task
            self.audio(9, serial=3)
            self.event('end', serial=3, submit=True)
            await task
            self.assertEqual(self.sent[0], ('start', 'default'))
            self.assertEqual(self.p.keys['voice'], 'muse')
            self.assertEqual(s.post.call_count, 1)

    async def test_screen_keys_isolated_from_music_and_no_fallback_on_abort(self):
        self.p.ask_screen.return_value = 'draft'
        self.c.navigate_screen = Mock()
        with patch('aiohttp.ClientSession') as session:
            for k, page in [('menu', 'muse'), ('home', 'home'), ('tv', 'music')]:
                self.event('key', key=k)
                await asyncio.sleep(0)
                self.c.navigate_screen.assert_called_with(page)
            for key in ('left', 'right', 'back', 'ok'):
                self.event('key', key=key)
            await asyncio.sleep(.01)
            self.assertEqual([x.args[0] for x in self.p.ask_screen.await_args_list],
                             ['left', 'right', 'erase', 'confirm'])
            self.p.keys['voice'] = 'muse'
            del self.p.ask_screen
            self.event('key', key='voice')
            task = self.p.session.task
            await asyncio.sleep(.015)
            request = self.c.events.publish.call_args.args[1]
            self.audio(12)
            self.p.offline()
            self.assertIsNone(await self.p.screen_reply(request['token'], 'direct'))
            await task
            session.assert_not_called()
            self.assertFalse(self.sent or self.p.pending_ui)

    async def test_no_submission_on_dictation_failure_or_mic_off(self):
        self.p.ask_screen.return_value = 'draft'
        self.p.keys['voice'] = 'muse'
        for status in (502, 200):
            self.c.keys.mic_on = True
            async def late():
                self.c.keys.mic_on = False
                return {'ok': True, 'text': '丢弃'}
            with patch('aiohttp.ClientSession') as session:
                s = session.return_value.__aenter__.return_value
                s.post = MagicMock()
                res = s.post.return_value.__aenter__.return_value
                res.status, res.json = status, late
                self.event('key', key='voice')
                press = self.p.session
                self.audio(9)
                self.event('end', submit=True)
                await press.task
                self.assertFalse(press.result.result()['ok'])
                self.assertFalse(self.sent)

    async def test_every_action_and_all_keys_round_trip(self):
        self.assertEqual(set(mic.DEFAULTS), set(mic.KEY_NAMES))
        for i, action in enumerate(mic.ACTIONS):
            keys = {k: list(mic.ACTIONS)[(j+i) % len(mic.ACTIONS)] for j,k in enumerate(mic.KEY_NAMES)}
            res = await self.p.control({'action': 'save', 'keys': keys})
            self.assertEqual(res['keys']['voice'], action)
            self.assertEqual(mic.load(self.path), (ADDR, keys))
        await self.p.control({'action': 'save', 'keys': {k:'none' for k in mic.KEY_NAMES}})
        for key in mic.KEY_NAMES:
            self.event('key', key=key)
        self.assertFalse(self.p.actions or self.p.session)

    async def test_route_mismatch_stops_all_audio(self):
        self.c._active_route = 'default'
        self.p.keys['voice'] = 'muse'
        self.event('key', key='voice')
        task = self.p.session.task
        self.audio(9)
        self.event('end', submit=True)
        await task
        self.assertEqual(self.sent, [('start', 'muse')])
        self.c.end.assert_awaited_once_with('remote_cancelled')

    async def test_stale_cancel_and_short_tap(self):
        self.event('key', key='voice')
        task = self.p.session.task
        self.audio(2)
        self.event('end', submit=True)
        await task
        self.assertFalse(self.sent)
        self.event('key', key='voice')
        task = self.p.session.task
        self.audio(10)
        await asyncio.sleep(.05)
        self.p.offline()
        await task
        self.assertNotIn('stop', self.sent)
        self.c.end.assert_awaited_once_with('remote_cancelled')
        self.assertIsNone(self.p.session)
        self.p.sync(False)
        self.event('key', key='voice')
        self.assertFalse(self.p.session)

    async def test_mic_cut_during_connect_is_not_submitted(self):
        self.event('key', key='voice')
        task = self.p.session.task
        self.audio(10)
        await asyncio.sleep(.004)
        self.c.keys.mic_on = False
        self.event('end', submit=True)
        await task
        self.assertFalse([p for p in self.sent if isinstance(p, bytes)])
        self.assertNotIn('stop', self.sent)
        self.assertFalse(self.p.session)


class PlaybackTiming(unittest.IsolatedAsyncioTestCase):
    async def test_leading_silence_marker_inside_second_callback_and_trim(self):
        import numpy as np

        src = (Path(mic.__file__).with_name('audio.py')).read_text()
        player = next(n for n in ast.parse(src).body if isinstance(n, ast.ClassDef) and n.name == 'Player')
        ns = dict(threading=threading, np=np, math=math, time=time, OUT_RATE=48000, MAX_BUFFER=60,
                  FADE=240, CUT_LEVEL=.01, _FADE_OUT=np.ones((240, 1), dtype=np.float32),
                  _FADE_IN=np.ones((240, 1), dtype=np.float32),
                  bridge=SimpleNamespace(mix_music_into_player=lambda p, out, n, state: out))
        exec(compile(ast.Module(body=[player], type_ignores=[]), 'audio.py', 'exec'), ns)
        output = ns['Player']()
        timing = mic.ReplyTiming('muse', time.monotonic() - 2)
        timing.played = Mock()
        quiet = np.zeros(960, dtype=np.float32)
        voice = np.full(960, .04, dtype=np.float32)
        self.assertIsNone(timing.marker(voice, 48000))
        timing.recognised = time.monotonic()
        self.assertIsNone(timing.marker(quiet + .0001, 48000))
        voice[:480] = 0
        output.push(np.zeros((720, 2), dtype=np.float32))
        stereo = np.column_stack((voice, voice))
        output.push(stereo, marker=timing.marker(voice, 48000))
        clock = SimpleNamespace(currentTime=100., outputBufferDacTime=100.08)
        output.pull(960, clock=clock)
        await asyncio.sleep(0)
        timing.played.assert_not_called()
        output.pull(960, clock=clock)
        await asyncio.sleep(0)
        timing.played.assert_called_once()
        _, offset, delay = timing.played.call_args.args
        self.assertAlmostEqual(offset, .005)
        self.assertAlmostEqual(delay, .08)
        output.push(stereo, marker=timing.marker(voice, 48000))
        output.trim(0)
        output.pull(960, clock=clock)
        await asyncio.sleep(0)
        timing.played.assert_called_once()


class HubAudio(unittest.IsolatedAsyncioTestCase):
    """Run the shipped protocol handlers with simulated connections, without models."""
    root = (repo.parent / 'xiaozhi-hub/main/xiaozhi-server/core' if repo.is_dir()
            else Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core'))

    def method(self, rel, name):
        path = self.root / rel
        node = next(n for n in ast.walk(ast.parse(path.read_text()))
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
        ns = dict(asyncio=asyncio, TAG='test', json=json, queue=queue, time=time,
                  InterfaceType=self.types, send_vad_event=self.empty, _resolve_wake_route=lambda c, r: r)
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec'), ns)
        return ns[name]

    def setUp(self):
        self.types = SimpleNamespace(NON_STREAM='nonstream', STREAM='stream')
        self.empty = AsyncMock()
        self.hello = self.method('handle/helloHandle.py', 'handleHelloMessage')
        self.listen = self.method('handle/textHandler/listenMessageHandler.py', 'handle')
        self.route = self.method('connection.py', '_route_message')
        reset = self.method('connection.py', 'reset_audio_states')
        asr = SimpleNamespace(interface_type='nonstream', prewarm=Mock(), handle_voice_stop=AsyncMock())
        self.c = SimpleNamespace(client_ip='127.0.0.1', _asr=asr, asr=asr, vad=Mock(),
            conn_from_mqtt_gateway=False, logger=Mock(), welcome_msg={}, websocket=AsyncMock(),
            client_audio_buffer=[], client_voice_window=[], asr_audio=[], asr_audio_queue=queue.Queue(),
            bind_completed_event=Mock(), need_bind=False, _decode_opus_packet=Mock(return_value=b'opus'))
        self.c.reset_audio_states = lambda: reset(self.c)
        self.start = dict(state='start', mode='manual', input_format='remote_pcm_v1', route='muse')
        self.feature = {'features': {'remote_pcm_v1': True, 'vad_end': True}}
        mock_modules = patch.dict(sys.modules, {'core.utils': SimpleNamespace(turn_gen=Mock())})
        mock_modules.start()
        self.addCleanup(mock_modules.stop)

    async def _open_late_asr(self):
        c = self.c
        c.asr = SimpleNamespace(interface_type='nonstream', prepare_remote_input=Mock(),
                                handle_voice_stop=AsyncMock(), asr_text_priority_thread=Mock())
        open_audio = self.method('providers/asr/base.py', 'open_audio_channels')
        open_audio.__globals__['threading'] = Mock()
        await open_audio(c.asr, c)
        await asyncio.sleep(0)

    async def test_cold_press_prepares_only_the_real_provider_when_it_opens(self):
        c = self.c
        c.asr = None
        await self.hello(c, self.feature)
        await self.listen(None, c, self.start)
        await self.route(c, b'a' * 1600)
        await self._open_late_asr()
        c.asr.prepare_remote_input.assert_called_once_with()
        c._asr.prewarm.assert_not_called()
        await self.route(c, b'b' * 1600)
        await self.listen(None, c, dict(state='stop'))
        c.asr.handle_voice_stop.assert_awaited_once_with(c, [b'a' * 1600 + b'b' * 1600], remote_mic=True)

    async def test_cold_release_keeps_valid_audio_without_late_preparation(self):
        c = self.c
        c.asr = None
        await self.hello(c, self.feature)
        await self.listen(None, c, self.start)
        await self.route(c, b'a' * 1800)
        await self.route(c, b'b' * 1800)
        stop = asyncio.create_task(self.listen(None, c, dict(state='stop')))
        await asyncio.sleep(0)
        await self._open_late_asr()
        await asyncio.wait_for(stop, 1)
        c.asr.prepare_remote_input.assert_not_called()
        c.asr.handle_voice_stop.assert_awaited_once_with(c, [b'a' * 1800 + b'b' * 1800], remote_mic=True)
        self.empty.assert_not_awaited()

    async def test_cold_cancel_tap_timeout_and_replacement_never_steal_the_turn(self):
        c = self.c
        c.asr = None
        await self.hello(c, self.feature)
        await self.listen(None, c, self.start)
        c.reset_audio_states()
        await self._open_late_asr()
        c.asr.prepare_remote_input.assert_not_called()
        c.asr = None
        await self.listen(None, c, self.start)
        await self.listen(None, c, dict(state='stop'))
        self.empty.assert_awaited_once()
        await self.listen(None, c, self.start)
        for i in range(2):
            await self.route(c, b'c' * 1800)
        await asyncio.wait_for(self.listen(None, c, dict(state='stop')), 1)
        self.assertEqual(self.empty.await_count, 2)
        await self.listen(None, c, self.start)
        await self.listen(None, c, self.start)
        await self._open_late_asr()
        c.asr.prepare_remote_input.assert_called_once_with()
        c.asr.handle_voice_stop.assert_not_awaited()

    def test_cold_remote_preparation_is_empty_and_skips_recent_or_other_asr(self):
        prewarm = self.method('providers/asr/openai.py', 'prewarm')
        now = time.monotonic()
        client = Mock()
        pool = Mock()
        pool.submit.side_effect = lambda fn: fn()
        last = {}
        prewarm.__globals__.update(
            _SESSION_AT=last, _SESSIONS={}, _SESSIONS_LOCK=threading.Lock(), _REMOTE_SLOW={},
            _PREWARM_INFLIGHT=set(), _PREWARM_LOCK=threading.Lock(), _PREWARM_POOL=pool,
            requests=SimpleNamespace(Session=object), _ORIG_REQ_SESSION_CLS=object,
            _session=lambda proxy: client)
        asr = SimpleNamespace(api_url='https://voice.invalid/v1/audio/transcriptions',
                              prompt='@default', language='auto', model='Qwen3-ASR-1.7B', connect_timeout=1)
        prewarm(asr, remote_mic=True)
        self.assertEqual(client.post.call_args.kwargs['files']['file'][1], b'')
        self.assertEqual(client.post.call_args.kwargs['data']['remote_mic'], 'prepare')
        self.assertFalse(client.post.call_args.kwargs['allow_redirects'])
        last[False] = now - 12
        prewarm(asr, remote_mic=True)
        last[False] = now - 30
        prewarm(asr)
        asr.prompt = 'custom'
        last[False] = now - 30
        prewarm(asr, remote_mic=True)
        self.assertEqual(client.post.call_count, 1)
        self.assertEqual(client.head.call_count, 3)

        asr.prompt = '@default'
        slow = prewarm.__globals__['_REMOTE_SLOW']
        slow[False] = (hash(asr.api_url), now + 45)
        other = SimpleNamespace(**vars(asr))
        for endpoint, age, expected in [
            ('https://voice.invalid/alternate', 4, 1), (asr.api_url, 4, 2), (asr.api_url, 1, 2)
        ]:
            other.api_url = endpoint
            last[False] = now - age
            prewarm(other, remote_mic=True)
            self.assertEqual(client.post.call_count, expected)
        slow[False] = (hash(asr.api_url), now - 1)
        last[False] = now - 4
        prewarm(other, remote_mic=True)
        self.assertEqual(client.post.call_count, 2)

    def test_only_slow_successful_remote_posts_shorten_next_warmup(self):
        post = self.method('providers/asr/openai.py', '_post')
        session = Mock()
        session.post.return_value.__enter__ = Mock(return_value=SimpleNamespace(
            status_code=200, json=lambda: {'text': 'answer'}))
        session.post.return_value.__exit__ = Mock(return_value=False)
        slow = {}
        clock = Mock()
        post.__globals__.update(_SESSION_AT={}, _REMOTE_SLOW=slow, logger=Mock(),
            _SESSIONS_LOCK=threading.Lock(), _session=lambda proxy: session, time=clock)
        asr = SimpleNamespace(api_url='https://voice.invalid/asr', prompt='@default',
            language='auto', model='Qwen3-ASR-1.7B', api_key='', timeout=5, connect_timeout=1, retries=0)
        with patch.dict(sys.modules, {'core.admin': SimpleNamespace(config_store=Mock())}):
            for remote, elapsed, expected in [(False, 2, False), (True, 1, True),
                                               (False, .3, True), (True, .4, False)]:
                clock.monotonic.side_effect = [10., 10.+elapsed, 10.+elapsed]
                self.assertEqual(post(asr, b'wav', remote_mic=remote), 'answer')
                self.assertEqual(bool(slow), expected)
                if expected:
                    self.assertEqual(slow, {False: (hash(asr.api_url), 56.)})

    async def test_ordered_tail_and_next_turn_back_to_opus(self):
        c = self.c
        c.tts = SimpleNamespace(prepare_remote_reply=Mock(side_effect=RuntimeError('prewarm failed')))
        await self.hello(c, self.feature)
        self.assertTrue(json.loads(c.websocket.send.await_args.args[0])['features']['remote_pcm_v1'])
        await self.listen(None, c, self.start)
        c.asr.prewarm.assert_called_once_with()
        self.assertEqual(c._wake_route, 'muse')
        frames = [b'a' * 1920, b'b' * 1920, b'cd']
        for frame in frames:
            await self.route(c, frame)
        self.assertTrue(c.asr_audio_queue.empty())
        c.asr_audio.append(b'previous VAD callback')
        await self.listen(None, c, {'state': 'stop'})
        c.tts.prepare_remote_reply.assert_called_once_with()
        c.asr.handle_voice_stop.assert_awaited_once_with(c, [b''.join(frames)], remote_mic=True)
        self.assertIsNone(c._remote_pcm)
        await self.listen(None, c, dict(state='start', mode='realtime'))
        await self.route(c, b'ordinary')
        self.assertEqual(c.asr_audio_queue.get_nowait(), b'opus')
        c.tts.prepare_remote_reply.assert_called_once_with()

    async def test_no_stale_or_partial_submission(self):
        c = self.c
        await self.hello(c, self.feature)
        c.asr.prepare_remote_input = Mock()
        for invalid in (b'x', b'x' * 1922, b''):
            await self.listen(None, c, self.start)
            await self.route(c, b'y' * 1800)
            await self.route(c, b'y' * 1800)
            await self.route(c, invalid)
            await self.listen(None, c, {'state': 'stop'})
        self.assertEqual(self.empty.await_count, 3)
        self.assertEqual(c.asr.prepare_remote_input.call_count, 3)
        c.asr.prewarm.assert_not_called()
        await self.listen(None, c, self.start)
        await self.route(c, b'z' * 1800)
        c.reset_audio_states()
        self.assertIsNone(c._remote_pcm)
        c.asr.handle_voice_stop.assert_not_awaited()

    async def test_feature_must_be_local_manual_nonstream_and_opt_in(self):
        c = self.c
        for ip, kind, requested in [('192.0.2.1', 'nonstream', True), ('127.0.0.1', 'stream', True),
                                    ('127.0.0.1', 'nonstream', False)]:
            c.client_ip, c.asr.interface_type = ip, kind
            await self.hello(c, self.feature if requested else {})
            self.assertFalse(c._remote_pcm_allowed)
            await self.listen(None, c, self.start)
            self.assertIsNone(c._remote_pcm)
        await self.hello(c, self.feature)
        await self.listen(None, c, dict(self.start, mode='realtime'))
        self.assertIsNone(c._remote_pcm)
