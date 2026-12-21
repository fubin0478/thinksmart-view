"""Xiaomi Bluetooth Remote 2 / 2 Pro transport. Imported by the system Python BlueZ helper only while enabled.

ATVV wire format reference: github.com/HD838A/remote-mic-app (ATVVProtocol).
Audio travels only on the existing helper pipe. No audio files or network listener.
"""
from __future__ import annotations

import base64
import fcntl
import os
import re
import secrets
import struct
import time
from pathlib import Path

BUS = 'org.bluez'
ADAPTER, DEVICE = BUS + '.Adapter1', BUS + '.Device1'
CHAR, SERVICE = BUS + '.GattCharacteristic1', BUS + '.GattService1'
BATTERY = BUS + '.Battery1'
BATTERY_LEVEL = '00002a19-0000-1000-8000-00805f9b34fb'
ATVV, TX, RX, CTL = (f'ab5e000{i}-5a21-4f05-bc7d-af01f617b664' for i in range(1, 5))
QUERY = bytes.fromhex('0a0100000303')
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
    'rc001', 'rc001ms', 'mirc001', 'xiaomirc001', 'xiaomibluetoothremote2',
    'xiaomivoiceremote2', '小米蓝牙遥控器2', '小米蓝牙语音遥控器2',
    'rc003', 'rc003ms', 'mirc003', 'xiaomirc003', 'xiaomibluetoothremote2pro',
    'xiaomivoiceremote2pro', '小米蓝牙遥控器2pro', '小米蓝牙语音遥控器2pro',
}


def supported(props):
    name = re.sub(r'[\s_-]+', '', str(props.get('Name', '')).lower())
    return name in REMOTE_NAMES or (
        name.startswith(('mi', 'xiaomi', '小米')) and
        any(str(u).lower() == ATVV for u in props.get('UUIDs', ()))
    )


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


class RemoteLink:
    """GLib-thread state machine. Only the selected paired device can generate events."""
    def __init__(self, helper, emit, address=''):
        import dbus
        from gi.repository import GLib
        self.dbus, self.glib = dbus, GLib
        self.h, self.emit = helper, emit
        self.address = address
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
        state = {'scanning': bool(self.scan_until), 'pairing': bool(self.pairing),
                     'connected': bool(self.path), 'ready': bool(self.stream), 'buttons': bool(self.watches),
                     'battery': self.battery, 'error': self.error,
                     'candidates': [{'id': key, 'name': '小米遥控器 · ' + addr[-5:].replace(':', '')}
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

    def command(self, msg):
        action = msg.get('action')
        if action == 'scan' and not (self.address or self.pairing):
            if self.h.window_open():
                raise ValueError('请先关闭手机配对窗口')
            self.stop_scan()
            adapter = self.iface(self.h.adapter, ADAPTER)
            adapter.SetDiscoveryFilter({'Transport': self.dbus.String('le', variant_level=1)},
                                       signature='a{sv}', timeout=2)
            adapter.StartDiscovery(timeout=3)
            self.scan_until = time.monotonic() + 45
            self.error = ''
            self.start_timer()
        elif action == 'cancel':
            self.stop_scan()
            self.cancel_pair()
        elif action == 'pair' and self.scan_until > time.monotonic() and not self.address:
            path, addr = self.candidates.get(msg.get('id'), ('', ''))
            dev = self.h.props(path, DEVICE) if path else {}
            if not supported(dev) or str(dev.get('Address')) != addr or self.h.window_open():
                raise ValueError('遥控器已离开，请重新搜索')
            self.stop_scan()
            self.error = ''
            self.pairing = path
            self.pair_until = time.monotonic() + 35
            if not dev.get('Bonded', dev.get('Paired')):
                try:
                    self.begin_bond()
                    self.iface(path, DEVICE).Pair(timeout=30, reply_handler=lambda: self.bonded(path),
                        error_handler=lambda e: self.pair_failed(path))
                except (self.dbus.DBusException, ValueError):
                    self.pair_failed(path)
                    raise
            self.next_attempt = 0
        elif action == 'forget' and self.address:
            path = self.h.device_path(self.address)
            if path:
                dev = self.h.props(path, DEVICE)
                if str(dev.get('Address')) != self.address or not (supported(dev) or ATVV in dev.get('UUIDs', [])):
                    raise ValueError('无法确认遥控器身份')
                self.detach()
                self.iface(self.h.adapter, ADAPTER).RemoveDevice(self.dbus.ObjectPath(path), timeout=4)
            self.address = self.error = ''
            self.known_path = ''
            self.missing_since = None
            self.emit('bound', address='')
        elif action == 'open' and msg.get('serial') == self.pending and self.pending and self.stream:
            if self.arm_until >= time.monotonic():
                self.stream.reset()
                self.started = self.last_data = time.monotonic()
                self.open_key = self.pending_key
                self.arm_until = 0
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

    def bonded(self, path):
        if self.pairing == path:
            self.end_bond()
            self.next_attempt = 0

    def pair_failed(self, path):
        if path == self.pairing:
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
                    and obj.get(SERVICE, {}).get('UUID') == ATVV}
        chars = {str(c['UUID']): str(p) for p, obj in objects.items()
                 if (c := obj.get(CHAR)) and c.get('Service') in services}
        if not all(u in chars for u in (TX, RX, CTL)):
            self.error = '未找到小米语音服务，请确认遥控器型号'
            return
        self.retry = 2
        self.path, self.chars = path, chars
        self.candidate_address = str(info['Address'])
        self.battery = objects[path].get(BATTERY, {}).get('Percentage')
        if self.battery is None:
            # The 8" BlueZ build exposes the battery characteristic directly.
            self.battery_path = next((str(p) for p, obj in objects.items()
                                      if str(p).startswith(path + '/') and
                                      obj.get(CHAR, {}).get('UUID') == BATTERY_LEVEL), '')
            self.next_battery = 0
        self.mode = 'command' if 'write-without-response' in objects[chars[TX]][CHAR]['Flags'] else 'request'
        self.handshake_until = now + 5
        self.error = ''
        for uuid in (CTL, RX):
            self.iface(chars[uuid], CHAR).StartNotify(timeout=3)
            self.subscribed.append(chars[uuid])
        self.write(QUERY)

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
                    for path, obj in self.h.objects().items():
                        d = obj.get(DEVICE, {})
                        if d.get('Adapter') != self.h.adapter or not supported(d):
                            continue
                        item = str(path), str(d['Address'])
                        if len(self.candidates) < 8 and item not in self.candidates.values():
                            self.candidates[secrets.token_hex(6)] = item
            elif self.pairing and now >= self.pair_until:
                self.cancel_pair()
                self.error = '配对超时，请重新搜索'
            elif self.open_key and (now - self.last_data > 2 or now - self.started > 30):
                self.error = '遥控器语音超时，已取消'
                self.finish(False)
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
                self.last_data = time.monotonic()
                pcm = self.stream.feed(data)
                if pcm:
                    self.emit('audio', serial=self.pending, pcm=base64.b64encode(pcm).decode('ascii'))

    def control(self, data):
        op = data[0]
        if op == 11 and not self.stream:
            self.stream = Stream(data)
            self.address = self.candidate_address
            if self.pairing:
                self.end_bond()
                self.pairing = ''
                self.h.trust(self.path)
                self.emit('bound', address=self.address)
                self.h.report()
            self.add_inputs()
            self.report()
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
        now = time.monotonic()
        if value == 0:
            self.held.pop(key, None)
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
        if not synthetic:
            self.held[key] = now, self.serial
        voice_arming = self.pending and self.pending_key == 'voice' and now < self.arm_until
        if not self.open_key and (key == 'voice' or not voice_arming):
            self.pending = self.serial
            self.pending_key = key
            self.arm_until = now + .8
        self.emit('key', key=key, serial=self.serial, repeat=False)

    def finish(self, submit, send_close=True):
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
                self.emit('end', serial=serial, submit=True, released=released)
            else:
                self.emit('end', serial=serial, submit=False)
        if opened and send_close and self.stream:
            try:
                self.write(bytes((13, self.stream.sid)) if self.stream.modern else b'\x0d')
            except self.dbus.DBusException:
                pass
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
                        key = 'back' if scan == 0x700f1 else KEYS.get(code, 'key_' + str(code))
                        self.key(key, value)
                return True
        except BlockingIOError:
            if not flags & (self.glib.IO_HUP | self.glib.IO_ERR):
                return True
        except (OSError, ValueError, self.dbus.DBusException):
            pass
        self.watches.pop(dev, None)
        self.dropped.discard(fd)
        self.scan_codes.pop(fd, None)
        self.held.clear()
        os.close(fd)
        self.finish(False)
        self.next_attempt = 0
        return False

    def detach(self):
        self.finish(False, send_close=False)
        self.path, self.chars, self.stream, self.battery = '', {}, None, None
        self.battery_path = ''
        for fd, watch in self.watches.values():
            self.glib.source_remove(watch)
            os.close(fd)
        self.watches.clear()
        self.held.clear()
        self.dropped.clear()
        self.scan_codes.clear()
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
