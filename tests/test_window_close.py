# SPDX-License-Identifier: LicenseRef-MITNC-1.1
import tempfile
import unittest
from unittest.mock import Mock, patch

from src.api.bridge import AppBridge
from src.core.runner import FFmpegRunner


class CloseTests(unittest.TestCase):
    def setUp(self):
        with patch("src.api.bridge.consume_startup_update_notice"):
            self.bridge = AppBridge()
        self.window = Mock()
        self.bridge.attach_window(self.window)
        self.bridge._emit = Mock()
        self.prefs = {"close_action": "ask"}
        self.bridge._load_preferences = lambda: dict(self.prefs)
        self.bridge.save_preferences = lambda p: (self.prefs.update(p), {"ok": True, "preferences": dict(self.prefs)})[1]

    def test_close_and_tray_do_not_abort(self):
        bridge = self.bridge
        bridge._queue_running = True
        bridge.window_close()
        self.assertTrue(bridge._emit.call_args.args[1]["running"])
        bridge._tray.hide = Mock(return_value=True)
        bridge._run_on_native_ui = lambda fn: fn(self.window.native)
        self.assertTrue(bridge.window_to_tray()["ok"])
        self.assertFalse(bridge._abort_requested)
        self.window.destroy.assert_not_called()

    def test_remembered_tray_closes_directly_without_dialog(self):
        bridge = self.bridge
        bridge.save_close_action("tray")
        bridge._tray.hide = Mock(return_value=True)
        bridge._run_on_native_ui = lambda fn: fn(self.window.native)
        self.assertTrue(bridge.window_close()["ok"])
        bridge._emit.assert_not_called()
        bridge._tray.hide.assert_called_once()
        self.window.destroy.assert_not_called()

    def test_remembered_tray_fallback_when_tray_creation_fails(self):
        bridge = self.bridge
        bridge.save_close_action("tray")
        bridge._tray.hide = Mock(return_value=False)
        bridge._run_on_native_ui = lambda fn: fn(self.window.native)
        res = bridge.window_close()
        self.assertTrue(res["ok"])
        self.assertEqual(bridge._emit.call_args.args[0], "close_requested")
        self.assertIn("无法创建托盘图标", bridge._emit.call_args.args[1]["error"])

    def test_remembered_exit_direct_when_idle_warns_when_running(self):
        bridge = self.bridge
        bridge.save_close_action("exit")
        bridge._queue_running = True
        bridge.window_close()
        self.window.destroy.assert_not_called()
        self.assertEqual(bridge._emit.call_args.args[0], "close_requested")
        self.assertTrue(bridge._emit.call_args.args[1]["running"])

        bridge._queue_running = False
        self.assertTrue(bridge.window_close()["ok"])
        self.window.destroy.assert_called_once()

    def test_tray_exit_while_running_shows_warning_even_if_tray_remembered(self):
        bridge = self.bridge
        bridge.save_close_action("tray")
        bridge._queue_running = True
        bridge._tray.hide = Mock(return_value=True)
        bridge.window_exit(False)
        bridge._tray.hide.assert_not_called()
        self.window.destroy.assert_not_called()
        self.assertEqual(bridge._emit.call_args.args[0], "close_requested")
        self.assertTrue(bridge._emit.call_args.args[1]["running"])

    def test_recheck_queue_before_exit(self):
        bridge = self.bridge
        bridge.window_close()
        bridge._queue_running = True
        bridge.window_exit(False)
        self.window.destroy.assert_not_called()
        self.assertTrue(bridge._emit.call_args.args[1]["running"])
        self.assertFalse(bridge._abort_requested)
        self.assertTrue(bridge.window_exit(True)["ok"])
        self.assertTrue(bridge._abort_requested)
        self.assertTrue(bridge._on_closing())
        self.window.destroy.assert_called_once()

    def test_idle_exit(self):
        self.assertTrue(self.bridge.window_exit()["ok"])
        self.window.destroy.assert_called_once()

    def test_shutdown_blocks_late_encoder(self):
        runner = FFmpegRunner()
        runner.cancel_all(shutdown=True)
        with tempfile.TemporaryDirectory() as td, patch("src.core.runner.subprocess.Popen") as start:
            result = runner.run(["ffmpeg"], 10, td + "/test.mp4")
            self.assertTrue(result.cancelled)
            start.assert_not_called()
