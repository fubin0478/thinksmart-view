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
        for bad in ([], ['usAAPL']*2, ['usABC&fields=1'], ['../etc'], [True], [''], ['hkHSI\n'], ['nf_missing']):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.m.settings(dict(watch=bad))
        for arg in (dict(source='bad'), dict(source='ths'), dict(key='key\ninjection'),
                    dict(primary='usBAD'), dict(rotate=True), dict(refresh=2), dict(refresh=False), dict(color='bad')):
            with self.assertRaises(ValueError):
                self.m.settings(arg)
        for c in ('sz000333', 'sh600036', 'hk01234', 'usMSFT'):
            self.assertTrue(self.m.asset(c).stock)

    async def test_scrollable_list_persisted_without_losing_primary(self):
        codes = [f'sh600{i:03}' for i in range(65)]
        b = self.board
        self.assertEqual(b.admin()['watch_limit'], 64)
        await b.save(dict(rev=0, watch=codes[:64], primary=codes[63], refresh=3))
        with self.assertRaisesRegex(ValueError, '1 至 64'):
            await b.save(dict(rev=1, watch=codes))
        self.assertEqual(b.rev, 1)
        restored = self.m.Board(None, self.dir, b.write, b.local_tz)
        self.assertEqual(restored.public()['primary'], codes[63])
        self.assertEqual(restored.public()['refresh'], 3)
        self.assertEqual([item['code'] for item in restored.items()], codes[:64])
        await restored.save(dict(rev=1, watch=codes[:8]))
        self.assertEqual(restored.public()['watch'], codes[:8])

    async def test_batched_list_and_short_poll_do_not_repeat_early(self):
        b, m = self.board, self.m
        b.cfg = m.settings(dict(watch=[f'sh600{i:03}' for i in range(64)]))
        batches = []

        async def bulk(src, group, assets):
            batches.append(len(assets))
            return {a.code: self.quote(a) for a in assets}

        b.bulk = bulk
        with patch.object(b, 'state', return_value=(True, False)), patch.object(b, 'lagging', return_value=False):
            before = time.monotonic()
            await asyncio.gather(b.refresh(), b.refresh())
            await b.refresh()
            self.assertEqual(batches, [32, 32])
            self.assertEqual(len(set(b.expiry.values())), 1)
            self.assertGreaterEqual(min(b.expiry.values()), before+3)
            self.assertEqual(len(b.quotes), 64)

    def test_overseas_quote_clock_and_identity(self):
        m = self.m
        a = m.asset('jpNKY')
        t = dt.datetime(2026, 12, 23, 14, 30, tzinfo=m.CN)
        with patch.object(m.time, 'time', return_value=t.timestamp()):
            raw = 'var hq_str_b_NKY="日经225指数,60196.41,-817.19,-1.34,,,2026-12-23,14:30:00,60842.49,61013.60,60903.52,60182.46";'
            r = m.parse_batch('sina', raw, [a,m.asset('krKOSPI')])
            self.assertEqual(list(r), ['jpNKY'])
            self.assertEqual((r[a.code]['prev'], r[a.code]['ts']), (61013.6, t.timestamp()))
            self.assertFalse(m.parse_batch('sina', raw.replace('-817.19','+100'), [a]))
        self.assertFalse(m.trading(a, t.replace(hour=11, minute=0).timestamp()))
        self.assertTrue(m.trading(m.asset('krKOSPI'), t.replace(hour=11, minute=0).timestamp()))
        self.assertIn('krKOSPI',m.OVERVIEW)
        self.assertIn('jpNKY',m.OVERVIEW)
        self.assertNotIn('qq',m.sources(a,'auto'))

    def test_continuous_contracts_use_settlement_and_separate_sessions(self):
        m = self.m
        iron, oil, au = [m.asset(c) for c in ('nf_I0','hf_CL','nf_AU0')]
        fri = dt.datetime(2026, 12, 25, 22, 30, tzinfo=m.CN)
        with patch.object(m.time, 'time', return_value=fri.timestamp()):
            raw = ('var hq_str_nf_I0="铁矿石连续,223000,624.5,627,617,0,617,618,617.5,0,622.5,1,1,620000,8745,连,铁矿石,2026-12-25";'
                   'var hq_str_hf_CL="81.25,,81.2,81.3,84.49,81.09,22:29:59,84.34,84.38,0,5,3,2026-12-25,纽约原油,0";')
            r = m.parse_batch('sina', raw, [iron,oil,au])
            self.assertEqual(set(r), {iron.code, oil.code})
            self.assertEqual([r[iron.code][k] for k in ('price','prev','basis','unit')], [617.5,622.5,'昨结','元/吨'])
            self.assertEqual(r[iron.code]['more']['contracts'],8745)
            self.assertEqual([r[oil.code][k] for k in ('price','prev','basis')], [81.25,84.34,'前值'])
            self.assertEqual(m.parse_batch('qq',raw.replace('var hq_str_', 'v_'),[oil])[oil.code]['price'],81.25)
        self.assertTrue(m.trading(iron,fri.timestamp()))
        sat = fri+dt.timedelta(hours=2)
        self.assertTrue(m.trading(au,sat.timestamp()))
        self.assertFalse(m.trading(iron,sat.timestamp()))
        self.assertEqual(m.session_day(au,sat.timestamp()),dt.date(2026,12,28))
        self.assertEqual(m.session_day(iron,fri.timestamp()),dt.date(2026,12,28))
        self.assertNotIn('goldapi', m.sources(au,'auto'))
        self.assertIn('symbol=I0&',m.history_url('sina',iron,True))
        self.assertIn('symbol=CL',m.bars_url('sina',oil,'k'))

    def test_five_sessions_do_not_split_overnight_futures_at_midnight(self):
        m = self.m
        today = dt.datetime.now(m.CN).date()
        dates = sorted(day for day in (today-dt.timedelta(days=i) for i in range(1, 12)) if day.weekday()<5)
        ticks = []
        for day in dates[-5:]:
            evening = day-dt.timedelta(days=3 if day.weekday()==0 else 1)
            for d, t in ((evening, '21:10'), (evening+dt.timedelta(days=1),'00:10'), (day,'10:00')):
                ticks.append((str(d)+' '+t, 15., 16., 14., 4.))
        with patch.object(m, 'series', return_value=ticks):
            data = m.clean_points('sina', m.asset('nf_AU0'), '', '5d')
        points = m.summarize(data, '5m', 'sina', False)['points']
        self.assertEqual([p[3] for p in points], [str(day) for day in dates[-5:] for _ in range(3)])
        self.assertTrue(all(p[2]==4 for p in points))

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
        b, asked = self.board, []
        b.cfg = self.m.settings(dict(watch=[self.a.code, 'hkHSI']))
        async def bulk(src, group, assets):
            asked.append((src, [a.code for a in assets]))
            return {a.code: dict(self.quote(a), source=src) for a in assets if (src == 'qq') == (a.code == self.a.code)}
        b.bulk = bulk
        await b.refresh()
        self.assertEqual([(q['source'], q['fallback']) for q in b.items()], [('qq', False), ('sina', True)])
        # One request for everything the first source knows, and only the missing one goes on to the next.
        self.assertEqual(asked, [('qq', [self.a.code, 'hkHSI']), ('sina', ['hkHSI'])])

    async def test_refresh_cache_coalesces(self):
        b = self.board
        b.cfg = self.m.settings(dict(watch=[self.a.code, 'hkHSI']))
        async def bulk(src, group, assets):
            await asyncio.sleep(.01)
            return {self.a.code: self.quote(self.a)} if src == 'qq' else {}
        b.bulk = AsyncMock(side_effect=bulk)
        b.single = AsyncMock(return_value={})
        await asyncio.gather(*[b.refresh() for _ in range(5)])
        self.assertEqual([c.args[0] for c in b.bulk.await_args_list], ['qq', 'sina', 'east'])
        b.expiry.clear()
        b.bulk = AsyncMock(return_value={})
        await b.refresh()
        self.assertEqual(b.items()[0]['status'],'缓存')
        self.assertNotIn('price',b.items()[1])

    async def test_late_refresh_cannot_restore_old_watchlist(self):
        b=self.board
        async def delayed(a):
            if b.rev == 0:
                await b.save(dict(rev=0,watch=['usAAPL']))
            return self.quote(a)
        b.cfg = self.m.settings(dict(watch=[self.a.code]))
        b.quote=delayed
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
        b.quote = AsyncMock(return_value=self.quote(self.a))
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
        # The daily bars are good for two minutes, the last trade is asked for every time.
        b.fetch = AsyncMock(return_value=json.dumps(dict(tick, price='47')))
        q = (await b.single('coinbase', a))[a.code]
        self.assertEqual((q['price'], q['high'], q['prev'], b.fetch.await_count), (47, 47, 41, 1))
        b.daily.clear()
        b.fetch = AsyncMock(side_effect=[json.dumps(bars), json.dumps(dict(tick, time='2001-01-01T00:00Z'))])
        self.assertEqual((await b.single('coinbase', a))[a.code]['kind'], '日线')
        b.daily.clear()
        b.fetch = AsyncMock(return_value=json.dumps(bars[::2]))
        self.assertFalse(await b.single('coinbase', a))

    async def test_older_backup_never_replaces_new_tick(self):
        b, a = self.board, self.a
        b.cfg = self.m.settings(dict(watch=[a.code]))
        b.quotes[a.code] = self.quote(a)
        older = dict(self.quote(a, 40), source='sina', ts=self.now-61)
        b.bulk = AsyncMock(side_effect=[{}, {a.code: older}])
        b.single = AsyncMock(return_value={})
        await b.refresh()
        self.assertEqual((b.items()[0]['price'], b.items()[0]['source']), (42, 'qq'))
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

    async def test_silent_source_is_overtaken(self):
        """Nobody waits for a server that does not answer: the next one is asked meanwhile, for the silent one only."""
        b, a, gold = self.board, self.a, self.m.asset('XAU')
        b.cfg = self.m.settings(dict(watch=[a.code, 'XAU', 'USDCNY']))
        async def bulk(src, group, assets):
            if src == 'qq':
                await asyncio.sleep(5)
            return {x.code: dict(self.quote(x), source=src) for x in assets}
        b.bulk = bulk
        with patch.dict(self.m.PATIENCE, qq=.15):
            began = time.monotonic()
            self.assertFalse(await b.refresh(patience=.08))             # the quick ones are not held up
            self.assertEqual([q.get('source') for q in b.items()], [None, 'east', 'sina'])
            self.assertLess(b.next_look(False), 1)
            self.assertTrue(await b.refresh())
            self.assertLess(time.monotonic()-began, 1)
        self.assertEqual([(q['source'], q['fallback']) for q in b.items()], [('sina', True), ('east', False), ('sina', False)])

    async def test_invalid_answers_are_isolated(self):
        b = self.board
        b.bulk = AsyncMock(side_effect=[OSError(), {self.a.code: dict(self.quote(self.a), source='sina')}])
        self.assertEqual((await b.quote(self.a))['source'], 'sina')
        b.bulk = AsyncMock(side_effect=ZeroDivisionError)                # a bug must not pass for an outage
        with self.assertRaises(ZeroDivisionError):
            await b.quote(self.a)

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

    async def test_failures_cost_a_source_its_place(self):
        b, order = self.board, []
        async def tried():
            order.clear()
            async def ask(src):
                order.append(src)
                raise ValueError
            await b.race(['qq', 'sina', 'east'], self.m.QUOTE_HOST.get, ask, lambda *_: False)
            return order[0]
        host = self.m.QUOTE_HOST['qq']
        fail = lambda: b.judge_host(host, time.monotonic(), False)
        fail()
        self.assertEqual(await tried(), 'qq')                            # one hiccup changes nothing
        fail()
        self.assertEqual((await tried(), order[-1]), ('sina', 'qq'))     # still there as the last resort
        rests = []
        for _ in range(6):
            fail()
            rests.append(round(b.cooldown[host]-time.monotonic()))
        self.assertEqual(rests, [30, 60, 120, 120, 120, 120])
        together = time.monotonic() - 1
        b.fails.clear()
        fail()
        b.judge_host(host, together, False)                              # sent before the failure was known
        self.assertEqual(b.fails[host][0], 1)
        b.judge_host(host, time.monotonic(), True)
        self.assertNotIn(host, b.fails)
        b.barred[host] = time.monotonic() + 600                          # refused: not even as the last resort
        await tried()
        self.assertEqual(order, ['sina', 'east'])

    async def test_frozen_feed_is_replaced_and_asked_last(self):
        """A feed that stands still looks healthy. During trading hours it is noticed after a minute and a half."""
        b, a, asked = self.board, self.a, []
        noon = dt.datetime(2026, 12, 23, 10, 30, tzinfo=self.m.CN).timestamp()
        ages, row = dict(qq=100, sina=2), self.quote(a)
        async def bulk(src, group, assets):
            asked.append(src)
            return {a.code: dict(row, source=src, ts=int(noon-ages[src]))} if src in ages else {}
        b.bulk = bulk
        with patch.object(self.m.time, 'time', lambda: noon):
            self.assertEqual((await b.quote(a))['source'], 'sina')
            b.quotes[a.code] = dict(row, source='sina', ts=int(noon-7))
            asked.clear()
            self.assertEqual((await b.quote(a))['source'], 'sina')
            self.assertEqual(asked, ['sina'])                            # no detour over the frozen one
            b.behind.clear()
            asked.clear()
            ages['qq'] = 3
            q = await b.quote(a)
            self.assertEqual((q['source'], q['fallback'], asked), ('qq', False, ['qq']))

    async def test_holiday_is_settled_by_two_sources(self):
        b, a, asked = self.board, self.m.asset('hkHSI'), []
        row, clock = self.quote(a), lambda *t: dt.datetime(*t, tzinfo=self.m.CN).timestamp()
        async def bulk(src, group, assets):
            asked.append(src)
            return {a.code: dict(row, source=src, ts=int(clock(2026, 12, 24, 12, 8))+(src == 'sina'))}
        b.bulk = bulk
        with patch.object(self.m.time, 'time', lambda: clock(2026, 12, 25, 10, 30)):
            q = b.quotes[a.code] = await b.quote(a)
            self.assertEqual((asked, q['source'], q['fallback']), (['qq', 'sina'], 'qq', False))
            self.assertEqual(b.items([a.code])[0]['status'], '行情')      # closed, not delayed
            await b.quote(a)
            self.assertEqual(asked, ['qq', 'sina', 'qq'])
            # The exchange itself knows about holidays, so there is no hurry either.
            b.parts['states'] = (0, dict(at=clock(2026, 12, 25, 10, 29), markets={'港股': dict(text='休市', open=False)}), False)
            self.assertFalse(b.live(a, clock(2026, 12, 25, 10, 30)))
            b.parts['states'][1]['at'] = clock(2026, 12, 25, 9, 20)      # asked before the bell: says nothing about now
            self.assertTrue(b.live(a, clock(2026, 12, 25, 9, 31)))

    async def test_twin_servers_never_turn_back_time(self):
        """Sina answers from several machines up to two minutes apart. That is no failure, and no reason to lose the percentage."""
        b, gold = self.board, self.m.asset('XAU')
        b.cfg = self.m.settings(dict(watch=['XAU'], source='sina'))
        b.quotes['XAU'] = dict(self.quote(gold, 41), source='sina', ts=self.now-26, fallback=False)
        b.bulk = AsyncMock(return_value={'XAU': dict(self.quote(gold, 40), source='sina', ts=self.now-111)})
        b.single = AsyncMock(side_effect=AssertionError)
        await b.refresh()
        q = b.items()[0]
        self.assertEqual((q['price'], q['prev'], q['status'], b.bulk.await_count), (41, 40, '行情', 1))

    async def test_a_percentage_is_worth_a_few_minutes(self):
        """One of Sina's machines is over five minutes late. A bare price from Gold API must not push it aside."""
        b, gold, asked = self.board, self.m.asset('XAU'), []
        row, now = self.quote(gold), time.time()
        answers = dict(sina=dict(row, source='sina', ts=int(now-330)), goldapi=dict(row, source='goldapi', kind='仅现价', prev=None, high=None, low=None))
        async def ask(src, a):
            asked.append(src)
            return answers.get(src)
        b.ask = ask
        q = await b.quote(gold)
        self.assertEqual((q['source'], q['prev'], asked), ('sina', 40, ['east', 'sina', 'qq', 'goldapi']))
        b.quotes['XAU'] = dict(row, source='east', ts=int(now-20), fallback=False)
        self.assertEqual((await b.quote(gold))['source'], 'east')         # and the known one is newer still
        answers['sina'] = None
        self.assertIsNone(await b.quote(gold))
        b.quotes['XAU']['ts'] -= 600
        q = await b.quote(gold)                                          # better than nothing in the end
        self.assertEqual((q['source'], q['kind'], q['prev']), ('goldapi', '仅现价', None))

    async def test_only_a_daily_bar_left(self):
        b, a = self.board, self.m.asset('USDCNY')
        b.cfg = self.m.settings(dict(watch=['USDCNY']))
        row = self.quote(a)
        b.quotes['USDCNY'] = dict(row, source='sina', ts=self.now-90, fallback=False)
        async def ask(src, a):
            return dict(row, source=src, ts=self.now-7*3600, kind='日线') if src == 'yahoo' else None
        b.ask = ask
        await b.refresh()
        self.assertEqual((b.items()[0]['source'], b.items()[0]['status']), ('sina', '缓存'))

    def test_live_backups(self):
        m = self.m
        now = dt.datetime.now(m.CN).replace(microsecond=0)
        rows = [dict(f13=100, f12='NDX', f14='纳斯达克', f2=42, f18=40, f15=44, f16=39, f17=41, f6='-', f9='-', f124=int(now.timestamp())),
                dict(f13=106, f12='BABA', f14='阿里巴巴', f2=84.65, f18=84.72, f15=84.7, f16=82.74, f17=83.03, f6=649031616.0, f9=12.07, f124=int(now.timestamp())),
                dict(f13=122, f12='XAU', f14='黄金', f2='-', f18=40, f15='-', f16='-', f17='-', f124=int(now.timestamp())), 'junk']
        got = m.parse_batch('east', json.dumps(dict(data=dict(diff=rows))), [m.asset(c) for c in ('us.IXIC', 'usBABA', 'XAU', 'hkHSI')])
        self.assertEqual(set(got), {'us.IXIC', 'usBABA'})
        self.assertEqual((got['us.IXIC']['price'], got['us.IXIC']['prev'], got['us.IXIC']['more']), (42, 40, dict(open=41)))
        self.assertEqual((got['usBABA']['secid'], got['usBABA']['more']['pe']), ('106.BABA', 12.07))
        self.assertEqual(m.asset('usBABA').secids, ['105.BABA', '106.BABA', '107.BABA'])
        t = now.strftime('%Y%m%d%H%M%S')
        text = (f'v_fxJPYCNY="310~百日元~JPYCNY~4.1371~0~{t}~4.1430~4.1429~4.1466~4.1358~4.1374~4.1494";\n'
                f'v_whUSDCNY="310~美元~EURCNY~6.7~0~{t}~6.7~6.7~6.8~6.6~6.7~6.7";\n'
                f'v_hf_XAU="42,-0.02,42,42,44,39,{now:%H:%M:%S},40,41,0,0,0,{now:%Y-%m-%d},伦敦金";')
        got = m.parse_batch('qq', text, [m.asset(c) for c in ('JPYCNY', 'USDCNY', 'XAU')])
        self.assertEqual(set(got), {'JPYCNY', 'XAU'})                    # a row under the wrong name does not count
        self.assertAlmostEqual(got['JPYCNY']['price'], .041371)
        self.assertEqual((got['XAU']['price'], got['XAU']['prev'], got['XAU']['more']), (42, 40, dict(open=41)))
        hk = lambda price, clock: f'HSI,恒生,41,40,44,39,{price},0,0,0,0,9,9,0,0,60,20,{now:%Y/%m/%d},{clock}'
        text = f'var hq_str_rt_hkHSI="{hk(43, now.strftime("%H:%M:%S"))}";\nvar hq_str_hkHSI="{hk(42, now.strftime("%H:%M"))}";'
        self.assertEqual(m.parse_batch('sina', text, [m.asset('hkHSI')])['hkHSI']['price'], 43)
        self.assertEqual(m.parse_batch('sina', 'var hq_str_rt_hkHSI="FAILED";\n'+text.split('\n')[1], [m.asset('hkHSI')])['hkHSI']['price'], 42)
        text = f'var hq_str_btc_btcbtcusd="{now:%H:%M:%S},0,0,40,0,41,44,39,42,比特币,1,{now:%Y-%m-%d},1,1,USD,,0";'
        self.assertEqual({k: m.parse_batch('sina', text, [m.asset('BTC')])['BTC'][k] for k in ('price', 'prev', 'high', 'low')},
                         dict(price=42, prev=40, high=44, low=39))

    def test_suspended_share_and_opening_auction(self):
        m, a = self.m, self.m.asset('sz000016')
        def read(moment, code='sz000016', stamp_day='20261223'):
            v = [''] * 88
            v[1], v[2], v[3], v[4], v[5], v[30], v[33], v[34] = '甲', code[2:], '2.46', '2.46', '0.00', stamp_day+'090000', '0.00', '0.00'
            with patch.object(m.time, 'time', lambda: dt.datetime(2026, 12, 23, *moment, tzinfo=m.CN).timestamp()):
                return m.parse_batch('qq', f'v_{code}="{"~".join(v)}";', [m.asset(code)]).get(code)
        q = read((14, 0))
        self.assertEqual((q['kind'], q['price'], q['prev'], q['high'], q['low']), ('停牌', 2.46, 2.46, 2.46, 2.46))
        self.assertFalse(m.stale(a, q, dt.datetime(2026, 12, 23, 14, 0, tzinfo=m.CN).timestamp()))
        self.assertEqual(read((9, 10))['kind'], '未开盘')
        self.assertEqual(read((9, 10), stamp_day='20261222')['kind'], '停牌')
        self.assertEqual(read((9, 10), 'sh000001')['kind'], '未开盘')
        self.assertIsNone(read((14, 0), 'sh000001'))                     # an index is never suspended

    async def test_pace_follows_the_market(self):
        b, m = self.board, self.m
        self.assertEqual(b.cfg['refresh'], 0)
        self.assertEqual([b.pace(m.asset(c), True) for c in ('sh000001', 'XAU', 'USDCNY', 'BTC')], [3, 10, 20, 5])
        for sec in (3, 5, 10, 15, 30, 60, 120, 300):
            b.cfg = m.settings(dict(refresh=sec))
            self.assertEqual(b.pace(m.asset('nf_I0'), True), sec)
            self.assertGreaterEqual(b.pace(m.asset('USDCNY'), True), 20)
        self.assertEqual(b.pace(self.a, False), 300)
        b.cfg['refresh'] = 60
        self.assertEqual((b.pace(self.a, True), b.pace(self.a, False)), (60, 300))
        # The page looks again when something is due, but does not sleep through the opening bell.
        clock = dt.datetime(2026, 12, 23, 12, 59, 45, tzinfo=m.CN).timestamp()
        b.expiry = {c: time.monotonic()+290 for c in b.cfg['watch']}
        with patch.object(m.time, 'time', lambda: clock-600):
            self.assertEqual(b.next_look(), 60)
        with patch.object(m.time, 'time', lambda: clock):
            self.assertEqual(b.next_look(), 20)
        self.assertLess(b.next_look(False), 1)

    async def test_old_default_becomes_automatic(self):
        """Thirty seconds was the default and the fastest choice. A file written now still suits the older version."""
        path = self.dir/'market.json'
        load_again = lambda: self.m.Board(None, self.dir, lambda p, obj: p.write_text(json.dumps(obj)), lambda: self.m.CN)
        path.write_text(json.dumps(dict(rev=3, watch=['XAU'], refresh=30)))
        b = load_again()
        self.assertEqual((b.cfg['refresh'], b.cfg['watch'], b.rev), (0, ['XAU'], 3))
        await b.save(dict(rev=3, watch=['XAU'], refresh=0))
        self.assertEqual({k: json.loads(path.read_text())[k] for k in ('refresh', 'pace')}, dict(refresh=30, pace='auto'))
        self.assertEqual(load_again().cfg['refresh'], 0)
        await b.save(dict(rev=4, watch=['XAU'], refresh=30))
        self.assertEqual(load_again().cfg['refresh'], 30)
        path.write_text(json.dumps(dict(rev=3, watch=['XAU'], refresh=120)))
        self.assertEqual(load_again().cfg['refresh'], 120)

    async def test_us_share_charts_find_eastmoney(self):
        b, a = self.board, self.m.asset('usBABA')
        with self.assertRaises(ValueError):
            b.listed(a)
        b.quotes['usBABA'] = dict(self.quote(a), ticker='usBABA.N')
        self.assertEqual(b.listed(a).east, '106.BABA')
        b.quotes['usBABA'] = dict(self.quote(a), secid='107.BABA')
        self.assertEqual(b.listed(a).east, '107.BABA')
        self.assertIn('east', self.m.sources(a, 'auto', True))

    async def test_quote_recovery_refreshes_chart_without_discarding_fallback(self):
        b, a = self.board, self.a
        b.cfg = self.m.settings(dict(watch=[a.code]))
        b.quote = AsyncMock(return_value=dict(self.quote(a), source='sina'))
        await b.refresh()
        d = dt.datetime.now(a.local).date().isoformat()
        bars = [(d+' 09:30', 41, 41, 41), (d+' 09:31', 42, 42, 42)]
        b.series[a.code, 'day'] = (time.monotonic()+120, bars, 'sina', False)
        b.expiry.clear()
        b.quote.return_value = self.quote(a, 43)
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

    def test_fast_refresh_and_grouped_clocks(self):
        b, m = self.board, self.m
        codes = [f'sh600{i:03}' for i in range(64)]
        b.expiry = {c: time.monotonic()+3 for c in codes}
        with patch.object(m, 'trading', wraps=m.trading) as trading:
            self.assertLessEqual(b.next_look(codes=codes), 3.01)
            trading.assert_not_called()
        b.expiry = {c: time.monotonic()+270 for c in codes}
        clock = dt.datetime(2026, 12, 23, 12, 59, 45, tzinfo=m.CN).timestamp()
        with patch.object(m.time, 'time', lambda: clock), patch.object(m, 'trading', wraps=m.trading) as trading:
            self.assertEqual(b.next_look(codes=codes), 20)
            self.assertLessEqual(trading.call_count, 4)
        # These share a group, but only iron ore is about to close.
        contracts = ['nf_AU0', 'hf_CL', 'nf_I0']
        b.expiry = {c: time.monotonic()+270 for c in contracts}
        clock = dt.datetime(2026, 12, 23, 23, 0, 52, tzinfo=m.CN).timestamp()
        with patch.object(m.time, 'time', lambda: clock):
            self.assertEqual(b.next_look(codes=contracts), 10)
            self.assertEqual(b.next_look(codes=contracts[:2]), 60)

    async def test_late_bars_cannot_undo_source_change(self):
        b, a = self.board, self.a
        b.cfg = self.m.settings(dict(watch=[a.code]))
        b.quote = AsyncMock(return_value=self.quote(a))
        await b.refresh()
        async def delayed(*args):
            b.quote.return_value = dict(self.quote(a, 43), source='sina')
            b.expiry.clear()
            await b.refresh()
            return [(d, 41, 44, 39, 42, 500) for d in self.days(5)], False

        b.span_bars = delayed
        self.assertIsNone(await b.chart(a.code, 'k'))
        self.assertNotIn((a.code, 'k'), b.series)
        b.span_bars = AsyncMock(return_value=([(d, 41, 44, 39, 43, 500) for d in self.days(5)], False))
        self.assertEqual((await b.chart(a.code, 'k'))['bars'][-1][4], 43)

    @staticmethod
    def _market_display():
        runner = load('market_display_js', Path(__file__).with_name('test_r46_screensaver_claude_20261210.py'))
        html = ROOT / 'home/web/market.html'
        if not html.is_file():
            html = Path('/usr/local/share/thinksmart-home/market.html')
        return runner, html.read_text(encoding='utf-8')

    def test_list_drag_transfer_braking_and_boundaries(self):
        runner, src = self._market_display()
        js = """
        let swipe=null, scrolling=false, repaint=false, now=0, cancelled=0, blocked=0;
        const miniPending=new Set(), performance={now:()=>now}, listeners={}, window={PointerEvent:true};
        const clearTimeout=()=>{}, rotationTimer=0, scrollTimer=0, saver=false, scheduleRotation=()=>{};
        const onScroll=()=>{scrolling=false}, matchMedia=()=>({matches:false});
        const track={style:{},animate:()=>({effect:{getComputedTiming:()=>({progress:0.5})},cancel(){cancelled++}})};
        const box={firstElementChild:track,scrollTop:0,clientHeight:500,scrollHeight:1500,
          classList:{add(){},remove(){}},addEventListener:(type,f)=>listeners[type]=f,setPointerCapture(){}};
        const send=(type,y,target=box)=>{now+=30;listeners[type]({type,clientY:y,pointerId:1,
          pointerType:'touch',target,detail:1,stopImmediatePropagation(){},preventDefault(){blocked++}})};
        """
        js += src[src.index('const within='):src.index("for(const id of ['list','rows'])installSwipe")]
        js += """
        installSwipe(box);
        send('pointerdown',400);send('pointermove',395);send('pointerup',395);send('click');
        const tap=!swipe&&!blocked&&!box.scrollTop;
        send('pointerdown',400);send('pointermove',340);send('lostpointercapture',340,{});
        send('pointermove',280);
        const moved=box.scrollTop===0&&swipe?.y===120&&!!track.style.transform;
        send('pointerup',280);
        const midway=Math.round((120+swipe.end)/2);
        send('pointerdown',250);send('pointerup',250);send('click');
        const brake=box.scrollTop===midway&&!track.style.transform;
        send('pointerdown',240);send('pointerup',240);send('click');
        send('pointerdown',400);send('pointermove',-900);send('pointercancel',-900);
        const bottom=box.scrollTop;
        send('pointerdown',90);send('pointermove',500);send('pointerup',500);
        swipe.glide.onfinish();
        var __out=JSON.stringify([tap,moved,brake,cancelled,blocked,bottom,box.scrollTop,!!swipe]);
        """
        result = runner.run_js(js)
        if result is None:
            self.skipTest('JavaScriptCore unavailable')
        self.assertEqual(result, [True, True, True, 2, 1, 1000, 0, False])

    def test_plot_repaints_only_when_displayed_data_changes(self):
        runner, src = self._market_display()
        js = """
        let q={name:'test',kind:'行情',at:'2026-12-21 16:10',price:50,prev:49},
            chart={points:[['2026-12-21 14:58',48],['2026-12-21 14:59',49]]},
            offline=false,dragId=null,mode='day',drawn=[],repaint=false;
        const plotSize=null, box={clientWidth:400,clientHeight:200,firstElementChild:{localName:'svg'},append(){},setAttribute(){}};
        const $=id=>id==='tip'?null:box, active=()=>true, quoteOf=()=>q, view='watch', selected='test';
        const noteOf=()=>'', textIfChanged=()=>{}, surface={}, root={}, innerWidth=1280,innerHeight=800;
        const times=[], days=new Map(), MODES={}, graphLine=(q,pts)=>{times.push(pts.at(-1)[1]);return [{},'']};
        """
        js += src[src.index('const minutes='):src.index('const hm=')]
        js += src[src.index('function liveLine('):src.index('function shift(')]
        js += src[src.index('function graph()'):src.index('// The line, dot')]
        js += """
        graph();q.price=51;graph();
        q.at='2026-12-21 15:00';graph();q.price=52;graph();
        dragId=7;q.price=53;graph();
        dragId=null;graph();
        offline=true;graph();offline=false;graph();
        mode='5m';graph();q.price=54;graph();
        var __out=JSON.stringify([times,repaint]);
        """
        result = runner.run_js(js)
        if result is None:
            self.skipTest('JavaScriptCore unavailable')
        self.assertEqual(result, [[49, 51, 52, 53, 49, 53, 49], True])

    def test_released_reading_follows_its_time_not_its_index(self):
        runner, src = self._market_display()
        js = """
        let chart={points:[['10:00',1],['10:01',2],['10:02',3]]}, drawn=[], geo, tip=false;
        let cursorIndex=-1, labelIndex=-1, dragId=null, repaint=false, calls=[];
        const plotSize={w:400,h:200}, box={firstElementChild:{localName:'svg'},append(){},setAttribute(){},
          get clientWidth(){throw Error('layout during a quote tick')}};
        const $=id=>id==='tip'?tip:box, active=()=>true, quoteOf=()=>({name:'test'}), selected='test';
        const view='watch',mode='5m',days=new Map(),MODES={},root={},surface={},innerWidth=1280,innerHeight=800;
        const noteOf=()=>'',textIfChanged=()=>{};
        function graphLine(q,pts,size){geo={samples:pts};return [size,'']}
        function positionCursor(i,flush){cursorIndex=labelIndex=i;calls.push([i,geo.samples[i][1],flush])}
        function uncross(){tip=false;calls.push('cleared')}
        """
        js += src[src.index('function graph()'):src.index('// The line, dot')]
        js += """
        graph();tip=true;cursorIndex=labelIndex=1;
        chart={points:[['10:01',5],['10:02',3],['10:03',2]]};graph();
        chart={points:[['10:02',3],['10:03',2]]};graph();
        var __out=JSON.stringify(calls);
        """
        result = runner.run_js(js)
        if result is None:
            self.skipTest('JavaScriptCore unavailable')
        self.assertEqual(result, [[0, 5, True], 'cleared'])

    def test_cursor_moves_immediately_but_batches_labels(self):
        runner, src = self._market_display()
        js = """
        let calls=0, next, hits=[], cancels=0, tipTimer=0, settled=0, now=0;
        const performance={now:()=>now};
        const requestAnimationFrame=f=>{calls++;next=f;return calls};
        const cancelAnimationFrame=n=>{if(n)cancels++}, clearTimeout=()=>{}, setTimeout=()=>1;
        const make=()=>({style:{},append(){},remove(){}}),plotBox=make();
        const xs=[10,20,45,65,65,80,93],geo={xs,g:{top:0,bottom:100,right:100,gutter:2},y:i=>i*2};
        const settle=()=>{settled++},scheduleRotation=()=>{},repaint=false,chart={};
        function paintCross(){cursorFrame=0;labelIndex=cursorIndex;lastLabelAt=now;hits.push(cursorIndex)}
        """
        js += src[src.index('let dragId='):src.index('function paintCross(')]
        js += src[src.index('function positionCursor('):src.index('const plotBox=')]
        js += src[src.index('function endDrag('):src.index("for(const event of ['pointerup','pointercancel','lostpointercapture'")]
        js += """
        chartLeft=13;chartScale=2;dragId=1;
        cross({clientX:13},true);
        for(let x=13;x<=46;x++)cross({clientX:x});
        const beforeFrame=[calls,cursorIndex,labelIndex];
        next();cross({clientX:18});
        endDrag({type:'pointerup',pointerId:2,clientX:15});
        endDrag({type:'pointerup',pointerId:1,clientX:69});
        const release=[cursorIndex,labelIndex,cancels];
        now=42;dragId=3;cross({clientX:44});
        cross({clientX:21});
        endDrag({type:'pointercancel',pointerId:3});
        var __out=JSON.stringify([beforeFrame,calls,hits,release,settled,cursorIndex,cursorFrame,
          [-5,15,16,43,65,83,111].map(x=>nearest(xs,x))]);
        """
        result = runner.run_js(js)
        if result is None:
            self.skipTest('JavaScriptCore unavailable')
        self.assertEqual(result, [[1, 4, 0], 3, [0, 4, 6, 3], [6, 6, 1], 2, -1, 0, [0, 0, 1, 2, 3, 5, 6]])

    def test_week_month_high_low_and_out_of_order_quotes(self):
        runner, src = self._market_display()
        js = src[src.index('function sameSpan('):src.index('function liveLine(')] + """
        const bars=[['2026-12-22',50,55,44,53,500]];
        const q={day:'2026-12-23',price:52,high:58,low:43};
        var __out=JSON.stringify(['w','m'].map(span=>[
          liveBars(bars,q,span)[0],
          liveBars(bars,{...q,day:'2026-12-21',price:9},span)===bars,
          bars[0][4]
        ]));
        """
        result = runner.run_js(js)
        if result is None:
            self.skipTest('JavaScriptCore unavailable')
        self.assertEqual(result, [[['2026-12-23', 50, 58, 43, 52, 500], True, 53]] * 2)

    def test_watchlist_refresh_and_orientation(self):
        runner, src = self._market_display()
        # Run the actual list and rotation handlers. Simulate two pending chart
        # requests so we can also check the concurrency limit synchronously.
        js = """
        let selected='one', mode='day', view='watch', offline=false, chart=null, over=null;
        let resize, requests=[], pressed='', redrawn=0, dragId=null, plotSize=null, shown=true;
        const requestKey=(code,p)=>code+'|'+p;
        const textIfChanged=(el,t)=>{if(el.textContent!==t)el.textContent=t};
        const active=()=>shown, fmt=String, pct=String, trend=()=>'', status=()=>'', graph=()=>{redrawn++}, uncross=()=>{}, fitPrice=()=>{};
        const select=c=>{pressed=c}, scheduleRotation=()=>{}, finishSwipe=()=>{};
        const requestAnimationFrame=f=>f(), cancelAnimationFrame=()=>{};
        const addEventListener=(e,f)=>{if(e==='resize')resize=f};
        const minis=new Map(), pendingCharts=new Map();
        const getChart=c=>{requests.push(c);return new Promise(()=>{})};
        const feed={items:['one','two','three','four'].map(code=>({code,price:21,prev:20}))};
        const children=[], list={appendChild:el=>children.push(el),append(){},querySelector:()=>null,
            scrollTop:0,clientHeight:400,classList:{toggle(){}}}, $=()=>list;
        const category='全部', quoteOf=c=>feed.items.find(q=>q.code===c);
        const element=()=>({dataset:{},offsetTop:0,offsetHeight:75,setAttribute(){},replaceChildren(){},querySelector:()=>element()}), make=element;
        const document={createElement:element};
        """
        js += src[src.index('const rows=new Map()'):src.index('async function loadChart(')]
        js += src[src.index('let miniRun='):src.index('/* ---- the whole market ---- */')]
        js += src[src.index('let resized;'):src.rindex('if(!saver&&parent!==window)')]
        js += """
        renderList();
        const down=children[1];
        feed.items[1].price=24;
        renderList();
        down.onclick();
        scrolling=true;sparklines();refreshWatch();
        const held=repaint&&!requests.length;
        scrolling=false;dragId=5;sparklines();
        const dragging=!requests.length;
        dragId=null;sparklines();sparklines();
        const asked=requests.length;
        resize();resize();
        shown=false;onScroll({currentTarget:list});
        shown=true;onScroll({currentTarget:{}});
        var __out=JSON.stringify([children.length,children[1]===down,pressed,asked,requests.length,redrawn,held,dragging,busy()]);
        """
        result = runner.run_js(js)
        if result is None:
            self.skipTest('JavaScriptCore unavailable')
        # Two charts at a time in both orientations. Turning the screen only redraws.
        self.assertEqual(result, [4, True, 'two', 2, 2, 2, True, True, False])

    def test_page_time_axis_and_returns(self):
        runner = load('market_display_js', Path(__file__).with_name('test_r46_screensaver_claude_20261210.py'))
        html = ROOT / 'home/web/market.html'
        if not html.is_file():
            html = Path('/usr/local/share/thinksmart-home/market.html')
        src = html.read_text(encoding='utf-8')
        js = 'const ratio=(p,b)=>p&&b?(p/b-1)*100:NaN;' + src[
            src.index('/* ---- time on the x axis'):src.index('/* ---- the selected instrument ---- */')] + """
        const at=(q,times)=>place(q,times.map(t=>['2026-12-23 '+t,1])).x.map(x=>+x.toFixed(3));
        const bars=[];
        for(let d=new Date('2025-12-01T00:00Z');d<=new Date('2026-12-22T00:00Z');d.setUTCDate(d.getUTCDate()+1))
          bars.push([d.toISOString().slice(0,10),100,101,99,100,5]);
        const set=(day,close)=>{bars.find(b=>b[0]===day)[4]=close};
        set('2026-12-18',80);set('2026-11-23',50);set('2025-12-31',200);set('2025-12-23',160);set('2026-11-30',40);
        const q={group:'A 股',code:'x',price:120,prev:100,high:125,low:95,day:'2026-12-23',kind:'行情',more:{open:98,hi52:300,lo52:30}};
        const live=liveBars(bars,q,'k'), same=liveBars(live,Object.assign({},q,{price:130}),'k'), r=returns(q,bars);
        const round=o=>Object.fromEntries(['day','d5','m1','ytd','y1','high','low','month','open','run'].map(k=>[k,+o[k].toFixed(2)]));
        var __out=JSON.stringify([
          at({group:'A 股'},['09:30','10:30','11:30','13:00','15:00','15:30']),
          place({group:'A 股'},[['2026-12-23 14:59',1],['2026-12-23 15:10',1],['2026-12-23 15:30',1]]).points.length,
          at({group:'贵金属',code:'AU9999'},['20:00','00:00','02:30','09:00','15:30']),
          at({group:'数字货币'},['00:00','12:00']), at({group:'外汇'},['22:00','23:00','00:00']),
          [live.length-bars.length,live[live.length-1],same.length-live.length,same[same.length-1][2]],
          liveBars(bars,Object.assign({},q,{code:'AU9999'}),'k')===bars, liveBars(bars,Object.assign({},q,{kind:'日线'}),'k')===bars,
          [liveBars([['2026-12-18',1,2,1,2,9]],q,'w').length,liveBars([['2026-12-21',1,2,1,2,9]],q,'w').length,liveBars([['2026-12-01',1,2,1,2,9]],q,'m').length],
          shift('2026-03-31',1), round(r)]);
        """
        result = runner.run_js(js)
        if result is None:
            self.skipTest('JavaScriptCore unavailable')
        shares, late, gold, coin, currency, live, untouched, daily, spans, month, back = result
        self.assertEqual(shares, [0, .25, .5, .5, 1, 1])     # the lunch break takes no room
        self.assertEqual(late, 2)                            # one closing point, nothing drawn after 15:00
        self.assertEqual(gold, [0, .364, .591, .591, 1])     # evening first, then the next day
        self.assertEqual((coin, currency), ([0, .5], [0, .5, 1]))
        self.assertEqual(live, [1, ['2026-12-23', 98, 125, 95, 120, 0], 0, 130])
        self.assertTrue(untouched and daily)
        self.assertEqual(spans, [2, 1, 1])
        self.assertEqual(month, '2026-02-28')
        self.assertEqual(back, dict(day=20, d5=50, m1=140, ytd=-40, y1=-25, high=300, low=30, month=40, open=98, run=1))

    def test_figures_beside_the_price(self):
        def line(**at):
            v = [''] * 90
            for k, x in at.items():
                v[int(k[1:])] = str(x)
            return v
        f = self.m.quote_figures
        index = line(_5=3592.74, _37=59152982, _38=.81, _39=16.3, _45=626859.4, _46=9, _49=.96, _51=5, _67=4258, _68=3455)
        self.assertEqual(f('qq', self.a, index), dict(open=3592.74, amount=591529820000, turnover=.81, pe=16.3,
                                                     ratio=.96, cap=62685940000000, hi52=4258, lo52=3455))
        share = f('qq', self.m.asset('sh600519'), index)
        self.assertEqual((share['pb'], share['avg']), (9, 5))
        hk = line(_5=350, _37=14334497268, _39=-3.2, _48=633, _49=333)
        self.assertEqual(f('qq', self.m.asset('hk00700'), hk), dict(open=350, amount=14334497268, pe=-3.2, hi52=633, lo52=333))
        self.assertEqual(f('qq', self.m.asset('hkHSI'), hk)['amount'], 143344972680000)
        # Tencent has no usable turnover for American indices.
        self.assertEqual(f('qq', self.m.asset('us.IXIC'), hk), dict(open=350, hi52=633, lo52=333))
        self.assertEqual(f('qq', self.a, ['1', '2']), {})
        self.assertEqual(self.m.figures(a='x', b=0, c=-1, d='nan', e=None, f='7'), dict(f=7))

    def test_hong_kong_prices_show_two_digits(self):
        self.assertEqual(self.quote(self.m.asset('hk00700'))['digits'], 2)
        cheap = self.m.snapshot(self.m.asset('hk01234'), 'qq', (.335, .33, .34, .325), self.now)
        self.assertEqual(cheap['digits'], 3)

    def test_quotes_carry_their_trading_day(self):
        day = lambda code, text: self.m.session_day(self.m.asset(code), self.m.stamp(text, self.m.CN)).isoformat()
        self.assertEqual(day('XAU', '2026-12-24 01:00'), '2026-12-23')   # still the session of the 23rd
        self.assertEqual(day('XAU', '2026-12-24 07:30'), '2026-12-24')
        self.assertEqual(day('USDCNY', '2026-12-26 04:00'), '2026-12-25')  # Friday night in New York
        self.assertEqual(day('XAU', '2026-12-28 07:05'), '2026-12-28')
        self.assertEqual(day('us.INX', '2026-12-24 05:00'), '2026-12-23')
        self.assertEqual(day('BTC', '2026-12-24 07:00'), '2026-12-23')
        self.assertEqual(day('sh000001', '2026-12-24 09:31'), '2026-12-24')

    def days(self, count, start=0):
        today = dt.datetime.now(self.m.CN).date()
        return [(today - dt.timedelta(days=i)).isoformat() for i in range(start+count-1, start-1, -1)]

    def test_bars_are_checked(self):
        def raw(rows, key='day'):
            return json.dumps(dict(data={'sh000001': {key: rows}}))
        good = [[d, '10', '11', '12', '9', '100'] for d in self.days(6)]
        rows = self.m.clean_bars('qq', self.a, raw(good), 'k')
        self.assertEqual(rows[-1], [good[-1][0], 10, 12, 9, 11, 100])    # open, high, low, close, volume
        self.assertEqual(len(rows), 6)
        # Early adjusted prices can be negative: that part of the history is not usable.
        self.assertEqual(len(self.m.clean_bars('qq', self.a, raw([[good[0][0], '-5', '1', '2', '-6', '1'], *good[1:]]), 'k')), 5)
        # Before the open today's bar is still empty. That must not cost the history.
        self.assertEqual(len(self.m.clean_bars('qq', self.a, raw([*good[:-1], [good[-1][0], '0', '0', '0', '0', '0']]), 'k')), 5)
        old = [[(dt.date.fromisoformat(good[0][0])-dt.timedelta(days=90)).isoformat(), *good[0][1:]], *good]
        self.assertEqual(len(self.m.clean_bars('qq', self.a, raw(old), 'k')), 6)
        for bad in ([], good[:1], [[d, *r[1:]] for d, r in zip(self.days(6, 40), good)]):
            with self.subTest(bad=len(bad)), self.assertRaises((ValueError, IndexError)):
                self.m.clean_bars('qq', self.a, raw(bad), 'k')
        with self.assertRaises(KeyError):
            self.m.clean_bars('qq', self.m.asset('sz399001'), raw(good), 'k')

    def test_weeks_and_months_are_built_from_days(self):
        gold = self.m.asset('AU9999')
        days = self.days(70)
        raw = json.dumps(dict(time=[[d, 10+i, 10+i, 9+i, 12+i] for i, d in enumerate(days)]))
        weeks = self.m.clean_bars('sge', gold, raw, 'w')
        months = self.m.clean_bars('sge', gold, raw, 'm')
        for spans, name in ((weeks, 'w'), (months, 'm')):
            self.assertEqual(spans[-1][0], days[-1])
            self.assertEqual((spans[0][1], spans[-1][4]), (10, 79), name)
            self.assertEqual(max(r[2] for r in spans), 81)
            self.assertTrue(all(a[0] < b[0] and a[4]+1 == b[1] for a, b in zip(spans, spans[1:])))
        self.assertIn(len(weeks), (10, 11))
        self.assertIn(len(months), (3, 4))

    async def test_long_history_falls_back_and_says_so(self):
        asked = []

        async def fetch(src, url, key=''):
            asked.append(url)
            if src == 'qq' and 'usAAPL' in url and '~' not in url and 'fqkline' in url:
                return json.dumps(dict(data={'usAAPL.OQ': dict(qfqday=[[d, '10', '11', '12', '9', '1'] for d in self.days(5)])}))
            if src == 'qq':
                raise asyncio.TimeoutError
            return json.dumps([dict(day=d, open='10', high='12', low='9', close='11', volume='7') for d in self.days(5)])
        b = self.board
        await b.save(dict(rev=0, watch=['sh600519', 'usAAPL']))
        with patch.object(b, 'fetch', fetch), patch.object(b, 'exchange', AsyncMock(side_effect=lambda a: self.m.replace(a, code='usAAPL.OQ') if a.code == 'usAAPL' else a)):
            r = await b.chart('sh600519', 'k')
            self.assertEqual((r['source'], r['adjusted'], r['cached'], len(r['bars'])), ('sina', False, False, 5))
            n = len(asked)
            self.assertEqual(await b.chart('sh600519', 'k'), r)
            self.assertEqual(len(asked), n)
            r = await b.chart('usAAPL', 'k')
            self.assertEqual((r['source'], r['adjusted']), ('qq', True))
            self.assertIn('usfqkline', asked[-1])
        # Everything down later on: the last good bars stay and are marked.
        until, *rest = b.series[('sh600519', 'k')]
        b.series[('sh600519', 'k')] = (0, *rest)
        with patch.object(b, 'fetch', AsyncMock(side_effect=asyncio.TimeoutError)):
            self.assertTrue((await b.chart('sh600519', 'k'))['cached'])
            self.assertIsNone(await b.chart('usAAPL', 'w'))

    async def test_bitcoin_covers_a_full_year(self):
        now = int(time.time()) // 86400
        page = lambda first, last: json.dumps([[(now-i)*86400, 9, 12, 10, 11, 5] for i in range(first, last)])
        b = self.board
        await b.save(dict(rev=0, watch=['BTC']))
        with patch.object(b, 'fetch', AsyncMock(side_effect=[page(0, 350), page(345, 640)])) as fetch:
            r = await b.chart('BTC', 'k')
            self.assertEqual(len(r['bars']), 640)
            self.assertRegex(fetch.call_args_list[1].args[1], r'&start=\S+Z&end=\S+Z$')
        b.series.clear()
        with patch.object(b, 'fetch', AsyncMock(side_effect=[page(0, 350), asyncio.TimeoutError()])):
            self.assertEqual(len((await b.chart('BTC', 'k'))['bars']), 350)

    def test_gold_evening_belongs_to_the_next_day(self):
        gold = self.m.asset('AU9999')
        real = dt.datetime

        class Clock(real):
            @classmethod
            def now(cls, tz=None):
                return real(2026, 12, 25, 20, 10, tzinfo=self.m.CN).astimezone(tz) if tz else real(2026, 12, 25, 20, 10)
        # On a Friday evening the exchange already dates its answer Monday.
        raw = json.dumps(dict(heyue='Au99.99', delaystr='2026年12月28日 20:10:58', times=['20:00', '20:01', '20:09', '15:30'],
                              data=['778.61', '780.00', '779.50', '0'], min=777, max=781))
        with patch.object(self.m.dt, 'datetime', Clock), patch.object(self.m.time, 'time', lambda: Clock.now(self.m.CN).timestamp()):
            points = self.m.clean_points('sge', gold, raw, True)
            self.assertEqual([p[0] for p in points], ['2026-12-25 20:00', '2026-12-25 20:01', '2026-12-25 20:09'])

    async def test_overview_blocks_fail_one_by_one(self):
        b = self.board
        day = dt.datetime.now(self.m.CN).strftime('%Y%m%d')
        sector = lambda i: dict(name=f'行业{i}', zdf=str(i-5), zgb='3/9', lzg=dict(name='甲', zdf='5'), zdf_d5='1', zdf_d20='2', zdf_y='3', zljlr='4')
        answers = dict(
            marketStat='v_marketStat="2026|HK_close_已收盘|SH_open_交易中|US_close_已收盘|USB_open_盘前交易|USA_close_已收盘";\n'
                       'v_bkqtRank_A_sh="1~2~500~20~1700~0";\nv_bkqtRank_A_sz="1~2~200~30~2700~0";',
            getTopicZDFenBu=json.dumps(dict(data=dict(qdate=int(day), fenbu=[{str(i): 100} for i in range(-11, 12)]))),
            getRank=json.dumps(dict(data=dict(rank_list=[sector(i) for i in range(12)]))))

        async def fetch(src, url, key=''):
            for name, answer in answers.items():
                if name in url:
                    if answer is None:
                        raise asyncio.TimeoutError
                    return answer
            raise asyncio.TimeoutError
        with patch.object(b, 'fetch', fetch), patch.object(b, 'refresh', AsyncMock()) as refresh:
            r = await b.overview()
            refresh.assert_awaited_with(self.m.OVERVIEW, 1.2)
            self.assertEqual(r['states']['markets'], {'A 股': dict(text='交易中', open=True), '港股': dict(text='已收盘', open=False),
                                                      '美股': dict(text='盘前交易', open=False)})
            self.assertEqual(r['states']['count'], [700, 50, 4400])
            self.assertEqual((len(r['breadth']['bins']), r['breadth']['cached']), (23, False))
            self.assertEqual([s['pct'] for s in r['sectors']['rows']][:2], [6, 5])
            self.assertIsNone(r['turnover'])     # no index quotes, so no turnover either
            self.assertEqual([q['code'] for q in r['items']], list(self.m.OVERVIEW))
            answers.update(getRank=None, getTopicZDFenBu=None)
            b.parts = {k: (0, *v[1:]) for k, v in b.parts.items()}
            r = await b.overview()
            self.assertTrue(r['breadth']['cached'] and r['sectors']['cached'])
            self.assertFalse(r['states']['cached'])
            # Tencent's industries stay for ten minutes, then Eastmoney's take over.
            east = lambda i: dict(f3=i, f14=f'行业{i}', f25=3, f62=4, f104=3, f105=5, f106=1, f109=1, f110=2, f128='乙', f136=5)
            answers['clist/get'] = json.dumps(dict(data=dict(diff=[east(i) for i in range(12)])))
            b.parts = {k: (0, *v[1:]) for k, v in b.parts.items()}
            self.assertEqual((await b.overview())['sectors']['source'], 'qq')
            b.parts = {k: (0, dict(v[1], at=0), v[2]) if v[1] else v for k, v in b.parts.items()}
            r = (await b.overview())['sectors']
            self.assertEqual((r['source'], r['cached'], r['rows'][0]['name'], r['rows'][0]['total']), ('east', False, '行业11', 9))

    async def test_slow_block_does_not_hold_up_the_page(self):
        b = self.board
        async def slow():
            await asyncio.sleep(.3)
            return dict(at=time.time(), markets={}, count=None)
        b.load_states = slow
        old = dict(at=1, markets={'A 股': dict(text='交易中', open=True)}, count=None)
        b.parts['states'] = (time.monotonic()-5, old, False)
        began = time.monotonic()
        self.assertEqual((await b.part('states', 60))['at'], 1)
        self.assertLess(time.monotonic()-began, .1)
        await b.flying['states']
        self.assertNotEqual((await b.part('states', 60))['at'], 1)

    async def test_turnover_compares_the_same_minute(self):
        b = self.board
        today = dt.datetime.now(self.m.CN).replace(hour=10, minute=30, second=5)
        for code, amount in (('sh000001', 6e11), ('sz399001', 7e11)):
            b.quotes[code] = dict(ts=today.timestamp(), more=dict(amount=amount))

        def past(code):
            block = lambda ago, *rows: dict(date=(today-dt.timedelta(days=ago)).strftime('%Y%m%d'), data=[f'{t} 1 1 {v}' for t, v in rows])
            return json.dumps(dict(data={code: dict(data=[block(0, ('0930', 1)), block(1, ('0930', 1e11), ('1030', 5e11), ('1500', 9e11)),
                                                          block(2, ('0930', 1e11), ('1500', 8e11))])}))
        with patch.object(b, 'fetch', AsyncMock(side_effect=[past('sh000001'), past('sz399001')])):
            r = await b.load_turnover()
            self.assertEqual((r['amount'], r['same'], r['done'], r['clock']), (1.3e12, 1e12, False, '10:30'))
            self.assertEqual([d[1] for d in r['days']], [1.6e12, 1.8e12])
            self.assertEqual((await b.load_turnover())['same'], 1e12)    # finished days are asked for once
        # Without the days before, today's total still stands, and the history is tried again after a minute.
        b.past = '', {}
        b.expiry.clear()
        with patch.object(b, 'fetch', AsyncMock(side_effect=ValueError)) as fetch:
            r = await b.load_turnover()
            self.assertEqual((r['amount'], r['same'], r['days']), (1.3e12, None, []))
            await b.load_turnover()
            self.assertEqual(fetch.await_count, 2)
        b.quotes['sz399001'] = dict(ts=today.timestamp()-86400, more=dict(amount=7e11))
        with self.assertRaises(ValueError):
            await b.load_turnover()

    async def test_overview_instruments_can_be_charted(self):
        b = self.board
        await b.save(dict(rev=0, watch=['usMSFT']))
        with patch.object(b, 'candles', AsyncMock(return_value=[(d, 1, 1, 1) for d in self.days(3)])):
            self.assertEqual((await b.chart('hkHSTECH', 'day'))['points'][-1][1], 1)
        for code, period in (('usAAPL', 'k'), ('sh000001', 'x')):
            with self.subTest(code=code), self.assertRaises(ValueError):
                await b.chart(code, period)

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
                    self.assertIsNone(res['states'])        # no network here: the page simply shows no state
                    res=await (await cli.get(path+'/overview',headers=headers)).json()
                    self.assertEqual((res['ok'],res['rev'],res['breadth']),(True,1,None))
                    self.assertEqual(res['items'][0]['code'],'sh000001')
                    res=await (await cli.get(path+'/futures',headers=headers)).json()
                    self.assertEqual([q['code'] for q in res['items']],list(self.m.FUTURES))
                    self.assertNotIn('key',res['config'])
                    self.assertEqual(res['config']['watch'],['usMSFT'])
                    res=await (await cli.get(path+'?focus=jpNKY',headers=headers)).json()
                    self.assertEqual([q['code'] for q in res['related']],['jpNKY'])
                    res=await (await cli.get(path+'?focus=usAAPL',headers=headers)).json()
                    self.assertEqual(res['related'],[])
