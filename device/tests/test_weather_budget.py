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


class _WeatherFixture(unittest.IsolatedAsyncioTestCase):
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

        def stamp(i):
            return dt.datetime.fromtimestamp(self.epoch() + i * 300, dt.timezone.utc).isoformat()

        city = kwargs.get('params', {}).get('location', '北京')
        fixtures = {
            '/geo/v2/city/lookup': {'location': [{'id': city, 'name': city, 'country': '中国', 'lat': '39',
                                                  'lon': '116' if city == '北京' else '121', 'tz': 'UTC'}]},
            '/weather/v1/current/39.00/116.00': {'temperature': {'value': 3}, 'condition': {'text': '晴'}},
            '/weather/v1/current/39.00/121.00': {'temperature': {'value': 8}},
            '/weather/v1/daily/39.00/116.00': {'days': [{'temperatureMax': {'value': 5}, 'temperatureMin': {'value': -1},
                                                        'forecastStartTime': stamp(i * 288)} for i in range(7)]},
            '/weather/v1/hourly/39.00/116.00': {'hours': [
                {'forecastTime': stamp(i * 12), 'temperature': {'value': 2}} for i in range(24)]},
            '/v7/minutely/5m': {'updateTime': stamp(0), 'minutely': [
                {'fxTime': stamp(i), 'precip': '0.12' if i == 4 else '0', 'type': 'rain'} for i in range(24)]},
            '/v7/indices/1d': {'daily': [{'type': '3', 'name': '穿衣指数'}]},
            '/airquality/v1/current/39.00/116.00': {'indexes': [{'aqi': 32}]},
            '/weatheralert/v1/current/39.00/116.00': {'alerts': []},
        }
        fixture = fixtures.get(path)
        if fixture is None and path.endswith('/39.00/121.00'):
            fixture = fixtures[path.replace('/39.00/121.00', '/39.00/116.00')]
        if fixture is None:
            raise AssertionError(path)
        return self._reply(fixture)

    @staticmethod
    def _reply(fixture):
        raw = json.dumps(fixture).encode()

        class Response:
            status = 200
            content = SimpleNamespace(read=AsyncMock(return_value=raw))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

        return Response()

    def session_with(self, resource, status, *, retry_after=None, body=None):
        def get(url, **kwargs):
            response = self.get(url, **kwargs)
            if resource in url:
                response.status = status
                if retry_after is not None:
                    response.headers = {'Retry-After': str(retry_after)}
                if body is not None:
                    response.content.read = AsyncMock(return_value=json.dumps(body).encode())
            return response
        return SimpleNamespace(get=get)


class WeatherBudgetTests(_WeatherFixture):
    async def test_v1_default_and_coordinate_order(self):
        m, w = self.m, self.weather
        w.locs_by_id['123'] = dict(lat='39.121', lon='116.875')
        expected = '/weather/v1/current/39.12/116.88'
        snapshots = []

        def respond(url, **kwargs):
            snapshots.append((urlsplit(url).path, kwargs['params']))
            response = self.get('https://test.invalid/weather/v1/current/39.00/116.00')
            data = {'validTime': dt.datetime.fromtimestamp(self.epoch(), dt.timezone.utc).isoformat(), 'temperature': {'value': -3.8},
                    'visibility': {'value': 12500}, 'humidity': 0.67, 'uvIndex': 0, 'condition': {'text': '晴', 'code': '100'},
                    'wind': {'direction': {'degree': 90}, 'speed': {'value': 5}, 'scale': 3}}
            response.content.read = AsyncMock(return_value=json.dumps(data).encode())
            return response

        for loc in ('123', '116.875,39.121'):
            data = await w._get(SimpleNamespace(get=respond), 'test.invalid', 'fake', 'forecast:current', {'location': loc})
            self.assertEqual(snapshots[-1], (expected, {'localTime': 'true', 'lang': 'zh'}))
            now = data['now']
            self.assertEqual((now['uvIndex'], now['precip']), ('0', ''))
            self.assertEqual([now[k] for k in ('temp', 'humidity', 'vis', 'windSpeed', 'windDir')],
                             ['-4', '67', '12.5', '18', '东风'])
        self.assertEqual(json.loads(self.path.read_text())['calls'], {'/weather/v1/current': 2})
        with self.assertRaises(ValueError):
            m._qw_v1_target('forecast:current', {'location': '116,95'}, {})

    def test_v1_forecast_conversion(self):
        m = self.m
        h = {'temperature': {'value': 0}, 'condition': {'text': '雨', 'code': '305'},
             'precipitation': {'amount': {'value': 2.5}, 'probability': 0.51}, 'forecastTime': '2026-12-26T10:00+08:00'}
        d = {'forecastStartTime': '2026-12-26T00:00+08:00', 'astro': {'sunrise': '2026-12-26T07:15+08:00'},
             'temperatureMin': {'value': -10}, 'temperatureMax': {'value': 0}, 'daytime': h, 'nighttime': h}
        for path, length in (('forecast:daily3', 3), ('forecast:daily7', 7)):
            url, args = m._qw_v1_target(path, {'location': '116,39'}, {})
            self.assertEqual((url, args['days']), ('/weather/v1/daily/39.00/116.00', length))
            rows = [dict(d, forecastStartTime=(dt.datetime.fromisoformat(d['forecastStartTime']) +
                                              dt.timedelta(days=i)).isoformat()) for i in range(7)]
            days = m._qw_v1_data(path, {'days': rows})['daily']
            self.assertEqual(len(days), length)
            self.assertEqual([days[0][k] for k in ('fxDate', 'tempMax', 'textNight', 'sunrise', 'precip')],
                             ['2026-12-26', '0', '雨', '07:15', '5.0'])
        rows = [dict(h, forecastTime=(dt.datetime.fromisoformat(h['forecastTime']) +
                                      dt.timedelta(hours=i)).isoformat(timespec='minutes')) for i in range(24)]
        hours = m._qw_v1_data('forecast:hourly', {'hours': rows})['hourly']
        self.assertEqual((len(hours), hours[0]['pop'], hours[0]['fxTime']), (24, '51', h['forecastTime']))
        with self.assertRaises(ValueError):
            m._qw_v1_data('forecast:current', {})

    async def test_world_clock_and_tide_obey_coordinate_cooldowns(self):
        m, w = self.m, self.weather
        path = '/weather/v1/current/39.00/116.00'
        params = {'location': '116.00,39.00', 'lang': 'zh'}
        for code in (429, 503):
            self.calls.clear()
            limited = self.session_with(path, code, retry_after=1800)
            with self.assertRaises(ConnectionError):
                await w._get(limited, 'test.invalid', 'fake', 'forecast:current', params)
            self.elapsed += 901
            with self.assertRaises(ConnectionError):
                await w._get(self, 'test.invalid', 'fake', 'forecast:current', {'location': '116,39'})
            self.assertEqual(self.calls[path], 1)
            # Same host, another station remains available.
            other = await w._get(self, 'test.invalid', 'fake', 'forecast:current', {'location': '121,39'})
            self.assertEqual(other['now']['temp'], '8')
            self.elapsed += 900
            now = await w._get(self, 'test.invalid', 'fake', 'forecast:current', params)
            self.assertEqual(now['now']['temp'], '3')

    async def test_daily_rate_limit_applies_to_both_lengths(self):
        await self._check_daily_retry_after(429)

    async def test_daily_unavailable_with_retry_after_blocks_both_lengths(self):
        await self._check_daily_retry_after(503)

    async def _check_daily_retry_after(self, status):
        w = self.weather
        path = '/weather/v1/daily/39.00/116.00'
        w._fetch_detail_open_meteo = AsyncMock(side_effect=ConnectionError)
        with self.assertLogs(level='WARNING'):
            await w.get_detail_with_seq(self.session_with(path, status, retry_after=1800))
        self.assertEqual(self.calls[path], 1)
        self.elapsed = 900
        with self.assertRaises(ConnectionError):
            await w._get(self, 'test.invalid', 'fake', 'forecast:daily3', {'location': '北京'})
        self.assertEqual(self.calls[path], 1)
        self.elapsed = 1800
        det, _ = await w.get_detail_with_seq(self)
        self.assertEqual(len(det['daily']), 7)
        self.assertEqual(self.calls[path], 2)

    async def test_daily_rollover_lag_keeps_today_and_rechecks_the_seventh_day(self):
        w = self.weather
        path = '/weather/v1/daily/'
        self.elapsed = 86400
        rows = [{'forecastStartTime': (dt.datetime.fromtimestamp(self.epoch(), dt.timezone.utc) +
                                       dt.timedelta(days=i)).isoformat(),
                 'temperatureMax': {'value': 1}, 'temperatureMin': {'value': -5}} for i in range(-1, 6)]
        with self.assertRaises(ValueError):
            self.m._qw_v1_data('forecast:daily7', {'days': [rows[0]] * 7})
        first, _ = await w.get_detail_with_seq(self.session_with(path, 200, body={'days': rows}))
        self.assertEqual(len(first['daily']), 6)
        self.assertEqual(first['daily'][0]['date'], '2026-12-27')
        self.assertEqual(first['indices'][0]['name'], '穿衣')
        self.elapsed += 900
        fresh, _ = await w.get_detail_with_seq(self)
        self.assertEqual(len(fresh['daily']), 7)
        self.assertEqual(fresh['daily'][0]['date'], '2026-12-27')
        self.assertEqual(self.calls[path + '39.00/116.00'], 2)
        self.assertEqual(self.calls['/v7/indices/1d'], 1)

    async def test_malformed_warning_is_not_an_all_clear(self):
        path = '/weatheralert/v1/current/'
        w = self.weather
        original = {'alerts': [{'headline': '大风预警', 'eventType': {'name': '大风'}}]}
        first, _ = await w.get_detail_with_seq(self.session_with(path, 200, body=original))
        self.elapsed = 900
        det, _ = await w.get_detail_with_seq(self.session_with(path, 200, body={'alerts': [None, {}]}))
        self.assertEqual(len(det['alerts']), 1)
        self.assertEqual(det['alerts_at'], first['alerts_at'])
        self.elapsed += 300
        fresh, _ = await w.get_detail_with_seq(self)
        self.assertEqual(fresh['alerts'], [])

    async def test_old_indices_returned_after_midnight_are_not_cached_for_six_hours(self):
        self.elapsed = 86400
        path = '/v7/indices/1d'
        rows = [{'date': '2026-12-26', 'type': '3', 'name': '穿衣指数'}]
        stale, _ = await self.weather.get_detail_with_seq(self.session_with(path, 200, body={'daily': rows}))
        self.assertEqual(stale['indices'], [])
        self.elapsed += 300
        fresh, _ = await self.weather.get_detail_with_seq(self)
        self.assertEqual(fresh['indices'][0]['name'], '穿衣')
        self.assertEqual(self.calls[path], 2)
        self.assertEqual(self.calls['/weather/v1/current/39.00/116.00'], 1)

    async def test_incomplete_hourly_data_keeps_the_previous_forecast(self):
        w = self.weather
        first, _ = await w.get_detail_with_seq(self)
        self.elapsed = 3600
        path = '/weather/v1/hourly/39.00/116.00'
        row = {'forecastTime': '2026-12-26T02:00+00:00', 'temperature': {'value': 1}}
        for rows in ([row], [row] * 24):
            with self.assertRaises(ValueError):
                self.m._qw_v1_data('forecast:hourly', {'hours': rows})
        det, _ = await w.get_detail_with_seq(self.session_with(path, 200, body={'hours': [row]}))
        self.assertEqual(det['hourly_at'], first['hourly_at'])
        self.assertEqual(det['hourly'], first['hourly'][1:])
        self.elapsed += 300
        fresh, _ = await w.get_detail_with_seq(self)
        self.assertEqual(len(fresh['hourly']), 24)
        self.assertEqual(fresh['hourly_at'], self.epoch())

    async def test_cold_start_outage_shares_lookup_backoff_and_recovers(self):
        w = self.weather
        self.m.weather_cities = lambda: ['北京', '上海', '杭州', '天津']
        w._fetch_open_meteo = AsyncMock(side_effect=ConnectionError)
        w._fetch_detail_open_meteo = AsyncMock(side_effect=ConnectionError)
        get = unittest.mock.Mock(side_effect=ConnectionError)
        offline = SimpleNamespace(get=get)
        with self.assertLogs(level='WARNING'):
            for self.elapsed in range(0, 10800, 60):
                if self.elapsed % 300 == 0:
                    await w.get_detail_with_seq(offline)
                    await w.refresh_outlook(offline)
                await w.get_with_seq(offline)
        self.assertLessEqual(get.call_count, 40)
        self.assertEqual(json.loads(self.path.read_text())['total'], get.call_count)
        for self.elapsed in range(10800, 11701, 300):
            det, _ = await w.get_detail_with_seq(self)
            if det.get('ok'):
                break
        self.assertEqual(det.get('source'), 'qweather')
        self.assertEqual(len(det['hourly']), 24)

    async def test_lookup_retry_after_is_per_city_and_survives_manual_refresh(self):
        w = self.weather
        geo = '/geo/v2/city/lookup'
        limited = self.session_with(geo, 429, retry_after=1800)
        with self.assertRaises(ConnectionError):
            await w._ensure_loc(limited, 'test.invalid', 'fake', '北京')
        self.elapsed = 900
        manual = self.m._QW_MANUAL.set(True)
        try:
            with self.assertRaises(ConnectionError):
                await w._ensure_loc(self, 'test.invalid', 'fake', '北京')
            self.assertEqual(self.calls[geo], 1)
            self.assertEqual((await w._ensure_loc(self, 'test.invalid', 'fake', '上海'))['name'], '上海')
        finally:
            self.m._QW_MANUAL.reset(manual)
        self.elapsed = 1800
        self.assertEqual((await w._ensure_loc(self, 'test.invalid', 'fake', '北京'))['name'], '北京')

    async def test_midnight_changes_daily_data_without_refreshing_live_components(self):
        w = self.weather
        self.elapsed = 86100
        old, _ = await w.get_detail_with_seq(self)
        self.assertTrue(old['indices'])
        self.calls.clear()
        self.elapsed += 300
        base, _ = await w.get_with_seq(self)
        new, _ = await w.get_detail_with_seq(self)
        self.assertEqual([d['daily'][0]['date'] for d in (base, new)], ['2026-12-27'] * 2)
        self.assertEqual(new['updated'], old['updated'])
        self.assertEqual(self.calls, {'/weather/v1/daily/39.00/116.00': 1, '/v7/indices/1d': 1})
        self.assertEqual(self.m._weather_now_view(old, self.epoch())[1]['indices'], [])
        self.assertNotIn('indices', self.m._weather_now_view(dict(old, tz='America/Toronto'), self.epoch())[1])
        self.elapsed += 600
        fresh, _ = await w.get_detail_with_seq(self)
        self.assertEqual(fresh['updated'], self.epoch())

    async def test_quarter_hour_cache_ends_at_the_city_midnight_only(self):
        w = self.weather
        self.elapsed = 16 * 3600 - 120  # 23:58 in Beijing, still afternoon on this UTC device
        base = dict(source='qweather', tz='Asia/Shanghai')
        self.assertEqual(w._summary_ttl(base, self.m.time.monotonic()), 120)
        self.assertEqual(w._summary_ttl(dict(base, tz='UTC'), self.m.time.monotonic()), 900)
        self.elapsed = 86100
        first, _ = await w.get_detail_with_seq(self, city='上海')
        self.elapsed += 300
        second, _ = await w.get_detail_with_seq(self, city='上海')
        self.assertNotEqual(first['daily'][0]['date'], second['daily'][0]['date'])
        self.assertEqual(first['updated'], second['updated'])
        self.assertEqual(w.preview_due['上海'] - self.m.time.monotonic(), 3300)

    async def test_full_day_of_minute_wakes(self):
        w = self.weather
        self.m.weather_cities = lambda: ['北京', '上海', '杭州', '天津']
        for minute in range(1440):
            self.elapsed = minute * 60
            if minute % 5 == 0:
                detail, _ = await w.get_detail_with_seq(self)
                await w.refresh_outlook(self)
                self.assertEqual(detail['source'], 'qweather')
                self.assertEqual(len(detail['hourly']), 24)
                self.assertEqual(detail['hourly_at'], self.epoch() - self.elapsed % 3600)
                self.assertEqual(len(detail['daily']), 7)
                self.assertEqual(detail['indices'][0]['name'], '穿衣')
            base, _ = await w.get_with_seq(self)
            self.assertEqual(len(base['daily']), 3)
            self.assertEqual(base['air']['aqi'], '32')
        self.assertEqual(self.calls['/weather/v1/current/39.00/116.00'], 96)
        self.assertEqual(self.calls['/weather/v1/daily/39.00/116.00'], 8)
        self.assertEqual(self.calls['/weather/v1/hourly/39.00/116.00'], 24)
        self.assertEqual(self.calls['/v7/indices/1d'], 4)
        usage = json.loads(self.path.read_text())
        self.assertEqual(usage['calls']['/weatheralert'], 96)
        self.assertEqual(usage['calls']['/airquality'], 24)
        self.assertEqual(usage['total'], sum(self.calls.values()))
        self.assertEqual(self.calls['/v7/minutely/5m'], 144)
        self.assertEqual(self.calls['/weather/v1/current/39.00/121.00'], 72)
        self.assertEqual(usage['total'], 472)
        self.assertLess(usage['total'], self.m.QW_DAILY_LIMIT)

    def test_two_displays_sharing_one_account(self):
        self.assertEqual(self.m.QW_DAILY_LIMIT, 700)
        self.assertEqual(50_000 - self.m.QW_DAILY_LIMIT * 31 * 2, 6_600)

    async def test_outlook_scope_and_failure(self):
        w = self.weather
        await w.get_detail_with_seq(self)
        await asyncio.gather(*(w.refresh_outlook(self) for _ in range(3)))
        self.assertEqual(self.calls['/v7/minutely/5m'], 1)
        self.assertEqual(w.outlook('北京')[1]['rain']['points'][4]['mm'], 0.12)
        self.assertIsNone(w.outlook('上海')[1]['rain'])
        self.assertEqual(w.outlook('北京')[1]['previews']['上海']['temp'], '8')
        self.assertEqual(w.loc['query'], '北京')
        self.assertNotIn('上海', w.detail_map)
        self.elapsed += 1801
        self.assertIsNone(w.outlook('北京')[1]['rain'])
        w._get = AsyncMock(side_effect=ConnectionError())
        await w.refresh_outlook(self)
        self.assertTrue(w.data['ok'])
        self.elapsed += 601
        w.locs['北京']['country'] = '法国'
        await w.refresh_outlook(self)
        self.assertEqual(w._get.await_count, 1)

    async def test_selected_city_refreshes_only_stale_components(self):
        w = self.weather
        await w.get_detail_with_seq(self)
        await w.refresh_outlook(self)
        self.assertEqual(self.calls['/weather/v1/current/39.00/121.00'], 1)
        self.elapsed = 1200
        self.calls.clear()
        detail, seq = await w.get_detail_with_seq(self, city='上海')
        self.assertEqual(detail['source'], 'qweather')
        self.assertEqual(len(detail['hourly']), 24)
        self.assertEqual(self.calls['/weather/v1/current/39.00/121.00'], 1)
        self.assertEqual(self.calls['/v7/minutely/5m'], 0)
        self.calls.clear()
        self.elapsed += 899
        self.assertEqual((await w.get_detail_with_seq(self, city='上海'))[1], seq)
        self.assertFalse(self.calls)
        self.elapsed += 1
        await asyncio.gather(*(w.get_detail_with_seq(self, city='上海') for _ in range(3)))
        self.assertEqual(self.calls, {'/weather/v1/current/39.00/121.00': 1, '/weatheralert/v1/current/39.00/121.00': 1})
        self.assertEqual(w.loc['query'], '北京')

    def test_bad_rain_does_not_turn_into_a_dry_forecast(self):
        now = self.epoch()
        rows = [{'fxTime': dt.datetime.fromtimestamp(now + i * 300, dt.timezone.utc).isoformat(),
                 'precip': '0.00', 'type': 'rain'} for i in range(24)]
        raw = {'updateTime': rows[0]['fxTime'], 'minutely': rows}
        for bad in (rows[:-1], rows[:23] + [rows[-2]], rows[:23] + [dict(rows[-1], precip='NaN')]):
            with self.assertRaises(ValueError):
                self.m._qw_rain(dict(raw, minutely=bad), '北京', now)
        with self.assertRaises(ValueError):
            self.m._qw_rain(raw, '北京', now + 1801)

    async def test_summary_first_reuses_week_and_observation_without_extending_their_life(self):
        w = self.weather
        base, _ = await w.get_with_seq(self)
        self.assertEqual(len(base['daily']), 3)
        self.assertNotIn('_until', base)
        self.elapsed = 840
        detail, _ = await w.get_detail_with_seq(self)
        self.assertEqual(len(detail['daily']), 7)
        self.assertEqual(detail['updated'], base['updated'])
        self.assertEqual(self.calls['/weather/v1/current/39.00/116.00'], 1)
        self.assertEqual(self.calls['/weather/v1/daily/39.00/116.00'], 1)
        self.elapsed += 60
        refreshed, _ = await w.get_detail_with_seq(self)
        self.assertEqual(refreshed['updated'], self.epoch())
        self.assertEqual(self.calls['/weather/v1/current/39.00/116.00'], 2)
        self.assertEqual(self.calls['/weatheralert/v1/current/39.00/116.00'], 1)
        self.assertEqual(refreshed['alerts_at'], detail['alerts_at'])
        self.assertNotIn('_alerts_until', refreshed)

    async def test_preview_then_view_obeys_original_quarter_hour_and_hour_boundaries(self):
        w = self.weather
        await w.refresh_outlook(self)
        self.elapsed = 120
        det, _ = await w.get_detail_with_seq(self, city='上海')
        self.assertEqual(self.calls['/weather/v1/current/39.00/121.00'], 1)
        self.assertEqual(det['updated'], self.epoch() - 120)
        self.elapsed = 3600
        await w.refresh_outlook(self)
        self.assertEqual(self.calls['/weather/v1/current/39.00/121.00'], 2)
        self.assertEqual(w.outlook('北京')[1]['previews']['上海']['updated'], self.epoch())

    async def test_access_denied_on_indices_does_not_exhaust_budget_or_refetch_other_data(self):
        sess = self.session_with('/v7/indices/', 403)
        w = self.weather
        self.m.weather_cities = lambda: ['北京', '上海', '杭州', '天津']
        for self.elapsed in range(0, 86400, 300):
            d, _ = await w.get_detail_with_seq(sess)
            await w.refresh_outlook(sess)
            self.assertEqual(d['source'], 'qweather')
            self.assertEqual(len(d['hourly']), 24)
            self.assertLess(self.epoch() - d['updated'], 900)
        self.assertEqual(sum(self.calls.values()), 472)
        self.assertEqual(self.calls['/weather/v1/current/39.00/116.00'], 96)
        self.assertEqual(self.calls['/weatheralert/v1/current/39.00/116.00'], 96)
        self.assertEqual(self.calls['/v7/indices/1d'], 4)

    async def test_rate_limit_respects_retry_after_and_keeps_original_hourly_age(self):
        w = self.weather
        det, _ = await w.get_detail_with_seq(self)
        self.calls.clear()
        self.elapsed = 3600
        hourly = '/weather/v1/hourly/39.00/116.00'
        d, _ = await w.get_detail_with_seq(self.session_with(hourly, 429, retry_after=1800))
        self.assertEqual(self.calls[hourly], 1)
        self.assertEqual(d['hourly_at'], det['hourly_at'])
        self.elapsed += 900
        await w.get_detail_with_seq(self)
        self.assertEqual(self.calls[hourly], 1)
        self.elapsed += 900
        d, _ = await w.get_detail_with_seq(self)
        self.assertEqual(self.calls[hourly], 2)
        self.assertEqual(d['hourly_at'], self.epoch())

    async def test_partial_response_retry_keeps_warning_until_explicit_all_clear(self):
        path = '/weatheralert/v1/current/'
        w = self.weather
        good = {'alerts': [{'headline': '大风预警', 'eventType': {'name': '大风'}, 'color': {'code': 'red'}}]}
        det, _ = await w.get_detail_with_seq(self.session_with(path, 200, body=good))
        self.assertEqual(len(det['alerts']), 1)
        self.elapsed = 900
        stale, _ = await w.get_detail_with_seq(self.session_with(path, 200, body={}))
        self.assertEqual(stale['alerts'], det['alerts'])
        self.assertEqual(stale['alerts_at'], det['alerts_at'])
        self.elapsed += 300
        fresh, _ = await w.get_detail_with_seq(self)
        self.assertEqual(fresh['alerts'], [])
        self.assertEqual(fresh['updated'], stale['updated'])
        self.assertEqual(self.calls['/weather/v1/current/39.00/116.00'], 2)
        self.assertEqual(self.m._weather_now_view(stale, stale['alerts_at'] + self.m.ALERT_KEEP + 1)[1]['alerts'], [])

    async def test_rain_failure_backoff_does_not_affect_core_or_another_account(self):
        w, m = self.weather, self.m
        await w.get_detail_with_seq(self)
        path = '/v7/minutely/5m'
        await w.refresh_outlook(self.session_with(path, 403))
        self.elapsed = 900
        await w.refresh_outlook(self)
        self.assertEqual(self.calls[path], 1)
        self.assertIsNone(w.outlook('北京')[1]['rain'])
        self.assertEqual((await w.get_detail_with_seq(self))[0]['source'], 'qweather')
        m.weather_credentials = lambda: ('other.invalid', 'other')
        await w.get_detail_with_seq(self)
        await w.refresh_outlook(self)
        self.assertEqual(self.calls[path], 2)
        self.assertEqual(len(w.outlook('北京')[1]['rain']['points']), 24)

    async def test_budget_races_restart_fallback_and_new_day(self):
        m = self.m
        self.path.write_text(json.dumps({'day': str(m.dt.datetime.now(dt.timezone.utc).date()),
                                         'total': m.QW_DAILY_LIMIT - 2, 'calls': {}}))
        with self.assertRaises(ConnectionError):
            await m._qw_reserve('/geo/v2/city/lookup')
        m._QW_HOME.set(True)
        results = await asyncio.gather(*(m._qw_reserve('forecast:current') for _ in range(9)), return_exceptions=True)
        self.assertEqual(results.count(None), 2)
        self.assertEqual(sum(isinstance(r, m._QWBudget) for r in results), 7)
        self.assertEqual(json.loads(self.path.read_text())['total'], m.QW_DAILY_LIMIT)
        with self.assertRaises(m._QWBudget):
            await m._qw_reserve('forecast:current')
        fresh = m.Weather()
        fresh._fetch_detail_open_meteo = AsyncMock(return_value=({}, {'source': 'open_meteo_fallback'}))
        _, det = await fresh._fetch_detail(self, city='北京')
        self.assertEqual(det['source'], 'open_meteo_fallback')
        self.assertFalse(self.calls)
        self.elapsed += 86400
        await m._qw_reserve('/geo/v2/city/lookup')
        self.assertEqual(json.loads(self.path.read_text())['total'], 1)

    async def test_manual_refresh_cannot_spend_reserved_quarter_hour_calls(self):
        w = self.weather
        first, _ = await w.get_detail_with_seq(self)
        ledger = json.loads(self.path.read_text())
        ledger['total'] = self.m.QW_DAILY_LIMIT - 2
        self.path.write_text(json.dumps(ledger))
        self.calls.clear()
        self.elapsed += 120
        same, _ = await w.get_detail_with_seq(self, force=True)
        self.assertEqual(same['updated'], first['updated'])
        self.assertEqual(same['source'], 'qweather')
        self.assertFalse(self.calls)
        self.elapsed = 900
        fresh, _ = await w.get_detail_with_seq(self)
        self.assertEqual(fresh['updated'], self.epoch())
        self.assertEqual(self.calls, {'/weather/v1/current/39.00/116.00': 1,
                                      '/weatheralert/v1/current/39.00/116.00': 1})

    async def test_changing_only_extra_city_keeps_rain_and_existing_previews(self):
        w = self.weather
        await w.get_detail_with_seq(self)
        await w.refresh_outlook(self)
        self.calls.clear()
        self.elapsed = 150
        self.m.weather_cities = lambda: ['北京', '上海', '杭州']
        await w.refresh_outlook(self)
        self.assertEqual(self.calls, {'/geo/v2/city/lookup': 1, '/weather/v1/current/39.00/121.00': 1})
        data = w.outlook('北京')[1]
        self.assertTrue(data['rain'])
        self.assertEqual(set(data['previews']), {'上海', '杭州'})

    async def test_manual_refresh_and_midnight(self):
        w = self.weather
        self.elapsed = 86100
        await w.get_detail_with_seq(self)
        self.elapsed += 60
        await w.get_with_seq(self, force=True)
        self.assertEqual(self.calls['/weather/v1/current/39.00/116.00'], 2)
        await w.get_with_seq(self, force=True)
        self.assertEqual(self.calls['/weather/v1/current/39.00/116.00'], 2)
        self.elapsed += 300
        await w.get_detail_with_seq(self, force=True)
        self.assertEqual(self.calls['/weather/v1/daily/39.00/116.00'], 2)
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

    async def test_fresh_favorite_promoted_to_home_publishes_summary_and_rain(self):
        m, w = self.m, self.weather
        await w.get_detail_with_seq(self)
        await w.refresh_outlook(self)
        await w.get_detail_with_seq(self, city='上海')
        self.elapsed = 120
        self.calls.clear()
        m.load_config = lambda: {'city': '上海', 'extra_cities': ['北京']}
        m.get_config_city = lambda: '上海'
        m.weather_cities = lambda: ['上海', '北京']
        d, _ = await w.get_detail_with_seq(self)
        await w.refresh_outlook(self)
        self.assertEqual((d['city'], (w.data or {}).get('city')), ('上海', '上海'))
        self.assertIsNone(w.outlook('北京')[1]['rain'])
        self.assertEqual(w.outlook('上海')[1]['rain']['city'], '上海')
        self.assertEqual(self.calls, {'/v7/minutely/5m': 1})
        self.elapsed = 900
        await w.get_detail_with_seq(self)
        self.assertEqual(self.calls['/weather/v1/current/39.00/121.00'], 1)

    async def test_waiting_for_home_lock_does_not_charge_the_old_city(self):
        m, w = self.m, self.weather
        async with w.lock:
            task = asyncio.create_task(w.get_detail_with_seq(self, force=True))
            await asyncio.sleep(0)
            m.load_config = lambda: {'city': '上海', 'extra_cities': []}
            m.get_config_city = lambda: '上海'
            m.weather_cities = lambda: ['上海']
        dropped, _ = await task
        self.assertFalse(dropped['ok'])
        self.assertFalse(self.calls)
        self.assertEqual((await w.get_detail_with_seq(self))[0]['city'], '上海')

    async def test_overlapping_current_lookups_share_one_paid_request(self):
        w = self.weather
        async def current(location):
            return await w._get(self, 'test.invalid', 'fake', 'forecast:current', {'location': location})
        batch = await asyncio.gather(*(current(q) for q in ['116,39', '116.00,39.0', '121,39', '116,39']))
        self.assertEqual([r['now']['temp'] for r in batch], ['3', '3', '8', '3'])
        self.assertEqual(self.calls['/weather/v1/current/39.00/116.00'], 1)
        self.assertEqual(json.loads(self.path.read_text())['total'], 2)

    async def test_background_summary_and_voice_share_home_data(self):
        w = self.weather
        hits = await asyncio.gather(*(fn(self) for _ in range(5)
                                      for fn in (w.get_with_seq, w.get_detail_with_seq)))
        self.assertTrue(all(d['source'] == 'qweather' for d, _ in hits))
        self.assertEqual(sum(self.calls.values()), 7)
        self.assertTrue(all(count == 1 for count in self.calls.values()))
