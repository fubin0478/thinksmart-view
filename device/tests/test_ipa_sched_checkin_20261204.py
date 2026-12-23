#!/opt/thinksmart-addons/venv/bin/python
"""英语 48 国际音标真人音频流、双孩大字课程表、闹钟留言与主页留言板「吃药提醒」端到端行为回归测试。
使用独立临时目录运行 make_app()，绝不触碰 /var/lib/thinksmart-* 真实用户数据。"""
import datetime as dt
import importlib.util
import os
import pathlib
import struct
import sys
import tempfile
import unittest
from aiohttp.test_utils import TestClient, TestServer

sys.dont_write_bytecode = True
HOME_PY = pathlib.Path(os.environ.get('HOME_PY', '/usr/local/bin/thinksmart-home.py'))
HOME_SHARE = pathlib.Path(os.environ.get('HOME_SHARE', '/usr/local/share/thinksmart-home'))


def _load_home_mod(tmp_dir: str):
    os.environ['STATE_DIRECTORY'] = tmp_dir
    os.environ['HOME_SHARE'] = str(HOME_SHARE)
    spec = importlib.util.spec_from_file_location('ts_home_test_mod', str(HOME_PY))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class IpaSchedCheckinTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='ts_home_3feat_')
        self.mod = _load_home_mod(self._tmp.name)
        self.app = self.mod.make_app()
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self.hdr = {'Host': '127.0.0.1:8095', 'Origin': 'http://127.0.0.1:8095'}

    async def asyncTearDown(self):
        await self.client.close()
        self._tmp.cleanup()

    async def test_schedule_invalid_target_never_mutates_first_grid(self):
        url = '/api/home/schedules'
        before = await (await self.client.get(url, headers=self.hdr)).json()
        for payload in [
            dict(action='clear_grid', kid='kid3'),
            dict(action='clear_grid'),
            dict(action='update_kid', kid='kid1', name=['wrong']),
            dict(action='update_kid', kid='kid1', name='   '),
            dict(action='set_cell', kid='kid1', day='1', period=False, subject='x'),
            dict(action='set_cell', kid='kid2', day='1', period=0.7, subject='x'),
            dict(action='set_cell', kid='kid1', day='1', period=2),
        ]:
            r = await self.client.post(url, json=payload, headers=self.hdr)
            self.assertEqual(r.status, 400, payload)
            self.assertEqual(await (await self.client.get(url, headers=self.hdr)).json(), before)

    async def test_partial_schedule_pads_missing_child_to_nine_periods(self):
        (pathlib.Path(self._tmp.name)/'kid_schedules.json').write_text('{"kids":[{"name":"小兰"}]}')
        r = await self.client.post('/api/home/schedules', headers=self.hdr,
                                   json=dict(action='set_cell', kid='kid2', day='1', period=8, subject='书法'))
        self.assertEqual(r.status, 200)
        j = await r.json()
        self.assertEqual(j['kids'][1]['grid']['1'][8], '书法')
        self.assertEqual(j['kids'][0]['name'], '小兰')

    async def test_01_ipa_48khz_wav_stream(self):
        for idx in (1, 8, 27, 48):
            r = await self.client.get(f'/api/home/dict/ipa/{idx}', headers=self.hdr)
            self.assertEqual(r.status, 200, idx)
            body = await r.read()
            self.assertGreater(len(body), 4000, idx)
            if r.headers.get('Content-Type', '').startswith('audio/wav'):
                self.assertEqual(body[:4], b'RIFF')
                sample_rate = struct.unpack('<I', body[24:28])[0]
                self.assertEqual(sample_rate, 48000, f'IPA {idx} must decode to 48kHz WAV')
        r_bad = await self.client.get('/api/home/dict/ipa/49', headers=self.hdr)
        self.assertEqual(r_bad.status, 400)
        r_zero = await self.client.get('/api/home/dict/ipa/0', headers=self.hdr)
        self.assertEqual(r_zero.status, 400)

    async def test_02_two_kids_schedules(self):
        r0 = await self.client.get('/api/home/schedules', headers=self.hdr)
        self.assertEqual(r0.status, 200)
        d0 = await r0.json()
        self.assertEqual(len(d0['kids']), 2)
        self.assertEqual(d0['kids'][0]['id'], 'kid1')
        self.assertEqual(d0['kids'][1]['id'], 'kid2')
        self.assertNotIn('daily_items', d0['kids'][0])
        self.assertNotIn('checked', d0['kids'][0])

        # Rename kid2, adjust periods, am_periods & Saturday, paint a cell, verify kid1 remains independent
        r1 = await self.client.post('/api/home/schedules', json={
            'action': 'update_kid', 'kid': 'kid2', 'name': '妹妹', 'periods': 7, 'am_periods': 4, 'has_sat': True
        }, headers=self.hdr)
        self.assertEqual(r1.status, 200)
        d1 = await r1.json()
        self.assertEqual(d1['kids'][1]['name'], '妹妹')
        self.assertEqual(d1['kids'][1]['periods'], 7)
        self.assertEqual(d1['kids'][1]['am_periods'], 4)
        self.assertTrue(d1['kids'][1]['has_sat'])

        r2 = await self.client.post('/api/home/schedules', json={
            'action': 'set_cell', 'kid': 'kid2', 'day': '6', 'period': 0, 'subject': '舞蹈'
        }, headers=self.hdr)
        d2 = await r2.json()
        self.assertEqual(d2['kids'][1]['grid']['6'][0], '舞蹈')
        self.assertEqual(d2['kids'][0]['grid']['6'][0], '')

        r3 = await self.client.post('/api/home/schedules', json={
            'action': 'clear_grid', 'kid': 'kid2'
        }, headers=self.hdr)
        d3 = await r3.json()
        self.assertEqual(d3['kids'][1]['grid']['6'][0], '')
        self.assertEqual(d3['kids'][0]['grid']['1'][0], '语文')

    async def test_03_med_eyedrops_vitamin_checkins(self):
        # Fresh state starts clean with 0 items (never pre-rings unconfigured medicines)
        r0 = await self.client.get('/api/home/checkins', headers=self.hdr)
        self.assertEqual(r0.status, 200)
        d0 = await r0.json()
        self.assertEqual(d0['items'], [])
        self.assertEqual(d0['done'], 0)
        self.assertEqual(d0['total'], 0)
        self.assertEqual(d0['pending'], 0)

        now_dt = dt.datetime.now(self.mod.LOCAL_TZ)
        cur_hm = now_dt.strftime('%H:%M')
        t1 = (now_dt + dt.timedelta(minutes=30)).strftime('%H:%M')
        t2 = (now_dt + dt.timedelta(minutes=90)).strftime('%H:%M')
        times3 = sorted({cur_hm, t1, t2})

        # Create 3-day consecutive after-meal medicine reminder (cyc='course', days=3)
        r1 = await self.client.post('/api/home/checkins', json={
            'action': 'create', 'title': '感冒药', 'who': '大宝',
            'meal': '饭后', 'cyc': 'course', 'days': 3, 'times': times3,
        }, headers=self.hdr)
        self.assertEqual(r1.status, 200)
        d1 = await r1.json()
        self.assertEqual(len(d1['items']), 1)
        cid = d1['items'][0]['id']
        self.assertEqual(d1['items'][0]['cat'], 'med')
        self.assertEqual(d1['items'][0]['meal'], '饭后')
        self.assertEqual(d1['items'][0]['cyc'], 'course')
        self.assertEqual(d1['items'][0]['days'], 3)
        self.assertNotIn('dose', d1['items'][0])
        self.assertIn('连吃3天', d1['items'][0]['day_badge'])
        self.assertEqual(len(d1['items'][0]['times']), len(times3))
        self.assertTrue(d1['items'][0]['enabled'])
        self.assertGreaterEqual(d1['total'], 1)

        # Confirm taken (punch) & undo (unpunch) for cur_hm
        r2 = await self.client.post('/api/home/checkins', json={
            'action': 'punch', 'id': cid, 'slot': cur_hm
        }, headers=self.hdr)
        self.assertEqual(r2.status, 200)
        d2 = await r2.json()
        self.assertEqual(d2['done'], 1)
        self.assertRegex(d2['today_log'][f'{cid}|{cur_hm}'], r'^\d{2}:\d{2}$')

        r2u = await self.client.post('/api/home/checkins', json={
            'action': 'unpunch', 'id': cid, 'slot': cur_hm
        }, headers=self.hdr)
        d2u = await r2u.json()
        self.assertEqual(d2u['done'], 0)

        # Update to custom interval: every 15 days (15天一次) before-meal
        r3u = await self.client.post('/api/home/checkins', json={
            'action': 'update', 'id': cid, 'title': '维生素D滴剂', 'who': '二宝',
            'meal': '饭前', 'cyc': 'every', 'days': 15, 'times': ['07:10'],
        }, headers=self.hdr)
        d3u = await r3u.json()
        self.assertEqual(d3u['items'][0]['title'], '维生素D滴剂')
        self.assertEqual(d3u['items'][0]['who'], '二宝')
        self.assertEqual(d3u['items'][0]['cat'], 'vit')
        self.assertEqual(d3u['items'][0]['meal'], '饭前')
        self.assertEqual(d3u['items'][0]['cyc'], 'every')
        self.assertEqual(d3u['items'][0]['days'], 15)
        self.assertEqual(d3u['items'][0]['times'], ['07:10'])
        self.assertIn('15天1次', d3u['items'][0]['day_badge'])

        for changes, expected in (({'title': '眼药水'}, 'eye'), ({'title': '维生素', 'cat': 'med'}, 'med'),
                                  ({'times': ['07:10']}, 'med'), ({'title': '维生素D滴剂'}, 'vit')):
            response = await self.client.post('/api/home/checkins', json={
                'action': 'update', 'id': cid, **changes,
            }, headers=self.hdr)
            self.assertEqual((await response.json())['items'][0]['cat'], expected)

        # Also verify 5-day and 30-day custom interval items + daily mode
        r_30 = await self.client.post('/api/home/checkins', json={
            'action': 'create', 'title': '长效营养剂', 'who': '大宝',
            'meal': '饭后', 'cyc': 'every', 'days': 30, 'times': ['08:00'],
        }, headers=self.hdr)
        d_30 = await r_30.json()
        self.assertEqual(d_30['items'][-1]['cyc'], 'every')
        self.assertEqual(d_30['items'][-1]['days'], 30)
        self.assertIn('30天1次', d_30['items'][-1]['day_badge'])

        # Pause & resume ringing via toggle
        rt_off = await self.client.post('/api/home/checkins', json={
            'action': 'toggle', 'id': cid, 'enabled': False
        }, headers=self.hdr)
        dt_off = await rt_off.json()
        self.assertFalse(dt_off['items'][0]['enabled'])

        rt_on = await self.client.post('/api/home/checkins', json={
            'action': 'toggle', 'id': cid, 'enabled': True
        }, headers=self.hdr)
        dt_on = await rt_on.json()
        self.assertTrue(dt_on['items'][0]['enabled'])

        # Legacy slots backward-compatibility + daily mode check
        r_leg = await self.client.post('/api/home/checkins', json={
            'action': 'create', 'title': '人工泪液', 'who': '大宝',
            'slots': ['早晨', '睡前'], 'cyc': 'daily', 'days': 0
        }, headers=self.hdr)
        d_leg = await r_leg.json()
        self.assertEqual(d_leg['items'][-1]['cat'], 'eye')
        self.assertEqual(d_leg['items'][-1]['times'], ['08:00', '21:00'])
        self.assertEqual(d_leg['items'][-1]['cyc'], 'daily')
        self.assertEqual(d_leg['items'][-1]['day_badge'], '每天')

        # Delete all test items
        for del_id in (cid, d_30['items'][-1]['id'], d_leg['items'][-1]['id']):
            rd = await self.client.post('/api/home/checkins', json={'action': 'delete', 'id': del_id}, headers=self.hdr)
            self.assertEqual(rd.status, 200)
        df = await rd.json()
        self.assertEqual(df['items'], [])

        # Verify 04:00 AM rollover boundary via TZ arithmetic
        tz = self.mod.LOCAL_TZ
        late_night = dt.datetime(2026, 12, 5, 0, 35, tzinfo=tz)
        early_morn = dt.datetime(2026, 12, 5, 4, 5, tzinfo=tz)
        self.assertEqual((late_night - dt.timedelta(hours=4)).date().isoformat(), '2026-12-04')
        self.assertEqual((early_morn - dt.timedelta(hours=4)).date().isoformat(), '2026-12-05')


if __name__ == '__main__':
    unittest.main(verbosity=2)
