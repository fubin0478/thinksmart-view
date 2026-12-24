#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-22 Claude（r103）：网页后台「本地歌曲」里的「NAS、飞牛」。

以前这三种曲库的设置折在「设置 → 音乐」最下面，用户找不到，只好到大屏上一个字一个字地填。
现在和本机、U 盘放在一起。这里直接跑页面里的那几个函数，再用假的音乐服务看后台怎么转。

全部用假数据。路径可用 ADMIN_PY / ADMIN_HTML 换成暂存副本。
"""
import json
import os
import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEV = HERE.parent
if (DEV / 'admin' / 'thinksmart-admin.py').is_file():      # 在仓库里跑：默认测仓库里的文件
    os.environ.setdefault('ADMIN_PY', str(DEV / 'admin' / 'thinksmart-admin.py'))
    os.environ.setdefault('ADMIN_HTML', str(DEV / 'admin' / 'web' / 'index.html'))
    sys.path.insert(0, str(DEV / 'system' / 'bin'))
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

import test_admin_20261120 as base  # noqa: E402
from aiohttp import web  # noqa: E402
from test_r101_photo_frame_claude_20261222 import run_js  # noqa: E402

A = base.A
HTML = Path(base.ADMIN_HTML).read_text(encoding='utf-8')

# 只够这几个函数用的页面：每个输入框就是一个小对象
STUB = r'''
const els = {}, sent = [], toasts = [], document = { hidden: false }, lib = { tab: 'nas' };
let focused = '', _authGen = 0, cur = 'songs', reply = () => ({ ok: true });
const mk = id => ({ id, value: '', checked: false, hidden: false, type: '', textContent: '', className: '', classList: { toggle() {} }, setAttribute() {}, focus() { focused = id; }, querySelector: sel => $(id + ' ' + sel) });
const $ = id => /^nasRaw-(?!subsonic)/.test(id) ? null : (els[id] = els[id] || mk(id));
const ico = () => '', toast = t => toasts.push(t), invalidateFindCache = () => {};
const api = async (path, opts) => { if (opts) sent.push(opts.json); const r = reply(opts && opts.json); if (r && r.boom) throw Object.assign(new Error(r.boom), { status: r.status }); return r; };
const at = (k, sel) => $(`nasList [data-src="${k}"] ${sel}`);
'''
SAVED = {
    'subsonic': {'enabled': True, 'configured': True, 'active': True, 'name': '客厅NAS', 'url': 'http://192.168.1.10:4533', 'username': 'demo', 'has_password': True, 'raw_stream': False},
    'fnmusic': {'enabled': False, 'configured': False, 'active': False, 'name': '飞牛音乐', 'url': '', 'username': '', 'has_password': False, 'raw_stream': True},
    'smb': {'enabled': False, 'configured': True, 'active': False, 'name': 'SMB共享', 'url': 'smb://192.168.1.10/music', 'username': '', 'has_password': False, 'raw_stream': True},
}


class FormTests(unittest.TestCase):
    def js(self, body):
        code = re.search(r'^const NAS_SRC = \{.*?(?=^buildNas\(\);)', HTML, re.S | re.M)
        self.assertTrue(code, '「本地歌曲」里没有 NAS 设置')
        return run_js(self, f'{STUB}\n{code.group(0)}\nconst SAVED = {json.dumps(SAVED, ensure_ascii=False)};\nnasUi.map = JSON.parse(JSON.stringify(SAVED));\n'
                            'for (const k in NAS_SRC) fillNas(k);\n'
                            'const put = (k, set) => { for (const w in set) { const el = nasIn(w, k); if (typeof set[w] === "boolean") el.checked = set[w]; else el.value = set[w]; } };\n'
                            f'(async () => {{ {body} }})();')

    def test_only_what_was_changed(self):
        r = self.js('''globalThis.out = [["subsonic", {}], ["subsonic", { Name: "书房" }], ["subsonic", { Raw: true }], ["subsonic", { Pass: "new" }], ["subsonic", { User: " demo " }],
            ["smb", { Url: "192.168.1.10/music" }], ["smb", { Name: "" }]].map(([k, set]) => { fillNas(k); put(k, set); const f = nasForm(k); return [f.change, f.miss, f.dirty]; });''')
        self.assertEqual(r[0], [{}, '', False], '打开看一眼不算改过')
        self.assertEqual(r[1], [{'name': '书房'}, '', True])
        self.assertEqual(r[2], [{'raw_stream': True}, '', True])
        self.assertEqual(r[3], [{'password': 'new'}, '', True])
        self.assertEqual(r[4], [{}, '', False], '前后多打的空格不算')
        self.assertEqual(r[5], [{}, '', False], '没写 smb:// 也是同一个地址')
        self.assertEqual(r[6], [{}, '', False], '名字留空就是原来的默认名')

    def test_what_is_still_missing(self):
        r = self.js('''globalThis.out = [["fnmusic", {}], ["fnmusic", { Url: "192.168.1.10:5666" }], ["fnmusic", { Url: "192.168.1.10:5666", User: "demo" }], ["fnmusic", { Url: "192.168.1.10:5666", User: "demo", Pass: "x" }],
            ["subsonic", { Url: "http://192.168.1.11:4533" }], ["subsonic", { User: "other" }], ["subsonic", { Url: "http://" }], ["smb", { Url: "smb://192.168.1.10/other" }], ["smb", { Url: "smb://" }]]
            .map(([k, set]) => { fillNas(k); put(k, set); return nasForm(k).miss; });''')
        self.assertEqual(r, ['Url', 'User', 'Pass', '', 'Pass', 'Pass', 'Url', '', 'Url'], '换了地址或用户名，存着的密码就不能接着用；共享文件夹可以没有账号')

    def test_address_starts(self):
        r = self.js('''globalThis.out = [["fnmusic", ""], ["fnmusic", "http://"], ["fnmusic", "http://http://192.168.1.10:5666"], ["fnmusic", "http://https://nas.example.com"], ["fnmusic", "//192.168.1.10"], ["smb", "nas/music"], ["smb", "smb://smb://nas/music"]].map(a => nasUrlShown(...a));''')
        self.assertEqual(r, ['http://', 'http://', 'http://192.168.1.10:5666', 'https://nas.example.com', 'http://192.168.1.10', 'smb://nas/music', 'smb://nas/music'])

    def test_opening_an_empty_one_asks_instead_of_sending(self):
        r = self.js('''await nasSave("fnmusic"); globalThis.out = [sent, focused, nasUi.open.has("fnmusic"), at("fnmusic", ".test-msg").textContent, nasIn("Sw", "fnmusic").checked];''')
        self.assertEqual(r, [[], 'nasUrl-fnmusic', True, '还没填服务器地址', False])

    def test_switches_touch_nothing_else(self):
        r = self.js('''reply = b => ({ ok: true, nas_sources: { ...SAVED, [b.source]: { ...SAVED[b.source], enabled: b.enabled, active: b.enabled } }, test: b.test ? { ok: true, detail: "看到 12 个文件夹" } : null });
            await nasOff("subsonic"); await nasSave("smb"); globalThis.out = [sent, toasts, at("smb", ".nas-st").textContent, at("smb", ".test-msg").textContent];''')
        self.assertEqual(r[0], [{'action': 'save', 'source': 'subsonic', 'enabled': False}, {'action': 'save', 'source': 'smb', 'enabled': True, 'test': True}])
        self.assertIn('填的内容还留着', r[1][0])
        self.assertEqual(r[2:], ['连接正常', '连接正常 · 看到 12 个文件夹'])

    def test_saved_but_not_reachable(self):
        r = self.js('''put("subsonic", { Url: "http://192.168.1.11:4533", Pass: "demo-pass" });
            reply = b => ({ ok: true, nas_sources: { ...SAVED, subsonic: { ...SAVED.subsonic, url: b.url } }, test: { ok: false, error: "无法连接服务器：服务器没有回应" } });
            await nasSave("subsonic"); globalThis.out = [sent[0], at("subsonic", ".nas-st").textContent, at("subsonic", ".test-msg").textContent, at("subsonic", '[data-nas="save"]').textContent, $("cntNas").textContent, nasIn("Pass", "subsonic").value];''')
        self.assertEqual(r[0], {'action': 'save', 'source': 'subsonic', 'url': 'http://192.168.1.11:4533', 'password': 'demo-pass', 'enabled': True, 'test': True})
        self.assertEqual(r[1:], ['已打开，现在连不上', '保存了，但连不上：服务器没有回应', '重新连接', '连不上', ''])

    def test_refused_save_keeps_what_was_typed(self):
        r = self.js('''put("subsonic", { Name: "书房" }); const got = [];
            for (const bad of [{ boom: "NAS 配置写入失败，已保留原设置", status: 400 }, { boom: "连不上大屏音乐服务，看看地址对不对、那边开着没有", status: 502 }]) { reply = () => bad; await nasSave("subsonic"); got.push([at("subsonic", ".test-msg").textContent, nasIn("Name", "subsonic").value, [...nasUi.dirty]]); }
            globalThis.out = got;''')
        self.assertEqual(r[0], ['NAS 配置写入失败，已保留原设置', '书房', ['subsonic']])
        self.assertEqual(r[1], ['大屏的音乐服务没有回应，过一会儿再试', '书房', ['subsonic']], '是大屏自己的服务没开，不能说成 NAS 地址不对')

    def test_testing_does_not_save(self):
        r = self.js('''put("subsonic", { Pass: "other" }); reply = () => ({ ok: true, detail: "navidrome 0.58.0" }); await nasTest("subsonic");
            globalThis.out = [sent, at("subsonic", ".test-msg").textContent, nasIn("Pass", "subsonic").value, [...nasUi.dirty]];''')
        self.assertEqual(r[0], [{'action': 'test', 'source': 'subsonic', 'url': 'http://192.168.1.10:4533', 'username': 'demo', 'password': 'other'}])
        self.assertEqual(r[1:], ['能连上 · navidrome 0.58.0，记得保存', 'other', ['subsonic']])

    def test_refresh_does_not_wipe_an_edit(self):
        r = self.js('''put("fnmusic", { Url: "http://192.168.1.10:5666" }); renderNas(); reply = b => b ? { ok: true } : { ok: true, nas_sources: { ...SAVED, smb: { ...SAVED.smb, url: "smb://192.168.1.12/music" } } };
            await loadNas(); globalThis.out = [nasIn("Url", "fnmusic").value, nasIn("Url", "smb").value, $("cntNas").textContent];''')
        self.assertEqual(r, ['http://192.168.1.10:5666', 'smb://192.168.1.12/music', '没保存'])

    def test_clear_and_log_out_leave_nothing(self):
        r = self.js('''reply = () => ({ ok: true, nas_sources: { ...SAVED, subsonic: { ...SAVED.fnmusic, name: "NAS音乐" } } }); await nasClear("subsonic"); const a = [sent[0], nasIn("Url", "subsonic").value, nasIn("User", "subsonic").value];
            put("fnmusic", { Pass: "typed" }); nasIn("Pass", "fnmusic").type = "text"; renderNas(); resetNas(); globalThis.out = [...a, nasIn("Pass", "fnmusic").value, nasIn("Pass", "fnmusic").type, nasIn("Url", "smb").value, nasUi.map, nasUi.dirty.size];''')
        self.assertEqual(r[0], {'action': 'save', 'source': 'subsonic', 'enabled': False, 'url': '', 'username': '', 'clear_password': True, 'name': 'NAS音乐', 'raw_stream': True})
        self.assertEqual(r[1:], ['http://', '', '', 'password', 'smb://', None, 0])


class PageTests(unittest.TestCase):
    def test_one_place_with_a_way_there(self):
        songs = re.search(r'<section class="view" data-view="songs".*?</section>', HTML, re.S).group(0)
        music = re.search(r'<div class="cfg-page" id="cfgPage-music".*?(?=<div class="cfg-page")', HTML, re.S).group(0)
        for x in ('data-tab="nas"', 'id="nasPane"', 'id="nasList"'):
            self.assertIn(x, songs)
        self.assertIn('id="btnGoNas"', music)
        self.assertNotIn('服务器地址', music, '同一项设置只放一个地方')
        self.assertNotIn('nas_subsonic', HTML)

    def test_every_source_the_service_knows_has_a_row(self):
        import thinksmart_subsonic as ss
        rows = re.search(r'^const NAS_SRC = \{(.*?)^\};', HTML, re.S | re.M)
        self.assertTrue(rows, '「本地歌曲」里没有 NAS 设置')
        self.assertEqual(sorted(re.findall(r"^  (\w+): \{ name: '([^']+)'", rows.group(1), re.M)), sorted(ss.DEFAULT_SOURCE_NAMES.items()))

    def test_unsaved_edits_are_not_lost_silently(self):
        guard = next(ln for ln in HTML.splitlines() if "addEventListener('beforeunload'" in ln and 'cfgDirty.size' in ln)
        self.assertIn('nasUi.dirty.size', guard)
        self.assertRegex(HTML, r"prev === 'songs' && nasUi\.dirty\.size\) toast\(")

    def test_nobody_is_sent_to_the_screen_to_scan(self):
        self.assertNotIn('到大屏的音乐页扫码', HTML)
        self.assertRegex(HTML, r"\$\('qqAuthGo'\)\.addEventListener\('click', \(\) => go\('cfg-music'\)\)")

    def test_the_eye_stays_put_while_pressed(self):
        # 按下时丢了 translateY，按钮会往下跳半格，点上半边就没反应
        rules = [ln for ln in HTML.splitlines() if '.sec-eye:active' in ln]
        self.assertEqual(len(rules), 1)
        self.assertIn('transform: translateY(-50%)', rules[0])


class ServiceTests(base.Base):
    async def music(self, status=200, body=None):
        got = []

        async def post(req):
            got.append([req.path, await req.json()])
            return web.json_response(body or {'ok': True, 'source': 'smb', 'config': SAVED['smb'], 'subsonic': SAVED['subsonic'], 'nas_sources': SAVED, 'test': {'ok': True, 'detail': '看到 12 个文件夹'}}, status=status)
        app = web.Application()
        app.router.add_get('/api/music/subsonic/config', lambda _r: web.json_response({'ok': True, 'subsonic': SAVED['subsonic'], 'nas_sources': SAVED}))
        app.router.add_post('/api/music/subsonic/{what}', post)
        A.QQ_API = await self.fake(app)
        return got

    async def ask(self, **body):
        r = await self.client.post('/admin/api/qqmusic/subsonic', headers=self.hdr(), json=body)
        return r.status, await r.json()

    async def test_saving_does_not_depend_on_the_other_settings(self):
        got = await self.music()

        async def broken():
            raise RuntimeError('别的设置读坏了')
        self.admin._full_settings = broken
        st, j = await self.ask(action='save', source='smb', enabled=True, test=True)
        self.assertEqual((st, j['ok'], j['nas_sources'], j['test']['detail']), (200, True, SAVED, '看到 12 个文件夹'))
        self.assertEqual(got, [['/api/music/subsonic/config', {'source': 'smb', 'enabled': True, 'test': True}]])

    async def test_reasons_reach_the_page(self):
        await self.music(400, {'ok': False, 'error': '用户名或密码不对，请重新填写'})
        self.assertEqual(await self.ask(action='test', source='smb'), (400, {'ok': False, 'error': '用户名或密码不对，请重新填写'}))
        A.QQ_API = 'http://127.0.0.1:9'
        st, j = await self.ask(action='save', source='smb', enabled=False)
        self.assertEqual(st, 502)
        self.assertIn('大屏音乐服务', j['error'], '页面靠这几个字分清是大屏的服务没开还是 NAS 连不上')


if __name__ == '__main__':
    unittest.main()
