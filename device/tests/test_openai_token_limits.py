"""Exercise the request bodies without a running Hub or external API keys."""
import os
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from aiohttp import web

DEVICE = Path(__file__).resolve().parents[1]
with patch.dict(os.environ, ADMIN_PY=str(DEVICE / 'admin/thinksmart-admin.py'),
                ADMIN_HTML=str(DEVICE / 'admin/web/index.html')), patch.object(
                    sys, 'path', [str(DEVICE / 'system/bin'), *sys.path]):
    from device.tests.test_admin_20261120 import Base


class AdminTokenLimits(Base):
    async def test_probes(self):
        await self.login()
        bodies = []

        async def chat(req):
            bodies.append(await req.json())
            return web.json_response({'choices': [{'message': {'content': 'OK'}}]})

        app = web.Application()
        app.router.add_post('/v1/chat/completions', chat)
        endpoint = {'base_url': await self.fake(app) + '/v1', 'api_key': 'test-only'}
        for model, key in [('gpt-6-luna', 'max_completion_tokens'), ('codex/gpt-5-mini', 'max_completion_tokens'),
                           ('o3-mini', 'max_completion_tokens'), ('deepseek-chat', 'max_tokens')]:
            resp = await self.client.post('/admin/api/settings/test', headers=self.hdr(), json={
                'kind': 'llm', 'vendor': 'openai', 'model': model, **endpoint,
            })
            self.assertEqual(resp.status, 200, await resp.text())
            self.assertEqual(token_limits(bodies.pop()), {key: 128})

        resp = await self.client.post('/admin/api/settings/test', headers=self.hdr(), json={
            'kind': 'tutor_llm', 'fast_model': 'gpt-6.1-terra', 'deep_model': 'gpt-6.1-sol',
            'backup_model': 'gpt-6-luna', 'vendor_drafts': {'openai': endpoint, 'deepseek': {'clear_api_key': True}},
        })
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual([token_limits(body) for body in bodies], [{'max_completion_tokens': 64}] * 3)


def token_limits(body):
    return {key: body[key] for key in ('max_tokens', 'max_completion_tokens') if key in body}


class HubTokenLimits(unittest.TestCase):
    def test_streaming_and_tools(self):
        path = DEVICE / 'xiaozhi-hub/main/xiaozhi-server/core/providers/llm/openai/openai.py'
        deps = {name: MagicMock() for name in ('httpx', 'openai', 'openai.types', 'config.logger', 'core.utils.util')}
        deps['core.providers.llm.base'] = MagicMock(LLMProviderBase=object)
        with patch.dict(sys.modules, deps):
            provider = runpy.run_path(str(path))['LLMProvider']
        llm = provider.__new__(provider)
        llm.base_url = 'https://gateway.invalid/v1'
        llm.extra_body = llm.temperature = llm.top_p = llm.frequency_penalty = None
        llm.client = MagicMock()
        llm._track = MagicMock()
        create = llm.client.chat.completions.create
        llm.max_tokens = None
        tools = [{'type': 'function', 'function': {'name': 'get_weather'}}]
        for model, functions, effort in [('gpt-6-luna', tools, 'none'), ('codex/gpt-6-luna', tools, 'none'),
                                         ('gpt-6-luna', [], 'low'), ('gpt-6.1-terra', tools, 'low')]:
            llm.model_name = model
            list(llm.response_with_functions('test', [], functions=functions))
            self.assertEqual(create.call_args.kwargs['extra_body']['reasoning_effort'], effort)
            self.assertEqual(create.call_args.kwargs.get('tools', []), functions)

        for respond in (llm.response, llm.response_with_functions):
            llm.model_name = 'codex/gpt-6-luna'
            llm.max_tokens = 512
            list(respond('test', [], max_tokens=256))
            self.assertEqual(token_limits(create.call_args.kwargs), {'max_completion_tokens': 256})
            llm.max_tokens = None
            list(respond('test', []))
            self.assertEqual(token_limits(create.call_args.kwargs), {})
            llm.model_name = 'deepseek-chat'
            llm.max_tokens = 512
            list(respond('test', []))
            self.assertEqual(token_limits(create.call_args.kwargs), {'max_tokens': 512})
