#!/opt/thinksmart-addons/venv/bin/python
"""Claude 2026-12-03：主页天气详情的「24 小时逐时预报」。
12-03 14:00 和风的 forecast:hourly 有一次没取到，原来代码把空列表当成功缓存 15 分钟，天气页一直写「正在加载」。
现在：① 当场再取一次；② 还是没有就沿用同一城市上次的那份（最初取到不超过 3 小时，去掉已过去的整点）；
③ 这种缺了逐小时的详情只缓存 5 分钟；④ 天气页不再一直写「正在加载」。
不连外网、不碰在跑的服务：和风接口换成假函数，配置都是假的。HOME_PY / HOME_HTML 可以指向待装的副本。"""
import asyncio
import importlib.util
import os
import pathlib
import sys
import time
import unittest

sys.dont_write_bytecode = True   # 导入 /usr/local/bin 下的源文件时不留 __pycache__（test_r8 要求那里没有）

HOME_PY = pathlib.Path(os.environ.get('HOME_PY', '/usr/local/bin/thinksmart-home.py'))
HOME_HTML = pathlib.Path(os.environ.get('HOME_HTML', '/usr/local/share/thinksmart-home/index.html'))


def load_home():
    spec = importlib.util.spec_from_file_location('ts_home_h24_test', str(HOME_PY))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def hourly(n=24, start=15):
    return [{'time': f'{(start + i) % 24:02d}:00', 'temp': str(i), 'icon': '100', 'text': '晴', 'pop': '0',
             'wind_dir': '北风', 'wind_scale': '1-3'} for i in range(n)]


class FakeQWeather:
    """和风接口的替身：24h 是否失败由 fail_24h 控制，记录每次请求的路径。"""

    def __init__(self):
        self.calls = []
        self.fail_24h = 0

    async def __call__(self, session, host, key, path, params=None):
        self.calls.append(path)
        if path == '/geo/v2/city/lookup':
            return {'code': '200', 'location': [{'id': '101080101', 'name': '测试城', 'adm1': '测试省', 'adm2': '测试城',
                                                 'lat': '40.84', 'lon': '111.75'}]}
        if path == 'forecast:current':
            return {'code': '200', 'now': {'temp': '3', 'feelsLike': '0', 'text': '晴', 'icon': '100', 'humidity': '30',
                                           'windDir': '北风', 'windScale': '3', 'obsTime': '2026-12-03T16:00+08:00'}}
        if path in ('forecast:daily7', 'forecast:daily3'):
            return {'code': '200', 'daily': [{'fxDate': f'2026-12-{3 + i:02d}', 'tempMax': '5', 'tempMin': '-8', 'textDay': '晴',
                                              'iconDay': '100', 'textNight': '晴', 'iconNight': '150', 'sunrise': '07:40',
                                              'sunset': '16:55'} for i in range(7)]}
        if path == 'forecast:hourly':
            if self.fail_24h > 0:
                self.fail_24h -= 1
                raise ConnectionError('weather HTTP 502')
            anchor = int(time.time()) // 3600 * 3600
            return {'code': '200', 'hourly': [{'fxTime': time.strftime('%Y-%m-%dT%H:00Z', time.gmtime(anchor + i * 3600)),
                                               'temp': str(i), 'icon': '100',
                                               'text': '晴', 'pop': '0', 'windDir': '北风', 'windScale': '1-3'} for i in range(24)]}
        if path == '/v7/indices/1d':
            return {'code': '200', 'daily': []}
        if path.startswith('/weatheralert/'):
            return {'alerts': []}
        return {}


class WeatherH24Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_home()
        m = cls.m
        m.weather_credentials = lambda path=None: ('api.invalid', 'test-key')
        m.qweather_jwt = lambda: False
        m._qw_jwt_cfg = lambda: None
        m.weather_cities = lambda: ['测试城']
        m.load_config = lambda: {'city': '主页城', 'extra_cities': ['测试城']}

    def test_01_source(self):
        s = HOME_PY.read_text('utf-8')
        self.assertIn('WEATHER_H24_RETRY = 300', s)
        self.assertIn('def _carry_hourly(old, now_ts):', s)
        self.assertEqual(s.count("now - slot['fetched'] < slot.get('ttl', WEATHER_TTL)"), 2)
        self.assertIn("LOG.warning('weather 24h missing (%s): %s, retrying once', city, type(res[2]).__name__)", s)
        self.assertIn("'hourly_at': ts if hourly else 0,", s)
        self.assertNotIn("isinstance(res[2], dict) else {}\n", s, '24h 失败不能再悄悄当成空列表')
        h = HOME_HTML.read_text('utf-8')
        self.assertIn('function renderWpHourly(hourly, loaded)', h)
        self.assertIn('renderWpHourly(Array.isArray(d.hourly) ? d.hourly : [], Array.isArray(d.hourly));', h)
        self.assertIn("loaded ? '逐小时预报这次没取到' : '正在加载 24 小时逐时预报…'", h)

    def test_02_carry_hourly(self):
        carry = self.m._carry_hourly
        t0 = 490208 * 3600 + 7 * 3600 + 5 * 60        # 某个整点过 5 分钟（北京时间的整点和 UTC 整点对齐）
        old = {'ok': True, 'updated': t0, 'hourly': hourly(), 'hourly_at': t0}
        self.assertEqual(carry(old, t0 + 600), (hourly(), t0), '同一小时内原样沿用')
        lst, src = carry(old, t0 + 3600)
        self.assertEqual((lst[0]['time'], len(lst), src), ('16:00', 23, t0), '过了一个整点就去掉第一格')
        lst, src = carry(old, t0 + 3 * 3600 - 60)
        self.assertEqual((len(lst), src), (21, t0))
        self.assertEqual(carry(old, t0 + 3 * 3600 + 60), ([], 0), '最初取到超过 3 小时就不再沿用')
        self.assertEqual(carry({**old, 'ok': False}, t0), ([], 0))
        self.assertEqual(carry({**old, 'hourly': hourly(13)}, t0 + 3600 * 2), ([], 0), '剩不到 12 格就不用了')
        expired = [dict(h, ts=t0 - (25 - i) * 3600) for i, h in enumerate(hourly())]
        self.assertEqual(carry({**old, 'hourly': expired}, t0), ([], 0))
        expired[3].pop('ts')
        self.assertEqual(carry({**old, 'hourly': expired}, t0), ([], 0))
        self.assertEqual(carry(None, t0), ([], 0))
        self.assertEqual(carry({'ok': True, 'updated': 'x', 'hourly': hourly()}, t0), ([], 0))
        # 连续沿用：第二次以上一份的 updated 为准往后挪，但 3 小时上限仍按最初那次算
        chained = {'ok': True, 'updated': t0 + 3600, 'hourly': hourly(23, 16), 'hourly_at': t0}
        lst, src = carry(chained, t0 + 2 * 3600)
        self.assertEqual((lst[0]['time'], src), ('17:00', t0))
        self.assertEqual(carry(chained, t0 + 3 * 3600 + 120), ([], 0))

    def test_03_retry_then_carry_then_short_cache(self):
        m = self.m
        w = m.Weather()
        fake = FakeQWeather()
        w._get = fake

        async def run():
            d1, s1 = await w.get_detail_with_seq(None, city='测试城')
            self.assertTrue(d1['ok'])
            self.assertEqual(len(d1['hourly']), 24)
            self.assertEqual(d1['hourly_at'], d1['updated'])
            slot = w.detail_map['测试城']
            self.assertEqual(slot['ttl'], m.WEATHER_TTL)

            # 只失败一次：当场补取成功，照常缓存 15 分钟
            fake.calls.clear(); fake.fail_24h = 1
            d2, _ = await w.get_detail_with_seq(None, force=True, city='测试城')
            self.assertEqual(fake.calls.count('forecast:hourly'), 2, '24h 失败要马上再取一次')
            self.assertEqual(len(d2['hourly']), 24)
            self.assertEqual(slot['ttl'], m.WEATHER_TTL)

            # 连续两次失败：沿用上一份，5 分钟后重取
            slot['last_force'] = 0.0
            fake.calls.clear(); fake.fail_24h = 2
            d3, s3 = await w.get_detail_with_seq(None, force=True, city='测试城')
            self.assertEqual(fake.calls.count('forecast:hourly'), 2)
            drop = d3['updated'] // 3600 - d2['updated'] // 3600   # 一般是 0；正好跨整点时是 1
            self.assertEqual([h['time'] for h in d3['hourly']], [h['time'] for h in d2['hourly']][drop:], '沿用上一份逐小时预报')
            self.assertEqual(d3['hourly_at'], d2['hourly_at'])
            self.assertEqual(slot['ttl'], m.WEATHER_H24_RETRY)

            # 5 分钟内照用缓存，不再请求
            fake.calls.clear()
            d4, s4 = await w.get_detail_with_seq(None, city='测试城')
            self.assertEqual((fake.calls, s4), ([], s3))
            # 过了 5 分钟（缓存时间往前拨），再请求就重新取，这次取到了
            slot['fetched'] -= m.WEATHER_H24_RETRY + 1
            d5, s5 = await w.get_detail_with_seq(None, city='测试城')
            self.assertIn('forecast:hourly', fake.calls)
            self.assertGreater(s5, s4)
            self.assertEqual(len(d5['hourly']), 24)
            self.assertEqual(d5['hourly_at'], d5['updated'])
            self.assertEqual(slot['ttl'], m.WEATHER_TTL)

            # 第一次就没取到、也没有旧的：空列表，只缓存 5 分钟
            w2 = m.Weather()
            f2 = FakeQWeather(); f2.fail_24h = 2
            w2._get = f2
            d6, _ = await w2.get_detail_with_seq(None, city='测试城')
            self.assertEqual((d6['hourly'], d6['hourly_at']), ([], 0))
            self.assertEqual(w2.detail_map['测试城']['ttl'], m.WEATHER_H24_RETRY)

        t = time.monotonic()
        asyncio.run(run())
        self.assertLess(time.monotonic() - t, 10)


if __name__ == '__main__':
    unittest.main(verbosity=2)
