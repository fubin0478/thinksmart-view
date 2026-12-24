"""Privileged-side Muse Ops Gateway: allowlisted SSH, LAN HTTP/Webhook proxy, audit log, and camera/diag helpers.

Configuration and SSH private keys live under `/home/ubuntu/.config/thinksmart-client/`
(mode 0600 / 0700, owned by `ubuntu:ubuntu`) so both `thinksmart-client` (running as `ubuntu`)
and `thinksmart-admin` (running as `root`) can access them while the sandboxed `musegadget`
account has zero read access to any key, auth header, or LAN target.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import io
import ipaddress
import json
import math
import os
from pathlib import Path
import posixpath
import pwd
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
from urllib.parse import unquote, urlencode, urlsplit
import weakref

OPS_FILE_ENV = 'THINKSMART_MUSE_OPS_FILE'
OPS_KEYS_DIR_ENV = 'THINKSMART_MUSE_OPS_KEYS_DIR'
OPS_AUDIT_FILE_ENV = 'THINKSMART_MUSE_OPS_AUDIT_FILE'

DEFAULT_OPS_PATH = '/home/ubuntu/.config/thinksmart-client/muse_ops.json'
DEFAULT_KEYS_DIR = '/home/ubuntu/.config/thinksmart-client/muse_ops_keys'
DEFAULT_AUDIT_PATH = '/home/ubuntu/.config/thinksmart-client/muse_ops_audit.jsonl'
DEFAULT_SNAPS_DIR = '/var/lib/thinksmart-muse/snaps'

MAX_SSH_HOSTS = 16
MAX_LAN_RULES = 24
MAX_SCRIPTS_PER_HOST = 16
MAX_CONTAINERS_PER_HOST = 32
MAX_AUDIT_LINES = 100
MAX_SSH_OUTPUT_BYTES = 12288
MAX_LAN_RESP_BYTES = 16384
MAX_LAN_BODY_BYTES = 32768
MAX_SNAPS_KEEP = 10
MAX_CLIPS_KEEP = 3
MAX_MIC_CLIPS_KEEP = 5
# Muse cuts an answer at 96 KB and then cannot read any of it, so what is put inside one stays below this.
MAX_INLINE_BYTES = 66_000
# longest side, quality, and the room below which that size is not worth a try
_INLINE_SIZES = ((800, 72, 30_000), (640, 70, 18_000), (480, 62, 9_000), (360, 55, 0), (280, 55, 0))

_SLUG_RE = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9._-]{0,31}$')
_HOST_RE = re.compile(r'^[a-zA-Z0-9._:\-\[\]]{1,128}$')
_USER_RE = re.compile(r'^[a-zA-Z0-9._-]{1,32}$')
_CONTAINER_RE = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$')
_HEADER_NAME_RE = re.compile(r'^[A-Za-z0-9-]{1,48}$')
_CTRL_RE = re.compile(r'[\x00-\x1f\x7f]')
_SHELL_META_RE = re.compile(r'[;&|`$><\r\n\\(){}*?~\x00]')
_ALLOWED_LAN_METHODS = frozenset({'GET', 'POST', 'PUT', 'PATCH', 'DELETE'})
_LAN_FORBIDDEN_REQ_HEADERS = frozenset({
    'host', 'authorization', 'proxy-authorization', 'cookie',
    'x-forwarded-for', 'x-forwarded-host', 'x-forwarded-proto', 'x-real-ip', 'x-ts-wan',
    'x-ts-internal', 'x-ts-peer', 'x-ts-proxy-secret', 'x-intercom-msg',
    'origin', 'referer', 'forwarded',
    'transfer-encoding', 'content-length', 'connection', 'upgrade', 'te',
})
_RO_SENSITIVE_PATH_RE = re.compile(
    r'(?i)(?:/etc/(?:shadow|gshadow|sudoers|mihomo|ssl/private|thinksmart-|wireguard|wpa_supplicant|NetworkManager/system-connections|mysql/debian\.cnf)|'
    r'/etc/ssh/ssh_host_.*_key|'
    r'(?:^|/)\.ssh(?:/|$)|id_(?:rsa|ed25519|ecdsa|dsa)|authorized_keys|'
    r'/var/lib/musegadget(?:/|$)|muse_ops|auth\.json|wan_access\.json|proxy\.conf|'
    r'ed25519-private|\.config\.yaml|sessions?\.json|'
    r'/proc/(?:\d+|self|thread-self)(?:/task/\d+)?/(?:environ|mem|maps|root|cmdline)|/proc/kcore|'
    r'(?:^|/)\.(?:env(?:\.|$)|netrc$|pgpass$|my\.cnf$|bash_history$|zsh_history$)|'
    r'(?:^|/)\.(?:aws|kube|docker)(?:/|$)|\.(?:pem|key)$)'
)
_RO_SENSITIVE_PARENT_DIRS = frozenset({
    '/etc', '/etc/mihomo', '/etc/ssh', '/etc/ssl', '/etc/ssl/private', '/etc/sudoers.d',
    '/etc/wireguard', '/etc/wpa_supplicant', '/etc/NetworkManager',
    '/root', '/var/lib/musegadget', '/var/lib/thinksmart-admin',
    '/home/ubuntu/.xiaozhi', '/home/ubuntu/.config',
})
_LAN_FORBIDDEN_AUTH_HEADER_NAMES = frozenset({
    'host', 'content-length', 'transfer-encoding', 'connection', 'keep-alive', 'upgrade', 'te', 'trailer',
    'proxy-connection', 'proxy-authorization', 'forwarded', 'x-forwarded-for', 'x-forwarded-host', 'x-real-ip',
})
_SAFE_RO_HOSTNAME_FLAGS = frozenset({
    '-f', '-s', '-i', '-I', '-d', '-A',
    '--fqdn', '--short', '--ip-address', '--all-ip-addresses', '--domain', '--all-fqdns',
})
_SAFE_RO_SMARTCTL_FLAGS = frozenset({
    '-H', '-A', '-i', '-a', '-x', '-j', '-d', '-n', '-l',
    '--health', '--attributes', '--info', '--all', '--xall', '--scan', '--json',
    '--device', '--nocheck', '--log',
})
_SAFE_RO_SMARTCTL_SHORT_CHARS = frozenset('HAiaxj')
_SAFE_RO_SMARTCTL_LOGS = frozenset({
    'error', 'selftest', 'xerror', 'xselftest', 'directory', 'background',
    'scttempsts', 'scttemphist', 'devstat', 'ssd', 'sataphy', 'sasphy', 'farm',
})
_SAFE_RO_MDADM_FLAGS = frozenset({'-D', '--detail', '-b', '--brief', '-s', '--scan', '-Y', '--export'})
_SAFE_RO_SS_LONG_FLAGS = frozenset({
    '--numeric', '--listening', '--all', '--tcp', '--udp', '--unix', '--processes',
    '--summary', '--ipv4', '--ipv6', '--no-header', '--extended', '--info', '--memory',
    '--state', '--resolve', '--wide',
})
_SAFE_RO_SS_SHORT_CHARS = frozenset('nlatupxsm46HeimoO')
_SAFE_RO_SENSORS_FLAGS = frozenset({'-u', '-j', '-f', '-A', '--fahrenheit', '--no-adapter', '--bus-list', '--version'})
_SAFE_RO_BTRFS_STATS_FLAGS = frozenset({'-c', '--check', '-T', '--tabular'})
_SAFE_RO_JOURNALCTL_LONG_FLAGS = frozenset({
    '--lines', '--unit', '--user-unit', '--priority', '--since', '--until', '--boot',
    '--dmesg', '--reverse', '--output', '--no-pager', '--no-hostname', '--disk-usage',
    '--list-boots', '--catalog', '--pager-end', '--grep', '--quiet', '--utc',
    '--user', '--system', '--identifier', '--case-sensitive', '--full', '--no-tail',
})
_SAFE_RO_JOURNALCTL_SHORT_CHARS = frozenset('nupSUbkrxegqtlo')
_SAFE_RO_SYSTEMCTL_LONG_FLAGS = frozenset({
    '--no-pager', '--full', '--lines', '--property', '--type', '--state', '--all',
    '--plain', '--no-legend', '--failed', '--user', '--system', '--value', '--quiet',
})
_SAFE_RO_SYSTEMCTL_SHORT_CHARS = frozenset('lnptasq')
_SAFE_RO_SYSTEMCTL_SHOW_PROPS = frozenset({
    'ActiveState', 'SubState', 'LoadState', 'UnitFileState', 'MainPID', 'ExecMainPID',
    'ExecMainStatus', 'NRestarts', 'MemoryCurrent', 'MemoryPeak', 'TasksCurrent',
    'CPUUsageNSec', 'ActiveEnterTimestamp', 'InactiveEnterTimestamp', 'Result', 'Description',
})
_SAFE_RO_GREP_LONG_FLAGS = frozenset({
    '--ignore-case', '--invert-match', '--line-number', '--count', '--only-matching',
    '--extended-regexp', '--fixed-strings', '--word-regexp', '--line-regexp',
    '--max-count', '--after-context', '--before-context', '--context', '--color',
    '--with-filename', '--no-filename', '--quiet', '--silent', '--no-messages',
    '--files-with-matches', '--files-without-match', '--regexp',
})
_SAFE_RO_GREP_SHORT_CHARS = frozenset('ivnclHoqswxEFGPABCmeL')
_SAFE_RO_TAIL_LONG_FLAGS = frozenset({'--lines', '--bytes', '--quiet', '--silent', '--verbose'})
_SAFE_RO_TAIL_SHORT_CHARS = frozenset('ncqv')
_SAFE_RO_WC_LONG_FLAGS = frozenset({'--bytes', '--chars', '--lines', '--words', '--max-line-length'})
_SAFE_RO_WC_SHORT_CHARS = frozenset('cmlwL')
_SAFE_RO_DU_LONG_FLAGS = frozenset({
    '--all', '--apparent-size', '--block-size', '--bytes', '--summarize', '--human-readable',
    '--inodes', '--max-depth', '--one-file-system', '--separate-dirs', '--total', '--threshold',
})
_SAFE_RO_DU_SHORT_CHARS = frozenset('abBchkmxSsd')
_SAFE_RO_PING_FLAGS = frozenset({'-c', '-i', '-s', '-W', '-w', '-4', '-6', '-n', '-q', '-I'})
_SAFE_RO_PATH_INSPECTORS = frozenset({'cat', 'head', 'tail', 'grep', 'wc', 'du', 'stat', 'ls', 'sensors'})
_SAFE_RO_DEV_BLOCKED = frozenset({'cat', 'head', 'tail', 'grep', 'wc', 'du'})
_RESTART_SERVICE_PLUGIN: dict[str, str] = {
    'thinksmart-qqmusic': 'qqmusic',
    'thinksmart-study': 'study',
    'thinksmart-intercom': 'intercom',
}

# Safe service restart allowlist for device self-remediation.
# STRICTLY excludes audio pipeline & remote tunnel services (thinksmart-mic, pipewire*,
# wireplumber, tas5782m-preinit, thinksmart-intercom-tunnel*).
SAFE_RESTART_SERVICES: dict[str, tuple[str, str]] = {
    'thinksmart-home': ('system', 'thinksmart-home.service'),
    'thinksmart-qqmusic': ('system', 'thinksmart-qqmusic.service'),
    'thinksmart-study': ('system', 'thinksmart-study.service'),
    'thinksmart-intercom': ('system', 'thinksmart-intercom.service'),
    'xiaozhi-hub': ('user', 'xiaozhi-hub.service'),
    'idle-blanker': ('user', 'idle-blanker.service'),
}

# Read-only SSH base commands allowed when `allow_custom_ro=True` (no shell metacharacters).
_SAFE_RO_SIMPLE = frozenset({
    'uptime', 'uname', 'hostname', 'whoami', 'id', 'w', 'who', 'free', 'df', 'du',
    'lsblk', 'lscpu', 'lsmem', 'sensors', 'nproc', 'vmstat', 'iostat', 'ps', 'ls', 'stat',
    'wc', 'cat', 'head', 'tail', 'grep', 'ss', 'netstat', 'ping', 'smartctl', 'zpool',
    'zfs', 'btrfs', 'mdadm', 'journalctl', 'findmnt',
})
_SAFE_RO_FILE_READERS = frozenset({'cat', 'head', 'tail', 'grep'})
_SAFE_RO_SUBCMDS: dict[str, frozenset[str]] = {
    'docker': frozenset({'ps', 'stats', 'logs', 'inspect', 'images', 'info', 'version', 'network', 'volume', 'top'}),
    'systemctl': frozenset({'status', 'is-active', 'is-failed', 'list-units', 'show'}),
    'smartctl': frozenset({'-H', '-A', '-i', '-a', '-x', '-j', '--health', '--attributes', '--info', '--all', '--xall', '--scan', '--json'}),
    'zpool': frozenset({'status', 'list', 'iostat'}),
    'zfs': frozenset({'list'}),
    'btrfs': frozenset({'filesystem', 'device', 'subvolume', 'scrub'}),
    'mdadm': frozenset({'--detail', '-D'}),
    'ip': frozenset({'addr', 'a', 'route', 'r', 'link', 'neigh', 'n'}),
}
_SAFE_RO_3RD_SUBCMDS: dict[tuple[str, str], frozenset[str]] = {
    ('docker', 'network'): frozenset({'ls', 'list', 'inspect'}),
    ('docker', 'volume'): frozenset({'ls', 'list', 'inspect'}),
    ('btrfs', 'filesystem'): frozenset({'df', 'show', 'usage'}),
    ('btrfs', 'device'): frozenset({'stats', 'usage'}),
    ('btrfs', 'subvolume'): frozenset({'list', 'show'}),
    ('btrfs', 'scrub'): frozenset({'status'}),
}
_SAFE_RO_IP_VERBS = frozenset({'show', 'list', 'ls', 'get'})
_FORBIDDEN_CATASTROPHIC_RE = re.compile(
    r'(?i)(?:'
    r'\brm\s+(?:-[^\n]*(?:r[^\n]*f|f[^\n]*r)|(?:--recursive|--force|-[rf])(?:\s+(?:--recursive|--force|-[rf]))+)[^\n]*(?:\s+/(?:\s|$|\*|\.|/)|\s+~(?:\s|$))'
    r'|\b(?:mkfs(?:\.[a-z0-9]+)?|mke2fs|mkswap|sfdisk|blkdiscard|wipefs|shred|fdisk|parted|sgdisk)\b'
    r'|\bdd\b[^\n]*\bof=/dev/'
    r'|/proc/sysrq-trigger'
    r'|:\s*\(\s*\)\s*\{'
    r'|\b(?:poweroff|halt|reboot|init\s+[06]|telinit\s+[06]|shutdown)\b'
    r')'
)
_SECRET_REDACT_RE = re.compile(
    r'(?i)(["\']?(?:authorization|token|access_token|refresh_token|sdk_token|password|passwd|secret|api[_-]?key|cookie|auth_header_value)["\']?\s*[:=]\s*["\']?(?:(?:Bearer|Basic)\s+)?|\b(?:Bearer|Basic)\s+)([^\s,\'";}\]]+)'
)
_PEM_REDACT_RE = re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)')
_PEM_ORPHAN_END_RE = re.compile(r'[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----')
_DOCKER_ENV_REDACT_RE = re.compile(r'"Env"\s*:\s*\[[\s\S]*?(?:\]|$)')
_URL_CRED_REDACT_RE = re.compile(r'((?:https?|wss?)://)[^/\s@]+@')
_MGST_REDACT_RE = re.compile(r'\bmgst_[A-Za-z0-9_-]{8,}')

_LOCK = threading.Lock()
_AUDIT_LOCK = threading.Lock()
_CLIP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _get_clip_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _CLIP_LOCKS.get(loop)
    if lk is None:
        lk = asyncio.Lock()
        _CLIP_LOCKS[loop] = lk
    return lk


def _allow_env_override() -> bool:
    if os.environ.get('SUDO_UID') or os.environ.get('SUDO_USER'):
        return False
    if os.geteuid() == 0 and os.environ.get('INVOCATION_ID'):
        return False
    return True


def _safe_num(val: object, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        n = float(val)
    except (TypeError, ValueError):
        return default
    return n if math.isfinite(n) else default


def _safe_int(val: object, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        fv = float(val)
        return int(fv) if math.isfinite(fv) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_bool(val: object, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ('1', 'true', 'yes', 'on'):
            return True
        if s in ('0', 'false', 'no', 'off', ''):
            return False
    return default


def _safe_rot_deg(val: object) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        fv = float(val)
        return int(fv) % 360 if math.isfinite(fv) else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def ops_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    if _allow_env_override():
        raw = (os.environ.get(OPS_FILE_ENV) or '').strip()
        if raw:
            return Path(raw)
    return Path(DEFAULT_OPS_PATH)


def keys_dir(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    if _allow_env_override():
        raw = (os.environ.get(OPS_KEYS_DIR_ENV) or '').strip()
        if raw:
            return Path(raw)
    return Path(DEFAULT_KEYS_DIR)


def audit_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    if _allow_env_override():
        raw = (os.environ.get(OPS_AUDIT_FILE_ENV) or '').strip()
        if raw:
            return Path(raw)
    return Path(DEFAULT_AUDIT_PATH)


def _chown_ubuntu_if_root(p: Path) -> None:
    """When admin (root) writes under /home/ubuntu/, keep ownership ubuntu:ubuntu so thinksmart-client can read."""
    if os.geteuid() != 0:
        return
    try:
        sp = str(p)
        if not sp.startswith('/home/ubuntu/'):
            return
        pw = pwd.getpwnam('ubuntu')
        try:
            os.chown(p, pw.pw_uid, pw.pw_gid, follow_symlinks=False)
        except (NotImplementedError, TypeError):
            if not p.is_symlink():
                os.chown(p, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass


def redact_secrets(text: str) -> str:
    s = str(text or '')
    s = _PEM_REDACT_RE.sub('[REDACTED PRIVATE KEY]', s)
    if 'PRIVATE KEY-----' in s:
        s = _PEM_ORPHAN_END_RE.sub('[REDACTED PRIVATE KEY]', s)
    s = _DOCKER_ENV_REDACT_RE.sub('"Env": ["[REDACTED]"]', s)
    s = _URL_CRED_REDACT_RE.sub(r'\1***@', s)
    s = _MGST_REDACT_RE.sub('mgst_***', s)
    return _SECRET_REDACT_RE.sub(r'\1***', s)


def _is_blocked_lan_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    check_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            check_ips.append(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            check_ips.append(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            t_srv, t_cli = ip_obj.teredo
            check_ips.append(t_srv)
            check_ips.append(t_cli)
        # NAT64 well-known prefix 64:ff9b::/96 embeds IPv4 in low 32 bits
        if ip_obj in ipaddress.IPv6Network('64:ff9b::/96'):
            check_ips.append(ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF))
    v4_zero_net = ipaddress.IPv4Network('0.0.0.0/8')
    return any(
        ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved
        or (isinstance(ip, ipaddress.IPv4Address) and ip in v4_zero_net)
        for ip in check_ips
    )


def _parse_any_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    h = host.strip().strip('[]')
    if not h:
        return None
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        pass
    # Catch shorthand / decimal / octal / hex IPv4 literals accepted by getaddrinfo/inet_aton (e.g. 127.1, 2130706433, 0x7f000001)
    if re.fullmatch(r'[0-9a-fA-FxX.]+', h):
        try:
            packed = socket.inet_aton(h)
            return ipaddress.IPv4Address(packed)
        except OSError:
            pass
    return None


def _default_ops() -> dict[str, object]:
    return {'version': 1, 'ssh_hosts': [], 'lan_rules': []}


def _clean_slug(raw: object, fallback_prefix: str = 'item') -> str:
    s = re.sub(r'[^a-zA-Z0-9._-]+', '-', str(raw or '').strip()).strip('-._')[:32]
    if s and _SLUG_RE.match(s):
        return s
    return f'{fallback_prefix}-{int(time.time()) % 100000}'


def _normalize_ssh_host(raw: object, *, strict: bool = False) -> dict[str, object] | None:
    if not isinstance(raw, dict):
        if strict:
            raise ValueError('SSH 主机项必须是对象')
        return None
    host = str(raw.get('host') or '').strip()
    if not host or not _HOST_RE.match(host) or host.startswith('-'):
        if strict:
            raise ValueError(f'SSH 主机地址无效: {host!r}')
        return None
    user = str(raw.get('user') or 'root').strip()
    if not user or not _USER_RE.match(user) or user.startswith('-'):
        if strict:
            raise ValueError(f'SSH 用户名无效: {user!r}')
        return None
    raw_port = raw.get('port', 22)
    if isinstance(raw_port, bool):
        if strict:
            raise ValueError('SSH 端口必须是 1~65535 的整数')
        raw_port = 22
    try:
        fv_p = float(raw_port)
        if not math.isfinite(fv_p):
            raise ValueError('non-finite')
        port = int(fv_p)
    except (TypeError, ValueError, OverflowError):
        if strict:
            raise ValueError('SSH 端口必须是 1~65535 的整数')
        port = 22
    if not (1 <= port <= 65535):
        if strict:
            raise ValueError('SSH 端口必须在 1 到 65535 之间')
        port = 22

    hid = str(raw.get('id') or '').strip()
    if hid and not _SLUG_RE.match(hid):
        if strict:
            raise ValueError(f'主机 ID 格式无效（仅字母数字._-）: {hid!r}')
        hid = _clean_slug(hid, 'ssh')
    if not hid:
        hid = _clean_slug(raw.get('name') or host, 'ssh')

    name = re.sub(r'\s+', ' ', str(raw.get('name') or hid)).strip()[:40] or hid
    auth_mode = str(raw.get('auth_mode') or 'default_key').strip().lower()
    if auth_mode not in ('default_key', 'custom_key'):
        auth_mode = 'default_key'

    containers: list[str] = []
    raw_c = raw.get('allowed_containers')
    if isinstance(raw_c, str):
        raw_c = [x.strip() for x in re.split(r'[,，\s]+', raw_c) if x.strip()]
    if isinstance(raw_c, list):
        seen_c: set[str] = set()
        for item in raw_c:
            cs = str(item or '').strip()
            if cs and _CONTAINER_RE.match(cs) and cs not in seen_c:
                seen_c.add(cs)
                containers.append(cs)
                if len(containers) >= MAX_CONTAINERS_PER_HOST:
                    break

    scripts: list[dict[str, str]] = []
    raw_s = raw.get('allowed_scripts')
    if isinstance(raw_s, list):
        seen_s: set[str] = set()
        for item in raw_s:
            if not isinstance(item, dict):
                continue
            sn = _clean_slug(item.get('name') or item.get('label'), 'job')
            cmd = str(item.get('cmd') or '').strip()[:300]
            if not cmd or _CTRL_RE.search(cmd) or sn in seen_s:
                continue
            seen_s.add(sn)
            lbl = re.sub(r'\s+', ' ', str(item.get('label') or sn)).strip()[:32] or sn
            scripts.append({'name': sn, 'label': lbl, 'cmd': cmd})
            if len(scripts) >= MAX_SCRIPTS_PER_HOST:
                break

    return {
        'id': hid,
        'name': name,
        'host': host,
        'port': port,
        'user': user,
        'auth_mode': auth_mode,
        'enabled': bool(raw.get('enabled', True)),
        'allow_custom_ro': bool(raw.get('allow_custom_ro', True)),
        'allow_write': bool(raw.get('allow_write', False)),
        'allow_free_exec': bool(raw.get('allow_free_exec', False)),
        'allowed_containers': containers,
        'allowed_scripts': scripts,
    }


def _normalize_lan_rule(raw: object, *, strict: bool = False) -> dict[str, object] | None:
    if not isinstance(raw, dict):
        if strict:
            raise ValueError('局域网规则必须是对象')
        return None
    raw_url = str(raw.get('base_url') or '').strip().rstrip('/')
    if not raw_url or _CTRL_RE.search(raw_url):
        if strict:
            raise ValueError('请填写有效的局域网 Base URL（如 http://192.168.50.10:8123）')
        return None
    try:
        pu = urlsplit(raw_url)
        pu_port = pu.port
    except ValueError:
        if strict:
            raise ValueError(f'Base URL 格式无效: {raw_url!r}')
        return None
    if (pu.scheme or '').lower() not in ('http', 'https') or not pu.hostname:
        if strict:
            raise ValueError('Base URL 必须以 http:// 或 https:// 开头并包含主机地址')
        return None
    if pu_port is not None and not (1 <= pu_port <= 65535):
        if strict:
            raise ValueError('Base URL 端口必须在 1 到 65535 之间')
        return None
    if '%' in pu.hostname:
        if strict:
            raise ValueError('Base URL 主机地址不允许包含作用域标识符 (%)')
        return None
    if pu.username is not None or pu.password is not None:
        if strict:
            raise ValueError('请不要把账号密码写在 URL 中，请使用鉴权请求头字段')
        return None
    if pu.query or pu.fragment:
        if strict:
            raise ValueError('Base URL 不应包含查询参数或锚点')
        return None
    if pu.path:
        dec_bp = unquote(pu.path)
        if '..' in pu.path or '..' in dec_bp or '\\' in dec_bp or re.search(r'%2[eEfF]|%5[cC]|%00', pu.path):
            if strict:
                raise ValueError('Base URL 路径包含非法穿越字符')
            return None
    # Prevent proxying into loopback internal control plane (127.0.0.0/8 / ::1 / localhost / *.localhost / shorthand IPv4)
    hn_low = pu.hostname.lower()
    hn_nodot = hn_low.rstrip('.')
    if hn_nodot in ('localhost', 'ip6-localhost', 'ip6-loopback') or hn_nodot.endswith('.localhost'):
        if strict:
            raise ValueError('局域网白名单不允许指向本机 loopback 地址')
        return None
    ip_obj = _parse_any_ip_literal(hn_nodot)
    if ip_obj is not None:
        if _is_blocked_lan_ip(ip_obj):
            if strict:
                raise ValueError('局域网白名单不允许指向 loopback / 链路本地 / 保留 / 多播地址')
            return None

    rid = str(raw.get('id') or '').strip()
    if rid and not _SLUG_RE.match(rid):
        if strict:
            raise ValueError(f'规则 ID 格式无效: {rid!r}')
        rid = _clean_slug(rid, 'lan')
    if not rid:
        rid = _clean_slug(raw.get('name') or pu.hostname, 'lan')
    name = re.sub(r'\s+', ' ', str(raw.get('name') or rid)).strip()[:40] or rid

    raw_m = raw.get('allowed_methods')
    if isinstance(raw_m, str):
        raw_m = [x.strip().upper() for x in re.split(r'[,，\s]+', raw_m) if x.strip()]
    methods: list[str] = []
    if isinstance(raw_m, list):
        for m in raw_m:
            ms = str(m or '').strip().upper()
            if ms in _ALLOWED_LAN_METHODS and ms not in methods:
                methods.append(ms)
    if not methods:
        methods = ['GET']

    raw_p = raw.get('allowed_paths')
    if isinstance(raw_p, str):
        raw_p = [x.strip() for x in re.split(r'[,，\n]+', raw_p) if x.strip()]
    paths: list[str] = []
    if isinstance(raw_p, list):
        for p in raw_p:
            ps = str(p or '').strip()
            if not ps or _CTRL_RE.search(ps) or '..' in ps:
                continue
            if not ps.startswith('/'):
                ps = '/' + ps
            if ps not in paths:
                paths.append(ps[:120])
                if len(paths) >= 16:
                    break
    if not paths:
        paths = ['/']

    auth_name = str(raw.get('auth_header_name') or '').strip()
    auth_val = str(raw.get('auth_header_value') or '').strip()
    if auth_name and (not _HEADER_NAME_RE.match(auth_name) or auth_name.lower() in _LAN_FORBIDDEN_AUTH_HEADER_NAMES):
        if strict:
            raise ValueError(f'鉴权请求头名称无效或不允许使用传输层请求头: {auth_name!r}')
        auth_name = ''
    if _CTRL_RE.search(auth_val):
        if strict:
            raise ValueError('鉴权请求头值包含非法控制字符')
        auth_val = ''
    if not auth_val:
        auth_name = ''
    elif not auth_name:
        auth_name = 'Authorization'

    return {
        'id': rid,
        'name': name,
        'base_url': raw_url,
        'enabled': bool(raw.get('enabled', True)),
        'allowed_methods': methods,
        'allowed_paths': paths,
        'auth_header_name': auth_name,
        'auth_header_value': auth_val[:512],
    }


def normalize_ops(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        return _default_ops()
    hosts: list[dict[str, object]] = []
    seen_h: set[str] = set()
    for item in (raw.get('ssh_hosts') or []):
        h = _normalize_ssh_host(item, strict=False)
        if h and h['id'] not in seen_h:
            seen_h.add(str(h['id']))
            hosts.append(h)
            if len(hosts) >= MAX_SSH_HOSTS:
                break
    rules: list[dict[str, object]] = []
    seen_r: set[str] = set()
    for item in (raw.get('lan_rules') or []):
        r = _normalize_lan_rule(item, strict=False)
        if r and r['id'] not in seen_r:
            seen_r.add(str(r['id']))
            rules.append(r)
            if len(rules) >= MAX_LAN_RULES:
                break
    return {'version': 1, 'ssh_hosts': hosts, 'lan_rules': rules}


def _read_ops_unlocked(p: Path) -> tuple[dict[str, object], str]:
    try:
        if os.path.islink(p.parent) or os.path.islink(p):
            return _default_ops(), 'unreadable'
        fd = os.open(p, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 262144:
                return _default_ops(), 'unreadable'
            with os.fdopen(fd, 'r', encoding='utf-8') as rf:
                fd = -1
                raw = json.loads(rf.read())
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
        if not isinstance(raw, dict):
            return _default_ops(), 'corrupt'
        return normalize_ops(raw), 'ok'
    except FileNotFoundError:
        return _default_ops(), 'missing'
    except ValueError:
        return _default_ops(), 'corrupt'
    except OSError:
        return _default_ops(), 'unreadable'


def load_ops(path: str | Path | None = None) -> dict[str, object]:
    data, _state = _read_ops_unlocked(ops_path(path))
    return data


def _save_ops_unlocked(clean: dict[str, object], p: Path, parent: Path) -> None:
    payload = json.dumps(clean, ensure_ascii=False, indent=2) + '\n'
    fd, tmp_name = tempfile.mkstemp(dir=str(parent), prefix='.muse_ops.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as tf:
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        os.chmod(tmp_name, 0o600)
        _chown_ubuntu_if_root(Path(tmp_name))
        os.replace(tmp_name, p)
        _chown_ubuntu_if_root(p)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _mutate_ops(mutator, path: str | Path | None = None):
    p = ops_path(path)
    parent = p.parent
    if os.path.islink(parent) or os.path.islink(p):
        raise OSError(f'拒绝写入符号链接路径: {p}')
    parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    _chown_ubuntu_if_root(parent)
    lock_p = parent / '.muse_ops.lock'
    if os.path.islink(lock_p):
        raise OSError(f'拒绝使用符号链接锁文件: {lock_p}')
    o_nf = getattr(os, 'O_NOFOLLOW', 0)

    with _LOCK:
        lfd = os.open(lock_p, os.O_CREAT | os.O_RDWR | o_nf, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(lfd).st_mode):
                raise OSError(f'锁文件类型异常: {lock_p}')
            _chown_ubuntu_if_root(lock_p)
            fcntl.flock(lfd, fcntl.LOCK_EX)
            cur, cur_state = _read_ops_unlocked(p)
            if cur_state in ('corrupt', 'unreadable'):
                raise OSError(f'现有运维白名单配置损坏或不可读，拒绝静默覆盖: {p}')
            res, changed = mutator(cur)
            if changed:
                clean = normalize_ops(cur)
                _save_ops_unlocked(clean, p, parent)
            return res
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(lfd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(lfd)


def save_ops(data: dict[str, object], path: str | Path | None = None) -> dict[str, object]:
    clean = normalize_ops(data)

    def _replace(cur: dict[str, object]):
        cur.clear()
        cur.update(clean)
        return clean, True

    return _mutate_ops(_replace, path=path)


def _ensure_keys_dir(kdir: Path) -> Path:
    if os.path.islink(kdir):
        raise OSError(f'拒绝使用符号链接密钥目录: {kdir}')
    kdir.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    _chown_ubuntu_if_root(kdir.parent)
    kdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(kdir, 0o700)
    _chown_ubuntu_if_root(kdir)
    return kdir


def _read_regular_text(p: Path, max_bytes: int = 16384) -> str | None:
    try:
        if os.path.islink(p.parent) or os.path.islink(p):
            return None
        fd = os.open(p, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                return None
            with os.fdopen(fd, 'r', encoding='utf-8', errors='replace') as rf:
                fd = -1
                return rf.read()
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
    except OSError:
        return None


def ensure_default_ssh_key(kdir: str | Path | None = None, *, create: bool = True, rotate: bool = False) -> dict[str, object]:
    kd = keys_dir(kdir)
    priv = kd / 'default_ed25519'
    pub = kd / 'default_ed25519.pub'
    if not create and not rotate:
        if os.path.islink(kd) or os.path.islink(priv) or os.path.islink(pub):
            return {'exists': False, 'public_key': ''}
        if not priv.is_file() or not pub.is_file():
            return {'exists': False, 'public_key': ''}
        pub_txt = (_read_regular_text(pub, max_bytes=4096) or '').strip()
        if not pub_txt:
            return {'exists': False, 'public_key': ''}
        return {'exists': True, 'public_key': pub_txt, 'key_path': str(priv)}

    kd = _ensure_keys_dir(kd)
    if os.path.islink(priv) or os.path.islink(pub):
        raise OSError('拒绝覆盖符号链接 SSH 密钥文件')
    lock_p = kd / '.keygen.lock'
    if os.path.islink(lock_p):
        raise OSError(f'拒绝使用符号链接锁文件: {lock_p}')
    o_nf = getattr(os, 'O_NOFOLLOW', 0)
    with _LOCK:
        lfd = os.open(lock_p, os.O_CREAT | os.O_RDWR | o_nf, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(lfd).st_mode):
                raise OSError(f'锁文件类型异常: {lock_p}')
            _chown_ubuntu_if_root(lock_p)
            fcntl.flock(lfd, fcntl.LOCK_EX)
            if rotate or not priv.is_file() or not pub.is_file():
                keygen = shutil.which('ssh-keygen') or '/usr/bin/ssh-keygen'
                if not os.path.isfile(keygen):
                    raise RuntimeError('系统未安装 ssh-keygen，无法生成 SSH 密钥')
                with tempfile.TemporaryDirectory(dir=str(kd), prefix='.keygen_') as ktd:
                    tmp_priv = Path(ktd) / 'k'
                    tmp_pub = Path(ktd) / 'k.pub'
                    r = subprocess.run(
                        [keygen, '-t', 'ed25519', '-N', '', '-C', 'thinksmart-muse-ops', '-f', str(tmp_priv)],
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
                    )
                    if r.returncode != 0 or not tmp_priv.is_file() or not tmp_pub.is_file():
                        raise RuntimeError(f'生成 SSH 密钥失败: {(r.stderr or r.stdout).strip()[:200]}')
                    os.chmod(tmp_priv, 0o600)
                    os.chmod(tmp_pub, 0o644)
                    _chown_ubuntu_if_root(tmp_priv)
                    _chown_ubuntu_if_root(tmp_pub)
                    if os.path.islink(priv) or os.path.islink(pub):
                        raise OSError('拒绝覆盖符号链接 SSH 密钥文件')
                    os.replace(tmp_priv, priv)
                    os.replace(tmp_pub, pub)
                    _chown_ubuntu_if_root(priv)
                    _chown_ubuntu_if_root(pub)
            pub_txt = (_read_regular_text(pub, max_bytes=4096) or '').strip()
            if not pub_txt:
                return {'exists': False, 'public_key': ''}
            return {'exists': True, 'public_key': pub_txt, 'key_path': str(priv)}
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(lfd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(lfd)


def save_host_private_key(host_id: str, key_text: str, kdir: str | Path | None = None) -> Path:
    if not _SLUG_RE.match(host_id):
        raise ValueError('主机 ID 无效')
    kt = str(key_text or '').replace('\r\n', '\n').strip()
    if not kt or 'PRIVATE KEY' not in kt or len(kt) > 16384:
        raise ValueError('SSH 私钥格式无效（需要 PEM/OpenSSH PRIVATE KEY 文本）')
    kd = _ensure_keys_dir(keys_dir(kdir))
    dst = kd / f'host_{host_id}.key'
    if os.path.islink(dst):
        raise OSError('拒绝写入符号链接密钥文件')
    fd, tmp_name = tempfile.mkstemp(dir=str(kd), prefix='.host_key.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as tf:
            tf.write(kt + '\n')
            tf.flush()
            os.fsync(tf.fileno())
        os.chmod(tmp_name, 0o600)
        _chown_ubuntu_if_root(Path(tmp_name))
        os.replace(tmp_name, dst)
        _chown_ubuntu_if_root(dst)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return dst


def delete_host_private_key(host_id: str, kdir: str | Path | None = None) -> None:
    if not _SLUG_RE.match(host_id):
        return
    p = keys_dir(kdir) / f'host_{host_id}.key'
    if not os.path.islink(p):
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)


def host_key_path(host_cfg: dict[str, object], kdir: str | Path | None = None) -> Path | None:
    kd = keys_dir(kdir)
    if host_cfg.get('auth_mode') == 'custom_key':
        p = kd / f"host_{host_cfg.get('id', '')}.key"
        return p if p.is_file() and not p.is_symlink() else None
    p = kd / 'default_ed25519'
    return p if p.is_file() and not p.is_symlink() else None


def upsert_ssh_host(
    raw: dict[str, object],
    *,
    private_key: str | None = None,
    clear_key: bool = False,
    path: str | Path | None = None,
    kdir: str | Path | None = None,
) -> dict[str, object]:
    entry = _normalize_ssh_host(raw, strict=True)
    assert entry is not None
    hid = str(entry['id'])

    def _do(cur: dict[str, object]):
        hosts = list(cur['ssh_hosts'])  # type: ignore[arg-type]
        idx = next((i for i, h in enumerate(hosts) if h.get('id') == hid), -1)
        if idx < 0 and len(hosts) >= MAX_SSH_HOSTS:
            raise ValueError(f'SSH 主机数量已达上限（{MAX_SSH_HOSTS} 台）')
        if private_key is not None and private_key.strip():
            save_host_private_key(hid, private_key, kdir=kdir)
            entry['auth_mode'] = 'custom_key'
        elif clear_key:
            delete_host_private_key(hid, kdir=kdir)
            entry['auth_mode'] = 'default_key'
        elif entry['auth_mode'] == 'custom_key' and not host_key_path(entry, kdir=kdir):
            raise ValueError('已选独立私钥认证，请粘贴该主机的 SSH 私钥')
        if idx >= 0:
            hosts[idx] = entry
        else:
            hosts.append(entry)
        cur['ssh_hosts'] = hosts
        return entry, True

    return _mutate_ops(_do, path=path)


def delete_ssh_host(host_id: str, *, path: str | Path | None = None, kdir: str | Path | None = None) -> bool:
    def _do(cur: dict[str, object]):
        hosts = [h for h in (cur['ssh_hosts'] or []) if h.get('id') != host_id]  # type: ignore[union-attr]
        if len(hosts) == len(cur['ssh_hosts']):  # type: ignore[arg-type]
            return False, False
        cur['ssh_hosts'] = hosts
        return True, True

    removed = bool(_mutate_ops(_do, path=path))
    if removed:
        delete_host_private_key(host_id, kdir=kdir)
    return removed


def set_ssh_host_enabled(host_id: str, enabled: bool, *, path: str | Path | None = None) -> dict[str, object] | None:
    def _do(cur: dict[str, object]):
        hosts = list(cur['ssh_hosts'])  # type: ignore[arg-type]
        for h in hosts:
            if h.get('id') == host_id:
                h['enabled'] = bool(enabled)
                cur['ssh_hosts'] = hosts
                return dict(h), True
        return None, False

    return _mutate_ops(_do, path=path)


def upsert_lan_rule(
    raw: dict[str, object],
    *,
    keep_existing_auth: bool = True,
    path: str | Path | None = None,
) -> dict[str, object]:
    def _do(cur: dict[str, object]):
        rules = list(cur['lan_rules'])  # type: ignore[arg-type]
        raw_copy = dict(raw)
        rid_hint = str(raw_copy.get('id') or '').strip()
        existing = next((r for r in rules if r.get('id') == rid_hint), None) if rid_hint else None
        old_url_norm = str((existing or {}).get('base_url') or '').strip().rstrip('/').lower()
        new_url_norm = str(raw_copy.get('base_url') or '').strip().rstrip('/').lower()
        same_base_url = bool(existing and old_url_norm and old_url_norm == new_url_norm)
        explicit_empty_name = ('auth_header_name' in raw_copy and not str(raw_copy.get('auth_header_name') or '').strip())
        if (
            keep_existing_auth
            and existing
            and same_base_url
            and not str(raw_copy.get('auth_header_value') or '').strip()
            and not raw_copy.get('clear_auth')
            and not explicit_empty_name
        ):
            if not str(raw_copy.get('auth_header_name') or '').strip():
                raw_copy['auth_header_name'] = existing.get('auth_header_name', '')
            raw_copy['auth_header_value'] = existing.get('auth_header_value', '')
        entry = _normalize_lan_rule(raw_copy, strict=True)
        assert entry is not None
        rid = str(entry['id'])
        idx = next((i for i, r in enumerate(rules) if r.get('id') == rid), -1)
        if idx < 0 and len(rules) >= MAX_LAN_RULES:
            raise ValueError(f'局域网规则数量已达上限（{MAX_LAN_RULES} 条）')
        if idx >= 0:
            rules[idx] = entry
        else:
            rules.append(entry)
        cur['lan_rules'] = rules
        return entry, True

    return _mutate_ops(_do, path=path)


def delete_lan_rule(rule_id: str, *, path: str | Path | None = None) -> bool:
    def _do(cur: dict[str, object]):
        rules = [r for r in (cur['lan_rules'] or []) if r.get('id') != rule_id]  # type: ignore[union-attr]
        if len(rules) == len(cur['lan_rules']):  # type: ignore[arg-type]
            return False, False
        cur['lan_rules'] = rules
        return True, True

    return bool(_mutate_ops(_do, path=path))


def set_lan_rule_enabled(rule_id: str, enabled: bool, *, path: str | Path | None = None) -> dict[str, object] | None:
    def _do(cur: dict[str, object]):
        rules = list(cur['lan_rules'])  # type: ignore[arg-type]
        for r in rules:
            if r.get('id') == rule_id:
                r['enabled'] = bool(enabled)
                cur['lan_rules'] = rules
                return dict(r), True
        return None, False

    return _mutate_ops(_do, path=path)


def public_ops_snapshot(
    *,
    path: str | Path | None = None,
    kdir: str | Path | None = None,
    audit_file: str | Path | None = None,
    include_audit: bool = True,
) -> dict[str, object]:
    """Redacted view safe for Admin UI and Muse discovery (never returns private keys or auth header values)."""
    cur = load_ops(path)
    kd = keys_dir(kdir)
    pub_info = ensure_default_ssh_key(kd, create=False)
    hosts_out = []
    for h in (cur.get('ssh_hosts') or []):  # type: ignore[union-attr]
        h_out = dict(h)
        h_out['has_key'] = bool(host_key_path(h, kdir=kd))
        hosts_out.append(h_out)
    rules_out = []
    for r in (cur.get('lan_rules') or []):  # type: ignore[union-attr]
        r_out = dict(r)
        has_auth = bool(r_out.get('auth_header_value'))
        r_out['has_auth'] = has_auth
        r_out.pop('auth_header_value', None)
        rules_out.append(r_out)
    out: dict[str, object] = {
        'ssh_hosts': hosts_out,
        'lan_rules': rules_out,
        'default_ssh_key': pub_info,
        'safe_restart_services': list(SAFE_RESTART_SERVICES.keys()),
    }
    if include_audit:
        out['audit'] = read_audit_log(limit=25, path=audit_file)
    return out


def _audit_lock_open(parent: Path) -> int | None:
    lock_p = parent / '.muse_audit.lock'
    if os.path.islink(lock_p):
        return None
    lfd = os.open(lock_p, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    _chown_ubuntu_if_root(lock_p)
    fcntl.flock(lfd, fcntl.LOCK_EX)
    return lfd


def append_audit(
    kind: str,
    target: str,
    action: str,
    ok: bool,
    summary: str = '',
    detail: str = '',
    *,
    path: str | Path | None = None,
) -> None:
    p = audit_path(path)
    try:
        if os.path.islink(p.parent) or os.path.islink(p):
            return
        p.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        _chown_ubuntu_if_root(p.parent)
        entry = {
            'at': int(time.time()),
            'kind': str(kind)[:16],
            'target': str(target)[:48],
            'action': str(action)[:32],
            'ok': bool(ok),
            'summary': redact_secrets(summary)[:160],
            'detail': redact_secrets(detail)[:220],
        }
        line = json.dumps(entry, ensure_ascii=False)
        with _AUDIT_LOCK:
            lfd = _audit_lock_open(p.parent)
            if lfd is None:
                return
            try:
                lines: list[str] = []
                if p.is_file() and not p.is_symlink():
                    with contextlib.suppress(OSError):
                        lines = [ln for ln in p.read_text(encoding='utf-8', errors='replace').splitlines() if ln.strip()]
                lines.append(line)
                lines = lines[-MAX_AUDIT_LINES:]
                fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix='.muse_audit.', suffix='.tmp')
                try:
                    with os.fdopen(fd, 'w', encoding='utf-8') as tf:
                        tf.write('\n'.join(lines) + '\n')
                    os.chmod(tmp_name, 0o600)
                    _chown_ubuntu_if_root(Path(tmp_name))
                    os.replace(tmp_name, p)
                    _chown_ubuntu_if_root(p)
                except Exception:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_name)
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(lfd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(lfd)
    except Exception:
        pass


def clear_audit_log(*, path: str | Path | None = None) -> None:
    p = audit_path(path)
    with _AUDIT_LOCK:
        if os.path.islink(p.parent) or os.path.islink(p):
            return
        if not p.parent.is_dir():
            return
        lfd = None
        try:
            lfd = _audit_lock_open(p.parent)
            with contextlib.suppress(OSError):
                p.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            if lfd is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(lfd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(lfd)


def read_audit_log(limit: int = 30, *, path: str | Path | None = None) -> list[dict[str, object]]:
    p = audit_path(path)
    if not p.is_file() or p.is_symlink():
        return []
    out: list[dict[str, object]] = []
    try:
        lines = p.read_text(encoding='utf-8', errors='replace').splitlines()
        for ln in reversed(lines):
            if not ln.strip():
                continue
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    out.append(obj)
                    if len(out) >= max(1, min(MAX_AUDIT_LINES, int(limit))):
                        break
            except ValueError:
                continue
    except OSError:
        return []
    return out


def _has_follow_flag(toks: list[str]) -> bool:
    for t in toks:
        if t == '--':
            break
        if t == '-f' or t == '-F' or t == '--follow' or t.startswith('--follow='):
            return True
        if t.startswith('-') and not t.startswith('--') and len(t) > 1 and ('f' in t[1:] or 'F' in t[1:]):
            return True
    return False


def _is_sensitive_ro_path(arg: str, *, block_parent_dirs: bool = False, block_dev: bool = False) -> bool:
    s = str(arg or '').strip()
    if not s:
        return False
    norm = re.sub(r'^/+', '/', posixpath.normpath(s))
    cands = (s, s.rstrip('/'), norm, norm.rstrip('/'))
    for cand in cands:
        if cand and _RO_SENSITIVE_PATH_RE.search(cand):
            return True
    if block_dev:
        n_low = norm.rstrip('/').lower()
        if (n_low == '/dev' or n_low.startswith('/dev/')) and n_low != '/dev/null':
            return True
    if block_parent_dirs:
        n_low = norm.rstrip('/').lower() or '/'
        if n_low in _RO_SENSITIVE_PARENT_DIRS or n_low == '/':
            return True
    return False


def _has_short_flag(tok: str, chars: str) -> bool:
    return tok.startswith('-') and not tok.startswith('--') and len(tok) > 1 and any(c in tok[1:] for c in chars)


def _check_flag_allowlist(args: list[str], long_ok: frozenset[str], short_chars: frozenset[str], *, allow_ddash: bool = True) -> str | None:
    """Reject unknown long options (blocks GNU getopt_long prefix abbreviations) and disallowed short flags."""
    for a in args:
        if a == '--':
            if allow_ddash:
                break
            return '--'
        if a.startswith('--'):
            opt = a.split('=', 1)[0]
            if opt not in long_ok:
                return opt
        elif a.startswith('-') and len(a) > 1:
            if not set(a[1:]).issubset(short_chars):
                return a
    return None


def is_safe_readonly_command(cmd: str) -> tuple[bool, str]:
    """Strict allowlist validator for L1 read-only SSH commands (blocks all shell metacharacters)."""
    s = str(cmd or '').strip()
    if not s or len(s) > 260:
        return False, '命令长度须在 1~260 字符之间'
    if _SHELL_META_RE.search(s):
        return False, '只读模式不允许管道、重定向、括号、通配符或分号等 Shell 元字符'
    try:
        toks = shlex.split(s)
    except ValueError as exc:
        return False, f'命令解析失败: {exc}'
    if not toks:
        return False, '命令不能为空'
    if '/' in toks[0]:
        return False, '只读白名单不允许指定可执行文件路径'
    base = toks[0]
    if base not in _SAFE_RO_SIMPLE and base not in _SAFE_RO_SUBCMDS:
        return False, f'只读白名单不允许命令 {base!r}'
    if base == 'hostname':
        for arg in toks[1:]:
            if arg not in _SAFE_RO_HOSTNAME_FLAGS:
                return False, f'只读白名单不允许 hostname 参数 {arg!r}'
    if base == 'ss':
        bad_f = _check_flag_allowlist(toks[1:], _SAFE_RO_SS_LONG_FLAGS, _SAFE_RO_SS_SHORT_CHARS)
        if bad_f:
            return False, f'只读白名单不允许 ss 参数 {bad_f!r}'
    if base == 'sensors':
        for arg in toks[1:]:
            if arg.startswith('-'):
                if arg not in _SAFE_RO_SENSORS_FLAGS:
                    return False, f'只读白名单不允许 sensors 参数 {arg!r}'
    if base == 'ps':
        for arg in toks[1:]:
            if not arg.startswith('-') and arg and 'e' in arg:
                return False, '只读白名单禁止 ps BSD e 参数（会泄露进程环境变量）'
    if base == 'free':
        for arg in toks[1:]:
            if arg.startswith('--'):
                opt = arg.split('=', 1)[0]
                if opt in ('--seconds', '--count') or opt.startswith('--sec') or opt.startswith('--cou'):
                    return False, 'free 不允许持续轮询参数'
            elif _has_short_flag(arg, 'sc'):
                return False, 'free 不允许持续轮询参数 (-s/-c)'
    if base == 'netstat':
        for arg in toks[1:]:
            if arg.startswith('--cont') or _has_short_flag(arg, 'c'):
                return False, 'netstat 不允许持续刷新 (-c/--continuous)'
    if base == 'findmnt':
        for arg in toks[1:]:
            if arg.startswith('--pol') or _has_short_flag(arg, 'p'):
                return False, 'findmnt 不允许持续监听 (-p/--poll)'
    if base in ('vmstat', 'iostat'):
        pos_nums = [a for a in toks[1:] if not a.startswith('-') and re.fullmatch(r'\d+(?:\.\d+)?', a)]
        if len(pos_nums) == 1:
            return False, f'{base} 指定刷新间隔时必须同时给出有限次数（1~5）'
        if len(pos_nums) >= 2:
            try:
                if float(pos_nums[0]) > 2.0 or not (1 <= int(float(pos_nums[1])) <= 5):
                    return False, f'{base} 轮询间隔须 <=2s 且次数须在 1~5 之间'
            except ValueError:
                return False, f'{base} 参数无效'
    if base == 'tail':
        bad_f = _check_flag_allowlist(toks[1:], _SAFE_RO_TAIL_LONG_FLAGS, _SAFE_RO_TAIL_SHORT_CHARS)
        if bad_f:
            return False, f'tail 不允许参数 {bad_f!r}（含 -f/--follow）'
    if base == 'grep':
        bad_f = _check_flag_allowlist(toks[1:], _SAFE_RO_GREP_LONG_FLAGS, _SAFE_RO_GREP_SHORT_CHARS)
        if bad_f:
            return False, f'只读白名单不允许 grep 参数 {bad_f!r}'
    if base == 'wc':
        bad_f = _check_flag_allowlist(toks[1:], _SAFE_RO_WC_LONG_FLAGS, _SAFE_RO_WC_SHORT_CHARS)
        if bad_f:
            return False, f'只读白名单不允许 wc 参数 {bad_f!r}'
    if base == 'du':
        bad_f = _check_flag_allowlist(toks[1:], _SAFE_RO_DU_LONG_FLAGS, _SAFE_RO_DU_SHORT_CHARS)
        if bad_f:
            return False, f'只读白名单不允许 du 参数 {bad_f!r}'
    if base in _SAFE_RO_PATH_INSPECTORS:
        blk_dev = base in _SAFE_RO_DEV_BLOCKED
        blk_par = base == 'grep'
        for arg in toks[1:]:
            if arg == '--':
                continue
            if arg.startswith('-') and '=' in arg:
                _, rhs = arg.split('=', 1)
                if _is_sensitive_ro_path(rhs, block_parent_dirs=blk_par, block_dev=blk_dev):
                    return False, '只读白名单禁止读取敏感凭证、私钥或设备节点文件'
            elif not arg.startswith('-'):
                if _is_sensitive_ro_path(arg, block_parent_dirs=blk_par, block_dev=blk_dev):
                    return False, '只读白名单禁止读取敏感凭证、私钥或设备节点文件'
    if base in _SAFE_RO_SUBCMDS:
        if len(toks) < 2:
            return False, f'{base} 需要指定只读子命令'
        sub = toks[1]
        if sub not in _SAFE_RO_SUBCMDS[base]:
            return False, f'只读白名单不允许 {base} {sub}'
        if base == 'mdadm':
            for arg in toks[1:]:
                if arg.startswith('-'):
                    if arg not in _SAFE_RO_MDADM_FLAGS:
                        return False, f'只读白名单不允许 mdadm 参数 {arg!r}'
                elif not arg.startswith('/dev/md'):
                    return False, f'只读白名单仅允许 mdadm 查询 /dev/md* 设备，拒绝 {arg!r}'
        if base == 'systemctl':
            bad_f = _check_flag_allowlist(toks[2:], _SAFE_RO_SYSTEMCTL_LONG_FLAGS, _SAFE_RO_SYSTEMCTL_SHORT_CHARS)
            if bad_f:
                return False, f'只读白名单不允许 systemctl 参数 {bad_f!r}'
            if sub == 'show':
                props_checked = False
                si = 2
                while si < len(toks):
                    st_a = toks[si]
                    p_val = None
                    if st_a in ('-p', '--property'):
                        if si + 1 >= len(toks):
                            return False, 'systemctl show -p 缺少属性名'
                        p_val = toks[si + 1]
                        si += 2
                    elif st_a.startswith('--property='):
                        p_val = st_a.split('=', 1)[1]
                        si += 1
                    elif st_a.startswith('-') and not st_a.startswith('--') and 'p' in st_a[1:]:
                        return False, f'systemctl show -p 必须作为独立参数使用，拒绝 {st_a!r}'
                    else:
                        si += 1
                        continue
                    props = [x.strip() for x in p_val.split(',') if x.strip()]
                    if not props or any(p not in _SAFE_RO_SYSTEMCTL_SHOW_PROPS for p in props):
                        return False, f'systemctl show 仅允许查询安全状态属性，拒绝 {p_val!r}'
                    props_checked = True
                if not props_checked:
                    return False, 'systemctl show 必须通过 -p 指定安全状态属性（禁止导出全量环境变量）'
        if base == 'smartctl':
            si = 1
            while si < len(toks):
                arg = toks[si]
                if arg.startswith('--'):
                    opt = arg.split('=', 1)[0]
                    if opt not in _SAFE_RO_SMARTCTL_FLAGS:
                        return False, f'只读白名单不允许 smartctl 参数 {opt!r}'
                    if opt == '--log':
                        lval = arg.split('=', 1)[1] if '=' in arg else (toks[si + 1] if si + 1 < len(toks) else '')
                        if ',' in lval or lval.lower() not in _SAFE_RO_SMARTCTL_LOGS:
                            return False, f'只读白名单不允许 smartctl 写入/重置日志参数 {lval!r}'
                        if '=' not in arg:
                            si += 2
                            continue
                elif arg == '-l':
                    lval = toks[si + 1] if si + 1 < len(toks) else ''
                    if ',' in lval or lval.lower() not in _SAFE_RO_SMARTCTL_LOGS:
                        return False, f'只读白名单不允许 smartctl 写入/重置日志参数 {lval!r}'
                    si += 2
                    continue
                elif arg.startswith('-') and len(arg) > 1:
                    if arg not in _SAFE_RO_SMARTCTL_FLAGS and not set(arg[1:]).issubset(_SAFE_RO_SMARTCTL_SHORT_CHARS):
                        return False, f'只读白名单不允许 smartctl 参数 {arg!r}'
                si += 1
        if base == 'ip':
            # Allow only `ip <obj>` or `ip <obj> show|list|ls|get ...` (block set/add/del/replace/flush)
            if len(toks) >= 3 and not toks[2].startswith('-') and toks[2] not in _SAFE_RO_IP_VERBS:
                return False, f'只读白名单不允许 ip {sub} {toks[2]}'
        if base == 'zpool':
            pos_nums = [a for a in toks[2:] if not a.startswith('-') and re.fullmatch(r'\d+(?:\.\d+)?', a)]
            if len(pos_nums) == 1:
                return False, 'zpool 指定刷新间隔时必须同时给出有限次数（1~5）'
            if len(pos_nums) >= 2:
                try:
                    if float(pos_nums[0]) > 2.0 or not (1 <= int(float(pos_nums[1])) <= 5):
                        return False, 'zpool 轮询间隔须 <=2s 且次数须在 1~5 之间'
                except ValueError:
                    return False, 'zpool 参数无效'
        if (base, sub) in _SAFE_RO_3RD_SUBCMDS:
            if len(toks) < 3 or toks[2] not in _SAFE_RO_3RD_SUBCMDS[(base, sub)]:
                return False, f'只读白名单仅允许 {base} {sub} {"/".join(sorted(_SAFE_RO_3RD_SUBCMDS[(base, sub)]))}'
            if base == 'btrfs' and sub == 'device' and toks[2] == 'stats':
                for arg in toks[3:]:
                    if arg.startswith('-') and arg not in _SAFE_RO_BTRFS_STATS_FLAGS:
                        return False, f'只读白名单不允许 btrfs device stats 参数 {arg!r}'
        if base == 'docker' and sub == 'stats':
            has_no_stream = False
            di = 2
            while di < len(toks):
                dt = toks[di]
                if dt == '--':
                    break
                if dt in ('-f', '--format'):
                    di += 2
                    continue
                if dt == '--no-stream':
                    has_no_stream = True
                di += 1
            if not has_no_stream:
                return False, 'docker stats 必须携带独立的 --no-stream 参数'
        if base == 'docker' and sub == 'logs' and _has_follow_flag(toks[2:]):
            return False, 'docker logs 不允许持续跟踪 (-f/--follow)'
        if base == 'docker' and sub == 'top':
            for arg in toks[3:]:
                if (not arg.startswith('-') and arg and 'e' in arg) or 'env' in arg.lower():
                    return False, '只读白名单禁止 docker top 传递会泄露进程环境变量的 ps 参数'
    if base == 'ping':
        c_val: int | None = None
        c_seen = 0
        i_idx = 1
        while i_idx < len(toks):
            t = toks[i_idx]
            if t == '--':
                break
            if t.startswith('-'):
                if t.startswith('--'):
                    return False, f'只读白名单不允许 ping 长参数 {t!r}'
                if t in _SAFE_RO_PING_FLAGS:
                    if t == '-c':
                        c_seen += 1
                        if i_idx + 1 >= len(toks):
                            return False, 'ping -c 缺少次数参数'
                        try:
                            c_val = int(toks[i_idx + 1])
                        except ValueError:
                            return False, 'ping -c 必须为 1~10 的整数'
                        i_idx += 2
                        continue
                    if t == '-i':
                        if i_idx + 1 >= len(toks):
                            return False, 'ping -i 缺少间隔参数'
                        try:
                            iv_f = float(toks[i_idx + 1])
                            if not math.isfinite(iv_f) or iv_f < 0.2:
                                return False, 'ping -i 间隔不得小于 0.2 秒'
                        except ValueError:
                            return False, 'ping -i 参数无效'
                        i_idx += 2
                        continue
                    if t == '-s':
                        if i_idx + 1 >= len(toks):
                            return False, 'ping -s 缺少大小参数'
                        try:
                            if not (0 <= int(toks[i_idx + 1]) <= 1472):
                                return False, 'ping -s 数据包大小须在 0~1472 之间'
                        except ValueError:
                            return False, 'ping -s 参数无效'
                        i_idx += 2
                        continue
                    if t in ('-W', '-w', '-I'):
                        i_idx += 2
                        continue
                elif t.startswith('-c') and len(t) > 2 and t[2:].isdigit():
                    c_seen += 1
                    c_val = int(t[2:])
                else:
                    return False, f'只读白名单不允许 ping 参数 {t!r}'
            i_idx += 1
        if c_seen != 1 or c_val is None or not (1 <= c_val <= 10):
            return False, 'ping 必须且仅指定一次 1~10 的次数 (-c)'
    if base == 'journalctl':
        bad_f = _check_flag_allowlist(toks[1:], _SAFE_RO_JOURNALCTL_LONG_FLAGS, _SAFE_RO_JOURNALCTL_SHORT_CHARS)
        if bad_f:
            return False, f'只读白名单不允许 journalctl 参数 {bad_f!r}'
    return True, ''


def is_catastrophic_command(cmd: str) -> bool:
    return bool(_FORBIDDEN_CATASTROPHIC_RE.search(str(cmd or '')))


_INSPECT_REMOTE_CMD = (
    'printf "HOST=%s\\n" "$(hostname 2>/dev/null || uname -n)"; '
    'printf "UPTIME=%s\\n" "$(uptime -p 2>/dev/null || uptime)"; '
    'printf "LOAD=%s\\n" "$(cat /proc/loadavg 2>/dev/null | cut -d" " -f1-3)"; '
    'printf "MEM=%s\\n" "$(free -m 2>/dev/null | awk \'/^Mem:/{printf "%s/%sMB (avail %sMB)",$3,$2,$7}\')"; '
    'printf "TEMP=%s\\n" "$(awk \'{if($1>1000)printf "%.1fC ",$1/1000}\' /sys/class/thermal/thermal_zone*/temp 2>/dev/null | cut -c1-80)"; '
    'echo "---DISK---"; df -h -x tmpfs -x devtmpfs -x overlay -x squashfs 2>/dev/null | head -n 16; '
    'echo "---DOCKER---"; '
    'if command -v docker >/dev/null 2>&1; then docker ps -a --format "{{.Names}}|{{.Status}}|{{.Image}}" 2>/dev/null | head -n 30; else echo "NO_DOCKER"; fi'
)


def parse_inspect_output(raw: str) -> dict[str, object]:
    info: dict[str, object] = {'hostname': '', 'uptime': '', 'load': '', 'memory': '', 'temps': '', 'disks': [], 'docker': [], 'docker_available': False}
    section = 'kv'
    disks: list[str] = []
    dockers: list[dict[str, str]] = []
    for ln in str(raw or '').splitlines():
        s = ln.strip()
        if not s:
            continue
        if s == '---DISK---':
            section = 'disk'
            continue
        if s == '---DOCKER---':
            section = 'docker'
            continue
        if section == 'kv' and '=' in s:
            k, v = s.split('=', 1)
            k = k.strip().upper()
            v = v.strip()
            if k == 'HOST':
                info['hostname'] = v
            elif k == 'UPTIME':
                info['uptime'] = v
            elif k == 'LOAD':
                info['load'] = v
            elif k == 'MEM':
                info['memory'] = v
            elif k == 'TEMP':
                info['temps'] = v
        elif section == 'disk':
            disks.append(s)
        elif section == 'docker':
            if s == 'NO_DOCKER':
                info['docker_available'] = False
            else:
                info['docker_available'] = True
                parts = s.split('|', 2)
                if len(parts) >= 2:
                    dockers.append({
                        'name': parts[0].strip(),
                        'status': parts[1].strip(),
                        'image': parts[2].strip() if len(parts) > 2 else '',
                    })
    info['disks'] = disks
    info['docker'] = dockers
    return info


async def _exec_ssh_proc(
    host_cfg: dict[str, object],
    remote_cmd: str,
    *,
    timeout_s: float = 15.0,
    kdir: str | Path | None = None,
) -> tuple[bool, int, str, str]:
    ssh_bin = shutil.which('ssh') or '/usr/bin/ssh'
    if not os.path.isfile(ssh_bin):
        return False, 127, '', '本机未安装 ssh 客户端'
    kp = host_key_path(host_cfg, kdir=kdir)
    if kp is None:
        return False, 2, '', '该主机缺少 SSH 私钥，请先在后台生成默认公钥或上传独立私钥'
    kd = _ensure_keys_dir(keys_dir(kdir))
    known_hosts = kd / 'known_hosts'
    ssh_host = str(host_cfg['host']).strip().strip('[]')
    argv = [
        ssh_bin,
        '-F', '/dev/null',
        '-T',
        '-i', str(kp),
        '-p', str(int(host_cfg.get('port') or 22)),
        '-o', 'BatchMode=yes',
        '-o', 'IdentitiesOnly=yes',
        '-o', 'ClearAllForwardings=yes',
        '-o', 'ForwardAgent=no',
        '-o', 'ForwardX11=no',
        '-o', 'PermitLocalCommand=no',
        '-o', 'StrictHostKeyChecking=accept-new',
        '-o', f'UserKnownHostsFile={known_hosts}',
        '-o', 'ConnectTimeout=8',
        '-o', 'ServerAliveInterval=5',
        '-o', 'ServerAliveCountMax=2',
        '--',
        f"{host_cfg['user']}@{ssh_host}",
        remote_cmd,
    ]
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out_cap = MAX_SSH_OUTPUT_BYTES + 1024
    err_cap = 8192
    hard_wire_cap = 1024 * 1024
    overflowed = False
    killed_for_overflow = False

    async def _drain(stream: asyncio.StreamReader | None, cap: int, mark_overflow: bool) -> bytes:
        nonlocal overflowed, killed_for_overflow
        if stream is None:
            return b''
        buf = bytearray()
        seen_total = 0
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            seen_total += len(chunk)
            rem = cap - len(buf)
            if rem > 0:
                buf.extend(chunk[:rem])
            if mark_overflow and seen_total > MAX_SSH_OUTPUT_BYTES:
                overflowed = True
                if seen_total >= hard_wire_cap:
                    killed_for_overflow = True
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    break
        return bytes(buf)

    try:
        tmo = max(3.0, min(30.0, float(timeout_s)))
        out_b, err_b = await asyncio.wait_for(
            asyncio.gather(_drain(proc.stdout, out_cap, True), _drain(proc.stderr, err_cap, False)),
            timeout=tmo,
        )
        if killed_for_overflow and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        return False, 124, '', f'SSH 命令执行超时（>{int(timeout_s)}s）'
    except BaseException:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
        raise
    finally:
        _chown_ubuntu_if_root(known_hosts)
    out_s = redact_secrets(out_b[:MAX_SSH_OUTPUT_BYTES].decode('utf-8', errors='replace')).strip()
    if overflowed:
        out_s = (out_s + '\n[输出超出上限已截断]').strip()
    err_s = redact_secrets(err_b[:4096].decode('utf-8', errors='replace')).strip()
    raw_rc = int(proc.returncode or 0)
    rc = 0 if (killed_for_overflow and raw_rc in (-15, -9, 143, 137)) else raw_rc
    return rc == 0, rc, out_s, err_s


def _find_host(ops: dict[str, object], target: str) -> dict[str, object] | None:
    q = str(target or '').strip().lower()
    if not q:
        return None
    hosts = ops.get('ssh_hosts') or []
    for h in hosts:  # type: ignore[union-attr]
        if str(h.get('id', '')).lower() == q:
            return h
    for h in hosts:  # type: ignore[union-attr]
        if str(h.get('name', '')).lower() == q or q in str(h.get('name', '')).lower():
            return h
    return None


async def run_ssh_action(
    params: dict[str, object],
    *,
    allow_read: bool,
    allow_exec: bool,
    ignore_disabled: bool = False,
    path: str | Path | None = None,
    kdir: str | Path | None = None,
    audit_file: str | Path | None = None,
) -> tuple[int, dict[str, object]]:
    act = str(params.get('action') or 'list_hosts').strip().lower()
    ops = await asyncio.to_thread(load_ops, path)
    if act in ('list_hosts', 'list'):
        if not allow_read and not allow_exec:
            return 403, {'ok': False, 'forbidden': True, 'permission': 'ops_ssh_read', 'error': '后台「Muse 云电脑 → 权限」里还没允许「查看服务器」（ops_ssh_read）'}
        snap = await asyncio.to_thread(public_ops_snapshot, path=path, kdir=kdir, include_audit=False)
        hosts_out = []
        for h_item in (snap.get('ssh_hosts') or []):  # type: ignore[union-attr]
            hc = dict(h_item)
            hc['allowed_scripts'] = [
                {'name': s.get('name', ''), 'label': s.get('label', '')}
                for s in (hc.get('allowed_scripts') or [])
                if isinstance(s, dict)
            ]
            hosts_out.append(hc)
        return 200, {'ok': True, 'action': 'list_hosts', 'hosts': hosts_out, 'count': len(hosts_out)}

    target = str(params.get('host') or params.get('target') or '').strip()
    if not target:
        return 400, {'ok': False, 'error': '缺少目标主机 host（可先调用 action=list_hosts 查看已登记主机）'}
    h = _find_host(ops, target)
    if h is None:
        avail = [f"{x.get('id')}({x.get('name')})" for x in (ops.get('ssh_hosts') or [])]  # type: ignore[union-attr]
        return 404, {'ok': False, 'error': f'未找到已登记的 SSH 主机「{target}」', 'available_hosts': avail}
    if not ignore_disabled and not h.get('enabled', True):
        return 403, {'ok': False, 'error': f'主机「{h.get("name")}」已在后台暂停访问'}
    hid = str(h['id'])
    timeout_s = max(4.0, min(30.0, _safe_num(params.get('timeout'), 15.0)))

    if act == 'inspect':
        if not allow_read:
            return 403, {'ok': False, 'forbidden': True, 'permission': 'ops_ssh_read', 'error': '后台「Muse 云电脑 → 权限」里还没允许「查看服务器」（ops_ssh_read）'}
        ok, rc, out_s, err_s = await _exec_ssh_proc(h, _INSPECT_REMOTE_CMD, timeout_s=timeout_s, kdir=kdir)
        parsed = parse_inspect_output(out_s) if ok else {}
        await asyncio.to_thread(append_audit, 'ssh', hid, 'inspect', ok, f'rc={rc}', err_s or str(parsed.get('load') or ''), path=audit_file)
        if not ok:
            return 502, {'ok': False, 'host': hid, 'name': h['name'], 'returncode': rc, 'error': err_s or 'SSH 巡检失败', 'stdout': out_s}
        return 200, {'ok': True, 'action': 'inspect', 'host': hid, 'name': h['name'], 'data': parsed}

    if act == 'docker_logs':
        if not allow_read:
            return 403, {'ok': False, 'forbidden': True, 'permission': 'ops_ssh_read', 'error': '后台「Muse 云电脑 → 权限」里还没允许「查看服务器」（ops_ssh_read）'}
        cname = str(params.get('container') or '').strip()
        if not cname or not _CONTAINER_RE.match(cname):
            return 400, {'ok': False, 'error': 'container 名称无效'}
        tail_n = max(5, min(200, _safe_int(params.get('tail'), 40)))
        rcmd = f'docker logs --tail {tail_n} {shlex.quote(cname)} 2>&1'
        ok, rc, out_s, err_s = await _exec_ssh_proc(h, rcmd, timeout_s=timeout_s, kdir=kdir)
        await asyncio.to_thread(append_audit, 'ssh', hid, f'docker_logs:{cname}', ok, f'rc={rc}', err_s, path=audit_file)
        return (200 if ok else 502), {
            'ok': ok, 'action': 'docker_logs', 'host': hid, 'container': cname,
            'returncode': rc, 'output': out_s, 'error': '' if ok else (err_s or '读取容器日志失败'),
        }

    if act == 'docker_restart':
        if not allow_exec:
            return 403, {'ok': False, 'forbidden': True, 'permission': 'ops_ssh_exec', 'error': '后台「Muse 云电脑 → 权限」里还没允许「在服务器上操作」（ops_ssh_exec）'}
        if not h.get('allow_write'):
            return 403, {'ok': False, 'error': f'主机「{h.get("name")}」当前仅允许只读巡检，未开启写操作'}
        cname = str(params.get('container') or '').strip()
        if not cname or not _CONTAINER_RE.match(cname):
            return 400, {'ok': False, 'error': 'container 名称无效'}
        allowed_c = list(h.get('allowed_containers') or [])  # type: ignore[arg-type]
        if not h.get('allow_free_exec') and cname not in allowed_c:
            return 403, {'ok': False, 'error': f'容器「{cname}」不在该主机的允许重启白名单中', 'allowed_containers': allowed_c}
        rcmd = f'docker restart {shlex.quote(cname)}'
        ok, rc, out_s, err_s = await _exec_ssh_proc(h, rcmd, timeout_s=max(timeout_s, 20.0), kdir=kdir)
        await asyncio.to_thread(append_audit, 'ssh', hid, f'docker_restart:{cname}', ok, f'rc={rc}', err_s or out_s, path=audit_file)
        return (200 if ok else 502), {
            'ok': ok, 'action': 'docker_restart', 'host': hid, 'name': h['name'], 'container': cname,
            'returncode': rc, 'output': out_s, 'error': '' if ok else (err_s or '重启容器失败'),
            'message': f'已重启 {h["name"]} 上的容器 {cname}' if ok else f'重启容器 {cname} 失败',
        }

    if act == 'run_script':
        if not allow_exec:
            return 403, {'ok': False, 'forbidden': True, 'permission': 'ops_ssh_exec', 'error': '后台「Muse 云电脑 → 权限」里还没允许「在服务器上操作」（ops_ssh_exec）'}
        if not h.get('allow_write'):
            return 403, {'ok': False, 'error': f'主机「{h.get("name")}」当前仅允许只读巡检，未开启写操作'}
        sname = str(params.get('script') or '').strip()
        scripts = list(h.get('allowed_scripts') or [])  # type: ignore[arg-type]
        match = next((s for s in scripts if s.get('name') == sname or s.get('label') == sname), None)
        if match is None:
            return 404, {'ok': False, 'error': f'未找到预设脚本「{sname}」', 'allowed_scripts': [{'name': s['name'], 'label': s['label']} for s in scripts]}
        rcmd = str(match['cmd'])
        if is_catastrophic_command(rcmd):
            return 403, {'ok': False, 'error': '脚本包含被系统禁止的高危指令'}
        ok, rc, out_s, err_s = await _exec_ssh_proc(h, rcmd, timeout_s=timeout_s, kdir=kdir)
        await asyncio.to_thread(append_audit, 'ssh', hid, f'script:{match["name"]}', ok, f'rc={rc}', err_s or out_s[:120], path=audit_file)
        return (200 if ok else 502), {
            'ok': ok, 'action': 'run_script', 'host': hid, 'name': h['name'], 'script': match['name'],
            'label': match['label'], 'returncode': rc, 'output': out_s, 'stderr': err_s,
            'error': '' if ok else (err_s or '执行预设脚本失败'),
        }

    if act == 'exec':
        cmd = str(params.get('command') or '').strip()
        if not cmd:
            return 400, {'ok': False, 'error': '缺少要执行的 command'}
        if is_catastrophic_command(cmd):
            await asyncio.to_thread(append_audit, 'ssh', hid, 'exec_blocked', False, 'catastrophic', cmd[:120], path=audit_file)
            return 403, {'ok': False, 'error': '命令命中高危安全护栏（禁止删根/格式化/直接写块设备/关机重启）'}
        ro_ok, ro_why = is_safe_readonly_command(cmd)
        exec_cmd = cmd
        if ro_ok:
            if not allow_read:
                return 403, {'ok': False, 'forbidden': True, 'permission': 'ops_ssh_read', 'error': '后台「Muse 云电脑 → 权限」里还没允许「查看服务器」（ops_ssh_read）'}
            if not h.get('allow_custom_ro', True) and not (allow_exec and h.get('allow_write') and h.get('allow_free_exec')):
                return 403, {'ok': False, 'error': f'主机「{h.get("name")}」未开启自定义只读命令'}
            exec_cmd = shlex.join(shlex.split(cmd))
        else:
            if not allow_exec:
                return 403, {'ok': False, 'forbidden': True, 'permission': 'ops_ssh_exec', 'error': f'这条命令会改东西，后台「Muse 云电脑 → 权限」里还没允许「在服务器上操作」（ops_ssh_exec，原因：{ro_why}）'}
            if not (h.get('allow_write') and h.get('allow_free_exec')):
                return 403, {'ok': False, 'error': f'主机「{h.get("name")}」未开启自由命令模式，仅允许只读命令或白名单容器/脚本（原因：{ro_why}）'}
        ok, rc, out_s, err_s = await _exec_ssh_proc(h, exec_cmd, timeout_s=timeout_s, kdir=kdir)
        await asyncio.to_thread(append_audit, 'ssh', hid, 'exec_ro' if ro_ok else 'exec_write', ok, f'rc={rc} {cmd[:80]}', err_s, path=audit_file)
        return (200 if ok else 502), {
            'ok': ok, 'action': 'exec', 'host': hid, 'name': h['name'], 'readonly': ro_ok,
            'returncode': rc, 'stdout': out_s, 'stderr': err_s,
            'error': '' if ok else (err_s or f'命令返回非零退出码 {rc}'),
        }

    return 400, {'ok': False, 'error': f'不支持的 SSH 操作: {act}'}


def _find_lan_rule(ops: dict[str, object], target: str) -> dict[str, object] | None:
    q = str(target or '').strip().lower()
    if not q:
        return None
    rules = ops.get('lan_rules') or []
    for r in rules:  # type: ignore[union-attr]
        if str(r.get('id', '')).lower() == q:
            return r
    for r in rules:  # type: ignore[union-attr]
        if str(r.get('name', '')).lower() == q or q in str(r.get('name', '')).lower():
            return r
    return None


def _validate_lan_path(raw_path: str, allowed_prefixes: list[str]) -> tuple[bool, str]:
    p = str(raw_path or '/').strip() or '/'
    if not p.startswith('/'):
        p = '/' + p
    if len(p) > 300:
        return False, '路径过长'
    # Reject malformed percent-escapes or encoded traversal/separators (%2e, %2f, %5c, %00, etc.)
    if re.search(r'%(?![0-9A-Fa-f]{2})', p):
        return False, '路径包含非法百分号编码'
    dec1 = unquote(p)
    dec2 = unquote(dec1)
    for cand in (p, dec1, dec2):
        if _CTRL_RE.search(cand) or '\\' in cand or '..' in cand or '://' in cand or '@' in cand or '#' in cand or '?' in cand:
            return False, '路径包含非法字符或穿越序列（查询参数请放到 query 对象中）'
    if re.search(r'%2[fF]|%5[cC]|%2[eE]|%00', p):
        return False, '路径不允许编码后的目录分隔符或穿越字符'
    norm_p = posixpath.normpath(dec1)
    if not norm_p.startswith('/'):
        norm_p = '/' + norm_p
    if dec1.endswith('/') and not norm_p.endswith('/'):
        norm_p += '/'
    for pref in allowed_prefixes:
        npref = posixpath.normpath(pref)
        if npref == '/' or norm_p == npref or norm_p.startswith(npref.rstrip('/') + '/'):
            return True, norm_p
    return False, f'路径 {p} 不在该局域网规则允许的路径前缀范围内'


async def run_lan_request(
    params: dict[str, object],
    *,
    allow_lan: bool,
    ignore_disabled: bool = False,
    path: str | Path | None = None,
    audit_file: str | Path | None = None,
) -> tuple[int, dict[str, object]]:
    if not allow_lan:
        return 403, {'ok': False, 'forbidden': True, 'permission': 'lan_webhook', 'error': '后台「Muse 云电脑 → 权限」里还没允许「访问家里别的设备」（lan_webhook）'}
    act = str(params.get('action') or 'request').strip().lower()
    if act not in ('list', 'list_rules', 'request'):
        return 400, {'ok': False, 'error': f'不支持的局域网操作: {act}（支持 list / request）'}
    ops = await asyncio.to_thread(load_ops, path)
    if act in ('list', 'list_rules'):
        snap = await asyncio.to_thread(public_ops_snapshot, path=path, include_audit=False)
        return 200, {'ok': True, 'action': 'list', 'rules': snap['lan_rules'], 'count': len(snap['lan_rules'])}  # type: ignore[arg-type]

    target = str(params.get('target') or params.get('rule') or '').strip()
    if not target:
        return 400, {'ok': False, 'error': '缺少局域网目标 target（可先调用 action=list 查看已登记规则）'}
    rule = _find_lan_rule(ops, target)
    if rule is None:
        avail = [f"{x.get('id')}({x.get('name')})" for x in (ops.get('lan_rules') or [])]  # type: ignore[union-attr]
        return 404, {'ok': False, 'error': f'未找到局域网白名单规则「{target}」', 'available_rules': avail}
    if not ignore_disabled and not rule.get('enabled', True):
        return 403, {'ok': False, 'error': f'局域网规则「{rule.get("name")}」已在后台暂停'}

    method = str(params.get('method') or 'GET').strip().upper()
    allowed_m = list(rule.get('allowed_methods') or ['GET'])  # type: ignore[arg-type]
    if method not in allowed_m:
        return 403, {'ok': False, 'error': f'规则「{rule.get("name")}」仅允许方法 {allowed_m}，拒绝 {method}'}

    base_raw = str(rule['base_url']).rstrip('/')
    base_path = urlsplit(base_raw).path.rstrip('/')
    req_raw_path = str(params.get('path') or '').strip()
    if not req_raw_path and base_path:
        ok_p, clean_path = _validate_lan_path(base_path, list(rule.get('allowed_paths') or ['/']))  # type: ignore[arg-type]
        if not ok_p:
            return 403, {'ok': False, 'error': clean_path}
        url = base_raw
    else:
        ok_p, clean_path = _validate_lan_path(req_raw_path or '/', list(rule.get('allowed_paths') or ['/']))  # type: ignore[arg-type]
        if not ok_p:
            return 403, {'ok': False, 'error': clean_path}
        if base_path and (clean_path == base_path or clean_path.startswith(base_path + '/')):
            pu_b = urlsplit(base_raw)
            url = f'{pu_b.scheme}://{pu_b.netloc}{clean_path}'
        else:
            url = base_raw + clean_path
    q_obj = params.get('query')
    if isinstance(q_obj, dict) and q_obj:
        pairs = [(str(k)[:48], str(v)[:200]) for k, v in list(q_obj.items())[:20] if not _CTRL_RE.search(str(k)) and not _CTRL_RE.search(str(v))]
        if pairs:
            url = url + '?' + urlencode(pairs)

    headers: dict[str, str] = {'User-Agent': 'ThinkSmart-Muse-LAN/1.0'}
    seen_hdr_low: set[str] = {'user-agent'}
    rule_auth_low = str(rule.get('auth_header_name') or '').strip().lower()
    extra_h = params.get('headers')
    if isinstance(extra_h, dict):
        for hk, hv in list(extra_h.items())[:10]:
            hks = str(hk or '').strip()
            hvs = str(hv or '').strip()
            hkl = hks.lower()
            if (
                _HEADER_NAME_RE.match(hks)
                and not _CTRL_RE.search(hvs)
                and hkl not in _LAN_FORBIDDEN_REQ_HEADERS
                and hkl != rule_auth_low
                and hkl not in seen_hdr_low
            ):
                headers[hks] = hvs[:256]
                seen_hdr_low.add(hkl)
    if rule.get('auth_header_name') and rule.get('auth_header_value'):
        headers[str(rule['auth_header_name'])] = str(rule['auth_header_value'])

    body_bytes: bytes | None = None
    raw_body = params.get('body')
    if raw_body is not None and method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        if isinstance(raw_body, (dict, list)):
            body_bytes = json.dumps(raw_body, ensure_ascii=False).encode('utf-8')
            if 'content-type' not in seen_hdr_low:
                headers['Content-Type'] = 'application/json'
        elif isinstance(raw_body, str):
            body_bytes = raw_body.encode('utf-8')
        else:
            return 400, {'ok': False, 'error': 'body 必须是 JSON 对象、数组或字符串'}
        if len(body_bytes) > MAX_LAN_BODY_BYTES:
            return 400, {'ok': False, 'error': 'body 超过 32KB 上限'}

    timeout_s = max(2.0, min(15.0, _safe_num(params.get('timeout'), 8.0)))
    rid = str(rule['id'])
    rule_secret_raw = str(rule.get('auth_header_value') or '').strip()

    def _scrub_lan(txt: str) -> str:
        s_out = redact_secrets(txt)
        if len(rule_secret_raw) >= 6:
            s_out = s_out.replace(rule_secret_raw, '***')
            parts_sec = rule_secret_raw.split(None, 1)
            if len(parts_sec) == 2 and len(parts_sec[1].strip()) >= 6:
                s_out = s_out.replace(parts_sec[1].strip(), '***')
        return s_out

    try:
        import aiohttp
        from aiohttp.resolver import DefaultResolver

        class _SafeLanResolver(DefaultResolver):
            async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC):
                hn_chk = str(host or '').strip().lower().rstrip('.')
                if '%' in hn_chk:
                    raise OSError('局域网白名单拒绝包含作用域标识符的主机地址')
                if hn_chk in ('localhost', 'ip6-localhost', 'ip6-loopback') or hn_chk.endswith('.localhost'):
                    raise OSError('局域网白名单拒绝解析本机 loopback 主机')
                addrs = await super().resolve(host, port, family)
                safe_addrs = []
                for rec in addrs:
                    ip_raw = str(rec.get('host') or '').split('%', 1)[0]
                    ip_o = _parse_any_ip_literal(ip_raw)
                    if ip_o is None or _is_blocked_lan_ip(ip_o):
                        raise OSError(f'目标主机解析到受禁止的地址 ({ip_raw})，已拦截 SSRF')
                    safe_addrs.append(rec)
                if not safe_addrs:
                    raise OSError('目标主机无可用安全解析地址')
                return safe_addrs

        conn = aiohttp.TCPConnector(resolver=_SafeLanResolver())
        async with aiohttp.ClientSession(connector=conn, trust_env=False, timeout=aiohttp.ClientTimeout(total=timeout_s)) as sess:
            async with sess.request(method, url, headers=headers, data=body_bytes, allow_redirects=False) as resp:
                buf_r = bytearray()
                while len(buf_r) < MAX_LAN_RESP_BYTES + 1:
                    chunk_r = await resp.content.read(min(4096, MAX_LAN_RESP_BYTES + 1 - len(buf_r)))
                    if not chunk_r:
                        break
                    buf_r.extend(chunk_r)
                truncated = len(buf_r) > MAX_LAN_RESP_BYTES
                raw_resp = bytes(buf_r[:MAX_LAN_RESP_BYTES])
                ct = (resp.headers.get('Content-Type') or '').lower()
                text_body = _scrub_lan(raw_resp.decode('utf-8', errors='replace'))
                json_body = None
                if 'json' in ct or (text_body.startswith(('{', '[')) and not truncated):
                    with contextlib.suppress(ValueError):
                        json_body = json.loads(text_body)
                ok_http = 200 <= resp.status < 300
                await asyncio.to_thread(append_audit, 'lan', rid, f'{method} {clean_path}', ok_http, f'HTTP {resp.status}', '', path=audit_file)
                out: dict[str, object] = {
                    'ok': ok_http,
                    'target': rid,
                    'name': rule['name'],
                    'status': resp.status,
                    'content_type': ct[:80],
                    'truncated': truncated,
                }
                if not ok_http:
                    out['error'] = f'目标接口返回 HTTP {resp.status}'
                if json_body is not None:
                    out['json'] = json_body
                else:
                    out['text'] = text_body
                return (200 if ok_http else 502), out
    except Exception as exc:
        err_s = _scrub_lan(f'{type(exc).__name__}: {exc}')[:200]
        await asyncio.to_thread(append_audit, 'lan', rid, f'{method} {clean_path}', False, 'error', err_s, path=audit_file)
        return 502, {'ok': False, 'target': rid, 'name': rule['name'], 'error': f'局域网请求失败: {err_s}'}


async def probe_lan_tcp(
    target: str,
    *,
    timeout: float = 6.0,
    path: str | Path | None = None,
    audit_file: str | Path | None = None,
) -> tuple[int, dict[str, object]]:
    """Non-mutating TCP/TLS reachability check for write-only LAN rules (preserves SSRF guards)."""
    ops = await asyncio.to_thread(load_ops, path)
    rule = _find_lan_rule(ops, target)
    if rule is None:
        return 404, {'ok': False, 'error': f'未找到局域网白名单规则「{target}」'}
    rid = str(rule['id'])
    tmo = max(1.5, min(10.0, _safe_num(timeout, 6.0)))
    host = ''
    port = 80
    try:
        pu = urlsplit(str(rule['base_url']))
        host = str(pu.hostname or '').strip()
        if not host or '%' in host:
            return 400, {'ok': False, 'target': rid, 'error': '规则主机地址无效'}
        port = pu.port or (443 if (pu.scheme or '').lower() == 'https' else 80)
        if not (1 <= port <= 65535):
            return 400, {'ok': False, 'target': rid, 'error': '规则端口无效'}
        hn_chk = host.lower().rstrip('.')
        if hn_chk in ('localhost', 'ip6-localhost', 'ip6-loopback') or hn_chk.endswith('.localhost'):
            return 403, {'ok': False, 'target': rid, 'error': '局域网白名单拒绝探测本机 loopback 地址'}
        loop = asyncio.get_running_loop()
        ip_lit = _parse_any_ip_literal(hn_chk)
        if ip_lit is not None:
            if _is_blocked_lan_ip(ip_lit):
                return 403, {'ok': False, 'target': rid, 'error': f'目标地址受禁止 ({host})，已拦截 SSRF'}
            connect_ip = str(ip_lit)
        else:
            infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=tmo)
            safe_ip = ''
            for _fam, _ty, _pr, _cn, sockaddr in infos:
                cand_ip = str(sockaddr[0]).split('%', 1)[0]
                ip_o = _parse_any_ip_literal(cand_ip)
                if ip_o is None or _is_blocked_lan_ip(ip_o):
                    return 403, {'ok': False, 'target': rid, 'error': f'目标主机解析到受禁止的地址 ({cand_ip})，已拦截 SSRF'}
                if not safe_ip:
                    safe_ip = cand_ip
            if not safe_ip:
                return 502, {'ok': False, 'target': rid, 'error': '目标主机无可用解析地址'}
            connect_ip = safe_ip
        t0 = time.monotonic()
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(connect_ip, port), timeout=tmo)
        rtt_ms = round((time.monotonic() - t0) * 1000.0, 1)
        writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
        await asyncio.to_thread(append_audit, 'lan', rid, f'TCP {host}:{port}', True, f'{rtt_ms}ms', '', path=audit_file)
        return 200, {
            'ok': True,
            'target': rid,
            'name': rule['name'],
            'probe': 'tcp',
            'host': host,
            'port': port,
            'rtt_ms': rtt_ms,
            'text': f'TCP 端口 {host}:{port} 可达（{rtt_ms} ms）；该规则仅允许写入方法，已跳过真实 HTTP 请求以避免误触发副作用',
        }
    except Exception as exc:
        err_s = redact_secrets(f'{type(exc).__name__}: {exc}')[:200]
        await asyncio.to_thread(append_audit, 'lan', rid, f'TCP {host}:{port}', False, 'error', err_s, path=audit_file)
        return 502, {'ok': False, 'target': rid, 'name': rule['name'], 'probe': 'tcp', 'error': f'TCP 连通探测失败: {err_s}'}


def _ensure_safe_snaps_dir(snaps_dir: str | Path) -> Path | None:
    """Create/verify snaps_dir as owned by current euid and never group/world-writable (blocks musegadget symlink attacks)."""
    sdir = Path(snaps_dir)
    try:
        if os.path.islink(sdir):
            return None
        sdir.mkdir(mode=0o750, parents=True, exist_ok=True)
        o_dir = getattr(os, 'O_DIRECTORY', 0)
        o_nf = getattr(os, 'O_NOFOLLOW', 0)
        dfd = os.open(sdir, os.O_RDONLY | o_dir | o_nf)
        try:
            st = os.fstat(dfd)
            if not stat.S_ISDIR(st.st_mode):
                return None
            if hasattr(os, 'geteuid') and st.st_uid != os.geteuid():
                return None
            if (st.st_mode & 0o777) != 0o750:
                with contextlib.suppress(OSError):
                    os.fchmod(dfd, 0o750)
                st = os.fstat(dfd)
                if (st.st_mode & 0o022) != 0:
                    return None
        finally:
            os.close(dfd)
        return sdir
    except OSError:
        return None


def _write_snap_file_atomic(sdir: Path, fname: str, payload: bytes) -> str:
    """Atomically write a media artifact inside a verified snaps dir using mkstemp (O_CREAT|O_EXCL)."""
    dst = sdir / fname
    if os.path.islink(dst):
        return ''
    fd, tmp_name = tempfile.mkstemp(dir=str(sdir), prefix='.media_', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as tf:
            tf.write(payload)
        os.chmod(tmp_name, 0o644)
        if os.path.islink(dst):
            raise OSError('symlink target')
        os.replace(tmp_name, dst)
        return str(dst)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        return ''


def _prune_snaps_pattern(sdir: Path, pattern: str, keep: int) -> tuple[int, int]:
    """Safely prune oldest files matching pattern beyond `keep`, tolerating concurrent deletions."""
    items: list[tuple[float, int, Path]] = []
    for p in sdir.glob(pattern):
        try:
            if p.is_symlink() or not p.is_file():
                continue
            st = p.lstat()
            items.append((st.st_mtime, st.st_size, p))
        except OSError:
            continue
    items.sort(key=lambda x: x[0], reverse=True)
    removed = 0
    freed = 0
    for _mt, sz, old in items[max(0, keep):]:
        with contextlib.suppress(OSError):
            if not old.is_symlink():
                old.unlink(missing_ok=True)
                removed += 1
                freed += sz
    return removed, freed


async def capture_camera_snapshot(
    *,
    intercom_ws: str = 'http://127.0.0.1:18091/ws',
    snaps_dir: str | Path = DEFAULT_SNAPS_DIR,
    include_base64: bool = False,
    max_side: int = 960,
    quality: int = 84,
    timeout_s: float = 10.0,
) -> tuple[int, dict[str, object]]:
    """Grab 1 upright JPEG from thinksmart-intercom's on-demand camera WebSocket without colliding."""
    import aiohttp

    tmo = max(4.0, min(15.0, _safe_num(timeout_s, 10.0)))
    status: dict[str, object] = {}
    jpeg_bytes: bytes | None = None
    started = time.monotonic()
    try:
        async with aiohttp.ClientSession(trust_env=False) as sess:
            async with asyncio.timeout(tmo):
                async with sess.ws_connect(intercom_ws, timeout=aiohttp.ClientWSTimeout(ws_close=2)) as ws:
                    with contextlib.suppress(Exception):
                        await ws.send_json({'type': 'saver', 'enable': True})
                    while time.monotonic() - started < max(3.5, tmo - 1.5):
                        msg = await ws.receive(timeout=4.0)
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            with contextlib.suppress(ValueError):
                                d = json.loads(msg.data)
                                if isinstance(d, dict) and d.get('type') in ('status', 'orient'):
                                    status.update(d)
                                    if status.get('shutter_closed'):
                                        return 409, {'ok': False, 'shutter_closed': True, 'error': '物理镜头盖已合上，请拨开镜头盖后再拍照'}
                        elif msg.type == aiohttp.WSMsgType.BINARY and len(msg.data) > 3 and msg.data[:1] == b'\x01' and msg.data[1:3] == b'\xff\xd8':
                            jpeg_bytes = bytes(msg.data[1:])
                            # Wait ~0.35s for exposure settle unless camera was already warm
                            if time.monotonic() - started >= 0.35:
                                break
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                            break
    except asyncio.TimeoutError:
        if not jpeg_bytes:
            return 504, {'ok': False, 'error': '摄像头抓拍超时，请检查镜头盖是否打开及对讲摄像头服务是否运行'}
    except Exception as exc:
        return 503, {'ok': False, 'error': f'无法连接本机摄像头服务（thinksmart-intercom）: {type(exc).__name__}'}

    if status.get('shutter_closed'):
        return 409, {'ok': False, 'shutter_closed': True, 'error': '物理镜头盖已合上，请拨开镜头盖后再拍照'}
    if not jpeg_bytes:
        return 502, {'ok': False, 'error': '未获取到摄像头画面，请稍后重试'}

    rot_deg = _safe_rot_deg(status.get('rot_deg'))
    eff_ms = max(0, min(1600, _safe_int(max_side, 960)))
    eff_q = max(55, min(95, _safe_int(quality, 84)))
    final_bytes, w, h = await _upright_jpeg_bytes(
        jpeg_bytes, rot_deg, max_side=eff_ms, quality=eff_q,
    )

    saved_path = ''
    def _save_snap_sync() -> str:
        sdir = _ensure_safe_snaps_dir(snaps_dir)
        if sdir is None:
            return ''
        ts = int(time.time())
        fname = f'snap_{ts}_{os.getpid()}_{secrets.token_hex(3)}.jpg'
        sp = _write_snap_file_atomic(sdir, fname, final_bytes)
        with contextlib.suppress(OSError):
            _prune_snaps_pattern(sdir, 'snap_*.jpg', MAX_SNAPS_KEEP)
        return sp
    saved_path = await asyncio.to_thread(_save_snap_sync)
    if not saved_path and not include_base64:
        return 500, {'ok': False, 'error': '照片存储目录不可写或权限异常，未能保存抓拍文件'}

    out: dict[str, object] = {
        'ok': True,
        'action': 'snap',
        'path': saved_path,
        'width': w,
        'height': h,
        'bytes': len(final_bytes),
        'rot_deg': rot_deg,
        'shutter_closed': False,
        'captured_at': int(time.time()),
    }
    if include_base64:
        await _inline_picture(out, final_bytes, MAX_INLINE_BYTES)
    return 200, out


def _upright_jpeg_pil_sync(raw_jpeg: bytes, rot_deg: int, ms: int, q: int) -> tuple[bytes, int, int]:
    from PIL import Image
    im = Image.open(io.BytesIO(raw_jpeg))
    if rot_deg in (90, 180, 270):
        im = im.rotate(-rot_deg, expand=True)
    if ms > 0 and max(im.size) > ms:
        im.thumbnail((ms, ms), Image.Resampling.LANCZOS)
    w, h = im.size
    buf = io.BytesIO()
    im.convert('RGB').save(buf, format='JPEG', quality=q, optimize=True)
    return buf.getvalue(), w, h


async def _upright_jpeg_bytes(raw_jpeg: bytes, rot_deg: int, *, max_side: int = 0, quality: int = 84) -> tuple[bytes, int, int]:
    """Rotate raw intercom JPEG clockwise by rot_deg and optionally downscale, using Pillow or system python3-pil."""
    q = max(55, min(95, _safe_int(quality, 84)))
    ms = max(0, min(1600, _safe_int(max_side, 0)))
    try:
        return await asyncio.to_thread(_upright_jpeg_pil_sync, raw_jpeg, rot_deg, ms, q)
    except Exception:
        pass
    if os.path.isfile('/usr/bin/python3'):
        _py_code = (
            'import io,sys\n'
            'from PIL import Image\n'
            'rot=int(sys.argv[1]); mside=int(sys.argv[2]); qual=int(sys.argv[3])\n'
            'im=Image.open(io.BytesIO(sys.stdin.buffer.read()))\n'
            'if rot in (90,180,270): im=im.rotate(-rot, expand=True)\n'
            'if mside>0 and max(im.size)>mside: im.thumbnail((mside,mside), Image.Resampling.LANCZOS)\n'
            'buf=io.BytesIO(); im.convert("RGB").save(buf, format="JPEG", quality=qual, optimize=True)\n'
            'sys.stderr.write(f"{im.size[0]}x{im.size[1]}")\n'
            'sys.stdout.buffer.write(buf.getvalue())\n'
        )
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                '/usr/bin/python3', '-B', '-c', _py_code,
                str(rot_deg), str(ms), str(q),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await asyncio.wait_for(proc.communicate(raw_jpeg), timeout=6.0)
            if proc.returncode == 0 and out_b:
                dims = err_b.decode('ascii', errors='ignore').strip().split('x')
                if len(dims) == 2 and dims[0].isdigit() and dims[1].isdigit():
                    return out_b, int(dims[0]), int(dims[1])
                return out_b, 0, 0
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
            raise
        except Exception:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
    return raw_jpeg, 0, 0


async def _inline_picture(entry: dict[str, object], jpeg: bytes, room: int) -> None:
    """Put the picture into the answer: as it is when it fits, otherwise a smaller copy."""
    small, w, h = jpeg, 0, 0
    if len(jpeg) > room:
        for side, quality, min_room in _INLINE_SIZES:
            if room < min_room:
                continue
            small, w, h = await _upright_jpeg_bytes(jpeg, 0, max_side=side, quality=quality)
            if len(small) <= room:
                break
        else:
            entry['image_note'] = '照片放不进这次回复' + ('，请用 file.read 读取 path' if entry.get('path') else '')
            return
        entry['image_note'] = f'这里附的是缩小版（{w}×{h}）' + ('，原图在 path，可以用 file.read 读取' if entry.get('path') else '')
    entry['image_base64'] = base64.b64encode(small).decode('ascii')
    entry['mime'] = 'image/jpeg'


async def capture_camera_burst(
    *,
    count: int = 3,
    interval_s: float = 0.8,
    intercom_ws: str = 'http://127.0.0.1:18091/ws',
    snaps_dir: str | Path = DEFAULT_SNAPS_DIR,
    include_base64: bool = False,
    max_side: int = 800,
    quality: int = 80,
) -> tuple[int, dict[str, object]]:
    """Capture 2-6 upright JPEG frames spaced by interval_s in one non-colliding WS session."""
    import aiohttp

    cnt = max(2, min(6, _safe_int(count, 3)))
    itv = max(0.35, min(2.0, _safe_num(interval_s, 0.8)))
    eff_ms = max(320, min(1280, _safe_int(max_side, 800)))
    eff_q = max(55, min(95, _safe_int(quality, 80)))
    total_tmo = max(8.0, cnt * itv + 8.0)
    status: dict[str, object] = {}
    raw_frames: list[tuple[bytes, int]] = []
    started = time.monotonic()
    last_take = 0.0
    try:
        async with aiohttp.ClientSession(trust_env=False) as sess:
            async with asyncio.timeout(total_tmo):
                async with sess.ws_connect(intercom_ws, timeout=aiohttp.ClientWSTimeout(ws_close=2)) as ws:
                    with contextlib.suppress(Exception):
                        await ws.send_json({'type': 'saver', 'enable': False})
                    while len(raw_frames) < cnt and (time.monotonic() - started) < (total_tmo - 1.5):
                        msg = await ws.receive(timeout=4.0)
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            with contextlib.suppress(ValueError):
                                d = json.loads(msg.data)
                                if isinstance(d, dict) and d.get('type') in ('status', 'orient'):
                                    status.update(d)
                                    if status.get('shutter_closed'):
                                        return 409, {'ok': False, 'shutter_closed': True, 'error': '物理镜头盖已合上，请拨开镜头盖后再连拍'}
                        elif msg.type == aiohttp.WSMsgType.BINARY and len(msg.data) > 3 and msg.data[:1] == b'\x01' and msg.data[1:3] == b'\xff\xd8':
                            now_m = time.monotonic()
                            if (now_m - started) >= 0.35 and (not raw_frames or (now_m - last_take) >= itv):
                                rot = _safe_rot_deg(status.get('rot_deg'))
                                raw_frames.append((bytes(msg.data[1:]), rot))
                                last_take = now_m
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                            break
    except asyncio.TimeoutError:
        if not raw_frames:
            return 504, {'ok': False, 'error': '摄像头连拍超时，请检查镜头盖是否打开'}
    except Exception as exc:
        return 503, {'ok': False, 'error': f'无法连接本机摄像头服务: {type(exc).__name__}'}

    if status.get('shutter_closed'):
        return 409, {'ok': False, 'shutter_closed': True, 'error': '物理镜头盖已合上，请拨开镜头盖后再连拍'}
    if not raw_frames:
        return 502, {'ok': False, 'error': '未获取到摄像头画面'}

    sdir = _ensure_safe_snaps_dir(snaps_dir)
    items: list[dict[str, object]] = []
    ts_base = int(time.time())
    tok_base = secrets.token_hex(3)
    for idx, (rf, rdeg) in enumerate(raw_frames):
        fb, w, h = await _upright_jpeg_bytes(rf, rdeg, max_side=eff_ms, quality=eff_q)
        saved_p = ''
        if sdir is not None:
            fname = f'snap_{ts_base}_{os.getpid()}_{tok_base}_{idx + 1}.jpg'
            saved_p = _write_snap_file_atomic(sdir, fname, fb)
        entry: dict[str, object] = {'index': idx + 1, 'path': saved_p, 'width': w, 'height': h, 'bytes': len(fb), 'rot_deg': rdeg}
        if include_base64:
            await _inline_picture(entry, fb, MAX_INLINE_BYTES // len(raw_frames))
        items.append(entry)

    if sdir is not None:
        with contextlib.suppress(OSError):
            _prune_snaps_pattern(sdir, 'snap_*.jpg', MAX_SNAPS_KEEP)
    elif not include_base64:
        return 500, {'ok': False, 'error': '照片存储目录不可写或权限异常，未能保存连拍文件'}

    return 200, {'ok': True, 'action': 'burst', 'count': len(items), 'interval_s': itv, 'shutter_closed': False, 'frames': items}


async def record_camera_clip(
    *,
    duration_s: float = 5.0,
    fps: int = 6,
    max_side: int = 640,
    with_audio: bool = False,
    intercom_ws: str = 'http://127.0.0.1:18091/ws',
    snaps_dir: str | Path = DEFAULT_SNAPS_DIR,
) -> tuple[int, dict[str, object]]:
    """Record a 2-15s upright H.264 MP4 clip (optional synchronized 16kHz mic AAC audio) via ffmpeg."""
    import aiohttp
    import wave

    ffmpeg_bin = shutil.which('ffmpeg') or '/usr/bin/ffmpeg'
    if not os.path.isfile(ffmpeg_bin):
        return 503, {'ok': False, 'error': '本机未安装 ffmpeg，无法录制短视频'}
    dur = max(2.0, min(15.0, _safe_num(duration_s, 5.0)))
    fps_n = max(4, min(12, _safe_int(fps, 6)))
    ms = max(320, min(960, _safe_int(max_side, 640)))
    status: dict[str, object] = {}
    frames: list[bytes] = []
    pcm_chunks: list[bytes] = []
    pcm_bytes = 0
    max_pcm_bytes = int((dur + 2.0) * 32000 * 1.5)
    rot_deg = 0
    started = time.monotonic()
    first_frame_ts = 0.0
    last_take = 0.0
    min_gap = 1.0 / float(fps_n)
    max_frames = int(dur * fps_n * 1.25) + 4
    clip_lock = _get_clip_lock()
    if clip_lock.locked():
        return 429, {'ok': False, 'busy': True, 'error': '摄像头正在录制短视频，请稍后再试'}

    async with clip_lock:
        try:
            async with aiohttp.ClientSession(trust_env=False) as sess:
                async with asyncio.timeout(dur + 8.0):
                    async with sess.ws_connect(intercom_ws, timeout=aiohttp.ClientWSTimeout(ws_close=2)) as ws:
                        with contextlib.suppress(Exception):
                            await ws.send_json({'type': 'saver', 'enable': False})
                            if with_audio:
                                await ws.send_json({'type': 'listen', 'enable': True})
                        while len(frames) < max_frames:
                            now_loop = time.monotonic()
                            if first_frame_ts > 0 and (now_loop - first_frame_ts) >= dur:
                                break
                            if (now_loop - started) >= (dur + 5.0):
                                break
                            msg = await ws.receive(timeout=4.0)
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                with contextlib.suppress(ValueError):
                                    d = json.loads(msg.data)
                                    if isinstance(d, dict) and d.get('type') in ('status', 'orient'):
                                        status.update(d)
                                        if status.get('shutter_closed'):
                                            return 409, {'ok': False, 'shutter_closed': True, 'error': '物理镜头盖已合上，请拨开镜头盖后再录像'}
                                        if not isinstance(status.get('rot_deg'), bool) and status.get('rot_deg') is not None:
                                            rot_deg = _safe_rot_deg(status['rot_deg'])
                            elif msg.type == aiohttp.WSMsgType.BINARY and len(msg.data) > 3 and msg.data[:1] == b'\x01' and msg.data[1:3] == b'\xff\xd8':
                                now_m = time.monotonic()
                                if (now_m - started) >= 0.30 and (not frames or (now_m - last_take) >= min_gap * 0.85):
                                    if first_frame_ts == 0.0:
                                        first_frame_ts = now_m
                                    frames.append(bytes(msg.data[1:]))
                                    last_take = now_m
                            elif with_audio and msg.type == aiohttp.WSMsgType.BINARY and msg.data[:1] == b'\x02':
                                if first_frame_ts > 0 and not status.get('hw_mic_muted') and len(msg.data) > 1 and pcm_bytes < max_pcm_bytes:
                                    chunk = bytes(msg.data[1:])
                                    pcm_chunks.append(chunk)
                                    pcm_bytes += len(chunk)
                            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                                break
        except asyncio.TimeoutError:
            pass
        except Exception as exc:
            return 503, {'ok': False, 'error': f'无法连接本机摄像头服务: {type(exc).__name__}'}
        capture_end_ts = time.monotonic()

        if status.get('shutter_closed'):
            return 409, {'ok': False, 'shutter_closed': True, 'error': '物理镜头盖已合上，请拨开镜头盖后再录像'}
        if len(frames) < 2:
            return 502, {'ok': False, 'error': '采集到的有效视频帧不足，请稍后重试'}

        sdir = _ensure_safe_snaps_dir(snaps_dir)
        if sdir is None:
            return 500, {'ok': False, 'error': '存储目录权限或路径异常'}
        ts = int(time.time())
        tok = secrets.token_hex(3)
        dst = sdir / f'clip_{ts}_{os.getpid()}_{tok}.mp4'
        hw_mic_muted = bool(status.get('hw_mic_muted'))

        vf_parts: list[str] = []
        if rot_deg == 90:
            vf_parts.append('transpose=1')
        elif rot_deg == 180:
            vf_parts.append('transpose=1,transpose=1')
        elif rot_deg == 270:
            vf_parts.append('transpose=2')
        vf_parts.append(f"scale='min({ms},iw)':'min({ms},ih)':force_original_aspect_ratio=decrease")
        vf_parts.append('scale=trunc(iw/2)*2:trunc(ih/2)*2')
        vf_str = ','.join(vf_parts)

        has_audio = False
        clip_bytes = 0
        raw_pcm = b''
        if with_audio and not hw_mic_muted and pcm_chunks:
            raw_pcm = b''.join(pcm_chunks)
            raw_pcm = raw_pcm[:len(raw_pcm) - (len(raw_pcm) % 2)]
            if len(raw_pcm) >= 3200:
                has_audio = True

        if has_audio:
            span_s = max(0.5, len(raw_pcm) / 32000.0)
        elif first_frame_ts > 0 and capture_end_ts > first_frame_ts:
            span_s = max(0.5, capture_end_ts - first_frame_ts)
        else:
            span_s = dur
        eff_fps = max(1.0, min(20.0, round(len(frames) / span_s, 3)))

        with tempfile.TemporaryDirectory(dir=str(sdir), prefix='.clipwork_') as work_td:
            work_p = Path(work_td)
            tmp_mp4 = work_p / 'out.mp4'
            tmp_wav: Path | None = None
            if has_audio:
                tmp_wav = work_p / 'audio.wav'
                def _write_wav_sync() -> None:
                    with wave.open(str(tmp_wav), 'wb') as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(16000)
                        wf.writeframes(raw_pcm)
                await asyncio.to_thread(_write_wav_sync)

            argv = [
                ffmpeg_bin, '-hide_banner', '-loglevel', 'error', '-y',
                '-f', 'image2pipe', '-vcodec', 'mjpeg', '-framerate', str(eff_fps), '-i', 'pipe:0',
            ]
            if has_audio and tmp_wav is not None:
                argv += ['-i', str(tmp_wav)]
            argv += ['-vf', vf_str, '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '28', '-pix_fmt', 'yuv420p']
            if has_audio:
                argv += ['-c:a', 'aac', '-b:a', '64k', '-shortest']
            argv += ['-movflags', '+faststart', str(tmp_mp4)]
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                async def _feed_and_encode() -> bytes:
                    err_task = asyncio.create_task(proc.stderr.read()) if proc.stderr is not None else None
                    try:
                        if proc.stdin is not None:
                            for idx_f in range(len(frames)):
                                chunk_f = frames[idx_f]
                                frames[idx_f] = b''
                                if not chunk_f:
                                    continue
                                try:
                                    proc.stdin.write(chunk_f)
                                    await proc.stdin.drain()
                                except (BrokenPipeError, ConnectionResetError):
                                    break
                            with contextlib.suppress(OSError):
                                proc.stdin.close()
                                await proc.stdin.wait_closed()
                        err_out = await err_task if err_task is not None else b''
                        await proc.wait()
                        return err_out
                    except BaseException:
                        if err_task is not None and not err_task.done():
                            err_task.cancel()
                        raise
                err_b = await asyncio.wait_for(_feed_and_encode(), timeout=25.0)
                if proc.returncode != 0 or not tmp_mp4.is_file():
                    return 502, {'ok': False, 'error': f'视频编码失败: {err_b.decode("utf-8", errors="replace").strip()[:180]}'}
                os.chmod(tmp_mp4, 0o644)
                clip_bytes = tmp_mp4.stat().st_size
                if os.path.islink(dst):
                    return 500, {'ok': False, 'error': '目标视频路径异常'}
                os.replace(tmp_mp4, dst)
            except asyncio.TimeoutError:
                if proc is not None and proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await proc.wait()
                return 504, {'ok': False, 'error': '视频编码超时'}
            except asyncio.CancelledError:
                if proc is not None and proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await proc.wait()
                raise
            except Exception as exc:
                if proc is not None and proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await proc.wait()
                return 502, {'ok': False, 'error': f'录制短视频失败: {type(exc).__name__}'}

        with contextlib.suppress(OSError):
            _prune_snaps_pattern(sdir, 'clip_*.mp4', MAX_CLIPS_KEEP)

        out_clip: dict[str, object] = {
            'ok': True,
            'action': 'record_clip',
            'path': str(dst),
            'duration_s': round(len(frames) / eff_fps, 1),
            'frames': len(frames),
            'fps': round(eff_fps, 2),
            'rot_deg': rot_deg,
            'has_audio': has_audio,
            'hw_mic_muted': hw_mic_muted,
            'bytes': clip_bytes,
            'mime': 'video/mp4',
            'shutter_closed': False,
            'captured_at': ts,
        }
        if with_audio and hw_mic_muted:
            out_clip['audio_note'] = '机身硬件麦克风静音开关已打开，已自动录制为无声视频'
        return 200, out_clip


async def _speech_mp3(wav: bytes) -> bytes:
    """A small MP3 of the recording (20 s is about 60 KB); empty when it cannot be made."""
    ffmpeg_bin = shutil.which('ffmpeg')
    if not ffmpeg_bin:
        return b''
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin, '-hide_banner', '-loglevel', 'error', '-f', 'wav', '-i', 'pipe:0',
            '-ac', '1', '-ar', '16000', '-b:a', '24k', '-f', 'mp3', 'pipe:1',
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        data, _ = await asyncio.wait_for(proc.communicate(wav), timeout=6.0)
        return data if proc.returncode == 0 else b''
    except (OSError, asyncio.TimeoutError):
        return b''
    finally:
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()


async def capture_mic_audio(
    *,
    duration_s: float = 5.0,
    save_file: bool = True,
    include_base64: bool = False,
    intercom_ws: str = 'http://127.0.0.1:18091/ws?video=0',
    snaps_dir: str | Path = DEFAULT_SNAPS_DIR,
) -> tuple[int, dict[str, object]]:
    """Capture 16kHz mono PCM16LE mic audio from thinksmart-intercom without waking camera or colliding with wake-word."""
    import aiohttp
    import array
    import wave

    dur = max(1.0, min(20.0, _safe_num(duration_s, 5.0)))
    status: dict[str, object] = {}
    pcm_chunks: list[bytes] = []
    pcm_bytes = 0
    max_pcm_bytes = int((dur + 2.0) * 32000 * 1.5)
    started = time.monotonic()
    audio_started = 0.0
    try:
        async with aiohttp.ClientSession(trust_env=False) as sess:
            async with asyncio.timeout(dur + 6.0):
                async with sess.ws_connect(intercom_ws, timeout=aiohttp.ClientWSTimeout(ws_close=2)) as ws:
                    await ws.send_json({'type': 'listen', 'enable': True})
                    while True:
                        now_m = time.monotonic()
                        if audio_started > 0 and (now_m - audio_started) >= dur:
                            break
                        if (now_m - started) >= (dur + 4.0) or pcm_bytes >= max_pcm_bytes:
                            break
                        msg = await ws.receive(timeout=3.0)
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            with contextlib.suppress(ValueError):
                                d = json.loads(msg.data)
                                if isinstance(d, dict) and d.get('type') == 'status':
                                    status.update(d)
                                    if status.get('hw_mic_muted'):
                                        return 409, {'ok': False, 'hw_mic_muted': True, 'error': '机身上的麦克风开关关着，请拨回来再收音'}
                        elif msg.type == aiohttp.WSMsgType.BINARY and msg.data[:1] == b'\x02':
                            if len(msg.data) > 1:
                                if audio_started == 0.0:
                                    audio_started = time.monotonic()
                                chunk = bytes(msg.data[1:])
                                pcm_chunks.append(chunk)
                                pcm_bytes += len(chunk)
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                            break
    except asyncio.TimeoutError:
        pass
    except Exception as exc:
        return 503, {'ok': False, 'error': f'无法连接本机麦克风收音服务: {type(exc).__name__}'}

    if status.get('hw_mic_muted'):
        return 409, {'ok': False, 'hw_mic_muted': True, 'error': '机身上的麦克风开关关着，请拨回来再收音'}
    raw_pcm = b''.join(pcm_chunks)
    if len(raw_pcm) < 640:
        return 502, {'ok': False, 'error': '未采集到麦克风音频，请稍后重试'}
    raw_pcm = raw_pcm[:len(raw_pcm) - (len(raw_pcm) % 2)]

    def _analyze_pcm_sync(pcm_data: bytes, want_wav: bool) -> tuple[float, float, float, float, str, bytes]:
        samples = array.array('h')
        samples.frombytes(pcm_data)
        import sys
        if sys.byteorder != 'little':
            samples.byteswap()
        n_samp = len(samples)
        peak = max((abs(v) for v in samples), default=0)
        mean_sq = sum(v * v for v in samples) / max(1, n_samp)
        rms_v = math.sqrt(mean_sq)
        peak_p = min(100, round(peak * 100.0 / 32768.0, 1))
        win = 1600
        voiced_w = 0
        tot_w = max(1, n_samp // win)
        for idx_i in range(0, tot_w * win, win):
            seg = samples[idx_i:idx_i + win]
            w_rms = math.sqrt(sum(v * v for v in seg) / len(seg))
            if w_rms >= 260.0:
                voiced_w += 1
        v_ratio = round(voiced_w / tot_w, 2)
        if rms_v < 110:
            lvl = '安静'
        elif rms_v < 320:
            lvl = '轻微环境声'
        elif rms_v < 1100:
            lvl = '有人说话或媒体声'
        else:
            lvl = '较大声响'
        act_d = round(n_samp / 16000.0, 2)
        w_bytes = b''
        if want_wav:
            buf = io.BytesIO()
            with wave.open(buf, 'wb') as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(pcm_data)
            w_bytes = buf.getvalue()
        return rms_v, peak_p, v_ratio, act_d, lvl, w_bytes

    rms, peak_pct, voice_ratio, actual_dur, level_label, wav_bytes = await asyncio.to_thread(
        _analyze_pcm_sync, raw_pcm, save_file or include_base64
    )
    saved_path = ''
    if save_file:
        def _save_wav_sync() -> str:
            sdir = _ensure_safe_snaps_dir(snaps_dir)
            if sdir is None:
                return ''
            ts = int(time.time())
            fname = f'mic_{ts}_{os.getpid()}_{secrets.token_hex(3)}.wav'
            sp = _write_snap_file_atomic(sdir, fname, wav_bytes)
            with contextlib.suppress(OSError):
                _prune_snaps_pattern(sdir, 'mic_*.wav', MAX_MIC_CLIPS_KEEP)
            return sp
        saved_path = await asyncio.to_thread(_save_wav_sync)
        if not saved_path and not include_base64:
            return 500, {'ok': False, 'error': '录音存储目录不可写或权限异常，未能保存音频文件'}

    out: dict[str, object] = {
        'ok': True,
        'action': 'record' if save_file else 'level',
        'duration_s': actual_dur,
        'sample_rate': 16000,
        'rms': round(rms, 1),
        'peak_pct': peak_pct,
        'voice_detected': bool(voice_ratio >= 0.15 or rms >= 280),
        'voice_ratio': voice_ratio,
        'sound_level': level_label,
        'hw_mic_muted': False,
        'captured_at': int(time.time()),
    }
    if saved_path:
        out['path'] = saved_path
        out['bytes'] = len(wav_bytes)
        out['mime'] = 'audio/wav'
    if include_base64 and wav_bytes:
        small, kind = wav_bytes, 'audio/wav'
        if len(small) > MAX_INLINE_BYTES:
            small, kind = await _speech_mp3(wav_bytes), 'audio/mpeg'
        if small and len(small) <= MAX_INLINE_BYTES:
            out['audio_base64'] = base64.b64encode(small).decode('ascii')
            out['audio_mime'] = kind
            if not saved_path:
                out['mime'] = kind
        else:
            out['audio_base64_omitted'] = True
            out['audio_base64_note'] = '录音放不进这次回复' + ('，请用 file.read 读取 path' if saved_path else '')
    return 200, out


def _detect_lan_ipv4() -> str:
    """Detect real LAN IPv4 while ignoring loopback and Clash/Mihomo TUN/CGNAT fake-IP interfaces."""
    skip_if_prefixes = ('lo', 'tun', 'tap', 'meta', 'mihomo', 'clash', 'utun', 'docker', 'br-', 'veth', 'virbr')
    fake_nets = (
        ipaddress.IPv4Network('198.18.0.0/15'),
        ipaddress.IPv4Network('100.64.0.0/10'),
    )
    try:
        r = subprocess.run(['ip', '-4', '-o', 'addr', 'show', 'up'], capture_output=True, text=True, timeout=2)
        if r.returncode == 0:
            fallback_ip = ''
            for ln in r.stdout.splitlines():
                parts = ln.split()
                if len(parts) < 4:
                    continue
                ifname = parts[1].strip().lower()
                if any(ifname.startswith(p) for p in skip_if_prefixes):
                    continue
                ip_s = parts[3].split('/', 1)[0]
                try:
                    ip_o = ipaddress.IPv4Address(ip_s)
                except ValueError:
                    continue
                if ip_o.is_loopback or ip_o.is_link_local or any(ip_o in fn for fn in fake_nets):
                    continue
                if ip_o.is_private:
                    return str(ip_o)
                if not fallback_ip:
                    fallback_ip = str(ip_o)
            if fallback_ip:
                return fallback_ip
    except Exception:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('192.168.1.1', 80))
            lip = s.getsockname()[0]
            ip_o = ipaddress.IPv4Address(lip)
            if not ip_o.is_loopback and not ip_o.is_link_local and not any(ip_o in fn for fn in fake_nets):
                return lip
    except Exception:
        pass
    return ''


def resolve_intercom_urls(
    *,
    conf_path: str | Path = '/etc/systemd/system/thinksmart-admin.service.d/local.conf',
    wan_access_path: str | Path = '/var/lib/thinksmart-admin/wan_access.json',
    auth_path: str | Path | None = None,
) -> dict[str, object]:
    """Dynamically resolve live HTTPS/VPS/LAN video-call links for this ThinkSmart device."""
    env_map: dict[str, str] = {}
    cp = Path(conf_path)
    if cp.is_file() and not cp.is_symlink():
        with contextlib.suppress(OSError):
            for ln in cp.read_text(encoding='utf-8', errors='replace').splitlines():
                ls = ln.strip()
                if not ls.startswith('Environment='):
                    continue
                rhs = ls[len('Environment='):].strip()
                try:
                    assigns = shlex.split(rhs)
                except ValueError:
                    assigns = [rhs.strip('"').strip("'")]
                for tok in assigns:
                    if '=' in tok:
                        k, v = tok.split('=', 1)
                        k = k.strip()
                        if re.fullmatch(r'[A-Z0-9_]+', k):
                            env_map[k] = v.strip()

    wan_enabled = False
    wp = Path(wan_access_path)
    if wp.is_file() and not wp.is_symlink():
        with contextlib.suppress(OSError, ValueError):
            wj = json.loads(wp.read_text(encoding='utf-8', errors='replace'))
            if isinstance(wj, dict) and 'enabled' in wj:
                wan_enabled = bool(wj.get('enabled'))
    elif auth_path is not None:
        ap = Path(auth_path)
        if ap.is_file() and not ap.is_symlink():
            with contextlib.suppress(OSError, ValueError):
                aj = json.loads(ap.read_text(encoding='utf-8', errors='replace'))
                if isinstance(aj, dict):
                    wan_enabled = bool(aj.get('enabled') or aj.get('wan_access_enabled') or aj.get('wan_enabled'))

    def _to_call_url(base: str, auto: bool = True) -> str:
        u = str(base or '').strip()
        if not u:
            return ''
        u = u.split('#', 1)[0]
        sp = urlsplit(u)
        path_s = sp.path or ''
        if path_s in ('', '/'):
            u = u.rstrip('/') + '/admin/'
        elif not u.endswith('/'):
            u += '/'
        # Plain http:// cannot invoke navigator.mediaDevices.getUserMedia() in mobile browsers
        use_auto = bool(auto and (sp.scheme or '').lower() == 'https')
        return u + ('#call-auto' if use_auto else '#call')

    wan_base = env_map.get('ADMIN_WAN_URL') or os.environ.get('ADMIN_WAN_URL', '')
    vps_base = env_map.get('ADMIN_VPS_URL') or os.environ.get('ADMIN_VPS_URL', '')
    lan_base = env_map.get('ADMIN_LAN_URL') or os.environ.get('ADMIN_LAN_URL', '')
    if not lan_base:
        lip = _detect_lan_ipv4()
        if lip:
            lan_base = f'http://{lip}:18091/admin/'

    wan_call = _to_call_url(wan_base) if wan_base else ''
    vps_call = _to_call_url(vps_base) if vps_base else ''
    lan_call = _to_call_url(lan_base) if lan_base else ''
    # Prefer HTTPS WAN (ONLY when enabled!) -> HTTPS VPS tunnel -> LAN fallback (never pick disabled wan_call)
    best_call = (wan_call if (wan_enabled and wan_call) else '') or vps_call or lan_call
    return {
        'call_url': best_call,
        'wan_url': wan_call,
        'vps_url': vps_call,
        'lan_url': lan_call,
        'wan_enabled': wan_enabled,
    }


def collect_device_diagnostics() -> dict[str, object]:
    """Collect read-only local appliance health (disk, RAM, CPU temp, services, Clash, tunnel)."""
    disks: dict[str, dict[str, object]] = {}
    for key, mp in (('root', '/'), ('muse_quota', '/var/lib/thinksmart-muse'), ('home_state', '/var/lib/thinksmart-home')):
        try:
            du = shutil.disk_usage(mp)
            disks[key] = {
                'total_mb': round(du.total / 1048576, 1),
                'used_mb': round(du.used / 1048576, 1),
                'free_mb': round(du.free / 1048576, 1),
                'used_pct': round((du.used * 100.0) / du.total, 1) if du.total else 0.0,
            }
        except OSError:
            pass

    mem: dict[str, object] = {}
    try:
        kv = {}
        for ln in Path('/proc/meminfo').read_text(encoding='utf-8').splitlines():
            if ':' in ln:
                k, v = ln.split(':', 1)
                parts = v.strip().split()
                if parts and parts[0].isdigit():
                    kv[k.strip()] = int(parts[0])
        if 'MemTotal' in kv:
            mem = {
                'total_mb': round(kv['MemTotal'] / 1024, 1),
                'available_mb': round(kv.get('MemAvailable', 0) / 1024, 1),
                'swap_used_mb': round(max(0, kv.get('SwapTotal', 0) - kv.get('SwapFree', 0)) / 1024, 1),
            }
    except OSError:
        pass

    loadavg = ''
    with contextlib.suppress(OSError):
        loadavg = ' '.join(Path('/proc/loadavg').read_text(encoding='utf-8').split()[:3])

    temps_c: list[float] = []
    for tp in sorted(Path('/sys/class/thermal').glob('thermal_zone*/temp')):
        with contextlib.suppress(OSError, ValueError):
            val = int(tp.read_text(encoding='utf-8').strip())
            if 1000 < val < 120000:
                temps_c.append(round(val / 1000.0, 1))

    _VALID_SYSD_STATES = frozenset({'active', 'inactive', 'activating', 'deactivating', 'failed', 'reloading'})
    sys_svcs = ('thinksmart-client', 'thinksmart-home', 'thinksmart-qqmusic', 'thinksmart-intercom', 'thinksmart-study', 'musegadget', 'thinksmart-intercom-tunnel')
    services: dict[str, str] = {sv: 'unknown' for sv in sys_svcs}
    try:
        r = subprocess.run(['systemctl', 'is-active', *(f'{sv}.service' for sv in sys_svcs)], capture_output=True, text=True, timeout=4)
        lines = [ln.strip() for ln in (r.stdout or '').splitlines()]
        for sv, st_s in zip(sys_svcs, lines):
            services[sv] = st_s if st_s in _VALID_SYSD_STATES else 'unknown'
    except Exception:
        pass
    ub_uid = os.getuid()
    run_as_ub = False
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        try:
            ub_uid = pwd.getpwnam('ubuntu').pw_uid
            run_as_ub = True
        except KeyError:
            ub_uid = 1000
    user_svcs = ('xiaozhi-hub', 'idle-blanker')
    for usv in user_svcs:
        services[usv] = 'unknown'
    try:
        env = dict(os.environ, XDG_RUNTIME_DIR=f'/run/user/{ub_uid}')
        kw_u: dict[str, object] = {'capture_output': True, 'text': True, 'timeout': 4, 'env': env}
        if run_as_ub:
            kw_u['user'] = 'ubuntu'
        r = subprocess.run(['systemctl', '--user', 'is-active', *(f'{usv}.service' for usv in user_svcs)], **kw_u)  # type: ignore[arg-type]
        lines_u = [ln.strip() for ln in (r.stdout or '').splitlines()]
        for usv, st_s in zip(user_svcs, lines_u):
            services[usv] = st_s if st_s in _VALID_SYSD_STATES else 'unknown'
    except Exception:
        pass

    tunnel_up = Path('/run/thinksmart-intercom-tunnel.up').is_file()
    clash_listening = False
    try:
        import socket
        with socket.create_connection(('127.0.0.1', 7890), timeout=0.4):
            clash_listening = True
    except OSError:
        clash_listening = False

    warnings: list[str] = []
    root_free = float((disks.get('root') or {}).get('free_mb') or 9999)
    if root_free < 500:
        warnings.append(f'根分区剩余空间偏低（仅 {root_free:.0f} MB）')
    if temps_c and max(temps_c) >= 72.0:
        warnings.append(f'设备温度偏高（最高 {max(temps_c):.1f}°C）')
    for core in ('thinksmart-client', 'thinksmart-home', 'idle-blanker'):
        if services.get(core) not in ('active', 'unknown'):
            warnings.append(f'核心服务 {core} 状态为 {services.get(core)}')

    return {
        'disks': disks,
        'memory': mem,
        'loadavg': loadavg,
        'max_temp_c': max(temps_c) if temps_c else None,
        'services': services,
        'tunnel_up': tunnel_up,
        'clash_proxy_up': clash_listening,
        'warnings': warnings,
    }


def run_safe_remediation(
    target: str,
    service: str = '',
    *,
    audit_file: str | Path | None = None,
) -> tuple[int, dict[str, object]]:
    tgt = str(target or '').strip().lower()
    if tgt == 'clean_cache':
        freed = 0
        removed = 0
        # Only prune stale temp snaps/clips/mic recordings and user cache files safely
        sdir = Path(DEFAULT_SNAPS_DIR)
        if sdir.is_dir() and not sdir.is_symlink():
            for pat, keep in (('snap_*.jpg', 1), ('clip_*.mp4', 1), ('mic_*.wav', 1)):
                rm_c, fr_c = _prune_snaps_pattern(sdir, pat, keep)
                removed += rm_c
                freed += fr_c
            now_t = time.time()
            for orphan in sdir.glob('.*'):
                try:
                    if orphan.is_symlink():
                        continue
                    st = orphan.lstat()
                    if (now_t - st.st_mtime) <= 1800:
                        continue
                    if orphan.is_file():
                        freed += st.st_size
                        orphan.unlink(missing_ok=True)
                        removed += 1
                    elif orphan.is_dir() and orphan.name.startswith('.clipwork_'):
                        shutil.rmtree(orphan, ignore_errors=True)
                        removed += 1
                except OSError:
                    continue
        for cache_dir in (Path('/home/ubuntu/.cache/pip'), Path('/tmp')):
            if not cache_dir.is_dir() or cache_dir.is_symlink():
                continue
            if cache_dir.name == 'pip':
                for f in cache_dir.rglob('*'):
                    try:
                        st = os.lstat(f)
                        if stat.S_ISREG(st.st_mode):
                            f.unlink()
                            freed += st.st_size
                            removed += 1
                    except OSError:
                        continue
            else:
                now_t = time.time()
                for f in cache_dir.glob('thinksmart-tmp-*'):
                    try:
                        st = os.lstat(f)
                        if stat.S_ISREG(st.st_mode) and (now_t - st.st_mtime) > 3600:
                            f.unlink()
                            freed += st.st_size
                            removed += 1
                    except OSError:
                        continue
        append_audit('sys', 'local', 'clean_cache', True, f'removed={removed} freed={freed}B', '', path=audit_file)
        return 200, {'ok': True, 'target': 'clean_cache', 'removed_files': removed, 'freed_kb': round(freed / 1024, 1), 'message': f'已清理 {removed} 个临时缓存文件（释放 {round(freed / 1024, 1)} KB）'}

    if tgt == 'restart_service':
        sv = str(service or '').strip().lower().removesuffix('.service')
        if sv not in SAFE_RESTART_SERVICES:
            return 403, {
                'ok': False,
                'error': f'安全策略禁止通过 Muse 重启服务「{sv}」（仅允许：{", ".join(SAFE_RESTART_SERVICES)}）',
                'allowed_services': list(SAFE_RESTART_SERVICES),
            }
        req_plg = _RESTART_SERVICE_PLUGIN.get(sv)
        if req_plg:
            try:
                import thinksmart_plugins as _ts_plg
                if not _ts_plg.is_plugin_enabled(req_plg):
                    return 409, {'ok': False, 'feature_disabled': req_plg, 'service': sv, 'error': f'对应插件（{req_plg}）未开启，禁止重启 {sv}'}
            except Exception:
                pass
        if sv == 'thinksmart-intercom' and os.path.exists('/run/user/1000/intercom-call-active'):
            return 409, {'ok': False, 'busy': True, 'service': sv, 'error': '当前正在可视对讲通话中，暂不允许重启对讲服务'}
        scope, unit = SAFE_RESTART_SERVICES[sv]
        try:
            if scope == 'user':
                ub_uid = os.getuid()
                kw_u: dict[str, object] = {'capture_output': True, 'text': True, 'timeout': 15}
                if hasattr(os, 'geteuid') and os.geteuid() == 0:
                    with contextlib.suppress(KeyError):
                        ub_uid = pwd.getpwnam('ubuntu').pw_uid
                        kw_u['user'] = 'ubuntu'
                kw_u['env'] = dict(os.environ, XDG_RUNTIME_DIR=f'/run/user/{ub_uid}')
                r = subprocess.run(['systemctl', '--user', 'restart', unit], **kw_u)  # type: ignore[arg-type]
                ok = r.returncode == 0
                err_s = (r.stderr or r.stdout or '').strip()[:200]
                append_audit('sys', sv, 'restart_service', ok, f'rc={r.returncode}', err_s, path=audit_file)
                if not ok:
                    return 502, {'ok': False, 'service': sv, 'error': err_s or f'重启 {sv} 失败'}
                return 200, {'ok': True, 'service': sv, 'message': f'已安全重启服务 {sv}'}
            if os.geteuid() == 0:
                subprocess.run(['systemctl', 'reset-failed', unit], capture_output=True, text=True, timeout=5)
                r = subprocess.run(['systemctl', 'restart', unit], capture_output=True, text=True, timeout=18)
                ok = r.returncode == 0
                err_s = (r.stderr or r.stdout or '').strip()[:200]
                append_audit('sys', sv, 'restart_service', ok, f'rc={r.returncode}', err_s, path=audit_file)
                if not ok:
                    return 502, {'ok': False, 'service': sv, 'error': err_s or f'重启 {sv} 失败'}
                return 200, {'ok': True, 'service': sv, 'message': f'已安全重启服务 {sv}'}
            st_c, cj = call_muse_ctl_sock('restart-service', {'service': sv}, timeout_s=22.0)
            ok = (st_c == 200 and bool(cj.get('ok')))
            err_s = str(cj.get('error') or '')[:200]
            append_audit('sys', sv, 'restart_service', ok, f'ctl={st_c}', err_s, path=audit_file)
            if not ok:
                out_e: dict[str, object] = {'ok': False, 'service': sv, 'error': err_s or f'重启 {sv} 失败'}
                if cj.get('disabled') and req_plg:
                    out_e['feature_disabled'] = req_plg
                if cj.get('busy'):
                    out_e['busy'] = True
                return (st_c if 400 <= st_c < 600 else 502), out_e
            return 200, {'ok': True, 'service': sv, 'message': str(cj.get('message') or f'已安全重启服务 {sv}')}
        except Exception as exc:
            append_audit('sys', sv, 'restart_service', False, 'exc', str(exc)[:160], path=audit_file)
            return 502, {'ok': False, 'service': sv, 'error': str(exc)[:200]}

    return 400, {'ok': False, 'error': f'不支持的自愈动作: {tgt}（支持 clean_cache / restart_service）'}


DEFAULT_MUSE_CTL_SOCK = '/run/thinksmart-muse-ctl.sock'
DEFAULT_TUTOR_STATE_DIR = '/var/lib/thinksmart-tutor'
MAX_CHAT_ROWS_SEARCHED = 20_000
DEFAULT_XIAOZHI_CHAT_DB = '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/data/chat.db'


def call_muse_ctl_sock(
    cmd: str,
    body: dict[str, object] | None = None,
    *,
    timeout_s: float = 15.0,
    sock_path: str | Path | None = None,
) -> tuple[int, dict[str, object]]:
    """Send a single allowlisted command to root-side thinksmart-muse-ctl over its Unix socket."""
    import socket

    sp = str(sock_path or DEFAULT_MUSE_CTL_SOCK)
    req_bytes = (json.dumps({'cmd': str(cmd), 'body': body or {}}, ensure_ascii=False) + '\n').encode('utf-8')
    if len(req_bytes) > 8000:
        return 400, {'ok': False, 'error': '控制请求体积超限'}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(max(2.0, min(35.0, float(timeout_s))))
            s.connect(sp)
            s.sendall(req_bytes)
            chunks: list[bytes] = []
            total = 0
            while total < 262144:
                buf = s.recv(16384)
                if not buf:
                    break
                chunks.append(buf)
                total += len(buf)
                if b'\n' in buf:
                    break
        raw = b''.join(chunks).decode('utf-8', errors='replace').strip()
        if not raw:
            return 502, {'ok': False, 'error': '特权控制服务未返回数据'}
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return 502, {'ok': False, 'error': '特权控制服务返回格式异常'}
        if parsed.get('bad_request'):
            return 400, parsed
        if parsed.get('disabled') or parsed.get('busy'):
            return 409, parsed
        return (200 if parsed.get('ok') else 502), parsed
    except FileNotFoundError:
        return 503, {'ok': False, 'error': '特权控制套接字未就绪（thinksmart-muse-ctl.socket）'}
    except PermissionError:
        return 403, {'ok': False, 'error': '无权访问特权控制套接字'}
    except Exception as exc:
        return 502, {'ok': False, 'error': f'特权控制调用失败: {type(exc).__name__}: {exc}'[:200]}


def _safe_read_json_list(p: Path, max_bytes: int = 2 * 1024 * 1024) -> list[dict[str, object]]:
    try:
        if os.path.islink(p.parent) or os.path.islink(p) or not p.is_file():
            return []
        fd = os.open(p, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                return []
            with os.fdopen(fd, 'r', encoding='utf-8') as rf:
                fd = -1
                data = json.loads(rf.read())
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
    except (OSError, ValueError):
        return []
    return []


def read_tutor_records(
    params: dict[str, object] | None = None,
    *,
    state_dir: str | Path | None = None,
) -> tuple[int, dict[str, object]]:
    """Read-only access to thinksmart-tutor history.json and mistake_book.json (no service wake needed)."""
    b = params if isinstance(params, dict) else {}
    act = str(b.get('action') or 'summary').strip().lower()
    sdir = Path(state_dir or DEFAULT_TUTOR_STATE_DIR)
    lim = max(1, min(30, _safe_int(b.get('limit'), 10)))
    subj_q = str(b.get('subject') or '').strip().lower()
    kw = str(b.get('query') or '').strip().lower()
    only_ungrad = _safe_bool(b.get('only_ungraduated'), False)

    hist = _safe_read_json_list(sdir / 'history.json')
    mistakes = _safe_read_json_list(sdir / 'mistake_book.json')

    def _brief_hist(it: dict[str, object]) -> dict[str, object]:
        steps = it.get('steps') if isinstance(it.get('steps'), list) else []
        prog = it.get('progress') if isinstance(it.get('progress'), dict) else {}
        return {
            'id': str(it.get('id') or ''),
            'title': str(it.get('title') or '')[:80],
            'subject': str(it.get('subject') or ''),
            'question': str(it.get('question') or '')[:260],
            'mode': str(it.get('mode') or ''),
            'teach_mode': str(it.get('teach_mode') or ''),
            'created_at': it.get('created_at'),
            'step_count': len(steps),
            'progress': prog.get('step') if 'step' in prog else prog,
            'has_mistake': bool(it.get('mistake_id')),
        }

    def _brief_mistake(it: dict[str, object]) -> dict[str, object]:
        return {
            'id': str(it.get('id') or ''),
            'title': str(it.get('title') or '')[:80],
            'question': str(it.get('question') or '')[:260],
            'subject': str(it.get('subject') or ''),
            'error_tag': str(it.get('error_tag') or ''),
            'weak_focus': str(it.get('weak_focus') or '')[:160],
            'weak_step': it.get('weak_step'),
            'stage': it.get('stage'),
            'graduated': bool(it.get('graduated')),
            'retest_pass_count': _safe_int(it.get('retest_pass_count'), 0),
            'created_at': it.get('created_at'),
            'next_review_at': it.get('next_review_at'),
        }

    def _match(it: dict[str, object]) -> bool:
        if subj_q and subj_q not in str(it.get('subject') or '').lower() and subj_q not in str(it.get('title') or '').lower():
            return False
        if kw:
            blob = ' '.join(str(it.get(k) or '') for k in ('title', 'question', 'subject', 'error_tag', 'weak_focus')).lower()
            if kw not in blob:
                return False
        return True

    if act == 'detail':
        iid = str(b.get('id') or '').strip()
        if not iid:
            return 400, {'ok': False, 'error': '查询详情需提供记录 id'}
        item = next((x for x in mistakes if str(x.get('id') or '') == iid), None)
        kind = 'mistake'
        if item is None:
            item = next((x for x in hist if str(x.get('id') or '') == iid), None)
            kind = 'history'
        if item is None:
            return 404, {'ok': False, 'error': f'未找到讲题或错题记录「{iid}」'}
        raw_steps = item.get('steps') if isinstance(item.get('steps'), list) else []
        steps_clean = []
        for idx, st_obj in enumerate(raw_steps[:12]):
            if isinstance(st_obj, dict):
                st_num = _safe_int(st_obj.get('step'), idx + 1) if st_obj.get('step') is not None else (idx + 1)
                steps_clean.append({
                    'step': st_num,
                    'title': str(st_obj.get('title') or st_obj.get('heading') or '')[:80],
                    'summary': str(st_obj.get('speech') or st_obj.get('say') or st_obj.get('text') or st_obj.get('board') or '')[:260],
                })
        out_d = _brief_mistake(item) if kind == 'mistake' else _brief_hist(item)
        out_d['question'] = str(item.get('question') or '')[:800]
        out_d['steps'] = steps_clean
        return 200, {'ok': True, 'action': 'detail', 'kind': kind, 'item': out_d}

    if act == 'history':
        filt = [x for x in hist if _match(x)]
        filt.sort(key=lambda x: _safe_num(x.get('created_at'), 0.0), reverse=True)
        return 200, {
            'ok': True, 'action': 'history', 'total': len(hist), 'matched': len(filt),
            'items': [_brief_hist(x) for x in filt[:lim]],
        }

    if act == 'mistakes':
        filt = [x for x in mistakes if _match(x) and (not only_ungrad or not x.get('graduated'))]
        filt.sort(key=lambda x: _safe_num(x.get('updated_at'), _safe_num(x.get('created_at'), 0.0)), reverse=True)
        return 200, {
            'ok': True, 'action': 'mistakes', 'total': len(mistakes), 'matched': len(filt),
            'ungraduated_count': sum(1 for x in mistakes if not x.get('graduated')),
            'items': [_brief_mistake(x) for x in filt[:lim]],
        }

    if act == 'summary':
        hist_sorted = sorted(hist, key=lambda x: _safe_num(x.get('created_at'), 0.0), reverse=True)
        mis_sorted = sorted(mistakes, key=lambda x: _safe_num(x.get('updated_at'), _safe_num(x.get('created_at'), 0.0)), reverse=True)
        subjects: dict[str, int] = {}
        now_ts = time.time()
        due_cnt = 0
        for m in mistakes:
            s = str(m.get('subject') or '未分类').strip() or '未分类'
            subjects[s] = subjects.get(s, 0) + 1
            nra = _safe_num(m.get('next_review_at'), 0.0)
            if not m.get('graduated') and nra > 0 and nra <= now_ts:
                due_cnt += 1
        return 200, {
            'ok': True,
            'action': 'summary',
            'history_count': len(hist),
            'mistake_count': len(mistakes),
            'ungraduated_mistakes': sum(1 for x in mistakes if not x.get('graduated')),
            'due_review_mistakes': due_cnt,
            'subjects': subjects,
            'recent_history': [_brief_hist(x) for x in hist_sorted[:min(lim, 8)]],
            'recent_mistakes': [_brief_mistake(x) for x in mis_sorted[:min(lim, 8)]],
        }

    return 400, {'ok': False, 'error': f'不支持的讲题记录操作: {act}（支持 summary / history / mistakes / detail）'}


def _latency_lines(raw: object) -> list[dict[str, object]]:
    """Each line's numbers now and over 6 and 24 hours, without the points the screen draws its curves from."""
    out: list[dict[str, object]] = []
    for line in raw if isinstance(raw, list) else []:
        if not isinstance(line, dict):
            continue
        item = {k: line.get(k) for k in (
            'name', 'status', 'stale', 'latest_ms', 'avg_ms', 'min_ms', 'max_ms', 'p96_ms', 'loss_pct', 'avail_pct',
        ) if line.get(k) is not None}
        win = line.get('win') if isinstance(line.get('win'), dict) else {}
        for span in ('6h', '24h'):
            w = win.get(span)
            if isinstance(w, dict):
                item[span] = {f'{k}_pct' if k == 'loss' else f'{k}_ms': w[k] for k in ('avg', 'max', 'loss') if w.get(k) is not None}
        out.append(item)
    return out


def _monitor_services(
    kuma: dict[str, object] | None,
    *,
    action: str = 'summary',
    node_filter: str = '',
) -> tuple[dict[str, object], list[str]]:
    """Uptime Kuma's services as plain rows, plus warnings for down services."""
    all_rows = [r for r in (kuma.get('rows') if isinstance(kuma, dict) else None) or [] if isinstance(r, dict)]
    nf = str(node_filter or '').strip().lower()
    rows = [r for r in all_rows if not nf or nf in str(r.get('name') or '').lower()]
    if action == 'offline':
        rows = [r for r in rows if r.get('status') != 1]
    rows.sort(key=lambda r: r.get('status') == 1)   # trouble first: a long list is cut at the end
    words = {0: 'down', 1: 'up', 2: 'pending', 3: 'maintenance'}
    warnings = [f"{str(r.get('name') or '服务')} 当前异常" for r in rows if r.get('status') == 0][:10]
    out: dict[str, object] = {'services': [{
        'name': str(r.get('name') or ''),
        'status': words.get(r.get('status'), 'unknown'),
        **({'ping_ms': r['ping']} if r.get('ping') is not None else {}),
        **({f'{k}_uptime_pct': round(100.0 * r[k], 2) for k in ('day', 'week') if isinstance(r.get(k), (int, float))}),
    } for r in rows[:64]]}
    if isinstance(kuma, dict) and (kuma.get('stale') or not all_rows):
        out['services_note'] = '服务监控暂时没有最新数据' + (f"（{kuma['error']}）" if kuma.get('error') else '')
    elif len(rows) > 64:
        out['services_note'] = f'共 {len(rows)} 项服务，有问题的排在前面，这里只列了 64 项'
    return out, warnings


def _node_quota(state: dict[str, object], sid: object) -> dict[str, object] | None:
    """This month's traffic of one server, in GB."""
    tr = state.get('traffic') if isinstance(state.get('traffic'), dict) else {}
    if not (tr.get('available') and tr.get('server_id') == sid):
        tr = state.get('traffic_cached') if isinstance(state.get('traffic_cached'), dict) else {}
    if not (tr.get('available') and tr.get('server_id') == sid):
        extra = state.get('extra_traffic') if isinstance(state.get('extra_traffic'), dict) else {}
        tr = extra.get(str(sid)) if isinstance(extra.get(str(sid)), dict) else {}
    limit = _safe_num(tr.get('limit_bytes'), 0.0)
    if tr.get('available') is not True or limit <= 0:
        return None
    left = tr.get('remaining_bytes')
    return {
        'used_gb': round(_safe_num(tr.get('used_bytes'), 0.0) / 1e9, 1),
        'limit_gb': round(limit / 1e9),
        'left_gb': None if left is None else round(_safe_num(left, 0.0) / 1e9, 1),
        'until': str(tr.get('to') or '')[:10],
        # Counting began in the middle of this period, so the real use is higher.
        **({'partial': True} if left is None else {}),
    }


def format_monitor_nodes(
    state_data: dict[str, object] | None,
    *,
    kuma: dict[str, object] | None = None,
    voice_summary: str = '',
    latency_data: dict[str, object] | None = None,
    action: str = 'summary',
    node_filter: str = '',
) -> tuple[int, dict[str, object]]:
    """Format thinksmart-monitor /api/state payload into clean per-node telemetry."""
    if not isinstance(state_data, dict):
        return 503, {'ok': False, 'error': '哪吒监控服务未响应或未配置'}
    if not state_data.get('nezha_configured', True):
        if isinstance(kuma, dict):
            svc_payload, svc_warns = _monitor_services(kuma, action=action, node_filter=node_filter)
            k_rows = [r for r in (kuma.get('rows') or []) if isinstance(r, dict)]
            k_up = sum(1 for r in k_rows if r.get('status') == 1)
            return 200, {'ok': True, 'action': action, 'connected': not kuma.get('stale'), 'online_count': k_up,
                         'total_count': len(k_rows), 'matched_count': len(svc_payload['services']),
                         'voice_summary': str(voice_summary or '').strip(), 'warnings': svc_warns, 'nodes': [], **svc_payload}
        return 409, {'ok': False, 'error': '尚未配置服务器监控面板'}
    raw_servers = state_data.get('servers')
    servers = [s for s in raw_servers if isinstance(s, dict)] if isinstance(raw_servers, list) else []

    nf = str(node_filter or '').strip().lower()
    nodes_out: list[dict[str, object]] = []
    warnings: list[str] = []
    notes: list[str] = []
    age, gap = state_data.get('age'), state_data.get('panel_gap')
    since = state_data.get('offline_since') if isinstance(state_data.get('offline_since'), dict) else {}
    lines_now = state_data.get('isp_map') if isinstance(state_data.get('isp_map'), dict) else {}
    if not state_data.get('connected', True):
        notes.append('监控面板暂时连不上' + (f'，下面是 {max(1, round(age / 60))} 分钟前的数据' if isinstance(age, (int, float)) and age >= 60 else ''))
    if isinstance(gap, dict) and gap.get('count'):
        notes.append(f"{gap['count']} 台服务器同时没有上报，多半是监控面板那边的问题，服务器本身不一定有事")
    online_cnt = 0
    for s in servers:
        raw_alive = s.get('alive')
        alive: bool | None = True if raw_alive is True else (False if raw_alive is False else None)
        if alive is True:
            online_cnt += 1
        sid = s.get('id')
        name = str(s.get('name') or (sid if sid is not None else ''))
        if nf and (sid is None or nf != str(sid).lower()) and nf not in name.lower():
            continue
        mem_tot = _safe_num(s.get('mem_total'), 0.0)
        mem_used = _safe_num(s.get('mem_used'), 0.0)
        mem_pct = round((mem_used * 100.0) / mem_tot, 1) if mem_tot > 0 else None
        disk_tot = _safe_num(s.get('disk_total'), 0.0)
        disk_used = _safe_num(s.get('disk_used'), 0.0)
        disk_pct = round((disk_used * 100.0) / disk_tot, 1) if disk_tot > 0 else None
        cpu_pct = round(_safe_num(s.get('cpu'), 0.0), 1)
        net_in_gb = round(_safe_num(s.get('net_in_transfer'), 0.0) / (1024 ** 3), 2)
        net_out_gb = round(_safe_num(s.get('net_out_transfer'), 0.0) / (1024 ** 3), 2)
        item: dict[str, object] = {
            'id': sid,
            'name': name,
            'country': str(s.get('country') or ''),
            'route': str(s.get('route') or ''),
            'alive': alive,
            'cpu_pct': cpu_pct,
            'mem_pct': mem_pct,
            'mem_used_gb': round(mem_used / (1024 ** 3), 2) if mem_tot > 0 else None,
            'mem_total_gb': round(mem_tot / (1024 ** 3), 2) if mem_tot > 0 else None,
            'disk_pct': disk_pct,
            'load_1': round(_safe_num(s.get('load_1'), 0.0), 2),
            'load_5': round(_safe_num(s.get('load_5'), 0.0), 2),
            'net_in_kbps': round(_safe_num(s.get('net_in_speed'), 0.0) / 1024.0, 1),
            'net_out_kbps': round(_safe_num(s.get('net_out_speed'), 0.0) / 1024.0, 1),
            'net_in_gb': net_in_gb,
            'net_out_gb': net_out_gb,
            'traffic_limit': str(s.get('traffic_limit') or ''),
            'traffic_type': str(s.get('traffic_type') or ''),
            'traffic_reset_day': s.get('traffic_reset_day'),
            'uptime_hours': round(_safe_num(s.get('uptime'), 0.0) / 3600.0, 1),
            'expires': str(s.get('expires') or '')[:10],
            'price': str(s.get('price') or ''),
        }
        quota = _node_quota(state_data, sid)
        if quota:
            item['quota'] = quota
        if s.get('auto_renewal') is True:
            item['auto_renewal'] = True
        now = lines_now.get(str(sid))
        if alive is True and isinstance(now, dict):
            item['latency_now'] = {str(k): {'ms': v.get('ms'), 'loss_pct': v.get('loss'), 'status': v.get('status')}
                                   for k, v in now.items() if isinstance(v, dict)}
        off_at = _safe_num(since.get(str(sid)), 0.0)
        if alive is False and off_at > 0:
            try:
                import thinksmart_tz as _ts_tz
                item['offline_since'] = _ts_tz.local_dt(off_at).strftime('%Y-%m-%d %H:%M')
            except Exception:
                item['offline_since'] = time.strftime('%Y-%m-%d %H:%M', time.localtime(off_at))
        if alive is False:
            warnings.append(f'{name} 当前离线')
        elif alive is True:
            if cpu_pct >= 85.0:
                warnings.append(f'{name} CPU 偏高 ({cpu_pct}%)')
            if mem_pct is not None and mem_pct >= 90.0:
                warnings.append(f'{name} 内存偏高 ({mem_pct}%)')
            if disk_pct is not None and disk_pct >= 90.0:
                warnings.append(f'{name} 磁盘偏高 ({disk_pct}%)')
        if action == 'offline' and alive is not False and cpu_pct < 85.0 and (mem_pct or 0) < 90.0 and (disk_pct or 0) < 90.0:
            continue
        nodes_out.append(item)

    out: dict[str, object] = {
        'ok': True,
        'action': action,
        'connected': bool(state_data.get('connected', True)),
        'online_count': online_cnt,
        'total_count': len(servers),
        'matched_count': len(nodes_out),
        'voice_summary': str(voice_summary or '').strip(),
        'warnings': warnings,
        'nodes': nodes_out[:40],
    }
    if notes:
        out['note'] = '；'.join(notes)
    if isinstance(kuma, dict):
        svc_payload, svc_warns = _monitor_services(kuma, action=action, node_filter=node_filter)
        out.update(svc_payload)
        if svc_warns:
            out['warnings'] = list(out['warnings']) + svc_warns
    if isinstance(latency_data, dict):
        names = {str(s.get('id')): str(s.get('name') or '') for s in servers}
        out['latency'] = {
            sid: {'node': names.get(sid, ''), 'lines': _latency_lines(d.get('carriers')), 'updated_at': d.get('updated_at')}
            for sid, d in latency_data.items() if isinstance(d, dict)
        }
        left = [str(n['name']) for n in nodes_out if n['alive'] is True and str(n['id']) not in out['latency']]
        if left:
            out['latency_note'] = (f"这几台没有带 6 小时和 24 小时的统计：{'、'.join(left[:12])}{' 等' if len(left) > 12 else ''}。"
                                   '每台现在的延迟都在 latency_now 里，要看统计请带上 node 单独查')
    return 200, out


def _clean_chat_text(content: object) -> str:
    s = str(content or '')
    s = re.sub(r'\[(?:系统提示|system)[^\]]*\]', '', s, flags=re.I)
    return re.sub(r'\s+', ' ', s).strip()


def _discover_xiaozhi_devices(con, tables: set[str]) -> list[str]:
    devs: list[str] = []
    if 'messages' in tables:
        for (d,) in con.execute('SELECT device FROM messages GROUP BY device ORDER BY MAX(created) DESC').fetchall():
            ds = str(d or '').strip()
            if ds and ds not in devs:
                devs.append(ds)
    if 'device_memory' in tables:
        for (d,) in con.execute('SELECT device FROM device_memory ORDER BY updated DESC').fetchall():
            ds = str(d or '').strip()
            if ds and ds not in devs:
                devs.append(ds)
    return devs


def _pick_default_xiaozhi_device(devs: list[str]) -> str:
    return next((d for d in devs if 'selftest' not in d.lower()), None) or (devs[0] if devs else 'default')


def xiaozhi_memory_action(
    params: dict[str, object] | None = None,
    *,
    db_path: str | Path | None = None,
    audit_file: str | Path | None = None,
) -> tuple[int, dict[str, object]]:
    """Read Xiaozhi chat history & long-term device_memory, or safely append/update memory."""
    import sqlite3

    b = params if isinstance(params, dict) else {}
    act = str(b.get('action') or 'summary').strip().lower()
    db_p = Path(db_path or DEFAULT_XIAOZHI_CHAT_DB)
    pref_dev = str(b.get('device') or '').strip()
    if pref_dev and (len(pref_dev) > 64 or _CTRL_RE.search(pref_dev)):
        return 400, {'ok': False, 'error': 'device 参数格式无效'}
    lim = max(1, min(60, _safe_int(b.get('limit'), 15)))
    kw = str(b.get('query') or '').strip().lower()
    model_filter = str(b.get('model') or '').strip()

    if act in ('summary', 'history', 'get_memory'):
        if db_p.parent.is_symlink() or db_p.is_symlink() or not db_p.is_file():
            return 200, {
                'ok': True, 'action': act, 'device': pref_dev or 'default',
                'memory': {'summary': '', 'version': 0, 'updated': None},
                'messages': [], 'note': '小智对话数据库尚未生成（首次对话后自动创建）',
            }
        try:
            con = sqlite3.connect(f'{db_p.resolve().as_uri()}?mode=ro', uri=True, timeout=2.5)
            try:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                devs = _discover_xiaozhi_devices(con, tables)
                chosen = pref_dev if pref_dev else _pick_default_xiaozhi_device(devs)
                mem_obj: dict[str, object] = {'device': chosen, 'summary': '', 'version': 0, 'source': '', 'updated': None}
                if 'device_memory' in tables:
                    row = con.execute('SELECT summary, version, source, updated FROM device_memory WHERE device=?', (chosen,)).fetchone()
                    if row:
                        mem_obj = {
                            'device': chosen,
                            'summary': str(row[0] or ''),
                            'version': int(row[1] or 0),
                            'source': str(row[2] or ''),
                            'updated': row[3],
                        }
                if act == 'get_memory':
                    return 200, {'ok': True, 'action': 'get_memory', 'devices': devs, 'memory': mem_obj}

                msgs: list[dict[str, object]] = []
                if 'messages' in tables:
                    # The newest lines first; a keyword is looked for in everything that is kept.
                    where, args = "device=? AND role IN ('user','assistant') AND (tool_calls IS NULL OR tool_calls='')", [chosen]
                    if model_filter:
                        where += ' AND model=?'
                        args.append(model_filter)
                    rows = con.execute(
                        f'SELECT id, model, role, content, tool_calls, created FROM messages WHERE {where} ORDER BY id DESC LIMIT ?',
                        (*args, MAX_CHAT_ROWS_SEARCHED if kw else lim * 4),
                    )
                    for mid, m_name, role, content, tool_calls, created in rows:
                        if role not in ('user', 'assistant') or tool_calls:
                            continue
                        txt = _clean_chat_text(content)
                        if not txt:
                            continue
                        if kw and kw not in txt.lower():
                            continue
                        msgs.append({
                            'id': int(mid),
                            'model': str(m_name or ''),
                            'role': 'user' if role == 'user' else 'assistant',
                            'text': txt[:360],
                            'time': _safe_num(created, 0.0),
                        })
                        if len(msgs) >= lim:
                            break
                    msgs.reverse()
                out: dict[str, object] = {
                    'ok': True,
                    'action': act,
                    'device': chosen,
                    'devices': devs,
                    'message_count': len(msgs),
                    'messages': msgs,
                }
                if act == 'summary':
                    out['memory'] = mem_obj
                return 200, out
            finally:
                con.close()
        except Exception as exc:
            return 502, {'ok': False, 'error': f'读取小智记忆库失败: {type(exc).__name__}: {exc}'[:180]}

    if act in ('append_memory', 'set_memory'):
        if db_p.parent.is_symlink() or db_p.is_symlink():
            return 409, {'ok': False, 'error': '拒绝写入符号链接数据库'}
        note_txt = str(b.get('note') or b.get('text') or '').strip() if act == 'append_memory' else str(b.get('summary') or b.get('text') or '').strip()
        if act == 'append_memory' and not note_txt:
            return 400, {'ok': False, 'error': '追加记忆需提供 note 内容'}
        if act == 'set_memory' and not note_txt and not (b.get('clear') is True or b.get('allow_empty') is True):
            return 400, {'ok': False, 'error': '覆盖记忆需提供非空 summary 内容（如需清空请显式传 clear=true）'}
        if len(note_txt) > (500 if act == 'append_memory' else 4000):
            return 400, {'ok': False, 'error': '记忆内容超出长度限制'}
        try:
            db_p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _chown_ubuntu_if_root(db_p.parent)
            con = sqlite3.connect(str(db_p), timeout=3.0, isolation_level=None)
            try:
                jm_row = con.execute('PRAGMA journal_mode').fetchone()
                if not jm_row or str(jm_row[0] or '').lower() != 'wal':
                    with contextlib.suppress(sqlite3.OperationalError):
                        con.execute('PRAGMA journal_mode=WAL')
                con.execute(
                    'CREATE TABLE IF NOT EXISTS device_memory ('
                    'device TEXT PRIMARY KEY, summary TEXT NOT NULL DEFAULT "", '
                    'version INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT "", updated REAL NOT NULL)'
                )
                con.execute('BEGIN IMMEDIATE')
                try:
                    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    chosen = pref_dev if pref_dev else _pick_default_xiaozhi_device(_discover_xiaozhi_devices(con, tables))
                    row = con.execute('SELECT summary, version FROM device_memory WHERE device=?', (chosen,)).fetchone()
                    old_sum = str(row[0] or '') if row else ''
                    cur_ver = int(row[1] or 0) if row else 0
                    if act == 'append_memory':
                        existing_lines = [ln.strip() for ln in old_sum.splitlines() if ln.strip()]
                        clean_note = re.sub(r'[\r\n]+', ' ', note_txt).strip()
                        if clean_note in existing_lines:
                            con.execute('ROLLBACK')
                            return 200, {'ok': True, 'action': act, 'device': chosen, 'duplicate': True, 'version': cur_ver, 'summary': old_sum, 'message': '该条备忘已在小智长期记忆中'}
                        new_sum = (old_sum.rstrip() + '\n' + clean_note).strip() if old_sum.strip() else clean_note
                        if len(new_sum) > 4000:
                            con.execute('ROLLBACK')
                            return 400, {'ok': False, 'error': '小智长期记忆总长度超过 4000 字上限，请先用 set_memory 精简整理'}
                    else:
                        new_sum = note_txt
                    new_ver = cur_ver + 1
                    now_ts = time.time()
                    con.execute(
                        'INSERT INTO device_memory(device, summary, version, source, updated) VALUES (?, ?, ?, ?, ?) '
                        'ON CONFLICT(device) DO UPDATE SET summary=excluded.summary, version=excluded.version, source=excluded.source, updated=excluded.updated',
                        (chosen, new_sum, new_ver, 'muse', now_ts),
                    )
                    con.execute('COMMIT')
                except BaseException:
                    with contextlib.suppress(Exception):
                        con.execute('ROLLBACK')
                    raise
            finally:
                con.close()
            for f_fix in (db_p, Path(f'{db_p}-wal'), Path(f'{db_p}-shm')):
                if f_fix.is_file() and not f_fix.is_symlink():
                    with contextlib.suppress(OSError):
                        os.chmod(f_fix, 0o600)
                    _chown_ubuntu_if_root(f_fix)
            append_audit('memory', chosen, act, True, f'v{new_ver} len={len(new_sum)}', note_txt[:100], path=audit_file)
            return 200, {
                'ok': True, 'action': act, 'device': chosen, 'version': new_ver,
                'summary': new_sum, 'message': '已同步写入小智长期记忆',
            }
        except Exception as exc:
            append_audit('memory', pref_dev or 'default', act, False, 'error', str(exc)[:120], path=audit_file)
            return 502, {'ok': False, 'error': f'写入小智记忆失败: {type(exc).__name__}: {exc}'[:180]}

    return 400, {'ok': False, 'error': f'不支持的小智记忆操作: {act}（支持 summary / history / get_memory / append_memory / set_memory）'}


def _describe_lux(lux: float | None) -> str:
    if lux is None:
        return '未知'
    if lux < 1.0:
        return '极暗/关灯'
    if lux < 10.0:
        return '微暗/夜灯'
    if lux < 50.0:
        return '室内偏暗'
    if lux < 300.0:
        return '室内正常'
    return '明亮/日照'


def read_local_sensors(
    *,
    display_snap: dict[str, object] | None = None,
    screen_phase: str = 'awake',
    mic_on: bool = True,
    ctl_switches: dict[str, object] | None = None,
    iio_root: str | Path = '/sys/bus/iio/devices',
) -> dict[str, object]:
    """Read local ambient light (Lux), BMA253 gravity orientation, thermal, and hardware switches."""
    bs = display_snap if isinstance(display_snap, dict) else {}
    lux_raw = bs.get('lux')
    lux = round(float(lux_raw), 2) if isinstance(lux_raw, (int, float)) and not isinstance(lux_raw, bool) and math.isfinite(float(lux_raw)) else None

    accel_x = accel_y = accel_z = None
    rot_deg = None
    orientation = 'unknown'
    orientation_label = '未知'
    try:
        root_p = Path(iio_root)
        if root_p.is_dir():
            for dev in sorted(root_p.glob('iio:device*')):
                xp = dev / 'in_accel_x_raw'
                yp = dev / 'in_accel_y_raw'
                if xp.is_file() and yp.is_file():
                    accel_x = int(xp.read_text(encoding='utf-8').strip())
                    accel_y = int(yp.read_text(encoding='utf-8').strip())
                    zp = dev / 'in_accel_z_raw'
                    if zp.is_file():
                        with contextlib.suppress(OSError, ValueError):
                            accel_z = int(zp.read_text(encoding='utf-8').strip())
                    ax, ay = abs(accel_x), abs(accel_y)
                    if max(ax, ay) < 150:
                        orientation = 'flat'
                        orientation_label = '平放'
                        rot_deg = 0
                    elif ax >= ay:
                        rot_deg = 0 if accel_x >= 0 else 180
                        orientation = 'landscape'
                        orientation_label = '横屏' if rot_deg == 0 else '横屏倒置'
                    else:
                        rot_deg = 90 if accel_y < 0 else 270
                        orientation = 'portrait'
                        orientation_label = '竖屏'
                    break
    except Exception:
        pass

    temps_c: list[float] = []
    for tp in sorted(Path('/sys/class/thermal').glob('thermal_zone*/temp')):
        with contextlib.suppress(OSError, ValueError):
            val = int(tp.read_text(encoding='utf-8').strip())
            if 1000 < val < 120000:
                temps_c.append(round(val / 1000.0, 1))

    sw = ctl_switches if isinstance(ctl_switches, dict) else {}
    return {
        'lux': lux,
        'light_level': _describe_lux(lux),
        'light_sensor_ok': bool(bs.get('sensor_ok', lux is not None)),
        'brightness': bs.get('level'),
        'auto_brightness': bool(bs.get('auto', False)),
        'screen_on': bool(bs.get('screen_on', True)),
        'screen_phase': str(screen_phase or 'awake'),
        'orientation': orientation,
        'orientation_label': orientation_label,
        'rot_deg': rot_deg,
        'accel_raw': {'x': accel_x, 'y': accel_y, 'z': accel_z} if accel_x is not None else None,
        'shutter_closed': sw.get('shutter_closed'),
        'hw_mic_muted': sw.get('hw_mic_muted'),
        'mic_on': bool(mic_on),
        'max_temp_c': max(temps_c) if temps_c else None,
    }
