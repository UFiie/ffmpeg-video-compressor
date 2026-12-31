# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""PyWebView 前后端桥接 API 与队列执行引擎。"""

from __future__ import annotations

import ctypes
import json
import os
import shlex
import socket
import subprocess
import threading
import uuid
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import webview

from src.core import get_subprocess_kwargs, resolve_binary
from src.core.affinity import (
    affinity_supported,
    get_cpu_core_types,
    get_logical_cpus,
    normalize_cpu_affinity,
)
from src.core.app_updater import (
    AppUpdater,
    check_app_update,
    consume_startup_update_notice,
    get_app_info,
    launch_staged_update,
)
from src.core.hardware import detect_hardware, get_config_path
from src.core.planner import (
    ENCODING_PRESETS,
    EncodeOptions,
    build_encode_plan,
    normalize_encoding_preset,
    normalize_rate_control,
)
from src.core.probe import AudioStreamInfo, MediaInfo, probe_media
from src.core.runner import FFmpegRunner, ProgressInfo
from src.core.updater import FFmpegUpdater, check_ffmpeg_update, get_ffmpeg_info

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv",
    ".ts", ".m2ts", ".mts", ".wmv", ".m4v", ".mpg", ".mpeg",
}

VALID_CONCURRENCY_MODES = {"auto", "1", "2", "3"}

DEFAULT_PREFERENCES: dict[str, Any] = {
    "mode": "target_size",
    "target_value": 2.5,
    "target_unit": "GB",
    "quality": 24,
    "resolution": "original",
    "max_fps": None,
    "audio_mode": "smart",
    "output_dir": "",
    "output_ext": ".mp4",
    "encoder": "",
    "enable_hw_scale": True,
    "enable_avx512": False,
    "cpu_affinity": [],
    "encoding_preset": "balanced",
    "rate_control": "abr_1pass",
    "concurrency_mode": "auto",
    "theme": "light",
}


def _normalize_theme(raw: Any) -> str:
    val = str(raw or "light").strip().lower()
    return val if val in ("light", "dark") else "light"


def _normalize_concurrency_mode(raw: Any) -> str:
    val = str(raw or "auto").strip().lower()
    return val if val in VALID_CONCURRENCY_MODES else "auto"

# 允许按单个视频独立覆盖的参数键（编码器 encoder 与输出目录 output_dir 始终保持全队共用）
TASK_OPTION_KEYS: tuple[str, ...] = (
    "mode",
    "target_value",
    "target_unit",
    "quality",
    "resolution",
    "max_fps",
    "audio_mode",
    "output_ext",
    "enable_hw_scale",
    "enable_avx512",
    "cpu_affinity",
    "encoding_preset",
    "rate_control",
)


def _extract_task_options(data: dict[str, Any]) -> dict[str, Any]:
    return {k: data[k] for k in TASK_OPTION_KEYS if k in data}


def _move_to_recycle_bin(path: Path) -> bool:
    """在 Windows 上通过 Shell API 将文件移入回收站；成功返回 True，不可用或失败返回 False。"""
    if os.name != "nt":
        return False
    try:
        from ctypes import wintypes

        class _SHFILEOPSTRUCTW(ctypes.Structure):
            if ctypes.sizeof(ctypes.c_void_p) == 4:
                _pack_ = 1
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", ctypes.c_void_p),
                ("pTo", ctypes.c_void_p),
                ("fFlags", ctypes.c_uint16),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", wintypes.LPVOID),
                ("lpszProgressTitle", ctypes.c_void_p),
            ]

        FO_DELETE = 0x0003
        FOF_SILENT = 0x0004
        FOF_NOCONFIRMATION = 0x0010
        FOF_ALLOWUNDO = 0x0040
        FOF_NOERRORUI = 0x0400

        # pFrom 需以双 NUL 结尾；create_unicode_buffer(s + "\0") 会自动追加第二个结尾 NUL
        buf = ctypes.create_unicode_buffer(f"{path}\0")
        op = _SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = FO_DELETE
        op.pFrom = ctypes.addressof(buf)
        op.pTo = None
        op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
        op.fAnyOperationsAborted = False
        op.hNameMappings = None
        op.lpszProgressTitle = None

        shell32 = ctypes.windll.shell32
        shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
        shell32.SHFileOperationW.restype = ctypes.c_int
        rc = shell32.SHFileOperationW(ctypes.byref(op))
        return rc == 0 and not bool(op.fAnyOperationsAborted) and not path.exists()
    except Exception:
        return False


@dataclass
class QueueTask:
    id: str
    media: MediaInfo
    status: str = "pending"  # pending | running | done | cancelled | error
    percent: float = 0.0
    speed: float = 0.0
    eta_sec: float | None = None
    current_size_mb: float = 0.0
    output_path: str = ""
    output_size_mb: float = 0.0
    target_size_mb: float | None = None
    error_pct: float | None = None
    size_change_pct: float | None = None
    size_inflated: bool = False
    output_deleted: bool = False
    elapsed_sec: float = 0.0
    avg_speed: float = 0.0
    error_message: str = ""
    command_used: str = ""
    scale_mode: str = "none"  # hardware | hw_decode | software | none
    scale_filter: str = ""
    fallback_notice: str = ""
    custom_options: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "media": self.media.to_dict(),
            "status": self.status,
            "percent": self.percent,
            "speed": self.speed,
            "eta_sec": self.eta_sec,
            "current_size_mb": self.current_size_mb,
            "output_path": self.output_path,
            "output_size_mb": self.output_size_mb,
            "target_size_mb": self.target_size_mb,
            "error_pct": self.error_pct,
            "size_change_pct": self.size_change_pct,
            "size_inflated": self.size_inflated,
            "output_deleted": self.output_deleted,
            "elapsed_sec": self.elapsed_sec,
            "avg_speed": self.avg_speed,
            "error_message": self.error_message,
            "command_used": self.command_used,
            "scale_mode": self.scale_mode,
            "scale_filter": self.scale_filter,
            "fallback_notice": self.fallback_notice,
            "custom_options": dict(self.custom_options) if self.custom_options is not None else None,
        }


def _build_options_from_dict(data: dict[str, Any], fallback_encoder: str) -> EncodeOptions:
    mode = str(data.get("mode") or "target_size")
    encoder = str(data.get("encoder") or fallback_encoder or "libx265")

    target_size_mb: float | None = None
    if mode == "target_size":
        raw_mb = data.get("target_size_mb")
        if raw_mb is not None and raw_mb != "":
            try:
                target_size_mb = float(raw_mb)
            except (TypeError, ValueError):
                target_size_mb = None
        else:
            try:
                val = float(data.get("target_value", 2.5))
                unit = str(data.get("target_unit", "GB")).upper()
                target_size_mb = val * 1024.0 if unit == "GB" else val
            except (TypeError, ValueError):
                target_size_mb = None

    try:
        quality = int(data.get("quality", 24))
    except (TypeError, ValueError):
        quality = 24

    raw_fps = data.get("max_fps")
    max_fps: int | None = None
    if raw_fps not in (None, "", "original", 0, "0"):
        try:
            max_fps = int(raw_fps)
        except (TypeError, ValueError):
            max_fps = None

    output_dir = str(data.get("output_dir") or "").strip() or None
    raw_ext = str(data.get("output_ext") or ".mp4").strip().lower()
    if not raw_ext.startswith("."):
        raw_ext = f".{raw_ext}"
    output_ext = raw_ext if raw_ext in (".mp4", ".mkv") else ".mp4"
    enable_hw_scale = bool(data.get("enable_hw_scale", True))
    enable_avx512 = bool(data.get("enable_avx512", False))
    encoding_preset = normalize_encoding_preset(data.get("encoding_preset"))
    rate_control = normalize_rate_control(data.get("rate_control"))
    available_cpus, _ = get_logical_cpus()
    cpu_affinity = normalize_cpu_affinity(data.get("cpu_affinity"), available_cpus)

    return EncodeOptions(
        encoder=encoder,
        mode=mode,
        target_size_mb=target_size_mb,
        quality=quality,
        audio_mode=str(data.get("audio_mode") or "smart"),
        resolution=str(data.get("resolution") or "original"),
        max_fps=max_fps,
        output_dir=output_dir,
        output_ext=output_ext,
        enable_hw_scale=enable_hw_scale,
        enable_avx512=enable_avx512,
        cpu_affinity=cpu_affinity,
        encoding_preset=encoding_preset,
        rate_control=rate_control,
    )


def _parse_custom_command(raw_cmd: str) -> list[str]:
    """解析单行 FFmpeg 命令（兼容 Windows 引号路径）。"""
    tokens = shlex.split(raw_cmd.strip(), posix=False)
    cleaned: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
    if not cleaned:
        raise ValueError("自定义 FFmpeg 命令为空。")
    # 允许用户简写 ffmpeg 或写完整路径
    exe_lower = Path(cleaned[0]).name.lower()
    if exe_lower in ("ffmpeg", "ffmpeg.exe"):
        cleaned[0] = resolve_binary("ffmpeg")
    return cleaned


def _parse_custom_commands(raw_cmd: str) -> tuple[list[str] | None, list[str]]:
    """解析用户手动微调后的 FFmpeg 命令（支持单行命令或 2-pass 两行命令）。"""
    lines = [
        line.strip()
        for line in raw_cmd.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not lines:
        raise ValueError("自定义 FFmpeg 命令为空。")
    if len(lines) == 1:
        return None, _parse_custom_command(lines[0])
    if len(lines) == 2:
        return _parse_custom_command(lines[0]), _parse_custom_command(lines[1])
    raise ValueError("自定义命令最多支持 2 行（2-pass 第一遍与第二遍）。")


class AppBridge:
    """暴露给 PyWebView 前端的 Python API。内部状态均使用下划线前缀避免被反射暴露。"""

    def __init__(self) -> None:
        self._window: Any = None
        self._frameless: bool = False
        self._min_size: tuple[int, int] = (960, 620)
        self._is_maximized: bool = False
        self._restore_bounds: tuple[int, int, int, int] | None = None
        self._resize_ctx: dict[str, Any] | None = None
        self._native_configured: bool = False
        self._lock = threading.RLock()
        self._emit_lock = threading.Lock()
        self._tasks: list[QueueTask] = []
        self._runner = FFmpegRunner()
        self._queue_running = False
        self._abort_requested = False
        self._running_task_ids: set[str] = set()
        self._reserved_output_paths: set[str] = set()
        self._effective_concurrency: int = 1
        self._degraded_to_single: bool = False
        self._worker_thread: threading.Thread | None = None
        self._hardware_info: dict[str, Any] | None = None
        self._updater = FFmpegUpdater()
        self._updating_ffmpeg = False
        self._update_thread: threading.Thread | None = None
        self._app_updater = AppUpdater()
        self._updating_app = False
        self._app_update_thread: threading.Thread | None = None
        self._startup_update_notice: dict[str, Any] | None = consume_startup_update_notice()

    def attach_window(
        self,
        window: Any,
        frameless: bool = False,
        min_size: tuple[int, int] = (960, 620),
    ) -> None:
        self._window = window
        self._frameless = bool(frameless)
        self._min_size = min_size

    def _run_on_native_ui(self, fn: Any, async_invoke: bool = False) -> Any:
        """在 WinForms UI 线程安全执行窗口操作；非 WinForms 平台直接返回 None。"""
        win = self._window
        native = getattr(win, "native", None) if win is not None else None
        if native is None:
            return None
        try:
            from System import Func, Object

            if getattr(native, "InvokeRequired", False):
                if async_invoke:
                    native.BeginInvoke(Func[Object](lambda: (fn(native), None)[1]))
                    return None
                return native.Invoke(Func[Object](lambda: fn(native)))
            return fn(native)
        except Exception:
            try:
                return fn(native)
            except Exception:
                return None

    @staticmethod
    def _set_win11_corners(hwnd: int, rounded: bool) -> None:
        if os.name != "nt" or not hwnd:
            return
        try:
            from ctypes import wintypes

            # DWMWA_WINDOW_CORNER_PREFERENCE = 33; DWMWCP_ROUND = 2; DWMWCP_DONOTROUND = 1
            pref = ctypes.c_int(2 if rounded else 1)
            dwm = ctypes.windll.dwmapi.DwmSetWindowAttribute
            dwm.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
            dwm(wintypes.HWND(hwnd), 33, ctypes.byref(pref), ctypes.sizeof(pref))
        except Exception:
            pass

    @staticmethod
    def _get_cursor_pos() -> tuple[int, int] | None:
        if os.name != "nt":
            return None
        try:
            from ctypes import wintypes

            pt = wintypes.POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return int(pt.x), int(pt.y)
        except Exception:
            pass
        return None

    def configure_native_window(self) -> None:
        """在 Windows 无边框模式下补齐任务栏最小化风格与 Win11 原生圆角。"""
        if os.name != "nt" or not self._frameless or self._native_configured:
            return

        def _apply(form: Any) -> None:
            from ctypes import wintypes

            hwnd = int(form.Handle.ToInt64())
            # 保留 WS_MINIMIZEBOX (0x00020000) 让点击任务栏图标可正常最小化/还原
            GWL_STYLE = -16
            WS_MINIMIZEBOX = 0x00020000
            try:
                user32 = ctypes.windll.user32
                user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
                user32.GetWindowLongW.restype = wintypes.LONG
                user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
                user32.SetWindowLongW.restype = wintypes.LONG
                style = user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_STYLE)
                if not (style & WS_MINIMIZEBOX):
                    user32.SetWindowLongW(wintypes.HWND(hwnd), GWL_STYLE, style | WS_MINIMIZEBOX)
            except Exception:
                pass
            self._set_win11_corners(hwnd, rounded=not self._is_maximized)
            self._native_configured = True

        self._run_on_native_ui(_apply)

    def window_get_state(self) -> dict[str, Any]:
        return {
            "frameless": self._frameless,
            "maximized": self._is_maximized,
        }

    def window_minimize(self) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False}
        try:
            self._window.minimize()
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def window_toggle_maximize(self) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False, "maximized": self._is_maximized}

        if os.name == "nt" and self._frameless and getattr(self._window, "native", None) is not None:
            def _toggle(form: Any) -> bool:
                import System.Windows.Forms as WinForms
                from System.Drawing import Rectangle

                hwnd = int(form.Handle.ToInt64())
                if not self._is_maximized:
                    self._restore_bounds = (
                        int(form.Location.X),
                        int(form.Location.Y),
                        int(form.Width),
                        int(form.Height),
                    )
                    wa = WinForms.Screen.FromControl(form).WorkingArea
                    form.Bounds = Rectangle(wa.X, wa.Y, wa.Width, wa.Height)
                    self._is_maximized = True
                    self._set_win11_corners(hwnd, rounded=False)
                else:
                    if self._restore_bounds:
                        rx, ry, rw, rh = self._restore_bounds
                        form.Bounds = Rectangle(rx, ry, rw, rh)
                    else:
                        wa = WinForms.Screen.FromControl(form).WorkingArea
                        scale = float(getattr(form, "_scale", 1.0) or 1.0)
                        rw = int(1240 * scale)
                        rh = int(780 * scale)
                        rx = wa.X + max(0, (wa.Width - rw) // 2)
                        ry = wa.Y + max(0, (wa.Height - rh) // 2)
                        form.Bounds = Rectangle(rx, ry, rw, rh)
                    self._is_maximized = False
                    self._set_win11_corners(hwnd, rounded=True)
                return self._is_maximized

            res = self._run_on_native_ui(_toggle)
            maximized = bool(res) if res is not None else self._is_maximized
            self._emit("window_state_changed", self.window_get_state())
            return {"ok": True, "maximized": maximized}

        # 非 Windows 或原生标题栏兜底
        try:
            if self._is_maximized:
                self._window.restore()
                self._is_maximized = False
            else:
                self._window.maximize()
                self._is_maximized = True
            self._emit("window_state_changed", self.window_get_state())
            return {"ok": True, "maximized": self._is_maximized}
        except Exception as exc:
            return {"ok": False, "maximized": self._is_maximized, "error": str(exc)}

    def window_close(self) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False}
        try:
            self._window.destroy()
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def window_start_drag(self) -> dict[str, Any]:
        """触发 Win32 原生标题栏拖拽（若当前为最大化状态，先按鼠标位置自然还原）。"""
        if os.name != "nt" or not self._frameless or self._window is None:
            return {"ok": False}

        def _drag(form: Any) -> None:
            from System.Drawing import Rectangle

            hwnd = int(form.Handle.ToInt64())
            if self._is_maximized:
                pos = self._get_cursor_pos()
                if self._restore_bounds:
                    _, _, rw, rh = self._restore_bounds
                else:
                    scale = float(getattr(form, "_scale", 1.0) or 1.0)
                    rw, rh = int(1240 * scale), int(780 * scale)
                if pos and form.Width > 0:
                    cx, cy = pos
                    ratio = max(0.15, min(0.85, (cx - form.Location.X) / float(form.Width)))
                    new_x = int(cx - rw * ratio)
                    new_y = int(cy - 22)
                else:
                    new_x, new_y = form.Location.X, form.Location.Y
                form.Bounds = Rectangle(new_x, new_y, rw, rh)
                self._is_maximized = False
                self._set_win11_corners(hwnd, rounded=True)
                self._emit("window_state_changed", self.window_get_state())

            from ctypes import wintypes

            WM_NCLBUTTONDOWN = 0x00A1
            HTCAPTION = 2
            user32 = ctypes.windll.user32
            user32.ReleaseCapture.argtypes = []
            user32.ReleaseCapture.restype = wintypes.BOOL
            user32.SendMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            user32.SendMessageW.restype = ctypes.c_ssize_t
            user32.ReleaseCapture()
            user32.SendMessageW(wintypes.HWND(hwnd), WM_NCLBUTTONDOWN, HTCAPTION, 0)

        self._run_on_native_ui(_drag, async_invoke=True)
        return {"ok": True}

    def window_begin_resize(self, edge: str) -> dict[str, Any]:
        """记录无边框窗口 8 方向边缘缩放初始状态（采用 Win32 物理坐标避免 DPI 偏移）。"""
        if os.name != "nt" or not self._frameless or self._is_maximized or self._window is None:
            return {"ok": False}
        valid_edges = {"n", "s", "e", "w", "ne", "nw", "se", "sw"}
        edge_key = str(edge or "").strip().lower()
        if edge_key not in valid_edges:
            return {"ok": False}
        pos = self._get_cursor_pos()
        if pos is None:
            return {"ok": False}

        def _capture(form: Any) -> dict[str, Any]:
            scale = float(getattr(form, "_scale", 1.0) or 1.0)
            return {
                "edge": edge_key,
                "start_cx": pos[0],
                "start_cy": pos[1],
                "x": int(form.Location.X),
                "y": int(form.Location.Y),
                "w": int(form.Width),
                "h": int(form.Height),
                "min_w": int(self._min_size[0] * scale),
                "min_h": int(self._min_size[1] * scale),
                "hwnd": int(form.Handle.ToInt64()),
            }

        ctx = self._run_on_native_ui(_capture)
        if not isinstance(ctx, dict):
            return {"ok": False}
        self._resize_ctx = ctx
        return {"ok": True}

    def window_step_resize(self) -> dict[str, Any]:
        """按当前鼠标物理坐标更新窗口尺寸，严格遵循最小尺寸且对侧边缘锁定不偏移。"""
        ctx = self._resize_ctx
        if not ctx or os.name != "nt" or self._is_maximized:
            return {"ok": False}
        pos = self._get_cursor_pos()
        if pos is None:
            return {"ok": False}

        dx = pos[0] - ctx["start_cx"]
        dy = pos[1] - ctx["start_cy"]
        edge = ctx["edge"]
        x, y, w, h = ctx["x"], ctx["y"], ctx["w"], ctx["h"]
        min_w, min_h = ctx["min_w"], ctx["min_h"]

        new_x, new_y, new_w, new_h = x, y, w, h
        if "e" in edge:
            new_w = max(min_w, w + dx)
        if "s" in edge:
            new_h = max(min_h, h + dy)
        if "w" in edge:
            new_w = max(min_w, w - dx)
            new_x = x + (w - new_w)
        if "n" in edge:
            new_h = max(min_h, h - dy)
            new_y = y + (h - new_h)

        SWP_NOZORDER = 0x0004
        SWP_NOACTIVATE = 0x0010
        try:
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.SetWindowPos.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            user32.SetWindowPos.restype = wintypes.BOOL
            user32.SetWindowPos(
                wintypes.HWND(ctx["hwnd"]),
                None,
                int(new_x),
                int(new_y),
                int(new_w),
                int(new_h),
                SWP_NOZORDER | SWP_NOACTIVATE,
            )
            return {"ok": True}
        except Exception:
            return {"ok": False}

    def window_end_resize(self) -> dict[str, Any]:
        self._resize_ctx = None
        return {"ok": True}

    def _emit(self, event: str, payload: Any) -> None:
        win = self._window
        if win is None:
            return
        js = (
            "window.__onBackendEvent && window.__onBackendEvent("
            f"{json.dumps(event, ensure_ascii=False)}, "
            f"{json.dumps(payload, ensure_ascii=False)})"
        )
        with self._emit_lock:
            try:
                win.evaluate_js(js)
            except Exception:
                pass

    def _load_preferences(self) -> dict[str, Any]:
        cfg_path = get_config_path()
        prefs = dict(DEFAULT_PREFERENCES)
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                saved = data.get("preferences")
                if isinstance(saved, dict):
                    prefs.update(saved)
            except (OSError, json.JSONDecodeError):
                pass
        available_cpus, _ = get_logical_cpus()
        prefs["cpu_affinity"] = normalize_cpu_affinity(prefs.get("cpu_affinity"), available_cpus)
        prefs["encoding_preset"] = normalize_encoding_preset(prefs.get("encoding_preset"))
        prefs["rate_control"] = normalize_rate_control(prefs.get("rate_control"))
        prefs["theme"] = _normalize_theme(prefs.get("theme"))
        return prefs

    def save_preferences(self, prefs: dict[str, Any]) -> dict[str, Any]:
        cfg_path = get_config_path()
        data: dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}

        merged = self._load_preferences()
        for key in DEFAULT_PREFERENCES:
            if key in prefs:
                if key == "concurrency_mode":
                    merged[key] = _normalize_concurrency_mode(prefs[key])
                elif key == "theme":
                    merged[key] = _normalize_theme(prefs[key])
                elif key == "cpu_affinity":
                    available_cpus, _ = get_logical_cpus()
                    merged[key] = normalize_cpu_affinity(prefs[key], available_cpus)
                elif key == "encoding_preset":
                    merged[key] = normalize_encoding_preset(prefs[key])
                elif key == "rate_control":
                    merged[key] = normalize_rate_control(prefs[key])
                else:
                    merged[key] = prefs[key]
        data["preferences"] = merged
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return {"ok": True, "preferences": merged}

    def save_theme(self, theme: str) -> dict[str, Any]:
        """单独持久化外观主题偏好（light / dark）。"""
        normalized = _normalize_theme(theme)
        self.save_preferences({"theme": normalized})
        return {"ok": True, "theme": normalized}

    def save_concurrency_mode(self, mode: str) -> dict[str, Any]:
        """单独持久化并发模式偏好（auto / 1 / 2 / 3）。"""
        normalized = _normalize_concurrency_mode(mode)
        self.save_preferences({"concurrency_mode": normalized})
        return {"ok": True, "concurrency_mode": normalized}

    def reset_preferences(self) -> dict[str, Any]:
        """将全局偏好恢复为默认值（保留硬件探测缓存，不影响队列中的任务）。"""
        cfg_path = get_config_path()
        data: dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
        prefs = dict(DEFAULT_PREFERENCES)
        prefs["encoding_preset"] = normalize_encoding_preset(prefs["encoding_preset"])
        prefs["encoder"] = (self._hardware_info or {}).get("recommended_encoder", "libx265")
        data["preferences"] = prefs
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return {
            "ok": True,
            "preferences": self._load_preferences(),
            "encoding_presets": list(ENCODING_PRESETS),
        }

    def init_state(self) -> dict[str, Any]:
        """前端启动初始化：读取硬件缓存（无缓存时自动探测）、偏好与当前队列。"""
        hw = detect_hardware(force=False)
        self._hardware_info = hw
        prefs = self._load_preferences()
        prefs["concurrency_mode"] = _normalize_concurrency_mode(prefs.get("concurrency_mode"))
        if not prefs.get("encoder") or prefs["encoder"] not in hw.get("available_encoders", []):
            prefs["encoder"] = hw.get("recommended_encoder", "libx265")

        with self._lock:
            tasks_snapshot = [t.to_dict() for t in self._tasks]
            running = self._queue_running
            update_notice = self._startup_update_notice
            self._startup_update_notice = None

        return {
            "hostname": socket.gethostname(),
            "hardware": hw,
            "ffmpeg_info": get_ffmpeg_info(),
            "app_info": get_app_info(),
            "update_notice": update_notice,
            "preferences": prefs,
            "tasks": tasks_snapshot,
            "queue_running": running,
            "window_state": self.window_get_state(),
        }

    def get_app_info(self) -> dict[str, Any]:
        """读取当前应用版本、运行态及待重启更新状态（纯本地，不联网）。"""
        return get_app_info()

    def check_app_update(self, force: bool = False) -> dict[str, Any]:
        """手动联网查询 GitHub Releases 最新正式版。"""
        return check_app_update(force=bool(force))

    def start_app_update(self, release_info: dict[str, Any] | None = None) -> dict[str, Any]:
        """后台流式下载、校验并解压新版本至暂存目录（完成后不自动重启，等待用户确认）。"""
        with self._lock:
            if self._updating_app:
                return {"ok": False, "error": "应用更新正在下载或准备中，请稍候。"}
            self._updating_app = True

        def _worker() -> None:
            try:
                res = self._app_updater.prepare_update(
                    release_info=release_info,
                    on_progress=lambda p: self._emit("app_update_progress", p),
                )
                payload = {
                    **res,
                    "app_info": get_app_info(),
                }
                self._emit("app_update_finished", payload)
            finally:
                with self._lock:
                    self._updating_app = False

        self._app_update_thread = threading.Thread(target=_worker, daemon=True)
        self._app_update_thread.start()
        return {"ok": True}

    def cancel_app_update(self) -> dict[str, Any]:
        """取消正在进行的应用更新下载。"""
        self._app_updater.cancel()
        return {"ok": True}

    def apply_app_update(self) -> dict[str, Any]:
        """在用户手动确认重启后，启动外部替换脚本并安全退出主程序。"""
        with self._lock:
            if self._queue_running:
                return {
                    "ok": False,
                    "error": "当前有视频正在压制，请等待完成或手动取消后再重启更新。",
                }
            if self._updating_ffmpeg:
                return {
                    "ok": False,
                    "error": "FFmpeg 正在更新中，请等待完成后再重启更新。",
                }
            if self._updating_app:
                return {
                    "ok": False,
                    "error": "应用更新包正在准备中，请稍候。",
                }

        res = launch_staged_update(parent_pid=os.getpid())
        if not res.get("ok"):
            return res

        def _shutdown_soon() -> None:
            import time as _time

            _time.sleep(0.2)
            try:
                self.abort_all()
            except Exception:
                pass
            win = self._window
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass
            # 若 GUI 事件循环未能及时结束，兜底强制退出以释放所有 DLL 文件锁
            _time.sleep(1.5)
            os._exit(0)

        threading.Thread(target=_shutdown_soon, daemon=True).start()
        return res

    def get_ffmpeg_info(self) -> dict[str, Any]:
        """读取当前本机 FFmpeg 版本与备份信息（不联网）。"""
        return get_ffmpeg_info()

    def check_ffmpeg_update(self) -> dict[str, Any]:
        """手动联网查询 gyan.dev 最新 FFmpeg 正式版。"""
        return check_ffmpeg_update()

    def start_ffmpeg_update(self) -> dict[str, Any]:
        """后台流式下载、校验并替换 FFmpeg，完成后自动重新检测硬件。"""
        with self._lock:
            if self._queue_running:
                return {"ok": False, "error": "压制队列正在运行中，请等待完成或中止后再更新 FFmpeg。"}
            if self._updating_ffmpeg:
                return {"ok": False, "error": "FFmpeg 更新正在进行中，请稍候。"}
            self._updating_ffmpeg = True

        def _worker() -> None:
            try:
                res = self._updater.update(
                    on_progress=lambda p: self._emit("ffmpeg_update_progress", p)
                )
                hw_refreshed = None
                if res.get("ok"):
                    try:
                        hw_refreshed = self.redetect_hardware()
                    except Exception as exc:
                        res["warning"] = f"FFmpeg 已更新，但重新检测硬件失败: {exc}"
                payload = {
                    **res,
                    "ffmpeg_info": get_ffmpeg_info(),
                    "hardware": hw_refreshed,
                }
                self._emit("ffmpeg_update_finished", payload)
            finally:
                with self._lock:
                    self._updating_ffmpeg = False

        self._update_thread = threading.Thread(target=_worker, daemon=True)
        self._update_thread.start()
        return {"ok": True}

    def cancel_ffmpeg_update(self) -> dict[str, Any]:
        """取消正在进行的 FFmpeg 下载。"""
        self._updater.cancel()
        return {"ok": True}

    def rollback_ffmpeg(self) -> dict[str, Any]:
        """从 bin/backup/ 一键回滚至上一版本 FFmpeg 并重新检测硬件。"""
        with self._lock:
            if self._queue_running:
                return {"ok": False, "error": "压制队列正在运行中，无法回滚 FFmpeg。"}
            if self._updating_ffmpeg:
                return {"ok": False, "error": "FFmpeg 更新正在进行中，无法回滚。"}
            self._updating_ffmpeg = True

        try:
            res = self._updater.rollback()
            hw_refreshed = None
            if res.get("ok"):
                hw_refreshed = self.redetect_hardware()
            return {
                **res,
                "ffmpeg_info": get_ffmpeg_info(),
                "hardware": hw_refreshed,
            }
        finally:
            with self._lock:
                self._updating_ffmpeg = False

    def open_external_url(self, url: str) -> dict[str, Any]:
        """使用系统默认浏览器打开外部下载页（兜底）。"""
        target = str(url or "").strip()
        if not (target.startswith("https://") or target.startswith("http://")):
            return {"ok": False, "error": "仅允许打开 HTTP/HTTPS 链接"}
        try:
            webbrowser.open(target)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def redetect_hardware(self) -> dict[str, Any]:
        """强制重新并发探测硬件编码器并刷新缓存。"""
        hw = detect_hardware(force=True)
        self._hardware_info = hw
        return hw

    def pick_files(self) -> dict[str, Any]:
        """弹出原生多选文件对话框并导入所选视频。"""
        if self._window is None:
            return {"added": [], "errors": ["窗口未就绪"]}

        dialog_type = (
            webview.FileDialog.OPEN
            if hasattr(webview, "FileDialog")
            else webview.OPEN_DIALOG
        )
        file_types = (
            "视频文件 (*.mp4;*.mkv;*.mov;*.avi;*.webm;*.flv;*.ts;*.m2ts;*.wmv;*.m4v)",
            "所有文件 (*.*)",
        )
        selected = self._window.create_file_dialog(
            dialog_type,
            allow_multiple=True,
            file_types=file_types,
        )
        if not selected:
            return {"added": [], "errors": []}
        return self.add_files(list(selected))

    def pick_output_dir(self) -> dict[str, Any]:
        """弹出原生目录选择对话框。"""
        if self._window is None:
            return {"path": None}

        dialog_type = (
            webview.FileDialog.FOLDER
            if hasattr(webview, "FileDialog")
            else webview.FOLDER_DIALOG
        )
        selected = self._window.create_file_dialog(dialog_type)
        if not selected:
            return {"path": None}
        path = selected[0] if isinstance(selected, (list, tuple)) else str(selected)
        return {"path": path}

    def add_files(self, paths: list[str]) -> dict[str, Any]:
        """通过 ffprobe 解析文件路径列表并加入压制队列。"""
        added: list[dict[str, Any]] = []
        errors: list[str] = []

        with self._lock:
            existing_pending = {
                t.media.path.lower()
                for t in self._tasks
                if t.status in ("pending", "running")
            }

        for raw_path in paths:
            if not raw_path:
                continue
            p = Path(raw_path)
            if not p.is_file():
                errors.append(f"跳过非文件项: {raw_path}")
                continue
            resolved_str = str(p.resolve())
            if resolved_str.lower() in existing_pending:
                continue
            try:
                media = probe_media(resolved_str)
            except Exception as exc:
                errors.append(f"{p.name}: {exc}")
                continue

            task = QueueTask(id=uuid.uuid4().hex[:10], media=media)
            with self._lock:
                self._tasks.append(task)
                existing_pending.add(resolved_str.lower())
            added.append(task.to_dict())

        if added or errors:
            self._emit(
                "queue_updated",
                {
                    "tasks": self._snapshot_tasks(),
                    "queue_running": self._queue_running,
                    "added_ids": [a["id"] for a in added],
                    "errors": errors,
                },
            )
        return {"added": added, "errors": errors}

    def handle_dropped_files(self, paths: list[str]) -> dict[str, Any]:
        """由原生 DOM drop 事件调用，导入拖入的视频文件。"""
        return self.add_files(paths)

    def _snapshot_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            return [t.to_dict() for t in self._tasks]

    def _find_task(self, task_id: str | None) -> QueueTask | None:
        with self._lock:
            if task_id:
                for t in self._tasks:
                    if t.id == task_id:
                        return t
            for t in self._tasks:
                if t.status == "pending":
                    return t
            return self._tasks[0] if self._tasks else None

    def preview_plan(self, task_id: str | None, options_dict: dict[str, Any]) -> dict[str, Any]:
        """根据当前配置和选中任务（无任务时用 1 小时 10GB 虚拟样本）计算码率与命令预览。"""
        fallback_enc = (self._hardware_info or {}).get("recommended_encoder", "libx265")
        options = _build_options_from_dict(options_dict, fallback_enc)
        task = self._find_task(task_id)

        is_sample = False
        if task is not None:
            media = task.media
        else:
            is_sample = True
            media = MediaInfo(
                path=str(Path.home() / "Videos" / "sample_1h_10gb.mp4"),
                filename="sample_1h_10gb.mp4",
                file_size_bytes=10 * 1024 * 1024 * 1024,
                file_size_mb=10240.0,
                duration_sec=3600.0,
                width=1920,
                height=1080,
                fps=60.0,
                video_codec="h264",
                video_bitrate_kbps=23000.0,
                total_bitrate_kbps=23192.0,
                pix_fmt="yuv420p",
                audio_streams=[
                    AudioStreamInfo(
                        index=1,
                        codec="aac",
                        bitrate_kbps=192.0,
                        channels=2,
                        sample_rate=48000,
                    )
                ],
            )

        hw_scale_caps = (self._hardware_info or {}).get("hw_scale")
        av1_bframe_caps = (self._hardware_info or {}).get("av1_bframes")
        cpu_avx512 = bool((self._hardware_info or {}).get("cpu_avx512", False))
        logical_cpus, affinity_note = get_logical_cpus()
        plan = build_encode_plan(
            media,
            options,
            hw_scale_caps=hw_scale_caps,
            av1_bframe_caps=av1_bframe_caps,
            cpu_avx512=cpu_avx512,
            logical_cpus=logical_cpus,
        )
        res = plan.to_dict()
        res["cpu_avx512"] = cpu_avx512
        res["encoding_preset"] = plan.encoding_preset
        res["rate_control"] = plan.rate_control
        res["logical_cpus"] = logical_cpus
        res["cpu_core_types"] = get_cpu_core_types(logical_cpus)
        res["affinity_supported"] = affinity_supported()
        res["affinity_note"] = affinity_note

        src_container = Path(media.filename).suffix.lstrip(".").upper() or "MP4"
        out_container = options.output_ext.lstrip(".").upper() or "MP4"
        out_width = plan.target_resolution[0] if plan.target_resolution else media.display_width
        out_height = plan.target_resolution[1] if plan.target_resolution else media.display_height
        out_fps = (
            float(options.max_fps)
            if options.max_fps and media.fps > options.max_fps
            else media.fps
        )
        if plan.encoder.startswith("hevc") or plan.encoder == "libx265":
            out_codec = "HEVC"
        elif plan.encoder.startswith("av1"):
            out_codec = "AV1"
        else:
            out_codec = "H.264"

        size_change_pct: float | None = None
        if plan.mode == "target_size" and plan.target_size_mb and media.file_size_mb > 0:
            size_change_pct = round(
                ((plan.target_size_mb - media.file_size_mb) / media.file_size_mb) * 100.0,
                1,
            )

        primary_audio = media.primary_audio
        if primary_audio is not None:
            ch_txt = f" · {primary_audio.channels}ch" if primary_audio.channels > 0 else ""
            br_txt = f" {round(primary_audio.bitrate_kbps)}k" if primary_audio.bitrate_kbps > 0 else ""
            src_audio_summary = f"{(primary_audio.codec or 'AUDIO').upper()}{br_txt}{ch_txt}"
        else:
            src_audio_summary = "无音轨"

        res["is_sample"] = is_sample
        res["task_id"] = task.id if task else None
        res["task_filename"] = media.filename
        res["duration_sec"] = media.duration_sec
        res["source_size_mb"] = media.file_size_mb
        res["source"] = {
            "filename": media.filename,
            "container": src_container,
            "file_size_mb": media.file_size_mb,
            "duration_sec": media.duration_sec,
            "width": media.display_width,
            "height": media.display_height,
            "fps": media.fps,
            "video_codec": (media.video_codec or "--").upper(),
            "video_bitrate_kbps": media.video_bitrate_kbps,
            "audio_summary": src_audio_summary,
            "has_audio": media.has_audio,
        }
        res["projected"] = {
            "container": out_container,
            "output_ext": options.output_ext,
            "width": out_width,
            "height": out_height,
            "fps": out_fps,
            "video_codec": out_codec,
            "encoder": plan.encoder,
            "quality": options.quality,
            "target_size_mb": plan.target_size_mb,
            "size_change_pct": size_change_pct,
            "target_video_kbps": plan.target_video_kbps,
            "audio_strategy": plan.audio_strategy,
            "audio_kbps": plan.audio_kbps,
            "scale_mode": plan.scale_mode,
            "scale_filter": plan.scale_filter,
            "av1_bframes_enabled": plan.av1_bframes_enabled,
            "avx512_enabled": plan.avx512_enabled,
            "affinity_cpus": plan.affinity_cpus,
        }
        return res

    def remove_task(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            is_running = task_id in self._running_task_ids
        if is_running:
            self._runner.cancel(task_id)
        with self._lock:
            self._tasks = [t for t in self._tasks if t.id != task_id]
        self._emit(
            "queue_updated",
            {"tasks": self._snapshot_tasks(), "queue_running": self._queue_running},
        )
        return {"ok": True}

    def retry_task(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            for t in self._tasks:
                if t.id == task_id and t.status in ("error", "cancelled", "done"):
                    t.status = "pending"
                    t.percent = 0.0
                    t.speed = 0.0
                    t.eta_sec = None
                    t.current_size_mb = 0.0
                    t.error_message = ""
                    t.error_pct = None
                    t.size_change_pct = None
                    t.size_inflated = False
                    t.output_deleted = False
                    t.scale_mode = "none"
                    t.scale_filter = ""
                    t.fallback_notice = ""
                    break
        self._emit(
            "queue_updated",
            {"tasks": self._snapshot_tasks(), "queue_running": self._queue_running},
        )
        return {"ok": True}

    def clear_finished(self) -> dict[str, Any]:
        with self._lock:
            self._tasks = [t for t in self._tasks if t.status in ("pending", "running")]
        self._emit(
            "queue_updated",
            {"tasks": self._snapshot_tasks(), "queue_running": self._queue_running},
        )
        return {"ok": True}

    def set_task_options(self, task_id: str, options_dict: dict[str, Any] | None) -> dict[str, Any]:
        """为单个任务设置独立压制参数（编码器始终保持全局共用）；传 None 则清除独立设置。"""
        updated_task: dict[str, Any] | None = None
        with self._lock:
            for t in self._tasks:
                if t.id == task_id:
                    if t.status == "running":
                        return {"ok": False, "error": "正在压制的任务无法修改参数。"}
                    t.custom_options = _extract_task_options(options_dict) if options_dict else None
                    updated_task = t.to_dict()
                    break
        if updated_task is None:
            return {"ok": False, "error": "未找到指定任务。"}
        return {"ok": True, "task": updated_task}

    def clear_task_options(self, task_id: str) -> dict[str, Any]:
        """清除单个任务的独立压制参数，恢复使用全局默认设置。"""
        with self._lock:
            for t in self._tasks:
                if t.id == task_id and t.status != "running":
                    t.custom_options = None
                    break
        self._emit(
            "queue_updated",
            {"tasks": self._snapshot_tasks(), "queue_running": self._queue_running},
        )
        return {"ok": True}

    def apply_options_to_all(self, options_dict: dict[str, Any]) -> dict[str, Any]:
        """将传入参数设为全局默认，并清除所有非运行中任务的独立覆盖设置。"""
        with self._lock:
            for t in self._tasks:
                if t.status != "running":
                    t.custom_options = None
        self.save_preferences(options_dict)
        self._emit(
            "queue_updated",
            {"tasks": self._snapshot_tasks(), "queue_running": self._queue_running},
        )
        return {"ok": True}

    def reveal_file(self, file_path: str) -> dict[str, Any]:
        """在 Windows 文件资源管理器中定位并选中指定文件。"""
        p = Path(file_path)
        if not p.exists():
            return {"ok": False, "error": "文件不存在"}
        try:
            if os.name == "nt":
                subprocess.Popen(["explorer", f"/select,{p}"])
            else:
                subprocess.Popen(["xdg-open", str(p.parent)])
            return {"ok": True}
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

    def delete_output_file(self, task_id: str) -> dict[str, Any]:
        """安全删除指定任务的输出文件（优先移入 Windows 回收站，绝不删除原视频）。"""
        with self._lock:
            task = next((t for t in self._tasks if t.id == task_id), None)
            if task is None:
                return {"ok": False, "error": "未找到指定任务"}
            if task.status == "running":
                return {"ok": False, "error": "任务正在压制中，无法删除输出文件"}
            if not task.output_path:
                return {"ok": False, "error": "当前任务没有可删除的输出文件"}
            out_path = Path(task.output_path).resolve()
            src_path = Path(task.media.path).resolve()

        if out_path == src_path:
            return {"ok": False, "error": "安全保护：输出路径与原视频相同，已阻止删除"}

        recycled = False
        already_missing = False
        if not out_path.exists():
            already_missing = True
        else:
            recycled = _move_to_recycle_bin(out_path)
            if not recycled:
                try:
                    out_path.unlink()
                except OSError as exc:
                    return {"ok": False, "error": f"删除输出文件失败：{exc}"}

        with self._lock:
            for t in self._tasks:
                if t.id == task_id:
                    t.output_deleted = True
                    break

        self._emit(
            "queue_updated",
            {"tasks": self._snapshot_tasks(), "queue_running": self._queue_running},
        )
        return {
            "ok": True,
            "recycled": recycled,
            "already_missing": already_missing,
        }

    def _build_task_effective_options(
        self,
        task: QueueTask,
        global_options_dict: dict[str, Any],
        fallback_encoder: str,
    ) -> EncodeOptions:
        effective_dict = dict(global_options_dict)
        if task.custom_options:
            for key in TASK_OPTION_KEYS:
                if key in task.custom_options:
                    effective_dict[key] = task.custom_options[key]
        return _build_options_from_dict(effective_dict, fallback_encoder)

    def compute_effective_concurrency(
        self,
        pending_tasks: list[QueueTask],
        global_options_dict: dict[str, Any],
        fallback_encoder: str,
        custom_command: str | None = None,
    ) -> int:
        """计算本轮队列的有效并发数（支持 auto / 1 / 2 / 3，手动命令强制为 1）。"""
        if custom_command:
            return 1

        mode = _normalize_concurrency_mode(global_options_dict.get("concurrency_mode"))
        if mode in ("1", "2", "3"):
            return int(mode)

        # auto 模式：默认 1，仅满足 CPU 核心数/队列数/非全硬零拷贝且短边 <= 1080 时提升至 2
        if len(pending_tasks) < 2:
            return 1
        if (os.cpu_count() or 0) < 12:
            return 1

        hw_scale_caps = (self._hardware_info or {}).get("hw_scale")
        av1_bframe_caps = (self._hardware_info or {}).get("av1_bframes")
        cpu_avx512 = bool((self._hardware_info or {}).get("cpu_avx512", False))
        logical_cpus, _ = get_logical_cpus()

        for task in pending_tasks:
            short_side = min(task.media.display_width, task.media.display_height)
            if short_side > 1080:
                return 1
            opts = self._build_task_effective_options(task, global_options_dict, fallback_encoder)
            plan = build_encode_plan(
                task.media,
                opts,
                hw_scale_caps=hw_scale_caps,
                av1_bframe_caps=av1_bframe_caps,
                cpu_avx512=cpu_avx512,
                logical_cpus=logical_cpus,
            )
            # 走全硬件零拷贝管线（hardware / hw_decode）时保持 1 路，避免抢占已吃满的单个硬编引擎
            is_cpu_or_sw_path = (plan.vendor == "cpu") or (plan.scale_mode in ("software", "none"))
            if not is_cpu_or_sw_path:
                return 1

        return 2

    def start_queue(
        self,
        options_dict: dict[str, Any],
        custom_command: str | None = None,
        selected_task_id: str | None = None,
    ) -> dict[str, Any]:
        """启动后台队列压制（支持自动/手动并发与异常降级）。"""
        with self._lock:
            if self._updating_ffmpeg:
                return {"ok": False, "error": "正在更新 FFmpeg，请等待更新完成后再开始压制。"}
            if self._queue_running:
                return {"ok": False, "error": "压制队列正在运行中。"}
            pending = [t for t in self._tasks if t.status == "pending"]
            if not pending:
                return {"ok": False, "error": "队列中没有待压制的视频任务。"}
            self._queue_running = True
            self._abort_requested = False
            self._running_task_ids.clear()
            self._degraded_to_single = False

        fallback_enc = (self._hardware_info or {}).get("recommended_encoder", "libx265")
        global_options_dict = dict(options_dict)
        if not global_options_dict.get("encoder"):
            global_options_dict["encoder"] = fallback_enc
        global_options_dict["concurrency_mode"] = _normalize_concurrency_mode(
            global_options_dict.get("concurrency_mode")
        )
        self.save_preferences(global_options_dict)

        custom_cmd_str = (custom_command or "").strip() or None

        self._worker_thread = threading.Thread(
            target=self._run_queue_worker,
            args=(global_options_dict, fallback_enc, custom_cmd_str, selected_task_id),
            daemon=True,
        )
        self._worker_thread.start()
        self._emit(
            "queue_updated",
            {"tasks": self._snapshot_tasks(), "queue_running": True},
        )
        return {"ok": True}

    def _run_queue_worker(
        self,
        global_options_dict: dict[str, Any],
        fallback_encoder: str,
        custom_command: str | None,
        selected_task_id: str | None,
    ) -> None:
        custom_used = False

        def _claim_next_task() -> tuple[QueueTask | None, int]:
            with self._lock:
                if self._abort_requested:
                    return None, 1
                if len(self._running_task_ids) >= self._effective_concurrency:
                    return None, self._effective_concurrency
                task = next((t for t in self._tasks if t.status == "pending"), None)
                if task is None:
                    return None, self._effective_concurrency
                task.status = "running"
                task.percent = 0.0
                task.speed = 0.0
                task.eta_sec = None
                task.current_size_mb = 0.0
                task.error_message = ""
                task.error_pct = None
                task.size_change_pct = None
                task.size_inflated = False
                task.output_deleted = False
                task.fallback_notice = ""
                self._running_task_ids.add(task.id)
                return task, self._effective_concurrency

        def _execute_single_task(task: QueueTask, started_concurrency: int) -> None:
            nonlocal custom_used
            reserved_key: str | None = None
            try:
                task_options = self._build_task_effective_options(
                    task, global_options_dict, fallback_encoder
                )
                hw_scale_caps = (self._hardware_info or {}).get("hw_scale")
                av1_bframe_caps = (self._hardware_info or {}).get("av1_bframes")
                cpu_avx512 = bool((self._hardware_info or {}).get("cpu_avx512", False))
                logical_cpus, _ = get_logical_cpus()
                with self._lock:
                    plan = build_encode_plan(
                        task.media,
                        task_options,
                        hw_scale_caps=hw_scale_caps,
                        av1_bframe_caps=av1_bframe_caps,
                        cpu_avx512=cpu_avx512,
                        logical_cpus=logical_cpus,
                        reserved_output_paths=set(self._reserved_output_paths),
                    )
                    if plan.is_valid and plan.output_path:
                        reserved_key = os.path.normcase(str(Path(plan.output_path).resolve()))
                        self._reserved_output_paths.add(reserved_key)
                use_custom = (
                    custom_command is not None
                    and not custom_used
                    and (selected_task_id is None or task.id == selected_task_id)
                )

                fallback_cmd: list[str] | None = None
                custom_first_pass: list[str] | None = None
                if use_custom:
                    try:
                        custom_first_pass, cmd = _parse_custom_commands(custom_command)
                        output_path = cmd[-1]
                        custom_used = True
                    except ValueError as exc:
                        with self._lock:
                            task.status = "error"
                            task.error_message = str(exc)
                            self._running_task_ids.discard(task.id)
                        self._emit(
                            "queue_updated",
                            {"tasks": self._snapshot_tasks(), "queue_running": True},
                        )
                        return
                else:
                    if not plan.is_valid:
                        with self._lock:
                            task.status = "error"
                            task.error_message = "；".join(plan.errors)
                            self._running_task_ids.discard(task.id)
                        self._emit(
                            "queue_updated",
                            {"tasks": self._snapshot_tasks(), "queue_running": True},
                        )
                        return
                    cmd = plan.command
                    output_path = plan.output_path
                    fallback_cmd = plan.fallback_command or None

                with self._lock:
                    task.output_path = output_path
                    task.target_size_mb = plan.target_size_mb
                    task.command_used = subprocess.list2cmdline(cmd)
                    task.scale_mode = "none" if use_custom else plan.scale_mode
                    task.scale_filter = "" if use_custom else plan.scale_filter

                self._emit(
                    "queue_updated",
                    {"tasks": self._snapshot_tasks(), "queue_running": True},
                )

                def _on_progress(p: ProgressInfo, tid: str = task.id) -> None:
                    with self._lock:
                        for item in self._tasks:
                            if item.id == tid:
                                item.percent = p.percent
                                item.speed = p.speed
                                item.eta_sec = p.eta_sec
                                item.current_size_mb = p.total_size_mb
                                break
                    self._emit(
                        "task_progress",
                        {
                            "task_id": tid,
                            "percent": p.percent,
                            "speed": p.speed,
                            "eta_sec": p.eta_sec,
                            "current_size_mb": p.total_size_mb,
                            "status": p.status,
                        },
                    )

                def _on_fallback(
                    notice: str,
                    tid: str = task.id,
                    fb_cmd: list[str] | None = fallback_cmd,
                    orig_mode: str = plan.scale_mode,
                ) -> None:
                    actual_notice = (
                        "该片源不支持硬件解码直通，已自动回退软件解码"
                        if orig_mode == "hw_decode"
                        else notice
                    )
                    with self._lock:
                        for item in self._tasks:
                            if item.id == tid:
                                item.scale_mode = "none" if orig_mode == "hw_decode" else "software"
                                item.fallback_notice = actual_notice
                                if fb_cmd:
                                    item.command_used = subprocess.list2cmdline(fb_cmd)
                                break
                    self._emit("task_notice", {"task_id": tid, "message": actual_notice})
                    self._emit(
                        "queue_updated",
                        {"tasks": self._snapshot_tasks(), "queue_running": True},
                    )

                result = self._runner.run(
                    command=cmd,
                    duration_sec=task.media.duration_sec,
                    output_path=output_path,
                    on_progress=_on_progress,
                    throttle_ms=300,
                    fallback_command=fallback_cmd,
                    on_fallback=_on_fallback,
                    task_id=task.id,
                    cpu_affinity=[] if use_custom else plan.affinity_cpus,
                    first_pass_command=custom_first_pass if use_custom else (plan.first_pass_command or None),
                )

                if result.affinity_error:
                    self._emit(
                        "task_notice",
                        {"task_id": task.id, "message": f"CPU 亲和性设置失败：{result.affinity_error}"},
                    )

                degrade_notice = ""
                inflate_notice = ""
                with self._lock:
                    task.elapsed_sec = result.elapsed_sec
                    task.avg_speed = result.avg_speed
                    task.output_size_mb = result.output_size_mb

                    should_degrade = (
                        not result.success
                        and not result.cancelled
                        and not self._abort_requested
                        and started_concurrency > 1
                        and not self._degraded_to_single
                        and result.elapsed_sec < 5.0
                        and result.max_percent <= 0.0
                    )

                    if should_degrade:
                        self._effective_concurrency = 1
                        self._degraded_to_single = True
                        task.status = "pending"
                        task.percent = 0.0
                        task.speed = 0.0
                        task.eta_sec = None
                        task.current_size_mb = 0.0
                        task.error_message = ""
                        degrade_notice = "检测到并发资源受限，已自动降级为单任务顺序压制并重新排队"
                    elif result.cancelled:
                        task.status = "cancelled"
                        task.error_message = "已取消"
                    elif result.success:
                        task.status = "done"
                        task.percent = 100.0
                        task.eta_sec = 0.0
                        if task.target_size_mb and task.target_size_mb > 0:
                            task.error_pct = round(
                                ((result.output_size_mb - task.target_size_mb) / task.target_size_mb) * 100.0,
                                2,
                            )
                        if task.media.file_size_bytes > 0:
                            task.size_change_pct = round(
                                ((result.output_size_bytes - task.media.file_size_bytes) / task.media.file_size_bytes)
                                * 100.0,
                                1,
                            )
                            task.size_inflated = result.output_size_bytes >= task.media.file_size_bytes
                            if task.size_inflated:
                                pct_txt = (
                                    f"+{task.size_change_pct:.1f}%"
                                    if task.size_change_pct > 0
                                    else "未小于原文件"
                                )
                                inflate_notice = (
                                    f"「{task.media.filename}」压制后体积增大"
                                    f"（{task.media.file_size_mb:.2f} MB → {result.output_size_mb:.2f} MB，{pct_txt}），建议保留原文件"
                                )
                    else:
                        task.status = "error"
                        task.error_message = result.error_message

                    self._running_task_ids.discard(task.id)

                if degrade_notice:
                    self._emit("task_notice", {"task_id": task.id, "message": degrade_notice})
                if inflate_notice:
                    self._emit(
                        "task_notice",
                        {"task_id": task.id, "message": inflate_notice, "level": "warn"},
                    )

                self._emit(
                    "queue_updated",
                    {"tasks": self._snapshot_tasks(), "queue_running": True},
                )
            finally:
                with self._lock:
                    self._running_task_ids.discard(task.id)
                    if reserved_key is not None:
                        self._reserved_output_paths.discard(reserved_key)

        def _worker_loop() -> None:
            while True:
                task, started_conc = _claim_next_task()
                if task is None:
                    break
                _execute_single_task(task, started_conc)

        try:
            with self._lock:
                initial_pending = [t for t in self._tasks if t.status == "pending"]
            self._effective_concurrency = self.compute_effective_concurrency(
                initial_pending,
                global_options_dict,
                fallback_encoder,
                custom_command,
            )

            while True:
                with self._lock:
                    if self._abort_requested:
                        break
                    pending_count = sum(1 for t in self._tasks if t.status == "pending")
                    if pending_count == 0:
                        break
                    worker_count = max(1, min(self._effective_concurrency, pending_count))

                if worker_count == 1:
                    _worker_loop()
                else:
                    threads = [
                        threading.Thread(target=_worker_loop, daemon=True)
                        for _ in range(worker_count)
                    ]
                    for th in threads:
                        th.start()
                    for th in threads:
                        th.join()
        finally:
            with self._lock:
                self._queue_running = False
                self._running_task_ids.clear()
                aborted = self._abort_requested
                self._abort_requested = False

            self._emit(
                "queue_finished",
                {
                    "tasks": self._snapshot_tasks(),
                    "queue_running": False,
                    "aborted": aborted,
                },
            )

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        """取消单个任务：若正在执行则仅中止该任务对应的 FFmpeg 进程，不影响其他并行任务。"""
        with self._lock:
            is_running = task_id in self._running_task_ids
            if not is_running:
                for t in self._tasks:
                    if t.id == task_id and t.status == "pending":
                        t.status = "cancelled"
                        t.error_message = "已取消"
                        break
        if is_running:
            self._runner.cancel(task_id)
        else:
            self._emit(
                "queue_updated",
                {"tasks": self._snapshot_tasks(), "queue_running": self._queue_running},
            )
        return {"ok": True}

    def abort_all(self) -> dict[str, Any]:
        """中止所有正在运行的任务并停止整个队列（窗口关闭时亦调用此方法确保无残留 ffmpeg.exe）。"""
        with self._lock:
            self._abort_requested = True
        self._updater.cancel()
        stopped_count = self._runner.cancel_all()
        return {"ok": True, "cancelled_running": stopped_count > 0, "stopped_count": stopped_count}
