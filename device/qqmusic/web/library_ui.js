/* 本地：NAS音乐 / 飞牛音乐 / SMB共享 / 本机 / U盘（2026-12-29 Claude r145，曲库的数据部分从 index.html 搬来）
   上面一行只列用得上的地方；墙上先是「随便听听」「我喜欢」和服务器上的歌单，后面是专辑（共享文件夹是一个个文件夹），滚到底自动接着读。
   点封面看里面的歌，点封面上的播放键直接放；「来源」里管连接、专辑排序和刷新。本文件在主脚本前面载入，公共部分在 sources.js。 */
const NAS_SOURCE_ORDER = ['subsonic', 'fnmusic', 'smb'];
const NAS_DEFAULT_NAMES = { subsonic: 'NAS音乐', fnmusic: '飞牛音乐', smb: 'SMB共享' };
let myNasSources = { subsonic: null, fnmusic: null, smb: null };
let myNasPlaylists = { subsonic: [], fnmusic: [], smb: [] };
let mySubsonicPlaylists = [];
let mySubsonicInfo = null;
let lastSubSig = '';
let subAlbumsCacheBySrc = { subsonic: { list: [], sort: '' }, fnmusic: { list: [], sort: '' }, smb: { list: [], sort: '' } };
let libTracks = [];
let libSource = '';
let libSourceUserPicked = false;
let libNasViewBySrc = { subsonic: '', fnmusic: '', smb: '' };      // 每个来源开着哪个列表；空 = 封面墙
let libFolder = null;      // 本机 / U盘开着哪个文件夹：null = 封面墙，'' = 全部歌曲
let libReqSeq = 0;
let libraryLoaded = false, loadingLibrary = false, libMetaReqSeq = 0, libLocalReqSeq = 0, libRetryAfter = 0, libLocalOnlyNext = false;
const LIB_ALBUM_PAGE = 48;
const libAlbumSortBySrc = {};      // the sorting picked for each source; the first one of its list until then
let libAlbumView = 'grid';
try { if (localStorage.getItem('ts_lib_album_view') === 'list') libAlbumView = 'list'; } catch (e) { }
const LIB_ALBUM_SORTS_SUBSONIC = [
  ['newest', '最新专辑'],
  ['frequent', '最常播放'],
  ['recent', '最近播放'],
  ['random', '随机专辑'],
];
const LIB_ALBUM_SORTS_FN = [
  ['newest', '最近添加'],
  ['alphabeticalByName', '按专辑名'],
  ['random', '随机专辑'],
];
const LIB_ALBUM_SORTS_SMB = [
  ['alphabeticalByName', '按文件夹名'],
  ['newest', '最近更新'],
  ['alphabeticalByArtist', '按歌手'],
  ['random', '随机文件夹'],
];

function buildNasSourcesSig(srcMap, seqVal) {
  const m = srcMap || {};
  return String(seqVal || 0) + '||' + NAS_SOURCE_ORDER.map(s => {
    const it = m[s] || {};
    return `${s}:${it.active ? 1 : 0}:${it.enabled ? 1 : 0}:${it.name || ''}:${it.url || ''}:${it.username || ''}:${it.has_password ? 1 : 0}`;
  }).join('|');
}
function isNasNetSource(s) {
  return s === 'nas' || s === 'subsonic' || s === 'fnmusic' || s === 'smb';
}
function normLibSource(s) {
  if (s === 'nas') return 'subsonic';
  return ['subsonic', 'fnmusic', 'smb', 'local', 'usb'].includes(s) ? s : 'subsonic';
}
function activeNasSource() {
  const n = normLibSource(libSource);
  return NAS_SOURCE_ORDER.includes(n) ? n : 'subsonic';
}
function trackNasSource(t) {
  if (!t || !t.is_subsonic) return '';
  const ns = String(t.nas_source || '').toLowerCase();
  if (NAS_SOURCE_ORDER.includes(ns)) return ns;
  const mid = String(t.mid || '');
  if (mid.startsWith('fn:')) return 'fnmusic';
  if (mid.startsWith('smb:') || String(t.subsonic_id || '').startsWith('smb_')) return 'smb';
  return 'subsonic';
}
function nasSourceBadge(t) {
  const src = trackNasSource(t);
  if (src === 'fnmusic') return '飞牛';
  if (src === 'smb') return 'SMB';
  return 'NAS';
}
function isSmbTrack(t) {
  return trackNasSource(t) === 'smb';
}
function libAlbumSortsForProto(src = activeNasSource()) {
  if (src === 'smb') return LIB_ALBUM_SORTS_SMB;
  if (src === 'fnmusic') return LIB_ALBUM_SORTS_FN;
  return LIB_ALBUM_SORTS_SUBSONIC;
}
function nasErrText(e, nasName) {
  const m = String((e && e.message) || '');
  return /[\u4e00-\u9fff]/.test(m) ? m : `${nasName}没有响应，请检查网络，或稍后再试`;
}
const nasNameOf = src => cleanName((myNasSources[src] && myNasSources[src].name) || NAS_DEFAULT_NAMES[src]);
const libNasNow = () => isNasNetSource(libSource) ? activeNasSource() : '';
const libSortOf = src => libAlbumSortBySrc[src] || libAlbumSortsForProto(src)[0][0];

/* ---------- 有哪些地方可以听 ---------- */
function libPlaces() {
  const nas = NAS_SOURCE_ORDER.filter(s => myNasSources[s] && myNasSources[s].active), usb = myUsbMounted || myUsbOnlyTracks.length > 0;
  const cur = libSourceUserPicked ? libSource : '', list = NAS_SOURCE_ORDER.filter(s => nas.includes(s) || s === cur).map(s => [s, nasNameOf(s)]);
  if (myLocalTracks.length || cur === 'local' || (!list.length && !usb)) list.push(['local', '本机']);
  if (usb || cur === 'usb') list.push(['usb', 'U盘']);
  return list;
}
SRC.local = {
  tab: () => 'library',
  groups: libPlaces,
  at: () => normLibSource(libSource || (libPlaces()[0] || ['local'])[0]),
  pick: k => selectLibSource(k),
  own: () => ['i-library', '来源'],
  openOwn: () => { renderLibPlaces(); srcOpen('library', { page: 'own' }); },
  back: () => {
    if (srcView('library').dataset.page === 'own') srcOpen('library', null);
    else if (libNasNow()) libNasViewBySrc[libNasNow()] = '';
    else libFolder = null;
    renderLibraryView(false);
  },
  keyOf: l => l !== libTracks || !libTracks.length ? '' : libNasNow() ? 'lib:' + libNasViewBySrc[libNasNow()] : `lf:${libSource}:${libFolder || ''}`
};
function selectLibSource(src) {
  libSource = normLibSource(src);
  libSourceUserPicked = true;
  libFolder = null;
  if (libNasNow()) libNasViewBySrc[libSource] = '';
  renderLibraryView(false);
  document.getElementById('libWall').scrollTop = 0;
}
function renderLibrarySourceCards() {      // 接上了新的地方，或者拔了 U盘：上面一行和来源页跟着变
  if (currentTab !== 'library') return;
  srcSync();
  if (srcView('library').dataset.page === 'own') renderLibPlaces();
}
function renderLibraryView(force = false) {
  if (!libSource || !libSourceUserPicked) {
    const firstActive = NAS_SOURCE_ORDER.find(s => myNasSources[s] && myNasSources[s].active);
    libSource = firstActive || (myUsbOnlyTracks.length > 0 || myUsbMounted ? 'usb' : 'local');
  }
  libSource = normLibSource(libSource);
  syncLibNote();
  const own = srcView('library').dataset.page === 'own';
  if (!own) { if (libNasNow()) renderLibNas(force); else renderLibFiles(libSource); }
  if (currentTab === 'library') renderLibrarySourceCards();
}

/* ---------- NAS：封面墙 ---------- */
const libTile = (v, name, o) => srcTile({ k: 'lib', v, key: 'lib:' + v, name, ...o });
function libWallHtml(src, err = '') {
  const pls = myNasPlaylists[src] || [], name = nasNameOf(src), c = subAlbumsCacheBySrc[src], has = k => pls.some(p => p.id === `${src}:${k}`);
  const own = src === 'smb' ? [] : pls.filter(p => p.kind === 'playlist');
  const first = (has('random') ? libTile(`${src}:random`, '随便听听', { art: SRC_ART.dice() }) : '') + (has('all') ? libTile(`${src}:all`, '全部歌曲', { art: SRC_ART.all() }) : '') + (has('starred') ? libTile(`${src}:starred`, '我喜欢', { art: SRC_ART.heart() }) : '');
  const lists = own.map(p => { const n = cleanName(p.name); return libTile(p.id, n.startsWith(name + ' · ') ? n.slice(name.length + 3) : n, { cover: p.cover, sub: p.count != null ? `歌单 · ${p.count} 首` : '歌单' }); }).join('');
  const albums = c.list.map(libAlbumTile).join('');
  const busy = myNasSources[src] && myNasSources[src].scanning, what = src === 'smb' ? '文件夹' : '专辑';
  const text = err || (!c.sort || busy ? `正在读取${what}…` : src === 'smb' ? '这个共享文件夹里没有找到歌' : '服务器里还没有专辑');
  if (!first && !lists && !albums) return srcMsg('', text, err ? `<button type="button" class="btn-green" onclick="loadLibrary(true)">${icon('i-refresh')}重新连接</button>` : '');
  const tail = albums ? (libSortOf(src) === 'random' ? listMoreHtml('换一批') : c.more ? listMoreHtml('加载更多') : '')
    : !err && c.sort && !busy && lists ? '' : `<div class="src-tip">${esc(text)}</div>`;
  return first + lists + albums + tail;
}
const libAlbumTile = a => libTile(a.pl_id, a.name || '专辑', { cover: a.cover, sub: [a.artist, a.year, a.song_count ? `${Math.trunc(a.song_count)} 首` : ''].filter(Boolean).join(' · ') });
function drawLibWall(src, err = '') {
  const box = document.getElementById('libWall');
  box.classList.toggle('rows', libAlbumView === 'list');
  srcPut(box, libWallHtml(src, err));
  if (libSortOf(src) === 'random') { box._more = () => loadLibAlbums(src, true); if (box._moreObs) box._moreObs.disconnect(); return; }
  watchListMore(box, async btn => {
    const c = subAlbumsCacheBySrc[src];
    try {
      const res = await api(libAlbumUrl(src, c.list.length), null, 12000);
      if (c !== subAlbumsCacheBySrc[src] || libNasNow() !== src) return;
      if (res && res.ok === false) throw new Error(res.error || '');
      const add = (res && res.albums) || [];
      c.list.push(...add);
      c.more = !!(res && res.has_more);
      btn.insertAdjacentHTML('beforebegin', add.map(libAlbumTile).join(''));
      if (!c.more) btn.remove();
      box._html = libWallHtml(src);
      srcWallSeq++;
      srcMarks();
      if (c.more) drawLibWall(src);
    } catch (e) {
      if (libNasNow() === src) btn.textContent = `${nasErrText(e, nasNameOf(src))} · 点这里重试`;
    }
  });
}
const libAlbumUrl = (src, offset) => `/api/music/subsonic/albums?source=${encodeURIComponent(src)}&type=${encodeURIComponent(libSortOf(src))}&size=${LIB_ALBUM_PAGE}${offset ? `&offset=${offset}` : ''}`;
async function loadLibAlbums(src, force = false) {
  const sort = libSortOf(src), c = subAlbumsCacheBySrc[src];
  if (c.sort !== sort && !force) subAlbumsCacheBySrc[src] = { list: [], sort: '' };
  drawLibWall(src);
  if (!force && c.list.length && c.sort === sort) return;
  const reqSeq = ++libReqSeq, here = () => reqSeq === libReqSeq && libNasNow() === src;
  try {
    const res = await api(libAlbumUrl(src, 0), null, 12000);
    if (reqSeq !== libReqSeq) return;
    if (res && res.ok === false) throw new Error(res.error || '');
    subAlbumsCacheBySrc[src] = { list: (res && res.albums) || [], sort, more: !!(res && res.has_more) };
    if (here()) drawLibWall(src);
  } catch (e) {
    if (here() && !subAlbumsCacheBySrc[src].list.length) drawLibWall(src, nasErrText(e, nasNameOf(src)));
  }
}
function libProblem(title, text, btns) {      // 没连上、没打开：整面墙换成一句话和要按的按钮
  ++libReqSeq;
  libTracks = [];
  srcPut('libWall', srcMsg(title, text, btns));
  srcOpen('library', null);
}
const libSetBtn = (src, label, cls = 'btn-ghost') => `<button type="button" class="${cls}" onclick="openMusicSettings('music', '${src}')">${icon('i-gear')}${label}</button>`;
function renderLibNas(force = false) {
  const src = activeNasSource(), info = myNasSources[src] || {}, name = nasNameOf(src), pls = myNasPlaylists[src] || [];
  if (!info.active) {
    if (!libraryLoaded && loadingLibrary && !info.configured) return srcPut('libWall', srcMsg('', '正在读取曲库…'));
    return libProblem(info.configured ? `${name}没有打开` : `还没有连接${name}`, src === 'fnmusic' ? '连上以后，飞牛音乐里的歌单、专辑、收藏和歌词都能用' : src === 'smb' ? '连上以后，直接播放电脑或 NAS 共享文件夹里的歌' : '连上以后，Navidrome、Gonic 这类音乐服务器里的歌都能放', libSetBtn(src, info.configured ? '去设置里打开' : '去设置里填地址', 'btn-green'));
  }
  if (!pls.length && info.ok === false) return libProblem(`暂时连不上${name}`, info.error || '看看它开着没有，和大屏是不是在同一个网络', `<button type="button" class="btn-green" onclick="loadLibrary(true)">${icon('i-refresh')}重新连接</button>` + libSetBtn(src, '检查设置'));
  if (src === 'smb') libSeenSmb = smbSig();
  const key = libNasViewBySrc[src];
  if (key) return selectLibNasView(key, null, force);
  srcOpen('library', null);
  loadLibAlbums(src, force);
}

/* ---------- NAS：一个歌单、一张专辑 ---------- */
async function selectLibNasView(viewId, btnEl, force = false) {
  const src = activeNasSource(), key = String(viewId || `${src}:random`), random = key === `${src}:random`, all = key === `${src}:all`, star = key === `${src}:starred`;
  libNasViewBySrc[src] = key;
  if (!libNasNow()) return;
  const reqSeq = ++libReqSeq, name = nasNameOf(src);
  const al = subAlbumsCacheBySrc[src].list.find(a => a.pl_id === key), sp = (myNasPlaylists[src] || []).find(x => x.id === key);
  let title = random ? '随便听听' : all ? '全部歌曲' : star ? '我喜欢' : al ? al.name : sp ? cleanName(sp.name) : name;
  if (title.startsWith(name + ' · ')) title = title.slice(name.length + 3);
  const by = al ? [al.artist, al.year].filter(Boolean).join(' · ') : '';
  const sub = (n, max = 0) => [by, all && max && n >= max ? `前 ${n} 首，更多请搜索` : `${n} 首`].filter(Boolean).join(' · ');
  const n0 = al ? al.song_count : sp && !random ? sp.count : null, subEl = document.getElementById('libSub');
  srcOpen('library', { name: title, sub: n0 ? sub(n0) : by || '读取中…', art: random ? SRC_ART.dice() : all ? SRC_ART.all() : star ? SRC_ART.heart() : '', cover: (al || sp || {}).cover });
  document.getElementById('btnLibRefresh').hidden = !random;
  document.getElementById('btnLibShuffle').hidden = random;
  const box = document.getElementById('libContentBox'), cached = !force ? plTracksCache.get(key) : null;
  const here = () => reqSeq === libReqSeq && libNasNow() === src && libNasViewBySrc[src] === key;
  if (cached) {
    libTracks = cached.tracks;
    subEl.textContent = sub(libTracks.length, cached.max || 0);
    renderSongRows(libTracks, 'libContentBox', 'libTracks', false);
    if (monoNow() - cached.at <= 180000) return;
  } else if (force !== 'keep' || !box.firstChild) {
    libTracks = [];
    setListEmpty(box, `<div class="list-empty">正在读取${esc(name)}…</div>`);
  }
  try {
    const res = await api('/api/music/playlist/tracks', { id: key }, 12000);
    if (res && res.ok === false) throw new Error(res.error || '');
    const tracks = res.tracks || [], max = Number(res.max) || 0, nextSig = tracksSig(tracks);
    plTracksCache.set(key, { tracks, sig: nextSig, at: monoNow(), max });
    while (plTracksCache.size > 10) plTracksCache.delete(plTracksCache.keys().next().value);
    if (!here()) return;
    libTracks = tracks;
    subEl.textContent = sub(tracks.length, max);
    if (!cached || nextSig !== cached.sig || !box.querySelector('.song-row')) renderSongRows(libTracks, 'libContentBox', 'libTracks', false);
  } catch (e) {
    if (!cached && here() && (force !== 'keep' || !box.querySelector('.song-row'))) setListEmpty(box, `<div class="list-empty">${esc(nasErrText(e, name))}</div>`);
  }
}
SRC_ACT.lib = { open: id => selectLibNasView(id, null, /:random$/.test(id)), play: (id, el) => srcPlay(el, 'lib:' + id, () => plTracksOf(id)) };

/* ---------- 本机、U盘：一个个文件夹；只有一个文件夹时直接列歌 ---------- */
const libFiles = kind => kind === 'usb' ? myUsbOnlyTracks : myLocalTracks;
const libFolderOf = t => (t && t.album) || '默认目录';
const libFolderPic = (list, f) => { const t = list.find(x => libFolderOf(x) === f && (x.thumb || x.cover)); return t ? t.thumb || t.cover : ''; };
const libFilesIn = (kind, folder) => folder ? libFiles(kind).filter(t => libFolderOf(t) === folder) : libFiles(kind).slice();
function renderLibFiles(kind) {
  ++libReqSeq;
  const all = libFiles(kind), folders = new Map();
  for (const t of all) folders.set(libFolderOf(t), (folders.get(libFolderOf(t)) || 0) + 1);
  if (libFolder && !folders.has(libFolder)) libFolder = null;
  if (!all.length) {
    const again = `<button type="button" class="btn-ghost" onclick="libLocalOnlyNext=true;loadLibrary(true)">${icon('i-refresh')}再找一遍</button>`;
    if (kind === 'usb') return libProblem(myUsbMounted ? 'U盘里没有找到歌' : '还没有插 U盘', myUsbMounted ? '支持 MP3、FLAC、WAV、M4A、AAC、OGG、OPUS、WMA，不找隐藏的文件夹' : '插在机身底部的扩展坞上，歌会自动出现在这里', again);
    return libProblem('本机还没有歌', '在电脑或手机的管理后台里传歌；也可以连上 NAS，直接听里面的歌', again + libSetBtn('subsonic', '连接 NAS'));
  }
  const flat = folders.size < 2, open = flat || libFolder !== null, more = myUsbMax && !libFolder ? '，更多请搜索' : '';      // myUsbMax: this disk and the stick together
  if (!open) {
    libTracks = [];
    srcOpen('library', null);
    return srcPut('libWall', srcTile({ k: 'lrand', v: kind, key: 'lrand:' + kind, name: '随便听听', art: SRC_ART.dice() }) + srcTile({ k: 'lf', v: '', key: `lf:${kind}:`, name: '全部歌曲', art: SRC_ART.all() }) +
      [...folders].map(([f, n]) => srcTile({ k: 'lf', v: f, key: `lf:${kind}:${f}`, name: f, cover: libFolderPic(all, f), sub: `${n} 首` })).join(''));
  }
  libTracks = libFilesIn(kind, libFolder);
  srcOpen('library', { page: flat ? 'flat' : 'list', name: libFolder || (flat ? (kind === 'usb' ? 'U盘音乐' : '本机音乐') : '全部歌曲'), sub: `${libTracks.length} 首${more}`, art: libFolder ? '' : SRC_ART.all(), cover: libFolder ? libFolderPic(libTracks, libFolder) : '' });
  document.getElementById('btnLibRefresh').hidden = true;
  document.getElementById('btnLibShuffle').hidden = false;
  renderSongRows(libTracks, 'libContentBox', 'libTracks', false);
}
SRC_ACT.lf = { open: f => { libFolder = f; renderLibFiles(libSource); }, play: (f, el) => srcPlay(el, `lf:${libSource}:${f}`, async () => libFilesIn(libSource, f)) };
SRC_ACT.lrand = { play: (kind, el) => srcPlay(el, 'lrand:' + kind, async () => libFiles(kind).map(t => [Math.random(), t]).sort((a, b) => a[0] - b[0]).map(x => x[1])) };

/* ---------- 来源：连接、专辑怎么排、刷新 ---------- */
function renderLibPlaces() {
  const src = libNasNow(), pick = (on, fn, label) => `<button type="button" class="qual-btn${on ? ' active' : ''}" onclick="${fn}">${label}</button>`;
  const row = (ico, name, state, act, bad, fn) => `<button type="button" class="src-place" onclick="${fn}">${icon(ico)}<span class="t"><b>${esc(name)}</b><span${bad ? ' class="bad"' : ''}>${esc(state)}</span></span><em>${act}</em></button>`;
  const nas = NAS_SOURCE_ORDER.map(s => {
    const i = myNasSources[s] || {}, bad = i.active && i.ok === false;
    return row({ subsonic: 'i-nas', fnmusic: 'i-fnmusic', smb: 'i-smb' }[s], nasNameOf(s), bad ? i.error || '现在连不上' : i.active ? i.note || '已连接' : i.configured ? '没有打开' : '还没有连接', i.configured ? '设置' : '去连接', bad, `openMusicSettings('music', '${s}')`);
  }).join('');
  const files = row('i-folder', '本机', myLocalTracks.length ? `${myLocalTracks.length} 首` : '在管理后台里传歌', '打开', false, "selectLibSource('local')") +
    row('i-usb', 'U盘', myUsbOnlyTracks.length ? `${myUsbOnlyTracks.length} 首` : myUsbMounted ? '插着，里面没有找到歌' : '没有插', '打开', false, "selectLibSource('usb')");
  const sort = src ? `<div class="src-card"><h4>${src === 'smb' ? '文件夹' : '专辑'}怎么排</h4><div class="src-opts">${libAlbumSortsForProto(src).map(([k, n]) => pick(k === libSortOf(src), `pickLibSort('${k}')`, n)).join('')}</div>` +
    `<div class="src-opts" style="margin-top:10px">${pick(libAlbumView !== 'list', "setLibAlbumView('grid')", '大封面')}${pick(libAlbumView === 'list', "setLibAlbumView('list')", '列表')}</div></div>` : '';
  const box = document.getElementById('libPlaces'), html = `<div class="src-card">${nas}${files}</div>${sort}`;
  if (box._html !== html) { box._html = html; box.innerHTML = html; }
}
function pickLibSort(k) {
  const src = libNasNow();
  if (!src || libSortOf(src) === k) return;
  libAlbumSortBySrc[src] = k;
  subAlbumsCacheBySrc[src] = { list: [], sort: '' };
  renderLibPlaces();
}
function setLibAlbumView(v) {
  libAlbumView = v;
  try { localStorage.setItem('ts_lib_album_view', v); } catch (e) { }
  renderLibPlaces();
}
function refreshLibraryView() {
  favHud('正在重新读曲库…', true, 1800, false);
  libLocalOnlyNext = true;
  loadLibrary(true);
  if (NAS_SOURCE_ORDER.some(s => myNasSources[s] && myNasSources[s].active)) loadLibrary(true);
}
function reloadLibList() {      // 随便听听：换一批
  const src = libNasNow();
  if (!src || !libNasViewBySrc[src]) return;
  plTracksCache.delete(libNasViewBySrc[src]);
  selectLibNasView(libNasViewBySrc[src], null, true);
}

/* ---------- 读曲库 ---------- */
// 2026-12-10 Claude r32：连不上时说原因（列表还是上次读到的）；共享文件夹正在读取时说进度，读完自动补上
let libScanTimer = 0, libWasScanning = false;
function syncLibNote() {
  const el = document.getElementById('libNote');
  if (!el) return;
  const src = activeNasSource();
  const info = (isNasNetSource(libSource) && myNasSources[src]) || {};
  let txt = '', warn = false;
  if (info.active && (myNasPlaylists[src] || []).length) {
    if (info.ok === false) { txt = `现在连不上，下面是上次读到的内容。${info.error || ''}`; warn = true; }
    else txt = info.note || '';
  }
  el.classList.toggle('on', !!txt);
  el.classList.toggle('warn', warn);
  el.querySelector('.tx').textContent = txt;
  el.querySelector('button').style.display = warn ? '' : 'none';
}
function libScanFollow() {
  clearTimeout(libScanTimer); libScanTimer = 0;
  const busy = NAS_SOURCE_ORDER.some(s => myNasSources[s] && myNasSources[s].active && myNasSources[s].scanning);
  if (busy && isPageActive()) {
    libraryLoaded = false;
    _qqEtagCache.delete('localLibrary');
    libScanTimer = setTimeout(() => { if (isPageActive() && currentTab === 'library') loadLibrary(false); }, 2500);
  }
  return busy;
}
const smbSig = () => (myNasPlaylists.smb || []).map(p => `${p.id}:${p.count}`).join(' ');
let libSeenSmb = '';
function libViewChanged() {      // the scan has ended with something new, and the person is still at the top of the list
  const box = document.getElementById(libNasViewBySrc.smb ? 'libContentBox' : 'libWall');
  return libNasNow() === 'smb' && libNasViewBySrc.smb !== 'smb:random' && libSeenSmb !== smbSig() && box.scrollTop < 40;
}
function libViewThin() {      // what is on screen was read while the folder was still mostly unknown
  if (libNasNow() !== 'smb') return false;
  return libNasViewBySrc.smb ? libNasViewBySrc.smb === 'smb:random' && libTracks.length < 60 : subAlbumsCacheBySrc.smb.list.length < LIB_ALBUM_PAGE;
}
function _applyLocalAndUsbPayload(data) {
  myUsbTracks = data.usb_tracks || [];
  myUsbMax = Number(data.usb_max) || 0;
  myLocalTracks = myUsbTracks.filter(t => !isUsbTrack(t));
  myUsbOnlyTracks = myUsbTracks.filter(isUsbTrack);
  myUsbMounted = typeof data.usb_mounted === 'boolean'
    ? (data.usb_mounted || myUsbOnlyTracks.length > 0)
    : !!(myUsbOnlyTracks.length > 0 || (lastUsbSig && lastUsbSig !== '0'));
}
async function loadLibrary(forceRefresh = false) {
  const localOnly = libLocalOnlyNext;
  libLocalOnlyNext = false;
  if (localOnly) {
    const lSeq = ++libLocalReqSeq;
    try {
      const res = await api('/api/music/playlists?qq=0&nas=0&refresh_local=1', null, 8000);
      if (lSeq !== libLocalReqSeq) return;
      const data = res && res.data ? res.data : res;
      if (!data || data.error) throw new Error((data && data.error) || 'library local failed');
      _applyLocalAndUsbPayload(data);
      if (currentTab === 'library' && !isNasNetSource(libSource)) renderLibraryView(false);
      else renderLibrarySourceCards();
    } catch (e) {}
    return;
  }
  if (!forceRefresh && (loadingLibrary || libraryLoaded || (!libWasScanning && libRetryAfter && monoNow() < libRetryAfter))) return;
  if (forceRefresh) {
    plTracksCache.clear();
    for (const s of NAS_SOURCE_ORDER) subAlbumsCacheBySrc[s] = { list: [], sort: '' };
  }
  const quiet = !forceRefresh && libWasScanning;      // only following the progress: leave the list on screen alone
  const reqSeq = ++libMetaReqSeq;
  loadingLibrary = true;
  try {
    const params = forceRefresh ? 'qq=0&refresh_nas=1' : 'qq=0';
    const res = await apiCached('localLibrary', `/api/music/playlists?${params}`, 8000, forceRefresh || libWasScanning);
    if (reqSeq !== libMetaReqSeq) return;
    const anyLoaded = myUsbTracks.length > 0 || NAS_SOURCE_ORDER.some(s => (myNasPlaylists[s] || []).length > 0);
    if (res && res.notModified && anyLoaded) {
      libRetryAfter = 0;
      libraryLoaded = NAS_SOURCE_ORDER.every(s => !myNasSources[s] || !myNasSources[s].active || myNasSources[s].ok !== false);
      libWasScanning = libScanFollow();
      if (currentTab === 'library' && forceRefresh) renderLibraryView(false);
      return;
    }
    const data = res && res.data ? res.data : res;
    if (!data || data.error) throw new Error((data && data.error) || 'library failed');
    if (data.subsonic && Number(data.subsonic.subsonic_seq) < Number(state.subsonic_seq || 0)) return;
    libRetryAfter = 0;
    _applyLocalAndUsbPayload(data);
    const nsMap = (data.nas_sources && typeof data.nas_sources === 'object') ? data.nas_sources : null;
    for (const s of NAS_SOURCE_ORDER) {
      if (nsMap && nsMap[s]) {
        myNasSources[s] = nsMap[s];
        myNasPlaylists[s] = nsMap[s].playlists || [];
      } else if (s === 'subsonic') {
        myNasSources[s] = data.subsonic || null;
        myNasPlaylists[s] = data.subsonic_playlists || [];
      } else {
        myNasSources[s] = null;
        myNasPlaylists[s] = [];
      }
    }
    mySubsonicInfo = myNasSources.subsonic;
    mySubsonicPlaylists = myNasPlaylists.subsonic || [];
    const prevSubSig = lastSubSig;
    libraryLoaded = NAS_SOURCE_ORDER.every(s => !myNasSources[s] || !myNasSources[s].active || myNasSources[s].ok !== false);
    lastSubSig = buildNasSourcesSig(myNasSources, (mySubsonicInfo && mySubsonicInfo.subsonic_seq != null) ? mySubsonicInfo.subsonic_seq : ((state && state.subsonic_seq) || 0));
    if (prevSubSig && lastSubSig !== prevSubSig && libSourceUserPicked && NAS_SOURCE_ORDER.includes(libSource) && !(myNasSources[libSource] && myNasSources[libSource].active)) {
      libSourceUserPicked = false;
    }
    const wasScanning = libWasScanning;
    libWasScanning = libScanFollow();
    if (wasScanning && !libWasScanning) {
      for (const k of [...plTracksCache.keys()]) if (String(k).startsWith('smb:')) plTracksCache.delete(k);
      if (libViewThin() || smbSig() !== libSeenSmb) subAlbumsCacheBySrc.smb = { list: [], sort: '' };
    }
    if (currentTab === 'library' && quiet && !libViewThin() && !(!libWasScanning && libViewChanged())) {
      renderLibrarySourceCards(); syncLibNote();
    } else if (currentTab === 'library') renderLibraryView(quiet ? 'keep' : forceRefresh);
    else renderLibrarySourceCards();
  } catch (e) {
    if (reqSeq === libMetaReqSeq) {
      libraryLoaded = false;
      _qqEtagCache.delete('localLibrary');
      libRetryAfter = monoNow() + 10000;
      renderLibrarySourceCards();
      if (currentTab === 'library' && (!quiet || forceRefresh === true)) renderLibraryView(false);
    }
  } finally {
    if (reqSeq === libMetaReqSeq) { loadingLibrary = false; if (libWasScanning && !libraryLoaded) libScanFollow(); }
  }
}
