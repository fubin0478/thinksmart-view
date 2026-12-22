"""Read-only Uptime Kuma adapter. Never return credentials or monitored URLs to the UI."""
from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import ipaddress
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path

import aiohttp
from yarl import URL

LIMIT = 128
WEEK = 7 * 24 * 60
MAX_BYTES = 4 * 1024 * 1024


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
    raw = str(data.get('url') or '').strip().rstrip('/')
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
    secret = str(data.get('key') or '').strip()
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
    return dict(id=uid, name=' '.join(str(name or '未命名服务').split())[:80],
                status=state, ping=_num(ping) if state == 1 else None,
                cert=_num(cert, -100000, 100000), day=_num(day, 0, 1),
                week=_num(week, 0, 1), beats=beats)


def parse_public(meta, data):
    if not isinstance(meta, dict) or not isinstance(data, dict):
        raise KumaError('状态页格式不正确')
    groups, beats = meta.get('publicGroupList'), data.get('heartbeatList')
    ratios = data.get('uptimeList') or {}
    if not isinstance(groups, list) or not isinstance(beats, dict) or not isinstance(ratios, dict):
        raise KumaError('未读到状态页分组或心跳')
    rows = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        for m in group.get('monitorList') or []:
            if not isinstance(m, dict) or not str(m.get('id')).isdigit():
                continue
            uid = str(m['id'])
            points = [b for b in (beats.get(uid) or [])[-36:] if isinstance(b, dict)]
            last = points[-1] if points else {}
            rows[uid] = _row(uid, m.get('name'), _status(last.get('status')), last.get('ping'),
                             m.get('certExpiryDaysRemaining'), ratios.get(uid+'_24'),
                             ratios.get(uid+'_168'), ''.join(str(_status(b.get('status'))) for b in points))
    return list(rows.values())


_METRIC = re.compile(r'^(monitor_status|monitor_response_time|monitor_cert_days_remaining|monitor_uptime_ratio)\{(.*)\}\s+(\S+)')
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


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
        row = rows.setdefault(uid, {'name': fields.get('monitor_name')})
        if metric == 'monitor_uptime_ratio':
            row[fields.get('window', '')] = value
        else:
            row[metric] = value
    return [_row(uid, r['name'], _status(r['monitor_status']), r.get('monitor_response_time'),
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


async def fetch(cfg):
    cfg = configure(cfg)
    base = cfg['url']
    try:
        async with asyncio.timeout(12), aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(resolver=_Resolver()), trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(), timeout=aiohttp.ClientTimeout(total=8)) as session:
            if cfg['kind'] == 'public':
                root, slug = base.rsplit('/status/', 1)
                api = root + '/api/status-page/'
                meta = await _read(session, api + slug)
                heart = await _read(session, api + 'heartbeat/' + slug)
                rows = await asyncio.to_thread(lambda: parse_public(json.loads(meta), json.loads(heart)))
            else:
                raw = await _read(session, base + '/metrics', cfg['key'])
                rows = await asyncio.to_thread(parse_metrics, raw)
        if not rows:
            raise KumaError('未找到监控项，请检查接入方式及状态页分组')
        if len(rows) > LIMIT:
            raise KumaError(f'监控项超过 {LIMIT} 个，请用状态页分组后接入')
        return rows
    except KumaError:
        raise
    except (TimeoutError, aiohttp.ClientError, OSError):
        raise KumaError('连接失败，请检查网络、地址和 HTTPS 证书') from None
    except (TypeError, ValueError, AttributeError, KeyError, RecursionError):
        raise KumaError('返回内容不是有效的 Kuma 数据') from None


def _load(path, identity):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
            return {}
        with gzip.open(path, 'rb') as fh:
            obj = json.loads(fh.read(MAX_BYTES))
        if obj['source'] == identity and isinstance(obj['samples'], dict):
            return obj['samples']
    except (OSError, ValueError, KeyError, TypeError, EOFError, RecursionError):
        pass
    return {}


def _save(path, identity, samples):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            tmp = out.name
            data = json.dumps(dict(source=identity, samples=samples)).encode()
            out.write(gzip.compress(data, compresslevel=1))
        os.replace(tmp, path)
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
        self.task = None

    def record(self, rows, now):
        minute = int(now // 60)
        samples, down, up = {}, [], []
        for row in rows:
            uid = row['id']
            old = self.samples.get(uid)
            history = ''
            if (isinstance(old, list) and len(old) == 2 and type(old[0]) is int
                    and isinstance(old[1], str) and 0 <= minute-old[0] < WEEK):
                gap = minute-old[0]
                history = (old[1] + '-'*(gap-1)) if gap else old[1][:-1]
            state = str(row['status'])
            previous = history[-15:].rstrip('234-')[-1:]
            if previous == '0' and state == '1':
                up.append(row['name'])
            elif previous == '1' and state == '0':
                down.append(row['name'])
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
        if down or up:
            def describe(names, label):
                return names[0] + (f'等 {len(names)} 项' if len(names) > 1 else '') + label
            self.notice = ' · '.join(describe(names, suffix) for names, suffix in
                                     ((down, '异常'), (up, '已恢复')) if names)
            self.notice_until = now + 180
        self.down = sum(r['status'] == 0 for r in rows)
        self.samples, self.rows, self.updated, self.error = samples, rows, now, ''

    def view(self):
        now = time.time()
        stale = bool(self.error or self.updated and now-self.updated > 150)
        return dict(rows=self.rows, updated=self.updated, stale=stale, error=self.error,
                    notice=self.notice if not stale and now < self.notice_until else '')

    async def run(self, reload_config):
        try:
            self.samples = await asyncio.to_thread(_load, self.path, self.identity)
        except Exception:
            self.samples = {}
        saved = 0
        failures = 0
        while True:
            reload_config()
            started = time.monotonic()
            try:
                rows = await fetch(self.cfg)
                self.record(rows, int(time.time()))
                failures = 0
            except Exception as exc:
                self.error = str(exc) if isinstance(exc, KumaError) else 'Kuma 同步失败'
                failures += 1
            self.rev += 1
            if not failures and (not saved or started - saved >= 900):
                try:
                    await asyncio.to_thread(_save, self.path, self.identity, self.samples)
                except OSError:
                    pass
                saved = started
            interval = 60 if failures == 0 else (30, 60, 120, 300)[min(failures - 1, 3)]
            await asyncio.sleep(max(1, interval - (time.monotonic() - started)))
