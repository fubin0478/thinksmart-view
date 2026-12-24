"""r122: Financial Market (金融行情) & Admin UI deep audit regression tests."""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'system' / 'bin'


def _ensure_aiohttp_stub():
    if 'aiohttp' in sys.modules:
        return
    try:
        import aiohttp  # noqa: F401
        return
    except ImportError:
        pass
    aiohttp = types.ModuleType('aiohttp')

    class ClientError(Exception):
        pass

    class ClientTimeout:
        def __init__(self, **kw):
            self.kw = kw

    aiohttp.ClientError = ClientError
    aiohttp.ClientTimeout = ClientTimeout
    sys.modules['aiohttp'] = aiohttp


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: mod}):
        spec.loader.exec_module(mod)
    return mod


def _run_node(code: str):
    if not shutil.which('node'):
        return None
    proc = subprocess.run(
        ['node', '-e', code],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(f'node exited {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}')
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    return json.loads(lines[-1])


class MarketEngineDeepAuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _ensure_aiohttp_stub()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.m = _load_module('thinksmart_market_r122', BIN / 'thinksmart_market.py')
        self.board = self.m.Board(
            None,
            self.dir,
            lambda p, obj: p.write_text(json.dumps(obj), encoding='utf-8'),
            lambda: self.m.CN,
        )

    def test_saved_ths_without_key_downgrades_to_auto_while_live_rejects(self):
        cfg = self.m.settings({'source': 'ths', 'watch': ['sh000001', 'usAAPL'], 'primary': 'usAAPL'}, saved=True)
        self.assertEqual(cfg['source'], 'auto')
        self.assertEqual(cfg['watch'], ['sh000001', 'usAAPL'])
        self.assertEqual(cfg['primary'], 'usAAPL')
        with self.assertRaises(ValueError):
            self.m.settings({'source': 'ths', 'watch': ['sh000001']}, saved=False)

    def test_fnum_and_clean_bars_reject_nan_and_inf(self):
        import datetime as dt
        for bad in (float('nan'), float('inf'), float('-inf'), 'nan', 'inf'):
            with self.assertRaises(ValueError):
                self.m._fnum(bad)
        self.assertEqual(self.m._fnum('12.5'), 12.5)
        a = self.m.asset('sh000001')
        today = dt.datetime.now(a.local).date()
        d1 = (today - dt.timedelta(days=3)).isoformat()
        d2 = (today - dt.timedelta(days=2)).isoformat()
        d3 = (today - dt.timedelta(days=1)).isoformat()
        d4 = today.isoformat()
        raw_mixed = json.dumps({
            'data': {
                'sh000001': {
                    'day': [
                        [d1, '10.0', '11.0', '12.0', '9.0', '100'],
                        [d2, '10.5', '11.0', 'inf', '9.5', 'nan'],
                        [d3, '11.0', '11.5', '12.0', '10.5', '200'],
                        [d4, '11.5', '12.0', '12.5', '11.0', '150'],
                    ]
                }
            }
        })
        cleaned = self.m.clean_bars('qq', a, raw_mixed, 'k')
        self.assertEqual([b[0] for b in cleaned], [d3, d4])
        json.dumps(cleaned, allow_nan=False)

    async def test_known_and_star_reject_non_string_code_cleanly(self):
        for bad in (['sh000001'], {'code': 'sh000001'}, 123, None, ''):
            self.assertFalse(self.board.known(bad))
            with self.assertRaises(ValueError):
                await self.board.star(bad, True)

    async def test_bulk_empty_and_missing_secids_early_return(self):
        fetch_mock = AsyncMock(side_effect=AssertionError('should not fetch'))
        self.board.fetch = fetch_mock
        self.assertEqual(await self.board.bulk('qq', '', []), {})
        # Construct an asset with empty secids for east
        fake_asset = types.SimpleNamespace(code='FAKE', secids=())
        self.assertEqual(await self.board.bulk('east', '', [fake_asset]), {})
        fetch_mock.assert_not_called()

    async def test_check_clears_barred_and_passes_bounded_patience(self):
        b = self.board
        b.barred['qt.gtimg.cn'] = time.monotonic() + 600
        seen_patience = []

        async def fake_refresh(codes=None, patience=None):
            seen_patience.append(patience)
            return True

        b.refresh = fake_refresh
        b.fetch = AsyncMock(side_effect=ValueError('offline'))
        await b.check()
        self.assertEqual(b.barred, {})
        self.assertEqual(seen_patience, [6.0])

    async def test_search_64_items_and_purge_caches_and_close(self):
        b = self.board
        codes_64 = [f'600{i:03d}' for i in range(64)]
        b.glance = AsyncMock(side_effect=lambda cs: {c: {'name': c, 'price': 10.0} for c in cs})
        res = await b.search(' '.join(codes_64))
        self.assertTrue(res['several'])
        self.assertEqual(len(res['items']), 64)

        b.quotes['sh000001'] = {'price': 3200.0}
        b.series[('sh000001', 'day')] = (0, {}, 'qq', False, False)
        b.parts['states'] = (0, {}, False)
        b.found['test'] = (0, ['sh000001'])
        b.purge_caches()
        self.assertEqual(b.quotes, {})
        self.assertEqual(b.series, {})
        self.assertEqual(b.parts, {})
        self.assertEqual(b.found, {})

        started = asyncio.Event()

        async def sleeper():
            started.set()
            await asyncio.sleep(60)

        t = asyncio.create_task(sleeper())
        await started.wait()
        b.flying['sh000001'] = t
        await b.close()
        self.assertTrue(t.cancelled())
        self.assertEqual(b.flying, {})

    async def test_load_turnover_skips_empty_minutes(self):
        import datetime as dt
        b = self.board
        ts = int(dt.datetime(2026, 12, 24, 15, 0, tzinfo=self.m.CN).timestamp())
        b.quotes['sh000001'] = {'code': 'sh000001', 'ts': ts, 'price': 3020.0, 'more': {'amount': 1.2e12}}
        b.quotes['sz399001'] = {'code': 'sz399001', 'ts': ts, 'price': 10200.0, 'more': {'amount': 0.9e12}}
        payload_ok = json.dumps({
            'data': {
                'sh000001': {
                    'prec': 3000,
                    'data': [
                        {'date': '20261222', 'data': []},
                        {'date': '20261223', 'data': ['0930 3000 100 500000000000', '1500 3010 200 1000000000000']},
                        {'date': '20261224', 'data': ['0930 3010 100 600000000000', '1500 3020 200 1200000000000']},
                    ],
                }
            }
        })
        payload_sz = json.dumps({
            'data': {
                'sz399001': {
                    'prec': 10000,
                    'data': [
                        {'date': '20261222', 'data': []},
                        {'date': '20261223', 'data': ['0930 10000 100 400000000000', '1500 10100 200 800000000000']},
                        {'date': '20261224', 'data': ['0930 10100 100 500000000000', '1500 10200 200 900000000000']},
                    ],
                }
            }
        })

        async def fake_fetch(src, url, key=''):
            return payload_ok if 'sh000001' in url else payload_sz

        b.fetch = fake_fetch
        out = await b.load_turnover()
        self.assertIsNotNone(out)
        self.assertEqual(out['day'], '2026-12-24')
        self.assertAlmostEqual(out['amount'], 2.1e12)
        self.assertEqual(len(out['days']), 1)
        self.assertEqual(out['days'][0][0], '2026-12-23')


class MarketBigScreenJSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / 'home' / 'web' / 'market.html').read_text(encoding='utf-8')

    def test_nice_ticks_and_graph_edge_cases_with_node(self):
        src = self.html
        helpers = src[src.index('const trend='):src.index('function make(')]
        live_fn = src[src.index('function sameSpan('):src.index('/* ---- the selected instrument ---- */')]
        ticks_fn = src[src.index('function niceTicks('):src.index('const smooth=')]
        js = (
            'const offline=false;\n'
            + helpers + '\n'
            + live_fn + '\n'
            + ticks_fn + '\n'
            + """
            const tFlat = niceTicks(100, 100, 4);
            const tUlp = niceTicks(100, 100 + 1e-13, 4);
            const tZero = niceTicks(0, 0, 4);
            const tNan = niceTicks(NaN, NaN, 4);
            const tNormal = niceTicks(98.2, 104.7, 4);
            const emptyLive = liveBars([], {price:100, day:'2026-12-24'}, 'k');
            const emptyRet = returns({price:100, prev:100}, []);
            const bigInt = big(5);
            const bigTril = big(1.234e12);
            const bondFlat = quoteTone({price:4.2000, prev:4.2000, group:'国债'});
            const bondUp = quoteTone({price:4.25, prev:4.20, group:'国债'});
            const bondDown = quoteTone({price:4.15, prev:4.20, group:'国债'});
            console.log(JSON.stringify({
              tFlatOk: Array.isArray(tFlat.out) && tFlat.out.length >= 1 && tFlat.out.every(Number.isFinite),
              tUlpOk: Array.isArray(tUlp.out) && tUlp.out.length >= 1 && tUlp.out.every(Number.isFinite),
              tZeroOk: Array.isArray(tZero.out) && tZero.out.length >= 1 && tZero.out.every(Number.isFinite),
              tNanOk: Array.isArray(tNan.out) && tNan.out.length === 0,
              tNormalOk: Array.isArray(tNormal.out) && tNormal.out.length >= 2 && tNormal.out.every(Number.isFinite),
              emptyLive,
              emptyRetDay: emptyRet.day,
              bigInt,
              bigTril,
              bondFlat,
              bondUp,
              bondDown,
            }));
            """
        )
        res = _run_node(js)
        if res is None:
            self.skipTest('node unavailable')
        self.assertTrue(res['tFlatOk'])
        self.assertTrue(res['tUlpOk'])
        self.assertTrue(res['tZeroOk'])
        self.assertTrue(res['tNanOk'])
        self.assertTrue(res['tNormalOk'])
        self.assertIsNone(res['emptyLive'])
        self.assertEqual(res['emptyRetDay'], 0)
        self.assertEqual(res['bigInt'], '5')
        self.assertEqual(res['bigTril'], '1.23 万亿')
        self.assertEqual(res['bondFlat'], '')
        self.assertEqual(res['bondUp'], 'up')
        self.assertEqual(res['bondDown'], 'down')

    def test_big_screen_contracts_lifecycle_a11y_and_remote(self):
        s = self.html
        self.assertIn("addEventListener('pagehide'", s)
        self.assertIn('plotObs?.disconnect()', s)
        self.assertIn('themeObs?.disconnect()', s)
        self.assertIn('err?.status===503', s)
        self.assertIn("e.key==='Backspace'||e.key==='BrowserBack'", s)
        self.assertIn("e.key==='ArrowDown'||e.key==='ArrowUp'", s)
        self.assertIn("e.key==='ArrowLeft'||e.key==='ArrowRight'", s)
        self.assertIn(':focus-visible', s)
        self.assertIn('?v=1224b', s)
        self.assertIn('minis.size>96', s)
        self.assertIn('days.size>48', s)
        self.assertIn('e.isPrimary===false', s)
        self.assertIn('svgEsc(text)', s)


class MarketBackendAndIntegrationTests(unittest.TestCase):
    def test_home_service_market_fixes(self):
        src = (ROOT / 'home' / 'thinksmart-home.py').read_text(encoding='utf-8')
        self.assertIn('async def get_board():', src)
        self.assertIn('market_board_lock = asyncio.Lock()', src)
        self.assertIn('await _io(_init_market_board)', src)
        self.assertIn('run_io=_io', src)
        self.assertIn('await _stop_market(app_)\n            await app_[SESSION].close()', src)
        self.assertIn('market_board.purge_caches()', src)
        self.assertIn('body_of(request, 8192)', src)
        self.assertIn('if enabled and not did_test:', src)
        self.assertIn('allow_nan=False', src)
        self.assertIn("accepts_gzip(request.headers.get('Accept-Encoding', ''))", src)

    def test_admin_backend_market_and_backup_contracts(self):
        src = (ROOT / 'admin' / 'thinksmart-admin.py').read_text(encoding='utf-8')
        self.assertIn("request.query[k][:900]", src)
        self.assertIn("body.get('action') == 'preview_saver'", src)
        self.assertIn("CLIENT_API + '/api/screensaver/preview'", src)
        self.assertIn('except asyncio.TimeoutError:', src)
        self.assertIn("raise ApiError('行情服务响应超时，请稍后重试', 504)", src)
        self.assertIn('(400, 403, 404, 409, 413, 500, 502, 503, 504)', src)
        self.assertIn("elif style in ('market', 'muse') and _ts_plugins is not None:", src)
        self.assertIn("'arc': 'home/market.json'", src)
        self.assertIn("if spec.get('arc') == 'home/market.json' and isinstance(clean, dict):", src)
        self.assertIn("clean.pop('key', None)", src)
        self.assertIn("elif arc == 'home/market.json':", src)
        self.assertIn("if parsed.get('source') == 'ths' and not str(parsed.get('key') or '').strip():", src)

    def test_plugins_voice_muse_kiosk_home_overlay_integration(self):
        # 1. thinksmart_plugins.py
        plg_mod = _load_module('thinksmart_plugins_r122', BIN / 'thinksmart_plugins.py')
        self.assertEqual(plg_mod.plugin_for_nav_page('market'), 'market')
        self.assertEqual(plg_mod.plugin_for_nav_page('金融行情'), 'market')
        self.assertEqual(plg_mod.plugin_for_nav_page('行情'), 'market')

        # 2. client plugins fail-closed fallback
        client_plg = (ROOT / 'xiaozhi-client' / 'thinksmart_client' / 'plugins.py').read_text(encoding='utf-8')
        self.assertIn("plugin_id not in ('muse', 'remote_mic', 'market', 'tide')", client_plg)

        # 3. MCP navigate tool + client app aliases
        mcp_src = (ROOT / 'xiaozhi-client' / 'thinksmart_client' / 'mcp.py').read_text(encoding='utf-8')
        self.assertIn("'photos', 'market', 'timer'", mcp_src)
        app_src = (ROOT / 'xiaozhi-client' / 'thinksmart_client' / 'app.py').read_text(encoding='utf-8')
        self.assertIn("'market': 'market'", app_src)
        self.assertIn("'金融行情': 'market'", app_src)
        self.assertIn("'market': '金融行情看板'", app_src)

        # 4. Muse hook handler + command JSON manifests
        hook_src = (ROOT / 'xiaozhi-client' / 'thinksmart_client' / 'muse_hook_handlers.py').read_text(encoding='utf-8')
        self.assertIn("('flip', 'classic', 'photo', 'market', 'muse', 'black', 'wake', 'off')", hook_src)
        self.assertIn("if saver == 'market' and not _plg_on('market'):", hook_src)
        self.assertIn("saver in ('flip', 'classic', 'photo', 'market')", hook_src)

        nav_cmd = json.loads((ROOT / 'configs' / 'etc' / 'musegadget' / 'commands.d' / 'thinksmart.device.navigate.json').read_text(encoding='utf-8'))
        self.assertIn('market', json.dumps(nav_cmd, ensure_ascii=False))
        disp_cmd = json.loads((ROOT / 'configs' / 'etc' / 'musegadget' / 'commands.d' / 'thinksmart.device.display.json').read_text(encoding='utf-8'))
        self.assertIn('market', json.dumps(disp_cmd, ensure_ascii=False))

        # 6. home_overlay.js night scrim, __tsOpenHomeMarket, about:blank teardown, plugins cleanup
        ov_src = (ROOT / 'monitor' / 'web' / 'home_overlay.js').read_text(encoding='utf-8')
        self.assertIn('#tsSaverLayer.night[data-style="market"]::after', ov_src)
        self.assertIn('__tsOpenHomeMarket', ov_src)
        self.assertIn("svMarketFrame.src = 'about:blank'", ov_src)
        self.assertIn("sty === 'market'", ov_src)

        # 7. home/web/index.html overlay mutual exclusion, Escape, syncOverlayOpenCls, openMarket
        home_html = (ROOT / 'home' / 'web' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('!marketFrame', home_html)
        self.assertIn("if (d.openMarket) { if (pluginOn('market')) openMarket(); }", home_html)
        self.assertIn("e.key === 'Escape' && marketFrame", home_html)
        self.assertIn("marketFrame.src = 'about:blank'", home_html)

    def test_admin_web_ui_market_fixes(self):
        admin_html = (ROOT / 'admin' / 'web' / 'index.html').read_text(encoding='utf-8')
        # Comment, preview button, enterkeyhint, initial placeholders
        self.assertIn('<!-- 金融行情 -->', admin_html)
        self.assertIn('id="mkSaverPreview"', admin_html)
        self.assertIn('enterkeyhint="search"', admin_html)
        self.assertIn('id="mkForget" hidden', admin_html)
        self.assertIn('<select class="sel" id="mkSource"><option value="">读取中…</option></select>', admin_html)
        # Mobile 2-row watch layout & touch hover fix
        self.assertIn('#mkWatch .mk-acts{flex:1 0 100%;justify-content:flex-end', admin_html)
        self.assertIn('@media(hover:none){#mkShelves .chip:not(.on):hover,#mkPick .chip:not(.on):hover', admin_html)
        # Global lifecycle hooks
        self.assertIn('marketUI.pending()', admin_html)
        self.assertIn('marketUI.onVisibility(false)', admin_html)
        self.assertIn('marketUI.onVisibility(true)', admin_html)
        self.assertIn('marketUI.refresh(true)', admin_html)
        self.assertIn('marketUI.reset()', admin_html)
        # api() external signal forwarding
        self.assertIn('const extSig = opts.signal;', admin_html)
        self.assertIn('netErr.aborted = cancelled;', admin_html)
        # marketUI internal safety contracts
        self.assertIn('const KEY_RE = /^[!-~]{8,512}$/;', admin_html)
        self.assertIn('const isKeyOp = x =>', admin_html)
        self.assertIn("const stale = d && typeof r.rev === 'number' && typeof d.rev === 'number' && r.rev < d.rev;", admin_html)
        self.assertIn('function cancelDrag()', admin_html)
        self.assertIn("window.addEventListener('blur', cancelDrag)", admin_html)
        self.assertIn("grip.addEventListener('lostpointercapture', dragEnd)", admin_html)
        self.assertIn("if (!('price' in a)) delete next.price;", admin_html)
        self.assertIn("if (!('prev' in a)) delete next.prev;", admin_html)
        self.assertIn('CSS.escape(focus[0])', admin_html)
        self.assertIn("if (action === 'toggle' && plgBusy) return;", admin_html)
        self.assertIn("'回去查看', () => go('market')", admin_html)
        self.assertIn("function _copyTextWithFallback(txt, okMsg, failMsg)", admin_html)


if __name__ == '__main__':
    unittest.main()
