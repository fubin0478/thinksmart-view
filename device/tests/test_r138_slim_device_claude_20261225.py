"""r138 (Claude, 2026-12-25): room on the 10-inch screens (4 GB chip).

tools/slim_device.py must delete what its rules mean and nothing else, dpkg must be told exactly the same, a file with its
symbol table taken off must load as before, and nothing may bring the deleted parts back.
"""
from __future__ import annotations

import fnmatch
import importlib.machinery
import importlib.util
import os
import re
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

DEVICE = Path(__file__).resolve().parent.parent
TOOLS = DEVICE.parent / 'tools'
LIB = '/usr/lib/aarch64-linux-gnu'
UV = '/home/ubuntu/.local/share/uv/python/cpython-3.10.22-linux-aarch64-gnu'

GOES = [
    '/usr/share/perl/5.38', '/usr/share/perl/5.38.2/CPAN.pm', LIB + '/perl/5.38.2/Encode.pm', LIB + '/libperl.so.5.38.2', '/usr/bin/perl5.38-aarch64-linux-gnu',
    '/usr/share/icons/Humanity/apps/16/x.svg', '/usr/share/icons/ubuntu-mono-dark/status/24/x.svg', '/usr/lib/udev/hwdb.d/20-OUI.hwdb',
    '/usr/share/i18n/charmaps/BIG5.gz', '/usr/share/i18n/locales/de_DE', '/usr/lib/python3/dist-packages/numpy/core/tests/test_a.py',
    '/usr/lib/python3/dist-packages/numpy/tests/__pycache__/x.pyc', '/usr/share/sounds/sf2/TimGM6mb.sf2', LIB + '/libdirectfb-1.7.so.7.0.0',
    LIB + '/gstreamer-1.0/libgstdirectfb.so', '/usr/share/locale/de/LC_MESSAGES/apt.mo', '/opt/musegadget/venv/lib/python3.12/site-packages/pip/__init__.py',
    '/opt/thinksmart-addons/venv/bin/pip3', UV + '/lib/libpython3.10.so.1.0', UV + '/share/terminfo/x/xterm', UV + '/lib/python3.10/site-packages/pip/x.py',
    UV + '/lib/python3.10/ensurepip/__init__.py', UV + '/lib/tcl9.0/init.tcl', '/opt/thinksmart-addons/test_r1_x.py',
]
STAYS = [
    '/usr/bin/perl', LIB + '/perl-base/strict.pm', '/usr/share/perl5/Debconf/Log.pm', LIB + '/perl5/5.38/auto/x.so', '/usr/share/icons/Adwaita/cursors/left_ptr',
    '/usr/share/icons/hicolor/index.theme', '/usr/lib/udev/hwdb.d/60-keyboard.hwdb', '/usr/lib/udev/hwdb.d/60-sensor.hwdb', '/usr/lib/udev/hwdb.d/70-mouse.hwdb',
    '/usr/share/i18n/charmaps/UTF-8.gz', '/usr/share/i18n/locales/en_US', '/usr/share/i18n/locales/zh_CN', '/usr/share/i18n/locales/translit_combining',
    '/usr/share/i18n/SUPPORTED', '/usr/lib/python3/dist-packages/numpy/testing/__init__.py', '/usr/lib/python3/dist-packages/numpy/core/_multiarray_umath.so',
    LIB + '/libdrm.so.2', LIB + '/gstreamer-1.0/libgstwaylandsink.so', LIB + '/libgallium-25.2.8.so', LIB + '/libLLVM.so.20.1', '/usr/share/locale/zh_CN/LC_MESSAGES/apt.mo',
    '/usr/share/locale/en/LC_MESSAGES/x.mo', '/usr/share/locale/locale.alias', '/opt/musegadget/venv/bin/python', '/opt/musegadget/venv/lib/python3.12/site-packages/websockets/client.py',
    '/opt/thinksmart-addons/venv/lib/python3.12/site-packages/aiohttp/web.py', '/opt/thinksmart-addons/vendor/lunar_python/__init__.py', UV + '/bin/python3.10',
    UV + '/lib/python3.10/threading.py', UV + '/lib/python3.10/json/__init__.py', UV + '/lib/python3.10/lib-dynload/_ssl.so', UV + '/lib/python3.10/distutils/core.py',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/.venv/lib/python3.10/site-packages/numpy/core/numeric.py',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/.venv/lib/python3.10/site-packages/setuptools/__init__.py',
    '/home/ubuntu/.config/thinksmart-qqmusic/ambient/rain.flac', '/home/ubuntu/Music/a.flac', '/opt/thinksmart/client/1.0.0-self/models/asr-verify/model.int8.onnx',
]


@unittest.skipUnless((TOOLS / 'slim_device.py').is_file(), 'tools/ is only in the repo')
class SlimTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with mock.patch.object(sys, 'path', [str(TOOLS), str(TOOLS / 'slim'), *sys.path]), mock.patch.dict(sys.modules):
            cls.S = importlib.import_module('slim_device')
            cls.D = importlib.import_module('on_device')
            cls.M = importlib.import_module('make_standin')
            cls.sync = importlib.import_module('sync_device')
        cls.rules = cls.S.PARTS + cls.S.OTHERS

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='r138-')
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def put(self, *paths, text='x'):
        for p in paths:
            f = Path(self.root + p)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)

    def left(self):
        return sorted(p for p in self.D.walk(self.root, '') if '/var/lib/dpkg/' not in p)

    def packages(self, **files):
        for name, paths in files.items():
            self.put('/var/lib/dpkg/info/%s.list' % name.replace('_', '-'), text='\n'.join(paths) + '\n')

    def test_the_rules_take_these_and_leave_those(self):
        self.put(*GOES, *STAYS)
        chosen = {p for r in self.rules for p in self.D.pick(r, self.root)}
        self.assertEqual(sorted(chosen), sorted(GOES))

    def test_dpkg_is_told_the_same(self):
        """dpkg applies its lines in order, and the last one that fits decides."""
        lines = [l.split('=', 1) for l in self.S.exclude_text(self.S.PARTS, 'x').split('\n') if '=' in l]
        part = {p for r in self.S.PARTS for p in GOES if any(fnmatch.fnmatchcase(p, q) for q in r['patterns'])}
        for p in GOES + STAYS:
            out = False
            for what, pat in lines:
                if fnmatch.fnmatchcase(p, pat):
                    out = what == 'path-exclude'
            self.assertEqual(out, p in part, p)

    def test_delete_only_what_was_chosen(self):
        rules = [{'name': 'a', 'packages': ['perl-modules'], 'patterns': ['/usr/share/perl/5.38*'], 'keep': []},
                 {'name': 'b', 'packages': ['icons'], 'patterns': ['/usr/share/icons/Humanity/*'], 'keep': []}]
        self.put('/usr/share/perl/5.38.2/a/b/c.pm', '/usr/share/perl/other.pm', '/usr/share/icons/Humanity/x/y.svg', '/home/keep/me.txt')
        os.symlink(self.root + '/home/keep', self.root + '/usr/share/perl/5.38.2/link')
        self.packages(perl_modules=['/usr/share/perl/5.38.2/a/b/c.pm'], somebody_else=['/usr/share/icons/Humanity/x/y.svg'])
        plan = self.D.plan(rules, self.root)
        self.assertEqual([e['stop'] for e in plan], ['', 'belongs to somebody-else'])
        self.assertEqual(self.D.remove(plan, rules, self.root), 2)
        self.assertEqual(self.left(), ['/home/keep/me.txt', '/usr/share/icons/Humanity/x/y.svg', '/usr/share/perl/other.pm'])
        self.assertFalse(os.path.exists(self.root + '/usr/share/perl/5.38.2'), 'empty folders go too')
        self.assertTrue(os.path.isdir(self.root + '/usr/share/perl'))

    def test_a_library_somebody_still_asks_for_stays(self):
        self.put('/usr/lib/aarch64-linux-gnu/liba.so.1', '/usr/bin/tool')
        rules = [{'name': 'a', 'packages': [], 'patterns': ['/usr/lib/aarch64-linux-gnu/liba.so*'], 'keep': []}]
        names = {'liba.so.1': ('liba.so.1', []), 'tool': ('', ['liba.so.1', 'libc.so.6'])}
        with mock.patch.object(self.D, 'elf_names', lambda p: names[os.path.basename(p)]):
            plan = self.D.plan(rules, self.root)
        self.assertEqual(plan[0]['stop'], 'still needed: liba.so.1 <- /usr/bin/tool')
        self.assertEqual(self.D.remove(plan, rules, self.root), 0)

    def test_a_file_in_use_stays(self):
        self.put('/usr/share/perl/5.38.2/open.pm')
        rules = [{'name': 'a', 'packages': [], 'patterns': [self.root + '/usr/share/perl/5.38*'], 'keep': []}]
        with mock.patch.object(self.D, 'in_use', lambda: {self.root + '/usr/share/perl/5.38.2/open.pm': {'perl'}}), \
                mock.patch.object(self.D, 'owners', lambda root='': {}), mock.patch.object(self.D, 'still_needed', lambda gone, root='': {}):
            plan = self.D.plan(rules)
        self.assertTrue(plan[0]['stop'].startswith('in use: ') and plan[0]['stop'].endswith('(perl)'), plan[0]['stop'])

    def test_a_second_name_frees_nothing(self):
        self.put('/a/one')
        os.link(self.root + '/a/one', self.root + '/a/two')
        self.assertEqual(self.D.disk_bytes(['/a/one'], self.root), 0)
        self.assertGreater(self.D.disk_bytes(['/a/one', '/a/two'], self.root), 0)

    def test_only_symbol_tables_may_go(self):
        a = (TOOLS / 'slim' / 'libLLVM.so.20.1').read_bytes()
        self.assertTrue(self.S.loads_the_same(a, a))
        for t, _, off, _, _, size, _, _ in self.S.program_headers(a)[3]:
            if t == 1 and size:
                b = bytearray(a)
                b[off + size - 1] ^= 1
                self.assertFalse(self.S.loads_the_same(a, bytes(b)), 'a changed byte that is loaded')
        table = struct.unpack_from('<Q', a, 40)[0]
        self.assertTrue(self.S.loads_the_same(a, a[:table]), 'the section table is never loaded')

    def test_the_stand_in_has_every_name_and_one_answer(self):
        c = (TOOLS / 'slim' / 'llvm_standin.c').read_text()
        b = (TOOLS / 'slim' / 'libLLVM.so.20.1').read_bytes()
        names = set(re.findall(r'__asm__\("([^"]+)"\)', c))
        self.assertEqual(self.M.offered(b) - {self.M.VERSION}, names)
        self.assertEqual(len(names), 336)
        self.assertEqual(self.D.elf_names(str(TOOLS / 'slim' / 'libLLVM.so.20.1')), ('libLLVM.so.20.1', ['libc.so.6']))
        s = self.M.sections(b)
        sym, txt, text = s['.dynsym'], s['.dynstr'], s['.text']
        code = {}
        for k in range(sym[5] // 24):
            n, info, _, _, value, _ = struct.unpack_from('<IBBHQQ', b, sym[4] + k * 24)
            if info & 15 == 2 and value:
                at = text[4] + value - text[3]
                code[b[txt[4] + n:b.index(b'\0', txt[4] + n)].decode()] = b[at:at + 8]
        yes = struct.pack('<II', 0x52800020, 0xd65f03c0)          # mov w0, #1; ret
        self.assertEqual([n for n, x in code.items() if x == yes], ['LLVMIsMultithreaded'])
        self.assertFalse([n for n, x in code.items() if x[:4] == yes[4:]], 'nothing returns without an answer')

    def driver(self, **facts):
        """driver_on() in a folder, on a screen that behaves as told."""
        D, facts = self.D, {'said': '', 'page': [''], 'spare': 'softpipe', 'after': 'FD506', 'users': {'weston', 'python3'}, 'busy': '', **facts}
        env, new = self.root + '/etc/kiosk.d/slim-driver.conf', self.root + '/lib/libLLVM.so.20.1'
        self.put('/lib/libLLVM.so.20.1.new')
        pages = list(facts['page'])
        done = {'env': None}

        def restart():
            done['env'] = done['env'] or os.path.exists(env)
            return pages.pop(0) if len(pages) > 1 else pages[0]
        draws = lambda **e: facts['spare'] if 'LIBGL_ALWAYS_SOFTWARE' in e else facts['after'] if e else 'FD506'
        with mock.patch.multiple(D, STANDIN=new, KIOSK_ENV=env, occupied=lambda: facts['busy'], draws_with=draws, kiosk_restart=restart,
                                 driver_found=lambda: new if os.path.exists(new) else '/orig', in_use=lambda: {new: facts['users']},
                                 run=lambda *c, **k: (0, facts['said'] if c[0] == 'journalctl' else '')):
            try:
                return D.driver_on(), done['env'], self.left()
            except SystemExit as e:
                return str(e), done['env'], self.left()

    def test_the_stand_in_goes_in_with_its_fallback(self):
        res, env_first, left = self.driver()
        self.assertEqual((res['draws'], res['spare'], res['original_users']), ('FD506', 'softpipe', []))
        self.assertTrue(env_first, 'the page starts with the fallback already named')
        self.assertEqual(left, ['/etc/kiosk.d/slim-driver.conf', '/lib/libLLVM.so.20.1'])
        self.assertIn('\nEnvironment=GALLIUM_DRIVER=softpipe\n', Path(self.root + '/etc/kiosk.d/slim-driver.conf').read_text())

    def test_whatever_goes_wrong_takes_it_back(self):
        for facts in ({'after': 'exit 134'}, {'spare': 'exit 134'}, {'page': ['the home page did not come up in 90 s', '']},
                      {'said': 'stand-in libLLVM.so.20.1 called: LLVMContextCreate'}, {'users': {'python3'}}):
            with self.subTest(facts):
                res, _, left = self.driver(**facts)
                self.assertIn('taken back: ', res)
                self.assertTrue(res.endswith('the page after that: fine'), res)
                self.assertEqual(left, [])

    def test_the_original_goes_only_when_nobody_uses_it(self):
        D, new, old = self.D, self.root + '/local/libLLVM.so.20.1', self.root + '/lib/libLLVM.so.20.1'
        self.put('/local/libLLVM.so.20.1', '/lib/libLLVM.so.20.1')
        note, users = [], {old: {'weston'}}
        with mock.patch.multiple(D, STANDIN=new, ORIGINAL=old, CFG={'exclude': 'x'}, driver_found=lambda: new, in_use=lambda: users,
                                 write_atomic=lambda p, t: note.append(p), run=lambda *c, **k: (0, ''), draws_with=lambda **e: 'FD506'):
            with self.assertRaises(SystemExit):
                D.driver_done()
            self.assertFalse(os.path.islink(old) or note)
            users.clear()
            self.assertGreater(D.driver_done()['freed'], 0)
            self.assertEqual((os.readlink(old), note), (new, ['/etc/dpkg/dpkg.cfg.d/thinksmart-slim-driver']))
            self.assertEqual(D.driver_done()['freed'], 0, 'a second time changes nothing')
            self.assertEqual(os.readlink(old), new)

    def test_nothing_is_restarted_while_somebody_uses_the_screen(self):
        res, env, left = self.driver(busy='music, sleep sounds or an alarm')
        self.assertEqual((res, env, left), ('not now: music, sleep sounds or an alarm', None, ['/lib/libLLVM.so.20.1.new']))
        with mock.patch.object(self.D, 'holding', lambda: {'thinksmart-home.service': {'/x'}}), \
                mock.patch.object(self.D, 'occupied', lambda: 'a call'), mock.patch.object(self.D, 'run', side_effect=AssertionError('restarted')):
            with self.assertRaises(SystemExit):
                self.D.restart()

    def test_the_sound_services_are_never_restarted(self):
        units = {u + '.service' for u in self.D.RESTART}
        self.assertFalse(units & set(self.sync.FORBIDDEN_RESTART_UNITS))
        self.assertFalse([u for u in units if re.search('mic|pipewire|wireplumber|tunnel|filter-chain', u)])

    def test_only_the_10_inch_screens(self):
        with mock.patch.object(self.S.sync_device, 'detect_remote_hardware_model', return_value='cd-18781y'), \
                mock.patch.object(sys, 'argv', ['slim_device.py', '--host', 'nowhere', '--apply', 'base']), \
                mock.patch.object(self.S.Screen, 'python', side_effect=AssertionError('touched the device')):
            with self.assertRaises(SystemExit) as e:
                self.S.main()
        self.assertIn('cd-18781y', str(e.exception))

    def test_test_files_go_to_the_8_inch_only(self):
        def tests(model, mods=None):
            return [i for i in self.sync.collect_module_files(mods, hardware_model=model) if i['module'] == 'tests']
        self.assertTrue(tests('cd-18781y'))
        self.assertEqual(tests('sd-x501f'), [])
        self.assertEqual(len(tests('sd-x501f', {'tests'})), len(tests('cd-18781y')))
        with mock.patch.object(sys, 'path', [str(DEVICE / 'system' / 'bin'), *sys.path]), mock.patch.dict(sys.modules):
            ota = importlib.import_module('thinksmart_ota')
        for model, some in (('cd-18781y', True), ('sd-x501f', False)):
            found = [i for i in ota.collect_device_manifest(DEVICE, hardware_model=model) if i['module'] == 'tests']
            self.assertEqual(bool(found), some, model)
        text = (DEVICE / 'install.sh').read_text(encoding='utf-8')
        line = '\n[ "$HW_MODEL" = "sd-x501f" ] && rm -f /opt/thinksmart-addons/test_*.py\n'
        self.assertGreater(text.index(line), text.rindex('HW_MODEL="cd-18781y"'), 'only once the model is known')


class MuseUpdaterTest(unittest.TestCase):
    def test_no_installer_left_in_the_finished_environment(self):
        path = next(p for p in (DEVICE / 'system' / 'sbin' / 'thinksmart-muse-ctl', Path('/usr/local/sbin/thinksmart-muse-ctl')) if p.is_file())
        text = path.read_text(encoding='utf-8')
        spec = importlib.util.spec_from_loader('muse_ctl_r138', importlib.machinery.SourceFileLoader('muse_ctl_r138', str(path)))
        ctl = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, 'dont_write_bytecode', True):
            spec.loader.exec_module(ctl)
        with tempfile.TemporaryDirectory(prefix='r138-') as tmp:
            v, site = Path(tmp), Path(tmp, 'lib/python3.12/site-packages')
            for d in ('pip/_internal', 'pip-24.0.dist-info', 'musegadget', 'websockets', 'pipes_like'):
                (site / d).mkdir(parents=True)
                (site / d / 'x.py').write_text('x')
            (v / 'bin').mkdir()
            for n in ('python', 'pip', 'pip3', 'pip3.12', 'musegadget'):
                (v / 'bin' / n).write_text('x')
            ctl._drop_pip(v)
            self.assertEqual(sorted(p.name for p in site.iterdir()), ['musegadget', 'pipes_like', 'websockets'])
            self.assertEqual(sorted(p.name for p in (v / 'bin').iterdir()), ['musegadget', 'python'])
        body = text[text.index('def _install_venv_atomic('):]
        self.assertLess(body.index('tls.client_context()'), body.index('_drop_pip(staging)'), 'only after the new environment passed its check')
        self.assertLess(body.index('_drop_pip(staging)'), body.index('_activate_sdk('))


if __name__ == '__main__':
    unittest.main()
