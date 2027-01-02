#!/opt/thinksmart-addons/venv/bin/python
"""r152（Claude 2027-01-02）：AirPlay 去重、统一主音量、无元数据新曲清旧信息。

三件事都在真实模块/页面上验证（不连网、不碰服务）：
- UxPlay 增加 -db -0.001:0，旧版不支持时自动丢掉；手机滑块/设备滑块/硬件音量键都落到默认输出主音量；
- 元数据文件变空（或 no data / NUL）持续约 0.8 秒、或进度总时长显示换曲后约 1.2 秒没有新元数据，
  清掉上一首残留的标题/歌手/封面（airplay-now.json / airplay-cover.jpg）；
- 音乐页与全屏页 AirPlay 只保留一处播放状态，歌手行不拼专辑，无歌手时不占行，
  无歌词时歌词区第一行用 desc/歌手/默认说明而不是重复歌名。
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_r101_photo_frame_claude_20261222 import fn, run_js  # noqa: E402
from test_music_page import music_page  # noqa: E402

REPO_ROOT = HERE.parents[1]
_CAND_BIN = REPO_ROOT / 'device' / 'system' / 'bin'
IS_REPO = _CAND_BIN.is_dir()
SYSTEM_BIN = _CAND_BIN if IS_REPO else Path('/usr/local/bin')
WRAPPER = SYSTEM_BIN / 'thinksmart-airplay.py'
WEB = (REPO_ROOT / 'device' / 'qqmusic' / 'web') if (REPO_ROOT / 'device' / 'qqmusic' / 'web' / 'index.html').is_file() else Path('/usr/local/share/thinksmart-qqmusic')
PAGE = music_page(WEB / 'index.html') if (WEB / 'index.html').is_file() else ''
CSS = (WEB / 'full_player.css').read_text(encoding='utf-8') if (WEB / 'full_player.css').is_file() else ''

for _p in (str(SYSTEM_BIN), '/usr/local/bin', '/opt/thinksmart/client/current'):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)


def load_wrapper():
    loader = importlib.machinery.SourceFileLoader('ts_airplay_r152', str(WRAPPER))
    spec = importlib.util.spec_from_loader('ts_airplay_r152', loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class FakeOpener:
    class _Resp:
        def __init__(self, body=b'{"ok": true}'):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return self.body

    def __init__(self, body=b'{"ok": true}', fail=False):
        self.body = body
        self.fail = fail
        self.req = None

    def open(self, req, timeout=None):
        self.req = req
        if self.fail:
            raise OSError('offline')
        return self._Resp(self.body)


@unittest.skipUnless(WRAPPER.is_file(), 'wrapper not found')
class WrapperVolumeTest(unittest.TestCase):
    def setUp(self):
        self.ap = load_wrapper()
        self.ap.get_deterministic_mac = lambda: '02:00:00:00:00:01'
        self.ap.get_airplay_name = lambda: 'ThinkSmart'
        self.td = tempfile.TemporaryDirectory()
        p = Path(self.td.name)
        self.ap._AIRPLAY_NOW_PATH = p / 'airplay-now.json'
        self.ap._AIRPLAY_META_PATH = p / 'airplay-meta.txt'
        self.ap._AIRPLAY_COVER_PATH = p / 'airplay-cover.jpg'
        self.ap.MIRROR_FLAG_PATH = p / 'mirror.flag'
        self.ap._reset_airplay_meta()

    def tearDown(self):
        self.td.cleanup()

    def test_uxplay_db_flag_is_added_and_old_uxplay_drops_it(self):
        help_174 = 'Usage: uxplay\n-n name\n-db l[:h]\n-taper\n-md file\n'
        o174 = self.ap.parse_uxplay_help(help_174)
        with mock.patch.object(self.ap, 'uxplay_supported_options', return_value=o174):
            cmd = self.ap.build_cmd(False)
        self.assertIn('-db', cmd)
        self.assertEqual(cmd[cmd.index('-db') + 1], '-0.001:0')
        with mock.patch.object(self.ap, 'uxplay_supported_options', return_value={'-n': 1}):
            old = self.ap.build_cmd(False)
        self.assertNotIn('-db', old)
        self.assertNotIn('-0.001:0', old)

    def test_get_master_volume_reads_wpctl(self):
        out = mock.Mock(stdout='Volume: 0.68\n', returncode=0)
        with mock.patch.object(self.ap.subprocess, 'run', return_value=out) as run:
            self.assertEqual(self.ap._get_master_volume(), 68)
        self.assertEqual(run.call_args[0][0][:3], ['wpctl', 'get-volume', '@DEFAULT_AUDIO_SINK@'])
        with mock.patch.object(self.ap.subprocess, 'run', side_effect=OSError('no wpctl')):
            self.assertIsNone(self.ap._get_master_volume())

    def test_set_master_volume_prefers_client_api_and_falls_back_to_wpctl(self):
        opener = FakeOpener()
        with mock.patch.object(self.ap, '_NO_PROXY_OPENER', opener), \
             mock.patch.object(self.ap.subprocess, 'run') as run:
            self.assertTrue(self.ap._set_master_volume(42))
        self.assertEqual(opener.req.full_url, 'http://127.0.0.1:8090/api/volume')
        self.assertEqual(json.loads(opener.req.data), {'volume': 42})
        run.assert_not_called()

        opener = FakeOpener(fail=True)
        ok = mock.Mock(returncode=0)
        with mock.patch.object(self.ap, '_NO_PROXY_OPENER', opener), \
             mock.patch.object(self.ap.subprocess, 'run', return_value=ok) as run:
            self.assertTrue(self.ap._set_master_volume(35))
        self.assertEqual(run.call_args[0][0], ['wpctl', 'set-volume', '@DEFAULT_AUDIO_SINK@', '0.35'])

    def test_phone_slider_sets_master_not_uxplay_gain(self):
        self.ap._focus_snapshot = lambda: {'phase': 'audio', 'connected': True, 'playing': True,
                                           'volume': 100, 'muted': False, 'mute_reason': '',
                                           'local_preempt': False}
        self.ap._alarm_active = lambda: False
        self.ap._get_master_volume = lambda: 100
        self.ap._set_master_volume = mock.Mock(return_value=True)
        self.ap._focus_set = mock.Mock()
        self.ap._set_uxplay_volume = mock.Mock()
        self.ap._handle_uxplay_line('AirPlay volume: -3.0 dB, slider 60%')
        self.ap._set_master_volume.assert_called_once_with(60)
        self.ap._focus_set.assert_called_once_with(volume=60, volume_override=False)
        self.ap._set_uxplay_volume.assert_not_called()

    def test_phone_slider_is_ignored_while_local_owns_audio(self):
        self.ap._focus_snapshot = lambda: {'phase': 'audio', 'connected': True, 'playing': False,
                                           'volume': 50, 'muted': True, 'mute_reason': 'local',
                                           'local_preempt': True}
        self.ap._alarm_active = lambda: False
        self.ap._set_master_volume = mock.Mock()
        self.ap._focus_set = mock.Mock()
        self.ap._handle_uxplay_line('AirPlay volume: slider 30%')
        self.ap._set_master_volume.assert_not_called()
        self.ap._focus_set.assert_not_called()

    def test_ui_volume_control_sets_master_for_any_active_session(self):
        snap = {'phase': 'mirror', 'connected': True, 'playing': False, 'volume': 80,
                'muted': False, 'mute_reason': '', 'local_preempt': False}
        self.ap._focus_snapshot = lambda: dict(snap)
        self.ap._focus_set = mock.Mock(side_effect=lambda **kw: snap.update(kw))
        self.ap._set_master_volume = mock.Mock(return_value=True)
        res = self.ap._airplay_control('volume', 'qqmusic', 55)
        self.assertEqual(res, {'ok': True, 'airplay': True, 'volume': 55})
        self.ap._set_master_volume.assert_called_once_with(55)
        self.ap._focus_set.assert_called_once_with(volume=55, volume_override=False)
        self.ap._set_master_volume = mock.Mock(return_value=False)
        res = self.ap._airplay_control('volume', 'qqmusic', 55)
        self.assertEqual((res['ok'], res['error'], res.get('airplay_hold')), (False, 'volume', True))

    def test_fresh_session_seeds_volume_from_master(self):
        snap = {'connected': False, 'phase': 'idle', 'playing': False}
        calls = []

        def fake_set(**kw):
            calls.append(kw)
            snap.update(kw)

        self.ap._focus_snapshot = lambda: dict(snap)
        self.ap._focus_set = fake_set
        self.ap._get_master_volume = lambda: 68
        self.ap._alarm_active = lambda: False
        self.ap._local_playing = lambda: False
        self.ap._read_dacp = mock.Mock()
        self.ap._set_uxplay_mute = mock.Mock()
        self.ap._set_uxplay_volume = mock.Mock()
        self.ap.pause_conflicting_media = mock.Mock()
        self.ap._safe_unlink = mock.Mock()
        self.ap._focus_airplay_start()
        self.assertEqual(calls[0]['volume'], 68)
        self.assertEqual(calls[0]['volume_override'], False)
        self.ap._set_uxplay_volume.assert_called_once_with(100)

    def test_watchdog_syncs_hardware_volume_and_polls_metadata(self):
        snap = {'phase': 'audio', 'connected': True, 'playing': True, 'progress_seen': False,
                'volume': 100, 'dacp_ready': True, 'last_audio': 999999.0, 'end_at': 0.0,
                'muted': False, 'volume_override': False}

        class Stop:
            n = 0

            def wait(self, t):
                self.n += 1
                return self.n > 1

        def fake_set(**kw):
            snap.update(kw)

        self.ap._focus_snapshot = lambda: dict(snap)
        self.ap._focus_set = mock.Mock(side_effect=fake_set)
        self.ap._get_master_volume = lambda: 68
        self.ap._poll_airplay_meta_watch = mock.Mock()
        self.ap._write_session = mock.Mock()
        self.ap._alarm_active = lambda: False
        self.ap._focus_watchdog(Stop())
        self.ap._focus_set.assert_any_call(volume=68, volume_override=False)
        self.ap._poll_airplay_meta_watch.assert_called_once_with(True)


@unittest.skipUnless(WRAPPER.is_file(), 'wrapper not found')
class WrapperMetadataTest(unittest.TestCase):
    def setUp(self):
        self.ap = load_wrapper()
        self.td = tempfile.TemporaryDirectory()
        p = Path(self.td.name)
        self.ap._AIRPLAY_NOW_PATH = p / 'airplay-now.json'
        self.ap._AIRPLAY_META_PATH = p / 'airplay-meta.txt'
        self.ap._AIRPLAY_COVER_PATH = p / 'airplay-cover.jpg'
        self.ap._reset_airplay_meta()
        self.now = 1000.0
        self.time_patch = mock.patch.object(self.ap.time, 'time', side_effect=lambda: self.now)
        self.time_patch.start()

    def tearDown(self):
        self.time_patch.stop()
        self.td.cleanup()

    def _now_json(self):
        return json.loads(self.ap._AIRPLAY_NOW_PATH.read_text(encoding='utf-8'))

    def test_blank_metadata_file_clears_previous_track_and_cover(self):
        self.ap._flush_airplay_meta('旧歌', 'title')
        self.ap._flush_airplay_meta('旧歌手', 'artist')
        self.ap._flush_airplay_meta('44.1kHz ALAC Stereo', 'format')
        self.ap._AIRPLAY_COVER_PATH.write_bytes(b'\x89PNG' + b'0' * 91)
        self.ap._AIRPLAY_META_PATH.write_text('', encoding='utf-8')
        self.now = 1001.0
        self.ap._poll_airplay_meta_watch(True)
        self.assertTrue(self.ap._AIRPLAY_NOW_PATH.exists(), 'first blank poll only starts the timer')
        self.now = 1001.9
        self.ap._poll_airplay_meta_watch(True)
        self.assertFalse(self.ap._AIRPLAY_NOW_PATH.exists())
        self.assertFalse(self.ap._AIRPLAY_COVER_PATH.exists(), '95-byte placeholder cover is dropped')
        self.assertEqual(self.ap._AIRPLAY_MEDIA['title'], '')

    def test_no_data_and_nul_metadata_are_blank(self):
        self.assertFalse(self.ap._airplay_meta_text_usable('\x00'))
        self.assertFalse(self.ap._airplay_meta_text_usable('no data\n'))
        self.assertFalse(self.ap._airplay_meta_text_usable('Title:   \nArtist:\n'))
        self.assertTrue(self.ap._airplay_meta_text_usable('Title: 晴天\nArtist: 周杰伦\n'))

    def test_partial_new_metadata_after_clear_does_not_keep_old_artist(self):
        self.ap._flush_airplay_meta('旧歌', 'title')
        self.ap._flush_airplay_meta('旧歌手', 'artist')
        self.ap._AIRPLAY_META_PATH.write_text('', encoding='utf-8')
        self.now = 1001.0
        self.ap._poll_airplay_meta_watch(True)
        self.now = 1001.9
        self.ap._poll_airplay_meta_watch(True)
        self.now = 1002.0
        self.ap._flush_airplay_meta('新歌只有标题', 'title')
        d = self._now_json()
        self.assertEqual(d['title'], '新歌只有标题')
        self.assertEqual(d['artist'], '', 'previous artist must not leak into the new track')
        self.assertFalse(self.ap._AIRPLAY_NOW_PATH.read_text(encoding='utf-8').find('旧') >= 0)

    def test_progress_duration_change_without_metadata_clears_after_grace(self):
        self.ap._flush_airplay_meta('旧歌', 'title')
        self.ap._flush_airplay_meta('旧歌手', 'artist')
        self.ap._AIRPLAY_META_PATH.write_text('Title: 旧歌\nArtist: 旧歌手\n', encoding='utf-8')
        self.now = 1010.0
        self.ap._note_airplay_progress(120.0, 200.0)
        self.now = 1011.0
        self.ap._note_airplay_progress(0.0, 150.0)
        self.assertTrue(self.ap._AIRPLAY_NOW_PATH.exists(), 'grace period gives new metadata time to arrive')
        self.now = 1012.4
        self.ap._poll_airplay_meta_watch(True)
        self.assertFalse(self.ap._AIRPLAY_NOW_PATH.exists())
        self.assertEqual(self.ap._AIRPLAY_MEDIA['title'], '')

    def test_new_metadata_after_progress_boundary_replaces_old_track(self):
        self.ap._flush_airplay_meta('旧歌', 'title')
        self.ap._flush_airplay_meta('旧歌手', 'artist')
        self.ap._AIRPLAY_META_PATH.write_text('Title: 旧歌\nArtist: 旧歌手\n', encoding='utf-8')
        self.now = 1020.0
        self.ap._note_airplay_progress(100.0, 200.0)
        self.now = 1021.0
        self.ap._note_airplay_progress(0.0, 150.0)
        self.now = 1021.5
        self.ap._flush_airplay_meta('新歌', 'title')
        d = self._now_json()
        self.assertEqual(d['title'], '新歌')
        self.assertEqual(d['artist'], '')
        self.now = 1023.0
        self.ap._poll_airplay_meta_watch(True)
        d = self._now_json()
        self.assertEqual(d['title'], '新歌', 'arriving metadata cancels stale clear')

    def test_artist_slash_and_lyric_titles_keep_real_song_name(self):
        self.now = 1100.0
        self.ap._flush_airplay_meta('认了吧', 'album')
        self.now = 1100.1
        self.ap._flush_airplay_meta('陈奕迅/爱情转移 (电影《爱情呼叫转移》主题曲)', 'artist')
        for i, line in enumerate(('爱情不停站 想开往地老天荒', '需要多勇敢',
                                  '把一个人的温暖 转移到另一个的胸膛', '最美的平凡')):
            self.now = 1101.0 + i * 5
            self.ap._flush_airplay_meta(line, 'title')
        d = self._now_json()
        self.assertEqual(d['title'], '爱情转移')
        self.assertEqual(d['artist'], '陈奕迅')
        self.assertEqual(d['lyric'], '最美的平凡')
        self.assertTrue(d['title_is_lyric'])
        self.assertEqual(self.ap._artist_parts('AC/DC', {})[1], '')
        self.assertEqual(self.ap._artist_parts('周杰伦/晴天', {})[:2], ('周杰伦', '晴天'))

    def test_transient_blank_read_does_not_wipe_or_reset_metadata(self):
        self.now = 1200.0
        self.ap._flush_airplay_meta('认了吧', 'album')
        self.ap._flush_airplay_meta('陈奕迅/爱情转移 (电影《爱情呼叫转移》主题曲)', 'artist')
        self.ap._flush_airplay_meta('爱情不停站 想开往地老天荒', 'title')
        self.ap._AIRPLAY_META_PATH.write_text('', encoding='utf-8')
        self.ap._poll_airplay_meta_watch(True)
        self.assertFalse(self.ap._META_WATCH['pending_meta_reset'])
        self.assertEqual(self.ap._AIRPLAY_MEDIA['artist'], '陈奕迅')
        self.assertEqual(self.ap._AIRPLAY_MEDIA['title'], '爱情转移')
        self.now = 1200.4
        self.ap._AIRPLAY_META_PATH.write_text(
            'Album: 认了吧\nArtist: 陈奕迅/爱情转移 (电影《爱情呼叫转移》主题曲)\nTitle: 需要多勇敢\n',
            encoding='utf-8')
        self.ap._poll_airplay_meta_watch(True)
        self.now = 1200.5
        self.ap._flush_airplay_meta('需要多勇敢', 'title')
        d = self._now_json()
        self.assertEqual((d['title'], d['artist']), ('爱情转移', '陈奕迅'))

    def test_metadata_dedup_replays_fields_after_reset(self):
        line = 'Artist: 陈奕迅/爱情转移 (电影《爱情呼叫转移》主题曲)'
        last = {}
        self.ap._should_log_uxplay_line(line, last)
        self.assertEqual(self.ap._AIRPLAY_MEDIA['title'], '爱情转移')
        self.ap._clear_airplay_track_meta('test')
        self.assertEqual(self.ap._AIRPLAY_MEDIA['artist'], '')
        self.assertTrue(self.ap._should_log_uxplay_line(line, last))
        self.assertEqual(self.ap._AIRPLAY_MEDIA['artist'], '陈奕迅')
        self.assertEqual(self.ap._AIRPLAY_MEDIA['title'], '爱情转移')

    def test_metadata_between_progress_lines_is_not_cleared(self):
        self.ap._flush_airplay_meta('旧歌', 'title')
        self.now = 1030.0
        self.ap._note_airplay_progress(100.0, 200.0)
        self.now = 1031.0
        self.ap._flush_airplay_meta('新歌', 'title')
        self.now = 1031.2
        self.ap._note_airplay_progress(0.0, 150.0)
        self.now = 1033.0
        self.ap._poll_airplay_meta_watch(True)
        self.assertEqual(self._now_json()['title'], '新歌')

    def test_rapid_artist_switch_clears_previous_song_title_even_within_3s(self):
        self.now = 1300.0
        self.ap._flush_airplay_meta('暖一杯茶', 'album')
        self.now = 1300.1
        self.ap._flush_airplay_meta('邵帅', 'artist')
        self.ap._flush_airplay_meta('暖一杯茶', 'title')
        self.now = 1300.5
        self.ap._flush_airplay_meta('码渡星河', 'artist')
        self.ap._flush_airplay_meta('3.5小时吃透36页', 'title')
        self.now = 1300.8
        self.ap._flush_airplay_meta('邵帅/暖一杯茶', 'artist')
        self.ap._flush_airplay_meta('母带工程师: 姜北生@S.A.G', 'title')
        self.assertEqual(self.ap._AIRPLAY_MEDIA['title'], '暖一杯茶')
        # 上一首换歌不到 1 秒后又换到下一首（抖音视频只有作者和文案，没有歌名）。
        self.now = 1301.0
        self.ap._flush_airplay_meta('西格玛男人', 'artist')
        self.now = 1301.1
        self.ap._flush_airplay_meta('我的手机又要无敌了！！！', 'title')
        d = self._now_json()
        self.assertEqual(d['title'], '我的手机又要无敌了！！！')
        self.assertEqual(d['artist'], '西格玛男人')
        self.assertEqual(d['lyric'], '')
        self.assertFalse(d['title_is_lyric'])
        raw = self.ap._AIRPLAY_NOW_PATH.read_text(encoding='utf-8')
        self.assertNotIn('暖一杯茶', raw)
        self.assertNotIn('邵帅', raw)

    def test_old_metadata_shortly_before_track_boundary_does_not_suppress_clear(self):
        self.now = 1400.0
        self.ap._flush_airplay_meta('旧歌手/旧歌', 'artist')
        self.ap._flush_airplay_meta('旧歌', 'title')
        self.ap._AIRPLAY_META_PATH.write_text('Artist: 旧歌手/旧歌\nTitle: 旧歌\n', encoding='utf-8')
        self.ap._note_airplay_progress(10.0, 200.0)
        # 上一首结束前 0.3 秒还在进歌词，不能因此把新曲当成“元数据已到”。
        self.now = 1400.7
        self.ap._flush_airplay_meta('旧歌的下一句歌词', 'title')
        self.assertEqual(self.ap._AIRPLAY_MEDIA['title'], '旧歌')
        self.now = 1401.0
        self.ap._note_airplay_progress(0.0, 150.0)
        self.now = 1402.3
        self.ap._poll_airplay_meta_watch(True)
        self.assertFalse(self.ap._AIRPLAY_NOW_PATH.exists())
        self.assertEqual(self.ap._AIRPLAY_MEDIA['title'], '')


class UiSourceTest(unittest.TestCase):
    def test_airplay_dedup_rules_are_present(self):
        self.assertIn('id="npBadges"', PAGE)
        self.assertIn('body.ap-track #npQuality', CSS)
        self.assertIn('body.ap-track #npStateTag', CSS)
        self.assertIn('body.ap-track .badge-row.no-artist', CSS)
        self.assertIn('html[data-full][data-bare]:root body.ap-track #npStateTag', CSS)
        self.assertIn("document.body.classList.toggle('ap-track', isAirPlayTrk);", PAGE)
        self.assertIn("document.body.classList.toggle('ap-track', isAp);", PAGE)
        self.assertIn('isApTrack ? (st.track.artist || \'\')', PAGE)
        self.assertIn("isAp ? (t.artist || '')", PAGE)
        self.assertIn("classList.toggle('no-artist', !artistText)", PAGE)

    def test_airplay_lyrics_head_does_not_repeat_title(self):
        code = r"""
const state = { playing: true, track: { mid: 'airplay', is_live: true, title: '晴天', artist: '周杰伦', desc: '叶惠美', lyric: '', title_is_lyric: false } };
let renderedMid = '', renderedLrcCount = 0, lastActiveLrcIdx = -1, lrcEls = [], lrcCenterRaf = 0, lrcUserTouchUntil = 0;
let cachedRawLrcMid = '', cachedRawLrcLen = -1, cachedCleanLrc = [];
const box = { innerHTML: '', children: [] };
const document = { getElementById: id => id === 'lyricsBox' ? box : { textContent: '', classList: { add() {}, remove() {}, toggle() {} } } };
const cancelLrcScroll = () => {}, centerActiveLyric = () => {}, monoNow = () => 1, requestAnimationFrame = f => 0, wakeRadioHint = () => '';
const r = {};
""" + fn(PAGE, 'esc') + '\n' + fn(PAGE, 'renderLyrics') + r"""
renderLyrics([], 0, '__ap__');
r.withArtist = box.innerHTML;
state.track = { mid: 'airplay', is_live: true, title: 'AirPlay 音频', artist: '', desc: '来自手机的音乐', lyric: '', title_is_lyric: false };
renderLyrics([], 0, '__ap2__');
r.neutral = box.innerHTML;
state.track = { mid: 'airplay', is_live: true, title: '晴天', artist: '周杰伦', desc: '叶惠美', lyric: '故事的小黄花', title_is_lyric: true };
renderLyrics([], 0, '__ap3__');
r.lyric = box.innerHTML;
state.playing = false;
renderLyrics([], 0, '__ap4__');
r.paused = box.innerHTML;
globalThis.out = r;
"""
        got = run_js(self, code)
        self.assertIn('叶惠美', got['withArtist'])
        self.assertIn('AirPlay 播放中', got['withArtist'])
        self.assertNotIn('晴天', got['withArtist'], 'lyric area head must not repeat the top title')
        self.assertIn('来自手机的音乐', got['neutral'])
        self.assertNotIn('AirPlay 音频', got['neutral'])
        self.assertIn('故事的小黄花', got['lyric'])
        self.assertIn('AirPlay 播放中', got['lyric'])
        self.assertNotIn('叶惠美', got['lyric'], 'with real lyric the desc line is replaced by lyric')
        self.assertIn('AirPlay 已暂停', got['paused'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
