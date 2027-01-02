# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""程序入口：创建 PyWebView 窗口、绑定原生文件拖放与退出清理。"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

_APP_START_PERF = time.perf_counter()

# 支持直接运行 `py src/main.py` 或 `py -m src.main`
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def _strip_motw_on_frozen_dlls() -> None:
    """打包态下静默清理 _internal/pythonnet 与 _internal/webview DLL 的 Zone.Identifier (MotW) 标记。"""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    base_dirs: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        base_dirs.append(Path(meipass))
    exe_internal = Path(sys.executable).resolve().parent / "_internal"
    if exe_internal.is_dir() and exe_internal not in base_dirs:
        base_dirs.append(exe_internal)

    for base in base_dirs:
        for sub in ("pythonnet", "webview"):
            target_dir = base / sub
            if not target_dir.is_dir():
                continue
            for dll in target_dir.rglob("*.dll"):
                zone_stream = f"{dll}:Zone.Identifier"
                try:
                    if os.path.exists(zone_stream):
                        os.remove(zone_stream)
                except OSError:
                    pass


from src.core import get_project_root
from src.core.config_store import load_config
from src.core.single_instance import SingleInstanceGuard
from src.version import APP_DISPLAY_NAME, APP_TAG


def _read_initial_theme() -> str:
    """启动前预读主题偏好，匹配初始窗口底色以避免启动闪烁。"""
    try:
        data = load_config()
        theme = str((data.get("preferences") or {}).get("theme") or "light").strip().lower()
        if theme in ("light", "dark"):
            return theme
    except Exception:
        pass
    return "light"


def _resolve_ui_index() -> Path:
    """定位前端入口 HTML（兼容源码运行与 PyInstaller --onedir）。"""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidate = Path(meipass) / "src" / "ui" / "index.html"
            if candidate.is_file():
                return candidate
        return get_project_root() / "src" / "ui" / "index.html"
    return Path(__file__).resolve().parent / "ui" / "index.html"


def _resolve_app_icon() -> str | None:
    """定位应用窗口图标（兼容源码运行与 PyInstaller --onedir）。"""
    candidate = _resolve_ui_index().parent / "app_icon.ico"
    return str(candidate) if candidate.is_file() else None


def _set_windows_app_user_model_id() -> None:
    """设置独立 AppUserModelID，避免源码运行时任务栏聚合到 python.exe 并显示旧图标。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("UFiie.Velo.Desktop")
    except Exception:
        pass


def _bind_native_drag_and_drop(window: Any, bridge: Any, dom_event_handler: Any) -> None:
    """绑定 PyWebView 原生 DOM 拖放事件，读取 pywebviewFullPath 避免浏览器内存复制。"""

    def _set_drop_active(active: bool) -> None:
        try:
            window.evaluate_js(
                f"window.__setDropOverlay && window.__setDropOverlay({json.dumps(active)})"
            )
        except Exception:
            pass

    def on_drag_enter(e: dict[str, Any]) -> None:
        _set_drop_active(True)

    def on_drag_over(e: dict[str, Any]) -> None:
        pass

    def on_drag_leave(e: dict[str, Any]) -> None:
        # 仅在离开文档外围时关闭高亮
        if e.get("clientX", 1) <= 0 or e.get("clientY", 1) <= 0:
            _set_drop_active(False)

    def on_drop(e: dict[str, Any]) -> None:
        _set_drop_active(False)
        files = (e.get("dataTransfer") or {}).get("files") or []
        paths = [
            f["pywebviewFullPath"]
            for f in files
            if isinstance(f, dict) and f.get("pywebviewFullPath")
        ]
        if paths:
            bridge.handle_dropped_files(paths)

    doc = window.dom.document
    doc.events.dragenter += dom_event_handler(on_drag_enter, prevent_default=True)
    doc.events.dragover += dom_event_handler(on_drag_over, prevent_default=True)
    doc.events.dragleave += dom_event_handler(on_drag_leave, prevent_default=False)
    doc.events.drop += dom_event_handler(on_drop, prevent_default=True, stop_propagation=True)


def main() -> None:
    guard = SingleInstanceGuard()
    if not guard.acquire():
        guard.signal_existing()
        return

    try:
        _strip_motw_on_frozen_dlls()
        _set_windows_app_user_model_id()

        import webview
        from webview.dom import DOMEventHandler

        from src.api.bridge import AppBridge

        ui_index = _resolve_ui_index()
        if not ui_index.is_file():
            raise FileNotFoundError(f"未找到前端入口文件: {ui_index}")

        use_native_frame = os.environ.get("VC_NATIVE_FRAME", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        frameless_enabled = not use_native_frame
        initial_theme = _read_initial_theme()
        bg_color = "#0d1323" if initial_theme == "dark" else "#dce7ff"

        bridge = AppBridge(app_start_perf=_APP_START_PERF)
        guard.start_listener(bridge.activate_existing_window)

        window = webview.create_window(
            title=f"{APP_DISPLAY_NAME} {APP_TAG} — 硬件加速视频精准压制",
            url=str(ui_index),
            js_api=bridge,
            width=1240,
            height=780,
            min_size=(960, 620),
            resizable=True,
            frameless=frameless_enabled,
            easy_drag=False,
            background_color=bg_color,
            text_select=True,
        )
        assert window is not None
        bridge.attach_window(window, frameless=frameless_enabled, min_size=(960, 620))

        def on_shown() -> None:
            bridge.configure_native_window()
            bridge.flush_pending_activate()

        def on_loaded() -> None:
            _bind_native_drag_and_drop(window, bridge, DOMEventHandler)
            bridge.configure_native_window()

        window.events.shown += on_shown
        window.events.loaded += on_loaded
        window.events.closing += bridge._on_closing
        window.events.closed += bridge._on_closed

        webview.start(debug=False, icon=_resolve_app_icon())
    finally:
        guard.release()


if __name__ == "__main__":
    main()
