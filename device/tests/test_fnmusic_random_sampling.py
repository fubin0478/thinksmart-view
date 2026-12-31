#!/usr/bin/env python3
"""Tests for fnOS Music cross-page random sampling and library total subtitle."""
from __future__ import annotations

import json
import pathlib
import random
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
import thinksmart_subsonic as ss


def _make_track(idx: int) -> dict:
    return {
        'guid': f'g-{idx:04d}',
        'title': f'Song {idx}',
        'artists': [{'name': f'Artist {idx % 7}'}],
        'album': {'guid': f'a-{idx:04d}', 'name': f'Album {idx}', 'coverId': ''},
        'duration': 180000,
        'accessStatus': 0,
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


class FnMusicRandomSamplingTests(unittest.TestCase):
    def setUp(self):
        fnm.clear_caches()

    def tearDown(self):
        fnm.clear_caches()

    def test_two_page_library_samples_uniformly_across_both_pages(self):
        all_rows = [_make_track(i) for i in range(1, 214)]
        calls: list[int] = []

        def fake_api(sub, method, path, params=None, body=None, timeout=6.0):
            self.assertEqual(path, '/track/list')
            pg = int((params or {}).get('page', 1))
            sz = int((params or {}).get('size', 200))
            calls.append(pg)
            start = (pg - 1) * sz
            return {'total': len(all_rows), 'list': all_rows[start:start + sz]}

        sub = _fake_sub()
        page2_hits = 0
        with mock.patch.object(fnm, '_api', side_effect=fake_api):
            rng = random.Random(42)
            with mock.patch.object(fnm.random, 'shuffle', side_effect=rng.shuffle):
                for _ in range(10):
                    calls.clear()
                    tracks, err = fnm.get_playlist_tracks_checked(sub, 'fnmusic:random')
                    self.assertIsNone(err)
                    self.assertEqual(len(tracks), 80)
                    self.assertEqual(len({t['mid'] for t in tracks}), 80)
                    self.assertEqual(calls, [1, 2])
                    if any(int(t['subsonic_id'].split('-')[1]) > 200 for t in tracks):
                        page2_hits += 1

        self.assertGreater(page2_hits, 0)
        self.assertEqual(fnm.last_track_total(sub), 213)
        self.assertEqual(ss.playlist_total({'fnmusic': sub}, 'fnmusic:random'), 213)
        self.assertEqual(ss.playlist_total({'fnmusic': sub}, 'fnmusic:starred'), 0)

    def test_large_library_samples_bounded_distinct_pages(self):
        total = 2600  # 13 pages of 200
        seen_pages: list[int] = []

        def fake_api(sub, method, path, params=None, body=None, timeout=6.0):
            pg = int((params or {}).get('page', 1))
            sz = int((params or {}).get('size', 200))
            seen_pages.append(pg)
            start = (pg - 1) * sz + 1
            end = min(total, start + sz - 1)
            return {'total': total, 'list': [_make_track(i) for i in range(start, end + 1)]}

        sub = _fake_sub()
        rng = random.Random(7)
        with mock.patch.object(fnm, '_api', side_effect=fake_api), \
             mock.patch.object(fnm.random, 'sample', side_effect=rng.sample), \
             mock.patch.object(fnm.random, 'shuffle', side_effect=rng.shuffle):
            tracks, err = fnm.get_playlist_tracks_checked(sub, 'fnmusic:random')

        self.assertIsNone(err)
        self.assertEqual(len(tracks), 80)
        self.assertEqual(len({t['mid'] for t in tracks}), 80)
        # Page 1 initial probe + up to _RANDOM_MAX_PAGES sampled pages (no duplicate page fetches)
        self.assertLessEqual(len(seen_pages), fnm._RANDOM_MAX_PAGES + 1)
        self.assertEqual(len(set(seen_pages)), len(seen_pages))
        # Tracks should span multiple pages, not all from page 1
        pages_in_result = {(int(t['subsonic_id'].split('-')[1]) - 1) // 200 + 1 for t in tracks}
        self.assertGreaterEqual(len(pages_in_result), 3)
        self.assertEqual(fnm.last_track_total(sub), total)

    def test_extra_page_error_falls_back_gracefully_to_page1(self):
        p1 = [_make_track(i) for i in range(1, 201)]

        def fake_api(sub, method, path, params=None, body=None, timeout=6.0):
            pg = int((params or {}).get('page', 1))
            if pg == 1:
                return {'total': 2600, 'list': p1}
            raise RuntimeError('timeout')

        sub = _fake_sub()
        with mock.patch.object(fnm, '_api', side_effect=fake_api), \
             mock.patch.object(fnm.random, 'sample', return_value=[3, 5, 7, 9, 11]):
            tracks, err = fnm.get_playlist_tracks_checked(sub, 'fnmusic:random')

        self.assertIsNone(err)
        self.assertEqual(len(tracks), 80)
        self.assertEqual(fnm.last_track_total(sub), 2600)

    def test_small_library_single_page(self):
        rows = [_make_track(i) for i in range(1, 36)]
        calls: list[int] = []

        def fake_api(sub, method, path, params=None, body=None, timeout=6.0):
            calls.append(int((params or {}).get('page', 1)))
            return {'total': 35, 'list': rows}

        sub = _fake_sub()
        with mock.patch.object(fnm, '_api', side_effect=fake_api):
            tracks, err = fnm.get_playlist_tracks_checked(sub, 'fnmusic:random')

        self.assertIsNone(err)
        self.assertEqual(len(tracks), 35)
        self.assertEqual(calls, [1])
        self.assertEqual(fnm.last_track_total(sub), 35)

    @unittest.skipUnless(shutil.which('node') and LIB_UI_JS.is_file(), 'requires node and library_ui.js')
    def test_library_ui_random_subtitle_shows_total_when_sampled(self):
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
let apiReply = { ok: true, tracks: [], total: 0 };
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
  srcOpen: () => {},
  renderSongRows: () => {},
  setListEmpty: () => {},
  tracksSig: arr => String(arr.length),
  api: async () => apiReply,
  setReply: r => { apiReply = r; },
  console,
});
vm.runInContext(code, ctx);
vm.runInContext(`(async () => {
  libSource = 'fnmusic';
  myNasSources.fnmusic = { active: true, name: '飞牛音乐' };
  myNasPlaylists.fnmusic = [{ id: 'fnmusic:random', name: '飞牛音乐 · 随机漫游', kind: 'random' }];
  setReply({ ok: true, tracks: Array.from({ length: 80 }, (_, i) => ({ mid: 'fn:' + i })), total: 213 });
  await selectLibNasView('fnmusic:random', null, true);
  const sampled = document.getElementById('libSub').textContent;
  await selectLibNasView('fnmusic:random', null, false);
  const cached = document.getElementById('libSub').textContent;
  setReply({ ok: true, tracks: Array.from({ length: 35 }, (_, i) => ({ mid: 'fn:' + i })), total: 35 });
  await selectLibNasView('fnmusic:random', null, true);
  const unsampled = document.getElementById('libSub').textContent;
  setReply({ ok: true, tracks: Array.from({ length: 60 }, (_, i) => ({ mid: 'sub:' + i })) });
  libSource = 'subsonic';
  myNasSources.subsonic = { active: true, name: 'NAS音乐' };
  myNasPlaylists.subsonic = [{ id: 'subsonic:random', name: 'NAS音乐 · 随机漫游', kind: 'random' }];
  await selectLibNasView('subsonic:random', null, true);
  const noTotal = document.getElementById('libSub').textContent;
  console.log(JSON.stringify({ sampled, cached, unsampled, noTotal }));
})().catch(e => { console.error(e); process.exit(1); });`, ctx);
'''
        r = subprocess.run(['node', '-e', script, str(LIB_UI_JS)], capture_output=True, text=True, check=True)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out['sampled'], '随机 80 首 · 共 213 首')
        self.assertEqual(out['cached'], '随机 80 首 · 共 213 首')
        self.assertEqual(out['unsampled'], '35 首')
        self.assertEqual(out['noTotal'], '60 首')


if __name__ == '__main__':
    unittest.main()
