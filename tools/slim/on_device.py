"""Device half of tools/slim_device.py. It is sent over SSH with one line in front that sets CFG, and is never installed."""
from __future__ import annotations

import collections
import fnmatch
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.request

CFG = globals().get('CFG') or {}
PROGRAM_DIRS = ('/usr/lib', '/usr/bin', '/usr/sbin', '/usr/libexec', '/usr/local', '/opt',
                '/home/ubuntu/.local', '/home/ubuntu/xiaozhi-hub-server')


def usr(path: str) -> str:
    """dpkg's lists say /lib/... for files that live in /usr/lib/..."""
    return '/usr' + path if path.startswith(('/lib/', '/bin/', '/sbin/')) else path


def base_of(pattern: str) -> str:
    """The folder in front of the first wildcard: only this part of the disk is read."""
    head = re.split(r'[*?\[]', pattern, maxsplit=1)[0]
    return pattern if head == pattern else head[:head.rindex('/')]


def walk(root: str, base: str) -> list[str]:
    """Every file and link under base, never through a link."""
    top = root + base
    if os.path.islink(top) or not os.path.isdir(top):
        return [base] if os.path.lexists(top) else []
    out = []
    for d, dirs, files in os.walk(top):
        for n in files + [x for x in dirs if os.path.islink(os.path.join(d, x))]:
            out.append(os.path.join(d, n)[len(root):])
    return out


def pick(rule: dict, root: str = '', cache: dict | None = None) -> list[str]:
    cache = {} if cache is None else cache
    keep, found = rule.get('keep', ()), set()
    for pat in rule['patterns']:
        base = base_of(pat)
        if base not in cache:
            cache[base] = walk(root, base)
        found.update(p for p in cache[base] if fnmatch.fnmatchcase(p, pat))
    return sorted(p for p in found if not any(fnmatch.fnmatchcase(p, k) for k in keep))


def owners(root: str = '') -> dict[str, str]:
    out, info = {}, root + '/var/lib/dpkg/info'
    for f in sorted(os.listdir(info)) if os.path.isdir(info) else ():
        if f.endswith('.list'):
            with open(os.path.join(info, f), encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    out.setdefault(usr(line.rstrip('\n')), f[:-5].split(':')[0])
    return out


def disk_bytes(paths: list[str], root: str = '') -> int:
    """What deleting these paths gives back: a file with another name elsewhere gives nothing."""
    links, total = collections.Counter(), 0
    for p in paths:
        try:
            st = os.lstat(root + p)
        except OSError:
            continue
        links[st.st_ino] += 1
        if links[st.st_ino] == st.st_nlink:
            total += st.st_blocks * 512
    return total


def in_use() -> dict[str, set]:
    """Files that running programs have open or loaded -> the programs."""
    out = collections.defaultdict(set)
    for pid in filter(str.isdigit, os.listdir('/proc')):
        try:
            with open(f'/proc/{pid}/comm') as fh:
                name = fh.read().strip()
            with open(f'/proc/{pid}/maps') as fh:
                maps = fh.read()
            links = [os.readlink(f'/proc/{pid}/fd/{x}') for x in os.listdir(f'/proc/{pid}/fd')]
        except OSError:
            continue
        for line in maps.split('\n'):
            if '/' in line:
                out[line[line.index('/'):]].add(name)
        for p in links:
            if p.startswith('/'):
                out[p].add(name)
    return out


def elf_names(path: str) -> tuple[str, list[str]]:
    """(its own library name, the library names it asks for)"""
    with open(path, 'rb') as f:
        h = f.read(64)
        if h[:5] != b'\x7fELF\x02':
            return '', []
        off, size, n = struct.unpack_from('<Q', h, 32)[0], *struct.unpack_from('<HH', h, 54)
        f.seek(off)
        ph, loads, dyn = f.read(n * size), [], None
        for i in range(n):
            t, _, o, v, _, fs, _, _ = struct.unpack_from('<IIQQQQQQ', ph, i * size)
            if t == 1:
                loads.append((v, o, fs))
            elif t == 2:
                dyn = (o, fs)
        if not dyn:
            return '', []
        f.seek(dyn[0])
        d, tab, need, own = f.read(dyn[1]), 0, [], None
        for i in range(0, len(d) - 15, 16):
            t, v = struct.unpack_from('<qQ', d, i)
            if t == 0:
                break
            if t == 1:
                need.append(v)
            elif t == 5:
                tab = v
            elif t == 14:
                own = v
        at = next((tab - v + o for v, o, fs in loads if v <= tab < v + fs), None)
        if at is None:
            return '', []

        def text(x):
            f.seek(at + x)
            return f.read(200).split(b'\0')[0].decode('ascii', 'replace')
        return (text(own) if own is not None else ''), [text(x) for x in need]


def still_needed(gone: set, root: str = '') -> dict[str, list[str]]:
    """Library names that would disappear although a program that stays asks for them."""
    names = {}
    for p in gone:
        if '.so' in os.path.basename(p) and not os.path.islink(root + p):
            try:
                names[elf_names(root + p)[0] or os.path.basename(p)] = p
            except (OSError, struct.error):
                pass
    out = collections.defaultdict(list)
    if not names:
        return out
    for d in PROGRAM_DIRS:
        for p in walk(root, d):
            if p in gone or os.path.islink(root + p) or not ('.so' in p or '/bin' in p or '/sbin' in p or '/libexec' in p):
                continue
            try:
                for n in elf_names(root + p)[1]:
                    if n in names:
                        out[n].append(p)
            except (OSError, struct.error):
                pass
    return out


def plan(rules: list[dict], root: str = '') -> list[dict]:
    """One entry per rule: the files, what they free, and the reason if this rule must not run."""
    cache, own, busy, out = {}, owners(root), in_use() if not root else {}, []
    for r in rules:
        files, stop = pick(r, root, cache), ''
        wrong = sorted({own[p] for p in files if p in own} - set(r['packages'])) if r.get('packages') is not None else []
        used = {p: sorted(busy[p]) for p in files if p in busy}
        if wrong:
            stop = 'belongs to ' + ', '.join(wrong[:5])
        elif used:
            stop = 'in use: ' + '; '.join('%s (%s)' % (p, ','.join(n)) for p, n in sorted(used.items())[:4])
        out.append({'name': r['name'], 'files': files, 'bytes': disk_bytes(files, root), 'stop': stop})
    need = still_needed({p for e in out if not e['stop'] for p in e['files']}, root)
    for e in out:
        mine = {os.path.basename(p) for p in e['files']}
        hit = [f'{n} <- {w[0]}' for n, w in need.items() if n in mine or any(b.startswith(n) for b in mine)]
        if hit and not e['stop']:
            e['stop'] = 'still needed: ' + '; '.join(hit[:4])
    return out


def write_atomic(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.new'
    with open(tmp, 'w', encoding='utf-8') as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def remove(entries: list[dict], rules: list[dict], root: str = '') -> int:
    """Delete what plan() allowed, then the folders that became empty below each rule's own folder."""
    n, bases = 0, {r['name']: {base_of(p) for p in r['patterns']} for r in rules}
    for e in entries:
        if e['stop']:
            continue
        parents = set()
        for p in e['files']:
            try:
                os.unlink(root + p)
                n += 1
            except FileNotFoundError:
                continue
            parents.add(os.path.dirname(p))
        for d in sorted(parents, key=len, reverse=True):
            while d not in bases[e['name']] and any(d.startswith(b + '/') for b in bases[e['name']]):
                try:
                    os.rmdir(root + d)
                except OSError:
                    break
                d = os.path.dirname(d)
    return n


def run(*cmd: str, timeout: int = 300) -> tuple[int, str]:
    r = subprocess.run(cmd, capture_output=True, text=True, errors='replace', timeout=timeout,
                       env={**os.environ, 'DEBIAN_FRONTEND': 'noninteractive', 'LC_ALL': 'C'}, stdin=subprocess.DEVNULL)
    return r.returncode, (r.stdout + r.stderr).strip()


def package_plan(names: list[str]) -> list[str]:
    """What apt would really take away (nothing is changed)."""
    have = [n for n in names if run('dpkg-query', '-W', '-f=${db:Status-Status}', n)[1] == 'installed']
    if not have:
        return []
    code, out = run('apt-get', '-s', 'autoremove', '--purge', *have)
    if code:
        raise SystemExit('apt refuses: ' + out[-400:])
    return sorted(l.split()[1] for l in out.split('\n') if l.startswith(('Purg ', 'Remv ')))


def holding() -> dict[str, set]:
    """Services that still run with files which have been replaced or deleted. Only a restart gives that space back."""
    out = collections.defaultdict(set)
    for pid in filter(str.isdigit, os.listdir('/proc')):
        try:
            with open(f'/proc/{pid}/cgroup') as fh:
                unit = next((x for x in reversed(fh.read().strip().split('/')) if x.endswith('.service')), '')
            with open(f'/proc/{pid}/maps') as fh:
                maps = [l[l.index('/'):] for l in fh.read().split('\n') if '/' in l]
            names = maps + [os.readlink(f'/proc/{pid}/fd/{x}') for x in os.listdir(f'/proc/{pid}/fd')]
        except OSError:
            continue
        gone = {n[:-10] for n in names if n.endswith(' (deleted)') and n.startswith(('/usr/', '/opt/', '/home/'))}
        if unit and gone:
            out[unit] |= gone
    return out


def get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.load(r)


def occupied() -> str:
    """Why this is a bad moment for a restart, or nothing."""
    for f, why in (('intercom-call-active', 'a call'), ('uxplay-mirroring-active', 'mirroring')):
        if os.path.exists('/run/user/1000/' + f):
            return why
    m = get('http://127.0.0.1:8091/api/music/status')
    if m.get('playing') or m.get('sleep_session') or m.get('ambient') or m.get('alarm_ringing'):
        return 'music, sleep sounds or an alarm'
    with urllib.request.urlopen('http://127.0.0.1:8090/events', timeout=5) as r:
        for _ in range(8):
            line = r.readline().decode('utf-8', 'replace')
            if line.startswith('data:'):
                state = (json.loads(line[5:]).get('status') or {}).get('state')
                return '' if state in ('idle', 'sleeping') else 'the assistant is ' + str(state)
    return 'no answer from the assistant'


# The order of sync_device.py. The sound services and the tunnel are not in it and must never be.
RESTART = ('thinksmart-home', 'thinksmart-qqmusic', 'thinksmart-monitor', 'thinksmart-study', 'thinksmart-tutor', 'thinksmart-admin',
           'thinksmart-intercom', 'xiaozhi-hub', 'thinksmart-client', 'thinksmart-kiosk')
PORTS = {'thinksmart-home': 8095, 'thinksmart-qqmusic': 8091, 'thinksmart-monitor': 8092, 'thinksmart-study': 8093, 'thinksmart-tutor': 8096,
         'thinksmart-admin': 8097, 'thinksmart-intercom': 18091, 'xiaozhi-hub': 16688, 'thinksmart-client': 8090}


def restart() -> dict:
    held = holding()
    todo = [u for u in RESTART if u + '.service' in held]
    why = occupied() if todo else ''
    if why:
        raise SystemExit('not now: ' + why)
    for u in todo:
        user = ['runuser', '-u', 'ubuntu', '--', 'env', 'XDG_RUNTIME_DIR=/run/user/1000', 'systemctl', '--user'] if u == 'xiaozhi-hub' else ['systemctl']
        code, out = run(*user, 'restart', u + '.service')
        if code:
            raise SystemExit(f'{u}: {out}')
        end = time.monotonic() + 20
        while u in PORTS and time.monotonic() < end:
            try:
                socket.create_connection(('127.0.0.1', PORTS[u]), timeout=0.5).close()
                break
            except OSError:
                time.sleep(0.3)
    return {'restarted': todo, 'left': {u: len(f) for u, f in holding().items()}}


STANDIN = '/usr/local/lib/aarch64-linux-gnu/libLLVM.so.20.1'
ORIGINAL = '/usr/lib/aarch64-linux-gnu/libLLVM.so.20.1'
KIOSK_ENV = '/etc/systemd/system/thinksmart-kiosk.service.d/slim-driver.conf'
SELF_CHECK = '/run/user/1000/thinksmart-kiosk-home.json'


def driver_found() -> str:
    """The libLLVM a program that starts now would load."""
    for line in run('ldconfig', '-p')[1].split('\n'):
        if line.strip().startswith('libLLVM.so.20.1 '):
            return os.path.realpath(line.split('=> ')[1].strip())
    return ''


def draws_with(**env) -> str:
    code, out = run('env', *(f'{k}={v}' for k, v in env.items()), 'eglinfo', '-B', '-p', 'surfaceless', timeout=60)
    m = re.search(r'OpenGL ES profile renderer: (.*)', out)
    return m.group(1).strip() if m and not code else f'exit {code} {out[-200:]}'


def kiosk_restart() -> str:
    """Nothing when the home page is up again, otherwise what is wrong."""
    t0 = time.time()
    code, out = run('systemctl', 'restart', 'thinksmart-kiosk.service')
    if code:
        return out
    while time.time() < t0 + 90:
        time.sleep(1.5)
        try:
            with open(SELF_CHECK) as fh:
                d = json.load(fh)
            if d.get('status') == 'ok' and d.get('started_ts', 0) >= int(t0):
                return ''
        except (OSError, ValueError):
            pass
    return 'the home page did not come up in 90 s'


def driver_off() -> None:
    for p in (STANDIN, KIOSK_ENV):
        if os.path.exists(p):
            os.unlink(p)
    run('ldconfig')
    run('systemctl', 'daemon-reload')


def driver_on() -> dict:
    why = occupied()
    if why:
        raise SystemExit('not now: ' + why)
    before, t0 = draws_with(), time.time()
    os.chmod(STANDIN + '.new', 0o644)
    os.replace(STANDIN + '.new', STANDIN)
    run('ldconfig')
    write_atomic(KIOSK_ENV, '[Service]\n# libLLVM is a stand-in on this screen (tools/slim_device.py). Should the graphics chip ever fail, Mesa has to draw\n'
                            '# with the software renderer that works without LLVM.\nEnvironment=GALLIUM_DRIVER=softpipe\n')
    run('systemctl', 'daemon-reload')
    after, spare = draws_with(GALLIUM_DRIVER='softpipe'), draws_with(LIBGL_ALWAYS_SOFTWARE=1, GALLIUM_DRIVER='softpipe')
    bad = '' if driver_found() == STANDIN and before == after and before.startswith('FD') and spare == 'softpipe' else f'{driver_found()} / {before} / {after} / {spare}'
    bad = bad or kiosk_restart()
    if not bad:
        said = run('journalctl', '-q', '--since', f'@{int(t0)}', '--no-pager', '-o', 'cat', '-g', 'stand-in libLLVM')[1]
        users = {n for p, names in in_use().items() if p == STANDIN for n in names}
        bad = said[-300:] if said else '' if 'weston' in users else 'weston does not use it'
    if bad:
        driver_off()
        raise SystemExit(f'taken back: {bad}; the page after that: {kiosk_restart() or "fine"}')
    return {'draws': after, 'spare': spare, 'users': sorted(users), 'original_users': sorted(in_use().get(ORIGINAL, ()))}


def driver_done() -> dict:
    users = sorted(in_use().get(ORIGINAL, ()))
    if driver_found() != STANDIN or users:
        raise SystemExit('restart first: ' + ', '.join(users) if users else 'the stand-in is not in use')
    write_atomic('/etc/dpkg/dpkg.cfg.d/thinksmart-slim-driver', CFG['exclude'])
    freed = 0 if os.path.islink(ORIGINAL) else disk_bytes([ORIGINAL])
    if os.path.lexists(ORIGINAL):
        os.unlink(ORIGINAL)
    os.symlink(STANDIN, ORIGINAL)          # found even when the loader's index (/etc/ld.so.cache) is missing one day
    run('ldconfig')
    return {'freed': freed, 'hold': run('apt-mark', 'hold', 'libllvm20')[1], 'draws': draws_with(GALLIUM_DRIVER='softpipe'), 'found': driver_found()}


def main() -> None:
    sys.stdout.reconfigure(encoding='utf-8')
    os.nice(10)
    res, rules, act = {}, CFG.get('rules', []), CFG['action']
    if act in ('restart', 'driver_on', 'driver_done'):
        res = globals()[act]()
    if act in ('show', 'apply'):
        res['packages'] = package_plan(CFG['packages']) if CFG.get('packages') else []
        extra = sorted(set(res['packages']) - set(CFG.get('packages_expected', [])))
        if extra:
            raise SystemExit('apt would also remove: ' + ', '.join(extra))
        res['package_bytes'] = sum(int(x) * 1024 for x in run('dpkg-query', '-W', '-f=${Installed-Size}\n', *res['packages'])[1].split()) if res['packages'] else 0
        entries = plan(rules)
        res['entries'] = [{k: (v if k != 'files' or CFG.get('list') else len(v)) for k, v in e.items()} for e in entries]
    if act == 'apply':
        st0 = os.statvfs('/')
        if CFG.get('exclude'):
            write_atomic('/etc/dpkg/dpkg.cfg.d/thinksmart-slim', CFG['exclude'])
        if res['packages']:
            code, out = run('apt-get', '-y', '-o', 'Dpkg::Use-Pty=0', 'autoremove', '--purge', *[n for n in CFG['packages'] if n in res['packages']])
            if code:
                raise SystemExit('apt failed: ' + out[-600:])
        entries = plan(rules)
        res['removed'] = remove(entries, rules)
        res['after'] = [run(*c)[1][-200:] for c in CFG.get('after', [])]
        st1 = os.statvfs('/')
        res['freed'] = (st1.f_bfree - st0.f_bfree) * st1.f_frsize
    st = os.statvfs('/')
    res['free'] = st.f_bavail * st.f_frsize
    print(json.dumps(res, ensure_ascii=False))


if CFG:
    main()
