#!/usr/bin/env python3
"""Regression suite r82 (2026-12-17): Free-key Open-Meteo weather fallback for Home & Admin.

Verifies:
1. When QWeather is unconfigured, Home summary (/api/home/weather), detail (/api/home/weather/detail),
   global city search, and city switching (POST /api/home/config) seamlessly run on Open-Meteo
   (free, no API key), with built-in 49 Chinese cities resolving with zero geo roundtrips.
2. When QWeather is configured but transiently fails (HTTP 403/502/network error), Home
   automatically falls back to Open-Meteo (source='open_meteo_fallback') with a shorter retry TTL
   (WEATHER_FALLBACK_TTL=300s) and cleanly recovers to QWeather once available (ignoring OM* IDs).
3. China HJ 633-2012 AQI calculation (including CO ug/m3 -> mg/m3), WMO day/night icon mapping,
   trace-drizzle smoothing, derived life indices, and UI/Admin source hints.
"""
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

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()


def _resolve(device_path: str, repo_rel: str) -> Path:
    if IS_REPO:
        return DEV_DIR / repo_rel
    return Path(device_path)


HOME_PY = _resolve('/usr/local/bin/thinksmart-home.py', 'home/thinksmart-home.py')
HOME_HTML = _resolve('/usr/local/share/thinksmart-home/index.html', 'home/web/index.html')
ADMIN_PY = _resolve('/usr/local/bin/thinksmart-admin.py', 'admin/thinksmart-admin.py')
ADMIN_HTML = _resolve('/usr/local/share/thinksmart-admin/index.html', 'admin/web/index.html')
V2_JS = _resolve('/opt/thinksmart/client/1.0.0-self/web/v2/settings.js', 'xiaozhi-client/web/v2/settings.js')
SETTINGS_API_PY = _resolve('/opt/thinksmart/client/1.0.0-self/thinksmart_client/settings_api.py', 'xiaozhi-client/thinksmart_client/settings_api.py')
GET_WEATHER_PY = _resolve(
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/plugins_func/functions/get_weather.py',
    'xiaozhi-hub/main/xiaozhi-server/plugins_func/functions/get_weather.py',
)
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
if str(SYS_BIN) not in sys.path:
    sys.path.insert(0, str(SYS_BIN))


class _FakeContent:
    def __init__(self, raw: bytes):
        self._b = raw

    async def read(self, _n: int = -1) -> bytes:
        out, self._b = self._b, b''
        return out


class _FakeResp:
    def __init__(self, payload, status: int = 200):
        self.status = status
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode('utf-8')
        self.content = _FakeContent(raw)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


class _FakeOpenMeteoSession:
    def __init__(self, *, qw_fail: bool = False, om_geo_fail: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.qw_fail = qw_fail
        self.om_geo_fail = om_geo_fail

    def get(self, url: str, params=None, **_kw):
        p = dict(params or {})
        self.calls.append((url, p))
        if 'qweather' in url or 'geo.example.com' in url:
            if self.qw_fail:
                return _FakeResp({'code': '403'}, status=403)
            if '/geo/v2/city/lookup' in url:
                return _FakeResp({
                    'code': '200',
                    'location': [{'id': '101010100', 'name': '北京', 'adm1': '北京市', 'adm2': '北京',
                                  'country': '中国', 'tz': 'Asia/Shanghai', 'lat': '39.90', 'lon': '116.40'}],
                })
            point = {'temperature': {'value': 6}, 'feelsLike': {'value': 4}, 'humidity': 0.35,
                     'condition': {'text': '晴', 'code': '100'}, 'wind': {'direction': {'degree': 0}, 'scale': 2}}
            hour = dt.datetime.now(ZoneInfo('Asia/Shanghai')).replace(minute=0, second=0, microsecond=0)
            start = hour.replace(hour=0)
            if '/weather/v1/current/' in url:
                return _FakeResp(dict(point, validTime=hour.isoformat()))
            if '/weather/v1/daily/' in url:
                return _FakeResp({'days': [
                    {'forecastStartTime': (start + dt.timedelta(days=i)).isoformat(), 'temperatureMax': {'value': 8},
                     'temperatureMin': {'value': -2}, 'daytime': point, 'nighttime': point,
                     'astro': {'sunrise': (start + dt.timedelta(days=i, hours=7, minutes=31)).isoformat(),
                               'sunset': (start + dt.timedelta(days=i, hours=16, minutes=52)).isoformat()}}
                    for i in range(7)]})
            if '/weather/v1/hourly/' in url:
                return _FakeResp({'hours': [dict(point, forecastTime=(hour + dt.timedelta(hours=i)).isoformat())
                                            for i in range(24)]})
            return _FakeResp({'code': '200', 'daily': [], 'alerts': []})

        if 'geocoding-api.open-meteo.com/v1/get' in url:
            gid = str(p.get('id') or '')
            if gid == '6058560':
                return _FakeResp({
                    'id': 6058560, 'name': '伦敦', 'admin1': '安大略', 'country': '加拿大',
                    'timezone': 'America/Toronto', 'latitude': 42.9834, 'longitude': -81.2330,
                })
            return _FakeResp({'error': True}, status=404)

        if 'geocoding-api.open-meteo.com' in url:
            if self.om_geo_fail:
                raise ConnectionError('geo down')
            q = str(p.get('name') or '')
            if q in ('多伦多', 'Toronto'):
                return _FakeResp({
                    'results': [{
                        'id': 6167865, 'name': '多伦多', 'admin1': '安大略', 'admin2': '多伦多',
                        'country': '加拿大', 'timezone': 'America/Toronto',
                        'latitude': 43.7064, 'longitude': -79.3986, 'population': 2794356,
                    }],
                })
            if q == '伦敦':
                return _FakeResp({
                    'results': [
                        {'id': 9990001, 'name': '伦敦机场', 'admin1': '英格兰', 'country': '英国',
                         'feature_code': 'AIRP', 'timezone': 'Europe/London', 'latitude': 51.47, 'longitude': -0.45},
                        {'id': 2643743, 'name': '伦敦', 'admin1': '英格兰', 'country': '英国',
                         'feature_code': 'PPLC', 'population': 8961989, 'timezone': 'Europe/London', 'latitude': 51.5085, 'longitude': -0.1257},
                        {'id': 6058560, 'name': '伦敦', 'admin1': '安大略', 'country': '加拿大',
                         'feature_code': 'PPL', 'population': 346765, 'timezone': 'America/Toronto', 'latitude': 42.9834, 'longitude': -81.2330},
                    ],
                })
            if q == 'bj':
                return _FakeResp({
                    'results': [
                        {'id': 3161001, 'name': 'Bjørkelangen', 'admin1': 'Viken', 'country': '挪威',
                         'feature_code': 'PPL', 'population': 3400, 'timezone': 'Europe/Oslo', 'latitude': 59.88, 'longitude': 11.56},
                    ],
                })
            return _FakeResp({'results': []})

        if 'air-quality-api.open-meteo.com' in url:
            return _FakeResp({
                'timezone': 'Asia/Shanghai',
                'current': {
                    'time': dt.datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),
                    'pm2_5': 27.8, 'pm10': 31.1, 'nitrogen_dioxide': 22.0,
                    'ozone': 52.0, 'sulphur_dioxide': 8.6, 'carbon_monoxide': 689.0,
                },
            })

        if 'api.open-meteo.com' in url:
            lat = float(p.get('latitude') or 39.9)
            tz_name = 'America/Toronto' if lat > 42.5 else 'Asia/Shanghai'
            now = dt.datetime.now(ZoneInfo(tz_name))
            start = now.replace(minute=0, second=0, microsecond=0)
            dates = [(now.date() + dt.timedelta(days=i)).isoformat() for i in range(7)]
            return _FakeResp({
                'timezone': tz_name,
                'current': {
                    'time': now.isoformat(),
                    'temperature_2m': 1.2,
                    'relative_humidity_2m': 34,
                    'apparent_temperature': -4.7,
                    'is_day': 1,
                    'precipitation': 0.0,
                    'weather_code': 0,
                    'cloud_cover': 7,
                    'surface_pressure': 1021.2,
                    'wind_speed_10m': 17.1,
                    'wind_direction_10m': 340,
                    'dew_point_2m': -12.9,
                    'visibility': 18680.0,
                },
                'hourly': {
                    'time': [(start + dt.timedelta(hours=i)).isoformat() for i in range(24)],
                    'temperature_2m': [1.0 + (i % 5) for i in range(24)],
                    'weather_code': [0 if i < 12 else 2 for i in range(24)],
                    'precipitation_probability': [5 if i < 18 else 35 for i in range(24)],
                    'wind_speed_10m': [14.0 for _ in range(24)],
                    'wind_direction_10m': [330 for _ in range(24)],
                    'is_day': [1 if 7 <= (13 + i) % 24 < 17 else 0 for i in range(24)],
                },
                'daily': {
                    'time': dates,
                    'weather_code': [0, 51, 61, 3, 71, 2, 0],
                    'temperature_2m_max': [4.2, 5.1, 3.0, 2.5, -1.0, 1.5, 4.0],
                    'temperature_2m_min': [-6.4, -5.2, -4.0, -7.0, -9.2, -6.0, -5.5],
                    'sunrise': [d + 'T07:31' for d in dates],
                    'sunset': [d + 'T16:52' for d in dates],
                    'uv_index_max': [2.4, 2.0, 1.2, 1.5, 1.0, 2.2, 2.8],
                    'precipitation_sum': [0.0, 0.1, 4.5, 0.0, 3.2, 0.0, 0.0],
                    'wind_speed_10m_max': [18.0 for _ in range(7)],
                    'wind_direction_10m_dominant': [340 for _ in range(7)],
                },
            })
        raise AssertionError(f'unexpected URL {url}')


def _load_home():
    spec = importlib.util.spec_from_file_location('ts_home_r82', str(HOME_PY))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FreeWeatherFallbackTests(unittest.TestCase):
    def test_01_ui_and_admin_contracts_and_js_syntax(self):
        home_html = HOME_HTML.read_text(encoding='utf-8')
        self.assertIn("d.source === 'open_meteo_fallback'", home_html)
        self.assertIn('免 Key 天气 · Open-Meteo', home_html)
        self.assertIn('max-width: 600px; overflow-x: auto', home_html)
        self.assertIn('if (wpOpen()) loadWeatherDetail(false, wpCurCity);', home_html)
        self.assertIn("$('wpRef').onclick = () => loadWeatherDetail(true, wpCurCity);", home_html)
        self.assertIn('空气质量数据暂不可用，稍后自动重试', home_html)

        v2_js = V2_JS.read_text(encoding='utf-8')
        for marker in ('wxSourceHint', 'qweather_configured', 'Open-Meteo', 'crossProv'):
            self.assertIn(marker, v2_js)
        self.assertNotIn('配置和风天气后，即可搜索多伦多', v2_js)

        if SETTINGS_API_PY.is_file():
            self.assertIn('timeout=14.0', SETTINGS_API_PY.read_text(encoding='utf-8'))

        adm_py = ADMIN_PY.read_text(encoding='utf-8')
        self.assertIn("'free_fallback': True", adm_py)
        self.assertIn('免 Key 天气可用', adm_py)
        self.assertIn('/api/home/weather/invalidate', adm_py)

        adm_html = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn('正在用免费天气', adm_html)
        self.assertIn('正在用和风', adm_html)
        rm_blk = adm_html[adm_html.index("$('qwExtraChips').addEventListener('click'"):adm_html.index('function addExtraCity()')]
        self.assertIn("touchCfg($('qwExtraChips'))", rm_blk)

        if GET_WEATHER_PY.is_file():
            gw_src = GET_WEATHER_PY.read_text(encoding='utf-8')
            self.assertIn('if w_sc == "0" or w_dir == "无风":', gw_src)
            self.assertIn('hts <= now_ts - step * 3600', gw_src)

        node_bin = shutil.which('node')
        if node_bin:
            scripts = [('v2/settings.js', v2_js)]
            for lbl, html in (('home/index.html', home_html), ('admin/index.html', adm_html)):
                for i, sc in enumerate(re.findall(r'<script[^>]*>(.*?)</script>', html, re.S)):
                    if sc.strip():
                        scripts.append((f'{lbl}#{i}', sc))
            for lbl, src in scripts:
                with tempfile.NamedTemporaryFile('w', suffix='.js', encoding='utf-8', delete=False) as tf:
                    tf.write(src)
                    tf_name = tf.name
                try:
                    rn = subprocess.run([node_bin, '--check', tf_name], capture_output=True, text=True)
                    self.assertEqual(rn.returncode, 0, f'{lbl}: {rn.stderr}')
                finally:
                    with mock.patch.dict(os.environ, {}):
                        try:
                            os.unlink(tf_name)
                        except OSError:
                            pass

    def test_02_open_meteo_primary_and_qweather_failover_runtime(self):
        try:
            hm = _load_home()
        except Exception as exc:
            self.skipTest(f'thinksmart-home.py not importable locally: {exc}')

        # 1) Unit checks on HJ 633 AQI, WMO mapping, trace drizzle, and derived indices
        air_s, air_d = hm._om_air_from_current({
            'pm2_5': 27.8, 'pm10': 31.1, 'nitrogen_dioxide': 22.0,
            'ozone': 52.0, 'sulphur_dioxide': 8.6, 'carbon_monoxide': 689.0,
        })
        self.assertEqual(air_s, {'aqi': '40', 'category': '优'})
        self.assertEqual(air_d['primary'], '')
        co_row = next(p for p in air_d['pollutants'] if p['code'] == 'co')
        self.assertEqual(co_row['value'], '0.7')
        self.assertEqual(co_row['unit'], 'mg/m³')

        air_bad, air_bad_d = hm._om_air_from_current({'pm2_5': 150.0, 'pm10': 80.0})
        self.assertEqual(air_bad, {'aqi': '200', 'category': '中度污染'})
        self.assertEqual(air_bad_d['primary'], 'PM2.5')
        # Upper SO2 breakpoint (no abrupt 200->500 jump) and NaN/Inf safety
        air_so2, _ = hm._om_air_from_current({'sulphur_dioxide': 850.0})
        self.assertTrue(200 < int(air_so2['aqi']) < 220, air_so2)
        self.assertEqual(hm._om_air_from_current({'pm2_5': float('nan'), 'pm10': float('inf')}), (None, None))
        self.assertEqual(hm._om_num_str(float('nan')), '')
        self.assertEqual(hm._om_num_str(float('inf')), '')
        self.assertEqual(hm._om_num_str(True), '')
        self.assertEqual(hm._om_num_str(-0.01, 1), '0.0')
        self.assertEqual(hm._om_wind_pair(340, 0.2), ('无风', '0'))
        self.assertEqual(hm._om_wind_dir(float('inf')), '')
        self.assertEqual(hm._om_wind_scale(float('nan')), '')
        self.assertEqual(hm._om_strip_city_suffix('沙市区'), '沙市')
        self.assertEqual(hm._om_strip_city_suffix('浦东新区'), '浦东')
        self.assertEqual(hm._om_strip_city_suffix('呼和浩特市'), '呼和浩特')
        self.assertIn('海淀', hm._om_query_candidates('北京海淀区'))
        self.assertTrue(hm._builtin_city_search('杭州市'))

        self.assertEqual(hm._om_wmo_info(0, is_day=False), ('晴', '150'))
        self.assertEqual(hm._om_wmo_info(51, is_day=True, precip_mm=0.1, is_daily=True), ('多云', '101'))
        self.assertEqual(hm._om_wmo_info(51, is_day=True, precip_mm=0.5, is_daily=True), ('零星小雨', '309'))
        idxs = hm._om_build_indices(1.2, 4.2, -6.4, 34, 3, 2.4, 0.0, 40)
        self.assertEqual([x['type'] for x in idxs], ['3', '9', '1', '5', '8', '2'])
        # All 49 built-in cities + extra popular voice cities have verified coordinates
        for name, _adm2, _adm1, _py in hm._BUILTIN_CITY_CATALOG:
            self.assertIn(name, hm._BUILTIN_CITY_COORDS, f'missing coord for {name}')
        for extra_cn in ('宁波', '无锡', '珠海', '桂林', '大理', '丽江', '西双版纳', '林芝', '敦煌', '喀什'):
            self.assertIn(extra_cn, hm._BUILTIN_CITY_COORDS, f'missing voice city coord for {extra_cn}')

        async def _run():
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                cfg_p = td_p / 'config.json'
                cfg_p.write_text(json.dumps({'city': '北京', 'extra_cities': ['上海']}), encoding='utf-8')
                with (
                    mock.patch.object(hm, 'STATE', td_p),
                    mock.patch.object(hm, 'CONFIG_PATH', cfg_p),
                    mock.patch.object(hm, 'weather_credentials', return_value=(None, None)),
                    mock.patch.object(hm, 'qweather_jwt_fast', return_value=False),
                ):
                    hm._HOME_CFG_MEMO['checked_mono'] = 0.0
                    w = hm.Weather()
                    sess = _FakeOpenMeteoSession()

                    # A) Unconfigured QWeather -> built-in Beijing hits Open-Meteo directly with 0 geo calls!
                    base, seq1 = await w.get_with_seq(sess)
                    self.assertTrue(base['ok'])
                    self.assertEqual(base['source'], 'open_meteo')
                    self.assertEqual(base['city'], '北京')
                    self.assertEqual(base['tz'], 'Asia/Shanghai')
                    self.assertEqual(base['now']['temp'], '1')
                    self.assertEqual(base['now']['icon'], '100')
                    self.assertEqual(base['now']['wind_dir'], '北风')
                    self.assertEqual(base['air'], {'aqi': '40', 'category': '优'})
                    self.assertEqual(len(base['daily']), 3)
                    self.assertEqual(base['daily'][0]['sunrise'], '07:31')
                    self.assertEqual(base['daily'][1]['text'], '多云')   # 0.1mm trace drizzle smoothed
                    self.assertEqual(w.ttl, hm.WEATHER_TTL)
                    self.assertFalse(any('geocoding-api' in u for u, _ in sess.calls), 'built-in city must skip geo API')

                    # B) Detail for overseas city Toronto without QWeather -> resolves via Open-Meteo Geo
                    det, _ = await w.get_detail_with_seq(sess, city='多伦多')
                    self.assertTrue(det['ok'])
                    self.assertEqual(det['source'], 'open_meteo')
                    self.assertEqual(det['city'], '多伦多')
                    self.assertEqual(det['tz'], 'America/Toronto')
                    self.assertEqual(len(det['hourly']), 24)
                    self.assertEqual(len(det['daily']), 7)
                    self.assertEqual(det['now']['vis'], '19')
                    self.assertEqual(det['now']['pressure'], '1021')
                    self.assertEqual(det['now']['dew'], '-13')
                    self.assertEqual(len(det['indices']), 6)
                    self.assertEqual(det['alerts'], [])
                    self.assertEqual(w.detail_map['多伦多']['ttl'], hm.WEATHER_TTL)

                    # C) Global city search without QWeather: filters airports, puts pinyin 'bj' -> 北京 first, supports fallback
                    items_ld, src_ld, rsn_ld = await w.search_cities_ex(sess, '伦敦')
                    self.assertEqual((src_ld, rsn_ld), ('open_meteo', ''))
                    self.assertEqual([it['id'] for it in items_ld], ['OM2643743', 'OM6058560'])
                    items_bj, src_bj, _ = await w.search_cities_ex(sess, 'bj')
                    self.assertEqual(src_bj, 'open_meteo')
                    self.assertEqual(items_bj[0]['name'], '北京')
                    # Direct /v1/get?id= lookup preserves homonymous Canada London after cold cache!
                    w_cold = hm.Weather()
                    loc_ca = await w_cold._om_ensure_loc(sess, '伦敦', loc_id='OM6058560')
                    self.assertEqual(loc_ca['tz'], 'America/Toronto')
                    self.assertEqual(w_cold.locs['伦敦']['id'], 'OM6058560')
                    # city_tz_hint works across stale QWeather ID vs OM loc
                    if hm._tz_mod is not None:
                        from zoneinfo import ZoneInfo
                        w_cold.loc = loc_ca
                        with mock.patch.object(hm, '_local_tz', return_value=ZoneInfo('Asia/Shanghai')):
                            tzh = hm.city_tz_hint({'city': '伦敦', 'city_ids': {'伦敦': 'CA9999'}}, w_cold)
                            self.assertIsNotNone(tzh)
                            self.assertEqual(tzh['timezone'], 'America/Toronto')
                    items_py, src_py, rsn_py = await w.search_cities_ex(sess, 'hhht')
                    self.assertEqual((src_py, rsn_py), ('builtin', 'fallback'))
                    self.assertEqual(items_py[0]['name'], '呼和浩特')
                    # Offline geo error falls back to builtin catalog
                    sess_err = _FakeOpenMeteoSession(om_geo_fail=True)
                    items_e, src_e, rsn_e = await w.search_cities_ex(sess_err, 'beijing')
                    self.assertEqual((src_e, rsn_e), ('builtin', 'error'))
                    self.assertEqual(items_e[0]['name'], '北京')

                # D) Configured QWeather fails (403) -> automatic Open-Meteo fallback with 300s TTL, then recovers!
                with (
                    mock.patch.object(hm, 'STATE', td_p),
                    mock.patch.object(hm, 'CONFIG_PATH', cfg_p),
                    mock.patch.object(hm, 'weather_credentials', return_value=('geo.example.com', 'qwkey123')),
                    mock.patch.object(hm, 'qweather_jwt_fast', return_value=False),
                    mock.patch.object(hm, 'qweather_jwt', return_value=None),
                    mock.patch.object(hm, '_qw_jwt_prod_fast', return_value=(False, None)),
                ):
                    hm._HOME_CFG_MEMO['checked_mono'] = 0.0
                    w2 = hm.Weather()
                    sess_fail = _FakeOpenMeteoSession(qw_fail=True)
                    det_fb, _ = await w2.get_detail_with_seq(sess_fail, city='北京')
                    self.assertTrue(det_fb['ok'])
                    self.assertEqual(det_fb['source'], 'open_meteo_fallback')
                    self.assertEqual(w2.detail_map['北京']['ttl'], hm.WEATHER_FALLBACK_TTL)
                    self.assertEqual(w2.ttl, hm.WEATHER_FALLBACK_TTL)
                    # Now QWeather recovers -> skips cached OM* ID and fetches QWeather cleanly!
                    sess_ok = _FakeOpenMeteoSession(qw_fail=False)
                    w2.detail_map['北京']['last_force'] = 0.0
                    w2.last_force = 0.0
                    det_qw, _ = await w2.get_detail_with_seq(sess_ok, force=True, city='北京')
                    self.assertTrue(det_qw['ok'])
                    self.assertEqual(det_qw['source'], 'qweather')
                    self.assertEqual(det_qw['now']['temp'], '6')
                    self.assertEqual(w2.detail_map['北京']['ttl'], hm.WEATHER_TTL)
                    self.assertFalse(
                        any(str(p.get('location') or '').startswith('OM') for u, p in sess_ok.calls if 'geo.example.com' in u),
                        f'QWeather must ignore OM* IDs: {sess_ok.calls}',
                    )

                # E) POST /api/home/config allows changing to built-in or global cities even without QWeather!
                from aiohttp.test_utils import TestClient, TestServer
                with (
                    mock.patch.object(hm, 'STATE', td_p),
                    mock.patch.object(hm, 'CONFIG_PATH', cfg_p),
                    mock.patch.object(hm, 'weather_credentials', return_value=(None, None)),
                    mock.patch.object(hm, 'qweather_jwt_fast', return_value=False),
                ):
                    hm._HOME_CFG_MEMO['checked_mono'] = 0.0
                    test_weather = hm.Weather()
                    with mock.patch.object(hm, 'Weather', return_value=test_weather):
                        app = hm.make_app(inbox=hm.Inbox(td_p / 'messages.json'))
                    sess_cfg = _FakeOpenMeteoSession()
                    orig_box = {}

                    async def _swap_sess(a):
                        orig_box['s'] = a.get(hm.SESSION)
                        a[hm.SESSION] = sess_cfg

                    async def _restore_sess(a):
                        if orig_box.get('s') is not None:
                            a[hm.SESSION] = orig_box['s']

                    app.on_startup.append(_swap_sess)
                    app.on_cleanup.insert(0, _restore_sess)
                    hdrs = {'Host': '127.0.0.1:8095'}
                    async with TestClient(TestServer(app)) as cli:
                        endpoint = '/api/home/weather/free-test'
                        probe = {'city': '杭州'}
                        self.assertEqual((await cli.post(endpoint, json=probe, headers=hdrs)).status, 403)
                        internal = {**hdrs, 'X-TS-Internal': '1'}
                        web_origin = {**internal, 'Origin': 'http://127.0.0.1:8095'}
                        self.assertEqual((await cli.post(endpoint, json=probe, headers=web_origin)).status, 403)
                        self.assertEqual((await cli.post(endpoint, json={'city': ''}, headers=internal)).status, 400)
                        previous = cfg_p.read_bytes()
                        first = await (await cli.post(endpoint, json=probe, headers=internal)).json()
                        self.assertEqual(first['source'], 'open_meteo')
                        self.assertFalse(first['cached'])
                        again = await (await cli.post(endpoint, json=probe, headers=internal)).json()
                        self.assertTrue(again['cached'])
                        self.assertEqual(cfg_p.read_bytes(), previous)
                        self.assertFalse(any('qweather' in u for u, _ in sess_cfg.calls))
                        r1 = await cli.post('/api/home/config', json={'city': '杭州'}, headers=hdrs)
                        self.assertEqual(r1.status, 200, await r1.text())
                        j1 = await r1.json()
                        self.assertTrue(j1['ok'])
                        self.assertEqual(j1['city'], '杭州')
                        r2 = await cli.post('/api/home/config', json={'city': '多伦多'}, headers=hdrs)
                        self.assertEqual(r2.status, 200, await r2.text())
                        j2 = await r2.json()
                        self.assertTrue(j2['ok'])
                        self.assertEqual(j2['city'], '多伦多')
                        self.assertEqual((j2.get('city_ids') or {}).get('多伦多'), 'OM6167865')
                        # Unknown city still cleanly rejected with 400
                        r3 = await cli.post('/api/home/config', json={'city': '火星不存在城'}, headers=hdrs)
                        self.assertEqual(r3.status, 400)
                        # Admin changing just the tabs must not evict the current weather.
                        detail = '/api/home/weather/detail'
                        before = await (await cli.get(detail, headers=hdrs)).json()
                        self.assertTrue(before['ok'])
                        n_calls = len(sess_cfg.calls)
                        seq = test_weather.detail_seq
                        current_cfg = json.loads(cfg_p.read_text())
                        current_cfg['extra_cities'] = ['上海', '北京']
                        cfg_p.write_text(json.dumps(current_cfg))
                        changed = await cli.post('/api/home/weather/invalidate', json={},
                                                 headers={**hdrs, 'X-TS-Weather-Change': 'cities'})
                        self.assertEqual(changed.status, 200)
                        after = await (await cli.get(detail, headers=hdrs)).json()
                        self.assertEqual(after['cities'], ['多伦多', '上海', '北京'])
                        self.assertEqual(before['updated'], after['updated'])
                        self.assertEqual(len(sess_cfg.calls), n_calls)
                        self.assertEqual(test_weather.detail_seq, seq)
                        # Invalidate endpoint + weather_sig in /api/home/state
                        ri = await cli.post('/api/home/weather/invalidate', json={}, headers=hdrs)
                        self.assertEqual(ri.status, 200)
                        self.assertTrue((await ri.json())['ok'])
                        rs = await cli.get('/api/home/state', headers=hdrs)
                        self.assertEqual(rs.status, 200)
                        js = await rs.json()
                        self.assertIn('weather_sig', js)
                        self.assertTrue(js['weather_sig'].startswith('多伦多|'))

        asyncio.run(_run())


if __name__ == '__main__':
    unittest.main(verbosity=2)
