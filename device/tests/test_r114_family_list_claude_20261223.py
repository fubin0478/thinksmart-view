#!/opt/thinksmart/client/current/.venv/bin/python
"""2026-12-23 Claude（r114）：家里人的名字只放在每台屏幕自己的设置里，代码里的默认名单用通用称呼。

- 默认名单是「爸爸、妈妈、姐姐、弟弟」，主页服务、小麦客户端、手机页三处写的一样；
- 名单换成自己孩子的名字、排法没变时，Muse 和小麦说的「大宝」「二宝」照样认得是谁；排法变了就不按位置猜；
- 吃药提醒里存的是「大宝」「二宝」，用名单上的名字来问、来打勾也对得上；
- 「伴学导师」陪的是名单上的孩子。没改过名单、读不到、大人也写了名字分不出来时，只说「孩子」；
- 倒数日的考试模板带上第一个孩子的名字，名单上只有称呼时叫「期末考试」。

全部用假数据和假名字，不连网、不碰在跑的服务。
"""
from __future__ import annotations

import ast
import importlib.util
import io
import json
from pathlib import Path
import re
import sys
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parent.parent
IN_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()
HOME_PY = DEV / 'home/thinksmart-home.py' if IN_REPO else Path('/usr/local/bin/thinksmart-home.py')
HOME_WEB = DEV / 'home/web/index.html' if IN_REPO else Path('/usr/local/share/thinksmart-home/index.html')
PHONE_PY = DEV / 'intercom/thinksmart-intercom.py' if IN_REPO else Path('/usr/local/bin/thinksmart-intercom.py')
CLIENT = DEV / 'xiaozhi-client' if IN_REPO else Path('/opt/thinksmart/client/current')
ROLE_PY = (DEV / 'xiaozhi-hub/main/xiaozhi-server' if IN_REPO else Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server')) \
    / 'plugins_func/functions/change_role.py'
for _p in (str(Path(__file__).resolve().parent), str(DEV / 'system/bin' if IN_REPO else '/usr/local/bin'), str(CLIENT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

DEFAULT = ('爸爸', '妈妈', '姐姐', '弟弟')
OWN = ['爸爸', '妈妈', '小一', '小二']      # 只把后两位换成自己孩子的名字
OTHER = ['外公', '外婆', '爸爸', '妈妈', '小满']


def constant(path, name):
    for node in ast.parse(path.read_text('utf-8')).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', '') == name:
            return ast.literal_eval(node.value)
    raise AssertionError(f'{path.name} 里没有 {name}')


class DefaultList(unittest.TestCase):
    def test_the_three_copies_are_the_same(self):
        self.assertEqual(constant(HOME_PY, 'FAMILY'), DEFAULT)
        self.assertEqual(constant(CLIENT / 'thinksmart_client/bridge.py', '_FAMILY'), DEFAULT)
        phone = PHONE_PY.read_text('utf-8')
        self.assertEqual(ast.literal_eval(re.search(r'phCdFam = (\[[^\]]*\])', phone).group(1)), list(DEFAULT))
        self.assertEqual(tuple(re.findall(r'''class="cd-qchip" onclick="cdPickWord\('([^']+)'\)"''', phone)), DEFAULT)


class WhoIsWho(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from thinksmart_client import bridge, muse_hook_handlers
        except (ImportError, OSError) as exc:
            raise unittest.SkipTest(f'thinksmart_client runtime unavailable: {exc}')
        cls.b, cls.mh = bridge, muse_hook_handlers

    def test_own_names_in_the_same_order(self):
        who = lambda raw, fam=OWN: self.mh._map_family_who(raw, fam, custom=True)
        self.assertEqual([who(x) for x in ('大宝', '老二', 'kid1', '老爸', 'Mom', '小二')], ['小一', '小二', '小一', '爸爸', '妈妈', '小二'])
        self.assertEqual(who('外婆'), '')
        self.assertEqual([who(x, DEFAULT) for x in ('大宝', '二宝')], ['姐姐', '弟弟'])

    def test_another_order_is_not_guessed(self):
        for fam in (OTHER, ['爸爸', '妈妈', '爷爷', '奶奶'], ['爸爸', '妈妈', '小一', '外婆'], ['爸爸', '妈妈', '妹妹', '哥哥'],
                    ['爸爸', '妈妈', '小二', '哥哥'], ['妈妈', '爸爸', '小一', '小二'], ['爸爸', '妈妈', '小一']):
            with self.subTest(fam=fam):
                self.assertEqual([self.mh._map_family_who(x, fam, custom=True) for x in ('大宝', '二宝', '老爸')], ['', '', '爸爸'])

    def test_medicine_is_found_by_either_name(self):
        item, is_for = {'who': '大宝'}, self.mh._is_for
        self.assertTrue(is_for(item, '小一', OWN) and is_for(item, '大宝', OWN) and is_for({'who': '小一'}, '大宝', OWN))
        self.assertFalse(is_for(item, '小二', OWN) or is_for(item, '外公', OTHER) or is_for(item, '小满', OTHER))
        self.assertEqual([self.mh._checkin_person(x, OWN) for x in ('小二', '老妈', '外婆')], ['二宝', '妈妈', '外婆'])
        self.assertEqual([self.mh._checkin_person(x) for x in ('姐姐', '弟弟')], ['大宝', '二宝'])   # 读不到名单：照默认的四个认

    def test_the_voice_tool_asks_this_screen_for_its_list(self):
        items = [{'id': 'a', 'title': '钙片', 'who': '大宝', 'times': ['08:00'], 'enabled': True, 'active_today': True},
                 {'id': 'b', 'title': '感冒药', 'who': '二宝', 'times': ['08:00'], 'enabled': True, 'active_today': True}]
        family, asked = {'family': OWN}, []

        def home(path, body=None):
            asked.append(path)
            if path.startswith('/api/home/messages'):
                if family is None:
                    raise RuntimeError('主页服务没有办成（502）')
                return family
            return {'items': items, 'today_log': {}, 'due_map': {'a|08:00': True, 'b|08:00': True}, 'total': 2, 'done': 0}

        with mock.patch.object(self.b, '_home_json', side_effect=home):
            say = self.b._call_home_checkin({'action': 'status', 'who': '小二'})
            self.assertTrue('感冒药' in say and '钙片' not in say, say)
            family = None                                   # 名单读不到：还能按默认的称呼问
            say = self.b._call_home_checkin({'action': 'status', 'who': '弟弟'})
            self.assertTrue('感冒药' in say and '钙片' not in say, say)
            asked.clear()
            self.b._call_home_checkin({'action': 'status'})
            self.assertEqual(asked, ['/api/home/checkins'])   # 没说是谁，就不用多问一次


class Tutor(unittest.TestCase):
    """服务端的「伴学导师」。单独加载这个文件，服务端别的模块用空壳代替，用完就撤。"""

    def setUp(self):
        def shell(name, **kw):
            mod = types.ModuleType(name)
            mod.__dict__.update(kw)
            return mod
        log = types.SimpleNamespace(bind=lambda **_k: types.SimpleNamespace(info=lambda *_a: None))
        mods = {
            'plugins_func': shell('plugins_func'), 'config': shell('config'),
            'plugins_func.register': shell(
                'plugins_func.register', register_function=lambda *_a, **_k: (lambda f: f), ToolType=mock.MagicMock(),
                Action=types.SimpleNamespace(RESPONSE='response', REQLLM='reqllm'), ActionResponse=lambda **kw: types.SimpleNamespace(**kw)),
            'config.logger': shell('config.logger', setup_logging=lambda: log),
        }
        with mock.patch.dict(sys.modules, mods):
            spec = importlib.util.spec_from_file_location('ts_change_role_r114', ROLE_PY)
            self.role = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.role)

    def prompt(self, answer):
        got = []
        conn = types.SimpleNamespace(change_system_prompt=got.append, config={}, device_id=None)
        reply = {'side_effect': answer} if isinstance(answer, Exception) else {'return_value': io.BytesIO(answer)}
        with mock.patch.object(self.role._NO_PROXY_OPENER, 'open', **reply) as opened:
            said = self.role.change_role(conn, '伴学模式', '小麦').response
        self.assertIn('伴学导师', said)
        self.assertNotIn('{{', got[0])
        return got[0].split('学习的启发式导师')[0], opened.call_count

    def test_children_of_this_home(self):
        ask = lambda fam, custom=True: self.prompt(json.dumps({'family': list(fam), 'custom_family': custom}).encode())[0]
        self.assertEqual(ask(OWN), '我是专门陪伴小一和小二')
        self.assertEqual(ask(['爸爸', '妈妈', '小一', '奶奶', '小二', '小三']), '我是专门陪伴小一、小二和小三')
        self.assertEqual(ask(['妈妈', '小一']), '我是专门陪伴小一')
        for fam, custom in ((DEFAULT, False), (['老张', '小李', '小一'], True), (['爸爸', '妈妈', '外婆'], True)):
            with self.subTest(fam=fam):
                self.assertEqual(ask(fam, custom), '我是专门陪伴孩子')

    def test_home_service_away(self):
        for answer in (OSError('refused'), b'not json', b'[]', b'{"custom_family": true}'):
            with self.subTest(answer=answer):
                self.assertEqual(self.prompt(answer)[0], '我是专门陪伴孩子')

    def test_other_roles_do_not_ask(self):
        with mock.patch.object(self.role._NO_PROXY_OPENER, 'open') as opened:
            for name in ('家庭管家', '英语老师', '故事姐姐'):
                self.role.change_role(types.SimpleNamespace(change_system_prompt=lambda _p: None, config={}, device_id=None), name, '小麦')
        self.assertEqual(opened.call_count, 0)


class ExamPreset(unittest.TestCase):
    def test_title(self):
        from test_sched_checkin_claude_20261204 import between, run_js
        page = HOME_WEB.read_text('utf-8')
        self.assertIn("title: cdExamTitle(), kind: 'once', category: 'exam'", page)
        out = run_js('var msgFamilyList = [];\n' + between(page, 'const CD_KIN = ', 'function nextSmartMonthDay(') + '''
            var __out = JSON.stringify(%s.map(function (f) { msgFamilyList = f; return cdExamTitle(); }));''' % json.dumps(
                [[], list(DEFAULT), OWN, ['妈妈', '小一', '爷爷'], ['爸爸', '妈妈', '爷爷', '奶奶']]))
        if out is None:
            self.skipTest('没有 JS 引擎')
        self.assertEqual(out, ['期末考试', '期末考试', '小一期末考', '小一期末考', '期末考试'])


if __name__ == '__main__':
    unittest.main()
