#!/opt/thinksmart-addons/venv/bin/python
"""Regression tests for deep audit fixes across the ThinkSmart View music stack (r55)."""
from __future__ import annotations
import asyncio
import http.client
import http.server
import importlib.util
import io
import json
import math
import os
import pathlib
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from unittest import mock

DEV = pathlib.Path(__file__).resolve().parent.parent


def _first(*paths):
    return next((p for p in map(pathlib.Path, paths) if p.exists()), pathlib.Path(paths[-1]))


BIN_DIR = _first('/usr/local/bin/thinksmart_smb_music.py', DEV / 'system/bin/thinksmart_smb_music.py').parent
QQ_PY = _first('/usr/local/bin/thinksmart-qqmusic.py', DEV / 'qqmusic/thinksmart-qqmusic.py')
BRIDGE_PY = _first(
    '/opt/thinksmart/client/current/thinksmart_client/bridge.py',
    DEV / 'xiaozhi-client/thinksmart_client/bridge.py',
)
QQ_HTML = _first('/usr/local/share/thinksmart-qqmusic/index.html', DEV / 'qqmusic/web/index.html')
SETTINGS_JS = _first('/opt/thinksmart/client/current/web/v2/settings.js', DEV / 'xiaozhi-client/web/v2/settings.js')
ADMIN_HTML = _first('/usr/local/share/thinksmart-admin/index.html', DEV / 'admin/web/index.html')

if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import thinksmart_fnmusic as fnm  # noqa: E402
import thinksmart_smb_music as smbm  # noqa: E402
import thinksmart_subsonic as ss  # noqa: E402


def _load_mod(name: str, path: pathlib.Path, env: dict | None = None):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, env or {}):
        spec.loader.exec_module(mod)
    return mod


def _load_qqm(cfg_dir: pathlib.Path, name: str):
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        raise unittest.SkipTest('aiohttp not installed in this python environment')
    return _load_mod(name, QQ_PY, {'QQMUSIC_CFG_DIR': str(cfg_dir)})


def _build_flac_blob(sample_rate: int = 44100, total_samples: int = 44100 * 180) -> bytes:
    packed = ((sample_rate & 0xFFFFF) << 44) | (1 << 41) | (15 << 36) | (total_samples & 0xFFFFFFFFF)
    sinfo = struct.pack('>HH3s3sQ16s', 4096, 4096, b'\x00\x01\x00', b'\x00\x08\x00', packed, b'\x00' * 16)
    return b'fLaC' + bytes([0x80]) + (34).to_bytes(3, 'big') + sinfo


def _syncsafe(n: int) -> bytes:
    return bytes(((n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F))


def _mp4_atom(kind: bytes, payload: bytes) -> bytes:
    return struct.pack('>I4s', 8 + len(payload), kind) + payload


class QQMusicBackendAuditTests(unittest.TestCase):
    def test_header_duration_id3_flac_and_mp3_crc_and_cbr(self):
        with tempfile.TemporaryDirectory() as td:
            qqm = _load_qqm(pathlib.Path(td), 'ts_qq_r55_hdr')
            try:
                # 1) ID3v2 prefix before fLaC
                id3_body = b'TPE1' + struct.pack('>I2s', 3, b'\x00\x00') + b'\x00ab'
                id3 = b'ID3\x03\x00\x00' + _syncsafe(len(id3_body)) + id3_body
                flac = _build_flac_blob(44100, 44100 * 212)
                self.assertEqual(qqm._parse_audio_header_duration(id3 + flac), 212)

                # 2) CRC-protected MP3 with Xing header (h1 & 1 == 0 adds 2 CRC bytes before side-info)
                # MPEG1 Layer3, 128kbps (idx=9), 44100Hz (idx=0), no pad, stereo => frame_len=417
                # hdr = FF FB 90 00 (no CRC) vs FF FA 90 00 (CRC protected)
                frame_len = 417
                xing_frame = bytearray(frame_len)
                xing_frame[0:4] = b'\xff\xfa\x90\x00'
                # side_info=32 bytes at offset 4..36 + 2 CRC bytes => Xing at offset 38
                xing_pos = 4 + 2 + 32
                xing_frame[xing_pos:xing_pos + 8] = b'Xing\x00\x00\x00\x01' + b''
                xing_frame[xing_pos + 8:xing_pos + 12] = struct.pack('>I', 8000)
                dur_xing = qqm._parse_audio_header_duration(bytes(xing_frame))
                # 8000 * 1152 / 44100 = 208.98 -> 209
                self.assertEqual(dur_xing, 209)

                # 3) Headerless MP3 requires 3 consecutive frames; stray single sync fails
                noise = b'\xff\xfb\x90\x00' + b'\xaa' * 600
                self.assertEqual(qqm._parse_audio_header_duration(noise, 4000000), 0)

                f1 = bytearray(417)
                f1[0:4] = b'\xff\xfb\x90\x00'
                f2 = bytearray(418)  # padding=1 -> 418 bytes
                f2[0:4] = b'\xff\xfb\x92\x00'
                f3 = bytearray(417)
                f3[0:4] = b'\xff\xfb\x90\x00'
                cbr_blob = bytes(f1 + f2 + f3)
                # 128kbps = 16000 B/s -> 16000 * 120 = 1920000 bytes => 120s
                self.assertEqual(qqm._parse_audio_header_duration(cbr_blob, 1920000), 120)
            finally:
                dt = getattr(qqm.engine, '_defer_save_timer', None)
                if dt is not None:
                    dt.cancel()

    def test_pooled_urlopen_no_retry_on_timeout_and_dir201_returns_copies(self):
        with tempfile.TemporaryDirectory() as td:
            qqm = _load_qqm(pathlib.Path(td), 'ts_qq_r55_http')
            try:
                fake_conn = mock.MagicMock()
                fake_conn.sock = object()
                fake_conn.request.side_effect = TimeoutError('read timed out')
                calls = 0

                def _mk_conn(*_a, **_kw):
                    nonlocal calls
                    calls += 1
                    return fake_conn

                with mock.patch.object(qqm, '_is_safe_stream_url', return_value=True), \
                     mock.patch.object(qqm, '_has_only_global_ips', return_value=True), \
                     mock.patch.object(qqm, '_take_http_connection', return_value=fake_conn), \
                     mock.patch.object(http.client, 'HTTPSConnection', side_effect=_mk_conn):
                    with self.assertRaises((TimeoutError, urllib.error.URLError)):
                        qqm._pooled_safe_urlopen('https://u.y.qq.com/test', timeout=1.0)
                self.assertEqual(calls, 0)

                # Retry succeeds on reused pooled connection hitting RemoteDisconnected
                fake_resp = mock.MagicMock()
                fake_resp.status = 200
                fake_resp.reason = 'OK'
                fake_resp.headers = http.client.HTTPMessage()
                fake_resp.will_close = True
                fake_resp.read.side_effect = [b'{}', b'']
                fake_resp.getheader.return_value = None
                fake_resp.isclosed.return_value = True
                ok_conn = mock.MagicMock()
                ok_conn.sock = object()
                ok_conn.getresponse.return_value = fake_resp
                bad_conn = mock.MagicMock()
                bad_conn.sock = object()
                bad_conn.request.side_effect = http.client.RemoteDisconnected('eof')
                with mock.patch.object(qqm, '_is_safe_stream_url', return_value=True), \
                     mock.patch.object(qqm, '_has_only_global_ips', return_value=True), \
                     mock.patch.object(qqm, '_take_http_connection', return_value=bad_conn), \
                     mock.patch.object(http.client, 'HTTPSConnection', return_value=ok_conn):
                    with qqm._pooled_safe_urlopen('https://u.y.qq.com/ok', timeout=1.0) as r:
                        self.assertEqual(r.read(), b'{}')

                # dir_201 returns copies
                with qqm._DIR201_LOCK:
                    qqm._DIR201_CACHE = ('0', qqm._default_quality_label(qqm.load_config()), time.monotonic(), [{'mid': 'm1', 'title': 'A'}])
                res = qqm.qq_playlist_tracks('dir_201')
                res[0]['title'] = 'MUTATED'
                res2 = qqm.qq_playlist_tracks('dir_201')
                self.assertEqual(res2[0]['title'], 'A')
            finally:
                qqm._clear_dir201_cache()
                dt = getattr(qqm.engine, '_defer_save_timer', None)
                if dt is not None:
                    dt.cancel()

    def test_local_cover_cache_invalidates_on_file_replace(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            qqm = _load_qqm(td_p, 'ts_qq_r55_cov')
            try:
                import io as _io
                try:
                    from PIL import Image as _PilImg
                    b1, b2 = _io.BytesIO(), _io.BytesIO()
                    _PilImg.new('RGB', (2, 2), (200, 30, 30)).save(b1, 'JPEG', quality=85)
                    _PilImg.new('RGB', (4, 4), (30, 200, 30)).save(b2, 'JPEG', quality=85)
                    jpg1, jpg2 = b1.getvalue(), b2.getvalue()
                except ImportError:
                    jpg1, jpg2 = b'\xff\xd8\xff\xd9AAAA', b'\x89PNG\r\n\x1a\nBBBBBB'
                cov = td_p / 'cover.jpg'
                cov.write_bytes(jpg1)
                tok = '1234567890abcdef'
                with qqm._LOCAL_COVER_LOCK:
                    qqm._LOCAL_COVER_MAP[tok] = str(cov)
                    qqm._LOCAL_COVER_BYTES.clear()
                with mock.patch.object(qqm, 'LOCAL_DIRS', [td_p]):
                    d1, t1 = qqm._read_local_cover_bytes(tok)
                    self.assertEqual(d1, jpg1)
                    self.assertEqual(t1, 'image/jpeg')
                    cov.write_bytes(jpg2)
                    d2, t2 = qqm._read_local_cover_bytes(tok)
                    self.assertEqual(d2, jpg2)
                    self.assertNotEqual(d2, d1)
                    self.assertEqual(t2, 'image/jpeg')
            finally:
                dt = getattr(qqm.engine, '_defer_save_timer', None)
                if dt is not None:
                    dt.cancel()

    def test_engine_session_status_play_tracks_and_retry_resets(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            qqm = _load_qqm(td_p, 'ts_qq_r55_eng')
            try:
                eng = qqm.engine
                orig_track = {'mid': 'sub:s1', 'subsonic_id': 's1', 'title': 'Song1', 'duration': 180, 'is_subsonic': True}
                with mock.patch.object(eng, '_start_current_track'):
                    res = eng.play_tracks([orig_track], 0)
                self.assertTrue(res['ok'])
                self.assertIsNot(eng.queue[0], orig_track)
                orig_track['title'] = 'MUTATED_CALLER'
                self.assertEqual(eng.queue[0]['title'], 'Song1')

                # Retry flags cleared on seek & control resume
                eng.queue[0]['_drop_retries'] = 3
                eng.queue[0]['_retried'] = True
                with mock.patch.object(eng, '_start_current_track'):
                    eng.seek(12.0)
                self.assertNotIn('_drop_retries', eng.queue[0])
                self.assertNotIn('_retried', eng.queue[0])

                eng.queue[0]['_drop_retries'] = 2
                eng.queue[0]['_retried'] = True
                eng.paused = True
                with mock.patch.object(eng, '_start_current_track'):
                    eng.control('resume')
                self.assertNotIn('_drop_retries', eng.queue[0])
                self.assertNotIn('_retried', eng.queue[0])

                # omit_heavy omits queue and lyrics cleanly
                eng.lyrics = [{'t': 1.0, 'line': 'hi'}]
                st_oh = eng.status(omit_heavy=True)
                self.assertNotIn('queue', st_oh)
                self.assertNotIn('lyrics', st_oh)

                # _save_session_locked writes signature so subsequent _reload_session_if_changed_locked is a no-op
                eng._save_session_locked()
                self.assertIsNotNone(qqm._LAST_SESSION_WRITE_SIG)
                with eng._lock:
                    self.assertFalse(eng._reload_session_if_changed_locked())
            finally:
                dt = getattr(qqm.engine, '_defer_save_timer', None)
                if dt is not None:
                    dt.cancel()

    def test_stopped_queue_survives_service_restart_silently(self):
        with tempfile.TemporaryDirectory() as td:
            qqm = _load_qqm(pathlib.Path(td), 'ts_qq_r55_stopped')
            eng = qqm.engine
            with eng._lock:
                eng.queue = [{'mid': 'one', 'title': 'One', 'url': 'https://media.example/one'},
                             {'mid': 'two', 'title': 'Two', 'duration': 120}]
                eng.index = 1
                eng.playing = eng.paused = False
                eng.elapsed_base = 31
                eng.lyrics = [{'line': 'previous song'}]
            eng._save_session_locked(keep_stopped_queue=True)
            saved = json.loads(qqm.SESSION_PATH.read_text())
            self.assertFalse(saved['playing'])
            self.assertTrue(saved['queue_only'])
            self.assertIsNone(saved['queue'][0]['url'])
            self.assertEqual((saved['lyrics'], saved['elapsed_base']), ([], 0))
            with mock.patch.object(eng, '_start_current_track') as start:
                eng.queue = []
                eng.index = 0
                eng._load_session()
                self.assertEqual([t['mid'] for t in eng.queue], ['one', 'two'])
                self.assertEqual((eng.index, eng.playing, eng.paused, eng.elapsed_base), (1, False, False, 0))
                self.assertIsNone(eng.status(omit_heavy=True)['track'])
                start.assert_not_called()
            # Normal stop and old snapshots still clear the saved session.
            eng._save_session_locked()
            self.assertEqual(json.loads(qqm.SESSION_PATH.read_text())['queue'], [])
            eng._load_session(reload_external=True)
            self.assertFalse(eng.queue)

    def test_restored_queue_is_not_lost_to_delayed_save(self):
        with tempfile.TemporaryDirectory() as td:
            qqm = _load_qqm(pathlib.Path(td), 'ts_qq_r55_delay')
            eng = qqm.engine
            eng.queue = [{'mid': 'old'}]
            eng.index, eng.playing, eng.paused = 0, True, False
            eng.save_session()
            restored = json.dumps({'queue': [{'mid': 'new'}], 'index': 0,
                                   'elapsed_base': 42, 'playing': True})
            replacement = pathlib.Path(td) / 'restored.json'
            replacement.write_text(restored)
            replacement.chmod(0o600)
            replacement.replace(qqm.SESSION_PATH)
            with eng._lock:
                eng._sess_sig_checked_mono = 0
                self.assertFalse(eng._reload_session_if_changed_locked())
                self.assertEqual(eng.queue[0]['mid'], 'old')
            eng._flush_deferred_save()
            self.assertEqual(qqm.SESSION_PATH.read_text(), restored)
            with eng._lock:
                eng.paused = True
                eng._sess_sig_checked_mono = 0
                self.assertTrue(eng._reload_session_if_changed_locked())
                self.assertEqual((eng.queue[0]['mid'], eng.elapsed_base), ('new', 42))
            eng.elapsed_base = 43
            eng.save_session()
            self.assertEqual(json.loads(qqm.SESSION_PATH.read_text())['elapsed_base'], 43)

    def test_restore_queue_keeps_progress_with_original_song_only(self):
        with tempfile.TemporaryDirectory() as td:
            qqm = _load_qqm(pathlib.Path(td), 'ts_qq_r55_filtered')
            eng = qqm.engine
            gone = {'is_live': True, 'radio_id': 'removed_station'}
            a, b = {'mid': 'a'}, {'mid': 'b'}
            for songs, selected, expected, progress in (
                ([gone, a, b], 1, 'a', 38), ([a, gone, b], 1, 'b', 0),
                ([a, gone], 1, 'a', 0), ([a, b], 15, 'b', 0),
            ):
                with self.subTest(selected=selected, queue=songs):
                    entry = {'queue': songs, 'playing': True, 'index': selected,
                             'elapsed_base': 38, 'lyrics': [{'line': 'old'}]}
                    qqm.SESSION_PATH.write_text(json.dumps(entry))
                    qqm.SESSION_PATH.chmod(0o600)
                    eng._load_session(reload_external=True)
                    self.assertEqual(eng.queue[eng.index]['mid'], expected)
                    self.assertEqual(eng.elapsed_base, progress)
                    self.assertEqual(eng.lyrics, entry['lyrics'] if progress else [])
                    self.assertTrue(eng.paused)

    def test_nas_stream_total_size_queue_backpressure_and_cover_abort(self):
        from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

        with tempfile.TemporaryDirectory() as td:
            qqm = _load_qqm(pathlib.Path(td), 'ts_qq_r55_stream')
            try:
                app = qqm.make_app()
                app.on_startup.clear()

                # _range_matches_offset rejects invalid/backwards Content-Range
                span_fn = next(
                    r for r in app.router.routes()
                    if getattr(r.resource, 'canonical', '') == '/internal/nas-stream/{ticket}'
                )
                self.assertIsNotNone(span_fn)

                # Build a 206 partial response of 4096B from a 1920000B 128kbps MP3
                f1 = bytearray(417); f1[0:4] = b'\xff\xfb\x90\x00'
                f2 = bytearray(418); f2[0:4] = b'\xff\xfb\x92\x00'
                f3 = bytearray(417); f3[0:4] = b'\xff\xfb\x90\x00'
                hdr_part = bytes(f1 + f2 + f3) + b'\x00' * (4096 - 1252)

                class PartialRangeSrc:
                    status = 206
                    headers = {
                        'Content-Type': 'audio/mpeg',
                        'Content-Length': str(len(hdr_part)),
                        'Content-Range': f'bytes 0-{len(hdr_part) - 1}/1920000',
                        'Accept-Ranges': 'bytes',
                    }
                    def __init__(self):
                        self._pos = 0
                        self.closed = False
                    def read(self, n=-1):
                        d = hdr_part[self._pos:self._pos + (n if n and n > 0 else len(hdr_part))]
                        self._pos += len(d)
                        return d
                    def close(self):
                        self.closed = True

                recorded = []
                with mock.patch.object(qqm.engine, '_record_nas_duration', side_effect=lambda *a: recorded.append(a) or True):
                    async def go():
                        cli = TestClient(TestServer(app))
                        await cli.start_server()
                        try:
                            tk = 'r55testticket'
                            with qqm._NAS_STREAM_LOCK:
                                qqm._NAS_STREAMS[tk] = ({'enabled': True, 'url': 'http://192.168.1.9:4533'}, 's1', 'lossless')
                                qqm._NAS_TICKET_META[tk] = (qqm.engine._gen, 's1', {'enabled': True}, True)
                            with mock.patch.object(qqm.subsonic, 'open_stream', return_value=PartialRangeSrc()):
                                r = await cli.get(f'/internal/nas-stream/{tk}', headers={'Range': 'bytes=0-4095'})
                                body = await r.read()
                                self.assertEqual(r.status, 206)
                                self.assertEqual(body, hdr_part)
                            await asyncio.sleep(0.05)
                            self.assertTrue(recorded)
                            self.assertEqual(recorded[0][3], 120)

                            # subsonic_cover_api drops early with 499 when req.transport is None
                            cov_ep = next(
                                r.handler for r in app.router.routes()
                                if getattr(r.resource, 'canonical', '') == '/api/music/subsonic/cover/{cover_id}'
                            )
                            mreq = make_mocked_request('GET', '/api/music/subsonic/cover/c1', match_info={'cover_id': 'c1'})
                            mreq._protocol = types.SimpleNamespace(transport=None)
                            with mock.patch.object(qqm.subsonic, 'fetch_cover') as fc_mock:
                                cres = await cov_ep(mreq)
                            self.assertEqual(cres.status, 499)
                            fc_mock.assert_not_called()
                        finally:
                            with qqm._NAS_STREAM_LOCK:
                                qqm._NAS_STREAMS.pop('r55testticket', None)
                                qqm._NAS_TICKET_META.pop('r55testticket', None)
                            await cli.close()
                    asyncio.run(go())
            finally:
                dt = getattr(qqm.engine, '_defer_save_timer', None)
                if dt is not None:
                    dt.cancel()


class NasModulesAuditTests(unittest.TestCase):
    def setUp(self):
        ss.clear_caches()
        smbm.set_index_dir(None)

    def test_smb_credit_retry_concurrent_abort_mp4_seek_walk_and_debounced_dur(self):
        # 1) _read_mp4_picture seek-walk extracts covr without reading large trak/stbl
        png = b'\x89PNG\r\n\x1a\n' + b'X' * 24
        trak_junk = _mp4_atom(b'trak', b'\x00' * 10000)
        covr = _mp4_atom(b'covr', _mp4_atom(b'data', b'\x00\x00\x00\r\x00\x00\x00\x00' + png))
        ilst = _mp4_atom(b'ilst', covr)
        meta = _mp4_atom(b'meta', b'\x00\x00\x00\x00' + ilst)
        udta = _mp4_atom(b'udta', meta)
        moov = _mp4_atom(b'moov', trak_junk + udta)
        blob = _mp4_atom(b'ftyp', b'M4A ') + moov

        class CountingFile(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.bytes_read = 0
            def read(self, n=-1):
                res = super().read(n)
                self.bytes_read += len(res)
                return res

        cf = CountingFile(blob)
        got = smbm._read_mp4_picture(cf)
        self.assertEqual(got, (png, 'image/png'))
        self.assertLess(cf.bytes_read, 1024)  # Did NOT read the 10KB trak!

        # 2) _SmbStreamResponse credit shortage + concurrent abort() with _reading flag
        payload = b'A' * 256
        class FlakyFile:
            def __init__(self):
                self._pos = 0
                self._n = 0
                self.closed = False
            def read(self, n=64):
                self._n += 1
                if self._n <= 3:
                    raise OSError('Insufficient server credits are available')
                d = payload[self._pos:self._pos + n]
                self._pos += len(d)
                return d
            def close(self):
                self.closed = True

        pool = smbm._Pool()
        pool.users = 1
        sig = smbm._cfg_sig({'url': 'smb://192.168.1.9/music'})
        with smbm._POOL_LOCK:
            smbm._POOLS[(sig, 'stream')] = pool
        f_flaky = FlakyFile()
        resp = smbm._SmbStreamResponse(f_flaky, len(payload), 200, 0, len(payload) - 1, 'audio/flac', pool=pool)
        with mock.patch.object(resp._close_ev, 'wait', return_value=False):
            # 3 consecutive credit shortages on tries 0,1,2 -> raises OSError without retiring/breaking pool!
            with self.assertRaises(OSError):
                resp.read(64)
        self.assertFalse(pool.retired)
        resp.close()

        # Concurrent _reading prevents immediate f.close() inside _let_go until read returns
        evt_entered = threading.Event()
        evt_release = threading.Event()
        closed_events = []

        class BlockingReadFile:
            def read(self, _n=64):
                evt_entered.set()
                evt_release.wait(2.0)
                return b'DATA'
            def close(self):
                closed_events.append(time.monotonic())

        bfile = BlockingReadFile()
        bpool = smbm._Pool()
        bpool.users = 1
        bresp = smbm._SmbStreamResponse(bfile, 100, 200, 0, 99, 'audio/flac', pool=bpool)
        out_chunks = []
        th = threading.Thread(target=lambda: out_chunks.append(bresp.read(4)))
        th.start()
        self.assertTrue(evt_entered.wait(1.0))
        bresp.abort()
        self.assertEqual(closed_events, [])  # Deferred while read() is active!
        evt_release.set()
        th.join(1.0)
        self.assertEqual(len(closed_events), 1)
        self.assertEqual(out_chunks, [b''])
        self.assertEqual(bpool.users, 0)

        # 3) cache_track_duration debounces via save_timer instead of blocking caller synchronously
        with tempfile.TemporaryDirectory() as td:
            smbm.set_index_dir(td)
            cfg = {'url': 'smb://192.168.1.9/music'}
            lib = smbm._lib_for(cfg)
            idx = smbm._Index()
            idx.partial = False
            trk = smbm._Track()
            trk.tid = 'smb_1'; trk.rel = 'a.flac'; trk.size = 10; trk.title = 'A'; trk.artist = 'B'; trk.album = 'C'; trk.cover = ''; trk.lrc = ''; trk.duration = 0
            idx.tracks = [trk]; idx.by_id = {'smb_1': trk}
            lib.idx = idx
            with mock.patch.object(smbm, '_save_disk') as save_mock:
                smbm.cache_track_duration(cfg, 'smb_1', 180)
                save_mock.assert_not_called()
                self.assertEqual(trk.duration, 180)
                self.assertIsNotNone(lib.save_timer)
            smbm.clear_caches()
            smbm.set_index_dir(None)

    def test_subsonic_ipv4_sort_suffix_range_416_and_negative_cover_cache(self):
        seen_families = []
        class FakeSock:
            def __init__(self, fam, *_a):
                self._fam = fam
            def settimeout(self, _t):
                pass
            def connect(self, _tgt):
                seen_families.append(self._fam)
                if self._fam == socket.AF_INET6:
                    raise OSError('v6 unreachable')
            def close(self):
                pass

        fake_addrs = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('2001:db8::1', 4533, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('192.168.50.10', 4533)),
        ]
        with mock.patch.object(ss, '_is_allowed_subsonic_host', return_value=True), \
             mock.patch.object(ss, '_is_forbidden_ip', return_value=False), \
             mock.patch.object(socket, 'getaddrinfo', return_value=fake_addrs), \
             mock.patch.object(socket, 'socket', side_effect=lambda f, k, p: FakeSock(f)):
            c = ss._connect_checked(('nas.local', 4533), timeout=4.0)
            self.assertEqual(seen_families, [socket.AF_INET])
            c.close()

        # open_stream suffix range + 416 pass-through + fetch_cover image/jpg + negative cache
        calls = {'cover': 0, 'stream_hdrs': []}
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass
            def do_GET(self):
                if '/rest/stream' in self.path:
                    rng = self.headers.get('Range', '')
                    calls['stream_hdrs'].append(rng)
                    if rng == 'bytes=-1024':
                        self.send_response(416)
                        self.send_header('Content-Range', 'bytes */500')
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header('Content-Type', 'audio/flac')
                    self.end_headers()
                    self.wfile.write(b'FLAC')
                elif '/rest/getCoverArt' in self.path:
                    calls['cover'] += 1
                    if 'id=missing' in self.path:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/jpg')
                    self.end_headers()
                    self.wfile.write(b'\xff\xd8\xff\xd9')

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            cfg = {'enabled': True, 'protocol': 'subsonic', 'url': f'http://127.0.0.1:{port}', 'username': 'u', 'subsonic_password': 'p'}
            with mock.patch.object(ss, '_is_allowed_subsonic_host', return_value=True), \
                 mock.patch.object(ss, '_is_forbidden_ip', return_value=False):
                with ss.open_stream(cfg, 's1', 'lossless', byte_range='bytes=-1024') as r416:
                    self.assertEqual(r416.status, 416)
                self.assertEqual(calls['stream_hdrs'][-1], 'bytes=-1024')

                got_jpg = ss.fetch_cover(cfg, 'c_jpg')
                self.assertEqual(got_jpg, (b'\xff\xd8\xff\xd9', 'image/jpeg'))

                self.assertIsNone(ss.fetch_cover(cfg, 'missing'))
                self.assertIsNone(ss.fetch_cover(cfg, 'missing'))
                self.assertEqual(calls['cover'], 2)  # c_jpg once + missing cached on 1st 404
        finally:
            srv.shutdown()
            srv.server_close()

    def test_fnmusic_lock_eviction_batch_detail_early_break_and_stream_xml_reject(self):
        # 1) _login_lock_for preserves locked locks during eviction
        with fnm._LOGIN_LOCKS_GUARD:
            fnm._LOGIN_LOCKS.clear()
        held = fnm._login_lock_for('held-sig')
        held.acquire()
        try:
            for i in range(fnm._CACHE_ENTRY_MAX * 2 + 2):
                fnm._login_lock_for(f'idle-{i}')
            with fnm._LOGIN_LOCKS_GUARD:
                self.assertIn('held-sig', fnm._LOGIN_LOCKS)
        finally:
            held.release()

        # 2) batch-detail empty list breaks early + open_stream rejects text/plain & refreshes expired session JSON on HTTP 400
        stats = {'batch': 0, 'logins': 0}
        class FnHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass
            def do_POST(self):
                ln = int(self.headers.get('Content-Length') or 0)
                _ = self.rfile.read(ln)
                if self.path == '/music/api/v1/user/password-login':
                    stats['logins'] += 1
                    tok = f'tok-{stats["logins"]}'
                    body = json.dumps({'code': 0, 'data': {'userToken': tok}}).encode()
                    self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers()
                    self.wfile.write(body)
            def do_GET(self):
                ck = self.headers.get('Cookie', '')
                if '/playlist/list' in self.path:
                    rows = [{'guid': f'p{i}', 'name': f'P{i}'} for i in range(5)]
                    self.send_response(200); self.end_headers()
                    self.wfile.write(json.dumps({'code': 0, 'data': {'list': rows}}).encode())
                elif '/playlist/batch-detail' in self.path:
                    stats['batch'] += 1
                    self.send_response(200); self.end_headers()
                    self.wfile.write(json.dumps({'code': 0, 'data': {'list': []}}).encode())
                elif '/track/stream' in self.path:
                    if 'guid=expired_then_ok' in self.path:
                        if 'tok-1' in ck:
                            self.send_response(400)
                            self.send_header('Content-Type', 'application/json')
                            self.end_headers()
                            self.wfile.write(json.dumps({'code': 120001, 'msg': 'token expired'}).encode())
                            return
                        self.send_response(200); self.send_header('Content-Type', 'audio/flac'); self.end_headers()
                        self.wfile.write(b'OKAUDIO')
                        return
                    self.send_response(200); self.send_header('Content-Type', 'text/plain'); self.end_headers()
                    self.wfile.write(b'not audio')

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FnHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            sub = {'enabled': True, 'protocol': 'fnmusic', 'url': f'http://127.0.0.1:{port}', 'username': 'u', 'subsonic_password': 'p'}
            with mock.patch.object(ss, '_is_allowed_subsonic_host', return_value=True), \
                 mock.patch.object(ss, '_is_forbidden_ip', return_value=False):
                pls, err = fnm.get_playlists(sub)
                self.assertIsNone(err)
                self.assertTrue(pls)
                self.assertLessEqual(stats['batch'], 2)  # Broke out on first empty single-id batch-detail!

                with fnm.open_stream(sub, 'expired_then_ok') as rs:
                    self.assertEqual(rs.read(), b'OKAUDIO')
                self.assertEqual(stats['logins'], 2)

                with self.assertRaises(ss.SongError):
                    fnm.open_stream(sub, 'bad_text')
        finally:
            srv.shutdown()
            srv.server_close()


class BridgeAndFrontendAuditTests(unittest.TestCase):
    def test_bridge_hold_fade_aec_and_fav(self):
        bridge = _load_mod('ts_bridge_r55', BRIDGE_PY)
        try:
            import numpy as np
        except ImportError:
            self.skipTest('numpy not installed')

        # 1) Non-weakref client + 1.5s null_since grace window
        class FakeClient:
            held_volume = None
            level = 0.0
            _sounding = False
            last_sound = 0.0

        fc = FakeClient()
        bridge._disabled.clear()
        bridge._hold_meta.update({'pending': 0, 'active': True, 'client': fc, 'null_since': 0.0})
        bridge._speaker_held.set()

        out = np.zeros((960, 2), dtype=np.float32)
        st = {'rem': np.zeros((0, 2), dtype=np.float32), 'last_flush': bridge._flush_seq, 'muted': False}
        bridge._clear_pcm_q()

        # First call starts null_since timer, still held
        bridge.mix_music_into_player(fc, out, 960, st)
        self.assertTrue(bridge._speaker_held.is_set())

        # After 1.6s, _speaker_held clears and pulls partial 200 samples with tail fade + muted=True
        bridge._pcm_q.put(np.ones((200, 2), dtype=np.float32) * 0.5)
        bridge._hold_meta['null_since'] = time.monotonic() - 1.6
        out2 = np.zeros((960, 2), dtype=np.float32)
        bridge.mix_music_into_player(fc, out2, 960, st)
        self.assertFalse(bridge._speaker_held.is_set())
        self.assertTrue(st['muted'])
        self.assertAlmostEqual(float(out2[199, 0]), 0.0, places=4)
        self.assertGreater(fc.last_sound, 0.0)

        # Silent zeros do NOT update last_sound
        fc.last_sound = 0.0
        bridge._pcm_q.put(np.zeros((960, 2), dtype=np.float32))
        st['muted'] = False
        bridge.mix_music_into_player(fc, np.zeros((960, 2), dtype=np.float32), 960, st)
        self.assertEqual(fc.last_sound, 0.0)

        # 2) notify_speaker_release clears pcm queue
        bridge._pcm_q.put(np.ones((10, 2), dtype=np.float32))
        bridge._hold_meta.update({'pending': 0, 'active': True})
        bridge._speaker_held.set()
        bridge.notify_speaker_release(fc)
        self.assertTrue(bridge._pcm_q.empty())

        # 3) Only Subsonic and fnOS implement favorites. SMB is playback-only.
        for mid, should_ok in (('sub:s1', True), ('fn:g-1', True), ('smb:smb_1', False), ('unknown:no', False)):
            st_json = json.dumps({'ok': True, 'track': {'mid': mid, 'title': 'T', 'artist': 'A'}}).encode()
            with mock.patch.object(bridge, '_open_local_bytes', return_value=st_json), \
                 mock.patch.object(bridge, '_call_qqmusic_api', return_value='{"ok": true, "liked": true}') as api_m:
                res = json.loads(bridge._call_music_fav_or_status('fav'))
                self.assertEqual(res['ok'], should_ok)
                self.assertEqual(api_m.called, should_ok)

        st_json = json.dumps({'ok': True, 'track': {'mid': 'sub:s1', 'title': 'T'}}).encode()
        for raw in ('', 'not json', '[]', '{}', '{"ok":"false"}', '{"ok":true,"liked":false}'):
            with self.subTest(raw=raw), mock.patch.object(bridge, '_open_local_bytes', return_value=st_json), \
                    mock.patch.object(bridge, '_call_qqmusic_api', return_value=raw):
                res = json.loads(bridge._call_music_fav_or_status('fav'))
                self.assertFalse(res['ok'])
                self.assertTrue(res['error'])
        with mock.patch.object(bridge, '_open_local_bytes', return_value=st_json), \
                mock.patch.object(bridge, '_call_qqmusic_api', return_value='{"ok":true,"liked":false}'):
            res = json.loads(bridge._call_music_fav_or_status('unfav'))
            self.assertTrue(res['ok'])
            self.assertFalse(res['liked'])
        # 4) Backoff, 262144 peek, aligned FLUSH_MAGIC check preserved in bridge source
        b_src = BRIDGE_PY.read_text('utf-8')
        self.assertIn('s.recv(262144, socket.MSG_PEEK | socket.MSG_DONTWAIT)', b_src)
        self.assertIn('peek.index(FLUSH_MAGIC) % block != 0', b_src)
        self.assertIn('rem = peek.index(FLUSH_MAGIC) + len(FLUSH_MAGIC)', b_src)
        self.assertIn('rem += block - len(FLUSH_MAGIC)', b_src)
        self.assertIn('backoff = min(4.0, backoff * 2.0)', b_src)

    def test_frontend_settings_admin_contracts_and_js_syntax(self):
        qq_html = QQ_HTML.read_text('utf-8')
        set_js = SETTINGS_JS.read_text('utf-8')
        adm_html = ADMIN_HTML.read_text('utf-8')

        self.assertIn('const ROWS_STEP = 80;', qq_html)
        self.assertIn('function setListEmpty(', qq_html)
        self.assertIn('let pollPendingForce = false;', qq_html)
        self.assertIn('libLocalReqSeq', qq_html)
        self.assertIn('function parentOrigin()', qq_html)
        self.assertIn('radioLoadErr', qq_html)
        self.assertIn("'正在缓冲…'", qq_html)
        self.assertIn('function favHud(txt, on = true, ms = 1800, heart = true)', qq_html)

        self.assertNotIn('subDraft.', set_js)
        self.assertIn('nasValidateOrFocus', set_js)
        self.assertIn('opts.readOnly', set_js)
        self.assertIn('toggleOffOnly', set_js)

        for src in ('subsonic', 'fnmusic', 'smb'):   # 三种 NAS 各存各的，r103 起在「本地歌曲 → NAS、飞牛」（怎么存见 test_r103）
            self.assertRegex(adm_html, rf"(?m)^  {src}: \{{ name: '")
        self.assertIn('api/qqmusic/subsonic', adm_html)
        self.assertIn('touchCfg(clr);', adm_html)
        self.assertIn('cfgUi.qqQrSeq', adm_html)

        # Full JavaScriptCore syntax verification when running on device
        js_check = r"""
import gi, sys
gi.require_version('JavaScriptCore', '4.0')
from gi.repository import JavaScriptCore
ctx = JavaScriptCore.Context.new()
for label, code in [(sys.argv[1], open(sys.argv[1]).read())]:
    pass
"""
        _ = js_check
        try:
            import gi
            gi.require_version('JavaScriptCore', '4.0')
            from gi.repository import JavaScriptCore  # noqa: F401
            has_jsc = True
        except Exception:
            has_jsc = False
        if has_jsc:
            scripts = [
                ('settings.js', set_js),
                *[
                    (f'qqmusic_script_{i}', m.group(1))
                    for i, m in enumerate(re.finditer(r'<script>([\s\S]*?)</script>', qq_html))
                    if m.group(1).strip()
                ],
                *[
                    (f'admin_script_{i}', m.group(1))
                    for i, m in enumerate(re.finditer(r'<script>([\s\S]*?)</script>', adm_html))
                    if m.group(1).strip()
                ],
            ]
            from gi.repository import JavaScriptCore as JSC
            for label, code in scripts:
                ctx = JSC.Context.new()
                exc_box = []
                ctx.push_exception_handler(lambda _c, ex: exc_box.append(ex.to_string()))
                # Parse only cleanly via new Function(code) so runtime DOM globals don't need stubbing
                fn = ctx.evaluate('JSON.stringify((function(src){try{new Function(src);return "";}catch(e){return e.message;}})(' + json.dumps(code) + '))', -1)
                err = json.loads(fn.to_string())
                self.assertEqual(err, '', f'JS syntax error in {label}: {err}')


if __name__ == '__main__':
    unittest.main(verbosity=2)
