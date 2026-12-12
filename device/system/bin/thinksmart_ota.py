"""Shared GitHub OTA updater config, state, manifest, and socket client for ThinkSmart View.

Provides Scheme-A OTA defaults (official GitHub Releases only and optional nightly auto-update),
strict validation/SSRF guards, 13-module device manifest collection, and an async socket client
to talk to thinksmart-ota-ctl (root).
Never modifies third-party upstream update stubs (`update.py` / `thinksmart-update.conf`).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import posixpath
import re
import tempfile
import time
from pathlib import Path

OTA_CONF_ENV = 'THINKSMART_OTA_CONF'
DEFAULT_OTA_CONF = '/etc/thinksmart-ota.json'
OTA_STATE_DIR_ENV = 'THINKSMART_OTA_STATE_DIR'
DEFAULT_OTA_STATE_DIR = '/var/lib/thinksmart-ota'
OTA_BACKUPS_DIR_ENV = 'THINKSMART_OTA_BACKUPS_DIR'
DEFAULT_OTA_BACKUPS_DIR = '/var/backups'
OTA_SOCK_ENV = 'THINKSMART_OTA_SOCK'
DEFAULT_OTA_SOCK = '/run/thinksmart-ota-ctl.sock'
OTA_CTL_SCRIPT = '/usr/local/sbin/thinksmart-ota-ctl'

DEFAULT_CONFIG: dict[str, object] = {
    'repo': 'fubin0478/thinksmart-view',
    'channel': 'release',
    'auto_update': False,
    'auto_window': '03:30',
    'mirror': '',
    'use_local_proxy': True,
}

FORBIDDEN_RESTART_UNITS = frozenset({
    'thinksmart-mic', 'thinksmart-mic.service',
    'pipewire', 'pipewire.service',
    'pipewire-pulse', 'pipewire-pulse.service',
    'wireplumber', 'wireplumber.service',
    'tas5782m-preinit', 'tas5782m-preinit.service',
    'thinksmart-intercom-tunnel', 'thinksmart-intercom-tunnel.service',
    'thinksmart-intercom-tunnel-jp', 'thinksmart-intercom-tunnel-jp.service',
})

_BACKUP_NAME_RE = re.compile(r'^thinksmart-ota-\d{8}-\d{6}(?:-\d+)?$')

_PROTECTED_EXACT_PATHS = frozenset({
    '/etc/thinksmart-ota.json',
    '/etc/thinksmart-plugins.json',
    '/etc/thinksmart-admin-proxy.secret',
    '/usr/local/share/thinksmart-monitor/servers.json',
    '/usr/local/share/thinksmart-monitor/traffic.json',
    '/usr/local/bin/thinksmart-intercom-tunnel.sh',
    '/usr/local/bin/thinksmart-intercom-tunnel-jp.sh',
    '/home/ubuntu/.config/systemd/user/xiaozhi-hub.service.d/proxy.conf',
})
_PROTECTED_PREFIXES = (
    '/etc/thinksmart-intercom/',
    '/etc/mihomo/',
    '/var/lib/thinksmart-',
    '/home/ubuntu/.config/thinksmart-',
    '/home/ubuntu/.local/share/thinksmart-client/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/data/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/models/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/music/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/tmp/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/config/assets/wakeup_words/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/.venv/',
    '/opt/thinksmart/client/1.0.0-self/models/',
)


def _boot_id() -> str:
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def backup_sort_key(path: Path) -> tuple[str, int]:
    suffix = path.name.removeprefix('thinksmart-ota-')
    return suffix[:15], int(suffix[16:] or '0')


def is_protected_user_path(remote_path: str) -> bool:
    """Return True if remote_path points to live user configuration, credentials, or mutable state."""
    rp = posixpath.normpath('/' + str(remote_path or '').lstrip('/'))
    if rp in _PROTECTED_EXACT_PATHS:
        return True
    for pfx in _PROTECTED_PREFIXES:
        if pfx.endswith('/'):
            if rp == pfx[:-1] or rp.startswith(pfx):
                return True
        elif rp.startswith(pfx):
            return True
    if rp.startswith(('/etc/systemd/system/', '/home/ubuntu/.config/systemd/user/')) and rp.endswith(('/local.conf', '/proxy.conf')):
        return True
    if rp.startswith('/etc/systemd/system/thinksmart-update-') and rp.endswith('/mihomo.conf'):
        return True
    if rp.startswith('/etc/') and (
        rp.endswith(('.secret', '.pem', '.key'))
        or posixpath.basename(rp) in ('id_ed25519', 'id_rsa', 'known_hosts')
    ):
        return True
    return False


def ota_conf_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    return Path(os.environ.get(OTA_CONF_ENV, DEFAULT_OTA_CONF))


def ota_state_dir(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    return Path(os.environ.get(OTA_STATE_DIR_ENV, DEFAULT_OTA_STATE_DIR))


def ota_backups_dir(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    return Path(os.environ.get(OTA_BACKUPS_DIR_ENV, DEFAULT_OTA_BACKUPS_DIR))


def ota_sock_path() -> str:
    return os.environ.get(OTA_SOCK_ENV, DEFAULT_OTA_SOCK)


def validate_ota_config_patch(patch: object) -> tuple[dict[str, object] | None, str | None]:
    """Allow UI preferences while keeping the system update source fixed."""
    if not isinstance(patch, dict) or not patch:
        return None, '缺少有效配置字段'
    allowed = set(DEFAULT_CONFIG.keys())
    unknown = set(patch.keys()) - allowed
    if unknown:
        return None, f'不支持的配置字段: {", ".join(sorted(unknown))}'

    out: dict[str, object] = {}
    if 'repo' in patch:
        repo = str(patch['repo'] or '').strip()
        if repo.lower() != str(DEFAULT_CONFIG['repo']).lower():
            return None, '系统更新仅使用设备的正式发布仓库'
        out['repo'] = DEFAULT_CONFIG['repo']

    if 'channel' in patch:
        ch = str(patch['channel'] or '').strip().lower()
        if ch != 'release':
            return None, '当前仅支持稳定版 (GitHub Release) 更新'
        out['channel'] = 'release'

    if 'auto_update' in patch:
        if not isinstance(patch['auto_update'], bool):
            return None, 'auto_update 必须是布尔值'
        out['auto_update'] = patch['auto_update']

    if 'use_local_proxy' in patch:
        if not isinstance(patch['use_local_proxy'], bool):
            return None, 'use_local_proxy 必须是布尔值'
        out['use_local_proxy'] = patch['use_local_proxy']

    if 'auto_window' in patch:
        w = str(patch['auto_window'] or '').strip()
        if w != DEFAULT_CONFIG['auto_window']:
            return None, '夜间检查从设备本地时间 03:30 开始'
        out['auto_window'] = w

    if 'mirror' in patch:
        if str(patch['mirror'] or '').strip():
            return None, '更新包需从 GitHub 获取，可使用本机代理'
        out['mirror'] = ''

    return out, None


def atomic_write_json(target: Path, payload: object, mode: int = 0o644) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{target.name}.', dir=str(target.parent))
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(raw)
            f.flush()
            os.chmod(tmp_name, mode)
            os.fsync(f.fileno())
        os.replace(tmp_name, str(target))
        sync_directory(target.parent)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def sync_directory(directory: Path) -> None:
    if not hasattr(os, 'O_DIRECTORY'):
        return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def load_ota_config(path: str | Path | None = None) -> dict[str, object]:
    cfg = dict(DEFAULT_CONFIG)
    p = ota_conf_path(path)
    try:
        raw = json.loads(p.read_text(encoding='utf-8'))
        if isinstance(raw, dict):
            for key in ('auto_update', 'use_local_proxy'):
                if isinstance(raw.get(key), bool):
                    cfg[key] = raw[key]
    except Exception:
        pass
    cfg['channel'] = 'release'
    return cfg


def save_ota_config(patch: dict[str, object], path: str | Path | None = None) -> tuple[dict[str, object] | None, str | None]:
    valid, err = validate_ota_config_patch(patch)
    if err or valid is None:
        return None, err or '无效配置'
    cur = load_ota_config(path)
    cur.update(valid)
    atomic_write_json(ota_conf_path(path), cur, mode=0o644)
    return cur, None


def load_installed_version(state_dir: str | Path | None = None) -> dict[str, object]:
    p = ota_state_dir(state_dir) / 'installed.json'
    try:
        raw = json.loads(p.read_text(encoding='utf-8'))
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return {
        'version': '1.0.0',
        'commit': '',
        'short': '',
        'channel': 'release',
        'subject': '',
        'installed_at': 0,
    }


def load_ota_state(state_dir: str | Path | None = None) -> dict[str, object]:
    p = ota_state_dir(state_dir) / 'state.json'
    try:
        raw = json.loads(p.read_text(encoding='utf-8'))
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return {
        'busy': False,
        'state': 'idle',
        'progress': 0,
        'message': '尚未检查更新',
        'check': None,
        'logs': [],
        'rolled_back': False,
        'last_error': '',
        'updated_at': 0,
    }


def _revision(meta: object) -> tuple[str, str, bool] | None:
    if not isinstance(meta, dict) or not meta.get('version'):
        return None
    version = str(meta['version']).lower().lstrip('v')
    return version, str(meta.get('commit') or '').lower(), bool(meta.get('worktree_dirty'))


def list_ota_backups(backups_dir: str | Path | None = None) -> list[dict[str, object]]:
    root = ota_backups_dir(backups_dir)
    out: list[dict[str, object]] = []
    try:
        if not root.is_dir():
            return out
        entries = sorted(
            (e for e in root.iterdir() if e.is_dir() and not e.is_symlink() and _BACKUP_NAME_RE.fullmatch(e.name)),
            key=backup_sort_key,
            reverse=True,
        )
        for e in entries:
            meta_p = e / 'meta.json'
            if meta_p.is_symlink():
                continue
            try:
                meta = json.loads(meta_p.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict) or not isinstance(meta.get('items'), list):
                continue
            inst = meta.get('installed_prev') if isinstance(meta.get('installed_prev'), dict) else {}
            out.append({
                'name': e.name,
                'created_at': meta.get('created_at', 0),
                'version': inst.get('version') or inst.get('short') or '未知版本',
                'short': inst.get('short') or '',
                'file_count': len(meta.get('items') or []),
                '_before': _revision(inst),
                '_target': _revision(meta.get('target')),
            })
            if len(out) >= 5:
                break
    except OSError:
        pass
    return out


def rollback_chain(installed: dict, backups: list[dict]) -> list[dict]:
    """Find successive incremental snapshots reachable from the installed revision."""
    current = _revision(installed)
    chain = []
    remaining = list(backups)
    while current is not None:
        match = next((item for item in remaining if item['_target'] == current and item['_before'] is not None), None)
        if match is None:
            break
        remaining.remove(match)
        chain.append(match)
        current = match['_before']
    return chain


def build_local_status(
    conf_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    backups_dir: str | Path | None = None,
) -> dict[str, object]:
    cfg = load_ota_config(conf_path)
    inst = load_installed_version(state_dir)
    st = load_ota_state(state_dir)
    raw_check = st.get('check')
    check = raw_check
    stale_check_msg = ''
    if isinstance(raw_check, dict) and (
        str(raw_check.get('local_commit') or '').lower(),
        str(raw_check.get('local_version') or ''),
    ) != (
        str(inst.get('commit') or '').lower(),
        str(inst.get('version') or ''),
    ):
        check = None
        stale_check_msg = str(raw_check.get('message') or '')
    msg = str(st.get('message') or '')
    if stale_check_msg and not st.get('busy') and st.get('state', 'idle') == 'idle' and msg == stale_check_msg:
        msg = ''
    bks = [
        {key: value for key, value in item.items() if not key.startswith('_')}
        for item in rollback_chain(inst, list_ota_backups(backups_dir))
    ]
    return {
        'ok': True,
        'busy': bool(st.get('busy')),
        'state': str(st.get('state') or 'idle'),
        'progress': int(st.get('progress') or 0),
        'message': msg,
        'rolled_back': bool(st.get('rolled_back')),
        'pending_recovery': (ota_state_dir(state_dir) / 'pending.json').is_file(),
        'last_error': str(st.get('last_error') or ''),
        'logs': list(st.get('logs') or [])[-12:],
        'updated_at': st.get('updated_at') or 0,
        'boot_id': str(st.get('boot_id') or ''),
        'config': cfg,
        'installed': inst,
        'check': check,
        'backups': bks,
        'sock_ready': bool(ota_sock_path() and os.path.exists(ota_sock_path())),
    }


def resolve_disk_path(remote_path: str, root_prefix: str = '') -> Path:
    rp = '/' + str(remote_path).lstrip('/')
    if not root_prefix:
        return Path(rp)
    return Path(root_prefix).resolve() / rp.lstrip('/')


def collect_device_manifest(dev_dir: Path, root_prefix: str = '') -> list[dict[str, object]]:
    """Collect the canonical 13-module ThinkSmart View manifest matching tools/sync_device.py."""
    items: list[dict[str, object]] = []
    dev_dir = Path(dev_dir)

    def _is_junk(p: Path) -> bool:
        return p.name == '.DS_Store' or p.name.startswith('._')

    def add_file(mod: str, lp: Path, rp: str, owner: str = 'root', mode: int = 0o644) -> None:
        if _is_junk(lp) or not lp.is_file() or is_protected_user_path(rp):
            return
        data = lp.read_bytes()
        items.append({
            'module': mod,
            'local_path': str(lp),
            'remote_path': rp,
            'disk_path': str(resolve_disk_path(rp, root_prefix)),
            'owner': owner,
            'mode': mode,
            'sha256': hashlib.sha256(data).hexdigest(),
        })

    def add_tree(mod: str, ldir: Path, rdir: str, owner: str = 'root', skip_rel=(), skip_prefixes=()) -> None:
        if not ldir.is_dir():
            return
        skip_set = set(skip_rel)
        bad_parts = {'__pycache__', '.git', '.venv', 'venv', '.pytest_cache'}
        for p in sorted(ldir.rglob('*')):
            if not p.is_file() or _is_junk(p) or p.suffix in ('.pyc', '.pyo'):
                continue
            rel_parts = p.relative_to(ldir).parts
            if any(part in bad_parts for part in rel_parts):
                continue
            rel = p.relative_to(ldir).as_posix()
            if (
                rel in skip_set
                or any(rel.startswith(pfx) for pfx in skip_prefixes)
                or rel.endswith(('.example.yaml', '.example.json', '.example'))
            ):
                continue
            mode = 0o755 if p.suffix == '.sh' else 0o644
            add_file(mod, p, f'{rdir}/{rel}', owner=owner, mode=mode)

    add_tree(
        'client',
        dev_dir / 'xiaozhi-client',
        '/opt/thinksmart/client/1.0.0-self',
        owner='root',
        skip_prefixes=('models/',),
    )
    add_file(
        'client',
        dev_dir / 'xiaozhi-client/thinksmart_client/bridge.py',
        '/usr/local/lib/thinksmart-aec-bridge/sitecustomize.py',
        owner='root',
        mode=0o644,
    )

    add_tree(
        'hub',
        dev_dir / 'xiaozhi-hub',
        '/home/ubuntu/xiaozhi-hub-server',
        owner='ubuntu',
        skip_prefixes=(
            'main/xiaozhi-server/data/',
            'main/xiaozhi-server/models/',
            'main/xiaozhi-server/music/',
            'main/xiaozhi-server/tmp/',
            'main/xiaozhi-server/config/assets/wakeup_words/',
        ),
    )

    add_file('home', dev_dir / 'home/thinksmart-home.py', '/usr/local/bin/thinksmart-home.py', 'root', 0o755)
    add_tree('home', dev_dir / 'home/web', '/usr/local/share/thinksmart-home', 'root')

    add_file('qqmusic', dev_dir / 'qqmusic/thinksmart-qqmusic.py', '/usr/local/bin/thinksmart-qqmusic.py', 'root', 0o755)
    add_tree('qqmusic', dev_dir / 'qqmusic/web', '/usr/local/share/thinksmart-qqmusic', 'root')

    add_file('monitor', dev_dir / 'monitor/thinksmart-monitor.py', '/usr/local/bin/thinksmart-monitor.py', 'root', 0o755)
    add_tree('monitor', dev_dir / 'monitor/web', '/usr/local/share/thinksmart-monitor', 'root')

    add_file('intercom', dev_dir / 'intercom/thinksmart-intercom.py', '/usr/local/bin/thinksmart-intercom.py', 'root', 0o755)
    add_file('intercom', dev_dir / 'intercom/thinksmart-intercom-ui.py', '/usr/local/bin/thinksmart-intercom-ui.py', 'root', 0o755)
    add_tree('intercom', dev_dir / 'intercom/web', '/usr/local/share/thinksmart-intercom', 'root')

    add_file('study', dev_dir / 'study/thinksmart-study.py', '/usr/local/bin/thinksmart-study.py', 'root', 0o755)
    add_tree('study', dev_dir / 'study/web', '/usr/local/share/thinksmart-study', 'root')

    add_file('tutor', dev_dir / 'tutor/thinksmart-tutor.py', '/usr/local/bin/thinksmart-tutor.py', 'root', 0o755)
    add_tree('tutor', dev_dir / 'tutor/web', '/usr/local/share/thinksmart-tutor', 'root')

    add_file('admin', dev_dir / 'admin/thinksmart-admin.py', '/usr/local/bin/thinksmart-admin.py', 'root', 0o755)
    add_tree('admin', dev_dir / 'admin/web', '/usr/local/share/thinksmart-admin', 'root')

    for fn, mode in (
        ('thinksmart-kiosk.py', 0o755),
        ('thinksmart-kiosk-app', 0o755),
        ('thinksmart-kiosk-session', 0o755),
        ('kiosk-mode', 0o755),
        ('idle-blanker.py', 0o755),
        ('thinksmart_display.py', 0o644),
        ('diagnose-wake.sh', 0o755),
    ):
        add_file('kiosk', dev_dir / 'kiosk' / fn, f'/usr/local/bin/{fn}', 'root', mode)
    add_tree('kiosk', dev_dir / 'kiosk/web', '/usr/local/share/thinksmart-kiosk', 'root')

    if (dev_dir / 'system/bin').is_dir():
        for p in sorted((dev_dir / 'system/bin').glob('*')):
            mode = 0o644 if p.name in ('thinksmart_http.py', 'thinksmart_plugins.py', 'thinksmart_ota.py', 'thinksmart_tz.py', 'thinksmart_subsonic.py', 'thinksmart_fnmusic.py', 'thinksmart_smb_music.py', 'thinksmart_smb_vendor.zip', 'thinksmart_wakeword.py', 'thinksmart_wakeword_pinyin.txt') else 0o755
            add_file('system', p, f'/usr/local/bin/{p.name}', 'root', mode)
    if (dev_dir / 'system/sbin').is_dir():
        for p in sorted((dev_dir / 'system/sbin').glob('*')):
            add_file('system', p, f'/usr/local/sbin/{p.name}', 'root', 0o755)
    for vpkg in ('lunar_python', 'smbprotocol', 'smbclient', 'spnego'):
        if (dev_dir / 'vendor' / vpkg).is_dir():
            add_tree('system', dev_dir / 'vendor' / vpkg, f'/opt/thinksmart-addons/vendor/{vpkg}', 'root')

    cfg_dir = dev_dir / 'configs'
    if cfg_dir.is_dir():
        for p in sorted(cfg_dir.rglob('*')):
            if not p.is_file():
                continue
            rel = p.relative_to(cfg_dir).as_posix()
            if rel.endswith(('.example', '.example.conf', '.example.yaml', '.example.json')):
                continue
            if rel.startswith('etc/'):
                mode = 0o440 if rel.startswith('etc/sudoers.d/') else (0o755 if rel.startswith('etc/NetworkManager/dispatcher.d/') else 0o644)
                add_file('configs', p, f'/{rel}', 'root', mode)
            elif rel.startswith('systemd-system/'):
                add_file('configs', p, f"/etc/systemd/system/{rel[len('systemd-system/'):]}", 'root', 0o644)
            elif rel.startswith('systemd-user/'):
                add_file('configs', p, f"/home/ubuntu/.config/systemd/user/{rel[len('systemd-user/'):]}", 'ubuntu', 0o644)
            elif rel.startswith('user-wireplumber/'):
                add_file('configs', p, f"/home/ubuntu/.config/wireplumber/main.lua.d/{rel[len('user-wireplumber/'):]}", 'ubuntu', 0o644)
            elif rel.startswith('user-wireplumber-bt/'):
                add_file('configs', p, f"/home/ubuntu/.config/wireplumber/bluetooth.lua.d/{rel[len('user-wireplumber-bt/'):]}", 'ubuntu', 0o644)
            elif rel.startswith('user-pipewire/'):
                add_file('configs', p, f"/home/ubuntu/.config/pipewire/{rel[len('user-pipewire/'):]}", 'ubuntu', 0o644)

    if (dev_dir / 'tests').is_dir():
        for p in sorted((dev_dir / 'tests').glob('test_*.py')):
            add_file('tests', p, f'/opt/thinksmart-addons/{p.name}', 'root', 0o755)

    return items


def validate_ota_payload(body: object) -> tuple[dict[str, object] | None, str | None]:
    if not isinstance(body, dict):
        return None, '请求必须是 JSON 对象'
    action = str(body.get('action') or '').strip().lower()
    if action not in ('status', 'config', 'check', 'apply', 'rollback'):
        return None, f'不支持的 OTA 操作: {action or "empty"}'
    if action == 'config':
        cfg_patch = body.get('config') if isinstance(body.get('config'), dict) else {
            k: body[k] for k in DEFAULT_CONFIG if k in body
        }
        valid, err = validate_ota_config_patch(cfg_patch)
        if err or valid is None:
            return None, err or '无效配置'
        return {'action': 'config', 'config': valid}, None
    if action == 'rollback':
        bk = str(body.get('backup') or '').strip()
        if bk and not _BACKUP_NAME_RE.fullmatch(bk):
            return None, '无效的回滚备份名称'
        return {'action': 'rollback', **({'backup': bk} if bk else {})}, None
    if action == 'apply':
        if body.get('ref'):
            return None, '当前仅支持安装最新稳定版 Release'
        if 'expected_commit' in body:
            commit = body['expected_commit']
            if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-fA-F]{40}', commit):
                return None, '无效的更新提交编号，请重新检查更新'
            return {'action': 'apply', 'expected_commit': commit.lower()}, None
        return {'action': 'apply'}, None
    return {'action': action}, None


def _resolve_ctl_script() -> str | None:
    env_p = os.environ.get('THINKSMART_OTA_CTL_SCRIPT', '').strip()
    if env_p and Path(env_p).is_file():
        return env_p
    local_alt = Path(__file__).resolve().parent.parent / 'sbin' / 'thinksmart-ota-ctl'
    if local_alt.is_file():
        return str(local_alt)
    if Path(OTA_CTL_SCRIPT).is_file():
        return OTA_CTL_SCRIPT
    return None


def _run_direct_ctl_sync(payload: dict) -> dict:
    import subprocess
    import sys

    script = _resolve_ctl_script()
    if not script:
        return build_local_status()
    action = str(payload.get('action') or 'status').strip()
    args = [sys.executable, '-B', script]
    if action == 'status':
        args.append('status')
    elif action == 'check':
        args.append('check')
    elif action == 'apply':
        valid, error = validate_ota_payload(payload)
        if valid is None:
            return {'ok': False, 'error': error}
        args.append('apply')
        if valid.get('expected_commit'):
            args.append(str(valid['expected_commit']))
    elif action == 'rollback':
        args.append('rollback')
        if payload.get('backup'):
            args.append(str(payload['backup']))
    elif action == 'config':
        args.extend(['config', json.dumps(payload.get('config') or {}, ensure_ascii=False)])
    else:
        return {'ok': False, 'error': f'不支持的操作: {action}'}
    r = subprocess.run(args, capture_output=True, text=True, timeout=45)
    out = (r.stdout or '').strip().splitlines()
    if out:
        with contextlib.suppress(Exception):
            parsed = json.loads(out[-1])
            if isinstance(parsed, dict):
                return parsed
    return {'ok': False, 'error': (r.stderr or 'ota-ctl 执行失败')[:200]}


async def call_ota_ctl_async(payload: dict, timeout: float = 40.0) -> dict:
    import asyncio
    if os.environ.get('THINKSMART_OTA_CTL_DIRECT') == '1':
        return await asyncio.get_running_loop().run_in_executor(None, _run_direct_ctl_sync, payload)

    sock_path = ota_sock_path()
    action = str(payload.get('action') or 'status').strip()
    if action == 'status':
        local = build_local_status()
        cur_boot = _boot_id()
        st_boot = str(local.get('boot_id') or '')
        same_boot = (not st_boot or not cur_boot or st_boot == cur_boot)
        if not local['busy'] or (same_boot and abs(time.time() - float(local['updated_at'])) <= 15):
            return local
    if sock_path and os.path.exists(sock_path):
        connected = False
        try:
            rd, wr = await asyncio.wait_for(asyncio.open_unix_connection(sock_path), timeout=2.5)
            connected = True
            try:
                msg = (json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
                wr.write(msg)
                await wr.drain()
                with contextlib.suppress(OSError):
                    wr.write_eof()
                buf = bytearray()
                deadline = asyncio.get_running_loop().time() + float(timeout)
                while len(buf) < 131072:
                    rem = deadline - asyncio.get_running_loop().time()
                    if rem <= 0:
                        raise TimeoutError('ota ctl socket total timeout')
                    ch = await asyncio.wait_for(rd.read(8192), timeout=rem)
                    if not ch:
                        break
                    buf.extend(ch[:131072 - len(buf)])
                if buf:
                    parsed = json.loads(buf.decode('utf-8', errors='replace').strip().splitlines()[-1])
                    if isinstance(parsed, dict):
                        return parsed
                return {'ok': False, 'error': 'OTA 更新服务意外中断，请稍后重试'}
            finally:
                with contextlib.suppress(OSError):
                    wr.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(wr.wait_closed(), timeout=0.5)
        except Exception as exc:
            if action == 'status':
                st = build_local_status()
                st['ctl_warning'] = f'root_sock_err:{type(exc).__name__}'
                return st
            if connected:
                return {'ok': False, 'error': f'OTA 更新控制响应超时或中断: {type(exc).__name__}'}
            return {'ok': False, 'error': f'无法连接 OTA 更新控制服务: {type(exc).__name__}'}

    if action == 'status':
        return build_local_status()
    return {'ok': False, 'error': 'OTA 控制 Socket 尚未启动（请检查 thinksmart-ota-ctl.socket）'}
