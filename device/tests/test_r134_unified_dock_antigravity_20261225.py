"""r134 (Antigravity, 2026-12-25): 统一底栏方案 & 默认「设置」始终位于最右边。

- 所有主题（经典桌面、画报、小伙伴、光谱、窗景）共用同一套底栏顺序（dock_order）与隐藏开关（dock_hidden）；
- 在任意主题里修改或恢复底栏，所有主题同步生效，切换主题不会打乱用户排好的底栏（画报背景 backdrop 仍独立保留）；
- 默认底栏中「设置」固定在最右边；旧配置（例如升级前缺少 market）如果原来「设置」就在最右边，补入新功能按钮时插在「设置」前面，
  保证「设置」始终留在最右边；用户主动把「设置」拖到别的位子时仍尊重用户排序；
- 从旧版按主题分存的配置升级时，自动继承当前正在使用主题的底栏排列与隐藏开关。
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import aiohttp  # type: ignore
except ImportError:
    aiohttp = None

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'system' / 'bin' / 'thinksmart_themes.py').is_file()
SYS_BIN = (DEV_DIR / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
ADMIN_PY = (DEV_DIR / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
ADMIN_HTML = (DEV_DIR / 'admin' / 'web' / 'index.html') if IS_REPO else Path('/usr/local/share/thinksmart-admin/index.html')
if str(SYS_BIN) not in sys.path:
    sys.path.insert(0, str(SYS_BIN))


def _load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class UnifiedDockOrderTests(unittest.TestCase):
    def setUp(self):
        self.t = _load('thinksmart_themes_r134', SYS_BIN / 'thinksmart_themes.py')

    def test_01_default_settings_always_rightmost_for_all_themes(self):
        t = self.t
        for tid in t.list_theme_ids():
            order = t.default_dock_order(tid)
            self.assertEqual(order[-1], 'settings', f'{tid} 默认底栏「设置」必须在最右边')
            self.assertEqual(order, t.default_dock_order('classic'))

    def test_02_missing_new_slots_inserted_before_settings(self):
        t = self.t
        # 旧版 10 键默认配置（没有 market），未手动拖动过 -> 自动回到新版默认顺序，设置仍在最右边
        legacy_10 = ['xiaozhi', 'muse', 'music', 'photos', 'focus', 'tools', 'messages', 'server', 'tutor', 'settings']
        norm = t.normalize_dock_order('classic', legacy_10)
        self.assertEqual(norm, t.default_dock_order('classic'))
        self.assertEqual(norm[-1], 'settings')

        # 用户自定义过顺序但缺少新按钮 market，且设置原本在最右边 -> 保留用户顺序并把 market 插在设置前面
        custom_legacy_10 = ['photos', 'xiaozhi', 'muse', 'music', 'focus', 'tools', 'messages', 'server', 'tutor', 'settings']
        norm_c = t.normalize_dock_order('classic', custom_legacy_10)
        self.assertEqual(norm_c[:2], ['photos', 'xiaozhi'])
        self.assertEqual(norm_c[-2:], ['market', 'settings'])

        # 部分列表且末尾为 settings -> 缺失按钮全部插在 settings 前面
        partial = ['photos', 'music', 'settings']
        norm2 = t.normalize_dock_order('gallery', partial)
        self.assertEqual(norm2[:2], ['photos', 'music'])
        self.assertEqual(norm2[-1], 'settings')

        # 用户主动把 settings 拖到第一位（完整列表）-> 尊重用户显式排序
        explicit = ['settings'] + [x for x in t.default_dock_order('classic') if x != 'settings']
        self.assertEqual(t.normalize_dock_order('classic', explicit), explicit)

    def test_03_single_dock_shared_across_all_themes_and_theme_switches(self):
        t = self.t
        custom_order = ['muse', 'xiaozhi', 'photos', 'music', 'focus', 'tools', 'messages', 'server', 'market', 'tutor', 'settings']
        cfg = {'city': '广州', 'active_theme': 'vista', 'themes': {'gallery': {'backdrop': 'weather'}}}

        # 在非当前主题（gallery）里改底栏顺序与隐藏开关 -> 所有 5 个主题立即同步生效
        up, err, msg = t.apply_theme_update(cfg, {
            'theme_id': 'gallery',
            'dock_order': custom_order,
            'dock_hidden': ['music', 'xiaozhi'],
        })
        self.assertIsNone(err)
        self.assertIn('所有主题共用', msg)
        self.assertIn('大屏即将自动刷新', msg)
        self.assertEqual(up['dock_order'], custom_order)
        self.assertEqual(up['dock_hidden'], ['xiaozhi', 'music'])
        self.assertEqual(up['themes']['gallery']['backdrop'], 'weather')
        for tid in t.list_theme_ids():
            self.assertEqual(up['themes'][tid]['dock_order'], custom_order, tid)
            self.assertEqual(up['themes'][tid]['dock_hidden'], ['xiaozhi', 'music'], tid)

        # 依次切换所有 5 个主题 -> 底栏顺序和隐藏开关完全不变，画报背景不丢
        cur = up
        for tid in t.list_theme_ids():
            cur, err_sw, _ = t.apply_theme_update(cur, {'active_theme': tid})
            self.assertIsNone(err_sw)
            payload = t.active_home_theme_payload(cur)
            self.assertEqual(payload['active'], tid)
            self.assertEqual(payload['dock_order'], custom_order)
            self.assertEqual(payload['dock_hidden'], ['xiaozhi', 'music'])
        self.assertEqual(cur['themes']['gallery']['backdrop'], 'weather')

        # 在任意主题点恢复默认 -> 所有主题全部恢复默认（设置最右）且清空隐藏开关
        reset_cfg, err_r, msg_r = t.apply_theme_update(cur, {'theme_id': 'spectrum', 'reset_dock_order': True})
        self.assertIsNone(err_r)
        self.assertIn('所有主题共用', msg_r)
        self.assertIn('隐藏的按钮也都放回来了', msg_r)
        self.assertEqual(reset_cfg['dock_order'][-1], 'settings')
        self.assertNotIn('dock_hidden', reset_cfg)
        for tid in t.list_theme_ids():
            self.assertEqual(reset_cfg['themes'][tid]['dock_order'], t.default_dock_order(tid))
            self.assertNotIn('dock_hidden', reset_cfg['themes'][tid])

    def test_04_legacy_per_theme_config_migrates_from_active_theme(self):
        t = self.t
        # 模拟 8 寸机升级前配置：当前在 vista（设置最右 + 隐藏 xiaozhi/music），旧 gallery 却把 market 挤到设置后面
        legacy_8 = {
            'city': '北京',
            'active_theme': 'vista',
            'themes': {
                'classic': {'dock_order': ['xiaozhi', 'muse', 'music', 'photos', 'focus', 'tools', 'messages', 'tutor', 'server', 'market', 'settings']},
                'gallery': {'dock_order': ['xiaozhi', 'muse', 'music', 'photos', 'focus', 'tools', 'messages', 'server', 'tutor', 'settings', 'market'], 'backdrop': 'weather'},
                'vista': {'dock_order': ['xiaozhi', 'muse', 'music', 'photos', 'focus', 'tools', 'messages', 'server', 'market', 'tutor', 'settings'], 'dock_hidden': ['xiaozhi', 'music']},
            },
        }
        st = t.extract_theme_store_state(legacy_8)
        self.assertEqual(st['dock_order'][-1], 'settings')
        self.assertEqual(st['dock_order'], legacy_8['themes']['vista']['dock_order'])
        self.assertEqual(st['dock_hidden'], ['xiaozhi', 'music'])
        for tid in t.list_theme_ids():
            self.assertEqual(st['themes'][tid]['dock_order'], legacy_8['themes']['vista']['dock_order'])
            self.assertEqual(st['themes'][tid]['dock_hidden'], ['xiaozhi', 'music'])
        self.assertEqual(st['themes']['gallery']['backdrop'], 'weather')

        # 模拟 10 寸机升级前配置：当前在 gallery（旧 10 键缺 market + 隐藏 music + backdrop=weather）
        legacy_10_cfg = {
            'city': '北京',
            'active_theme': 'gallery',
            'themes': {
                'gallery': {
                    'dock_order': ['xiaozhi', 'muse', 'music', 'photos', 'focus', 'tools', 'messages', 'server', 'tutor', 'settings'],
                    'backdrop': 'weather',
                    'dock_hidden': ['music'],
                },
            },
        }
        st10 = t.extract_theme_store_state(legacy_10_cfg)
        self.assertEqual(st10['dock_order'][-1], 'settings')
        self.assertIn('market', st10['dock_order'])
        self.assertEqual(st10['dock_hidden'], ['music'])
        for tid in t.list_theme_ids():
            self.assertEqual(st10['themes'][tid]['dock_order'][-1], 'settings')
            self.assertEqual(st10['themes'][tid]['dock_hidden'], ['music'])

    def test_05b_leftover_of_a_rollback_does_not_win(self):
        # 2026-12-26 Claude: 新版关掉「音乐」→ 退回旧版，在旧版里改成只关「工具」→ 再升级。
        # 旧版保存时会删掉顶层 dock_order，却不认识顶层 dock_hidden；升级后要用最后一次的选择，不能用残留的那份
        t = self.t
        new, err, _ = t.apply_theme_update({'active_theme': 'vista'}, {'theme_id': 'vista', 'dock_hidden': ['music']})
        self.assertIsNone(err)
        old = json.loads(json.dumps(new))
        old.pop('dock_order')
        old['themes']['vista']['dock_hidden'] = ['tools']
        self.assertEqual(old['dock_hidden'], ['music'])
        st = t.extract_theme_store_state(old)
        self.assertEqual(st['dock_hidden'], ['tools'])
        self.assertEqual(t.active_home_theme_payload(old)['dock_hidden'], ['tools'])
        # 旧版里把按钮全放回来：升级后也不能又藏起来
        old['themes']['vista'].pop('dock_hidden')
        self.assertNotIn('dock_hidden', t.active_home_theme_payload(old))

    def test_05_admin_html_mentions_shared_dock(self):
        html = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn('所有主题共用这一套底栏', html)


@unittest.skipIf(aiohttp is None, 'aiohttp not installed')
class UnifiedDockAdminApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_syncs_all_themes_end_to_end(self):
        from aiohttp.test_utils import TestClient, TestServer

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home_dir = root / 'home'
            home_dir.mkdir()
            cfg_p = home_dir / 'config.json'
            cfg_p.write_text(json.dumps({'city': '上海', 'active_theme': 'gallery'}, ensure_ascii=False), encoding='utf-8')
            env = {
                'ADMIN_STATE': str(root / 'admin'),
                'ADMIN_HOME_STATE': str(home_dir),
                'ADMIN_MIHOMO_CFG': str(root / 'missing.yaml'),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                adm = _load('thinksmart_admin_r134', ADMIN_PY)
                app = adm.make_app(adm.Admin())
                hdr = {'X-TS-Peer': '127.0.0.1', 'X-TS-Admin': '1'}
                async with TestClient(TestServer(app)) as cl:
                    custom = ['photos', 'music', 'xiaozhi', 'muse', 'focus', 'tools', 'messages', 'server', 'market', 'tutor', 'settings']
                    r = await cl.post('/admin/api/themes', json={
                        'theme_id': 'classic',
                        'dock_order': custom,
                        'dock_hidden': ['music'],
                    }, headers=hdr)
                    self.assertEqual(r.status, 200)
                    j = await r.json()
                    self.assertEqual(j['dock_order'], custom)
                    self.assertEqual(j['dock_hidden'], ['music'])
                    for item in j['themes']:
                        self.assertEqual(item['dock_order'], custom, item['id'])
                        self.assertEqual(item['dock_hidden'], ['music'], item['id'])
                    r2 = await cl.post('/admin/api/themes', json={'active_theme': 'vista'}, headers=hdr)
                    self.assertEqual(r2.status, 200)
                    j2 = await r2.json()
                    self.assertEqual(j2['active_theme'], 'vista')
                    for item in j2['themes']:
                        self.assertEqual(item['dock_order'], custom, item['id'])
                        self.assertEqual(item['dock_hidden'], ['music'], item['id'])


if __name__ == '__main__':
    unittest.main()
