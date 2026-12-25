#!/usr/bin/env python3
"""Make room on a 10-inch screen (SD-X501F): its chip holds 4 GB, and the system partition is 3.1 GB of that.

It runs on the computer and works over SSH (same connection settings as sync_device.py). Without --apply it only lists
what each step would give back.

  python3 tools/slim_device.py --host root@<screen>                                 # show, change nothing
  python3 tools/slim_device.py --host root@<screen> --save slim-saved.tar.gz        # first keep a copy here
  python3 tools/slim_device.py --host root@<screen> --apply base,reserved,debug,restart --objcopy <llvm-objcopy>
  python3 tools/slim_device.py --host root@<screen> --apply driver                  # look at the real pages for a while,
  python3 tools/slim_device.py --host root@<screen> --apply driver-done             # then delete the original library

  base         packages nothing uses (compiler, foreign dictionaries), the parts nobody reads of packages that have to
               stay (the big Perl library, icon themes, vendor names ...), and what Python environments carry along
  reserved     blocks kept back for root down to 1 %
  debug        symbol tables inside program files. The new file is accepted only if everything the loader maps is still
               byte for byte the same
  restart      services that still run with replaced files, in the order of sync_device.py; refuses while somebody uses
               the screen; never the sound services
  driver       a 42 KB stand-in in front of libLLVM (129 MB), see tools/slim/make_standin.py. The page is restarted and has
               to pass its self-check, otherwise everything is taken back. The original stays until driver-done

Nothing is deleted that a running program has open, that belongs to another package than expected, or that a remaining
program still asks for. dpkg is told to leave the deleted parts out (/etc/dpkg/dpkg.cfg.d/thinksmart-slim), so an update
does not bring them back. To get a part back: delete that file, then apt-get install --reinstall <package>. For the driver:
delete thinksmart-slim-driver there, apt-mark unhold libllvm20, reinstall it, then delete the stand-in in /usr/local/lib and
slim-driver.conf in thinksmart-kiosk.service.d, run ldconfig and restart the kiosk. Before Mesa is ever changed on such a
screen, do that first or build the stand-in again.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import os
import shlex
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / 'slim')]
import make_standin  # noqa: E402
import on_device  # noqa: E402
import sync_device  # noqa: E402

MB = 1 << 20
LIB = '/usr/lib/aarch64-linux-gnu'
HUB = '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/.venv/lib/python3.10/site-packages'
UV = '/home/ubuntu/.local/share/uv/python/cpython-3.10.*-linux-aarch64-gnu'

PACKAGES = ['cpp-13-aarch64-linux-gnu', 'aspell-en', 'hunspell-fr-classical', 'hunspell-nl', 'hunspell-de-de', 'python3-pygments', 'python3-rich']
# apt takes these along; if it wanted anything else, nothing would be done at all
PACKAGES_EXPECTED = PACKAGES + ['cpp', 'cpp-13', 'cpp-aarch64-linux-gnu', 'gcc-13-base', 'libisl23', 'libmpc3', 'libmpfr6', 'x11-xserver-utils']

# Parts of packages that have to stay installed. dpkg leaves them out from now on.
PARTS = [
    # /usr/bin/perl and what the system's own scripts load are in perl-base, which stays
    {'name': 'Perl 大库', 'packages': ['perl-modules-5.38', 'libperl5.38t64'],
     'patterns': ['/usr/share/perl/5.38*', LIB + '/perl/5.38*', LIB + '/libperl.so.5.38*', '/usr/bin/perl5.38-*', '/usr/bin/cpan5.38-*']},
    {'name': '桌面图标', 'packages': ['humanity-icon-theme', 'ubuntu-mono'],
     'patterns': ['/usr/share/icons/%s/*' % t for t in ('Humanity', 'Humanity-Dark', 'ubuntu-mono-dark', 'ubuntu-mono-light')]},
    # only names of makers; the files that change how a device behaves (60-*, 70-*) stay
    {'name': '硬件厂商名单', 'packages': ['udev'],
     'patterns': ['/usr/lib/udev/hwdb.d/20-%s.hwdb' % t for t in ('OUI', 'pci-vendor-model', 'usb-vendor-model', 'acpi-vendor', 'bluetooth-vendor-product', 'sdio-vendor-model')]},
    {'name': '语言编译素材', 'packages': ['locales'],
     'patterns': ['/usr/share/i18n/charmaps/*', '/usr/share/i18n/locales/*'],
     'keep': ['/usr/share/i18n/charmaps/UTF-8.gz'] + ['/usr/share/i18n/locales/' + t for t in (
         'en_US*', 'en_GB', 'zh_CN', 'C', 'POSIX', 'i18n*', 'iso14651*', 'translit_*', 'cns11643_stroke', 'locale-ident*')]},
    {'name': 'numpy 自带测试（系统）', 'packages': ['python3-numpy'],
     'patterns': ['/usr/lib/python3/dist-packages/numpy/tests/*', '/usr/lib/python3/dist-packages/numpy/*/tests/*']},
    {'name': '音色库和 DirectFB', 'packages': ['timgm6mb-soundfont', 'libdirectfb-1.7-7t64', 'gstreamer1.0-plugins-bad'],
     'patterns': ['/usr/share/sounds/sf2/TimGM6mb.sf2', LIB + '/gstreamer-1.0/libgstdirectfb.so', LIB + '/directfb-1.7-7/*', '/usr/share/directfb-1.7.7/*']
     + [LIB + '/lib%s-1.7.so.7*' % t for t in ('directfb', 'direct', 'fusion', 'one', '++dfb')]},
    {'name': '外语翻译', 'packages': None, 'patterns': ['/usr/share/locale/*'],
     'keep': ['/usr/share/locale/' + t for t in ('locale.alias', 'en*', 'zh*')]},
]
# Files no package owns.
OTHERS = [
    # an update of either environment builds a new one, and python3-venv puts a pip into it
    {'name': '装完就用不到的 pip', 'packages': [],
     'patterns': ['%s/%s' % (v, t) for v in ('/opt/musegadget/venv', '/opt/thinksmart-addons/venv')
                  for t in ('bin/pip*', 'lib/python3.*/site-packages/pip/*', 'lib/python3.*/site-packages/pip-*.dist-info/*')]},
    # 小智 runs bin/python3.10, which has the interpreter built in
    {'name': '小智 Python 的多余部件', 'packages': [],
     'patterns': [UV + t for t in (
         '/lib/libpython3*.so*', '/share/*', '/include/*', '/lib/libtcl*', '/lib/libtk*', '/lib/tcl*', '/lib/tk*', '/lib/itcl*', '/lib/thread*',
         '/lib/python3.10/tkinter/*', '/lib/python3.10/idlelib/*', '/lib/python3.10/turtledemo/*', '/lib/python3.10/turtle.py',
         '/lib/python3.10/lib-dynload/_tkinter.*', '/lib/python3.10/ensurepip/*', '/lib/python3.10/lib2to3/*', '/lib/python3.10/pydoc_data/*',
         '/lib/python3.10/site-packages/*', '/bin/pip*', '/bin/idle*', '/bin/2to3*', '/bin/pydoc*', '/bin/python*-config')]},
    {'name': 'numpy 自带测试（小智、唤醒）', 'packages': [],
     'patterns': [d + t for d in (HUB, '/opt/thinksmart/envs/*/lib/python3.12/site-packages') for t in ('/numpy/tests/*', '/numpy/*/tests/*')]},
    {'name': '我们的测试文件', 'packages': [],
     'patterns': ['/opt/thinksmart-addons/test_*.py', '/opt/thinksmart-addons/__pycache__/test_*']},
]
AFTER = [
    ['systemd-hwdb', '--usr', 'update'], ['udevadm', 'control', '--reload'],
    # GStreamer keeps a list of its parts: let it notice now, not when somebody starts to mirror a phone
    ['runuser', '-u', 'ubuntu', '--', 'env', 'XDG_RUNTIME_DIR=/run/user/1000', 'gst-inspect-1.0', '--exists', 'fakesink'],
]
DEBUG_DIRS = ['/opt/thinksmart/envs', '/opt/thinksmart-addons/venv', HUB, '/home/ubuntu/.local/share/uv/python']


def exclude_text(rules: list[dict], why: str) -> str:
    """dpkg reads this; a later line wins, so what stays comes last."""
    out = ['# %s' % why, '# Written by tools/slim_device.py. Delete this file and reinstall a package to get its parts back.']
    for r in rules:
        out += ['path-exclude=' + p for p in r['patterns']] + ['path-include=' + p for p in r.get('keep', ())]
    return '\n'.join(out) + '\n'


def ssh_base(host: str, key: str, port: int) -> list[str]:
    cmd = ['ssh', '-o', 'StrictHostKeyChecking=accept-new', '-o', 'BatchMode=yes']
    ctl = os.environ.get('THINKSMART_SSH_CTL', '').strip()
    cmd += (['-S', ctl] if ctl else []) + (['-p', str(port)] if port else []) + (['-i', key] if key else [])
    return cmd + [host]


class Screen:
    def __init__(self, host: str, key: str, port: int):
        self.host, self.key, self.port, self.base = host, key, port, ssh_base(host, key, port)

    def python(self, script: str, timeout: int = 600) -> str:
        r = sync_device.ssh_python(self.host, self.key, script, timeout=timeout, port=self.port)
        if r.returncode:
            raise SystemExit((r.stderr or r.stdout).strip()[-1200:] or f'exit {r.returncode}')
        return r.stdout

    def device(self, **cfg) -> dict:
        code = (HERE / 'slim' / 'on_device.py').read_text(encoding='utf-8')
        line = 'from __future__ import annotations\n'
        return json.loads(self.python(code.replace(line, f'{line}import json as _j\nCFG = _j.loads({json.dumps(cfg)!r})\n', 1)))

    def fetch(self, paths: list[str], out: Path) -> None:
        """The files as a tar, written here."""
        with out.open('wb') as fh:
            subprocess.run(self.base + ['nice -n 19 tar -C / -cf - --no-recursion --null -T -'], check=True, stdout=fh,
                           input='\0'.join(p.lstrip('/') for p in paths).encode())

    def put(self, data: bytes, path: str) -> None:
        q = shlex.quote(path)
        r = subprocess.run(self.base + [f'gzip -dc > {q} && sha256sum {q}'], input=gzip.compress(data, 6), capture_output=True, check=True)
        if r.stdout.split()[0].decode() != hashlib.sha256(data).hexdigest():
            raise SystemExit(f'{path} arrived damaged')


def base_config(action: str, **more) -> dict:
    return {'action': action, 'packages': PACKAGES, 'packages_expected': PACKAGES_EXPECTED, 'rules': PARTS + OTHERS,
            'exclude': exclude_text(PARTS, 'Parts of packages this screen does not use (4 GB chip).'), 'after': AFTER, **more}


OWN_FILES = r'''
import json, os, subprocess
out = set()
for p in %r:
    out |= {x for x in subprocess.run(['dpkg', '-L', p], capture_output=True, text=True).stdout.split('\n') if x.startswith('/') and x != '/.' and os.path.lexists(x)}
print(json.dumps(sorted(out)))
'''


def table(res: dict) -> None:
    total = res.get('package_bytes', 0)
    print('%8.1f MB  没人用的软件包：%s' % (total / MB, ' '.join(res['packages']) or '（已清）'))
    for e in res['entries']:
        n = len(e['files']) if isinstance(e['files'], list) else e['files']
        print('%8.1f MB  %s（%d 个文件）%s' % (e['bytes'] / MB, e['name'], n, '  ** 不动：' + e['stop'] if e['stop'] else ''))
        total += 0 if e['stop'] else e['bytes']
    print('%8.1f MB  合计；现在剩 %.0f MB' % (total / MB, res['free'] / MB))


# ---- debug: program files without their symbol tables ----------------------------------------------------------------
FIND_DEBUG = r'''
import hashlib, json, os, struct
out = []
for d in %s:
    for a, _, c in os.walk(d):
        for x in c:
            p = os.path.join(a, x)
            if os.path.islink(p) or os.path.getsize(p) < 200000: continue
            with open(p, 'rb') as f:
                h = f.read(64)
                if h[:5] != b'\x7fELF\x02': continue
                off, size, n = struct.unpack_from('<Q', h, 40)[0], struct.unpack_from('<H', h, 58)[0], struct.unpack_from('<H', h, 60)[0]
                f.seek(off); s = f.read(n * size)
                dead = sum(z for _, t, fl, _, _, z in (struct.unpack_from('<IIQQQQ', s, i * size) for i in range(n)) if not fl & 2 and t not in (0, 8))
                if dead > 300000:
                    f.seek(0); out.append([p, dead, hashlib.sha256(f.read()).hexdigest()])
print(json.dumps(out))
'''
SWAP = r'''
import hashlib, json, os
n = 0
for path, old, new in json.loads(%r):
    tmp = path + '.slim'
    if hashlib.sha256(open(path, 'rb').read()).hexdigest() != old or hashlib.sha256(open(tmp, 'rb').read()).hexdigest() != new:
        os.unlink(tmp); raise SystemExit('changed meanwhile: ' + path)
    st = os.stat(path); os.chown(tmp, st.st_uid, st.st_gid); os.chmod(tmp, st.st_mode & 0o7777); os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    fd = os.open(tmp, os.O_RDONLY); os.fsync(fd); os.close(fd); os.replace(tmp, path); n += 1
print(n)
'''


def program_headers(b: bytes) -> tuple[int, int, int, list[tuple]]:
    off = struct.unpack_from('<Q', b, 32)[0]
    size, n = struct.unpack_from('<HH', b, 54)
    return off, size, n, [struct.unpack_from('<IIQQQQQQ', b, off + i * size) for i in range(n)]


def loads_the_same(a: bytes, b: bytes) -> bool:
    """True if the loader maps exactly the same bytes to the same places. Only file offsets may differ."""
    o1, s1, n1, x1 = program_headers(a)
    o2, s2, n2, x2 = program_headers(b)
    if (o1, s1, n1) != (o2, s2, n2):
        return False
    for p, q in zip(x1, x2):
        if p[:2] + p[3:] != q[:2] + q[3:]:
            return False
        one, two = bytearray(a[p[2]:p[2] + p[5]]), bytearray(b[q[2]:q[2] + q[5]])
        if p[0] == 1 and q[2] % 4096 != q[3] % 4096:
            return False
        if p[0] == 6:                      # the header table itself: compared above
            continue
        if p[0] == 1 and p[2] == 0:        # the file header points to the section table, which nobody maps
            for r in (one, two):
                r[40:48], r[58:64], r[o1:o1 + s1 * n1] = bytes(8), bytes(6), bytes(s1 * n1)
        if one != two:
            return False
    return True


def without_symbols(src: Path, objcopy: str, cache: Path) -> bool:
    """Put the smaller file into the cache, under the fingerprint of the original. Screens share most of their files."""
    a = src.read_bytes()
    dst = cache / (hashlib.sha256(a).hexdigest() + '.tmp')
    subprocess.run([objcopy, '--strip-unneeded', str(src), str(dst)], check=True, capture_output=True)
    b = dst.read_bytes()
    good = len(b) < len(a) and loads_the_same(a, b)
    if good:
        dst.replace(dst.with_suffix('.slim'))
    else:
        dst.unlink()
    return good


def debug(screen: Screen, apply: bool, objcopy: str, cache: Path | None = None) -> None:
    found = json.loads(screen.python(FIND_DEBUG % json.dumps(DEBUG_DIRS)))
    print('%8.1f MB  %d 个程序文件里的调试信息' % (sum(x[1] for x in found) / MB, len(found)))
    if not apply or not found:
        return
    if not objcopy:
        raise SystemExit('--objcopy is missing (llvm-objcopy or rust-objcopy)')
    with tempfile.TemporaryDirectory(prefix='slim-') as tmp:
        cache = cache or Path(tmp, 'cache')
        cache.mkdir(parents=True, exist_ok=True)
        new = [x[0] for x in found if not (cache / (x[2] + '.slim')).is_file()]
        if new:
            screen.fetch(new, Path(tmp, 'in.tar'))
            subprocess.run(['tar', '-xf', 'in.tar'], cwd=tmp, check=True)
            with concurrent.futures.ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda p: without_symbols(Path(tmp, p.lstrip('/')), objcopy, cache), new))
        swap = []
        for path, _, old in found:
            f = cache / (old + '.slim')
            if f.is_file():
                data = f.read_bytes()
                screen.put(data, path + '.slim')
                swap.append([path, old, hashlib.sha256(data).hexdigest()])
    n = screen.python(SWAP % json.dumps(swap)).strip()
    print(f'{n} 个文件换好，{len(found) - len(swap)} 个没通过核对、保持原样；空间要等 restart 之后才真正腾出来')


# ---- reserved: blocks only root may use -------------------------------------------------------------------------------
RESERVED = r'''
import re, subprocess
run = lambda *c: subprocess.run(c, capture_output=True, text=True, check=True).stdout
dev = run('findmnt', '-no', 'SOURCE', '/').strip(); t = run('tune2fs', '-l', dev)
total, kept, size = (int(re.search(k + r':\s+(\d+)', t).group(1)) for k in ('Block count', 'Reserved block count', 'Block size'))
over = max(0, kept - total // 100) * size
if %r and over: run('tune2fs', '-m', '1', dev)
print(over)
'''


def reserved(screen: Screen, apply: bool) -> None:
    print('%8.1f MB  系统预留空间调到 1%%' % (int(screen.python(RESERVED % apply)) / MB))


# ---- driver: the stand-in for libLLVM ----------------------------------------------------------------------------------
def driver(screen: Screen) -> None:
    data = (HERE / 'slim' / 'libLLVM.so.20.1').read_bytes()
    with tempfile.TemporaryDirectory(prefix='slim-') as tmp:
        names = json.loads(screen.python("import glob, json; print(json.dumps(glob.glob('%s/libgallium-*.so')))" % LIB))
        screen.fetch(names, Path(tmp, 'd.tar'))
        subprocess.run(['tar', '-xf', 'd.tar'], cwd=tmp, check=True)
        need = {n for f in names for n, _, _ in make_standin.wanted(Path(tmp, f.lstrip('/')).read_bytes())}
    lost = need - make_standin.offered(data)
    if not need or lost:
        raise SystemExit(f'the driver on this screen asks for other names ({sorted(lost)[:4]}): build the stand-in again')
    screen.python('import os; os.makedirs(%r, exist_ok=True)' % os.path.dirname(on_device.STANDIN))
    screen.put(data, on_device.STANDIN + '.new')
    res = screen.device(action='driver_on')
    print('替身换上，页面已重启并自检正常：画图用 %(draws)s，后备 %(spare)s，用到它的程序 %(users)s，还开着原件的程序 %(original_users)s' % res)


def driver_done(screen: Screen) -> None:
    note = exclude_text([{'patterns': [on_device.ORIGINAL]}], 'The stand-in in /usr/local/lib replaces this library.')
    res = screen.device(action='driver_done', exclude=note)
    print('%8.1f MB  原来的大库删掉了；现在画图用 %s；剩 %.0f MB' % (res['freed'] / MB, res['draws'], res['free'] / MB))


def main() -> None:
    ap = argparse.ArgumentParser(description='Make room on a 10-inch screen')
    ap.add_argument('--host', default=sync_device.DEFAULT_HOST)
    ap.add_argument('--port', type=int, default=sync_device.DEFAULT_PORT)
    ap.add_argument('--key', default=sync_device.default_ssh_key())
    ap.add_argument('--save', type=Path, help='copy everything base would delete into this .tar.gz first')
    ap.add_argument('--apply', default='', help='base,reserved,debug,restart,driver,driver-done')
    ap.add_argument('--objcopy', default=os.environ.get('OBJCOPY', ''))
    ap.add_argument('--cache', type=Path, help='folder on this computer for the files made by debug, to use them for the next screen')
    a = ap.parse_args()
    steps = [s for s in a.apply.split(',') if s]
    bad = set(steps) - {'base', 'reserved', 'debug', 'restart', 'driver', 'driver-done'}
    if bad:
        ap.error('unknown step: ' + ', '.join(sorted(bad)))
    screen = Screen(a.host, a.key, a.port)
    model = sync_device.detect_remote_hardware_model(a.host, a.key, port=a.port)
    if model != 'sd-x501f':
        raise SystemExit(f'this is a {model}: only the 10-inch screens (sd-x501f) are short of space')
    if a.save or not steps:
        res = screen.device(**base_config('show', list=bool(a.save)))
        table(res)
        if a.save:
            own = json.loads(screen.python(OWN_FILES % res['packages']))
            paths = sorted({p for e in res['entries'] for p in e['files']} | set(own))
            with tempfile.TemporaryDirectory(prefix='slim-') as tmp:
                screen.fetch(paths, Path(tmp, 's.tar'))
                with a.save.open('wb') as fh:
                    subprocess.run(['gzip', '-6', '-c', str(Path(tmp, 's.tar'))], check=True, stdout=fh)
            print(f'{len(paths)} 个文件留底：{a.save}（{a.save.stat().st_size / MB:.0f} MB）')
        if not steps:
            reserved(screen, False)
            debug(screen, False, '')
    if 'base' in steps:
        res = screen.device(**base_config('apply'))
        table(res)
        print('删了 %d 个文件，腾出 %.0f MB，现在剩 %.0f MB' % (res['removed'], res['freed'] / MB, res['free'] / MB))
        for t in filter(None, res['after']):
            print('   ', t)
    if 'reserved' in steps:
        reserved(screen, True)
    if 'debug' in steps:
        debug(screen, True, a.objcopy, a.cache)
    if 'restart' in steps:
        res = screen.device(action='restart')
        print('重启了：%s；还占着旧文件的：%s；现在剩 %.0f MB' % (' '.join(res['restarted']) or '（没有需要重启的）', res['left'] or '没有', res['free'] / MB))
    if 'driver' in steps:
        driver(screen)
    if 'driver-done' in steps:
        driver_done(screen)


if __name__ == '__main__':
    main()
