#!/usr/bin/env python3
"""Regression suite r56: dynamic system timezone, DST alarms, global weather search, and TZ UIs."""
from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

_CAND_DEV = Path(__file__).resolve().parent.parent
REPO_DEV = _CAND_DEV if (_CAND_DEV / 'home' / 'thinksmart-home.py').exists() else Path('/nonexistent')
IS_DEVICE = Path('/usr/local/bin/thinksmart-home.py').exists() and not REPO_DEV.exists()


def _resolve(device_path: str, repo_rel: str) -> Path:
    dp = Path(device_path)
    rp = REPO_DEV / repo_rel
    if IS_DEVICE:
        return dp
    return rp if rp.exists() else dp


TZ_PY = _resolve('/usr/local/bin/thinksmart_tz.py', 'system/bin/thinksmart_tz.py')
NET_CTL = _resolve('/usr/local/sbin/thinksmart-net-ctl', 'system/sbin/thinksmart-net-ctl')
SUDOERS_NET = _resolve('/etc/sudoers.d/thinksmart-net-ctl', 'configs/etc/sudoers.d/thinksmart-net-ctl')
HOME_PY = _resolve('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py')
CLIENT_ROOT = Path('/opt/thinksmart/client/1.0.0-self') if IS_DEVICE else (REPO_DEV / 'xiaozhi-client')
ADMIN_PY = _resolve('/usr/local/bin/thinksmart-admin.py', 'admin/thinksmart-admin.py')
MONITOR_PY = _resolve('/usr/local/bin/thinksmart-monitor.py', 'monitor/thinksmart-monitor.py')
STUDY_PY = _resolve('/usr/local/bin/thinksmart-study.py', 'study/thinksmart-study.py')
FAST_TIME_PY = _resolve(
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/core/agent/fast_time.py',
    'xiaozhi-hub/main/xiaozhi-server/core/agent/fast_time.py',
)


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestTimezoneAndGlobalWeather(unittest.TestCase):
    def test_01_thinksmart_tz_validation_hot_reload_and_search(self):
        tz_mod = _load_mod('_r56_tz', TZ_PY)
        self.assertTrue(tz_mod.is_valid_timezone('Asia/Shanghai'))
        self.assertTrue(tz_mod.is_valid_timezone('America/Toronto'))
        self.assertTrue(tz_mod.is_valid_timezone('America/Argentina/Buenos_Aires'))
        self.assertTrue(tz_mod.is_valid_timezone('UTC'))
        for bad in ('', None, 123, '../etc/passwd', 'America/Toronto;id', 'Asia Shanghai', 'Mars/Olympus', 'A' * 80):
            self.assertFalse(tz_mod.is_valid_timezone(bad), f'should reject {bad!r}')

        self.assertTrue(tz_mod.is_china_timezone('Asia/Shanghai'))
        self.assertTrue(tz_mod.is_china_timezone('Asia/Urumqi'))
        self.assertFalse(tz_mod.is_china_timezone('America/Toronto'))
        self.assertFalse(tz_mod.is_china_timezone('Europe/London'))

        # Hot reload from /etc/localtime symlink, /etc/timezone fallback, and TZ env override
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            lt_p = td_p / 'localtime'
            tz_p = td_p / 'timezone'
            lt_p.symlink_to('/usr/share/zoneinfo/America/Toronto')
            with (
                mock.patch.object(tz_mod, 'LOCALTIME_PATH', lt_p),
                mock.patch.object(tz_mod, 'TIMEZONE_PATH', tz_p),
                mock.patch.dict(os.environ, {'TZ': ''}),
            ):
                os.environ.pop('TZ', None)
                self.assertEqual(tz_mod.read_system_timezone_name(), 'America/Toronto')
                self.assertEqual(tz_mod.get_local_tz().key, 'America/Toronto')
                # Swap symlink cleanly -> hot picked up on next read
                lt_p.unlink()
                lt_p.symlink_to('/usr/share/zoneinfo/Europe/London')
                self.assertEqual(tz_mod.read_system_timezone_name(), 'Europe/London')
                # Broken/missing symlink falls back to /etc/timezone
                lt_p.unlink()
                tz_p.write_text('Australia/Sydney\n', encoding='utf-8')
                self.assertEqual(tz_mod.read_system_timezone_name(), 'Australia/Sydney')
                # Explicit $TZ takes precedence for isolated tests
                with mock.patch.dict(os.environ, {'TZ': ':America/New_York'}):
                    self.assertEqual(tz_mod.read_system_timezone_name(), 'America/New_York')

        # Curated Chinese/English search + full IANA fallback
        zh_hits = tz_mod.search_timezones('多伦多', limit=5)
        self.assertGreaterEqual(len(zh_hits), 1)
        self.assertEqual(zh_hits[0]['timezone'], 'America/Toronto')
        en_hits = tz_mod.search_timezones('Toronto', limit=5)
        self.assertEqual(en_hits[0]['timezone'], 'America/Toronto')
        iana_hits = tz_mod.search_timezones('Pacific/Fiji', limit=5)
        self.assertTrue(any(h['timezone'] == 'Pacific/Fiji' for h in iana_hits), iana_hits)

        winter_ts = dt.datetime(2026, 1, 15, 12, 0, tzinfo=ZoneInfo('UTC')).timestamp()
        summer_ts = dt.datetime(2026, 7, 15, 12, 0, tzinfo=ZoneInfo('UTC')).timestamp()
        win_i = tz_mod.format_tz_info('America/Toronto', now_ts=winter_ts)
        sum_i = tz_mod.format_tz_info('America/Toronto', now_ts=summer_ts)
        self.assertEqual(win_i['offset'], 'UTC-05:00')
        self.assertFalse(win_i['dst'])
        self.assertFalse(win_i['china_holiday'])
        self.assertEqual(sum_i['offset'], 'UTC-04:00')
        self.assertTrue(sum_i['dst'])

    def test_02_alarms_dst_and_timezone_switch(self):
        script = r"""
import datetime as dt, json, os, pathlib, tempfile, time
from unittest import mock
from zoneinfo import ZoneInfo

sys_bin = __import__('os').environ['R56_SYS_BIN']
import sys
sys.path.insert(0, sys_bin)
sys.path.insert(0, __import__('os').environ['R56_CLI_ROOT'])
import thinksmart_tz
from thinksmart_client import alarms, workdays

with tempfile.TemporaryDirectory() as td:
    td_p = pathlib.Path(td)
    lt_p = td_p / 'localtime'
    tz_p = td_p / 'timezone'
    lt_p.symlink_to('/usr/share/zoneinfo/America/Toronto')

    with mock.patch.object(thinksmart_tz, 'LOCALTIME_PATH', lt_p), \
         mock.patch.object(thinksmart_tz, 'TIMEZONE_PATH', tz_p):
        os.environ.pop('TZ', None)
        tor = ZoneInfo('America/Toronto')

        # 1. Spring forward 2026-03-08 (23-hour day): daily 07:00 stays 07:00 local!
        base_spring = dt.datetime(2026, 3, 7, 6, 0, tzinfo=tor).timestamp()
        t_7_est = alarms.next_time({'type': 'daily'}, '07:00', alarms._local_dt(base_spring))
        assert (t_7_est.hour, t_7_est.minute, t_7_est.day) == (7, 0, 7), t_7_est
        t_7_edt = alarms.next_time({'type': 'daily'}, '07:00', t_7_est)
        assert (t_7_edt.hour, t_7_edt.minute, t_7_edt.day) == (7, 0, 8), t_7_edt
        assert round(t_7_edt.timestamp() - t_7_est.timestamp()) == 23 * 3600

        # 2. Spring forward gap time 02:30 -> normalized once cleanly, never lost
        gap_before = dt.datetime(2026, 3, 8, 1, 30, tzinfo=tor)
        t_gap = alarms.next_time({'type': 'daily'}, '02:30', gap_before)
        assert t_gap.date() == dt.date(2026, 3, 8) and t_gap.hour == 3 and t_gap.minute == 30, t_gap
        t_post_gap = alarms.next_time({'type': 'daily'}, '02:30', t_gap)
        assert (t_post_gap.date(), t_post_gap.hour, t_post_gap.minute) == (dt.date(2026, 3, 9), 2, 30), t_post_gap

        # 3. Fall back 2026-11-01 (25-hour day): 07:00 stays 07:00 local
        t_oct31 = dt.datetime(2026, 10, 31, 7, 0, tzinfo=tor)
        t_nov01 = alarms.next_time({'type': 'daily'}, '07:00', t_oct31)
        assert (t_nov01.hour, t_nov01.minute, t_nov01.day) == (7, 0, 1), t_nov01
        assert round(t_nov01.timestamp() - t_oct31.timestamp()) == 25 * 3600

        # 4. Fall back ambiguous 01:30 must trigger once (EDT fold=0), not twice!
        before_ambig = dt.datetime(2026, 11, 1, 0, 50, tzinfo=tor)
        t_amb1 = alarms.next_time({'type': 'daily'}, '01:30', before_ambig)
        assert t_amb1.fold == 0 and t_amb1.utcoffset() == dt.timedelta(hours=-4), t_amb1
        second_120 = dt.datetime(2026, 11, 1, 1, 20, fold=1, tzinfo=tor)
        t_amb2 = alarms.next_time({'type': 'daily'}, '01:30', second_120)
        assert t_amb2.date() == dt.date(2026, 11, 2), t_amb2

        # 5. Overseas workdays ignores China weekend makeup workdays
        assert workdays.is_workday(dt.date(2026, 10, 10), china_schedule=True) is True   # 国庆调休周六
        assert workdays.is_workday(dt.date(2026, 10, 10), china_schedule=False) is False
        oct9_fri = dt.datetime(2026, 10, 9, 10, 0, tzinfo=tor)
        t_ov = alarms.next_time({'type': 'workdays'}, '08:00', oct9_fri)
        assert t_ov.date() == dt.date(2026, 10, 12), t_ov   # Monday, skips Sat/Sun

        # 6. Switching timezone from Asia/Shanghai -> America/Toronto recomputes saved repeating alarms
        lt_p.unlink()
        lt_p.symlink_to('/usr/share/zoneinfo/Asia/Shanghai')
        al_dir = td_p / 'al_store'
        clock_val = [dt.datetime(2026, 6, 1, 12, 0, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()]
        store = alarms.Alarms(directory=al_dir, clock=lambda: clock_val[0])
        it = store.create('alarm', label='早起', time='07:00', repeat={'type': 'daily'})
        sh_at = it['at']
        assert dt.datetime.fromtimestamp(sh_at, ZoneInfo('Asia/Shanghai')).hour == 7
        lt_p.unlink()
        lt_p.symlink_to('/usr/share/zoneinfo/America/Toronto')
        moved = store.recompute_for_timezone(clock_val[0])
        assert moved is True
        tor_at = store.items[0]['at']
        assert tor_at != sh_at
        tor_dt = dt.datetime.fromtimestamp(tor_at, tor)
        assert (tor_dt.hour, tor_dt.minute) == (7, 0)
        saved = json.loads((al_dir / 'alarms.json').read_text('utf-8'))
        assert saved.get('timezone') == 'America/Toronto'
print('R56_ALARMS_OK')
"""
        cli_py = '/opt/thinksmart/client/current/.venv/bin/python'
        py_bin = cli_py if (IS_DEVICE and os.path.exists(cli_py)) else sys.executable
        r = subprocess.run(
            [py_bin, '-B', '-c', script],
            env={**os.environ, 'R56_SYS_BIN': str(TZ_PY.parent), 'R56_CLI_ROOT': str(CLIENT_ROOT)},
            capture_output=True, text=True, timeout=25,
        )
        self.assertEqual(r.returncode, 0, r.stderr or r.stdout)
        self.assertIn('R56_ALARMS_OK', r.stdout)

    def test_03_home_tz_calendar_and_global_weather_search(self):
        script = r"""
import asyncio, datetime as dt, importlib.util, json, os, pathlib, sys, tempfile, time
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.environ['R56_SYS_BIN'])
import thinksmart_tz

spec = importlib.util.spec_from_file_location('ts_home_r56', os.environ['R56_HOME_PY'])
hm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hm)

with tempfile.TemporaryDirectory() as td:
    td_p = pathlib.Path(td)
    lt_p = td_p / 'localtime'
    tz_p = td_p / 'timezone'
    # 2026-10-10 23:00 in Toronto == 2026-10-11 11:00 in Shanghai!
    lt_p.symlink_to('/usr/share/zoneinfo/America/Toronto')

    with mock.patch.object(thinksmart_tz, 'LOCALTIME_PATH', lt_p), \
         mock.patch.object(thinksmart_tz, 'TIMEZONE_PATH', tz_p), \
         mock.patch.object(hm, 'STATE', td_p), \
         mock.patch.object(hm, 'CONFIG_PATH', td_p / 'config.json'):
        os.environ.pop('TZ', None)
        hm._MONTH_CACHE.clear()
        hm._TODAY_CACHE.clear()
        hm._COMING_CACHE.clear()

        # Verify remind_next across DST (2026-03-07 07:00 EST -> 2026-03-08 07:00 EDT)
        due0 = dt.datetime(2026, 3, 7, 7, 0, tzinfo=ZoneInfo('America/Toronto')).timestamp()
        due1 = hm.remind_next(due0, 'daily')
        d1 = dt.datetime.fromtimestamp(due1, ZoneInfo('America/Toronto'))
        assert (d1.hour, d1.minute, d1.day) == (7, 0, 8), d1

        # Verify Toronto vs Shanghai cross-day & China holiday isolation
        if hm.HolidayUtil is not None:
            class _FakeDt(dt.datetime):
                @classmethod
                def now(cls, tz=None):
                    fixed = dt.datetime(2026, 10, 10, 23, 0, tzinfo=ZoneInfo('America/Toronto'))
                    return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)
            orig_dt = hm.dt.datetime
            hm.dt.datetime = _FakeDt
            try:
                ti_tor = hm.today_info()
                assert ti_tor['date'] == '2026-10-10', ti_tor
                assert not any('调休' in t.get('text', '') for t in ti_tor['tags']), ti_tor
                lt_p.unlink()
                lt_p.symlink_to('/usr/share/zoneinfo/Asia/Shanghai')
                ti_sh = hm.today_info()
                assert ti_sh['date'] == '2026-10-11', ti_sh
                assert any('调休' in t.get('text', '') or '周末' in str(ti_sh) for t in ti_sh['tags']) or hm._is_workday(dt.date(2026, 10, 10))
            finally:
                hm.dt.datetime = orig_dt

        # Global weather search: unconfigured -> builtin explicit reason; configured -> Toronto & dedup London GB vs CA
        w = hm.Weather()
        async def _check_weather():
            with mock.patch.object(hm, 'weather_credentials', return_value=(None, None)), \
                 mock.patch.object(hm, 'qweather_jwt_fast', return_value=False):
                items, src, reason = await w.search_cities_ex(None, 'Toronto')
                assert items == [] and src == 'builtin' and reason == 'unconfigured', (items, src, reason)
                items_bj, src_bj, reason_bj = await w.search_cities_ex(None, 'beijing')
                assert len(items_bj) >= 1 and src_bj == 'builtin' and reason_bj == 'unconfigured'

            class _FakeResp:
                def __init__(self, payload):
                    self.status = 200
                    self._raw = json.dumps(payload).encode('utf-8')
                    class _Content:
                        def __init__(self, b):
                            self._b = b
                        async def read(self, _n=-1):
                            out, self._b = self._b, b''
                            return out
                    self.content = _Content(self._raw)
                async def __aenter__(self): return self
                async def __aexit__(self, *a): return False

            class _FakeSess:
                def get(self, url, **_kw):
                    return _FakeResp({
                        'code': '200',
                        'location': [
                            {'id': 'GB101', 'name': '伦敦', 'adm1': '英格兰', 'adm2': '大伦敦', 'country': '英国', 'lat': '51.5', 'lon': '-0.1'},
                            {'id': 'CA102', 'name': '伦敦', 'adm1': '安大略', 'adm2': '米德尔塞克斯', 'country': '加拿大', 'lat': '42.98', 'lon': '-81.25'},
                            {'id': 'CA103', 'name': '多伦多', 'adm1': '安大略', 'adm2': '多伦多', 'country': '加拿大', 'lat': '43.65', 'lon': '-79.38'},
                        ],
                    })

            with mock.patch.object(hm, 'weather_credentials', return_value=('geo.example.com', 'testkey123')), \
                 mock.patch.object(hm, 'qweather_jwt_fast', return_value=False):
                items_q, src_q, reason_q = await w.search_cities_ex(_FakeSess(), 'London')
                assert src_q == 'qweather' and reason_q == '', (items_q, src_q, reason_q)
                assert [it['id'] for it in items_q] == ['GB101', 'CA102', 'CA103'], items_q
                assert items_q[1]['sub'] != items_q[0]['sub']
        asyncio.run(_check_weather())
print('R56_HOME_OK')
"""
        r = subprocess.run(
            [sys.executable, '-B', '-c', script],
            env={**os.environ, 'R56_SYS_BIN': str(TZ_PY.parent), 'R56_HOME_PY': str(HOME_PY)},
            capture_output=True, text=True, timeout=25,
        )
        self.assertEqual(r.returncode, 0, r.stderr or r.stdout)
        self.assertIn('R56_HOME_OK', r.stdout)

    def test_04_net_ctl_and_sudoers_timezone_security(self):
        # Invalid timezone rejected even in test mode
        bad = subprocess.run(
            [sys.executable, '-B', str(NET_CTL), 'set-timezone'],
            input=json.dumps({'timezone': '../etc/passwd'}),
            env={**os.environ, 'TS_NET_CTL_NO_SYSTEMCTL': '1'},
            capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(bad.returncode, 0)
        bj = json.loads(bad.stdout.strip().splitlines()[-1])
        self.assertFalse(bj['ok'])

        good = subprocess.run(
            [sys.executable, '-B', str(NET_CTL), 'set-timezone'],
            input=json.dumps({'timezone': 'America/Toronto'}),
            env={**os.environ, 'TS_NET_CTL_NO_SYSTEMCTL': '1'},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        gj = json.loads(good.stdout.strip().splitlines()[-1])
        self.assertTrue(gj['ok'])
        self.assertEqual(gj['timezone'], 'America/Toronto')
        self.assertIn('多伦多', gj['label'])

        get_r = subprocess.run(
            [sys.executable, '-B', str(NET_CTL), 'get-timezone'],
            input='{}',
            env={**os.environ, 'TS_NET_CTL_NO_SYSTEMCTL': '1'},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(get_r.returncode, 0, get_r.stdout + get_r.stderr)
        self.assertTrue(json.loads(get_r.stdout.strip().splitlines()[-1])['ok'])

        # Sudoers contains both old rules and new timezone commands
        sudo_txt = SUDOERS_NET.read_text('utf-8') if os.access(SUDOERS_NET, os.R_OK) else ''
        if sudo_txt:
            self.assertIn('/usr/local/sbin/thinksmart-net-ctl set-dns', sudo_txt)
            self.assertIn('/usr/local/sbin/thinksmart-net-ctl get-timezone', sudo_txt)
            self.assertIn('/usr/local/sbin/thinksmart-net-ctl set-timezone', sudo_txt)
        if os.geteuid() == 0 and shutil.which('visudo'):
            vr = subprocess.run(['visudo', '-c', '-q', '-f', str(SUDOERS_NET)], capture_output=True, text=True)
            self.assertEqual(vr.returncode, 0, vr.stderr)

    def test_05_hub_fast_time_and_frontend_syntax_and_markers(self):
        # Hub fast_time under America/Toronto answers Toronto time, and Beijing time directly (r57)
        if FAST_TIME_PY.exists():
            ft_py = str(FAST_TIME_PY)
            hub_root = str(FAST_TIME_PY.parents[2])
            probe = r"""
import os, sys
sys.path.insert(0, os.environ['R56_HUB_ROOT'])
sys.path.insert(0, os.environ['R56_SYS_BIN'])
os.environ['TZ'] = 'America/Toronto'
from core.agent import fast_time
assert fast_time.classify('现在几点') == 'time'
# 2026-12-12 Claude r57：不再交给大模型（它不知道设备在哪个时区），直接按北京时间回答
assert fast_time.classify('现在北京时间几点') == 'time_beijing'
assert fast_time.build_reply('time_beijing').startswith('北京时间现在是')
print('R56_FAST_TIME_OK')
"""
            r = subprocess.run(
                [sys.executable, '-B', '-c', probe],
                env={**os.environ, 'R56_HUB_ROOT': hub_root, 'R56_SYS_BIN': str(TZ_PY.parent)},
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r.returncode, 0, r.stderr or r.stdout)
            self.assertIn('R56_FAST_TIME_OK', r.stdout)

        # Check UI markers in settings + admin + worldclock + monitor
        v2_html = (_resolve('/opt/thinksmart/client/1.0.0-self/web/v2/index.html', 'xiaozhi-client/web/v2/index.html')).read_text('utf-8')
        v2_js = (_resolve('/opt/thinksmart/client/1.0.0-self/web/v2/settings.js', 'xiaozhi-client/web/v2/settings.js')).read_text('utf-8')
        wc_js = (_resolve('/usr/local/share/thinksmart-home/study_tools.js', 'home/web/study_tools.js')).read_text('utf-8')
        adm_html = (_resolve('/usr/local/share/thinksmart-admin/index.html', 'admin/web/index.html')).read_text('utf-8')
        mon_html = (_resolve('/usr/local/share/thinksmart-monitor/index.html', 'monitor/web/index.html')).read_text('utf-8')

        for marker in ('wxSourceHint', 'tzSearchInp', 'tzResults', 'maxlength="40"'):
            self.assertIn(marker, v2_html)
        for marker in ('wxSourceHint', 'loadTimezones', 'pick-tz', 'qweather_configured', 'city_id'):
            self.assertIn(marker, v2_js)
        self.assertIn('const WC_LOCAL_TZ =', wc_js)
        self.assertIn('wcServerLocalTz', wc_js)
        for marker in ('devTzFilter', 'devTzSel', 'btnApplyTz', 'api/timezones'):
            self.assertIn(marker, adm_html)
        self.assertNotIn("timeZone:'Asia/Shanghai'", mon_html)

        # JS syntax verification (node --check on device, jsc on macOS)
        node_bin = shutil.which('node')
        jsc_bin = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc'
        scripts_to_check = [('settings.js', v2_js), ('study_tools.js', wc_js)]
        for name, html in (('v2/index.html', v2_html), ('admin/index.html', adm_html), ('monitor/index.html', mon_html)):
            for idx, sc in enumerate(re.findall(r'<script[^>]*>(.*?)</script>', html, re.S)):
                if sc.strip():
                    scripts_to_check.append((f'{name}#{idx}', sc))
        if node_bin:
            for lbl, src in scripts_to_check:
                with tempfile.NamedTemporaryFile('w', suffix='.js', encoding='utf-8') as tf:
                    tf.write(src)
                    tf.flush()
                    rn = subprocess.run([node_bin, '--check', tf.name], capture_output=True, text=True)
                    self.assertEqual(rn.returncode, 0, f'{lbl}: {rn.stderr}')
        elif os.path.exists(jsc_bin):
            for lbl, src in scripts_to_check:
                with tempfile.NamedTemporaryFile('w', suffix='.js', encoding='utf-8') as tf:
                    tf.write(src)
                    tf.flush()
                    rj = subprocess.run([jsc_bin, '-e', f'new Function(read({tf.name!r}));'], capture_output=True, text=True)
                    self.assertEqual(rj.returncode, 0, f'{lbl}: {rj.stdout} {rj.stderr}')


if __name__ == '__main__':
    unittest.main(verbosity=2)
