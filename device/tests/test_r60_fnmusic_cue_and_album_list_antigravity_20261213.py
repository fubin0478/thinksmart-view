#!/opt/thinksmart-addons/venv/bin/python
"""Regression suite for fnOS Music CUE whole-image track slicing and library album list view."""
import ast
import http.server
import importlib.util
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

REPO_DEVICE = pathlib.Path(__file__).resolve().parent.parent
SYS_BIN = pathlib.Path('/usr/local/bin') if pathlib.Path('/usr/local/bin/thinksmart_fnmusic.py').exists() else (REPO_DEVICE / 'system/bin')
QQMUSIC_PY = pathlib.Path('/usr/local/bin/thinksmart-qqmusic.py') if pathlib.Path('/usr/local/bin/thinksmart-qqmusic.py').exists() else (REPO_DEVICE / 'qqmusic/thinksmart-qqmusic.py')
QQMUSIC_HTML = pathlib.Path('/usr/local/share/thinksmart-qqmusic/index.html') if pathlib.Path('/usr/local/share/thinksmart-qqmusic/index.html').exists() else (REPO_DEVICE / 'qqmusic/web/index.html')

if str(SYS_BIN) not in sys.path:
    sys.path.insert(0, str(SYS_BIN))

import thinksmart_fnmusic as fnm
import thinksmart_subsonic as ss


def _make_flac_bytes(sample_rate: int, total_samples: int, id3_prefix: int = 0) -> bytes:
    """Build a minimal valid FLAC STREAMINFO block (+ optional ID3v2 header)."""
    word = ((sample_rate & 0xFFFFF) << 44) | (total_samples & 0xFFFFFFFFF)
    streaminfo = (
        struct.pack('>HH', 4096, 4096)
        + b'\x00\x00\x00\x00\x00\x00'
        + struct.pack('>Q', word)
        + b'\x00' * 16
    )
    assert len(streaminfo) == 34
    hdr = b'\x80\x00\x00\x22'
    core = b'fLaC' + hdr + streaminfo
    if id3_prefix <= 0:
        return core
    sz = id3_prefix
    syncsafe = bytes([
        (sz >> 21) & 0x7F,
        (sz >> 14) & 0x7F,
        (sz >> 7) & 0x7F,
        sz & 0x7F,
    ])
    return b'ID3\x04\x00\x00' + syncsafe + (b'\x00' * sz) + core


def _make_wav_bytes(byte_rate: int, data_sz: int, stream_sentinel: bool = False) -> bytes:
    fmt_body = struct.pack('<HHIIHH', 1, 2, 44100, byte_rate, 4, 16)
    chunk_sz = 0xFFFFFFFF if stream_sentinel else data_sz
    body = b'WAVEfmt ' + struct.pack('<I', len(fmt_body)) + fmt_body + b'data' + struct.pack('<I', chunk_sz) + b'\x00' * 16
    riff_sz = 0xFFFFFFFF if stream_sentinel else (len(body) - 16 + data_sz)
    return b'RIFF' + struct.pack('<I', riff_sz) + body


def _make_ape_bytes(sample_rate: int, blocks_per_frame: int, final_blocks: int, total_frames: int) -> bytes:
    desc = bytearray(52)
    desc[0:4] = b'MAC '
    struct.pack_into('<HHII', desc, 4, 3990, 0, 52, 24)
    hdr = struct.pack('<HHIIIHHI', 2000, 0, blocks_per_frame, final_blocks, total_frames, 16, 2, sample_rate)
    return bytes(desc) + hdr


def _load_qqmusic_mod(cfg_dir: pathlib.Path):
    with mock.patch.dict(os.environ, {'QQMUSIC_CFG_DIR': str(cfg_dir)}):
        spec = importlib.util.spec_from_file_location('ts_qqmusic_r60_test', str(QQMUSIC_PY))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


class FnMusicCueHeaderAndResolverTests(unittest.TestCase):
    def setUp(self):
        fnm.clear_caches()

    def tearDown(self):
        fnm.clear_caches()

    def test_01_header_duration_parser_formats_and_safety(self):
        # 1) Plain FLAC & ID3v2-wrapped FLAC
        flac = _make_flac_bytes(44100, int(round(1234.5 * 44100)))
        self.assertAlmostEqual(fnm._parse_image_duration_from_header(flac), 1234.5, places=3)
        flac_id3 = _make_flac_bytes(48000, int(round(987.25 * 48000)), id3_prefix=512)
        self.assertAlmostEqual(fnm._parse_image_duration_from_header(flac_id3), 987.25, places=3)

        # 2) WAV standard size & 0xFFFFFFFF streaming size (uses total_bytes)
        wav = _make_wav_bytes(176400, 176400 * 600)
        self.assertAlmostEqual(fnm._parse_image_duration_from_header(wav), 600.0, places=3)
        wav_inf = _make_wav_bytes(176400, 0, stream_sentinel=True)
        # data chunk body starts at offset 44: 44 + 176400 * 321.5 bytes
        self.assertAlmostEqual(fnm._parse_image_duration_from_header(wav_inf, total_bytes=44 + int(176400 * 321.5)), 321.5, places=2)

        # 3) Monkey's Audio APE v3.98+
        ape = _make_ape_bytes(44100, 73728, 22050, 500)
        expected_ape = ((500 - 1) * 73728 + 22050) / 44100.0
        self.assertAlmostEqual(fnm._parse_image_duration_from_header(ape), expected_ape, places=3)

        # 4) Reject junk/too short/older unsupported cleanly
        self.assertEqual(fnm._parse_image_duration_from_header(b''), 0.0)
        self.assertEqual(fnm._parse_image_duration_from_header(b'not-audio-at-all-1234'), 0.0)

        # 5) Security invariant: thinksmart_fnmusic.py must NEVER import subprocess or invoke ffprobe directly
        src = pathlib.Path(fnm.__file__).read_text('utf-8')
        tree = ast.parse(src)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        self.assertNotIn('subprocess', imported)
        self.assertNotIn('ffprobe', src)

    def test_02_fnmusic_cue_http_range_multidisc_and_fallback(self):
        # Spin up a tiny HTTP server simulating fnOS Music with both FLAC header Range and malformed header (Tier-2 test)
        flac_img = _make_flac_bytes(44100, int(round(754.0 * 44100))) + (b'\x00' * 128000)
        flac_nd = _make_flac_bytes(44100, int(round(469.0 * 44100))) + (b'\x00' * 128000)
        opaque_img = b'OPQ0' + b'\x00' * 2048
        requests_seen = []

        # Disc 1 (240s + 2s + 250s + 2s + 260s = 754.0s), intentionally returned unsorted on API!
        album_rows = {
            'alb-cue-1': [
                {
                    'guid': 'trk-3', 'title': '第三首', 'duration': 260000, 'isCue': True,
                    'discNo': 1, 'trackNo': 3, 'album': {'guid': 'alb-cue-1', 'name': '整轨测试'},
                    'audioSpec': {'path': '/CD1/CDImage.flac', 'size': len(flac_img), 'format': 'FLAC'},
                },
                {
                    'guid': 'trk-1', 'title': '第一首', 'duration': 240000, 'isCue': True,
                    'discNo': 1, 'trackNo': 1, 'album': {'guid': 'alb-cue-1', 'name': '整轨测试'},
                    'audioSpec': {'path': '/CD1/CDImage.flac', 'size': len(flac_img), 'format': 'FLAC'},
                },
                {
                    'guid': 'trk-2', 'title': '第二首', 'duration': 250000, 'isCue': True,
                    'discNo': 1, 'trackNo': 2, 'album': {'guid': 'alb-cue-1', 'name': '整轨测试'},
                    'audioSpec': {'path': '/CD1/CDImage.flac', 'size': len(flac_img), 'format': 'FLAC'},
                },
                {
                    'guid': 'trk-d2-1', 'title': 'CD2第一首', 'duration': 180000, 'isCue': True,
                    'discNo': 2, 'trackNo': 1, 'album': {'guid': 'alb-cue-1', 'name': '整轨测试'},
                    'audioSpec': {'path': '/CD2/CDImage.flac', 'size': len(flac_img) - 1, 'format': 'FLAC'},
                },
                {
                    'guid': 'trk-d2-2', 'title': 'CD2第二首', 'duration': 200000, 'isCue': True,
                    'discNo': 2, 'trackNo': 2, 'album': {'guid': 'alb-cue-1', 'name': '整轨测试'},
                    'audioSpec': {'path': '/CD2/CDImage.flac', 'size': len(flac_img) - 1, 'format': 'FLAC'},
                },
            ],
            'alb-opaque': [
                {
                    'guid': 'opq-1', 'title': '旧APE-1', 'duration': 200000, 'isCue': True,
                    'trackNo': 1, 'album': {'guid': 'alb-opaque', 'name': '旧镜像'},
                    'audioSpec': {'path': '/CDImage.ape', 'size': len(opaque_img)},
                },
                {
                    'guid': 'opq-2', 'title': '旧APE-2', 'duration': 210000, 'isCue': True,
                    'trackNo': 2, 'album': {'guid': 'alb-opaque', 'name': '旧镜像'},
                    'audioSpec': {'path': '/CDImage.ape', 'size': len(opaque_img)},
                },
            ],
            'alb-sliced': [
                {
                    'guid': 'sl-1', 'title': '已切1', 'duration': 400000, 'isCue': True,
                    'trackNo': 1, 'album': {'guid': 'alb-sliced', 'name': '服务端已分轨'},
                    'audioSpec': {'path': '/track1.flac', 'size': len(flac_img)},
                },
                {
                    'guid': 'sl-2', 'title': '已切2', 'duration': 400000, 'isCue': True,
                    'trackNo': 2, 'album': {'guid': 'alb-sliced', 'name': '服务端已分轨'},
                    'audioSpec': {'path': '/track1.flac', 'size': len(flac_img)},
                },
            ],
            # fnOS lists rows with discNo null after disc 1 on some CUE albums (e.g. 许巍《那一年》)
            'alb-null-disc': [
                {
                    'guid': 'nd-1', 'title': '第一首', 'duration': 100000, 'isCue': True,
                    'discNo': 1, 'trackNo': 1, 'album': {'guid': 'alb-null-disc', 'name': '缺碟号'},
                    'audioSpec': {'path': '/ND/CDImage.flac', 'size': len(flac_nd), 'format': 'FLAC'},
                },
                {
                    'guid': 'nd-2', 'title': '第二首', 'duration': 110000, 'isCue': True,
                    'discNo': 1, 'trackNo': 2, 'album': {'guid': 'alb-null-disc', 'name': '缺碟号'},
                    'audioSpec': {'path': '/ND/CDImage.flac', 'size': len(flac_nd), 'format': 'FLAC'},
                },
                {
                    'guid': 'nd-4', 'title': '第四首', 'duration': 130000, 'isCue': True,
                    'discNo': 1, 'trackNo': 4, 'album': {'guid': 'alb-null-disc', 'name': '缺碟号'},
                    'audioSpec': {'path': '/ND/CDImage.flac', 'size': len(flac_nd), 'format': 'FLAC'},
                },
                {
                    'guid': 'nd-3', 'title': '第三首', 'duration': 120000, 'isCue': True,
                    'discNo': None, 'trackNo': 3, 'album': {'guid': 'alb-null-disc', 'name': '缺碟号'},
                    'audioSpec': {'path': '/ND/CDImage.flac', 'size': len(flac_nd), 'format': 'FLAC'},
                },
            ],
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                if length:
                    self.rfile.read(length)
                requests_seen.append(('POST', self.path, bool(self.headers.get('authx'))))
                body = json.dumps({'code': 0, 'data': {'userToken': 'tok-r60'}}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                sp = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(sp.query)
                requests_seen.append(('GET', sp.path, self.headers.get('Range', ''), bool(self.headers.get('authx'))))
                if sp.path == '/music/api/v1/track/album-detail/list':
                    aid = (qs.get('albumGUID') or [''])[0]
                    rows = album_rows.get(aid, [])
                    body = json.dumps({'code': 0, 'data': {'list': rows}}).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if sp.path == '/music/api/v1/track/stream':
                    gid = (qs.get('guid') or [''])[0]
                    payload = opaque_img if gid.startswith('opq-') else (flac_nd if gid.startswith('nd-') else flac_img)
                    rng = self.headers.get('Range', '')
                    if rng.startswith('bytes=0-'):
                        end = min(len(payload) - 1, int(rng.split('-')[1]))
                        chunk = payload[:end + 1]
                        self.send_response(206)
                        self.send_header('Content-Type', 'audio/flac')
                        self.send_header('Content-Range', f'bytes 0-{end}/{len(payload)}')
                        self.send_header('Content-Length', str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                    else:
                        self.send_response(200)
                        self.send_header('Content-Type', 'audio/flac')
                        self.send_header('Content-Length', str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                    return
                self.send_response(404)
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()
        try:
            port = srv.server_address[1]
            sub = {
                'enabled': True, 'protocol': 'fnmusic', 'name': '飞牛',
                'url': f'http://127.0.0.1:{port}', 'username': 'u1', 'subsonic_password': 'p1',
            }
            with mock.patch.object(ss, '_is_allowed_subsonic_host', return_value=True), \
                 mock.patch.object(ss, '_is_forbidden_ip', return_value=False):
                # 1) Album listing includes album_id & is_cue, and triggers pre-warm
                trks, err = fnm.get_playlist_tracks_checked(sub, 'album:alb-cue-1', timeout=5.0)
                self.assertIsNone(err)
                self.assertTrue(trks[0]['is_cue'])
                self.assertEqual(trks[0]['album_id'], 'alb-cue-1')

                # 2) Track 1/2/3 calculate exact uniform pregap = (754 - (240+250+260)) / 2 = 2.0s
                #    Track 3 must NOT depend on unsorted API order: start = 240 + 2 + 250 + 2 = 494.0
                r1 = fnm.get_cue_range(sub, 'trk-1', 'alb-cue-1', timeout=5.0)
                r2 = fnm.get_cue_range(sub, 'trk-2', 'alb-cue-1', timeout=5.0)
                r3 = fnm.get_cue_range(sub, 'trk-3', 'alb-cue-1', timeout=5.0)
                self.assertAlmostEqual(r1['start'], 0.0, places=2)
                self.assertAlmostEqual(r2['start'], 242.0, places=2)
                self.assertAlmostEqual(r3['start'], 494.0, places=2)
                self.assertAlmostEqual(r3['duration'], 260.0, places=2)

                # Verify authx was sent on every stream probe request!
                stream_reqs = [x for x in requests_seen if x[1] == '/music/api/v1/track/stream']
                self.assertTrue(stream_reqs and all(x[3] for x in stream_reqs))

                # CD2 is grouped independently by (path, size) -> starts at 0.0 and 180.0 + gap
                rd2 = fnm.get_cue_range(sub, 'trk-d2-1', 'alb-cue-1', timeout=5.0)
                self.assertAlmostEqual(rd2['start'], 0.0, places=2)

                # 2b) Rows whose discNo is null belong on disc 1: the album list and the CUE
                #     offsets must both order by (disc or 1, trackNo), not by the server's row order.
                trks_nd, err_nd = fnm.get_playlist_tracks_checked(sub, 'album:alb-null-disc', timeout=5.0)
                self.assertIsNone(err_nd)
                self.assertEqual([t['subsonic_id'] for t in trks_nd], ['nd-1', 'nd-2', 'nd-3', 'nd-4'])
                # Image 469s, sum(100+110+120+130)=460s -> uniform gap 3.0s: starts 0, 103, 216, 339
                self.assertAlmostEqual(fnm.get_cue_range(sub, 'nd-2', 'alb-null-disc', timeout=5.0)['start'], 103.0, places=2)
                self.assertAlmostEqual(fnm.get_cue_range(sub, 'nd-3', 'alb-null-disc', timeout=5.0)['start'], 216.0, places=2)
                self.assertAlmostEqual(fnm.get_cue_range(sub, 'nd-4', 'alb-null-disc', timeout=5.0)['start'], 339.0, places=2)

                # 3) Future-proof server slicing: file_dur (754s) < sum(400+400) - 5s -> returns None (no double slice)
                self.assertIsNone(fnm.get_cue_range(sub, 'sl-2', 'alb-sliced', timeout=5.0))

                # 4) Tier-1 miss on opaque format during pre-warm must NOT poison cache;
                #    subsequent Tier-2 callback gets invoked and resolves gap = 414 - 410 = 4.0s!
                fnm._warm_album_cue(sub, 'alb-opaque', timeout=5.0)
                self.assertNotIn((fnm._cfg_sig(sub), 'alb-opaque'), fnm._CUE_ALBUM_CACHE)

                tier2_calls = []
                def fake_tier2(sid, to):
                    tier2_calls.append(sid)
                    return 414.0

                cfg_wrap = {'fnmusic': sub}
                rop2 = ss.get_cue_range(cfg_wrap, 'opq-2', source='fnmusic', album_id='alb-opaque', probe_duration=fake_tier2)
                self.assertEqual(tier2_calls, ['opq-1'])
                self.assertAlmostEqual(rop2['start'], 204.0, places=2)
                self.assertAlmostEqual(rop2['duration'], 210.0, places=2)

                # 5) Complete probe failure uses short 30s TTL instead of 1800s cache poisoning
                fnm.clear_caches()
                rop_fail = fnm.get_cue_range(sub, 'opq-2', 'alb-opaque', timeout=5.0, probe_duration=lambda _s, _t: 0.0)
                self.assertAlmostEqual(rop_fail['start'], 200.0, places=2)
                cached_ent = fnm._CUE_ALBUM_CACHE[(fnm._cfg_sig(sub), 'alb-opaque')]
                self.assertLessEqual(cached_ent[1], 30.0)
        finally:
            srv.shutdown()
            srv.server_close()


class QQMusicCueEngineAndFrontendTests(unittest.TestCase):
    def test_03_qqmusic_cue_serialization_decode_args_and_loopback_probe(self):
        try:
            import asyncio
            from aiohttp import test_utils
        except ImportError:
            self.skipTest('aiohttp not installed in this python environment')

        with tempfile.TemporaryDirectory() as td:
            tp = pathlib.Path(td)
            qq_dir = tp / 'qqmusic'
            qq_dir.mkdir(parents=True, exist_ok=True)
            qqm = _load_qqmusic_mod(qq_dir)

            # 1) HTTP /api/music/play_tracks sanitization + status() + session persistence
            fn_item = {
                'mid': 'fn:t3', 'title': '第三首', 'artist': '歌手', 'album': '专辑',
                'is_subsonic': True, 'subsonic_id': 't3', 'nas_source': 'fnmusic',
                'is_cue': True, 'album_id': 'alb-123', 'duration': 260,
            }
            bad_aid = dict(fn_item, mid='fn:t4', subsonic_id='t4', album_id='../bad!')

            async def run_http():
                with mock.patch.object(qqm.QQMusicEngine, '_start_current_track', return_value=None):
                    app = qqm.make_app()
                    async with test_utils.TestClient(test_utils.TestServer(app)) as cli:
                        resp = await cli.post('/api/music/play_tracks', json={'tracks': [fn_item, bad_aid], 'index': 0})
                        self.assertEqual(resp.status, 200)
                        dj = await resp.json()
                        self.assertTrue(dj['ok'])
                        st = await (await cli.get('/api/music/status')).json()
                        self.assertTrue(st['track'].get('is_cue'))
                        self.assertEqual(st['track'].get('album_id'), 'alb-123')
                        self.assertTrue(st['queue'][0].get('is_cue'))
                        self.assertEqual(st['queue'][0].get('album_id'), 'alb-123')
                        self.assertNotIn('album_id', st['queue'][1])

            asyncio.run(run_http())

            pub = qqm.QQMusicEngine._public_track(fn_item)
            self.assertTrue(pub.get('is_cue'))
            self.assertEqual(pub.get('album_id'), 'alb-123')

            # 2) _save_session_locked + _start_decoder passes cue_start/cue_duration without mutating track, uses loopback probe, disables whole-file dur overwrite
            eng = qqm.QQMusicEngine()
            with eng._lock:
                eng.queue = [dict(fn_item)]
                eng.index = 0
                eng.playing = True
                eng.paused = False
            eng.save_session()
            sess_data = json.loads(qqm.SESSION_PATH.read_text('utf-8'))
            self.assertTrue(sess_data['queue'][0].get('is_cue'))
            self.assertEqual(sess_data['queue'][0].get('album_id'), 'alb-123')
            decode_calls = []
            popen_cmds = []

            class _FakeProbeProc:
                def __init__(self, out):
                    self._out = out
                def poll(self):
                    return 0
                def communicate(self, timeout=None):
                    return self._out, ''
                def kill(self):
                    pass
                def wait(self, timeout=None):
                    return 0

            def fake_decode(gen, track, seek_sec, *, ticket='', nas_config=None, cue_start=0.0, cue_duration=0.0):
                decode_calls.append((seek_sec, ticket, cue_start, cue_duration, dict(track)))

            def fake_get_cue(cfg, sid, timeout=6.0, source=None, album_id='', probe_duration=None):
                d = probe_duration(sid, timeout)
                self.assertAlmostEqual(d, 754.0, places=2)
                return {'start': 494.0, 'duration': 260.0}

            fn_cfg = {
                'subsonic': {'enabled': False},
                'fnmusic': {'enabled': True, 'protocol': 'fnmusic', 'url': 'http://192.168.1.20:5666', 'username': 'u', 'subsonic_password': 'p'},
                'smb': {'enabled': False},
            }
            with mock.patch.object(qqm, 'load_config', return_value=fn_cfg), \
                 mock.patch.object(qqm.subsonic, 'get_cue_range', side_effect=fake_get_cue), \
                 mock.patch.object(qqm.subprocess, 'Popen', side_effect=lambda cmd, **_kw: popen_cmds.append(cmd) or _FakeProbeProc('754.0\n')), \
                 mock.patch.object(eng, '_decode_worker', side_effect=fake_decode):
                with eng._lock:
                    gen = eng._gen
                eng._start_decoder(gen, dict(fn_item, duration=0), 12.5)

            self.assertEqual(len(popen_cmds), 1)
            self.assertIn('http://127.0.0.1:8091/internal/nas-stream/', popen_cmds[0][-1])
            self.assertIn('http,tcp', popen_cmds[0])
            self.assertEqual(len(decode_calls), 1)
            self.assertAlmostEqual(decode_calls[0][0], 12.5, places=2)
            self.assertAlmostEqual(decode_calls[0][2], 494.0, places=2)
            self.assertAlmostEqual(decode_calls[0][3], 260.0, places=2)
            self.assertNotIn('_cue_start', decode_calls[0][4])
            # Temporary probe ticket must be completely cleaned up
            with qqm._NAS_STREAM_LOCK:
                self.assertEqual(len(qqm._NAS_STREAMS), 0)

            # 3) _decode_worker builds exact ffmpeg -ss / -t for CUE play & seek, and preserves old args for non-CUE
            ff_cmds = []
            class _FakeDecProc:
                def __init__(self, cmd):
                    ff_cmds.append(cmd)
                    self.stdin = None
                    self.stdout = None
                    self.stderr = None
                def poll(self):
                    return 0
                def kill(self):
                    pass
                def wait(self, timeout=None):
                    return 0

            with mock.patch.object(qqm, 'load_config', return_value=fn_cfg), \
                 mock.patch.object(qqm.subprocess, 'Popen', side_effect=lambda cmd, **_kw: _FakeDecProc(cmd)), \
                 mock.patch.object(eng, '_readinto_exact', return_value=0), \
                 mock.patch.object(eng, '_advance_on_eof'):
                eng._decode_worker(gen, dict(fn_item), 0.0, ticket='tkt1', nas_config=fn_cfg['fnmusic'], cue_start=494.0, cue_duration=260.0)
                eng._decode_worker(gen, dict(fn_item), 45.0, ticket='tkt2', nas_config=fn_cfg['fnmusic'], cue_start=494.0, cue_duration=260.0)
                eng._decode_worker(gen, dict(fn_item, is_cue=False), 45.0, ticket='tkt3', nas_config=fn_cfg['fnmusic'], cue_start=0.0, cue_duration=0.0)

            self.assertEqual(len(ff_cmds), 3)
            # Play track 3 from start -> -ss 494.000, -t 260.000
            self.assertEqual(ff_cmds[0][ff_cmds[0].index('-ss') + 1], '494.000')
            self.assertEqual(ff_cmds[0][ff_cmds[0].index('-t') + 1], '260.000')
            # Seek +45s into track 3 -> -ss 539.000, -t 215.000
            self.assertEqual(ff_cmds[1][ff_cmds[1].index('-ss') + 1], '539.000')
            self.assertEqual(ff_cmds[1][ff_cmds[1].index('-t') + 1], '215.000')
            # Non-CUE track -> -ss 45.0, NO -t
            self.assertEqual(ff_cmds[2][ff_cmds[2].index('-ss') + 1], '45.0')
            self.assertNotIn('-t', ff_cmds[2])

    def test_04_qqmusic_album_wall_list_view_ui_and_js(self):
        html = QQMUSIC_HTML.read_text('utf-8')
        for marker in (
            '.sub-album-grid.list {',
            '.sub-album-grid.list .sub-album-arrow',
            'id="btnLibAlbumView"',
            'ts_lib_album_view',
            'toggleLibAlbumView()',
            'libAlbumViewBtnLabel()',
        ):
            self.assertIn(marker, html, f'missing marker {marker}')

        jsc = shutil.which('jsc') or (
            '/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc'
            if os.path.exists('/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc')
            else None
        )
        if not jsc:
            return

        # Extract <script> blocks and run JS syntax + behavioral simulation for album list/grid toggle
        scripts = re.findall(r'<script[^>]*>([\s\S]*?)</script>', html)
        self.assertTrue(scripts)
        with tempfile.TemporaryDirectory() as td:
            tp = pathlib.Path(td)
            combined_js = tp / 'syntax_check.js'
            combined_js.write_text('new Function(' + json.dumps('\n'.join(scripts)) + ');\nprint("JS_SYNTAX_OK");', encoding='utf-8')
            r_syn = subprocess.run([jsc, str(combined_js)], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_syn.returncode, 0, r_syn.stderr or r_syn.stdout)
            self.assertIn('JS_SYNTAX_OK', r_syn.stdout)

            # Behavioral JS harness for selectLibNasAlbums + toggleLibAlbumView + localStorage
            idx_start = html.index('const LIB_ALBUM_PAGE = 48')
            idx_end = html.index('function openLibAlbum(idx)')
            snippet = html[idx_start:idx_end]
            # Keep only toggle + selectLibNasAlbums snippet cleanly by slicing the helper funcs directly
            m_toggle = re.search(r"let libAlbumView = [\s\S]*?\n\}", snippet)
            m_albums = re.search(r"async function selectLibNasAlbums[\s\S]*$", snippet)
            self.assertIsNotNone(m_toggle)
            self.assertIsNotNone(m_albums)

            harness = tp / 'behavior.js'
            harness.write_text(f"""
const store = {{}};
const localStorage = {{
  getItem: k => (k in store ? store[k] : null),
  setItem: (k, v) => {{ store[k] = String(v); }},
}};
const els = {{}};
function mkEl(id) {{
  return {{ id, style: {{}}, textContent: '', innerHTML: '', firstChild: null, querySelector: () => null }};
}}
['btnLibBackAlbums', 'btnLibAlbumSort', 'btnLibAlbumView', 'libTitle', 'libSub', 'libContentBox'].forEach(k => els[k] = mkEl(k));
const document = {{ getElementById: id => els[id] || null }};
let libSource = 'fnmusic', libReqSeq = 0, libAlbumType = 'newest', libNasView = '';
const LIB_ALBUM_PAGE = 48;
const NAS_DEFAULT_NAMES = {{ subsonic: 'NAS音乐', fnmusic: '飞牛音乐', smb: 'SMB共享' }};
const libNasViewBySrc = {{ fnmusic: 'fnmusic:albums' }};
const libAlbumSortBySrc = {{ fnmusic: 'newest' }};
const myNasSources = {{ fnmusic: {{ active: true, name: '飞牛音乐' }} }};
const myNasPlaylists = {{ fnmusic: [{{ id: 'fnmusic:albums', count: 2 }}] }};
const subAlbumsCacheBySrc = {{
  fnmusic: {{
    sort: 'newest', more: false,
    list: [
      {{ name: '整轨专辑A', artist: '歌手甲', year: 1998, song_count: 10, pl_id: 'fnmusic:album:a1' }},
      {{ name: '整轨专辑B', artist: '歌手乙', year: 2001, song_count: 8, pl_id: 'fnmusic:album:a2' }},
    ],
  }},
}};
const isNasNetSource = () => true;
const activeNasSource = () => libSource;
const renderLibNasSubChips = () => {{}};
const libAlbumSortsForProto = () => [['newest', '最近添加']];
const setLibPlayBtnsVisible = () => {{}};
const cleanName = s => String(s || '');
const esc = s => String(s || '');
const safeImg = s => '';
const icon = id => `<svg>${{id}}</svg>`;
const setListEmpty = (box, h) => {{ box.innerHTML = h; }};
const listMoreHtml = () => '';
const watchListMore = () => {{}};
const api = async () => ({{ albums: [] }});

{m_toggle.group(0)}
{m_albums.group(0)}

async function main() {{
  await selectLibNasAlbums(false, 'fnmusic');
  if (els.btnLibAlbumView.textContent !== '列表' || els.btnLibAlbumView.style.display !== 'inline-flex') {{
    throw new Error('Expected grid mode button label 列表, got ' + els.btnLibAlbumView.textContent);
  }}
  if (els.libContentBox.innerHTML.indexOf('sub-album-grid"') < 0 || els.libContentBox.innerHTML.indexOf('sub-album-grid list') >= 0) {{
    throw new Error('Expected grid container initially: ' + els.libContentBox.innerHTML);
  }}
  toggleLibAlbumView();
  if (store.ts_lib_album_view !== 'list') throw new Error('localStorage not updated to list');
  if (els.btnLibAlbumView.textContent !== '封面') throw new Error('Expected list mode button label 封面');
  if (els.libContentBox.innerHTML.indexOf('class="sub-album-grid list"') < 0 || els.libContentBox.innerHTML.indexOf('sub-album-arrow') < 0) {{
    throw new Error('Expected list container and arrow markup: ' + els.libContentBox.innerHTML);
  }}
  toggleLibAlbumView();
  if (store.ts_lib_album_view !== 'grid' || els.btnLibAlbumView.textContent !== '列表') {{
    throw new Error('Failed to toggle back to grid');
  }}
  print('JS_BEHAVIOR_OK');
}}
main().catch(e => {{ print(String(e)); quit(1); }});
""", encoding='utf-8')
            r_beh = subprocess.run([jsc, str(harness)], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_beh.returncode, 0, r_beh.stderr or r_beh.stdout)
            self.assertIn('JS_BEHAVIOR_OK', r_beh.stdout)


if __name__ == '__main__':
    unittest.main(verbosity=2)
