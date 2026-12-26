"""Public forecasts use fake network responses, including the failure/return path."""
from __future__ import annotations

import asyncio
import datetime as dt
from email.utils import formatdate
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_weather_budget import _WeatherFixture


class PublicForecastTests(_WeatherFixture):
    def setUp(self):
        super().setUp()
        m = self.m
        self.qw = m.weather_credentials
        m.weather_credentials = lambda: (None, None)
        m.dt.timezone = dt.timezone
        m._om_local_proxy_async = AsyncMock(return_value=None)
        self.history = []
        self.status = {}
        self.headers = {}
        self.bad = {}
        self.delay = set()
        self.source = {m.OM_FORECAST_URL: 'om', m.OM_AIR_URL: 'air', m.MET_FORECAST_URL: 'met',
                       m.CIVIL_FORECAST_URL: 'civil', m.OM_GEO_GET_URL: 'get', m.OM_GEO_URL: 'find'}

    def sample(self, source):
        now = dt.datetime.fromtimestamp(self.epoch(), dt.timezone.utc).replace(minute=0, second=0)
        iso = lambda i: (now + dt.timedelta(hours=i)).isoformat()
        if source == 'om':
            return {
                'timezone': 'UTC', 'current': {'time': iso(0), 'temperature_2m': 11, 'weather_code': 1},
                'daily': {'time': [iso(24 * i)[:10] for i in range(7)],
                          'temperature_2m_min': [0] * 7, 'temperature_2m_max': [14] * 7, 'weather_code': [1] * 7},
                'hourly': {'time': [iso(i) for i in range(24)], 'temperature_2m': [12] * 24, 'weather_code': [1] * 24}}
        if source == 'met':
            row = {'instant': {'details': {'air_temperature': -2, 'wind_speed': 5, 'wind_from_direction': 90}},
                   'next_1_hours': {'summary': {'symbol_code': 'lightsnow_day'}}}
            return {'properties': {'meta': {'updated_at': iso(0)}, 'timeseries': [
                {'time': iso(i), 'data': row} for i in range(7 * 24)]}}
        if source == 'civil':
            return {'init': (now - dt.timedelta(hours=3)).strftime('%Y%m%d%H'),
                    'dataseries': [{'timepoint': 3 * i, 'weather': 'pcloudyday', 'rh2m': '40%', 'temp2m': 7, 'cloudcover': 4,
                                    'wind10m': {'speed': 3, 'direction': 'SW'}} for i in range(1, 65)]}
        if source == 'air':
            return {'current': {'pm2_5': 10, 'pm10': 15}}
        raise AssertionError(source)

    def get(self, url, **kwargs):
        if url.startswith('https://test.invalid/'):
            return super().get(url, **kwargs)
        source = self.source[url]
        headers = kwargs.get('headers') or {}
        self.history.append((source, headers, kwargs['params']))
        if source == 'met':
            self.assertIn('github.com/fubin0478/thinksmart-view', headers['User-Agent'])
        if source in self.delay:
            class Slow:
                async def __aenter__(self):
                    await asyncio.sleep(60)

                async def __aexit__(self, *args):
                    pass
            return Slow()
        r = self._reply(self.bad[source] if source in self.bad else self.sample(source))
        r.status = self.status.get(source, 200)
        r.headers = self.headers.get(source, {})
        return r

    def count(self, source):
        return sum(k == source for k, _, _ in self.history)

    async def test_empty_account_summary_and_page_share_one_forecast(self):
        w = self.weather
        base, _ = await w.get_with_seq(self)
        self.elapsed = 60
        details = await asyncio.gather(*(w.get_detail_with_seq(self) for _ in range(4)))
        for det, _ in details:
            self.assertEqual(det['source'], 'open_meteo')
            self.assertEqual((len(det['daily']), len(det['hourly'])), (7, 24))
            self.assertEqual(det['updated'], base['updated'])
            self.assertNotIn('_until', det)
        self.assertEqual(len(self.history), 2)
        self.elapsed = 900
        await w.get_detail_with_seq(self)
        self.assertEqual((self.count('om'), self.count('air')), (2, 1))
        self.assertFalse(self.path.exists())

    async def test_free_previews_are_hourly_and_current_only(self):
        w = self.weather
        self.m.weather_cities = lambda: ['北京', '上海', '杭州', '天津']
        for self.elapsed in range(0, 3601, 300):
            await w.refresh_outlook(self)
        self.assertEqual(len(w.outlook('北京')[1]['previews']), 3)
        self.assertEqual(len(self.history), 6)
        for source, headers, params in self.history:
            self.assertEqual(source, 'om')
            self.assertEqual(params['current'], 'temperature_2m')
            self.assertNotIn('daily', params)
        self.assertFalse(w.detail_map)
        self.assertFalse(self.path.exists())

    async def test_qweather_fault_and_recovery_without_config_changes(self):
        self.m.weather_credentials = self.qw
        bad = self.session_with('/weather/v1/current/', 503)
        d, _ = await self.weather.get_detail_with_seq(bad)
        self.assertEqual(d['source'], 'open_meteo_fallback')
        self.assertEqual(self.weather.ttl, 300)
        for _, hdr, _ in self.history:
            self.assertFalse({'authorization', 'x-qw-api-key'} & {k.lower() for k in hdr})
        self.elapsed += 300
        recovered, _ = await self.weather.get_detail_with_seq(self)
        self.assertEqual(recovered['source'], 'qweather')
        self.assertEqual((self.count('om'), self.count('air')), (1, 1))

    async def test_missing_data_and_rate_limit_recover_without_forced_retry(self):
        self.m._om_local_proxy_async = AsyncMock(return_value='http://127.0.0.1:7890')
        self.headers['om'] = {'Retry-After': '1800'}
        self.status['om'] = 429
        d, _ = await self.weather.get_detail_with_seq(self)
        self.assertEqual(d['source'], 'met_no')
        self.assertEqual((d['now']['wind_speed'], d['now']['temp']), ('18', '-2'))
        self.assertEqual((len(d['hourly']), len(d['daily'])), (24, 7))
        self.assertEqual(d['now']['precip'], '')
        self.assertEqual(self.count('civil'), 0)
        self.elapsed = 900
        self.status.clear()
        self.assertEqual((await self.weather.get_detail_with_seq(self))[0]['source'], 'met_no')
        self.assertEqual(self.count('om'), 1)
        self.elapsed = 1800
        self.assertEqual((await self.weather.get_detail_with_seq(self))[0]['source'], 'open_meteo')
        self.assertEqual(self.count('om'), 2)

    async def test_last_resort_uses_real_three_hour_periods_and_no_fake_aqi(self):
        self.bad = {'om': {'current': {'temperature_2m': 12}}, 'met': {}, 'air': {}}
        d, _ = await self.weather.get_detail_with_seq(self)
        self.assertEqual(d['source'], 'seven_timer')
        self.assertEqual(len(d['daily']), 7)
        self.assertEqual(len(d['hourly']), 8)
        self.assertIsNone(d['air'])
        self.assertEqual((d['now']['humidity'], d['now']['wind_speed']), ('40', ''))
        self.assertEqual(d['hourly'][1]['ts'] - d['hourly'][0]['ts'], 10800)
        self.assertEqual(d['now']['cloud_range'], '31–44')
        for row in (d['now'], d['hourly'][0], d['daily'][0]):
            self.assertEqual(row['wind_scale'], '3–4')
        self.assertTrue(all(h['interval'] == 10800 and not h['pop'] for h in d['hourly']))
        self.assertFalse(d['alerts'])

    async def test_slow_air_or_forecast_does_not_block_the_remaining_sources(self):
        self.delay = {'om', 'air'}
        # Short, with room for the source that does answer on a busy machine.
        self.m.FREE_AIR_TIMEOUT = self.m.FREE_FORECAST_TIMEOUT = 0.5
        d, _ = await asyncio.wait_for(self.weather.get_detail_with_seq(self), 5)
        self.assertEqual(d['source'], 'met_no')
        self.assertIsNone(d['air'])

    async def test_cached_model_respects_expiry_and_validates_304(self):
        self.status['om'] = 503
        last = formatdate(self.epoch() - 1800, usegmt=True)
        self.headers['met'] = {'Last-Modified': last, 'Expires': formatdate(self.epoch() + 5400, usegmt=True)}
        w = self.weather
        self.assertEqual((await w.get_detail_with_seq(self))[0]['source'], 'met_no')
        self.elapsed = 3600
        d, _ = await w.get_detail_with_seq(self)
        self.assertEqual(d['hourly'][0]['ts'], self.epoch())
        self.assertEqual(self.count('met'), 1)
        self.status['met'] = 304
        self.elapsed = 5400
        self.assertEqual((await w.get_detail_with_seq(self))[0]['source'], 'met_no')
        self.assertEqual([h for k, h, _ in self.history if k == 'met'][-1]['If-Modified-Since'], last)

    async def test_all_sources_down_keeps_the_original_time_and_same_city_only(self):
        old, _ = await self.weather.get_detail_with_seq(self)
        self.elapsed = 900
        self.status = {name: 503 for name in self.source.values()}
        with self.assertLogs(level='WARNING'):
            d, _ = await self.weather.get_detail_with_seq(self)
            other, _ = await self.weather.get_detail_with_seq(self, city='上海')
        self.assertEqual(d['updated'], old['updated'])
        self.assertFalse(other['ok'])
        self.assertFalse(self.path.exists())


    async def test_cold_cache_and_two_failures_share_the_work_and_return_to_primary(self):
        self.m.weather_credentials = self.qw
        self.bad['om'] = {'current': {'temperature_2m': True}}
        bad = self.session_with('/weather/v1/current/', 503)
        base, _ = await self.weather.get_with_seq(bad)
        det, _ = await self.weather.get_detail_with_seq(bad)
        self.assertEqual((base['source'], det['source']), ('met_no', 'met_no'))
        self.assertEqual(self.weather.ttl, 300)
        self.assertEqual((self.count('om'), self.count('met'), self.count('air')), (1, 1, 1))
        self.elapsed = 300
        restored, _ = await self.weather.get_with_seq(self)
        self.assertEqual(restored['source'], 'qweather')

    async def test_slow_optional_service_keeps_primary_weather(self):
        self.m.weather_credentials = self.qw
        usual, self.m.QW_OPTIONAL_TIMEOUT = self.m.QW_OPTIONAL_TIMEOUT, 0.1
        request = self.weather._request_qw

        async def flaky(session, host, key, path, params, **kwargs):
            if path == 'forecast:hourly' or path.startswith('/airquality/'):
                await asyncio.sleep(10)
            return await request(session, host, key, path, params, **kwargs)

        self.weather._request_qw = flaky
        det, _ = await self.weather.get_detail_with_seq(self)
        self.assertEqual(det['source'], 'qweather')
        self.assertEqual(len(det['daily']), 7)
        self.assertFalse(det['hourly'])
        self.assertFalse(self.history)
        self.weather._request_qw = request
        self.m.QW_OPTIONAL_TIMEOUT = usual
        self.elapsed = 300
        det, _ = await self.weather.get_detail_with_seq(self)
        self.assertEqual(len(det['hourly']), 24)

    async def test_budget_empty_bad_credentials_or_timeout_still_get_forecasts(self):
        self.m.weather_credentials = self.qw
        daily_limit = self.m.QW_DAILY_LIMIT
        for failure in (401, 403, 429, 'depleted', 'timeout'):
            with self.subTest(failure=failure):
                w = self.m.Weather()
                self.m.QW_DAILY_LIMIT = 0 if failure == 'depleted' else daily_limit
                sess = self
                if failure == 'timeout':
                    self.m.QW_PRIMARY_TIMEOUT = 0.05
                    async def hanging(*args, **kwargs):
                        await asyncio.sleep(10)
                    w._request_qw = hanging
                elif isinstance(failure, int):
                    sess = self.session_with('/geo/v2/city/lookup', failure)
                with self.assertLogs(level='WARNING'):
                    det, _ = await asyncio.wait_for(w.get_detail_with_seq(sess), 5)
                self.assertEqual(det['source'], 'open_meteo_fallback')
                self.assertEqual(det['now']['temp'], '11')
                self.assertEqual(len(det['hourly']), 24)

    async def test_incomplete_or_outdated_success_payload_falls_through(self):
        for issue in ('timestamp', 'temp', 'condition', 'hour', 'day'):
            with self.subTest(issue=issue):
                om, met = self.sample('om'), self.sample('met')
                if issue == 'timestamp':
                    om['current']['time'] = '2024-12-01T00:00Z'
                elif issue == 'temp':
                    om['hourly']['temperature_2m'][6] = -999
                elif issue == 'condition':
                    om['daily']['weather_code'][1] = None
                elif issue == 'hour':
                    om['hourly']['time'][1] = om['hourly']['time'][0]
                else:
                    om['daily']['time'].pop()
                met['properties']['timeseries'].pop(2)
                self.bad = {'om': om, 'met': met}
                d, _ = await self.m.Weather().get_detail_with_seq(self)
                self.assertEqual(d['source'], 'seven_timer')

    def test_three_hour_period_spanning_local_midnight(self):
        model = self.sample('civil')
        model['dataseries'][0]['temp2m'] = -4
        model['dataseries'][0]['weather'] = 'rainsnow'
        loc = {'lat': '15', 'lon': '-23', 'tz': 'Atlantic/Cape_Verde'}
        out = self.m._model_forecast('seven_timer', model, loc, self.epoch() + 4500)
        self.assertEqual(out['current']['temperature_2m'], -4)
        self.assertEqual(out['daily']['temperature_2m_min'][0], -4)
        self.assertEqual(self.m._om_wmo_info(out['current']['weather_code'])[0], '雨夹雪')
        self.assertEqual(self.m._om_wmo_info(self.m._model_code('lightsnow_day'))[0], '小雪')
        self.assertEqual(self.m._om_wmo_info(self.m._model_code('oshowerday'))[0], '阵雨')

    def test_fixed_offset_hourly_across_spring_and_autumn_transitions(self):
        zone = ZoneInfo('America/New_York')
        for month, day, offset, hour in [(3, 8, -5, 3), (11, 1, -4, 1)]:
            row = {'utc_offset_seconds': offset * 3600}
            start = dt.datetime(2026, month, day, 1)
            one = self.m._free_datetime(start.isoformat(), row, zone)
            two = self.m._free_datetime((start + dt.timedelta(hours=1)).isoformat(), row, zone)
            self.assertEqual(two.timestamp() - one.timestamp(), 3600)
            self.assertEqual(two.hour, hour)

    async def test_selected_locations_work_after_reboot_and_prune_on_removal(self):
        m, w = self.m, self.weather
        ids = {'伦敦': 'OM6058560', '上海': '101020100'}
        m.weather_cities = lambda: ['伦敦', '上海']
        m.get_config_city = lambda: '伦敦'
        m.load_config = lambda: {'city': '伦敦', 'city_ids': ids}
        for name, pid, lat, lon, zone in [
                ('伦敦', 'OM6058560', 42.98, -81.23, 'America/Toronto'),
                ('上海', '101020100', 31.22, 121.48, 'Asia/Shanghai'),
                ('未保存', 'OM999', 1, 2, 'UTC')]:
            w._cache_put_loc_id(pid, {'id': pid, 'name': name, 'lat': lat, 'lon': lon, 'tz': zone})
        await w._remember_locations()
        path = m.STATE / 'weather-locations.json'
        saved = json.loads(path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(set(saved), set(ids.values()))
        self.assertEqual(set(saved[ids['伦敦']]), {'lat', 'lon', 'tz'})
        self.status = {'find': 503, 'get': 503, 'om': 503}
        self.bad = {'get': {}, 'find': {}}
        after = m.Weather()
        d, _ = await after.get_detail_with_seq(self)
        self.assertEqual((d['source'], d['tz']), ('met_no', 'America/Toronto'))
        self.assertEqual((self.count('get'), self.count('find')), (0, 0))
        met_args = next(args for tag, _, args in self.history if tag == 'met')
        self.assertEqual(met_args, {'lat': '42.9800', 'lon': '-81.2300'})
        other = await after._om_ensure_loc(self, '上海')
        self.assertEqual((other['id'], other['lon']), ('101020100', 121.48))
        ids.pop('上海')
        await after._remember_locations()
        self.assertEqual(list(json.loads(path.read_text())), ['OM6058560'])

    async def test_name_only_config_keeps_resolved_points_and_recovers_from_geo_failure(self):
        m, w = self.m, self.weather
        m.weather_credentials = self.qw
        await w.get_detail_with_seq(self)
        await w.refresh_outlook(self)
        path = m.STATE / 'weather-locations.json'
        saved = json.loads(path.read_text())
        self.assertEqual(set(saved), {'name:北京', 'name:上海'})
        # Simulate an upgrade from an installation with only coordinates on disk.
        path.write_text(json.dumps({key: m._city_point(point) for key, point in saved.items()}))
        after = m.Weather()
        d, _ = await after.get_detail_with_seq(self.session_with('/geo/v2/city/lookup', 503))
        self.assertEqual(d['source'], 'open_meteo_fallback')
        args = next(args for tag, _, args in self.history if tag == 'om')
        self.assertEqual((float(args['latitude']), float(args['longitude'])), (39, 116))
        self.elapsed += 300
        d, _ = await after.get_detail_with_seq(self)
        self.assertEqual(d['source'], 'qweather')
        m.weather_cities = lambda: ['北京']
        await after._remember_locations()
        self.assertEqual(list(json.loads(path.read_text())), ['name:北京'])

    async def test_pinned_id_never_replaced_by_a_different_namesake(self):
        other = {'name': '伦敦', 'id': 2643743, 'latitude': 51.51, 'longitude': -0.13, 'timezone': 'Europe/London'}
        self.bad = {'get': other, 'find': {'results': [other]}}
        with self.assertRaisesRegex(RuntimeError, 'selected city'):
            await self.weather._om_ensure_loc(self, '伦敦', loc_id='OM6058560')
        self.assertNotIn('OM6058560', self.weather.locs_by_id)

    async def test_qweather_cannot_replace_a_pinned_city_with_another_match(self):
        m, w = self.m, self.weather
        m.load_config = lambda: {'city': '伦敦', 'city_ids': {'伦敦': 'CA01'}}
        m.weather_cities = lambda: ['伦敦']
        m.get_config_city = lambda: '伦敦'
        m.weather_credentials = self.qw
        w._cache_put_loc_id('CA01', {'name': '伦敦', 'id': 'CA01', 'lat': 42.98, 'lon': -81.23, 'tz': 'America/Toronto'})
        await w._remember_locations()
        after = m.Weather()
        wrong = {'location': [{'id': 'GB01', 'name': '伦敦', 'lat': 51.5, 'lon': -0.13}]}
        session = self.session_with('/geo/v2/city/lookup', 200, body=wrong)
        with self.assertRaisesRegex(RuntimeError, 'selected city'):
            await after._ensure_loc(session, 'test.invalid', 'fake', '伦敦')
        exact = await after._om_ensure_loc(self, '伦敦')
        self.assertEqual((exact['id'], exact['lon']), ('CA01', -81.23))
        self.assertNotIn('GB01', after.locs_by_id)

    async def test_recovered_qweather_resolves_exact_free_city_by_coordinates(self):
        w = self.weather
        w._cache_put_loc_id('OM6058560', {'name': '伦敦', 'id': 'OM6058560', 'lat': 42.98, 'lon': -81.23})
        w.locs['伦敦'] = {'name': '伦敦', 'id': 'old', 'lat': 51.51, 'lon': -0.13}
        w._get = AsyncMock(return_value={'location': [{'id': 'correct', 'name': 'London', 'lat': 42.98, 'lon': -81.23}]})
        found = await w._ensure_loc(self, 'test.invalid', 'fake', '伦敦', loc_id='OM6058560')
        self.assertEqual(found['id'], 'correct')
        self.assertEqual(w._get.await_args.args[-1]['location'], '-81.23,42.98')
        await w._ensure_loc(self, 'test.invalid', 'fake', '伦敦', loc_id='OM6058560')
        self.assertEqual(w._get.await_count, 1)

    async def test_world_clock_missing_days_or_hours_uses_complete_model(self):
        fields = dict(current='temperature_2m,weather_code', forecast_days=3, forecast_hours=24,
                      hourly='temperature_2m,weather_code', daily='temperature_2m_max,temperature_2m_min')
        loc = {'lat': 31, 'lon': 121, 'tz': 'UTC'}
        for key in ('hourly', 'daily'):
            self.bad = {'om': self.sample('om')}
            self.bad['om'].pop(key)
            source, data = await self.m.Weather()._free_forecast(self, loc, fields=fields)
            self.assertEqual(source, 'met_no')
            self.assertEqual(len(data['hourly']['time']), 24)
            self.assertGreaterEqual(len(data['daily']['time']), 3)
        self.assertEqual(self.count('air'), 0)

    async def test_other_views_get_backup_models_without_extra_air_or_daily_requests(self):
        self.status['om'] = 503
        loc = {'lat': 31, 'lon': 121, 'tz': 'Asia/Shanghai'}
        source, row = await self.weather._free_forecast(self, loc, fields={'current': 'temperature_2m,weather_code'})
        self.assertEqual(source, 'met_no')
        self.assertEqual(row['current']['temperature_2m'], -2)
        self.assertEqual([tag for tag, _, _ in self.history], ['om', 'met'])
        self.assertNotIn('daily', self.history[0][2])
        source, _ = await self.weather._free_forecast(self, loc, fields={'current': 'temperature_2m,weather_code'})
        self.assertEqual(source, 'met_no')
        self.assertEqual(len(self.history), 2)

    async def test_precipitation_not_carried_across_provider_change(self):
        w = self.weather
        self.m.weather_credentials = self.qw
        await w.get_detail_with_seq(self)
        await w.refresh_outlook(self)
        self.assertIsNotNone(w.outlook('北京')[1]['rain'])
        self.elapsed = 900
        d, _ = await w.get_detail_with_seq(self.session_with('/weather/v1/current/', 503))
        self.assertEqual(d['source'], 'open_meteo_fallback')
        self.assertIsNone(w.outlook('北京')[1]['rain'])
        await w.refresh_outlook(self)
        self.assertEqual(self.calls['/v7/minutely/5m'], 1)
        self.elapsed = 1200
        d, _ = await w.get_detail_with_seq(self)
        self.assertEqual(d['source'], 'qweather')
        await w.refresh_outlook(self)
        self.assertEqual(w.outlook('北京')[1]['rain']['updated'], self.epoch())

    async def test_day_without_any_account_uses_only_lightweight_city_previews(self):
        self.m.weather_cities = lambda: ['北京', '上海', '杭州', '天津']
        for minute in range(1440):
            self.elapsed = minute * 60
            if not minute % 5:
                detail, _ = await self.weather.get_detail_with_seq(self)
                self.assertEqual(detail['source'], 'open_meteo')
                await self.weather.refresh_outlook(self)
            base, _ = await self.weather.get_with_seq(self)
            self.assertTrue(base['ok'])
        self.assertEqual(sum(s == 'om' and 'daily' in args for s, _, args in self.history), 96)
        self.assertEqual(sum(s == 'om' and 'daily' not in args for s, _, args in self.history), 72)
        self.assertEqual(self.count('air'), 24)
        self.assertEqual(len(self.history), 192)
        self.assertFalse(self.path.exists())

    async def test_preview_then_detail_reuses_backup_and_air_failure_is_temporary(self):
        self.m.weather_cities = lambda: ['北京', '上海']
        self.status = {'om': 503}
        self.bad = {'air': {'current': {}}}
        w = self.weather
        await w.refresh_outlook(self)
        self.assertEqual(w.previews['上海']['temp'], '-2')
        d, _ = await w.get_detail_with_seq(self, city='上海')
        self.assertEqual(d['source'], 'met_no')
        self.assertIsNone(d['air'])
        self.assertEqual(self.count('met'), 1)
        self.bad.clear()
        self.elapsed = 900
        d, _ = await w.get_detail_with_seq(self, city='上海')
        self.assertTrue(d['air'])
        self.assertEqual((self.count('air'), self.count('met')), (2, 1))

    def test_update_cancel_and_duplicate_alerts_do_not_reactivate_superseded_warnings(self):
        m = self.m
        old = {'id': 'a', 'headline': '旧暴雨预警', 'color': {'code': 'red'}}
        replacement = {'id': 'b', 'headline': '更新暴雨预警', 'color': {'code': 'blue'},
                       'messageType': {'code': 'update', 'supersedes': ['a']}}
        cancel = {'id': 'c', 'headline': '暴雨预警解除', 'messageType': {'code': 'cancel', 'supersedes': ['b']}}
        active = {'id': 'd', 'headline': '寒潮预警', 'color': {'code': 'yellow'}}
        for rows in ([old, replacement, cancel, active, active], [active, cancel, replacement, old]):
            cleaned = m._clean_alerts(rows)
            self.assertEqual([a['title'] for a in cleaned if not a['lifted']], ['寒潮预警'])
        self.assertEqual([a['title'] for a in m._clean_alerts([old, replacement])], ['更新暴雨预警'])

    async def test_expired_alerts_cannot_crowd_out_active_alerts(self):
        old = [{'id': str(i), 'headline': '已过期', 'expireTime': '2020-01-01T00:00:00Z',
                'color': {'code': 'red'}} for i in range(7)]
        rows = old + [{'id': 'x', 'headline': '有效预警', 'color': {'code': 'yellow'}}]
        self.m.weather_credentials = self.qw
        session = self.session_with('/weatheralert/', 200, body={'alerts': rows})
        det, _ = await self.weather.get_detail_with_seq(session)
        self.assertEqual([a['title'] for a in self.m._live_alerts(det, self.epoch())], ['有效预警'])

    async def test_official_all_clear_wins_during_observation_outage(self):
        self.m.weather_credentials = self.qw
        path = '/weatheralert/'
        good = {'alerts': [{'id': 'a', 'headline': '大风黄色预警'}]}
        old, _ = await self.weather.get_detail_with_seq(self.session_with(path, 200, body=good))
        self.assertEqual(len(old['alerts']), 1)
        self.elapsed = 900
        det, _ = await self.weather.get_detail_with_seq(self.session_with('/weather/v1/current/', 503))
        self.assertEqual(det['source'], 'open_meteo_fallback')
        self.assertEqual(det['alerts'], [])
        self.assertEqual(self.calls['/weatheralert/v1/current/39.00/116.00'], 2)

    async def test_fresh_alert_survives_current_failure_and_free_forecast_outage(self):
        self.m.weather_credentials = self.qw
        original, _ = await self.weather.get_detail_with_seq(self)
        self.status = {k: 503 for k in ('om', 'met', 'civil')}
        self.elapsed = 900
        normal = self.get

        def fault(url, **kw):
            if '/weatheralert/' in url:
                return self._reply({'alerts': [{'headline': '暴雪红色预警', 'color': {'code': 'red'}}]})
            return normal(url, **kw)

        self.get = fault
        d, _ = await self.weather.get_detail_with_seq(self.session_with('/weather/v1/current/', 503))
        self.assertEqual(d['updated'], original['updated'])
        self.assertEqual([a['title'] for a in d['alerts']], ['暴雪红色预警'])
        self.assertEqual(d['alerts_at'], self.epoch())

    async def test_stale_invalid_or_future_observations_use_another_source(self):
        self.m.weather_credentials = self.qw
        for age, value in [(10800, 2), (-7200, 2), (0, -9999), (0, 888)]:
            stamp = dt.datetime.fromtimestamp(self.epoch() - age, dt.timezone.utc)
            raw = {'validTime': stamp.isoformat(), 'temperature': {'value': value}}
            bad = self.session_with('/weather/v1/current/', 200, body=raw)
            d, _ = await self.m.Weather().get_detail_with_seq(bad)
            self.assertEqual(d['source'], 'open_meteo_fallback')

    async def test_expired_hourly_series_not_marked_as_updated(self):
        self.m.weather_credentials = self.qw
        start = dt.datetime.fromtimestamp(self.epoch() - 2 * 86400, dt.timezone.utc)
        raw = {'hours': [{'temperature': {'value': 0}, 'forecastTime': (start + dt.timedelta(hours=i)).isoformat()}
                         for i in range(24)]}
        w = self.weather
        d, _ = await w.get_detail_with_seq(self.session_with('/weather/v1/hourly/', 200, body=raw))
        self.assertEqual(d['source'], 'qweather')
        self.assertEqual((d['hourly'], d['hourly_at']), ([], 0))

    async def test_qweather_honors_retry_after_http_date(self):
        self.m.weather_credentials = self.qw
        path = '/weather/v1/current/'
        session = self.session_with(path, 429, retry_after=formatdate(self.epoch() + 2400, usegmt=True))
        await self.weather.get_detail_with_seq(session)
        self.elapsed = 905
        d, _ = await self.weather.get_detail_with_seq(self)
        self.assertEqual(d['source'], 'open_meteo_fallback')
        self.assertEqual(self.calls[path + '39.00/116.00'], 1)
        self.elapsed = 2401
        recovered, _ = await self.weather.get_detail_with_seq(self)
        self.assertEqual(recovered['source'], 'qweather')

    async def test_limited_city_search_uses_public_results_and_resumes_after_deadline(self):
        m, w = self.m, self.weather
        m.weather_credentials = self.qw
        path = '/geo/v2/city/lookup'
        self.bad['find'] = {'results': [{'name': '伦敦', 'id': 2643743, 'country': '英国',
                                         'latitude': 51.5, 'longitude': -0.1, 'timezone': 'Europe/London'}]}
        session = self.session_with(path, 429, retry_after=formatdate(self.epoch() + 2400, usegmt=True))
        items, src, _ = await w.search_cities_ex(session, 'London')
        self.assertEqual((src, items[0]['name']), ('open_meteo', '伦敦'))
        self.elapsed = 905
        self.assertEqual((await w.search_cities_ex(self, '伦敦'))[1], 'open_meteo')
        self.assertEqual(self.calls[path], 1)
        self.elapsed = 2401
        lookup = self.session_with(path, 200, body={'code': '200', 'location': [
            {'id': 'GB101', 'name': '伦敦', 'lat': '51.5', 'lon': '-0.1'}]})
        results = await asyncio.gather(*(w.search_cities_ex(lookup, '伦敦') for _ in range(3)))
        self.assertTrue(all(r[1] == 'qweather' and r[0][0]['id'] == 'GB101' for r in results))
        self.assertEqual(self.calls[path], 2)
        await w._remember_locations()
        self.assertFalse((m.STATE / 'weather-locations.json').exists())

    async def test_slow_geocoding_backs_off_even_during_manual_refresh(self):
        m, w = self.m, self.weather
        m.weather_credentials = self.qw
        usual, m.QW_PRIMARY_TIMEOUT = m.QW_PRIMARY_TIMEOUT, 1
        original = w._request_qw
        async def stall(session, host, key, path, params, **kw):
            if path == '/geo/v2/city/lookup':
                await asyncio.sleep(10)
            return await original(session, host, key, path, params, **kw)
        w._request_qw = AsyncMock(side_effect=stall)
        for self.elapsed in (0, 35, 70):
            det, _ = await w.get_detail_with_seq(self, force=True)
            self.assertEqual(det['source'], 'open_meteo_fallback')
        self.assertEqual(w._request_qw.await_count, 1)
        self.elapsed = 310
        w._request_qw, m.QW_PRIMARY_TIMEOUT = original, usual
        self.assertEqual((await w.get_detail_with_seq(self, force=True))[0]['source'], 'qweather')

    async def test_one_stalled_preview_does_not_block_the_other_city(self):
        m, w = self.m, self.weather
        m.weather_cities = lambda: ['北京', '上海', '天津']
        first, second, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def preview(session, host, key, city, generation):
            if city == '上海':
                first.set()
                await resume.wait()
            else:
                second.set()
        w._preview_city = preview
        pending = asyncio.create_task(w.refresh_outlook(self))
        try:
            await asyncio.wait_for(first.wait(), 5)
            await asyncio.wait_for(second.wait(), 5)
        finally:
            resume.set()
            await pending

    async def test_confirmed_geo_survives_a_restart_without_storing_queries_or_keys(self):
        m, w = self.m, self.weather
        m.weather_credentials = self.qw
        cities = ['北京', '上海', '杭州', '天津']
        m.weather_cities = lambda: cities
        geo = '/geo/v2/city/lookup'
        original = self.get
        def serve(url, **kw):
            res = original(url, **kw)
            if geo in url:
                city = kw['params']['location']
                row = dict(id='10100000' + str(cities.index(city)), name=city, country='中国',
                           lat=39, lon=116 if city == '北京' else 121, tz='UTC')
                return self._reply({'location': [row]})
            return res
        self.get = serve
        await w.get_detail_with_seq(self)
        await w.refresh_outlook(self)
        self.assertEqual(self.calls[geo], 4)
        path = m.STATE / 'weather-locations.json'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('fake', path.read_text())
        self.assertEqual(set(json.loads(path.read_text())), {'name:' + c for c in cities})
        self.elapsed = 120
        after = m.Weather()
        det, _ = await after.get_detail_with_seq(self)
        await after.refresh_outlook(self)
        self.assertEqual(self.calls[geo], 4)
        self.assertEqual(det['source'], 'qweather')
        self.assertEqual(len(after.outlook('北京')[1]['rain']['points']), 24)
        self.assertEqual(len(after.previews), 3)
        self.elapsed = 7 * 86400 + 1
        rebooted = m.Weather()
        await rebooted.get_detail_with_seq(self)
        self.assertEqual(self.calls[geo], 5)

    async def test_corrupt_location_response_cannot_poison_future_weather(self):
        m, w = self.m, self.weather
        m.weather_credentials = self.qw
        path = '/geo/v2/city/lookup'
        broken = {'location': [{'name': '北京', 'id': '101010100', 'lat': 99, 'lon': 116}]}
        first, _ = await w.get_detail_with_seq(self.session_with(path, 200, body=broken))
        self.assertEqual(first.get('source'), 'open_meteo_fallback')
        self.assertNotIn('101010100', w.locs_by_id)
        self.elapsed = 300
        recovered, _ = await w.get_detail_with_seq(self)
        self.assertEqual((recovered['source'], self.calls[path]), ('qweather', 2))

    async def test_cached_model_retains_fetch_time_while_advancing_periods(self):
        self.status['om'] = 503
        w = self.weather
        self.headers['met'] = {'Expires': formatdate(self.epoch() + 5400, usegmt=True)}
        loc = await w._om_ensure_loc(self, '北京')
        _, first = await w._free_forecast(self, loc)
        self.assertFalse(first.get('_cached') or '_at' in first)
        d0, _ = await w.get_detail_with_seq(self)
        self.elapsed = 3600
        d1, _ = await w.get_detail_with_seq(self)
        self.assertEqual((self.count('met'), d1['source']), (1, 'met_no'))
        self.assertEqual(d1['updated'], d0['updated'])
        self.assertEqual(d1['hourly_at'], d0['hourly_at'])
        self.assertEqual(d1['hourly'][0]['ts'] - d0['hourly'][0]['ts'], 3600)

    async def test_malformed_air_payload_does_not_replace_valid_forecast(self):
        m = self.m
        m.weather_credentials = self.qw
        for pols in (True, [{'code': 'pm10', 'concentration': {'value': float('nan')}},
                            {'code': 'co', 'concentration': {'value': -1}}]):
            data = {'indexes': [{'code': 'cn-mee', 'aqi': 51}], 'pollutants': pols}
            det, _ = await m.Weather().get_detail_with_seq(self.session_with('/airquality/', 200, body=data))
            self.assertEqual(det['source'], 'qweather')
            self.assertEqual(det['air']['aqi'], '51')
            self.assertEqual(det['air']['pollutants'], [])

    async def test_outage_filters_expired_forecasts_without_erasing_last_reading(self):
        w = self.weather
        det, _ = await w.get_detail_with_seq(self)
        first_sig = self.m._weather_now_view(det, self.epoch())[0]
        self.elapsed = 8 * 86400
        self.status = {s: 503 for s in self.source.values()}
        with self.assertLogs(level='WARNING'):
            stale, _ = await w.get_detail_with_seq(self)
        sig, patch = self.m._weather_now_view(stale, self.epoch())
        shown = {**stale, **patch}
        self.assertEqual((shown['daily'], shown['hourly'], shown['indices']), ([], [], []))
        self.assertEqual((shown['now'], shown['updated']), (det['now'], det['updated']))
        self.assertNotEqual(first_sig, sig)
        self.assertEqual((len(det['daily']), len(det['hourly'])), (7, 24))

    async def test_optional_columns_do_not_break_good_public_forecast(self):
        raw = self.sample('om')
        raw['daily'].update(uv_index_max=True, sunrise=123, precipitation_sum=[-9] * 7)
        raw['hourly'].update(precipitation_probability=[230, -1, 0], wind_speed_10m={'bad': 1})
        raw['current'].update(relative_humidity=115, precipitation=-1, visibility=-5)
        self.bad = {'om': raw}
        d, _ = await self.weather.get_detail_with_seq(self)
        self.assertTrue(d.get('ok'))
        self.assertEqual((d['source'], len(d['daily']), len(d['hourly'])), ('open_meteo', 7, 24))
        self.assertEqual([r['pop'] for r in d['hourly'][:3]], ['', '', '0'])
        self.assertEqual([d['now'][k] for k in ('humidity', 'precip', 'vis')], ['', '', ''])
        self.assertEqual(d['daily'][0]['precip'], '')
        self.assertEqual(self.count('met'), 0)

    async def test_missing_free_metrics_cannot_generate_dry_or_uv_advice(self):
        d, _ = await self.weather.get_detail_with_seq(self)
        self.assertEqual([x['name'] for x in d['indices']], ['穿衣'])

    async def test_qweather_optional_metrics_must_not_replace_good_temperature(self):
        self.m.weather_credentials = self.qw
        raw = {'temperature': {'value': 0}, 'condition': {'text': '晴', 'code': '100'},
               'wind': True, 'pressure': 'unavailable', 'precipitation': {'amount': {'value': -1}},
               'humidity': 2, 'cloudCover': -0.1}
        d, _ = await self.weather.get_detail_with_seq(self.session_with('/weather/v1/current/', 200, body=raw))
        self.assertEqual((d['source'], d['now']['temp']), ('qweather', '0'))
        self.assertEqual([d['now'][k] for k in ('wind_speed', 'pressure', 'precip', 'humidity', 'cloud')], [''] * 5)
        self.assertEqual(self.count('om'), 0)

    async def test_only_valid_weather_codes_can_select_open_meteo(self):
        raw = self.sample('om')
        raw['current']['weather_code'] = False
        self.bad = {'om': raw}
        d, _ = await self.weather.get_detail_with_seq(self)
        self.assertEqual(d['source'], 'met_no')

    async def test_same_public_forecast_in_flight_is_shared_and_cancellation_is_local(self):
        w = self.weather
        loc = {'lat': 39, 'lon': 116, 'tz': 'UTC'}
        original = self.get
        entered, release = asyncio.Event(), asyncio.Event()
        def slow(url, **kw):
            response = original(url, **kw)
            read = response.content.read
            async def wait(*a, **k):
                entered.set()
                await release.wait()
                return await read(*a, **k)
            response.content.read = wait
            return response
        self.get = slow
        tasks = [asyncio.create_task(w._free_forecast(self, loc)) for _ in range(3)]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            tasks[0].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await tasks[0]
        finally:
            release.set()
        self.assertEqual([src for src, _ in await asyncio.gather(*tasks[1:])], ['open_meteo'] * 2)
        self.assertEqual(self.count('om'), 1)
        self.assertEqual(self.count('met'), 0)
        self.elapsed = 901
        await w._free_forecast(self, loc)
        self.assertEqual(self.count('om'), 2)
