# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""精准控体积码率反推、智能分辨率计算与全硬件零拷贝管线命令生成器。"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import resolve_binary
from .affinity import normalize_cpu_affinity
from .probe import MediaInfo

SMART_COPY_AUDIO_CODECS = {"aac", "opus"}
SMART_COPY_MAX_KBPS = 256.0
DEFAULT_TRANSCODE_AUDIO_KBPS = 192.0

# 压制速度 / 画质精细度：目标体积固定时，仅影响同体积下的画质与耗时
ENCODING_PRESETS: tuple[str, ...] = ("ultrafast", "fast", "balanced", "slow", "slower")
ENCODING_PRESET_LABELS: dict[str, str] = {
    "ultrafast": "极速",
    "fast": "偏快",
    "balanced": "均衡推荐",
    "slow": "精细",
    "slower": "极致",
}
# 各硬件阵营的预设映射（balanced 保持各阵营原有默认值）
_VENDOR_PRESET_MAP: dict[str, dict[str, str]] = {
    "cpu": {
        "ultrafast": "ultrafast",
        "fast": "fast",
        "balanced": "medium",
        "slow": "slow",
        "slower": "slower",
    },
    "qsv": {
        "ultrafast": "veryfast",
        "fast": "fast",
        "balanced": "medium",
        "slow": "slow",
        "slower": "slower",
    },
    "nvenc": {
        "ultrafast": "p1",
        "fast": "p3",
        "balanced": "p5",
        "slow": "p6",
        "slower": "p7",
    },
    "amf": {
        "ultrafast": "speed",
        "fast": "speed",
        "balanced": "balanced",
        "slow": "quality",
        "slower": "high_quality",
    },
}


def normalize_encoding_preset(raw: Any) -> str:
    """规范化编码预设，未知值回退到 balanced。"""
    val = str(raw or "balanced").strip().lower()
    return val if val in ENCODING_PRESETS else "balanced"


def resolve_vendor_preset(vendor: str, preset: str) -> str:
    """把统一编码预设映射到具体编码器阵营的参数值。"""
    key = normalize_encoding_preset(preset)
    return _VENDOR_PRESET_MAP.get(vendor, _VENDOR_PRESET_MAP["cpu"])[key]


# 码率控制模式：仅在目标体积 + CPU 软件编码时生效
RATE_CONTROL_MODES: tuple[str, ...] = ("abr_1pass", "abr_2pass", "cbr")
RATE_CONTROL_LABELS: dict[str, str] = {
    "abr_1pass": "1-pass ABR（动态平均）",
    "abr_2pass": "2-pass ABR（两遍动态平均）",
    "cbr": "CBR（恒定码率）",
}


def normalize_rate_control(raw: Any) -> str:
    """规范化码率控制模式，未知值回退到 abr_1pass。"""
    val = str(raw or "abr_1pass").strip().lower()
    return val if val in RATE_CONTROL_MODES else "abr_1pass"


CONTAINER_OVERHEAD_FACTOR = 0.96
MIN_SAFE_VIDEO_KBPS = 500.0

RESOLUTION_LIMITS: dict[str, int] = {
    "2160p": 2160,
    "1440p": 1440,
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
}


@dataclass
class EncodeOptions:
    encoder: str
    device: str = ""  # ""（未指定/兼容旧行为） | "cpu" | "gpu:<index>"
    mode: str = "target_size"  # "target_size" | "quality"
    target_size_mb: float | None = None
    target_control: str = "size"  # "size" | "bitrate"
    target_size_pct: float | None = None
    target_bitrate_pct: float | None = None
    target_video_kbps: float | None = None
    quality: int = 24
    audio_mode: str = "smart"  # "smart" | "copy" | "aac_192" | "aac_128" | "aac_64"
    resolution: str = "original"  # "original" | "2160p" | "1440p" | "1080p" | "720p"
    max_fps: int | None = None  # None | 60 | 30 | 24
    output_dir: str | None = None
    output_ext: str = ".mp4"  # ".mp4" | ".mkv"
    enable_hw_scale: bool = True
    enable_avx512: bool = False
    cpu_affinity: list[int] = field(default_factory=list)
    encoding_preset: str = "balanced"
    rate_control: str = "abr_1pass"


def normalize_target_control(raw: Any) -> str:
    """规范化体积/码率主控项，未知值回退到 size。"""
    val = str(raw or "size").strip().lower()
    return val if val in ("size", "bitrate") else "size"


def get_source_size_mb(media: MediaInfo) -> float:
    """获取完整精度的原文件体积（MB，按 1024 换算）。"""
    if media.file_size_bytes and media.file_size_bytes > 0:
        return float(media.file_size_bytes) / (1024.0 * 1024.0)
    return float(media.file_size_mb or 0.0)


def get_source_video_bitrate_kbps(media: MediaInfo, audio_kbps: float = 0.0) -> float:
    """获取原视频流平均码率（kbps，不含音频）。"""
    if media.video_bitrate_kbps and media.video_bitrate_kbps > 0:
        return float(media.video_bitrate_kbps)
    if media.total_bitrate_kbps and media.total_bitrate_kbps > 0:
        est = float(media.total_bitrate_kbps) - max(0.0, float(audio_kbps))
        if est > 0:
            return est
    src_mb = get_source_size_mb(media)
    if src_mb > 0 and media.duration_sec > 0:
        est = (src_mb * 8192.0 / media.duration_sec) * CONTAINER_OVERHEAD_FACTOR - max(0.0, float(audio_kbps))
        if est > 0:
            return est
    return 0.0


@dataclass
class EncodePlan:
    input_path: str
    output_path: str
    encoder: str
    vendor: str
    mode: str
    target_size_mb: float | None
    target_video_kbps: int | None
    audio_strategy: str
    audio_kbps: float
    command: list[str]
    command_preview: str
    target_control: str = "size"
    target_size_pct: float | None = None
    target_bitrate_pct: float | None = None
    target_video_kbps_exact: float | None = None
    target_resolution: list[int] | None = None
    scale_mode: str = "none"  # "hardware" | "hw_decode" | "software" | "none"
    scale_filter: str = ""
    av1_bframes_enabled: bool = False
    avx512_enabled: bool = False
    encoding_preset: str = "balanced"
    rate_control: str = "abr_1pass"
    first_pass_command: list[str] = field(default_factory=list)
    affinity_cpus: list[int] = field(default_factory=list)
    fallback_command: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    device: str = ""
    gpu_index: int | None = None

    @property
    def is_valid(self) -> bool:
        return len(self.errors) == 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["is_valid"] = self.is_valid
        return data


def get_encoder_vendor(encoder: str) -> str:
    if encoder.endswith("_nvenc"):
        return "nvenc"
    if encoder.endswith("_amf"):
        return "amf"
    if encoder.endswith("_qsv"):
        return "qsv"
    return "cpu"


_GPU_VENDOR_BY_ENCODER_VENDOR: dict[str, str] = {
    "nvenc": "nvidia",
    "amf": "amd",
    "qsv": "intel",
}


def normalize_device_id(raw: Any) -> str:
    """规范化执行设备标识：'cpu' 或 'gpu:<index>'；空值/非法值返回 ''。"""
    s = str(raw or "").strip().lower()
    if s == "cpu":
        return "cpu"
    m = re.fullmatch(r"gpu:(\d{1,3})", s)
    if m:
        return f"gpu:{int(m.group(1))}"
    return ""


def sanitize_gpu_list(gpus: Any) -> list[dict[str, Any]]:
    """清洗硬件信息中的 GPU 列表（按全局编号升序），非法条目丢弃。"""
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    if not isinstance(gpus, list):
        return out
    for item in gpus:
        if not isinstance(item, dict):
            continue
        raw_idx = item.get("index")
        if not isinstance(raw_idx, int) or isinstance(raw_idx, bool) or raw_idx < 0 or raw_idx in seen:
            continue
        vendor = str(item.get("vendor") or "").strip().lower()
        if not vendor:
            continue
        vendor_idx = item.get("vendor_index")
        if not isinstance(vendor_idx, int) or isinstance(vendor_idx, bool) or vendor_idx < 0:
            vendor_idx = 0
        seen.add(raw_idx)
        entry: dict[str, Any] = {
            "index": raw_idx,
            "vendor": vendor,
            "vendor_index": vendor_idx,
            "name": str(item.get("name") or f"{vendor.upper()} GPU"),
        }
        dxgi_idx = item.get("dxgi_index")
        if isinstance(dxgi_idx, int) and not isinstance(dxgi_idx, bool) and dxgi_idx >= 0:
            entry["dxgi_index"] = dxgi_idx
        raw_encoders = item.get("encoders")
        if isinstance(raw_encoders, list):
            entry["encoders"] = [str(e) for e in raw_encoders if isinstance(e, str) and e]
        out.append(entry)
    out.sort(key=lambda g: g["index"])
    return out


def get_device_encoder_candidates(
    device: Any,
    gpus: Any,
    available_encoders: list[str] | None,
) -> list[str]:
    """返回指定执行设备（cpu 或 gpu:<index>）支持的可用编码器列表（保持可用列表原顺序）。"""
    dev = normalize_device_id(device)
    avail = [str(e) for e in (available_encoders or []) if e]
    if dev == "cpu":
        return [e for e in avail if get_encoder_vendor(e) == "cpu"]
    if dev.startswith("gpu:"):
        idx = int(dev.split(":", 1)[1])
        gpu = next((g for g in sanitize_gpu_list(gpus) if g["index"] == idx), None)
        if gpu is None:
            return []
        gpu_vendor = gpu["vendor"]
        gpu_encoders = gpu.get("encoders")
        if isinstance(gpu_encoders, list):
            # 每卡实测结果：仅保留该卡实际支持的硬件编码器（例如核显可能不支持 AV1 编码）
            allowed = set(gpu_encoders)
            return [e for e in avail if e in allowed]
        return [
            e
            for e in avail
            if get_encoder_vendor(e) != "cpu" and _GPU_VENDOR_BY_ENCODER_VENDOR.get(get_encoder_vendor(e)) == gpu_vendor
        ]
    return []


def default_device_id(gpus: Any, available_encoders: list[str] | None) -> str:
    """默认执行设备：优先 GPU0（若其有可用编码器），否则按顺序找到首个有可用编码器的 GPU，最后回退 CPU。"""
    for gpu in sanitize_gpu_list(gpus):
        dev = f"gpu:{gpu['index']}"
        if get_device_encoder_candidates(dev, gpus, available_encoders):
            return dev
    return "cpu"


def infer_device_for_encoder(encoder: str, gpus: Any, available_encoders: list[str] | None) -> str:
    """根据编码器阵营推断所属设备：CPU 编码器 → 'cpu'；硬件编码器 → 首个同厂商且可用 GPU。"""
    enc = str(encoder or "")
    if not enc:
        return ""
    vendor = get_encoder_vendor(enc)
    if vendor == "cpu":
        return "cpu"
    gpu_vendor = _GPU_VENDOR_BY_ENCODER_VENDOR.get(vendor, "")
    fallback = ""
    for gpu in sanitize_gpu_list(gpus):
        if gpu["vendor"] != gpu_vendor:
            continue
        dev = f"gpu:{gpu['index']}"
        cands = get_device_encoder_candidates(dev, gpus, available_encoders)
        if not cands:
            continue
        if enc in cands:
            # 优先选真正支持该编码器的同厂商显卡（多卡能力不同时避免无谓降级）
            return dev
        if not fallback:
            fallback = dev
    return fallback


def recommended_encoder_for_device(
    device: Any,
    gpus: Any,
    available_encoders: list[str] | None,
    preferred: str = "",
) -> str:
    """该设备的推荐编码器：优先 preferred（若属于该设备），其次 HEVC 硬编，最后列表首项。"""
    cands = get_device_encoder_candidates(device, gpus, available_encoders)
    if not cands:
        return ""
    if preferred and preferred in cands:
        return preferred
    for enc in cands:
        if get_encoder_vendor(enc) != "cpu" and enc.startswith("hevc"):
            return enc
    return cands[0]


def resolve_device_selection(
    device: Any,
    encoder: str,
    gpus: Any,
    available_encoders: list[str] | None,
) -> tuple[str, str]:
    """按 GPU 列表与可用编码器规范化 (device, encoder) 组合，保证编码器属于所选设备。

    - 未指定/无效设备：优先沿用现有编码器所属设备，否则默认 GPU0（无可用 GPU 时回退 CPU）
    - 设备不支持当前编码器：自动切换为该设备推荐编码器
    - GPU 信息缺失（自检中/旧缓存/无 GPU）：尽量保持旧行为，仅在 CPU 设备时限制为 CPU 编码器
    """
    gpu_list = sanitize_gpu_list(gpus)
    avail = [str(e) for e in (available_encoders or []) if e]
    enc = str(encoder or "")
    dev = normalize_device_id(device)

    if not avail:
        return dev, enc

    if gpu_list:
        has_encoders = bool(get_device_encoder_candidates(dev, gpu_list, avail)) if dev else False
        if dev != "cpu" and not has_encoders:
            dev = infer_device_for_encoder(enc, gpu_list, avail) or default_device_id(gpu_list, avail)
        cands = get_device_encoder_candidates(dev, gpu_list, avail)
        if not cands:
            dev = default_device_id(gpu_list, avail)
            cands = get_device_encoder_candidates(dev, gpu_list, avail)
        if enc not in cands:
            enc = recommended_encoder_for_device(dev, gpu_list, avail) or (cands[0] if cands else enc)
        return dev, enc

    # 无 GPU 信息：兼容旧版本缓存/测试桩
    cpu_cands = get_device_encoder_candidates("cpu", [], avail)
    if dev == "cpu":
        if not enc or enc not in cpu_cands:
            enc = cpu_cands[0] if cpu_cands else enc
        return "cpu", enc
    if dev.startswith("gpu:"):
        hw_cands = [e for e in avail if get_encoder_vendor(e) != "cpu"]
        if not hw_cands:
            return "cpu", (enc if (not cpu_cands or enc in cpu_cands) else cpu_cands[0])
        if enc not in avail:
            enc = hw_cands[0]
        return dev, enc
    if enc not in avail:
        enc = avail[0]
    return "", enc


def _round_even(value: float) -> int:
    """取最接近的偶数像素（下限 2）。"""
    return max(2, int(round(value / 2.0)) * 2)


def _parse_resolution_limit(resolution: str | int | None) -> int | None:
    if resolution is None:
        return None
    if isinstance(resolution, int):
        return resolution if resolution > 0 else None
    key = str(resolution).strip().lower()
    if not key or key == "original":
        return None
    if key in RESOLUTION_LIMITS:
        return RESOLUTION_LIMITS[key]
    digits = key.rstrip("p")
    return int(digits) if digits.isdigit() and int(digits) > 0 else None


def compute_target_resolution(
    width: int,
    height: int,
    rotation: int = 0,
    resolution: str | int | None = "original",
) -> tuple[int, int] | None:
    """结合旋转方向按短边计算精确偶数目标分辨率，并严格遵循只降不升。"""
    limit = _parse_resolution_limit(resolution)
    if limit is None or width <= 0 or height <= 0:
        return None

    is_rotated = abs(int(rotation)) % 180 == 90
    disp_w, disp_h = (height, width) if is_rotated else (width, height)

    # 只降不升：原视频短边已 <= 目标值则直接跳过缩放
    if min(disp_w, disp_h) <= limit:
        return None

    if disp_w >= disp_h:
        # 横屏：以目标值限制高度
        target_h = _round_even(limit)
        target_w = _round_even(disp_w * (target_h / disp_h))
    else:
        # 竖屏：以目标值限制宽度
        target_w = _round_even(limit)
        target_h = _round_even(disp_h * (target_w / disp_w))

    return target_w, target_h


def _plan_audio(media: MediaInfo, audio_mode: str) -> tuple[list[str], float, str]:
    """根据原音轨与音频策略，生成 FFmpeg 音频参数和估算音频码率。"""
    if not media.has_audio:
        return ["-an"], 0.0, "no_audio"

    primary = media.primary_audio
    assert primary is not None

    if audio_mode == "copy":
        est_kbps = primary.bitrate_kbps if primary.bitrate_kbps > 0 else 128.0
        return ["-c:a", "copy"], est_kbps, f"copy ({primary.codec}, {est_kbps:.0f}k)"

    if audio_mode == "aac_64":
        return ["-c:a", "aac", "-b:a", "64k", "-ac", "1"], 64.0, "transcode (aac 64k mono)"

    if audio_mode == "aac_128":
        return ["-c:a", "aac", "-b:a", "128k"], 128.0, "transcode (aac 128k)"

    if audio_mode == "aac_192":
        return ["-c:a", "aac", "-b:a", "192k"], DEFAULT_TRANSCODE_AUDIO_KBPS, "transcode (aac 192k)"

    # 默认 smart 模式：AAC/Opus 且码率 <= 256kbps 直接 copy，否则转码 AAC 192k
    if (
        primary.codec in SMART_COPY_AUDIO_CODECS
        and 0 < primary.bitrate_kbps <= SMART_COPY_MAX_KBPS
    ):
        return (
            ["-c:a", "copy"],
            primary.bitrate_kbps,
            f"smart_copy ({primary.codec}, {primary.bitrate_kbps:.0f}k)",
        )

    return (
        ["-c:a", "aac", "-b:a", "192k"],
        DEFAULT_TRANSCODE_AUDIO_KBPS,
        f"smart_transcode ({primary.codec or 'unknown'} -> aac 192k)",
    )


def _resolve_av1_bframe_args(
    encoder: str,
    av1_bframe_caps: dict[str, Any] | None,
) -> list[str]:
    """根据本机实测探测结果，仅在确认支持时返回 AV1 B 帧参数。"""
    if not av1_bframe_caps or encoder not in ("av1_amf", "av1_nvenc"):
        return []
    cap = av1_bframe_caps.get(encoder)
    if not isinstance(cap, dict) or not cap.get("available"):
        return []
    raw_args = cap.get("args")
    if isinstance(raw_args, list) and raw_args:
        return [str(x) for x in raw_args]
    return []


def _build_video_args(
    encoder: str,
    vendor: str,
    mode: str,
    target_video_kbps: int | None,
    quality: int,
    hw_zero_copy: bool = False,
    av1_bframe_args: list[str] | None = None,
    avx512_enabled: bool = False,
    encoding_preset: str = "balanced",
    rate_control: str = "abr_1pass",
    gpu_vendor_index: int | None = None,
) -> list[str]:
    """生成 NVENC / AMF / QSV / CPU 四个阵营的视频编码参数。"""
    extra_bf = list(av1_bframe_args) if av1_bframe_args else []
    preset = resolve_vendor_preset(vendor, encoding_preset)
    # NVENC 多卡：-gpu 指定同厂商内部 GPU 序号（默认 0 时省略，保持命令兼容）
    nvenc_gpu_args = ["-gpu", str(gpu_vendor_index)] if (vendor == "nvenc" and gpu_vendor_index is not None and gpu_vendor_index > 0) else []
    # CPU 软编的编码器专属参数：AVX-512 汇编优化 + CBR 的 nal-hrd 约束合并为单个参数（x264/x265 均以冒号分隔）
    cpu_param_args: list[str] = []
    if vendor == "cpu" and encoder in ("libx264", "libx265"):
        params: list[str] = []
        if avx512_enabled:
            params.append("asm=avx512")
        if rate_control == "cbr":
            # nal-hrd 为 x264 专有参数，x265 会报 Unknown option；x265 用 hrd=1 启用 VBV/HRD
            params.append("nal-hrd=cbr" if encoder == "libx264" else "hrd=1")
        if params:
            flag = "-x264-params" if encoder == "libx264" else "-x265-params"
            cpu_param_args = [flag, ":".join(params)]

    if mode == "target_size":
        assert target_video_kbps is not None
        v = max(1, int(target_video_kbps))
        maxrate = max(v + 1, int(round(v * 1.3)))
        bufsize = max(maxrate, int(round(v * 2.0)))

        if vendor == "nvenc":
            return [
                "-c:v", encoder,
                "-rc", "vbr",
                "-b:v", f"{v}k",
                "-maxrate", f"{maxrate}k",
                "-bufsize", f"{bufsize}k",
                "-multipass", "fullres",
                "-preset", preset,
                *nvenc_gpu_args,
                *extra_bf,
            ]
        if vendor == "amf":
            return [
                "-c:v", encoder,
                "-rc", "vbr_peak",
                "-b:v", f"{v}k",
                "-maxrate", f"{maxrate}k",
                "-bufsize", f"{bufsize}k",
                "-quality", preset,
                *extra_bf,
            ]
        if vendor == "qsv":
            args = ["-c:v", encoder]
            # 零拷贝硬件管线下帧已位于 QSV 表面，不强行指定软件像素格式 nv12
            if not hw_zero_copy:
                args.extend(["-pix_fmt", "nv12"])
            args.extend([
                "-b:v", f"{v}k",
                "-maxrate", f"{maxrate}k",
                "-bufsize", f"{bufsize}k",
                "-preset", preset,
                "-look_ahead", "1",
            ])
            return args
        # CPU 兜底 (libx265 / libx264)：支持 1-pass ABR / CBR；2-pass ABR 由 pass 参数控制
        if rate_control == "cbr":
            return [
                "-c:v", encoder,
                "-b:v", f"{v}k",
                "-minrate", f"{v}k",
                "-maxrate", f"{v}k",
                "-bufsize", f"{v}k",
                "-preset", preset,
                *cpu_param_args,
            ]
        return [
            "-c:v", encoder,
            "-b:v", f"{v}k",
            "-maxrate", f"{maxrate}k",
            "-preset", preset,
            *cpu_param_args,
        ]

    # quality 模式（画质优先）
    q = int(quality)
    if vendor == "nvenc":
        return ["-c:v", encoder, "-rc", "vbr", "-cq", str(q), "-b:v", "0", "-preset", preset, *nvenc_gpu_args, *extra_bf]
    if vendor == "amf":
        return [
            "-c:v", encoder,
            "-rc", "cqp",
            "-qp_i", str(q),
            "-qp_p", str(q),
            "-quality", preset,
            *extra_bf,
        ]
    if vendor == "qsv":
        args = ["-c:v", encoder]
        if not hw_zero_copy:
            args.extend(["-pix_fmt", "nv12"])
        args.extend(["-global_quality", str(q), "-preset", preset])
        return args
    return ["-c:v", encoder, "-crf", str(q), "-preset", preset, *cpu_param_args]


_AMF_D3D11_DEVICE_NAME = "velo_dx"
_AMF_DEVICE_NAME = "velo_amf"


def _amf_device_init_args(
    vendor: str,
    gpu: dict[str, Any] | None,
    gpus: list[dict[str, Any]] | None = None,
) -> list[str]:
    """AMF 指定编码显卡：FFmpeg 的 AMF 设备本身不支持按序号选卡，需先从指定 DXGI 适配器创建
    D3D11VA 设备，再由它派生 AMF 设备（AMF 会沿用该 D3D11 设备的适配器）。

    为保持命令简洁，仅在同时满足以下条件时才注入（否则交给 AMF 默认选卡）：
    1. 机器上有 2 块及以上 AMD 显卡（只有 1 块时 AMF 默认就会用它，无需指定）；
    2. 所选卡不是 AMF 默认卡（AMD 显卡中 DXGI 序号最小者，即 FFmpeg/AMF 不指定设备时默认使用的那块），
       且其 DXGI 序号有效且 > 0。
    """
    if vendor != "amf" or not gpu or not gpus:
        return []
    dxgi = gpu.get("dxgi_index")
    if not isinstance(dxgi, int) or isinstance(dxgi, bool) or dxgi <= 0:
        return []
    amd_gpus = [g for g in gpus if isinstance(g, dict) and g.get("vendor") == "amd"]
    if len(amd_gpus) < 2:
        return []
    amd_dxgis = [
        g["dxgi_index"]
        for g in amd_gpus
        if isinstance(g.get("dxgi_index"), int) and not isinstance(g.get("dxgi_index"), bool)
    ]
    if amd_dxgis and dxgi == min(amd_dxgis):
        # 选中的正是 AMF 默认会使用的 AMD 显卡，无需派生设备
        return []
    return [
        "-init_hw_device",
        f"d3d11va={_AMF_D3D11_DEVICE_NAME}:{dxgi}",
        "-init_hw_device",
        f"amf={_AMF_DEVICE_NAME}@{_AMF_D3D11_DEVICE_NAME}",
    ]


def build_device_select_args(
    vendor: str,
    gpu: dict[str, Any] | None,
    gpus: list[dict[str, Any]] | None,
) -> tuple[list[str], list[str]]:
    """返回把编码任务指定到所选 GPU 所需的 (全局参数, 编码器私有参数)；无需指定时均为空列表。

    - QSV：`-qsv_device`（全局，DXGI 序号 > 0 时）
    - NVENC：`-gpu`（编码器私有选项，同厂商序号 > 0 时；硬件解码的 -hwaccel_device 由调用方处理）
    - AMF：满足「≥2 块 AMD 卡且非默认卡」时以 d3d11va 派生 amf 设备（全局）
    编码器探测与正式编码共用此函数，保证“探测通过的卡 = 实际编码用的卡”。
    """
    if not gpu:
        return [], []
    if vendor == "qsv":
        # -qsv_device 取 DXGI 适配器序号；旧缓存无 dxgi_index 时退回全局 GPU 编号
        qsv_dxgi = gpu.get("dxgi_index")
        qsv_adapter = (
            int(qsv_dxgi)
            if isinstance(qsv_dxgi, int) and not isinstance(qsv_dxgi, bool)
            else int(gpu.get("index") or 0)
        )
        return (["-qsv_device", str(qsv_adapter)] if qsv_adapter > 0 else []), []
    if vendor == "nvenc":
        vi = int(gpu.get("vendor_index") or 0)
        return [], (["-gpu", str(vi)] if vi > 0 else [])
    if vendor == "amf":
        return _amf_device_init_args(vendor, gpu, gpus), []
    return [], []


def _hwaccel_device_args(vendor: str, gpu: dict[str, Any] | None) -> list[str]:
    """硬件解码/缩放链路的设备选择参数：仅 NVENC(CUDA) 多卡非默认 GPU 时注入 -hwaccel_device。"""
    if not gpu or vendor != "nvenc":
        return []
    vi = int(gpu.get("vendor_index") or 0)
    return ["-hwaccel_device", str(vi)] if vi > 0 else []


def _build_hw_decode_args(
    vendor: str,
    hw_scale_caps: dict[str, Any] | None,
    gpu: dict[str, Any] | None = None,
) -> tuple[list[str], str] | None:
    """若当前阵营支持全硬件零拷贝管线，返回无缩放直通时的 (input_pre_args, hwaccel_name)。"""
    if not hw_scale_caps or vendor not in ("nvenc", "qsv", "amf"):
        return None

    cap = hw_scale_caps.get(vendor)
    if not isinstance(cap, dict) or not cap.get("available"):
        return None

    hwaccel = str(cap.get("hwaccel") or "")
    hwaccel_fmt = str(cap.get("hwaccel_output_format") or "")
    if not hwaccel or not hwaccel_fmt:
        return None
    pre = ["-hwaccel", hwaccel, *_hwaccel_device_args(vendor, gpu), "-hwaccel_output_format", hwaccel_fmt]
    return (pre, hwaccel)


def _build_hw_scale_pipeline(
    vendor: str,
    target_w: int,
    target_h: int,
    hw_scale_caps: dict[str, Any] | None,
    gpu: dict[str, Any] | None = None,
) -> tuple[list[str], str] | None:
    """若当前阵营支持全硬件缩放，返回 (input_pre_args, vf_expr)，否则返回 None。"""
    if not hw_scale_caps or vendor not in ("nvenc", "qsv", "amf"):
        return None

    cap = hw_scale_caps.get(vendor)
    if not isinstance(cap, dict) or not cap.get("available"):
        return None

    flt = str(cap.get("filter") or "")
    if vendor == "nvenc" and flt == "scale_cuda":
        return (
            ["-hwaccel", "cuda", *_hwaccel_device_args(vendor, gpu), "-hwaccel_output_format", "cuda"],
            f"scale_cuda={target_w}:{target_h}",
        )
    if vendor == "qsv" and flt in ("scale_qsv", "vpp_qsv"):
        return (
            ["-hwaccel", "qsv", "-hwaccel_output_format", "qsv"],
            f"{flt}=w={target_w}:h={target_h}",
        )
    if vendor == "amf" and flt == "vpp_amf":
        hwaccel = str(cap.get("hwaccel") or "amf")
        hwaccel_fmt = str(cap.get("hwaccel_output_format") or "amf")
        return (
            ["-hwaccel", hwaccel, "-hwaccel_output_format", hwaccel_fmt],
            f"vpp_amf=w={target_w}:h={target_h}",
        )
    return None


def _assemble_command(
    ffmpeg_bin: str,
    media: MediaInfo,
    output_path: Path,
    options: EncodeOptions,
    vendor: str,
    target_video_kbps: int | None,
    audio_args: list[str],
    pre_input_args: list[str],
    vf_expr: str,
    hw_zero_copy: bool,
    av1_bframe_args: list[str] | None = None,
    avx512_enabled: bool = False,
    rate_control: str = "abr_1pass",
    pass_number: int = 2,
    passlog_prefix: str = "",
    gpu: dict[str, Any] | None = None,
    gpus: list[dict[str, Any]] | None = None,
) -> list[str]:
    # -cpuflags / -qsv_device / -init_hw_device 属于 FFmpeg 全局选项，必须位于 -i 之前
    global_args = ["-cpuflags", "+avx512"] if avx512_enabled else []
    sel_global_args, _ = build_device_select_args(vendor, gpu, gpus)
    global_args = [*global_args, *sel_global_args]
    cmd: list[str] = [ffmpeg_bin, "-hide_banner", *global_args, *pre_input_args, "-i", media.path]

    if vf_expr:
        cmd.extend(["-vf", vf_expr])

    if options.max_fps and media.fps > options.max_fps:
        cmd.extend(["-r", str(int(options.max_fps))])

    gpu_vendor_index = int(gpu.get("vendor_index") or 0) if (gpu and vendor == "nvenc") else None
    cmd.extend(
        _build_video_args(
            encoder=options.encoder,
            vendor=vendor,
            mode=options.mode,
            target_video_kbps=target_video_kbps,
            quality=options.quality,
            hw_zero_copy=hw_zero_copy,
            av1_bframe_args=av1_bframe_args,
            avx512_enabled=avx512_enabled,
            encoding_preset=options.encoding_preset,
            rate_control=rate_control,
            gpu_vendor_index=gpu_vendor_index,
        )
    )
    if pass_number == 1:
        # 第一遍只分析画面复杂度，输出到系统空设备，不写音频与封装参数
        cmd.extend(["-pass", "1", "-passlogfile", passlog_prefix, "-an", "-f", "null", os.devnull])
        return cmd
    if pass_number == 2 and passlog_prefix:
        cmd.extend(["-pass", "2", "-passlogfile", passlog_prefix])
    cmd.extend(audio_args)
    if output_path.suffix.lower() == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(output_path))
    return cmd


def _resolve_codec_short_name(encoder: str) -> str:
    """将编码器名称映射为输出文件名用的编码简称（hevc / av1 / h.264）。"""
    enc = str(encoder or "").strip().lower()
    if enc.startswith("hevc") or "265" in enc:
        return "hevc"
    if "av1" in enc:
        return "av1"
    return "h.264"


def _build_output_path(
    media: MediaInfo,
    output_dir: str | None,
    output_ext: str,
    encoder: str = "",
    reserved_paths: set[str] | None = None,
    now: datetime | None = None,
) -> Path:
    src = Path(media.path)
    out_dir = Path(output_dir).resolve() if output_dir else src.parent
    ext = output_ext if output_ext.startswith(".") else f".{output_ext}"
    ext_lower = ext.lower()
    codec_tag = _resolve_codec_short_name(encoder)
    ts = (now or datetime.now()).strftime("%Y%m%d_%H%M")
    base_name = f"{src.stem}_{codec_tag}_{ts}"
    normalized_reserved = {os.path.normcase(str(Path(p).resolve())) for p in (reserved_paths or ())}

    candidate = out_dir / f"{base_name}{ext_lower}"
    idx = 1
    while candidate.exists() or os.path.normcase(str(candidate.resolve())) in normalized_reserved:
        candidate = out_dir / f"{base_name} ({idx}){ext_lower}"
        idx += 1
    return candidate


def _resolve_selected_gpu(
    device: Any,
    vendor: str,
    gpus: Any,
) -> dict[str, Any] | None:
    """返回与当前编码器阵营匹配的已选 GPU 信息；CPU 编码、未指定设备或阵营不匹配时返回 None。"""
    dev = normalize_device_id(device)
    if not dev.startswith("gpu:") or vendor not in _GPU_VENDOR_BY_ENCODER_VENDOR:
        return None
    gpu_vendor = _GPU_VENDOR_BY_ENCODER_VENDOR[vendor]
    for gpu in sanitize_gpu_list(gpus):
        if f"gpu:{gpu['index']}" == dev and gpu["vendor"] == gpu_vendor:
            return gpu
    return None


def build_encode_plan(
    media: MediaInfo,
    options: EncodeOptions,
    ffmpeg_path: str | None = None,
    hw_scale_caps: dict[str, Any] | None = None,
    av1_bframe_caps: dict[str, Any] | None = None,
    cpu_avx512: bool = False,
    logical_cpus: list[int] | None = None,
    reserved_output_paths: set[str] | None = None,
    gpus: list[dict[str, Any]] | None = None,
) -> EncodePlan:
    """根据视频元数据与用户配置，反推码率、计算分辨率并生成完整 FFmpeg 命令及回退命令。"""
    ffmpeg_bin = ffmpeg_path or resolve_binary("ffmpeg")
    vendor = get_encoder_vendor(options.encoder)
    selected_gpu = _resolve_selected_gpu(options.device, vendor, gpus)
    warnings: list[str] = []
    errors: list[str] = []

    audio_args, audio_kbps, audio_strategy = _plan_audio(media, options.audio_mode)
    target_control = normalize_target_control(options.target_control)
    resolved_size_mb: float | None = options.target_size_mb
    target_video_kbps: int | None = None
    target_video_kbps_exact: float | None = None
    target_size_pct: float | None = None
    target_bitrate_pct: float | None = None
    source_size_mb = get_source_size_mb(media)
    source_video_kbps = get_source_video_bitrate_kbps(media, audio_kbps)

    if options.mode == "target_size":
        if target_control == "bitrate" and (
            options.target_bitrate_pct is not None or options.target_video_kbps is not None
        ):
            raw_video_kbps: float | None = None
            if options.target_bitrate_pct is not None:
                if options.target_bitrate_pct <= 0:
                    errors.append("目标码率比例必须大于 0%。")
                elif source_video_kbps <= 0:
                    errors.append("无法获取原视频流码率，无法按码率比例计算目标码率。")
                else:
                    target_bitrate_pct = float(options.target_bitrate_pct)
                    raw_video_kbps = source_video_kbps * (target_bitrate_pct / 100.0)
            elif options.target_video_kbps is not None:
                if options.target_video_kbps <= 0:
                    errors.append("目标视频码率必须大于 0 kbps。")
                else:
                    raw_video_kbps = float(options.target_video_kbps)
                    if source_video_kbps > 0:
                        target_bitrate_pct = (raw_video_kbps / source_video_kbps) * 100.0

            if raw_video_kbps is not None:
                target_video_kbps_exact = raw_video_kbps
                resolved_size_mb = (
                    ((raw_video_kbps + audio_kbps) * media.duration_sec)
                    / (8192.0 * CONTAINER_OVERHEAD_FACTOR)
                )
                if source_size_mb > 0:
                    target_size_pct = (resolved_size_mb / source_size_mb) * 100.0
                if resolved_size_mb >= source_size_mb and source_size_mb > 0:
                    warnings.append(
                        f"预计输出体积（{resolved_size_mb:.2f} MB）大于或等于原文件体积（{source_size_mb:.2f} MB），无需压制。"
                    )
                if raw_video_kbps <= 0:
                    errors.append("目标视频码率无效，无法压制。")
                else:
                    target_video_kbps = int(round(raw_video_kbps))
                    if target_video_kbps < MIN_SAFE_VIDEO_KBPS:
                        warnings.append(
                            f"目标视频码率较低（{target_video_kbps} kbps < 500 kbps），画质可能严重劣化，建议调大目标码率或降低分辨率。"
                        )
        else:
            if options.target_size_pct is not None:
                if options.target_size_pct <= 0:
                    resolved_size_mb = 0.0
                elif source_size_mb > 0:
                    target_size_pct = float(options.target_size_pct)
                    resolved_size_mb = source_size_mb * (target_size_pct / 100.0)
                else:
                    resolved_size_mb = None

            if resolved_size_mb is None or resolved_size_mb <= 0:
                errors.append("目标体积必须大于 0 MB。")
            else:
                if target_size_pct is None and source_size_mb > 0:
                    target_size_pct = (resolved_size_mb / source_size_mb) * 100.0
                if resolved_size_mb >= source_size_mb and source_size_mb > 0:
                    warnings.append(
                        f"目标体积（{resolved_size_mb:.2f} MB）大于或等于原文件体积（{source_size_mb:.2f} MB），无需压制。"
                    )

                raw_video_kbps = (
                    (resolved_size_mb * 8192.0 / media.duration_sec) * CONTAINER_OVERHEAD_FACTOR
                    - audio_kbps
                )
                target_video_kbps_exact = raw_video_kbps
                if source_video_kbps > 0:
                    target_bitrate_pct = (raw_video_kbps / source_video_kbps) * 100.0

                if raw_video_kbps <= 0:
                    errors.append(
                        f"目标体积过小：扣除音频码率（{audio_kbps:.0f} kbps）后可用视频码率为 {raw_video_kbps:.0f} kbps，无法压制。"
                    )
                else:
                    target_video_kbps = int(round(raw_video_kbps))
                    if target_video_kbps < MIN_SAFE_VIDEO_KBPS:
                        warnings.append(
                            f"反推视频码率较低（{target_video_kbps} kbps < 500 kbps），画质可能严重劣化，建议调大目标体积或降低分辨率。"
                        )
    elif options.mode != "quality":
        errors.append(f"不支持的压制模式: {options.mode}")

    output_path = _build_output_path(
        media,
        options.output_dir,
        options.output_ext,
        encoder=options.encoder,
        reserved_paths=reserved_output_paths,
    )
    target_res = compute_target_resolution(
        width=media.width,
        height=media.height,
        rotation=media.rotation,
        resolution=options.resolution,
    )

    # 事前膨胀风险预警（画质优先模式 + 音频升码率检查）
    if options.mode == "quality":
        is_modern_target = options.encoder.startswith(("hevc", "av1")) or options.encoder == "libx265"
        aggressive_q = 24 if is_modern_target else 20
        src_pixels = media.display_width * media.display_height
        out_pixels = (target_res[0] * target_res[1]) if target_res is not None else src_pixels
        downscale_ratio = (out_pixels / src_pixels) if src_pixels > 0 else 1.0

        bpp: float | None = None
        if media.video_bitrate_kbps > 0 and src_pixels > 0 and media.fps > 0:
            bpp = (media.video_bitrate_kbps * 1000.0) / (src_pixels * media.fps)

        src_is_modern = (media.video_codec or "").lower() in ("hevc", "h265", "av1", "vp9")
        bpp_threshold = 0.04 if src_is_modern else 0.025
        is_low_bitrate_src = media.video_bitrate_kbps > 0 and (
            media.video_bitrate_kbps < 800.0 or (bpp is not None and bpp < bpp_threshold)
        )

        if downscale_ratio >= 0.5 and is_low_bitrate_src and options.quality <= aggressive_q:
            rec_range = "26~30" if is_modern_target else "23~26"
            warnings.append(
                f"高膨胀风险：原视频码率已较低（{media.video_bitrate_kbps:.0f} kbps），当前画质优先（Q{options.quality}）极可能导致压制后体积大于原文件且无法提升画质；建议调高画质值（如 {rec_range}）、改用「目标体积」模式，或直接保留原文件。"
            )
        elif options.quality <= 17:
            rec_range = "22~28" if is_modern_target else "18~24"
            warnings.append(
                f"当前画质值（Q{options.quality}）属于近无损档位，输出码率通常极高且容易比原文件更大，日常高画质压制建议选择 Q{rec_range}。"
            )

    if media.has_audio and options.audio_mode in ("aac_192", "aac_128", "aac_64"):
        primary_audio = media.primary_audio
        target_audio_map = {"aac_192": 192.0, "aac_128": 128.0, "aac_64": 64.0}
        target_audio_kbps = target_audio_map[options.audio_mode]
        if (
            primary_audio is not None
            and primary_audio.codec in SMART_COPY_AUDIO_CODECS
            and 0 < primary_audio.bitrate_kbps <= target_audio_kbps - 16.0
        ):
            advice = "改用「智能（推荐）」" if options.audio_mode == "aac_64" else "改用「智能（推荐）」或更低码率"
            warnings.append(
                f"音频体积提示：原音轨为 {primary_audio.codec.upper()} {primary_audio.bitrate_kbps:.0f}k，转码为 AAC {target_audio_kbps:.0f}k 会额外增加体积，建议{advice}。"
            )

    scale_mode = "none"
    scale_filter = ""
    pre_input_args: list[str] = []
    hw_zero_copy = False
    fallback_cmd: list[str] = []

    if target_res is not None:
        target_w, target_h = target_res
        sw_vf = f"scale={target_w}:{target_h}:flags=lanczos"
        hw_pipeline = (
            _build_hw_scale_pipeline(vendor, target_w, target_h, hw_scale_caps, gpu=selected_gpu)
            if options.enable_hw_scale
            else None
        )
        if hw_pipeline is not None:
            pre_input_args, scale_filter = hw_pipeline
            scale_mode = "hardware"
            hw_zero_copy = True
        else:
            scale_filter = sw_vf
            scale_mode = "software"
    elif options.enable_hw_scale:
        hw_dec = _build_hw_decode_args(vendor, hw_scale_caps, gpu=selected_gpu)
        if hw_dec is not None:
            pre_input_args, hwaccel_name = hw_dec
            scale_mode = "hw_decode"
            scale_filter = hwaccel_name
            hw_zero_copy = True

    av1_bframe_args = _resolve_av1_bframe_args(options.encoder, av1_bframe_caps)

    avx512_enabled = bool(options.enable_avx512 and vendor == "cpu" and cpu_avx512)
    if options.enable_avx512 and not avx512_enabled:
        if vendor != "cpu":
            warnings.append("AVX-512 开关仅对 CPU 软件编码生效，当前为硬件编码，已忽略。")
        else:
            warnings.append("当前 CPU 不支持 AVX-512（或 FFmpeg 实测未通过），已忽略 AVX-512 开关。")

    # CPU 亲和性为进程级设置，不写入 FFmpeg 命令；仅在手动选择 CPU 软编时生效
    affinity_cpus = normalize_cpu_affinity(options.cpu_affinity, logical_cpus)
    if affinity_cpus and vendor != "cpu":
        warnings.append("CPU 亲和性仅对 CPU 软件编码生效，当前为硬件编码，已忽略。")
        affinity_cpus = []

    # 码率控制模式：仅目标体积 + CPU 软编支持 CBR / 2-pass ABR
    rate_control = normalize_rate_control(options.rate_control)
    if rate_control != "abr_1pass":
        if vendor != "cpu" or options.mode != "target_size":
            warnings.append(
                "CBR / 2-pass ABR 仅对「目标体积 + CPU 软件编码」生效，当前配置已回退为 1-pass ABR。"
            )
            rate_control = "abr_1pass"
        elif rate_control == "cbr":
            warnings.append(
                "CBR 会在静止画面持续填满码率，同体积画质通常低于动态平均；仅适合严格恒定带宽的场景。"
            )

    passlog_prefix = ""
    if rate_control == "abr_2pass":
        digest = hashlib.sha1(str(output_path).encode("utf-8")).hexdigest()[:12]
        passlog_prefix = os.path.join(tempfile.gettempdir(), f"vc_2pass_{digest}")

    cmd: list[str] = []
    first_pass_cmd: list[str] = []
    if not errors:
        cmd = _assemble_command(
            ffmpeg_bin=ffmpeg_bin,
            media=media,
            output_path=output_path,
            options=options,
            vendor=vendor,
            target_video_kbps=target_video_kbps,
            audio_args=audio_args,
            pre_input_args=pre_input_args,
            vf_expr=scale_filter if scale_mode in ("hardware", "software") else "",
            hw_zero_copy=hw_zero_copy,
            av1_bframe_args=av1_bframe_args,
            avx512_enabled=avx512_enabled,
            rate_control=rate_control,
            passlog_prefix=passlog_prefix,
            gpu=selected_gpu,
            gpus=gpus,
        )
        if rate_control == "abr_2pass":
            first_pass_cmd = _assemble_command(
                ffmpeg_bin=ffmpeg_bin,
                media=media,
                output_path=output_path,
                options=options,
                vendor=vendor,
                target_video_kbps=target_video_kbps,
                audio_args=[],
                pre_input_args=pre_input_args,
                vf_expr=scale_filter if scale_mode in ("hardware", "software") else "",
                hw_zero_copy=hw_zero_copy,
                av1_bframe_args=av1_bframe_args,
                avx512_enabled=avx512_enabled,
                rate_control=rate_control,
                pass_number=1,
                passlog_prefix=passlog_prefix,
                gpu=selected_gpu,
            gpus=gpus,
            )
        # 若主命令走全硬件零拷贝（缩放或直通），预生成软件解码/缩放回退命令供 runner 无缝兜底
        if scale_mode == "hardware" and target_res is not None:
            fallback_cmd = _assemble_command(
                ffmpeg_bin=ffmpeg_bin,
                media=media,
                output_path=output_path,
                options=options,
                vendor=vendor,
                target_video_kbps=target_video_kbps,
                audio_args=audio_args,
                pre_input_args=[],
                vf_expr=f"scale={target_res[0]}:{target_res[1]}:flags=lanczos",
                hw_zero_copy=False,
                av1_bframe_args=av1_bframe_args,
                avx512_enabled=avx512_enabled,
                gpu=selected_gpu,
            gpus=gpus,
            )
        elif scale_mode == "hw_decode":
            fallback_cmd = _assemble_command(
                ffmpeg_bin=ffmpeg_bin,
                media=media,
                output_path=output_path,
                options=options,
                vendor=vendor,
                target_video_kbps=target_video_kbps,
                audio_args=audio_args,
                pre_input_args=[],
                vf_expr="",
                hw_zero_copy=False,
                av1_bframe_args=av1_bframe_args,
                avx512_enabled=avx512_enabled,
                gpu=selected_gpu,
            gpus=gpus,
            )

    if first_pass_cmd and cmd:
        preview = f"{subprocess.list2cmdline(first_pass_cmd)}\n{subprocess.list2cmdline(cmd)}"
    else:
        preview = subprocess.list2cmdline(cmd) if cmd else ""

    return EncodePlan(
        input_path=media.path,
        output_path=str(output_path),
        encoder=options.encoder,
        vendor=vendor,
        mode=options.mode,
        target_size_mb=resolved_size_mb if options.mode == "target_size" else None,
        target_video_kbps=target_video_kbps,
        audio_strategy=audio_strategy,
        audio_kbps=audio_kbps,
        command=cmd,
        command_preview=preview,
        target_control=target_control,
        target_size_pct=target_size_pct,
        target_bitrate_pct=target_bitrate_pct,
        target_video_kbps_exact=target_video_kbps_exact,
        target_resolution=list(target_res) if target_res is not None else None,
        scale_mode=scale_mode,
        scale_filter=scale_filter,
        av1_bframes_enabled=bool(av1_bframe_args),
        avx512_enabled=avx512_enabled,
        encoding_preset=normalize_encoding_preset(options.encoding_preset),
        rate_control=rate_control,
        first_pass_command=first_pass_cmd,
        affinity_cpus=affinity_cpus,
        fallback_command=fallback_cmd,
        warnings=warnings,
        errors=errors,
        device=normalize_device_id(options.device),
        gpu_index=int(selected_gpu["index"]) if selected_gpu is not None else None,
    )
