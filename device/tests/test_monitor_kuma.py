"""Uptime Kuma, legacy monitor settings and isolated HTTP regression tests."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer, TestClient

DEV = Path(__file__).resolve().parents[1]
if (DEV / 'admin/thinksmart-admin.py').is_file():
    sys.path[:0] = [str(DEV/'system/bin'), str(DEV/'kiosk')]
    os.environ.setdefault('ADMIN_PY', str(DEV/'admin/thinksmart-admin.py'))
    os.environ.setdefault('ADMIN_HTML', str(DEV/'admin/web/index.html'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_admin_20261120 as base
import thinksmart_kuma as km
from test_server_20261112 import MOD

CFG = {'kind': 'public', 'url': 'https://example.org/panel/status/test'}
GROUPS = {'publicGroupList': [{'monitorList': [
    {'id': 1, 'name': 'Website', 'certExpiryDaysRemaining': 0},
    {'id': 2, 'name': 'API'}, {'id': 1, 'name': 'Website', 'certExpiryDaysRemaining': 0}
]}]}
HEART = {'heartbeatList': {'1': [{'status': 0}, {'status': 1, 'ping': 0}],
                           '9': [{'status': 1, 'msg': 'private'}]},
         'uptimeList': {'1_24': 0.983, '1_168': 0}}
METRICS = r'''
monitor_status{monitor_id="42",monitor_name="API \"One\"",monitor_url="https://private.example.org"} 1
monitor_response_time{monitor_id="42"} 3.45e1
monitor_response_time_seconds{monitor_id="42",window="1d"} 1
monitor_uptime_ratio{monitor_id="42",window="1d"} 0.995
monitor_uptime_ratio{monitor_id="42",window="30d"} 1
monitor_cert_days_remaining{monitor_id="42"} -1
monitor_status{monitor_name="Mirror",monitor_hostname="a.example.org"} 0
monitor_status{monitor_name="Mirror",monitor_hostname="b.example.org"} 3
monitor_status{monitor_id="43",monitor_name="waiting"} 2
monitor_status{monitor_id="44",monitor_name="pending"} NaN
'''


class Parsing(unittest.TestCase):
    def test_public_only_published_ids(self):
        rows = km.parse_public(GROUPS, HEART)
        self.assertEqual(len(rows), 2)
        a, b = rows
        self.assertEqual((a['status'], a['ping'], a['beats'], a['day'], a['week'], a['cert']),
                         (1, 0, '01', .983, 0, 0))
        self.assertEqual(b['status'], 4)
        self.assertNotIn('private', str(rows))

    def test_metrics_labels_old_and_new(self):
        rows = km.parse_metrics(METRICS)
        self.assertEqual([r['status'] for r in rows], [1, 0, 3, 2, 4])
        a = rows[0]
        self.assertEqual((a['name'], a['ping'], a['day'], a['week'], a['cert']),
                         ('API "One"', 34.5, .995, None, -1))
        self.assertNotIn('example.org', json.dumps(rows))

    def test_no_password_or_local_control_ports(self):
        for host in ('127.0.0.1:8090', 'localhost', '0x7f000001', '169.254.169.254',
                     '[::1]', '[::ffff:127.0.0.1]', 'x@example.org', 'example.org?key=t'):
            with self.subTest(host=host), self.assertRaises(km.KumaError):
                km.configure(dict(CFG, url='http://'+host+'/status/edge'))
        self.assertEqual(km.configure(CFG), CFG)
        self.assertRaises(km.KumaError, km.configure, dict(kind='metrics', url='http://example.org', key='test'))

    def test_history_gaps_maintenance_and_expiry(self):
        f = km.Feed(CFG, None)
        def sample(status, minute):
            rows = km.parse_metrics('monitor_status{monitor_id="7"} '+str(status))
            f.record(rows, minute*60)
            return rows[0]
        sample(1, 0)
        sample(0, 2)
        self.assertIn('异常', f.notice)
        sample(3, 3)
        row = sample(1, 4)
        self.assertIn('已恢复', f.notice)
        self.assertEqual((row['week_samples'], row['day'], row['beats']), (3, 2/3, '1-031'))
        self.assertEqual(sample(0, 4)['day'], 1/3)
        self.assertEqual(sample(1, 1444)['day_samples'], 1)
        self.assertEqual(sample(0, 1444+km.WEEK)['week_samples'], 1)

    def test_cache_separated_by_source(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'kuma.gz'
            f = km.Feed(CFG, path)
            f.record(km.parse_metrics(METRICS), 60)
            km._save(path, f.identity, f.samples)
            self.assertEqual(km._load(path, f.identity), f.samples)
            self.assertEqual(km._load(path, 'other'), {})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


    def test_frozen_public_heartbeats_do_not_count_as_available(self):
        readings = [{'time': f'2026-12-01 00:0{i}:00.000', 'status': 1, 'ping': 8} for i in range(3)]
        with patch.object(km.time, 'time', return_value=1796084100):
            row = km.parse_public(GROUPS, {'heartbeatList': {'1': readings}})[0]
        self.assertEqual((row['status'], row['ping']), (4, None))

    def test_public_latest_only_and_duplicates(self):
        limited = dict(GROUPS, config={'showOnlyLastHeartbeat': True})
        row = km.parse_public(limited, HEART)[0]
        self.assertEqual(row['beats'], '1')

    def test_gap_keeps_statistics_but_not_false_recovery(self):
        f = km.Feed(CFG, None)
        def frame(*states):
            return km.parse_metrics('\n'.join('monitor_status{monitor_id="%d"} %s' % (i, s)
                                             for i, s in enumerate(states) if s is not None))
        f.record(frame(1, 1), 0)
        f.record(frame(0, 1), 60)
        f.record(frame(None, 1), 120)
        f.record(frame(3, 1), 180)
        self.assertEqual(f.rows[0]['week_samples'], 2)
        self.assertEqual(f.rows[0]['beats'], '10-3')
        self.assertFalse(f.notice)
        f.record(frame(1, 1), 240)
        self.assertIn('已恢复', f.notice)

    def test_same_minute_recheck_and_unknown(self):
        mon = MOD.Monitor('/nonexistent', auto_discover=True)
        mon._override_cfg = {'monitor_source': 'kuma'}
        f = mon._kuma = km.Feed(CFG, None)
        with patch.object(km.time, 'time', return_value=181):
            def check(state, now):
                f.record(km.parse_metrics('monitor_status{monitor_id="1"} '+str(state)), now)
                return mon.compute_badge()
            check(1, 60)
            self.assertTrue(check(0, 120)['bad'])
            self.assertNotEqual(check(2, 130)['text'], '已恢复')
            self.assertFalse(f.view()['notice'])
            self.assertEqual(check(1, 140)['text'], '已恢复')
            self.assertEqual(f.rows[0]['week_samples'], 2)
            self.assertFalse(check(3, 180)['bad'])
            self.assertNotEqual(mon.compute_badge()['text'], '已恢复')

    def test_metrics_tags_cannot_overwrite_status(self):
        data = 'monitor_status{monitor_id="1",monitor_name="A"} 1\nmonitor_uptime_ratio{monitor_id="1",window="monitor_status"} 0'
        self.assertEqual(km.parse_metrics(data)[0]['status'], 1)

    def test_non_string_credentials_rejected(self):
        for secret in (True, ['invalid'], {'bad': 'value'}):
            with self.assertRaises(km.KumaError):
                km.configure({'kind': 'metrics', 'url': 'https://example.org', 'key': secret})


class Settings(base.Base):
    async def test_kuma_only_does_not_replace_broken_or_oversized_config(self):
        await self.login()
        file = self.tmp/'mon-state/config.json'
        opts = dict(monitor_source='kuma', kuma_kind='public', kuma_url=CFG['url'])
        for original in ['{"nezha_host":', '[]', json.dumps({'reserved': 'x'*16350})]:
            file.write_text(original)
            r = await self.client.post('/admin/api/settings/extra', json=opts, headers=self.hdr())
            self.assertTrue(400 <= r.status < 500)
            self.assertEqual(file.read_text(), original)

    async def test_independent_keys_and_proxy(self):
        await self.login()
        file = self.tmp/'mon-state/config.json'
        old = {'nezha_proxy': 'http://proxy.example.org:3128', 'nezha_host': 'https://panel.example.org'}
        file.write_text(json.dumps(old))
        opts = dict(monitor_source='both', kuma_kind='public', kuma_url=CFG['url'])
        await self.post(dict(opts, nezha_host='https://updated.example.org'))
        self.assertEqual(json.loads(file.read_bytes())['nezha_proxy'], old['nezha_proxy'])
        await self.post(dict(opts, monitor_source='kuma', nezha_host='https://invalid host'))
        self.assertEqual(json.loads(file.read_bytes())['nezha_host'], 'https://updated.example.org')

    async def post(self, data, status=200, url='extra'):
        r = await self.client.post('/admin/api/settings/'+url, json=data, headers=self.hdr())
        self.assertEqual(r.status, status, await r.text())
        return await r.json()

    async def test_legacy_and_isolation(self):
        await self.login()
        file = self.tmp/'mon-state/config.json'
        legacy = {'nezha_host': 'https://example.org', 'nezha_proxy': '', 'other': 15}
        file.write_text(json.dumps(legacy))
        opts = dict(monitor_source='kuma', kuma_kind='metrics',
                    kuma_url='https://kuma.example.org/metrics', kuma_key='fixture-only')
        result = await self.post(opts)
        self.assertNotIn('fixture-only', str(result))
        self.assertTrue(result['extra']['kuma_key_saved'])
        saved = json.loads(file.read_bytes())
        self.assertTrue(legacy.items() <= saved.items())
        self.assertEqual(base.A._sanitize_obj(saved), {'nezha_proxy': '', 'other': 15})
        await self.post(dict(opts, kuma_key='', kuma_url='https://other.example.org'), 400)
        self.assertEqual(saved, json.loads(file.read_bytes()))
        await self.post(dict(opts, monitor_source='both', kuma_key=''))
        await self.post({'nezha_host': 'https://nz.example.org', 'nezha_proxy': ''})
        self.assertEqual(json.loads(file.read_bytes())['kuma'], saved['kuma'])
        await self.post({'monitor_source': 'nezha', 'forget_kuma': True})
        self.assertNotIn('kuma', json.loads(file.read_bytes()))

    async def test_test_button_is_read_only(self):
        await self.login()
        data = dict(kind='kuma', kuma_kind='public', kuma_url=CFG['url'])
        with patch.object(km, 'fetch', new=AsyncMock(return_value=km.parse_public(GROUPS, HEART))):
            result = await self.post(data, url='test')
        self.assertIn('2 个服务', result['message'])
        self.assertFalse((self.tmp/'mon-state/config.json').exists())


class Alerts(unittest.IsolatedAsyncioTestCase):
    async def test_muse_waits_for_failed_service_to_recover(self):
        client = DEV/'xiaozhi-client'
        sys.path.insert(0, str(client) if client.is_dir() else '/opt/thinksmart/client/current')
        try:
            from thinksmart_client import muse_proactive as mp
        finally:
            sys.path.pop(0)
        reporter = mp.MuseProactiveReporter(None, monitor_url='http://example.org')
        reporter._policy_cfg = lambda: {'enabled': True, 'server_offline': True}
        reporter._can_push = lambda *a, **kw: True
        reporter._mark_sent = lambda *a, **kw: None
        badge = {'ok': True, 'bad': True, 'text': '1异常', 'alert_kind': 'kuma', 'kuma_instance': 'demo',
                 'kuma_status': {'1': 0}, 'offline_names': []}
        reporter._fetch_json = AsyncMock(return_value=badge)
        push = AsyncMock(return_value=(200, {}))
        with patch.object(mp.plugins, 'is_plugin_enabled', return_value=True), patch.object(mp.muse_api, 'push_report', push):
            self.assertEqual(await reporter.check_monitor_alert(None), 1)
            badge.update(bad=False)
            for states in ({}, {'1': 3}, {'2': 1}, {'1': 2}):
                badge['kuma_status'] = states
                self.assertEqual(await reporter.check_monitor_alert(None), 0)
            # A second service can go down while the first disappears. The
            # number shown in the badge stays unchanged in that case.
            badge.update(bad=True, kuma_status={'2': 0})
            self.assertEqual(await reporter.check_monitor_alert(None), 0)
            badge.update(bad=False, kuma_status={'1': 1})
            self.assertEqual(await reporter.check_monitor_alert(None), 0)
            badge['kuma_status'] = {'1': 1, '2': 1}
            self.assertEqual(await reporter.check_monitor_alert(None), 1)
            self.assertEqual(push.await_count, 2)


class Network(unittest.IsolatedAsyncioTestCase):
    async def test_public_http_and_redirect(self):
        app = web.Application()
        async def handle(request):
            self.assertNotIn('Authorization', request.headers)
            if request.path.endswith('wrong'):
                raise web.HTTPFound('/panel/api/status-page/test')
            return web.json_response(HEART if 'heartbeat' in request.path else GROUPS)
        app.router.add_get('/panel/api/status-page/{rest:.*}', handle)
        async with TestServer(app) as upstream:
            cfg = dict(CFG, url=str(upstream.make_url('/panel/status/test')))
            with patch.object(km, '_safe_ip', return_value='127.0.0.1'):
                self.assertEqual(await km.fetch(cfg), km.parse_public(GROUPS, HEART))
                with self.assertRaisesRegex(km.KumaError, '302'):
                    await km.fetch(dict(cfg, url=cfg['url']+'wrong'))

    async def test_metrics_auth(self):
        with patch.object(km, '_read', new=AsyncMock(return_value=METRICS)) as read:
            await km.fetch(dict(kind='metrics', url='https://example.org/metrics/', key='fixture'))
            _, url, auth = read.await_args.args
            self.assertEqual(url, 'https://example.org/metrics')
        session = MagicMock()
        resp = session.get.return_value.__aenter__.return_value
        resp.status = 200
        resp.content = MagicMock()
        resp.content.iter_chunked.return_value.__aiter__.return_value = [b'valid']
        await km._read(session, url, auth)
        session.get.assert_called_once_with(url, headers={'Authorization': 'Basic OmZpeHR1cmU='},
                                            allow_redirects=False)

    async def test_legacy_mode_never_loads_feed(self):
        with tempfile.TemporaryDirectory() as d, patch.object(km, 'fetch', new=AsyncMock()) as fetch:
            mon = MOD.Monitor(d, state_dir=d, auto_discover=True)
            path = Path(d)/'config.json'
            path.write_text(json.dumps({'nezha_host': 'https://example.org', 'kuma': CFG}))
            mon._in_service = True
            self.assertTrue(mon._has_configured_nezha())
            self.assertEqual(mon._ws_upstream_and_origin()[0], 'wss://example.org/api/v1/ws/server')
            self.assertIsNone(mon._kuma)
            fetch.assert_not_awaited()

    async def test_dual_failure_keeps_nezha_state_and_alarm(self):
        with tempfile.TemporaryDirectory() as d, patch.object(km, 'fetch', new=AsyncMock(side_effect=km.KumaError('timeout'))):
            mon = MOD.Monitor(d, state_dir=d, auto_discover=True)
            path = Path(d)/'config.json'
            original = dict(nezha_host='https://example.org', nezha_proxy='')
            path.write_text(json.dumps(original))
            with patch.object(mon, 'consume', new=AsyncMock()), patch.object(mon, '_wake_and_snapshot', new=AsyncMock()) as wake:
                async with TestClient(TestServer(mon.app())) as client:
                    mon._override_checked = 0
                    mon._runtime_override()
                    gen = mon._host_gen, mon._upstream_gen
                    mon.servers = [dict(name='test', id=1, alive=False)]
                    mon.received_at = MOD.time.monotonic()
                    mon.traffic = dict(used_bytes=123)
                    mon.speed_hist = {1: [123]}
                    path.write_text(json.dumps(dict(original, monitor_source='both', kuma=CFG)))
                    mon._override_checked = 0
                    view = await (await client.get('/api/state?view=kuma')).json()
                    self.assertTrue(view['kuma_only_view'])
                    self.assertEqual(view['monitor_source'], 'both')
                    wake.assert_not_awaited()
                    task = mon._kuma.task
                    for _ in range(100):
                        if mon._kuma.rev:
                            break
                        await asyncio.sleep(.01)
                    path.write_text('{bad')
                    mon._override_checked = 0
                    self.assertTrue((await (await client.get('/api/kuma')).json())['stale'])
                    self.assertEqual(mon._kuma.error, 'timeout')
                    badge = await (await client.get('/api/badge')).json()
                    self.assertEqual(badge['offline_names'], ['test'])
                    self.assertEqual(badge['text'], '1离线')
                    path.write_text(json.dumps(original))
                    mon._override_checked = 0
                    self.assertEqual((await client.get('/api/kuma')).status, 404)
                    self.assertTrue(task.cancelled())
                    self.assertEqual((mon._host_gen, mon._upstream_gen), gen)
                    self.assertEqual(mon.traffic, dict(used_bytes=123))
                    self.assertEqual(mon.speed_hist, {1: [123]})
                    self.assertEqual(mon.servers[0]['name'], 'test')

    async def test_reload_and_tombstone(self):
        with tempfile.TemporaryDirectory() as d, patch.object(km, 'fetch', new=AsyncMock(return_value=km.parse_metrics(METRICS))) as fetch:
            path = Path(d)/'config.json'
            mon = MOD.Monitor(d, state_dir=d, auto_discover=True)
            def switch(mode):
                path.write_text(json.dumps({'monitor_source': mode, 'kuma': CFG}))
                mon._override_checked = 0
                mon._runtime_override()
            async with TestClient(TestServer(mon.app())) as client:
                async def get(url):
                    return await (await client.get(url)).json()
                first = await get('/api/state')
                self.assertNotIn('monitor_source', first)
                fetch.assert_not_awaited()
                switch('kuma')
                for _ in range(100):
                    if mon._kuma.rev:
                        break
                    await asyncio.sleep(.01)
                self.assertFalse(mon._has_configured_nezha())
                state = await get('/api/state')
                self.assertEqual(state['servers'], [])
                self.assertEqual(state['kuma_down'], 1)
                result = await get('/api/kuma')
                self.assertEqual(result['rev'], state['kuma_rev'])
                self.assertNotIn('example.org', str(result))
                self.assertEqual((await get('/api/badge'))['text'], '1异常')
                mon._kuma.error = '连接中断'
                self.assertFalse((await get('/api/badge'))['bad'])
                self.assertTrue((await get('/api/kuma'))['stale'])
                switch('both')
                self.assertEqual((await get('/api/state'))['monitor_source'], 'both')
                self.assertEqual(fetch.await_count, 1)
                task = mon._kuma.task
                switch('nezha')
                self.assertEqual((await client.get('/api/kuma')).status, 404)
                self.assertTrue(task.cancelled())
                self.assertNotIn('monitor_source', await get('/api/state'))
