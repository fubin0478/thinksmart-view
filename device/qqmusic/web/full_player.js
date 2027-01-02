/* 全屏播放页（2026-12-30 Claude r145）：封面像一轮月亮停在水面上，水面就是进度条，倒影跟着正在放的声音起波纹。
   不另做一套播放器：歌名、歌词、进度、喜欢、定时、音量还是音乐页自己的，full_player.css 只给它们换个位置。
   这里管三件事：进出、上面一行字、画天和水。没人看得见的时候（盖着屏保、回了主页、暂停）一帧都不画，也不听声音。
   本文件在主脚本前面载入：主脚本里的东西都是用到时才读。 */
window.fullPlayer = (() => {
  const R = document.documentElement, $ = id => document.getElementById(id);
  const on = () => R.hasAttribute('data-full');
  const canvas = (w, h) => { const c = document.createElement('canvas'); c.width = Math.max(1, Math.ceil(w)); c.height = Math.max(1, Math.ceil(h)); return c; };
  const light = () => R.getAttribute('data-theme') === 'light';
  const put = (id, s) => { const e = $(id); if (e.textContent !== s) e.textContent = s; };

  /* ---------- 天和水的颜色 ----------
     封面抹成一片，只留色相和浓淡，明暗由我们定：什么封面上的字都看得清。整张画得很小，由屏幕放大，天然就是柔的。 */
  const S = 8, K = 2;      // 天按 1/8 画，水按 1/2 画
  let geo = {};            // 封面多大、水面在哪：和 full_player.css 里的是同一组数，打开和转屏时读一次
  function measure() {
    const cs = getComputedStyle(R), px = n => parseFloat(cs.getPropertyValue(n)) || 0;
    geo = { md: px('--md'), mx: px('--mx'), wl: px('--wl'), dip: px('--dip'), deep: px('--deep') };
  }
  function faceOf(w) {      // 封面居中铺满一个 w 见方，长出来的由画布裁掉；天和倒影都从这一张来。电台和默认封面是矢量图，只画一块会画错，所以总是整张画
    const c = canvas(w, w), x = c.getContext('2d'), img = $('coverImg'), iw = img.naturalWidth || 1, ih = img.naturalHeight || 1, k = w / Math.min(iw, ih);
    x.imageSmoothingQuality = 'high';
    if (img.complete && img.src) try { x.drawImage(img, (w - iw * k) / 2, (w - ih * k) / 2, iw * k, ih * k); } catch (_) { /* 图坏了：用下面的底色 */ }
    return c;
  }
  function paintSky(face) {
    const sky = $('fpSky'), W = Math.ceil(innerWidth / S), H = Math.ceil(innerHeight / S), wl = geo.wl / S, mx = geo.mx / S, md = geo.md / S, day = light();
    sky.width = W; sky.height = H;
    const x = sky.getContext('2d');
    x.imageSmoothingQuality = 'high';
    let a = canvas(64, 64);
    const g = a.getContext('2d');
    g.fillStyle = day ? '#b9c9dc' : '#31507c'; g.fillRect(0, 0, 64, 64);
    g.imageSmoothingQuality = 'high'; g.globalAlpha = .92;
    g.drawImage(face, 0, 0, 64, 64);
    for (const n of [16, 3, 7, 18, 44]) {      // 缩到 3×3 再放大：只剩几团颜色
      const b = canvas(n, n), bx = b.getContext('2d');
      bx.imageSmoothingQuality = 'high'; bx.drawImage(a, 0, 0, n, n); a = b;
    }
    const one = canvas(1, 1);
    one.getContext('2d').drawImage(a, 0, 0, 1, 1);
    x.drawImage(a, 0, 0, W, wl + 1);
    x.globalAlpha = .66; x.drawImage(one, 0, 0, W, wl + 1); x.globalAlpha = 1;
    const lum = (y0, y1, ...s) => {
      const q = x.createLinearGradient(0, y0, 0, y1);
      s.forEach((v, i) => q.addColorStop(i / (s.length - 1), `hsl(0 0% ${v}%)`));
      x.globalCompositeOperation = 'luminosity'; x.fillStyle = q; x.fillRect(0, y0, W, y1 - y0);
      x.globalCompositeOperation = 'source-over';
    };
    lum(0, wl + 1, ...(day ? [84, 88, 94] : [11, 15, 27]));
    x.save(); x.translate(0, H); x.scale(1, -1); x.drawImage(sky, 0, 0, W, wl, 0, 0, W, H - wl); x.restore();      // 水里是倒过来的天
    lum(wl, H, ...(day ? [86, 82, 78] : [20, 12, 7]));
    x.globalCompositeOperation = 'saturation'; x.globalAlpha = day ? .10 : .04; x.fillStyle = '#888'; x.fillRect(0, 0, W, H);
    // 月晕：封面自己的颜色提亮以后往外淡
    const glow = canvas(W, wl), gx = glow.getContext('2d'), halo = gx.createRadialGradient(mx, wl - md / 2, md * .3, mx, wl - md / 2, md * 1.3);
    gx.drawImage(one, 0, 0, W, wl);
    gx.globalCompositeOperation = 'luminosity'; gx.fillStyle = day ? '#fff' : '#a6a6a6'; gx.fillRect(0, 0, W, wl);
    halo.addColorStop(0, '#000'); halo.addColorStop(.42, 'rgba(0,0,0,.45)'); halo.addColorStop(1, 'rgba(0,0,0,0)');
    gx.globalCompositeOperation = 'destination-in'; gx.fillStyle = halo; gx.fillRect(0, 0, W, wl);
    x.globalCompositeOperation = day ? 'source-over' : 'screen'; x.globalAlpha = day ? .55 : .475; x.drawImage(glow, 0, 0);
    x.globalCompositeOperation = 'source-over'; x.globalAlpha = 1;
  }

  /* ---------- 倒影 ----------
     先把封面翻过来压扁、越深越淡、糊一点，存成一张；每一帧切成几行一条、一条一条错开贴上去。
     不去读像素自己算：QQ 和网易云的封面是别家网站的图，浏览器不给读。 */
  const BAND = 4;      // 一条几行。每条是斜着贴的，上下边正好接着邻居，所以四行一条也看不出台阶；一行一条的话一帧要贴一百来次，大屏上得十几毫秒
  let moon = null, depth = 1;
  function paintMoon(face) {
    const D = face.width, show = D - geo.dip / K, sq = geo.deep / K / show, sea = $('fpSea');
    sea.width = Math.ceil(innerWidth / K); sea.height = Math.ceil(geo.deep / K) + 6;
    depth = Math.round(show * sq);
    const big = canvas(D, depth), x = big.getContext('2d');
    x.imageSmoothingQuality = 'high';
    x.save(); x.scale(1, -sq); x.translate(0, -show); x.beginPath(); x.arc(D / 2, D / 2, D / 2, 0, 7); x.clip();
    x.fillStyle = light() ? '#b9c9dc' : '#31507c'; x.fillRect(0, 0, D, D);
    x.drawImage(face, 0, 0); x.restore();
    const f = x.createLinearGradient(0, 0, 0, depth), top = light() ? .62 : .72;
    f.addColorStop(0, `rgba(0,0,0,${top})`); f.addColorStop(.45, `rgba(0,0,0,${top * .48})`); f.addColorStop(1, 'rgba(0,0,0,0)');
    x.globalCompositeOperation = 'destination-in'; x.fillStyle = f; x.fillRect(0, 0, D, depth);
    const small = canvas(D / 2.5, depth / 2);
    small.getContext('2d').drawImage(big, 0, 0, small.width, small.height);
    moon = canvas(D, depth);
    moon.getContext('2d').drawImage(small, 0, 0, D, depth);
  }
  const rnd = (s => () => (s = s * 16807 % 2147483647) / 2147483647)(20261229);      // 水面的亮点每次都在同样的地方
  const glints = Array.from({ length: 34 }, () => ({ x: (rnd() + rnd() + rnd()) / 1.5 - 1, y: Math.pow(rnd(), 1.4), l: 5 + rnd() * 13, f: .7 + rnd() * 1.5, p: rnd() * 6.3 }));
  let level = [0, 0, 0], target = [0, 0, 0], rings = [], calm = 0;      // calm：0 水面平着，1 正在放
  function paintSea(now) {
    const sea = $('fpSea'), x = sea.getContext('2d'), t = now / 1000, cx = geo.mx / K, D = moon.width, day = light(), [bass, mid, high] = level;
    const white = a => `rgba(255,255,255,${Math.max(0, a).toFixed(3)})`, amp = (.5 + 3.4 * bass + 1.4 * mid) * calm;
    const sway = y => amp * (.25 + y / depth * 1.5) * Math.sin(t * 2.1 + y * .30 + 1.5 * Math.sin(t * .8 + y * .09));      // 越往下摆得越开
    x.clearRect(0, 0, sea.width, sea.height);
    for (let y = 0, from = sway(0); y < depth; y += BAND) {
      const h = Math.min(BAND, depth - y), to = sway(y + h), lean = (to - from) / h, s = 1 + .012 * amp * Math.sin(t * 1.3 + y * .02);
      x.setTransform(s, 0, lean, 1, cx - D * s / 2 + from - lean * y, 0);
      x.drawImage(moon, 0, y, D, h, 0, y, D, h);
      from = to;
    }
    x.setTransform(1, 0, 0, 1, 0, 0);
    for (const g of glints) {
      const a = Math.sin(t * g.f * (.6 + high) + g.p);
      if (a < .05) continue;
      const l = g.l * (.7 + g.y);
      x.fillStyle = white(a * a * (day ? .5 : .16 + .34 * high + .2 * mid) * (1 - g.y * .6));
      x.fillRect(cx + g.x * D * .62 - l / 2 + amp * Math.sin(t + g.p), 3 + g.y * (depth - 6), l, 1);
    }
    x.lineWidth = 1;
    for (const r of rings) {      // 重拍：一圈波纹往外走
      const p = (now - r.t) / 1700, w = 46 + p * D * .78;
      x.strokeStyle = white(.34 * r.v * (1 - p) * (1 - p));
      x.beginPath(); x.ellipse(cx, 1, w, w * .15, 0, 0, Math.PI); x.stroke();
    }
    if ($('progTrack').classList.contains('idle') || state.track && state.track.is_live) return;      // 没有进度可说，水面上也就没有那盏灯
    const b = $('progThumb').getBoundingClientRect(), lx = (b.left + b.width / 2) / K;
    for (let i = 0; i < 9; i++) {      // 进度那一点在水里的光
      const l = (13 - i) * (1 + .3 * Math.sin(t * 2.2 + i));
      x.fillStyle = white((day ? .85 : .5) * (1 - i / 9));
      x.fillRect(lx - l / 2 + (i * .5 + amp * .5) * Math.sin(t * 1.9 + i * 1.1), 2 + i * 4 + i * i * .35, l, 1.4);
    }
  }

  /* ---------- 听着声音动 ----------
     电平来自播放器自己（/api/music/spectrum），不用麦克风。听不到时（刚开始放、那边满了）水面自己轻轻地动。 */
  let ear = null, earRetry = 0, earWait = 4000, heard = 0, ringAt = 0;
  function listen(want) {
    if (!want) {
      clearTimeout(earRetry); earRetry = 0; earWait = 4000;
      if (ear) { ear.close(); ear = null; }
      return;
    }
    if (ear || earRetry || !window.EventSource) return;
    const s = ear = new EventSource('/api/music/spectrum');
    s.onmessage = e => {
      let f;
      try { f = JSON.parse(e.data); } catch (_) { return; }
      if (s !== ear || !Array.isArray(f) || f.length !== 4 || !f.every(v => v >= 0 && v <= 1)) return;
      const now = performance.now();
      earWait = 4000;
      if (f[0] || f[1] || f[2]) heard = now;
      target = f.slice(0, 3);
      if (f[3] > .3 && now - ringAt > 800) { ringAt = now; rings.push({ t: now, v: f[3] }); }
    };
    s.onerror = () => {
      if (s !== ear || s.readyState !== 2) return;      // 一时断开它自己会接上；被拒绝了才过一会儿再试
      s.close(); ear = null;
      earRetry = setTimeout(() => { earRetry = 0; sync(); }, earWait);
      earWait = Math.min(60000, earWait * 2);
    };
  }
  const BEAT = 66;      // 一秒十五张
  let timer = 0, due = 0;
  function tick() {
    timer = 0;
    if (!on() || !isPageActive()) return;
    const now = performance.now(), run = !!state.playing;
    if (now - heard > 700) target = run ? [.20 + .12 * Math.sin(now / 900), .30, .25] : [0, 0, 0];
    calm += ((run ? 1 : 0) - calm) * .16;
    level = level.map((v, i) => v + (target[i] - v) * (target[i] > v ? .6 : .18));
    rings = rings.filter(r => now - r.t < 1700);
    paintSea(now);
    if (!run && calm <= .02 && !rings.length) return;
    due = Math.max(due + BEAT, now + 20);      // 照着钟点排下一张，画的时间算在里面。提前几毫秒叫：大屏上计时器按 33 毫秒对齐，晚一点点就得多等一格
    timer = setTimeout(tick, due - performance.now() - 6);
  }

  /* ---------- 进出 ---------- */
  function words() {
    const t = state.track, n = (state.queue || []).length, src = srcOfTrack(t);
    const airplay = !!(t && !state.ambient && t.mid === 'airplay');
    const from = airplay ? '' : state.ambient ? '自然声' : { '': '', qq: 'QQ音乐', ne: '网易云', radio: '电台' }[src] ?? (t.is_subsonic ? nasSourceBadge(t) : '本地');
    const pos = !airplay && t && !state.ambient && n > 1 ? `第 ${(state.index || 0) + 1} / ${n} ${t.radio_id ? '集' : '首'}` : '';
    put('fpFrom', [from, pos].filter(Boolean).join(' · '));
    put('fpClock', $('railClock').textContent);
    const apLyric = !!(t && !state.ambient && t.mid === 'airplay' && t.title_is_lyric && t.lyric);
    R.toggleAttribute('data-bare', !t || !!state.ambient || (!!t.is_live && !apLyric) || !!t.radio_id);      // 本来就没有歌词的：名字放大
  }
  let held = false;
  function sync() {      // 每次读到播放状态、露面或盖住、进出时调用
    const seen = on() && isPageActive(), run = seen && !!state.playing;
    listen(run);
    if (run !== held) { held = run; srcHoldSaver(run && 'photo', 'full'); }      // 放着歌时不进屏保，到点照样息屏（和电子相框一样）
    if (!seen) { clearTimeout(timer); timer = 0; return warm(); }
    words();
    if (!timer && run) tick();
  }
  function refit() {      // 按钮和歌词换了位置：进度条的长度、当前那句歌词重新对一次
    syncProgTrackW();
    paintProgress(progBase.el, progBase.dur);
    centerActiveLyric(true);
    if (window.tsMarquee) window.tsMarquee.refreshAll();
  }
  let ready = '', soon = 0;      // ready：天和倒影是照哪张封面、多大的屏、深还是浅画的
  const look = () => [$('coverImg').src, innerWidth, innerHeight, light()].join();
  function paint() {
    const l = look();
    if (l === ready) return;
    measure();
    const face = faceOf(Math.round(geo.md / K));
    paintSky(face); paintMoon(face);
    ready = $('coverImg').complete ? l : '';
  }
  function repaint() {
    if (!on()) return warm();
    paint();
    if (!timer) tick();
  }
  const cold = () => !on() && isPageActive() && !!state.track && $('coverImg').complete && look() !== ready;      // 封面还在下载就先不画，下载好了会再来
  function warm() {      // 还没点开：换了封面，过一会儿先画好放着，点开时少等一下
    if (!soon && cold()) soon = setTimeout(() => { soon = 0; if (cold()) paint(); }, 1500);
  }
  function open() {
    if (on()) return;
    if (currentTab === 'queue') toggleQueue();
    closeSleepMenu();
    R.setAttribute('data-full', '');
    refit();
    repaint();
    sync();
  }
  function close(stay) {      // stay：是别处要打开别的页面，不用再退回打开列表以前的那一页
    if (!on()) return;
    R.removeAttribute('data-full');
    sync();
    if (!stay && currentTab === 'queue') toggleQueue();
    refit();
    requestAnimationFrame(() => centerActiveLyric(true));
  }
  const tab = () => { if (on()) { R.setAttribute('data-full', currentTab === 'queue' ? 'list' : ''); if (window.tsMarquee) window.tsMarquee.refreshAll(); } };
  $('coverImg').addEventListener('load', repaint);
  addEventListener('resize', () => { if (on()) { refit(); repaint(); } });
  new MutationObserver(repaint).observe(R, { attributes: true, attributeFilter: ['data-theme'] });
  return { on, open, close, tab, sync };
})();
