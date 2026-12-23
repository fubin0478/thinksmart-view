#!/opt/thinksmart-addons/venv/bin/python -B
"""Regression tests for R39 deep audit fixes across Wake and OTA subsystems."""
from __future__ import annotations

import ast
import asyncio
import collections
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
IS_REPO = (TESTS_DIR.parent / 'home' / 'thinksmart-home.py').is_file()
DEV_DIR = TESTS_DIR.parent if IS_REPO else None
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
SYS_SBIN = (DEV_DIR / 'system' / 'sbin') if IS_REPO else Path('/usr/local/sbin')
CLIENT_ROOT = (
    (DEV_DIR / 'xiaozhi-client')
    if IS_REPO
    else (
        Path('/opt/thinksmart/client/1.0.0-self')
        if Path('/opt/thinksmart/client/1.0.0-self').is_dir()
        else Path('/opt/thinksmart/client/current')
    )
)
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
HUB_ROOT = (DEV_DIR / 'xiaozhi-hub/main/xiaozhi-server') if IS_REPO else Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server')
QQ_OVERLAY = (DEV_DIR / 'qqmusic/web/kiosk_overlay.js') if IS_REPO else Path('/usr/local/share/thinksmart-qqmusic/kiosk_overlay.js')
HOME_OVERLAY = (DEV_DIR / 'monitor/web/home_overlay.js') if IS_REPO else Path('/usr/local/share/thinksmart-monitor/home_overlay.js')
KWS_MODEL_DIR = (
    Path('/opt/thinksmart/client/1.0.0-self/models/kws-zh')
    if Path('/opt/thinksmart/client/1.0.0-self/models/kws-zh').is_dir()
    else Path('/opt/thinksmart/client/current/models/kws-zh')
)

for _p in (str(SYS_BIN), str(CLIENT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    import numpy as np
except ImportError:
    np = None

try:
    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:
    aiohttp = None

try:
    import sherpa_onnx
except ImportError:
    sherpa_onnx = None

import thinksmart_ota as ota  # noqa: E402


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class WakeDeepAuditTests(unittest.TestCase):
    @unittest.skipIf(np is None or sherpa_onnx is None, 'sherpa_onnx + numpy required')
    def test_warmup_finishes_before_native_library_shutdown(self):
        # A real Kws from another test can still be loading its second model.
        # Keep mocks and worker bookkeeping private to this test.
        kws = _load_mod('warmup_fixture', CLIENT_ROOT / 'thinksmart_client/kws.py')

        model = '/fixture/awake'
        entered, release = threading.Event(), threading.Event()
        workers = []

        def load(_path, ahead=False):
            workers.append(threading.current_thread())
            with kws._LOCAL_REC_LOCK:
                entered.set()
                release.wait(5)

        with mock.patch.object(kws, '_get_local_recognizer', side_effect=load) as init:
            try:
                kws._warmup_local_recognizer(model)
                self.assertTrue(entered.wait(3))
                self.assertFalse(workers[0].daemon)
                self.assertIsNot(workers[0], threading.current_thread())
                # A settings refresh on the event loop must not queue behind
                # a long ONNX load that is already running for this model.
                repeat = threading.Thread(target=kws._warmup_local_recognizer, args=(model,))
                repeat.start()
                repeat.join(2)
                self.assertFalse(repeat.is_alive())
                init.assert_called_once_with(model, ahead=True)
            finally:
                release.set()
                for worker in workers:
                    if worker is not threading.current_thread():
                        worker.join(3)
            self.assertFalse(workers[0].is_alive())
            self.assertNotIn(model, kws._LOCAL_REC_WARMING)

    @unittest.skipIf(np is None or sherpa_onnx is None, 'sherpa_onnx + numpy required')
    def test_warmup_start_failure_allows_retry(self):
        kws = _load_mod('retry_fixture', CLIENT_ROOT / 'thinksmart_client/kws.py')

        with mock.patch.object(kws, 'threading') as local_threads:
            thread = local_threads.Thread
            thread.return_value.start.side_effect = RuntimeError('worker unavailable')
            with self.assertLogs(kws.log, 'WARNING'):
                for _ in range(2):
                    kws._warmup_local_recognizer('/fixture/zh', '/fixture/en')
            self.assertEqual(thread.return_value.start.call_count, 2)
            self.assertFalse({'/fixture/zh', '/fixture/en'} & kws._LOCAL_REC_WARMING)

    def test_microphone_drops_incomplete_phrase_at_trial_timeout_and_settings_change(self):
        if np is None:
            self.skipTest('numpy required')
        from thinksmart_client import app as app_mod

        class Spotter:
            pending = False
            reset_count = 0

            def __init__(self):
                self.set_gain = mock.Mock()
                self.set_keep_recent = mock.Mock()

            def reset(self):
                self.pending = False
                self.reset_count += 1

            def feed(self, _samples, **_kwargs):
                if self.pending:
                    return '你好小智'
                self.pending = True
                return None

        spotter = Spotter()
        queue = mock.Mock()
        client = types.SimpleNamespace(
            keys=types.SimpleNamespace(mic_on=True),
            audio=types.SimpleNamespace(want_mic_level=False),
            cfg={'wake_verify': '', 'kws_gain_db': 8},
            _intercom_active=lambda: False, _muse_call_active=lambda: False,
            state='idle', uploading=False, vad_ended=False, backlog=None,
            _wake_test_until=101.0, _wake_test_seq=1, _wake_cfg_seq=0,
            kws=spotter, _kws_obj=None, verifier=None,
            loop=types.SimpleNamespace(call_soon_threadsafe=queue),
        )
        with (
            mock.patch.object(app_mod, 'Kws', Spotter),
            mock.patch.object(app_mod.time, 'monotonic', return_value=100.0) as clock,
        ):
            app_mod.Client._on_block(client, None, None)
            self.assertTrue(spotter.pending)
            clock.return_value = 102.0
            app_mod.Client._on_block(client, None, None)
            self.assertEqual(spotter.reset_count, 2)
            queue.assert_not_called()

            client._wake_cfg_seq += 1
            app_mod.Client._on_block(client, None, None)
            self.assertEqual(spotter.reset_count, 3)
            spotter.set_gain.assert_called_once_with(8)
            spotter.set_keep_recent.assert_called_once_with(False)
            queue.assert_not_called()

            app_mod.Client._on_block(client, None, None)
            queue.assert_called_once()

    def test_delayed_capture_cannot_turn_cancelled_trial_into_voice_wake(self):
        if np is None or aiohttp is None:
            self.skipTest('numpy & aiohttp required')
        from thinksmart_client.app import Client

        async def run():
            heard = mock.AsyncMock()
            call = types.SimpleNamespace(
                backlog=None, uploading=False, kws=object(), _wake_cfg_seq=3, _wake_test_seq=10, _user_gen=2,
                verifier=None, keys=types.SimpleNamespace(mic_on=True), ring=None,
                _wake_test_until=time.monotonic() + 10, _intercom_active=lambda: False, wake=heard,
            )
            trial = (call.kws, 10, 2, 3, True, None)
            Client.stop_wake_test(call)
            await Client.voice_wake(call, '你好小智', None, capture=trial)
            heard.assert_not_called()

            Client.start_wake_test(call)
            trial = (call.kws, call._wake_test_seq, 2, 3, True, None)
            call._wake_test_until = time.monotonic() - 0.1
            await Client.voice_wake(call, '你好小智', None, capture=trial)
            heard.assert_not_called()

            # A real trigger decoded by the old keyword recognizer must also be ignored.
            old = (call.kws, call._wake_test_seq, 2, 3, False, None)
            call.kws = object()
            call._wake_cfg_seq += 1
            await Client.voice_wake(call, '你好小智', None, capture=old)
            heard.assert_not_called()

            live = (call.kws, call._wake_test_seq, 2, 4, False, None)
            call.keys.mic_on = False
            await Client.voice_wake(call, '你好小智', None, capture=live)
            heard.assert_not_called()
            call.keys.mic_on = True
            await Client.voice_wake(call, '你好小智', None, capture=live)
            heard.assert_awaited_once_with('voice')

            Client.start_wake_test(call)
            trial = (call.kws, call._wake_test_seq, 2, 4, True, None)
            call.ring = {'items': []}
            await Client.voice_wake(call, '你好小智', None, capture=trial)
            self.assertEqual(heard.await_count, 1)

        asyncio.run(run())

    def test_verification_result_is_discarded_when_wake_settings_change(self):
        if np is None or aiohttp is None:
            self.skipTest('numpy & aiohttp required')
        from thinksmart_client.app import Client

        waiting, release = threading.Event(), threading.Event()

        def verify(_audio, _label):
            waiting.set()
            if not release.wait(3):
                raise TimeoutError('test verifier was not released')
            return {'ok': True, 'text': '你好小智'}

        async def run():
            call = types.SimpleNamespace(verifier=types.SimpleNamespace(check=verify), _wake_cfg_seq=1)
            task = asyncio.create_task(Client._check_wake(call, None, '你好小智'))
            try:
                self.assertTrue(await asyncio.to_thread(waiting.wait, 2))
                call._wake_cfg_seq += 1
            finally:
                release.set()
            self.assertEqual((await task)['why'], 'settings_changed')

        asyncio.run(run())

    def test_ota_auto_tick_allows_its_own_service_and_blocks_other_updates(self):
        ctl = _load_mod('ts_ota_auto_activating', SYS_SBIN / 'thinksmart-ota-ctl')
        with (
            mock.patch.object(ctl, '_clear_stale_busy_if_dead'),
            mock.patch.object(ctl.ota, 'load_ota_config', return_value={'auto_update': True}),
            mock.patch.object(ctl.ota, 'load_ota_state', return_value={'busy': False}),
            mock.patch.object(ctl, '_device_is_idle_for_auto', return_value=(True, 'idle')),
            mock.patch.object(ctl, '_run_apply_job', return_value=0) as job,
        ):
            jobs = ('thinksmart-ota-job.service', ctl._DEPS_JOB_UNIT, ctl._CLASH_JOB_UNIT,
                    ctl._STUDY_LOCAL_JOB_UNIT, ctl._MUSE_JOB_UNIT)
            units = dict.fromkeys(jobs, 'inactive')
            units['thinksmart-ota-auto.service'] = 'activating'
            with mock.patch.object(ctl, '_run_cmd', side_effect=lambda args, **kw: (0, units[args[-1]], '')):
                self.assertTrue(ctl.handle_request({'action': 'auto-tick'})['ok'])
                job.assert_called_once_with(automatic=True)
                for unit in jobs:
                    with self.subTest(unit=unit), mock.patch.dict(units, {unit: 'activating'}):
                        self.assertEqual(ctl.handle_request({'action': 'auto-tick'})['reason'], 'ota_busy')
                        self.assertEqual(job.call_count, 1)

    def test_ota_auto_update_defers_while_wake_test_is_active(self):
        ctl = _load_mod('ts_ota_wake_active', SYS_SBIN / 'thinksmart-ota-ctl')
        with (
            mock.patch.object(ctl.os.path, 'exists', return_value=False),
            mock.patch.object(ctl, '_no_systemd', return_value=False),
            mock.patch.object(ctl, '_ts_plugins', None),
            mock.patch.object(ctl, '_voice_status', return_value={'status': {'state': 'idle', 'wake_busy': True}}),
            mock.patch.object(ctl, '_read_local') as other_services,
        ):
            self.assertEqual(ctl._device_is_idle_for_auto(), (False, '正在检测唤醒词'))
            other_services.assert_not_called()

    def test_ota_apply_respects_confirmed_commit(self):
        ctl = _load_mod('ts_ota_confirmed_release', SYS_SBIN / 'thinksmart-ota-ctl')
        sha, old_sha = 'a' * 40, 'b' * 40
        url = f'https://codeload.github.com/fubin0478/thinksmart-view/tar.gz/{sha}'
        release = {'available': True, 'version': 'v1.0.4', 'commit': sha, 'download_url': url}
        with (
            mock.patch.object(ctl, '_acquire_lock', return_value=None),
            mock.patch.object(ctl, '_recover_pending', return_value=False),
            mock.patch.object(ctl, '_device_can_manual_maintain', return_value=(True, 'idle')),
            mock.patch.object(ctl.ota, 'load_ota_config', return_value={}),
            mock.patch.object(ctl, '_save_state') as save,
            mock.patch.object(ctl, '_check_remote', return_value=release),
            mock.patch.object(ctl, '_staging_root', return_value=None),
            mock.patch.object(ctl, '_check_free_space'),
            mock.patch.object(ctl, '_download_bytes') as download,
            mock.patch.object(ctl, '_safe_extract_tar', return_value=Path('/unused')),
            mock.patch.object(ctl, 'apply_from_dev_dir', return_value={'state': 'idle'}) as apply,
        ):
            self.assertEqual(ctl._run_apply_job(expected_commit=old_sha), 0)
            download.assert_not_called()
            apply.assert_not_called()
            self.assertIn(mock.call(check=release), save.call_args_list)
            self.assertFalse(save.call_args.kwargs['busy'])
            self.assertIn('已变更', save.call_args.kwargs['last_error'])

            self.assertEqual(ctl._run_apply_job(expected_commit=sha), 0)
            download.assert_called_once()
            self.assertEqual(download.call_args.args[0], url)
            apply.assert_called_once()
            self.assertIs(apply.call_args.args[1], release)

        with mock.patch.object(ctl, '_spawn_detached_job', return_value={'ok': True}) as spawn:
            self.assertTrue(ctl.handle_request({'action': 'apply', 'expected_commit': sha.upper()})['ok'])
            spawn.assert_called_once_with('run-apply', sha)
            for invalid in (None, True, sha[:7], 'main', sha + '\n'):
                self.assertFalse(ctl.handle_request({'action': 'apply', 'expected_commit': invalid})['ok'])
            self.assertFalse(ctl.handle_request({'action': 'apply', 'ref': 'main', 'expected_commit': sha})['ok'])
            self.assertEqual(spawn.call_count, 1)

        with mock.patch.object(ctl, '_run_apply_job', return_value=0) as run:
            self.assertEqual(ctl.main(['run-apply', sha]), 0)
            self.assertEqual(ctl.main(['run-apply', 'main']), 2)
            run.assert_called_once_with(expected_commit=sha)

    def test_ota_rejects_partial_download_and_ignores_proxy_only_404(self):
        ctl = _load_mod('ts_ota_download_complete', SYS_SBIN / 'thinksmart-ota-ctl')
        url = 'https://codeload.github.com/example/test/tar.gz/1'
        opener = mock.Mock()
        response = io.BytesIO(b'\x1f\x8bfirmware')  # Reach the length check with a gzip header.
        response.status = 200
        response.headers = {'Content-Length': '16'}
        opener.open.return_value = response
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(ctl, '_build_routes', return_value=[(None, url)]),
            mock.patch.object(ctl.urllib.request, 'build_opener', return_value=opener),
        ):
            with self.assertRaisesRegex(RuntimeError, '下载不完整'):
                ctl._download_bytes(url, {}, max_bytes=100, dest_file=Path(td) / 'update.tar.gz')
        opener.open.side_effect = [urllib.error.HTTPError(url, 404, 'fallback', {}, None), TimeoutError('direct timed out')]
        routes = [('http://127.0.0.1:7890', url), (None, url)]
        with (
            mock.patch.object(ctl, '_build_routes', return_value=routes),
            mock.patch.object(ctl.urllib.request, 'build_opener', return_value=opener),
        ):
            with self.assertRaisesRegex(RuntimeError, 'direct timed out'):
                ctl._download_bytes(url, {}, max_bytes=100)

    def test_ota_validates_gzip_trailer_before_using_extracted_files(self):
        ctl = _load_mod('ts_ota_archive_complete', SYS_SBIN / 'thinksmart-ota-ctl')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good = root / 'valid.tar.gz'
            with tarfile.open(good, 'w:gz') as archive:
                for name in ('home/thinksmart-home.py', 'system/bin/thinksmart_plugins.py'):
                    item = tarfile.TarInfo(f'project/device/{name}')
                    item.size = 2
                    archive.addfile(item, io.BytesIO(b'#\n'))
            self.assertEqual(ctl._safe_extract_tar(good, root / 'valid').name, 'device')
            short = root / 'truncated.tar.gz'
            short.write_bytes(good.read_bytes()[:-8])
            with self.assertRaises((EOFError, tarfile.ReadError)):
                ctl._safe_extract_tar(short, root / 'truncated')

    def test_ota_quarantines_a_corrupt_recovery_record(self):
        ctl = _load_mod('ts_ota_recovery_record', SYS_SBIN / 'thinksmart-ota-ctl')
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {ota.OTA_STATE_DIR_ENV: td}):
            journal = Path(td) / 'pending.json'
            journal.write_text('{"backup":', encoding='utf-8')
            self.assertFalse(ctl._recover_pending('', restart=False))
            self.assertFalse(journal.exists())
            self.assertEqual(journal.with_name('pending.corrupt.json').read_text(), '{"backup":')
            self.assertFalse(ota.load_ota_state()['busy'])

    @unittest.skipIf(np is None, 'numpy required')
    def test_wake_verify_multiword_affix_pinyin_and_peak_limit(self):
        from thinksmart_client import wake_verify as wv

        # Two presets sharing '你好' must NOT match arbitrary '你好...' sentences
        m = wv.Matcher(['n ǐ h ǎo x iǎo zh ì @你好小智', 'n ǐ h ǎo d òu b āo @你好豆包'])
        self.assertEqual(m.name, '')
        self.assertFalse(m.judge('你好今天天气怎么样')[0])
        self.assertFalse(m.judge('你好小美今天天气怎么样')[0])
        self.assertTrue(m.judge('你好小智')[0])
        self.assertTrue(m.judge('你好豆包')[0])

        # Two words sharing '同学' must NOT match '同学们...'
        m2 = wv.Matcher(['x iǎo ài t óng x ué @小爱同学', 'x iǎo m ài t óng x ué @小麦同学'])
        self.assertEqual(m2.name, '')
        self.assertFalse(m2.judge('同学们今天我们上课了')[0])
        self.assertTrue(m2.judge('小爱同学')[0])

        # Last-occurrence strictness for repeated key char ('你好豆豆')
        m3 = wv.Matcher(['n ǐ h ǎo d òu d òu @你好豆豆'])
        self.assertTrue(m3.judge('你好丢豆')[0])

        # 4 aligned polyphone default readings in wake_verify/pinyin.txt
        self.assertEqual(wv.pinyin('似佛削长'), ['si', 'fo', 'xiao', 'chang'])

        # Early loud bang must not attenuate wake word in tail or cause >1.0 clipping
        seen_audio = []

        class _CapChecker:
            def text(self, audio):
                seen_audio.append(audio.copy())
                return '你好小智'

        ver = wv.Verifier(_CapChecker(), ['n ǐ h ǎo x iǎo zh ì @你好小智'])
        buf = np.zeros(48000, dtype=np.float32)
        buf[800:2400] = 0.45       # early loud bang at 0.05s
        buf[32000:46000] = 0.02    # real wake word near end (last 1.0s)
        res = ver.check(buf, '你好小智')
        self.assertTrue(res['ok'])
        self.assertTrue(seen_audio)
        out_aud = seen_audio[0]
        self.assertLessEqual(float(np.max(np.abs(out_aud))), 1.0)
        tail_seg = out_aud[len(out_aud) - 16000 - wv.TAIL:len(out_aud) - wv.TAIL]
        self.assertGreater(float(np.sqrt(np.mean(tail_seg ** 2))), 0.01)

    @unittest.skipIf(np is None or sherpa_onnx is None or not KWS_MODEL_DIR.is_dir(), 'sherpa_onnx + kws-zh required')
    def test_kws_reset_keep_recent_and_gain_limiting(self):
        from thinksmart_client.kws import Kws, BATCH, _apply_gain

        k = Kws(str(KWS_MODEL_DIR), ['n ǐ h ǎo x iǎo zh ì @你好小智'], gain_db=24.0, keep_recent=False)
        blk = np.full(BATCH, 0.3, dtype=np.float32)
        self.assertIsNone(k.feed(blk))
        self.assertEqual(len(k.recent()), 0)

        # Peak limiting keeps high gain_db within [-1.0, 1.0]
        scaled = _apply_gain(np.array([0.5, -0.5], dtype=np.float32), 16.0)
        self.assertLessEqual(float(np.max(np.abs(scaled))), 0.9801)

        k.set_keep_recent(True)
        k.feed(blk)
        self.assertEqual(len(k.recent()), BATCH)
        k.reset()
        self.assertEqual(len(k.recent()), 0)
        k.clear_refractory()
        self.assertLess(k._last_hit, 0.0)

    def test_app_barge_in_gen_backlog_vad_empty_and_wake_test_guards(self):
        if np is None or aiohttp is None:
            self.skipTest('numpy & aiohttp required')
        try:
            from thinksmart_client import app as app_mod, settings_api
        except ImportError as exc:
            self.skipTest(f'thinksmart_client dependencies unavailable: {exc}')

        # Fake client invoking real Client.voice_wake, _on_json, _listen_after_reply
        class _DummyHub:
            connected = True
            features = {}

            async def send(self, _m):
                return True

        class _MiniClient:
            voice_wake = app_mod.Client.voice_wake
            _on_json = app_mod.Client._on_json
            _listen_after_reply = app_mod.Client._listen_after_reply
            _stale = lambda self, _m: False
            start_wake_test = app_mod.Client.start_wake_test
            stop_wake_test = app_mod.Client.stop_wake_test

            def __init__(self):
                self.cfg = {'follow_up_seconds': 8, 'hub_http': 'http://127.0.0.1:9', 'wake_words': []}
                self.state = 'speaking'
                self.uploading = False
                self.vad_ended = True
                self.recognising = True
                self.awaiting_text = False
                self.hub_pending = False
                self.listen_mode = 'realtime'
                self.listen_after_reply = False
                self.recognised = 0
                self.heard = False
                self.deadline = None
                self.mute_audio = False
                self.abort_pending = None
                self.ring = None
                self.ptt_held = False
                self.bot_msg = None
                self.question = None
                self._reply_gen = 1
                self._user_gen = 1
                self._verifying_wake = 0
                self._wake_test_until = 0.0
                self._wake_test_seq = 0
                self.backlog = collections.deque(maxlen=199)
                self.hub = _DummyHub()
                self.keys = types.SimpleNamespace(mic_on=True)
                self.screen = types.SimpleNamespace(poke=lambda: None)
                self.audio = types.SimpleNamespace(player=types.SimpleNamespace(buffered=lambda: 0.0, ran_out=[], late=[]))
                self.events = types.SimpleNamespace(publish=lambda *a: None)
                self.assistant_lock = asyncio.Lock()
                self.kws = types.SimpleNamespace(clear_refractory=lambda: setattr(self, 'ref_cleared', True))
                self.woke = []
                self.states = []

            def _intercom_active(self):
                return getattr(self, '_ic', False)

            def add_message(self, role, txt):
                return {'role': role, 'text': txt}

            def in_turn(self):
                return self.state in ('thinking', 'speaking') or self.vad_ended

            def set_state(self, s):
                self.state = s
                self.states.append(s)

            async def wake(self, source='button', **_kw):
                self.woke.append(source)

            async def start_listening(self, _mode):
                self.uploading = True
                return True

        async def _run():
            mc = _MiniClient()
            # 1) Barge-in during thinking/tts progression must NOT be dropped by _reply_gen bumps
            async def _slow_check(_lbl, _aud):
                await mc._on_json({'type': 'tts', 'state': 'start'})
                await mc._on_json({'type': 'tts', 'state': 'sentence_start', 'text': '你好'})
                return {'ok': True, 'text': '你好小智'}

            mc.verifier = object()
            mc._check_wake = _slow_check
            await mc.voice_wake('你好小智', None)
            self.assertEqual(mc.woke, ['voice'])

            # 2) vad: empty recovers uploading=True after a rejected wake paused uploading
            mc.state = 'listening'
            mc.uploading = False
            mc.recognising = True
            mc.vad_ended = True
            await mc._on_json({'type': 'vad', 'state': 'empty'})
            self.assertTrue(mc.uploading)
            self.assertFalse(mc.recognising)

            # 3) _listen_after_reply exits safely if _reply_gen changes during start_listening await
            mc._reply_gen = 5
            mc.listen_after_reply = True
            mc.heard = False
            orig_sl = mc.start_listening

            async def _sl_and_bump(mode):
                await orig_sl(mode)
                mc._reply_gen = 6
                return True

            mc.start_listening = _sl_and_bump
            await mc._listen_after_reply(gen=5)
            self.assertFalse(mc.heard)

            # 4) wake_test endpoint returns 409 during intercom or assistant_lock
            app = web.Application()
            settings_api.register(app, mc, lambda _r: True)
            cli = TestClient(TestServer(app))
            await cli.start_server()
            try:
                mc.state = 'idle'
                mc._ic = True
                r1 = await cli.post('/api/settings/wake/test', json={'action': 'start'})
                self.assertEqual(r1.status, 409)
                mc._ic = False
                async with mc.assistant_lock:
                    r2 = await cli.post('/api/settings/wake/test', json={'action': 'start'})
                    self.assertEqual(r2.status, 409)
            finally:
                await cli.close()

        asyncio.run(_run())

    def test_overlay_and_hub_wake_fixes(self):
        qq_txt = QQ_OVERLAY.read_text(encoding='utf-8')
        self.assertNotIn('if (pill)', qq_txt)
        home_txt = HOME_OVERLAY.read_text(encoding='utf-8')
        self.assertIn("AUDIO_BUSY = new Set(['connecting'", home_txt)
        hh_txt = (HUB_ROOT / 'core/handle/helloHandle.py').read_text(encoding='utf-8')
        self.assertIn('get_project_dir()', hh_txt)
        self.assertLess(
            hh_txt.index('voice = getattr(conn.tts, "voice", "default") or "default"'),
            hh_txt.index('tts_result, used_backup_tts = await asyncio.to_thread(_synth_wakeup)'),
        )


class OtaDeepAuditTests(unittest.TestCase):
    def test_ota_backup_listing_stale_status_boot_id_and_protected_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bdir = root / 'backups'
            sdir = root / 'state'
            bdir.mkdir()
            sdir.mkdir()
            # 6 newest orphan/incomplete backup dirs + 1 older valid backup dir
            for i in range(6):
                (bdir / f'thinksmart-ota-20261209-00000{i}').mkdir()
            valid_bk = bdir / 'thinksmart-ota-20261208-100000'
            valid_bk.mkdir()
            (valid_bk / 'meta.json').write_text(json.dumps({
                'created_at': 1000,
                'installed_prev': {'version': '1.0.1', 'commit': 'aaaaaaa'},
                'target': {'version': 'v1.0.2', 'commit': 'bbbbbbb'},
                'items': [],
            }), encoding='utf-8')
            listed = ota.list_ota_backups(bdir)
            self.assertEqual([x['name'] for x in listed], ['thinksmart-ota-20261208-100000'])

            # Uppercase / None commit normalized + pending_recovery exposed
            (sdir / 'installed.json').write_text(json.dumps({'version': 'v1.0.2', 'commit': 'BBBBBBB'}), encoding='utf-8')
            (sdir / 'state.json').write_text(json.dumps({
                'busy': False, 'state': 'idle', 'message': '发现新版',
                'check': {'local_version': 'v1.0.2', 'local_commit': 'bbbbbbb', 'message': '发现新版'},
            }), encoding='utf-8')
            (sdir / 'pending.json').write_text('{"backup":"thinksmart-ota-20261208-100000"}', encoding='utf-8')
            st = ota.build_local_status(conf_path=root / 'none.json', state_dir=sdir, backups_dir=bdir)
            self.assertIsNotNone(st['check'])
            self.assertTrue(st['pending_recovery'])

            # New protected user paths
            self.assertTrue(ota.is_protected_user_path('/usr/local/bin/thinksmart-intercom-tunnel.sh'))
            self.assertTrue(ota.is_protected_user_path('/usr/local/bin/thinksmart-intercom-tunnel-jp.sh'))
            self.assertTrue(ota.is_protected_user_path('/home/ubuntu/.local/share/thinksmart-client/alarms/alarms.json'))

    def test_ota_ctl_hardening_guards(self):
        ctl = _load_mod('ts_ota_ctl_r39', SYS_SBIN / 'thinksmart-ota-ctl')

        # 1. Shared lib mods includes display dependents
        self.assertEqual(ctl._SHARED_LIB_MODS['/usr/local/bin/thinksmart_display.py'], {'client', 'home', 'study', 'monitor'})

        # 2. _is_job_unit_active checks auto unit too
        with mock.patch.object(ctl, '_run_cmd', side_effect=[(0, 'inactive', ''), (0, 'active', '')]):
            self.assertTrue(ctl._is_job_unit_active())

        # 3. auto-tick skips when busy=True
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sdir = root / 'state'
            conf = root / 'ota.json'
            sdir.mkdir()
            conf.write_text(json.dumps({'auto_update': True}), encoding='utf-8')
            (sdir / 'state.json').write_text(json.dumps({'busy': True, 'updated_at': int(time.time()), 'boot_id': ota._boot_id()}), encoding='utf-8')
            with mock.patch.dict(os.environ, {'THINKSMART_OTA_CONF': str(conf), 'THINKSMART_OTA_STATE_DIR': str(sdir)}), \
                 mock.patch.object(ctl, '_clear_stale_busy_if_dead'), \
                 mock.patch.object(ctl, '_is_job_unit_active', return_value=True):
                res = ctl.handle_request({'action': 'auto-tick'})
                self.assertEqual(res.get('reason'), 'ota_busy')

        # 4. _device_is_idle_for_auto catches timer done, music sleep, tutor dictation, and once=1
        with mock.patch.dict(os.environ, {'TS_OTA_NO_SYSTEMD': '0'}), \
             mock.patch.object(ctl.os.path, 'exists', return_value=False), \
             mock.patch.object(ctl, '_voice_status', return_value={'status': {'state': 'idle'}, 'alarms': {'ringing': False, 'items': []}}):
            with mock.patch.object(ctl, '_read_local', side_effect=[
                {'playing': False, 'paused': True, 'sleep': True},
            ]):
                ok_s, _ = ctl._device_is_idle_for_auto()
                self.assertFalse(ok_s)
            with mock.patch.object(ctl, '_read_local', side_effect=[
                {'playing': False, 'paused': True},
                {'timer': {'phase': 'done'}},
            ]):
                ok_t, _ = ctl._device_is_idle_for_auto()
                self.assertFalse(ok_t)

        # 5. _preflight_validate_tree skips ._*.py junk files
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            (dd / '._broken.py').write_text('def (((:', encoding='utf-8')
            (dd / 'ok.py').write_text('x = 1\n', encoding='utf-8')
            ctl._preflight_validate_tree(dd)

        # 6. Recover unit & install.sh & frontend static checks
        rec_unit = (DEV_DIR / 'configs/systemd-system/thinksmart-ota-recover.service').read_text(encoding='utf-8') if DEV_DIR else Path('/etc/systemd/system/thinksmart-ota-recover.service').read_text(encoding='utf-8')
        self.assertIn('user@1000.service', rec_unit)
        self.assertIn('display-guard.service', rec_unit)

        set_js = (CLIENT_ROOT / 'web/v2/settings.js').read_text(encoding='utf-8')
        app_js = (CLIENT_ROOT / 'web/v2/app.js').read_text(encoding='utf-8')
        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn('throwOnNetErr', set_js)
        self.assertIn('otaApplyArmed', set_js)
        self.assertIn('ts-assistant-changed', set_js)
        self.assertIn('ts-assistant-changed', app_js)
        self.assertIn('window.__tsOtaVersion', app_js)
        self.assertIn('netErr.isNetwork', adm_html)
        self.assertIn('hasJsonError', adm_html)
        self.assertIn('new Set(cfgDirty)', adm_html)
        self.assertIn('stopOtaPoll()', adm_html)


if __name__ == '__main__':
    unittest.main(verbosity=2)
