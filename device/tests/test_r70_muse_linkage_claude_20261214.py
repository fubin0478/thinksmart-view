#!/opt/thinksmart/client/current/.venv/bin/python
"""r70 (Claude, 2026-12-14): Muse linkage deep check - fixes found by running every command for real.

- bulk deletes and whole-table overwrites (alarms/messages/countdowns all=true, timetable clear or
  import over existing classes, reset_today with punches) first answer need_confirm and change nothing;
  they run only with confirm=true. One live clear wiped a timetable in one call during the check;
- the sandboxed hook passes back the candidates and the confirmation request (it used to keep only
  the error text, so "several match, pick an id" could never be answered);
- message who: 大宝/二宝/爸/mom ... map to the board's family names; an unknown name is reported;
- check-in create says whether a desk alarm was really linked (it said "no ring" for every
  non-medicine item although the home links one for every item with times);
- the quiet scene (volume 0) is kept on disk: a client restart resumes it or puts the volume back;
  an urgent message allowed through the quiet scene is spoken at the earlier volume, not at 0;
- call/send errors are plain Chinese (a raw "Noise transport did not become ready" reached the
  screen, and a down cloud link was called 「蓝牙未连接」);
- the privileged ctl worker no longer ends as a failed unit when its caller already hung up.
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

try:
    import aiohttp
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:
    aiohttp = None

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
SYS_SBIN = (DEV_DIR / 'system' / 'sbin') if IS_REPO else Path('/usr/local/sbin')
CLIENT_ROOT = (
    (DEV_DIR / 'xiaozhi-client') if IS_REPO
    else (Path('/opt/thinksmart/client/1.0.0-self') if Path('/opt/thinksmart/client/1.0.0-self').is_dir()
          else Path('/opt/thinksmart/client/current'))
)
COMMANDS_D = (DEV_DIR / 'configs' / 'etc' / 'musegadget' / 'commands.d') if IS_REPO else Path('/etc/musegadget/commands.d')

for _p in (str(SYS_BIN), str(CLIENT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

FAMILY = ['爸爸', '妈妈', '小一', '小二']   # placeholder kid names, the board's order: dad, mom, kid1, kid2


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _client_mods():
    try:
        from thinksmart_client import muse_hook_handlers as mhh
        from thinksmart_client import web as client_web
    except (ImportError, OSError) as exc:
        raise unittest.SkipTest(f'thinksmart_client runtime unavailable: {exc}')
    return mhh, client_web


class FakeClient:
    """Just enough of the client for the hook routes and the scene executor."""

    def __init__(self, state_dir: Path | None = None, volume: int = 60):
        self.cfg = {'port': 8090}
        self.screen_phase = 'awake'
        self.screen_night = False
        self.state = 'idle'
        self.keys = types.SimpleNamespace(mic_on=True)
        self.alarms = types.SimpleNamespace(dir=str(state_dir)) if state_dir else None
        self.volume = volume
        self.set_volume_calls: list[int] = []
        self.alarm_items: list[dict] = []
        self.said: list[tuple[str, str]] = []
        self.broadcasts: list[dict] = []
        self.screen = None
        self.events = None
        self.ring = None
        self._quiet_until = 0.0
        self._active_scene = {'name': 'normal', 'since': 0, 'prev_volume': None}
        self._scene_restore_task = None

    async def device_volume(self):
        return self.volume

    async def set_volume(self, v, source='page'):
        self.volume = int(v)
        self.set_volume_calls.append(int(v))
        return self.volume

    def set_state(self, st):
        self.state = st

    async def control_display(self, **_kw):
        return None

    async def wake_screensaver(self):
        return None

    def alarm_view(self):
        return {'items': [dict(i) for i in self.alarm_items], 'synced': True}

    def delete_alarm(self, aid):
        for idx, it in enumerate(self.alarm_items):
            if it['id'] == aid:
                return self.alarm_items.pop(idx)
        return None

    def _say_internal_blocked(self, **_kw):
        return False

    async def say_internal(self, text, tag='', from_duck=False):
        self.said.append((text, tag))
        return True

    async def broadcast_internal(self, text, *, volume=80, repeat=1, chime=True, tag='muse-broadcast'):
        self.broadcasts.append({'text': text, 'volume': volume, 'chime': chime, 'tag': tag})
        return True


def _mock_home(store: dict, fc: FakeClient):
    """A home service with the endpoints the hook commands call; records every write."""
    app = aiohttp_web.Application()
    calls = store.setdefault('calls', [])

    async def msgs_get(req):
        lim = int(req.query.get('limit', 20))
        return aiohttp_web.json_response({'messages': list(store['messages'][:lim]), 'family': FAMILY})

    async def msgs_post(req):
        d = await req.json()
        calls.append(('msg_add', d))
        return aiohttp_web.json_response({'ok': True, 'message': '已留言'})

    async def msg_del(req):
        d = await req.json()
        calls.append(('msg_del', d.get('id')))
        for idx, m in enumerate(store['messages']):
            if m['id'] == d.get('id'):
                store['messages'].pop(idx)
                return aiohttp_web.json_response({'ok': True})
        return aiohttp_web.json_response({'ok': False}, status=404)

    async def cds_get(_req):
        return aiohttp_web.json_response({'ok': True, 'items': list(store['countdowns'])})

    async def cds_tool(req):
        d = await req.json()
        calls.append(('cd_tool', d))
        if d.get('action') == 'delete' and d.get('all') is True:
            n = len(store['countdowns'])
            store['countdowns'].clear()
            return aiohttp_web.json_response({'ok': True, 'count': n, 'text': f'已删除全部 {n} 条倒数日'})
        return aiohttp_web.json_response({'ok': True, 'text': 'ok'})

    async def sched_get(_req):
        return aiohttp_web.json_response({'kids': store['kids']})

    async def sched_post(req):
        d = await req.json()
        calls.append(('sched', d))
        return aiohttp_web.json_response({'ok': True, 'kids': store['kids']})

    async def chk_get(_req):
        return aiohttp_web.json_response({'ok': True, 'today': '2026-12-14', 'items': store['checkins'], 'today_log': {}, 'due_map': {},
                                          'done': store.get('done', 0), 'total': 2, 'pending': 0, 'due_now': 0})

    async def chk_post(req):
        d = await req.json()
        calls.append(('chk', d))
        if d.get('action') == 'create':
            item = {'id': 'c00001', 'title': d['title'], 'who': d.get('who') or '大宝', 'cat': 'vit', 'times': d.get('times') or ['08:00'], 'enabled': True}
            store['checkins'].append(item)
            if store.get('link_alarm'):
                fc.alarm_items.append({'id': 77, 'kind': 'reminder', 'label': f"吃药提醒·{d['title']}", 'time': '08:00'})
        return aiohttp_web.json_response({'ok': True, 'items': store['checkins'], 'done': 0, 'total': 1})

    async def state_get(_req):
        return aiohttp_web.json_response({'timer': None})

    app.router.add_get('/api/home/messages', msgs_get)
    app.router.add_post('/api/home/messages', msgs_post)
    app.router.add_post('/api/home/messages/delete', msg_del)
    app.router.add_get('/api/home/countdowns', cds_get)
    app.router.add_post('/api/home/countdowns/tool', cds_tool)
    app.router.add_get('/api/home/schedules', sched_get)
    app.router.add_post('/api/home/schedules', sched_post)
    app.router.add_get('/api/home/checkins', chk_get)
    app.router.add_post('/api/home/checkins', chk_post)
    app.router.add_get('/api/home/state', state_get)
    return app


class HookLinkageTests(unittest.TestCase):
    def test_family_who_aliases(self):
        mhh, _ = _client_mods()
        m = mhh._map_family_who
        self.assertEqual(m('大宝', FAMILY), '小一')
        self.assertEqual(m('二宝', FAMILY), '小二')
        self.assertEqual(m('kid2', FAMILY), '小二')
        self.assertEqual(m('老爸', FAMILY), '爸爸')
        self.assertEqual(m('Mom', FAMILY), '妈妈')
        self.assertEqual(m('小一', FAMILY), '小一')
        self.assertEqual(m('外婆', FAMILY), '')
        self.assertEqual(m('', FAMILY), '')
        self.assertEqual(m('大宝', []), '')
        custom = ['外公', '外婆', '爸爸', '妈妈', '小满']
        self.assertEqual(m('爸', custom, custom=True), '爸爸')
        self.assertEqual(m('二宝', custom, custom=True), '')
        self.assertEqual(m('小满', custom, custom=True), '小满')
        self.assertEqual(m('妈妈', ['阿姨'], custom=True), '')

    @unittest.skipIf(aiohttp is None, 'aiohttp missing')
    def test_bulk_actions_wait_for_confirm_and_who_maps(self):
        mhh, client_web = _client_mods()

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                pol_p = td_p / 'muse_policy.json'
                pol = client_web._muse_policy
                assert pol is not None
                pol.save_policy({'permissions': {k: True for k in pol.PERMISSION_IDS}}, path=pol_p)
                fc = FakeClient()
                fc.alarm_items = [{'id': 5, 'kind': 'alarm', 'label': '起床', 'time': '07:00'},
                                  {'id': 6, 'kind': 'reminder', 'label': '交作业', 'time': '19:00'}]
                store = {
                    'messages': [{'id': 'a1b2c3d4e5f1', 'who': '爸爸', 'text': '晚饭好了'},
                                 {'id': 'a1b2c3d4e5f2', 'who': '妈妈', 'text': '记得喝水'}],
                    'countdowns': [{'id': 'cd1', 'title': '期末考', 'date': '2026-12-26', 'days': 12}],
                    'kids': [{'id': 'kid1', 'name': '小一', 'periods': 7, 'grid': {'1': ['语文', '数学'], '2': ['英语']}},
                             {'id': 'kid2', 'name': '小二', 'periods': 7, 'grid': {}}],
                    'checkins': [{'id': 'c0', 'title': '维生素', 'who': '大宝', 'cat': 'vit', 'times': ['08:00'], 'enabled': True}],
                    'done': 1,
                }
                home_srv = TestServer(_mock_home(store, fc))
                await home_srv.start_server()
                env = {'THINKSMART_MUSE_POLICY_FILE': str(pol_p), 'THINKSMART_MUSE_INBOX': str(td_p / 'inbox.json'),
                       'THINKSMART_HOME_URL': f'http://127.0.0.1:{home_srv.port}'}
                try:
                    with mock.patch.dict(os.environ, env), \
                            mock.patch.object(client_web._plugins, 'is_plugin_enabled', return_value=True):
                        pol.invalidate_cache()
                        async with TestClient(TestServer(client_web.make_muse_hook_app(fc))) as cli:
                            calls = store['calls']

                            # timetable: clear / import over classes -> need_confirm, nothing written
                            r = await cli.post('/home/schedule', json={'action': 'clear', 'kid': '大宝'})
                            self.assertEqual(r.status, 409)
                            j = await r.json()
                            self.assertTrue(j['need_confirm'])
                            self.assertEqual(j['filled'], 3)
                            self.assertFalse([c for c in calls if c[0] == 'sched'])
                            r = await cli.post('/home/schedule', json={'action': 'import_grid', 'kid': 'kid1', 'grid': {'1': ['美术']}})
                            self.assertEqual(r.status, 409)
                            self.assertFalse([c for c in calls if c[0] == 'sched'])
                            r = await cli.post('/home/schedule', json={'action': 'clear', 'kid': '大宝', 'confirm': 'yes'})
                            self.assertEqual(r.status, 400)
                            r = await cli.post('/home/schedule', json={'action': 'clear', 'kid': '大宝', 'confirm': True})
                            self.assertEqual(r.status, 200)
                            self.assertEqual(calls[-1], ('sched', {'action': 'clear_grid', 'kid': 'kid1'}))
                            # an empty timetable has nothing to lose: no question
                            r = await cli.post('/home/schedule', json={'action': 'clear', 'kid': '二宝'})
                            self.assertEqual(r.status, 200)

                            # messages: delete all asks first and lists what would go
                            r = await cli.post('/home/message', json={'action': 'delete', 'all': True})
                            self.assertEqual(r.status, 409)
                            self.assertEqual(len((await r.json())['items']), 2)
                            self.assertEqual(len(store['messages']), 2)
                            r = await cli.post('/home/message', json={'action': 'delete', 'all': True, 'confirm': True})
                            self.assertEqual((await r.json())['count'], 2)

                            # message who: aliases map onto the family; unknown names are reported
                            r = await cli.post('/home/message', json={'action': 'add', 'text': '放学了', 'who': '大宝'})
                            j = await r.json()
                            self.assertEqual(j['who'], '小一')
                            self.assertEqual(calls[-1][0], 'msg_add')
                            self.assertEqual(calls[-1][1]['who'], '小一')
                            r = await cli.post('/home/message', json={'action': 'add', 'text': '我来接', 'who': '外婆'})
                            j = await r.json()
                            self.assertTrue(j['ok'])
                            self.assertEqual(j['who_ignored'], '外婆')
                            self.assertEqual(j['family'], FAMILY)
                            self.assertEqual(calls[-1][1]['who'], '')
                            r = await cli.post('/home/message', json={'action': 'list'})
                            self.assertEqual((await r.json())['family'], FAMILY)

                            # countdowns: all=true asks first, the home tool is not called
                            r = await cli.post('/home/countdown', json={'action': 'delete', 'all': True})
                            self.assertEqual(r.status, 409)
                            self.assertEqual((await r.json())['items'][0]['id'], 'cd1')
                            self.assertFalse([c for c in calls if c[0] == 'cd_tool'])
                            r = await cli.post('/home/countdown', json={'action': 'delete', 'all': True, 'confirm': True})
                            self.assertEqual((await r.json())['count'], 1)

                            # alarms: all=true asks first, nothing deleted
                            r = await cli.post('/alarm', json={'action': 'delete', 'all': True})
                            self.assertEqual(r.status, 409)
                            self.assertEqual(len(fc.alarm_items), 2)
                            r = await cli.post('/alarm', json={'action': 'delete', 'all': True, 'confirm': True})
                            self.assertEqual((await r.json())['count'], 2)
                            self.assertEqual(fc.alarm_items, [])

                            # check-ins: reset_today with punches asks first
                            r = await cli.post('/home/checkin', json={'action': 'reset_today'})
                            self.assertEqual(r.status, 409)
                            self.assertFalse([c for c in calls if c[0] == 'chk'])

                            # check-in create: the reply follows the real alarm list, whatever the category
                            store['link_alarm'] = True
                            r = await cli.post('/home/checkin', json={'action': 'create', 'title': '鱼油', 'times': ['08:00']})
                            j = await r.json()
                            self.assertEqual(j['alarms_linked'], 1)
                            self.assertIn('到点会响铃', j['message'])
                            self.assertNotIn('未关联', j['message'])
                            store['link_alarm'] = False
                            with mock.patch.object(client_web._plugins, 'is_plugin_enabled', side_effect=lambda pid: pid != 'alarms'):
                                r = await cli.post('/home/checkin', json={'action': 'create', 'title': '眼保健操', 'times': ['16:00']})
                            j = await r.json()
                            self.assertEqual(j['alarms_linked'], 0)
                            self.assertIn('不会响铃', j['message'])
                finally:
                    await home_srv.close()

        asyncio.run(_run())

    @unittest.skipIf(aiohttp is None, 'aiohttp missing')
    def test_urgent_message_is_heard_during_quiet_scene(self):
        _, client_web = _client_mods()

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                pol_p = Path(td) / 'muse_policy.json'
                pol = client_web._muse_policy
                pol.save_policy({'permissions': {k: True for k in pol.PERMISSION_IDS}, 'night_dnd': {'enabled': True}}, path=pol_p)
                fc = FakeClient(volume=0)
                fc._active_scene = {'name': 'quiet', 'since': int(time.time()), 'prev_volume': 55}
                fc._quiet_until = time.monotonic() + 600
                env = {'THINKSMART_MUSE_POLICY_FILE': str(pol_p), 'THINKSMART_MUSE_INBOX': str(Path(td) / 'inbox.json')}
                with mock.patch.dict(os.environ, env), \
                        mock.patch.object(client_web._plugins, 'is_plugin_enabled', return_value=True):
                    pol.invalidate_cache()
                    async with TestClient(TestServer(client_web.make_muse_hook_app(fc))) as cli:
                        j = await (await cli.post('/say', json={'text': '普通消息'})).json()
                        self.assertTrue(j['silent'])
                        j = await (await cli.post('/say', json={'text': '紧急：请回电话', 'urgent': True})).json()
                        self.assertTrue(j['queued'])
                        await asyncio.sleep(0.05)
                        self.assertEqual([b['volume'] for b in fc.broadcasts], [55])
                        self.assertEqual(fc.said, [])
                        # not muted any more: an urgent message is an ordinary spoken one
                        fc.volume = 40
                        await cli.post('/say', json={'text': '紧急二', 'urgent': True})
                        await asyncio.sleep(0.05)
                        self.assertEqual(len(fc.broadcasts), 1)
                        self.assertEqual([t for t, _ in fc.said], ['紧急二'])

        asyncio.run(_run())


class SceneStateTests(unittest.TestCase):
    def _scene(self, mhh, fc, body):
        plg = types.SimpleNamespace(is_plugin_enabled=lambda pid: pid not in ('qqmusic',))

        async def _http(_base, _path, **_kw):
            return 200, {}
        return mhh.run_device_scene(fc, body, get_plugins=lambda: plg, get_policy=lambda: None, check_perm=False, http_call=_http)

    def test_quiet_scene_survives_a_client_restart(self):
        mhh, _ = _client_mods()

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                fc = FakeClient(td_p, volume=60)
                resp = await self._scene(mhh, fc, {'scene': 'quiet', 'minutes': 5})
                self.assertEqual(resp.status, 200)
                self.assertEqual(fc.volume, 0)
                st_p = td_p / 'muse_scene.json'
                rec = json.loads(st_p.read_text(encoding='utf-8'))
                self.assertEqual((rec['name'], rec['prev_volume']), ('quiet', 60))
                self.assertAlmostEqual(rec['quiet_until_wall'], time.time() + 300, delta=5)
                fc._scene_restore_task.cancel()

                # restart while the scene still runs: resumed, muted, restore armed
                fc2 = FakeClient(td_p, volume=0)
                self.assertEqual(await mhh.restore_scene_state(fc2), 'quiet_resumed')
                self.assertEqual(fc2._active_scene['name'], 'quiet')
                self.assertGreater(fc2._quiet_until, time.monotonic() + 200)
                self.assertEqual(fc2.volume, 0)
                fc2._scene_restore_task.cancel()

                # restart after it ran out: the volume comes back and the file goes
                rec['quiet_until_wall'] = time.time() - 30
                st_p.write_text(json.dumps(rec), encoding='utf-8')
                fc3 = FakeClient(td_p, volume=0)
                self.assertEqual(await mhh.restore_scene_state(fc3), 'quiet_restored')
                self.assertEqual(fc3.volume, 60)
                self.assertEqual(fc3._active_scene['name'], 'normal')
                self.assertFalse(st_p.exists())

                # the user turned it up meanwhile: leave their volume alone
                st_p.write_text(json.dumps(rec), encoding='utf-8')
                fc4 = FakeClient(td_p, volume=30)
                await mhh.restore_scene_state(fc4)
                self.assertEqual(fc4.set_volume_calls, [])

                # the timed restore itself also clears the file
                fc5 = FakeClient(td_p, volume=50)
                await self._scene(mhh, fc5, {'scene': 'quiet', 'minutes': 1})
                fc5._scene_restore_task.cancel()
                mhh._arm_quiet_restore(fc5, int(getattr(fc5, '_muse_scene_gen', 0)), 0.0, 50)
                await fc5._scene_restore_task
                self.assertEqual(fc5.volume, 50)
                self.assertFalse(st_p.exists())

        asyncio.run(_run())

    def test_goodnight_volume_is_remembered_across_restart(self):
        mhh, _ = _client_mods()

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                fc = FakeClient(td_p, volume=70)
                resp = await self._scene(mhh, fc, {'scene': 'goodnight', 'sound': 'none'})
                self.assertEqual(resp.status, 200)
                self.assertEqual(fc.volume, 35)
                fc2 = FakeClient(td_p, volume=35)
                self.assertEqual(await mhh.restore_scene_state(fc2), 'goodnight_resumed')
                self.assertEqual(fc2._active_scene['prev_volume'], 70)
                resp = await self._scene(mhh, fc2, {'scene': 'normal'})
                self.assertEqual(resp.status, 200)
                self.assertEqual(fc2.volume, 70)
                self.assertFalse((td_p / 'muse_scene.json').exists())

        asyncio.run(_run())

    def test_client_restores_the_scene_at_start(self):
        src = (CLIENT_ROOT / 'thinksmart_client' / 'app.py').read_text(encoding='utf-8')
        i_vol = src.index('await self._restore_volume()')
        i_scene = src.index('await muse_hook_handlers.restore_scene_state(self)')
        self.assertLess(i_vol, i_scene)


class HookScriptAndWordingTests(unittest.TestCase):
    def test_hook_keeps_recovery_fields_and_forwards_confirm(self):
        hook = _load_mod('thinksmart_muse_hook_r70', SYS_BIN / 'thinksmart-muse-hook')
        reply = {'ok': False, 'error': '找到多条', 'need_confirm': True, 'matches': [{'id': 1}], 'items': [{'id': 2}], 'secret_debug': 'x'}
        with mock.patch.object(hook, '_post_local_json', return_value=(409, dict(reply))):
            rc, out = hook._post_hook_endpoint('/api/muse/hook/home/message', {})
        self.assertEqual(rc, 1)
        self.assertEqual(out['matches'], [{'id': 1}])
        self.assertEqual(out['items'], [{'id': 2}])
        self.assertTrue(out['need_confirm'])
        self.assertNotIn('secret_debug', out)

        sent = []
        with mock.patch.object(hook, '_post_hook_endpoint', side_effect=lambda path, payload, timeout=10.0: (sent.append(payload) or (0, {'ok': True}))), \
                mock.patch.object(hook, '_plugin_enabled', return_value=True):
            hook._SUBCMDS['home_schedule']({'action': 'clear', 'kid': 'kid1', 'confirm': True})
            hook._SUBCMDS['home_message']({'action': 'delete', 'all': True, 'confirm': True})
            hook._SUBCMDS['home_countdown']({'action': 'delete', 'all': True, 'confirm': True})
            hook._SUBCMDS['alarm']({'action': 'delete', 'all': True, 'confirm': True})
            hook._SUBCMDS['home_checkin']({'action': 'reset_today', 'confirm': True})
        self.assertEqual([p.get('confirm') for p in sent], [True] * 5)
        rc, out = hook._SUBCMDS['home_schedule']({'action': 'clear', 'confirm': 'yes'})
        self.assertEqual(rc, 1)

    def test_commands_document_confirm(self):
        for name in ('alarm', 'home.message', 'home.countdown', 'home.schedule', 'home.checkin'):
            d = json.loads((COMMANDS_D / f'thinksmart.{name}.json').read_text(encoding='utf-8'))
            self.assertEqual(d['optional']['confirm']['type'], 'boolean', name)
            self.assertIn('need_confirm', d['optional']['confirm']['description'], name)
        who = json.loads((COMMANDS_D / 'thinksmart.home.message.json').read_text(encoding='utf-8'))['optional']['who']['description']
        self.assertIn('大宝', who)
        self.assertIn('family', who)

    def test_errors_reach_the_screen_in_chinese(self):
        from thinksmart_client import muse_api, muse_voice
        e = muse_voice._zh_call_error('Noise transport did not become ready')
        self.assertIn('云端暂时连不上', e)
        self.assertEqual(muse_voice._zh_call_error('Muse 语音通道正忙'), 'Muse 语音通道正忙')
        self.assertIn('语音通话', muse_voice._zh_call_error(None))
        f = muse_api._friendly_muse_error('not connected to the Muse')
        self.assertIn('云端', f)
        self.assertNotIn('蓝牙', f)
        worker = _load_mod('thinksmart_muse_voice_r70', SYS_SBIN / 'thinksmart-muse-voice')
        self.assertIn('云端暂时连不上', worker._friendly_error(ConnectionError('Noise transport did not become ready')))
        self.assertIn('繁忙', worker._friendly_error(ConnectionError('VM relay HTTP 502')))

    def test_ctl_reply_after_caller_hung_up_is_not_a_failure(self):
        ctl = _load_mod('thinksmart_muse_ctl_r70', SYS_SBIN / 'thinksmart-muse-ctl')

        class _Broken:
            def write(self, _b):
                raise BrokenPipeError(32, 'Broken pipe')

            def flush(self):
                raise BrokenPipeError(32, 'Broken pipe')

        with tempfile.TemporaryFile() as sink:
            fake_out = types.SimpleNamespace(buffer=_Broken(), fileno=sink.fileno)
            fake_in = types.SimpleNamespace(buffer=io.BytesIO(b'{"cmd": "status"}\n'), fileno=lambda: sink.fileno())
            with mock.patch.object(ctl, 'handle_sock_request', return_value={'ok': True}), \
                    mock.patch.object(ctl.sys, 'stdout', fake_out), mock.patch.object(ctl.sys, 'stdin', fake_in):
                self.assertEqual(ctl._serve_sock(), 0)


if __name__ == '__main__':
    unittest.main()
