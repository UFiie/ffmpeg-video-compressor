# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""视频元数据解析模块（基于 ffprobe）。"""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import get_subprocess_kwargs, resolve_binary


@dataclass
class AudioStreamInfo:
    index: int
    codec: str
    bitrate_kbps: float
    channels: int = 0
    sample_rate: int = 0
    language: str = ""


@dataclass
class MediaInfo:
    path: str
    filename: str
    file_size_bytes: int
    file_size_mb: float
    duration_sec: float
    width: int
    height: int
    fps: float
    video_codec: str
    video_bitrate_kbps: float
    total_bitrate_kbps: float
    pix_fmt: str = ""
    rotation: int = 0
    audio_streams: list[AudioStreamInfo] = field(default_factory=list)

    @property
    def display_width(self) -> int:
        return self.height if abs(self.rotation) % 180 == 90 else self.width

    @property
    def display_height(self) -> int:
        return self.width if abs(self.rotation) % 180 == 90 else self.height

    @property
    def has_audio(self) -> bool:
        return len(self.audio_streams) > 0

    @property
    def primary_audio(self) -> AudioStreamInfo | None:
        return self.audio_streams[0] if self.audio_streams else None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["has_audio"] = self.has_audio
        data["display_width"] = self.display_width
        data["display_height"] = self.display_height
        return data


def _parse_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "" or value == "N/A":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_int(value: Any, default: int = 0) -> int:
    if value is None or value == "" or value == "N/A":
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 0.0
    if "/" in rate_str:
        num_s, den_s = rate_str.split("/", 1)
        num = _parse_float(num_s)
        den = _parse_float(den_s)
        return round(num / den, 3) if den > 0 else 0.0
    return round(_parse_float(rate_str), 3)


def _extract_stream_bitrate_kbps(stream: dict[str, Any]) -> float:
    br = _parse_float(stream.get("bit_rate"))
    if br > 0:
        return round(br / 1000.0, 2)
    tags = stream.get("tags") or {}
    for key in ("BPS", "BPS-eng", "bps"):
        if key in tags:
            val = _parse_float(tags[key])
            if val > 0:
                return round(val / 1000.0, 2)
    return 0.0


def _extract_rotation(video_stream: dict[str, Any]) -> int:
    """从流 tags 或 side_data_list 提取视频旋转角度（归一化到 0/90/180/270）。"""
    tags = video_stream.get("tags") or {}
    if "rotate" in tags:
        rot = _parse_int(tags.get("rotate"), 0)
        if rot:
            return rot % 360

    for sd in video_stream.get("side_data_list") or []:
        if isinstance(sd, dict) and "rotation" in sd:
            rot = _parse_int(sd.get("rotation"), 0)
            if rot:
                return rot % 360
    return 0


def probe_media(file_path: str | Path) -> MediaInfo:
    """调用 ffprobe 解析本地视频文件的元数据。"""
    path = Path(file_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"视频文件不存在: {path}")

    ffprobe_path = resolve_binary("ffprobe")
    cmd = [
        ffprobe_path,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]

    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        **get_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        err = proc.stderr.strip() or f"ffprobe exit code {proc.returncode}"
        raise RuntimeError(f"ffprobe 解析失败: {err}")

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe 输出 JSON 解析失败: {exc}") from exc

    fmt = payload.get("format") or {}
    streams = payload.get("streams") or []

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video_stream is None:
        raise ValueError(f"文件中未检测到视频流: {path}")

    audio_streams: list[AudioStreamInfo] = []
    for s in streams:
        if s.get("codec_type") == "audio":
            tags = s.get("tags") or {}
            audio_streams.append(
                AudioStreamInfo(
                    index=_parse_int(s.get("index")),
                    codec=str(s.get("codec_name") or "").lower(),
                    bitrate_kbps=_extract_stream_bitrate_kbps(s),
                    channels=_parse_int(s.get("channels")),
                    sample_rate=_parse_int(s.get("sample_rate")),
                    language=str(tags.get("language") or ""),
                )
            )

    file_size_bytes = path.stat().st_size
    file_size_mb = round(file_size_bytes / (1024 * 1024), 2)

    duration_sec = _parse_float(fmt.get("duration"))
    if duration_sec <= 0:
        duration_sec = _parse_float(video_stream.get("duration"))
    if duration_sec <= 0:
        raise ValueError(f"无法获取视频有效时长: {path}")

    fps = _parse_fps(video_stream.get("avg_frame_rate"))
    if fps <= 0:
        fps = _parse_fps(video_stream.get("r_frame_rate"))

    total_bitrate_kbps = round(_parse_float(fmt.get("bit_rate")) / 1000.0, 2)
    if total_bitrate_kbps <= 0:
        total_bitrate_kbps = round((file_size_bytes * 8.0) / duration_sec / 1000.0, 2)

    video_bitrate_kbps = _extract_stream_bitrate_kbps(video_stream)
    if video_bitrate_kbps <= 0:
        audio_sum = sum(a.bitrate_kbps for a in audio_streams)
        video_bitrate_kbps = round(max(0.0, total_bitrate_kbps - audio_sum), 2)

    return MediaInfo(
        path=str(path),
        filename=path.name,
        file_size_bytes=file_size_bytes,
        file_size_mb=file_size_mb,
        duration_sec=round(duration_sec, 3),
        width=_parse_int(video_stream.get("width")),
        height=_parse_int(video_stream.get("height")),
        fps=fps,
        video_codec=str(video_stream.get("codec_name") or "").lower(),
        video_bitrate_kbps=video_bitrate_kbps,
        total_bitrate_kbps=total_bitrate_kbps,
        pix_fmt=str(video_stream.get("pix_fmt") or ""),
        rotation=_extract_rotation(video_stream),
        audio_streams=audio_streams,
    )
