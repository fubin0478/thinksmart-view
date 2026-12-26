#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-22 Claude（r100）：后台网页整理。

设置收成一列 18 页、一条保存条，去掉了重复的和一般人用不上的设置。这里守住三件事：
1. 页面上已经没有的设置，保存别的设置时，大屏上存着的值一个字都不能变；
2. 页面自己前后对得上：每一页都有内容、每个按钮都找得到、以前的链接还能打开；
3. 几处顺手修的老问题：自己在配置文件里填的声音和模型不会被换掉，存铃声不再顺带改音量和亮度，
   自己写的技能插件不会丢，相框预览可以选样式。

全部用临时目录和假服务。路径可用 ADMIN_PY / ADMIN_HTML 换成暂存副本。
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEV = HERE.parent
if (DEV / 'admin' / 'thinksmart-admin.py').is_file():      # 在仓库里跑：默认测仓库里的文件
    os.environ.setdefault('ADMIN_PY', str(DEV / 'admin' / 'thinksmart-admin.py'))
    os.environ.setdefault('ADMIN_HTML', str(DEV / 'admin' / 'web' / 'index.html'))
    sys.path.insert(0, str(DEV / 'system' / 'bin'))
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

import test_admin_20261120 as base  # noqa: E402
from aiohttp import web  # noqa: E402

A = base.A
ADMIN_HTML = Path(base.ADMIN_HTML)
SENSE = 'models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17'      # 不在下拉框里的离线模型

FACTORY = {
    'server': {'http_port': 16688},
    'selected_module': {'LLM': 'DeepSeekLLM', 'TTS': 'EdgeTTS', 'ASR': 'SherpaXASR', 'Intent': 'function_call', 'VAD': 'SileroVAD'},
    'LLM': {'DeepSeekLLM': {'type': 'openai', 'url': 'https://api.deepseek.com', 'model_name': 'deepseek-chat', 'api_key': '你的key'},
            'OpenAILLM': {'type': 'openai', 'base_url': 'https://api.openai.com/v1', 'model_name': 'gpt-5-mini', 'api_key': '你的key'}},
    'TTS': {'EdgeTTS': {'type': 'edge', 'voice': 'zh-CN-XiaoxiaoNeural', 'output_dir': 'tmp/'}},
    'ASR': {'SherpaXASR': {'type': 'sherpa_onnx_local', 'model_dir': SENSE, 'num_threads': 2, 'output_dir': 'tmp/'}},
    'Intent': {'function_call': {'type': 'function_call', 'functions': ['get_weather', 'play_music', 'web_search']}},
}
MINE = {      # 每一项都不是默认值
    'selected_module': {'TTS': 'EdgeTTS', 'LLM': 'OpenAILLM', 'ASR': 'SherpaXASR'},
    'LLM': {'OpenAILLM': {'type': 'openai', 'base_url': 'https://llm.example.com/v1', 'model_name': 'demo-model', 'api_key': 'sk-demo-llm-0001', 'temperature': 0.33, 'max_tokens': 777}},
    'prompt': '演示用的人设',
    'chat_history': {'enabled': True, 'max_messages': 44, 'summary': True, 'summary_min': 9, 'summary_chars': 1234, 'summary_llm': 'DeepSeekLLM', 'max_tokens': 7777, 'display_limit': 66},
    'call_names': {'enabled': True, 'reply': '来啦', 'models': {'DeepSeekLLM': ['小演']}},
    'tts_audio_prebuffer_count': 23, 'tts_audio_send_delay': 17, 'tts_timeout': 27,
    'TTS': {
        'EdgeTTS': {'type': 'edge', 'voice': 'en-US-JennyNeural', 'rate': 7, 'pitch': -3, 'volume': '+35', 'output_dir': 'tmp/'},
        'HuoshanDoubleStreamTTSV2': {'type': 'huoshan_double_stream', 'ws_url': 'wss://openspeech.bytedance.com/api/v3/tts/bidirection', 'appid': '12345678', 'access_token': 'demo-hs-token',
                                     'speaker': 'zh_female_demo', 'resource_id': 'volc.service_type.10029', 'audio_params': {'speech_rate': 11, 'loudness_rate': -7}},
        'CosyVoiceSiliconflow': {'type': 'siliconflow', 'model': 'FunAudioLLM/CosyVoice2-0.5B', 'voice': 'FunAudioLLM/CosyVoice2-0.5B:demo', 'access_token': 'demo-sf-token'}},
    'ASR': {
        'SherpaXASR': {'type': 'sherpa_onnx_local', 'model_dir': SENSE, 'model_type': 'sense_voice', 'num_threads': 3, 'segment_pause_ms': 450, 'hotwords_score': 2.7, 'output_dir': 'tmp/'},
        'MacASR': {'type': 'openai', 'base_url': 'http://192.168.1.10:9000/v1/audio/transcriptions', 'model_name': 'demo-asr', 'language': 'zh', 'prompt': '演示', 'timeout': 19, 'connect_timeout': 4,
                   'retries': 2, 'use_proxy': True, 'api_key': 'sk-demo-asr', 'output_dir': 'tmp/'}},
    'close_connection_no_voice_time': 95, 'end_prompt': {'enable': True, 'reply': '回见', 'prompt': '用一句话告别'}, 'exit_commands': ['退下', '回见'],
    'enable_greeting': False, 'enable_wakeup_words_response_cache': False, 'enable_stop_tts_notify': True, 'enable_websocket_ping': True, 'delete_audio': False,
    'system_error_response': '演示：出错了', 'asr_hotwords': ['演示词'], 'asr_corrections': {'小智': ['小志']},
    'VAD': {'SileroVAD': {'type': 'silero', 'min_silence_duration_ms': 650, 'threshold': 0.42, 'threshold_low': 0.21}},
    'tool_call_timeout': 41,
    'plugins': {'get_weather': {'api_host': 'demo.re.qweatherapi.com', 'api_key': 'qw_demo_key_1', 'location': '杭州', 'default_location': '杭州'},
                'web_search': {'base_url': 'https://search.example.com', 'model': 'demo-search', 'max_uses': 4, 'api_key': 'sk-demo-ws'},
                'get_news_from_newsnow': {'news_sources': '澎湃新闻;百度热搜', 'pool_size': 33, 'batch_size': 5, 'seen_days': 6, 'detail_chars': 1666}},
    'Intent': {'function_call': {'type': 'function_call', 'functions': ['get_weather', 'web_search', 'play_music', 'removed_long_ago', 'my_own_plugin']}},
}
STUDY = {'enabled': True, 'engine': 'hybrid', 'vision_url': 'http://192.168.1.10:8090', 'tts_url': 'http://192.168.1.10:11996/tts', 'voice': 'demo_child', 'auto_off_hours': 5, 'interval': 140,
         'cooldown': 444, 'min_gap': 88, 'burst_frames': 2, 'burst_gap': 3.5, 'hybrid_vlm_every': 7, 'local_emotion': False, 'cloud_llm_entry': 'DeepSeekLLM'}
CLIENT = {'wake_words': ['n ǐ h ǎo x iǎo zh ì @你好小智'], 'kws_threshold': 0.31, 'kws_score': 2.3, 'kws_paths': 11, 'kws_gain_db': 14, 'follow_up_seconds': 13, 'wake_verify': 'hub', 'wake_sound': 'chime',
          'alarm_volume': 66, 'alarm_tone': 'morning', 'volume': 33, 'brightness': 44, 'screen_off': {'enabled': False, 'minutes': 10}, 'bluetooth': False, 'airplay': False, 'airplay_pref_v': 2}


def flat(o, p=''):
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            out.update(flat(v, f'{p}.{k}' if p else str(k)))
        return out or {p: {}}
    return {p: o}


def changes(a, b, skip=('wakeup_words',)):
    fa, fb = flat(a), flat(b)
    return {k: (fa.get(k), fb.get(k)) for k in sorted(set(fa) | set(fb)) if fa.get(k) != fb.get(k) and k not in skip}


class KeepWhatThePageNoLongerShowsTests(base.Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        t = self.tmp
        (t / 'xz-hub/config.yaml').write_text(self.as_yaml(FACTORY), encoding='utf-8')
        self.write_hub(MINE)
        fn = t / 'xz-hub/plugins_func/functions'
        fn.mkdir(parents=True)
        (fn / 'my_own_plugin.py').write_text('# demo\n')
        A.CLIENT_CFG.parent.mkdir(parents=True, exist_ok=True)
        A.CLIENT_CFG.write_text(json.dumps(CLIENT, ensure_ascii=False), encoding='utf-8')
        (A.STUDY_STATE / 'config.json').write_text(json.dumps(STUDY), encoding='utf-8')
        (A.TUTOR_STATE / 'prefs.json').write_text(json.dumps({'cam_rotate': 90, 'llm_timeouts': {'text': {'first_content_s': 48}, 'image': {'first_content_s': 133}}}), encoding='utf-8')
        self.posts = []

        async def any_(req):
            if req.method == 'GET':
                return web.json_response({'error': 'demo'}, status=404)
            self.posts.append((req.path, json.loads(await req.text() or '{}')))
            return web.json_response({'ok': True})
        app = web.Application()
        app.router.add_route('*', '/{tail:.*}', any_)
        up = await self.fake(app)
        A.HUB_API = A.STUDY_API = A.QQ_API = A.CLIENT_API = A.MONITOR_API = up

    @staticmethod
    def as_yaml(d):
        """和大屏上一样写成普通 YAML；电脑上没有 yaml 模块时写 JSON（也是合法的 YAML）"""
        return A._yaml.safe_dump(d, allow_unicode=True, sort_keys=False) if A._yaml else json.dumps(d, ensure_ascii=False)

    def write_hub(self, d):
        p = A.HUB_DIR / 'data' / '.config.yaml'
        p.write_text(self.as_yaml(d), encoding='utf-8')
        A._YAML_FILE_CACHE.clear()

    async def save(self, path, body, status=200):
        r = await self.client.post('/admin/api/settings/' + path, json=body, headers=self.hdr())
        self.assertEqual(r.status, status, await r.text())
        return await r.json()

    @staticmethod
    def hub():
        A._YAML_FILE_CACHE.clear()
        return A.load_hub_configs()[0]

    @staticmethod
    def voice_body(tts='EdgeTTS', **tts_more):
        """网页「小智」几页一起存时发来的内容（buildVoicePayload）"""
        return {
            'tts': {'selected': tts, 'index_stream': {'api_url': '', 'voice': 'xiaohe'},
                    'edge': {'voice': 'en-US-JennyNeural', 'volume': 35, 'rate': 7, 'pitch': -3},
                    'openai_tts': {'api_url': '', 'model': 'tts-1', 'voice': 'alloy', 'format': 'mp3', 'speed': 1, 'api_key': '', 'clear_api_key': False}, **tts_more},
            'asr': {'selected': 'SherpaXASR',
                    'mac': {'base_url': 'http://192.168.1.10:9000/v1/audio/transcriptions', 'model_name': 'demo-asr', 'language': 'zh', 'prompt': '演示', 'api_key': '', 'clear_api_key': False},
                    'sherpa': {'model_dir': SENSE}, 'doubao': {'auth_mode': 'appid', 'appid': '', 'resource_id': '', 'access_token': '', 'api_key': ''},
                    'hotwords': '演示词', 'corrections': '小智 = 小志'},
            'vad': {'silence_ms': 650},
            'session': {'exit_commands': '退下，回见', 'enable_greeting': False, 'system_error_response': '演示：出错了'},
            'wakeup': {'wake_words': CLIENT['wake_words'], 'kws_threshold': 0.31, 'follow_up_seconds': 13, 'wake_sound': 'chime', 'wake_verify': 'hub', 'wake_local_verify': True},
        }

    async def test_model_page(self):
        before, tut = self.hub(), json.loads((A.TUTOR_STATE / 'prefs.json').read_text())
        await self.save('llm', {
            'mode': 'api', 'vendor': 'openai', 'keep_default': False, 'base_url': 'https://llm.example.com/v1', 'model': 'demo-model', 'temperature': '0.33', 'max_tokens': '777', 'api_key': '',
            'clear_api_key': False, 'vendor_drafts': {}, 'chat_history': {'enabled': True, 'summary': True}, 'call_names': {'enabled': True, 'reply': '来啦', 'models': 'DeepSeekLLM = 小演'},
            'prompt': '演示用的人设', 'tutor': {'fast_model': 'demo-model', 'cam_rotate': 90, 'cam_zoom': 1, 'cam_bright': False},
        })
        self.assertEqual(changes(before, self.hub()), {})
        self.assertEqual(json.loads((A.TUTOR_STATE / 'prefs.json').read_text())['llm_timeouts'], tut['llm_timeouts'])      # 没选过「最多等多久」就不碰

    async def test_tutor_follows_xiaozhi_until_a_model_is_typed(self):
        """没单独填讲题模型的，讲题跟着小智换；在后台存一次「大模型」不能把它固定住"""
        prefs = A.TUTOR_STATE / 'prefs.json'
        prefs.write_text(json.dumps({k: v for k, v in json.loads(prefs.read_text()).items() if k != 'tutor_models'}))

        async def shown():
            return (await (await self.client.get('/admin/api/settings')).json())['llm']['tutor']

        async def save(model, **tut):
            await self.save('llm', {'mode': 'api', 'vendor': 'openai', 'keep_default': False, 'base_url': 'https://llm.example.com/v1', 'model': model, 'api_key': '', 'clear_api_key': False,
                                    'vendor_drafts': {}, 'tutor': {'fast_model': '', 'deep_model': '', 'backup_model': '', **tut}})
            return json.loads(prefs.read_text()).get('tutor_models')
        t = await shown()
        self.assertEqual(t['own_models'], {'fast': '', 'deep': '', 'backup': ''})
        self.assertEqual((t['fast_model'], t['follow_models']['deep']), ('demo-model', 'demo-model'))
        self.assertIsNone(await save('demo-model-2'))
        t = await shown()
        self.assertEqual((t['fast_model'], t['deep_model']), ('demo-model-2', 'demo-model-2'))
        self.assertIsNone(await save('demo-model-3', fast_model=t['fast_model'], deep_model=t['deep_model'], backup_model=t['backup_model']))      # 还开着旧页面的也一样
        self.assertEqual(await save('demo-model-3', deep_model='demo-hard'), {'deep': 'demo-hard'})
        t = await shown()
        self.assertEqual((t['fast_model'], t['deep_model'], t['own_models']['deep']), ('demo-model-3', 'demo-hard', 'demo-hard'))
        self.assertIsNone(await save('demo-model-3'))                       # 清空就又跟着小智

    async def test_voice_pages(self):
        before = self.hub()
        await self.save('voice', self.voice_body())
        self.assertEqual(changes(before, self.hub()), {})
        self.assertEqual(json.loads(A.CLIENT_CFG.read_text()), CLIENT)      # 识别增益、热词权重这些都在

    async def test_the_check_before_waking(self):
        """r106：「叫醒前再确认一遍」管的是大屏自己的确认。没动过就不写；改了才写，并且马上告诉语音程序"""
        async def shown():
            return (await (await self.client.get('/admin/api/settings')).json())['voice']['wakeup']

        async def save(on):
            self.posts.clear()
            body = self.voice_body()
            body['wakeup']['wake_local_verify'] = on
            await self.save('voice', body)
            return json.loads(A.CLIENT_CFG.read_text()).get('wake_local_verify', 'none'), [b['values'] for p, b in self.posts if p == '/api/settings']
        w = await shown()
        self.assertEqual((w['wake_local_verify'], w['wake_local_words']), (True, ['你好小智', '你好缪斯']))
        self.assertEqual(await save(True), ('none', []))
        saved, told = await save(False)
        self.assertIs(saved, False)
        self.assertIs(told[0]['wake_local_verify'], False)
        self.assertFalse((await shown())['wake_local_verify'])
        self.assertIs((await save(True))[0], True)
        for old, on in (('muse', True), ('off', False), (0, False), ('true', True)):
            A.CLIENT_CFG.write_text(json.dumps({**CLIENT, 'wake_local_verify': old}, ensure_ascii=False), encoding='utf-8')
            self.assertIs((await shown())['wake_local_verify'], on, old)
            self.assertEqual(await save(on), (old, []))

    async def test_voice_kinds_without_a_card_keep_working(self):
        """火山、硅基没有卡片了：正在用它们的大屏存别的设置，声音方案和密钥都不动；没在用的不能凭空切过去。"""
        for kind in ('HuoshanDoubleStreamTTSV2', 'CosyVoiceSiliconflow'):
            self.write_hub({**MINE, 'selected_module': {**MINE['selected_module'], 'TTS': kind}})
            before = self.hub()
            await self.save('voice', self.voice_body(kind))
            self.assertEqual(changes(before, self.hub()), {}, kind)
        self.write_hub(MINE)
        j = await self.save('voice', self.voice_body('HuoshanDoubleStreamTTSV2'), 400)
        self.assertIn('密钥', j['error'])
        self.assertEqual(self.hub()['selected_module']['TTS'], 'EdgeTTS')

    async def test_offline_recogniser_is_shown_as_it_is(self):
        """没装离线模型的大屏：页面照实说没装，别的设置存了也不换模型；不让切过去（切了小智就听不见）"""
        zipf = A.SHERPA_LOCAL_MODELS[0]['dir']
        self.write_hub({**MINE, 'selected_module': {**MINE['selected_module'], 'ASR': 'MacASR'},
                        'ASR': {**MINE['ASR'], 'SherpaXASR': {'type': 'sherpa_onnx_local', 'model_dir': zipf, 'model_type': 'transducer', 'num_threads': 2, 'output_dir': 'tmp/'}}})
        (A.HUB_DIR / 'models/SenseVoiceSmall').mkdir(parents=True, exist_ok=True)       # 小智自带的空壳文件夹
        asr = (await (await self.client.get('/admin/api/settings')).json())['voice']['asr']
        self.assertFalse(asr['sherpa_ready'])
        self.assertEqual(asr['sherpa']['model_dir'], zipf)
        self.assertEqual([m['installed'] for m in asr['sherpa']['models']], [False, False])

        before, body = self.hub(), self.voice_body()
        body['asr'].update(selected='MacASR', sherpa={'model_dir': asr['sherpa']['model_dir']})
        await self.save('voice', body)
        self.assertEqual(changes(before, self.hub()), {})
        body['asr']['selected'] = 'SherpaXASR'
        self.assertIn('没有离线识别模型', (await self.save('voice', body, 400))['error'])
        self.assertEqual(changes(before, self.hub()), {})

        (A.HUB_DIR / zipf).mkdir(parents=True)
        for n in ('encoder-epoch-99-avg-1.int8.onnx', 'decoder-epoch-99-avg-1.onnx', 'joiner-epoch-99-avg-1.int8.onnx', 'tokens.txt'):
            (A.HUB_DIR / zipf / n).write_bytes(b'x')
        await self.save('voice', body)
        self.assertEqual(changes(before, self.hub()), {'selected_module.ASR': ('MacASR', 'SherpaXASR')})

    async def test_edge_voice_typed_into_the_config_file(self):
        for v, ok in (('en-US-JennyNeural', True), ('zh-CN-XiaoxiaoNeural', True), ('zh-CN-liaoning-XiaobeiNeural', True), ('x"; rm', False), ('Jenny', False), ('en-US-JennyNeural\n', False), ('', False)):
            self.assertEqual(A.edge_voice_ok(v), ok, v)

    async def test_weather_tabs_only_preserve_custom_plugins_and_other_apis(self):
        before = self.hub()
        await self.save('apis', {'qweather': {'extra_cities': ['北京', '深圳']}})
        self.assertEqual(changes(before, self.hub()), {})

    async def test_weather_search_and_skills(self):
        before = self.hub()
        body = {
            'plugins_enabled': ['get_weather', 'web_search', 'play_music'],
            'qweather': {'api_host': 'demo.re.qweatherapi.com', 'api_key': '', 'clear_api_key': False, 'city': '杭州', 'extra_cities': []},
            'web_search': {'enabled': True, 'base_url': 'https://search.example.com', 'model': 'demo-search', 'api_key': '', 'metaso_key': '', 'amap_key': ''},
            'news': {'news_sources': '澎湃新闻;百度热搜', 'url': '', 'batch_size': 5, 'focus_keywords': ''},
        }
        await self.save('apis', body)
        d = changes(before, self.hub())
        funcs = d.pop('Intent.function_call.functions')[1]
        self.assertEqual(d, {})                                            # 每天搜几次、新闻看几天这些还是原来的
        self.assertEqual(funcs, ['get_weather', 'web_search', 'play_music', 'my_own_plugin'])      # 自己写的插件还在，早就删掉的旧名字清掉

    async def test_study_page_only_sends_its_own_fields(self):
        j = await self.save('study', {'engine': 'hybrid', 'local_emotion': False, 'cloud_llm_entry': 'DeepSeekLLM', 'vision_url': STUDY['vision_url'], 'secret': '', 'clear_secret': False,
                                      'tts_url': STUDY['tts_url'], 'voice': 'demo_child', 'auto_off_hours': 6, 'interval': 140})
        self.assertIn('已保存', j['note'])
        self.assertEqual(json.loads((A.STUDY_STATE / 'config.json').read_text()), {**STUDY, 'auto_off_hours': 6})
        sent = [b for p, b in self.posts if p == '/api/study/config']
        self.assertEqual(len(sent), 1)
        self.assertFalse({'cooldown', 'min_gap', 'burst_frames', 'burst_gap', 'hybrid_vlm_every'} & set(sent[0]))

    async def test_screen_page_leaves_volume_and_brightness_alone(self):
        await self.save('device', {'alarm_tone': 'marimba', 'screen_off': {'enabled': False, 'minutes': 10}, 'bluetooth': False, 'airplay': False, 'force_airplay': False})
        self.assertEqual([p for p, _ in self.posts], ['/api/alarm-tone', '/api/screen-off'])
        self.assertEqual(json.loads(A.CLIENT_CFG.read_text()), {**CLIENT, 'alarm_tone': 'marimba'})

    async def test_independent_idle_forms_preserve_each_other_and_legacy_values(self):
        sv = dict(enabled=False, minutes=2, style='muse', night_skip=True)
        A.CLIENT_CFG.write_text(json.dumps({**CLIENT, 'screensaver': sv}))
        night = dict(scheduled=True, start='23:16', end='06:40', wake_at_end=False)
        result = await self.save('device', {'screen_off': night})
        self.assertEqual(self.posts, [('/api/screen-off', night)])
        self.assertEqual(result['device']['screen_off'], {**CLIENT['screen_off'], **night})
        self.assertEqual(json.loads(A.CLIENT_CFG.read_text())['screensaver'], sv)
        day = dict(brightness=0, brightness_mode='custom', start='06:40', end='23:16', scheduled=True)
        result = await self.save('device', {'screensaver': day})
        self.assertEqual(self.posts[-1], ('/api/screensaver', day))
        self.assertEqual(result['device']['screensaver']['brightness'], 0)
        self.assertFalse(result['device']['screensaver']['enabled'])
        await self.save('device', {'screen_off': {'minutes': 3}})
        data = json.loads(A.CLIENT_CFG.read_text())
        self.assertEqual(data['screensaver'], {**sv, **day})
        self.assertEqual(data['screen_off'], dict(**night, enabled=False, minutes=3))
        self.assertEqual(data['alarm_tone'], CLIENT['alarm_tone'])
        self.assertEqual(data['bluetooth'], CLIENT['bluetooth'])
        sent = self.posts.copy()
        for bad in ({'screensaver': {'brightness': -1}}, {'screen_off': {'start': '24:00'}},
                    {'screen_off': {'end': '23:16'}}, {'screen_off': {'minutes': True}},
                    {'screen_off': {'minutes': 10}, 'screensaver': {'scheduled': 'false'}}):
            await self.save('device', bad, status=400)
        self.assertEqual(self.posts, sent)
        self.assertEqual(json.loads(A.CLIENT_CFG.read_text()), data)

    async def test_offline_screen_patch_preserves_unreadable_file(self):
        for broken in (b'{"partial":', b'[]'):
            A.CLIENT_CFG.write_bytes(broken)
            with self.assertRaises(A.ApiError):
                A.write_client_cfg_patch({'screen_off': {'minutes': 3}})
            self.assertEqual(A.CLIENT_CFG.read_bytes(), broken)

    async def test_concurrent_screen_edit_keeps_the_other_end_of_the_window(self):
        async def late_ack(req):
            # The device has saved the end time since the browser loaded. No
            # rule in the reply, so the offline merge runs under the file lock.
            if req.method != 'POST':
                return web.json_response({}, status=404)
            cfg = json.loads(A.CLIENT_CFG.read_text())
            cfg['screen_off'].update(scheduled=True, end='07:05')
            A.CLIENT_CFG.write_text(json.dumps(cfg))
            return web.json_response({'ok': True})

        app = web.Application()
        app.router.add_route('*', '/{tail:.*}', late_ack)
        A.CLIENT_API = await self.fake(app)
        await self.save('device', {'screen_off': {'start': '23:30'}})
        rule = json.loads(A.CLIENT_CFG.read_text())['screen_off']
        self.assertEqual(rule, {**CLIENT['screen_off'], 'start':'23:30', 'end':'07:05', 'scheduled':True})

    async def test_music_cache_size_is_left_to_the_music_service(self):
        await self.save('extra', {'action': 'qq_quality', 'quality_level': 'hq', 'play_mode': 'shuffle', 'radio_audio_mode': 'voice', 'wake': False, 'wake_time': '07:10'})
        sent = dict(self.posts)
        self.assertEqual(sent['/api/music/quality'], {'quality_level': 'hq'})

    async def test_first_save_still_fills_in_the_defaults(self):
        """从没设过的项照旧补上默认值，新装的大屏和以前一样能用。"""
        self.write_hub({'selected_module': {'LLM': 'OpenAILLM'}, 'LLM': MINE['LLM']})
        await self.save('voice', self.voice_body())
        h = self.hub()
        self.assertEqual({k: h['ASR']['MacASR'][k] for k in ('timeout', 'connect_timeout', 'retries')}, {'timeout': 8, 'connect_timeout': 1.5, 'retries': 1})
        self.assertEqual(h['ASR']['SherpaXASR']['num_threads'], 2)

    async def test_screensaver_preview_style(self):
        for style, status in (('flip', 200), ('classic', 200), ('photo', 200), ('black', 200),
                              ('muse', 200), ('market', 200), ('nope', 400)):
            self.posts.clear()
            r = await self.client.post('/admin/api/photos/control', json={'action': 'preview_screensaver', 'style': style}, headers=self.hdr())
            self.assertEqual(r.status, status, f'{style} {await r.text()}')
            sent = [b for p, b in self.posts if p == '/api/screensaver/preview']
            self.assertEqual(sent, [{'style': style}] if status == 200 else [])
            self.assertNotIn('/api/screensaver/wake', [path for path, _ in self.posts])

    async def test_photo_shortcut_rejects_malformed_saver_settings(self):
        for edit in ({'enabled': 'false'}, {'minutes': True}, {'minutes': 30}):
            self.posts.clear()
            r = await self.client.post('/admin/api/photos/control',
                json={'action':'set_screensaver', 'style':'flip', **edit}, headers=self.hdr())
            self.assertEqual(r.status, 400)
            self.assertFalse(self.posts)

    async def test_one_restart_button_restarts_both(self):
        calls, st = [], {'state': 'idle', 'hub': 200}

        async def events(_):
            return web.Response(text='data: ' + json.dumps({'status': {'state': st['state']}}) + '\n\n', content_type='text/event-stream')

        async def client(_):
            calls.append('client')
            return web.json_response({'ok': True})

        async def hub(req):
            calls.append((await req.json())['action'])
            return web.json_response({'ok': st['hub'] == 200}, status=st['hub'])
        app = web.Application()
        app.router.add_get('/events', events)
        app.router.add_post('/api/restart', client)
        app.router.add_post('/kiosk/internal/diag', hub)
        A.CLIENT_API = A.HUB_API = await self.fake(app)
        j = await self.save('device', {'action': 'restart_xiaozhi'})
        self.assertEqual(calls, ['restart_hub', 'client'])
        self.assertIn('大约 15 秒', j['note'])
        calls.clear()
        st['hub'] = 500                                      # 主程序没回应：语音照样重启，话说清楚
        j = await self.save('device', {'action': 'restart_xiaozhi'})
        self.assertEqual(calls, ['restart_hub', 'client'])
        self.assertIn('没有回应', j['note'])
        calls.clear()
        st['state'] = 'speaking'                             # 正在说话：都不动
        j = await self.save('device', {'action': 'restart_xiaozhi'}, 409)
        self.assertEqual(calls, [])
        self.assertIn('等结束了再重启', j['error'])
        A.CLIENT_API = 'http://127.0.0.1:9'                  # 语音程序根本不在：不能说成「正在说话」
        j = await self.save('device', {'action': 'restart_xiaozhi'}, 502)
        self.assertNotIn('正在说话', j['error'])


class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = ADMIN_HTML.read_text(encoding='utf-8')
        cls.js = '\n'.join(re.findall(r'<script[^>]*>([\s\S]*?)</script>', cls.html))
        cls.markup = re.sub(r'<script[^>]*>[\s\S]*?</script>|<style[^>]*>[\s\S]*?</style>', '', cls.html)

    @unittest.skipUnless(shutil.which('node'), '需要 Node 执行网页表单')
    def test_idle_note_matches_actual_overlap_on_both_pages(self):
        path = DEV / 'xiaozhi-client/web/v2/app.js'
        if not path.is_file():
            path = Path('/opt/thinksmart/client/current/web/v2/app.js')
        def note(text):
            return text.split('function idleTimingNote(', 1)[1].split('\n}', 1)[0]
        self.assertEqual(note(self.js), note(path.read_text()))
        source = 'function idleTimingNote(' + note(self.js) + '\n}\n'
        probe = source + '''
        const sv = { enabled:true, scheduled:true, start:'06:30', end:'23:30', minutes:3 };
        const off = { enabled:true, scheduled:true, start:'23:30', end:'06:30', minutes:3 };
        for (const s of [sv, {...sv,end:'23:31'}, {...sv,minutes:2,scheduled:false},
                         {...sv,start:'23:50',end:'05:00'}, {...sv,enabled:false}])
          console.log(idleTimingNote(s,off));
        '''
        result = subprocess.run(['node','-'],input=probe,check=True,text=True,capture_output=True,timeout=8)
        disjoint, tie, earlier, midnight, disabled = result.stdout.splitlines()
        self.assertIn('不重叠', disjoint)
        self.assertIn('跳过屏保', tie)
        self.assertIn('满 2 分钟显示屏保，满 3 分钟息屏', earlier)
        self.assertIn('跳过屏保', midnight)
        self.assertIn('23:30', disabled)

    @unittest.skipUnless(shutil.which('node'), '需要 Node 执行网页表单')
    def test_screen_save_sends_no_stale_audio_settings(self):
        source = self.js[self.js.index('let initialDeviceControls ='):self.js.index('function syncMonitorForm()')]
        js = """
        const box = {devBtEn:{checked:true},devAlarmTone:{value:'coffee'},devAirplayEn:{checked:true}};
        const $ = key => box[key];
        const idleEdits = p => p === 'devScreenOff' ? {start:'23:30'} : {};
        const cfgState = {device:{bluetooth:false,alarm_tone:'morning',airplay:false}};
        """ + source + """
        initialDeviceControls = readDeviceControls();
        const idle = buildDevicePayload();
        box.devAlarmTone.value = 'morning';
        box.devBtEn.checked = false;
        console.log(JSON.stringify([idle,buildDevicePayload()]));
        """
        result = subprocess.run(['node','-'], input=js, capture_output=True, text=True, timeout=8, check=True)
        expected = {'screen_off': {'start': '23:30'}}
        self.assertEqual(json.loads(result.stdout), [expected, {**expected, 'bluetooth': False, 'alarm_tone': 'morning'}])

    def test_one_list_of_pages(self):
        block = self.js[self.js.index('const CFG_PAGES = ['):]
        ids = re.findall(r"\{ id: '([\w-]+)'", block[:block.index('];')])
        self.assertEqual(ids, re.findall(r'<div class="cfg-page" id="cfgPage-([\w-]+)"', self.markup))
        self.assertEqual(len(ids), len(set(ids)))
        old = self.js[self.js.index('const CFG_OLD_TABS = {'):]
        for page in re.findall(r"\w+: '([\w-]+)'", old[:old.index('};')]):      # 以前的链接
            self.assertIn(page, ids)

    def test_every_saved_group_is_known(self):
        block = self.js[self.js.index('const CFG_SAVE = ['):]
        groups = set(re.findall(r"\{ g: '(\w+)'", block[:block.index('];')]))
        used = set(re.findall(r'data-save="(\w+)"', self.markup))
        self.assertTrue(used)
        self.assertLessEqual(used, groups)

    def test_ids_are_unique_and_every_lookup_exists(self):
        ids = re.findall(r'\sid="([\w-]+)"', self.markup)
        self.assertEqual(sorted({i for i in ids if ids.count(i) > 1}), [])
        known = set(re.findall(r'\bid="([\w-]+)"', self.html))
        used = set(re.findall(r"(?<![\w$])\$\('([\w-]+)'\)(?!\s*\?\.|\s*&&)", self.js))
        self.assertGreater(len(used), 300)
        maybe = {i for i in used if f"if ($('{i}'))" in self.js or f"$('{i}')?" in self.js or f"$('{i}') &&" in self.js}
        self.assertEqual(sorted(used - known - maybe), [])

    def test_no_two_buttons_with_the_same_words_in_one_row(self):
        rows = re.findall(r'<div class="act-bar"[^>]*>([\s\S]*?)</div>', self.markup)
        self.assertGreater(len(rows), 30)
        for row in rows:
            words = [w for w in (re.sub(r'<[^>]+>|\s+', '', b) for b in re.findall(r'<button[^>]*>([\s\S]*?)</button>', row)) if w]
            self.assertEqual(len(words), len(set(words)), words)

    def test_removed_settings_are_really_gone(self):
        for name in ('max_messages', 'send_delay_ms', 'prebuffer_count', 'websocket_ping', 'stop_tts_notify', 'hotwords_score', 'num_threads', 'kws_gain_db', 'max_uses', 'pool_size', 'seen_days',
                     'detail_chars', 'cooldown', 'burst_frames', 'hybrid_vlm_every', 'max_cache_mb', 'clear_tts_cache', 'tool_call_timeout'):
            self.assertIsNone(re.search(rf'\b{name}\s*:', self.js[self.js.index('function buildLlmSavePayload('):self.js.index('const CFG_SAVE = [')]), name)

    def test_values_outside_a_dropdown_are_kept(self):
        self.assertIn("function setSel(id, v, name) {", self.js)
        for i in ('ttsEdgeVoice', 'ttsOaFormat', 'asrSherpaModel', 'asrDbRes'):
            self.assertIn(f"setSel('{i}',", self.js)


class PointersTest(unittest.TestCase):
    """别处的提示说「到后台某某页打开某某开关」，照着要找得到"""
    def setUp(self):
        self.html = ADMIN_HTML.read_text(encoding='utf-8')
        self.perms = {i: t for t, i in re.findall(r'<label class="sw-row"><span>([^<]+)(?:<small>[^<]*</small>)?</span><input class="sw" type="checkbox" id="musePerm_(\w+)"', self.html)}

    def test_muse_refusals_use_the_names_on_the_page(self):
        f = next(x for x in (DEV / 'system' / 'bin' / 'thinksmart_muse_policy.py', Path('/usr/local/bin/thinksmart_muse_policy.py')) if x.is_file())
        spec = importlib.util.spec_from_file_location('r100_muse_policy', f); pol = importlib.util.module_from_spec(spec); spec.loader.exec_module(pol)
        self.assertEqual({k: pol.permission_label(k) for k in pol.PERMISSION_IDS}, self.perms)

    @unittest.skipUnless((DEV / 'admin' / 'thinksmart-admin.py').is_file(), '只在仓库里查')
    def test_every_pointer_leads_to_a_page_and_a_switch(self):
        tabs = set(re.findall(r'data-msub="\w+"[^>]*>([^<]+)<', self.html)) | {'接入设置'}
        gone = ('权限与勿扰', '连接与配对', '消息与记录', '总览与场景', '天气与搜索', '「学习视觉」', '「维护与更新', '「环境体检」', '浏览工作区', '管理工作区文件', '麦克风全权限', '本机学习视觉引擎', '网关后台')
        seen = 0
        for f in sorted(DEV.rglob('*')):
            if f.suffix not in ('.py', '.js', '.html') and f.parent.name not in ('sbin', 'bin') or not f.is_file() or {'tests', 'vendor', 'node_modules'} & set(f.relative_to(DEV).parts): continue
            try: lines = f.read_text(encoding='utf-8').splitlines()
            except UnicodeDecodeError: continue
            for n, line in enumerate(lines, 1):
                if line.lstrip().startswith(('#', '//', '/*', '*', '<!--')): continue
                where = f'{f.relative_to(DEV)}:{n}'
                for t in re.findall(r'「Muse 云电脑 → ([^」]+)」', line): self.assertIn(t, tabs, where); seen += 1
                for q in re.findall(r'「Muse 云电脑 → 权限」里?(?:还没)?允许((?:「[^」]+」和?)+)', line):
                    for t in re.findall(r'「([^」]+)」', q): self.assertTrue(t in self.perms.values() or t == '{lbl}', f'{where} {t}')
                for w in gone: self.assertNotIn(w, line.split('  # ')[0], where)
        self.assertGreater(seen, 20)


if __name__ == '__main__':
    unittest.main(verbosity=1)
