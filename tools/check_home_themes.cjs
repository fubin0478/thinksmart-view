// 桌面端离线回归。需 Node、Playwright（含 WebKit）和 Python 3。
// node tools/check_home_themes.cjs  或  BROWSER=chromium node tools/check_home_themes.cjs
'use strict';
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const playwright = require('playwright');
const device = path.resolve(__dirname, '../device');
const day = time => new Date('2026-06-20T' + time + ':00Z');
const json = data => ({ json: data });
const track = { title: '同名曲', mid: 'a', artist: '甲' };
const music = { playing: true, paused: false, elapsed: 87, duration: 269, track };
const catalog = () => JSON.parse(execFileSync('python3', ['-B', '-c',
  'import json, thinksmart_themes as t; print(json.dumps(t.build_admin_themes_response({})))'
], { cwd: path.join(device, 'system/bin') }));

async function openPage(browser, app, width, handle, framed = false) {
  const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 800 },
    hasTouch: true, timezoneId: 'UTC', serviceWorkers: 'block' });
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  page.setDefaultTimeout(6000);
  await page.clock.setFixedTime(day('08:26'));
  await page.addInitScript(() => {
    window.fieldDraws = 0;
    for (const [ctor, method] of [
      [window.CanvasRenderingContext2D, 'drawImage'],
      [window.WebGLRenderingContext, 'drawArrays']
    ]) {
      if (!ctor) continue;
      const original = ctor.prototype[method];
      ctor.prototype[method] = function (...args) {
        if (this.canvas.classList.contains('field')) window.fieldDraws++;
        return original.apply(this, args);
      };
    }
    window.EventSource = class extends EventTarget {
      constructor(url) { super(); if (url.includes('/api/music/spectrum')) window.spMeter = this; }
      close() { this.closed=true; }
    };
    window.WebSocket = class extends EventTarget { close() {} send() {} };
  });
  await page.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.hostname !== '127.0.0.1') return route.abort();
    if (framed && url.port === '8090') {
      const bridge = fs.readFileSync(path.join(device, 'kiosk/web/spectrum_layer.js'), 'utf8');
      return route.fulfill({ contentType: 'text/html', body: `<!doctype html><html class="ts-home">
        <body style="margin:0"><div id="tsVoiceCard"></div><div id="tsHomeLayer">
        <iframe style="width:1280px;height:800px;border:0" src="http://127.0.0.1:8095/"></iframe></div>
        <script>
        window.fromPlayer = [];
        window.webkit = { messageHandlers: { thinksmart: { postMessage(m) {
          if (m.cmd !== 'spectrum') return;
          fromPlayer.push(m);
          if (!m.stop && !window.dropReplies) {
            window.tsSpectrumAck({ seq: m.seq, ok: true, readout: !!m.info && !window.disablePanel });
          }
        } } } };
        ${bridge}</script>` });
    }
    const file = url.pathname.split('/').pop() || 'index.html';
    const dir = file === 'qrcode.js' ? 'kiosk' : app;
    const local = path.join(device, dir, 'web', (url.pathname.match(/^\/(wx|vista)\//) || [, ''])[1], file);
    if (/^[\w.-]+\.(html|js|css|svg|json|png|webp|ttf)$/.test(file) && fs.existsSync(local)) {
      return route.fulfill({ path: local });
    }
    const response = await handle(url.pathname, request);
    await route.fulfill(response || json({ ok: true, logged_in: true, plugins: {}, items: [], settings: {} }));
  });
  await page.goto(framed ? 'http://127.0.0.1:8090/' : app === 'admin' ? 'http://127.0.0.1:8097/admin/#themes' : 'http://127.0.0.1:8095/');
  return { page, errors };
}

async function checkHome(browser) {
  const writes = [];
  const state = { ok: true, music, home_theme: { active: 'classic' }, alarms: [],
    plugins: { qqmusic: true, photos: true, weather: true }, messages: { recent: [] } };
  let releaseLyrics, releasePhoto;
  const nextFrame = () => page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  const { page, errors } = await openPage(browser, 'home', 1280, async (url, req) => {
    if (url === '/api/home/state') return json(state);
    if (url === '/api/home/music' && req.method() === 'POST') writes.push(req.postDataJSON());
    if (url === '/api/home/music/lyrics') {
      if (state.music.track?.mid === 'b') await new Promise(resolve => { releaseLyrics = resolve; });
      return json({ ok: true, lyrics: [[0, '测试歌词']] });
    }
    if (url === '/api/home/photos') {
      return json({ ok: true, photos: [{ id: 'old', caption: '旧照片' }], settings: { interval: 30 } });
    }
    if (url === '/api/home/photos/file/old') {
      await new Promise(resolve => { releasePhoto = resolve; });
      return { path: path.join(device, 'home/web/wx/clear-day.webp') };
    }
    if (url.includes('calendar')) return json({ month: { days: [] }, today: {} });
    if (url.includes('weather')) return json({ ok: false });
  });
  const update = async changes => {
    Object.assign(state, changes);
    await page.evaluate(view => { st = view; render(); }, state);
  };
  const theme = active => update({ home_theme: { active } });
  const hold = async selector => {
    const bar = page.locator(selector);
    await bar.waitFor({ state: 'visible' });
    const r = await bar.boundingBox();
    await page.mouse.move(r.x + r.width * 0.7, r.y + r.height / 2);
    await page.mouse.down();
    return r;
  };
  await page.waitForFunction(() => lrcTimer && $('mLyric').textContent === '测试歌词');
  await page.tap('#dock [data-app=tools]');
  await page.tap('#tlHome');
  assert.equal(await page.evaluate(() => tlOpen()), false, '工具箱返回不应打开世界时钟');

  // 同名歌曲切换时，暂停返回第二首的歌词，清空队列后再放行。
  const response = page.waitForResponse('**/api/home/music/lyrics');
  const request = page.waitForRequest('**/api/home/music/lyrics');
  await update({ music: { ...music, track: { ...track, mid: 'b' } } });
  await request;
  assert.notEqual(await page.locator('#mLyric').textContent(), '测试歌词');
  await update({ music: { track: null, playing: false } });
  releaseLyrics();
  await (await response).finished();
  await nextFrame();
  assert.deepEqual(await page.evaluate(() => homeLyrics), [], '迟到的歌词不能写回空队列');
  await update({ music: { ...music, playing: false, duration: 14976, elapsed: 13844 } });
  await page.waitForFunction(() => {
    const t = $('mThumb').getBoundingClientRect();
    return t.width && Math.abs(t.left + t.width / 2 - $('mFill').getBoundingClientRect().right) < 1;
  });
  await hold('#mBar');
  assert.ok(await page.evaluate(() => mSeekDrag));
  await page.dispatchEvent('#mBar', 'pointerup', { pointerType: 'touch', pointerId: 88, isPrimary: false });
  assert.ok(await page.evaluate(() => mSeekDrag), '第二根手指不能提交进度');
  await page.setViewportSize({ width: 800, height: 1280 });
  await page.waitForFunction(() => !mSeekDrag);
  await page.mouse.up();

  await update({ home_theme: { active: 'spectrum' }, music: { ...music, volume: 42 } });
  await page.waitForFunction(() => window.spMeter && !window.spMeter.closed);
  assert.ok(await page.evaluate(() => !lrcTimer), '光谱打开后不需要经典桌面的歌词定时器');
  await page.evaluate(() => {
    window.failedSource = spMeter;
    failedSource.readyState = 2;
    failedSource.onerror();
  });
  await page.waitForFunction(() => failedSource.closed && spMeter !== failedSource && !spMeter.closed);
  const sp = name => page.locator('#tsSpectrum [data-act=' + name + ']:visible').first();
  const snap = async () => page.evaluate(() => document.querySelector('#tsSpectrum canvas').toDataURL());
  const frame = async vals => {
    await page.evaluate(data => spMeter.onmessage({ data: JSON.stringify(data) }), vals);
    await nextFrame();
  };
  await page.waitForFunction(() => document.querySelector('.l-word span').textContent === '测试歌词');
  const quiet = await snap();
  // 只给重拍，让频段和相位保持不变。比较 20 和 30 帧下同一时刻的实际画面。
  const pulse = await page.evaluate(() => {
    const field = document.querySelector('#tsSpectrum canvas.field');
    const probe = document.createElement('canvas');
    probe.width = probe.height = 64;
    const ctx = probe.getContext('2d');
    const sample = () => {
      ctx.clearRect(0, 0, 64, 64);
      ctx.drawImage(field, 0, 0, 64, 64);
      return ctx.getImageData(0, 0, 64, 64).data;
    };
    const base = sample();
    const raf = window.requestAnimationFrame;
    const clock = Object.getOwnPropertyDescriptor(performance, 'now');
    let start = performance.now();
    let paint;
    try {
      window.requestAnimationFrame = fn => { paint = fn; return -1; };
      Object.defineProperty(performance, 'now', { configurable: true, value: () => start });
      function play(times) {
        spMeter.onmessage({ data: '[0,0,0,1]' });
        const changes = times.map(time => {
          paint(start + time);
          return sample().reduce((sum, x, i) => sum + Math.abs(x - base[i]), 0);
        });
        const before = fieldDraws;
        spMeter.onmessage({ data: '[0,0,0,0]' });
        start += 1000;
        return { changes, still: fieldDraws === before };
      }
      const regular = play([0, 33, 66, 100, 133, 166, 200, 300, 500, 800]);
      const slower = play([0, 50, 100, 150, 200]);
      return { ...regular, slowPeak: slower.changes[2] };
    } finally {
      if (clock) Object.defineProperty(performance, 'now', clock);
      else delete performance.now;
      window.requestAnimationFrame = raf;
    }
  });
  const peak = Math.max(...pulse.changes);
  assert.equal(pulse.changes[3], pulse.slowPeak, '相同时间的重拍形态不应依赖绘制次数');
  assert.ok(pulse.changes[0] > 0 && pulse.changes[0] < peak, '重拍应立即响应并在后续帧逐步展开');
  assert.ok(pulse.changes.at(-1) < peak, '单个重拍应自然回落');
  assert.ok(pulse.still, '静音时保留当前形态，不能突然缩回');
  const ticks = await page.evaluate(async () => {
    const start = fieldDraws;
    spMeter.onmessage({ data: '[0.85,0.5,0.2,1]' });
    for (let i = 0; i < 5; i++) await new Promise(requestAnimationFrame);
    return fieldDraws - start;
  });
  assert.ok(ticks > 1, '两次音频数据之间要根据显示刷新平滑过渡');
  assert.ok(quiet !== await snap(), '重拍应改变光环');
  await frame([0, 0, 0, 0]);
  const idleDraws = await page.evaluate(() => fieldDraws);
  const still = await snap();
  await page.waitForTimeout(300);
  assert.ok(still === await snap(), '没有音乐数据时不能自发跳拍');
  assert.equal(await page.evaluate(() => fieldDraws), idleDraws, '静音后不能继续空绘');
  await frame([.7, .3, .2, .8]);
  await page.waitForTimeout(320);
  const afterGap = await page.evaluate(() => fieldDraws);
  await nextFrame();
  assert.equal(await page.evaluate(() => fieldDraws), afterGap, '停止收包后应自动停绘');
  const ring = await hold('#tsSpectrum .tapring');
  await page.mouse.move(ring.x + ring.width * 0.7 - 26, ring.y + ring.height / 2);
  await page.mouse.up();
  assert.equal(await page.locator('.waveview').getAttribute('data-mode'), 'home', '短滑不应误入沉浸模式');
  await sp('glow').tap();
  await page.waitForSelector('.waveview[data-mode=glow]');
  await sp('home').tap();
  await sp('lines').tap();
  assert.equal(await page.locator('.lyricstage .read').textContent(), '测试歌词');
  await sp('adjust').tap();
  assert.ok(await page.evaluate(() => spMeter.closed), '切离光效页应关闭音频订阅');
  await sp('color').tap();
  await sp('reduce').tap();
  await sp('glow').tap();
  assert.ok(await page.evaluate(() => spMeter.closed), '减少动态效果不订阅音频');
  await sp('adjust').tap();
  await sp('reduce').tap();
  await sp('home').tap();
  await page.waitForFunction(() => !spMeter.closed);
  const band = await hold('#tsSpectrum .band');
  const hint = page.locator('#tsSpectrum .seek-hint');
  assert.ok(await hint.isVisible());
  assert.match(await hint.textContent(), /^3:0[78]$/);
  const cursor = await page.locator('#tsSpectrum .cursor').boundingBox();
  const label = await hint.boundingBox();
  assert.ok(Math.abs(cursor.x - (label.x + label.width / 2)) < 2, '拖动提示应跟随进度指针');
  await page.mouse.move(band.x + band.width * .5, band.y - 88);
  assert.equal(await page.locator('#tsSpectrum .trackline time').first().textContent(), '松手取消');
  assert.ok(!await hint.isVisible());
  await page.mouse.up();
  await hold('#tsSpectrum .band');
  await page.setViewportSize({ width: 1280, height: 800 });
  await nextFrame();
  await page.mouse.up();
  assert.ok(!await hint.isVisible(), '旋转会结束拖动');
  await hold('#tsSpectrum .band');
  await update({ music: { ...music, volume: 42, track: { ...track, mid: 'other' } } });
  await page.mouse.up();
  assert.ok(!await hint.isVisible(), '同名歌曲切换会结束拖动');
  await sp('apps').tap();
  await sp('calendar').tap();
  assert.ok(await page.evaluate(() => calW === $('calView').clientWidth));
  const plugins = state.plugins;
  await update({ plugins: { ...plugins, calendar: false, weather: false, qqmusic: false } });
  assert.equal(await page.locator('.waveview').getAttribute('data-mode'), 'home');
  await sp('apps').tap();
  assert.ok(!await page.locator('.sp-grid').getByText(/^(天气|日历|音乐)$/).count());
  await update({ plugins, music: { ...music, playing:false, paused:true } });
  assert.ok(await page.locator('.sp-grid').getByText('音乐', { exact: true }).isVisible());
  await sp('home').tap();
  assert.ok(await page.evaluate(() => spMeter.closed));
  await update({ music: { track:null, playing:false, volume:40 } });
  assert.equal(await page.locator('.l-title').textContent(), '选一首歌');
  await update({ music: { ...music, volume:40 } });
  await page.waitForFunction(() => !spMeter.closed);
  const beforeLoss = await page.evaluate(() => {
    const canvas = document.querySelector('#tsSpectrum .field');
    const gl = canvas.getContext('webgl');
    if (gl) {
      const ext = gl.getExtension('WEBGL_lose_context');
      if (ext) ext.loseContext();
      else canvas.dispatchEvent(new Event('webglcontextlost'));
    }
    return fieldDraws;
  });
  await page.waitForFunction(() => !!document.querySelector('#tsSpectrum .field').getContext('2d'));
  await frame([.8, .4, .1, 1]);
  assert.ok(await page.evaluate(() => fieldDraws) > beforeLoss, '丢失图形上下文后仍可绘制');
  await theme('classic');
  await nextFrame();
  assert.ok(await page.evaluate(() => spMeter.closed && !document.documentElement.hasAttribute('data-sp-pane')));
  assert.ok(!await page.isVisible('#tsSpectrum'));

  await theme('buddy');
  await page.clock.setFixedTime(day('02:02'));
  await page.evaluate(() => tickClock());
  await page.waitForFunction(() => tsBuddy.state().base === 'sleepy' && $('bdTime').textContent === '02:02');
  await theme('gallery');
  await page.waitForFunction(() => tsGallery.state().night);
  await page.clock.setFixedTime(day('08:26'));
  await page.evaluate(() => tickClock());
  const photo = page.waitForRequest('**/api/home/photos/file/old');
  await update({ photos: { count: 1, rev: 1 }, home_theme: { active: 'gallery', backdrop: 'photos' } });
  await photo;
  await update({ photos: { count: 0, rev: 2 } });
  releasePhoto();
  await nextFrame();
  assert.equal(await page.evaluate(() => tsGallery.state().photoShown || !!document.querySelector('.gal-img')), false);
  assert.doesNotMatch(await page.locator('#galCap').textContent(), /旧照片/);

  // 窗景：照片、玻璃和数字字体都取得到；点日期换成日历，再点回来；底栏一直是一排，竖屏超过 9 个左右滑；换走以后不留痕迹
  await theme('vista');
  await page.waitForFunction(() => document.querySelector('#tsVista .vs-ph.in'));
  assert.equal(await page.locator('#tsVista .vs-time').textContent(), '08:26');
  assert.match(await page.locator('#tsVista .vs-cred').textContent(), /摄影 .+，CC BY/);
  assert.ok(await page.evaluate(async () => (await document.fonts.load('100px "TS Vista"', '08:26')).length));
  await page.tap('#tsVista .vs-date');
  await page.waitForFunction(() => document.documentElement.dataset.vsPane === 'cal' && $('calCard').getBoundingClientRect().height > 400);
  await page.tap('#tsVista [data-vs=home]');
  assert.equal(await page.evaluate(() => document.documentElement.dataset.vsPane), undefined);
  const rows = () => page.evaluate(() => new Set([...$('dock').querySelectorAll('.app,.qk')].map(e => Math.round(e.getBoundingClientRect().top))).size);
  assert.equal(await rows(), 1);
  await page.setViewportSize({ width: 800, height: 1280 });
  await page.waitForFunction(() => /-p\.webp/.test(document.documentElement.style.getPropertyValue('--vs-photo')));
  assert.equal(await rows(), 1);
  // 竖屏的底栏：9 个以内平分；多了就左右滑，边上露出半个、淡出，滑到头两边留白一样
  const dock = () => page.evaluate(() => {
    const d = $('dock'), b = [...d.querySelectorAll('.app,.qk')].map(e => e.getBoundingClientRect()), s = d.getBoundingClientRect();
    return { n: b.length, ...document.documentElement.dataset, room: d.scrollWidth - d.clientWidth, first: Math.round(b[0].left - s.left), last: Math.round(s.right - b.at(-1).right),
      cut: b.some(r => r.left < s.right - 20 && r.right > s.right + 20) };
  });
  const extra = on => update({ plugins: { ...state.plugins, muse: on, market: on, server: on, tutor: on, photos: true, qqmusic: true } });
  await extra(true);
  const many = await dock();
  assert.ok(many.n > 9 && many.vsDock === 'slide' && many.vsMore === 'r' && many.room > 50 && many.cut && many.first === 10, JSON.stringify(many));
  assert.equal(await rows(), 1);
  await page.evaluate(() => { $('dock').scrollLeft = 9999; });
  await page.waitForFunction(() => document.documentElement.dataset.vsMore === 'l');
  assert.equal((await dock()).last, 10);
  await extra(false);
  const few = await dock();
  assert.ok(few.n <= 9 && few.vsDock === 'fit' && !few.vsMore && few.room === 0 && few.first === few.last, JSON.stringify(few));
  assert.equal(await rows(), 1);
  const missing = await page.evaluate(async () => {
    const css = getComputedStyle(document.documentElement), bad = [];
    for (const k of ['photo', 'glass', 'pg-msg', 'pg-time', 'pg-tool', 'pg-muse', 'pg-days', 'pg-run']) {
      const u = /url\(["']?([^"')]+)/.exec(css.getPropertyValue(k.startsWith('pg') ? '--' + k : '--vs-' + k));
      if (!u || !(await fetch(u[1])).ok) bad.push(k);
    }
    return bad;
  });
  assert.deepEqual(missing, [], '每一页的底图都要取得到');
  await page.setViewportSize({ width: 1280, height: 800 });
  await theme('classic');
  await nextFrame();
  assert.ok(!await page.isVisible('#tsVista'));
  assert.ok(await page.isVisible('#time'));
  assert.deepEqual(writes, [], '取消拖动和切换主题都不应向播放器发送指令');
  assert.deepEqual(errors, []);
  await page.close();
}

async function checkSpectrumLayer(browser) {
  const state = { ok: true, music: { ...music, volume: 42 }, home_theme: { active: 'spectrum' },
    alarms: [], plugins: { qqmusic: true }, messages: { recent: [] } };
  const { page, errors } = await openPage(browser, 'home', 1280, url => {
    if (url === '/api/home/state') return json(state);
    if (url.includes('lyrics')) return json({ ok: true, lyrics: [[0, '播放测试']] });
    if (url.includes('calendar')) return json({ month: { days: [] }, today: {} });
    if (url.includes('weather')) return json({ ok: false });
  }, true);
  const frame = page.frames().find(f => f.url().startsWith('http://127.0.0.1:8095/'));
  await frame.waitForFunction(() => window.spMeter && !spMeter.closed);
  await frame.evaluate(() => {
    window.thinksmartShell = { spectrum: true };
    window.feed = setInterval(() => spMeter.onmessage({ data: '[0.5,0.3,0.25,0.9]' }), 40);
  });
  const live = mode => page.waitForFunction(m => window.fromPlayer.at(-1)?.mode === m, mode);
  const stopped = () => page.waitForFunction(() => window.fromPlayer.at(-1)?.stop);
  await live('home');
  await page.waitForFunction(() => window.fromPlayer.length >= 5);
  const webControls = visible => frame.waitForFunction(show =>
    ['.trackline time:first-child', '.bars', '.playhead', '.l-word'].every(selector =>
      document.querySelector('#tsSpectrum ' + selector).style.opacity === (show ? '' : '0')), visible);
  await webControls(false);
  await frame.evaluate(() => {
    const t = liveMusicSec();
    homeLyrics = [[0, '播放测试'], [t + 0.5, '第二句'], [t + 16, '第三句']];
  });
  await page.waitForFunction(() => window.fromPlayer.at(-1)?.info?.[3] === '第二句');
  const [box, elapsed, duration, line, next] = await page.evaluate(() => fromPlayer.at(-1).info);
  assert.equal(box.length, 7);
  assert.ok(box.every(x => Number.isInteger(x) && x > 0 && x < 1280));
  assert.ok(elapsed >= 87 && elapsed < duration);
  assert.deepEqual([duration, line, next], [269, '第二句', '第三句']);
  assert.equal(await frame.locator('#tsSpectrum .l-word').getAttribute('aria-label'), line);
  const before = await frame.evaluate(() => fieldDraws);
  const count = await page.evaluate(() => fromPlayer.length);
  await page.waitForFunction(n => window.fromPlayer.length >= n + 6, count);
  assert.equal(await frame.evaluate(() => fieldDraws), before, '接管后网页应停止重复绘制');
  await page.evaluate(() => { window.disablePanel = true; });
  await webControls(true);
  assert.equal(await frame.locator('#tsSpectrum .l-word span').textContent(), line);
  await page.evaluate(() => { window.disablePanel = false; });
  await webControls(false);
  const bar = await frame.locator('#tsSpectrum .band input').boundingBox();
  await page.mouse.move(bar.x + bar.width * .6, bar.y + bar.height / 2);
  await page.mouse.down();
  await webControls(true);
  await frame.locator('#tsSpectrum .seek-hint').waitFor();
  await page.mouse.move(bar.x + bar.width * .6, bar.y - 80);
  await page.mouse.up();
  await webControls(false);
  await page.evaluate(() => document.querySelector('#tsVoiceCard').classList.add('show'));
  await stopped();
  await webControls(true);
  await frame.waitForFunction(n => fieldDraws > n, before);
  await page.evaluate(() => document.querySelector('#tsVoiceCard').classList.remove('show'));
  await live('home');
  await frame.locator('#tsSpectrum .tapring').tap();
  await live('glow');
  assert.equal(await page.evaluate(() => fromPlayer.at(-1).info), null);
  await webControls(true);
  await page.evaluate(() => { window.dropReplies = true; });
  await stopped();
  const resume = await frame.evaluate(() => fieldDraws);
  await frame.waitForFunction(n => fieldDraws > n, resume);
  await frame.evaluate(() => {
    clearInterval(window.feed);
    spMeter.onmessage({ data: '[0,0,0,0]' });
  });
  assert.deepEqual(errors, []);
  await page.close();
}

async function checkStore(browser, width) {
  const data = catalog();
  data.themes.find(t => t.id === 'vista').dock_slots.forEach(s => { s.visible = true; });   // 插件全开，按钮最多的时候
  const { page, errors } = await openPage(browser, 'admin', width, (url, req) => {
    if (url !== '/admin/api/themes') return;
    if (req.method() === 'POST') {
      const body = req.postDataJSON();
      if (body.theme_id) Object.assign(data.themes.find(t => t.id === body.theme_id), body);
      if (body.active_theme) {
        data.active_theme = body.active_theme;
        for (const t of data.themes) t.active = t.id === data.active_theme;
      }
    }
    return json(data);
  });
  await page.locator('[data-theme-card=spectrum]').waitFor();
  assert.deepEqual(await page.locator('[data-theme-card]').evaluateAll(a => a.map(x => x.dataset.themeCard)),
    ['classic', 'vista', 'gallery', 'buddy', 'spectrum'], '正在用的排第一，新主题排第二');
  await page.tap('button[data-theme-open=spectrum]');
  await page.tap('[data-ts-gview=clock]');
  assert.equal(await page.locator('#themeDockPreview[data-key=spectrum-1]').count(), 1);
  assert.ok(await page.locator('#themeDockLive').evaluate(strip => {
    const rect = strip.getBoundingClientRect();
    return !rect.width || [...strip.querySelectorAll('.ts-sp-grid span')].every(tile => {
      const r = tile.getBoundingClientRect();
      return r.top >= rect.top && r.bottom <= rect.bottom && r.height > 15;
    });
  }), '手机排序预览要显示完整的应用网格');
  await page.tap('[data-ts-gview=tap]');
  const size = await page.locator('#themeDockPreview .ts-sp-grid span').count();
  await page.tap('[data-dock-hide=music]');
  assert.equal(await page.locator('#themeDockPreview .ts-sp-grid span').count(), size - 1);
  await page.tap('[data-dock-hide=music]');
  await page.tap('#btnThemeBack');

  // 窗景：图标按大屏的排法摆在玻璃上，一直是一排；竖屏超过 9 个露出半个，正在挪的那个跟着露出来，关到 9 个以内平分
  await page.tap('button[data-theme-open=vista]');
  await page.tap('[data-ts-orient=port]');
  const tiles = () => page.locator('#themeDockPreview').evaluate(scr => {
    const box = scr.querySelector('.ts-vs-dock'), s = box.getBoundingClientRect(), own = [...scr.querySelectorAll('.ts-vs-tile')], all = own.map(e => e.getBoundingClientRect()), hl = own.find(e => e.classList.contains('hl'));
    const inside = r => r.left >= s.left - 1 && r.right <= s.right + 1 && r.top >= s.top - 1 && r.bottom <= s.bottom + 1;
    return { n: all.length, rows: new Set(all.map(r => Math.round(r.top))).size, inside: all.every(inside), more: box.className.slice(10).trim(), hl: hl && hl.dataset.vsId, seen: !!hl && inside(hl.getBoundingClientRect()) };
  });
  await page.waitForTimeout(400);
  const full = await tiles();
  assert.ok(full.n > 9 && full.rows === 1 && !full.inside && full.more === 'r', JSON.stringify(full));
  await page.tap('.ts-dock-row[data-dock-id=settings] .ts-dock-name');
  await page.waitForTimeout(400);
  const end = await tiles();
  assert.ok(end.hl === 'settings' && end.seen && end.more === 'l', JSON.stringify(end));
  for (const id of ['photos', 'focus', 'server', 'tutor', 'muse', 'tools']) {
    if (await page.locator('[data-dock-hide=' + id + '][aria-checked=true]').count()) await page.tap('[data-dock-hide=' + id + ']');
  }
  await page.waitForTimeout(400);
  const few = await tiles();
  assert.ok(few.n <= 9 && few.rows === 1 && few.inside && !few.more, JSON.stringify(few));
  await page.evaluate(() => closeThemeDetail(true));
  await page.tap('button[data-theme-open=gallery]');
  await page.tap('[data-dock-hide=music]');
  for (const selector of ['[data-ts-backdrop=weather]', '#btnThemeActivate', '#btnThemeDockSave']) {
    const response = page.waitForResponse(r => r.url().endsWith('/admin/api/themes') && r.request().method() === 'POST');
    await page.tap(selector);
    await response;
    await page.waitForFunction(() => !_themeBusy);
    assert.deepEqual(await page.evaluate(() => _themeDraftHidden), ['music']);
    assert.equal(await page.evaluate(() => _themeHasUnsaved()), selector !== '#btnThemeDockSave');
  }
  assert.deepEqual(data.themes.find(t => t.id === 'gallery').dock_hidden, ['music']);
  assert.deepEqual(errors, []);
  await page.close();
}

(async () => {
  const engine = process.env.BROWSER || 'webkit';
  const browser = await playwright[engine].launch({ executablePath: process.env.BROWSER_PATH });
  try {
    await checkHome(browser);
    await checkSpectrumLayer(browser);
    for (const width of [390, 1440]) await checkStore(browser, width);
    console.log(engine, '五套主题与商店回归通过');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
