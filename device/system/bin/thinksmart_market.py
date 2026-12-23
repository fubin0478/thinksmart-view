"""On-demand market board. Only the watch list and the fixed overview symbols are sent to fixed providers."""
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
# Asked for by the page only: five sessions of minutes, then daily, weekly and monthly bars.
BARS = {'k': ('day', 640), 'w': ('week', 160), 'm': ('month', 120)}
CHARTS = PERIODS + ('5m', *BARS)
# The market overview. These can be opened without being on the watch list.
OVERVIEW = ('sh000001', 'sz399001', 'sz399006', 'sh000688', 'sh000300', 'hkHSI', 'hkHSTECH',
            'us.IXIC', 'us.INX', 'us.DJI', 'XAU', 'AU9999', 'USDCNY')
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


def figures(**raw):
    """Optional figures beside the price. One that is missing or makes no sense is left out, never guessed."""
    out = {}
    for name, value in raw.items():
        try:
            v = float(value)
        except (TypeError, ValueError):
            continue
        # A loss-making company has a negative price/earnings ratio.
        if 0 < v < 1e17 or (name == 'pe' and -1e6 < v < 0):
            out[name] = v
    return out


def quote_figures(src, a, v):
    index = a.unit == '点'

    def cell(i, scale=1):
        try:
            return float(v[i]) * scale
        except (IndexError, ValueError):
            return None

    if src == 'qq':
        if a.group == 'A 股':
            # Turnover is in 10,000 yuan and the market value in 100 million yuan.
            return figures(open=cell(5), amount=cell(37, 1e4), turnover=cell(38), pe=cell(39), ratio=cell(49),
                           cap=cell(45, 1e8), hi52=cell(67), lo52=cell(68),
                           pb=None if index else cell(46), avg=None if index else cell(51))
        if a.group == '港股':
            more = dict(open=cell(5), amount=cell(37, 1e4 if index else 1), hi52=cell(48), lo52=cell(49))
            if not index:
                more.update(turnover=cell(59), pe=cell(39), pb=cell(58), ratio=cell(50), cap=cell(45, 1e8))
            return figures(**more)
        more = dict(open=cell(5), hi52=cell(48), lo52=cell(49))
        if not index:
            more.update(amount=cell(37), turnover=cell(38), pe=cell(39), pb=cell(51), cap=cell(45, 1e8))
        return figures(**more)
    if src != 'sina':
        return {}
    if a.group == 'A 股':
        return figures(open=cell(1), amount=cell(9))
    if a.group == '港股':
        return figures(open=cell(2), amount=cell(11, 1000 if index else 1), hi52=cell(15), lo52=cell(16))
    if a.group == '美股':
        return figures(open=cell(5), hi52=cell(8), lo52=cell(9))
    return figures(open=cell(5 if a.group == '外汇' else 8))


def snapshot(a, src, values, ts, name='', kind='行情', more=None):
    price, prev, high, low = map(num, values)
    # Some sources publish rounded highs/lows and more precise trades.
    if not time.time() - 10*86400 < ts <= time.time()+300 or high < low or not low*.9999 <= price <= high*1.0001:
        raise ValueError
    info = a.info()
    if a.group == '港股' and price >= 10:
        info['digits'] = 2
    if a.code not in CATALOG and name:
        info['name'] = str(name)[:24]
    row = dict(**info, source=src, price=price, prev=prev, high=max(high, price), low=min(low, price),
               ts=int(ts), kind=kind)
    if more:
        row['more'] = more
    return row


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
            row = snapshot(a, src, values, ts, name, kind, quote_figures(src, a, v) if src != 'ths' else None)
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


def session_day(a, ts):
    """The date of the daily bar a quote belongs to."""
    if a.stock or a.group == '数字货币' or a.code == 'AU9999':
        return dt.datetime.fromtimestamp(ts, a.local).date()
    # World metals and currencies start their next day at 18:00 in New York.
    day = (dt.datetime.fromtimestamp(ts, US) + dt.timedelta(hours=6)).date()
    return day + dt.timedelta(days=max(0, 7-day.weekday()) if day.weekday() > 4 else 0)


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
    """Return ordered (trading date or local time, close, high, low[, volume]) points.

    ``intra`` is True for today's minutes, '5d' for the last five sessions and False for daily bars.
    """
    if src == 'qq':
        obj = json.loads(raw)['data'][a.code]
        if intra:
            block = obj['data']
            for day in block if isinstance(block, list) else [block]:
                date = dt.datetime.strptime(day['date'].replace('-', ''), '%Y%m%d').date().isoformat()
                done = 0
                for line in day['data']:
                    # The running total is shares (or lots). Hong Kong indices only make sense as turnover.
                    t, p, total, *amount = line.split()
                    total = float(amount[0] if amount and a.group == '港股' and a.unit == '点' else total)
                    yield date+' '+t[:2]+':'+t[2:4], p, p, p, max(0, total-done)
                    done = max(done, total)
        else:
            for r in obj['day']:
                yield r[0], r[2], r[3], r[4]
    elif src == 'sge':
        info = json.loads(raw)
        if intra:
            if info['heyue'] != 'Au99.99' or len(info['times']) != len(info['data']):
                raise ValueError
            end = dt.datetime.strptime(info['delaystr'], '%Y年%m月%d日 %H:%M:%S')
            # From 20:00 on the exchange gives the next trading day here, on a Friday that is Monday.
            latest = dt.datetime.now(CN).replace(tzinfo=None) + dt.timedelta(minutes=5)
            while end > latest:
                end -= dt.timedelta(days=1)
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
            if intra == '5d':
                for r in data[-200:]:
                    yield r['d'][:16], r['c'], r['h'], r['l']
            elif intra:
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


def thin(data, most):
    """Fewer points for the screen. The last trade always stays, and volume is added up, not dropped."""
    if len(data) <= most:
        return data
    step = (len(data)+most-2) // (most-1)
    body = data[:-1]
    if len(data[0]) < 5:
        return body[::step] + data[-1:]
    return [(*body[i][:4], sum(p[4] for p in body[i:i+step])) for i in range(0, len(body), step)] + data[-1:]


def clean_points(src, a, raw, intra):
    points = {}
    today = dt.datetime.now(a.local).date()
    for t, p, h, l, *volume in series(src, a, raw, intra):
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
        points[t] = (p, h, l, *volume)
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
    elif intra == '5d':
        # At most 96 points a session, so every session keeps its last trade.
        days = {}
        for p in data:
            days.setdefault(p[0][:10], []).append(p)
        if len(days) < 2:
            raise ValueError
        return [p for d in sorted(days)[-5:] for p in thin(days[d], 96)]
    elif a.stock:
        data = [p for p in data if p[0][:10] == data[-1][0][:10]]
    elif a.group == '数字货币':
        # Keep the chart and the daily percentage on the same UTC session.
        data = [p for p in data if p[0][:10] == data[-1][0][:10]]
    elif a.code == 'AU9999':
        # One trading day runs from 20:00 to 15:30. A backup source also sends the days before it.
        for i in range(len(data)-1, 0, -1):
            if data[i-1][0][11:] < '19:00' <= data[i][0][11:] and data[i-1][0][11:] > '09:00':
                data = data[i:]
                break
    if len(data) < 2:
        raise ValueError
    return thin(data, 480) if intra else data[-36:]


def history_url(src, a, intra):
    if intra == '5d':
        return five_day_url(src, a)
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


def five_day_url(src, a):
    if src == 'qq':
        return 'https://web.ifzq.gtimg.cn/appstock/app/'+('dayus' if a.group == '美股' else 'day')+'/query?code='+a.code
    if src == 'east':
        # Half-hour bars for shares, hourly for metals that trade around the clock.
        klt, count = (30, 80) if a.stock else (60, 130)
        return ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=' + a.east +
                f'&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55&fqt=0&end=20500101&klt={klt}&lmt={count}')
    if src == 'sina' and a.code in ('XAU', 'XAG'):
        return ('https://gu.sina.cn/ft/api/jsonp.php/var%20m=/GlobalService.getMink?symbol='+a.code+'&type=60')
    if src == 'sina' and a.group == '外汇':
        return ('https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var%20m=/NewForexService.'
                'getMinKline?symbol='+a.sina+'&scale=60&datalen=130')
    if src == 'sina' and a.group == 'A 股':
        return ('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol='+a.code+
                '&scale=15&ma=no&datalen=80')
    if src == 'yahoo':
        return ('https://query1.finance.yahoo.com/v8/finance/chart/'+quote(a.yahoo, safe='')+
                '?interval=30m&range=5d')
    if src == 'coinbase':
        return 'https://api.exchange.coinbase.com/products/'+a.yahoo+'/candles?granularity=3600'
    raise ValueError


def bars_url(src, a, span):
    if src == 'qq':
        unit, count = BARS[span]
        market = {'港股': 'hk', '美股': 'us'}.get(a.group, '')
        return (f'https://web.ifzq.gtimg.cn/appstock/app/{market}fqkline/get?param={a.code},{unit},,,{count},qfq')
    if src == 'east':
        return ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=' + a.east +
                '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56&fqt=1&end=20500101&klt=101&lmt=640')
    if src == 'sina' and a.group == 'A 股':
        return ('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol='+a.code+
                '&scale=240&ma=no&datalen=640')
    if src == 'sina' and a.stock:
        raise ValueError
    if src == 'yahoo':
        return ('https://query1.finance.yahoo.com/v8/finance/chart/'+quote(a.yahoo, safe='')+
                '?interval=1d&range=2y')
    return history_url(src, a, False)


def ohlc(src, a, raw):
    """Yield (date, open, high, low, close, volume or None). Volume is not published for metals and FX."""
    if src == 'qq':
        for r in [v for k, v in json.loads(raw)['data'][a.code].items()
                  if k in ('day', 'week', 'month', 'qfqday', 'qfqweek', 'qfqmonth') and v][0]:
            yield r[0], r[1], r[3], r[4], r[2], r[5]
    elif src == 'sge':
        for r in json.loads(raw)['time']:
            yield r[0], r[1], r[4], r[3], r[2], None
    elif src == 'east':
        obj = json.loads(raw)['data']
        if str(obj['market'])+'.'+str(obj['code']) != a.east:
            return
        for line in obj['klines']:
            t, o, c, h, l, v, *_ = line.split(',')
            yield t, o, h, l, c, v if a.stock else None
    elif src == 'sina' and a.group == '外汇':
        for line in _jsonp(raw).split('|'):
            if line:
                t, o, l, h, c, *_ = line.split(',')
                yield t, o, h, l, c, None
    elif src == 'sina':
        metal = a.code in ('XAU', 'XAG')
        for r in _jsonp(raw) if metal else json.loads(raw):
            yield (r['date'] if metal else r['day'][:10], r['open'], r['high'], r['low'], r['close'],
                   None if metal else r['volume'])
    elif src == 'yahoo':
        obj = json.loads(raw)['chart']['result'][0]
        symbol = obj['meta']['symbol']
        if symbol != a.yahoo and not (a.code == 'USDCNY' and symbol == 'USDCNY=X'):
            return
        q = obj['indicators']['quote'][0]
        for t, *row in zip(obj['timestamp'], q['open'], q['high'], q['low'], q['close'], q['volume'], strict=True):
            if None not in row[:4]:
                yield (dt.datetime.fromtimestamp(t, a.local).date().isoformat(), *row[:4],
                       row[4] if a.stock else None)
    elif src == 'coinbase':
        for t, l, h, o, c, v, *_ in reversed(json.loads(raw)):
            yield dt.datetime.fromtimestamp(t, UTC).date().isoformat(), o, h, l, c, v


def clean_bars(src, a, raw, span):
    """Checked bars, oldest first. Weeks and months are built here when the source only has days."""
    today = dt.datetime.now(a.local).date()
    rows = {}
    for day, o, h, l, c, v in ohlc(src, a, raw):
        day = _day(day)
        if day > today.isoformat():
            continue
        try:
            o, h, l, c, v = num(o), num(h), num(l), num(c), float(v or 0)
            # Rounded feeds may leave the open or close a hair outside the day's range.
            if h*1.0005 < max(o, c) or l*.9995 > min(o, c):
                raise ValueError
        except (TypeError, ValueError):
            # Today's bar may still be empty before the open. Any other broken bar ends the usable
            # history: skipping it would hide a gap. Early adjusted prices can even be negative.
            if day != today.isoformat():
                rows.clear()
            continue
        rows[day] = [day, o, max(h, o, c), min(l, o, c), c, v if 0 <= v < 1e17 else 0]
    data = [rows[d] for d in sorted(rows)]
    ready = src == 'qq'
    if not data or (today - dt.date.fromisoformat(data[-1][0])).days > (10 if not ready or span == 'k' else 40):
        raise ValueError
    if not ready or span == 'k':
        # Never join two stretches of history that lie more than two months apart.
        for i in range(len(data)-1, 0, -1):
            if (dt.date.fromisoformat(data[i][0]) - dt.date.fromisoformat(data[i-1][0])).days > 60:
                data = data[i:]
                break
    if span != 'k' and not ready:
        groups = {}
        for r in data:
            d = dt.date.fromisoformat(r[0])
            groups.setdefault(d.isocalendar()[:2] if span == 'w' else (d.year, d.month), []).append(r)
        data = [[g[-1][0], g[0][1], max(r[2] for r in g), min(r[3] for r in g), g[-1][4], sum(r[5] for r in g)]
                for g in groups.values()]
    if len(data) < 2:
        raise ValueError
    return data[-BARS[span][1]:]


def summarize(data, period, src, cached):
    if period in ('day', '5m'):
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
                low=min(x[3] for x in rows), points=[[r[0], r[1], *r[4:]] for r in rows])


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
        self.parts = {}
        self.past = ('', {})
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

    async def exchange(self, a):
        """Tencent's history needs the exchange suffix of a US share, e.g. usAAPL.OQ."""
        if a.group != '美股' or a.unit == '点':
            return a
        ticker = self.quotes.get(a.code, {}).get('ticker')
        if not ticker:
            # A preferred non-Tencent snapshot doesn't carry the exchange suffix.
            match = await self.bulk('qq', '', [a])
            ticker = match.get(a.code, {}).get('ticker')
        if not ticker:
            raise ValueError
        return replace(a, code=ticker)

    async def candles(self, src, a, intra):
        if src == 'qq' and intra is not True:
            a = await self.exchange(a)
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
                t, volume, _, price = item.split(',')
                clock = dt.time.fromisoformat(t)
                if clock > ref.time() and (dt.datetime.combine(ref.date(), clock, US).timestamp() > q['ts']+300):
                    raise ValueError
                p = num(price)
                rows.append((ref.date().isoformat()+' '+t[:5], p, p, p, max(0, float(volume))))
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

    def items(self, codes=None):
        result = []
        now = time.time()
        for code in codes or self.cfg['watch']:
            a = asset(code)
            q = self.quotes.get(code)
            if q:
                ts = q['ts']
                local = dt.datetime.fromtimestamp(ts, self.local_tz())
                label = (dt.datetime.fromtimestamp(ts, a.local).strftime('%m-%d') if q['kind'] == '日线'
                         else local.strftime('%m-%d %H:%M'))
                status = ('缓存' if q.get('cached') else
                          ('旧日线' if q['kind'] == '日线' else '延迟') if stale(a, q, now) else q['kind'])
                result.append(dict(q, label=label, status=status, day=session_day(a, ts).isoformat()))
            else:
                result.append(a.info())
        return result

    async def refresh(self, codes=None):
        rev = self.rev
        async with self.batch_lock:
            if rev != self.rev:
                return
            due = []
            states = {}
            now = time.time()
            for c in codes or self.cfg['watch']:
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
                    for period in CHARTS:
                        self.series.pop((c, period), None)
                elif changed_session or (c in fresh and prior and fresh[c]['source'] != prior['source']):
                    # On recovery or a session boundary recheck the chart now,
                    # retaining the same day's bars if the feed is still down.
                    for period in CHARTS:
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
        if code not in self.cfg['watch'] and code not in OVERVIEW or period not in CHARTS:
            raise ValueError('请选择自选品种与周期')
        if period in BARS:
            return await self.bars(code, period)
        a, rev = asset(code), self.rev
        intra = {'day': True, '5m': '5d'}.get(period, False)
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
            if intra == '5d' and a.code in ('XAU', 'XAG'):
                # Same hourly bars, a fifteenth of the size.
                candidates.sort(key=lambda s: s != 'east' if self.cfg['source'] != 'sina' else s != 'sina')
            if a.group == '美股':
                if intra is not True and 'sina' in candidates:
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
                    if intra is True and ref and not ref.get('cached') and ref['kind'] != '日线':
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

    async def bars(self, code, span):
        """Daily, weekly or monthly bars with open, high, low, close and volume."""
        a, rev, k = asset(code), self.rev, (code, span)
        async with self.locks.setdefault(k, asyncio.Lock()):
            if rev != self.rev:
                return None
            until, rows, src, cached, adjusted = self.series.get(k, (0, None, '', True, False))
            if time.monotonic() >= until:
                candidates = sources(a, self.cfg['source'], True)
                if a.code in ('XAU', 'XAG') and self.cfg['source'] != 'sina':
                    # Sina answers with twenty years of days at once.
                    candidates.sort(key=lambda s: s != 'east')
                deadline = time.monotonic() + REQUEST_BUDGET
                cached = True
                for candidate in candidates:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or rev != self.rev:
                        break
                    try:
                        fresh = await asyncio.wait_for(self.span_bars(candidate, a, span), min(remaining, 5.0))
                    except _BAD:
                        continue
                    if not rows or fresh[0][-1][0] >= rows[-1][0]:
                        (rows, adjusted), src, cached = fresh, candidate, False
                        break
                if rev != self.rev:
                    return None
                ttl = 60 if cached else 600 if src != candidates[0] or trading(a, time.time()) else 3600
                self.series[k] = (time.monotonic()+ttl, rows, src, cached, adjusted)
            return dict(source=src, cached=cached, period=span, adjusted=adjusted, bars=rows) if rows else None

    async def span_bars(self, src, a, span):
        if src == 'qq':
            a = await self.exchange(a)
        urls = [bars_url(src, a, span)]
        if src == 'coinbase':
            # One answer covers 350 days, just short of the full year the page compares with.
            today = dt.datetime.now(UTC).date()
            urls.append(f'{urls[0]}&start={today-dt.timedelta(640)}T00:00:00Z&end={today-dt.timedelta(345)}T00:00:00Z')
        raw, *older = await asyncio.gather(*(self.fetch(src, u) for u in urls), return_exceptions=True)
        if isinstance(raw, BaseException):
            raise raw
        if older and isinstance(older[0], str):
            raw = json.dumps(json.loads(raw) + json.loads(older[0]))
        # Shares are shown with dividends and splits taken out; an index has neither.
        adjusted = a.unit != '点' and a.stock and (src == 'east' or (src == 'qq' and '"qfq' in raw))
        return clean_bars(src, a, raw, span), adjusted

    async def part(self, name, ttl):
        """One block of the overview. A source that fails leaves the last good block, marked as cached."""
        async with self.locks.setdefault(('part', name), asyncio.Lock()):
            until, data, cached = self.parts.get(name, (0, None, False))
            if time.monotonic() >= until:
                try:
                    data, cached = await asyncio.wait_for(getattr(self, 'load_'+name)(), 8.0), False
                except _BAD:
                    cached, ttl = True, 60
                self.parts[name] = (time.monotonic()+ttl, data, cached)
            return dict(data, cached=cached) if data else None

    async def load_states(self):
        """Whether each exchange is open right now, holidays included, and how many shares rose or fell."""
        raw = await self.fetch('qq', 'https://qt.gtimg.cn/q=marketStat,bkqtRank_A_sh,bkqtRank_A_sz')
        rows = dict(re.findall(r'v_(\w+)="([^"\n]+)"', raw))
        says = {m: (text, state == 'open') for m, state, text in
                re.findall(r'\|([A-Z]+)_(open|close)_([\u4e00-\u9fff]{2,6})', rows['marketStat'])}
        extra = [says[k] for k in ('USB', 'USA', 'USN') if says.get(k, ('', False))[1]]
        if extra and 'US' in says and not says['US'][1]:
            # Trading before or after hours: say so, but the exchange itself is not open.
            says['US'] = (extra[0][0], False)
        out = {k: dict(text=says[m][0], open=says[m][1]) for k, m in (('A 股', 'SH'), ('港股', 'HK'), ('美股', 'US'))
               if m in says}
        sh, sz = (rows.get('bkqtRank_A_'+x, '').split('~') for x in ('sh', 'sz'))
        try:
            up, flat, down = (int(sh[i])+int(sz[i]) for i in (2, 3, 4))
        except (IndexError, ValueError):
            up = flat = down = 0
        return dict(markets=out, count=[up, flat, down] if up+flat+down > 1000 else None)

    async def load_breadth(self):
        """How many A shares moved by how much. Bucket 11 is limit up, -11 limit down, 1 is 0 to 1 %."""
        # This is the fixed parameter of Eastmoney's own public page, not an account key.
        raw = await self.fetch('east', 'https://push2ex.eastmoney.com/getTopicZDFenBu'
                                       '?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt')
        data = json.loads(raw)['data']
        day = dt.datetime.strptime(str(data['qdate']), '%Y%m%d').date()
        if not 0 <= (dt.datetime.now(CN).date() - day).days <= 12:
            raise ValueError
        found = {int(k): int(n) for item in data['fenbu'] for k, n in item.items()}
        bins = [max(0, found.get(i, 0)) for i in range(-11, 12)]
        if sum(bins) < 1000:
            raise ValueError
        return dict(source='east', day=day.isoformat(), bins=bins)

    async def load_sectors(self):
        """All 31 first-level industries, strongest first."""
        raw = await self.fetch('qq', 'https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank?board_type=hy'
                                     '&sort_type=priceRatio&direct=down&offset=0&count=40')
        rows = []
        for r in json.loads(raw)['data']['rank_list']:
            up, total = (int(x) for x in r['zgb'].split('/'))
            rows.append(dict(name=str(r['name'])[:8], pct=float(r['zdf']), up=up, total=total,
                             lead=str(r['lzg']['name'])[:8], lead_pct=float(r['lzg']['zdf']),
                             d5=float(r['zdf_d5']), d20=float(r['zdf_d20']), ytd=float(r['zdf_y']),
                             flow=float(r['zljlr'])*1e4))
        if len(rows) < 10 or any(abs(r['pct']) > 30 for r in rows):
            raise ValueError
        return dict(source='qq', rows=sorted(rows, key=lambda r: -r['pct'])[:32])

    async def load_turnover(self):
        """Turnover of both mainland exchanges, against the same minute of the session before."""
        codes = 'sh000001', 'sz399001'
        now = [self.quotes[c] for c in codes]
        day, *other = {quote_day(asset(c), q).isoformat() for c, q in zip(codes, now)}
        if other:
            raise ValueError
        if self.past[0] != day:
            # Finished sessions never change, so one look a day is enough.
            past = {}
            for c, raw in zip(codes, await asyncio.gather(*(
                    self.fetch('qq', five_day_url('qq', asset(c))) for c in codes))):
                for block in json.loads(raw)['data'][c]['data']:
                    date = _day(dt.datetime.strptime(block['date'], '%Y%m%d').date())
                    if date < day:
                        past.setdefault(date, []).append([(line[:4], float(line.split()[3])) for line in block['data']])
            self.past = day, {d: v for d, v in sorted(past.items()) if len(v) == 2}
        clock = dt.datetime.fromtimestamp(min(q['ts'] for q in now), CN).strftime('%H%M')
        days = [[d, sum(minutes[-1][1] for minutes in both)] for d, both in self.past[1].items()]
        last = next(reversed(self.past[1].values()), [])
        same = sum(max((v for t, v in minutes if t <= clock), default=0) for minutes in last)
        return dict(source='qq', day=day, amount=sum(q['more']['amount'] for q in now), days=days[-4:],
                    same=same or None, clock=clock[:2]+':'+clock[2:], done=clock >= '1500')

    async def overview(self):
        now = time.time()
        live = trading(asset('sh000001'), now)
        ttl = max(60, self.cfg['refresh']) if live else 600
        states, breadth, sectors, _ = await asyncio.gather(
            self.part('states', 60), self.part('breadth', ttl), self.part('sectors', ttl), self.refresh(OVERVIEW))
        return dict(items=self.items(OVERVIEW), states=states, breadth=breadth, sectors=sectors,
                    turnover=await self.part('turnover', ttl))
