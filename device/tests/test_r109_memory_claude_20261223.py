#!/opt/thinksmart-addons/venv/bin/python
"""2026-12-23 Claude（r109）：少占内存，功能和速度不变。

启动器 thinksmart_run.py：程序照原样跑（参数、路径、包内导入都一样），只是不再把整棵语法树留在内存里；
      现成的字节码只在和源文件对得上时才用，坏了、旧了、别的版本的都当没有，更新后绝不会跑到旧代码
服务单元：八个常驻服务、亮屏管理、AirPlay、浏览器外壳都从启动器起；认得浏览器外壳的几处照样认得
唤醒复核：大的识别模型接手以后，两个旧的小模型离开内存；麦克风那一路照样留着声音给复核用，大模型万一出错还能临时装回来
休眠：讲题 10 分钟（和页面一起）、网页设置 5 分钟；定格的照片、还在限速的登录不会因为休眠而丢
插件页：讲题不用时本来就不占内存，关掉它不再写「省约 45 MB」

全部在临时目录里跑，不碰在跑的服务。
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from test_r101_photo_frame_claude_20261222 import fn, run_js  # noqa: E402

DEV = HERE.parent
IS_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()
CLIENT = (DEV / 'xiaozhi-client') if IS_REPO else Path('/opt/thinksmart/client/current')


def live_or_repo(live, repo):
    return DEV / repo if IS_REPO else Path(live)


def bin_file(name, repo):
    return live_or_repo(f'/usr/local/bin/{name}', repo)


def unit(name):
    return live_or_repo(f'/etc/systemd/system/{name}', f'configs/systemd-system/{name}').read_text('utf-8')


RUN = bin_file('thinksmart_run.py', 'system/bin/thinksmart_run.py')
SHOW = '''"""what a program sees of itself"""
import json, sys
import thinksmart_helper
if __name__ == '__main__':
    print(json.dumps({'name': __name__, 'file': __file__, 'doc': __doc__, 'argv': sys.argv, 'path0': sys.path[0],
                      'package': __package__, 'spec': getattr(__spec__, 'name', None), 'cached': __cached__,
                      'main is this': sys.modules['__main__'].__dict__ is globals(), 'builtins': type(__builtins__).__name__,
                      'helper': thinksmart_helper.WHO, 'helper file': thinksmart_helper.__file__}, sort_keys=True))
'''


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.td = Path(os.path.realpath(tempfile.mkdtemp(prefix='r109-')))
        self.addCleanup(shutil.rmtree, self.td, True)
        self.app, self.cache = self.td / 'app', self.td / 'cache'
        self.app.mkdir()
        self.prog = self.app / 'thinksmart-demo.py'
        self.prog.write_text(SHOW, 'utf-8')
        self.helper = self.app / 'thinksmart_helper.py'
        self.helper.write_text("WHO = 'first'\n", 'utf-8')

    def py(self, *args, cwd=None):
        r = subprocess.run([sys.executable, '-B', *map(str, args)], cwd=cwd or self.td, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        return r.stdout

    def with_cache(self, code, *args):
        """The launcher as a module, with this test's cache folder; code sees it as r."""
        return self.py('-c', f'import sys; sys.path.insert(0, {str(RUN.parent)!r}); import thinksmart_run as r; '
                             f'r.CACHE = {str(self.cache)!r}; {code}', *args)

    def prepare(self, *targets):
        return int(self.with_cache(f'print(r.prepare({[str(t) for t in targets]!r}))'))

    def shown(self, ready_only=False):
        no_source = "r.ReadyLoader.source_to_code = lambda *a, **k: sys.exit('compiled'); " if ready_only else ''
        return json.loads(self.with_cache(f'{no_source}r.run([{str(self.prog)!r}])'))

    def test_a_program_sees_what_python_shows_it(self):
        self.assertEqual(json.loads(self.py(RUN, self.prog, 'a', '-m', 'b c')), json.loads(self.py(self.prog, 'a', '-m', 'b c')))
        rel = os.path.relpath(self.prog, self.td)
        self.assertEqual(json.loads(self.py(RUN, rel, 'a')), json.loads(self.py(rel, 'a')))

    def test_a_package_runs_like_python_m(self):
        pkg = self.app / 'thinksmart_demo'
        (pkg / 'inner').mkdir(parents=True)
        (pkg / '__init__.py').write_text('', 'utf-8')
        (pkg / 'inner' / '__init__.py').write_text("DEEP = 'deep'\n", 'utf-8')
        (pkg / '__main__.py').write_text(SHOW.replace('import thinksmart_helper\n', 'from . import inner\nfrom .inner import DEEP\nimport thinksmart_helper\nassert DEEP\n'), 'utf-8')
        old, new = (json.loads(self.py(*how, '-m', 'thinksmart_demo', 'x', cwd=self.app)) for how in ((), (RUN,)))
        for d in (old, new):        # python -m names a .pyc it never writes under -B
            d.pop('cached')
        self.assertEqual(new, old)
        self.assertEqual(self.prepare(pkg), 3, '子目录里的也要准备好')

    def test_exit_status_and_errors_come_through(self):
        self.prog.write_text('import sys\nsys.exit(3)\n', 'utf-8')
        self.assertEqual(subprocess.run([sys.executable, '-B', RUN, self.prog]).returncode, 3)
        self.prog.write_text('def f():\n    raise KeyError("gone")\nf()\n', 'utf-8')
        r = subprocess.run([sys.executable, '-B', RUN, self.prog], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn(f'File "{self.prog}", line 2, in f\n    raise KeyError("gone")', r.stderr)

    def test_ready_bytecode_is_used(self):
        self.assertEqual(self.prepare(self.prog), 2)      # the program and our module next to it
        self.assertEqual(self.prepare(self.prog), 0, '没有变就什么也不写')
        self.assertEqual(self.shown(ready_only=True)['helper'], 'first')

    def test_an_update_never_runs_old_code(self):
        self.prepare(self.prog)
        before = self.helper.stat()
        self.helper.write_text("WHO = 'newer'[:5]\n".replace("'newer'[:5]", "'other'"), 'utf-8')     # same length, same time
        os.utime(self.helper, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.helper.stat().st_size, before.st_size)
        self.assertEqual(self.shown()['helper'], 'other')
        self.prog.write_text(SHOW.replace("'helper': thinksmart_helper.WHO", "'helper': 'program changed'"), 'utf-8')
        self.assertEqual(self.shown()['helper'], 'program changed')
        self.assertEqual(self.prepare(self.prog), 2)
        self.assertEqual(self.shown(ready_only=True)['helper'], 'program changed')

    def test_damaged_or_foreign_bytecode_counts_as_none(self):
        self.prepare(self.prog)
        files = sorted(self.cache.rglob('*.pyc'))
        self.assertEqual(len(files), 2)
        good = [f.read_bytes() for f in files]
        for what, spoil in (('cut off', lambda b: b[:40]), ('empty', lambda b: b''), ('only the head', lambda b: b[:16]),
                            ('zeros behind the head', lambda b: b[:16] + bytes(len(b) - 16)),
                            ('another Python', lambda b: b'\x00\x01\r\n' + b[4:]), ('another source', lambda b: b[:8] + bytes(8) + b[16:])):
            for f, b in zip(files, good):
                f.write_bytes(spoil(b))
            with self.subTest(what):
                self.assertEqual(self.shown()['helper'], 'first')
        self.assertEqual(self.prepare(self.prog), 2, '下次启动前会重新准备好')
        self.assertEqual([f.read_bytes() for f in files], good)

    def test_nothing_else_is_written(self):
        self.shown()
        self.assertFalse(self.cache.exists(), '程序自己不写缓存')
        self.prepare(self.prog)
        have = sorted(p.name for p in self.cache.rglob('*') if p.is_file())
        self.shown()
        self.assertEqual(sorted(p.name for p in self.cache.rglob('*') if p.is_file()), have)
        self.assertEqual(sorted(p.name for p in self.app.iterdir()), ['thinksmart-demo.py', 'thinksmart_helper.py'])

    def test_a_source_that_does_not_compile_stops_nothing(self):
        (self.app / 'thinksmart_broken.py').write_text('def (:\n', 'utf-8')
        self.assertEqual(self.prepare(self.prog), 2)
        self.assertEqual(self.shown(ready_only=True)['helper'], 'first')
        self.assertEqual(self.prepare(self.app / 'gone.py'), 2 - 2, '程序不在也不报错')

    def test_the_syntax_tree_is_gone(self):
        body = '\n'.join(f'def f{i}(a, b=1, *c):\n    if a > b:\n        return [x * {i} for x in c if x]\n    return {{"k": (a, b), "n": {i}}}' for i in range(2500))
        self.prog.write_text(body + '\nimport tracemalloc\nprint(tracemalloc.get_traced_memory()[0])\n', 'utf-8')
        old, new = (int(self.py('-X', 'tracemalloc=1', *how, self.prog)) for how in ((), (RUN,)))
        self.assertLess(new, old * 0.6, (old, new))


class UnitTest(unittest.TestCase):
    PREPARE = 'ExecStartPre=+-/usr/bin/python3 -I -S -B /usr/local/bin/thinksmart_run.py --prepare '
    PROGRAMS = ('home', 'qqmusic', 'monitor', 'study', 'intercom', 'tutor', 'admin')

    def test_the_services_start_through_it(self):
        want = {n: ('/opt/thinksmart-addons/venv/bin/python', f'/usr/local/bin/thinksmart-{n}.py', f'/usr/local/bin/thinksmart-{n}.py') for n in self.PROGRAMS}
        want['client'] = ('/opt/thinksmart/client/current/.venv/bin/python', '-m thinksmart_client', '/opt/thinksmart/client/current/thinksmart_client')
        for name, (python, program, ready) in want.items():
            lines = [x for x in unit(f'thinksmart-{name}.service').splitlines() if x.startswith('ExecStart')]
            with self.subTest(name):
                self.assertEqual(lines[-1], f'ExecStart={python} -B /usr/local/bin/thinksmart_run.py {program}')
                self.assertEqual(lines[-2], self.PREPARE + ready, '紧挨着启动之前准备')

    def test_the_other_programs_too(self):
        for live, repo, line in (
                ('/etc/systemd/user/idle-blanker.service', 'configs/etc/systemd/user/idle-blanker.service', 'ExecStart=/usr/bin/python3 -B /usr/local/bin/thinksmart_run.py /usr/local/bin/idle-blanker.py'),
                ('/home/ubuntu/.config/systemd/user/thinksmart-airplay.service', 'configs/systemd-user/thinksmart-airplay.service', 'ExecStart=/usr/bin/python3 -B -u /usr/local/bin/thinksmart_run.py /usr/local/bin/thinksmart-airplay.py')):
            self.assertIn(line + '\n', live_or_repo(live, repo).read_text('utf-8'))

    def test_whoever_looks_for_the_kiosk_still_finds_it(self):
        start = re.search(r'^\s+(/usr/bin/python3 .*thinksmart-kiosk\.py)$', bin_file('thinksmart-kiosk-app', 'kiosk/thinksmart-kiosk-app').read_text('utf-8'), re.M)[1]
        watchdog = re.search(r"^KIOSK = '([^']+)'", bin_file('gpu-watchdog.py', 'system/bin/gpu-watchdog.py').read_text('utf-8'), re.M)[1]
        self.assertRegex(start, watchdog)
        self.assertNotRegex('/usr/bin/python3 -B /usr/local/bin/thinksmart_run.py /usr/local/bin/idle-blanker.py', watchdog)
        mode = re.search(r"-f '(\^/usr/bin/python3[^']+)'", bin_file('kiosk-mode', 'kiosk/kiosk-mode').read_text('utf-8'))[1]
        self.assertRegex(start, mode)
        self.assertIn('/usr/local/bin/thinksmart-kiosk.py', start.split()[:4], '这几处只看命令行的前四段：')
        for name, repo in (('idle-blanker.py', 'kiosk/idle-blanker.py'), ('screen-wake-daemon.py', 'system/bin/screen-wake-daemon.py'),
                           ('vcnl4200-proximity-daemon.py', 'system/bin/vcnl4200-proximity-daemon.py'), ('thinksmart-airplay.py', 'system/bin/thinksmart-airplay.py'),
                           ('thinksmart-intercom.py', 'intercom/thinksmart-intercom.py')):
            self.assertRegex(bin_file(name, repo).read_text('utf-8'), r'thinksmart-kiosk\.py"?\'?\)?[\s\S]{0,160}parts\[1?:4\]', name)

    @unittest.skipUnless(IS_REPO, '安装脚本只在仓库里')
    def test_the_old_copy_from_the_system_image_goes(self):
        """镜像在用户目录里带了一份旧的 idle-blanker.service，会盖住 /etc 里的：10 寸一直跑着旧的那份。"""
        loop = re.search(r'^for u in idle-blanker\.service [^\n]*; do\n.*?^done$', (DEV / 'install.sh').read_text('utf-8'), re.S | re.M).group(0)
        with tempfile.TemporaryDirectory() as td:
            mine, etc = Path(td, 'home/ubuntu/.config/systemd/user'), Path(td, 'etc/systemd/user')
            (mine / 'default.target.wants').mkdir(parents=True)
            etc.mkdir(parents=True)
            both = ('idle-blanker.service', 'vcnl4200-proximity-daemon.service')
            for u in both:
                (etc / u).write_text('new')
                (mine / u).write_text('old')
            (mine / 'thinksmart-mic.service').write_text('lives here')
            subprocess.run(['bash', '-euc', loop.replace('/etc/', f'{td}/etc/').replace('/home/', f'{td}/home/')], check=True, timeout=30)
            for u in both:
                self.assertFalse((mine / u).exists(), u)
                self.assertEqual((mine / 'default.target.wants' / u).read_text(), 'new')
            self.assertTrue((mine / 'thinksmart-mic.service').is_file())

    def test_huge_pages_only_on_request(self):
        self.assertIn("ExecStartPre=-/bin/sh -c 'echo madvise > /sys/kernel/mm/transparent_hugepage/enabled'\n", unit('thinksmart-zram.service'))


def load_client(name, **modules):
    """One file of the voice client on its own, with stand-ins for the packages it needs."""
    spec = importlib.util.spec_from_file_location(f'r109_{name}', CLIENT / 'thinksmart_client' / f'{name}.py')
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, modules):
        spec.loader.exec_module(mod)
    return mod


class WakeCheckTest(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix='r109-kws-'))
        self.addCleanup(shutil.rmtree, self.td, True)
        for d in ('zh', 'en'):
            (self.td / d).mkdir()
            for f in ('tokens.txt', 'encoder.onnx', 'decoder.onnx', 'joiner.onnx'):
                (self.td / d / f).write_bytes(b'x')
        self.zh, self.en, self.loads = str(self.td / 'zh'), str(self.td / 'en'), []
        self.gate = threading.Event()
        self.gate.set()

        def from_transducer(**kw):
            self.loads.append(Path(kw['tokens']).parent.name)
            self.gate.wait(5)
            return object()
        sherpa = types.ModuleType('sherpa_onnx')
        sherpa.OnlineRecognizer = types.SimpleNamespace(from_transducer=from_transducer)
        numpy = sys.modules.get('numpy') or types.ModuleType('numpy')
        if not hasattr(numpy, 'float32'):
            numpy = types.ModuleType('numpy')
            numpy.float32 = numpy.ndarray = float
        self.kws = load_client('kws', sherpa_onnx=sherpa, numpy=numpy)
        self.k = object.__new__(self.kws.Kws)
        self.k._model_dir, self.k._en_veto_dir, self.k._local_verify, self.k._has_local_label = self.zh, self.en, True, True

    def warm(self):
        self.kws._warmup_local_recognizer(self.zh, self.en)
        for t in threading.enumerate():
            if t.name == 'kws-local-ver-init':
                t.join(5)

    def test_before_the_big_model_is_there_nothing_changes(self):
        self.assertFalse(self.k.has_local_verifier())
        self.warm()
        self.assertEqual(self.loads, ['zh', 'en'])
        self.assertTrue(self.k.has_local_verifier())

    def test_the_small_ones_leave_and_the_microphone_still_keeps_the_sound(self):
        self.warm()
        self.kws.rest_local_recognizers()
        self.assertEqual(self.kws._LOCAL_RECOGNIZERS, {})
        self.assertTrue(self.k.has_local_verifier(), '否则麦克风那一路不留声音，复核就被跳过，误唤醒会变多')
        self.k.set_local_verify(False)
        self.assertFalse(self.k.has_local_verifier())
        self.k.set_local_verify(True)       # changing settings loads nothing ahead of time either
        self.warm()
        self.assertEqual(self.loads, ['zh', 'en'])
        self.assertTrue(self.k.has_local_verifier())
        self.k._model_dir = str(self.td / 'gone')
        self.assertFalse(self.k.has_local_verifier(), '没有模型文件就是没有')

    def test_they_come_back_when_needed(self):
        self.warm()
        self.kws.rest_local_recognizers()
        self.assertIsNotNone(self.kws._get_local_recognizer(self.zh))
        self.assertEqual(self.loads, ['zh', 'en', 'zh'])
        self.assertIn(self.zh, self.kws._LOCAL_RECOGNIZERS)

    def test_a_load_that_is_under_way_does_not_bring_them_back(self):
        self.gate.clear()
        self.kws._warmup_local_recognizer(self.zh, self.en)
        until = time.monotonic() + 5
        while not self.loads and time.monotonic() < until:
            time.sleep(0.005)
        rest = threading.Thread(target=self.kws.rest_local_recognizers)
        rest.start()
        time.sleep(0.05)
        self.gate.set()
        rest.join(5)
        self.warm()
        self.assertEqual((self.kws._LOCAL_RECOGNIZERS, self.kws._LOCAL_REC_WARMING), ({}, set()))

    def test_the_big_model_says_when_it_takes_over(self):
        src = (CLIENT / 'thinksmart_client' / 'wake_asr.py').read_text('utf-8')
        cls = next(n for n in ast.parse(src).body if isinstance(n, ast.ClassDef) and n.name == 'AsrVerifier')
        load = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == '_load')
        log = mock.Mock()
        ns = {'time': time, 'log': log, 'np': types.SimpleNamespace(zeros=lambda n, t: [0.0] * n, float32=float)}
        exec(compile(ast.Module([load], []), 'wake_asr.py', 'exec'), ns)
        rec = mock.Mock()
        for fails in (False, True):
            maker = mock.Mock(side_effect=OSError('no model') if fails else None, return_value=rec)
            fake = types.ModuleType('sherpa_onnx')
            fake.OfflineRecognizer = types.SimpleNamespace(from_paraformer=maker)
            seen = []
            av = types.SimpleNamespace(dir=self.td, threads=2, _rec=None, _loading=True, _failed=False)
            av.on_ready = lambda: seen.append((av._rec is rec, av._loading))
            with mock.patch.dict(sys.modules, {'sherpa_onnx': fake}):
                ns['_load'](av)
            self.assertEqual((seen, av._failed, av._loading), ([], True, False) if fails else ([(True, False)], False, False))

    def test_the_client_connects_the_two(self):
        src = (CLIENT / 'thinksmart_client' / 'app.py').read_text('utf-8')
        self.assertRegex(src, r'self\.asr_verify\.on_ready = self\._asr_took_over\n\s+self\._maybe_start_asr\(cfg, eff_words\)')
        cls = next(n for n in ast.parse(src).body if isinstance(n, ast.ClassDef) and n.name == 'Client')
        f = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == '_asr_took_over')
        body = ast.get_source_segment(src, f)
        self.assertLess(body.index('rest_local_recognizers()\n'), body.index('trim_fn(0)'), '先放掉再还给系统')


def one(path, name, **ns):
    """One function or class out of a file, compiled on its own."""
    src = path.read_text('utf-8')
    node = next(n for n in ast.parse(src).body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name == name)
    code = compile(ast.Module([ast.parse('from __future__ import annotations').body[0], node], []), str(path), 'exec')
    exec(code, ns)
    return ns[name]


class SleepTest(unittest.TestCase):
    def test_how_long(self):
        self.assertIn('TUTOR_IDLE_EXIT_SEC=600 ', unit('thinksmart-tutor.service'))
        self.assertIn('ADMIN_IDLE_EXIT_SEC=300\n', unit('thinksmart-admin.service'))
        overlay = live_or_repo('/usr/local/share/thinksmart-monitor/home_overlay.js', 'monitor/web/home_overlay.js').read_text('utf-8')
        page = int(re.search(r'function scheduleSubEvict\(entry\)[\s\S]{0,900}?\}, (\d+)\)\);', overlay)[1]) / 1000
        self.assertLessEqual(page, 600, '页面要先走：页面还在、服务已经睡了，回来时要多等')

    def test_a_held_photo_keeps_the_lesson_service_up(self):
        kind = type('Kind', (), {})
        busy = one(bin_file('thinksmart-tutor.py', 'tutor/thinksmart-tutor.py'), '_tutor_busy', time=time, CoWriteMonitor=kind, DictationManager=kind)
        eng = types.SimpleNamespace(bg_tasks=(), _page_check_inflight={}, recorder=types.SimpleNamespace(is_recording=False),
                                    camera=types.SimpleNamespace(_stream_proc=None, _frozen_raw_jpg=None), sprints={},
                                    is_lesson_in_progress=lambda: False, last_active_mono=time.monotonic() - 900)
        self.assertFalse(busy(eng))
        eng.camera._frozen_raw_jpg = b'jpeg'
        self.assertTrue(busy(eng))
        eng.last_active_mono = time.monotonic() - 1801
        self.assertFalse(busy(eng), '半小时没人动就不等了')

    def test_a_login_lock_is_not_slept_through(self):
        path = bin_file('thinksmart-admin.py', 'admin/thinksmart-admin.py')
        clock = types.SimpleNamespace(time=lambda: self.now)
        self.now = 1000.0
        limiter = one(path, 'Limiter', time=clock)()
        busy = one(path, '_admin_busy', _ADM_INBOX_BG_ACTIVE=False, _ADM_LOCALIZE_ACTIVE=0, _ts_photos=None)
        admin = types.SimpleNamespace(open_ws=set(), open_clash_reqs=set(), active_reqs=0, inflight_bytes={}, job=None, limiter=limiter)
        self.assertFalse(busy(admin))
        for _ in range(limiter.PER_KEY):
            limiter.fail('192.0.2.7')
        self.assertGreater(limiter.wait('192.0.2.7'), 0)
        self.now += limiter.WINDOW - 1
        self.assertTrue(busy(admin))
        self.now += 1
        self.assertFalse(busy(admin))
        self.assertEqual(limiter.wait('192.0.2.7'), 0, '限速走完了才睡')


class PluginPageTest(unittest.TestCase):
    """讲题只在有人用的时候才跑：两个插件页都照实说，省下的内存里也不算它。"""

    def setUp(self):
        spec = importlib.util.spec_from_file_location('r109_plugins', bin_file('thinksmart_plugins.py', 'system/bin/thinksmart_plugins.py'))
        self.tp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tp)
        self.td = tempfile.mkdtemp(prefix='r109-plg-')
        self.addCleanup(shutil.rmtree, self.td, True)

    def status(self, on=True, active=False, pss=None, **others):
        flags = {s['id']: True for s in self.tp.PLUGIN_SPECS}
        flags.update(others, tutor=on)
        st = self.tp.build_local_status(flags=flags, path=Path(self.td) / 'none.json')
        for it in st['plugins']:
            if it['kind'] == 'service':
                it.update(installed=True, active=it['enabled'], pss_mb=29.4 if it['enabled'] else None)
            if it['id'] == 'tutor':
                it.update(active=active, pss_mb=pss)
        return st

    def test_switching_it_off_saves_nothing(self):
        self.assertEqual(self.status(on=False)['saved_est_mb'], 0)
        monitor = next(s for s in self.tp.PLUGIN_SPECS if s['id'] == 'monitor')
        self.assertEqual(self.status(on=False, monitor=False)['saved_est_mb'], monitor['est_mb'])
        self.assertEqual([s['id'] for s in self.tp.PLUGIN_SPECS if s.get('on_demand')], ['tutor'])
        ctl = live_or_repo('/usr/local/sbin/thinksmart-plugin-ctl', 'system/sbin/thinksmart-plugin-ctl').read_text('utf-8')
        self.assertIn("'on_demand': spec.get('on_demand', ''),", ctl, '页面平时用的是这一份')

    def test_on_the_screen(self):
        js = (CLIENT / 'web' / 'v2' / 'settings.js').read_text('utf-8')
        states = [self.status(on=False), self.status(), self.status(active=True, pss=31.4), self.status(active=None), self.status(on=False, monitor=False)]
        out = run_js(self, """
const host = {}, $ = () => host, esc = s => String(s), box = s => s, grp = s => s; let plgState, plgBusy = false;
""" + fn(js, 'paintPlugins', '  ') + r"""
globalThis.out = %s.map(s => { plgState = s; paintPlugins(); const t = host.innerHTML;
  return [t.match(/后台服务<\/span><small>([^<]*)/)[1], ...[...t.matchAll(/<\/b><span>([^<]*)<\/span>/g)].slice(0, 2).map(m => m[1])]; });
""" % json.dumps(states, ensure_ascii=False))
        what, when = '拍题后大屏一步步讲，还有伴写和错题本', '（用到才启动，平时不占内存）'
        self.assertEqual([x[1] for x in out], [f'已关闭 · {what}{when}', f'休眠中 · {what}{when}', f'运行中 · 31.4 MB · {what}', f'{what}{when}', f'已关闭 · {what}{when}'])
        self.assertTrue(out[4][2].startswith('已关闭（省约 29 MB）· '))
        self.assertEqual([x[0] for x in out], ['关掉能省内存，数据都留着', '全部后台已开启', '全部后台已开启', '全部后台已开启', '已省约 29 MB'], '有关着的就不能说全开着')

    def test_in_the_web_admin(self):
        html = live_or_repo('/usr/local/share/thinksmart-admin/index.html', 'admin/web/index.html').read_text('utf-8')
        out = run_js(self, """
const nodes = {}, $ = id => (nodes[id] = nodes[id] || {}), esc = s => String(s), applyAdminPluginViews = () => {}, invalidateFindCache = () => {}, FIND_PLUG = {}; let plgData, plgBusy = false;
""" + fn(html, 'renderPlugins') + """
globalThis.out = %s.map(s => { renderPlugins(s); return [nodes.plgMemPill.hidden, nodes.plgServiceList.innerHTML.match(/plg-desc">([^<]*)</)[1]]; });
""" % json.dumps([self.status(on=False), self.status(), self.status(active=True, pss=31.4)], ensure_ascii=False))
        what = '拍题后大屏一步步讲，还有伴写和错题本 · '
        self.assertEqual(out, [[True, what + '用到才启动，平时不占内存']] * 2 + [[True, what + '占 31 MB 内存']])


if __name__ == '__main__':
    unittest.main()
