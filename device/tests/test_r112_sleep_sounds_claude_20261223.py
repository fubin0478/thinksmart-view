#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-23 Claude（r112）：从 GitHub 装的大屏也有真实的自然声。

9 种自然声剪自 QQ 音乐的曲目，不能随程序分发。以前别人的大屏上这 9 种放的都是同一种合成的沙沙声，页面也不说。现在：
- 没有录音时先放合成的简易版，后台只取需要的那几分钟，在本机剪成首尾无缝的循环，好了边放边换上；
- 曲目是免费的，不用登录，也不带登录信息；取一次就存在本机，断网也能放；
- 取不到就照实说原因（连不上、没有给出、取得不完整、存储不够），过一会自动再试；
- 只有真正在跑的音乐服务才会去取，加载这个文件的测试和工具不会。

全部用假数据：不连外网（假音源在本机），不出声（声音只写进测试自己的管道），不碰在跑的服务。
"""
from __future__ import annotations

import http.server
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import wave
from unittest import mock

import numpy as np

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
DEV = HERE.parent
IN_REPO = (DEV / 'qqmusic' / 'thinksmart-qqmusic.py').is_file()
PATHS = {
    'music': ('/usr/local/bin/thinksmart-qqmusic.py', 'qqmusic/thinksmart-qqmusic.py'),
    'home': ('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py'),
    'page': ('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html'),
}
_bin = str(DEV / 'system' / 'bin') if IN_REPO else '/usr/local/bin'
if _bin not in sys.path:
    sys.path.insert(0, _bin)


def path_of(key):
    live, repo = PATHS[key]
    return DEV / repo if IN_REPO else Path(live)


_CFG = tempfile.TemporaryDirectory()


def load(key, name, env=None):
    with mock.patch.dict(os.environ, env or {}):
        spec = importlib.util.spec_from_file_location(name, str(path_of(key)))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


qq = load('music', 'ts_qqmusic_r112', {'QQMUSIC_CFG_DIR': _CFG.name})
RATE = 48000
FFMPEG = shutil.which('ffmpeg')


def track(seconds=16):
    """A 'track' that sounds different everywhere, so a piece from the wrong place would be noticed."""
    n = seconds * RATE
    t = np.arange(n) / RATE
    rng = np.random.default_rng(5)
    x = np.stack([.12 * np.sin(2 * np.pi * (180 + 9 * t) * t) + .02 * rng.standard_normal(n),
                  .12 * np.sin(2 * np.pi * (260 + 7 * t) * t) + .02 * rng.standard_normal(n)], 1)
    return np.round(x * 32767).astype('<i2')


def write_wav(path, pcm):
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())


class Source(http.server.ThreadingHTTPServer):
    """A sound server on this machine that can send parts of a file, like the one of QQ Music."""
    daemon_threads = True

    def __init__(self, data):
        super().__init__(('127.0.0.1', 0), _Handler)
        self.data, self.sent, self.mode = data, 0, 'ok'
        self.stop_at, self.closing = None, threading.Event()    # nothing is sent beyond this place
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server_address[1]}/t.wav'


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_a):
        pass

    def do_GET(self):
        srv, d = self.server, self.server.data
        if srv.mode == 'gone':
            self.send_error(404)
            return
        a, b = 0, len(d) - 1
        r = self.headers.get('Range')
        if r:
            lo, _, hi = r.split('=')[1].partition('-')
            a, b = int(lo), min(int(hi) if hi else b, b)
        self.send_response(206 if r else 200)
        self.send_header('Content-Type', 'audio/wav')
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(b - a + 1))
        if r:
            self.send_header('Content-Range', f'bytes {a}-{b}/{len(d)}')
        self.end_headers()
        try:
            end = min(b + 1, srv.stop_at or b + 1)
            for i in range(a, end, 65536):
                part = d[i:min(i + 65536, end)]
                self.wfile.write(part)
                srv.sent += len(part)
            if end <= b:
                srv.closing.wait(60)
                self.close_connection = True
        except OSError:
            self.close_connection = True


class Listener:
    """The loudspeaker of the test: takes the sound at the speed it is played and notes when it had to wait for it."""

    def __init__(self, eng):
        self.mine, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        theirs.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
        theirs.settimeout(0.6)
        self.theirs, self.pcm, self.waited, self.on = theirs, bytearray(), 0.0, True
        eng.aec_clients[theirs] = None
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        self.mine.settimeout(0.2)
        due = None
        while self.on:
            need, got = 7680, b''
            t0 = time.monotonic()
            while need and self.on:
                try:
                    b = self.mine.recv(need)
                except TimeoutError:
                    continue
                except OSError:
                    return
                if not b:
                    return
                got += b
                need -= len(b)
            self.pcm += got
            now = time.monotonic()
            if due is None:
                due = now + .12     # what a sound card keeps in hand
            elif now > due:
                self.waited = max(self.waited, now - max(due, t0))
                due = now
            due += .02
            time.sleep(max(0.0, due - .12 - now))

    def close(self):
        self.on = False
        for s in (self.mine, self.theirs):
            s.close()
        self.t.join(2)

    def last(self, seconds):
        n = int(seconds * RATE)
        return np.frombuffer(bytes(self.pcm[-n * 8:]), np.float32).reshape(-1, 2).mean(1)


def share_of(x, hz):
    """How much of the sound is one tone."""
    s = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    f = np.fft.rfftfreq(len(x), 1 / RATE)
    return float(s[np.abs(f - hz) < 12].sum() / s.sum())


def until(ok, seconds=20.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if ok():
            return True
        time.sleep(.03)
    return bool(ok())


class Base(unittest.TestCase):
    CUTS = {'rain': (3.0, 6, 1, 0.0), 'fireplace': (2.0, 4, 1, 3.0), 'forest': (1.0, 4, 1, 0.0)}

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.dir = Path(self.td.name, 'ambient')
        self.maker = qq._AmbientMaker()
        for name, value in (('AMBIENT_DIR', self.dir), ('AMBIENT_CUTS', dict(self.CUTS)), ('_ambient_maker', self.maker), ('AMBIENT_ROOM', 1 << 20)):
            p = mock.patch.object(qq, name, value)
            p.start()
            self.addCleanup(p.stop)
        # never a sound, on a screen either: what would go to the loudspeaker is thrown away
        mute = Path(self.td.name, 'pacat')
        mute.write_text('#!/bin/sh\nexec cat >/dev/null\n')
        mute.chmod(0o755)
        p = mock.patch.dict(os.environ, {'PATH': f'{self.td.name}:{os.environ.get("PATH", "")}'})
        p.start()
        self.addCleanup(p.stop)
        for name in ('_yield_airplay_audio_if_active',):
            p = mock.patch.object(qq, name, lambda *a, **k: None)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.settle)

    def settle(self):
        self.maker.stop()
        until(lambda: self.maker._thread is None, 5)

    def engine(self):
        eng = qq.QQMusicEngine()
        eng._pause_bluetooth_if_streaming = eng._send_aec_flush = lambda *a, **k: None
        eng.save_session = lambda *a, **k: None
        self.addCleanup(lambda: eng.set_ambient('off'))
        return eng

    def serve(self, seconds=16):
        p = Path(self.td.name, 't.wav')
        self.src = track(seconds)
        write_wav(p, self.src)
        srv = Source(p.read_bytes())
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.closing.set)
        q = mock.patch.object(qq, '_ambient_source', lambda preset: (srv.url, {'User-Agent': 'x', 'Referer': 'https://y.qq.com/'}))
        q.start()
        self.addCleanup(q.stop)
        return srv

    def tone(self, preset, hz, seconds=2):
        """A finished recording of one tone."""
        self.dir.mkdir(exist_ok=True)
        subprocess.run([FFMPEG, '-v', 'error', '-y', '-f', 'lavfi', '-i', f'sine=frequency={hz}:sample_rate=48000:duration={seconds}',
                        '-af', 'volume=4dB', '-ac', '2', '-sample_fmt', 's16', str(Path(self.td.name, 'x.flac'))], check=True)
        os.replace(Path(self.td.name, 'x.flac'), self.dir / f'{preset}.flac')


class RecipeTest(unittest.TestCase):
    LENGTH = {'rain': 1809, 'waves': 3623, 'forest': 769, 'stream': 463, 'night': 178, 'sleep_piano': 244, 'fireplace': 121, 'library': 149, 'singing_bowl': 152}

    def test_every_nature_sound_has_its_piece(self):
        self.assertEqual({k for k, v in qq.AMBIENT_PRESETS.items() if v['mid']}, set(qq.AMBIENT_CUTS))
        for k, (start, secs, seam, gain) in qq.AMBIENT_CUTS.items():
            self.assertLess(start + secs + seam, self.LENGTH[k], k)     # inside the track
            self.assertGreaterEqual(secs, 110, k)                       # nobody hears it come round
            self.assertTrue(3 <= seam <= 6 and -10 < gain < 20, k)

    def test_nothing_is_fetched_unless_the_service_runs(self):
        self.assertFalse(qq._ambient_maker.on)
        m = qq._AmbientMaker()
        with mock.patch.object(qq, '_ambient_source', side_effect=AssertionError('asked')):
            m.want(None, 'rain')
        self.assertIsNone(m._thread)
        self.assertEqual(m.note({'rain'}), '')
        src = path_of('music').read_text('utf-8')
        self.assertIn('_ambient_maker.on = True', src.split('async def main():', 1)[1])
        self.assertEqual(src.count('_ambient_maker.on = True'), 1)

    def test_the_address_is_asked_for_without_the_login(self):
        """The tracks are free: no cookie, no number, and only the small files even when the setting is lossless."""
        asked = []

        class Resp:
            headers = {}

            def __init__(self, obj):
                self.b = json.dumps(obj).encode()

            def read(self, *_a):
                b, self.b = self.b, b''
                return b

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def answer(req, timeout=5, **_k):
            body = json.loads(req.data)
            asked.append((body, dict(req.header_items())))
            names = body['req_0']['param']['filename']
            return Resp({'code': 0, 'req_0': {'code': 0, 'data': {'sip': ['https://dl.stream.qqmusic.qq.com/'],
                                                                  'midurlinfo': [{'filename': n, 'purl': n + '?vkey=1'} for n in names]}}})
        cfg = {'uin': '12345', 'qm_keyst': 'k', 'cookies_str': 'uin=12345; qm_keyst=k', 'quality_level': 'lossless'}
        with mock.patch.object(qq, '_safe_urlopen', answer), mock.patch.object(qq, 'load_config', lambda *a, **k: dict(cfg)), \
                mock.patch.object(qq, '_resolve_safe_ffmpeg_url', lambda u, h=None, **k: u):
            url, hdrs = qq._ambient_source('rain')
        self.assertIn('C400002hY0WV09MJBV.m4a', url)
        self.assertEqual(len(asked), 1)
        body, sent = asked[0]
        self.assertTrue(all(n[:4] in ('C400', 'M500') for n in body['req_0']['param']['filename']))
        self.assertNotIn('12345', json.dumps(body))
        self.assertFalse([h for h in sent if h.lower() == 'cookie'])
        self.assertNotIn('Cookie', hdrs)

    def test_listening_still_asks_for_the_best(self):
        asked = []

        def answer(req, timeout=5, **_k):
            asked.append(json.loads(req.data)['req_0']['param']['filename'])
            raise urllib.error.URLError('away')
        with mock.patch.object(qq, '_safe_urlopen', answer), mock.patch.object(qq, 'load_config', lambda *a, **k: {'quality_level': 'lossless'}):
            qq.resolve_qq_vkey('abc')
        self.assertEqual([n[:4] for n in asked[0]], ['F000', 'M800', 'C400', 'M500'])


@unittest.skipUnless(FFMPEG, 'needs ffmpeg')
class MakeTest(Base):
    def test_the_piece_becomes_a_loop_without_a_seam(self):
        srv = self.serve(seconds=60)
        srv.stop_at = 14 * RATE * 4             # the piece ends at 10 s: only the piece is read, not the whole track
        self.maker.on = True
        self.assertEqual(self.maker._make('rain'), '')
        f = self.dir / 'rain.flac'
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ['rain.flac'])       # nothing half done stays
        self.assertEqual(qq._flac_frames(f), 6 * RATE)
        self.assertEqual(f.read_bytes()[8:12], (4608).to_bytes(2, 'big') * 2)      # whole blocks: small, and light to play
        raw = subprocess.run([FFMPEG, '-v', 'error', '-i', str(f), '-f', 's16le', 'pipe:1'], stdout=subprocess.PIPE, check=True).stdout
        out = np.frombuffer(raw, '<i2').reshape(-1, 2) / 32768
        src = self.src / 32768
        a, n, x = 3 * RATE, 6 * RATE, RATE
        self.assertLess(np.abs(out[:n - x] - src[a + x:a + n]).max(), .002)     # the piece itself, from the right place
        t = (np.arange(x) + .5)[:, None] / x * np.pi / 2
        self.assertLess(np.abs(out[n - x:] - (src[a + n:a + n + x] * np.cos(t) + src[a:a + x] * np.sin(t))).max(), .003)
        step = np.abs(np.diff(out, axis=0))
        self.assertLessEqual(np.abs(out[0] - out[-1]).max(), step.max())       # the end runs on into the beginning

    def test_loud_peaks_are_held_and_the_length_stays(self):
        self.serve()
        qq.AMBIENT_CUTS['rain'] = (3.0, 6, 1, 24.0)
        self.assertEqual(self.maker._make('rain'), '')
        raw = subprocess.run([FFMPEG, '-v', 'error', '-i', str(self.dir / 'rain.flac'), '-f', 's16le', 'pipe:1'], stdout=subprocess.PIPE, check=True).stdout
        out = np.frombuffer(raw, '<i2') / 32768
        self.assertEqual(len(out), 12 * RATE)
        self.assertLess(np.abs(out).max(), .86)

    def test_what_did_not_work_is_said_and_leaves_nothing(self):
        srv = self.serve()
        for mode, cut, why in (('gone', (3.0, 6, 1, 0.0), '没有取完整'), ('ok', (12.0, 6, 1, 0.0), '没有取完整')):      # the track is too short
            srv.mode = mode
            qq.AMBIENT_CUTS['rain'] = cut
            self.assertIn(why, self.maker._make('rain'))
            self.assertEqual(list(self.dir.iterdir()), [])
        with mock.patch.object(qq, 'AMBIENT_ROOM', 1 << 60):
            self.assertIn('存储空间不够', self.maker._make('rain'))
        with mock.patch.object(qq, '_ambient_source', lambda p: None):
            self.assertIn('没有给出', self.maker._make('rain'))
        silent = Path(self.td.name, 's.wav')
        write_wav(silent, np.zeros((16 * RATE, 2), '<i2'))
        srv.mode, srv.data = 'ok', silent.read_bytes()
        qq.AMBIENT_CUTS['rain'] = (3.0, 6, 1, 0.0)
        self.assertIn('没有取完整', self.maker._make('rain'))         # silence is not a recording
        self.assertIsNone(qq._ambient_file_for('rain'))

    def test_the_network_is_away(self):
        def away(*_a, **_k):
            raise urllib.error.URLError('Network is unreachable')
        with mock.patch.object(qq, '_safe_urlopen', away), mock.patch.object(qq, 'load_config', lambda *a, **k: {}):
            why = self.maker._make('rain')
        self.assertIn('连不上 QQ 音乐', why)


@unittest.skipUnless(FFMPEG, 'needs ffmpeg')
class PlayTest(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(qq._AmbientJoin, 'BLOCKS', 25)
        p.start()
        self.addCleanup(p.stop)
        self.decoders = []
        real = qq._ambient_decoder

        def decoder(path):
            self.decoders.append(real(path))
            return self.decoders[-1]
        p = mock.patch.object(qq, '_ambient_decoder', decoder)
        p.start()
        self.addCleanup(p.stop)

    def listen(self, eng):
        ear = Listener(eng)
        self.addCleanup(lambda: (eng.set_ambient('off'), ear.close()))      # the listener leaves last
        return ear

    def pub(self, eng):
        with eng._lock:
            return eng._ambient_public_locked()

    def test_the_recording_takes_over_while_it_plays(self):
        """From the press on the page to the real sound: nothing restarts, the sound never stops, the line goes away."""
        self.serve()
        self.maker.on = True
        eng = self.engine()
        ear = self.listen(eng)
        res = eng.set_ambient('rain')
        self.assertTrue(res['ok'])
        self.assertIn('真实录音取到后自动换上', res['ambient']['note'])
        self.assertEqual(res['ambient']['desc'], res['ambient']['note'])       # the music page shows the description
        gen, seq = eng._gen, eng.ambient_seq
        self.assertTrue(until(lambda: 'note' not in self.pub(eng)), self.maker._fails)
        self.assertTrue(until(lambda: self.maker._thread is None, 3))
        time.sleep(.6)
        self.assertEqual((eng._gen, eng.ambient_seq, eng.ambient_preset), (gen, seq, 'rain'))
        self.assertEqual(self.pub(eng)['desc'], qq.AMBIENT_PRESETS['rain']['desc'])
        self.assertIsNotNone(eng._proc)
        self.assertIsNone(eng._ambient_buf)
        self.assertLess(ear.waited, .5)
        x = np.frombuffer(bytes(ear.pcm), np.float32).reshape(-1, 960 * 2)
        loud = np.sqrt((x[45:] ** 2).mean(1))
        self.assertGreater(loud.min(), .3 * np.median(loud))    # no hole anywhere, the change included

    def test_both_layers_change_over(self):
        self.maker.on = True
        eng = self.engine()
        ear = self.listen(eng)
        with mock.patch.object(self.maker, 'want') as want:
            eng.set_ambient('rain', layer='fireplace', layer_gain=.5)
            self.assertEqual(want.call_args[0][1:], ('rain', 'fireplace'))     # the main sound first
            self.assertTrue(until(lambda: len(ear.pcm) > 60 * 7680))
            before = ear.last(.5)
            self.assertLess(share_of(before, 440) + share_of(before, 1500), .1)
            self.tone('rain', 440)
            self.assertTrue(until(lambda: eng._ambient_plain == {'fireplace'}))
            self.assertIn('note', self.pub(eng))                # one of the two is still the simple one
            self.tone('fireplace', 1500)
            self.assertTrue(until(lambda: not eng._ambient_plain))
            time.sleep(.7)
        now = ear.last(.5)
        self.assertGreater(share_of(now, 440), .6)
        self.assertGreater(share_of(now, 1500), .1)
        self.assertGreater(share_of(now, 440) + share_of(now, 1500), .97)
        self.assertNotIn('note', self.pub(eng))
        self.assertLess(ear.waited, .5)

    def test_a_second_layer_over_a_generated_noise(self):
        self.maker.on = True
        eng = self.engine()
        ear = self.listen(eng)
        with mock.patch.object(self.maker, 'want') as want:
            eng.set_ambient('white_noise', layer='rain', layer_gain=1.0)
            self.assertEqual(want.call_args[0][1:], ('rain',))  # the noises are made here anyway
            self.tone('rain', 440)
            self.assertTrue(until(lambda: not eng._ambient_plain))
            time.sleep(.5)
        self.assertGreater(share_of(ear.last(.4), 440), .3)

    def test_stopping_in_the_middle_leaves_nothing_running(self):
        self.maker.on = True
        with mock.patch.object(self.maker, 'want'):
            for wait in (lambda e: self.decoders, lambda e: self.decoders and e._proc is not None):
                self.decoders.clear()
                with mock.patch.object(qq._AmbientJoin, 'BLOCKS', 400):
                    eng = self.engine()
                    ear = Listener(eng)
                    eng.set_ambient('rain')
                    self.tone('rain', 440)
                    self.assertTrue(until(lambda: wait(eng)))
                    eng.set_ambient('off')
                    self.assertTrue(until(lambda: all(p.poll() is not None for p in self.decoders), 5))
                    ear.close()
                shutil.rmtree(self.dir)

    def test_a_broken_file_goes_back_to_the_simple_sound(self):
        self.maker.on = True
        eng = self.engine()
        ear = self.listen(eng)
        with mock.patch.object(self.maker, 'want'):
            eng.set_ambient('rain')
            self.dir.mkdir(exist_ok=True)
            (self.dir / 'rain.flac').write_bytes(b'nonsense' * 4000)
            self.assertTrue(until(lambda: self.decoders and self.decoders[0].poll() is not None))
            time.sleep(1.0)
            n = len(ear.pcm)
            time.sleep(.6)
        self.assertGreater(len(ear.pcm), n + 10 * 7680)         # it goes on
        self.assertEqual(eng.ambient_preset, 'rain')

    def test_it_is_tried_again_while_people_listen(self):
        self.maker.on = True
        eng = self.engine()
        self.listen(eng)
        src = {'ok': False}
        srv = self.serve()
        good = qq._ambient_source
        with mock.patch.object(qq, '_ambient_source', lambda p: good(p) if src['ok'] else None), mock.patch.object(qq, 'AMBIENT_RETRY', .5):
            eng.set_ambient('rain')
            self.assertTrue(until(lambda: '没有给出' in (self.pub(eng).get('note') or '')))
            self.assertEqual(srv.sent, 0)
            src['ok'] = True
            time.sleep(.6)
            self.maker._kick.set()                              # in life: a look every ten seconds
            self.assertTrue(until(lambda: 'note' not in self.pub(eng)))

    def test_nobody_listens_any_more(self):
        """A sound that failed is not chased for ever: the thread ends with the sound."""
        self.maker.on = True
        eng = self.engine()
        self.listen(eng)
        with mock.patch.object(qq, '_ambient_source', lambda p: None):
            eng.set_ambient('rain')
            self.assertTrue(until(lambda: 'rain' in self.maker._fails))
            self.assertIsNotNone(self.maker._thread)
            eng.set_ambient('off')
            self.maker._kick.set()
            self.assertTrue(until(lambda: self.maker._thread is None, 5))


class MorningTest(Base):
    def test_the_wake_up_sound_is_ready_before_the_morning(self):
        for wake, wanted in ((True, 1), (None, 1), (False, 0)):
            eng = self.engine()
            eng._sleep_state = {} if wake is None else {'wake': wake}
            eng._reload_sleep_state_if_changed_locked = lambda *a, **k: False
            eng.set_volume = lambda *a, **k: 25
            eng.set_ambient = lambda *a, **k: {'ok': True, 'ambient': {'preset': 'rain'}}
            with mock.patch.object(qq, '_write_sleep_state', lambda *a, **k: None), mock.patch.object(self.maker, 'want') as want:
                res = eng.sleep_session_start(sound={'kind': 'ambient', 'preset': 'rain'}, minutes=30)
            self.assertTrue(res.get('ok'), res)
            self.assertEqual([c[0][1:] for c in want.call_args_list], [(qq.SLEEP_WAKE_SOUND,)] * wanted)


class PagesTest(unittest.TestCase):
    def test_the_home_page_hears_about_it(self):
        home = load('home', 'ts_home_r112')
        amb = {'preset': 'rain', 'name': '窗外细雨', 'layer_gain': .4, 'seq': 3}
        self.assertNotIn('note', home._amb_public(amb))
        self.assertEqual(home._amb_public({**amb, 'note': '简易版：连不上'})['note'], '简易版：连不上')
        page = path_of('page').read_text('utf-8')
        self.assertIn('if (ambNote) toast(ambNote', page)       # said once, wherever the sound was started
        self.assertGreaterEqual(page.count('简易版'), 3)          # and next to the name of the sound


if __name__ == '__main__':
    unittest.main()
