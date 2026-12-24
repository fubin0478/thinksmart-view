#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-24 Claude（r119）：没登录时要看得到登录框。

12-22 整理设置时删掉了 _otaEdits，退出登录的收尾里还留着 _otaEdits.clear()。
页面走到那一行就报错停下，登录框一直藏着：没登录的浏览器打开后台是白页，登录过期也回不到登录框。
这里守住：页面用到的内部名字都有定义，收尾之后一定轮到登录框。
路径可用 ADMIN_HTML 换成暂存副本。
"""
import os
import re
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent / 'admin/web/index.html'
PAGE = Path(os.environ.get('ADMIN_HTML') or (REPO if REPO.is_file() else '/usr/local/share/thinksmart-admin/index.html'))


def scripts(page):
    """The page's own scripts without strings and comments."""
    code = '\n'.join(re.findall(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', page, re.S))
    code = re.sub(r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"", "''", code)
    return re.sub(r'//[^\n]*', '', code)


def undeclared(code):
    used = set(re.findall(r'(?<![\w$.])_[A-Za-z]\w*', code))
    made = set(re.findall(r'(?:const|let|var|function)\s+(_[A-Za-z]\w*)', code))
    for line in re.findall(r'(?:const|let|var)\s+([^;]*);', code):
        made |= set(re.findall(r'(?:^|,)\s*(_[A-Za-z]\w*)', line))
    for args in re.findall(r'\(([^()]*)\)\s*(?:=>|\{)', code):
        made |= set(re.findall(r'(_[A-Za-z]\w*)', args))
    return sorted(used - made)


class LoginPageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = scripts(PAGE.read_text(encoding='utf-8'))

    def body(self, name):
        start = self.code.index(f'function {name}(')
        return self.code[start:self.code.index('\n}\n', start)]

    def test_every_internal_name_is_declared(self):
        self.assertEqual(undeclared(self.code), [])

    def test_the_check_itself_notices_a_leftover(self):
        self.assertEqual(undeclared(self.code + '\n_goneForGood.clear();'), ['_goneForGood'])

    def test_login_form_is_shown_after_the_clean_up(self):
        show = self.body('showLogin')
        self.assertLess(show.index('teardownBg()'), show.index("$('').hidden = false"))
        self.assertIn('loggedIn = false', self.body('teardownBg'))


if __name__ == '__main__':
    unittest.main()
