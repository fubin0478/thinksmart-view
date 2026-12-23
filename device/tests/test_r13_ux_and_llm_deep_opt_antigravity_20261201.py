#!/usr/bin/env python3
"""Round 13 Deep LLM, Voice Latency, Vision Normalization & Desktop UX Verification Suite.

Works identically in both local repo layout and deployed ThinkSmart View device layout,
with strict temp-directory state isolation so live /var/lib/thinksmart-* is never touched.
"""
from __future__ import annotations

import asyncio
import atexit
import base64
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

_TMP_ROOT = pathlib.Path(tempfile.mkdtemp(prefix='ts_r13_iso_'))
atexit.register(lambda: shutil.rmtree(_TMP_ROOT, ignore_errors=True))
for _sub in ('study', 'admin', 'tutor', 'run'):
    (_TMP_ROOT / _sub).mkdir(parents=True, exist_ok=True)

os.environ['STATE_DIRECTORY'] = str(_TMP_ROOT / 'study')
os.environ['ADMIN_STATE'] = str(_TMP_ROOT / 'admin')
os.environ['TUTOR_STATE_DIR'] = str(_TMP_ROOT / 'tutor')
os.environ['TUTOR_OPEN_SIGNAL'] = str(_TMP_ROOT / 'run' / 'tutor-open.json')
os.environ['TUTOR_HUB_CFG'] = str(_TMP_ROOT / 'tutor' / 'hub_cfg.yaml')
os.environ['TUTOR_STUDY_CONFIG'] = str(_TMP_ROOT / 'study' / 'config.json')
os.environ['TUTOR_STUDY_SECRET'] = str(_TMP_ROOT / 'study' / 'secret')
os.environ['XDG_RUNTIME_DIR'] = str(_TMP_ROOT / 'run')

THIS_DIR = pathlib.Path(__file__).resolve().parent
DEV_DIR = THIS_DIR.parent
REPO_ROOT = DEV_DIR.parent
IS_REPO = (DEV_DIR / 'xiaozhi-hub').is_dir()


def _p(repo_rel: str, dev_abs: str) -> pathlib.Path:
    if IS_REPO:
        return REPO_ROOT / repo_rel
    return pathlib.Path(dev_abs)


PATHS = {
    'hub_root': _p('device/xiaozhi-hub/main/xiaozhi-server', '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server'),
    'hub_prompt': _p('device/xiaozhi-hub/main/xiaozhi-server/hub-base-prompt.txt', '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/hub-base-prompt.txt'),
    'hub_py': pathlib.Path('/home/ubuntu/xiaozhi-hub-server/.venv/bin/python'),
    'addons_py': pathlib.Path('/opt/thinksmart/addons/venv/bin/python'),
    'client_root': _p('device/xiaozhi-client', '/opt/thinksmart/client/current'),
    'bridge_py': _p('device/xiaozhi-client/thinksmart_client/bridge.py', '/opt/thinksmart/client/current/thinksmart_client/bridge.py'),
    'wake_verify_py': _p('device/xiaozhi-client/thinksmart_client/wake_verify.py', '/opt/thinksmart/client/current/thinksmart_client/wake_verify.py'),
    'client_web_py': _p('device/xiaozhi-client/thinksmart_client/web.py', '/opt/thinksmart/client/current/thinksmart_client/web.py'),
    'app_css': _p('device/xiaozhi-client/web/v2/app.css', '/opt/thinksmart/client/current/web/v2/app.css'),
    'app_js': _p('device/xiaozhi-client/web/v2/app.js', '/opt/thinksmart/client/current/web/v2/app.js'),
    'overlay_js': _p('device/monitor/web/home_overlay.js', '/usr/local/share/thinksmart-monitor/home_overlay.js'),
    'monitor_html': _p('device/monitor/web/index.html', '/usr/local/share/thinksmart-monitor/index.html'),
    'qqmusic_py': _p('device/qqmusic/thinksmart-qqmusic.py', '/usr/local/bin/thinksmart-qqmusic.py'),
    'qqmusic_html': _p('device/qqmusic/web/index.html', '/usr/local/share/thinksmart-qqmusic/index.html'),
    'home_py': _p('device/home/thinksmart-home.py', '/usr/local/bin/thinksmart-home.py'),
    'study_py': _p('device/study/thinksmart-study.py', '/usr/local/bin/thinksmart-study.py'),
    'parent_html': _p('device/study/web/parent.html', '/usr/local/share/thinksmart-study/parent.html'),
    'tutor_py': _p('device/tutor/thinksmart-tutor.py', '/usr/local/bin/thinksmart-tutor.py'),
    'tutor_html': _p('device/tutor/web/index.html', '/usr/local/share/thinksmart-tutor/index.html'),
    'mobile_html': _p('device/tutor/web/mobile.html', '/usr/local/share/thinksmart-tutor/mobile.html'),
    'intercom_py': _p('device/intercom/thinksmart-intercom.py', '/usr/local/bin/thinksmart-intercom.py'),
    'admin_py': _p('device/admin/thinksmart-admin.py', '/usr/local/bin/thinksmart-admin.py'),
    'admin_html': _p('device/admin/web/index.html', '/usr/local/share/thinksmart-admin/index.html'),
    'mac_server_py': REPO_ROOT / 'mac-companion/voice-server/server.py',
    'mac_speedups_py': REPO_ROOT / 'mac-companion/voice-server/tts_speedups.py',
    'mac_vision_py': REPO_ROOT / 'mac-companion/study-vision/vision_bridge.py',
}


def _ensure_aiohttp_stub_if_missing():
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        ah = types.ModuleType('aiohttp')
        ah.ClientSession = object
        ah.ClientTimeout = lambda **kw: kw
        ah.TCPConnector = lambda **kw: kw
        ah_web = types.ModuleType('aiohttp.web')
        ah_web.Request = object
        ah_web.Response = object
        ah_web.StreamResponse = object
        ah_web.Application = object
        ah_web.HTTPException = Exception
        ah_web.HTTPBadRequest = Exception
        ah_web.HTTPForbidden = Exception
        ah_web.HTTPNotFound = Exception
        ah_web.AppKey = lambda name, t=None: name
        ah_web.middleware = lambda f: f
        ah_web.json_response = lambda *a, **kw: (a, kw)
        ah.web = ah_web
        sys.modules['aiohttp'] = ah
        sys.modules['aiohttp.web'] = ah_web


def _load_mod(name: str, path: pathlib.Path):
    _ensure_aiohttp_stub_if_missing()
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestR13DeepOptSuite(unittest.TestCase):

    def test_01_hub_kv_cache_deterministic_mcp_tool_compaction_and_prosody(self):
        prompt_txt = PATHS['hub_prompt'].read_text(encoding='utf-8')
        self.assertNotIn('{{current_time}}', prompt_txt)
        for req_tok in ('self.music.*', 'self.alarm.*', 'self.home.timer', 'self.study.focus', 'self_screen_navigate'):
            self.assertIn(req_tok, prompt_txt)

        ws_txt = (PATHS['hub_root'] / 'plugins_func/functions/web_search.py').read_text(encoding='utf-8')
        self.assertNotIn('默认城市如“北京”', ws_txt)
        self.assertIn('不要自行添加城市', ws_txt)

        news_txt = (PATHS['hub_root'] / 'plugins_func/functions/get_news_from_newsnow.py').read_text(encoding='utf-8')
        self.assertIn('"required": []', news_txt)

        gt_txt = (PATHS['hub_root'] / 'plugins_func/functions/get_time.py').read_text(encoding='utf-8')
        self.assertIn('want_terms = "节气" in (query or "")', gt_txt)
        self.assertIn('lunar_base_{current_date}_{int(want_terms)}', gt_txt)

        pe_txt = (PATHS['hub_root'] / 'core/providers/tools/server_plugins/plugin_executor.py').read_text(encoding='utf-8')
        self.assertIn('list(dict.fromkeys(necessary_functions + config_functions))', pe_txt)

        oa_txt = (PATHS['hub_root'] / 'core/providers/llm/openai/openai.py').read_text(encoding='utf-8')
        self.assertIn('httpx.Timeout(300, connect=5.0)', oa_txt)
        self.assertIn('"claude-", "glm-", "doubao-", "kimi-"', oa_txt)
        self.assertIn('prompt_cache_hit_tokens', oa_txt)

        conn_txt = (PATHS['hub_root'] / 'core/connection.py').read_text(encoding='utf-8')
        self.assertIn('_compact_turn_tool_messages', conn_txt)
        self.assertIn('inject_current_time=True', conn_txt)
        self.assertNotIn('if functions is not None and depth == 0:', conn_txt)

        if PATHS['hub_py'].is_file():
            probe = f"""
import sys
sys.path.insert(0, {str(PATHS['hub_root'])!r})
from core.utils.dialogue import Dialogue, Message
from core.connection import ConnectionHandler
from core.providers.tools.device_mcp.mcp_executor import DeviceMCPExecutor
from core.providers.tts.base import TTSProviderBase

# 1. KV-cache-preserving user turn time injection without mutating Message.content
d = Dialogue()
d.put(Message(role='system', content='Static system prompt without minute placeholder'))
u1 = Message(role='user', content='今天星期几')
u1._turn_hm = '14:05'
d.put(u1)
d.put(Message(role='assistant', content='今天星期二。'))
u2 = Message(role='user', content='那明天呢')
u2._turn_hm = '14:06'
d.put(u2)
m_inj = d.get_llm_dialogue_with_memory(memory_str='家有姐姐', inject_current_time=True)
assert u1.content == '今天星期几' and u2.content == '那明天呢'
assert m_inj[1]['content'] == '[14:05] 今天星期几'
assert m_inj[3]['content'] == '[14:06] 那明天呢'
m_raw = d.get_llm_dialogue()
assert m_raw[1]['content'] == '今天星期几'

# 2. End-of-turn tool compaction preserves #k news titles while stripping body snippets & persona tails
d_tool = Dialogue()
big_news = '候选新闻池：\\n' + '\\n'.join(
    f'#{{i}} [财联社] 第{{i}}条重要新闻标题\\n   正文片段：' + ('详情内容' * 80)
    for i in range(1, 12)
) + '\\n\\n(请像一份为爸爸定制的晨报那样播报)'
tm = Message(role='tool', content=big_news, tool_call_id='tc_news')
d_tool.put(tm)
ConnectionHandler._compact_turn_tool_messages(d_tool)
assert tm._compacted is True
assert '正文片段：' not in tm.content
assert '为爸爸定制' not in tm.content
assert '#1 [财联社]' in tm.content and '#11 [财联社]' in tm.content
assert len(tm.content) < 900

# 3. Deterministic MCP fast reply
assert DeviceMCPExecutor._fast_deterministic_reply(
    'self_screen_navigate', {{'page': 'home'}}, {{'success': True, 'page': 'home', 'label': '设备主页（主界面）'}}, ''
) == '好的，已回到主页。'
assert DeviceMCPExecutor._fast_deterministic_reply(
    'self_audio_speaker_set_volume', {{'volume': 45}}, {{'success': True, 'volume': 45}}, ''
) == '好的，音量已调到百分之45。'
assert DeviceMCPExecutor._fast_deterministic_reply('self_server_status', {{}}, {{'ok': True}}, '') == ''

# 4. TTSProviderBase._get_segment_text preserves comma ONLY when preserve_end_punct=True
class _BaseDummy(TTSProviderBase):
    def __init__(self, preserve=False):
        self.tts_text_buff = ['今天晴天，适合出门。']
        self.processed_chars = 0
        self.is_first_sentence = True
        self.tts_stop_request = False
        self.preserve_end_punct = preserve
        self.first_sentence_punctuations = ('，', '。', '！', '？', ',', '!', '?')
        self.punctuations = ('。', '！', '？', '；', '.', '!', '?', ';')
    async def text_to_speak(self, text, output_file):
        return None

b_plain = _BaseDummy(False)
assert b_plain._get_segment_text() == '今天晴天'
b_stream = _BaseDummy(True)
assert b_stream._get_segment_text() == '今天晴天，'
print('HUB_R13_PROBE_OK')
"""
            r = subprocess.run([str(PATHS['hub_py']), '-B', '-c', probe], capture_output=True, text=True, timeout=25)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn('HUB_R13_PROBE_OK', r.stdout)

    def test_02_mac_companion_and_wake_verify_latency_optimizations(self):
        try:
            import numpy as np
            has_np = True
        except ImportError:
            has_np = False
        if has_np:
            wv = _load_mod('ts_r13_wake_verify', PATHS['wake_verify_py'])
            # 2.3s silent backlog + 0.7s speech burst -> trimmed below 2.0s total (incl. 0.5s tail)
            quiet = np.zeros(int(2.3 * 16000), dtype=np.float32)
            burst = (0.08 * np.sin(np.linspace(0, 400, int(0.7 * 16000)))).astype(np.float32)
            clip = np.concatenate([quiet, burst])
            seen_lens = []

            class _FakeChecker:
                def text(self, audio):
                    seen_lens.append(len(audio))
                    return '小麦小麦'

            ver = wv.Verifier(_FakeChecker(), ['小麦小麦'])
            res = ver.check(clip, 'r13')
            self.assertTrue(res['ok'])
            self.assertEqual(len(seen_lens), 1)
            self.assertLess(seen_lens[0], int(2.1 * 16000))
        else:
            self.assertFalse(PATHS['addons_py'].is_file())
            self.assertIn('trim_start = min(max(0, first_act - 4000)', PATHS['wake_verify_py'].read_text(encoding='utf-8'))

        if IS_REPO:
            sp_txt = PATHS['mac_speedups_py'].read_text(encoding='utf-8')
            self.assertIn('eff_chunk_size = min(2, streaming_chunk_size) if decoded_tokens == 0 else streaming_chunk_size', sp_txt)
            srv_txt = PATHS['mac_server_py'].read_text(encoding='utf-8')
            self.assertIn('def _decode_pcm16_16k_fast(', srv_txt)
            self.assertIn('model in ("SenseVoiceSmall", "Qwen3-ASR-1.7B")', srv_txt)
            self.assertIn('prompt == "@none"', srv_txt)
            vb_txt = PATHS['mac_vision_py'].read_text(encoding='utf-8')
            self.assertIn('def _is_voice_busy_or_recent(interactive: bool = False) -> bool:', vb_txt)
            self.assertIn('if not interactive:', vb_txt)

    def test_03_tutor_vision_downsizing_latex_unicode_and_tts_contracts(self):
        tutor = _load_mod('ts_r13_tutor', PATHS['tutor_py'])
        # 1. LaTeX -> clean Unicode across OCR stem, multiline board, quiz, and draw ops
        q_clean = tutor.sanitize_ocr_question(r'已知 $\triangle ABC$ 中，$AB = \frac{3}{4}$，求面积？ 答：12')
        self.assertIn('△', q_clean)
        self.assertIn('3/4', q_clean)
        self.assertNotIn('答：12', q_clean)

        board_clean = tutor._coerce_multiline_str('第一步：$\\sqrt{16} \\times 3 = 12$\n第二步：$S = 6\\text{cm}^2$')
        self.assertEqual(board_clean.count('\n'), 1)
        self.assertIn('√16 × 3 = 12', board_clean)
        self.assertIn('cm²', board_clean)

        qz = tutor.sanitize_quiz({
            'q': r'算一算 $\frac{1}{2} \times 8$ 等于多少？',
            'num_ans': '4',
            'unit': 'cm^2',
            'opts': [r'$\frac{1}{2}$', '4', '8'],
            'ans': 1,
        })
        self.assertIsNotNone(qz)
        self.assertIn('1/2 × 8', qz['q'])
        self.assertEqual(qz['unit'], 'cm²')

        ops = tutor.sanitize_draw_ops([{'op': 'note', 'x': 120, 'y': 80, 'label': r'$S = \frac{1}{2}ah$'}])
        self.assertEqual(ops[0]['label'], 'S = 1/2ah')

        # 2. Oversized / portrait image downsizing (< 1.5 MB, both axes <= 1568)
        if getattr(tutor, '_HAS_PIL', False):
            from PIL import Image
            im_tall = Image.effect_noise((1800, 3200), 95.0).convert('RGB')
            raw_buf = io.BytesIO()
            im_tall.save(raw_buf, format='JPEG', quality=96)
            raw_big = raw_buf.getvalue()
            self.assertGreater(len(raw_big), 1500000)
            compact = tutor._ensure_compact_vision_jpeg_sync(raw_big, max_side=1568, max_bytes=1500000, quality=84)
            self.assertTrue(compact.startswith(b'\xff\xd8\xff'))
            self.assertLessEqual(len(compact), 1500000)
            with Image.open(io.BytesIO(compact)) as im_out:
                self.assertLessEqual(max(im_out.width, im_out.height), 1568)

        # 3. Critical privacy & Step 0 ordering invariants preserved
        tut_src = PATHS['tutor_py'].read_text(encoding='utf-8')
        self.assertLess(
            tut_src.index('await self._ensure_mac_for_images(stream_targets)'),
            tut_src.index("tts_q.put_nowait(sess['steps'][0]['say'])"),
        )
        self.assertIn("'interactive': True", tut_src)
        self.assertIn('12 * 1024 * 1024', tut_src)
        self.assertIn("X-TTS-Fallback", tut_src)

        tut_html = PATHS['tutor_html'].read_text(encoding='utf-8')
        self.assertIn('&prefetch=1', tut_html)
        self.assertIn('audioEl.duration <= 0.25', tut_html)
        self.assertIn('dictAudioEl.duration <= 0.25', tut_html)

    def test_04_study_companion_and_parent_html_ux(self):
        study = _load_mod('ts_r13_study', PATHS['study_py'])
        # Static prefix >= 320 chars before {frames} preserved for llama-server KV cache
        self.assertGreaterEqual(study.PROMPT.index('{frames}'), 320)
        self.assertIn('侧向透视', study.PROMPT)

        c = study.Companion()
        try:
            # 1. Transient vision_busy skip preserves posture/eye streak
            c.streak['posture'] = 1
            c.record({'at': time.time(), 'interval': 60, 'manual': False, 'skip': 'vision_busy'})
            self.assertEqual(c.streak['posture'], 1)
            c.record({'at': time.time(), 'interval': 60, 'manual': False, 'skip': 'lens_cover'})
            self.assertEqual(c.streak['posture'], 0)

            # 2. client_idle returns False when thinksmart-tutor-speaking runtime deadline is active
            sp_file = pathlib.Path(os.environ['XDG_RUNTIME_DIR']) / 'thinksmart-tutor-speaking'
            sp_file.write_text(f'{time.time() + 10.0:.2f}\n', encoding='utf-8')
            self.assertFalse(asyncio.run(c.client_idle()))
            sp_file.unlink(missing_ok=True)
        finally:
            c.reset_streak()

        p_html = PATHS['parent_html'].read_text(encoding='utf-8')
        self.assertIn("vision_busy: '讲题/伴写正在使用看图算力，本轮顺延'", p_html)
        self.assertIn("focus_break: '番茄休息中，暂停检查'", p_html)
        self.assertIn('if (j && j.ok === false)', p_html)
        p_css = p_html.split('</style>')[0]
        fws = set(re.findall(r'font-weight\s*:\s*([^;}\s]+)', p_css))
        self.assertTrue(fws.issubset({'400', '700'}), f'Invalid font-weights in parent.html: {fws}')
        self.assertEqual(re.findall(r'\d+\.\d+px\b', p_css), [])

    def test_05_desktop_weather_qqmusic_unduck_rich_cards_and_webkit_css(self):
        # 1. QQMusic non-live pause/duck branch resets fade_prev = 0.0 and unduck_left = 12
        qq_src = PATHS['qqmusic_py'].read_text(encoding='utf-8')
        self.assertIn('fade_prev = 0.0\n                    unduck_left = 12\n                    live_drain_next = None', qq_src)

        # 2. Home weather allows non-saved Chinese cities (三亚) while rejecting foreign cities (纽约)
        home_src = PATHS['home_py'].read_text(encoding='utf-8')
        self.assertIn('_CN_VOICE_CITIES', home_src)
        self.assertIn("'三亚'", home_src)
        self.assertRegex(home_src, r'elif raw_city in _CN_VOICE_CITIES:\n +pass\n')

        # 3. Client web.py rich_context & bridge.py parallel study summary
        web_src = PATHS['client_web_py'].read_text(encoding='utf-8')
        self.assertIn('if not city and not (isinstance(wj, dict) and wj.get(\'ok\')):', web_src)
        self.assertIn('/api/music/status?omit_heavy=1', web_src)
        self.assertIn('/api/tutor/badge', web_src)
        br_src = PATHS['bridge_py'].read_text(encoding='utf-8')
        self.assertIn('ThreadPoolExecutor(max_workers=3)', br_src)

        # 4. home_overlay.js Rich Cards, hub->mcp wait, deferred hidden bot decoration
        ov_js = PATHS['overlay_js'].read_text(encoding='utf-8')
        self.assertIn("return { kind: 'study', tool };", ov_js)
        self.assertIn("return { kind: 'dictation', tool };", ov_js)
        self.assertIn("t.source === 'hub'", ov_js)
        self.assertIn('deferredBotDecs', ov_js)

        # 5. WebKitGTK CSS 400/700 & integer px compliance on monitor & qqmusic
        for key in ('monitor_html', 'qqmusic_html'):
            css = PATHS[key].read_text(encoding='utf-8').split('</style>')[0]
            fws = set(re.findall(r'font-weight\s*:\s*([^;}\s]+)', css))
            self.assertTrue(fws.issubset({'400', '700'}), f'{key} disallowed font-weights: {fws}')
            self.assertEqual(re.findall(r'\d+\.\d+px\b', css), [], f'{key} fractional px')

        # 6. Intercom /home redirect, zero backdrop-filter, shared local_session, Admin single YAML load
        ic_src = PATHS['intercom_py'].read_text(encoding='utf-8')
        self.assertNotIn('backdrop-filter', ic_src)
        self.assertIn('app.router.add_get("/home", handle_home_redirect)', ic_src)
        self.assertIn('srv.local_session = app[STUDY_SESSION_KEY]', ic_src)
        adm_src = PATHS['admin_py'].read_text(encoding='utf-8')
        self.assertIn('self._last_settings_merged = merged', adm_src)


if __name__ == '__main__':
    unittest.main(verbosity=2)
