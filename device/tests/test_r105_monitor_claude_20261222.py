#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-22 Claude（r105）：服务器监控深度检查补上的漏洞。

- 面板自己断了、重启了，不再记成「8 台全部离线」；单台断了要满一分钟才告警。
- 面板连不上时，语音、Muse、卡片都说明这是多久以前的数据，并说出连不上的原因。
- 自动续费的服务器到期前不再报红；备注里删掉的价格、到期跟着消失；认得更多货币和哪吒自己的写法。
- 没写流量配置、主服务器不叫「美国优化」的人，屏幕和语音也对得上自己的机器。
- 面板的探测间隔不是默认 30 秒时，延时曲线不再把中间空着的分钟当成丢包。
- 同一件事只往手机推一次；后台的「测试」真的连一次实时数据，台数是现在的台数。

全部用演示数据，不碰设备和网络。
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
DEV = HERE.parent
if (DEV / 'admin' / 'thinksmart-admin.py').is_file():      # 在仓库里跑：默认测仓库里的文件
    os.environ.setdefault('ADMIN_PY', str(DEV / 'admin' / 'thinksmart-admin.py'))
    os.environ.setdefault('ADMIN_HTML', str(DEV / 'admin' / 'web' / 'index.html'))
for p in ('system/bin', 'kiosk', 'xiaozhi-client'):
    if (DEV / p).is_dir():
        sys.path.insert(0, str(DEV / p))
sys.path.insert(0, str(HERE))

import test_admin_20261120 as adm  # noqa: E402
from aiohttp import web  # noqa: E402
from test_r101_photo_frame_claude_20261222 import fn, run_js  # noqa: E402
from thinksmart_client import bridge, mcp, muse_proactive  # noqa: E402
import thinksmart_muse_ops as ops  # noqa: E402


def first(*names: str) -> Path:
    return next(p for p in (Path(n) if n.startswith('/') else DEV / n for n in names) if p.is_file())


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = sys.modules[name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = load('ts_monitor_r105', first('monitor/thinksmart-monitor.py', '/usr/local/bin/thinksmart-monitor.py'))
PAGE = first('monitor/web/index.html', '/usr/local/share/thinksmart-monitor/index.html').read_text('utf-8')
OVERLAY = first('monitor/web/home_overlay.js', '/usr/local/share/thinksmart-monitor/home_overlay.js').read_text('utf-8')

FLEET = [(3, '洛杉矶主力', 'us'), (28, '圣何塞备用', 'us'), (12, '东京一号', 'jp'), (6, '伦敦小鸡', 'gb'),
         (4, '巴黎服务器', 'fr'), (15, '法兰克福', 'de'), (21, '新加坡', 'sg'), (10, '胡志明', 'vn')]
CST = dt.timezone(dt.timedelta(hours=8))
ZERO = '0001-01-01T00:00:00Z'


def day(n: float) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=n)).strftime('%Y-%m-%dT%H:%M:%S.000Z')


def note(price='$49', cycle='Year', end=300, auto=False, vol='1TB', **plan) -> str:
    bill = {'startDate': '2026-01-21T00:00:00.000Z', 'endDate': end if isinstance(end, str) else day(end), 'cycle': cycle, 'amount': price}
    return json.dumps({'billingDataMod': {**bill, **({'autoRenewal': '1'} if auto else {})}, 'planDataMod': {'bandwidth': '1Gbps', 'trafficVol': vol, **plan}})


def frame(quiet=(), notes=None, fleet=FLEET, disks=None) -> dict:
    """一帧面板数据。quiet：{编号: 已经几秒没上报}，或者一个数（全部）；'zero' 是面板刚重启时的零时间。
    notes：{编号: 备注}，别的用默认备注；False 是连上以后不带备注的那些帧。"""
    now = time.time()
    rows = []
    for sid, name, cc in fleet:
        lag = quiet if not isinstance(quiet, (dict, tuple)) else dict(quiet).get(sid, 1.0)
        zero = lag == 'zero'
        rows.append({'id': sid, 'name': name, 'country_code': cc, 'display_index': 100 - sid,
                     'last_active': ZERO if zero else dt.datetime.fromtimestamp(now - lag, CST).isoformat(),
                     'host': {} if zero else {'platform': 'debian', 'cpu': ['Demo 2 Virtual Core'], 'mem_total': 2 << 30, 'disk_total': 40 << 30},
                     'state': {} if zero else {'cpu': 5, 'mem_used': 1 << 29, 'disk_used': int((disks or {}).get(sid, 0.3) * (40 << 30)),
                                               'net_in_transfer': 10 ** 11, 'net_out_transfer': 10 ** 11, 'uptime': 999},
                     **({} if notes is False else {'public_note': (notes or {}).get(sid, note())})})
    return {'now': int(now * 1000), 'online': 1, 'servers': rows}


class Case(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = Path(td.name)
        for p in (mock.patch.object(M, 'probe_local_links', lambda **_: []), mock.patch.dict(os.environ, {'NEZHA_HOST': 'panel.example.net'})):
            p.start()
            self.addCleanup(p.stop)

    def monitor(self, traffic=None, seed=None):
        (self.dir / 'servers.json').write_text(json.dumps(seed or []), 'utf-8')
        if traffic:
            (self.dir / 'traffic.json').write_text(json.dumps(traffic), 'utf-8')
        m = M.Monitor(self.dir, state_dir=self.dir, auto_discover=True)
        m.connected = True
        return m

    @staticmethod
    def alive(m):
        return {s['id']: s['alive'] for s in m.servers}

    @staticmethod
    def log(m):
        return [(e['type'], e['name']) for e in m.snapshot()['events']]


class Outages(Case):
    def test_at_most_is_only_said_when_nobody_was_looking(self):
        now = time.time()
        span = {'from': '2026-12-01T00:00:00+08:00', 'to': '2027-01-01T00:00:00+08:00'}
        for last_look, approx in ((30, None), (3000, True)):   # the events file is only written when something happens
            (self.dir / 'events.json').write_text(json.dumps({'alive_state': {'6': {'alive': False, 'since': now - 4000}}, 'events': [], 'seen': now - 3900}), 'utf-8')
            (self.dir / 'traffic_ledger.json').write_text(json.dumps({'servers': {'3': {**span, 'updated_at': now - last_look}}}), 'utf-8')
            m = self.monitor()
            m.update(frame())
            self.assertEqual([(e['type'], e.get('approx')) for e in m._events], [('recovered', approx)], last_look)

    def test_one_silent_server_turns_red_after_a_minute(self):
        m = self.monitor()
        m.update(frame())
        m.update(frame({6: 25}))
        self.assertIs(self.alive(m)[6], False, '卡片马上变红')
        self.assertEqual(self.log(m), [], '短短一下不记')
        self.assertFalse(m.compute_badge()['bad'])
        self.assertIn('6', m.snapshot()['offline_since'])
        m.update(frame({6: 70}))
        b = m.compute_badge()
        self.assertEqual((b['text'], b['bad'], b['alert_names']), ('1离线', True, ['伦敦小鸡']))
        self.assertEqual(self.log(m), [('offline', '伦敦小鸡')])
        self.assertAlmostEqual(m._events[-1]['at'], time.time() - 70, delta=3, msg='从断的那一刻算起')
        m.update(frame())
        self.assertEqual(self.log(m)[0], ('recovered', '伦敦小鸡'))

    def test_the_whole_fleet_falling_silent_is_the_panel(self):
        m = self.monitor()
        m.update(frame())
        m.update(frame(25))
        self.assertEqual(set(self.alive(m).values()), {None})
        self.assertEqual((m.snapshot()['panel_gap']['count'], self.log(m)), (8, []))
        m._gap['since'] -= 45        # 45 秒以后
        m.update(frame(70))
        b = m.compute_badge()
        self.assertEqual((b['text'], b['amber'], b['bad'], b['alert_kind']), ('面板异常', True, False, 'panel'))
        self.assertEqual(self.log(m), [('offline', '8 台服务器')], '只记一条，不是八条')
        say = M.build_voice_summary(m.snapshot(), '服务器怎么样')
        self.assertIn('多半是监控面板那边的问题', say)
        self.assertNotIn('离线', say)
        m._gap['since'] -= 630
        m.update(frame(700))
        self.assertTrue(m.compute_badge()['bad'], '超过 10 分钟才告警')
        m.update(frame({6: 30}))
        self.assertIsNone(self.alive(m)[6], '还没回来的那台先等一等')
        self.assertEqual(self.log(m)[0], ('recovered', '8 台服务器'))
        self.assertIsNone(m.snapshot()['panel_gap'])

    def test_a_restarted_panel_is_not_eight_dead_servers(self):
        m = self.monitor()
        m.update(frame())
        m.update(frame('zero'))
        self.assertEqual(set(self.alive(m).values()), {None})
        m.update(frame({6: 'zero'}))
        self.assertIsNone(self.alive(m)[6], '别的都回来了，这台再等三分钟')
        m._zero_since[6] -= 200
        m.update(frame({6: 'zero'}))
        self.assertIs(self.alive(m)[6], False)
        self.assertEqual(self.log(m), [('offline', '伦敦小鸡')])

    def test_old_records_of_a_panel_incident_become_one_line(self):
        t = time.time() - 9 * 86400
        evs = [{'type': k, 'id': sid, 'name': name, 'at': t + i + (2000 if k == 'recovered' else 0), **({'offline_at': t + i, 'duration_s': 2000} if k == 'recovered' else {})}
               for k in ('offline', 'recovered') for i, (sid, name, _) in enumerate(FLEET)]
        single = {'type': 'offline', 'id': 6, 'name': '伦敦小鸡', 'at': t + 90000}
        (self.dir / 'events.json').write_text(json.dumps({'alive_state': {'3': {'alive': True, 'since': t}, '6': 'broken'}, 'events': [*evs, single]}), 'utf-8')
        m = self.monitor(seed=[{'id': s, 'name': n} for s, n, _ in FLEET])
        self.assertEqual([(e['type'], e['name']) for e in m._events], [('offline', '8 台服务器'), ('recovered', '8 台服务器'), ('offline', '伦敦小鸡')])
        self.assertIn(3, m._alive_state, '一条坏记录不连累别的')

    def test_the_worst_problem_is_shown_first(self):
        m = self.monitor()
        m.update(frame({6: 90}, notes={12: note(end=9)}, disks={4: 0.95}))
        self.assertEqual(m.compute_badge()['text'], '1离线')
        m = self.monitor()
        m.update(frame(notes={12: note(end=9)}, disks={4: 0.95}))
        b = m.compute_badge()
        self.assertEqual((b['alert_kind'], b['alert_names']), ('disk', ['巴黎服务器']), '红的排在「9 天后到期」前面')
        m.update(frame(notes=False, disks={4: 0.905}))
        self.assertEqual(m.compute_badge()['alert_kind'], 'disk', '在线附近上下跳不反复')
        m.update(frame(notes=False, disks={4: 0.85}))
        self.assertEqual(m.compute_badge()['alert_kind'], 'expiry')


class Notes(Case):
    def test_renewing_servers_do_not_cry_wolf(self):
        m = self.monitor()
        m.update(frame(notes={3: note(end=2, auto=True)}))
        b = m.compute_badge()
        self.assertRegex(b['text'], r'^[12]天续费$')
        self.assertFalse(b['bad'])
        self.assertIn('自动续费', M.build_voice_summary(m.snapshot(), '有没有快到期的', 'expiry'))
        m.update(frame(notes={3: note(end=-3, auto=True)}))
        s = next(s for s in m.servers if s['id'] == 3)
        self.assertGreater(M._parse_billing_stamp(s['expires']), time.time() + 300 * 86400, '面板没改日期也顺延一年')
        m.update(frame(notes={3: note(end=2)}))
        self.assertTrue(m.compute_badge()['bad'], '要手动续的照样报红')

    def test_a_field_deleted_on_the_panel_goes_away(self):
        m = self.monitor(seed=[{'id': 4, 'name': '巴黎服务器', 'price': '€20', 'cycle': '年'}])
        m.update(frame())
        m.update(frame(notes={3: '', 4: ''}))
        got = {s['id']: s for s in m.servers}
        self.assertEqual((got[3].get('price'), got[3].get('expires')), (None, None))
        self.assertTrue(got[12].get('price'))
        m.update(frame(notes=False))
        self.assertTrue(next(s for s in m.servers if s['id'] == 12).get('price'), '后面的帧不带备注，不能当成删了')

    def test_nezha_ways_of_writing(self):
        tidy = lambda **k: {x: v for x, v in M._extract_note(note(**k)).items() if x in ('price', 'cycle', 'expires', 'traffic_limit')}
        self.assertEqual(tidy(price='0', end='0000-00-00T23:59:59+08:00', vol='1TB/Month'), {'price': '免费', 'traffic_limit': '1TB'})
        self.assertEqual(tidy(price='-1', end='0000-00-00T23:59:59+08:00', vol='500GB/月'), {'price': '按量付费', 'traffic_limit': '500GB'})
        self.assertEqual(tidy(end='2027-04-20T00:00:00.000Z'), {'price': '$49', 'cycle': 'Year', 'expires': '2027-04-20T00:00:00.000Z', 'traffic_limit': '1TB'})

    def test_more_currencies(self):
        bill = M.summarize_fleet_billing([{'name': 'a', 'price': p, 'cycle': c, 'alive': True} for p, c in (('$10', '月'), ('¥199', '年'), ('€36', '年'), ('HK$300', '年'), ('5000日元', '年'), ('免费', ''))])
        self.assertEqual(bill['other_year'], {'欧元': 36.0, '港币': 300.0})
        self.assertAlmostEqual(bill['usd_year'], 120)
        self.assertGreater(bill['equiv_cny_year'], 120 * 6 + 199 + 36 * 7 + 300 * .8 + 200)


class Answers(Case):
    def test_old_numbers_are_called_old(self):
        m = self.monitor()
        m.update(frame())
        m.connected, m.received_at = False, m.received_at - 1500
        m._last_upstream_err = 'WSServerHandshakeError'
        for q in ('服务器怎么样', '东京一号怎么样'):
            self.assertTrue(M.build_voice_summary(m.snapshot(), q).startswith('监控面板暂时连不上，这是 25 分钟前的情况：'), q)
        self.assertIn('WebSocket', m.snapshot()['upstream_reason'])
        self.assertEqual([M.upstream_reason(e) for e in ('ClientConnectorDNSError', 'TimeoutError', 'ClientConnectorCertificateError', 'JSONDecodeError', '')],
                         ['找不到这个面板网址', '面板一直没有回应', '面板网址的安全证书有问题', '这个网址回的不是哪吒面板的数据', ''])

    def test_servers_are_found_the_way_people_say_them(self):
        rows = [{'id': i, 'name': n, 'country': c} for i, n, c in FLEET]
        ask = lambda q, main=3: (M._match_server_by_query(rows, q, main) or {}).get('id')
        self.assertEqual([ask(q) for q in ('日本那台怎么样', '英国的', '主力流量', '美国的机器', '越南延迟', '胡志明', '火星')], [12, 6, 3, 3, 10, 10, None])
        self.assertEqual((ask('主力', 12), ask('美国的机器', 12)), (12, 3))
        # 面板按 IP 猜的国家会猜错：名字里写着的更准
        rows = [{'id': 3, 'name': '美国优化', 'country': 'us'}, {'id': 6, 'name': '美国小鸡', 'country': 'us'},
                {'id': 12, 'name': '日本绿云', 'country': 'jp'}, {'id': 15, 'name': '日本小鸡', 'country': 'gb'}]
        self.assertEqual([ask(q) for q in ('美小', '日小', '日本小鸡', '绿云', '美优', '英国那台')], [6, 15, 15, 12, 3, 15])

    def test_the_tunnel_has_a_name_everyone_understands(self):
        links = [{'id': 'tun_us', 'name': '美优隧道', 'status': 'ok', 'detail': '已连通'}, {'id': 'clash', 'name': 'Clash代理', 'status': 'ok', 'detail': '正常'}]
        for name, want in (('洛杉矶主力', '外网隧道'), ('美国优化线路', '美优隧道')):
            m = self.monitor()
            m.update(frame(fleet=[(3, name, 'us'), (12, '东京一号', 'jp')]))
            with mock.patch.object(M, 'probe_local_links', lambda **_: links):
                m._local_links_memo = (0.0, False, [])
                self.assertEqual([x['name'] for x in m.snapshot()['local_links']], [want, 'Clash代理'])

    def test_a_household_without_a_traffic_file(self):
        m = self.monitor()
        m.update(frame(fleet=[(7, '香港一号', 'hk'), (9, '东京二号', 'jp')]))
        s = m.snapshot()
        self.assertEqual((s['main_id'], s['quota_configured'], s['traffic']), (7, False, None))
        say = M.build_voice_summary(s, '服务器怎么样')
        self.assertNotIn('美国优化', say)
        self.assertNotIn('美优', say)

    def test_the_example_address_is_not_a_panel(self):
        m = self.monitor()
        (self.dir / 'config.json').write_text(json.dumps({'nezha_host': 'https://nezha.example.com'}), 'utf-8')
        m._override_cfg_path, m._override_checked = self.dir / 'config.json', -99.0
        self.assertFalse(m._has_configured_nezha())
        (self.dir / 'config.json').write_text(json.dumps({'nezha_host': 'https://status.example.org'}), 'utf-8')
        m._override_checked = -99.0
        self.assertTrue(m._has_configured_nezha())


class Lines(unittest.TestCase):
    """延时曲线。面板隔多久测一次由各家自己设，默认 30 秒测一次、两次存一个点。"""
    NOW = 1_797_000_000.0

    def line(self, step, change=None, lag=0.0):
        pts = [(self.NOW - lag - step * i, 80.0 + i % 7) for i in range(int(86400 / step))][::-1]
        pts = change(pts) if change else pts
        item = {'monitor_id': 1, 'monitor_name': '联通', 'server_id': 3,
                'created_at': [int(t * 1000) for t, _ in pts], 'avg_delay': [v for _, v in pts]}
        return M.normalize_server_service({'success': True, 'data': [item]}, now_ts=self.NOW)[0]

    def test_any_probe_interval(self):
        for step in (10, 20, 30, 60, 90, 120, 300, 600, 1200):
            with self.subTest(step=step):
                r = self.line(step)
                self.assertEqual((r['status'], r['loss_pct'], r['avail_pct'], r['stale']), ('ok', 0.0, 100.0, False))
                self.assertEqual([len(r['win'][w]['pts']) for w in ('1h', '6h')], [60, 72])
                self.assertIn(len(r['win']['24h']['pts']), (95, 96))

    def test_slow_probing_still_sees_trouble(self):
        fail = lambda n: lambda p: p[:-n] + [(t, 0.0) for t, _ in p[-n:]]  # noqa: E731
        self.assertEqual(self.line(300, fail(1))['status'], 'warn')
        self.assertEqual(self.line(300, fail(2))['status'], 'bad')
        high = self.line(300, lambda p: p[:-1] + [(p[-1][0], 900.0)])      # 只有一个点高，不算一直高
        self.assertEqual(high['status'], 'warn')
        gone = self.line(300, lambda p: [x for x in p if not 3600 < self.NOW - x[0] <= 10800])
        self.assertAlmostEqual(gone['win']['24h']['loss'], 8.0, delta=0.6)  # 断了两小时
        self.assertFalse(self.line(300, lag=290)['stale'])
        dead = self.line(300, lag=1800)
        self.assertEqual((dead['stale'], dead['status'], dead['latest_ms']), (True, 'bad', None))

    def test_a_dead_minute_counts_when_probing_fast(self):
        r = self.line(20, lambda p: [(t, 0.0 if 600 <= self.NOW - t < 900 else v) for t, v in p])   # 十分钟前断了五分钟
        self.assertAlmostEqual(r['loss_pct'], 8.3, delta=1.8)
        self.assertEqual(r['status'], 'bad')


class Phone(unittest.TestCase):
    def test_the_same_trouble_is_told_once(self):
        disk = {'bad': True, 'text': '磁盘92%', 'alert_kind': 'disk', 'alert_names': ['巴黎服务器']}
        self.assertEqual(muse_proactive._alert_id(disk), muse_proactive._alert_id({**disk, 'text': '磁盘93%'}))
        self.assertNotEqual(muse_proactive._alert_id(disk), muse_proactive._alert_id({**disk, 'alert_names': ['巴黎服务器', '东京一号']}))
        off = {'bad': True, 'text': '1离线', 'alert_kind': 'offline', 'alert_names': ['东京一号']}
        self.assertNotEqual(muse_proactive._alert_id(off), muse_proactive._alert_id({**off, 'alert_names': ['胡志明']}), '换了一台也要说')
        self.assertIn('巴黎服务器', muse_proactive._alert_text(disk, []))
        self.assertIn('多半是监控面板那边的问题', muse_proactive._alert_text({'text': '面板异常', 'alert_kind': 'panel', 'alert_names': ['8 台服务器']}, []))
        self.assertEqual(muse_proactive._alert_text({'text': '2天', 'alert_kind': 'expiry', 'alert_names': ['东京一号']}, []), '服务器续费提醒：东京一号 2天内到期。')

    def test_muse_hears_how_old_and_how_much(self):
        state = {'connected': False, 'age': 720, 'servers': [{'id': 3, 'name': '洛杉矶主力', 'alive': True}, {'id': 6, 'name': '伦敦小鸡', 'alive': False}],
                 'traffic': {'available': True, 'server_id': 3, 'used_bytes': 612e9, 'limit_bytes': 1e12, 'remaining_bytes': 388e9, 'to': '2027-01-16T00:00:00+08:00'},
                 'offline_since': {'6': 1797900000}}
        st, out = ops.format_monitor_nodes(state)
        self.assertEqual(st, 200)
        self.assertIn('12 分钟前', out['note'])
        self.assertEqual(out['nodes'][0]['quota'], {'used_gb': 612.0, 'limit_gb': 1000, 'left_gb': 388.0, 'until': '2027-01-16'})
        self.assertRegex(out['nodes'][1]['offline_since'], r'^\d{4}-\d\d-\d\d \d\d:\d\d$')
        st, out = ops.format_monitor_nodes({'connected': False, 'monitor_source': 'kuma', 'nezha_configured': False, 'servers': []}, kuma={'rows': [{'name': '博客', 'status': 0, 'ping': 12}], 'stale': False})
        self.assertEqual((st, out['services']), (200, [{'name': '博客', 'status': 'down', 'ping_ms': 12}]))

    def test_muse_can_compare_every_server(self):
        """「哪台延迟最低」 was answered from the first four servers only."""
        state = {'servers': [{'id': i, 'name': f'{i}号机', 'alive': i != 9} for i in range(1, 11)],
                 'isp_map': {str(i): {'联通': {'ms': 100.0 + i, 'loss': 0.0, 'status': 'ok', 'stale': False}} for i in range(1, 11)}}
        _, out = ops.format_monitor_nodes(state)
        self.assertEqual(out['nodes'][9]['latency_now'], {'联通': {'ms': 110.0, 'loss_pct': 0.0, 'status': 'ok'}})
        self.assertNotIn('latency_now', out['nodes'][8], '离线的没有现在的延迟')
        self.assertNotIn('latency', out)
        full = {str(i): {'carriers': [{'name': '北京联通', 'latest_ms': 100 + i}]} for i in range(1, 9)}
        _, out = ops.format_monitor_nodes(state, latency_data=full)
        self.assertEqual(len(out['latency']), 8)
        self.assertIn('统计：10号机。', out['latency_note'])
        _, out = ops.format_monitor_nodes(state, latency_data={**full, '10': full['1']})
        self.assertNotIn('latency_note', out)

    def test_a_broken_service_is_never_the_one_left_out(self):
        rows = [{'name': f'服务{i}', 'status': 0 if i == 90 else 1} for i in range(100)]
        _, out = ops.format_monitor_nodes({'nezha_configured': False, 'servers': []}, kuma={'rows': rows, 'stale': False})
        self.assertEqual((len(out['services']), out['services'][0]['name'], out['services'][1]['name']), (64, '服务90', '服务0'))
        self.assertIn('共 100 项服务', out['services_note'])

    def test_the_assistant_knows_the_names(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / 'servers.json'
            f.write_text(json.dumps([{'id': 1, 'name': '东京一号'}, {'id': 2}, 'x']), 'utf-8')
            tool = next(t for t in mcp.TOOLS if t.get('name') == 'self.server.status')
            self.assertNotRegex(json.dumps(tool, ensure_ascii=False), '绿云|小鸡|美国优化', '不写死某一家的机器名')
            with mock.patch.object(bridge, '_SERVER_LISTS', (str(f) + '.none', str(f))):
                self.assertTrue(bridge.with_server_names(tool)['description'].endswith('机器有：东京一号。'))
            with mock.patch.object(bridge, '_SERVER_LISTS', ()):
                self.assertIs(bridge.with_server_names(tool), tool)


class Admin(adm.Base):
    async def panel(self, *, live=2, svc=None, status=200, ws=101, location=''):
        app = web.Application()

        async def service(_):
            if location:
                return web.Response(status=302, headers={'Location': location})
            return web.json_response(svc if svc is not None else {'success': True, 'data': {'services': {'1': {}, '2': {}}}}, status=status) if svc != 'html' else web.Response(text='<html>', content_type='text/html')

        async def stream(req):
            if ws != 101:
                return web.Response(status=ws)
            w = web.WebSocketResponse()
            await w.prepare(req)
            self.assertEqual(req.headers.get('Origin'), f'http://{req.host}')
            # Like the real panel: it only ever sends, and never answers a close.
            with contextlib.suppress(ConnectionError):
                for _ in range(600):
                    await w.send_json({'now': 1, 'servers': [{'id': i} for i in range(live)]})
                    await asyncio.sleep(0.05)
            return w
        app.router.add_get('/api/v1/service', service)
        app.router.add_get('/api/v1/ws/server', stream)
        return await self.fake(app)

    async def try_panel(self, host):
        r = await self.client.post('/admin/api/settings/test', json={'kind': 'nezha', 'nezha_host': host, 'nezha_proxy': ''}, headers=self.hdr())
        j = await r.json()
        return r.status, j.get('message') or j.get('error')

    async def test_the_test_button_tries_what_the_screen_needs(self):
        await self.login()
        t0 = time.monotonic()
        st, msg = await self.try_panel(await self.panel() + '/dashboard/?tab=1')
        self.assertEqual(st, 200, msg)
        self.assertLess(time.monotonic() - t0, 3)
        self.assertIn('2 台服务器、2 个监控项', msg)
        for want, kw in (('允许游客访问', {'svc': {'success': False, 'error': 'ApiErrorUnauthorized'}}), ('放行 WebSocket', {'ws': 403}), ('对游客隐藏', {'live': 0}),
                         ('不是哪吒面板的数据', {'svc': 'html'}), ('改成 https:// 开头', {'location': 'https://panel.example.net/api/v1/service'}), ('不是哪吒面板', {'status': 404})):
            st, msg = await self.try_panel(await self.panel(**kw))
            self.assertGreaterEqual(st, 400, (want, msg))
            self.assertIn(want, msg)
        st, msg = await self.try_panel('https://nezha.example.com')
        self.assertEqual((st, msg), (400, '先填上哪吒面板的地址'))

    async def test_only_the_front_part_of_the_address_is_kept(self):
        await self.login()
        file = self.tmp / 'mon-state/config.json'

        async def save(host, status=200):
            r = await self.client.post('/admin/api/settings/extra', json={'monitor_source': 'nezha', 'nezha_host': host}, headers=self.hdr())
            self.assertEqual(r.status, status, await r.text())
            return json.loads(file.read_text('utf-8')) if file.exists() else {}
        self.assertEqual((await save('panel.example.net:8443/dashboard/'))['nezha_host'], 'https://panel.example.net:8443')
        await save('http://127.0.0.1:8008', 400)
        await save('http://localhost:8008', 400)
        self.assertNotIn('nezha_host', await save(''), '清空就是没填，不存示例网址')

    async def test_the_page_shows_what_the_monitor_sees_now(self):
        await self.login()
        health = {}
        app = web.Application()
        app.router.add_get('/api/health', lambda _r: web.json_response(health))
        adm.A.MONITOR_API = await self.fake(app)

        async def seen(**h):
            health.clear()
            health.update(h)
            ex = (await (await self.client.get('/admin/api/settings', headers=self.hdr())).json())['extra']
            return ex['nezha_state'], ex['nezha_servers'], ex['nezha_reason']
        self.assertEqual(await seen(ok=True, connected=False, servers=8), ('ok', 8, ''))
        self.assertEqual(await seen(connected=False, configured=True, servers=8, reason='面板一直没有回应'), ('down', 8, '面板一直没有回应'))
        self.assertEqual(await seen(connected=False, configured=False, servers=0, reason=''), ('unset', 0, ''))
        self.assertEqual(await seen(connected=True, configured=True, servers=0, reason=''), ('empty', 0, ''))
        self.assertEqual((await seen())[0], 'off')


class Page(unittest.TestCase):
    def test_nothing_belongs_to_one_household(self):
        script = '\n'.join(re.findall(r'<script[^>]*>(.*?)</script>', PAGE, re.S))
        self.assertNotRegex(script, r'server_id\s*===\s*3|\bid\s*===\s*3\b|USD_CNY')
        self.assertIn('main_id', script)
        for word in ('还没有连接服务器面板', '连不上服务器面板', '面板连上了，但没有看到服务器'):
            self.assertIn(word, script)

    def test_page_and_monitor_count_money_alike(self):
        table = re.search(r'^const CURRENCIES=\[.*?^\];', PAGE, re.S | re.M).group(0)
        got = run_js(self, table.replace('const CURRENCIES', 'var CURRENCIES') + '\nglobalThis.out=CURRENCIES.map(c=>c[2])')
        self.assertEqual(got, [c[2] for c in M.PRICE_CURRENCIES])

    def test_days_left_and_line_names(self):
        rank = re.search(r'^const CARRIER_RANK=.*$', PAGE, re.M).group(0)
        got = run_js(self, '\n'.join([rank, fn(PAGE, 'expireDays'), fn(PAGE, 'lineKey'), """
            const d=n=>new Date(Date.now()+n*86400000).toISOString();
            globalThis.out=[expireDays(d(0.4)),expireDays(d(9.2)),expireDays(d(-0.1)),expireDays(''),expireDays('长期'),
                            lineKey('上海联通'),lineKey('Cloudflare DNS'),lineKey('')];"""]))
        self.assertEqual(got, [1, 10, -1, None, None, '联通', 'Cloudflare', '线路'])

    def test_long_names_and_tags_fit(self):
        self.assertIn('流量与最近到期</small><strong>剩 ≈ ${esc(remGb)}</strong>', PAGE, '名字在上面一行写过了，再写一遍就挤掉单位')
        self.assertIn("if(pb.two)setTwoPart(pt,pb.two[0],pb.two[1])", PAGE)
        self.assertRegex(PAGE, r'\.fl-row \.plan-tag > \.fl-sep \{ display: none; \}')
        got = run_js(self, fn(PAGE, 'fmtQuotaRem') + '\nglobalThis.out=[999.8e9,999.4e9,764e9,99.94e9,2.97e12].map(fmtQuotaRem)')
        self.assertEqual(got, ['1.00 TB', '999 GB', '764 GB', '99.9 GB', '2.97 TB'])

    def test_records_share_one_pill(self):
        self.assertIn('恢复上报（中断${dur}）', PAGE)
        self.assertIn('同时没有上报', PAGE)

    def test_the_detail_window_labels_old_numbers(self):
        self.assertIn("s.alive===false?'离线前的资源与负载':'资源与系统负载'", PAGE)
        self.assertIn('!fresh?lostText(lastData)', PAGE)
        self.assertIn("live?full(v,true):fresh&&known?'0 B/s':'—'", PAGE)

    def test_portrait_cards_have_room_for_the_device_font(self):
        """设备字体比电脑上的高：竖版右上两个小标签叠过 2px。"""
        css = PAGE[PAGE.index('Claude r105：竖版卡片用设备上的字体排时'):][:700]
        for rule in ('.lamp { height: 24px; align-self: flex-start; }', '.billing .plan-tag { line-height: 18px;', '.quota-track { margin-top: 4px; }'):
            self.assertIn(rule, css)

    def test_the_voice_card_has_a_third_colour(self):
        self.assertIn('.rc .nodes .na i{', OVERLAY)
        self.assertIn("x.alive === false ? 'off' : 'na'", OVERLAY)


if __name__ == '__main__':
    unittest.main(verbosity=1)
