# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""阶段 1 命令行端到端验证脚本：硬件自检 -> 媒体探测 -> 码率规划 -> 真实压制与误差校验。"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.core import get_project_root, get_subprocess_kwargs, resolve_binary
from src.core.hardware import detect_hardware
from src.core.planner import EncodeOptions, build_encode_plan
from src.core.probe import probe_media
from src.core.runner import FFmpegRunner, ProgressInfo


def generate_sample_video(output_path: Path, duration_sec: int = 15) -> Path:
    """生成一段 15 秒 1080p 高细节测试视频（含 AAC 音轨），用于验证码控精度。"""
    ffmpeg = resolve_binary("ffmpeg")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=1920x1080:rate=30:duration={duration_sec},noise=alls=35:allf=t+u",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration_sec}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-shortest",
        str(output_path),
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **get_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"生成测试视频失败:\n{proc.stderr}")
    return output_path


def _format_bar(percent: float, width: int = 24) -> str:
    filled = int(round(width * min(100.0, max(0.0, percent)) / 100.0))
    return "#" * filled + "-" * (width - filled)


def main() -> int:
    parser = argparse.ArgumentParser(description="阶段 1 核心后端端到端验证脚本")
    parser.add_argument("video", nargs="?", help="本地视频路径（不传则自动生成 15s 1080p 测试视频）")
    parser.add_argument("--target-mb", type=float, default=None, help="目标体积（MB），默认取原文件体积的 35%%（下限 5 MB）")
    parser.add_argument("--encoder", type=str, default=None, help="手动指定编码器，默认使用硬件自检推荐项")
    args = parser.parse_args()

    # ==================== 第 1 步：硬件自检与缓存验证 ====================
    print("=" * 72)
    print("[1/3] 硬件编码器并发自检")
    print("=" * 72)
    hw_fresh = detect_hardware(force=True)
    hostname = socket.gethostname()
    print(f"主机名       : {hw_fresh['hostname']}")
    print(f"FFmpeg 路径  : {hw_fresh['ffmpeg_path']}")
    print(f"探测总耗时   : {hw_fresh['probe_duration_sec']:.3f} s")
    print(f"可用编码器   : {', '.join(hw_fresh['available_encoders']) or '无'}")
    print(f"推荐默认编码 : {hw_fresh['recommended_encoder']}")
    print("探测明细:")
    for item in hw_fresh["details"]:
        flag = "OK  " if item["available"] else "FAIL"
        print(f"  [{flag}] {item['encoder']:<12} ({item['vendor']:<6}/{item['codec']:<4})  {item['elapsed_ms']:>6.1f} ms")

    # 校验 config.json 已按主机名写入且二次读取命中缓存
    cfg_path = Path(hw_fresh["config_path"])
    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert hostname in cfg_data.get("hosts", {}), "config.json 中未找到当前主机名缓存"
    hw_cached = detect_hardware(force=False)
    assert hw_cached["from_cache"] is True, "二次读取未命中 config.json 缓存"
    print(f"缓存校验     : 已写入 {cfg_path} (key={hostname}, 二次读取命中缓存)")

    # ==================== 第 2 步：准备测试视频 & 元数据解析 ====================
    print("\n" + "=" * 72)
    print("[2/3] 媒体探测 (ffprobe)")
    print("=" * 72)
    if args.video:
        video_path = Path(args.video).resolve()
    else:
        video_path = get_project_root() / "test_sample_1080p.mp4"
        if not video_path.is_file():
            print(f"未传入本地视频，正在生成 15s 1080p 测试视频 -> {video_path} ...")
            generate_sample_video(video_path, duration_sec=15)
        else:
            print(f"复用已有测试视频 -> {video_path}")

    media = probe_media(video_path)
    print(f"文件名       : {media.filename}")
    print(f"原体积       : {media.file_size_mb:.2f} MB ({media.file_size_bytes:,} bytes)")
    print(f"时长 / 帧率  : {media.duration_sec:.2f} s / {media.fps:.2f} fps")
    print(f"分辨率 / 编码: {media.width}x{media.height} / {media.video_codec} ({media.video_bitrate_kbps:.0f} kbps)")
    if media.primary_audio:
        a = media.primary_audio
        print(f"主音轨       : {a.codec} @ {a.bitrate_kbps:.0f} kbps ({a.channels}ch, {a.sample_rate}Hz)")
    else:
        print("主音轨       : 无")

    # ==================== 第 3 步：码率规划 & 实际压制 ====================
    print("\n" + "=" * 72)
    print("[3/3] 码率规划与实际压制")
    print("=" * 72)
    encoder = args.encoder or hw_fresh["recommended_encoder"]
    target_mb = args.target_mb if args.target_mb is not None else max(5.0, round(media.file_size_mb * 0.35, 1))

    plan = build_encode_plan(
        media,
        EncodeOptions(
            encoder=encoder,
            mode="target_size",
            target_size_mb=target_mb,
            audio_mode="smart",
        ),
    )

    print(f"选用编码器   : {plan.encoder} (阵营: {plan.vendor})")
    print(f"目标体积     : {plan.target_size_mb:.2f} MB")
    print(f"反推视频码率 : {plan.target_video_kbps} kbps")
    print(f"音频策略     : {plan.audio_strategy}")
    print(f"输出路径     : {plan.output_path}")
    for w in plan.warnings:
        print(f"[警告] {w}")
    if not plan.is_valid:
        for e in plan.errors:
            print(f"[错误] {e}")
        return 1

    print(f"压制命令     :\n  {plan.command_preview}\n")

    runner = FFmpegRunner()

    def on_progress(p: ProgressInfo) -> None:
        eta_str = f"{p.eta_sec:.1f}s" if p.eta_sec is not None else "--"
        bar = _format_bar(p.percent)
        sys.stdout.write(
            f"\r进度 [{bar}] {p.percent:5.1f}% | 倍速 {p.speed:5.2f}x | ETA {eta_str:<6} | 已生成 {p.total_size_mb:6.2f} MB"
        )
        sys.stdout.flush()

    result = runner.run(
        command=plan.command,
        duration_sec=media.duration_sec,
        output_path=plan.output_path,
        on_progress=on_progress,
        throttle_ms=250,
    )
    print()  # 换行

    if not result.success:
        print(f"\n[失败] FFmpeg 退出码: {result.return_code}")
        print(result.error_message)
        return 1

    # 体积误差报告
    diff_mb = result.output_size_mb - target_mb
    error_pct = (diff_mb / target_mb) * 100.0 if target_mb > 0 else 0.0
    in_spec = -6.0 <= error_pct <= 0.0

    print("\n" + "=" * 72)
    print("压制完成 — 体积误差报告")
    print("=" * 72)
    print(f"压制耗时     : {result.elapsed_sec:.2f} s (平均倍速 {result.avg_speed:.2f}x)")
    print(f"原文件体积   : {media.file_size_mb:.2f} MB")
    print(f"目标体积     : {target_mb:.2f} MB")
    print(f"实际输出体积 : {result.output_size_mb:.2f} MB ({result.output_size_bytes:,} bytes)")
    print(f"体积误差     : {diff_mb:+.2f} MB ({error_pct:+.2f}%)")
    print(f"规范区间检查 : {'PASS (+0% ~ -6%)' if in_spec else 'OUT OF RANGE (目标区间 +0% ~ -6%)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
