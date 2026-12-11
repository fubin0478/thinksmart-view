#!/opt/thinksmart-addons/venv/bin/python
"""Regression tests for NAS (Subsonic / fnOS Music / SMB) streaming stability and Radio isolation."""
import asyncio
import http.server
import importlib.util
import inspect
import io
import os
import pathlib
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_DEVICE = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = next(
    p for p in (pathlib.Path('/usr/local/bin'), REPO_DEVICE / 'system' / 'bin')
    if (p / 'thinksmart_smb_music.py').is_file()
)
QQ_PY = next(
    p for p in (pathlib.Path('/usr/local/bin/thinksmart-qqmusic.py'), REPO_DEVICE / 'qqmusic' / 'thinksmart-qqmusic.py')
    if p.is_file()
)
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import thinksmart_fnmusic as fnm
import thinksmart_smb_music as smbm
import thinksmart_subsonic as ss


def _load_qqm(cfg_dir: pathlib.Path, mod_name: str):
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        raise unittest.SkipTest('aiohttp not installed in this python environment')
    spec = importlib.util.spec_from_file_location(mod_name, str(QQ_PY))
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {'QQMUSIC_CFG_DIR': str(cfg_dir)}):
        spec.loader.exec_module(mod)
    return mod


def _cancel_engine_timers(qqm):
    dt = getattr(qqm.engine, '_defer_save_timer', None)
    if dt is not None:
        dt.cancel()


def _build_flac_blob(sample_rate: int = 44100, total_samples: int = 44100 * 185, payload_len: int = 4096) -> bytes:
    """Build valid FLAC signature + 34-byte STREAMINFO block."""
    # Bytes 10..17: 20-bit sr, 3-bit ch-1 (1), 5-bit bps-1 (15), 36-bit total_samples
    packed = ((sample_rate & 0xFFFFF) << 44) | (1 << 41) | (15 << 36) | (total_samples & 0xFFFFFFFFF)
    sinfo = struct.pack('>HH3s3sQ16s', 4096, 4096, b'\x00\x01\x00', b'\x00\x08\x00', packed, b'\x00' * 16)
    assert len(sinfo) == 34
    hdr = b'fLaC' + bytes([0x80]) + (34).to_bytes(3, 'big') + sinfo
    return hdr + b'\xff\xf8' + b'\x55' * max(0, payload_len - len(hdr) - 2)


def _build_wav_blob(sample_rate: int = 48000, duration_s: int = 123) -> bytes:
    byte_rate = sample_rate * 2 * 2
    data_sz = byte_rate * duration_s
    fmt_chunk = struct.pack('<HHIIHH', 1, 2, sample_rate, byte_rate, 4, 16)
    return (
        b'RIFF'
        + struct.pack('<I', 36 + data_sz)
        + b'WAVE'
        + b'fmt '
        + struct.pack('<I', len(fmt_chunk))
        + fmt_chunk
        + b'data'
        + struct.pack('<I', data_sz)
        + b'\x00' * 128
    )


def _build_mp4_blob(timescale: int = 44100, duration_s: int = 211) -> bytes:
    ftyp = struct.pack('>I4s4sI', 16, b'ftyp', b'M4A ', 0)
    mvhd_body = bytearray(96)
    mvhd_body[0] = 0  # version 0
    struct.pack_into('>II', mvhd_body, 12, timescale, timescale * duration_s)
    mvhd = struct.pack('>I4s', 8 + len(mvhd_body), b'mvhd') + bytes(mvhd_body)
    moov = struct.pack('>I4s', 8 + len(mvhd), b'moov') + mvhd
    return ftyp + moov + b'\x00' * 64


def _build_mp3_xing_blob(frames: int = 7650) -> bytes:
    # MPEG1 Layer 3, 128 kbps (br_idx=9), 44100 Hz (sr_idx=0), stereo (chan_mode=0)
    # 7650 * 1152 / 44100 = 199.8367s -> round 200s
    hdr = bytes([0xFF, 0xFB, 0x90, 0x00])
    side_info = b'\x00' * 32
    xing = b'Xing' + struct.pack('>II', 0x1, frames) + b'\x00' * 64
    return b'ID3\x03\x00\x00\x00\x00\x00\x0a' + b'\x00' * 10 + hdr + side_info + xing


def _build_mp3_cbr_blob(kbps: int = 128, duration_s: int = 150) -> tuple[bytes, int]:
    # MPEG1 Layer 3 128kbps (br_idx=9), 44100Hz (sr_idx=0), no padding -> frame_len = 417 bytes
    hdr = bytes([0xFF, 0xFB, 0x90, 0x00])
    frame = hdr + b'\x00' * (417 - 4)
    sample = frame * 12
    total_bytes = duration_s * (kbps * 1000 // 8)
    return sample, total_bytes


class SmbPoolIsolationAndRecoveryTests(unittest.TestCase):
    def tearDown(self):
        ss.clear_caches()

    def test_meta_failure_or_credit_shortage_never_disconnects_active_stream_pool(self):
        ss.clear_caches()
        disconnect_calls = []

        class FakeStat:
            def __init__(self, is_dir, size=4096):
                self.st_mode = (stat.S_IFDIR if is_dir else stat.S_IFREG) | 0o644
                self.st_size = size
                self.st_ino = 1

        class FakeEntry:
            def __init__(self, name, is_dir, size=4096):
                self.name = name
                self._dir = is_dir
                self._size = size
                self.smb_info = type('Info', (), {'file_attributes': 0, 'file_id': 1, 'end_of_file': size})()

            def is_dir(self, follow_symlinks=False):
                return self._dir

            def stat(self, follow_symlinks=False):
                return FakeStat(self._dir, self._size)

        class FakeSmb:
            meta_credit_fail = False
            meta_drop = False
            ping_calls = 0

            class ClientConfig:
                def __init__(self, **_kw):
                    pass

            @staticmethod
            def reset_connection_cache(fail_on_error=False, connection_cache=None):
                disconnect_calls.append(connection_cache)

            @staticmethod
            def register_session(host, **kwargs):
                cache = kwargs['connection_cache']
                if 'session' not in cache:
                    cache['session'] = object()
                return type('Sess', (), {'signing_key': b'1' * 16, 'tree_connect_table': {}})()

            @staticmethod
            def stat(unc, **kw):
                FakeSmb.ping_calls += 1
                return FakeStat(True)

            @staticmethod
            def scandir(unc, **kw):
                cache = kw.get('connection_cache')
                if FakeSmb.meta_credit_fail:
                    FakeSmb.meta_credit_fail = False
                    raise Exception('Request requires 1 credits but only 0 credits are available')
                if FakeSmb.meta_drop:
                    FakeSmb.meta_drop = False
                    raise ConnectionResetError('socket was closed')
                assert cache is not None
                return [FakeEntry('Song.flac', False, 1024)]

            @staticmethod
            def open_file(unc, **kw):
                assert kw.get('buffering') == 262144
                return io.BytesIO(b'fLaC' + b'\x00' * 1020)

        cfg = {'enabled': True, 'protocol': 'smb', 'name': 'NAS', 'url': 'smb://192.168.50.190/music', 'username': 'u', 'subsonic_password': 'p'}
        with mock.patch.object(smbm, '_import_smbclient', return_value=FakeSmb), \
             mock.patch.object(ss, '_is_allowed_subsonic_host', return_value=True), \
             mock.patch.object(ss, '_is_forbidden_ip', return_value=False):
            # ping() keeps _POOLS empty
            pg = smbm.ping(cfg)
            self.assertTrue(pg['ok'])
            self.assertEqual(len(smbm._POOLS), 0)
            disconnect_calls.clear()

            # Build index via meta pool, then open active audio stream via stream pool
            pls, err = smbm.get_playlists(cfg)
            self.assertIsNone(err)
            self.assertTrue(pls)
            trks, _ = smbm.get_playlist_tracks_checked(cfg, pls[0]['id'])
            stream = smbm.open_stream(cfg, trks[0]['subsonic_id'])

            sig = smbm._cfg_sig(cfg)
            self.assertIn((sig, 'meta'), smbm._POOLS)
            self.assertIn((sig, 'stream'), smbm._POOLS)
            stream_pool = smbm._POOLS[(sig, 'stream')]
            self.assertEqual(stream_pool.users, 1)
            self.assertEqual(smbm._ACTIVE_STREAMS, 1)

            # 1) Credit exhaustion on meta retries cleanly without dropping even meta pool
            FakeSmb.meta_credit_fail = True
            _dirs, songs, _pics, _lrcs = smbm._read_dir(cfg, '', 5.0)
            self.assertEqual(len(songs), 1)
            self.assertEqual(disconnect_calls, [])

            # 2) Lost connection on meta drops meta cache, NEVER touches stream pool!
            FakeSmb.meta_drop = True
            smbm._read_dir(cfg, '', 5.0)
            self.assertEqual(len(disconnect_calls), 1)
            self.assertIsNot(disconnect_calls[0], stream_pool.cache)
            self.assertIs(smbm._POOLS.get((sig, 'stream')), stream_pool)
            self.assertFalse(stream_pool.retired)

            # 3) Direct _drop_pool on an active stream pool marks retired and defers disconnect until close()
            disconnect_calls.clear()
            smbm._drop_pool(cfg, stream_pool, FakeSmb, channel='stream')
            self.assertTrue(stream_pool.retired)
            self.assertEqual(disconnect_calls, [])

            stream.close()
            self.assertEqual(stream_pool.users, 0)
            self.assertEqual(smbm._ACTIVE_STREAMS, 0)
            self.assertEqual(len(disconnect_calls), 1)

    def test_stream_broken_pool_eviction_reopen_and_fast_abort(self):
        ss.clear_caches()
        opened_conns = []
        closed_caches = []
        payload = _build_flac_blob(payload_len=4096)

        class DropOnceFile:
            def __init__(self, cache, pos=0):
                self._cache = cache
                self._pos = pos

            def seek(self, off, whence=os.SEEK_SET):
                if whence == os.SEEK_END:
                    self._pos = len(payload)
                elif whence == os.SEEK_CUR:
                    self._pos += off
                else:
                    self._pos = off
                return self._pos

            def tell(self):
                return self._pos

            def read(self, n=-1):
                # Simulate mid-stream connection drop on conn #1 after first 1024 bytes
                if self._cache['id'] == 1 and self._pos >= 1024:
                    raise TimeoutError('Connection timeout')
                data = payload[self._pos:self._pos + n]
                self._pos += len(data)
                return data

            def close(self):
                pass

        class FakeSmb:
            class ClientConfig:
                def __init__(self, **_kw):
                    pass

            @staticmethod
            def reset_connection_cache(fail_on_error=False, connection_cache=None):
                closed_caches.append(connection_cache.get('id'))

            @staticmethod
            def scandir(unc, **kw):
                ent = type('E', (), {
                    'name': 'a.flac',
                    'smb_info': type('I', (), {'file_attributes': 0, 'file_id': 1, 'end_of_file': len(payload)})(),
                    'is_dir': lambda self, follow_symlinks=False: False,
                })()
                return [ent]

            @staticmethod
            def open_file(unc, **kw):
                cache = kw['connection_cache']
                if 'id' not in cache:
                    cache['id'] = len(opened_conns) + 1
                    opened_conns.append(cache['id'])
                return DropOnceFile(cache)

        cfg = {'enabled': True, 'protocol': 'smb', 'name': 'NAS', 'url': 'smb://192.168.50.190/music'}
        with mock.patch.object(smbm, '_import_smbclient', return_value=FakeSmb), \
             mock.patch.object(ss, '_is_allowed_subsonic_host', return_value=True), \
             mock.patch.object(ss, '_is_forbidden_ip', return_value=False):
            trks, _ = smbm.get_playlist_tracks_checked(cfg, 'smb:newest')
            resp = smbm.open_stream(cfg, trks[0]['subsonic_id'])
            # Trigger drop on conn 1 -> should evict dead conn 1, reopen on fresh conn 2, resume exact bytes!
            with mock.patch.object(resp._close_ev, 'wait', return_value=False):
                first = resp.read(1024)
                rest = bytearray()
                while True:
                    c = resp.read(1024)
                    if not c:
                        break
                    rest.extend(c)
            self.assertEqual(first + bytes(rest), payload)
            self.assertGreaterEqual(opened_conns[-1], 2)
            self.assertIn(1, closed_caches)
            resp.close()

            # abort() immediately wakes & terminates read()
            resp2 = smbm.open_stream(cfg, trks[0]['subsonic_id'])
            t0 = time.monotonic()
            resp2.abort()
            self.assertEqual(resp2.read(1024), b'')
            self.assertLess(time.monotonic() - t0, 0.2)


class HeaderParserAndCapsTests(unittest.TestCase):
    def test_pure_python_header_duration_parser(self):
        with tempfile.TemporaryDirectory() as td:
            qqm = _load_qqm(pathlib.Path(td), 'ts_qq_r54_hdr')
            try:
                self.assertEqual(qqm._parse_audio_header_duration(_build_flac_blob(44100, 44100 * 185)), 185)
                self.assertEqual(qqm._parse_audio_header_duration(_build_wav_blob(48000, 123)), 123)
                self.assertEqual(qqm._parse_audio_header_duration(_build_mp4_blob(44100, 211)), 211)
                self.assertEqual(qqm._parse_audio_header_duration(_build_mp3_xing_blob(7650)), 200)
                cbr_buf, cbr_total = _build_mp3_cbr_blob(128, 150)
                self.assertEqual(qqm._parse_audio_header_duration(cbr_buf, total_bytes=cbr_total), 150)
                # Malformed/short inputs never raise and return 0
                for bad in (b'', b'junk', b'fLaC\x80\x00\x00\x02\x00', b'ID3\xff\xff\xff\xff', b'RIFF\x00\x00\x00\x00WAVE'):
                    self.assertEqual(qqm._parse_audio_header_duration(bad), 0)
            finally:
                _cancel_engine_timers(qqm)

    def test_cover_memory_caps_and_ffmpeg_flags(self):
        self.assertLessEqual(smbm._MAX_COVER_BYTES, 6 * 1024 * 1024)
        self.assertLessEqual(smbm._COVER_CACHE_BYTES, 4 * 1024 * 1024)
        self.assertLessEqual(ss._COVER_CACHE_BYTES, 4 * 1024 * 1024)
        self.assertLessEqual(fnm._COVER_CACHE_BYTES, 4 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as td:
            qqm = _load_qqm(pathlib.Path(td), 'ts_qq_r54_flags')
            try:
                dec_src = inspect.getsource(qqm.QQMusicEngine._decode_worker)
                # Both NAS and Radio/QQ include reconnect_on_network_error, and live keeps nobuffer
                self.assertGreaterEqual(dec_src.count('reconnect_on_network_error'), 2)
                self.assertIn('nobuffer', dec_src)
                app_src = inspect.getsource(qqm.make_app)
                self.assertIn("thread_name_prefix='nas-cover'", app_src)
                self.assertIn('max_workers=1', app_src)
            finally:
                _cancel_engine_timers(qqm)


class AsyncStreamNonBlockingAndResumeTests(unittest.TestCase):
    def test_slow_close_does_not_block_event_loop_for_radio_or_status(self):
        try:
            import aiohttp
            from aiohttp import test_utils
        except ImportError:
            self.skipTest('aiohttp not installed in this python environment')

        with tempfile.TemporaryDirectory() as td:
            qqm = _load_qqm(pathlib.Path(td), 'ts_qq_r54_nonblock')
            close_started = threading.Event()
            release_close = threading.Event()

            class SlowCloseSource:
                def __init__(self):
                    self.status = 200
                    self.headers = {'Content-Type': 'audio/flac', 'Content-Length': '16', 'Accept-Ranges': 'bytes'}
                    self._pos = 0
                    self._blob = b'0123456789ABCDEF'

                def read(self, n=65536):
                    c = self._blob[self._pos:self._pos + n]
                    self._pos += len(c)
                    return c

                def close(self):
                    close_started.set()
                    release_close.wait(3.0)

            async def run():
                app = qqm.make_app()
                async with test_utils.TestClient(test_utils.TestServer(app)) as cli:
                    # Warm up routes before timing concurrent requests during slow close
                    await cli.get('/api/music/radio')
                    qqm._NAS_STREAMS['slow-close-tkt'] = ({}, 's1', 'lossless')
                    try:
                        async def _consume_stream():
                            async with cli.get('/internal/nas-stream/slow-close-tkt') as r:
                                return r.status, await r.read()

                        with mock.patch.object(qqm.subsonic, 'open_stream', return_value=SlowCloseSource()):
                            t_req = time.monotonic()
                            stream_task = asyncio.create_task(_consume_stream())
                            self.assertTrue(await asyncio.to_thread(close_started.wait, 1.5))
                            # Separate HTTP client connection proves event loop responds immediately while close() stalls
                            async with aiohttp.ClientSession() as s2:
                                t0 = time.monotonic()
                                async with s2.get(cli.make_url('/api/music/status?lite=1')) as r_st:
                                    self.assertEqual(r_st.status, 200)
                                    await r_st.read()
                                async with s2.get(cli.make_url('/api/music/radio')) as r_rad:
                                    self.assertEqual(r_rad.status, 200)
                                    await r_rad.read()
                                dt_api = time.monotonic() - t0
                            self.assertLess(dt_api, 0.25, f'Event loop stalled for {dt_api:.2f}s while closing slow stream!')
                            status_code, body = await stream_task
                            dt_stream = time.monotonic() - t_req
                            self.assertEqual(status_code, 200)
                            self.assertEqual(body, b'0123456789ABCDEF')
                            self.assertLess(dt_stream, 1.6, f'_nas_stream waited full slow close ({dt_stream:.2f}s)!')
                    finally:
                        release_close.set()
                        qqm._NAS_STREAMS.pop('slow-close-tkt', None)

            try:
                asyncio.run(run())
            finally:
                _cancel_engine_timers(qqm)

    def test_http_nas_midstream_range_resume_and_header_duration(self):
        try:
            import aiohttp  # noqa: F401
            from aiohttp import test_utils
        except ImportError:
            self.skipTest('aiohttp not installed in this python environment')

        blob = _build_flac_blob(sample_rate=48000, total_samples=48000 * 195, payload_len=192 * 1024)
        cut_at = 70000
        req_count = 0

        class FlakyServer(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                nonlocal req_count
                req_count += 1
                rng = self.headers.get('Range', '')
                if rng.startswith('bytes='):
                    spec = rng[6:]
                    s_s, _, e_s = spec.partition('-')
                    start = int(s_s) if s_s else 0
                    end = int(e_s) if e_s else (len(blob) - 1)
                    part = blob[start:end + 1]
                    self.send_response(206)
                    self.send_header('Content-Type', 'audio/flac')
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Content-Range', f'bytes {start}-{start + len(part) - 1}/{len(blob)}')
                    self.send_header('Content-Length', str(len(part)))
                    self.end_headers()
                    self.wfile.write(part)
                    return
                # First request lies about delivering full stream and drops TCP mid-transfer
                self.send_response(200)
                self.send_header('Content-Type', 'audio/flac')
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Content-Length', str(len(blob)))
                self.end_headers()
                self.wfile.write(blob[:cut_at])
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FlakyServer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        sub_cfg = {'enabled': True, 'protocol': 'subsonic', 'url': f'http://127.0.0.1:{port}', 'username': 'u', 'subsonic_password': 'p'}

        with tempfile.TemporaryDirectory() as td:
            qqm = _load_qqm(pathlib.Path(td), 'ts_qq_r54_resume')
            qqm.engine.queue = [{
                'mid': 'sub:s1', 'subsonic_id': 's1', 'title': 'FlacTrack', 'artist': 'Tester',
                'is_subsonic': True, 'nas_source': 'subsonic', 'duration': 0,
            }]
            qqm.engine.index = 0
            qqm.engine.playing = True
            qqm.engine._gen = 7

            async def run():
                app = qqm.make_app()
                async with test_utils.TestClient(test_utils.TestServer(app)) as cli:
                    qqm._NAS_STREAMS['resume-tkt'] = (sub_cfg, 's1', 'lossless')
                    qqm._NAS_TICKET_META['resume-tkt'] = (7, 's1', sub_cfg, True)
                    try:
                        with mock.patch.object(ss, '_is_allowed_subsonic_host', return_value=True), \
                             mock.patch.object(ss, '_is_forbidden_ip', return_value=False):
                            resp = await cli.get('/internal/nas-stream/resume-tkt')
                            self.assertEqual(resp.status, 200)
                            got = await resp.read()
                        self.assertEqual(len(got), len(blob))
                        self.assertEqual(got, blob)
                        self.assertGreaterEqual(req_count, 2)
                        self.assertEqual(qqm.engine.queue[0]['duration'], 195)
                    finally:
                        qqm._NAS_STREAMS.pop('resume-tkt', None)
                        qqm._NAS_TICKET_META.pop('resume-tkt', None)

            try:
                asyncio.run(run())
            finally:
                _cancel_engine_timers(qqm)
                srv.shutdown()
                srv.server_close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
