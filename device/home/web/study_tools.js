/* ThinkSmart View 学习工具箱交互（英语词典 · 48国际音标真人点读 · 双孩课程表 · 全球实时汇率换算） */
(() => {
  'use strict';

  const ICO_SPK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5L6 9H2v6h4l5 4V5z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M19 5a10 10 0 0 1 0 14"/></svg>';
  const ICO_STAR = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l2.9 5.9 6.5.9-4.7 4.6 1.1 6.5L12 17.8 6.2 20.9l1.1-6.5L2.6 9.8l6.5-.9z"/></svg>';
  const ICO_BS = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 6H9l-6 6 6 6h12a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2z"/><path d="M17 9l-6 6M11 9l6 6"/></svg>';
  const ICO_SEARCH = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>';
  const ICO_SUN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>';
  const ICO_TWI = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v3M4.9 8.9l2.1 2.1M19.1 8.9l-2.1 2.1M3 16h18M7 16a5 5 0 0 1 10 0M6 20h12"/></svg>';
  const ICO_MOON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 14.5A8.5 8.5 0 1 1 9.5 4a7 7 0 0 0 10.5 10.5z"/></svg>';
  const HIST_KEY = 'ts.dictHist.v1';
  const TR_MAX = 6;
  const tlGetEtags = new Map();

  async function apiGetCached(path) {
    const prev = tlGetEtags.get(path);
    const ctl = new AbortController(), t = setTimeout(() => ctl.abort(), 9000);
    try {
      const r = await fetch(path, { cache: 'no-store', headers: prev && prev.etag ? { 'If-None-Match': prev.etag } : undefined, signal: ctl.signal });
      if (r.status === 304 && prev && prev.data) return prev.data;
      const j = await r.json().catch(() => null);
      if (!r.ok || !j) throw new Error((j && j.error) || '服务暂时不可用');
      const et = r.headers.get('ETag') || '';
      if (et) {
        if (tlGetEtags.size >= 96 && !tlGetEtags.has(path)) tlGetEtags.delete(tlGetEtags.keys().next().value);
        tlGetEtags.set(path, { etag: et, data: j });
      }
      return j;
    } finally { clearTimeout(t); }
  }

  let DATA = null, dataLoading = null, schedLoading = null, schedSaveSeq = 0, wcLoading = null, wcSaveSeq = 0, ipaWarmed = false, ttsQueueTimer = 0, ttsPlaySeq = 0;
  const stTool = {
    // Dict + 48 IPA
    dictTab: 'lookup',     // lookup | ipa | verbs | vocab
    q: '',
    kbHide: false,
    bankCat: 'hist',       // hist | 中考 | 高考 | 写作替换
    curWord: null,
    wordStack: [],         // 点词连查返回栈
    trFull: false,
    onlineSugs: [],
    typos: [],
    offline: false,
    lookupSeq: 0,
    hist: loadHist(),
    ipaGrp: 'ALL',         // ALL | VOW | CON
    ipaCurId: 1,
    ipaQuiz: false,
    ipaQTarget: 0,
    ipaQOpts: [],
    ipaQPicked: 0,
    ipaQOk: 0,
    ipaQTot: 0,
    ipaQStreak: 0,
    verbGrp: 'ALL',        // ALL | CONF | RAND10 | AAA | ABA | ABB | ABC
    verbRand: [],
    verbMask: false,
    verbRevealed: new Set(),
    vocab: [],
    vocabLoaded: false,
    vcMode: 'all',         // all | mask_zh (看英想中) | mask_en (看中想英)
    vcRev: new Set(),
    // Two-Kid Schedule
    schedData: null,
    scKid: 'kid1',         // kid1 | kid2
    scEdit: false,
    scBrush: '语文',
    scClrArm: false,
    // FX
    fxGrp: 'hot',          // hot | all | asia | euus | other
    fxBase: 'CNY',
    fxPrev: 'USD',
    fxVal: '100',
    fxCny: null,
    fxFresh: true,
    fxRates: null,
    fxMeta: { source: '', quote_time: '', updated_at: 0, offline: false, loading: false },
    fxTimer: 0,
    // World Clock
    wcCities: ['Asia/Shanghai', 'Asia/Tokyo', 'America/New_York', 'America/Los_Angeles', 'Europe/London', 'Europe/Paris'],
    wcHour12: false,
    wcLoaded: false,
    wcView: 'clocks',      // clocks | map | add
    wcManage: false,
    wcAddGrp: 'hot',       // hot | asia | eu | am | other
    wcQuery: '',
    wcAt: 0,               // 换算的时刻（毫秒），0 = 现在
    wcAtSet: 0,
    wcWx: {},              // 时区 -> {now, hours, days}，见 wcLoadWeather
    wcWxAt: 0,
    wcTimer: 0,
    // Tide
    tdLoaded: false,
    tdStations: [],
    tdActive: 'P2951',
    tdDate: '',            // YYYY-MM-DD
    tdView: 'chart',       // chart | add
    tdMode: (() => { try { return localStorage.getItem('ts.tideMode') === 'forage' ? 'forage' : 'fish'; } catch (_) { return 'fish'; } })(),
    tdData: null,
    tdLoading: false,
    tdErr: '',
    tdScrubMin: null,      // null = follow current time (today) or 12:00 (other day)
    tdQuery: '',
    tdPickList: [],
    tdPickLoading: false,
    tdBoxW: 720,
    tdBoxH: 340,
  };

  const LATIN_WORD_RE = /^[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ\s'.-]{0,49}$/;
  // 2026-12-04 Claude：词典键盘的「中/英」键。中文模式下字母拼成拼音，键盘上方的候选条选中文去查英文
  // （拼音词库用屏幕键盘 keyboard.js 里那份：window.ThinkSmartKeyboard.pinyin，没有它就不出这个键）
  const dcIme = { zh: false, py: '', cands: [], pages: [0], next: 0 };
  const dcPinyin = () => { const k = window.ThinkSmartKeyboard; return k && k.pinyin && typeof k.pinyin.candidates === 'function' ? k.pinyin : null; };
  const dcPh = () => (dcIme.zh ? '打拼音输入中文，查英文怎么说…' : '点字母输入单词（或让小智查中英文）…');
  function cleanWordToken(w) {
    return String(w || '').replace(/[（(][^）)]*[）)]/g, '').split('/')[0].replace(/[’‘]/g, "'").trim();
  }

  async function ensureData() {
    if (DATA) return DATA;
    if (!dataLoading) {
      dataLoading = fetch('/study_data.json', { cache: 'no-cache' })
        .then(r => { if (!r.ok) throw new Error(String(r.status)); return r.json(); })
        .then(j => {
          if (Array.isArray(j.core_words)) {
            for (const x of j.core_words) {
              x._wl = String(x.w || '').toLowerCase();
              x._trJoin = Array.isArray(x.trs) ? x.trs.map(t => String((t && t.tran) || '').toLowerCase()).join('\n') : '';
            }
          }
          if (Array.isArray(j.irregular_verbs)) {
            for (const iv of j.irregular_verbs) {
              iv._base = ivBase(iv);
              iv._ptArr = String(iv.pt || '').toLowerCase().split('/').map(p => p.trim());
              iv._ppArr = String(iv.pp || '').toLowerCase().split('/').map(p => p.trim());
              iv._forms = iv._ptArr.concat(iv._ppArr);
            }
          }
          DATA = j;
          if (j.core_words && j.core_words[0] && !stTool.curWord) stTool.curWord = j.core_words[0];
          if (!stTool.hist.length) stTool.bankCat = '中考';
          return j;
        })
        .catch(() => { dataLoading = null; return null; });
    }
    return dataLoading;
  }

  let vocabLoading = null, vocabToggleBusy = false;
  async function ensureVocab(recheck = false) {
    if (stTool.vocabLoaded && !recheck) return;
    if (!vocabLoading) {
      vocabLoading = apiGetCached('/api/home/vocab')
        .then(r => {
          if (r && Array.isArray(r.items)) {
            stTool.vocab = r.items.slice();
            stTool.vocabLoaded = true;
          }
          vocabLoading = null;
        })
        .catch(() => { vocabLoading = null; });
    }
    return vocabLoading;
  }

  // 2026-12-23 Claude r108：课表连同放假、调休的日子一起收下。跟正显示的一样就回 false，不用重画：
  // 自己改一格也会让版本号加一，过几秒再拉一次，重画会把正在打的自定义课名冲掉
  let schedDrawnDay = '', schedWriting = null, schedReadSeq = 0, clearTimer = 0;
  const schedDrafts = new Map();
  function disarmClear() {
    clearTimeout(clearTimer);
    stTool.scClrArm = false;
    const button = $('scClearGrid');
    if (button) { button.classList.remove('arm'); button.textContent = '清空整张课表'; }
  }
  function takeSchedules(j) {
    if (!j || !Array.isArray(j.kids)) return false;
    const next = { version: j.version || 2, kids: JSON.parse(JSON.stringify(j.kids)), off: Object.assign({}, j.off), work: Array.isArray(j.work) ? j.work.slice() : [] };
    const same = JSON.stringify(stTool.schedData) === JSON.stringify(next) && schedDrawnDay === new Date().toDateString();
    stTool.schedData = next;
    window.__tsSchedKids = next.kids.map(k => k.name).filter(Boolean);
    return !same;
  }

  async function ensureSchedules(force = false) {
    if (schedWriting) return stTool.schedData;
    const background = !!stTool.schedData && !force;
    if (!schedLoading || force) {
      const read = ++schedReadSeq;
      schedLoading = apiGetCached('/api/home/schedules').then(j => {
        if (read === schedReadSeq && takeSchedules(j) && background && tlOpen() && $('toolPage').dataset.tool === 'sched') {
          renderSchedPane({ keep: true });
        }
        return stTool.schedData;
      }).catch(() => stTool.schedData || null).finally(() => {
        if (read === schedReadSeq) schedLoading = null;
      });
    }
    return background ? stTool.schedData : schedLoading;
  }

  function loadHist() {
    try {
      const a = JSON.parse(localStorage.getItem(HIST_KEY) || '[]');
      return Array.isArray(a) ? a.filter(x => x && typeof x.w === 'string' && x.w).slice(0, 16) : [];
    } catch (e) { return []; }
  }

  function pushHist(w, e) {
    w = String(w || '').trim();
    if (!w) return;
    const wl = w.toLowerCase();
    const old = stTool.hist.find(x => x.w.toLowerCase() === wl);
    const tr0 = e && e.trs && e.trs[0] ? `${e.trs[0].pos || ''} ${e.trs[0].tran || ''}`.trim() : '';
    const m = (tr0 || (old && old.m) || '').slice(0, 42);
    stTool.hist = [{ w, m }, ...stTool.hist.filter(x => x.w.toLowerCase() !== wl)].slice(0, 16);
    try { localStorage.setItem(HIST_KEY, JSON.stringify(stTool.hist)); } catch (err) {}
  }

  function clearHist() {
    stTool.hist = [];
    if (stTool.bankCat === 'hist') stTool.bankCat = '中考';
    try { localStorage.removeItem(HIST_KEY); } catch (err) {}
  }

  // 重画一个页面：keep 时列表停在原处；reset 里列出的滚动区回到顶部
  function paint(pane, html, opt) {
    const keep = !!(opt && opt.keep), reset = (opt && opt.reset) || [];
    const pos = {};
    if (keep) pane.querySelectorAll('[data-sk]').forEach(el => { pos[el.dataset.sk] = [el.scrollTop, el.scrollLeft]; });
    pane.innerHTML = html;
    if (keep) pane.querySelectorAll('[data-sk]').forEach(el => {
      const p = pos[el.dataset.sk];
      if (p && !reset.includes(el.dataset.sk)) { el.scrollTop = p[0]; el.scrollLeft = p[1]; }
    });
  }

  let activeFastTapRel = null;
  window.addEventListener('blur', () => {
    if (activeFastTapRel) activeFastTapRel();
  });

  // 按下就执行（用在不滚动的按键和标签上；滚动列表里的按钮用 click，滑动时不会误点）
  function fastTap(container, selector, handler) {
    if (!container) return;
    let act = null, repDelay = 0, repTick = 0;
    const stopRep = () => {
      if (repDelay) { clearTimeout(repDelay); repDelay = 0; }
      if (repTick) { clearInterval(repTick); repTick = 0; }
    };
    const rel = () => {
      stopRep();
      if (activeFastTapRel === rel) activeFastTapRel = null;
      if (!act) return;
      const b = act; act = null;
      clearTimeout(b._tlT);
      b._tlT = setTimeout(() => b.classList.remove('tl-press'), Math.max(0, 85 - (performance.now() - (b._tlAt || 0))));
    };
    container.addEventListener('pointerdown', e => {
      if (e.button && e.button !== 0) return;
      const el = e.target.closest(selector);
      if (!el) return;
      e.preventDefault();
      stopRep();
      if (act && act !== el) act.classList.remove('tl-press');
      clearTimeout(el._tlT);
      act = el; el._tlAt = performance.now();
      activeFastTapRel = rel;
      el.classList.add('tl-press');
      handler(el, e);
      if (el.dataset && (el.dataset.dk === 'BS' || el.dataset.fxk === 'BS')) {
        repDelay = setTimeout(() => {
          repDelay = 0;
          repTick = setInterval(() => {
            if (!el.isConnected || act !== el) { stopRep(); return; }
            handler(el, e);
          }, 65);
        }, 400);
      }
    });
    container.addEventListener('pointerup', rel);
    container.addEventListener('pointercancel', rel);
    container.addEventListener('pointerleave', rel);
  }

  function bindPressFx() {
    const root = $('toolPage');
    if (!root || root._tlFx) return;
    root._tlFx = true;
    let cur = null, x0 = 0, y0 = 0, t0 = 0;
    const off = () => {
      if (!cur) return;
      const b = cur; cur = null;
      clearTimeout(b._fxT);
      b._fxT = setTimeout(() => b.classList.remove('tl-tap'), Math.max(0, 90 - (performance.now() - t0)));
    };
    root.addEventListener('pointerdown', e => {
      const b = e.target && e.target.closest ? e.target.closest('.tl-pane button') : null;
      if (!b) return;
      off();
      cur = b; x0 = e.clientX; y0 = e.clientY; t0 = performance.now();
      clearTimeout(b._fxT);
      b.classList.add('tl-tap');
    }, true);
    root.addEventListener('pointermove', e => {
      if (cur && Math.max(Math.abs(e.clientX - x0), Math.abs(e.clientY - y0)) > 10) { cur.classList.remove('tl-tap'); cur = null; }
    }, true);
    window.addEventListener('pointerup', off, true);
    window.addEventListener('pointercancel', off, true);

    window.addEventListener('resize', () => {
      if (root.classList.contains('show') && root.dataset.tool === 'dict' && stTool.dictTab === 'lookup' && dcIme.zh) drawDictPyc();
    });

    // 支持外接键盘在「英语词典」「汇率换算」直接输入（排除真实 input 框聚焦态）
    window.addEventListener('keydown', e => {
      if (!root.classList.contains('show') || $('modal').classList.contains('show')) return;
      const ae = document.activeElement;
      if (ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA')) return;
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const tool = root.dataset.tool;
      if (tool === 'dict' && stTool.dictTab === 'lookup') {
        if (e.key === 'Backspace') { e.preventDefault(); applyDictKey('BS'); }
        else if (e.key === 'Delete') { e.preventDefault(); applyDictKey('CLR'); }
        else if (e.key === 'Enter') { e.preventDefault(); applyDictKey('GO'); }
        else if (/^[a-zA-Z]$/.test(e.key)) { e.preventDefault(); applyDictKey(e.key.toLowerCase()); }
        else if (e.key === '-' || e.key === "'" || e.key === ' ') { e.preventDefault(); applyDictKey(e.key); }
      } else if (tool === 'fx') {
        if (/^[0-9.]$/.test(e.key)) { e.preventDefault(); fxKey(e.key); }
        else if (e.key === 'Backspace') { e.preventDefault(); fxKey('BS'); }
        else if (e.key === 'Delete') { e.preventDefault(); fxKey('AC'); }
        else if (e.key === 's' || e.key === 'S') { e.preventDefault(); fxKey('SWAP'); }
      }
    });
  }

  function stopDictAudio(clearSrc = false) {
    ttsPlaySeq++;
    clearTimeout(ttsQueueTimer);
    ttsQueueTimer = 0;
    const aud = $('tlDictAudio');
    if (aud) {
      aud.onended = null;
      aud.onerror = null;
      if (!aud.paused) { try { aud.pause(); } catch (e) {} }
      if (clearSrc) {
        delete aud.dataset.ttsUrl;
        try { aud.removeAttribute('src'); aud.load(); } catch (e) {}
      } else {
        try { aud.currentTime = 0; } catch (e) {}
      }
    }
    document.querySelectorAll('.iv-spk.on, .dc-tts-btn.on, .dc-sent-spk.on, .vc-btn.on, .ipa-play-btn.on, .ipa-wbtn.on').forEach(b => b.classList.remove('on'));
  }

  // 直接用原生 <audio> 播放后端解码好的 48kHz WAV（避免 WebKitGTK WebAudio 44.1kHz 流触发 ARM 重采样卡顿）
  async function playTtsUrl(url) {
    const seq = ttsPlaySeq;
    const aud = $('tlDictAudio');
    if (!aud) return 'err';
    return await new Promise(resolve => {
      let done = false;
      const fin = res => {
        if (done) return;
        done = true;
        aud.onended = null;
        aud.onerror = null;
        resolve(seq === ttsPlaySeq ? res : 'abort');
      };
      try { aud.pause(); } catch (e) {}
      aud.onended = () => fin('ok');
      aud.onerror = () => fin('err');
      if (aud.dataset.ttsUrl === url && aud.readyState >= 2) {
        try { aud.currentTime = 0; } catch (e) {}
      } else {
        aud.dataset.ttsUrl = url;
        aud.src = url;
        aud.load();
      }
      const p = aud.play();
      if (p && p.catch) p.catch(() => fin('err'));
    });
  }

  function ttsUrlFor(w, type = 2) {
    if (type === 3) {
      const sent = String(w || '').trim().slice(0, 215);
      return sent ? `/api/home/dict/tts?word=${encodeURIComponent(sent)}&type=3` : '';
    }
    const clean = cleanWordToken(w);
    return (clean && LATIN_WORD_RE.test(clean))
      ? `/api/home/dict/tts?word=${encodeURIComponent(clean)}&type=${type}`
      : '';
  }

  const ipaUrlFor = id => `/api/home/dict/ipa/${id}`;

  function speakWord(w, type = 2, btn = null) {
    if (btn && btn.classList.contains('on')) { stopDictAudio(); return; }
    const url = ttsUrlFor(w, type);
    if (!url) return;
    stopDictAudio();
    const seq = ttsPlaySeq;
    if (btn) btn.classList.add('on');
    playTtsUrl(url).then(res => {
      if (seq !== ttsPlaySeq) return;
      if (btn) btn.classList.remove('on');
      if (res === 'err') toast('发音需要联网');
    });
  }

  function speakIpaSingle(id, btn = null) {
    if (btn && btn.classList.contains('on')) { stopDictAudio(); return; }
    stopDictAudio();
    const seq = ttsPlaySeq;
    if (btn) btn.classList.add('on');
    playTtsUrl(ipaUrlFor(id)).then(res => {
      if (seq !== ttsPlaySeq) return;
      if (btn) btn.classList.remove('on');
      if (res === 'err') toast('音标音频读取失败');
    });
  }

  async function speakIpaCombo(item, btn = null) {
    if (!item) return;
    if (btn && btn.classList.contains('on')) { stopDictAudio(); return; }
    stopDictAudio();
    const seq = ttsPlaySeq;
    if (btn) btn.classList.add('on');
    const r0 = await playTtsUrl(ipaUrlFor(item.id));
    if (seq === ttsPlaySeq && r0 === 'err') toast('音标音频读取失败');
    if (seq === ttsPlaySeq && r0 === 'ok') {
      const wUrls = (item.words || []).map(w => ttsUrlFor(w[0], 1)).filter(Boolean);
      for (let i = 0; i < wUrls.length; i++) {
        await new Promise(r => { ttsQueueTimer = setTimeout(r, 180); });
        if (seq !== ttsPlaySeq) break;
        const rw = await playTtsUrl(wUrls[i]);
        if (seq !== ttsPlaySeq || rw === 'abort') break;
        if (rw === 'err') { toast('单音已读，例词发音需要联网'); break; }
      }
    }
    if (btn && seq === ttsPlaySeq) btn.classList.remove('on');
  }

  async function speakIpaPair(idA, idB, btn = null) {
    if (btn && btn.classList.contains('on')) { stopDictAudio(); return; }
    stopDictAudio();
    const seq = ttsPlaySeq;
    if (btn) btn.classList.add('on');
    let r1 = await playTtsUrl(ipaUrlFor(idA));
    if (seq === ttsPlaySeq && r1 === 'ok') {
      await new Promise(r => { ttsQueueTimer = setTimeout(r, 240); });
      if (seq === ttsPlaySeq) r1 = await playTtsUrl(ipaUrlFor(idB));
    }
    if (seq === ttsPlaySeq && r1 === 'err') toast('音标音频读取失败');
    if (btn && seq === ttsPlaySeq) btn.classList.remove('on');
  }

  // 2026-12-23 Claude r108：「was/were」「burnt/burned」两种都读（以前只读斜杠前面那个，be 少读一个 were）；read 的过去式和过去分词读 /red/
  const verbForms = (iv, f) => (iv.v === 'read' && f !== 'v' ? ['red'] : (f === 'v' ? [iv.v] : String(iv[f] || '').split('/')));

  // 不规则动词三态连读：依次朗读原形 → 过去式 → 过去分词（点击播放中的按钮可随时停止）
  function speakVerbThree(iv, btn) {
    return iv ? speakForms(['v', 'pt', 'pp'].flatMap(f => verbForms(iv, f)), btn) : undefined;
  }
  async function speakForms(words, btn = null) {
    if (btn && btn.classList.contains('on')) { stopDictAudio(); return; }
    const forms = words.map(s => ttsUrlFor(s, 2)).filter(Boolean);
    if (!forms.length) return;
    stopDictAudio();
    const seq = ttsPlaySeq;
    if (btn) btn.classList.add('on');
    for (let i = 0; i < forms.length; i++) {
      if (seq !== ttsPlaySeq) break;
      const res = await playTtsUrl(forms[i]);
      if (seq !== ttsPlaySeq || res === 'abort') break;
      if (res === 'err') { toast('发音需要联网'); break; }
      if (i < forms.length - 1) {
        await new Promise(r => { ttsQueueTimer = setTimeout(r, 140); });
      }
    }
    if (btn && seq === ttsPlaySeq) btn.classList.remove('on');
  }

  function isVocabSaved(w) {
    const wl = String(w || '').toLowerCase();
    return stTool.vocab.some(x => String(x.w || '').toLowerCase() === wl);
  }

  function syncVocabUi() {
    const e = stTool.curWord, sb = $('dcStarBtn');
    if (sb && e) {
      const saved = isVocabSaved(e.w);
      sb.classList.toggle('saved', saved);
      const sp = sb.querySelector('span');
      if (sp) sp.textContent = saved ? '已收藏' : '加入生词';
    }
    const pill = document.querySelector('#dcSubBar [data-dtab="vocab"]');
    if (pill) pill.textContent = `我的生词本 (${stTool.vocab.length})`;
  }

  async function toggleVocabWord(entry) {
    if (!entry || !entry.w || vocabToggleBusy) return;
    vocabToggleBusy = true;
    const tr0 = (entry.trs && entry.trs[0]) ? `${entry.trs[0].pos || ''} ${entry.trs[0].tran || ''}`.trim() : '';
    try {
      const j = await api('/api/home/vocab', { action: 'toggle', w: entry.w, ph: entry.us || entry.uk || '', m: tr0.slice(0, 120) });
      tlGetEtags.delete('/api/home/vocab');
      if (j && Array.isArray(j.items)) {
        stTool.vocab = j.items;
        if (j.dropped) toast(`已加入：${entry.w}。生词本满 ${j.items.length} 个了，最早收的「${j.dropped}」已移出`, 4200);
        else toast(j.saved ? `已加入生词本：${entry.w}` : `已移出生词本：${entry.w}`);
        syncVocabUi();
      }
    } catch (e) { toast('保存生词失败'); }
    finally { vocabToggleBusy = false; }
  }

  /* ==================== 1. 英语快查词典 + 48国际音标点读 + 不规则动词 + 生词本 ==================== */
  let dictTimer = 0;
  function ivEntry(iv) {
    return {
      w: iv.v, uk: iv.ph, us: iv.ph, exams: ['不规则动词'],
      trs: [{ pos: 'v.', tran: iv.zh }],
      wfs: [{ k: '过去式', v: iv.pt }, { k: '过去分词', v: iv.pp }],
      phrases: iv.warn ? [{ p: '考点提示', m: iv.warn }] : [], sents: [],
    };
  }
  const ivBase = iv => iv.v.split(' ')[0].toLowerCase();

  function localEntry(wl) {
    if (!DATA) return null;
    const cw = DATA.core_words.find(x => (x._wl || x.w.toLowerCase()) === wl);
    if (cw) return Object.assign({ exams: cw.lvl ? [cw.lvl] : [] }, cw);
    const iv = DATA.irregular_verbs.find(x => (x._base || ivBase(x)) === wl || (x._ptArr || x.pt.toLowerCase().split('/')).includes(wl) || (x._ppArr || x.pp.toLowerCase().split('/')).includes(wl));
    return iv ? ivEntry(iv) : null;
  }

  const _edDp = new Uint8Array(64);
  let fzMemo = { q: '', v: [] };
  let offMemo = { k: '', v: [] };
  // 轻量编辑距离（离线拼写容错，如 acheive → achieve）
  function editDist(a, b) {
    if (Math.abs(a.length - b.length) > 2 || b.length > 62) return 9;
    for (let j = 0; j <= b.length; j++) _edDp[j] = j;
    for (let i = 1; i <= a.length; i++) {
      let prev = _edDp[0]; _edDp[0] = i;
      for (let j = 1; j <= b.length; j++) {
        const tmp = _edDp[j];
        _edDp[j] = a[i - 1] === b[j - 1] ? prev : 1 + Math.min(prev, _edDp[j], _edDp[j - 1]);
        prev = tmp;
      }
    }
    return _edDp[b.length];
  }

  function fuzzyLocalMatches(q) {
    if (!DATA || q.length < 4 || !/^[a-z]+$/i.test(q)) return [];
    const ql = q.toLowerCase(), maxD = ql.length >= 6 ? 2 : 1;
    if (fzMemo.q === ql) return fzMemo.v;
    const cand = [];
    for (const x of DATA.core_words) {
      const d = editDist(ql, x._wl || x.w.toLowerCase());
      if (d > 0 && d <= maxD) cand.push({ d, w: x.w, m: (x.trs[0] && x.trs[0].tran) || '' });
    }
    for (const iv of DATA.irregular_verbs) {
      const b = iv._base || ivBase(iv), d = editDist(ql, b);
      if (d > 0 && d <= maxD && !cand.some(c => c.w.toLowerCase() === b)) cand.push({ d, w: b, m: `v. ${iv.zh}` });
    }
    const res = cand.sort((a, b) => a.d - b.d).slice(0, 4);
    fzMemo = { q: ql, v: res };
    return res;
  }

  function offlineMatches(q) {
    if (!DATA) return [];
    const ql = q.trim().toLowerCase();
    const mk = ql ? 'q:' + ql : 'b:' + stTool.bankCat + ':' + stTool.hist.length + ':' + ((stTool.hist[0] && stTool.hist[0].w) || '');
    if (offMemo.k === mk) return offMemo.v;
    const run = () => {
      if (!ql) {
        if (stTool.bankCat === 'hist' && stTool.hist.length) return stTool.hist.slice(0, 14);
        const lvl = stTool.bankCat === 'hist' ? '中考' : stTool.bankCat;
        return DATA.core_words.filter(x => (x.lvl || '中考') === lvl).slice(0, 14)
          .map(x => ({ w: x.w, m: (x.trs[0] && x.trs[0].tran) || '', ref: x }));
      }
      const out = [], seen = new Set();
      // 先后：拼写完全一样 → 变形完全一样（found → find）→ 开头一样 → 变形开头一样 → 只是释义里提到（如「替换 good」）
      const rank = (wl, forms) => (wl === ql ? 0 : forms.includes(ql) ? 1 : wl.startsWith(ql) ? 2 : forms.some(p => p.startsWith(ql)) ? 3 : 4);
      for (const x of DATA.core_words) {
        const wl = x._wl || x.w.toLowerCase();
        if (wl.startsWith(ql) || (x._trJoin !== undefined ? x._trJoin.includes(ql) : (x.trs && x.trs.some(t => String(t.tran || '').includes(ql))))) {
          seen.add(wl);
          out.push({ w: x.w, m: (x.trs[0] && x.trs[0].tran) || '', ref: x, r: rank(wl, []) });
        }
      }
      for (const iv of DATA.irregular_verbs) {
        const base = iv._base || ivBase(iv);
        const forms = iv._forms || `${iv.pt}/${iv.pp}`.toLowerCase().split('/').map(p => p.trim());
        if (!seen.has(base) && (base.startsWith(ql) || forms.some(p => p.startsWith(ql)) || iv.zh.includes(ql))) {
          seen.add(base);
          out.push({ w: base, m: `v. ${iv.zh} (${iv.pt}/${iv.pp})`, ref: ivEntry(iv), r: rank(base, forms) });
        }
      }
      return out.sort((a, b) => a.r - b.r).slice(0, 12);
    };
    const res = run();
    offMemo = { k: mk, v: res };
    return res;
  }

  function mergeLocal(entry) {
    const wl = String(entry.w || '').toLowerCase();
    entry.phrases = Array.isArray(entry.phrases) ? entry.phrases : [];
    entry.wfs = Array.isArray(entry.wfs) ? entry.wfs : [];
    entry.exams = Array.isArray(entry.exams) ? entry.exams : [];
    const seenP = new Set(entry.phrases.map(p => String(p.p || '').toLowerCase()));
    const loc = DATA && DATA.core_words.find(x => x.w.toLowerCase() === wl);
    if (loc) {
      if (loc.lvl && !entry.exams.includes(loc.lvl)) entry.exams.unshift(loc.lvl);
      if (loc.phrases) for (const lp of loc.phrases.slice().reverse()) if (!seenP.has(lp.p.toLowerCase())) entry.phrases.unshift(lp);
    }
    const iv = DATA && DATA.irregular_verbs.find(x => ivBase(x) === wl);
    if (iv) {
      if (iv.warn && !seenP.has('考点提示')) entry.phrases.unshift({ p: '考点提示', m: iv.warn });
      const ks = new Set(entry.wfs.map(f => f.k));
      if (!ks.has('过去分词')) entry.wfs.unshift({ k: '过去分词', v: iv.pp });
      if (!ks.has('过去式')) entry.wfs.unshift({ k: '过去式', v: iv.pt });
    }
    return entry;
  }

  function setCurWord(e, pushBack = false) {
    const changed = stTool.curWord && e && String(stTool.curWord.w || '').toLowerCase() !== String(e.w || '').toLowerCase();
    if (changed) stopDictAudio();
    if (pushBack && changed) {
      stTool.wordStack.push(stTool.curWord);
      if (stTool.wordStack.length > 16) stTool.wordStack.shift();
    }
    stTool.curWord = e;
    stTool.trFull = false;
    renderDictDetail();
  }

  function triggerOnlineLookup(word, immediate = false, pushBack = false) {
    clearTimeout(dictTimer);
    const q = String(word || '').trim();
    if (!q) { stTool.onlineSugs = []; stTool.typos = []; stTool.offline = false; renderDictSugs(); return; }
    const run = async () => {
      const seq = ++stTool.lookupSeq;
      try {
        const j = await apiGetCached(`/api/home/dict?q=${encodeURIComponent(q)}`);
        if (seq !== stTool.lookupSeq || !j) return;
        stTool.offline = !!j.offline;
        stTool.onlineSugs = Array.isArray(j.suggest) ? j.suggest : [];
        stTool.typos = Array.isArray(j.typos) ? j.typos : [];
        const canAutoShow = immediate
          || q.toLowerCase() === String((j.entry && j.entry.w) || '').toLowerCase()
          || !stTool.curWord
          || (q === stTool.q.trim() && !offlineMatches(q).length);
        if (j.entry && canAutoShow) {
          setCurWord(mergeLocal(j.entry), pushBack);
          if (immediate) pushHist(j.entry.w || q, j.entry);
        } else if (immediate && !j.entry) {
          if (j.offline) toast('在线词典没连上，先看本地词库里的');
          else {
            if (!stTool.typos.length && !fuzzyLocalMatches(q).length) toast('未查到该词，请检查拼写');
            renderDictDetail();
          }
        }
        renderDictSugs();
      } catch (e) {
        if (seq !== stTool.lookupSeq) return;
        stTool.offline = true;
        renderDictSugs();
        if (immediate) toast('在线词典没连上，先看本地词库里的');
      }
    };
    if (immediate) run();
    else dictTimer = setTimeout(run, 260);
  }

  function selectDictWord(w, fromJump = false) {
    if (dcIme && dcIme.py) setDictPy('');
    const word = cleanWordToken(w);
    if (!word) return;
    if (fromJump) {
      stTool.q = word;
      const qt = $('dcQTxt');
      if (qt) { qt.textContent = word; qt.classList.remove('ph'); dictTail(qt, false); }
      syncInpClearBtn();
    }
    const loc = localEntry(word.toLowerCase());
    if (loc) {
      setCurWord(loc, fromJump);
      pushHist(loc.w || word, loc);
      fromJump = false;
    }
    renderDictBankBar();
    renderDictSugs();
    triggerOnlineLookup(word, true, fromJump);
  }

  function dictTail(qt, typing) {   // 正在输的词组比框长时要看得见末尾；点进来的词从开头看
    qt.classList.toggle('tail', typing && !!stTool.q);
    qt.scrollLeft = typing && stTool.q ? qt.scrollWidth : 0;
  }

  function syncInpClearBtn() {
    const cb = $('dcClrX');
    if (cb) cb.style.display = stTool.q ? 'flex' : 'none';
  }

  function renderDictBankBar() {
    const bar = $('dcBankBar');
    if (!bar) return;
    if (stTool.q.trim()) { bar.style.display = 'none'; return; }
    bar.style.display = 'flex';
    const tabs = [];
    if (stTool.hist.length) tabs.push(['hist', `最近查过 (${stTool.hist.length})`]);
    tabs.push(['中考', '中考高频'], ['高考', '高考核心'], ['写作替换', '作文满分替换']);
    if (stTool.bankCat === 'hist' && !stTool.hist.length) stTool.bankCat = '中考';
    bar.innerHTML = tabs.map(([id, lbl]) =>
      `<button type="button" class="dc-bank-tab${stTool.bankCat === id ? ' on' : ''}" data-dbank="${esc(id)}">${esc(lbl)}</button>`
    ).join('') + (stTool.bankCat === 'hist' && stTool.hist.length ? '<button type="button" class="dc-bank-clr" id="dcClrHist">清空记录</button>' : '');
  }

  function renderDictSugs() {
    const box = $('dcSugs');
    if (!box) return;
    const q = stTool.q.trim();
    const curW = stTool.curWord ? String(stTool.curWord.w || '').toLowerCase() : '';
    const chip = (s, cls) => `<button type="button" class="dc-sug${cls || ''}${s.w.toLowerCase() === curW ? ' on' : ''}" data-dw="${esc(s.w)}"><b>${esc(s.w)}</b>${s.m ? `<span>${esc(s.m)}</span>` : ''}</button>`;
    let html = '';
    if (!q) {
      const list = offlineMatches('');
      html = list.map(s => chip(s, stTool.bankCat === 'hist' ? ' hist' : '')).join('');
      box.innerHTML = html || '<div class="dc-note">点下面的字母输入单词，马上联想释义</div>';
      return;
    }
    const loc = offlineMatches(q);
    const merged = [...loc];
    const seen = new Set(loc.map(x => x.w.toLowerCase()));
    for (const s of stTool.onlineSugs) {
      if (s.w && !seen.has(s.w.toLowerCase())) {
        seen.add(s.w.toLowerCase());
        merged.push(s);
      }
    }
    // 拼写完全一样的放第一个（本地词库没有、联网才查到的也一样）
    const ex = merged.findIndex(x => x.w.toLowerCase() === q.toLowerCase());
    if (ex > 0) merged.unshift(merged.splice(ex, 1)[0]);
    const typos = [...stTool.typos];
    for (const fz of fuzzyLocalMatches(q)) {
      if (!seen.has(fz.w.toLowerCase()) && !typos.some(t => t.w.toLowerCase() === fz.w.toLowerCase())) typos.push(fz);
    }
    if (typos.length && !merged.some(x => x.w.toLowerCase() === q.toLowerCase())) {
      html += `<div class="dc-sug-hd">拼写纠错 · 是不是要查：</div>${typos.slice(0, 4).map(t => chip(t, ' typo')).join('')}`;
    }
    html += merged.slice(0, 12).map(s => chip(s)).join('');
    if (stTool.offline) html += '<div class="dc-note">在线词典没连上：先显示本地词库（考纲核心词与不规则动词）里的词</div>';
    box.innerHTML = html || '<div class="dc-note">没有匹配的词，检查一下拼写或按「查词」联网搜</div>';
  }

  // 把英文例句里的单词变成可点词元（先分词再转义，避免破坏 HTML 实体或拆散缩写 can't）
  function sentWordsHtml(en, curW) {
    const cl = String(curW || '').toLowerCase();
    return String(en || '').split(/([A-Za-zÀ-ÿ][A-Za-zÀ-ÿ'’-]{1,30})/g).map((seg, idx) => {
      if (idx % 2 === 0) return esc(seg);
      const m = /^(['’]*)(.*?)(['’]*)$/.exec(seg);
      const head = m ? m[1] : '', core = m ? m[2] : seg, tail = m ? m[3] : '';
      if (core.length < 2) return esc(seg);
      const norm = core.replace(/’/g, "'");
      const hi = norm.toLowerCase() === cl ? ' style="color:var(--sv-ink)"' : '';
      return `${esc(head)}<span class="dc-sw" data-sw="${esc(norm)}"${hi}>${esc(core)}</span>${esc(tail)}`;
    }).join('');
  }

  function renderDictDetail() {
    const box = $('dcDetail');
    if (!box) return;
    const q = stTool.q.trim();
    const e = stTool.curWord;
    if (!e) {
      box.innerHTML = '<div class="dc-empty">输入英文单词，马上看音标、同根派生、近义辨析与双语例句<br>也支持对小智说「打开英语词典查一下……」</div>';
      return;
    }
    const saved = isVocabSaved(e.w);
    const prevW = stTool.wordStack.length ? stTool.wordStack[stTool.wordStack.length - 1].w : '';
    const backBtn = prevW ? `<button type="button" class="dc-back-btn" id="dcBackBtn">← ${esc(prevW)}</button>` : '';
    const exams = (e.exams || []).slice(0, 4).map(x => `<span class="dc-exam">${esc(x)}</span>`).join('');
    const isAsciiWord = LATIN_WORD_RE.test(cleanWordToken(e.w));
    const ttsBtns = isAsciiWord
      ? `<button type="button" class="dc-tts-btn" data-tts="1">${ICO_SPK}<span>英 ${esc(e.uk || '')}</span></button>
         <button type="button" class="dc-tts-btn" data-tts="2">${ICO_SPK}<span>美 ${esc(e.us || '')}</span></button>`
      : '';

    const long = (e.trs || []).some(t => String(t.tran || '').split('；').length > TR_MAX);
    const trHtml = (e.trs || []).map(t => {
      let tx = String(t.tran || '');
      if (long && !stTool.trFull) {
        const parts = tx.split('；');
        if (parts.length > TR_MAX) tx = parts.slice(0, TR_MAX).join('；') + ' ……';
      }
      return `<div class="dc-tr">${t.pos ? `<span class="dc-pos">${esc(t.pos)}</span>` : ''}<span>${esc(tx)}</span></div>`;
    }).join('');
    const moreHtml = long ? `<button type="button" class="dc-more" id="dcMore">${stTool.trFull ? '收起释义' : '展开全部释义'}</button>` : '';

    const allTypos = [...stTool.typos, ...fuzzyLocalMatches(q)].filter((v, i, a) => a.findIndex(t => t.w.toLowerCase() === v.w.toLowerCase()) === i);
    const showTypoBox = q && String(e.w || '').toLowerCase() !== q.toLowerCase() && allTypos.length > 0;
    const typoHtml = showTypoBox
      ? `<div class="dc-typo-box"><b>「${esc(q)}」拼写可能有误，点下面正确的词直达：</b><div class="dc-chips">${allTypos.slice(0, 4).map(t =>
          `<button type="button" class="dc-chip" data-jump="${esc(t.w)}"><b>${esc(t.w)}</b><span>${esc(t.m || '')}</span></button>`
        ).join('')}</div></div>`
      : '';

    const ceHtml = (e.ce_words && e.ce_words.length)
      ? `<div class="dc-sec"><small>点英文词查看详细音标、用法与例句</small><div class="dc-chips">${e.ce_words.map(c =>
          `<button type="button" class="dc-chip" data-jump="${esc(c.w)}"><b>${esc(c.w)}</b><span>${esc(c.m)}</span></button>`
        ).join('')}</div></div>`
      : '';

    const wfHtml = (e.wfs && e.wfs.length)
      ? `<div class="dc-wfs">${e.wfs.map(w => {
          const target = cleanWordToken(w.v);
          return `<button type="button" class="dc-wf" data-jump="${esc(target)}"><span>${esc(w.k)}</span><b>${esc(w.v)}</b></button>`;
        }).join('')}</div>`
      : '';

    const relHtml = (e.rels && e.rels.length)
      ? `<div class="dc-sec"><small><span>同根派生词族（语法填空必考词性转换 · 点词连查）</span></small><div class="dc-chips">${e.rels.map(r =>
          `<button type="button" class="dc-chip" data-jump="${esc(r.w)}"><em>${esc(r.pos)}</em><b>${esc(r.w)}</b><span>${esc(r.m)}</span></button>`
        ).join('')}</div></div>`
      : '';

    const synoHtml = (e.synos && e.synos.length)
      ? `<div class="dc-sec"><small><span>近义词与写作替换（点词连查）</span></small><div class="dc-chips">${e.synos.flatMap(s =>
          s.ws.map(w => `<button type="button" class="dc-chip" data-jump="${esc(w)}"><b>${esc(w)}</b><span>${esc(s.pos)} ${esc(s.m)}</span></button>`)
        ).slice(0, 8).join('')}</div></div>`
      : '';

    const discHtml = (e.discrim && e.discrim.length)
      ? `<div class="dc-sec"><small><span>易混近义词辨析（完形填空高频）</span></small>${e.discrim.map(d =>
          `<div class="dc-disc"><button type="button" data-jump="${esc(d.w)}">${esc(d.w)}</button><span>${esc(d.u)}</span></div>`
        ).join('')}</div>`
      : '';

    const phHtml = (e.phrases && e.phrases.length)
      ? `<div class="dc-sec"><small><span>高频考点与固定搭配</span></small>${e.phrases.map(p =>
          `<div class="dc-phr"><b>${esc(p.p)}</b><span>${esc(p.m)}</span></div>`
        ).join('')}</div>`
      : '';

    const stHtml = (e.sents && e.sents.length)
      ? `<div class="dc-sec"><small><span>双语例句（点句中任意生词即可连查 · 点喇叭整句朗读）</span></small>${e.sents.map(s =>
          `<div class="dc-sent"><div class="dc-sent-txt"><div class="dc-sent-en">${sentWordsHtml(s.en, e.w)}</div><div class="dc-sent-zh">${esc(s.zh)}</div></div><button type="button" class="dc-sent-spk" data-stts="${esc(s.en)}" aria-label="朗读例句">${ICO_SPK}</button></div>`
        ).join('')}</div>`
      : '';

    box.innerHTML = `
      <div class="dc-word-hd">
        ${backBtn}
        <div class="dc-hw-wrap"><div class="dc-hw">${esc(e.w)}</div>${exams ? `<div class="dc-exams">${exams}</div>` : ''}</div>
        <div class="dc-hw-acts">${ttsBtns}
        ${isAsciiWord ? `<button type="button" class="dc-star-btn${saved ? ' saved' : ''}" id="dcStarBtn">${ICO_STAR}<span>${saved ? '已收藏' : '加入生词'}</span></button>` : ''}</div>
      </div>
      <div class="tl-scroll" data-sk="detail">
        ${typoHtml}
        <div class="dc-trs">${trHtml || '<div class="dc-tr">本地词库里没有这个词，点「查词」联网查</div>'}${moreHtml}</div>
        ${ceHtml}${wfHtml}${phHtml}${relHtml}${synoHtml}${discHtml}${stHtml}
      </div>`;
  }

  /* ----- 2026-12-04 Claude：词典键盘的中文拼音（dc-ime begin … end 这一段测试会单独拿出来跑） ----- */
  // dc-ime begin
  function dictPyCands(py) {
    const p = dcPinyin();
    if (!py || !p) return [];
    try { return p.candidates(py) || []; } catch (e) { return []; }
  }
  function setDictPy(py) {
    dcIme.py = py;
    dcIme.cands = dictPyCands(py);
    dcIme.pages = [0];
    drawDictPyc();
  }
  function takeDictCand(c) {  // 选一个候选：用掉它的那几个字母，剩下的接着拼
    dcIme.py = dcIme.py.slice(c.len).replace(/^'+/, '');
    dcIme.cands = dictPyCands(dcIme.py);
    dcIme.pages = [0];
    return c.text;
  }
  function pickDictCand(i) {
    const c = dcIme.cands[i];
    if (!c) return;
    const t = takeDictCand(c);
    drawDictPyc();
    dictKeyCore(t);
  }
  function commitDictPy() {  // 还没选的拼音：每段按第一个候选上屏，拼不出字的字母原样上屏
    let t = '';
    for (let g = 0; dcIme.py && dcIme.cands.length && g < 40; g++) t += takeDictCand(dcIme.cands[0]);
    if (dcIme.py) { t += dcIme.py.replace(/'/g, ''); dcIme.py = ''; dcIme.cands = []; dcIme.pages = [0]; }
    drawDictPyc();
    if (t) dictKeyCore(t);
  }
  // 中文模式的按键：处理完返回 true；返回 false 的接着按英文模式走（没在拼时的退格、清空、空格、查词、收起）
  function dictImeKey(k) {
    if (/^[a-z]$/.test(k)) { if (dcIme.py.length < 30) setDictPy(dcIme.py + k); return true; }
    if (k === "'") { if (dcIme.py && !dcIme.py.endsWith("'")) setDictPy(dcIme.py + "'"); return true; }
    if (!dcIme.py) return false;
    if (k === 'BS') { setDictPy(dcIme.py.slice(0, -1)); return true; }
    if (k === ' ') { if (dcIme.cands.length) pickDictCand(0); else commitDictPy(); return true; }
    if (k === 'GO') { commitDictPy(); return false; }
    if (k === 'CLR' || k === 'HIDE') { setDictPy(''); return false; }
    return true;
  }
  function toggleDictLang() {
    if (!dcPinyin()) return;
    if (dcIme.py) { const raw = dcIme.py.replace(/'/g, ''); setDictPy(''); dictKeyCore(raw); }  // 拼到一半切英文：字母原样留下
    dcIme.zh = !dcIme.zh;
    if (dcIme.zh) setTimeout(() => dictPyCands('zm'), 350);  // 词库第一次用时要读一下（设备上约 0.3 秒），先读好
    syncDictLang();
  }
  // dc-ime end
  function dcLangHtml() {
    return dcIme.zh ? '<span class="dc-lang"><b>中</b>/英</span>' : '<span class="dc-lang">中/<b>英</b></span>';
  }
  function syncDictLang() {
    const card = $('dcKbCard');
    if (card) card.classList.toggle('zh', dcIme.zh);
    const lk = document.querySelector('#dcKb [data-dk="LANG"]');
    if (lk) lk.innerHTML = dcLangHtml();
    const ap = document.querySelector('#dcKb [data-dk="\'"]');
    if (ap) ap.textContent = dcIme.zh ? '分词' : "'";
    const qt = $('dcQTxt');
    if (qt && !stTool.q) qt.textContent = dcPh();
    drawDictPyc();
  }
  function drawDictPyc() {
    const sp = document.querySelector('#dcKb [data-dk=" "]');
    if (sp) sp.textContent = dcIme.zh && dcIme.py ? '选定' : '空格';
    const bar = $('dcPyc'), list = $('dcCands'), py = $('dcPy');
    if (!bar || !list || !py) return;
    bar.classList.toggle('idle', !dcIme.py);
    if (!dcIme.py) {
      py.firstElementChild.textContent = '';
      list.innerHTML = '<span class="dc-pyc-hint">打拼音，在这里选中文</span>';
      return;
    }
    py.firstElementChild.textContent = dcIme.cands.spell || dcIme.py;
    const at = dcIme.pages[dcIme.pages.length - 1];
    const page = dcIme.cands.slice(at, at + 12);
    list.innerHTML = page.length
      ? page.map((c, i) => `<button type="button" class="dc-cand${at + i === 0 ? ' first' : ''}" data-dpc="${at + i}">${esc(c.text)}</button>`).join('')
      : '<span class="dc-pyc-hint">没有这个拼音，按退格改一改</span>';
    let n = page.length;
    const w = list.clientWidth;
    if (n && w > 0) {  // 只留放得下的，其余的翻到下一页
      n = 0;
      while (n < list.children.length && list.children[n].offsetLeft + list.children[n].offsetWidth <= w) n++;
      n = Math.max(n, 1);
      while (list.children.length > n) list.removeChild(list.lastChild);
    }
    dcIme.next = at + n;
    bar.querySelector('[data-dpg="prev"]').disabled = dcIme.pages.length <= 1;
    bar.querySelector('[data-dpg="next"]').disabled = dcIme.next >= dcIme.cands.length;
  }
  function pageDictPyc(dir) {
    if (dir === 'next' && dcIme.next < dcIme.cands.length) dcIme.pages.push(dcIme.next);
    else if (dir === 'prev' && dcIme.pages.length > 1) dcIme.pages.pop();
    else return;
    drawDictPyc();
  }

  function setDictKbHidden(hide) {
    stTool.kbHide = !!hide;
    const sp = $('dcSplit');
    if (sp) sp.classList.toggle('kb-hide', stTool.kbHide);
  }

  function applyDictKey(k) {
    if (k === 'LANG') { toggleDictLang(); return; }
    if (dcIme.zh && dictImeKey(k)) return;
    dictKeyCore(k);
  }

  function dictKeyCore(k) {
    if (k === 'HIDE') { setDictKbHidden(true); return; }
    if (k === 'GO') {
      const q = stTool.q.trim();
      if (q) selectDictWord(q, false);
      else toast('先输入要查的单词');
      return;
    }
    if (k === 'CLR') { stTool.q = ''; stTool.typos = []; stTool.onlineSugs = []; }
    else if (k === 'BS') { stTool.q = stTool.q.slice(0, -1); stTool.typos = []; }
    else if (k === ' ' && (!stTool.q || stTool.q.endsWith(' '))) return;
    else if (stTool.q.length + k.length <= 36) { stTool.q += k; stTool.typos = []; }
    const qt = $('dcQTxt');
    if (qt) { qt.textContent = stTool.q || dcPh(); qt.classList.toggle('ph', !stTool.q); dictTail(qt, true); }
    syncInpClearBtn();
    renderDictBankBar();
    const loc = offlineMatches(stTool.q);
    if (stTool.q.trim() && loc[0] && loc[0].ref) setCurWord(loc[0].ref, false);
    renderDictSugs();
    if (!dcIme.py) triggerOnlineLookup(stTool.q, false, false);
  }

  function rollRandomVerbs() {
    if (!DATA) return;
    const pool = DATA.irregular_verbs.slice();
    for (let i = pool.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      const t = pool[i]; pool[i] = pool[j]; pool[j] = t;
    }
    stTool.verbRand = pool.slice(0, 10);
    stTool.verbGrp = 'RAND10';
    stTool.verbMask = true;
    stTool.verbRevealed.clear();
  }

  /* ----- 48 国际音标真人点读与听音辨音 ----- */
  const ipaList = () => (DATA && Array.isArray(DATA.ipa_phonemes)) ? DATA.ipa_phonemes : [];
  const ipaById = id => ipaList().find(x => x.id === +id) || ipaList()[0] || null;

  function ipaFiltered() {
    const all = ipaList();
    if (stTool.ipaGrp === 'VOW') return all.filter(x => x.cat.startsWith('v_'));
    if (stTool.ipaGrp === 'CON') return all.filter(x => x.cat.startsWith('c_'));
    return all;
  }

  function rollIpaQuiz(autoSpeak = true) {
    const pool = ipaFiltered().filter(x => x.id !== stTool.ipaQTarget);   // 不连着考同一个音
    if (pool.length < 4) return;
    const target = pool[Math.floor(Math.random() * pool.length)];
    const sameMajor = ipaList().filter(x => x.id !== target.id && x.cat[0] === target.cat[0]);
    const opts = [target.id];
    if (target.pair && sameMajor.some(x => x.id === target.pair)) opts.push(target.pair);
    const shuffled = sameMajor.slice().sort(() => Math.random() - 0.5);
    for (const cand of shuffled) {
      if (opts.length >= 4) break;
      if (!opts.includes(cand.id)) opts.push(cand.id);
    }
    opts.sort(() => Math.random() - 0.5);
    stTool.ipaQTarget = target.id;
    stTool.ipaQOpts = opts;
    stTool.ipaQPicked = 0;
    stTool.ipaCurId = target.id;
    if (autoSpeak) speakIpaSingle(target.id);
  }

  function renderIpaDetailHtml() {
    if (stTool.ipaQuiz) {
      if (!stTool.ipaQTarget || stTool.ipaQOpts.length < 4) rollIpaQuiz(false);
      const target = ipaById(stTool.ipaQTarget);
      const picked = stTool.ipaQPicked ? ipaById(stTool.ipaQPicked) : null;
      const answered = !!stTool.ipaQPicked;
      const isRight = answered && stTool.ipaQPicked === stTool.ipaQTarget;
      return `
        <div class="ipa-det-hd">
          <span class="ipa-badge">听音辨音自测</span>
          <span class="tl-prog num" style="margin-left:auto">答对 ${stTool.ipaQOk} / ${stTool.ipaQTot}${stTool.ipaQStreak >= 2 ? ` · 连对 ${stTool.ipaQStreak}` : ''}</span>
        </div>
        <div class="ipa-quiz-box">
          <div class="ipa-acts">
            <button type="button" class="ipa-play-btn" id="ipaQReplay">${ICO_SPK}<span>再听一遍目标音</span></button>
            ${answered && !isRight && target ? `<button type="button" class="ipa-play-btn sub" id="ipaQCompare">⇄ 对比 ${esc(picked.sym)} 与 ${esc(target.sym)}</button>` : ''}
            ${answered ? '<button type="button" class="ipa-play-btn sub" id="ipaQNext">下一题 →</button>' : ''}
          </div>
          <div class="ipa-q-opts" id="ipaQOpts">
            ${stTool.ipaQOpts.map(oid => {
              const o = ipaById(oid);
              if (!o) return '';
              let cls = '';
              if (answered) {
                if (oid === stTool.ipaQTarget) cls = ' ok';
                else if (oid === stTool.ipaQPicked) cls = ' bad';
              }
              return `<button type="button" class="ipa-q-opt${cls}" data-iqo="${oid}"><span>${esc(o.sym)}</span>${answered ? `<small>${esc(o.words[0][0])}</small>` : ''}</button>`;
            }).join('')}
          </div>
          <div class="ipa-q-msg">${!answered
            ? '仔细听真人发音，从上面 4 个易混音标中选出刚读的那一个'
            : (isRight
              ? `回答正确！${esc(target.sym)} · 代表词 ${esc(target.words[0][0])}（${esc(target.words[0][2])}）`
              : `刚才读的是 ${esc(target.sym)}（${esc(target.words[0][0])}），你选的是 ${esc(picked ? picked.sym : '')}，可点对比再听一次`)}</div>
        </div>`;
    }

    const cur = ipaById(stTool.ipaCurId);
    if (!cur) return '<div class="dc-empty">点任意音标听真人发音</div>';
    const pair = cur.pair ? ipaById(cur.pair) : null;
    return `
      <div class="ipa-det-hd">
        <div class="ipa-big">${esc(cur.sym)}</div>
        <span class="ipa-badge${cur.voice === 'vd' ? ' vd' : ''}">${esc(cur.tag)}</span>
      </div>
      <div class="ipa-acts" id="ipaDetActs">
        <button type="button" class="ipa-play-btn" data-ipaspk="${cur.id}">${ICO_SPK}<span>单音点读</span></button>
        <button type="button" class="ipa-play-btn sub" data-ipacombo="${cur.id}">${ICO_SPK}<span>音标+三词连读</span></button>
        ${pair ? `<button type="button" class="ipa-play-btn sub" data-ipapair="${cur.id},${pair.id}">⇄ 对比 ${esc(pair.sym)}</button>` : ''}
      </div>
      <div class="ipa-tip-box">
        <p>${esc(cur.tip)}</p>
        <div class="ipa-let">常见发音字母组合：<b>${esc(cur.letters)}</b></div>
      </div>
      <div class="tl-scroll" data-sk="ipadet">
        <div class="ipa-words">
          ${(cur.words || []).map(([w, ph, zh]) => `
            <div class="ipa-wrow">
              <b>${esc(w)}</b><i>${esc(ph)}</i><span>${esc(zh)}</span>
              <button type="button" class="ipa-wbtn" data-ipawtts="${esc(w)}">${ICO_SPK}<span>读词</span></button>
              <button type="button" class="ipa-wbtn" data-ipawjmp="${esc(w)}"><span>详解</span></button>
            </div>`).join('')}
        </div>
      </div>`;
  }

  function renderDictPane(opt) {
    const pane = $('tlDictPane');
    if (!pane || !DATA) return;
    const t = stTool.dictTab;
    const subBar = `
      <div class="tl-subbar" id="dcSubBar">
        <button type="button" class="tl-subpill${t === 'lookup' ? ' on' : ''}" data-dtab="lookup">快查词典</button>
        <button type="button" class="tl-subpill${t === 'ipa' ? ' on' : ''}" data-dtab="ipa">48音标点读</button>
        <button type="button" class="tl-subpill${t === 'verbs' ? ' on' : ''}" data-dtab="verbs">不规则动词 (${DATA.irregular_verbs.length})</button>
        <button type="button" class="tl-subpill${t === 'vocab' ? ' on' : ''}" data-dtab="vocab">我的生词本 (${stTool.vocab.length})</button>
      </div>`;

    if (t === 'lookup') {
      const rows = [
        ['q', 'w', 'e', 'r', 't', 'y', 'u', 'i', 'o', 'p'],
        ['a', 's', 'd', 'f', 'g', 'h', 'j', 'k', 'l'],
        ['CLR', 'z', 'x', 'c', 'v', 'b', 'n', 'm', 'BS'],
      ];
      const kbHtml = rows.map(r => `<div class="dc-kb-r">${r.map(k => {
        if (k === 'CLR') return '<button type="button" class="dc-k wide" data-dk="CLR">清空</button>';
        if (k === 'BS') return `<button type="button" class="dc-k wide" data-dk="BS" aria-label="退格">${ICO_BS}</button>`;
        return `<button type="button" class="dc-k" data-dk="${k}">${k}</button>`;
      }).join('')}</div>`).join('') +
        '<div class="dc-kb-r">' +
        '<button type="button" class="dc-k wide" data-dk="-">-</button>' +
        `<button type="button" class="dc-k wide" data-dk="&#39;" aria-label="撇号">${dcIme.zh ? '分词' : '&#39;'}</button>` +
        '<button type="button" class="dc-k sfx" data-dk="ing">-ing</button>' +
        '<button type="button" class="dc-k sfx" data-dk="ed">-ed</button>' +
        '<button type="button" class="dc-k sfx" data-dk="tion">-tion</button>' +
        (dcPinyin() ? `<button type="button" class="dc-k wide lang" data-dk="LANG" aria-label="中英文切换">${dcLangHtml()}</button>` : '') +
        `<button type="button" class="dc-k space" data-dk=" ">${dcIme.zh && dcIme.py ? '选定' : '空格'}</button>` +
        '<button type="button" class="dc-k wide" data-dk="HIDE">收起</button>' +
        '<button type="button" class="dc-k go" data-dk="GO">查词</button></div>';

      paint(pane, subBar + `
        <div class="dc-split${stTool.kbHide ? ' kb-hide' : ''}" id="dcSplit">
          <section class="tl-card dc-left">
            <div class="dc-inp-row">
              <div class="dc-inp-box" id="dcInpBox">
                ${ICO_SEARCH}
                <span class="dc-qtxt${stTool.q ? '' : ' ph'}" id="dcQTxt">${esc(stTool.q || dcPh())}</span>
                <button type="button" class="dc-clr-x" id="dcClrX" style="display:${stTool.q ? 'flex' : 'none'}" aria-label="清空输入">×</button>
              </div>
              <button type="button" class="dc-go-btn" id="dcGoBtn">查词</button>
            </div>
            <div class="dc-bank-bar" id="dcBankBar"></div>
            <div class="dc-sugs" id="dcSugs" data-sk="sugs"></div>
          </section>
          <section class="tl-card dc-right" id="dcDetail"></section>
          <section class="tl-card dc-kb-card${dcIme.zh ? ' zh' : ''}" id="dcKbCard">
            <div class="dc-pyc idle" id="dcPyc"><span class="dc-py" id="dcPy"><span></span></span><div class="dc-cands" id="dcCands"></div><button type="button" class="dc-pg" data-dpg="prev" aria-label="上一页">‹</button><button type="button" class="dc-pg" data-dpg="next" aria-label="下一页">›</button></div>
            <div class="dc-kb" id="dcKb">${kbHtml}</div>
            <button type="button" class="dc-kb-open" id="dcKbOpen">展开键盘输入单词</button>
          </section>
        </div>`, opt);
      renderDictBankBar();
      renderDictSugs();
      renderDictDetail();
      bindDictSubBar();
      fastTap($('dcKb'), '[data-dk]', el => applyDictKey(el.dataset.dk));
      fastTap($('dcPyc'), '[data-dpc],[data-dpg]', el => {
        if (el.disabled) return;
        if (el.dataset.dpg) pageDictPyc(el.dataset.dpg); else pickDictCand(+el.dataset.dpc);
      });
      drawDictPyc();
      if ($('dcKbOpen')) bindFastPress($('dcKbOpen'), () => setDictKbHidden(false));
      if ($('dcInpBox')) $('dcInpBox').addEventListener('pointerdown', e => {
        if (!e.target.closest('#dcClrX') && stTool.kbHide) setDictKbHidden(false);
      });
      if ($('dcGoBtn')) bindFastPress($('dcGoBtn'), () => applyDictKey('GO'));
      if ($('dcClrX')) bindFastPress($('dcClrX'), () => applyDictKey('CLR'));
      $('dcBankBar').addEventListener('pointerdown', e => {
        const bt = e.target.closest('[data-dbank]');
        if (bt) { e.preventDefault(); stTool.bankCat = bt.dataset.dbank; renderDictBankBar(); renderDictSugs(); return; }
        const clr = e.target.closest('#dcClrHist');
        if (clr) { e.preventDefault(); clearHist(); renderDictBankBar(); renderDictSugs(); toast('已清空查词记录'); }
      });
      $('dcSugs').addEventListener('click', e => {
        const b = e.target.closest('[data-dw]');
        if (b) selectDictWord(b.dataset.dw, false);
      });
      $('dcDetail').addEventListener('pointerdown', e => {
        const bb = e.target.closest('#dcBackBtn');
        if (bb && stTool.wordStack.length) {
          e.preventDefault();
          const prev = stTool.wordStack.pop();
          if (prev) {
            stTool.q = prev.w || '';
            const qt = $('dcQTxt');
            if (qt) { qt.textContent = stTool.q || dcPh(); qt.classList.toggle('ph', !stTool.q); dictTail(qt, false); }
            syncInpClearBtn();
            renderDictBankBar();
            setCurWord(prev, false);
            renderDictSugs();
          }
          return;
        }
        const tb = e.target.closest('[data-tts]');
        if (tb && stTool.curWord) { e.preventDefault(); speakWord(stTool.curWord.w, +tb.dataset.tts || 2, tb); return; }
        const sb = e.target.closest('#dcStarBtn');
        if (sb && stTool.curWord) { e.preventDefault(); toggleVocabWord(stTool.curWord); }
      });
      $('dcDetail').addEventListener('click', e => {
        if (e.target.closest('#dcMore')) { stTool.trFull = !stTool.trFull; renderDictDetail(); return; }
        const stts = e.target.closest('[data-stts]');
        if (stts) { speakWord(stts.dataset.stts, 3, stts); return; }
        const jmp = e.target.closest('[data-jump]');
        if (jmp && jmp.dataset.jump) { selectDictWord(jmp.dataset.jump, true); return; }
        const sw = e.target.closest('[data-sw]');
        if (sw && sw.dataset.sw) { selectDictWord(sw.dataset.sw, true); }
      });
      return;
    }

    if (t === 'ipa') {
      if (!ipaWarmed) {
        ipaWarmed = true;
        setTimeout(() => { fetch('/api/home/dict/ipa/1').catch(() => {}); fetch('/api/home/dict/ipa/2').catch(() => {}); }, 80);
      }
      const secs = [
        ['v_long', '长元音 (5) · 饱满拉长', false],
        ['v_short', '短元音 (7) · 短促有力', false],
        ['v_diph', '双元音 (8) · 前长后短自然滑动', false],
        ['c_pair', '清浊成对辅音 (20) · 蓝标清音送气 / 橙标浊音振声带', true],
        ['c_other', '其他辅音 (8) · 鼻音 / 摩擦 / 舌边 / 半元音', false],
      ].filter(([cat]) => stTool.ipaGrp === 'ALL' || (stTool.ipaGrp === 'VOW' ? cat.startsWith('v_') : cat.startsWith('c_')));

      const chartHtml = secs.map(([cat, title, isPair]) => {
        const items = ipaList().filter(x => x.cat === cat);
        return `<div class="ipa-sec">
          <div class="ipa-sec-hd"><span>${esc(title)}</span></div>
          <div class="ipa-grid${isPair ? ' pairs' : ''}">
            ${items.map(it => {
              const vTag = it.voice ? `<em>${it.voice === 'vl' ? '清' : '浊'}</em>` : '';
              return `<button type="button" class="ipa-cell${it.voice === 'vd' ? ' vd' : ''}${!stTool.ipaQuiz && stTool.ipaCurId === it.id ? ' on' : ''}" data-ipa="${it.id}">
                <div class="ipa-cell-top"><b>${esc(it.sym)}</b>${vTag}</div>
                <span>${esc(it.words[0][0])}</span>
              </button>`;
            }).join('')}
          </div>
        </div>`;
      }).join('');

      paint(pane, subBar + `
        <div class="ipa-split">
          <section class="tl-card ipa-left">
            <div class="tl-hrow" id="ipaTopBar">
              <span class="tl-seg" role="group" aria-label="音标分类">
                <button type="button" class="tl-seg-b${stTool.ipaGrp === 'ALL' ? ' on' : ''}" data-ipag="ALL">全部 48 音</button>
                <button type="button" class="tl-seg-b${stTool.ipaGrp === 'VOW' ? ' on' : ''}" data-ipag="VOW">元音 20</button>
                <button type="button" class="tl-seg-b${stTool.ipaGrp === 'CON' ? ' on' : ''}" data-ipag="CON">辅音 28</button>
              </span>
              <span class="tl-hrow-end">
                <button type="button" class="tl-tag${stTool.ipaQuiz ? ' on' : ''}" id="ipaQuizBtn">${stTool.ipaQuiz ? '退出自测' : '听音辨音自测'}</button>
              </span>
            </div>
            <div class="tl-scroll" id="ipaChart" data-sk="ipa">${chartHtml}</div>
          </section>
          <section class="tl-card ipa-right" id="ipaRight">${renderIpaDetailHtml()}</section>
        </div>`, opt);

      bindDictSubBar();
      fastTap($('ipaTopBar'), '[data-ipag]', el => {
        stTool.ipaGrp = el.dataset.ipag;
        const first = ipaFiltered()[0];
        if (first && !ipaFiltered().some(x => x.id === stTool.ipaCurId)) stTool.ipaCurId = first.id;
        if (stTool.ipaQuiz) rollIpaQuiz(true);
        renderDictPane({ keep: true });
      });
      if ($('ipaQuizBtn')) bindFastPress($('ipaQuizBtn'), () => {
        stTool.ipaQuiz = !stTool.ipaQuiz;
        if (stTool.ipaQuiz) rollIpaQuiz(true);
        else stopDictAudio();
        renderDictPane({ keep: true });
      });
      $('ipaChart').addEventListener('click', e => {
        const cell = e.target.closest('[data-ipa]');
        if (!cell) return;
        const id = +cell.dataset.ipa;
        if (stTool.ipaQuiz) {
          stTool.ipaQuiz = false;
          stTool.ipaCurId = id;
          renderDictPane({ keep: true });
        } else {
          stTool.ipaCurId = id;
          $('ipaChart').querySelectorAll('.ipa-cell.on').forEach(b => b.classList.toggle('on', b === cell));
          const right = $('ipaRight');
          if (right) right.innerHTML = renderIpaDetailHtml();
        }
        speakIpaSingle(id);
      });
      $('ipaRight').addEventListener('click', e => {
        const spk = e.target.closest('[data-ipaspk]');
        if (spk) { speakIpaSingle(+spk.dataset.ipaspk, spk); return; }
        const cmb = e.target.closest('[data-ipacombo]');
        if (cmb) { speakIpaCombo(ipaById(+cmb.dataset.ipacombo), cmb); return; }
        const pr = e.target.closest('[data-ipapair]');
        if (pr) {
          const [a, b] = pr.dataset.ipapair.split(',').map(Number);
          speakIpaPair(a, b, pr);
          return;
        }
        const wt = e.target.closest('[data-ipawtts]');
        if (wt) { speakWord(wt.dataset.ipawtts, 1, wt); return; }
        const wj = e.target.closest('[data-ipawjmp]');
        if (wj) {
          stTool.dictTab = 'lookup';
          stTool.q = wj.dataset.ipawjmp;
          renderDictPane();
          selectDictWord(wj.dataset.ipawjmp, true);
          return;
        }
        if (e.target.closest('#ipaQReplay')) { speakIpaSingle(stTool.ipaQTarget, $('ipaQReplay')); return; }
        if (e.target.closest('#ipaQCompare')) { speakIpaPair(stTool.ipaQPicked, stTool.ipaQTarget, $('ipaQCompare')); return; }
        if (e.target.closest('#ipaQNext')) { rollIpaQuiz(true); renderDictPane({ keep: true }); return; }
        const optBtn = e.target.closest('[data-iqo]');
        if (optBtn) {
          const oid = +optBtn.dataset.iqo;
          if (!stTool.ipaQPicked) {
            stTool.ipaQPicked = oid;
            stTool.ipaQTot++;
            if (oid === stTool.ipaQTarget) { stTool.ipaQOk++; stTool.ipaQStreak++; }
            else stTool.ipaQStreak = 0;
            renderDictPane({ keep: true });
            speakIpaSingle(oid);
          } else {
            speakIpaSingle(oid);
          }
        }
      });
      return;
    }

    if (t === 'verbs') {
      const grps = [
        ['ALL', '全部'],
        ['RAND10', '随机抽查10词'],
        ['CONF', '易混必考辨析'],
        ['AAA', 'AAA 不变'],
        ['ABA', 'ABA 首尾同'],
        ['ABB', 'ABB 过去同'],
        ['ABC', 'ABC 全变'],
      ];
      let bodyHtml = '', prog = '';
      if (stTool.verbGrp === 'CONF') {
        bodyHtml = `<div class="iv-conf-grid">${DATA.confusing_verbs.map(c => `<div class="iv-conf-card"><h4><span>${esc(c.title)}</span><em>必辨</em></h4>${c.rows.map(r => `<p>• ${esc(r)}</p>`).join('')}</div>`).join('')}</div>`;
      } else {
        if (stTool.verbGrp === 'RAND10' && !stTool.verbRand.length) rollRandomVerbs();
        const list = stTool.verbGrp === 'RAND10'
          ? stTool.verbRand
          : DATA.irregular_verbs.filter(x => stTool.verbGrp === 'ALL' || x.grp === stTool.verbGrp);
        const cell = (x, f) => {
          const key = `${x.v}|${f}`;
          if (stTool.verbMask && !stTool.verbRevealed.has(key)) return `<button type="button" class="iv-mask" data-ivrev="${esc(key)}">点开核对</button>`;
          return `<span class="iv-f">${esc(x[f])}</span>`;
        };
        if (stTool.verbMask) {
          const n = list.reduce((s, x) => s + (stTool.verbRevealed.has(`${x.v}|pt`) ? 1 : 0) + (stTool.verbRevealed.has(`${x.v}|pp`) ? 1 : 0), 0);
          prog = `<span class="tl-prog num">已翻开 ${n} / ${list.length * 2}</span>`;
        }
        bodyHtml = `<div class="iv-table">
          <div class="iv-row hd"><span>原形（点词查用法）</span><span>过去式 (did)</span><span>过去分词 (done)</span><span>词义与高考/中考易错点</span><span>连读</span></div>
          ${list.map(x => `<div class="iv-row" data-iv="${esc(x.v)}">
              <button type="button" class="iv-v" data-ivjump="${esc(x.v.split(' ')[0])}">${esc(x.v)}</button>
              ${cell(x, 'pt')}${cell(x, 'pp')}
              <div class="iv-zh"><span>[${esc(x.grp)}] ${esc(x.zh)}</span>${x.warn ? `<small>${esc(x.warn)}</small>` : ''}</div>
              <button type="button" class="iv-spk" data-ivspk="${esc(x.v)}" aria-label="三态连读">${ICO_SPK}</button>
            </div>`).join('')}
        </div>`;
      }
      paint(pane, subBar + `
        <section class="tl-card tl-fill">
          <div class="tl-hrow" id="ivFilterBar">
            ${grps.map(([g, n]) => `<button type="button" class="tl-tag${stTool.verbGrp === g ? ' on' : ''}" data-ivg="${g}">${n}</button>`).join('')}
            ${stTool.verbGrp !== 'CONF' ? `<span class="tl-hrow-end">${prog}${stTool.verbGrp === 'RAND10' ? '<button type="button" class="tl-tag" id="ivReshuffle">换一批</button>' : ''}${stTool.verbMask && stTool.verbRevealed.size ? '<button type="button" class="tl-tag" id="ivResetMask">重新遮住</button>' : ''}<button type="button" class="tl-tag${stTool.verbMask ? ' on' : ''}" id="ivMaskBtn">${stTool.verbMask ? '退出自测' : '遮住变形自测'}</button></span>` : ''}
          </div>
          <div class="tl-scroll" id="ivListWrap" data-sk="iv">${bodyHtml}</div>
        </section>`, opt);
      bindDictSubBar();
      fastTap($('ivFilterBar'), '[data-ivg]', el => {
        const g = el.dataset.ivg;
        if (g === 'RAND10') rollRandomVerbs();
        else { stTool.verbGrp = g; stTool.verbRevealed.clear(); }
        renderDictPane();
      });
      if ($('ivReshuffle')) bindFastPress($('ivReshuffle'), () => { rollRandomVerbs(); renderDictPane(); });
      if ($('ivResetMask')) bindFastPress($('ivResetMask'), () => { stTool.verbRevealed.clear(); renderDictPane({ keep: true }); });
      if ($('ivMaskBtn')) bindFastPress($('ivMaskBtn'), () => { stTool.verbMask = !stTool.verbMask; stTool.verbRevealed.clear(); renderDictPane({ keep: true }); });
      $('ivListWrap').addEventListener('click', e => {
        const spk = e.target.closest('[data-ivspk]');
        if (spk) {
          const iv = DATA.irregular_verbs.find(x => x.v === spk.dataset.ivspk);
          if (iv) speakVerbThree(iv, spk);
          return;
        }
        const jmp = e.target.closest('[data-ivjump]');
        if (jmp) {
          stTool.dictTab = 'lookup';
          stTool.q = jmp.dataset.ivjump;
          renderDictPane();
          selectDictWord(jmp.dataset.ivjump, true);
          return;
        }
        const rev = e.target.closest('[data-ivrev]');
        if (rev) {
          const key = rev.dataset.ivrev, cut = key.lastIndexOf('|');
          const v = key.slice(0, cut), f = key.slice(cut + 1);
          const hadAny = stTool.verbRevealed.size > 0;
          stTool.verbRevealed.add(key);
          const iv = DATA.irregular_verbs.find(x => x.v === v);
          if (iv && (f === 'pt' || f === 'pp')) {
            speakForms(verbForms(iv, f));
            if (!hadAny) {
              renderDictPane({ keep: true });
            } else {
              const sp = document.createElement('span');
              sp.className = 'iv-f';
              sp.textContent = iv[f];
              rev.replaceWith(sp);
              const progEl = document.querySelector('#ivFilterBar .tl-prog');
              if (progEl) {
                const listNow = stTool.verbGrp === 'RAND10' ? stTool.verbRand : DATA.irregular_verbs.filter(x => stTool.verbGrp === 'ALL' || x.grp === stTool.verbGrp);
                const cnt = listNow.reduce((s, x) => s + (stTool.verbRevealed.has(`${x.v}|pt`) ? 1 : 0) + (stTool.verbRevealed.has(`${x.v}|pp`) ? 1 : 0), 0);
                progEl.textContent = `已翻开 ${cnt} / ${listNow.length * 2}`;
              }
            }
          } else {
            renderDictPane({ keep: true });
          }
        }
      });
      return;
    }

    // 生词本（支持：全部显示 | 看英想中 | 看中想英）
    const vc = stTool.vocab;
    let vprog = '';
    if (vc.length && stTool.vcMode !== 'all') vprog = `<span class="tl-prog num">已翻开 ${vc.filter(it => stTool.vcRev.has(it.w)).length} / ${vc.length}</span>`;
    paint(pane, subBar + `
      <section class="tl-card tl-fill">
        <div class="tl-hrow" id="vcModeBar">
          <span class="tl-hint">${vc.length ? (stTool.vcMode === 'all' ? '点卡片看详细例句与派生词' : '自测中：点卡片先核对答案，再点可看详解') : '查词时点「加入生词」就会收到这里'}</span>
          ${vc.length ? `<span class="tl-hrow-end">${vprog}${vc.length >= 2 ? '<button type="button" class="tl-tag" id="vcShuffle">随机乱序</button>' : ''}${stTool.vcMode !== 'all' && stTool.vcRev.size ? '<button type="button" class="tl-tag" id="vcResetRev">重新遮住</button>' : ''}
            <span class="tl-seg" role="group" aria-label="背诵方式"><button type="button" class="tl-seg-b${stTool.vcMode === 'all' ? ' on' : ''}" data-vcm="all">显示全部</button><button type="button" class="tl-seg-b${stTool.vcMode === 'mask_zh' ? ' on' : ''}" data-vcm="mask_zh">看英想中</button><button type="button" class="tl-seg-b${stTool.vcMode === 'mask_en' ? ' on' : ''}" data-vcm="mask_en">看中默拼</button></span>
          </span>` : ''}
        </div>
        <div class="tl-scroll" id="vcList" data-sk="vc">
          ${vc.length ? `<div class="vc-grid">${vc.map(it => {
            const rev = stTool.vcRev.has(it.w);
            const hideZh = stTool.vcMode === 'mask_zh' && !rev;
            const hideEn = stTool.vcMode === 'mask_en' && !rev;
            return `<div class="vc-item" data-vcw="${esc(it.w)}">
              <div class="vc-hd">
                ${hideEn ? `<button type="button" class="vc-blank" data-vcrev="${esc(it.w)}">点开核对单词拼写</button>` : `<b>${esc(it.w)}</b><span>${esc(it.ph || '')}</span>`}
                <button type="button" class="vc-btn" data-vctts="${esc(it.w)}">${ICO_SPK}<span>发音</span></button>
                <button type="button" class="vc-btn" data-vcdel="${esc(it.w)}">移除</button>
              </div>
              ${hideZh ? `<button type="button" class="vc-blank" data-vcrev="${esc(it.w)}">点开看中文释义</button>` : `<div class="vc-m">${esc(it.m || '点卡片看详细释义')}</div>`}
            </div>`;
          }).join('')}</div>`
          : '<div class="tl-empty">生词本还是空的<br>在「快查词典」查完单词，点右上角「加入生词」就能收藏自测</div>'}
        </div>
      </section>`, opt);
    bindDictSubBar();
    fastTap($('vcModeBar'), '[data-vcm]', el => { stTool.vcMode = el.dataset.vcm; stTool.vcRev.clear(); renderDictPane({ keep: true }); });
    if ($('vcShuffle')) bindFastPress($('vcShuffle'), () => {
      for (let i = stTool.vocab.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1));
        const t2 = stTool.vocab[i]; stTool.vocab[i] = stTool.vocab[j]; stTool.vocab[j] = t2;
      }
      stTool.vcRev.clear();
      renderDictPane();
    });
    if ($('vcResetRev')) bindFastPress($('vcResetRev'), () => { stTool.vcRev.clear(); renderDictPane({ keep: true }); });
    let vocabDelBusy = false;
    $('vcList').addEventListener('click', async e => {
      const tb = e.target.closest('[data-vctts]');
      if (tb) { speakWord(tb.dataset.vctts, 2, tb); return; }
      const db = e.target.closest('[data-vcdel]');
      if (db) {
        if (vocabDelBusy) return;
        if (!db.classList.contains('arm')) {
          db.classList.add('arm'); db.textContent = '确认移除';
          clearTimeout(db._armT);
          db._armT = setTimeout(() => { if (db.isConnected) { db.classList.remove('arm'); db.textContent = '移除'; } }, 3000);
          return;
        }
        clearTimeout(db._armT);
        vocabDelBusy = true;
        try {
          const w = db.dataset.vcdel;
          const j = await api('/api/home/vocab', { action: 'remove', w }).catch(() => null);
          tlGetEtags.delete('/api/home/vocab');
          if (j && Array.isArray(j.items)) { stTool.vocab = j.items; stTool.vcRev.delete(w); toast(`已移出生词本：${w}`); renderDictPane({ keep: true }); }
          else toast('移除失败');
        } finally { vocabDelBusy = false; }
        return;
      }
      const rb = e.target.closest('[data-vcrev]');
      if (rb) {
        const w = rb.dataset.vcrev;
        stTool.vcRev.add(w);
        if (stTool.vcMode === 'mask_en') speakWord(w, 2);
        renderDictPane({ keep: true });
        return;
      }
      const card = e.target.closest('[data-vcw]');
      if (card) {
        const w = card.dataset.vcw;
        if (stTool.vcMode !== 'all' && !stTool.vcRev.has(w)) {
          stTool.vcRev.add(w);
          if (stTool.vcMode === 'mask_en') speakWord(w, 2);
          renderDictPane({ keep: true });
          return;
        }
        stTool.dictTab = 'lookup'; stTool.q = w; renderDictPane(); selectDictWord(w, true);
      }
    });
  }

  function bindDictSubBar() {
    fastTap($('dcSubBar'), '[data-dtab]', el => {
      if (dcIme.py) setDictPy('');
      stopDictAudio();
      stTool.dictTab = el.dataset.dtab;
      renderDictPane();
    });
  }

  /* ==================== 2. 双孩课程表（上下午分界 · 学科辨识色 · 侧栏排课） ==================== */
  const DOW_ZH = ['', '周一', '周二', '周三', '周四', '周五', '周六', '周日'];
  const SUBJ_BRUSHES = [
    '语文', '数学', '英语', '科学',
    '物理', '化学', '道法', '历史',
    '地理', '生物', '体育', '足球',
    '网球', '音乐', '美术', '信息',
    '阅读', '写字', '书法', '编程',
    '班会', '自习',
  ];

  function subjCatCls(s) {
    if (!s) return ' empty';
    if (/语文|阅读|写字|作文|古诗/.test(s)) return ' s-cn';
    if (/数学|奥数|思维/.test(s)) return ' s-ma';
    if (/英语|外教|口语/.test(s)) return ' s-en';
    if (/物理|化学|生物|科学|信息|编程|创客|实验/.test(s)) return ' s-sci';
    if (/体育|篮球|足球|网球|羽毛球|乒乓球|游泳|武术|舞蹈|音乐|美术|画画|书法|手工|社团/.test(s)) return ' s-art';
    if (/自习|班会|托管|晚托|晨读/.test(s)) return ' s-self';
    return '';
  }

  function detectGearHints(subjs) {
    const joined = subjs.join(' ');
    const hints = [];
    if (/足球/.test(joined)) hints.push('有足球课·穿球鞋');
    if (/网球/.test(joined)) hints.push('有网球课·带球拍运动鞋');
    if (/体育|篮球|田径|武术|跳绳/.test(joined)) hints.push('有体育课·穿运动鞋');
    if (/舞蹈|形体/.test(joined)) hints.push('有舞蹈课·练功鞋');
    if (/美术|画画|水彩|手工/.test(joined)) hints.push('有美术课·带画具');
    if (/书法/.test(joined)) hints.push('有书法课·笔墨');
    if (/游泳/.test(joined)) hints.push('有游泳课·泳具');
    return hints.slice(0, 2);
  }

  // 2026-12-23 Claude r108：下一个上课的日子。放假的跳过去（以前放假前一天还写「明日共 7 节课」），
  // 调休上班的周末上哪天的课由学校定，只提醒一句
  function computeSchedDays(kid) {
    const now = new Date(), data = stTool.schedData || {}, off = data.off || {}, work = data.work || [];
    const at = n => new Date(now.getFullYear(), now.getMonth(), now.getDate() + n);
    const isoOf = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    const todayDow = now.getDay() || 7, tmrIso = isoOf(at(1));
    const satHasClass = !!(kid.has_sat && (kid.grid['6'] || []).slice(0, kid.periods).some(Boolean));
    const days = { todayDow, todayOff: isoOf(now) in off, tmrDow: 1, tmrLabel: '下周一', note: '' };
    if (tmrIso in off) days.note = `明天${off[tmrIso] || ''}放假`;
    else if (work.includes(tmrIso)) days.note = '明天调休上课·看学校通知';
    for (let i = 1; i <= 32; i++) {
      const d = at(i), dow = d.getDay() || 7;
      if (dow === 7 || (dow === 6 && !satHasClass) || isoOf(d) in off) continue;
      days.tmrDow = dow;
      days.tmrLabel = i === 1 ? '明日' : (dow === 1 && i <= 3 && !days.todayOff && !days.note ? '下周一' : `${d.getMonth() + 1}月${d.getDate()}日`);
      break;
    }
    return days;
  }

  // 课名长的换小一号字：4 个字 20px，5 个字以上 18px 排两行，不挤出格子（画格子和点格子就地更新都用它）
  function schedLenCls(v) {
    const n = Array.from(String(v || '')).length;
    return n >= 5 ? ' sc-l5' : (n === 4 ? ' sc-l4' : '');
  }

  // 两个孩子课表里用过、又不在常用画笔里的课名（当前孩子的在前），排课时留作画笔
  function schedCustomSubjects(kid, kids) {
    const out = [];
    for (const k of [kid].concat((kids || []).filter(x => x !== kid))) {
      for (const d of (k.has_sat ? ['1', '2', '3', '4', '5', '6'] : ['1', '2', '3', '4', '5'])) {
        for (const v of (k.grid[d] || []).slice(0, k.periods)) {
          const s = String(v || '').trim();
          if (s && !SUBJ_BRUSHES.includes(s) && !out.includes(s)) out.push(s);
        }
      }
    }
    return out;
  }

  // 屏幕键盘的拼音词库记住自定义课名，下次打字直接出
  function kbLearnWords(words) {
    const k = window.ThinkSmartKeyboard;
    if (words && words.length && k && k.pinyin && typeof k.pinyin.addWords === 'function') k.pinyin.addWords(words);
  }

  async function saveSchedAction(payload, keepScroll = true, rerender = true) {
    const targetKid = stTool.scKid === 'kid2' ? 'kid2' : 'kid1';
    const seq = ++schedSaveSeq;
    const url = '/api/home/schedules';
    ++schedReadSeq;
    schedLoading = null;
    tlGetEtags.delete(url);
    // Paint each tap immediately, but never let an earlier write overtake a later one.
    const body = { ...payload, kid: targetKid };
    const pending = schedWriting || Promise.resolve();
    const request = pending.then(() => api(url, body));
    schedWriting = request.catch(() => {});
    try {
      const j = await request;
      if (!j?.ok || !Array.isArray(j.kids)) throw new Error('schedule');
      if (seq !== schedSaveSeq) return true;
      const changed = takeSchedules(j);
      if ((rerender || changed) && tlOpen() && $('toolPage').dataset.tool === 'sched') renderSchedPane({ keep: keepScroll });
      return true;
    } catch (e) {
      toast('这一下没存上，课表没有改，请再试一次');
      return false;
    } finally {
      if (seq === schedSaveSeq) schedWriting = null;
    }
  }

  // 称呼、节数、周六：先在屏上变，再存；没存上就读回原来的
  function patchSchedKid(kid, patch, okMsg) {
    disarmClear();
    const target = stTool.schedData.kids.find(k => k.id === kid.id) || kid;
    const before = { ...target };
    const draft = schedDrafts.get(kid.id);
    Object.assign(target, patch);
    renderSchedPane({ keep: true });
    saveSchedAction(Object.assign({ action: 'update_kid' }, patch), true, false).then(ok => {
      if (ok) { if (okMsg) toast(okMsg); return; }
      if (patch.name && target.name === patch.name && draft && draft.name === undefined) draft.name = patch.name;
      for (const key of Object.keys(patch)) if (target[key] === patch[key]) target[key] = before[key];
      if (schedWriting) return;
      ensureSchedules(true).then(() => { if (tlOpen() && $('toolPage').dataset.tool === 'sched') renderSchedPane({ keep: true }); });
    });
  }

  function buildKidTableHtml(kid, days, editable) {
    const cols = kid.has_sat ? [1, 2, 3, 4, 5, 6] : [1, 2, 3, 4, 5];
    const am = Math.min(Math.max(3, Number(kid.am_periods) || 4), kid.periods - 1);
    let html = `<div class="sc-row hd" style="--sc-cols:${cols.length}">
      <div class="sc-pno">节次</div>
      ${cols.map(d => {
        const isTmr = d === days.tmrDow;
        const isToday = d === days.todayDow;
        const badge = isTmr ? `<em>${esc(days.tmrLabel)}</em>` : (isToday ? `<em>${days.todayOff ? '放假' : '今日'}</em>` : '');
        return `<div class="sc-dh${isTmr ? ' tmr' : ''}${isToday ? ' today' : ''}"><span>${DOW_ZH[d]}</span>${badge}</div>`;
      }).join('')}
    </div>`;

    for (let p = 0; p < kid.periods; p++) {
      if (p === am) {
        html += `<div class="sc-noon-bar"><span>上午 ${am} 节</span><i></i><span>午休 · 下午课程</span><i></i></div>`;
      }
      const isPm = p >= am;
      const pTag = p >= 8 ? '晚间' : `第${p + 1}节`;
      html += `<div class="sc-row per" style="--sc-cols:${cols.length}">
        <div class="sc-pno num${isPm ? ' pm' : ''}"><b>${pTag}</b></div>
        ${cols.map(d => {
          const val = String((kid.grid[String(d)] || [])[p] || '').trim();
          const isTmr = d === days.tmrDow;
          const catCls = subjCatCls(val);
          return `<button type="button" class="sc-cell${catCls}${schedLenCls(val)}${isTmr ? ' tmr' : ''}${editable ? ' editable' : ''}" data-sccell="${d},${p}">${esc(val || (editable ? '+ 点填' : '—'))}</button>`;
        }).join('')}
      </div>`;
    }
    return html;
  }

  function renderSchedPane(opt) {
    const pane = $('tlSchedPane');
    if (!pane || !stTool.schedData) return;
    const kids = stTool.schedData.kids;
    const kIdx = stTool.scKid === 'kid2' ? 1 : 0;
    const kid = kids[kIdx] || kids[0];
    schedDrawnDay = new Date().toDateString();

    const subBarHtml = `
      <div class="tl-subbar" id="scSubBar">
        <button type="button" class="tl-subpill${kIdx === 0 ? ' sc-on' : ''}" data-sckid="kid1">${esc(kids[0].name)}课表</button>
        <button type="button" class="tl-subpill${kIdx === 1 ? ' sc-on' : ''}" data-sckid="kid2">${esc(kids[1].name)}课表</button>
        <button type="button" class="tl-subpill${stTool.scEdit ? ' sc-on' : ''}" id="scEditToggle">${stTool.scEdit ? '✓ 完成排课' : '编辑排课'}</button>
      </div>`;

    const days = computeSchedDays(kid);
    const am = Math.min(Math.max(3, Number(kid.am_periods) || 4), kid.periods - 1);
    const tmrTitle = days.tmrLabel.includes('周') ? days.tmrLabel : `${days.tmrLabel}·${DOW_ZH[days.tmrDow]}`;
    const tmrSubjs = (kid.grid[String(days.tmrDow)] || []).slice(0, kid.periods).map(x => String(x || '').trim()).filter(Boolean);
    // 没填过的是出厂示例：说清楚，不报「共几节课」，也不提醒带东西
    const isSample = kid.sample === 'all';
    const tags = isSample ? [] : [days.note, kid.sample === 'most' ? '多数格子还是示例' : ''].filter(Boolean).concat(detectGearHints(tmrSubjs)).slice(0, 2);
    const gearHtml = tags.map(g => `<span class="sc-gear-tag">${esc(g)}</span>`).join('');
    const sumTxt = isSample
      ? `下面是示例，不是${kid.name}的课。点「编辑排课」换成真的`
      : (tmrSubjs.length
        ? `${kid.name}共 ${tmrSubjs.length} 节课：${tmrSubjs.join(' · ')}`   // 哪一天左边的绿牌子写了，这里不再重复
        : `${kid.name}这天还没填课，点右上角「编辑排课」就能填`);

    if (!stTool.scEdit) {
      paint(pane, subBarHtml + `
        <section class="tl-card sc-card-fit">
          <div class="sc-sum-bar">
            <span class="sc-sum-pill">${esc(isSample ? '示例课表' : tmrTitle)}</span>
            <span class="sc-sum-txt">${esc(sumTxt)}</span>
            ${gearHtml ? `<span class="sc-gear-tags">${gearHtml}</span>` : ''}
          </div>
          <div class="sc-tbl-wrap" id="scTblWrap" data-sk="sctbl">${buildKidTableHtml(kid, days, false)}</div>
        </section>`, opt);

      fastTap($('scSubBar'), '[data-sckid]', el => {
        stTool.scKid = el.dataset.sckid;
        renderSchedPane();
      });
      if ($('scEditToggle')) bindFastPress($('scEditToggle'), () => {
        stTool.scEdit = true;
        stTool.scClrArm = false;
        renderSchedPane({ keep: true });
      });
      $('scTblWrap').addEventListener('click', e => {
        if (e.target.closest('[data-sccell]')) toast('点右上角「编辑排课」可修改课程');
      });
      return;
    }

    if (!schedDrafts.has(kid.id)) schedDrafts.set(kid.id, {});
    const draft = schedDrafts.get(kid.id);
    const isCustomBrush = Boolean(stTool.scBrush && !SUBJ_BRUSHES.includes(stTool.scBrush));
    const extraBrushes = schedCustomSubjects(kid, kids);
    if (isCustomBrush && !extraBrushes.includes(stTool.scBrush)) extraBrushes.unshift(stTool.scBrush);
    const extras = extraBrushes.slice(0, 5);
    kbLearnWords(extras);
    paint(pane, subBarHtml + `
      <div class="sc-edit-split">
        <section class="tl-card sc-card-fit sc-main-card">
          <div class="tl-hrow">
            <span class="sc-top-hint">${isSample ? '现在还是示例，先点「清空整张课表」再填' : `正在排「${esc(kid.name)}」课表`} · 当前画笔：「${esc(stTool.scBrush || '橡皮擦')}」（点格子填入，再点同科清空）</span>
          </div>
          <div class="sc-tbl-wrap" id="scTblWrap" data-sk="sctbl">${buildKidTableHtml(kid, days, true)}</div>
        </section>
        <aside class="tl-card sc-pal-card" id="scEditBox">
          <div class="sc-pal-lbl"><span>孩子称呼与节数</span></div>
          <div class="sc-edit-row">
            <input type="text" class="sc-inp" id="scNameInp" maxlength="10" data-kb-lang="zh" enterkeyhint="done" value="${esc(draft.name ?? kid.name)}" placeholder="孩子称呼">
            <button type="button" class="tl-tag sc-on" id="scSaveName">保存</button>
          </div>
          <div class="sc-edit-row">
            <span class="sc-step"><button type="button" class="sc-step-b" id="scPerMinus" aria-label="减少总节数">−</button><span class="num">共${kid.periods}节</span><button type="button" class="sc-step-b" id="scPerPlus" aria-label="增加总节数">+</button></span>
            <span class="sc-step"><button type="button" class="sc-step-b" id="scAmMinus" aria-label="减少上午节数">−</button><span class="num">上午${am}</span><button type="button" class="sc-step-b" id="scAmPlus" aria-label="增加上午节数">+</button></span>
            <button type="button" class="tl-tag${kid.has_sat ? ' sc-on' : ''}" id="scSatBtn" style="margin-left:auto">${kid.has_sat ? '周六 ✓' : '+周六'}</button>
          </div>
          <div class="sc-pal-lbl"><span>点选科目画笔，再点课表格子填入</span></div>
          <div class="sc-edit-row">
            <input type="text" class="sc-inp" id="scCustomInp" maxlength="6" data-kb-lang="zh" enterkeyhint="done" value="${esc(draft.subject ?? (isCustomBrush ? stTool.scBrush : ''))}" placeholder="自定义课名（如舞蹈/晚托）">
            <button type="button" class="tl-tag" id="scCustomBtn">用作画笔</button>
          </div>
          <div class="sc-brushes" id="scBrushes">
            ${SUBJ_BRUSHES.map(b => `<button type="button" class="sc-brush${stTool.scBrush === b ? ' on' : ''}" data-scb="${esc(b)}">${esc(b)}</button>`).join('')}
            <button type="button" class="sc-brush clr${extras.length ? ' one' : ''}${stTool.scBrush === '' ? ' on' : ''}" data-scb="">橡皮清空</button>
            ${extras.map(b => `<button type="button" class="sc-brush mine${Array.from(b).length >= 5 ? ' sc-l5' : ''}${stTool.scBrush === b ? ' on' : ''}" data-scb="${esc(b)}">${esc(b)}</button>`).join('')}
          </div>
          <div class="sc-pal-foot">
            <button type="button" class="sc-pal-btn${stTool.scClrArm ? ' arm' : ''}" id="scClearGrid">${stTool.scClrArm ? '再点确认清空' : '清空整张课表'}</button>
            <button type="button" class="sc-pal-btn pri" id="scDoneBtn">✓ 完成排课</button>
          </div>
        </aside>
      </div>`, opt);

    fastTap($('scSubBar'), '[data-sckid]', el => {
      disarmClear();
      stTool.scKid = el.dataset.sckid;
      renderSchedPane();
    });
    const exitEdit = () => { disarmClear(); stTool.scEdit = false; renderSchedPane({ keep: true }); };
    if ($('scEditToggle')) bindFastPress($('scEditToggle'), exitEdit);
    if ($('scDoneBtn')) bindFastPress($('scDoneBtn'), exitEdit);

    $('scNameInp').oninput = e => { disarmClear(); draft.name = e.target.value; };
    $('scCustomInp').oninput = e => { disarmClear(); draft.subject = e.target.value; };
    if ($('scSaveName')) $('scSaveName').addEventListener('click', () => {
      const v = ($('scNameInp') && $('scNameInp').value || '').trim();
      if (!v) { toast('请输入孩子称呼'); return; }
      delete draft.name;
      patchSchedKid(kid, { name: v }, `已保存称呼：${v}`);
    });
    const enterTo = (inp, btn) => { if ($(inp) && $(btn)) $(inp).addEventListener('keydown', e => { if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); $(btn).click(); } }); };
    enterTo('scNameInp', 'scSaveName');
    enterTo('scCustomInp', 'scCustomBtn');
    if ($('scCustomBtn')) $('scCustomBtn').addEventListener('click', () => {
      const v = ($('scCustomInp') && $('scCustomInp').value || '').trim().slice(0, 6);
      if (!v) { toast('请先输入自定义课名'); return; }
      delete draft.subject;
      disarmClear();
      stTool.scBrush = v;
      renderSchedPane({ keep: true });
      toast(`当前画笔已切换为「${v}」`);
    });
    $('scEditBox').addEventListener('click', e => {
      const br = e.target.closest('[data-scb]');
      if (br) { disarmClear(); stTool.scBrush = br.dataset.scb; renderSchedPane({ keep: true }); }
    });
    if ($('scPerMinus')) bindFastPress($('scPerMinus'), () => {
      if (kid.periods > 5) patchSchedKid(kid, { periods: kid.periods - 1, am_periods: Math.min(am, kid.periods - 2) });
    });
    if ($('scPerPlus')) bindFastPress($('scPerPlus'), () => {
      if (kid.periods < 9) patchSchedKid(kid, { periods: kid.periods + 1 });
    });
    if ($('scAmMinus')) bindFastPress($('scAmMinus'), () => {
      if (am > 3) patchSchedKid(kid, { am_periods: am - 1 });
    });
    if ($('scAmPlus')) bindFastPress($('scAmPlus'), () => {
      if (am < Math.min(5, kid.periods - 1)) patchSchedKid(kid, { am_periods: am + 1 });
    });
    if ($('scSatBtn')) bindFastPress($('scSatBtn'), () => {
      patchSchedKid(kid, { has_sat: !kid.has_sat });
    });
    if ($('scClearGrid')) $('scClearGrid').addEventListener('click', () => {
      if (!stTool.scClrArm) {
        clearTimeout(clearTimer);
        stTool.scClrArm = true;
        $('scClearGrid').classList.add('arm');
        $('scClearGrid').textContent = '再点确认清空';
        clearTimer = setTimeout(disarmClear, 3800);
        return;
      }
      disarmClear();
      const live = stTool.schedData.kids.find(k => k.id === kid.id);
      if (!live) return;
      const previous = live.grid;
      live.grid = Object.fromEntries(Object.keys(previous).map(day => [day, Array(9).fill('')]));
      renderSchedPane({ keep: true });
      saveSchedAction({ action: 'clear_grid' }).then(ok => {
        if (ok) return toast(`已清空${kid.name}的课表，选一门课再点格子填`);
        if (!schedWriting) {
          live.grid = previous;
          ensureSchedules(true).then(() => { if (tlOpen() && $('toolPage').dataset.tool === 'sched') renderSchedPane({ keep: true }); });
        }
      });
    });

    $('scTblWrap').addEventListener('click', e => {
      const cell = e.target.closest('[data-sccell]');
      if (!cell) return;
      disarmClear();
      const liveKids = stTool.schedData && stTool.schedData.kids;
      const liveKid = (liveKids && (liveKids[stTool.scKid === 'kid2' ? 1 : 0] || liveKids[0])) || kid;
      const [dStr, pStr] = cell.dataset.sccell.split(',');
      const p = +pStr;
      const curVal = String((liveKid.grid[dStr] || [])[p] || '').trim();
      const nextVal = (stTool.scBrush && curVal === stTool.scBrush) ? '' : stTool.scBrush;
      if (!Array.isArray(liveKid.grid[dStr])) liveKid.grid[dStr] = Array(9).fill('');
      liveKid.grid[dStr][p] = nextVal;
      const isTmr = +dStr === days.tmrDow;
      const paintCell = val => {
        cell.className = `sc-cell${subjCatCls(val)}${schedLenCls(val)}${isTmr ? ' tmr' : ''} editable`;
        cell.textContent = val || '+ 点填';
      };
      paintCell(nextVal);
      saveSchedAction({ action: 'set_cell', day: dStr, period: p, subject: nextVal }, true, false).then(ok => {
        const curKids = stTool.schedData && stTool.schedData.kids;
        const curKid = (curKids && (curKids.find(k => k.id === liveKid.id))) || liveKid;
        if (ok) return;
        if (String((curKid.grid[dStr] || [])[p] || '').trim() === nextVal) curKid.grid[dStr][p] = curVal;
        if (!schedWriting) ensureSchedules(true).then(() => {
          if (tlOpen() && $('toolPage').dataset.tool === 'sched') renderSchedPane({ keep: true });
        });
      });
    });
  }

  /* ==================== 3. 全球主要货币实时汇率换算 ==================== */
  const FX_LIST = [
    { code: 'CNY', zh: '人民币', sym: '¥', grp: ['hot', 'asia'], dec: 2 },
    { code: 'USD', zh: '美元', sym: '$', grp: ['hot', 'euus'], dec: 2 },
    { code: 'EUR', zh: '欧元', sym: '€', grp: ['hot', 'euus'], dec: 2 },
    { code: 'JPY', zh: '日元', sym: '¥', grp: ['hot', 'asia'], dec: 0 },
    { code: 'HKD', zh: '港币', sym: 'HK$', grp: ['hot', 'asia'], dec: 2 },
    { code: 'GBP', zh: '英镑', sym: '£', grp: ['hot', 'euus'], dec: 2 },
    { code: 'AUD', zh: '澳元', sym: 'A$', grp: ['hot', 'asia'], dec: 2 },
    { code: 'CAD', zh: '加元', sym: 'C$', grp: ['hot', 'euus'], dec: 2 },
    { code: 'SGD', zh: '新加坡元', sym: 'S$', grp: ['hot', 'asia'], dec: 2 },
    { code: 'KRW', zh: '韩元', sym: '₩', grp: ['hot', 'asia'], dec: 0 },
    { code: 'TWD', zh: '新台币', sym: 'NT$', grp: ['asia'], dec: 1 },
    { code: 'THB', zh: '泰铢', sym: '฿', grp: ['asia'], dec: 2 },
    { code: 'CHF', zh: '瑞士法郎', sym: 'Fr', grp: ['euus'], dec: 2 },
    { code: 'NZD', zh: '新西兰元', sym: 'NZ$', grp: ['asia'], dec: 2 },
    { code: 'MYR', zh: '马来西亚林吉特', sym: 'RM', grp: ['asia'], dec: 2 },
    { code: 'MOP', zh: '澳门元', sym: 'MOP$', grp: ['asia'], dec: 2 },
    { code: 'RUB', zh: '俄罗斯卢布', sym: '₽', grp: ['euus'], dec: 2 },
    { code: 'VND', zh: '越南盾', sym: '₫', grp: ['asia'], dec: 0 },
    { code: 'PHP', zh: '菲律宾比索', sym: '₱', grp: ['asia'], dec: 2 },
    { code: 'IDR', zh: '印尼盾', sym: 'Rp', grp: ['asia'], dec: 0 },
    { code: 'INR', zh: '印度卢比', sym: '₹', grp: ['asia'], dec: 2 },
    { code: 'AED', zh: '阿联酋迪拉姆', sym: 'AED', grp: ['other'], dec: 2 },
    { code: 'SAR', zh: '沙特里亚尔', sym: 'SAR', grp: ['other'], dec: 2 },
    { code: 'BRL', zh: '巴西雷亚尔', sym: 'R$', grp: ['other'], dec: 2 },
    { code: 'MXN', zh: '墨西哥比索', sym: 'MX$', grp: ['other'], dec: 2 },
    { code: 'TRY', zh: '土耳其里拉', sym: '₺', grp: ['other'], dec: 2 },
    { code: 'ZAR', zh: '南非兰特', sym: 'R', grp: ['other'], dec: 2 },
    { code: 'SEK', zh: '瑞典克朗', sym: 'kr', grp: ['euus'], dec: 2 },
    { code: 'NOK', zh: '挪威克朗', sym: 'kr', grp: ['euus'], dec: 2 },
    { code: 'DKK', zh: '丹麦克朗', sym: 'kr', grp: ['euus'], dec: 2 },
    { code: 'PLN', zh: '波兰兹罗提', sym: 'zł', grp: ['euus'], dec: 2 },
  ];
  const FX_SEED = {
    CNY: 1, USD: 0.1502, EUR: 0.1388, JPY: 24.11, HKD: 1.176, GBP: 0.1158, AUD: 0.2267, CAD: 0.2143,
    SGD: 0.1944, KRW: 198.5, TWD: 4.95, THB: 5.09, CHF: 0.1276, NZD: 0.278, MYR: 0.626, MOP: 1.212,
    RUB: 12.43, VND: 3946, PHP: 9.64, IDR: 2764, INR: 13.97, AED: 0.5516, SAR: 0.5636, BRL: 0.84,
    MXN: 2.941, TRY: 7.64, ZAR: 2.608, SEK: 1.556, NOK: 1.48, DKK: 1.037, PLN: 0.616,
  };

  const fxInfo = code => FX_LIST.find(x => x.code === code) || FX_LIST[0];
  const fxRates = () => stTool.fxRates || FX_SEED;
  const fxRate = code => { const r = Number(fxRates()[code]); return r > 0 ? r : (FX_SEED[code] || 1); };
  const fxValNum = s => Math.max(0, parseFloat(String(s || '0').replace(/,/g, '')) || 0);

  function fxNumToInput(v) {
    if (!Number.isFinite(v) || v <= 0) return '0';
    if (v >= 1e13) return v.toFixed(0);      // 很大的数整个写出来，显示屏自己缩字（以前只留前 13 位，数就错了）
    let s = v >= 1000 ? v.toFixed(2) : (v >= 1 ? v.toFixed(4) : (v >= 0.0001 ? v.toFixed(6) : v.toFixed(8)));
    if (s.includes('.')) s = s.replace(/(\.\d*?[1-9])0+$/, '$1').replace(/\.0+$/, '');
    return s || '0';
  }

  function fxFmtRatio(r) {
    if (!Number.isFinite(r) || r <= 0) return '0';
    if (r >= 100) return r.toFixed(2);
    if (r >= 0.01) return r.toFixed(4);
    if (r >= 0.0001) return r.toFixed(6).replace(/(\.\d*?[1-9])0+$/, '$1');
    return r.toFixed(7).replace(/(\.\d*?[1-9])0+$/, '$1');
  }

  function fxFmtAmount(v, dec = 2) {
    if (!Number.isFinite(v) || v <= 0) return '0';
    if (v >= 1e13) return `${fxFmtAmount(v / 1e12)} 万亿`;      // 再长卡片就放不下了
    let s;
    if (v >= 1e10) s = v.toFixed(0);      // 上百亿就不写角分了，写了放不下
    else if (v >= 1000) s = v.toFixed(Math.min(dec, 2));
    else if (v >= 1) s = v.toFixed(Math.max(dec, 2));
    else if (v >= 0.01) s = v.toFixed(4);
    else if (v >= 0.0001) s = v.toFixed(6);
    else if (v >= 1e-6) s = v.toFixed(8);
    else return '< 0.000001';
    // 1 以上按币种的小数位写满（$ 185,426.10，不写成 185,426.1）；不到 1 的小数才去掉末尾的 0
    if (v < 1) s = s.replace(/(\.\d*?[1-9])0+$/, '$1').replace(/\.0+$/, '');
    const parts = s.split('.');
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ',');
    return parts.join('.');
  }

  function fxFmtInput(s) {
    s = String(s || '0');
    const parts = s.split('.');
    parts[0] = (parts[0] || '0').replace(/\B(?=(\d{3})+(?!\d))/g, ',');
    return parts.join('.');
  }

  function fxTipText() {
    const base = fxInfo(stTool.fxBase);
    const peerCode = base.code === 'CNY' ? (stTool.fxPrev !== 'CNY' ? stTool.fxPrev : 'USD') : 'CNY';
    const peer = fxInfo(peerCode);
    const rBase = fxRate(base.code), rPeer = fxRate(peer.code);
    const oneToPeer = rPeer / rBase;
    const per100Base = 100 * oneToPeer;
    const oneFromPeer = rBase / rPeer;
    const live = stTool.fxRates && !stTool.fxMeta.offline ? '实时参考' : '参考';
    return `${live}：1 ${base.code} (${base.zh}) = ${fxFmtRatio(oneToPeer)} ${peer.code} ｜ 100 ${base.code} = ${fxFmtAmount(per100Base, peer.dec)} ${peer.zh} ｜ 1 ${peer.code} = ${fxFmtRatio(oneFromPeer)} ${base.code}`;
  }

  function fxTimeShort(ts, fallback) {
    if (!ts) return fallback || '';
    const d = new Date(ts * 1000), now = new Date();
    const pad2 = n => String(n).padStart(2, '0');
    const hm = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
    const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
    return sameDay ? hm : `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${hm}`;
  }

  function fxStatusText() {
    const m = stTool.fxMeta;
    if (m.loading && !stTool.fxRates) return '正在获取实时汇率…';
    if (!stTool.fxRates) return '参考汇率';
    if (m.builtin) return '没连上网 · 先用内置的参考价，和真实汇率会有出入';
    const t = fxTimeShort(m.updated_at, m.quote_time);
    return m.offline
      ? `没连上网 · 用的是 ${t || '上次'} 的汇率`
      : `更新 ${t || '实时'} · 12h自动 · ${m.source || '新浪财经实时'}`.trim();
  }

  const curFxCny = () => stTool.fxCny !== null ? stTool.fxCny : fxValNum(stTool.fxVal) / fxRate(stTool.fxBase);

  function fxUpdate() {
    const base = fxInfo(stTool.fxBase);
    const rBase = fxRate(base.code);
    const cnyVal = curFxCny();
    const lcd = $('fxValTxt');
    if (lcd) lcd.textContent = fxFmtInput(stTool.fxVal);
    fxFitLcd();
    const tip = $('fxTipTxt');
    if (tip) tip.textContent = fxTipText();
    const stat = $('fxStatTxt');
    if (stat) stat.textContent = fxStatusText();
    document.querySelectorAll('#fxGrid [data-fxc]').forEach(card => {
      const c = card.dataset.fxc, info = fxInfo(c), rC = fxRate(c);
      const valEl = card.querySelector('.fx-val');
      const unitEl = card.querySelector('.fx-unit');
      if (valEl) valEl.textContent = c === base.code ? fxFmtInput(stTool.fxVal) : `${info.sym} ${fxFmtAmount(cnyVal * rC, info.dec)}`;
      if (unitEl) {
        const ratio = rC / rBase;
        unitEl.textContent = c === base.code ? '当前输入货币' : `1 ${base.code} = ${fxFmtRatio(ratio)} ${c}`;
      }
    });
  }

  // 数太长就换小一号字，别用省略号把后面几位藏掉
  function fxFitLcd() {
    const lcd = $('fxValTxt');
    if (!lcd || !lcd.clientWidth) return;
    for (const c of ['num', 'num m', 'num s']) {
      lcd.className = c;
      if (lcd.scrollWidth <= lcd.clientWidth + 1) break;
    }
  }

  function fxKey(k) {
    let s = stTool.fxVal;
    if (k === 'SWAP') {
      const target = (stTool.fxPrev && stTool.fxPrev !== stTool.fxBase) ? stTool.fxPrev : (stTool.fxBase === 'CNY' ? 'USD' : 'CNY');
      const cny0 = curFxCny();
      stTool.fxCny = cny0;
      stTool.fxPrev = stTool.fxBase;
      stTool.fxBase = target;
      stTool.fxVal = fxNumToInput(cny0 * fxRate(target));
      stTool.fxFresh = true;
      renderFxPane({ keep: true });
      return;
    }
    stTool.fxCny = null;
    if (k === 'AC') { s = '0'; stTool.fxFresh = true; }
    else if (k === 'BS') { s = s.length > 1 ? s.slice(0, -1) : '0'; stTool.fxFresh = false; }
    else if (k === '.') {
      if (stTool.fxFresh) { s = '0.'; stTool.fxFresh = false; }
      else if (!s.includes('.')) s += '.';
    } else {
      const zeros = (k === '00' || k === '000') ? k : '';
      if (stTool.fxFresh || s === '0') { s = zeros ? '0' : k; stTool.fxFresh = false; }
      else if (s.replace(/\./g, '').length + k.length <= 13) s += k;
    }
    stTool.fxVal = s;
    fxUpdate();
  }

  let fxRefreshPending = false;
  async function loadFxRates(force = false) {
    if (stTool.fxMeta.loading) {
      if (force) fxRefreshPending = true;
      return;
    }
    stTool.fxMeta.loading = true;
    const rb = $('fxRefreshBtn');
    if (rb) { rb.textContent = '更新中…'; rb.disabled = true; }
    try {
      const j = force ? await api('/api/home/fx?refresh=1') : await apiGetCached('/api/home/fx');
      if (force) tlGetEtags.delete('/api/home/fx');
      if (j && j.rates) {
        stTool.fxRates = j.rates;
        stTool.fxCny = null;
        stTool.fxMeta = { source: j.source || '', quote_time: j.quote_time || '', updated_at: Number(j.updated_at) || 0, offline: !!j.offline, builtin: !!j.builtin, loading: false };
        if (tlOpen() && $('toolPage').dataset.tool === 'fx') fxUpdate();
        if (force) toast(j.offline ? `没连上网，${j.builtin ? '先用内置的参考价' : '先用上次取到的汇率'}` : `汇率已更新（${fxTimeShort(stTool.fxMeta.updated_at, j.quote_time) || '实时'}）`);
      }
    } catch (e) {
      if (force) toast('汇率更新失败，暂用参考汇率');
    } finally {
      stTool.fxMeta.loading = false;
      const btn = $('fxRefreshBtn');
      if (btn) { btn.textContent = '立即刷新'; btn.disabled = false; }
      if (fxRefreshPending) {
        fxRefreshPending = false;
        if (tlOpen() && $('toolPage').dataset.tool === 'fx') loadFxRates(true);
      }
    }
  }

  function stopFxTimer() {
    if (stTool.fxTimer) { clearInterval(stTool.fxTimer); stTool.fxTimer = 0; }
  }

  function startFxTimer() {
    stopFxTimer();
    // 每分钟看一眼：没连上网的接着试（以前要等 12 小时或自己点刷新），正常的满 12 小时再取
    stTool.fxTimer = setInterval(() => {
      if (!tlOpen() || $('toolPage').dataset.tool !== 'fx') { stopFxTimer(); return; }
      const m = stTool.fxMeta;
      if (m.offline || !stTool.fxRates || Date.now() / 1000 - m.updated_at >= 12 * 3600) loadFxRates(false);
    }, 60000);
  }

  function renderFxPane(opt) {
    const pane = $('tlFxPane');
    if (!pane) return;
    const base = fxInfo(stTool.fxBase);
    const cnyVal = curFxCny();
    const list = FX_LIST.filter(x => stTool.fxGrp === 'all' || x.grp.includes(stTool.fxGrp));
    if (!list.some(x => x.code === base.code)) list.unshift(base);
    const grps = [['hot', '热门 10 币种'], ['all', `全部 ${FX_LIST.length} 币种`], ['asia', '亚太'], ['euus', '欧美'], ['other', '中东/新兴']];
    const keys = ['7', '8', '9', 'AC', '4', '5', '6', 'BS', '1', '2', '3', '000', 'SWAP', '0', '.', '00'];
    const presets = ['VND', 'IDR'].includes(base.code)
      ? ['100000', '500000', '1000000', '10000000']
      : (['JPY', 'KRW'].includes(base.code) ? ['1000', '10000', '50000', '100000'] : ['100', '500', '1000', '10000']);

    paint(pane, `
      <div class="tl-subbar" id="fxTopBar">
        ${grps.map(([id, lbl]) => `<button type="button" class="tl-subpill${stTool.fxGrp === id ? ' fx-on' : ''}" data-fxg="${id}">${lbl}</button>`).join('')}
      </div>
      <div class="uc-split fx-split">
        <section class="tl-card fx-left">
          <div class="fx-lcd"><span>${esc(base.code)} · ${esc(base.zh)}</span><b class="num" id="fxValTxt">${esc(fxFmtInput(stTool.fxVal))}</b></div>
          <div class="tl-hrow" id="fxPreBar">
            ${presets.map(pv => `<button type="button" class="tl-tag" data-fxp="${pv}">${esc(base.sym)}${esc(fxFmtInput(pv))}</button>`).join('')}
          </div>
          <div class="uc-pad" id="fxPad">
            ${keys.map(k => `<button type="button" class="uc-k fx-k${['AC', 'BS', 'SWAP', '00', '000'].includes(k) ? ' fn' : ''} num" data-fxk="${k}"${k === 'BS' ? ' aria-label="退格"' : (k === 'SWAP' ? ' aria-label="互换常用货币"' : '')}>${k === 'BS' ? ICO_BS : (k === 'SWAP' ? '⇄ 互换' : k)}</button>`).join('')}
          </div>
        </section>
        <section class="tl-card fx-right">
          <div class="tl-hrow fx-meta">
            <span class="fx-stat" id="fxStatTxt">${esc(fxStatusText())}</span>
            <span class="tl-hrow-end"><button type="button" class="tl-tag" id="fxRefreshBtn">${stTool.fxMeta.loading ? '更新中…' : '立即刷新'}</button></span>
          </div>
          <div class="fx-tip" id="fxTipTxt">${esc(fxTipText())}</div>
          <div class="tl-scroll" data-sk="fx"><div class="fx-grid" id="fxGrid">
            ${list.map(it => {
              const on = it.code === base.code;
              const ratio = fxRate(it.code) / fxRate(base.code);
              return `<button type="button" class="fx-item${on ? ' on' : ''}" data-fxc="${esc(it.code)}">
                <div class="fx-it-hd"><b>${esc(it.code)} · ${esc(it.zh)}</b>${on ? '<em>输入中</em>' : ''}</div>
                <div class="fx-val num">${on ? esc(fxFmtInput(stTool.fxVal)) : `${esc(it.sym)} ${esc(fxFmtAmount(cnyVal * fxRate(it.code), it.dec))}`}</div>
                <div class="fx-unit num">${on ? '当前输入货币' : `1 ${esc(base.code)} = ${fxFmtRatio(ratio)} ${esc(it.code)}`}</div>
              </button>`;
            }).join('')}
          </div></div>
        </section>
      </div>`, opt);

    fxFitLcd();
    fastTap($('fxTopBar'), '[data-fxg]', el => { stTool.fxGrp = el.dataset.fxg; renderFxPane(); });
    if ($('fxRefreshBtn')) bindFastPress($('fxRefreshBtn'), () => loadFxRates(true));
    fastTap($('fxPreBar'), '[data-fxp]', el => { stTool.fxVal = el.dataset.fxp; stTool.fxCny = null; stTool.fxFresh = true; fxUpdate(); });
    fastTap($('fxPad'), '[data-fxk]', el => fxKey(el.dataset.fxk));
    $('fxGrid').addEventListener('click', e => {
      const card = e.target.closest('[data-fxc]');
      if (!card || card.dataset.fxc === stTool.fxBase) return;
      const nextCode = card.dataset.fxc;
      const cny0 = curFxCny();
      stTool.fxCny = cny0;
      stTool.fxPrev = stTool.fxBase;
      stTool.fxBase = nextCode;
      stTool.fxVal = fxNumToInput(cny0 * fxRate(nextCode));
      stTool.fxFresh = true;
      renderFxPane({ keep: true });
    });
  }

  /* ---------- 世界时钟（2026-12-10 Claude 重做横竖版：大数字铺满屏、各地天气、昼夜条、日出日落、能不能联系、昼夜地图、对准整点的换算滑块） ---------- */
  const WC_CITIES = [
    // 亚洲
    { tz: 'Asia/Shanghai', zh: '北京 / 上海', en: 'Beijing / Shanghai', country: '中国', grp: 'hot asia', ll: [39.9, 116.4], py: 'beijing shanghai zhongguo bj sh shenzhen guangzhou hangzhou chengdu chongqing wuhan nanjing xian suzhou tianjin 深圳 广州 杭州 成都 重庆 武汉 南京 西安 苏州 天津' },
    { tz: 'Asia/Hong_Kong', zh: '香港', en: 'Hong Kong', country: '中国香港', grp: 'hot asia', ll: [22.3, 114.2], py: 'xianggang hk 澳门 aomen macau' },
    { tz: 'Asia/Taipei', zh: '台北', en: 'Taipei', country: '中国台湾', grp: 'asia', ll: [25, 121.5], py: 'taibei tw 高雄 gaoxiong 台中 taizhong' },
    { tz: 'Asia/Urumqi', zh: '乌鲁木齐', en: 'Urumqi', country: '新疆时间', grp: 'asia', ll: [43.8, 87.6], py: 'wulumuqi xinjiang 新疆' },
    { tz: 'Asia/Tokyo', zh: '东京', en: 'Tokyo', country: '日本', grp: 'hot asia', ll: [35.7, 139.7], py: 'dongjing riben jp osaka kyoto yokohama sapporo nagoya fukuoka 大阪 京都 横滨 札幌 名古屋 福冈' },
    { tz: 'Asia/Seoul', zh: '首尔', en: 'Seoul', country: '韩国', grp: 'hot asia', ll: [37.6, 127], py: 'shouer hanguo kr busan incheon 釜山 仁川' },
    { tz: 'Asia/Singapore', zh: '新加坡', en: 'Singapore', country: '新加坡', grp: 'hot asia', ll: [1.3, 103.8], py: 'xinjiapo sg' },
    { tz: 'Asia/Bangkok', zh: '曼谷', en: 'Bangkok', country: '泰国', grp: 'asia', ll: [13.8, 100.5], py: 'mangu taiguo th phuket chiangmai 普吉 清迈' },
    { tz: 'Asia/Kuala_Lumpur', zh: '吉隆坡', en: 'Kuala Lumpur', country: '马来西亚', grp: 'asia', ll: [3.1, 101.7], py: 'jilongpo malaixiya my penang 槟城' },
    { tz: 'Asia/Jakarta', zh: '雅加达', en: 'Jakarta', country: '印度尼西亚', grp: 'asia', ll: [-6.2, 106.8], py: 'yajiada yinni id bali 巴厘岛' },
    { tz: 'Asia/Manila', zh: '马尼拉', en: 'Manila', country: '菲律宾', grp: 'asia', ll: [14.6, 121], py: 'manila feilvbin ph cebu 宿务' },
    { tz: 'Asia/Ho_Chi_Minh', zh: '胡志明市', en: 'Ho Chi Minh', country: '越南', grp: 'asia', ll: [10.8, 106.7], py: 'huzhiming yuenan vn hanoi saigon 河内 西贡' },
    { tz: 'Asia/Yangon', zh: '仰光', en: 'Yangon', country: '缅甸', grp: 'asia', ll: [16.8, 96.2], py: 'yangguang miandian mm rangoon burma' },
    { tz: 'Asia/Dhaka', zh: '达卡', en: 'Dhaka', country: '孟加拉国', grp: 'asia', ll: [23.8, 90.4], py: 'daka mengjiala bd' },
    { tz: 'Asia/Kathmandu', zh: '加德满都', en: 'Kathmandu', country: '尼泊尔', grp: 'asia', ll: [27.7, 85.3], py: 'jiademandu niboer np katmandu' },
    { tz: 'Asia/Kolkata', zh: '新德里 / 孟买', en: 'New Delhi / Mumbai', country: '印度', grp: 'asia', ll: [28.6, 77.2], py: 'xindeli mengmai yindu in bangalore bengaluru chennai calcutta 班加罗尔 加尔各答' },
    { tz: 'Asia/Colombo', zh: '科伦坡', en: 'Colombo', country: '斯里兰卡', grp: 'asia', ll: [6.9, 79.9], py: 'kelunpo sililanka lk' },
    { tz: 'Asia/Karachi', zh: '卡拉奇', en: 'Karachi', country: '巴基斯坦', grp: 'asia', ll: [24.9, 67], py: 'kalaqi bajisitan pk islamabad lahore 伊斯兰堡 拉合尔' },
    { tz: 'Asia/Almaty', zh: '阿拉木图', en: 'Almaty', country: '哈萨克斯坦', grp: 'asia', ll: [43.2, 76.9], py: 'alamutu hasakesitan kz astana 阿斯塔纳' },
    { tz: 'Asia/Tashkent', zh: '塔什干', en: 'Tashkent', country: '乌兹别克斯坦', grp: 'asia', ll: [41.3, 69.2], py: 'tashigan wuzibieke uz' },
    { tz: 'Asia/Ulaanbaatar', zh: '乌兰巴托', en: 'Ulaanbaatar', country: '蒙古', grp: 'asia', ll: [47.9, 106.9], py: 'wulanbatuo menggu mn' },
    // 欧洲
    { tz: 'Europe/London', zh: '伦敦', en: 'London', country: '英国', grp: 'hot eu', ll: [51.5, -0.1], py: 'lundun yingguo uk gb manchester edinburgh cambridge oxford 曼彻斯特 爱丁堡 剑桥 牛津' },
    { tz: 'Europe/Paris', zh: '巴黎', en: 'Paris', country: '法国', grp: 'hot eu', ll: [48.9, 2.4], py: 'bali faguo fr lyon marseille nice 里昂 马赛 尼斯' },
    { tz: 'Europe/Berlin', zh: '柏林', en: 'Berlin', country: '德国', grp: 'hot eu', ll: [52.5, 13.4], py: 'bolin deguo de frankfurt munich hamburg cologne 法兰克福 慕尼黑 汉堡 科隆 斯图加特' },
    { tz: 'Europe/Zurich', zh: '苏黎世', en: 'Zurich', country: '瑞士', grp: 'eu', ll: [47.4, 8.5], py: 'sulishi ruishi ch geneva bern 日内瓦 伯尔尼' },
    { tz: 'Europe/Amsterdam', zh: '阿姆斯特丹', en: 'Amsterdam', country: '荷兰', grp: 'eu', ll: [52.4, 4.9], py: 'amusitedan helan nl rotterdam 鹿特丹 海牙' },
    { tz: 'Europe/Brussels', zh: '布鲁塞尔', en: 'Brussels', country: '比利时', grp: 'eu', ll: [50.8, 4.4], py: 'bulusaier bilishi be antwerp 安特卫普' },
    { tz: 'Europe/Vienna', zh: '维也纳', en: 'Vienna', country: '奥地利', grp: 'eu', ll: [48.2, 16.4], py: 'weiyena aodili at' },
    { tz: 'Europe/Prague', zh: '布拉格', en: 'Prague', country: '捷克', grp: 'eu', ll: [50.1, 14.4], py: 'bulage jieke cz' },
    { tz: 'Europe/Budapest', zh: '布达佩斯', en: 'Budapest', country: '匈牙利', grp: 'eu', ll: [47.5, 19], py: 'budapeisi xiongyali hu' },
    { tz: 'Europe/Rome', zh: '罗马', en: 'Rome', country: '意大利', grp: 'eu', ll: [41.9, 12.5], py: 'luoma yidali it milan venice florence 米兰 威尼斯 佛罗伦萨' },
    { tz: 'Europe/Madrid', zh: '马德里', en: 'Madrid', country: '西班牙', grp: 'eu', ll: [40.4, -3.7], py: 'madeli xibanya es barcelona valencia 巴塞罗那 瓦伦西亚' },
    { tz: 'Europe/Lisbon', zh: '里斯本', en: 'Lisbon', country: '葡萄牙', grp: 'eu', ll: [38.7, -9.1], py: 'lisiben putaoya pt porto 波尔图' },
    { tz: 'Europe/Dublin', zh: '都柏林', en: 'Dublin', country: '爱尔兰', grp: 'eu', ll: [53.3, -6.3], py: 'dubolin aierlan ie' },
    { tz: 'Europe/Copenhagen', zh: '哥本哈根', en: 'Copenhagen', country: '丹麦', grp: 'eu', ll: [55.7, 12.6], py: 'gebenhagen danmai dk' },
    { tz: 'Europe/Oslo', zh: '奥斯陆', en: 'Oslo', country: '挪威', grp: 'eu', ll: [59.9, 10.8], py: 'aosilu nuowei no' },
    { tz: 'Europe/Stockholm', zh: '斯德哥尔摩', en: 'Stockholm', country: '瑞典', grp: 'eu', ll: [59.3, 18.1], py: 'sidegeermo ruidian se' },
    { tz: 'Europe/Helsinki', zh: '赫尔辛基', en: 'Helsinki', country: '芬兰', grp: 'eu', ll: [60.2, 24.9], py: 'heerxinji fenlan fi' },
    { tz: 'Europe/Warsaw', zh: '华沙', en: 'Warsaw', country: '波兰', grp: 'eu', ll: [52.2, 21], py: 'huasha bolan pl krakow 克拉科夫' },
    { tz: 'Europe/Athens', zh: '雅典', en: 'Athens', country: '希腊', grp: 'eu', ll: [38, 23.7], py: 'yadian xila gr' },
    { tz: 'Europe/Bucharest', zh: '布加勒斯特', en: 'Bucharest', country: '罗马尼亚', grp: 'eu', ll: [44.4, 26.1], py: 'bujialesite luomaniya ro' },
    { tz: 'Europe/Kyiv', zh: '基辅', en: 'Kyiv', country: '乌克兰', grp: 'eu', ll: [50.5, 30.5], py: 'jifu wukelan ua kiev' },
    { tz: 'Europe/Moscow', zh: '莫斯科', en: 'Moscow', country: '俄罗斯', grp: 'eu', ll: [55.8, 37.6], py: 'mosike eluosi ru saint petersburg 圣彼得堡' },
    { tz: 'Europe/Istanbul', zh: '伊斯坦布尔', en: 'Istanbul', country: '土耳其', grp: 'eu', ll: [41, 29], py: 'yisitanbuer tuerqi tr ankara 安卡拉' },
    { tz: 'Atlantic/Reykjavik', zh: '雷克雅未克', en: 'Reykjavik', country: '冰岛', grp: 'eu', ll: [64.1, -21.9], py: 'leikeyaweike bingdao is' },
    // 美洲
    { tz: 'America/New_York', zh: '纽约', en: 'New York', country: '美国', grp: 'hot am', ll: [40.7, -74], py: 'niuyue meiguo us nyc washington boston miami atlanta philadelphia detroit 华盛顿 波士顿 迈阿密 亚特兰大 费城 底特律' },
    { tz: 'America/Los_Angeles', zh: '洛杉矶', en: 'Los Angeles', country: '美国', grp: 'hot am', ll: [34.1, -118.2], py: 'luoshanji meiguo us la san francisco seattle san jose san diego las vegas silicon valley 旧金山 三藩市 硅谷 西雅图 圣何塞 圣迭戈 拉斯维加斯' },
    { tz: 'America/Chicago', zh: '芝加哥', en: 'Chicago', country: '美国', grp: 'am', ll: [41.9, -87.6], py: 'zhijiage meiguo us houston dallas austin 休斯顿 达拉斯 奥斯汀' },
    { tz: 'America/Denver', zh: '丹佛', en: 'Denver', country: '美国', grp: 'am', ll: [39.7, -105], py: 'danfo meiguo us salt lake city 盐湖城' },
    { tz: 'America/Phoenix', zh: '菲尼克斯', en: 'Phoenix', country: '美国', grp: 'am', ll: [33.4, -112.1], py: 'feinikesi fenghuangcheng meiguo us 凤凰城 亚利桑那' },
    { tz: 'America/Toronto', zh: '多伦多', en: 'Toronto', country: '加拿大', grp: 'hot am', ll: [43.7, -79.4], py: 'duolunduo jianada ca montreal ottawa 蒙特利尔 渥太华' },
    { tz: 'America/Vancouver', zh: '温哥华', en: 'Vancouver', country: '加拿大', grp: 'am', ll: [49.3, -123.1], py: 'wengehua jianada ca' },
    { tz: 'America/Edmonton', zh: '卡尔加里', en: 'Calgary / Edmonton', country: '加拿大', grp: 'am', ll: [51, -114.1], py: 'kaerjiali aidemengdun jianada ca 埃德蒙顿' },
    { tz: 'America/Mexico_City', zh: '墨西哥城', en: 'Mexico City', country: '墨西哥', grp: 'am', ll: [19.4, -99.1], py: 'moxige mx' },
    { tz: 'America/Bogota', zh: '波哥大', en: 'Bogota', country: '哥伦比亚', grp: 'am', ll: [4.7, -74.1], py: 'bogeda gelunbiya co' },
    { tz: 'America/Lima', zh: '利马', en: 'Lima', country: '秘鲁', grp: 'am', ll: [-12, -77], py: 'lima bilu pe' },
    { tz: 'America/Santiago', zh: '圣地亚哥', en: 'Santiago', country: '智利', grp: 'am', ll: [-33.4, -70.7], py: 'shengdiyage zhili cl' },
    { tz: 'America/Sao_Paulo', zh: '圣保罗', en: 'Sao Paulo', country: '巴西', grp: 'am', ll: [-23.6, -46.6], py: 'shengbaoluo baxi br rio 里约热内卢' },
    { tz: 'America/Argentina/Buenos_Aires', zh: '布宜诺斯艾利斯', en: 'Buenos Aires', country: '阿根廷', grp: 'am', ll: [-34.6, -58.4], py: 'buyinuosiailisi agenting ar' },
    { tz: 'Pacific/Honolulu', zh: '火奴鲁鲁', en: 'Honolulu', country: '美国夏威夷', grp: 'am', ll: [21.3, -157.9], py: 'huonululu xiaweiyi hawaii 檀香山' },
    { tz: 'America/Anchorage', zh: '安克雷奇', en: 'Anchorage', country: '美国阿拉斯加', grp: 'am', ll: [61.2, -149.9], py: 'ankeleiqi alasijia' },
    // 大洋洲 / 中东 / 非洲
    { tz: 'Australia/Sydney', zh: '悉尼', en: 'Sydney', country: '澳大利亚', grp: 'hot other', ll: [-33.9, 151.2], py: 'xini aodaliya au canberra 堪培拉' },
    { tz: 'Australia/Melbourne', zh: '墨尔本', en: 'Melbourne', country: '澳大利亚', grp: 'other', ll: [-37.8, 145], py: 'moerben aodaliya au' },
    { tz: 'Australia/Brisbane', zh: '布里斯班', en: 'Brisbane', country: '澳大利亚', grp: 'other', ll: [-27.5, 153], py: 'bulisiban aodaliya au gold coast 黄金海岸' },
    { tz: 'Australia/Perth', zh: '珀斯', en: 'Perth', country: '澳大利亚', grp: 'other', ll: [-32, 115.9], py: 'posi aodaliya au' },
    { tz: 'Pacific/Auckland', zh: '奥克兰', en: 'Auckland', country: '新西兰', grp: 'other', ll: [-36.8, 174.8], py: 'aokelan xinxilan nz wellington 惠灵顿' },
    { tz: 'Asia/Jerusalem', zh: '耶路撒冷 / 特拉维夫', en: 'Jerusalem / Tel Aviv / Haifa', country: '以色列', grp: 'hot other', ll: [31.8, 35.2], py: 'yelusaleng telaweifu haifa yiselie il 海法 特拉维夫 以色列' },
    { tz: 'Asia/Dubai', zh: '迪拜', en: 'Dubai', country: '阿联酋', grp: 'hot other', ll: [25.2, 55.3], py: 'dibai alianqiu ae abu dhabi 阿布扎比' },
    { tz: 'Asia/Qatar', zh: '多哈', en: 'Doha', country: '卡塔尔', grp: 'other', ll: [25.3, 51.5], py: 'duoha kataer qa' },
    { tz: 'Asia/Riyadh', zh: '利雅得', en: 'Riyadh', country: '沙特阿拉伯', grp: 'other', ll: [24.7, 46.7], py: 'liyade shate sa jeddah mecca 吉达 麦加' },
    { tz: 'Asia/Tehran', zh: '德黑兰', en: 'Tehran', country: '伊朗', grp: 'other', ll: [35.7, 51.4], py: 'deheilan yilang ir' },
    { tz: 'Africa/Cairo', zh: '开罗', en: 'Cairo', country: '埃及', grp: 'other', ll: [30, 31.2], py: 'kailuo aiji eg' },
    { tz: 'Africa/Johannesburg', zh: '约翰内斯堡', en: 'Johannesburg', country: '南非', grp: 'other', ll: [-26.2, 28], py: 'yuehanneisibao nanfei za cape town 开普敦' },
    { tz: 'Africa/Nairobi', zh: '内罗毕', en: 'Nairobi', country: '肯尼亚', grp: 'other', ll: [-1.3, 36.8], py: 'neiluobi kenniya ke' },
    { tz: 'Africa/Lagos', zh: '拉各斯', en: 'Lagos', country: '尼日利亚', grp: 'other', ll: [6.5, 3.4], py: 'lagesi niriliya ng' },
    { tz: 'Africa/Casablanca', zh: '卡萨布兰卡', en: 'Casablanca', country: '摩洛哥', grp: 'other', ll: [33.6, -7.6], py: 'kasabulanka moluoge ma' },
  ];
  const WC_MAP = new Map(WC_CITIES.map(c => [c.tz, c]));
  // 大屏的浏览器还在用旧时区名，系统不认：换成正式名。不然搜「saigon」「kiev」搜得到却加不上，加尔各答还会出现两次
  const WC_OLD_TZ = {
    'Africa/Asmera': 'Africa/Asmara', 'America/Buenos_Aires': 'America/Argentina/Buenos_Aires', 'America/Catamarca': 'America/Argentina/Catamarca',
    'America/Cordoba': 'America/Argentina/Cordoba', 'America/Godthab': 'America/Nuuk', 'America/Indianapolis': 'America/Indiana/Indianapolis',
    'America/Jujuy': 'America/Argentina/Jujuy', 'America/Louisville': 'America/Kentucky/Louisville', 'America/Mendoza': 'America/Argentina/Mendoza',
    'Asia/Calcutta': 'Asia/Kolkata', 'Asia/Katmandu': 'Asia/Kathmandu', 'Asia/Rangoon': 'Asia/Yangon', 'Asia/Saigon': 'Asia/Ho_Chi_Minh',
    'Atlantic/Faeroe': 'Atlantic/Faroe', 'Europe/Kiev': 'Europe/Kyiv', 'Pacific/Enderbury': 'Pacific/Kanton', 'Pacific/Ponape': 'Pacific/Pohnpei', 'Pacific/Truk': 'Pacific/Chuuk',
  };
  const WC_ALL_IANA = (() => {
    try { return typeof Intl.supportedValuesOf === 'function' ? [...new Set(Intl.supportedValuesOf('timeZone').map(z => WC_OLD_TZ[z] || z))] : []; } catch (e) { return []; }
  })();
  const WC_HOME6 = ['Asia/Shanghai', 'Asia/Tokyo', 'America/New_York', 'America/Los_Angeles', 'Europe/London', 'Europe/Paris'];      // 和服务端的默认名单一样
  const WC_LOCAL_TZ = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (e) { return ''; } })();
  const wcLocalTz = () => stTool.wcServerLocalTz || WC_LOCAL_TZ || 'Asia/Shanghai';
  const wcFmtCache = new Map();
  const wcDstCache = new Map();
  const _WC_NO_DST_ZONES = new Set(['Africa/Casablanca', 'Africa/El_Aaiun']);
  const WC_WEEK = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
  let wcKbLearned = false;

  function wcCityMeta(tz) {
    const m = WC_MAP.get(tz);
    if (m) return m;
    const tail = String(tz || '').split('/').pop().replace(/_/g, ' ');
    return { tz, zh: tail || tz, en: tail || tz, country: String(tz || '').split('/')[0] || '', grp: 'other', py: tail.toLowerCase() };
  }

  function wcGetFmt(tz) {
    let f = wcFmtCache.get(tz);
    if (f) {
      wcFmtCache.delete(tz);
      wcFmtCache.set(tz, f);
    } else {
      f = new Intl.DateTimeFormat('en-US', {
        timeZone: tz,
        year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit',
        weekday: 'short', hourCycle: 'h23',
      });
      if (wcFmtCache.size >= 96) wcFmtCache.delete(wcFmtCache.keys().next().value);
      wcFmtCache.set(tz, f);
    }
    return f;
  }

  function wcParts(date, tz) {
    try {
      const parts = wcGetFmt(tz).formatToParts(date);
      const o = {};
      for (const p of parts) if (p.type !== 'literal') o[p.type] = p.value;
      const y = +o.year, mo = +o.month, d = +o.day, h = +o.hour % 24, mi = +o.minute, s = +o.second;
      const asUtc = Date.UTC(y, mo - 1, d, h, mi, s);
      const offsetMin = Math.round((asUtc - date.getTime()) / 60000);
      const wdIdx = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 }[o.weekday] ?? new Date(Date.UTC(y, mo - 1, d)).getUTCDay();
      return { y, mo, d, h, mi, offsetMin, wdIdx, dayNum: Math.floor(Date.UTC(y, mo - 1, d) / 86400000) };
    } catch (e) {
      return null;
    }
  }

  function wcIsDst(date, tz, curOff) {
    if (_WC_NO_DST_ZONES.has(tz)) return false;
    try {
      const y = date.getUTCFullYear();
      const key = `${y}|${tz}`;
      let span = wcDstCache.get(key);
      if (!span) {
        const jan = wcParts(new Date(Date.UTC(y, 0, 1, 12, 0, 0)), tz);
        const jul = wcParts(new Date(Date.UTC(y, 6, 1, 12, 0, 0)), tz);
        const dstOff = (jan && jul && jan.offsetMin !== jul.offsetMin) ? Math.max(jan.offsetMin, jul.offsetMin) : null;
        span = { dstOff };
        if (wcDstCache.size >= 128) wcDstCache.delete(wcDstCache.keys().next().value);
        wcDstCache.set(key, span);
      }
      return span.dstOff !== null && curOff === span.dstOff;
    } catch (e) {
      return false;
    }
  }

  function wcFmtHours(mins) {
    const abs = Math.abs(mins);
    const h = Math.floor(abs / 60), m = abs % 60;
    if (!h) return `${m} 分钟`;
    if (!m) return `${h} 小时`;
    if (m === 30) return `${h}.5 小时`;
    return `${h} 小时 ${m} 分`;
  }

  function wcFmtUtc(offMin) {
    const sign = offMin >= 0 ? '+' : '-';
    const abs = Math.abs(offMin);
    const h = Math.floor(abs / 60), m = abs % 60;
    return m ? `UTC${sign}${h}:${String(m).padStart(2, '0')}` : `UTC${sign}${h}`;
  }

  // 2026-12-10 Claude：太阳位置离线算，日出日落和天气预报差一两分钟
  const wcWrap180 = v => ((v % 360) + 540) % 360 - 180;
  function wcSunPos(ms) {
    const R = Math.PI / 180, d = ms / 86400000 - 10957.5, e = 23.439 * R;      // d：从 2000-01-01 12:00 UTC 起的天数
    const g = (357.529 + 0.98560028 * d) * R, q = 280.459 + 0.98564736 * d;
    const L = (q + 1.915 * Math.sin(g) + 0.02 * Math.sin(2 * g)) * R;
    const dec = Math.asin(Math.sin(e) * Math.sin(L)) / R;                       // 直射点纬度
    const eot = wcWrap180(q - Math.atan2(Math.cos(e) * Math.sin(L), Math.cos(L)) / R) * 4;
    return { dec, eot, lon: wcWrap180((720 - (ms % 86400000) / 60000 - eot) / 4) };
  }

  const wcSkyCache = new Map();
  // 卡片、日界和时间轴都用设备时区。手机浏览器可能在另一个时区。
  const wcLocalParts = d => wcParts(d, wcLocalTz()) || {
    dayNum: Math.floor(Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()) / 86400000),
    h: d.getHours(), mi: d.getMinutes(), offsetMin: -d.getTimezoneOffset(),
  };
  const wcDayNum = d => wcLocalParts(d).dayNum;
  // 当地这一天：太阳最高的钟点 noon、白天的一半 half、连天蒙蒙亮的一半 twi（都是分钟）。没有坐标的时区按 6 点到 18 点算
  function wcSkyAt(tz, dayNum, offMin) {
    const key = `${tz}|${dayNum}|${offMin}`;
    let s = wcSkyCache.get(key);
    if (!s) {
      const ll = wcCityMeta(tz).ll;
      s = { noon: 720, half: 360, twi: 390, real: false };
      if (ll) {
        const R = Math.PI / 180, { dec, eot } = wcSunPos(dayNum * 86400000 + (720 - offMin) * 60000);
        const span = alt => {
          const c = (Math.sin(alt * R) - Math.sin(ll[0] * R) * Math.sin(dec * R)) / (Math.cos(ll[0] * R) * Math.cos(dec * R));
          return c >= 1 ? 0 : (c <= -1 ? 720 : Math.acos(c) / R * 4);
        };
        s = { noon: ((720 - 4 * ll[1] - eot + offMin) % 1440 + 1440) % 1440, half: span(-0.833), twi: span(-6), real: true };
      }
      if (wcSkyCache.size >= 256) wcSkyCache.clear();      // 16 个城市，地图下面的长条各用 4 天
      wcSkyCache.set(key, s);
    }
    return s;
  }
  // 本地卡片写的是时区的代表城市，不一定是家里：按主页天气里今天的日出日落整体平移，前后一天也跟着移
  function wcSky(tz, dayNum, offMin) {
    const s = wcSkyAt(tz, dayNum, offMin), home = typeof sunTimes === 'undefined' ? null : sunTimes;
    if (tz !== wcLocalTz() || !s.real || !home || !(home.set > home.rise)) return s;
    const t = wcSkyAt(tz, wcDayNum(new Date()), offMin), half = (home.set - home.rise) / 2;
    const dn = home.rise + half - t.noon, dh = half - t.half;
    if (Math.abs(dn) > 180 || Math.abs(dh) > 120) return s;
    return { noon: s.noon + dn, half: s.half + dh, twi: s.twi + dh, real: true, home: true };
  }

  function wcPhase(mins, sky) {
    const d = Math.abs(mins - sky.noon), far = d > 720 ? 1440 - d : d;
    return far < sky.half ? 'day' : (far < sky.twi ? 'twi' : 'night');
  }

  function wcHm(mins, hour12) {
    const m = ((Math.round(mins) % 1440) + 1440) % 1440, h = Math.floor(m / 60);
    return `${String(hour12 ? h % 12 || 12 : h).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
  }

  // 现在打过去合不合适，只看当地几点
  function wcCallHint(h) {
    if (h >= 8 && h < 21) return ['ok', '适合联系'];
    if (h >= 21 && h < 23) return ['mid', '有点晚了'];
    if (h >= 6 && h < 8) return ['mid', '还有点早'];
    return ['off', '睡觉时间'];
  }

  // 昼夜条（24 小时宽）：黑夜 → 天蒙蒙亮 → 白天。skies 里的 noon 是离左端多少分钟；卡片只有当地这一天，地图下面的长条要拼前后几天
  function wcBandCss(skies) {
    const st = [], add = (c, v) => st.push(`var(--wc-${c}) ${(v / 14.4).toFixed(1)}%`);
    for (const { noon, half, twi } of skies) {
      if (half >= 720) return 'var(--wc-day)';
      const lo = noon - 720, hi = noon + 720;
      const tLo = Math.max(lo, noon - twi), tHi = Math.min(hi, noon + twi);
      if (twi >= 720) {
        add('twi', lo);
      } else if (twi > 0) {
        add('night', tLo);
      }
      if (half) {
        const k = Math.min(40, half);
        add('twi', noon - half); add('day', noon - half + k); add('day', noon + half - k); add('twi', noon + half);
      } else if (twi) {
        add('twi', noon);
      }
      if (twi >= 720) {
        add('twi', hi);
      } else if (twi > 0) {
        add('night', tHi);
      }
    }
    return st.length ? `linear-gradient(90deg, ${st.join(', ')})` : 'var(--wc-night)';
  }

  function wcCompute(date, tz, hour12, localDayNum, localOffMin, needDst = true) {
    const p = wcParts(date, tz);
    if (!p) return null;
    let hh = p.h, ampm = '';
    if (hour12) {
      ampm = p.h < 12 ? '上午' : '下午';
      hh = p.h % 12 || 12;
    }
    const hm = `${String(hh).padStart(2, '0')}:${String(p.mi).padStart(2, '0')}`;
    const dDiff = p.dayNum - localDayNum;
    const relMap = { '-2': '前天', '-1': '昨天', '0': '今天', '1': '明天', '2': '后天' };
    const rel = relMap[String(dDiff)] || '', md = `${p.mo}月${p.d}日 ${WC_WEEK[p.wdIdx]}`;
    const dateStr = rel ? `${rel} · ${md}` : md;
    const diffMin = p.offsetMin - localOffMin;
    const isLocal = tz === wcLocalTz();
    const diffStr = isLocal
      ? '本地时间'
      : (diffMin === 0 ? '与本地同区' : (diffMin > 0 ? `快 ${wcFmtHours(diffMin)}` : `慢 ${wcFmtHours(diffMin)}`));
    const phase = (p.h >= 7 && p.h <= 17) ? 'day' : ((p.h >= 5 && p.h < 7) || (p.h >= 18 && p.h <= 19) ? 'twi' : 'night');
    const dst = needDst ? wcIsDst(date, tz, p.offsetMin) : false;
    return { hm, ampm, rel, md, dateStr, diffStr, utcStr: wcFmtUtc(p.offsetMin), dst, phase, isLocal, mins: p.h * 60 + p.mi, dayNum: p.dayNum, offsetMin: p.offsetMin, ymd: new Date(p.dayNum * 86400000).toISOString().slice(0, 10) };
  }

  // 换算用的时刻：0 = 跟着现在走；拖动滑块后停在一个整刻钟上（不跟着现在走），5 分钟没再动自己回到现在
  const WC_QUARTER = 900000, WC_HALF_DAY = 43200000, WC_IDLE_BACK = 300000;
  const wcBase = () => Math.floor(Date.now() / WC_QUARTER) * WC_QUARTER;
  function wcSetAt(ms) {
    stTool.wcAt = ms && Math.abs(ms - wcBase()) <= WC_HALF_DAY ? ms : 0;
    stTool.wcAtSet = Date.now();
  }
  function wcTargetDate() {
    return new Date(stTool.wcAt || Date.now());
  }
  // 上一个 / 下一个整点（按本地钟面）
  function wcStepHour(dir) {
    const cur = stTool.wcAt || Date.now(), base = wcBase(), step = dir > 0 ? 1 : -1;
    // 从实际时间向前或向后找整点，兼顾 30/45 分时差和夏令时切换。
    let i = step > 0 ? Math.floor(cur / WC_QUARTER) : Math.ceil(cur / WC_QUARTER);
    for (let n = 0; n < 8; n++) {
      i += step;
      const t = i * WC_QUARTER;
      if (Math.abs(t - base) > WC_HALF_DAY) return;
      if (wcLocalParts(new Date(t)).mi === 0) { wcSetAt(t); return; }
    }
  }

  // ---- 各城市天气：接天气插件，本地那张和主页是同一份。页面开着才要，10 分钟问一次本机（服务端自己有缓存） ----
  let wcWxBusy = false;
  const wcWxTried = new Set();
  async function wcLoadWeather(force) {
    const age = Date.now() - stTool.wcWxAt;
    if (wcWxBusy || !wcSyncActivePage() || stTool.wcView === 'add') return;
    if (typeof pluginOn === 'function' && !pluginOn('weather')) {
      const had = Object.keys(stTool.wcWx).length > 0;
      if (had) {
        stTool.wcWx = {};
        wcWxTried.clear();
        stTool.wcWxAt = 0;
        updateWcTimes();
      }
      return;
    }
    const hasUntried = stTool.wcCities.some(tz => !wcWxTried.has(tz));
    const allHave = stTool.wcCities.every(tz => stTool.wcWx[tz]);
    if (!force && !hasUntried) {
      if (allHave ? age < 600000 : age < 300000) return;
    }
    wcWxBusy = true;
    stTool.wcWxAt = Date.now();
    const reqCities = stTool.wcCities.slice();
    try {
      const j = await apiGetCached('/api/home/worldclock/weather');
      if (j && j.on === false) stTool.wcWx = {};
      else if (j && j.items) stTool.wcWx = j.items;
      reqCities.forEach(tz => wcWxTried.add(tz));
    } catch (e) {
      stTool.wcWxAt -= 540000;      // 没拿到：一分钟后再试
    } finally {
      wcWxBusy = false;
    }
    if (wcSyncActivePage()) updateWcTimes();
  }

  // 那个时刻的天气：现在用实况，换算到后面的时间用逐小时预报；已经过去的时间没有，返回 null
  function wcWeatherAt(w, ms, live) {
    if (!w) return null;
    if (live && w.now && (w.now.at == null || (ms / 1000 - w.now.at >= -300 && ms / 1000 - w.now.at < 7200))) return w.now;
    if (w.interval === 10800) {
      const period = (w.hours || []).find(h => h[0] <= ms / 1000 && ms / 1000 < h[0] + w.interval);
      return period ? { temp: period[1], icon: period[2], text: period[3] } : null;
    }
    let best = null;
    for (const h of w.hours || []) if (!best || Math.abs(h[0] - ms / 1000) < Math.abs(best[0] - ms / 1000)) best = h;
    return best && Math.abs(best[0] - ms / 1000) <= (live ? 3600 : 2700) ? { temp: best[1], icon: best[2], text: best[3] } : null;
  }

  function wcScrubText() {
    if (!stTool.wcAt) return ['现在', '拖动滑块，换算别的时间'];
    const at = new Date(stTool.wcAt), mins = Math.round((stTool.wcAt - Math.floor(Date.now() / 60000) * 60000) / 60000);
    const x = wcCompute(at, wcLocalTz(), stTool.wcHour12, wcDayNum(new Date()), wcLocalParts(at).offsetMin, false);
    const when = x ? `本地${x.rel} ${x.ampm ? `${x.ampm} ` : ''}${x.hm}` : '换算中';
    return [when, mins ? `比现在${mins > 0 ? '晚' : '早'} ${wcFmtHours(mins)}` : '就是现在'];
  }

  async function ensureWorldClock(recheck = false) {
    if (stTool.wcLoaded && !recheck) return;
    if (!wcLoading) {
      const seq0 = wcSaveSeq;
      wcLoading = apiGetCached('/api/home/worldclock')
        .then(j => {
          if (seq0 === wcSaveSeq && j && Array.isArray(j.cities)) {
            stTool.wcCities = j.cities.slice();
            stTool.wcHour12 = !!j.hour12;
            if (j.local_tz) stTool.wcServerLocalTz = j.local_tz;
            stTool.wcLoaded = true;
          }
          wcLoading = null;
        })
        .catch(() => { wcLoading = null; });
    }
    return wcLoading;
  }

  async function postWorldClock(payload) {
    const seq = ++wcSaveSeq;
    try {
      const r = await api('/api/home/worldclock', payload);
      tlGetEtags.delete('/api/home/worldclock');
      tlGetEtags.delete('/api/home/worldclock/weather');
      if (seq !== wcSaveSeq) return null;
      if (r && Array.isArray(r.cities)) {
        const keep = new Set(r.cities);
        for (const tz of [...wcWxTried]) if (!keep.has(tz)) wcWxTried.delete(tz);
        stTool.wcCities = r.cities.slice();
        stTool.wcHour12 = !!r.hour12;
        if (r.local_tz) stTool.wcServerLocalTz = r.local_tz;
        if (!stTool.wcCities.length) stTool.wcManage = false;
        stTool.wcLoaded = true;
      }
      return r;
    } catch (e) {
      if (seq === wcSaveSeq) toast((e && e.message) || '保存世界时钟失败', 'error');
      return null;
    }
  }

  function stopWcTimer() {
    if (stTool.wcTimer) { clearTimeout(stTool.wcTimer); stTool.wcTimer = 0; }
  }

  function startWcTimer() {
    stopWcTimer();
    const now = new Date();
    const delay = 60000 - now.getSeconds() * 1000 - now.getMilliseconds() + 30;
    stTool.wcTimer = setTimeout(() => {
      stTool.wcTimer = 0;
      if (tlOpen() && $('toolPage').dataset.tool === 'worldclock') {
        updateWcTimes();
        wcLoadWeather();
        startWcTimer();
      }
    }, delay);
  }

  function wcLocalRef(nowReal, refTarget) {
    const nowP = wcLocalParts(nowReal);
    const refP = refTarget && refTarget !== nowReal ? wcLocalParts(refTarget) : nowP;
    return { localDayNum: nowP.dayNum, localOffMin: refP.offsetMin };
  }

  // ---- 昼夜地图：陆地点阵 144×55，每格 2.5°，左上角是西经 30°、北纬 80°（自己照经纬度描的轮廓） ----
  const WC_LAND = { w: 144, h: 55, lon: -30, lat: 80, step: 2.5, rows: 'f80030000000000000000000000000f9fffff800000000003f80000000000003c3f07ffff00000003007ffe000000000001800f007ffe0000000619fffffff0000040007e2ff03ffc0003fc03ffffffffffff03fffff87e3c3ff0c007fd7fffffffffffffe3fffffffe3e1fe1801f7fffffffffffffff01fffffff80c1f00003e7ffffffffffffe7c03ffffffe0600e00003e3fffffffffff808001e07fffc07e00000214fffffffffffe038001801ffffc7f00000f1fffffffffffff030000000ffffeff800003ffffffffffffff8000000007ffffffc00001ffffffffffffff0000000003fffffce00001fffffffffffffe0000000003fffffe000001ebf1e7fffffffcc000000003fffff000000f86efe7fffffff08000000003ffffe000000f10dff7ffffff208000000001ffffc00000067047ffffffff930000000001ffffc0000007f803ffffffff0e0000000000ffff8000000ffef3ffffffff8000000000007fff0000001ffffbffffffff8000000000003fc10000003ffffff3ffffff0000000000000f810000003ffffdfe1ffffe80000000000007800000007ffffeff0ffff80000000000000389c000007ffffefe07c7e000000000400001d81000007fffff7c0783e080000000000000780000007fffffe00301f0800000000000000e0000003fffffd003016040000000000000063c00001ffffff00001004000000000000003ff00000ffffff000008200000000000000007f8000000fffe000018600000000000000007fe000000fffc00001ce8000000000000000fff000000fff800000ce8400000000000000fffc00000fff0000004487c0000000000000ffff800007ff0000000001e0000000000000ffffc00007ff00000001c0f0000000000000ffffc00007ff0000000000000000000000007fff800007ff100000000e400000000000007fff800007ff300000007ec00000000000001fff000007fe30000000ffe00000000000000fff000007fc72000003fff00000000000000fff000003fc60000007fff80000000000000ffc000003f800000003fff80000000000000ff8000003f800000003fff80000000000000ff0000001f000000003fff80000000000001ff0000001e00000000383f80000000000001fe0000000000000000000f00400000000001f80000000000000000000200200000000001f00000000000000000000200400000000001e00000000000000000000000800000000003c000000000000000000000010000000000038000000000000000000000000000000000038000000000000000000000000000000000038000000000000000000000000000000000018000000000000000000000000000000000000000' };
  const WC_MAP_PAL = {
    dark: { sea: [[10, 16, 30], [22, 50, 76]], land: [[58, 74, 108], [244, 205, 118]], line: 'rgba(180,191,212,.8)', pin: '#84eefb', ring: '#0a101c' },
    light: { sea: [[150, 165, 194], [222, 236, 240]], land: [[78, 94, 132], [190, 132, 34]], line: 'rgba(40,44,52,.65)', pin: '#085c69', ring: '#ffffff' },
    // 窗景：不要蓝，海和卡片一个调子，只有白天的陆地是暖色
    vdark: { sea: [[24, 29, 46], [40, 47, 68]], land: [[86, 98, 128], [255, 212, 138]], line: 'rgba(214,220,234,.8)', pin: '#ffffff', ring: '#161a28' },
    vlight: { sea: [[204, 212, 222], [238, 242, 247]], land: [[128, 142, 160], [201, 132, 30]], line: 'rgba(40,52,64,.65)', pin: '#12212f', ring: '#ffffff' },
  };
  const wcMapLook = light => (document.documentElement.dataset.homeTheme === 'vista' ? 'v' : '') + (light ? 'light' : 'dark');
  let wcMapImg = null, wcPins = [];

  function wcMapXy(ll, W) {
    const c = W / WC_LAND.w;
    return { x: (((ll[1] - WC_LAND.lon) % 360) + 360) % 360 / WC_LAND.step * c, y: (WC_LAND.lat - ll[0]) / WC_LAND.step * c };
  }

  // 给每个城市的标签找位置：先贴着圆点放，挤了就往外挪（画图时从圆点拉一条短线过去）
  function wcPlacePins(pts, W, H) {
    const hit = (a, b, g) => a.x < b.x + b.w + g && a.x + a.w + g > b.x && a.y < b.y + b.h + g && a.y + a.h + g > b.y;
    const near = i => Math.min(...pts.map((p, j) => j === i ? 1e6 : Math.abs(p.x - pts[i].x) / 3 + Math.abs(p.y - pts[i].y)));
    const order = pts.map((_, i) => i).sort((a, b) => near(a) - near(b)), out = [];
    const dirs = [[1, 0], [-1, 0], [0, -1], [0, 1], [.8, -.8], [.8, .8], [-.8, -.8], [-.8, .8]];
    for (const i of order) {
      const p = pts[i];
      let best = null;
      for (const d of [11, 24, 42, 64, 92, 126]) {
        for (const [ux, uy] of dirs) {
          const b = { x: Math.round(p.x + ux * (d + p.w / 2) - p.w / 2), y: Math.round(p.y + uy * (d + p.h / 2) - p.h / 2), w: p.w, h: p.h };
          if (b.x < 3 || b.y < 3 || b.x + b.w > W - 3 || b.y + b.h > H - 3) continue;
          let cost = d + (ux < 0 ? 2 : 0) + (uy ? 3 : 0);
          out.forEach(o => { if (hit(b, o, 4)) cost += 1000; });
          pts.forEach((q, j) => {
            if (j === i) return;
            const dx = q.x - p.x, dy = q.y - p.y, far = Math.hypot(dx, dy) || 1;
            if (hit(b, { x: q.x - 8, y: q.y - 8, w: 16, h: 16 }, 0)) cost += 400;
            if (far < 70) cost += 40 * Math.max(0, (dx * ux + dy * uy) / far);      // 别朝着挨得近的点放，免得看混
          });
          if (!best || cost < best.cost) best = { ...b, cost };
        }
        if (best && best.cost < 400) break;
      }
      out[i] = best || { x: Math.max(3, Math.min(W - p.w - 3, Math.round(p.x - p.w / 2))), y: Math.max(3, Math.min(H - p.h - 3, Math.round(p.y + 11))), w: p.w, h: p.h };
    }
    return out;
  }

  function wcLayoutPins() {
    const box = $('wcMap');
    if (!box || !box.clientWidth) return;
    const W = box.clientWidth, H = box.clientHeight, els = [...box.querySelectorAll('[data-wcpin]')];
    const pts = els.map(el => ({ ...wcMapXy(wcCityMeta(el.dataset.wcpin).ll, W), w: el.offsetWidth, h: el.offsetHeight }));
    const at = wcPlacePins(pts, W, H);
    els.forEach((el, i) => { el.style.left = `${at[i].x}px`; el.style.top = `${at[i].y}px`; });
    wcPins = pts.map((p, i) => ({ x: p.x, y: p.y, box: at[i], local: els[i].classList.contains('is-local') }));
  }

  // 全是黑夜、全是白天的两张底图先画好留着：拖滑块时只算哪里是白天，把白天那张按深浅叠上去（一个个点重画要三百多毫秒）
  function wcMapLayers(cell, light) {
    const { w, h, rows } = WC_LAND, W = cell * w, H = cell * h, sig = `${cell}|${wcMapLook(light)}`;
    if (wcMapImg && wcMapImg.sig === sig) return wcMapImg;
    const mk = (a, b) => { const c = document.createElement('canvas'); c.width = a; c.height = b; return c; };
    const land = mk(w, h), lg = land.getContext('2d'), px = lg.createImageData(w, h), pal = WC_MAP_PAL[wcMapLook(light)];
    for (let i = 0; i < w * h; i++) px.data[i * 4 + 3] = parseInt(rows[i >> 2], 16) >> (3 - (i & 3)) & 1 ? 255 : 0;
    lg.putImageData(px, 0, 0);
    const paint = k => {
      const dot = mk(cell, cell), dg = dot.getContext('2d'), c = mk(W, H), g = c.getContext('2d');
      dg.fillStyle = `rgb(${pal.land[k]})`;
      dg.beginPath(); dg.arc(cell / 2, cell / 2, cell * .36, 0, 7); dg.fill();
      g.imageSmoothingEnabled = false;
      g.drawImage(land, 0, 0, W, H);                        // 陆地的格子
      g.globalCompositeOperation = 'source-in';             // 每格换成一个圆点
      g.fillStyle = g.createPattern(dot, 'repeat'); g.fillRect(0, 0, W, H);
      g.globalCompositeOperation = 'destination-over';      // 底下铺海
      g.fillStyle = `rgb(${pal.sea[k]})`; g.fillRect(0, 0, W, H);
      return c;
    };
    return wcMapImg = { sig, night: paint(0), day: paint(1), mix: mk(W, H), mask: mk(w, h) };
  }

  function wcDrawMap(ms) {
    const cv = $('wcMapCv');
    if (!cv || !cv.clientWidth) return;
    const { w, h, lon, lat, step } = WC_LAND, cell = Math.max(1, Math.floor(cv.clientWidth / w)), W = cell * w, H = cell * h;
    if (cv.width !== W || cv.height !== H) { cv.width = W; cv.height = H; }
    const light = document.documentElement.dataset.theme === 'light', pal = WC_MAP_PAL[wcMapLook(light)];
    const { night, day, mix, mask } = wcMapLayers(cell, light);
    const sun = wcSunPos(ms), R = Math.PI / 180, sd = Math.sin(sun.dec * R), cd = Math.cos(sun.dec * R);
    const cosH = [], sg = mask.getContext('2d'), img = sg.createImageData(w, h);
    for (let c = 0; c < w; c++) cosH.push(Math.cos((lon + (c + .5) * step - sun.lon) * R));
    for (let r = 0, i = 3; r < h; r++) {
      const la = (lat - (r + .5) * step) * R, a = Math.sin(la) * sd, b = Math.cos(la) * cd;
      for (let c = 0; c < w; c++, i += 4) img.data[i] = Math.max(0, Math.min(1, (a + b * cosH[c]) * 4.8 + .5)) * 255;      // 太阳在地平线下 6° 到上 6° 之间渐变
    }
    sg.putImageData(img, 0, 0);
    const x = mix.getContext('2d'), g = cv.getContext('2d');
    x.globalCompositeOperation = 'copy'; x.drawImage(mask, 0, 0, W, H);
    x.globalCompositeOperation = 'source-in'; x.drawImage(day, 0, 0);
    g.drawImage(night, 0, 0);
    g.drawImage(mix, 0, 0);
    const s = wcMapXy([sun.dec, sun.lon], W), sr = cell * 1.6;
    const glow = g.createRadialGradient(s.x, s.y, sr * .6, s.x, s.y, sr * 3.4);
    glow.addColorStop(0, 'rgba(255,214,110,.75)'); glow.addColorStop(1, 'rgba(255,214,110,0)');
    g.fillStyle = glow; g.beginPath(); g.arc(s.x, s.y, sr * 3.4, 0, 7); g.fill();
    g.fillStyle = '#ffd86b'; g.beginPath(); g.arc(s.x, s.y, sr, 0, 7); g.fill();
    const sx = W / cv.clientWidth, sy = H / (cv.clientHeight || H);
    g.lineWidth = 2 * Math.max(1, sx);
    for (const p of wcPins) {
      const b = p.box, ex = Math.max(b.x + 6, Math.min(b.x + b.w - 6, p.x)), ey = Math.max(b.y + 6, Math.min(b.y + b.h - 6, p.y));
      g.strokeStyle = pal.line; g.beginPath(); g.moveTo(p.x * sx, p.y * sy); g.lineTo(ex * sx, ey * sy); g.stroke();
    }
    for (const p of wcPins) {
      g.fillStyle = pal.ring; g.beginPath(); g.arc(p.x * sx, p.y * sy, 7 * sx, 0, 7); g.fill();
      g.fillStyle = pal.pin; g.beginPath(); g.arc(p.x * sx, p.y * sy, 5 * sx, 0, 7); g.fill();
    }
  }

  // 地图下面那句话：哪里正午、哪里半夜、这个季节哪边白天长
  function wcMapNote(ms) {
    const sun = wcSunPos(ms);
    const at = lon => {
      let best = null;
      for (const c of WC_CITIES) {
        const d = Math.abs(wcWrap180(c.ll[1] - lon));
        if (!best || d < best[0]) best = [d, c.zh.split(' / ')[0]];
      }
      const l = wcWrap180(lon);
      return best[0] <= 9 ? `${best[1]}一带` : (l > -60 && l < 0 ? '大西洋上' : '太平洋上');
    };
    const season = Math.abs(sun.dec) < 2 ? '南北半球昼夜差不多长' : (sun.dec > 0 ? '北半球昼长夜短' : '北半球昼短夜长');
    return `正午在${at(sun.lon)} · 半夜在${at(sun.lon + 180)} · ${season}`;
  }

  const wcPut = (root, sel, txt) => {
    const el = root.querySelector(sel);
    if (el && el.textContent !== txt) el.textContent = txt;
  };

  // 当天的最高 / 最低温；预报没包住眼前的气温时把它也算进去（凌晨常见：预报最低 22°，现在 19°）
  function wcDayRange(w, ymd, temp) {
    const d = w.days && w.days[ymd];
    return d ? `${Math.max(d[1], temp)}° / ${Math.min(d[0], temp)}°` : '';
  }

  // 卡片右边的天气：图标和主页用同一套。没有天气（插件关了、断网、换算到过去的时间）就画太阳或月亮
  function wcFillWeather(box, w, x, sky, phase, date) {
    if (!box) return;
    const n = wcWeatherAt(w, date.getTime(), !stTool.wcAt), range = n ? wcDayRange(w, x.ymd, n.temp) : '';
    const none = { day: '白天', twi: x.mins < sky.noon ? '天蒙蒙亮' : '天快黑了', night: '夜里' }[phase];
    const more = n ? [n.feels != null ? `体感 ${n.feels}°` : '', n.humidity != null ? `湿度 ${n.humidity}%` : ''].filter(Boolean).join(' · ') : '';
    const forecast = n && (n !== w.now || n.source === 'met_no' || n.source === 'seven_timer');
    const label = n ? (forecast ? '预报 · ' : '') + (n.text || '--') : none;
    const key = n ? `${n.icon}|${n.temp}|${label}|${range}|${more}` : phase + none;
    if (box._k === key) return;
    box._k = key;
    box.classList.toggle('none', !n);
    const pic = n ? n.icon : phase;
    if (box._pic !== pic) {
      box._pic = pic;
      box.querySelector('.wc-wx-i').innerHTML = n ? wIcon(n.icon) : { day: ICO_SUN, twi: ICO_TWI, night: ICO_MOON }[phase];
    }
    wcPut(box, '.wc-wx-t', n ? `${n.temp}°` : '');
    wcPut(box, '.wc-wx-d', label);
    wcPut(box, '.wc-wx-r', range);
    wcPut(box, '.wc-wx-x', more);
  }

  function wcFillCard(card, date, calc) {
    const tz = card.dataset.wctz, x = calc(tz);
    if (!x) return;
    const sky = wcSky(tz, x.dayNum, x.offsetMin), phase = wcPhase(x.mins, sky);
    for (const p of ['day', 'twi', 'night']) card.classList.toggle(p, p === phase);
    wcPut(card, '.wc-hm', x.hm);
    wcPut(card, '.wc-ampm', x.ampm);
    const wx = stTool.wcWx[tz];
    wcPut(card, '.wc-diff', x.isLocal && wx && wx.city ? `本地 · ${wx.city}` : x.diffStr);      // 本地这张的天气和日出是主页那个城市的，写明是哪里
    wcPut(card, '.wc-rel', x.rel);
    wcPut(card, '.wc-md', x.md);
    const rel = card.querySelector('.wc-rel');
    if (rel) rel.classList.toggle('off', x.rel !== '今天');
    const stat = card.querySelector('.wc-stat');
    if (stat) {
      const [cls, txt] = x.isLocal ? ['', ''] : wcCallHint(Math.floor(x.mins / 60));
      stat.className = `wc-stat ${cls}`;
      if (stat.textContent !== txt) stat.textContent = txt;
    }
    wcFillWeather(card.querySelector('.wc-wx'), wx, x, sky, phase, date);
    const band = card.querySelector('.wc-band');
    if (band) {
      const t0 = wcBase() - WC_HALF_DAY, axis = stTool.wcView === 'map';      // 地图下面的长条和滑块共用一根时间轴
      const css = wcBandCss(axis ? [-1, 0, 1, 2].map(k => {
        const dn = Math.floor((t0 + x.offsetMin * 60000) / 86400000) + k, s = wcSky(tz, dn, x.offsetMin);
        return { ...s, noon: s.noon + dn * 1440 - x.offsetMin - t0 / 60000 };
      }) : [-1, 0, 1].map(k => ({ ...sky, noon: sky.noon + k * 1440 })));
      if (band._bg !== css) { band._bg = css; band.style.background = css; }
      band.firstElementChild.style.left = `${(axis ? (date.getTime() - t0) / 864000 : x.mins / 14.4).toFixed(2)}%`;
    }
    const rise = !sky.real ? '' : (sky.half >= 720 ? '极昼' : (sky.half ? `${sky.home ? '本地' : ''}日出 ${wcHm(sky.noon - sky.half, stTool.wcHour12)}` : '极夜'));
    wcPut(card, '.wc-rise', rise);
    wcPut(card, '.wc-utc', x.dst ? `${x.utcStr} · 夏令时` : x.utcStr);
    wcPut(card, '.wc-len', sky.real && sky.half && sky.half < 720 ? `白天 ${wcFmtSpan(sky.half * 2)}` : '');
    wcPut(card, '.wc-set', sky.real && sky.half && sky.half < 720 ? `日落 ${wcHm(sky.noon + sky.half, stTool.wcHour12)}` : '');
  }

  const wcFmtSpan = mins => { const m = Math.round(mins), h = Math.floor(m / 60); return m % 60 ? `${h} 小时 ${m % 60} 分` : `${h} 小时`; };

  // 滑块上面的刻度写本地钟点，每 3 小时一个字，零点写「今天 / 明天」
  function wcFillScrub() {
    const stat = $('wcScrubStat'), sld = $('wcSlider'), ruler = $('wcRuler'), on = !!stTool.wcAt;
    if (!stat || !sld || !ruler) return;
    const [a, b] = wcScrubText(), base = wcBase();
    wcPut(stat, 'b', a);
    wcPut(stat, 'span', b);
    stat.classList.toggle('preview', on);
    $('wcNowBtn').classList.toggle('wc-on', on);
    $('tlWcPane').classList.toggle('wc-away', on);
    const v = String(on ? Math.round((stTool.wcAt - base) / WC_QUARTER) * 15 : 0);
    if (sld.value !== v) sld.value = v;
    const key = `${base}|${stTool.wcHour12}|${wcLocalTz()}`;
    if (ruler.dataset.k === key) return;
    ruler.dataset.k = key;
    const t0 = base - WC_HALF_DAY, today = wcDayNum(new Date());
    let html = '<i class="now" style="left:50%"></i>';
    for (let t = t0; t <= t0 + 86400000;) {
      const { h, mi, dayNum } = wcLocalParts(new Date(t));
      const pos = (t - t0) / 864000, big = h % 3 === 0;
      t += (60 - mi) * 60000;
      if (mi !== 0) continue;
      const day = dayNum - today;
      const txt = !h ? (day > 0 ? '明天' : '今天') : (stTool.wcHour12 ? (h === 12 ? '中午' : `${h < 12 ? '上午' : '下午'}${h % 12}点`) : `${h}:00`);
      html += `<i class="${big ? 'big' : ''}" style="left:${pos.toFixed(2)}%"></i>`;
      if (big && pos > 2.5 && pos < 97.5) html += `<b class="${h ? '' : 'day'}" style="left:${pos.toFixed(2)}%">${txt}</b>`;
    }
    ruler.innerHTML = html;
  }

  function wcFillMap(date, calc) {
    document.querySelectorAll('#wcMap [data-wcpin]').forEach(pin => {
      const tz = pin.dataset.wcpin, x = calc(tz);
      if (!x) return;
      const phase = wcPhase(x.mins, wcSky(tz, x.dayNum, x.offsetMin));
      for (const p of ['day', 'twi', 'night']) pin.classList.toggle(p, p === phase);
      wcPut(pin, 'span', x.ampm ? `${x.ampm} ${x.hm}` : x.hm);
    });
    wcDrawMap(date.getTime());
    const note = $('wcMapNote');
    if (note) note.textContent = wcMapNote(date.getTime());
  }

  let wcRaf = 0;
  function wcQueueUpdate() {      // 拖滑块时一帧最多重画一次
    if (!wcRaf) wcRaf = requestAnimationFrame(() => { wcRaf = 0; updateWcTimes(); });
  }

  function updateWcTimes() {
    $('tlWcPane').classList.toggle('h12', stTool.wcHour12);
    if (stTool.wcAt && (Date.now() - stTool.wcAtSet > WC_IDLE_BACK || Math.abs(stTool.wcAt - wcBase()) > WC_HALF_DAY)) stTool.wcAt = 0;
    const nowReal = new Date();
    const target = wcTargetDate();
    const { localDayNum, localOffMin } = wcLocalRef(nowReal, target);
    wcFillScrub();
    const seen = new Map();      // 竖屏地图下面还有一排长条，同一个城市只算一次
    const calc = tz => {
      if (!seen.has(tz)) seen.set(tz, wcCompute(target, tz, stTool.wcHour12, localDayNum, localOffMin));
      return seen.get(tz);
    };
    document.querySelectorAll('#wcGrid [data-wctz]').forEach(card => wcFillCard(card, target, calc));
    if ($('wcMap')) wcFillMap(target, calc);
    const pickRef = wcLocalRef(nowReal, nowReal);
    document.querySelectorAll('#wcPickGrid [data-wcpick]').forEach(btn => {
      const tz = btn.dataset.wcpick;
      const info = wcCompute(nowReal, tz, stTool.wcHour12, pickRef.localDayNum, pickRef.localOffMin, false);
      if (!info) return;
      const sub = btn.querySelector('.wc-pick-l span');
      if (sub) sub.textContent = `${wcCityMeta(tz).country} · ${info.utcStr}`;
      const b = btn.querySelector('.wc-pick-r b');
      if (b) b.textContent = info.ampm ? `${info.ampm} ${info.hm}` : info.hm;
    });
  }

  function wcCardHtml(tz, i, total) {
    const meta = wcCityMeta(tz), q = esc(tz);
    const acts = stTool.wcManage ? `
      <div class="wc-acts">
        <button type="button" class="wc-act-b" data-wcmv="${q}" data-wcto="0"${i === 0 ? ' disabled' : ''}>排最前</button>
        <button type="button" class="wc-act-b" data-wcmv="${q}" data-wcdir="-1" aria-label="往前移一位"${i === 0 ? ' disabled' : ''}>←</button>
        <button type="button" class="wc-act-b" data-wcmv="${q}" data-wcdir="1" aria-label="往后移一位"${i === total - 1 ? ' disabled' : ''}>→</button>
        <button type="button" class="wc-act-b del" data-wcdel="${q}">删除</button>
      </div>` : '';
    return `<article class="wc-card${tz === wcLocalTz() ? ' is-local' : ''}" data-wctz="${q}">
      <div class="wc-name${meta.zh.length > 8 ? ' long' : ''}"><b class="wc-city">${esc(meta.zh)}</b><span class="wc-country">${esc(meta.country)}</span></div>
      <span class="wc-diff"></span>
      <div class="wc-time num"><b class="wc-hm"></b><span class="wc-ampm"></span></div>
      <div class="wc-wx"><span class="wc-wx-i"></span><b class="wc-wx-t num"></b><div class="wc-wx-l"><span class="wc-wx-d"></span><span class="wc-wx-r num"></span><span class="wc-wx-x num"></span></div></div>
      <div class="wc-date"><b class="wc-rel"></b><span class="wc-md"></span></div>
      <span class="wc-stat"></span>
      <div class="wc-band"><i></i></div>
      <div class="wc-sun num"><span class="wc-rise"></span><span class="wc-len"></span><span class="wc-utc"></span><span class="wc-set"></span></div>${acts}
    </article>`;
  }

  // 按城市个数选排法：wl- 横屏，wp- 竖屏（尺寸在 study_tools.css）。最后一行有空格时补一块「添加城市」
  function wcGridHtml() {
    const n = stTool.wcCities.length, cards = stTool.wcCities.map((tz, i) => wcCardHtml(tz, i, n)).join('');
    if (stTool.wcManage) return `<div class="wc-grid mg" id="wcGrid">${cards}</div>`;
    const wl = n <= 4 ? n : (n <= 6 ? 6 : (n <= 9 ? 'c' : 'c wl-s')), wp = n <= 4 ? n : (n <= 6 ? 6 : (n <= 8 ? 8 : (n <= 10 ? 'c' : 'c wp-s')));
    const gapL = n > 4 && n % 3 !== 0, gapP = n > 4 && n % 2 !== 0;
    const tile = n < 16 && (gapL || gapP) ? `<button type="button" class="wc-addtile${gapL ? ' l' : ''}${gapP ? ' p' : ''}" id="wcAddTile"><b>+</b><span>添加城市</span></button>` : '';
    return `<div class="wc-grid wl-${wl} wp-${wp}" id="wcGrid">${cards}${tile}</div>`;
  }

  const wcScrubHtml = () => `
        <section class="tl-card wc-scrub-card" aria-label="跨时区时间换算滑块">
          <div class="wc-scrub-stat" id="wcScrubStat"><b></b><span></span></div>
          <div class="wc-scrub-btns" id="wcScrubBtns">
            <button type="button" class="tl-tag" id="wcNowBtn">回到现在</button>
            <button type="button" class="tl-tag" data-wcstep="-60">上个整点</button>
            <button type="button" class="tl-tag" data-wcstep="60">下个整点</button>
          </div>
          <div class="wc-range-row">
            <div class="wc-ruler num" id="wcRuler" aria-hidden="true"></div>
            <input type="range" class="wc-slider" id="wcSlider" min="-720" max="720" step="15" value="0" aria-label="拖动换算各地时间">
          </div>
        </section>`;

  function wcMapHtml() {
    const ltz = wcLocalTz();
    const pins = stTool.wcCities.filter(tz => wcCityMeta(tz).ll).map(tz =>
      `<div class="wc-pin${tz === ltz ? ' is-local' : ''}" data-wcpin="${esc(tz)}"><b>${esc(wcCityMeta(tz).zh.split(' / ')[0])}</b><span class="num">${stTool.wcHour12 ? '下午 00:00' : '00:00'}</span></div>`).join('');
    const n = stTool.wcCities.length;
    return `
        <section class="tl-card wc-map-card${n > 8 ? ' many' : ''}" aria-label="昼夜地图">
          <div class="wc-map" id="wcMap"><canvas id="wcMapCv"></canvas>${pins}</div>
          <div class="wc-map-ft"><span class="wc-key day">白天</span><span class="wc-key night">黑夜</span><span class="wc-map-note" id="wcMapNote"></span></div>
        </section>
        <div class="tl-scroll wc-rows-wrap" data-sk="wc-rows"><div class="wc-grid rows" id="wcGrid" style="--wc-n:${n}">${stTool.wcCities.map((tz, i) => wcCardHtml(tz, i, n)).join('')}</div></div>`;
  }

  function wcLearnCityWords() {
    if (wcKbLearned) return;
    wcKbLearned = true;
    const words = [];
    for (const c of WC_CITIES) {
      for (const part of String(c.zh || '').split('/')) {
        const w = part.trim();
        if (w && w.length >= 2) words.push(w);
      }
      const country = String(c.country || '').trim();
      if (country && country.length >= 2) words.push(country);
    }
    kbLearnWords(words);
  }

  function wcSyncActivePage() {
    return tlOpen() && $('toolPage').dataset.tool === 'worldclock';
  }

  function renderWcPane(opt) {
    const pane = $('tlWcPane');
    if (!pane) return;
    const nowReal = new Date();
    if (stTool.wcView !== 'map') wcMapImg = null;      // 地图底图有几兆，不看地图就还回去
    const topBar = `
      <div class="tl-subbar wc-bar" id="wcTopBar">
        <div class="wc-bar-l">
          <button type="button" class="tl-subpill${stTool.wcView === 'clocks' ? ' wc-on' : ''}" data-wcv="clocks">我的时钟 (${stTool.wcCities.length})</button>
          <button type="button" class="tl-subpill${stTool.wcView === 'map' ? ' wc-on' : ''}" data-wcv="map">昼夜地图</button>
          <button type="button" class="tl-subpill${stTool.wcView === 'add' ? ' wc-on' : ''}" data-wcv="add">+ 添加城市</button>
        </div>
        <div class="wc-bar-r">
          <span class="tl-seg wc-seg" role="group" aria-label="小时制">
            <button type="button" class="tl-seg-b${!stTool.wcHour12 ? ' on' : ''}" data-wch12="0">24h</button>
            <button type="button" class="tl-seg-b${stTool.wcHour12 ? ' on' : ''}" data-wch12="1">12h</button>
          </span>
          ${stTool.wcView === 'clocks' && stTool.wcCities.length ? `<button type="button" class="tl-tag${stTool.wcManage ? ' wc-on' : ''}" id="wcManageBtn">${stTool.wcManage ? '完成' : '排序删除'}</button>` : ''}
        </div>
      </div>`;

    if (stTool.wcView === 'add') {
      wcLearnCityWords();
      let wcComp = '';
      const cats = [
        ['hot', '热门城市'],
        ['all', `全部 ${WC_CITIES.length}`],
        ['asia', '亚洲'],
        ['eu', '欧洲'],
        ['am', '美洲'],
        ['other', '大洋洲 / 中东非洲'],
      ];
      const q = stTool.wcQuery.trim().toLowerCase();
      const buildPickHtml = () => {
        const pickNow = new Date();
        const pickRef = wcLocalRef(pickNow, pickNow);
        const qNow = (stTool.wcQuery + wcComp).trim().toLowerCase();
        const addedSet = new Set(stTool.wcCities);
        const list = WC_CITIES.filter(c => {
          if (qNow) return c.zh.toLowerCase().includes(qNow) || c.en.toLowerCase().includes(qNow) || c.country.toLowerCase().includes(qNow) || c.py.toLowerCase().includes(qNow) || c.tz.toLowerCase().includes(qNow);
          return stTool.wcAddGrp === 'all' || c.grp.includes(stTool.wcAddGrp);
        });
        if (qNow && list.length < 18 && WC_ALL_IANA.length) {
          const seenTz = new Set(list.map(c => c.tz));
          for (const tz of WC_ALL_IANA) {
            if (seenTz.has(tz) || !tz.includes('/')) continue;
            if (tz.toLowerCase().replace(/_/g, ' ').includes(qNow) || tz.toLowerCase().includes(qNow)) {
              seenTz.add(tz);
              list.push(wcCityMeta(tz));
              if (list.length >= 24) break;
            }
          }
        }
        return list.length ? `<div class="wc-pick-grid" id="wcPickGrid">${list.map(c => {
          const added = addedSet.has(c.tz);
          const info = wcCompute(pickNow, c.tz, stTool.wcHour12, pickRef.localDayNum, pickRef.localOffMin, false);
          const tDisp = info ? (info.ampm ? `${info.ampm} ${info.hm}` : info.hm) : '--:--';
          return `<button type="button" class="wc-pick-item${added ? ' added' : ''}" data-wcpick="${esc(c.tz)}">
            <div class="wc-pick-l"><b>${esc(c.zh)}</b><span>${esc(c.country)} · ${esc(info ? info.utcStr : c.tz)}</span></div>
            <div class="wc-pick-r"><b class="num">${esc(tDisp)}</b><em>${added ? '已添加' : '+ 添加'}</em></div>
          </button>`;
        }).join('')}</div>` : '<div class="tl-empty">没有匹配的城市，可试输入国家名或英文时区名</div>';
      };
      paint(pane, topBar + `
        <section class="tl-card wc-add-card">
          <div class="wc-add-top">
            <input type="text" class="wc-search" id="wcSearchInp" maxlength="32" data-kb-lang="zh" enterkeyhint="search" autocomplete="off" spellcheck="false" value="${esc(stTool.wcQuery)}" placeholder="输入城市、国家或拼音，如 海法 / 旧金山 / London / niuyue…">
            <button type="button" class="tl-tag" id="wcSearchClr" style="display:${q ? 'inline-flex' : 'none'}">清空</button>
            <button type="button" class="tl-tag" id="wcResetBtn">恢复默认 6 城</button>
          </div>
          <div class="wc-cat-bar" id="wcCatBar">
            ${cats.map(([id, lbl]) => `<button type="button" class="tl-tag${!q && stTool.wcAddGrp === id ? ' wc-on' : ''}" data-wcg="${id}">${esc(lbl)}</button>`).join('')}
          </div>
          <div class="tl-scroll" id="wcPickWrap" data-sk="wc-add">${buildPickHtml()}</div>
        </section>`, opt);

      bindWcTopBar();
      const refreshPick = () => {
        const wrap = $('wcPickWrap');
        if (wrap) wrap.innerHTML = buildPickHtml();
        const hasQ = !!(stTool.wcQuery + wcComp).trim();
        const clr = $('wcSearchClr');
        if (clr) clr.style.display = hasQ ? 'inline-flex' : 'none';
        const cb = $('wcCatBar');
        if (cb) {
          cb.querySelectorAll('[data-wcg]').forEach(b => b.classList.toggle('wc-on', !hasQ && stTool.wcAddGrp === b.dataset.wcg));
        }
      };
      const inp = $('wcSearchInp');
      const blurSearch = () => { if (inp && document.activeElement === inp) inp.blur(); };
      if (inp) {
        inp.addEventListener('input', () => {
          wcComp = '';
          stTool.wcQuery = inp.value;
          refreshPick();
        });
        inp.addEventListener('tskb-compose', e => {
          wcComp = String((e && e.detail && e.detail.text) || '');
          refreshPick();
        });
        inp.addEventListener('blur', () => {
          if (wcComp) {
            wcComp = '';
            refreshPick();
          }
        });
      }
      if ($('wcSearchClr')) bindFastPress($('wcSearchClr'), () => {
        wcComp = '';
        stTool.wcQuery = '';
        if (inp) inp.value = '';
        refreshPick();
      });
      if ($('wcResetBtn')) bindFastPress($('wcResetBtn'), async () => {
        blurSearch();
        // 自己排过的城市一点就全没了，所以要点两下
        const mine = stTool.wcCities.some(tz => !WC_HOME6.includes(tz)) || stTool.wcCities.some((tz, i) => tz !== WC_HOME6[i]);
        const btn = $('wcResetBtn');
        if (stTool.wcCities.length && mine && !wcResetArmTimer) {
          btn.textContent = `再点一下，换掉现在的 ${stTool.wcCities.length} 个`;
          wcResetArmTimer = setTimeout(() => { wcResetArmTimer = 0; if (btn.isConnected) btn.textContent = '恢复默认 6 城'; }, 3000);
          return;
        }
        clearTimeout(wcResetArmTimer); wcResetArmTimer = 0;
        const r = await postWorldClock({ action: 'reset' });
        if (r && wcSyncActivePage()) { toast('已恢复默认 6 个城市'); renderWcPane({ keep: true }); }
      });
      fastTap($('wcCatBar'), '[data-wcg]', el => {
        blurSearch();
        wcComp = '';
        stTool.wcQuery = '';
        stTool.wcAddGrp = el.dataset.wcg;
        if (inp) inp.value = '';
        refreshPick();
      });
      let wcPickBusy = false;
      if ($('wcPickWrap')) $('wcPickWrap').addEventListener('click', async e => {
        if (wcPickBusy) return;
        const btn = e.target.closest('[data-wcpick]');
        if (!btn) return;
        const tz = btn.dataset.wcpick;
        const exists = stTool.wcCities.includes(tz);
        if (!exists && stTool.wcCities.length >= 16) { toast('最多添加 16 个城市'); return; }
        wcPickBusy = true;
        try {
          const r = await postWorldClock({ action: exists ? 'remove' : 'add', tz });
          if (!r || !wcSyncActivePage()) return;
          toast(exists ? `已移除 ${wcCityMeta(tz).zh}` : `已添加 ${wcCityMeta(tz).zh}`);
          if (stTool.wcView !== 'add') {
            renderWcPane({ keep: true });
            return;
          }
          refreshPick();
          const tabBtn = document.querySelector('#wcTopBar [data-wcv="clocks"]');
          if (tabBtn) tabBtn.textContent = `我的时钟 (${stTool.wcCities.length})`;
        } finally { wcPickBusy = false; }
      });
      return;
    }

    const total = stTool.wcCities.length, onMap = stTool.wcView === 'map';
    if (!total && stTool.wcManage) stTool.wcManage = false;
    const empty = '<div class="tl-empty">还没有添加城市<div class="tl-hrow"><button type="button" class="tl-retry" id="wcEmptyAdd">去添加城市</button><button type="button" class="tl-tag" id="wcEmptyReset">恢复默认 6 城</button></div></div>';
    const body = total && onMap ? wcMapHtml() : `<div class="tl-scroll wc-grid-wrap" data-sk="wc-main">${total ? wcGridHtml() : empty}</div>`;
    paint(pane, topBar + `
      <div class="wc-main">${body}${total && !stTool.wcManage ? wcScrubHtml() : ''}
      </div>`, opt);

    bindWcTopBar();
    wcLayoutPins();
    updateWcTimes();
    wcLoadWeather();
    const sld = $('wcSlider');
    if (sld) sld.addEventListener('input', () => {
      const v = +sld.value || 0;
      wcSetAt(v ? wcBase() + v * 60000 : 0);
      wcQueueUpdate();
    });
    if ($('wcNowBtn')) bindFastPress($('wcNowBtn'), () => {
      if (!stTool.wcAt) return;
      wcSetAt(0);
      updateWcTimes();
    });
    fastTap($('wcScrubBtns'), '[data-wcstep]', el => {
      wcStepHour(+el.dataset.wcstep > 0 ? 1 : -1);
      updateWcTimes();
    });
    const goAdd = () => { stTool.wcView = 'add'; stTool.wcManage = false; renderWcPane(); };
    if ($('wcEmptyAdd')) bindFastPress($('wcEmptyAdd'), goAdd);
    if ($('wcAddTile')) $('wcAddTile').addEventListener('click', goAdd);
    if ($('wcEmptyReset')) bindFastPress($('wcEmptyReset'), async () => {
      const r = await postWorldClock({ action: 'reset' });
      if (r && wcSyncActivePage()) renderWcPane();
    });
    let wcManageBusy = false;
    if ($('wcGrid')) $('wcGrid').addEventListener('click', async e => {
      if (wcManageBusy) return;
      const del = e.target.closest('[data-wcdel]');
      if (del) {
        wcManageBusy = true;
        try {
          const tz = del.dataset.wcdel;
          const r = await postWorldClock({ action: 'remove', tz });
          if (r && wcSyncActivePage()) { toast(`已移除 ${wcCityMeta(tz).zh}`); renderWcPane({ keep: true }); }
        } finally { wcManageBusy = false; }
        return;
      }
      const mv = e.target.closest('[data-wcmv]');
      if (mv && !mv.disabled) {
        wcManageBusy = true;
        try {
          const where = mv.dataset.wcto === undefined ? { dir: +mv.dataset.wcdir } : { to: +mv.dataset.wcto };
          const r = await postWorldClock({ action: 'move', tz: mv.dataset.wcmv, ...where });
          if (r && wcSyncActivePage()) renderWcPane({ keep: true });
        } finally { wcManageBusy = false; }
      }
    });
  }

  function bindWcTopBar() {
    fastTap($('wcTopBar'), '[data-wcv]', el => {
      if (stTool.wcView === el.dataset.wcv) return;
      const actEl = document.activeElement;
      if ($('tlWcPane') && $('tlWcPane').contains(actEl) && typeof actEl.blur === 'function') actEl.blur();
      stTool.wcView = el.dataset.wcv;
      if (stTool.wcView !== 'clocks') stTool.wcManage = false;
      renderWcPane();
    });
    fastTap($('wcTopBar'), '[data-wch12]', async el => {
      const next = el.dataset.wch12 === '1';
      if (stTool.wcHour12 === next) return;
      const prev = stTool.wcHour12;
      stTool.wcHour12 = next;
      const syncH12Ui = () => {
        document.querySelectorAll('#wcTopBar [data-wch12]').forEach(b => b.classList.toggle('on', (b.dataset.wch12 === '1') === stTool.wcHour12));
        document.querySelectorAll('#wcMap .wc-pin span').forEach(el => { el.textContent = stTool.wcHour12 ? '下午 00:00' : '00:00'; });
        wcLayoutPins();      // 「上午 / 下午」让标签变宽，位置要重新排
        updateWcTimes();
      };
      syncH12Ui();
      const seqSent = wcSaveSeq + 1;
      const r = await postWorldClock({ action: 'set_hour12', hour12: next });
      if (!r && wcSyncActivePage() && wcSaveSeq === seqSent) {
        stTool.wcHour12 = prev;
        syncH12Ui();
      }
    });
    if ($('wcManageBtn')) bindFastPress($('wcManageBtn'), () => {
      stTool.wcManage = !stTool.wcManage;
      renderWcPane({ keep: true });
    });
  }

  window.resetWorldClockPreview = () => {
    stTool.wcAt = 0;
    schedDrafts.clear();
    disarmClear();
    stTool.scEdit = false;   // 离开工具箱就退出排课，下次进来碰一下格子不会改到课表
    // 潮汐也一样：离开工具箱就回到今天、现在（在工具箱里换标签再回来还留着）
    stTool.tdScrubMin = null;
    const today = tdIsoDate(0);
    if (stTool.tdDate && stTool.tdDate !== today) { stTool.tdDate = today; stTool.tdData = null; }
  };
  window.syncWorldClockTheme = () => {
    wcMapImg = null;
    if (wcSyncActivePage() && $('wcMap')) wcDrawMap(wcTargetDate().getTime());
  };
  window.addEventListener('resize', () => {      // 转屏：地图换尺寸，标签重新找位置
    if (wcSyncActivePage() && $('wcMap')) { wcLayoutPins(); updateWcTimes(); }
    if (tlOpen() && $('toolPage').dataset.tool === 'tide' && stTool.tdView === 'chart' && stTool.tdData) {
      syncTideSvgAspect();
    }
  });

  window.cancelStudyIme = () => {
    if (dcIme && dcIme.py) { setDictPy(''); return true; }
    return false;
  };
  let wcResetArmTimer = 0;
  window.stopStudyAudio = stopDictAudio;
  window.stopStudyTools = () => {
    if (dcIme && dcIme.py) setDictPy('');
    clearTimeout(dictTimer);
    dictTimer = 0;
    stTool.lookupSeq++;
    disarmClear();
    stopDictAudio(true);
    stopFxTimer();
    stopWcTimer();
    stopTideTimer();
    clearTimeout(tideSearchTimer);
    tideSearchTimer = 0;
    clearTimeout(wcResetArmTimer);
    wcResetArmTimer = 0;
    if (wcRaf) { cancelAnimationFrame(wcRaf); wcRaf = 0; }
    if (tideDragRaf) { cancelAnimationFrame(tideDragRaf); tideDragRaf = 0; }
    wcMapImg = null;
  };
  window.resumeStudyTools = () => {
    if (!tlOpen()) return;
    const tool = $('toolPage').dataset.tool;
    if (tool === 'tide') {
      startTideTimer();
      const prevSig = JSON.stringify([stTool.tdActive, stTool.tdStations]);
      ensureTideConfig(true).then(() => {
        if (!tlOpen() || $('toolPage').dataset.tool !== 'tide') return;
        const changed = JSON.stringify([stTool.tdActive, stTool.tdStations]) !== prevSig;
        if (changed) stTool.tdData = null;
        if (changed || tdRollDay() || !stTool.tdData) {
          loadTideData(false);
        } else if (stTool.tdScrubMin === null) {
          updateTideCursorDom(true);
        }
      });
      return;
    }
    if (tool === 'worldclock') {
      startWcTimer();
      updateWcTimes();
      wcLoadWeather();
      const seq0 = wcSaveSeq;
      const prevSig = JSON.stringify([stTool.wcHour12, stTool.wcCities, stTool.wcServerLocalTz || '']);
      apiGetCached('/api/home/worldclock').then(j => {
        if (seq0 !== wcSaveSeq || !j || !Array.isArray(j.cities)) return;
        stTool.wcCities = j.cities.slice();
        stTool.wcHour12 = !!j.hour12;
        if (j.local_tz) stTool.wcServerLocalTz = j.local_tz;
        stTool.wcLoaded = true;
        if (wcSyncActivePage() && JSON.stringify([stTool.wcHour12, stTool.wcCities, stTool.wcServerLocalTz || '']) !== prevSig) {
          if (stTool.wcView === 'add' && $('wcSearchInp') && document.activeElement === $('wcSearchInp')) {
            const tabBtn = document.querySelector('#wcTopBar [data-wcv="clocks"]');
            if (tabBtn) tabBtn.textContent = `我的时钟 (${stTool.wcCities.length})`;
          } else {
            renderWcPane({ keep: true });
          }
        }
      }).catch(() => {});
      return;
    }
    if (tool === 'sched') {
      ensureSchedules();
      return;
    }
    if (tool === 'dict') {
      const prevVc = JSON.stringify(stTool.vocab);
      ensureVocab(true).then(() => {
        if (!tlOpen() || $('toolPage').dataset.tool !== 'dict') return;
        if (JSON.stringify(stTool.vocab) !== prevVc) {
          if (stTool.dictTab === 'vocab') renderDictPane({ keep: true });
          else syncVocabUi();
        }
      });
      return;
    }
    if (tool !== 'fx') return;
    startFxTimer();
    const ageSec = stTool.fxMeta.updated_at ? (Date.now() / 1000 - stTool.fxMeta.updated_at) : 999999;
    if (!stTool.fxRates || stTool.fxMeta.offline || ageSec >= 12 * 3600) loadFxRates(false);
  };

  /* ---------- 潮汐预报（24h 可拖动准星曲线 · 涨落速率 · 高低潮表 · 月相 · 海边气象） ---------- */
  let tideCfgLoading = null, tideCfgSeq = 0, tideSearchTimer = 0, tideFetchSeq = 0, tideSearchSeq = 0, tideDragRaf = 0, tideTickT = 0, tideRt = null;
  const tdClientCache = new Map(); // "sid|date" -> { at, data }

  // 2026-12-23 Claude r108：潮汐表按站点当地写，「今天」「现在」也按站点算（国内沿海都是北京时间）。
  // 大屏切到别的时区时，原来拿大屏的日期去查，差一天就查不到，整页变成离线估算，准星也指着错的钟点。
  function tdOffMin() {
    const st = stTool.tdStations.find(s => s.id === stTool.tdActive) || (stTool.tdData && stTool.tdData.station) || {};
    const hasLat = st.lat !== '' && st.lat != null, hasLon = st.lon !== '' && st.lon != null;
    const lat = Number(st.lat), lon = Number(st.lon), known = hasLat && hasLon && Number.isFinite(lat) && Number.isFinite(lon);
    return !known || (lat >= 3 && lat <= 54 && lon >= 73 && lon <= 136) ? 480 : -new Date().getTimezoneOffset();
  }
  function tdNow(offsetDays = 0) {
    const d = new Date(), shift = tdOffMin() + d.getTimezoneOffset();
    if (shift) d.setTime(d.getTime() + shift * 60000);
    if (offsetDays) d.setDate(d.getDate() + offsetDays);
    return d;
  }
  // 站点换了一天（页面开着过零点，或者隔天再打开）：回到今天，昨天的日期和数据不留在页面上
  function tdRollDay() {
    const todayIso = tdIsoDate(0), rolled = !!stTool.tdTodayIso && stTool.tdTodayIso !== todayIso;
    stTool.tdTodayIso = todayIso;
    if (!rolled && stTool.tdDate && stTool.tdDate >= todayIso) return false;
    stTool.tdDate = todayIso;
    stTool.tdScrubMin = null;
    stTool.tdData = null;
    if (rolled) tdClientCache.clear();
    return rolled;
  }
  // 最后一个高低潮过去以后，接着说第二天的头一个（和这一天的数据一样走服务端缓存，只多取一次）
  let tdPeekKey = '', tdPeekFailAt = 0;
  function tdNextDayFirst() {
    const d0 = stTool.tdData;
    if (!d0 || d0.offline || !d0.date) return null;
    const p = String(d0.date).split('-').map(Number), n = new Date(p[0], p[1] - 1, p[2] + 1);
    const iso = `${n.getFullYear()}-${String(n.getMonth() + 1).padStart(2, '0')}-${String(n.getDate()).padStart(2, '0')}`;
    const sid = d0.station && d0.station.id, key = `${sid}|${iso}`, hit = tdClientCache.get(key);
    if (hit) {
      const f = (hit.data.table || []).map(x => ({ m: tdParseHm(x && x.time), t: x && x.type, tm: x && x.time })).filter(x => x.m !== null).sort((a, b) => a.m - b.m)[0];
      return f || null;
    }
    if (tdPeekKey !== key && Date.now() - tdPeekFailAt >= 60000 && d0.date === tdIsoDate(0)) {
      tdPeekKey = key;
      api(`/api/home/tide/data?station=${encodeURIComponent(sid)}&date=${iso}`).then(j => {
        if (!j || j.offline) {
          if (tdPeekKey === key) tdPeekKey = '';
          tdPeekFailAt = Date.now();
          return;
        }
        tdPeekFailAt = 0;
        if (tdClientCache.size >= 16) tdClientCache.delete(tdClientCache.keys().next().value);
        tdClientCache.set(key, { at: Date.now(), data: j });
        if (tlOpen() && $('toolPage').dataset.tool === 'tide' && stTool.tdView === 'chart' && stTool.tdData === d0) updateTideCursorDom(true);
      }).catch(() => {
        if (tdPeekKey === key) tdPeekKey = '';
        tdPeekFailAt = Date.now();
      });
    }
    return null;
  }

  function stopTideTimer() {
    if (tideTickT) { clearInterval(tideTickT); tideTickT = 0; }
  }

  function startTideTimer() {
    stopTideTimer();
    tideTickT = setInterval(() => {
      if (!tlOpen() || $('toolPage').dataset.tool !== 'tide' || document.hidden) return;
      if (tdRollDay()) { loadTideData(false); return; }
      if (stTool.tdView === 'chart' && stTool.tdData && stTool.tdScrubMin === null) {
        updateTideCursorDom(false);
      }
    }, 30000);
  }

  function tdIsoDate(offsetDays = 0) {
    const d = tdNow(offsetDays);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  }

  function tdDayList() {
    const wks = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
    const out = [];
    // QWeather /v7/ocean/tide covers today through +9 days; show today + next 6 days (all 7 live)
    for (let i = 0; i <= 6; i++) {
      const d = tdNow(i);
      const iso = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
      const lbl = i === 0 ? '今天' : (i === 1 ? '明天' : (i === 2 ? '后天' : wks[d.getDay()]));
      out.push({ iso, day: d.getDate(), lbl });
    }
    return out;
  }

  function tdParseHm(tm) {
    if (!tm || typeof tm !== 'string' || !tm.includes(':')) return null;
    const parts = tm.split(':');
    const hh = Number(parts[0]), mm = Number(parts[1]);
    if (!Number.isFinite(hh) || !Number.isFinite(mm) || hh < 0 || hh > 23 || mm < 0 || mm > 59) return null;
    return hh * 60 + mm;
  }

  async function ensureTideConfig(recheck = false) {
    if (stTool.tdLoaded && !recheck) return;
    if (!tideCfgLoading) {
      const seq0 = tideCfgSeq;
      tideCfgLoading = apiGetCached('/api/home/tide/config')
        .then(j => {
          if (seq0 === tideCfgSeq && j && Array.isArray(j.stations)) {
            stTool.tdStations = j.stations.slice();
            stTool.tdActive = j.active || (j.stations[0] && j.stations[0].id) || 'P2951';
            stTool.tdLoaded = true;
          }
          tideCfgLoading = null;
        })
        .catch(() => { tideCfgLoading = null; });
    }
    return tideCfgLoading;
  }

  async function postTideConfig(payload) {
    const seq = ++tideCfgSeq;
    try {
      const r = await api('/api/home/tide/config', payload);
      tlGetEtags.delete('/api/home/tide/config');
      if (seq !== tideCfgSeq) return null;
      if (r && Array.isArray(r.stations)) {
        stTool.tdStations = r.stations.slice();
        stTool.tdActive = r.active || (r.stations[0] && r.stations[0].id) || stTool.tdActive;
        stTool.tdLoaded = true;
      }
      return r;
    } catch (e) {
      if (seq === tideCfgSeq) toast((e && e.message) || '保存潮汐站点失败', 'error');
      return null;
    }
  }

  async function loadTideData(force = false) {
    tdRollDay();
    const ckey = `${stTool.tdActive}|${stTool.tdDate}`;
    if (force) {
      tdClientCache.delete(ckey);
      tdPeekKey = '';
      tdPeekFailAt = 0;
    } else {
      const hit = tdClientCache.get(ckey);
      if (hit && (Date.now() - hit.at) < 300000) {
        stTool.tdData = hit.data;
        stTool.tdLoading = false;
        stTool.tdErr = '';
        if (tlOpen() && $('toolPage').dataset.tool === 'tide' && stTool.tdView === 'chart') renderTidePane();
        return;
      }
    }
    const seq = ++tideFetchSeq;
    stTool.tdLoading = true;
    stTool.tdErr = '';
    const refBtn = $('tdRefBtn');
    if (force && refBtn) { refBtn.textContent = '刷新中…'; refBtn.disabled = true; }
    if (tlOpen() && $('toolPage').dataset.tool === 'tide' && stTool.tdView === 'chart' && !stTool.tdData) renderTidePane();
    try {
      const q = `station=${encodeURIComponent(stTool.tdActive)}&date=${encodeURIComponent(stTool.tdDate)}${force ? '&refresh=1' : ''}`;
      const j = await api(`/api/home/tide/data?${q}`);
      if (seq !== tideFetchSeq) return;
      stTool.tdData = j;
      stTool.tdLoading = false;
      if (j && !j.offline) {
        if (tdClientCache.size >= 16) tdClientCache.delete(tdClientCache.keys().next().value);
        tdClientCache.set(ckey, { at: Date.now(), data: j });
      }
      if (tlOpen() && $('toolPage').dataset.tool === 'tide' && stTool.tdView === 'chart') renderTidePane();
    } catch (e) {
      if (seq !== tideFetchSeq) return;
      stTool.tdLoading = false;
      stTool.tdErr = (e && e.message) || '潮汐数据加载失败';
      if (tlOpen() && $('toolPage').dataset.tool === 'tide' && stTool.tdView === 'chart') renderTidePane();
    } finally {
      if (seq === tideFetchSeq) {
        const b = $('tdRefBtn');
        if (b) { b.textContent = '刷新'; b.disabled = false; }
      }
    }
  }

  async function searchTideStations(q) {
    const sseq = ++tideSearchSeq;
    stTool.tdPickLoading = true;
    try {
      const j = await api(`/api/home/tide/stations?q=${encodeURIComponent(q || '')}`);
      if (sseq !== tideSearchSeq) return;
      stTool.tdPickList = (j && Array.isArray(j.stations)) ? j.stations : [];
    } catch (e) {
      if (sseq !== tideSearchSeq) return;
      stTool.tdPickList = [];
    } finally {
      if (sseq === tideSearchSeq) {
        stTool.tdPickLoading = false;
        refreshTidePickList();
      }
    }
  }

  function tdSamplesFrom(data) {
    const hrs = (data && Array.isArray(data.hourly)) ? data.hourly : [];
    if (!hrs.length) return [];
    const pts = hrs.map((x, i) => ({ m: (typeof x.hour === 'number' ? x.hour : i) * 60, h: Number.isFinite(Number(x.height)) ? Number(x.height) : 0 }))
      .sort((a, b) => a.m - b.m);
    if (pts[pts.length - 1].m < 1440) {
      const last = pts[pts.length - 1], prev = pts[Math.max(0, pts.length - 2)];
      const vals = pts.map(p => p.h);
      const loB = Math.min(...vals) - 0.15, hiB = Math.max(...vals) + 0.15;
      const late = ((data && data.table) || []).find(x => { const tm = tdParseHm(x && x.time); return tm !== null && tm >= 23 * 60; });
      const endH = late && Number.isFinite(Number(late.height))
        ? Number(late.height)
        : Math.max(loB, Math.min(hiB, last.h + (last.h - prev.h) * 0.45));
      pts.push({ m: 1440, h: endH });
    }
    return pts;
  }

  function tdNextTideText(table, curM) {
    const list = (Array.isArray(table) ? table : [])
      .map(x => ({ m: tdParseHm(x && x.time), t: x && x.type, tm: x && x.time }))
      .filter(x => x.m !== null)
      .sort((a, b) => a.m - b.m);
    let nxt = list.find(x => x.m > curM), late = '';
    if (!nxt && list.length) {
      const f = tdNextDayFirst();
      if (!f) return '本日高低潮已全部结束';
      nxt = { ...f, m: f.m + 1440 };
      late = stTool.tdDate === tdIsoDate(0) ? '明天 ' : '第二天 ';
    }
    if (!nxt) return '';
    const diff = nxt.m - curM;
    const hh = Math.floor(diff / 60), mm = diff % 60;
    const dur = hh > 0 ? (mm > 0 ? `${hh}小时${mm}分` : `${hh}小时`) : `${mm}分钟`;
    return `距下次${nxt.t === 'H' ? '满潮' : '干潮'} ${late}${nxt.tm} 还有 ${dur}`;
  }

  function tdEvalAt(pts, minute) {
    if (!pts.length) return { h: 0, rate: 0 };
    const m = Math.max(0, Math.min(1440, minute));
    let i = 0;
    while (i < pts.length - 2 && pts[i + 1].m < m) i++;
    const p0 = pts[Math.max(0, i - 1)], p1 = pts[i], p2 = pts[Math.min(pts.length - 1, i + 1)], p3 = pts[Math.min(pts.length - 1, i + 2)];
    const span = Math.max(1, p2.m - p1.m);
    const t = Math.max(0, Math.min(1, (m - p1.m) / span));
    // Catmull-Rom spline for smooth natural tide curve (preserves negative low-tide datums)
    const t2 = t * t, t3 = t2 * t;
    const h = 0.5 * (
      (2 * p1.h) +
      (-p0.h + p2.h) * t +
      (2 * p0.h - 5 * p1.h + 4 * p2.h - p3.h) * t2 +
      (-p0.h + 3 * p1.h - 3 * p2.h + p3.h) * t3
    );
    const dhdt = 0.5 * (
      (-p0.h + p2.h) +
      2 * (2 * p0.h - 5 * p1.h + 4 * p2.h - p3.h) * t +
      3 * (-p0.h + 3 * p1.h - 3 * p2.h + p3.h) * t2
    );
    const rate = dhdt * (60 / span);
    return { h, rate };
  }

  function tdActiveMin() {
    if (stTool.tdScrubMin !== null) return stTool.tdScrubMin;
    if (stTool.tdDate === tdIsoDate(0)) {
      const now = tdNow();
      return now.getHours() * 60 + now.getMinutes();
    }
    return 12 * 60;
  }

  function tdFmtMin(m) {
    const c = Math.max(0, Math.min(1439, Math.round(m)));
    return `${String(Math.floor(c / 60)).padStart(2, '0')}:${String(c % 60).padStart(2, '0')}`;
  }

  function tdForageWindows(data) {
    if (!data || data.offline) return [];
    const lows = (Array.isArray(data.table) ? data.table : []).filter(x => x && x.type === 'L' && tdParseHm(x.time) !== null);
    return lows.map(x => {
      const c = tdParseHm(x.time);
      const start = Math.max(0, c - 120);
      const end = Math.min(1439, c + 60);
      const lh = Number.isFinite(Number(x.height)) ? Number(x.height) : 0;
      return { start, end, lowMin: c, lowHeight: lh, label: `${tdFmtMin(start)}–${tdFmtMin(end)}` };
    });
  }

  function tdActivityMeta(rate, h, data) {
    const isOff = !!(data && data.offline);
    const ar = Math.abs(rate);
    const act = ar >= 0.28 ? { lbl: '鱼活跃度: 高', cls: 'high' } : (ar >= 0.14 ? { lbl: '鱼活跃度: 中', cls: '' } : { lbl: '鱼活跃度: 低', cls: 'warn' });
    const dir = rate > 0.04 ? '涨潮中' : (rate < -0.04 ? '退潮中' : '平潮转折');
    const hrs = (data && data.hourly) || [];
    const avgH = hrs.length ? hrs.reduce((s, x) => s + (Number.isFinite(Number(x.height)) ? Number(x.height) : 0), 0) / hrs.length : 1.5;
    const wins = tdForageWindows(data);
    const curM = tdActiveMin();
    const inWin = wins.some(w => curM >= w.start && curM <= w.end);
    let forage = '等待退潮', forageCls = '', tip = '平潮转流期，可观察标点';
    if (isOff) {
      forage = '离线估算(仅供参考)'; forageCls = 'warn';
      tip = '离线天文推算存在海湾相位误差，请先配置和风天气获取实测潮汐，切勿用于赶海安全决策';
    } else if (inWin && rate <= 0.08) {
      forage = '黄金赶海窗口'; forageCls = 'high'; tip = '低潮露滩时段，适合下海赶海（注意回程时间）';
    } else if (rate > 0.18) {
      forage = '涨水注意撤离'; forageCls = 'warn'; tip = '涨潮水流加快，切勿滞留远滩';
    } else if (rate < -0.08) {
      forage = '正在退潮露滩'; forageCls = ''; tip = '潮水持续退去，即将进入赶海窗口';
    } else if (h <= avgH * 0.78) {
      forage = '低潮浅水区'; forageCls = 'high'; tip = '水位较低，近岸滩涂已露出';
    }
    if (stTool.tdMode === 'fish') {
      tip = isOff
        ? '离线天文推算仅供参考；配置和风天气后将自动切换为站点实测潮汐与沿海气象'
        : (ar >= 0.28 ? '水流活跃走水快，鱼群觅食积极' : (ar >= 0.14 ? '中等水流，适合常规作钓' : '水流平缓转流期，鱼口偏慢'));
    }
    return { act, dir, forage, forageCls, tip, wins, isOff };
  }

  function tdMoonSvg(phaseVal) {
    const p = ((Number(phaseVal) || 0) % 1 + 1) % 1;
    const r = 24, cx = 28, cy = 28;
    const waxing = p <= 0.5;
    const k = Math.cos(2 * Math.PI * p);
    const rx = Math.max(1, Math.abs(k) * r);
    const sweepOuter = waxing ? 1 : 0;
    const sweepInner = (waxing ? (k > 0 ? 0 : 1) : (k > 0 ? 1 : 0));
    const litPath = p < 0.02 || p > 0.98
      ? ''
      : (Math.abs(p - 0.5) < 0.02
        ? `<circle cx="${cx}" cy="${cy}" r="${r}" fill="#f8e6a0"/>`
        : `<path d="M ${cx} ${cy - r} A ${r} ${r} 0 0 ${sweepOuter} ${cx} ${cy + r} A ${rx.toFixed(1)} ${r} 0 0 ${sweepInner} ${cx} ${cy - r} Z" fill="#f8e6a0"/>`);
    return `<svg class="td-moon-svg" viewBox="0 0 56 56" aria-hidden="true">
      <circle cx="${cx}" cy="${cy}" r="${r}" fill="#0f172a" stroke="#64748b" stroke-width="2"/>
      ${litPath}
    </svg>`;
  }

  function tdMeasureBox() {
    const wrap = $('tdCanvasWrap');
    if (wrap && wrap.clientWidth >= 240 && wrap.clientHeight >= 160) {
      stTool.tdBoxW = Math.round(wrap.clientWidth);
      stTool.tdBoxH = Math.round(wrap.clientHeight);
    } else {
      stTool.tdBoxW = 720;
      stTool.tdBoxH = (window.innerHeight > window.innerWidth) ? 360 : 340;
    }
    return { W: stTool.tdBoxW, H: stTool.tdBoxH };
  }

  function tdChartGeometry(data) {
    const W = Math.max(360, Number(stTool.tdBoxW) || 720);
    const H = Math.max(220, Number(stTool.tdBoxH) || 340);
    const padL = 18, padR = 54, padT = 26, padB = 40;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const pts = tdSamplesFrom(data);
    const allH = pts.map(p => p.h).concat(((data && data.table) || []).map(x => Number(x.height)).filter(Number.isFinite));
    const rawMin = allH.length ? Math.min(0, ...allH) : 0;
    const rawMax = allH.length ? Math.max(...allH) : 3.5;
    const yMin = rawMin < 0 ? Math.floor((rawMin - 0.2) * 2) / 2 : 0;
    const yMax = Math.max(yMin + 2.0, Math.ceil((rawMax + 0.4) * 2) / 2);
    const ySpan = Math.max(0.5, yMax - yMin);
    const xOf = m => padL + (Math.max(0, Math.min(1440, m)) / 1440) * plotW;
    const yOf = h => padT + plotH - ((Math.max(yMin, Math.min(yMax, h)) - yMin) / ySpan) * plotH;
    return { W, H, padL, padR, padT, padB, plotW, plotH, pts, yMin, yMax, xOf, yOf };
  }

  function tdBuildChartSvg(data) {
    const g = tdChartGeometry(data);
    const { W, H, padL, padT, plotW, plotH, pts, yMin, yMax, xOf, yOf } = g;
    const yTicks = [yMin, yMin + (yMax - yMin) / 3, yMin + ((yMax - yMin) * 2) / 3, yMax];
    let grid = '';
    for (const v of yTicks) {
      const y = yOf(v);
      grid += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${(padL + plotW).toFixed(1)}" y2="${y.toFixed(1)}" stroke="rgba(255,255,255,0.14)" stroke-width="1" stroke-dasharray="4 4"/>`;
      grid += `<text x="${W - 8}" y="${(y + 5).toFixed(1)}" text-anchor="end" fill="#dbeafe" font-size="15" font-weight="700">${v.toFixed(1)}</text>`;
    }
    if (yMin < 0) {
      const y0 = yOf(0);
      grid += `<line x1="${padL}" y1="${y0.toFixed(1)}" x2="${(padL + plotW).toFixed(1)}" y2="${y0.toFixed(1)}" stroke="rgba(255,255,255,0.34)" stroke-width="1"/>`;
    }
    for (const hr of [0, 6, 12, 18, 24]) {
      const x = xOf(hr * 60);
      grid += `<line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${(padT + plotH).toFixed(1)}" stroke="rgba(255,255,255,0.10)" stroke-width="1"/>`;
      grid += `<text x="${x.toFixed(1)}" y="${H - 12}" text-anchor="middle" fill="#cbd5e1" font-size="15" font-weight="700">${hr === 24 ? '0' : hr}</text>`;
    }

    // Forage mode: highlight low-tide foraging windows ONLY when using live QWeather tide data
    const isForage = stTool.tdMode === 'forage';
    const wins = tdForageWindows(data);
    let winBands = '';
    if (isForage && wins.length) {
      for (const w of wins) {
        const x1 = xOf(w.start), x2 = xOf(w.end);
        winBands += `<rect x="${x1.toFixed(1)}" y="${padT}" width="${Math.max(4, x2 - x1).toFixed(1)}" height="${plotH}" fill="rgba(61,220,151,0.18)"/>`;
      }
    }

    // Merged SVG paths (only 2-6 paths instead of 96 separate lines -> 5x faster initial paint)
    let segs = '';
    const N = 96;
    let curCol = '', curD = '';
    let prevX = xOf(0), prevY = yOf(tdEvalAt(pts, 0).h);
    for (let i = 1; i <= N; i++) {
      const m = (i / N) * 1440;
      const ev = tdEvalAt(pts, m);
      const x = xOf(m), y = yOf(ev.h);
      const col = isForage
        ? (wins.some(w => m >= w.start && m <= w.end) ? '#3ddc97' : '#ffffff')
        : (Math.abs(ev.rate) >= 0.24 ? '#4ce8ff' : '#ffffff');
      if (col !== curCol) {
        if (curD) segs += `<path d="${curD}" fill="none" stroke="${curCol}" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>`;
        curCol = col;
        curD = `M${prevX.toFixed(1)} ${prevY.toFixed(1)}L${x.toFixed(1)} ${y.toFixed(1)}`;
      } else {
        curD += `L${x.toFixed(1)} ${y.toFixed(1)}`;
      }
      prevX = x; prevY = y;
    }
    if (curD) segs += `<path d="${curD}" fill="none" stroke="${curCol}" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>`;

    // Sunrise / Sunset markers
    let sunMarks = '';
    for (const [key, sym] of [['sunrise', '☀↑'], ['sunset', '☀↓']]) {
      const tm = data && data[key];
      const mins = tdParseHm(tm);
      if (mins !== null) {
        const x = Math.max(padL + 38, Math.min(padL + plotW - 38, xOf(mins)));
        sunMarks += `<text x="${x.toFixed(1)}" y="${(padT + plotH - 8).toFixed(1)}" text-anchor="middle" fill="#fde68a" font-size="15" font-weight="700">${sym} ${esc(tm)}</text>`;
      }
    }

    // High/Low extreme dots
    let dots = '';
    for (const ex of ((data && data.table) || [])) {
      const mins = tdParseHm(ex && ex.time);
      if (mins === null) continue;
      const eh = Number.isFinite(Number(ex.height)) ? Number(ex.height) : 0;
      const x = xOf(mins), y = yOf(eh);
      const isHi = ex.type === 'H';
      const ty = isHi ? Math.max(padT + 14, y - 14) : ((y + 22 <= padT + plotH - 26) ? (y + 22) : (y - 14));
      dots += `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="6" fill="${isHi ? '#ff5c5c' : '#3ddc97'}" stroke="#ffffff" stroke-width="2"/>`;
      dots += `<text x="${x.toFixed(1)}" y="${ty.toFixed(1)}" text-anchor="middle" fill="#ffffff" font-size="15" font-weight="700">${esc(ex.time)}</text>`;
    }

    // Static SVG background ONLY (zero SVG DOM mutations during drag -> 60fps GPU crosshair overlay)
    return `<svg class="td-svg" id="tdSvg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
      ${winBands}
      ${grid}
      ${segs}
      ${sunMarks}
      ${dots}
    </svg><div class="td-cross-layer" id="tdCrossLayer" aria-hidden="true">
      <div class="td-cross-v" id="tdCrossV"></div>
      <div class="td-cross-h" id="tdCrossH"></div>
      <div class="td-cross-dot" id="tdCrossDot"></div>
      <div class="td-cross-top num" id="tdTopTxt"></div>
      <div class="td-cross-bot num" id="tdBotTxt"></div>
    </div>`;
  }

  function tdRefreshRuntime(data) {
    const wrap = $('tdCanvasWrap');
    if (!wrap || !data) { tideRt = null; return null; }
    const g = tdChartGeometry(data);
    const rw = wrap.clientWidth || g.W;
    const rh = wrap.clientHeight || g.H;
    const s = Math.min(rw / g.W, rh / g.H);
    const ox = (rw - g.W * s) * 0.5;
    const oy = (rh - g.H * s) * 0.5;
    const hrs = Array.isArray(data.hourly) ? data.hourly : [];
    const avgH = hrs.length ? hrs.reduce((acc, x) => acc + (Number.isFinite(Number(x.height)) ? Number(x.height) : 0), 0) / hrs.length : 1.5;
    const wins = tdForageWindows(data);
    const vLine = $('tdCrossV'), hLine = $('tdCrossH');
    if (vLine) {
      vLine.style.top = `${(oy + g.padT * s).toFixed(1)}px`;
      vLine.style.height = `${(g.plotH * s).toFixed(1)}px`;
    }
    if (hLine) {
      hLine.style.left = `${(ox + g.padL * s).toFixed(1)}px`;
      hLine.style.width = `${(g.plotW * s).toFixed(1)}px`;
    }
    tideRt = {
      data, g, rw, rh, s, ox, oy, avgH, wins, isOff: !!data.offline,
      vLine, hLine,
      dot: $('tdCrossDot'), topTxt: $('tdTopTxt'), botTxt: $('tdBotTxt'),
      nowHm: $('tdNowHm'), nowH: $('tdNowH'), nowRate: $('tdNowRate'), nowNext: $('tdNowNext'),
      actPill: $('tdActPill'), foragePill: $('tdForagePill'), modeTip: $('tdModeTip'),
      resetBtn: $('tdResetNow'),
      last: { min: -1, hm: '', hTxt: '', rateTxt: '', nextTxt: '', actTxt: '', actCls: '', fTxt: '', tip: '', reset: null },
    };
    return tideRt;
  }

  function syncTideSvgAspect() {
    const wrap = $('tdCanvasWrap');
    if (!wrap || !stTool.tdData) return;
    const nw = Math.round(wrap.clientWidth), nh = Math.round(wrap.clientHeight);
    if (nw < 240 || nh < 160) return;
    if (Math.abs(nw - stTool.tdBoxW) > 10 || Math.abs(nh - stTool.tdBoxH) > 10) {
      stTool.tdBoxW = nw;
      stTool.tdBoxH = nh;
      wrap.innerHTML = tdBuildChartSvg(stTool.tdData);
    }
    tdRefreshRuntime(stTool.tdData);
    updateTideCursorDom(true);
  }

  function updateTideCursorDom(force = false) {
    const data = stTool.tdData;
    if (!data || !$('tdSvg')) return;
    const rt = (tideRt && tideRt.data === data && tideRt.dot && tideRt.dot.isConnected) ? tideRt : tdRefreshRuntime(data);
    if (!rt) return;
    const curM = tdActiveMin();
    const last = rt.last;
    if (!force && last.min === curM) return;
    last.min = curM;

    const g = rt.g, s = rt.s, ox = rt.ox, oy = rt.oy;
    const curEv = tdEvalAt(g.pts, curM);
    const cx = g.xOf(curM), cy = g.yOf(curEv.h);
    const bx = Math.max(g.padL + 84, Math.min(g.padL + g.plotW - 84, cx));
    let topY = cy - 42, botY = cy + 14;
    if (cy - 44 < g.padT) {
      // Near high-tide peak: stack both pills cleanly below dot
      topY = cy + 14;
      botY = cy + 46;
    } else if (cy + 44 > g.padT + g.plotH) {
      // Near low-tide trough: stack both pills cleanly above dot
      botY = cy - 42;
      topY = Math.max(g.padT + 2, cy - 74);
    }
    const px = ox + cx * s, py = oy + cy * s;
    const pbx = ox + bx * s, pTopY = oy + topY * s, pBotY = oy + botY * s;

    if (rt.vLine) rt.vLine.style.transform = `translate3d(${px.toFixed(1)}px,0,0)`;
    if (rt.hLine) rt.hLine.style.transform = `translate3d(0,${py.toFixed(1)}px,0)`;
    if (rt.dot) rt.dot.style.transform = `translate3d(${px.toFixed(1)}px,${py.toFixed(1)}px,0)`;
    if (rt.topTxt) rt.topTxt.style.transform = `translate3d(${pbx.toFixed(1)}px,${pTopY.toFixed(1)}px,0)`;
    if (rt.botTxt) rt.botTxt.style.transform = `translate3d(${pbx.toFixed(1)}px,${pBotY.toFixed(1)}px,0)`;

    const rSign = curEv.rate >= 0 ? '+' : '';
    const hmStr = tdFmtMin(curM);
    const hStr = curEv.h.toFixed(2);
    const rateStr = `${rSign}${curEv.rate.toFixed(2)}m/h`;
    const botStr = `${hStr}m · ${rateStr}`;

    if (last.hm !== hmStr) {
      last.hm = hmStr;
      if (rt.topTxt) rt.topTxt.textContent = hmStr;
      if (rt.nowHm) rt.nowHm.textContent = hmStr;
    }
    if (rt.botTxt && rt.botTxt.textContent !== botStr) rt.botTxt.textContent = botStr;
    const hFull = `${hStr}米`;
    if (last.hTxt !== hFull) {
      last.hTxt = hFull;
      if (rt.nowH) rt.nowH.innerHTML = `${hStr}<i>米</i>`;
    }

    const ar = Math.abs(curEv.rate);
    const actLbl = ar >= 0.28 ? '鱼活跃度: 高' : (ar >= 0.14 ? '鱼活跃度: 中' : '鱼活跃度: 低');
    const actCls = ar >= 0.28 ? 'high' : (ar >= 0.14 ? '' : 'warn');
    const dir = curEv.rate > 0.04 ? '涨潮中' : (curEv.rate < -0.04 ? '退潮中' : '平潮转折');
    const rateFull = `${dir} ${rateStr}`;
    if (last.rateTxt !== rateFull) {
      last.rateTxt = rateFull;
      if (rt.nowRate) rt.nowRate.textContent = rateFull;
    }
    const nextTxt = tdNextTideText(data.table, curM);
    if (last.nextTxt !== nextTxt) {
      last.nextTxt = nextTxt;
      if (rt.nowNext) rt.nowNext.textContent = nextTxt;
    }

    const isF = stTool.tdMode === 'forage';
    let forage = '等待退潮', forageCls = '', tip = '平潮转流期，可观察标点';
    if (rt.isOff) {
      forage = '离线估算(仅供参考)'; forageCls = 'warn';
      tip = '离线天文推算存在海湾相位误差，请先配置和风天气获取实测潮汐，切勿用于赶海安全决策';
    } else if (rt.wins.some(w => curM >= w.start && curM <= w.end) && curEv.rate <= 0.08) {
      forage = '黄金赶海窗口'; forageCls = 'high'; tip = '低潮露滩时段，适合下海赶海（注意回程时间）';
    } else if (curEv.rate > 0.18) {
      forage = '涨水注意撤离'; forageCls = 'warn'; tip = '涨潮水流加快，切勿滞留远滩';
    } else if (curEv.rate < -0.08) {
      forage = '正在退潮露滩'; forageCls = ''; tip = '潮水持续退去，即将进入赶海窗口';
    } else if (curEv.h <= rt.avgH * 0.78) {
      forage = '低潮浅水区'; forageCls = 'high'; tip = '水位较低，近岸滩涂已露出';
    }
    if (!isF) {
      tip = rt.isOff
        ? '离线天文推算仅供参考；配置和风天气后将自动切换为站点实测潮汐与沿海气象'
        : (ar >= 0.28 ? '水流活跃走水快，鱼群觅食积极' : (ar >= 0.14 ? '中等水流，适合常规作钓' : '水流平缓转流期，鱼口偏慢'));
    }

    const p1Txt = isF ? forage : actLbl;
    const p1Cls = `td-act-pill ${isF ? forageCls : actCls}`;
    const p2Txt = isF ? actLbl : forage;
    if (last.actTxt !== p1Txt) { last.actTxt = p1Txt; if (rt.actPill) rt.actPill.textContent = p1Txt; }
    if (last.actCls !== p1Cls) { last.actCls = p1Cls; if (rt.actPill) rt.actPill.className = p1Cls; }
    if (last.fTxt !== p2Txt) { last.fTxt = p2Txt; if (rt.foragePill) rt.foragePill.textContent = p2Txt; }
    if (last.tip !== tip) { last.tip = tip; if (rt.modeTip) rt.modeTip.textContent = tip; }
    const showReset = stTool.tdScrubMin !== null;
    if (last.reset !== showReset) {
      last.reset = showReset;
      if (rt.resetBtn) rt.resetBtn.style.display = showReset ? 'inline-flex' : 'none';
    }
  }

  function refreshTidePickList() {
    const wrap = $('tdPickWrap');
    if (!wrap) return;
    if (stTool.tdPickLoading && !stTool.tdPickList.length) {
      wrap.innerHTML = '<div class="tl-empty">正在搜索沿海潮汐站…</div>';
      return;
    }
    const addedSet = new Set(stTool.tdStations.map(s => s.id));
    if (!stTool.tdPickList.length) {
      wrap.innerHTML = '<div class="tl-empty">没有找到匹配的潮汐站点，试试输入沿海城市名（如 大连、青岛、厦门、舟山）</div>';
      return;
    }
    wrap.innerHTML = `<div class="td-pick-grid" id="tdPickGrid">${stTool.tdPickList.map(s => {
      const added = addedSet.has(s.id);
      return `<button type="button" class="td-pick-item${added ? ' added' : ''}" data-tdpick="${esc(s.id)}">
        <div class="td-pick-l"><b>${esc(s.name)}</b><span>${esc(s.adm || s.id)}</span></div>
        <em class="td-pick-em">${added ? '已收藏' : '+ 收藏'}</em>
      </button>`;
    }).join('')}</div>`;
  }

  function tdFormatCoords(stObj) {
    const lon = Number(stObj && stObj.lon), lat = Number(stObj && stObj.lat);
    if (stObj && stObj.lon !== '' && stObj.lat !== '' && Number.isFinite(lon) && Number.isFinite(lat)) {
      const ew = lon >= 0 ? 'E' : 'W';
      const ns = lat >= 0 ? 'N' : 'S';
      return `${Math.abs(lon).toFixed(2)}°${ew}, ${Math.abs(lat).toFixed(2)}°${ns}`;
    }
    return (stObj && stObj.adm) || '';
  }

  function renderTidePane(opt) {
    const pane = $('tlTidePane');
    if (!pane) return;
    tdRollDay();

    const stPills = stTool.tdStations.map(s =>
      `<button type="button" class="tl-subpill${stTool.tdView === 'chart' && stTool.tdActive === s.id ? ' td-on' : ''}" data-tdst="${esc(s.id)}">${esc(s.name)}</button>`
    ).join('');

    const daysHtml = tdDayList().map(d =>
      `<button type="button" class="td-day${stTool.tdDate === d.iso ? ' on' : ''}" data-tdday="${d.iso}"><b class="num">${d.day}</b><span>${d.lbl}</span></button>`
    ).join('');

    const topBar = `<div class="tl-subbar td-bar" id="tdTopBar"><div class="td-st-wrap"><div class="td-st-pills" id="tdStBar">${stPills}</div><button type="button" class="tl-subpill${stTool.tdView === 'add' ? ' td-on' : ''}" id="tdAddBtn">+ 站点</button></div>${stTool.tdView === 'chart' ? `<div class="td-days" id="tdDayBar">${daysHtml}</div>` : ''}</div>`;

    if (stTool.tdView === 'add') {
      paint(pane, topBar + `
        <section class="tl-card td-add-card">
          <div class="wc-add-top">
            <input type="text" class="wc-search" id="tdSearchInp" data-kb-lang="zh" value="${esc(stTool.tdQuery)}" placeholder="输入沿海城市或港口名搜索潮汐站，如 大连 / 青岛 / 舟山 / 三亚…">
            <button type="button" class="tl-tag" id="tdBackChart">返回潮汐</button>
          </div>
          <div class="tl-scroll" id="tdPickWrap" data-sk="td-add"></div>
        </section>`, opt);
      bindTideTopBar();
      refreshTidePickList();
      if (!stTool.tdPickList.length) searchTideStations(stTool.tdQuery);
      const inp = $('tdSearchInp');
      if (inp) inp.addEventListener('input', () => {
        stTool.tdQuery = inp.value;
        clearTimeout(tideSearchTimer);
        tideSearchTimer = setTimeout(() => searchTideStations(stTool.tdQuery), 260);
      });
      const backToChart = () => {
        stTool.tdView = 'chart';
        const curSid = stTool.tdData && stTool.tdData.station && stTool.tdData.station.id;
        if (!stTool.tdData || curSid !== stTool.tdActive) {
          const hit = tdClientCache.get(`${stTool.tdActive}|${stTool.tdDate || tdIsoDate(0)}`);
          stTool.tdData = (hit && (Date.now() - hit.at) < 300000) ? hit.data : null;
          renderTidePane();
          loadTideData(false);
        } else {
          renderTidePane();
        }
      };
      if ($('tdBackChart')) bindFastPress($('tdBackChart'), backToChart);
      let tdPickBusy = false;
      if ($('tdPickWrap')) $('tdPickWrap').addEventListener('click', async e => {
        if (tdPickBusy) return;
        const btn = e.target.closest('[data-tdpick]');
        if (!btn) return;
        const sid = btn.dataset.tdpick;
        const exists = stTool.tdStations.some(s => s.id === sid);
        tdPickBusy = true;
        try {
          if (exists) {
            if (stTool.tdStations.length <= 1) { toast('至少保留 1 个潮汐站点'); return; }
            const r = await postTideConfig({ action: 'remove', id: sid });
            if (r) {
              toast('已取消收藏');
              const stBar = $('tdStBar');
              if (stBar) {
                stBar.innerHTML = stTool.tdStations.map(s =>
                  `<button type="button" class="tl-subpill" data-tdst="${esc(s.id)}">${esc(s.name)}</button>`
                ).join('');
              }
              if (stTool.tdData && stTool.tdData.station && stTool.tdData.station.id === sid) {
                stTool.tdData = null;
              }
              refreshTidePickList();
            }
          } else {
            const stObj = stTool.tdPickList.find(s => s.id === sid);
            if (!stObj) return;
            const r = await postTideConfig({ action: 'add', station: stObj });
            if (r) {
              toast(`已收藏并切换到 ${stObj.name}`);
              stTool.tdView = 'chart';
              stTool.tdScrubMin = null;
              const hit = tdClientCache.get(`${stObj.id}|${stTool.tdDate || tdIsoDate(0)}`);
              stTool.tdData = (hit && (Date.now() - hit.at) < 300000) ? hit.data : null;
              renderTidePane();
              loadTideData(false);
            }
          }
        } finally { tdPickBusy = false; }
      });
      return;
    }

    const d = stTool.tdData;
    if (!d) {
      paint(pane, topBar + `<div class="tl-empty">${stTool.tdErr ? `${esc(stTool.tdErr)}<button type="button" class="tl-retry" id="tdRetryBtn">重新加载</button>` : '正在获取潮汐预报…'}</div>`, opt);
      bindTideTopBar();
      if ($('tdRetryBtn')) bindFastPress($('tdRetryBtn'), () => loadTideData(true));
      return;
    }

    tdMeasureBox();
    const stObj = d.station || {};
    const pts = tdSamplesFrom(d);
    const curM = tdActiveMin();
    const curEv = tdEvalAt(pts, curM);
    const meta = tdActivityMeta(curEv.rate, curEv.h, d);
    const rSign = curEv.rate >= 0 ? '+' : '';
    const fishTxt = '🐟'.repeat(Math.max(1, Math.min(3, Number(d.fish_stars) || 2)));
    const isForage = stTool.tdMode === 'forage';
    const isOff = !!d.offline;
    const minLow = meta.wins.length ? Math.min(...meta.wins.map(w => w.lowHeight)) : null;
    const badgeHtml = isForage
      ? (isOff
        ? '<span class="td-score-pill warn">离线估算 · 仅供参考</span>'
        : `<span class="td-score-pill forage num">🐚 赶海${minLow !== null ? ` · 最低 ${minLow.toFixed(2)}m` : ''}</span>`)
      : `<span class="td-score-pill num">${Number(d.tide_score) || 5}分潮 · ${fishTxt}</span>`;
    const winSummaryHtml = isOff
      ? '<div class="td-offline-warn">⚠ 离线天文估算仅供参考，各地海湾存在数小时相位差，切勿作为赶海安全依据</div>'
      : ((isForage && meta.wins.length)
        ? `<div class="td-win-box"><span>推荐赶海窗口</span><span class="num">${esc(meta.wins.map(w => w.label).join(' / '))}</span></div>`
        : '');
    const coordTxt = tdFormatCoords(stObj) + (tdOffMin() + new Date().getTimezoneOffset() ? ' · 北京时间' : '');
    const tblHtml = (d.table || []).map(x => {
      const hi = x.type === 'H';
      const hVal = Number.isFinite(Number(x.height)) ? Number(x.height).toFixed(2) : '--';
      return `<div class="td-ext-row"><span class="td-ext-l"><span class="td-ext-tri ${hi ? 'hi' : 'lo'}">${hi ? '▲' : '▼'}</span><span class="num">${esc(x.time)}</span></span><span class="td-ext-v num">${hVal}米</span></div>`;
    }).join('') || '<div class="tl-hint">暂无极值数据</div>';

    const wx = d.weather;
    const coastalModel = wx && (wx.source === 'met_no' || wx.source === 'seven_timer');
    const wxHtml = wx ? `
      <section class="tl-card td-wx-card">
        <div class="td-wx-row">
          <span>${coastalModel ? '海边预报' : '海边实况'} · ${esc(wx.text || '--')} <span class="num">${esc(wx.temp || '--')}°C</span></span>
          <span class="td-wx-meta num">${esc(wx.wind_dir || '')} ${esc(wx.wind_scale || '--')}级 · ${esc(wx.wind_speed || '--')}km/h</span>
        </div>
        <div class="td-wx-meta num">气压 ${esc(wx.pressure || '--')} hPa · 相对湿度 ${esc(wx.humidity || '--')}%</div>
      </section>` : '';

    paint(pane, topBar + `
      <div class="td-split">
        <section class="tl-card td-chart-card">
          <div class="td-chart-hd">
            <div class="td-loc-wrap"><b class="td-loc-name">${esc(stObj.name || '潮汐')}</b><span class="td-loc-sub num">${esc(coordTxt)}</span></div>
            <div class="td-badges">
              <span class="tl-seg td-mode-seg" id="tdModeSeg" role="group" aria-label="海钓或赶海模式">
                <button type="button" class="tl-seg-b${!isForage ? ' on' : ''}" data-tdmode="fish">海钓</button>
                <button type="button" class="tl-seg-b${isForage ? ' on' : ''}" data-tdmode="forage">赶海</button>
              </span>
              ${badgeHtml}
              <span class="td-src-tag${isOff ? ' offline' : ''}">${esc(d.source || '潮汐预报')}</span>
            </div>
          </div>
          <div class="td-canvas-wrap" id="tdCanvasWrap" data-own-drag="1">${tdBuildChartSvg(d)}</div>
          <div class="td-sum-row">
            <span class="td-sum-txt num">${esc(d.date)} ${esc(d.weekday || '')}${d.lunar ? ` · 农历${esc(d.lunar)}` : ''} · ${esc(d.tide_kind || '')}</span>
            <div class="td-sum-acts">
              <button type="button" class="tl-tag" id="tdResetNow" style="display:${stTool.tdScrubMin !== null ? 'inline-flex' : 'none'}">回到现在</button>
              <button type="button" class="tl-tag" id="tdRefBtn">刷新</button>
            </div>
          </div>
        </section>
        <div class="td-side">
          <section class="tl-card td-now-card">
            <div class="td-now-top">
              <span class="td-now-hm num" id="tdNowHm">${esc(tdFmtMin(curM))}</span>
              <span class="td-now-h num" id="tdNowH">${curEv.h.toFixed(2)}<i>米</i></span>
            </div>
            <div class="td-now-line">
              <div class="td-now-rate num" id="tdNowRate">${esc(meta.dir)} ${rSign}${curEv.rate.toFixed(2)}m/h</div>
              <div class="td-now-next num" id="tdNowNext">${esc(tdNextTideText(d.table, curM))}</div>
            </div>
            <div class="td-now-tags">
              <span class="td-act-pill ${isForage ? meta.forageCls : meta.act.cls}" id="tdActPill">${esc(isForage ? meta.forage : meta.act.lbl)}</span>
              <span class="td-act-pill" id="tdForagePill">${esc(isForage ? meta.act.lbl : meta.forage)}</span>
            </div>
            <div class="tl-hint" id="tdModeTip">${esc(meta.tip)}</div>
            ${winSummaryHtml}
          </section>
          <section class="tl-card td-tbl-card">
            <div class="td-sec-hd"><span>全天高低潮时刻</span><span class="num">潮差 ${Number(d.range_m || 0).toFixed(2)}m</span></div>
            <div class="td-tbl-grid">${tblHtml}</div>
          </section>
          <section class="tl-card td-astro-card">
            <div class="td-astro-body">
              <div class="td-moon-box">${tdMoonSvg(d.moon_value)}<span class="td-moon-lbl">${esc(d.moon_phase || '月相')}</span></div>
              <div class="td-astro-pills">
                <div class="td-apill"><span>日出</span><b class="num">${esc(d.sunrise || '--:--')}</b></div>
                <div class="td-apill"><span>日落</span><b class="num">${esc(d.sunset || '--:--')}</b></div>
                <div class="td-apill"><span>月出</span><b class="num">${esc(d.moonrise || '--:--')}</b></div>
                <div class="td-apill"><span>月落</span><b class="num">${esc(d.moonset || '--:--')}</b></div>
                <div class="td-apill"><span>潮间期</span><b class="num">${esc(d.interval || '--:--')}</b></div>
                <div class="td-apill"><span>月照</span><b class="num">${Number(d.moon_illum || 0)}%</b></div>
              </div>
            </div>
          </section>
          ${wxHtml}
        </div>
      </div>`, opt);

    tdRefreshRuntime(d);
    updateTideCursorDom(true);
    requestAnimationFrame(() => syncTideSvgAspect());
    bindTideTopBar();
    fastTap($('tdModeSeg'), '[data-tdmode]', el => {
      const m = el.dataset.tdmode;
      if (m && m !== stTool.tdMode) {
        stTool.tdMode = m;
        try { localStorage.setItem('ts.tideMode', m); } catch (_) {}
        renderTidePane({ keep: true });
      }
    });
    if ($('tdResetNow')) bindFastPress($('tdResetNow'), () => { stTool.tdScrubMin = null; updateTideCursorDom(true); });
    if ($('tdRefBtn')) bindFastPress($('tdRefBtn'), () => loadTideData(true));

    const wrap = $('tdCanvasWrap');
    if (wrap) {
      let dragging = false, dragLeft = 0, dragW = 0, pendingX = 0;
      const applyDrag = () => {
        tideDragRaf = 0;
        const rt = tideRt;
        if (!rt || !dragW) return;
        const relX = ((pendingX - dragLeft) - rt.ox) / rt.s;
        const frac = Math.max(0, Math.min(1, (relX - rt.g.padL) / rt.g.plotW));
        stTool.tdScrubMin = Math.min(1435, Math.round((frac * 1440) / 5) * 5);
        updateTideCursorDom(false);
      };
      wrap.addEventListener('pointerdown', ev => {
        if (ev.button && ev.button !== 0) return;
        dragging = true;
        const r = wrap.getBoundingClientRect();
        dragLeft = r.left;
        dragW = r.width;
        if (!tideRt || Math.abs(r.width - tideRt.rw) > 2 || Math.abs(r.height - tideRt.rh) > 2) {
          tdRefreshRuntime(d);
        }
        try { wrap.setPointerCapture(ev.pointerId); } catch (e) {}
        pendingX = ev.clientX;
        applyDrag();
      });
      wrap.addEventListener('pointermove', ev => {
        if (!dragging) return;
        pendingX = ev.clientX;
        if (!tideDragRaf) tideDragRaf = requestAnimationFrame(applyDrag);
      });
      const endDrag = () => {
        dragging = false;
        if (tideDragRaf) { cancelAnimationFrame(tideDragRaf); tideDragRaf = 0; applyDrag(); }
      };
      wrap.addEventListener('pointerup', endDrag);
      wrap.addEventListener('pointercancel', endDrag);
    }
  }

  function bindTideTopBar() {
    if ($('tdStBar')) $('tdStBar').addEventListener('click', e => {
      const el = e.target.closest('[data-tdst]');
      if (!el) return;
      const sid = el.dataset.tdst;
      stTool.tdView = 'chart';
      if (sid === stTool.tdActive && stTool.tdData && stTool.tdData.station && stTool.tdData.station.id === sid) {
        renderTidePane();
        return;
      }
      stTool.tdActive = sid;
      stTool.tdScrubMin = null;
      const hit = tdClientCache.get(`${sid}|${stTool.tdDate || tdIsoDate(0)}`);
      stTool.tdData = (hit && (Date.now() - hit.at) < 300000) ? hit.data : null;
      renderTidePane();
      postTideConfig({ action: 'select', id: sid });
      loadTideData(false);
    });
    if ($('tdAddBtn')) bindFastPress($('tdAddBtn'), () => {
      if (stTool.tdView === 'add') {
        stTool.tdView = 'chart';
        const curSid = stTool.tdData && stTool.tdData.station && stTool.tdData.station.id;
        if (!stTool.tdData || curSid !== stTool.tdActive) {
          const hit = tdClientCache.get(`${stTool.tdActive}|${stTool.tdDate || tdIsoDate(0)}`);
          stTool.tdData = (hit && (Date.now() - hit.at) < 300000) ? hit.data : null;
          renderTidePane();
          loadTideData(false);
          return;
        }
      } else {
        stTool.tdView = 'add';
      }
      renderTidePane();
    });
    if ($('tdDayBar')) $('tdDayBar').addEventListener('click', e => {
      const el = e.target.closest('[data-tdday]');
      if (!el) return;
      const next = el.dataset.tdday;
      if (next === stTool.tdDate) return;
      stTool.tdDate = next;
      stTool.tdScrubMin = null;
      const hit = tdClientCache.get(`${stTool.tdActive}|${next}`);
      stTool.tdData = (hit && (Date.now() - hit.at) < 300000) ? hit.data : null;
      renderTidePane();
      loadTideData(false);
    });
  }

  // 供语音指令直达词典查词、48音标、生词本或双孩课表
  window.lookupStudyWord = async q => {
    const word = String(q || '').trim();
    if (!word) return;
    if (word === '__kid1__' || word === '__kid2__') {
      stTool.scKid = word === '__kid2__' ? 'kid2' : 'kid1';
      stTool.scEdit = false;
      await ensureSchedules();
      renderSchedPane();
      return;
    }
    if (word === '__vocab__' || word === '__verbs__' || word === '__ipa__') {
      stTool.dictTab = word === '__vocab__' ? 'vocab' : (word === '__verbs__' ? 'verbs' : 'ipa');
      await ensureData();
      if (word === '__vocab__') await ensureVocab();
      else ensureVocab().then(() => syncVocabUi());
      renderDictPane();
      return;
    }
    stTool.dictTab = 'lookup';
    stTool.q = word;
    stTool.typos = [];
    stTool.onlineSugs = [];
    await ensureData();
    ensureVocab().then(() => syncVocabUi());
    renderDictPane();
    selectDictWord(word, false);
  };

  window.__refreshOpenSchedPane = () => {
    if (tlOpen() && $('toolPage') && $('toolPage').dataset.tool === 'sched' && typeof window.resumeStudyTools === 'function') {
      window.resumeStudyTools();
    }
  };

  window.renderStudyTools = async tab => {
    if (tab !== 'sched' && stTool.scClrArm) disarmClear();
    bindPressFx();
    if (tab !== 'fx') stopFxTimer();
    if (tab !== 'worldclock') { stopWcTimer(); stTool.wcAt = 0; wcMapImg = null; }
    if (tab !== 'tide') stopTideTimer();
    if (tab !== 'dict') { clearTimeout(dictTimer); dictTimer = 0; stTool.lookupSeq++; stopDictAudio(); }
    if (tab === 'tide') {
      const firstInit = !stTool.tdLoaded;
      stTool.tdView = 'chart';
      if (firstInit) {
        await Promise.race([ensureTideConfig(), new Promise(r => setTimeout(r, 400))]);
        if (!tlOpen() || $('toolPage').dataset.tool !== 'tide') return;
      }
      startTideTimer();
      renderTidePane();
      await ensureTideConfig(!firstInit);
      if (!tlOpen() || $('toolPage').dataset.tool !== 'tide') return;
      await loadTideData(false);
      return;
    }
    if (tab === 'worldclock') {
      const firstInit = !stTool.wcLoaded;
      if (firstInit) {      // 先等一下城市名单，免得闪一下默认的 6 个
        await Promise.race([ensureWorldClock(), new Promise(r => setTimeout(r, 400))]);
        if (!wcSyncActivePage()) return;
      }
      const prevSig = JSON.stringify([stTool.wcHour12, stTool.wcCities, stTool.wcServerLocalTz || '']);
      renderWcPane();
      startWcTimer();
      await ensureWorldClock(!firstInit);
      if (wcSyncActivePage()) {
        const nextSig = JSON.stringify([stTool.wcHour12, stTool.wcCities, stTool.wcServerLocalTz || '']);
        if (firstInit || nextSig !== prevSig) {
          if (stTool.wcView === 'add' && $('wcSearchInp') && document.activeElement === $('wcSearchInp')) {
            const tabBtn = document.querySelector('#wcTopBar [data-wcv="clocks"]');
            if (tabBtn) tabBtn.textContent = `我的时钟 (${stTool.wcCities.length})`;
          } else {
            renderWcPane({ keep: true });
          }
        }
      }
      return;
    }
    if (tab === 'fx') {
      renderFxPane();
      startFxTimer();
      loadFxRates(false);
      return;
    }
    if (tab === 'sched') {
      await ensureSchedules();
      const pane = $('tlSchedPane');
      if (!stTool.schedData) {
        if (pane) {
          pane.innerHTML = '<div class="tl-empty">课表读取失败<button type="button" class="tl-retry" id="tlSchedRetry">再试一次</button></div>';
          const b = $('tlSchedRetry');
          if (b) b.addEventListener('click', () => window.renderStudyTools('sched'));
        }
        return;
      }
      renderSchedPane();
      return;
    }
    await ensureData();
    if (!DATA) {
      const pane = $('tlDictPane');
      if (pane) {
        pane.innerHTML = '<div class="tl-empty">学习资料没读出来<button type="button" class="tl-retry" id="tlRetry">再试一次</button></div>';
        const b = $('tlRetry');
        if (b) b.addEventListener('click', () => window.renderStudyTools(tab));
      }
      return;
    }
    if (tab === 'dict') {
      renderDictPane();
      const prevVc = JSON.stringify(stTool.vocab);
      ensureVocab(stTool.vocabLoaded).then(() => {
        if (!tlOpen() || $('toolPage').dataset.tool !== 'dict') return;
        if (!prevVc || JSON.stringify(stTool.vocab) !== prevVc) {
          if (stTool.dictTab === 'vocab') renderDictPane({ keep: true });
          else syncVocabUi();
        }
      });
    }
  };
})();
