"""Settings page, 「小智」: the wake words (presets + custom), sensitivity, and follow-up time.

The client owns these (config.json). A change takes effect at once: app.Client builds a new keyword
spotter (kws.py) in a worker thread and swaps it in, no restart.
"""
import importlib.util
import pathlib
import sys

_WK_MOD = None


def _wake_mod():
    global _WK_MOD
    if _WK_MOD is not None:
        return _WK_MOD
    for cand in (
        '/usr/local/bin/thinksmart_wakeword.py',
        str(pathlib.Path(__file__).resolve().parents[2] / 'system' / 'bin' / 'thinksmart_wakeword.py'),
    ):
        if pathlib.Path(cand).is_file():
            try:
                spec = importlib.util.spec_from_file_location('thinksmart_wakeword', cand)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules.setdefault('thinksmart_wakeword', mod)
                    spec.loader.exec_module(mod)
                    _WK_MOD = mod
                    return mod
            except Exception:
                pass
    return None


PRESETS = (
    ('n ǐ h ǎo x iǎo zh ì @你好小智', '你好小智'),
    ('x iǎo ài t óng x ué @小爱同学', '小爱同学'),
    ('n ǐ h ǎo d òu b āo @你好豆包', '你好豆包'),
)
PRESET_RAWS = frozenset(p[0] for p in PRESETS)
XIAOZHI_DEFAULT_WAKE_WORD = PRESETS[0][0]
MUSE_DEFAULT_WAKE_WORD = 'n ǐ h ǎo m iù s ī @你好缪斯'
MUSE_DEFAULT_LABEL = '你好缪斯'
MAX_ACTIVE_WAKE_WORDS = 2
MAX_CUSTOM_WAKE_WORDS = 5

# name -> (lowest, highest, decimals)
LIMITS = {
    'kws_threshold': (0.10, 0.60, 2),
    'kws_score': (1.0, 4.0, 1),
    'kws_gain_db': (0, 24, 0),
    'kws_paths': (4, 16, 0),
    'follow_up_seconds': (0, 30, 0),
}
LABELS = {'kws_threshold': '唤醒灵敏度', 'kws_score': '唤醒词加权', 'kws_gain_db': '远场增益',
          'kws_paths': '搜索宽度', 'follow_up_seconds': '回答完继续听'}
WAKE_SOUNDS = ('zai', 'chime', 'off')   # 叮+「在」, 只叮一声, 不出声
REBUILD = ('wake_words', 'muse_wake_enabled', 'muse_wake_word', 'kws_threshold', 'kws_score', 'kws_paths')   # these need a new keyword spotter


def label_of(word):
    return word.split('@', 1)[1].strip() if '@' in word else word.strip()


def normalize_local_verify_mode(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ('muse', 'muse_only'):
            return 'muse'
        if s in ('false', '0', 'off', 'no', ''):
            return False
        if s in ('true', '1', 'on', 'yes', 'all'):
            return True
    return bool(val)


def wake_levels() -> list:
    """The three choices of 灵敏度: 防误醒, 默认, 高灵敏 (thinksmart_wakeword.WAKE_LEVELS)."""
    return [dict(lv) for lv in getattr(_wake_mod(), 'WAKE_LEVELS', ())]


def wake_level(cfg) -> str:
    """The choice the sensitivity belongs to: 'strict', 'default' or 'high'."""
    try:
        thr = float((cfg or {}).get('kws_threshold'))
    except (TypeError, ValueError):
        return 'default'
    of = getattr(_wake_mod(), 'wake_level', None)
    return of(thr)['id'] if of else 'default'


def wake_strictness(cfg) -> int:
    """How sure the second look has to be before it wakes: 2 防误醒, 1 默认, 0 高灵敏."""
    return {'strict': 2, 'high': 0}.get(wake_level(cfg), 1)


LOCAL_CHECK_LABELS = ('你好小智', MUSE_DEFAULT_LABEL)   # the words this device can check itself (wake_asr.py)


def local_verify_labels(cfg) -> frozenset[str]:
    """Wake-word labels guarded by the local offline zipformer second-pass check."""
    mode = normalize_local_verify_mode((cfg or {}).get('wake_local_verify', True))
    if mode is False:
        return frozenset()
    if mode == 'muse':
        return frozenset({MUSE_DEFAULT_LABEL})
    labels = set()
    for w in (cfg or {}).get('wake_words') or []:
        lb = label_of(w) if isinstance(w, str) else ''
        if lb:
            labels.add(lb)
    if (cfg or {}).get('muse_wake_enabled'):
        lb = label_of((cfg or {}).get('muse_wake_word') or MUSE_DEFAULT_WAKE_WORD) or MUSE_DEFAULT_LABEL
        labels.add(lb)
    return frozenset(labels) if labels else frozenset(LOCAL_CHECK_LABELS)


def effective_wake_words(cfg, *, muse_allowed=True):
    """Active keyword-spotter list: user's normal wake words plus optional dedicated Muse wake word."""
    use_muse = bool(muse_allowed and bool(cfg.get('muse_wake_enabled')))
    mw = (str(cfg.get('muse_wake_word') or MUSE_DEFAULT_WAKE_WORD).strip() or MUSE_DEFAULT_WAKE_WORD) if use_muse else ''
    mw_lbl = (label_of(mw) or MUSE_DEFAULT_LABEL) if use_muse else ''
    words = []
    for w in (cfg.get('wake_words') or []):
        if isinstance(w, str) and w.strip():
            s = w.strip()
            if use_muse and label_of(s) == mw_lbl:
                continue
            if s not in words:
                words.append(s)
    if use_muse and mw not in words:
        words.append(mw)
    return words


def _muse_reserved_labels(cfg, changes=None):
    src = changes if isinstance(changes, dict) else {}
    mw = str(src.get('muse_wake_word') if isinstance(src.get('muse_wake_word'), str) and src.get('muse_wake_word').strip()
             else (cfg.get('muse_wake_word') or MUSE_DEFAULT_WAKE_WORD)).strip()
    return {MUSE_DEFAULT_LABEL, label_of(mw) or MUSE_DEFAULT_LABEL}


def kws_effective_paths(cfg, *, muse_allowed=True, en_phones=False):
    """Beam width for sherpa-onnx Kws (widens automatically under dual-wake shared prefixes)."""
    p_in = 8 if cfg.get('kws_paths') is None else cfg.get('kws_paths')
    base_p = _num({'kws_paths': p_in}, 'kws_paths')
    n_lines = len(kws_keyword_lines(cfg, muse_allowed=muse_allowed, en_phones=en_phones))
    if n_lines >= 6:
        return min(16, max(base_p, 12))
    if n_lines >= 4:
        return min(16, max(base_p, 10))
    return base_p


def kws_spec_key(cfg, *, muse_allowed=True, en_phones=False):
    """Comparable hashable tuple representing effective KWS + Verifier configuration."""
    return (
        tuple(kws_keyword_lines(cfg, muse_allowed=muse_allowed, en_phones=en_phones)),
        _num(cfg, 'kws_score'),
        _num(cfg, 'kws_threshold'),
        kws_effective_paths(cfg, muse_allowed=muse_allowed, en_phones=en_phones),
        _num(cfg, 'kws_gain_db'),
        bool(cfg.get('wake_verify')),
        tuple(effective_wake_words(cfg, muse_allowed=muse_allowed)),
        str(cfg.get('hub_http') or ''),
    )


def kws_keyword_lines(cfg, *, muse_allowed=True, en_phones=False):
    """Keyword lines fed to sherpa-onnx Kws with empirical per-phrase acoustic tuning."""
    sc_in = 2.0 if cfg.get('kws_score') is None else cfg.get('kws_score')
    th_in = 0.25 if cfg.get('kws_threshold') is None else cfg.get('kws_threshold')
    base_sc = _num({'kws_score': sc_in}, 'kws_score')
    base_th = _num({'kws_threshold': th_in}, 'kws_threshold')

    use_muse = bool(muse_allowed and bool(cfg.get('muse_wake_enabled')))
    mw = (str(cfg.get('muse_wake_word') or MUSE_DEFAULT_WAKE_WORD).strip() or MUSE_DEFAULT_WAKE_WORD) if use_muse else ''
    mw_lbl = (label_of(mw) or MUSE_DEFAULT_LABEL) if use_muse else ''

    raw_words = [w.strip() for w in (cfg.get('wake_words') or []) if isinstance(w, str) and w.strip()]
    words = []
    for w in raw_words:
        if use_muse and label_of(w) == mw_lbl:
            continue
        if w == XIAOZHI_DEFAULT_WAKE_WORD:
            # 2026-12-14 r65: a little more sensitive than the slider (the local check turns the
            # look-alikes away); r64's -0.5 boost / +0.04 threshold missed 1 in 4 more of 228 test clips
            xz_sc = min(2.8, max(1.2, round(base_sc, 2)))
            xz_th = min(0.50, max(0.16, round(base_th - 0.04, 2)))
            line = f'n ǐ h ǎo x iǎo zh ì :{xz_sc:g} #{xz_th:g} @你好小智'
        else:
            line = w
        if line not in words:
            words.append(line)

    if use_muse:
        if mw == MUSE_DEFAULT_WAKE_WORD:
            lv_mode = normalize_local_verify_mode(cfg.get('wake_local_verify', True))
            if lv_mode in (True, 'muse'):
                # Match real human pronunciations of「你好缪斯 / 你好 Muse」while keeping high-FP TV
                # variants (mò sī / mù sī / miào sī) out. Real M8 logs showed ~65% of human calls
                # decode as méi yǒu sī/sǐ and ~12% as mì sī, so keeping those guarded by the dual-model
                # local verifier preserves one-try human recall without letting TV/movies slip through.
                m_delta = max(0.0, base_th - 0.16) * 0.50
                variants = (
                    (
                        ('m iù s ī', 0.6, 0.13),
                        ('m iū s ī', 0.4, 0.15),
                        ('M Y UW1 Z', 0.6, 0.13),
                        ('M Y UW1 S', 0.4, 0.15),
                    )
                    if en_phones
                    else (
                        ('m iù s ī', 0.6, 0.13),
                        ('m iū s ī', 0.4, 0.15),
                        ('m iù z ī', 0.4, 0.15),
                        ('m iù s ǐ', 0.4, 0.15),
                        ('m éi y ǒu s ī', 0.5, 0.15),
                        ('m ì s ī', 0.3, 0.16),
                    )
                )
                for toks, d_sc, th0 in variants:
                    sc = min(3.2, round(base_sc + d_sc, 2))
                    th = min(0.40, max(th0, round(th0 + m_delta, 2)))
                    line = f'n ǐ h ǎo {toks} :{sc:g} #{th:g} @{MUSE_DEFAULT_LABEL}'
                    if line not in words:
                        words.append(line)
            else:
                # Without local second-pass verification, drop false-wake variants (méi yǒu sī / miào sī / sǐ / mù sī)
                # while keeping flat-tone m iū s ī for fast speech and tracking the sensitivity slider 1:1.
                tight_variants = (
                    (
                        ('m iù s ī', 0.5, -0.12, 0.22, 0.44, 3.0),
                        ('m iū s ī', 0.3, -0.10, 0.24, 0.46, 2.8),
                        ('M Y UW1 Z', 0.5, -0.12, 0.22, 0.44, 3.0),
                    )
                    if en_phones
                    else (
                        ('m iù s ī', 0.5, -0.12, 0.22, 0.44, 3.0),
                        ('m iū s ī', 0.3, -0.10, 0.24, 0.46, 2.8),
                        ('m iù z ī', 0.3, -0.10, 0.24, 0.46, 2.8),
                    )
                )
                for toks, d_sc, d_th, th_lo, th_hi, sc_hi in tight_variants:
                    sc = min(sc_hi, max(1.2, round(base_sc + d_sc, 2)))
                    th = min(th_hi, max(th_lo, round(base_th + d_th, 2)))
                    line = f'n ǐ h ǎo {toks} :{sc:g} #{th:g} @{MUSE_DEFAULT_LABEL}'
                    if line not in words:
                        words.append(line)
        elif mw not in words:
            words.append(mw)
    return words


def _format_pinyin(raw):
    m = _wake_mod()
    if m is not None:
        return m.format_raw_pinyin(raw)
    return ''


def _is_valid_custom_raw(raw):
    m = _wake_mod()
    if m is None:
        return False, '自定义唤醒词模块未安装'
    return m.is_valid_raw_keyword(raw)


def _num(cfg, key):
    lo, hi, digits = LIMITS[key]
    try:
        v = float(cfg.get(key))
    except (TypeError, ValueError):
        v = lo
    v = max(lo, min(hi, v))
    return round(v, digits) if digits else int(v)


def _all_known_items(cfg):
    seen = set()
    items = []
    for raw, label in PRESETS:
        seen.add(raw)
        items.append((raw, label, False))
    for w in (cfg.get('custom_wake_words') or []):
        if isinstance(w, str) and w.strip():
            s = w.strip()
            if s not in seen:
                seen.add(s)
                items.append((s, label_of(s), s not in PRESET_RAWS))
    for w in (cfg.get('wake_words') or []):
        if isinstance(w, str) and w.strip():
            s = w.strip()
            if s not in seen:
                seen.add(s)
                items.append((s, label_of(s), s not in PRESET_RAWS))
    return items


def view(cfg):
    """What the settings page shows."""
    on = [w.strip() for w in cfg.get('wake_words') or [] if isinstance(w, str) and w.strip()]
    items = _all_known_items(cfg)
    muse_raw = str(cfg.get('muse_wake_word') or MUSE_DEFAULT_WAKE_WORD).strip() or MUSE_DEFAULT_WAKE_WORD
    return {
        'wake_words': [
            {
                'raw': raw,
                'label': label,
                'on': raw in on,
                'custom': is_custom,
                'pinyin': _format_pinyin(raw),
            }
            for raw, label, is_custom in items
        ],
        'muse_wake_enabled': bool(cfg.get('muse_wake_enabled')),
        'muse_wake_word': muse_raw,
        'muse_wake_label': label_of(muse_raw) or MUSE_DEFAULT_LABEL,
        'muse_wake_pinyin': _format_pinyin(muse_raw),
        'wake_verify': str(cfg.get('wake_verify') or '') == 'hub',
        'wake_local_verify': normalize_local_verify_mode(cfg.get('wake_local_verify', True)),
        'wake_local_words': list(LOCAL_CHECK_LABELS),
        'wake_sound': cfg.get('wake_sound') if cfg.get('wake_sound') in WAKE_SOUNDS else 'zai',
        'max_active_wake_words': MAX_ACTIVE_WAKE_WORDS,
        'max_custom_wake_words': MAX_CUSTOM_WAKE_WORDS,
        'limits': {k: list(v[:2]) for k, v in LIMITS.items()},
        'wake_level': wake_level(cfg),
        'wake_levels': wake_levels(),
        **{k: _num(cfg, k) for k in LIMITS},
    }


def preview_custom_wake_word(text, readings=None):
    m = _wake_mod()
    if m is None:
        return {'ok': False, 'error': '自定义唤醒词模块未安装'}
    return m.analyze_wake_word(text, readings)


def build_custom_mutation(cfg, action, text='', readings=None, raw='', activate=True):
    """Compute a normalized patch for adding or deleting a custom wake word."""
    cur_active = [w.strip() for w in (cfg.get('wake_words') or []) if isinstance(w, str) and w.strip()]
    cur_custom = []
    for w in (cfg.get('custom_wake_words') or []):
        if isinstance(w, str) and w.strip() and w.strip() not in PRESET_RAWS and w.strip() not in cur_custom:
            cur_custom.append(w.strip())
    for w in cur_active:
        if w not in PRESET_RAWS and w not in cur_custom:
            cur_custom.append(w)

    act = str(action or '').strip().lower()
    if act == 'add':
        info = preview_custom_wake_word(text, readings)
        if not info.get('ok'):
            raise ValueError(str(info.get('error') or '自定义唤醒词不符合规则'))
        new_raw = str(info['raw'])
        new_lbl = str(info['label'])
        reserved_muse = _muse_reserved_labels(cfg)
        if new_lbl in reserved_muse:
            raise ValueError(f'「{new_lbl}」是 Muse 专属唤醒词，不能添加为普通唤醒词')
        known_labels = {label_of(raw_x) for raw_x, _, _ in _all_known_items(cfg)}
        if new_raw in PRESET_RAWS or new_raw in cur_custom or new_lbl in known_labels:
            raise ValueError(f'列表中已有「{new_lbl}」，无需重复添加')
        if len(cur_custom) >= MAX_CUSTOM_WAKE_WORDS:
            raise ValueError(f'自定义唤醒词最多保存 {MAX_CUSTOM_WAKE_WORDS} 个，请先删除不用的')
        next_custom = cur_custom + [new_raw]
        next_active = list(cur_active)
        activated = False
        if activate and len(next_active) < MAX_ACTIVE_WAKE_WORDS:
            next_active.append(new_raw)
            activated = True
            note = f'已添加并启用唤醒词「{new_lbl}」'
        elif activate:
            note = f'已保存「{new_lbl}」；当前已启用 {MAX_ACTIVE_WAKE_WORDS} 个唤醒词，取消一个即可勾选启用'
        else:
            note = f'已添加自定义唤醒词「{new_lbl}」'
        return {
            'patch': {'custom_wake_words': next_custom, 'wake_words': next_active},
            'note': note,
            'activated': activated,
            'item': {
                'raw': new_raw,
                'label': new_lbl,
                'on': new_raw in next_active,
                'custom': True,
                'pinyin': info.get('pinyin') or _format_pinyin(new_raw),
            },
        }

    if act == 'delete':
        target_raw = str(raw or '').strip()
        if not target_raw:
            raise ValueError('缺少要删除的唤醒词')
        if target_raw in PRESET_RAWS:
            raise ValueError('官方预设唤醒词不能删除')
        if target_raw not in cur_custom and target_raw not in cur_active:
            raise ValueError('未找到该自定义唤醒词')
        lbl = label_of(target_raw)
        next_custom = [w for w in cur_custom if w != target_raw]
        next_active = [w for w in cur_active if w != target_raw]
        if not next_active:
            next_active = [PRESETS[0][0]]
        return {
            'patch': {'custom_wake_words': next_custom, 'wake_words': next_active},
            'note': f'已删除自定义唤醒词「{lbl}」',
            'activated': False,
            'item': None,
        }

    raise ValueError('不支持的唤醒词操作')


def normalize(cfg, changes, extra_known=None):
    """{config key: value} of what really changes. Raises ValueError with a sentence for the page."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError('没有要保存的内容')
    reserved_muse = _muse_reserved_labels(cfg, changes)
    out = {}
    for key, v in changes.items():
        if key == 'wake_words':
            known = (
                [p[0] for p in PRESETS]
                + [w for w in (cfg.get('wake_words') or []) if isinstance(w, str)]
                + [w for w in (cfg.get('custom_wake_words') or []) if isinstance(w, str)]
                + [w for w in (extra_known or []) if isinstance(w, str)]
            )
            if not isinstance(v, list):
                raise ValueError('唤醒词只能从列表里选')
            clean_in = [w.strip() if isinstance(w, str) else w for w in v]
            words = []
            seen_w = set()
            seen_lbls = set()
            for w in clean_in:
                if not isinstance(w, str) or any(c in w for c in ('\r', '\n', '\x00')):
                    raise ValueError('唤醒词格式无效或不在列表中')
                lbl = label_of(w)
                if lbl in reserved_muse:
                    raise ValueError(f'「{lbl}」是 Muse 专属唤醒词，不能加入普通唤醒词')
                if w not in known and not _is_valid_custom_raw(w)[0]:
                    raise ValueError('唤醒词格式无效或不在列表中')
                if w and w not in seen_w and lbl not in seen_lbls:
                    seen_w.add(w)
                    seen_lbls.add(lbl)
                    words.append(w)
            if not words:
                raise ValueError('至少要留一个唤醒词')
            if len(words) > MAX_ACTIVE_WAKE_WORDS:
                raise ValueError(f'最多同时启用 {MAX_ACTIVE_WAKE_WORDS} 个唤醒词，请先取消一个')
            out[key] = words
        elif key == 'custom_wake_words':
            if not isinstance(v, list):
                raise ValueError('自定义唤醒词列表格式不对')
            customs = []
            for item in v:
                if not isinstance(item, str) or not item.strip() or any(c in item for c in ('\r', '\n', '\x00')):
                    raise ValueError('自定义唤醒词格式错误')
                s = item.strip()
                if s in PRESET_RAWS:
                    continue
                if label_of(s) in reserved_muse:
                    raise ValueError(f'「{label_of(s)}」是 Muse 专属唤醒词，不能保存为自定义唤醒词')
                ok_raw, err_raw = _is_valid_custom_raw(s)
                if s not in (cfg.get('custom_wake_words') or []) and not ok_raw:
                    raise ValueError(err_raw or '自定义唤醒词音素无效')
                if s not in customs:
                    customs.append(s)
            if len(customs) > MAX_CUSTOM_WAKE_WORDS:
                raise ValueError(f'自定义唤醒词最多保存 {MAX_CUSTOM_WAKE_WORDS} 个')
            out[key] = customs
        elif key == 'muse_wake_enabled':
            if not isinstance(v, bool):
                raise ValueError('Muse 唤醒开关要是开或关')
            out[key] = v
        elif key == 'muse_wake_word':
            if not isinstance(v, str) or not v.strip() or any(c in v for c in ('\r', '\n', '\x00')):
                raise ValueError('Muse 唤醒词格式不对')
            s = v.strip()
            if s != MUSE_DEFAULT_WAKE_WORD:
                ok_raw, err_raw = _is_valid_custom_raw(s)
                if not ok_raw:
                    raise ValueError(err_raw or 'Muse 唤醒词音素无效')
            lbl = label_of(s)
            active_labels = {
                label_of(w)
                for w in (
                    [p[0] for p in PRESETS]
                    + list(changes.get('wake_words') if isinstance(changes.get('wake_words'), list) else cfg.get('wake_words') or [])
                    + list(changes.get('custom_wake_words') if isinstance(changes.get('custom_wake_words'), list) else cfg.get('custom_wake_words') or [])
                )
                if isinstance(w, str)
            }
            if lbl in active_labels:
                raise ValueError(f'Muse 专属唤醒词「{lbl}」不能与普通唤醒词重名')
            out[key] = s
        elif key == 'wake_verify':
            if not isinstance(v, bool):
                raise ValueError('唤醒二次确认要是开或关')
            out[key] = 'hub' if v else ''
        elif key == 'wake_local_verify':
            if isinstance(v, bool):
                out[key] = v
            elif isinstance(v, str) and v.strip().lower() in ('muse', 'muse_only'):
                out[key] = 'muse'
            else:
                raise ValueError('本地唤醒二次确认要是开、关或 muse')
        elif key == 'wake_sound':
            if v not in WAKE_SOUNDS:
                raise ValueError('没有这个提示音')
            out[key] = v
        elif key in LIMITS:
            lo, hi, digits = LIMITS[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
                raise ValueError(f'{LABELS[key]}要是数字')
            if not lo <= v <= hi:
                raise ValueError(f'{LABELS[key]}要在 {lo}～{hi} 之间')
            out[key] = round(float(v), digits) if digits else int(v)
        else:
            raise ValueError(f'不支持的设置项：{key}')
    return {k: v for k, v in out.items() if v != cfg.get(k)}
