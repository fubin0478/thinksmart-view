#!/opt/thinksmart-addons/venv/bin/python
"""Claude 2026-11-30：第三轮全部页面和子页面美观优化。只读页面文件，不碰任何在跑的服务。
1. AI 讲题：顶栏不再折行（原来出现「动态电子黑板」后五个板块挤在一起，「主 / 页」「精选真题 / 库」各折成两行，
   竖版时「动态电子黑板」压到时钟上）；竖版或五个板块时用短名「真题库 · 高拍仪 · 电子黑板」，横版四个板块仍是全名。
   卡片标题换行不拆词：带括号的在括号前换行，其余按内核自带的中文分词只在词与词之间换行。
2. 音乐：带空格的歌词只在空格处换行（「四季日月的更迭 / 都只在你 一眼之间」）；输入法候选翻页键 46px 宽。
3. 服务器：卡片上「剩 669 GB · 12/16 重置 · 日均43G」放得下（原来被省略号截掉）；集群总览的运行记录去掉「曾」字，
   一行放不下时少显示一条，不再显示被截掉一半的。
4. 横版主页顶部出现提醒胶囊（错过的闹钟、在走的倒计时）时，天气卡右上角「城市 · 几点更新」先让开，不再被压住半截字：
   home_overlay.js 把胶囊在不在发给主页，主页据此加 html.ts-notice-on。
5. 手机对讲页：「闹钟与提醒」右边的说明和「＋ 新建」之间留出和另外两行一样的空隙。
HOME_HTML / QQ_HTML / MON_HTML / OVERLAY_JS / TUTOR_HTML / INTERCOM_PY 可以指向待装的副本。"""
import os
import pathlib
import unittest

E = os.environ.get
HOME_HTML = pathlib.Path(E('HOME_HTML', '/usr/local/share/thinksmart-home/index.html'))
QQ_HTML = pathlib.Path(E('QQ_HTML', '/usr/local/share/thinksmart-qqmusic/index.html'))
MON_HTML = pathlib.Path(E('MON_HTML', '/usr/local/share/thinksmart-monitor/index.html'))
OVERLAY_JS = pathlib.Path(E('OVERLAY_JS', '/usr/local/share/thinksmart-monitor/home_overlay.js'))
TUTOR_HTML = pathlib.Path(E('TUTOR_HTML', '/usr/local/share/thinksmart-tutor/index.html'))
INTERCOM_PY = pathlib.Path(E('INTERCOM_PY', '/usr/local/bin/thinksmart-intercom.py'))


def layer(src, marker):
    i = src.index(marker)
    return src[i:src.index('</style>', i)]


class TutorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = TUTOR_HTML.read_text('utf-8')

    def test_tab_labels_have_short_forms(self):
        self.assertIn('''onclick="switchView('samples')"><span class="nt-lbl"><span class="nt-long">精选</span>真题库</span></button>''', self.t)
        self.assertIn('<span class="nt-lbl">高拍仪<span class="nt-long">拍题</span></span><span class="nav-cw-badge" id="navCwBadge">0</span>', self.t)
        self.assertIn('''style="display:none"><span class="nt-lbl"><span class="nt-long">动态</span>电子黑板</span></button>''', self.t)
        self.assertIn("$('tabBoard').style.display = '';\n    $('tabBoard').parentElement.classList.add('five');", self.t)

    def test_top_bar_never_wraps(self):
        css = layer(self.t, '2026-11-30 Claude 第三轮：顶栏不折行')
        self.assertIn('.home-btn, .nav-tab, .mode-pill { white-space: nowrap; }', css)
        self.assertIn('html.portrait-ui .nav-seg .nt-long, .nav-seg.five .nt-long { display: none; }', css)
        self.assertNotIn('font-size', css)

    def test_card_titles_break_between_words(self):
        self.assertIn('<span class="sp-title${spTitleCls(s.title)}">${spTitleHtml(s.title)}</span>', self.t)
        self.assertNotIn('<span class="sp-title">${esc(s.title)}</span>', self.t)
        self.assertIn("spTitleSeg.v = new Intl.Segmenter('zh', { granularity: 'word' });", self.t)
        self.assertIn("return Array.from(sg.segment(t), x => esc(x.segment)).join('<wbr>');", self.t)
        self.assertIn('.sp-title.ph, .sp-title.ww { word-break: keep-all; overflow-wrap: anywhere; }', self.t)
        self.assertIn('.sp-title { text-wrap: balance; }', self.t)


class MusicTests(unittest.TestCase):
    def test_lyrics_break_at_spaces_and_wider_page_keys(self):
        q = QQ_HTML.read_text('utf-8')
        # 2026-12-08 Claude：判断提成 phCls（没有时间轴的歌词也带上），断言跟着改
        self.assertIn("const phCls = /\\S\\s+\\S/.test(l.text || '') ? ' ph' : '';", q)
        self.assertIn('`<div class="lrc-line${phCls}" id="lrc_${i}" onclick', q)
        css = layer(q, '2026-11-30 Claude 第三轮：带空格的歌词只在空格处换行')
        # 2026-12-08 Claude：同一个 <style> 里后面又接了 12-04 键盘层和 NAS 曲库层（有自己的字号），只看 11-30 这一层
        css = css.split('/* =====', 1)[0]
        self.assertIn('.lrc-line.ph { word-break: keep-all; overflow-wrap: anywhere; }', css)
        self.assertNotIn('.kbd-page-btn', css)  # 2026-12-04 Claude：搜索框改用屏幕键盘，音乐页自己的键盘（连同翻页键）删了
        self.assertNotIn('font-size', css)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = MON_HTML.read_text('utf-8')

    def test_quota_line_fits(self):
        self.assertEqual(self.m.count("+' 重置'+daily"), 2)
        self.assertNotIn("' 00:00重置'+daily", self.m)

    def test_fleet_log_shows_whole_entries(self):
        self.assertEqual(self.m.count('恢复（离线${dur}）'), 1)   # r105：两处记录共用一个 evPill
        self.assertGreaterEqual(self.m.count('evPill('), 2)
        self.assertNotIn('恢复（曾离线${dur}）', self.m)   # 详情里的整句说明空间够，仍写「曾离线」
        self.assertIn('function fitFleetEvents(){', self.m)
        self.assertIn("if(!box||fleetEvExpanded||!box.clientWidth||!$('flEvToggle'))return;", self.m)
        self.assertIn('while(ps.length>1&&ps.some(p=>p.scrollWidth>p.clientWidth+1))ps.pop().remove();', self.m)
        self.assertIn('evBox.innerHTML=evHtml;\n    requestAnimationFrame(fitFleetEvents);', self.m)


class HomeNoticeTests(unittest.TestCase):
    def test_overlay_tells_home_about_the_notice(self):
        o = OVERLAY_JS.read_text('utf-8')
        self.assertIn("} else noticeEl.classList.remove('show');\n      try { homeFrameRef?.contentWindow?.postMessage({ ts: 'home', notice: !!n }, HOME); } catch (e) {}", o)
        self.assertIn("frame.contentWindow?.postMessage({ ts: 'home', notice: !!(ne && ne.classList.contains('show')) }, HOME);", o)

    def test_home_steps_aside_in_landscape(self):
        h = HOME_HTML.read_text('utf-8')
        self.assertIn("if (typeof d.notice === 'boolean') document.documentElement.classList.toggle('ts-notice-on', d.notice);", h)
        i = h.index("if (typeof d.notice === 'boolean')")
        self.assertLess(h.rindex("if (!d || d.ts !== 'home') return;", 0, i), i)   # only messages from the parent overlay
        css = layer(h, '2026-11-30 Claude 第三轮：横版主页顶部出现提醒胶囊')
        self.assertIn('@media (orientation: landscape) {', css)
        self.assertIn('html.ts-notice-on .w-src { opacity: 0; pointer-events: none; }', css)


class IntercomTests(unittest.TestCase):
    def test_alarm_hint_gap(self):
        src = INTERCOM_PY.read_text('utf-8')
        self.assertIn('#alarmHint { margin-right: 10px; white-space: nowrap; }', src)
        self.assertIn('#msgHint, #cdHint, #alarmHint { display: none; }', src)
        self.assertIn('<span id="alarmHint">到点响铃唤醒屏幕</span>', src)


if __name__ == '__main__':
    unittest.main(verbosity=2)
