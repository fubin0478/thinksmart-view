"""Read-only Uptime Kuma adapter. Never return credentials or monitored URLs to the UI."""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import gzip
import hashlib
import ipaddress
import json
import math
import os
import re
import ssl
import stat
import tempfile
import time
from pathlib import Path

import aiohttp
from yarl import URL

LIMIT = 128
WEEK = 7 * 24 * 60
MAX_BYTES = 4 * 1024 * 1024
_ORIG_CLIENT_SESSION = aiohttp.ClientSession
_SHARED_SSL_CTX = None


def _get_ssl_ctx():
    global _SHARED_SSL_CTX
    if _SHARED_SSL_CTX is None:
        _SHARED_SSL_CTX = ssl.create_default_context()
    return _SHARED_SSL_CTX


def _connector():
    if aiohttp.ClientSession is not _ORIG_CLIENT_SESSION:
        return aiohttp.TCPConnector(resolver=_Resolver())
    return aiohttp.TCPConnector(
        resolver=_Resolver(),
        ssl=_get_ssl_ctx(),
        limit=4,
        ttl_dns_cache=300,
        keepalive_timeout=15.0,
    )


class KumaError(ValueError):
    """Only fixed, user-facing messages; no URL, labels or server response."""


def _safe_ip(addr):
    ip = ipaddress.ip_address(addr)
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        raise KumaError('请使用其他主机上的 Kuma 地址')
    return addr


class _Resolver(aiohttp.resolver.ThreadedResolver):
    async def resolve(self, *args, **kwargs):
        results = await super().resolve(*args, **kwargs)
        for entry in results:
            _safe_ip(entry['host'])
        return results


def configure(data, old=None):
    """Normalise one source. A stored key may only be reused at the same endpoint."""
    kind = data.get('kind')
    if not isinstance(data.get('url'), str):
        raise KumaError('请填写 Uptime Kuma 地址')
    raw = data['url'].strip().rstrip('/')
    if kind not in ('public', 'metrics') or not raw or len(raw) > 512:
        raise KumaError('请填写 Uptime Kuma 地址并选择接入方式')
    if re.search(r'[\s\\?#%\x00-\x1f]', raw) or '..' in raw.split('/'):
        raise KumaError('请填写不含参数的完整地址')
    try:
        url = URL(raw)
        host = url.raw_host or ''
        if (url.scheme not in ('http', 'https') or not host or url.user is not None
                or url.password is not None or not url.port or not re.fullmatch(r'[\w.:-]+', host, re.ASCII)):
            raise ValueError()
    except (ValueError, UnicodeError):
        raise KumaError('请填写以 https:// 或 http:// 开头的完整地址') from None
    if host.rstrip('.').split('.')[-1] == 'localhost':
        raise KumaError('不能连接本机地址')
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if re.fullmatch(r'(?:0x[\da-f]+|\d+)', host.rstrip('.').split('.')[-1], re.I):
            raise KumaError('请使用标准 IP 地址')
    else:
        _safe_ip(ip)
    clean = str(url).rstrip('/')
    if kind == 'public':
        if not re.search(r'/status/[a-zA-Z0-9_-]+$', clean):
            raise KumaError('请填写公开状态页完整地址，末尾为 /status/页面标识')
        return {'kind': kind, 'url': clean}
    if url.scheme != 'https':
        raise KumaError('使用 API Key 时需要 HTTPS，内网 HTTP 可用公开状态页')
    if re.search(r'/status/[^/]+$', clean):
        raise KumaError('请使用 Kuma 站点地址，删除末尾的 /status/页面标识')
    clean = clean.removesuffix('/metrics').rstrip('/')
    supplied = data.get('key')
    if supplied is not None and not isinstance(supplied, str):
        raise KumaError('API Key 格式不正确')
    secret = (supplied or '').strip()
    if not secret and isinstance(old, dict) and old.get('kind') == kind and old.get('url') == clean:
        secret = old.get('key') or ''
    if not isinstance(secret, str) or not re.fullmatch(r'[!-~]{1,512}', secret):
        raise KumaError('请填写 Kuma API Key，地址变更后需重新填写')
    return {'kind': kind, 'url': clean, 'key': secret}


def _num(value, low=0, high=10**9):
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
        return v if math.isfinite(v) and low <= v <= high else None
    except (TypeError, ValueError, OverflowError):
        return None


def _status(value):
    s = _num(value)
    return int(s) if s in (0, 1, 2, 3) else 4


def _row(uid, name, state, ping, cert, day, week, beats=''):
    title = name if isinstance(name, str) else ''
    title = ' '.join(title[:256].split())[:80].encode('utf-8', 'replace').decode()
    return dict(id=uid, name=title or '未命名服务',
                status=state, ping=_num(ping) if state == 1 else None,
                cert=_num(cert, -100000, 100000), day=_num(day, 0, 1),
                week=_num(week, 0, 1), beats=beats)


def _expired(points, now):
    # Kuma sends UTC timestamps but no public monitor interval. Only infer
    # staleness from a measured cadence, allowing for the heartbeat page cache.
    if len(points) < 2:
        return False
    times = []
    for point in points[-6:]:
        try:
            stamp = dt.datetime.fromisoformat(str(point['time']).replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=dt.timezone.utc)
            times.append(stamp.timestamp())
        except (KeyError, ValueError, TypeError, OSError, OverflowError):
            return False
    interval = max(b-a for a, b in zip(times, times[1:]))
    return interval > 0 and now - times[-1] > max(300, interval*3 + 90)


def _check_count(rows):
    if len(rows) > LIMIT:
        raise KumaError(f'监控项超过 {LIMIT} 个，请用状态页分组后接入')


def parse_public(meta, data):
    if not isinstance(meta, dict) or not isinstance(data, dict):
        raise KumaError('状态页格式不正确')
    groups, beats = meta.get('publicGroupList'), data.get('heartbeatList')
    ratios = data.get('uptimeList') or {}
    if not isinstance(groups, list) or not isinstance(beats, dict) or not isinstance(ratios, dict):
        raise KumaError('未读到状态页分组或心跳')
    rows = {}
    now = time.time()
    last_only = bool((meta.get('config') or {}).get('showOnlyLastHeartbeat'))
    for group in groups:
        if not isinstance(group, dict):
            continue
        for m in group.get('monitorList') or []:
            if not isinstance(m, dict) or not re.fullmatch(r'[0-9]{1,18}', str(m.get('id'))):
                continue
            uid = str(m['id'])
            if uid in rows:
                continue
            values = beats.get(uid)
            points = [b for b in values[-36:] if isinstance(b, dict)] if isinstance(values, list) else []
            last = points[-1] if points else {}
            state = 4 if _expired(points, now) else _status(last.get('status'))
            visible = points[-1:] if last_only else points
            rows[uid] = _row(uid, m.get('name'), state, last.get('ping'),
                             m.get('certExpiryDaysRemaining'), ratios.get(uid+'_24'),
                             ratios.get(uid+'_168'), ''.join(str(_status(b.get('status'))) for b in visible))
            _check_count(rows)
    return list(rows.values())


_METRIC = re.compile(r'^(monitor_status|monitor_response_time|monitor_cert_days_remaining|monitor_uptime_ratio)\{(.*)\}\s+(\S+)')
_LABEL = re.compile(r'(?:^|,)\s*(\w+)="((?:[^"\\]|\\.)*)"')


def parse_metrics(raw):
    rows = {}
    for line in raw.splitlines():
        hit = _METRIC.match(line)
        if not hit:
            continue
        metric, labels, value = hit.groups()
        fields = {k: re.sub(r'\\(["\\n])', lambda m: ' ' if m[1] == 'n' else m[1], v)
                  for k, v in _LABEL.findall(labels)}
        # Older Kuma versions have no monitor_id. Keep like-named targets distinct.
        uid = fields.get('monitor_id')
        if not uid or not re.fullmatch(r'\d{1,18}', uid):
            identity = [fields.get(k, '') for k in ('monitor_name', 'monitor_type', 'monitor_url',
                                                       'monitor_hostname', 'monitor_port')]
            uid = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:20]
        row = rows.setdefault(uid, {})
        _check_count(rows)
        if fields.get('monitor_name'):
            row['name'] = fields['monitor_name']
        if metric == 'monitor_uptime_ratio':
            window = fields.get('window')
            if window in ('1d', '24h', '7d', '168h'):
                row[window] = value
        else:
            row[metric] = value
    return [_row(uid, r.get('name'), _status(r['monitor_status']), r.get('monitor_response_time'),
                 r.get('monitor_cert_days_remaining'), r.get('1d', r.get('24h')), r.get('7d', r.get('168h')))
            for uid, r in rows.items() if 'monitor_status' in r]


async def _read(session, url, key=None):
    headers = {}
    if key:
        encoded = base64.b64encode((':' + key).encode('ascii')).decode('ascii')
        headers['Authorization'] = 'Basic ' + encoded
    async with session.get(url, headers=headers, allow_redirects=False) as resp:
        if resp.status in (401, 403):
            raise KumaError('无权访问，请检查 API Key 或状态页权限')
        if resp.status != 200:
            raise KumaError(f'Kuma 返回 HTTP {resp.status}，请核对最终地址')
        buf = bytearray()
        async for chunk in resp.content.iter_chunked(32768):
            buf.extend(chunk)
            if len(buf) > MAX_BYTES:
                raise KumaError('Kuma 数据过大，请使用较小的状态页')
        return buf.decode('utf-8')


async def fetch(cfg, session=None):
    cfg = configure(cfg)
    base = cfg['url']
    own_session = session is None or getattr(session, 'closed', False)
    try:
        async with asyncio.timeout(12):
            if own_session:
                cm = aiohttp.ClientSession(
                    connector=_connector(), trust_env=False,
                    cookie_jar=aiohttp.DummyCookieJar(), timeout=aiohttp.ClientTimeout(total=8))
            else:
                from contextlib import nullcontext
                cm = nullcontext(session)
            async with cm as sess:
                if cfg['kind'] == 'public':
                    root, slug = base.rsplit('/status/', 1)
                    api = root + '/api/status-page/'
                    meta_raw = await _read(sess, api + slug)
                    meta_obj = await asyncio.to_thread(json.loads, meta_raw)
                    del meta_raw
                    heart_raw = await _read(sess, api + 'heartbeat/' + slug)
                    heart_obj = await asyncio.to_thread(json.loads, heart_raw)
                    del heart_raw
                    rows = await asyncio.to_thread(parse_public, meta_obj, heart_obj)
                    del meta_obj, heart_obj
                else:
                    raw = await _read(sess, base + '/metrics', cfg['key'])
                    rows = await asyncio.to_thread(parse_metrics, raw)
                    del raw
        if not rows:
            raise KumaError('未找到监控项，请检查接入方式及状态页分组')
        return rows
    except KumaError:
        raise
    except (TimeoutError, aiohttp.ClientError, OSError):
        raise KumaError('连接失败，请检查网络、地址和 HTTPS 证书') from None
    except (TypeError, ValueError, AttributeError, KeyError, RecursionError):
        raise KumaError('返回内容不是有效的 Kuma 数据') from None


def _load(path, identity):
    fd = None
    try:
        p = Path(path)
        if p.parent.is_symlink() or p.is_symlink():
            return {}
        fd = os.open(p, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES:
            return {}
        with os.fdopen(fd, 'rb') as raw_fh:
            fd = None
            with gzip.GzipFile(fileobj=raw_fh, mode='rb') as fh:
                blob = fh.read(MAX_BYTES + 1)
        if len(blob) > MAX_BYTES:
            return {}
        obj = json.loads(blob)
        if isinstance(obj, dict) and obj.get('source') == identity and isinstance(obj.get('samples'), dict):
            return obj['samples']
    except (OSError, ValueError, KeyError, TypeError, EOFError, RecursionError):
        pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    return {}


def _save(path, identity, samples):
    p = Path(path)
    if p.parent.is_symlink() or p.is_symlink():
        raise OSError('Refusing symlink Kuma history path')
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as out:
            tmp = out.name
            try:
                os.fchmod(out.fileno(), 0o600)
            except (AttributeError, OSError):
                pass
            data = json.dumps(dict(source=identity, samples=samples), separators=(',', ':')).encode()
            out.write(gzip.compress(data, compresslevel=1))
            out.flush()
            os.fsync(out.fileno())
        if p.is_symlink():
            raise OSError('Refusing symlink Kuma history path')
        os.replace(tmp, p)
        tmp = None
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)


class Feed:
    """One shared background poll per enabled device, independent of browser count."""
    def __init__(self, cfg, path):
        self.cfg = cfg
        self.path = path
        self.identity = hashlib.sha256(json.dumps([cfg.get('kind'), cfg.get('url')]).encode()).hexdigest()
        self.samples = {}
        self.rev = 0
        self.rows = []
        self.down = 0
        self.error = ''
        self.updated = 0
        self.notice = ''
        self.notice_until = 0
        self._transitions = {}
        self._notice_states = {}
        self.recovered = False
        self.uncertain = True
        self.task = None

    def record(self, rows, now, *, sample_minute=None):
        minute = int(now // 60) if sample_minute is None else sample_minute
        samples, down, up, states = {}, [], [], {}
        for row in rows:
            uid = row['id']
            old = self.samples.get(uid)
            history = ''
            if (isinstance(old, list) and len(old) == 2 and type(old[0]) is int
                    and isinstance(old[1], str) and 0 <= minute-old[0] < WEEK):
                gap = minute-old[0]
                history = (old[1] + '-'*(gap-1)) if gap else old[1][:-1]
            state = str(row['status'])
            states[uid] = state
            # A second reading can land in the same minute. Replace the minute
            # for statistics but compare alerts against the last actual reading.
            previous = history[-15:].rstrip('234-')[-1:]
            transition = self._transitions.get(uid)
            if transition and 0 <= minute-transition[0] <= 15:
                previous = transition[1]
            if state in ('0', '1'):
                self._transitions[uid] = (minute, state)
            if previous == '0' and state == '1':
                up.append(uid)
            elif previous == '1' and state == '0':
                down.append(uid)
            history = (history + state)[-WEEK:]
            samples[uid] = [minute, history]
            if not row['beats']:
                row['beats'] = history[-36:]
            for field, span in (('day', 1440), ('week', WEEK)):
                if row[field] is None:
                    segment = history[-span:]
                    good = segment.count('1')
                    count = good + segment.count('0')
                    row[field+'_samples'] = count
                    row[field] = good/count if count else None
        # A missing metric does not invalidate the previous week's observations.
        # Keep bounded history, but never expose removed services or count gaps.
        for uid, old in self.samples.items():
            if len(samples) >= LIMIT:
                break
            if (uid not in samples and isinstance(old, list) and len(old) == 2
                    and type(old[0]) is int and 0 <= minute-old[0] < WEEK
                    and isinstance(old[1], str) and len(old[1]) <= WEEK):
                samples[uid] = old
        self._transitions = {k: v for k, v in self._transitions.items() if k in samples}
        if down or up:
            titles = {r['id']: r['name'] for r in rows}
            def describe(ids, label):
                return titles[ids[0]] + (f'等 {len(ids)} 项' if len(ids) > 1 else '') + label
            self.notice = ' · '.join(describe(ids, suffix) for ids, suffix in
                                     ((down, '异常'), (up, '已恢复')) if ids)
            self._notice_states = {uid: states[uid] for uid in down + up}
            self.notice_until = now + 180
        elif any(states.get(k) != v for k, v in self._notice_states.items()):
            self.notice = ''
            self._notice_states.clear()
        self.down = sum(r['status'] == 0 for r in rows)
        self.uncertain = not rows or any(r['status'] not in (0, 1) for r in rows)
        self.recovered = bool(self._notice_states and '1' in self._notice_states.values())
        self.samples, self.rows, self.updated, self.error = samples, rows, now, ''

    def view(self):
        now = time.time()
        stale = bool(self.error or self.updated and not -5 <= now-self.updated <= 150)
        return dict(rows=self.rows, updated=self.updated, stale=stale, error=self.error,
                    notice=self.notice if not stale and now < self.notice_until else '')

    async def run(self, reload_config):
        try:
            self.samples = await asyncio.to_thread(_load, self.path, self.identity)
        except Exception:
            self.samples = {}
        saved = 0.0
        dirty = False
        failures = 0
        use_shared = (
            getattr(fetch, '__module__', '') == __name__
            and getattr(fetch, '__name__', '') == 'fetch'
            and aiohttp.ClientSession is _ORIG_CLIENT_SESSION
        )
        shared_session = None
        if use_shared:
            shared_session = aiohttp.ClientSession(
                connector=_connector(), trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(), timeout=aiohttp.ClientTimeout(total=8))
        try:
            while True:
                reload_config()
                started = time.monotonic()
                try:
                    # Attribute a reading to its scheduled minute, not the moment
                    # a variable network delay happens to end.
                    minute = int(time.time() // 60)
                    rows = await (fetch(self.cfg, session=shared_session) if shared_session is not None else fetch(self.cfg))
                    self.record(rows, int(time.time()), sample_minute=minute)
                    failures = 0
                    dirty = True
                except Exception as exc:
                    self.error = str(exc) if isinstance(exc, KumaError) else 'Kuma 同步失败'
                    failures += 1
                self.rev += 1
                if not failures and dirty and (not saved or started - saved >= 900):
                    try:
                        await asyncio.to_thread(_save, self.path, self.identity, self.samples)
                        dirty = False
                    except OSError:
                        pass
                    saved = started
                interval = 60 if failures == 0 else (30, 60, 120, 300)[min(failures - 1, 3)]
                await asyncio.sleep(max(1, interval - (time.monotonic() - started)))
        finally:
            if dirty and self.path is not None and self.samples:
                try:
                    _save(self.path, self.identity, self.samples)
                except OSError:
                    pass
            if shared_session is not None and not shared_session.closed:
                try:
                    await shared_session.close()
                except Exception:
                    pass
