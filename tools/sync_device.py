#!/usr/bin/env python3
"""ThinkSmart View 跨平台一键增量同步与自检工具（支持 Windows 与 macOS）。

用法示例：
  python tools/sync_device.py --diff                           # 只读对比共享主仓库与设备线上文件的差异
  python tools/sync_device.py --apply --verify                 # 原子备份并增量同步全部有变更模块、按需重启安全服务并跑整机自检
  python tools/sync_device.py --apply --modules admin,client   # 仅同步指定模块（支持 client,hub,admin,tutor,home,qqmusic,monitor,intercom,study,kiosk,system,tests）

红线保护（硬件与安全铁律）：
  - 严禁自动重启 thinksmart-mic、pipewire、pipewire-pulse、wireplumber（MSM8953 DSP 单次 prepare 限制）
  - 严禁自动重启 thinksmart-intercom-tunnel（保护公网加密隧道不断连）
  - 重启 client / hub 前强制校验大屏处于 idle 空闲态且无活跃对讲通话
  - 自动校验 ubuntu 目录零 root 文件污染、零 .pyc 残留与 xiaozhi-hub 本地 Git 工作树干净
"""
from __future__ import annotations

import argparse
import ast
import base64
import builtins
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEV_DIR = REPO_ROOT / "device"


def _load_local_dev_cfg() -> dict:
    p = REPO_ROOT / ".thinksmart-dev.json"
    if p.is_file():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


_LOCAL_DEV_CFG = _load_local_dev_cfg()
DEFAULT_HOST = os.environ.get("THINKSMART_SSH_HOST") or str(_LOCAL_DEV_CFG.get("host") or "").strip() or "root@192.168.1.88"
DEFAULT_PORT = int(os.environ.get("THINKSMART_SSH_PORT") or _LOCAL_DEV_CFG.get("port") or 0)
FORBIDDEN_RESTART_UNITS = frozenset({
    "thinksmart-mic", "thinksmart-mic.service",
    "pipewire", "pipewire.service",
    "pipewire-pulse", "pipewire-pulse.service",
    "wireplumber", "wireplumber.service",
    "thinksmart-intercom-tunnel", "thinksmart-intercom-tunnel.service",
    "thinksmart-intercom-tunnel-jp", "thinksmart-intercom-tunnel-jp.service",
    "tas5782m-preinit", "tas5782m-preinit.service",
})


def default_ssh_key() -> str:
    for raw in (os.environ.get("THINKSMART_SSH_KEY"), _LOCAL_DEV_CFG.get("key")):
        if raw and Path(str(raw)).expanduser().is_file():
            return str(Path(str(raw)).expanduser())
    return ""


def collect_module_files(selected_modules=None, hardware_model: str = "cd-18781y") -> list[dict]:
    """Return list of {'module', 'local_path', 'remote_path', 'owner', 'mode'} entries."""
    items = []
    by_remote: dict[str, int] = {}
    _lib_files_644 = frozenset({
        "thinksmart_http.py", "thinksmart_plugins.py", "thinksmart_themes.py", "thinksmart_photos.py",
        "thinksmart_ota.py", "thinksmart_deps.py", "thinksmart_tz.py", "thinksmart_muse_policy.py", "thinksmart_muse_ops.py", "thinksmart_muse_storage.py",
        "thinksmart_subsonic.py", "thinksmart_fnmusic.py", "thinksmart_smb_music.py",
        "thinksmart_muse_family.py", "thinksmart_muse_library.py", "thinksmart_muse_inbox.py", "thinksmart_pdf_vendor.zip",
        "thinksmart_smb_vendor.zip", "thinksmart_wakeword.py", "thinksmart_wakeword_pinyin.txt",
        "thinksmart_study_local.py", "thinksmart_chat.py", "thinksmart_kuma.py", "thinksmart_market.py",
    })

    def _is_junk(p: Path) -> bool:
        """Finder files, and the copies Syncthing keeps when two computers changed the same file."""
        return p.name == ".DS_Store" or p.name.startswith("._") or ".sync-conflict-" in p.name

    def add_file(mod: str, lp: Path, rp: str, owner: str = "root", mode: int = 0o644, *, required_by=()):
        if selected_modules and mod not in selected_modules and not any(m in selected_modules for m in required_by):
            return
        if _is_junk(lp):
            return
        if lp.is_file():
            entry = {
                "module": mod,
                "local_path": lp,
                "remote_path": rp,
                "owner": owner,
                "mode": mode,
                "sha256": hashlib.sha256(lp.read_bytes()).hexdigest(),
            }
            prev_idx = by_remote.get(rp)
            if prev_idx is not None:
                items[prev_idx] = entry
            else:
                by_remote[rp] = len(items)
                items.append(entry)

    def add_tree(mod: str, ldir: Path, rdir: str, owner: str = "root", skip_rel=(), skip_prefixes=()):
        if selected_modules and mod not in selected_modules:
            return
        skip_set = set(skip_rel)
        bad_parts = {"__pycache__", ".git", ".venv", "venv", ".pytest_cache"}
        for p in sorted(ldir.rglob("*")):
            if not p.is_file() or _is_junk(p) or p.suffix in (".pyc", ".pyo"):
                continue
            rel_parts = p.relative_to(ldir).parts
            if any(part in bad_parts for part in rel_parts):
                continue
            rel = p.relative_to(ldir).as_posix()
            if (
                rel in skip_set
                or any(rel.startswith(pfx) for pfx in skip_prefixes)
                or rel.endswith(".example.yaml")
                or rel.endswith(".example.json")
                or rel.endswith(".example")
            ):
                continue
            mode = 0o755 if p.suffix == ".sh" else 0o644
            add_file(mod, p, f"{rdir}/{rel}", owner=owner, mode=mode)

    # 1. client
    add_tree(
        "client",
        DEV_DIR / "xiaozhi-client",
        "/opt/thinksmart/client/1.0.0-self",
        owner="root",
        skip_prefixes=("models/",),
    )
    add_file("client", DEV_DIR / "xiaozhi-client/thinksmart_client/bridge.py", "/usr/local/lib/thinksmart-aec-bridge/sitecustomize.py", "root", 0o644)

    # 2. hub (owned by ubuntu!)
    add_tree(
        "hub",
        DEV_DIR / "xiaozhi-hub",
        "/home/ubuntu/xiaozhi-hub-server",
        owner="ubuntu",
        skip_prefixes=(
            "main/xiaozhi-server/data/",
            "main/xiaozhi-server/models/",
            "main/xiaozhi-server/music/",
            "main/xiaozhi-server/tmp/",
            "main/xiaozhi-server/config/assets/wakeup_words/",
        ),
    )

    # 3. home
    add_file("home", DEV_DIR / "home/thinksmart-home.py", "/usr/local/bin/thinksmart-home.py", "root", 0o755)
    add_tree("home", DEV_DIR / "home/web", "/usr/local/share/thinksmart-home", "root")

    # 4. qqmusic
    add_file("qqmusic", DEV_DIR / "qqmusic/thinksmart-qqmusic.py", "/usr/local/bin/thinksmart-qqmusic.py", "root", 0o755)
    add_tree("qqmusic", DEV_DIR / "qqmusic/web", "/usr/local/share/thinksmart-qqmusic", "root")

    # 5. monitor
    add_file("monitor", DEV_DIR / "monitor/thinksmart-monitor.py", "/usr/local/bin/thinksmart-monitor.py", "root", 0o755)
    add_tree("monitor", DEV_DIR / "monitor/web", "/usr/local/share/thinksmart-monitor", "root")

    # 6. intercom (never overwrites live sanitized tunnel scripts or restarts tunnel!)
    add_file("intercom", DEV_DIR / "intercom/thinksmart-intercom.py", "/usr/local/bin/thinksmart-intercom.py", "root", 0o755)
    add_file("intercom", DEV_DIR / "intercom/thinksmart-intercom-ui.py", "/usr/local/bin/thinksmart-intercom-ui.py", "root", 0o755)
    add_tree("intercom", DEV_DIR / "intercom/web", "/usr/local/share/thinksmart-intercom", "root")

    # 7. study
    add_file("study", DEV_DIR / "study/thinksmart-study.py", "/usr/local/bin/thinksmart-study.py", "root", 0o755)
    add_tree("study", DEV_DIR / "study/web", "/usr/local/share/thinksmart-study", "root")

    # 8. tutor
    add_file("tutor", DEV_DIR / "tutor/thinksmart-tutor.py", "/usr/local/bin/thinksmart-tutor.py", "root", 0o755)
    add_tree("tutor", DEV_DIR / "tutor/web", "/usr/local/share/thinksmart-tutor", "root")

    # 9. admin
    add_file("admin", DEV_DIR / "admin/thinksmart-admin.py", "/usr/local/bin/thinksmart-admin.py", "root", 0o755)
    add_tree("admin", DEV_DIR / "admin/web", "/usr/local/share/thinksmart-admin", "root")

    # 10. kiosk
    consumers = {"thinksmart_display.py": ("client", "admin"), "idle-blanker.py": ("client",)}
    for fn, mode in (
        ("thinksmart-kiosk.py", 0o755),
        ("thinksmart-kiosk-app", 0o755),
        ("thinksmart-kiosk-session", 0o755),
        ("kiosk-mode", 0o755),
        ("idle-blanker.py", 0o755),
        ("thinksmart_display.py", 0o644),
        ("thinksmart_spectrum.py", 0o644),
        ("diagnose-wake.sh", 0o755),
    ):
        add_file("kiosk", DEV_DIR / "kiosk" / fn, f"/usr/local/bin/{fn}", "root", mode, required_by=consumers.get(fn, ()))
    add_tree("kiosk", DEV_DIR / "kiosk/web", "/usr/local/share/thinksmart-kiosk", "root")
    # preloaded into Weston by thinksmart-kiosk-session
    add_file("kiosk", DEV_DIR / "prebuilt/arm64/libweston_frametime.so", "/usr/local/lib/libweston_frametime.so", "root", 0o755)
    add_file("kiosk", DEV_DIR / "prebuilt/arm64/libthinksmart_spectrum.so", "/usr/local/lib/libthinksmart_spectrum.so", "root", 0o755)

    # 11. system
    for p in sorted((DEV_DIR / "system/bin").glob("*")):
        mode = 0o644 if p.name in _lib_files_644 else 0o755
        # A partial update must also work on devices predating the shared chat helper.
        consumers = ("admin", "hub", "study", "tutor") if p.name == "thinksmart_chat.py" else ()
        if p.name == "thinksmart_market.py":
            consumers = ("home",)
        if p.name == "thinksmart_kuma.py":
            consumers = ("admin", "monitor")
        add_file("system", p, f"/usr/local/bin/{p.name}", "root", mode, required_by=consumers)
    for p in sorted((DEV_DIR / "system/sbin").glob("*")):
        add_file("system", p, f"/usr/local/sbin/{p.name}", "root", 0o755)
    for vpkg in ("lunar_python", "smbprotocol", "smbclient", "spnego"):
        if (DEV_DIR / "vendor" / vpkg).is_dir():
            add_tree("system", DEV_DIR / "vendor" / vpkg, f"/opt/thinksmart-addons/vendor/{vpkg}", "root")

    # 12. configs (systemd units, PipeWire/WirePlumber, udev, PAM; never restarts audio/tunnel units)
    cfg_dir = DEV_DIR / "configs"
    for p in sorted(cfg_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(cfg_dir).as_posix()
        if rel.endswith((".example", ".example.conf", ".example.yaml", ".example.json")):
            continue
        if rel.startswith("etc/"):
            mode = 0o440 if rel.startswith("etc/sudoers.d/") else (0o755 if rel.startswith("etc/NetworkManager/dispatcher.d/") else 0o644)
            add_file("configs", p, f"/{rel}", "root", mode)
        elif rel.startswith("systemd-system/"):
            add_file("configs", p, f"/etc/systemd/system/{rel[len('systemd-system/'):]}", "root", 0o644)
        elif rel.startswith("systemd-user/"):
            add_file("configs", p, f"/home/ubuntu/.config/systemd/user/{rel[len('systemd-user/'):]}", "ubuntu", 0o644)
        elif rel.startswith("user-wireplumber/"):
            add_file("configs", p, f"/home/ubuntu/.config/wireplumber/main.lua.d/{rel[len('user-wireplumber/'):]}", "ubuntu", 0o644)
        elif rel.startswith("user-wireplumber-bt/"):
            add_file("configs", p, f"/home/ubuntu/.config/wireplumber/bluetooth.lua.d/{rel[len('user-wireplumber-bt/'):]}", "ubuntu", 0o644)
        elif rel.startswith("user-pipewire/"):
            add_file("configs", p, f"/home/ubuntu/.config/pipewire/{rel[len('user-pipewire/'):]}", "ubuntu", 0o644)

    # 13. tests (a 10-inch screen has a 4 GB chip: it gets them only with --modules tests)
    hw_norm = str(hardware_model or "cd-18781y").strip().lower()
    if hw_norm != "sd-x501f" or "tests" in (selected_modules or ()):
        for p in sorted((DEV_DIR / "tests").glob("test_*.py")):
            add_file("tests", p, f"/opt/thinksmart-addons/{p.name}", "root", 0o755)

    # 14. hardware model overlay (e.g. device/hardware/sd-x501f/)
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", hw_norm):
        hw_dir = DEV_DIR / "hardware" / hw_norm
        if hw_dir.is_dir():
            for p in sorted(hw_dir.rglob("*")):
                if not p.is_file() or _is_junk(p) or p.suffix in (".pyc", ".pyo"):
                    continue
                rel = p.relative_to(hw_dir).as_posix()
                if rel.endswith((".example", ".example.conf", ".example.yaml", ".example.json")) or rel == "README.md":
                    continue
                if rel.startswith("etc/"):
                    mode = 0o440 if rel.startswith("etc/sudoers.d/") else (0o755 if rel.startswith("etc/NetworkManager/dispatcher.d/") else 0o644)
                    add_file("configs", p, f"/{rel}", "root", mode)
                elif rel.startswith("systemd-system/"):
                    add_file("configs", p, f"/etc/systemd/system/{rel[len('systemd-system/'):]}", "root", 0o644)
                elif rel.startswith("systemd-user/"):
                    add_file("configs", p, f"/home/ubuntu/.config/systemd/user/{rel[len('systemd-user/'):]}", "ubuntu", 0o644)
                elif rel.startswith("user-wireplumber/"):
                    add_file("configs", p, f"/home/ubuntu/.config/wireplumber/main.lua.d/{rel[len('user-wireplumber/'):]}", "ubuntu", 0o644)
                elif rel.startswith("user-wireplumber-bt/"):
                    add_file("configs", p, f"/home/ubuntu/.config/wireplumber/bluetooth.lua.d/{rel[len('user-wireplumber-bt/'):]}", "ubuntu", 0o644)
                elif rel.startswith("user-pipewire/"):
                    add_file("configs", p, f"/home/ubuntu/.config/pipewire/{rel[len('user-pipewire/'):]}", "ubuntu", 0o644)
                elif rel.startswith("system/bin/"):
                    sub = rel[len("system/bin/"):]
                    mode = 0o644 if sub in _lib_files_644 else 0o755
                    add_file("system", p, f"/usr/local/bin/{sub}", "root", mode)
                elif rel.startswith("system/sbin/"):
                    sub = rel[len("system/sbin/"):]
                    add_file("system", p, f"/usr/local/sbin/{sub}", "root", 0o755)
                elif rel.startswith("firmware/"):
                    sub = rel[len("firmware/"):]
                    add_file("configs", p, f"/usr/lib/firmware/{sub}", "root", 0o644)

    return items


def detect_remote_hardware_model(host: str, key: str, port: int = 0) -> str:
    probe = (
        "import json, os, re\n"
        "def norm(v):\n"
        "    s = str(v or '').strip().lower()\n"
        "    return s if re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,47}', s) else ''\n"
        "m = ''\n"
        "try:\n"
        "    if os.path.isfile('/etc/thinksmart-hardware.json') and not os.path.islink('/etc/thinksmart-hardware.json'):\n"
        "        d = json.load(open('/etc/thinksmart-hardware.json', encoding='utf-8'))\n"
        "        if isinstance(d, dict): m = norm(d.get('model'))\n"
        "except Exception: pass\n"
        "if not m:\n"
        "    for p in ('/usr/local/sbin/tas5805m-apply-profile', '/etc/udev/rules.d/99-sdx501f-goodix-touch.rules', '/usr/lib/firmware/tas5805m_dsp_lenovo_sdx501f.bin', '/lib/firmware/tas5805m_dsp_lenovo_sdx501f.bin'):\n"
        "        if os.path.isfile(p): m = 'sd-x501f'; break\n"
        "if not m:\n"
        "    try:\n"
        "        txt = open('/proc/modules', encoding='utf-8', errors='ignore').read()\n"
        "        if 'snd_soc_tas5805m_sdx501f ' in txt or 'panel_lenovo_blueberry_jd9365 ' in txt: m = 'sd-x501f'\n"
        "    except Exception: pass\n"
        "print(m or 'cd-18781y')\n"
    )
    r = ssh_python(host, key, probe, timeout=20, port=port, sudo=False)
    if r.returncode == 0:
        out = r.stdout.strip().splitlines()
        if out and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", out[-1].strip()):
            return out[-1].strip()
    return "cd-18781y"


def _needs_sudo(host: str) -> bool:
    user_part = host.split("@", 1)[0] if "@" in host else ""
    return bool(user_part and user_part != "root")


def ssh_python(host: str, key: str, script: str, timeout: int = 180, port: int = 0, sudo: bool = False) -> subprocess.CompletedProcess:
    cmd = ["ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes"]
    ctl = os.environ.get("THINKSMART_SSH_CTL", "").strip()
    if ctl:
        cmd += ["-S", ctl]
    if port and int(port) > 0:
        cmd += ["-p", str(int(port))]
    if key:
        cmd += ["-i", key]
    remote_py = ["sudo", "python3", "-B", "-"] if sudo else ["python3", "-B", "-"]
    cmd += [host, *remote_py]
    return subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=timeout)


def cmd_diff(host: str, key: str, items: list[dict], prune_mods=None, port: int = 0) -> tuple[list[dict], list[dict]]:
    if prune_mods is None:
        prune_mods = {'client', 'hub', 'monitor'}
    req_map = {it["remote_path"]: it["sha256"] for it in items}
    client_keep = [it["remote_path"] for it in items if it["remote_path"].startswith("/opt/thinksmart/client/1.0.0-self/")]
    hub_keep = [it["remote_path"] for it in items if it["remote_path"].startswith("/home/ubuntu/xiaozhi-hub-server/")]
    monitor_keep = [it["remote_path"] for it in items if it["remote_path"].startswith("/usr/local/share/thinksmart-monitor/")]
    remote_sc = (
        "import hashlib, json, os\n"
        f"paths = {json.dumps(list(req_map.keys()))}\n"
        f"prune_client = {'client' in prune_mods}\n"
        f"prune_hub = {'hub' in prune_mods}\n"
        f"prune_monitor = {'monitor' in prune_mods}\n"
        f"client_keep = set({json.dumps(client_keep)})\n"
        f"hub_keep = set({json.dumps(hub_keep)})\n"
        f"monitor_keep = set({json.dumps(monitor_keep)})\n"
        "res = {}\n"
        "for p in paths:\n"
        "    if os.path.isfile(p) and not os.path.islink(p):\n"
        "        res[p] = hashlib.sha256(open(p, 'rb').read()).hexdigest()\n"
        "    else:\n"
        "        res[p] = None\n"
        "stale = []\n"
        "if prune_client:\n"
        "    c_root = '/opt/thinksmart/client/1.0.0-self'\n"
        "    if os.path.isdir(c_root):\n"
        "        for dp, dns, fns in os.walk(c_root):\n"
        "            dns[:] = [d for d in dns if d not in ('__pycache__', 'models', '.venv')]\n"
        "            for fn in fns:\n"
        "                if fn.endswith(('.pyc', '.pyo')):\n"
        "                    continue\n"
        "                fp = os.path.join(dp, fn).replace('\\\\', '/')\n"
        "                if fp not in client_keep and not os.path.islink(fp):\n"
        "                    stale.append({'module': 'client', 'remote_path': fp})\n"
        "if prune_hub:\n"
        "    for h_sub in ('/home/ubuntu/xiaozhi-hub-server/scripts', '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server'):\n"
        "        if os.path.isdir(h_sub):\n"
        "            for dp, dns, fns in os.walk(h_sub):\n"
        "                skip_dirs = {'__pycache__', '.git', '.venv', 'data', 'models', 'music', 'tmp'}\n"
        "                if dp.rstrip('/') == '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/config/assets':\n"
        "                    skip_dirs.add('wakeup_words')\n"
        "                dns[:] = [d for d in dns if d not in skip_dirs]\n"
        "                for fn in fns:\n"
        "                    if fn.endswith(('.pyc', '.pyo')):\n"
        "                        continue\n"
        "                    fp = os.path.join(dp, fn).replace('\\\\', '/')\n"
        "                    if fp not in hub_keep and not os.path.islink(fp):\n"
        "                        stale.append({'module': 'hub', 'remote_path': fp})\n"
        "if prune_monitor:\n"
        "    m_root = '/usr/local/share/thinksmart-monitor'\n"
        "    if os.path.isdir(m_root):\n"
        "        for dp, dns, fns in os.walk(m_root):\n"
        "            dns[:] = [d for d in dns if d != '__pycache__']\n"
        "            for fn in fns:\n"
        "                if fn in ('servers.json', 'traffic.json') or fn.endswith(('.pyc', '.pyo')):\n"
        "                    continue\n"
        "                fp = os.path.join(dp, fn).replace('\\\\', '/')\n"
        "                if fp not in monitor_keep and not os.path.islink(fp):\n"
        "                    stale.append({'module': 'monitor', 'remote_path': fp})\n"
        "print(json.dumps({'hashes': res, 'stale': sorted(stale, key=lambda x: x['remote_path'])}))\n"
    )
    r = ssh_python(host, key, remote_sc, timeout=60, port=port, sudo=_needs_sudo(host))
    if r.returncode != 0:
        raise RuntimeError(f"SSH diff failed: {r.stderr}")
    payload = json.loads(r.stdout.strip())
    remote_hashes = payload["hashes"]
    diffs = []
    for it in items:
        rh = remote_hashes.get(it["remote_path"])
        if rh != it["sha256"]:
            diffs.append({**it, "status": "missing" if rh is None else "modified"})
    return diffs, payload.get("stale", [])


_BUILTIN_NAMES = frozenset(dir(builtins)) | frozenset({
    "__file__", "__name__", "__doc__", "__package__", "__spec__",
    "__builtins__", "__annotations__", "__cached__", "__loader__",
})

_DEFAULT_LINT_SKIP_PARTS = frozenset({"vendor", "xiaozhi-hub"})
_AST_MATCH = getattr(ast, "Match", ())
_AST_MATCH_CASE = getattr(ast, "match_case", ())
_AST_MATCH_AS = getattr(ast, "MatchAs", ())
_AST_MATCH_STAR = getattr(ast, "MatchStar", ())
_AST_MATCH_MAP = getattr(ast, "MatchMapping", ())


def _extract_target_names(node: ast.AST, out: set[str]) -> None:
    if isinstance(node, ast.Name):
        out.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List, ast.Starred)):
        for child in ast.iter_child_nodes(node):
            _extract_target_names(child, out)


def _extract_pattern_names(node: ast.AST, out: set[str]) -> None:
    if _AST_MATCH_AS and isinstance(node, _AST_MATCH_AS):
        if node.name:
            out.add(node.name)
        if node.pattern is not None:
            _extract_pattern_names(node.pattern, out)
    elif _AST_MATCH_STAR and isinstance(node, _AST_MATCH_STAR):
        if node.name:
            out.add(node.name)
    elif _AST_MATCH_MAP and isinstance(node, _AST_MATCH_MAP):
        if node.rest:
            out.add(node.rest)
        for p in node.patterns:
            _extract_pattern_names(p, out)
    else:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.AST):
                _extract_pattern_names(child, out)


def _collect_func_bindings(fn_node: ast.AST) -> tuple[set[str], set[str], set[str], bool]:
    """Collect explicit globals, nonlocals, local bindings, and wildcard flag for a function body."""
    explicit_global: set[str] = set()
    explicit_nonlocal: set[str] = set()
    locals_bound: set[str] = set()
    has_wildcard = False

    args = getattr(fn_node, "args", None)
    if args is not None:
        for a in (*getattr(args, "posonlyargs", ()), *getattr(args, "args", ()), *getattr(args, "kwonlyargs", ())):
            locals_bound.add(a.arg)
        if args.vararg:
            locals_bound.add(args.vararg.arg)
        if args.kwarg:
            locals_bound.add(args.kwarg.arg)

    def _walk_stmt_or_expr(node: ast.AST, in_comp: bool = False) -> None:
        nonlocal has_wildcard
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not in_comp:
                locals_bound.add(node.name)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # Only walrus (NamedExpr) inside comprehensions binds into enclosing function scope!
            for sub in ast.walk(node):
                if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name):
                    locals_bound.add(sub.target.id)
            return
        if isinstance(node, ast.Global):
            explicit_global.update(node.names)
            return
        if isinstance(node, ast.Nonlocal):
            explicit_nonlocal.update(node.names)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                locals_bound.add((alias.asname or alias.name.split(".", 1)[0]))
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    has_wildcard = True
                else:
                    locals_bound.add(alias.asname or alias.name)
            return
        if isinstance(node, ast.Assign):
            for t in node.targets:
                _extract_target_names(t, locals_bound)
        elif isinstance(node, ast.AugAssign):
            _extract_target_names(node.target, locals_bound)
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                _extract_target_names(node.target, locals_bound)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _extract_target_names(node.target, locals_bound)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    _extract_target_names(item.optional_vars, locals_bound)
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                locals_bound.add(node.name)
        elif isinstance(node, ast.Delete):
            for t in node.targets:
                _extract_target_names(t, locals_bound)
        elif isinstance(node, ast.NamedExpr):
            if isinstance(node.target, ast.Name):
                locals_bound.add(node.target.id)
        elif _AST_MATCH_CASE and isinstance(node, _AST_MATCH_CASE):
            _extract_pattern_names(node.pattern, locals_bound)

        for child in ast.iter_child_nodes(node):
            _walk_stmt_or_expr(child, in_comp=in_comp)

    body = getattr(fn_node, "body", None)
    if isinstance(body, list):
        for st in body:
            _walk_stmt_or_expr(st)
    locals_bound -= explicit_global
    locals_bound -= explicit_nonlocal
    return explicit_global, explicit_nonlocal, locals_bound, has_wildcard


def _collect_module_top_bindings(mod: ast.Module) -> tuple[set[str], bool]:
    """Collect all names bound anywhere at module top level (for deferred function lookups)."""
    mod_names: set[str] = set()
    has_wildcard = False

    def _walk(node: ast.AST) -> None:
        nonlocal has_wildcard
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            mod_names.add(node.name)
            return
        if isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            for sub in ast.walk(node):
                if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name):
                    mod_names.add(sub.target.id)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod_names.add(alias.asname or alias.name.split(".", 1)[0])
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    has_wildcard = True
                else:
                    mod_names.add(alias.asname or alias.name)
            return
        if isinstance(node, ast.Assign):
            for t in node.targets:
                _extract_target_names(t, mod_names)
        elif isinstance(node, ast.AugAssign):
            _extract_target_names(node.target, mod_names)
        elif isinstance(node, ast.AnnAssign):
            _extract_target_names(node.target, mod_names)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _extract_target_names(node.target, mod_names)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    _extract_target_names(item.optional_vars, mod_names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            mod_names.add(node.name)
        elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            mod_names.add(node.target.id)
        elif _AST_MATCH_CASE and isinstance(node, _AST_MATCH_CASE):
            _extract_pattern_names(node.pattern, mod_names)
        elif isinstance(node, ast.Global):
            mod_names.update(node.names)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("exec", "eval"):
            # Modules calling exec/eval with globals() may bind dynamically
            if isinstance(node, ast.Call):
                pass
        for child in ast.iter_child_nodes(node):
            _walk(child)

    for st in mod.body:
        _walk(st)
    return mod_names, has_wildcard


def _has_future_annotations(tree: ast.Module) -> bool:
    return any(
        isinstance(st, ast.ImportFrom)
        and st.module == "__future__"
        and any(a.name == "annotations" for a in st.names)
        for st in tree.body
    )


def _check_pep604_annotations(tree: ast.Module, filename: str) -> list[str]:
    """Flag PEP 604 `X | Y` annotations in modules without `from __future__ import annotations`."""
    if _has_future_annotations(tree):
        return []
    bad_lines: set[int] = set()

    def _scan_ann(ann: ast.AST | None) -> None:
        if ann is None:
            return
        for sub in ast.walk(ann):
            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                ln = getattr(sub, "lineno", 0)
                if ln:
                    bad_lines.add(ln)

    for nd in ast.walk(tree):
        if isinstance(nd, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _scan_ann(nd.returns)
            for a in (*nd.args.posonlyargs, *nd.args.args, *nd.args.kwonlyargs, nd.args.vararg, nd.args.kwarg):
                if a is not None:
                    _scan_ann(a.annotation)
        elif isinstance(nd, ast.AnnAssign):
            _scan_ann(nd.annotation)

    return [
        f"{filename}:{ln}: PEP 604 '|' type annotation requires 'from __future__ import annotations' for Python 3.9 compatibility"
        for ln in sorted(bad_lines)
    ]


def lint_python_source(source: str, filename: str = "<string>") -> list[str]:
    """Static AST syntax & scope validator catching SyntaxError, NameError, definite UnboundLocalError, and unguarded PEP 604 unions."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as e:
        return [f"{filename}:{e.lineno or 0}: SyntaxError: {e.msg}"]

    mod_all_names, mod_wildcard = _collect_module_top_bindings(tree)
    errors: list[str] = _check_pep604_annotations(tree, filename)

    def _stmt_list_terminates(stmts: list[ast.stmt]) -> bool:
        return any(isinstance(s, (ast.Return, ast.Raise, ast.Break, ast.Continue)) for s in stmts)

    def _check_expr(
        node: ast.AST,
        scope_kind: str,
        locals_all: set[str],
        explicit_global: set[str],
        explicit_nonlocal: set[str],
        maybe_bound: set[str],
        enclosing_static: set[str],
        deferred_mod: set[str],
        dynamic_names: bool,
        comp_bindings_stack: list[set[str]],
    ) -> None:
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                nm = node.id
                # Inside comprehension target scopes
                for cb in reversed(comp_bindings_stack):
                    if nm in cb:
                        return
                if scope_kind in ("func", "lambda"):
                    if nm in locals_all and nm not in explicit_global and nm not in explicit_nonlocal:
                        if nm not in maybe_bound:
                            errors.append(f"{filename}:{node.lineno}: UnboundLocalError: local variable '{nm}' referenced before assignment")
                        return
                    if nm in explicit_nonlocal:
                        return
                    if nm in explicit_global:
                        if not dynamic_names and nm not in deferred_mod and nm not in _BUILTIN_NAMES:
                            errors.append(f"{filename}:{node.lineno}: NameError: global name '{nm}' is not defined")
                        return
                elif scope_kind == "module":
                    if nm in maybe_bound or nm in _BUILTIN_NAMES or dynamic_names:
                        return
                    # Forward reference to a module-level name is still invalid during module import if not yet bound
                    errors.append(f"{filename}:{node.lineno}: NameError: name '{nm}' is not defined")
                    return
                elif scope_kind == "class":
                    if nm in maybe_bound:
                        return

                if not dynamic_names and nm not in enclosing_static and nm not in deferred_mod and nm not in _BUILTIN_NAMES:
                    errors.append(f"{filename}:{node.lineno}: NameError: name '{nm}' is not defined")
            return

        if isinstance(node, ast.Lambda):
            l_params: set[str] = set()
            for d in (*node.args.defaults, *(x for x in node.args.kw_defaults if x is not None)):
                _check_expr(d, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, comp_bindings_stack)
            for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                l_params.add(a.arg)
            if node.args.vararg:
                l_params.add(node.args.vararg.arg)
            if node.args.kwarg:
                l_params.add(node.args.kwarg.arg)
            # Lambda runs later so enclosing locals_all may be bound by call time; do not falsely trigger UnboundLocal on outer vars
            next_enc = (enclosing_static | maybe_bound | locals_all) - (explicit_global if scope_kind == "func" else set())
            _check_expr(node.body, "lambda", l_params, set(), set(), l_params, next_enc, deferred_mod, dynamic_names, comp_bindings_stack)
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # First generator iter runs in enclosing scope
            gens = node.generators
            _check_expr(gens[0].iter, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, comp_bindings_stack)
            comp_vars: set[str] = set()
            _extract_target_names(gens[0].target, comp_vars)
            stack2 = [*comp_bindings_stack, comp_vars]
            for cond in gens[0].ifs:
                _check_expr(cond, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, stack2)
            for g in gens[1:]:
                _check_expr(g.iter, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, stack2)
                _extract_target_names(g.target, comp_vars)
                for cond in g.ifs:
                    _check_expr(cond, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, stack2)
            if isinstance(node, ast.DictComp):
                _check_expr(node.key, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, stack2)
                _check_expr(node.value, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, stack2)
            else:
                _check_expr(node.elt, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, stack2)
            return

        if isinstance(node, ast.NamedExpr):
            _check_expr(node.value, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, comp_bindings_stack)
            if isinstance(node.target, ast.Name):
                maybe_bound.add(node.target.id)
            return

        if isinstance(node, ast.Attribute):
            _check_expr(node.value, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, comp_bindings_stack)
            return

        if isinstance(node, ast.Subscript):
            _check_expr(node.value, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, comp_bindings_stack)
            if isinstance(node.ctx, ast.Load) or True:
                _check_expr(node.slice, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, comp_bindings_stack)
            return

        for child in ast.iter_child_nodes(node):
            _check_expr(child, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, comp_bindings_stack)

    def _bind_target_exprs(
        target: ast.AST,
        scope_kind: str,
        locals_all: set[str],
        explicit_global: set[str],
        explicit_nonlocal: set[str],
        maybe_bound: set[str],
        enclosing_static: set[str],
        deferred_mod: set[str],
        dynamic_names: bool,
    ) -> None:
        # Check index/attribute target bases (e.g., obj[idx] = val or obj.attr = val loads obj and idx)
        if isinstance(target, (ast.Attribute, ast.Subscript)):
            _check_expr(target, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, [])
            return
        if isinstance(target, (ast.Tuple, ast.List, ast.Starred)):
            for ch in ast.iter_child_nodes(target):
                _bind_target_exprs(ch, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)

    def _analyze_stmts(
        stmts: list[ast.stmt],
        scope_kind: str,
        locals_all: set[str],
        explicit_global: set[str],
        explicit_nonlocal: set[str],
        maybe_bound: set[str],
        enclosing_static: set[str],
        deferred_mod: set[str],
        dynamic_names: bool,
    ) -> None:
        def _ce(e: ast.AST) -> None:
            _check_expr(e, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names, [])

        for st in stmts:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in st.decorator_list:
                    _ce(dec)
                for d in (*st.args.defaults, *(x for x in st.args.kw_defaults if x is not None)):
                    _ce(d)
                for a in (*st.args.posonlyargs, *st.args.args, *st.args.kwonlyargs, st.args.vararg, st.args.kwarg):
                    if a is not None and a.annotation is not None:
                        _ce(a.annotation)
                if st.returns is not None:
                    _ce(st.returns)
                maybe_bound.add(st.name)
                fg, fnl, floc, fwild = _collect_func_bindings(st)
                init_bound: set[str] = set()
                for a in (*st.args.posonlyargs, *st.args.args, *st.args.kwonlyargs):
                    init_bound.add(a.arg)
                if st.args.vararg:
                    init_bound.add(st.args.vararg.arg)
                if st.args.kwarg:
                    init_bound.add(st.args.kwarg.arg)
                # Nested function runs later so all enclosing locals/globals are potentially bound; class attrs are NOT in enclosing scope
                if scope_kind == "class":
                    next_enc = enclosing_static | deferred_mod
                else:
                    next_enc = enclosing_static | maybe_bound | locals_all
                _analyze_stmts(st.body, "func", floc, fg, fnl, init_bound, next_enc, deferred_mod, dynamic_names or fwild)
            elif isinstance(st, ast.ClassDef):
                for dec in st.decorator_list:
                    _ce(dec)
                for b in st.bases:
                    _ce(b)
                for kw in st.keywords:
                    _ce(kw.value)
                maybe_bound.add(st.name)
                cls_bound: set[str] = set()
                next_enc = enclosing_static | maybe_bound | (locals_all if scope_kind == "func" else set())
                _analyze_stmts(st.body, "class", set(), set(), set(), cls_bound, next_enc, deferred_mod, dynamic_names)
            elif isinstance(st, ast.Import):
                for alias in st.names:
                    maybe_bound.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(st, ast.ImportFrom):
                for alias in st.names:
                    if alias.name != "*":
                        maybe_bound.add(alias.asname or alias.name)
            elif isinstance(st, ast.Assign):
                _ce(st.value)
                for t in st.targets:
                    _bind_target_exprs(t, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
                    _extract_target_names(t, maybe_bound)
            elif isinstance(st, ast.AugAssign):
                _ce(st.target)
                _ce(st.value)
                _extract_target_names(st.target, maybe_bound)
            elif isinstance(st, ast.AnnAssign):
                _ce(st.annotation)
                if st.value is not None:
                    _ce(st.value)
                    _bind_target_exprs(st.target, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
                    _extract_target_names(st.target, maybe_bound)
            elif isinstance(st, (ast.For, ast.AsyncFor)):
                _ce(st.iter)
                _bind_target_exprs(st.target, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
                _extract_target_names(st.target, maybe_bound)
                _analyze_stmts(st.body, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
                if st.orelse:
                    _analyze_stmts(st.orelse, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
            elif isinstance(st, ast.While):
                _ce(st.test)
                _analyze_stmts(st.body, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
                if st.orelse:
                    _analyze_stmts(st.orelse, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
            elif isinstance(st, ast.If):
                _ce(st.test)
                pre_bound = set(maybe_bound)
                b_if = set(pre_bound)
                _analyze_stmts(st.body, scope_kind, locals_all, explicit_global, explicit_nonlocal, b_if, enclosing_static, deferred_mod, dynamic_names)
                b_else = set(pre_bound)
                if st.orelse:
                    _analyze_stmts(st.orelse, scope_kind, locals_all, explicit_global, explicit_nonlocal, b_else, enclosing_static, deferred_mod, dynamic_names)
                if not _stmt_list_terminates(st.body):
                    maybe_bound.update(b_if)
                if not (st.orelse and _stmt_list_terminates(st.orelse)):
                    maybe_bound.update(b_else)
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                for item in st.items:
                    _ce(item.context_expr)
                    if item.optional_vars is not None:
                        _bind_target_exprs(item.optional_vars, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
                        _extract_target_names(item.optional_vars, maybe_bound)
                _analyze_stmts(st.body, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
            elif isinstance(st, ast.Try) or (hasattr(ast, "TryStar") and isinstance(st, ast.TryStar)):
                pre_try = set(maybe_bound)
                b_try = set(pre_try)
                _analyze_stmts(st.body, scope_kind, locals_all, explicit_global, explicit_nonlocal, b_try, enclosing_static, deferred_mod, dynamic_names)
                for h in st.handlers:
                    if h.type is not None:
                        _ce(h.type)
                    b_h = set(pre_try) | (b_try - pre_try)
                    if h.name:
                        b_h.add(h.name)
                    _analyze_stmts(h.body, scope_kind, locals_all, explicit_global, explicit_nonlocal, b_h, enclosing_static, deferred_mod, dynamic_names)
                    if h.name and h.name not in pre_try:
                        b_h.discard(h.name)
                    if not _stmt_list_terminates(h.body):
                        maybe_bound.update(b_h)
                if not _stmt_list_terminates(st.body):
                    maybe_bound.update(b_try)
                if st.orelse:
                    _analyze_stmts(st.orelse, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
                if st.finalbody:
                    _analyze_stmts(st.finalbody, scope_kind, locals_all, explicit_global, explicit_nonlocal, maybe_bound, enclosing_static, deferred_mod, dynamic_names)
            elif _AST_MATCH and isinstance(st, _AST_MATCH):
                _ce(st.subject)
                pre_m = set(maybe_bound)
                for c in st.cases:
                    b_c = set(pre_m)
                    _extract_pattern_names(c.pattern, b_c)
                    if c.guard is not None:
                        _check_expr(c.guard, scope_kind, locals_all, explicit_global, explicit_nonlocal, b_c, enclosing_static, deferred_mod, dynamic_names, [])
                    _analyze_stmts(c.body, scope_kind, locals_all, explicit_global, explicit_nonlocal, b_c, enclosing_static, deferred_mod, dynamic_names)
                    if not _stmt_list_terminates(c.body):
                        maybe_bound.update(b_c)
            elif isinstance(st, ast.Delete):
                for t in st.targets:
                    if isinstance(t, (ast.Attribute, ast.Subscript)):
                        _ce(t)
                    elif isinstance(t, ast.Name):
                        if scope_kind == "func" and t.id in locals_all and t.id not in explicit_global and t.id not in explicit_nonlocal:
                            if t.id not in maybe_bound:
                                errors.append(f"{filename}:{t.lineno}: UnboundLocalError: local variable '{t.id}' deleted before assignment")
                            maybe_bound.discard(t.id)
            else:
                for ch in ast.iter_child_nodes(st):
                    if isinstance(ch, ast.expr):
                        _ce(ch)

    mod_bound: set[str] = set()
    _analyze_stmts(tree.body, "module", set(), set(), set(), mod_bound, set(), mod_all_names, mod_wildcard)
    return errors


def lint_python_files(paths: list[Path]) -> list[str]:
    """Run static syntax and scope checks on the given Python file paths."""
    all_errors: list[str] = []
    for p in paths:
        if any(part in _DEFAULT_LINT_SKIP_PARTS for part in p.parts):
            continue
        try:
            src = p.read_text(encoding="utf-8")
        except OSError as e:
            all_errors.append(f"{p}: OSError reading file: {e}")
            continue
        all_errors.extend(lint_python_source(src, filename=str(p)))
    return all_errors


_BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".woff", ".woff2",
    ".ttf", ".wav", ".mp3", ".flac", ".ogg", ".opus", ".so", ".dtb",
    ".zip", ".xz", ".gz", ".bin", ".onnx", ".db", ".sqlite",
})
_MAC_JSC_PATH = "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"

_POLICY_PRIVACY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("personal host path", re.compile("/" + r"Users/(?!YOUR_USERNAME\b|yourname\b|shared\b|user\b)[A-Za-z0-9_.-]+/")),
    ("private key header", re.compile("-----BEGIN " + r"[A-Z0-9 ]*PRIVATE KEY-----(?!\\nMC4CAQAwBQYDK2VwBCIEIA==|\s*MC4CAQAwBQYDK2VwBCIEIA==)")),
    ("API key literal", re.compile(r"\b(?:sk-(?:proj-)?[A-Za-z0-9]{24,}|ghp_[A-Za-z0-9]{20,})\b")),
    ("personal SSH key name", re.compile(r"\blovebin" + r"_top\b")),
)
_FORBIDDEN_UNIT_CMD_RE = re.compile(
    r"\bsystemctl\b[^\n#;]*(?:restart|stop)\s+(?:--\S+\s+)*"
    r"(?:thinksmart-mic|pipewire(?:-pulse)?|wireplumber|tas5782m-preinit|thinksmart-intercom-tunnel(?:-jp)?)\b"
)
_DEBUGFS_USB_RE = re.compile("/sys/kernel/debug/usb/7000000" + r"\.usb/mode")
_APT_UPGRADE_RE = re.compile(r"(?:^|[;&|]\s*|sudo\s+)apt(?:-get)?\s+upgrade\b")
_PGREP_STOP_RE = re.compile(r"\bpgrep\s+-f\b[^\n]*\|\s*(?:xargs\s+)?kill\s+-STOP\b")
_LIVE_TEST_RM_RE = re.compile(r"\b(?:rmtree|unlink)\s*\([^\n)]*?(?:/var/tmp/(?:thinksmart-|codex-audit-)|/var/lib/thinksmart-(?:tutor|study))")
_LIVE_TEST_WRITE_RE = re.compile(
    r"(?:open\s*\([^\n)]*?/var/lib/thinksmart-(?:tutor|study)[^\n)]*['\"][wax+]|"
    r"/var/lib/thinksmart-(?:tutor|study)[^\n;]*\.(?:write_text|write_bytes)\s*\()"
)
_EXT_ASSET_RE = re.compile(r"<(?:script|link)\b[^>]+(?:src|href)\s*=\s*['\"]https?://[^'\"]+['\"]", re.I)
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_STALE_DOC_COUNT_RE = re.compile(r"(?:545\s*(?:个受管文件|managed files))")


def _top_level_sys_modules_mutations(source: str) -> list[int]:
    """Detect module-level sys.modules writes/setdefaults outside def/class in test files."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    bad: list[int] = []
    for st in tree.body:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for nd in ast.walk(st):
            if isinstance(nd, ast.Assign) and any(
                isinstance(t, ast.Subscript)
                and isinstance(t.value, ast.Attribute)
                and isinstance(t.value.value, ast.Name)
                and t.value.value.id == "sys"
                and t.value.attr == "modules"
                for t in nd.targets
            ):
                bad.append(getattr(nd, "lineno", st.lineno))
            elif (
                isinstance(nd, ast.Call)
                and isinstance(nd.func, ast.Attribute)
                and nd.func.attr == "setdefault"
                and isinstance(nd.func.value, ast.Attribute)
                and isinstance(nd.func.value.value, ast.Name)
                and nd.func.value.value.id == "sys"
                and nd.func.value.attr == "modules"
            ):
                bad.append(getattr(nd, "lineno", st.lineno))
    return sorted(set(bad))


def _iter_policy_files(repo_root: Path) -> list[str]:
    if (repo_root / ".git").exists():
        r = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files"],
            capture_output=True, text=True, timeout=15,
        )
        if r.returncode == 0:
            return [line.strip() for line in r.stdout.splitlines() if line.strip()]
    out: list[str] = []
    for p in repo_root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(repo_root).as_posix()
        parts = set(p.relative_to(repo_root).parts)
        if ".git" in parts or "__pycache__" in parts:
            continue
        out.append(rel)
    return sorted(out)


def _check_js_chunks(chunks: list[tuple[str, str]]) -> list[str]:
    if not chunks:
        return []
    jsc_bin = _MAC_JSC_PATH if os.access(_MAC_JSC_PATH, os.X_OK) else None
    node_bin = None if jsc_bin else shutil.which("node")
    if not jsc_bin and not node_bin:
        return []

    errs: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        manifest = []
        for idx, (label, code) in enumerate(chunks):
            p = tmp_dir / f"chunk_{idx}.js"
            p.write_text(code, encoding="utf-8")
            manifest.append({"name": label, "path": str(p)})
        if jsc_bin:
            driver = tmp_dir / "driver.js"
            driver.write_text(
                "var items = " + json.dumps(manifest) + ";\n"
                "var failed = false;\n"
                "for (var i = 0; i < items.length; i++) {\n"
                "  try { new Function(readFile(items[i].path)); } catch (e) {\n"
                "    print('JS_ERR::' + items[i].name + '::' + e);\n"
                "    failed = true;\n"
                "  }\n"
                "}\n"
                "if (failed) quit(1);\n",
                encoding="utf-8",
            )
            r = subprocess.run([jsc_bin, str(driver)], capture_output=True, text=True, timeout=30)
        else:
            driver = tmp_dir / "driver.cjs"
            driver.write_text(
                "const fs = require('fs');\n"
                "const items = " + json.dumps(manifest) + ";\n"
                "let failed = false;\n"
                "for (const it of items) {\n"
                "  try { new Function(fs.readFileSync(it.path, 'utf8')); } catch (e) {\n"
                "    console.log('JS_ERR::' + it.name + '::' + e.message);\n"
                "    failed = true;\n"
                "  }\n"
                "}\n"
                "if (failed) process.exit(1);\n",
                encoding="utf-8",
            )
            r = subprocess.run([node_bin, str(driver)], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            for line in (r.stdout + "\n" + r.stderr).splitlines():
                if line.startswith("JS_ERR::"):
                    _, name, msg = (line.split("::", 2) + ["", ""])[:3]
                    errs.append(f"{name}: JavaScript syntax error: {msg}")
            if not errs:
                errs.append(f"JavaScript syntax check failed: {(r.stderr or r.stdout).strip()}")
    return errs


def lint_repo_policies(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify privacy, hardware audio/USB safety, eMMC zero-bytecode, PEP 604, UI JS, test isolation, and markdown links."""
    errors: list[str] = []
    js_chunks: list[tuple[str, str]] = []
    rel_files = _iter_policy_files(repo_root)

    for rel in rel_files:
        p = repo_root / rel
        if not p.is_file():
            continue
        parts = Path(rel).parts
        if "vendor" in parts:
            continue
        ext = p.suffix.lower()
        if ext in _BINARY_EXTS:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        # 1. Privacy & secret guard across all tracked text files
        for label, pat in _POLICY_PRIVACY_PATTERNS:
            for ln, line in enumerate(text.splitlines(), 1):
                if pat.search(line):
                    errors.append(f"{rel}:{ln}: Privacy/secret violation ({label})")

        is_test = len(parts) >= 2 and parts[0] == "device" and parts[1] == "tests"
        is_device_exec = len(parts) >= 2 and parts[0] == "device" and not is_test

        # 2. Shell/Python safety rules for device runtime files
        if is_device_exec and ext in (".py", ".sh", ""):
            lines = text.splitlines()
            is_shell = ext == ".sh" or (ext == "" and bool(lines) and lines[0].startswith(("#!/bin/sh", "#!/bin/bash", "#!/usr/bin/env bash")))
            if ext == ".py" or is_shell:
                for ln, line in enumerate(lines, 1):
                    s = line.lstrip()
                    if s.startswith("#"):
                        continue
                    if _FORBIDDEN_UNIT_CMD_RE.search(line):
                        errors.append(f"{rel}:{ln}: Forbidden restart/stop of hardware audio or tunnel unit")
                    if _DEBUGFS_USB_RE.search(line):
                        errors.append(f"{rel}:{ln}: Forbidden debugfs USB mode write (DWC3 drd_work deadlock risk)")
                    if is_shell and _APT_UPGRADE_RE.search(line):
                        errors.append(f"{rel}:{ln}: Forbidden apt upgrade (ABI risk for prebuilt PipeWire/UxPlay)")
                    if is_shell and _PGREP_STOP_RE.search(line):
                        errors.append(f"{rel}:{ln}: Forbidden pgrep -f piped to kill -STOP (self-match deadlock)")
                    if is_shell and re.search(r"(^|\s|/)python3?(?:\s|$)", line):
                        if " -B" not in line and "PYTHONDONTWRITEBYTECODE=1" not in text and "sys.dont_write_bytecode" not in line:
                            errors.append(f"{rel}:{ln}: Python invocation in device shell script must pass -B or set PYTHONDONTWRITEBYTECODE=1")

        # 3. Systemd service zero-bytecode check
        if len(parts) >= 3 and parts[0] == "device" and parts[1] == "configs" and ext == ".service":
            exec_lines = [l for l in text.splitlines() if re.match(r"^\s*ExecStart(?:Pre|Post)?=", l)]
            if any(("python" in l or ".py" in l) for l in exec_lines):
                has_guard = "PYTHONDONTWRITEBYTECODE=1" in text or any(" -B " in l or "/python3 -B" in l or "/python -B" in l for l in exec_lines)
                if not has_guard:
                    errors.append(f"{rel}: Python systemd service must set PYTHONDONTWRITEBYTECODE=1 or pass -B")

        # 4. PEP 604 `from __future__ import annotations` check on Python files outside lint_python_files (xiaozhi-hub, tools)
        if ("xiaozhi-hub" in parts or (parts and parts[0] == "tools")) and ext == ".py":
            try:
                tree = ast.parse(text, filename=rel)
                errors.extend(_check_pep604_annotations(tree, rel))
            except SyntaxError as e:
                errors.append(f"{rel}:{e.lineno or 0}: SyntaxError: {e.msg}")

        # 5. UI HTML / JS offline & syntax checks
        if is_device_exec and ext == ".js":
            js_chunks.append((rel, text))
        elif is_device_exec and ext == ".html":
            for ln, line in enumerate(text.splitlines(), 1):
                if _EXT_ASSET_RE.search(line):
                    errors.append(f"{rel}:{ln}: External HTTP/HTTPS script or stylesheet link not allowed in offline UI")
            for idx, m in enumerate(re.finditer(r"<script(?:\s+[^>]*)?>(.*?)</script>", text, re.S | re.I)):
                attrs = m.group(0).split(">", 1)[0]
                if re.search(r"\bsrc\s*=", attrs, re.I):
                    continue
                body = m.group(1)
                if body.strip():
                    js_chunks.append((f"{rel}#script{idx}", body))

        # 6. Test isolation guard
        if is_test and ext == ".py":
            for ln, line in enumerate(text.splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if _LIVE_TEST_RM_RE.search(line) or _LIVE_TEST_WRITE_RE.search(line):
                    errors.append(f"{rel}:{ln}: Destructive access to live state or live-test scratch dir in test suite")
            if p.name.startswith("test_"):
                for ln in _top_level_sys_modules_mutations(text):
                    errors.append(f"{rel}:{ln}: Top-level sys.modules mutation in test module (isolate stubs with setUpClass/mock.patch.dict)")

        # 7. Markdown relative link & stale count verification
        if ext == ".md":
            for ln, line in enumerate(text.splitlines(), 1):
                if _STALE_DOC_COUNT_RE.search(line):
                    errors.append(f"{rel}:{ln}: Stale hardcoded managed-file count in markdown documentation")
            cleaned = re.sub(r"```.*?```", "", text, flags=re.S)
            for m in _MD_LINK_RE.finditer(cleaned):
                raw_tgt = m.group(1).strip().split()[0]
                if raw_tgt.startswith(("http://", "https://", "mailto:", "file://", "#")):
                    continue
                rel_tgt = raw_tgt.split("#", 1)[0]
                if not rel_tgt:
                    continue
                if not (p.parent / rel_tgt).exists():
                    errors.append(f"{rel}: Broken relative markdown link target '{raw_tgt}'")

    errors.extend(_check_js_chunks(js_chunks))
    return errors


def _local_git_meta() -> dict:
    meta = {"version": "1.0.0", "commit": "", "short": "", "subject": ""}
    try:
        r = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "log", "-1", "--format=%H\n%h\n%s"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0:
            lines = r.stdout.splitlines()
            if len(lines) >= 1 and lines[0].strip():
                meta["commit"] = lines[0].strip()
            if len(lines) >= 2 and lines[1].strip():
                meta["short"] = lines[1].strip()
            if len(lines) >= 3 and lines[2].strip():
                meta["subject"] = lines[2].strip()[:120]
        rt = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "describe", "--tags", "--match", "v[0-9]*.[0-9]*.[0-9]*", "--abbrev=0", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        if rt.returncode == 0 and rt.stdout.strip():
            meta["version"] = rt.stdout.strip()
        dirty = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "status", "--porcelain", "--", "device"],
            capture_output=True, text=True, timeout=5,
        )
        meta["worktree_dirty"] = dirty.returncode != 0 or bool(dirty.stdout.strip())
    except Exception:
        pass
    return meta


def cmd_apply(host: str, key: str, diffs: list[dict], stale: list[dict], do_verify: bool, port: int = 0, *, sync_meta_when_clean: bool = False) -> None:
    sync_meta = _local_git_meta()
    if diffs:
        buf = io.BytesIO()
        manifest = []
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for idx, it in enumerate(diffs):
                arc = f"f_{idx}"
                tf.add(it["local_path"], arcname=arc, recursive=False)
                manifest.append({
                    "arc": arc,
                    "module": it["module"],
                    "remote_path": it["remote_path"],
                    "owner": it["owner"],
                    "mode": it["mode"],
                })
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    else:
        b64 = ""
        manifest = []

    remote_apply = f"""
import base64, contextlib, hashlib, io, json, os, pwd, shutil, subprocess, sys, tarfile, tempfile, time, urllib.request

MANIFEST = {repr(manifest)}
STALE = {repr(stale)}
TAR_B64 = '{b64}'
DO_VERIFY = {bool(do_verify)}
SYNC_META = {repr(sync_meta)}
SYNC_META_WHEN_CLEAN = {bool(sync_meta_when_clean)}

def _write_installed_meta():
    os.makedirs('/var/lib/thinksmart-ota', mode=0o755, exist_ok=True)
    inst_payload = {{
        'version': SYNC_META.get('version') or '1.0.0',
        'commit': SYNC_META.get('commit') or '',
        'short': SYNC_META.get('short') or '',
        'channel': 'release',
        'subject': SYNC_META.get('subject') or '',
        'worktree_dirty': SYNC_META.get('worktree_dirty', True),
        'installed_at': int(time.time()),
    }}
    inst_p = '/var/lib/thinksmart-ota/installed.json'
    fd_i, tmp_i = tempfile.mkstemp(prefix='.installed.', dir='/var/lib/thinksmart-ota')
    try:
        with os.fdopen(fd_i, 'w', encoding='utf-8') as f_i:
            f_i.write(json.dumps(inst_payload, ensure_ascii=False, indent=2) + '\\n')
        os.chmod(tmp_i, 0o644)
        os.replace(tmp_i, inst_p)
    except Exception:
        try:
            os.unlink(tmp_i)
        except OSError:
            pass

ubuntu_pw = pwd.getpwnam('ubuntu')
UID_U, GID_U = ubuntu_pw.pw_uid, ubuntu_pw.pw_gid

def run(cmd, check=True):
    r = subprocess.run(cmd, cwd='/tmp', capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f'Command failed: {{cmd}}\\n{{r.stderr}}\\n{{r.stdout}}')
    return r

def run_u(cmd, check=True):
    return run(['runuser', '-u', 'ubuntu', '--', 'env', 'PYTHONDONTWRITEBYTECODE=1',
                f'XDG_RUNTIME_DIR=/run/user/{{UID_U}}', f'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{{UID_U}}/bus', *cmd], check=check)

touched_mods = sorted({{m['module'] for m in MANIFEST}} | {{s['module'] for s in STALE}})
need_kiosk_reload = any(
    m['remote_path'] in (
        '/usr/local/share/thinksmart-monitor/home_overlay.js',
        '/usr/local/share/thinksmart-qqmusic/kiosk_overlay.js',
        '/etc/systemd/system/thinksmart-kiosk.service',
    )
    or m['remote_path'].startswith((
        '/usr/local/share/thinksmart-home/',
        '/usr/local/share/thinksmart-monitor/',
        '/etc/systemd/system/thinksmart-kiosk.service.d/',
    ))
    or (m['module'] == 'kiosk' and m['remote_path'] != '/usr/local/bin/idle-blanker.py')
    for m in MANIFEST
)
need_blanker_restart = any(
    m['remote_path'] in ('/usr/local/bin/idle-blanker.py', '/usr/local/bin/thinksmart_display.py')
    or m['remote_path'].endswith('/idle-blanker.service')
    for m in MANIFEST
)
need_wake_restart = any(
    m['remote_path'] in (
        '/usr/local/bin/screen-wake-daemon.py',
        '/usr/local/bin/thinksmart_display.py',
        '/etc/systemd/system/screen-wake.service',
    )
    or m['remote_path'].startswith('/etc/systemd/system/screen-wake.service.d/')
    for m in MANIFEST
)
need_prox_restart = any(
    m['remote_path'] == '/usr/local/bin/vcnl4200-proximity-daemon.py'
    or m['remote_path'].endswith('/vcnl4200-proximity-daemon.service')
    for m in MANIFEST
)
need_airplay_restart = any(
    m['remote_path'] in ('/usr/local/bin/thinksmart-airplay.py', '/usr/local/sbin/thinksmart-airplay-tune')
    or m['remote_path'].endswith('/thinksmart-airplay.service')
    for m in MANIFEST
)
need_gpu_wd_restart = any(
    m['remote_path'] in ('/usr/local/bin/gpu-watchdog.py', '/etc/systemd/system/thinksmart-gpu-watchdog.service')
    or m['remote_path'].startswith('/etc/systemd/system/thinksmart-gpu-watchdog.service.d/')
    for m in MANIFEST
)
need_usb_wd_restart = any(
    m['remote_path'] in ('/usr/local/sbin/thinksmart-usb-watchdog', '/etc/systemd/system/thinksmart-usb-watchdog.service')
    or m['remote_path'].startswith('/etc/systemd/system/thinksmart-usb-watchdog.service.d/')
    for m in MANIFEST
)
need_muse_restart = any(
    m['remote_path'] in (
        '/etc/systemd/system/musegadget.service',
        '/etc/systemd/system/thinksmart-muse-storage.service',
        '/usr/local/sbin/thinksmart-muse-ctl',
        '/usr/local/sbin/thinksmart-muse-run',
        '/etc/musegadget/device_guide.md',
    )
    or m['remote_path'].startswith('/etc/musegadget/commands.d/')
    for m in MANIFEST
)
need_systemd_reload = any(m['remote_path'].startswith(('/etc/systemd/system/', '/etc/systemd/user/', '/home/ubuntu/.config/systemd/user/')) for m in MANIFEST)
need_udev_reload = any(m['remote_path'].startswith('/etc/udev/rules.d/') for m in MANIFEST)
need_client_unit_restart = any(
    m['remote_path'] == '/etc/systemd/system/thinksmart-client.service'
    or m['remote_path'].startswith('/etc/systemd/system/thinksmart-client.service.d/')
    for m in MANIFEST
)
need_hub_unit_restart = any(
    m['remote_path'].endswith('/xiaozhi-hub.service')
    or '/xiaozhi-hub.service.d/' in m['remote_path']
    for m in MANIFEST
)
need_intercom_restart = any(
    m['remote_path'] in (
        '/usr/local/bin/thinksmart-intercom.py',
        '/usr/local/bin/thinksmart-intercom-ui.py',
        '/etc/systemd/system/thinksmart-intercom.service',
        '/etc/systemd/system/thinksmart-admin-secret.service',
    )
    or m['remote_path'].startswith((
        '/usr/local/share/thinksmart-intercom/',
        '/etc/systemd/system/thinksmart-intercom.service.d/',
    ))
    for m in MANIFEST
)
_SHARED_LIB_MODS = {{
    '/usr/local/bin/thinksmart_subsonic.py': {{'qqmusic'}},
    '/usr/local/bin/thinksmart_fnmusic.py': {{'qqmusic'}},
    '/usr/local/bin/thinksmart_smb_music.py': {{'qqmusic'}},
    '/usr/local/bin/thinksmart_smb_vendor.zip': {{'qqmusic', 'home', 'admin'}},
    '/usr/local/bin/thinksmart_ota.py': {{'client', 'admin'}},
    '/usr/local/bin/thinksmart_deps.py': set(),
    '/usr/local/bin/thinksmart_photos.py': {{'home', 'admin'}},
    '/usr/local/bin/thinksmart_themes.py': {{'home', 'admin'}},
    '/usr/local/bin/thinksmart_tz.py': {{'home', 'client', 'hub', 'study', 'monitor', 'admin', 'qqmusic', 'intercom'}},
    '/usr/local/bin/thinksmart_plugins.py': {{'home', 'client', 'intercom', 'admin', 'tutor', 'hub'}},
    '/usr/local/bin/thinksmart_muse_policy.py': {{'client', 'admin'}},
    '/usr/local/bin/thinksmart_muse_ops.py': {{'client', 'admin'}},
    '/usr/local/bin/thinksmart_muse_storage.py': {{'client', 'admin'}},
    '/usr/local/bin/thinksmart_muse_inbox.py': {{'client'}},
    '/usr/local/bin/thinksmart_muse_family.py': {{'client', 'admin'}},
    '/usr/local/bin/thinksmart_muse_library.py': {{'client', 'admin'}},
    '/usr/local/bin/thinksmart_pdf_vendor.zip': {{'client'}},
    '/usr/local/bin/thinksmart_display.py': {{'client', 'home', 'study', 'monitor', 'admin'}},
    '/usr/local/bin/thinksmart_study_local.py': {{'study'}},
    '/usr/local/bin/thinksmart_market.py': {{'home'}},
    '/usr/local/bin/thinksmart_kuma.py': {{'admin', 'monitor'}},
    '/usr/local/bin/thinksmart_chat.py': {{'admin', 'hub', 'study', 'tutor'}},
    '/usr/local/bin/thinksmart_study_worker.py': {{'study'}},
    '/usr/local/bin/thinksmart_wakeword.py': {{'client', 'admin'}},
    '/usr/local/bin/thinksmart_wakeword_pinyin.txt': {{'client', 'admin'}},
    '/usr/local/bin/thinksmart_http.py': {{'home', 'client', 'intercom', 'admin', 'qqmusic', 'monitor', 'study', 'tutor'}},
}}
extra_unit_mods = set()
for m in MANIFEST:
    rp_u = m['remote_path']
    if rp_u in _SHARED_LIB_MODS:
        extra_unit_mods.update(_SHARED_LIB_MODS[rp_u])
    elif rp_u.startswith(('/opt/thinksmart-addons/vendor/smbprotocol/', '/opt/thinksmart-addons/vendor/smbclient/', '/opt/thinksmart-addons/vendor/spnego/')):
        extra_unit_mods.add('qqmusic')
    elif rp_u.startswith('/opt/thinksmart-addons/vendor/lunar_python/'):
        extra_unit_mods.update({{'home', 'client', 'qqmusic'}})
    if rp_u == '/etc/systemd/system/thinksmart-admin-secret.service':
        extra_unit_mods.add('admin')
for m in MANIFEST:
    rp_u = m['remote_path']
    for u_mod, u_name in (
        ('home', 'thinksmart-home.service'),
        ('qqmusic', 'thinksmart-qqmusic.service'),
        ('monitor', 'thinksmart-monitor.service'),
        ('study', 'thinksmart-study.service'),
        ('admin', 'thinksmart-admin.service'),
        ('tutor', 'thinksmart-tutor.service'),
    ):
        if rp_u == f'/etc/systemd/system/{{u_name}}' or rp_u.startswith(f'/etc/systemd/system/{{u_name}}.d/'):
            extra_unit_mods.add(u_mod)
pre_want_mods = set(touched_mods) | extra_unit_mods
if (
    any(m in pre_want_mods for m in ('client', 'hub', 'kiosk'))
    or need_kiosk_reload
    or need_client_unit_restart
    or need_hub_unit_restart
    or need_intercom_restart
):
    assert not os.path.exists(f'/run/user/{{UID_U}}/intercom-call-active'), 'Intercom call active!'
    try:
        with urllib.request.urlopen('http://127.0.0.1:8090/events', timeout=3) as resp:
            for _ in range(5):
                ln = resp.readline().decode('utf-8', 'replace')
                if ln.startswith('data:'):
                    ev = json.loads(ln[5:].strip())
                    st = (ev.get('status') or {{}}).get('state')
                    assert st in ('idle', 'sleeping'), f'Client busy ({{st}}), refusing restart!'
                    assert not (ev.get('alarms') or {{}}).get('ringing'), 'Alarm ringing, refusing restart!'
                    break
    except AssertionError:
        raise
    except Exception:
        pass

if MANIFEST or STALE:
    ts = time.strftime('%Y%m%d-%H%M%S')
    bk = f'/var/backups/thinksmart-sync-{{ts}}'
    os.makedirs(bk, mode=0o700, exist_ok=True)
    man_lines = []
    for item in (MANIFEST + STALE):
        rp = item['remote_path']
        if os.path.isfile(rp) and not os.path.islink(rp):
            dp = os.path.join(bk, 'files', rp.lstrip('/'))
            os.makedirs(os.path.dirname(dp), exist_ok=True)
            shutil.copy2(rp, dp)
            h = hashlib.sha256(open(dp, 'rb').read()).hexdigest()
            man_lines.append(f'{{h}}  {{rp}}')
    with open(os.path.join(bk, 'MANIFEST.sha256'), 'w') as mf:
        mf.write('\\n'.join(man_lines) + '\\n')
    os.chmod(os.path.join(bk, 'MANIFEST.sha256'), 0o600)
    try:
        old_sync_bks = sorted(
            d for d in os.listdir('/var/backups')
            if d.startswith('thinksmart-sync-20') and os.path.isdir(os.path.join('/var/backups', d))
        )
        for stale_bk in old_sync_bks[:-5]:
            shutil.rmtree(os.path.join('/var/backups', stale_bk), ignore_errors=True)
        kept_bks = old_sync_bks[-5:]
        bk_bytes = 0
        for kd in kept_bks:
            for r_dir, d_names, f_names in os.walk(os.path.join('/var/backups', kd), followlinks=False):
                for fn in f_names:
                    fp = os.path.join(r_dir, fn)
                    if not os.path.islink(fp):
                        bk_bytes += os.lstat(fp).st_size
        st_path = '/var/backups/.thinksmart-sync-stats.json'
        if not os.path.islink(st_path):
            prev_jb = None
            if os.path.isfile(st_path):
                try:
                    with open(st_path, 'r', encoding='utf-8') as pf:
                        prev_st = json.load(pf)
                    if isinstance(prev_st, dict) and isinstance(prev_st.get('journal_bytes'), int):
                        prev_jb = prev_st['journal_bytes']
                except Exception:
                    pass
            st_obj = {{
                'count': len(kept_bks),
                'bytes': bk_bytes,
                'latest': kept_bks[-1].replace('thinksmart-sync-', '', 1) if kept_bks else '',
                'updated_at': int(time.time()),
            }}
            if prev_jb is not None:
                st_obj['journal_bytes'] = prev_jb
            fd_s, tmp_s = tempfile.mkstemp(prefix='.thinksmart-sync-stats.', dir='/var/backups')
            try:
                with os.fdopen(fd_s, 'w', encoding='utf-8') as sf:
                    json.dump(st_obj, sf, separators=(',', ':'))
                os.chmod(tmp_s, 0o644)
                os.replace(tmp_s, st_path)
            except Exception:
                try:
                    os.unlink(tmp_s)
                except OSError:
                    pass
                raise
    except OSError:
        pass

    if MANIFEST:
        work = tempfile.mkdtemp(prefix='ts_sync_', dir='/tmp')
        try:
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(TAR_B64)), mode='r:gz') as tf:
                tf.extractall(work)
            for item in MANIFEST:
                sp = os.path.join(work, item['arc'])
                rp = item['remote_path']
                parent = os.path.dirname(rp)
                if not os.path.isdir(parent):
                    missing = []
                    cur = parent
                    while cur and cur != '/' and not os.path.isdir(cur):
                        missing.append(cur)
                        cur = os.path.dirname(cur)
                    os.makedirs(parent, mode=0o755, exist_ok=True)
                    if item['owner'] == 'ubuntu':
                        for d in missing:
                            os.chown(d, UID_U, GID_U)
                if os.path.islink(rp):
                    raise RuntimeError(f'Refusing to overwrite symlink target: {{rp}}')
                tmp_p = f'{{rp}}.sync.{{os.getpid()}}.tmp'
                if os.path.lexists(tmp_p):
                    os.unlink(tmp_p)
                fd_t = os.open(tmp_p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), item['mode'])
                try:
                    with os.fdopen(fd_t, 'wb') as df, open(sp, 'rb') as sf:
                        shutil.copyfileobj(sf, df)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_p)
                    raise
                os.chmod(tmp_p, item['mode'])
                if item['owner'] == 'ubuntu':
                    os.chown(tmp_p, UID_U, GID_U)
                else:
                    os.chown(tmp_p, 0, 0)
                os.replace(tmp_p, rp)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        for pyc_root in (
            '/usr/local/sbin/__pycache__',
            '/usr/local/bin/__pycache__',
            '/opt/thinksmart/client/1.0.0-self/thinksmart_client/__pycache__',
        ):
            if os.path.isdir(pyc_root) and not os.path.islink(pyc_root):
                shutil.rmtree(pyc_root, ignore_errors=True)
        for v_root, v_dirs, _ in os.walk('/opt/thinksmart-addons/vendor'):
            if '__pycache__' in v_dirs:
                shutil.rmtree(os.path.join(v_root, '__pycache__'), ignore_errors=True)
                v_dirs.remove('__pycache__')

    for s in STALE:
        rp = s['remote_path']
        if os.path.isfile(rp) and not os.path.islink(rp):
            os.unlink(rp)
        parent = os.path.dirname(rp)
        while parent not in (
            '/',
            '/opt/thinksmart/client/1.0.0-self',
            '/usr/local/share/thinksmart-monitor',
            '/home/ubuntu/xiaozhi-hub-server',
            '/home/ubuntu/xiaozhi-hub-server/scripts',
            '/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server',
        ):
            try:
                for pyc_d in (os.path.join(parent, '__pycache__'),):
                    if os.path.isdir(pyc_d):
                        shutil.rmtree(pyc_d, ignore_errors=True)
                os.rmdir(parent)
                parent = os.path.dirname(parent)
            except OSError:
                break

    if 'hub' in touched_mods and os.path.isdir('/home/ubuntu/xiaozhi-hub-server/.git'):
        hub_paths = ['main/xiaozhi-server', 'scripts']
        for extra_hf in ('README.md', '.gitignore'):
            if os.path.isfile(f'/home/ubuntu/xiaozhi-hub-server/{{extra_hf}}'):
                hub_paths.append(extra_hf)
        run_u(['git', '-C', '/home/ubuntu/xiaozhi-hub-server', 'add', '-A', *hub_paths], check=False)
        if run_u(['git', '-C', '/home/ubuntu/xiaozhi-hub-server', 'status', '--porcelain', '--untracked-files=no'], check=False).stdout.strip():
            run_u(
                [
                    'git', '-C', '/home/ubuntu/xiaozhi-hub-server',
                    '-c', 'user.name=thinksmart-sync',
                    '-c', 'user.email=sync@localhost',
                    'commit', '-m', f'sync: update hub from unified thinksmart-view ({{ts}})',
                ],
                check=False,
            )

    for priv_d in ('/home/ubuntu/.config/thinksmart-qweather', '/home/ubuntu/.config/thinksmart-failover'):
        if not os.path.islink(priv_d):
            os.makedirs(priv_d, mode=0o700, exist_ok=True)
            os.chmod(priv_d, 0o700)
            os.chown(priv_d, UID_U, GID_U)

    muse_dir = '/var/lib/thinksmart-muse'
    if not os.path.islink(muse_dir):
        import grp as _grp
        try:
            muse_gid = _grp.getgrnam('musegadget').gr_gid
            muse_mode = 0o3775
        except KeyError:
            muse_gid = GID_U
            muse_mode = 0o0775
        os.makedirs(muse_dir, mode=muse_mode, exist_ok=True)
        os.chown(muse_dir, UID_U, muse_gid)
        os.chmod(muse_dir, muse_mode)
        for fname, fmode in (('.inbox.lock', 0o660), ('inbox.json', 0o664)):
            fp = os.path.join(muse_dir, fname)
            if os.path.isfile(fp) and not os.path.islink(fp):
                os.chown(fp, UID_U, muse_gid)
                os.chmod(fp, fmode)

    def _is_mnt_path(p):
        try:
            with open('/proc/self/mountinfo', 'r', encoding='utf-8') as f:
                for line in f:
                    parts = line.split(' ')
                    if len(parts) > 4 and parts[4] == p:
                        return True
        except Exception:
            pass
        return False

    _muse_shared_fresh_mnt = False
    if need_systemd_reload:
        if any(m['remote_path'].startswith('/etc/systemd/system/') for m in MANIFEST):
            run(['systemctl', 'daemon-reload'])
            if os.path.isfile('/etc/systemd/system/thinksmart-admin-secret.service'):
                run(['systemctl', 'enable', '--now', 'thinksmart-admin-secret.service'], check=False)
            if os.path.isfile('/etc/systemd/system/thinksmart-storage-maint.socket'):
                run(['systemctl', 'enable', '--now', 'thinksmart-storage-maint.socket'], check=False)
            if os.path.isfile('/etc/systemd/system/thinksmart-plugin-ctl.socket'):
                run(['systemctl', 'enable', '--now', 'thinksmart-plugin-ctl.socket'], check=False)
            if os.path.isfile('/etc/systemd/system/thinksmart-ota-ctl.socket'):
                run(['systemctl', 'enable', '--now', 'thinksmart-ota-ctl.socket'], check=False)
            if os.path.isfile('/etc/systemd/system/thinksmart-muse-storage.service'):
                _was_muse_mnt = _is_mnt_path('/var/lib/thinksmart-muse')
                run(['systemctl', 'enable', '--now', 'thinksmart-muse-storage.service'], check=False)
                if (not _was_muse_mnt) and _is_mnt_path('/var/lib/thinksmart-muse'):
                    _muse_shared_fresh_mnt = True
            if os.path.isfile('/etc/systemd/system/thinksmart-muse-ctl.socket'):
                run(['systemctl', 'enable', '--now', 'thinksmart-muse-ctl.socket'], check=False)
            if os.path.isfile('/etc/systemd/system/thinksmart-storage-maint.timer'):
                run(['systemctl', 'enable', '--now', 'thinksmart-storage-maint.timer'], check=False)
            if os.path.isfile('/etc/systemd/system/thinksmart-oom-protect.service'):
                run(['systemctl', 'enable', '--now', 'thinksmart-oom-protect.service'], check=False)
            if os.path.isfile('/etc/systemd/system/thinksmart-oom-protect.timer'):
                run(['systemctl', 'enable', '--now', 'thinksmart-oom-protect.timer'], check=False)
            # 10.1" SD-X501F only (hardware overlay): speaker route + TAS5805M amp guard
            if os.path.isfile('/etc/systemd/system/tas5805m-guard.timer'):
                run(['systemctl', 'enable', '--now', 'tas5805m-guard.timer'], check=False)
        if any(m['remote_path'].startswith(('/home/ubuntu/.config/systemd/user/', '/etc/systemd/user/')) for m in MANIFEST):
            run_u(['systemctl', '--user', 'daemon-reload'], check=False)
    if need_udev_reload:
        run(['udevadm', 'control', '--reload-rules'], check=False)
        run(['udevadm', 'trigger', '--subsystem-match=iio'], check=False)

    # Selective safe service restarts (NEVER mic / pipewire / tunnel!)
    FORBIDDEN = set({json.dumps(sorted(FORBIDDEN_RESTART_UNITS))})
    MOD_RESTARTS = {{
        'home': ('sys', 'thinksmart-home.service'),
        'qqmusic': ('sys', 'thinksmart-qqmusic.service'),
        'monitor': ('sys', 'thinksmart-monitor.service'),
        'study': ('sys', 'thinksmart-study.service'),
        'tutor': ('sys_if_active', 'thinksmart-tutor.service'),
        'admin': ('sys_if_active', 'thinksmart-admin.service'),
        'intercom': ('sys', 'thinksmart-intercom.service'),
        'hub': ('user', 'xiaozhi-hub.service'),
        'client': ('sys', 'thinksmart-client.service'),
    }}
    MOD_ORDER = ('home', 'qqmusic', 'monitor', 'study', 'tutor', 'admin', 'intercom', 'hub', 'client')
    MOD_PORTS = {{
        'home': 8095, 'qqmusic': 8091, 'monitor': 8092, 'study': 8093,
        'tutor': 8096, 'admin': 8097, 'hub': 16688, 'client': 8090, 'intercom': 18091,
    }}
    def _wait_port(port, timeout=6.0):
        import socket as _sock
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with _sock.create_connection(('127.0.0.1', port), timeout=0.25):
                    time.sleep(0.20)
                    return True
            except OSError:
                time.sleep(0.18)
        return False

    want_set = set(touched_mods) | extra_unit_mods
    if _muse_shared_fresh_mnt:
        want_set.update(('client', 'admin'))
    if need_hub_unit_restart:
        want_set.add('hub')
    if need_client_unit_restart:
        want_set.add('client')
    if need_intercom_restart:
        want_set.add('intercom')
    restart_mods = [m for m in MOD_ORDER if m in want_set] + sorted(want_set - set(MOD_ORDER))
    intercom_active = os.path.exists(f'/run/user/{{UID_U}}/intercom-call-active')
    if intercom_active:
        print('  [defer] Active intercom call detected; skipping call-sensitive service restarts')
    for mod in restart_mods:
        if intercom_active and mod in ('intercom', 'client'):
            continue
        spec = MOD_RESTARTS.get(mod)
        if not spec:
            continue
        kind, unit = spec
        assert unit not in FORBIDDEN, f'Refusing to restart forbidden unit: {{unit}}'
        restarted = False
        if kind == 'user':
            run_u(['systemctl', '--user', 'restart', unit])
            restarted = True
        elif kind == 'sys':
            uf_state = run(['systemctl', 'is-enabled', unit], check=False).stdout.strip()
            if unit in ('thinksmart-qqmusic.service', 'thinksmart-monitor.service', 'thinksmart-study.service', 'thinksmart-intercom.service') and uf_state in ('disabled', 'masked'):
                continue
            run(['systemctl', 'restart', unit])
            restarted = True
        elif kind == 'sys_if_active':
            if run(['systemctl', 'is-active', unit], check=False).stdout.strip() == 'active':
                run(['systemctl', 'restart', unit])
                restarted = True
        if restarted and mod in MOD_PORTS:
            _wait_port(MOD_PORTS[mod])

    if need_kiosk_reload and not intercom_active and not os.path.exists(f'/run/user/{{UID_U}}/uxplay-mirroring-active'):
        if run(['systemctl', 'is-active', 'thinksmart-kiosk.service'], check=False).stdout.strip() == 'active':
            run(['systemctl', 'restart', 'thinksmart-kiosk.service'])
    if need_blanker_restart:
        if run_u(['systemctl', '--user', 'is-active', 'idle-blanker.service'], check=False).stdout.strip() == 'active':
            rst_flag = f'/run/user/{{UID_U}}/.blanker-restarting'
            try:
                fd_r = os.open(rst_flag, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o644)
                try:
                    os.write(fd_r, b'1\\n')
                    os.fchown(fd_r, UID_U, GID_U)
                finally:
                    os.close(fd_r)
            except OSError:
                pass
            try:
                run_u(['systemctl', '--user', 'restart', 'idle-blanker.service'])
            finally:
                try:
                    os.unlink(rst_flag)
                except OSError:
                    pass
    if need_wake_restart:
        if run(['systemctl', 'is-active', 'screen-wake.service'], check=False).stdout.strip() == 'active':
            run(['systemctl', 'restart', 'screen-wake.service'])
    if need_prox_restart:
        if run_u(['systemctl', '--user', 'is-active', 'vcnl4200-proximity-daemon.service'], check=False).stdout.strip() == 'active':
            run_u(['systemctl', '--user', 'restart', 'vcnl4200-proximity-daemon.service'])
    if need_airplay_restart:
        if (not os.path.exists(f'/run/user/{{UID_U}}/uxplay-mirroring-active')
                and not os.path.exists(f'/run/user/{{UID_U}}/uxplay-audio-active')
                and run_u(['systemctl', '--user', 'is-active', 'thinksmart-airplay.service'], check=False).stdout.strip() == 'active'):
            run_u(['systemctl', '--user', 'restart', 'thinksmart-airplay.service'])
    if need_gpu_wd_restart:
        if run(['systemctl', 'is-active', 'thinksmart-gpu-watchdog.service'], check=False).stdout.strip() == 'active':
            run(['systemctl', 'restart', 'thinksmart-gpu-watchdog.service'])
    if need_usb_wd_restart:
        if run(['systemctl', 'is-active', 'thinksmart-usb-watchdog.service'], check=False).stdout.strip() == 'active':
            run(['systemctl', 'restart', 'thinksmart-usb-watchdog.service'])
    if need_muse_restart or _muse_shared_fresh_mnt:
        if (run(['systemctl', 'is-active', 'musegadget.service'], check=False).stdout.strip() == 'active'
                and run(['systemctl', 'is-active', 'thinksmart-muse-pair.service'], check=False).stdout.strip() != 'active'):
            run(['systemctl', 'restart', 'musegadget.service'])
    if os.path.isfile('/usr/local/sbin/thinksmart-oom-protect'):
        run(['/usr/local/sbin/thinksmart-oom-protect'], check=False)

    try:
        _write_installed_meta()
    except Exception:
        pass

    print(f'SYNCED {{len(MANIFEST)}} updated + {{len(STALE)}} pruned files across modules {{touched_mods}} (backup: {{bk}})')
else:
    if SYNC_META_WHEN_CLEAN:
        try:
            cur_inst = {{}}
            if os.path.isfile('/var/lib/thinksmart-ota/installed.json'):
                cur_inst = json.loads(open('/var/lib/thinksmart-ota/installed.json', 'r', encoding='utf-8').read())
            want_keys = (
                SYNC_META.get('version') or '1.0.0',
                SYNC_META.get('commit') or '',
                SYNC_META.get('short') or '',
                SYNC_META.get('subject') or '',
                bool(SYNC_META.get('worktree_dirty', True)),
            )
            cur_keys = (
                cur_inst.get('version') or '1.0.0',
                cur_inst.get('commit') or '',
                cur_inst.get('short') or '',
                cur_inst.get('subject') or '',
                bool(cur_inst.get('worktree_dirty', True)),
            )
            if cur_keys != want_keys:
                _write_installed_meta()
                print('SYNCED_META: updated installed.json to match clean local commit')
        except Exception:
            pass
    print('NO_CHANGES_TO_APPLY')

if DO_VERIFY:
    if 'hub' in pre_want_mods or 'client' in pre_want_mods or need_hub_unit_restart or need_client_unit_restart:
        for _ in range(30):
            try:
                with urllib.request.urlopen('http://127.0.0.1:8090/api/health', timeout=2) as r:
                    hj = json.loads(r.read().decode())
                    if hj.get('audio') and hj.get('hub'):
                        break
            except Exception:
                pass
            time.sleep(1.0)
    diag = run(['/usr/local/bin/diagnose-wake.sh'])
    assert '0 个错误，0 个警告' in diag.stdout, diag.stdout
    if os.path.isdir('/home/ubuntu/xiaozhi-hub-server/.git'):
        dirty = run_u(['git', '-C', '/home/ubuntu/xiaozhi-hub-server', 'status', '--porcelain', '--untracked-files=no']).stdout.strip()
        assert dirty == '', f'Hub git dirty: {{dirty}}'
        print('VERIFY_OK: diagnose-wake 0 errors / 0 warnings, hub git clean!')
    else:
        print('VERIFY_OK: diagnose-wake 0 errors / 0 warnings (bare-metal mode, no hub .git)!')
"""
    r = ssh_python(host, key, remote_apply, timeout=180, port=port, sudo=_needs_sudo(host))
    sys.stdout.write(r.stdout)
    if r.stderr:
        sys.stderr.write(r.stderr)
    if r.returncode != 0:
        sys.exit(r.returncode)


def main():
    ap = argparse.ArgumentParser(description="ThinkSmart View incremental sync & verification tool")
    ap.add_argument("--host", default=DEFAULT_HOST, help="SSH host (default: THINKSMART_SSH_HOST or root@192.168.1.88)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="SSH port (default: THINKSMART_SSH_PORT or 22)")
    ap.add_argument("--key", default=default_ssh_key(), help="SSH private key path")
    ap.add_argument("--modules", default="", help="Comma-separated modules (default: all)")
    ap.add_argument("--hardware", default="auto", help="Hardware overlay profile: auto, cd-18781y (8\"), sd-x501f (10.1\")")
    ap.add_argument("--diff", action="store_true", help="Show file differences between repo and device")
    ap.add_argument("--apply", action="store_true", help="Backup and sync changed files to device")
    ap.add_argument("--verify", action="store_true", help="Run diagnose-wake.sh and hygiene checks")
    ap.add_argument("--check", action="store_true", help="Run local Python AST syntax & scope checks without SSH")
    ap.add_argument("--no-lint", action="store_true", help="Skip pre-sync Python static check (emergency use only)")
    args = ap.parse_args()

    mods = {m.strip() for m in args.modules.split(",") if m.strip()} or None
    hw_arg = str(args.hardware or "auto").strip().lower()
    def _is_python_script(p: Path) -> bool:
        if p.suffix == ".py":
            return True
        if not p.suffix and p.parent.name in ("bin", "sbin"):
            try:
                sb = p.open("rb").readline(128)
            except OSError:
                return False
            return sb.startswith(b"#!") and b"python" in sb
        return False

    if args.check:
        base_items = collect_module_files(mods, hardware_model=("cd-18781y" if hw_arg == "auto" else hw_arg))
        py_paths = [it["local_path"] for it in base_items if _is_python_script(it["local_path"])]
        hw_root = DEV_DIR / "hardware"
        if hw_root.is_dir():
            seen_py = {p.resolve() for p in py_paths}
            for hp in sorted(hw_root.rglob("*")):
                if not hp.is_file() or hp.resolve() in seen_py:
                    continue
                if _is_python_script(hp):
                    py_paths.append(hp)
                    seen_py.add(hp.resolve())
        lint_errs = lint_python_files(py_paths)
        policy_errs = lint_repo_policies(REPO_ROOT)
        all_check_errs = lint_errs + policy_errs
        if all_check_errs:
            for e in all_check_errs:
                sys.stderr.write(f"LINT_ERROR: {e}\n")
            sys.exit(1)
        print(f"LINT_OK: {len(py_paths)} tracked Python file(s) passed static AST syntax & scope check.")
        print("POLICY_OK: repo policy checks passed.")
        if not args.diff and not args.apply and not args.verify:
            return

    hw_model = detect_remote_hardware_model(args.host, args.key, port=args.port) if hw_arg == "auto" else hw_arg
    items = collect_module_files(mods, hardware_model=hw_model)

    diffs, stale = cmd_diff(args.host, args.key, items, prune_mods=(mods if mods is not None else {"client", "hub", "monitor"}), port=args.port)

    if args.diff or not args.apply:
        print(f"Checked {len(items)} tracked files against {args.host}: {len(diffs)} modified/missing, {len(stale)} obsolete remote file(s).")
        for d in diffs:
            print(f"  [{d['status']:8s}] ({d['module']}) {d['remote_path']}")
        for s in stale:
            print(f"  [obsolete] ({s['module']}) {s['remote_path']}")
        if not args.apply and not args.verify:
            return

    if args.apply and not args.no_lint:
        if diffs:
            py_diffs = [d["local_path"] for d in diffs if _is_python_script(d["local_path"])]
            lint_errs = lint_python_files(py_diffs)
        else:
            lint_errs = []
        policy_errs = lint_repo_policies(REPO_ROOT)
        all_apply_errs = lint_errs + policy_errs
        if all_apply_errs:
            sys.stderr.write("Aborting --apply due to pre-sync Python/policy lint errors:\n")
            for e in all_apply_errs:
                sys.stderr.write(f"  LINT_ERROR: {e}\n")
            sys.exit(1)

    if args.apply or args.verify:
        cmd_apply(args.host, args.key, diffs if args.apply else [], stale if args.apply else [], args.verify, port=args.port, sync_meta_when_clean=bool(args.apply and mods is None))


if __name__ == "__main__":
    main()
