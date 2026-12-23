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

    async def test_eight_watch_entries_persist_and_ninth_is_rejected(self):
        codes = list(self.m.CATALOG)[:9]
        b = self.board
        self.assertEqual(b.admin()['watch_limit'], 8)
        await b.save(dict(rev=0, watch=codes[:8], primary=codes[7]))
        with self.assertRaisesRegex(ValueError, '1 至 8'):
            await b.save(dict(rev=1, watch=codes))
        self.assertEqual(b.rev, 1)
        restored = self.m.Board(None, self.dir, b.write, b.local_tz)
        self.assertEqual(restored.public()['primary'], codes[7])
        self.assertEqual([item['code'] for item in restored.items()], codes[:8])
        await restored.save(dict(rev=1, watch=codes[:6]))
        self.assertEqual(restored.public()['watch'], codes[:6])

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
        b.series[(self.a.code, 'day')] = (time.monotonic()+600, [], 'qq', False)
        b.resolve = AsyncMock(return_value={self.a.code: self.quote(self.a)})
        await b.refresh()
        self.assertFalse(b.series)

    def test_sina_regular_trade_not_premarket_update(self):
        a = self.m.asset('usAAPL')
        fields = [''] * 27
        fields[0], fields[1], fields[3] = 'Apple', '121.1', '2026-01-02 19:40:15'
        fields[6], fields[7], fields[26] = '123', '118', '120.1'

        def parse(regular):
            fields[25] = regular
            payload = 'var hq_str_gb_aapl="' + ','.join(fields) + '";'
            return self.m.parse_batch('sina', payload, [a])

        with patch.object(self.m.time, 'time', return_value=self.m.stamp(fields[3], self.m.CN)):
            result = parse('Dec 31 04:00PM EST')[a.code]
            self.assertEqual(result['ts'], self.m.stamp('2025-12-31 16:00', self.m.US))
            self.assertEqual(parse(''), {})
            self.assertEqual(parse('Jan 02 04:00PM EST'), {})
        fields[3] = '2026-07-02 04:04:00'
        with patch.object(self.m.time, 'time', return_value=self.m.stamp(fields[3], self.m.CN)):
            result = parse('Jul 1 04:00PM EDT')[a.code]
            self.assertEqual(result['ts'], self.m.stamp('2026-07-01 20:00', self.m.UTC))

    def test_tencent_rejects_inconsistent_identity(self):
        tick = dt.datetime.now(self.m.CN).strftime('%Y%m%d%H%M%S')
        value = ['1', 'other', '000300', '42', '40'] + ['']*25 + [tick, '2', '5', '44', '39']
        payload = 'v_sh000001="' + '~'.join(value) + '";'
        self.assertEqual(self.m.parse_batch('qq', payload, [self.a]), {})
        self.assertNotIn('sina', self.m.sources(self.m.asset('usIXIC'), 'auto'))

    async def test_us_index_needs_no_equity_suffix(self):
        a = self.m.asset('us.IXIC')
        self.board.bulk = AsyncMock(side_effect=AssertionError('unneeded snapshot'))
        d = dt.datetime.now(self.m.US).date()
        bars = [[(d-dt.timedelta(days=i)).isoformat(), 40, 41, 42, 39] for i in (1, 0)]
        self.board.fetch = AsyncMock(return_value=json.dumps({'data': {a.code: {'day': bars}}}))
        self.assertEqual((await self.board.candles('qq', a, False))[-1][1], 41)
        self.assertIn('param=us.IXIC,', self.board.fetch.await_args.args[1])

    def test_yahoo_fx_alias_is_specific(self):
        def payload(symbol):
            obj = dict(meta=dict(symbol=symbol), timestamp=[self.now-360, self.now-60],
                       indicators=dict(quote=[dict(close=[7, 7.2], high=[8, 8], low=[6, 6])]))
            return json.dumps({'chart': {'result': [obj]}})
        for name in ('USDCNY=X', 'CNY=X'):
            self.assertEqual(len(self.m.clean_points('yahoo', self.m.asset('USDCNY'), payload(name), True)), 2)
        with self.assertRaises(ValueError):
            self.m.clean_points('yahoo', self.m.asset('JPYCNY'), payload('USDCNY=X'), True)

    def test_lunch_break_does_not_trigger_false_stale_quotes(self):
        for code, end in [('sh000001', '11:30'), ('hkHSI', '12:00'), ('AU9999', '11:30')]:
            a = self.m.asset(code)
            q = dict(self.quote(a), ts=self.m.stamp('2026-12-23 '+end, self.m.CN))
            self.assertFalse(self.m.stale(a, q, self.m.stamp('2026-12-23 12:45', self.m.CN)))
            self.assertTrue(self.m.stale(a, q, self.m.stamp('2026-12-23 14:00', self.m.CN)))

    def test_gold_session_rollover(self):
        a = self.m.asset('AU9999')
        info = dict(heyue='Au99.99', times=['20:00', '00:15', '09:15'],
                    data=['810', '811', '812'], delaystr='2026年12月21日 09:30:00')
        rows = list(self.m.series('sge', a, json.dumps(info), True))
        self.assertEqual([r[0] for r in rows], ['2026-12-18 20:00', '2026-12-19 00:15', '2026-12-21 09:15'])
        info['delaystr'] = '2026年12月21日 20:30:00'
        self.assertEqual(len(list(self.m.series('sge', a, json.dumps(info), True))), 1)

    async def test_exchange_close_then_night_trade(self):
        b, a = self.board, self.m.asset('AU9999')
        b.cfg = self.m.settings(dict(watch=[a.code]))

        def row(src, clock, kind='行情'):
            return {a.code: dict(self.quote(a), source=src, kind=kind,
                                 ts=self.m.stamp('2026-12-23 '+clock, self.m.CN))}

        b.bulk = AsyncMock(return_value=row('sina', '15:29'))
        b.single = AsyncMock(return_value=row('sge', '00:00', '日线'))
        for clock, src in [('15:29', 'sina'), ('15:31', 'sge'), ('20:01', 'sina')]:
            if clock == '20:01':
                b.bulk.return_value = row('sina', '20:01')
            with patch.object(self.m.time, 'time', return_value=self.m.stamp('2026-12-23 '+clock, self.m.CN)):
                await b.refresh()
                self.assertEqual(b.items()[0]['source'], src)

    async def test_spot_fallback_never_fabricates_reference(self):
        b, a = self.board, self.m.asset('XAU')
        payload = dict(symbol='XAU', currency='USD', price=3254.22,
                       updatedAt=dt.datetime.now(self.m.UTC).isoformat())
        b.fetch = AsyncMock(return_value=json.dumps(payload))
        quote = (await b.single('goldapi', a))[a.code]
        self.assertEqual(quote['kind'], '仅现价')
        for key in ('prev', 'high', 'low'):
            self.assertIsNone(quote[key])
        for bad in (dict(symbol='XAG'), dict(currency='CNY'), dict(price='NaN'), dict(updatedAt='2001-01-01')):
            b.fetch.return_value = json.dumps(dict(payload, **bad))
            self.assertFalse(await b.single('goldapi', a))

    async def test_crypto_time_and_utc_gaps(self):
        b, a = self.board, self.m.asset('BTC')
        today = dt.datetime.now(self.m.UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        bars = [[int(today.timestamp())-i*86400, 38, 45, 40, 42-i, 1] for i in (0, 1, 2)]
        tick = dict(price='43.2', time=dt.datetime.now(self.m.UTC).isoformat())
        b.fetch = AsyncMock(side_effect=[json.dumps(bars), json.dumps(tick)])
        q = (await b.single('coinbase', a))[a.code]
        self.assertEqual((q['kind'], q['price'], q['prev']), ('快照', 43.2, 41))
        b.fetch = AsyncMock(side_effect=[json.dumps(bars), json.dumps(dict(tick, time='2001-01-01T00:00Z'))])
        self.assertEqual((await b.single('coinbase', a))[a.code]['kind'], '日线')
        b.fetch = AsyncMock(return_value=json.dumps(bars[::2]))
        self.assertFalse(await b.single('coinbase', a))

    async def test_older_backup_never_replaces_new_tick(self):
        b, a = self.board, self.a
        b.cfg = self.m.settings(dict(watch=[a.code]))
        b.quotes[a.code] = self.quote(a)
        older = dict(self.quote(a, 40), source='sina', ts=self.now-60)
        b.bulk = AsyncMock(side_effect=[{}, {a.code: older}])
        b.single = AsyncMock(return_value={})
        await b.refresh()
        self.assertEqual((b.items()[0]['price'], b.items()[0]['status']), (42, '缓存'))
        b.expiry.clear()
        b.bulk = AsyncMock(return_value={a.code: self.quote(a, 43)})
        await b.refresh()
        self.assertFalse(b.items()[0].get('cached'))
        self.assertEqual(b.items()[0]['price'], 43)

    async def test_stale_close_and_rollback_to_primary(self):
        b, a = self.board, self.a
        b.cfg = self.m.settings(dict(watch=[a.code]))
        old = dict(self.quote(a, 40), ts=self.now-6*86400)
        b.bulk = AsyncMock(side_effect=[{a.code: old}, {a.code: dict(self.quote(a), source='sina')},
                                        {a.code: self.quote(a, 43)}])
        await b.refresh()
        self.assertTrue(b.items()[0]['fallback'])
        self.assertEqual(b.items()[0]['source'], 'sina')
        b.expiry.clear()
        await b.refresh()
        self.assertFalse(b.items()[0]['fallback'])
        self.assertEqual(b.items()[0]['source'], 'qq')

    async def test_timeout_and_invalid_response_are_isolated(self):
        b = self.board
        gold = self.m.asset('XAU')
        async def fetch(src, group, assets):
            if src == 'sina':
                await asyncio.sleep(5)
            return {self.a.code: self.quote(self.a)}
        b.bulk = fetch
        with patch.object(self.m, 'REQUEST_BUDGET', .12):
            found = await asyncio.wait_for(b.resolve([self.a, gold]), 1)
        self.assertEqual(list(found), [self.a.code])
        b.bulk = AsyncMock(side_effect=[OSError(), {self.a.code: dict(self.quote(self.a), source='sina')}])
        self.assertEqual((await b.resolve([self.a]))[self.a.code]['source'], 'sina')

    async def test_cooldown_does_not_block_quote_service(self):
        b = self.board
        class Transport:
            def request(self, *args, **kw):
                raise asyncio.TimeoutError
        b.http = Transport()
        with self.assertRaises(ValueError):
            await b.fetch('qq', 'https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=sh000001')
        self.assertIn('web.ifzq.gtimg.cn', b.cooldown)
        self.assertNotIn('qt.gtimg.cn', b.cooldown)
        self.assertNotIn('qq', b.cooldown)

    async def test_quote_recovery_refreshes_chart_without_discarding_fallback(self):
        b, a = self.board, self.a
        b.cfg = self.m.settings(dict(watch=[a.code]))
        b.resolve = AsyncMock(return_value={a.code: dict(self.quote(a), source='sina')})
        await b.refresh()
        d = dt.datetime.now(a.local).date().isoformat()
        bars = [(d+' 09:30', 41, 41, 41), (d+' 09:31', 42, 42, 42)]
        b.series[a.code, 'day'] = (time.monotonic()+120, bars, 'sina', False)
        b.expiry.clear()
        b.resolve.return_value = {a.code: self.quote(a, 43)}
        await b.refresh()
        b.candles = AsyncMock(side_effect=ValueError)
        cached = await b.chart(a.code, 'day')
        self.assertTrue(cached['cached'])
        self.assertEqual(cached['source'], 'sina')
        self.assertGreater(b.candles.await_count, 0)

    async def test_history_periods_reuse_success_not_failure(self):
        b = self.board
        d = dt.date.today()
        bars = [((d-dt.timedelta(days=i)).isoformat(), 42, 44, 40) for i in reversed(range(36))]
        b.candles = AsyncMock(return_value=bars[-6:])
        self.assertIsNone(await b.chart(self.a.code, '1mo'))
        self.assertEqual(len((await b.chart(self.a.code, '5d'))['points']), 5)
        b.reset()
        b.candles = AsyncMock(side_effect=[bars[-6:], bars[-6:], bars])
        self.assertEqual(len((await b.chart(self.a.code, '5d'))['points']), 5)
        self.assertEqual((await b.chart(self.a.code, '1mo'))['source'], 'sina')

    async def test_late_chart_does_not_publish_after_save(self):
        b = self.board
        async def change(*args):
            await b.save(dict(rev=0, watch=['XAG']))
            return [('2026-12-22 12:10', 42, 43, 39), ('2026-12-22 12:11', 41, 43, 39)]
        b.candles = change
        self.assertIsNone(await b.chart(self.a.code, 'day'))
        self.assertFalse(b.series)

    def test_watchlist_refresh_and_orientation(self):
        runner = load('market_display_js', Path(__file__).with_name('test_r46_screensaver_claude_20261210.py'))
        html = ROOT / 'home/web/market.html'
        if not html.is_file():
            html = Path('/usr/local/share/thinksmart-home/market.html')
        src = html.read_text(encoding='utf-8')
        # Run the actual list and rotation handlers. Simulate two pending chart
        # requests so we can also check the concurrency limit synchronously.
        js = """
        let selected='one', period='day', offline=false, history=null;
        let innerWidth=800, innerHeight=1280, resize, requests=[], pressed='';
        const active=()=>true, fmt=String, pct=String, trend=()=>'', status=()=>'', graph=()=>{};
        const select=c=>{pressed=c}, scheduleRotation=()=>{};
        const requestAnimationFrame=f=>f(), cancelAnimationFrame=()=>{};
        const addEventListener=(e,f)=>{if(e==='resize')resize=f};
        const minis=new Map(), pendingCharts=new Map();
        const getChart=c=>{requests.push(c);return new Promise(()=>{})};
        const feed={items:['one','two','three','four'].map(code=>({code,price:21,prev:20}))};
        const children=[], list={appendChild:el=>children.push(el)}, $=()=>list;
        const element=()=>({setAttribute(){},replaceChildren(){},querySelector:()=>element()});
        const document={createElement:element};
        """
        js += src[src.index('const rows=new Map()'):src.index('function graph()')]
        js += src[src.index('let nextMinis='):src.index('async function update()')]
        js += src[src.index('let resized;'):src.rindex('if(!saver&&parent!==window)')]
        js += """
        renderList();
        const down=children[1];
        feed.items[1].price=24;
        renderList();
        down.onclick();
        sparklines();
        const vertical=requests.length;
        innerWidth=1280;innerHeight=800;resize();resize();
        const horizontal=requests.length;
        innerWidth=800;innerHeight=1280;resize();
        var __out=JSON.stringify([children.length,children[1]===down,pressed,vertical,horizontal,requests.length]);
        """
        result = runner.run_js(js)
        if result is None:
            self.skipTest('JavaScriptCore unavailable')
        self.assertEqual(result, [4, True, 'two', 0, 2, 2])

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
