# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""FFmpeg 子进程调度、-progress 实时解析、多任务并发管理、全硬件失败回退与安全中止模块。"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from . import get_subprocess_kwargs
from .affinity import (
    apply_affinity,
    get_logical_cpus,
    get_process_affinity_cpus,
    normalize_cpu_affinity,
)

_STDERR_ERROR_RE = re.compile(
    r"(?i)\b(?:error|invalid|failed|unable|no such|could not|unsupported|not found|permission denied|cannot allocate)\b"
)
# 2-pass 第一遍仅做复杂度分析，第二遍通常更慢；以第一遍实测耗时为先验估算第二遍耗时
_SECOND_PASS_FACTOR = 2.0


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
    max_percent: float = 0.0
    affinity_error: str = ""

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


def _cleanup_passlog(command: list[str] | None) -> None:
    """清理 2-pass 编码产生的临时统计文件（x264/x265 passlog）。"""
    if not command:
        return
    try:
        idx = command.index("-passlogfile")
        prefix = Path(command[idx + 1])
    except (ValueError, IndexError):
        return
    try:
        for item in prefix.parent.glob(f"{prefix.name}*"):
            if item.is_file():
                item.unlink()
    except OSError:
        pass


def _remove_stale_output(path: Path) -> None:
    """删除本次任务失败/取消后遗留的残缺输出；Windows 上容忍句柄释放延迟。"""
    for _ in range(3):
        try:
            if path.is_file():
                path.unlink()
            return
        except OSError:
            time.sleep(0.1)


def _affinity_poll_interval(elapsed_sec: float) -> float:
    """亲和性守护轮询间隔：x265 初始化窗口高频，稳定后逐步退避。"""
    if elapsed_sec < 3.0:
        return 0.05
    if elapsed_sec < 15.0:
        return 0.2
    return 1.0


def _terminate_process(proc: subprocess.Popen[str]) -> bool:
    """安全中止单个 FFmpeg 子进程：先 terminate，2 秒超时后强制 kill。"""
    if proc.poll() is not None:
        return False
    try:
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
        return True
    except OSError:
        return False


class FFmpegRunner:
    """按 task_id 线程安全管理多个并发 FFmpeg 子进程、进度流解析、失败回退与安全中止。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self._cancelled_ids: set[str] = set()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return any(p.poll() is None for p in self._processes.values())

    @property
    def active_task_ids(self) -> list[str]:
        with self._lock:
            return [tid for tid, p in self._processes.items() if p.poll() is None]

    def cancel(self, task_id: str | None = None) -> bool:
        """安全中止指定 task_id 的 FFmpeg 进程；未传 task_id 时兼容中止全部活跃进程。"""
        if task_id is None:
            return self.cancel_all() > 0

        with self._lock:
            self._cancelled_ids.add(task_id)
            proc = self._processes.get(task_id)

        if proc is None:
            return False
        return _terminate_process(proc)

    def cancel_all(self) -> int:
        """一次性安全中止所有活跃的 FFmpeg 进程，确保全部中止或关闭软件时无残留。"""
        with self._lock:
            tids = list(self._processes.keys())
            for tid in tids:
                self._cancelled_ids.add(tid)
            procs = list(self._processes.values())

        stopped = 0
        # 先向所有进程发 terminate，再等待/必要时 kill，减少多进程串行等待时间
        live: list[subprocess.Popen[str]] = []
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    live.append(proc)
                except OSError:
                    pass

        deadline = time.perf_counter() + 2.0
        for proc in live:
            remaining = max(0.0, deadline - time.perf_counter())
            try:
                proc.wait(timeout=remaining)
                stopped += 1
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                    stopped += 1
                except OSError:
                    pass
            except OSError:
                pass
        return stopped

    def _execute_once(
        self,
        task_id: str,
        command: list[str],
        duration_sec: float,
        out_path: Path,
        on_progress: ProgressCallback | None,
        throttle_ms: int,
        emit_error_progress: bool,
        cpu_affinity: list[int] | None = None,
        check_output: bool = True,
    ) -> RunResult:
        with self._lock:
            if task_id in self._cancelled_ids:
                return RunResult(
                    success=False,
                    cancelled=True,
                    return_code=-1,
                    output_path=str(out_path),
                    output_size_bytes=0,
                    output_size_mb=0.0,
                    elapsed_sec=0.0,
                    avg_speed=0.0,
                    error_message="任务已取消",
                    max_percent=0.0,
                )

        final_cmd = _inject_progress_flags(command)
        stderr_tail: deque[str] = deque(maxlen=60)
        stderr_errors: deque[str] = deque(maxlen=30)
        t_start = time.perf_counter()
        affinity_error = ""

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
            if task_id in self._cancelled_ids:
                # 防止在 Popen 创建窗口期收到取消信号导致漏杀
                early_cancel = True
            else:
                self._processes[task_id] = proc
                early_cancel = False

        if early_cancel:
            _terminate_process(proc)
            return RunResult(
                success=False,
                cancelled=True,
                return_code=-1,
                output_path=str(out_path),
                output_size_bytes=0,
                output_size_mb=0.0,
                elapsed_sec=round(time.perf_counter() - t_start, 2),
                avg_speed=0.0,
                error_message="任务已取消",
                max_percent=0.0,
                affinity_error=affinity_error,
            )

        affinity_stop = threading.Event()
        if cpu_affinity:
            available_cpus, _ = get_logical_cpus()
            _, affinity_error = apply_affinity(proc, cpu_affinity, available_cpus)
            if not affinity_error and os.name == "nt":
                # libx265 初始化线程池时会用整个 NUMA 节点的掩码调用
                # SetThreadGroupAffinity，Windows 会因此自动放大进程亲和性掩码。
                # 先读当前掩码做检测，仅在偏离目标集合时重申，避免无谓的写调用。
                target_mask = set(normalize_cpu_affinity(cpu_affinity, available_cpus))

                def _maintain_affinity() -> None:
                    start = time.perf_counter()
                    while True:
                        if affinity_stop.wait(_affinity_poll_interval(time.perf_counter() - start)):
                            break
                        if proc.poll() is not None:
                            break
                        current = get_process_affinity_cpus(proc)
                        if current is None or set(current) != target_mask:
                            apply_affinity(proc, cpu_affinity, available_cpus)

                threading.Thread(target=_maintain_affinity, daemon=True).start()

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                stripped = line.rstrip()
                if not stripped:
                    continue
                stderr_tail.append(stripped)
                if _STDERR_ERROR_RE.search(stripped) and stripped not in stderr_errors:
                    stderr_errors.append(stripped)

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        out_time_sec = 0.0
        speed = 0.0
        total_size_bytes = 0
        max_percent = 0.0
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
                    percent = (
                        100.0
                        if is_end
                        else min(99.9, (out_time_sec / duration_sec) * 100.0)
                        if duration_sec > 0
                        else 0.0
                    )
                    if percent > max_percent:
                        max_percent = percent

                    if on_progress and (is_end or (now - last_emit) >= throttle_sec):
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
            affinity_stop.set()
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            with self._lock:
                cancelled = task_id in self._cancelled_ids
                self._processes.pop(task_id, None)

        elapsed_sec = round(time.perf_counter() - t_start, 2)
        avg_speed = round(duration_sec / elapsed_sec, 2) if elapsed_sec > 0 and duration_sec > 0 else 0.0

        output_size_bytes = out_path.stat().st_size if out_path.is_file() else 0
        output_size_mb = round(output_size_bytes / (1024 * 1024), 2)

        success = (
            (not cancelled)
            and return_code == 0
            and (not check_output or output_size_bytes > 0)
        )
        error_message = ""
        if cancelled:
            error_message = "任务已取消"
        elif not success:
            # 优先保留根因错误行，避免被 FFmpeg 的 banner / 次生警告淹没
            lines = list(stderr_errors)[-6:] or list(stderr_tail)[-8:]
            error_message = "\n".join(lines) or f"FFmpeg 退出码 {return_code}"
            if lines:
                error_message += f"\n（FFmpeg 退出码 {return_code}）"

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
            max_percent=round(max_percent, 1),
            affinity_error=affinity_error,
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
        task_id: str = "default",
        cpu_affinity: list[int] | None = None,
        first_pass_command: list[str] | None = None,
    ) -> RunResult:
        """执行 FFmpeg 命令；支持 2-pass 前置分析遍与全硬件失败回退。"""
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        pre_existed = out_path.is_file()

        with self._lock:
            self._cancelled_ids.discard(task_id)

        prepass_elapsed = 0.0
        prepass_affinity_error = ""
        result: RunResult | None = None
        try:
            if first_pass_command:
                prepass_start = time.perf_counter()
                prepass_eta_ema: float | None = None

                def _prepass_progress(info: ProgressInfo) -> None:
                    nonlocal prepass_eta_ema
                    if on_progress is None:
                        return
                    eta_sec = None
                    if info.status not in ("cancelled", "error"):
                        if info.eta_sec is not None:
                            # 总剩余 = 第一遍剩余 + 预估第二遍耗时（第一遍总耗时 × 经验系数）
                            first_total_est = (time.perf_counter() - prepass_start) + info.eta_sec
                            raw_eta = info.eta_sec + first_total_est * _SECOND_PASS_FACTOR
                            prepass_eta_ema = (
                                raw_eta
                                if prepass_eta_ema is None
                                else prepass_eta_ema * 0.7 + raw_eta * 0.3
                            )
                        eta_sec = round(prepass_eta_ema, 1) if prepass_eta_ema is not None else None
                    elif info.eta_sec is not None:
                        eta_sec = round(info.eta_sec, 1)
                    on_progress(
                        ProgressInfo(
                            percent=round(info.percent * 0.15, 1),
                            out_time_sec=info.out_time_sec,
                            speed=info.speed,
                            eta_sec=eta_sec,
                            total_size_bytes=0,
                            total_size_mb=0.0,
                            status=info.status
                            if info.status in ("cancelled", "error")
                            else "running",
                        )
                    )

                prepass = self._execute_once(
                    task_id=task_id,
                    command=first_pass_command,
                    duration_sec=duration_sec,
                    out_path=out_path,
                    on_progress=_prepass_progress,
                    throttle_ms=throttle_ms,
                    emit_error_progress=True,
                    cpu_affinity=cpu_affinity,
                    check_output=False,
                )
                prepass_elapsed = prepass.elapsed_sec
                prepass_affinity_error = prepass.affinity_error
                if not prepass.success:
                    result = prepass
                    return result

                second_speed_ema: float | None = None

                def _second_pass_progress(info: ProgressInfo) -> None:
                    nonlocal second_speed_ema
                    if on_progress is None:
                        return
                    if info.status == "running" and info.speed > 0:
                        second_speed_ema = (
                            info.speed
                            if second_speed_ema is None
                            else second_speed_ema * 0.7 + info.speed * 0.3
                        )
                    speed = second_speed_ema or info.speed
                    eta_sec = info.eta_sec
                    if info.status == "running" and speed > 0 and duration_sec > info.out_time_sec:
                        eta_sec = round((duration_sec - info.out_time_sec) / speed, 1)
                    on_progress(
                        ProgressInfo(
                            percent=round(15.0 + info.percent * 0.85, 1),
                            out_time_sec=info.out_time_sec,
                            speed=round(speed, 2),
                            eta_sec=eta_sec,
                            total_size_bytes=info.total_size_bytes,
                            total_size_mb=info.total_size_mb,
                            status=info.status,
                        )
                    )

                main_progress: ProgressCallback | None = _second_pass_progress
            else:
                main_progress = on_progress

            has_fallback = bool(fallback_command)
            first = self._execute_once(
                task_id=task_id,
                command=command,
                duration_sec=duration_sec,
                out_path=out_path,
                on_progress=main_progress,
                throttle_ms=throttle_ms,
                emit_error_progress=not has_fallback,
                cpu_affinity=cpu_affinity,
            )
            if prepass_elapsed > 0:
                first.elapsed_sec = round(first.elapsed_sec + prepass_elapsed, 2)
                first.avg_speed = (
                    round(duration_sec / first.elapsed_sec, 2)
                    if first.elapsed_sec > 0 and duration_sec > 0
                    else 0.0
                )
                first.affinity_error = prepass_affinity_error or first.affinity_error

            if first.success or first.cancelled or not fallback_command:
                result = first
                return result

            # 清理失败产生的残缺/空输出文件
            try:
                if out_path.is_file():
                    out_path.unlink()
            except OSError:
                pass

            if on_fallback:
                on_fallback("该片源已自动回退为软件缩放")

            retry = self._execute_once(
                task_id=task_id,
                command=fallback_command,
                duration_sec=duration_sec,
                out_path=out_path,
                on_progress=on_progress,
                throttle_ms=throttle_ms,
                emit_error_progress=True,
                cpu_affinity=cpu_affinity,
            )
            retry.fallback_used = True
            retry.fallback_reason = first.error_message
            retry.affinity_error = first.affinity_error or retry.affinity_error
            result = retry
            return result
        finally:
            _cleanup_passlog(first_pass_command)
            # 本次新建的输出若未成功则清理残片；若运行前已存在同名文件则不误删
            if result is not None and not result.success and not pre_existed:
                _remove_stale_output(out_path)
            with self._lock:
                self._cancelled_ids.discard(task_id)
                self._processes.pop(task_id, None)
