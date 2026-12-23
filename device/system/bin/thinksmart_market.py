"""On-demand market board. Only selected instruments are sent to fixed providers."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import aiohttp

CN, HK, US = (ZoneInfo(z) for z in ('Asia/Shanghai', 'Asia/Hong_Kong', 'America/New_York'))
UTC = dt.timezone.utc
SOURCES = {'auto': '自动选择', 'sina': '新浪财经', 'qq': '腾讯财经', 'east': '东方财富',
           'ths': '同花顺', 'yahoo': 'Yahoo 财经', 'coinbase': 'Coinbase', 'sge': '上海黄金交易所',
           'goldapi': 'Gold API'}
DEFAULTS = ('sh000001', 'hkHSI', 'us.IXIC', 'XAU', 'USDCNY', 'sh000300')
MAX_WATCH = 8
PERIODS = ('day', '5d', '1mo')
# Leave time for the client (16 s) to render partial results and cached rows.
REQUEST_BUDGET = 11.0


@dataclass(frozen=True)
class Asset:
    code: str
    name: str
    group: str
    unit: str
    sina: str
    east: str = ''
    yahoo: str = ''
    digits: int = 2

    @property
    def local(self):
        return {'美股': US, '港股': HK, '数字货币': UTC}.get(self.group, CN)

    @property
    def stock(self):
        return self.group in ('A 股', '港股', '美股')

    @property
    def ths(self):
        return self.code[2:] + '.' + self.code[:2].upper()

    def info(self):
        return dict(code=self.code, name=self.name, group=self.group, unit=self.unit, digits=self.digits)


def equity(code, name='', index=False, east='', yahoo=''):
    prefix, symbol = code[:2], code[2:]
    group, unit = {'sh': ('A 股', '元'), 'sz': ('A 股', '元'),
                   'hk': ('港股', '港元'), 'us': ('美股', '美元')}[prefix]
    if group == 'A 股':
        east = ('1.' if prefix == 'sh' else '0.') + symbol
        yahoo = yahoo or symbol + ('.SS' if prefix == 'sh' else '.SZ')
    if group == '港股' and not index:
        east, yahoo = '116.' + symbol, symbol.lstrip('0').zfill(4) + '.HK'
    if group == '美股' and not index:
        yahoo = symbol
    sina = 'gb_' + symbol.lower().lstrip('.') if prefix == 'us' else code
    return Asset(code, name or symbol, group, '点' if index else unit, sina, east, yahoo,
                 3 if group == '港股' and not index else 2)


CATALOG = {v.code: v for v in (
    equity('sh000001', '上证指数', True), equity('sh000300', '沪深300', True),
    equity('sz399001', '深证成指', True), equity('sz399006', '创业板指', True),
    equity('sh000688', '科创50', True), equity('sh000016', '上证50', True),
    equity('hkHSI', '恒生指数', True, '100.HSI', '^HSI'),
    equity('hkHSTECH', '恒生科技', True, '124.HSTECH', '^HSTECH'),
    equity('us.IXIC', '纳斯达克综合', True, '', '^IXIC'),
    equity('us.INX', '标普500', True, '100.SPX', '^GSPC'),
    equity('us.DJI', '道琼斯', True, '100.DJIA', '^DJI'),
    Asset('XAU', '现货黄金', '贵金属', '美元/盎司', 'hf_XAU', '122.XAU'),
    Asset('XAG', '现货白银', '贵金属', '美元/盎司', 'hf_XAG', '122.XAG', digits=3),
    Asset('AU9999', '沪金 Au99.99', '贵金属', '元/克', 'gds_AU9999', '118.AU9999'),
    Asset('USDCNY', '美元兑人民币', '外汇', '元/美元', 'fx_susdcny', yahoo='CNY=X', digits=4),
    Asset('EURCNY', '欧元兑人民币', '外汇', '元/欧元', 'fx_seurcny', yahoo='EURCNY=X', digits=4),
    Asset('HKDCNY', '港元兑人民币', '外汇', '元/港元', 'fx_shkdcny', yahoo='HKDCNY=X', digits=5),
    Asset('JPYCNY', '日元兑人民币', '外汇', '元/日元', 'fx_sjpycny', yahoo='JPYCNY=X', digits=6),
    equity('sh600519', '贵州茅台'), equity('sz000001', '平安银行'), equity('sz300750', '宁德时代'),
    equity('hk00700', '腾讯控股'), equity('hk09988', '阿里巴巴'),
    equity('usAAPL', '苹果'), equity('usNVDA', '英伟达'), equity('usTSLA', '特斯拉'),
    Asset('BTC', '比特币', '数字货币', '美元', '', yahoo='BTC-USD'),
    Asset('ETH', '以太坊', '数字货币', '美元', '', yahoo='ETH-USD'),
)}


def asset(code):
    if isinstance(code, str):
        if code in CATALOG:
            return CATALOG[code]
        if re.fullmatch(r'(sh6[0-9]{5}|sz[03][0-9]{5}|hk[0-9]{5}|us[A-Z]{1,5})', code):
            return equity(code)
    raise ValueError('请使用沪深、港股或美股代码')


def settings(raw, old=None):
    old = old or {}
    codes = raw.get('watch', list(DEFAULTS))
    if not isinstance(codes, list) or not 1 <= len(codes) <= MAX_WATCH:
        raise ValueError(f'请保留 1 至 {MAX_WATCH} 个自选品种')
    for code in codes:
        asset(code)
    if len(set(codes)) != len(codes):
        raise ValueError('自选品种重复')
    out = {'watch': codes}
    for k, allowed in [('primary', codes), ('source', [name for name in SOURCES if name not in ('coinbase', 'sge', 'goldapi')]), ('refresh', (30, 60, 120, 300)),
                       ('rotate', (0, 15, 30, 60)), ('color', ('red', 'green')), ('period', PERIODS)]:
        v = raw.get(k, allowed[0])
        if type(v) is not type(allowed[0]) or v not in allowed:
            raise ValueError('行情选项无效，请刷新后重试')
        out[k] = v
    if 'key' in raw and not isinstance(raw['key'], str):
        raise ValueError('同花顺密钥格式不正确')
    key = raw.get('key') or old.get('key', '')
    if raw.get('forget') is True:
        key = ''
    if not isinstance(key, str) or (key and not re.fullmatch(r'[!-~]{8,512}', key)):
        raise ValueError('同花顺密钥格式不正确')
    if out['source'] == 'ths' and not key:
        raise ValueError('请先填写同花顺 API Key')
    out['key'] = key
    return out


def num(value):
    if isinstance(value, bool):
        raise ValueError
    v = float(value)
    if not 0 < v < 1e10:
        raise ValueError
    return v


def stamp(text, tz):
    v = str(text).strip().replace('/', '-')
    fmt = '%Y%m%d%H%M%S' if v.isdigit() else ('%Y-%m-%d %H:%M' if len(v) == 16 else '%Y-%m-%d %H:%M:%S')
    return int(dt.datetime.strptime(v, fmt).replace(tzinfo=tz).timestamp())


def snapshot(a, src, values, ts, name='', kind='行情'):
    price, prev, high, low = map(num, values)
    # Some sources publish rounded highs/lows and more precise trades.
    if not time.time() - 10*86400 < ts <= time.time()+300 or high < low or not low*.9999 <= price <= high*1.0001:
        raise ValueError
    info = a.info()
    if a.code not in CATALOG and name:
        info['name'] = str(name)[:24]
    return dict(**info, source=src, price=price, prev=prev, high=max(high, price), low=min(low, price),
                ts=int(ts), kind=kind)


_BAD = (IndexError, ValueError, TypeError, KeyError, OverflowError, AttributeError,
        OSError, RecursionError, aiohttp.ClientError, asyncio.TimeoutError)


def sina_us_time(fields):
    # v[3] tracks updates, including premarket. v[1] is the *regular* price
    # and its trading date and time are in v[25]. Infer the year across Jan 1.
    update = dt.datetime.fromtimestamp(stamp(fields[3], CN), US)
    match = re.fullmatch(r'([A-Za-z]{3})\s+(\d{1,2})\s+(\d{1,2}):(\d{2})(AM|PM)\s+(E[DS]?T)',
                         fields[25].strip())
    if not match:
        raise ValueError
    month, day, hour, minute, meridiem, zone = match.groups()
    month = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split().index(month) + 1
    if not 1 <= int(hour) <= 12:
        raise ValueError
    hour = int(hour) % 12 + (12 if meridiem == 'PM' else 0)
    year = update.year - (month == 12 and update.month == 1)
    quote_time = dt.datetime(year, month, int(day), hour, int(minute), tzinfo=US)
    if (zone not in ('ET', quote_time.tzname()) or quote_time.weekday() >= 5 or
            quote_time > update + dt.timedelta(minutes=5)):
        raise ValueError
    return int(quote_time.timestamp())


def parse_batch(src, payload, assets):
    """A bad, empty or reordered symbol must not affect its neighbours."""
    results = {}
    if src == 'ths':
        data = json.loads(payload)
        if type(data.get('code')) is not int or data['code'] != 0:
            return {}
        block = data['data']
        rows = {i['thscode']: i for i in block['item'] if isinstance(i, dict) and isinstance(i.get('thscode'), str)}
    else:
        rows = dict(re.findall(r'(?:var hq_str_|v_)([a-zA-Z0-9_.]+)="([^"\n]+)"', payload))
    for a in assets:
        try:
            kind, name = '行情', ''
            if src == 'ths':
                v = rows[a.ths]
                values = [v[k] for k in ('last_price', 'prev_price', 'high_price', 'low_price')]
                ts, kind = int(block['timestamp']) // 1000, '快照'
            elif src == 'qq':
                v = rows[a.code].split('~')
                symbol = a.code[2:]
                if v[2] != symbol and not (a.group == '美股' and v[2].startswith(symbol+'.')):
                    continue
                name, ts = v[1], stamp(v[30], a.local)
                values = v[3], v[4], v[33], v[34]
            else:
                v = rows[a.sina].split(',')
                if a.group == 'A 股':
                    name, ts = v[0], stamp(v[30]+' '+v[31], CN)
                    values = v[3], v[2], v[4], v[5]
                elif a.group == '港股':
                    name, ts = v[1], stamp(v[17]+' '+v[18], HK)
                    values = v[6], v[3], v[4], v[5]
                elif a.group == '美股':
                    name, ts = v[0], sina_us_time(v)
                    values = v[1], v[26], v[6], v[7]
                    kind = '快照'
                elif a.group == '外汇':
                    ts = stamp(v[17]+' '+v[0], CN)
                    values = v[8], v[3], v[6], v[7]
                else:
                    ts = stamp(v[12]+' '+v[6], CN)
                    values = v[0], v[7], v[4], v[5]
            row = snapshot(a, src, values, ts, name, kind)
            if src == 'qq' and a.group == '美股' and a.unit != '点':
                # Tencent's historical endpoint needs the exchange suffix.
                if re.fullmatch(re.escape(a.code[2:])+r'\.(OQ|N|A)', v[2]):
                    row['ticker'] = 'us'+v[2]
            results[a.code] = row
        except _BAD:
            continue
    return results


def trading(a, now):
    """Only a polling hint. Holidays and outages are not inferred as live sessions."""
    t = dt.datetime.fromtimestamp(now, a.local)
    m = t.hour * 60 + t.minute
    if a.group == '数字货币':
        return True
    if a.code == 'AU9999':
        return ((t.weekday() < 5 and (540 <= m <= 690 or 810 <= m <= 930 or m >= 1200)) or
                (1 <= t.weekday() <= 5 and m <= 150))
    if not a.stock:
        return t.weekday() != 6 and (t.weekday() != 5 or t.hour < 7)
    if t.weekday() >= 5:
        return False
    if a.local is US:
        return 570 <= m <= 965
    if a.local is HK:
        return 570 <= m <= 720 or 780 <= m <= 970
    return 555 <= m <= 690 or 780 <= m <= 905


def quote_day(a, row):
    return dt.datetime.fromtimestamp(row['ts'], a.local).date()


def expected_day(a, now):
    # A freshness hint only. A weekday may be a holiday or a suspended session.
    local = dt.datetime.fromtimestamp(now, a.local)
    day = local.date()
    if a.group == '数字货币':
        return day
    if (a.stock and local.time() < dt.time(9, 30)) or (not a.stock and local.hour < 7):
        day -= dt.timedelta(days=1)
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return day


def stale(a, row, now):
    return (quote_day(a, row) < expected_day(a, now) or
            (row['kind'] != '日线' and trading(a, now) and now - row['ts'] > 1800))


def gold_closed(now):
    local = dt.datetime.fromtimestamp(now, CN)
    # A Friday night trade may be newer than Friday's daytime close.
    return local.weekday() < 5 and dt.time(15, 30) <= local.time() < dt.time(20, 0)


def quote_order(a, row):
    # Daily bars usually have no time. Au99.99's official day close supersedes
    # the 15:29 last trade, but never the following evening session.
    if a.code == 'AU9999' and row['source'] == 'sge' and row['kind'] == '日线':
        return dt.datetime.combine(quote_day(a, row), dt.time(15, 30), CN).timestamp()
    return row['ts']


def sources(a, pref, chart=False):
    if a.stock:
        ordered = ['qq', 'sina'] if not chart or a.group in ('A 股','美股') else ['qq']
        if a.code in ('usIXIC', 'usINX', 'usDJI') and 'sina' in ordered:
            # The Sina symbols without a dot belong to indices, not equities.
            ordered.remove('sina')
        if not chart and pref == 'ths' and a.group == 'A 股':
            ordered.insert(0, 'ths')
    elif a.group == '数字货币':
        ordered = ['coinbase']
    else:
        ordered = ['sina'] if not chart or a.group == '外汇' or a.code in ('XAU','XAG') else []
    if a.code == 'AU9999':
        ordered.append('sge')
    if a.east:
        ordered.append('east')
    if a.yahoo:
        ordered.append('yahoo')
    if not chart and a.code in ('XAU', 'XAG'):
        ordered.append('goldapi')
    if not chart and a.code == 'AU9999' and pref == 'auto' and gold_closed(time.time()):
        ordered.remove('sge')
        ordered.insert(0, 'sge')
    if pref in ordered:
        ordered.remove(pref)
        ordered.insert(0, pref)
    return ordered


def _jsonp(raw):
    # Only data from the exact callback wrapper, never JavaScript.
    return json.loads(raw.split('var m=(', 1)[1].rsplit(');', 1)[0])


def _day(raw):
    return dt.date.fromisoformat(str(raw)[:10]).isoformat()


def series(src, a, raw, intra):
    """Return ordered (trading date or local time, close, high, low) points."""
    if src == 'qq':
        obj = json.loads(raw)['data'][a.code]
        if intra:
            block = obj['data']
            date = dt.datetime.strptime(block['date'].replace('-', ''), '%Y%m%d').date().isoformat()
            for line in block['data']:
                t, p, *_ = line.split()
                yield date+' '+t[:2]+':'+t[2:4], p, p, p
        else:
            for r in obj['day']:
                yield r[0], r[2], r[3], r[4]
    elif src == 'sge':
        info = json.loads(raw)
        if intra:
            if info['heyue'] != 'Au99.99' or len(info['times']) != len(info['data']):
                raise ValueError
            end = dt.datetime.strptime(info['delaystr'], '%Y年%m月%d日 %H:%M:%S')
            # The exchange lists the evening leg first. Use the supplied update date for
            # the last leg. Do not draw a future daytime quote while the night leg runs.
            for clock, price in zip(info['times'], info['data']):
                if not price or price in ('-', '--', '0'):
                    continue
                t = dt.time.fromisoformat(clock)
                if end.hour >= 19 and t.hour < 19:
                    continue
                stamp_day = end.date()
                if end.hour < 19 and (t.hour >= 19 or t.hour < 4):
                    # Friday's night session crosses into Saturday, even though
                    # the daytime leg is Monday.
                    evening = end.date() - dt.timedelta(days=1)
                    while evening.weekday() >= 5:
                        evening -= dt.timedelta(days=1)
                    stamp_day = evening if t.hour >= 19 else evening + dt.timedelta(days=1)
                if dt.datetime.combine(stamp_day, t) > end:
                    continue
                yield stamp_day.isoformat()+' '+clock[:5], price, price, price
        else:
            for r in info['time'][-36:]:
                yield r[0], r[2], r[4], r[3]
    elif src == 'east':
        obj = json.loads(raw)['data']
        if str(obj['market'])+'.'+str(obj['code']) != a.east:
            return
        for line in obj['klines']:
            t, _, p, h, l, *_ = line.split(',')
            if intra and a.local is US:
                t = dt.datetime.fromtimestamp(stamp(t, CN), US).strftime('%Y-%m-%d %H:%M')
            yield t, p, h, l
    elif src == 'sina':
        if a.code in ('XAU', 'XAG'):
            data = _jsonp(raw)
            if intra:
                for row in data['minLine_1d']:
                    v = row[4:] if len(row) == 10 else row
                    if len(v) == 6:
                        yield v[-1][:16], v[1], v[1], v[1]
            else:
                for r in data[-36:]:
                    yield r['date'], r['close'], r['high'], r['low']
        elif a.group == '外汇':
            data = _jsonp(raw)
            if intra:
                for r in data:
                    yield r['d'][:16], r['c'], r['h'], r['l']
            else:
                for line in data.split('|')[-36:]:
                    if line:
                        t, _, l, h, p, *_ = line.split(',')
                        yield t, p, h, l
        else:
            for r in json.loads(raw):
                yield r['day'][:16 if intra else 10], r['close'], r['high'], r['low']
    elif src == 'yahoo':
        obj = json.loads(raw)['chart']['result'][0]
        meta = obj['meta']
        symbol = meta['symbol']
        if symbol != a.yahoo and not (a.code == 'USDCNY' and symbol == 'USDCNY=X'):
            return
        currency = {'A 股': 'CNY', '港股': 'HKD', '美股': 'USD', '外汇': 'CNY', '数字货币': 'USD'}[a.group]
        if meta.get('currency', currency) != currency:
            return
        q = obj['indicators']['quote'][0]
        last = dt.datetime.fromtimestamp(meta.get('regularMarketTime', 0), a.local).date()
        for t, p, h, l in zip(obj['timestamp'], q['close'], q['high'], q['low'], strict=True):
            date = dt.datetime.fromtimestamp(t, a.local)
            # A null close may be supplied separately on the *same* session's snapshot.
            if not intra and p is None and date.date() == last:
                p = meta.get('regularMarketPrice')
            if not intra or None not in (p, h, l):
                yield date.strftime('%Y-%m-%d %H:%M' if intra else '%Y-%m-%d'), p, h, l
    elif src == 'coinbase':
        for t, l, h, _, p, *_ in reversed(json.loads(raw)):
            yield dt.datetime.fromtimestamp(t, UTC).strftime('%Y-%m-%d %H:%M' if intra else '%Y-%m-%d'), p, h, l


def clean_points(src, a, raw, intra):
    points = {}
    today = dt.datetime.now(a.local).date()
    for t, p, h, l in series(src, a, raw, intra):
        if intra:
            if stamp(t, a.local) > time.time()+60:
                continue
        elif len(t) != 10:
            raise ValueError
        if _day(t) > today.isoformat():
            continue
        if src == 'yahoo' and not intra and None in (p, h, l):
            # Retain missing sessions. Skipping a day silently changes the previous
            # close and the 5-day return. A gap can never be used as a quote.
            points[t] = (None, None, None)
            continue
        p, h, l = num(p), num(h), num(l)
        if not l <= p <= h:
            # Never silently remove an invalid bar and change the previous close.
            raise ValueError
        points[t] = (p, h, l)
    data = [(k, *points[k]) for k in sorted(points)]
    if not data or data[-1][1] is None or (today - dt.date.fromisoformat(data[-1][0][:10])).days > 10:
        raise ValueError
    if not intra:
        # Keep a missing UTC day visible on a 24/7 instrument. Reject spliced
        # feeds (e.g. two isolated Tencent US candles separated by years).
        current = dt.date.fromisoformat(data[-1][0])
        data = [p for p in data if (current - dt.date.fromisoformat(p[0])).days <= 90]
        if a.group == '数字货币':
            by_day = {p[0]: p for p in data}
            start = max(dt.date.fromisoformat(data[0][0]), current - dt.timedelta(days=35))
            dates = [(start + dt.timedelta(days=i)).isoformat() for i in range((current-start).days+1)]
            data = [by_day.get(day, (day, None, None, None)) for day in dates]
    elif a.stock:
        data = [p for p in data if p[0][:10] == data[-1][0][:10]]
    elif a.group == '数字货币':
        # Keep the chart and the daily percentage on the same UTC session.
        data = [p for p in data if p[0][:10] == data[-1][0][:10]]
    if len(data) < 2:
        raise ValueError
    if intra and len(data) > 480:
        return data[:-1:((len(data)+478)//479)] + data[-1:]
    return data[-480 if intra else -36:]


def history_url(src, a, intra):
    if src == 'sge' and a.code == 'AU9999':
        return 'https://www.sge.com.cn/graph/'+('quotations?instid=Au99.99' if intra else 'Dailyhq')
    if src == 'east':
        return ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=' + a.east +
                '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55&fqt=0&end=20500101&klt=' +
                ('5&lmt=288' if intra else '101&lmt=36'))
    if src == 'qq':
        base = 'https://web.ifzq.gtimg.cn/appstock/app/'
        return base + ('minute/query?code=' + a.code if intra else 'fqkline/get?param='+a.code+',day,,,36,')
    if src == 'sina':
        if a.group == '美股':
            return ('https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20m=/'
                    'US_MinlineNService.getMinline?symbol='+a.code[2:]+'&day=1')
        if a.code in ('XAU', 'XAG'):
            return ('https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20m=/GlobalFuturesService.'+
                    ('getGlobalFuturesMinLine' if intra else 'getGlobalFuturesDailyKLine')+'?symbol='+a.code)
        if a.group == '外汇':
            return ('https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var%20m=/NewForexService.' +
                    ('getMinKline?symbol='+a.sina+'&scale=5&datalen=288' if intra else 'getDayKLine?symbol='+a.sina))
        return ('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol='+a.code+
                ('&scale=5&ma=no&datalen=48' if intra else '&scale=240&ma=no&datalen=36'))
    if src == 'yahoo':
        return ('https://query1.finance.yahoo.com/v8/finance/chart/'+quote(a.yahoo, safe='')+
                ('?interval=5m&range=1d' if intra else '?interval=1d&range=3mo'))
    if src == 'coinbase':
        return 'https://api.exchange.coinbase.com/products/'+a.yahoo+'/candles?granularity='+('300' if intra else '86400')
    raise ValueError


def summarize(data, period, src, cached):
    if period == 'day':
        rows, base = data, None
    else:
        end = dt.date.fromisoformat(data[-1][0])
        month = (end.replace(day=1) - dt.timedelta(days=1))
        cutoff = month.replace(day=min(month.day, end.day)).isoformat()
        rows = data[-5:] if period == '5d' else [r for r in data if r[0] > cutoff]
        if len(rows) == len(data) or (period == '5d' and len(rows) != 5):
            raise ValueError
        base = data[-len(rows)-1][1]
        if base is None:
            raise ValueError
    missing = sum(r[1] is None for r in rows)
    rows = [r for r in rows if r[1] is not None]
    if len(rows) < 2:
        raise ValueError
    return dict(source=src, cached=cached, missing=missing, period=period, base=base, high=max(x[2] for x in rows),
                low=min(x[3] for x in rows), points=[[t, p] for t, p, _, _ in rows])


class Board:
    def __init__(self, session, folder: Path, write, local_tz, local_proxy=None):
        self.http = session
        self.local_proxy = local_proxy
        self.path = folder / 'market.json'
        self.write = write
        self.local_tz = local_tz
        self.save_lock = asyncio.Lock()
        self.limit = asyncio.Semaphore(3)
        self.cooldown = {}
        self.diagnostics = {}
        try:
            saved = json.loads(self.path.read_text('utf-8')) if not self.path.is_symlink() else {}
            self.rev = int(saved.get('rev', 0))
            self.cfg = settings(saved)
        except (OSError, ValueError, TypeError, AttributeError):
            self.cfg, self.rev = settings({}), 0
        self.reset()

    def reset(self):
        self.quotes = {}
        self.expiry = {}
        self.session_state = {}
        self.series = {}
        self.locks = {}
        self.batch_lock = asyncio.Lock()

    def public(self):
        return {k: v for k, v in self.cfg.items() if k != 'key'}

    def admin(self):
        return dict(config=self.public(), rev=self.rev, key_saved=bool(self.cfg['key']),
                    watch_limit=MAX_WATCH, catalog=[a.info() for a in CATALOG.values()], sources=SOURCES,
                    diagnostics=self.diagnostics, recent=self.items())

    async def save(self, data):
        async with self.save_lock:
            if type(data.get('rev')) is not int or data['rev'] != self.rev:
                raise ValueError('配置已在别处修改，请重新加载')
            if 'watch' not in data or data.get('action') is not None:
                raise ValueError('未收到自选列表')
            new = settings(data, self.cfg)
            await asyncio.to_thread(self.write, self.path, dict(**new, rev=self.rev+1))
            if new['key'] != self.cfg['key']:
                self.cooldown.pop('ths', None)
            self.diagnostics.clear()
            self.cfg, self.rev = new, self.rev+1
            self.reset()

    async def fetch(self, src, url, key=''):
        # A failed chart server must not silence the independent quote host.
        scope = 'ths' if src == 'ths' else urlsplit(url).hostname
        rev = self.rev
        if max(self.cooldown.get(src, 0), self.cooldown.get(scope, 0)) > time.monotonic():
            raise ValueError
        headers = {'User-Agent': 'Mozilla/5.0 (compatible; ThinkSmart/1.0)'}
        refs = {'sge': 'https://www.sge.com.cn/sjzx/mrhqsj', 'sina': 'https://finance.sina.com.cn/', 'qq': 'https://gu.qq.com/',
                'east': 'https://quote.eastmoney.com/', 'yahoo': 'https://finance.yahoo.com/'}
        if src in refs:
            headers['Referer'] = refs[src]
        if src == 'ths':
            if not key or not url.startswith('https://fuyao.aicubes.cn/api/'):
                raise ValueError
            headers['X-api-key'] = key
        async with self.limit:
            started = time.monotonic()
            if rev != self.rev or max(self.cooldown.get(src, 0), self.cooldown.get(scope, 0)) > started:
                raise ValueError
            result = '连接失败'
            try:
                # Use the screen's existing network route only for these public overseas feeds.
                proxy = None
                if self.local_proxy and src in ('coinbase', 'yahoo'):
                    proxy = await asyncio.to_thread(self.local_proxy, url)
                form = {'instid': 'Au99.99'} if src == 'sge' and url.endswith('/Dailyhq') else None
                async with self.http.request('POST' if form else 'GET', url, data=form, headers=headers,
                                             proxy=proxy, timeout=aiohttp.ClientTimeout(total=3.8),
                                             allow_redirects=False) as r:
                    if r.status != 200:
                        result = 'HTTP '+str(r.status)
                        if rev == self.rev and r.status in (401, 403, 429):
                            self.cooldown[scope] = started + 600
                        raise ValueError
                    raw = bytearray()
                    async for part in r.content.iter_chunked(32768):
                        if len(raw) + len(part) > 750000:
                            raise ValueError
                        raw.extend(part)
                    result = '已连接'
                    return raw.decode('gb18030' if 'hq.sinajs.cn/' in url or 'qt.gtimg.cn/' in url else 'utf-8', 'replace')
            except (OSError, asyncio.TimeoutError, aiohttp.ClientError):
                if rev == self.rev:
                    self.cooldown[scope] = time.monotonic() + 45
                raise ValueError from None
            finally:
                if rev == self.rev:
                    self.diagnostics[src] = dict(status=result, ms=round((time.monotonic()-started)*1000),
                                                 at=int(time.time()))

    async def bulk(self, src, group, assets):
        if src == 'qq':
            url = 'https://qt.gtimg.cn/q=' + ','.join(a.code for a in assets)
        elif src == 'sina':
            url = 'https://hq.sinajs.cn/list=' + ','.join(a.sina for a in assets)
        else:
            kind = 'a-share-index' if group == '点' else 'a-share'
            url = 'https://fuyao.aicubes.cn/api/'+kind+'/prices/snapshot?thscodes='+','.join(a.ths for a in assets)
        rev = self.rev
        try:
            payload = await self.fetch(src, url, self.cfg['key'] if src == 'ths' else '')
        except _BAD:
            return {}
        if rev != self.rev:
            return {}
        try:
            data = parse_batch(src, payload, assets)
        except _BAD:
            data = {}
        if not data and src in self.diagnostics:
            self.diagnostics[src]['status'] = '未返回有效报价'
            if src == 'ths':
                self.diagnostics[src]['status'] = '没有有效快照，请核对密钥和账户权限'
        return data

    async def candles(self, src, a, intra):
        if src == 'qq' and not intra and a.group == '美股' and a.unit != '点':
            ticker = self.quotes.get(a.code, {}).get('ticker')
            if not ticker:
                # A preferred non-Tencent snapshot doesn't carry the exchange suffix.
                match = await self.bulk('qq', '', [a])
                ticker = match.get(a.code, {}).get('ticker')
            if not ticker:
                raise ValueError
            a = replace(a, code=ticker)
        raw = await self.fetch(src, history_url(src, a, intra))
        if src == 'sina' and a.group == '美股':
            # These bars only contain a wall clock. Anchor them to the verified US session,
            # rejecting the previous day's series during the open.
            q = self.quotes.get(a.code, {})
            if q.get('source') not in ('qq', 'sina') or q.get('cached'):
                raise ValueError
            ref = dt.datetime.fromtimestamp(q['ts'], US)
            if ref.weekday() >= 5 or ref.time() < dt.time(9, 30):
                raise ValueError
            rows = []
            for item in _jsonp(raw).strip(';').split(';'):
                t, _, _, price = item.split(',')
                clock = dt.time.fromisoformat(t)
                if clock > ref.time() and (dt.datetime.combine(ref.date(), clock, US).timestamp() > q['ts']+300):
                    raise ValueError
                p = num(price)
                rows.append((ref.date().isoformat()+' '+t[:5], p, p, p))
            if len(rows) < 2 or abs(rows[-1][1]/q['price']-1) > .005:
                raise ValueError
            return rows[-480:]
        return clean_points(src, a, raw, intra)

    async def single(self, src, a):
        try:
            if src == 'goldapi':
                if a.code not in ('XAU', 'XAG'):
                    return {}
                spot = json.loads(await self.fetch(src, 'https://api.gold-api.com/price/'+a.code))
                if spot['symbol'] != a.code or spot['currency'] != 'USD':
                    return {}
                tick = dt.datetime.fromisoformat(spot['updatedAt'].replace('Z', '+00:00'))
                if tick.tzinfo is None or not time.time() - 10*86400 < tick.timestamp() <= time.time()+60:
                    return {}
                # This feed has no session reference or range. Never borrow
                # another provider's baseline to calculate a percentage.
                row = dict(**a.info(), source=src, ts=int(tick.timestamp()), price=num(spot['price']),
                           prev=None, low=None, high=None, kind='仅现价')
                return {a.code: row}
            data = await self.candles(src, a, False)
            day, p, h, l = data[-1]
            # A daily candle is not a tick. Never assign it the time of the HTTP request.
            ts = stamp(day+' 00:00', a.local)
            prev = data[-2][1]
            row = snapshot(a, src, (p, prev, h, l), ts, kind='日线')
            if src == 'coinbase':
                try:
                    url = 'https://api.exchange.coinbase.com/products/'+a.yahoo+'/ticker'
                    tick = json.loads(await self.fetch(src, url))
                    trade = dt.datetime.fromisoformat(tick['time'].replace('Z', '+00:00'))
                    if (trade.tzinfo is not None and trade.astimezone(UTC).date().isoformat() == day
                            and abs(trade.timestamp()-time.time()) <= 300):
                        row = snapshot(a, src, (tick['price'], prev, h, l), trade.timestamp(), kind='快照')
                except _BAD:
                    pass  # Preserve the explicitly labelled daily fallback.
            return {a.code: row}
        except _BAD:
            return {}

    async def resolve(self, assets):
        rev = self.rev
        pending = {a.code: sources(a, self.cfg['source']) for a in assets}
        primary = {code: pool[0] for code, pool in pending.items()}
        deadline = time.monotonic() + REQUEST_BUDGET
        found = {}
        while any(pending.values()) and self.rev == rev:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            groups = {}
            for a in assets:
                pool = pending[a.code]
                if pool:
                    src = pool.pop(0)
                    key = a.unit if src == 'ths' else '' if src in ('sina', 'qq') else a.code
                    groups.setdefault((src, key), []).append(a)
            calls = [self.bulk(s, k, group) if s in ('ths', 'sina', 'qq') else self.single(s, group[0])
                     for (s, k), group in groups.items()]
            # Independently bound each request, including time queued on the
            # shared semaphore. A stalled market cannot discard other results.
            batches = await asyncio.gather(*(asyncio.wait_for(call, min(remaining, 5.0))
                                             for call in calls), return_exceptions=True)
            for batch in batches:
                if isinstance(batch, _BAD):
                    continue
                if isinstance(batch, BaseException):
                    raise batch
                for code, row in batch.items():
                    a = asset(code)
                    when = quote_order(a, row)
                    old = self.quotes.get(code)
                    if old and when < quote_order(a, old):
                        continue
                    if code in found and when <= quote_order(a, found[code]):
                        continue
                    found[code] = dict(row, fallback=row['source'] != primary[code])
                    if not stale(a, row, time.time()):
                        pending[code].clear()
        return found

    def items(self):
        result = []
        now = time.time()
        for code in self.cfg['watch']:
            a = asset(code)
            q = self.quotes.get(code)
            if q:
                ts = q['ts']
                local = dt.datetime.fromtimestamp(ts, self.local_tz())
                label = (dt.datetime.fromtimestamp(ts, a.local).strftime('%m-%d') if q['kind'] == '日线'
                         else local.strftime('%m-%d %H:%M'))
                status = ('缓存' if q.get('cached') else
                          ('旧日线' if q['kind'] == '日线' else '延迟') if stale(a, q, now) else q['kind'])
                result.append(dict(q, label=label, status=status))
            else:
                result.append(a.info())
        return result

    async def refresh(self):
        rev = self.rev
        async with self.batch_lock:
            if rev != self.rev:
                return
            due = []
            states = {}
            now = time.time()
            for c in self.cfg['watch']:
                a = asset(c)
                states[c] = (trading(a, now), c == 'AU9999' and gold_closed(now))
                if self.expiry.get(c, 0) <= time.monotonic() or self.session_state.get(c) != states[c]:
                    due.append(a)
            if not due:
                return
            fresh = await self.resolve(due)
            if rev != self.rev:
                return
            for a in due:
                c = a.code
                prior = self.quotes.get(c)
                changed_session = self.session_state.get(c) != states[c]
                self.session_state[c] = states[c]
                if c in fresh and (not prior or quote_day(a, prior) != quote_day(a, fresh[c])):
                    for period in PERIODS:
                        self.series.pop((c, period), None)
                elif changed_session or (c in fresh and prior and fresh[c]['source'] != prior['source']):
                    # On recovery or a session boundary recheck the chart now,
                    # retaining the same day's bars if the feed is still down.
                    for period in PERIODS:
                        k = c, period
                        if k in self.series:
                            self.series[k] = (0, *self.series[k][1:])
                if c in fresh:
                    self.quotes[c] = fresh[c]
                elif c in self.quotes:
                    self.quotes[c]['cached'] = True
                ttl = self.cfg['refresh']
                if (c in fresh and not states[c][0] and not fresh[c].get('fallback')
                        and not stale(a, fresh[c], time.time())):
                    ttl = max(300, ttl)
                self.expiry[c] = time.monotonic()+ttl

    async def chart(self, code, period):
        if code not in self.cfg['watch'] or period not in PERIODS:
            raise ValueError('请选择自选品种与周期')
        a, rev = asset(code), self.rev
        intra = period == 'day'
        k = code, period
        async with self.locks.setdefault((code, intra), asyncio.Lock()):
            if rev != self.rev:
                return None
            until, data, src, cached = self.series.get(k, (0, None, '', True))
            if time.monotonic() < until:
                return summarize(data, period, src, cached) if data else None
            if not intra:
                # Share valid bars across periods. Cache failure separately so a
                # short history cannot hide a perfectly good 5-day chart.
                other = (code, '5d' if period == '1mo' else '1mo')
                other_until, bars, provider, old = self.series.get(other, (0, None, '', True))
                if (bars and not old and time.monotonic() < other_until and
                        (not data or bars[-1][0] >= data[-1][0])):
                    try:
                        result = summarize(bars, period, provider, False)
                        if not result['missing']:
                            self.series[k] = self.series[other]
                            return result
                    except ValueError:
                        pass
            deadline = time.monotonic() + REQUEST_BUDGET
            cached = True
            best = None
            candidates = sources(a, self.cfg['source'], True)
            if a.group == '美股':
                if not intra and 'sina' in candidates:
                    candidates.remove('sina')
                elif intra and self.cfg['source'] == 'auto' and 'sina' in candidates:
                    # Tencent often returns a single undated point for US intraday.
                    candidates.remove('sina')
                    candidates.insert(0, 'sina')
            for candidate in candidates:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or rev != self.rev:
                    break
                try:
                    fresh = await asyncio.wait_for(self.candles(candidate, a, intra), min(remaining, 5.0))
                    if data and fresh[-1][0] < data[-1][0]:
                        continue
                    summary = summarize(fresh, period, candidate, False)
                    ref = self.quotes.get(code)
                    if ref and a.stock:
                        ref_day = quote_day(a, ref)
                        if ref['source'] == 'ths':
                            ref_day = min(ref_day, expected_day(a, time.time()))
                        if fresh[-1][0][:10] < ref_day.isoformat():
                            continue
                    if intra and ref and not ref.get('cached') and ref['kind'] != '日线':
                        last = stamp(fresh[-1][0], a.local)
                        if trading(a, time.time()) and ref['ts'] - last > 1800:
                            continue
                    # Prefer a complete period, preserving a flagged series
                    # if every alternative fails or only has older sessions.
                    rank = (fresh[-1][0], -summary['missing'])
                    if best is None or rank > best[0]:
                        best = rank, fresh, candidate
                    if not summary['missing']:
                        break
                except _BAD:
                    continue
            if rev != self.rev:
                return None
            if best:
                rank, data, src = best
                cached = False
            ttl = max(60 if intra else (3600 if a.group in ('贵金属', '外汇') else 600), self.cfg['refresh'])
            if not trading(a, time.time()):
                ttl = max(ttl, 600)
            if cached:
                ttl = 60
            elif src != candidates[0] or rank[1] < 0:
                ttl = min(ttl, 120)
            self.series[k] = (time.monotonic()+ttl, data, src, cached)
            try:
                return summarize(data, period, src, cached) if data else None
            except ValueError:
                return None
