"""Xiaomi RC001 / RC003 and Chromecast Voice Remote transport. Imported by the system Python BlueZ helper only while enabled.

ATVV wire format reference: github.com/HD838A/remote-mic-app (ATVVProtocol).
Audio travels only on the existing helper pipe. No audio files or network listener.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import os
import re
import secrets
import struct
import time
import warnings
from pathlib import Path

with warnings.catch_warnings():
    warnings.simplefilter('ignore', DeprecationWarning)
    try:
        import audioop as _audioop
    except ImportError:
        _audioop = None

BUS = 'org.bluez'
ADAPTER, DEVICE = BUS + '.Adapter1', BUS + '.Device1'
CHAR, SERVICE = BUS + '.GattCharacteristic1', BUS + '.GattService1'
BATTERY = BUS + '.Battery1'
BATTERY_LEVEL = '00002a19-0000-1000-8000-00805f9b34fb'
ATVV, TX, RX, CTL = (f'ab5e000{i}-5a21-4f05-bc7d-af01f617b664' for i in range(1, 5))
QUERY = bytes.fromhex('0a0100000303')
GOOGLE_QUERY = bytes.fromhex('0a0100000203')
MODEL_NUMBER = '00002a24-0000-1000-8000-00805f9b34fb'
# Linux MSC_SCAN values are HID usage page + usage. Match before EV_KEY,
# because Linux can translate multiple usages to the same key code.
GOOGLE_USAGE = {
    0xC0041: 'ok', 0xC0042: 'up', 0xC0043: 'down', 0xC0044: 'left', 0xC0045: 'right',
    0xC0223: 'home', 0xC0224: 'back', 0xC019E: 'power', 0xC0189: 'source',
    0xC00E9: 'vol_up', 0xC00EA: 'vol_down', 0xC00E2: 'mute',
    0xC0077: 'youtube', 0xC0078: 'netflix',
}
EVENT = struct.Struct('@llHHi')
# Linux key codes. Some RC003 variants use different consumer/keyboard usages.
KEYS = {
    63: 'voice',  # RC003 on ThinkSmart View reports KEY_F5
    582: 'voice', 583: 'voice', 217: 'voice', 248: 'voice', 116: 'power',
    103: 'up', 108: 'down', 105: 'left', 106: 'right', 28: 'ok', 352: 'ok',
    1: 'back', 158: 'back', 102: 'home', 172: 'home', 139: 'menu', 127: 'menu',
    114: 'vol_down', 115: 'vol_up', 41: 'tv', 377: 'tv', 164: 'play',
}


# Some remotes advertise their product name before BlueZ resolves ATVV.
# Do not use an Alias (user-editable) or a prefix by itself for pairing.
REMOTE_NAMES = {
    'mirc', '小米蓝牙语音遥控器',
    'rc001', 'rc001ms', 'mirc001', 'mirc001ms', 'xiaomirc001', 'xiaomirc001ms', 'xiaomibluetoothremote2',
    'xiaomivoiceremote2', '小米蓝牙遥控器2', '小米蓝牙语音遥控器2',
    'rc003', 'rc003ms', 'mirc003', 'mirc003ms', 'xiaomirc003', 'xiaomirc003ms', 'xiaomibluetoothremote2pro',
    'xiaomivoiceremote2pro', '小米蓝牙遥控器2pro', '小米蓝牙语音遥控器2pro',
}


def identify(props):
    name = re.sub(r'[\s_-]+', '', str(props.get('Name', '')).lower())
    if name in ('chromecastremote', 'chromecastvoiceremote'):
        return 'chromecast'
    if name in REMOTE_NAMES:
        if 'rc001' in name or name.endswith('2'):
            return 'rc001'
        if 'rc003' in name or name.endswith('2pro'):
            return 'rc003'
        return 'xiaomi'
    if name.startswith(('mi', 'xiaomi', '小米')) and any(
            str(u).lower() == ATVV for u in props.get('UUIDs', ())):
        return 'xiaomi'
    return ''


def supported(props):
    return bool(identify(props))


def input_key(model, scan, code):
    if model == 'chromecast':
        if scan in GOOGLE_USAGE:
            return GOOGLE_USAGE[scan]
        if code == 113:
            return 'mute'
        if KEYS.get(code) in ('menu', 'tv'):
            # An unmapped Google usage must remain learnable on its own layout.
            return 'key_' + str(code)
    return 'back' if scan == 0x700f1 else KEYS.get(code, 'key_' + str(code))


def matching_inputs(address, root=Path('/sys/class/input')):
    # Never match by name alone. Do not open the screen's own keyboard/mute switch.
    if not re.fullmatch(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', address):
        return
    for path in root.glob('event[0-9]*'):
        try:
            bus = (path / 'device/id/bustype').read_text().strip()
            unique = (path / 'device/uniq').read_text().strip()
            if bus == '0005' and unique.upper() == address.upper():
                yield '/dev/input/' + path.name
        except OSError:
            continue


class Stream:
    """One 16 kHz IMA ADPCM stream. Each sync replaces both decoder fields."""
    def __init__(self, caps):
        if len(caps) < 7 or caps[0] != 11:
            raise ValueError('无效的语音能力响应')
        self.modern = int.from_bytes(caps[1:3], 'big') >= 256
        mask = caps[3] if self.modern else caps[4]
        if not mask and len(caps) >= 9:
            mask = caps[4]
        self.size = int.from_bytes(caps[5:7], 'big')
        if not mask & 2 or not 1 <= self.size <= 512:
            raise ValueError('遥控器不支持 16 kHz 语音')
        self.reset()

    def reset(self):
        self.sid = 0
        self.partial = bytearray()
        self.state = (0, 0)

    def sync(self, data):
        if len(data) >= 7 and data[6] <= 88:
            self.state = (int.from_bytes(data[4:6], 'big', signed=True), data[6])
            self.partial.clear()

    def feed(self, data, *, final=False):
        audioop = _audioop
        if audioop is None:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', DeprecationWarning)
                import audioop  # system Python 3.12 on the target, native decoder
        self.partial.extend(data)
        # IMA stores two complete samples per byte. At a clean release there
        # need not be another notification to complete this transport block.
        count = len(self.partial) if final else len(self.partial) // self.size * self.size
        if not count:
            return b''
        pcm, self.state = audioop.adpcm2lin(self.partial[:count], 2, self.state)
        del self.partial[:count]
        return pcm


class GoogleVoice:
    """Google HTT starts on the remote. Only a permitted toggle can open stream 0."""
    def __init__(self, link):
        self.link = link
        self.reset()
        self.quiet_until = 0

    def reset(self):
        self.phase = 'idle'
        self.toggle = False
        self.sync = None

    def accept(self, toggle):
        link = self.link
        self.toggle = toggle
        if self.phase == 'released':
            if toggle:
                self.continue_recording()
            else:
                link.finish(False, send_close=False)
        elif self.phase != 'physical':
            link.finish(False)
        elif self.sync:
            link.stream.sync(self.sync)

    def continue_recording(self):
        link = self.link
        self.phase = 'opening'
        link.stream.reset()
        link.last_data = time.monotonic()
        link.write(bytes((12, 0)))

    def stop(self, submit=False, close=True, limit=False):
        self.quiet_until = time.monotonic() + .22
        self.link.finish(submit, send_close=close, limit=limit)

    def control(self, data):
        link = self.link
        now = time.monotonic()
        op = data[0]
        if op == 4:
            if len(data) != 4 or data[2] != 2:
                link.error = '此 Chromecast 语音格式暂不支持'
                self.stop()
                return
            reason, sid = data[1], data[3]
            if (reason, sid) == (0, 0):
                if self.phase == 'software':
                    return
                if self.phase != 'opening' or not link.open_key:
                    link.write(bytes((13, 0)))
                    return
                self.phase = 'software'
                link.last_data = now
                link.emit('toggle_ready', serial=link.pending)
                return
            if reason != 3 or not 1 <= sid <= 128:
                self.stop()
                return
            if self.phase == 'physical' and link.stream.sid == sid:
                return
            if self.phase in ('opening', 'software'):
                self.stop(self.phase == 'software')
                link.write(bytes((13, sid)))
                return
            if self.phase != 'idle':
                # A new physical stream replaced one whose STOP went missing.
                # Neither its bytes nor a late release belong to the old turn.
                self.stop()
                link.write(bytes((13, sid)))
                return
            if now < self.quiet_until or now - link.last_voice < .18:
                link.write(bytes((13, sid)))
                return
            link.error = ''
            link.stream.reset()
            link.stream.sid = sid
            self.phase = 'physical'
            link.key('voice', 1, synthetic=True)
        elif op == 8 and self.phase in ('released', 'opening', 'software'):
            # A second press can precede both permission and software START.
            # A delayed open acknowledgement must never revive this turn.
            self.stop(self.phase == 'software')
        elif op == 10 and self.phase in ('physical', 'software') and len(data) == 7:
            if link.open_key and not (self.toggle and self.phase == 'physical'):
                link.stream.sync(data)
            else:
                self.sync = data
        elif op == 0 and self.phase != 'idle':
            if data == bytes((0, 2)) and self.phase == 'physical':
                if not link.open_key:
                    # A quick tap can finish before the client's permission reply.
                    self.phase = 'released'
                elif self.toggle:
                    self.continue_recording()
                else:
                    self.stop(True, close=False)
            elif self.phase in ('opening', 'released') and data == bytes((0, 2)):
                return
            else:
                self.stop(self.phase == 'software' and data == bytes((0, 0)), close=False)
        elif op == 12 and self.phase == 'opening':
            link.error = '该固件未能开启连续录音，请切换为按住说话'
            self.stop()


SCAN_NAMES = {'chromecast': 'Google Chromecast', 'rc001': '小米 2',
              'rc003': '小米 2 Pro', 'xiaomi': '小米 2 / 2 Pro'}


def compatible_names(before, after):
    return before == after or ('xiaomi' in (before, after) and 'chromecast' not in (before, after))


class RemoteLink:
    """GLib-thread state machine. Only the selected paired device can generate events."""
    def __init__(self, helper, emit, address='', model=''):
        import dbus
        from gi.repository import GLib
        self.dbus, self.glib = dbus, GLib
        self.h, self.emit = helper, emit
        self.address = address
        self.model = model if address else ''
        self.google = GoogleVoice(self)
        self.pair_attempt = 0
        self.candidate_models = {}
        self.path = self.pairing = ''
        self.scan_until = self.pair_until = self.next_attempt = 0
        self.old_timeout = None
        self.candidates = {}
        self.chars = {}
        self.watches = {}
        self.held = {}
        self.subscribed = []
        self.stream = None
        self.pending = self.serial = 0
        self.scan_codes = {}
        self.pressed_codes = {}
        self.dropped = set()
        self.open_key = ''
        self.last_voice = self.arm_until = 0
        self.battery = None
        self.battery_path = ''
        self.next_battery = 0
        self.error = ''
        self.timer = None
        self.old_status = None
        self.retry = 2
        self.known_path = ''
        self.missing_since = None
        self.closed = False
        if address:
            self.start_timer()
        self.report()

    def iface(self, path, name):
        return self.dbus.Interface(self.h.bus.get_object(BUS, path, introspect=False), name)

    def start_timer(self):
        if not self.timer:
            self.timer = self.glib.timeout_add(500, self.tick)

    def report(self):
        state = {'model': self.model, 'scanning': bool(self.scan_until), 'pairing': bool(self.pairing),
                     'connected': bool(self.path), 'ready': bool(self.stream), 'buttons': bool(self.watches),
                     'battery': self.battery, 'error': self.error,
                     'candidates': [{'id': key, 'name': SCAN_NAMES[self.candidate_models[key]] + ' · ' + addr[-5:].replace(':', '')}
                                 for key, (path, addr) in self.candidates.items()]}
        if self.old_status != state:
            self.old_status = state
            self.emit('status', state=state)

    def stop_scan(self):
        if self.scan_until:
            self.scan_until = 0
            try:
                self.iface(self.h.adapter, ADAPTER).StopDiscovery(timeout=2)
            except self.dbus.DBusException:
                pass
        self.candidates.clear()
        self.candidate_models.clear()

    def command(self, msg):
        action = msg.get('action')
        if action == 'scan' and not (self.address or self.pairing):
            if self.h.window_open():
                raise ValueError('请先关闭手机配对窗口')
            self.stop_scan()
            adapter = self.iface(self.h.adapter, ADAPTER)
            adapter.SetDiscoveryFilter({'Transport': self.dbus.String('le', variant_level=1)},
                                       signature='a{sv}', timeout=2)
            try:
                adapter.StartDiscovery(timeout=3)
            except self.dbus.DBusException as exc:
                err_name = getattr(exc, 'get_dbus_name', lambda: '')() or str(exc)
                if 'InProgress' not in err_name:
                    raise
            self.scan_until = time.monotonic() + 45
            self.error = ''
            self.start_timer()
        elif action == 'cancel':
            self.stop_scan()
            self.cancel_pair()
        elif action == 'pair' and self.scan_until > time.monotonic() and not self.address:
            path, addr = self.candidates.get(msg.get('id'), ('', ''))
            dev = self.h.props(path, DEVICE) if path else {}
            previous = self.candidate_models.get(msg.get('id'))
            current = identify(dev)
            if (not current or not previous or not compatible_names(previous, current)
                    or str(dev.get('Address')) != addr or dev.get('Adapter') != self.h.adapter
                    or self.h.window_open()):
                raise ValueError('遥控器已离开，请重新搜索')
            self.stop_scan()
            self.error = ''
            self.model = previous if current == 'xiaomi' else current
            self.pair_attempt += 1
            attempt = self.pair_attempt
            self.pairing = path
            self.pair_until = time.monotonic() + 35
            if not dev.get('Bonded', dev.get('Paired')):
                try:
                    self.begin_bond()
                    self.iface(path, DEVICE).Pair(timeout=30, reply_handler=lambda: self.bonded(path, attempt),
                        error_handler=lambda e: self.pair_failed(path, attempt))
                except (self.dbus.DBusException, ValueError):
                    self.pair_failed(path)
                    raise
            self.next_attempt = 0
        elif action == 'forget' and self.address:
            path = self.h.device_path(self.address)
            if path:
                dev = self.h.props(path, DEVICE)
                has_atvv = any(str(u).lower() == ATVV for u in dev.get('UUIDs', ()))
                if str(dev.get('Address')) != self.address or not (supported(dev) or has_atvv):
                    raise ValueError('无法确认遥控器身份')
            self.detach()
            if path:
                self.iface(self.h.adapter, ADAPTER).RemoveDevice(self.dbus.ObjectPath(path), timeout=4)
            self.model = self.address = self.error = ''
            self.known_path = ''
            self.missing_since = None
            self.emit('bound', address='')
        elif action == 'open' and msg.get('serial') == self.pending and self.pending and self.stream:
            if not self.open_key and self.arm_until >= time.monotonic():
                if self.model != 'chromecast':
                    self.stream.reset()
                self.started = self.last_data = time.monotonic()
                self.open_key = self.pending_key
                self.arm_until = 0
                if self.model == 'chromecast':
                    self.google.accept(msg.get('toggle') is True)
                else:
                    self.write(b'\x0c\x00' if self.stream.modern else b'\x0c\x00\x02')
        elif action == 'close' and msg.get('serial') == self.pending:
            self.finish(False)
        self.report()

    def begin_bond(self):
        # BlueZ can report Paired=true for a temporary link while the controller
        # is not bondable. HOGP requires a bond. Never open phone discovery.
        props = self.h.props(self.h.adapter, ADAPTER)
        if not props or props.get('Discoverable') or props.get('Pairable'):
            raise ValueError('请先关闭其他蓝牙配对窗口')
        self.old_timeout = int(props.get('PairableTimeout', 0))
        self.h.set_prop(self.h.adapter, ADAPTER, 'PairableTimeout', self.dbus.UInt32(35))
        self.h.set_prop(self.h.adapter, ADAPTER, 'Pairable', self.dbus.Boolean(True))

    def end_bond(self):
        if self.old_timeout is not None:
            try:
                self.h.set_prop(self.h.adapter, ADAPTER, 'Pairable', self.dbus.Boolean(False))
                self.h.set_prop(self.h.adapter, ADAPTER, 'PairableTimeout', self.dbus.UInt32(self.old_timeout))
            except self.dbus.DBusException:
                pass  # adapter gone or powered down, finite timeout remains the fallback
            self.old_timeout = None

    def bonded(self, path, attempt):
        if self.pairing == path and self.pair_attempt == attempt:
            self.end_bond()
            self.next_attempt = 0

    def pair_failed(self, path, attempt=None):
        if path == self.pairing and (attempt is None or attempt == self.pair_attempt):
            self.end_bond()
            self.pairing = ''
            self.error = '配对未完成，请断开原连接并重新进入配对模式'
            self.detach()

    def cancel_pair(self):
        self.end_bond()
        path, self.pairing = self.pairing, ''
        if path:
            try:
                self.iface(path, DEVICE).CancelPairing(timeout=1)
            except self.dbus.DBusException:
                pass
            self.detach()

    def connect(self, objects, now):
        path = self.pairing or next((str(p) for p, items in objects.items()
                                     if items.get(DEVICE, {}).get('Address') == self.address), '')
        info = objects.get(path, {}).get(DEVICE, {})
        if info.get('Paired') and not info.get('Bonded', True):
            if self.pairing and self.old_timeout is None:
                self.pair_failed(path)
                self.error = '系统未保存蓝牙配对，请重新搜索'
            return
        if not info.get('Paired'):
            if not self.pairing:
                # bluetoothd can publish the adapter before it reloads its bonds.
                if self.missing_since is None:
                    self.missing_since = now
                if now - self.missing_since >= 20:
                    self.error = '尚未读取到遥控器的配对记录，请检查系统蓝牙后重新连接'
                    self.next_attempt = now + 15
            return
        self.missing_since = None
        self.known_path = path
        self.error = ''
        if not info.get('Connected'):
            self.iface(path, DEVICE).Connect(timeout=12, reply_handler=lambda: None,
                                             error_handler=lambda e: None)
            self.next_attempt = now + max(12, self.retry)
            self.retry = min(60, self.retry * 2)
            return
        if not info.get('ServicesResolved'):
            return
        services = {p for p, obj in objects.items() if str(p).startswith(path + '/')
                    and str(obj.get(SERVICE, {}).get('UUID', '')).lower() == ATVV}
        chars = {str(c['UUID']).lower(): str(p) for p, obj in objects.items()
                 if (c := obj.get(CHAR)) and c.get('Service') in services}
        if not all(u in chars for u in (TX, RX, CTL)):
            self.error = '未找到遥控器语音服务，请确认遥控器型号'
            return
        detected = identify(info)
        if self.address and self.model and detected and (
                (detected == 'chromecast') != (self.model == 'chromecast')):
            self.error = '设备类型不一致，请核对配对记录'
            return
        if self.pairing and self.model and detected and not compatible_names(self.model, detected):
            self.cancel_pair()
            self.error = '设备身份已变化，请重新搜索'
            return
        if not self.model or (self.pairing and detected and detected != 'xiaomi'):
            self.model = detected or 'xiaomi'
        if self.pairing and self.model != 'chromecast':
            # The two Xiaomi versions share a broadcast name. Only read the
            # selected remote's optional DIS characteristic, never its alias.
            for p, obj in objects.items():
                if str(p).startswith(path + '/') and str(obj.get(CHAR, {}).get('UUID', '')).lower() == MODEL_NUMBER:
                    try:
                        raw = self.iface(p, CHAR).ReadValue({}, signature='a{sv}', timeout=2)
                        number = bytes(raw).decode('ascii').strip(' \x00\r\n').lower()
                        if re.fullmatch(r'rc00[13](?:-?ms)?', number):
                            self.model = number[:5]
                    except (self.dbus.DBusException, ValueError, TypeError):
                        pass
                    break
        self.retry = 2
        self.path, self.chars = path, chars
        self.candidate_address = str(info['Address'])
        self.battery = objects[path].get(BATTERY, {}).get('Percentage')
        if self.battery is None:
            # The 8" BlueZ build exposes the battery characteristic directly.
            self.battery_path = next((str(p) for p, obj in objects.items()
                                      if str(p).startswith(path + '/') and
                                      str(obj.get(CHAR, {}).get('UUID', '')).lower() == BATTERY_LEVEL), '')
            self.next_battery = 0
        self.mode = 'command' if 'write-without-response' in objects[chars[TX]][CHAR]['Flags'] else 'request'
        self.handshake_until = now + 5
        self.error = ''
        for uuid in (CTL, RX):
            self.iface(chars[uuid], CHAR).StartNotify(timeout=3)
            self.subscribed.append(chars[uuid])
        self.write(GOOGLE_QUERY if self.model == 'chromecast' else QUERY)

    def read_battery(self):
        path = self.battery_path

        def on_value(value):
            if self.battery_path == path and len(value) == 1 and 0 <= int(value[0]) <= 100:
                self.battery = int(value[0])
                self.report()

        try:
            self.iface(path, CHAR).ReadValue({}, signature='a{sv}', timeout=3,
                                              reply_handler=on_value, error_handler=lambda e: None)
        except self.dbus.DBusException:
            pass  # Optional. A battery read must never tear down the audio link.

    def write(self, data):
        self.iface(self.chars[TX], CHAR).WriteValue(
            self.dbus.ByteArray(data), {'type': self.dbus.String(self.mode, variant_level=1)},
            signature='aya{sv}', timeout=2)

    def tick(self):
        if self.closed:
            return False
        now = time.monotonic()
        try:
            if self.scan_until:
                if now >= self.scan_until:
                    self.stop_scan()
                else:
                    # Drop vanished devices so stale results cannot fill all
                    # eight slots. Preserve the token only for the same remote.
                    old = {item: token for token, item in self.candidates.items()}
                    candidates, models = {}, {}
                    for path, obj in self.h.objects().items():
                        dev = obj.get(DEVICE, {})
                        if dev.get('Adapter') != self.h.adapter or not dev.get('Address'):
                            continue
                        model = identify(dev)
                        if not model:
                            continue
                        item = str(path), str(dev['Address'])
                        token = old.get(item)
                        previous = self.candidate_models.get(token)
                        if not previous or not compatible_names(previous, model):
                            token = secrets.token_hex(6)
                        elif model == 'xiaomi':
                            model = previous
                        candidates[token] = item
                        models[token] = model
                        if len(candidates) == 8:
                            break
                    self.candidates, self.candidate_models = candidates, models
            elif self.pairing and now >= self.pair_until:
                self.cancel_pair()
                self.error = '配对超时，请重新搜索'
            elif self.model == 'chromecast' and self.google.phase != 'idle' and not self.open_key and now > self.arm_until:
                self.google.stop()
            elif self.open_key and self.google.toggle and now - self.started >= 19:
                self.google.stop(self.google.phase != 'opening' and now - self.last_data <= 2, limit=True)
            elif self.open_key and now - self.last_data > 2:
                self.error = '遥控器语音中断，请重试'
                self.finish(False)
            elif self.open_key and now - self.started >= 29:
                # One turn carries 30 seconds. Send them as if the key was let go.
                if self.google.phase == 'idle':
                    self.finish(True, limit=True)
                else:
                    self.google.stop(True, limit=True)
            elif self.path and not self.stream and now >= self.handshake_until:
                self.error = '语音握手超时，正在重连'
                self.detach()
            elif self.stream and self.battery_path and not self.open_key and now >= self.next_battery:
                self.next_battery = now + 600
                self.read_battery()
            elif self.path and self.stream and now >= self.next_attempt:
                self.add_inputs()
                self.next_attempt = now + (20 if self.watches else 3)
            elif not self.path and (self.address or self.pairing) and self.h.desired_power and now >= self.next_attempt:
                self.next_attempt = now + (1 if self.pairing else 3)
                self.connect(self.h.objects(), now)
        except (self.dbus.DBusException, KeyError, ValueError, OSError):
            self.error = '蓝牙暂时不可用，请检查系统蓝牙'
            self.detach()
        self.report()
        if not (self.address or self.scan_until or self.pairing):
            self.timer = None
            return False
        return True

    def changed(self, path, iface, props):
        if iface == ADAPTER and path == self.h.adapter and 'Powered' in props:
            if props['Powered']:
                self.next_attempt = 0
                self.retry = 2
                self.missing_since = None
            else:
                self.offline()
        elif iface == DEVICE and path == self.path and any(
                k in props and not props[k] for k in ('Connected', 'ServicesResolved', 'Paired')):
            self.detach()
        elif (iface == DEVICE and not self.path and
              (path in (self.pairing, self.known_path) or
               (self.address and str(path).endswith('/dev_' + self.address.replace(':', '_')))) and
              (props.get('Connected') or props.get('ServicesResolved') or props.get('Bonded'))):
            self.next_attempt = 0
        elif iface == BATTERY and path == self.path:
            self.battery = props.get('Percentage', self.battery)
            self.report()
        elif iface == CHAR and 'Value' in props and self.path:
            data = bytes(props['Value'])
            if not data:
                return
            if path == self.chars.get(CTL):
                self.control(data)
            elif path == self.chars.get(RX) and self.open_key and self.stream:
                if self.model == 'chromecast':
                    # Toggle mode begins on stream zero only. Do not splice a
                    # physical tap (handling noise) onto the spoken sentence.
                    expected = 'software' if self.google.toggle else 'physical'
                    if self.google.phase != expected:
                        return
                self.last_data = time.monotonic()
                pcm = self.stream.feed(data)
                if pcm:
                    self.emit('audio', serial=self.pending, pcm=base64.b64encode(pcm).decode('ascii'))

    def control(self, data):
        op = data[0]
        if op == 11 and not self.stream:
            try:
                stream = Stream(data)
                if self.model == 'chromecast' and not (
                        len(data) == 9 and data[1:3] == bytes((1, 0)) and data[3] & 2 and data[4] == 3):
                    raise ValueError
            except ValueError:
                self.error = '此遥控器未提供支持的 16 kHz 语音格式'
                if self.pairing:
                    self.cancel_pair()
                else:
                    self.detach()
                return
            self.stream = stream
            self.address = self.candidate_address
            if self.pairing:
                self.end_bond()
                self.pairing = ''
                self.h.trust(self.path)
                self.emit('bound', address=self.address, model=self.model)
                self.h.report()
            self.add_inputs()
            self.report()
        elif self.model == 'chromecast' and self.stream:
            self.google.control(data)
        elif op == 8 and self.stream:
            self.key('voice', 1, synthetic=True)
        elif op == 4 and self.open_key:
            if len(data) >= 3 and data[2] != 2:
                self.error = '遥控器实际采样率不匹配'
                self.finish(False)
                return
            self.error = ''
            if len(data) >= 4:
                self.stream.sid = data[3]
        elif op == 10 and self.open_key:
            self.stream.sync(data)
        elif op == 0:
            # The voice button may only have an ATVV press/release (no HID events).
            self.held.pop('voice', None)
            if self.open_key or self.pending:
                self.finish(data[1:2] != b'\x08', send_close=False)

    def key(self, key, value, synthetic=False):
        if not self.stream:
            return
        if self.model == 'chromecast' and key == 'voice' and not synthetic:
            return  # Only a physical ATVV start owns this key, never a duplicate HID press.
        now = time.monotonic()
        if value == 0:
            held = self.held.pop(key, None)
            if held and key != 'voice':
                self.emit('release', key=key, serial=held[1])
            if self.pending and key == self.pending_key:
                self.finish(True)
            return
        if value == 2:
            if key in self.held and now - self.held[key][0] > .12:
                serial = self.held[key][1]
                self.held[key] = now, serial
                self.emit('key', key=key, serial=serial, repeat=True)
            return
        if value != 1 or (key in self.held and now - self.held[key][0] < 1.5):
            return
        if key == 'voice':
            if self.open_key or now - self.last_voice < .18:
                return
            self.last_voice = now
        self.serial += 1
        self.error = ''  # whatever went wrong belonged to an earlier press
        if not synthetic:
            self.held[key] = now, self.serial
        voice_arming = self.pending and self.pending_key == 'voice' and now < self.arm_until
        if not self.open_key and (key == 'voice' or not voice_arming):
            self.pending = self.serial
            self.pending_key = key
            self.arm_until = now + .8
        self.emit('key', key=key, serial=self.serial, repeat=False)

    def finish(self, submit, send_close=True, limit=False):
        released = time.monotonic() if submit and self.open_key else None
        serial, self.pending = self.pending, 0
        opened, self.open_key = self.open_key, ''
        self.arm_until = 0
        if serial:
            if submit and opened and self.stream and self.stream.partial:
                pcm = self.stream.feed(b'', final=True)
                self.emit('audio', serial=serial, pcm=base64.b64encode(pcm).decode('ascii'))
            # Release can beat the client's permission check for a very short tap.
            if released is not None:
                self.emit('end', serial=serial, submit=True, released=released, **({'limit': True} if limit else {}))
            else:
                self.emit('end', serial=serial, submit=False, **({'error': self.error} if self.error else {}))
        google_live = self.google.phase in ('physical', 'opening', 'software')
        self.google.reset()
        if (opened or google_live) and send_close and self.stream:
            try:
                self.write(bytes((13, self.stream.sid)) if self.stream.modern else b'\x0d')
            except self.dbus.DBusException:
                pass
        if self.stream and (opened or google_live):
            self.stream.reset()
        self.report()

    def add_inputs(self):
        for dev in matching_inputs(self.address):
            if dev in self.watches:
                continue
            fd = None
            try:
                fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
                # Verify the open file as well. Kernel may reuse event numbers.
                unique = bytearray(64)
                fcntl.ioctl(fd, 0x80404508, unique)  # EVIOCGUNIQ(64)
                if unique.split(b'\0')[0].decode('ascii').upper() != self.address.upper():
                    os.close(fd)
                    continue
                fcntl.ioctl(fd, 0x40044590, 1)  # EVIOCGRAB only this remote
                watch = self.glib.io_add_watch(fd, self.glib.IO_IN | self.glib.IO_HUP | self.glib.IO_ERR,
                                               self.input_ready, dev)
                self.watches[dev] = fd, watch
            except (OSError, ValueError):
                if fd is not None:
                    os.close(fd)

    def input_ready(self, fd, flags, dev):
        try:
            raw = os.read(fd, EVENT.size * 32)
            if raw:
                for _, _, typ, code, value in EVENT.iter_unpack(raw):
                    # A lost release could leave a PTT or a volume hold active.
                    # Discard events until the next SYN_REPORT on this input.
                    if typ == 0:
                        self.scan_codes.pop(fd, None)
                        if code == 3:  # SYN_DROPPED
                            self.dropped.add(fd)
                            self.held.clear()
                            self.pressed_codes.clear()
                            self.emit('lost')
                            self.finish(False)
                        elif code == 0:
                            self.dropped.discard(fd)
                        continue
                    if fd in self.dropped:
                        continue
                    if typ == 4 and code == 4:  # MSC_SCAN
                        self.scan_codes[fd] = value
                    if typ == 1 and 0 < code <= 767:
                        scan = self.scan_codes.pop(fd, None)
                        # MSC_SCAN can be missing on autorepeat or release.
                        # Follow the press on this descriptor, not a new guess.
                        ident = fd, code
                        if value == 1:
                            key = input_key(self.model, scan, code)
                            self.pressed_codes[ident] = key
                        else:
                            key = self.pressed_codes.get(ident) or input_key(self.model, scan, code)
                            if value == 0:
                                self.pressed_codes.pop(ident, None)
                        self.key(key, value)
                return True
        except BlockingIOError:
            if not flags & (self.glib.IO_HUP | self.glib.IO_ERR):
                return True
        except (OSError, ValueError, self.dbus.DBusException):
            pass
        removed = self.watches.pop(dev, None)
        self.dropped.discard(fd)
        self.scan_codes.pop(fd, None)
        self.held.clear()
        self.pressed_codes.clear()
        self.emit('lost')
        if removed and removed[0] == fd:
            with contextlib.suppress(OSError):
                os.close(fd)
        self.finish(False)
        self.next_attempt = 0
        return False

    def detach(self):
        if self.open_key and not self.error:
            self.error = '遥控器连接断开，请重试'
        self.finish(False, send_close=False)
        self.path, self.chars, self.stream, self.battery = '', {}, None, None
        self.battery_path = ''
        for fd, watch in list(self.watches.values()):
            with contextlib.suppress(Exception):
                self.glib.source_remove(watch)
            with contextlib.suppress(OSError):
                os.close(fd)
        self.watches.clear()
        self.held.clear()
        self.dropped.clear()
        self.scan_codes.clear()
        self.pressed_codes.clear()
        for path in self.subscribed:
            try:
                self.iface(path, CHAR).StopNotify(timeout=1)
            except self.dbus.DBusException:
                pass
        self.subscribed.clear()
        self.next_attempt = time.monotonic() + 2
        self.report()

    def offline(self):
        self.stop_scan()
        self.cancel_pair()
        self.detach()
        self.missing_since = None
        self.retry = 2

    def close(self):
        self.closed = True
        if self.timer:
            self.glib.source_remove(self.timer)
            self.timer = None
        self.finish(False)
        self.offline()
