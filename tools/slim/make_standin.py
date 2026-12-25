#!/usr/bin/env python3
"""Write the stand-in for libLLVM that tools/slim_device.py puts on a 10-inch screen.

Ubuntu builds the display driver (libgallium) so that it loads libLLVM, 129 MB, into every program that draws. Only
Mesa's software renderers use it. The Adreno 506 of these screens has its own compiler and never calls it: the one call
that happens is a question the driver asks while it is loaded, LLVMIsMultithreaded(), and the answer is always "yes".

The stand-in therefore has every name the driver asks for: that one answers 1, any other function writes its own name to
the log and stops the program (so nothing can go on with a wrong answer), and data is zero.

  python3 tools/slim/make_standin.py <libgallium-*.so from the device> <libc.so.6 from the device>

It writes llvm_standin.c and libLLVM.so.20.1 next to itself. It needs clang and ld.lld (rustup's gcc-ld/ld.lld is fine:
LLD=<path>). Build it again only when Mesa changes; slim_device.py compares the names first and refuses otherwise.
"""
from __future__ import annotations

import os
import struct
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIBRARY, VERSION = 'libLLVM.so.20.1', 'LLVM_20.1'
ANSWERS = {'LLVMIsMultithreaded': 1}


def sections(b: bytes) -> dict[str, tuple]:
    off = struct.unpack_from('<Q', b, 40)[0]
    size, n, names = struct.unpack_from('<HHH', b, 58)
    s = [struct.unpack_from('<IIQQQQIIQQ', b, off + i * size) for i in range(n)]
    at = s[names][4]
    return {b[at + x[0]:b.index(b'\0', at + x[0])].decode(): x for x in s}


def wanted(b: bytes, library: str = LIBRARY) -> set[tuple[str, bool, str]]:
    """(name, is it data, version) of everything this file takes from the library."""
    s = sections(b)
    sym, txt, ver, need = s['.dynsym'], s['.dynstr'], s['.gnu.version'], s['.gnu.version_r']

    def text(o):
        return b[txt[4] + o:b.index(b'\0', txt[4] + o)].decode()
    index, o = {}, need[4]
    while True:
        _, count, name, aux, nxt = struct.unpack_from('<HHIII', b, o)
        a = o + aux
        for _ in range(count):
            _, _, other, vname, step = struct.unpack_from('<IHHII', b, a)
            index[other & 0x7fff] = (text(name), text(vname))
            a += step
        if not nxt:
            break
        o += nxt
    out = set()
    for k in range(sym[5] // 24):
        name, info, _, shndx, _, _ = struct.unpack_from('<IBBHQQ', b, sym[4] + k * 24)
        lib, v = index.get(struct.unpack_from('<H', b, ver[4] + k * 2)[0] & 0x7fff, ('', ''))
        if shndx == 0 and lib == library:
            n = text(name)
            data = info & 15 == 1 or n.startswith(('_ZTI', '_ZTV', '_ZTS')) or n.endswith(('3KeyE', 'MssaOptCapE', 'PromotionCapE'))
            out.add((n, data, v))
    return out


def offered(b: bytes) -> set[str]:
    """Names a library offers."""
    s = sections(b)
    sym, txt = s['.dynsym'], s['.dynstr']
    out = set()
    for k in range(sym[5] // 24):
        name, _, _, shndx, _, _ = struct.unpack_from('<IBBHQQ', b, sym[4] + k * 24)
        if shndx:
            out.add(b[txt[4] + name:b.index(b'\0', txt[4] + name)].decode())
    return out


def source(names: set[tuple[str, bool, str]]) -> str:
    said = f'stand-in {LIBRARY} called: '
    out = [
        '/*',
        f' * Stand-in for {LIBRARY}: the {len(names)} names the display driver of these screens asks for.',
        ' * Written by make_standin.py, which explains it. Do not edit.',
        ' *',
        ' * SPDX-License-Identifier: GPL-3.0-or-later',
        ' */',
        'extern long write(int, const void *, unsigned long);',
        'extern void abort(void) __attribute__((noreturn));',
        '',
        'static __attribute__((noreturn, noinline)) void gone(const char *name)',
        '{',
        '\tunsigned long n = 0;',
        '',
        '\twhile (name[n])',
        '\t\tn++;',
        f'\twrite(2, "{said}", {len(said)});',
        '\twrite(2, name, n);',
        '\twrite(2, "\\n", 1);',
        '\tabort();',
        '}',
        '',
    ]
    for k, (n, data, _) in enumerate(sorted(names)):
        if data:
            out.append(f'__attribute__((aligned(16))) char d{k}[256] __asm__("{n}");')
        elif n in ANSWERS:
            out.append(f'int f{k}(void) __asm__("{n}"); int f{k}(void) {{ return {ANSWERS[n]}; }}')
        else:
            out.append(f'void f{k}(void) __asm__("{n}"); void f{k}(void) {{ gone("{n}"); }}')
    return '\n'.join(out) + '\n'


def main() -> None:
    driver, libc = Path(sys.argv[1]).read_bytes(), sys.argv[2]
    names = wanted(driver)
    if not names or {v for _, _, v in names} != {VERSION}:
        raise SystemExit(f'this driver does not ask for {LIBRARY} {VERSION}')
    c, so = HERE / 'llvm_standin.c', HERE / LIBRARY
    c.write_text(source(names), encoding='utf-8')
    work = Path(os.environ.get('TMPDIR', '/tmp'))
    obj, script = work / 'llvm_standin.o', work / 'llvm_standin.map'
    script.write_text(VERSION + ' { global: *; };\n', encoding='utf-8')
    subprocess.run(['clang', '--target=aarch64-linux-gnu', '-O2', '-fPIC', '-ffreestanding', '-fno-stack-protector',
                    '-Wall', '-Wextra', '-Werror', '-c', str(c), '-o', str(obj)], check=True)
    subprocess.run([os.environ.get('LLD', 'ld.lld'), '-shared', '-soname', LIBRARY, f'--version-script={script}',
                    '--hash-style=gnu', '-z', 'now', '-z', 'relro', '-z', 'noexecstack', '--no-undefined', '-s', str(obj), libc,
                    '-o', str(so)], check=True)
    obj.unlink()
    script.unlink()
    missing = {n for n, _, _ in names} - offered(so.read_bytes())
    if missing:
        raise SystemExit(f'the linker left out {sorted(missing)[:5]}')
    print(f'{so.name}: {so.stat().st_size} bytes, {len(names)} names')


if __name__ == '__main__':
    main()
