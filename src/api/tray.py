# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""Windows 通知区域。所有操作均在 WinForms UI 线程执行。"""

from __future__ import annotations

from src.version import APP_DISPLAY_NAME


class WindowTray:
    def __init__(self):
        self.icon = None
        self.menu = None

    def hide(self, form, request_exit):
        from System.Windows.Forms import ContextMenuStrip, FormWindowState, MouseButtons, NotifyIcon

        def restore(*_):
            form.Show()
            if form.WindowState == FormWindowState.Minimized:
                form.WindowState = FormWindowState.Normal
            form.Activate()
            self.dispose()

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
                self.icon.Icon = form.Icon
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
            self.icon.Visible = False
            self.icon.Dispose()
            self.icon = None
        if self.menu is not None:
            self.menu.Dispose()
            self.menu = None
