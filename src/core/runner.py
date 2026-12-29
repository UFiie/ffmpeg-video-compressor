# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""FFmpeg 子进程调度、-progress 实时解析、全硬件失败回退与安全中止模块。"""

from __future__ import annotations

import subprocess
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from . import get_subprocess_kwargs


@dataclass
class ProgressInfo:
    percent: float
    out_time_sec: float
    speed: float
    eta_sec: float | None
    total_size_bytes: int
    total_size_mb: float
    status: str  # "running" | "done" | "cancelled" | "error"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunResult:
    success: bool
    cancelled: bool
    return_code: int
    output_path: str
    output_size_bytes: int
    output_size_mb: float
    elapsed_sec: float
    avg_speed: float
    error_message: str = ""
    fallback_used: bool = False
    fallback_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


ProgressCallback = Callable[[ProgressInfo], None]
FallbackCallback = Callable[[str], None]


def _inject_progress_flags(command: list[str]) -> list[str]:
    """在 FFmpeg 命令中安全注入 -progress pipe:1 -nostats -y（不重复注入）。"""
    if not command:
        raise ValueError("FFmpeg 命令为空。")

    cmd = list(command)
    inject: list[str] = []
    if "-progress" not in cmd:
        inject.extend(["-progress", "pipe:1"])
    if "-nostats" not in cmd:
        inject.append("-nostats")
    if "-y" not in cmd:
        inject.append("-y")

    return [cmd[0], *inject, *cmd[1:]]


def _parse_speed(raw: str) -> float:
    text = raw.strip().lower().rstrip("x")
    if not text or text == "n/a":
        return 0.0
    try:
        return max(0.0, float(text))
    except ValueError:
        return 0.0


def _parse_int(raw: str, default: int = 0) -> int:
    text = raw.strip()
    if not text or text.upper() == "N/A":
        return default
    try:
        return int(text)
    except ValueError:
        return default


class FFmpegRunner:
    """封装单个 FFmpeg 任务执行、进度流解析、硬件失败回退与安全中止。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._cancelled = False

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.poll() is None

    def cancel(self) -> bool:
        """安全中止当前正在运行的 FFmpeg 进程，确保 Windows 下无残留。"""
        with self._lock:
            self._cancelled = True
            proc = self._process

        if proc is None or proc.poll() is not None:
            return False

        try:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        except OSError:
            pass
        return True

    def _execute_once(
        self,
        command: list[str],
        duration_sec: float,
        out_path: Path,
        on_progress: ProgressCallback | None,
        throttle_ms: int,
        emit_error_progress: bool,
    ) -> RunResult:
        final_cmd = _inject_progress_flags(command)
        stderr_tail: deque[str] = deque(maxlen=60)
        t_start = time.perf_counter()

        proc = subprocess.Popen(
            final_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **get_subprocess_kwargs(),
        )

        with self._lock:
            self._process = proc

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                stripped = line.rstrip()
                if stripped:
                    stderr_tail.append(stripped)

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        out_time_sec = 0.0
        speed = 0.0
        total_size_bytes = 0
        last_emit = 0.0
        throttle_sec = max(0.0, throttle_ms / 1000.0)

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line or "=" not in line:
                    continue

                key, val = line.split("=", 1)
                if key == "out_time_us":
                    us = _parse_int(val, -1)
                    if us >= 0:
                        out_time_sec = us / 1_000_000.0
                elif key == "out_time_ms" and out_time_sec == 0.0:
                    us = _parse_int(val, -1)
                    if us >= 0:
                        out_time_sec = us / 1_000_000.0
                elif key == "speed":
                    speed = _parse_speed(val)
                elif key == "total_size":
                    size = _parse_int(val, -1)
                    if size >= 0:
                        total_size_bytes = size
                elif key == "progress":
                    now = time.perf_counter()
                    is_end = val == "end"
                    if on_progress and (is_end or (now - last_emit) >= throttle_sec):
                        percent = (
                            100.0
                            if is_end
                            else min(99.9, (out_time_sec / duration_sec) * 100.0)
                            if duration_sec > 0
                            else 0.0
                        )
                        eta_sec: float | None = None
                        if is_end:
                            eta_sec = 0.0
                        elif speed > 0 and duration_sec > out_time_sec:
                            eta_sec = round((duration_sec - out_time_sec) / speed, 1)

                        on_progress(
                            ProgressInfo(
                                percent=round(percent, 1),
                                out_time_sec=round(out_time_sec, 2),
                                speed=round(speed, 2),
                                eta_sec=eta_sec,
                                total_size_bytes=total_size_bytes,
                                total_size_mb=round(total_size_bytes / (1024 * 1024), 2),
                                status="done" if is_end else "running",
                            )
                        )
                        last_emit = now

            return_code = proc.wait()
            stderr_thread.join(timeout=2.0)
        finally:
            with self._lock:
                cancelled = self._cancelled
                self._process = None

        elapsed_sec = round(time.perf_counter() - t_start, 2)
        avg_speed = round(duration_sec / elapsed_sec, 2) if elapsed_sec > 0 and duration_sec > 0 else 0.0

        output_size_bytes = out_path.stat().st_size if out_path.is_file() else 0
        output_size_mb = round(output_size_bytes / (1024 * 1024), 2)

        success = (not cancelled) and return_code == 0 and output_size_bytes > 0
        error_message = ""
        if cancelled:
            error_message = "任务已取消"
        elif not success:
            error_message = "\n".join(list(stderr_tail)[-12:]) or f"FFmpeg 退出码 {return_code}"

        if on_progress and (cancelled or (not success and emit_error_progress)):
            on_progress(
                ProgressInfo(
                    percent=round(min(99.9, (out_time_sec / duration_sec) * 100.0), 1)
                    if duration_sec > 0
                    else 0.0,
                    out_time_sec=round(out_time_sec, 2),
                    speed=round(speed, 2),
                    eta_sec=None,
                    total_size_bytes=output_size_bytes,
                    total_size_mb=output_size_mb,
                    status="cancelled" if cancelled else "error",
                )
            )

        return RunResult(
            success=success,
            cancelled=cancelled,
            return_code=return_code,
            output_path=str(out_path),
            output_size_bytes=output_size_bytes,
            output_size_mb=output_size_mb,
            elapsed_sec=elapsed_sec,
            avg_speed=avg_speed,
            error_message=error_message,
        )

    def run(
        self,
        command: list[str],
        duration_sec: float,
        output_path: str | Path,
        on_progress: ProgressCallback | None = None,
        throttle_ms: int = 300,
        fallback_command: list[str] | None = None,
        on_fallback: FallbackCallback | None = None,
    ) -> RunResult:
        """执行 FFmpeg 命令；若全硬件管线非零退出（非用户取消）且存在回退命令，则自动无缝重试一次。"""
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        with self._lock:
            self._cancelled = False

        has_fallback = bool(fallback_command)
        first = self._execute_once(
            command=command,
            duration_sec=duration_sec,
            out_path=out_path,
            on_progress=on_progress,
            throttle_ms=throttle_ms,
            emit_error_progress=not has_fallback,
        )

        if first.success or first.cancelled or not fallback_command:
            return first

        # 清理失败产生的残缺/空输出文件
        try:
            if out_path.is_file():
                out_path.unlink()
        except OSError:
            pass

        if on_fallback:
            on_fallback("该片源已自动回退为软件缩放")

        retry = self._execute_once(
            command=fallback_command,
            duration_sec=duration_sec,
            out_path=out_path,
            on_progress=on_progress,
            throttle_ms=throttle_ms,
            emit_error_progress=True,
        )
        retry.fallback_used = True
        retry.fallback_reason = first.error_message
        return retry
