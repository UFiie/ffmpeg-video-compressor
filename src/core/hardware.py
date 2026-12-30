# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""硬件编码器与硬件缩放滤镜并发自检及按主机名缓存模块。"""

from __future__ import annotations

import ctypes
import json
import os
import socket
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import get_project_root, get_subprocess_kwargs, resolve_binary
from .affinity import affinity_supported, get_cpu_core_types, get_logical_cpus

# 缓存结构版本号：新增硬件能力字段或调整探测参数时递增，自动触发旧 config.json 重测
CACHE_SCHEMA_VERSION = 4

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


def get_config_path(config_path: Path | None = None) -> Path:
    return Path(config_path) if config_path is not None else get_project_root() / "config.json"


def _probe_single_encoder(ffmpeg_path: str, encoder: str, timeout_sec: float = 8.0) -> dict[str, Any]:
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

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            **get_subprocess_kwargs(),
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        available = proc.returncode == 0
        error_msg = (
            ""
            if available
            else (proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else f"exit {proc.returncode}")
        )
    except subprocess.TimeoutExpired:
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        available = False
        error_msg = f"probe timeout ({timeout_sec}s)"
    except OSError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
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


def _create_tiny_h264_probe_clip(ffmpeg_path: str, clip_path: Path, timeout_sec: float = 5.0) -> bool:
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
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            **get_subprocess_kwargs(),
        )
        return proc.returncode == 0 and clip_path.is_file() and clip_path.stat().st_size > 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _probe_vendor_hw_scale(
    ffmpeg_path: str,
    vendor_key: str,
    available_encoders: set[str],
    clip_path: Path | None,
    timeout_sec: float = 8.0,
) -> dict[str, Any]:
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
        return base_res

    if clip_path is None or not clip_path.is_file():
        base_res["error"] = "无法生成硬件缩放探针样本"
        return base_res

    last_error = ""
    total_ms = 0.0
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
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                **get_subprocess_kwargs(),
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000
            total_ms += elapsed_ms
            if proc.returncode == 0:
                base_res["available"] = True
                base_res["filter"] = filter_name
                base_res["hwaccel"] = hwaccel
                base_res["hwaccel_output_format"] = hwaccel_fmt
                base_res["elapsed_ms"] = round(total_ms, 1)
                base_res["error"] = ""
                return base_res
            last_error = proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else f"exit {proc.returncode}"
        except subprocess.TimeoutExpired:
            total_ms += (time.perf_counter() - t0) * 1000
            last_error = f"probe timeout ({timeout_sec}s)"
        except OSError as exc:
            total_ms += (time.perf_counter() - t0) * 1000
            last_error = str(exc)

    base_res["elapsed_ms"] = round(total_ms, 1)
    base_res["error"] = last_error or "硬件缩放滤镜不可用"
    return base_res


def _probe_all_hw_scales(
    ffmpeg_path: str,
    available_encoders: list[str],
    timeout_sec: float = 8.0,
) -> dict[str, dict[str, Any]]:
    avail_set = set(available_encoders)
    active_vendors = [
        vk for vk, spec in HW_SCALE_PROBES.items()
        if any(enc in avail_set for enc in spec["encoders"])
    ]

    if not active_vendors:
        return {
            vk: _probe_vendor_hw_scale(ffmpeg_path, vk, avail_set, None, timeout_sec)
            for vk in HW_SCALE_PROBES
        }

    with tempfile.TemporaryDirectory(prefix="vc_hwscale_") as tmpdir:
        clip_path = Path(tmpdir) / "probe_256.mp4"
        clip_ok = _create_tiny_h264_probe_clip(ffmpeg_path, clip_path)
        valid_clip = clip_path if clip_ok else None

        results: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=len(HW_SCALE_PROBES)) as executor:
            futures = {
                executor.submit(_probe_vendor_hw_scale, ffmpeg_path, vk, avail_set, valid_clip, timeout_sec): vk
                for vk in HW_SCALE_PROBES
            }
            for future in as_completed(futures):
                vk = futures[future]
                results[vk] = future.result()

    return {vk: results[vk] for vk in HW_SCALE_PROBES}


def _probe_single_av1_bframe(
    ffmpeg_path: str,
    encoder: str,
    bframe_args: list[str],
    available_encoders: set[str],
    timeout_sec: float = 8.0,
) -> dict[str, Any]:
    if encoder not in available_encoders:
        return {
            "available": False,
            "args": [],
            "elapsed_ms": 0.0,
            "error": "本机无该 AV1 硬件编码器",
        }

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
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            **get_subprocess_kwargs(),
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        ok = proc.returncode == 0
        err = (
            ""
            if ok
            else (proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else f"exit {proc.returncode}")
        )
    except subprocess.TimeoutExpired:
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        ok = False
        err = f"probe timeout ({timeout_sec}s)"
    except OSError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        ok = False
        err = str(exc)

    return {
        "available": ok,
        "args": list(bframe_args) if ok else [],
        "elapsed_ms": elapsed_ms,
        "error": err,
    }


def _probe_all_av1_bframes(
    ffmpeg_path: str,
    available_encoders: list[str],
    timeout_sec: float = 8.0,
) -> dict[str, dict[str, Any]]:
    avail_set = set(available_encoders)
    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(AV1_BFRAME_PROBES)) as executor:
        futures = {
            executor.submit(
                _probe_single_av1_bframe,
                ffmpeg_path,
                enc,
                args,
                avail_set,
                timeout_sec,
            ): enc
            for enc, args in AV1_BFRAME_PROBES.items()
        }
        for future in as_completed(futures):
            enc = futures[future]
            results[enc] = future.result()
    return {enc: results[enc] for enc in AV1_BFRAME_PROBES}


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


def detect_cpu_avx512(ffmpeg_path: str, timeout_sec: float = 8.0) -> dict[str, Any]:
    """检测 CPU 是否支持 AVX-512，并用 FFmpeg + libx264 极短样本实测显式指定是否可执行。"""
    cpu_ok, method = _cpu_reports_avx512()
    result: dict[str, Any] = {
        "supported": False,
        "cpu_supported": cpu_ok,
        "ffmpeg_probe_ok": False,
        "method": method,
        "reason": "",
    }
    if not cpu_ok:
        result["reason"] = "当前 CPU 或操作系统不支持 AVX-512"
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
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            **get_subprocess_kwargs(),
        )
        ok = proc.returncode == 0
        result["ffmpeg_probe_ok"] = ok
        result["supported"] = ok
        if not ok:
            result["reason"] = (
                proc.stderr.strip().splitlines()[-1]
                if proc.stderr.strip()
                else f"FFmpeg AVX-512 实测失败 (exit {proc.returncode})"
            )
    except (subprocess.TimeoutExpired, OSError) as exc:
        result["reason"] = f"FFmpeg AVX-512 实测异常: {exc}"

    return result


def _load_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_config(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _is_cache_valid(record: Any) -> bool:
    return (
        isinstance(record, dict)
        and record.get("schema_version") == CACHE_SCHEMA_VERSION
        and isinstance(record.get("hw_scale"), dict)
        and isinstance(record.get("av1_bframes"), dict)
        and isinstance(record.get("available_encoders"), list)
    )


def detect_hardware(
    force: bool = False,
    config_path: Path | None = None,
    timeout_sec: float = 8.0,
) -> dict[str, Any]:
    """检测本机可用编码器、硬件缩放能力与 CPU AVX-512 支持，按 socket.gethostname() 缓存到 config.json。"""
    hostname = socket.gethostname()
    cfg_path = get_config_path(config_path)
    config = _load_config(cfg_path)
    hosts = config.get("hosts", {})
    ffmpeg_path = resolve_binary("ffmpeg")
    avx512_info = detect_cpu_avx512(ffmpeg_path, timeout_sec)
    logical_cpus, affinity_note = get_logical_cpus()
    cpu_core_types = get_cpu_core_types(logical_cpus)
    can_set_affinity = affinity_supported()
    if not can_set_affinity and not affinity_note:
        affinity_note = "当前平台不支持设置 CPU 亲和性"

    if not force and isinstance(hosts, dict) and _is_cache_valid(hosts.get(hostname)):
        cached = dict(hosts[hostname])
        cached["hostname"] = hostname
        cached["cpu_avx512"] = avx512_info["supported"]
        cached["cpu_avx512_info"] = avx512_info
        cached["logical_cpus"] = logical_cpus
        cached["cpu_core_types"] = cpu_core_types
        cached["affinity_supported"] = can_set_affinity
        cached["affinity_note"] = affinity_note
        cached["from_cache"] = True
        cached["config_path"] = str(cfg_path)
        return cached

    t_start = time.perf_counter()

    results_by_name: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(ENCODER_SPECS)) as executor:
        futures = {
            executor.submit(_probe_single_encoder, ffmpeg_path, enc, timeout_sec): enc
            for enc, _, _, _ in ENCODER_SPECS
        }
        for future in as_completed(futures):
            res = future.result()
            results_by_name[res["encoder"]] = res

    ordered_results = [results_by_name[enc] for enc, _, _, _ in ENCODER_SPECS]
    available_encoders = [r["encoder"] for r in ordered_results if r["available"]]
    recommended = _select_recommended_encoder(available_encoders)

    # 并发实测各可用硬编阵营的零拷贝硬件缩放能力与 AV1 B 帧能力
    with ThreadPoolExecutor(max_workers=2) as extra_pool:
        fut_scale = extra_pool.submit(_probe_all_hw_scales, ffmpeg_path, available_encoders, timeout_sec)
        fut_bframes = extra_pool.submit(_probe_all_av1_bframes, ffmpeg_path, available_encoders, timeout_sec)
        hw_scale = fut_scale.result()
        av1_bframes = fut_bframes.result()

    total_elapsed_sec = round(time.perf_counter() - t_start, 3)

    host_record: dict[str, Any] = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "hostname": hostname,
        "ffmpeg_path": ffmpeg_path,
        "available_encoders": available_encoders,
        "recommended_encoder": recommended,
        "hw_scale": hw_scale,
        "av1_bframes": av1_bframes,
        "cpu_avx512": avx512_info["supported"],
        "cpu_avx512_info": avx512_info,
        "logical_cpus": logical_cpus,
        "cpu_core_types": cpu_core_types,
        "affinity_supported": can_set_affinity,
        "affinity_note": affinity_note,
        "probe_duration_sec": total_elapsed_sec,
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "details": ordered_results,
    }

    if not isinstance(config.get("hosts"), dict):
        config["hosts"] = {}
    config["hosts"][hostname] = host_record
    _save_config(cfg_path, config)

    result = dict(host_record)
    result["cpu_avx512"] = avx512_info["supported"]
    result["cpu_avx512_info"] = avx512_info
    result["logical_cpus"] = logical_cpus
    result["cpu_core_types"] = cpu_core_types
    result["affinity_supported"] = can_set_affinity
    result["affinity_note"] = affinity_note
    result["from_cache"] = False
    result["config_path"] = str(cfg_path)
    return result
