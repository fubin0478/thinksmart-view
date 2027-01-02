#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-30 Claude（r145）：音乐页四个来源和全屏播放页，页面这一边。

在 node 里跑真的 sources.js、full_player.js 和主页面里的播放函数，界面、网络、时钟都是假的：
- 点封面打开列表、点封面上的播放键直接放；放着的那张再点一次是暂停；没放成时记号退回去；
- 播放列表在别处换了（语音点歌），封面上的「正在播放」就去掉；连点两张只放后一张；
- 没登录 QQ 音乐时，歌单那面墙上写着去「账号」登录（登录本身在 test_r150）；
- 全屏播放页：只有开着、露着、正在放的时候才画、才听声音；暂停后水面自己静下来就停；
- 放着歌的全屏播放页不进屏保，但到点照样息屏（和电子相框一样），暂停、关掉、盖住就放开。

不连网、不出声、不碰在跑的服务。
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import unittest

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_music_page import music_page  # noqa: E402
from test_r101_photo_frame_claude_20261222 import fn, run_js  # noqa: E402

DEV = HERE.parent
WEB = (DEV / 'qqmusic/web') if (DEV / 'qqmusic/thinksmart-qqmusic.py').is_file() else Path('/usr/local/share/thinksmart-qqmusic')
PAGE = music_page(WEB / 'index.html')
SOURCES = (WEB / 'sources.js').read_text(encoding='utf-8')
PLAYER = (WEB / 'full_player.js').read_text(encoding='utf-8')


def line(start: str) -> str:
    """One line of the page's own script."""
    m = re.search('^' + re.escape(start) + '.*$', PAGE, re.M)
    assert m, start
    return m.group(0)


STAGE = r"""
const ls = {}, localStorage = { getItem: k => k in ls ? ls[k] : null, setItem: (k, v) => { ls[k] = String(v); }, removeItem: k => { delete ls[k]; } };
let T = 100000, tid = 0; const timers = new Map();
const setTimeout = (f, ms) => { timers.set(++tid, [T + (ms || 0), f]); return tid; }, clearTimeout = id => timers.delete(id);
const performance = { now: () => T }, requestAnimationFrame = f => setTimeout(f, 16);
const run = ms => { const end = T + ms; for (;;) { let b = null; for (const [id, [at, f]] of timers) if (at <= end && (!b || at < b[1])) b = [id, at, f]; if (!b) break; timers.delete(b[0]); T = b[1]; b[2](); } T = end; };
class El {
  constructor(o = {}) { Object.assign(this, { dataset: {}, cls: new Set(), kids: [], on: {}, style: {}, attrs: {}, parts: {}, hidden: false, textContent: '', html: '', scrollTop: 0, scrollWidth: 0, clientWidth: 0 }, o); }
  get classList() { const c = this.cls; return { add: (...a) => a.forEach(x => c.add(x)), remove: (...a) => a.forEach(x => c.delete(x)), contains: x => c.has(x), toggle: (x, f) => { const on = f === undefined ? !c.has(x) : !!f; if (on) c.add(x); else c.delete(x); return on; } }; }
  get innerHTML() { return this.html; }
  set innerHTML(h) {      // of what is written only the covers and the group buttons matter here
    this.html = h;
    this.kids = [...h.matchAll(/<(?:div|button)[^>]*?class="((?:src-tile|chip)[^"]*)"([^>]*)>/g)].map(m => { const e = new El(); m[1].split(' ').forEach(x => e.cls.add(x)); for (const a of m[2].matchAll(/data-(\w+)="([^"]*)"/g)) e.dataset[a[1]] = a[2]; return e; });
  }
  addEventListener(t, f) { (this.on[t] = this.on[t] || []).push(f); }
  fire(t, e) { (this.on[t] || []).forEach(f => f(e)); }
  querySelector(s) { return s === '.chip.active' ? this.kids.find(k => k.cls.has('active')) || null : this.parts[s] || null; }
  querySelectorAll(s) { return s === '.src-tile' ? this.parts.wall.kids : []; }
  hasAttribute(k) { return k in this.attrs; } getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  setAttribute(k, v) { this.attrs[k] = String(v); } removeAttribute(k) { delete this.attrs[k]; } toggleAttribute(k, on) { if (on) this.attrs[k] = ''; else delete this.attrs[k]; }
  getBoundingClientRect() { return { left: 300, width: 40 }; }
}
let frames = 0;
const ctx = new Proxy({}, { get: (t, k) => k in t ? t[k] : k === 'clearRect' ? () => { frames++; } : () => ({ addColorStop() {} }), set: (t, k, v) => { t[k] = v; return true; } });
const ids = {}, $id = id => ids[id] || (ids[id] = new El({ id, getContext: () => ctx, width: 1, height: 1 }));
for (const [v, w] of [['viewMine', 'mineWall'], ['viewToplist', 'topWall'], ['viewAccount', 'accWall'], ['viewQueue', 'qWall']]) {
  const hd = new El({ parts: { '.src-box': new El(), '.t b': new El(), '.t span': new El() } });
  $id(v).parts = { wall: $id(w), '.src-wall': $id(w), ':scope > .src-hd': hd };
}
$id('coverImg').complete = true; $id('coverImg').src = '/c.jpg'; $id('coverImg').naturalWidth = $id('coverImg').naturalHeight = 300; $id('railClock').textContent = '20:15';
const rail = ['qq', 'ne', 'radio', 'local'].map(s => new El({ dataset: { src: s } })), pane = new El();
const document = {
  documentElement: $id('html'), getElementById: $id, createElement: () => new El({ getContext: () => ctx }),
  querySelector: s => s === '.right-pane' ? pane : null,
  querySelectorAll: s => s === '.rail .src-btn' ? rail : s === '.src-tile.busy' ? [...$id('mineWall').kids, ...$id('topWall').kids].filter(t => t.cls.has('busy')) : []
};
const posts = [], ears = [];
class EventSource { constructor(u) { this.url = u; this.readyState = 1; ears.push(this); } close() { this.readyState = 2; this.closed = true; } }
const window = { parent: { postMessage: m => posts.push(m.on) }, EventSource }, parentOrigin = () => 'http://127.0.0.1:8095';
const getComputedStyle = () => ({ getPropertyValue: n => ({ '--md': '452px', '--mx': '314px', '--wl': '544px', '--dip': '14px', '--deep': '205px' })[n] || '' });
const innerWidth = 1280, innerHeight = 800, onWin = {}, addEventListener = (t, f) => { onWin[t] = f; };
class MutationObserver { observe() {} }

/* ---- the page's own variables ---- */
let currentTab = 'mine', state = { queue: [], index: 0, playing: false, user_profile: { userId: 1 } }, accountStatusReady = true, lastBootId = 'b', clientQSeq = 1;
let myPlaylists = [{ id: 'dir_201', name: '我喜欢', count: 3 }, { id: '7', name: '长歌单', count: 40 }, { id: '8', name: '<b>短"歌单', count: 2 }];
let selectedPlId = '', myPlaylistSongs = [], toplistTracks = [], selectedTopId = 26, mutInFlight = 0, visible = true, progBase = { el: 0, dur: 0 };
const plTracksCache = new Map(), topTracksCache = new Map(), did = [], asked = [];
const songs = (n, p) => Array.from({ length: n }, (_, i) => ({ mid: p + i, title: p + i }));
let answer = async p => p.includes('playlist') ? { ok: true, tracks: songs(3, 'a') } : { ok: true };
const api = async (p, b) => { asked.push(b && b.id ? p + ' ' + b.id : p); return answer(p, b); };
const monoNow = () => T, isPageActive = () => visible, favHud = t => did.push('hud ' + t), togglePlay = () => did.push('toggle');
const selectMyPlaylist = async id => { selectedPlId = String(id); did.push('list ' + id); }, loadToplist = async id => { selectedTopId = id; did.push('chart ' + id); };
const switchTab = t => { currentTab = t; did.push('tab ' + t); if (window.fullPlayer) window.fullPlayer.tab(); srcSync(); srcMarks(); };
const beginCtrlOp = () => ({ isCurrent: () => true, done() {}, signal: null }), clearPendingSeek = () => {}, previewTrackOptimistic = t => { state.track = t; }, packPlayTracks = (l, i) => ({ tracks: l, index: i }), pollStatus = async () => srcMarks();
const syncProgTrackW = () => did.push('refit'), paintProgress = () => {}, centerActiveLyric = () => {}, closeSleepMenu = () => {}, nasSourceBadge = () => '柜子';
const tap = async (tile, what) => { pane.fire('click', { target: { closest: s => s === '.src-tile' ? tile : s === '.src-play' && what === 'play' ? {} : null } }); for (let i = 0; i < 30; i++) await 0; };
const now = (over = {}) => { state = { ...state, ...over }; clientQSeq++; srcMarks(); };      // what the next status brings: another queue
const tile = i => $id('mineWall').kids[i], look = () => $id('mineWall').kids.map(t => (t.cls.has('on') ? 'on' : '') + (t.cls.has('run') ? '+run' : '')).join();
"""


class Case(unittest.TestCase):
    maxDiff = None

    def js(self, body: str, player: bool = False):
        page = '\n'.join([fn(PAGE, n) for n in ('icon', 'esc', 'safeImg', 'cleanName', 'playCurrentList')] + [line('const errText = '), line('const tracksSig = ')])
        code = '(async () => {' + STAGE + page + '\n' + SOURCES + (PLAYER if player else '') + '\nconst r = {};\n' + body + '\nglobalThis.out = r;\n})().catch(e => { globalThis.out = { error: String(e && e.stack || e).slice(0, 600) }; });'
        got = run_js(self, code)
        self.assertNotIn('error', got)
        return got


class SourcesTest(Case):
    def test_a_tap_on_the_cover_opens_and_on_its_button_plays(self):
        got = self.js("""
renderMineWall(); srcSync();
r.names = $id('mineWall').kids.map(t => t.dataset.v);
await tap(tile(1)); r.open = [$id('viewMine').dataset.page, did.slice(), asked.slice()];
srcBack(); r.back = [$id('viewMine').dataset.page || '', selectedPlId];
await tap(tile(1), 'play'); r.play = [$id('viewMine').dataset.page || '', asked.slice(), look()];
now({ queue: songs(3, 'a'), playing: true, track: songs(1, 'a')[0] }); r.running = [look(), rail.map(b => b.cls.has('now'))];
await tap(tile(1), 'play'); r.again = [did.slice(-1), asked.length];""")
        self.assertEqual(got['names'], ['dir_201', '7', '8'], '「我喜欢」总在第一张')
        self.assertEqual(got['open'], ['list', ['list 7'], []], 'opening a list plays nothing')
        self.assertEqual(got['back'], ['', ''])
        self.assertEqual(got['play'], ['', ['/api/music/playlist/tracks 7', '/api/music/play_tracks'], ',on,'])
        self.assertEqual(got['running'], [',on+run,', [True, False, False, False]])
        self.assertEqual(got['again'], [['toggle'], 2], 'the one that plays: pause, no new request')

    def test_names_are_written_as_text(self):
        got = self.js("renderMineWall(); r.html = $id('mineWall').innerHTML; r.cover = srcCover({ name: 'x', cover: 'javascript:alert(1)' });")
        self.assertNotIn('<b>短', got['html'])
        self.assertIn('&lt;b&gt;短&quot;歌单', got['html'])
        self.assertNotIn('javascript:', got['cover'])

    def test_the_mark_goes_when_other_music_starts_and_comes_back_when_a_start_fails(self):
        got = self.js("""
renderMineWall(); srcSync();
await tap(tile(1), 'play'); now({ queue: songs(3, 'a'), playing: true, track: songs(1, 'a')[0] });
r.kept = !!ls.ts_src_playing;
answer = async p => p.includes('play_tracks') ? { ok: false, error: '没有放成' } : { ok: true, tracks: songs(2, 'b') };
await tap(tile(2), 'play'); r.failed = [look(), did.slice(-1)];
answer = async () => { throw new Error('连不上 QQ 音乐'); };
await tap(tile(0), 'play'); r.away = [look(), did.slice(-1)];
answer = async () => ({ ok: true, tracks: [] });
plTracksCache.clear(); await tap(tile(0), 'play'); r.empty = [look(), did.slice(-1)];
now({ queue: songs(2, 'z'), track: songs(1, 'z')[0] }); r.voice = [look(), 'ts_src_playing' in ls];""")
        self.assertTrue(got['kept'], 'the mark outlives a reload of the page')
        self.assertEqual(got['failed'], [',on+run,', ['hud 没有放成']])
        self.assertEqual(got['away'], [',on+run,', ['hud 连不上 QQ 音乐']])
        self.assertEqual(got['empty'], [',on+run,', ['hud 这里还没有歌']])
        self.assertEqual(got['voice'], [',,', False], '语音点了别的歌：封面上不再写着正在播放')

    def test_two_quick_taps_play_the_second(self):
        got = self.js("""
renderMineWall(); srcSync(); const wait = [];
answer = (p, b) => p.includes('playlist') ? new Promise(ok => wait.push([b.id, ok])) : Promise.resolve({ ok: true });
await tap(tile(1), 'play'); await tap(tile(2), 'play'); r.busy = $id('mineWall').kids.map(t => t.cls.has('busy'));
wait[1][1]({ ok: true, tracks: songs(2, 'b') }); for (let i = 0; i < 30; i++) await 0;
wait[0][1]({ ok: true, tracks: songs(3, 'a') }); for (let i = 0; i < 30; i++) await 0;
r.asked = asked; r.look = look(); r.after = $id('mineWall').kids.map(t => t.cls.has('busy'));""")
        self.assertEqual(got['busy'], [False, False, True])
        self.assertEqual(got['asked'].count('/api/music/play_tracks'), 1)
        self.assertEqual((got['look'], got['after']), (',,on', [False] * 3))

    def test_not_signed_in_the_wall_says_where_to(self):
        got = self.js("""
const wall = () => { renderMineWall(); const h = $id('mineWall').html; return h.includes("openAccount('qq', 'mine')") ? 'sign in' : $id('mineWall').kids.length ? 'lists' : 'wait'; };
state.user_profile = null; myPlaylists = []; accountStatusReady = false; r.unknown = wall();
accountStatusReady = true; r.out = wall(); currentTab = 'library'; SRC.local = { tab: () => 'library' }; goSource('qq'); r.went = currentTab;
state.user_profile = { userId: 1 }; r.reading = wall(); myPlaylists = [{ id: '7', name: 'x' }]; r.in = wall(); srcSync(); r.own = $id('srcMe').hidden;""")
        self.assertEqual(got, {'unknown': 'wait', 'out': 'sign in', 'went': 'mine', 'reading': 'wait', 'in': 'lists', 'own': True}, '还不知道有没有登录时不先叫人登录')

    def test_the_place_a_song_comes_from(self):
        got = self.js("""r.all = [null, { mid: 'q1' }, { mid: 'ne:1' }, { mid: 'q', is_netease: true }, { radio_id: 'r1' }, { is_live: true, url: 'x' }, { mid: 'sub:1', is_subsonic: true }, { url: '/m/1.flac' }, { is_local: true, mid: 'x' }].map(srcOfTrack);
srcHoldSaver(true); srcHoldSaver('photo', 'full'); srcHoldSaver(false); srcHoldSaver(false, 'full'); r.hold = posts;""")
        self.assertEqual(got['all'], ['', 'qq', 'ne', 'ne', 'radio', 'radio', 'local', 'local', 'local'])
        self.assertEqual(got['hold'], [True, True, 'photo', False], '二维码和全屏播放页各记各的')


PLAYING = "state = { playing: true, index: 2, queue: songs(12, 'a'), track: { mid: 'a2', title: '歌' }, user_profile: { userId: 1 } }; const P = window.fullPlayer, H = $id('html');\n"


class FullPlayerTest(Case):
    def test_draws_and_listens_only_while_it_is_seen_and_plays(self):
        got = self.js(PLAYING + """
P.sync(); run(3000); r.closed = [frames, ears.length, posts.slice()];
P.open(); frames = 0; run(2000); r.open = [H.attrs['data-full'], frames, ears.length, posts.slice(), $id('fpFrom').textContent, $id('fpClock').textContent];
state.playing = false; P.sync(); run(6000); frames = 0; run(5000); r.paused = [frames, timers.size, ears[0].closed, posts.slice()];
state.playing = true; P.sync(); run(500); visible = false; P.sync(); frames = 0; run(5000); r.covered = [frames, timers.size, ears.every(e => e.closed), posts.slice()];
visible = true; P.sync(); frames = 0; run(1000); r.back = [frames > 10, posts.slice(-1)];
P.close(); run(100); frames = 0; run(5000); r.shut = [H.attrs['data-full'] === undefined, frames, timers.size, ears.every(e => e.closed), posts.slice(-1)];""", True)
        self.assertEqual(got['closed'], [0, 0, []])
        full, frames, ears, posts, source, clock = got['open']
        self.assertEqual((full, ears, posts, source, clock), ('', 1, ['photo'], 'QQ音乐 · 第 3 / 12 首', '20:15'))
        self.assertTrue(25 <= frames <= 32, f'about 15 frames a second, not {frames / 2}')
        self.assertEqual(got['paused'], [0, 0, True, ['photo', False]], '水面静下来以后一帧也不画')
        self.assertEqual(got['covered'], [0, 0, True, ['photo', False, 'photo', False]])
        self.assertEqual(got['back'], [True, ['photo']])
        self.assertEqual(got['shut'], [True, 0, 0, True, [False]])

    def test_the_list_opens_inside_and_closing_goes_back_to_the_page_before(self):
        got = self.js(PLAYING + """
P.open(); toggleQueue(); r.list = [H.attrs['data-full'], currentTab]; toggleQueue(); r.lyrics = [H.attrs['data-full'], currentTab];
toggleQueue(); P.close(); r.closed = ['data-full' in H.attrs, currentTab];
P.open(); toggleQueue(); P.close(true); r.stay = ['data-full' in H.attrs, currentTab];
P.open(); r.again = [H.attrs['data-full'], currentTab];""", True)
        self.assertEqual(got['list'], ['list', 'queue'])
        self.assertEqual(got['lyrics'], ['', 'mine'])
        self.assertEqual(got['closed'], [False, 'mine'])
        self.assertEqual(got['stay'], [False, 'queue'], 'something else opens a page of its own: not our business')
        self.assertEqual(got['again'], ['', 'mine'])

    def test_nothing_to_sing_along_to_gets_the_big_name(self):
        got = self.js(PLAYING + """
const bare = o => { state = { playing: true, queue: [], index: 0, ...o }; P.sync(); return ['data-bare' in H.attrs, $id('fpFrom').textContent]; };
P.open();
r.all = [bare({ track: { mid: 'q' } }), bare({ track: null }), bare({ track: { is_live: true, url: 'x' } }), bare({ track: { radio_id: 'r', title: 'x' }, queue: songs(5, 'e') }), bare({ track: { mid: 'x' }, ambient: { name: '雨声' } }),
  bare({ track: { is_subsonic: true, mid: 's' } }), bare({ track: { mid: 'ne:1' }, queue: songs(2, 'n'), index: 1 }),
  bare({ track: { mid: 'airplay', is_live: true, title: '晴天' }, queue: songs(3, 'a') }),
  bare({ track: { mid: 'airplay', is_live: true, title: '晴天', title_is_lyric: true, lyric: '故事的小黄花' } })];""", True)
        self.assertEqual(got['all'], [[False, 'QQ音乐'], [True, ''], [True, '电台'], [True, '电台 · 第 1 / 5 集'], [True, '自然声'], [False, '柜子'], [False, '网易云 · 第 2 / 2 首'], [True, ''], [False, '']],
                         'AirPlay 不是电台：来源留空；有歌词时不走 data-bare')

    def test_the_sound_stream(self):
        got = self.js(PLAYING + """
P.open(); run(200);
for (const d of ['x', '[1,2]', '[2,0,0,0]', '{"a":1}', '["a",0,0,0]', '[0.5,0.4,0.3,0.9]']) ears[0].onmessage({ data: d });
run(500); r.fine = ears.length;
const at = []; for (let i = 0; i < 7; i++) { const e = ears[ears.length - 1], n = ears.length, t = T; e.readyState = 2; e.onerror(); while (ears.length === n) run(500); at.push(Math.round((T - t) / 1000)); }
r.waits = at; const n = ears.length; ears[n - 1].readyState = 0; ears[n - 1].onerror(); run(3000); r.itself = ears.length - n;""", True)
        self.assertEqual(got['fine'], 1)
        self.assertEqual(got['waits'], [4, 8, 16, 32, 60, 60, 60], '被拒绝以后越等越久，最多一分钟问一次')
        self.assertEqual(got['itself'], 0, 'a dropped line is picked up again by the browser itself')

    def test_the_entry_button_and_the_way_back(self):
        html = (WEB / 'index.html').read_text(encoding='utf-8')
        self.assertRegex(html, r'<button[^>]*id="btnFull"[^>]*onclick="fullPlayer\.open\(\)"')
        self.assertRegex(html, r'<button[^>]*id="fpBack"[^>]*onclick="fullPlayer\.close\(\)"')
        self.assertIn("if (tab !== 'queue' && !inFull) fullPlayer.close(true);", fn(PAGE, 'switchTab'))
        self.assertIn('fullPlayer.sync();', fn(PAGE, 'syncMusicVisibility'))
        self.assertIn('fullPlayer.sync();', fn(PAGE, 'pollStatus'))


class SaverTest(unittest.TestCase):
    def test_music_in_full_screen_holds_the_saver_but_not_the_night(self):
        """home_overlay: the page asks for 'photo', the same as the photo frame: no screensaver, the screen still goes dark in time."""
        import test_r51_saver_sync_voice_claude_20261211 as r51
        txt = r51.r46.read('overlay')
        out = r51.run_js(r51.harness().replace('/*HELPERS*/', r51.r46.notice_helpers(txt)).replace('/*BLOCK*/', r51.r46.saver_block(txt)) + r"""
const tick = async () => { for (let i = 0; i < 20; i++) await 0; };
var __out = '';
(async () => {
  for (const [name, cfg] of [['new', { scheduled: false }], ['old', {}]]) {
    const s = make({ reply: ['ok'], cfg }), a = out[name] = [];
    for (const on of ['photo', 'photo', false, true, false]) { s.set({ sub: { saverHold: on } }); s.window.__tsSyncScreensaver(); await tick(); a.push(s.posts.filter(p => p[0] === '/api/screensaver/hold').map(p => p[1].why === 'photo' && !p[1].hold ? 'photo' : p[1].hold)); }
    s.set({ sub: { saverHold: 'photo' } }); s.phase('saver'); await tick(); a.push(s.look().shown);
  }
  __out = JSON.stringify(out);
})().catch(e => { __out = JSON.stringify({ error: String(e) }); });""")
        if out is None:
            self.skipTest('没有 JS 引擎')
        self.assertNotIn('error', out)
        self.assertEqual(out['new'], [['photo'], ['photo'], ['photo', False], ['photo', False, True], ['photo', False, True, False], False], json.dumps(out))
        self.assertEqual(out['old'][:2], [[], []], '老客户端不认得 photo：不去要它整晚亮着')
        self.assertFalse(out['old'][5], 'and still no screensaver over the player')


if __name__ == '__main__':
    unittest.main()
