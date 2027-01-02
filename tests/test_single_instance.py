# SPDX-License-Identifier: LicenseRef-MITNC-1.1
import os
import threading
import unittest
import uuid
from unittest.mock import Mock, patch

from src.api.bridge import AppBridge
from src.api.tray import WindowTray
from src.core.single_instance import SingleInstanceGuard


class SingleInstanceTests(unittest.TestCase):
    def _unique_names(self):
        token = uuid.uuid4().hex
        return (
            f"Local\\UFiie.Velo.Test.Mutex.{token}",
            f"Local\\UFiie.Velo.Test.Event.{token}",
            f"Local\\UFiie.Velo.Test.Pid.{token}",
        )

    @unittest.skipUnless(os.name == "nt", "Windows named mutex/event test")
    def test_mutex_blocks_second_instance_and_signals_primary(self):
        names = self._unique_names()
        primary = SingleInstanceGuard(*names)
        secondary = SingleInstanceGuard(*names)
        activated = threading.Event()
        try:
            self.assertTrue(primary.acquire())
            self.assertTrue(primary.is_primary)
            primary.start_listener(activated.set)

            self.assertFalse(secondary.acquire())
            self.assertFalse(secondary.is_primary)
            self.assertEqual(secondary._read_existing_pid(), os.getpid())
            self.assertTrue(secondary.signal_existing())
            self.assertTrue(activated.wait(timeout=2.0))
        finally:
            secondary.release()
            primary.release()
            primary.release()  # idempotent

        reacquired = SingleInstanceGuard(*names)
        try:
            self.assertTrue(reacquired.acquire())
        finally:
            reacquired.release()

    def test_bridge_activate_pending_and_exiting(self):
        with patch("src.api.bridge.consume_startup_update_notice"):
            bridge = AppBridge()

        res = bridge.activate_existing_window()
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("pending"))

        window = Mock()
        window.native = Mock(IsDisposed=False, Disposing=False, InvokeRequired=False)
        bridge.attach_window(window)
        bridge._tray.restore = Mock(return_value=True)
        bridge._run_on_native_ui = lambda fn: fn(window.native)

        bridge.flush_pending_activate()
        bridge._tray.restore.assert_called_once_with(window.native)

        bridge._tray.restore.reset_mock()
        bridge._exiting = True
        exiting_res = bridge.activate_existing_window()
        self.assertFalse(exiting_res["ok"])
        self.assertEqual(exiting_res["reason"], "exiting")
        bridge._tray.restore.assert_not_called()

    def test_run_on_native_ui_no_off_thread_fallback_on_invoke_error(self):
        with patch("src.api.bridge.consume_startup_update_notice"):
            bridge = AppBridge()

        window = Mock()
        native = Mock(IsDisposed=False, Disposing=False, InvokeRequired=True)
        native.Invoke.side_effect = RuntimeError("invoke failed")
        window.native = native
        bridge.attach_window(window)

        called = []

        def action(_form):
            called.append(True)
            return True

        fake_system = Mock()
        fake_system.Func = {object: lambda f: f}
        fake_system.Object = object
        with patch.dict("sys.modules", {"System": fake_system}):
            result = bridge._run_on_native_ui(action)

        self.assertIsNone(result)
        self.assertEqual(called, [])

    def test_run_on_native_ui_skips_disposed_form(self):
        with patch("src.api.bridge.consume_startup_update_notice"):
            bridge = AppBridge()

        window = Mock()
        window.native = Mock(IsDisposed=True, Disposing=False)
        bridge.attach_window(window)

        fn = Mock(return_value=True)
        self.assertIsNone(bridge._run_on_native_ui(fn))
        fn.assert_not_called()

    def test_tray_dispose_is_idempotent_and_safe(self):
        tray = WindowTray()
        bad_icon = Mock()
        type(bad_icon).Visible = property(
            fget=lambda self: True,
            fset=lambda self, v: (_ for _ in ()).throw(RuntimeError("already disposed")),
        )
        bad_icon.Dispose.side_effect = RuntimeError("already disposed")
        tray.icon = bad_icon
        tray.menu = Mock()
        tray._custom_icon = Mock()

        tray.dispose()
        self.assertIsNone(tray.icon)
        self.assertIsNone(tray.menu)
        self.assertIsNone(tray._custom_icon)
        tray.dispose()


if __name__ == "__main__":
    unittest.main()
