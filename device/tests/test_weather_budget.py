"""QWeather request regression tests. Fake upstream, local clock and private ledger."""
from __future__ import annotations

import asyncio
from collections import Counter
import datetime as dt
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

DEV = Path(__file__).resolve().parents[1]
HOME = DEV / 'home' / 'thinksmart-home.py'
HTML = DEV / 'home' / 'web' / 'index.html'
if not HOME.is_file():
    HOME = Path('/usr/local/bin/thinksmart-home.py')
    HTML = Path('/usr/local/share/thinksmart-home/index.html')
sys.path.insert(0, str(DEV / 'system' / 'bin'))


class WeatherBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        spec = importlib.util.spec_from_file_location('home_weather_budget', HOME)
        m = self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        m.STATE = Path(tmp.name)
        self.path = m.STATE / 'qweather-usage.json'
        m.weather_credentials = lambda: ('test.invalid', 'fake')
        m.qweather_jwt_fast = AsyncMock(return_value=None)
        m.qweather_headers = lambda key: ({'X-QW-Api-Key': key}, False)
        m._qw_jwt_cfg = lambda: None
        m._qw_jwt_configured = lambda: False
        m.weather_cities = lambda: ['北京', '上海']
        m.load_config = lambda: {'city': '北京', 'extra_cities': ['上海']}
        m.get_config_city = lambda: '北京'
        m._local_tz = lambda: dt.timezone.utc
        self.elapsed = 0
        self.calls = Counter()
        test = self

        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(test.epoch(), tz)

        m.dt = SimpleNamespace(datetime=Clock, timedelta=dt.timedelta)
        m.time = SimpleNamespace(time=self.epoch, monotonic=lambda: self.elapsed + 1000)
        self.weather = m.Weather()

    def epoch(self):
        return 1798243200 + self.elapsed

    def get(self, url, **kwargs):
        path = urlsplit(url).path
        self.calls[path] += 1
        fixtures = {
            '/geo/v2/city/lookup': {'location': [{'id': '123', 'name': '北京', 'lat': '39', 'lon': '116', 'tz': 'UTC'}]},
            '/v7/weather/now': {'now': {'temp': '3', 'text': '晴'}},
            '/v7/weather/7d': {'daily': [{'tempMax': '5'}] * 7},
            '/v7/weather/24h': {'hourly': [{'fxTime': '2026-12-26T12:00Z'}] * 24},
            '/v7/indices/1d': {'daily': [{'type': '3', 'name': '穿衣指数'}]},
            '/airquality/v1/current/39.00/116.00': {'indexes': [{'aqi': 32}]},
            '/weatheralert/v1/current/39.00/116.00': {'alerts': []},
        }
        raw = json.dumps(fixtures[path]).encode()

        class Response:
            status = 200
            content = SimpleNamespace(read=AsyncMock(return_value=raw))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

        return Response()

    async def test_full_day_of_minute_wakes(self):
        w = self.weather
        for minute in range(1440):
            self.elapsed = minute * 60
            if minute % 5 == 0:
                detail, _ = await w.get_detail_with_seq(self)
                self.assertEqual(detail['source'], 'qweather')
                self.assertEqual(len(detail['hourly']), 24)
                self.assertEqual(detail['hourly_at'], self.epoch() - self.elapsed % 3600)
                self.assertEqual(len(detail['daily']), 7)
                self.assertEqual(detail['indices'][0]['name'], '穿衣')
            base, _ = await w.get_with_seq(self)
            self.assertEqual(len(base['daily']), 3)
            self.assertEqual(base['air']['aqi'], '32')
        self.assertEqual(self.calls['/v7/weather/now'], 96)
        self.assertEqual(self.calls['/v7/weather/3d'], 0)
        self.assertEqual(self.calls['/v7/weather/7d'], 8)
        self.assertEqual(self.calls['/v7/weather/24h'], 24)
        self.assertEqual(self.calls['/v7/indices/1d'], 4)
        usage = json.loads(self.path.read_text())
        self.assertEqual(usage['calls']['/weatheralert'], 96)
        self.assertEqual(usage['calls']['/airquality'], 24)
        self.assertEqual(usage['total'], sum(self.calls.values()))
        self.assertEqual(usage['total'], 253)

    async def test_budget_races_restart_fallback_and_new_day(self):
        m = self.m
        self.path.write_text(json.dumps({'day': str(m.dt.datetime.now(dt.timezone.utc).date()),
                                         'total': m.QW_DAILY_LIMIT - 2, 'calls': {}}))
        with self.assertRaises(ConnectionError):
            await m._qw_reserve('/geo/v2/city/lookup')
        m._QW_HOME.set(True)
        results = await asyncio.gather(*(m._qw_reserve('/v7/weather/now') for _ in range(9)), return_exceptions=True)
        self.assertEqual(results.count(None), 2)
        self.assertEqual(json.loads(self.path.read_text())['total'], m.QW_DAILY_LIMIT)
        fresh = m.Weather()
        fresh._fetch_detail_open_meteo = AsyncMock(return_value=({}, {'source': 'open_meteo_fallback'}))
        _, det = await fresh._fetch_detail(self, city='北京')
        self.assertEqual(det['source'], 'open_meteo_fallback')
        self.assertFalse(self.calls)
        self.elapsed += 86400
        await m._qw_reserve('/geo/v2/city/lookup')
        self.assertEqual(json.loads(self.path.read_text())['total'], 1)

    async def test_manual_refresh_and_midnight(self):
        w = self.weather
        self.elapsed = 86100
        await w.get_detail_with_seq(self)
        self.elapsed += 60
        await w.get_with_seq(self, force=True)
        self.assertEqual(self.calls['/v7/weather/now'], 2)
        self.assertEqual(self.calls['/v7/weather/3d'], 0)
        await w.get_with_seq(self, force=True)
        self.assertEqual(self.calls['/v7/weather/now'], 2)
        self.elapsed += 300
        await w.get_detail_with_seq(self, force=True)
        self.assertEqual(self.calls['/v7/weather/7d'], 2)
        self.assertEqual(self.calls['/v7/indices/1d'], 2)

    @unittest.skipUnless(shutil.which('node'), 'node required for UI simulation')
    def test_idle_revision_never_forces(self):
        html = HTML.read_text()
        block = html.split('  const curWCity = ', 1)[1].split('  if (typeof st.tutor_wake', 1)[0]
        js = """
        let lastWeatherSig='', lastWeatherCity='', wpCurCity='a', calls=0;
        const etagCache=new Map(),weatherCityMap=new Map([['b',1]]),wpOpen=()=>true;
        function refreshWeather(force) { if(force) throw Error('forced'); calls++; }
        const loadWeatherDetail=refreshWeather;
        for(let n=0;n<=10;n++) {
          const st={weather_city:'a',weather_sig:'a|b|42|True|'+n};
          const curWCity = """ + block + """
        }
        if(calls!==20 || !weatherCityMap.has('b')) throw Error('missed update or purged other cities');
        """
        subprocess.run(['node', '-e', js], check=True, timeout=5)
