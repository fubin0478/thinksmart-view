"""Optional wireless mic plugin. The local admin interface never accepts or returns audio."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import re
import secrets
import tempfile
import time
from pathlib import Path

log = logging.getLogger(__name__)
ADDRESS = re.compile(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}')
KEY_NAMES = {'voice': '语音', 'power': '电源', 'tv': '电视', 'ok': '确定',
             'up': '上', 'down': '下', 'left': '左', 'right': '右', 'home': '主页',
             'back': '返回', 'menu': '菜单', 'vol_up': '音量 +', 'vol_down': '音量 −'}
DEFAULTS = {'voice': 'xiaozhi', 'power': 'screen', 'tv': 'music', 'ok': 'confirm',
            'up': 'prev', 'down': 'next', 'left': 'left', 'right': 'right', 'home': 'home',
            'back': 'erase', 'menu': 'muse_home', 'vol_up': 'louder', 'vol_down': 'quieter'}
ACTIONS = {'xiaozhi': '按住说话 · 小智', 'muse': '按住说话 · Muse',
           'muse_home': '打开 Muse 主页', 'erase': 'Muse 删除一个字',
           'confirm': '播放暂停 / Muse 发送', 'left': '快退 10 秒 / 光标左移', 'right': '快进 10 秒 / 光标右移',
           'louder': '增加音量', 'quieter': '降低音量', 'play': '播放 / 暂停',
           'prev': '上一首', 'next': '下一首', 'music': '打开音乐', 'home': '返回主页',
           'settings': '打开设置', 'screen': '亮屏 / 息屏', 'end': '结束对话', 'none': '禁用'}
VOICE = ('xiaozhi', 'muse')
SELECT_SECONDS = 12
ASSISTANTS = {'xiaozhi': '小智', 'muse': 'Muse'}
CONTEXT_KEYS = {'erase': None, 'confirm': 'play', 'left': 'rewind', 'right': 'forward'}


def valid_key(key):
    return isinstance(key, str) and (key in KEY_NAMES or key == 'play' or (
        re.fullmatch(r'key_[1-9][0-9]{0,2}', key) and int(key[4:]) <= 767))


def mapping(values):
    if not isinstance(values, dict) or len(values) > 32:
        raise ValueError('按键配置无效')
    for key, action in values.items():
        if not valid_key(key) or not isinstance(action, str) or action not in ACTIONS:
            raise ValueError('未知的按键或操作')
    return {**DEFAULTS, **values}


def load(path):
    try:
        if path.is_symlink() or path.stat().st_size > 8192:
            raise ValueError
        data = json.loads(path.read_bytes())
        addr = data.get('address', '')
        return addr if ADDRESS.fullmatch(addr) else '', mapping(data.get('keys', {}))
    except (ValueError, TypeError, OSError, AttributeError):
        return '', DEFAULTS.copy()


def save(path, address, keys):
    path.parent.mkdir(exist_ok=True, parents=True)
    fd, tmp = tempfile.mkstemp(prefix='.remote-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump({'address': address, 'keys': keys}, f)
            f.flush()
            os.fsync(f.fileno())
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
        self.address, self.keys = load(path)
        self.epoch = 0
        self.status = {}
        self.error = self.last_key = ''
        self.sequence = self.learning = self.level = 0
        self.session = None
        self.lock = asyncio.Lock()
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
                    'keys': self.keys, 'defaults': DEFAULTS, 'actions': ACTIONS, 'labels': KEY_NAMES,
                    'key': self.last_key, 'sequence': self.sequence, 'level': self.level, 'recording': self.capturing,
                    'learning': max(0, math.ceil(self.learning - time.monotonic())),
                    'selected': self.selection if left else '', 'select_seconds': left,
                    'state': self.status, 'error': self.error or self.status.get('error', '')}

    def mic_allowed(self):
        c = self.client
        return (bool(getattr(c.keys, 'mic_on', False)) and
                not c._intercom_active() and not c._muse_call_active())

    def clear_selection(self):
        self.selection = ''
        self.select_until = 0

    def select_once(self, action):
        # RC003 acknowledges MIC_OPEN on other keys, but only its physical
        # voice button supplies samples. Never substitute the screen microphone.
        c = self.client
        if self.keys.get('voice') not in VOICE:
            self.error = '请先把语音键设为按住说话'
            c.events.publish('toast', {'kind': 'info', 'text': self.error})
            return
        self.selection = action
        self.select_until = time.monotonic() + SELECT_SECONDS
        c.screen.dim(False)
        c.screen.poke()
        c.events.publish('toast', {'kind': 'info', 'text':
            f'下一句用 {ASSISTANTS[action]}，请在 {SELECT_SECONDS} 秒内按住语音键'})

    async def send(self, action, **values):
        return await self.client.bt._send(dict(cmd='remote', action=action, epoch=self.epoch, **values))

    async def configure(self):
        self.epoch += 1
        self.offline()
        return await self.send('configure', enabled=self.enabled, address=self.address)

    def sync(self, enabled):
        if self.enabled != enabled:
            self.enabled = enabled
            self.offline()
            asyncio.create_task(self.configure())

    def offline(self):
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
                keys = mapping(body.get('keys'))
                if self.capturing:
                    raise ValueError('请先松开语音键')
                save(self.path, self.address, keys)
                self.keys = keys
                self.clear_selection()
                self.repeats.clear()
            elif not self.enabled:
                raise ValueError('请先开启无线麦插件')
            elif action == 'learn':
                if self.capturing or not self.status.get('ready'):
                    raise ValueError('遥控器尚未就绪或正在说话')
                self.repeats.clear()
                self.clear_selection()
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
                self.address = address
                try:
                    save(self.path, address, self.keys)
                except OSError:
                    self.error = '蓝牙绑定状态未能写入设备'
        elif event == 'error':
            self.clear_selection()
            self.error = msg['error']
            if self.session:
                self.session.cancel()
        elif not self.address or not self.status.get('ready'):
            return
        elif event == 'key':
            key = msg['key']
            if not valid_key(key):
                return
            repeat = msg.get('repeat', False)
            if not repeat:
                self.repeats.pop(key, None)
                self.last_key, self.sequence = key, self.sequence + 1
                self.error = ''
            if time.monotonic() < self.learning:
                return  # keep suppressing repeats and other keys during the test
            action = self.keys.get(key, 'none')
            if not repeat:
                if (key == 'voice' and action in VOICE and self.selection
                        and time.monotonic() < self.select_until):
                    action = self.selection
                self.clear_selection()
            if repeat:
                if key not in self.repeats or self.repeats[key] != msg.get('serial'):
                    return
            elif action in ('louder', 'quieter'):
                self.repeats[key] = msg['serial']
            if action in VOICE:
                if self.capturing or self.client.ptt_held:
                    return
                if not self.mic_allowed():
                    self.error = '麦克风已关闭或正在通话'
                    return
                if action == 'muse' and not self.client._muse_plugin_enabled():
                    self.error = '请先开启 Muse 插件'
                    self.client.events.publish('toast', {'kind': 'info', 'text': self.error})
                    return
                if key != 'voice':
                    self.select_once(action)
                    return
                self.session = Press(self, msg['serial'], action)
                self.session.task = asyncio.create_task(self.session.run())
            elif action in CONTEXT_KEYS:
                # Serialize quick taps so left, erase and confirm stay in order.
                if not self.capturing or action != 'confirm':
                    asyncio.create_task(self.context_key(action, self.epoch))
            elif action != 'none' and action not in self.actions:
                self.actions.add(action)
                asyncio.create_task(self.perform(action, repeat, self.epoch))
        elif self.session and msg.get('serial') == self.session.serial:
            if event == 'audio':
                self.session.feed(base64.b64decode(msg['pcm'], validate=True))
            elif event == 'end':
                if msg.get('submit'):
                    self.session.feed(None, released=msg.get('released'))
                else:
                    self.session.cancel()

    async def ask_screen(self, key, press=None):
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
            self.client.screen.poke()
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
                self.error = '通话期间仅可控制音量'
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
                    self.error = '请先开启 Muse 插件'
                    c.events.publish('toast', {'kind': 'info', 'text': self.error})
                    return
                c.navigate_screen('muse' if action == 'muse_home' else action)
            elif action in ('play', 'next', 'prev', 'rewind', 'forward'):
                import aiohttp
                url = 'http://127.0.0.1:8091/api/music/'
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as s:
                    command = action
                    if action == 'play':
                        async with s.get(url + 'status?lite=1') as res:
                            info = await res.json()
                            command = 'pause' if info.get('playing') and not info.get('paused') else 'resume'
                    async with s.post(url + 'control', json={'action': command}) as res:
                        if res.status != 200 or not (await res.json()).get('ok'):
                            self.error = '当前无法调整播放进度' if action in ('rewind', 'forward') else '音乐操作未完成'
                            c.events.publish('toast', {'kind': 'info', 'text': self.error})
        except Exception:
            self.error = '按键操作未完成'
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
        self.queue = asyncio.Queue(maxsize=240)
        self.result = asyncio.get_running_loop().create_future()
        self.cancelled = self.ended = False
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
        if self.queue.full() or not self.plugin.mic_allowed():
            self.cancel()
            return
        if pcm is None:
            now = time.monotonic()
            self.released = (released if type(released) in (int, float) and
                             self.started <= released <= now else now)
        else:
            if not pcm or len(pcm) % 2 or len(pcm) > 4096:
                self.cancel()
                return
            self.audio_bytes += len(pcm)
            if self.audio_bytes > 16000 * 2 * 30:
                self.plugin.error = '每次最多录入 30 秒，请分段说'
                self.cancel()
                return
            self.first_audio = self.first_audio or time.monotonic()
            import audioop
            self.plugin.level = min(100, audioop.max(pcm, 2) // 150)
        self.ended = pcm is None
        self.queue.put_nowait(pcm)

    def log_latency(self, path):
        if self.released and self.first_audio:
            log.info('remote_mic %s first_ms=%.0f audio_ms=%.0f release_ms=%.0f', path,
                     (self.first_audio - self.started) * 1000, self.audio_bytes / 32,
                     (time.monotonic() - self.released) * 1000)

    def cancel(self):
        self.cancelled = True
        if not self.result.done():
            self.result.set_result({'ok': False, 'error': '录入已取消'})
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
            p.error = '说话时间太短，请重试'
            return
        p.level = 0
        # The hub's ASR-only endpoint never starts a chat turn or a local action.
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=16)) as s,
            s.post('http://127.0.0.1:16688/kiosk/asr', data=pcm,
                   headers={'Content-Type': 'audio/pcm;rate=16000', 'X-Remote-Draft': '1'}) as response,
        ):
            data = await response.json() if response.status == 200 else {}
        if self.cancelled or self.epoch != p.epoch or not p.mic_allowed() or not c._muse_plugin_enabled():
            return
        text = data.get('text')
        if not data.get('ok') or not isinstance(text, str) or not text.strip():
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
            if not self.valid() or not await p.send('open', serial=self.serial):
                return
            if self.route == 'muse':
                mode = await p.ask_screen('voice', self)
                if mode == 'draft':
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
                            if not pending and time.monotonic() - self.started >= .6:
                                p.error = '未收到遥控器音频，请检查连接或改用语音键'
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
