"""On-demand market board. Only the watch list and fixed market symbols are sent to fixed providers."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import time
from dataclasses import dataclass, replace
from functools import lru_cache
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
MAX_WATCH = 64
PERIODS = ('day', '5d', '1mo')
# Asked for by the page only: five sessions of minutes, then daily, weekly and monthly bars.
BARS = {'k': ('day', 640), 'w': ('week', 160), 'm': ('month', 120)}
CHARTS = PERIODS + ('5m', *BARS)
# The market overview. These can be opened without being on the watch list.
OVERVIEW = ('sh000001', 'sz399001', 'sz399006', 'sh000688', 'sh000300', 'hkHSI', 'hkHSTECH', 'hkHSCEI',
            'jpNKY', 'krKOSPI', 'krKOSDAQ', 'us.IXIC', 'us.INX', 'us.DJI', 'ukFTSE', 'deDAX', 'frCAC',
            'XAU', 'AU9999', 'USDCNY')
# Local times for the chart axis. Sina's global index *quote* stamps are in Beijing time.
WORLD = {
    '日本': (ZoneInfo('Asia/Tokyo'), 'JPY', ((540, 690), (750, 930))),
    '韩国': (ZoneInfo('Asia/Seoul'), 'KRW', ((540, 930),)),
    '英国': (ZoneInfo('Europe/London'), 'GBP', ((480, 990),)),
    '德国': (ZoneInfo('Europe/Berlin'), 'EUR', ((540, 1050),)),
    '法国': (ZoneInfo('Europe/Paris'), 'EUR', ((540, 1050),)),
}
# Continuous contracts only. For domestic futures the final number is the night close,
# expressed in minutes from the calendar day on which the night session starts.
CONTRACTS = {
    'hf_CL':  ('WTI原油', '能源', '美元/桶', 3, 0),
    'hf_OIL': ('布伦特原油', '能源', '美元/桶', 3, 0),
    'nf_SC0': ('上海原油', '能源', '元/桶', 1, 1590),
    'hf_NG':  ('美国天然气', '能源', '美元/MMBtu', 3, 0),
    'hf_GC':  ('纽约黄金', '贵金属', '美元/盎司', 2, 0),
    'nf_AU0': ('沪金', '贵金属', '元/克', 2, 1590),
    'hf_SI':  ('纽约白银', '贵金属', '美元/盎司', 3, 0),
    'nf_AG0': ('沪银', '贵金属', '元/千克', 0, 1590),
    'nf_I0':  ('铁矿石', '工业品', '元/吨', 1, 1380),
    'nf_RB0': ('螺纹钢', '工业品', '元/吨', 0, 1380),
    'nf_CU0': ('沪铜', '工业品', '元/吨', 0, 1500),
    'nf_AL0': ('沪铝', '工业品', '元/吨', 0, 1500),
    'nf_M0':  ('豆粕', '农产品', '元/吨', 0, 1380),
    'nf_C0':  ('玉米', '农产品', '元/吨', 0, 1380),
}
FUTURES = tuple(CONTRACTS)
FUTURE_API = 'https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20m=/'
# Leave time for the client (16 s) to render partial results and cached rows.
REQUEST_BUDGET = 9.0
# 0 follows the market: every few seconds while it trades, slower while it rests.
REFRESH = (0, 3, 5, 10, 15, 30, 60, 120, 300)
# How many seconds a source may stay silent before the next one is asked as well. The others get one second.
PATIENCE = dict.fromkeys(('yahoo', 'coinbase', 'goldapi', 'sge'), 2.5)
QUOTE_HOST = {'qq': 'qt.gtimg.cn', 'sina': 'hq.sinajs.cn', 'east': 'push2.eastmoney.com', 'ths': 'ths',
              'yahoo': 'query1.finance.yahoo.com', 'coinbase': 'api.exchange.coinbase.com', 'sge': 'www.sge.com.cn',
              'goldapi': 'api.gold-api.com'}
# Minutes of the local day in which prices have to move. trading() adds the auctions around them.
HOURS = {'A 股': ((570, 690), (780, 900)), '港股': ((570, 720), (780, 960)), '美股': ((570, 960),),
         'AU9999': ((0, 150), (540, 690), (810, 930), (1200, 1440))}
# After so many seconds of trading without a new price the next source is asked for a second opinion. Others: 300.
QUIET = {'A 股': 180, '外汇': 900, '点': 90}
BATCHED = 'qq', 'sina', 'east', 'ths'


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
        if self.group in WORLD:
            return WORLD[self.group][0]
        return {'美股': US, '港股': HK, '数字货币': UTC}.get(self.group, CN)

    @property
    def stock(self):
        return self.group in ('A 股', '港股', '美股') or self.group in WORLD

    @property
    def domestic(self):
        return self.group == '期货' and self.code.startswith('nf_')

    @property
    def ths(self):
        return self.code[2:] + '.' + self.code[:2].upper()

    @property
    def qq(self):
        return {'XAU': 'hf_XAU', 'XAG': 'hf_XAG', 'JPYCNY': 'fxJPYCNY'}.get(
            self.code, 'wh'+self.code if self.group == '外汇' else self.code)

    @property
    def secids(self):
        """Eastmoney's symbols. Which of the three US exchanges lists a share is only known from the answer."""
        if self.east or self.group != '美股' or self.unit == '点':
            return [self.east] if self.east else []
        return [n+self.code[2:] for n in ('105.', '106.', '107.')]

    def info(self):
        data = dict(code=self.code, name=self.name, group=self.group, unit=self.unit, digits=self.digits)
        if self.group == '期货':
            data.update(category=CONTRACTS[self.code][1], basis='昨结' if self.domestic else '前值')
        if self.group in WORLD:
            data['hours'] = WORLD[self.group][2]
        return data


@lru_cache(maxsize=192)  # Asset is immutable. Reuse symbols across ticks and charts.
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
    equity('hkHSCEI', '恒生国企', True, '100.HSCEI', '^HSCE'),
    Asset('jpNKY', '日经225', '日本', '点', 'b_NKY', '100.N225', '^N225'),
    Asset('krKOSPI', '韩国综合', '韩国', '点', 'b_KOSPI', '100.KS11', '^KS11'),
    Asset('krKOSDAQ', '韩国KOSDAQ', '韩国', '点', 'b_KOSDAQ', '', '^KQ11'),
    Asset('ukFTSE', '英国富时100', '英国', '点', 'b_FTSE', '100.FTSE', '^FTSE'),
    Asset('deDAX', '德国DAX', '德国', '点', 'b_DAX', '100.GDAXI', '^GDAXI'),
    Asset('frCAC', '法国CAC40', '法国', '点', 'b_CAC', '100.FCHI', '^FCHI'),
    *(Asset(code, name, '期货', unit, code, digits=digits)
      for code, (name, _, unit, digits, _) in CONTRACTS.items()),
    # Eastmoney calls the Nasdaq Composite NDX (its Nasdaq-100 is NDX100).
    equity('us.IXIC', '纳斯达克综合', True, '100.NDX', '^IXIC'),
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
    Asset('BTC', '比特币', '数字货币', '美元', 'btc_btcbtcusd', yahoo='BTC-USD'),
    Asset('ETH', '以太坊', '数字货币', '美元', 'btc_btcethusd', yahoo='ETH-USD'),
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
    for k, allowed in [('primary', codes), ('source', [name for name in SOURCES if name not in ('coinbase', 'sge', 'goldapi')]), ('refresh', REFRESH),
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


def untraded(a, price, prev, ts):
    """Before the opening bell and for a suspended share the sources only send the last close."""
    now = dt.datetime.fromtimestamp(time.time(), a.local)
    today = dt.datetime.fromtimestamp(ts, a.local).date() == now.date()
    kind = '未开盘' if today and now.time() < dt.time(9, 35) else '停牌'
    if a.group not in ('A 股', '港股') or (a.unit == '点' and kind == '停牌'):
        raise ValueError
    return (num(prev),)*4, kind


def _blank(value):
    return value in ('-', '', None) or float(value) == 0


def read_quote(src, a, text):
    """(values, time, name, kind, figures) of one symbol."""
    if src == 'east':
        ts, prices = int(text['f124']), [text[k] for k in ('f2', 'f18', 'f15', 'f16')]
        kind = '行情'
        if _blank(text['f15']) and _blank(text['f16']) and _blank(text['f17']):
            prices, kind = untraded(a, prices[0], prices[1], ts)
        more = dict(open=text.get('f17'))
        if a.stock:
            more.update(amount=text.get('f6'), turnover=text.get('f8'), ratio=text.get('f10'))
            if a.unit != '点':
                more.update(pe=text.get('f9'), pb=text.get('f23'), cap=text.get('f20'))
        return prices, ts, text.get('f14', ''), kind, figures(**more)
    if a.group in WORLD:
        v = text.split(',')
        prices = v[1], v[9], v[10], v[11]
        if abs(num(v[1])-num(v[9])-float(v[2])) > .05:
            raise ValueError
        return prices, stamp(v[6]+' '+v[7], CN), '', '行情', figures(open=v[8])
    if a.domestic:
        v = text.split(',')
        # The session reference is yesterday's settlement, not the last trade.
        ts = stamp(v[17].replace('-', '')+v[1].zfill(6), CN)
        return ((v[8], v[10], v[3], v[4]), ts, '', '行情',
                figures(open=v[2], contracts=v[14], interest=v[13], avg=v[27] if len(v)>27 else None))
    v = text.split(',' if src == 'sina' or a.group == '期货' or a.code in ('XAU', 'XAG') else '~')
    if src == 'qq' and a.stock:
        symbol = a.code[2:]
        if v[2] != symbol and not (a.group == '美股' and v[2].startswith(symbol+'.')):
            raise ValueError
        ts, prices, kind = stamp(v[30], a.local), (v[3], v[4], v[33], v[34]), '行情'
        if _blank(v[5]) and _blank(v[33]) and _blank(v[34]):
            prices, kind = untraded(a, v[3], v[4], ts)
        return prices, ts, v[1], kind, quote_figures(src, a, v)
    if src == 'qq' and a.group == '外汇':
        if v[2] != a.code:
            raise ValueError
        scale = 100 if a.code == 'JPYCNY' else 1   # quoted for 100 yen
        price, prev, first, high, low = (float(v[i])/scale for i in (3, 6, 7, 8, 9))
        return (price, prev, high, low), stamp(v[5], CN), '', '行情', figures(open=first)
    if a.group == 'A 股':
        return (v[3], v[2], v[4], v[5]), stamp(v[30]+' '+v[31], CN), v[0], '行情', quote_figures(src, a, v)
    if a.group == '港股':
        return (v[6], v[3], v[4], v[5]), stamp(v[17]+' '+v[18], HK), v[1], '行情', quote_figures(src, a, v)
    if a.group == '美股':
        return (v[1], v[26], v[6], v[7]), sina_us_time(v), v[0], '快照', quote_figures(src, a, v)
    if a.group == '外汇':
        return (v[8], v[3], v[6], v[7]), stamp(v[17]+' '+v[0], CN), '', '行情', quote_figures(src, a, v)
    if a.group == '数字货币':
        # The previous close is that of midnight UTC, as at Coinbase.
        return (v[8], v[3], v[6], v[7]), stamp(v[11]+' '+v[0], CN), '', '行情', figures(open=v[5])
    # Tencent passes on the same line for world metals.
    return (v[0], v[7], v[4], v[5]), stamp(v[12]+' '+v[6], CN), '', '行情', quote_figures('sina', a, v)


def parse_batch(src, payload, assets):
    """A bad, empty or reordered symbol must not affect its neighbours."""
    results = {}
    if src == 'ths':
        data = json.loads(payload)
        if type(data.get('code')) is not int or data['code'] != 0:
            return {}
        block = data['data']
        rows = {i['thscode']: i for i in block['item'] if isinstance(i, dict) and isinstance(i.get('thscode'), str)}
        for a in assets:
            try:
                v = rows[a.ths]
                results[a.code] = snapshot(a, src, [v[k] for k in ('last_price', 'prev_price', 'high_price', 'low_price')],
                                           int(block['timestamp']) // 1000, kind='快照')
            except _BAD:
                continue
        return results
    if src == 'east':
        rows = {f"{r.get('f13')}.{r.get('f12')}": r for r in json.loads(payload)['data']['diff'] if isinstance(r, dict)}
    else:
        rows = dict(re.findall(r'(?:var hq_str_|v_)([a-zA-Z0-9_.]+)="([^"\n]+)"', payload))
    for a in assets:
        keys = a.secids if src == 'east' else [a.qq] if src == 'qq' else ['rt_'+a.sina, a.sina]
        for key in keys:
            if key not in rows:
                continue
            try:
                values, ts, name, kind, more = read_quote(src, a, rows[key])
                row = snapshot(a, src, values, ts, name, kind, more)
            except _BAD:
                continue
            if a.group == '美股' and a.unit != '点':
                if src == 'east':
                    row['secid'] = key
                elif src == 'qq' and re.fullmatch(re.escape(a.code[2:])+r'\.(OQ|N|A)', rows[key].split('~')[2]):
                    # Tencent's historical endpoint needs the exchange suffix.
                    row['ticker'] = 'us'+rows[key].split('~')[2]
            results[a.code] = row
            break
    return results


def trading(a, now):
    """Only a polling hint. Holidays and outages are not inferred as live sessions."""
    t = dt.datetime.fromtimestamp(now, a.local)
    m = t.hour * 60 + t.minute
    if a.group == '数字货币':
        return True
    if a.group in WORLD:
        return t.weekday() < 5 and any(s <= m <= e for s, e in WORLD[a.group][2])
    if a.domestic:
        close = CONTRACTS[a.code][4]
        return ((t.weekday() < 5 and (540 <= m <= 615 or 630 <= m <= 690 or 810 <= m <= 900 or 1260 <= m <= close))
                or (1 <= t.weekday() <= 5 and m+1440 <= close))
    if a.group == '期货':
        ny = dt.datetime.fromtimestamp(now, US)
        return (ny.weekday() < 5 and ny.hour < 17) or (ny.hour >= 18 and ny.weekday() not in (4, 5))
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
    if a.domestic:
        local = dt.datetime.fromtimestamp(ts, CN)
        day = local.date() + dt.timedelta(days=int(local.hour >= 20))
        while day.weekday() >= 5:
            day += dt.timedelta(days=1)
        return day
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
    opening = WORLD[a.group][2][0][0] if a.group in WORLD else 570
    if (a.stock and local.hour*60+local.minute < opening) or (not a.stock and local.hour < 7):
        day -= dt.timedelta(days=1)
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return day


def session_start(a, now):
    """When the running session began, 0 for markets around the clock, None while prices need not move."""
    if not trading(a, now):
        return None
    spans = WORLD[a.group][2] if a.group in WORLD else HOURS.get(a.code) or HOURS.get(a.group)
    if a.domestic:
        spans = ((0, CONTRACTS[a.code][4]-1440), (540, 615), (630, 690), (810, 900), (1260, CONTRACTS[a.code][4]))
    if not spans:
        return 0
    t = dt.datetime.fromtimestamp(now, a.local)
    m = t.hour*60 + t.minute
    return next((int(now) - (m-s)*60 - t.second for s, e in spans if s <= m < e), None)


def stale(a, row, now):
    if a.domestic:
        # A Friday night trade belongs to Monday. A date change at midnight is not a new session.
        if session_day(a, row['ts']) < session_day(a, now) and trading(a, now):
            return True
    elif quote_day(a, row) < expected_day(a, now):
        return True
    start = session_start(a, now)
    # The night or the lunch break before the session does not count.
    return (start is not None and row['kind'] in ('行情', '快照', '仅现价')
            and now - max(row['ts'], start) > QUIET.get(a.unit, QUIET.get(a.group, 300)))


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


def newest(a, rows):
    """The latest of several rows. A minute more or less is no reason to leave the preferred source."""
    best = rows[0]
    for row in rows[1:]:
        if quote_order(a, row) > quote_order(a, best) + 60:
            best = row
    return best


def sources(a, pref, chart=False):
    """Who is asked for an instrument, in this order."""
    if a.group in WORLD:
        ordered = ['yahoo'] if chart else ['sina']
    elif a.group == '期货':
        ordered = ['sina'] if chart or a.domestic else ['sina', 'qq']
    elif a.stock:
        ordered = ['qq', 'sina'] if not chart or a.group in ('A 股','美股') else ['qq']
        if a.code in ('usIXIC', 'usINX', 'usDJI') and 'sina' in ordered:
            # The Sina symbols without a dot belong to indices, not equities.
            ordered.remove('sina')
        if not chart and pref == 'ths' and a.group == 'A 股':
            ordered.insert(0, 'ths')
    elif a.group == '数字货币':
        ordered = ['coinbase'] if chart else ['coinbase', 'sina']
    elif a.group == '外汇':
        ordered = ['sina'] if chart else ['sina', 'qq']
    elif chart:
        ordered = ['sge'] if a.code == 'AU9999' else ['sina']
    else:
        # Eastmoney gives metals to the second. The others may be up to three minutes behind.
        ordered = ['east', 'sina', 'sge' if a.code == 'AU9999' else 'qq']
    if a.secids and 'east' not in ordered:
        ordered.append('east')
    if a.yahoo and 'yahoo' not in ordered:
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


def _host(url):
    """The server behind a source, for the record of how it behaves."""
    def host(src):
        try:
            return urlsplit(url(src)).hostname
        except _BAD:
            return ''
    return host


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
            if intra and (a.local is US or a.group in WORLD):
                t = dt.datetime.fromtimestamp(stamp(t, CN), US).strftime('%Y-%m-%d %H:%M')
            yield t, p, h, l
    elif src == 'sina':
        if a.domestic:
            for r in _jsonp(raw):
                if intra:
                    yield r['d'][:16], r['c'], r['h'], r['l'], float(r['v'])
                else:
                    yield r['d'], r['c'], r['h'], r['l']
        elif a.code in ('XAU', 'XAG') or a.group == '期货':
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
        currency = WORLD[a.group][1] if a.group in WORLD else {'A 股': 'CNY', '港股': 'HKD', '美股': 'USD', '外汇': 'CNY', '数字货币': 'USD'}[a.group]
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
    elif a.group == '期货':
        sessions = {}
        for pt in data:
            sessions.setdefault(session_day(a, stamp(pt[0], a.local)), []).append(pt)
        n = 5 if intra == '5d' else 1
        if len(sessions) < n:
            raise ValueError
        if n == 5:
            # Keep the exchange session alongside the wall clock so that a night
            # session and the following morning share one divider on the chart.
            return [(*p[:4], p[4] if len(p) > 4 else None, day.isoformat())
                    for day in sorted(sessions)[-n:] for p in thin(sessions[day], 96)]
        data = sessions[max(sessions)]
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
        if a.domestic:
            method = 'getFewMinLine' if intra else 'getDailyKLine'
            return FUTURE_API+'InnerFuturesNewService.'+method+'?symbol='+a.sina[3:]+('&type=1' if intra else '')
        if a.code in ('XAU', 'XAG') or a.group == '期货':
            return (FUTURE_API+'GlobalFuturesService.'+
                    ('getGlobalFuturesMinLine' if intra else 'getGlobalFuturesDailyKLine')+'?symbol='+a.sina[3:])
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
    if src == 'sina' and a.domestic:
        return FUTURE_API+'InnerFuturesNewService.getFewMinLine?symbol='+a.sina[3:]+'&type=15'
    if src == 'sina' and (a.code in ('XAU', 'XAG') or a.group == '期货'):
        return 'https://gu.sina.cn/ft/api/jsonp.php/var%20m=/GlobalService.getMink?symbol='+a.sina[3:]+'&type=60'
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
        if a.domestic:
            for r in _jsonp(raw):
                yield r['d'], r['o'], r['h'], r['l'], r['c'], r['v']
            return
        metal = a.code in ('XAU', 'XAG') or a.group == '期货'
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
        # A silent server may hold its own three places, never those of the others.
        self.limit = asyncio.Semaphore(8)
        self.lanes = {}
        self.fails = {}
        self.cooldown = {}
        self.barred = {}
        self.diagnostics = {}
        self.parts = {}
        self.past = ('', {})
        try:
            saved = json.loads(self.path.read_text('utf-8')) if not self.path.is_symlink() else {}
            self.rev = int(saved.get('rev', 0))
            if saved.get('refresh') == 30 and saved.get('pace') != 'fixed':
                # 30 seconds used to be the default and the fastest choice. The automatic pace took its place.
                saved['refresh'] = 0
            self.cfg = settings(saved)
        except (OSError, ValueError, TypeError, AttributeError):
            self.cfg, self.rev = settings({}), 0
        self.reset()

    def reset(self):
        self.quotes = {}
        self.expiry = {}
        self.session_state = {}
        self.series = {}
        self.series_version = {}
        self.locks = {}
        self.flying = {}
        self.batches = {}
        self.behind = {}
        self.settled = {}
        self.missed = {}
        self.daily = {}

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
            # An older version only knows fixed intervals, so the automatic pace is a second field beside 30.
            await asyncio.to_thread(self.write, self.path, dict(new, rev=self.rev+1, refresh=new['refresh'] or 30,
                                                                pace='fixed' if new['refresh'] else 'auto'))
            if new['key'] != self.cfg['key']:
                self.barred.pop('ths', None)
            self.diagnostics.clear()
            self.cfg, self.rev = new, self.rev+1
            self.reset()

    # ---- one request ----

    def judge_host(self, host, started, good):
        """Remember how a server behaves. One failure costs it nothing but its head start,
        each further one in a row a longer rest."""
        n, at = self.fails.get(host, (0, 0))
        if good:
            self.fails.pop(host, None)
            self.cooldown.pop(host, None)
        elif started >= at:   # requests that failed together count once
            now = time.monotonic()
            self.fails[host] = n+1, now
            self.cooldown[host] = now + (min(120, 15 * 2**(n-1)) if n else 0)

    async def fetch(self, src, url, key=''):
        # A failed chart server must not silence the independent quote host.
        scope = 'ths' if src == 'ths' else urlsplit(url).hostname
        rev = self.rev
        if self.barred.get(scope, 0) > time.monotonic():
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
        async with self.lanes.setdefault(scope, asyncio.Semaphore(3)), self.limit:
            started = time.monotonic()
            if rev != self.rev or self.barred.get(scope, 0) > started:
                raise ValueError
            result = '连接失败'
            try:
                # Use the screen's existing network route only for these public overseas feeds.
                proxy = None
                if self.local_proxy and src in ('coinbase', 'yahoo'):
                    proxy = await asyncio.to_thread(self.local_proxy, url)
                form = {'instid': 'Au99.99'} if src == 'sge' and url.endswith('/Dailyhq') else None
                async with self.http.request('POST' if form else 'GET', url, data=form, headers=headers,
                                             proxy=proxy, timeout=aiohttp.ClientTimeout(total=3.8, sock_connect=2.0),
                                             allow_redirects=False) as r:
                    if r.status != 200:
                        result = 'HTTP '+str(r.status)
                        if rev == self.rev and r.status in (401, 403, 429):
                            self.barred[scope] = started + 600
                        raise ValueError
                    # Continuous contracts can have decades of daily bars. Only that fixed
                    # endpoint needs the larger ceiling, never quote or arbitrary responses.
                    ceiling = 2000000 if url.startswith(FUTURE_API) and 'DailyKLine?' in url else 750000
                    raw = bytearray()
                    async for part in r.content.iter_chunked(32768):
                        if len(raw) + len(part) > ceiling:
                            raise ValueError
                        raw.extend(part)
                    result = '已连接'
                    return raw.decode('gb18030' if 'hq.sinajs.cn/' in url or 'qt.gtimg.cn/' in url else 'utf-8', 'replace')
            except (OSError, asyncio.TimeoutError, aiohttp.ClientError):
                raise ValueError from None
            finally:
                if rev == self.rev:
                    took = time.monotonic()-started
                    # An answer that comes too late to be of use is no better than none.
                    good = result == '已连接' and took <= PATIENCE.get(src, 1.0)
                    if not good or scope != QUOTE_HOST.get(src) or src not in BATCHED:   # else bulk() reads it first
                        self.judge_host(scope, started, good)
                    self.diagnostics[src] = dict(status=result, ms=round(took*1000), at=int(time.time()))

    async def race(self, names, host, ask, judge):
        """Ask the sources in turn, but never let a silent one hold up the answer: the next is asked as soon as the
        last has failed or its patience is over. ``judge`` decides whether an answer ends the search. Sources that
        failed lately come last, and with a short head start when their rest is over."""
        now = time.monotonic()
        usable = [s for s in names if self.barred.get(host(s), 0) <= now]
        waiting = sorted(usable, key=lambda s: self.cooldown.get(host(s), 0) > now)   # stable: keeps the order
        running, end = {}, now + REQUEST_BUDGET
        while waiting or running:
            pause = end - time.monotonic()
            if pause <= 0:
                return
            if waiting:
                src = waiting.pop(0)
                task = asyncio.ensure_future(ask(src))
                task.add_done_callback(lambda t: t.cancelled() or t.exception())   # it may outlive the race
                running[task] = src
                pause = min(pause, .25 if self.fails.get(host(src)) else PATIENCE.get(src, 1.0))
            done, _ = await asyncio.wait(running, timeout=pause, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                src = running.pop(task)
                error = task.exception()
                if error is None:
                    if task.result() is not None and judge(src, task.result()):
                        return
                elif not isinstance(error, _BAD):
                    raise error

    # ---- quotes ----

    async def bulk(self, src, group, assets):
        if src == 'qq':
            url = 'https://qt.gtimg.cn/q=' + ','.join(a.qq for a in assets)
        elif src == 'sina':
            # The plain Hong Kong symbols are a quarter of an hour late.
            url = 'https://hq.sinajs.cn/list=' + ','.join(
                ('rt_'+a.sina+',' if a.group == '港股' else '') + a.sina for a in assets)
        elif src == 'east':
            url = ('https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2&fields=f2,f6,f8,f9,f10,f12,f13,f14,'
                   'f15,f16,f17,f18,f20,f23,f124&secids=' + ','.join(s for a in assets for s in a.secids))
        else:
            kind = 'a-share-index' if group == '点' else 'a-share'
            url = 'https://fuyao.aicubes.cn/api/'+kind+'/prices/snapshot?thscodes='+','.join(a.ths for a in assets)
        rev, started = self.rev, time.monotonic()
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
        if data or len(assets) > 1:   # one unknown symbol says nothing about the source
            self.judge_host(QUOTE_HOST[src], started, bool(data) and time.monotonic()-started <= PATIENCE.get(src, 1.0))
        if not data:
            if src in self.diagnostics:
                self.diagnostics[src]['status'] = '未返回有效报价'
                if src == 'ths':
                    self.diagnostics[src]['status'] = '没有有效快照，请核对密钥和账户权限'
        return data

    async def ask(self, src, a):
        """One row from one source. Questions to the same source in the same moment travel in one request."""
        if src not in BATCHED:
            return (await self.single(src, a)).get(a.code)
        key = src, a.unit if src == 'ths' else ''
        if key not in self.batches:
            group = []
            self.batches[key] = group, asyncio.ensure_future(self.send(key, group))
        group, job = self.batches[key]
        group.append(a)
        return (await asyncio.shield(job)).get(a.code)

    async def send(self, key, group):
        await asyncio.sleep(.01)   # let the others get on board
        if self.batches.get(key, (None,))[0] is group:
            del self.batches[key]
        # In particular a US symbol can expand to three exchange identifiers.
        if len(group) <= 32:
            return await self.bulk(*key, group)
        chunks = await asyncio.gather(*(self.bulk(*key, group[i:i+32]) for i in range(0, len(group), 32)),
                                      return_exceptions=True)
        for part in chunks:
            if isinstance(part, BaseException) and not isinstance(part, _BAD):
                raise part
        return {code: row for part in chunks if isinstance(part, dict) for code, row in part.items()}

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

    def listed(self, a):
        """Eastmoney's history needs the number of the exchange. A quote from either source tells it."""
        q = self.quotes.get(a.code, {})
        number = {'OQ': '105.', 'N': '106.', 'A': '107.'}.get(q.get('ticker', '').rpartition('.')[2])
        secid = a.east or q.get('secid') or (number and number + a.code[2:])
        if not secid:
            raise ValueError
        return replace(a, east=secid)

    async def candles(self, src, a, intra):
        if src == 'qq' and intra is not True:
            a = await self.exchange(a)
        if src == 'east':
            a = self.listed(a)
        raw = await self.fetch(src, history_url(src, a, intra))
        if src == 'sina' and a.group == '美股':
            # These bars only contain a wall clock. Anchor them to the verified US session,
            # rejecting the previous day's series during the open.
            q = self.quotes.get(a.code, {})
            if q.get('source') not in ('qq', 'sina', 'east') or q.get('cached'):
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
            until, data = self.daily.get(a.code, (0, None))
            if src != 'coinbase' or time.monotonic() >= until:
                data = await self.candles(src, a, False)
                self.daily[a.code] = time.monotonic()+120, data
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
                        p = num(tick['price'])
                        row = snapshot(a, src, (p, prev, max(h, p), min(l, p)), trade.timestamp(), kind='快照')
                except _BAD:
                    pass  # Preserve the explicitly labelled daily fallback.
            return {a.code: row}
        except _BAD:
            return {}

    def lagging(self, a, row, now):
        """Older than it should be, unless the sources have just agreed that nothing newer exists."""
        ts, until = self.settled.get(a.code, (0, 0))
        return stale(a, row, now) and not (row['ts'] <= ts+60 and time.monotonic() < until)

    async def quote(self, a):
        """The newest price of one instrument, or None when no source has one."""
        names = sources(a, self.cfg['source'])
        late = [s for s in names if self.behind.get((a.code, s), 0) > time.monotonic()]
        seen, answer, old = [], None, self.quotes.get(a.code)

        def judge(src, row):
            nonlocal answer
            now, clock = time.time(), time.monotonic()
            if row.get('prev') is None and any(r and r.get('prev') and now - r['ts'] < 600 for r in (old, *seen)):
                return False   # a bare price is worth less than one a few minutes older that has its percentage
            seen.append(row)
            if not self.lagging(a, row, now):
                for other in seen[:-1]:
                    # A feed that stands still looks healthy. Ask it last for a while.
                    if quote_order(a, other) < quote_order(a, row) - 60:
                        self.behind[a.code, other['source']] = clock + 120
                answer = row
                return True
            day = max(quote_day(a, r) for r in seen)
            if day < expected_day(a, now) and sum(quote_day(a, r) == day for r in seen) > 1:
                # Two sources with the same last session: a holiday or a suspended share, not an outage.
                answer = newest(a, seen)
                start = session_start(a, now)
                self.settled[a.code] = answer['ts'], clock + (60 if start and now - start < 900 else 600)
                return True
            return False

        await self.race([s for s in names if s not in late] + late, QUOTE_HOST.get, lambda s: self.ask(s, a), judge)
        if not seen:
            return None
        if answer is None:
            answer = newest(a, seen)
            if len(seen) > 1:   # everybody was asked and nobody has a newer trade
                self.settled[a.code] = answer['ts'], time.monotonic() + 120
        old = self.quotes.get(a.code)   # the newest by now
        if old and quote_order(a, old) > quote_order(a, answer) + (60 if old['source'] != answer['source'] else 0):
            # The servers of one source can lie a minute apart. Time never runs backwards on the screen.
            # But if all that is left is a daily bar, the price on the screen is no longer looked after.
            return dict(old, cached=answer['kind'] == '日线' != old['kind'])
        return dict(answer, fallback=answer['source'] != names[0])

    def live(self, a, now):
        """Is this market trading now? The clock is a hint, the exchange has the last word: it knows holidays and half days."""
        if not trading(a, now):
            return False
        _, data, cached = self.parts.get('states', (0, None, True))
        start = session_start(a, now)
        if not data or cached or not a.stock or start is None or not max(start+90, now-180) < data['at']:
            return True
        return data['markets'].get(a.group, {}).get('open', True)

    def state(self, a, now):
        return self.live(a, now), a.code == 'AU9999' and gold_closed(now)

    def pace(self, a, live):
        """Seconds until the next look. The automatic pace follows the market."""
        fixed = self.cfg['refresh']
        if not live:
            return max(300, fixed)
        # Keep sparse feeds off the fast path even if the display is set to three seconds.
        if a.group in WORLD:
            return max(10, fixed)
        floor = {'外汇': 20, '数字货币': 5, '贵金属': 10}.get(a.group, 3)
        return max(floor, fixed)

    def items(self, codes=None):
        result = []
        now, zone = time.time(), self.local_tz()
        for code in codes or self.cfg['watch']:
            a = asset(code)
            q = self.quotes.get(code)
            if q:
                ts = q['ts']
                local = dt.datetime.fromtimestamp(ts, zone)
                there = dt.datetime.fromtimestamp(ts, a.local)
                label = there.strftime('%m-%d') if q['kind'] == '日线' else local.strftime('%m-%d %H:%M')
                status = ('缓存' if q.get('cached') else
                          ('旧日线' if q['kind'] == '日线' else '延迟') if self.lagging(a, q, now) else q['kind'])
                result.append(dict(q, label=label, status=status, day=session_day(a, ts).isoformat(),
                                   tick=local.strftime('%H:%M:%S') if q['kind'] == '行情' else '',
                                   at=there.strftime('%Y-%m-%d %H:%M')))
            else:
                result.append(a.info())
        return result

    async def refresh(self, codes=None, patience=None):
        """Look up what is due. Each instrument is published on its own, and one that is already being looked up is not
        asked for again. False means that some prices were still on their way when the patience was over."""
        codes, now = codes or self.cfg['watch'], time.time()
        started = time.monotonic()
        for c in codes:
            a = asset(c)
            if c not in self.flying and (self.expiry.get(c, 0) <= started + .015 or
                                         self.session_state.get(c) != self.state(a, now)):
                self.flying[c] = asyncio.ensure_future(self.renew(a, started))
        jobs = {self.flying[c] for c in codes if c in self.flying}
        if not jobs:
            return True
        done, late = await asyncio.wait(jobs, timeout=patience)
        for job in done:
            job.result()
        return not late

    async def renew(self, a, started):
        c, rev, flying = a.code, self.rev, self.flying
        try:
            state = self.state(a, time.time())
            row = await self.quote(a)
            if rev != self.rev:
                return
            prior = self.quotes.get(c)
            changed_session = self.session_state.get(c) != state
            self.session_state[c] = state
            new_day = row and (not prior or quote_day(a, prior) != quote_day(a, row))
            recheck = changed_session or (row and prior and row['source'] != prior['source'])
            if prior and (new_day or recheck):
                # A history request may still be awaiting its provider when we
                # expire this symbol. It must not put the old data back.
                self.series_version[c] = self.series_version.get(c, 0) + 1
            if new_day:
                for period in CHARTS:
                    self.series.pop((c, period), None)
            elif recheck:
                # On recovery or a session boundary recheck the chart now,
                # retaining the same day's bars if the feed is still down.
                for period in CHARTS:
                    k = c, period
                    if k in self.series:
                        self.series[k] = (0, *self.series[k][1:])
            ttl = self.pace(a, state[0])
            if row:
                self.missed.pop(c, None)
                self.quotes[c] = row
                if self.lagging(a, row, time.time()):
                    ttl = min(300, max(30, self.cfg['refresh']))
                elif row.get('fallback') and not state[0]:
                    ttl = max(60, self.cfg['refresh'])
            else:
                if prior:
                    prior['cached'] = True
                # Nobody answered: most likely our own network. Look again soon.
                n = self.missed[c] = self.missed.get(c, 0) + 1
                ttl = min(ttl, 5 if n < 20 else 15)
            # Anchor the batch to its start. Rounding to five seconds used to cause
            # immediate duplicate requests at short intervals, or long gaps.
            self.expiry[c] = max(started+ttl, time.monotonic()+min(ttl, 1))
        finally:
            flying.pop(c, None)

    def next_look(self, done=True, codes=None):
        """Seconds until the page should ask again."""
        if not done:
            return .3
        codes, now = codes or self.cfg['watch'], time.time()
        wait = min(self.expiry.get(c, 0) for c in codes) - time.monotonic()
        # An imminent refresh already beats the earliest bell check. For a long
        # wait, compare each market clock once per group (night closes differ).
        delay = max(.25, min(int(wait*100+1)/100, 60))
        if delay <= 5:
            return delay
        clocks = {}
        for code in codes:
            a = asset(code)
            key = (a.group, CONTRACTS[code][-1] if a.domestic else code == 'AU9999')
            if key not in clocks:
                clocks[key] = (a, trading(a, now))
        for seconds in (5, 10, 20, 40):
            if seconds >= delay:
                break
            if any(trading(a, now+seconds) != live for a, live in clocks.values()):
                return seconds
        return delay

    async def check(self):
        """Ask every source once, those that only stand by included, and then look up the watch list again."""
        self.cooldown.clear()
        self.fails.clear()
        first = {}
        for code in self.cfg['watch']:
            for src in sources(asset(code), self.cfg['source']):
                first.setdefault(src, asset(code))
        await asyncio.gather(*(self.ask(src, a) for src, a in first.items()), return_exceptions=True)
        self.expiry.clear()
        await self.refresh()

    # ---- charts ----

    async def chart(self, code, period):
        if (code not in self.cfg['watch'] and code not in OVERVIEW and code not in CONTRACTS) or period not in CHARTS:
            raise ValueError('请选择自选品种与周期')
        if period in BARS:
            return await self.bars(code, period)
        a, rev = asset(code), self.rev
        intra = {'day': True, '5m': '5d'}.get(period, False)
        k = code, period
        async with self.locks.setdefault((code, intra), asyncio.Lock()):
            if rev != self.rev:
                return None
            version = self.series_version.get(code, 0)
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

            def judge(candidate, fresh):
                nonlocal best
                try:
                    if data and fresh[-1][0] < data[-1][0]:
                        return False
                    summary = summarize(fresh, period, candidate, False)
                    ref = self.quotes.get(code)
                    if ref and a.stock:
                        ref_day = quote_day(a, ref)
                        if ref['source'] == 'ths':
                            ref_day = min(ref_day, expected_day(a, time.time()))
                        if fresh[-1][0][:10] < ref_day.isoformat():
                            return False
                    if intra is True and ref and not ref.get('cached') and ref['kind'] != '日线':
                        last = stamp(fresh[-1][0], a.local)
                        if trading(a, time.time()) and ref['ts'] - last > 1800:
                            return False
                except _BAD:
                    return False
                # Prefer a complete period, preserving a flagged series
                # if every alternative fails or only has older sessions.
                rank = (fresh[-1][0], -summary['missing'])
                if best is None or rank > best[0]:
                    best = rank, fresh, candidate
                return not summary['missing']

            await self.race(candidates, _host(lambda s: history_url(s, a, intra)),
                            lambda s: self.candles(s, a, intra), judge)
            if rev != self.rev or version != self.series_version.get(code, 0):
                return None
            if best:
                rank, data, src = best
                cached = False
            ttl = max(60 if intra else (3600 if a.group in ('贵金属', '外汇') else 600), self.cfg['refresh'])
            if not self.live(a, time.time()):
                ttl = max(ttl, 600)
            if cached:
                ttl = 15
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
            version = self.series_version.get(code, 0)
            until, rows, src, cached, adjusted = self.series.get(k, (0, None, '', True, False))
            if time.monotonic() >= until:
                candidates = sources(a, self.cfg['source'], True)
                if a.code in ('XAU', 'XAG') and self.cfg['source'] != 'sina':
                    # Sina answers with twenty years of days at once.
                    candidates.sort(key=lambda s: s != 'east')
                old, cached = rows, True

                def judge(candidate, fresh):
                    nonlocal rows, src, cached, adjusted
                    if old and fresh[0][-1][0] < old[-1][0]:
                        return False
                    (rows, adjusted), src, cached = fresh, candidate, False
                    return True

                await self.race(candidates, _host(lambda s: bars_url(s, a, span)),
                                lambda s: self.span_bars(s, a, span), judge)
                if rev != self.rev or version != self.series_version.get(code, 0):
                    return None
                ttl = 15 if cached else 600 if src != candidates[0] or trading(a, time.time()) else 3600
                self.series[k] = (time.monotonic()+ttl, rows, src, cached, adjusted)
            return dict(source=src, cached=cached, period=span, adjusted=adjusted, bars=rows) if rows else None

    async def span_bars(self, src, a, span):
        if src == 'qq':
            a = await self.exchange(a)
        if src == 'east':
            a = self.listed(a)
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

    # ---- the overview ----

    async def part(self, name, ttl, patience=1.2):
        """One block of the overview. While a new one is on its way, or if its source fails, the last good one stays."""
        until, data, cached = self.parts.get(name, (0, None, False))
        overdue = time.monotonic() - until
        if overdue >= 0:
            if name not in self.flying:
                self.flying[name] = asyncio.ensure_future(self.load(name, ttl))
            # Only a block that is missing or was left alone for a while is worth waiting for.
            wait = 4.0 if not data else patience if overdue > 30 else 0
            done, _ = await asyncio.wait({self.flying[name]}, timeout=wait if patience else 0)
            for job in done:
                job.result()
            _, data, cached = self.parts.get(name, (0, None, False))
        return dict(data, cached=cached) if data else None

    async def load(self, name, ttl):
        flying = self.flying
        try:
            data, cached = await getattr(self, 'load_'+name)(), False
        except _BAD:
            data, cached, ttl = self.parts.get(name, (0, None, False))[1], True, 15
        finally:
            flying.pop(name, None)
        self.parts[name] = (time.monotonic()+ttl, data, cached)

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
        return dict(at=time.time(), markets=out, count=[up, flat, down] if up+flat+down > 1000 else None)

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
        try:
            raw = await self.fetch('qq', 'https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank?board_type=hy'
                                         '&sort_type=priceRatio&direct=down&offset=0&count=40')
            return self.sector_rows('qq', [dict(
                name=str(r['name'])[:8], pct=float(r['zdf']), up=int(r['zgb'].split('/')[0]),
                total=int(r['zgb'].split('/')[1]), lead=str(r['lzg']['name'])[:8], lead_pct=float(r['lzg']['zdf']),
                d5=float(r['zdf_d5']), d20=float(r['zdf_d20']), ytd=float(r['zdf_y']), flow=float(r['zljlr'])*1e4)
                for r in json.loads(raw)['data']['rank_list']])
        except _BAD:
            # Eastmoney weighs the same industries differently. Do not change the ruler because of one hiccup.
            _, kept, _ = self.parts.get('sectors', (0, None, False))
            if kept and kept['source'] == 'qq' and time.time() - kept['at'] < 600:
                raise
        raw = await self.fetch('east', 'https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=40&po=1&np=1&fltt=2&invt=2'
                                       '&fid=f3&fs=m:90+s:2&fields=f3,f14,f25,f62,f104,f105,f106,f109,f110,f128,f136')
        return self.sector_rows('east', [dict(
            name=str(r['f14'])[:8], pct=float(r['f3']), up=int(r['f104']), total=int(r['f104'])+int(r['f105'])+int(r['f106']),
            lead=str(r['f128'])[:8], lead_pct=float(r['f136']), d5=float(r['f109']), d20=float(r['f110']),
            ytd=float(r['f25']), flow=float(r['f62'])) for r in json.loads(raw)['data']['diff']])

    @staticmethod
    def sector_rows(src, rows):
        if len(rows) < 10 or any(abs(r['pct']) > 30 for r in rows):
            raise ValueError
        return dict(source=src, at=time.time(), rows=sorted(rows, key=lambda r: -r['pct'])[:32])

    async def load_turnover(self):
        """Turnover of both mainland exchanges, against the same minute of the session before."""
        codes = 'sh000001', 'sz399001'
        now = [self.quotes[c] for c in codes]
        day, *other = {quote_day(asset(c), q).isoformat() for c, q in zip(codes, now)}
        if other:
            raise ValueError
        amount = sum(q['more']['amount'] for q in now)
        if self.past[0] != day and self.expiry.get('past', 0) <= time.monotonic():
            # Finished sessions never change, so one look a day is enough. Today's total does not need them.
            self.expiry['past'] = time.monotonic() + 60
            try:
                past = {}
                for c, raw in zip(codes, await asyncio.gather(*(
                        self.fetch('qq', five_day_url('qq', asset(c))) for c in codes))):
                    for block in json.loads(raw)['data'][c]['data']:
                        date = _day(dt.datetime.strptime(block['date'], '%Y%m%d').date())
                        if date < day:
                            past.setdefault(date, []).append(
                                [(line[:4], float(line.split()[3])) for line in block['data']])
                self.past = day, {d: v for d, v in sorted(past.items()) if len(v) == 2}
            except _BAD:
                pass
        clock = dt.datetime.fromtimestamp(min(q['ts'] for q in now), CN).strftime('%H%M')
        known = self.past[1] if self.past[0] == day else {}
        days = [[d, sum(minutes[-1][1] for minutes in both)] for d, both in known.items()]
        last = next(reversed(known.values()), [])
        same = sum(max((v for t, v in minutes if t <= clock), default=0) for minutes in last)
        return dict(source='qq', day=day, amount=amount, days=days[-4:],
                    same=same or None, clock=clock[:2]+':'+clock[2:], done=clock >= '1500')

    async def overview(self):
        first = asset('sh000001')
        live = self.live(first, time.time())
        ttl = max(60, self.cfg['refresh']) if live else 600
        states, breadth, sectors, done = await asyncio.gather(
            self.part('states', 60), self.part('breadth', ttl), self.part('sectors', ttl), self.refresh(OVERVIEW, 1.2))
        return dict(items=self.items(OVERVIEW), states=states, breadth=breadth, sectors=sectors,
                    # Only sums up quotes that are already here.
                    turnover=await self.part('turnover', self.pace(first, live) if live else 60),
                    pending=not done, next=self.next_look(done, OVERVIEW))
