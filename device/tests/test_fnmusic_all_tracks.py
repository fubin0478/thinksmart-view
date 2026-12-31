#!/usr/bin/env python3
"""Tests for fnOS Music 'all tracks' (fnmusic:all) playlist entry and UI."""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import unittest
from unittest import mock

TESTS_DIR = pathlib.Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
SYS_BIN = DEV_DIR / 'system' / 'bin'
LIB_UI_JS = DEV_DIR / 'qqmusic' / 'web' / 'library_ui.js'

if str(SYS_BIN) not in sys.path:
    sys.path.insert(0, str(SYS_BIN))

import thinksmart_fnmusic as fnm


def _make_track(idx: int, access_status: int | None = 0) -> dict:
    return {
        'guid': f'g-{idx:04d}',
        'title': f'Song {idx}',
        'artists': [{'name': f'Artist {idx % 5}'}],
        'album': {'guid': f'a-{idx:04d}', 'name': f'Album {idx}', 'coverId': ''},
        'duration': 200000,
        'accessStatus': access_status,
    }


def _fake_sub(name: str = '飞牛音乐') -> dict:
    return {
        'enabled': True,
        'protocol': 'fnmusic',
        'name': name,
        'url': 'http://192.168.88.40:5666',
        'username': 'demo',
        'subsonic_password': 'secret',
    }


class FnMusicAllTracksTests(unittest.TestCase):
    def setUp(self):
        fnm.clear_caches()

    def tearDown(self):
        fnm.clear_caches()

    def test_get_playlists_includes_all_tracks_entry(self):
        sub = _fake_sub()
        with mock.patch.object(fnm, '_api', return_value={'list': []}):
            pls, err = fnm.get_playlists(sub, force=True)
        self.assertIsNone(err)
        ids = [p['id'] for p in pls]
        self.assertIn('fnmusic:all', ids)
        all_entry = next(p for p in pls if p['id'] == 'fnmusic:all')
        self.assertEqual(all_entry['kind'], 'all')
        self.assertEqual(all_entry['nas_source'], 'fnmusic')

    def test_all_tracks_paginates_across_multiple_pages(self):
        all_rows = [_make_track(i) for i in range(1, 214)]
        calls: list[int] = []

        def fake_api(sub, method, path, params=None, body=None, timeout=6.0):
            self.assertEqual(path, '/track/list')
            pg = int((params or {}).get('page', 1))
            sz = int((params or {}).get('size', 200))
            calls.append(pg)
            start = (pg - 1) * sz
            return {'total': len(all_rows), 'list': all_rows[start:start + sz]}

        with mock.patch.object(fnm, '_api', side_effect=fake_api):
            tracks, err = fnm.get_playlist_tracks_checked(_fake_sub(), 'fnmusic:all')

        self.assertIsNone(err)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(len(tracks), 213)
        self.assertEqual(tracks[0]['subsonic_id'], 'g-0001')
        self.assertEqual(tracks[-1]['subsonic_id'], 'g-0213')

    def test_all_tracks_exact_page_boundary_does_not_overfetch(self):
        rows = [_make_track(i) for i in range(1, 201)]
        calls: list[int] = []

        def fake_api(sub, method, path, params=None, body=None, timeout=6.0):
            calls.append(int((params or {}).get('page', 1)))
            return {'total': 200, 'list': rows}

        with mock.patch.object(fnm, '_api', side_effect=fake_api):
            tracks, err = fnm.get_playlist_tracks_checked(_fake_sub(), 'fnmusic:all')

        self.assertIsNone(err)
        self.assertEqual(calls, [1])
        self.assertEqual(len(tracks), 200)

    def test_all_tracks_deduplicates_and_handles_filtered_rows(self):
        # Page 1 has 200 raw rows (198 accessible + 2 restricted); page 2 repeats g-0198 and adds 5 more
        p1 = [_make_track(i, access_status=1 if i in (10, 20) else 0) for i in range(1, 201)]
        p2 = [_make_track(198)] + [_make_track(i) for i in range(201, 206)]

        def fake_api(sub, method, path, params=None, body=None, timeout=6.0):
            pg = int((params or {}).get('page', 1))
            return {'total': 205, 'list': p1 if pg == 1 else p2}

        with mock.patch.object(fnm, '_api', side_effect=fake_api):
            tracks, err = fnm.get_playlist_tracks_checked(_fake_sub(), 'fnmusic:all')

        self.assertIsNone(err)
        self.assertEqual(len(tracks), 198 + 5)
        self.assertEqual(len({t['mid'] for t in tracks}), len(tracks))

    def test_all_tracks_caps_at_limit(self):
        total = 2500
        calls: list[int] = []

        def fake_api(sub, method, path, params=None, body=None, timeout=6.0):
            pg = int((params or {}).get('page', 1))
            sz = int((params or {}).get('size', 200))
            calls.append(pg)
            start = (pg - 1) * sz + 1
            return {'total': total, 'list': [_make_track(i) for i in range(start, start + sz)]}

        with mock.patch.object(fnm, '_api', side_effect=fake_api):
            tracks, err = fnm.get_playlist_tracks_checked(_fake_sub(), 'fnmusic:all')

        self.assertIsNone(err)
        self.assertEqual(len(tracks), fnm._ALL_TRACKS_LIMIT)
        self.assertEqual(calls, [1, 2, 3, 4, 5])

    def test_all_tracks_partial_page_failure_vs_first_page_failure(self):
        p1 = [_make_track(i) for i in range(1, 201)]

        def fail_p2(sub, method, path, params=None, body=None, timeout=6.0):
            if int((params or {}).get('page', 1)) == 1:
                return {'total': 250, 'list': p1}
            raise RuntimeError('page 2 timeout')

        with mock.patch.object(fnm, '_api', side_effect=fail_p2):
            tracks, err = fnm.get_playlist_tracks_checked(_fake_sub(), 'fnmusic:all')
        self.assertIsNone(err)
        self.assertEqual(len(tracks), 200)

        with mock.patch.object(fnm, '_api', side_effect=RuntimeError('server unreachable')):
            tracks2, err2 = fnm.get_playlist_tracks_checked(_fake_sub(), 'fnmusic:all')
        self.assertEqual(tracks2, [])
        self.assertIn('server unreachable', err2 or '')

    @unittest.skipUnless(shutil.which('node') and LIB_UI_JS.is_file(), 'requires node and library_ui.js')
    def test_library_ui_renders_all_tile_and_view(self):
        script = r'''
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
const els = {
  libSub: { textContent: '' },
  btnLibRefresh: { hidden: false },
  btnLibShuffle: { hidden: false },
  libContentBox: { firstChild: null, querySelector: () => null },
};
let apiReply = { ok: true, tracks: [] };
let lastOpen = null;
const ctx = vm.createContext({
  localStorage: { getItem: () => null, setItem: () => {} },
  document: { getElementById: id => els[id] },
  SRC: {},
  SRC_ACT: {},
  SRC_ART: { dice: () => '<dice>', heart: () => '<heart>', all: () => '<all>' },
  plTracksCache: new Map(),
  cleanName: s => String(s || ''),
  esc: s => String(s || ''),
  monoNow: () => 1000,
  srcTile: o => `<tile data-v="${o.v}" data-name="${o.name}">${o.art || ''}</tile>`,
  srcMsg: (t, m) => `<msg>${t}:${m}</msg>`,
  listMoreHtml: t => `<more>${t}</more>`,
  srcOpen: (_tab, o) => { lastOpen = o; },
  renderSongRows: () => {},
  setListEmpty: () => {},
  tracksSig: arr => String(arr.length),
  api: async () => apiReply,
  setReply: r => { apiReply = r; },
  getLastOpen: () => lastOpen,
  console,
});
vm.runInContext(code, ctx);
vm.runInContext(`(async () => {
  libSource = 'fnmusic';
  myNasSources.fnmusic = { active: true, name: '飞牛音乐' };
  myNasPlaylists.fnmusic = [
    { id: 'fnmusic:random', name: '飞牛音乐 · 随机漫游', kind: 'random' },
    { id: 'fnmusic:all', name: '飞牛音乐 · 全部歌曲', kind: 'all' },
    { id: 'fnmusic:starred', name: '飞牛音乐 · 收藏红心', kind: 'starred' },
  ];
  const wall = libWallHtml('fnmusic');
  setReply({ ok: true, tracks: Array.from({ length: 213 }, (_, i) => ({ mid: 'fn:' + i })) });
  await selectLibNasView('fnmusic:all', null, true);
  const fullSub = document.getElementById('libSub').textContent;
  const openMeta = getLastOpen();
  const refreshHidden = document.getElementById('btnLibRefresh').hidden;
  const shuffleHidden = document.getElementById('btnLibShuffle').hidden;
  setReply({ ok: true, tracks: Array.from({ length: 1000 }, (_, i) => ({ mid: 'fn:' + i })), max: 1000 });
  await selectLibNasView('fnmusic:all', null, true);
  const cappedSub = document.getElementById('libSub').textContent;
  await selectLibNasView('fnmusic:all', null, false);
  const cachedCappedSub = document.getElementById('libSub').textContent;
  console.log(JSON.stringify({ wall, fullSub, openMeta, refreshHidden, shuffleHidden, cappedSub, cachedCappedSub }));
})().catch(e => { console.error(e); process.exit(1); });`, ctx);
'''
        r = subprocess.run(['node', '-e', script, str(LIB_UI_JS)], capture_output=True, text=True, check=True)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertIn('data-v="fnmusic:all" data-name="全部歌曲"', out['wall'])
        self.assertEqual(out['openMeta']['name'], '全部歌曲')
        self.assertEqual(out['openMeta']['art'], '<all>')
        self.assertTrue(out['refreshHidden'])
        self.assertFalse(out['shuffleHidden'])
        self.assertEqual(out['fullSub'], '213 首')
        self.assertEqual(out['cappedSub'], '前 1000 首，更多请搜索')
        self.assertEqual(out['cachedCappedSub'], '前 1000 首，更多请搜索')


if __name__ == '__main__':
    unittest.main()
