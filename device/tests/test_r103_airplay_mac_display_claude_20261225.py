#!/opt/thinksmart-addons/venv/bin/python
"""AirPlay 投屏分辨率 r103（Claude 2026-12-25）：Mac 扩展显示器按 1280x800 铺满，iPhone/iPad 保持 1280x1280。

UxPlay 的 -s 会作为 /info 里 displays[0] 的宽高报给发送端，macOS 据此建 AirPlay 虚拟屏。
以前写死 1280x1280，Mac 的「显示器」里只有 1:1 的方形桌面（扩展时居中 800x800、左右各 240px 黑边）。
现在按 uxplay 连接日志里的机型切换：Mac 用 1280x800@60（与 1280x800 面板 1:1 像素），
iPhone/iPad 保持 1280x1280@60（UxPlay 文档：height 才控制 iOS 码流高度，竖屏实测 592x1280）。
只在真正开始投屏时切换，纯 AirPlay 音频不打断；记录和 h265 共用 state 文件，互不覆盖。

Nothing here touches systemd or a real device; every call is faked.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
_CAND_BIN = REPO_ROOT / 'device' / 'system' / 'bin'
IS_REPO = _CAND_BIN.is_dir()
SYS_BIN = _CAND_BIN if IS_REPO else Path('/usr/local/bin')
WRAPPER = SYS_BIN / 'thinksmart-airplay.py'


def _load_wrapper():
    loader = importlib.machinery.SourceFileLoader('ts_airplay_r103', str(WRAPPER))
    spec = importlib.util.spec_from_loader('ts_airplay_r103', loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestAirPlayMacDisplay(unittest.TestCase):
    def setUp(self):
        self.ap = _load_wrapper()
        self.ap.get_deterministic_mac = lambda: '02:00:00:00:00:01'
        self.ap.get_airplay_name = lambda: 'ThinkSmart'
        self.ap._client_runtime = None
        self.td = tempfile.TemporaryDirectory()
        self.ap.AIRPLAY_STATE_PATH = Path(self.td.name) / 'state' / 'thinksmart-airplay.json'
        self.ap.CLIENT_CFG_PATH = str(Path(self.td.name) / 'config.json')

    def tearDown(self):
        self.ap._client_runtime = None
        self.td.cleanup()

    def _cmd(self, h265=False, **kw):
        with mock.patch.object(self.ap, 'uxplay_supported_options', return_value=None):
            return self.ap.build_cmd(h265, **kw)

    def test_client_kind_from_uxplay_connection_line(self):
        self.assertEqual(self.ap.client_kind('connection request from MoreCrazy Air M4 (Mac16,13) with deviceID = DE:A3:35:6E:BB:06'), 'mac')
        self.assertEqual(self.ap.client_kind('connection request from mac mini (Macmini9,1) with deviceID = 11:22:33:44:55:66'), 'mac')
        self.assertEqual(self.ap.client_kind('connection request from 米多 iPhone (iPhone15,2) with deviceID = AA:BB:CC:DD:EE:FF'), 'ios')
        self.assertEqual(self.ap.client_kind('connection request from iPad (iPad13,8) with deviceID = AA:BB:CC:DD:EE:00'), 'ios')
        self.assertIsNone(self.ap.client_kind('connection request from Apple TV (AppleTV11,1) with deviceID = AA:BB:CC:DD:EE:01'))
        self.assertIsNone(self.ap.client_kind('Client identified as User-Agent: AirPlay/870.14.25'))
        self.assertIsNone(self.ap.client_kind('raop_rtp_mirror starting mirroring'))

    def test_build_cmd_resolution_per_client(self):
        cmd = self._cmd(False, mac_client=True)
        self.assertEqual(cmd[cmd.index('-s') + 1], '1280x800@60')
        # -s keeps its place after -m <mac>
        self.assertLess(cmd.index('-m'), cmd.index('-s'))
        cmd = self._cmd(False, mac_client=False)
        self.assertEqual(cmd[cmd.index('-s') + 1], '1280x1280@60')
        # no saved client yet: keep the old iPhone-friendly square
        cmd = self._cmd(False)
        self.assertEqual(cmd[cmd.index('-s') + 1], '1280x1280@60')

    def test_mac_mode_is_remembered_and_config_wins(self):
        self.assertFalse(self.ap.mac_mode())
        self.assertTrue(self.ap.remember_client('mac'))
        self.assertTrue(self.ap.mac_mode())
        cmd = self._cmd(False)
        self.assertEqual(cmd[cmd.index('-s') + 1], '1280x800@60')
        self.assertTrue(self.ap.remember_client('ios'))
        self.assertFalse(self.ap.mac_mode())
        cmd = self._cmd(False)
        self.assertEqual(cmd[cmd.index('-s') + 1], '1280x1280@60')
        Path(self.ap.CLIENT_CFG_PATH).write_text(json.dumps({'airplay_client': 'mac'}), encoding='utf-8')
        self.assertTrue(self.ap.mac_mode())
        Path(self.ap.CLIENT_CFG_PATH).write_text(json.dumps({'airplay_client': 'ios'}), encoding='utf-8')
        self.ap.AIRPLAY_STATE_PATH.unlink()
        self.assertFalse(self.ap.mac_mode())

    def test_h265_and_client_share_state_without_clobbering(self):
        self.assertTrue(self.ap.remember_client('mac'))
        self.assertTrue(self.ap.remember_h265())
        st = json.loads(self.ap.AIRPLAY_STATE_PATH.read_text(encoding='utf-8'))
        self.assertEqual(st.get('client'), 'mac')
        self.assertIs(st.get('h265'), True)
        self.assertTrue(self.ap.mac_mode())
        self.assertTrue(self.ap.h265_mode())
        self.ap.AIRPLAY_STATE_PATH.unlink()
        self.assertFalse(self.ap.h265_mode())

    def test_reader_loop_switches_only_when_mirroring_starts(self):
        src = WRAPPER.read_text(encoding='utf-8')
        main_src = src[src.index('def main() -> int:'):]
        self.assertIn('mac_on = MAC_RESOLUTION in cmd', main_src)
        self.assertIn('pending_kind = kind', main_src)
        self.assertIn('(pending_kind == "mac") != mac_on', main_src)
        self.assertIn('remember_client(pending_kind)', main_src)
        # The switch sits inside the mirroring-start branch, not on the connection line,
        # so audio-only AirPlay never restarts uxplay.
        conn_at = main_src.index('pending_kind = kind')
        mirror_at = main_src.index('"raop_rtp_mirror starting mirroring" in line')
        switch_at = main_src.index('remember_client(pending_kind)')
        self.assertLess(conn_at, switch_at)
        self.assertLess(mirror_at, switch_at)


if __name__ == '__main__':
    unittest.main()
