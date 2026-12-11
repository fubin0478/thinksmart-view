#!/opt/thinksmart-addons/venv/bin/python
"""学习工具箱（科学计算 · 英语词典与48国际音标 · 双孩大字课程表 · 全球实时汇率换算）及吃药提醒静态与数据结构校验。
只读页面与数据文件，不碰任何在跑的服务。
1. 样式（study_tools.css）：字号不小于 15px、仅整数 px、字重仅 400/700、不用 font: 简写；古诗文与数理化速查、装包模块已彻底移除。
2. 脚本（study_tools.js）：保留滚动位置重画、点词连查与返回栈、例句整句朗读、48国际音标真人点读与听音辨音、双孩大字课程表、31币种汇率换算。
3. 数据（study_data.json v5 & ipa/）：包含 48 个国际音标元数据与 48 个本地真人录音 MP3；古诗文与数理化数据已彻底清理。
4. 主页（index.html & apps.json）：保留 calc/dict/sched/fx 四标签，闹钟留言集成吃药提醒（mpTabCheckin）并在主页留言板展示提示条（sMedBar）。"""
import json
import os
import pathlib
import re
import unittest

E = os.environ.get
HOME_HTML = pathlib.Path(E('HOME_HTML', '/usr/local/share/thinksmart-home/index.html'))
SHARE = pathlib.Path(E('HOME_SHARE', str(HOME_HTML.parent)))
HOME_PY = pathlib.Path(E('HOME_PY', '/usr/local/bin/thinksmart-home.py'))


class ToolboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = HOME_HTML.read_text('utf-8')
        cls.css = (SHARE / 'study_tools.css').read_text('utf-8')
        cls.js = (SHARE / 'study_tools.js').read_text('utf-8')
        cls.data = json.loads((SHARE / 'study_data.json').read_text('utf-8'))
        cls.apps = json.loads((SHARE / 'apps.json').read_text('utf-8'))

    def test_01_css_rules(self):
        css = self.css
        sizes = [int(x) for x in re.findall(r'font-size:\s*(\d+)px', css)]
        self.assertGreater(len(sizes), 35)
        self.assertGreaterEqual(min(sizes), 15, '工具箱里有小于 15px 的字')
        self.assertEqual(re.findall(r'font-size:(?!\s*\d+px)[^;}]*', css), [], '字号只用整数 px')
        self.assertEqual(re.findall(r'\d+\.\d+px', css), [], '不用小数像素')
        self.assertLessEqual(set(re.findall(r'font-weight:\s*(\d+)', css)), {'400', '700'})
        self.assertNotIn('font:', css)
        for gone in ('poem', 'tlStemPane', 'data-tl="stem"', '.pt-grid', '.sol-tbl', '.fm-card', '#stSubBar', '.sc-bag', '.sc-split', '.sc-both'):
            self.assertNotIn(gone, css)
        for s in ('.tl-hrow { display: flex; align-items: center; flex-wrap: wrap;',
                  '.tl-tag {\n  position: relative; height: 40px;',
                  ".tl-tag::before, .dc-clr-x::before, .dc-bank-tab::before",
                  ".dc-more::before, .dc-wf::before, .dc-chip::before, .iv-mask::before, .vc-blank::before, .vc-btn::before,\n.ipa-wbtn::before, .sc-brush::before, .sc-step-b::before { content: ''; position: absolute; inset: -4px; }",
                  '.uc-k svg { width: 32px; height: 32px;',
                  '.tl-pane sub, .tl-pane sup { font-size: 15px; line-height: 0; }',
                  '.iv-row.hd { position: sticky; top: 0;',
                  '#dock.dock-row.dock-8 .app[data-app="music"] { display: none; }'):
            self.assertIn(s, css)

    def test_02_js_pins(self):
        js = self.js
        for s in ('function paint(pane, html, opt)', '`${x.v}|${f}`',
                  "const HIST_KEY = 'ts.dictHist.v1';",
                  'function bindPressFx()', 'id="tlRetry"', '本地词库里没有这个词', "toast('先输入要查的单词')",
                  'function sentWordsHtml(', 'function speakVerbThree(', 'function fuzzyLocalMatches(',
                  'function fxNumToInput(', 'function fxFmtRatio(', 'window.stopStudyAudio = ', 'window.resumeStudyTools = ',
                  'À-ÿ', "if (btn && btn.classList.contains('on'))", "split(/([A-Za-zÀ-ÿ]", "'__vocab__'", 'id="vcShuffle"',
                  'window.lookupStudyWord = ', 'window.stopStudyTools = ', 'async function playTtsUrl(', 'const FX_LIST = [', 'id="dcBackBtn"', "'RAND10'", 'mask_en',
                  'function speakIpaSingle(', 'function speakIpaCombo(', 'function renderSchedPane(', 'function computeSchedDays(', "'__ipa__'", "'__kid1__'", "'足球'", "'网球'"):
            self.assertIn(s, js)
        for gone in ('tlPoemPane', 'tlStemPane', 'renderStemPane', 'function elPos(', 'function ucUpdate(', 'scBagWrap', 'buildBagItems', '晚间装包', 'scBothGrid', '双孩明日同屏', '__kid_both__'):
            self.assertNotIn(gone, js)
        self.assertNotIn('AudioContext', js, 'WebKitGTK 下 WebAudio 44.1kHz 流会和 PipeWire 48kHz 冲突导致卡顿')
        self.assertEqual(js.count('window.renderStudyTools = '), 1)

    def test_03_dict_data_ipa_and_stem_removed(self):
        d = self.data
        self.assertEqual(d['version'], 5)
        for gone in ('poems', 'classical_words', 'elements', 'chem_rhymes', 'solubility', 'unit_cats', 'formulas'):
            self.assertNotIn(gone, d)
        self.assertEqual(len(d['ipa_phonemes']), 48)
        self.assertEqual(sorted(x['id'] for x in d['ipa_phonemes']), list(range(1, 49)))
        for idx in range(1, 49):
            mp3 = SHARE / 'ipa' / f'ipa_{idx:02d}.mp3'
            self.assertTrue(mp3.is_file() and mp3.stat().st_size > 2000, f'missing ipa_{idx:02d}.mp3')
        self.assertGreaterEqual(len(d['irregular_verbs']), 130)
        for v in d['irregular_verbs']:
            self.assertTrue(v['v'] and v['pt'] and v['pp'], v)
        lvls = {w.get('lvl') for w in d['core_words']}
        self.assertEqual(lvls, {'中考', '高考', '写作替换'})

    def test_04_home_page_and_dock(self):
        h = self.html
        self.assertIn('function lastToolTab()', h)
        for gone in ('tlPoemPane', 'data-tl="poem"', 'tlStemPane', 'data-tl="stem"', '数理化速查', '防漏打卡', '吃药打卡', '每次用量'):
            self.assertNotIn(gone, h)
        self.assertIn('id="tlSchedPane"', h)
        self.assertIn('data-tl="sched"', h)
        self.assertIn('id="tlFxPane"', h)
        self.assertIn('data-tl="fx"', h)
        self.assertIn('id="tlWcPane"', h)
        self.assertIn('data-tl="worldclock"', h)
        self.assertIn('id="tlTidePane"', h)
        self.assertIn('data-tl="tide"', h)
        self.assertIn('id="mpTabCheckin"', h)
        self.assertIn('id="mpCheckinPane"', h)
        self.assertIn('吃药提醒', h)
        self.assertIn('连续几天', h)
        self.assertIn('id="ckDaysBar"', h)
        self.assertIn('id="ckCustBar"', h)
        self.assertIn('data-ckd=', h)
        self.assertIn("{ k: 'custom', lbl: '自选' }", h)
        self.assertIn('id="ckTimeTabs"', h)
        self.assertIn('data-cktoggle=', h)
        self.assertIn('id="sMedBar"', h)
        self.assertIn('data-ckpunch=', h)
        self.assertIn('if (typeof window.stopStudyTools === \'function\') window.stopStudyTools();', h)
        self.assertIn('window.resumeStudyTools()', h)
        self.assertGreaterEqual(h.count('if (tlOpen()) closeToolPage();'), 9, '所有子页面/弹窗打开时都必须收起工具箱避免 z-index 遮挡')
        self.assertIn("['calc', 'dict', 'sched', 'fx', 'worldclock', 'tide']", h)
        self.assertIn('window.stopStudyTools()', h)
        self.assertIn("case 'tools': return openToolPage(lastToolTab());", h)
        self.assertIn("localStorage.setItem('ts.toolTab', t)", h)
        self.assertEqual(h.count('<link rel="stylesheet" href="/study_tools.css">'), 1)
        self.assertEqual(h.count('<script src="/study_tools.js"></script>'), 1)
        by_id = {a['id']: a for a in self.apps['apps']}
        self.assertEqual(by_id['tools']['title'], '工具箱')

    def test_05_home_py_tts_and_fx(self):
        if not HOME_PY.is_file():
            return
        py = HOME_PY.read_text('utf-8')
        self.assertNotIn('_read_json', py)
        for s in ('iter_chunked(32768)', '_is_valid_mp3', '_mp3_to_wav48', "'audio/wav'", '_audio_range_response', 'fanyi.baidu.com/gettts',
                  '_clean_dict_text', 'asyncio.gather', 'tts_sem', 'tts_inflight', 'fx_lock', '_fx_sane', 'r_d.status != 200',
                  "app.router.add_get('/api/home/dict/ipa/{id}', get_dict_ipa)",
                  "app.router.add_get('/api/home/schedules', schedules_api)",
                  "app.router.add_get('/api/home/checkins', checkins_api)",
                  "app.router.add_get('/api/home/fx', get_fx_rates)", 'FX_SEED_RATES', 'hq.sinajs.cn/list=',
                  'FX_TTL = 12 * 3600', 'body = await body_of(request)'):
            self.assertIn(s, py)


if __name__ == '__main__':
    unittest.main(verbosity=2)
