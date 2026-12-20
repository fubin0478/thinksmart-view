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
import urllib.parse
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
HARDWARE_CONF_ENV = 'THINKSMART_HARDWARE_CONF'
HARDWARE_MODEL_ENV = 'THINKSMART_HARDWARE_MODEL'
DEFAULT_HARDWARE_CONF = '/etc/thinksmart-hardware.json'
DEFAULT_HARDWARE_MODEL = 'cd-18781y'
_HARDWARE_MODEL_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,47}$')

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
    '/etc/thinksmart-hardware.json',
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
    '/var/lib/musegadget/',
    '/var/lib/musegadget-storage/',
    '/var/lib/musegadget-space/',
    '/opt/musegadget/',
    '/opt/thinksmart-study-local/',
    '/etc/systemd/system/musegadget.service.d/',
    '/home/ubuntu/.config/thinksmart-',
    '/home/ubuntu/.local/share/thinksmart-client/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/data/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/models/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/music/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/tmp/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/config/assets/wakeup_words/',
    '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/.venv/',
    '/opt/thinksmart/client/1.0.0-self/models/',
    '/var/tmp/thinksmart-',
    '/var/tmp/codex-audit-',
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


_MIRROR_FQDN_RE = re.compile(r'^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$')
_MIRROR_PATH_RE = re.compile(r'^/(?:[A-Za-z0-9._~-]+/)*$')
_MIRROR_LOCAL_SUFFIXES = ('.local', '.lan', '.internal', '.localdomain', '.home.arpa')


def normalize_ota_mirror(raw: object) -> tuple[str, str | None]:
    """Normalize an https ghproxy-style prefix (e.g. https://gh-proxy.org/); '' disables it."""
    text = str(raw or '').strip()
    if not text:
        return '', None
    if len(text) > 160 or any(ch in text for ch in ' \t\r\n?#@'):
        return '', '更新镜像地址格式无效'
    try:
        sp = urllib.parse.urlsplit(text)
        port = sp.port
    except ValueError:
        return '', '更新镜像地址格式无效'
    host = (sp.hostname or '').lower()
    if sp.scheme != 'https' or sp.username is not None or sp.password is not None or port not in (None, 443):
        return '', '更新镜像需为 https:// 开头的公网地址（如 https://gh-proxy.org/）'
    if (
        not _MIRROR_FQDN_RE.fullmatch(host)
        or host.endswith(_MIRROR_LOCAL_SUFFIXES)
        or host in ('github.com', 'api.github.com', 'codeload.github.com')
    ):
        return '', '更新镜像需填写公网域名，不能是本机、内网或 GitHub 自身'
    path = sp.path or '/'
    if not path.endswith('/'):
        path += '/'
    if not _MIRROR_PATH_RE.fullmatch(path):
        return '', '更新镜像地址格式无效'
    return f'https://{host}{path}', None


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
        mirror, mirror_err = normalize_ota_mirror(patch['mirror'])
        if mirror_err:
            return None, mirror_err
        out['mirror'] = mirror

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
            mirror, mirror_err = normalize_ota_mirror(raw.get('mirror'))
            if not mirror_err:
                cfg['mirror'] = mirror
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


def _snapshot_revision(installed: dict) -> tuple[str, str, bool] | None:
    """A metadata-only release inherits the previous file set, not another backup slot."""
    current = _revision(installed)
    link = installed.get('rollback_anchor') if isinstance(installed, dict) else None
    if current and not current[2] and isinstance(link, dict) and _revision(link.get('for')) == current:
        origin = _revision(link.get('files'))
        if origin and not origin[2]:
            return origin
    return current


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
                '_before': _snapshot_revision(inst),
                '_target': _revision(meta.get('target')),
            })
            if len(out) >= 5:
                break
    except OSError:
        pass
    return out


def rollback_chain(installed: dict, backups: list[dict]) -> list[dict]:
    """Find successive incremental snapshots reachable from the installed revision."""
    current = _snapshot_revision(installed)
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
        'hardware_model': detect_hardware_model(),
        'sock_ready': bool(ota_sock_path() and os.path.exists(ota_sock_path())),
    }


def resolve_disk_path(remote_path: str, root_prefix: str = '') -> Path:
    rp = '/' + str(remote_path).lstrip('/')
    if not root_prefix:
        return Path(rp)
    return Path(root_prefix).resolve() / rp.lstrip('/')


def _normalize_hardware_model(raw: object) -> str:
    val = str(raw or '').strip().lower()
    return val if _HARDWARE_MODEL_RE.fullmatch(val) else ''


def detect_hardware_model(root_prefix: str = '', *, explicit_model: str = '') -> str:
    """Detect the active device hardware profile ('cd-18781y' 8\" View vs 'sd-x501f' 10.1\" M10)."""
    cand = _normalize_hardware_model(explicit_model)
    if cand:
        return cand
    if not root_prefix:
        env_model = _normalize_hardware_model(os.environ.get(HARDWARE_MODEL_ENV, ''))
        if env_model:
            return env_model
        conf_p = Path(os.environ.get(HARDWARE_CONF_ENV, DEFAULT_HARDWARE_CONF))
    else:
        conf_p = resolve_disk_path(DEFAULT_HARDWARE_CONF, root_prefix)
    try:
        if conf_p.is_file() and not conf_p.is_symlink():
            raw = json.loads(conf_p.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                fm = _normalize_hardware_model(raw.get('model'))
                if fm:
                    return fm
    except (OSError, ValueError):
        pass

    # Fallback probe for existing flashed 10.1" M10 units without /etc/thinksmart-hardware.json yet
    sdx_markers = (
        '/usr/local/sbin/tas5805m-apply-profile',
        '/etc/udev/rules.d/99-sdx501f-goodix-touch.rules',
        '/usr/lib/firmware/tas5805m_dsp_lenovo_sdx501f.bin',
        '/lib/firmware/tas5805m_dsp_lenovo_sdx501f.bin',
    )
    for mp in sdx_markers:
        try:
            if resolve_disk_path(mp, root_prefix).is_file():
                return 'sd-x501f'
        except OSError:
            pass
    if not root_prefix:
        try:
            mods_txt = Path('/proc/modules').read_text(encoding='utf-8', errors='ignore')
            if 'snd_soc_tas5805m_sdx501f ' in mods_txt or 'panel_lenovo_blueberry_jd9365 ' in mods_txt:
                return 'sd-x501f'
        except OSError:
            pass
    return DEFAULT_HARDWARE_MODEL


def collect_device_manifest(dev_dir: Path, root_prefix: str = '', *, hardware_model: str = '') -> list[dict[str, object]]:
    """Collect the canonical 13-module ThinkSmart manifest plus device/hardware/<model>/ overlay."""
    items: list[dict[str, object]] = []
    by_remote: dict[str, int] = {}
    dev_dir = Path(dev_dir)
    _LIB_FILES_644 = frozenset({
        'thinksmart_http.py', 'thinksmart_plugins.py', 'thinksmart_themes.py', 'thinksmart_photos.py',
        'thinksmart_ota.py', 'thinksmart_deps.py', 'thinksmart_tz.py', 'thinksmart_muse_policy.py',
        'thinksmart_muse_ops.py',
        'thinksmart_muse_storage.py', 'thinksmart_muse_family.py', 'thinksmart_muse_library.py',
        'thinksmart_muse_inbox.py', 'thinksmart_pdf_vendor.zip',
        'thinksmart_subsonic.py', 'thinksmart_fnmusic.py', 'thinksmart_smb_music.py',
        'thinksmart_smb_vendor.zip', 'thinksmart_wakeword.py', 'thinksmart_wakeword_pinyin.txt',
        'thinksmart_study_local.py',
    })

    def _is_junk(p: Path) -> bool:
        return p.name == '.DS_Store' or p.name.startswith('._') or '.sync-conflict-' in p.name

    def add_file(mod: str, lp: Path, rp: str, owner: str = 'root', mode: int = 0o644) -> None:
        if _is_junk(lp) or not lp.is_file() or is_protected_user_path(rp):
            return
        data = lp.read_bytes()
        entry = {
            'module': mod,
            'local_path': str(lp),
            'remote_path': rp,
            'disk_path': str(resolve_disk_path(rp, root_prefix)),
            'owner': owner,
            'mode': mode,
            'sha256': hashlib.sha256(data).hexdigest(),
        }
        prev_idx = by_remote.get(rp)
        if prev_idx is not None:
            items[prev_idx] = entry
        else:
            by_remote[rp] = len(items)
            items.append(entry)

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
        ('thinksmart_spectrum.py', 0o644),
        ('diagnose-wake.sh', 0o755),
    ):
        add_file('kiosk', dev_dir / 'kiosk' / fn, f'/usr/local/bin/{fn}', 'root', mode)
    add_tree('kiosk', dev_dir / 'kiosk/web', '/usr/local/share/thinksmart-kiosk', 'root')
    # preloaded into Weston by thinksmart-kiosk-session
    add_file('kiosk', dev_dir / 'prebuilt/arm64/libweston_frametime.so', '/usr/local/lib/libweston_frametime.so', 'root', 0o755)
    add_file('kiosk', dev_dir / 'prebuilt/arm64/libthinksmart_spectrum.so', '/usr/local/lib/libthinksmart_spectrum.so', 'root', 0o755)

    if (dev_dir / 'system/bin').is_dir():
        for p in sorted((dev_dir / 'system/bin').glob('*')):
            mode = 0o644 if p.name in _LIB_FILES_644 else 0o755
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

    hw_model = detect_hardware_model(root_prefix=root_prefix, explicit_model=hardware_model)
    hw_dir = dev_dir / 'hardware' / hw_model
    if hw_dir.is_dir():
        for p in sorted(hw_dir.rglob('*')):
            if not p.is_file() or _is_junk(p) or p.suffix in ('.pyc', '.pyo'):
                continue
            rel = p.relative_to(hw_dir).as_posix()
            if rel.endswith(('.example', '.example.conf', '.example.yaml', '.example.json')) or rel == 'README.md':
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
            elif rel.startswith('system/bin/'):
                sub = rel[len('system/bin/'):]
                mode = 0o644 if sub in _LIB_FILES_644 else 0o755
                add_file('system', p, f'/usr/local/bin/{sub}', 'root', mode)
            elif rel.startswith('system/sbin/'):
                sub = rel[len('system/sbin/'):]
                add_file('system', p, f'/usr/local/sbin/{sub}', 'root', 0o755)
            elif rel.startswith('firmware/'):
                sub = rel[len('firmware/'):]
                # Use canonical /usr/lib/firmware/ (not /lib/firmware/) because /lib -> usr/lib is a symlink on usrmerge Linux
                add_file('configs', p, f'/usr/lib/firmware/{sub}', 'root', 0o644)

    return items


_AUX_PROTECTED_LOOPBACK_PORTS = frozenset({
    22, 8000, 8003,
    8090, 8091, 8092, 8093, 8094, 8095, 8096, 8097, 8098,
    9090, 16688, 16689, 18022, 18023, 18090, 18091, 18092,
})


def _validate_aux_proxy_url(raw: object) -> tuple[str, str | None]:
    import ipaddress as _ip
    import socket as _sock
    import urllib.parse as _up
    if raw is None:
        return '', None
    s = str(raw).strip()
    if not s:
        return '', None
    if len(s) > 256 or any(ch.isspace() or ord(ch) < 32 for ch in s):
        return '', '代理地址不能包含空格或控制字符'
    try:
        parsed = _up.urlsplit(s)
        port = parsed.port
    except ValueError:
        return '', '代理地址或端口格式无效'
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return '', '代理地址仅支持 http:// 或 https:// 协议'
    if parsed.username is not None or parsed.password is not None:
        return '', '代理地址不支持内嵌账号密码'
    if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        return '', '代理地址不应包含路径或查询参数'
    if port is not None and not (1 <= port <= 65535):
        return '', '代理端口无效'
    host = parsed.hostname.lower().rstrip('.')
    if not host or '%' in host:
        return '', '代理主机名无效'
    eff_port = port if port is not None else (443 if parsed.scheme == 'https' else 80)

    def _check_ip(ip_o) -> str | None:
        if isinstance(ip_o, _ip.IPv6Address) and ip_o.ipv4_mapped is not None:
            ip_o = ip_o.ipv4_mapped
        if ip_o.is_unspecified or ip_o.is_link_local or ip_o.is_multicast or ip_o.is_reserved:
            return '代理地址不能指向受限或保留 IP'
        if ip_o.is_loopback and eff_port in _AUX_PROTECTED_LOOPBACK_PORTS:
            return '代理端口指向受保护的本机内部服务，已拦截'
        return None

    try:
        ip_obj = _ip.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        err_ip = _check_ip(ip_obj)
        if err_ip:
            return '', err_ip
    elif host in ('localhost', 'localhost.localdomain', 'ip6-localhost', 'ip6-loopback') or host.endswith('.localhost'):
        if eff_port in _AUX_PROTECTED_LOOPBACK_PORTS:
            return '', '代理端口指向受保护的本机内部服务，已拦截'
    elif all(bool(re.fullmatch(r'(?:0x[0-9a-f]+|0[0-7]+|\d+)', p)) for p in host.split('.')):
        return '', '不支持非常规数字格式的代理主机名'
    else:
        try:
            infos = _sock.getaddrinfo(host, eff_port, 0, _sock.SOCK_STREAM)
        except OSError:
            infos = []
        for _fam, _st, _pr, _cn, sockaddr in infos:
            ip_s = str(sockaddr[0]).split('%', 1)[0]
            try:
                resolved = _ip.ip_address(ip_s)
            except ValueError:
                continue
            err_r = _check_ip(resolved)
            if err_r:
                return '', err_r
    return s.rstrip('/'), None


def validate_ota_payload(body: object) -> tuple[dict[str, object] | None, str | None]:
    if not isinstance(body, dict):
        return None, '请求必须是 JSON 对象'
    action = str(body.get('action') or '').strip().lower()
    if action not in (
        'status', 'config', 'check', 'apply', 'rollback',
        'deps-check', 'deps-repair', 'clash-status', 'clash-install', 'clash-uninstall', 'components-check',
        'clash-sub-status', 'clash-sub-import', 'clash-sub-rollback',
        'study-local-status', 'study-local-install', 'study-local-uninstall',
    ):
        return None, f'不支持的 OTA 操作: {action or "empty"}'
    if action in ('clash-sub-status', 'clash-sub-rollback', 'clash-uninstall', 'study-local-status', 'study-local-uninstall'):
        return {'action': action}, None
    if action == 'clash-sub-import':
        mode = str(body.get('mode') or '').strip().lower()
        if mode not in ('url', 'yaml'):
            return None, '导入模式仅支持 url 或 yaml'
        out_sub: dict[str, object] = {'action': 'clash-sub-import', 'mode': mode}
        if mode == 'url':
            use_saved = bool(body.get('use_saved'))
            if 'use_saved' in body and not isinstance(body.get('use_saved'), bool):
                return None, 'use_saved 必须是布尔值'
            out_sub['use_saved'] = use_saved
            if not use_saved:
                raw_u = str(body.get('url') or '').strip()
                if not raw_u or len(raw_u) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in raw_u):
                    return None, '订阅链接格式无效'
                out_sub['url'] = raw_u
            px, px_err = _validate_aux_proxy_url(body.get('proxy_url'))
            if px_err:
                return None, px_err
            if px:
                out_sub['proxy_url'] = px
        else:
            raw_y = body.get('yaml_text')
            if not isinstance(raw_y, str) or not raw_y.strip():
                return None, '请粘贴或上传 Clash YAML 配置内容'
            if len(raw_y.encode('utf-8')) > 2 * 1024 * 1024:
                return None, 'YAML 配置体积不能超过 2 MiB'
            out_sub['yaml_text'] = raw_y
        return out_sub, None
    if action in ('deps-repair', 'clash-install', 'study-local-install', 'components-check'):
        px, px_err = _validate_aux_proxy_url(body.get('proxy_url'))
        if px_err:
            return None, px_err
        out: dict[str, object] = {'action': action}
        if px:
            out['proxy_url'] = px
        if action in ('clash-install', 'study-local-install'):
            if 'force' in body and not isinstance(body.get('force'), bool):
                return None, 'force 必须是布尔值'
            out['force'] = bool(body.get('force'))
        return out, None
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


def _run_direct_ctl_sync(payload: dict, timeout: float = 45.0) -> dict:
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
    elif action in ('deps-check', 'clash-status', 'clash-uninstall', 'clash-sub-status', 'clash-sub-rollback', 'study-local-status', 'study-local-uninstall'):
        args.append(action)
    elif action == 'clash-sub-import':
        args.extend(['clash-sub-import', '--stdin'])
    elif action == 'deps-repair':
        args.append('deps-repair')
        if payload.get('proxy_url'):
            args.extend(['--proxy', str(payload['proxy_url'])])
    elif action in ('clash-install', 'study-local-install'):
        args.append(action)
        if payload.get('proxy_url'):
            args.extend(['--proxy', str(payload['proxy_url'])])
        if payload.get('force'):
            args.append('--force')
    elif action == 'components-check':
        args.append('components-check')
        if payload.get('proxy_url'):
            args.extend(['--proxy', str(payload['proxy_url'])])
    else:
        return {'ok': False, 'error': f'不支持的操作: {action}'}
    stdin_text = json.dumps(payload, ensure_ascii=False) if action == 'clash-sub-import' else None
    try:
        r = subprocess.run(
            args,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=max(10.0, float(timeout or 45.0)),
        )
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'OTA 更新控制响应超时: TimeoutExpired'}
    except (OSError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'error': f'ota-ctl 执行失败: {type(exc).__name__}'}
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
        return await asyncio.get_running_loop().run_in_executor(None, lambda: _run_direct_ctl_sync(payload, timeout=timeout))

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
                deadline = asyncio.get_running_loop().time() + float(timeout)
                msg = (json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
                wr.write(msg)
                rem_w = deadline - asyncio.get_running_loop().time()
                if rem_w <= 0:
                    raise TimeoutError('ota ctl socket write timeout')
                await asyncio.wait_for(wr.drain(), timeout=rem_w)
                with contextlib.suppress(OSError):
                    wr.write_eof()
                buf = bytearray()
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
                if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                    return {'ok': False, 'error': f'OTA 更新控制响应超时: {type(exc).__name__}'}
                return {'ok': False, 'error': f'OTA 更新控制连接中断: {type(exc).__name__}'}
            return {'ok': False, 'error': f'无法连接 OTA 更新控制服务: {type(exc).__name__}'}

    if action == 'status':
        return build_local_status()
    return {'ok': False, 'error': 'OTA 控制 Socket 尚未启动（请检查 thinksmart-ota-ctl.socket）'}
