#!/opt/thinksmart-addons/venv/bin/python
"""Local read-only display adapter for the owner's public Nezha stream."""
from __future__ import annotations
import argparse
import asyncio
import calendar
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
import datetime as dt
import gzip
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import stat
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

for _tz_dir in ('/usr/local/bin', str(Path(__file__).resolve().parents[1] / 'system' / 'bin')):
    if os.path.isdir(_tz_dir) and _tz_dir not in sys.path:
        sys.path.append(_tz_dir)
try:
    import thinksmart_tz as _tz_mod
except Exception:
    _tz_mod = None

import aiohttp
from aiohttp import web
from thinksmart_http import accepts_gzip, etag_matches
from thinksmart_display import DisplayControl

LOG = logging.getLogger('thinksmart-monitor')
_ORIG_CLIENT_SESSION = aiohttp.ClientSession
_SHARED_SSL_CTX = None
_IO_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix='mon-io')


async def _run_io(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(_IO_POOL, fn, *args)


def _get_ssl_ctx():
    global _SHARED_SSL_CTX
    if _SHARED_SSL_CTX is None:
        import ssl
        _SHARED_SSL_CTX = ssl.create_default_context()
    return _SHARED_SSL_CTX


def _conn_kw(limit: int = 8) -> dict:
    if aiohttp.ClientSession is not _ORIG_CLIENT_SESSION:
        return {}
    return {'connector': aiohttp.TCPConnector(ssl=_get_ssl_ctx(), limit=limit, ttl_dns_cache=300, keepalive_timeout=15.0)}

_LAST_TRIM_MONO = 0.0


def _trim_idle_heap() -> bool:
    global _LAST_TRIM_MONO
    now_m = time.monotonic()
    if now_m - _LAST_TRIM_MONO < 30.0:
        return False
    _LAST_TRIM_MONO = now_m
    try:
        import ctypes
        import gc
        gc.collect()
        ctypes.CDLL('libc.so.6').malloc_trim(0)
        return True
    except Exception:
        return False

NEZHA_HOST = os.environ.get('NEZHA_HOST', 'nezha.example.com').strip().removeprefix('https://').removeprefix('http://').strip('/') or 'nezha.example.com'
_EXAMPLE_HOSTS = ('', 'nezha.example.com', 'example.com')
UPSTREAM = os.environ.get('NEZHA_WS_URL', f'wss://{NEZHA_HOST}/api/v1/ws/server')
TRAFFIC_UPSTREAM = os.environ.get('NEZHA_SERVICE_URL', f'https://{NEZHA_HOST}/api/v1/service')
SERVER_SERVICE_UPSTREAM = os.environ.get('NEZHA_SERVER_SERVICE_URL', f'https://{NEZHA_HOST}/api/v1/server/{{sid}}/service')
_DEFAULT_UPSTREAM = UPSTREAM
_DEFAULT_TRAFFIC_UPSTREAM = TRAFFIC_UPSTREAM
_DEFAULT_SERVER_SERVICE_UPSTREAM = SERVER_SERVICE_UPSTREAM
# The upstream stream (~1 update/s, ~230 MB/day through the proxy) is only kept open while the
# status page is actually polling /api/state; it closes after this many seconds without a viewer.
VIEW_IDLE = float(os.environ.get('MONITOR_VIEW_IDLE', '90'))
FIRST_DATA_WAIT = 3.0  # a page opened while idle waits this long for fresh data instead of flashing "disconnected"
TRAFFIC_REFRESH_INTERVAL = 30.0
VOICE_DATA_WAIT = 6.0  # cold voice queries wait slightly longer so first ask gets live numbers
VOICE_VIEW_LEASE = 15.0  # short WS lease when woken solely by voice query
IDLE_PROBE_INITIAL = 45.0
IDLE_PROBE_INTERVAL = 600.0  # 10-minute single-frame background health probe (<4 MB/day)
IDLE_PROBE_OFFLINE_INTERVAL = 60.0  # 1-minute fast re-probe while any node is offline
IDLE_PROBE_NIGHT_INTERVAL = 900.0  # 15-minute gentler probe during 00:00-06:30 sleep window
IDLE_PROBE_RECHECK_DELAY = 6.5  # debounce window before recording an idle offline transition
IDLE_PROBE_RETRY_INTERVAL = 120.0  # right after a failed probe (boot, proxy not up yet) look again sooner
MAX_EVENTS_HISTORY = 50
OUTAGE_CONFIRM = 60.0  # the card turns red at once; an outage is only recorded and alerted after this much silence
FLEET_GAP_SPAN = 20.0  # servers that fall silent within this window belong to one incident ...
FLEET_GAP_SHARE = 0.6  # ... and with at least 3 of them and this share of the fleet it is the panel, not the servers
FLEET_GAP_SETTLE = 90.0  # stragglers get this long to report again once the others are back
FLEET_GAP_ALARM = 600.0  # a panel incident is a hint first and an alarm after this long
ZERO_STAMP_GRACE = 180.0  # a restarted panel shows "never seen" until each server has reported again
BLIND_AFTER = 3600.0  # no data from a configured panel for this long is worth a hint of its own
STALE_VOICE_AFTER = 60.0  # older numbers are spoken with their age
CGROUP_SYSTEM_SLICE = Path('/sys/fs/cgroup/system.slice')
PROC_ROOT = Path('/proc')
USD_TO_CNY_REF = 7.25
# Rough reference rates to CNY for the yearly bill; the page keeps the same table.
PRICE_CURRENCIES = (
    ('usd', '美元', USD_TO_CNY_REF, ('usd', '美元', '美金')),
    ('jpy', '日元', 0.048, ('jpy', 'jp¥', 'jp￥', '日元', '円')),
    ('hkd', '港币', 0.93, ('hk$', 'hkd', '港币', '港元')),
    ('eur', '欧元', 8.4, ('€', 'eur', '欧元')),
    ('gbp', '英镑', 9.7, ('£', 'gbp', '英镑')),
    ('cny', '元人民币', 1.0, ('¥', '￥', 'cny', 'rmb', '元')),
)
CARRIER_ORDER = {'联通': 0, '电信': 1, '移动': 2}
NUMBERS = (
    'cpu', 'mem_used', 'swap_used', 'disk_used',
    'net_in_transfer', 'net_out_transfer', 'net_in_speed', 'net_out_speed',
    'uptime', 'load_1', 'load_5', 'load_15',
    'tcp_conn_count', 'udp_conn_count', 'process_count',
)
_INIT_SH_TZ = _tz_mod.get_local_tz() if _tz_mod is not None else ZoneInfo('Asia/Shanghai')
SH_TZ = _INIT_SH_TZ


def _local_tz():
    if SH_TZ is not _INIT_SH_TZ:
        return SH_TZ
    return _tz_mod.get_local_tz() if _tz_mod is not None else SH_TZ
_CPU_CORE_RE = re.compile(r'(\d+)\s*(?:Virtual|Physical)?\s*Core', re.IGNORECASE)
_CPU_CLEAN_RE = re.compile(
    r'\((?:R|TM|tm)\)|\b(?:CPU|Processor)\b|@\s*[\d.]+\s*GHz|\b\d+\s*(?:Virtual|Physical)?\s*Core\b.*$',
    re.IGNORECASE,
)
_PRICE_NUM_RE = re.compile(r'(\d+(?:\.\d+)?)')


def _write_all(fd: int, data: bytes) -> None:
    """os.write may stop early; a cut file must never replace a good one."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def number(value):
    if isinstance(value, bool):
        return 0
    try:
        value = float(value)
        return max(0, value) if math.isfinite(value) else 0
    except (TypeError, ValueError, OverflowError):
        return 0


_CPU_CACHE = {}


def _parse_cpu_spec(cpu_list):
    if not isinstance(cpu_list, list) or not cpu_list:
        return None, 0
    first = cpu_list[0]
    if not isinstance(first, str) or not first.strip():
        return None, 0
    key = tuple(str(x)[:120] for x in cpu_list[:4] if isinstance(x, str))
    if key in _CPU_CACHE:
        return _CPU_CACHE[key]
    cores = 0
    for item in key:
        m = _CPU_CORE_RE.search(item)
        cores += int(m.group(1)) if m else 1
    cleaned = _CPU_CLEAN_RE.sub(' ', key[0])
    model = ' '.join(cleaned.split())[:32] or None
    res = (model, max(0, min(512, cores)))
    if len(_CPU_CACHE) >= 64:
        _CPU_CACHE.pop(next(iter(_CPU_CACHE)))
    _CPU_CACHE[key] = res
    return res


def _carrier_order_key(name: str) -> int:
    for k, idx in CARRIER_ORDER.items():
        if k in name:
            return idx
    return 99


def _window_stats_and_buckets(vals, bucket_size: int, spike_thr: float):
    if not vals:
        return {'avg': None, 'min': None, 'max': None, 'p96': None, 'loss': 0.0, 'pts': []}
    pos = [v for v in vals if v > 0]
    drops = sum(1 for v in vals if v <= 0)
    loss_pct = round(100.0 * drops / len(vals), 1)
    if pos:
        s_pos = sorted(pos)
        avg_ms = round(sum(pos) / len(pos), 1)
        min_ms = round(s_pos[0], 1)
        max_ms = round(s_pos[-1], 1)
        p96_ms = round(s_pos[min(len(s_pos) - 1, int(len(s_pos) * 0.96))], 1)
    else:
        avg_ms = min_ms = max_ms = p96_ms = None
    pts = []
    if bucket_size <= 1:
        for v in vals:
            if v <= 0:
                pts.append([0.0, 2, 0])
            else:
                rv = round(v, 1)
                pts.append([rv, 1 if v >= spike_thr else 0, round(v)])
    else:
        n = len(vals)
        # Align buckets from the right so the last bucket always ends at the newest minute
        rem = n % bucket_size
        idx = 0
        while idx < n:
            step = rem if (idx == 0 and rem > 0) else bucket_size
            chunk = vals[idx:idx + step]
            idx += step
            c_pos = [v for v in chunk if v > 0]
            has_drop = any(v <= 0 for v in chunk)
            has_spike = any(v >= spike_thr for v in c_pos)
            if not c_pos:
                pts.append([0.0, 2, 0])
            else:
                if has_spike and len(c_pos) >= 3:
                    sc = sorted(c_pos)
                    rep = sc[len(sc) // 2]
                else:
                    rep = sum(c_pos) / len(c_pos)
                pts.append([round(rep, 1), 2 if has_drop else (1 if has_spike else 0), round(max(c_pos))])
    return {
        'avg': avg_ms,
        'min': min_ms,
        'max': max_ms,
        'p96': p96_ms,
        'loss': loss_pct,
        'pts': pts,
    }


def _probe_step(raw_ts) -> float:
    """面板隔多久存一个点（秒）。默认 30 秒测一次、两次存一条，是 60；有人改成 10 秒或 5 分钟。
    取最近一段间隔的中位数，掉线留下的空当不会带偏它。"""
    ts = [number(x) for x in raw_ts[-41:]] if isinstance(raw_ts, list) else []
    gaps = sorted(b - a for a, b in zip(ts, ts[1:]) if b > a > 0)
    return gaps[len(gaps) // 2] / 1000.0 if gaps else 60.0


def _grid_by_minute(raw_ts, raw_delays, step: float, now_ts: float | None = None):
    """间隔不是一分钟的面板：把点放到真实的分钟上。一个点代表它之前那一段，所以中间空着的
    分钟取后面那个点的值；空得比 1.75 个间隔还长才算断。一分钟里有好几个点就取平均。"""
    pts = [(number(t) / 1000.0, number(v)) for t, v in zip(raw_ts, raw_delays) if number(t) > 0]
    if not pts:
        return [], 0.0, False, 0
    end = pts[-1][0]
    slots = {}
    for t, v in pts:
        k = int((end - t) // 60.0)
        if 0 <= k < 1440:
            slots.setdefault(k, []).append(v)
    vals, later, later_k = [], 0.0, 0
    for k in range(max(slots) + 1):
        got = slots.get(k)
        if got:
            up = [v for v in got if v > 0]
            later, later_k = (sum(up) / len(up) if len(up) * 2 >= len(got) else 0.0), k
        vals.append(later if got or (k - later_k) * 60.0 < step * 1.75 else 0.0)
    vals.reverse()
    lag = float(now_ts) - end if now_ts is not None else 0.0
    if lag < max(180.0, step * 2.5):
        return vals, round(end, 1), False, 0
    missing = min(1440, max(1, int((lag - step - 5.0) // 60.0)))
    return (vals + [0.0] * missing)[-1440:], round(end + missing * 60.0, 1), True, int(round(lag))


def _align_minute_series(raw_ts, raw_delays, now_ts: float | None = None):
    """Align Nezha minute probe arrays onto a continuous 1-minute grid, zero-filling agent outages."""
    dl_seq = [number(x) for x in raw_delays[-1440:]]
    if not dl_seq:
        return [], 0.0, False, 0
    stale = False
    stale_sec = 0
    if isinstance(raw_ts, list) and len(raw_ts) == len(raw_delays):
        step = _probe_step(raw_ts)
        if not 45.0 <= step <= 75.0:
            return _grid_by_minute(raw_ts, raw_delays, step, now_ts)
        ts_seq = [number(x) for x in raw_ts[-1440:]]
        aligned = []
        prev_t = None
        for t_ms, d_val in zip(ts_seq, dl_seq):
            if prev_t is not None and t_ms > prev_t:
                dt_ms = t_ms - prev_t
                if dt_ms >= 105000.0:
                    missing = min(1440, max(0, int(round(dt_ms / 60000.0)) - 1))
                    if missing > 0:
                        aligned.extend([0.0] * missing)
            aligned.append(d_val)
            if t_ms > 0:
                prev_t = t_ms
        end_ts = round(prev_t / 1000.0, 1) if (prev_t and prev_t > 0) else round(time.time(), 1)
        if now_ts is not None and prev_t and prev_t > 0:
            last_s = prev_t / 1000.0
            lag_s = float(now_ts) - last_s
            if lag_s >= 180.0:
                stale = True
                stale_sec = int(round(lag_s))
                trail_missing = min(1440, max(1, int((lag_s - 65.0) // 60.0)))
                aligned.extend([0.0] * trail_missing)
                end_ts = round(last_s + trail_missing * 60.0, 1)
        return aligned[-1440:], end_ts, stale, stale_sec
    end_ms = number(raw_ts[-1]) if raw_ts else 0
    end_ts = round(end_ms / 1000.0, 1) if end_ms > 0 else round(time.time(), 1)
    if now_ts is not None and end_ms > 0:
        lag_s = float(now_ts) - (end_ms / 1000.0)
        if lag_s >= 180.0:
            stale = True
            stale_sec = int(round(lag_s))
            trail_missing = min(1440, max(1, int((lag_s - 65.0) // 60.0)))
            dl_seq = (dl_seq + [0.0] * trail_missing)[-1440:]
            end_ts = round((end_ms / 1000.0) + trail_missing * 60.0, 1)
    return dl_seq, end_ts, stale, stale_sec


def normalize_server_service(payload, now_ts: float | None = None, server_alive: bool | None = None):
    """Parse /api/v1/server/{sid}/service per-server minute latency into 联通 -> 电信 -> 移动."""
    if not isinstance(payload, dict) or payload.get('success') is not True:
        return []
    data = payload.get('data')
    if not isinstance(data, list):
        return []
    items = []
    for raw_idx, obj in enumerate(data):
        if not isinstance(obj, dict):
            continue
        name = str(obj.get('monitor_name') or '').strip()[:16]
        if not name:
            continue
        raw_delays = obj.get('avg_delay') if isinstance(obj.get('avg_delay'), list) else []
        raw_ts = obj.get('created_at') if isinstance(obj.get('created_at'), list) else []
        vals, end_ts, stale, stale_sec = _align_minute_series(raw_ts, raw_delays, now_ts=now_ts)
        if not vals:
            continue
        if server_alive is False:
            stale = True
        pos_all = sorted(v for v in vals if v > 0)
        med_24h = pos_all[len(pos_all) // 2] if pos_all else 200.0
        spike_thr = max(420.0, med_24h * 1.85)

        vals_1h = vals[-60:]
        vals_6h = vals[-360:]
        w1 = _window_stats_and_buckets(vals_1h, 1, spike_thr)
        w6 = _window_stats_and_buckets(vals_6h, 5, spike_thr)
        w24 = _window_stats_and_buckets(vals, 15, spike_thr)

        # 一个点占几格：默认一格。下面按「最近几个点」判断，不按格子数
        per = max(1, round(_probe_step(raw_ts) / 60.0))
        latest_ms = None
        if not stale:
            for v in reversed(vals[-max(5, 2 * per + 1):]):
                if v > 0:
                    latest_ms = round(v, 1)
                    break

        recent_15 = vals[-min(120, 15 * per):]
        recent_loss = (100.0 * sum(1 for v in recent_15 if v <= 0) / len(recent_15)) if recent_15 else 0.0
        high_15 = sum(1 for v in recent_15 if v >= 600.0) / per
        newest = vals[::-per][:3]
        recent_pos = sorted(v for v in newest if v > 0)
        smooth_ms = recent_pos[len(recent_pos) // 2] if recent_pos else None
        consec_drop = len(newest) >= 2 and newest[0] <= 0 and newest[1] <= 0
        loss_1h = w1['loss']
        avail_24h = round(max(0.0, 100.0 - w24['loss']), 2)
        if (
            stale
            or latest_ms is None
            or consec_drop
            or recent_loss >= 20.0
            or (smooth_ms is not None and smooth_ms >= 450.0)
            or high_15 >= 5
        ):
            status = 'bad'
        elif (
            vals[-1] <= 0
            or recent_loss >= 6.5
            or loss_1h >= 3.0
            or (smooth_ms is not None and smooth_ms >= 280.0)
            or latest_ms >= 450.0
            or high_15 >= 3
        ):
            status = 'warn'
        else:
            status = 'ok'

        mid = str(obj.get('monitor_id') if obj.get('monitor_id') is not None else raw_idx)[:8]
        sid = obj.get('server_id') if type(obj.get('server_id')) is int else None
        rec = {
            'id': mid,
            'server_id': sid,
            'name': name,
            'latest_ms': latest_ms,
            'min_ms': w1['min'],
            'max_ms': w1['max'],
            'avg_ms': w1['avg'],
            'p96_ms': w1['p96'],
            'loss_pct': loss_1h,
            'avail_pct': avail_24h,
            'end_ts': end_ts,
            'status': status,
            'stale': bool(stale),
            'delays': [round(v, 1) for v in vals_1h],
            'win': {
                '1h': w1,
                '6h': w6,
                '24h': w24,
            },
        }
        if stale and stale_sec > 0:
            rec['stale_sec'] = stale_sec
        items.append((_carrier_order_key(name), mid, rec))
    items.sort(key=lambda t: (t[0], t[1]))
    return [x[2] for x in items[:8]]


def normalize_carriers(payload):
    """Fallback three-carrier latency parser from /api/v1/service, ordered 联通 -> 电信 -> 移动."""
    if not isinstance(payload, dict) or payload.get('success') is not True:
        return []
    data = payload.get('data')
    services = data.get('services') if isinstance(data, dict) else None
    if not isinstance(services, dict):
        return []
    items = []
    for raw_id, obj in services.items():
        if not isinstance(obj, dict):
            continue
        name = str(obj.get('service_name') or '').strip()[:16]
        if not name:
            continue
        raw_delays = obj.get('delay') if isinstance(obj.get('delay'), list) else []
        raw_ups = obj.get('up') if isinstance(obj.get('up'), list) else []
        raw_downs = obj.get('down') if isinstance(obj.get('down'), list) else []
        delays = [round(number(x), 1) for x in raw_delays[-30:]]
        ups = [int(number(x)) for x in raw_ups[-30:]]
        downs = [int(number(x)) for x in raw_downs[-30:]]
        valid_ms = sorted(v for v in delays if v > 0)
        latest_ms = None
        for v in reversed(delays):
            if v > 0:
                latest_ms = v
                break
        min_ms = valid_ms[0] if valid_ms else None
        max_ms = valid_ms[-1] if valid_ms else None
        avg_ms = round(sum(valid_ms) / len(valid_ms), 1) if valid_ms else None
        p96_ms = valid_ms[min(len(valid_ms) - 1, int(len(valid_ms) * 0.96))] if valid_ms else None
        cur_up = int(number(obj.get('current_up')))
        cur_down = int(number(obj.get('current_down')))
        tot_up = int(number(obj.get('total_up')))
        tot_down = int(number(obj.get('total_down')))
        cur_tot = cur_up + cur_down
        tot_all = tot_up + tot_down
        loss_pct = round(100.0 * cur_down / cur_tot, 1) if cur_tot > 0 else 0.0
        avail_pct = round(100.0 * tot_up / tot_all, 2) if tot_all > 0 else None
        recent_pos = sorted(v for v in delays[-3:] if v > 0)
        smooth_ms = recent_pos[len(recent_pos) // 2] if recent_pos else None
        if latest_ms is None or loss_pct >= 15.0 or (smooth_ms is not None and smooth_ms >= 450.0):
            status = 'bad'
        elif loss_pct >= 2.0 or (smooth_ms is not None and smooth_ms >= 300.0) or latest_ms >= 450.0:
            status = 'warn'
        else:
            status = 'ok'
        med = valid_ms[len(valid_ms) // 2] if valid_ms else 200.0
        spike_thr = max(420.0, med * 1.85)
        w1 = _window_stats_and_buckets(delays, 1, spike_thr)
        w1['loss'] = loss_pct
        items.append((_carrier_order_key(name), str(raw_id)[:8], {
            'id': str(raw_id)[:8],
            'name': name,
            'latest_ms': latest_ms,
            'min_ms': min_ms,
            'max_ms': max_ms,
            'avg_ms': avg_ms,
            'p96_ms': p96_ms,
            'loss_pct': loss_pct,
            'avail_pct': avail_pct,
            'current_up': cur_up,
            'current_down': cur_down,
            'end_ts': round(time.time(), 1),
            'status': status,
            'delays': delays,
            'ups': ups,
            'downs': downs,
            'win': {'1h': w1, '6h': w1, '24h': w1},
        }))
    items.sort(key=lambda t: (t[0], t[1]))
    return [x[2] for x in items[:8]]


def normalize_traffic(payload, config, now=None):
    """Only publish the configured billing counter, never reboot totals or a false remainder."""
    if not isinstance(payload, dict) or payload.get('success') is not True:
        raise ValueError('Invalid traffic response')
    data = payload.get('data')
    stats = data.get('cycle_transfer_stats') if isinstance(data, dict) else None
    entry = stats.get(str(config['rule_id'])) if isinstance(stats, dict) else None
    if not isinstance(entry, dict):
        raise ValueError('Missing configured traffic counter')
    try:
        start, end, complete_from = [dt.datetime.fromisoformat(v.replace('Z', '+00:00'))
                                     for v in (entry['from'], entry['to'], config['complete_from'])]
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError('Invalid traffic period') from exc
    now = dt.datetime.now(dt.timezone.utc) if now is None else now
    if not isinstance(now, dt.datetime) or any(v.tzinfo is None for v in (start, end, complete_from, now)) or not start <= now < end:
        raise ValueError('Traffic period is stale or invalid')
    transfer = entry.get('transfer')
    srv_key = str(config['server_id'])
    used = transfer.get(srv_key) if isinstance(transfer, dict) else None
    # At exact cycle rollover (e.g. 11-16 00:00), Nezha may emit an empty `transfer: {}` for ~15 min
    # until the first `next_update` tick settles. Treat an empty dict in the first 20 min as 0 B.
    if used is None and isinstance(transfer, dict) and len(transfer) == 0 and 0 <= (now - start).total_seconds() < 1200:
        used = 0
    expected_max = config.get('limit_bytes')
    raw_max = entry.get('max')
    if config.get('allow_upstream_max') is True and type(raw_max) is int and raw_max > 0:
        base_limit = raw_max
    else:
        if raw_max != expected_max:
            raise ValueError('Missing configured traffic counter')
        base_limit = expected_max
    if type(used) is not int or used < 0:
        raise ValueError('Missing configured traffic counter')
    complete = start >= complete_from
    raw_used, calibrated, limit, applied_extra = used, False, base_limit, 0
    calibration = config.get('calibration') or {}
    if isinstance(calibration, dict) and calibration.get('from') and calibration.get('to'):
        try:
            cal_start, cal_end = [dt.datetime.fromisoformat(v.replace('Z', '+00:00'))
                                  for v in (calibration['from'], calibration['to'])]
        except (KeyError, TypeError, AttributeError, ValueError):
            cal_start = cal_end = None
        if (cal_start is not None and cal_end is not None
                and cal_start.tzinfo is not None and cal_end.tzinfo is not None
                and cal_start == start and cal_end == end):
            baseline, observed = calibration.get('used_bytes'), calibration.get('observed_bytes')
            extra = calibration.get('extra_bytes', 0)
            if (any(type(v) is not int or v < 0 for v in (baseline, observed, extra))
                    or used < observed):
                raise ValueError('Calibration baseline is invalid or upstream counter regressed')
            used, calibrated = baseline + used - observed, True
            applied_extra = extra
            limit = base_limit + extra
    out = {
        'available': True,
        'server_id': config['server_id'],
        'used_bytes': used,
        'raw_used_bytes': raw_used,
        'calibrated': calibrated,
        'limit_bytes': limit,
        'from': entry['from'],
        'to': entry['to'],
        'complete': complete,
        'remaining_bytes': max(0, limit - used) if complete or calibrated else None,
    }
    if applied_extra > 0:
        out['extra_bytes'] = applied_extra
    if type(config.get('reset_day')) is int and 1 <= config['reset_day'] <= 31:
        out['reset_day'] = config['reset_day']
    rname = str(entry.get('name') or '').strip()[:32]
    if rname:
        out['rule_name'] = rname
    return out


def normalize_extra_traffic_rules(payload, skip_rule_id=None, valid_sids=None, now=None):
    """Auto-discover any additional per-server billing cycle rules configured in Nezha."""
    if not isinstance(payload, dict) or payload.get('success') is not True:
        return {}
    data = payload.get('data')
    stats = data.get('cycle_transfer_stats') if isinstance(data, dict) else None
    if not isinstance(stats, dict):
        return {}
    now = dt.datetime.now(dt.timezone.utc) if now is None else now
    if not isinstance(now, dt.datetime) or now.tzinfo is None:
        return {}
    skip_str = str(skip_rule_id) if skip_rule_id is not None else None
    sid_allow = set(valid_sids) if valid_sids is not None else None
    out = {}
    for raw_rid, entry in stats.items():
        rid_str = str(raw_rid)
        if rid_str == skip_str or not isinstance(entry, dict):
            continue
        raw_max = entry.get('max')
        if type(raw_max) is not int or raw_max <= 0:
            continue
        try:
            start = dt.datetime.fromisoformat(str(entry['from']).replace('Z', '+00:00'))
            end = dt.datetime.fromisoformat(str(entry['to']).replace('Z', '+00:00'))
        except (KeyError, TypeError, ValueError):
            continue
        if start.tzinfo is None or end.tzinfo is None or not (start <= now < end):
            continue
        transfer = entry.get('transfer')
        srv_names = entry.get('server_name')
        if not isinstance(transfer, dict):
            continue
        cand_map = dict(transfer)
        if not cand_map and isinstance(srv_names, dict) and len(srv_names) == 1 and 0 <= (now - start).total_seconds() < 1200:
            only_k = next(iter(srv_names))
            cand_map = {only_k: 0}
        if len(cand_map) != 1:
            continue
        sid_key, used = next(iter(cand_map.items()))
        try:
            sid = int(sid_key)
        except (TypeError, ValueError):
            continue
        if sid_allow is not None and sid not in sid_allow:
            continue
        if type(used) is not int or used < 0:
            continue
        rec = {
            'available': True,
            'rule_id': rid_str[:12],
            'server_id': sid,
            'used_bytes': used,
            'raw_used_bytes': used,
            'calibrated': False,
            'limit_bytes': raw_max,
            'from': entry['from'],
            'to': entry['to'],
            'complete': True,
            'remaining_bytes': max(0, raw_max - used),
        }
        rname = str(entry.get('name') or '').strip()[:32]
        if rname:
            rec['rule_name'] = rname
        out[str(sid)] = rec
    return out


def _local_midnight(y: int, m: int, day: int, tz) -> dt.datetime:
    """Return local midnight for (y, m, day), normalizing spring-forward midnight DST gaps via UTC."""
    naive = dt.datetime(y, m, day, 0, 0, 0)
    cand = naive.replace(tzinfo=tz)
    roundtrip = cand.astimezone(dt.timezone.utc).astimezone(tz)
    if roundtrip.date() == naive.date() and (roundtrip.hour, roundtrip.minute, roundtrip.second) != (0, 0, 0):
        return roundtrip
    return cand


def compute_billing_cycle(reset_day: int, now_dt: dt.datetime | None = None) -> tuple[dt.datetime, dt.datetime]:
    """Compute [start, end) monthly billing window in local system timezone anchored at 00:00 on reset_day."""
    rday = max(1, min(31, int(reset_day)))
    tz = _local_tz()
    if now_dt is None:
        cur = dt.datetime.now(tz)
    elif now_dt.tzinfo is None:
        cur = now_dt.replace(tzinfo=tz)
    else:
        cur = now_dt.astimezone(tz)
    y, m = cur.year, cur.month
    cand_day = min(rday, calendar.monthrange(y, m)[1])
    cand = _local_midnight(y, m, cand_day, tz)
    if cur >= cand:
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        end_day = min(rday, calendar.monthrange(ny, nm)[1])
        return cand, _local_midnight(ny, nm, end_day, tz)
    py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
    start_day = min(rday, calendar.monthrange(py, pm)[1])
    return _local_midnight(py, pm, start_day, tz), cand


def _read_small_text(path: Path, limit: int = 8192) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    except OSError:
        return None
    try:
        chunks, rem = [], limit
        while rem > 0:
            b = os.read(fd, min(4096, rem))
            if not b:
                break
            chunks.append(b)
            rem -= len(b)
        return b''.join(chunks).decode('utf-8', errors='ignore')
    except OSError:
        return None
    finally:
        os.close(fd)


def probe_local_links(
    prefer_direct: bool = False,
    cgroup_dir: Path | None = None,
    proc_dir: Path | None = None,
    run_dir: Path | None = None,
) -> list[dict]:
    """Zero-fork local health check for dual reverse SSH tunnels and local Clash (:7890) proxy."""
    cg_base = CGROUP_SYSTEM_SLICE if cgroup_dir is None else Path(cgroup_dir)
    pr_base = PROC_ROOT if proc_dir is None else Path(proc_dir)
    rn_base = Path('/run') if (run_dir is None and cgroup_dir is None and proc_dir is None) else (Path(run_dir) if run_dir is not None else None)
    units = (
        ('tun_us', '美优隧道', 'thinksmart-intercom-tunnel.service', 'thinksmart-intercom-tunnel.up'),
        ('tun_jp', '绿云隧道', 'thinksmart-intercom-tunnel-jp.service', 'thinksmart-intercom-tunnel-jp.up'),
    )
    links = []
    any_found = False
    for lid, label, unit, up_name in units:
        if cgroup_dir is None and unit == 'thinksmart-intercom-tunnel-jp.service' and not Path('/etc/systemd/system/multi-user.target.wants/thinksmart-intercom-tunnel-jp.service').exists():
            continue
        raw_procs = _read_small_text(cg_base / unit / 'cgroup.procs', 2048)
        if raw_procs is None:
            continue
        any_found = True
        pids = []
        for line in raw_procs.splitlines():
            s = line.strip()
            if s.isdigit():
                pids.append(int(s))
        if not pids:
            links.append({'id': lid, 'name': label, 'status': 'bad', 'detail': '未运行'})
            continue
        has_ssh = False
        for pid in pids[:8]:
            comm = (_read_small_text(pr_base / str(pid) / 'comm', 64) or '').strip().lower()
            if comm == 'ssh':
                has_ssh = True
                break
        if has_ssh:
            if rn_base is None or (rn_base / up_name).exists():
                links.append({'id': lid, 'name': label, 'status': 'ok', 'detail': '已连通'})
            else:
                links.append({'id': lid, 'name': label, 'status': 'warn', 'detail': '握手中'})
        else:
            links.append({'id': lid, 'name': label, 'status': 'warn', 'detail': '重连中'})

    clash_procs = _read_small_text(cg_base / 'mihomo.service' / 'cgroup.procs', 2048)
    if clash_procs is not None:
        any_found = True
        pids = [int(x.strip()) for x in clash_procs.splitlines() if x.strip().isdigit()]
        if not pids:
            links.append({'id': 'clash', 'name': 'Clash代理', 'status': 'bad', 'detail': '未运行'})
        else:
            listening = None
            net_order = ('tcp6', 'tcp') if pr_base == Path('/proc') else ('tcp', 'tcp6')
            for net_name in net_order:
                raw_tcp = _read_small_text(pr_base / 'net' / net_name, 65536)
                if raw_tcp is not None:
                    if listening is None:
                        listening = False
                    for ln in raw_tcp.splitlines()[1:]:
                        parts = ln.split()
                        if len(parts) >= 4 and parts[1].upper().endswith(':1ED2') and parts[3].upper() == '0A':
                            listening = True
                            break
                if listening:
                    break
            if listening is False:
                links.append({'id': 'clash', 'name': 'Clash代理', 'status': 'bad', 'detail': '端口异常'})
            elif prefer_direct:
                links.append({'id': 'clash', 'name': 'Clash代理', 'status': 'warn', 'detail': '直连兜底'})
            else:
                links.append({'id': 'clash', 'name': 'Clash代理', 'status': 'ok', 'detail': '正常 :7890'})
    return links if any_found else []


_NOTE_CACHE = {}
_PER_MONTH_RE = re.compile(r'\s*(?:/|每|per\s)\s*(?:months?|mo|m|月)\s*$', re.IGNORECASE)


def _tidy_note(out: dict) -> dict:
    """Conventions of Nezha's own notes: 0 = free, -1 = pay as you go, year 0000 = never expires, "1TB/Month"."""
    if out.get('traffic_limit'):
        out['traffic_limit'] = _PER_MONTH_RE.sub('', out['traffic_limit']) or out['traffic_limit']
    price = re.sub(r'[^\d.-]', '', out.get('price') or '')
    if price == '-1' or re.fullmatch(r'0+(?:\.0+)?', price):
        out['price'] = '按量付费' if price == '-1' else '免费'
        out.pop('cycle', None)
    if str(out.get('expires') or '').startswith('0000'):
        out.pop('expires')
    return out


def _extract_note(note):
    raw_str = note if isinstance(note, str) and len(note) <= 4096 else None
    if raw_str is not None and raw_str in _NOTE_CACHE:
        return _NOTE_CACHE[raw_str]
    if isinstance(note, str):
        try:
            note = json.loads(note or '{}')
        except ValueError:
            note = None
    out = None
    if isinstance(note, dict):
        out = {}
        plan, bill = note.get('planDataMod'), note.get('billingDataMod')
        if isinstance(plan, dict):
            for k, src, lim in (('bandwidth', 'bandwidth', 20), ('traffic_limit', 'trafficVol', 20), ('route', 'networkRoute', 20)):
                if plan.get(src):
                    out[k] = str(plan[src])[:lim]
            tt = str(plan.get('trafficType') or '')
            if tt == '2':
                out['traffic_type'] = '双向'
            elif tt == '1':
                out['traffic_type'] = '单向'
            v6 = str(plan.get('IPv6') or '')
            if v6 in ('0', '1'):
                out['ipv6'] = (v6 == '1')
        if isinstance(bill, dict):
            for k, src, lim in (('price', 'amount', 20), ('cycle', 'cycle', 15), ('expires', 'endDate', 35), ('start_date', 'startDate', 35)):
                if bill.get(src):
                    out[k] = str(bill[src])[:lim]
            ar = str(bill.get('autoRenewal') or '')
            if ar in ('0', '1'):
                out['auto_renewal'] = (ar == '1')
        _tidy_note(out)
    if raw_str is not None:
        if len(_NOTE_CACHE) >= 64:
            _NOTE_CACHE.pop(next(iter(_NOTE_CACHE)))
        _NOTE_CACHE[raw_str] = out
    return out


_TRAF_VOL_RE = re.compile(r'^\s*(\d+(?:\.\d+)?)\s*([TGMK])i?B?\s*$', re.IGNORECASE)


def _parse_traffic_vol_bytes(val) -> int:
    if not isinstance(val, str) or not val.strip():
        return 0
    m = _TRAF_VOL_RE.match(val)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2).upper()
    mult = {'T': 10**12, 'G': 10**9, 'M': 10**6, 'K': 10**3}.get(unit, 0)
    return int(round(num * mult)) if (mult and math.isfinite(num) and num > 0) else 0


def _parse_billing_stamp(value) -> float | None:
    ts = _parse_stamp(value)
    if ts is not None:
        return ts
    if not isinstance(value, str):
        return None
    s = value.strip()
    tz = _local_tz()
    if len(s) == 10 and s[4:5] == '-' and s[7:8] == '-':
        try:
            d = dt.date.fromisoformat(s)
            return dt.datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    try:
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
        return parsed.timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _derive_reset_day(start_date_str) -> int | None:
    ts = _parse_billing_stamp(start_date_str)
    if not ts or ts <= 0:
        return None
    try:
        d = dt.datetime.fromtimestamp(ts, tz=_local_tz()).day
        return d if 1 <= d <= 31 else None
    except (OSError, OverflowError, ValueError):
        return None


_STAMP_CACHE = {}
_FRAC_RE = re.compile(r'\.(\d+)')


def _parse_stamp(value):
    if not isinstance(value, str):
        return None
    if len(value) <= 64 and value in _STAMP_CACHE:
        return _STAMP_CACHE[value]
    stamp = None
    try:
        norm = value.replace('Z', '+00:00')
        parsed = dt.datetime.fromisoformat(norm)
        if parsed.tzinfo is not None:
            stamp = parsed.timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        try:
            norm = _FRAC_RE.sub(lambda m: '.' + (m.group(1)[:6]).ljust(6, '0'), value.replace('Z', '+00:00'), count=1)
            parsed = dt.datetime.fromisoformat(norm)
            if parsed.tzinfo is not None:
                stamp = parsed.timestamp()
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    if len(value) <= 64:
        if len(_STAMP_CACHE) >= 128:
            _STAMP_CACHE.pop(next(iter(_STAMP_CACHE)))
        _STAMP_CACHE[value] = stamp
    return stamp


def normalize(payload, ids=None):
    """Viewer count (`online`) is NOT server health; derive health from last_active.
    When `ids` is None, auto-discover all upstream Nezha servers sorted by (-display_index, id)."""
    if not isinstance(payload, dict):
        raise ValueError('Invalid dashboard object')
    now = number(payload.get('now')) / 1000
    if not now:
        raise ValueError('Missing dashboard timestamp')
    by_id = {}
    order_keys = {}
    raw = payload.get('servers')
    if not isinstance(raw, list):
        raise ValueError('Missing server list')
    id_set = set(ids) if ids is not None else None
    for item in raw:
        if not isinstance(item, dict) or type(item.get('id')) is not int:
            continue
        if id_set is not None and item['id'] not in id_set:
            continue
        ident = item['id']
        try:
            disp_idx = int(item.get('display_index') or 0) if not isinstance(item.get('display_index'), bool) else 0
        except (TypeError, ValueError):
            disp_idx = 0
        order_keys[ident] = (-disp_idx, ident)
        host, state = item.get('host'), item.get('state')
        stamp = _parse_stamp(item.get('last_active'))
        if stamp is not None and stamp < 1e9:
            stamp = None  # Go's zero time: the panel restarted and has not heard from this server yet
        entry = {'id': ident, 'alive': None if stamp is None else -5 <= now - stamp <= 20,
                 'last_active': stamp or 0}
        if 'name' in item and isinstance(item['name'], str) and item['name'].strip():
            entry['name'] = item['name'].strip()[:80]
        if 'country_code' in item and isinstance(item['country_code'], str) and item['country_code'].strip():
            entry['country'] = item['country_code'].strip()[:2].lower()
        if isinstance(host, dict):
            for key in ('mem_total', 'disk_total'):
                if key in host:
                    val = number(host[key])
                    if val > 0:
                        entry[key] = val
            if 'swap_total' in host:
                entry['swap_total'] = number(host['swap_total'])
            cpu_model, cpu_cores = _parse_cpu_spec(host.get('cpu'))
            if cpu_model:
                entry['cpu_model'] = cpu_model
            if cpu_cores > 0:
                entry['cpu_cores'] = cpu_cores
            for hk, out_k, lim in (('platform', 'platform', 24), ('arch', 'arch', 16), ('virtualization', 'virt', 16)):
                hv = host.get(hk)
                if isinstance(hv, str) and hv.strip():
                    entry[out_k] = hv.strip()[:lim]
        # Missing whole metadata objects mean unchanged; malformed notes must not
        # discard valid expiry information or stop the other node updates.
        if 'public_note' in item:
            note_meta = _extract_note(item['public_note'])
            if note_meta is not None:
                entry.update(note_meta)
                entry['note_keys'] = sorted(note_meta)
                if 'traffic_reset_day' not in entry and entry.get('start_date'):
                    rday = _derive_reset_day(entry['start_date'])
                    if rday:
                        entry['traffic_reset_day'] = rday
        # Go omits zero-valued counters inside a present state object.
        if 'state' in item and not isinstance(state, dict):
            entry['alive'] = None
        if isinstance(state, dict):
            entry.update({key: number(state.get(key)) for key in NUMBERS})
        by_id[ident] = entry
    if ids is not None:
        return [by_id[i] for i in ids if i in by_id]
    return [by_id[i] for i in sorted(by_id, key=lambda k: order_keys[k])]


def _fmt_bytes_short(n, rate=False):
    n = max(0.0, float(n or 0))
    units = ('B', 'KB', 'MB', 'GB', 'TB')
    i = 0
    while n >= 1024.0 and i < 4:
        n /= 1024.0
        i += 1
    txt = f'{n:.0f}' if i == 0 or n >= 100 else (f'{n:.1f}' if n >= 10 else f'{n:.2f}')
    return f'{txt} {units[i]}{"/s" if rate else ""}'


def _same_iso_instant(a, b) -> bool:
    if a == b:
        return True
    if not a or not b:
        return False
    try:
        da = dt.datetime.fromisoformat(str(a).strip().replace('Z', '+00:00'))
        db = dt.datetime.fromisoformat(str(b).strip().replace('Z', '+00:00'))
        if da.tzinfo is not None and db.tzinfo is not None:
            return abs((da - db).total_seconds()) < 1.0
    except ValueError:
        pass
    return False


_BILLING_NY_RE = re.compile(r'(\d+)\s*(?:年|年付|yr|yrs|year|years)')


def _billing_cycle_mult(raw_cycle) -> float:
    cyc = str(raw_cycle or 'year').strip().lower()
    if cyc in ('once', 'one-time', 'onetime', '一次性', '买断', '永久'):
        return 0.0
    if cyc in ('month', 'monthly', '月', '月付'):
        return 12.0
    if cyc in ('quarter', 'quarterly', '季', '季付'):
        return 4.0
    if cyc in ('halfyear', 'semiannually', 'semi-annually', '半年', '半年付'):
        return 2.0
    if cyc in ('biennial', 'biennially', '2年', '两年', '两年付', '二年', '2year', '2years', '2yr'):
        return 0.5
    if cyc in ('triennial', 'triennially', '3年', '三年', '三年付', '3year', '3years', '3yr'):
        return 1.0 / 3.0
    m_ny = _BILLING_NY_RE.fullmatch(cyc)
    if m_ny and int(m_ny.group(1)) >= 1:
        return 1.0 / int(m_ny.group(1))
    return 1.0


def _rolled(s: dict) -> dict:
    """A server that renews itself never expires: move a past end date on by whole billing cycles."""
    if s.get('auto_renewal') is not True or not s.get('expires'):
        return s
    ts = _parse_billing_stamp(s['expires'])
    mult = _billing_cycle_mult(s.get('cycle'))
    if not ts or ts > time.time() or not mult:
        return s
    months, tz = round(12 / mult), _local_tz()
    with contextlib.suppress(ValueError, OverflowError, OSError):
        d, now = dt.datetime.fromtimestamp(ts, tz=tz), dt.datetime.now(tz)
        for n in range(1, 241):
            y, m = divmod(d.year * 12 + d.month - 1 + months * n, 12)
            cand = d.replace(year=y, month=m + 1, day=min(d.day, calendar.monthrange(y, m + 1)[1]))
            if cand > now:
                return {**s, 'expires': cand.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')}
    return s


def _price_to_year(raw_price, cycle) -> tuple[str, float] | None:
    raw = str(raw_price or '').strip().lower()
    m = _PRICE_NUM_RE.search(raw)
    if not m:
        return None
    cur = next((c for c, _, _, marks in PRICE_CURRENCIES if any(k in raw for k in marks)), 'usd')
    return cur, float(m.group(1)) * _billing_cycle_mult(cycle)


def summarize_fleet_billing(servers):
    usd_year = 0.0
    cny_year = 0.0
    others = {}
    nearest = None
    now_s = time.time()
    for s in servers or ():
        yearly = _price_to_year(s.get('price'), s.get('cycle'))
        if yearly:
            cur, amt = yearly
            if cur == 'usd':
                usd_year += amt
            elif cur in ('cny', 'jpy'):
                cny_year += amt * next(r for c, _, r, _ in PRICE_CURRENCIES if c == cur)
            else:
                others[cur] = others.get(cur, 0.0) + amt
        ts = _parse_billing_stamp(s.get('expires'))
        if ts:
            days = math.ceil((ts - now_s) / 86400.0)
            if nearest is None or days < nearest[0]:
                nearest = (days, str(s.get('name') or ''))
    rates = {c: r for c, _, r, _ in PRICE_CURRENCIES}
    equiv_cny_year = round(usd_year * rates['usd'] + cny_year + sum(v * rates[c] for c, v in others.items()))
    equiv_cny_month = round(equiv_cny_year / 12.0)
    return {
        'usd_year': round(usd_year, 2),
        'cny_year': round(cny_year, 2),
        'other_year': {next(z for c, z, _, _ in PRICE_CURRENCIES if c == k): round(v, 2) for k, v in others.items()},
        'equiv_cny_year': equiv_cny_year,
        'equiv_cny_month': equiv_cny_month,
        'nearest': nearest,
    }


# How people call a server by its country: spoken word -> panel country code.
_COUNTRY_WORDS = (
    ('美国', 'us'), ('日本', 'jp'), ('香港', 'hk'), ('台湾', 'tw'), ('新加坡', 'sg'), ('韩国', 'kr'), ('德国', 'de'),
    ('法国', 'fr'), ('英国', 'gb'), ('荷兰', 'nl'), ('越南', 'vn'), ('加拿大', 'ca'), ('澳大利亚', 'au'), ('澳洲', 'au'),
    ('俄罗斯', 'ru'), ('印度', 'in'), ('泰国', 'th'), ('马来西亚', 'my'), ('土耳其', 'tr'), ('瑞士', 'ch'), ('瑞典', 'se'),
)
_SMALL_SHORT = {'us': '美小', 'jp': '日小', 'hk': '港小', 'de': '德小', 'gb': '英小', 'kr': '韩小'}  # 「美小」= 美国小鸡
_SRV_GENERIC_SUFFIX_RE = re.compile(r'(服务器|主力|小鸡|优化线路|线路|节点|vps|鸡)+$', re.IGNORECASE)


def upstream_reason(err: str) -> str:
    """Why the panel cannot be read, in words an owner can act on."""
    if not err:
        return ''
    if err in ('WSServerHandshakeError', 'ContentTypeError'):
        return '面板没有放行实时数据：可能要登录才能看，或反向代理没有转发 WebSocket'
    if 'DNS' in err or err == 'gaierror':
        return '找不到这个面板网址'
    if 'Certificate' in err or 'SSL' in err:
        return '面板网址的安全证书有问题'
    if err in ('ValueError', 'JSONDecodeError'):
        return '这个网址回的不是哪吒面板的数据'
    if 'Timeout' in err:
        return '面板一直没有回应'
    return '网络连不到面板'


def _is_main_line(name) -> bool:
    return str(name or '').startswith('美国优化')


def _match_by_country(srv_list, q_low: str, main_id=None):
    main = next((s for s in srv_list if s.get('id') == main_id), None)
    if main is not None and ('主力' in q_low or (_is_main_line(main.get('name')) and '美优' in q_low)):
        return main
    for word, cc in _COUNTRY_WORDS:
        small = f'{word}小鸡' in q_low or _SMALL_SHORT.get(cc, '\0') in q_low
        if not small and word not in q_low:
            continue
        # 先按名字认：面板按 IP 猜的国家常常不准，「日本小鸡」可能挂着英国旗
        named = [s for s in srv_list if word in str(s.get('name') or '')]
        here = named + [s for s in srv_list if s not in named and str(s.get('country') or '').lower() == cc]
        if small:
            tagged = [s for s in here if '小鸡' in str(s.get('name') or '')]
            here = tagged or [s for s in here if s is not main] or here
        if here:
            return main if not small and any(s is main for s in here) else here[0]
    return None


def _match_server_by_query(servers, q_low: str, main_id=3):
    srv_list = list(servers or ())
    # 1. Exact full server name match (longest first so "美国硅谷主力" beats shorter names)
    for s in sorted(srv_list, key=lambda x: len(str(x.get('name') or '')), reverse=True):
        sname = str(s.get('name') or '').lower()
        if sname and sname in q_low:
            return s
    # 2. Dynamic core-region keyword match from live server names (e.g. "美国硅谷主力" -> "美国硅谷", "硅谷")
    candidates = []
    for s in srv_list:
        sname = str(s.get('name') or '').strip().lower()
        core = _SRV_GENERIC_SUFFIX_RE.sub('', sname).strip()
        if len(core) >= 2:
            candidates.append((core, s))
            if core.startswith(('美国', '日本', '中国')) and len(core) >= 4:
                candidates.append((core[2:], s))
    for kw, s in sorted(candidates, key=lambda pair: len(pair[0]), reverse=True):
        if kw in q_low:
            return s
    # 3. The main server and "the one in Japan"
    return _match_by_country(srv_list, q_low, main_id)


def _fmt_dur_zh(seconds: float) -> str:
    sec = max(1, int(round(float(seconds or 0))))
    if sec < 60:
        return f'{sec} 秒'
    mins = sec // 60
    if mins < 60:
        return f'{mins} 分钟'
    hrs, rem_m = divmod(mins, 60)
    if hrs < 24:
        return f'{hrs} 小时 {rem_m} 分钟' if rem_m else f'{hrs} 小时'
    days, rem_h = divmod(hrs, 24)
    return f'{days} 天 {rem_h} 小时' if rem_h else f'{days} 天'


def _fmt_hm_zh(wall_ts: float) -> str:
    try:
        tz = _local_tz()
        d_ev = dt.datetime.fromtimestamp(float(wall_ts), tz=tz)
        d_now = dt.datetime.fromtimestamp(time.time(), tz=tz)
        delta_days = (d_now.date() - d_ev.date()).days
        prefix = '' if delta_days == 0 else ('昨日' if delta_days == 1 else f'{d_ev.month}月{d_ev.day}日')
        return f'{prefix}{d_ev.hour:02d}点{d_ev.minute:02d}分'
    except Exception:
        return '刚才'


def _detect_isp_in_query(q_low: str) -> str | None:
    if '电信' in q_low:
        return '电信'
    if '移动' in q_low:
        return '移动'
    if '联通' in q_low:
        return '联通'
    return None


def _detect_compare_mode(q_low: str, focus: str = '') -> str | None:
    has_who = any(p in q_low for p in ('哪台', '哪个', '哪一', '谁', '排行', '对比', '比较'))
    if (
        any(k in q_low for k in ('哪台最快', '哪个最快', '延迟最低', '延时最低', 'ping最低', '哪台延迟低', '最快的是', '最流畅', '推荐哪台'))
        or (has_who and any(s in q_low for s in ('最快', '延迟低', '延时低', '延迟最低', '延时最低', '更低', '更快')))
    ):
        return 'lat_low'
    if (
        any(k in q_low for k in ('哪台最慢', '哪个最慢', '延迟最高', '延时最高', 'ping最高', '哪台延迟高', '最卡', '哪台最差'))
        or (has_who and any(s in q_low for s in ('最慢', '最差', '延迟高', '延时高', '延迟最高', '延时最高')))
    ):
        return 'lat_high'
    if any(k in q_low for k in ('磁盘最满', '存储最高', '存储最满', '硬盘最满', '空间最少', '哪台快满了')) or (
        has_who and any(s in q_low for s in ('磁盘满', '硬盘满', '空间少', '最满'))
    ):
        return 'disk_high'
    if any(k in q_low for k in ('内存最高', '内存最满', '内存最大', '内存占用最高')) or (
        has_who and '内存' in q_low and any(s in q_low for s in ('最高', '最大', '最满', '最多'))
    ):
        return 'mem_high'
    if any(k in q_low for k in ('负载最低', '最闲', '最空', '占用最低', 'cpu最低')) or (
        has_who and any(s in q_low for s in ('最闲', '最轻', '负载低'))
    ):
        return 'load_low'
    if focus == 'compare' or any(k in q_low for k in ('负载最高', '最忙', '占用最高', 'cpu最高', '压力最大', '哪台负载高')) or (
        has_who and any(s in q_low for s in ('最忙', '负载高', '压力大'))
    ):
        return 'load_high'
    return None


def _main_id(snap: dict) -> int:
    return snap.get('main_id') or (snap.get('traffic') or {}).get('server_id') or 3


_KUMA_VOICE_WORDS = ('kuma', '服务监控', '网站监控', '站点监控', '服务状态', '服务异常', '在线服务', 'uptime')


def _is_kuma_voice_query(q_low: str) -> bool:
    return any(w in q_low for w in _KUMA_VOICE_WORDS)


def resolve_voice_ui_cmd(snap: dict, query: str = '', focus: str = '') -> str:
    q = (str(query or '') + ' ' + str(focus or '')).strip().lower()
    src = snap.get('monitor_source')
    if src == 'kuma' or (src == 'both' and _is_kuma_voice_query(q)):
        return 'kuma'
    servers = snap.get('servers') or []
    matched = _match_server_by_query(servers, q, _main_id(snap))
    if matched is not None and isinstance(matched.get('id'), int):
        sid = matched['id']
        if sid == _main_id(snap) and (focus == 'carriers' or '三网' in q):
            return 'isp'
        ask_isp = _detect_isp_in_query(q)
        if ask_isp == '电信':
            return f'detail_{sid}_ct'
        if ask_isp == '移动':
            return f'detail_{sid}_cm'
        if ask_isp == '联通':
            return f'detail_{sid}_cu'
        return f'detail_{sid}'
    cmp_mode = _detect_compare_mode(q, focus)
    if cmp_mode:
        return 'fleet_lat' if cmp_mode.startswith('lat_') else 'fleet_load'
    if focus == 'expiry' or any(k in q for k in ('到期', '续费', '过期')):
        return 'fleet_exp'
    if focus == 'carriers' or any(k in q for k in ('三网', '延迟', '延时', '电信', '联通', '移动', 'ping')):
        return 'isp'
    if focus in ('billing', 'events') or any(
        k in q for k in ('账单', '年费', '多少钱', '总览', '掉线', '离线记录', '隧道', '代理', 'clash')
    ):
        return 'fleet'
    return 'overview'


def build_voice_summary(snap: dict, query: str = '', focus: str = '') -> str:
    """Format a concise natural-Chinese spoken report from a Monitor.snapshot()."""
    q = (str(query or '') + ' ' + str(focus or '')).strip().lower()
    servers = snap.get('servers') or []
    raw_traffic = snap.get('traffic') or {}
    traffic = raw_traffic if raw_traffic.get('available') else (snap.get('traffic_cached') or raw_traffic)
    extra_traffic = snap.get('extra_traffic') or {}
    carriers = snap.get('carriers') or []
    unicom_map = snap.get('unicom_map') or {}
    isp_map = snap.get('isp_map') or {}
    local_links = snap.get('local_links') or []
    offline_since = snap.get('offline_since') or {}
    events = snap.get('events') or []
    connected = bool(snap.get('connected'))
    main_id = _main_id(snap)
    main_name = next((str(s.get('name') or '') for s in servers if s.get('id') == main_id), '') or '美国优化线路'
    main_short = '美优' if _is_main_line(main_name) else main_name
    gap = snap.get('panel_gap') or None
    age = snap.get('age')
    old_note = ''
    if not connected and isinstance(age, (int, float)) and age >= STALE_VOICE_AFTER and snap.get('nezha_configured') is not False:
        old_note = f'监控面板暂时连不上，这是 {_fmt_dur_zh(age)}前的情况：'

    def _days_left(s: dict, days: int) -> str:
        if days < 0:
            return '已到期'
        return f'{days} 天后自动续费' if s.get('auto_renewal') is True else f'还剩 {days} 天'

    def _fmt_quota_zh(num_bytes: int | float, prefer_tb: bool = False) -> str:
        b = int(round(max(0.0, float(num_bytes or 0))))
        if prefer_tb and b >= 1_000_000_000_000 and b % 1_000_000_000_000 == 0:
            return f'{b // 1_000_000_000_000} TB'
        return f'{b / 1e9:.0f} GB'

    def _fmt_rule_sentence(srv_name: str, tr_obj: dict) -> str:
        if not tr_obj or not tr_obj.get('available') or not (tr_obj.get('limit_bytes', 0) > 0):
            return f'{srv_name}的周期流量暂时还在同步中。'
        lim_b = tr_obj['limit_bytes']
        used_gb = tr_obj['used_bytes'] / 1e9
        lim_gb = lim_b / 1e9
        is_local = tr_obj.get('source') == 'local'
        lim_txt = _fmt_quota_zh(lim_b, prefer_tb=is_local)
        pct = min(100.0, max(0.0, 100.0 * used_gb / lim_gb))
        rem_b = tr_obj.get('remaining_bytes')
        approx = '约 ' if tr_obj.get('calibrated') else ''
        rday = tr_obj.get('reset_day')
        reset_txt = f'每月{int(rday)}日零点' if isinstance(rday, int) and 1 <= rday <= 31 else '按月'
        daily_txt = ''
        try:
            to_dt = dt.datetime.fromisoformat(tr_obj['to'].replace('Z', '+00:00')).astimezone(_local_tz())
            if isinstance(rday, int) and 1 <= rday <= 31:
                reset_txt = f'{to_dt.month}月{to_dt.day}日零点（每月{rday}日）'
            else:
                reset_txt = f'{to_dt.month}月{to_dt.day}日零点'
            days_left = (to_dt.timestamp() - time.time()) / 86400.0
            if rem_b is not None and days_left > 0.2:
                per_day = (rem_b / 1e9) / max(0.5, days_left)
                daily_txt = f'，重置前日均可用约 {per_day:.0f} GB'
        except Exception:
            pass
        if rem_b is not None:
            rem_gb = rem_b / 1e9
            rem_txt = f'{rem_b / 1e12:.2f} TB' if (is_local and rem_b >= 1_000_000_000_000) else f'{rem_gb:.0f} GB'
            return (f'{srv_name}本期已用{approx}{used_gb:.0f} GB，总额度 {lim_txt}（已用 {pct:.0f}%），'
                    f'剩余{approx}{rem_txt}，{reset_txt}重置{daily_txt}。')
        return f'{srv_name}本期已记录 {used_gb:.1f} GB（总额度 {lim_txt}），{reset_txt}重置。'

    def _fleet_traffic_sentence() -> str:
        bits = []
        q_sid = traffic.get('server_id', main_id)
        for s in servers:
            sid = s.get('id')
            nm = str(s.get('name') or f'#{sid}')
            if sid == q_sid and traffic.get('available') and (traffic.get('limit_bytes') or 0) > 0:
                rem_b = traffic.get('remaining_bytes')
                rem_part = f'，剩约 {rem_b / 1e9:.0f} GB' if rem_b is not None else ''
                r_day = int(traffic.get('reset_day') or s.get('traffic_reset_day') or 16)
                bits.append(f'{nm} {_fmt_quota_zh(traffic["limit_bytes"])}（每月{r_day}日重置{rem_part}）')
            elif str(sid) in extra_traffic and extra_traffic[str(sid)].get('available') is not False and (extra_traffic[str(sid)].get('limit_bytes') or 0) > 0:
                er = extra_traffic[str(sid)]
                r_day = er.get('reset_day') or s.get('traffic_reset_day')
                r_lbl = f'每月{int(r_day)}日重置' if r_day else '按月重置'
                if er.get('remaining_bytes') is not None:
                    rem_part = f'，剩 {er["remaining_bytes"] / 1e9:.0f} GB'
                else:
                    rem_part = f'，已计 {(er.get("used_bytes") or 0) / 1e9:.1f} GB'
                bits.append(f'{nm} {_fmt_quota_zh(er["limit_bytes"], prefer_tb=True)}（{r_lbl}{rem_part}）')
        return ('各服务器月流量与重置时间：' + '；'.join(bits) + '。') if bits else _traffic_sentence()

    def _traffic_sentence():
        return _fmt_rule_sentence(main_name, traffic)

    def _carrier_sentence():
        if not carriers:
            return f'{main_name}的三网延迟数据暂时还未就绪。'
        ordered = sorted(carriers[:3], key=lambda c: _carrier_order_key(str(c.get('name') or '')))
        parts = []
        for c in ordered:
            ms = c.get('latest_ms')
            loss = c.get('loss_pct') or 0.0
            if c.get('stale'):
                ms_s = '数据陈旧'
            else:
                ms_s = f'{ms:.0f} 毫秒' if ms is not None else '超时'
            loss_s = f'（丢包 {loss:.1f}%）' if loss >= 1.0 else ''
            parts.append(f"{c['name']} {ms_s}{loss_s}")
        kind = '三网' if any(_detect_isp_in_query(str(c.get('name') or '')) for c in ordered) else '线路'
        return f'{main_name}当前{kind}延迟：' + '，'.join(parts) + '。'

    def _billing_sentence():
        bill = summarize_fleet_billing(servers)
        cost_parts = []
        if bill['usd_year'] > 0:
            u_txt = f"{bill['usd_year']:.0f}" if bill['usd_year'].is_integer() else f"{bill['usd_year']:.2f}"
            cost_parts.append(f'{u_txt} 美元')
        if bill['cny_year'] > 0:
            c_txt = f"{bill['cny_year']:.0f}" if bill['cny_year'].is_integer() else f"{bill['cny_year']:.2f}"
            cost_parts.append(f'{c_txt} 元人民币')
        cost_parts += [f'{v:.0f} {z}' for z, v in bill['other_year'].items() if v > 0]
        joined = '加 '.join(cost_parts) if cost_parts else '暂无标价'
        near = bill['nearest']
        near_srv = next((s for s in servers if near and str(s.get('name') or '') == near[1]), {})
        near_txt = f'；最近到期的是{near[1]}，{_days_left(near_srv, near[0])}' if near else ''
        return (f"当前共 {len(servers)} 台服务器，年度续费账单合计 {joined}，"
                f"折合人民币约每年 {bill['equiv_cny_year']} 元（月均约 {bill['equiv_cny_month']} 元）{near_txt}。")

    def _gap_text() -> str:
        return (f"{gap['count']} 台服务器从{_fmt_hm_zh(gap['since'])}起同时没有上报（{_fmt_dur_zh(time.time() - gap['since'])}），"
                '多半是监控面板那边的问题，服务器本身不一定有事')

    def _events_sentence():
        now_w = time.time()
        cur_off = []
        for s in servers:
            if s.get('alive') is False:
                since_ts = offline_since.get(str(s.get('id')))
                if since_ts:
                    cur_off.append(f"{s.get('name')}（自{_fmt_hm_zh(since_ts)}起已离线 {_fmt_dur_zh(now_w - since_ts)}）")
                else:
                    cur_off.append(str(s.get('name')))
        rec_items = [e for e in events if isinstance(e, dict) and e.get('type') == 'recovered'][:2]

        def _was_off(e: dict) -> str:
            dur = _fmt_dur_zh(e.get('duration_s', 60))
            if e.get('fleet'):
                return f'同时断了 {dur}，多半是监控面板那边的问题'
            return f'最多离线 {dur}' if e.get('approx') else f'曾离线 {dur}'
        segments = [_gap_text() + '。'] if gap else []
        if cur_off:
            segments.append('当前正在离线：' + '、'.join(cur_off) + '。')
        if rec_items:
            r_bits = [
                f"{_fmt_hm_zh(e.get('at', now_w))}{e.get('name', '节点')}恢复在线（{_was_off(e)}）"
                for e in rec_items
            ]
            segments.append('最近恢复记录：' + '；'.join(r_bits) + '。')
        if not segments:
            return f'近期监控期间全部 {len(servers)} 台服务器持续稳定在线，没有掉线记录。'
        return ''.join(segments)

    def _compare_sentence(mode: str, ask_isp: str | None) -> str:
        online = [s for s in servers if s.get('alive') is True]
        if not online:
            return '当前暂无在线服务器可供横向对比。'
        if mode in ('lat_low', 'lat_high'):
            target_isp = ask_isp or '联通'
            scored = []
            for s in online:
                sid_s = str(s.get('id'))
                ms_val = None
                srv_isps = isp_map.get(sid_s)
                if isinstance(srv_isps, dict) and isinstance(srv_isps.get(target_isp), dict):
                    ms_val = srv_isps[target_isp].get('ms')
                if ms_val is None and target_isp == '联通':
                    u_obj = unicom_map.get(sid_s)
                    if isinstance(u_obj, dict):
                        ms_val = u_obj.get('ms')
                if ms_val is None and s.get('id') == main_id and carriers:
                    c_match = next((c for c in carriers if target_isp in str(c.get('name') or '')), None)
                    if c_match:
                        ms_val = c_match.get('latest_ms')
                if isinstance(ms_val, (int, float)) and ms_val > 0:
                    scored.append((float(ms_val), str(s.get('name') or f"#{s.get('id')}")))
            if not scored:
                return f'各节点的{target_isp}探测延迟正在同步中，请几秒后再试。'
            scored.sort(key=lambda x: x[0], reverse=(mode == 'lat_high'))
            top_bits = [f'{nm} {ms:.0f} 毫秒' for ms, nm in scored[:3]]
            if mode == 'lat_low':
                tail = f'；最高的是{scored[-1][1]} {scored[-1][0]:.0f} 毫秒' if len(scored) > 3 else ''
                return f'当前{target_isp}延迟最低的是：' + '、'.join(top_bits) + f'{tail}。'
            tail = f'；最低的是{scored[-1][1]} {scored[-1][0]:.0f} 毫秒' if len(scored) > 3 else ''
            return f'当前{target_isp}延迟最高的是：' + '、'.join(top_bits) + f'{tail}。'
        if mode == 'disk_high':
            scored = []
            for s in online:
                dtot = number(s.get('disk_total'))
                dpct = (100.0 * number(s.get('disk_used')) / dtot) if dtot > 0 else 0.0
                scored.append((dpct, str(s.get('name') or '')))
            scored.sort(key=lambda x: x[0], reverse=True)
            bits = [f'{nm} {pct:.0f}%' for pct, nm in scored[:3]]
            return '当前磁盘占用最高的是：' + '、'.join(bits) + '。'
        if mode == 'mem_high':
            scored = []
            for s in online:
                mtot = number(s.get('mem_total'))
                mpct = (100.0 * number(s.get('mem_used')) / mtot) if mtot > 0 else 0.0
                scored.append((mpct, str(s.get('name') or '')))
            scored.sort(key=lambda x: x[0], reverse=True)
            bits = [f'{nm} {pct:.0f}%' for pct, nm in scored[:3]]
            return '当前内存占用最高的是：' + '、'.join(bits) + '。'
        scored = []
        for s in online:
            cpu_p = number(s.get('cpu'))
            mtot = number(s.get('mem_total'))
            mem_p = (100.0 * number(s.get('mem_used')) / mtot) if mtot > 0 else 0.0
            key_v = cpu_p * 0.7 + mem_p * 0.3
            scored.append((key_v, cpu_p, mem_p, str(s.get('name') or '')))
        scored.sort(key=lambda x: x[0], reverse=(mode != 'load_low'))
        bits = [f'{nm}（CPU {c:.1f}%、内存 {m:.0f}%）' for _, c, m, nm in scored[:3]]
        prefix = '当前最空闲的服务器是：' if mode == 'load_low' else '当前负载最高的服务器是：'
        return prefix + '、'.join(bits) + '。'

    matched_srv = _match_server_by_query(servers, q, main_id)
    ask_isp = _detect_isp_in_query(q)
    cmp_mode = _detect_compare_mode(q, focus)

    want_links = matched_srv is None and any(k in q for k in ('隧道', '反向代理', 'clash', '科学上网', '7890'))
    want_events = focus == 'events' or any(k in q for k in ('掉线', '断线', '离线记录', '挂过', '故障记录', '掉过线'))
    want_traffic = focus == 'traffic' or any(k in q for k in ('流量', '额度', '剩多少', '用了多少', '重置', '清零', '套餐包'))
    want_carrier = focus == 'carriers' or any(k in q for k in ('延迟', '延时', '三网', '电信', '联通', '移动', '丢包', 'ping'))
    want_billing = focus == 'billing' or any(k in q for k in ('多少钱', '年费', '账单', '花销', '费用', '成本', '总价'))
    want_expiry = focus == 'expiry' or any(k in q for k in ('到期', '续费', '过期'))

    if want_links and local_links:
        l_bits = [f"{lk.get('name')} {lk.get('detail')}" for lk in local_links if isinstance(lk, dict)]
        if l_bits:
            return '本机链路状态：' + '，'.join(l_bits) + '。'
    if cmp_mode and matched_srv is None:
        return old_note + _compare_sentence(cmp_mode, ask_isp)
    if want_events and matched_srv is None:
        return old_note + _events_sentence()
    if want_traffic and matched_srv is None and extra_traffic and any(k in q for k in ('所有', '全部', '各', '每台', '哪些', '汇总', '一览', '分别')):
        return old_note + _fleet_traffic_sentence()
    if want_traffic and snap.get('quota_configured') is False and not traffic.get('available') and (matched_srv is None or str(matched_srv.get('id')) not in extra_traffic):
        if matched_srv is None and extra_traffic:
            return old_note + _fleet_traffic_sentence()
        return f"还没有给{'服务器' if matched_srv is None else matched_srv.get('name', '该服务器')}设置流量额度。"
    if want_traffic and (matched_srv is None or matched_srv.get('id') == traffic.get('server_id', main_id)):
        return old_note + _traffic_sentence()
    if want_traffic and matched_srv is not None and str(matched_srv.get('id')) in extra_traffic:
        return old_note + _fmt_rule_sentence(str(matched_srv.get('name') or '该服务器'), extra_traffic[str(matched_srv['id'])])
    if want_billing and matched_srv is None:
        return _billing_sentence()
    if want_carrier and matched_srv is None:
        return old_note + _carrier_sentence()

    if matched_srv is not None:
        s = matched_srv
        alive = s.get('alive')
        if not connected and alive is None:
            if snap.get('nezha_configured') is False:
                return f"{s.get('name', '该服务器')}暂未接入实时监控（尚未配置哪吒面板地址）。"
            if snap.get('upstream_error'):
                return f"远端哪吒面板连接受阻，暂时无法获取{s.get('name', '该服务器')}的实时状态。"
            return f"{s.get('name', '该服务器')}当前数据正在同步，请稍后再试。"
        if alive is None:
            if gap and s.get('id') in (gap.get('ids') or ()):
                return old_note + f"{s.get('name', '该服务器')}暂时没有上报。{_gap_text()}。"
            return old_note + f"{s.get('name', '该服务器')}还没有上报数据，请稍后再试。"
        if alive is False:
            since_ts = offline_since.get(str(s.get('id')))
            if since_ts:
                dur_txt = _fmt_dur_zh(time.time() - float(since_ts))
                return old_note + f"注意：{s.get('name', '该服务器')}自{_fmt_hm_zh(since_ts)}起已离线 {dur_txt}，请检查机器或网络连接。"
            return old_note + f"注意：{s.get('name', '该服务器')}目前处于离线状态，请检查机器或网络连接。"
        cpu_pct = number(s.get('cpu'))
        mem_t = number(s.get('mem_total'))
        mem_u = number(s.get('mem_used'))
        mem_pct = (100.0 * mem_u / mem_t) if mem_t > 0 else 0.0
        disk_t = number(s.get('disk_total'))
        disk_u = number(s.get('disk_used'))
        disk_pct = (100.0 * disk_u / disk_t) if disk_t > 0 else 0.0
        sid_str = str(s.get('id'))
        srv_isps = dict(isp_map.get(sid_str) or {})
        if not srv_isps and s.get('id') == main_id and carriers:
            for c in carriers[:3]:
                ckey = _detect_isp_in_query(str(c.get('name') or '')) or str(c.get('name') or '')
                srv_isps[ckey] = {'ms': c.get('latest_ms'), 'loss': c.get('loss_pct') or 0.0, 'status': c.get('status', 'ok'), 'stale': bool(c.get('stale'))}
        if (ask_isp or want_carrier) and srv_isps:
            if ask_isp and ask_isp in srv_isps:
                cur_i = srv_isps[ask_isp]
                ms_v = cur_i.get('ms')
                loss_v = float(cur_i.get('loss') or 0.0)
                if cur_i.get('stale'):
                    lead = f"{s.get('name')}当前{ask_isp}探针数据陈旧"
                elif ms_v is None:
                    lead = f"{s.get('name')}当前{ask_isp}探测超时（丢包 {loss_v:.1f}%）"
                else:
                    loss_note = f'（丢包 {loss_v:.1f}%）' if loss_v >= 1.0 else ''
                    lead = f"{s.get('name')}当前{ask_isp}延迟 {ms_v:.0f} 毫秒{loss_note}"
                other_bits = [
                    f"{k} {srv_isps[k]['ms']:.0f} 毫秒"
                    for k in ('联通', '电信', '移动')
                    if k != ask_isp and k in srv_isps and srv_isps[k].get('ms') is not None and not srv_isps[k].get('stale')
                ]
                peer_txt = ('，同机' + '、'.join(other_bits)) if other_bits else ''
                return old_note + f"{lead}{peer_txt}；CPU {cpu_pct:.1f}%，内存 {mem_pct:.0f}%。"
            all_bits = []
            for k in ('联通', '电信', '移动'):
                if k in srv_isps:
                    ci = srv_isps[k]
                    ms_v = ci.get('ms')
                    loss_v = float(ci.get('loss') or 0.0)
                    ms_txt = '数据陈旧' if ci.get('stale') else (f'{ms_v:.0f} 毫秒' if ms_v is not None else '超时')
                    loss_txt = f'（丢包 {loss_v:.1f}%）' if loss_v >= 1.0 else ''
                    all_bits.append(f'{k} {ms_txt}{loss_txt}')
            if all_bits:
                return old_note + f"{s.get('name')}当前三网延迟：" + '，'.join(all_bits) + f"；CPU {cpu_pct:.1f}%，内存 {mem_pct:.0f}%。"
        swap_u = number(s.get('swap_used'))
        swap_note = f'，Swap 已用 {_fmt_bytes_short(swap_u)}' if swap_u >= 512 * 1048576 else ''
        uni = unicom_map.get(sid_str)
        uni_note = f"，{uni.get('name') or '联通'}延迟 {uni['ms']:.0f} 毫秒" if isinstance(uni, dict) and uni.get('ms') is not None else ''
        tcp = int(number(s.get('tcp_conn_count')))
        tcp_note = f'，TCP 连接 {tcp} 个' if tcp >= 50 else ''
        exp_note = ''
        if s.get('expires'):
            ts = _parse_billing_stamp(s['expires'])
            if ts:
                rem_s = ts - time.time()
                days = math.ceil(rem_s / 86400.0) if rem_s >= 0 else -1
                exp_note = (f'，{_days_left(s, days)}' if s.get('auto_renewal') is True and days <= 45
                            else f'，距离到期还有 {days} 天') if days >= 0 else '，已到期'
        ev_note = ''
        if want_events:
            srv_ev = next((e for e in events if isinstance(e, dict) and e.get('id') == s.get('id') and e.get('type') == 'recovered'), None)
            if srv_ev:
                ev_note = (f"，最近曾于{_fmt_hm_zh(srv_ev.get('at', time.time()))}恢复在线"
                           f"（{'最多' if srv_ev.get('approx') else '曾'}离线 {_fmt_dur_zh(srv_ev.get('duration_s', 60))}）")
            else:
                ev_note = '，近期持续稳定未掉线'
        if traffic and s.get('id') == traffic.get('server_id', main_id):
            extra = ' ' + _traffic_sentence()
        elif sid_str in extra_traffic:
            extra = ' ' + _fmt_rule_sentence(str(s.get('name') or ''), extra_traffic[sid_str])
        else:
            extra = ''
        return old_note + (f"{s.get('name')}当前在线，CPU {cpu_pct:.1f}%，内存 {mem_pct:.0f}%{swap_note}，"
                f"存储 {disk_pct:.0f}%{uni_note}，实时上传 {_fmt_bytes_short(s.get('net_out_speed'), True)}、"
                f"下载 {_fmt_bytes_short(s.get('net_in_speed'), True)}{tcp_note}{exp_note}{ev_note}。{extra}").strip()

    if want_expiry:
        soon = []
        nearest = None
        now_s = time.time()
        for s in servers:
            ts = _parse_billing_stamp(s.get('expires'))
            if ts:
                days = math.ceil((ts - now_s) / 86400.0)
                if nearest is None or days < nearest[0]:
                    nearest = (days, s.get('name', ''), s)
                if days <= 45:
                    soon.append(f"{s.get('name')}（{_days_left(s, days).replace('还剩', '剩')}）")
        if soon:
            return '近期即将到期的服务器有：' + '、'.join(soon) + '。'
        if nearest:
            return f'所有 {len(servers)} 台服务器到期时间都很充裕，最近到期的是{nearest[1]}，{_days_left(nearest[2], nearest[0])}。'

    if not connected and not any(s.get('alive') is not None for s in servers):
        l_bits = [f"{lk.get('name')} {lk.get('detail')}" for lk in local_links if isinstance(lk, dict) and lk.get('name')]
        link_tail = ('；本机链路状态：' + '，'.join(l_bits) + '。') if l_bits else '。'
        if snap.get('nezha_configured') is False:
            cnt_txt = f'（已收录 {len(servers)} 台节点档案）' if servers else ''
            return f'当前尚未配置哪吒监控面板地址{cnt_txt}{link_tail}'
        up_err = str(snap.get('upstream_error') or '').strip()
        if up_err:
            err_zh = (
                'TLS 证书校验不匹配或已过期'
                if ('Certificate' in up_err or 'SSL' in up_err)
                else ('连接超时' if 'Timeout' in up_err else '远端面板暂不可达')
            )
            return f'远端哪吒面板连接受阻（{err_zh}），暂时无法拉取节点实时负载{link_tail}'
        return '哪吒监控正在连接中，暂时还没拿到实时状态，请几秒后再问我。'

    total = len(servers)
    online = [s for s in servers if s.get('alive') is True]
    offline = [s for s in servers if s.get('alive') is False]
    parts = [old_note] if old_note else []
    if gap:
        parts.append(_gap_text() + '。' + (f'另外 {len(online)} 台在线。' if online else ''))
    if offline:
        off_names = '、'.join(str(s.get('name')) for s in offline)
        parts.append(f'注意：共有 {len(offline)} 台服务器离线（{off_names}），其余 {len(online)} 台在线。')
    elif gap:
        pass
    elif len(online) < total:
        parts.append(f'当前已同步 {len(online)}/{total} 台服务器在线，其余节点正在同步中。')
    else:
        parts.append(f'{len(online)}/{total} 台服务器全部在线运行正常。')

    hot = []
    for s in online:
        mem_t = number(s.get('mem_total'))
        mem_pct = (100.0 * number(s.get('mem_used')) / mem_t) if mem_t > 0 else 0.0
        disk_t = number(s.get('disk_total'))
        disk_pct = (100.0 * number(s.get('disk_used')) / disk_t) if disk_t > 0 else 0.0
        cpu_pct = number(s.get('cpu'))
        if cpu_pct >= 85:
            hot.append(f"{s.get('name')} CPU {cpu_pct:.0f}%")
        elif mem_pct >= 85:
            hot.append(f"{s.get('name')}内存 {mem_pct:.0f}%")
        elif disk_pct >= 85:
            hot.append(f"{s.get('name')}存储 {disk_pct:.0f}%")
    if hot:
        parts.append('负载较高：' + '、'.join(hot[:2]) + '。')

    if traffic and traffic.get('available') and traffic.get('remaining_bytes') is not None:
        rem_gb = traffic['remaining_bytes'] / 1e9
        parts.append(f"{'美国优化' if _is_main_line(main_name) else main_name}剩余流量约 {rem_gb:.0f} GB。")
    if carriers:
        ordered = sorted(carriers[:3], key=lambda c: _carrier_order_key(str(c.get('name') or '')))
        c_bits = [f"{c['name']} {c['latest_ms']:.0f}" for c in ordered if c.get('latest_ms') is not None]
        if c_bits:
            parts.append(f'{main_short}延迟 ' + '、'.join(c_bits) + ' 毫秒。')
    return ''.join(parts)


async def _bounded_json(response, limit: int = 1048576):
    content = getattr(response, 'content', None)
    if content is None or not hasattr(content, 'iter_chunked'):
        return await response.json()
    buf = bytearray()
    async for chunk in content.iter_chunked(65536):
        buf.extend(chunk)
        if len(buf) > limit:
            raise ValueError('Upstream JSON payload exceeds limit')
    return json.loads(buf.decode('utf-8'))


def _fleet_event(kind: str, count: int, at: float, off_at: float | None = None) -> dict:
    ev = {'type': kind, 'id': 0, 'name': f'{count} 台服务器', 'at': round(at, 1), 'fleet': count}
    if off_at is not None:
        ev.update(offline_at=round(off_at, 1), duration_s=max(1, round(at - off_at)))
    return ev


def _merge_fleet_events(events: list, total: int) -> list:
    """Older records hold one line per server for each panel incident; fold those into one."""
    need = max(3, math.ceil(total * FLEET_GAP_SHARE))
    since = lambda e: number(e.get('offline_at')) if e['type'] == 'recovered' else number(e.get('at'))
    out = list(events)
    for start in sorted({since(e) for e in events if not e.get('fleet')}):
        burst = [e for e in out if not e.get('fleet') and 0 <= since(e) - start <= FLEET_GAP_SPAN]
        for kind in ('offline', 'recovered'):
            part = [e for e in burst if e['type'] == kind]
            n = len({e.get('id') for e in part})
            if n >= need:
                at = min(map(since, part)) if kind == 'offline' else max(number(e.get('at')) for e in part)
                last = max(i for i, e in enumerate(out) if any(e is x for x in part))
                out[last] = _fleet_event(kind, n, at, None if kind == 'offline' else min(map(since, part)))
                out = [e for e in out if not any(e is x for x in part)]
    return out


def _read_regular_json(path: Path, max_bytes: int = 262144):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            raise OSError('Not a regular bounded JSON file')
        chunks, rem = [], max_bytes + 1
        while rem > 0:
            b = os.read(fd, min(65536, rem))
            if not b:
                break
            chunks.append(b)
            rem -= len(b)
        raw = b''.join(chunks)
        if len(raw) > max_bytes:
            raise OSError('JSON file exceeds max_bytes')
        return (st.st_ino, st.st_mtime_ns, st.st_size), json.loads(raw.decode('utf-8'))
    finally:
        os.close(fd)


class Monitor:
    def __init__(self, assets, state_dir=None, auto_discover: bool | None = None):
        self.assets = Path(assets)
        if auto_discover is None:
            auto_discover = (
                str(self.assets) == '/usr/local/share/thinksmart-monitor'
                or os.environ.get('MONITOR_AUTO_DISCOVER') == '1'
            )
        self.auto_discover = bool(auto_discover)
        self._servers_cfg_path = self.assets / 'servers.json'
        try:
            sig, seed = _read_regular_json(self._servers_cfg_path)
        except (OSError, ValueError):
            sig, seed = None, []
        seed = [s for s in seed if isinstance(s, dict) and type(s.get('id')) is int] if isinstance(seed, list) else []
        self._servers_cache_path = self._resolve_state_file(state_dir, 'servers_cache.json')
        if self.auto_discover and self._servers_cache_path is not None:
            with contextlib.suppress(OSError, ValueError):
                cache_sig, cached_seed = _read_regular_json(self._servers_cache_path)
                if (
                    isinstance(cached_seed, list)
                    and cached_seed
                    and all(isinstance(x, dict) and type(x.get('id')) is int for x in cached_seed)
                    and (not seed or sig is None or cache_sig[1] >= sig[1])
                ):
                    seed = cached_seed
        self._servers_cfg_sig = sig
        self._servers_cfg_checked = time.monotonic()
        self.seed = seed
        self.seed_by_id = {s['id']: s for s in self.seed}
        self._seed_fallback = [dict(s, alive=None) for s in self.seed]
        self.ids = [s['id'] for s in self.seed]
        self.servers = []
        self.received_at = None
        self.received_wall = None
        self.connected = False
        self.display = DisplayControl()
        self.last_view = None
        self.wanted = asyncio.Event()   # set by a page poll; the consumer sleeps on it while idle
        self.fresh = asyncio.Event()    # set by each upstream update, cleared on disconnect
        self.wake_retry = asyncio.Event()
        self._traffic_cfg_path = self.assets / 'traffic.json'
        self._traffic_cfg_sig = None
        self._traffic_cfg_checked = 0.0
        self.traffic_config = {}
        self._reload_traffic_config(force=True)
        self.traffic = None
        self._last_valid_traffic = None
        self._last_valid_traffic_mono = 0.0
        self.extra_traffic = {}
        self._last_valid_extra_traffic = {}
        self._last_valid_extra_mono = 0.0
        self.carriers = []
        self._carriers_updated_mono = 0.0
        self.traffic_checked = None
        self._traffic_failures = 0
        self.traffic_lock = asyncio.Lock()
        self.traffic_session = None
        self._traffic_task = None
        self._traffic_to_str = None
        self._traffic_to_ts = 0.0
        self.speed_hist = {}
        self._last_speed_mono = 0.0
        self._srv_latency_cache = {}
        self._srv_latency_fail_at = {}
        self._srv_latency_locks = {}
        self._warm_task = None
        self._idle_probe_task = None
        self._prefer_direct_until = 0.0
        self._local_links_memo = (0.0, False, [])
        self._pending_catalog_bytes = None
        self._pending_ledger_flush = False
        self._pending_events_flush = False
        self._io_flush_lock = None
        self.open_ui_seq = 0
        self._open_ui_mono = 0.0
        self._open_ui_cmd = ''
        self._alive_state = {}
        self._quiet = {}        # server id -> when it fell silent, on this device's clock
        self._pending_off = set()  # silent, but not long enough to record or alert
        self._zero_since = {}
        self._gap = None        # most of the fleet fell silent together: the panel's problem
        self._gap_grace = {}
        self._hot_alerts = set()
        self._seen_wall = 0.0
        self._started_mono = None
        self._probe_fails = 0
        self._events = []
        self._events_path = self._resolve_state_file(state_dir, 'events.json')
        self._load_events()
        self._traffic_ledger = {}
        self._ledger_dirty = False
        self._ledger_saved_mono = 0.0
        self._ledger_path = self._resolve_state_file(state_dir, 'traffic_ledger.json')
        self._load_traffic_ledger()
        self._override_cfg_path = self._resolve_state_file(state_dir, 'config.json')
        self._kuma = None
        self._kuma_generation = time.monotonic_ns()
        self._in_service = False
        self._override_sig = None
        self._override_checked = 0.0
        self._override_cfg = {}
        self._eff_override_tuple = None
        self._upstream_gen = 0
        self._host_gen = 0
        self._seq = 0
        self._traffic_seq = 0
        self._state_etag_memo = (None, '')
        self._traffic_cfg_dirty = False
        self._last_upstream_err = ''

    def _resolve_state_file(self, state_dir, filename: str) -> Path | None:
        if state_dir is not None:
            return Path(state_dir) / filename
        if str(self.assets) == '/usr/local/share/thinksmart-monitor':
            env_sd = (os.environ.get('STATE_DIRECTORY') or '').split(':')[0].strip()
            base = Path(env_sd) if env_sd else Path('/var/lib/thinksmart-monitor')
            if base.is_dir():
                return base / filename
        return None

    def _load_traffic_ledger(self):
        if self._ledger_path is None:
            return
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            st = self._ledger_path.lstat()
            self._ledger_stat = (st.st_ino, st.st_mtime_ns)
            _, raw = _read_regular_json(self._ledger_path, max_bytes=65536)
            if isinstance(raw, dict):
                entries = raw.get('servers') if isinstance(raw.get('servers'), dict) else raw
                for k, v in entries.items():
                    if not isinstance(v, dict) or not isinstance(v.get('from'), str) or not isinstance(v.get('to'), str):
                        continue
                    try:
                        sid = int(k)
                        self._traffic_ledger[str(sid)] = {
                            'from': v['from'][:40],
                            'to': v['to'][:40],
                            'acc_in': max(0, int(v.get('acc_in') or 0)),
                            'acc_out': max(0, int(v.get('acc_out') or 0)),
                            'last_in': max(0, int(v.get('last_in') or 0)),
                            'last_out': max(0, int(v.get('last_out') or 0)),
                            'complete': bool(v.get('complete')),
                            'updated_at': number(v.get('updated_at')),
                            'last_active': number(v.get('last_active')),
                            'last_uptime': number(v.get('last_uptime')),
                        }
                    except (TypeError, ValueError, OverflowError):
                        # One damaged entry must not reset other servers' usage.
                        continue

    def _reload_traffic_ledger_if_changed(self):
        ledger_path = getattr(self, '_ledger_path', None)
        if ledger_path is None:
            return
        try:
            cur_st = ledger_path.lstat()
            cur_sig = (cur_st.st_ino, cur_st.st_mtime_ns)
        except OSError:
            cur_sig = None
        if cur_sig != getattr(self, '_ledger_stat', None):
            self._ledger_dirty = False
            self._traffic_ledger.clear()
            self._ledger_stat = None
            if cur_sig is not None:
                self._load_traffic_ledger()

    def _save_traffic_ledger_snapshot(self, ledger_data: dict, expected_stat=None) -> tuple[bool, object]:
        if self._ledger_path is None:
            return (False, None)
        with contextlib.suppress(OSError, ValueError, TypeError):
            parent = self._ledger_path.parent
            if not parent.is_dir() or parent.is_symlink() or self._ledger_path.is_symlink():
                return (False, None)
            try:
                cur_st = self._ledger_path.lstat()
                cur_sig = (cur_st.st_ino, cur_st.st_mtime_ns)
            except FileNotFoundError:
                cur_sig = None
            if cur_sig != expected_stat:
                return (False, ('stale', cur_sig))
            tmp = self._ledger_path.with_name(f'.traffic_ledger.{os.getpid()}.{threading.get_ident()}.json.tmp')
            payload = json.dumps(
                {'servers': ledger_data},
                ensure_ascii=False,
                separators=(',', ':'),
            ).encode('utf-8')
            created = False
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                created = True
                try:
                    if hasattr(os, 'fchmod'):
                        os.fchmod(fd, 0o600)
                    _write_all(fd, payload)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                if self._ledger_path.is_symlink():
                    raise OSError('Refusing symlink ledger path')
                os.replace(tmp, self._ledger_path)
                created = False
                st_new = self._ledger_path.lstat()
                return (True, (st_new.st_ino, st_new.st_mtime_ns))
            finally:
                if created:
                    with contextlib.suppress(OSError):
                        tmp.unlink(missing_ok=True)
        return (False, None)

    def _save_traffic_ledger(self):
        if self._ledger_path is None:
            self._ledger_dirty = False
            return
        exp_stat = getattr(self, '_ledger_stat', None)
        ok, info = self._save_traffic_ledger_snapshot(self._traffic_ledger, expected_stat=exp_stat)
        if ok:
            self._ledger_stat = info
            self._ledger_dirty = False
            self._ledger_saved_mono = time.monotonic()
        elif isinstance(info, tuple) and len(info) == 2 and info[0] == 'stale':
            cur_sig = info[1]
            self._traffic_ledger.clear()
            self._ledger_stat = None
            if cur_sig is not None:
                self._load_traffic_ledger()
            self._ledger_dirty = False

    def _load_events(self):
        if self._events_path is None:
            return
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            _, raw = _read_regular_json(self._events_path, max_bytes=65536)
            if isinstance(raw, dict):
                st_map = raw.get('alive_state')
                for k, v in (st_map.items() if isinstance(st_map, dict) else ()):
                    # One damaged entry must not cost the other servers their record.
                    with contextlib.suppress(ValueError, TypeError, OverflowError):
                        if isinstance(v, dict) and isinstance(v.get('alive'), bool):
                            self._alive_state[int(k)] = {'alive': v['alive'], 'since': number(v.get('since'))}
                evs = raw.get('events')
                if isinstance(evs, list):
                    evs = [e for e in evs if isinstance(e, dict) and e.get('type') in ('offline', 'recovered') and number(e.get('at')) > 0]
                    self._events = _merge_fleet_events(evs, len(self.seed))[-MAX_EVENTS_HISTORY:]
                self._seen_wall = number(raw.get('seen'))
                gap = raw.get('gap')
                if isinstance(gap, dict) and number(gap.get('since')) > 0 and isinstance(gap.get('ids'), list):
                    self._gap = {'since': number(gap['since']), 'ids': [i for i in gap['ids'] if type(i) is int],
                                 'count': max(1, int(number(gap.get('count')))), 'logged': True}

    def _save_events(self):
        if self._events_path is None:
            return
        with contextlib.suppress(OSError, ValueError, TypeError):
            parent = self._events_path.parent
            if not parent.is_dir() or parent.is_symlink() or self._events_path.is_symlink():
                return
            tmp = self._events_path.with_name(f'.events.{os.getpid()}.{threading.get_ident()}.json.tmp')
            payload = json.dumps(
                {
                    'alive_state': {str(k): v for k, v in self._alive_state.items()},
                    'events': self._events[-MAX_EVENTS_HISTORY:],
                    'seen': round(self._seen_wall, 1),
                    'gap': self._gap if self._gap and self._gap['logged'] else None,
                },
                ensure_ascii=False,
                separators=(',', ':'),
            ).encode('utf-8')
            created = False
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                created = True
                try:
                    if hasattr(os, 'fchmod'):
                        os.fchmod(fd, 0o600)
                    _write_all(fd, payload)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                if self._events_path.is_symlink():
                    raise OSError('Refusing symlink events path')
                os.replace(tmp, self._events_path)
                created = False
            finally:
                if created:
                    with contextlib.suppress(OSError):
                        tmp.unlink(missing_ok=True)

    def _settle_alive(self, panel_now: float, now_wall: float, in_frame: set, *, _defer_io: bool = False) -> None:
        """Tell dead servers from a panel that stopped hearing from everyone.

        `last_active` is on the panel's clock; `_quiet` keeps the same moment on ours. When most of
        the fleet falls silent together those servers become unknown and `_gap` holds one incident.
        """
        servers = self.servers
        recorded = {sid for sid, v in self._alive_state.items() if isinstance(v, dict) and v.get('alive') is False}
        anyone = any(s.get('alive') is True for s in servers)
        quiet = {}
        for s in servers:
            sid, last = s['id'], number(s.get('last_active'))
            if last:
                self._zero_since.pop(sid, None)
                if s.get('alive') is not None and panel_now - last > 10:   # a healthy lag is 1-3 s
                    quiet[sid] = now_wall - (panel_now - last)
            elif s.get('alive') is None and anyone and sid in in_frame:
                first = self._zero_since.setdefault(sid, now_wall)
                if sid in recorded or now_wall - first >= ZERO_STAMP_GRACE:
                    s['alive'], quiet[sid] = False, first
        known = [s for s in servers if s.get('alive') is not None and s['id'] not in recorded]
        stamps = sorted((quiet[s['id']], s['id']) for s in known if s['id'] in quiet)
        group = max(([x for x in stamps[i:] if x[0] - stamps[i][0] <= FLEET_GAP_SPAN] for i in range(len(stamps))), key=len, default=[])
        ids = {sid for _, sid in group}
        gap = self._gap
        if len(ids) >= max(3, math.ceil(len(known) * FLEET_GAP_SHARE)) and (gap or any(s['id'] in ids and s['alive'] is False for s in known)):
            if gap is None:
                gap = self._gap = {'since': round(group[0][0], 1), 'ids': [], 'count': 0, 'logged': False}
            gap['ids'], gap['count'] = sorted(ids), max(gap['count'], len(ids))
            if not gap['logged'] and now_wall - gap['since'] >= OUTAGE_CONFIRM:
                gap['logged'] = True
                self._events.append(_fleet_event('offline', gap['count'], gap['since']))
                if _defer_io and getattr(self._save_events, '__func__', None) is Monitor._save_events:
                    self._pending_events_flush = True
                else:
                    self._save_events()
        elif gap is not None and known:
            self._gap = None
            self._gap_grace = {sid: now_wall + FLEET_GAP_SETTLE for sid in gap['ids'] if sid in quiet}
            if gap['logged']:
                self._events.append(_fleet_event('recovered', gap['count'], now_wall, gap['since']))
                if _defer_io and getattr(self._save_events, '__func__', None) is Monitor._save_events:
                    self._pending_events_flush = True
                else:
                    self._save_events()
        for sid in [k for k, until in self._gap_grace.items() if k not in quiet or now_wall >= until]:
            self._gap_grace.pop(sid)
        unsure = (set(self._gap['ids']) if self._gap else set()) | set(self._gap_grace)
        self._pending_off = set()
        for s in servers:
            sid = s['id']
            if sid in unsure:
                s['alive'] = None
            elif s.get('alive') is False and sid not in recorded and now_wall - quiet.get(sid, 0) < OUTAGE_CONFIRM:
                self._pending_off.add(sid)
        self._quiet = quiet

    def _record_alive_transitions(self, now_wall: float, *, _defer_io: bool = False):
        dirty = False
        # After a restart the ledger knows better: the events file is only written when something happens.
        seen = max(self._seen_wall, *(number(v.get('updated_at')) for v in self._traffic_ledger.values()), 0.0)
        self._seen_wall = now_wall
        for s in self.servers:
            sid = s['id']
            alive = s.get('alive')
            if alive not in (True, False) or sid in self._pending_off:
                continue
            sname = str(s.get('name') or f'#{sid}')[:32]
            eff_off_at = round(self._quiet.get(sid, now_wall), 1)
            prev = self._alive_state.get(sid)
            if prev is None:
                since_val = round(now_wall, 1) if alive else eff_off_at
                self._alive_state[sid] = {'alive': alive, 'since': since_val}
                dirty = True
                if alive is False:
                    self._events.append({'type': 'offline', 'id': sid, 'name': sname, 'at': since_val})
            elif prev.get('alive') is True and alive is False:
                self._alive_state[sid] = {'alive': False, 'since': eff_off_at}
                self._events.append({'type': 'offline', 'id': sid, 'name': sname, 'at': eff_off_at})
                dirty = True
            elif prev.get('alive') is False and alive is True:
                off_at = float(prev.get('since') or now_wall)
                dur_s = max(1, int(round(max(0.0, now_wall - off_at))))
                self._alive_state[sid] = {'alive': True, 'since': round(now_wall, 1)}
                self._events.append({
                    'type': 'recovered',
                    'id': sid,
                    'name': sname,
                    'at': round(now_wall, 1),
                    'offline_at': round(off_at, 1),
                    'duration_s': dur_s,
                    # Nobody was looking for a while: it may have come back any time in between.
                    **({'approx': True} if now_wall - max(seen, off_at) > 300 else {}),
                })
                dirty = True
        if len(self._events) > MAX_EVENTS_HISTORY:
            self._events = self._events[-MAX_EVENTS_HISTORY:]
            dirty = True
        if dirty:
            if _defer_io and getattr(self._save_events, '__func__', None) is Monitor._save_events:
                self._pending_events_flush = True
            else:
                self._save_events()

    def _source(self):
        source = getattr(self, '_override_cfg', {}).get('monitor_source')
        return source if source in ('kuma', 'both') else 'nezha'

    def _sync_kuma(self):
        if not getattr(self, '_in_service', False):
            return
        cfg = self._override_cfg.get('kuma') if self._source() != 'nezha' else None
        if self._kuma:
            if self._kuma.cfg == cfg and not self._kuma.task.done():
                return
            self._kuma.task.cancel()
            self._kuma = None
        if isinstance(cfg, dict):
            try:
                from thinksmart_kuma import Feed
                feed = Feed(cfg, self._override_cfg_path.with_name('kuma-history.gz'))
            except (ImportError, TypeError, ValueError, RecursionError):
                # A partial update or unreadable Kuma config must not block Nezha.
                return
            self._kuma_generation += 1
            self._kuma = feed
            self._kuma.task = asyncio.create_task(self._kuma.run(self._runtime_override))

    def _kuma_revision(self):
        feed = self._kuma
        if not feed:
            return ''
        view = feed.view()
        return f"{self._kuma_generation}.{feed.rev}.{int(view['stale'])}.{int(bool(view['notice']))}"

    def _runtime_override(self) -> dict:
        p = getattr(self, '_override_cfg_path', None)
        if p is None:
            return {}
        now = time.monotonic()
        if now - self._override_checked < 2.0:
            return self._override_cfg
        self._override_checked = now
        try:
            st = p.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise OSError()
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
            if sig != self._override_sig:
                sig, loaded = _read_regular_json(p, max_bytes=16384)
                if not isinstance(loaded, dict):
                    raise ValueError()
                self._override_sig = sig
                self._override_cfg = loaded
        except FileNotFoundError:
            self._override_sig = None
            self._override_cfg = {}
        except (OSError, ValueError, RecursionError):
            # A damaged file must not implicitly switch a running monitor to another source.
            pass
        self._sync_kuma()
        raw_prx = self._override_cfg.get('nezha_proxy')
        eff = (
            self._clean_nezha_origin(self._override_cfg.get('nezha_host', '')),
            raw_prx.strip() if isinstance(raw_prx, str) else None,
            self._source() == 'kuma',
        )
        prev_eff = getattr(self, '_eff_override_tuple', None)
        if prev_eff is not None and eff != prev_eff:
            self._prefer_direct_until = 0.0
            self._upstream_gen = getattr(self, '_upstream_gen', 0) + 1
            if hasattr(self, 'wake_retry'):
                self.wake_retry.set()
            if eff[0] != prev_eff[0] or eff[2:] != prev_eff[2:]:
                self._host_gen = getattr(self, '_host_gen', 0) + 1
                self._last_upstream_err = ''
                self._traffic_failures = 0
                self._carriers_updated_mono = 0.0
                self.servers = []
                self.carriers = []
                self._alive_state.clear()
                self._forget_outages(new_panel=(eff[0] or f'https://{NEZHA_HOST}') != (prev_eff[0] or f'https://{NEZHA_HOST}'))
                self._srv_latency_cache.clear()
                if hasattr(self, '_srv_latency_fail_at'):
                    self._srv_latency_fail_at.clear()
                if hasattr(self, '_srv_latency_locks'):
                    for lk_k, lk_v in list(self._srv_latency_locks.items()):
                        if not lk_v.locked():
                            self._srv_latency_locks.pop(lk_k, None)
                self.speed_hist.clear()
                self.traffic = None
                self._last_valid_traffic = None
                self.extra_traffic = {}
                self._last_valid_extra_traffic = {}
                self.traffic_checked = 0.0
                self.received_at = None
                self.received_wall = None
                self._seq += 1
        self._eff_override_tuple = eff
        return self._override_cfg

    def _forget_outages(self, new_panel: bool) -> None:
        self._quiet, self._pending_off, self._zero_since = {}, set(), {}
        self._gap, self._gap_grace, self._hot_alerts, self._seen_wall = None, {}, set(), 0.0
        self._probe_fails = 0
        if getattr(self, '_started_mono', None) is not None:
            self._started_mono = time.monotonic()
        if new_panel:   # another panel reuses the same server ids
            self._events = []
            self._save_events()

    @staticmethod
    def _clean_nezha_origin(raw: str) -> str:
        s = str(raw or '').strip().rstrip('/')
        if not s or any(c in s for c in (' ', '\t', '\r', '\n', '\x00')):
            return ''
        if '://' in s:
            if not s.lower().startswith(('https://', 'http://')):
                return ''
        else:
            s = 'https://' + s
        try:
            sp = urlsplit(s)
            _ = sp.port
        except ValueError:
            return ''
        if sp.scheme not in ('https', 'http') or not sp.netloc or sp.username or sp.password:
            return ''
        host = (sp.hostname or '').lower().rstrip('.')
        if not host or host == 'localhost' or host.endswith('.localhost'):
            return ''
        try:
            ip = ipaddress.ip_address(host.split('%', 1)[0])
        except ValueError:
            ip = None
        if ip is not None:
            ip = getattr(ip, 'ipv4_mapped', None) or ip
            if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
                return ''
        return f'{sp.scheme}://{sp.netloc}'

    _PROTECTED_LOCAL_PORTS = frozenset({22, 8090, 8091, 8092, 8095, 8096, 8097, 8098, 8099, 8100, 16688, 18091})

    @classmethod
    def _clean_proxy_url(cls, raw) -> str | None:
        if not isinstance(raw, str):
            return None
        s = raw.strip()
        if not s or len(s) > 256 or any(c in s for c in (' ', '\t', '\r', '\n', '\x00')):
            return None
        try:
            sp = urlsplit(s)
            port = sp.port
        except ValueError:
            return None
        if sp.scheme not in ('http', 'https') or not sp.hostname or not port or sp.path not in ('', '/') or sp.query or sp.fragment:
            return None
        host = sp.hostname.lower().rstrip('.')
        if host == 'localhost' or host.endswith('.localhost'):
            if port in cls._PROTECTED_LOCAL_PORTS:
                return None
        else:
            try:
                ip = ipaddress.ip_address(host.split('%', 1)[0])
            except ValueError:
                ip = None
            if ip is not None:
                ip = getattr(ip, 'ipv4_mapped', None) or ip
                if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
                    return None
                if ip.is_loopback and port in cls._PROTECTED_LOCAL_PORTS:
                    return None
        return s

    def _ws_upstream_and_origin(self) -> tuple[str, str]:
        if UPSTREAM == _DEFAULT_UPSTREAM:
            orig = self._clean_nezha_origin(self._runtime_override().get('nezha_host', ''))
            if orig:
                ws_scheme = 'wss' if orig.startswith('https://') else 'ws'
                return f"{ws_scheme}://{orig.split('://', 1)[1]}/api/v1/ws/server", orig
        return UPSTREAM, f'https://{NEZHA_HOST}'

    def _traffic_upstream_url(self) -> str:
        if TRAFFIC_UPSTREAM == _DEFAULT_TRAFFIC_UPSTREAM:
            orig = self._clean_nezha_origin(self._runtime_override().get('nezha_host', ''))
            if orig:
                return f'{orig}/api/v1/service'
        return TRAFFIC_UPSTREAM

    def _server_service_upstream_tpl(self) -> str:
        if SERVER_SERVICE_UPSTREAM == _DEFAULT_SERVER_SERVICE_UPSTREAM:
            orig = self._clean_nezha_origin(self._runtime_override().get('nezha_host', ''))
            if orig:
                return orig + '/api/v1/server/{sid}/service'
        return SERVER_SERVICE_UPSTREAM

    def _proxy_order(self):
        ov = self._runtime_override()
        if 'nezha_proxy' in ov and isinstance(ov.get('nezha_proxy'), str):
            prx = self._clean_proxy_url(ov['nezha_proxy'])
        else:
            prx = self._clean_proxy_url(os.environ.get('NEZHA_PROXY', 'http://127.0.0.1:7890'))
        if not prx:
            return (None,)
        if time.monotonic() < self._prefer_direct_until:
            return (None, prx)
        return (prx, None)

    async def _http_get_json(self, url: str, limit: int = 1048576):
        sess = self.traffic_session if self.traffic_session and not self.traffic_session.closed else None
        cm = contextlib.nullcontext(sess) if sess else aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=6.5, sock_connect=3.5), trust_env=False, **_conn_kw(4))
        order = self._proxy_order()
        last_exc = None
        async with cm as session:
            if self._source() == 'kuma':
                raise OSError('Nezha disabled')
            for idx, cand in enumerate(order):
                try:
                    async with session.get(url, proxy=cand, allow_redirects=False) as response:
                        response.raise_for_status()
                        data = await _bounded_json(response, limit)
                    if cand is None and len(order) > 1 and order[0] is not None:
                        self._prefer_direct_until = time.monotonic() + 180.0
                        LOG.info('Proxy unreachable; switched upstream HTTP to direct fallback for 180s')
                    elif cand is not None:
                        self._prefer_direct_until = 0.0
                    return data
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
                    if isinstance(exc, ValueError) and cand is None:
                        raise
                    last_exc = exc
                    if idx + 1 < len(order):
                        continue
                    raise
        raise last_exc  # pragma: no cover

    async def _ws_connect_with_fallback(self, session, receive_timeout: float):
        order = self._proxy_order()
        ws_url, ws_origin = self._ws_upstream_and_origin()
        if self._source() == 'kuma':
            raise OSError('Nezha disabled')
        last_exc = None
        for idx, cand in enumerate(order):
            try:
                ws = await session.ws_connect(
                    ws_url,
                    origin=ws_origin,
                    proxy=cand,
                    timeout=aiohttp.ClientWSTimeout(ws_receive=receive_timeout, ws_close=1),
                    max_msg_size=1024 * 1024,
                )
                if cand is None and len(order) > 1 and order[0] is not None:
                    self._prefer_direct_until = time.monotonic() + 180.0
                    LOG.info('Proxy unreachable; switched upstream WS to direct fallback for 180s')
                elif cand is not None:
                    self._prefer_direct_until = 0.0
                return ws
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
                if isinstance(exc, ValueError) and cand is None:
                    raise
                last_exc = exc
                if idx + 1 < len(order):
                    continue
                raise
        raise last_exc  # pragma: no cover

    def _can_fetch_server_service(self) -> bool:
        if (
            not self._has_configured_nezha()
            and getattr(getattr(self, '_http_get_json', None), '__func__', None) is Monitor._http_get_json
        ):
            return False
        if SERVER_SERVICE_UPSTREAM == _DEFAULT_SERVER_SERVICE_UPSTREAM and (
            TRAFFIC_UPSTREAM != _DEFAULT_TRAFFIC_UPSTREAM or UPSTREAM != _DEFAULT_UPSTREAM
        ):
            return False
        return True

    @staticmethod
    def _merge_server_entry(seed_entry: dict, prev_entry: dict | None, live_entry: dict | None) -> dict:
        if live_entry is not None:
            merged = {**seed_entry, **(prev_entry or {}), **live_entry}
        else:
            merged = {**seed_entry, **(prev_entry or {}), 'alive': None}
        if live_entry is not None and 'note_keys' in live_entry:
            # Only fields that came from the panel's note vanish with it; hand-written ones stay.
            for k in (prev_entry or seed_entry).get('note_keys') or ():
                if k not in live_entry:
                    merged[k] = None
        if seed_entry.get('traffic_limit_override') and seed_entry.get('traffic_limit'):
            merged['traffic_limit'] = seed_entry['traffic_limit']
        seed_day = seed_entry.get('traffic_reset_day')
        if seed_day is not None and seed_day != _derive_reset_day(seed_entry.get('start_date')):
            merged['traffic_reset_day'] = seed_day  # set by hand; a derived day follows the panel's start date
        return merged

    def _reload_servers_config(self, force: bool = False) -> bool:
        now = time.monotonic()
        if not force and now - self._servers_cfg_checked < 2.0:
            return False
        self._servers_cfg_checked = now
        try:
            st = self._servers_cfg_path.lstat()
            if not stat.S_ISREG(st.st_mode):
                return False
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
            if sig == self._servers_cfg_sig:
                return False
            sig, loaded = _read_regular_json(self._servers_cfg_path)
            if not isinstance(loaded, list) or not all(
                isinstance(x, dict) and type(x.get('id')) is int for x in loaded
            ):
                return False
            old_seed_by_id = dict(getattr(self, 'seed_by_id', None) or {})
            self._servers_cfg_sig = sig
            self.seed = loaded
            self.seed_by_id = {s['id']: s for s in loaded}
            self._seed_fallback = [dict(s, alive=None) for s in loaded]
            self.ids = [s['id'] for s in loaded]
            if self.servers:
                prev_by_id = {s['id']: s for s in self.servers}
                new_servers = []
                for ident in self.ids:
                    new_s = self.seed_by_id[ident]
                    if ident in prev_by_id:
                        old_s = old_seed_by_id.get(ident)
                        changed = {k: v for k, v in new_s.items() if isinstance(old_s, dict) and old_s and old_s.get(k) != v}
                        new_servers.append(self._merge_server_entry(new_s, None, {**prev_by_id[ident], **changed}))
                    else:
                        new_servers.append(dict(new_s, alive=None))
                self.servers = new_servers
            valid_ids = set(self.ids)
            for attr in ('_srv_latency_cache', '_srv_latency_fail_at', 'speed_hist', '_alive_state', '_quiet', '_zero_since', '_gap_grace'):
                dmap = getattr(self, attr, None)
                if isinstance(dmap, dict):
                    for k in [k for k in dmap if k not in valid_ids]:
                        dmap.pop(k, None)
            locks = getattr(self, '_srv_latency_locks', None)
            if isinstance(locks, dict):
                for k, lk in list(locks.items()):
                    if k not in valid_ids and not lk.locked():
                        locks.pop(k, None)
            ext_tr = getattr(self, 'extra_traffic', None)
            if isinstance(ext_tr, dict):
                valid_id_strs = {str(i) for i in valid_ids}
                for k in [k for k in ext_tr if str(k) not in valid_id_strs]:
                    ext_tr.pop(k, None)
            self._seq += 1
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _reload_traffic_config(self, force: bool = False) -> bool:
        now = time.monotonic()
        if not force and now - self._traffic_cfg_checked < 2.0:
            return False
        self._traffic_cfg_checked = now
        try:
            st = self._traffic_cfg_path.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise OSError()
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
            if sig == self._traffic_cfg_sig:
                return False
            sig, loaded = _read_regular_json(self._traffic_cfg_path)
            if isinstance(loaded, dict):
                self._traffic_cfg_sig = sig
                self.traffic_config = loaded
                self._traffic_cfg_dirty = True
                return True
        except (OSError, ValueError):
            if self._traffic_cfg_sig is not None:
                self._traffic_cfg_sig = None
                self.traffic_config = {}
                self._traffic_cfg_dirty = True
                return True
        return False

    def _known_id_set(self) -> set[int]:
        if getattr(self, 'auto_discover', False):
            return set(self.ids) | {s['id'] for s in self.servers if isinstance(s.get('id'), int)}
        return set(self.ids)

    def _active_id_list(self) -> list[int]:
        if getattr(self, 'auto_discover', False) and self.servers:
            return [s['id'] for s in self.servers if isinstance(s.get('id'), int)]
        return list(self.ids)

    def _main_sid(self) -> int:
        """The server whose lines and quota get the spotlight: the configured one, else the first on the panel."""
        sid = self.traffic_config.get('server_id') if isinstance(self.traffic_config, dict) else None
        if type(sid) is int:
            return sid
        if getattr(self, 'auto_discover', False) and self.servers:
            return self.servers[0]['id']
        return 3

    def _quota_sid(self) -> int | None:
        """The server counted by the panel's own billing rule; every other one is counted here."""
        cfg = self.traffic_config if isinstance(self.traffic_config, dict) else {}
        return cfg.get('server_id', 3) if cfg or not getattr(self, 'auto_discover', False) else None

    def _effective_local_rules(self) -> dict[str, dict]:
        raw = self.traffic_config.get('local_rules') if isinstance(self.traffic_config, dict) else None
        out = dict(raw) if isinstance(raw, dict) else {}
        if not getattr(self, 'auto_discover', False):
            return out
        quota_sid = self._quota_sid()
        ledger = getattr(self, '_traffic_ledger', None)
        for s in (self.servers or self.seed):
            sid = s.get('id')
            if type(sid) is not int or sid == quota_sid or str(sid) in out:
                continue
            lim_b = _parse_traffic_vol_bytes(s.get('traffic_limit'))
            rday = s.get('traffic_reset_day') or _derive_reset_day(s.get('start_date')) or 1
            if lim_b <= 0 or type(rday) is not int or not (1 <= rday <= 31):
                continue
            mode = 'max' if s.get('traffic_type') == '单向' else 'both'
            rule = {
                'server_id': sid,
                'name': f"{str(s.get('name') or sid)[:24]}月流量",
                'reset_day': rday,
                'limit_bytes': lim_b,
                'mode': mode,
            }
            sd_ts = _parse_billing_stamp(s.get('start_date'))
            if sd_ts:
                s_dt, _ = compute_billing_cycle(rday, dt.datetime.fromtimestamp(sd_ts, tz=_local_tz()))
                rule['complete_from'] = s_dt.isoformat()
            elif isinstance(ledger, dict):
                rec = ledger.get(str(sid))
                if isinstance(rec, dict):
                    cf_s = rec.get('from') if rec.get('complete') is True else rec.get('to')
                    if isinstance(cf_s, str) and cf_s:
                        rule['complete_from'] = cf_s
            out[str(sid)] = rule
        return out

    def _write_catalog_bytes(self, raw_b: bytes) -> None:
        for idx_p, p in enumerate((getattr(self, '_servers_cache_path', None), self._servers_cfg_path)):
            if p is None:
                continue
            with contextlib.suppress(OSError, ValueError, TypeError):
                if p.parent.is_dir() and not p.parent.is_symlink() and not p.is_symlink() and os.access(p.parent, os.W_OK):
                    tmp = p.with_name(f'.servers.{os.getpid()}.{threading.get_ident()}.json.tmp')
                    replaced = False
                    try:
                        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o644)
                        try:
                            os.fchmod(fd, 0o644)
                            _write_all(fd, raw_b)
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                        os.replace(tmp, p)
                        replaced = True
                    finally:
                        if not replaced:
                            with contextlib.suppress(OSError):
                                tmp.unlink(missing_ok=True)
                    if idx_p == 1:
                        st = p.lstat()
                        self._servers_cfg_sig = (st.st_ino, st.st_mtime_ns, st.st_size)

    def _sync_servers_catalog_if_changed(self, *, _defer_io: bool = False):
        if not getattr(self, 'auto_discover', False) or not self.servers:
            return
        cat = []
        for s in self.servers:
            sid = s.get('id')
            if type(sid) is not int:
                continue
            old = self.seed_by_id.get(sid) or {}
            item = {'id': sid, 'name': str(s.get('name') or old.get('name') or f'#{sid}')}
            for k in (
                'country', 'bandwidth', 'traffic_limit', 'traffic_reset_day',
                'traffic_limit_override', 'traffic_type', 'route', 'start_date',
                'price', 'cycle', 'expires', 'ipv6', 'auto_renewal', 'note_keys',
            ):
                val = s.get(k) if k in s else old.get(k)
                if val is not None and val != '':
                    item[k] = val
            cat.append(item)
        if cat == self.seed:
            return
        self.seed = cat
        self.seed_by_id = {x['id']: x for x in cat}
        self._seed_fallback = [dict(x, alive=None) for x in cat]
        self.ids = [x['id'] for x in cat]
        raw_b = (json.dumps(cat, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        if _defer_io:
            self._pending_catalog_bytes = raw_b
            return
        self._write_catalog_bytes(raw_b)

    def _update_traffic_ledger(self, now_wall: float, *, _defer_io: bool = False):
        self._reload_traffic_ledger_if_changed()
        local_rules = self._effective_local_rules()
        if not isinstance(local_rules, dict) or not local_rules:
            return
        now_dt = dt.datetime.fromtimestamp(now_wall, tz=_local_tz())
        srv_by_id = {s['id']: s for s in self.servers}
        save_now = False
        for raw_sid, rule in local_rules.items():
            if not isinstance(rule, dict):
                continue
            sid = rule.get('server_id')
            if type(sid) is not int:
                try:
                    sid = int(raw_sid)
                except (TypeError, ValueError):
                    continue
            srv = srv_by_id.get(sid)
            if srv is None or srv.get('alive') is not True:
                continue
            rday = rule.get('reset_day')
            if type(rday) is not int or not (1 <= rday <= 31):
                continue
            cur_in = int(round(max(0.0, number(srv.get('net_in_transfer')))))
            cur_out = int(round(max(0.0, number(srv.get('net_out_transfer')))))
            uptime_s = max(0.0, number(srv.get('uptime')))
            if cur_in == 0 and cur_out == 0 and uptime_s == 0:
                continue
            start_dt, end_dt = compute_billing_cycle(rday, now_dt)
            start_iso, end_iso = start_dt.isoformat(), end_dt.isoformat()
            start_ts = start_dt.timestamp()
            cf_raw = rule.get('complete_from')
            try:
                cf_dt = dt.datetime.fromisoformat(str(cf_raw).replace('Z', '+00:00')) if cf_raw else end_dt
                if cf_dt.tzinfo is None:
                    cf_dt = end_dt
            except ValueError:
                cf_dt = end_dt

            sid_key = str(sid)
            rec = self._traffic_ledger.get(sid_key)
            reported = number(srv.get('last_active'))
            if rec is not None:
                last_report = number(rec.get('last_active'))
                if reported and reported < last_report:
                    continue
                prev_in = int(rec.get('last_in') or 0)
                prev_out = int(rec.get('last_out') or 0)
                prev_at = number(rec.get('updated_at'))
                prev_uptime = number(rec.get('last_uptime'))
                gap = reported - last_report if reported and last_report else (now_wall - prev_at if prev_at else 0)
                # A new boot resets both counters. One direction may already
                # exceed its old reading by the time the next sample arrives.
                rebooted = 0 < uptime_s <= gap + 180 and (
                    uptime_s + 2 < gap or uptime_s + 2 < prev_uptime
                    or (not prev_uptime and cur_in < prev_in and cur_out < prev_out)
                )
                # A partial state is normalized to zero. Keep the last good
                # pair for the next delta, including across a billing boundary.
                if not rebooted and ((not cur_in and prev_in) or (not cur_out and prev_out)):
                    continue
            booted_in_cycle = uptime_s > 0 and (now_wall - uptime_s) >= start_ts
            if rec is None:
                acc_in = cur_in if booted_in_cycle else 0
                acc_out = cur_out if booted_in_cycle else 0
                sd_ts = _parse_billing_stamp(srv.get('start_date'))
                provisioned_in_cycle = bool(sd_ts and sd_ts >= start_ts - 86400)
                is_comp = bool(start_dt >= cf_dt and booted_in_cycle and ((now_wall - start_ts) < 1800 or provisioned_in_cycle))
                self._traffic_ledger[sid_key] = {
                    'from': start_iso, 'to': end_iso,
                    'acc_in': acc_in, 'acc_out': acc_out,
                    'last_in': cur_in, 'last_out': cur_out,
                    'complete': is_comp, 'updated_at': round(now_wall, 1),
                }
                self._ledger_dirty = True
                save_now = True
            elif not _same_iso_instant(rec.get('from'), start_iso):
                near_boundary = prev_at > 0 and 0 <= (start_ts - prev_at) <= 7200 and 0 <= (now_wall - start_ts) <= 7200
                if booted_in_cycle:
                    acc_in, acc_out = cur_in, cur_out
                    is_comp = bool(start_dt >= cf_dt and (near_boundary or (now_wall - start_ts) <= 1800))
                elif cur_in >= prev_in and cur_out >= prev_out and prev_at > 0 and now_wall > prev_at:
                    ratio = 1.0 if prev_at >= start_ts else max(0.0, min(1.0, (now_wall - start_ts) / (now_wall - prev_at)))
                    acc_in = int(round((cur_in - prev_in) * ratio))
                    acc_out = int(round((cur_out - prev_out) * ratio))
                    is_comp = bool(start_dt >= cf_dt and near_boundary)
                elif uptime_s > 0 and prev_at > 0 and (now_wall - uptime_s) >= prev_at - 180 and now_wall > start_ts:
                    ratio = max(0.0, min(1.0, (now_wall - start_ts) / uptime_s))
                    acc_in = int(round(cur_in * ratio))
                    acc_out = int(round(cur_out * ratio))
                    is_comp = bool(start_dt >= cf_dt and near_boundary)
                else:
                    acc_in, acc_out = 0, 0
                    is_comp = False
                self._traffic_ledger[sid_key] = {
                    'from': start_iso, 'to': end_iso,
                    'acc_in': acc_in, 'acc_out': acc_out,
                    'last_in': cur_in, 'last_out': cur_out,
                    'complete': is_comp, 'updated_at': round(now_wall, 1),
                }
                self._ledger_dirty = True
                save_now = True
            else:
                if rebooted:
                    d_in, d_out = cur_in, cur_out
                else:
                    # Ignore small counter jitter, but rebase after interface changes.
                    if 0 < prev_in - cur_in < 65536:
                        cur_in = prev_in
                    if 0 < prev_out - cur_out < 65536:
                        cur_out = prev_out
                    d_in, d_out = max(0, cur_in - prev_in), max(0, cur_out - prev_out)
                rec['acc_in'] = int(rec.get('acc_in') or 0) + d_in
                rec['acc_out'] = int(rec.get('acc_out') or 0) + d_out
                rec['last_in'] = cur_in
                rec['last_out'] = cur_out
                rec['updated_at'] = round(now_wall, 1)
                if rebooted:
                    self._ledger_dirty = True
                    save_now = True
                elif cur_in != prev_in or cur_out != prev_out:
                    self._ledger_dirty = True
            saved = self._traffic_ledger[sid_key]
            if reported:
                saved['last_active'] = reported
            if uptime_s:
                saved['last_uptime'] = uptime_s

        now_m = time.monotonic()
        flush_interval = 60.0 if self.viewed_recently() else 3600.0
        if save_now or (self._ledger_dirty and now_m - self._ledger_saved_mono >= flush_interval):
            if _defer_io and getattr(self._save_traffic_ledger, '__func__', None) is Monitor._save_traffic_ledger:
                self._pending_ledger_flush = True
            else:
                self._save_traffic_ledger()

    async def _flush_deferred_io_async(self, force_ledger: bool = False) -> None:
        lock = getattr(self, '_io_flush_lock', None)
        if lock is None:
            lock = self._io_flush_lock = asyncio.Lock()
        async with lock:
            raw_b = getattr(self, '_pending_catalog_bytes', None)
            if raw_b is not None:
                self._pending_catalog_bytes = None
                await _run_io(self._write_catalog_bytes, raw_b)
            if getattr(self, '_pending_events_flush', False):
                self._pending_events_flush = False
                if getattr(self._save_events, '__func__', None) is Monitor._save_events:
                    await _run_io(self._save_events)
                else:
                    self._save_events()
            want_ledger = (force_ledger and getattr(self, '_ledger_dirty', False)) or getattr(self, '_pending_ledger_flush', False)
            if want_ledger:
                self._pending_ledger_flush = False
                if getattr(self._save_traffic_ledger, '__func__', None) is not Monitor._save_traffic_ledger:
                    self._save_traffic_ledger()
                elif self._ledger_path is not None:
                    snap = copy.deepcopy(self._traffic_ledger)
                    exp_stat = getattr(self, '_ledger_stat', None)
                    ok, info = await _run_io(self._save_traffic_ledger_snapshot, snap, exp_stat)
                    if ok:
                        self._ledger_stat = info
                        self._ledger_dirty = False
                        self._ledger_saved_mono = time.monotonic()
                    elif isinstance(info, tuple) and len(info) == 2 and info[0] == 'stale':
                        cur_sig = info[1]
                        self._traffic_ledger.clear()
                        self._ledger_stat = None
                        if cur_sig is not None:
                            await _run_io(self._load_traffic_ledger)
                        self._ledger_dirty = False
                else:
                    self._ledger_dirty = False

    def _build_local_extra_traffic(self, now_s: float) -> dict[str, dict]:
        self._reload_traffic_ledger_if_changed()
        local_rules = self._effective_local_rules()
        if not isinstance(local_rules, dict) or not local_rules:
            return {}
        quota_sid = self._quota_sid()
        known_ids = self._known_id_set()
        now_dt = dt.datetime.fromtimestamp(now_s, tz=_local_tz())
        out = {}
        for raw_sid, rule in local_rules.items():
            if not isinstance(rule, dict):
                continue
            sid = rule.get('server_id')
            if type(sid) is not int:
                try:
                    sid = int(raw_sid)
                except (TypeError, ValueError):
                    continue
            if sid == quota_sid or sid not in known_ids:
                continue
            rday = rule.get('reset_day')
            base_limit = rule.get('limit_bytes')
            if type(rday) is not int or not (1 <= rday <= 31) or type(base_limit) is not int or base_limit <= 0:
                continue
            start_dt, end_dt = compute_billing_cycle(rday, now_dt)
            start_iso, end_iso = start_dt.isoformat(), end_dt.isoformat()
            cf_raw = rule.get('complete_from')
            try:
                cf_dt = dt.datetime.fromisoformat(str(cf_raw).replace('Z', '+00:00')) if cf_raw else end_dt
                if cf_dt.tzinfo is None:
                    cf_dt = end_dt
            except ValueError:
                cf_dt = end_dt
            sid_key = str(sid)
            rec = self._traffic_ledger.get(sid_key)
            if isinstance(rec, dict) and _same_iso_instant(rec.get('from'), start_iso):
                acc_in = max(0, int(rec.get('acc_in') or 0))
                acc_out = max(0, int(rec.get('acc_out') or 0))
                complete = bool(rec.get('complete')) and (start_dt >= cf_dt)
            else:
                acc_in = 0
                acc_out = 0
                prev_at = float(rec.get('updated_at') or 0.0) if isinstance(rec, dict) else 0.0
                start_ts = start_dt.timestamp()
                complete = bool(start_dt >= cf_dt and prev_at > 0 and 0 <= (start_ts - prev_at) <= 7200 and 0 <= (now_s - start_ts) <= 7200)
            mode = str(rule.get('mode') or 'both').strip().lower()
            if mode == 'max':
                raw_used = max(acc_in, acc_out)
            elif mode == 'out':
                raw_used = acc_out
            else:
                mode = 'both'
                raw_used = acc_in + acc_out
            used, calibrated, limit, applied_extra = raw_used, False, base_limit, 0
            cal = rule.get('calibration')
            if isinstance(cal, dict) and _same_iso_instant(cal.get('from'), start_iso) and _same_iso_instant(cal.get('to'), end_iso):
                baseline, observed = cal.get('used_bytes'), cal.get('observed_bytes', 0)
                extra = cal.get('extra_bytes', 0)
                if all(type(v) is int and v >= 0 for v in (baseline, observed, extra)) and raw_used >= observed:
                    used = baseline + raw_used - observed
                    calibrated = True
                    applied_extra = extra
                    limit = base_limit + extra
            item = {
                'available': True,
                'rule_id': f'local_{sid}',
                'source': 'local',
                'server_id': sid,
                'used_bytes': used,
                'raw_used_bytes': raw_used,
                'used_in_bytes': acc_in,
                'used_out_bytes': acc_out,
                'calibrated': calibrated,
                'limit_bytes': limit,
                'from': start_iso,
                'to': end_iso,
                'reset_day': rday,
                'mode': mode,
                'complete': complete,
                'remaining_bytes': max(0, limit - used) if (complete or calibrated) else None,
            }
            if applied_extra > 0:
                item['extra_bytes'] = applied_extra
            rname = str(rule.get('name') or '').strip()[:32]
            if rname:
                item['rule_name'] = rname
            out[sid_key] = item
        return out

    def _traffic_to_epoch(self, to_str):
        if to_str != self._traffic_to_str:
            ts = dt.datetime.fromisoformat(to_str.replace('Z', '+00:00')).timestamp()
            self._traffic_to_str = to_str
            self._traffic_to_ts = ts
        return self._traffic_to_ts

    async def fetch_server_latency(self, sid: int, force: bool = False):
        self._reload_servers_config()
        if sid not in self._known_id_set():
            return None
        now = time.monotonic()
        srv = next((s for s in self.servers if s.get('id') == sid), None)
        srv_alive = srv.get('alive') if srv else None
        cached = self._srv_latency_cache.get(sid)
        if cached and not force and now - cached['at'] < 55.0 and cached.get('srv_alive') == srv_alive:
            return cached
        fail_info = getattr(self, '_srv_latency_fail_at', {}).get(sid)
        if not force and fail_info and now - fail_info[0] < 20.0 and fail_info[1] == srv_alive:
            return cached
        if not self._can_fetch_server_service():
            return cached
        lock = self._srv_latency_locks.setdefault(sid, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            srv = next((s for s in self.servers if s.get('id') == sid), None)
            srv_alive = srv.get('alive') if srv else None
            cached = self._srv_latency_cache.get(sid)
            if cached and not force and now - cached['at'] < 55.0 and cached.get('srv_alive') == srv_alive:
                return cached
            fail_info = getattr(self, '_srv_latency_fail_at', {}).get(sid)
            if not force and fail_info and now - fail_info[0] < 20.0 and fail_info[1] == srv_alive:
                return cached
            fail_map = getattr(self, '_srv_latency_fail_at', None)
            if fail_map is None:
                fail_map = {}
                self._srv_latency_fail_at = fail_map
            my_host_gen = getattr(self, '_host_gen', 0)
            try:
                ss_tpl = self._server_service_upstream_tpl()
                raw_json = await self._http_get_json(ss_tpl.format(sid=sid), 4194304)  # 监控项多、存得密时有一两兆
                if getattr(self, '_host_gen', 0) != my_host_gen:
                    return self._srv_latency_cache.get(sid)
                now_wall = time.time()
                ref_now = None
                if SERVER_SERVICE_UPSTREAM == _DEFAULT_SERVER_SERVICE_UPSTREAM:
                    ref_now = now_wall
                elif isinstance(raw_json, dict) and isinstance(raw_json.get('data'), list):
                    max_end_ms = 0.0
                    for item in raw_json['data']:
                        if isinstance(item, dict) and isinstance(item.get('created_at'), list) and item['created_at']:
                            max_end_ms = max(max_end_ms, number(item['created_at'][-1]))
                    if max_end_ms > 0 and 0 <= now_wall - (max_end_ms / 1000.0) <= 14400.0:
                        ref_now = now_wall
                carriers = normalize_server_service(raw_json, now_ts=ref_now, server_alive=srv_alive)
                if not carriers:
                    fail_map[sid] = (time.monotonic(), srv_alive)
                    return cached
                unicom = next((c for c in carriers if '联通' in c['name']), carriers[0])
                others = {c['name']: c.get('latest_ms') for c in carriers if c is not unicom}
                entry = {
                    'ok': True,
                    'server_id': sid,
                    'srv_alive': srv_alive,
                    'updated_at': round(now_wall, 1),
                    'at': time.monotonic(),
                    'carriers': carriers,
                    'unicom': unicom,
                    'others': others,
                }
                prev_cs = cached.get('carriers') if cached else None
                prev_sig = tuple(
                    (c.get('name'), c.get('latest_ms'), c.get('loss_pct'), c.get('status'), c.get('stale'))
                    for c in (prev_cs or ()) if isinstance(c, dict)
                ) if prev_cs else None
                cur_sig = tuple(
                    (c.get('name'), c.get('latest_ms'), c.get('loss_pct'), c.get('status'), c.get('stale'))
                    for c in carriers if isinstance(c, dict)
                )
                fail_map.pop(sid, None)
                self._srv_latency_cache[sid] = entry
                if sid == self._main_sid():
                    self.carriers = carriers
                    self._carriers_updated_mono = entry['at']
                if prev_sig != cur_sig:
                    self._seq += 1
                return entry
            except (ValueError, TypeError, KeyError, AttributeError, UnicodeDecodeError, aiohttp.ClientError, asyncio.TimeoutError, OSError):
                if getattr(self, '_host_gen', 0) != my_host_gen:
                    return self._srv_latency_cache.get(sid)
                fail_map[sid] = (time.monotonic(), srv_alive)
                return cached

    def _schedule_warm_latencies(self):
        if self.traffic_session is None or self.traffic_session.closed:
            return
        if not self._can_fetch_server_service() or not self.viewed_recently():
            return
        if self._warm_task is not None and not self._warm_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _job():
            await asyncio.sleep(0.35)
            now = time.monotonic()
            for sid in self._active_id_list():
                if not self.viewed_recently():
                    break
                cached = self._srv_latency_cache.get(sid)
                if cached and now - cached['at'] < 120.0:
                    continue
                await self.fetch_server_latency(sid)
                await asyncio.sleep(0.6)

        t = loop.create_task(_job())
        t.add_done_callback(lambda fut: not fut.cancelled() and fut.exception())
        self._warm_task = t

    async def refresh_traffic(self):
        async with self.traffic_lock:
            cfg_changed = bool(self._reload_traffic_config(force=True) or getattr(self, '_traffic_cfg_dirty', False))
            self._traffic_cfg_dirty = False
            auto_only = not self.traffic_config and getattr(self, 'auto_discover', False) and bool(self.servers)
            if not self.traffic_config and not auto_only:
                if cfg_changed and (self.traffic is not None or self.carriers or self.extra_traffic):
                    self.traffic = None
                    self._last_valid_traffic = None
                    self._last_valid_traffic_mono = 0.0
                    self.extra_traffic = {}
                    self._last_valid_extra_traffic = {}
                    self._last_valid_extra_mono = 0.0
                    self.carriers = []
                    self._carriers_updated_mono = 0.0
                    self._traffic_seq += 1
                return
            if (
                not self._has_configured_nezha()
                and getattr(getattr(self, '_http_get_json', None), '__func__', None) is Monitor._http_get_json
            ):
                return
            if cfg_changed:
                self.traffic = None
                self.traffic_checked = None
                self.extra_traffic = {}
                self._last_valid_traffic = None
                self._last_valid_traffic_mono = 0.0
                self._last_valid_extra_traffic = {}
                self._last_valid_extra_mono = 0.0
            expired = (self.traffic and self.traffic.get('available') and
                       self._traffic_to_epoch(self.traffic['to']) <= time.time())
            fail_ttls = (3.5, 3.5, 7.0, 15.0, 30.0)
            settled = (self.traffic and self.traffic.get('available')) or (auto_only and not self._traffic_failures)
            ttl = TRAFFIC_REFRESH_INTERVAL if settled else fail_ttls[min(self._traffic_failures, len(fail_ttls) - 1)]
            if not cfg_changed and not expired and self.traffic_checked is not None and time.monotonic() - self.traffic_checked < ttl:
                return
            quota_sid = self._main_sid()
            raw_payload = None
            my_host_gen = getattr(self, '_host_gen', 0)
            try:
                raw_payload = await self._http_get_json(self._traffic_upstream_url(), 1048576)
                if getattr(self, '_host_gen', 0) != my_host_gen:
                    return
                with contextlib.suppress(Exception):
                    ex_rules = normalize_extra_traffic_rules(
                        raw_payload,
                        skip_rule_id=self.traffic_config.get('rule_id'),
                        valid_sids=self._active_id_list(),
                    )
                    self.extra_traffic = ex_rules
                    if ex_rules:
                        self._last_valid_extra_traffic = ex_rules
                        self._last_valid_extra_mono = time.monotonic()
                us_lat = await self.fetch_server_latency(quota_sid) if self._can_fetch_server_service() else None
                if getattr(self, '_host_gen', 0) != my_host_gen:
                    return
                if us_lat and us_lat.get('carriers'):
                    self.carriers = us_lat['carriers']
                    self._carriers_updated_mono = us_lat['at']
                else:
                    self.carriers = normalize_carriers(raw_payload)
                    if self.carriers:
                        self._carriers_updated_mono = time.monotonic()
                self.traffic = normalize_traffic(raw_payload, self.traffic_config) if not auto_only else None
                if self.traffic and self.traffic.get('available'):
                    self._last_valid_traffic = self.traffic
                    self._last_valid_traffic_mono = time.monotonic()
                self._traffic_failures = 0
                self.traffic_checked = time.monotonic()
                self._traffic_seq += 1
            except (ValueError, TypeError, KeyError, AttributeError, UnicodeDecodeError, aiohttp.ClientError, asyncio.TimeoutError, OSError):
                if getattr(self, '_host_gen', 0) != my_host_gen:
                    return
                self._traffic_failures += 1
                us_lat = self._srv_latency_cache.get(quota_sid)
                if us_lat and us_lat.get('carriers') and time.monotonic() - us_lat['at'] < 300.0:
                    self.carriers = us_lat['carriers']
                    self._carriers_updated_mono = us_lat['at']
                elif raw_payload is not None:
                    with contextlib.suppress(Exception):
                        self.carriers = normalize_carriers(raw_payload)
                        if self.carriers:
                            self._carriers_updated_mono = time.monotonic()
                self.traffic = {'available': False, 'server_id': quota_sid} if not auto_only else None
                self.extra_traffic = {}
                self.traffic_checked = time.monotonic()
                self._traffic_seq += 1

    async def _ensure_traffic_wait(self, timeout_s: float, *, live_screen: bool = False):
        # A slow monthly quota request should not stall live speed and CPU
        # readings. Cold starts, voice queries and rollover still wait.
        background = False
        ready = self.traffic.get('available') if self.traffic else not self.traffic_config
        if live_screen and ready and self.traffic_checked is not None:
            self._reload_traffic_config()
            age = time.monotonic() - self.traffic_checked
            if not self._traffic_cfg_dirty and (not self.traffic or self._traffic_to_epoch(self.traffic['to']) > time.time()):
                if age < TRAFFIC_REFRESH_INTERVAL:
                    return
                background = age < 2 * TRAFFIC_REFRESH_INTERVAL
        if self._traffic_task is None or self._traffic_task.done():
            t = asyncio.create_task(self.refresh_traffic())
            t.add_done_callback(lambda fut: not fut.cancelled() and fut.exception())
            self._traffic_task = t
        if background:
            return
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(self._traffic_task), timeout=timeout_s)

    def touch(self, lease: float | None = None):
        now = time.monotonic()
        gap = (now - self.last_view) if self.last_view is not None else VIEW_IDLE
        was_viewed = self.last_view is not None and gap < VIEW_IDLE
        if lease is None or lease >= VIEW_IDLE:
            self.last_view = now
        else:
            short_anchor = now - max(0.0, VIEW_IDLE - float(lease))
            self.last_view = max(self.last_view, short_anchor) if self.last_view is not None else short_anchor
        self.wanted.set()
        if not was_viewed or (not self.connected and gap > 12.0):
            self.wake_retry.set()
        if lease is None:
            self._schedule_warm_latencies()

    def viewed_recently(self):
        last_v = getattr(self, 'last_view', None)
        return last_v is not None and time.monotonic() - last_v < VIEW_IDLE

    def update(self, payload, *, _defer_io: bool = False):
        self._reload_servers_config()
        self._reload_traffic_config()
        prev_by_id = {s['id']: s for s in self.servers}
        if getattr(self, 'auto_discover', False):
            data = normalize(payload, ids=None)
            self.servers = [
                _rolled(self._merge_server_entry(self.seed_by_id.get(le['id']) or {'id': le['id']}, prev_by_id.get(le['id']), le))
                for le in data
            ]
            live_ids = {s['id'] for s in self.servers}
            for attr in ('_srv_latency_cache', '_srv_latency_fail_at', 'speed_hist', '_alive_state', '_quiet', '_zero_since', '_gap_grace'):
                dmap = getattr(self, attr, None)
                if isinstance(dmap, dict):
                    for k in [k for k in dmap if k not in live_ids]:
                        dmap.pop(k, None)
            locks = getattr(self, '_srv_latency_locks', None)
            if isinstance(locks, dict):
                for k, lk in list(locks.items()):
                    if k not in live_ids and not lk.locked():
                        locks.pop(k, None)
            if isinstance(self.extra_traffic, dict):
                live_id_strs = {str(i) for i in live_ids}
                for k in [k for k in self.extra_traffic if str(k) not in live_id_strs]:
                    self.extra_traffic.pop(k, None)
            self._sync_servers_catalog_if_changed(_defer_io=_defer_io)
        else:
            data = normalize(payload, self.ids)
            by_id = {s['id']: s for s in data}
            self.servers = [
                _rolled(self._merge_server_entry(self.seed_by_id[ident], prev_by_id.get(ident), by_id.get(ident)))
                for ident in self.ids
            ]
        now_m = time.monotonic()
        now_wall = time.time()
        self._settle_alive(number(payload.get('now')) / 1000, now_wall, {s['id'] for s in data}, _defer_io=_defer_io)
        if self._last_speed_mono and now_m - self._last_speed_mono > 12.0:
            self.speed_hist.clear()
        self._last_speed_mono = now_m
        active_ids = set()
        for s in self.servers:
            sid = s['id']
            active_ids.add(sid)
            if s.get('alive') is True:
                dq = self.speed_hist.get(sid)
                if dq is None:
                    dq = deque(maxlen=60)
                    self.speed_hist[sid] = dq
                dq.append([int(round(number(s.get('net_out_speed')))), int(round(number(s.get('net_in_speed'))))])
            elif s.get('alive') is False or sid in self._quiet:
                self.speed_hist.pop(sid, None)
        for sid in list(self.speed_hist):
            if sid not in active_ids:
                self.speed_hist.pop(sid, None)
        self.received_at = now_m
        self.received_wall = now_wall
        self._record_alive_transitions(self.received_wall, _defer_io=_defer_io)
        self._update_traffic_ledger(self.received_wall, _defer_io=_defer_io)
        self._seq += 1

    def _get_local_links(self, now_m: float) -> list[dict]:
        memo = self._local_links_memo
        prefer_direct = now_m < self._prefer_direct_until
        if len(memo) == 3:
            prev_at, prev_pref, prev_links = memo
            if prev_at > 0 and prev_pref == prefer_direct and now_m - prev_at < 3.0:
                return prev_links
        else:
            prev_at, prev_links = memo
            if prev_at > 0 and now_m - prev_at < 3.0:
                return prev_links
        links = probe_local_links(prefer_direct=prefer_direct)
        self._local_links_memo = (now_m, prefer_direct, links)
        return links

    async def _warm_local_links_async(self) -> None:
        now_m = time.monotonic()
        prefer_direct = now_m < self._prefer_direct_until
        memo = getattr(self, '_local_links_memo', (0.0, False, []))
        if len(memo) == 3:
            prev_at, prev_pref, _ = memo
            if prev_at > 0 and prev_pref == prefer_direct and (now_m - prev_at) < 3.0:
                return
        links = await _run_io(probe_local_links, prefer_direct)
        self._local_links_memo = (time.monotonic(), prefer_direct, links)

    def snapshot(self):
        self._runtime_override()
        if self._source() == 'kuma':
            return {'connected': False, 'age': None, 'received_at': None, 'nezha_configured': False,
                    'servers': [], 'traffic': None, 'traffic_cached': None, 'extra_traffic': {},
                    'carriers': [], 'speed_hist': {}, 'unicom_map': {}, 'isp_map': {},
                    'local_links': [], 'offline_since': {}, 'events': []}
        self._reload_servers_config()
        self._reload_traffic_config()
        now_m = time.monotonic()
        now_s = time.time()
        age = now_m - self.received_at if self.received_at is not None else None
        fresh = bool(self.connected and age is not None and age < 20)
        if getattr(self, 'auto_discover', False) and self.servers:
            servers = self.servers
        elif len(self.servers) == len(self.seed):
            servers = self.servers
        elif not self.servers:
            servers = [_rolled(s) for s in self._seed_fallback]
        else:
            by_id = {s['id']: s for s in self.servers}
            servers = [by_id.get(s['id'], fb) for s, fb in zip(self.seed, self._seed_fallback)]
        alive_by_id = {s['id']: s.get('alive') for s in servers}
        known_ids = self._known_id_set()
        traffic = self.traffic
        if traffic and traffic.get('available') and self._traffic_to_epoch(traffic['to']) <= now_s:
            traffic = {'available': False, 'server_id': traffic['server_id']}
        traffic_cached = None
        if (
            self._last_valid_traffic
            and self._last_valid_traffic.get('available')
            and now_m - self._last_valid_traffic_mono < 600.0
            and self._traffic_to_epoch(self._last_valid_traffic['to']) > now_s
            and not (traffic and traffic.get('server_id') and self._last_valid_traffic.get('server_id') != traffic.get('server_id'))
        ):
            traffic_cached = self._last_valid_traffic
        extra_traffic = self._build_local_extra_traffic(now_s)
        src_extra = self.extra_traffic
        if not src_extra and self._last_valid_extra_traffic and now_m - self._last_valid_extra_mono < 600.0:
            src_extra = self._last_valid_extra_traffic
        for sid_k, er in (src_extra or {}).items():
            try:
                if dt.datetime.fromisoformat(str(er['to']).replace('Z', '+00:00')).timestamp() > now_s:
                    extra_traffic[sid_k] = er
            except Exception:
                pass
        unicom_map = {}
        isp_map = {}
        for sid, entry in self._srv_latency_cache.items():
            if sid not in known_ids or now_m - float(entry.get('at') or 0.0) >= 900.0:
                continue
            if alive_by_id.get(sid) is False:
                continue
            uni = entry.get('unicom')
            if isinstance(uni, dict) and uni.get('latest_ms') is not None and not uni.get('stale'):
                unicom_map[str(sid)] = {
                    'ms': uni['latest_ms'],
                    'status': uni.get('status', 'ok'),
                    'name': _detect_isp_in_query(str(uni.get('name') or '')) or str(uni.get('name') or '')[:8],
                }
            c_dict = {}
            for c in entry.get('carriers') or ():
                if not isinstance(c, dict):
                    continue
                ckey = _detect_isp_in_query(str(c.get('name') or '')) or str(c.get('name') or '')[:8]
                if not ckey:
                    continue
                c_dict[ckey] = {
                    'ms': None if c.get('stale') else c.get('latest_ms'),
                    'loss': c.get('loss_pct', 0.0),
                    'status': 'bad' if c.get('stale') else c.get('status', 'ok'),
                    'stale': bool(c.get('stale')),
                }
            if c_dict:
                isp_map[str(sid)] = c_dict
        quota_sid = self._main_sid()
        if quota_sid in known_ids and str(quota_sid) not in isp_map and self.carriers and alive_by_id.get(quota_sid) is not False:
            c_dict = {}
            for c in self.carriers[:3]:
                if isinstance(c, dict):
                    ckey = _detect_isp_in_query(str(c.get('name') or '')) or str(c.get('name') or '')[:8]
                    if ckey:
                        c_dict[ckey] = {
                            'ms': None if c.get('stale') else c.get('latest_ms'),
                            'loss': c.get('loss_pct', 0.0),
                            'status': 'bad' if c.get('stale') else c.get('status', 'ok'),
                            'stale': bool(c.get('stale')),
                        }
            if c_dict:
                isp_map[str(quota_sid)] = c_dict
        offline_since = {
            str(sid): round(float(v['since']), 1)
            for sid, v in self._alive_state.items()
            if sid in known_ids and v.get('alive') is False and v.get('since')
        }
        for sid in self._pending_off:
            offline_since.setdefault(str(sid), round(self._quiet.get(sid, now_s), 1))
        links = self._get_local_links(now_m)
        if servers and not _is_main_line(next((s.get('name') for s in servers if s.get('id') == quota_sid), '')):
            # 「美优隧道」「绿云隧道」 are what one household calls them.
            links = [{**l, 'name': {'tun_us': '外网隧道', 'tun_jp': '备用隧道'}.get(l['id'], l['name'])} for l in links]
        return {
            'connected': fresh,
            'nezha_configured': self._has_configured_nezha(),
            'upstream_error': '' if fresh else (getattr(self, '_last_upstream_err', '') or ''),
            'upstream_reason': '' if fresh else upstream_reason(getattr(self, '_last_upstream_err', '') or ''),
            'age': round(age, 1) if age is not None else None,
            'received_at': self.received_wall,
            'servers': servers,
            'traffic': traffic,
            'traffic_cached': traffic_cached,
            'extra_traffic': extra_traffic,
            'carriers': self.carriers,
            'speed_hist': {str(k): list(v) for k, v in self.speed_hist.items() if v},
            'unicom_map': unicom_map,
            'isp_map': isp_map,
            'local_links': links,
            'offline_since': offline_since,
            'events': list(reversed(self._events[-MAX_EVENTS_HISTORY:])),
            'main_id': quota_sid,
            'quota_configured': bool(self.traffic_config),
            'panel_gap': {k: self._gap[k] for k in ('since', 'count', 'ids')} if self._gap else None,
        }

    def compute_badge(self):
        """Compact alert summary for Home dock '服务器' tile (empty string when healthy)."""
        self._runtime_override()
        self._reload_servers_config()
        self._reload_traffic_config()
        now_m = time.monotonic()
        now_s = time.time()
        ui_fresh = bool(self.open_ui_seq > 0 and now_m - self._open_ui_mono < 15.0)

        kuma_state = {}
        if self._kuma:
            feed = self._kuma
            # Service IDs only. A missing/paused heartbeat cannot prove recovery.
            current = {} if feed.view()['stale'] else {r['id']: r['status'] for r in feed.rows}
            kuma_state = {'kuma_instance': str(self._kuma_generation), 'kuma_status': current}

        def _names(rows) -> list[str]:
            return [n for n in (str(s.get('name') or s.get('id') or '').strip()[:32] for s in list(rows)[:5]) if n]

        def _out(text: str, amber: bool, bad: bool, *, offline_names: list[str] | None = None, names: list[str] | None = None,
                 alert_kind: str = 'none', probe_fresh: bool = False):
            return {
                'ok': True,
                'text': text,
                'amber': amber,
                'bad': bad,
                'open_ui_seq': self.open_ui_seq,
                'open_ui_fresh': ui_fresh,
                'open_ui_cmd': self._open_ui_cmd if ui_fresh else '',
                'offline_names': offline_names or [],
                'alert_names': names or offline_names or [],
                'alert_kind': alert_kind,
                'probe_fresh': bool(probe_fresh),
                **kuma_state,
            }

        def kuma_badge():
            feed = self._kuma
            if not feed or feed.view()['stale']:
                return _out('待更新', True, False, alert_kind='kuma')
            if feed.down:
                down_names = [
                    str(r.get('name') or '').strip()[:32]
                    for r in feed.rows
                    if isinstance(r, dict) and r.get('status') == 0 and str(r.get('name') or '').strip()
                ][:5]
                return _out(f'{feed.down}异常', False, True, names=down_names, alert_kind='kuma', probe_fresh=True)
            if feed.recovered and feed.view()['notice'] and not feed.uncertain:
                return _out('已恢复', False, False, alert_kind='kuma', probe_fresh=True)
            return _out('', False, False, alert_kind='kuma', probe_fresh=bool(feed.updated and not feed.uncertain))

        if self._source() == 'kuma':
            return kuma_badge()
        servers = (self.servers if (getattr(self, 'auto_discover', False) and self.servers) or len(self.servers) == len(self.seed)
                   else [_rolled(s) for s in self._seed_fallback])
        age = (now_m - self.received_at) if self.received_at is not None else None
        recent_probe = age is not None and age < 1500.0
        # Every current problem in order of importance; the first red one wins over any amber hint.
        found = []
        if recent_probe:
            pending = getattr(self, '_pending_off', ())
            offline = [s for s in servers if s.get('alive') is False and s.get('id') not in pending]
            if offline:
                found.append(_out(f'{len(offline)}离线', False, True, offline_names=_names(offline), alert_kind='offline', probe_fresh=True))
            gap = getattr(self, '_gap', None)
            if gap and now_s - gap['since'] >= OUTAGE_CONFIRM:
                lasting = now_s - gap['since'] >= FLEET_GAP_ALARM
                found.append(_out('面板异常', not lasting, lasting, names=[f"{gap['count']} 台服务器"], alert_kind='panel', probe_fresh=True))
            hot = self.__dict__.setdefault('_hot_alerts', set())
            for kind, label, used, total in (('disk', '磁盘', 'disk_used', 'disk_total'), ('mem', '内存', 'mem_used', 'mem_total')):
                full = []
                for s in servers:
                    tot, key = number(s.get(total)), (kind, s.get('id'))
                    pct = 100.0 * number(s.get(used)) / tot if tot > 0 and s.get('alive') is True else 0.0
                    if pct >= (89.0 if key in hot else 92.0):   # once raised it stays until clearly better
                        hot.add(key)
                        full.append((pct, s))
                    elif s.get('alive') is True:
                        hot.discard(key)
                if full:
                    full.sort(key=lambda x: -x[0])
                    found.append(_out(f'{label}{min(99, round(full[0][0]))}%', False, True, names=_names(s for _, s in full),
                                      alert_kind=kind, probe_fresh=True))

        started = getattr(self, '_started_mono', None)
        if started is not None and now_m - max(started, self.received_at or 0.0) >= BLIND_AFTER and self._has_configured_nezha():
            found.append(_out('连不上', True, False, alert_kind='stale'))

        due = []
        for s in servers:
            ts = _parse_billing_stamp(s.get('expires'))
            if ts:
                rem_s = ts - now_s
                days = math.ceil(rem_s / 86400.0) if rem_s >= 0 else -1
                if days <= (3 if s.get('auto_renewal') is True else 14):
                    due.append((days, s))
        if due:
            due.sort(key=lambda x: (x[1].get('auto_renewal') is True, x[0]))
            days, first = due[0]
            names = _names(s for _, s in due)
            if first.get('auto_renewal') is True:
                found.append(_out(f'{days}天续费', True, False, names=names, alert_kind='expiry', probe_fresh=recent_probe))
            else:
                found.append(_out('已到期' if days < 0 else f'{days}天', days > 3, days <= 3, names=names, alert_kind='expiry', probe_fresh=recent_probe))

        quota_sid = self._main_sid()
        us_srv = next((s for s in servers if s.get('id') == quota_sid), None)
        carriers_fresh = self.carriers and (
            self._carriers_updated_mono == 0.0 or now_m - self._carriers_updated_mono < 1500.0
        )
        if carriers_fresh and (us_srv is None or us_srv.get('alive') is not False):
            top3 = [c for c in self.carriers[:3] if isinstance(c, dict) and _detect_isp_in_query(str(c.get('name') or ''))]
            bad_cnt = sum(1 for c in top3 if c.get('status') == 'bad')
            uni_bad = any('联通' in str(c.get('name') or '') and c.get('status') == 'bad' for c in top3)
            names = _names([us_srv] if us_srv else [])
            if len(top3) >= 3 and bad_cnt >= 3:
                found.append(_out('三网故障', False, True, names=names, alert_kind='carrier', probe_fresh=recent_probe))
            elif bad_cnt >= 2 or uni_bad:
                found.append(_out('线路波动', True, False, names=names, alert_kind='carrier', probe_fresh=recent_probe))

        if self._source() == 'both' and self._kuma:
            result = kuma_badge()
            if result['text']:
                found.append(result)
        for test in (lambda x: x['bad'], lambda x: x['amber'], lambda x: True):
            pick = next(filter(test, found), None)
            if pick is not None:
                if self._source() == 'both':
                    pick['nezha_probe_fresh'] = bool(recent_probe)
                return pick
        res_ok = _out('', False, False, alert_kind='none', probe_fresh=recent_probe)
        if self._source() == 'both':
            res_ok['nezha_probe_fresh'] = bool(recent_probe)
        return res_ok

    def _has_offline_server(self) -> bool:
        if getattr(self, '_gap', None) or any(s.get('alive') is False for s in self.servers):
            return True
        known_ids = self._known_id_set()
        return any(
            sid in known_ids and v.get('alive') is False
            for sid, v in self._alive_state.items()
        )

    def _next_idle_probe_interval(self, now_wall: float | None = None) -> float:
        if self._has_offline_server():
            return IDLE_PROBE_OFFLINE_INTERVAL
        if 0 < getattr(self, '_probe_fails', 0) <= 5:
            return IDLE_PROBE_RETRY_INTERVAL
        try:
            d = dt.datetime.fromtimestamp(time.time() if now_wall is None else now_wall, tz=_local_tz())
            if 0 <= d.hour * 60 + d.minute < 390:
                return IDLE_PROBE_NIGHT_INTERVAL
        except Exception:
            pass
        return IDLE_PROBE_INTERVAL

    async def _probe_once_while_idle(self, recheck_delay: float | None = None):
        if self.viewed_recently() or self.connected:
            return
        my_host_gen = getattr(self, '_host_gen', 0)
        eff_recheck = IDLE_PROBE_RECHECK_DELAY if recheck_delay is None else max(0.0, float(recheck_delay))
        known_ids = self._known_id_set()
        probe_ids = None if getattr(self, 'auto_discover', False) else self.ids
        prev_off = {
            sid for sid, v in self._alive_state.items()
            if sid in known_ids and v.get('alive') is False
        } | {s['id'] for s in self.servers if s.get('alive') is False}
        sess = self.traffic_session if self.traffic_session and not self.traffic_session.closed else None
        cm = contextlib.nullcontext(sess) if sess else aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=max(10.0, 10.0 + eff_recheck), sock_connect=3.5), trust_env=False, **_conn_kw(8))
        chosen_raw = None
        try:
            async with cm as session:
                async with asyncio.timeout(max(10.0, 10.0 + eff_recheck)):
                    ws = await self._ws_connect_with_fallback(session, receive_timeout=8)
                    early_closed = False
                    newly_dead = set()
                    deadline = 0.0
                    async with ws:
                        msg = await ws.receive()
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            raw1 = json.loads(msg.data)
                            chosen_raw = raw1
                            if eff_recheck > 0 and not self.viewed_recently():
                                norm1 = normalize(raw1, probe_ids)
                                newly_dead = {s['id'] for s in norm1 if s.get('alive') is False and s['id'] not in prev_off}
                                if newly_dead:
                                    deadline = time.monotonic() + eff_recheck
                                    while time.monotonic() < deadline and not self.viewed_recently():
                                        rem = deadline - time.monotonic()
                                        if rem <= 0:
                                            break
                                        try:
                                            m2 = await asyncio.wait_for(ws.receive(), timeout=min(rem + 0.25, 8.0))
                                        except asyncio.TimeoutError:
                                            break
                                        if m2.type == aiohttp.WSMsgType.TEXT:
                                            raw2 = json.loads(m2.data)
                                            chosen_raw = raw2
                                            norm2 = normalize(raw2, probe_ids)
                                            newly_dead = {s['id'] for s in norm2 if s.get('alive') is False and s['id'] in newly_dead}
                                            if not newly_dead:
                                                break
                                        elif m2.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                                            early_closed = True
                                            break
                    if early_closed and newly_dead and not self.viewed_recently():
                        rem = deadline - time.monotonic()
                        if rem > 0:
                            await asyncio.sleep(rem)
                        if getattr(self, '_host_gen', 0) != my_host_gen:
                            return
                        if not self.viewed_recently() and not self.connected:
                            ws2 = await self._ws_connect_with_fallback(session, receive_timeout=8)
                            async with ws2:
                                m_conf = await ws2.receive()
                                if m_conf.type == aiohttp.WSMsgType.TEXT:
                                    chosen_raw = json.loads(m_conf.data)
        except Exception as exc:
            if chosen_raw is None:
                self._last_upstream_err = type(exc).__name__
        if getattr(self, '_host_gen', 0) != my_host_gen:
            return
        if chosen_raw is not None:
            if self._probe_fails:
                LOG.info('Panel reachable again after %d failed checks', self._probe_fails)
            self._probe_fails, self._last_upstream_err = 0, ''
        else:
            self._probe_fails += 1
            if self._probe_fails == 1:   # category only, once per outage
                LOG.warning('Background check could not reach the panel: %s', self._last_upstream_err or 'no data')
        if chosen_raw is not None and not self.viewed_recently() and not self.connected:
            with contextlib.suppress(Exception):
                self.update(chosen_raw, _defer_io=True)
            with contextlib.suppress(Exception):
                await self._flush_deferred_io_async()
        if not self.viewed_recently() and not self.connected:
            await self.refresh_traffic()
        now_m = time.monotonic()
        for sid_k in [
            sid_k for sid_k, entry in list(self._srv_latency_cache.items())
            if not isinstance(entry, dict) or (now_m - float(entry.get('at') or 0.0)) >= 900.0
        ]:
            self._srv_latency_cache.pop(sid_k, None)
        _trim_idle_heap()

    def _has_configured_nezha(self) -> bool:
        self._runtime_override()
        if self._source() == 'kuma':
            return False
        eff_tuple = getattr(self, '_eff_override_tuple', None)
        if eff_tuple and eff_tuple[0]:
            return urlsplit(eff_tuple[0]).hostname not in _EXAMPLE_HOSTS
        if (
            UPSTREAM != _DEFAULT_UPSTREAM
            or TRAFFIC_UPSTREAM != _DEFAULT_TRAFFIC_UPSTREAM
            or SERVER_SERVICE_UPSTREAM != _DEFAULT_SERVER_SERVICE_UPSTREAM
        ):
            return True
        if (
            os.environ.get('NEZHA_HOST', '').strip().lower().split('://')[-1].strip('/') not in _EXAMPLE_HOSTS
            or os.environ.get('NEZHA_WS_URL', '').strip()
            or os.environ.get('NEZHA_SERVICE_URL', '').strip()
        ):
            return True
        return NEZHA_HOST.strip().lower() not in _EXAMPLE_HOSTS

    async def _idle_probe_loop(self):
        await asyncio.sleep(IDLE_PROBE_INITIAL)
        while True:
            if UPSTREAM == _DEFAULT_UPSTREAM and not self.viewed_recently() and not self.connected and self._has_configured_nezha():
                with contextlib.suppress(Exception):
                    await self._probe_once_while_idle()
            await asyncio.sleep(self._next_idle_probe_interval())

    async def consume(self):
        delay = 1
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=3.5)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False, **_conn_kw(8)) as session:
            while True:
                if not self.viewed_recently():
                    self.wanted.clear()
                    if not self.viewed_recently():   # a poll may have landed in between
                        LOG.info('No viewer; upstream idle until the status page is opened')
                        await self.wanted.wait()
                        LOG.info('Status page opened; connecting upstream')
                        delay = 1
                idle_close = False
                ws = None
                try:
                    if not self._has_configured_nezha():
                        self.wake_retry.clear()
                        with contextlib.suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(self.wake_retry.wait(), timeout=5.0)
                        continue
                    my_gen = getattr(self, '_upstream_gen', 0)
                    async with asyncio.timeout(12):
                        ws = await self._ws_connect_with_fallback(session, receive_timeout=15)
                    async with ws:
                        async for msg in ws:
                            self._runtime_override()
                            if getattr(self, '_upstream_gen', 0) != my_gen:
                                break
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                self.update(json.loads(msg.data), _defer_io=True)
                                if (
                                    getattr(self, '_pending_catalog_bytes', None) is not None
                                    or getattr(self, '_pending_ledger_flush', False)
                                    or getattr(self, '_pending_events_flush', False)
                                ):
                                    await self._flush_deferred_io_async()
                                if not self.connected:
                                    LOG.info('Nezha connected; %d configured servers', len(self.servers))
                                self.connected = True
                                self._probe_fails = 0
                                self._last_upstream_err = ''
                                self.fresh.set()
                                delay = 1
                            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                                break
                            if not self.viewed_recently():
                                LOG.info('No viewer for %ds; closing upstream', VIEW_IDLE)
                                idle_close = True
                                break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._last_upstream_err = type(exc).__name__
                    # Log categories only: do not copy remote payloads or private URLs.
                    LOG.warning('Upstream unavailable: %s; retry in %ss', type(exc).__name__, delay)
                finally:
                    if ws is not None and not ws.closed:
                        with contextlib.suppress(Exception):
                            await ws.close()
                    self.connected = False
                    self.fresh.clear()
                    if idle_close or not self.viewed_recently():
                        if self._ledger_dirty:
                            await self._flush_deferred_io_async(force_ledger=True)
                        _trim_idle_heap()
                        if self.speed_hist:
                            self.speed_hist.clear()
                            self._seq += 1
                if idle_close or not self.viewed_recently():
                    continue
                self.wake_retry.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.wake_retry.wait(), timeout=delay)
                if self.wake_retry.is_set():
                    delay = 1
                    continue
                delay = min(delay * 2, 30)

    async def _wake_and_snapshot(self, wait_s: float | None = None, lease: float | None = None):
        self._runtime_override()
        if self._source() == 'kuma':
            return self.snapshot()
        idle = not self.connected
        self.touch(lease=lease)
        if (
            not self._has_configured_nezha()
            and getattr(getattr(self, '_http_get_json', None), '__func__', None) is Monitor._http_get_json
        ):
            await self._warm_local_links_async()
            return self.snapshot()
        eff_wait = FIRST_DATA_WAIT if wait_s is None else float(wait_s)
        t_wait = max(0.5, eff_wait + 1.0)
        if idle:
            async def _wait_fresh():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.fresh.wait(), eff_wait)
            await asyncio.gather(_wait_fresh(), self._ensure_traffic_wait(t_wait), self._warm_local_links_async())
        else:
            await asyncio.gather(self._ensure_traffic_wait(t_wait, live_screen=wait_s is None),
                                 self._warm_local_links_async())
        return self.snapshot()

    def app(self):
        def _is_trusted_host(host_hdr) -> bool:
            if not host_hdr or not isinstance(host_hdr, str):
                return False
            raw = host_hdr.strip()
            if not raw or any(c in raw for c in ('/', '\\', '?', '#', '@', ' ', '\t', '\r', '\n')):
                return False
            try:
                sp = urlsplit(f'//{raw}')
                _ = sp.port
                hn = sp.hostname
            except ValueError:
                return False
            if not hn or sp.username is not None or sp.password is not None or sp.path or sp.query or sp.fragment:
                return False
            if '%' in hn:
                return False
            hn_clean = hn[:-1].lower() if hn.endswith('.') else hn.lower()
            return hn_clean in ('127.0.0.1', 'localhost', '::1')

        _LOOPBACK_ORIGINS = frozenset({
            'http://127.0.0.1:8090', 'http://localhost:8090',
            'http://127.0.0.1:8092', 'http://localhost:8092',
            'http://127.0.0.1:8095', 'http://localhost:8095',
        })

        def _origin_ok(request) -> bool:
            origin = request.headers.get('Origin')
            if origin is None:
                return True
            try:
                po = urlsplit(origin)
                _ = po.port
            except ValueError:
                return False
            if po.scheme not in ('http', 'https') or not po.hostname or po.path or po.query or po.fragment or po.username is not None:
                return False
            if request.host and origin == f'{request.scheme}://{request.host}':
                return True
            if request.remote in ('127.0.0.1', '::1') and origin in _LOOPBACK_ORIGINS:
                return True
            return False

        @web.middleware
        async def host_guard(request, handler):
            if not _is_trusted_host(request.headers.get('Host')):
                raise web.HTTPForbidden()
            origin = request.headers.get('Origin')
            if origin is not None and not _origin_ok(request):
                raise web.HTTPForbidden()
            if request.headers.get('Sec-Fetch-Site') == 'cross-site':
                if not (
                    request.remote in ('127.0.0.1', '::1')
                    and (
                        (origin is not None and origin in _LOOPBACK_ORIGINS)
                        or (origin is None and request.method in ('GET', 'HEAD')
                            and request.headers.get('Sec-Fetch-Dest') == 'iframe'
                            and request.path == '/')
                    )
                ):
                    raise web.HTTPForbidden()
            return await handler(request)

        app = web.Application(client_max_size=1024, middlewares=[host_guard])
        static_cache = {}

        def _static_file(rel_name, ctype):
            is_prod_assets = (self.assets == Path('/usr/local/share/thinksmart-monitor'))
            def _pack_mon_static(key, raw_d, mono):
                etag = f'"{key[0]:x}-{key[1]:x}-{key[2]:x}"'
                comp = gzip.compress(raw_d, compresslevel=6, mtime=0) if len(raw_d) >= 512 else None
                gz_d = comp if (comp is not None and len(comp) < len(raw_d)) else None
                gz_etag = f'"{etag[1:-1]}-gz"' if gz_d is not None else etag
                return (key, raw_d, gz_d, etag, gz_etag, mono)

            with contextlib.suppress(OSError):
                p0 = self.assets / rel_name
                if p0.is_file():
                    st0 = p0.lstat()
                    if stat.S_ISREG(st0.st_mode) and st0.st_size <= 1048576:
                        d0 = p0.read_bytes()
                        static_cache[rel_name] = _pack_mon_static(
                            (st0.st_ino, st0.st_mtime_ns, st0.st_size), d0, time.monotonic()
                        )

            async def handler(request):
                path = self.assets / rel_name
                now_m = time.monotonic()
                cached = static_cache.get(rel_name)
                try:
                    if is_prod_assets and cached and len(cached) >= 6 and (now_m - cached[5]) < 2.0:
                        _, data, gz_data, etag, gz_etag, _ = cached
                    else:
                        st = path.lstat()
                        if not stat.S_ISREG(st.st_mode) or st.st_size > 1048576:
                            raise OSError()
                        key = (st.st_ino, st.st_mtime_ns, st.st_size)
                        if cached and len(cached) >= 6 and cached[0] == key:
                            _, data, gz_data, etag, gz_etag, _ = cached
                            static_cache[rel_name] = (key, data, gz_data, etag, gz_etag, now_m)
                        else:
                            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
                            try:
                                fst = os.fstat(fd)
                                if not stat.S_ISREG(fst.st_mode) or fst.st_size > 1048576:
                                    raise OSError()
                                chunks, rem = [], 1048577
                                while rem > 0:
                                    b = os.read(fd, min(65536, rem))
                                    if not b:
                                        break
                                    chunks.append(b)
                                    rem -= len(b)
                                data = b''.join(chunks)
                                if len(data) > 1048576:
                                    raise OSError()
                                key = (fst.st_ino, fst.st_mtime_ns, fst.st_size)
                            finally:
                                os.close(fd)
                            if len(static_cache) >= 16 and rel_name not in static_cache:
                                static_cache.pop(next(iter(static_cache)))
                            packed = _pack_mon_static(key, data, now_m)
                            static_cache[rel_name] = packed
                            _, data, gz_data, etag, gz_etag, _ = packed
                except OSError:
                    raise web.HTTPNotFound()
                want_gz = gz_data is not None and accepts_gzip(request.headers.get('Accept-Encoding'))
                out_etag = gz_etag if want_gz else etag
                headers = {'Cache-Control': 'no-cache', 'ETag': out_etag, 'X-Content-Type-Options': 'nosniff'}
                if gz_data is not None:
                    headers['Vary'] = 'Accept-Encoding'
                if ctype == 'text/html':
                    headers['Content-Security-Policy'] = (
                        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                        "connect-src 'self' http://127.0.0.1:8095 http://localhost:8095; "
                        "frame-src 'self' http://127.0.0.1:8092 http://localhost:8092; "
                        "frame-ancestors 'self' http://127.0.0.1:8090 http://localhost:8090 "
                        "http://127.0.0.1:8095 http://localhost:8095"
                    )
                inm = request.headers.get('If-None-Match')
                if etag_matches(inm, out_etag):
                    return web.Response(status=304, headers=headers)
                if want_gz:
                    headers['Content-Encoding'] = 'gzip'
                    return web.Response(body=gz_data, content_type=ctype, charset='utf-8', headers=headers)
                return web.Response(body=data, content_type=ctype, charset='utf-8', headers=headers)
            return handler

        index = _static_file('index.html', 'text/html')

        async def kuma_data(request):
            self._runtime_override()
            if not self._kuma:
                raise web.HTTPNotFound()
            return web.json_response(dict(rev=self._kuma_revision(), **self._kuma.view()),
                                     headers={'Cache-Control': 'no-store'})

        def kuma_status():
            result = dict(monitor_source=self._source(), kuma_rev=self._kuma_revision())
            if self._kuma and not self._kuma.view()['stale']:
                result['kuma_down'] = self._kuma.down
            return result

        async def state(request):
            # While the services page is visible, do not block on Nezha's first
            # frame or keep waking its latency and traffic probes. Other Nezha
            # viewers retain their own leases and the normal state ETag.
            if request.query.get('view') == 'kuma':
                self._runtime_override()
                if self._source() != 'nezha':
                    return web.json_response(dict(kuma_only_view=True, **kuma_status()),
                                             headers={'Cache-Control': 'no-store'})
            snap = await self._wake_and_snapshot()
            if self._source() != 'nezha':
                snap.update(kuma_status())
            tr = snap['traffic']
            links_sig = tuple((l['id'], l['status'], l['detail']) for l in snap['local_links'])
            umap_sig = tuple(sorted((k, v.get('ms'), v.get('status')) for k, v in snap['unicom_map'].items()))
            isp_sig = tuple(sorted(
                (sk, tuple(sorted((ik, iv.get('ms'), iv.get('loss'), iv.get('status'), iv.get('stale')) for ik, iv in sv.items())))
                for sk, sv in snap['isp_map'].items() if isinstance(sv, dict)
            ))
            extra_sig = tuple(sorted(
                (k, v.get('from'), v.get('complete'), v.get('used_bytes'), v.get('limit_bytes'), v.get('calibrated'), v.get('remaining_bytes'))
                for k, v in snap['extra_traffic'].items()
            ))
            carriers_sig = tuple(
                (c.get('name'), c.get('latest_ms'), c.get('loss_pct'), c.get('status'), c.get('stale'), c.get('end_ts'))
                for c in snap['carriers'] if isinstance(c, dict)
            )
            mkey = (snap.get('monitor_source'), snap.get('kuma_rev'), self._seq, len(self.servers), snap['received_at'], snap['connected'],
                    snap['age'] is not None, snap.get('nezha_configured'), snap.get('upstream_error'),
                    self._traffic_seq, bool(tr and tr.get('available')),
                    bool(snap['traffic_cached']), extra_sig, carriers_sig,
                    len(self._events), len(snap['offline_since']), links_sig, umap_sig, isp_sig)
            if len(self._state_etag_memo) == 3 and self._state_etag_memo[0] == mkey:
                etag, core_bytes = self._state_etag_memo[1], self._state_etag_memo[2]
            else:
                core = {k: v for k, v in snap.items() if k != 'age'}
                core_bytes = json.dumps(core, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                hb = hashlib.blake2b(digest_size=8)
                hb.update(b'1' if snap['age'] is not None else b'0')
                hb.update(core_bytes)
                etag = f'"{hb.hexdigest()}"'
                self._state_etag_memo = (mkey, etag, core_bytes)
            headers = {'Cache-Control': 'no-store', 'ETag': etag}
            if etag_matches(request.headers.get('If-None-Match'), etag):
                return web.Response(status=304, headers=headers)
            age_b = ('null' if snap['age'] is None else str(snap['age'])).encode('ascii')
            body = b'{"age":' + age_b + b',' + core_bytes[1:]
            return web.Response(body=body, content_type='application/json', charset='utf-8', headers=headers)

        srv_lat_memo = {}

        async def server_latency(request):
            self._runtime_override()
            if self._source() == 'kuma':
                raise web.HTTPNotFound()
            raw_id = request.query.get('id') or ''
            try:
                sid = int(raw_id)
            except (TypeError, ValueError):
                return web.json_response({'ok': False, 'error': 'invalid id'}, status=400, headers={'Cache-Control': 'no-store'})
            self._reload_servers_config()
            if sid not in self._known_id_set():
                return web.json_response({'ok': False, 'error': 'unknown server'}, status=404, headers={'Cache-Control': 'no-store'})
            self.touch()
            res = await self.fetch_server_latency(sid)
            if not res:
                return web.json_response({'ok': False, 'server_id': sid}, headers={'Cache-Control': 'no-store'})
            lkey = (getattr(self, '_host_gen', 0), res.get('updated_at'), res.get('at'))
            hit = srv_lat_memo.get(sid)
            if hit is not None and hit[0] == lkey:
                raw_b, etag = hit[1], hit[2]
            else:
                payload = {
                    'ok': True,
                    'server_id': sid,
                    'updated_at': res['updated_at'],
                    'unicom': res['unicom'],
                    'others': res['others'],
                    'carriers': res['carriers'],
                }
                raw_b = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                etag = f'"sl-{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
                if len(srv_lat_memo) >= 32 and sid not in srv_lat_memo:
                    srv_lat_memo.clear()
                srv_lat_memo[sid] = (lkey, raw_b, etag)
            hdrs = {'Cache-Control': 'no-store', 'ETag': etag}
            if etag_matches(request.headers.get('If-None-Match'), etag):
                return web.Response(status=304, headers=hdrs)
            return web.Response(body=raw_b, content_type='application/json', charset='utf-8', headers=hdrs)

        async def badge_preflight(request):
            headers = {'Cache-Control': 'no-store'}
            origin = request.headers.get('Origin')
            if origin in _LOOPBACK_ORIGINS:
                headers['Access-Control-Allow-Origin'] = origin
                headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
                headers['Access-Control-Allow-Headers'] = 'If-None-Match, Content-Type'
                headers['Access-Control-Expose-Headers'] = 'ETag'
                headers['Access-Control-Max-Age'] = '600'
                headers['Vary'] = 'Origin'
            return web.Response(status=204, headers=headers)

        async def badge(request):
            b_obj = self.compute_badge()
            memo = getattr(self, '_badge_http_memo', None)
            if memo is not None and memo[0] == b_obj:
                _, body_b, etag = memo
            else:
                body_b = json.dumps(b_obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                etag = f'"{hashlib.blake2b(body_b, digest_size=8).hexdigest()}"'
                self._badge_http_memo = (dict(b_obj), body_b, etag)
            headers = {'Cache-Control': 'no-store', 'ETag': etag}
            origin = request.headers.get('Origin')
            if origin in _LOOPBACK_ORIGINS:
                headers['Access-Control-Allow-Origin'] = origin
                headers['Access-Control-Expose-Headers'] = 'ETag'
                headers['Vary'] = 'Origin'
            if etag_matches(request.headers.get('If-None-Match'), etag):
                return web.Response(status=304, headers=headers)
            return web.Response(body=body_b, content_type='application/json', charset='utf-8', headers=headers)

        async def voice_summary(request):
            if request.headers.get('Origin') is not None or request.headers.get('Sec-Fetch-Mode') is not None:
                raise web.HTTPForbidden()
            q = str(request.query.get('query') or '')[:80]
            focus = str(request.query.get('focus') or '')[:24]
            want_open = str(request.query.get('open_ui') or '').strip().lower() in ('1', 'true', 'yes')
            lease_arg = None if want_open else VOICE_VIEW_LEASE
            snap = await self._wake_and_snapshot(wait_s=max(FIRST_DATA_WAIT, VOICE_DATA_WAIT), lease=lease_arg)
            q_low = (q + ' ' + focus).lower()
            cmp_mode = _detect_compare_mode(q_low, focus)
            if cmp_mode in ('lat_low', 'lat_high') and self._can_fetch_server_service():
                missing_sids = [
                    s['id'] for s in (snap.get('servers') or [])
                    if isinstance(s.get('id'), int) and s.get('alive') is True and str(s['id']) not in snap.get('isp_map', {})
                ]
                if missing_sids:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(
                            asyncio.gather(*(self.fetch_server_latency(sid) for sid in missing_sids), return_exceptions=True),
                            timeout=2.4,
                        )
                        await self._warm_local_links_async()
                        snap = self.snapshot()
            else:
                matched = _match_server_by_query(snap.get('servers') or [], q_low, _main_id(snap))
                if matched and isinstance(matched.get('id'), int) and str(matched['id']) not in snap.get('isp_map', {}):
                    if self._can_fetch_server_service():
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(self.fetch_server_latency(matched['id']), timeout=1.5)
                            await self._warm_local_links_async()
                            snap = self.snapshot()
            if self._source() != 'nezha':
                snap = dict(snap, monitor_source=self._source())
            ui_cmd = ''
            if want_open:
                ui_cmd = resolve_voice_ui_cmd(snap, query=q, focus=focus)
                self._open_ui_cmd = ui_cmd
                self._open_ui_mono = time.monotonic()
                self.open_ui_seq += 1
            if self._source() == 'kuma' or (self._source() == 'both' and _is_kuma_voice_query(q_low)):
                view = self._kuma.view() if self._kuma else None
                if not view or view['stale'] or not view['updated']:
                    txt = '服务监控暂时没有最新数据。'
                else:
                    rows = view['rows']
                    failed = [r['name'] for r in rows if r['status'] == 0]
                    online = sum(r['status'] == 1 for r in rows)
                    txt = f'共监控 {len(rows)} 项服务，{online} 项正常。'
                    if failed:
                        txt += f"{len(failed)} 项异常，包括" + '、'.join(failed[:3]) + '。'
            else:
                txt = build_voice_summary(snap, query=q, focus=focus)
                if self._source() == 'both' and self._kuma and not focus and _match_server_by_query(snap.get('servers') or [], q_low, _main_id(snap)) is None:
                    kv = self._kuma.view()
                    if kv and kv.get('updated') and not kv.get('stale'):
                        k_failed = [r['name'] for r in kv.get('rows') or () if isinstance(r, dict) and r.get('status') == 0]
                        if k_failed:
                            txt += f"另外服务监控有 {len(k_failed)} 项异常（{'、'.join(k_failed[:3])}）。"
            return web.json_response(
                {'ok': True, 'text': txt, 'connected': snap['connected'], 'open_ui': want_open, 'open_ui_cmd': ui_cmd},
                headers={'Cache-Control': 'no-store'},
            )

        async def health(_):
            self._runtime_override()
            age = time.monotonic() - self.received_at if self.received_at is not None else None
            fresh = bool(self.connected and age is not None and age < 20)
            src = self._source()
            out = {
                'ok': True, 'connected': fresh, 'servers': len(self.servers),
                'viewer': self.viewed_recently(), 'configured': self._has_configured_nezha(),
                'age': None if age is None else round(age),
                'error': self._last_upstream_err if not fresh else '',
                'reason': upstream_reason(self._last_upstream_err) if not fresh else '',
                'monitor_source': src,
            }
            if src != 'nezha':
                feed = self._kuma
                kv = feed.view() if feed else None
                out.update({
                    'kuma_configured': bool(feed is not None),
                    'kuma_total': len(feed.rows) if feed else 0,
                    'kuma_down': int(feed.down) if feed else 0,
                    'kuma_stale': bool(kv['stale']) if kv else True,
                    'kuma_error': str(kv.get('error') or '') if kv else '',
                })
            # connected=false with viewer=false is the normal idle state, not a fault
            return web.json_response(out)

        async def display_state(_):
            return web.json_response(self.display.snapshot(), headers={'Cache-Control': 'no-store'})

        async def display_change(request):
            # Only the local screen/forwarded preview can write display preferences.
            # No CORS: a different site cannot submit JSON to this loopback API.
            try:
                req_url_host = request.url.host
                req_host = request.host
            except ValueError:
                raise web.HTTPForbidden()
            if req_url_host not in ('127.0.0.1', 'localhost') or request.headers.get('Origin') != f'{request.scheme}://{req_host}':
                raise web.HTTPForbidden()
            if request.content_type != 'application/json':
                raise web.HTTPUnsupportedMediaType()
            try:
                body = await request.json()
                value = (await self.display.preview(body) if request.path.endswith('/preview')
                         else await self.display.change(body))
                return web.json_response(dict(ok=True, **value), headers={'Cache-Control': 'no-store'})
            except (ValueError, TypeError):
                return web.json_response({'ok': False, 'error': '设置无效或传感器暂不可用，请重试'}, status=400, headers={'Cache-Control': 'no-store'})
            except (RuntimeError, OSError, aiohttp.ClientError, asyncio.TimeoutError):
                return web.json_response({'ok': False, 'error': '亮度没有保存，请重试'}, status=503, headers={'Cache-Control': 'no-store'})

        async def lifecycle(_app):
            loop = asyncio.get_running_loop()
            self.traffic_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=6.5, sock_connect=3.5), trust_env=False, **_conn_kw(8))
            self._in_service = True
            self._started_mono = time.monotonic()
            self._override_checked = 0.0
            self._runtime_override()
            task = asyncio.create_task(self.consume())
            probe_task = asyncio.create_task(self._idle_probe_loop())
            self._idle_probe_task = probe_task
            def _trim_mon_heap():
                with contextlib.suppress(Exception):
                    import ctypes, gc
                    gc.collect()
                    ctypes.CDLL('libc.so.6').malloc_trim(0)
            loop.call_later(1.5, _trim_mon_heap)
            try:
                yield
            finally:
                self._in_service = False
                kuma_task = self._kuma.task if self._kuma else None
                self._kuma = None
                for bg in (kuma_task, task, probe_task, self._warm_task, self._traffic_task):
                    if bg is not None and not bg.done():
                        bg.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await bg
                self._idle_probe_task = None
                self._warm_task = None
                self._traffic_task = None
                if getattr(self, '_pending_catalog_bytes', None) is not None:
                    self._write_catalog_bytes(self._pending_catalog_bytes)
                    self._pending_catalog_bytes = None
                if getattr(self, '_pending_events_flush', False):
                    self._pending_events_flush = False
                    self._save_events()
                if self._ledger_dirty or getattr(self, '_pending_ledger_flush', False):
                    self._pending_ledger_flush = False
                    self._save_traffic_ledger()
                if self.traffic_session and not self.traffic_session.closed:
                    await self.traffic_session.close()
                self.traffic_session = None
                close_disp = getattr(self.display, 'close', None)
                if callable(close_disp):
                    await close_disp()

        app.cleanup_ctx.append(lifecycle)
        app.router.add_get('/', index)
        app.router.add_get('/api/state', state)
        app.router.add_get('/api/kuma', kuma_data)
        app.router.add_get('/api/server_latency', server_latency)
        app.router.add_get('/api/badge', badge)
        app.router.add_route('OPTIONS', '/api/badge', badge_preflight)
        app.router.add_get('/api/voice_summary', voice_summary)
        app.router.add_get('/api/health', health)
        app.router.add_get('/api/display', display_state)
        app.router.add_post('/api/display', display_change)
        app.router.add_post('/api/display/preview', display_change)
        async def servers_catalog(request):
            self._reload_servers_config()
            cached = getattr(self, '_servers_catalog_http_cache', None)
            if cached is not None and cached[0] is self.seed:
                _, body, etag = cached
            else:
                body = json.dumps(self.seed, ensure_ascii=False).encode('utf-8')
                etag = f'"{hashlib.blake2b(body, digest_size=8).hexdigest()}"'
                self._servers_catalog_http_cache = (self.seed, body, etag)
            hdrs = {'Cache-Control': 'no-cache', 'ETag': etag}
            if etag_matches(request.headers.get('If-None-Match'), etag):
                return web.Response(status=304, headers=hdrs)
            return web.Response(body=body, content_type='application/json', charset='utf-8', headers=hdrs)

        app.router.add_get('/assets/home_overlay.js', _static_file('home_overlay.js', 'application/javascript'))
        app.router.add_get('/assets/servers.json', servers_catalog)
        app.router.add_get('/assets/traffic.json', _static_file('traffic.json', 'application/json'))

        async def static_no_cache(request, response):
            response.headers.setdefault('X-Content-Type-Options', 'nosniff')
            if response.status == 304:
                response.headers['Content-Length'] = '0'
            if request.path.startswith('/assets/'):
                response.headers.setdefault('Cache-Control', 'no-cache')

        app.on_response_prepare.append(static_no_cache)
        app.router.add_static('/assets/', self.assets, follow_symlinks=False)
        return app


if __name__ == '__main__':
    os.umask(0o077)
    with contextlib.suppress(ValueError, OSError):
        threading.stack_size(1048576)
    p = argparse.ArgumentParser()
    p.add_argument('--assets', default='/usr/local/share/thinksmart-monitor')
    p.add_argument('--port', type=int, default=8092)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s monitor: %(message)s')
    mon = Monitor(args.assets)
    with contextlib.suppress(OSError):
        md = mon.display.mode
        if md.parent.exists() and not md.parent.is_symlink() and md.parent.stat().st_uid == os.getuid() \
                and not md.parent.stat().st_mode & 0o1000:   # 公用目录（粘滞位）不收紧
            os.chmod(md.parent, 0o700)
        if md.exists() and not md.is_symlink() and md.stat().st_uid == os.getuid():
            os.chmod(md, 0o600)
    web.run_app(mon.app(), host='127.0.0.1', port=args.port, access_log=None)
