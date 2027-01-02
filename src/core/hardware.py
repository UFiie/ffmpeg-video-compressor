# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""硬件编码器与硬件缩放滤镜并发自检及按主机名缓存模块。"""

from __future__ import annotations

import ctypes
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import get_subprocess_kwargs, resolve_binary
from .affinity import affinity_supported, get_cpu_core_types, get_logical_cpus
from .config_store import get_config_path, load_config, update_config_section

# 缓存结构版本号：新增硬件能力字段或调整探测参数时递增，自动触发旧 config.json 重测
CACHE_SCHEMA_VERSION = 4
# AVX-512 实测逻辑版本号：探测命令变更时递增
AVX512_PROBE_LOGIC_VERSION = 1

# 按优先级排列的探测清单：(encoder, vendor, codec, is_hardware)
ENCODER_SPECS: list[tuple[str, str, str, bool]] = [
    ("hevc_nvenc", "nvidia", "hevc", True),
    ("av1_nvenc", "nvidia", "av1", True),
    ("h264_nvenc", "nvidia", "h264", True),
    ("hevc_amf", "amd", "hevc", True),
    ("av1_amf", "amd", "av1", True),
    ("h264_amf", "amd", "h264", True),
    ("hevc_qsv", "intel", "hevc", True),
    ("av1_qsv", "intel", "av1", True),
    ("h264_qsv", "intel", "h264", True),
    ("libx265", "cpu", "hevc", False),
    ("libx264", "cpu", "h264", False),
]

ENCODER_META: dict[str, dict[str, Any]] = {
    enc: {"encoder": enc, "vendor": vendor, "codec": codec, "is_hardware": is_hw}
    for enc, vendor, codec, is_hw in ENCODER_SPECS
}

# PCI Vendor ID -> 编码器阵营映射（仅用于物理 GPU 厂商预过滤，绝不跨编码器推断能力）
_PCI_VENDOR_MAP: dict[str, str] = {
    "10DE": "nvidia",
    "1002": "amd",
    "1022": "amd",
    "8086": "intel",
}

# 各硬编阵营对应的全硬件零拷贝解码+缩放探测配置
# candidates 格式: (filter_name, filter_expr, hwaccel, hwaccel_output_format)
HW_SCALE_PROBES: dict[str, dict[str, Any]] = {
    "nvenc": {
        "hwaccel": "cuda",
        "hwaccel_output_format": "cuda",
        "candidates": [
            ("scale_cuda", "scale_cuda=640:360", "cuda", "cuda"),
        ],
        "encoders": ["hevc_nvenc", "av1_nvenc", "h264_nvenc"],
    },
    "qsv": {
        "hwaccel": "qsv",
        "hwaccel_output_format": "qsv",
        "candidates": [
            ("scale_qsv", "scale_qsv=w=640:h=360", "qsv", "qsv"),
            ("vpp_qsv", "vpp_qsv=w=640:h=360", "qsv", "qsv"),
        ],
        "encoders": ["hevc_qsv", "av1_qsv", "h264_qsv"],
    },
    "amf": {
        "hwaccel": "amf",
        "hwaccel_output_format": "amf",
        "candidates": [
            ("vpp_amf", "vpp_amf=w=640:h=360", "amf", "amf"),
            ("vpp_amf", "vpp_amf=w=640:h=360", "d3d11va", "d3d11"),
        ],
        "encoders": ["hevc_amf", "av1_amf", "h264_amf"],
    },
}

# AV1 硬件编码器 B 帧能力探测参数（通过 0.2s 虚拟帧实测，避免不支持的架构报错）
AV1_BFRAME_PROBES: dict[str, list[str]] = {
    "av1_amf": ["-max_b_frames", "3", "-bf", "2"],
    "av1_nvenc": ["-bf", "3"],
}


class ProbeCancelledError(Exception):
    """硬件探测被外部取消（如程序关闭）时抛出的内部异常。"""


class ProbeCancellation:
    """追踪并安全中止正在执行的所有硬件探测 FFmpeg 子进程，防止窗口关闭后残留后台进程。"""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen[str]] = set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def register(self, proc: subprocess.Popen[str]) -> None:
        terminate_now = False
        with self._lock:
            if self._event.is_set():
                terminate_now = True
            else:
                self._procs.add(proc)
        if terminate_now:
            self._kill_proc(proc)

    def unregister(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            self._procs.discard(proc)

    @staticmethod
    def _kill_proc(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=0.5)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass

    def cancel(self) -> int:
        self._event.set()
        with self._lock:
            procs = list(self._procs)
        killed = 0
        for proc in procs:
            if proc.poll() is None:
                killed += 1
            self._kill_proc(proc)
        return killed


def get_binary_fingerprint(binary_path: str | Path | None) -> dict[str, Any] | None:
    """读取可执行文件的路径/大小/修改时间指纹（仅用于性能缓存失效判断，不可用于安全校验）。"""
    if not binary_path:
        return None
    try:
        p = Path(binary_path).resolve()
        st = p.stat()
        return {
            "path": os.path.normcase(str(p)),
            "size": int(st.st_size),
            "mtime_ns": int(st.st_mtime_ns),
        }
    except OSError:
        return None


def _run_cancellable_probe(
    cmd: list[str],
    timeout_sec: float,
    cancellation: ProbeCancellation | None = None,
) -> tuple[int, str, float, bool]:
    """执行单次探测命令；返回 (returncode, stderr_text, elapsed_ms, timed_out)。"""
    if cancellation is not None and cancellation.is_cancelled():
        raise ProbeCancelledError("硬件探测已取消")

    t0 = time.perf_counter()
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **get_subprocess_kwargs(),
        )
        if cancellation is not None:
            cancellation.register(proc)
            if cancellation.is_cancelled():
                raise ProbeCancelledError("硬件探测已取消")

        try:
            _, stderr = proc.communicate(timeout=timeout_sec)
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            if cancellation is not None and cancellation.is_cancelled():
                raise ProbeCancelledError("硬件探测已取消")
            return proc.returncode or 0, stderr or "", elapsed_ms, False
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                _, stderr = proc.communicate(timeout=1.5)
            except Exception:
                stderr = ""
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            if cancellation is not None and cancellation.is_cancelled():
                raise ProbeCancelledError("硬件探测已取消")
            return -1, stderr or "", elapsed_ms, True
    finally:
        if proc is not None and cancellation is not None:
            cancellation.unregister(proc)


def detect_physical_gpu_vendors() -> tuple[set[str] | None, float, str]:
    """通过 Windows SetupAPI 枚举当前存在的物理显示设备厂商（零子进程）；异常或空结果返回 None 以回退全量探测。"""
    t0 = time.perf_counter()
    if os.name != "nt":
        return None, round((time.perf_counter() - t0) * 1000, 2), "unsupported_os"

    try:
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class _SP_DEVINFO_DATA(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("ClassGuid", _GUID),
                ("DevInst", wintypes.DWORD),
                ("Reserved", ctypes.c_void_p),
            ]

        # GUID_DEVCLASS_DISPLAY = {4d36e968-e325-11ce-bfc1-08002be10318}
        guid_display = _GUID(
            0x4D36E968,
            0xE325,
            0x11CE,
            (ctypes.c_ubyte * 8)(0xBF, 0xC1, 0x08, 0x00, 0x2B, 0xE1, 0x03, 0x18),
        )
        DIGCF_PRESENT = 0x00000002
        SPDRP_HARDWAREID = 0x00000001
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        setupapi = ctypes.windll.setupapi
        setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(_GUID),
            wintypes.LPCWSTR,
            wintypes.HWND,
            wintypes.DWORD,
        ]
        setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        setupapi.SetupDiEnumDeviceInfo.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_SP_DEVINFO_DATA),
        ]
        setupapi.SetupDiEnumDeviceInfo.restype = wintypes.BOOL
        setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_SP_DEVINFO_DATA),
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL
        setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
        setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

        hdev = setupapi.SetupDiGetClassDevsW(ctypes.byref(guid_display), None, None, DIGCF_PRESENT)
        if not hdev or hdev == INVALID_HANDLE_VALUE:
            return None, round((time.perf_counter() - t0) * 1000, 2), "setupapi_invalid_handle"

        vendors: set[str] = set()
        try:
            idx = 0
            while True:
                dev_info = _SP_DEVINFO_DATA()
                dev_info.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
                if not setupapi.SetupDiEnumDeviceInfo(hdev, idx, ctypes.byref(dev_info)):
                    break
                idx += 1
                buf = ctypes.create_unicode_buffer(2048)
                req_size = wintypes.DWORD(0)
                if setupapi.SetupDiGetDeviceRegistryPropertyW(
                    hdev,
                    ctypes.byref(dev_info),
                    SPDRP_HARDWAREID,
                    None,
                    buf,
                    ctypes.sizeof(buf),
                    ctypes.byref(req_size),
                ):
                    raw = ctypes.wstring_at(buf, max(0, req_size.value // 2))
                    for hwid in raw.split("\0"):
                        if not hwid:
                            continue
                        m = re.search(r"VEN_([0-9A-Fa-f]{4})", hwid)
                        if m:
                            vendor = _PCI_VENDOR_MAP.get(m.group(1).upper())
                            if vendor:
                                vendors.add(vendor)
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(hdev)

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        if not vendors:
            # 未识别到任何已知独立/核显厂商（如虚拟显卡或异常驱动），回退全量探测以保证准确性
            return None, elapsed_ms, "setupapi_empty_fallback"
        return vendors, elapsed_ms, "windows_setupapi"
    except Exception:
        return None, round((time.perf_counter() - t0) * 1000, 2), "setupapi_error_fallback"


def _probe_single_encoder(
    ffmpeg_path: str,
    encoder: str,
    timeout_sec: float = 8.0,
    cancellation: ProbeCancellation | None = None,
) -> dict[str, Any]:
    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=1280x720:d=0.1",
        "-c:v",
        encoder,
    ]
    # QSV 探测显式指定 nv12，避免部分 Intel 驱动因默认像素格式报错
    if encoder.endswith("_qsv"):
        cmd.extend(["-pix_fmt", "nv12"])
    cmd.extend(["-f", "null", "-"])

    try:
        rc, stderr, elapsed_ms, timed_out = _run_cancellable_probe(cmd, timeout_sec, cancellation)
        if timed_out:
            available = False
            error_msg = f"probe timeout ({timeout_sec}s)"
        else:
            available = rc == 0
            error_msg = (
                ""
                if available
                else (stderr.strip().splitlines()[-1] if stderr.strip() else f"exit {rc}")
            )
    except OSError as exc:
        elapsed_ms = 0.0
        available = False
        error_msg = str(exc)

    meta = ENCODER_META[encoder]
    return {
        "encoder": encoder,
        "vendor": meta["vendor"],
        "codec": meta["codec"],
        "is_hardware": meta["is_hardware"],
        "available": available,
        "elapsed_ms": elapsed_ms,
        "error": error_msg,
    }


def _create_tiny_h264_probe_clip(
    ffmpeg_path: str,
    clip_path: Path,
    timeout_sec: float = 5.0,
    cancellation: ProbeCancellation | None = None,
) -> bool:
    """生成 0.1s 1280x720 极小 H.264 临时片段，用于实测全硬件解码+缩放零拷贝管线。"""
    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=1280x720:d=0.1",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        str(clip_path),
    ]
    try:
        rc, _, _, timed_out = _run_cancellable_probe(cmd, timeout_sec, cancellation)
        return (not timed_out) and rc == 0 and clip_path.is_file() and clip_path.stat().st_size > 0
    except OSError:
        return False


def _probe_vendor_hw_scale(
    ffmpeg_path: str,
    vendor_key: str,
    available_encoders: set[str],
    clip_path: Path | None,
    timeout_sec: float = 8.0,
    cancellation: ProbeCancellation | None = None,
) -> tuple[dict[str, Any], int]:
    spec = HW_SCALE_PROBES[vendor_key]
    encoder = next((e for e in spec["encoders"] if e in available_encoders), None)

    base_res = {
        "available": False,
        "filter": None,
        "hwaccel": spec["hwaccel"],
        "hwaccel_output_format": spec["hwaccel_output_format"],
        "encoder": encoder,
        "elapsed_ms": 0.0,
        "error": "",
    }

    if encoder is None:
        base_res["error"] = "本机无该阵营可用硬件编码器"
        return base_res, 0

    if clip_path is None or not clip_path.is_file():
        base_res["error"] = "无法生成硬件缩放探针样本"
        return base_res, 0

    last_error = ""
    total_ms = 0.0
    procs_used = 0
    for filter_name, filter_expr, hwaccel, hwaccel_fmt in spec["candidates"]:
        cmd = [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-hwaccel",
            hwaccel,
            "-hwaccel_output_format",
            hwaccel_fmt,
            "-i",
            str(clip_path),
            "-vf",
            filter_expr,
            "-c:v",
            encoder,
            "-f",
            "null",
            "-",
        ]
        procs_used += 1
        try:
            rc, stderr, elapsed_ms, timed_out = _run_cancellable_probe(cmd, timeout_sec, cancellation)
            total_ms += elapsed_ms
            if timed_out:
                last_error = f"probe timeout ({timeout_sec}s)"
                continue
            if rc == 0:
                base_res["available"] = True
                base_res["filter"] = filter_name
                base_res["hwaccel"] = hwaccel
                base_res["hwaccel_output_format"] = hwaccel_fmt
                base_res["elapsed_ms"] = round(total_ms, 1)
                base_res["error"] = ""
                return base_res, procs_used
            last_error = stderr.strip().splitlines()[-1] if stderr.strip() else f"exit {rc}"
        except OSError as exc:
            last_error = str(exc)

    base_res["elapsed_ms"] = round(total_ms, 1)
    base_res["error"] = last_error or "硬件缩放滤镜不可用"
    return base_res, procs_used


def _probe_all_hw_scales(
    ffmpeg_path: str,
    available_encoders: list[str],
    timeout_sec: float = 8.0,
    cancellation: ProbeCancellation | None = None,
) -> tuple[dict[str, dict[str, Any]], int]:
    avail_set = set(available_encoders)
    active_vendors = [
        vk for vk, spec in HW_SCALE_PROBES.items()
        if any(enc in avail_set for enc in spec["encoders"])
    ]

    if not active_vendors:
        out = {}
        for vk in HW_SCALE_PROBES:
            res, _ = _probe_vendor_hw_scale(ffmpeg_path, vk, avail_set, None, timeout_sec, cancellation)
            out[vk] = res
        return out, 0

    total_procs = 0
    with tempfile.TemporaryDirectory(prefix="vc_hwscale_") as tmpdir:
        clip_path = Path(tmpdir) / "probe_256.mp4"
        total_procs += 1
        clip_ok = _create_tiny_h264_probe_clip(ffmpeg_path, clip_path, cancellation=cancellation)
        valid_clip = clip_path if clip_ok else None

        results: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=len(HW_SCALE_PROBES)) as executor:
            futures = {
                executor.submit(
                    _probe_vendor_hw_scale,
                    ffmpeg_path,
                    vk,
                    avail_set,
                    valid_clip,
                    timeout_sec,
                    cancellation,
                ): vk
                for vk in HW_SCALE_PROBES
            }
            for future in as_completed(futures):
                vk = futures[future]
                res, used = future.result()
                results[vk] = res
                total_procs += used

    return {vk: results[vk] for vk in HW_SCALE_PROBES}, total_procs


def _probe_single_av1_bframe(
    ffmpeg_path: str,
    encoder: str,
    bframe_args: list[str],
    available_encoders: set[str],
    timeout_sec: float = 8.0,
    cancellation: ProbeCancellation | None = None,
) -> tuple[dict[str, Any], int]:
    if encoder not in available_encoders:
        return {
            "available": False,
            "args": [],
            "elapsed_ms": 0.0,
            "error": "本机无该 AV1 硬件编码器",
        }, 0

    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=1280x720:d=0.2",
        "-c:v",
        encoder,
        *bframe_args,
        "-f",
        "null",
        "-",
    ]
    try:
        rc, stderr, elapsed_ms, timed_out = _run_cancellable_probe(cmd, timeout_sec, cancellation)
        if timed_out:
            ok = False
            err = f"probe timeout ({timeout_sec}s)"
        else:
            ok = rc == 0
            err = "" if ok else (stderr.strip().splitlines()[-1] if stderr.strip() else f"exit {rc}")
    except OSError as exc:
        elapsed_ms = 0.0
        ok = False
        err = str(exc)

    return {
        "available": ok,
        "args": list(bframe_args) if ok else [],
        "elapsed_ms": elapsed_ms,
        "error": err,
    }, 1


def _probe_all_av1_bframes(
    ffmpeg_path: str,
    available_encoders: list[str],
    timeout_sec: float = 8.0,
    cancellation: ProbeCancellation | None = None,
) -> tuple[dict[str, dict[str, Any]], int]:
    avail_set = set(available_encoders)
    results: dict[str, dict[str, Any]] = {}
    total_procs = 0
    with ThreadPoolExecutor(max_workers=len(AV1_BFRAME_PROBES)) as executor:
        futures = {
            executor.submit(
                _probe_single_av1_bframe,
                ffmpeg_path,
                enc,
                args,
                avail_set,
                timeout_sec,
                cancellation,
            ): enc
            for enc, args in AV1_BFRAME_PROBES.items()
        }
        for future in as_completed(futures):
            enc = futures[future]
            res, used = future.result()
            results[enc] = res
            total_procs += used
    return {enc: results[enc] for enc in AV1_BFRAME_PROBES}, total_procs


def _select_recommended_encoder(available_encoders: list[str]) -> str:
    """默认优先选中本机可用的 hevc_* 硬编，其次其他硬编，最后 CPU 兜底。"""
    for enc in available_encoders:
        meta = ENCODER_META.get(enc)
        if meta and meta["is_hardware"] and meta["codec"] == "hevc":
            return enc
    for enc in available_encoders:
        meta = ENCODER_META.get(enc)
        if meta and meta["is_hardware"]:
            return enc
    if available_encoders:
        return available_encoders[0]
    return "libx265"


# Windows Kernel32 IsProcessorFeaturePresent 的 PF_AVX512F_INSTRUCTIONS_AVAILABLE 常量
PF_AVX512F_INSTRUCTIONS_AVAILABLE = 41


def _cpu_reports_avx512() -> tuple[bool, str]:
    """通过系统 API / CPU 标志位判断 CPU 与操作系统是否已启用 AVX-512。"""
    if os.name == "nt":
        try:
            is_present = ctypes.windll.kernel32.IsProcessorFeaturePresent
            is_present.argtypes = [ctypes.c_uint32]
            is_present.restype = ctypes.c_bool
            return bool(is_present(PF_AVX512F_INSTRUCTIONS_AVAILABLE)), "windows_api"
        except (AttributeError, OSError):
            return False, "windows_api_unavailable"

    if os.name == "posix":
        cpuinfo = Path("/proc/cpuinfo")
        if cpuinfo.is_file():
            try:
                for line in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.startswith("flags"):
                        flags = set(line.split(":", 1)[1].split())
                        return {"avx512f", "avx512bw", "avx512vl", "avx512dq"}.issubset(flags), "proc_cpuinfo"
            except OSError:
                pass
        return False, "proc_cpuinfo_unavailable"

    return False, "unknown_platform"


def _is_avx512_cache_valid(
    cached_info: Any,
    *,
    cpu_ok: bool,
    method: str,
    ffmpeg_fp: dict[str, Any] | None,
) -> bool:
    """判断已缓存的 AVX-512 实测结果是否仍有效（支持 CPU/OS/FFmpeg 指纹/逻辑版本校验）。"""
    if not cpu_ok:
        return True
    if not isinstance(cached_info, dict):
        return False
    if cached_info.get("cpu_supported") is not True:
        return False
    if cached_info.get("method") != method:
        return False
    if cached_info.get("probe_logic_version") != AVX512_PROBE_LOGIC_VERSION:
        return False
    if ffmpeg_fp is None:
        return False
    return cached_info.get("ffmpeg_fingerprint") == ffmpeg_fp


def detect_cpu_avx512(
    ffmpeg_path: str,
    timeout_sec: float = 8.0,
    cancellation: ProbeCancellation | None = None,
) -> dict[str, Any]:
    """检测 CPU 是否支持 AVX-512，并用 FFmpeg + libx264 极短样本实测显式指定是否可执行。"""
    t0 = time.perf_counter()
    cpu_ok, method = _cpu_reports_avx512()
    ffmpeg_fp = get_binary_fingerprint(ffmpeg_path)
    result: dict[str, Any] = {
        "supported": False,
        "cpu_supported": cpu_ok,
        "ffmpeg_probe_ok": False,
        "method": method,
        "reason": "",
        "probe_logic_version": AVX512_PROBE_LOGIC_VERSION,
        "ffmpeg_fingerprint": ffmpeg_fp,
        "from_cache": False,
        "elapsed_ms": 0.0,
        "subprocess_used": False,
    }
    if not cpu_ok:
        result["reason"] = "当前 CPU 或操作系统不支持 AVX-512"
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        return result

    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-cpuflags",
        "+avx512",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=320x180:d=0.1",
        "-c:v",
        "libx264",
        "-x264-params",
        "asm=avx512",
        "-f",
        "null",
        "-",
    ]
    result["subprocess_used"] = True
    try:
        rc, stderr, elapsed_ms, timed_out = _run_cancellable_probe(cmd, timeout_sec, cancellation)
        result["elapsed_ms"] = elapsed_ms
        if timed_out:
            result["reason"] = f"FFmpeg AVX-512 实测超时 ({timeout_sec}s)"
        else:
            ok = rc == 0
            result["ffmpeg_probe_ok"] = ok
            result["supported"] = ok
            if not ok:
                result["reason"] = (
                    stderr.strip().splitlines()[-1]
                    if stderr.strip()
                    else f"FFmpeg AVX-512 实测失败 (exit {rc})"
                )
    except OSError as exc:
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        result["reason"] = f"FFmpeg AVX-512 实测异常: {exc}"

    return result


def _is_cache_valid(
    record: Any,
    ffmpeg_path: str | None = None,
    ffmpeg_fp: dict[str, Any] | None = None,
) -> bool:
    if not (
        isinstance(record, dict)
        and record.get("schema_version") == CACHE_SCHEMA_VERSION
        and isinstance(record.get("hw_scale"), dict)
        and isinstance(record.get("av1_bframes"), dict)
        and isinstance(record.get("available_encoders"), list)
    ):
        return False

    # 若记录了 FFmpeg 指纹，则要求文件未发生变化；兼容旧版无指纹记录时校验路径一致
    cached_fp = record.get("ffmpeg_fingerprint")
    if isinstance(cached_fp, dict) and ffmpeg_fp is not None:
        if cached_fp != ffmpeg_fp:
            return False
    elif ffmpeg_path and record.get("ffmpeg_path"):
        try:
            if os.path.normcase(str(Path(record["ffmpeg_path"]).resolve())) != os.path.normcase(
                str(Path(ffmpeg_path).resolve())
            ):
                return False
        except OSError:
            pass
    return True


def _build_local_cpu_fields() -> dict[str, Any]:
    logical_cpus, affinity_note = get_logical_cpus()
    cpu_core_types = get_cpu_core_types(logical_cpus)
    can_set_affinity = affinity_supported()
    if not can_set_affinity and not affinity_note:
        affinity_note = "当前平台不支持设置 CPU 亲和性"
    return {
        "logical_cpus": logical_cpus,
        "cpu_core_types": cpu_core_types,
        "affinity_supported": can_set_affinity,
        "affinity_note": affinity_note,
    }


def _resolve_ffmpeg_safe() -> tuple[str, str]:
    try:
        return resolve_binary("ffmpeg"), ""
    except FileNotFoundError as exc:
        return "", str(exc)


def get_hardware_cache_or_skeleton(
    config_path: Path | None = None,
) -> tuple[dict[str, Any], bool, float]:
    """零子进程读取硬件缓存：命中返回完整硬件信息（needs_probe=False），未命中返回轻量骨架（needs_probe=True）。"""
    t0 = time.perf_counter()
    hostname = socket.gethostname()
    cfg_path = get_config_path(config_path)
    config = load_config(cfg_path)
    hosts = config.get("hosts", {})
    local_fields = _build_local_cpu_fields()
    ffmpeg_path, ffmpeg_err = _resolve_ffmpeg_safe()
    ffmpeg_fp = get_binary_fingerprint(ffmpeg_path) if ffmpeg_path else None
    cpu_ok, avx_method = _cpu_reports_avx512()

    if isinstance(hosts, dict):
        record = hosts.get(hostname)
        if _is_cache_valid(record, ffmpeg_path=ffmpeg_path or None, ffmpeg_fp=ffmpeg_fp):
            if not cpu_ok:
                avx_info = {
                    "supported": False,
                    "cpu_supported": False,
                    "ffmpeg_probe_ok": False,
                    "method": avx_method,
                    "reason": "当前 CPU 或操作系统不支持 AVX-512",
                    "probe_logic_version": AVX512_PROBE_LOGIC_VERSION,
                    "ffmpeg_fingerprint": ffmpeg_fp,
                    "from_cache": True,
                    "elapsed_ms": 0.0,
                    "subprocess_used": False,
                }
                avx_ready = True
            else:
                cached_avx = record.get("cpu_avx512_info")
                if _is_avx512_cache_valid(
                    cached_avx, cpu_ok=cpu_ok, method=avx_method, ffmpeg_fp=ffmpeg_fp
                ):
                    avx_info = {**cached_avx, "from_cache": True, "subprocess_used": False}
                    avx_ready = True
                else:
                    avx_info = None
                    avx_ready = False

            if avx_ready and avx_info is not None:
                cache_read_ms = round((time.perf_counter() - t0) * 1000, 2)
                cached = dict(record)
                cached.update(local_fields)
                cached["hostname"] = hostname
                cached["cpu_avx512"] = bool(avx_info["supported"])
                cached["cpu_avx512_info"] = avx_info
                cached["from_cache"] = True
                cached["probing"] = False
                cached["probe_error"] = ""
                cached["config_path"] = str(cfg_path)
                cached["probe_timings"] = {
                    "cache_read_ms": cache_read_ms,
                    "gpu_enum_ms": 0.0,
                    "avx512_ms": 0.0,
                    "encoders_ms": 0.0,
                    "hw_scale_ms": 0.0,
                    "av1_bframes_ms": 0.0,
                    "total_ms": cache_read_ms,
                    "subprocess_count": 0,
                }
                return cached, False, cache_read_ms

    cache_read_ms = round((time.perf_counter() - t0) * 1000, 2)
    skeleton: dict[str, Any] = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "hostname": hostname,
        "ffmpeg_path": ffmpeg_path,
        "available_encoders": [],
        "recommended_encoder": "libx265",
        "hw_scale": {},
        "av1_bframes": {},
        "cpu_avx512": False,
        "cpu_avx512_info": {
            "supported": False,
            "cpu_supported": cpu_ok,
            "ffmpeg_probe_ok": False,
            "method": avx_method,
            "reason": "等待硬件自检" if cpu_ok else "当前 CPU 或操作系统不支持 AVX-512",
            "probe_logic_version": AVX512_PROBE_LOGIC_VERSION,
            "from_cache": False,
        },
        **local_fields,
        "probe_duration_sec": None,
        "detected_at": "",
        "details": [],
        "from_cache": False,
        "probing": bool(ffmpeg_path),
        "probe_error": ffmpeg_err,
        "config_path": str(cfg_path),
        "probe_timings": {
            "cache_read_ms": cache_read_ms,
            "gpu_enum_ms": 0.0,
            "avx512_ms": 0.0,
            "encoders_ms": 0.0,
            "hw_scale_ms": 0.0,
            "av1_bframes_ms": 0.0,
            "total_ms": cache_read_ms,
            "subprocess_count": 0,
        },
    }
    return skeleton, bool(ffmpeg_path), cache_read_ms


def invalidate_hardware_cache(
    hostname: str | None = None,
    config_path: Path | None = None,
) -> None:
    """清除指定主机的硬件检测缓存（如 FFmpeg 更新或回滚后调用）。"""
    target_host = hostname or socket.gethostname()

    def _drop(hosts: dict[str, Any]) -> None:
        hosts.pop(target_host, None)

    update_config_section("hosts", _drop, config_path=config_path)


def detect_hardware(
    force: bool = False,
    config_path: Path | None = None,
    timeout_sec: float = 8.0,
    cancellation: ProbeCancellation | None = None,
    enable_gpu_prefilter: bool = True,
) -> dict[str, Any]:
    """检测本机可用编码器、硬件缩放能力与 CPU AVX-512 支持，按 socket.gethostname() 缓存到 config.json。"""
    t_cache0 = time.perf_counter()
    hostname = socket.gethostname()
    cfg_path = get_config_path(config_path)
    config = load_config(cfg_path)
    hosts = config.get("hosts", {})
    ffmpeg_path = resolve_binary("ffmpeg")
    ffmpeg_fp = get_binary_fingerprint(ffmpeg_path)
    local_fields = _build_local_cpu_fields()
    cpu_ok, avx_method = _cpu_reports_avx512()
    cache_read_ms = round((time.perf_counter() - t_cache0) * 1000, 2)

    # 1. 缓存命中路径（先判缓存，再按需复用或实测 AVX-512）
    if (
        not force
        and isinstance(hosts, dict)
        and _is_cache_valid(hosts.get(hostname), ffmpeg_path=ffmpeg_path, ffmpeg_fp=ffmpeg_fp)
    ):
        cached = dict(hosts[hostname])
        avx_procs = 0
        avx_ms = 0.0
        cached_avx = cached.get("cpu_avx512_info")

        if not cpu_ok:
            avx512_info = {
                "supported": False,
                "cpu_supported": False,
                "ffmpeg_probe_ok": False,
                "method": avx_method,
                "reason": "当前 CPU 或操作系统不支持 AVX-512",
                "probe_logic_version": AVX512_PROBE_LOGIC_VERSION,
                "ffmpeg_fingerprint": ffmpeg_fp,
                "from_cache": True,
                "elapsed_ms": 0.0,
                "subprocess_used": False,
            }
        elif _is_avx512_cache_valid(cached_avx, cpu_ok=cpu_ok, method=avx_method, ffmpeg_fp=ffmpeg_fp):
            avx512_info = {**cached_avx, "from_cache": True, "subprocess_used": False}
        else:
            avx512_info = detect_cpu_avx512(ffmpeg_path, timeout_sec, cancellation=cancellation)
            avx_ms = float(avx512_info.get("elapsed_ms", 0.0))
            avx_procs = 1 if avx512_info.get("subprocess_used") else 0
            # 将最新 AVX-512 实测结果局部回写缓存，不影响其他配置段
            def _patch_avx(hosts_sec: dict[str, Any]) -> None:
                rec = hosts_sec.get(hostname)
                if isinstance(rec, dict):
                    rec["cpu_avx512"] = bool(avx512_info["supported"])
                    rec["cpu_avx512_info"] = avx512_info
                    if ffmpeg_fp is not None:
                        rec["ffmpeg_fingerprint"] = ffmpeg_fp

            update_config_section("hosts", _patch_avx, config_path=cfg_path)

        cached.update(local_fields)
        cached["hostname"] = hostname
        cached["cpu_avx512"] = bool(avx512_info["supported"])
        cached["cpu_avx512_info"] = avx512_info
        cached["from_cache"] = True
        cached["probing"] = False
        cached["probe_error"] = ""
        cached["config_path"] = str(cfg_path)
        cached["probe_timings"] = {
            "cache_read_ms": cache_read_ms,
            "gpu_enum_ms": 0.0,
            "avx512_ms": round(avx_ms, 1),
            "encoders_ms": 0.0,
            "hw_scale_ms": 0.0,
            "av1_bframes_ms": 0.0,
            "total_ms": round(cache_read_ms + avx_ms, 2),
            "subprocess_count": avx_procs,
        }
        return cached

    # 2. 全量实测路径（物理 GPU 厂商预过滤仅跳过本机不存在的显卡厂商；同厂商内每个编码器独立实测）
    t_start = time.perf_counter()
    subprocess_count = 0

    if enable_gpu_prefilter:
        detected_vendors, gpu_enum_ms, gpu_enum_method = detect_physical_gpu_vendors()
    else:
        detected_vendors, gpu_enum_ms, gpu_enum_method = None, 0.0, "disabled"

    # AVX-512 检测（缓存未命中或强制重测时）
    t_avx0 = time.perf_counter()
    existing_record = hosts.get(hostname) if isinstance(hosts, dict) else None
    existing_avx = existing_record.get("cpu_avx512_info") if isinstance(existing_record, dict) else None
    if not force and _is_avx512_cache_valid(
        existing_avx, cpu_ok=cpu_ok, method=avx_method, ffmpeg_fp=ffmpeg_fp
    ) and cpu_ok:
        avx512_info = {**existing_avx, "from_cache": True, "subprocess_used": False}
    else:
        avx512_info = detect_cpu_avx512(ffmpeg_path, timeout_sec, cancellation=cancellation)
        if avx512_info.get("subprocess_used"):
            subprocess_count += 1
    avx512_ms = round((time.perf_counter() - t_avx0) * 1000, 1)

    # 筛选待探测编码器
    results_by_name: dict[str, dict[str, Any]] = {}
    specs_to_probe: list[tuple[str, str, str, bool]] = []
    for enc, vendor, codec, is_hw in ENCODER_SPECS:
        if is_hw and detected_vendors is not None and vendor not in detected_vendors:
            results_by_name[enc] = {
                "encoder": enc,
                "vendor": vendor,
                "codec": codec,
                "is_hardware": True,
                "available": False,
                "elapsed_ms": 0.0,
                "skipped": True,
                "error": "本机未检测到对应厂商物理显卡（已跳过探测）",
            }
        else:
            specs_to_probe.append((enc, vendor, codec, is_hw))

    t_enc0 = time.perf_counter()
    if specs_to_probe:
        with ThreadPoolExecutor(max_workers=len(specs_to_probe)) as executor:
            futures = {
                executor.submit(
                    _probe_single_encoder, ffmpeg_path, enc, timeout_sec, cancellation
                ): enc
                for enc, _, _, _ in specs_to_probe
            }
            for future in as_completed(futures):
                res = future.result()
                results_by_name[res["encoder"]] = res
                subprocess_count += 1
    encoders_ms = round((time.perf_counter() - t_enc0) * 1000, 1)

    ordered_results = [results_by_name[enc] for enc, _, _, _ in ENCODER_SPECS]
    available_encoders = [r["encoder"] for r in ordered_results if r["available"]]
    recommended = _select_recommended_encoder(available_encoders)

    # 并发实测各可用硬编阵营的零拷贝硬件缩放能力与 AV1 B 帧能力
    t_extra0 = time.perf_counter()
    hw_scale_ms = 0.0
    av1_bframes_ms = 0.0

    def _run_scale() -> tuple[dict[str, dict[str, Any]], int, float]:
        ts = time.perf_counter()
        data, procs = _probe_all_hw_scales(ffmpeg_path, available_encoders, timeout_sec, cancellation)
        return data, procs, round((time.perf_counter() - ts) * 1000, 1)

    def _run_bframes() -> tuple[dict[str, dict[str, Any]], int, float]:
        tb = time.perf_counter()
        data, procs = _probe_all_av1_bframes(ffmpeg_path, available_encoders, timeout_sec, cancellation)
        return data, procs, round((time.perf_counter() - tb) * 1000, 1)

    with ThreadPoolExecutor(max_workers=2) as extra_pool:
        fut_scale = extra_pool.submit(_run_scale)
        fut_bframes = extra_pool.submit(_run_bframes)
        hw_scale, scale_procs, hw_scale_ms = fut_scale.result()
        av1_bframes, bf_procs, av1_bframes_ms = fut_bframes.result()
        subprocess_count += scale_procs + bf_procs

    _ = t_extra0
    total_elapsed_sec = round(time.perf_counter() - t_start, 3)
    total_ms = round(total_elapsed_sec * 1000, 1)

    probe_timings = {
        "cache_read_ms": cache_read_ms,
        "gpu_enum_ms": gpu_enum_ms,
        "gpu_enum_method": gpu_enum_method,
        "avx512_ms": avx512_ms,
        "encoders_ms": encoders_ms,
        "hw_scale_ms": hw_scale_ms,
        "av1_bframes_ms": av1_bframes_ms,
        "total_ms": total_ms,
        "subprocess_count": subprocess_count,
    }

    host_record: dict[str, Any] = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "hostname": hostname,
        "ffmpeg_path": ffmpeg_path,
        "ffmpeg_fingerprint": ffmpeg_fp,
        "gpu_vendors_detected": sorted(detected_vendors) if detected_vendors is not None else None,
        "available_encoders": available_encoders,
        "recommended_encoder": recommended,
        "hw_scale": hw_scale,
        "av1_bframes": av1_bframes,
        "cpu_avx512": bool(avx512_info["supported"]),
        "cpu_avx512_info": avx512_info,
        **local_fields,
        "probe_duration_sec": total_elapsed_sec,
        "probe_timings": probe_timings,
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "details": ordered_results,
    }

    if cancellation is not None and cancellation.is_cancelled():
        raise ProbeCancelledError("硬件探测已取消")

    def _save_host(hosts_sec: dict[str, Any]) -> None:
        hosts_sec[hostname] = host_record

    update_config_section("hosts", _save_host, config_path=cfg_path)

    result = dict(host_record)
    result["from_cache"] = False
    result["probing"] = False
    result["probe_error"] = ""
    result["config_path"] = str(cfg_path)
    return result
