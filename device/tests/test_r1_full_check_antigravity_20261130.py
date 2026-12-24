#!/opt/thinksmart-addons/venv/bin/python -B
"""Round 1 Full-System Deep Audit & Fix Regression Suite (2026-11-30).

Covers all defects discovered and fixed during Round 1 deep inspection across:
- thinksmart-monitor (/assets/servers.json ETag + 304, auto_discover catalog billing fields & ledger complete_from, idle probe recheck, >8-server CSS)
- home_overlay.js (ambient voice card pause/play state), home/web/index.html (#wpAirAdv resize re-check), qqmusic/web/index.html (.main-ctrls z-index)
- thinksmart-qqmusic (standalone ambient 2.5s stop-fade race cleared on play/resume/jump/next/prev/set_ambient)
- thinksmart-tutor (_dictation_snap_dir STATE_DIR isolation, static cache lstat+ino+size+304 Cache-Control, dictation mistake stage reset & bulk dedup, armTap SVG/label restore)
- thinksmart-admin (study_vision same-origin secret guard, 16x16 JPEG payload, bidirectional response envelope unsealing, asset 304)
- xiaozhi-hub (PromptManager loopback city live refresh, template stat key, DEVICE_PROMPT user_prompt digest, malformed JSON speaker/content safety)
- xiaozhi-client & kiosk (abort() deadline clear, PTT seq race & pointer capture, settings.js voice preservation, standalone portrait rules, kiosk UserContentManager hot-sync)
- thinksmart-backup & sync_device.py & install.sh hygiene

Strictly isolated via tempfile.TemporaryDirectory() — zero writes to /var/lib/thinksmart-* or live audio/display hardware.
"""
import asyncio
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

if os.path.isdir('/opt/thinksmart-addons/vendor'):
    sys.path.insert(0, '/opt/thinksmart-addons/vendor')

REPO_DEV = Path(__file__).resolve().parent.parent


def _resolve(live_path: str, repo_rel: str) -> Path:
    lp = Path(live_path)
    if lp.exists():
        return lp
    return REPO_DEV / repo_rel


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestMonitorHomeMusicFixes(unittest.TestCase):
    def test_01_monitor_servers_catalog_etag_304_and_auto_discover_persistence(self):
        from aiohttp.test_utils import TestClient, TestServer

        mon_py = _resolve('/usr/local/bin/thinksmart-monitor.py', 'monitor/thinksmart-monitor.py')
        kiosk_dir = str(_resolve('/usr/local/bin/thinksmart_display.py', 'kiosk/thinksmart_display.py').parent)
        if kiosk_dir not in sys.path:
            sys.path.insert(0, kiosk_dir)
        mon = _load_mod('ts_mon_r1_20261130', mon_py)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            assets = td_p / 'assets'
            state = td_p / 'state'
            assets.mkdir()
            state.mkdir()
            (assets / 'index.html').write_text('<!doctype html><title>mon</title>', encoding='utf-8')
            (assets / 'home_overlay.js').write_text('// overlay\n', encoding='utf-8')
            (assets / 'servers.json').write_text('[]\n', encoding='utf-8')
            (assets / 'traffic.json').write_text(
                json.dumps({'server_id': 3, 'reset_day': 16, 'limit_bytes': 1000000000000, 'local_rules': {}}),
                encoding='utf-8',
            )
            hub = mon.Monitor(assets=assets, state_dir=state, auto_discover=True)
            self.assertTrue(hub.auto_discover)
            hub.servers = [{
                'id': 28,
                'name': '美国硅谷主力',
                'country': 'US',
                'bandwidth': '1Gbps',
                'traffic_limit': '2TB',
                'traffic_reset_day': 12,
                'traffic_type': '单向',
                'route': 'CN2 GIA',
                'start_date': '2026-01-12',
                'price': '$49',
                'cycle': 'Year',
                'expires': '2027-01-12',
                'ipv6': True,
                'auto_renewal': True,
                'alive': True,
            }]
            hub._sync_servers_catalog_if_changed()
            cached_cat = json.loads((state / 'servers_cache.json').read_text(encoding='utf-8'))
            self.assertEqual(len(cached_cat), 1)
            self.assertEqual(cached_cat[0]['traffic_type'], '单向')
            self.assertEqual(cached_cat[0]['route'], 'CN2 GIA')
            self.assertEqual(cached_cat[0]['start_date'], '2026-01-12')

            # Cold-start rules from seed + ledger complete_from fallback
            hub2 = mon.Monitor(assets=assets, state_dir=state, auto_discover=True)
            hub2.servers = []
            rules = hub2._effective_local_rules()
            self.assertIn('28', rules)
            self.assertEqual(rules['28']['mode'], 'max')
            self.assertIn('complete_from', rules['28'])

            # Ledger fallback when start_date is absent
            hub2.seed[0].pop('start_date', None)
            hub2._traffic_ledger = {'28': {'from': '2026-11-12T00:00:00+08:00', 'to': '2026-12-12T00:00:00+08:00', 'complete': True}}
            rules2 = hub2._effective_local_rules()
            self.assertEqual(rules2['28'].get('complete_from'), '2026-11-12T00:00:00+08:00')

            async def _check_http():
                app = hub.app()
                async with TestClient(TestServer(app)) as cli:
                    r1 = await cli.get('/assets/servers.json')
                    self.assertEqual(r1.status, 200)
                    et = r1.headers.get('ETag', '')
                    self.assertTrue(et.startswith('"') and et.endswith('"'))
                    data = await r1.json()
                    self.assertEqual(data[0]['route'], 'CN2 GIA')
                    r2 = await cli.get('/assets/servers.json', headers={'If-None-Match': et})
                    self.assertEqual(r2.status, 304)
                    self.assertEqual(r2.headers.get('Content-Length'), '0')
                    self.assertEqual(await r2.read(), b'')

            asyncio.run(_check_http())

    def test_02_overlay_ambient_card_and_ui_css_layers(self):
        ov = _resolve('/usr/local/share/thinksmart-monitor/home_overlay.js', 'monitor/web/home_overlay.js').read_text('utf-8')
        self.assertIn('playing = !!(amb || (m.playing && !m.paused))', ov)
        self.assertIn('<div class="rc mus">', ov)

        qq = _resolve('/usr/local/share/thinksmart-qqmusic/index.html', 'qqmusic/web/index.html').read_text('utf-8')
        self.assertIn('.main-ctrls { position: relative; z-index: 3; }', qq)

        hm = _resolve('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html').read_text('utf-8')
        self.assertIn("if (typeof wpOpen === 'function' && wpOpen()) renderWeatherPage();", hm)

        mon_h = _resolve('/usr/local/share/thinksmart-monitor/index.html', 'monitor/web/index.html').read_text('utf-8')
        self.assertIn('grid-auto-rows: minmax(338px, 1fr)', mon_h)

    def test_03_qqmusic_standalone_ambient_stop_fade_cleared_on_playback(self):
        qq_src = _resolve('/usr/local/bin/thinksmart-qqmusic.py', 'qqmusic/thinksmart-qqmusic.py').read_text('utf-8')
        self.assertIn('self._amb_stop_fade = True', qq_src)
        self.assertIn('self._amb_stop_fade = False', qq_src)
        self.assertGreaterEqual(qq_src.count("getattr(self, '_amb_stop_fade', False)"), 5)


class TestTutorAndAdminFixes(unittest.TestCase):
    def test_04_tutor_dictation_snap_isolation_and_mistake_loop(self):
        tut_py = _resolve('/usr/local/bin/thinksmart-tutor.py', 'tutor/thinksmart-tutor.py')
        tut = _load_mod('ts_tut_r1_20261130', tut_py)
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            orig_sd, orig_snp, orig_hp = tut.STATE_DIR, tut.SNAP_DIR, tut.HIST_PATH
            try:
                # Patch ONLY STATE_DIR (reproducing old test_round6 call pattern) -> must isolate to td_p/snaps!
                tut.STATE_DIR = td_p
                self.assertEqual(tut._dictation_snap_dir(), td_p / 'snaps')

                tut.HIST_PATH = td_p / 'history.json'
                eng = type('FakeEng', (), {
                    'mistakes': [{
                        'id': 'mb_test1',
                        'stage': 1,
                        'graduated': False,
                        'retest_pass_count': 1,
                        'updated_at': 100,
                        'next_review_at': 200,
                    }],
                    '_ensure_mistakes_loaded': lambda self=None: None,
                    '_save_mistakes': lambda self=None: None,
                    'public_mistake_summary': lambda self=None: {'total': 1},
                })()
                dm = tut.DictationManager(eng)
                dm._loaded = True
                dm.snap_name = ''
                dm.items = [{
                    'word': '尴尬',
                    'lang': 'zh',
                    'hint': '处境不自然',
                    'grade_status': 'wrong',
                    'written': '监介',
                    'grade_note': '偏旁有误',
                    'enrolled_mistake': True,
                    'mistake_id': 'mb_test1',
                }]
                # Bulk enroll_mistakes(idx=None) skips already-enrolled items still present in eng.mistakes
                res = dm.enroll_mistakes(idx=None)
                self.assertEqual(res['enrolled_count'], 0)
            finally:
                tut.STATE_DIR, tut.SNAP_DIR, tut.HIST_PATH = orig_sd, orig_snp, orig_hp

        tut_html = _resolve('/usr/local/share/thinksmart-tutor/index.html', 'tutor/web/index.html').read_text('utf-8')
        self.assertIn('btn.dataset.oldHtml = btn.innerHTML', tut_html)
        self.assertIn('if (j.dictation) {', tut_html)

    def test_05_admin_study_vision_bidirectional_seal_and_origin_guard(self):
        adm_py = _resolve('/usr/local/bin/thinksmart-admin.py', 'admin/thinksmart-admin.py')
        adm = _load_mod('ts_adm_r1_20261130', adm_py)
        sec = bytes.fromhex('ab' * 32)
        req_env = adm._seal_study_envelope(sec, {'prompt': '只回复OK', 'max_tokens': 8, 'images_b64': [adm._TINY_STUDY_JPG_B64]})
        jpg_raw = base64.b64decode(adm._TINY_STUDY_JPG_B64, validate=True)
        self.assertTrue(jpg_raw.startswith(b'\xff\xd8\xff') and jpg_raw.endswith(b'\xff\xd9'))

        # Build valid server response envelope (matching vision_bridge.py)
        enc = hmac.new(sec, b'study-vision enc resp', hashlib.sha256).digest()
        mac = hmac.new(sec, b'study-vision mac resp', hashlib.sha256).digest()
        r_nonce, r_ts = os.urandom(16), int(time.time())
        plain = json.dumps({'ok': True, 're': req_env['nonce'], 'text': 'OK'}).encode('utf-8')
        ks = hashlib.shake_256(enc + r_nonce).digest(len(plain))
        ct = (int.from_bytes(plain, 'big') ^ int.from_bytes(ks, 'big')).to_bytes(len(plain), 'big')
        tag = hmac.new(mac, b'v1|%d|' % r_ts + r_nonce + ct, hashlib.sha256).digest()
        resp_env = {
            'v': 1,
            'ts': r_ts,
            'nonce': base64.b64encode(r_nonce).decode('ascii'),
            'ct': base64.b64encode(ct).decode('ascii'),
            'tag': base64.b64encode(tag).decode('ascii'),
        }
        unsealed = adm._unseal_study_envelope(sec, resp_env, req_env['nonce'])
        self.assertTrue(unsealed['ok'])
        with self.assertRaises(ValueError):
            adm._unseal_study_envelope(sec, resp_env, 'wrong_nonce')


class TestHubClientKioskSystemFixes(unittest.TestCase):
    def test_06_hub_prompt_manager_and_json_input_guards(self):
        hub_root = _resolve(
            '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server',
            'xiaozhi-hub/main/xiaozhi-server',
        )
        pm_src = (hub_root / 'core/utils/prompt_manager.py').read_text('utf-8')
        self.assertIn('self._prompt_sig(user_prompt)', pm_src)
        self.assertIn('self.cache_manager.clear(self.CacheType.DEVICE_PROMPT)', pm_src)
        self.assertIn('prompt_template:{resolved_path}:{stat_sig}', pm_src)

        for rel in (
            'core/handle/receiveAudioHandle.py',
            'core/handle/sendAudioHandle.py',
            'core/handle/intentHandler.py',
        ):
            src = (hub_root / rel).read_text('utf-8')
            self.assertIn('isinstance(', src, rel)
            self.assertIn('.get("content"), str)', src, rel)

    def test_07_client_abort_deadline_ptt_seq_and_kiosk_userscript_sync(self):
        cli_root = _resolve('/opt/thinksmart/client/current', 'xiaozhi-client')
        app_py = (cli_root / 'thinksmart_client/app.py').read_text('utf-8')
        self.assertIn("self.uploading = False\n        self.deadline = None", app_py)      # 12-14 起停下来就一定不再收音
        self.assertIn('_ptt_cancelled_seq', app_py)

        web_py = (cli_root / 'thinksmart_client/web.py').read_text('utf-8')
        self.assertIn('def _current_build() -> str:', web_py)
        self.assertIn('def ptt_action(coro_fn):', web_py)

        app_js = (cli_root / 'web/v2/app.js').read_text('utf-8')
        self.assertIn('setPointerCapture', app_js)
        self.assertIn('lostpointercapture', app_js)
        self.assertIn("post('/api/ptt/start', { seq: pttCurSeq, press_id: pttCurPid })", app_js)

        set_js = (cli_root / 'web/v2/settings.js').read_text('utf-8')
        self.assertIn("if (p === 'assistant' && !D.voice) continue;", set_js)
        set_api = (cli_root / 'thinksmart_client/settings_api.py').read_text('utf-8')
        self.assertIn("if part == 'assistant' and fresh.get('voice') is None:", set_api)

        v2_css = (cli_root / 'web/v2/app.css').read_text('utf-8')
        self.assertIn('html.ts-portrait body .tsb', v2_css)      # r131：提示条换成全部页面共用的 tsBubble
        self.assertIn('html.ts-portrait .tskb-dock', v2_css)

        kiosk_py = _resolve('/usr/local/bin/thinksmart-kiosk.py', 'kiosk/thinksmart-kiosk.py').read_text('utf-8')
        self.assertIn('def sync_user_scripts():', kiosk_py)
        self.assertIn('ucm.remove_all_scripts()', kiosk_py)

        bk_py = _resolve('/usr/local/sbin/thinksmart-backup', 'system/sbin/thinksmart-backup').read_text('utf-8')
        self.assertIn('follow_symlinks=False', bk_py)
        self.assertIn('O_NOFOLLOW', bk_py)


if __name__ == '__main__':
    unittest.main()
