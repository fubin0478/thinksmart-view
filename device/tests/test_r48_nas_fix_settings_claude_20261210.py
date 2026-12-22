#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-10 Claude r31：飞牛音乐 / SMB 共享修好以后不能再坏的地方，和设置 → 音乐页的地址栏。
只用假服务器，不碰真实的 NAS、账号和播放状态。"""
import importlib.util
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

DEV = pathlib.Path(__file__).resolve().parent.parent


def _first(*paths):
    return next((p for p in map(pathlib.Path, paths) if p.exists()), pathlib.Path(paths[-1]))


BIN = _first('/usr/local/bin/thinksmart_smb_music.py', DEV / 'system/bin/thinksmart_smb_music.py').parent
sys.path.insert(0, str(BIN))
import thinksmart_fnmusic as fnm  # noqa: E402
import thinksmart_smb_music as smbm  # noqa: E402
import thinksmart_subsonic as ss  # noqa: E402

V2 = _first('/opt/thinksmart/client/current/web/v2/settings.js', DEV / 'xiaozhi-client/web/v2/settings.js').parent
QQ_HTML = _first('/usr/local/share/thinksmart-qqmusic/index.html', DEV / 'qqmusic/web/index.html')
QQ_PY = _first('/usr/local/bin/thinksmart-qqmusic.py', DEV / 'qqmusic/thinksmart-qqmusic.py')
ADMIN = _first('/usr/local/share/thinksmart-admin/index.html', DEV / 'admin/web/index.html')


class Stat:
    def __init__(self, is_dir, size=0, mtime=1):
        self.st_mode = (stat.S_IFDIR if is_dir else stat.S_IFREG) | 0o644
        self.st_size, self.st_mtime, self.st_ino = size, mtime, 1


class Entry:
    def __init__(self, name, is_dir):
        self.name, self._dir = name, is_dir

    def is_dir(self, follow_symlinks=False):
        return self._dir

    def is_file(self, follow_symlinks=False):
        return not self._dir

    def stat(self, follow_symlinks=False):
        return Stat(self._dir, 1000)


class Smb:
    """A share held in a dict: {'': ['Rock/', 'a.mp3'], 'Rock': ['b.mp3']}. delay: seconds per folder."""
    ROOT = r'\\192.168.1.30\music'

    def __init__(self, tree, delay=0.0):
        self.tree, self.delay, self.down, self.seen = tree, delay, None, []
        outer = self

        class ClientConfig:
            def __init__(self, **_kw):
                pass
        self.ClientConfig = ClientConfig
        self.outer = outer

    def _rel(self, unc):
        assert unc.startswith(self.ROOT), unc
        return unc[len(self.ROOT):].strip('\\').replace('\\', '/')

    def stat(self, unc, **kw):
        self.seen.append(kw)
        if self.down:
            raise self.down
        rel = self._rel(unc)
        if rel in self.tree:
            return Stat(True)
        d, _, n = rel.rpartition('/')
        if n in self.tree.get(d, ()):
            return Stat(False, 1000)
        raise FileNotFoundError(2, 'No such file or directory', unc)

    def scandir(self, unc, **_kw):
        if self.down:
            raise self.down
        rel, names = self._rel(unc), None
        names = self.tree.get(rel)
        if names is None:
            raise FileNotFoundError(2, 'No such file or directory', unc)
        time.sleep(self.delay)
        items = [Entry(n.rstrip('/'), n.endswith('/')) for n in names]

        class Ctx:
            def __enter__(self):
                return iter(items)

            def __exit__(self, *_a):
                return False

            def __iter__(self):
                return iter(items)

            def close(self):
                pass
        return Ctx()

    def open_file(self, unc, **_kw):
        self.stat(unc)
        return io.BytesIO(b'ID3' + b'\0' * 997)


def cfg(url='smb://192.168.1.30/music', **kw):
    return {'enabled': True, 'protocol': 'smb', 'name': 'SMB共享', 'url': url, 'username': '', 'subsonic_password': '', **kw}


class with_share:
    def __init__(self, smb):
        self.ps = [mock.patch.object(smbm, '_import_smbclient', return_value=smb),
                   mock.patch.object(ss, '_is_allowed_subsonic_host', return_value=True),
                   mock.patch.object(ss, '_is_forbidden_ip', return_value=False)]

    def __enter__(self):
        ss.clear_caches()
        for p in self.ps:
            p.start()

    def __exit__(self, *_a):
        for p in self.ps:
            p.stop()
        ss.clear_caches()


class Addresses(unittest.TestCase):
    def test_prefilled_start_is_empty_and_a_whole_address_after_it_counts(self):
        http = {'http://': '', 'https://': '', ' http:// ': '', 'http:': '', None: '', '': '',
                'http://192.168.1.10:4533': 'http://192.168.1.10:4533', '192.168.1.10:4533': 'http://192.168.1.10:4533',
                'http://http://192.168.1.10:4533/': 'http://192.168.1.10:4533', 'http://https://nas.example.com/m/rest': 'https://nas.example.com/m'}
        for raw, want in http.items():
            self.assertEqual(ss.validate_subsonic_url(raw, resolve_dns=False), (want, None), raw)
        smb = {'smb://': '', 'smb:': '', '': '', 'smb://192.168.1.10/music': 'smb://192.168.1.10/music',
               'smb://smb://192.168.1.10/music/': 'smb://192.168.1.10/music', '192.168.1.10/music': 'smb://192.168.1.10/music',
               'smb://\\\\192.168.1.10\\music\\流行': 'smb://192.168.1.10/music/流行', r'\\192.168.1.10\music': 'smb://192.168.1.10/music'}
        for raw, want in smb.items():
            self.assertEqual(smbm.validate_smb_url(raw, resolve_dns=False), (want, None), raw)
        for raw in ('smb://192.168.1.10', 'http://192.168.1.10/music', 'smb://192.168.1.10/a/../b'):
            self.assertIsNone(smbm.validate_smb_url(raw, resolve_dns=False)[0], raw)

    def test_saving_only_the_start_keeps_a_source_empty(self):
        for src, raw in (('subsonic', 'http://'), ('fnmusic', 'http://'), ('smb', 'smb://')):
            norm, err = ss.normalize_subsonic_config({'enabled': False, 'url': raw, 'username': '', 'name': ''}, None, source=src)
            self.assertIsNone(err)
            self.assertEqual(norm['url'], '')
            self.assertFalse(ss.public_subsonic_config(norm, source=src)['configured'])
            self.assertIsNotNone(ss.normalize_subsonic_config({'enabled': True, 'url': raw}, None, source=src)[1])


class SmbShare(unittest.TestCase):
    def test_accounts_sign_guests_do_not(self):
        self.assertIs(smbm._smb_kwargs(cfg(username='a', subsonic_password='b'), 445, 5.0)['require_signing'], True)
        guest = smbm._smb_kwargs(cfg(), 445, 5.0)
        self.assertEqual((guest['require_signing'], guest['username'], guest['password']), (False, 'Guest', ''))

    def test_titles_and_artists_from_file_names(self):
        def read(files, folder, parent=''):
            n = smbm._naming_of(files)
            return [smbm._parse_filename(f, folder, parent, *n)[:2] for f in files]
        self.assertEqual(read(['01 - Beyond - 海阔天空.flac', '02 - Beyond - 光辉岁月.flac'], '精选'), [('海阔天空', 'Beyond'), ('光辉岁月', 'Beyond')])
        self.assertEqual(read(['01 七里香.flac', '02 借口.flac'], '七里香', '周杰伦'), [('七里香', '周杰伦'), ('借口', '周杰伦')])
        self.assertEqual(read(['晴天 - 周杰伦.mp3', '稻香 - 周杰伦.mp3'], '下载'), [('晴天', '周杰伦'), ('稻香', '周杰伦')])
        self.assertEqual(read(['Beyond-海阔天空.mp3'], '下载'), [('海阔天空', 'Beyond')])
        self.assertEqual(read(['7 Years.mp3'], 'Lukas Graham')[0][0], '7 Years')

    def test_lists_songs_folders_and_survives_a_missing_server(self):
        smb = Smb({'': ['Rock/', '.hidden/', '散曲.mp3', 'a.txt'], 'Rock': ['10 十.mp3', '2 二.mp3', 'cover.jpg'], '.hidden': ['x.mp3']})
        with with_share(smb):
            pls, err = smbm.get_playlists(cfg())
            self.assertIsNone(err)
            self.assertEqual([(p['id'], p['count']) for p in pls[:2]], [('smb:random', 3), ('smb:albums', 2)])
            rock = next(p for p in pls if p['name'] == 'Rock')
            tracks, err = smbm.get_playlist_tracks_checked(cfg(), rock['id'])
            self.assertEqual([t['title'] for t in tracks], ['二', '十'])
            self.assertTrue(all(t['cover'] for t in tracks))
            smb.down = OSError(113, 'No route to host')
            pls2, err2 = smbm.get_playlists(cfg(), force=True)
            self.assertEqual([p['id'] for p in pls2], [p['id'] for p in pls])     # the last list stays, plus the reason
            self.assertTrue(err2)
            with self.assertRaises(Exception) as cm:
                smbm.open_stream(cfg(), tracks[0]['subsonic_id'])
            self.assertFalse(getattr(cm.exception, 'song_only', False))

    def test_a_song_that_is_gone_is_only_that_song(self):
        smb = Smb({'': ['a.mp3', 'b.mp3']})
        with with_share(smb):
            songs, err = smbm.search_songs_checked(cfg(), 'a')
            self.assertIsNone(err)
            smb.tree[''] = ['b.mp3']
            with self.assertRaises(smbm.SmbSongError) as cm:
                smbm.open_stream(cfg(), songs[0]['subsonic_id'])
            self.assertTrue(cm.exception.song_only)

    def test_a_big_share_answers_before_everything_is_read(self):
        tree = {'': [f'd{i}/' for i in range(60)], **{f'd{i}': [f'{i}.mp3'] for i in range(60)}}
        smb = Smb(tree, delay=0.1)
        with with_share(smb):
            t0 = time.monotonic()
            pls, err = smbm.get_playlists(cfg())
            took = time.monotonic() - t0
            self.assertIsNone(err)
            self.assertLess(took, 3.2)
            self.assertGreater(len(pls), 2)
            self.assertLess(len(pls), 62)
            st = smbm.scan_state(cfg())
            self.assertTrue(st['scanning'])
            self.assertIn('已找到', st['note'])
            end = time.monotonic() + 15
            while smbm.scan_state(cfg())['scanning'] and time.monotonic() < end:
                time.sleep(0.1)
            self.assertEqual(len(smbm.get_playlists(cfg())[0]), 62)


class SongOrServer(unittest.TestCase):
    """One missing song is skipped, an unreachable server stops the music and says why."""

    def test_subsonic_answers(self):
        import http.server
        state = {}

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_GET(self):
                code, ctype, body = state['r']
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        sub = {'enabled': True, 'protocol': 'subsonic', 'url': f'http://127.0.0.1:{srv.server_address[1]}', 'username': 'u', 'subsonic_password': 'p'}

        def fail(code, ctype, body):
            state['r'] = (code, ctype, body)
            with self.assertRaises(Exception) as cm:
                ss.open_stream(sub, 's1', 'lossless').close()
            return bool(getattr(cm.exception, 'song_only', False)), str(cm.exception)

        def err(n):
            return json.dumps({'subsonic-response': {'status': 'failed', 'error': {'code': n, 'message': 'x'}}}).encode()
        try:
            with mock.patch.object(ss, '_is_allowed_subsonic_host', return_value=True), mock.patch.object(ss, '_is_forbidden_ip', return_value=False):
                self.assertTrue(fail(404, 'text/plain', b'')[0])
                self.assertTrue(fail(200, 'application/json', err(70))[0])
                gone, text = fail(200, 'application/json', err(40))
                self.assertFalse(gone)
                self.assertTrue(text)
                state['r'] = (200, 'audio/mpeg', b'ID3data')
                with ss.open_stream(sub, 's1', 'lossless') as r:
                    self.assertEqual(r.read(), b'ID3data')
        finally:
            srv.shutdown()
            srv.server_close()

    def test_player_retries_the_song_then_rests_and_skips_a_missing_one(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {'QQMUSIC_CFG_DIR': td}):
            spec = importlib.util.spec_from_file_location('ts_qq_r48', str(QQ_PY))
            qq = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(qq)
            eng = qq.engine
            songs = [{'mid': f'smb:{i}', 'title': str(i), 'artist': 'x', 'subsonic_id': f'smb_{i}', 'is_subsonic': True, 'nas_source': 'smb'} for i in range(4)]
            started = []
            with mock.patch.object(eng, '_start_current_track', side_effect=lambda pos, gen: started.append(eng.index)), \
                 mock.patch.object(eng, '_save_session_safe'), mock.patch.object(eng, '_send_aec_flush'), mock.patch.object(qq.time, 'sleep'):
                def fails(text, only):
                    e = ss.SongError(text) if only else RuntimeError(text)
                    eng.note_nas_problem(songs[eng.index]['subsonic_id'], e)
                    eng._advance_on_eof(eng._gen, force_next=True)
                eng.queue, eng.index, eng.playing, eng.paused, eng.play_mode, eng._fail_streak = list(songs), 1, True, False, 'loop', 0
                fails('连不上', False)
                self.assertEqual((started, eng.index, eng.paused), ([1], 1, False))
                fails('连不上', False)
                self.assertEqual((started, eng.index, eng.paused), ([1], 1, True))
                eng.paused, eng._fail_streak = False, 0
                started.clear()
                fails('没有这首歌', True)
                self.assertEqual((started, eng.index, eng.paused), ([2], 2, False))
            t = getattr(eng, '_defer_save_timer', None)
            if t is not None:
                t.cancel()


class Pages(unittest.TestCase):
    def js(self, code, expr):
        # the page's own engine: gi belongs to the system python, not to the venv
        run = ("import sys, gi; gi.require_version('JavaScriptCore', '4.1')\nfrom gi.repository import JavaScriptCore as J\n"
               "c = J.Context.new(); v = c.evaluate(sys.stdin.read(), -1); e = c.get_exception(); print('ERR ' + e.get_message() if e else v.to_string())")
        try:
            r = subprocess.run(['/usr/bin/python3', '-c', run], input=code + '\nJSON.stringify(' + expr + ')', capture_output=True, text=True, timeout=20)
        except OSError:
            r = None
        if r is None or r.returncode:
            self.skipTest('no JavaScriptCore here')
        self.assertFalse(r.stdout.startswith('ERR '), r.stdout)
        return json.loads(r.stdout)

    def test_settings_address_box(self):
        s = (V2 / 'settings.js').read_text('utf-8')
        self.assertEqual(re.findall(r"defName: '(\S+?)',[^\n]*? head: '(\S+?)'", s), [('NAS音乐', 'http://'), ('飞牛音乐', 'http://'), ('SMB共享', 'smb://')])
        a = s.index('  function nasUrlValue(raw) {')
        code = "const NAS_META={subsonic:{head:'http://'},smb:{head:'smb://'}};" + s[a:s.index('  const nasErr', a)]
        cases = [['subsonic', 'http://', '', 'http://'], ['subsonic', '', '', 'http://'], ['subsonic', 'http://192.168.1.10:4533', 'http://192.168.1.10:4533', 'http://192.168.1.10:4533'],
                 ['subsonic', '192.168.1.10:4533', '192.168.1.10:4533', 'http://192.168.1.10:4533'], ['subsonic', 'nas:4533', 'nas:4533', 'http://nas:4533'],
                 ['subsonic', 'http://https://a.b', 'https://a.b', 'https://a.b'], ['smb', 'smb://', '', 'smb://'], ['smb', 'smb://smb://10.0.0.2/m', 'smb://10.0.0.2/m', 'smb://10.0.0.2/m'],
                 ['smb', '//10.0.0.2/m', '//10.0.0.2/m', 'smb://10.0.0.2/m']]
        got = self.js(code, json.dumps([c[:2] for c in cases]) + '.map(([s,v])=>[nasUrlValue(v),nasUrlShown(s,v)])')
        self.assertEqual(got, [c[2:] for c in cases])

    def test_pages_open_each_other_at_the_right_source(self):
        s, app, qq = (V2 / 'settings.js').read_text('utf-8'), (V2 / 'app.js').read_text('utf-8'), QQ_HTML.read_text('utf-8')
        self.assertIn("'ts-settings-part'", app)
        self.assertIn("addEventListener('ts-settings-part'", s)
        self.assertIn('`${section}:${nasSource}`', qq)
        self.assertIn("'openLib-' + src", s)
        self.assertIn('/^openLib(?:-|$)/', qq)
        for src in ('subsonic', 'fnmusic', 'smb'):
            self.assertRegex('openLib-' + src, r'^[a-zA-Z0-9_-]{1,24}$')     # what home_overlay.js lets through

    def test_admin_console_has_the_same_starts(self):
        a = ADMIN.read_text('utf-8')
        self.assertEqual(re.findall(r"(?m)^  \w+: \{ name: '(\S+?)',.*? head: '(\S+?)'", a), [('NAS音乐', 'http://'), ('飞牛音乐', 'http://'), ('SMB共享', 'smb://')])
        i = a.index('function adminNasUrl(raw) {')
        got = self.js(a[i:a.index('\n}\n', i) + 3], "['http://','smb://','http://http://a:1','smb://10.0.0.2/m'].map(adminNasUrl)")
        self.assertEqual(got, ['', '', 'http://a:1', 'smb://10.0.0.2/m'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
