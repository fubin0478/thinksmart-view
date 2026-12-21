#!/usr/bin/env python3
"""Incremental SHA-256 sync, atomic backup rotation, LaunchAgent reload & health probe
for the Apple Silicon Mac companion services (voice-server & study-vision).

Zero personal paths or usernames are hardcoded: target directories and LaunchAgent
labels are discovered automatically from environment variables, optional gitignored
`.thinksmart-mac.json`, or `~/Library/LaunchAgents/*.plist`.

Usage:
  python3 -B tools/sync_mac_companion.py --diff
  python3 -B tools/sync_mac_companion.py --apply --verify
  python3 -B tools/sync_mac_companion.py --apply --module vision --verify
  python3 -B tools/sync_mac_companion.py --rollback
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import symtable
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True
os.environ.setdefault('PYTHONDONTWRITEBYTECODE', '1')

REPO_ROOT = Path(__file__).resolve().parents[1]
MAC_SRC_DIR = REPO_ROOT / 'mac-companion'
LOCAL_CFG_FILE = REPO_ROOT / '.thinksmart-mac.json'

PROTECTED_NAMES = frozenset({
    'asr_context.txt',
    'homophones.json',
    'public_gateway.json',
    '.env.json',
    'secret',
    'voices',
    '.venv',
    'venv',
    '.backups',
})

MODULE_SPECS = {
    'voice': {
        'src_subdir': 'voice-server',
        'files': [
            ('server.py', 0o644, 'voice'),
            ('speech_text.py', 0o644, 'voice'),
            ('asr_speedups.py', 0o644, 'voice'),
            ('tts_speedups.py', 0o644, 'voice'),
            ('public_gateway.py', 0o644, 'gateway'),
            ('manage.sh', 0o755, 'none'),
            ('requirements.txt', 0o644, 'none'),
        ],
    },
    'vision': {
        'src_subdir': 'study-vision',
        'files': [
            ('vision_bridge.py', 0o644, 'vision'),
        ],
    },
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _load_local_cfg() -> dict:
    p_env = os.environ.get('THINKSMART_MAC_CONFIG', '').strip()
    cfg_p = Path(p_env) if p_env else LOCAL_CFG_FILE
    try:
        if cfg_p.is_file() and not cfg_p.is_symlink():
            data = json.loads(cfg_p.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}


def discover_targets() -> dict:
    """Auto-discover voice-server & study-vision live directories, LaunchAgent labels, and health ports."""
    cfg = _load_local_cfg()
    la_env = os.environ.get('THINKSMART_MAC_LAUNCHAGENTS_DIR', '').strip()
    la_dir = Path(la_env) if la_env else (Path.home() / 'Library' / 'LaunchAgents')

    voice_dir_s = os.environ.get('THINKSMART_MAC_VOICE_DIR', '').strip() or str(cfg.get('voice_dir') or '').strip()
    vision_dir_s = os.environ.get('THINKSMART_MAC_VISION_DIR', '').strip() or str(cfg.get('vision_dir') or '').strip()

    voice_agents: list[str] = list(cfg.get('voice_agents') or [])
    gateway_agents: list[str] = list(cfg.get('gateway_agents') or [])
    vision_agents: list[str] = list(cfg.get('vision_agents') or [])
    voice_ports: list[int] = [int(p) for p in (cfg.get('voice_ports') or []) if str(p).isdigit()]
    vision_ports: list[int] = [int(p) for p in (cfg.get('vision_ports') or []) if str(p).isdigit()]

    if la_dir.is_dir() and not la_dir.is_symlink():
        for plist_p in sorted(la_dir.glob('*.plist')):
            if plist_p.is_symlink():
                continue
            try:
                with open(plist_p, 'rb') as pf:
                    pl = plistlib.load(pf)
            except Exception:
                continue
            if not isinstance(pl, dict):
                continue
            label = str(pl.get('Label') or plist_p.stem).strip()
            wd = str(pl.get('WorkingDirectory') or '').strip()
            prog_args = [str(x) for x in (pl.get('ProgramArguments') or [])]
            joined = ' '.join(prog_args)
            env_vars = pl.get('EnvironmentVariables') if isinstance(pl.get('EnvironmentVariables'), dict) else {}

            is_voice_srv = ('server.py' in joined and ('voice' in label or 'xiaozhi' in label or 'voice' in wd))
            is_gateway = ('public_gateway.py' in joined)
            is_vision = ('vision_bridge.py' in joined)

            if is_voice_srv:
                if not voice_dir_s and wd:
                    voice_dir_s = wd
                if label and label not in voice_agents:
                    voice_agents.append(label)
                p_val = env_vars.get('PORT') or env_vars.get('VOICE_PORT')
                if p_val and str(p_val).isdigit():
                    pv = int(p_val)
                    if pv not in voice_ports:
                        voice_ports.append(pv)
                else:
                    for idx_a, tok in enumerate(prog_args[:-1]):
                        if tok in ('--port', '-p') and prog_args[idx_a + 1].isdigit():
                            pv = int(prog_args[idx_a + 1])
                            if pv not in voice_ports:
                                voice_ports.append(pv)
            elif is_gateway:
                if not voice_dir_s and wd:
                    voice_dir_s = wd
                if label and label not in gateway_agents:
                    gateway_agents.append(label)
            elif is_vision:
                if not vision_dir_s and wd:
                    vision_dir_s = wd
                if label and label not in vision_agents:
                    vision_agents.append(label)
                p_val = env_vars.get('STUDY_VISION_PORT') or env_vars.get('BRIDGE_PORT') or env_vars.get('PORT')
                if p_val and str(p_val).isdigit():
                    pv = int(p_val)
                    if pv not in vision_ports:
                        vision_ports.append(pv)
                else:
                    for idx_a, tok in enumerate(prog_args[:-1]):
                        if tok in ('--port', '-p') and prog_args[idx_a + 1].isdigit():
                            pv = int(prog_args[idx_a + 1])
                            if pv not in vision_ports:
                                vision_ports.append(pv)

    if not voice_ports and voice_dir_s:
        env_v = Path(voice_dir_s).expanduser() / '.env.json'
        try:
            if env_v.is_file() and not env_v.is_symlink():
                ed_v = json.loads(env_v.read_text(encoding='utf-8'))
                if isinstance(ed_v, dict):
                    pv_raw = ed_v.get('VOICE_PORT') or ed_v.get('PORT')
                    if pv_raw and str(pv_raw).isdigit():
                        voice_ports.append(int(pv_raw))
        except (OSError, ValueError):
            pass

    if not vision_ports and vision_dir_s:
        env_vis = Path(vision_dir_s).expanduser() / '.env.json'
        try:
            if env_vis.is_file() and not env_vis.is_symlink():
                ed_vis = json.loads(env_vis.read_text(encoding='utf-8'))
                if isinstance(ed_vis, dict):
                    pv_raw = ed_vis.get('STUDY_VISION_PORT') or ed_vis.get('BRIDGE_PORT') or ed_vis.get('PORT')
                    if pv_raw and str(pv_raw).isdigit():
                        vision_ports.append(int(pv_raw))
        except (OSError, ValueError):
            pass

    if not voice_ports:
        voice_ports = [8010, 8011] if len(voice_agents) >= 2 else [8010]
    if not vision_ports:
        vision_ports = [8084]

    gateway_ports: list[int] = [int(p) for p in (cfg.get('gateway_ports') or []) if str(p).isdigit()]
    if gateway_agents and not gateway_ports:
        gw_candidates: list[Path] = []
        if voice_dir_s:
            env_j = Path(voice_dir_s).expanduser() / '.env.json'
            try:
                if env_j.is_file() and not env_j.is_symlink():
                    ed = json.loads(env_j.read_text(encoding='utf-8'))
                    gcf = str((ed or {}).get('GATEWAY_CONFIG_FILE') or '').strip()
                    if gcf:
                        gw_candidates.append(Path(os.path.expanduser(gcf)))
            except (OSError, ValueError):
                pass
            gw_candidates.append(Path(voice_dir_s).expanduser() / 'public_gateway.json')
        gw_candidates.append(Path.home() / '.config' / 'thinksmart-voice' / 'public_gateway.json')
        for gw_cfg_p in gw_candidates:
            try:
                if gw_cfg_p.is_file() and not gw_cfg_p.is_symlink():
                    gw_cfg = json.loads(gw_cfg_p.read_text(encoding='utf-8'))
                    gp = gw_cfg.get('port') if isinstance(gw_cfg, dict) else None
                    if gp and str(gp).isdigit():
                        gateway_ports.append(int(gp))
                        break
            except (OSError, ValueError):
                pass

    return {
        'voice': {
            'target_dir': Path(voice_dir_s).expanduser() if voice_dir_s else None,
            'agents': {'voice': voice_agents, 'gateway': gateway_agents},
            'ports': voice_ports,
            'gateway_ports': gateway_ports,
        },
        'vision': {
            'target_dir': Path(vision_dir_s).expanduser() if vision_dir_s else None,
            'agents': {'vision': vision_agents},
            'ports': vision_ports,
        },
    }


def validate_local_sources(items: list[dict]) -> None:
    for it in items:
        lp: Path = it['local_path']
        if lp.suffix == '.py':
            src = lp.read_text(encoding='utf-8')
            ast.parse(src, filename=str(lp))
            symtable.symtable(src, str(lp), 'exec')
        elif lp.suffix == '.sh':
            r = subprocess.run(['bash', '-n', str(lp)], capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                raise RuntimeError(f'Shell syntax check failed for {lp.name}: {r.stderr.strip()}')


def collect_plan(targets: dict, selected_modules: set[str] | None = None) -> list[dict]:
    plan = []
    for mod, spec in MODULE_SPECS.items():
        if selected_modules and mod not in selected_modules:
            continue
        t_info = targets.get(mod) or {}
        t_dir: Path | None = t_info.get('target_dir')
        src_dir = MAC_SRC_DIR / spec['src_subdir']
        for rel_name, mode, restart_group in spec['files']:
            if rel_name in PROTECTED_NAMES:
                raise RuntimeError(f'Refusing to track protected file {rel_name}')
            lp = src_dir / rel_name
            if not lp.is_file():
                continue
            local_sha = sha256_file(lp)
            tp = (t_dir / rel_name) if t_dir is not None else None
            target_exists = bool(tp is not None and tp.is_file() and not tp.is_symlink())
            target_sha = sha256_file(tp) if target_exists else ''
            status = 'unconfigured' if t_dir is None else (
                'missing_dir' if not t_dir.is_dir() else (
                    'same' if target_sha == local_sha else ('add' if not target_exists else 'modify')
                )
            )
            plan.append({
                'module': mod,
                'name': rel_name,
                'local_path': lp,
                'target_dir': t_dir,
                'target_path': tp,
                'mode': mode,
                'restart_group': restart_group,
                'local_sha': local_sha,
                'target_sha': target_sha,
                'status': status,
            })
    return plan


def _probe_health(port: int, timeout: float = 2.0) -> tuple[bool, dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for path in ('/health', '/v1/models'):
        req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', method='GET')
        try:
            with opener.open(req, timeout=timeout) as r:
                raw = r.read(16384).decode('utf-8', errors='replace')
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = {'raw': raw[:120]}
                if 200 <= r.status < 300:
                    return True, data if isinstance(data, dict) else {'ok': True}
        except Exception:
            continue
    return False, {}


def _wait_if_voice_busy(ports: list[int], max_wait: float = 8.0) -> None:
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        busy = False
        for p in ports:
            ok, data = _probe_health(p, timeout=1.0)
            if ok and (data.get('tts_busy') or data.get('asr_busy') or int(data.get('active_requests') or 0) > 0):
                busy = True
                break
        if not busy:
            return
        time.sleep(0.4)


def _extract_homophone_pairs(py_text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    try:
        tree = ast.parse(py_text)
    except SyntaxError:
        return out
    for node in tree.body:
        val = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == 'ASR_HOMOPHONE_RULES':
            val = node.value
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'ASR_HOMOPHONE_RULES' for t in node.targets):
            val = node.value
        if isinstance(val, (ast.List, ast.Tuple)):
            for elt in val.elts:
                if isinstance(elt, ast.Tuple) and len(elt.elts) == 2:
                    c_node, r_node = elt.elts
                    if (
                        isinstance(c_node, ast.Call)
                        and c_node.args
                        and isinstance(c_node.args[0], ast.Constant)
                        and isinstance(c_node.args[0].value, str)
                        and isinstance(r_node, ast.Constant)
                        and isinstance(r_node.value, str)
                    ):
                        out.append((c_node.args[0].value, r_node.value))
    return out


def _preserve_legacy_env(t_dir: Path, items: list[dict]) -> None:
    """Preserve custom local ports, config paths, and inline ASR homophone rules into
    `<target_dir>/.env.json` & `homophones.json` (0600) when upgrading an older installation."""
    env_p = t_dir / '.env.json'
    existing_env: dict[str, str] = {}
    if env_p.is_file() and not env_p.is_symlink():
        try:
            loaded = json.loads(env_p.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                existing_env = {str(k): str(v) for k, v in loaded.items() if isinstance(k, str) and isinstance(v, (str, int))}
        except (OSError, ValueError):
            pass

    discovered: dict[str, str] = {}
    for it in items:
        tp: Path = it['target_path']
        if not tp.is_file() or tp.is_symlink():
            continue
        try:
            txt = tp.read_text(encoding='utf-8', errors='ignore')
        except OSError:
            continue
        if it['name'] == 'server.py':
            scan_sources = [txt]
            bk_root = t_dir / '.backups'
            if bk_root.is_dir():
                for bk_srv in sorted(bk_root.glob('*/server.py')):
                    try:
                        scan_sources.append(bk_srv.read_text(encoding='utf-8', errors='ignore'))
                    except OSError:
                        pass
            la_env = os.environ.get('THINKSMART_MAC_LAUNCHAGENTS_DIR', '').strip()
            la_dir = Path(la_env) if la_env else (Path.home() / 'Library' / 'LaunchAgents')
            if la_dir.is_dir() and not la_dir.is_symlink():
                for hy_plist in sorted(la_dir.glob('*hy-mt2*.plist')):
                    try:
                        with open(hy_plist, 'rb') as pf:
                            pl = plistlib.load(pf)
                    except Exception:
                        continue
                    if not isinstance(pl, dict):
                        continue
                    p_args = [str(x) for x in (pl.get('ProgramArguments') or [])]
                    for idx_a, tok_a in enumerate(p_args[:-1]):
                        if tok_a == '--port' and p_args[idx_a + 1].isdigit() and p_args[idx_a + 1] != '8082':
                            discovered.setdefault('TRANSLATION_LLM_URL', f'http://127.0.0.1:{p_args[idx_a + 1]}/v1')
            for src_s in scan_sources:
                m = re.search(r'os\.environ\.get\(\s*["\']STUDY_VISION_LLM_PORT["\']\s*,\s*["\'](\d+)["\']\s*\)', src_s)
                if m and m.group(1) != '8083':
                    discovered.setdefault('STUDY_VISION_LLM_PORT', m.group(1))
                m_tr = re.search(r'_relay_openai_v1\(\s*["\'](http://127\.0\.0\.1:(\d+)/v1)["\']', src_s)
                for u_hit, p_hit in re.findall(r'_relay_openai_v1\(\s*["\'](http://127\.0\.0\.1:(\d+)/v1)["\']', src_s):
                    if p_hit not in ('8081', '8082', '8045'):
                        discovered.setdefault('TRANSLATION_LLM_URL', u_hit)
                    elif p_hit == '8045':
                        discovered.setdefault('LOCAL_LLM_URL', u_hit)
                m_ips = re.search(r'os\.environ\.get\(\s*["\']SLM_ALLOWED_IPS["\']\s*,\s*["\']([^"\']+)["\']\s*\)', src_s)
                if m_ips and m_ips.group(1) != '127.0.0.1,::1':
                    discovered.setdefault('SLM_ALLOWED_IPS', m_ips.group(1))
                m_sec = re.search(r'Path\.home\(\)\s*/\s*["\']\.config["\']\s*/\s*["\']([^"\']+)["\']', src_s)
                if m_sec and m_sec.group(1) != 'thinksmart-voice':
                    sec_cand = Path.home() / '.config' / m_sec.group(1)
                    if sec_cand.is_dir():
                        discovered.setdefault('VOICE_SECRET_DIR', f'~/.config/{m_sec.group(1)}')
                m_kf = re.search(r'_read_local_secret\(\s*["\']([^"\']+\.key)["\']\s*\)', src_s)
                if m_kf and m_kf.group(1) not in ('local_llm.key', 'deepseek.key'):
                    discovered.setdefault('LOCAL_LLM_KEY_FILE', m_kf.group(1))
                if '_is_local_8045_model_served' in src_s and 'deepseek-v4.1-flash-sg' in src_s:
                    discovered.setdefault('LOCAL_SLM_MODEL', 'deepseek-v4.1-flash-sg')
                for alias_m, up_u in re.findall(
                    r'@app\.api_route\(\s*["\'](/[A-Za-z0-9_-]+)/v1/\{subpath:path\}["\'][\s\S]{0,260}?_relay_openai_v1\(\s*["\']([^"\']+)["\']',
                    src_s,
                ):
                    if alias_m not in ('/upstream', '/local-llm', '/translation', '/slm'):
                        if '127.0.0.1' in up_u:
                            discovered.setdefault('LOCAL_LLM_PROXY_ALIAS', alias_m)
                            discovered.setdefault('LOCAL_LLM_URL', up_u)
                        elif up_u.startswith('https://'):
                            discovered.setdefault('UPSTREAM_PROXY_ALIAS', alias_m)
                            discovered.setdefault('UPSTREAM_OPENAI_URL', up_u)
            hp_file = t_dir / 'homophones.json'
            def_hp = Path.home() / '.config' / 'thinksmart-voice' / 'homophones.json'
            if not hp_file.exists() and not def_hp.exists():
                repo_pairs = set(_extract_homophone_pairs(it['local_path'].read_text(encoding='utf-8')))
                extra_rules = [
                    {'pattern': pat, 'replacement': rep}
                    for pat, rep in _extract_homophone_pairs(txt)
                    if (pat, rep) not in repo_pairs
                ]
                if extra_rules:
                    fd_h, tmp_h = tempfile.mkstemp(dir=str(t_dir), prefix='.homophones.')
                    try:
                        with os.fdopen(fd_h, 'w', encoding='utf-8') as hf:
                            json.dump(extra_rules, hf, indent=2, ensure_ascii=False)
                            hf.write('\n')
                            hf.flush()
                            os.fsync(hf.fileno())
                        os.chmod(tmp_h, 0o600)
                        os.replace(tmp_h, hp_file)
                        tmp_h = ''
                        discovered.setdefault('ASR_HOMOPHONES_FILE', str(hp_file))
                    finally:
                        if tmp_h:
                            try:
                                os.unlink(tmp_h)
                            except OSError:
                                pass
        elif it['name'] == 'public_gateway.py':
            m_cfg = re.search(r'expanduser\(\s*["\']([^"\']*public_gateway\.json)["\']\s*\)', txt)
            if m_cfg and m_cfg.group(1) != '~/.config/thinksmart-voice/public_gateway.json':
                exp_p = Path(os.path.expanduser(m_cfg.group(1)))
                if exp_p.is_file():
                    discovered.setdefault('GATEWAY_CONFIG_FILE', m_cfg.group(1))
            m_up = re.search(r'os\.environ\.get\(\s*["\']GATEWAY_STUDY_UPSTREAM["\']\s*,\s*["\']([^"\']+)["\']\s*\)', txt)
            if m_up and m_up.group(1) != 'http://127.0.0.1:8084':
                discovered.setdefault('GATEWAY_STUDY_UPSTREAM', m_up.group(1))
        elif it['name'] == 'vision_bridge.py':
            m_vp = re.search(r'os\.environ\.get\(\s*["\']STUDY_VISION_PORT["\']\s*,\s*["\'](\d+)["\']\s*\)', txt)
            if m_vp and m_vp.group(1) != '8084':
                discovered.setdefault('STUDY_VISION_PORT', m_vp.group(1))
            m_llm = re.search(r'os\.environ\.get\(\s*["\']STUDY_VISION_LLM["\']\s*,\s*["\']([^"\']+)["\']\s*\)', txt)
            if m_llm and m_llm.group(1).rstrip('/') != 'http://127.0.0.1:8083':
                discovered.setdefault('STUDY_VISION_LLM', m_llm.group(1).rstrip('/'))
            else:
                m_lp = re.search(r'_LLM_PORT\s*=\s*_LLM_PARSED\.port\s+or\s+(\d+)', txt)
                if m_lp and m_lp.group(1) != '8083':
                    discovered.setdefault('STUDY_VISION_LLM', f'http://127.0.0.1:{m_lp.group(1)}')

    if (
        existing_env.get('LOCAL_LLM_URL') == 'http://127.0.0.1:8082/v1'
        and existing_env.get('TRANSLATION_LLM_URL', 'http://127.0.0.1:8082/v1') == 'http://127.0.0.1:8082/v1'
    ):
        existing_env.pop('LOCAL_LLM_URL', None)
    merged = {**discovered, **existing_env}
    if merged and merged != existing_env and not env_p.is_symlink():
        fd, tmp_e = tempfile.mkstemp(dir=str(t_dir), prefix='.env.json.')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as ef:
                json.dump(merged, ef, indent=2, ensure_ascii=False)
                ef.write('\n')
                ef.flush()
                os.fsync(ef.fileno())
            os.chmod(tmp_e, 0o600)
            os.replace(tmp_e, env_p)
            tmp_e = ''
        finally:
            if tmp_e:
                try:
                    os.unlink(tmp_e)
                except OSError:
                    pass


def apply_plan(plan: list[dict], targets: dict, keep_backups: int = 5, restart: bool = True, force: bool = False) -> dict:
    changed = [it for it in plan if it['status'] in ('add', 'modify')]
    missing = [it for it in plan if it['status'] in ('unconfigured', 'missing_dir')]
    if missing:
        mods = sorted({it['module'] for it in missing})
        raise RuntimeError(f"Target directory not found or unconfigured for module(s): {', '.join(mods)}")
    if not changed:
        return {'applied': 0, 'backups': [], 'restarted': []}

    validate_local_sources(changed)
    ts = time.strftime('%Y%m%d-%H%M%S')
    by_dir: dict[Path, list[dict]] = {}
    for it in changed:
        by_dir.setdefault(it['target_dir'], []).append(it)

    created_backups = []
    restart_labels: list[str] = []

    for t_dir, items in by_dir.items():
        if t_dir.is_symlink():
            raise RuntimeError(f'Refusing to sync into symlink target directory: {t_dir}')
        bk_root = t_dir / '.backups'
        bk_root.mkdir(mode=0o700, exist_ok=True)
        os.chmod(bk_root, 0o700)
        bk_dir = bk_root / f'sync-{ts}'
        bk_dir.mkdir(mode=0o700, exist_ok=True)
        man_lines = []
        for it in items:
            tp: Path = it['target_path']
            if tp.exists():
                if tp.is_symlink():
                    raise RuntimeError(f'Refusing to overwrite symlink file: {tp.name}')
                dst_bk = bk_dir / it['name']
                shutil.copy2(tp, dst_bk)
                man_lines.append(f"{sha256_file(dst_bk)}  {it['name']}")
        man_file = bk_dir / 'MANIFEST.sha256'
        man_file.write_text('\n'.join(man_lines) + ('\n' if man_lines else ''), encoding='utf-8')
        os.chmod(man_file, 0o600)
        created_backups.append(str(bk_dir))

        # Prune older sync-* backups beyond keep_backups
        keep_n = max(1, min(20, int(keep_backups)))
        old_bks = sorted(
            p for p in bk_root.iterdir()
            if p.name.startswith('sync-20') and p.is_dir() and not p.is_symlink()
        )
        for stale in old_bks[:-keep_n] if len(old_bks) > keep_n else []:
            shutil.rmtree(stale, ignore_errors=True)

        _preserve_legacy_env(t_dir, items)

        # Atomic replace each changed file
        for it in items:
            tp = it['target_path']
            lp = it['local_path']
            fd, tmp_s = tempfile.mkstemp(dir=str(t_dir), prefix=f".sync.{it['name']}.")
            try:
                with os.fdopen(fd, 'wb') as out_f, open(lp, 'rb') as in_f:
                    shutil.copyfileobj(in_f, out_f)
                    out_f.flush()
                    os.fsync(out_f.fileno())
                os.chmod(tmp_s, it['mode'])
                os.replace(tmp_s, tp)
                tmp_s = ''
            finally:
                if tmp_s:
                    try:
                        os.unlink(tmp_s)
                    except OSError:
                        pass

            mod_info = targets.get(it['module']) or {}
            ag_map = mod_info.get('agents') or {}
            for lbl in ag_map.get(it['restart_group'], ()):
                if lbl not in restart_labels:
                    restart_labels.append(lbl)

    restarted = []
    if restart and restart_labels and os.environ.get('TS_MAC_SKIP_LAUNCHCTL') != '1':
        voice_ag = set((targets.get('voice') or {}).get('agents', {}).get('voice', ()))
        if not force and any(lbl in voice_ag for lbl in restart_labels):
            _wait_if_voice_busy((targets.get('voice') or {}).get('ports', [8010]))
        uid = os.getuid()
        for lbl in restart_labels:
            r = subprocess.run(
                ['launchctl', 'kickstart', '-k', f'gui/{uid}/{lbl}'],
                capture_output=True, text=True, timeout=25, check=False,
            )
            if r.returncode == 0:
                restarted.append(lbl)
        if restarted:
            time.sleep(1.5)

    return {'applied': len(changed), 'backups': created_backups, 'restarted': restarted}


def rollback_latest(targets: dict, selected_modules: set[str] | None = None, restart: bool = True) -> dict:
    restored = 0
    restart_labels: list[str] = []
    for mod in ('voice', 'vision'):
        if selected_modules and mod not in selected_modules:
            continue
        t_info = targets.get(mod) or {}
        t_dir: Path | None = t_info.get('target_dir')
        if t_dir is None or not (t_dir / '.backups').is_dir():
            continue
        bks = sorted(
            p for p in (t_dir / '.backups').iterdir()
            if p.name.startswith('sync-20') and p.is_dir() and not p.is_symlink()
        )
        if not bks:
            continue
        latest = bks[-1]
        for spec_name, mode, r_grp in MODULE_SPECS[mod]['files']:
            src_bk = latest / spec_name
            if not src_bk.is_file() or src_bk.is_symlink():
                continue
            tp = t_dir / spec_name
            fd, tmp_s = tempfile.mkstemp(dir=str(t_dir), prefix=f'.rollback.{spec_name}.')
            try:
                with os.fdopen(fd, 'wb') as out_f, open(src_bk, 'rb') as in_f:
                    shutil.copyfileobj(in_f, out_f)
                    out_f.flush()
                    os.fsync(out_f.fileno())
                os.chmod(tmp_s, mode)
                os.replace(tmp_s, tp)
                tmp_s = ''
                restored += 1
            finally:
                if tmp_s:
                    try:
                        os.unlink(tmp_s)
                    except OSError:
                        pass
            for lbl in (t_info.get('agents') or {}).get(r_grp, ()):
                if lbl not in restart_labels:
                    restart_labels.append(lbl)

    restarted = []
    if restart and restart_labels and os.environ.get('TS_MAC_SKIP_LAUNCHCTL') != '1':
        uid = os.getuid()
        for lbl in restart_labels:
            r = subprocess.run(['launchctl', 'kickstart', '-k', f'gui/{uid}/{lbl}'], capture_output=True, text=True, timeout=10, check=False)
            if r.returncode == 0:
                restarted.append(lbl)
    return {'restored': restored, 'restarted': restarted}


def verify_health(targets: dict, selected_modules: set[str] | None = None, retries: int = 45) -> dict:
    checks = {}
    for mod in ('voice', 'vision'):
        if selected_modules and mod not in selected_modules:
            continue
        t_info = targets.get(mod) or {}
        if t_info.get('target_dir') is None:
            continue
        for port in t_info.get('ports') or ():
            ok = False
            detail = {}
            for _ in range(max(1, retries)):
                ok, detail = _probe_health(port, timeout=1.8)
                if ok:
                    break
                time.sleep(0.5)
            checks[f'{mod}:{port}'] = {'ok': ok, 'detail': detail}
        for gport in t_info.get('gateway_ports') or ():
            ok = False
            detail = {}
            for _ in range(max(1, retries)):
                ok, detail = _probe_health(gport, timeout=1.8)
                if ok:
                    break
                time.sleep(0.5)
            checks[f'gateway:{gport}'] = {'ok': ok, 'detail': detail}
    return checks


def main() -> int:
    ap = argparse.ArgumentParser(description='ThinkSmart View — Mac Companion incremental sync & backup tool')
    ap.add_argument('--diff', action='store_true', help='Compare repo mac-companion files with live Mac directories')
    ap.add_argument('--apply', action='store_true', help='Backup changed files, atomically sync, and reload touched LaunchAgents')
    ap.add_argument('--rollback', action='store_true', help='Restore the latest sync-* backup')
    ap.add_argument('--verify', action='store_true', help='Verify /health endpoints of Mac companion services')
    ap.add_argument('--module', action='append', choices=('voice', 'vision'), help='Restrict to specific module(s)')
    ap.add_argument('--no-restart', action='store_true', help='Do not kickstart LaunchAgents after syncing')
    ap.add_argument('--force', action='store_true', help='Do not wait if voice server reports active synthesis')
    ap.add_argument('--keep-backups', type=int, default=5, help='Number of timestamped backups to keep per target (default: 5)')
    ap.add_argument('--json', action='store_true', help='Emit machine-readable JSON summary')
    args = ap.parse_args()

    if not (args.diff or args.apply or args.rollback or args.verify):
        args.diff = True

    sel_mods = set(args.module) if args.module else None
    targets = discover_targets()

    if args.rollback:
        res_rb = rollback_latest(targets, sel_mods, restart=not args.no_restart)
        rb_out: dict = {'ok': True, 'rollback': res_rb}
        if not args.json:
            print(f"[rollback] restored={res_rb['restored']} restarted={len(res_rb['restarted'])}")
        if args.verify:
            checks_rb = verify_health(targets, sel_mods)
            rb_out['verify'] = checks_rb
            all_rb_ok = all(v['ok'] for v in checks_rb.values())
            rb_out['ok'] = all_rb_ok
            if not args.json:
                for k, v in checks_rb.items():
                    print(f"[verify] {k}: {'PASS' if v['ok'] else 'FAIL'}")
            if not all_rb_ok:
                if args.json:
                    print(json.dumps(rb_out, ensure_ascii=False))
                return 1
        if args.json:
            print(json.dumps(rb_out, ensure_ascii=False))
        return 0

    plan = collect_plan(targets, sel_mods)
    validate_local_sources(plan)

    summary_out: dict = {
        'ok': True,
        'files': [
            {
                'module': it['module'],
                'name': it['name'],
                'status': it['status'],
                'local_sha12': it['local_sha'][:12],
                'target_sha12': it['target_sha'][:12] if it['target_sha'] else '-',
            }
            for it in plan
        ],
    }

    if not args.json:
        for it in plan:
            mark = {'same': ' = ', 'modify': ' M ', 'add': ' + '}.get(it['status'], ' ! ')
            print(f"{mark} [{it['module']}] {it['name']:22s} ({it['status']})")

    if args.apply:
        res_ap = apply_plan(
            plan,
            targets,
            keep_backups=args.keep_backups,
            restart=not args.no_restart,
            force=args.force,
        )
        summary_out['apply'] = res_ap
        if not args.json:
            print(f"[apply] updated={res_ap['applied']} restarted={len(res_ap['restarted'])}")

    if args.verify:
        checks = verify_health(targets, sel_mods)
        summary_out['verify'] = checks
        all_ok = all(v['ok'] for v in checks.values())
        summary_out['ok'] = all_ok
        if not args.json:
            for k, v in checks.items():
                print(f"[verify] {k}: {'PASS' if v['ok'] else 'FAIL'}")
        if not all_ok:
            if args.json:
                print(json.dumps(summary_out, ensure_ascii=False))
            return 1

    if args.json:
        print(json.dumps(summary_out, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
