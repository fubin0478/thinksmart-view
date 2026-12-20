"""Offline GPT Live contract tests. Never open a real audio device or cloud session."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import yaml

DEVICE = Path(__file__).resolve().parents[1]
MODULE = DEVICE / 'xiaozhi-hub/main/xiaozhi-server/core/agent/gpt_live.py'
spec = importlib.util.spec_from_file_location('gpt_live_under_test', MODULE)
live = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, opuslib_next=MagicMock()):
    spec.loader.exec_module(live)

with patch.dict(os.environ, ADMIN_PY=str(DEVICE / 'admin/thinksmart-admin.py'),
                ADMIN_HTML=str(DEVICE / 'admin/web/index.html')), patch.object(
                    sys, 'path', [str(DEVICE / 'system/bin'), *sys.path]):
    from device.tests.test_admin_20261120 import Base, A


HUB = MODULE.parents[2]
PRESETS = yaml.safe_load((HUB / 'config.yaml').read_text())['gpt_live']['roles']


class KioskRoles(unittest.TestCase):
    def test_kiosk_only_exposes_names_and_switches_known_roles(self):
        spec = importlib.util.spec_from_file_location('kiosk_voice', HUB / 'core/admin/kiosk_voice.py')
        kiosk = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'core.admin': MagicMock()}):
            spec.loader.exec_module(kiosk)
        merged = {'gpt_live': {'enabled': True, 'roles': PRESETS}}
        summary = kiosk.describe(merged)['gpt_live']
        self.assertEqual(summary['roles'], [{'id': r['id'], 'name': r['name']} for r in PRESETS])
        self.assertEqual(kiosk.plan({'live_role': 'english'}, merged),
                         [(('gpt_live', 'role_id'), 'english', 'gpt_live')])
        with self.assertRaises(ValueError):
            kiosk.plan({'live_role': 'missing'}, merged)
        merged['gpt_live']['enabled'] = False
        with self.assertRaises(ValueError):
            kiosk.plan({'live_role': 'english'}, merged)


class Settings(Base):
    async def test_manage_roles(self):
        await self.login()
        with (A.HUB_DIR / 'config.yaml').open('a') as f:
            f.write('\n' + yaml.safe_dump({'gpt_live': {'roles': PRESETS}}, allow_unicode=True))
        path = '/admin/api/settings/voice'
        settings = dict(enabled=False, voice='tanyang', eagerness='high')

        async def save(status=200, **changes):
            response = await self.client.post(path, json={'gpt_live': {**settings, **changes}}, headers=self.hdr())
            self.assertEqual(response.status, status, await response.text())
            if status == 200:
                return (await response.json())['voice']['gpt_live']

        initial = await save()
        self.assertEqual(len(initial['roles']), 5)
        self.assertEqual(initial['roles'][0]['voice'], 'tanyang')
        custom = dict(initial['roles'][0], id='custom-1', name='阿紫', prompt='只说一句话。')
        roles = initial['roles'] + [custom]
        await save(roles=roles, role_id='custom-1')
        self.assertEqual((await save())['role_id'], 'custom-1')
        await save(400, roles=roles + [custom])
        await save(400, roles=roles[1:])
        await save(400, roles=initial['roles'])
        await save(400, role_id='missing')
        await save(400, roles=roles[:-1] + [dict(custom, voice='invalid')])
        await save(400, roles=roles[:-1] + [dict(custom, speed='invalid')])
        self.assertEqual((await save())['roles'], roles)
        updated = await save(roles=initial['roles'], role_id='story')
        self.assertEqual(updated['roles'], initial['presets'])
        self.assertEqual(updated['role_id'], 'story')

    async def test_live_settings(self):
        await self.login()
        settings = dict(enabled=True, voice='tanyang', eagerness='medium',
                        idle_seconds=15, max_seconds=600, fallback=False)
        path = '/admin/api/settings/voice'
        body = {'gpt_live': settings}
        response = await self.client.post(path, json=body, headers=self.hdr())
        self.assertEqual(response.status, 400)
        A.mutate_hub_yaml([dict(op='set', path=['LLM', 'OpenAILLM', 'api_key'],
                                value='sk-fake-unit-test')], self.admin.cfg_lock)
        response = await self.client.post(path, json=body, headers=self.hdr())
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())['voice']['gpt_live'], settings)
        self.assertEqual(A.load_hub_configs()[1]['gpt_live'], settings)


class LiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = MagicMock(config={'gpt_live': {}}, cmd_exit=['退出'])
        self.conn.websocket = AsyncMock()
        self.session = live.LiveSession(self.conn)

    def states(self):
        return [json.loads(c.args[0])['state'] for c in self.conn.websocket.send.call_args_list]

    async def test_unofficial_credentials_are_not_forwarded(self):
        self.conn.config['LLM'] = {'OpenAILLM': {'base_url': 'https://api.openai.com.example/v1',
                                               'api_key': 'not-an-openai-key'}}
        self.session.feed(b'first words')
        with patch.object(live.aiohttp, 'ClientSession') as client:
            await self.session.run()
            client.assert_not_called()
        self.assertEqual(self.states(), ['fallback'])
        self.conn._decode_opus_packet.assert_called_once_with(b'first words')
        self.conn.asr_audio_queue.put.assert_called_once()
        self.assertIsNone(self.conn.gpt_live)

    async def test_no_replay_after_connected(self):
        self.session.ready = True
        self.session.feed(b'old words')
        self.session._connect = AsyncMock(side_effect=ConnectionError)
        await self.session.run()
        self.assertEqual(self.states(), ['fallback'])
        self.conn.asr_audio_queue.put.assert_not_called()

    async def test_disabled_fallback_closes(self):
        self.session.options['fallback'] = False
        await self.session.run()
        self.assertEqual(self.states(), ['end'])
        self.conn.websocket.close.assert_awaited_once()

    async def test_max_duration_is_not_a_fallback(self):
        self.session.options['max_seconds'] = .01
        self.session.ready = True
        self.session._connect = asyncio.Event().wait
        await self.session.run()
        self.assertEqual(self.states(), ['end'])

    async def test_stop_cancels_inflight_open(self):
        self.session._connect = asyncio.Event().wait
        self.session.task = asyncio.create_task(self.session.run())
        await asyncio.sleep(0)
        await self.session.stop()
        self.assertTrue(self.session.task.cancelled())
        self.assertEqual(self.states(), [])

    def test_role_session(self):
        options = dict(roles=PRESETS, voice='tanyang', eagerness='high')
        default = live.session_config(options)
        self.assertEqual(default['audio']['output']['voice'], 'tanyang')
        self.assertEqual(default['speech_eagerness'], 'high')
        self.assertEqual(live.session_config(dict(options, role_id='missing')), default)
        english = live.session_config(dict(options, role_id='english'))
        self.assertIn('English', english['instructions'])
        self.assertIn('稍慢', english['instructions'])
        self.assertIn(live.PROMPT, english['instructions'])
        self.assertEqual(english['speech_eagerness'], 'low')
        self.assertEqual(english['audio']['output']['voice'], 'meridian')
        voices = {live.session_config({'roles': PRESETS, 'role_id': r['id']})['audio']['output']['voice']
                  for r in PRESETS}
        self.assertEqual(len(voices), len(PRESETS))
        self.assertTrue(voices <= A.LIVE_VOICES.keys())

    async def test_voice_only(self):
        session = live.session_config({})
        self.assertEqual(session['model'], 'gpt-live-1.2')
        self.assertEqual(session['audio']['format']['rate'], 24000)
        self.assertNotIn('video', session)
        self.assertNotIn('wake_policy', session)
        self.assertFalse(session['store'])


class PlayoutTests(unittest.TestCase):
    def test_bursts_need_more_lead_than_even_delivery(self):
        clock = live.Playout()
        for i in range(10):
            clock.observe(.1 * i, 4800)
        self.assertAlmostEqual(clock.lead(), .22)
        clock.observe(2., 4800)
        self.assertLess(clock.lead(), 1.)
        for i in range(11, 21):
            clock.observe(2., 4800)
        self.assertAlmostEqual(clock.lead(), 1.65)
        for i in range(21, 230):
            clock.observe(i * .1, 4800)
        self.assertAlmostEqual(clock.lead(), .22)
