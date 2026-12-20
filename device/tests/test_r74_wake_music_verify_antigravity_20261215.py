#!/opt/thinksmart/client/current/.venv/bin/python
"""r74 (Antigravity, 2026-12-15): Wake local verifier h<->f confusion & silent-verify music ducking.

Real device logs from 8-inch ThinkSmart View (kws_threshold=0.4 -> strict_level=2) showed:
1. Real user calls to「你好小智」were repeatedly decoded by the 3 MB zipformer as
   `nǐ fàng xiǎo zhī` / `nǐ fāng xiǎo zhī` / `nǐ fāng xiǎo zhè yàng` / `nǐ fàng xiǎo zhì`
   because Mandarin has no `f+ao` syllable and voiceless-fricative `h<->f` confusion maps `hǎo`
   onto `fāng/fàng/fā/fó/fǒu`.
2. While local verification ran silently (`state='connecting'`, `wake_silent=True`),
   `thinksmart-qqmusic.py` and `Client.background_target()` ducked/paused music immediately before
   verification succeeded, causing audible volume drops even when the voice pill stayed hidden.
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
CLIENT_ROOT = (
    (DEV_DIR / 'xiaozhi-client') if IS_REPO
    else (Path('/opt/thinksmart/client/1.0.0-self') if Path('/opt/thinksmart/client/1.0.0-self').is_dir()
          else Path('/opt/thinksmart/client/current'))
)
QQMUSIC_PY = (DEV_DIR / 'qqmusic' / 'thinksmart-qqmusic.py') if IS_REPO else Path('/usr/local/bin/thinksmart-qqmusic.py')

if str(CLIENT_ROOT) not in sys.path:
    sys.path.insert(0, str(CLIENT_ROOT))


def _load_kws_rules():
    fake = {'numpy': types.ModuleType('numpy'), 'sherpa_onnx': types.ModuleType('sherpa_onnx')}
    path = CLIENT_ROOT / 'thinksmart_client' / 'kws.py'
    with mock.patch.dict(sys.modules, fake):
        loader = importlib.machinery.SourceFileLoader('kws_rules_r74', str(path))
        spec = importlib.util.spec_from_loader('kws_rules_r74', loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod


def _toks(pinyin: str) -> list[str]:
    inits = ('zh', 'ch', 'sh', 'b', 'p', 'm', 'f', 'd', 't', 'n', 'l', 'g', 'k', 'h', 'j', 'q', 'x', 'r', 'z', 'c', 's', 'y', 'w')
    out = []
    for syl in pinyin.split():
        for i in inits:
            if syl.startswith(i) and len(syl) > len(i):
                out += [i, syl[len(i):]]
                break
        else:
            out.append(syl)
    return out


class WakeVerifierFricativeConfusionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.K = _load_kws_rules()

    def _verify(self, label: str, pinyin: str, strict_level: int = 2):
        return self.K.Kws.verify_local_tokens(label, _toks(pinyin), strict_level=strict_level)

    def test_real_device_xiaozhi_hearings_accepted(self):
        # Exact hearings captured from thinksmart-8 journal on Dec 14 & Dec 15
        for heard in (
            'nǐ fàng xiǎo zhī',
            'nǐ fāng xiǎo zhī',
            'nǐ fāng xiǎo zhè yàng',
            'nǐ fàng xiǎo zhì',
            'nǐ fǒu xiǎo zhì',
            'nǐ fā xiǎo zhì',
            'nǐ fó xiǎo zhì',
            'nǐ fàng xiǎo zì',
            'nǐ fàng xiǎo shì',
        ):
            for lvl in (0, 1, 2):
                ok, why = self._verify('你好小智', heard, strict_level=lvl)
                self.assertTrue(ok, f'strict={lvl} {heard!r} should pass, got {why}')

    def test_real_device_noise_and_conversational_f_phrases_rejected(self):
        # Real background speech/TV false triggers from thinksmart-8 + conversational f-lookalikes
        for heard in (
            'zhè zhǒng hǎo xiàng shì wǒ miào',
            'nǐ hǎo nǔ lì ba wǒ gēn',
            'bù xíng nǐ yě xiǎo shí lǎo ba',
            'lái nǐ shuō shǎo qù nǐ',
            'èr xiǎo jiě chī',
            'nǐ zuì hǎo shàng jì hǎo zhè shì',
            'fàng xiǎo zhì',           # no preceding ni-like syllable
            'zhè fàng xiǎo zhì',       # non-ni g1 must not accept f-initial g2 even at strict=0
            'nǐ fā xiǎo shì',          # "你发小是..."
            'nǐ fàng xiǎo zhī ma',     # bad follow tone1 (芝麻)
            'nǐ fàng xiǎo zhū',        # 小猪
            'nǐ fàng xiǎo zi',         # neutral zi (小子)
        ):
            for lvl in (1, 2):
                ok, why = self._verify('你好小智', heard, strict_level=lvl)
                self.assertFalse(ok, f'strict={lvl} {heard!r} should reject, got {why}')
        # Non-ni g1 + f-initial g2 stays rejected even at strict_level=0
        ok0, why0 = self._verify('你好小智', 'zhè fàng xiǎo zhì', strict_level=0)
        self.assertFalse(ok0, f'strict=0 non-ni f-initial should reject, got {why0}')

    def test_muse_accepts_full_f_greeting_but_rejects_truncated_fa_meiyou(self):
        ok_full, why_full = self._verify('你好缪斯', 'nǐ fàng miù sī', strict_level=2)
        self.assertTrue(ok_full, f'nǐ fàng miù sī should pass ({why_full})')
        for bad in (
            'nǐ fā méi yǒu', 'nǐ fàng méi yǒu', 'fā méi yǒu', 'nǐ fā miù',
            'nǐ hǎo nǐ yǒu shì', 'nǐ hǎo nǐ yǒu shí jiān', 'nǐ hǎo nǐ yǒu sì', 'nǐ hǎo nǐ yǒu',
            # Everyday 3-syllable phrases without 斯 must not pass mu_en_ok when nǐ is also missing
            'hái méi yǒu', 'dōu méi yǒu', 'kě méi yǒu', 'hǎo méi yǒu',
        ):
            ok, why = self._verify('你好缪斯', bad, strict_level=2)
            self.assertFalse(ok, f'{bad!r} should reject, got {why}')
        # Missing nǐ + missing coda on English phones also rejected
        ok_en_short, _ = self.K.Kws.verify_local_tokens('你好缪斯', ['h', 'ǎo', 'M', 'Y', 'UW1'], strict_level=2)
        self.assertFalse(ok_en_short)
        # Empty / <=2-syllable decodings fail closed for 你好缪斯 (stops lunch/echo heard - false wakes)
        for short_toks in ([], ['n', 'ǐ'], ['m', 'ìng', 'a']):
            ok_s, why_s = self.K.Kws.verify_local_tokens('你好缪斯', short_toks, strict_level=2)
            self.assertFalse(ok_s, f'{short_toks!r} should reject, got {why_s}')
            self.assertEqual(why_s, 'mu_short_reject')
        # XiaoZhi retains its short_unclear behavior
        ok_xz_s, why_xz_s = self.K.Kws.verify_local_tokens('你好小智', ['n', 'ǐ'], strict_level=2)
        self.assertTrue(ok_xz_s)
        self.assertEqual(why_xz_s, 'short_unclear')
        # Real M8 human nasal shift: nǐ hǎo nǐ yǒu sǐ (10:28:16) passes, while nǐ yǒu without sī/sǐ stays rejected
        ok_sn, why_sn = self._verify('你好缪斯', 'nǐ hǎo nǐ yǒu sǐ', strict_level=2)
        self.assertTrue(ok_sn, f'nǐ hǎo nǐ yǒu sǐ should pass, got {why_sn}')
        self.assertEqual(why_sn, 'mu_split_n_ok')

    def test_bilingual_en_phone_muse_verification_and_keyword_lines(self):
        from thinksmart_client import assistant, config as client_config

        # Native zh-en CMU phoneme decodings of "你好 Muse" (isolated, with trailing command, bridged, or lost coda)
        for toks, want_why in (
            (['n', 'ǐ', 'h', 'ǎo', 'M', 'Y', 'UW1', 'Z'], 'mu_en_phone_ok'),
            (['n', 'ǐ', 'h', 'ǎo', 'M', 'Y', 'UW1', 'S'], 'mu_en_phone_ok'),
            (['n', 'ǐ', 'h', 'ǎo', 'M', 'UW1', 'Z'], 'mu_en_phone_ok'),
            (['n', 'ǐ', 'h', 'ǎo', 'M', 'Y', 'UW1', 'Z', 'j', 'īn', 't', 'iān'], 'mu_en_phone_ok'),
            (['n', 'ǐ', 'h', 'ǎo', 'm', 'Y', 'UW1', 'Z'], 'mu_en_phone_ok'),
            (['n', 'ǐ', 'h', 'ǎo', 'w', 'o', 'M', 'Y', 'UW1', 'Z'], 'mu_en_phone_ok'),
            (['n', 'ǐ', 'h', 'ǎo', 'M', 'Y', 'UW1'], 'mu_en_phone_end_ok'),
        ):
            for lvl in (1, 2):
                ok, why = self.K.Kws.verify_local_tokens('你好缪斯', toks, strict_level=lvl)
                self.assertTrue(ok, f'strict={lvl} {toks!r} should pass, got {why}')
                self.assertEqual(why, want_why)

        # English movie speech, "Hello music", "你好 music", "你好 museum", "你好 musing", "你好 move" must reject
        for toks in (
            ['HH', 'AH0', 'L', 'OW1', 'M', 'Y', 'UW1', 'Z', 'IH0', 'K'],
            ['HH', 'AH0', 'L', 'OW1', 'M', 'Y', 'UW1', 'Z'],
            ['n', 'ǐ', 'h', 'ǎo', 'M', 'Y', 'UW1', 'Z', 'IH0', 'K'],
            ['n', 'ǐ', 'h', 'ǎo', 'M', 'Y', 'UW1', 'Z', 'AH0', 'K'],
            ['n', 'ǐ', 'h', 'ǎo', 'M', 'Y', 'UW1', 'Z', 'IH0', 'NG'],
            ['n', 'ǐ', 'h', 'ǎo', 'M', 'Y', 'UW1', 'Z', 'IY0', 'AH0', 'M'],
            ['n', 'ǐ', 'h', 'ǎo', 'M', 'UW1', 'V'],
            ['n', 'ǐ', 'h', 'ǎo', 'M', 'UW1'],
            ['n', 'ǐ', 'f', 'ā', 'M', 'Y', 'UW1'],
            ['DH', 'EH1', 'R', 'IH0', 'Z', 'AH0', 'G', 'L', 'AE1', 'S', 'AA1', 'N'],
        ):
            for lvl in (1, 2):
                ok, why = self.K.Kws.verify_local_tokens('你好缪斯', toks, strict_level=lvl)
                self.assertFalse(ok, f'strict={lvl} {toks!r} should reject, got {why}')

        # Bilingual keyword lines replace Mandarin approximations with M Y UW1 Z / M Y UW1 S
        cfg = {
            **client_config.DEFAULTS,
            'wake_words': [assistant.PRESETS[0][0]],
            'muse_wake_enabled': True,
            'kws_score': 2.0,
            'kws_threshold': 0.4,
            'wake_local_verify': 'muse',
        }
        en_lines = assistant.kws_keyword_lines(cfg, muse_allowed=True, en_phones=True)
        self.assertEqual(
            en_lines,
            [
                'n ǐ h ǎo x iǎo zh ì :2 #0.36 @你好小智',
                'n ǐ h ǎo m iù s ī :2.6 #0.25 @你好缪斯',
                'n ǐ h ǎo m iū s ī :2.4 #0.27 @你好缪斯',
                'n ǐ h ǎo M Y UW1 Z :2.6 #0.25 @你好缪斯',
                'n ǐ h ǎo M Y UW1 S :2.4 #0.27 @你好缪斯',
            ],
        )
        en_tight = assistant.kws_keyword_lines({**cfg, 'wake_local_verify': False}, muse_allowed=True, en_phones=True)
        self.assertEqual(
            en_tight,
            [
                'n ǐ h ǎo x iǎo zh ì :2 #0.36 @你好小智',
                'n ǐ h ǎo m iù s ī :2.5 #0.28 @你好缪斯',
                'n ǐ h ǎo m iū s ī :2.3 #0.3 @你好缪斯',
                'n ǐ h ǎo M Y UW1 Z :2.5 #0.28 @你好缪斯',
            ],
        )
        self.assertNotEqual(
            assistant.kws_spec_key(cfg, muse_allowed=True, en_phones=False),
            assistant.kws_spec_key(cfg, muse_allowed=True, en_phones=True),
        )

        # model_supports_en_phones detects bilingual vs Chinese-only vocabularies
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            d_zh = Path(td) / 'kws-zh'
            d_zh.mkdir()
            (d_zh / 'tokens.txt').write_text('<blk> 0\nn 1\nǐ 2\nh 3\nǎo 4\n', encoding='utf-8')
            d_en = Path(td) / 'kws-zh-en'
            d_en.mkdir()
            (d_en / 'tokens.txt').write_text('<blk> 0\nn 1\nM 2\nY 3\nUW1 4\nZ 5\n', encoding='utf-8')
            self.assertFalse(self.K.model_supports_en_phones(str(d_zh)))
            self.assertTrue(self.K.model_supports_en_phones(str(d_en)))
            self.assertFalse(self.K.model_supports_en_phones(str(Path(td) / 'missing')))

            # Sibling kws-zh-en discovery for English-speech veto when primary is kws-zh
            for fn in ('encoder.onnx', 'decoder.onnx', 'joiner.onnx'):
                (d_en / fn).write_bytes(b'x')
            self.assertEqual(self.K._find_en_veto_dir(str(d_zh)), str(d_en))
            self.assertEqual(self.K._find_en_veto_dir(str(d_en)), '')

        # English-speech veto blocks English movies/dialogue while allowing Mandarin & bilingual "你好 Muse"
        self.assertTrue(self.K.Kws._is_non_muse_en_speech(
            '你好缪斯',
            ['DH', 'EH1', 'R', 'IH1', 'Z', 'AH0', 'G', 'L', 'AE1', 'S', 'AA1', 'N'],
            strict_level=2,
        ))
        self.assertTrue(self.K.Kws._is_non_muse_en_speech(
            '你好缪斯',
            ['HH', 'AH0', 'L', 'OW1', 'M', 'Y', 'UW1', 'Z', 'IH0', 'K', 'P', 'L', 'EY1'],
            strict_level=2,
        ))
        self.assertFalse(self.K.Kws._is_non_muse_en_speech(
            '你好缪斯',
            ['n', 'ǐ', 'h', 'ǎo', 'm', 'éi', 'y', 'ǒu', 's', 'ī'],
            strict_level=2,
        ))
        self.assertFalse(self.K.Kws._is_non_muse_en_speech(
            '你好缪斯',
            ['n', 'ǐ', 'h', 'ǎo', 'M', 'Y', 'UW1', 'Z', 'P', 'L', 'EY1', 'S', 'AH1', 'M', 'JH', 'AE1', 'Z'],
            strict_level=2,
        ))
        self.assertFalse(self.K.Kws._is_non_muse_en_speech(
            '你好小智',
            ['DH', 'EH1', 'R', 'IH1', 'Z', 'AH0', 'G', 'L', 'AE1', 'S'],
            strict_level=2,
        ))
        # Real M8 log (10:41:49): short 7-phoneme "HH IY1 HH AW1 M IH1 S" from human "你好 Muse" must NOT veto
        self.assertFalse(self.K.Kws._is_non_muse_en_speech(
            '你好缪斯',
            ['HH', 'IY1', 'HH', 'AW1', 'M', 'IH1', 'S'],
            strict_level=2,
        ))

        # Parallel en_veto execution in verify_local_hit vetoes English speech and tolerates en_veto errors
        import threading
        try:
            import numpy as _np
        except Exception:
            _np = None
        if _np is not None:
            seen_pads = []

            class _FakeStream:
                def __init__(self):
                    self.lens = []
                def accept_waveform(self, _rate, samples):
                    self.lens.append(len(samples))
                def input_finished(self):
                    if len(self.lens) >= 2:
                        seen_pads.append(self.lens[-1])

            class _FakeRec:
                def __init__(self, out_tokens, fail=False):
                    self.out_tokens = out_tokens
                    self.fail = fail
                def create_stream(self): return _FakeStream()
                def is_ready(self, _st): return False
                def decode_stream(self, _st): pass
                def get_result_all(self, _st):
                    if self.fail:
                        raise RuntimeError('en boom')
                    return types.SimpleNamespace(tokens=self.out_tokens)

            from thinksmart_client.kws import Kws as RealKws, _LOCAL_RECOGNIZERS
            fk = object.__new__(RealKws)
            fk._model_dir = '/fake/r74-zh'
            fk._en_veto_dir = '/fake/r74-en'
            fk._local_verify = True
            pcm = (0.1 * _np.sin(2.0 * _np.pi * 440.0 * _np.arange(32000, dtype=_np.float32) / 16000.0)).astype(_np.float32)
            # Simulate typical post-word end_ago=0.55s hit_meta so pad flooring is verified (>=4800)
            meta = ([1.0, 1.2, 1.4, 1.65], 2.20)
            _LOCAL_RECOGNIZERS['/fake/r74-zh'] = (threading.Lock(), _FakeRec([]))  # empty primary (heard -)
            _LOCAL_RECOGNIZERS['/fake/r74-en'] = (threading.Lock(), _FakeRec(['DH', 'EH1', 'R', 'IH1', 'Z', 'AH0', 'G', 'L', 'AE1', 'S']))
            try:
                ok_v, why_v = fk.verify_local_hit(pcm, '你好缪斯', hit_meta=meta, strict_level=2)
                self.assertFalse(ok_v)
                self.assertEqual(why_v, 'mu_en_speech_veto')
                self.assertTrue(fk.last_local_heard.startswith('EN: '))
                self.assertTrue(seen_pads and min(seen_pads) >= 4800, f'zipformer flush pad must be >=4800, got {seen_pads}')

                # Empty/short primary MUST fail closed when zh-en hears unrelated speech, empty, or errors
                _LOCAL_RECOGNIZERS['/fake/r74-en'] = (threading.Lock(), _FakeRec(['n', 'ǐ', 'z', 'i', 'y', 'ě', 'm', 'íng']))
                ok_su, why_su = fk.verify_local_hit(pcm, '你好缪斯', hit_meta=meta, strict_level=2)
                self.assertFalse(ok_su)
                self.assertEqual(why_su, 'mu_short_reject')
                self.assertTrue(fk.last_local_heard.startswith('ZH-EN: '))

                _LOCAL_RECOGNIZERS['/fake/r74-en'] = (threading.Lock(), _FakeRec([]))
                ok_empty, why_empty = fk.verify_local_hit(pcm, '你好缪斯', hit_meta=meta, strict_level=2)
                self.assertFalse(ok_empty)
                self.assertEqual(why_empty, 'mu_short_reject')

                _LOCAL_RECOGNIZERS['/fake/r74-en'] = (threading.Lock(), _FakeRec([], fail=True))
                ok_sf, why_sf = fk.verify_local_hit(pcm, '你好缪斯', hit_meta=meta, strict_level=2)
                self.assertFalse(ok_sf)
                self.assertEqual(why_sf, 'mu_short_reject')

                # Empty/short primary CAN be rescued only when zh-en positively hears 你好 Muse
                _LOCAL_RECOGNIZERS['/fake/r74-en'] = (threading.Lock(), _FakeRec(['n', 'ǐ', 'h', 'ǎo', 'M', 'Y', 'UW1', 'Z']))
                ok_res, why_res = fk.verify_local_hit(pcm, '你好缪斯', hit_meta=meta, strict_level=2)
                self.assertTrue(ok_res)
                self.assertEqual(why_res, 'en_rescue_mu_en_phone_ok')

                # Genuine primary accept is vetoed by English movie speech, and preserved if en_veto raises
                _LOCAL_RECOGNIZERS['/fake/r74-zh'] = (threading.Lock(), _FakeRec(['n', 'ǐ', 'h', 'ǎo', 'm', 'éi', 'y', 'ǒu', 's', 'ī']))
                _LOCAL_RECOGNIZERS['/fake/r74-en'] = (threading.Lock(), _FakeRec(['DH', 'EH1', 'R', 'IH1', 'Z', 'AH0', 'G', 'L', 'AE1', 'S']))
                ok_mv, why_mv = fk.verify_local_hit(pcm, '你好缪斯', hit_meta=meta, strict_level=2)
                self.assertFalse(ok_mv)
                self.assertEqual(why_mv, 'mu_en_speech_veto')

                _LOCAL_RECOGNIZERS['/fake/r74-en'] = (threading.Lock(), _FakeRec([], fail=True))
                ok_e, why_e = fk.verify_local_hit(pcm, '你好缪斯', hit_meta=meta, strict_level=2)
                self.assertTrue(ok_e)
                self.assertEqual(why_e, 'mu_split_ok')

                # Pure silence window on 你好缪斯 rejects immediately
                ok_q, why_q = fk.verify_local_hit(_np.zeros(8000, dtype=_np.float32), '你好缪斯', strict_level=2)
                self.assertFalse(ok_q)
                self.assertEqual(why_q, 'mu_quiet_reject')
            finally:
                _LOCAL_RECOGNIZERS.pop('/fake/r74-zh', None)
                _LOCAL_RECOGNIZERS.pop('/fake/r74-en', None)


class SilentVerifyDuckingTests(unittest.TestCase):
    def test_qqmusic_sse_watcher_respects_wake_silent(self):
        src = QQMUSIC_PY.read_text(encoding='utf-8')
        # Keep r5 audit contract lines intact
        self.assertIn("voice_busy = st in ('connecting', 'thinking', 'speaking')", src)
        self.assertIn("listen_duck = (st == 'listening')", src)
        self.assertIn("if st == 'connecting' and bool(s_obj.get('wake_silent')):", src)
        idx_vb = src.index("voice_busy = st in ('connecting', 'thinking', 'speaking')")
        idx_ws = src.index("if st == 'connecting' and bool(s_obj.get('wake_silent')):")
        idx_ld = src.index("listen_duck = (st == 'listening')")
        self.assertLess(idx_vb, idx_ws)
        self.assertLess(idx_ws, idx_ld)

    def test_client_background_target_and_wake_exit_silent_connecting(self):
        try:
            from thinksmart_client.app import BACKGROUND_DUCKED, Client
        except Exception as exc:
            self.skipTest(f'thinksmart_client.app not importable locally: {exc}')

        cli = object.__new__(Client)
        cli.ring = None
        cli.preview = None
        cli.held_volume = None
        cli._broadcast_task = None
        cli._intercom_active = lambda: False
        cli._muse_call_active = lambda: False
        cli.audio = types.SimpleNamespace(player=types.SimpleNamespace(buffered=lambda: 0.0))
        cli.state = 'connecting'
        cli._silent_verifying = True

        with mock.patch('thinksmart_client.app.CALL_FLAG', Path('/nonexistent/r74-flag')):
            # Silent verification must not duck Bluetooth background audio
            self.assertEqual(cli.background_target(), 1.0)
            # Active connecting (wake verified / button wake) must duck
            cli._silent_verifying = False
            self.assertEqual(cli.background_target(), BACKGROUND_DUCKED)

        # Verify wake() refreshes state='connecting' (wake_silent=False) if hub is still connecting
        states = []
        cli.cfg = {'follow_up_seconds': 10, 'wake_sound': 'off'}
        cli.state = 'connecting'
        cli._silent_verifying = True
        cli._reply_gen = 0
        cli._user_gen = 0
        cli._wake_test_seq = 0
        cli._wake_test_until = 0.0
        cli._active_route = 'default'
        cli.backlog = None
        cli.keys = types.SimpleNamespace(mic_on=True)
        cli.screen = types.SimpleNamespace(poke=lambda: None)
        cli.events = types.SimpleNamespace(publish=lambda *_a, **_kw: None)
        cli.hub = types.SimpleNamespace(connected=False)
        cli.in_turn = lambda: False
        cli.mic_off_toast = lambda: False
        cli.chime = lambda *_a, **_kw: None
        cli._muse_plugin_enabled = lambda: False
        cli.set_state = lambda s: (states.append((s, cli._silent_verifying)), setattr(cli, 'state', s))

        async def _fake_ensure_connected():
            cli.hub.connected = True
            return True

        async def _fake_start_listening(_mode, *, live_capable=False):
            self.assertTrue(live_capable)
            cli.set_state('listening')
            return True

        cli.ensure_connected = _fake_ensure_connected
        cli.start_listening = _fake_start_listening

        asyncio.run(cli.wake('voice', chimed=True))
        self.assertEqual(states, [('connecting', False), ('listening', False)])

    def test_wake_local_verify_switch_disables_local_second_pass(self):
        from thinksmart_client import assistant, config as client_config

        self.assertIs(client_config.DEFAULTS['wake_local_verify'], True)
        self.assertIs(assistant.view({'wake_words': [assistant.PRESETS[0][0]], 'wake_local_verify': False})['wake_local_verify'], False)
        self.assertEqual(assistant.normalize({'wake_local_verify': True}, {'wake_local_verify': False}), {'wake_local_verify': False})
        with self.assertRaises(ValueError):
            assistant.normalize({'wake_local_verify': True}, {'wake_local_verify': 'no'})

        # Tightened Muse keyword lines when local verification is disabled (drops méi yǒu sī / miào sī / sǐ)
        tight_cfg = {
            **client_config.DEFAULTS,
            'wake_words': [assistant.PRESETS[0][0]],
            'muse_wake_enabled': True,
            'kws_score': 2.0,
            'kws_threshold': 0.4,
            'wake_local_verify': False,
        }
        tight_lines = assistant.kws_keyword_lines(tight_cfg, muse_allowed=True)
        self.assertEqual(
            tight_lines,
            [
                'n ǐ h ǎo x iǎo zh ì :2 #0.36 @你好小智',
                'n ǐ h ǎo m iù s ī :2.5 #0.28 @你好缪斯',
                'n ǐ h ǎo m iū s ī :2.3 #0.3 @你好缪斯',
                'n ǐ h ǎo m iù z ī :2.3 #0.3 @你好缪斯',
            ],
        )
        self.assertEqual(assistant.kws_effective_paths(tight_cfg, muse_allowed=True), 10)
        # Default (wake_local_verify=True) uses 6 human-matched Muse variants (1 Xiaozhi + 6 Muse = 7 lines)
        self.assertEqual(len(assistant.kws_keyword_lines({**tight_cfg, 'wake_local_verify': True}, muse_allowed=True)), 7)

        # Muse-only local verify mode ('muse'): 你好小智 skips local verify, 你好缪斯 uses 6 human-matched variants with 0.50x slider tracking
        muse_only_cfg = {**tight_cfg, 'wake_local_verify': 'muse'}
        self.assertEqual(assistant.local_verify_labels(muse_only_cfg), frozenset({'你好缪斯'}))
        self.assertEqual(assistant.normalize({'wake_local_verify': False}, {'wake_local_verify': 'muse'}), {'wake_local_verify': 'muse'})
        self.assertEqual(assistant.view(muse_only_cfg)['wake_local_verify'], 'muse')
        muse_only_lines = assistant.kws_keyword_lines(muse_only_cfg, muse_allowed=True)
        self.assertEqual(muse_only_lines[0], 'n ǐ h ǎo x iǎo zh ì :2 #0.36 @你好小智')
        self.assertEqual(len(muse_only_lines), 7)
        self.assertIn('n ǐ h ǎo m iù s ī :2.6 #0.25 @你好缪斯', muse_only_lines)
        self.assertIn('n ǐ h ǎo m iū s ī :2.4 #0.27 @你好缪斯', muse_only_lines)
        self.assertIn('n ǐ h ǎo m iù z ī :2.4 #0.27 @你好缪斯', muse_only_lines)
        self.assertIn('n ǐ h ǎo m iù s ǐ :2.4 #0.27 @你好缪斯', muse_only_lines)
        self.assertIn('n ǐ h ǎo m éi y ǒu s ī :2.5 #0.27 @你好缪斯', muse_only_lines)
        self.assertIn('n ǐ h ǎo m ì s ī :2.3 #0.28 @你好缪斯', muse_only_lines)
        for noisy in ('m ò s ī', 'm ù s ī', 'm iào s ī'):
            self.assertFalse(any(noisy in ln for ln in muse_only_lines), f'noisy variant {noisy!r} should be dropped')
        self.assertEqual(assistant.kws_effective_paths(muse_only_cfg, muse_allowed=True), 12)

        K = _load_kws_rules()
        fake_kws = object.__new__(K.Kws)
        fake_kws._model_dir = '/fake/model'
        fake_kws._local_verify = False
        K._LOCAL_RECOGNIZERS['/fake/model'] = (None, object())
        try:
            self.assertFalse(fake_kws.has_local_verifier())
            fake_kws._local_verify = True
            self.assertTrue(fake_kws.has_local_verifier())
        finally:
            K._LOCAL_RECOGNIZERS.pop('/fake/model', None)

        try:
            from thinksmart_client.app import Client
        except Exception as exc:
            self.skipTest(f'thinksmart_client.app not importable locally: {exc}')

        with mock.patch.object(Path, 'is_file', return_value=True):
            self.assertFalse(Client._need_keep_recent(
                {'wake_verify': '', 'wake_local_verify': False},
                [assistant.PRESETS[0][0], assistant.MUSE_DEFAULT_WAKE_WORD],
                '/fake/kws',
            ))
            self.assertTrue(Client._need_keep_recent(
                {'wake_verify': '', 'wake_local_verify': True},
                [assistant.PRESETS[0][0]],
                '/fake/kws',
            ))

        # voice_wake must bypass local verification immediately when wake_local_verify=False
        cli = object.__new__(Client)
        cli.cfg = {**client_config.DEFAULTS, 'wake_verify': '', 'wake_local_verify': False}
        cli.backlog = None
        cli.ring = None
        cli.verifier = None
        cli.uploading = False
        cli.keys = types.SimpleNamespace(mic_on=True)
        cli._intercom_active = lambda: False
        cli._muse_call_active = lambda: False
        cli._muse_plugin_enabled = lambda: True
        called_verify = []
        cli.kws = types.SimpleNamespace(
            has_local_verifier=lambda: True,
            verify_local_hit=lambda *_a, **_kw: (called_verify.append(1) or (False, 'xz_reject')),
        )
        woke = []

        async def _fake_wake(source='button', **kw):
            woke.append((source, kw))

        cli.wake = _fake_wake
        asyncio.run(cli.voice_wake('你好小智', [0.0] * 3200))
        self.assertEqual(called_verify, [])
        self.assertEqual(woke, [('voice', {})])

        # Under wake_local_verify='muse': 你好小智 still wakes immediately, while 你好缪斯 runs local verify
        cli.cfg = {**client_config.DEFAULTS, 'wake_verify': '', 'wake_local_verify': 'muse', 'muse_wake_enabled': True}
        woke.clear()
        called_verify.clear()
        asyncio.run(cli.voice_wake('你好小智', [0.0] * 3200))
        self.assertEqual(called_verify, [])
        self.assertEqual(woke, [('voice', {})])

        woke.clear()
        cli.state = 'idle'
        cli.ptt_held = False
        cli._reply_gen = 0
        cli._verifying_wake = 0
        cli._silent_verifying = False
        cli.screen_phase = 'awake'
        cli.hub = types.SimpleNamespace(connected=True)
        cli.in_turn = lambda: False
        cli.mic_off_toast = lambda: False
        cli.set_state = lambda s, **_kw: setattr(cli, 'state', s)
        cli.kws = types.SimpleNamespace(
            has_local_verifier=lambda: True,
            verify_local_hit=lambda *_a, **_kw: (called_verify.append('muse') or (False, 'mu_reject')),
            clear_refractory=lambda: None,
            last_local_heard='gē gē ne',
        )
        asyncio.run(cli.voice_wake('你好缪斯', [0.0] * 3200))
        self.assertEqual(called_verify, ['muse'])
        self.assertEqual(woke, [])
        self.assertEqual(cli.state, 'idle')


if __name__ == '__main__':
    unittest.main()
