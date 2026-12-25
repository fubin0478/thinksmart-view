"""Optional wireless mic plugin. The local admin interface never accepts or returns audio."""
from __future__ import annotations

from array import array
import asyncio
import base64
import contextlib
import json
import logging
import math
import os
import re
import secrets
import sys
import tempfile
import time
import warnings
from pathlib import Path

with warnings.catch_warnings():
    warnings.simplefilter('ignore', DeprecationWarning)
    try:
        import audioop as _audioop
    except ImportError:
        _audioop = None


def _pcm_peak_s16le(pcm: bytes) -> int:
    if _audioop is not None:
        return _audioop.max(pcm, 2)
    samples = array('h')
    samples.frombytes(pcm[:len(pcm) // 2 * 2])
    if sys.byteorder != 'little':
        samples.byteswap()
    return max((abs(x) for x in samples), default=0)

log = logging.getLogger(__name__)
ADDRESS = re.compile(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}')
KEY_NAMES = {'voice': '语音', 'power': '电源', 'tv': '电视', 'ok': '确定',
             'up': '上', 'down': '下', 'left': '左', 'right': '右', 'home': '主页',
             'back': '返回', 'menu': '菜单', 'vol_up': '音量 +', 'vol_down': '音量 −'}
DEFAULTS = {'voice': 'xiaozhi', 'power': 'screen', 'tv': 'music', 'ok': 'confirm',
            'up': 'prev', 'down': 'next', 'left': 'left', 'right': 'right', 'home': 'home',
            'back': 'erase', 'menu': 'muse_home', 'vol_up': 'louder', 'vol_down': 'quieter'}
MODELS = {'rc003': '小米蓝牙遥控器 2 Pro', 'rc001': '小米蓝牙遥控器 2',
          'chromecast': 'Google Chromecast'}
GOOGLE_KEYS = {'youtube': 'YouTube', 'netflix': 'Netflix', 'source': '输入源', 'mute': '静音'}
GOOGLE_DEFAULTS = {k: v for k, v in DEFAULTS.items() if k not in ('menu', 'tv')}
GOOGLE_DEFAULTS.update(youtube='music', netflix='muse_home', source='settings', mute='mute')
ACTIONS = {'mute': '静音 / 恢复音量', 'xiaozhi': '按住说话 · 小智', 'muse': '按住说话 · Muse',
           'muse_home': '打开 Muse 主页', 'erase': 'Muse 删除一个字',
           'confirm': '播放暂停 / Muse 发送', 'left': '快退 10 秒 / 光标左移', 'right': '快进 10 秒 / 光标右移',
           'louder': '增加音量', 'quieter': '降低音量', 'play': '播放 / 暂停',
           'prev': '上一首', 'next': '下一首', 'music': '打开音乐', 'home': '返回主页',
           'settings': '打开设置', 'screen': '亮屏 / 息屏', 'end': '结束对话', 'none': '禁用'}
VOICE = ('xiaozhi', 'muse')
SELECT_SECONDS = 12
MAX_PCM = 16000 * 2 * 30  # the hub and the recogniser take 30 seconds a turn
FULL_TEXT = '已到单次录音上限，先处理这一段'
HOLD_TEXT = '请按住语音键说话，说完再松开'
ASSISTANTS = {'xiaozhi': '小智', 'muse': 'Muse'}
CONTEXT_KEYS = {'erase': None, 'confirm': 'play', 'left': 'rewind', 'right': 'forward'}


def valid_key(key):
    return isinstance(key, str) and (key in KEY_NAMES or key in GOOGLE_KEYS or key == 'play' or (
        re.fullmatch(r'key_[1-9][0-9]{0,2}', key) and int(key[4:]) <= 767))


def defaults(model):
    return GOOGLE_DEFAULTS if model == 'chromecast' else DEFAULTS


def mapping(values, model='rc003', *, extra=False):
    if not isinstance(values, dict) or len(values) > 32:
        raise ValueError('按键配置无效')
    base = defaults(model)
    for key, action in values.items():
        if (not valid_key(key) or not isinstance(action, str) or action not in ACTIONS
                or (key in (*KEY_NAMES, *GOOGLE_KEYS) and key not in base)
                or (extra and key == 'voice')):
            raise ValueError('未知的按键或操作')
    result = {} if extra else base.copy()
    result.update(values)
    if len(result) > 32:
        raise ValueError('按键数量超限')
    return result


def profile(model, values):
    mode = values.get('mode', 'hold')
    if mode != 'hold' and not (model == 'chromecast' and mode == 'toggle'):
        raise ValueError('此遥控器不支持该录音方式')
    keys = mapping(values.get('keys', {}), model)
    out = {'mode': mode, 'keys': keys}
    for gesture in ('double', 'long'):
        actions = mapping(values.get(gesture, {}), model, extra=True)
        if not actions.keys() <= keys.keys():
            raise ValueError('请先添加对应的单击按键')
        out[gesture] = {k: v for k, v in actions.items() if v != 'none'}
    return out


def _load_settings(path):
    profiles = {m: profile(m, {}) for m in MODELS}
    try:
        if path.is_symlink() or path.stat().st_size > 16384:
            raise ValueError
        data = json.loads(path.read_bytes())
        addr = data.get('address', '')
        model = data.get('model', 'rc003')
        if model not in MODELS:
            raise ValueError
        for m in MODELS:
            try:
                raw = data.get('profiles', {}).get(m, {})
                if m == model:
                    raw = {**raw, 'keys': data.get('keys', raw.get('keys', {}))}
                profiles[m] = profile(m, raw)
            except (ValueError, AttributeError, TypeError):
                if m == model:
                    profiles[m] = profile(m, {'keys': data.get('keys', {})})
        fallback = data.get('xiaomi_model', model)
        if fallback not in ('rc001', 'rc003'):
            fallback = 'rc003'
        return addr if ADDRESS.fullmatch(addr) else '', model, profiles, fallback
    except (ValueError, TypeError, OSError, AttributeError):
        return '', 'rc003', profiles, 'rc003'


def load_profiles(path):
    return _load_settings(path)[:3]


def load(path):
    addr, model, profiles = load_profiles(path)
    return addr, profiles[model]['keys']


def save(path, address, keys, model='rc003', profiles=None, xiaomi_model=None):
    if path.is_symlink():
        raise OSError('refusing symlink target')
    path.parent.mkdir(exist_ok=True, parents=True)
    fd, tmp = tempfile.mkstemp(prefix='.remote-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump({'address': address, 'keys': keys, 'model': model,
                       'profiles': profiles or {}, 'xiaomi_model': xiaomi_model or model}, f, separators=(',', ':'))
            f.flush()
            os.fsync(f.fileno())
            if hasattr(os, 'fchmod'):
                with contextlib.suppress(OSError):
                    os.fchmod(f.fileno(), 0o600)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class ReplyTiming:
    """One physical press, from the BLE release to the first audible reply samples."""

    def __init__(self, route, released):
        self.route, self.released = route, released
        self.recognised = self.packet = None
        self.loop = asyncio.get_running_loop()

    def marker(self, mono, sample_rate):
        import numpy as np

        if self.recognised is None:
            return None
        if self.packet is None:
            self.packet = time.monotonic()
        # Ignore Opus priming, quiet background noise and leading silence.
        # Require a 5 ms window above -46 dBFS RMS, before any music is mixed.
        step = sample_rate // 200
        for offset in range(0, len(mono), step):
            part = mono[offset:offset + step]
            if float(np.dot(part, part)) > 0.000025 * len(part):
                return offset, self
        return None

    def played(self, callback_time, offset, dac_delay):
        # Logging runs on the event loop, never in the real-time callback.
        def ms(t):
            return round((t - self.released) * 1000)

        log.info('remote_mic assistant=%s stt_ms=%d packet_ms=%d render_ms=%d dac_ms=%d',
                 'muse' if self.route == 'muse' else 'xiaozhi',
                 ms(self.recognised), ms(self.packet), ms(callback_time + offset),
                 ms(callback_time + offset + dac_delay) if dac_delay is not None else -1)


class RemoteMic:
    def __init__(self, client, path, enabled=False):
        self.client, self.path, self.enabled = client, path, enabled
        self.address, self.model, self.profiles, self.xiaomi_model = _load_settings(path)
        self.keys = self.profiles[self.model]['keys']
        self.held_keys = {}
        self.taps = {}
        self.unmute = None
        self.epoch = 0
        self.status = {}
        self.error = self.last_key = ''
        self.sequence = self.learning = self.level = 0
        self.session = None
        self.lock = asyncio.Lock()
        self._cfg_lock = asyncio.Lock()
        self._bg_tasks = set()
        self.actions = set()
        self.pending_ui = {}
        self.ui_lock = asyncio.Lock()
        self.repeats = {}
        self.selection = ''
        self.select_until = 0

    @property
    def capturing(self):
        return self.session is not None

    def view(self):
        bt = self.client.bt
        left = max(0, math.ceil(self.select_until - time.monotonic()))
        return {'ok': True, 'enabled': self.enabled, 'bt_on': bt.enabled, 'powered': bt.state.get('powered', False),
                    'available': bt.state.get('available', False), 'paired': bool(self.address),
                    'muse': self.client._muse_plugin_enabled(), 'mic_on': self.mic_allowed(),
                    'keys': self.keys, 'defaults': defaults(self.model), 'actions': ACTIONS,
                    'labels': {**KEY_NAMES, **GOOGLE_KEYS}, 'model': self.model, 'models': MODELS,
                    'profiles': self.profiles, 'xiaomi_model': self.xiaomi_model, 'layouts': {m: defaults(m) for m in MODELS},
                    'key': self.last_key, 'sequence': self.sequence, 'level': self.level, 'recording': self.capturing,
                    'opening': bool(self.session and self.model == 'chromecast' and
                                    self.profiles[self.model]['mode'] == 'toggle' and
                                    not self.session.toggle_ready and not self.session.ended),
                    'learning': max(0, math.ceil(self.learning - time.monotonic())),
                    'selected': self.selection if left else '', 'select_seconds': left,
                    'state': self.status, 'error': self.error or self.status.get('error', '')}

    def mic_allowed(self):
        c = self.client
        return (bool(getattr(c.keys, 'mic_on', False)) and
                not c._intercom_active() and not c._muse_call_active())

    def toast(self, text):
        self.client.events.publish('toast', {'kind': 'info', 'text': text})

    def tell(self, text):
        """Say why a key did nothing. The screen may be dark, and only the admin page shows ``error``."""
        self.error = text
        self.client.screen.dim(False)
        self.client.screen.poke('remote')
        self.toast(text)

    def clear_selection(self):
        self.selection = ''
        self.select_until = 0

    def select_once(self, action):
        # RC003 acknowledges MIC_OPEN on other keys, but only its physical
        # voice button supplies samples. Never substitute the screen microphone.
        c = self.client
        if self.keys.get('voice') not in VOICE:
            self.tell('请先给语音键选择一个助手')
            return
        self.selection = action
        self.select_until = time.monotonic() + SELECT_SECONDS
        c.screen.dim(False)
        c.screen.poke('remote')
        self.toast(f'下一句用 {ASSISTANTS[action]}，请在 {SELECT_SECONDS} 秒内使用语音键')

    async def send(self, action, **values):
        return await self.client.bt._send(dict(cmd='remote', action=action, epoch=self.epoch, **values))

    async def configure(self):
        async with self._cfg_lock:
            self.epoch += 1
            self.offline()
            return await self.send('configure', enabled=self.enabled, address=self.address, model=self.model)

    def sync(self, enabled):
        if self.enabled != enabled:
            self.enabled = enabled
            self.offline()
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            t = asyncio.create_task(self.configure())
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)

    def reset_gestures(self):
        for _, timer, _ in self.held_keys.values():
            if timer:
                timer.cancel()
        self.held_keys.clear()
        for timer in self.taps.values():
            timer.cancel()
        self.taps.clear()

    def gesture(self, key, serial, down):
        cfg = self.profiles[self.model]
        double, long = cfg['double'].get(key), cfg['long'].get(key)
        if not double and not long:
            return False
        loop = asyncio.get_running_loop()
        if down:
            previous = self.held_keys.pop(key, None)
            if previous and previous[1]:
                previous[1].cancel()
            second = self.taps.pop(key, None)
            if second:
                second.cancel()

            def fire_long():
                self.held_keys.pop(key, None)
                self.dispatch(key, long, serial)
            self.held_keys[key] = (serial, loop.call_later(.58, fire_long) if long else None, bool(second))
        elif self.held_keys.get(key, (None,))[0] == serial:
            _, timer, second = self.held_keys.pop(key)
            if timer:
                timer.cancel()
            if second:
                self.dispatch(key, double, serial)
            elif double:
                def single():
                    self.taps.pop(key, None)
                    self.dispatch(key, self.keys.get(key, 'none'), serial)
                self.taps[key] = loop.call_later(.29, single)
            else:
                self.dispatch(key, self.keys.get(key, 'none'), serial)
        return True

    def offline(self):
        self.reset_gestures()
        for fut, _ in self.pending_ui.values():
            if not fut.done():
                fut.set_result('blocked')
        self.pending_ui.clear()
        self.clear_selection()
        self.repeats.clear()
        self.learning = 0
        self.status = {}
        self.error = ''
        if self.session:
            self.session.cancel()

    async def control(self, body):
        async with self.lock:
            action = body.get('action')
            if action == 'save':
                # Legacy pages have no model field and only know RC003.
                # Reject an ambiguous save after binding a different device.
                if 'model' not in body and self.model != 'rc003':
                    raise ValueError('遥控器型号已变化，请刷新页面')
                model = body.get('model', self.model)
                if model not in MODELS or 'keys' not in body:
                    raise ValueError('请刷新遥控器设置后重试')
                if self.capturing:
                    raise ValueError('请先结束录音')
                updated = profile(model, {**self.profiles[model], **body})
                profiles = {**self.profiles, model: updated}
                # With no bond, the selected Xiaomi layout is also the
                # fallback when the remote has neither a model name nor DIS.
                active = self.model if self.address else model
                fallback = self.xiaomi_model
                if not self.address and model != 'chromecast':
                    fallback = model
                save(self.path, self.address, profiles[active]['keys'], active, profiles, fallback)
                self.xiaomi_model = fallback
                self.model, self.profiles = active, profiles
                self.keys = profiles[active]['keys']
                if model == active:
                    self.reset_gestures()
                    self.clear_selection()
                    self.repeats.clear()
            elif not self.enabled:
                raise ValueError('请先开启无线麦插件')
            elif action == 'learn':
                if self.capturing or not self.status.get('ready'):
                    raise ValueError('遥控器尚未就绪或正在说话')
                self.repeats.clear()
                self.clear_selection()
                self.reset_gestures()
                self.learning = time.monotonic() + 15
            elif action == 'cancel_learn':
                self.learning = 0
            elif action in ('scan', 'pair', 'cancel', 'forget', 'connect'):
                if self.capturing:
                    raise ValueError('请先松开语音键')
                if action == 'scan' and (self.address or self.client.bt.state.get('window')):
                    raise ValueError('请先解除绑定或关闭手机配对窗口')
                if action == 'pair' and (not body.get('id') or not any(
                        item['id'] == body['id'] for item in self.status.get('candidates', []))):
                    raise ValueError('搜索结果已过期')
                if (action in ('scan', 'connect') and not self.client.bt.enabled
                        and not await self.client.bluetooth(enabled=True)):
                    raise ValueError('无法开启蓝牙')
                self.error = ''
                if action == 'connect':
                    sent = await self.configure()
                else:
                    sent = await self.send(action, id=body.get('id') if action == 'pair' else None)
                if not sent:
                    raise ValueError('蓝牙服务暂时不可用')
            else:
                raise ValueError('不支持的无线麦操作')
            return self.view()

    def receive(self, msg):
        if not self.enabled or msg.get('epoch') != self.epoch:
            return
        event = msg.get('event')
        if event == 'status':
            self.status = msg['state']
            if not self.status.get('ready'):
                self.reset_gestures()
                self.clear_selection()
                self.repeats.clear()
                self.learning = 0
                if self.session:
                    self.session.cancel()
        elif event == 'bound':
            address = msg['address']
            if not address or ADDRESS.fullmatch(address):
                self.last_key = ''
                self.repeats.clear()
                self.reset_gestures()
                self.clear_selection()
                self.address = address
                if address:
                    model = msg.get('model')
                    self.model = model if model in MODELS else self.xiaomi_model
                    if self.model != 'chromecast':
                        self.xiaomi_model = self.model
                    self.keys = self.profiles[self.model]['keys']
                try:
                    save(self.path, address, self.keys, self.model, self.profiles, self.xiaomi_model)
                except OSError:
                    self.error = '蓝牙绑定状态未能写入设备'
        elif event == 'error':
            self.clear_selection()
            self.error = msg['error']
            if self.session:
                self.session.cancel()
        elif not self.address or not self.status.get('ready'):
            return
        elif event == 'lost':
            self.reset_gestures()
            self.repeats.clear()
            self.clear_selection()
        elif event == 'release':
            key = msg.get('key')
            if valid_key(key):
                if self.repeats.get(key, (None,))[0] == msg['serial']:
                    self.repeats.pop(key, None)
                if time.monotonic() >= self.learning:
                    self.gesture(key, msg['serial'], False)
        elif event == 'key':
            key = msg['key']
            if not valid_key(key):
                return
            repeat = msg.get('repeat', False)
            if not repeat:
                self.repeats.pop(key, None)
                self.last_key, self.sequence = key, self.sequence + 1
                self.error = ''
            if time.monotonic() >= self.learning:
                if not repeat and self.gesture(key, msg['serial'], True):
                    return
                # A held key repeats what it started: with volume on the long
                # press, never the single-press action the hold replaced.
                action = self.repeats.get(key, (0, 'none'))[1] if repeat else self.keys.get(key, 'none')
                self.dispatch(key, action, msg['serial'], repeat)
            # Google can start a physical stream without the host asking.
            # Decline blocked/learning presses immediately, scoped to this link.
            if (self.model == 'chromecast' and key == 'voice' and not repeat
                    and (not self.session or self.session.serial != msg['serial'])):
                asyncio.create_task(self.decline(msg['serial'], self.epoch))
        elif self.session and msg.get('serial') == self.session.serial:
            if event == 'toggle_ready':
                if (self.model == 'chromecast' and self.profiles[self.model]['mode'] == 'toggle'
                        and self.session.valid() and not self.session.ended and not self.session.toggle_ready):
                    self.session.toggle_ready = True
                    self.toast('正在录音，再按语音键结束')
            elif event == 'audio':
                self.session.feed(base64.b64decode(msg['pcm'], validate=True))
            elif event == 'end':
                if msg.get('submit'):
                    if msg.get('limit') and not self.session.ended:
                        self.toast(FULL_TEXT)
                    self.session.feed(None, released=msg.get('released'))
                else:
                    self.session.cancel(msg.get('error', ''))

    async def decline(self, serial, epoch):
        if epoch == self.epoch:
            await self.send('close', serial=serial)

    def dispatch(self, key, action, serial, repeat=False):
        if not self.enabled or not self.status.get('ready') or self.learning > time.monotonic():
            return
        if not repeat:
            if (key == 'voice' and action in VOICE and self.selection
                    and time.monotonic() < self.select_until):
                action = self.selection
            self.clear_selection()
        if repeat:
            if self.repeats.get(key) != (serial, action):
                return
        elif action in ('louder', 'quieter'):
            self.repeats[key] = serial, action
        if action in VOICE:
            if self.capturing or self.client.ptt_held:
                if self.session and self.session.ended:
                    self.toast('上一句还在识别，请稍等')
                return
            if not self.mic_allowed():
                self.tell('通话中，遥控器语音暂时不可用' if getattr(self.client.keys, 'mic_on', False)
                          else '麦克风已关，拨回机身上的麦克风开关就能说话')
                return
            if action == 'muse' and not self.client._muse_plugin_enabled():
                self.tell('请先开启 Muse 插件')
                return
            if key != 'voice':
                self.select_once(action)
                return
            self.session = Press(self, serial, action)
            self.session.task = asyncio.create_task(self.session.run())
        elif action in CONTEXT_KEYS:
            # Serialize quick taps so left, erase and confirm stay in order.
            if not self.capturing or action != 'confirm':
                asyncio.create_task(self.context_key(action, self.epoch))
        elif action != 'none' and action not in self.actions:
            self.actions.add(action)
            asyncio.create_task(self.perform(action, repeat, self.epoch))

    async def ask_screen(self, key, press=None):
        # When the screen is physically blanked, WebKit is paused and cannot be
        # editing a Muse draft; go straight to direct playback / voice instead of
        # waiting 1.4 s for a guaranteed timeout.
        if getattr(self.client, 'screen_phase', 'awake') == 'blank':
            return 'direct'
        # A fresh decision per press avoids retaining Muse focus across a page
        # switch or kiosk restart. No reply means no submission and no playback.
        token = secrets.token_hex(16)
        answer = asyncio.get_running_loop().create_future()
        self.pending_ui[token] = (answer, press)
        try:
            self.client.events.publish('remote_input', {'key': key, 'token': token})
            return await asyncio.wait_for(answer, 1.4)
        except TimeoutError:
            self.error = '屏幕尚未就绪，请重试'
            return 'blocked'
        finally:
            self.pending_ui.pop(token, None)

    async def screen_reply(self, token, mode):
        if not isinstance(token, str) or mode not in ('draft', 'direct', 'blocked'):
            return None
        pair = self.pending_ui.pop(token, None)
        if not pair or pair[0].done() or not self.enabled or not self.status.get('ready'):
            return None
        answer, press = pair
        if (self.learning > time.monotonic() or self.client._intercom_active() or self.client._muse_call_active()
                or (press and (not press.valid() or self.session is not press))):
            mode = 'blocked'
        answer.set_result(mode)
        if mode == 'draft':
            self.client.screen.poke('remote')
        if mode == 'draft' and press:
            # Only the claiming kiosk request receives the transcript, never SSE/admin.
            return await asyncio.shield(press.result)
        return {'ok': mode != 'blocked'}

    async def context_key(self, action, epoch):
        until = time.monotonic() + 1.4
        async with self.ui_lock:
            c = self.client
            if (epoch != self.epoch or not self.enabled or not self.status.get('ready')
                    or time.monotonic() >= until or self.learning > time.monotonic()
                    or c._intercom_active() or c._muse_call_active()):
                return
            if await self.ask_screen(action) != 'direct':
                return
            command = CONTEXT_KEYS[action]
            if command and self.status.get('ready') and not self.capturing:
                await self.perform(command, False, epoch)

    async def perform(self, action, repeat, epoch):
        c = self.client
        try:
            if epoch != self.epoch or not self.enabled:
                return
            if action in ('louder', 'quieter'):
                await c.volume_step(5 if action == 'louder' else -5, repeat)
            elif c._intercom_active() or c._muse_call_active():
                self.tell('通话中，遥控器只能调音量')
            elif action == 'mute':
                async with c.volume_lock:
                    volume = await c.device_volume()
                    if volume is None or c.ring:
                        return
                    if volume > 0:
                        self.unmute = volume
                        target = 0
                    else:
                        target = self.unmute if self.unmute else 35
                    volume = await c._apply_volume(target)
                c.events.publish('volume', {'volume': volume, 'source': 'key'})
            elif action == 'end':
                if self.session:
                    self.session.cancel()
                elif c.in_turn() or c.ptt_held:
                    await c.end('remote')
            elif action == 'screen':
                c._invalidate_display_cache()
                if c.screen_phase != 'awake' or (c.display and not c.display.snapshot().get('screen_on', True)):
                    c.screen.dim(False)
                    await c.wake_screensaver()
                else:
                    c.screen.blank_now()
                    c._invalidate_display_cache()
            elif action in ('home', 'settings', 'music', 'muse_home'):
                if action == 'muse_home' and not c._muse_plugin_enabled():
                    self.tell('请先开启 Muse 插件')
                    return
                c.navigate_screen('muse' if action == 'muse_home' else action)
            elif action in ('play', 'next', 'prev', 'rewind', 'forward'):
                import aiohttp
                url = 'http://127.0.0.1:8091/api/music/'
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4), trust_env=False) as s:
                    command = action
                    if action == 'play':
                        async with s.get(url + 'status?lite=1') as res:
                            info = await res.json()
                            if info.get('sleep_session'):
                                async with s.post(url + 'sleep_session', json={'action': 'stop'}) as sres:
                                    if sres.status != 200 or not (await sres.json()).get('ok'):
                                        self.tell('睡眠模式未能停止')
                                return
                            if info.get('ambient') and not (info.get('playing') and not info.get('paused')):
                                async with s.post(url + 'ambient', json={'preset': 'off'}) as ares:
                                    if ares.status != 200 or not (await ares.json()).get('ok'):
                                        self.tell('声景未能关闭')
                                return
                            command = 'pause' if info.get('playing') and not info.get('paused') else 'resume'
                    async with s.post(url + 'control', json={'action': command}) as res:
                        if res.status != 200 or not (await res.json()).get('ok'):
                            self.tell('当前无法调整播放进度' if action in ('rewind', 'forward') else '音乐操作未完成')
        except Exception:
            self.tell('按键操作未完成')
            log.exception('remote action failed: %s', action)
        finally:
            self.actions.discard(action)


class Press:
    """One manual turn. A bounded queue bridges Bluetooth and hub connection setup."""
    def __init__(self, plugin, serial, action):
        self.plugin, self.serial = plugin, serial
        self.epoch = plugin.epoch
        self.route = 'muse' if action == 'muse' else 'default'
        self.pid = 'remote-' + secrets.token_hex(8)
        # Frames are 15 ms or longer. Hold the seconds the hub is given to connect.
        self.queue = asyncio.Queue(maxsize=640)
        self.result = asyncio.get_running_loop().create_future()
        self.toggle_ready = self.cancelled = self.ended = self.draft = False
        self.task = None
        self.started = time.monotonic()
        self.ws = None
        self.pcm_direct = False
        self.first_audio = self.released = None
        self.audio_bytes = 0

    def prepare_input(self, hub, start):
        # Re-negotiate after a failed listen/start reconnect. This format is
        # scoped to one physical press, never to the screen mic or TTS.
        self.ws = hub.ws
        self.pcm_direct = hub.features.get('remote_pcm_v1') is True
        if self.pcm_direct:
            start['input_format'] = 'remote_pcm_v1'

    def feed(self, pcm, *, released=None):
        if self.ended or self.cancelled:
            return
        if not self.plugin.mic_allowed():
            self.cancel()
            return
        if self.queue.full():
            self.cancel('语音连接超时，请重试')
            return
        if pcm is not None:
            if not pcm or len(pcm) % 2 or len(pcm) > 4096:
                self.cancel()
                return
            if self.audio_bytes + len(pcm) > MAX_PCM:
                # Send the 30 seconds that fit instead of throwing them away.
                self.plugin.toast(FULL_TEXT)
                pcm = None
        if pcm is None:
            now = time.monotonic()
            self.released = (released if type(released) in (int, float) and
                             self.started <= released <= now else now)
        else:
            self.audio_bytes += len(pcm)
            self.first_audio = self.first_audio or time.monotonic()
            self.plugin.level = min(100, _pcm_peak_s16le(pcm) // 150)
        self.ended = pcm is None
        self.queue.put_nowait(pcm)

    def log_latency(self, path):
        if self.released and self.first_audio:
            log.info('remote_mic %s first_ms=%.0f audio_ms=%.0f release_ms=%.0f', path,
                     (self.first_audio - self.started) * 1000, self.audio_bytes / 32,
                     (time.monotonic() - self.released) * 1000)

    def cancel(self, why=''):
        self.cancelled = True
        if why:
            self.plugin.error = why
        if not self.result.done():
            self.result.set_result({'ok': False, 'error': why or '录入已取消'})
        if self.queue.empty():
            self.queue.put_nowait(None)

    def valid(self):
        p = self.plugin
        return (not self.cancelled and p.enabled and self.epoch == p.epoch and p.mic_allowed()
                and time.monotonic() - self.started < 33)

    def owns(self):
        c = self.plugin.client
        return c._ptt_active_press_id == self.pid and c.ptt_held

    def can_send(self):
        c = self.plugin.client
        if not (self.valid() and self.owns() and c.uploading and c.listen_mode == 'manual' and c.hub.connected):
            return False
        if self.ws is not None and self.ws is not c.hub.ws:
            return False
        if getattr(c, '_active_route', self.route) != self.route:
            self.plugin.error = '语音助手已切换，本次语音已取消'
            return False
        return True

    def short_text(self):
        p = self.plugin
        return HOLD_TEXT if p.profiles[p.model]['mode'] == 'hold' else '说话时间太短，请重试'

    async def dictate(self):
        import aiohttp
        p, c = self.plugin, self.plugin.client
        pcm = bytearray()
        while self.valid():
            chunk = await asyncio.wait_for(self.queue.get(), 2.6)
            if not self.valid() or not c._muse_plugin_enabled() or c.ptt_held:
                return
            if chunk is None:
                break
            pcm.extend(chunk)
        if not self.valid() or len(pcm) < 3200:
            p.error = self.short_text()
            return
        p.level = 0
        # The hub's ASR-only endpoint never starts a chat turn or a local action.
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=16), trust_env=False) as s,
            s.post('http://127.0.0.1:16688/kiosk/asr', data=pcm,
                   headers={'Content-Type': 'audio/pcm;rate=16000', 'X-Remote-Draft': '1'}) as response,
        ):
            status = response.status
            data = await response.json() if status == 200 else {}
        if self.cancelled or self.epoch != p.epoch or not p.mic_allowed() or not c._muse_plugin_enabled():
            return
        text = data.get('text')
        if status != 200:
            p.error = '语音识别服务暂时不可用，请重试'
        elif not data.get('ok') or not isinstance(text, str) or not text.strip():
            p.error = '没有识别到文字，请重试'
        elif not self.result.done():
            self.log_latency('draft')
            self.result.set_result({'ok': True, 'text': text.strip()})

    async def run(self):
        p, c = self.plugin, self.plugin.client
        pending = bytearray()
        listening = submitted = False
        encoder = None
        try:
            toggle = p.model == 'chromecast' and p.profiles[p.model]['mode'] == 'toggle'
            if not self.valid() or not await p.send('open', serial=self.serial, toggle=toggle):
                return
            if self.route == 'muse':
                mode = await p.ask_screen('voice', self)
                if mode == 'draft':
                    self.draft = True
                    await self.dictate()
                    return
                if mode != 'direct':
                    return
            while self.valid():
                chunk = await asyncio.wait_for(self.queue.get(), 2.6)
                if not self.valid():
                    return
                if chunk is not None:
                    pending.extend(chunk)
                if not listening:
                    # Ignore taps without enough audio. Never fall back to the screen microphone.
                    if len(pending) < 3200:
                        if chunk is None:
                            p.error = ('没有收到遥控器的声音，请重试'
                                       if not pending and time.monotonic() - self.started >= .6
                                       else self.short_text())
                            return
                        continue
                    if c.ptt_held or (self.route == 'muse' and not c._muse_plugin_enabled()):
                        return
                    await asyncio.wait_for(c.ptt_start(route=self.route, press_id=self.pid), 7)
                    listening = True
                    if not self.pcm_direct:
                        import numpy as np

                        from .opus import Encoder
                        encoder = Encoder(16000, 1)
                    if self.route == 'muse' and not c._muse_plugin_enabled():
                        p.error = 'Muse 已关闭，本次语音已取消'
                        return
                if not self.can_send():
                    return
                # Group 60 ms on loopback, flushing the exact tail at release.
                frame = 1920 if self.pcm_direct else 640
                if chunk is None and not self.pcm_direct:
                    pending.extend(bytes(-len(pending) % frame))
                while len(pending) >= frame or (pending and chunk is None):
                    if not self.can_send():
                        return
                    packet = (bytes(pending[:frame]) if self.pcm_direct else
                              encoder.encode(np.frombuffer(pending[:frame], '<i2')))
                    del pending[:frame]
                    send = c.hub.send_audio(packet, expected_ws=self.ws)
                    if await asyncio.wait_for(send, 1.5) is False:
                        p.error = '语音连接中断，请重试'
                        return
                if chunk is None:
                    if self.route == 'muse' and not c._muse_plugin_enabled():
                        p.error = 'Muse 已关闭，本次语音已取消'
                        return
                    if self.can_send():
                        c._suppress_followup_once = True
                        c._remote_reply = ReplyTiming(self.route, self.released)
                        await c.ptt_stop(press_id=self.pid)
                        submitted = True
                        self.log_latency('pcm' if self.pcm_direct else 'opus')
                    return
        except TimeoutError:
            p.error = '语音连接超时，请重试'
        except Exception:
            p.error = '无线麦语音发送失败'
            log.exception('remote speech failed')
        finally:
            if not self.result.done():
                self.result.set_result({'ok': False, 'error': p.error or '录入已取消'})
            if p.error and not submitted and not self.draft and self.epoch == p.epoch:
                p.tell(p.error)  # the Muse page shows the result of its own draft
            try:
                if not submitted and c._ptt_active_press_id == self.pid:
                    c._ptt_active_press_id = None
                    c.ptt_held = False
                    if not c._muse_call_active() and not c._intercom_active():
                        await c.end('remote_cancelled')
                if self.epoch == p.epoch and not self.ended:
                    await p.send('close', serial=self.serial)
            finally:
                if p.session is self:
                    p.session = None
                    p.level = 0
