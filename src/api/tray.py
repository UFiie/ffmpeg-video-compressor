# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""Windows 通知区域。所有操作均在 WinForms UI 线程执行。"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

from src.version import APP_DISPLAY_NAME


def _resolve_tray_icon_path() -> Path | None:
    """定位针对小尺寸优化的系统托盘图标（兼容源码运行与 PyInstaller --onedir）。"""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "src" / "ui" / "tray_icon.ico")
            candidates.append(Path(meipass) / "src" / "ui" / "app_icon.ico")
        exe_internal = Path(sys.executable).resolve().parent / "_internal" / "src" / "ui"
        candidates.append(exe_internal / "tray_icon.ico")
        candidates.append(exe_internal / "app_icon.ico")
    else:
        ui_dir = Path(__file__).resolve().parents[1] / "ui"
        candidates.append(ui_dir / "tray_icon.ico")
        candidates.append(ui_dir / "app_icon.ico")
    for path in candidates:
        if path.is_file():
            return path
    return None


def _bring_form_to_front(form) -> None:
    """在 WinForms UI 线程安全恢复并置顶窗口（兼容托盘隐藏、任务栏最小化与后台遮挡）。"""
    from System.Windows.Forms import FormWindowState

    form.Show()
    if form.WindowState == FormWindowState.Minimized:
        form.WindowState = FormWindowState.Normal

    if os.name == "nt":
        try:
            from ctypes import wintypes

            hwnd = int(form.Handle.ToInt64())
            if hwnd:
                user32 = ctypes.windll.user32
                SW_RESTORE = 9
                user32.IsIconic.argtypes = [wintypes.HWND]
                user32.IsIconic.restype = wintypes.BOOL
                user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
                user32.ShowWindow.restype = wintypes.BOOL
                user32.BringWindowToTop.argtypes = [wintypes.HWND]
                user32.BringWindowToTop.restype = wintypes.BOOL
                user32.SetForegroundWindow.argtypes = [wintypes.HWND]
                user32.SetForegroundWindow.restype = wintypes.BOOL
                user32.GetForegroundWindow.argtypes = []
                user32.GetForegroundWindow.restype = wintypes.HWND

                h = wintypes.HWND(hwnd)
                if user32.IsIconic(h):
                    user32.ShowWindow(h, SW_RESTORE)
                user32.BringWindowToTop(h)
                user32.SetForegroundWindow(h)
                if user32.GetForegroundWindow() != hwnd and not getattr(form, "TopMost", False):
                    form.TopMost = True
                    form.TopMost = False
        except Exception:
            pass

    form.Activate()


class WindowTray:
    def __init__(self):
        self.icon = None
        self.menu = None
        self._custom_icon = None

    def _load_tray_icon(self, fallback_icon):
        tray_path = _resolve_tray_icon_path()
        if tray_path is not None:
            try:
                from System.Drawing import Icon as DrawingIcon
                from System.Windows.Forms import SystemInformation

                loaded = DrawingIcon(str(tray_path), SystemInformation.SmallIconSize)
                self._custom_icon = loaded
                return loaded
            except Exception:
                self._custom_icon = None
        return fallback_icon

    def restore(self, form) -> bool:
        """恢复并激活主窗口，同时销毁托盘图标（幂等）。"""
        _bring_form_to_front(form)
        self.dispose()
        return True

    def hide(self, form, request_exit):
        from System.Windows.Forms import ContextMenuStrip, MouseButtons, NotifyIcon

        def restore(*_):
            self.restore(form)

        def click(sender, event):
            if event.Button == MouseButtons.Left:
                restore()

        def exit_app(*_):
            restore()
            request_exit()

        try:
            if self.icon is None:
                self.menu = ContextMenuStrip()
                self.menu.Items.Add("打开主窗口").Click += restore
                self.menu.Items.Add("退出软件").Click += exit_app
                self.icon = NotifyIcon()
                self.icon.Icon = self._load_tray_icon(form.Icon)
                if self.icon.Icon is None:
                    raise RuntimeError("缺少托盘图标")
                self.icon.Text = APP_DISPLAY_NAME
                self.icon.ContextMenuStrip = self.menu
                self.icon.MouseClick += click
                self.icon.Visible = True
            form.Hide()
            return True
        except Exception:
            self.dispose()
            return False

    def dispose(self):
        if self.icon is not None:
            try:
                self.icon.Visible = False
            except Exception:
                pass
            try:
                self.icon.Dispose()
            except Exception:
                pass
            self.icon = None
        if self._custom_icon is not None:
            try:
                self._custom_icon.Dispose()
            except Exception:
                pass
            self._custom_icon = None
        if self.menu is not None:
            try:
                self.menu.Dispose()
            except Exception:
                pass
            self.menu = None
