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
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import webview

from src.api.tray import WindowTray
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
from src.core.config_store import load_config, update_config_section
from src.core.ffmpeg_health import (
    diagnose_ffmpeg_startup,
    get_managed_motw_summary,
    unblock_managed_ffmpeg,
    verify_managed_ffmpeg_integrity,
)
from src.core.hardware import (
    ProbeCancellation,
    ProbeCancelledError,
    detect_hardware,
    get_hardware_cache_or_skeleton,
    invalidate_hardware_cache,
)
from src.core.planner import (
    ENCODING_PRESETS,
    EncodeOptions,
    build_encode_plan,
    get_source_size_mb,
    get_source_video_bitrate_kbps,
    normalize_device_id,
    normalize_encoding_preset,
    normalize_rate_control,
    normalize_target_control,
    resolve_device_selection,
)
from src.core.probe import AudioStreamInfo, MediaInfo, probe_media
from src.core.runner import FFmpegRunner, ProgressInfo
from src.core.updater import (
    FFmpegUpdater,
    check_ffmpeg_update,
    get_ffmpeg_info,
    invalidate_ffmpeg_version_cache,
)

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv",
    ".ts", ".m2ts", ".mts", ".wmv", ".m4v", ".mpg", ".mpeg",
}

VALID_CONCURRENCY_MODES = {"auto", "1", "2", "3"}
VALID_CLOSE_ACTIONS = {"ask", "tray", "exit"}

DEFAULT_PREFERENCES: dict[str, Any] = {
    "mode": "target_size",
    "target_control": "size",
    "target_size_pct": 50.0,
    "target_bitrate_pct": 50.0,
    "target_value": 2.5,
    "target_unit": "GB",
    "quality": 24,
    "resolution": "original",
    "max_fps": None,
    "audio_mode": "smart",
    "output_dir": "",
    "output_ext": ".mp4",
    "encoder": "",
    "device": "",
    "enable_hw_scale": True,
    "enable_avx512": False,
    "cpu_affinity": [],
    "encoding_preset": "balanced",
    "rate_control": "abr_1pass",
    "concurrency_mode": "auto",
    "theme": "light",
    "close_action": "ask",
}


def _normalize_theme(raw: Any) -> str:
    val = str(raw or "light").strip().lower()
    return val if val in ("light", "dark") else "light"


def _normalize_concurrency_mode(raw: Any) -> str:
    val = str(raw or "auto").strip().lower()
    return val if val in VALID_CONCURRENCY_MODES else "auto"


def _normalize_close_action(raw: Any) -> str:
    val = str(raw or "ask").strip().lower()
    return val if val in VALID_CLOSE_ACTIONS else "ask"


def _normalize_percent(raw: Any, default: float = 50.0) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if val != val:  # NaN
        return default
    return max(1.0, min(100.0, val))


def _normalize_quality(raw: Any, default: int = 24) -> int:
    try:
        val = int(round(float(raw)))
    except (TypeError, ValueError):
        return default
    return max(14, min(36, val))


# 仅压缩目标相关的参数键（独立应用时只操作这些键，绝不影响分辨率/帧率/音频/封装/压制速度等其他参数）
ALL_TARGET_OPTION_KEYS: tuple[str, ...] = (
    "mode",
    "target_control",
    "target_size_pct",
    "target_bitrate_pct",
    "target_value",
    "target_unit",
    "target_size_mb",
    "quality",
)


def _extract_target_options(data: dict[str, Any]) -> dict[str, Any]:
    """仅提取并规范化压缩目标字段（体积/码率模式或画质优先模式）。"""
    mode = str(data.get("mode") or "target_size").strip().lower()
    if mode == "quality":
        return {
            "mode": "quality",
            "quality": _normalize_quality(data.get("quality"), 24),
        }
    return {
        "mode": "target_size",
        "target_control": normalize_target_control(data.get("target_control")),
        "target_size_pct": _normalize_percent(data.get("target_size_pct"), 50.0),
        "target_bitrate_pct": _normalize_percent(data.get("target_bitrate_pct"), 50.0),
    }


# 允许按单个视频独立覆盖的参数键（编码器 encoder、执行设备 device 与输出目录 output_dir 始终保持全队共用）
TASK_OPTION_KEYS: tuple[str, ...] = (
    "mode",
    "target_control",
    "target_size_pct",
    "target_bitrate_pct",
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
    target_control = normalize_target_control(data.get("target_control"))

    target_size_mb: float | None = None
    target_size_pct: float | None = None
    target_bitrate_pct: float | None = None
    target_video_kbps: float | None = None

    if mode == "target_size":
        raw_mb = data.get("target_size_mb")
        raw_size_pct = data.get("target_size_pct")
        raw_br_pct = data.get("target_bitrate_pct")
        raw_video_kbps = data.get("target_video_kbps")

        if target_control == "bitrate" and (
            (raw_br_pct is not None and raw_br_pct != "")
            or (raw_video_kbps is not None and raw_video_kbps != "")
        ):
            if raw_br_pct is not None and raw_br_pct != "":
                try:
                    target_bitrate_pct = float(raw_br_pct)
                except (TypeError, ValueError):
                    target_bitrate_pct = None
            elif raw_video_kbps is not None and raw_video_kbps != "":
                try:
                    target_video_kbps = float(raw_video_kbps)
                except (TypeError, ValueError):
                    target_video_kbps = None
        elif raw_size_pct is not None and raw_size_pct != "":
            try:
                target_size_pct = float(raw_size_pct)
            except (TypeError, ValueError):
                target_size_pct = None
        elif raw_mb is not None and raw_mb != "":
            try:
                target_size_mb = float(raw_mb)
            except (TypeError, ValueError):
                target_size_mb = None
        elif data.get("target_value") not in (None, ""):
            try:
                val = float(data.get("target_value", 2.5))
                unit = str(data.get("target_unit", "GB")).upper()
                target_size_mb = val * 1024.0 if unit == "GB" else val
            except (TypeError, ValueError):
                target_size_mb = None
        else:
            target_size_pct = 50.0

    quality = _normalize_quality(data.get("quality"), 24)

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
        device=normalize_device_id(data.get("device")),
        mode=mode,
        target_size_mb=target_size_mb,
        target_control=target_control,
        target_size_pct=target_size_pct,
        target_bitrate_pct=target_bitrate_pct,
        target_video_kbps=target_video_kbps,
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

    def __init__(self, app_start_perf: float | None = None) -> None:
        self._app_start_perf: float = app_start_perf if app_start_perf is not None else time.perf_counter()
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
        self._exiting = False
        self._allow_close = False
        self._pending_activate = False
        self._tray = WindowTray()
        self._abort_requested = False
        self._running_task_ids: set[str] = set()
        self._reserved_output_paths: set[str] = set()
        self._effective_concurrency: int = 1
        self._degraded_to_single: bool = False
        self._worker_thread: threading.Thread | None = None
        self._hardware_info: dict[str, Any] | None = None
        self._hardware_probing: bool = False
        self._probe_thread: threading.Thread | None = None
        self._probe_cancellation: ProbeCancellation | None = None
        self._probe_generation: int = 0
        self._ffmpeg_info_cache: dict[str, Any] | None = None
        self._startup_metrics: dict[str, Any] = {}
        self._last_diag_warm_ms: float | None = None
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
        """在 WinForms UI 线程安全执行窗口操作；非 WinForms 平台或异常时直接返回 None。"""
        win = self._window
        native = getattr(win, "native", None) if win is not None else None
        if native is None:
            return None
        if getattr(native, "IsDisposed", False) or getattr(native, "Disposing", False):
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

    def _emit_close_dialog(self, error: str = "") -> dict[str, Any]:
        close_action = _normalize_close_action(self._load_preferences().get("close_action"))
        with self._lock:
            running = self._queue_running
        payload: dict[str, Any] = {
            "running": running,
            "tray": os.name == "nt",
            "close_action": close_action,
        }
        if error:
            payload["error"] = error
        self._emit("close_requested", payload)
        return {"ok": True}

    def window_close(self) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False}
        close_action = _normalize_close_action(self._load_preferences().get("close_action"))
        if close_action == "tray" and os.name == "nt":
            res = self.window_to_tray()
            if res.get("ok"):
                return res
            return self._emit_close_dialog("无法创建托盘图标，窗口已保留。")
        if close_action == "exit":
            return self.window_exit(False)
        return self._emit_close_dialog()

    def _on_closing(self) -> bool:
        # 原生关闭事件占用 UI 线程，先否决关闭，再异步通知前端。
        if self._allow_close:
            self._tray.dispose()
            return True
        if self._exiting:
            return False
        threading.Thread(target=self.window_close, daemon=True).start()
        return False

    def _on_closed(self) -> None:
        """窗口关闭后兜底清理托盘图标（幂等）。"""
        self._tray.dispose()

    def activate_existing_window(self) -> dict[str, Any]:
        """响应单实例唤醒信号：恢复托盘/最小化窗口并置顶激活。"""
        with self._lock:
            if self._exiting:
                return {"ok": False, "reason": "exiting"}
            win = self._window
            if win is None or getattr(win, "native", None) is None:
                self._pending_activate = True
                return {"ok": True, "pending": True}

        def _activate(form: Any) -> bool:
            if self._exiting:
                return False
            return bool(self._tray.restore(form))

        return {"ok": bool(self._run_on_native_ui(_activate))}

    def flush_pending_activate(self) -> None:
        """若启动窗口期收到过唤醒请求，在窗口显示后立即补执行一次置顶激活。"""
        with self._lock:
            pending = self._pending_activate
            self._pending_activate = False
        if pending:
            self.activate_existing_window()

    def window_to_tray(self) -> dict[str, Any]:
        def request_exit():
            threading.Thread(target=self.window_exit, daemon=True).start()

        def hide(form):
            return not self._exiting and self._tray.hide(form, request_exit)

        return {"ok": bool(self._run_on_native_ui(hide))}

    def window_exit(self, confirmed: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._exiting or self._window is None:
                return {"ok": False}
            needs_warning = self._queue_running and confirmed is not True
            if not needs_warning:
                self._exiting = True
        if needs_warning:
            return self._emit_close_dialog()
        try:
            self.abort_all()
            self._allow_close = True
            self._window.destroy()
            return {"ok": True}
        except Exception as exc:
            with self._lock:
                self._allow_close = False
                self._exiting = False
                self._runner = FFmpegRunner()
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
        prefs = dict(DEFAULT_PREFERENCES)
        data = load_config()
        saved = data.get("preferences")
        if isinstance(saved, dict):
            prefs.update(saved)
        available_cpus, _ = get_logical_cpus()
        prefs["cpu_affinity"] = normalize_cpu_affinity(prefs.get("cpu_affinity"), available_cpus)
        prefs["encoding_preset"] = normalize_encoding_preset(prefs.get("encoding_preset"))
        prefs["rate_control"] = normalize_rate_control(prefs.get("rate_control"))
        prefs["target_control"] = normalize_target_control(prefs.get("target_control"))
        prefs["target_size_pct"] = _normalize_percent(prefs.get("target_size_pct"), 50.0)
        prefs["target_bitrate_pct"] = _normalize_percent(prefs.get("target_bitrate_pct"), 50.0)
        prefs["quality"] = _normalize_quality(prefs.get("quality"), 24)
        prefs["theme"] = _normalize_theme(prefs.get("theme"))
        prefs["concurrency_mode"] = _normalize_concurrency_mode(prefs.get("concurrency_mode"))
        prefs["close_action"] = _normalize_close_action(prefs.get("close_action"))
        prefs["device"] = normalize_device_id(prefs.get("device"))
        return prefs

    def save_preferences(self, prefs: dict[str, Any]) -> dict[str, Any]:
        available_cpus, _ = get_logical_cpus()

        def _merge(saved_sec: dict[str, Any]) -> dict[str, Any]:
            merged = dict(DEFAULT_PREFERENCES)
            merged.update(saved_sec)
            for key in DEFAULT_PREFERENCES:
                if key in prefs:
                    if key == "concurrency_mode":
                        merged[key] = _normalize_concurrency_mode(prefs[key])
                    elif key == "theme":
                        merged[key] = _normalize_theme(prefs[key])
                    elif key == "close_action":
                        merged[key] = _normalize_close_action(prefs[key])
                    elif key == "device":
                        merged[key] = normalize_device_id(prefs[key])
                    elif key == "cpu_affinity":
                        merged[key] = normalize_cpu_affinity(prefs[key], available_cpus)
                    elif key == "encoding_preset":
                        merged[key] = normalize_encoding_preset(prefs[key])
                    elif key == "rate_control":
                        merged[key] = normalize_rate_control(prefs[key])
                    elif key == "target_control":
                        merged[key] = normalize_target_control(prefs[key])
                    elif key == "target_size_pct":
                        merged[key] = _normalize_percent(prefs[key], 50.0)
                    elif key == "target_bitrate_pct":
                        merged[key] = _normalize_percent(prefs[key], 50.0)
                    elif key == "quality":
                        merged[key] = _normalize_quality(prefs[key], 24)
                    else:
                        merged[key] = prefs[key]
            merged["cpu_affinity"] = normalize_cpu_affinity(merged.get("cpu_affinity"), available_cpus)
            merged["encoding_preset"] = normalize_encoding_preset(merged.get("encoding_preset"))
            merged["rate_control"] = normalize_rate_control(merged.get("rate_control"))
            merged["target_control"] = normalize_target_control(merged.get("target_control"))
            merged["target_size_pct"] = _normalize_percent(merged.get("target_size_pct"), 50.0)
            merged["target_bitrate_pct"] = _normalize_percent(merged.get("target_bitrate_pct"), 50.0)
            merged["quality"] = _normalize_quality(merged.get("quality"), 24)
            merged["theme"] = _normalize_theme(merged.get("theme"))
            merged["concurrency_mode"] = _normalize_concurrency_mode(merged.get("concurrency_mode"))
            merged["close_action"] = _normalize_close_action(merged.get("close_action"))
            merged["device"] = normalize_device_id(merged.get("device"))
            saved_sec.clear()
            saved_sec.update(merged)
            return dict(merged)

        merged = update_config_section("preferences", _merge)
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

    def save_close_action(self, action: str) -> dict[str, Any]:
        """单独持久化关闭按钮行为偏好（ask / tray / exit）。"""
        normalized = _normalize_close_action(action)
        self.save_preferences({"close_action": normalized})
        return {"ok": True, "close_action": normalized}

    def reset_preferences(self) -> dict[str, Any]:
        """将全局偏好恢复为默认值（保留硬件探测缓存，不影响队列中的任务）。"""
        rec_encoder = (self._hardware_info or {}).get("recommended_encoder", "libx265")

        def _reset(saved_sec: dict[str, Any]) -> None:
            prefs = dict(DEFAULT_PREFERENCES)
            prefs["encoding_preset"] = normalize_encoding_preset(prefs["encoding_preset"])
            prefs["encoder"] = rec_encoder
            saved_sec.clear()
            saved_sec.update(prefs)

        update_config_section("preferences", _reset)
        return {
            "ok": True,
            "preferences": self._load_preferences(),
            "encoding_presets": list(ENCODING_PRESETS),
        }

    def _start_background_startup_probes(self, *, probe_hw: bool, probe_ffmpeg: bool) -> None:
        """在后台单实例执行未命中的 FFmpeg 版本读取与完整硬件自检，并通过事件通道回推前端。"""
        with self._lock:
            if probe_hw and self._hardware_probing:
                probe_hw = False
            if not probe_hw and not probe_ffmpeg:
                return
            cancellation: ProbeCancellation | None = None
            gen = self._probe_generation
            if probe_hw:
                self._hardware_probing = True
                self._probe_generation += 1
                gen = self._probe_generation
                cancellation = ProbeCancellation()
                self._probe_cancellation = cancellation

        def _worker() -> None:
            try:
                if probe_ffmpeg:
                    t_ff0 = time.perf_counter()
                    ff_full = get_ffmpeg_info(use_cache=True, allow_probe=True)
                    ff_total_ms = round((time.perf_counter() - t_ff0) * 1000, 1)
                    with self._lock:
                        self._ffmpeg_info_cache = ff_full
                        self._startup_metrics["ffmpeg_version_ms"] = float(ff_full.get("ffmpeg_probe_ms") or 0.0)
                        self._startup_metrics["ffprobe_version_ms"] = float(ff_full.get("ffprobe_probe_ms") or 0.0)
                        self._startup_metrics["ffmpeg_info_total_ms"] = ff_total_ms
                        metrics_snap = dict(self._startup_metrics)
                    self._emit(
                        "ffmpeg_info_ready",
                        {
                            "ok": bool(ff_full.get("available")),
                            "ffmpeg_info": ff_full,
                            "startup_metrics": metrics_snap,
                        },
                    )

                if probe_hw:
                    try:
                        hw_full = detect_hardware(force=False, cancellation=cancellation)
                    except ProbeCancelledError:
                        return
                    except Exception as exc:
                        err_msg = str(exc) or "硬件自检发生未知异常"
                        with self._lock:
                            fallback_hw = dict(self._hardware_info or {})
                            fallback_hw["probing"] = False
                            fallback_hw["probe_error"] = err_msg
                            if not isinstance(fallback_hw.get("gpus"), list):
                                fallback_hw["gpus"] = []
                            if not fallback_hw.get("available_encoders"):
                                fallback_hw["available_encoders"] = ["libx265", "libx264"]
                                fallback_hw["recommended_encoder"] = "libx265"
                            self._hardware_info = fallback_hw
                            self._hardware_probing = False
                            if self._probe_cancellation is cancellation:
                                self._probe_cancellation = None
                            metrics_snap = dict(self._startup_metrics)
                        self._emit(
                            "hardware_ready",
                            {
                                "ok": False,
                                "hardware": fallback_hw,
                                "error": err_msg,
                                "generation": gen,
                                "startup_metrics": metrics_snap,
                            },
                        )
                        return

                    with self._lock:
                        self._hardware_info = hw_full
                        self._hardware_probing = False
                        if self._probe_cancellation is cancellation:
                            self._probe_cancellation = None
                        self._startup_metrics["hw_probe_timings"] = dict(hw_full.get("probe_timings") or {})
                        self._startup_metrics["hw_probe_duration_sec"] = hw_full.get("probe_duration_sec")
                        metrics_snap = dict(self._startup_metrics)

                    self._emit(
                        "hardware_ready",
                        {
                            "ok": True,
                            "hardware": hw_full,
                            "generation": gen,
                            "startup_metrics": metrics_snap,
                        },
                    )
            finally:
                if probe_hw:
                    with self._lock:
                        if self._probe_cancellation is cancellation:
                            self._hardware_probing = False
                            self._probe_cancellation = None

        th = threading.Thread(target=_worker, name="vc-startup-probe", daemon=True)
        with self._lock:
            self._probe_thread = th
        th.start()

    def init_state(self) -> dict[str, Any]:
        """前端启动初始化：零子进程读取硬件/版本缓存与偏好；缓存未命中时立即返回骨架并在后台探测。"""
        t_init0 = time.perf_counter()
        hw, hw_needs_probe, hw_cache_read_ms = get_hardware_cache_or_skeleton()
        ff_info = get_ffmpeg_info(use_cache=True, allow_probe=False)
        ff_needs_probe = bool(ff_info.get("probing"))

        prefs = self._load_preferences()
        prefs["concurrency_mode"] = _normalize_concurrency_mode(prefs.get("concurrency_mode"))
        if not hw_needs_probe:
            # 默认执行设备为 GPU0，并保证编码器属于所选设备（CPU 仅显示 CPU 软编，GPU 仅显示该卡支持的编码器）
            device, encoder = resolve_device_selection(
                prefs.get("device"),
                prefs.get("encoder") or "",
                hw.get("gpus") or [],
                hw.get("available_encoders", []),
            )
            prefs["device"] = device
            prefs["encoder"] = encoder or hw.get("recommended_encoder", "libx265")
        else:
            prefs["device"] = normalize_device_id(prefs.get("device"))
            if not prefs.get("encoder"):
                prefs["encoder"] = hw.get("recommended_encoder", "libx265")

        with self._lock:
            self._hardware_info = hw
            self._ffmpeg_info_cache = ff_info
            tasks_snapshot = [t.to_dict() for t in self._tasks]
            running = self._queue_running
            update_notice = self._startup_update_notice
            self._startup_update_notice = None
            init_state_ms = round((time.perf_counter() - t_init0) * 1000, 2)
            self._startup_metrics = {
                "webview_to_init_ms": round((t_init0 - self._app_start_perf) * 1000, 1),
                "init_state_ms": init_state_ms,
                "app_to_init_done_ms": round((time.perf_counter() - self._app_start_perf) * 1000, 1),
                "app_to_interactive_ms": None,
                "hw_cache_read_ms": hw_cache_read_ms,
                "hw_from_cache": bool(hw.get("from_cache")),
                "hw_probing": bool(hw_needs_probe),
                "ffmpeg_from_cache": bool(ff_info.get("from_cache")),
                "ffmpeg_probing": bool(ff_needs_probe),
                "ffmpeg_version_ms": float(ff_info.get("ffmpeg_probe_ms") or 0.0),
                "ffprobe_version_ms": float(ff_info.get("ffprobe_probe_ms") or 0.0),
                "last_ffmpeg_probe_ms": float(ff_info.get("last_ffmpeg_probe_ms") or 0.0),
                "last_ffprobe_probe_ms": float(ff_info.get("last_ffprobe_probe_ms") or 0.0),
                "init_subprocess_count": 0,
                "hw_probe_timings": dict(hw.get("probe_timings") or {}),
            }
            metrics_snap = dict(self._startup_metrics)

        if hw_needs_probe or ff_needs_probe:
            self._start_background_startup_probes(
                probe_hw=hw_needs_probe,
                probe_ffmpeg=ff_needs_probe,
            )

        return {
            "hostname": socket.gethostname(),
            "hardware": hw,
            "ffmpeg_info": ff_info,
            "app_info": get_app_info(),
            "update_notice": update_notice,
            "preferences": prefs,
            "tasks": tasks_snapshot,
            "queue_running": running,
            "window_state": self.window_get_state(),
            "startup_metrics": metrics_snap,
        }

    def get_hardware_state(self) -> dict[str, Any]:
        """返回当前最新硬件与 FFmpeg 状态快照（供前端兜底同步，避免异步事件丢失）。"""
        with self._lock:
            return {
                "hardware": dict(self._hardware_info) if self._hardware_info else None,
                "hardware_probing": self._hardware_probing,
                "ffmpeg_info": dict(self._ffmpeg_info_cache) if self._ffmpeg_info_cache else None,
                "startup_metrics": dict(self._startup_metrics),
            }

    def get_startup_metrics(self) -> dict[str, Any]:
        """返回本次启动各阶段真实耗时统计（仅内存读取，零子进程）。"""
        with self._lock:
            return dict(self._startup_metrics)

    def report_ui_interactive(self) -> dict[str, Any]:
        """由前端首屏渲染完毕后调用，记录从主程序启动到主界面可交互的真实耗时。"""
        with self._lock:
            if self._startup_metrics.get("app_to_interactive_ms") is None:
                self._startup_metrics["app_to_interactive_ms"] = round(
                    (time.perf_counter() - self._app_start_perf) * 1000, 1
                )
            return {"ok": True, "startup_metrics": dict(self._startup_metrics)}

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
            if self._hardware_probing:
                return {
                    "ok": False,
                    "error": "正在检测本机硬件编码能力，请等待完成后再重启更新。",
                }

            res = launch_staged_update(parent_pid=os.getpid())
            if not res.get("ok"):
                return res
            self._exiting = True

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
                    self._allow_close = True
                    win.destroy()
                except Exception:
                    pass
            # 若 GUI 事件循环未能及时结束，兜底强制退出以释放所有 DLL 文件锁
            _time.sleep(1.5)
            os._exit(0)

        threading.Thread(target=_shutdown_soon, daemon=True).start()
        return res

    def get_ffmpeg_info(self, force_refresh: bool = False) -> dict[str, Any]:
        """读取当前本机 FFmpeg/FFprobe 版本与备份信息（不联网，默认复用版本缓存）。"""
        info = get_ffmpeg_info(use_cache=not bool(force_refresh), allow_probe=True)
        with self._lock:
            self._ffmpeg_info_cache = info
        return info

    def check_ffmpeg_update(self) -> dict[str, Any]:
        """手动联网查询 gyan.dev 最新 FFmpeg 正式版。"""
        return check_ffmpeg_update()

    def start_ffmpeg_update(self) -> dict[str, Any]:
        """后台流式下载、校验并替换 FFmpeg，完成后自动失效缓存并重新检测硬件。"""
        with self._lock:
            if self._queue_running:
                return {"ok": False, "error": "压制队列正在运行中，请等待完成或中止后再更新 FFmpeg。"}
            if self._hardware_probing:
                return {"ok": False, "error": "硬件自检正在进行中，请稍候再更新 FFmpeg。"}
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
                    invalidate_hardware_cache()
                    invalidate_ffmpeg_version_cache()
                    try:
                        hw_refreshed = self._run_hardware_redetect_internal()
                    except Exception as exc:
                        res["warning"] = f"FFmpeg 已更新，但重新检测硬件失败: {exc}"
                ff_latest = get_ffmpeg_info(use_cache=False, allow_probe=True) if res.get("ok") else get_ffmpeg_info()
                with self._lock:
                    self._ffmpeg_info_cache = ff_latest
                payload = {
                    **res,
                    "ffmpeg_info": ff_latest,
                    "hardware": hw_refreshed,
                    "motw_status": res.get("motw_status") or get_managed_motw_summary(),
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
            if self._hardware_probing:
                return {"ok": False, "error": "硬件自检正在进行中，请稍候再回滚 FFmpeg。"}
            if self._updating_ffmpeg:
                return {"ok": False, "error": "FFmpeg 更新正在进行中，无法回滚。"}
            self._updating_ffmpeg = True

        try:
            res = self._updater.rollback()
            hw_refreshed = None
            if res.get("ok"):
                invalidate_hardware_cache()
                invalidate_ffmpeg_version_cache()
                hw_refreshed = self._run_hardware_redetect_internal()
            ff_latest = get_ffmpeg_info(use_cache=False, allow_probe=True) if res.get("ok") else get_ffmpeg_info()
            with self._lock:
                self._ffmpeg_info_cache = ff_latest
            return {
                **res,
                "ffmpeg_info": ff_latest,
                "hardware": hw_refreshed,
                "motw_status": res.get("motw_status") or get_managed_motw_summary(),
            }
        finally:
            with self._lock:
                self._updating_ffmpeg = False

    def get_ffmpeg_health(self, verify_integrity: bool = False) -> dict[str, Any]:
        """获取 FFmpeg 健康与 MotW 概要（默认不触发基准测速与 211 MiB 哈希扫描）。"""
        with self._lock:
            if verify_integrity and self._updating_ffmpeg:
                return {"ok": False, "error": "FFmpeg 正在更新或回滚中，请稍候再校验。"}
            prev_ms = self._last_diag_warm_ms
        return diagnose_ffmpeg_startup(
            run_benchmark=False,
            verify_integrity=bool(verify_integrity),
            previous_warm_ms=prev_ms,
        )

    def verify_ffmpeg_integrity(self) -> dict[str, Any]:
        """用户按需触发 bin/ffmpeg.exe 与 bin/ffprobe.exe 的独立 SHA-256 完整性校验。"""
        with self._lock:
            if self._updating_ffmpeg:
                return {"ok": False, "error": "FFmpeg 正在更新或回滚中，请等待完成后再校验。"}
            ff_cache = dict(self._ffmpeg_info_cache or {})
        cur_versions = {
            "ffmpeg.exe": str(ff_cache.get("version") or ""),
            "ffprobe.exe": str(ff_cache.get("ffprobe_version") or ""),
        }
        integrity = verify_managed_ffmpeg_integrity(current_versions=cur_versions)
        motw = get_managed_motw_summary()
        with self._lock:
            self._startup_metrics["sha256_verify_ms"] = float(integrity.get("total_hash_ms") or 0.0)
        return {
            "ok": True,
            "integrity": integrity,
            "motw": motw,
        }

    def diagnose_ffmpeg_startup(self, verify_integrity: bool = False) -> dict[str, Any]:
        """用户手动触发 FFmpeg/FFprobe 启动耗时诊断（区分冷/热启动、MotW 与终端防护扫描建议）。"""
        with self._lock:
            if self._updating_ffmpeg:
                return {"ok": False, "error": "FFmpeg 正在更新或回滚中，请稍候再诊断。"}
            if self._hardware_probing:
                return {"ok": False, "error": "硬件自检正在进行中，请等待完成后再诊断。"}
            prev_ms = self._last_diag_warm_ms

        report = diagnose_ffmpeg_startup(
            run_benchmark=True,
            verify_integrity=bool(verify_integrity),
            previous_warm_ms=prev_ms,
        )
        warm_ms = report.get("ffmpeg_warm_ms")
        with self._lock:
            if isinstance(warm_ms, (int, float)) and warm_ms > 0:
                self._last_diag_warm_ms = float(warm_ms)
            if report.get("integrity"):
                self._startup_metrics["sha256_verify_ms"] = float(
                    report["integrity"].get("total_hash_ms") or 0.0
                )
        return report

    def unblock_ffmpeg_motw(self) -> dict[str, Any]:
        """用户显式确认后单次解除已通过 SHA-256 校验的 bin/ffmpeg.exe 与 bin/ffprobe.exe 的 MotW 标记。"""
        with self._lock:
            if self._queue_running:
                return {"ok": False, "error": "压制队列正在运行中，请等待完成后再操作。"}
            if self._updating_ffmpeg:
                return {"ok": False, "error": "FFmpeg 正在更新或回滚中，请稍候。"}
            if self._hardware_probing:
                return {"ok": False, "error": "硬件自检正在进行中，请稍候。"}

        res = unblock_managed_ffmpeg()
        self._emit("ffmpeg_health_updated", {"motw": res.get("motw_after"), "integrity": res.get("integrity")})
        return res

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

    def _run_hardware_redetect_internal(self) -> dict[str, Any]:
        """受控执行强制硬件重测（供手动重测与 FFmpeg 更新/回滚复用，支持退出中止）。"""
        cancellation = ProbeCancellation()
        with self._lock:
            self._hardware_probing = True
            self._probe_generation += 1
            gen = self._probe_generation
            self._probe_cancellation = cancellation

        try:
            hw = detect_hardware(force=True, cancellation=cancellation)
            with self._lock:
                self._hardware_info = hw
                self._startup_metrics["hw_probe_timings"] = dict(hw.get("probe_timings") or {})
                self._startup_metrics["hw_probe_duration_sec"] = hw.get("probe_duration_sec")
                metrics_snap = dict(self._startup_metrics)
            self._emit(
                "hardware_ready",
                {
                    "ok": True,
                    "hardware": hw,
                    "generation": gen,
                    "startup_metrics": metrics_snap,
                },
            )
            return hw
        finally:
            with self._lock:
                if self._probe_cancellation is cancellation:
                    self._hardware_probing = False
                    self._probe_cancellation = None

    def redetect_hardware(self) -> dict[str, Any]:
        """强制重新并发探测硬件编码器并刷新缓存（防止与已有自检、队列或 FFmpeg 更新冲突）。"""
        with self._lock:
            if self._hardware_probing:
                return {"ok": False, "busy": True, "error": "硬件自检正在进行中，请勿重复启动。"}
            if self._queue_running:
                return {"ok": False, "busy": True, "error": "压制队列正在运行中，请等待完成后再重新检测硬件。"}
            if self._updating_ffmpeg:
                return {"ok": False, "busy": True, "error": "FFmpeg 正在更新或回滚中，请稍候。"}
        try:
            return self._run_hardware_redetect_internal()
        except ProbeCancelledError:
            return {"ok": False, "cancelled": True, "error": "硬件自检已中止"}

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

    def _clamp_options_to_device(self, options: EncodeOptions) -> EncodeOptions:
        """按当前硬件信息校正执行设备与编码器组合（设备默认 GPU0，编码器必须属于所选设备）。"""
        hw = self._hardware_info or {}
        device, encoder = resolve_device_selection(
            options.device,
            options.encoder,
            hw.get("gpus") or [],
            hw.get("available_encoders") or [],
        )
        options.device = device
        options.encoder = encoder
        return options

    def preview_plan(self, task_id: str | None, options_dict: dict[str, Any]) -> dict[str, Any]:
        """根据当前配置和选中任务（无任务时用 1 小时 10GB 虚拟样本）计算码率与命令预览。"""
        fallback_enc = (self._hardware_info or {}).get("recommended_encoder", "libx265")
        options = self._clamp_options_to_device(_build_options_from_dict(options_dict, fallback_enc))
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
        gpus = (self._hardware_info or {}).get("gpus") or []
        logical_cpus, affinity_note = get_logical_cpus()
        plan = build_encode_plan(
            media,
            options,
            hw_scale_caps=hw_scale_caps,
            av1_bframe_caps=av1_bframe_caps,
            cpu_avx512=cpu_avx512,
            logical_cpus=logical_cpus,
            gpus=gpus,
        )
        res = plan.to_dict()
        res["cpu_avx512"] = cpu_avx512
        res["device"] = options.device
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

        source_size_mb_exact = get_source_size_mb(media)
        source_video_kbps_exact = get_source_video_bitrate_kbps(media, plan.audio_kbps)

        size_change_pct: float | None = None
        if plan.mode == "target_size" and plan.target_size_mb and source_size_mb_exact > 0:
            size_change_pct = round(
                ((plan.target_size_mb - source_size_mb_exact) / source_size_mb_exact) * 100.0,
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
        res["source_size_mb"] = source_size_mb_exact
        res["source_video_bitrate_kbps"] = source_video_kbps_exact
        res["source"] = {
            "filename": media.filename,
            "container": src_container,
            "file_size_mb": source_size_mb_exact,
            "duration_sec": media.duration_sec,
            "width": media.display_width,
            "height": media.display_height,
            "fps": media.fps,
            "video_codec": (media.video_codec or "--").upper(),
            "video_bitrate_kbps": source_video_kbps_exact,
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
            "target_control": plan.target_control,
            "target_size_mb": plan.target_size_mb,
            "target_size_pct": plan.target_size_pct,
            "target_bitrate_pct": plan.target_bitrate_pct,
            "size_change_pct": size_change_pct,
            "target_video_kbps": plan.target_video_kbps,
            "target_video_kbps_exact": plan.target_video_kbps_exact,
            "audio_strategy": plan.audio_strategy,
            "audio_kbps": plan.audio_kbps,
            "scale_mode": plan.scale_mode,
            "scale_filter": plan.scale_filter,
            "av1_bframes_enabled": plan.av1_bframes_enabled,
            "avx512_enabled": plan.avx512_enabled,
            "affinity_cpus": plan.affinity_cpus,
            "device": options.device,
            "gpu_index": plan.gpu_index,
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

    def apply_target_to_task(self, task_id: str, target_dict: dict[str, Any]) -> dict[str, Any]:
        """仅更新当前选中视频的压缩目标（体积/码率及主控方式，或画质目标及模式），不影响其他参数。"""
        target_patch = _extract_target_options(target_dict or {})
        updated_task: dict[str, Any] | None = None
        with self._lock:
            for t in self._tasks:
                if t.id == task_id:
                    if t.status == "running":
                        return {"ok": False, "error": "正在压制的任务无法修改压缩目标。"}
                    merged = dict(t.custom_options) if t.custom_options else {}
                    for k in ALL_TARGET_OPTION_KEYS:
                        merged.pop(k, None)
                    merged.update(target_patch)
                    t.custom_options = merged
                    updated_task = t.to_dict()
                    break
        if updated_task is None:
            return {"ok": False, "error": "未找到指定任务。"}
        return {"ok": True, "task": updated_task, "tasks": self._snapshot_tasks()}

    def apply_target_to_all(self, target_dict: dict[str, Any]) -> dict[str, Any]:
        """将压缩目标应用到全局默认与所有待处理视频（按各自原始体积/码率同比例计算），不影响其他参数。"""
        target_patch = _extract_target_options(target_dict or {})
        applied_count = 0
        with self._lock:
            for t in self._tasks:
                if t.status != "pending":
                    continue
                applied_count += 1
                if t.custom_options:
                    cleaned = {
                        k: v for k, v in t.custom_options.items() if k not in ALL_TARGET_OPTION_KEYS
                    }
                    t.custom_options = cleaned if cleaned else None
        saved = self.save_preferences(target_patch)
        return {
            "ok": True,
            "applied_count": applied_count,
            "preferences": saved.get("preferences", {}),
            "tasks": self._snapshot_tasks(),
        }

    def apply_options_to_all(self, options_dict: dict[str, Any]) -> dict[str, Any]:
        """将传入参数设为全局默认，并显式写入所有待压制视频（按各自原始体积/码率同比例生效），不影响后续新导入视频。"""
        task_opts = _extract_task_options(options_dict or {})
        applied_count = 0
        with self._lock:
            for t in self._tasks:
                if t.status == "pending":
                    t.custom_options = dict(task_opts)
                    applied_count += 1
        saved = self.save_preferences(options_dict)
        tasks_snapshot = self._snapshot_tasks()
        self._emit(
            "queue_updated",
            {"tasks": tasks_snapshot, "queue_running": self._queue_running},
        )
        return {
            "ok": True,
            "applied_count": applied_count,
            "preferences": saved.get("preferences", {}),
            "tasks": tasks_snapshot,
        }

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
            if "mode" in task.custom_options:
                for k in ALL_TARGET_OPTION_KEYS:
                    effective_dict.pop(k, None)
            for key in TASK_OPTION_KEYS:
                if key in task.custom_options:
                    effective_dict[key] = task.custom_options[key]
        return self._clamp_options_to_device(_build_options_from_dict(effective_dict, fallback_encoder))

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
        gpus = (self._hardware_info or {}).get("gpus") or []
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
                gpus=gpus,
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
        require_configured: bool = False,
    ) -> dict[str, Any]:
        """启动后台队列压制（支持自动/手动并发与异常降级）。"""
        with self._lock:
            if self._exiting:
                return {"ok": False, "error": "软件正在退出。"}
            if self._hardware_probing:
                return {"ok": False, "error": "正在检测本机硬件编码能力，请等待自检完成后再开始压制。"}
            if self._updating_ffmpeg:
                return {"ok": False, "error": "正在更新 FFmpeg，请等待更新完成后再开始压制。"}
            if self._queue_running:
                return {"ok": False, "error": "压制队列正在运行中。"}
            pending = [t for t in self._tasks if t.status == "pending"]
            if not pending:
                return {"ok": False, "error": "队列中没有待压制的视频任务。"}
            if require_configured:
                unset_count = sum(1 for t in pending if not t.custom_options)
                if unset_count > 0:
                    return {
                        "ok": False,
                        "error": f"还有 {unset_count} 个视频尚未设置压缩参数，请单独设置或点击右上角「应用到全部」。",
                    }
            self._queue_running = True
            self._abort_requested = False
            self._running_task_ids.clear()
            self._degraded_to_single = False

        hw = self._hardware_info or {}
        fallback_enc = hw.get("recommended_encoder", "libx265")
        global_options_dict = dict(options_dict)
        dev, enc = resolve_device_selection(
            global_options_dict.get("device"),
            global_options_dict.get("encoder") or fallback_enc,
            hw.get("gpus") or [],
            hw.get("available_encoders") or [],
        )
        global_options_dict["device"] = dev
        global_options_dict["encoder"] = enc or fallback_enc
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
                gpus = (self._hardware_info or {}).get("gpus") or []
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
                        gpus=gpus,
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
        """中止所有正在运行的任务、硬件自检子进程并停止整个队列（窗口关闭时亦调用确保无残留进程）。"""
        with self._lock:
            self._abort_requested = True
            probe_cancel = self._probe_cancellation
        if probe_cancel is not None:
            probe_cancel.cancel()
        self._updater.cancel()
        self._app_updater.cancel()
        stopped_count = self._runner.cancel_all(shutdown=self._exiting)
        return {"ok": True, "cancelled_running": stopped_count > 0, "stopped_count": stopped_count}
