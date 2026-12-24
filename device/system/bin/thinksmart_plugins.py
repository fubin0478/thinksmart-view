"""Shared plugin registry, cached flag reader, and control client for ThinkSmart View.

Single source of truth imported by thinksmart-plugin-ctl (root), thinksmart-admin,
thinksmart-home, thinksmart-intercom, and thinksmart-client. Never raises on missing
or unreadable config — fails open (all plugins enabled) for backward compatibility.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

PLUGINS_FILE_ENV = 'THINKSMART_PLUGINS_FILE'
DEFAULT_PLUGINS_FILE = '/etc/thinksmart-plugins.json'
PLUGIN_CTL_SOCK_ENV = 'THINKSMART_PLUGIN_CTL_SOCK'
DEFAULT_PLUGIN_CTL_SOCK = '/run/thinksmart-plugin-ctl.sock'
PLUGIN_CTL_SCRIPT = '/usr/local/sbin/thinksmart-plugin-ctl'

FORBIDDEN_UNITS = frozenset({
    'thinksmart-mic', 'thinksmart-mic.service',
    'pipewire', 'pipewire.service',
    'pipewire-pulse', 'pipewire-pulse.service',
    'wireplumber', 'wireplumber.service',
    'tas5782m-preinit', 'tas5782m-preinit.service',
    'thinksmart-intercom-tunnel', 'thinksmart-intercom-tunnel.service',
    'thinksmart-intercom-tunnel-jp', 'thinksmart-intercom-tunnel-jp.service',
    'weston', 'weston.service',
    'thinksmart-kiosk', 'thinksmart-kiosk.service',
    'thinksmart-client', 'thinksmart-client.service',
    'xiaozhi-hub', 'xiaozhi-hub.service',
    'thinksmart-home', 'thinksmart-home.service',
    'thinksmart-admin', 'thinksmart-admin.service', 'thinksmart-admin.socket',
    'thinksmart-intercom', 'thinksmart-intercom.service',
    'idle-blanker', 'idle-blanker.service',
    'screen-wake', 'screen-wake.service',
    'display-guard', 'display-guard.service',
    'vcnl4200-proximity-daemon', 'vcnl4200-proximity-daemon.service',
    'thinksmart-gpu-watchdog', 'thinksmart-gpu-watchdog.service',
    'thinksmart-qqmusic', 'thinksmart-qqmusic.service',
})

CORE_LOCKED = (
    {'id': 'voice', 'name': '小智语音与唤醒', 'desc': '本地唤醒词监听、硬件 AEC 回声消除与语音中枢'},
    {'id': 'audio', 'name': '麦克风与 Hi-Fi 音频栈', 'desc': 'PipeWire 48kHz 音频总线、TAS5782M 功放与蓝牙协议'},
    {'id': 'home', 'name': '桌面时钟与系统底座', 'desc': '主时钟、农历、节假日与系统设置底座'},
    {'id': 'display', 'name': '屏幕显示与触控守护', 'desc': 'Weston 合成器、WebKit 容器、光感调光与重力转屏'},
    {'id': 'admin', 'name': '统一管理后台与门控反代', 'desc': '局域网/隧道管理入口及密码与外网安全门控'},
    {'id': 'desktop_ui', 'name': '桌面天气与月历', 'desc': '主页实时天气预报与右侧月历卡片（常驻以保持桌面统一视觉）'},
    {'id': 'qqmusic', 'name': 'QQ 音乐与广播电台', 'desc': '无损音乐、广播电台、U 盘曲库与助眠声景引擎（常驻保护）'},
    {'id': 'messages', 'name': '家庭留言与语音传话', 'desc': '手机与屏幕双向留言、日程提醒与到家播报（常驻保护）'},
)

PLUGIN_GROUPS = (
    {
        'id': 'services',
        'name': '后台服务',
        'desc': '关掉能省内存，数据都留着',
        'bulk_toggle': False,
    },
    {
        'id': 'toolbox',
        'name': '学习工具箱',
        'desc': '都关掉时，主页的「工具箱」也会收起来',
        'bulk_toggle': True,
    },
    {
        'id': 'focus_sleep',
        'name': '专注与睡眠',
        'desc': '都关掉时，主页的「专注睡眠」也会收起来',
        'bulk_toggle': True,
    },
    {
        'id': 'family',
        'name': '家庭生活',
        'desc': '',
        'bulk_toggle': True,
    },
    {
        'id': 'accessories',
        'name': '配件',
        'desc': '',
        'bulk_toggle': False,
    },
)

GROUP_ALIASES: dict[str, tuple[str, ...]] = {
    'toolbox': ('calc', 'dict', 'schedule', 'fx', 'worldclock', 'tide'),
    'focus_sleep': ('focus', 'sleep'),
}

PLUGIN_SPECS = (
    # Group 1: background systemd services (stop/disable frees RAM & CPU). est_mb: what switching it off saves
    # (measured 2026-12-23, r109). on_demand: it only runs while somebody uses it, so switching it off saves nothing.
    {
        'id': 'tutor',
        'kind': 'service',
        'group': 'services',
        'name': '拍照讲题',
        'desc': '拍题后大屏一步步讲，还有伴写和错题本',
        'scope': 'system',
        'units': ('thinksmart-tutor.socket', 'thinksmart-tutor.service'),
        'est_mb': 0,
        'on_demand': '用到才启动，平时不占内存',
        'default': True,
        'mcp_tools': ('self.tutor.explain', 'self.tutor.dictation'),
        'nav_pages': ('tutor',),
        'home_tile': 'tutor',
        'admin_view': 'tutor',
        'port': 8096,
    },
    {
        'id': 'monitor',
        'kind': 'service',
        'group': 'services',
        'name': '服务器监控',
        'desc': '在大屏上看哪吒服务器与 Uptime Kuma 服务监控',
        'scope': 'system',
        'units': ('thinksmart-monitor.service',),
        'est_mb': 29,
        'default': True,
        'mcp_tools': ('self.server.status',),
        'nav_pages': ('server',),
        'home_tile': 'server',
        'admin_view': '',
        'port': 8092,
    },
    {
        'id': 'study',
        'kind': 'service',
        'group': 'services',
        'name': '学习陪伴',
        'desc': '用摄像头看坐姿和专注，提醒孩子',
        'scope': 'system',
        'units': ('thinksmart-study.service',),
        'est_mb': 28,
        'default': True,
        'mcp_tools': ('self.study.summary',),
        'nav_pages': (),
        'home_tile': '',
        'admin_view': 'study',
        'port': 8093,
    },
    {
        'id': 'mihomo',
        'kind': 'service',
        'group': 'services',
        'name': '网络代理',
        'desc': '访问国外网站用的 Clash',
        'warn': '小智的大模型或搜索要走代理时，别关',
        'scope': 'system',
        'units': ('mihomo.service',),
        'est_mb': 34,
        'default': True,
        'mcp_tools': (),
        'nav_pages': (),
        'home_tile': '',
        'admin_view': '',
        'port': 7890,
    },
    {
        'id': 'muse',
        'kind': 'service',
        'group': 'services',
        'name': 'Muse 云电脑',
        'desc': 'Meta 的云端助手，有自己的唤醒词',
        'scope': 'system',
        'units': ('musegadget.service',),
        'est_mb': 24,
        'default': False,
        'mcp_tools': (),
        'nav_pages': ('muse',),
        'home_tile': 'muse',
        'admin_view': '',
        'port': 0,
    },
    {
        'id': 'remote_mic',
        'kind': 'feature',
        'group': 'accessories',
        'name': '无线麦',
        'desc': '蓝牙语音遥控器，按住说话',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': False,
        'mcp_tools': (),
        'nav_pages': (),
        'home_tile': '',
        'admin_view': 'remote-mic',
        'port': 0,
    },
    {
        'id': 'market',
        'kind': 'feature',
        'group': 'family',
        'name': '金融行情',
        'desc': '自选行情、走势图和行情屏保，打开时才取数',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': False,
        'mcp_tools': (),
        'nav_pages': ('market',),
        'home_tile': 'market',
        'admin_view': 'market',
        'port': 0,
    },
    # Group 2: toolbox (5 features)
    {
        'id': 'calc',
        'kind': 'feature',
        'group': 'toolbox',
        'name': '计算器',
        'desc': '分数、根式，带计算记录',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': (),
        'nav_pages': ('calculator',),
        'home_tile': '',
        'admin_view': '',
        'port': 0,
    },
    {
        'id': 'dict',
        'kind': 'feature',
        'group': 'toolbox',
        'name': '英语词典',
        'desc': '查单词、生词本、48 个音标点读',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': (),
        'nav_pages': ('dictionary',),
        'home_tile': '',
        'admin_view': '',
        'port': 0,
    },
    {
        'id': 'schedule',
        'kind': 'feature',
        'group': 'toolbox',
        'name': '课程表',
        'desc': '每个孩子一张周课表',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': ('self.home.schedule',),
        'nav_pages': ('schedule',),
        'home_tile': '',
        'admin_view': '',
        'port': 0,
    },
    {
        'id': 'fx',
        'kind': 'feature',
        'group': 'toolbox',
        'name': '汇率',
        'desc': '31 种货币互相换算',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': (),
        'nav_pages': ('fx',),
        'home_tile': '',
        'admin_view': '',
        'port': 0,
    },
    {
        'id': 'worldclock',
        'kind': 'feature',
        'group': 'toolbox',
        'name': '世界时钟',
        'desc': '几个城市的时间、天气和时差',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': (),
        'nav_pages': ('worldclock',),
        'home_tile': '',
        'admin_view': '',
        'port': 0,
    },
    {
        'id': 'tide',
        'kind': 'feature',
        'group': 'toolbox',
        'name': '潮汐',
        'desc': '沿海城市的涨潮落潮时间',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': False,
        'mcp_tools': (),
        'nav_pages': ('tide',),
        'home_tile': '',
        'admin_view': '',
        'port': 0,
    },
    # Group 3: focus_sleep (2 features)
    {
        'id': 'focus',
        'kind': 'feature',
        'group': 'focus_sleep',
        'name': '专注计时',
        'desc': '番茄钟和秒表',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': ('self.study.focus', 'self.home.timer'),
        'nav_pages': ('timer',),
        'home_tile': '',
        'admin_view': '',
        'port': 0,
    },
    {
        'id': 'sleep',
        'kind': 'feature',
        'group': 'focus_sleep',
        'name': '助眠',
        'desc': '自然声、白噪音，早上轻轻叫醒',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': (),
        'nav_pages': ('sleep',),
        'home_tile': '',
        'admin_view': '',
        'port': 0,
    },
    # Group 4: family life & communication (4 toggleable features)
    {
        'id': 'alarms',
        'kind': 'feature',
        'group': 'family',
        'name': '闹钟',
        'desc': '起床闹钟，能跟着工作日响',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': (
            'self.alarm.create',
            'self.alarm.list',
            'self.alarm.cancel',
            'self.alarm.snooze',
            'self.alarm.set_volume',
            'self.alarm.get_volume',
        ),
        'nav_pages': ('alarms',),
        'home_tile': '',
        'admin_view': '',
        'port': 0,
    },
    {
        'id': 'checkins',
        'kind': 'feature',
        'group': 'family',
        'name': '吃药提醒',
        'desc': '到点响铃，吃了打勾',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': ('self.home.checkin',),
        'nav_pages': ('checkins',),
        'home_tile': '',
        'admin_view': '',
        'port': 0,
    },
    {
        'id': 'countdown',
        'kind': 'feature',
        'group': 'family',
        'name': '倒数日',
        'desc': '考试、生日和纪念日',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': ('self.home.countdown',),
        'nav_pages': ('countdown',),
        'home_tile': '',
        'admin_view': 'cd',
        'port': 0,
    },
    {
        'id': 'intercom',
        'kind': 'feature',
        'group': 'family',
        'name': '可视对讲',
        'desc': '用手机看家里、和家里说话',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': (),
        'nav_pages': (),
        'home_tile': '',
        'admin_view': 'call',
        'port': 18091,
    },
    {
        'id': 'photos',
        'kind': 'feature',
        'group': 'family',
        'name': '电子相框',
        'desc': '大屏轮播照片，也能当屏保',
        'scope': 'feature',
        'units': (),
        'est_mb': 0,
        'default': True,
        'mcp_tools': ('self.home.photos',),
        'nav_pages': ('photos',),
        'home_tile': 'photos',
        'admin_view': 'photos',
        'port': 0,
    },
)

PLUGIN_BY_ID = {spec['id']: spec for spec in PLUGIN_SPECS}
DEFAULT_FLAGS = {spec['id']: bool(spec.get('default', True)) for spec in PLUGIN_SPECS}

PLUGIN_PRESETS = ()
PRESET_BY_ID: dict[str, dict] = {}

_NAV_PAGE_TO_PLUGIN = {'tools': 'toolbox'}
for _spec in PLUGIN_SPECS:
    for _pg in _spec.get('nav_pages', ()):
        _NAV_PAGE_TO_PLUGIN[_pg] = _spec['id']

_CACHE: dict[str, object] = {'path': '', 'sig': None, 'flags': None}


def plugins_file_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    return Path(os.environ.get(PLUGINS_FILE_ENV, DEFAULT_PLUGINS_FILE))


def plugin_ctl_sock_path() -> str:
    return os.environ.get(PLUGIN_CTL_SOCK_ENV, DEFAULT_PLUGIN_CTL_SOCK)


def load_plugin_flags(path: str | Path | None = None) -> dict[str, bool]:
    """Read raw plugin switches from disk (mtime-cached), failing open on missing/corrupt files."""
    p = plugins_file_path(path)
    p_str = str(p)
    try:
        st = p.stat()
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        _CACHE.update({'path': p_str, 'sig': None, 'flags': dict(DEFAULT_FLAGS)})
        return dict(DEFAULT_FLAGS)

    if _CACHE.get('path') == p_str and _CACHE.get('sig') == sig and isinstance(_CACHE.get('flags'), dict):
        return dict(_CACHE['flags'])

    flags = dict(DEFAULT_FLAGS)
    try:
        raw = json.loads(p.read_text(encoding='utf-8'))
        src = raw.get('plugins') if isinstance(raw, dict) and isinstance(raw.get('plugins'), dict) else raw
        if isinstance(src, dict):
            # Migrate v1 aggregate keys before reading explicit leaf flags
            if isinstance(src.get('toolbox'), bool) and not any(k in src for k in GROUP_ALIASES['toolbox']):
                tb_val = bool(src['toolbox'])
                for child in GROUP_ALIASES['toolbox']:
                    flags[child] = DEFAULT_FLAGS[child] if tb_val else False
            if isinstance(src.get('focus_sleep'), bool) and not any(k in src for k in ('focus', 'sleep')):
                fs_val = bool(src['focus_sleep'])
                for child in GROUP_ALIASES['focus_sleep']:
                    flags[child] = fs_val
            for k in DEFAULT_FLAGS:
                if k in src and isinstance(src[k], bool):
                    flags[k] = src[k]
    except Exception:
        flags = dict(DEFAULT_FLAGS)

    _CACHE.update({'path': p_str, 'sig': sig, 'flags': flags})
    return dict(flags)


def effective_flags(flags: dict[str, bool] | None = None, path: str | Path | None = None) -> dict[str, bool]:
    """Return effective plugin flags with parent cascades and group summary keys."""
    base = dict(DEFAULT_FLAGS)
    src = load_plugin_flags(path) if flags is None else flags
    if isinstance(src, dict):
        if isinstance(src.get('toolbox'), bool) and not any(k in src for k in GROUP_ALIASES['toolbox']):
            tb_val = bool(src['toolbox'])
            for child in GROUP_ALIASES['toolbox']:
                base[child] = DEFAULT_FLAGS[child] if tb_val else False
        if isinstance(src.get('focus_sleep'), bool) and not any(k in src for k in ('focus', 'sleep')):
            for child in GROUP_ALIASES['focus_sleep']:
                base[child] = bool(src['focus_sleep'])
        for k in DEFAULT_FLAGS:
            if k in src and isinstance(src[k], bool):
                base[k] = src[k]
    for spec in PLUGIN_SPECS:
        parent = spec.get('parent')
        if parent and not base.get(parent, True):
            base[spec['id']] = False
    for alias, children in GROUP_ALIASES.items():
        base[alias] = any(base.get(child, True) for child in children)
    return base


def expand_plugin_updates(plg: object) -> tuple[dict[str, bool] | None, str | None]:
    """Validate and expand a partial plugin dict (including group aliases like toolbox/focus_sleep)."""
    if not isinstance(plg, dict) or not plg:
        return None, '缺少 plugins 开关字典'
    for k, v in plg.items():
        if k not in PLUGIN_BY_ID and k not in GROUP_ALIASES:
            return None, f'不支持或禁止修改的插件: {k}'
        if not isinstance(v, bool):
            return None, f'插件 {k} 的开关值必须是布尔型'
    out: dict[str, bool] = {}
    for k, v in plg.items():
        if k in GROUP_ALIASES:
            for child in GROUP_ALIASES[k]:
                out[child] = v
    for k, v in plg.items():
        if k in PLUGIN_BY_ID:
            out[k] = v
    return out, None


def is_plugin_enabled(plugin_id: str, path: str | Path | None = None) -> bool:
    if plugin_id not in PLUGIN_BY_ID and plugin_id not in GROUP_ALIASES:
        return True
    return bool(effective_flags(path=path).get(plugin_id, True))


def disabled_mcp_tools(flags: dict[str, bool] | None = None, path: str | Path | None = None) -> set[str]:
    eff = effective_flags(flags=flags, path=path)
    out: set[str] = set()
    for spec in PLUGIN_SPECS:
        if not eff.get(spec['id'], True):
            out.update(spec.get('mcp_tools', ()))
    return out


_NAV_PAGE_ALIASES = {
    'servers': 'server', 'monitor': 'server', '服务器': 'server', '服务器监控': 'server', '监控': 'server',
    'blackboard': 'tutor', '讲题': 'tutor', 'ai讲题': 'tutor', '黑板': 'tutor',
    'muse': 'muse', '缪斯': 'muse', '云电脑': 'muse', 'muse云电脑': 'muse',
    'toolbox': 'tools', '工具': 'tools', '工具箱': 'tools', '学习工具': 'tools', '学习工具箱': 'tools',
    'calc': 'calculator', '计算器': 'calculator', '科学计算器': 'calculator', '算草': 'calculator',
    'dict': 'dictionary', '词典': 'dictionary', '英语词典': 'dictionary', '查单词': 'dictionary',
    'sched': 'schedule', 'timetable': 'schedule', '课表': 'schedule', '课程表': 'schedule',
    'currency': 'fx', 'exchange': 'fx', '汇率': 'fx', '汇率换算': 'fx',
    'wc': 'worldclock', 'world_clock': 'worldclock', 'world-clock': 'worldclock', 'timezone': 'worldclock',
    '世界时钟': 'worldclock', '世界时间': 'worldclock', '全球时间': 'worldclock', '全球时钟': 'worldclock',
    '时区': 'worldclock', '时区换算': 'worldclock', '查时差': 'worldclock', '时差': 'worldclock',
    'tides': 'tide', '潮汐': 'tide', '潮汐预报': 'tide', '潮水': 'tide', '赶海': 'tide', '涨潮': 'tide', '退潮': 'tide', '海钓': 'tide',
    'focus': 'timer', '计时': 'timer', '计时器': 'timer', '专注': 'timer', '番茄钟': 'timer',
    '睡眠': 'sleep', '助眠': 'sleep',
    'alarm': 'alarms', '闹钟': 'alarms',
    'checkin': 'checkins', '吃药提醒': 'checkins', '用药提醒': 'checkins', '吃药打卡': 'checkins',
    'countdowns': 'countdown', '倒数日': 'countdown',
    'photo': 'photos', 'gallery': 'photos', 'photoframe': 'photos',
    '相框': 'photos', '电子相框': 'photos', '相册': 'photos', '家庭相册': 'photos',
    'markets': 'market', 'stock': 'market', 'stocks': 'market', 'finance': 'market', 'quote': 'market', 'quotes': 'market',
    '行情': 'market', '金融行情': 'market', '行情看板': 'market', '股票': 'market', '股市': 'market', '大盘': 'market', '自选股': 'market',
}


def plugin_for_nav_page(page: str) -> str | None:
    raw = str(page or '').strip().lower()
    if not raw:
        return None
    canon = _NAV_PAGE_ALIASES.get(raw, raw)
    pid = _NAV_PAGE_TO_PLUGIN.get(canon)
    if pid:
        return pid
    for kw, mapped in (
        ('服务器', 'server'), ('讲题', 'tutor'), ('缪斯', 'muse'), ('云电脑', 'muse'), ('计算器', 'calculator'),
        ('词典', 'dictionary'), ('单词', 'dictionary'), ('音标', 'dictionary'),
        ('课表', 'schedule'), ('课程表', 'schedule'), ('汇率', 'fx'),
        ('世界时钟', 'worldclock'), ('世界时间', 'worldclock'), ('全球时间', 'worldclock'), ('全球时钟', 'worldclock'), ('时区', 'worldclock'), ('时差', 'worldclock'),
        ('潮汐', 'tide'), ('潮水', 'tide'), ('赶海', 'tide'), ('涨潮', 'tide'), ('退潮', 'tide'), ('海钓', 'tide'),
        ('计时', 'timer'), ('专注', 'timer'), ('睡眠', 'sleep'), ('助眠', 'sleep'),
        ('闹钟', 'alarms'), ('吃药', 'checkins'), ('打卡', 'checkins'), ('倒数日', 'countdown'),
        ('相框', 'photos'), ('相册', 'photos'), ('照片', 'photos'),
        ('行情', 'market'), ('股票', 'market'), ('股市', 'market'), ('大盘', 'market'), ('期货', 'market'), ('自选股', 'market'),
        ('工具箱', 'tools'),
    ):
        if kw in raw:
            return _NAV_PAGE_TO_PLUGIN.get(mapped)
    return None


def build_local_status(flags: dict[str, bool] | None = None, path: str | Path | None = None) -> dict:
    """Fallback read-only status payload when the root socket is unavailable."""
    raw_flags = load_plugin_flags(path) if flags is None else effective_flags(flags=flags, path=path)
    # Keep only leaf IDs in raw_flags
    raw_leaf = {spec['id']: bool(raw_flags.get(spec['id'], True)) for spec in PLUGIN_SPECS}
    eff = effective_flags(flags=raw_leaf, path=path)
    saved_est_mb = 0.0
    items = []
    for spec in PLUGIN_SPECS:
        pid = spec['id']
        en = bool(raw_leaf.get(pid, True))
        eff_en = bool(eff.get(pid, True))
        if spec['kind'] == 'service' and not en:
            saved_est_mb += float(spec.get('est_mb') or 0)
        items.append({
            'id': pid,
            'kind': spec['kind'],
            'group': spec['group'],
            'name': spec['name'],
            'desc': spec['desc'],
            'warn': spec.get('warn', ''),
            'parent': spec.get('parent', ''),
            'scope': spec['scope'],
            'units': list(spec['units']),
            'est_mb': spec['est_mb'],
            'on_demand': spec.get('on_demand', ''),
            'enabled': en,
            'effective': eff_en,
            'installed': True if spec['kind'] != 'service' else None,
            'active': None,
            'unit_enabled': None,
            'pss_mb': None,
            'mcp_tools': list(spec['mcp_tools']),
            'home_tile': spec.get('home_tile', ''),
            'admin_view': spec.get('admin_view', ''),
        })
    return {
        'ok': True,
        'live': False,
        'config_exists': plugins_file_path(path).is_file(),
        'flags': eff,
        'raw_flags': raw_leaf,
        'groups': [dict(g) for g in PLUGIN_GROUPS],
        'plugins': items,
        'presets': [{'id': p['id'], 'name': p['name'], 'desc': p['desc'], 'plugins': dict(p['plugins'])} for p in PLUGIN_PRESETS],
        'core': [dict(c) for c in CORE_LOCKED],
        'active_service_mb': None,
        'saved_est_mb': round(saved_est_mb, 1),
    }


def _resolve_ctl_script() -> str | None:
    env_p = os.environ.get('THINKSMART_PLUGIN_CTL_SCRIPT', '').strip()
    if env_p and Path(env_p).is_file():
        return env_p
    local_alt = Path(__file__).resolve().parent.parent / 'sbin' / 'thinksmart-plugin-ctl'
    if local_alt.is_file():
        return str(local_alt)
    if Path(PLUGIN_CTL_SCRIPT).is_file():
        return PLUGIN_CTL_SCRIPT
    return None


def _run_direct_ctl_sync(payload: dict) -> dict:
    script = _resolve_ctl_script()
    if not script:
        return build_local_status()
    action = str(payload.get('action') or 'status').strip()
    args = [sys.executable, '-B', script]
    if action == 'status':
        args.append('status')
    elif action == 'apply':
        args.append('apply')
    elif action == 'preset':
        args.extend(['preset', str(payload.get('preset') or '')])
    elif action == 'set':
        plg = payload.get('plugins')
        if not isinstance(plg, dict) or not plg:
            return {'ok': False, 'error': '需要 plugins 字典'}
        args.append('set')
        for k, v in plg.items():
            args.append(f"{k}={'on' if v else 'off'}")
    else:
        return {'ok': False, 'error': f'不支持的动作: {action}'}
    r = subprocess.run(args, capture_output=True, text=True, timeout=35)
    out = (r.stdout or '').strip().splitlines()
    if out:
        with contextlib.suppress(Exception):
            parsed = json.loads(out[-1])
            if isinstance(parsed, dict):
                return parsed
    return {'ok': False, 'error': (r.stderr or 'plugin-ctl 执行失败')[:160]}


async def call_plugin_ctl_async(payload: dict, timeout: float = 35.0) -> dict:
    """Send one bounded JSON command to thinksmart-plugin-ctl root socket (or direct mode in tests)."""
    import asyncio
    if os.environ.get('THINKSMART_PLUGIN_CTL_DIRECT') == '1':
        return await asyncio.get_running_loop().run_in_executor(None, _run_direct_ctl_sync, payload)

    sock_path = plugin_ctl_sock_path()
    action = str(payload.get('action') or 'status').strip()
    if sock_path and os.path.exists(sock_path):
        try:
            rd, wr = await asyncio.wait_for(asyncio.open_unix_connection(sock_path), timeout=2.5)
            try:
                msg = (json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
                wr.write(msg)
                await wr.drain()
                with contextlib.suppress(OSError):
                    wr.write_eof()
                buf = bytearray()
                while len(buf) < 65536:
                    ch = await asyncio.wait_for(rd.read(8192), timeout=timeout)
                    if not ch:
                        break
                    buf.extend(ch[:65536 - len(buf)])
                if buf:
                    parsed = json.loads(buf.decode('utf-8', errors='replace').strip().splitlines()[-1])
                    if isinstance(parsed, dict):
                        return parsed
            finally:
                with contextlib.suppress(OSError):
                    wr.close()
        except Exception as exc:
            if action == 'status':
                st = build_local_status()
                st['ctl_warning'] = f'root_sock_err:{type(exc).__name__}'
                return st
            return {'ok': False, 'error': f'无法连接插件控制服务: {type(exc).__name__}'}

    if action == 'status':
        return build_local_status()
    return {'ok': False, 'error': '插件控制 Socket 尚未启动（请检查 thinksmart-plugin-ctl.socket）'}
