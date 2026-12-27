// Instantiated with the sheet. Shared device state and the chat stream live in app.js.
document.currentScript.mountSettings = function (listen, clean) {
'use strict';
/* ---- settings: unified smart brightness, theme & orientation ---- */
let svPreviewRequest = 0;
let brightEdit = null, brightPreviewTimer = 0, brightPreviewSent = 0, brightPreviewBusy = false, brightPendingLv = null;
let dispEtag = '', _lastBrightSig = '';
const UTF8_ENC = new TextEncoder();

function currentThemeState() {
  if (window.__tsTheme && typeof window.__tsTheme.get === 'function') return window.__tsTheme.get();
  let mode = 'auto';
  try { if (localStorage.getItem('ts.themeMode') === 'manual') mode = 'manual'; } catch (e) {}
  return { theme: document.documentElement.classList.contains('ts-light') ? 'light' : 'dark', mode };
}
function currentOrientState() {
  if (window.__tsOrient && typeof window.__tsOrient.get === 'function') return window.__tsOrient.get();
  let mode = 'auto';
  try { const m = localStorage.getItem('ts.orientMode'); if (m === 'portrait' || m === 'landscape') mode = m; } catch (e) {}
  return { mode, sensor: null };
}
function brightSetting() {
  const baseLv = dispState.loaded ? dispState.level : ((ui.status.brightness && ui.status.brightness.level != null) ? ui.status.brightness.level : 100);
  const dimmed = dispState.loaded ? dispState.dimmed : !!(ui.status.brightness && ui.status.brightness.dimmed);
  return {
    level: brightEdit !== null ? brightEdit : baseLv,
    auto: brightEdit !== null ? false : !!dispState.auto,
    lux: dispState.lux,
    sensor_ok: !!dispState.sensor_ok,
    dimmed: brightEdit !== null ? false : dimmed,
  };
}
function renderBright() {
  const b = brightSetting();
  const th = currentThemeState();
  const activeThemeBtn = th.mode === 'auto' ? 'auto' : th.theme;
  const orSt = currentOrientState();
  const orMode = orSt.mode || 'auto';
  const luxTxt = (b.sensor_ok && typeof b.lux === 'number') ? `环境光 ${Math.round(b.lux)} lx` : '';
  const sig = `${b.level}|${b.auto?1:0}|${luxTxt}|${b.sensor_ok?1:0}|${dispState.loaded?1:0}|${brightEdit===null?1:0}|${activeThemeBtn}|${orMode}`;
  if (sig === _lastBrightSig) return;
  _lastBrightSig = sig;
  if (brightEdit === null) $('brightRange').value = b.level;
  setBarPos($('brightRange'), b.level);
  $('brightNum').textContent = b.level + '%';

  const sensorEl = $('brightSensor');
  if (sensorEl) {
    sensorEl.textContent = luxTxt;
    sensorEl.classList.toggle('auto', !!b.auto);
  }
  const autoBtn = $('brightAutoBtn');
  if (autoBtn) autoBtn.disabled = dispState.loaded && !b.sensor_ok && !b.auto;
  for (const btn of document.querySelectorAll('#brightModeSeg button')) {
    btn.classList.toggle('on', (btn.dataset.brightMode === 'auto') === !!b.auto);
  }
  for (const btn of document.querySelectorAll('#brightPresets button')) {
    const lv = Number(btn.dataset.lv);
    btn.classList.toggle('on', !b.auto && Math.abs(b.level - lv) <= 2);
  }
  for (const btn of document.querySelectorAll('#themeSeg button')) {
    btn.classList.toggle('on', btn.dataset.themeBtn === activeThemeBtn);
  }
  for (const btn of document.querySelectorAll('#orientSeg button')) {
    btn.classList.toggle('on', btn.dataset.orientBtn === orMode);
  }

  $('brightNote').textContent = b.auto ? '正在跟着环境光自动调；拖动滑条就改回手动。' : '';
}


async function pollDisplayState() {
  clearTimeout(dispPollTimer); dispPollTimer = 0;
  if (!$('settings').classList.contains('on') || document.hidden || isSaverOrBlank()) return;
  try {
    const r = await fetch('/api/display', {
      cache: 'no-store',
      headers: dispEtag ? { 'If-None-Match': dispEtag } : undefined,
    });
    if (isSaverOrBlank()) return;
    if (r.status !== 304 && r.ok) {
      dispEtag = r.headers.get('ETag') || '';
      const j = await r.json();
      if (isSaverOrBlank()) return;
      Object.assign(dispState, {
        loaded: true,
        auto: !!j.auto,
        level: typeof j.level === 'number' ? j.level : dispState.level,
        lux: typeof j.lux === 'number' ? j.lux : null,
        sensor_ok: !!j.sensor_ok,
        dimmed: !!j.dimmed,
      });
      if (brightEdit === null) renderBright();
    }
  } catch (e) {}
  if ($('settings').classList.contains('on') && setSection === 'display' && !document.hidden && !isSaverOrBlank()) {
    dispPollTimer = setTimeout(pollDisplayState, 2200);
  }
}

function sendBrightPreview(lv) {
  brightPendingLv = lv;
  const fire = async () => {
    if (brightPreviewBusy || brightPendingLv === null) return;
    const v = brightPendingLv;
    brightPendingLv = null;
    brightPreviewBusy = true;
    brightPreviewSent = Date.now();
    try {
      await fetch('/api/display/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ level: v }),
      });
    } catch (e) {} finally {
      brightPreviewBusy = false;
      if (brightPendingLv !== null) sendBrightPreview(brightPendingLv);
    }
  };
  clearTimeout(brightPreviewTimer);
  const wait = Math.max(0, 40 - (Date.now() - brightPreviewSent));
  if (wait === 0 && !brightPreviewBusy) fire();
  else brightPreviewTimer = setTimeout(fire, wait || 40);
}

async function sendDisplayChange(body) {
  dispEtag = '';
  try {
    const resp = await fetch('/api/display', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (resp.status === 404 && 'level' in body) {
      const fb = await (await fetch('/api/brightness', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ level: body.level }),
      })).json();
      if (fb.ok === false) toast(fb.error || '没保存上', 'error');
      return fb;
    }
    const r = await resp.json();
    if (r.ok === false) {
      toast(r.error || '没保存上', 'error');
      return r;
    }
    Object.assign(dispState, {
      loaded: true,
      auto: !!r.auto,
      level: typeof r.level === 'number' ? r.level : dispState.level,
      lux: typeof r.lux === 'number' ? r.lux : dispState.lux,
      sensor_ok: 'sensor_ok' in r ? !!r.sensor_ok : dispState.sensor_ok,
      dimmed: !!r.dimmed,
    });
    return r;
  } catch (e) {
    toast('没保存上：客户端没有响应', 'error');
    return { ok: false };
  }
}

bindSmartSlider($('brightRange'), v => {
  brightEdit = v;
  $('brightRange').value = v;
  renderBright();
  sendBrightPreview(v);
}, v => {
  clearTimeout(brightPreviewTimer);
  brightPendingLv = null;
  brightEdit = v;
  $('brightRange').value = v;
  renderBright();
  sendDisplayChange({ level: v }).then(() => {
    if (brightEdit === v) brightEdit = null;
    renderStatus();
  });
});

$('brightModeSeg').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-bright-mode]');
  if (!b || b.disabled) return;
  const wantAuto = b.dataset.brightMode === 'auto';
  brightEdit = null;
  sendDisplayChange({ auto: wantAuto }).then(() => renderBright());
});
$('brightPresets').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-lv]');
  if (!b) return;
  const lv = Number(b.dataset.lv);
  brightEdit = lv;
  $('brightRange').value = lv;
  renderBright();
  sendDisplayChange({ level: lv }).then(() => {
    if (brightEdit === lv) brightEdit = null;
    renderStatus();
  });
});
$('themeSeg').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-theme-btn]');
  if (!b) return;
  const v = b.dataset.themeBtn;
  if (window.__tsTheme && typeof window.__tsTheme.set === 'function') {
    window.__tsTheme.set(v);
  } else {
    const mode = v === 'auto' ? 'auto' : 'manual';
    try { localStorage.setItem('ts.themeMode', mode); } catch (err) {}
    const h = new Date().getHours();
    const isLight = v === 'light' || (v === 'auto' && h >= 7 && h < 18);
    document.documentElement.classList.toggle('ts-light', isLight);
    try { localStorage.setItem('ts.theme', isLight ? 'light' : 'dark'); } catch (err) {}
  }
  renderBright();
});
$('orientSeg').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-orient-btn]');
  if (!b) return;
  const m = b.dataset.orientBtn;
  if (window.__tsOrient && typeof window.__tsOrient.setMode === 'function') {
    window.__tsOrient.setMode(m);
  } else {
    try { localStorage.setItem('ts.orientMode', m); } catch (err) {}
    document.documentElement.classList.toggle('ts-portrait', m === 'portrait');
  }
  renderBright();
});
listen(window, 'ts-ui-sync', renderBright);

/* Screen power and saver have separate rules, both relative to the last input. */
const idlePeriod = s => s.scheduled ? s.start + ' 至 ' + (s.end < s.start ? '次日 ' : '') + s.end : '全天';
function closeIdleEditor(p) {
  $(p+'Editor').hidden = true;
  $(p+'Edit').setAttribute('aria-expanded', 'false');
}
function renderIdleWindow(p, s) {
  const sw = $(p+'Schedule');
  sw.setAttribute('aria-checked', String(s.scheduled));
  sw.disabled = !s.enabled;
  $(p+'ScheduleRow').classList.toggle('off', !s.enabled);
  $(p+'ScheduleNote').textContent = !s.enabled ? '已停用，保留时段设置' : s.scheduled ? '按设备当地时间生效' : '全天生效';
  $(p+'Window').hidden = !s.enabled || !s.scheduled;
  if ($(p+'Window').hidden) closeIdleEditor(p);
  $(p+'Start').textContent = s.start;
  $(p+'End').textContent = (s.end < s.start ? '次日 ' : '') + s.end;
}
function bindIdleWindow(p, get, save) {
  const box = $(p+'Editor');
  $(p+'Schedule').addEventListener('click', () => save({ scheduled: !get().scheduled }));
  $(p+'Edit').addEventListener('click', () => {
    if (!box.hidden) return closeIdleEditor(p);
    closeIdleEditor(p === 'sv' ? 'off' : 'sv');
    const s = get(), digits = (s.start + ':' + s.end).split(':').map(Number);
    const cols = ['开始时', '开始分', '结束时', '结束分'].map((name, i) =>
      '<div><span>'+name+'</span><button type="button" data-i="'+i+'" data-step="1" aria-label="增加'+name+'">＋</button>'+
      '<b></b><button type="button" data-i="'+i+'" data-step="-1" aria-label="减少'+name+'">−</button></div>');
    cols.splice(2, 0, '<span>至</span>');
    box.innerHTML = '<div class="idle-numbers">'+cols.join('')+'</div><div class="idle-actions"><small aria-live="polite"></small>'+
      '<button type="button" class="bt">取消</button><button type="button" class="bt solid">保存时段</button></div>';
    const [cancel, ok] = box.querySelectorAll('.idle-actions button');
    const values = () => ({start: pad(digits[0])+':'+pad(digits[1]), end: pad(digits[2])+':'+pad(digits[3])});
    function refresh() {
      box.querySelectorAll('b').forEach((b,i)=>{ b.textContent = pad(digits[i]); });
      const { start, end } = values();
      ok.disabled = start === end;
      box.querySelector('small').textContent = ok.disabled ? '开始和结束不能相同' : (end < start ? '次日结束' : '当天结束');
    }
    for (const b of box.querySelectorAll('[data-step]')) {
      const i = Number(b.dataset.i), size = i % 2 ? 60 : 24;
      const step = () => { digits[i] = (digits[i]+Number(b.dataset.step)+size)%size; refresh(); };
      let repeat, repeated = false;
      const stop = () => clearTimeout(repeat);
      b.onpointerdown = e => {
        repeated = false;
        b.setPointerCapture(e.pointerId);
        const more = () => {
          if (box.hidden || !b.isConnected || !b.hasPointerCapture(e.pointerId)) return;
          repeated = true; step(); repeat = setTimeout(more, 115);
        };
        repeat = setTimeout(more, 480);
      };
      b.onpointerup = b.onlostpointercapture = b.onpointercancel = stop;
      b.onclick = e => { if (!repeated || !e.detail) step(); };
    }
    cancel.onclick = () => closeIdleEditor(p);
    ok.onclick = () => {
      if (ok.disabled) return;
      const edit = values(), latest = get();
      // Keep a time changed in the web admin while this editor was open.
      for (const k of ['start','end']) if (edit[k] === s[k]) delete edit[k];
      if ((edit.start ?? latest.start) === (edit.end ?? latest.end)) {
        toast('时段已更新，开始和结束不能相同', 'error'); return;
      }
      if (Object.keys(edit).length) save(edit);
      closeIdleEditor(p);
    };
    refresh();
    box.hidden = false;
    $(p+'Edit').setAttribute('aria-expanded','true');
    box.scrollIntoView({block:'nearest'});
  });
}
const saverLevel = value => {
  $('svLevel').value = value;
  setBarPos($('svLevel'),value);
  $('svLevelVal').textContent = value + '%';
};
const svEdit = {};
function svSetting() {
  return Object.assign({ enabled: true, minutes: 2, style: 'flip', scheduled:false, start:'06:30', end:'23:00', brightness_mode:'style', brightness:20 }, ui.status.screensaver || {}, svEdit);
}
let _lastSvSig = '';
// 屏保样式总是两行：看得见几个就平分成两行。一行最多竖屏 4 个、横屏 6 个，再加样式才会有第三行，名字不会挤在一起
function svStyleGrid() {
  const box = $('svStyleSeg'), n = [...box.children].filter(b => !b.hidden).length, half = Math.max(2, Math.ceil(n / 2));
  box.style.setProperty('--np', Math.min(half, 4));
  box.style.setProperty('--nl', Math.min(half, 6));
}
svStyleGrid();
const svPhotosOn = () => window.__tsPlugins?.photos !== false, svMuseOn = () => window.__tsPlugins?.muse !== false;
// 存着的样式要是属于关掉的插件，实际用的是翻页时钟；高亮的那一格和「预览」都按这个来
const svStyleNow = s => ((!svPhotosOn() && s.style === 'photo') || (!svMuseOn() && s.style === 'muse') || (s.style === 'market' && !window.__tsPlugins?.market) ? 'flip' : s.style);
function renderScreensaver() {
  const s = svSetting();
  const photosOn = svPhotosOn(), museOn = svMuseOn(), effStyle = svStyleNow(s);
  const sig = JSON.stringify([s,effStyle,photosOn,museOn]);
  if (sig === _lastSvSig) return;
  _lastSvSig = sig;
  $('svSwitch').setAttribute('aria-checked', String(!!s.enabled));
  $('svStyleRow').classList.toggle('off', !s.enabled);
  $('svMinutesRow').classList.toggle('off', !s.enabled);
  $('svMinutes').classList.toggle('off', !s.enabled);
  $('svLightRow').classList.toggle('off', !s.enabled);
  $('svPreviewBtn').disabled = !s.enabled;
  for (const b of $('svStyleSeg').children) b.classList.toggle('on', b.dataset.svStyle === effStyle);
  for (const b of $('svMinutes').children) b.classList.toggle('on', Number(b.dataset.m) === s.minutes);
  renderIdleWindow('sv',s);
  for (const b of $('svLightMode').children) {
    b.classList.toggle('on',b.dataset.mode === s.brightness_mode);
    b.disabled = !s.enabled;
  }
  $('svLevelBar').hidden = s.brightness_mode !== 'custom';
  $('svLevel').disabled = !s.enabled;
  $('svLightNote').textContent = s.brightness_mode === 'style' ? '时钟、Muse 和纯黑用最低亮度，相框和行情跟随系统' :
    s.brightness_mode === 'system' ? '与桌面保持一致' : '只在屏保期间使用，不改变桌面亮度';
  saverLevel(s.brightness);
  const label = {classic:'大时钟',flip:'翻页时钟',black:'纯黑',muse:'Muse 桌面',market:'行情看板',photo:'电子相框'}[effStyle];
  $('svNote').textContent = s.enabled ? idlePeriod(s) + ' · 空闲 '+s.minutes+' 分钟后显示'+label : '已关闭，保留样式和时间';
}
let svSaveQueue = null, svSaveProm = null;
function sendScreensaver(changes) {
  Object.assign(svEdit, changes);
  svSaveQueue = Object.assign(svSaveQueue || {}, changes);
  renderScreensaver();
  renderScreenOff();
  if (svSaveProm) return svSaveProm;
  svSaveProm = (async () => {
    try {
      while (svSaveQueue) {
        const batch = svSaveQueue;
        svSaveQueue = null;
        try {
          const r = await (await fetch('/api/screensaver', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(batch),
          })).json();
          if (r.ok === false) toast(r.error || '没保存上', 'error');
          else if (r.screensaver) {
            ui.status.screensaver = r.screensaver;
            if (r.pending) toast('已保存，正在重试同步到屏幕');
          }
        } catch (e) {
          toast('没保存上：客户端没有响应', 'error');
        }
        for (const k in batch) if (svEdit[k] === batch[k]) delete svEdit[k];
        renderScreensaver();
        renderScreenOff();
      }
    } finally {
      svSaveProm = null;
    }
  })();
  return svSaveProm;
}
$('svSwitch').addEventListener('click', () => sendScreensaver({ enabled: !svSetting().enabled }));
bindIdleWindow('sv', svSetting, sendScreensaver);
for (const b of $('svLightMode').children) b.addEventListener('click', () => sendScreensaver({brightness_mode:b.dataset.mode}));
bindSmartSlider($('svLevel'), saverLevel, brightness => sendScreensaver({brightness}));
$('svLevel').addEventListener('change', e => sendScreensaver({brightness:Number(e.target.value)}));
$('svStyleSeg').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-sv-style]');
  if (!b || b.hidden || !svSetting().enabled) return;
  sendScreensaver({ style: b.dataset.svStyle });
});
for (const b of $('svMinutes').children) b.addEventListener('click', () => {
  if (!svSetting().enabled) return;
  sendScreensaver({ minutes: Number(b.dataset.m) });
});
$('svPreviewBtn').addEventListener('click', async () => {
  if (!svSetting().enabled) return;
  blurSheetInput();
  if (svSaveProm) { try { await svSaveProm; } catch (e) {} }
  if (!svSetting().enabled) return;
  const style = svStyleNow(svSetting());
  const request = ++svPreviewRequest;
  const revision = screenRevision;
  const phase = ui.status.screen_phase;
  try {
    const response = await fetch('/api/screensaver/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ style }),
    });
    const r = await response.json();
    if (request !== svPreviewRequest) return;
    if (!response.ok || !r?.ok) { toast(r?.error || '暂时无法预览', 'error'); return; }
    if (revision === screenRevision && phase === ui.status.screen_phase) {
      handlers.screen({ phase: 'saver', style: r.style || style, night: !!r.night, preview: true, reason: 'preview' });
    }
  } catch (e) {
    if (request === svPreviewRequest && revision === screenRevision) toast('预览失败：客户端没有响应', 'error');
  }
});

/* ---- settings: auto screen-off (the client hints the system's screen blanker) ---- */
const offEdit = {};   // a change on its way
function offSetting() {
  return Object.assign({ enabled: true, minutes: 5, scheduled:false, start:'23:00', end:'06:30', wake_at_end:true }, ui.status.screen_off || {}, offEdit);
}
let _lastOffSig = '';
function idleTimingNote(sv, off) {
  if (!off.enabled) return sv.enabled ?
    (sv.style === 'black' ? '纯黑屏保仍有背光。若要关闭背光，请开启自动息屏。' :
      '只显示屏保，不会自动息屏。') : '两项都已关闭，空闲时保留当前画面。';
  if ([sv, off].some(s => s.enabled && s.scheduled && (!s.start || !s.end || s.start === s.end)))
    return '请检查时段，开始和结束时间不能相同。';
  if (!sv.enabled) {
    if (!off.scheduled) return '空闲后直接息屏，轻触屏幕即可唤醒。';
    return '到 ' + off.start + ' 时，若已空闲满 ' + off.minutes + ' 分钟，会立即息屏。' +
      (off.wake_at_end ? '手动关屏不会定时亮起。' : '时段结束后保持息屏。');
  }
  // Local times are zero-padded HH:MM. Touching endpoints do not overlap.
  const covers = (s, t) => s.start < s.end ? s.start <= t && t < s.end : s.start <= t || t < s.end;
  if (sv.scheduled && off.scheduled && !covers(sv, off.start) && !covers(off, sv.start))
    return '两个时段不重叠。空闲时间从最后一次操作算起，切换时段不重新计时。';
  const when = sv.scheduled || off.scheduled ? '两个时段重叠时，' : '';
  if (off.minutes <= sv.minutes) return when + '空闲满 ' + off.minutes + ' 分钟直接息屏，跳过屏保。';
  return when + '从最后一次操作算起，满 ' + sv.minutes + ' 分钟显示屏保，满 ' + off.minutes + ' 分钟息屏。';
}
function renderScreenOff() {
  const s = offSetting();
  const sv = svSetting();
  const sig = JSON.stringify([s,sv]);
  if (sig === _lastOffSig) return;
  _lastOffSig = sig;
  $('offSwitch').setAttribute('aria-checked', String(s.enabled));
  $('offMinutesRow').classList.toggle('off', !s.enabled);
  for (const b of $('offMinutes').children) {
    b.classList.toggle('on', Number(b.dataset.m) === s.minutes);
    b.disabled = !s.enabled;
  }
  renderIdleWindow('off',s);
  $('offWakeRow').hidden = !s.enabled || !s.scheduled;
  $('offWake').setAttribute('aria-checked', String(s.wake_at_end));
  $('offNote').textContent = s.enabled ? idlePeriod(s)+' · 空闲 '+s.minutes+' 分钟后息屏' : '已关闭，空闲时保持亮屏';
  $('idleSummary').textContent = idleTimingNote(sv, s) + '音乐继续播放。';
}
let offSaveQueue = null, offSaveProm = null;
function sendScreenOff(changes) {
  Object.assign(offEdit, changes);
  offSaveQueue = Object.assign(offSaveQueue || {}, changes);
  renderScreenOff();
  if (offSaveProm) return offSaveProm;
  offSaveProm = (async () => {
    try {
      while (offSaveQueue) {
        const batch = offSaveQueue;
        offSaveQueue = null;
        try {
          const r = await (await fetch('/api/screen-off', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                            body: JSON.stringify(batch) })).json();
          if (r.ok === false) toast(r.error || '没保存上', 'error');
          else if (r.screen_off) {
            ui.status.screen_off = r.screen_off;
            if (r.pending) toast('已保存，正在重试同步到屏幕');
          }
        } catch (e) {
          toast('没保存上：客户端没有响应', 'error');
        }
        for (const k in batch) if (offEdit[k] === batch[k]) delete offEdit[k];
        renderScreenOff();
      }
    } finally {
      offSaveProm = null;
    }
  })();
  return offSaveProm;
}
bindIdleWindow('off', offSetting, sendScreenOff);
$('offWake').addEventListener('click', () => sendScreenOff({wake_at_end: !offSetting().wake_at_end}));
$('offSwitch').addEventListener('click', () => sendScreenOff({ enabled: !offSetting().enabled }));
for (const b of $('offMinutes').children) b.addEventListener('click', () => sendScreenOff({ minutes: Number(b.dataset.m) }));

/* ---- settings: volumes (the device's, which the keys and voice change too, and the alarms' own) ---- */
function slider(id, numId, get, send, onVal) {
  const el = $(id);
  let edit = null, timer = 0, sent = 0, busy = false, queued = null, lastSig = '';
  function render() {
    const v = edit === null ? get() : edit;
    const sig = `${v == null ? '' : v}|${edit === null ? 0 : 1}`;
    if (sig === lastSig) return;
    lastSig = sig;
    if (edit === null && v != null) el.value = v;
    setBarPos(el, v);
    $(numId).textContent = v == null ? '' : v + '%';
    if (onVal) onVal(v);
  }
  function pump(v) {
    queued = v;
    const fire = async () => {
      if (busy || queued === null) return;
      const cur = queued;
      queued = null;
      busy = true;
      sent = Date.now();
      try { await send(cur); } finally {
        busy = false;
        if (queued !== null) pump(queued);
      }
    };
    clearTimeout(timer);
    const wait = Math.max(0, 50 - (Date.now() - sent));
    if (wait === 0 && !busy) fire();
    else timer = setTimeout(fire, wait || 50);
  }
  const commit = v => {
    clearTimeout(timer);
    queued = null;
    edit = v;
    el.value = v;
    render();
    return Promise.resolve(send(v)).then(r => { if (edit === v) edit = null; render(); return r; });
  };
  bindSmartSlider(el, v => {
    edit = v;
    el.value = v;
    render();
    pump(v);
  }, commit);
  render.set = commit;   // 旁边的快捷档位也走这里：没保存上，滑条会自己回到原来的位置
  return render;
}
function syncVolPresets(v) {
  const wrap = $('volPresets');
  if (!wrap) return;
  for (const b of wrap.querySelectorAll('button[data-vol]')) {
    b.classList.toggle('on', v != null && Math.abs(v - Number(b.dataset.vol)) <= 2);
  }
}
const renderVol = slider('volRange', 'volNum', () => ui.status.volume,
  v => postJson('/api/volume', { volume: v }), syncVolPresets);
$('volPresets').addEventListener('click', async e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-vol]');
  if (!b) return;
  const r = await renderVol.set(Number(b.dataset.vol));
  if (r && r.ok !== false) {
    try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'ok' })); } catch (err) {}
  }
});
/* ---- countdowns, alarms and reminders (alarms.py keeps and rings them; 主页「闹钟留言」 manages them) ---- */
$('openChatSecBtn').addEventListener('click', () => showSection('chat'));
$('openNetSecBtn').addEventListener('click', showAdminAddr);
$('openBackupHintBtn').addEventListener('click', showAdminAddr);
/* ---- settings: the version (self-maintained: no online update) ---- */
let _lastUpdTxt = null;
function renderUpdate() {
  const verSrc = window.__tsOtaVersion || ui.version || '1.0.0';
  const raw = String(verSrc).replace(/-self(?:\+[0-9a-f]+)?$/i, '').replace(/^v/i, '');
  const txt = `版本 ${raw || '1.0.0'}`;
  if (txt === _lastUpdTxt) return;
  _lastUpdTxt = txt;
  $('updSub').textContent = txt;
}

/* ---- settings: chat history (kept on the hub; clearing also clears the hub's copy) ---- */
let clearArmed = 0, memArmed = 0;   // first tap arms a button, a second one within 5 s clears
function renderClear() {
  $('clearBtn').textContent = Date.now() - clearArmed < 5000 ? '确认清除' : '清除';
  $('clearBtn').classList.toggle('armed', Date.now() - clearArmed < 5000);
  $('clearMemBtn').textContent = Date.now() - memArmed < 5000 ? '确认清除' : '清除记忆';
  $('clearMemBtn').classList.toggle('armed', Date.now() - memArmed < 5000);
}
function agentNote(r) {
  // Claude Code keeps its own context: clearing here doesn't touch it
  return (r.agents || []).length ? `${r.agents.join('和')}自己那边的对话没有动` : '';
}
$('clearBtn').addEventListener('click', async () => {
  if (Date.now() - clearArmed > 5000) {
    clearArmed = Date.now();
    renderClear();
    setTimeout(renderClear, 5100);
    return toast('清除后所有模型的聊天记录都会删掉，再点一下「确认清除」');
  }
  clearArmed = 0;
  renderClear();
  const r = await (await post('/api/history/clear', {}))?.json?.();
  if (!r || !r.ok) return toast((r && r.error) || '没能清除', 'error');
  const note = agentNote(r);
  toast('聊天记录已清除' + (note ? '。' + note : ''));
});
$('clearMemBtn').addEventListener('click', async () => {
  if (Date.now() - memArmed > 5000) {
    memArmed = Date.now();
    renderClear();
    setTimeout(renderClear, 5100);
    return toast('模型会忘掉以前聊过的，聊天记录留着；再点一下「确认清除」');
  }
  memArmed = 0;
  renderClear();
  const r = await (await post('/api/history/clear', { memory_only: true }))?.json?.();
  toast(r && r.ok ? '记忆已清除，聊天记录还在' : (r && r.error) || '没能清除', r && r.ok ? '' : 'error');
});
renderClear();

// The device's address, read each time the sheet opens (it can change with the WiFi)
async function renderIp() {
  let ip = null;
  try { ip = (await (await fetch('/api/network')).json()).ip; } catch (e) { /* shown as not connected */ }
  const url = ip ? `http://${ip}:18091/admin/` : '';
  $('admUrl').textContent = url;
  $('admAddr').hidden = !url;
  if (ip && (!wifiDetail || !wifiDetail.ip) && $('netMetaIp') && !$('netCurMeta')?.hidden) {
    $('netMetaIp').textContent = ip;
  }
  try { window.dispatchEvent(new CustomEvent('ts-admin-url', { detail: url })); } catch (e) { /* no settings.js */ }
}
// 「看地址」：到「网络」页最下面的「网页后台」。上面的 Wi-Fi 列表还在一条条出来，跟着它往下走一小会儿，手一碰就停
async function showAdminAddr() {
  showSection('net');
  const panel = $('settingsPanel'), until = Date.now() + 6000;
  let touched = false;
  const stop = () => { touched = true; };
  panel.addEventListener('pointerdown', stop, { capture: true, once: true });
  await renderIp();
  if ($('admAddr').hidden) toast('现在没有联网，先在下面连上 Wi-Fi，就有地址了');
  else while (!touched && setSection === 'net' && $('settings').classList.contains('on') && Date.now() < until) {
    panel.scrollTop = panel.scrollHeight;
    await new Promise(r => setTimeout(r, 150));
  }
  panel.removeEventListener('pointerdown', stop, { capture: true });
}
// section: 'display', 'alarm', ... opens there; true: from the top (the home dock, a page's header button)
function showSection(name) {
  if (name === 'home') name = 'weather';
  const nav = $('setNav').querySelector(`button[data-sec="${name}"]`);
  if (!nav) return;
  if (nav.hidden) {
    const fb = $('setNav').querySelector('button[data-sec="plugins"]') || $('setNav').querySelector('button[data-sec]:not([hidden])');
    if (!fb || fb === nav) return;
    name = fb.dataset.sec;
  }
  const activeNav = $('setNav').querySelector(`button[data-sec="${name}"]`);
  if (!activeNav) return;
  if (name !== 'chat') cancelMicHold();
  setSection = name;
  closeIdleEditor('sv');
  closeIdleEditor('off');
  stopSheetScroll(true);
  blurSheetInput();
  for (const b of $('setNav').children) b.classList.toggle('on', b === activeNav);
  if (activeNav.scrollIntoView) activeNav.scrollIntoView({ block: 'nearest' });
  for (const el of document.querySelectorAll('#settingsPanel > .sec')) el.classList.toggle('on', el.dataset.sec === name);
  $('settingsPanel').scrollTop = 0;
  if (name === 'display') pollDisplayState();
  else { clearTimeout(dispPollTimer); dispPollTimer = 0; }
  if (name === 'sound') pollAirplay();
  if (name === 'net') {
    renderIp();
    renderWifiCard();
    loadWifiDetail();
    if (!wifi.nets.length) wifiPrimeCached().then(() => wifiScan());
    else if (Date.now() - wifiLastScanAt > 45000) wifiScan();
    else renderNets();
  }
  if (name === 'chat') { refreshDays(); scrollDown(true); }
  try { window.dispatchEvent(new CustomEvent('ts-settings-section', { detail: name })); } catch (e) { /* no settings.js */ }
}
function renderStatusControls() {
  renderBright();
  renderScreensaver();
  renderScreenOff();
  renderVol();
  renderUpdate();
}
function openSettingsSheet(section) {
  let part = '';                       // 'music:smb'：开到「音乐」，并展开 SMB 那一项（音乐页的「设置」按钮）
  if (typeof section === 'string' && section.includes(':')) [section, part] = section.split(':');
  clearWifiPaneTimer();
  if ($('wifi')?.classList.contains('on')) {
    if (wifi.busy) { ++wifiOpSeq; wifi.busy = false; wifi.connectId = null; }
    ++wifiDns.seq; wifiDns.busy = false;
    ++wifiProxy.seq; wifiProxy.busy = false;
    wifiProxy.password = '';
    if ($('wProxyPass')) $('wProxyPass').value = '';
    wifiProxy.showPw = false;
  }
  $('wifi')?.classList.remove('on');
  $('sheet')?.classList.remove('on');
  const opened = !$('settings').classList.contains('on');
  $('settings').classList.add('on');
  syncSheetOpenClass();
  if (typeof section === 'string') showSection(section);
  else if (section === true || opened) showSection(section === true ? 'display' : setSection);
  renderStatusControls();
  renderBluetooth();
  renderAirplay();
  if (part) try { window.dispatchEvent(new CustomEvent('ts-settings-part', { detail: { section, part } })); } catch (e) { /* no settings.js */ }
}
$('setNav').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('button[data-sec]');
  if (b) showSection(b.dataset.sec);
});
/* ---- settings: WiFi (the kiosk shell scans and joins: thinksmart-kiosk.py, the same code as its welcome page) ---- */
const shell = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.thinksmart;
const shellWifi = () => !!(shell && window.thinksmartShell && window.thinksmartShell.wifi);
const shellCalls = {};
const SHELL_TIMEOUT = 90000;
async function wifiHttpCall(msg) {
  const ctl = new AbortController();
  const ms = (msg.cmd === 'set_dns' || msg.cmd === 'set_proxy') ? 80000 : msg.cmd === 'connect' ? 65000 : (msg.cmd === 'test_proxy' || msg.cmd === 'test_dns') ? 25000 : 30000;
  const t = setTimeout(() => ctl.abort(), ms);
  try {
    const isGet = msg.cmd === 'wifi_status' || msg.cmd === 'scan' || msg.cmd === 'wifi_detail';
    const getUrl = msg.cmd === 'wifi_detail'
      ? (`/api/wifi?cmd=detail${msg.ssid ? `&ssid=${encodeURIComponent(msg.ssid)}` : ''}`)
      : msg.cmd === 'scan' && msg.rescan === false
        ? '/api/wifi?cmd=scan&rescan=0'
        : `/api/wifi?cmd=${encodeURIComponent(msg.cmd)}`;
    const r = await fetch(isGet ? getUrl : '/api/wifi', isGet ? {
      cache: 'no-store',
      signal: ctl.signal,
    } : {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(msg),
      signal: ctl.signal,
    });
    const j = await r.json().catch(() => null);
    window.thinksmartReply(Object.assign({ id: msg.id }, j || { ok: false, reason: 'noreply' }));
  } catch (e) {
    window.thinksmartReply({ id: msg.id, ok: false, reason: 'noreply' });
  } finally {
    clearTimeout(t);
  }
}
function shellCall(cmd, args) {
  return new Promise(resolve => {
    const id = ++shellSeq;
    const timer = setTimeout(() => window.thinksmartReply({ id, ok: false, reason: 'noreply' }), SHELL_TIMEOUT);
    shellCalls[id] = { resolve, timer };
    const msg = Object.assign({ id, cmd }, args || {});
    if (shellWifi()) shell.postMessage(JSON.stringify(msg));
    else wifiHttpCall(msg);
  });
}
window.thinksmartReply = function (r) {
  const entry = shellCalls[r.id];
  delete shellCalls[r.id];
  if (entry) {
    clearTimeout(entry.timer);
    entry.resolve(r);
  }
};

const WIFI_REASONS = {
  password: '密码不对，请再试一次',
  notfound: '找不到这个网络，可能离得太远或名称有误',
  timeout: '连接超时，请靠近路由器后再试',
  noreply: '设备没有回应，请过一会儿再看看网络状态',
  invalid: '网络名称或密码格式不正确',
};
const WIFI_STAGES = { scan: '正在搜索网络…', join: '正在连接路由器…', auth: '正在验证密码…', ip: '密码正确，正在获取网络地址…' };
const wifi = { nets: [], target: null, ssid: '', pw: '', showPw: false, busy: false, connectId: null };
let wifiCurStatus = null, wifiDetail = null, wifiDetailReq = 0;
let wifiPaneTimer = 0;
let wifiScanBusy = false, wifiLastScanAt = 0, wifiOpSeq = 0;
const clearWifiPaneTimer = () => { if (wifiPaneTimer) { clearTimeout(wifiPaneTimer); wifiPaneTimer = 0; } };
const signalText = s => s > 75 ? '信号很好' : s > 50 ? '信号良好' : s > 25 ? '信号一般' : '信号较弱';
const DEFAULT_BYPASS_TOKENS = new Set(['127.0.0.1', 'localhost', '::1', '.local', '192.168.0.0/16', '10.0.0.0/8', '172.16.0.0/12']);

function extraBypassStr(noProxy) {
  return String(noProxy || '').split(',').map(s => s.trim()).filter(s => s && !DEFAULT_BYPASS_TOKENS.has(s)).join(', ');
}
function dnsSummaryText(d) {
  if (!d || !d.dns) return '—';
  const eff = (Array.isArray(d.dns.effective) && d.dns.effective.length ? d.dns.effective : d.dns.servers) || [];
  const tag = d.dns.mode === 'manual' ? '手动' : '自动';
  return eff.length ? `${tag} · ${eff[0]}${eff.length > 1 ? ` 等${eff.length}个` : ''}` : tag;
}
function proxySummaryText(d) {
  if (!d || !d.connected || !d.proxy) return '未开启';
  if (d.proxy.mode === 'manual') {
    const address = String(d.proxy.host || '');
    const host = address.includes(':') ? `[${address}]` : address;
    return `${d.proxy.scheme === 'socks5' ? 'SOCKS5' : 'HTTP'} ${host}:${d.proxy.port}`;
  }
  if (d.proxy.mode === 'pac') {
    try {
      const h = d.proxy.pac_url ? new URL(d.proxy.pac_url).hostname : '';
      return h ? `PAC · ${h}` : 'PAC 自动';
    } catch (e) {
      return 'PAC 自动';
    }
  }
  return '未开启';
}
function renderWifiDetail() {
  const st = wifiCurStatus;
  const d = (st && st.ok && !st.ssid) ? null
    : (wifiDetail && st && st.ssid && wifiDetail.ssid !== st.ssid) ? null
    : wifiDetail;
  const connected = !!(d ? d.connected : (st && st.ok && st.ssid));
  const ssid = (d && d.ssid) || (st && st.ssid) || '';
  $('netCurIcon').classList.toggle('on', connected);
  $('netCurSsid').textContent = connected ? ssid : (st && st.ok ? '未连接 Wi-Fi' : '正在读取 Wi-Fi…');
  $('netCurBadge').textContent = connected ? '已连接' : (st && st.ok ? '未连接' : '检测中');
  $('netCurBadge').classList.toggle('on', connected);
  $('netCurMeta').hidden = !connected;
  $('netCurActions').hidden = !connected;
  if (connected && d && d.connected) {
    const ipTxt = d.ip ? (d.prefix ? `${d.ip}/${d.prefix}` : d.ip) : '正在分配…';
    $('netMetaIp').textContent = ipTxt;
    $('netMetaGw').textContent = d.gateway || '—';
    $('netMetaDns').textContent = dnsSummaryText(d);
    $('netMetaProxy').textContent = proxySummaryText(d);
    if ($('wInfoBox') && !$('wInfoBox').hidden) {
      $('wInfoIp').textContent = ipTxt;
      $('wInfoGw').textContent = d.gateway || '—';
      $('wInfoDns').textContent = dnsSummaryText(d);
      $('wInfoProxy').textContent = proxySummaryText(d);
    }
  } else if (connected) {
    $('netMetaIp').textContent = '读取中…';
    $('netMetaGw').textContent = '读取中…';
    $('netMetaDns').textContent = '读取中…';
    $('netMetaProxy').textContent = '读取中…';
  }
}
async function loadWifiDetail(ssid = '') {
  const reqId = ++wifiDetailReq;
  const r = await shellCall('wifi_detail', ssid ? { ssid } : {});
  if (reqId !== wifiDetailReq) return r;
  if (r && r.ok) {
    wifiDetail = r;
    renderWifiDetail();
  }
  return r;
}

async function renderWifiCard() {
  const r = await shellCall('wifi_status');
  wifiCurStatus = r;
  $('wifiSub').textContent = !r.ok ? '正在准备无线网卡状态…'
    : r.ssid ? `无线信号 ${signalText(r.signal)} · 点击下方按钮修改 DNS 或代理`
    : '未连接 Wi-Fi · 请在下方点选网络填密码连接';
  if (r.ok && !r.ssid) {
    ++wifiDetailReq;
    wifiDetail = null;
  }
  renderWifiDetail();
  if (r.ok && r.ssid) loadWifiDetail(r.ssid);
}
function openWifiJoinDirect(net, hidden) {
  $('wifi').classList.add('on');
  syncSheetOpenClass();
  wifiJoin(net, hidden);
}
function closeWifi() {
  if (wifi.busy || wifiDns.busy || wifiProxy.busy) return;   // active operation in progress
  clearWifiPaneTimer();
  if (document.activeElement) document.activeElement.blur();
  wifiProxy.password = $('wProxyPass').value = '';
  wifiProxy.showPw = false;
  $('wifi').classList.remove('on');
  syncSheetOpenClass();
  renderWifiCard();
  renderIp();
  renderNets();
  if (!wifi.nets.length || Date.now() - wifiLastScanAt > 25000) wifiScan();
}
function wifiPane(id) {
  for (const p of document.querySelectorAll('.w-pane')) p.classList.toggle('on', p.id === id);
}
function wifiList() {
  clearWifiPaneTimer();
  if (document.activeElement) document.activeElement.blur();
  wifiPane('wList');
  renderNets();
}
async function wifiPrimeCached() {
  if (wifi.nets.length) return;
  try {
    const r = await fetch('/api/wifi?cmd=scan&rescan=0', { cache: 'no-store' });
    const j = await r.json().catch(() => null);
    if (j && j.ok && Array.isArray(j.networks) && j.networks.length && !wifi.nets.length) wifi.nets = j.networks;
  } catch (e) {}
}
async function wifiScan() {
  if (wifiScanBusy) return;
  wifiScanBusy = true;
  $('wScan').classList.add('spin');
  $('netWifiScanBtn').disabled = true;
  $('netWifiScanBtn').textContent = '搜索中…';
  renderNets();
  try {
    const r = await shellCall('scan');
    wifiScanBusy = false;
    if (r.ok) wifiLastScanAt = Date.now();
    wifi.nets = r.ok && Array.isArray(r.networks) ? r.networks : [];
    renderNets(r.ok ? '' : '搜索失败，点刷新再试');
    renderWifiCard();
  } finally {
    wifiScanBusy = false;
    $('wScan').classList.remove('spin');
    $('netWifiScanBtn').disabled = false;
    $('netWifiScanBtn').textContent = '刷新';
  }
}
function bars(signal) {
  const lit = signal > 75 ? 4 : signal > 50 ? 3 : signal > 25 ? 2 : 1;
  return '<span class="bars">' + [1, 2, 3, 4].map(i => `<i class="${i <= lit ? 'lit' : ''}"></i>`).join('') + '</span>';
}
const LOCK = '<svg class="w-lock" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>';
function renderNets(error) {
  // 搜完之前手上只有正连着的那一个，别当成搜到的总数
  $('netWifiCount').textContent = error ? '搜索失败' : wifiScanBusy ? '正在搜索附近的网络…'
    : !wifi.nets.length ? '暂未发现可用网络' : `附近共 ${wifi.nets.length} 个可用网络`;
  const html = (error || !wifi.nets.length)
    ? `<div class="w-empty">${esc(error || (wifiScanBusy ? '正在搜索附近的 Wi-Fi…' : '附近没有搜到 Wi-Fi，可点「手动添加」输入名称和密码'))}</div>`
    : wifi.nets.map((n, i) =>
        `<button type="button" class="w-net${n.active ? ' cur' : ''}" data-i="${i}">${bars(n.signal)}<span class="name">${esc(n.ssid)}</span>` +
        (n.band ? `<span class="band">${esc(n.band)}</span>` : '') +
        (n.active ? '<span class="meta">已连接</span>' : n.saved ? '<span class="meta saved">已保存</span>' : '<span class="meta saved">选我连接</span>') +
        (n.secure ? LOCK : '') + '</button>').join('');
  $('wNets').innerHTML = html;
  $('netWifiList').innerHTML = html;
}
$('wNets').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('.w-net');
  if (b && wifi.nets[Number(b.dataset.i)]) wifiJoin(wifi.nets[Number(b.dataset.i)], false);
});
$('netWifiList').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('.w-net');
  if (b && wifi.nets[Number(b.dataset.i)]) openWifiJoinDirect(wifi.nets[Number(b.dataset.i)], false);
});
$('netWifiScanBtn').addEventListener('click', wifiScan);
$('netWifiHiddenBtn').addEventListener('click', () => openWifiJoinDirect(null, true));

// mode: 'type' (enter a password), 'saved' (a saved network: connect or forget), 'info' (the one
// connected: forget). Saved networks wait for a tap on 连接 so 忘记 stays reachable.
let wifiForgetArmedUntil = 0;
function wifiJoin(net, hidden) {
  clearWifiPaneTimer();
  ++wifiOpSeq;
  wifiForgetArmedUntil = 0;
  wifi.busy = false;
  wifi.connectId = null;
  wifi.target = { ssid: net ? net.ssid : '', secure: net ? net.secure : true, hidden, saved: !!(net && net.saved),
                  mode: net && net.active ? 'info' : net && net.saved ? 'saved' : 'type' };
  wifi.ssid = wifi.target.ssid;
  wifi.pw = '';
  wifi.showPw = false;
  const t = wifi.target, q = net ? signalText(net.signal) : '';
  $('wJoinTitle').textContent = hidden ? '添加隐藏网络' : t.ssid;
  $('wJoinHint').textContent = hidden ? '输入网络名称和密码（没有密码就留空），然后点键盘上的「连接」'
    : t.mode === 'info' ? '已连接 · ' + q
    : t.mode === 'saved' ? '已保存的网络 · ' + q + '，点「连接」用保存的密码连接'
    : t.secure ? '加密网络 · ' + q + '，输入密码后点键盘上的「连接」' : '开放网络 · ' + q;
  wifiMsg('');
  wifiPane('wJoin');
  renderJoin();
  if (t.mode === 'type' && !t.secure && !hidden) wifiConnect();   // open network: nothing to type
  else wifiFocus();
}
const typing = () => wifi.target.mode === 'type';
// the system keyboard (injected by the kiosk shell) comes up with the focused field
function wifiFocus() {
  if (!typing() || wifi.busy) return;
  const t = wifi.target;
  const el = t.hidden && !wifi.ssid ? $('wSsid') : t.secure ? $('wPw') : $('wSsid');
  setTimeout(() => el.focus(), 50);
}
function canConnect() {
  const t = wifi.target;
  // a hidden network may be open: an empty password is allowed there, 1-7 bytes never are; WPA is 8-63 UTF-8 bytes or 64 hex chars, SSID max 32 UTF-8 bytes
  const ssidBytes = UTF8_ENC.encode(wifi.ssid || '').length;
  const pwRaw = wifi.pw || '';
  const pwBytes = UTF8_ENC.encode(pwRaw).length;
  const pwValid = (pwBytes >= 8 && pwBytes <= 63) || /^[0-9a-fA-F]{64}$/.test(pwRaw);
  const pwOk = t.hidden ? (pwRaw.length === 0 || pwValid) : (!t.secure || pwValid);
  return !wifi.busy && (!t.hidden || (ssidBytes > 0 && ssidBytes <= 32)) && pwOk;
}
function renderJoin() {
  const t = wifi.target;
  if ($('wSsid').value !== wifi.ssid) $('wSsid').value = wifi.ssid;
  if ($('wPw').value !== wifi.pw) $('wPw').value = wifi.pw;
  $('wPw').type = wifi.showPw ? 'text' : 'password';
  $('wPw').placeholder = t.hidden ? '没有密码就留空' : '至少 8 位';
  $('wSsid').disabled = $('wPw').disabled = wifi.busy;
  $('wEye').textContent = wifi.showPw ? '隐藏' : '显示';
  $('wFieldSsid').style.display = typing() && t.hidden ? '' : 'none';
  $('wFieldPw').style.display = typing() && t.secure ? '' : 'none';
  $('wInfoBox').hidden = t.mode !== 'info';
  if (t.mode === 'info') {
    const d = wifiDetail && wifiDetail.connected && wifiDetail.ssid === t.ssid ? wifiDetail : null;
    $('wInfoIp').textContent = d ? (d.ip ? (d.prefix ? `${d.ip}/${d.prefix}` : d.ip) : '正在分配…') : '读取中…';
    $('wInfoGw').textContent = d ? (d.gateway || '—') : '读取中…';
    $('wInfoDns').textContent = d ? dnsSummaryText(d) : '读取中…';
    $('wInfoProxy').textContent = d ? proxySummaryText(d) : '读取中…';
    if (!d) loadWifiDetail(t.ssid);
  }
  $('wForget').hidden = !(t.saved || t.mode === 'info');
  const forgetArmed = Date.now() < wifiForgetArmedUntil;
  $('wForget').textContent = forgetArmed ? '确认忘记' : '忘记这个网络';
  $('wForget').classList.toggle('armed', forgetArmed);
  $('wJoinBtn').hidden = t.mode === 'info' || t.mode === 'done' || (t.mode === 'type' && !t.secure && !t.hidden);
  $('wJoinBtn').disabled = wifi.busy || (t.mode === 'type' && !canConnect());
  $('wForget').disabled = wifi.busy;
}
function wifiMsg(text, kind) {
  $('wMsg').className = 'w-msg' + (kind ? ' ' + kind : '');
  $('wMsg').innerHTML = (kind === 'wait' ? '<span class="w-spin"></span>' : '') + esc(text);
}
async function wifiConnect() {
  clearWifiPaneTimer();
  const t = wifi.target;
  if (!t || (t.mode !== 'saved' && !canConnect())) return;
  const opId = ++wifiOpSeq;
  const targetSsid = wifi.ssid;
  wifi.busy = true;
  renderJoin();
  const usingSaved = t.mode === 'saved';
  wifiMsg(usingSaved ? `正在用已保存的密码连接 ${targetSsid}…` : `正在连接 ${targetSsid}…`, 'wait');
  wifi.connectId = shellSeq + 1;   // the id shellCall() is about to use: progress reports carry it
  const r = await shellCall('connect', { ssid: targetSsid, password: usingSaved || !t.secure ? '' : wifi.pw, hidden: !!t.hidden });
  if (opId !== wifiOpSeq || wifi.target !== t) return;
  wifi.connectId = null;
  wifi.busy = false;
  if (r.ok) {
    t.ssid = targetSsid;
    t.hidden = false;
    t.secure = !!(wifi.pw || (usingSaved && t.secure));
    t.mode = 'info';
    t.saved = true;
    if (wifiDetail && wifiDetail.ssid !== targetSsid) {
      ++wifiDetailReq;
      wifiDetail = null;
    }
    $('wJoinTitle').textContent = targetSsid;
    wifiMsg(`已连接 ${targetSsid}`, 'ok');
    renderJoin();
    let found = false;
    wifi.nets = wifi.nets.map(n => {
      if (n.ssid === targetSsid) found = true;
      return Object.assign({}, n, { active: n.ssid === targetSsid, saved: n.ssid === targetSsid ? true : n.saved });
    });
    if (!found) wifi.nets.unshift({ ssid: targetSsid, signal: 80, secure: t.secure, active: true, saved: true });
    renderNets();   // 列表按序号点选，也写着哪个「已连接」：数据变了就要马上重画
    renderWifiCard();
    renderIp();
    clearWifiPaneTimer();
    const curTarget = wifi.target;
    wifiPaneTimer = setTimeout(() => {
      wifiPaneTimer = 0;
      if (!wifi.busy && wifi.target === curTarget && $('wifi').classList.contains('on') && $('wJoin').classList.contains('on')) {
        closeWifi();
      }
    }, 1500);
    return;
  }
  // whatever went wrong, let the user type a password next (`back`: the client is rejoining the previous network by itself)
  if (t.secure) t.mode = 'type';
  if (r.reason === 'password') wifi.pw = '';
  wifiMsg((usingSaved && r.reason === 'password' ? '保存的密码已失效，请重新输入'
    : WIFI_REASONS[r.reason] || ('连接失败' + (r.detail ? '：' + r.detail : ''))) + (r.back ? '。正在连回原来的网络' : ''), 'bad');
  renderJoin();
  wifiFocus();
}
window.thinksmartProgress = function (p) {
  if (wifi.busy && p.id === wifi.connectId && WIFI_STAGES[p.stage]) wifiMsg(WIFI_STAGES[p.stage], 'wait');
};
async function wifiForget() {
  if (wifi.busy || !wifi.target) return;
  if (Date.now() >= wifiForgetArmedUntil) {
    wifiForgetArmedUntil = Date.now() + 4000;
    renderJoin();
    setTimeout(() => { if (Date.now() >= wifiForgetArmedUntil && wifi.target) renderJoin(); }, 4100);
    return;
  }
  wifiForgetArmedUntil = 0;
  clearWifiPaneTimer();
  const opId = ++wifiOpSeq;
  const curTarget = wifi.target;
  const ssid = curTarget.ssid || wifi.ssid;
  if (!ssid) { renderJoin(); return; }
  wifi.busy = true;
  wifiMsg(`正在忘记 ${ssid}…`, 'wait');
  renderJoin();
  const r = await shellCall('forget', { ssid });
  if (opId !== wifiOpSeq || wifi.target !== curTarget) return;
  wifi.busy = false;
  if (!r.ok) {
    wifiMsg(`没能忘记 ${ssid}，请再试一次`, 'bad');
    return renderJoin();
  }
  curTarget.saved = false;
  wifi.target.mode = 'done';
  if (wifiDetail && wifiDetail.ssid === ssid) {
    ++wifiDetailReq;
    wifiDetail = null;
  }
  wifiMsg(`已忘记 ${ssid}，下次连接需要重新输入密码`, 'ok');
  renderJoin();
  wifi.nets = wifi.nets.map(n => n.ssid === ssid ? Object.assign({}, n, { saved: false, active: false }) : n);
  renderNets();
  renderWifiCard();
  renderIp();
  clearWifiPaneTimer();
  wifiPaneTimer = setTimeout(() => {
    wifiPaneTimer = 0;
    if (!wifi.busy && wifi.target === curTarget && $('wifi').classList.contains('on') && $('wJoin').classList.contains('on')) {
      closeWifi();
    }
  }, 1400);
}
$('wClose').addEventListener('click', closeWifi);
$('wScan').addEventListener('click', wifiScan);
$('wHidden').addEventListener('click', () => wifiJoin(null, true));
$('wBack').addEventListener('click', () => { if (!wifi.busy) closeWifi(); });
$('wForget').addEventListener('click', wifiForget);
$('wJoinBtn').addEventListener('click', wifiConnect);
// On pointerdown, not click: cancelling a touch's pointerdown (to keep the field focused and the system
// keyboard up) makes WebKitGTK send no click at all, so a click handler never ran on the device's screen
// (a mouse in a desktop browser still clicks). The on-screen keyboard's keys work the same way.
$('wEye').addEventListener('pointerdown', e => { e.preventDefault(); wifi.showPw = !wifi.showPw; renderJoin(); });
$('wSsid').addEventListener('input', () => {
  let v = $('wSsid').value;
  while (UTF8_ENC.encode(v).length > 32) v = Array.from(v).slice(0, -1).join('');
  if ($('wSsid').value !== v) $('wSsid').value = v;
  wifi.ssid = v;
  if (wifi.target && wifi.target.mode === 'type') $('wJoinBtn').disabled = !canConnect();
});
$('wPw').addEventListener('input', () => {
  let v = $('wPw').value;
  let maxBytes = /^[0-9a-fA-F]+$/.test(v) ? 64 : 63;
  while (UTF8_ENC.encode(v).length > maxBytes) {
    v = Array.from(v).slice(0, -1).join('');
    maxBytes = /^[0-9a-fA-F]+$/.test(v) ? 64 : 63;
  }
  if ($('wPw').value !== v) $('wPw').value = v;
  wifi.pw = v;
  if (wifi.target && wifi.target.mode === 'type') $('wJoinBtn').disabled = !canConnect();
});
$('wSsid').addEventListener('keydown', e => {
  if (e.key !== 'Enter') return;
  e.preventDefault();   // keep the keyboard up: on to the password
  if (wifi.target.secure) $('wPw').focus();
});
$('wPw').addEventListener('keydown', e => {
  if (e.key !== 'Enter') return;
  if (!canConnect()) {
    e.preventDefault();
    if (wifi.pw && UTF8_ENC.encode(wifi.pw).length < 8) wifiMsg('密码至少需要 8 位', 'bad');
    return;
  }
  wifiConnect();
});

/* ---- settings: Connected Wi-Fi DNS & Proxy (#wDns / #wProxy) ---- */
const wifiDns = { from: 'net', ssid: '', uuid: '', mode: 'auto', d1: '', d2: '', d3: '', effective: [], busy: false, seq: 0 };
const wifiProxy = {
  from: 'net', ssid: '', uuid: '', mode: 'none', scheme: 'http', host: '', port: '7890',
  bypass: '', username: '', savedProxy: null, password: '', clearSavedPw: false, pacUrl: '',
  showPw: false, authOpen: false, busy: false, localClashUp: false, gateway: '', seq: 0,
};
const normNetPunct = s => String(s || '').replace(/。/g, '.').replace(/：/g, ':').replace(/，/g, ',').replace(/；/g, ';');
function normalizeDnsFields() {
  for (const k of ['d1', 'd2', 'd3']) wifiDns[k] = normNetPunct(wifiDns[k]).trim();
  if (/[\s,;]+/.test(wifiDns.d1)) {
    const parts = wifiDns.d1.split(/[\s,;]+/).filter(Boolean).slice(0, 3);
    if (parts.length > 1) {
      wifiDns.d1 = parts[0] || '';
      if (!wifiDns.d2) wifiDns.d2 = parts[1] || '';
      if (!wifiDns.d3 && parts[2]) wifiDns.d3 = parts[2] || '';
    }
  }
}
function applyProxyHostPaste(raw) {
  const txt = normNetPunct(raw).trim();
  if (!txt) { wifiProxy.host = ''; return; }
  if (/^(https?|socks5h?):\/\//i.test(txt)) {
    try {
      const u = new URL(txt);
      wifiProxy.scheme = u.protocol.toLowerCase().startsWith('socks5') ? 'socks5' : 'http';
      const h = u.hostname || '';
      wifiProxy.host = (h.startsWith('[') && h.endsWith(']')) ? h.slice(1, -1) : h;
      if (u.port) wifiProxy.port = u.port;
      if (u.username) {
        wifiProxy.username = decodeURIComponent(u.username);
        if (u.password) {
          wifiProxy.password = decodeURIComponent(u.password);
          wifiProxy.clearSavedPw = false;
        }
        wifiProxy.authOpen = true;
      }
      return;
    } catch (e) {}
  }
  const hp = /^([^:\s/]+):(\d{1,5})$/.exec(txt);
  if (hp) {
    wifiProxy.host = hp[1];
    wifiProxy.port = hp[2];
    return;
  }
  wifiProxy.host = txt;
}
const dnsMsg = (txt, kind) => {
  $('wDnsMsg').className = 'w-msg' + (kind ? ' ' + kind : '');
  $('wDnsMsg').innerHTML = (kind === 'wait' ? '<span class="w-spin"></span>' : '') + esc(txt);
};
const proxyMsg = (txt, kind) => {
  $('wProxyMsg').className = 'w-msg' + (kind ? ' ' + kind : '');
  $('wProxyMsg').innerHTML = (kind === 'wait' ? '<span class="w-spin"></span>' : '') + esc(txt);
};
function _fillDnsFromDetail(d) {
  if (!d || !d.connected) return;
  wifiDns.ssid = d.ssid || '';
  wifiDns.uuid = d.uuid || '';
  const dns = d.dns || {};
  wifiDns.mode = dns.mode === 'manual' ? 'manual' : 'auto';
  const list = Array.isArray(dns.servers) ? dns.servers : [];
  wifiDns.d1 = list[0] || '';
  wifiDns.d2 = list[1] || '';
  wifiDns.d3 = list[2] || '';
  wifiDns.effective = Array.isArray(dns.effective) ? dns.effective : [];
}
function renderWifiDns() {
  const locked = wifiDns.busy || !wifiDns.uuid;
  $('wDnsSub').textContent = wifiDns.ssid ? `当前网络：${wifiDns.ssid}` : '当前未连接 Wi-Fi';
  for (const b of $('wDnsModeSeg').querySelectorAll('button')) {
    b.classList.toggle('on', b.dataset.dnsMode === wifiDns.mode);
    b.disabled = locked;
  }
  const effTxt = wifiDns.effective.length ? wifiDns.effective.join(' · ') : '暂未报告';
  $('wDnsEffective').textContent = `当前生效 DNS：${effTxt}`;
  $('wDnsManualBox').hidden = wifiDns.mode !== 'manual';
  if ($('wDns1').value !== wifiDns.d1) $('wDns1').value = wifiDns.d1;
  if ($('wDns2').value !== wifiDns.d2) $('wDns2').value = wifiDns.d2;
  if ($('wDns3').value !== wifiDns.d3) $('wDns3').value = wifiDns.d3;
  $('wDns1').disabled = $('wDns2').disabled = $('wDns3').disabled = locked;
  for (const b of $('wDnsPresets').querySelectorAll('button')) {
    b.classList.toggle('on', b.dataset.dns1 === wifiDns.d1.trim() && b.dataset.dns2 === wifiDns.d2.trim() && !wifiDns.d3.trim());
    b.disabled = locked;
  }
  $('wDnsTestBtn').hidden = wifiDns.mode !== 'manual';
  $('wDnsTestBtn').disabled = locked;
  $('wDnsSaveBtn').disabled = locked;
}
async function openWifiDns(from) {
  if (wifiDns.busy) return;
  clearWifiPaneTimer();
  const seq = ++wifiDns.seq;
  const ssid = from === 'join' && wifi.target ? wifi.target.ssid : '';
  Object.assign(wifiDns, { from, ssid: ssid || wifiCurStatus?.ssid || '', uuid: '',
    mode: 'auto', d1: '', d2: '', d3: '', effective: [] });
  dnsMsg('正在读取 Wi-Fi 配置…', 'wait');
  $('wifi').classList.add('on');
  syncSheetOpenClass();
  wifiPane('wDns');
  renderWifiDns();
  const r = await loadWifiDetail(ssid);
  if (seq !== wifiDns.seq || !$('wifi').classList.contains('on') || !$('wDns').classList.contains('on')) return;
  if (r?.ok && r.connected && r.uuid) {
    _fillDnsFromDetail(r);
    dnsMsg('');
  } else {
    if (r?.ok && !r.connected) wifiDns.ssid = '';
    dnsMsg(r?.error || (r?.ok ? '当前未连接 Wi-Fi，请先连接网络' : '读取 Wi-Fi 失败，请返回后重试'), 'bad');
  }
  renderWifiDns();
}
async function testWifiDns() {
  if (wifiDns.busy || !wifiDns.uuid || wifiDns.mode !== 'manual') return;
  normalizeDnsFields();
  renderWifiDns();
  const servers = [wifiDns.d1, wifiDns.d2, wifiDns.d3].filter(Boolean);
  if (!servers.length) {
    dnsMsg('请先填写至少一个 DNS 地址', 'bad');
    $('wDns1').focus();
    return;
  }
  blurSheetInput();
  const seq = ++wifiDns.seq;
  wifiDns.busy = true;
  dnsMsg(`正在并发测试 ${servers.length} 个 DNS 响应速度…`, 'wait');
  renderWifiDns();
  try {
    const r = await shellCall('test_dns', { uuid: wifiDns.uuid, ssid: wifiDns.ssid, servers });
    if (seq !== wifiDns.seq) return;
    if (r?.ok) dnsMsg(`DNS 测试通过：${r.summary}`, 'ok');
    else {
      if (r?.reason === 'not_active') wifiDns.uuid = '';
      dnsMsg(r?.error || 'DNS 连通测试未通过', 'bad');
    }
  } finally {
    if (seq === wifiDns.seq) {
      wifiDns.busy = false;
      renderWifiDns();
    }
  }
}
async function saveWifiDns() {
  if (wifiDns.busy || !wifiDns.uuid) return;
  normalizeDnsFields();
  renderWifiDns();
  const servers = [wifiDns.d1, wifiDns.d2, wifiDns.d3].filter(Boolean);
  if (wifiDns.mode === 'manual' && !servers.length) {
    dnsMsg('请填写至少一个有效的 DNS 地址（或点上方预设）', 'bad');
    $('wDns1').focus();
    return;
  }
  blurSheetInput();
  const seq = ++wifiDns.seq;
  wifiDns.busy = true;
  dnsMsg('正在保存并应用 DNS 设置…', 'wait');
  renderWifiDns();
  try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'busy' })); } catch (e) {}
  try {
    const r = await shellCall('set_dns', { uuid: wifiDns.uuid, ssid: wifiDns.ssid, mode: wifiDns.mode, servers });
    if (seq !== wifiDns.seq) return;
    if (r && r.ok) {
      ++wifiDetailReq;
      wifiDetail = r;
      _fillDnsFromDetail(r);
      renderWifiDetail();
      dnsMsg(r.note || '已生效', 'ok');
      toast(r.note || 'DNS 设置已更新');
      try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'ok' })); } catch (e) {}
    } else {
      if (r?.reason === 'not_active') wifiDns.uuid = '';
      dnsMsg((r && r.error) || '修改 DNS 失败', 'bad');
      try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: '' })); } catch (e) {}
    }
  } finally {
    if (seq === wifiDns.seq) {
      wifiDns.busy = false;
      renderWifiDns();
    }
  }
}

function _fillProxyFromDetail(d) {
  if (!d || !d.connected) return;
  wifiProxy.ssid = d.ssid || '';
  wifiProxy.uuid = d.uuid || '';
  wifiProxy.localClashUp = !!d.local_clash_up;
  wifiProxy.gateway = d.gateway || '';
  const px = d.proxy || {};
  wifiProxy.mode = px.mode === 'manual' || px.mode === 'pac' ? px.mode : 'none';
  wifiProxy.scheme = px.scheme === 'socks5' ? 'socks5' : 'http';
  wifiProxy.host = px.host || '';
  wifiProxy.port = String(px.port || 7890);
  wifiProxy.bypass = extraBypassStr(px.no_proxy);
  wifiProxy.username = px.username || '';
  wifiProxy.savedProxy = px.has_password ? {
    scheme: wifiProxy.scheme, host: wifiProxy.host, port: wifiProxy.port, username: wifiProxy.username,
  } : null;
  wifiProxy.password = '';
  wifiProxy.clearSavedPw = false;
  wifiProxy.showPw = false;
  wifiProxy.pacUrl = px.pac_url || '';
  wifiProxy.authOpen = !!wifiProxy.username;
}
function canKeepProxyPassword() {
  if (wifiProxy.clearSavedPw) return false;
  const saved = wifiProxy.savedProxy;
  return !!(saved && wifiProxy.scheme === saved.scheme && wifiProxy.host.trim().toLowerCase() === saved.host.toLowerCase()
    && Number(wifiProxy.port) === Number(saved.port) && wifiProxy.username.trim() === saved.username);
}
function manualWifiProxyPayload() {
  applyProxyHostPaste(wifiProxy.host);
  const host = wifiProxy.host.trim();
  const port = Number(wifiProxy.port.trim());
  const username = wifiProxy.username.trim();
  if (!host || !Number.isInteger(port) || port < 1 || port > 65535) {
    proxyMsg('请填写正确的主机地址和 1–65535 端口', 'bad');
    return null;
  }
  if (wifiProxy.password && !username) {
    proxyMsg('填写代理密码时也需要填写用户名', 'bad');
    return null;
  }
  return { uuid: wifiProxy.uuid, ssid: wifiProxy.ssid, mode: 'manual', scheme: wifiProxy.scheme,
    host, port, username, password: wifiProxy.password, no_proxy: normNetPunct(wifiProxy.bypass).trim(),
    keep_password: !wifiProxy.password && canKeepProxyPassword() };
}
function renderWifiProxy() {
  const locked = wifiProxy.busy || !wifiProxy.uuid;
  $('wProxySub').textContent = wifiProxy.ssid ? `当前网络：${wifiProxy.ssid}` : '当前未连接 Wi-Fi';
  for (const b of $('wProxyModeSeg').querySelectorAll('button')) {
    b.classList.toggle('on', b.dataset.pxMode === wifiProxy.mode);
    b.disabled = locked;
  }
  for (const b of $('wProxySchemeSeg').querySelectorAll('button')) {
    b.classList.toggle('on', b.dataset.pxScheme === wifiProxy.scheme);
    b.disabled = locked;
  }
  $('wProxyHint').textContent = wifiProxy.mode === 'manual'
    ? (wifiProxy.scheme === 'socks5'
        ? 'SOCKS5 代理会同步到桌面浏览器与终端环境（ALL_PROXY）；语音网关、APT 和 OTA 建议使用 HTTP 代理。'
        : 'HTTP 代理会同步到桌面浏览器、APT、OTA 更新、终端环境及语音网关（局域网地址始终直连）。')
    : wifiProxy.mode === 'pac'
      ? 'PAC 地址会保存到此 Wi-Fi，供支持 PAC 的应用读取。'
      : '关闭此 Wi-Fi 的代理后，各应用恢复自己的网络设置。';
  $('wProxyManualBox').hidden = wifiProxy.mode !== 'manual';
  $('wProxyPacBox').hidden = wifiProxy.mode !== 'pac';
  $('wProxyTestBtn').hidden = wifiProxy.mode === 'none';
  $('wProxyTestBtn').textContent = wifiProxy.mode === 'pac' ? '测试 PAC' : '测试连通';
  $('wProxyAuthBody').hidden = !wifiProxy.authOpen;
  $('wProxyAuthToggle').textContent = wifiProxy.authOpen ? '收起认证设置' : (wifiProxy.username ? '用户名与密码（已配置，点击展开）' : '用户名与密码（可选）');
  const clashSub = $('wProxyPresetClash')?.querySelector('small');
  if (clashSub) clashSub.textContent = `HTTP · 127.0.0.1 : 7890（${wifiProxy.localClashUp ? '运行中' : '当前未监听'}）`;
  const gwSub = $('wProxyPresetGw')?.querySelector('small');
  if (gwSub) gwSub.textContent = wifiProxy.gateway ? `预填旁路由 ${wifiProxy.gateway} : 7890` : '预填局域网代理端口 7890';
  $('wProxyPresetClash').classList.toggle('on', wifiProxy.host.trim() === '127.0.0.1' && wifiProxy.port.trim() === '7890' && wifiProxy.scheme === 'http');
  $('wProxyPresetGw').classList.toggle('on', !!wifiProxy.gateway && wifiProxy.host.trim() === wifiProxy.gateway && wifiProxy.port.trim() === '7890' && wifiProxy.scheme === 'http');

  if ($('wProxyHost').value !== wifiProxy.host) $('wProxyHost').value = wifiProxy.host;
  if ($('wProxyPort').value !== wifiProxy.port) $('wProxyPort').value = wifiProxy.port;
  if ($('wProxyBypass').value !== wifiProxy.bypass) $('wProxyBypass').value = wifiProxy.bypass;
  if ($('wProxyUser').value !== wifiProxy.username) $('wProxyUser').value = wifiProxy.username;
  if ($('wProxyPass').value !== wifiProxy.password) $('wProxyPass').value = wifiProxy.password;
  if ($('wProxyPacUrl').value !== wifiProxy.pacUrl) $('wProxyPacUrl').value = wifiProxy.pacUrl;
  $('wProxyPass').type = wifiProxy.showPw ? 'text' : 'password';
  $('wProxyPass').placeholder = wifiProxy.clearSavedPw && !wifiProxy.password
    ? '保存后将清除已保存的密码'
    : (canKeepProxyPassword() ? '已保存，留空保持不变' : '如需认证请输入密码');
  $('wProxyPwEye').textContent = wifiProxy.showPw ? '隐藏' : '显示';
  $('wProxyClearPw').hidden = !(canKeepProxyPassword() && !wifiProxy.password);

  for (const id of ['wProxyHost', 'wProxyPort', 'wProxyBypass', 'wProxyUser', 'wProxyPass', 'wProxyPwEye', 'wProxyClearPw', 'wProxyPacUrl', 'wProxyPresetClash', 'wProxyPresetGw', 'wProxyAuthToggle', 'wProxyTestBtn', 'wProxySaveBtn']) {
    $(id).disabled = locked;
  }
}
async function openWifiProxy(from) {
  if (wifiProxy.busy) return;
  clearWifiPaneTimer();
  const seq = ++wifiProxy.seq;
  const ssid = from === 'join' && wifi.target ? wifi.target.ssid : '';
  Object.assign(wifiProxy, { from, ssid: ssid || wifiCurStatus?.ssid || '', uuid: '', mode: 'none', scheme: 'http',
    host: '', port: '7890', bypass: '', username: '', savedProxy: null, password: '', clearSavedPw: false, pacUrl: '',
    authOpen: false, showPw: false, localClashUp: false, gateway: '' });
  proxyMsg('正在读取 Wi-Fi 配置…', 'wait');
  $('wifi').classList.add('on');
  syncSheetOpenClass();
  wifiPane('wProxy');
  renderWifiProxy();
  const r = await loadWifiDetail(ssid);
  if (seq !== wifiProxy.seq || !$('wifi').classList.contains('on') || !$('wProxy').classList.contains('on')) return;
  if (r?.ok && r.connected && r.uuid) {
    _fillProxyFromDetail(r);
    proxyMsg('');
  } else {
    if (r?.ok && !r.connected) wifiProxy.ssid = '';
    proxyMsg(r?.error || (r?.ok ? '当前未连接 Wi-Fi，请先连接网络' : '读取 Wi-Fi 失败，请返回后重试'), 'bad');
  }
  renderWifiProxy();
}
async function testWifiProxy() {
  if (wifiProxy.busy || !wifiProxy.uuid || wifiProxy.mode === 'none') return;
  let payload;
  if (wifiProxy.mode === 'pac') {
    const pacUrl = normNetPunct(wifiProxy.pacUrl).trim();
    if (!/^https?:\/\/\S+$/i.test(pacUrl)) {
      proxyMsg('PAC 地址必须以 http:// 或 https:// 开头', 'bad');
      return;
    }
    wifiProxy.pacUrl = pacUrl;
    payload = { uuid: wifiProxy.uuid, ssid: wifiProxy.ssid, mode: 'pac', pac_url: pacUrl };
  } else {
    payload = manualWifiProxyPayload();
    if (!payload) return;
  }
  blurSheetInput();
  const seq = ++wifiProxy.seq;
  wifiProxy.busy = true;
  proxyMsg(wifiProxy.mode === 'pac' ? '正在获取并校验 PAC 脚本…' : '正在通过此代理测试 HTTPS 连接…', 'wait');
  renderWifiProxy();
  try {
    const r = await shellCall('test_proxy', payload);
    if (seq !== wifiProxy.seq) return;
    if (r?.ok) {
      proxyMsg(wifiProxy.mode === 'pac' ? `PAC 脚本有效（${r.latency_ms} ms）` : `HTTPS 连接通过（${r.latency_ms} ms）`, 'ok');
    } else {
      if (r?.reason === 'not_active') wifiProxy.uuid = '';
      proxyMsg(r?.error || '代理测试未连通', 'bad');
    }
  } finally {
    if (seq === wifiProxy.seq) {
      wifiProxy.busy = false;
      renderWifiProxy();
    }
  }
}
async function saveWifiProxy() {
  if (wifiProxy.busy || !wifiProxy.uuid) return;
  let payload = { uuid: wifiProxy.uuid, ssid: wifiProxy.ssid, mode: wifiProxy.mode };
  if (wifiProxy.mode === 'manual') {
    payload = manualWifiProxyPayload();
    if (!payload) return;
  } else if (wifiProxy.mode === 'pac') {
    const pacUrl = normNetPunct(wifiProxy.pacUrl).trim();
    if (!/^https?:\/\/\S+$/i.test(pacUrl)) {
      proxyMsg('PAC 地址必须以 http:// 或 https:// 开头', 'bad');
      return;
    }
    wifiProxy.pacUrl = pacUrl;
    payload.pac_url = pacUrl;
  }
  blurSheetInput();
  const seq = ++wifiProxy.seq;
  wifiProxy.busy = true;
  proxyMsg('正在应用代理配置并同步服务…', 'wait');
  renderWifiProxy();
  try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'busy' })); } catch (e) {}
  try {
    const r = await shellCall('set_proxy', payload);
    if (seq !== wifiProxy.seq) return;
    if (r && r.ok) {
      ++wifiDetailReq;
      wifiDetail = r;
      _fillProxyFromDetail(r);
      renderWifiDetail();
      proxyMsg(r.note || '代理配置已生效', 'ok');
      toast(r.note || '代理配置已保存');
      try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'ok' })); } catch (e) {}
    } else {
      if (r?.reason === 'not_active') wifiProxy.uuid = '';
      proxyMsg((r && r.error) || '保存代理设置失败', 'bad');
      try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: '' })); } catch (e) {}
    }
  } finally {
    if (seq === wifiProxy.seq) {
      wifiProxy.busy = false;
      renderWifiProxy();
    }
  }
}

$('netDnsBtn').addEventListener('click', () => openWifiDns('net'));
$('netProxyBtn').addEventListener('click', () => openWifiProxy('net'));
$('wOpenDns').addEventListener('click', () => openWifiDns('join'));
$('wOpenProxy').addEventListener('click', () => openWifiProxy('join'));
$('wDnsBack').addEventListener('click', () => {
  if (wifiDns.busy) return;
  blurSheetInput();
  if (wifiDns.from === 'join' && wifi.target) { wifiPane('wJoin'); renderJoin(); }
  else closeWifi();
});
$('wProxyBack').addEventListener('click', () => {
  if (wifiProxy.busy) return;
  blurSheetInput();
  wifiProxy.password = $('wProxyPass').value = '';
  wifiProxy.showPw = false;
  if (wifiProxy.from === 'join' && wifi.target) { wifiPane('wJoin'); renderJoin(); }
  else closeWifi();
});
$('wDnsModeSeg').addEventListener('click', e => {
  if (wifiDns.busy) return;
  const b = elTarget(e)?.closest?.('button[data-dns-mode]');
  if (!b) return;
  wifiDns.mode = b.dataset.dnsMode;
  dnsMsg('');
  renderWifiDns();
});
$('wDnsPresets').addEventListener('click', e => {
  if (wifiDns.busy) return;
  const b = elTarget(e)?.closest?.('button[data-dns1]');
  if (!b) return;
  wifiDns.mode = 'manual';
  wifiDns.d1 = b.dataset.dns1 || '';
  wifiDns.d2 = b.dataset.dns2 || '';
  wifiDns.d3 = '';
  dnsMsg('');
  renderWifiDns();
});
for (const [id, key] of [['wDns1', 'd1'], ['wDns2', 'd2'], ['wDns3', 'd3']]) {
  $(id).addEventListener('input', () => { wifiDns[key] = $(id).value; dnsMsg(''); renderWifiDns(); });
}
$('wDns1').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); $('wDns2').focus(); } });
$('wDns2').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); $('wDns3').focus(); } });
$('wDns3').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); saveWifiDns(); } });
$('wDnsTestBtn').addEventListener('click', testWifiDns);
$('wDnsSaveBtn').addEventListener('click', saveWifiDns);

$('wProxyModeSeg').addEventListener('click', e => {
  if (wifiProxy.busy) return;
  const b = elTarget(e)?.closest?.('button[data-px-mode]');
  if (!b) return;
  wifiProxy.mode = b.dataset.pxMode;
  proxyMsg('');
  renderWifiProxy();
});
$('wProxySchemeSeg').addEventListener('click', e => {
  if (wifiProxy.busy) return;
  const b = elTarget(e)?.closest?.('button[data-px-scheme]');
  if (!b) return;
  wifiProxy.scheme = b.dataset.pxScheme;
  proxyMsg('');
  renderWifiProxy();
});
$('wProxyPresetClash').addEventListener('click', () => {
  if (wifiProxy.busy) return;
  wifiProxy.mode = 'manual';
  wifiProxy.scheme = 'http';
  wifiProxy.host = '127.0.0.1';
  wifiProxy.port = '7890';
  wifiProxy.password = '';
  proxyMsg('');
  renderWifiProxy();
});
$('wProxyPresetGw').addEventListener('click', () => {
  if (wifiProxy.busy) return;
  wifiProxy.mode = 'manual';
  wifiProxy.scheme = 'http';
  wifiProxy.host = wifiProxy.gateway || '';
  wifiProxy.port = '7890';
  wifiProxy.password = '';
  proxyMsg('');
  renderWifiProxy();
  if (!wifiProxy.host) $('wProxyHost').focus();
});
$('wProxyAuthToggle').addEventListener('click', () => {
  if (wifiProxy.busy) return;
  wifiProxy.authOpen = !wifiProxy.authOpen;
  renderWifiProxy();
});
$('wProxyPwEye').addEventListener('pointerdown', e => { e.preventDefault(); wifiProxy.showPw = !wifiProxy.showPw; renderWifiProxy(); });
$('wProxyClearPw').addEventListener('click', () => {
  if (wifiProxy.busy) return;
  wifiProxy.password = '';
  wifiProxy.clearSavedPw = true;
  proxyMsg('');
  renderWifiProxy();
});
$('wProxyHost').addEventListener('blur', () => {
  applyProxyHostPaste($('wProxyHost').value);
  renderWifiProxy();
});
$('wProxyPort').addEventListener('input', () => {
  wifiProxy.port = $('wProxyPort').value.replace(/\D/g, '').slice(0, 5);
  proxyMsg('');
  renderWifiProxy();
});
for (const [id, key] of [['wProxyHost', 'host'], ['wProxyUser', 'username'], ['wProxyPass', 'password'],
                        ['wProxyBypass', 'bypass'], ['wProxyPacUrl', 'pacUrl']]) {
  $(id).addEventListener('input', () => {
    wifiProxy[key] = $(id).value;
    if (key === 'password' && wifiProxy.password) wifiProxy.clearSavedPw = false;
    proxyMsg('');
    renderWifiProxy();
  });
}
$('wProxyHost').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); $('wProxyPort').focus(); } });
$('wProxyPort').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); blurSheetInput(); } });
$('wProxyBypass').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); blurSheetInput(); } });
$('wProxyUser').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); $('wProxyPass').focus(); } });
$('wProxyPass').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); blurSheetInput(); } });
$('wProxyPacUrl').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); saveWifiProxy(); } });
$('wProxyTestBtn').addEventListener('click', testWifiProxy);
$('wProxySaveBtn').addEventListener('click', saveWifiProxy);

/* ---- settings: Bluetooth speaker (bt.py; pairing only in the 3-minute "add a phone" window) ---- */
function btPlaying(d) {
  const song = [d.title, d.artist].filter(Boolean).join(' · ');
  return song || '正在播放';
}
function renderBluetooth() {
  const b = ui.bluetooth;
  const on = !!(b && b.available && b.enabled);
  if (!b) return;
  $('btSwitch').setAttribute('aria-checked', String(on));
  $('btSwitch').disabled = !b.available;
  $('btCard').classList.toggle('off', !on);
  $('btName').textContent = on && b.name ? `手机上显示为「${b.name}」。放歌时叫小智或闹钟响，歌声会自动变小。` : '';
  let note;
  if (!b.available) note = '找不到蓝牙，或者蓝牙服务没有运行';
  else if (!b.enabled) note = '打开后手机可以连上来放歌';
  else if (b.window) note = `正在等手机连接，还剩 ${b.window} 秒：在手机蓝牙里点「${b.name}」`;
  else note = '连过的手机在蓝牙设置里点一下就能连上';
  if (on && b.direct) note += ' 注意：系统层版本较旧，手机的声音没经过客户端，放歌时很难唤醒。';
  $('btNote').textContent = note;
  const phones = b.devices || [];
  $('btList').innerHTML = phones.length ? phones.map(d =>
    `<div class="al phone${d.streaming ? ' live' : ''}"><i>手机</i><div class="al-text"><b>${esc(d.name)}</b>` +
    `<span${d.streaming ? ' class="live"' : ''}>${d.streaming ? esc(btPlaying(d)) : d.connected ? '已连接' : '已配对，没连着'}</span></div>` +
    (btIsArmed(d.address) ? `<button class="bt al-del armed" data-addr="${esc(d.address)}">确认忘记</button></div>`
                          : `<button class="bt al-del" data-addr="${esc(d.address)}">忘记</button></div>`)).join('')
    : '<div class="alarm-empty">还没有连过的手机</div>';
  $('btAdd').classList.toggle('on', !!b.window);
  $('btAdd').textContent = b.window ? `停止等待（${b.window} 秒）` : '＋ 添加手机';
}
// 「忘记」 needs a second tap within 4 s. Kept by address, not on the button: while 添加手机 waits
// the list is redrawn every second (the countdown), which would drop a state kept on the DOM.
let btArmed = null;   // {addr, until}
const btIsArmed = addr => !!btArmed && btArmed.addr === addr && Date.now() < btArmed.until;
async function btPost(body) {
  return postJson('/api/bluetooth', body);   // {ok: false} after it has shown the error
}
$('btSwitch').addEventListener('click', () => btPost({ enabled: !(ui.bluetooth && ui.bluetooth.enabled) }));
$('btAdd').addEventListener('click', () => btPost({ window: !(ui.bluetooth && ui.bluetooth.window) }));
$('btList').addEventListener('click', e => {
  const t = elTarget(e), b = t && t.closest && t.closest('.al-del');
  if (!b) return;
  if (!btIsArmed(b.dataset.addr)) {
    btArmed = { addr: b.dataset.addr, until: Date.now() + 4000 };
    renderBluetooth();
    setTimeout(renderBluetooth, 4100);
    return;
  }
  btArmed = null;
  btPost({ remove: b.dataset.addr }).then(r => { if (r && r.ok !== false) toast('已忘记，这台手机要重新配对才能连'); });
});

/* ---- settings: AirPlay mirroring & audio switch (thinksmart-airplay.service) ---- */
let airplayBusy = false, airplayEtag = '';
function renderAirplay() {
  const ap = ui.airplay;
  const swEl = $('airplaySwitch'), noteEl = $('airplayNote');
  if (!swEl || !noteEl) return;
  if (!ap) {
    swEl.disabled = true;
    noteEl.textContent = '正在读取状态…';
    return;
  }
  const on = !!(ap.available && ap.enabled);
  swEl.setAttribute('aria-checked', String(on));
  swEl.disabled = !ap.available || airplayBusy;
  const speaker = $('speakerSwitch');
  speaker.disabled = (!ap.speaker_available && !ap.speaker_only) || airplayBusy || ap.mirroring || ap.streaming;
  $('speakerNote').textContent = ap.speaker_available ? '只接收音频，关闭屏幕镜像' : '需安装 thinksmart-airplay2 组件';
  speaker.setAttribute('aria-checked', String(!!ap.speaker_only));
  const devName = ap.name || 'ThinkSmart';
  if (!ap.available) noteEl.textContent = '未检测到投屏组件（uxplay）';
  else if (!on && ap.speaker_only) noteEl.textContent = '已关闭 · 打开 AirPlay 后仅接收音频';
  else if (!on) noteEl.textContent = '已关闭 · 打开后苹果设备可无线投屏画面或隔空播放音频';
  else if (ap.running === false) noteEl.textContent = '已开启 · 投屏服务正在启动…';
  else if (ap.mirroring) noteEl.textContent = `正在投屏画面 · 设备名「${devName}」`;
  else if (ap.streaming) noteEl.textContent = `正在隔空播放音频 · 设备名「${devName}」`;
  else if (ap.speaker_only) noteEl.textContent = `在音乐播放卡片中点隔空播放，选择「${devName}」`;
  else noteEl.textContent = `已开启 · iPhone / iPad 控制中心点「屏幕镜像」选「${devName}」即可连接`;
}
async function pollAirplay() {
  try {
    const r = await fetch('/api/airplay', {
      cache: 'no-store',
      headers: airplayEtag ? { 'If-None-Match': airplayEtag } : undefined,
    });
    if (r.status === 304) return;
    if (r.ok) {
      airplayEtag = r.headers.get('ETag') || '';
      ui.airplay = await r.json();
      renderAirplay();
    }
  } catch (e) {}
}
$('speakerSwitch').addEventListener('click', async () => {
  if (airplayBusy || !ui.airplay) return;
  airplayBusy = true;
  airplayEtag = '';
  renderAirplay();
  let error = '';
  try {
    const r = await postJson('/api/airplay', {speaker_only: !ui.airplay.speaker_only});
    if (r?.ok) ui.airplay = r;
    else error = r?.error || '模式切换失败';
  } catch { error = '切换未确认，请刷新后重试'; }
  finally {
    airplayBusy = false;
    renderAirplay();
    if (error) $('airplayNote').textContent = error;
  }
});
$('airplaySwitch').addEventListener('click', async () => {
  if (airplayBusy || !ui.airplay) return;
  airplayEtag = '';
  const want = !(ui.airplay && ui.airplay.enabled);
  airplayBusy = true;
  if (ui.airplay) ui.airplay = Object.assign({}, ui.airplay, { enabled: want });
  renderAirplay();
  try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'busy' })); } catch (e) {}
  try {
    const r = await postJson('/api/airplay', { enabled: want });
    if (r && typeof r.enabled === 'boolean') ui.airplay = r;
    if (r && r.ok !== false) {
      try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: 'ok' })); } catch (e) {}
    } else {
      try { window.dispatchEvent(new CustomEvent('ts-settings-save', { detail: '' })); } catch (e) {}
      await pollAirplay();
    }
  } finally {
    airplayBusy = false;
    renderAirplay();
  }
});


// 关机: halts the system (it stays dark with the power cable in), so unplugging can't damage it
let powerArmed = 0;
function renderPower() {
  $('powerBtn').textContent = Date.now() - powerArmed < 5000 ? '确认关机' : '关机';
  $('powerBtn').classList.toggle('armed', Date.now() - powerArmed < 5000);
}
$('powerBtn').addEventListener('click', async () => {
  if (window.__tsOtaBusy) return toast('正在装更新，等它装完再关机', 'error');
  if (Date.now() - powerArmed > 5000) {
    powerArmed = Date.now();
    renderPower();
    setTimeout(renderPower, 5100);
    return toast('关机后要拔掉电源，等 30 秒再插上才会开机，再点一下「确认关机」');
  }
  powerArmed = 0;
  renderPower();
  const r = await (await post('/api/power-off', {}))?.json?.();
  if (!r || !r.ok) toast((r && r.error) || '没能关机', 'error');
});
function closeBaseSheets() {
  cancelMicHold();
  stopSheetScroll(true);
  blurSheetInput();
  clearWifiPaneTimer();
  if (wifi.busy) { ++wifiOpSeq; wifi.busy = false; wifi.connectId = null; }
  ++wifiDns.seq; wifiDns.busy = false;
  ++wifiProxy.seq; wifiProxy.busy = false;
  wifiProxy.password = '';
  if ($('wProxyPass')) $('wProxyPass').value = '';
  wifiProxy.showPw = false;
  clearTimeout(dispPollTimer); dispPollTimer = 0;
  $('settings')?.classList.remove('on');
  $('wifi')?.classList.remove('on');
  $('sheet')?.classList.remove('on');
  syncSheetOpenClass();
}
$('settingsClose').addEventListener('click', () => {
  cancelMicHold();
  stopSheetScroll(true);
  blurSheetInput();
  clearTimeout(dispPollTimer); dispPollTimer = 0;
  $('settings').classList.remove('on');
});
$('setModel').addEventListener('click', () => openSheet(true));

clean(() => {
  clearTimeout(dispPollTimer);
  clearTimeout(brightPreviewTimer);
  clearWifiPaneTimer();
  delete window.thinksmartReply;
  delete window.thinksmartProgress;
});
tick();
$('setModelName').textContent = modelName();

return {
  open: openSettingsSheet, close: closeBaseSheets, renderStatusControls, renderVol, renderUpdate,
  renderBluetooth, renderAirplay, pollDisplayState, showSection,
  refreshBrightness() { if (brightEdit === null) renderBright(); },
  refreshPlugins() { svStyleGrid(); _lastSvSig = ''; renderScreensaver(); },
  resetAirplay() { airplayEtag = ''; },
  backWifi() { if ($('wJoin').classList.contains('on') && !wifi.busy) wifiList(); else closeWifi(); },
  busy() { return !!(svSaveProm || offSaveProm || brightPreviewBusy || wifi.busy || Object.keys(shellCalls).length); },
};
};
