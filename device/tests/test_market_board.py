"""Isolated contract tests. No network or live device state needed."""
from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'system/bin' if (ROOT / 'system/bin').is_dir() else Path('/usr/local/bin')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: module}):
        spec.loader.exec_module(module)
    return module


class Market(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.m = load('thinksmart_market', BIN / 'thinksmart_market.py')
        self.board = self.m.Board(None, self.dir, lambda p, obj: p.write_text(json.dumps(obj)), lambda: self.m.CN)
        self.a = self.m.asset('sh000001')
        self.now = int(time.time())

    def quote(self, a, price=42):
        return self.m.snapshot(a, 'qq', (price, 40, 44, 39), self.now)

    def test_inputs(self):
        self.assertEqual(self.board.public()['watch'], list(self.m.DEFAULTS))
        for bad in ([], ['usAAPL']*2, ['usABC&fields=1'], ['../etc'], [True], [''], ['hkHSI\n'], list(self.m.CATALOG)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.m.settings(dict(watch=bad))
        for arg in (dict(source='bad'), dict(source='ths'), dict(key='key\ninjection'),
                    dict(primary='usBAD'), dict(rotate=True), dict(refresh=0), dict(color='bad')):
            with self.assertRaises(ValueError):
                self.m.settings(arg)
        for c in ('sz000333', 'sh600036', 'hk01234', 'usMSFT'):
            self.assertTrue(self.m.asset(c).stock)

    async def test_revision_and_secrets(self):
        b = self.board
        secret = 'placeholder-only'
        await b.save(dict(rev=0, key=secret, source='ths', watch=['sh600519'], rotate=60))
        self.assertNotIn(secret, json.dumps(b.admin()))
        self.assertTrue(b.admin()['key_saved'])
        with self.assertRaises(ValueError):
            await b.save(dict(rev=0,watch=['sh600519']))
        self.assertEqual(b.cfg['rotate'], 60)
        await b.save(dict(rev=1, watch=['sh600519'], key=''))
        self.assertEqual(b.cfg['key'], secret)
        await b.save(dict(rev=2, watch=['sh600519'], forget=True))
        self.assertFalse(b.admin()['key_saved'])
        b.write = lambda *x: (_ for _ in ()).throw(OSError())
        with self.assertRaises(OSError):
            await b.save(dict(rev=3, watch=['sh600519'], rotate=15))
        self.assertEqual(b.rev, 3)
        self.assertEqual(b.cfg['rotate'], 0)

    async def test_unexpected_settings_do_not_reset_the_watchlist(self):
        b=self.board
        for v in ({'rev':0}, {'rev':False, 'watch':['XAU']}, {'rev':0,'watch':['XAU'],'action':'other'}):
            with self.assertRaises(ValueError):
                await b.save(v)
        self.assertEqual(b.rev,0)
        self.assertEqual(b.public()['watch'], list(self.m.DEFAULTS))

    def test_time_and_numbers(self):
        for bad in [0, 'NaN', 'inf', -1, True, 50]:
            with self.assertRaises(ValueError):
                self.quote(self.a, bad)
        for ts in (self.now+1000, self.now-12*86400):
            with self.assertRaises(ValueError):
                self.m.snapshot(self.a, 'sina', (10, 10, 11, 9), ts)
        winter = self.m.stamp('2025-01-02 16:00', self.m.US)
        summer = self.m.stamp('2025-07-02 16:00', self.m.US)
        self.assertEqual([dt.datetime.fromtimestamp(v, self.m.UTC).hour for v in (winter, summer)], [21, 20])

    def test_batch_partial(self):
        tick = dt.datetime.now(self.m.CN).strftime('%Y%m%d%H%M%S')
        row = ['1','测试','000001','50','51']+['']*25+[tick,'-1','-1.96','52','49']
        raw = 'v_hkHSI="~";v_sh000001="'+'~'.join(row)+'";'
        parsed = self.m.parse_batch('qq', raw, [self.a, self.m.asset('hkHSI')])
        self.assertEqual(set(parsed), {self.a.code})
        self.assertEqual(parsed[self.a.code]['price'], 50)

    def test_hithink_matches_code_not_position(self):
        one = dict(thscode='000001.SH', last_price=12, prev_price=11, high_price=13, low_price=10)
        data = dict(code=0, data={'timestamp': self.now*1000, 'item':[dict(one, thscode='000001.SZ',last_price=10),one]})
        rows = self.m.parse_batch('ths', json.dumps(data), [self.a, self.m.asset('sz000001')])
        self.assertEqual(rows['sh000001']['price'],12)
        self.assertEqual(rows['sz000001']['price'],10)
        self.assertEqual(self.m.parse_batch('ths', json.dumps(dict(data,code=4001)), [self.a]),{})
        self.assertNotIn('ths', self.m.sources(self.m.asset('hkHSI'),'ths'))
        self.assertNotIn('ths', self.m.sources(self.a,'auto'))

    async def test_partial_failover(self):
        b = self.board
        async def bulk(src, group, assets):
            if src=='qq':
                return {self.a.code:self.quote(self.a)}
            self.assertEqual([a.code for a in assets],['hkHSI'])
            return {'hkHSI':dict(self.quote(assets[0]), source=src)}
        b.bulk=bulk
        data=await b.resolve([self.a, self.m.asset('hkHSI')])
        self.assertEqual([q['source'] for q in data.values()],['qq','sina'])

    async def test_refresh_cache_coalesces(self):
        b = self.board
        b.resolve = AsyncMock(return_value={self.a.code:self.quote(self.a)})
        await asyncio.gather(*[b.refresh() for _ in range(5)])
        self.assertEqual(b.resolve.await_count,1)
        b.expiry.clear()
        b.resolve.return_value={}
        await b.refresh()
        self.assertEqual(b.items()[0]['status'],'缓存')
        self.assertNotIn('price',b.items()[1])

    async def test_late_refresh_cannot_restore_old_watchlist(self):
        b=self.board
        async def delayed(_):
            await b.save(dict(rev=0,watch=['usAAPL']))
            return {self.a.code:self.quote(self.a)}
        b.resolve=delayed
        await b.refresh()
        self.assertFalse(b.quotes)
        self.assertEqual(b.items()[0]['code'],'usAAPL')

    async def test_chart_boundaries(self):
        b=self.board
        today=dt.date.today()
        days=[((today-dt.timedelta(days=35-i)).isoformat(),100+i,102+i,99+i) for i in range(36)]
        b.candles=AsyncMock(return_value=days)
        short=await b.chart('sh000001','5d')
        self.assertEqual([short[k] for k in ('base','high','low')],[130,137,130])
        self.assertEqual(len(short['points']),5)
        self.assertGreater(len((await b.chart('sh000001','1mo'))['points']),25)
        self.assertEqual(b.candles.await_count,1)
        for pair in [('usAAPL','day'), ('sh000001','4m')]:
            with self.assertRaises(ValueError):
                await b.chart(*pair)

    async def test_chart_fallback(self):
        b=self.board
        b.candles=AsyncMock(side_effect=[ValueError(),[('2026-05-18 09:30',1,1,1),('2026-05-18 09:31',2,2,2)]])
        chart=await b.chart(self.a.code,'day')
        self.assertEqual(chart['source'],'sina')
        self.assertFalse(chart['cached'])

    def test_history_checks_identity(self):
        j = json.dumps({'data':{'market':100,'code':'OTHER','klines':['2026-01-02,1,1,1,1']}})
        with self.assertRaises(ValueError):
            self.m.clean_points('east',self.a,j,False)
        self.assertNotIn('yahoo',self.m.sources(self.m.asset('XAU'),'yahoo'))

    async def test_yahoo_gaps_do_not_change_previous_close(self):
        a = self.m.asset('hkHSI')
        stamps = [self.now - 86400*i for i in reversed(range(6))]
        q = dict(close=[11, 12, 13, 14, None, None], high=[18]*6, low=[9]*6)
        obj = dict(meta=dict(symbol=a.yahoo, regularMarketTime=stamps[-1], regularMarketPrice=16),
                   timestamp=stamps, indicators=dict(quote=[q]))
        raw = json.dumps({'chart': {'result': [obj]}})
        data = self.m.clean_points('yahoo', a, raw, False)
        self.assertIsNone(data[-2][1])
        self.assertEqual(data[-1][1], 16)
        chart = self.m.summarize(data, '5d', 'yahoo', False)
        self.assertEqual((chart['base'], chart['missing']), (11, 1))
        self.board.fetch = AsyncMock(return_value=raw)
        self.assertEqual(await self.board.single('yahoo', a), {})

    def test_gold_day_night_and_contract(self):
        a = self.m.asset('AU9999')
        payload = dict(heyue='Au99.99', times=['20:00', '23:10', '00:15', '09:00', '15:00'],
                       data=['800', '801', '802', '803', '-'], delaystr='2026年12月23日 09:15:00')
        points = list(self.m.series('sge', a, json.dumps(payload), True))
        self.assertEqual([r[0] for r in points], [
            '2026-12-22 20:00', '2026-12-22 23:10', '2026-12-23 00:15', '2026-12-23 09:00'])
        with self.assertRaises(ValueError):
            list(self.m.series('sge', a, json.dumps(dict(payload, heyue='Ag99.99')), True))
        day = {'time': [['2026-12-22', 801, 800, 792, 805]]}
        self.assertEqual(list(self.m.series('sge', a, json.dumps(day), False)),
                         [('2026-12-22', 800, 805, 792)])

    async def test_us_chart_without_tencent(self):
        b = self.board
        a = self.m.asset('us.IXIC')
        self.assertEqual(a.yahoo, '^IXIC')
        self.assertIn('yahoo', self.m.sources(self.m.asset('hkHSI'), 'auto', True))
        b.fetch = AsyncMock(return_value='var m=("09:30,0,0,41;09:31,0,0,42");')
        q = dict(self.quote(a), source='sina', kind='快照', ts=self.m.stamp('2026-12-22 16:01', self.m.US))
        b.quotes[a.code] = q
        self.assertEqual((await b.candles('sina', a, True))[-1][0], '2026-12-22 09:31')
        q['ts'] = self.m.stamp('2026-12-23 07:00', self.m.US)
        with self.assertRaises(ValueError):
            await b.candles('sina', a, True)

    async def test_new_trading_day_invalidates_previous_chart(self):
        b = self.board
        b.cfg = self.m.settings(dict(watch=[self.a.code]))
        b.quotes[self.a.code] = dict(self.quote(self.a), ts=self.now-86400)
        b.series[(self.a.code, True)] = (time.monotonic()+600, [], 'qq', False)
        b.resolve = AsyncMock(return_value={self.a.code: self.quote(self.a)})
        await b.refresh()
        self.assertFalse(b.series)

    async def test_home_api(self):
        if not (ROOT / 'home').exists():
            self.skipTest('requires source tree')
        flags=self.dir/'flags.json'
        flags.write_text('{"plugins":{"market":false}}')
        env={'STATE_DIRECTORY':str(self.dir),'HOME_SHARE':str(ROOT/'home/web'),'THINKSMART_PLUGINS_FILE':str(flags)}
        with patch.dict(os.environ,env), patch.dict(sys.modules,{'thinksmart_market':self.m}), patch.object(sys,'path',[str(BIN),*sys.path]):
            home=load('board_test_home', ROOT/'home/thinksmart-home.py')
            app=home.make_app()
            app.cleanup_ctx.clear()
            app[home.SESSION]=None
            headers={'Host':'127.0.0.1:8095'}
            internal=dict(headers, **{'X-TS-Internal':'1'})
            path='/api/home/market'
            config=path+'/settings'
            async with TestClient(TestServer(app)) as cli:
                self.assertEqual((await cli.get('/market',headers=headers)).status,200)
                self.assertEqual((await cli.get(path,headers=headers)).status,503)
                self.assertEqual((await cli.get(config,headers=headers)).status,403)
                self.assertEqual((await cli.post(config,json={},headers=dict(internal, Origin='http://127.0.0.1:8095'))).status,403)
                r=await cli.post(config,json={'rev':0,'key':'placeholder-only','watch':['usMSFT']},headers=internal)
                self.assertEqual(r.status,200)
                self.assertNotIn('placeholder-only',await r.text())
                self.assertEqual((self.dir/'market.json').stat().st_mode&0o777,0o600)
                self.assertEqual((await cli.post(config,json={'rev':0},headers=internal)).status,400)
                with patch.object(home._ts_plugins,'is_plugin_enabled',return_value=True),patch.object(self.m.Board,'refresh',AsyncMock()):
                    res=await (await cli.get(path,headers=headers)).json()
                    self.assertEqual(res['items'][0]['code'],'usMSFT')
                    self.assertNotIn('key',res['config'])
                    self.assertEqual((await cli.get(path+'/chart?code=usAAPL&period=day',headers=headers)).status,400)
