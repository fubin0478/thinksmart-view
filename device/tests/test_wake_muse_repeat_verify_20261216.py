"""Repeated Muse wake phrase (缪斯缪斯) local verification.

On-device (2026-12-16): playing music false-woke 缪斯缪斯 65 times in 48 h
(菠萝菠萝: 3). Playback from other apps (QQ music / AirPlay) is not in the echo
canceller's far reference, so lyrics reach the mic uncancelled, and this label
had no second-stage local verification. The verifier now requires two mu-si
units in sequence; a single loose match from a song is rejected. A custom Muse
wake label is also included in local_verify_labels().
"""
from __future__ import annotations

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
CLIENT_ROOT = DEV_DIR / 'xiaozhi-client'


def _load(name):
    fake = {'numpy': types.ModuleType('numpy'), 'sherpa_onnx': types.ModuleType('sherpa_onnx')}
    path = CLIENT_ROOT / 'thinksmart_client' / f'{name}.py'
    with mock.patch.dict(sys.modules, fake):
        loader = importlib.machinery.SourceFileLoader(f'{name}_repeat_verify', str(path))
        spec = importlib.util.spec_from_loader(f'{name}_repeat_verify', loader)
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


class MuseRepeatVerifyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.K = _load('kws')
        cls.A = _load('assistant')

    def _verify(self, pinyin):
        return self.K.Kws.verify_local_tokens('缪斯缪斯', _toks(pinyin), strict_level=1)

    def test_two_units_accepted(self):
        for heard in ('miù sī miù sī', 'méi yǒu sī méi yǒu sī', 'miù sī a miù sī'):
            ok, why = self._verify(heard)
            self.assertTrue(ok, f'{heard!r} should pass, got {why}')

    def test_single_unit_from_lyrics_rejected(self):
        for heard in ('wǒ méi yǒu sī niàn', 'miù sī', 'méi yǒu shí jiān', 'méi yǒu shì'):
            ok, why = self._verify(heard)
            self.assertFalse(ok, f'{heard!r} should reject, got {why}')

    def test_custom_muse_label_is_locally_verified(self):
        cfg = {'muse_wake_enabled': True,
               'muse_wake_word': 'm iù s ī m iù s ī @缪斯缪斯'}
        self.assertIn('缪斯缪斯', self.A.local_verify_labels(cfg))
        self.assertIn('缪斯缪斯', self.A.local_verify_labels({**cfg, 'wake_local_verify': 'muse'}))
        self.assertNotIn('缪斯缪斯', self.A.local_verify_labels({'muse_wake_enabled': False}))


if __name__ == '__main__':
    unittest.main()
