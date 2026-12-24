#!/usr/bin/env python3
"""Server Monitor (Nezha + Uptime Kuma + Both) deep audit regression suite (2026-12-24).

Covers fixes and optimizations across:
- device/system/bin/thinksmart_kuma.py
- device/monitor/thinksmart-monitor.py
- device/configs/systemd-system/thinksmart-monitor.service
- device/admin/thinksmart-admin.py
- device/admin/web/index.html
- device/monitor/web/index.html
- device/monitor/web/home_overlay.js
- device/home/web/index.html
- device/xiaozhi-client/thinksmart_client/muse_proactive.py
- device/system/bin/thinksmart_muse_ops.py
- device/xiaozhi-client/thinksmart_client/muse_hook_handlers.py
- device/xiaozhi-client/thinksmart_client/bridge.py
- device/xiaozhi-client/thinksmart_client/web.py
- device/system/bin/thinksmart_plugins.py
- device/configs/etc/musegadget/commands.d/thinksmart.monitor.nodes.json
"""

from __future__ import annotations

import asyncio
import gzip
import importlib.util
import json
import os
import pathlib
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from urllib.parse import urlsplit, urlunsplit

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEV = ROOT / 'device'
SYS_BIN = DEV / 'system' / 'bin'
MONITOR_DIR = DEV / 'monitor'
CLIENT_DIR = DEV / 'xiaozhi-client'

KUMA_PY = SYS_BIN / 'thinksmart_kuma.py'
MONITOR_PY = MONITOR_DIR / 'thinksmart-monitor.py'
MONITOR_SVC = DEV / 'configs' / 'systemd-system' / 'thinksmart-monitor.service'
ADMIN_PY = DEV / 'admin' / 'thinksmart-admin.py'
ADMIN_HTML = DEV / 'admin' / 'web' / 'index.html'
MONITOR_HTML = MONITOR_DIR / 'web' / 'index.html'
OVERLAY_JS = MONITOR_DIR / 'web' / 'home_overlay.js'
HOME_HTML = DEV / 'home' / 'web' / 'index.html'
PROACTIVE_PY = CLIENT_DIR / 'thinksmart_client' / 'muse_proactive.py'
MUSE_OPS_PY = SYS_BIN / 'thinksmart_muse_ops.py'
HOOK_HANDLERS_PY = CLIENT_DIR / 'thinksmart_client' / 'muse_hook_handlers.py'
BRIDGE_PY = CLIENT_DIR / 'thinksmart_client' / 'bridge.py'
CLIENT_WEB_PY = CLIENT_DIR / 'thinksmart_client' / 'web.py'
PLUGINS_PY = SYS_BIN / 'thinksmart_plugins.py'
MUSE_CMD_JSON = DEV / 'configs' / 'etc' / 'musegadget' / 'commands.d' / 'thinksmart.monitor.nodes.json'

for _p in (str(SYS_BIN), str(MONITOR_DIR), str(DEV / 'kiosk'), str(CLIENT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _ensure_aiohttp_shim() -> None:
    """Install a minimal aiohttp/yarl shim only when aiohttp is absent (e.g. dev host)."""
    try:
        import aiohttp  # noqa: F401
        import yarl  # noqa: F401
        return
    except ImportError:
        pass

    class _URL:
        def __init__(self, s):
            if isinstance(s, _URL):
                s = str(s)
            if not isinstance(s, str):
                raise TypeError(f'invalid url: {type(s)}')
            self._s = s
            p = urlsplit(s)
            self._p = p
            self.scheme = p.scheme.lower()
            self.user = p.username
            self.password = p.password
            self.raw_host = p.hostname
            self.host = p.hostname
            self.port = p.port or (443 if self.scheme == 'https' else 80 if self.scheme == 'http' else None)
            self.raw_path = p.path or '/'
            self.path = p.path or '/'
            self.query_string = p.query
            self.fragment = p.fragment

        def with_path(self, path, encoded=False):
            return _URL(urlunsplit((self._p.scheme, self._p.netloc, path, self._p.query, self._p.fragment)))

        def with_query(self, q):
            qs = '' if q is None else str(q)
            return _URL(urlunsplit((self._p.scheme, self._p.netloc, self._p.path, qs, self._p.fragment)))

        def with_fragment(self, f):
            fr = '' if f is None else str(f)
            return _URL(urlunsplit((self._p.scheme, self._p.netloc, self._p.path, self._p.query, fr)))

        def human_repr(self):
            return self._s

        def __str__(self):
            return self._s

    class _Dummy:
        def __init__(self, *a, **kw):
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def close(self):
            self.closed = True

    aiohttp = types.ModuleType('aiohttp')
    aiohttp.ClientSession = _Dummy
    aiohttp.ClientTimeout = _Dummy
    aiohttp.TCPConnector = _Dummy
    aiohttp.DummyCookieJar = _Dummy
    aiohttp.FormData = _Dummy
    aiohttp.ClientError = type('ClientError', (Exception,), {})
    aiohttp.ClientConnectorError = type('ClientConnectorError', (aiohttp.ClientError,), {})
    aiohttp.ServerTimeoutError = type('ServerTimeoutError', (aiohttp.ClientError,), {})
    aiohttp.ContentTypeError = type('ContentTypeError', (aiohttp.ClientError,), {})
    aiohttp.WSMsgType = types.SimpleNamespace(TEXT=1, BINARY=2, CLOSE=8, CLOSED=257, ERROR=258)
    aiohttp.WSMessage = _Dummy

    resolver = types.ModuleType('aiohttp.resolver')

    class _ThreadedResolver:
        async def resolve(self, host, port=0, family=0):
            return []

    resolver.ThreadedResolver = _ThreadedResolver
    aiohttp.resolver = resolver

    web = types.ModuleType('aiohttp.web')
    web.Application = _Dummy
    web.Request = _Dummy
    web.Response = _Dummy
    web.StreamResponse = _Dummy
    web.FileResponse = _Dummy
    web.WebSocketResponse = _Dummy
    web.AppRunner = _Dummy
    web.TCPSite = _Dummy
    web.AppKey = lambda name, tp=object: name
    web.HTTPException = type('HTTPException', (Exception,), {})
    web.HTTPFound = type('HTTPFound', (web.HTTPException,), {})
    web.HTTPNotFound = type('HTTPNotFound', (web.HTTPException,), {})
    web.HTTPForbidden = type('HTTPForbidden', (web.HTTPException,), {})
    web.HTTPBadRequest = type('HTTPBadRequest', (web.HTTPException,), {})
    web.json_response = lambda data=None, **kw: types.SimpleNamespace(data=data, status=kw.get('status', 200), kwargs=kw)
    web.middleware = lambda f: f
    aiohttp.web = web

    yarl = types.ModuleType('yarl')
    yarl.URL = _URL

    sys.modules['aiohttp'] = aiohttp
    sys.modules['aiohttp.resolver'] = resolver
    sys.modules['aiohttp.web'] = web
    sys.modules['yarl'] = yarl


def _load_mod(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _find_node() -> str | None:
    exe = shutil.which('node')
    if not exe:
        return None
    try:
        r = subprocess.run([exe, '-v'], capture_output=True, text=True, timeout=5)
        return exe if r.returncode == 0 else None
    except Exception:
        return None


NODE_BIN = _find_node()


def _extract_js_function(html_text: str, name: str) -> str:
    m = re.search(rf'\bfunction\s+{re.escape(name)}\s*\(', html_text)
    if not m:
        raise AssertionError(f'function {name} not found')
    i = html_text.index('{', m.start())
    depth = 0
    in_str = None
    esc = False
    for j in range(i, len(html_text)):
        ch = html_text[j]
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ("'", '"', '`'):
            in_str = ch
        elif ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                return html_text[m.start():j + 1]
    raise AssertionError(f'unbalanced braces in function {name}')


def _run_node_json(code: str):
    assert NODE_BIN, 'node binary not available'
    proc = subprocess.run(
        [NODE_BIN, '-'],
        input=code,
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(f'node failed ({proc.returncode}): {proc.stderr or proc.stdout}')
    return json.loads(proc.stdout.strip().splitlines()[-1])


class KumaAdapterDeepAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_aiohttp_shim()
        cls.km = _load_mod('ts_kuma_r123', KUMA_PY)

    def test_expired_handles_z_suffix_and_invalid(self):
        km = self.km
        now = time.time()
        fresh_pts = [
            {'time': time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(now - 90))},
            {'time': time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(now - 30))},
        ]
        stale_pts = [
            {'time': time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(now - 900))},
            {'time': time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(now - 840))},
        ]
        bad_pts = [{'time': 'not-a-timestamp'}, {'time': 'still-bad'}]
        self.assertFalse(km._expired(fresh_pts, now))
        self.assertTrue(km._expired(stale_pts, now))
        self.assertFalse(km._expired(bad_pts, now))

    def test_shared_ssl_ctx_singleton_and_fetch_signature(self):
        km = self.km
        c1 = km._get_ssl_ctx()
        c2 = km._get_ssl_ctx()
        self.assertIsInstance(c1, ssl.SSLContext)
        self.assertIs(c1, c2)
        src = KUMA_PY.read_text('utf-8')
        self.assertIn('async def fetch(cfg, session=None):', src)
        self.assertIn('del meta_raw', src)
        self.assertIn('limit=4', src)
        self.assertIn('ttl_dns_cache=300', src)

    def test_history_save_load_hardening_and_bomb_guard(self):
        km = self.km
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / 'kuma-history.gz'
            ident = 'public:https://status.example.org/status/edge'
            samples = {'1': [1000, '111']}
            km._save(p, ident, samples)
            self.assertTrue(p.exists())
            if os.name == 'posix':
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            loaded = km._load(p, ident)
            self.assertEqual(loaded, samples)
            self.assertEqual(km._load(p, 'other-identity'), {})

            # Gzip bomb guard: compressed payload expanding past MAX_BYTES returns {}
            bomb = pathlib.Path(td) / 'bomb.gz'
            with gzip.open(bomb, 'wb', compresslevel=1) as gz:
                gz.write(b' ' * (km.MAX_BYTES + 1024))
            self.assertEqual(km._load(bomb, ident), {})

            if os.name == 'posix':
                # Symlink refusal on _load and _save
                sym = pathlib.Path(td) / 'sym.gz'
                sym.symlink_to(p)
                self.assertEqual(km._load(sym, ident), {})
                with self.assertRaises(OSError):
                    km._save(sym, ident, {'2': [2000, '0']})
                # Symlink target must remain untouched
                self.assertEqual(km._load(p, ident), samples)

    def test_feed_run_flushes_dirty_samples_on_cancel(self):
        km = self.km
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / 'kuma-history.gz'
            cfg = {'kind': 'public', 'url': 'https://status.example.org/status/edge'}
            feed = km.Feed(cfg, p)
            calls = []

            async def _fake_fetch(_cfg, session=None):
                calls.append(1)
                return [{
                    'id': '7', 'name': 'Blog', 'status': 1, 'ping': 42,
                    'cert': None, 'day': 1.0, 'week': 1.0, 'beats': '1',
                }]

            orig_fetch = km.fetch
            km.fetch = _fake_fetch
            try:
                async def _exercise():
                    task = asyncio.create_task(feed.run(lambda: None))
                    for _ in range(50):
                        if calls and feed.rev >= 1:
                            break
                        await asyncio.sleep(0.01)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

                asyncio.run(_exercise())
            finally:
                km.fetch = orig_fetch

            self.assertTrue(p.exists(), 'Feed.run() should flush dirty history on cancel')
            loaded = km._load(p, feed.identity)
            self.assertIn('7', loaded)


class MonitorBackendDeepAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_aiohttp_shim()
        cls.mon = _load_mod('ts_monitor_r123', MONITOR_PY)

    def test_clean_nezha_origin_blocks_ipv4_mapped_loopback_reserved_and_ctrl(self):
        m = self.mon
        for bad in (
            'http://[::ffff:127.0.0.1]:8008',
            'http://[::ffff:7f00:1]:8008',
            'https://[::1]:8008',
            'http://127.0.0.1:8008',
            'http://240.0.0.1:8008',
            'https://example.com\r\nX-Inject: 1',
            'https://example.com /bad',
            'ftp://example.com',
        ):
            self.assertEqual(m.Monitor._clean_nezha_origin(bad), '', f'should reject {bad!r}')
        self.assertEqual(m.Monitor._clean_nezha_origin('https://tz.example.com:8008/path'), 'https://tz.example.com:8008')
        self.assertEqual(m.Monitor._clean_nezha_origin('http://192.168.50.10:8008/'), 'http://192.168.50.10:8008')

    def test_clean_proxy_url_blocks_local_service_ports_and_allows_clash(self):
        m = self.mon
        self.assertEqual(m.Monitor._clean_proxy_url('http://127.0.0.1:7890'), 'http://127.0.0.1:7890')
        self.assertEqual(m.Monitor._clean_proxy_url('http://192.168.50.2:7890'), 'http://192.168.50.2:7890')
        for bad in (
            'http://127.0.0.1:8097',
            'http://127.0.0.1:8092',
            'http://localhost:18091',
            'http://[::1]:16688',
            'http://[::ffff:127.0.0.1]:8095',
            'http://169.254.169.254:80',
            'socks5://127.0.0.1:7890',
            'http://127.0.0.1:7890\nEvil: 1',
        ):
            self.assertIsNone(m.Monitor._clean_proxy_url(bad), f'proxy should reject {bad!r}')

    def test_bounded_io_pool_and_deferred_events_flush(self):
        m = self.mon
        self.assertTrue(hasattr(m, '_IO_POOL'))
        self.assertLessEqual(m._IO_POOL._max_workers, 4)
        with tempfile.TemporaryDirectory() as td:
            mon = m.Monitor(td, state_dir=td, auto_discover=False)
            now = time.time()
            mon._events = [{'t': int(now), 'kind': 'down', 'sid': 1, 'name': 'NodeA', 'detail': 'offline'}]
            mon._pending_events_flush = True
            self.assertFalse(mon._events_path.exists())
            asyncio.run(mon._flush_deferred_io_async())
            self.assertFalse(mon._pending_events_flush)
            self.assertTrue(mon._events_path.exists(), 'async flush should persist events.json')

    def test_kuma_badge_alert_names_and_both_mode_nezha_probe_fresh(self):
        m = self.mon
        with tempfile.TemporaryDirectory() as td:
            mon = m.Monitor(td, state_dir=td, auto_discover=False)
            mon._override_cfg = {'monitor_source': 'both'}
            mon._runtime_override = lambda: None
            mon._host = 'https://tz.example.com'
            now = time.time()
            mon.connected = True
            mon.received_at = time.monotonic()
            mon.servers = [{'id': 1, 'name': 'HK1', 'alive': True, 'last_active': now}]

            class _FakeKuma:
                identity = 'public:https://status.example.org/status/edge'
                down = 2
                uncertain = False
                recovered = False
                rows = [
                    {'id': '1', 'name': 'Blog', 'status': 0},
                    {'id': '2', 'name': 'API', 'status': 0},
                    {'id': '3', 'name': 'DNS', 'status': 1},
                ]

                def view(self):
                    return {'rows': self.rows, 'updated': now, 'stale': False, 'error': '', 'notice': ''}

            mon._kuma = _FakeKuma()
            badge = mon.compute_badge()
            self.assertTrue(badge['bad'])
            self.assertEqual(badge['alert_kind'], 'kuma')
            self.assertEqual(badge['alert_names'], ['Blog', 'API'])
            self.assertTrue(badge['nezha_probe_fresh'])

    def test_voice_ui_cmd_kuma_routing_and_health_kuma_telemetry(self):
        m = self.mon
        snap = {'monitor_source': 'both', 'servers': [{'id': 1, 'name': 'HK1', 'alive': True}]}
        self.assertEqual(m.resolve_voice_ui_cmd(snap, query='看看 Uptime Kuma 状态'), 'kuma')
        self.assertEqual(m.resolve_voice_ui_cmd(snap, query='打开网站监控页面'), 'kuma')
        self.assertEqual(m.resolve_voice_ui_cmd(snap, query='服务监控列表'), 'kuma')
        self.assertEqual(m.resolve_voice_ui_cmd({'monitor_source': 'kuma', 'servers': []}, query='随便查一下'), 'kuma')
        src = MONITOR_PY.read_text('utf-8')
        self.assertIn('threading.stack_size(1048576)', src)
        self.assertIn("'kuma_configured'", src)
        self.assertIn("'kuma_down'", src)
        self.assertIn('await asyncio.wait_for(self.wake_retry.wait(), timeout=5.0)', src)

    def test_srv_latency_locks_pruned_on_host_switch_and_missing_server(self):
        src = MONITOR_PY.read_text('utf-8')
        self.assertIn("if hasattr(self, '_srv_latency_locks'):", src)
        self.assertIn('if not lk_v.locked():', src)
        self.assertIn("lkey = (getattr(self, '_host_gen', 0), res.get('updated_at'), res.get('at'))", src)


@unittest.skipUnless(os.name == 'posix', 'thinksmart_muse_ops requires POSIX fcntl')
class MuseOpsDeepAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ops = _load_mod('ts_muse_ops_r123', MUSE_OPS_PY)

    def test_muse_ops_format_monitor_nodes_kuma_and_both_modes(self):
        ops = self.ops
        kuma = {
            'configured': True,
            'stale': False,
            'rows': [
                {'id': '1', 'name': 'HomeBlog', 'status': 1, 'ping': 32, 'day': 1.0, 'week': 1.0},
                {'id': '2', 'name': 'NAS-API', 'status': 0, 'ping': None, 'day': 0.85, 'week': 0.90},
                {'id': '3', 'name': 'MaintSvc', 'status': 3, 'ping': None, 'day': 0.99, 'week': 0.99},
            ],
        }
        # Kuma-only with action='offline' (matches status != 1: down & maintenance)
        st_off, res_off = ops.format_monitor_nodes(
            {'nezha_configured': False, 'servers': []},
            action='offline',
            kuma=kuma,
        )
        self.assertEqual(st_off, 200)
        self.assertEqual(res_off['total_count'], 3)
        self.assertEqual(res_off['online_count'], 1)
        self.assertEqual(res_off['matched_count'], 2)
        self.assertEqual(res_off['services'][0]['name'], 'NAS-API')
        self.assertTrue(any('NAS-API' in w for w in res_off['warnings']))

        # Kuma-only with node_filter
        st_flt, res_flt = ops.format_monitor_nodes(
            {'nezha_configured': False, 'servers': []},
            node_filter='blog',
            kuma=kuma,
        )
        self.assertEqual(st_flt, 200)
        self.assertEqual([s['name'] for s in res_flt['services']], ['HomeBlog'])

        # Both mode appends Kuma summary & down warning
        st_both, res_both = ops.format_monitor_nodes(
            {
                'nezha_configured': True,
                'servers': [{'id': 1, 'name': 'HK-1', 'alive': True, 'cpu': 12.0, 'mem_pct': 40.0, 'disk_pct': 30.0}],
            },
            kuma=kuma,
        )
        self.assertEqual(st_both, 200)
        self.assertIn('services', res_both)
        self.assertTrue(any('NAS-API' in w for w in res_both['warnings']))


@unittest.skipUnless(os.name == 'posix', 'muse_proactive requires POSIX fcntl')
class MuseProactiveDeepAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_aiohttp_shim()
        import thinksmart_client.muse_proactive as mp
        import thinksmart_client.muse_api as muse_api
        import thinksmart_client.plugins as plugins
        cls.mp = mp
        cls.muse_api = muse_api
        cls.plugins = plugins

    def test_alert_id_kuma_distinguishes_swapped_services_and_preserves_legacy(self):
        mp = self.mp
        # Legacy badge without alert_names -> dedupes on text
        self.assertEqual(mp._alert_id({'alert_kind': 'kuma', 'text': '1异常'}), '1异常')
        # With alert_names -> per-service IDs so swapping A->B fires fresh alert
        id_a = mp._alert_id({'alert_kind': 'kuma', 'text': '1异常', 'alert_names': ['Blog']})
        id_b = mp._alert_id({'alert_kind': 'kuma', 'text': '1异常', 'alert_names': ['API']})
        self.assertEqual(id_a, 'kuma:Blog')
        self.assertEqual(id_b, 'kuma:API')
        self.assertNotEqual(id_a, id_b)

    def test_proactive_preserves_kuma_alarm_and_recovers_nezha_despite_stale_kuma(self):
        mp = self.mp
        sent = []

        async def _fake_push(client, text, **kw):
            sent.append((text, kw))
            return 200, {}

        orig_push = self.muse_api.push_report
        orig_enabled = self.plugins.is_plugin_enabled
        self.muse_api.push_report = _fake_push
        self.plugins.is_plugin_enabled = lambda _pid: True
        try:
            reporter = mp.MuseProactiveReporter(client=object(), monitor_url='http://127.0.0.1:8092')
            reporter._policy_cfg = lambda: {'enabled': True, 'server_offline': True}

            badges = [
                # 1) Kuma service '1' goes down -> sets _kuma_alarm
                {
                    'ok': True, 'bad': True, 'alert_kind': 'kuma', 'text': '1项异常',
                    'alert_names': ['Blog'], 'offline_names': [], 'kuma_instance': 'inst1',
                    'kuma_status': {'1': 0, '2': 1}, 'probe_fresh': True, 'nezha_probe_fresh': True,
                },
                # 2) Nezha node goes offline in 'both' mode while Kuma service '1' & '2' are down
                {
                    'ok': True, 'bad': True, 'alert_kind': 'offline', 'text': '1台离线',
                    'alert_names': ['Node1'], 'offline_names': ['Node1'],
                    'kuma_instance': 'inst1', 'kuma_status': {'1': 0, '2': 0},
                    'probe_fresh': True, 'nezha_probe_fresh': True,
                },
            ]

            async def _fetch_seq(_sess, url, timeout_s=2.5):
                if url.endswith('/api/badge'):
                    return badges.pop(0)
                return {'servers': []}

            reporter._fetch_json = _fetch_seq

            async def _run_case1():
                r1 = await reporter.check_monitor_alert(None)
                self.assertEqual(r1, 1)
                self.assertEqual(reporter._kuma_alarm, ('inst1', {'1'}))
                r2 = await reporter.check_monitor_alert(None)
                self.assertEqual(r2, 1)
                # Active Kuma tracking must be preserved & extended (not wiped!)
                self.assertEqual(reporter._kuma_alarm, ('inst1', {'1', '2'}))

            asyncio.run(_run_case1())

            # 3) Separate Nezha-only alarm must recover when nezha_probe_fresh=True even if Kuma is stale (probe_fresh=False)
            reporter2 = mp.MuseProactiveReporter(client=object(), monitor_url='http://127.0.0.1:8092')
            reporter2._policy_cfg = lambda: {'enabled': True, 'server_offline': True}
            reporter2._monitor_bad = True
            reporter2._monitor_last_txt = 'offline:Node1:1台离线'
            reporter2._kuma_alarm = None

            async def _fetch_recover(_sess, _url, timeout_s=2.5):
                return {
                    'ok': True, 'bad': False, 'alert_kind': 'kuma', 'text': '服务监控离线',
                    'probe_fresh': False, 'nezha_probe_fresh': True,
                }

            reporter2._fetch_json = _fetch_recover

            async def _run_case2():
                r3 = await reporter2.check_monitor_alert(None)
                self.assertEqual(r3, 1, 'Nezha alarm should recover when nezha_probe_fresh=True')
                self.assertFalse(reporter2._monitor_bad)

            asyncio.run(_run_case2())
        finally:
            self.muse_api.push_report = orig_push
            self.plugins.is_plugin_enabled = orig_enabled


class AdminBigScreenAndIntegrationContractsTests(unittest.TestCase):
    def test_admin_backend_contracts(self):
        src = ADMIN_PY.read_text('utf-8')
        # Preserves r83 exact contract while validating monitor files too
        self.assertIn("arc in ('client/muse_policy.json', 'client/muse_ops.json') and not isinstance(parsed, dict)", src)
        self.assertIn("'monitor/config.json', 'monitor/display.json', 'monitor/traffic_ledger.json'", src)
        self.assertIn("arc == 'monitor/config.json'", src)
        self.assertIn("MONITOR_API + '/api/state'", src)
        self.assertIn("d['nezha_host'] if 'nezha_host' in d else", src)
        self.assertIn("getattr(_nz_ip, 'ipv4_mapped', None)", src)
        self.assertIn("if s and '://' not in s:", src)
        self.assertIn("'kuma_configured'", src)
        self.assertIn("'kuma_down'", src)
        # Early dispatch for kuma & nezha before load_hub_configs (and no duplicate branch)
        self.assertEqual(src.count("if kind == 'kuma':"), 1)
        self.assertEqual(src.count("if kind == 'nezha':"), 1)

    def test_admin_web_ui_contracts(self):
        html = ADMIN_HTML.read_text('utf-8')
        self.assertIn('minmax(min(240px, 100%), 1fr)', html)
        self.assertIn('minmax(min(170px, 100%), 1fr)', html)
        self.assertIn('id="kmSrvPill"', html)
        self.assertIn('id="kmWhy"', html)
        self.assertIn('data-eye="kmKey"', html)
        self.assertIn("cfgDirty.delete('nezha')", html)
        self.assertIn('nzFormRevision', html)
        self.assertIn('clearNezhaTest', html)
        self.assertIn('_liveTestSeq', html)
        self.assertIn('if (gen !== _authGen || !loggedIn) return;', html)
        self.assertIn("for (const id of ['kmKey', 'kmUrl', 'nzHost', 'nzProxy', ", html)

    def test_bigscreen_monitor_html_contracts(self):
        html = MONITOR_HTML.read_text('utf-8')
        # Zero hardcoded server ID 3 defaults
        self.assertNotIn('let mainId=3', html)
        self.assertNotIn('quotaServerId=3', html)
        self.assertIn('let mainId=null,quotaServerId=null', html)
        # Seed race & polling backoff & Kuma short-circuit
        self.assertIn('seedAc=null,stateLoaded=false,pollFails=0', html)
        self.assertIn('if(km.data?.stale===true&&km.data?.error===reason)return;', html)
        # Latency abort & failure cooldown
        self.assertIn('const latAcMap=new Map(),latFailCool=new Map();', html)
        self.assertIn('latFailAt=new Map()', html)
        # Touchstart Text node normalization & both-mode Kuma swipe
        self.assertIn('const rawT = e.target, t = rawT && rawT.nodeType === 3 ? rawT.parentElement : rawT;', html)
        # Keyboard/remote UX & focus trap
        self.assertIn("e.key==='Backspace'||e.key==='BrowserBack'", html)
        self.assertIn("e.key==='Tab'", html)
        self.assertIn("row.cert<1?'今天到期'", html)
        self.assertIn("window.addEventListener('pagehide'", html)
        # Performance & Vista layout
        self.assertNotIn('filter:grayscale(1)', html)
        self.assertIn("localStorage.getItem('ts.spectrum')", html)
        self.assertIn("localStorage.getItem('ts.look')==='vista'", html)
        self.assertIn('html[data-vista] body .metricline strong { font-size: 22px; line-height: 28px; font-weight: 700; white-space: nowrap; }', html)
        self.assertIn('a:focus-visible', html)

    def test_overlay_home_bridge_web_systemd_and_muse_contracts(self):
        ov = OVERLAY_JS.read_text('utf-8')
        self.assertIn("if (!pluginOn('monitor')) return;", ov)
        self.assertIn('!saverShown && !isBlankPhase() && !sheetOpen()', ov)
        self.assertIn("localStorage.setItem('ts.spectrum'", ov)
        self.assertIn('km = ctx && ctx.kuma', ov)

        home = HOME_HTML.read_text('utf-8')
        self.assertIn("if (!pluginOn('monitor')) { srvBadgeState = { text: '', amber: false, bad: false }; applySrvBadge(); }", home)

        br = BRIDGE_PY.read_text('utf-8')
        self.assertIn("not _plugins.is_plugin_enabled('monitor')", br)
        self.assertIn("monitor_source') == 'kuma'", br)

        cw = CLIENT_WEB_PY.read_text('utf-8')
        self.assertIn('http://127.0.0.1:8092/api/kuma', cw)

        hh = HOOK_HANDLERS_PY.read_text('utf-8')
        self.assertIn('服务监控暂时连不上', hh)

        pl = PLUGINS_PY.read_text('utf-8')
        self.assertIn('Uptime Kuma', pl)

        svc = MONITOR_SVC.read_text('utf-8')
        self.assertIn('MemoryHigh=80M', svc)
        self.assertIn('MemoryMax=128M', svc)
        self.assertIn('TasksMax=32', svc)
        self.assertIn('UMask=0077', svc)
        self.assertIn('ProtectKernelLogs=yes', svc)

        cmd = json.loads(MUSE_CMD_JSON.read_text('utf-8'))
        self.assertIn('Uptime Kuma', cmd.get('description', ''))

    @unittest.skipUnless(NODE_BIN, 'node binary not available')
    def test_js_syntax_and_runtime_edge_cases_with_node(self):
        # 1) Syntax check overlay & all inline scripts in monitor, admin, home HTML
        r = subprocess.run([NODE_BIN, '--check', str(OVERLAY_JS)], capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)

        for html_path in (MONITOR_HTML, ADMIN_HTML, HOME_HTML):
            html = html_path.read_text('utf-8')
            scripts = [m.group(1) for m in re.finditer(r'<script\b[^>]*>([\s\S]*?)</script>', html, re.I) if m.group(1).strip()]
            self.assertTrue(scripts, f'expected scripts in {html_path.name}')
            for idx, code in enumerate(scripts, 1):
                res = _run_node_json(
                    'const vm=require("vm");\n'
                    f'new vm.Script({json.dumps(code)}, {{filename: {json.dumps(f"{html_path.name}#script{idx}")}}});\n'
                    'console.log(JSON.stringify({ok:true}));\n'
                )
                self.assertTrue(res['ok'])

        # 2) Runtime behavior of monitor/web/index.html helpers
        mon_html = MONITOR_HTML.read_text('utf-8')
        fn_fmt_pair = _extract_js_function(mon_html, 'fmtQuotaPair')
        fn_fmt_rem = _extract_js_function(mon_html, 'fmtQuotaRem')
        fn_flag = _extract_js_function(mon_html, 'flagSvg')

        out = _run_node_json(
            'const FLAGS={us:"<rect/>",jp:"<circle/>"};\n'
            + fn_fmt_pair + '\n' + fn_fmt_rem + '\n' + fn_flag + '\n' + r'''
const res = {
  pair9998: fmtQuotaPair(999.8e9, 2e12, ''),
  pair500: fmtQuotaPair(500e9, 1e12, ''),
  remZero: fmtQuotaRem(0),
  rem9998: fmtQuotaRem(999.8e9),
  flagUpper: flagSvg('US').includes('rect'),
  flagLower: flagSvg('jp').includes('circle'),
};
console.log(JSON.stringify(res));
'''
        )
        self.assertEqual(out['pair9998'], '1.00 / 2 TB (50%)')
        self.assertEqual(out['pair500'], '500 GB / 1 TB (50%)')
        self.assertEqual(out['remZero'], '0.0 GB')
        self.assertEqual(out['rem9998'], '1.00 TB')
        self.assertTrue(out['flagUpper'])
        self.assertTrue(out['flagLower'])


if __name__ == '__main__':
    unittest.main()
